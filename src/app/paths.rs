//! Application data and diagnostic path resolution.

use std::path::PathBuf;

pub fn app_dir() -> PathBuf {
    std::env::current_exe()
        .ok()
        .and_then(|path| path.parent().map(ToOwned::to_owned))
        .or_else(|| std::env::current_dir().ok())
        .unwrap_or_else(|| PathBuf::from("."))
}

pub fn config_path() -> PathBuf {
    app_dir().join("config.json")
}
pub fn log_path() -> PathBuf {
    app_dir().join("anti_afk.log")
}
pub fn binding_path() -> PathBuf {
    app_dir().join("telegram_binding.json")
}
pub fn diagnostics_dir() -> PathBuf {
    app_dir().join("diagnostics")
}
