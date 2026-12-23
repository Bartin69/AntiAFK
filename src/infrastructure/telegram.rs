//! Telegram Bot API integration and secure account pairing.

use anyhow::{Context, Result};
use reqwest::blocking::{Client, multipart};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use std::{
    fs::{self, File},
    io::{Read, Write},
    path::{Path, PathBuf},
    sync::{
        Arc, Mutex,
        atomic::{AtomicBool, Ordering},
    },
    thread,
    time::{Duration, Instant},
};
use zip::{ZipWriter, write::SimpleFileOptions};

use crate::{
    app::metadata,
    config::Config,
    engine::{self, SharedControl, SharedState},
    paths,
};

#[derive(Debug, Clone, Serialize, Deserialize)]
struct Binding {
    user_id: i64,
    chat_id: i64,
    #[serde(default)]
    username: String,
}

#[derive(Debug, Default)]
pub struct TelegramStatus {
    pub paired: bool,
    pub pairing_pending: bool,
    pub message: String,
    pending: Option<PendingPair>,
}
pub type SharedTelegramStatus = Arc<Mutex<TelegramStatus>>;

#[derive(Debug, Clone)]
struct PendingPair {
    binding: Binding,
    code: String,
    deadline: Instant,
}

pub struct TelegramService {
    stop: Arc<AtomicBool>,
    pub status: SharedTelegramStatus,
    binding: Arc<Mutex<Option<Binding>>>,
    client: Client,
    token: String,
}

impl TelegramService {
    pub fn start(config: Config, runtime: SharedState, control: SharedControl) -> Option<Self> {
        if !config.telegram_enabled || config.telegram_token.trim().is_empty() {
            return None;
        }
        let binding = load_binding(&paths::binding_path()).ok().flatten();
        let status = Arc::new(Mutex::new(TelegramStatus {
            paired: binding.is_some(),
            pairing_pending: false,
            message: "Telegram подключается".into(),
            pending: None,
        }));
        let binding = Arc::new(Mutex::new(binding));
        let client = Client::builder()
            .timeout(Duration::from_secs(40))
            .user_agent(metadata::user_agent())
            .build()
            .ok()?;
        let token = config.telegram_token.clone();
        let stop = Arc::new(AtomicBool::new(false));
        let status_thread = status.clone();
        let binding_thread = binding.clone();
        let client_thread = client.clone();
        let stop_thread = stop.clone();
        thread::Builder::new()
            .name("antiafk-telegram".into())
            .spawn(move || {
                let mut bot = Bot::new(
                    config,
                    runtime,
                    control,
                    status_thread,
                    binding_thread,
                    client_thread,
                );
                if let Err(error) = bot.configure_commands() {
                    log::warn!("Telegram commands setup failed: {error:#}");
                }
                if let Err(error) = bot.poll(&stop_thread) {
                    log::warn!("Telegram stopped: {error:#}");
                }
            })
            .ok()?;
        Some(Self {
            stop,
            status,
            binding,
            client,
            token,
        })
    }

    pub fn confirm_pairing_code(&self, code: &str) -> Result<bool> {
        let pending = {
            let mut status = self.status.lock().unwrap();
            let Some(pending) = status.pending.clone() else {
                status.message = "Сначала нажмите Start в Telegram-боте".into();
                return Ok(false);
            };
            if Instant::now() > pending.deadline {
                status.pending = None;
                status.pairing_pending = false;
                status.message = "Код истёк. Нажмите Start в боте ещё раз".into();
                return Ok(false);
            }
            if pending.code != code.trim() {
                status.message = "Неверный код привязки".into();
                return Ok(false);
            }
            pending
        };
        save_binding(&paths::binding_path(), &pending.binding)?;
        *self.binding.lock().unwrap() = Some(pending.binding.clone());
        {
            let mut status = self.status.lock().unwrap();
            status.pending = None;
            status.pairing_pending = false;
            status.paired = true;
            status.message = "Telegram успешно привязан".into();
        }
        if let Err(error) = send_message(
            &self.client,
            &self.token,
            pending.binding.chat_id,
            "✅ <b>Привязка выполнена</b>\n\nAntiAFK готов к управлению.",
            true,
            true,
        ) {
            log::warn!("Telegram pairing confirmation failed: {error:#}");
        }
        Ok(true)
    }
}

