// Prevents an extra console window on Windows in release builds.
// DO NOT REMOVE!!
#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

use std::net::{TcpStream, ToSocketAddrs};
use std::time::Duration;

use tauri::{WebviewUrl, WebviewWindowBuilder};

/// Default address of the local Torra web UI.
///
/// The web UI itself is not part of this scaffold yet: Torra serves it
/// locally (next to the playback core) and this shell only displays it.
/// Override with the `TORRA_UI_URL` environment variable when the UI
/// runs on another host/port, e.g. `TORRA_UI_URL=http://127.0.0.1:9000/`.
const DEFAULT_UI_URL: &str = "http://127.0.0.1:8765/";

fn ui_url() -> tauri::Url {
    let raw = std::env::var("TORRA_UI_URL").unwrap_or_else(|_| DEFAULT_UI_URL.to_string());
    match raw.parse::<tauri::Url>() {
        Ok(url) => url,
        Err(err) => {
            eprintln!("torra-desktop: invalid TORRA_UI_URL {raw:?} ({err}); using {DEFAULT_UI_URL}");
            DEFAULT_UI_URL
                .parse()
                .expect("DEFAULT_UI_URL is a valid URL")
        }
    }
}

/// Best-effort check whether something is already listening at the UI
/// address, so we can show the bundled fallback page (with start-up
/// instructions) instead of a bare webview error page.
fn ui_reachable(url: &tauri::Url) -> bool {
    let Some(host) = url.host_str() else {
        return false;
    };
    let port = url.port_or_known_port().unwrap_or(80);
    let Ok(addrs) = (host, port).to_socket_addrs() else {
        return false;
    };
    addrs
        .into_iter()
        .any(|addr| TcpStream::connect_timeout(&addr, Duration::from_millis(500)).is_ok())
}

fn main() {
    let url = ui_url();
    let target = if ui_reachable(&url) {
        WebviewUrl::External(url)
    } else {
        // Local UI not up yet: show the bundled placeholder page from
        // `frontend/` (see `build.frontendDist` in tauri.conf.json).
        WebviewUrl::App("index.html".into())
    };

    tauri::Builder::default()
        .setup(move |app| {
            WebviewWindowBuilder::new(app, "main", target)
                .title("Torra")
                .inner_size(1280.0, 800.0)
                .min_inner_size(900.0, 600.0)
                .build()?;
            Ok(())
        })
        .run(tauri::generate_context!())
        .expect("error while running Torra desktop");
}
