use crate::backend::user_data_dir;
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use std::{
    fs,
    io::{self, Read},
    path::{Path, PathBuf},
    sync::Mutex,
};
use tauri::Manager;

const THEME_BACKGROUND_DIRECTORY: &str = "theme";
const THEME_BACKGROUND_PREFIX: &str = "background-";
const THEME_APPEARANCE_FILE: &str = "active-appearance.json";
const SUPPORTED_EXTENSIONS: [&str; 5] = ["png", "jpg", "jpeg", "webp", "gif"];
static THEME_BACKGROUND_LOCK: Mutex<()> = Mutex::new(());

#[derive(Deserialize, Serialize)]
#[serde(rename_all = "camelCase")]
pub(crate) struct ThemeAppearanceSnapshot {
    theme: String,
    palette: String,
    background: String,
    accent: String,
    primary_foreground: String,
    card: String,
    border: String,
    muted_surface: String,
    foreground: String,
    muted: String,
    warning: String,
    success: String,
    destructive: String,
    destructive_foreground: String,
    radius: f64,
}

#[tauri::command]
pub(crate) async fn sync_theme_appearance(
    app: tauri::AppHandle,
    appearance: ThemeAppearanceSnapshot,
) -> Result<(), String> {
    tauri::async_runtime::spawn_blocking(move || {
        let _guard = theme_background_lock()?;
        let (r, g, b) = persist_theme_appearance(&user_data_dir()?, &appearance)?;
        #[cfg(windows)]
        if let Some(window) = app.get_webview_window("main") {
            crate::webview_chrome::set_default_background_color(&window, r, g, b).map_err(
                |error| format!("Unable to dispatch WebView background update: {error}"),
            )?;
        }
        #[cfg(not(windows))]
        let _ = (app, r, g, b);
        Ok(())
    })
    .await
    .map_err(|error| format!("VRCForge theme appearance worker failed: {error}"))?
}

fn persist_theme_appearance(
    user_data: &Path,
    appearance: &ThemeAppearanceSnapshot,
) -> Result<(u8, u8, u8), String> {
    let background = validate_theme_appearance(appearance)?;
    let theme_dir = theme_background_directory_at(user_data)?;
    let destination = theme_dir.join(THEME_APPEARANCE_FILE);
    let pending = theme_dir.join(format!(".active-appearance-{}.tmp", std::process::id()));
    let bytes = serde_json::to_vec(appearance)
        .map_err(|error| format!("Unable to encode theme appearance: {error}"))?;
    fs::write(&pending, bytes)
        .and_then(|_| fs::rename(&pending, &destination))
        .map_err(|error| {
            let _ = fs::remove_file(&pending);
            format!("Unable to save theme appearance: {error}")
        })?;
    Ok(background)
}

#[cfg(windows)]
pub(crate) fn saved_theme_background() -> Option<(u8, u8, u8)> {
    let path = user_data_dir()
        .ok()?
        .join(THEME_BACKGROUND_DIRECTORY)
        .join(THEME_APPEARANCE_FILE);
    let appearance = serde_json::from_slice(&fs::read(path).ok()?).ok()?;
    validate_theme_appearance(&appearance).ok()
}

fn parse_hex_color(value: &str) -> Option<(u8, u8, u8)> {
    let digits = value.strip_prefix('#')?;
    if digits.len() != 6 || !digits.bytes().all(|byte| byte.is_ascii_hexdigit()) {
        return None;
    }
    let rgb = u32::from_str_radix(digits, 16).ok()?;
    Some(((rgb >> 16) as u8, (rgb >> 8) as u8, rgb as u8))
}

