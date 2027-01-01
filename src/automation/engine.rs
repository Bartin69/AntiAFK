//! AntiAFK orchestration state machine and safety workflow.

use anyhow::{Context, Result, bail};
use chrono::Local;
use serde::Serialize;
use std::{
    collections::VecDeque,
    path::{Path, PathBuf},
    process::Command,
    sync::{
        Arc, Mutex,
        atomic::{AtomicBool, Ordering},
    },
    thread,
    time::{Duration, Instant},
};

use crate::{
    config::Config,
    detection::{self, Color},
    inventory,
    ocr::{self, PlayerVitals},
    paths,
    platform::{WindowInfo, WindowsController, virtual_key},
    profile::UiProfile,
    spawn::{SpawnTemplates, sample_signature},
    vision::vitals::InventoryIndicators,
};

const VK_ESCAPE: u16 = 0x1b;
const VK_F2: u16 = 0x71;
const VK_W: u16 = 0x57;
const VK_A: u16 = 0x41;
const VK_S: u16 = 0x53;
const VK_C: u16 = 0x43;

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize)]
pub enum EngineState {
    Stopped,
    WaitingLauncher,
    WaitingGame,
    Loading,
    PreStart,
    CharacterSelect,
    SpawnSelect,
    Marketplace,
    ActiveCycle,
    Sleeping,
    SafetyStop,
    Error,
}

impl EngineState {
    pub fn label(self) -> &'static str {
        match self {
            Self::Stopped => "остановлено",
            Self::WaitingLauncher => "ожидание лаунчера",
            Self::WaitingGame => "ожидание игры",
            Self::Loading => "загрузка",
            Self::PreStart => "стартовый экран",
            Self::CharacterSelect => "выбор персонажа",
            Self::SpawnSelect => "выбор точки появления",
            Self::Marketplace => "маркетплейс",
            Self::ActiveCycle => "активный цикл",
            Self::Sleeping => "ожидание следующего цикла",
            Self::SafetyStop => "защитная остановка",
            Self::Error => "ошибка",
        }
    }
}

#[derive(Debug, Clone, Serialize)]
pub struct RuntimeState {
    pub state: EngineState,
    pub status: String,
    pub current_step: String,
    #[serde(skip)]
    pub next_cycle_at: Option<Instant>,
    pub payday_status: String,
    pub paydays_collected: u32,
    pub vitals_status: String,
    pub supplies_status: String,
    pub health: Option<u8>,
    pub food: Option<u8>,
    pub water: Option<u8>,
    #[serde(skip)]
    pub vitals_checked_at: Option<Instant>,
    pub last_error: String,
    pub latest_screenshot: Option<PathBuf>,
    #[serde(skip)]
    pub log: VecDeque<String>,
    #[serde(skip)]
    pub telegram_notifications: VecDeque<String>,
}

impl Default for RuntimeState {
    fn default() -> Self {
        Self {
            state: EngineState::Stopped,
            status: "Готов к запуску".into(),
            current_step: String::new(),
            next_cycle_at: None,
            payday_status: "проверка ещё не выполнялась".into(),
            paydays_collected: 0,
            vitals_status: "ещё не проверялись".into(),
            supplies_status: "ИРП ещё не проверялся".into(),
            health: None,
            food: None,
            water: None,
            vitals_checked_at: None,
            last_error: String::new(),
            latest_screenshot: None,
            log: VecDeque::new(),
            telegram_notifications: VecDeque::new(),
        }
    }
}

impl RuntimeState {
    pub fn snapshot(&self) -> String {
        let mut lines = vec![format!("Состояние: {}", self.state.label())];
        if self.state == EngineState::ActiveCycle && !self.current_step.is_empty() {
            lines.push(format!("Шаг цикла: {}", self.current_step));
        }
        if let Some(deadline) = self.next_cycle_at {
            lines.push(format!(
                "До следующего цикла: {}",
                format_duration(deadline.saturating_duration_since(Instant::now()))
            ));
        }
        lines.push(format!("Проверка PayDay: {}", self.payday_status));
        lines.push(format!(
            "PayDay собрано за запуск: {}",
            self.paydays_collected
        ));
        lines.push(format!("Здоровье / еда / вода: {}", self.vitals_status));
        lines.push(format!("Питание: {}", self.supplies_status));
        if !self.last_error.is_empty() {
            lines.push(format!("Последняя ошибка: {}", self.last_error));
        }
        lines.join("\n")
    }

    pub fn telegram_snapshot(&self) -> String {
        let icon = match self.state {
            EngineState::SafetyStop | EngineState::Error => "🔴",
            EngineState::Stopped => "⚪️",
            _ => "🟢",
        };
        let mut lines = vec![
            "🛡 <b>AntiAFK · контроль</b>".into(),
            String::new(),
            format!(
                "{icon} <b>Состояние:</b> {}",
                escape_html(self.state.label())
            ),
        ];
        if self.state == EngineState::ActiveCycle && !self.current_step.is_empty() {
            lines.push(format!(
                "🔄 <b>Шаг:</b> {}",
                escape_html(&self.current_step)
            ));
        }
        if let Some(deadline) = self.next_cycle_at {
            lines.push(format!(
                "⏳ <b>Следующий цикл:</b> через {}",
                format_duration(deadline.saturating_duration_since(Instant::now()))
            ));
        }
        lines.push(format!(
            "💰 <b>PayDay:</b> {}",
            escape_html(&self.payday_status)
        ));
        lines.push(format!(
            "💵 <b>Собрано за запуск:</b> {}",
            self.paydays_collected
        ));
        lines.push(String::new());
        if let (Some(h), Some(f), Some(w)) = (self.health, self.food, self.water) {
            lines.extend([
                format!("❤️ <b>Здоровье:</b> {h}"),
                format!("🍔 <b>Еда:</b> {f}"),
                format!("💧 <b>Вода:</b> {w}"),
            ]);
        } else {
            lines.push(format!(
                "❤️🍔💧 <b>Показатели:</b> {}",
                escape_html(&self.vitals_status)
            ));
        }
        lines.push(format!(
            "🍽 <b>Питание:</b> {}",
            escape_html(&self.supplies_status)
        ));
        if !self.last_error.is_empty() {
            lines.extend([
                String::new(),
                format!(
                    "⚠️ <b>Последняя ошибка:</b> {}",
                    escape_html(&self.last_error)
                ),
            ]);
        }
        lines.join("\n")
    }
}

pub struct EngineControl {
    pub stop: AtomicBool,
    pub force_cycle: AtomicBool,
    pub force_payday: AtomicBool,
    pub force_consume: AtomicBool,
    pub running: AtomicBool,
    pub exit_application: AtomicBool,
}

