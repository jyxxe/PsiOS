use crate::*;
use base64::{Engine, engine::general_purpose::STANDARD};
use serde_json::{Value, json};
use std::{
    io::{self, Read, Write},
    os::unix::net::UnixStream,
    path::{Path, PathBuf},
    time::{Duration, Instant},
};
use zeroize::Zeroizing;

const RPC_IO_TIMEOUT: Duration = Duration::from_secs(15);

/// Four-byte big-endian length followed by exactly one UTF-8 JSON document.
pub fn read_frame(r: &mut impl Read) -> ApiResult<Vec<u8>> {
    let mut header = [0; 4];
    r.read_exact(&mut header)
        .map_err(|e| invalid(format!("incomplete frame header: {e}")))?;
    let len = u32::from_be_bytes(header) as usize;
    if len == 0 || len > MAX_FRAME {
        return Err(invalid("frame outside size limit"));
    }
    let mut body = vec![0; len];
    r.read_exact(&mut body)
        .map_err(|e| invalid(format!("incomplete frame: {e}")))?;
    Ok(body)
}
pub fn write_frame(w: &mut impl Write, body: &[u8]) -> ApiResult<()> {
    if body.is_empty() || body.len() > MAX_FRAME {
        return Err(invalid("frame outside size limit"));
    }
    w.write_all(&(body.len() as u32).to_be_bytes())
        .and_then(|_| w.write_all(body))
        .map_err(|e| {
            ApiError::new("DependencyUnavailable", format!("socket write failed: {e}")).into()
        })
}

pub struct Client {
    socket: PathBuf,
    token: String,
    service_uid: u32,
    fail_fast_connect: bool,
}

#[derive(Clone, Copy)]
struct WaitBudget {
    started: Instant,
    timeout: Duration,
}

impl WaitBudget {
    fn remaining(self) -> Duration {
        self.timeout.saturating_sub(self.started.elapsed())
    }

    fn io_timeout(self) -> io::Result<Duration> {
        let remaining = self.remaining();
        if remaining.is_zero() {
            return Err(io::ErrorKind::TimedOut.into());
        }
        Ok(remaining.min(RPC_IO_TIMEOUT))
    }
}

// Set the remaining budget before every I/O operation, including each read of
// a fragmented frame. Plain RPCs keep the socket's original I/O timeout.
struct RpcStream {
    socket: UnixStream,
    budget: Option<WaitBudget>,
}

impl Read for RpcStream {
    fn read(&mut self, buffer: &mut [u8]) -> io::Result<usize> {
        if let Some(budget) = self.budget {
            self.socket.set_read_timeout(Some(budget.io_timeout()?))?;
        }
        self.socket.read(buffer)
    }
}

impl Write for RpcStream {
    fn write(&mut self, buffer: &[u8]) -> io::Result<usize> {
        if let Some(budget) = self.budget {
            self.socket.set_write_timeout(Some(budget.io_timeout()?))?;
        }
        self.socket.write(buffer)
    }

    fn flush(&mut self) -> io::Result<()> {
        self.socket.flush()
    }
}

/// States at which a completion wait returns control to the task operator.
pub fn task_wait_ready(task: &Value) -> bool {
    matches!(
        task["lifecycle"].as_str(),
        Some("Succeeded" | "Failed" | "Cancelled" | "Paused" | "WaitingApproval" | "WaitingInput")
    )
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct ArtifactChunk {
    offset: usize,
    total_bytes: usize,
    next_offset: Option<usize>,
    data_base64: String,
}

/// The exact artifact content required from an already admitted Task.
#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct TaskOutputRequirement {
    pub task_id: String,
    pub digest: String,
}

/// Detached Ed25519 signature for a local OCI declaration.
#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct OciPublisherSignature {
    pub key_ref: ResourceRef,
    pub signature_base64: String,
}

#[derive(Clone, Copy, Debug, Deserialize, Serialize, PartialEq, Eq)]
pub enum ArtifactPublisherKeyLifecycle {
    Active,
    Revoked,
}

#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct ArtifactPublisherKeyRegistration {
    pub reference: ResourceRef,
    pub lifecycle: ArtifactPublisherKeyLifecycle,
    pub fingerprint: String,
}

/// Capture one exact image from the identified local Docker Engine.
#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct OciImageCaptureRequest {
    pub image_id: String,
    pub expected_engine_id: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub max_archive_bytes: Option<u32>,
}

/// Restore one retained, signed release image into the identified local Docker Engine.
#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct OciReleaseImageRestoreRequest {
    pub application_ref: ResourceRef,
    pub release_ref: ResourceRef,
    pub image_archive_ref: ResourceRef,
    pub publisher_key_ref: ResourceRef,
    pub expected_engine_id: String,
}

/// Continue removal of the original OCI container after independent exit evidence.
#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct OciStopContinuationRequest {
    pub application_ref: ResourceRef,
    pub operation_ref: ResourceRef,
    pub evidence_ref: ResourceRef,
}