fn validate_theme_appearance(appearance: &ThemeAppearanceSnapshot) -> Result<(u8, u8, u8), String> {
    if !matches!(appearance.theme.as_str(), "light" | "dark") {
        return Err("Theme must be light or dark.".to_string());
    }
    if !matches!(
        appearance.palette.as_str(),
        "default" | "ocean" | "violet" | "sakura" | "forest" | "sunset" | "custom"
    ) {
        return Err("Theme palette is not supported.".to_string());
    }
    let background =
        parse_hex_color(&appearance.background).ok_or("Invalid theme background color.")?;
    if [
        &appearance.accent,
        &appearance.primary_foreground,
        &appearance.card,
        &appearance.border,
        &appearance.muted_surface,
        &appearance.foreground,
        &appearance.muted,
        &appearance.warning,
        &appearance.success,
        &appearance.destructive,
        &appearance.destructive_foreground,
    ]
    .iter()
    .any(|color| parse_hex_color(color).is_none())
    {
        return Err("Theme colors must use #rrggbb.".to_string());
    }
    if !(0.0..=24.0).contains(&appearance.radius) {
        return Err("Theme radius must be between 0 and 24 pixels.".to_string());
    }
    Ok(background)
}

/// Opens a user-owned native picker and copies the selected image into the
/// VRCForge-owned theme directory. The local Tauri WebView is the only caller;
/// read access lasts for the picker operation and the managed copy lives until
/// it is replaced, cleared, or the App data is removed.
#[tauri::command]
pub(crate) async fn pick_theme_background(app: tauri::AppHandle) -> Result<Option<String>, String> {
    #[cfg(windows)]
    {
        // RFD's Windows async picker owns its STA COM thread and dialog lifetime.
        let selected = rfd::AsyncFileDialog::new()
            .set_title("Choose a VRCForge background image")
            .add_filter("Images", &SUPPORTED_EXTENSIONS)
            .pick_file()
            .await
            .map(|handle| handle.path().to_path_buf());
        tauri::async_runtime::spawn_blocking(move || {
            let _guard = theme_background_lock()?;
            selected
                .map(|path| {
                    persist_theme_background_file(&path).and_then(|saved| {
                        register_theme_background_asset(&app, &saved)?;
                        Ok(saved)
                    })
                })
                .transpose()
                .map(|path| path.map(|value| value.display().to_string()))
        })
        .await
        .map_err(|error| format!("VRCForge theme background worker failed: {error}"))?
    }

    #[cfg(not(windows))]
    {
        Err("Background image selection is only available on Windows desktop builds.".to_string())
    }
}

/// One-time compatibility path for the 1.7.1 localStorage representation.
/// New selections never cross IPC as image bytes and never use Base64.
#[tauri::command]
pub(crate) async fn import_legacy_theme_background(
    app: tauri::AppHandle,
    bytes: Vec<u8>,
    extension: String,
) -> Result<String, String> {
    tauri::async_runtime::spawn_blocking(move || {
        let _guard = theme_background_lock()?;
        let theme_dir = theme_background_directory()?;
        if let Some(existing) = first_managed_background(&theme_dir)? {
            register_theme_background_asset(&app, &existing)?;
            return Ok(existing.display().to_string());
        }
        persist_theme_background_bytes(&bytes, &extension).and_then(|path| {
            register_theme_background_asset(&app, &path)?;
            Ok(path.display().to_string())
        })
    })
    .await
    .map_err(|error| format!("VRCForge theme background worker failed: {error}"))?
}

fn register_theme_background_asset(app: &tauri::AppHandle, path: &Path) -> Result<(), String> {
    app.asset_protocol_scope()
        .allow_file(path)
        .map_err(|error| format!("Unable to authorize the saved background image: {error}"))
}

#[tauri::command]
pub(crate) async fn authorize_theme_background(
    app: tauri::AppHandle,
    path: String,
) -> Result<String, String> {
    tauri::async_runtime::spawn_blocking(move || {
        let user_data = user_data_dir()?;
        let path = validate_managed_background_path(Path::new(&path), &user_data)?;
        register_theme_background_asset(&app, &path)?;
        Ok(path.display().to_string())
    })
    .await
    .map_err(|error| format!("VRCForge theme background worker failed: {error}"))?
}

