//! Non-Android stub.
//!
//! Capture is implemented on Android only. The stub keeps the crate (and the
//! host `cargo check`) compiling while returning idle snapshots for every
//! command; the JS bridge gates on Android before it is ever loaded.

use std::marker::PhantomData;

use serde::de::DeserializeOwned;
use tauri::{ipc::Channel, plugin::PluginApi, AppHandle, Runtime};

use crate::{
    models::{MovementPermissions, MovementState},
    Result,
};

/// Registers the no-op implementation on desktop platforms.
pub fn init<R: Runtime, C: DeserializeOwned>(
    _app: &AppHandle<R>,
    _api: PluginApi<R, C>,
) -> Result<Movement<R>> {
    Ok(Movement {
        marker: PhantomData,
    })
}

/// Desktop placeholder, managed as Tauri state so command signatures match.
///
/// The marker is `fn() -> R` instead of `R` so the state is `Send + Sync` for
/// every runtime (a plain `PhantomData<R>` would leak `R`'s auto traits and
/// `Manager::manage` requires both).
pub struct Movement<R: Runtime> {
    marker: PhantomData<fn() -> R>,
}

impl<R: Runtime> Movement<R> {
    pub fn configure(&self, _base_url: String, _token: String) -> Result<MovementState> {
        Ok(MovementState::idle())
    }

    pub fn arm(&self) -> Result<MovementState> {
        Ok(MovementState::idle())
    }

    pub fn disarm(&self) -> Result<MovementState> {
        Ok(MovementState::idle())
    }

    pub fn start(&self) -> Result<MovementState> {
        Ok(MovementState::idle())
    }

    pub fn stop(&self) -> Result<MovementState> {
        Ok(MovementState::idle())
    }

    pub fn pause(&self) -> Result<MovementState> {
        Ok(MovementState::idle())
    }

    pub fn resume(&self) -> Result<MovementState> {
        Ok(MovementState::idle())
    }

    pub fn get_state(&self) -> Result<MovementState> {
        Ok(MovementState::idle())
    }

    pub fn request_permissions(&self) -> Result<MovementPermissions> {
        Ok(MovementPermissions::none())
    }

    pub fn request_foreground_permissions(&self) -> Result<MovementPermissions> {
        Ok(MovementPermissions::none())
    }

    pub fn open_system_settings(&self, _target: String) -> Result<MovementPermissions> {
        Ok(MovementPermissions::none())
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
