//! Data shared between the Rust bridge and the Kotlin/JS sides.
//!
//! Every struct is serialized with `camelCase` field names because that is the
//! wire format used by the JavaScript client and by the Kotlin `@InvokeArg`
//! classes (Jackson is configured to bind fields by name).

use serde::{Deserialize, Serialize};

fn default_rate() -> f64 {
    1.0
}

/// One chapter marker inside a recording. Times are milliseconds from the start
/// of the recording (not from the start of a file).
#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct Chapter {
    /// Human readable chapter name.
    pub title: String,
    /// Offset of the chapter relative to the start of the recording.
    pub start_ms: i64,
}

/// Request sent by the webview when it wants to play an audiobook.
///
/// The URL already carries the ticket the frontend obtained, so the native
/// player must never append or rewrite query parameters.
#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct PlayRequest {
    /// Media URL (path-ticket HLS playlist or ticketed M4B).
    pub url: String,
    /// Stable identifier of the library asset, echoed back in [`AudioState`].
    pub media_id: String,
    pub title: String,
    pub artist: String,
    /// Optional remote cover art. The notification loads it asynchronously.
    #[serde(default)]
    pub artwork_url: Option<String>,
    /// Duration declared by the backend; used until ExoPlayer reports its own.
    #[serde(default)]
    pub duration_ms: i64,
    /// Resume offset applied when playback is prepared.
    #[serde(default)]
    pub start_position_ms: i64,
    /// Initial playback speed, clamped to `0.5..=3.0` by the native player.
    #[serde(default = "default_rate")]
    pub rate: f64,
    /// `true` selects the HLS media source and `application/x-mpegURL`.
    #[serde(default)]
    pub is_hls: bool,
    /// Chapter markers, forwarded to the media item extras for lock-screen UIs.
    #[serde(default)]
    pub chapters: Vec<Chapter>,
}

impl Default for PlayRequest {
    fn default() -> Self {
        Self {
            url: String::new(),
            media_id: String::new(),
            title: String::new(),
            artist: String::new(),
            artwork_url: None,
            duration_ms: 0,
            start_position_ms: 0,
            rate: 1.0,
            is_hls: false,
            chapters: Vec::new(),
        }
    }
}

/// Snapshot of the native player.
///
/// The field names match `AudiobookNativeState`/`PlayerState` in the frontend
/// so the JS engine can consume the payload without remapping.
#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct AudioState {
    /// One of `idle`, `loading`, `buffering`, `playing`, `paused`, `ended`, `error`.
    pub status: String,
    pub is_playing: bool,
    pub buffering: bool,
    pub position_ms: i64,
    pub duration_ms: i64,
    pub buffered_ms: i64,
    pub rate: f64,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub media_id: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub error: Option<String>,
    /// Wall-clock deadline of the sleep timer, if one is armed.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub sleep_timer_end_ms: Option<i64>,
}

impl AudioState {
    /// Idle snapshot, used on desktop and before the first native event.
    pub fn idle() -> Self {
        Self {
            status: "idle".to_string(),
            is_playing: false,
            buffering: false,
            position_ms: 0,
            duration_ms: 0,
            buffered_ms: 0,
            rate: 1.0,
            media_id: None,
            error: None,
            sleep_timer_end_ms: None,
        }
    }
}

impl Default for AudioState {
    fn default() -> Self {
        Self::idle()
    }
}
