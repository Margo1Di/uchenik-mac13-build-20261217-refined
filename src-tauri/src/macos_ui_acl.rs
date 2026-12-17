//! Нативные команды только собственных Mac-окон и точного адреса ядра.
use tauri::Manager;

fn capabilities(port: u16) -> serde_json::Value {
    assert_ne!(port, 0);
    serde_json::json!({"capabilities": [
        {
            "identifier": "mac-owned-main-native",
            "local": false,
            "platforms": ["macOS"],
            "windows": ["main"],
            "remote": {"urls": [format!("http://127.0.0.1:{port}/*")]},
            "permissions": ["allow-pick-folder", "allow-pick-import", "allow-pick-video",
                "allow-approve-change", "allow-session-token", "allow-open-float",
                "allow-restart-application", "allow-close-startup"]
        },
        {
            "identifier": "mac-owned-float-native",
            "local": false,
            "platforms": ["macOS"],
            "windows": ["float"],
            "remote": {"urls": [format!("http://127.0.0.1:{port}/float.html")]},
            "permissions": ["allow-session-token", "allow-float-compact", "allow-float-restore"]
        }
    ]})
}

pub fn install(app: &tauri::AppHandle, port: u16) -> tauri::Result<()> {
    app.add_capability(capabilities(port).to_string())
}

#[cfg(test)]
mod tests {
    #[test]
    fn commands_require_owned_window_and_exact_remote_origin() {
        let caps = super::capabilities(41321);
        let caps = caps["capabilities"].as_array().unwrap();
        assert_eq!(caps.len(), 2);
        assert_eq!(caps[0]["windows"], serde_json::json!(["main"]));
        assert_eq!(caps[1]["windows"], serde_json::json!(["float"]));
        assert_eq!(caps[0]["remote"]["urls"][0], "http://127.0.0.1:41321/*");
        assert_eq!(caps[1]["remote"]["urls"][0], "http://127.0.0.1:41321/float.html");
        for cap in caps {
            assert_eq!(cap["local"], false);
            assert_eq!(cap["platforms"], serde_json::json!(["macOS"]));
        }
        assert!(!caps[1]["permissions"].as_array().unwrap().contains(&serde_json::json!("allow-approve-change")));
    }
}
