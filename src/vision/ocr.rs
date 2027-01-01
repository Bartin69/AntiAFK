//! Windows Runtime OCR and player-vitals extraction.

use anyhow::{Context, Result};
use image::{GrayImage, Luma, RgbImage, imageops::FilterType};
use regex::Regex;
use std::{fs, path::Path};
use windows::{
    Globalization::Language,
    Graphics::Imaging::BitmapDecoder,
    Media::Ocr::OcrEngine,
    Storage::{FileAccessMode, StorageFile},
    Win32::System::WinRT::{RO_INIT_MULTITHREADED, RoInitialize},
    core::HSTRING,
};

use super::vitals::{Indicator, InventoryIndicators};

#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct PlayerVitals {
    pub health: Option<u8>,
    pub food: Option<u8>,
    pub water: Option<u8>,
}
impl PlayerVitals {
    pub fn complete(&self) -> bool {
        self.health.is_some() && self.food.is_some() && self.water.is_some()
    }
}

#[derive(Debug, Clone)]
pub struct OcrWord {
    pub text: String,
    pub x: i32,
    pub y: i32,
    pub width: i32,
    pub height: i32,
}
impl OcrWord {
    pub fn center(&self) -> [i32; 2] {
        [self.x + self.width / 2, self.y + self.height / 2]
    }
}

#[derive(Debug, Clone, Default)]
pub struct OcrSnapshot {
    pub text: String,
    pub words: Vec<OcrWord>,
}

pub fn recognize_image(path: &Path, language: &str) -> Result<OcrSnapshot> {
    unsafe {
        let _ = RoInitialize(RO_INIT_MULTITHREADED);
    }
    let language = Language::CreateLanguage(&HSTRING::from(language))
        .context("Язык Windows OCR недоступен")?;
    let engine = if OcrEngine::IsLanguageSupported(&language).unwrap_or(false) {
        OcrEngine::TryCreateFromLanguage(&language)
    } else {
        OcrEngine::TryCreateFromUserProfileLanguages()
    }
    .context("Windows OCR не поддерживает выбранный язык")?;
    let absolute =
        fs::canonicalize(path).with_context(|| format!("Нет файла OCR: {}", path.display()))?;
    let absolute = path_for_winrt(&absolute);
    let file = StorageFile::GetFileFromPathAsync(&HSTRING::from(absolute.as_str()))?.join()?;
    let stream = file.OpenAsync(FileAccessMode::Read)?.join()?;
    let decoder = BitmapDecoder::CreateAsync(&stream)?.join()?;
    let bitmap = decoder.GetSoftwareBitmapAsync()?.join()?;
    let result = engine.RecognizeAsync(&bitmap)?.join()?;
    let mut snapshot = OcrSnapshot {
        text: result.Text()?.to_string_lossy(),
        words: Vec::new(),
    };
    let lines = result.Lines()?;
    for line_index in 0..lines.Size()? {
        let line = lines.GetAt(line_index)?;
        let words = line.Words()?;
        for word_index in 0..words.Size()? {
            let word = words.GetAt(word_index)?;
            let rect = word.BoundingRect()?;
            snapshot.words.push(OcrWord {
                text: word.Text()?.to_string_lossy(),
                x: rect.X.round() as i32,
                y: rect.Y.round() as i32,
                width: rect.Width.round() as i32,
                height: rect.Height.round() as i32,
            });
        }
    }
    Ok(snapshot)
}

fn path_for_winrt(path: &Path) -> String {
    let path = path.to_string_lossy();
    if let Some(rest) = path.strip_prefix("\\\\?\\UNC\\") {
        format!("\\\\{rest}")
    } else if let Some(rest) = path.strip_prefix("\\\\?\\") {
        rest.to_owned()
    } else {
        path.into_owned()
    }
}

pub fn find_text_center(snapshot: &OcrSnapshot, candidates: &[&str]) -> Option<[i32; 2]> {
    let candidates: Vec<String> = candidates.iter().map(|value| normalize(value)).collect();
    snapshot
        .words
        .iter()
        .find(|word| {
            let actual = normalize(&word.text);
            candidates
                .iter()
                .any(|wanted| actual == *wanted || actual.contains(wanted))
        })
        .map(OcrWord::center)
}

pub fn parse_payday_minutes(text: &str) -> Option<u8> {
    let normalized = normalize(text).replace('з', "3");
    let expressions = [
        r"(?s)(?:время\s+до\s+зарплаты|pay\s*day)[^0-9]{0,100}([0-9]{1,3})\s*(?:мин|min)",
        r"\b([0-9]{1,3})\s*(?:минут(?:а|ы)?|мин\.?|minutes?)\b",
    ];
    expressions.iter().find_map(|pattern| {
        Regex::new(pattern)
            .ok()?
            .captures(&normalized)?
            .get(1)?
            .as_str()
            .parse::<u8>()
            .ok()
            .filter(|v| *v <= 120)
    })
}

