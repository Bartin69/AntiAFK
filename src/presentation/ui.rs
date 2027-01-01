//! Native production desktop interface.

use eframe::egui::{
    self, Align, Color32, CornerRadius, FontId, Frame, Layout, Margin, RichText, Stroke, Vec2,
};
use std::sync::{Arc, Mutex, atomic::Ordering};

use crate::{
    app::metadata,
    config::{Config, SPECIAL_KEYS, VitalsLayout, discover_launcher},
    engine::{self, EngineControl, EngineState, RuntimeState, SharedControl, SharedState},
    telegram::TelegramService,
};

const BG: Color32 = Color32::from_rgb(10, 13, 18);
const PANEL: Color32 = Color32::from_rgb(18, 22, 29);
const PANEL_2: Color32 = Color32::from_rgb(24, 29, 38);
const ACCENT: Color32 = Color32::from_rgb(231, 30, 82);
const TEXT: Color32 = Color32::from_rgb(239, 242, 247);
const MUTED: Color32 = Color32::from_rgb(139, 149, 166);
const GREEN: Color32 = Color32::from_rgb(55, 199, 139);
const BLUE: Color32 = Color32::from_rgb(58, 156, 255);
const YELLOW: Color32 = Color32::from_rgb(242, 184, 45);

#[derive(Clone, Copy, PartialEq, Eq)]
enum Page {
    Dashboard,
    Log,
    Settings,
}
#[derive(Clone, Copy, PartialEq, Eq)]
enum SettingsTab {
    General,
    Timings,
    Recognition,
    Telegram,
    Safety,
}
#[derive(Clone, Copy)]
enum CaptureField {
    Tablet,
    Inventory,
    Phone,
    RationUse,
}

pub struct AntiAfkApp {
    config: Config,
    state: SharedState,
    control: SharedControl,
    telegram: Option<TelegramService>,
    page: Page,
    settings_tab: SettingsTab,
    capture: Option<CaptureField>,
    toast: Option<(String, bool)>,
    spawn_priority: String,
    safety_probes: String,
    emergency_latched: bool,
    telegram_pairing_code: String,
}

impl AntiAfkApp {
    pub fn new(cc: &eframe::CreationContext<'_>) -> Self {
        configure_theme(&cc.egui_ctx);
        let (config, toast) = match Config::load() {
            Ok(value) => (value, None),
            Err(error) => (
                Config::default(),
                Some((format!("Настройки восстановлены: {error}"), false)),
            ),
        };
        let state = Arc::new(Mutex::new(RuntimeState::default()));
        let control = Arc::new(EngineControl::default());
        let telegram = TelegramService::start(config.clone(), state.clone(), control.clone());
        let page = if config.inventory_key_confirmed {
            Page::Dashboard
        } else {
            Page::Settings
        };
        let capture = if config.inventory_key_confirmed {
            None
        } else {
            Some(CaptureField::Inventory)
        };
        Self {
            spawn_priority: config.spawn_priority.join(", "),
            safety_probes: serde_json::to_string_pretty(&config.safety_probes)
                .unwrap_or_else(|_| "[]".into()),
            config,
            state,
            control,
            telegram,
            page,
            settings_tab: SettingsTab::General,
            capture,
            toast,
            emergency_latched: false,
            telegram_pairing_code: String::new(),
        }
    }

    fn start(&mut self) {
        if self.control.running.load(Ordering::SeqCst) {
            return;
        }
        if let Some(path) = discover_launcher(&self.config.launcher_path) {
            self.config.launcher_path = path.to_string_lossy().into_owned();
            let _ = self.config.save();
        } else if self.config.launcher_path.is_empty()
            || !std::path::Path::new(&self.config.launcher_path).is_file()
        {
            if let Some(path) = rfd::FileDialog::new()
                .add_filter("Majestic Launcher", &["exe"])
                .pick_file()
            {
                self.config.launcher_path = path.to_string_lossy().into_owned();
                let _ = self.config.save();
            } else {
                self.toast = Some((
                    "Укажите правильный путь к Majestic Launcher.exe".into(),
                    false,
                ));
                self.page = Page::Settings;
                return;
            }
        }
        match engine::start(
            self.config.clone(),
            self.state.clone(),
            self.control.clone(),
        ) {
            Ok(()) => self.toast = Some(("AntiAFK запущен".into(), true)),
            Err(error) => self.toast = Some((error.to_string(), false)),
        }
    }

