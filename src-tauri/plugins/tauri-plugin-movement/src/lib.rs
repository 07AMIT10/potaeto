//! Tauri 2 plugin exposing native Android movement capture (GNSS + steps).
//!
//! # Architecture
//!
//! ```text
//! webview  --invoke-->  Rust commands  --JNI-->  Kotlin MovementPlugin
//!    ^                                               |
//!    |                                      foreground service + SQLite
//!    |                                               |
//!    +------- Channel "state" <---- trigger <--------+
//! ```
//!
//! The Rust side is a thin bridge; capture itself belongs to the Kotlin
//! `MovementPlugin`, the `WalkRecorderService` it starts, and the local
//! `MovementStore`/`Uploader` pair. Tap-to-start recording and the background
//! upload path are implemented here; the automatic step watcher is a later
//! phase.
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
pub mod state;

#[cfg(not(target_os = "android"))]
mod desktop;
#[cfg(target_os = "android")]
mod mobile;

pub use error::{Error, Result};
pub use models::{MovementPermissions, MovementState};
pub use state::{is_armed, set_armed};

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
            commands::sync_armed,
            commands::start,
            commands::stop,
            commands::pause,
            commands::resume,
            commands::get_state,
            commands::request_permissions,
            commands::request_foreground_permissions,
            commands::open_system_settings,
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