impl Default for EngineControl {
    fn default() -> Self {
        Self {
            stop: false.into(),
            force_cycle: false.into(),
            force_payday: false.into(),
            force_consume: false.into(),
            running: false.into(),
            exit_application: false.into(),
        }
    }
}

pub type SharedState = Arc<Mutex<RuntimeState>>;
pub type SharedControl = Arc<EngineControl>;

pub fn start(config: Config, state: SharedState, control: SharedControl) -> Result<()> {
    if control.running.swap(true, Ordering::SeqCst) {
        bail!("AntiAFK уже запущен");
    }
    control.stop.store(false, Ordering::SeqCst);
    control.exit_application.store(false, Ordering::SeqCst);
    {
        let mut runtime = state.lock().unwrap();
        runtime.payday_status = "проверка ещё не выполнялась".into();
        runtime.paydays_collected = 0;
    }
    thread::Builder::new()
        .name("antiafk-engine".into())
        .spawn(move || {
            let mut runtime = match Runtime::new(config, state.clone(), control.clone()) {
                Ok(value) => value,
                Err(error) => {
                    set_error(&state, &error.to_string());
                    control.running.store(false, Ordering::SeqCst);
                    return;
                }
            };
            if let Err(error) = runtime.run() {
                log::error!("Engine failed: {error:#}");
                set_error(&state, &error.to_string());
            }
            runtime.controller.release_all();
            control.running.store(false, Ordering::SeqCst);
        })?;
    Ok(())
}

pub fn stop(control: &SharedControl) {
    control.stop.store(true, Ordering::SeqCst);
    control.force_cycle.store(true, Ordering::SeqCst);
}
pub fn force_cycle(control: &SharedControl) {
    control.force_cycle.store(true, Ordering::SeqCst);
}
pub fn force_payday(control: &SharedControl) {
    control.force_payday.store(true, Ordering::SeqCst);
    control.force_cycle.store(true, Ordering::SeqCst);
}
pub fn force_consume(control: &SharedControl) {
    control.force_consume.store(true, Ordering::SeqCst);
    control.force_cycle.store(true, Ordering::SeqCst);
}

fn set_error(state: &SharedState, message: &str) {
    let mut state = state.lock().unwrap();
    state.state = EngineState::Error;
    state.last_error = message.into();
    state.status = format!("Ошибка: {message}");
}

struct Runtime {
    config: Config,
    state: SharedState,
    control: SharedControl,
    controller: WindowsController,
    profile: UiProfile,
    builtin_profile: UiProfile,
    spawn_templates: SpawnTemplates,
    marketplace_ready: bool,
    marketplace_failures: u32,
    last_category: usize,
    launcher_started: bool,
    launcher_login_sent: bool,
    unknown_since: Option<Instant>,
    last_capture: Option<Instant>,
    next_payday: Instant,
    next_vitals: Instant,
    last_payday_minutes: Option<u8>,
    ration_warning_sent: bool,
}

impl Runtime {
    fn new(config: Config, state: SharedState, control: SharedControl) -> Result<Self> {
        config.validate()?;
        let profile = UiProfile::load(&config.ui_profile_mode, &config.ui_profile_path)?;
        let builtin_profile = UiProfile::default();
        let configured_templates = PathBuf::from(&config.spawn_template_path);
        let template_path = if configured_templates.is_absolute() {
            configured_templates
        } else {
            paths::app_dir().join(configured_templates)
        };
        let spawn_templates = SpawnTemplates::load(template_path)?;
        Ok(Self {
            controller: WindowsController::new(&config.window_title),
            config,
            state,
            control,
            profile,
            builtin_profile,
            spawn_templates,
            marketplace_ready: false,
            marketplace_failures: 0,
            last_category: usize::MAX,
            launcher_started: false,
            launcher_login_sent: false,
            unknown_since: None,
            last_capture: None,
            next_payday: Instant::now(),
            next_vitals: Instant::now(),
            last_payday_minutes: None,
            ration_warning_sent: false,
        })
    }

    fn run(&mut self) -> Result<()> {
        self.set_state(EngineState::WaitingGame, "Ожидание окна игры");
        while !self.stopped() {
            let Some(game) = self.controller.find_game() else {
                self.drive_launcher()?;
                self.sleep(3.0);
                continue;
            };
            if !self.config.accept_any_aspect_ratio
                && ((game.width as f64 / game.height.max(1) as f64) - 4.0 / 3.0).abs()
                    > self.config.aspect_tolerance
            {
                self.status(&format!(
                    "Нужно разрешение 4:3, сейчас {}×{}",
                    game.width, game.height
                ));
                self.sleep(3.0);
                continue;
            }
            if self.config.require_borderless_fullscreen && !game.borderless_fullscreen {
                self.status("Включите режим «Полноэкранный в окне»");
                self.sleep(3.0);
                continue;
            }
            if self.is_hospital(&game)? {
                self.stop_hospital(&game);
                break;
            }
            if self.is_disconnected(&game)? {
                self.stop_disconnect(&game);
                break;
            }
            if self.is_shutdown_notice(&game)? {
                self.status("Закрываю уведомление выключения Windows; таймер не отменяю");
                self.controller.click(
                    game.handle,
                    self.point(&game, "shutdown_notice_close")[0],
                    self.point(&game, "shutdown_notice_close")[1],
                )?;
                self.sleep(1.0);
                continue;
            }
            if self.is_phone(&game)? {
                self.status(&format!(
                    "Закрываю телефон клавишей {}",
                    self.config.phone_close_key
                ));
                self.close_phone(&game)?;
                continue;
            }
            if let Some(label) = self.matched_safety_probe(&game)? {
                self.safety_stop(
                    &game,
                    &format!("Обнаружено защитное состояние: {label}"),
                    "safety-stop",
                );
                break;
            }
            if self.profile_color(&game, "pre_start_probe", "pre_start")? {
                self.set_state(EngineState::PreStart, "Продолжаю со стартового экрана");
                self.controller.focus(game.handle);
                let p = self.point(&game, "screen_center");
                self.controller.click(game.handle, p[0], p[1])?;
                self.sleep(3.0);
                continue;
            }
            if self.config.auto_login
                && self.profile_color(&game, "character_select_probe", "character_select")?
            {
                self.auto_login(&game)?;
                continue;
            }
            if self.is_pause(&game)? {
                self.status("Обнаружено меню паузы; закрываю");
                if self.close_pause(&game)? {
                    self.marketplace_ready = self.recover_marketplace(&game)?;
                }
                continue;
            }
            if !self.is_world(&game)? && !self.is_marketplace(&game)? {
                let centers = self.find_spawn_centers(&game)?;
                if !centers.is_empty() {
                    self.select_spawn(&game, &centers)?;
                    continue;
                }
                self.handle_unknown(&game)?;
                self.sleep(2.0);
                continue;
            }
            self.unknown_since = None;
            if self.control.force_consume.load(Ordering::SeqCst) {
                self.perform_forced_consumption(&game)?;
                continue;
            }
            if !self.marketplace_ready {
                self.marketplace_ready =
                    self.is_marketplace(&game)? || self.recover_marketplace(&game)?;
                if !self.marketplace_ready {
                    self.restricted_wait();
                    continue;
                }
            }
            self.perform_cycle(&game)?;
        }
        if !matches!(
            self.state.lock().unwrap().state,
            EngineState::Error | EngineState::SafetyStop
        ) {
            self.set_state(EngineState::Stopped, "Остановлено");
        }
        Ok(())
    }

