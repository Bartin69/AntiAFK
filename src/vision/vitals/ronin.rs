//! Ring indicators in the Cortez Redux Ronin Project inventory.

use super::{INDICATORS, Indicator, luma, x, y};
use image::RgbImage;
use std::{cmp::Reverse, f32::consts::TAU};

pub(super) const CENTERS: [u32; 3] = [821, 945, 1069];
const SAMPLES: usize = 120;
const RADIUS: f32 = 19.0;

pub(super) fn locate(image: &RgbImage) -> Option<u32> {
    let half_x = x(image, 9).max(2);
    let half_y = y(image, 9).max(2);
    let minimum_ink = (half_x * half_y / 5).max(2);
    (y(image, 500)..=y(image, 595))
        .filter_map(|row| {
            let mut quality = 0;
            for (center, color) in CENTERS.into_iter().zip(INDICATORS) {
                let cx = x(image, center);
                let ink = (row - half_y..=row + half_y)
                    .flat_map(|py| (cx - half_x..=cx + half_x).map(move |px| (px, py)))
                    .filter(|&(px, py)| color.fill(image.get_pixel(px, py).0))
                    .count() as u32;
                if ink < minimum_ink {
                    return None;
                }
                let ring = inspect(image, center, row, color);
                ring.value()?;
                quality += ring.tracked + ring.centered;
            }
            Some((quality, Reverse(row.abs_diff(y(image, 559))), row))
        })
        .max()
        .map(|(_, _, row)| row)
}

pub(super) fn read(image: &RgbImage, row: u32) -> [Option<(u8, u32)>; 3] {
    std::array::from_fn(|i| {
        inspect(image, CENTERS[i], row, INDICATORS[i])
            .value()
            .map(|value| (value, row))
    })
}

struct Ring {
    filled: [bool; SAMPLES],
    tracked: usize,
    centered: usize,
}

impl Ring {
    fn value(&self) -> Option<u8> {
        if self.tracked < SAMPLES * 9 / 10 {
            return None;
        }
        let filled = self.filled.iter().filter(|&&sample| sample).count();
        if filled == 0 {
            return Some(0);
        }
        // The arc fills clockwise from 12 o'clock. Reject scattered color
        // samples if the scene can't be explained by that shape.
        let disagreement = self
            .filled
            .iter()
            .enumerate()
            .filter(|&(index, &sample)| sample != (index < filled))
            .count();
        if disagreement > 10 {
            return None;
        }
        if filled >= SAMPLES - 2 {
            return Some(100);
        }
        Some(((filled * 100 + SAMPLES / 2) / SAMPLES).clamp(1, 99) as u8)
    }
}

fn inspect(image: &RgbImage, center: u32, row: u32, color: Indicator) -> Ring {
    let cx = center as f32 * image.width() as f32 / 1920.0;
    let cy = row as f32;
    let scale_x = image.width() as f32 / 1920.0;
    let scale_y = image.height() as f32 / 1080.0;
    let mut ring = Ring {
        filled: [false; SAMPLES],
        tracked: 0,
        centered: 0,
    };
    for (index, filled) in ring.filled.iter_mut().enumerate() {
        let (sin, cos) = (index as f32 * TAU / SAMPLES as f32).sin_cos();
        let pixel_at = |radius: f32| {
            let px = (cx + scale_x * radius * sin).round() as u32;
            let py = (cy - scale_y * radius * cos).round() as u32;
            image.get_pixel(px, py).0
        };
        let background = luma(pixel_at(13.0)).max(luma(pixel_at(25.0)));
        let track = |pixel: [u8; 3]| {
            let [r, g, b] = pixel;
            color.fill(pixel)
                || (r.max(g).max(b) - r.min(g).min(b) <= 16 && luma(pixel) >= background + 8)
        };
        let pixels = [17.0, 18.0, RADIUS, 20.0, 21.0].map(pixel_at);
        *filled = pixels.into_iter().any(|pixel| color.fill(pixel));
        ring.tracked += usize::from(pixels.into_iter().any(track));
        ring.centered += usize::from(track(pixels[2]));
    }
    ring
}

#[cfg(test)]
mod tests {
    use super::*;
    use image::Rgb;

    #[test]
    fn reads_horizontal_rings_and_distinguishes_empty_from_missing() {
        let mut frame = RgbImage::from_pixel(1920, 1080, Rgb([33, 32, 31]));
        let colors = [[255, 198, 64], [64, 182, 255], [255, 64, 64]];
        let values = [83.0, 0.0, 100.0];
        let center_y = 553;
        for (index, cx) in CENTERS.into_iter().enumerate() {
            for py in center_y - 22..=center_y + 22 {
                for px in cx - 22..=cx + 22 {
                    let dx = px as f32 - cx as f32;
                    let dy = py as f32 - center_y as f32;
                    let radius = dx.hypot(dy);
                    let angle = dx.atan2(-dy).rem_euclid(TAU);
                    if radius <= 5.0 || (17.5..=20.0).contains(&radius) {
                        let pixel = if radius <= 5.0 || angle < values[index] * TAU / 100.0 {
                            colors[index]
                        } else {
                            [62, 62, 60]
                        };
                        frame.put_pixel(px, py, Rgb(pixel));
                    }
                }
            }
        }
        let row = locate(&frame).unwrap();
        let [food, water, health] = read(&frame, row).map(|value| value.map(|(fill, _)| fill));
        assert!(food.is_some_and(|value| value.abs_diff(83) <= 2));
        assert_eq!((water, health), (Some(0), Some(100)));
        assert_eq!(super::super::inventory_rows(&frame), None);

        let smaller =
            image::imageops::resize(&frame, 1280, 720, image::imageops::FilterType::Triangle);
        let row = locate(&smaller).unwrap();
        assert_eq!(read(&smaller, row)[1].unwrap().0, 0);

        // The blue glyph alone is insufficient to identify a visible zero.
        for py in center_y - 22..=center_y + 22 {
            for px in CENTERS[1] - 22..=CENTERS[1] + 22 {
                if (px as f32 - CENTERS[1] as f32).hypot(py as f32 - center_y as f32) > 5.0 {
                    frame.put_pixel(px, py, Rgb([33, 32, 31]));
                }
            }
        }
        assert_eq!(locate(&frame), None);
    }
}
