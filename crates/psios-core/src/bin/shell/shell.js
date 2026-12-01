import { chatView } from "./shell-chat.js";
import { projectView } from "./shell-projects.js";
import { sessionsView } from "./shell-sessions.js";
import { filesView } from "./shell-files.js";
import {
  decodeLayout, LAYOUT_FILE_NAME, MAX_LAYOUT_BYTES, MAX_WORKSPACES, workspaceName as normalizeWorkspaceName,
} from "./shell-layout.js";

const byId = (id) => document.getElementById(id);
const chat = chatView(request, byId, element, message);
const projects = projectView(request, byId, element, message, fields, downloadEvidence);
const agentRuntime = sessionsView(request, byId, element, message, fields);
const files = filesView(request, byId, element, message, downloadVolumeFile, openFileTask);
const pairing = byId("pairing");
const workspace = byId("workspace");
const desktop = byId("desktop");
const wideDesktop = matchMedia("(min-width: 761px)");
const launcher = byId("launcher");
const launcherQuery = byId("launcher-query");
const launcherApps = byId("launcher-apps");
const workspaceDialog = byId("workspaces");
const workspaceList = byId("workspace-list");
const workspaceWindows = byId("workspace-windows");
const workspaceName = byId("workspace-name");
const workspaceMessage = byId("workspace-message");
const workspaceLayout = byId("workspace-layout");
const layoutFile = byId("layout-file");
const code = byId("code");
const status = byId("status");
const nodeView = byId("node-view");
const resolver = byId("node-resolver");
const resolverRead = byId("node-resolver-read");
const resolverNotice = byId("node-resolver-status");
const resolverView = byId("node-resolver-view");
const pciPanel = byId("node-pci");
const pciRead = byId("node-pci-read");
const pciPrevious = byId("node-pci-prev");
const pciNext = byId("node-pci-next");
const pciNotice = byId("node-pci-status");
const pciTable = byId("node-pci-table");
const pciRows = byId("node-pci-rows");
const pciMeta = byId("node-pci-meta");
const pciIncludeModule = byId("node-pci-include-module");
const pciModuleColumn = byId("node-pci-module-column");
let pciUpdate = 0;
let pciCursors = [null];
let pciNextCursor = null;
const pci = { clear: clearPci, setVisible(visible) {
  pciPanel.hidden = !visible;
  if (!visible) {
    pciIncludeModule.checked = false;
    clearPci();
  }
} };
const usb = inventoryView("node-usb", device => [
  device.location, device.bus_number + ":" + device.device_address, device.vendor_id + " / " + device.product_id,
  device.class_code, device.speed_mbps === null ? "—" : device.speed_mbps + " Mb/s",
  device.authorized ? "已授权" : "未授权",
], "当前未发现 USB 设备。");
const flatpak = byId("node-flatpak");
const flatpakRead = byId("node-flatpak-read");
const flatpakNotice = byId("node-flatpak-status");
const flatpakView = byId("node-flatpak-view");
const flatpakPage = byId("node-flatpak-pagination");
const flatpakPrevious = byId("node-flatpak-previous");
const flatpakNext = byId("node-flatpak-next");
const flatpakDetails = {
  context: {
    panel: byId("node-flatpak-context"),
    view: byId("node-flatpak-context-view"),
    notice: byId("node-flatpak-context-status"),
    title: "静态权限",
    render: renderFlatpakContext,
  },
  runtime: {
    panel: byId("node-flatpak-runtime"),
    view: byId("node-flatpak-runtime-view"),
    notice: byId("node-flatpak-runtime-status"),
    title: "已安装运行时",
    render: renderFlatpakRuntime,
  },
};
const taskRows = byId("task-rows");
const taskDetail = byId("task-detail");
const taskContent = byId("task-content");
const previous = byId("previous");
const next = byId("next");
const applicationRows = byId("application-rows");
const applicationDetail = byId("application-detail");
const applicationContent = byId("application-content");

let bearer = null;
let layoutScope = null;
let layoutRead = 0;
let sessionRequests = new AbortController();
let canCancelPending = false;
let canManageApplications = false;
const apps = new Map(["node", "tasks", "files", "applications", "chat", "projects", "agent-runtime"].map(id => [id, {
  window: byId("window-" + id), title: byId("title-" + id),
  dock: byId("nav-" + id), status: byId("status-" + id), state: "closed", tile: null, workspace: null,
  geometry: null, gesture: null,
}]));
const workspaces = new Map([[0, { name: "桌面", active: null, maximized: null }]]);
let currentWorkspace = 0;
let nextWorkspace = 1;
let recentApps = [];
let nodeUpdate = 0;
let resolverUpdate = 0;
let flatpakUpdate = 0;
let flatpakDetailUpdate = 0;
let flatpakDetailKinds = [];
let flatpakCursors = [null];
let nextFlatpakCursor = null;
let taskUpdate = 0;
let detailUpdate = 0;
let cursors = [null];
let nextCursor = null;
let selectedTask = null;
let applicationUpdate = 0;
let releaseUpdate = 0;
let applicationCursors = [null];
let nextApplicationCursor = null;
let releaseCursors = [null];
let nextReleaseCursor = null;
let selectedApplication = null;

function message(element, text, error = false) {
  element.textContent = text;
  element.classList.toggle("error", error);
}

function bindDialogTextInput(dialog, input, submit) {
  let composingKey = false;
  const releaseKey = () => { composingKey = false; };
  input.addEventListener("keydown", event => {
    // Native dialog actions can follow a key used by the input method.
    composingKey = event.isComposing || event.keyCode === 229;
  });
  input.addEventListener("keyup", releaseKey);
  input.addEventListener("blur", releaseKey);
  dialog.addEventListener("cancel", event => {
    if (composingKey) event.preventDefault();
  });
  input.form.addEventListener("submit", event => {
    event.preventDefault();
    if (!composingKey) submit();
  });
}

function leave(text, error = false) {
  bearer = null;
  layoutScope = null;
  workspaceLayout.hidden = true;
  layoutFile.value = "";
  sessionRequests.abort();
  sessionRequests = new AbortController();
  canCancelPending = false;
  canManageApplications = false;
  resolver.hidden = true;
  clearResolver();
  pci.setVisible(false);
  usb.setVisible(false);
  flatpak.hidden = true;
  flatpakDetailKinds = [];
  clearFlatpak();
  launcher.close();
  launcherQuery.value = "";
  launcherApps.replaceChildren();
  byId("launcher-empty").hidden = true;
  workspaceDialog.close();
  workspaceList.replaceChildren();
  workspaceWindows.replaceChildren();
  byId("workspace-open-windows").hidden = true;
  workspaceName.value = "";
  message(workspaceMessage, "");
  workspaces.clear();
  workspaces.set(0, { name: "桌面", active: null, maximized: null });
  currentWorkspace = 0;
  nextWorkspace = 1;
  recentApps = [];
  workspace.hidden = true;
  for (const app of apps.values()) {
    app.state = "closed";
    app.tile = null;
    app.workspace = null;
    app.geometry = null;
  }
  cursors = [null];
  nextCursor = selectedTask = null;
  resetApplications();
  chat.capability(false);
  chat.reset();
  projects.setReviewer(null);
  projects.reset();
  agentRuntime.capability(false);
  agentRuntime.reset();
  files.capability(false);
  files.reset();
  updateDesktop();
  byId("principal").textContent = "";
  message(status, "");
  code.value = "";
  pairing.hidden = false;
  message(byId("pair-message"), text, error);
  code.focus();
}

async function observeSession(token) {
  try {
    await post("/api/session-end", {}, token);
  } catch {
    // EOF and connection loss also end the local browser's view of this session.
  }
  if (bearer === token) leave("本机会话已结束。请在终端重新启动 Shell。");
}