impl Client {
    pub fn new(socket: impl AsRef<Path>, token: impl Into<String>) -> Self {
        Self {
            socket: socket.as_ref().into(),
            token: token.into(),
            service_uid: rustix::process::geteuid().as_raw(),
            fail_fast_connect: false,
        }
    }
    /// Pin the daemon UID when the SDK runs under a separate agent account.
    pub fn with_service_uid(mut self, uid: u32) -> Self {
        self.service_uid = uid;
        self
    }

    /// Return promptly when the local listener cannot accept another connection.
    pub fn with_fail_fast_connect(mut self) -> Self {
        self.fail_fast_connect = true;
        self
    }

    fn connect(&self, budget: Option<WaitBudget>) -> io::Result<UnixStream> {
        if budget.is_none() && !self.fail_fast_connect {
            return UnixStream::connect(&self.socket);
        }
        use rustix::io::Errno;
        use rustix::net::{
            AddressFamily, SocketAddrUnix, SocketFlags, SocketType, connect, socket_with,
        };
        let address = SocketAddrUnix::new(self.socket.as_path())?;
        loop {
            if let Some(budget) = budget {
                budget.io_timeout()?;
            }
            let socket = socket_with(
                AddressFamily::UNIX,
                SocketType::STREAM,
                SocketFlags::CLOEXEC | SocketFlags::NONBLOCK,
                None,
            )?;
            if let Err(error) = connect(&socket, &address) {
                // A full Linux Unix-socket listen queue returns EAGAIN on
                // nonblocking connect. Bound any retries by the caller's wait.
                if let Some(budget) = budget
                    && error == Errno::AGAIN
                    && !self.fail_fast_connect
                {
                    std::thread::sleep(budget.io_timeout()?.min(Duration::from_millis(10)));
                    continue;
                }
                return Err(error.into());
            }
            let stream = UnixStream::from(socket);
            stream.set_nonblocking(false)?;
            return Ok(stream);
        }
    }

    /// List a fixed snapshot and obtain its matching change cursor.
    pub fn block_device(&self, id: &str) -> ApiResult<Value> {
        self.call("BlockDevice.Get", json!({"id": id}))
    }

    pub fn retire_block_device(&self, id: &str, expected_revision: &str) -> ApiResult<Value> {
        self.call(
            "BlockDevice.Retire",
            json!({
                "id": id, "expected_resource_version": expected_revision,
            }),
        )
    }

    pub fn resource_snapshot(
        &self,
        kind: Option<&str>,
        id: Option<&str>,
        cursor: Option<&str>,
        limit: Option<u32>,
    ) -> ApiResult<Value> {
        let mut params = json!({"kind":kind.unwrap_or_default(),"cursor":cursor,"limit":limit});
        if let Some(id) = id {
            params["id"] = json!(id);
        }
        self.call("Resource.List", params)
    }

    /// Read changes in a snapshot's scope, optionally waiting for the next revision.
    pub fn watch_resources(
        &self,
        cursor: &str,
        limit: Option<u32>,
        timeout_ms: Option<u64>,
    ) -> ApiResult<Value> {
        let mut params = json!({"cursor":cursor,"limit":limit});
        if let Some(timeout_ms) = timeout_ms {
            params["timeout_ms"] = json!(timeout_ms);
        }
        match self.call("Resource.Watch", params.clone()) {
            Err(error) if error.code == "UnsupportedCapability" => self.call(
                if timeout_ms.is_some() {
                    "Event.Wait"
                } else {
                    "Event.Poll"
                },
                params,
            ),
            result => result,
        }
    }

    /// Read this principal's confirmed event offset and its revision.
    pub fn event_offset(&self, consumer: &str) -> ApiResult<Value> {
        self.call(
            "Event.Offset",
            json!({"id":consumer,"include_revision":true}),
        )
    }

    /// Confirm a processed watch position against the prior confirmed cursor.
    pub fn acknowledge_events(
        &self,
        consumer: &str,
        cursor: &str,
        previous: Option<&str>,
    ) -> ApiResult<Value> {
        self.call(
            "Event.Ack",
            json!({"consumer":consumer,"cursor":cursor,"previous":previous}),
        )
    }

    /// Advance an existing watch checkpoint against its exact prior cursor and revision.
    /// Retry the same request after a lost reply to recover its current successor.
    pub fn acknowledge_events_checked(
        &self,
        consumer: &str,
        cursor: &str,
        previous: &str,
        expected_revision: &str,
    ) -> ApiResult<Value> {
        self.call(
            "Event.Ack",
            json!({"consumer":consumer,"cursor":cursor,"previous":previous,
                   "expected_revision":expected_revision}),
        )
    }

    /// List confirmed consumer revisions for maintenance.
    pub fn event_offsets(
        &self,
        owner: Option<&str>,
        after: Option<&str>,
        limit: Option<u32>,
    ) -> ApiResult<Value> {
        self.call(
            "Event.OffsetList",
            json!({"owner":owner,"after":after,"limit":limit}),
        )
    }

