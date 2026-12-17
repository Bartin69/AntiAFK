//! Compile-time application identity.

pub const NAME: &str = "AntiAFK";
pub const PRODUCT_NAME: &str = "AntiAFK · Majestic Control";
pub const VERSION: &str = env!("CARGO_PKG_VERSION");
pub const REPOSITORY: &str = env!("CARGO_PKG_REPOSITORY");

pub fn user_agent() -> String {
    format!("{NAME}/{VERSION} ({REPOSITORY})")
}
