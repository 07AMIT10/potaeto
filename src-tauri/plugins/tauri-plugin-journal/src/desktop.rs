//! Non-Android stub.
//!
//! The vault is implemented on Android only. The stub keeps the crate (and the
//! host `cargo check`) compiling; vault commands reject as unavailable instead
//! of pretending to store anything, and the JS bridge gates on Android before
//! it is ever loaded.

use std::marker::PhantomData;

use serde::de::DeserializeOwned;
use tauri::{ipc::Channel, plugin::PluginApi, AppHandle, Runtime};

use crate::{
    models::{
        AckResult, ConfigureResult, ExportResult, JournalSessionRecord, RecoverResult,
        SealedSegmentResult, SegmentBytesResult,
    },
    Error, Result,
};

/// Registers the no-op implementation on desktop platforms.
pub fn init<R: Runtime, C: DeserializeOwned>(
    _app: &AppHandle<R>,
    _api: PluginApi<R, C>,
) -> Result<Journal<R>> {
    Ok(Journal {
        marker: PhantomData,
    })
}

fn unavailable() -> Error {
    Error::Message("journal: unavailable outside Android".to_string())
}

/// Desktop placeholder, managed as Tauri state so command signatures match.
///
/// The marker is `fn() -> R` instead of `R` so the state is `Send + Sync` for
/// every runtime (a plain `PhantomData<R>` would leak `R`'s auto traits and
/// `Manager::manage` requires both).
pub struct Journal<R: Runtime> {
    marker: PhantomData<fn() -> R>,
}

impl<R: Runtime> Journal<R> {
    pub fn configure(&self, _base_url: String, _token: String) -> Result<ConfigureResult> {
        Ok(ConfigureResult { configured: true })
    }

    #[allow(clippy::too_many_arguments)]
    pub fn create_session(
        &self,
        _id: String,
        _device_id: String,
        _captured_at: String,
        _tz_offset_min: Option<i64>,
        _modality: Option<String>,
        _prompt_text: Option<String>,
        _sync_state: Option<String>,
    ) -> Result<JournalSessionRecord> {
        Err(unavailable())
    }

    #[allow(clippy::too_many_arguments)]
    pub fn update_session(
        &self,
        _id: String,
        _device_id: Option<String>,
        _captured_at: Option<String>,
        _tz_offset_min: Option<i64>,
        _modality: Option<String>,
        _prompt_text: Option<String>,
        _has_prompt_text: bool,
        _energy1_to10: Option<i64>,
        _has_energy1_to10: bool,
        _mood1_to5: Option<i64>,
        _has_mood1_to5: bool,
        _duration_sec: Option<f64>,
        _sync_state: Option<String>,
        _transcript_status: Option<String>,
        _entry_id: Option<String>,
        _has_entry_id: bool,
    ) -> Result<JournalSessionRecord> {
        Err(unavailable())
    }

    #[allow(clippy::too_many_arguments)]
    pub fn seal_segment(
        &self,
        _session_id: String,
        _seq: u64,
        _segment_id: String,
        _file_name: String,
        _mime: String,
        _started_wall_iso: String,
        _duration_sec: Option<f64>,
        _bytes: Vec<u8>,
    ) -> Result<SealedSegmentResult> {
        Err(unavailable())
    }

    pub fn get_segment(&self, _session_id: String, _seq: u64) -> Result<SegmentBytesResult> {
        Err(unavailable())
    }

    pub fn list_tombstones(&self) -> Result<Vec<String>> {
        Ok(Vec::new())
    }

    pub fn list_sessions(&self) -> Result<Vec<JournalSessionRecord>> {
        Err(unavailable())
    }

    pub fn get_session(&self, _session_id: String) -> Result<JournalSessionRecord> {
        Err(unavailable())
    }

    pub fn mark_acked(&self, _session_id: String, _seqs: Vec<u64>) -> Result<AckResult> {
        Err(unavailable())
    }

    pub fn clear_backed_up(&self, _session_id: String, _seqs: Vec<u64>) -> Result<AckResult> {
        Err(unavailable())
    }

    pub fn delete_session(&self, _session_id: String) -> Result<AckResult> {
        Err(unavailable())
    }

    pub fn recover(&self) -> Result<RecoverResult> {
        Ok(RecoverResult::default())
    }

    pub fn export_session(&self, _session_id: String) -> Result<ExportResult> {
        Err(unavailable())
    }

    pub fn schedule_reminder(
        &self,
        _hour: i64,
        _minute: i64,
        _timezone: String,
    ) -> Result<AckResult> {
        Err(unavailable())
    }

    pub fn cancel_reminder(&self) -> Result<AckResult> {
        Err(unavailable())
    }

    pub fn register_listener(
        &self,
        _event: String,
        _handler: Channel<serde_json::Value>,
    ) -> Result<()> {
        Ok(())
    }

    pub fn remove_listener(&self, _event: String, _channel_id: u32) -> Result<()> {
        Ok(())
    }
}