async function post(path, body, token = bearer, signal) {
  const headers = { "Content-Type": "application/json" };
  if (token) headers.Authorization = "Bearer " + token;
  let response;
  try {
    response = await fetch(path, {
      method: "POST",
      signal: signal ? AbortSignal.any([sessionRequests.signal, signal]) : sessionRequests.signal,
      headers,
      body: JSON.stringify(body),
      cache: "no-store",
      redirect: "error",
      credentials: "omit",
    });
  } catch {
    throw new Error("本机 Shell 已断开。请在终端重新启动。");
  }
  if (response.status === 401 && token && token === bearer) {
    leave("会话已失效。请在终端重新启动 Shell。", true);
  }
  if (!response.ok) {
    const result = await response.json();
    const description = result.error?.message || "请求失败";
    const error = new Error(description);
    error.code = result.error?.code;
    throw error;
  }
  return response;
}

async function request(path, body, token = bearer) {
  return (await post(path, body, token)).json();
}

function element(tag, text, className) {
  const node = document.createElement(tag);
  if (text !== undefined) node.textContent = text;
  if (className) node.className = className;
  return node;
}

function fields(rows) {
  const list = element("dl");
  for (const [name, value, monospace] of rows) {
    list.append(element("dt", name), element("dd", value ?? "—", monospace ? "mono" : ""));
  }
  return list;
}

function card(title, rows) {
  const section = element("section", undefined, "card");
  section.append(element("h2", title), fields(rows));
  return section;
}

function capacity(bytes) {
  const value = Number(bytes);
  if (!Number.isFinite(value) || value < 0) return "—";
  if (value < 1024) return value + " B";
  const units = ["KiB", "MiB", "GiB", "TiB", "PiB", "EiB"];
  const power = Math.min(units.length, Math.floor(Math.log2(value) / 10));
  return (value / 1024 ** power).toLocaleString("zh-CN", { maximumFractionDigits: 2 }) +
    " " + units[power - 1];
}

function storageCard(title, storage) {
  const inodeFloor = storage.reserve_inodes == null ? null : BigInt(storage.reserve_inodes);
  const freeInodes = storage.inode_accounting === "Observed" ? BigInt(storage.available_inodes) : null;
  const inodeStatus = storage.inode_accounting === "Unavailable" ? "文件系统未提供" : "未报告";
  const section = card(title, [
    ["可用空间", capacity(storage.available_bytes)],
    ["总容量", capacity(storage.capacity_bytes)],
    ["预留空间", capacity(storage.reserve_bytes)],
    ["可用 inode", freeInodes?.toLocaleString("zh-CN") ?? inodeStatus],
    ["预留 inode", inodeFloor?.toLocaleString("zh-CN") ?? "未报告"],
  ]);
  const size = Number(storage.capacity_bytes);
  if (size > 0) {
    const meter = element("meter", undefined, "reserve");
    meter.max = size;
    meter.value = Number(storage.available_bytes);
    meter.low = Number(storage.reserve_bytes);
    meter.optimum = size;
    meter.setAttribute("aria-label", title + "可用空间");
    section.append(meter);
  }
  const warnings = [];
  if (BigInt(storage.available_bytes) < BigInt(storage.reserve_bytes)) {
    warnings.push("可用字节已低于预留空间。");
  }
  if (inodeFloor !== null && inodeFloor > 0n) {
    if (freeInodes === null) warnings.push("无法核对本文件系统配置的 inode 预留数量。");
    else if (freeInodes < inodeFloor) warnings.push("可用 inode 已低于预留数量。");
  }
  if (storage.read_only) warnings.push("此文件系统以只读方式挂载。");
  for (const warning of warnings) section.append(element("p", warning, "reserve-low"));
  return section;
}

function renderNode(result) {
  const { reference, state, queue, authority_storage: storage } = result;
  const grid = element("div", undefined, "node-grid");
  const lifecycle = { Ready: "就绪" };
  const scheduling = { Enabled: "已启用", Cordoned: "已暂停接收" };
  const node = card("本机节点", [
    ["节点 ID", reference.resource_id, true],
    ["状态", lifecycle[state.lifecycle] ?? state.lifecycle],
    ["调度", scheduling[state.scheduling] ?? state.scheduling],
    ["启动 ID", state.boot_id, true],
    ["工作线程", state.configuration.worker_count],
    ["队列上限", state.configuration.queue_limit],
  ]);
  node.classList.add("content-card");
  const phases = { Queued: "排队", Running: "执行中", Done: "已处理" };
  const counts = Object.entries(queue).map(([name, count]) => [phases[name] ?? name, count]);
  const queueCard = card("执行队列", counts);
  if (counts.length === 0) queueCard.append(element("p", "队列为空。"));
  queueCard.classList.add("content-card");
  grid.append(node, storageCard("状态存储", storage.state),
    storageCard("见证存储", storage.witness), queueCard);
  nodeView.replaceChildren(grid);
}

const lifecycles = {
  WaitingApproval: "等待审批", Queued: "已排队", Running: "执行中",
  Succeeded: "成功", Failed: "失败", Cancelling: "正在取消", Cancelled: "已取消", Paused: "已暂停",
};

async function saveVerifiedArtifact(response, reference, host, signal) {
  const bytes = await response.arrayBuffer();
  const hash = new Uint8Array(await crypto.subtle.digest("SHA-256", bytes));
  const hex = Array.from(hash, (byte) => byte.toString(16).padStart(2, "0")).join("");
  if ("sha256:" + hex !== reference.digest) throw new Error("下载内容与所选制品的 SHA-256 不符。");
  if (!host.isConnected || signal?.aborted) return false;
  downloadFile(new Blob([bytes], { type: "application/octet-stream" }), "psios-" + hex + ".bin", host);
  return true;
}

function downloadFile(blob, filename, host) {
  const url = URL.createObjectURL(blob);
  const link = element("a");
  link.href = url;
  link.download = filename;
  host.append(link);
  try {
    link.click();
  } finally {
    link.remove();
    setTimeout(() => URL.revokeObjectURL(url), 0);
  }
}

async function downloadEvidence(reference, artifact, host) {
  return saveVerifiedArtifact(await post("/api/work-item-evidence", { reference }), artifact, host);
}

async function downloadVolumeFile(path, volumeVersion, host, signal) {
  const response = await post("/api/volume-download", { path, volume_version: volumeVersion }, bearer, signal);
  return saveVerifiedArtifact(response, { digest: response.headers.get("x-psios-digest") }, host, signal);
}

function artifactView(taskId, references) {
  const section = element("section", undefined, "artifacts");
  const label = element("label", "任务制品");
  label.htmlFor = "artifact-reference";
  const choices = element("select");
  choices.id = "artifact-reference";
  for (const reference of references) {
    choices.append(element("option", reference.resource_id));
  }
  const preview = element("button", "预览");
  preview.id = "preview-artifact";
  preview.type = "button";
  const download = element("button", "下载");
  download.id = "download-artifact";
  download.type = "button";
  const controls = element("div", undefined, "artifact-controls");
  controls.append(choices, preview, download);
  const referenceBox = element("pre", undefined, "artifact-reference");
  referenceBox.setAttribute("aria-label", "固定制品引用");
  const notice = element("p", "", "message");
  const content = element("pre", undefined, "artifact-json");
  content.id = "artifact-json";
  content.hidden = true;
  content.tabIndex = 0;
  content.setAttribute("aria-label", "已核验的 JSON 内容");
  content.setAttribute("aria-live", "off");
  section.append(label, controls, referenceBox, notice, content);

  function clear() {
    referenceBox.textContent = JSON.stringify(references[choices.selectedIndex], null, 2);
    message(notice, "");
    content.hidden = true;
    content.textContent = "";
  }
  choices.addEventListener("change", clear);
  clear();

  async function readArtifact(save) {
    if (choices.disabled) return;
    clear();
    const reference = references[choices.selectedIndex];
    preview.disabled = download.disabled = choices.disabled = true;
    message(notice, "正在核对制品…");
    try {
      const response = await post("/api/task-artifact", { task_id: taskId, reference, download: save });
      if (save) {
        if (await saveVerifiedArtifact(response, reference, section)) message(notice, "摘要已核验，已提交浏览器下载。");
      } else {
        const result = await response.json();
        if (!section.isConnected) return;
        content.textContent = result.content_json;
        content.hidden = false;
        message(notice, "已核对固定版本的 SHA-256 摘要。");
        if (workspaces.get(currentWorkspace).active === "tasks") content.focus();
      }
    } catch (error) {
      if (!section.isConnected) return;
      if (error.code === "QuotaExceeded") {
        message(notice, save ? "制品超过 8 MiB。可用 psiosctl artifact 的 --max-bytes 选项导出。"
          : "制品超过 64 KiB。可以下载后查看。", true);
      } else {
        message(notice, error.message, true);
      }
    } finally {
      preview.disabled = download.disabled = choices.disabled = false;
    }
  }
  preview.addEventListener("click", () => readArtifact(false));
  download.addEventListener("click", () => readArtifact(true));
  return section;
}

