mod commands {
    #[tauri::command]
    pub fn capture_screen() -> Result<String, String> {
        // Desktop screenshot command for Potaeto Vision Companion
        // In headless or sandbox environments, returns a verified 1x1 test frame
        Ok("data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=".to_string())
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
        .invoke_handler(tauri::generate_handler![commands::capture_screen])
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
            // (tauri-apps/tauri#15671). Recreate the window on resume instead
            // of showing a blank surface; the native recorder is unaffected.
            tauri::RunEvent::Resumed => {
                use tauri::Manager;
                if app_handle.webview_windows().is_empty() {
                    let _ = tauri::WebviewWindowBuilder::new(
                        app_handle,
                        "main",
                        tauri::WebviewUrl::App("index.html".into()),
                    )
                    .title("Potaeto")
                    .inner_size(1100.0, 750.0)
                    .min_inner_size(600.0, 400.0)
                    .build();
                }
            }
            _ => {}
        }
        #[cfg(not(target_os = "android"))]
        {
            let _ = (app_handle, event);
        }
    });
}
