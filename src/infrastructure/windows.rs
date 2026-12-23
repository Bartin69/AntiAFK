//! Win32 window discovery, capture, input, and process control.

#![cfg(windows)]

use anyhow::{Context, Result, anyhow, bail};
use image::{Rgb, RgbImage};
use std::{
    ffi::OsString, mem::size_of, os::windows::ffi::OsStringExt, path::Path, sync::Mutex, thread,
    time::Duration,
};

pub type Hwnd = isize;
type Handle = isize;
type Hdc = isize;
type Hgdiobj = isize;

const SW_RESTORE: i32 = 9;
const GWL_STYLE: i32 = -16;
const WS_CAPTION: isize = 0x00c0_0000;
const WS_THICKFRAME: isize = 0x0004_0000;
const INPUT_KEYBOARD: u32 = 1;
const KEYEVENTF_EXTENDEDKEY: u32 = 0x0001;
const KEYEVENTF_KEYUP: u32 = 0x0002;
const KEYEVENTF_SCANCODE: u32 = 0x0008;
const MAPVK_VK_TO_VSC: u32 = 0;
const WM_MOUSEMOVE: u32 = 0x0200;
const WM_LBUTTONDOWN: u32 = 0x0201;
const WM_LBUTTONUP: u32 = 0x0202;
const MK_LBUTTON: usize = 1;
const PROCESS_QUERY_LIMITED_INFORMATION: u32 = 0x1000;
const PROCESS_TERMINATE: u32 = 0x0001;
const SYNCHRONIZE: u32 = 0x0010_0000;
const SRCCOPY: u32 = 0x00cc_0020;
const DIB_RGB_COLORS: u32 = 0;

#[repr(C)]
#[derive(Clone, Copy, Default)]
struct Rect {
    left: i32,
    top: i32,
    right: i32,
    bottom: i32,
}

#[repr(C)]
#[derive(Clone, Copy, Default)]
struct Point {
    x: i32,
    y: i32,
}

#[repr(C)]
#[derive(Clone, Copy)]
struct KeybdInput {
    vk: u16,
    scan: u16,
    flags: u32,
    time: u32,
    extra: usize,
}

// INPUT contains a union whose size is determined by MOUSEINPUT, even when we
// only send keyboard events. Keeping this member is required for the exact
// Win32 ABI size (40 bytes on x64, 28 bytes on x86).
#[repr(C)]
#[derive(Clone, Copy)]
struct MouseInput {
    dx: i32,
    dy: i32,
    mouse_data: u32,
    flags: u32,
    time: u32,
    extra: usize,
}

#[repr(C)]
#[derive(Clone, Copy)]
union InputData {
    keyboard: KeybdInput,
    mouse: MouseInput,
}

#[repr(C)]
#[derive(Clone, Copy)]
struct Input {
    kind: u32,
    data: InputData,
}

#[repr(C)]
#[derive(Clone, Copy, Default)]
struct BitmapInfoHeader {
    size: u32,
    width: i32,
    height: i32,
    planes: u16,
    bit_count: u16,
    compression: u32,
    image_size: u32,
    x_pixels: i32,
    y_pixels: i32,
    colors_used: u32,
    important: u32,
}

#[repr(C)]
#[derive(Clone, Copy, Default)]
struct BitmapInfo {
    header: BitmapInfoHeader,
    colors: [u32; 3],
}

#[link(name = "user32")]
unsafe extern "system" {
    fn EnumWindows(callback: extern "system" fn(Hwnd, isize) -> i32, param: isize) -> i32;
    fn IsWindowVisible(hwnd: Hwnd) -> i32;
    fn GetWindowTextLengthW(hwnd: Hwnd) -> i32;
    fn GetWindowTextW(hwnd: Hwnd, text: *mut u16, max: i32) -> i32;
    fn GetClientRect(hwnd: Hwnd, rect: *mut Rect) -> i32;
    fn ClientToScreen(hwnd: Hwnd, point: *mut Point) -> i32;
    fn GetWindowLongPtrW(hwnd: Hwnd, index: i32) -> isize;
    fn ShowWindow(hwnd: Hwnd, command: i32) -> i32;
    fn BringWindowToTop(hwnd: Hwnd) -> i32;
    fn SetForegroundWindow(hwnd: Hwnd) -> i32;
    fn GetForegroundWindow() -> Hwnd;
    fn SendInput(count: u32, input: *const Input, size: i32) -> u32;
    fn SetCursorPos(x: i32, y: i32) -> i32;
    fn MapVirtualKeyW(code: u32, map_type: u32) -> u32;
    fn PostMessageW(hwnd: Hwnd, message: u32, wparam: usize, lparam: isize) -> i32;
    fn GetDC(hwnd: Hwnd) -> Hdc;
    fn ReleaseDC(hwnd: Hwnd, dc: Hdc) -> i32;
    fn GetPixel(dc: Hdc, x: i32, y: i32) -> u32;
    fn GetWindowThreadProcessId(hwnd: Hwnd, process_id: *mut u32) -> u32;
    fn GetAsyncKeyState(key: i32) -> i16;
}