    fn drive_launcher(&mut self) -> Result<()> {
        if let Some(launcher) = self.controller.find_launcher(&self.config.launcher_title) {
            if self.launcher_login_sent {
                return Ok(());
            }
            self.set_state(EngineState::WaitingLauncher, "Выполняю вход через лаунчер");
            if self.controller.focus(launcher.handle) {
                self.sleep(5.0);
                let p = self
                    .profile
                    .launcher_point("project", launcher.width, launcher.height);
                self.controller.click(launcher.handle, p[0], p[1])?;
                self.sleep(2.0);
                let p = self
                    .profile
                    .launcher_point("login", launcher.width, launcher.height);
                self.controller.click(launcher.handle, p[0], p[1])?;
                self.launcher_login_sent = true;
            }
        } else if !self.launcher_started && !self.config.launcher_path.is_empty() {
            let path = Path::new(&self.config.launcher_path);
            if path.is_file() {
                Command::new(path)
                    .current_dir(path.parent().unwrap_or(Path::new(".")))
                    .spawn()?;
                self.launcher_started = true;
                self.set_state(EngineState::WaitingLauncher, "Лаунчер запущен, ожидаю окно");
            }
        }
        Ok(())
    }

    fn perform_cycle(&mut self, game: &WindowInfo) -> Result<()> {
        if self.control.force_consume.load(Ordering::SeqCst) {
            return self.perform_forced_consumption(game);
        }
        let categories = [
            [133, 133],
            [153, 183],
            [156, 227],
            [130, 273],
            [136, 318],
            [114, 365],
            [120, 410],
            [133, 452],
            [121, 496],
            [150, 544],
            [170, 590],
        ];
        let mut category = fastrand::usize(..categories.len());
        while category == self.last_category {
            category = fastrand::usize(..categories.len());
        }
        self.last_category = category;
        let p = scale(categories[category], game.width, game.height);
        self.status(&format!("Маркетплейс: категория {}", category + 1));
        self.controller.click(game.handle, p[0], p[1])?;
        if self.background_wait() {
            return Ok(());
        }
        if self.control.force_consume.load(Ordering::SeqCst) {
            return self.perform_forced_consumption(game);
        }
        let xs = [465, 780, 1095, 1410, 1725];
        let ys = [210, 510, 810];
        let p = scale(
            [
                xs[fastrand::usize(..xs.len())] + fastrand::i32(-35..=35),
                ys[fastrand::usize(..ys.len())] + fastrand::i32(-20..=20),
            ],
            game.width,
            game.height,
        );
        self.status("Маркетплейс: просмотр объявления");
        self.controller.click(game.handle, p[0], p[1])?;
        if self.background_wait() {
            return Ok(());
        }
        if self.control.force_consume.load(Ordering::SeqCst) {
            return self.perform_forced_consumption(game);
        }
        self.control.force_cycle.store(false, Ordering::SeqCst);
        let previous = self.controller.foreground_window();
        self.step("активация окна игры");
        if !self.controller.focus(game.handle) {
            self.status("Windows не разрешила активировать игру");
            return Ok(());
        }
        self.sleep(self.jitter(0.8));
        self.step("возврат из маркетплейса в игровой мир");
        if !self.return_to_world(game)? {
            self.marketplace_ready = false;
            return Ok(());
        }
        if self.control.force_consume.swap(false, Ordering::SeqCst) {
            self.step("принудительное использование ИРП");
            self.consume_ration(game);
        }
        if self.payday_due() {
            self.step("проверка PayDay и показателей персонажа");
            self.check_payday(game)?;
        } else if self.vitals_due() {
            self.read_vitals(game);
        }
        if !self.walk()? {
            if self.control.force_consume.load(Ordering::SeqCst) {
                return self.perform_forced_consumption(game);
            }
            return Ok(());
        }
        self.step("возврат в маркетплейс");
        self.marketplace_ready = self.recover_marketplace(game)?;
        self.controller.release_all();
        if previous != game.handle {
            self.controller.restore_window(previous)
        }
        if !self.marketplace_ready {
            self.restricted_wait();
            return Ok(());
        }
        self.marketplace_failures = 0;
        let delay = random(self.config.cycle_min_seconds, self.config.cycle_max_seconds);
        let deadline = Instant::now() + Duration::from_secs_f64(delay);
        {
            let mut s = self.state.lock().unwrap();
            s.state = EngineState::Sleeping;
            s.current_step.clear();
            s.next_cycle_at = Some(deadline);
            s.status = format!(
                "Ожидание следующего цикла: {}",
                format_duration(Duration::from_secs_f64(delay))
            );
        }
        let mut update = Instant::now() + Duration::from_secs(10);
        while !self.stopped() && Instant::now() < deadline {
            if self.control.force_cycle.swap(false, Ordering::SeqCst) {
                break;
            }
            if Instant::now() >= update {
                self.status(&format!(
                    "Ожидание следующего цикла: {}",
                    format_duration(deadline.saturating_duration_since(Instant::now()))
                ));
                update = Instant::now() + Duration::from_secs(10);
            }
            thread::sleep(Duration::from_millis(250));
        }
        self.state.lock().unwrap().next_cycle_at = None;
        Ok(())
    }

    fn perform_forced_consumption(&mut self, game: &WindowInfo) -> Result<()> {
        self.control.force_consume.store(false, Ordering::SeqCst);
        self.control.force_cycle.store(false, Ordering::SeqCst);
        let previous = self.controller.foreground_window();
        self.step("принудительное использование ИРП");
        if !self.controller.focus(game.handle) {
            self.status("Windows не разрешила активировать игру");
            return Ok(());
        }
        self.sleep(self.jitter(0.8));
        if !self.return_to_world(game)? {
            self.marketplace_ready = false;
            return Ok(());
        }
        self.consume_ration(game);
        self.step("возврат в маркетплейс после еды");
        self.marketplace_ready = self.recover_marketplace(game)?;
        if previous != game.handle {
            self.controller.restore_window(previous);
        }
        Ok(())
    }