    /// Remove exactly the confirmed revision returned by the authority.
    pub fn delete_event_offset(
        &self,
        consumer: &str,
        expected_revision: &str,
        owner: Option<&str>,
    ) -> ApiResult<Value> {
        self.call(
            "Event.OffsetDelete",
            json!({"consumer":consumer,"expected_revision":expected_revision,"owner":owner}),
        )
    }

    /// Report the submitting principal's open Task count and admission limit.
    pub fn task_admission(&self) -> ApiResult<Value> {
        self.call("Task.Admission", json!({}))
    }

    pub fn task_admission_with_preparations(&self) -> ApiResult<Value> {
        self.call("Task.Admission", json!({"include_preparations":true}))
    }

    /// Read the enrolled revision of a locally managed network link.
    pub fn network_link(&self, id: &str) -> ApiResult<Value> {
        self.call("NetworkLink.Get", json!({"id": id}))
    }

    /// Request the local confirmation challenge for an exact trial revision.
    pub fn network_trial_confirmation(&self, id: &str, revision: &str) -> ApiResult<Value> {
        self.call(
            "NetworkTrial.Confirmation",
            json!({"id":id,"expected_resource_version":revision}),
        )
    }

    /// Confirm the exact observed trial using its one-use local challenge.
    pub fn confirm_network_trial(
        &self,
        id: &str,
        revision: &str,
        confirmation_token: &str,
    ) -> ApiResult<Value> {
        self.call(
            "NetworkTrial.Confirm",
            json!({"id":id,"expected_resource_version":revision,"confirmation_token":confirmation_token}),
        )
    }

    /// Request immediate rollback of this exact active network trial as the local owner.
    pub fn rollback_network_trial(&self, id: &str, revision: &str) -> ApiResult<Value> {
        self.call(
            "NetworkTrial.Rollback",
            json!({"id":id,"expected_resource_version":revision}),
        )
    }

    /// Hand execution to a model previously allowed by the originating Session.
    pub fn use_session_fallback(
        &self,
        session: &str,
        expected_version: &str,
        model: &ResourceRef,
    ) -> ApiResult<Value> {
        self.call(
            "Session.UseFallback",
            json!({"id":session,"expected_resource_version":expected_version,"model_ref":model}),
        )
    }

    /// Read result status and exact artifact references for an authorized Task.
    pub fn task_results(&self, task: &str) -> ApiResult<Value> {
        self.call("Task.Results", json!({"id": task}))
    }

    /// Retrieve and verify an immutable JSON artifact, with a caller-supplied byte limit.
    pub fn artifact_bytes(&self, reference: &ResourceRef, max_bytes: usize) -> ApiResult<Vec<u8>> {
        self.artifact_bytes_checked(reference, max_bytes, || Ok(()))
    }

    /// Check that the consumer still wants the result before requesting each chunk.
    pub fn artifact_bytes_checked(
        &self,
        reference: &ResourceRef,
        max_bytes: usize,
        mut check: impl FnMut() -> ApiResult<()>,
    ) -> ApiResult<Vec<u8>> {
        let mut bytes = Vec::new();
        let mut total = None;
        let invalid_page = || ApiError::new("RecoveryRequired", "invalid artifact chunk sequence");
        loop {
            check()?;
            let offset = bytes.len();
            let result = self.call(
                "Artifact.ReadChunk",
                json!({"reference":reference,"offset":offset,"length":MAX_ARTIFACT_CHUNK}),
            )?;
            let page: ArtifactChunk = serde_json::from_value(result).map_err(|_| invalid_page())?;
            if page.total_bytes > max_bytes {
                return Err(ApiError::new(
                    "QuotaExceeded",
                    format!(
                        "artifact {} is {} bytes, over the {max_bytes}-byte client limit",
                        reference.resource_id, page.total_bytes
                    ),
                )
                .into());
            }
            let data = STANDARD
                .decode(page.data_base64)
                .map_err(|_| invalid_page())?;
            let end = offset + data.len();
            if page.offset != offset
                || *total.get_or_insert(page.total_bytes) != page.total_bytes
                || offset >= page.total_bytes
                || data.len() != (page.total_bytes - offset).min(MAX_ARTIFACT_CHUNK)
                || page.next_offset != (end < page.total_bytes).then_some(end)
            {
                return Err(invalid_page().into());
            }
            bytes.extend(data);
            if page.next_offset.is_none() {
                break;
            }
        }
        if sha256(&bytes) != reference.digest {
            return Err(
                ApiError::new("RecoveryRequired", "artifact content digest mismatch").into(),
            );
        }
        Ok(bytes)
    }
    pub fn call(&self, method: &str, params: Value) -> ApiResult<Value> {
        self.call_params(method, params)
    }

    pub(crate) fn call_params<T: Serialize>(&self, method: &str, params: T) -> ApiResult<Value> {
        self.call_params_with_budget(method, params, None)
    }

