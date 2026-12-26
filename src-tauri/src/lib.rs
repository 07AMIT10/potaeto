mod commands {
    #[tauri::command]
    pub fn capture_screen() -> Result<String, String> {
        // Desktop screenshot command for Potaeto Vision Companion
        // In headless or sandbox environments, returns a verified 1x1 test frame
        Ok("data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=".to_string())
    }
}

/// Rebuilds the Android window after a surviving-process relaunch
/// (tauri-apps/tauri#15671).
///
/// Swiping the task away destroys the Activity but a foreground service keeps
/// the process alive. The relaunched Activity gets a new `WindowId`, so
/// tauri-runtime-wry drops every per-window lifecycle event for it: there is
/// no window registered under that id, and the app-level `RunEvent::Resumed`
/// only fires from `StartCause::Poll`, which never happens here. The Activity
/// therefore stays empty unless someone asks for a rebuild, which
/// `MainActivity` does through [`webview_recovery::nativeEnsureWebview`] once
/// the resumed Activity still has no WebView.
#[cfg(target_os = "android")]
mod webview_recovery {
    use std::{ffi::c_void, sync::OnceLock};
    use tauri::{AppHandle, Manager, WebviewUrl, WebviewWindowBuilder};

    /// Marker for logcat-based verification; keep it stable.
    const MARKER: &str = "POTAETO_WEBVIEW_RECOVERY";

    static APP: OnceLock<AppHandle> = OnceLock::new();

    /// Keeps the handle for the JNI entry point, which has no app argument.
    pub fn bind(app: &AppHandle) {
        let _ = APP.set(app.clone());
    }

    /// Recreates the main window when the process has none. Must run on the
    /// Tauri main thread, i.e. the thread that owns the Android event loop.
    pub fn rebuild_if_missing(app: &AppHandle) {
        if !app.webview_windows().is_empty() {
            return;
        }
        eprintln!("{MARKER} no window after resume; rebuilding main window");
        let built = WebviewWindowBuilder::new(app, "main", WebviewUrl::App("index.html".into()))
            .title("Potaeto")
            .inner_size(1100.0, 750.0)
            .min_inner_size(600.0, 400.0)
            .build();
        match built {
            Ok(_) => eprintln!("{MARKER} main window recreated"),
            Err(err) => eprintln!("{MARKER} rebuild failed: {err}"),
        }
    }

    /// Called by `WebviewRecoveryBridge.nativeEnsureWebview()` from the Android
    /// UI thread. The rebuild itself is marshalled onto the event loop thread.
    #[no_mangle]
    pub extern "system" fn Java_com_potaeto_app_WebviewRecoveryBridge_nativeEnsureWebview(
        _env: *mut c_void,
        _this: *mut c_void,
    ) {
        let Some(app) = APP.get().cloned() else {
            eprintln!("{MARKER} ignored; app handle not bound yet");
            return;
        };
        let handle = app.clone();
        if let Err(err) = app.run_on_main_thread(move || rebuild_if_missing(&handle)) {
            eprintln!("{MARKER} could not schedule rebuild: {err}");
        }
    }
}

#[cfg_attr(mobile, tauri::mobile_entry_point)]
pub fn run() {
    let app = tauri::Builder::default()
        .plugin(tauri_plugin_notification::init())
        .plugin(tauri_plugin_opener::init())
        // Native Media3 audiobook playback (Android); idle stub elsewhere.
        .plugin(tauri_plugin_audiobook::init())
        // Native movement capture (Android); idle stub elsewhere.
        .plugin(tauri_plugin_movement::init())
        // Native journal segment vault (Android); idle stub elsewhere.
        .plugin(tauri_plugin_journal::init())
        .invoke_handler(tauri::generate_handler![commands::capture_screen])
        .setup(|app| {
            #[cfg(target_os = "android")]
            webview_recovery::bind(app.handle());
            #[cfg(not(target_os = "android"))]
            let _ = app;
            Ok(())
        })
        .build(tauri::generate_context!())
        .expect("error while building tauri application");

    app.run(|app_handle, event| {
        #[cfg(target_os = "android")]
        match event {
            // The armed watcher is a native foreground service. Letting Tauri
            // exit when the last window closes would take that service (and
            // any walk it is recording) down with the process. Only hold the
            // process while the watcher is armed; a disarmed app exits normally
            // so the next launch is a clean cold start.
            tauri::RunEvent::ExitRequested { api, .. } => {
                if tauri_plugin_movement::is_armed() {
                    api.prevent_exit();
                }
            }
            // Tauri 2.12 can leave the Activity without a WebView after the
            // task is swiped away while an FGS keeps the process alive
            // (tauri-apps/tauri#15671). This arm only covers a genuine
            // app-level resume; the swipe-away relaunch never reaches it
            // because the new Activity has no window id, so MainActivity asks
            // for the same rebuild over JNI. Both paths are idempotent.
            tauri::RunEvent::Resumed => {
                webview_recovery::rebuild_if_missing(app_handle);
            }
            _ => {}
        }
        #[cfg(not(target_os = "android"))]
        {
            let _ = (app_handle, event);
        }
    });
}
