use psios_api::{ApiError, Client, ConversationExportRequest, MAX_LOCAL_CONVERSATION_MESSAGES};
use serde_json::{Value, json};
use std::{
    fs::{self, File},
    io::{BufWriter, Error, ErrorKind, Write},
    path::Path,
};

pub(super) fn export(
    client: &Client,
    id: String,
    delegation_id: String,
    path: &Path,
) -> Result<Value, Box<dyn std::error::Error>> {
    validate_output(path)?;
    let invalid = || Error::new(ErrorKind::InvalidData, "invalid conversation export page");
    let mut request = ConversationExportRequest {
        id,
        delegation_id,
        cursor: None,
        limit: None,
    };
    let mut page = client.conversation_export_page(&request)?;
    let expected = page.message_count;
    if expected > MAX_LOCAL_CONVERSATION_MESSAGES {
        return Err(invalid().into());
    }
    let parent = output_parent(path);
    let directory = File::open(parent).map_err(|error| {
        ApiError::new(
            "StorageUnavailable",
            format!("cannot open conversation export parent directory {parent:?}: {error}"),
        )
    })?;
    let mut temporary = tempfile::Builder::new()
        .prefix(".psios-conversation-export-")
        .tempfile_in(parent)
        .map_err(|error| {
            ApiError::new(
                "StorageUnavailable",
                format!("cannot create conversation export file in {parent:?}: {error}"),
            )
        })?;
    let mut writer = BufWriter::new(temporary.as_file_mut());
    write!(
        writer,
        "{{\"format\":\"psios/conversation-export/1\",\"conversation_id\":"
    )?;
    serde_json::to_writer(&mut writer, &request.id)?;
    write!(writer, ",\"message_count\":{expected},\"messages\":[")?;
    let mut written = 0;
    loop {
        if page.id != request.id
            || page.message_count != expected
            || written + page.items.len() as u64 > expected
            || (page.next_cursor.is_some() && page.items.is_empty())
        {
            return Err(invalid().into());
        }
        for item in page.items {
            if written > 0 {
                writer.write_all(b",")?;
            }
            serde_json::to_writer(&mut writer, &item)?;
            written += 1;
        }
        let Some(cursor) = page.next_cursor else {
            break;
        };
        request.cursor = Some(cursor);
        page = client.conversation_export_page(&request)?;
    }
    if written != expected {
        return Err(invalid().into());
    }
    writer.write_all(b"]}\n")?;
    writer.flush()?;
    drop(writer);
    temporary.as_file().sync_all()?;
    temporary.persist_noclobber(path).map_err(|failure| {
        ApiError::new(
            "Conflict",
            format!(
                "conversation export output already exists: {path:?}: {}",
                failure.error
            ),
        )
    })?;
    directory.sync_all()?;
    Ok(json!({"conversation_id": request.id, "message_count": expected}))
}

fn validate_output(path: &Path) -> Result<(), Box<dyn std::error::Error>> {
    if path.file_name().is_none() {
        return Err(ApiError::new(
            "InvalidArgument",
            format!("conversation export output must name a file: {path:?}"),
        )
        .into());
    }
    let parent = output_parent(path);
    match fs::metadata(parent) {
        Ok(metadata) if metadata.is_dir() => {}
        Ok(_) => {
            return Err(ApiError::new(
                "InvalidArgument",
                format!(
                    "conversation export output {path:?} has a parent that is not a directory: {parent:?}"
                ),
            )
            .into());
        }
        Err(error) => {
            return Err(ApiError::new(
                "InvalidArgument",
                format!(
                    "conversation export output {path:?} has an unavailable parent directory {parent:?}: {error}"
                ),
            )
            .into());
        }
    }
    match fs::symlink_metadata(path) {
        Ok(metadata) => {
            let kind = if metadata.is_dir() {
                "a directory"
            } else if metadata.file_type().is_symlink() {
                "a symbolic link"
            } else {
                "a file"
            };
            Err(ApiError::new(
                "Conflict",
                format!("conversation export output already exists as {kind}: {path:?}"),
            )
            .into())
        }
        Err(error) if error.kind() == ErrorKind::NotFound => Ok(()),
        Err(error) => Err(ApiError::new(
            "StorageUnavailable",
            format!("cannot inspect conversation export output {path:?}: {error}"),
        )
        .into()),
    }
}

fn output_parent(path: &Path) -> &Path {
    path.parent()
        .filter(|parent| !parent.as_os_str().is_empty())
        .unwrap_or(Path::new("."))
}
