"""Filesystem locations shared by the desktop application."""

from __future__ import annotations

import sys
from pathlib import Path


PROJECT_DIR = (
    Path(sys.executable).resolve().parent
    if getattr(sys, "frozen", False)
    else Path(__file__).resolve().parent.parent
)
CONFIG_PATH = PROJECT_DIR / "config.json"
LOG_PATH = PROJECT_DIR / "anti_afk.log"
TELEGRAM_BINDING_PATH = PROJECT_DIR / "telegram_binding.json"
DIAGNOSTICS_DIR = PROJECT_DIR / "diagnostics"
CUSTOM_PROFILE_PATH = PROJECT_DIR / "ui_profile.json"
