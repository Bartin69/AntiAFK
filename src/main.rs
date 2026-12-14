#![cfg_attr(windows, windows_subsystem = "windows")]

use antiafk::{paths, ui::AntiAfkApp};
use eframe::egui;

fn setup_logging() {
    let log_path = paths::log_path();
    let base = fern::Dispatch::new()
        .format(|out, message, record| {
            out.finish(format_args!(
                "{} {:<5} {}",
                chrono::Local::now().format("%Y-%m-%d %H:%M:%S,%3f"),
                record.level(),
                message
            ))
        })
        .level(log::LevelFilter::Info);
    let dispatch = match fern::log_file(&log_path) {
        Ok(file) => base.chain(file),
        Err(_) => base,
    };
    let _ = dispatch.apply();
}

fn main() -> eframe::Result {
    setup_logging();
    std::panic::set_hook(Box::new(|info| {
        log::error!("Необработанная ошибка: {info}")
    }));
    let options = eframe::NativeOptions {
        viewport: egui::ViewportBuilder::default()
            .with_title("AntiAFK · Majestic Control")
            .with_inner_size([1120.0, 760.0])
            .with_min_inner_size([940.0, 640.0]),
        ..Default::default()
    };
    eframe::run_native(
        "AntiAFK",
        options,
        Box::new(|cc| Ok(Box::new(AntiAfkApp::new(cc)))),
    )
}
