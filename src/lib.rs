//! AntiAFK application library.
//!
//! The implementation is grouped by responsibility. Compatibility re-exports
//! keep the public module paths stable for the desktop binary and integrations.

pub mod app;
pub mod automation;
pub mod infrastructure;
pub mod presentation;
pub mod vision;

pub use app::{config, paths};
pub use automation::{engine, inventory, spawn};
pub use infrastructure::{telegram, windows as platform};
pub use presentation::ui;
pub use vision::{detection, ocr, profile};