fn validate_managed_background_path(path: &Path, user_data: &Path) -> Result<PathBuf, String> {
    let theme_dir = theme_background_directory_at(user_data)?;
    let canonical_theme_dir = fs::canonicalize(&theme_dir)
        .map_err(|error| format!("Unable to inspect the theme background directory: {error}"))?;
    let canonical_path = fs::canonicalize(path)
        .map_err(|error| format!("The saved background image is unavailable: {error}"))?;
    if !canonical_path.starts_with(&canonical_theme_dir) || !is_managed_background(&canonical_path)
    {
        return Err(
            "The saved background image is outside the managed theme directory.".to_string(),
        );
    }
    Ok(canonical_path)
}

/// Removes only VRCForge-owned managed backgrounds from the App data theme
/// directory. It accepts no caller-provided path and cannot delete user files.
#[tauri::command]
pub(crate) async fn clear_theme_background() -> Result<(), String> {
    tauri::async_runtime::spawn_blocking(move || {
        let _guard = theme_background_lock()?;
        let theme_dir = theme_background_directory()?;
        remove_managed_backgrounds(&theme_dir, None)
    })
    .await
    .map_err(|error| format!("VRCForge theme background worker failed: {error}"))?
}

fn theme_background_lock() -> Result<std::sync::MutexGuard<'static, ()>, String> {
    THEME_BACKGROUND_LOCK
        .lock()
        .map_err(|_| "The theme background manager is unavailable.".to_string())
}

fn persist_theme_background_file(source: &Path) -> Result<PathBuf, String> {
    let user_data = user_data_dir()?;
    persist_theme_background_file_into(source, &user_data)
}

fn persist_theme_background_file_into(source: &Path, user_data: &Path) -> Result<PathBuf, String> {
    if !source.is_file() {
        return Err("The selected background image is not a file.".to_string());
    }
    let extension = normalized_extension(source)?;
    validate_image_signature_from_file(source, &extension)?;

    let mut reader = fs::File::open(source)
        .map_err(|error| format!("Unable to read the selected background image: {error}"))?;
    let mut hasher = Sha256::new();
    io::copy(&mut reader, &mut DigestWriter(&mut hasher))
        .map_err(|error| format!("Unable to inspect the selected background image: {error}"))?;
    let digest = format!("{:x}", hasher.finalize());
    let theme_dir = theme_background_directory_at(user_data)?;
    let destination = theme_dir.join(format!(
        "{THEME_BACKGROUND_PREFIX}{}.{}",
        &digest[..16],
        canonical_extension(&extension)
    ));

    if !destination.is_file() {
        let pending = theme_dir.join(format!(
            ".pending-{}-{}.{}",
            std::process::id(),
            &digest[..16],
            canonical_extension(&extension)
        ));
        let copy_result =
            fs::copy(source, &pending).and_then(|_| fs::rename(&pending, &destination));
        if let Err(error) = copy_result {
            let _ = fs::remove_file(&pending);
            return Err(format!("Unable to save the background image: {error}"));
        }
    }

    remove_managed_backgrounds(&theme_dir, Some(&destination))?;
    Ok(destination)
}

fn persist_theme_background_bytes(bytes: &[u8], extension: &str) -> Result<PathBuf, String> {
    let user_data = user_data_dir()?;
    persist_theme_background_bytes_into(bytes, extension, &user_data)
}