    fn return_to_world(&mut self, game: &WindowInfo) -> Result<bool> {
        if self.is_pause(game)? {
            return self.close_pause(game);
        }
        if self.is_phone(game)? {
            return self.close_phone(game);
        }
        if !self.is_marketplace(game)? {
            return self.is_world(game);
        }

        // «Аукцион» is the marketplace root. Escape only navigates inside that
        // hierarchy. Leave the app through its dedicated bottom-left button.
        let exit = self.point(game, "marketplace_exit");
        let mut closed = false;
        for attempt in 1..=2 {
            self.status(&format!(
                "Закрываю маркетплейс кнопкой «Выйти», попытка {attempt}/2"
            ));
            self.controller.click(game.handle, exit[0], exit[1])?;
            self.sleep(self.jitter(1.0));
            if !self.is_marketplace(game)? {
                closed = true;
                break;
            }
        }
        if !closed {
            self.status("Маркетплейс не закрылся кнопкой «Выйти»");
            return Ok(false);
        }
        self.status("Маркетплейс и планшет закрыты кнопкой «Выйти»");
        Ok(!self.is_marketplace(game)? && !self.is_phone(game)? && !self.is_pause(game)?)
    }

    fn walk(&mut self) -> Result<bool> {
        for pass in 1..=2 {
            self.step(&format!("движение, проход {pass}/2"));
            let duration = random(self.config.walk_min_seconds, self.config.walk_max_seconds);
            self.hold(VK_W, duration)?;
            if self.command_interrupt_requested() {
                return Ok(false);
            }
            for (index, key) in [VK_A, VK_S, VK_C].into_iter().enumerate() {
                if self.command_interrupt_requested() {
                    return Ok(false);
                }
                self.hold(
                    key,
                    random(self.config.turn_min_seconds, self.config.turn_max_seconds),
                )?;
                if index < 2 && self.sleep_until_command(random(3.5, 5.5)) {
                    return Ok(false);
                }
            }
        }
        Ok(!self.stopped())
    }

    fn recover_marketplace(&mut self, game: &WindowInfo) -> Result<bool> {
        if self.is_marketplace(game)? {
            return Ok(true);
        }
        if !self.controller.focus(game.handle) {
            return Ok(false);
        }
        self.status(&format!(
            "Открываю планшет ({}) и маркетплейс",
            self.config.tablet_key
        ));
        self.press(virtual_key(&self.config.tablet_key)?, 0.1)?;
        self.sleep(self.jitter(self.config.tablet_open_seconds));
        let center = self.point(game, "screen_center");
        self.controller.click(game.handle, center[0], center[1])?;
        self.sleep(self.jitter(1.0));
        let icon = self.point(game, "marketplace_icon");
        self.controller.click(game.handle, icon[0], icon[1])?;
        self.sleep(self.jitter(self.config.marketplace_open_seconds));
        self.close_marketplace_warning(game)?;
        self.is_marketplace(game)
    }

    fn close_marketplace_warning(&mut self, game: &WindowInfo) -> Result<()> {
        let start = self.point(game, "warning_probe_start");
        let end = self.point(game, "warning_probe_end");
        for x in start[0]..=end[0] {
            for y in start[1]..=end[1] {
                let [r, g, b] = self.controller.pixel(game.left + x, game.top + y)?;
                if r > 180 && g < 100 && b < 100 {
                    let p = self.point(game, "warning_close");
                    self.controller.click(game.handle, p[0], p[1])?;
                    self.sleep(1.0);
                    return Ok(());
                }
            }
        }
        Ok(())
    }

    fn check_payday(&mut self, game: &WindowInfo) -> Result<()> {
        self.control.force_payday.store(false, Ordering::SeqCst);
        self.next_payday = Instant::now()
            + Duration::from_secs_f64(random(
                self.config.payday_check_interval_seconds * 0.8,
                self.config.payday_check_interval_seconds * 1.2,
            ));
        self.status("Проверяю работу AntiAFK по таймеру PayDay");
        let result = (|| -> Result<u8> {
            self.press(VK_F2, 0.1)?;
            self.sleep(self.jitter(self.config.payday_menu_open_seconds));
            let menu = self.capture(game, "payday-menu-latest.bmp")?;
            let mut snapshot = ocr::recognize_image(&menu, "ru-RU")?;
            if ocr::find_text_center(&snapshot, &["Основное"]).is_none() {
                let p = ocr::find_text_center(&snapshot, &["Персонаж"])
                    .unwrap_or_else(|| self.point(game, "payday_character"));
                self.controller.click(game.handle, p[0], p[1])?;
                self.sleep(self.jitter(1.2));
                snapshot =
                    ocr::recognize_image(&self.capture(game, "payday-menu-latest.bmp")?, "ru-RU")?;
            }
            let p = ocr::find_text_center(&snapshot, &["Основное"])
                .unwrap_or_else(|| self.point(game, "payday_main"));
            self.controller.click(game.handle, p[0], p[1])?;
            self.sleep(self.jitter(1.3));
            let image = self.capture(game, "payday-check-latest.bmp")?;
            for language in ["ru-RU", "en-US"] {
                if let Ok(snapshot) = ocr::recognize_image(&image, language)
                    && let Some(value) = ocr::parse_payday_snapshot(&snapshot)
                {
                    return Ok(value);
                }
            }
            bail!("OCR не смог прочитать поле «Время до зарплаты»")
        })();
        match result {
            Ok(minutes) => self.record_payday(minutes),
            Err(error) => {
                self.state.lock().unwrap().payday_status = format!("ошибка проверки: {error}");
                let _ = self.capture(
                    game,
                    &format!(
                        "payday-failure-{}.bmp",
                        Local::now().format("%Y%m%d-%H%M%S")
                    ),
                );
            }
        }
        self.press(VK_ESCAPE, 0.1)?;
        self.sleep(self.jitter(0.5));
        self.read_vitals(game);
        Ok(())
    }

    fn read_vitals(&mut self, game: &WindowInfo) {
        self.step("чтение здоровья, еды и воды");
        self.next_vitals =
            Instant::now() + Duration::from_secs_f64(self.config.vitals_check_interval_seconds);
        let mut read = false;
        let result = self.with_inventory(game, "vitals-check-latest.bmp", |runtime, image, indicators| {
            let vitals = ocr::best_vitals(image, indicators);
            runtime.record_vitals(&vitals);
            read = true;
            if runtime.config.auto_consume_enabled
                && (vitals.food == Some(0) || vitals.water == Some(0))
            {
                runtime.step("еда или вода равна 0 — использую ИРП");
                runtime.use_ration_from_open_inventory(game, image, indicators)?;
            } else if matches!((vitals.food, vitals.water), (Some(food), Some(water)) if food > 0 && water > 0) {
                runtime.ration_warning_sent = false;
                runtime.state.lock().unwrap().supplies_status = "еда и вода выше 0".into();
            }
            Ok(())
        });
        if let Err(error) = result {
            log::warn!("Проверка инвентаря: {error:#}");
            let mut state = self.state.lock().unwrap();
            if !read {
                state.health = None;
                state.food = None;
                state.water = None;
                state.vitals_status = format!("ошибка чтения: {error}");
                state.vitals_checked_at = None;
            } else {
                state.supplies_status = format!("ошибка проверки инвентаря: {error}");
            }
        }
    }

