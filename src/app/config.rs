//! Persistent application configuration and validation.

use anyhow::{Context, Result, bail};
use serde::{Deserialize, Deserializer, Serialize};
use std::{
    fs,
    path::{Path, PathBuf},
};

use crate::paths;

fn default_window_title() -> String {
    "Majestic Multiplayer".into()
}
fn default_launcher_title() -> String {
    "Majestic Launcher".into()
}
fn f120() -> f64 {
    120.0
}
fn f180() -> f64 {
    180.0
}
fn f15() -> f64 {
    1.5
}
fn f25() -> f64 {
    2.5
}
fn f25sec() -> f64 {
    25.0
}
fn f008() -> f64 {
    0.08
}
fn f018() -> f64 {
    0.18
}
fn f30() -> f64 {
    30.0
}
fn f45() -> f64 {
    45.0
}
fn f75() -> f64 {
    75.0
}
fn f45s() -> f64 {
    4.5
}
fn f02() -> f64 {
    0.2
}
fn f600() -> f64 {
    600.0
}
fn f120_vitals() -> f64 {
    120.0
}
fn f6() -> f64 {
    6.0
}
fn f0025() -> f64 {
    0.025
}
fn f018t() -> f64 {
    0.18
}
fn yes() -> bool {
    true
}
fn default_inventory() -> String {
    "I".into()
}
fn default_tablet() -> String {
    "INSERT".into()
}
fn default_phone() -> String {
    "PAGEUP".into()
}
fn default_ration_use() -> String {
    "E".into()
}
fn builtin() -> String {
    "builtin".into()
}
fn templates() -> String {
    "spawn_templates.json".into()
}

#[derive(Debug, Default, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum VitalsLayout {
    #[default]
    Standard,
    CortezRonin,
}

impl VitalsLayout {
    pub fn label(self) -> &'static str {
        match self {
            Self::Standard => "Стандартный Majestic RP",
            Self::CortezRonin => "Cortez Redux Ronin Project",
        }
    }

    pub fn alternate(self) -> Self {
        match self {
            Self::Standard => Self::CortezRonin,
            Self::CortezRonin => Self::Standard,
        }
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(default, deny_unknown_fields)]
pub struct Config {
    #[serde(default = "default_window_title")]
    pub window_title: String,
    pub launcher_path: String,
    #[serde(default = "default_launcher_title")]
    pub launcher_title: String,
    #[serde(default = "f120")]
    pub cycle_min_seconds: f64,
    #[serde(default = "f180")]
    pub cycle_max_seconds: f64,
    #[serde(default = "f15")]
    pub walk_min_seconds: f64,
    #[serde(default = "f25")]
    pub walk_max_seconds: f64,
    #[serde(default = "f008")]
    pub turn_min_seconds: f64,
    #[serde(default = "f018")]
    pub turn_max_seconds: f64,
    #[serde(default = "f25sec")]
    pub background_min_seconds: f64,
    #[serde(default = "f30")]
    pub background_max_seconds: f64,
    #[serde(default = "f45")]
    pub restricted_retry_min_seconds: f64,
    #[serde(default = "f75")]
    pub restricted_retry_max_seconds: f64,
    #[serde(default = "f15")]
    pub tablet_open_seconds: f64,
    #[serde(default = "f45s")]
    pub marketplace_open_seconds: f64,
    #[serde(default = "f02")]
    pub timing_jitter_ratio: f64,
    #[serde(default = "yes")]
    pub payday_check_enabled: bool,
    #[serde(default = "f600")]
    pub payday_check_interval_seconds: f64,
    #[serde(default = "f15")]
    pub payday_menu_open_seconds: f64,
    #[serde(default = "yes")]
    pub auto_consume_enabled: bool,
    pub vitals_layout: VitalsLayout,
    #[serde(default = "f120_vitals")]
    pub vitals_check_interval_seconds: f64,
    #[serde(default = "f6")]
    pub consume_wait_timeout_seconds: f64,
    #[serde(default = "default_tablet")]
    pub tablet_key: String,
    #[serde(default = "default_inventory")]
    pub inventory_key: String,
    pub inventory_key_confirmed: bool,
    #[serde(default = "default_phone")]
    pub phone_close_key: String,
    #[serde(default = "default_ration_use")]
    pub ration_use_key: String,
    #[serde(default = "yes")]
    pub auto_login: bool,
    #[serde(default = "one")]
    pub character_slot: u8,
    pub spawn_index: usize,
    #[serde(default = "f0025")]
    pub aspect_tolerance: f64,
    #[serde(default = "yes")]
    pub accept_any_aspect_ratio: bool,
    #[serde(default = "yes")]
    pub require_borderless_fullscreen: bool,
    pub telegram_enabled: bool,
    pub telegram_token: String,
    #[serde(default = "yes")]
    pub emergency_hotkey_enabled: bool,
    #[serde(default = "f120")]
    pub unknown_state_timeout_seconds: f64,
    #[serde(default = "f30")]
    pub diagnostic_capture_interval_seconds: f64,
    pub ui_profile_path: String,
    #[serde(default = "builtin")]
    pub ui_profile_mode: String,
    #[serde(default, deserialize_with = "null_vec")]
    pub spawn_priority: Vec<String>,
    #[serde(default = "templates")]
    pub spawn_template_path: String,
    #[serde(default = "f018t")]
    pub spawn_match_threshold: f64,
    #[serde(default = "yes")]
    pub minimize_to_tray: bool,
    #[serde(default, deserialize_with = "null_vec")]
    pub safety_probes: Vec<SafetyProbe>,
}