pub fn parse_payday_snapshot(snapshot: &OcrSnapshot) -> Option<u8> {
    if let Some(value) = parse_payday_minutes(&snapshot.text) {
        return Some(value);
    }
    let mut candidates = Vec::new();
    for number in &snapshot.words {
        let Ok(value) = number.text.trim().replace('з', "3").parse::<u8>() else {
            continue;
        };
        if value > 60 {
            continue;
        }
        let number_right = number.x + number.width;
        for label in &snapshot.words {
            let text = normalize(&label.text);
            let minute = text.starts_with("мин")
                || text.starts_with("min")
                || text.starts_with("mh")
                || label.text.matches('�').count() >= 3;
            if minute
                && (0..=90).contains(&(label.x - number_right))
                && ((label.y + label.height / 2) - (number.y + number.height / 2)).abs()
                    <= number.height.max(label.height)
            {
                candidates.push((number.height.max(label.height), value));
            }
        }
    }
    candidates
        .into_iter()
        .max_by_key(|item| item.0)
        .map(|item| item.1)
}

pub fn best_vitals(source: &RgbImage, indicators: InventoryIndicators) -> PlayerVitals {
    let readings = indicators.readings(source);
    let mut values = readings.map(|reading| reading.map(|(value, _)| value));
    // Digits refine a visible track. Don't associate unrelated inventory
    // numbers with a hidden track when a tooltip covers it.
    if readings.iter().any(Option::is_some) {
        let temp = std::env::temp_dir().join(format!("antiafk-vitals-{}", fastrand::u64(..)));
        if fs::create_dir(&temp).is_ok() {
            for (index, reading) in readings.into_iter().enumerate() {
                let (left, right, color, tolerance) = indicators.digits(source, index);
                if let Some((fill, row)) = reading
                    && let Some(digit) =
                        read_vital_digit(source, [left, right], row, color, &temp.join("digit.png"))
                    && digit.abs_diff(fill) <= tolerance
                    && (digit == 0) == (fill == 0)
                {
                    values[index] = Some(digit);
                }
            }
            let _ = fs::remove_dir_all(&temp);
        }
    }
    player_vitals(values)
}

pub fn vitals_from_fill(source: &RgbImage, indicators: InventoryIndicators) -> PlayerVitals {
    player_vitals(
        indicators
            .readings(source)
            .map(|reading| reading.map(|(value, _)| value)),
    )
}

fn player_vitals([food, water, health]: [Option<u8>; 3]) -> PlayerVitals {
    PlayerVitals {
        health,
        food,
        water,
    }
}

fn read_vital_digit(
    source: &RgbImage,
    [left, right]: [u32; 2],
    row: u32,
    color: Option<Indicator>,
    path: &Path,
) -> Option<u8> {
    let radius = (10 * source.height() / 1080).max(4);
    let gray = GrayImage::from_fn(right - left, radius * 2, |x, y| {
        let pixel = source.get_pixel(left + x, row - radius + y).0;
        let foreground = color.map_or_else(
            || image::Pixel::to_luma(&image::Rgb(pixel)).0[0] >= 175,
            |color| color.fill(pixel),
        );
        Luma([if foreground { 0 } else { 255 }])
    });
    let resized = image::imageops::resize(&gray, 210, 120, FilterType::Lanczos3);
    let mut canvas = GrayImage::from_pixel(234, 144, Luma([255]));
    image::imageops::overlay(&mut canvas, &resized, 12, 12);
    canvas.save(path).ok()?;
    recognize_image(path, "en-US")
        .ok()?
        .text
        .trim()
        .parse::<u8>()
        .ok()
        .filter(|value| *value <= 100)
}

fn normalize(value: &str) -> String {
    value
        .to_lowercase()
        .replace('ё', "е")
        .split_whitespace()
        .collect::<Vec<_>>()
        .join(" ")
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn removes_verbatim_prefix_for_windows_runtime() {
        assert_eq!(
            path_for_winrt(Path::new(r"\\?\C:\AntiAFK\diagnostics\payday.bmp")),
            r"C:\AntiAFK\diagnostics\payday.bmp"
        );
        assert_eq!(
            path_for_winrt(Path::new(r"\\?\UNC\server\share\payday.bmp")),
            r"\\server\share\payday.bmp"
        );
    }

    #[test]
    fn parses_payday_text() {
        assert_eq!(parse_payday_minutes("Время до зарплаты 26 минут"), Some(26));
        assert_eq!(parse_payday_minutes("PayDay: З min"), Some(3));
        assert_eq!(parse_payday_minutes("FPS 60"), None);
    }
}
