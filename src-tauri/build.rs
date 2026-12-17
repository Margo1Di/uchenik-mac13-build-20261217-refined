fn main() {
    if std::env::var("CARGO_CFG_TARGET_OS").as_deref() == Ok("windows") {
        let manifest = tauri_build::AppManifest::new().commands(&[
            "pick_folder", "pick_import", "pick_video", "approve_change", "session_token",
            "open_float", "float_compact", "float_restore", "restart_application", "close_startup",
        ]);
        tauri_build::try_build(tauri_build::Attributes::new().app_manifest(manifest))
            .expect("Windows application permissions");
    } else if std::env::var("CARGO_CFG_TARGET_OS").as_deref() == Ok("macos") {
        let manifest = tauri_build::AppManifest::new().commands(&[
            "pick_folder", "pick_import", "pick_video", "approve_change", "session_token",
            "open_float", "float_compact", "float_restore", "restart_application", "close_startup",
        ]);
        tauri_build::try_build(tauri_build::Attributes::new().app_manifest(manifest))
            .expect("macOS application permissions");
    } else {
        tauri_build::build();
    }
}
