use crate::{ApiError, ApiResult, Client, ResourceRef, parse};
use serde::{Deserialize, Serialize};
use serde_json::json;
use std::time::Duration;

pub const NODE_FLATPAK_CONTEXT_TOOL: &str = "node.flatpak_context";
pub const NODE_FLATPAK_RUNTIME_TOOL: &str = "node.flatpak_runtime";

#[derive(Clone, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(deny_unknown_fields)]
pub struct FlatpakContextQuery {
    pub reference: String,
    pub expected_commit: String,
}

pub const MAX_FLATPAK_RUNTIME_RESULT_BYTES: usize = 4 * 1024;

#[derive(Clone, Copy, Debug, Deserialize, Eq, PartialEq, Serialize)]
pub enum FlatpakScope {
    System,
}

#[derive(Clone, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(deny_unknown_fields)]
pub struct FlatpakDeploymentRevision {
    pub reference: String,
    pub commit: String,
}

#[derive(Clone, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(deny_unknown_fields)]
pub struct FlatpakRuntimeObservation {
    pub scope: FlatpakScope,
    pub application: FlatpakDeploymentRevision,
    pub runtime: FlatpakDeploymentRevision,
    pub boot_id: String,
    pub mount_namespace_inode: String,
    pub observed_at: String,
}

impl FlatpakRuntimeObservation {
    pub fn check_application(&self, query: &FlatpakContextQuery) -> ApiResult<()> {
        if self.application.reference != query.reference
            || self.application.commit != query.expected_commit
        {
            return Err(ApiError::new(
                "RecoveryRequired",
                "the Flatpak runtime report has a different application deployment",
            )
            .into());
        }
        Ok(())
    }
}

#[derive(Clone, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(deny_unknown_fields)]
pub struct FlatpakRuntimeTaskResult {
    pub task_id: String,
    pub artifact: ResourceRef,
    pub observation: FlatpakRuntimeObservation,
}

impl Client {
    /// Observe one system deployment using an explicit Node delegation and a durable Task key.
    pub fn observe_flatpak_runtime(
        &self,
        query: &FlatpakContextQuery,
        key: &str,
        delegation: &str,
    ) -> ApiResult<FlatpakRuntimeTaskResult> {
        let input = json!(query);
        let check_scope = || -> ApiResult<()> {
            let result = self.call(
                "Capability.CheckLocalReadTool",
                json!({
                    "tool":NODE_FLATPAK_RUNTIME_TOOL, "delegation_id":delegation, "input":input,
                }),
            )?;
            match result["allowed"].as_bool() {
                Some(true) => Ok(()),
                Some(false) => Err(ApiError::new(
                    "PermissionDenied",
                    "Flatpak runtime delegation is unavailable",
                )
                .into()),
                None => Err(ApiError::new(
                    "RecoveryRequired",
                    "invalid Flatpak runtime scope response",
                )
                .into()),
            }
        };
        check_scope()?;
        let submission = self.submit(NODE_FLATPAK_RUNTIME_TOOL, input.clone(), key, delegation)?;
        let task = submission["task_id"].as_str().ok_or_else(|| {
            ApiError::new("RecoveryRequired", "invalid Flatpak runtime Task receipt")
        })?;
        let settled = self.wait(task, Duration::from_secs(8))?;
        if settled["lifecycle"] != "Succeeded" || settled["outcome_knowledge"] != "Known" {
            let code = settled["conditions"][0]["type"]
                .as_str()
                .unwrap_or("ResultUnavailable");
            return Err(ApiError::new(code, "Flatpak runtime observation did not complete").into());
        }
        let invalid_artifact = || {
            ApiError::new(
                "RecoveryRequired",
                "invalid Flatpak runtime artifact reference",
            )
        };
        let Some([reference]) = settled["result"]["artifact_refs"]
            .as_array()
            .map(Vec::as_slice)
        else {
            return Err(invalid_artifact().into());
        };
        let artifact = serde_json::from_value(reference.clone()).map_err(|_| invalid_artifact())?;
        let bytes =
            self.artifact_bytes_checked(&artifact, MAX_FLATPAK_RUNTIME_RESULT_BYTES, check_scope)?;
        let observation: FlatpakRuntimeObservation = serde_json::from_value(parse(&bytes)?)
            .map_err(|_| {
                ApiError::new("RecoveryRequired", "invalid Flatpak runtime observation")
            })?;
        observation.check_application(query)?;
        check_scope()?;
        Ok(FlatpakRuntimeTaskResult {
            task_id: task.to_owned(),
            artifact,
            observation,
        })
    }
}