    fn save_settings(&mut self) {
        self.config.inventory_key_confirmed = true;
        self.config.spawn_priority = self
            .spawn_priority
            .split(',')
            .map(str::trim)
            .filter(|v| !v.is_empty())
            .map(str::to_owned)
            .collect();
        match serde_json::from_str(&self.safety_probes) {
            Ok(probes) => self.config.safety_probes = probes,
            Err(error) => {
                self.toast = Some((format!("Некорректные защитные датчики: {error}"), false));
                return;
            }
        }
        match self.config.save() {
            Ok(()) => {
                self.toast = Some(("Настройки сохранены".into(), true));
                self.telegram = None;
                self.telegram = TelegramService::start(
                    self.config.clone(),
                    self.state.clone(),
                    self.control.clone(),
                );
            }
            Err(error) => self.toast = Some((error.to_string(), false)),
        }
    }

    fn sidebar(&mut self, ui: &mut egui::Ui) {
        Frame::NONE
            .fill(Color32::from_rgb(13, 16, 22))
            .inner_margin(Margin::same(18))
            .show(ui, |ui| {
                ui.add_space(8.0);
                ui.horizontal(|ui| {
                    let rect = ui
                        .allocate_exact_size(Vec2::splat(38.0), egui::Sense::hover())
                        .0;
                    ui.painter()
                        .rect_filled(rect, CornerRadius::same(11), ACCENT);
                    ui.painter().text(
                        rect.center(),
                        egui::Align2::CENTER_CENTER,
                        "A",
                        FontId::proportional(24.0),
                        Color32::WHITE,
                    );
                    ui.vertical(|ui| {
                        ui.label(RichText::new("AntiAFK").size(21.0).strong().color(TEXT));
                        ui.label(RichText::new("MAJESTIC CONTROL").size(9.0).color(ACCENT));
                    });
                });
                ui.add_space(34.0);
                nav_button(ui, &mut self.page, Page::Dashboard, "⌂", "Главная");
                nav_button(ui, &mut self.page, Page::Log, "≡", "Журнал");
                nav_button(ui, &mut self.page, Page::Settings, "⚙", "Настройки");
                ui.with_layout(Layout::bottom_up(Align::LEFT), |ui| {
                    let running = self.control.running.load(Ordering::SeqCst);
                    ui.label(
                        RichText::new(if running {
                            "●  АВТОМАТИЗАЦИЯ АКТИВНА"
                        } else {
                            "●  ГОТОВО К ЗАПУСКУ"
                        })
                        .size(10.0)
                        .color(if running { GREEN } else { MUTED }),
                    );
                    ui.add_space(10.0);
                    ui.label(
                        RichText::new(format!("Rust · Production v{}", metadata::VERSION))
                            .size(11.0)
                            .color(MUTED),
                    );
                });
            });
    }

    fn topbar(&mut self, ui: &mut egui::Ui) {
        Frame::NONE
            .fill(BG)
            .inner_margin(Margin::symmetric(28, 16))
            .show(ui, |ui| {
                ui.set_min_height(44.0);
                ui.horizontal(|ui| {
                    ui.vertical(|ui| {
                        ui.label(
                            RichText::new(match self.page {
                                Page::Dashboard => "Центр управления",
                                Page::Log => "Журнал событий",
                                Page::Settings => "Настройки",
                            })
                            .size(24.0)
                            .strong()
                            .color(TEXT),
                        );
                        ui.label(
                            RichText::new("Безопасная автоматизация игровой сессии")
                                .size(12.0)
                                .color(MUTED),
                        );
                    });
                    ui.with_layout(Layout::right_to_left(Align::Center), |ui| {
                        let running = self.control.running.load(Ordering::SeqCst);
                        if action_button(
                            ui,
                            if running {
                                "Остановить"
                            } else {
                                "Запустить"
                            },
                            !running,
                        ) {
                            if running {
                                engine::stop(&self.control);
                                self.toast = Some(("Остановка принята".into(), true));
                            } else {
                                self.start();
                            }
                        }
                        if ui
                            .add_enabled(
                                running,
                                egui::Button::new(RichText::new("Проверить PayDay").color(TEXT))
                                    .fill(PANEL_2)
                                    .corner_radius(10)
                                    .min_size(Vec2::new(150.0, 40.0)),
                            )
                            .clicked()
                        {
                            engine::force_payday(&self.control);
                            self.toast = Some(("Проверка PayDay запрошена".into(), true));
                        }
                    });
                });
            });
    }

