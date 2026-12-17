//! Windows Runtime OCR and player-vitals extraction.

use anyhow::{Context, Result, bail};
use image::{DynamicImage, GrayImage, ImageBuffer, Luma, imageops::FilterType};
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

pub fn parse_vitals_bars_image(path: &Path) -> Result<Option<PlayerVitals>> {
    let source = image::open(path)
        .with_context(|| format!("Не удалось открыть {}", path.display()))?
        .to_rgb8();
    let (width, height) = source.dimensions();
    let left = (812.0 * width as f64 / 1920.0).round() as u32;
    let right = (1099.0 * width as f64 / 1920.0).round() as u32;
    if right <= left {
        return Ok(None);
    }
    let fields = [("food", 494u32), ("water", 521u32), ("health", 548u32)];
    let mut values = [0u8; 3];
    for (field_index, (field, reference_y)) in fields.iter().enumerate() {
        let y = (*reference_y as f64 * height as f64 / 1080.0).round() as u32;
        if y >= height {
            return Ok(None);
        }
        let fill = |[r, g, b]: [u8; 3]| match *field {
            "food" => r >= 170 && g >= 105 && b <= 120,
            "water" => b >= 160 && g >= 95 && r <= 130,
            _ => r >= 170 && g <= 130 && b <= 130,
        };
        let neutral = |[r, g, b]: [u8; 3]| {
            r.max(g).max(b) - r.min(g).min(b) <= 16
                && (30..=105).contains(&((r as u16 + g as u16 + b as u16) / 3))
        };
        let colors: Vec<[u8; 3]> = (left..=right).map(|x| source.get_pixel(x, y).0).collect();
        if colors.iter().filter(|c| fill(**c) || neutral(**c)).count() as f64
            / (colors.len() as f64)
            < 0.88
        {
            return Ok(None);
        }
        let last = colors
            .iter()
            .rposition(|c| fill(*c))
            .map_or(0, |index| index + 1);
        values[field_index] = ((last as f64 / colors.len() as f64 * 100.0).round() as u8).min(100);
    }

    // Verify the bar result with the printed digits. A missed digit does not
    // invalidate a reliable bar, while a large mismatch is recorded in logs.
    let mut digits = [None; 3];
    let digit_pattern = Regex::new(r"\b(100|[0-9]{1,2})\b").expect("valid digit regex");
    let temp_root = std::env::temp_dir().join(format!("antiafk-vitals-{}", fastrand::u64(..)));
    fs::create_dir_all(&temp_root)?;
    for (index, (_, reference_y)) in fields.iter().enumerate() {
        let x0 = (1120.0 * width as f64 / 1920.0).round() as u32;
        let x1 = (1146.0 * width as f64 / 1920.0).round() as u32;
        let y0 = ((*reference_y - 10) as f64 * height as f64 / 1080.0).round() as u32;
        let y1 = ((*reference_y + 10) as f64 * height as f64 / 1080.0).round() as u32;
        if x1 <= width && y1 <= height && x1 > x0 && y1 > y0 {
            let glyph = image::imageops::crop_imm(&source, x0, y0, x1 - x0, y1 - y0).to_image();
            let gray = DynamicImage::ImageRgb8(glyph).to_luma8();
            let resized = image::imageops::resize(&gray, 312, 240, FilterType::Lanczos3);
            let mut canvas: GrayImage = ImageBuffer::from_pixel(1200, 720, Luma([0]));
            image::imageops::overlay(&mut canvas, &resized, 444, 240);
            let digit_path = temp_root.join(format!("digit-{index}.png"));
            canvas.save(&digit_path)?;
            if let Ok(snapshot) = recognize_image(&digit_path, "en-US") {
                digits[index] = digit_pattern
                    .captures(&snapshot.text)
                    .and_then(|c| c.get(1))
                    .and_then(|m| m.as_str().parse::<u8>().ok());
            }
        }
    }
    let _ = fs::remove_dir_all(&temp_root);
    for index in 0..3 {
        if let Some(digit) = digits[index] {
            if digit.abs_diff(values[index]) <= 2 {
                values[index] = digit;
            } else {
                log::warn!("Vitals mismatch: bar={}, digit={}", values[index], digit);
            }
        }
    }
    Ok(Some(PlayerVitals {
        food: Some(values[0]),
        water: Some(values[1]),
        health: Some(values[2]),
    }))
}

pub fn parse_vitals_snapshot(snapshot: &OcrSnapshot) -> PlayerVitals {
    let aliases = [
        (
            "health",
            ["здоровье", "health", "hp", "3aopobbe", "zaopobbe"],
        ),
        ("food", ["еда", "голод", "сытость", "food", "hunger"]),
        ("water", ["вода", "жажда", "water", "thirst", "boaa"]),
    ];
    let numeric: Vec<(&OcrWord, u8)> = snapshot
        .words
        .iter()
        .filter_map(|word| {
            let text = word.text.trim().trim_end_matches('%');
            text.parse::<u8>()
                .ok()
                .filter(|v| *v <= 100)
                .map(|v| (word, v))
        })
        .collect();
    let mut result = PlayerVitals::default();
    for (field, words) in aliases {
        let Some(label) = snapshot.words.iter().find(|word| {
            let actual = normalize(&word.text);
            words.iter().any(|candidate| {
                actual == normalize(candidate) || actual.contains(&normalize(candidate))
            })
        }) else {
            continue;
        };
        let [lx, ly] = label.center();
        let value = numeric
            .iter()
            .filter_map(|(word, value)| {
                let [x, y] = word.center();
                let dx = x - lx;
                let dy = y - ly;
                ((dy.abs() <= label.height.max(word.height) * 2 && (-80..=280).contains(&dx))
                    || (dx.abs() <= 180 && (-45..=130).contains(&dy)))
                .then_some((
                    dx.abs() + dy.abs() * 2 + if dx < -10 { 80 } else { 0 },
                    *value,
                ))
            })
            .min_by_key(|item| item.0)
            .map(|item| item.1);
        match field {
            "health" => result.health = value,
            "food" => result.food = value,
            _ => result.water = value,
        }
    }
    result
}

fn normalize(value: &str) -> String {
    value
        .to_lowercase()
        .replace('ё', "е")
        .split_whitespace()
        .collect::<Vec<_>>()
        .join(" ")
}

pub fn best_vitals(path: &Path) -> Result<PlayerVitals> {
    if let Some(vitals) = parse_vitals_bars_image(path)?
        && vitals.complete()
    {
        return Ok(vitals);
    }
    let russian = recognize_image(path, "ru-RU")
        .map(|v| parse_vitals_snapshot(&v))
        .unwrap_or_default();
    let english = recognize_image(path, "en-US")
        .map(|v| parse_vitals_snapshot(&v))
        .unwrap_or_default();
    let result = PlayerVitals {
        health: russian.health.or(english.health),
        food: russian.food.or(english.food),
        water: russian.water.or(english.water),
    };
    if !result.complete() {
        bail!("инвентарь не открылся или не распознаны все три поля");
    }
    Ok(result)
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