function historyView(task) {
  const panel = element("details", undefined, "task-history");
  const summary = element("summary", "执行历史");
  const boundary = element("p", "截至任务修订 " + task.task_revision, "history-boundary");
  const list = element("ol");
  list.tabIndex = -1;
  list.setAttribute("aria-label", "当前页的历史修订");
  const notice = element("p", "", "message");
  notice.setAttribute("role", "status");
  const controls = element("div", undefined, "history-controls");
  const back = element("button", "上一页");
  const forward = element("button", "下一页");
  back.type = forward.type = "button";
  controls.append(back, forward);
  controls.hidden = true;
  panel.append(summary, boundary, list, notice, controls);
  let pages = [null];
  let nextAfter = null;
  let generation = 0;

  async function loadPage(target, focus = false) {
    const generationAtRequest = ++generation;
    list.replaceChildren();
    controls.hidden = true;
    message(notice, "正在读取历史…");
    try {
      const page = await request("/api/task-history", {
        id: task.task_id, through_version: task.task_revision, after_version: target.at(-1),
      });
      if (!panel.isConnected || generationAtRequest !== generation) return;
      pages = target;
      nextAfter = page.next_after_version;
      for (const entry of page.items) {
        const row = element("li");
        const state = lifecycles[entry.lifecycle] ?? entry.lifecycle;
        row.append(element("strong", entry.reference.version + " · " + state));
        const time = element("time", entry.at);
        time.dateTime = entry.at;
        row.append(time);
        const properties = [["结果确认", entry.outcome_knowledge, true]];
        if (entry.run_id) properties.push(["Run ID", entry.run_id, true]);
        for (const ref of entry.operation_refs ?? []) {
          properties.push(["Operation", ref.resource_id + " · " + ref.version, true]);
        }
        if (entry.result_availability) properties.push(["制品状态", entry.result_availability, true]);
        row.append(fields(properties));
        for (const condition of entry.conditions ?? []) {
          row.append(element("p", condition.message || condition.reason || condition.type));
        }
        list.append(row);
      }
      message(notice, page.items.length ? "" : "此修订范围内没有历史记录。");
      back.disabled = pages.length === 1;
      forward.disabled = !nextAfter;
      controls.hidden = back.disabled && forward.disabled;
      if (focus && workspaces.get(currentWorkspace).active === "tasks") list.focus();
    } catch (error) {
      if (!panel.isConnected || generationAtRequest !== generation) return;
      message(notice, error.message, true);
    }
  }

  panel.addEventListener("toggle", () => {
    if (panel.open) {
      loadPage([null]);
    } else {
      generation += 1;
      list.replaceChildren();
      controls.hidden = true;
      message(notice, "");
    }
  });
  back.addEventListener("click", () => loadPage(pages.slice(0, -1), true));
  forward.addEventListener("click", () => loadPage([...pages, nextAfter], true));
  return panel;
}

function pendingCancellation(task) {
  const controls = element("div", undefined, "task-cancel");
  const button = element("button", "取消待执行任务");
  button.type = "button";
  const notice = element("p", "", "message");
  notice.setAttribute("role", "status");
  controls.append(button, notice);
  button.addEventListener("click", async () => {
    if (button.disabled) return;
    button.disabled = true;
    message(notice, "正在提交取消请求…");
    try {
      const result = await request("/api/cancel-pending-task", {
        id: task.task_id, expected_resource_version: task.task_revision,
      });
      if (!controls.isConnected) return;
      renderTask(result);
      if (workspaces.get(currentWorkspace).active === "tasks") taskDetail.focus();
    } catch (error) {
      if (!controls.isConnected) return;
      if (error.code === "Conflict" || error.code === "PreconditionFailed") {
        message(notice, "任务状态已改变。请刷新后查看最新修订。", true);
      } else if (error.code === "PermissionDenied") {
        message(notice, "当前主体没有取消此任务的权限。", true);
      } else {
        message(notice, "取消结果尚未确认。请刷新查看任务状态。", true);
      }
    }
  });
  return controls;
}

function renderTask(task) {
  taskContent.replaceChildren(fields([
    ["ID", task.task_id, true],
    ["当前修订", task.task_revision, true],
    ["状态", lifecycles[task.lifecycle] ?? task.lifecycle],
    ["结果确认", task.outcome_knowledge, true],
    ["Run ID", task.current_run_id, true],
  ]));
  if (task.conditions?.length) {
    const list = element("ul", undefined, "conditions");
    for (const condition of task.conditions) {
      list.append(element("li", condition.message || condition.code || condition.type));
    }
    taskContent.append(list);
  }
  if (canCancelPending && ["Queued", "WaitingApproval"].includes(task.lifecycle)) {
    taskContent.append(pendingCancellation(task));
  }
  taskContent.append(historyView(task));
  const references = task.result?.artifact_refs;
  if (references?.length) taskContent.append(artifactView(task.task_id, references));
}

async function inspectTask(id, focus = false) {
  const thisDetail = ++detailUpdate;
  selectedTask = id;
  for (const button of taskRows.querySelectorAll("button")) {
    button.setAttribute("aria-pressed", String(button.dataset.taskId === id));
  }
  taskDetail.hidden = false;
  taskContent.replaceChildren(element("p", "正在读取…"));
  if (focus) taskDetail.focus();
  try {
    const task = await request("/api/task", { id });
    if (thisDetail === detailUpdate) renderTask(task);
  } catch (error) {
    if (thisDetail !== detailUpdate) return;
    taskContent.replaceChildren(element("p", error.message, "message error"));
  }
}

async function openFileTask(id) {
  openWindow("tasks");
  await loadTasks([null], null);
  if (!apps.get("tasks").window.hidden) await inspectTask(id, true);
}

function renderTasks(items) {
  const rows = document.createDocumentFragment();
  for (const task of items) {
    const row = element("tr");
    const field = element("td");
    const button = element("button", task.resource_id, "mono");
    button.type = "button";
    button.dataset.taskId = task.resource_id;
    button.setAttribute("aria-pressed", "false");
    button.addEventListener("click", () => inspectTask(task.resource_id, true));
    field.append(button);
    row.append(field, element("td", task.version, "mono"));
    rows.append(row);
  }
  taskRows.replaceChildren(rows);
  byId("tasks-empty").hidden = items.length > 0;
}

async function loadNode() {
  const revision = ++nodeUpdate;
  const notice = apps.get("node").status;
  nodeView.replaceChildren();
  message(notice, "正在读取…");
  try {
    const result = await request("/api/node", {});
    if (revision !== nodeUpdate) return;
    renderNode(result);
    message(notice, "");
  } catch (error) {
    if (revision === nodeUpdate) message(notice, error.message, true);
  }
}

function clearResolver() {
  resolverUpdate += 1;
  resolverRead.disabled = false;
  resolverView.replaceChildren();
  message(resolverNotice, "");
}

async function loadResolver() {
  const revision = ++resolverUpdate;
  resolverRead.disabled = true;
  resolverView.replaceChildren();
  message(resolverNotice, "正在读取…");
  try {
    const result = await request("/api/node-resolver", {});
    if (revision !== resolverUpdate) return;
    const { nameservers, observed_at: observed, boot_id: boot } = result;
    if (nameservers.length) {
      const list = element("ol");
      for (const server of nameservers) {
        list.append(element("li", server.zone ? server.address + "%" + server.zone : server.address, "mono"));
      }
      resolverView.append(list);
    } else {
      resolverView.append(element("p", "当前配置没有名称服务器。"));
    }
    resolverView.append(fields([["观测时间", observed], ["启动 ID", boot, true]]));
    message(resolverNotice, "");
  } catch (error) {
    if (revision === resolverUpdate) message(resolverNotice, error.message, true);
  } finally {
    if (revision === resolverUpdate) resolverRead.disabled = false;
  }
}