    fn call_params_with_budget<T: Serialize>(
        &self,
        method: &str,
        params: T,
        budget: Option<WaitBudget>,
    ) -> ApiResult<Value> {
        let req = self.request(method, params);
        let socket = self.connect(budget).map_err(|e| {
            ApiError::new(
                "DependencyUnavailable",
                format!("cannot connect to psiosd at {:?}: {e}", self.socket),
            )
        })?;
        let peer = rustix::net::sockopt::socket_peercred(&socket).map_err(|e| {
            invalid(format!(
                "socket peer credentials unavailable for {:?}: {e}",
                self.socket
            ))
        })?;
        if peer.uid.as_raw() != self.service_uid {
            return Err(ApiError::new(
                "AuthenticationRequired",
                format!(
                    "system authority UID mismatch at {:?}: expected {}, got {}",
                    self.socket,
                    self.service_uid,
                    peer.uid.as_raw()
                ),
            )
            .into());
        }
        let timeout = Some(RPC_IO_TIMEOUT);
        socket
            .set_read_timeout(timeout)
            .and_then(|_| socket.set_write_timeout(timeout))
            .map_err(|e| {
                invalid(format!(
                    "socket timeout configuration failed for {:?}: {e}",
                    self.socket
                ))
            })?;
        let mut stream = RpcStream { socket, budget };
        let mut serialized = Zeroizing::new(Vec::new());
        serde_json::to_writer(&mut *serialized, &req).map_err(|_| invalid("request encoding"))?;
        write_frame(&mut stream, &serialized)?;
        drop(serialized);
        let bytes = read_frame(&mut stream).map_err(|e| {
            ApiError::new(
                "DependencyUnavailable",
                format!("incomplete authority response from {:?}: {e}", self.socket),
            )
        })?;
        Self::response(&req, &bytes)
    }

    fn request<T>(&self, method: &str, params: T) -> Request<T> {
        Request {
            schema_version: VERSION.into(),
            request_id: id("request"),
            method: method.into(),
            token: self.token.clone(),
            params,
        }
    }

    fn response<T>(request: &Request<T>, bytes: &[u8]) -> ApiResult<Value> {
        let response = parse(bytes)?;
        if response["request_id"] != request.request_id {
            return Err(invalid("response correlation mismatch"));
        }
        if let Some(e) = response.get("error") {
            contract("error", e)?;
            let e: ApiError =
                serde_json::from_value(e.clone()).map_err(|_| invalid("invalid error response"))?;
            return Err(Box::new(e));
        }
        response
            .get("result")
            .cloned()
            .ok_or_else(|| invalid("missing result"))
    }

    #[cfg(feature = "local-inference")]
    pub(crate) async fn call_local(
        &self,
        method: &str,
        params: Value,
        timeout: Duration,
    ) -> ApiResult<Value> {
        use tokio::{
            io::{AsyncReadExt, AsyncWriteExt},
            net::UnixStream,
        };
        let socket = &self.socket;
        let connect_failed = |e: std::io::Error| {
            ApiError::new(
                "DependencyUnavailable",
                format!("cannot connect to psiosd at {socket:?}: {e}"),
            )
        };
        let write_failed = |e: std::io::Error| {
            ApiError::new(
                "DependencyUnavailable",
                format!("cannot send request to psiosd at {socket:?}: {e}"),
            )
        };
        let response_failed = |reason: String| {
            ApiError::new(
                "DependencyUnavailable",
                format!("incomplete authority response from {socket:?}: {reason}"),
            )
        };
        let request = self.request(method, params);
        let bytes = serde_json::to_vec(&request).map_err(|_| invalid("request encoding"))?;
        if bytes.is_empty() || bytes.len() > MAX_FRAME {
            return Err(invalid("frame outside size limit"));
        }
        tokio::time::timeout(timeout, async {
            let mut stream = UnixStream::connect(socket).await.map_err(connect_failed)?;
            let peer = stream.peer_cred().map_err(|e| {
                invalid(format!(
                    "socket peer credentials unavailable for {socket:?}: {e}"
                ))
            })?;
            if peer.uid() != self.service_uid {
                return Err(ApiError::new(
                    "AuthenticationRequired",
                    format!(
                        "system authority UID mismatch at {socket:?}: expected {}, got {}",
                        self.service_uid,
                        peer.uid()
                    ),
                )
                .into());
            }
            stream
                .write_u32(bytes.len() as u32)
                .await
                .map_err(write_failed)?;
            stream.write_all(&bytes).await.map_err(write_failed)?;
            let len = stream
                .read_u32()
                .await
                .map_err(|e| response_failed(format!("response header read failed: {e}")))?
                as usize;
            if len == 0 || len > MAX_FRAME {
                return Err(invalid("frame outside size limit"));
            }
            let mut response = vec![0; len];
            stream
                .read_exact(&mut response)
                .await
                .map_err(|e| response_failed(format!("response body read failed: {e}")))?;
            Self::response(&request, &response)
        })
        .await
        .map_err(|_| {
            ApiError::new(
                "DependencyUnavailable",
                format!("psiosd at {socket:?} did not respond within {timeout:?}"),
            )
        })?
    }
    /// Read a fixed application release history page. Reuse the next cursor for continuation.
    pub fn application_releases(
        &self,
        application_id: &str,
        cursor: Option<&str>,
        limit: Option<u32>,
    ) -> ApiResult<Value> {
        self.call(
            "Application.ListReleases",
            json!({"application_id":application_id,"cursor":cursor,"limit":limit}),
        )
    }