    fn consume_ration(&mut self, game: &WindowInfo) {
        let result = self.with_inventory(
            game,
            "ration-slots-latest.bmp",
            |runtime, image, indicators| {
                runtime.record_vitals(&ocr::best_vitals(image, indicators));
                runtime.use_ration_from_open_inventory(game, image, indicators)
            },
        );
        if let Err(error) = result {
            self.report_ration_unconfirmed(&format!("Не удалось использовать ИРП: {error}"));
        }
    }

    fn with_inventory(
        &mut self,
        game: &WindowInfo,
        diagnostic: &str,
        action: impl FnOnce(&mut Self, &image::RgbImage, InventoryIndicators) -> Result<()>,
    ) -> Result<()> {
        self.require_game_focus(game)?;
        let key = virtual_key(&self.config.inventory_key)?;
        let layout = self.config.vitals_layout;
        let inventory_open = |image: &image::RgbImage| {
            InventoryIndicators::locate(image, layout).is_some()
                || InventoryIndicators::locate(image, layout.alternate()).is_some()
        };
        let initial = self.inventory_frame(game, diagnostic)?;
        let mut open = inventory_open(&initial);
        if !open {
            self.press(key, 0.12)?;
            for _ in 0..8 {
                self.sleep(0.35);
                if self.stopped() {
                    break;
                }
                let image = self.inventory_frame(game, diagnostic)?;
                if inventory_open(&image) {
                    open = true;
                    break;
                }
            }
        }
        if !open {
            bail!("окно инвентаря не распознано");
        }

        let result = (|| {
            self.park_inventory_cursor(game)?;
            self.sleep(0.4);
            let image = self.inventory_frame(game, diagnostic)?;
            let indicators = InventoryIndicators::locate(&image, layout)
                .with_context(|| format!("не найдены показатели профиля «{}»", layout.label()))?;
            action(self, &image, indicators)
        })();
        let close = (|| {
            self.require_game_focus(game)?;
            let image = self.inventory_frame(game, "inventory-close-latest.bmp")?;
            if inventory_open(&image) {
                self.press(key, 0.12)?;
                self.sleep(0.4);
            }
            Ok(())
        })();
        result.and(close)
    }

    fn inventory_frame(&self, game: &WindowInfo, diagnostic: &str) -> Result<image::RgbImage> {
        let path = self.capture(game, diagnostic)?;
        Ok(image::open(path)?.into_rgb8())
    }

    fn require_game_focus(&self, game: &WindowInfo) -> Result<()> {
        if self.controller.foreground_window() != game.handle {
            bail!("окно игры потеряло фокус");
        }
        Ok(())
    }

    fn park_inventory_cursor(&self, game: &WindowInfo) -> Result<()> {
        self.require_game_focus(game)?;
        let [x, y] = scale([365, 530], game.width, game.height);
        self.controller.move_mouse(game.handle, x, y)
    }

    fn use_ration_from_open_inventory(
        &mut self,
        game: &WindowInfo,
        image: &image::RgbImage,
        indicators: InventoryIndicators,
    ) -> Result<()> {
        let slots = [
            self.point(game, "ration_slot_lower"),
            self.point(game, "ration_slot_upper"),
        ];
        let available = inventory::ration_slots(image, slots);
        let Some(first) = available.iter().position(|&present| present) else {
            self.report_no_ration();
            return Ok(());
        };
        let before = ocr::vitals_from_fill(image, indicators);
        if before.food.is_none() || before.water.is_none() {
            bail!("шкалы еды и воды должны быть видны перед использованием");
        }
        let key = virtual_key(&self.config.ration_use_key)?;
        let second = if available[1 - first] {
            1 - first
        } else {
            first
        };
        for (index, selected) in [first, second].into_iter().enumerate() {
            if self.stopped() {
                return Ok(());
            }
            self.require_game_focus(game)?;
            let slot = slots[selected];
            self.status(&format!(
                "ИРП в {} слоте; попытка {}/2, навожу курсор и нажимаю {}",
                if selected == 0 {
                    "нижнем"
                } else {
                    "верхнем"
                },
                index + 1,
                self.config.ration_use_key
            ));
            self.controller.move_mouse(game.handle, slot[0], slot[1])?;
            self.sleep(0.45);
            if self.stopped() {
                return Ok(());
            }
            self.require_game_focus(game)?;
            self.press(key, 0.16)?;
            self.sleep(0.45);
            self.park_inventory_cursor(game)?;
            self.status("Ожидаю завершение приёма ИРП и обновление шкал");

            let deadline = Instant::now()
                + Duration::from_secs_f64(self.config.consume_wait_timeout_seconds.max(10.0));
            let mut growth_seen = false;
            let mut slot_present = None;
            while !self.stopped() && Instant::now() < deadline {
                self.sleep(0.45);
                self.require_game_focus(game)?;
                let check = self.inventory_frame(game, "ration-after-latest.bmp")?;
                let Some(indicators) =
                    InventoryIndicators::locate(&check, self.config.vitals_layout)
                else {
                    slot_present = None;
                    growth_seen = false;
                    continue;
                };
                slot_present = Some(inventory::ration_slots(&check, slots));
                let current = ocr::vitals_from_fill(&check, indicators);
                let grew = ration_effect_confirmed(&before, &current);
                if grew && growth_seen {
                    let vitals = ocr::best_vitals(&check, indicators);
                    self.record_vitals(&vitals);
                    self.report_ration_used(&vitals);
                    return Ok(());
                }
                growth_seen = grew;
            }
            if self.stopped() {
                return Ok(());
            }
            let Some(present) = slot_present else {
                self.report_ration_unconfirmed("После нажатия не удалось распознать инвентарь");
                return Ok(());
            };
            if !present[selected] {
                self.report_ration_unconfirmed(
                    "ИРП исчез из слота, рост еды или воды не подтверждён",
                );
                return Ok(());
            }
            if index == 0 && !present[second] {
                break;
            }
        }
        self.report_ration_unconfirmed("ИРП остался в слоте, рост еды или воды не подтверждён");
        Ok(())
    }

    fn record_vitals(&self, vitals: &PlayerVitals) {
        let text = format!(
            "здоровье {}, еда {}, вода {}",
            format_vital(vitals.health),
            format_vital(vitals.food),
            format_vital(vitals.water)
        );
        log::info!("Показатели инвентаря: {text}");
        let mut state = self.state.lock().unwrap();
        state.health = vitals.health;
        state.food = vitals.food;
        state.water = vitals.water;
        state.vitals_status = text;
        state.vitals_checked_at = Some(Instant::now());
    }