function clearPci() {
  pciUpdate += 1;
  pciCursors = [null];
  pciNextCursor = null;
  pciRead.disabled = false;
  pciPrevious.disabled = pciNext.disabled = true;
  pciTable.hidden = true;
  pciModuleColumn.hidden = !pciIncludeModule.checked;
  pciRows.replaceChildren();
  pciMeta.replaceChildren();
  message(pciNotice, "");
}

async function loadPci(page = [null]) {
  clearPci();
  const revision = pciUpdate;
  const includeDriverModule = pciIncludeModule.checked;
  pciRead.disabled = true;
  message(pciNotice, "正在读取…");
  try {
    const result = await request("/api/node-pci", {
      cursor: page.at(-1), include_driver_module: includeDriverModule,
    });
    if (revision !== pciUpdate) return;
    for (const device of result.devices) {
      const row = element("tr");
      const address = element("th", device.address, "mono");
      address.scope = "row";
      row.append(address, element("td", device.vendor_id + " / " + device.device_id, "mono"),
        element("td", device.class_code, "mono"), element("td", device.driver ?? "未绑定", "mono"));
      if (includeDriverModule) {
        row.append(element("td", device.driver_module ?? "—", "mono pci-driver-module"));
      }
      row.append(element("td", device.parent_address ?? "—", "mono"));
      pciRows.append(row);
    }
    pciTable.hidden = result.devices.length === 0;
    pciMeta.append(fields([["观测时间", result.observed_at], ["启动 ID", result.boot_id, true]]));
    pciCursors = page;
    pciNextCursor = result.next_cursor;
    pciPrevious.disabled = page.length <= 1;
    pciNext.disabled = pciNextCursor === null;
    message(pciNotice, result.devices.length ? "" : "当前未发现 PCI 设备。");
  } catch (error) {
    if (revision !== pciUpdate) return;
    message(pciNotice, error.code === "ResyncRequired" ? "设备已变化，请重新读取首页。" : error.message, true);
  } finally {
    if (revision === pciUpdate) pciRead.disabled = false;
  }
}

function inventoryView(prefix, columns, empty) {
  const panel = byId(prefix);
  const read = byId(prefix + "-read");
  const prev = byId(prefix + "-prev");
  const next = byId(prefix + "-next");
  const notice = byId(prefix + "-status");
  const table = byId(prefix + "-table");
  const rows = byId(prefix + "-rows");
  const meta = byId(prefix + "-meta");
  let update = 0;
  let cursors = [null];
  let nextCursor = null;

  function clear() {
    update += 1;
    cursors = [null];
    nextCursor = null;
    read.disabled = false;
    prev.disabled = next.disabled = true;
    table.hidden = true;
    rows.replaceChildren();
    meta.replaceChildren();
    message(notice, "");
  }

  async function load(page = [null]) {
    clear();
    const revision = update;
    read.disabled = true;
    message(notice, "正在读取…");
    try {
      const result = await request("/api/" + prefix, { cursor: page.at(-1) });
      if (revision !== update) return;
      for (const device of result.devices) {
        const [location, ...values] = columns(device);
        const row = element("tr");
        const label = element("th", location, "mono");
        label.scope = "row";
        row.append(label, ...values.map(value => element("td", value, "mono")));
        rows.append(row);
      }
      table.hidden = result.devices.length === 0;
      meta.append(fields([["观测时间", result.observed_at], ["启动 ID", result.boot_id, true]]));
      cursors = page;
      nextCursor = result.next_cursor;
      prev.disabled = page.length <= 1;
      next.disabled = nextCursor === null;
      message(notice, result.devices.length ? "" : empty);
    } catch (error) {
      if (revision === update) {
        message(notice, error.code === "ResyncRequired" ? "设备已变化，请重新读取首页。" : error.message, true);
      }
    } finally {
      if (revision === update) read.disabled = false;
    }
  }

  read.addEventListener("click", () => load());
  prev.addEventListener("click", () => load(cursors.slice(0, -1)));
  next.addEventListener("click", () => load([...cursors, nextCursor]));
  return { clear, setVisible(visible) {
    panel.hidden = !visible;
    if (!visible) clear();
  } };
}

function renderFlatpakContext(view, report) {
  view.append(fields([["应用", report.reference, true], ["活动提交", report.commit, true], ["观测时间", report.observed_at]]));
  for (const [title, group] of [["沙箱", "context"], ["会话总线", "session_bus_policy"], ["系统总线", "system_bus_policy"]]) {
    const entries = Object.entries(report.permissions[group]);
    const section = element("section", undefined, "card");
    section.append(element("h2", title));
    section.append(entries.length ? fields(entries.map(([name, value]) => [name, value, true])) : element("p", "没有报告条目。"));
    view.append(section);
  }
}

function renderFlatpakRuntime(view, report) {
  view.append(fields([
    ["应用", report.application.reference, true],
    ["应用提交", report.application.commit, true],
    ["运行时", report.runtime.reference, true],
    ["运行时提交", report.runtime.commit, true],
    ["观测时间", report.observed_at],
  ]));
}

function clearFlatpakDetails() {
  flatpakDetailUpdate += 1;
  for (const {panel, view, notice} of Object.values(flatpakDetails)) {
    panel.hidden = true;
    view.replaceChildren();
    message(notice, "");
  }
}

async function loadFlatpakDetail(app, kind) {
  clearFlatpakDetails();
  const revision = flatpakDetailUpdate;
  const {panel, view, notice, title, render} = flatpakDetails[kind];
  panel.hidden = false;
  message(notice, "正在读取…");
  try {
    const report = await request("/api/node-flatpak-" + kind, {reference: app.reference, expected_commit: app.commit});
    if (revision !== flatpakDetailUpdate) return;
    render(view, report);
    message(notice, "");
  } catch (error) {
    if (revision !== flatpakDetailUpdate) return;
    const messages = {
      PermissionDenied: "当前会话无权读取此应用的" + title + "。",
      PreconditionFailed: "应用部署已变化。请重新读取应用清单。",
      Conflict: "观测期间状态已变化。请重新读取。",
    };
    message(notice, messages[error.code] || error.message, true);
  }
}

function clearFlatpak() {
  flatpakUpdate += 1;
  clearFlatpakDetails();
  flatpakView.replaceChildren();
  flatpakCursors = [null];
  nextFlatpakCursor = null;
  flatpakPage.hidden = true;
  flatpakRead.disabled = false;
  flatpakPrevious.disabled = flatpakNext.disabled = true;
  message(flatpakNotice, "");
}