    fn dashboard(&mut self, ui: &mut egui::Ui) {
        let state = self.state.lock().unwrap().clone();
        ui.add_space(8.0);
        status_banner(ui, &state);
        ui.add_space(16.0);
        let payday_display = if state.payday_status == "проверка ещё не выполнялась"
        {
            format!("Собрано: {}\nНе проверялся", state.paydays_collected)
        } else {
            format!(
                "Собрано: {}\n{}",
                state.paydays_collected, state.payday_status
            )
        };
        ui.columns(4, |columns| {
            metric(&mut columns[0], "PAYDAY", "₽", &payday_display, ACCENT);
            metric(
                &mut columns[1],
                "ЗДОРОВЬЕ",
                "♥",
                &state.health.map(|v| format!("{v}%")).unwrap_or("—".into()),
                Color32::from_rgb(232, 55, 72),
            );
            metric(
                &mut columns[2],
                "ЕДА",
                "●",
                &state.food.map(|v| format!("{v}%")).unwrap_or("—".into()),
                YELLOW,
            );
            metric(
                &mut columns[3],
                "ВОДА",
                "◆",
                &state.water.map(|v| format!("{v}%")).unwrap_or("—".into()),
                BLUE,
            );
        });
        ui.add_space(16.0);
        let events_width = ui.available_width();
        Frame::NONE
            .fill(PANEL)
            .corner_radius(14)
            .inner_margin(Margin::same(20))
            .show(ui, |ui| {
                ui.horizontal(|ui| {
                    ui.label(
                        RichText::new("Текущий процесс")
                            .size(16.0)
                            .strong()
                            .color(TEXT),
                    );
                    ui.with_layout(Layout::right_to_left(Align::Center), |ui| {
                        if ui.button("Цикл сейчас").clicked() {
                            engine::force_cycle(&self.control);
                        }
                    });
                });
                ui.add_space(12.0);
                ui.label(
                    RichText::new(if state.current_step.is_empty() {
                        &state.status
                    } else {
                        &state.current_step
                    })
                    .size(15.0)
                    .color(TEXT),
                );
                if let Some(deadline) = state.next_cycle_at {
                    let seconds = deadline
                        .saturating_duration_since(std::time::Instant::now())
                        .as_secs();
                    ui.add_space(8.0);
                    ui.label(
                        RichText::new(format!(
                            "Следующий цикл через {}:{:02}",
                            seconds / 60,
                            seconds % 60
                        ))
                        .color(MUTED),
                    );
                }
                if !state.last_error.is_empty() {
                    ui.add_space(12.0);
                    ui.colored_label(ACCENT, &state.last_error);
                }
            });
        ui.add_space(16.0);
        Frame::NONE
            .fill(PANEL)
            .corner_radius(14)
            .inner_margin(Margin::same(20))
            .show(ui, |ui| {
                ui.set_min_width((events_width - 40.0).max(200.0));
                ui.label(
                    RichText::new("Последние события")
                        .size(16.0)
                        .strong()
                        .color(TEXT),
                );
                ui.add_space(10.0);
                for line in state.log.iter().rev().take(7).rev() {
                    ui.label(RichText::new(line).size(12.0).color(MUTED));
                }
            });
    }

    fn log_page(&mut self, ui: &mut egui::Ui) {
        let state = self.state.lock().unwrap();
        Frame::NONE
            .fill(PANEL)
            .corner_radius(14)
            .inner_margin(Margin::same(18))
            .show(ui, |ui| {
                ui.horizontal(|ui| {
                    ui.label(
                        RichText::new("Живой журнал")
                            .size(17.0)
                            .strong()
                            .color(TEXT),
                    );
                    ui.with_layout(Layout::right_to_left(Align::Center), |ui| {
                        if ui.button("Открыть файл").clicked() {
                            let _ = std::process::Command::new("explorer")
                                .arg(crate::paths::log_path())
                                .spawn();
                        }
                    });
                });
                ui.separator();
                egui::ScrollArea::vertical()
                    .stick_to_bottom(true)
                    .show(ui, |ui| {
                        for line in &state.log {
                            ui.label(RichText::new(line).monospace().size(12.0).color(MUTED));
                        }
                    });
            });
    }

