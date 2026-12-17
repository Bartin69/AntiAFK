//! Pure color-pattern detectors for game UI safety states.

pub type Color = [u8; 3];

fn max(c: Color) -> u8 {
    c.into_iter().max().unwrap_or_default()
}
fn min(c: Color) -> u8 {
    c.into_iter().min().unwrap_or_default()
}
fn level(c: Color) -> f32 {
    (c[0] as f32 + c[1] as f32 + c[2] as f32) / 3.0
}

pub fn color_matches(actual: Color, expected: Color, tolerance: u8) -> bool {
    actual
        .into_iter()
        .zip(expected)
        .all(|(a, b)| a.abs_diff(b) <= tolerance)
}

pub fn chevron_is_expanded(top: Color, bottom: Color) -> Option<bool> {
    let difference = level(top) - level(bottom);
    (difference.abs() >= 20.0).then_some(difference > 0.0)
}

pub fn is_pause_menu_pattern(colors: [Color; 7]) -> bool {
    let light = |a: Color, b: Color| {
        [a, b]
            .into_iter()
            .all(|c| min(c) >= 210 && max(c) - min(c) <= 25)
    };
    let dark = |a: Color, b: Color| max(a) <= 80 && max(b) <= 80;
    let pairs = [
        (colors[0], colors[1]),
        (colors[2], colors[3]),
        (colors[4], colors[5]),
    ];
    let selected = pairs.map(|(a, b)| light(a, b));
    selected.into_iter().filter(|v| *v).count() == 1
        && pairs
            .into_iter()
            .enumerate()
            .all(|(i, (a, b))| selected[i] || dark(a, b))
        && max(colors[6]) <= 90
}

pub fn is_shutdown_notice_pattern(colors: [Color; 4]) -> bool {
    let blue = |c: Color| c[0] <= 20 && (85..=125).contains(&c[1]) && (155..=210).contains(&c[2]);
    let button = colors[3];
    colors[..3].iter().copied().all(blue)
        && (110..=190).contains(&button[0])
        && (160..=225).contains(&button[1])
        && (200..=255).contains(&button[2])
}

pub fn is_hospital_modal_pattern(colors: [Color; 6]) -> bool {
    let background = max(colors[0]).max(max(colors[1]));
    let left = colors[2];
    let left_wine = (50..=105).contains(&left[0])
        && (20..=60).contains(&left[1])
        && (25..=70).contains(&left[2])
        && left[0] >= left[1].saturating_add(20);
    let dark_button = |c: Color| max(c) <= 65 && min(c) >= background.saturating_add(8);
    max(colors[0]) <= 35
        && max(colors[1]) <= 35
        && (left_wine || dark_button(left))
        && dark_button(colors[3])
        && level(colors[4]) >= 100.0
        && level(colors[5]) >= 100.0
}

pub fn is_phone_panel_pattern(colors: [Color; 5]) -> bool {
    max(colors[0]) <= 22
        && max(colors[1]) <= 22
        && colors[2..]
            .iter()
            .copied()
            .all(|c| min(c) >= 215 && max(c) - min(c) <= 30)
}

pub fn is_disconnected_screen_pattern(colors: [Color; 5]) -> bool {
    let button = colors[1];
    let icon = colors[2];
    max(colors[0]) <= 25
        && (25..=55).contains(&min(button))
        && max(button) - min(button) <= 6
        && icon[0] >= 150
        && icon[1] <= 80
        && icon[2] <= 130
        && max(colors[3]) <= 15
        && max(colors[4]) <= 15
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn recognizes_hospital_phone_and_disconnect() {
        assert!(is_hospital_modal_pattern([
            [11, 11, 11],
            [12, 12, 12],
            [80, 30, 40],
            [35, 35, 35],
            [150, 150, 150],
            [160, 160, 160]
        ]));
        assert!(is_phone_panel_pattern([
            [0, 0, 0],
            [0, 0, 0],
            [255, 255, 255],
            [245, 245, 245],
            [250, 250, 250]
        ]));
        assert!(is_disconnected_screen_pattern([
            [11, 11, 13],
            [37, 37, 37],
            [232, 28, 90],
            [0, 1, 1],
            [0, 1, 1]
        ]));
    }
}
