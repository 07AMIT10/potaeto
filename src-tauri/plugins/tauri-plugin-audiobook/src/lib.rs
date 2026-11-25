//! Tauri 2 plugin exposing a native Media3 audiobook player on Android.
//!
//! # Architecture
//!
//! ```text
//! webview  --invoke-->  Rust commands  --JNI-->  Kotlin AudiobookPlugin
//!    ^                                               |
//!    |                                      AudiobookPlayer (process singleton)
//!    |                                               |
//!    +------- Channel "state" <---- trigger <---- AudiobookService (FGS/notification)
//! ```
//!
//! The Rust side is a thin bridge: the actual playback lives in the Kotlin
//! `AudiobookPlayer`, which owns one process-wide `ExoPlayer` + `MediaSession`
//! and is kept alive by `AudiobookService` while audio is playing.
//!
//! On non-Android targets the plugin compiles to an idle stub so desktop builds
//! and `cargo check` work; the frontend uses the HTML `<audio>` engine there.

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
pub use models::{AudioState, Chapter, ConfigureArgs, OpenPlayerState, PlayRequest};

#[cfg(not(target_os = "android"))]
pub use desktop::Audiobook;
#[cfg(target_os = "android")]
pub use mobile::Audiobook;

/// Initializes the plugin. Register it with `Builder::plugin`.
pub fn init<R: Runtime>() -> TauriPlugin<R> {
    Builder::<R>::new("audiobook")
        .invoke_handler(tauri::generate_handler![
            commands::initialize,
            commands::configure,
            commands::play,
            commands::pause,
            commands::resume,
            commands::stop,
            commands::seek_to,
            commands::set_rate,
            commands::set_sleep_timer,
            commands::get_state,
            commands::dispose,
            commands::consume_open_player,
            commands::register_listener,
            commands::remove_listener,
        ])
        .setup(|app, api| {
            #[cfg(target_os = "android")]
            let audiobook = mobile::init(app, api)?;
            #[cfg(not(target_os = "android"))]
            let audiobook = desktop::init(app, api)?;

            app.manage(audiobook);
            Ok(())
        })
        .build()
}