    fn settings(&mut self, ui: &mut egui::Ui) {
        ui.horizontal_wrapped(|ui| {
            for (tab, label) in [
                (SettingsTab::General, "Основное"),
                (SettingsTab::Timings, "Тайминги"),
                (SettingsTab::Recognition, "Распознавание"),
                (SettingsTab::Telegram, "Telegram"),
                (SettingsTab::Safety, "Безопасность"),
            ] {
                if ui
                    .selectable_label(self.settings_tab == tab, label)
                    .clicked()
                {
                    self.settings_tab = tab
                }
            }
        });
        ui.add_space(14.0);
        Frame::NONE
            .fill(PANEL)
            .corner_radius(14)
            .inner_margin(Margin::same(22))
            .show(ui, |ui| {
                egui::ScrollArea::vertical().show(ui, |ui| match self.settings_tab {
                    SettingsTab::General => self.general_settings(ui),
                    SettingsTab::Timings => self.timing_settings(ui),
                    SettingsTab::Recognition => self.recognition_settings(ui),
                    SettingsTab::Telegram => self.telegram_settings(ui),
                    SettingsTab::Safety => self.safety_settings(ui),
                });
            });
        ui.add_space(14.0);
        ui.with_layout(Layout::right_to_left(Align::Center), |ui| {
            if action_button(ui, "Сохранить настройки", true) {
                self.save_settings();
            }
        });
    }