    fn report_no_ration(&mut self) {
        let message = "В двух настроенных слотах ИРП не найден. Без еды или воды персонаж будет терять здоровье";
        self.status(message);
        let mut state = self.state.lock().unwrap();
        state.current_step = message.into();
        state.supplies_status = message.into();
        if !self.ration_warning_sent {
            state
                .telegram_notifications
                .push_back(format!("⚠️ <b>ИРП не найден</b>\n\n{message}"));
        }
        self.ration_warning_sent = true;
    }

    fn report_ration_used(&mut self, vitals: &PlayerVitals) {
        let message = format!(
            "ИРП использован: еда {}, вода {}",
            format_vital(vitals.food),
            format_vital(vitals.water)
        );
        self.status(&message);
        let mut state = self.state.lock().unwrap();
        state.current_step = message.clone();
        state.supplies_status = message.clone();
        state
            .telegram_notifications
            .push_back(format!("✅ <b>{}</b>", escape_html(&message)));
        self.ration_warning_sent = false;
    }

    fn report_ration_unconfirmed(&mut self, message: &str) {
        self.status(message);
        let mut state = self.state.lock().unwrap();
        state.current_step = message.into();
        state.supplies_status = message.into();
        state.telegram_notifications.push_back(format!(
            "⚠️ <b>Эффект ИРП не подтверждён</b>\n\n{}",
            escape_html(message)
        ));
    }

    fn record_payday(&mut self, minutes: u8) {
        let collected = self
            .last_payday_minutes
            .is_some_and(|previous| payday_rolled_over(previous, minutes));
        {
            let mut state = self.state.lock().unwrap();
            if collected {
                state.paydays_collected += 1;
            }
        }
        let text = match self.last_payday_minutes {
            None => format!("базовое значение: {minutes} мин"),
            Some(previous) if minutes < previous => {
                format!("работает: {previous} → {minutes} мин")
            }
            Some(previous) if minutes > previous => {
                format!("PayDay получен: {previous} → {minutes} мин")
            }
            Some(_) => {
                format!("ВНИМАНИЕ: осталось {minutes} мин без изменения")
            }
        };
        self.last_payday_minutes = Some(minutes);
        self.state.lock().unwrap().payday_status = text;
    }

    fn payday_due(&self) -> bool {
        self.control.force_payday.load(Ordering::SeqCst)
            || (self.config.payday_check_enabled && Instant::now() >= self.next_payday)
    }

    fn vitals_due(&self) -> bool {
        Instant::now() >= self.next_vitals
    }

    fn auto_login(&mut self, game: &WindowInfo) -> Result<()> {
        self.set_state(EngineState::CharacterSelect, "Выбираю персонажа");
        let slot = self.config.character_slot;
        let select = self.point(game, &format!("character_{slot}"));
        let confirm = self.point(game, &format!("character_{slot}_confirm"));
        self.controller.focus(game.handle);
        self.sleep(3.0);
        self.controller.click(game.handle, select[0], select[1])?;
        self.sleep(4.0);
        self.controller.click(game.handle, confirm[0], confirm[1])?;
        self.sleep(8.0);
        Ok(())
    }

    fn select_spawn(&mut self, game: &WindowInfo, centers: &[i32]) -> Result<()> {
        self.set_state(EngineState::SpawnSelect, "Выбираю точку появления");
        let y = self.point(game, "spawn_center")[1];
        let radius = ((self.profile.spawn_radius as f64 * game.width as f64
            / self.profile.base_width as f64)
            * 0.72)
            .round()
            .max(6.0) as i32;
        let labels: Vec<String> = centers
            .iter()
            .map(|x| {
                let signature = sample_signature(
                    |px, py| self.controller.pixel(px, py).unwrap_or([0, 0, 0]),
                    [game.left + *x, game.top + y],
                    radius,
                );
                self.spawn_templates
                    .match_label(&signature, self.config.spawn_match_threshold)
                    .map(|item| item.0)
                    .unwrap_or_default()
            })
            .collect();
        let index = self
            .config
            .spawn_priority
            .iter()
            .find_map(|wanted| {
                let wanted = wanted.trim().to_lowercase().replace(' ', "_");
                labels.iter().position(|label| label == &wanted)
            })
            .unwrap_or_else(|| {
                if self.config.spawn_index == 0 {
                    0
                } else {
                    (self.config.spawn_index - 1).min(centers.len() - 1)
                }
            });
        for attempt in 1..=3 {
            self.status(&format!(
                "Выбираю spawn {} из {}, попытка {attempt}/3",
                index + 1,
                centers.len()
            ));
            self.controller.focus(game.handle);
            self.controller.click(game.handle, centers[index], y)?;
            self.sleep(4.0);
            if self.is_world(game)? || self.find_spawn_centers(game)?.is_empty() {
                return Ok(());
            }
        }
        Ok(())
    }

    fn find_spawn_centers(&self, game: &WindowInfo) -> Result<Vec<i32>> {
        let center = self.point(game, "spawn_center");
        let pitch = (self.profile.spawn_pitch as f64 * game.width as f64
            / self.profile.base_width as f64)
            .round()
            .max(20.0) as i32;
        let radius = (self.profile.spawn_radius as f64 * game.width as f64
            / self.profile.base_width as f64)
            .round()
            .max(8.0) as i32;
        let mut best = (0.0, Vec::new());
        for count in 1..=12 {
            let start = center[0] - (count - 1) * pitch / 2;
            let centers: Vec<i32> = (0..count).map(|i| start + i * pitch).collect();
            let mut scores = Vec::new();
            for x in &centers {
                scores.push(self.spawn_score(game, *x, center[1], radius)?)
            }
            let score = scores.iter().sum::<f64>() / count as f64 - count as f64 * 0.002;
            if scores.iter().all(|v| *v >= 0.22) && score > best.0 {
                best = (score, centers)
            }
        }
        Ok(best.1)
    }
    fn spawn_score(&self, game: &WindowInfo, cx: i32, cy: i32, r: i32) -> Result<f64> {
        let mut dark = 0;
        let mut bright = 0;
        let mut total = 0;
        let step = (r / 7).max(2);
        for dx in (-r..=r).step_by(step as usize) {
            for dy in (-r..=r).step_by(step as usize) {
                if dx * dx + dy * dy > r * r {
                    continue;
                }
                let [red, green, blue] = self
                    .controller
                    .pixel(game.left + cx + dx, game.top + cy + dy)?;
                let l = (red as u16 * 3 + green as u16 * 6 + blue as u16) / 10;
                if l < 85 {
                    dark += 1
                }
                if l > 175 {
                    bright += 1
                }
                total += 1
            }
        }
        Ok((dark as f64 + bright as f64 * 1.8) / (total as f64 * 1.8).max(1.0))
    }