fn persist_theme_background_bytes_into(
    bytes: &[u8],
    extension: &str,
    user_data: &Path,
) -> Result<PathBuf, String> {
    let extension = extension
        .trim()
        .trim_start_matches('.')
        .to_ascii_lowercase();
    if !SUPPORTED_EXTENSIONS.contains(&extension.as_str()) {
        return Err("The previous background image format is not supported.".to_string());
    }
    validate_image_signature(bytes, &extension)?;
    let digest = format!("{:x}", Sha256::digest(bytes));
    let theme_dir = theme_background_directory_at(user_data)?;
    let destination = theme_dir.join(format!(
        "{THEME_BACKGROUND_PREFIX}{}.{}",
        &digest[..16],
        canonical_extension(&extension)
    ));
    if !destination.is_file() {
        let pending = theme_dir.join(format!(
            ".pending-{}-{}.{}",
            std::process::id(),
            &digest[..16],
            canonical_extension(&extension)
        ));
        let write_result =
            fs::write(&pending, bytes).and_then(|_| fs::rename(&pending, &destination));
        if let Err(error) = write_result {
            let _ = fs::remove_file(&pending);
            return Err(format!(
                "Unable to migrate the previous background image: {error}"
            ));
        }
    }
    remove_managed_backgrounds(&theme_dir, Some(&destination))?;
    Ok(destination)
}

fn theme_background_directory() -> Result<PathBuf, String> {
    let user_data = user_data_dir()?;
    theme_background_directory_at(&user_data)
}

fn theme_background_directory_at(user_data: &Path) -> Result<PathBuf, String> {
    let directory = user_data.join(THEME_BACKGROUND_DIRECTORY);
    fs::create_dir_all(&directory)
        .map_err(|error| format!("Unable to prepare the theme background directory: {error}"))?;
    Ok(directory)
}

fn normalized_extension(path: &Path) -> Result<String, String> {
    let extension = path
        .extension()
        .and_then(|value| value.to_str())
        .map(str::to_ascii_lowercase)
        .ok_or_else(|| "The selected background image has no supported extension.".to_string())?;
    if SUPPORTED_EXTENSIONS.contains(&extension.as_str()) {
        Ok(extension)
    } else {
        Err("Choose a PNG, JPEG, WebP, or GIF image.".to_string())
    }
}

fn canonical_extension(extension: &str) -> &str {
    if extension == "jpeg" {
        "jpg"
    } else {
        extension
    }
}

fn validate_image_signature_from_file(path: &Path, extension: &str) -> Result<(), String> {
    let mut file = fs::File::open(path)
        .map_err(|error| format!("Unable to read the selected background image: {error}"))?;
    let mut header = [0_u8; 12];
    let read = file
        .read(&mut header)
        .map_err(|error| format!("Unable to inspect the selected background image: {error}"))?;
    validate_image_signature(&header[..read], extension)
}

fn validate_image_signature(bytes: &[u8], extension: &str) -> Result<(), String> {
    let valid = match canonical_extension(extension) {
        "png" => bytes.starts_with(b"\x89PNG\r\n\x1a\n"),
        "jpg" => bytes.starts_with(&[0xff, 0xd8, 0xff]),
        "gif" => bytes.starts_with(b"GIF87a") || bytes.starts_with(b"GIF89a"),
        "webp" => bytes.len() >= 12 && bytes.starts_with(b"RIFF") && &bytes[8..12] == b"WEBP",
        _ => false,
    };
    if valid {
        Ok(())
    } else {
        Err("The selected file content does not match its image format.".to_string())
    }
}

fn remove_managed_backgrounds(directory: &Path, keep: Option<&Path>) -> Result<(), String> {
    let entries = match fs::read_dir(directory) {
        Ok(entries) => entries,
        Err(error) if error.kind() == io::ErrorKind::NotFound => return Ok(()),
        Err(error) => {
            return Err(format!(
                "Unable to inspect saved theme backgrounds: {error}"
            ))
        }
    };
    for entry in entries {
        let entry = entry
            .map_err(|error| format!("Unable to inspect a saved theme background: {error}"))?;
        let path = entry.path();
        if keep.is_some_and(|current| current == path) || !is_managed_background(&path) {
            continue;
        }
        fs::remove_file(&path)
            .map_err(|error| format!("Unable to remove an old theme background: {error}"))?;
    }
    Ok(())
}