    fn general_settings(&mut self, ui: &mut egui::Ui) {
        section(ui, "Игра и запуск");
        text_row(ui, "Заголовок окна", &mut self.config.window_title);
        text_row(ui, "Заголовок лаунчера", &mut self.config.launcher_title);
        ui.horizontal(|ui| {
            ui.label(RichText::new("Путь к лаунчеру").color(MUTED));
            ui.add(egui::TextEdit::singleline(&mut self.config.launcher_path).desired_width(420.0));
            if ui.button("Обзор").clicked()
                && let Some(path) = rfd::FileDialog::new()
                    .add_filter("Majestic Launcher", &["exe"])
                    .pick_file()
            {
                self.config.launcher_path = path.to_string_lossy().into_owned();
            }
        });
        ui.checkbox(
            &mut self.config.auto_login,
            "Автоматически выбирать персонажа и spawn",
        );
        ui.horizontal(|ui| {
            ui.label("Персонаж");
            ui.add(egui::Slider::new(&mut self.config.character_slot, 1..=3));
            ui.label("Номер spawn");
            ui.add(egui::DragValue::new(&mut self.config.spawn_index).range(0..=12));
        });
        text_row(
            ui,
            "Приоритеты spawn через запятую",
            &mut self.spawn_priority,
        );
        text_row(
            ui,
            "Файл spawn-шаблонов",
            &mut self.config.spawn_template_path,
        );
        ui.add_space(18.0);
        section(ui, "Назначение клавиш");
        key_row(
            ui,
            "Планшет",
            &mut self.config.tablet_key,
            &mut self.capture,
            CaptureField::Tablet,
        );
        key_row(
            ui,
            "Инвентарь",
            &mut self.config.inventory_key,
            &mut self.capture,
            CaptureField::Inventory,
        );
        key_row(
            ui,
            "Закрытие телефона",
            &mut self.config.phone_close_key,
            &mut self.capture,
            CaptureField::Phone,
        );
        key_row(
            ui,
            "Использование ИРП",
            &mut self.config.ration_use_key,
            &mut self.capture,
            CaptureField::RationUse,
        );
    }
    fn timing_settings(&mut self, ui: &mut egui::Ui) {
        section(ui, "Интервалы цикла");
        number_pair(
            ui,
            "Пауза между циклами, сек",
            &mut self.config.cycle_min_seconds,
            &mut self.config.cycle_max_seconds,
        );
        number_pair(
            ui,
            "Длительность W, сек",
            &mut self.config.walk_min_seconds,
            &mut self.config.walk_max_seconds,
        );
        number_pair(
            ui,
            "Длительность A/S/C, сек",
            &mut self.config.turn_min_seconds,
            &mut self.config.turn_max_seconds,
        );
        number_pair(
            ui,
            "Фоновое ожидание, сек",
            &mut self.config.background_min_seconds,
            &mut self.config.background_max_seconds,
        );
        number_pair(
            ui,
            "Повтор интерфейса, сек",
            &mut self.config.restricted_retry_min_seconds,
            &mut self.config.restricted_retry_max_seconds,
        );
        number_row(
            ui,
            "Разброс таймингов",
            &mut self.config.timing_jitter_ratio,
        );
        number_row(
            ui,
            "Ожидание планшета",
            &mut self.config.tablet_open_seconds,
        );
        number_row(
            ui,
            "Ожидание маркетплейса",
            &mut self.config.marketplace_open_seconds,
        );
    }
    fn recognition_settings(&mut self, ui: &mut egui::Ui) {
        section(ui, "PayDay и интерфейс");
        ui.checkbox(
            &mut self.config.payday_check_enabled,
            "Проверять PayDay автоматически",
        );
        number_row(
            ui,
            "Интервал PayDay, сек",
            &mut self.config.payday_check_interval_seconds,
        );
        number_row(
            ui,
            "Ожидание меню F2, сек",
            &mut self.config.payday_menu_open_seconds,
        );
        ui.add_space(16.0);
        section(ui, "Здоровье, еда и вода");
        ui.horizontal(|ui| {
            ui.label(RichText::new("Интерфейс инвентаря").color(MUTED));
            egui::ComboBox::from_id_salt("inventory-vitals-layout")
                .selected_text(self.config.vitals_layout.label())
                .show_ui(ui, |ui| {
                    for layout in [VitalsLayout::Standard, VitalsLayout::CortezRonin] {
                        ui.selectable_value(&mut self.config.vitals_layout, layout, layout.label());
                    }
                });
        });
        ui.checkbox(
            &mut self.config.auto_consume_enabled,
            "Автоматически использовать ИРП при еде или воде 0",
        );
        number_row(
            ui,
            "Интервал проверки показателей, сек",
            &mut self.config.vitals_check_interval_seconds,
        );
        number_row(
            ui,
            "Максимальное ожидание употребления, сек",
            &mut self.config.consume_wait_timeout_seconds,
        );
        ui.label(
            RichText::new("Проверяются два слота ИРП в правом нижнем углу инвентаря.").color(MUTED),
        );
        ui.add_space(16.0);
        section(ui, "Окно игры");
        ui.checkbox(
            &mut self.config.accept_any_aspect_ratio,
            "Разрешить любые пропорции окна",
        );
        number_row(
            ui,
            "Допуск пропорций окна",
            &mut self.config.aspect_tolerance,
        );
        ui.checkbox(
            &mut self.config.require_borderless_fullscreen,
            "Требовать полноэкранный режим в окне",
        );
        text_row(ui, "Режим профиля", &mut self.config.ui_profile_mode);
        ui.horizontal(|ui| {
            ui.label(RichText::new("Профиль интерфейса").color(MUTED));
            ui.text_edit_singleline(&mut self.config.ui_profile_path);
            if ui.button("Обзор").clicked()
                && let Some(path) = rfd::FileDialog::new()
                    .add_filter("JSON", &["json"])
                    .pick_file()
            {
                self.config.ui_profile_path = path.to_string_lossy().into_owned();
            }
        });
        number_row(
            ui,
            "Порог spawn-шаблона",
            &mut self.config.spawn_match_threshold,
        );
    }
    fn telegram_settings(&mut self, ui: &mut egui::Ui) {
        section(ui, "Telegram Bot API");
        ui.checkbox(&mut self.config.telegram_enabled, "Включить Telegram");
        ui.horizontal(|ui| {
            ui.label(RichText::new("Токен бота").color(MUTED));
            ui.add(
                egui::TextEdit::singleline(&mut self.config.telegram_token)
                    .password(true)
                    .desired_width(420.0),
            );
        });
        if let Some(service) = &self.telegram {
            let (paired, pairing_pending, message) = {
                let status = service.status.lock().unwrap();
                (
                    status.paired,
                    status.pairing_pending,
                    status.message.clone(),
                )
            };
            ui.add_space(12.0);
            let pairing_label = if paired {
                "Telegram привязан"
            } else if pairing_pending {
                "Бот отправил код — введите его ниже"
            } else {
                "Откройте бота и нажмите Start для получения кода"
            };
            ui.colored_label(if paired { GREEN } else { YELLOW }, pairing_label);
            ui.label(RichText::new(message).color(MUTED));
            if !paired {
                ui.horizontal(|ui| {
                    ui.add(
                        egui::TextEdit::singleline(&mut self.telegram_pairing_code)
                            .hint_text("6-значный код из бота")
                            .char_limit(6)
                            .desired_width(190.0),
                    );
                    if ui
                        .add_enabled(
                            pairing_pending && self.telegram_pairing_code.len() == 6,
                            egui::Button::new("Привязать"),
                        )
                        .clicked()
                    {
                        match service.confirm_pairing_code(&self.telegram_pairing_code) {
                            Ok(true) => {
                                self.telegram_pairing_code.clear();
                                self.toast = Some(("Telegram успешно привязан".into(), true));
                            }
                            Ok(false) => {
                                self.toast = Some(("Проверьте код привязки".into(), false));
                            }
                            Err(error) => {
                                self.toast = Some((error.to_string(), false));
                            }
                        }
                    }
                });
            }
        } else {
            ui.label(RichText::new("Telegram выключен").color(MUTED));
        }
    }
    fn safety_settings(&mut self, ui: &mut egui::Ui) {
        section(ui, "Защитные остановки");
        ui.checkbox(
            &mut self.config.emergency_hotkey_enabled,
            "Аварийная остановка F12",
        );
        number_row(
            ui,
            "Таймаут неизвестного экрана",
            &mut self.config.unknown_state_timeout_seconds,
        );
        number_row(
            ui,
            "Интервал диагностических снимков",
            &mut self.config.diagnostic_capture_interval_seconds,
        );
        ui.checkbox(
            &mut self.config.minimize_to_tray,
            "Сворачивать через кнопку минимизации",
        );
        ui.label(RichText::new("Защитные датчики JSON").color(MUTED));
        ui.add(
            egui::TextEdit::multiline(&mut self.safety_probes)
                .desired_rows(9)
                .code_editor()
                .desired_width(f32::INFINITY),
        );
    }

