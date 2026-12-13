from __future__ import annotations

import hmac
import json
import logging
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any


PAIRING_TTL_SECONDS = 10 * 60


@dataclass(frozen=True)
class BotResult:
    text: str
    document: Path | None = None
    parse_mode: str | None = None


@dataclass(frozen=True)
class TelegramBinding:
    user_id: int
    chat_id: int
    username: str = ""


class TelegramController:
    """Optional Bot API controller secured by a local one-time pairing code."""

    BUTTONS = {
        "▶️ Запустить": "start",
        "⏹ Остановить": "stop",
        "📊 Состояние": "status",
        "⚡ Цикл сейчас": "cycle",
        "⏱ Проверить PayDay": "payday",
        "📦 Диагностика": "diagnostics",
        "🔐 Отвязать": "unpair",
        # Keep old reply-keyboard buttons working after an update.
        "▶️ Старт": "start",
        "⏹ Стоп": "stop",
        "📊 Статус": "status",
        "⏭ Цикл сейчас": "cycle",
        "🔗 Отвязать": "unpair",
    }

    def __init__(
            self, token: str, binding_path: Path,
            handlers: dict[str, Callable[[], BotResult]]) -> None:
        self.token = token.strip()
        self.binding_path = binding_path
        self.handlers = handlers
        self.stop_event = threading.Event()
        self.thread: threading.Thread | None = None
        self.offset = 0
        self.binding = self._load_binding()
        self._pairing_code = ""
        self._pairing_deadline = 0.0
        self._lock = threading.Lock()
        self._poll_error_streak = 0
        self._last_poll_error_log_at = 0.0

    @property
    def enabled(self) -> bool:
        return bool(self.token)

    @property
    def is_paired(self) -> bool:
        return self.binding is not None

    def pairing_code(self) -> str:
        if not self.enabled or self.binding:
            return ""
        with self._lock:
            if not self._pairing_code or time.monotonic() >= self._pairing_deadline:
                self._pairing_code = f"{secrets.randbelow(1_000_000):06d}"
                self._pairing_deadline = time.monotonic() + PAIRING_TTL_SECONDS
            return self._pairing_code

    def reset_pairing(self) -> str:
        self.binding = None
        self.binding_path.unlink(missing_ok=True)
        with self._lock:
            self._pairing_code = ""
            self._pairing_deadline = 0.0
        return self.pairing_code()

    def start(self) -> None:
        if not self.enabled or self.thread and self.thread.is_alive():
            return
        self.pairing_code()
        self.stop_event.clear()
        self.thread = threading.Thread(
            target=self._poll, name="telegram-control", daemon=True)
        self.thread.start()
        logging.info("Telegram control enabled; paired=%s", self.is_paired)

    def stop(self) -> None:
        self.stop_event.set()

    def _poll(self) -> None:
        while not self.stop_event.is_set():
            try:
                response = self._call("getUpdates", {
                    "offset": self.offset,
                    "timeout": 25,
                    "allowed_updates": json.dumps(["message"]),
                }, timeout=35)
                for update in response.get("result", []):
                    self.offset = max(self.offset, int(update["update_id"]) + 1)
                    self._handle_update(update)
                self._poll_error_streak = 0
            except (OSError, ValueError, KeyError) as error:
                self._poll_error_streak += 1
                delay = min(60, 5 * (2 ** min(self._poll_error_streak - 1, 4)))
                now = time.monotonic()
                if (self._poll_error_streak == 1
                        or now - self._last_poll_error_log_at >= 300):
                    logging.warning(
                        "Telegram connection unavailable: %s; retry in %s s",
                        error, delay)
                    self._last_poll_error_log_at = now
                else:
                    logging.debug("Telegram retry after: %s", error)
                self.stop_event.wait(delay)

    def _handle_update(self, update: dict[str, Any]) -> None:
        message = update.get("message") or {}
        chat = message.get("chat") or {}
        sender = message.get("from") or {}
        chat_id = int(chat.get("id", 0))
        user_id = int(sender.get("id", 0))
        text = str(message.get("text", "")).strip()
        if not chat_id or not user_id:
            return

        if text.startswith("/pair"):
            self._handle_pair(chat_id, user_id, str(sender.get("username", "")), text)
            return
        if not self._is_authorized(chat_id, user_id):
            logging.warning(
                "Ignored Telegram command from unauthorized user=%s chat=%s",
                user_id, chat_id)
            return
        if text == "/start":
            self._send_message(
                chat_id,
                "🛡 AntiAFK подключён\n\nУправление доступно кнопками ниже.")
            return
        action = self.BUTTONS.get(text)
        if action == "unpair":
            self._send_message(
                chat_id,
                "🔐 Привязка удалена. Новый код показан в приложении.")
            self.reset_pairing()
            return
        handler = self.handlers.get(action or "")
        if handler is None:
            self._send_message(chat_id, "Выберите действие кнопкой ниже.")
            return
        try:
            result = handler()
        except Exception as error:
            logging.exception("Telegram command %s failed", action)
            result = BotResult(f"❌ Ошибка команды: {error}")
        self._send_message(chat_id, result.text, result.parse_mode)
        if result.document and result.document.is_file():
            self._send_document(chat_id, result.document)

    def _handle_pair(
            self, chat_id: int, user_id: int, username: str, text: str) -> None:
        if self.binding:
            if self._is_authorized(chat_id, user_id):
                self._send_message(chat_id, "Этот пользователь уже привязан.")
            return
        parts = text.split(maxsplit=1)
        supplied = parts[1].strip() if len(parts) == 2 else ""
        with self._lock:
            valid = (
                bool(self._pairing_code)
                and time.monotonic() < self._pairing_deadline
                and hmac.compare_digest(supplied, self._pairing_code)
            )
            if valid:
                self._pairing_code = ""
                self._pairing_deadline = 0.0
        if not valid:
            self._send_plain(chat_id, "Неверный или просроченный код привязки.")
            return
        self.binding = TelegramBinding(user_id, chat_id, username)
        self._save_binding(self.binding)
        logging.info("Telegram paired with user=%s chat=%s", user_id, chat_id)
        self._send_message(
            chat_id,
            "✅ Привязка выполнена\n\nAntiAFK готов к управлению.")

    def _is_authorized(self, chat_id: int, user_id: int) -> bool:
        return bool(
            self.binding
            and self.binding.chat_id == chat_id
            and self.binding.user_id == user_id
        )

    def _load_binding(self) -> TelegramBinding | None:
        if not self.binding_path.is_file():
            return None
        try:
            raw = json.loads(self.binding_path.read_text(encoding="utf-8"))
            return TelegramBinding(
                user_id=int(raw["user_id"]),
                chat_id=int(raw["chat_id"]),
                username=str(raw.get("username", "")),
            )
        except (OSError, ValueError, KeyError, TypeError):
            logging.warning("Invalid Telegram binding file ignored")
            return None

    def _save_binding(self, binding: TelegramBinding) -> None:
        temporary = self.binding_path.with_suffix(".tmp")
        temporary.write_text(json.dumps({
            "user_id": binding.user_id,
            "chat_id": binding.chat_id,
            "username": binding.username,
        }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        temporary.replace(self.binding_path)

    def _send_message(
            self, chat_id: int, text: str,
            parse_mode: str | None = None) -> None:
        keyboard = {
            "keyboard": [
                ["▶️ Запустить", "⏹ Остановить"],
                ["📊 Состояние", "⚡ Цикл сейчас"],
                ["⏱ Проверить PayDay", "📦 Диагностика"],
                ["🔐 Отвязать"],
            ],
            "resize_keyboard": True,
            "is_persistent": True,
            "input_field_placeholder": "Выберите действие AntiAFK",
        }
        params: dict[str, object] = {
            "chat_id": chat_id,
            "text": text[:4000],
            "reply_markup": json.dumps(keyboard, ensure_ascii=False),
            "disable_web_page_preview": True,
        }
        if parse_mode:
            params["parse_mode"] = parse_mode
        self._call("sendMessage", params)

    def _send_plain(self, chat_id: int, text: str) -> None:
        self._call("sendMessage", {"chat_id": chat_id, "text": text[:4000]})

    def _send_document(self, chat_id: int, path: Path) -> None:
        boundary = "----AntiAfkTelegramBoundary"
        prefix = (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="chat_id"\r\n\r\n{chat_id}\r\n'
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="document"; filename="{path.name}"\r\n'
            "Content-Type: application/zip\r\n\r\n"
        ).encode("utf-8")
        body = prefix + path.read_bytes() + f"\r\n--{boundary}--\r\n".encode("ascii")
        request = urllib.request.Request(
            self._url("sendDocument"), data=body, method="POST",
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
        with urllib.request.urlopen(request, timeout=30) as response:
            json.loads(response.read().decode("utf-8"))

    def _call(
            self, method: str, params: dict[str, object],
            timeout: float = 15) -> dict[str, Any]:
        request = urllib.request.Request(
            self._url(method),
            data=urllib.parse.urlencode(params).encode("utf-8"), method="POST")
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                payload = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as error:
            raise OSError(f"Telegram HTTP {error.code}") from error
        if not payload.get("ok"):
            raise OSError("Telegram API rejected the request")
        return payload

    def _url(self, method: str) -> str:
        return f"https://api.telegram.org/bot{self.token}/{method}"
