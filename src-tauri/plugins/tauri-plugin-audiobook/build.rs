//! Generates the ACL permissions for the plugin commands and points the Tauri
//! CLI at the Android library project.

const COMMANDS: &[&str] = &[
    "initialize",
    "play",
    "pause",
    "resume",
    "stop",
    "seek_to",
    "set_rate",
    "set_sleep_timer",
    "get_state",
    "dispose",
    "register_listener",
    "remove_listener",
];

fn main() {
    tauri_plugin::Builder::new(COMMANDS)
        .android_path("android")
        .build();
}