    fn capture_overlay(&mut self, ctx: &egui::Context) {
        let Some(field) = self.capture else { return };
        egui::Window::new("Назначение клавиши")
            .collapsible(false)
            .resizable(false)
            .anchor(egui::Align2::CENTER_CENTER, Vec2::ZERO)
            .show(ctx, |ui| {
                ui.set_min_width(400.0);
                ui.label(
                    RichText::new("Нажмите нужную клавишу")
                        .size(20.0)
                        .strong()
                        .color(TEXT),
                );
                ui.label(
                    RichText::new("Поддерживаются Tab, PgUp, стрелки, F1–F12 и цифровой блок.")
                        .color(MUTED),
                );
                ui.add_space(16.0);
                if ui.button("Отмена").clicked() {
                    self.capture = None;
                }
            });
        let events = ctx.input(|input| input.events.clone());
        for event in events {
            if let egui::Event::Key {
                key,
                pressed: true,
                modifiers,
                ..
            } = event
                && let Some(name) = egui_key_name(key, modifiers)
            {
                match field {
                    CaptureField::Tablet => self.config.tablet_key = name,
                    CaptureField::Inventory => self.config.inventory_key = name,
                    CaptureField::Phone => self.config.phone_close_key = name,
                    CaptureField::RationUse => self.config.ration_use_key = name,
                }
                self.capture = None;
                break;
            }
        }
    }
}

impl eframe::App for AntiAfkApp {
    fn ui(&mut self, ui: &mut egui::Ui, _frame: &mut eframe::Frame) {
        let ctx = ui.ctx().clone();
        ctx.request_repaint_after(std::time::Duration::from_millis(250));
        if self.control.exit_application.load(Ordering::SeqCst) {
            ctx.send_viewport_cmd(egui::ViewportCommand::Close);
            return;
        }
        let emergency_pressed = crate::platform::global_key_pressed(0x7b);
        if self.config.emergency_hotkey_enabled && emergency_pressed && !self.emergency_latched {
            engine::stop(&self.control);
            self.toast = Some(("Аварийная остановка F12".into(), false));
        }
        self.emergency_latched = emergency_pressed;
        let size = ui.available_size();
        ui.horizontal(|ui| {
            ui.allocate_ui_with_layout(
                Vec2::new(232.0, size.y),
                Layout::top_down(Align::Min),
                |ui| self.sidebar(ui),
            );
            ui.allocate_ui_with_layout(
                Vec2::new((size.x - 232.0).max(400.0), size.y),
                Layout::top_down(Align::Min),
                |ui| {
                    self.topbar(ui);
                    Frame::NONE
                        .fill(BG)
                        .inner_margin(Margin::same(28))
                        .show(ui, |ui| match self.page {
                            Page::Dashboard => self.dashboard(ui),
                            Page::Log => self.log_page(ui),
                            Page::Settings => self.settings(ui),
                        });
                },
            );
        });
        self.capture_overlay(&ctx);
        if let Some((message, ok)) = &self.toast {
            egui::Area::new(egui::Id::unique("toast"))
                .anchor(egui::Align2::RIGHT_BOTTOM, [-24.0, -24.0])
                .show(&ctx, |ui| {
                    Frame::NONE
                        .fill(if *ok {
                            Color32::from_rgb(23, 65, 52)
                        } else {
                            Color32::from_rgb(75, 24, 39)
                        })
                        .corner_radius(10)
                        .inner_margin(Margin::symmetric(16, 12))
                        .show(ui, |ui| {
                            ui.label(RichText::new(message).color(TEXT));
                        });
                });
        }
    }
}