fn null_vec<'de, D, T>(deserializer: D) -> Result<Vec<T>, D::Error>
where
    D: Deserializer<'de>,
    T: Deserialize<'de>,
{
    Ok(Option::<Vec<T>>::deserialize(deserializer)?.unwrap_or_default())
}

const fn one() -> u8 {
    1
}

#[derive(Debug, Clone, Serialize, Deserialize, Default)]
pub struct SafetyProbe {
    pub label: String,
    pub point: [i32; 2],
    pub color: [u8; 3],
    #[serde(default = "default_tolerance")]
    pub tolerance: u8,
}
const fn default_tolerance() -> u8 {
    25
}

impl Default for Config {
    fn default() -> Self {
        Self {
            window_title: default_window_title(),
            launcher_path: String::new(),
            launcher_title: default_launcher_title(),
            cycle_min_seconds: f120(),
            cycle_max_seconds: f180(),
            walk_min_seconds: f15(),
            walk_max_seconds: f25(),
            turn_min_seconds: f008(),
            turn_max_seconds: f018(),
            background_min_seconds: f25sec(),
            background_max_seconds: f30(),
            restricted_retry_min_seconds: f45(),
            restricted_retry_max_seconds: f75(),
            tablet_open_seconds: f15(),
            marketplace_open_seconds: f45s(),
            timing_jitter_ratio: f02(),
            payday_check_enabled: true,
            payday_check_interval_seconds: f600(),
            payday_menu_open_seconds: f15(),
            auto_consume_enabled: true,
            vitals_layout: VitalsLayout::default(),
            vitals_check_interval_seconds: f120_vitals(),
            consume_wait_timeout_seconds: f6(),
            tablet_key: default_tablet(),
            inventory_key: default_inventory(),
            inventory_key_confirmed: false,
            phone_close_key: default_phone(),
            ration_use_key: default_ration_use(),
            auto_login: true,
            character_slot: 1,
            spawn_index: 0,
            aspect_tolerance: f0025(),
            accept_any_aspect_ratio: true,
            require_borderless_fullscreen: true,
            telegram_enabled: false,
            telegram_token: String::new(),
            emergency_hotkey_enabled: true,
            unknown_state_timeout_seconds: f120(),
            diagnostic_capture_interval_seconds: f30(),
            ui_profile_path: String::new(),
            ui_profile_mode: builtin(),
            spawn_priority: Vec::new(),
            spawn_template_path: templates(),
            spawn_match_threshold: f018t(),
            minimize_to_tray: true,
            safety_probes: Vec::new(),
        }
    }
}

impl Config {
    pub fn load() -> Result<Self> {
        Self::load_from(&paths::config_path())
    }

