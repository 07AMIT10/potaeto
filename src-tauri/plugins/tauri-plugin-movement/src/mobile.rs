//! Android bridge: every command is forwarded to the Kotlin `MovementPlugin`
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
    models::{MovementPermissions, MovementState},
    Result,
};

/// Fully qualified package of the Kotlin plugin class.
const PLUGIN_IDENTIFIER: &str = "com.potaeto.movement";
/// Kotlin class instantiated with the host activity.
const PLUGIN_CLASS: &str = "MovementPlugin";

/// Registers the Kotlin plugin with the Tauri runtime.
pub fn init<R: Runtime, C: DeserializeOwned>(
    _app: &AppHandle<R>,
    api: PluginApi<R, C>,
) -> Result<Movement<R>> {
    let handle = api.register_android_plugin(PLUGIN_IDENTIFIER, PLUGIN_CLASS)?;
    Ok(Movement(handle))
}

/// Handle to the native recorder. Cheap to clone; managed as Tauri state.
pub struct Movement<R: Runtime>(PluginHandle<R>);

impl<R: Runtime> Movement<R> {
    fn call<T: DeserializeOwned>(&self, command: &str, payload: impl Serialize) -> Result<T> {
        Ok(self.0.run_mobile_plugin::<T>(command, payload)?)
    }

    /// Hands the core URL and device token to the native side.
    ///
    /// The Kotlin side is a stub in this skeleton: it validates the pair and
    /// keeps nothing. Persistence arrives with the recorder.
    pub fn configure(&self, base_url: String, token: String) -> Result<MovementState> {
        self.call(
            "configure",
            serde_json::json!({ "baseUrl": base_url, "token": token }),
        )
    }

    /// Arms the automatic (step watcher) capture path.
    pub fn arm(&self) -> Result<MovementState> {
        self.call("arm", serde_json::json!({}))
    }

    /// Disarms automatic capture; a running tap session is untouched.
    pub fn disarm(&self) -> Result<MovementState> {
        self.call("disarm", serde_json::json!({}))
    }

    /// Starts a tap session.
    pub fn start(&self) -> Result<MovementState> {
        self.call("start", serde_json::json!({}))
    }

    /// Stops the current session.
    pub fn stop(&self) -> Result<MovementState> {
        self.call("stop", serde_json::json!({}))
    }

    /// Pauses the current session without breaking the raw sample stream.
    pub fn pause(&self) -> Result<MovementState> {
        self.call("pause", serde_json::json!({}))
    }

    /// Resumes a paused session.
    pub fn resume(&self) -> Result<MovementState> {
        self.call("resume", serde_json::json!({}))
    }

    /// Returns the current recorder snapshot.
    pub fn get_state(&self) -> Result<MovementState> {
        self.call("getState", serde_json::json!({}))
    }

    /// Returns the current permission grants; never prompts.
    pub fn request_permissions(&self) -> Result<MovementPermissions> {
        self.call("getPermissionGrants", serde_json::json!({}))
    }

    /// Opens the runtime foreground-permission dialog, then reports grants.
    pub fn request_foreground_permissions(&self) -> Result<MovementPermissions> {
        self.call("requestForegroundPermissions", serde_json::json!({}))
    }

    /// Opens a system settings page (`background_location`, `battery`, `app`).
    pub fn open_system_settings(&self, target: String) -> Result<MovementPermissions> {
        self.call("openSystemSettings", serde_json::json!({ "target": target }))
    }

    /// Registers a JS channel with the Kotlin plugin's listener map.
    ///
    /// Tauri serializes the channel as `__CHANNEL__:<id>`; Kotlin deserializes
    /// that string back into a `Channel` and pushes every state snapshot into
    /// it, which ends up in `Channel::send` on the Rust side and then in the
    /// webview callback.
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
