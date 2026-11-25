//! Non-Android stub.
//!
//! The native player is implemented on Android only; the frontend selects the
//! `<audio>` engine everywhere else. The stub keeps the crate (and the host
//! `cargo check`) compiling while returning idle snapshots for every command.

use std::marker::PhantomData;

use serde::de::DeserializeOwned;
use tauri::{ipc::Channel, plugin::PluginApi, AppHandle, Runtime};

use crate::{
    models::{AudioState, ConfigureArgs, OpenPlayerState, PlayRequest},
    Result,
};

/// Registers the no-op implementation on desktop platforms.
pub fn init<R: Runtime, C: DeserializeOwned>(
    _app: &AppHandle<R>,
    _api: PluginApi<R, C>,
) -> Result<Audiobook<R>> {
    Ok(Audiobook {
        marker: PhantomData,
    })
}

/// Desktop placeholder, managed as Tauri state so command signatures match.
///
/// The marker is `fn() -> R` instead of `R` so the state is `Send + Sync` for
/// every runtime (a plain `PhantomData<R>` would leak `R`'s auto traits and
/// `Manager::manage` requires both).
pub struct Audiobook<R: Runtime> {
    marker: PhantomData<fn() -> R>,
}

impl<R: Runtime> Audiobook<R> {
    pub fn initialize(&self) -> Result<AudioState> {
        Ok(AudioState::idle())
    }

    pub fn configure(&self, _args: ConfigureArgs) -> Result<AudioState> {
        Ok(AudioState::idle())
    }

    pub fn play(&self, _request: PlayRequest) -> Result<AudioState> {
        Ok(AudioState::idle())
    }

    pub fn pause(&self) -> Result<AudioState> {
        Ok(AudioState::idle())
    }

    pub fn resume(&self) -> Result<AudioState> {
        Ok(AudioState::idle())
    }

    pub fn stop(&self) -> Result<AudioState> {
        Ok(AudioState::idle())
    }

    pub fn seek_to(&self, _position_ms: u64) -> Result<AudioState> {
        Ok(AudioState::idle())
    }

    pub fn set_rate(&self, _rate: f64) -> Result<AudioState> {
        Ok(AudioState::idle())
    }

    pub fn set_sleep_timer(&self, _duration_ms: Option<u64>) -> Result<()> {
        Ok(())
    }

    pub fn get_state(&self) -> Result<AudioState> {
        Ok(AudioState::idle())
    }

    pub fn dispose(&self) -> Result<()> {
        Ok(())
    }

    /// No native notification exists on desktop, so nothing is ever pending.
    pub fn consume_open_player(&self) -> Result<OpenPlayerState> {
        Ok(OpenPlayerState {
            open: false,
            media_id: None,
        })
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