async function loadFlatpak(cursors = [null]) {
  const revision = ++flatpakUpdate;
  clearFlatpakDetails();
  flatpakView.replaceChildren();
  flatpakRead.disabled = flatpakPrevious.disabled = flatpakNext.disabled = true;
  message(flatpakNotice, "正在读取…");
  try {
    const page = await request("/api/node-flatpak", {cursor: cursors.at(-1)});
    if (revision !== flatpakUpdate) return;
    flatpakCursors = cursors;
    nextFlatpakCursor = page.next_cursor;
    flatpakPage.hidden = cursors.length === 1 && !nextFlatpakCursor;
    if (page.applications.length) {
      const list = element("div", undefined, "node-grid");
      for (const app of page.applications) {
        const entry = card(app.reference, [["来源", app.origin], ["活动提交", app.commit, true]]);
        for (const kind of flatpakDetailKinds) {
          const {title} = flatpakDetails[kind];
          const read = element("button", "查看" + title);
          read.type = "button";
          read.dataset.flatpakRef = app.reference;
          read.dataset.flatpakDetail = kind;
          read.setAttribute("aria-label", app.reference + " 的" + title);
          read.addEventListener("click", () => loadFlatpakDetail(app, kind));
          entry.append(read);
        }
        list.append(entry);
      }
      flatpakView.append(list);
    } else {
      flatpakView.append(element("p", "没有已安装的系统 Flatpak 应用。"));
    }
    flatpakView.append(fields([["观测时间", page.observed_at]]));
    message(flatpakNotice, "");
  } catch (error) {
    if (revision !== flatpakUpdate) return;
    flatpakCursors = [null];
    nextFlatpakCursor = null;
    flatpakPage.hidden = true;
    const messages = {
      ResyncRequired: "应用清单已变化。请重新读取首页。",
      PermissionDenied: "当前会话无权读取系统 Flatpak 应用。",
      DependencyUnavailable: "当前节点的 Flatpak 后端不可用。",
    };
    message(flatpakNotice, messages[error.code] || error.message, true);
  } finally {
    if (revision === flatpakUpdate) {
      flatpakRead.disabled = false;
      flatpakPrevious.disabled = flatpakCursors.length === 1;
      flatpakNext.disabled = !nextFlatpakCursor;
    }
  }
}

function clearTaskView() {
  detailUpdate += 1;
  taskDetail.hidden = true;
  taskContent.replaceChildren();
  taskRows.replaceChildren();
  byId("tasks-empty").hidden = true;
  previous.disabled = next.disabled = true;
}

async function loadTasks(target = cursors, task = selectedTask) {
  const revision = ++taskUpdate;
  const notice = apps.get("tasks").status;
  clearTaskView();
  message(notice, "正在读取…");
  try {
    const result = await request("/api/tasks", { cursor: target.at(-1) });
    if (revision !== taskUpdate) return;
    cursors = target;
    nextCursor = result.next_cursor;
    renderTasks(result.items);
    previous.textContent = cursors.length === 2 ? "返回首页" : "上一页";
    previous.disabled = cursors.length === 1;
    next.disabled = !nextCursor;
    selectedTask = null;
    if (task && result.items.some((item) => item.resource_id === task)) inspectTask(task);
    message(notice, "");
  } catch (error) {
    if (revision !== taskUpdate) return;
    if (error.code === "CursorExpired") {
      cursors = [null];
      nextCursor = selectedTask = null;
      message(notice, "任务列表快照已过期。刷新后将从第一页读取。", true);
    } else {
      message(notice, error.message, true);
    }
  }
}

const applicationStates = {
  Installed: "已安装", Ready: "就绪", Running: "运行中", Stopped: "已停止", Uninstalled: "已卸载",
};
const releaseStates = { Selected: "已选用", Unselected: "未选用", Staged: "已暂存", Retired: "已退役" };

function applicationActions(page, revision) {
  if (!canManageApplications) return null;
  const action = { Stopped: "Start", Running: "Stop" }[page.application_lifecycle];
  if (!action) return null;
  const controls = element("div", undefined, "application-actions");
  const button = element("button", action === "Start" ? "申请启动" : "申请停止");
  button.type = "button";
  const notice = element("p", "", "message");
  notice.setAttribute("aria-live", "polite");
  const input = { reference: page.application_ref, action, key: crypto.randomUUID() };
  controls.append(button, notice);
  button.addEventListener("click", async () => {
    if (revision !== releaseUpdate || button.disabled) return;
    button.disabled = true;
    message(notice, "正在提交…");
    try {
      const accepted = await request("/api/application-action", input);
      if (revision !== releaseUpdate) return;
      const view = element("button", "查看任务");
      view.type = "button";
      view.addEventListener("click", async () => {
        openWindow("tasks");
        await loadTasks([null], null);
        if (!apps.get("tasks").window.hidden) await inspectTask(accepted.task_id, true);
      });
      message(notice, "申请已提交。");
      controls.replaceChildren(view, notice);
      view.focus();
    } catch (error) {
      if (revision !== releaseUpdate) return;
      message(notice, error.message, true);
      button.textContent = "重试申请";
      button.disabled = false;
    }
  });
  return controls;
}

function closeApplicationDetail() {
  releaseUpdate += 1;
  applicationDetail.hidden = true;
  applicationContent.replaceChildren();
  byId("releases-previous").disabled = true;
  byId("releases-next").disabled = true;
}

async function loadReleases(id, target = [null], focus = false) {
  const revision = ++releaseUpdate;
  selectedApplication = id;
  for (const button of applicationRows.querySelectorAll("button")) {
    button.setAttribute("aria-pressed", String(button.dataset.applicationId === id));
  }
  applicationDetail.hidden = false;
  applicationContent.replaceChildren(element("p", "正在读取版本…"));
  byId("releases-previous").disabled = byId("releases-next").disabled = true;
  if (focus) applicationDetail.focus();
  try {
    const page = await request("/api/application-releases", { id, cursor: target.at(-1) });
    if (revision !== releaseUpdate) return;
    releaseCursors = target;
    nextReleaseCursor = page.next_cursor;
    const current = fields([
      ["应用 ID", page.application_ref.resource_id, true],
      ["应用修订", page.application_ref.version, true],
      ["状态", applicationStates[page.application_lifecycle] ?? page.application_lifecycle],
      ["已选用版本 ID", page.selected_release_ref?.resource_id, true],
    ]);
    const list = element("ol", undefined, "release-list");
    for (const release of page.items) {
      const item = element("li");
      item.append(element("strong", release.release_version),
                  element("p", release.package_format + " · " + (releaseStates[release.state] ?? release.state)),
                  element("p", release.release_ref.resource_id, "mono"));
      list.append(item);
    }
    const actions = applicationActions(page, revision);
    applicationContent.replaceChildren(current);
    if (actions) applicationContent.append(actions);
    applicationContent.append(page.items.length ? list : element("p", "当前没有可见版本。", "empty"));
    byId("releases-previous").disabled = releaseCursors.length === 1;
    byId("releases-next").disabled = !nextReleaseCursor;
  } catch (error) {
    if (revision !== releaseUpdate) return;
    if (error.code === "CursorExpired" && target.length > 1) {
      await loadReleases(id, [null], focus);
      return;
    }
    applicationContent.replaceChildren(element("p", error.message, "message error"));
  }
}

async function loadApplications(target = applicationCursors, selected = selectedApplication, priorReleases = releaseCursors) {
  const revision = ++applicationUpdate;
  const notice = apps.get("applications").status;
  clearApplicationsView();
  message(notice, "正在读取…");
  try {
    const page = await request("/api/applications", { cursor: target.at(-1) });
    if (revision !== applicationUpdate) return;
    applicationCursors = target;
    nextApplicationCursor = page.next_cursor;
    const rows = document.createDocumentFragment();
    for (const application of page.items) {
      const id = application.reference.resource_id;
      const name = element("button", application.name || id);
      name.type = "button";
      name.dataset.applicationId = id;
      name.setAttribute("aria-pressed", "false");
      name.addEventListener("click", () => loadReleases(id, [null], true));
      const row = element("tr");
      const nameCell = element("td");
      nameCell.append(name);
      row.append(nameCell, element("td", applicationStates[application.lifecycle] ?? application.lifecycle));
      rows.append(row);
    }
    applicationRows.append(rows);
    byId("applications-empty").hidden = page.items.length !== 0;
    byId("applications-previous").disabled = applicationCursors.length === 1;
    byId("applications-next").disabled = !nextApplicationCursor;
    selectedApplication = null;
    if (selected && page.items.some(item => item.reference.resource_id === selected)) {
      void loadReleases(selected, priorReleases);
    }
    message(notice, "");
  } catch (error) {
    if (revision !== applicationUpdate) return;
    if (error.code === "CursorExpired" && target.length > 1) {
      await loadApplications([null], null, [null]);
      return;
    }
    message(notice, error.message, true);
  }
}

function clearApplicationsView() {
  applicationRows.replaceChildren();
  byId("applications-empty").hidden = true;
  byId("applications-previous").disabled = byId("applications-next").disabled = true;
  closeApplicationDetail();
}

