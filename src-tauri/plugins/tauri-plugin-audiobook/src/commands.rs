//! Tauri commands exposed to the webview as `plugin:audiobook|*`.
//!
//! The commands are deliberately thin: they forward flat JS arguments to the
//! platform implementation (`mobile` on Android, `desktop` elsewhere) and keep
//! the JS-facing payload shape documented in [`crate::models`].

use tauri::{command, ipc::Channel, AppHandle, Runtime, State};

use crate::{
    models::{AudioState, ConfigureArgs, OpenPlayerState, PlayRequest},
    Audiobook, Result,
};

#[command]
pub async fn initialize<R: Runtime>(
    _app: AppHandle<R>,
    audiobook: State<'_, Audiobook<R>>,
) -> Result<AudioState> {
    audiobook.initialize()
}

/// `invoke("plugin:audiobook|configure", { coreBaseUrl, authToken })`
///
/// Hands the native side the core API base URL and the current auth token so
/// the background service can report listening progress while the webview is
/// frozen. Both fields are optional; `null` (or an absent key) disables
/// native progress reporting.
#[command]
pub async fn configure<R: Runtime>(
    _app: AppHandle<R>,
    audiobook: State<'_, Audiobook<R>>,
    core_base_url: Option<String>,
    auth_token: Option<String>,
) -> Result<AudioState> {
    audiobook.configure(ConfigureArgs {
        core_base_url,
        auth_token,
    })
}

/// `invoke("plugin:audiobook|play", { request: { ... } })`
#[command]
pub async fn play<R: Runtime>(
    _app: AppHandle<R>,
    audiobook: State<'_, Audiobook<R>>,
    request: PlayRequest,
) -> Result<AudioState> {
    audiobook.play(request)
}

#[command]
pub async fn pause<R: Runtime>(
    _app: AppHandle<R>,
    audiobook: State<'_, Audiobook<R>>,
) -> Result<AudioState> {
    audiobook.pause()
}

#[command]
pub async fn resume<R: Runtime>(
    _app: AppHandle<R>,
    audiobook: State<'_, Audiobook<R>>,
) -> Result<AudioState> {
    audiobook.resume()
}

#[command]
pub async fn stop<R: Runtime>(
    _app: AppHandle<R>,
    audiobook: State<'_, Audiobook<R>>,
) -> Result<AudioState> {
    audiobook.stop()
}

/// `invoke("plugin:audiobook|seek_to", { positionMs })`
#[command]
pub async fn seek_to<R: Runtime>(
    _app: AppHandle<R>,
    audiobook: State<'_, Audiobook<R>>,
    position_ms: u64,
) -> Result<AudioState> {
    audiobook.seek_to(position_ms)
}

/// `invoke("plugin:audiobook|set_rate", { rate })`
#[command]
pub async fn set_rate<R: Runtime>(
    _app: AppHandle<R>,
    audiobook: State<'_, Audiobook<R>>,
    rate: f64,
) -> Result<AudioState> {
    audiobook.set_rate(rate)
}

/// `invoke("plugin:audiobook|set_sleep_timer", { durationMs })`
///
/// `null` cancels the timer.
#[command]
pub async fn set_sleep_timer<R: Runtime>(
    _app: AppHandle<R>,
    audiobook: State<'_, Audiobook<R>>,
    duration_ms: Option<u64>,
) -> Result<()> {
    audiobook.set_sleep_timer(duration_ms)
}

#[command]
pub async fn get_state<R: Runtime>(
    _app: AppHandle<R>,
    audiobook: State<'_, Audiobook<R>>,
) -> Result<AudioState> {
    audiobook.get_state()
}

#[command]
pub async fn dispose<R: Runtime>(
    _app: AppHandle<R>,
    audiobook: State<'_, Audiobook<R>>,
) -> Result<()> {
    audiobook.dispose()
}

/// `invoke("plugin:audiobook|consume_open_player")`
///
/// Consumes the pending "open the player" request that the media notification
/// (or a cold start from it) armed. The webview calls this once after attach;
/// the same state is also pushed proactively on the `open_player` event.
#[command]
pub async fn consume_open_player<R: Runtime>(
    _app: AppHandle<R>,
    audiobook: State<'_, Audiobook<R>>,
) -> Result<OpenPlayerState> {
    audiobook.consume_open_player()
}

/// Used by `addPluginListener('audiobook', 'state')`.
#[command]
pub async fn register_listener<R: Runtime>(
    _app: AppHandle<R>,
    audiobook: State<'_, Audiobook<R>>,
    event: String,
    handler: Channel<serde_json::Value>,
) -> Result<()> {
    audiobook.register_listener(event, handler)
}

/// Called by `PluginListener.unregister()`.
#[command]
pub async fn remove_listener<R: Runtime>(
    _app: AppHandle<R>,
    audiobook: State<'_, Audiobook<R>>,
    event: String,
    channel_id: u32,
) -> Result<()> {
    audiobook.remove_listener(event, channel_id)
}
