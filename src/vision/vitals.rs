//! Locates the inventory indicators and measures their colored fill.

use image::RgbImage;

use crate::config::VitalsLayout;

mod ronin;

const ICON_LEFT: u32 = 775;
const ICON_RIGHT: u32 = 794;
const BAR_LEFT: u32 = 812;
const BAR_END: u32 = 1100;

#[derive(Clone, Copy)]
pub(super) enum Indicator {
    Food,
    Water,
    Health,
}

const INDICATORS: [Indicator; 3] = [Indicator::Food, Indicator::Water, Indicator::Health];

impl Indicator {
    pub(super) fn fill(self, [r, g, b]: [u8; 3]) -> bool {
        match self {
            Self::Food => r >= 160 && g >= 105 && g > b.saturating_add(38),
            Self::Water => b >= 145 && g >= 95 && g > r.saturating_add(35),
            Self::Health => r >= 155 && r > g.max(b).saturating_add(65),
        }
    }
}

#[derive(Clone, Copy)]
pub enum InventoryIndicators {
    Bars([u32; 3]),
    Ronin(u32),
}

impl InventoryIndicators {
    pub fn locate(source: &RgbImage, layout: VitalsLayout) -> Option<Self> {
        if source.width() < 320 || source.height() < 180 {
            return None;
        }
        match layout {
            VitalsLayout::Standard => inventory_rows(source).map(Self::Bars),
            VitalsLayout::CortezRonin => ronin::locate(source).map(Self::Ronin),
        }
    }

    pub(super) fn readings(self, source: &RgbImage) -> [Option<(u8, u32)>; 3] {
        match self {
            Self::Bars(rows) => read_bars(source, rows),
            Self::Ronin(row) => ronin::read(source, row),
        }
    }

    pub(super) fn digits(
        self,
        source: &RgbImage,
        index: usize,
    ) -> (u32, u32, Option<Indicator>, u8) {
        match self {
            Self::Bars(_) => (x(source, 1115), x(source, 1150), None, 2),
            Self::Ronin(_) => {
                let center = ronin::CENTERS[index];
                (
                    x(source, center + 28),
                    x(source, center + 65),
                    Some(INDICATORS[index]),
                    4,
                )
            }
        }
    }
}

fn x(image: &RgbImage, value: u32) -> u32 {
    (value as f64 * image.width() as f64 / 1920.0).round() as u32
}

fn y(image: &RgbImage, value: u32) -> u32 {
    (value as f64 * image.height() as f64 / 1080.0).round() as u32
}

fn inventory_rows(image: &RgbImage) -> Option<[u32; 3]> {
    let left = x(image, ICON_LEFT);
    let right = x(image, ICON_RIGHT);
    let radius = y(image, 8).max(3);
    let spacing = y(image, 27);
    let min_pixels = ((right - left) * (radius * 2 + 1) / 18).max(2);
    (y(image, 463)..=y(image, 568))
        .filter_map(|top| {
            let rows = [top, top + spacing, top + 2 * spacing];
            let mut score = 0;
            for (indicator, row) in INDICATORS.into_iter().zip(rows) {
                let count = (row - radius..=row + radius)
                    .flat_map(|py| (left..right).map(move |px| (px, py)))
                    .filter(|&(px, py)| indicator.fill(image.get_pixel(px, py).0))
                    .count() as u32;
                if count < min_pixels {
                    return None;
                }
                score += count;
            }
            Some((score, rows))
        })
        .max_by_key(|&(score, _)| score)
        .map(|(_, rows)| rows)
}

fn read_bars(image: &RgbImage, rows: [u32; 3]) -> [Option<(u8, u32)>; 3] {
    let left = x(image, BAR_LEFT);
    let right = x(image, BAR_END);
    let radius = y(image, 7).max(2);
    let edge = y(image, 5).max(2);
    let width = right - left;
    std::array::from_fn(|index| {
        if width < 30 {
            return None;
        }
        let indicator = INDICATORS[index];
        let center = rows[index];
        let mut best = None;
        for py in center - radius..=center + radius {
            let mut filled = 0;
            let mut track = 0;
            let mut last_fill = 0;
            for px in left..right {
                let pixel = image.get_pixel(px, py).0;
                if indicator.fill(pixel) {
                    filled += 1;
                    last_fill = px - left + 1;
                    track += 1;
                } else {
                    let [r, g, b] = pixel;
                    let level = luma(pixel);
                    let surround = luma(image.get_pixel(px, py - edge).0)
                        .max(luma(image.get_pixel(px, py + edge).0));
                    if r.max(g).max(b) - r.min(g).min(b) <= 16 && level >= surround + 6 {
                        track += 1;
                    }
                }
            }
            // A visible track is required even for zero. Colored pixels must
            // form a prefix, rather than a patch elsewhere on the row.
            if track * 100 >= width * 92 && last_fill.saturating_sub(filled) <= (width / 50).max(2)
            {
                let value = ((last_fill * 100 + width / 2) / width) as u8;
                let score = (track, filled);
                if best.is_none_or(|(previous, _)| score > previous) {
                    best = Some((score, (value, py)));
                }
            }
        }
        best.map(|(_, reading)| reading)
    })
}

fn luma([r, g, b]: [u8; 3]) -> u16 {
    (u16::from(r) + u16::from(g) + u16::from(b)) / 3
}

#[cfg(test)]
mod tests {
    use super::*;
    use image::Rgb;

    #[test]
    fn reads_shifted_rows_and_requires_visible_tracks_for_zero() {
        let mut image = RgbImage::from_pixel(1920, 1080, Rgb([33, 32, 31]));
        let colors = [[255, 198, 64], [64, 182, 255], [255, 64, 64]];
        for (index, row) in [532, 559, 586].into_iter().enumerate() {
            for py in row - 5..=row + 5 {
                for px in 779..789 {
                    image.put_pixel(px, py, Rgb(colors[index]));
                }
            }
            for py in row - 1..=row + 1 {
                for px in BAR_LEFT..BAR_END {
                    let color = match index {
                        0 if px < BAR_LEFT + 144 => colors[index],
                        0 | 1 => [57, 57, 56],
                        _ => continue, // Tooltip covers the health track.
                    };
                    image.put_pixel(px, py, Rgb(color));
                }
            }
        }

        let rows = inventory_rows(&image).unwrap();
        assert_eq!(
            read_bars(&image, rows).map(|row| row.map(|(value, _)| value)),
            [Some(50), Some(0), None]
        );
        let uncovered_background = RgbImage::from_pixel(1920, 1080, Rgb([55, 55, 55]));
        assert_eq!(inventory_rows(&uncovered_background), None);
    }
}
