//! Generates the ACL permissions for the plugin commands and points the Tauri
//! CLI at the Android library project.

const COMMANDS: &[&str] = &[
    "configure",
    "create_session",
    "update_session",
    "seal_segment",
    "list_sessions",
    "get_session",
    "get_segment",
    "list_tombstones",
    "mark_acked",
    "clear_backed_up",
    "delete_session",
    "recover",
    "export_session",
    "schedule_reminder",
    "cancel_reminder",
    // Used by `addPluginListener('journal', 'recover')`; inherited helpers of
    // the Kotlin `Plugin` base class, bridged explicitly like movement.
    "register_listener",
    "remove_listener",
];

fn main() {
    tauri_plugin::Builder::new(COMMANDS)
        .android_path("android")
        .build();
}
