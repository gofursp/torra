//! Torra desktop build script.
//!
//! The app icons are binary files, and a fresh checkout may not have
//! them (they are not always committed/pushed). Tauri still needs
//! every file named in `bundle.icon` even for `--no-bundle` builds:
//! on Windows tauri-build embeds the `.ico` as a resource and
//! hard-fails when it is missing, and `generate_context!()` embeds
//! the first `.png` as the default window icon on every platform.
//!
//! So before handing over to tauri-build, materialise any missing
//! icon from the placeholder copies embedded as base64 text in
//! `icons-placeholder/`. Existing files are never overwritten, so
//! real icons dropped into `icons/` always win.

use std::fs;
use std::path::PathBuf;

/// (file name under `icons/`, embedded base64 placeholder)
const PLACEHOLDER_ICONS: &[(&str, &str)] = &[
    ("32x32.png", include_str!("icons-placeholder/32x32.png.b64")),
    (
        "128x128.png",
        include_str!("icons-placeholder/128x128.png.b64"),
    ),
    (
        "128x128@2x.png",
        include_str!("icons-placeholder/128x128@2x.png.b64"),
    ),
    ("icon.png", include_str!("icons-placeholder/icon.png.b64")),
    ("icon.ico", include_str!("icons-placeholder/icon.ico.b64")),
    (
        "icon.icns",
        include_str!("icons-placeholder/icon.icns.b64"),
    ),
];

fn main() {
    ensure_placeholder_icons();
    tauri_build::build()
}

/// Write every missing (or empty) icon from its embedded placeholder.
fn ensure_placeholder_icons() {
    let manifest_dir =
        PathBuf::from(std::env::var_os("CARGO_MANIFEST_DIR").expect("CARGO_MANIFEST_DIR not set"));
    let icons_dir = manifest_dir.join("icons");

    // Re-run when an icon appears/disappears or a placeholder changes,
    // so deleting an icon regenerates it on the next build.
    println!("cargo:rerun-if-changed={}", icons_dir.display());
    for (name, _) in PLACEHOLDER_ICONS {
        println!(
            "cargo:rerun-if-changed={}",
            manifest_dir
                .join("icons-placeholder")
                .join(format!("{name}.b64"))
                .display()
        );
    }

    for (name, encoded) in PLACEHOLDER_ICONS {
        let path = icons_dir.join(name);
        let present = fs::metadata(&path).map(|m| m.len() > 0).unwrap_or(false);
        if present {
            continue;
        }
        let bytes = decode_base64(encoded)
            .unwrap_or_else(|err| panic!("embedded placeholder {name}.b64 is corrupt: {err}"));
        fs::create_dir_all(&icons_dir)
            .unwrap_or_else(|err| panic!("cannot create {}: {err}", icons_dir.display()));
        fs::write(&path, &bytes).unwrap_or_else(|err| {
            panic!(
                "cannot write placeholder icon {}: {err}. \
                 Place a real icon there or make the checkout writable.",
                path.display()
            )
        });
        println!(
            "cargo:warning=Torra: wrote placeholder icon {} ({} bytes) from embedded data",
            path.display(),
            bytes.len()
        );
    }
}

/// Minimal standard-alphabet base64 decoder (whitespace ignored,
/// `=` padding optional). Keeps build.rs free of extra dependencies.
fn decode_base64(input: &str) -> Result<Vec<u8>, String> {
    fn value(byte: u8) -> Result<u32, String> {
        match byte {
            b'A'..=b'Z' => Ok(u32::from(byte - b'A')),
            b'a'..=b'z' => Ok(u32::from(byte - b'a') + 26),
            b'0'..=b'9' => Ok(u32::from(byte - b'0') + 52),
            b'+' => Ok(62),
            b'/' => Ok(63),
            other => Err(format!("invalid base64 byte 0x{other:02x}")),
        }
    }

    let symbols: Vec<u8> = input
        .bytes()
        .filter(|b| !b.is_ascii_whitespace() && *b != b'=')
        .collect();
    if symbols.len() % 4 == 1 {
        return Err(format!("invalid base64 length {}", symbols.len()));
    }

    let mut out = Vec::with_capacity(symbols.len() * 3 / 4);
    for chunk in symbols.chunks(4) {
        let mut acc: u32 = 0;
        for &byte in chunk {
            acc = (acc << 6) | value(byte)?;
        }
        // Left-align a short final chunk so its bytes sit at the top.
        acc <<= 6 * (4 - chunk.len());
        out.push((acc >> 16) as u8);
        if chunk.len() > 2 {
            out.push((acc >> 8) as u8);
        }
        if chunk.len() > 3 {
            out.push(acc as u8);
        }
    }
    Ok(out)
}
