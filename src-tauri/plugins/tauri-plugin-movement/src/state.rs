//! Process-wide armed flag for the movement watcher.
//!
//! The Kotlin side is the source of truth (it survives in
//! `SharedPreferences`), but the Tauri event loop needs a cheap synchronous
//! answer on `RunEvent::ExitRequested`: while the watcher is armed, closing the
//! window must not kill the process that owns the foreground service.
//!
//! The flag is refreshed from every command reply that carries a
//! [`crate::MovementState`], including `get_state` on app launch, so a boot
//! re-arm is picked up as soon as the WebView asks for a snapshot.

use std::sync::atomic::{AtomicBool, Ordering};

static ARMED: AtomicBool = AtomicBool::new(false);

/// Updates the cached flag from a native snapshot.
pub fn set_armed(armed: bool) {
  ARMED.store(armed, Ordering::SeqCst);
}

/// True while automatic capture is armed. False on desktop and before the
/// first snapshot, which is the safe default: the app exits normally.
pub fn is_armed() -> bool {
  ARMED.load(Ordering::SeqCst)
}