impl Drop for TelegramService {
    fn drop(&mut self) {
        self.stop.store(true, Ordering::SeqCst);
    }
}

struct Bot {
    config: Config,
    runtime: SharedState,
    control: SharedControl,
    status: SharedTelegramStatus,
    binding: Arc<Mutex<Option<Binding>>>,
    offset: i64,
    client: Client,
}

impl Bot {
    fn new(
        config: Config,
        runtime: SharedState,
        control: SharedControl,
        status: SharedTelegramStatus,
        binding: Arc<Mutex<Option<Binding>>>,
        client: Client,
    ) -> Self {
        Self {
            config,
            runtime,
            control,
            status,
            binding,
            offset: 0,
            client,
        }
    }
    fn poll(&mut self, stop: &AtomicBool) -> Result<()> {
        let mut errors = 0u32;
        while !stop.load(Ordering::SeqCst) {
            match self.get_updates() {
                Ok(updates) => {
                    errors = 0;
                    self.status.lock().unwrap().message = "Telegram работает".into();
                    for update in updates {
                        if let Err(error) = self.handle_update(update) {
                            log::warn!("Telegram update: {error:#}")
                        }
                    }
                    if let Err(error) = self.flush_notifications() {
                        log::warn!("Telegram notification: {error:#}");
                    }
                }
                Err(error) => {
                    errors += 1;
                    let delay = (5u64.saturating_mul(2u64.pow(errors.min(4) - 1))).min(60);
                    if errors == 1 {
                        log::warn!("Telegram connection unavailable: {error:#}")
                    }
                    thread::sleep(Duration::from_secs(delay));
                }
            }
        }
        Ok(())
    }
    fn configure_commands(&self) -> Result<()> {
        self.client
            .post(self.url("setMyCommands"))
            .json(&json!({"commands":[
                {"command":"start","description":"Запустить AntiAFK"}
            ]}))
            .send()?
            .error_for_status()?;
        Ok(())
    }
    fn get_updates(&mut self) -> Result<Vec<Value>> {
        let response: Value = self
            .client
            .get(self.url("getUpdates"))
            .query(&[("timeout", "25"), ("offset", &self.offset.to_string())])
            .send()?
            .error_for_status()?
            .json()?;
        let result = response
            .get("result")
            .and_then(Value::as_array)
            .cloned()
            .unwrap_or_default();
        for update in &result {
            if let Some(id) = update.get("update_id").and_then(Value::as_i64) {
                self.offset = self.offset.max(id + 1)
            }
        }
        Ok(result)
    }
    fn handle_update(&mut self, update: Value) -> Result<()> {
        let message = &update["message"];
        let Some(text) = message["text"].as_str() else {
            return Ok(());
        };
        let chat = message["chat"]["id"].as_i64().unwrap_or_default();
        let user = message["from"]["id"].as_i64().unwrap_or_default();
        let username = message["from"]["username"].as_str().unwrap_or_default();
        if text == "/start" && !self.authorized(chat, user) {
            return self.begin_pairing(chat, user, username);
        }
        if !self.authorized(chat, user) {
            return Ok(());
        }
        match text {
            "/start" => self.send(
                chat,
                "🛡 <b>AntiAFK подключён</b>\n\nУправление доступно кнопками ниже.",
                true,
            )?,
            "▶️ Запустить" | "▶️ Старт" => {
                if !self.control.running.load(Ordering::SeqCst) {
                    engine::start(
                        self.config.clone(),
                        self.runtime.clone(),
                        self.control.clone(),
                    )?;
                }
                self.send(
                    chat,
                    "✅ <b>Запуск принят</b>\nAntiAFK начинает работу.",
                    true,
                )?
            }
            "⏹ Остановить" | "⏹ Стоп" => {
                engine::stop(&self.control);
                self.send(
                    chat,
                    "⏹ <b>Остановка принята</b>\nКлавиши будут отпущены.",
                    true,
                )?
            }
            "📊 Состояние" | "📊 Статус" => {
                let text = self.runtime.lock().unwrap().telegram_snapshot();
                self.send(chat, &text, true)?
            }
            "⚡ Цикл сейчас" | "⏭ Цикл сейчас" => {
                engine::force_cycle(&self.control);
                self.send(
                    chat,
                    "⚡ <b>Цикл запрошен</b>\nТекущее ожидание будет пропущено.",
                    true,
                )?
            }
            "⏱ Проверить PayDay" => {
                engine::force_payday(&self.control);
                self.send(
                    chat,
                    "⏱ <b>Проверка PayDay запрошена</b>\nОна выполнится в начале ближайшего цикла.",
                    true,
                )?
            }
            "🍽 Поесть сейчас" => {
                if self.control.running.load(Ordering::SeqCst) {
                    engine::force_consume(&self.control);
                    self.send(
                        chat,
                        "🍽 <b>Экстренное использование ИРП</b>\nОстанавливаю текущий цикл, открываю инвентарь и проверяю оба слота.",
                        true,
                    )?
                } else {
                    self.send(
                        chat,
                        "⚠️ <b>AntiAFK не запущен</b>\nСначала нажмите «Запустить».",
                        true,
                    )?
                }
            }
            "📦 Диагностика" => {
                let archive = self.diagnostics()?;
                self.send(chat, "📦 <b>Диагностика готова</b>", true)?;
                self.send_document(chat, &archive)?
            }
            "🔐 Отвязать" | "🔗 Отвязать" => {
                *self.binding.lock().unwrap() = None;
                let _ = fs::remove_file(paths::binding_path());
                let mut status = self.status.lock().unwrap();
                status.paired = false;
                status.pairing_pending = false;
                status.pending = None;
                status.message = "Нажмите Start в боте для нового кода".into();
                drop(status);
                send_message(
                    &self.client,
                    &self.config.telegram_token,
                    chat,
                    "🔐 Привязка удалена. Нажмите Start, чтобы получить новый код.",
                    false,
                    false,
                )?
            }
            _ => {}
        }
        Ok(())
    }
    fn flush_notifications(&self) -> Result<()> {
        let Some(binding) = self.binding.lock().unwrap().clone() else {
            return Ok(());
        };
        loop {
            let message = self
                .runtime
                .lock()
                .unwrap()
                .telegram_notifications
                .pop_front();
            let Some(message) = message else {
                return Ok(());
            };
            if let Err(error) = self.send(binding.chat_id, &message, true) {
                self.runtime
                    .lock()
                    .unwrap()
                    .telegram_notifications
                    .push_front(message);
                return Err(error);
            }
        }
    }
    fn begin_pairing(&self, chat: i64, user: i64, username: &str) -> Result<()> {
        let code = format!("{:06}", fastrand::u32(0..1_000_000));
        let binding = Binding {
            user_id: user,
            chat_id: chat,
            username: username.into(),
        };
        let mut status = self.status.lock().unwrap();
        status.pairing_pending = true;
        status.message = "Код отправлен ботом. Введите его в приложении".into();
        status.pending = Some(PendingPair {
            binding,
            code: code.clone(),
            deadline: Instant::now() + Duration::from_secs(600),
        });
        drop(status);
        let greeting = format!(
            "👋 <b>Добро пожаловать в AntiAFK</b>\n\n\
             Введите этот код во вкладке Telegram приложения:\n\n\
             <code>{code}</code>\n\n\
             Код действует 10 минут."
        );
        send_message(
            &self.client,
            &self.config.telegram_token,
            chat,
            &greeting,
            true,
            false,
        )
    }
    fn authorized(&self, chat: i64, user: i64) -> bool {
        self.binding
            .lock()
            .unwrap()
            .as_ref()
            .is_some_and(|b| b.chat_id == chat && b.user_id == user)
    }
    fn send(&self, chat: i64, text: &str, html: bool) -> Result<()> {
        send_message(
            &self.client,
            &self.config.telegram_token,
            chat,
            text,
            html,
            true,
        )
    }
    fn send_document(&self, chat: i64, path: &Path) -> Result<()> {
        let form = multipart::Form::new()
            .text("chat_id", chat.to_string())
            .file("document", path)?;
        self.client
            .post(self.url("sendDocument"))
            .multipart(form)
            .send()?
            .error_for_status()?;
        Ok(())
    }
    fn diagnostics(&self) -> Result<PathBuf> {
        let dir = paths::diagnostics_dir();
        fs::create_dir_all(&dir)?;
        let path = dir.join(format!(
            "diagnostics-{}.zip",
            chrono::Local::now().format("%Y%m%d-%H%M%S")
        ));
        let mut zip = ZipWriter::new(File::create(&path)?);
        let options =
            SimpleFileOptions::default().compression_method(zip::CompressionMethod::Deflated);
        let state = serde_json::to_vec_pretty(&*self.runtime.lock().unwrap())?;
        zip.start_file("status.json", options)?;
        zip.write_all(&state)?;
        let mut config = self.config.clone();
        config.telegram_token = "***".into();
        zip.start_file("config.json", options)?;
        zip.write_all(serde_json::to_string_pretty(&config)?.as_bytes())?;
        for source in [
            paths::log_path(),
            paths::diagnostics_dir().join("payday-failure-latest.bmp"),
        ] {
            if source.is_file() {
                zip.start_file(source.file_name().unwrap().to_string_lossy(), options)?;
                let mut file = File::open(source)?;
                let mut bytes = Vec::new();
                file.read_to_end(&mut bytes)?;
                zip.write_all(&bytes)?;
            }
        }
        zip.finish()?;
        Ok(path)
    }
    fn url(&self, method: &str) -> String {
        format!(
            "https://api.telegram.org/bot{}/{}",
            self.config.telegram_token, method
        )
    }
}

