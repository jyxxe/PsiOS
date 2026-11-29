use crate::{ApiResult, Client, invalid};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};

pub const MAX_LOCAL_CONVERSATION_MESSAGES: u64 = 1024;

#[derive(Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct ConversationExportCursor {
    pub through: String,
    pub position: String,
}

#[derive(Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct ConversationExportRequest {
    pub id: String,
    pub delegation_id: String,
    pub cursor: Option<ConversationExportCursor>,
    pub limit: Option<u16>,
}

#[derive(Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct ConversationExportPage {
    pub id: String,
    pub message_count: u64,
    pub items: Vec<Value>,
    pub next_cursor: Option<ConversationExportCursor>,
}

impl Client {
    pub fn conversation_export_page(
        &self,
        request: &ConversationExportRequest,
    ) -> ApiResult<ConversationExportPage> {
        let value = self.call("Conversation.Export", json!(request))?;
        serde_json::from_value(value).map_err(|_| invalid("invalid conversation export response"))
    }
}
