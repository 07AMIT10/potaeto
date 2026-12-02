//! Android bridge: every command is forwarded to the Kotlin `AudiobookPlugin`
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
    models::{AudioState, ConfigureArgs, OpenPlayerState, PlayRequest},
    Result,
};

/// Fully qualified package of the Kotlin plugin class.
const PLUGIN_IDENTIFIER: &str = "com.potaeto.audiobook";
/// Kotlin class instantiated with the host activity.
const PLUGIN_CLASS: &str = "AudiobookPlugin";

/// Registers the Kotlin plugin with the Tauri runtime.
pub fn init<R: Runtime, C: DeserializeOwned>(
    _app: &AppHandle<R>,
    api: PluginApi<R, C>,
) -> Result<Audiobook<R>> {
    let handle = api.register_android_plugin(PLUGIN_IDENTIFIER, PLUGIN_CLASS)?;
    Ok(Audiobook(handle))
}

/// Handle to the native player. Cheap to clone; managed as Tauri state.
pub struct Audiobook<R: Runtime>(PluginHandle<R>);

impl<R: Runtime> Audiobook<R> {
    fn call<T: DeserializeOwned>(&self, command: &str, payload: impl Serialize) -> Result<T> {
        Ok(self.0.run_mobile_plugin::<T>(command, payload)?)
    }

    /// Creates the player (if needed) and returns the current snapshot.
    pub fn initialize(&self) -> Result<AudioState> {
        self.call("initialize", serde_json::json!({}))
    }

    /// Installs (or clears) the background progress writer configuration.
    ///
    /// The arguments are forwarded exactly like `play`'s `PlayRequest`: serde
    /// serializes the struct with `camelCase` keys and the Kotlin side parses
    /// the whole payload into the same-shaped `@InvokeArg` class.
    pub fn configure(&self, args: ConfigureArgs) -> Result<AudioState> {
        self.call("configure", args)
    }

    /// Starts the foreground service, prepares the media item and plays it.
    pub fn play(&self, request: PlayRequest) -> Result<AudioState> {
        self.call("play", request)
    }

    pub fn pause(&self) -> Result<AudioState> {
        self.call("pause", serde_json::json!({}))
    }

    pub fn resume(&self) -> Result<AudioState> {
        self.call("resume", serde_json::json!({}))
    }

    pub fn stop(&self) -> Result<AudioState> {
        self.call("stop", serde_json::json!({}))
    }

    pub fn seek_to(&self, position_ms: u64) -> Result<AudioState> {
        self.call("seekTo", serde_json::json!({ "positionMs": position_ms }))
    }

    pub fn set_rate(&self, rate: f64) -> Result<AudioState> {
        self.call("setRate", serde_json::json!({ "rate": rate }))
    }

    /// `None` cancels a pending sleep timer.
    pub fn set_sleep_timer(&self, duration_ms: Option<u64>) -> Result<()> {
        self.call(
            "setSleepTimer",
            serde_json::json!({ "durationMs": duration_ms }),
        )
    }

    pub fn get_state(&self) -> Result<AudioState> {
        self.call("getState", serde_json::json!({}))
    }

    pub fn dispose(&self) -> Result<()> {
        self.call("dispose", serde_json::json!({}))
    }

    /// Consumes the pending "open the player" request on the Kotlin side.
    pub fn consume_open_player(&self) -> Result<OpenPlayerState> {
        self.call("consumeOpenPlayer", serde_json::json!({}))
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
