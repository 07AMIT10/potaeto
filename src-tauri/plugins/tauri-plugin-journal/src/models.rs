//! Data shared between the Rust bridge and the Kotlin/JS sides.
//!
//! Every struct is serialized with `camelCase` field names because that is the
//! wire format used by the JavaScript client and by the Kotlin classes
//! (Jackson is configured to bind fields by name). `JournalSessionRecord` /
//! `JournalSegmentRecord` mirror the merged Task 5 vault types field-for-field.

use serde::{Deserialize, Serialize};

/// Reply of `configure`. The token is never echoed back.
#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ConfigureResult {
    pub configured: bool,
}

impl Default for ConfigureResult {
    fn default() -> Self {
        Self { configured: false }
    }
}

/// Reply of `seal_segment`.
#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct SealedSegmentResult {
    pub sha256: String,
    pub bytes: u64,
    /// Vault-relative segment file name (`seg-NNN.seg`).
    pub path: String,
}

impl Default for SealedSegmentResult {
    fn default() -> Self {
        Self {
            sha256: String::new(),
            bytes: 0,
            path: String::new(),
        }
    }
}

/// One segment row; merged `JournalSegmentMeta` plus native store extras the
/// bridge normalizer reads (sha/path/state/watermarks).
#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct JournalSegmentRecord {
    pub seq: u64,
    #[serde(default)]
    pub segment_id: String,
    #[serde(default)]
    pub started_wall_iso: String,
    #[serde(default)]
    pub mime: String,
    #[serde(default)]
    pub bytes: u64,
    #[serde(default)]
    pub duration_sec: Option<f64>,
    #[serde(default)]
    pub sha256: String,
    #[serde(default)]
    pub path: String,
    #[serde(default)]
    pub state: String,
    #[serde(default)]
    pub acked: bool,
    #[serde(default)]
    pub backup_cleared: bool,
}

/// One session; field-for-field with merged Task 5 `JournalSessionRecord`.
#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct JournalSessionRecord {
    pub id: String,
    #[serde(default)]
    pub device_id: String,
    #[serde(default)]
    pub captured_at: String,
    #[serde(default)]
    pub tz_offset_min: i64,
    #[serde(default)]
    pub modality: String,
    #[serde(default)]
    pub prompt_text: Option<String>,
    #[serde(default)]
    pub energy1_to10: Option<i64>,
    #[serde(default)]
    pub mood1_to5: Option<i64>,
    #[serde(default)]
    pub duration_sec: f64,
    #[serde(default)]
    pub segments: Vec<JournalSegmentRecord>,
    #[serde(default)]
    pub synced_seqs: Vec<u64>,
    #[serde(default)]
    pub cleared_seqs: Vec<u64>,
    #[serde(default)]
    pub sync_state: String,
    #[serde(default)]
    pub transcript_status: String,
    #[serde(default)]
    pub entry_id: Option<String>,
    #[serde(default)]
    pub backup_verified_at: Option<String>,
    #[serde(default)]
    pub offloaded_at: Option<String>,
}

impl JournalSessionRecord {
    /// Empty record, used on desktop stubs.
    pub fn empty() -> Self {
        Self {
            id: String::new(),
            device_id: String::new(),
            captured_at: String::new(),
            tz_offset_min: 0,
            modality: "video".to_string(),
            prompt_text: None,
            energy1_to10: None,
            mood1_to5: None,
            duration_sec: 0.0,
            segments: Vec::new(),
            synced_seqs: Vec::new(),
            cleared_seqs: Vec::new(),
            sync_state: "on_device".to_string(),
            transcript_status: "pending".to_string(),
            entry_id: None,
            backup_verified_at: None,
            offloaded_at: None,
        }
    }
}

impl Default for JournalSessionRecord {
    fn default() -> Self {
        Self::empty()
    }
}

/// Reply of `recover`; counts the UI surfaces verbatim (spec §6.1).
#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct RecoverResult {
    pub adopted: u64,
    pub dropped: u64,
    pub partial: u64,
}

impl Default for RecoverResult {
    fn default() -> Self {
        Self {
            adopted: 0,
            dropped: 0,
            partial: 0,
        }
    }
}

/// Reply of `export_session`.
#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ExportResult {
    pub path: String,
}

impl Default for ExportResult {
    fn default() -> Self {
        Self {
            path: String::new(),
        }
    }
}

/// Reply of `get_segment`: raw segment bytes (0..255 values) + container mime.
#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct SegmentBytesResult {
    #[serde(default)]
    pub bytes: Vec<u8>,
    #[serde(default)]
    pub mime: String,
}

impl Default for SegmentBytesResult {
    fn default() -> Self {
        Self {
            bytes: Vec::new(),
            mime: String::new(),
        }
    }
}

/// Reply of the ack/clear/delete/reminder mutators.
#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct AckResult {
    #[serde(default)]
    pub session_id: String,
    #[serde(default)]
    pub updated: u64,
}

impl Default for AckResult {
    fn default() -> Self {
        Self {
            session_id: String::new(),
            updated: 0,
        }
    }
}