fn first_managed_background(directory: &Path) -> Result<Option<PathBuf>, String> {
    let entries = match fs::read_dir(directory) {
        Ok(entries) => entries,
        Err(error) if error.kind() == io::ErrorKind::NotFound => return Ok(None),
        Err(error) => {
            return Err(format!(
                "Unable to inspect saved theme backgrounds: {error}"
            ))
        }
    };
    for entry in entries {
        let path = entry
            .map_err(|error| format!("Unable to inspect a saved theme background: {error}"))?
            .path();
        if is_managed_background(&path) {
            return Ok(Some(path));
        }
    }
    Ok(None)
}

fn is_managed_background(path: &Path) -> bool {
    path.is_file()
        && path
            .file_name()
            .and_then(|value| value.to_str())
            .is_some_and(is_managed_background_name)
}

fn is_managed_background_name(name: &str) -> bool {
    name.starts_with(THEME_BACKGROUND_PREFIX)
        && Path::new(name)
            .extension()
            .and_then(|value| value.to_str())
            .map(str::to_ascii_lowercase)
            .is_some_and(|extension| SUPPORTED_EXTENSIONS.contains(&extension.as_str()))
}

struct DigestWriter<'a>(&'a mut Sha256);

impl io::Write for DigestWriter<'_> {
    fn write(&mut self, buffer: &[u8]) -> io::Result<usize> {
        self.0.update(buffer);
        Ok(buffer.len())
    }

    fn flush(&mut self) -> io::Result<()> {
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::time::{SystemTime, UNIX_EPOCH};

    #[test]
    fn validates_supported_image_signatures() {
        assert!(validate_image_signature(b"\x89PNG\r\n\x1a\nrest", "png").is_ok());
        assert!(validate_image_signature(b"\xff\xd8\xffrest", "jpeg").is_ok());
        assert!(validate_image_signature(b"GIF89arest", "gif").is_ok());
        assert!(validate_image_signature(b"RIFF0000WEBPrest", "webp").is_ok());
        assert!(validate_image_signature(b"not an image", "png").is_err());
    }

    #[test]
    fn recognizes_only_owned_background_names() {
        assert!(is_managed_background_name(
            "background-0123456789abcdef.png"
        ));
        assert!(!is_managed_background_name("holiday.png"));
        assert!(!is_managed_background_name(
            "background-0123456789abcdef.txt"
        ));
    }

    #[test]
    fn persists_large_background_then_replaces_and_clears_owned_file() {
        let nonce = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .expect("clock")
            .as_nanos();
        let root = std::env::temp_dir().join(format!(
            "vrcforge-theme-background-{}-{nonce}",
            std::process::id()
        ));
        fs::create_dir_all(&root).expect("temp root");

        let first_source = root.join("large.png");
        let mut first_bytes = b"\x89PNG\r\n\x1a\n".to_vec();
        first_bytes.resize(3 * 1024 * 1024, 0);
        fs::write(&first_source, &first_bytes).expect("large source");
        let first = persist_theme_background_file_into(&first_source, &root).expect("first");
        assert!(first.is_file());
        assert_eq!(
            fs::metadata(&first).expect("first metadata").len(),
            3 * 1024 * 1024
        );

        let second_source = root.join("next.gif");
        fs::write(&second_source, b"GIF89a-next").expect("second source");
        let second = persist_theme_background_file_into(&second_source, &root).expect("second");
        assert!(second.is_file());
        assert!(!first.exists());

        let theme_dir = theme_background_directory_at(&root).expect("theme dir");
        let snapshot = theme_dir.join(THEME_APPEARANCE_FILE);
        fs::write(&snapshot, b"snapshot").expect("appearance snapshot");
        let user_named_file = theme_dir.join("holiday.png");
        fs::write(&user_named_file, b"\x89PNG\r\n\x1a\n-user-owned")
            .expect("user-named background");
        remove_managed_backgrounds(&theme_dir, None).expect("clear");
        assert!(!second.exists());
        assert!(user_named_file.exists());
        assert_eq!(fs::read(&snapshot).expect("snapshot"), b"snapshot");
        fs::remove_dir_all(&root).expect("remove temp root");
    }

    #[test]
    fn replaces_the_appearance_snapshot_and_preserves_it_after_rejected_input() {
        let nonce = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap()
            .as_nanos();
        let root = std::env::temp_dir().join(format!(
            "vrcforge-appearance-{}-{nonce}",
            std::process::id()
        ));
        let mut appearance: ThemeAppearanceSnapshot = serde_json::from_value(serde_json::json!({
            "theme": "light", "palette": "sakura", "radius": 12,
            "background": "#f8fafc", "accent": "#2563eb", "primaryForeground": "#ffffff",
            "card": "#ffffff", "border": "#e2e8f0", "mutedSurface": "#f1f5f9",
            "foreground": "#0f172a", "muted": "#64748b", "warning": "#a05b10",
            "success": "#178548", "destructive": "#b91c1c", "destructiveForeground": "#ffffff"
        }))
        .unwrap();
        assert_eq!(
            persist_theme_appearance(&root, &appearance).unwrap(),
            (248, 250, 252)
        );
        appearance.theme = "dark".into();
        appearance.background = "#0f131a".into();
        assert_eq!(
            persist_theme_appearance(&root, &appearance).unwrap(),
            (15, 19, 26)
        );
        let snapshot = root
            .join(THEME_BACKGROUND_DIRECTORY)
            .join(THEME_APPEARANCE_FILE);
        let saved = fs::read(&snapshot).unwrap();
        let active: ThemeAppearanceSnapshot = serde_json::from_slice(&saved).unwrap();
        assert_eq!(active.theme, "dark");
        assert_eq!(active.background, "#0f131a");
        appearance.theme = "system".into();
        assert!(persist_theme_appearance(&root, &appearance).is_err());
        appearance.theme = "dark".into();
        appearance.palette = "unknown".into();
        assert!(persist_theme_appearance(&root, &appearance).is_err());
        appearance.palette = "custom".into();
        appearance.card = "#fff".into();
        assert!(persist_theme_appearance(&root, &appearance).is_err());
        appearance.card = "#ffffff".into();
        appearance.radius = 24.1;
        assert!(persist_theme_appearance(&root, &appearance).is_err());
        assert_eq!(fs::read(snapshot).unwrap(), saved);
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn validates_only_existing_managed_background_paths() {
        let root = std::env::temp_dir().join(format!("vrcforge-theme-auth-{}", std::process::id()));
        let theme = root.join(THEME_BACKGROUND_DIRECTORY);
        fs::create_dir_all(&theme).expect("theme dir");
        let managed = theme.join("background-0123456789abcdef.png");
        fs::write(&managed, b"\x89PNG\r\n\x1a\n").expect("managed file");
        assert_eq!(
            validate_managed_background_path(&managed, &root).unwrap(),
            fs::canonicalize(&managed).unwrap()
        );
        let outside = root.join("outside.png");
        fs::write(&outside, b"\x89PNG\r\n\x1a\n").expect("outside file");
        assert!(validate_managed_background_path(&outside, &root).is_err());
        fs::remove_dir_all(&root).expect("remove temp root");
    }

    #[cfg(unix)]
    #[test]
    fn rejects_managed_name_symlink_escape() {
        use std::os::unix::fs::symlink;
        let root = std::env::temp_dir().join(format!("vrcforge-theme-link-{}", std::process::id()));
        let theme = root.join(THEME_BACKGROUND_DIRECTORY);
        fs::create_dir_all(&theme).expect("theme dir");
        let outside = root.join("outside.png");
        fs::write(&outside, b"\x89PNG\r\n\x1a\n").expect("outside file");
        let link = theme.join("background-0123456789abcdef.png");
        symlink(&outside, &link).expect("symlink");
        assert!(validate_managed_background_path(&link, &root).is_err());
        fs::remove_dir_all(&root).expect("remove temp root");
    }
}
