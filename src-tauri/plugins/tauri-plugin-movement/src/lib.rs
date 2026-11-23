//! Tauri 2 plugin exposing native Android movement capture (GNSS + steps).
//!
//! # Architecture
//!
//! ```text
//! webview  --invoke-->  Rust commands  --JNI-->  Kotlin MovementPlugin
//!    ^                                               |
//!    |                                      foreground service (later phase)
//!    |                                               |
//!    +------- Channel "state" <---- trigger <--------+
//! ```
//!
//! The Rust side is a thin bridge; capture itself belongs to the Kotlin
//! `MovementPlugin` and the recorder service it will own. This crate is the
//! skeleton: commands are wired end to end, while the Kotlin side keeps an
//! in-memory stub state and no service, GNSS, database, or uploader runs yet.
//!
//! On non-Android targets the plugin compiles to an idle stub so desktop builds
//! and `cargo check` work; the frontend gates its bridge on Android.

use tauri::{
    plugin::{Builder, TauriPlugin},
    Manager, Runtime,
};

mod commands;
mod error;
mod models;

#[cfg(not(target_os = "android"))]
mod desktop;
#[cfg(target_os = "android")]
mod mobile;

pub use error::{Error, Result};
pub use models::{MovementPermissions, MovementState};

#[cfg(not(target_os = "android"))]
pub use desktop::Movement;
#[cfg(target_os = "android")]
pub use mobile::Movement;

/// Initializes the plugin. Register it with `Builder::plugin`.
pub fn init<R: Runtime>() -> TauriPlugin<R> {
    Builder::<R>::new("movement")
        .invoke_handler(tauri::generate_handler![
            commands::configure,
            commands::arm,
            commands::disarm,
            commands::start,
            commands::stop,
            commands::pause,
            commands::resume,
            commands::get_state,
            commands::request_permissions,
            commands::register_listener,
            commands::remove_listener,
        ])
        .setup(|app, api| {
            #[cfg(target_os = "android")]
            let movement = mobile::init(app, api)?;
            #[cfg(not(target_os = "android"))]
            let movement = desktop::init(app, api)?;

            app.manage(movement);
            Ok(())
        })
        .build()
}