fn load_binding(path: &Path) -> Result<Option<Binding>> {
    if !path.is_file() {
        return Ok(None);
    }
    Ok(Some(serde_json::from_str(&fs::read_to_string(path)?)?))
}
fn save_binding(path: &Path, binding: &Binding) -> Result<()> {
    let temporary = path.with_extension("tmp");
    fs::write(&temporary, serde_json::to_string_pretty(binding)? + "\n")
        .context("Не удалось сохранить Telegram-привязку")?;
    fs::rename(temporary, path)?;
    Ok(())
}

fn send_message(
    client: &Client,
    token: &str,
    chat: i64,
    text: &str,
    html: bool,
    show_controls: bool,
) -> Result<()> {
    let reply_markup = reply_markup(show_controls);
    let mut body = json!({
        "chat_id": chat,
        "text": text.chars().take(4000).collect::<String>(),
        "reply_markup": reply_markup,
        "disable_web_page_preview": true
    });
    if html {
        body["parse_mode"] = json!("HTML");
    }
    client
        .post(format!("https://api.telegram.org/bot{token}/sendMessage"))
        .json(&body)
        .send()?
        .error_for_status()?;
    Ok(())
}

fn reply_markup(show_controls: bool) -> Value {
    if show_controls {
        json!({"keyboard":[["▶️ Запустить","⏹ Остановить"],["📊 Состояние","⚡ Цикл сейчас"],["🍽 Поесть сейчас","⏱ Проверить PayDay"],["📦 Диагностика","🔐 Отвязать"]],"resize_keyboard":true,"is_persistent":true,"input_field_placeholder":"Выберите действие AntiAFK"})
    } else {
        json!({"remove_keyboard": true})
    }
}

#[cfg(test)]
mod tests {
    use super::reply_markup;

    #[test]
    fn controls_are_hidden_until_pairing_is_confirmed() {
        assert_eq!(reply_markup(false)["remove_keyboard"], true);
        assert!(reply_markup(false).get("keyboard").is_none());

        let controls = reply_markup(true);
        assert_eq!(controls["keyboard"][0][0], "▶️ Запустить");
        assert_eq!(controls["keyboard"][2][0], "🍽 Поесть сейчас");
        assert_eq!(controls["keyboard"][2][1], "⏱ Проверить PayDay");
        assert_eq!(controls["keyboard"][3][1], "🔐 Отвязать");
    }
}