function resetApplications() {
  applicationCursors = releaseCursors = [null];
  nextApplicationCursor = nextReleaseCursor = selectedApplication = null;
}

function showWindow(id, app, shown) {
  if (app.window.hidden === !shown) return;
  app.window.hidden = !shown;
  if (shown) {
    if (id === "node") loadNode();
    else if (id === "tasks") loadTasks();
    else if (id === "files") files.show();
    else if (id === "applications") loadApplications();
    else if (id === "chat") chat.show();
    else if (id === "projects") projects.show();
    else agentRuntime.show();
    return;
  }
  if (id === "node") {
    nodeUpdate += 1;
    nodeView.replaceChildren();
    clearResolver();
    pci.clear();
    usb.clear();
    clearFlatpak();
  } else if (id === "tasks") {
    taskUpdate += 1;
    clearTaskView();
  } else if (id === "files") {
    files.hide();
  } else if (id === "applications") {
    applicationUpdate += 1;
    clearApplicationsView();
  } else if (id === "chat") {
    chat.hide();
  } else if (id === "projects") {
    projects.hide();
  } else {
    agentRuntime.hide();
  }
  message(app.status, "");
}

function arrangeWindows() {
  const focused = document.activeElement;
  const order = { left: 0, right: 1 };
  const sorted = Array.from(apps.values()).sort((a, b) => (order[a.tile] ?? 2) - (order[b.tile] ?? 2));
  let next = byId("empty-desktop").nextElementSibling;
  for (const { window } of sorted) {
    if (window !== next) {
      if (typeof desktop.moveBefore === "function") desktop.moveBefore(window, next);
      else desktop.insertBefore(window, next);
    }
    next = window.nextElementSibling;
  }
  if (focused !== document.activeElement && desktop.contains(focused)) focused.focus({ preventScroll: true });
}

const directions = new Map([
  ["ArrowLeft", [-1, 0]], ["ArrowRight", [1, 0]],
  ["ArrowUp", [0, -1]], ["ArrowDown", [0, 1]],
]);
const clamp = (value, min, max) => Math.max(min, Math.min(value, max));

function canPlaceWindow(app) {
  return wideDesktop.matches && !workspace.hidden && !app.window.hidden
    && !app.tile && !app.window.classList.contains("maximized");
}

function desktopBounds() {
  const width = desktop.clientWidth;
  const height = desktop.clientHeight;
  return { width, height, minWidth: Math.min(width, 320), minHeight: Math.min(height, 200) };
}

function constrainWindow(rect, bounds) {
  const width = clamp(rect.width, bounds.minWidth, bounds.width);
  const height = clamp(rect.height, bounds.minHeight, bounds.height);
  return {
    x: clamp(rect.x, 0, bounds.width - width), y: clamp(rect.y, 0, bounds.height - height),
    width, height,
  };
}

function endWindowGesture(app) {
  const gesture = app.gesture;
  app.gesture = null;
  if (gesture?.handle.hasPointerCapture(gesture.pointer)) gesture.handle.releasePointerCapture(gesture.pointer);
}

function placeWindow(app) {
  const available = canPlaceWindow(app);
  app.moveHandle.hidden = app.resizeHandle.hidden = !available;
  if (!available) endWindowGesture(app);
  const floating = available && app.geometry !== null;
  app.window.classList.toggle("floating", floating);
  if (floating) {
    app.geometry = constrainWindow(app.geometry, desktopBounds());
    const { x, y, width, height } = app.geometry;
    app.window.style.setProperty("--window-x", x + desktop.scrollLeft + "px");
    app.window.style.setProperty("--window-y", y + desktop.scrollTop + "px");
    app.window.style.setProperty("--window-width", width + "px");
    app.window.style.setProperty("--window-height", height + "px");
  } else {
    for (const property of ["x", "y", "width", "height"]) app.window.style.removeProperty("--window-" + property);
  }
}

function measureWindow(app) {
  const area = desktop.getBoundingClientRect();
  const rect = app.window.getBoundingClientRect();
  return constrainWindow({
    x: rect.left - area.left, y: rect.top - area.top, width: rect.width, height: rect.height,
  }, desktopBounds());
}

function adjustWindow(app, original, dx, dy, resize) {
  const bounds = desktopBounds();
  const rect = constrainWindow(original, bounds);
  if (resize) {
    rect.width = clamp(rect.width + dx, bounds.minWidth, bounds.width - rect.x);
    rect.height = clamp(rect.height + dy, bounds.minHeight, bounds.height - rect.y);
  } else {
    rect.x += dx;
    rect.y += dy;
  }
  app.geometry = rect;
  placeWindow(app);
}

function bindWindowGeometry(app, handle, resize) {
  handle.addEventListener("pointerdown", event => {
    if (!event.isPrimary || event.button !== 0 || app.gesture || !canPlaceWindow(app)) return;
    event.preventDefault();
    handle.focus({ preventScroll: true });
    app.gesture = { handle, pointer: event.pointerId, x: event.clientX, y: event.clientY, rect: measureWindow(app) };
    handle.setPointerCapture(event.pointerId);
  });
  handle.addEventListener("pointermove", event => {
    const gesture = app.gesture;
    if (gesture?.handle !== handle || gesture.pointer !== event.pointerId || !canPlaceWindow(app)) return;
    const dx = event.clientX - gesture.x;
    const dy = event.clientY - gesture.y;
    if (dx || dy || app.geometry) adjustWindow(app, gesture.rect, dx, dy, resize);
  });
  for (const type of ["pointerup", "pointercancel", "lostpointercapture"]) {
    handle.addEventListener(type, event => {
      if (app.gesture?.handle === handle && app.gesture.pointer === event.pointerId) endWindowGesture(app);
    });
  }
  handle.addEventListener("keydown", event => {
    if (!canPlaceWindow(app) || event.altKey || event.ctrlKey || event.metaKey) return;
    if (event.key === "Home") {
      event.preventDefault();
      app.geometry = null;
      placeWindow(app);
      return;
    }
    const direction = directions.get(event.key);
    if (!direction) return;
    event.preventDefault();
    const step = event.shiftKey ? 48 : 16;
    adjustWindow(app, measureWindow(app), direction[0] * step, direction[1] * step, resize);
  });
}

function placeWindows() {
  for (const app of apps.values()) placeWindow(app);
}

function updateDesktop() {
  const { name, active, maximized } = workspaces.get(currentWorkspace);
  let visible = 0;
  let tiled = false;
  for (const [id, app] of apps) {
    const shown = app.workspace === currentWorkspace && app.state === "open" && (!maximized || maximized === id);
    showWindow(id, app, shown);
    if (shown) visible += 1;
    if (app.tile) app.window.dataset.tile = app.tile;
    else delete app.window.dataset.tile;
    if (shown && app.tile && !maximized) tiled = true;
    for (const button of app.window.querySelectorAll("[data-tile-side]")) {
      button.setAttribute("aria-pressed", String(button.dataset.tileSide === app.tile));
    }
    app.window.classList.toggle("focused", id === active);
    app.window.classList.toggle("maximized", id === maximized);
    app.dock.dataset.state = app.state;
    app.dock.setAttribute("aria-expanded", String(shown));
    const stateLabel = { open: "已打开", minimized: "已最小化", closed: "已关闭" };
    app.dock.setAttribute("aria-label", app.title.textContent + "，" + stateLabel[app.state]);
    const maximize = app.window.querySelector('[data-action="maximize"]');
    maximize.textContent = maximized === id ? "还原" : "最大化";
    maximize.setAttribute("aria-pressed", String(maximized === id));
  }
  desktop.classList.toggle("has-maximized", maximized !== null);
  desktop.classList.toggle("has-tiles", tiled);
  arrangeWindows();
  placeWindows();
  byId("empty-desktop").hidden = visible !== 0;
  byId("active-app").textContent = active ? apps.get(active).title.textContent : "桌面";
  byId("open-workspaces").textContent = "工作区 · " + name;
}

function focusApp(id) {
  const scope = workspaces.get(currentWorkspace);
  if (apps.get(id).window.hidden || scope.active === id) return;
  scope.active = id;
  updateDesktop();
}

