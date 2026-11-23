//! Tauri commands exposed to the webview as `plugin:movement|*`.
//!
//! The commands are deliberately thin: they forward flat JS arguments to the
//! platform implementation (`mobile` on Android, `desktop` elsewhere) and keep
//! the JS-facing payload shape documented in [`crate::models`].

use tauri::{command, ipc::Channel, AppHandle, Runtime, State};

use crate::{
    models::{MovementPermissions, MovementState},
    Error, Movement, Result,
};

/// Rejects an empty core URL or device token before it reaches the native side.
///
/// The skeleton only validates; `configure` starts persisting the pair in
/// app-private storage when the recorder lands.
fn validate_configure(base_url: &str, token: &str) -> Result<()> {
    if base_url.trim().is_empty() || token.trim().is_empty() {
        return Err(Error::Message(
            "movement: configure requires a non-empty baseUrl and token".to_string(),
        ));
    }
    Ok(())
}

/// `invoke("plugin:movement|configure", { baseUrl, token })`
#[command]
pub async fn configure<R: Runtime>(
    _app: AppHandle<R>,
    movement: State<'_, Movement<R>>,
    base_url: String,
    token: String,
) -> Result<MovementState> {
    validate_configure(&base_url, &token)?;
    movement.configure(base_url, token)
}

#[command]
pub async fn arm<R: Runtime>(
    _app: AppHandle<R>,
    movement: State<'_, Movement<R>>,
) -> Result<MovementState> {
    movement.arm()
}

#[command]
pub async fn disarm<R: Runtime>(
    _app: AppHandle<R>,
    movement: State<'_, Movement<R>>,
) -> Result<MovementState> {
    movement.disarm()
}

#[command]
pub async fn start<R: Runtime>(
    _app: AppHandle<R>,
    movement: State<'_, Movement<R>>,
) -> Result<MovementState> {
    movement.start()
}

#[command]
pub async fn stop<R: Runtime>(
    _app: AppHandle<R>,
    movement: State<'_, Movement<R>>,
) -> Result<MovementState> {
    movement.stop()
}

#[command]
pub async fn pause<R: Runtime>(
    _app: AppHandle<R>,
    movement: State<'_, Movement<R>>,
) -> Result<MovementState> {
    movement.pause()
}

#[command]
pub async fn resume<R: Runtime>(
    _app: AppHandle<R>,
    movement: State<'_, Movement<R>>,
) -> Result<MovementState> {
    movement.resume()
}

#[command]
pub async fn get_state<R: Runtime>(
    _app: AppHandle<R>,
    movement: State<'_, Movement<R>>,
) -> Result<MovementState> {
    movement.get_state()
}

/// Reports the current runtime/background permission grants.
///
/// It never opens a permission dialog: background location needs a separate
/// settings-page grant, and the interactive flow belongs to the setup panel.
#[command]
pub async fn request_permissions<R: Runtime>(
    _app: AppHandle<R>,
    movement: State<'_, Movement<R>>,
) -> Result<MovementPermissions> {
    movement.request_permissions()
}

/// Opens the runtime dialog for activity recognition, notifications, and
/// fine/coarse location, then reports the grants as they stand immediately.
#[command]
pub async fn request_foreground_permissions<R: Runtime>(
    _app: AppHandle<R>,
    movement: State<'_, Movement<R>>,
) -> Result<MovementPermissions> {
    movement.request_foreground_permissions()
}

/// Opens a system settings page the app cannot grant itself.
///
/// `target` is `background_location`, `battery`, or `app`.
#[command]
pub async fn open_system_settings<R: Runtime>(
    _app: AppHandle<R>,
    movement: State<'_, Movement<R>>,
    target: String,
) -> Result<MovementPermissions> {
    movement.open_system_settings(target)
}

/// Used by `addPluginListener('movement', 'state')`.
#[command]
pub async fn register_listener<R: Runtime>(
    _app: AppHandle<R>,
    movement: State<'_, Movement<R>>,
    event: String,
    handler: Channel<serde_json::Value>,
) -> Result<()> {
    movement.register_listener(event, handler)
}

/// Called by `PluginListener.unregister()`.
#[command]
pub async fn remove_listener<R: Runtime>(
    _app: AppHandle<R>,
    movement: State<'_, Movement<R>>,
    event: String,
    channel_id: u32,
) -> Result<()> {
    movement.remove_listener(event, channel_id)
}
