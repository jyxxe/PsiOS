use psios_api::{Client, ConversationExportRequest, MAX_LOCAL_CONVERSATION_MESSAGES};
use serde_json::{Value, json};
use std::{
    fs::File,
    io::{BufWriter, Error, ErrorKind, Write},
    path::Path,
};

pub(super) fn export(
    client: &Client,
    id: String,
    delegation_id: String,
    path: &Path,
) -> Result<Value, Box<dyn std::error::Error>> {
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
    let parent = path
        .parent()
        .filter(|path| !path.as_os_str().is_empty())
        .unwrap_or(Path::new("."));
    let directory = File::open(parent)?;
    let mut temporary = tempfile::Builder::new()
        .prefix(".psios-conversation-export-")
        .tempfile_in(parent)?;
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
    temporary
        .persist_noclobber(path)
        .map_err(|failure| failure.error)?;
    directory.sync_all()?;
    Ok(json!({"conversation_id": request.id, "message_count": expected, "output":path}))
}