    /// Register raw Ed25519 public key bytes encoded as standard Base64 for a publisher principal.
    pub fn register_artifact_publisher_key(
        &self,
        principal_id: &str,
        public_key_base64: &str,
    ) -> ApiResult<ArtifactPublisherKeyRegistration> {
        let result = self.call(
            "Artifact.PublisherKey.Register",
            json!({"principal_id":principal_id,"public_key_base64":public_key_base64}),
        )?;
        serde_json::from_value(result)
            .map_err(|_| invalid("invalid artifact publisher key registration response"))
    }

    /// Revoke the current revision of a local publisher key.
    pub fn revoke_artifact_publisher_key(
        &self,
        id: &str,
        expected_resource_version: &str,
        reason: &str,
    ) -> ApiResult<ResourceRef> {
        let result = self.call(
            "Artifact.PublisherKey.Revoke",
            json!({"id":id,"expected_resource_version":expected_resource_version,"reason":reason}),
        )?;
        serde_json::from_value(result)
            .map_err(|_| invalid("invalid artifact publisher key revocation response"))
    }

    /// Prepare an approval-bound local OCI installation from an exact declaration.
    pub fn prepare_artifact_install(
        &self,
        artifact: &ResourceRef,
        key: &str,
        delegation_id: &str,
        deadline_at: Option<&str>,
        signature: Option<&OciPublisherSignature>,
    ) -> ApiResult<Value> {
        let mut params = json!({
            "reference":artifact,"key":key,"delegation_id":delegation_id,"deadline_at":deadline_at,
        });
        if let Some(signature) = signature {
            params["signature"] = json!(signature);
        }
        self.call("Application.PrepareArtifactInstall", params)
    }

    /// Prepare an approval-bound local OCI release for an exact application revision.
    pub fn prepare_artifact_release(
        &self,
        application: &ResourceRef,
        artifact: &ResourceRef,
        key: &str,
        delegation_id: &str,
        deadline_at: Option<&str>,
    ) -> ApiResult<Value> {
        self.prepare_artifact_release_with_signature(
            application,
            artifact,
            key,
            delegation_id,
            deadline_at,
            None,
        )
    }

    /// Prepare a release from a declaration with optional detached publisher evidence.
    pub fn prepare_artifact_release_with_signature(
        &self,
        application: &ResourceRef,
        artifact: &ResourceRef,
        key: &str,
        delegation_id: &str,
        deadline_at: Option<&str>,
        signature: Option<&OciPublisherSignature>,
    ) -> ApiResult<Value> {
        let mut params = json!({
            "target":{"id":application.resource_id,"expected_resource_version":application.version},
            "reference":artifact,"key":key,"delegation_id":delegation_id,"deadline_at":deadline_at,
        });
        if let Some(signature) = signature {
            params["signature"] = json!(signature);
        }
        self.call("Application.PrepareArtifactRelease", params)
    }

    /// Prepare a capture request for separate Task submission and owner approval.
    pub fn prepare_oci_image_capture(
        &self,
        capture: &OciImageCaptureRequest,
        key: &str,
        delegation_id: &str,
        deadline_at: Option<&str>,
    ) -> ApiResult<Value> {
        self.call(
            "Task.Prepare",
            json!({"tool":"application.capture_oci_image","key":key,
                "delegation_id":delegation_id,"deadline_at":deadline_at,"input":capture}),
        )
    }

    /// Prepare a restore request for separate Task submission and owner approval.
    pub fn prepare_release_image_restore(
        &self,
        restore: &OciReleaseImageRestoreRequest,
        key: &str,
        delegation_id: &str,
        deadline_at: Option<&str>,
    ) -> ApiResult<Value> {
        let application = &restore.application_ref;
        self.call(
            "Task.Prepare",
            json!({"tool":"application.restore_release_image","key":key,
                "delegation_id":delegation_id,"deadline_at":deadline_at,"input":{
                    "target":{"id":application.resource_id,"expected_resource_version":application.version},
                    "release_ref":restore.release_ref,"image_archive_ref":restore.image_archive_ref,
                    "publisher_key_ref":restore.publisher_key_ref,"expected_engine_id":restore.expected_engine_id,
                }}),
        )
    }

    /// Prepare a read-only inspection of the original unresolved restore operation.
    pub fn prepare_release_image_restore_inspection(
        &self,
        operation: &ResourceRef,
        key: &str,
        delegation_id: &str,
        deadline_at: Option<&str>,
    ) -> ApiResult<Value> {
        self.call(
            "Task.Prepare",
            json!({"tool":"application.inspect_release_image_restore","key":key,
                "delegation_id":delegation_id,"deadline_at":deadline_at,
                "input":{"id":operation.resource_id,"expected_resource_version":operation.version}}),
        )
    }

