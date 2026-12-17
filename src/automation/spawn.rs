//! Spawn-point template matching.

use anyhow::{Result, bail};
use serde::{Deserialize, Serialize};
use std::{collections::BTreeMap, fs, path::PathBuf};

#[derive(Debug, Clone, Serialize, Deserialize, Default)]
struct SpawnFile {
    #[serde(default = "version")]
    version: u8,
    #[serde(default)]
    templates: BTreeMap<String, Vec<Vec<u8>>>,
}
const fn version() -> u8 {
    1
}

pub struct SpawnTemplates {
    path: PathBuf,
    data: SpawnFile,
}

impl SpawnTemplates {
    pub fn load(path: impl Into<PathBuf>) -> Result<Self> {
        let path = path.into();
        let data = if path.is_file() {
            serde_json::from_str(&fs::read_to_string(&path)?)?
        } else {
            SpawnFile::default()
        };
        Ok(Self { path, data })
    }

    pub fn add(&mut self, label: &str, signature: Vec<u8>) -> Result<()> {
        let clean = label.trim().to_lowercase().replace(' ', "_");
        if clean.is_empty()
            || !clean
                .chars()
                .all(|c| c.is_alphanumeric() || c == '_' || c == '-')
        {
            bail!("Название spawn содержит недопустимые символы");
        }
        if signature.len() < 9 {
            bail!("Spawn-сигнатура слишком короткая");
        }
        self.data
            .templates
            .entry(clean)
            .or_default()
            .push(signature);
        let temporary = self.path.with_extension("tmp");
        fs::write(&temporary, serde_json::to_string_pretty(&self.data)? + "\n")?;
        fs::rename(temporary, &self.path)?;
        Ok(())
    }

    pub fn match_label(&self, signature: &[u8], threshold: f64) -> Option<(String, f64)> {
        self.data
            .templates
            .iter()
            .flat_map(|(label, refs)| refs.iter().map(move |r| (label, distance(signature, r))))
            .filter(|(_, d)| *d <= threshold)
            .min_by(|a, b| a.1.total_cmp(&b.1))
            .map(|(l, d)| (l.clone(), d))
    }
}

pub fn distance(left: &[u8], right: &[u8]) -> f64 {
    if left.is_empty() || left.len() != right.len() {
        return 1.0;
    }
    left.iter()
        .zip(right)
        .map(|(a, b)| a.abs_diff(*b) as f64)
        .sum::<f64>()
        / (255.0 * left.len() as f64)
}

pub fn sample_signature(
    mut reader: impl FnMut(i32, i32) -> [u8; 3],
    center: [i32; 2],
    radius: i32,
) -> Vec<u8> {
    (0..9)
        .flat_map(|row| (0..9).map(move |column| (row, column)))
        .map(|(row, column)| {
            let x = center[0] - radius + (2 * radius * column + 4) / 8;
            let y = center[1] - radius + (2 * radius * row + 4) / 8;
            let [r, g, b] = reader(x, y);
            ((r as u16 * 3 + g as u16 * 6 + b as u16) / 10) as u8
        })
        .collect()
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn compares_signatures() {
        assert_eq!(distance(&[1, 2], &[1, 2]), 0.0);
        assert_eq!(distance(&[], &[]), 1.0);
    }
}