#[link(name = "kernel32")]
unsafe extern "system" {
    fn OpenProcess(access: u32, inherit: i32, process_id: u32) -> Handle;
    fn QueryFullProcessImageNameW(
        process: Handle,
        flags: u32,
        path: *mut u16,
        size: *mut u32,
    ) -> i32;
    fn CloseHandle(handle: Handle) -> i32;
    fn GetLastError() -> u32;
    fn SetLastError(code: u32);
    fn TerminateProcess(process: Handle, code: u32) -> i32;
    fn WaitForSingleObject(handle: Handle, milliseconds: u32) -> u32;
}

#[link(name = "gdi32")]
unsafe extern "system" {
    fn CreateCompatibleDC(dc: Hdc) -> Hdc;
    fn CreateCompatibleBitmap(dc: Hdc, width: i32, height: i32) -> Hgdiobj;
    fn SelectObject(dc: Hdc, object: Hgdiobj) -> Hgdiobj;
    fn BitBlt(
        dest: Hdc,
        x: i32,
        y: i32,
        width: i32,
        height: i32,
        source: Hdc,
        sx: i32,
        sy: i32,
        operation: u32,
    ) -> i32;
    fn GetDIBits(
        dc: Hdc,
        bitmap: Hgdiobj,
        start: u32,
        lines: u32,
        bits: *mut u8,
        info: *mut BitmapInfo,
        usage: u32,
    ) -> i32;
    fn DeleteObject(object: Hgdiobj) -> i32;
    fn DeleteDC(dc: Hdc) -> i32;
}

#[derive(Debug, Clone)]
pub struct WindowInfo {
    pub handle: Hwnd,
    pub title: String,
    pub width: i32,
    pub height: i32,
    pub left: i32,
    pub top: i32,
    pub borderless_fullscreen: bool,
}

struct SearchContext<'a> {
    title: &'a str,
    process_names: &'a [&'a str],
    result: Option<WindowInfo>,
}

