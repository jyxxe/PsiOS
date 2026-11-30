use psios_api::{
    ApiError, ApiResult, Client, DeviceInventoryCursor, DeviceInventoryQuery, FlatpakContextQuery,
    FlatpakRuntimeObservation, FlatpakScope, LocalReadTool, MAX_FLATPAK_RUNTIME_RESULT_BYTES,
    NODE_FLATPAK_CONTEXT_TOOL, NODE_FLATPAK_RUNTIME_TOOL, PciInventoryQuery, ResourceRef, id,
    parse,
};
use serde::{Deserialize, Serialize, de::DeserializeOwned};
use serde_json::{Value, json};
use std::{collections::BTreeMap, net::IpAddr, time::Duration};

const RESOLVER_RESULT_BYTES: usize = 8 * 1024;
const INVENTORY_RESULT_BYTES: usize = 16 * 1024;
const INVENTORY_PAGE_SIZE: u16 = 6;

#[derive(Deserialize, Serialize)]
struct NameServer {
    address: IpAddr,
    zone: Option<String>,
}

#[derive(Deserialize, Serialize)]
struct Resolver {
    nameservers: Vec<NameServer>,
    boot_id: String,
    observed_at: String,
}

#[derive(Deserialize, Serialize)]
struct PciDevice {
    address: String,
    parent_address: Option<String>,
    vendor_id: String,
    device_id: String,
    subsystem_vendor_id: String,
    subsystem_device_id: String,
    class_code: String,
    revision: String,
    driver: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    driver_module: Option<String>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct PciPageRequest {
    cursor: Option<DeviceInventoryCursor>,
    #[serde(default)]
    include_driver_module: bool,
}

#[derive(Deserialize, Serialize)]
struct UsbDevice {
    location: String,
    parent_location: Option<String>,
    bus_number: u16,
    device_address: u16,
    vendor_id: String,
    product_id: String,
    class_code: String,
    speed_mbps: Option<String>,
    authorized: bool,
}

#[derive(Deserialize, Serialize)]
struct InventoryPage<Device> {
    devices: Vec<Device>,
    next_cursor: Option<DeviceInventoryCursor>,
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
struct FlatpakPage {
    applications: Vec<FlatpakApplication>,
    scope: FlatpakScope,
    boot_id: String,
    mount_namespace_inode: String,
    observed_at: String,
    snapshot_digest: String,
    next_cursor: Option<DeviceInventoryCursor>,
}

#[derive(Deserialize, Serialize)]
struct StaticPermissions {
    context: BTreeMap<String, String>,
    session_bus_policy: BTreeMap<String, String>,
    system_bus_policy: BTreeMap<String, String>,
}

#[derive(Deserialize, Serialize)]
struct ContextObservation {
    reference: String,
    commit: String,
    scope: FlatpakScope,
    boot_id: String,
    mount_namespace_inode: String,
    observed_at: String,
    permissions: StaticPermissions,
}

#[derive(Clone, Copy)]
enum ObservationTool {
    Standard(LocalReadTool),
    ExactFlatpak(&'static str),
}

impl ObservationTool {
    fn name(self) -> &'static str {
        match self {
            Self::Standard(tool) => tool.name(),
            Self::ExactFlatpak(tool) => tool,
        }
    }
}

fn check_scope(
    client: &Client,
    delegation: &str,
    tool: ObservationTool,
    input: &Value,
) -> ApiResult<()> {
    let mut params = json!({"delegation_id":delegation,"tool":tool.name()});
    if matches!(tool, ObservationTool::ExactFlatpak(_)) {
        params["input"] = input.clone();
    }
    let response = client.call("Capability.CheckLocalReadTool", params)?;
    match response["allowed"].as_bool() {
        Some(true) => Ok(()),
        Some(false) => Err(ApiError::new(
            "PermissionDenied",
            "local observation delegation is unavailable",
        )
        .into()),
        None => Err(ApiError::new("RecoveryRequired", "invalid local observation scope").into()),
    }
}

fn read<T: DeserializeOwned>(
    client: &Client,
    delegation: &str,
    tool: ObservationTool,
    input: Value,
    limits: (usize, Duration),
    check: &impl Fn() -> ApiResult<()>,
) -> ApiResult<T> {
    let (maximum, wait) = limits;
    check_scope(client, delegation, tool, &input)?;
    check()?;
    let prepared = client.call(
        "Task.Prepare",
        json!({"tool":tool.name(),"input":input,"key":id("shell-observation"),"delegation_id":delegation}),
    )?;
    check()?;
    let submission = client.submit_prepared_while(prepared, || check().is_ok())?;
    let task = submission["task_id"].as_str().ok_or_else(|| {
        ApiError::new("RecoveryRequired", "invalid local observation Task receipt")
    })?;
    check()?;
    let settled = client.wait(task, wait)?;
    if settled["lifecycle"] != "Succeeded" || settled["outcome_knowledge"] != "Known" {
        return Err(super::task_failure(
            &settled,
            "local observation Task",
            "local observation Task did not complete",
            "ResultUnavailable",
        )
        .into());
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
    let bytes = client.artifact_bytes_checked(&reference, maximum, check)?;
    let report = serde_json::from_value(parse(&bytes)?)
        .map_err(|_| ApiError::new("RecoveryRequired", "invalid local observation result"))?;
    check()?;
    check_scope(client, delegation, tool, &input)?;
    Ok(report)
}

pub(super) fn resolver(
    client: &Client,
    delegation: &str,
    check: &impl Fn() -> ApiResult<()>,
) -> ApiResult<Value> {
    let report: Resolver = read(
        client,
        delegation,
        ObservationTool::Standard(LocalReadTool::NodeResolver),
        json!({}),
        (RESOLVER_RESULT_BYTES, Duration::from_secs(6)),
        check,
    )?;
    Ok(json!(report))
}

pub(super) fn pci(
    client: &Client,
    delegation: &str,
    page: PciPageRequest,
    check: &impl Fn() -> ApiResult<()>,
) -> ApiResult<Value> {
    let query = PciInventoryQuery {
        limit: Some(INVENTORY_PAGE_SIZE),
        cursor: page.cursor,
        include_driver_module: page.include_driver_module,
    };
    let report: InventoryPage<PciDevice> = read(
        client,
        delegation,
        ObservationTool::Standard(LocalReadTool::NodePci),
        json!(query),
        (INVENTORY_RESULT_BYTES, Duration::from_secs(6)),
        check,
    )?;
    Ok(json!(report))
}

pub(super) fn usb(
    client: &Client,
    delegation: &str,
    cursor: Option<DeviceInventoryCursor>,
    check: &impl Fn() -> ApiResult<()>,
) -> ApiResult<Value> {
    let query = DeviceInventoryQuery {
        limit: Some(INVENTORY_PAGE_SIZE),
        cursor,
    };
    let report: InventoryPage<UsbDevice> = read(
        client,
        delegation,
        ObservationTool::Standard(LocalReadTool::NodeUsb),
        json!(query),
        (INVENTORY_RESULT_BYTES, Duration::from_secs(6)),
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
    let report: FlatpakPage = read(
        client,
        delegation,
        ObservationTool::Standard(LocalReadTool::NodeFlatpakApplications),
        json!(query),
        (16 * 1024, Duration::from_secs(10)),
        check,
    )?;
    Ok(json!(report))
}

pub(super) fn flatpak_context(
    client: &Client,
    delegation: &str,
    query: FlatpakContextQuery,
    check: &impl Fn() -> ApiResult<()>,
) -> ApiResult<Value> {
    let report: ContextObservation = read(
        client,
        delegation,
        ObservationTool::ExactFlatpak(NODE_FLATPAK_CONTEXT_TOOL),
        json!(query),
        (32 * 1024, Duration::from_secs(8)),
        check,
    )?;
    if report.reference != query.reference || report.commit != query.expected_commit {
        return Err(ApiError::new(
            "RecoveryRequired",
            "the Flatpak permission report has a different deployment",
        )
        .into());
    }
    Ok(json!(report))
}

pub(super) fn flatpak_runtime(
    client: &Client,
    delegation: &str,
    query: FlatpakContextQuery,
    check: &impl Fn() -> ApiResult<()>,
) -> ApiResult<Value> {
    let report: FlatpakRuntimeObservation = read(
        client,
        delegation,
        ObservationTool::ExactFlatpak(NODE_FLATPAK_RUNTIME_TOOL),
        json!(query),
        (MAX_FLATPAK_RUNTIME_RESULT_BYTES, Duration::from_secs(8)),
        check,
    )?;
    report.check_application(&query)?;
    Ok(json!(report))
}
