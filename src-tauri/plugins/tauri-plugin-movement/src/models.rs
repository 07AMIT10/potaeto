//! Data shared between the Rust bridge and the Kotlin/JS sides.
//!
//! Every struct is serialized with `camelCase` field names because that is the
//! wire format used by the JavaScript client and by the Kotlin `@InvokeArg`
//! classes (Jackson is configured to bind fields by name).

use serde::{Deserialize, Serialize};

/// Snapshot of the native recorder, returned by every mutating command and
/// pushed on the `state` event (`addPluginListener('movement', 'state')`).
///
/// The values are read back from the Kotlin local SQLite store, so they survive
/// a WebView recreation while the service keeps recording.
#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct MovementState {
    /// Automatic capture is armed (the step watcher is listening).
    pub armed: bool,
    /// A session is currently recording.
    pub recording: bool,
    /// Server-side activity id (`act_...`) once a session exists.
    #[serde(default)]
    pub session_id: Option<String>,
    /// Recording start, UTC epoch milliseconds.
    #[serde(default)]
    pub started_at: Option<i64>,
    /// Number of samples persisted locally for the open session.
    #[serde(default)]
    pub points: u64,
    /// Last error surfaced by the recorder, if any.
    #[serde(default)]
    pub error: Option<String>,
}

impl MovementState {
    /// Idle snapshot, used on desktop and before the first native event.
    pub fn idle() -> Self {
        Self {
            armed: false,
            recording: false,
            session_id: None,
            started_at: None,
            points: 0,
            error: None,
        }
    }
}

impl Default for MovementState {
    fn default() -> Self {
        Self::idle()
    }
}

/// Runtime permission snapshot. `request_permissions` reports what the OS
/// currently grants; the interactive grant flow lands with the recorder.
#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct MovementPermissions {
    /// `ACTIVITY_RECOGNITION` — prerequisite for the health foreground service.
    pub activity_recognition: bool,
    /// `POST_NOTIFICATIONS` and the user-level notification toggle.
    pub notifications: bool,
    /// `ACCESS_FINE_LOCATION`.
    pub fine_location: bool,
    /// `ACCESS_COARSE_LOCATION`.
    pub coarse_location: bool,
    /// `ACCESS_BACKGROUND_LOCATION` — a separate settings-page grant.
    pub background_location: bool,
    /// OEM battery optimisation is disabled for the app.
    pub battery_optimizations_ignored: bool,
}

impl MovementPermissions {
    /// Nothing granted yet, used on desktop and before the first native call.
    pub fn none() -> Self {
        Self {
            activity_recognition: false,
            notifications: false,
            fine_location: false,
            coarse_location: false,
            background_location: false,
            battery_optimizations_ignored: false,
        }
    }
}

impl Default for MovementPermissions {
    fn default() -> Self {
        Self::none()
    }
}