extern "system" fn enum_window(hwnd: Hwnd, raw: isize) -> i32 {
    let context = unsafe { &mut *(raw as *mut SearchContext<'_>) };
    if context.result.is_some() || unsafe { IsWindowVisible(hwnd) } == 0 {
        return 1;
    }
    let title = window_title(hwnd);
    let title_match =
        !context.title.is_empty() && title.to_lowercase().contains(&context.title.to_lowercase());
    let process_match = process_path(hwnd)
        .ok()
        .and_then(|path| path.rsplit(['/', '\\']).next().map(str::to_owned))
        .is_some_and(|name| {
            context
                .process_names
                .iter()
                .any(|candidate| name.eq_ignore_ascii_case(candidate))
        });
    if !(title_match || process_match) {
        return 1;
    }
    if let Ok(info) = window_info(hwnd, title) {
        context.result = Some(info);
    }
    1
}

fn window_title(hwnd: Hwnd) -> String {
    let length = unsafe { GetWindowTextLengthW(hwnd) };
    if length <= 0 {
        return String::new();
    }
    let mut buffer = vec![0u16; length as usize + 1];
    let used = unsafe { GetWindowTextW(hwnd, buffer.as_mut_ptr(), buffer.len() as i32) };
    OsString::from_wide(&buffer[..used.max(0) as usize])
        .to_string_lossy()
        .into_owned()
}

fn window_info(hwnd: Hwnd, title: String) -> Result<WindowInfo> {
    let mut rect = Rect::default();
    if unsafe { GetClientRect(hwnd, &mut rect) } == 0 {
        bail!("GetClientRect завершился ошибкой");
    }
    let mut origin = Point::default();
    if unsafe { ClientToScreen(hwnd, &mut origin) } == 0 {
        bail!("ClientToScreen завершился ошибкой");
    }
    let style = unsafe { GetWindowLongPtrW(hwnd, GWL_STYLE) };
    Ok(WindowInfo {
        handle: hwnd,
        title,
        width: rect.right - rect.left,
        height: rect.bottom - rect.top,
        left: origin.x,
        top: origin.y,
        borderless_fullscreen: style & (WS_CAPTION | WS_THICKFRAME) == 0,
    })
}

fn process_path(hwnd: Hwnd) -> Result<String> {
    let mut pid = 0u32;
    if unsafe { GetWindowThreadProcessId(hwnd, &mut pid) } == 0 || pid == 0 {
        bail!("Не удалось определить процесс окна");
    }
    let handle = unsafe { OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, 0, pid) };
    if handle == 0 {
        bail!("OpenProcess завершился ошибкой");
    }
    let mut buffer = vec![0u16; 32768];
    let mut length = buffer.len() as u32;
    let ok = unsafe { QueryFullProcessImageNameW(handle, 0, buffer.as_mut_ptr(), &mut length) };
    unsafe {
        CloseHandle(handle);
    }
    if ok == 0 {
        bail!("Не удалось прочитать путь процесса");
    }
    Ok(OsString::from_wide(&buffer[..length as usize])
        .to_string_lossy()
        .into_owned())
}

pub struct WindowsController {
    title: String,
    pressed: Mutex<Vec<u16>>,
}

impl WindowsController {
    pub fn new(title: impl Into<String>) -> Self {
        Self {
            title: title.into(),
            pressed: Mutex::new(Vec::new()),
        }
    }

    pub fn find_game(&self) -> Option<WindowInfo> {
        self.find_window(&self.title, &["GTA5.exe", "PlayGTAV.exe", "RAGEMP_v.exe"])
    }

    pub fn find_launcher(&self, title: &str) -> Option<WindowInfo> {
        self.find_window(title, &[])
    }

    fn find_window(&self, title: &str, processes: &[&str]) -> Option<WindowInfo> {
        let mut context = SearchContext {
            title,
            process_names: processes,
            result: None,
        };
        unsafe {
            EnumWindows(enum_window, &mut context as *mut _ as isize);
        }
        context.result
    }

    pub fn focus(&self, hwnd: Hwnd) -> bool {
        unsafe {
            ShowWindow(hwnd, SW_RESTORE);
            BringWindowToTop(hwnd);
            SetForegroundWindow(hwnd) != 0
        }
    }

    pub fn foreground_window(&self) -> Hwnd {
        unsafe { GetForegroundWindow() }
    }

    pub fn restore_window(&self, hwnd: Hwnd) {
        if hwnd != 0 {
            unsafe {
                ShowWindow(hwnd, SW_RESTORE);
                SetForegroundWindow(hwnd);
            }
        }
    }

    pub fn key_down(&self, key: u16) -> Result<()> {
        self.send_key(key, false)?;
        let mut pressed = self.pressed.lock().unwrap();
        if !pressed.contains(&key) {
            pressed.push(key);
        }
        Ok(())
    }

    pub fn key_up(&self, key: u16) -> Result<()> {
        self.send_key(key, true)?;
        self.pressed.lock().unwrap().retain(|value| *value != key);
        Ok(())
    }

    pub fn press(&self, key: u16, duration: Duration) -> Result<()> {
        self.key_down(key)?;
        thread::sleep(duration);
        self.key_up(key)
    }

    pub fn release_all(&self) {
        let keys = self.pressed.lock().unwrap().clone();
        for key in keys {
            let _ = self.key_up(key);
        }
    }

    fn send_key(&self, key: u16, up: bool) -> Result<()> {
        let extended =
            matches!(key, 0x21..=0x28 | 0x2c..=0x2e | 0x5b..=0x5d | 0x90 | 0x6f | 0xa3 | 0xa5);
        let mut flags = KEYEVENTF_SCANCODE | if extended { KEYEVENTF_EXTENDEDKEY } else { 0 };
        if up {
            flags |= KEYEVENTF_KEYUP;
        }
        let input = Input {
            kind: INPUT_KEYBOARD,
            data: InputData {
                keyboard: KeybdInput {
                    vk: 0,
                    scan: unsafe { MapVirtualKeyW(key as u32, MAPVK_VK_TO_VSC) } as u16,
                    flags,
                    time: 0,
                    extra: 0,
                },
            },
        };
        unsafe { SetLastError(0) };
        if unsafe { SendInput(1, &input, size_of::<Input>() as i32) } != 1 {
            let code = unsafe { GetLastError() };
            if code == 5 || code == 0 {
                bail!(
                    "Windows заблокировала SendInput (код {code}). Запустите AntiAFK с теми же правами, что и игру"
                );
            }
            bail!("SendInput не отправил клавишу (код Windows {code})");
        }
        Ok(())
    }

    pub fn click(&self, hwnd: Hwnd, x: i32, y: i32) -> Result<()> {
        let packed = ((y as u32 & 0xffff) << 16 | (x as u32 & 0xffff)) as isize;
        unsafe {
            PostMessageW(hwnd, WM_MOUSEMOVE, 0, packed);
            PostMessageW(hwnd, WM_LBUTTONDOWN, MK_LBUTTON, packed);
            PostMessageW(hwnd, WM_LBUTTONUP, 0, packed);
        }
        Ok(())
    }

    pub fn move_mouse(&self, hwnd: Hwnd, x: i32, y: i32) -> Result<()> {
        let mut screen = Point { x, y };
        if unsafe { ClientToScreen(hwnd, &mut screen) } == 0 {
            bail!("Не удалось преобразовать координаты слота ИРП");
        }
        if unsafe { SetCursorPos(screen.x, screen.y) } == 0 {
            bail!("Не удалось физически навести курсор на слот ИРП");
        }
        let packed = ((y as u32 & 0xffff) << 16 | (x as u32 & 0xffff)) as isize;
        unsafe { PostMessageW(hwnd, WM_MOUSEMOVE, 0, packed) };
        Ok(())
    }

    pub fn pixel(&self, x: i32, y: i32) -> Result<[u8; 3]> {
        let dc = unsafe { GetDC(0) };
        if dc == 0 {
            bail!("GetDC завершился ошибкой");
        }
        let value = unsafe { GetPixel(dc, x, y) };
        unsafe {
            ReleaseDC(0, dc);
        }
        if value == u32::MAX {
            bail!("GetPixel завершился ошибкой");
        }
        Ok([
            (value & 0xff) as u8,
            ((value >> 8) & 0xff) as u8,
            ((value >> 16) & 0xff) as u8,
        ])
    }

    pub fn capture(&self, window: &WindowInfo, path: &Path) -> Result<()> {
        if window.width <= 0 || window.height <= 0 {
            bail!("Некорректный размер окна");
        }
        let source = unsafe { GetDC(window.handle) };
        if source == 0 {
            bail!("GetDC окна завершился ошибкой");
        }
        let memory = unsafe { CreateCompatibleDC(source) };
        let bitmap = unsafe { CreateCompatibleBitmap(source, window.width, window.height) };
        if memory == 0 || bitmap == 0 {
            unsafe {
                ReleaseDC(window.handle, source);
            }
            bail!("Не удалось создать буфер снимка");
        }
        let old = unsafe { SelectObject(memory, bitmap) };
        let copied = unsafe {
            BitBlt(
                memory,
                0,
                0,
                window.width,
                window.height,
                source,
                0,
                0,
                SRCCOPY,
            )
        };
        let mut pixels = vec![0u8; window.width as usize * window.height as usize * 4];
        let mut info = BitmapInfo {
            header: BitmapInfoHeader {
                size: size_of::<BitmapInfoHeader>() as u32,
                width: window.width,
                height: -window.height,
                planes: 1,
                bit_count: 32,
                compression: 0,
                image_size: pixels.len() as u32,
                ..Default::default()
            },
            colors: [0; 3],
        };
        let lines = if copied != 0 {
            unsafe {
                GetDIBits(
                    memory,
                    bitmap,
                    0,
                    window.height as u32,
                    pixels.as_mut_ptr(),
                    &mut info,
                    DIB_RGB_COLORS,
                )
            }
        } else {
            0
        };
        unsafe {
            SelectObject(memory, old);
            DeleteObject(bitmap);
            DeleteDC(memory);
            ReleaseDC(window.handle, source);
        }
        if lines == 0 {
            bail!("Не удалось получить пиксели снимка");
        }
        let mut image = RgbImage::new(window.width as u32, window.height as u32);
        for (index, chunk) in pixels.chunks_exact(4).enumerate() {
            let x = index as u32 % window.width as u32;
            let y = index as u32 / window.width as u32;
            image.put_pixel(x, y, Rgb([chunk[2], chunk[1], chunk[0]]));
        }
        image
            .save(path)
            .with_context(|| format!("Не удалось сохранить {}", path.display()))?;
        Ok(())
    }

    pub fn terminate_window_process(&self, hwnd: Hwnd) -> Result<()> {
        let mut pid = 0u32;
        if unsafe { GetWindowThreadProcessId(hwnd, &mut pid) } == 0 || pid == 0 {
            bail!("Не удалось определить PID Majestic");
        }
        let process = unsafe { OpenProcess(PROCESS_TERMINATE | SYNCHRONIZE, 0, pid) };
        if process == 0 {
            bail!("Не удалось открыть процесс Majestic");
        }
        let result = unsafe { TerminateProcess(process, 0) };
        unsafe {
            WaitForSingleObject(process, 5000);
            CloseHandle(process);
        }
        if result == 0 {
            bail!("Не удалось завершить процесс Majestic");
        }
        Ok(())
    }

    pub fn hotkey_pressed(&self, key: i32) -> bool {
        unsafe { GetAsyncKeyState(key) as u16 & 0x8000 != 0 }
    }
}

pub fn virtual_key(name: &str) -> Result<u16> {
    let normalized = name.trim().to_ascii_uppercase();
    if normalized.len() == 1 && normalized.as_bytes()[0].is_ascii_alphanumeric() {
        return Ok(normalized.as_bytes()[0] as u16);
    }
    let key = match normalized.as_str() {
        "TAB" => 0x09,
        "SPACE" => 0x20,
        "ENTER" => 0x0d,
        "BACKSPACE" => 0x08,
        "SHIFT" => 0x10,
        "CTRL" => 0x11,
        "ALT" => 0x12,
        "CAPSLOCK" => 0x14,
        "ESCAPE" => 0x1b,
        "PAUSE" => 0x13,
        "PAGEUP" => 0x21,
        "PAGEDOWN" => 0x22,
        "END" => 0x23,
        "HOME" => 0x24,
        "LEFT" => 0x25,
        "UP" => 0x26,
        "RIGHT" => 0x27,
        "DOWN" => 0x28,
        "PRINTSCREEN" => 0x2c,
        "INSERT" => 0x2d,
        "DELETE" => 0x2e,
        "LWIN" => 0x5b,
        "RWIN" => 0x5c,
        "MENU" => 0x5d,
        "MULTIPLY" => 0x6a,
        "ADD" => 0x6b,
        "SUBTRACT" => 0x6d,
        "DECIMAL" => 0x6e,
        "DIVIDE" => 0x6f,
        "NUMLOCK" => 0x90,
        "SCROLLLOCK" => 0x91,
        value if value.starts_with('F') => {
            0x6f + value[1..]
                .parse::<u16>()
                .context("Некорректная F-клавиша")?
        }
        value if value.starts_with("NUMPAD") => {
            0x60 + value[6..]
                .parse::<u16>()
                .context("Некорректная NUMPAD-клавиша")?
        }
        _ => return Err(anyhow!("Неподдерживаемая клавиша: {name}")),
    };
    Ok(key)
}

pub fn global_key_pressed(key: i32) -> bool {
    unsafe { GetAsyncKeyState(key) as u16 & 0x8000 != 0 }
}

#[cfg(test)]
mod tests {
    use super::{Input, InputData, MouseInput};
    use std::mem::size_of;

    #[test]
    fn send_input_types_match_windows_abi() {
        let expected_input = if cfg!(target_pointer_width = "64") {
            40
        } else {
            28
        };
        let expected_mouse = if cfg!(target_pointer_width = "64") {
            32
        } else {
            24
        };
        assert_eq!(size_of::<MouseInput>(), expected_mouse);
        assert_eq!(size_of::<InputData>(), expected_mouse);
        assert_eq!(size_of::<Input>(), expected_input);
    }
}
