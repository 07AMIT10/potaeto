//! Tauri 2 plugin exposing the native Android journal segment vault.
//!
//! # Architecture
//!
//! ```text
//! webview  --invoke-->  Rust commands  --JNI-->  Kotlin JournalPlugin
//!    ^                                                  |
//!    |                                          JournalStore (WAL SQLite
//!    +------- Channel "recover" <-----------+  + segment files, app-private)
//! ```
//!
//! The Rust side is a thin bridge; durability (`.part` write, fsync, streaming
//! SHA-256, atomic rename, manifest rows, the 1 GiB cap, recovery) belongs to
//! the Kotlin `JournalStore`. On non-Android targets the plugin compiles to a
//! stub whose vault commands reject as unavailable, so desktop builds and
//! `cargo check` work; the frontend gates its bridge on Android.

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
pub use models::{
    AckResult, ConfigureResult, ExportResult, JournalSegmentRecord, JournalSessionRecord,
    RecoverResult, SealedSegmentResult, SegmentBytesResult,
};

#[cfg(not(target_os = "android"))]
pub use desktop::Journal;
#[cfg(target_os = "android")]
pub use mobile::Journal;

/// Initializes the plugin. Register it with `Builder::plugin`.
pub fn init<R: Runtime>() -> TauriPlugin<R> {
    Builder::<R>::new("journal")
        .invoke_handler(tauri::generate_handler![
            commands::configure,
            commands::create_session,
            commands::update_session,
            commands::seal_segment,
            commands::list_sessions,
            commands::get_session,
            commands::get_segment,
            commands::list_tombstones,
            commands::mark_acked,
            commands::clear_backed_up,
            commands::delete_session,
            commands::recover,
            commands::export_session,
            commands::schedule_reminder,
            commands::cancel_reminder,
            commands::register_listener,
            commands::remove_listener,
        ])
        .setup(|app, api| {
            #[cfg(target_os = "android")]
            let journal = mobile::init(app, api)?;
            #[cfg(not(target_os = "android"))]
            let journal = desktop::init(app, api)?;

            app.manage(journal);
            Ok(())
        })
        .build()
}