    pub fn load_from(path: &Path) -> Result<Self> {
        if !path.exists() {
            let config = Self::default();
            config.save_to(path)?;
            return Ok(config);
        }
        let text = fs::read_to_string(path)
            .with_context(|| format!("Не удалось прочитать {}", path.display()))?;
        let config: Self = serde_json::from_str(&text).context("Некорректный config.json")?;
        config.validate()?;
        Ok(config)
    }

    pub fn save(&self) -> Result<()> {
        self.save_to(&paths::config_path())
    }

    pub fn save_to(&self, path: &Path) -> Result<()> {
        self.validate()?;
        let temporary = path.with_extension("json.tmp");
        fs::write(&temporary, serde_json::to_string_pretty(self)? + "\n")?;
        fs::rename(&temporary, path)?;
        Ok(())
    }

    pub fn validate(&self) -> Result<()> {
        if self.window_title.trim().is_empty() {
            bail!("window_title не может быть пустым");
        }
        for (min, max, name) in [
            (self.cycle_min_seconds, self.cycle_max_seconds, "cycle"),
            (self.walk_min_seconds, self.walk_max_seconds, "walk"),
            (self.turn_min_seconds, self.turn_max_seconds, "turn"),
            (
                self.background_min_seconds,
                self.background_max_seconds,
                "background",
            ),
            (
                self.restricted_retry_min_seconds,
                self.restricted_retry_max_seconds,
                "restricted_retry",
            ),
        ] {
            if min <= 0.0 || max < min {
                bail!("Некорректный диапазон {name}: {min}..{max}");
            }
        }
        if self.cycle_max_seconds > 180.0 {
            bail!("Пауза цикла не может превышать 180 секунд");
        }
        if !(0.0..=0.5).contains(&self.timing_jitter_ratio) {
            bail!("Разброс таймингов должен быть 0..0.5");
        }
        if self.payday_check_enabled && self.payday_check_interval_seconds < 60.0 {
            bail!("PayDay проверяется не чаще раза в минуту");
        }
        if self.vitals_check_interval_seconds < 30.0 {
            bail!("Показатели проверяются не чаще раза в 30 секунд");
        }
        if !(2.0..=20.0).contains(&self.consume_wait_timeout_seconds) {
            bail!("Ожидание употребления ИРП должно быть от 2 до 20 секунд");
        }
        for (label, key) in [
            ("планшета", &self.tablet_key),
            ("инвентаря", &self.inventory_key),
            ("телефона", &self.phone_close_key),
            ("использования ИРП", &self.ration_use_key),
        ] {
            if !is_supported_key_name(key) {
                bail!("Некорректная клавиша {label}");
            }
        }
        if !(1..=3).contains(&self.character_slot) {
            bail!("Персонаж должен быть 1, 2 или 3");
        }
        if self.telegram_enabled && self.telegram_token.trim().is_empty() {
            bail!("Укажите токен Telegram");
        }
        if !matches!(
            self.ui_profile_mode.as_str(),
            "builtin" | "custom" | "verify"
        ) {
            bail!("Режим профиля: builtin, custom или verify");
        }
        if !(0.0..=1.0).contains(&self.spawn_match_threshold) || self.spawn_match_threshold == 0.0 {
            bail!("Порог spawn должен быть 0..1");
        }
        Ok(())
    }
}

pub const SPECIAL_KEYS: &[&str] = &[
    "TAB",
    "SPACE",
    "ENTER",
    "BACKSPACE",
    "SHIFT",
    "CTRL",
    "ALT",
    "CAPSLOCK",
    "ESCAPE",
    "PAUSE",
    "PAGEUP",
    "PAGEDOWN",
    "END",
    "HOME",
    "LEFT",
    "UP",
    "RIGHT",
    "DOWN",
    "PRINTSCREEN",
    "INSERT",
    "DELETE",
    "LWIN",
    "RWIN",
    "MENU",
    "NUMPAD0",
    "NUMPAD1",
    "NUMPAD2",
    "NUMPAD3",
    "NUMPAD4",
    "NUMPAD5",
    "NUMPAD6",
    "NUMPAD7",
    "NUMPAD8",
    "NUMPAD9",
    "MULTIPLY",
    "ADD",
    "SUBTRACT",
    "DECIMAL",
    "DIVIDE",
    "NUMLOCK",
    "SCROLLLOCK",
    "F1",
    "F2",
    "F3",
    "F4",
    "F5",
    "F6",
    "F7",
    "F8",
    "F9",
    "F10",
    "F11",
    "F12",
];