    /// Prepare a detached local volume clone for separate submission and approval.
    pub fn prepare_volume_clone(
        &self,
        source: &ResourceRef,
        name: &str,
        key: &str,
        delegation_id: &str,
        deadline_at: Option<&str>,
    ) -> ApiResult<Value> {
        self.call(
            "Task.Prepare",
            json!({"tool":"volume.clone","key":key,"delegation_id":delegation_id,
            "deadline_at":deadline_at,"input":{
                "target":{"id":source.resource_id,"expected_resource_version":source.version},
                "name":name,
            }}),
        )
    }

    /// Prepare removal for separate Task submission and approval.
    pub fn prepare_oci_stop_continuation(
        &self,
        request: &OciStopContinuationRequest,
        key: &str,
        delegation_id: &str,
        deadline_at: Option<&str>,
    ) -> ApiResult<Value> {
        let application = &request.application_ref;
        self.call(
            "Task.Prepare",
            json!({"tool":"application.continue_stop","key":key,
                "delegation_id":delegation_id,"deadline_at":deadline_at,"input":{
                    "target":{"id":application.resource_id,"expected_resource_version":application.version},
                    "operation_ref":request.operation_ref,"evidence_ref":request.evidence_ref,
                }}),
        )
    }

    pub fn submit(
        &self,
        tool: &str,
        input: Value,
        key: &str,
        delegation: &str,
    ) -> ApiResult<Value> {
        self.submit_with_requirements(tool, input, key, delegation, &[])
    }

    /// Close an exact prepared request without cancelling an accepted Task.
    pub fn discard_task_preparation(&self, request: Value) -> ApiResult<Value> {
        self.call("Task.DiscardPreparation", request)
    }

    pub fn submit_with_requirements(
        &self,
        tool: &str,
        input: Value,
        key: &str,
        delegation: &str,
        requirements: &[TaskOutputRequirement],
    ) -> ApiResult<Value> {
        let mut prepare =
            json!({"tool": tool, "input": input, "key": key, "delegation_id": delegation});
        if !requirements.is_empty() {
            prepare["requires"] = json!(requirements);
        }
        let request = self.call("Task.Prepare", prepare)?;
        self.submit_prepared(request)
    }

    /// Admit an exact Task.Prepare envelope, consulting its original key if the response is lost.
    pub fn submit_prepared(&self, request: Value) -> ApiResult<Value> {
        self.submit_prepared_while(request, || true)
    }

    /// Check `may_send` before each submission send. A lost first response
    /// still triggers an original-key lookup and returns any accepted receipt.
    pub fn submit_prepared_while(
        &self,
        request: Value,
        may_send: impl Fn() -> bool,
    ) -> ApiResult<Value> {
        admit_prepared(request, may_send, |method, params| {
            self.call(method, params)
        })
    }
    /// Wait for a ready Task within a positive end-to-end budget. A zero
    /// duration checks the current snapshot once with the ordinary RPC timeout.
    pub fn wait(&self, task: &str, timeout: Duration) -> ApiResult<Value> {
        let deadline_reached = || -> Box<ApiError> {
            ApiError::new("DeadlineExceeded", "wait deadline reached").into()
        };
        if timeout.is_zero() {
            let snapshot = self.call("Task.Get", json!({"id": task}))?;
            return if task_wait_ready(&snapshot) {
                Ok(snapshot)
            } else {
                Err(deadline_reached())
            };
        }
        let budget = WaitBudget {
            started: Instant::now(),
            timeout,
        };
        let call = |method, params| {
            let reply = self.call_params_with_budget(method, params, Some(budget));
            if budget.remaining().is_zero() {
                return Err(deadline_reached());
            }
            reply
        };
        let mut legacy = false;
        loop {
            let left = budget.remaining();
            if left.is_zero() {
                return Err(deadline_reached());
            }
            let mut polled = legacy;
            let result = if polled {
                call("Task.Get", json!({"id": task}))?
            } else {
                let timeout_ms = left.as_millis().clamp(1, 10_000) as u64;
                match call("Task.Wait", json!({"id": task, "timeout_ms":timeout_ms})) {
                    Ok(result) => result,
                    Err(error)
                        if matches!(error.code.as_str(), "QueueFull" | "UnsupportedCapability") =>
                    {
                        legacy = error.code == "UnsupportedCapability";
                        polled = true;
                        call("Task.Get", json!({"id": task}))?
                    }
                    Err(error) => return Err(error),
                }
            };
            if task_wait_ready(&result) {
                return Ok(result);
            }
            if polled {
                std::thread::sleep(budget.remaining().min(Duration::from_millis(125)));
            }
        }
    }
}

