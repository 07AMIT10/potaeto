//! Android bridge: every command is forwarded to the Kotlin `JournalPlugin`
//! through Tauri's JNI plugin handle.
//!
//! This module is only compiled for `target_os = "android"`; other platforms use
//! [`crate::desktop`] so the host build stays compile-safe.

use serde::{de::DeserializeOwned, Serialize};
use tauri::{
    ipc::Channel,
    plugin::{PluginApi, PluginHandle},
    AppHandle, Runtime,
};

use crate::{
    models::{
        AckResult, ConfigureResult, ExportResult, JournalSessionRecord, RecoverResult,
        SealedSegmentResult, SegmentBytesResult,
    },
    Result,
};

/// Fully qualified package of the Kotlin plugin class.
const PLUGIN_IDENTIFIER: &str = "com.potaeto.journal";
/// Kotlin class instantiated with the host activity.
const PLUGIN_CLASS: &str = "JournalPlugin";

/// Registers the Kotlin plugin with the Tauri runtime.
pub fn init<R: Runtime, C: DeserializeOwned>(
    _app: &AppHandle<R>,
    api: PluginApi<R, C>,
) -> Result<Journal<R>> {
    let handle = api.register_android_plugin(PLUGIN_IDENTIFIER, PLUGIN_CLASS)?;
    Ok(Journal(handle))
}

/// Handle to the native vault. Cheap to clone; managed as Tauri state.
pub struct Journal<R: Runtime>(PluginHandle<R>);

impl<R: Runtime> Journal<R> {
    fn call<T: DeserializeOwned>(&self, command: &str, payload: impl Serialize) -> Result<T> {
        Ok(self.0.run_mobile_plugin::<T>(command, payload)?)
    }

    /// Hands the core URL and device token to the native side.
    pub fn configure(&self, base_url: String, token: String) -> Result<ConfigureResult> {
        self.call(
            "configure",
            serde_json::json!({ "baseUrl": base_url, "token": token }),
        )
    }

    /// Seeds a session manifest (idempotent; refuses tombstoned ids).
    #[allow(clippy::too_many_arguments)]
    pub fn create_session(
        &self,
        id: String,
        device_id: String,
        captured_at: String,
        tz_offset_min: Option<i64>,
        modality: Option<String>,
        prompt_text: Option<String>,
        sync_state: Option<String>,
    ) -> Result<JournalSessionRecord> {
        self.call(
            "createSession",
            serde_json::json!({
                "id": id,
                "deviceId": device_id,
                "capturedAt": captured_at,
                "tzOffsetMin": tz_offset_min,
                "modality": modality,
                "promptText": prompt_text,
                "syncState": sync_state,
            }),
        )
    }

    /// Patches display metadata on an existing session.
    #[allow(clippy::too_many_arguments)]
    pub fn update_session(
        &self,
        id: String,
        device_id: Option<String>,
        captured_at: Option<String>,
        tz_offset_min: Option<i64>,
        modality: Option<String>,
        prompt_text: Option<String>,
        has_prompt_text: bool,
        energy1_to10: Option<i64>,
        has_energy1_to10: bool,
        mood1_to5: Option<i64>,
        has_mood1_to5: bool,
        duration_sec: Option<f64>,
        sync_state: Option<String>,
        transcript_status: Option<String>,
        entry_id: Option<String>,
        has_entry_id: bool,
    ) -> Result<JournalSessionRecord> {
        self.call(
            "updateSession",
            serde_json::json!({
                "id": id,
                "deviceId": device_id,
                "capturedAt": captured_at,
                "tzOffsetMin": tz_offset_min,
                "modality": modality,
                "promptText": prompt_text,
                "hasPromptText": has_prompt_text,
                "energy1To10": energy1_to10,
                "hasEnergy1To10": has_energy1_to10,
                "mood1To5": mood1_to5,
                "hasMood1To5": has_mood1_to5,
                "durationSec": duration_sec,
                "syncState": sync_state,
                "transcriptStatus": transcript_status,
                "entryId": entry_id,
                "hasEntryId": has_entry_id,
            }),
        )
    }

    /// Seals one segment blob into the native vault.
    #[allow(clippy::too_many_arguments)]
    pub fn seal_segment(
        &self,
        session_id: String,
        seq: u64,
        segment_id: String,
        file_name: String,
        mime: String,
        started_wall_iso: String,
        duration_sec: Option<f64>,
        bytes: Vec<u8>,
    ) -> Result<SealedSegmentResult> {
        self.call(
            "sealSegment",
            serde_json::json!({
                "sessionId": session_id,
                "seq": seq,
                "segmentId": segment_id,
                "fileName": file_name,
                "mime": mime,
                "startedWallIso": started_wall_iso,
                "durationSec": duration_sec,
                "bytes": bytes,
            }),
        )
    }

    pub fn get_segment(&self, session_id: String, seq: u64) -> Result<SegmentBytesResult> {
        self.call(
            "getSegment",
            serde_json::json!({ "sessionId": session_id, "seq": seq }),
        )
    }

    pub fn list_tombstones(&self) -> Result<Vec<String>> {
        self.call("listTombstones", serde_json::json!({}))
    }

    pub fn list_sessions(&self) -> Result<Vec<JournalSessionRecord>> {
        self.call("listSessions", serde_json::json!({}))
    }

    pub fn get_session(&self, session_id: String) -> Result<JournalSessionRecord> {
        self.call("getSession", serde_json::json!({ "sessionId": session_id }))
    }

    pub fn mark_acked(&self, session_id: String, seqs: Vec<u64>) -> Result<AckResult> {
        self.call(
            "markAcked",
            serde_json::json!({ "sessionId": session_id, "seqs": seqs }),
        )
    }

    pub fn clear_backed_up(&self, session_id: String, seqs: Vec<u64>) -> Result<AckResult> {
        self.call(
            "clearBackedUp",
            serde_json::json!({ "sessionId": session_id, "seqs": seqs }),
        )
    }

    pub fn delete_session(&self, session_id: String) -> Result<AckResult> {
        self.call(
            "deleteSession",
            serde_json::json!({ "sessionId": session_id }),
        )
    }

    pub fn recover(&self) -> Result<RecoverResult> {
        self.call("recover", serde_json::json!({}))
    }

    pub fn export_session(&self, session_id: String) -> Result<ExportResult> {
        self.call(
            "exportSession",
            serde_json::json!({ "sessionId": session_id }),
        )
    }

    pub fn schedule_reminder(
        &self,
        hour: i64,
        minute: i64,
        timezone: String,
    ) -> Result<AckResult> {
        self.call(
            "scheduleReminder",
            serde_json::json!({ "hour": hour, "minute": minute, "timezone": timezone }),
        )
    }

    pub fn cancel_reminder(&self) -> Result<AckResult> {
        self.call("cancelReminder", serde_json::json!({}))
    }

    /// Registers a JS channel with the Kotlin plugin's listener map.
    pub fn register_listener(
        &self,
        event: String,
        handler: Channel<serde_json::Value>,
    ) -> Result<()> {
        self.call(
            "registerListener",
            serde_json::json!({ "event": event, "handler": handler }),
        )
    }

    /// Removes a previously registered channel by its numeric JS id.
    pub fn remove_listener(&self, event: String, channel_id: u32) -> Result<()> {
        self.call(
            "removeListener",
            serde_json::json!({ "event": event, "channelId": channel_id }),
        )
    }
}