function tileWindow(id, side) {
  const app = apps.get(id);
  const scope = workspaces.get(currentWorkspace);
  if (app.tile === side) {
    app.tile = null;
  } else {
    const occupant = Array.from(apps.values()).find(other => other.workspace === currentWorkspace && other.tile === side);
    if (occupant) occupant.tile = app.tile;
    app.tile = side;
  }
  scope.maximized = null;
  scope.active = id;
  updateDesktop();
}

function openWindow(id) {
  const app = apps.get(id);
  app.workspace ??= currentWorkspace;
  currentWorkspace = app.workspace;
  const scope = workspaces.get(currentWorkspace);
  if (scope.maximized !== id) scope.maximized = null;
  app.state = "open";
  scope.active = id;
  recentApps = [id, ...recentApps.filter(previous => previous !== id)].slice(0, 4);
  updateDesktop();
  app.title.focus();
}

function leaveWindowScope(id, scopeId) {
  const scope = workspaces.get(scopeId);
  if (scope.maximized === id) scope.maximized = null;
  if (scope.active === id) {
    scope.active = Array.from(apps).find(([, app]) => app.workspace === scopeId && app.state === "open")?.[0] ?? null;
  }
}

function switchWorkspace(id) {
  currentWorkspace = id;
  workspaceDialog.close();
  updateDesktop();
  const active = workspaces.get(id).active;
  (active ? apps.get(active).title : byId("open-workspaces")).focus();
}

function moveWindow(id, destination) {
  const app = apps.get(id);
  const source = app.workspace;
  if (source === destination || !workspaces.has(destination)) return;
  app.workspace = destination;
  if (app.tile && Array.from(apps.values()).some(other => other !== app && other.workspace === destination && other.tile === app.tile)) {
    app.tile = null;
  }
  leaveWindowScope(id, source);
  const scope = workspaces.get(destination);
  if (app.state === "open" && scope.active === null) scope.active = id;
  updateDesktop();
}

function exportLayout() {
  if (!layoutScope || !workspaceDialog.open) return;
  const ids = new Map(Array.from(workspaces.keys(), (id, index) => [id, index]));
  const windows = [];
  for (const [id, app] of apps) {
    if (app.state === "closed") continue;
    windows.push({ id, workspace: ids.get(app.workspace), state: app.state,
      tile: app.tile, geometry: app.geometry });
  }
  const layout = {
    version: 1, scope: layoutScope, current: ids.get(currentWorkspace),
    workspaces: Array.from(workspaces.values()), windows,
  };
  downloadFile(new Blob([JSON.stringify(layout)], { type: "application/json" }), LAYOUT_FILE_NAME, workspaceLayout);
}

function restoreLayout(layout) {
  for (const [id, app] of apps) {
    showWindow(id, app, false);
    app.state = "closed";
    app.workspace = app.tile = app.geometry = null;
  }
  cursors = [null];
  nextCursor = selectedTask = null;
  resetApplications();
  workspaces.clear();
  for (const [id, saved] of layout.workspaces.entries()) workspaces.set(id, saved);
  const unavailable = [];
  for (const saved of layout.windows) {
    const app = apps.get(saved.id);
    if (app.dock.hidden || app.dock.disabled) {
      unavailable.push(saved);
      continue;
    }
    app.state = saved.state;
    app.workspace = saved.workspace;
    app.tile = saved.tile;
    app.geometry = saved.geometry;
  }
  for (const saved of unavailable) leaveWindowScope(saved.id, saved.workspace);
  nextWorkspace = workspaces.size;
  switchWorkspace(layout.current);
  message(status, unavailable.length ? "已恢复布局。部分应用在此会话中不可用。" : "已恢复布局。");
}

async function importLayout() {
  const [file] = layoutFile.files;
  layoutFile.value = "";
  if (!file || !layoutScope || !workspaceDialog.open) return;
  const signal = sessionRequests.signal;
  const read = ++layoutRead;
  try {
    if (file.size > MAX_LAYOUT_BYTES) throw new Error("布局文件超过 8 KiB。");
    const text = await file.text();
    if (signal.aborted || read !== layoutRead || !workspaceDialog.open) return;
    const layout = decodeLayout(text, layoutScope, new Set(apps.keys()));
    restoreLayout(layout);
  } catch (error) {
    if (!signal.aborted && read === layoutRead && workspaceDialog.open) message(workspaceMessage, error.message, true);
  }
}

function renderWorkspaces() {
  const assigned = Array.from(apps.values(), app => app.workspace);
  workspaceList.replaceChildren();
  for (const [id, { name }] of workspaces) {
    const row = element("li");
    const select = element("button", name);
    select.type = "button";
    select.dataset.workspaceId = id;
    if (id === currentWorkspace) select.setAttribute("aria-current", "true");
    select.addEventListener("click", () => switchWorkspace(id));
    row.append(select);
    if (id !== 0 && !assigned.includes(id)) {
      const remove = element("button", "删除空工作区");
      remove.type = "button";
      remove.setAttribute("aria-label", "删除空工作区 " + name);
      remove.addEventListener("click", () => {
        workspaces.delete(id);
        if (id === currentWorkspace) currentWorkspace = 0;
        updateDesktop();
        renderWorkspaces();
        workspaceName.focus();
      });
      row.append(remove);
    }
    workspaceList.append(row);
  }
  workspaceWindows.replaceChildren();
  for (const [id, app] of apps) {
    if (app.workspace === null) continue;
    const title = app.title.textContent;
    const row = element("li");
    const activate = element("button", title + (app.state === "minimized" ? " · 已最小化" : ""));
    activate.type = "button";
    activate.addEventListener("click", () => {
      workspaceDialog.close();
      openWindow(id);
    });
    const destination = element("select");
    destination.setAttribute("aria-label", "移动 " + title + " 到工作区");
    destination.dataset.moveWindow = id;
    for (const [key, { name }] of workspaces) {
      const option = element("option", name);
      option.value = key;
      option.selected = key === app.workspace;
      destination.append(option);
    }
    destination.addEventListener("change", () => {
      moveWindow(id, Number(destination.value));
      renderWorkspaces();
      workspaceWindows.querySelector(`[data-move-window="${id}"]`)?.focus();
    });
    const move = element("label", "移动到");
    move.append(destination);
    row.append(activate, move);
    workspaceWindows.append(row);
  }
  byId("workspace-open-windows").hidden = workspaceWindows.childElementCount === 0;
}

function renderLauncher() {
  const query = launcherQuery.value.normalize("NFKC").trim().toLowerCase();
  const entries = [];
  for (const id of new Set([...recentApps, ...apps.keys()])) {
    const app = apps.get(id);
    if (app.dock.hidden || app.dock.disabled) continue;
    const name = app.title.textContent;
    if (!name.toLowerCase().includes(query) && !id.includes(query)) continue;
    const button = element("button", name);
    button.type = "button";
    button.addEventListener("click", () => {
      if (!bearer || app.dock.hidden || app.dock.disabled) return;
      launcher.close();
      openWindow(id);
    });
    const item = element("li");
    item.append(button);
    entries.push(item);
  }
  launcherApps.replaceChildren(...entries);
  byId("launcher-empty").hidden = entries.length !== 0;
}

function hideWindow(id, state) {
  const app = apps.get(id);
  const scopeId = app.workspace;
  if (scopeId === null) return;
  app.state = state;
  if (state === "closed") {
    app.tile = null;
    app.workspace = null;
    app.geometry = null;
  }
  if (id === "tasks" && state === "closed") {
    cursors = [null];
    nextCursor = selectedTask = null;
  }
  if (id === "applications" && state === "closed") resetApplications();
  if (id === "files" && state === "closed") files.reset();
  if (id === "chat" && state === "closed") chat.reset();
  if (id === "projects" && state === "closed") projects.reset();
  if (id === "agent-runtime" && state === "closed") agentRuntime.reset();
  leaveWindowScope(id, scopeId);
  updateDesktop();
  if (!workspace.hidden) {
    const { active } = workspaces.get(scopeId);
    if (active) apps.get(active).title.focus();
    else app.dock.focus();
  }
}