pub fn is_supported_key_name(name: &str) -> bool {
    let value = name.trim().to_ascii_uppercase();
    (value.len() == 1 && value.as_bytes()[0].is_ascii_alphanumeric())
        || SPECIAL_KEYS.contains(&value.as_str())
}

pub fn launcher_candidates(configured: &str) -> Vec<PathBuf> {
    let mut result = Vec::new();
    if !configured.trim().is_empty() {
        result.push(PathBuf::from(configured));
    }
    for variable in [
        "LOCALAPPDATA",
        "APPDATA",
        "ProgramFiles",
        "ProgramFiles(x86)",
        "ProgramData",
        "USERPROFILE",
    ] {
        let Ok(value) = std::env::var(variable) else {
            continue;
        };
        let root = PathBuf::from(value);
        for directory in [
            "MajesticLauncher",
            "Majestic Launcher",
            "Programs/Majestic Launcher",
            "Games/Majestic Launcher",
            "Desktop/Majestic Launcher",
        ] {
            result.push(root.join(directory).join("Majestic Launcher.exe"));
            result.push(root.join(directory).join("MajesticLauncher.exe"));
        }
    }
    for letter in b'C'..=b'Z' {
        let root = PathBuf::from(format!("{}:\\", letter as char));
        if !root.exists() {
            continue;
        }
        for directory in [
            "MajesticLauncher",
            "Majestic Launcher",
            "Games\\Majestic Launcher",
        ] {
            result.push(root.join(directory).join("Majestic Launcher.exe"));
            result.push(root.join(directory).join("MajesticLauncher.exe"));
        }
    }
    result
}

pub fn discover_launcher(configured: &str) -> Option<PathBuf> {
    launcher_candidates(configured).into_iter().find(|path| {
        path.is_file() && matches!(path.file_name().and_then(|v| v.to_str()), Some(name) if name.eq_ignore_ascii_case("Majestic Launcher.exe") || name.eq_ignore_ascii_case("MajesticLauncher.exe"))
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn validates_defaults_and_special_keys() {
        let config = Config::default();
        config.validate().unwrap();
        assert_eq!(config.tablet_key, "INSERT");
        assert_eq!(config.inventory_key, "I");
        assert_eq!(config.phone_close_key, "PAGEUP");
        assert_eq!(config.ration_use_key, "E");
        assert!(is_supported_key_name("TAB"));
        assert!(is_supported_key_name("pageup"));
        assert!(!is_supported_key_name("SPACE BAR"));
    }

    #[test]
    fn rejects_long_cycle() {
        let config = Config {
            cycle_max_seconds: 181.0,
            ..Config::default()
        };
        assert!(config.validate().is_err());
    }

    #[test]
    fn accepts_nullable_lists_from_python_config() {
        let value = serde_json::json!({
            "spawn_priority": null,
            "safety_probes": null
        });
        let config: Config = serde_json::from_value(value).unwrap();
        assert!(config.spawn_priority.is_empty());
        assert!(config.safety_probes.is_empty());
        assert_eq!(config.tablet_key, "INSERT");
        assert_eq!(config.ration_use_key, "E");
    }

    #[test]
    fn persists_vitals_layout_and_defaults_for_existing_configs() {
        let legacy: Config = serde_json::from_str("{}").unwrap();
        assert_eq!(legacy.vitals_layout, VitalsLayout::Standard);
        let new: Config = serde_json::from_str(r#"{"vitals_layout":"cortez_ronin"}"#).unwrap();
        assert_eq!(new.vitals_layout, VitalsLayout::CortezRonin);
        assert_eq!(
            serde_json::to_value(new).unwrap()["vitals_layout"],
            "cortez_ronin"
        );
    }
}