impl Drop for AntiAfkApp {
    fn drop(&mut self) {
        engine::stop(&self.control);
    }
}

fn configure_theme(ctx: &egui::Context) {
    let mut visuals = egui::Visuals::dark();
    visuals.panel_fill = BG;
    visuals.window_fill = PANEL;
    visuals.widgets.inactive.bg_fill = PANEL_2;
    visuals.widgets.hovered.bg_fill = Color32::from_rgb(37, 43, 54);
    visuals.widgets.active.bg_fill = ACCENT;
    visuals.selection.bg_fill = ACCENT;
    visuals.override_text_color = Some(TEXT);
    visuals.window_corner_radius = CornerRadius::same(14);
    ctx.set_visuals_of(egui::Theme::Dark, visuals);
    let mut style = (*ctx.style_of(egui::Theme::Dark)).clone();
    style.spacing.item_spacing = Vec2::new(10.0, 10.0);
    style.spacing.button_padding = Vec2::new(14.0, 9.0);
    ctx.set_style_of(egui::Theme::Dark, style);
}
fn nav_button(ui: &mut egui::Ui, current: &mut Page, page: Page, icon: &str, label: &str) {
    let selected = *current == page;
    let response = ui.add(
        egui::Button::new(
            RichText::new(format!("{icon}   {label}"))
                .size(14.0)
                .color(if selected { TEXT } else { MUTED }),
        )
        .fill(if selected {
            Color32::from_rgb(39, 24, 32)
        } else {
            Color32::TRANSPARENT
        })
        .stroke(if selected {
            Stroke::new(1.0, Color32::from_rgb(94, 35, 52))
        } else {
            Stroke::NONE
        })
        .corner_radius(10)
        .min_size(Vec2::new(192.0, 42.0)),
    );
    if response.clicked() {
        *current = page
    }
}
fn action_button(ui: &mut egui::Ui, label: &str, primary: bool) -> bool {
    ui.add(
        egui::Button::new(RichText::new(label).strong().color(TEXT))
            .fill(if primary { ACCENT } else { PANEL_2 })
            .corner_radius(10)
            .min_size(Vec2::new(126.0, 40.0)),
    )
    .clicked()
}
fn status_banner(ui: &mut egui::Ui, state: &RuntimeState) {
    let active = !matches!(
        state.state,
        EngineState::Stopped | EngineState::Error | EngineState::SafetyStop
    );
    let full_width = ui.available_width();
    Frame::NONE
        .fill(PANEL)
        .corner_radius(14)
        .inner_margin(Margin::same(20))
        .show(ui, |ui| {
            ui.set_min_width((full_width - 40.0).max(200.0));
            ui.horizontal(|ui| {
                let color = if active {
                    GREEN
                } else if matches!(state.state, EngineState::Error | EngineState::SafetyStop) {
                    ACCENT
                } else {
                    MUTED
                };
                let rect = ui
                    .allocate_exact_size(Vec2::splat(48.0), egui::Sense::hover())
                    .0;
                ui.painter()
                    .circle_filled(rect.center(), 16.0, color.linear_multiply(0.25));
                ui.painter().circle_filled(rect.center(), 6.0, color);
                ui.vertical(|ui| {
                    ui.label(
                        RichText::new(state.state.label().to_uppercase())
                            .size(11.0)
                            .strong()
                            .color(color),
                    );
                    ui.label(RichText::new(&state.status).size(17.0).strong().color(TEXT));
                });
            });
        });
}
fn metric(ui: &mut egui::Ui, title: &str, icon: &str, value: &str, color: Color32) {
    let full_width = ui.available_width();
    Frame::NONE
        .fill(PANEL)
        .corner_radius(14)
        .inner_margin(Margin::same(16))
        .show(ui, |ui| {
            ui.set_min_width((full_width - 32.0).max(100.0));
            ui.horizontal(|ui| {
                ui.label(RichText::new(icon).size(22.0).color(color));
                ui.label(RichText::new(title).size(10.0).strong().color(MUTED));
            });
            ui.add_space(10.0);
            ui.label(
                RichText::new(value)
                    .size(if value.len() < 8 { 24.0 } else { 12.0 })
                    .strong()
                    .color(TEXT),
            );
        });
}
fn section(ui: &mut egui::Ui, label: &str) {
    ui.label(RichText::new(label).size(16.0).strong().color(TEXT));
    ui.separator();
}
fn text_row(ui: &mut egui::Ui, label: &str, value: &mut String) {
    ui.horizontal(|ui| {
        ui.label(RichText::new(label).color(MUTED));
        ui.with_layout(Layout::right_to_left(Align::Center), |ui| {
            ui.add(egui::TextEdit::singleline(value).desired_width(430.0));
        });
    });
}
fn number_row(ui: &mut egui::Ui, label: &str, value: &mut f64) {
    ui.horizontal(|ui| {
        ui.label(RichText::new(label).color(MUTED));
        ui.with_layout(Layout::right_to_left(Align::Center), |ui| {
            ui.add(egui::DragValue::new(value).speed(0.1).range(0.0..=3600.0));
        });
    });
}
fn number_pair(ui: &mut egui::Ui, label: &str, min: &mut f64, max: &mut f64) {
    ui.horizontal(|ui| {
        ui.label(RichText::new(label).color(MUTED));
        ui.with_layout(Layout::right_to_left(Align::Center), |ui| {
            ui.add(egui::DragValue::new(max).speed(0.1));
            ui.label("до");
            ui.add(egui::DragValue::new(min).speed(0.1));
            ui.label("от");
        });
    });
}
fn key_row(
    ui: &mut egui::Ui,
    label: &str,
    value: &mut String,
    capture: &mut Option<CaptureField>,
    field: CaptureField,
) {
    ui.horizontal(|ui| {
        ui.label(RichText::new(label).color(MUTED));
        egui::ComboBox::from_id_salt(label)
            .selected_text(value.as_str())
            .show_ui(ui, |ui| {
                for key in ('A'..='Z')
                    .map(|c| c.to_string())
                    .chain(SPECIAL_KEYS.iter().map(|v| v.to_string()))
                {
                    ui.selectable_value(value, key.clone(), key);
                }
            });
        if ui.button("Нажать клавишу").clicked() {
            *capture = Some(field);
        }
    });
}
fn egui_key_name(key: egui::Key, modifiers: egui::Modifiers) -> Option<String> {
    if modifiers.ctrl {
        return Some("CTRL".into());
    }
    if modifiers.shift {
        return Some("SHIFT".into());
    }
    if modifiers.alt {
        return Some("ALT".into());
    }
    Some(
        match key {
            egui::Key::Tab => "TAB",
            egui::Key::Space => "SPACE",
            egui::Key::Enter => "ENTER",
            egui::Key::Backspace => "BACKSPACE",
            egui::Key::Escape => "ESCAPE",
            egui::Key::PageUp => "PAGEUP",
            egui::Key::PageDown => "PAGEDOWN",
            egui::Key::End => "END",
            egui::Key::Home => "HOME",
            egui::Key::ArrowLeft => "LEFT",
            egui::Key::ArrowUp => "UP",
            egui::Key::ArrowRight => "RIGHT",
            egui::Key::ArrowDown => "DOWN",
            egui::Key::Insert => "INSERT",
            egui::Key::Delete => "DELETE",
            egui::Key::F1 => "F1",
            egui::Key::F2 => "F2",
            egui::Key::F3 => "F3",
            egui::Key::F4 => "F4",
            egui::Key::F5 => "F5",
            egui::Key::F6 => "F6",
            egui::Key::F7 => "F7",
            egui::Key::F8 => "F8",
            egui::Key::F9 => "F9",
            egui::Key::F10 => "F10",
            egui::Key::F11 => "F11",
            egui::Key::F12 => "F12",
            egui::Key::A => "A",
            egui::Key::B => "B",
            egui::Key::C => "C",
            egui::Key::D => "D",
            egui::Key::E => "E",
            egui::Key::F => "F",
            egui::Key::G => "G",
            egui::Key::H => "H",
            egui::Key::I => "I",
            egui::Key::J => "J",
            egui::Key::K => "K",
            egui::Key::L => "L",
            egui::Key::M => "M",
            egui::Key::N => "N",
            egui::Key::O => "O",
            egui::Key::P => "P",
            egui::Key::Q => "Q",
            egui::Key::R => "R",
            egui::Key::S => "S",
            egui::Key::T => "T",
            egui::Key::U => "U",
            egui::Key::V => "V",
            egui::Key::W => "W",
            egui::Key::X => "X",
            egui::Key::Y => "Y",
            egui::Key::Z => "Z",
            _ => return None,
        }
        .into(),
    )
}