for (const [id, app] of apps) {
  const controls = byId("window-tools").content.cloneNode(true);
  app.moveHandle = controls.querySelector('[data-geometry="move"]');
  app.resizeHandle = controls.querySelector('[data-geometry="resize"]');
  app.resizeHandle.remove();
  app.window.append(app.resizeHandle);
  bindWindowGeometry(app, app.moveHandle, false);
  bindWindowGeometry(app, app.resizeHandle, true);
  for (const button of controls.querySelectorAll("[data-tile-side]")) {
    button.addEventListener("click", () => tileWindow(id, button.dataset.tileSide));
  }
  controls.querySelector('[data-action="refresh"]').addEventListener("click", () => {
    if (id === "node") loadNode();
    else if (id === "tasks") loadTasks();
    else if (id === "files") files.refresh();
    else if (id === "applications") loadApplications([null], selectedApplication, [null]);
    else if (id === "chat") chat.refresh();
    else if (id === "projects") projects.refresh();
    else agentRuntime.refresh();
  });
  controls.querySelector('[data-action="close"]').addEventListener("click", () => hideWindow(id, "closed"));
  controls.querySelector('[data-action="minimize"]').addEventListener("click", () => hideWindow(id, "minimized"));
  controls.querySelector('[data-action="maximize"]').addEventListener("click", () => {
    const scope = workspaces.get(currentWorkspace);
    scope.active = id;
    scope.maximized = scope.maximized === id ? null : id;
    updateDesktop();
  });
  app.window.querySelector("header").append(controls);
  app.window.addEventListener("focusin", () => focusApp(id));
  app.window.addEventListener("pointerdown", () => focusApp(id));
  app.dock.addEventListener("click", () => openWindow(id));
}
new ResizeObserver(placeWindows).observe(desktop);
wideDesktop.addEventListener("change", placeWindows);
desktop.addEventListener("scroll", placeWindows, { passive: true });

byId("skip-to-desktop").addEventListener("click", event => {
  event.preventDefault();
  const app = apps.get(workspaces.get(currentWorkspace).active);
  (app && !app.window.hidden ? app.title : desktop).focus();
});
byId("skip-to-dock").addEventListener("click", event => {
  event.preventDefault();
  apps.get("node").dock.focus();
});

byId("open-launcher").addEventListener("click", () => {
  if (!bearer || launcher.open) return;
  launcherQuery.value = "";
  renderLauncher();
  launcher.showModal();
  launcherQuery.focus();
});
byId("close-launcher").addEventListener("click", () => launcher.close());
launcherQuery.addEventListener("input", renderLauncher);
bindDialogTextInput(launcher, launcherQuery, () => {
  launcherApps.querySelector("button")?.click();
});

byId("open-workspaces").addEventListener("click", () => {
  if (!bearer || workspaceDialog.open) return;
  // A pending file read belongs to the dialog opening that started it.
  layoutRead += 1;
  message(workspaceMessage, "");
  renderWorkspaces();
  workspaceDialog.showModal();
  workspaceList.querySelector('[aria-current="true"]').focus();
});
byId("close-workspaces").addEventListener("click", () => workspaceDialog.close());
byId("export-layout").addEventListener("click", exportLayout);
byId("import-layout").addEventListener("click", () => {
  if (layoutScope && workspaceDialog.open) layoutFile.click();
});
layoutFile.addEventListener("change", importLayout);
bindDialogTextInput(workspaceDialog, workspaceName, () => {
  const name = normalizeWorkspaceName(workspaceName.value);
  if (!name || Array.from(workspaces.values()).some(scope => scope.name === name)) {
    message(workspaceMessage, "请输入 1–32 个字符且未使用的名称。", true);
    workspaceName.focus();
    return;
  }
  if (workspaces.size >= MAX_WORKSPACES) {
    message(workspaceMessage, "本次会话最多可打开 8 个工作区。", true);
    return;
  }
  const id = nextWorkspace++;
  workspaces.set(id, { name, active: null, maximized: null });
  workspaceName.value = "";
  switchWorkspace(id);
});

byId("pair-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const connect = byId("connect");
  if (connect.disabled) return;
  connect.disabled = true;
  message(byId("pair-message"), "正在连接…");
  const pairingSignal = sessionRequests.signal;
  const submitted = code.value.trim();
  code.value = "";
  try {
    const session = await request("/api/session", { code: submitted }, null);
    if (pairingSignal.aborted) return;
    bearer = session.token;
    layoutScope = /^[0-9a-f]{64}$/.test(session.layout_scope) ? session.layout_scope : null;
    workspaceLayout.hidden = !layoutScope;
    void observeSession(bearer);
    canCancelPending = session.cancel_pending_tasks === true;
    canManageApplications = session.manage_applications === true;
    files.capability(session.browse_files === true, session.preview_files === true,
      session.download_files === true, session.edit_files === true);
    resolver.hidden = session.observe_resolver !== true;
    pci.setVisible(session.observe_pci === true);
    usb.setVisible(session.observe_usb === true);
    flatpak.hidden = session.observe_flatpak !== true;
    flatpakDetailKinds = Object.keys(flatpakDetails).filter(kind => session["observe_flatpak_" + kind] === true);
    chat.capability(session.send_chat === true);
    projects.setReviewer(session.review_work_items === true ? session.principal_id : null);
    agentRuntime.capability(session.manage_agent_sessions === true);
    byId("principal").textContent = session.principal_id;
    pairing.hidden = true;
    workspace.hidden = false;
    updateDesktop();
    apps.get("node").dock.focus();
  } catch (error) {
    if (pairingSignal.aborted) return;
    message(byId("pair-message"), error.message, true);
    code.focus();
  } finally {
    connect.disabled = false;
  }
});

resolverRead.addEventListener("click", loadResolver);
pciRead.addEventListener("click", () => loadPci());
pciIncludeModule.addEventListener("change", clearPci);
pciPrevious.addEventListener("click", () => loadPci(pciCursors.slice(0, -1)));
pciNext.addEventListener("click", () => loadPci([...pciCursors, pciNextCursor]));
flatpakRead.addEventListener("click", () => loadFlatpak());
flatpakPrevious.addEventListener("click", () => loadFlatpak(flatpakCursors.slice(0, -1)));
flatpakNext.addEventListener("click", () => loadFlatpak([...flatpakCursors, nextFlatpakCursor]));

byId("close-task").addEventListener("click", () => {
  const current = taskRows.querySelector('button[aria-pressed="true"]');
  detailUpdate += 1;
  selectedTask = null;
  taskDetail.hidden = true;
  taskContent.replaceChildren();
  current?.setAttribute("aria-pressed", "false");
  current?.focus();
});
previous.addEventListener("click", () => loadTasks(cursors.slice(0, -1), null));
next.addEventListener("click", () => loadTasks([...cursors, nextCursor], null));
byId("applications-previous").addEventListener("click", () => loadApplications(applicationCursors.slice(0, -1), null));
byId("applications-next").addEventListener("click", () => loadApplications([...applicationCursors, nextApplicationCursor], null));
byId("releases-previous").addEventListener("click", () => loadReleases(selectedApplication, releaseCursors.slice(0, -1)));
byId("releases-next").addEventListener("click", () => loadReleases(selectedApplication, [...releaseCursors, nextReleaseCursor]));
byId("close-application").addEventListener("click", () => {
  const selected = applicationRows.querySelector('button[aria-pressed="true"]');
  selectedApplication = null;
  releaseCursors = [null];
  closeApplicationDetail();
  selected?.setAttribute("aria-pressed", "false");
  selected?.focus();
});
byId("logout").addEventListener("click", async () => {
  if (!bearer) return;
  const button = byId("logout");
  button.disabled = true;
  try {
    await request("/api/logout", {});
    leave("会话已断开。");
  } catch (error) {
    if (bearer) message(status, error.message, true);
  } finally {
    button.disabled = false;
  }
});

window.addEventListener("pagehide", () => {
  leave("请在终端重新启动 Shell。");
});
