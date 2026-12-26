//! Tauri commands exposed to the webview as `plugin:journal|*`.
//!
//! The commands are deliberately thin: they forward flat JS arguments to the
//! platform implementation (`mobile` on Android, `desktop` elsewhere) and keep
//! the JS-facing payload shape documented in [`crate::models`]. The vault cap
//! and all durability rules live native-side in Kotlin.

use tauri::{command, ipc::Channel, AppHandle, Runtime, State};

use crate::{
    models::{
        AckResult, ConfigureResult, ExportResult, JournalSessionRecord, RecoverResult,
        SealedSegmentResult, SegmentBytesResult,
    },
    Error, Journal, Result,
};

/// Rejects an empty core URL or device token before it reaches the native side.
fn validate_configure(base_url: &str, token: &str) -> Result<()> {
    if base_url.trim().is_empty() || token.trim().is_empty() {
        return Err(Error::Message(
            "journal: configure requires a non-empty baseUrl and token".to_string(),
        ));
    }
    Ok(())
}

/// `invoke("plugin:journal|configure", { baseUrl, token })`
#[command]
pub async fn configure<R: Runtime>(
    _app: AppHandle<R>,
    journal: State<'_, Journal<R>>,
    base_url: String,
    token: String,
) -> Result<ConfigureResult> {
    validate_configure(&base_url, &token)?;
    journal.configure(base_url, token)
}

/// `invoke("plugin:journal|create_session", { id, deviceId, capturedAt, ... })`
#[command]
pub async fn create_session<R: Runtime>(
    _app: AppHandle<R>,
    journal: State<'_, Journal<R>>,
    id: String,
    device_id: String,
    captured_at: String,
    tz_offset_min: Option<i64>,
    modality: Option<String>,
    prompt_text: Option<String>,
    sync_state: Option<String>,
) -> Result<JournalSessionRecord> {
    journal.create_session(
        id,
        device_id,
        captured_at,
        tz_offset_min,
        modality,
        prompt_text,
        sync_state,
    )
}

/// `invoke("plugin:journal|update_session", { id, ...patch, hasPromptText, ... })`
#[command]
#[allow(clippy::too_many_arguments)]
pub async fn update_session<R: Runtime>(
    _app: AppHandle<R>,
    journal: State<'_, Journal<R>>,
    id: String,
    device_id: Option<String>,
    captured_at: Option<String>,
    tz_offset_min: Option<i64>,
    modality: Option<String>,
    prompt_text: Option<String>,
    has_prompt_text: Option<bool>,
    energy1_to10: Option<i64>,
    has_energy1_to10: Option<bool>,
    mood1_to5: Option<i64>,
    has_mood1_to5: Option<bool>,
    duration_sec: Option<f64>,
    sync_state: Option<String>,
    transcript_status: Option<String>,
    entry_id: Option<String>,
    has_entry_id: Option<bool>,
) -> Result<JournalSessionRecord> {
    journal.update_session(
        id,
        device_id,
        captured_at,
        tz_offset_min,
        modality,
        prompt_text,
        has_prompt_text.unwrap_or(false),
        energy1_to10,
        has_energy1_to10.unwrap_or(false),
        mood1_to5,
        has_mood1_to5.unwrap_or(false),
        duration_sec,
        sync_state,
        transcript_status,
        entry_id,
        has_entry_id.unwrap_or(false),
    )
}

/// `invoke("plugin:journal|seal_segment", { sessionId, seq, segmentId, fileName, mime, startedWallIso, durationSec, bytes })`
#[command]
pub async fn seal_segment<R: Runtime>(
    _app: AppHandle<R>,
    journal: State<'_, Journal<R>>,
    session_id: String,
    seq: u64,
    segment_id: String,
    file_name: String,
    mime: String,
    started_wall_iso: String,
    duration_sec: Option<f64>,
    bytes: Vec<u8>,
) -> Result<SealedSegmentResult> {
    journal.seal_segment(
        session_id,
        seq,
        segment_id,
        file_name,
        mime,
        started_wall_iso,
        duration_sec,
        bytes,
    )
}

