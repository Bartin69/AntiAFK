"""Pure color-pattern detectors for Majestic and Windows UI states."""

from __future__ import annotations


Color = tuple[int, int, int]


def chevron_is_expanded(
        top_color: Color,
        bottom_color: Color,
        minimum_difference: float = 20.0,
) -> bool | None:
    """Return whether the F2 accordion chevron points up."""
    top = sum(top_color) / 3
    bottom = sum(bottom_color) / 3
    if abs(top - bottom) < minimum_difference:
        return None
    return top > bottom


def is_current_map_pattern(
        selected_left: Color,
        selected_right: Color,
        information: Color,
        canvas: Color,
) -> bool:
    """Recognize the current GTA pause-map color layout."""
    selected_is_light = all(
        min(color) >= 210 and max(color) - min(color) <= 25
        for color in (selected_left, selected_right)
    )
    return selected_is_light and max(information) <= 75 and max(canvas) <= 75


def is_pause_menu_pattern(
        map_left: Color,
        map_right: Color,
        information_left: Color,
        information_right: Color,
        settings_left: Color,
        settings_right: Color,
        canvas: Color,
) -> bool:
    """Recognize any GTA pause tab: Map, Information, or Settings."""
    def light_pair(left: Color, right: Color) -> bool:
        return all(
            min(color) >= 210 and max(color) - min(color) <= 25
            for color in (left, right)
        )

    def dark_pair(left: Color, right: Color) -> bool:
        return max(left) <= 80 and max(right) <= 80

    tabs = (
        (map_left, map_right),
        (information_left, information_right),
        (settings_left, settings_right),
    )
    selected = [light_pair(*tab) for tab in tabs]
    unselected = [dark_pair(*tab) for tab in tabs]
    return (
        sum(selected) == 1
        and all(selected[index] or unselected[index] for index in range(3))
        and max(canvas) <= 90
    )


def is_shutdown_notice_pattern(
        left: Color,
        center: Color,
        right: Color,
        button: Color,
) -> bool:
    """Recognize the blue Windows scheduled-shutdown notification."""
    def is_blue(color: Color) -> bool:
        red, green, blue = color
        return red <= 20 and 85 <= green <= 125 and 155 <= blue <= 210

    button_r, button_g, button_b = button
    button_is_light = (
        110 <= button_r <= 190
        and 160 <= button_g <= 225
        and 200 <= button_b <= 255
    )
    return all(is_blue(color) for color in (left, center, right)) and button_is_light


def is_hospital_modal_pattern(
        background_top: Color,
        background_center: Color,
        left_button: Color,
        right_button: Color,
        outside_left: Color,
        outside_right: Color,
) -> bool:
    """Recognize the explicit 'Hospital — get out of bed?' modal."""
    backgrounds_are_black = (
        max(background_top) <= 35 and max(background_center) <= 35)
    left_r, left_g, left_b = left_button
    left_is_wine = (
        50 <= left_r <= 105
        and 20 <= left_g <= 60
        and 25 <= left_b <= 70
        and left_r >= left_g + 20)
    # The selected button is wine-colored only while the mouse is over it.
    # With the pointer elsewhere both hospital buttons are neutral gray, as in
    # the user's unattended diagnostic capture.  They are still visibly
    # lighter than the almost-black modal body.
    background_level = max(max(background_top), max(background_center))
    left_is_dark_button = (
        max(left_button) <= 65
        and min(left_button) >= background_level + 8)
    right_is_dark = (
        max(right_button) <= 65
        and min(right_button) >= background_level + 8)
    outside_is_lighter = (
        sum(outside_left) / 3 >= 100
        and sum(outside_right) / 3 >= 100)
    return (
        backgrounds_are_black and (left_is_wine or left_is_dark_button)
        and right_is_dark and outside_is_lighter)


def is_phone_panel_pattern(
        left_border: Color,
        right_border: Color,
        screen_top: Color,
        screen_center: Color,
        screen_bottom: Color,
) -> bool:
    """Recognize the phone/tablet panel opened on the right side."""
    borders_are_black = max(left_border) <= 22 and max(right_border) <= 22
    screen_is_light = all(
        min(color) >= 215 and max(color) - min(color) <= 30
        for color in (screen_top, screen_center, screen_bottom)
    )
    return borders_are_black and screen_is_light


def is_disconnected_screen_pattern(
        modal_background: Color,
        exit_button: Color,
        error_icon: Color,
        outside_left: Color,
        outside_right: Color,
) -> bool:
    """Recognize Majestic's explicit 'Connection lost' screen."""
    background_is_black = max(modal_background) <= 25
    button_is_gray = (
        25 <= min(exit_button) <= 55
        and max(exit_button) - min(exit_button) <= 6)
    red, green, blue = error_icon
    icon_is_red = red >= 150 and green <= 80 and blue <= 130
    outside_is_black = max(outside_left) <= 15 and max(outside_right) <= 15
    return (
        background_is_black and button_is_gray and icon_is_red
        and outside_is_black)
