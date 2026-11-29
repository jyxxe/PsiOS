use serde::{Deserialize, Serialize};

pub const NODE_FLATPAK_CONTEXT_TOOL: &str = "node.flatpak_context";

#[derive(Clone, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(deny_unknown_fields)]
pub struct FlatpakContextQuery {
    pub reference: String,
    pub expected_commit: String,
}