fn admit_prepared(
    request: Value,
    may_send: impl Fn() -> bool,
    mut call: impl FnMut(&str, Value) -> ApiResult<Value>,
) -> ApiResult<Value> {
    let cancelled = || ApiError::new("Cancelled", "no further submission requested").into();
    if !may_send() {
        return Err(cancelled());
    }
    match call("Task.Submit", request.clone()) {
        Err(error) if error.code == "DependencyUnavailable" => {
            let state = call("Task.LookupSubmission", request.clone()).map_err(|_| {
                ApiError::new(
                    "OutcomeUnknown",
                    "submission lookup indeterminate; retain original key",
                )
            })?;
            match state["status"].as_str() {
                Some("Found") => {
                    let mut receipt = state["accepted"].clone();
                    receipt["deduplicated"] = json!(true);
                    Ok(receipt)
                }
                Some("AbsentWithinWindow") if may_send() => call("Task.Submit", request),
                Some("AbsentWithinWindow") => Err(cancelled()),
                Some("Expired") => Err(ApiError::new(
                    "IdempotencyKeyExpired",
                    "submission namespace expired",
                )
                .into()),
                _ => Err(ApiError::new("OutcomeUnknown", "submission lookup indeterminate").into()),
            }
        }
        result => result,
    }
}

