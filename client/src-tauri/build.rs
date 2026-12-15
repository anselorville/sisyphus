use std::path::PathBuf;

fn main() {
    // Bake the workspace root at compile time so the packaged Mac .app can
    // locate agent-runtime, model-gateway, .venv, and .env even when moved to /Applications.
    if let Ok(manifest_dir) = std::env::var("CARGO_MANIFEST_DIR") {
        let root = PathBuf::from(manifest_dir)
            .parent()
            .and_then(|p| p.parent())
            .map(|p| p.to_path_buf());
        if let Some(root_path) = root {
            println!(
                "cargo:rustc-env=SISYPHUS_WORKSPACE_ROOT={}",
                root_path.display()
            );
        }
    }
    tauri_build::build()
}