/// `invoke("plugin:journal|get_segment", { sessionId, seq })`
#[command]
pub async fn get_segment<R: Runtime>(
    _app: AppHandle<R>,
    journal: State<'_, Journal<R>>,
    session_id: String,
    seq: u64,
) -> Result<SegmentBytesResult> {
    journal.get_segment(session_id, seq)
}

/// `invoke("plugin:journal|list_tombstones")`
#[command]
pub async fn list_tombstones<R: Runtime>(
    _app: AppHandle<R>,
    journal: State<'_, Journal<R>>,
) -> Result<Vec<String>> {
    journal.list_tombstones()
}

/// `invoke("plugin:journal|list_sessions")`
#[command]
pub async fn list_sessions<R: Runtime>(
    _app: AppHandle<R>,
    journal: State<'_, Journal<R>>,
) -> Result<Vec<JournalSessionRecord>> {
    journal.list_sessions()
}

/// `invoke("plugin:journal|get_session", { sessionId })`
#[command]
pub async fn get_session<R: Runtime>(
    _app: AppHandle<R>,
    journal: State<'_, Journal<R>>,
    session_id: String,
) -> Result<JournalSessionRecord> {
    journal.get_session(session_id)
}

/// `invoke("plugin:journal|mark_acked", { sessionId, seqs })`
#[command]
pub async fn mark_acked<R: Runtime>(
    _app: AppHandle<R>,
    journal: State<'_, Journal<R>>,
    session_id: String,
    seqs: Vec<u64>,
) -> Result<AckResult> {
    journal.mark_acked(session_id, seqs)
}

/// `invoke("plugin:journal|clear_backed_up", { sessionId, seqs })`
#[command]
pub async fn clear_backed_up<R: Runtime>(
    _app: AppHandle<R>,
    journal: State<'_, Journal<R>>,
    session_id: String,
    seqs: Vec<u64>,
) -> Result<AckResult> {
    journal.clear_backed_up(session_id, seqs)
}

/// `invoke("plugin:journal|delete_session", { sessionId })`
#[command]
pub async fn delete_session<R: Runtime>(
    _app: AppHandle<R>,
    journal: State<'_, Journal<R>>,
    session_id: String,
) -> Result<AckResult> {
    journal.delete_session(session_id)
}

/// `invoke("plugin:journal|recover")`
#[command]
pub async fn recover<R: Runtime>(
    _app: AppHandle<R>,
    journal: State<'_, Journal<R>>,
) -> Result<RecoverResult> {
    journal.recover()
}

/// `invoke("plugin:journal|export_session", { sessionId })`
#[command]
pub async fn export_session<R: Runtime>(
    _app: AppHandle<R>,
    journal: State<'_, Journal<R>>,
    session_id: String,
) -> Result<ExportResult> {
    journal.export_session(session_id)
}

/// `invoke("plugin:journal|schedule_reminder", { hour, minute, timezone })`
#[command]
pub async fn schedule_reminder<R: Runtime>(
    _app: AppHandle<R>,
    journal: State<'_, Journal<R>>,
    hour: i64,
    minute: i64,
    timezone: String,
) -> Result<AckResult> {
    journal.schedule_reminder(hour, minute, timezone)
}

/// `invoke("plugin:journal|cancel_reminder")`
#[command]
pub async fn cancel_reminder<R: Runtime>(
    _app: AppHandle<R>,
    journal: State<'_, Journal<R>>,
) -> Result<AckResult> {
    journal.cancel_reminder()
}

/// Used by `addPluginListener('journal', 'recover')`.
#[command]
pub async fn register_listener<R: Runtime>(
    _app: AppHandle<R>,
    journal: State<'_, Journal<R>>,
    event: String,
    handler: Channel<serde_json::Value>,
) -> Result<()> {
    journal.register_listener(event, handler)
}

/// Called by `PluginListener.unregister()`.
#[command]
pub async fn remove_listener<R: Runtime>(
    _app: AppHandle<R>,
    journal: State<'_, Journal<R>>,
    event: String,
    channel_id: u32,
) -> Result<()> {
    journal.remove_listener(event, channel_id)
}
