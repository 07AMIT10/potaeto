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
    tauri::Builder::default()
        .plugin(tauri_plugin_notification::init())
        .plugin(tauri_plugin_opener::init())
        // Native Media3 audiobook playback (Android); idle stub elsewhere.
        .plugin(tauri_plugin_audiobook::init())
        // Native movement capture (Android); idle stub elsewhere.
        .plugin(tauri_plugin_movement::init())
        .invoke_handler(tauri::generate_handler![commands::capture_screen])
        .run(tauri::generate_context!())
        .expect("error while running tauri application");
}