    fn close_pause(&mut self, game: &WindowInfo) -> Result<bool> {
        self.controller.focus(game.handle);
        for _ in 0..4 {
            if !self.is_pause(game)? {
                return Ok(true);
            }
            self.press(VK_ESCAPE, 0.1)?;
            self.sleep(self.jitter(0.75));
        }
        Ok(!self.is_pause(game)?)
    }
    fn close_phone(&mut self, game: &WindowInfo) -> Result<bool> {
        self.controller.focus(game.handle);
        self.press(virtual_key(&self.config.phone_close_key)?, 0.1)?;
        self.sleep(self.jitter(0.8));
        Ok(!self.is_phone(game)?)
    }

    fn is_world(&self, g: &WindowInfo) -> Result<bool> {
        self.profile_color(g, "hud_probe", "hud")
    }
    fn is_marketplace(&self, g: &WindowInfo) -> Result<bool> {
        let p = self.point(g, "marketplace_probe");
        let [r, green, b] = self.controller.pixel(g.left + p[0], g.top + p[1])?;
        Ok(
            (40..=85).contains(&r) && (110..=160).contains(&green) && (190..=245).contains(&b)
                || (15..=50).contains(&r) && (45..=90).contains(&green) && (85..=130).contains(&b),
        )
    }
    fn is_pause(&self, g: &WindowInfo) -> Result<bool> {
        Ok(detection::is_pause_menu_pattern(
            self.probes(
                g,
                &[
                    "map_selected_left_probe",
                    "map_selected_right_probe",
                    "pause_information_left_probe",
                    "pause_information_right_probe",
                    "pause_settings_left_probe",
                    "pause_settings_right_probe",
                    "map_canvas_probe",
                ],
            )?
            .try_into()
            .unwrap(),
        ))
    }
    fn is_shutdown_notice(&self, g: &WindowInfo) -> Result<bool> {
        Ok(detection::is_shutdown_notice_pattern(
            self.probes(
                g,
                &[
                    "shutdown_notice_left_probe",
                    "shutdown_notice_center_probe",
                    "shutdown_notice_right_probe",
                    "shutdown_notice_button_probe",
                ],
            )?
            .try_into()
            .unwrap(),
        ))
    }
    fn is_hospital(&self, g: &WindowInfo) -> Result<bool> {
        Ok(detection::is_hospital_modal_pattern(
            self.probes(
                g,
                &[
                    "hospital_background_top_probe",
                    "hospital_background_center_probe",
                    "hospital_left_button_probe",
                    "hospital_right_button_probe",
                    "hospital_outside_left_probe",
                    "hospital_outside_right_probe",
                ],
            )?
            .try_into()
            .unwrap(),
        ))
    }
    fn is_phone(&self, g: &WindowInfo) -> Result<bool> {
        Ok(detection::is_phone_panel_pattern(
            self.probes(
                g,
                &[
                    "phone_left_border_probe",
                    "phone_right_border_probe",
                    "phone_screen_top_probe",
                    "phone_screen_center_probe",
                    "phone_screen_bottom_probe",
                ],
            )?
            .try_into()
            .unwrap(),
        ))
    }
    fn is_disconnected(&self, g: &WindowInfo) -> Result<bool> {
        Ok(detection::is_disconnected_screen_pattern(
            self.probes(
                g,
                &[
                    "disconnect_modal_probe",
                    "disconnect_button_probe",
                    "disconnect_icon_probe",
                    "disconnect_outside_left_probe",
                    "disconnect_outside_right_probe",
                ],
            )?
            .try_into()
            .unwrap(),
        ))
    }
    fn probes(&self, g: &WindowInfo, names: &[&str]) -> Result<Vec<Color>> {
        names
            .iter()
            .map(|name| {
                let p = self.point(g, name);
                self.controller.pixel(g.left + p[0], g.top + p[1])
            })
            .collect()
    }
    fn profile_color(&self, g: &WindowInfo, point: &str, color: &str) -> Result<bool> {
        let matches = |profile: &UiProfile| -> Result<bool> {
            let p = profile.point(point, g.width, g.height);
            let expected = profile
                .colors
                .get(color)
                .context("В профиле отсутствует цвет")?;
            Ok(detection::color_matches(
                self.controller.pixel(g.left + p[0], g.top + p[1])?,
                [expected[0] as u8, expected[1] as u8, expected[2] as u8],
                expected[3] as u8,
            ))
        };
        let custom = matches(&self.profile)?;
        if self.config.ui_profile_mode == "verify" {
            Ok(custom && matches(&self.builtin_profile)?)
        } else {
            Ok(custom)
        }
    }
    fn point(&self, g: &WindowInfo, name: &str) -> [i32; 2] {
        self.profile.point(name, g.width, g.height)
    }

    fn matched_safety_probe(&self, g: &WindowInfo) -> Result<Option<String>> {
        for probe in &self.config.safety_probes {
            let p = scale(probe.point, g.width, g.height);
            if detection::color_matches(
                self.controller.pixel(g.left + p[0], g.top + p[1])?,
                probe.color,
                probe.tolerance,
            ) {
                return Ok(Some(probe.label.clone()));
            }
        }
        Ok(None)
    }
    fn stop_hospital(&mut self, g: &WindowInfo) {
        self.safety_stop(
            g,
            "Обнаружено окно больницы. AntiAFK остановлен для защиты от бана.",
            "hospital-stop",
        )
    }
    fn stop_disconnect(&mut self, g: &WindowInfo) {
        self.safety_stop(
            g,
            "Обнаружен Restart server / разрыв соединения. Majestic и AntiAFK полностью завершены.",
            "disconnect-stop",
        );
        let _ = self.controller.terminate_window_process(g.handle);
        self.control.exit_application.store(true, Ordering::SeqCst)
    }
    fn safety_stop(&mut self, g: &WindowInfo, message: &str, prefix: &str) {
        let _ = self.capture(
            g,
            &format!("{prefix}-{}.bmp", Local::now().format("%Y%m%d-%H%M%S")),
        );
        {
            let mut s = self.state.lock().unwrap();
            s.state = EngineState::SafetyStop;
            s.status = message.into();
            s.last_error = message.into();
        }
        self.control.stop.store(true, Ordering::SeqCst)
    }

