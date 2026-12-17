//! Resolution-independent UI coordinate profiles.

use anyhow::{Context, Result, bail};
use serde::{Deserialize, Serialize};
use std::{collections::BTreeMap, fs, path::Path};

pub type Point = [i32; 2];
pub type ProfileColor = [i32; 4];

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(default)]
pub struct UiProfile {
    pub name: String,
    pub base_width: i32,
    pub base_height: i32,
    pub points: BTreeMap<String, Point>,
    pub colors: BTreeMap<String, ProfileColor>,
    pub spawn_pitch: i32,
    pub spawn_radius: i32,
    pub launcher_base_width: i32,
    pub launcher_base_height: i32,
    pub launcher_points: BTreeMap<String, Point>,
}

impl Default for UiProfile {
    fn default() -> Self {
        let points: BTreeMap<String, Point> = [
            ("pre_start_probe", [634, 216]),
            ("screen_center", [960, 540]),
            ("character_select_probe", [1870, 52]),
            ("character_1", [594, 933]),
            ("character_1_confirm", [593, 993]),
            ("character_2", [982, 929]),
            ("character_2_confirm", [959, 993]),
            ("character_3", [1333, 927]),
            ("character_3_confirm", [1323, 993]),
            ("character_3_locked_probe", [1226, 1000]),
            ("hud_probe", [1823, 27]),
            ("marketplace_probe", [1770, 34]),
            ("marketplace_icon", [1224, 167]),
            ("marketplace_exit", [92, 1018]),
            ("ration_slot_lower", [1453, 968]),
            ("ration_slot_upper", [1453, 852]),
            ("warning_probe_start", [770, 436]),
            ("warning_probe_end", [781, 439]),
            ("warning_close", [1084, 630]),
            ("spawn_center", [960, 965]),
            ("payday_character", [150, 111]),
            ("payday_character_chevron_top", [254, 109]),
            ("payday_character_chevron_bottom", [254, 113]),
            ("payday_main", [163, 165]),
            ("map_selected_left_probe", [100, 230]),
            ("map_selected_right_probe", [600, 230]),
            ("map_information_probe", [960, 230]),
            ("map_canvas_probe", [1000, 250]),
            ("pause_information_left_probe", [760, 230]),
            ("pause_information_right_probe", [1200, 230]),
            ("pause_settings_left_probe", [1400, 230]),
            ("pause_settings_right_probe", [1800, 230]),
            ("shutdown_notice_left_probe", [650, 440]),
            ("shutdown_notice_center_probe", [960, 540]),
            ("shutdown_notice_right_probe", [1280, 600]),
            ("shutdown_notice_button_probe", [1230, 580]),
            ("shutdown_notice_close", [1230, 580]),
            ("hospital_background_top_probe", [940, 450]),
            ("hospital_background_center_probe", [960, 520]),
            ("hospital_left_button_probe", [800, 580]),
            ("hospital_right_button_probe", [1050, 580]),
            ("hospital_outside_left_probe", [690, 500]),
            ("hospital_outside_right_probe", [1230, 500]),
            ("phone_left_border_probe", [1580, 400]),
            ("phone_right_border_probe", [1880, 540]),
            ("phone_screen_top_probe", [1700, 500]),
            ("phone_screen_center_probe", [1700, 900]),
            ("phone_screen_bottom_probe", [1700, 1000]),
            ("disconnect_modal_probe", [960, 860]),
            ("disconnect_button_probe", [900, 930]),
            ("disconnect_icon_probe", [710, 846]),
            ("disconnect_outside_left_probe", [650, 900]),
            ("disconnect_outside_right_probe", [1250, 900]),
        ]
        .into_iter()
        .map(|(k, v)| (k.to_owned(), v))
        .collect();
        let colors = BTreeMap::from([
            ("pre_start".into(), [255, 0, 126, 40]),
            ("character_select".into(), [232, 28, 90, 40]),
            ("character_3_locked".into(), [232, 28, 90, 30]),
            ("hud".into(), [255, 255, 255, 35]),
        ]);
        Self {
            name: "majestic".into(),
            base_width: 1920,
            base_height: 1080,
            points,
            colors,
            spawn_pitch: 96,
            spawn_radius: 30,
            launcher_base_width: 1160,
            launcher_base_height: 737,
            launcher_points: BTreeMap::from([
                ("project".into(), [50, 132]),
                ("login".into(), [540, 317]),
            ]),
        }
    }
}

impl UiProfile {
    pub fn load(mode: &str, path: &str) -> Result<Self> {
        let default = Self::default();
        if mode == "builtin" || path.trim().is_empty() {
            return Ok(default);
        }
        let text = fs::read_to_string(path)
            .with_context(|| format!("Не удалось прочитать профиль {path}"))?;
        let mut custom: UiProfile =
            serde_json::from_str(&text).context("Некорректный профиль интерфейса")?;
        custom.merge_missing(&default);
        custom.validate()?;
        Ok(custom)
    }

    fn merge_missing(&mut self, default: &Self) {
        for (key, value) in &default.points {
            self.points.entry(key.clone()).or_insert(*value);
        }
        for (key, value) in &default.colors {
            self.colors.entry(key.clone()).or_insert(*value);
        }
        for (key, value) in &default.launcher_points {
            self.launcher_points.entry(key.clone()).or_insert(*value);
        }
    }

    pub fn validate(&self) -> Result<()> {
        if self.base_width <= 0 || self.base_height <= 0 {
            bail!("Размер профиля должен быть положительным");
        }
        let default = Self::default();
        for key in default.points.keys() {
            if !self.points.contains_key(key) {
                bail!("В профиле отсутствует точка {key}");
            }
        }
        for key in default.colors.keys() {
            if !self.colors.contains_key(key) {
                bail!("В профиле отсутствует цвет {key}");
            }
        }
        Ok(())
    }

    pub fn point(&self, name: &str, width: i32, height: i32) -> Point {
        let source = self.points.get(name).copied().unwrap_or([0, 0]);
        [
            (source[0] as f64 * width as f64 / self.base_width as f64).round() as i32,
            (source[1] as f64 * height as f64 / self.base_height as f64).round() as i32,
        ]
    }

    pub fn launcher_point(&self, name: &str, width: i32, height: i32) -> Point {
        let source = self.launcher_points.get(name).copied().unwrap_or([0, 0]);
        [
            (source[0] as f64 * width as f64 / self.launcher_base_width as f64).round() as i32,
            (source[1] as f64 * height as f64 / self.launcher_base_height as f64).round() as i32,
        ]
    }

    pub fn save(&self, path: &Path) -> Result<()> {
        fs::write(path, serde_json::to_string_pretty(self)? + "\n")?;
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::UiProfile;

    #[test]
    fn upgrades_legacy_profile_with_new_points() {
        let default = UiProfile::default();
        let mut legacy = default.clone();
        legacy.points.remove("marketplace_exit");
        legacy.merge_missing(&default);
        assert_eq!(legacy.points["marketplace_exit"], [92, 1018]);
        assert!(legacy.validate().is_ok());
    }
}
