//! Error type for the audiobook plugin.

use serde::{Serialize, Serializer};

/// Alias for a [`std::result::Result`] using this crate's [`Error`].
pub type Result<T> = std::result::Result<T, Error>;

/// Errors surfaced to the webview as their `Display` string.
#[derive(Debug, thiserror::Error)]
pub enum Error {
    /// The Android plugin rejected the invocation or was not registered.
    #[cfg(target_os = "android")]
    #[error(transparent)]
    PluginInvoke(#[from] tauri::plugin::mobile::PluginInvokeError),

    /// Any other failure (invalid configuration, unsupported call).
    #[error("{0}")]
    Message(String),
}

impl Serialize for Error {
    fn serialize<S>(&self, serializer: S) -> std::result::Result<S::Ok, S::Error>
    where
        S: Serializer,
    {
        serializer.serialize_str(&self.to_string())
    }
}