    fn handle_unknown(&mut self, g: &WindowInfo) -> Result<()> {
        let now = Instant::now();
        let started = *self.unknown_since.get_or_insert(now);
        if self.last_capture.is_none_or(|last| {
            now.duration_since(last).as_secs_f64()
                >= self.config.diagnostic_capture_interval_seconds
        }) {
            self.last_capture = Some(now);
            let _ = self.capture(
                g,
                &format!(
                    "unknown-screen-{}.bmp",
                    Local::now().format("%Y%m%d-%H%M%S")
                ),
            );
        }
        if now.duration_since(started).as_secs_f64() >= self.config.unknown_state_timeout_seconds {
            self.state.lock().unwrap().last_error =
                "Экран не распознан; автоматизация безопасно остановлена".into();
            self.control.stop.store(true, Ordering::SeqCst);
        }
        Ok(())
    }
    fn capture(&self, g: &WindowInfo, name: &str) -> Result<PathBuf> {
        let dir = paths::diagnostics_dir();
        std::fs::create_dir_all(&dir)?;
        let path = dir.join(name);
        self.controller.capture(g, &path)?;
        self.state.lock().unwrap().latest_screenshot = Some(path.clone());
        Ok(path)
    }

    fn restricted_wait(&mut self) {
        self.marketplace_failures += 1;
        let delay = if self.marketplace_failures < 3 {
            3.0
        } else {
            random(
                self.config.restricted_retry_min_seconds,
                self.config.restricted_retry_max_seconds,
            )
        };
        self.set_state(
            EngineState::Loading,
            &format!(
                "Маркетплейс временно недоступен; повторю через {:.0} с",
                delay
            ),
        );
        self.sleep(delay)
    }
    fn background_wait(&self) -> bool {
        let delay = random(
            self.config.background_min_seconds,
            self.config.background_max_seconds,
        );
        self.status(&format!("Фоновое ожидание: {:.0} с", delay));
        let deadline = Instant::now() + Duration::from_secs_f64(delay);
        while Instant::now() < deadline && !self.stopped() {
            if self.control.force_cycle.load(Ordering::SeqCst) {
                return false;
            }
            thread::sleep(Duration::from_millis(250));
        }
        self.stopped()
    }
    fn hold(&self, key: u16, seconds: f64) -> Result<()> {
        self.controller.key_down(key)?;
        let deadline = Instant::now() + Duration::from_secs_f64(seconds);
        while Instant::now() < deadline && !self.command_interrupt_requested() {
            thread::sleep(Duration::from_millis(20));
        }
        self.controller.key_up(key)
    }
    fn press(&self, key: u16, seconds: f64) -> Result<()> {
        self.controller.key_down(key)?;
        self.sleep(seconds);
        self.controller.key_up(key)
    }
    fn sleep(&self, seconds: f64) {
        let deadline = Instant::now() + Duration::from_secs_f64(seconds.max(0.0));
        while Instant::now() < deadline && !self.stopped() {
            thread::sleep(Duration::from_millis(50));
        }
    }
    fn sleep_until_command(&self, seconds: f64) -> bool {
        let deadline = Instant::now() + Duration::from_secs_f64(seconds.max(0.0));
        while Instant::now() < deadline && !self.command_interrupt_requested() {
            thread::sleep(Duration::from_millis(50));
        }
        self.command_interrupt_requested()
    }
    fn jitter(&self, seconds: f64) -> f64 {
        random(
            (seconds * (1.0 - self.config.timing_jitter_ratio)).max(0.05),
            (seconds * (1.0 + self.config.timing_jitter_ratio)).max(0.05),
        )
    }
    fn stopped(&self) -> bool {
        self.control.stop.load(Ordering::SeqCst)
    }
    fn command_interrupt_requested(&self) -> bool {
        self.stopped() || self.control.force_consume.load(Ordering::SeqCst)
    }
    fn set_state(&self, state: EngineState, message: &str) {
        let mut s = self.state.lock().unwrap();
        s.state = state;
        s.status = message.into();
        push_log(&mut s.log, message);
        log::info!("{message}");
    }
    fn step(&self, message: &str) {
        let mut s = self.state.lock().unwrap();
        s.state = EngineState::ActiveCycle;
        s.current_step = message.into();
        let status = format!("Активный цикл: {message}");
        s.status = status.clone();
        push_log(&mut s.log, &status);
        log::info!("Активный цикл: {message}");
    }
    fn status(&self, message: &str) {
        let mut s = self.state.lock().unwrap();
        s.status = message.into();
        push_log(&mut s.log, message);
        log::info!("{message}");
    }
}

fn random(min: f64, max: f64) -> f64 {
    if max <= min {
        min
    } else {
        min + fastrand::f64() * (max - min)
    }
}
fn scale(point: [i32; 2], width: i32, height: i32) -> [i32; 2] {
    [
        (point[0] as f64 * width as f64 / 1920.0).round() as i32,
        (point[1] as f64 * height as f64 / 1080.0).round() as i32,
    ]
}
fn format_duration(duration: Duration) -> String {
    let seconds = duration.as_secs();
    if seconds >= 60 {
        format!("{} мин {:02} с", seconds / 60, seconds % 60)
    } else {
        format!("{seconds} с")
    }
}
fn payday_rolled_over(previous: u8, current: u8) -> bool {
    current > previous
}
fn ration_effect_confirmed(before: &PlayerVitals, after: &PlayerVitals) -> bool {
    [(before.food, after.food), (before.water, after.water)]
        .into_iter()
        .any(|(old, new)| matches!((old, new), (Some(old), Some(new)) if new.saturating_sub(old) >= 3))
}
fn format_vital(value: Option<u8>) -> String {
    value.map_or_else(|| "—".into(), |value| value.to_string())
}
fn escape_html(value: &str) -> String {
    value
        .replace('&', "&amp;")
        .replace('<', "&lt;")
        .replace('>', "&gt;")
}
fn push_log(log: &mut VecDeque<String>, message: &str) {
    log.push_back(format!("{}  {}", Local::now().format("%H:%M:%S"), message));
    while log.len() > 500 {
        log.pop_front();
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn durations() {
        assert_eq!(format_duration(Duration::from_secs(125)), "2 мин 05 с");
    }
    #[test]
    fn scaling() {
        assert_eq!(scale([960, 540], 1280, 720), [640, 360]);
    }
    #[test]
    fn detects_payday_rollover() {
        assert!(payday_rolled_over(0, 59));
        assert!(payday_rolled_over(4, 54));
        assert!(!payday_rolled_over(59, 49));
        assert!(!payday_rolled_over(20, 20));
    }
    #[test]
    fn confirms_ration_only_from_observed_effect() {
        let empty = PlayerVitals {
            health: Some(100),
            food: Some(0),
            water: Some(0),
        };
        let replenished = PlayerVitals {
            health: Some(100),
            food: Some(75),
            water: Some(75),
        };

        assert!(ration_effect_confirmed(&empty, &replenished));
        assert!(!ration_effect_confirmed(&empty, &empty));
        assert!(!ration_effect_confirmed(
            &PlayerVitals::default(),
            &replenished
        ));
    }
}
