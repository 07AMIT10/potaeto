//! Generates the ACL permissions for the plugin commands and points the Tauri
//! CLI at the Android library project.

const COMMANDS: &[&str] = &[
    "configure",
    "arm",
    "disarm",
    "start",
    "stop",
    "pause",
    "resume",
    "get_state",
    "request_permissions",
    // Used by `addPluginListener('movement', 'state')`; inherited helpers of
    // the Kotlin `Plugin` base class, bridged explicitly like audiobook.
    "register_listener",
    "remove_listener",
];

fn main() {
    tauri_plugin::Builder::new(COMMANDS)
        .android_path("android")
        .build();
}
