use crate::{backend::user_data_dir, commands::resolve_startup_logs_folder, sanitize::sanitize_text_for_webview};
use chrono::{DateTime, Local, NaiveDate};
use serde::Deserialize;
use std::{
    fs::OpenOptions,
    io::{self, Write},
    path::{Path, PathBuf},
    sync::Mutex,
};
use tauri::Manager;

// Match the backend log shard size. Python owns retention for both filename
// variants, while this desktop instance exclusively appends to its own shard.
const MAX_LOG_FILE_BYTES: u64 = 8_388_608;

#[derive(Default)]
pub(crate) struct ChatStorageLog {
    active: Mutex<Option<(PathBuf, NaiveDate)>>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct ChatStorageFailure {
    name: String,
    message: String,
    stack: Option<String>,
    status: Option<u16>,
    code: Option<String>,
}

fn bounded_log_text(text: &str, max_chars: usize) -> String {
    let bounded = text.chars().take(max_chars).collect::<String>();
    bounded
        .split('\n')
        .map(sanitize_text_for_webview)
        .collect::<Vec<_>>()
        .join("\n")
}

impl ChatStorageLog {
    fn record(&self, logs: &Path, now: DateTime<Local>, failure: &ChatStorageFailure) -> io::Result<()> {
        let data = serde_json::json!({
            "name": bounded_log_text(&failure.name, 128),
            "message": bounded_log_text(&failure.message, 4000),
            "stack": failure.stack.as_deref().map(|value| bounded_log_text(value, 32_768)),
            "status": failure.status,
            "code": failure.code.as_deref().map(|value| bounded_log_text(value, 128)),
        });
        let line = format!(
            "{} [ERROR] [chat-storage] Frontend chat storage failed. | data={data}\n",
            now.format("%Y-%m-%d %H:%M:%S%.3f%:z"),
        );
        let mut active = self.active.lock().map_err(|_| io::Error::other("Chat storage log lock is unavailable."))?;
        let date = now.date_naive();
        if let Some((path, day)) = active.as_ref() {
            if *day == date && path.parent() == Some(logs) {
                match OpenOptions::new().append(true).open(path) {
                    Ok(mut file) => {
                        if file.metadata()?.len() + line.len() as u64 <= MAX_LOG_FILE_BYTES {
                            return file.write_all(line.as_bytes());
                        }
                    }
                    Err(err) if err.kind() == io::ErrorKind::NotFound => {}
                    Err(err) => return Err(err),
                }
            }
        }
        let stamp = now.format("%Y-%m-%d_%H-%M-%S");
        for index in 0..=u32::MAX {
            let path = logs.join(format!("vrcforge_{stamp}_desktop_{index}.log"));
            match OpenOptions::new().append(true).create_new(true).open(&path) {
                Ok(mut file) => {
                    file.write_all(line.as_bytes())?;
                    *active = Some((path, date));
                    return Ok(());
                }
                Err(err) if err.kind() == io::ErrorKind::AlreadyExists => {}
                Err(err) => return Err(err),
            }
        }
        Err(io::Error::other("No diagnostic log shard could be allocated."))
    }
}

#[tauri::command]
pub(crate) async fn report_chat_storage_failure(
    app: tauri::AppHandle,
    failure: ChatStorageFailure,
) -> Result<(), String> {
    tauri::async_runtime::spawn_blocking(move || {
        let logs = resolve_startup_logs_folder(&user_data_dir()?)?;
        app.state::<ChatStorageLog>()
            .record(&logs, Local::now(), &failure)
            .map_err(|_| "Unable to write the chat storage diagnostic.".to_string())
    })
    .await
    .map_err(|_| "Unable to write the chat storage diagnostic.".to_string())?
}

#[cfg(test)]
mod tests {
    use super::*;
    use chrono::TimeZone;
    use std::fs;

    #[test]
    fn frontend_chat_storage_failure_writes_the_stack_without_a_backend() {
        let dir = std::env::temp_dir().join(format!(
            "vrcforge-chat-storage-log-{}-{}",
            std::process::id(),
            Local::now().timestamp_nanos_opt().unwrap()
        ));
        fs::create_dir(&dir).unwrap();
        let now = Local.with_ymd_and_hms(2026, 12, 12, 1, 2, 3).unwrap();
        let log = ChatStorageLog::default();
        let failure = ChatStorageFailure {
            name: "TypeError".to_string(),
            message: "Request failed".to_string(),
            stack: Some("TypeError: Request failed\n    at saveChat (app.js:8:11)".to_string()),
            status: Some(0),
            code: None,
        };
        log.record(&dir, now, &failure).unwrap();
        let with_credential = ChatStorageFailure {
            message: "Authorization: Bearer secret".to_string(),
            stack: Some("Error: Authorization: Bearer secret\n    at readChat (app.js:9:12)".to_string()),
            ..failure
        };
        log.record(&dir, now, &with_credential).unwrap();
        let path = dir.join("vrcforge_2026-12-12_01-02-03_desktop_0.log");
        let records = fs::read_to_string(&path).unwrap();
        let entries = records
            .lines()
            .map(|line| serde_json::from_str::<serde_json::Value>(line.split_once(" | data=").unwrap().1).unwrap())
            .collect::<Vec<_>>();
        assert_eq!(entries.len(), 2);
        assert_eq!(entries[0]["stack"], "TypeError: Request failed\n    at saveChat (app.js:8:11)");
        assert_eq!(entries[1]["stack"], "[redacted]\n    at readChat (app.js:9:12)");
        assert!(!records.contains("Bearer secret"));
        fs::remove_file(path).unwrap();
        fs::remove_dir(dir).unwrap();
    }
}