/// Providers select a registered tool and structured input. psiosd owns execution and policy.
pub trait AgentProvider {
    fn propose(&self, status: &Value, capabilities: &Value) -> ApiResult<(String, Value)>;
}
pub struct StatusProvider;
impl AgentProvider for StatusProvider {
    fn propose(&self, _: &Value, caps: &Value) -> ApiResult<(String, Value)> {
        if !caps
            .as_array()
            .is_some_and(|a| a.iter().any(|c| c["capability_id"] == "system.status"))
        {
            return Err(ApiError::new("PermissionDenied", "system.status unavailable").into());
        }
        Ok(("system.status".into(), json!({})))
    }
}
impl Client {
    pub fn execute_agent(
        &self,
        provider: &impl AgentProvider,
        key: &str,
        delegation: &str,
    ) -> ApiResult<Value> {
        let status = self.call(
            "Tool.Call",
            json!({"tool": "system.status", "input": {}, "delegation_id": delegation}),
        )?;
        let caps = self.call("Capability.Discover", json!({}))?;
        let (tool, input) = provider.propose(&status, &caps)?;
        let accepted = self.submit(&tool, input, key, delegation)?;
        let task = self.wait(
            accepted["task_id"]
                .as_str()
                .ok_or_else(|| invalid("task ID"))?,
            Duration::from_secs(30),
        )?;
        if task["lifecycle"] != "Succeeded" {
            return Ok(json!({"task": task}));
        }
        let reference: ResourceRef =
            serde_json::from_value(task["result"]["artifact_refs"][0].clone())
                .map_err(|_| invalid("artifact reference"))?;
        let artifact = parse(&self.artifact_bytes(&reference, MAX_AGENT_RESULT_BYTES)?)?;
        Ok(json!({"task": task, "result": artifact}))
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::{
        cell::Cell,
        env, fs,
        os::unix::net::UnixListener,
        thread::{self, JoinHandle},
    };

    struct BrokenWriter;

    impl Write for BrokenWriter {
        fn write(&mut self, _: &[u8]) -> std::io::Result<usize> {
            Err(std::io::Error::from_raw_os_error(32))
        }

        fn flush(&mut self) -> std::io::Result<()> {
            Ok(())
        }
    }

    #[test]
    fn write_failure_names_the_os_reason() {
        let error = write_frame(&mut BrokenWriter, b"body").unwrap_err();
        assert_eq!(error.code, "DependencyUnavailable");
        assert!(
            error.message.starts_with("socket write failed: "),
            "{}",
            error.message
        );
        assert!(error.message.contains("Broken pipe"), "{}", error.message);
    }

    #[test]
    fn prepared_submission_observes_original_receipts_after_cancellation() {
        let request = json!({"idempotency_key":"exact-submission-key"});
        for (status, cancellation) in [
            ("Found", true),
            ("AbsentWithinWindow", true),
            ("AbsentWithinWindow", false),
        ] {
            let may_send = Cell::new(true);
            let mut calls = Vec::new();
            let result = admit_prepared(
                request.clone(),
                || may_send.get(),
                |method, params| {
                    assert_eq!(params, request);
                    calls.push(method.to_owned());
                    match calls.len() {
                        1 => Err(ApiError::new("DependencyUnavailable", "receipt missing").into()),
                        2 => {
                            may_send.set(!cancellation);
                            Ok(json!({"status":status,"accepted":{"task_id":"original"}}))
                        }
                        3 => Ok(json!({"task_id":"retry"})),
                        _ => panic!("unexpected submission call"),
                    }
                },
            );
            assert_eq!(&calls[..2], ["Task.Submit", "Task.LookupSubmission"]);
            match (status, cancellation) {
                ("Found", true) => {
                    assert_eq!(calls.len(), 2);
                    assert_eq!(
                        result.unwrap(),
                        json!({"task_id":"original","deduplicated":true})
                    );
                }
                (_, true) => {
                    assert_eq!(calls.len(), 2);
                    assert_eq!(result.unwrap_err().code, "Cancelled");
                }
                (_, false) => {
                    assert_eq!(&calls[2..], ["Task.Submit"]);
                    assert_eq!(result.unwrap()["task_id"], "retry");
                }
            }
        }
        assert_eq!(
            admit_prepared(request, || false, |_, _| panic!("unexpected first send"))
                .unwrap_err()
                .code,
            "Cancelled"
        );
    }

    fn agent_server(
        task: Value,
        payload: Vec<u8>,
        expected_calls: usize,
    ) -> (Client, JoinHandle<Vec<String>>, PathBuf) {
        let socket = env::temp_dir().join(format!("psios-agent-{}.sock", uuid::Uuid::new_v4()));
        let listener = UnixListener::bind(&socket).unwrap();
        let worker_socket = socket.clone();
        let worker = thread::spawn(move || {
            let mut methods = Vec::new();
            for _ in 0..expected_calls {
                let (mut stream, _) = listener.accept().unwrap();
                stream
                    .set_read_timeout(Some(Duration::from_secs(10)))
                    .unwrap();
                let request: Value =
                    serde_json::from_slice(&read_frame(&mut stream).unwrap()).unwrap();
                let method = request["method"].as_str().unwrap().to_owned();
                let result = match method.as_str() {
                    "Tool.Call" => json!({"status":{}}),
                    "Capability.Discover" => {
                        json!([{"capability_id":"system.status"}])
                    }
                    "Task.Prepare" => request["params"].clone(),
                    "Task.Submit" => json!({"task_id":"task-1"}),
                    "Task.Wait" => task.clone(),
                    "Artifact.ReadChunk" => {
                        assert_eq!(
                            request["params"]["reference"],
                            task["result"]["artifact_refs"][0]
                        );
                        assert_eq!(request["params"]["length"], json!(MAX_ARTIFACT_CHUNK));
                        let offset = request["params"]["offset"].as_u64().unwrap() as usize;
                        let end = (offset + MAX_ARTIFACT_CHUNK).min(payload.len());
                        json!({
                            "offset":offset,
                            "total_bytes":payload.len(),
                            "next_offset":(end < payload.len()).then_some(end),
                            "data_base64":STANDARD.encode(&payload[offset..end]),
                        })
                    }
                    other => panic!("unexpected Agent method: {other}"),
                };
                methods.push(method);
                let response = json!({
                    "schema_version":VERSION,
                    "request_id":request["request_id"],
                    "result":result,
                });
                write_frame(&mut stream, &serde_json::to_vec(&response).unwrap()).unwrap();
            }
            assert_eq!(
                &methods[..5],
                [
                    "Tool.Call",
                    "Capability.Discover",
                    "Task.Prepare",
                    "Task.Submit",
                    "Task.Wait",
                ]
            );
            assert!(
                methods[5..]
                    .iter()
                    .all(|method| method == "Artifact.ReadChunk")
            );
            methods
        });
        (
            Client::new(&worker_socket, "test-token"),
            worker,
            worker_socket,
        )
    }

    #[test]
    fn execute_agent_reads_large_results_in_verified_chunks() {
        let expected = json!({"values":"x".repeat(MAX_FRAME + 1)});
        let payload = serde_json::to_vec(&expected).unwrap();
        let chunks = payload.len().div_ceil(MAX_ARTIFACT_CHUNK);
        let digest = sha256(&payload);
        let task = json!({
            "lifecycle":"Succeeded",
            "result":{"artifact_refs":[{
                "resource_id":"artifact-1",
                "version":"r1",
                "digest":digest,
            }]},
        });
        let (client, worker, socket) = agent_server(task.clone(), payload, 5 + chunks);
        let result = client
            .execute_agent(&StatusProvider, "agent-key", "delegation-1")
            .unwrap();
        worker.join().unwrap();
        fs::remove_file(socket).unwrap();
        assert_eq!(result["task"], task);
        assert_eq!(result["result"], expected);
    }

    #[test]
    fn execute_agent_rejects_results_above_the_client_limit() {
        let payload =
            serde_json::to_vec(&json!({"values":"x".repeat(MAX_AGENT_RESULT_BYTES)})).unwrap();
        let task = json!({
            "lifecycle":"Succeeded",
            "result":{"artifact_refs":[{
                "resource_id":"artifact-1",
                "version":"r1",
                "digest":sha256(&payload),
            }]},
        });
        let (client, worker, socket) = agent_server(task, payload.clone(), 6);
        let error = client
            .execute_agent(&StatusProvider, "agent-key", "delegation-1")
            .unwrap_err();
        worker.join().unwrap();
        fs::remove_file(socket).unwrap();
        assert_eq!(error.code, "QuotaExceeded");
    }

    #[test]
    fn execute_agent_rejects_results_with_a_mismatched_digest() {
        let payload = serde_json::to_vec(&json!({"values":[1, 2, 3]})).unwrap();
        let task = json!({
            "lifecycle":"Succeeded",
            "result":{"artifact_refs":[{
                "resource_id":"artifact-1",
                "version":"r1",
                "digest":sha256(b"different content"),
            }]},
        });
        let (client, worker, socket) = agent_server(task, payload.clone(), 6);
        let error = client
            .execute_agent(&StatusProvider, "agent-key", "delegation-1")
            .unwrap_err();
        worker.join().unwrap();
        fs::remove_file(socket).unwrap();
        assert_eq!(error.code, "RecoveryRequired");
    }
}
