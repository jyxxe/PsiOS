use psios_api::{
    ApiError, ApiResult, Client, DeviceInventoryCursor, DeviceInventoryQuery, LocalReadTool,
    ResourceRef, id, parse,
};
use serde::{Deserialize, Serialize, de::DeserializeOwned};
use serde_json::{Value, json};
use std::{net::IpAddr, time::Duration};

#[derive(Deserialize, Serialize)]
struct NameServer {
    address: IpAddr,
    zone: Option<String>,
}

#[derive(Deserialize, Serialize)]
struct ResolverObservation {
    nameservers: Vec<NameServer>,
    boot_id: String,
    observed_at: String,
}

#[derive(Deserialize, Serialize)]
struct FlatpakApplication {
    reference: String,
    origin: Option<String>,
    commit: String,
}

#[derive(Deserialize, Serialize)]
enum FlatpakScope {
    System,
}

#[derive(Deserialize, Serialize)]
struct FlatpakPage {
    applications: Vec<FlatpakApplication>,
    scope: FlatpakScope,
    boot_id: String,
    mount_namespace_inode: String,
    observed_at: String,
    snapshot_digest: String,
    next_cursor: Option<DeviceInventoryCursor>,
}

fn check_scope(client: &Client, delegation: &str, tool: LocalReadTool) -> ApiResult<()> {
    let response = client.call(
        "Capability.CheckLocalReadTool",
        json!({"delegation_id":delegation,"tool":tool}),
    )?;
    match response["allowed"].as_bool() {
        Some(true) => Ok(()),
        Some(false) => Err(ApiError::new(
            "PermissionDenied",
            "local observation delegation is unavailable",
        )
        .into()),
        None => Err(ApiError::new(
            "RecoveryRequired",
            "invalid local observation scope response",
        )
        .into()),
    }
}

fn observe<T: DeserializeOwned>(
    client: &Client,
    delegation: &str,
    tool: LocalReadTool,
    input: Value,
    limits: (usize, Duration),
    check: &impl Fn() -> ApiResult<()>,
) -> ApiResult<T> {
    let (max_bytes, wait) = limits;
    check_scope(client, delegation, tool)?;
    check()?;
    let prepared = client.call(
        "Task.Prepare",
        json!({"tool":tool.name(),"input":input,
               "key":id("shell-observation"),"delegation_id":delegation}),
    )?;
    check()?;
    let submission = client.submit_prepared_while(prepared, || check().is_ok())?;
    let task = submission["task_id"].as_str().ok_or_else(|| {
        ApiError::new("RecoveryRequired", "invalid local observation Task receipt")
    })?;
    check()?;
    let settled = client.wait(task, wait)?;
    if settled["lifecycle"] != "Succeeded" || settled["outcome_knowledge"] != "Known" {
        let code = settled["conditions"][0]["type"]
            .as_str()
            .unwrap_or("ResultUnavailable");
        return Err(ApiError::new(code, "local observation Task did not complete").into());
    }
    let Some([reference]) = settled["result"]["artifact_refs"]
        .as_array()
        .map(Vec::as_slice)
    else {
        return Err(ApiError::new(
            "RecoveryRequired",
            "invalid local observation artifact reference",
        )
        .into());
    };
    let reference: ResourceRef = serde_json::from_value(reference.clone()).map_err(|_| {
        ApiError::new(
            "RecoveryRequired",
            "invalid local observation artifact reference",
        )
    })?;
    let bytes = client.artifact_bytes_checked(&reference, max_bytes, check)?;
    let report = serde_json::from_value(parse(&bytes)?)
        .map_err(|_| ApiError::new("RecoveryRequired", "invalid local observation report"))?;
    check()?;
    check_scope(client, delegation, tool)?;
    Ok(report)
}

pub(super) fn resolver(
    client: &Client,
    delegation: &str,
    check: &impl Fn() -> ApiResult<()>,
) -> ApiResult<Value> {
    let report: ResolverObservation = observe(
        client,
        delegation,
        LocalReadTool::NodeResolver,
        json!({}),
        (8 * 1024, Duration::from_secs(6)),
        check,
    )?;
    Ok(json!(report))
}

pub(super) fn flatpak(
    client: &Client,
    delegation: &str,
    mut query: DeviceInventoryQuery,
    check: &impl Fn() -> ApiResult<()>,
) -> ApiResult<Value> {
    query.limit.get_or_insert(16);
    let report: FlatpakPage = observe(
        client,
        delegation,
        LocalReadTool::NodeFlatpakApplications,
        json!(query),
        (16 * 1024, Duration::from_secs(10)),
        check,
    )?;
    Ok(json!(report))
}
