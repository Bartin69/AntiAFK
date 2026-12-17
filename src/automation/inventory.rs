//! Inventory slot recognition for automated ration consumption.

use anyhow::{Context, Result};
use image::RgbImage;
use std::path::Path;

pub fn find_ration_slot(path: &Path, slots: &[[i32; 2]]) -> Result<Option<usize>> {
    let image = image::open(path)
        .with_context(|| format!("Не удалось открыть {}", path.display()))?
        .to_rgb8();
    Ok(slots
        .iter()
        .position(|center| ration_score(&image, *center) >= 0.08))
}

fn ration_score(image: &RgbImage, center: [i32; 2]) -> f64 {
    let (width, height) = image.dimensions();
    let half_x = (22 * width as i32 / 1920).max(10);
    let top = (31 * height as i32 / 1080).max(14);
    let bottom = (23 * height as i32 / 1080).max(10);
    let mut beige = 0usize;
    let mut total = 0usize;
    for y in (center[1] - top)..=(center[1] + bottom) {
        for x in (center[0] - half_x)..=(center[0] + half_x) {
            if x < 0 || y < 0 || x >= width as i32 || y >= height as i32 {
                continue;
            }
            let [r, g, b] = image.get_pixel(x as u32, y as u32).0;
            if r >= 90 && g >= 70 && b >= 40 && r >= g && g >= b && r.saturating_sub(b) >= 18 {
                beige += 1;
            }
            total += 1;
        }
    }
    beige as f64 / total.max(1) as f64
}

#[cfg(test)]
mod tests {
    use super::ration_score;
    use image::{Rgb, RgbImage};

    #[test]
    fn distinguishes_ration_from_empty_slot() {
        let empty = RgbImage::from_pixel(120, 120, Rgb([31, 32, 32]));
        assert!(ration_score(&empty, [60, 60]) < 0.08);

        let mut ration = empty;
        for y in 35..82 {
            for x in 44..77 {
                ration.put_pixel(x, y, Rgb([156, 132, 91]));
            }
        }
        assert!(ration_score(&ration, [60, 60]) >= 0.08);
    }
}
