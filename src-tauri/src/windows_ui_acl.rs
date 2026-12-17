//! Разрешения нативных команд только для собственного loopback-ядра Windows.
use tauri::Manager;

fn capabilities(port: u16) -> serde_json::Value {
    assert_ne!(port, 0);
    let origin = format!("http://127.0.0.1:{port}/*");
    serde_json::json!({"capabilities": [
        {
            "identifier": "owned-main-native",
            "local": true,
            "platforms": ["windows"],
            "windows": ["main"],
            "remote": {"urls": [origin]},
            "permissions": ["allow-pick-folder", "allow-pick-import", "allow-pick-video",
                "allow-approve-change", "allow-session-token", "allow-open-float",
                "allow-restart-application", "allow-close-startup"]
        },
        {
            "identifier": "owned-float-native",
            "local": true,
            "platforms": ["windows"],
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
    fn commands_are_bound_to_exact_owned_origin_and_window() {
        let value = super::capabilities(41321);
        let caps = value["capabilities"].as_array().unwrap();
        assert_eq!(caps.len(), 2);
        assert_eq!(caps[0]["remote"]["urls"][0], "http://127.0.0.1:41321/*");
        assert_eq!(caps[0]["windows"], serde_json::json!(["main"]));
        assert_eq!(caps[1]["windows"], serde_json::json!(["float"]));
        assert_eq!(caps[1]["remote"]["urls"][0], "http://127.0.0.1:41321/float.html");
        for cap in caps {
            // Прямой cargo build без custom-protocol считает devUrl локальным
            // даже в release. Оба контекста относятся только к собственным окнам;
            // удалённый контекст дополнительно ограничен точным loopback-портом.
            assert_eq!(cap["local"], true);
            assert_eq!(cap["platforms"], serde_json::json!(["windows"]));
            for permission in cap["permissions"].as_array().unwrap() {
                assert!(!permission.as_str().unwrap().contains(':'));
            }
        }
        assert!(!caps[1]["permissions"].as_array().unwrap().contains(&serde_json::json!("allow-approve-change")));
    }
}
