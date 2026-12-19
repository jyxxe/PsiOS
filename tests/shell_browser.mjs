// Exercise the embedded pages through Chrome's private DevTools pipe.
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { existsSync, readFileSync, readSync, writeFileSync, writeSync } from "node:fs";
import { createHash } from "node:crypto";
import { join } from "node:path";
import { setTimeout as delay } from "node:timers/promises";

const input = JSON.parse(readFileSync(0, "utf8"));
const chrome = spawn(process.argv[2], [
  "--headless", "--disable-gpu", "--disable-dev-shm-usage", "--no-first-run",
  "--disable-background-networking", "--disable-sync", "--disable-extensions",
  "--disable-component-update", "--no-default-browser-check", "--password-store=basic",
  "--remote-debugging-pipe", "--user-data-dir=" + input.profile, "about:blank",
], { stdio: ["ignore", "ignore", "inherit", "pipe", "pipe"] });

const [, , , commands, replies] = chrome.stdio;
const pending = new Map();
const requests = [];
const exceptions = [];
let editResponse;
let applicationActionResponse;
let nextId = 0;
let sessionId;
let buffer = "";

function close(error) {
  for (const { reject } of pending.values()) reject(error);
  pending.clear();
}
chrome.on("error", close);
chrome.on("exit", (code) => close(new Error("Chrome stopped with exit code " + code)));
commands.on("error", close);
replies.on("error", close);

replies.setEncoding("utf8").on("data", (chunk) => {
  const frames = (buffer + chunk).split("\0");
  buffer = frames.pop();
  for (const frame of frames) {
    if (!frame) continue;
    const message = JSON.parse(frame);
    const waiter = pending.get(message.id);
    if (waiter) {
      pending.delete(message.id);
      if (message.error) waiter.reject(new Error(message.error.message));
      else waiter.resolve(message.result);
    }
    if (message.method === "Network.requestWillBeSent") {
      requests.push(message.params.request.url);
    } else if (message.method === "Network.responseReceived" && input.fileEdit &&
               new URL(message.params.response.url).pathname === "/api/volume-edit") {
      editResponse = message.params;
    } else if (message.method === "Network.responseReceived" && input.applicationAction &&
               new URL(message.params.response.url).pathname === "/api/application-action") {
      applicationActionResponse = message.params;
    } else if (message.method === "Runtime.exceptionThrown") {
      exceptions.push(message.params.exceptionDetails.text);
    }
  }
});

function send(method, params = {}, timeout = 8_000) {
  const id = ++nextId;
  return new Promise((resolve, reject) => {
    const deadline = setTimeout(() => {
      pending.delete(id);
      reject(new Error("DevTools command timed out: " + method));
    }, timeout);
    pending.set(id, {
      resolve: (value) => { clearTimeout(deadline); resolve(value); },
      reject: (error) => { clearTimeout(deadline); reject(error); },
    });
    commands.write(JSON.stringify({ id, sessionId, method, params }) + "\0");
  });
}

async function evaluate(expression) {
  const result = await send("Runtime.evaluate", { expression, returnByValue: true });
  assert.ok(!result.exceptionDetails, "Chrome could not evaluate the test expression");
  return result.result.value;
}

async function waitFor(description, expression) {
  for (let attempt = 0; attempt < 160; attempt += 1) {
    if (await evaluate(expression)) return;
    await delay(50);
  }
  throw new Error("Timed out waiting for " + description);
}

function click(selector) {
  return evaluate("document.querySelector(" + JSON.stringify(selector) + ").click()");
}

async function keyboardActivate(selector, useSpace = false) {
  if (selector) await evaluate("document.querySelector(" + JSON.stringify(selector) + ").focus()");
  const key = useSpace ? { key: " ", code: "Space", windowsVirtualKeyCode: 32 }
    : { key: "Enter", code: "Enter", windowsVirtualKeyCode: 13 };
  const text = useSpace ? " " : "\r";
  await send("Input.dispatchKeyEvent", { type: "keyDown", ...key, text, unmodifiedText: text });
  await send("Input.dispatchKeyEvent", { type: "keyUp", ...key });
}

async function composeText(selector, text) {
  const input = "document.querySelector(" + JSON.stringify(selector) + ")";
  await evaluate(input + ".focus()");
  await send("Input.imeSetComposition", { text, selectionStart: text.length, selectionEnd: text.length });
  await waitFor("provisional input", input + ".value === " + JSON.stringify(text));
}

async function escape() {
  await send("Input.dispatchKeyEvent", { type: "rawKeyDown", key: "Escape", code: "Escape", windowsVirtualKeyCode: 27 });
  await send("Input.dispatchKeyEvent", { type: "keyUp", key: "Escape", code: "Escape", windowsVirtualKeyCode: 27 });
}

async function endComposition() {
  await send("Input.imeSetComposition", { text: "", selectionStart: 0, selectionEnd: 0 });
}

async function selectTask(id) {
  const selector = '#task-rows button[data-task-id="' + id + '"]';
  const visible = 'document.querySelector(' + JSON.stringify(selector) + ') !== null';
  if (!await evaluate(visible)) {
    await click(await evaluate('document.getElementById("next").disabled') ? "#previous" : "#next");
    await waitFor("page containing the requested task", visible);
  }
  await click(selector);
}

async function verifyDownload(digest, selector = "#download-artifact") {
  await click(selector);
  const saved = join(input.downloads, "psios-" + digest.slice("sha256:".length) + ".bin");
  for (let attempt = 0; attempt < 160 && !existsSync(saved); attempt += 1) await delay(50);
  const bytes = readFileSync(saved);
  assert.equal("sha256:" + createHash("sha256").update(bytes).digest("hex"), digest);
  return bytes;
}

async function verifyNodeResolver() {
  await keyboardActivate("#nav-node");
  const node = 'document.getElementById("node-view").textContent.includes(' + JSON.stringify(input.node) + ')';
  await waitFor("node observation", node);
  assert.ok(await evaluate('!document.getElementById("node-resolver").hidden'));
  await keyboardActivate("#node-resolver-read");
  await waitFor("resolver observation boot", 'document.getElementById("node-resolver-view").textContent.includes(' +
    JSON.stringify(input.boot) + ')');
  await keyboardActivate('#window-node [data-action="minimize"]');
  assert.ok(await evaluate('document.getElementById("node-resolver-view").textContent === ""'));
  writeSync(input.control_fd, Buffer.from("R"));
  const reply = Buffer.alloc(1);
  assert.equal(readSync(input.control_fd, reply), 1);
  assert.equal(reply.toString(), "K");
  await keyboardActivate("#nav-node");
  await waitFor("node remains available", node);
  await keyboardActivate("#node-resolver-read");
  await waitFor("revoked resolver observation", 'document.getElementById("node-resolver-status").classList.contains("error")');
  assert.ok(await evaluate('document.getElementById("node-resolver-view").textContent === ""'));
  await click("#logout");
  await waitFor("cleared resolver", 'document.getElementById("workspace").hidden && document.getElementById("node-resolver").hidden');
  assert.deepEqual(exceptions, []);
  assert.ok(requests.every(url => new URL(url).origin === input.origin));
}

async function verifyNodePci() {
  await keyboardActivate("#nav-node");
  const address = value => 'document.querySelector("#node-pci-rows th")?.textContent === ' + JSON.stringify(value);
  assert.ok(await evaluate('!document.querySelector("#node-pci").hidden'));
  await keyboardActivate("#node-pci-read");
  await waitFor("observed PCI device", address(input.devices[0].address));
  assert.ok(await evaluate('document.querySelector("#node-pci-module-column").hidden && !document.querySelector(".pci-driver-module")'));
  await keyboardActivate("#node-pci-include-module", true);
  assert.ok(await evaluate('!document.querySelector("#node-pci-rows th") && document.querySelector("#node-pci-next").disabled'));
  await keyboardActivate("#node-pci-read");
  const modules = 'Array.from(document.querySelectorAll(".pci-driver-module"), cell => cell.textContent)';
  const checkModules = (start, end) => input.devices.slice(start, end).map(device => device.driver_module ?? "—");
  await waitFor("PCI page with module attribution", address(input.devices[0].address));
  assert.ok(await evaluate('!document.querySelector("#node-pci-module-column").hidden'));
  assert.deepEqual(await evaluate(modules), checkModules(0, 6));
  if (input.devices.length > 6) {
    await keyboardActivate("#node-pci-next");
    await waitFor("next PCI page", address(input.devices[6].address));
    assert.deepEqual(await evaluate(modules), checkModules(6, 12));
    await keyboardActivate("#node-pci-prev");
    await waitFor("first PCI page", address(input.devices[0].address));
    assert.deepEqual(await evaluate(modules), checkModules(0, 6));
  }
  await keyboardActivate('#window-node [data-action="minimize"]');
  assert.ok(await evaluate('!document.querySelector("#node-pci-rows th") && !document.querySelector("#node-pci-meta").textContent'));
  writeSync(input.control_fd, Buffer.from("R"));
  const reply = Buffer.alloc(1);
  assert.equal(readSync(input.control_fd, reply), 1);
  assert.equal(reply.toString(), "K");
  await keyboardActivate("#nav-node");
  await keyboardActivate("#node-pci-read");
  await waitFor("revoked PCI grant", 'document.querySelector("#node-pci-status").classList.contains("error")');
  assert.ok(await evaluate('!document.querySelector("#node-pci-rows th")'));
  await click("#logout");
  await waitFor("cleared PCI session", 'document.querySelector("#workspace").hidden && document.querySelector("#node-pci").hidden');
  assert.ok(await evaluate('!document.querySelector("#node-pci-include-module").checked'));
}

async function verifyNodeFlatpak() {
  await keyboardActivate("#nav-node");
  await waitFor("Flatpak panel", '!document.getElementById("node-flatpak").hidden');
  await keyboardActivate("#node-flatpak-read");
  const text = 'document.getElementById("node-flatpak-view").textContent';
  const context = 'document.getElementById("node-flatpak-context-view").textContent';
  const runtime = 'document.getElementById("node-flatpak-runtime-view").textContent';
  const expected = input.nodeFlatpak.flatMap(app => [app.reference, app.origin, app.commit]);
  const catalog = JSON.stringify(expected) + ".every(value => " + text + ".includes(value))";
  await waitFor("real installed Flatpak apps", catalog);
  const app = input.nodeFlatpak[0];
  const details = "#node-flatpak-view [data-flatpak-ref=" + JSON.stringify(app.reference) + "]";
  const contextButton = details + '[data-flatpak-detail="context"]';
  const runtimeButton = details + '[data-flatpak-detail="runtime"]';
  if (input.flatpakContext) {
    await keyboardActivate(contextButton);
    const words = ["wayland;", "xdg-documents:ro;", "org.freedesktop.Notifications"];
    await waitFor("real static permissions", JSON.stringify(words) + ".every(value => " + context + ".includes(value))");
    assert.ok(await evaluate("!" + context + '.includes("hidden-sample")'));
  }
  if (input.flatpakRuntime) {
    await keyboardActivate(runtimeButton);
    const values = [app.reference, app.commit, input.flatpakRuntime.reference, input.flatpakRuntime.commit];
    await waitFor("exact installed Flatpak runtime", JSON.stringify(values) + ".every(value => " + runtime + ".includes(value))");
    assert.ok(await evaluate(context + ' === ""'));
  }
  await keyboardActivate('#window-node [data-action="minimize"]');
  assert.ok(await evaluate(text + ' === ""'));
  assert.ok(await evaluate(context + ' === ""'));
  assert.ok(await evaluate(runtime + ' === ""'));
  writeSync(input.control_fd, Buffer.from("R"));
  const reply = Buffer.alloc(1);
  assert.equal(readSync(input.control_fd, reply), 1);
  assert.equal(reply.toString(), "K");
  await keyboardActivate("#nav-node");
  await keyboardActivate("#node-flatpak-read");
  if (input.flatpakRuntime) {
    await waitFor("Flatpak catalog remains authorized", catalog);
    await keyboardActivate(runtimeButton);
    await waitFor("revoked Flatpak runtime", 'document.getElementById("node-flatpak-runtime-status").classList.contains("error")');
    assert.ok(await evaluate(runtime + ' === ""'));
    await keyboardActivate(contextButton);
    await waitFor("Flatpak context remains authorized", context + '.includes("wayland;")');
    assert.ok(await evaluate('document.getElementById("node-flatpak-runtime").hidden'));
  } else if (input.flatpakContext) {
    await waitFor("Flatpak catalog remains authorized", catalog);
    await keyboardActivate(contextButton);
    await waitFor("revoked Flatpak context", 'document.getElementById("node-flatpak-context-status").classList.contains("error")');
    assert.ok(await evaluate(context + ' === ""'));
  } else {
    await waitFor("revoked Flatpak observation", 'document.getElementById("node-flatpak-status").classList.contains("error")');
    assert.ok(await evaluate(text + ' === ""'));
  }
  await click("#logout");
  await waitFor("cleared Flatpak panel", 'document.getElementById("workspace").hidden && document.getElementById("node-flatpak").hidden');
  assert.deepEqual(exceptions, []);
  assert.ok(requests.every(url => new URL(url).origin === input.origin));
}

async function createWorkspace(name, checkComposition = false) {
  await keyboardActivate("#open-workspaces");
  await evaluate('document.getElementById("workspace-name").focus()');
  if (checkComposition) {
    const count = 'document.querySelectorAll("#workspace-list [data-workspace-id]").length';
    const before = await evaluate(count);
    await composeText("#workspace-name", name);
    await escape();
    assert.ok(await evaluate('document.getElementById("workspaces").open && document.activeElement.id === "workspace-name"'));
    await endComposition();
    await composeText("#workspace-name", name);
    await keyboardActivate("#workspace-name");
    assert.equal(await evaluate(count), before);
    assert.ok(await evaluate('document.getElementById("workspaces").open && document.activeElement.id === "workspace-name"'));
    await endComposition();
    await evaluate('document.getElementById("workspace-name").select()');
  }
  await send("Input.insertText", { text: name });
  await keyboardActivate("#workspace-name");
}

async function verifyWindowGeometry() {
  const viewport = { width: 1280, height: 860, deviceScaleFactor: 1, mobile: false };
  await send("Emulation.setDeviceMetricsOverride", viewport);
  const window = "#window-node";
  const move = window + ' [data-geometry="move"]';
  const resize = window + ' [data-geometry="resize"]';
  const rectangle = selector => evaluate(
    "document.querySelector(" + JSON.stringify(selector) + ").getBoundingClientRect().toJSON()"
  );
  async function key(selector, key, windowsVirtualKeyCode, modifiers = 0) {
    await evaluate("document.querySelector(" + JSON.stringify(selector) + ").focus()");
    await send("Input.dispatchKeyEvent", { type: "rawKeyDown", key, code: key, windowsVirtualKeyCode, modifiers });
    await send("Input.dispatchKeyEvent", { type: "keyUp", key, code: key, windowsVirtualKeyCode, modifiers });
  }
  async function drag(selector, dx, dy) {
    const rect = await rectangle(selector);
    const x = rect.left + rect.width / 2;
    const y = rect.top + rect.height / 2;
    await send("Input.dispatchMouseEvent", { type: "mousePressed", x, y, button: "left", buttons: 1, clickCount: 1 });
    await send("Input.dispatchMouseEvent", { type: "mouseMoved", x: x + dx, y: y + dy, button: "left", buttons: 1 });
    await send("Input.dispatchMouseEvent", { type: "mouseReleased", x: x + dx, y: y + dy, button: "left" });
  }
  function near(actual, expected) {
    assert.ok(Math.abs(actual - expected) < 1, `expected ${expected}, got ${actual}`);
  }
  await keyboardActivate("#nav-node");
  await waitFor("node loaded before window layout changes", 'document.getElementById("node-view").textContent.includes(' +
    JSON.stringify(input.node) + ")");
  const before = await rectangle(window);
  await key(resize, "ArrowLeft", 37);
  let resized = await rectangle(window);
  near(resized.width, before.width - 16);
  near(resized.x, before.x);
  await drag(resize, -120, -80);
  const smaller = await rectangle(window);
  near(smaller.width, resized.width - 120);
  near(smaller.x, resized.x);
  assert.ok(smaller.height <= resized.height);

  await drag(move, 40, 30);
  const dragged = await rectangle(window);
  near(dragged.x, smaller.x + 40);
  near(dragged.y, smaller.y + 30);
  await key(move, "ArrowDown", 40);
  const placed = await rectangle(window);
  near(placed.y, dragged.y + 16);
  near(placed.width, smaller.width);
  await key(move, "ArrowLeft", 37, 8);
  near((await rectangle(window)).x, placed.x - 48);
  await key(move, "ArrowRight", 39, 8);
  near((await rectangle(window)).x, placed.x);

  const frontWindow = `(() => {
    const node = document.getElementById("window-node").getBoundingClientRect();
    const tasks = document.getElementById("window-tasks").getBoundingClientRect();
    const left = Math.max(node.left, tasks.left);
    const right = Math.min(node.right, tasks.right);
    const top = Math.max(node.top, tasks.top);
    const bottom = Math.min(node.bottom, tasks.bottom);
    if (right <= left || bottom <= top) return null;
    return document.elementFromPoint((left + right) / 2, (top + bottom) / 2)?.closest(".app-window")?.id;
  })()`;
  await keyboardActivate("#nav-tasks");
  assert.equal(await evaluate(frontWindow), "window-tasks");
  await keyboardActivate("#nav-node");
  assert.equal(await evaluate(frontWindow), "window-node");
  await keyboardActivate('#window-tasks [data-tile-side="right"]');
  near((await rectangle(window)).x, placed.x);
  await keyboardActivate('#window-tasks [data-tile-side="right"]');
  await keyboardActivate('#window-tasks [data-action="close"]');
  await keyboardActivate(window + ' [data-tile-side="left"]');
  assert.ok(await evaluate('document.querySelector("#window-node").dataset.tile === "left" && ' +
    'document.querySelector("#window-node [data-geometry=resize]").hidden'));
  await keyboardActivate(window + ' [data-tile-side="left"]');
  near((await rectangle(window)).x, placed.x);
  await keyboardActivate(window + ' [data-action="maximize"]');
  assert.ok(await evaluate('document.querySelector("#window-node").classList.contains("maximized") && ' +
    'document.querySelector("#window-node [data-geometry=move]").hidden'));
  await keyboardActivate(window + ' [data-action="maximize"]');
  near((await rectangle(window)).width, placed.width);
  await keyboardActivate(window + ' [data-action="minimize"]');
  await keyboardActivate("#nav-node");
  near((await rectangle(window)).y, placed.y);

  await createWorkspace("设备");
  assert.ok(await evaluate('document.querySelector("#window-node").hidden && ' +
    '!document.querySelector("#window-node").style.getPropertyValue("--window-width")'));
  await keyboardActivate("#open-workspaces");
  await keyboardActivate('#workspace-list [data-workspace-id="0"]');
  near((await rectangle(window)).x, placed.x);
  await keyboardActivate("#open-workspaces");
  const destination = '#workspace-windows [data-move-window="node"]';
  await key(destination, "End", 35);
  await waitFor("floating window moved to the second workspace",
    'document.querySelector("#window-node").hidden && document.querySelector(' + JSON.stringify(destination) + ').value === "1"');
  await keyboardActivate('#workspace-list [data-workspace-id="1"]');
  near((await rectangle(window)).x, placed.x);
  near((await rectangle(window)).width, placed.width);

  async function setViewport(size) {
    await send("Emulation.setDeviceMetricsOverride", size);
    await waitFor("updated viewport", `innerWidth === ${size.width} && innerHeight === ${size.height}`);
    // ResizeObserver runs during rendering. Sample the rectangle on the following frame.
    await send("Runtime.evaluate", { awaitPromise: true,
      expression: "new Promise(done => requestAnimationFrame(() => requestAnimationFrame(() => done(true))))" });
  }
  function floatingRect() {
    return evaluate(`(() => {
      const desktop = document.getElementById("desktop");
      const area = desktop.getBoundingClientRect();
      const rect = document.getElementById("window-node").getBoundingClientRect();
      return { x: rect.left - area.left, y: rect.top - area.top, width: rect.width, height: rect.height,
        availableWidth: desktop.clientWidth, availableHeight: desktop.clientHeight };
    })()`);
  }
  function sameRect(actual, expected) {
    for (const field of ["x", "y", "width", "height"]) near(actual[field], expected[field]);
  }

  const preferred = await floatingRect();
  const compact = { ...viewport, width: 820, height: 490 };
  await setViewport(compact);
  const fitted = await floatingRect();
  assert.ok(fitted.width < preferred.width);
  assert.ok(fitted.x >= 0 && fitted.y >= 0 && fitted.x + fitted.width <= fitted.availableWidth + 1 &&
    fitted.y + fitted.height <= fitted.availableHeight + 1);
  await setViewport({ ...viewport, width: 360, height: 800 });
  assert.ok(await evaluate('!document.querySelector("#window-node").classList.contains("floating") && ' +
    'document.querySelector("#window-node [data-geometry=resize]").hidden'));
  const narrow = await evaluate("({client: document.documentElement.clientWidth, scroll: document.documentElement.scrollWidth})");
  assert.equal(narrow.scroll, narrow.client, "stacked layout must fit without horizontal scrolling");
  await setViewport(viewport);
  assert.ok(await evaluate('document.querySelector("#window-node").classList.contains("floating")'));
  sameRect(await floatingRect(), preferred);

  await setViewport(compact);
  const beforeEdit = await floatingRect();
  await key(resize, "ArrowLeft", 37);
  await key(move, "ArrowRight", 39, 8);
  const adjusted = await floatingRect();
  near(adjusted.width, beforeEdit.width - 16);
  near(adjusted.x + adjusted.width, adjusted.availableWidth);
  await setViewport(viewport);
  sameRect(await floatingRect(), adjusted);
  await key(resize, "Home", 36);
  assert.ok(await evaluate('!document.querySelector("#window-node").classList.contains("floating")'));
  await key(resize, "ArrowLeft", 37);
  assert.ok(await evaluate('document.querySelector("#window-node").classList.contains("floating")'));
  await keyboardActivate(window + ' [data-action="close"]');
  await keyboardActivate("#nav-node");
  assert.ok(await evaluate('!document.querySelector("#window-node").classList.contains("floating")'));
  await keyboardActivate("#logout");
  await waitFor("cleared geometry on logout", 'document.getElementById("workspace").hidden && ' +
    '!document.querySelector("#window-node").style.getPropertyValue("--window-width")');
  assert.deepEqual(exceptions, []);
  assert.ok(requests.every(url => new URL(url).origin === input.origin));
}

async function verifyNamedWorkspaces() {
  const active = () => evaluate("document.activeElement.id");
  async function backTab() {
    await send("Input.dispatchKeyEvent", { type: "rawKeyDown", key: "Tab", code: "Tab", windowsVirtualKeyCode: 9, modifiers: 8 });
    await send("Input.dispatchKeyEvent", { type: "keyUp", key: "Tab", code: "Tab", windowsVirtualKeyCode: 9, modifiers: 8 });
  }
  await evaluate('document.getElementById("open-launcher").focus()');
  await backTab();
  assert.equal(await active(), "skip-to-dock");
  await backTab();
  assert.equal(await active(), "skip-to-desktop");
  assert.ok(await evaluate('document.activeElement.getBoundingClientRect().width > 44'));
  await keyboardActivate("#skip-to-desktop");
  assert.equal(await active(), "desktop");

  await keyboardActivate("#nav-tasks");
  await waitFor("first workspace task", 'document.querySelector("#task-rows button") !== null');
  await keyboardActivate('#window-tasks [data-tile-side="left"]');
  await createWorkspace("运维", true);
  assert.ok(await evaluate(`document.querySelector("#window-tasks").hidden &&
    document.querySelector("#task-rows").children.length === 0 &&
    document.querySelector("#open-workspaces").textContent.includes("运维")`));
  await keyboardActivate("#nav-node");
  await waitFor("second workspace node", 'document.getElementById("node-view").textContent.includes(' +
    JSON.stringify(input.node) + ')');
  await keyboardActivate('#window-node [data-tile-side="left"]');
  await keyboardActivate('#window-node [data-action="maximize"]');

  await keyboardActivate("#open-workspaces");
  assert.equal(await evaluate('document.activeElement.getAttribute("aria-current")'), "true");
  assert.equal(await evaluate('document.querySelectorAll("#workspace-list [aria-label]").length'), 0);
  await keyboardActivate('#workspace-list [data-workspace-id="0"]');
  assert.ok(await evaluate(`document.activeElement.id === "title-tasks" &&
    document.querySelector("#window-tasks").dataset.tile === "left" &&
    document.querySelector("#window-node").hidden && document.querySelector("#node-view").textContent === ""`));
  await keyboardActivate("#skip-to-desktop");
  assert.equal(await active(), "title-tasks");
  await keyboardActivate("#nav-node");
  assert.ok(await evaluate(`document.activeElement.id === "title-node" &&
    document.querySelector("#window-node").classList.contains("maximized") &&
    document.querySelector("#open-workspaces").textContent.includes("运维")`));

  await keyboardActivate("#open-workspaces");
  const move = '#workspace-windows [data-move-window="node"]';
  await evaluate(`document.querySelector(${JSON.stringify(move)}).focus()`);
  await send("Input.dispatchKeyEvent", { type: "rawKeyDown", key: "Home", code: "Home", windowsVirtualKeyCode: 36 });
  await send("Input.dispatchKeyEvent", { type: "keyUp", key: "Home", code: "Home", windowsVirtualKeyCode: 36 });
  await waitFor("moved node window", `document.querySelector(${JSON.stringify(move)}).value === "0" &&
    document.querySelector("#window-node").hidden && !document.querySelector("#desktop").classList.contains("has-maximized")`);
  await keyboardActivate('#workspace-list [data-workspace-id="0"]');
  assert.ok(await evaluate(`!document.querySelector("#window-node").hidden &&
    !document.querySelector("#window-node").hasAttribute("data-tile") &&
    document.querySelector("#window-tasks").dataset.tile === "left"`));
  await keyboardActivate('#window-node [data-action="minimize"]');
  await createWorkspace("运维");
  assert.ok(await evaluate('document.getElementById("workspaces").open && document.getElementById("workspace-message").classList.contains("error")'));
  await keyboardActivate('#workspace-list button[aria-label="删除空工作区 运维"]');
  assert.equal(await evaluate('document.querySelectorAll("#workspace-list [data-workspace-id]").length'), 1);
  await keyboardActivate('#workspace-windows li:has([data-move-window="node"]) button');
  await waitFor("restored node window", 'document.activeElement.id === "title-node" && document.querySelector("#node-view").textContent.includes(' +
    JSON.stringify(input.node) + ')');

  await send("Emulation.setDeviceMetricsOverride", {
    width: 360, height: 800, screenWidth: 360, screenHeight: 800, deviceScaleFactor: 1, mobile: true,
  });
  await keyboardActivate("#open-workspaces");
  assert.equal(await evaluate("document.documentElement.scrollWidth"), 360);
  await escape();
  await waitFor("workspace dialog focus restored", '!document.getElementById("workspaces").open && document.activeElement.id === "open-workspaces"');
  await keyboardActivate("#skip-to-desktop");
  assert.equal(await active(), "title-node");
  await keyboardActivate("#skip-to-dock");
  assert.equal(await active(), "nav-node");
  assert.equal(await evaluate("location.hash"), "");
  await keyboardActivate("#logout");
  await waitFor("workspace data cleared", 'document.getElementById("workspace").hidden && ' +
    'document.getElementById("workspace-list").childElementCount === 0 && ' +
    'document.getElementById("workspace-windows").childElementCount === 0 && !document.getElementById("workspace-name").value');
  assert.deepEqual(exceptions, []);
  assert.ok(requests.every(url => new URL(url).origin === input.origin));
}

async function verifyRevokedWindow() {
  await click("#nav-node");
  await waitFor("permitted node inventory", 'document.querySelector("#node-view").textContent.includes(' + JSON.stringify(input.node) + ')');
  await click("#nav-tasks");
  await waitFor("agent's own task", 'document.querySelector("#task-rows button") !== null');
  await selectTask(input.task);
  await waitFor("completed Task", 'document.querySelector("#task-content").textContent.includes("成功")');
  const cover = '#window-tasks [data-action="maximize"]';
  if (input.windowTransition === "workspace") await createWorkspace("隔离观测");
  else await keyboardActivate(input.windowTransition === "cover" ? cover : '#window-node [data-action="minimize"]');
  assert.ok(await evaluate('document.querySelector("#node-view").textContent === ""'));
  writeSync(input.control_fd, Buffer.from("R"));
  const reply = Buffer.alloc(1);
  assert.equal(readSync(input.control_fd, reply), 1);
  assert.equal(reply.toString(), "K");
  await keyboardActivate(input.windowTransition === "cover" ? cover : "#nav-node");
  await waitFor("refused inventory after restoration", 'document.querySelector("#status-node").classList.contains("error")');
  assert.ok(await evaluate('document.querySelector("#node-view").textContent === "" && !document.querySelector("#window-tasks").hidden && ' +
    'document.querySelector("#task-content").textContent.includes(' + JSON.stringify(input.task) + ')'));
  await click("#logout");
  await waitFor("cleared desktop", 'document.querySelector("#workspace").hidden && document.querySelector("#task-content").textContent === ""');
  assert.deepEqual(exceptions, []);
  assert.ok(requests.every(url => new URL(url).origin === input.origin));
}

async function verifyFiles() {
  await send("Emulation.setDeviceMetricsOverride", {
    width: 360, height: 800, screenWidth: 360, screenHeight: 800, deviceScaleFactor: 1, mobile: true,
  });
  assert.ok(await evaluate('!document.getElementById("nav-files").hidden'));
  await keyboardActivate("#open-launcher");
  await send("Input.insertText", { text: "files" });
  assert.deepEqual(await evaluate('Array.from(document.querySelectorAll("#launcher-apps button"), button => button.textContent)'), ["文件"]);
  await keyboardActivate("#launcher-query");
  await waitFor("directory first page", 'document.querySelectorAll("#files-rows tr").length === 32');
  assert.ok(await evaluate('document.getElementById("files-path").textContent === "/" && ' +
    'document.getElementById("files-previous").disabled && !document.getElementById("files-next").disabled'));
  assert.equal(await evaluate('document.querySelectorAll("#files-rows button").length'), 1);
  const entries = element => 'document.getElementById("files-rows").textContent.includes(' + JSON.stringify(element) + ')';
  assert.ok(await evaluate(entries("host-link")));
  await keyboardActivate("#files-next");
  await waitFor("directory second page", entries("item-35.txt"));
  assert.ok(await evaluate('document.getElementById("files-next").disabled && document.activeElement.id === "files-path"'));
  await keyboardActivate('#window-files [data-action="minimize"]');
  await keyboardActivate("#nav-files");
  await waitFor("restored directory second page", entries("item-35.txt"));
  assert.ok(await evaluate('document.getElementById("files-next").disabled && ' +
    '!document.getElementById("files-previous").disabled'));
  await keyboardActivate('#window-files [data-action="refresh"]');
  await waitFor("refreshed directory keeps its page", entries("item-35.txt"));
  assert.ok(await evaluate('document.getElementById("files-path").textContent === "/" && ' +
    'document.getElementById("files-next").disabled && !document.getElementById("files-previous").disabled'));
  await keyboardActivate("#files-previous");
  await waitFor("directory return", 'document.querySelector("#files-rows button")?.textContent === "documents"');
  await keyboardActivate('#window-files [data-action="refresh"]');
  await waitFor("refreshed first page", 'document.querySelector("#files-rows button")?.textContent === "documents" && ' +
    'document.getElementById("files-previous").disabled');
  await keyboardActivate("#files-rows button");
  await waitFor("nested folder entries", entries("会议记录.txt"));
  assert.ok(await evaluate('document.getElementById("files-path").textContent === "/documents" && ' +
    'document.activeElement.id === "files-path" && !document.body.textContent.includes("private file contents")'));
  assert.equal(await evaluate("document.documentElement.scrollWidth"), 360);
  await keyboardActivate("#files-parent");
  await waitFor("parent directory", entries("host-link"));
  await keyboardActivate("#files-rows button");
  await waitFor("nested folder restored", entries("会议记录.txt"));
  await keyboardActivate("#files-parent");
  await waitFor("root directory restored", entries("host-link"));
  await keyboardActivate("#files-next");
  await waitFor("second page before the change", entries("item-35.txt"));
  writeSync(input.control_fd, Buffer.from("M"));
  const changed = Buffer.alloc(1);
  assert.equal(readSync(input.control_fd, changed), 1);
  assert.equal(changed.toString(), "K");
  await keyboardActivate('#window-files [data-action="refresh"]');
  await waitFor("changed directory conflict", 'document.getElementById("status-files").classList.contains("error")');
  assert.ok(await evaluate('document.getElementById("files-rows").textContent === ""'));
  await keyboardActivate('#window-files [data-action="refresh"]');
  await waitFor("conflict refresh reads the first page", entries("added.txt"));
  assert.ok(await evaluate('document.getElementById("files-path").textContent === "/" && ' +
    'document.getElementById("files-previous").disabled && !document.getElementById("files-next").disabled'));
  await keyboardActivate('#window-files [data-action="minimize"]');
  assert.ok(await evaluate('document.getElementById("files-rows").textContent === "" && ' +
    'document.getElementById("files-path").textContent === ""'));
  writeSync(input.control_fd, Buffer.from("R"));
  const reply = Buffer.alloc(1);
  assert.equal(readSync(input.control_fd, reply), 1);
  assert.equal(reply.toString(), "K");
  await keyboardActivate("#nav-files");
  await waitFor("revoked directory", 'document.getElementById("status-files").classList.contains("error")');
  assert.ok(await evaluate('document.getElementById("files-rows").textContent === ""'));
  await click("#logout");
  await waitFor("cleared file browser", 'document.getElementById("workspace").hidden && document.getElementById("nav-files").hidden');
  assert.deepEqual(exceptions, []);
  assert.ok(requests.every(url => new URL(url).origin === input.origin));
}

async function verifyFileDownload() {
  await keyboardActivate("#nav-files");
  await waitFor("volume directory", 'document.querySelector("#files-rows tr:first-child button")?.textContent === "documents"');
  await keyboardActivate("#files-rows tr:first-child button");
  const selector = '#files-rows button[aria-label="下载 binary.bin"]';
  await waitFor("binary file download action", 'document.querySelector(' + JSON.stringify(selector) + ') !== null');
  assert.equal((await verifyDownload(input.digest, selector)).length, 128 * 1024);
  assert.ok(await evaluate('document.getElementById("files-preview").hidden'));
  assert.ok(!requests.some(url => new URL(url).pathname === "/api/volume-preview"));
  await keyboardActivate("#logout");
  await waitFor("cleared file downloads", 'document.getElementById("workspace").hidden && document.getElementById("files-rows").children.length === 0');
  assert.deepEqual(exceptions, []);
  assert.ok(requests.every(url => new URL(url).origin === input.origin));
}

async function verifyFilePreview() {
  await send("Emulation.setDeviceMetricsOverride", {
    width: 360, height: 800, screenWidth: 360, screenHeight: 800, deviceScaleFactor: 1, mobile: true,
  });
  await keyboardActivate("#nav-files");
  await waitFor("root directory", 'document.querySelector("#files-rows button")?.textContent === "documents"');
  await keyboardActivate("#files-rows button");
  await waitFor("three previewable files", 'document.querySelectorAll("#files-rows button").length === 3');
  const file = index => "#files-rows tr:nth-child(" + index + ") button";
  await keyboardActivate(file(1));
  await waitFor("invalid UTF-8 feedback", 'document.getElementById("files-preview-status").classList.contains("error")');
  assert.ok(await evaluate('document.getElementById("files-preview-text").hidden'));
  await keyboardActivate(file(2));
  await waitFor("bounded first chunk", 'document.getElementById("files-preview-text").textContent.length === 6143');
  assert.ok(await evaluate('document.getElementById("files-preview-status").textContent.includes("6 KiB")'));
  assert.equal(await evaluate("document.documentElement.scrollWidth"), 360);
  await keyboardActivate(file(3));
  const literal = 'document.getElementById("files-preview-text").textContent === ' + JSON.stringify(input.sample);
  await waitFor("literal text preview", literal);
  assert.ok(await evaluate('!document.getElementById("preview-fixture") && document.activeElement.id === "files-preview-title"'));
  await keyboardActivate("#files-preview-close");
  assert.ok(await evaluate('document.getElementById("files-preview").hidden && document.activeElement.textContent === "会议记录.txt"'));
  await keyboardActivate(file(3));
  await waitFor("reopened preview", literal);
  await keyboardActivate('#window-files [data-action="minimize"]');
  assert.ok(await evaluate('document.getElementById("files-preview-text").textContent === "" && document.getElementById("files-preview").hidden'));
  await keyboardActivate("#nav-files");
  await waitFor("reloaded folder", 'document.querySelectorAll("#files-rows button").length === 3');
  assert.ok(await evaluate('document.getElementById("files-preview-text").textContent === ""'));
  await click("#logout");
  await waitFor("unpaired desktop", 'document.getElementById("workspace").hidden');
  assert.deepEqual(exceptions, []);
  assert.ok(requests.every(url => new URL(url).origin === input.origin));
}

async function verifyLatestTaskSelection(receiptButton, id) {
  // Hold the decoded response from the next receipt navigation. All HTTP requests
  // still reach the real Shell and Core, including the subsequent list refresh.
  await evaluate(`(() => {
    const json = Response.prototype.json;
    Response.prototype.json = async function () {
      if (new URL(this.url).pathname !== "/api/tasks") return json.call(this);
      Response.prototype.json = json;
      const page = await json.call(this);
      await new Promise(resolve => { window.releaseReceiptList = resolve; });
      return page;
    };
  })()`);
  await keyboardActivate(receiptButton);
  await waitFor("held receipt list", 'typeof window.releaseReceiptList === "function"');
  await keyboardActivate('#window-tasks [data-action="refresh"]');
  const otherRow = '#task-rows button:not([data-task-id="' + id + '"])';
  await waitFor("another Task in the refreshed list", 'document.querySelector(' + JSON.stringify(otherRow) + ')');
  const otherId = await evaluate('document.querySelector(' + JSON.stringify(otherRow) + ').dataset.taskId');
  await keyboardActivate(otherRow);
  const content = 'document.querySelector("#task-content").textContent';
  const otherDetail = content + '.includes(' + JSON.stringify(otherId) + ')';
  await waitFor("the newly selected Task", otherDetail);
  await evaluate('document.getElementById("close-task").focus()');
  const detailReads = () => requests.filter(url => new URL(url).pathname === "/api/task").length;
  const beforeRelease = detailReads();
  // The older list and its caller resume in microtasks before the next browser task.
  await evaluate('window.releaseReceiptList(); setTimeout(() => { window.receiptListDrained = true; }, 0)');
  await waitFor("released receipt navigation", 'window.receiptListDrained === true');
  assert.equal(detailReads(), beforeRelease);
  assert.ok(await evaluate(otherDetail));
  assert.equal(await evaluate('document.querySelector("#task-rows button[aria-pressed=true]")?.dataset.taskId'), otherId);
  assert.equal(await evaluate('document.activeElement.id'), "close-task");
}

async function verifyFileEdit() {
  const openFile = async name => {
    const position = await evaluate('Array.from(document.querySelectorAll("#files-rows tr")).findIndex(' +
      'row => row.querySelector("button")?.textContent === ' + JSON.stringify(name) + ')');
    assert.ok(position >= 0, name);
    const opener = '#files-rows tr:nth-child(' + (position + 1) + ') button';
    await keyboardActivate(opener);
    await waitFor("preview of " + name, 'document.activeElement.id === "files-preview-title" && ' +
      'document.activeElement.textContent === ' + JSON.stringify(name));
    return opener;
  };
  await keyboardActivate("#nav-files");
  await waitFor("editable directory", 'document.querySelector("#files-rows button") !== null');
  for (const unsupported of ["a-big.txt", "a-crlf.txt"]) {
    await openFile(unsupported);
    assert.ok(await evaluate('!document.querySelector("#files-preview-text").hidden && document.querySelector("#files-edit").hidden'));
  }
  for (const [name, text, status, canEdit] of [
    ["a-empty.txt", "", "文件为空。", true],
    ["a-bom-only.txt", "", "文件仅含 UTF-8 字节顺序标记（BOM）。", false],
    ["a-bom.txt", "BOM", "", false],
  ]) {
    await openFile(name);
    assert.equal(await evaluate('document.querySelector("#files-preview-text").textContent'), text, name);
    assert.equal(await evaluate('document.querySelector("#files-preview-text").hidden'), text.length === 0, name);
    assert.equal(await evaluate('document.querySelector("#files-preview-status").textContent'), status, name);
    assert.equal(await evaluate('!document.querySelector("#files-edit").hidden'), canEdit, name);
  }

  const downloads = await evaluate('Array.from(document.querySelectorAll("#files-rows .file-download"), button => button.getAttribute("aria-label"))');
  assert.ok(downloads.indexOf("下载 " + input.filename) > 0, "another downloadable file must precede the edit target");
  const opener = await openFile(input.filename);
  await keyboardActivate("#files-edit");
  assert.equal(await evaluate('document.activeElement.id'), "files-edit-text");
  assert.equal(await evaluate('document.getElementById("files-edit-text").value'), input.original);
  await send("Input.insertText", { text: "discard this private draft" });
  await click('#window-files [data-action="refresh"]');
  await waitFor("draft survives refresh", '!document.getElementById("files-edit-form").hidden && ' +
    'document.getElementById("files-edit-text").value.endsWith("discard this private draft")');
  await waitFor("draft focus after refresh", 'document.activeElement.id === "files-edit-text"');
  await keyboardActivate("#files-edit-cancel");
  await keyboardActivate("#files-preview-close");
  assert.ok(await evaluate('document.activeElement === document.querySelector(' + JSON.stringify(opener) + ')'));
  await keyboardActivate();
  await waitFor("reopened original file", 'document.activeElement.id === "files-preview-title" && ' +
    'document.activeElement.textContent === ' + JSON.stringify(input.filename) + ' && ' +
    'document.getElementById("files-preview-text").textContent === ' + JSON.stringify(input.original));
  assert.ok(!requests.some(url => new URL(url).pathname === "/api/volume-download"));
  await keyboardActivate("#files-edit");
  await send("Input.insertText", { text: "draft discarded on minimize" });
  await keyboardActivate('#window-files [data-action="minimize"]');
  assert.ok(await evaluate('document.getElementById("files-edit-form").hidden && ' +
    'document.getElementById("files-edit-text").value === ""'));
  await keyboardActivate("#nav-files");
  await waitFor("restored directory", 'document.querySelector("#files-rows button") !== null');
  await openFile(input.filename);
  await keyboardActivate("#files-edit");
  await evaluate('document.getElementById("files-edit-text").select()');
  await send("Input.insertText", { text: input.replacement });
  await keyboardActivate("#files-edit-save");
  await waitFor("accepted file edit", '!document.getElementById("files-edit-task").hidden');
  assert.equal(editResponse?.response.status, 202);
  const response = await send("Network.getResponseBody", { requestId: editResponse.requestId });
  const { task_id: id } = JSON.parse(response.body);
  assert.match(id, /^task-/);
  await keyboardActivate("#files-edit-task");
  const content = 'document.querySelector("#task-content").textContent';
  await waitFor("the original file edit Task", content + '.includes(' + JSON.stringify(id) +
    ') && ' + content + '.includes("等待审批")');
  await verifyLatestTaskSelection("#files-edit-task", id);
  assert.equal(requests.filter(url => new URL(url).pathname === "/api/volume-edit").length, 1);
  await click("#logout");
  await waitFor("cleared file editor", 'document.getElementById("workspace").hidden && ' +
    'document.getElementById("files-edit-task").hidden && document.getElementById("files-edit-text").value === ""');
  assert.deepEqual(exceptions, []);
  console.log(id);
}

async function verifyWindowTiling() {
  const viewport = { width: 1280, height: 860, screenWidth: 1280, screenHeight: 860, deviceScaleFactor: 1, mobile: false };
  await send("Emulation.setDeviceMetricsOverride", viewport);
  await click("#nav-node");
  await waitFor("node observation", 'document.querySelector("#node-view").textContent.includes(' + JSON.stringify(input.node) + ')');
  await click("#nav-tasks");
  await waitFor("task list", 'document.querySelector("#task-rows button") !== null');
  await selectTask(input.task);
  const detail = 'document.querySelector("#task-content").textContent.includes(' + JSON.stringify(input.task) + ')';
  await waitFor("task details", detail);
  await click("#nav-applications");
  await waitFor("application list", '!document.querySelector("#applications-empty").hidden');
  const initialRequests = requests.length;
  const nodeRight = '#window-node [data-tile-side="right"]';
  const taskLeft = '#window-tasks [data-tile-side="left"]';
  const taskRight = '#window-tasks [data-tile-side="right"]';
  const positions = `(() => {
    const bounds = id => document.getElementById("window-" + id).getBoundingClientRect();
    const tasks = bounds("tasks"), node = bounds("node"), applications = bounds("applications");
    return { tasksFirst: tasks.right <= node.left, nodeFirst: node.right <= tasks.left,
      appBelow: applications.top >= Math.max(tasks.bottom, node.bottom),
      equalHeight: tasks.height === node.height, stacked: node.bottom <= tasks.top,
      equalWidth: tasks.width === node.width };
  })()`;

  await keyboardActivate(nodeRight);
  await keyboardActivate(taskLeft);
  assert.ok(await evaluate('document.activeElement.matches(' + JSON.stringify(taskLeft) + ')'));
  assert.ok(await evaluate('document.activeElement.getAttribute("aria-pressed") === "true"'));
  assert.ok(await evaluate(detail));
  assert.equal(requests.length, initialRequests);
  let layout = await evaluate(positions);
  assert.ok(layout.tasksFirst && layout.appBelow && layout.equalHeight && layout.equalWidth, JSON.stringify(layout));
  assert.deepEqual(await evaluate(`[...document.querySelectorAll("#desktop > section:not([hidden])")].map(window => window.id)`),
    ["window-tasks", "window-node", "window-applications"]);

  await keyboardActivate(taskRight);
  layout = await evaluate(positions);
  assert.ok(layout.nodeFirst && layout.appBelow, JSON.stringify(layout));
  assert.ok(await evaluate('document.activeElement.matches(' + JSON.stringify(taskRight) + ')'));

  const maximize = '#window-tasks [data-action="maximize"]';
  await keyboardActivate(maximize);
  assert.ok(await evaluate(`document.getElementById("window-node").hidden &&
    document.getElementById("node-view").textContent === "" && !document.getElementById("desktop").classList.contains("has-tiles")`));
  await keyboardActivate(maximize);
  await waitFor("restored tiles", 'document.getElementById("node-view").textContent.includes(' + JSON.stringify(input.node) + ')');
  assert.ok((await evaluate(positions)).nodeFirst);
  await keyboardActivate('#window-tasks [data-action="minimize"]');
  assert.ok(await evaluate('document.getElementById("task-content").textContent === ""'));
  await keyboardActivate("#nav-tasks");
  await waitFor("reopened Task details", detail);
  assert.ok((await evaluate(positions)).nodeFirst);

  await send("Emulation.setDeviceMetricsOverride", {
    width: 360, height: 800, screenWidth: 360, screenHeight: 800, deviceScaleFactor: 1, mobile: true,
  });
  await waitFor("narrow width", "window.innerWidth === 360");
  assert.ok((await evaluate(positions)).stacked);
  assert.equal(await evaluate("document.documentElement.scrollWidth"), 360);
  assert.ok(await evaluate('getComputedStyle(document.querySelector(' + JSON.stringify(taskRight) + ')).display === "none"'));
  await send("Emulation.setDeviceMetricsOverride", viewport);
  await waitFor("wide width", "window.innerWidth === 1280");
  assert.ok((await evaluate(positions)).nodeFirst);
  await keyboardActivate(taskRight);
  assert.ok(await evaluate('document.activeElement.getAttribute("aria-pressed") === "false" && !document.getElementById("window-tasks").hasAttribute("data-tile")'));
  await keyboardActivate('#window-node [data-action="close"]');
  await keyboardActivate("#nav-node");
  assert.ok(await evaluate('document.querySelector("#desktop > [data-tile]") === null'));
  await keyboardActivate(nodeRight);
  await click("#logout");
  await waitFor("cleared layout and Task data", `document.getElementById("workspace").hidden &&
    !document.querySelector("#desktop > [data-tile]") && document.getElementById("task-content").textContent === ""`);
  assert.deepEqual(exceptions, []);
  assert.ok(requests.every(url => new URL(url).origin === input.origin));
}

async function verifyApplicationLauncher() {
  const labels = 'Array.from(document.querySelectorAll("#launcher-apps button"), button => button.textContent)';
  await keyboardActivate("#open-launcher");
  assert.ok(await evaluate('document.getElementById("launcher").matches(":modal") && document.activeElement.id === "launcher-query"'));
  const available = await evaluate(labels);
  assert.ok(available.includes("节点管理") && !available.includes("文件"));
  assert.ok(!requests.some(url => new URL(url).pathname === "/api/node"));
  await send("Input.insertText", { text: "<unknown>" });
  assert.deepEqual(await evaluate(labels), []);
  assert.ok(await evaluate('!document.getElementById("launcher-empty").hidden'));
  await escape();
  await waitFor("launcher focus restored after Escape", '!document.getElementById("launcher").open && document.activeElement.id === "open-launcher"');

  await send("Emulation.setDeviceMetricsOverride", {
    width: 360, height: 800, screenWidth: 360, screenHeight: 800, deviceScaleFactor: 1, mobile: true,
  });
  await waitFor("narrow launcher viewport", "window.innerWidth === 360");
  await keyboardActivate("#open-launcher");
  assert.ok(await evaluate('document.getElementById("launcher").getBoundingClientRect().right <= 360'));
  await composeText("#launcher-query", "节点");
  await escape();
  assert.ok(await evaluate('document.getElementById("launcher").open && document.activeElement.id === "launcher-query"'));
  await endComposition();
  await composeText("#launcher-query", "节点");
  await keyboardActivate("#launcher-query");
  assert.ok(await evaluate('document.getElementById("launcher").open && document.getElementById("window-node").hidden'));
  assert.ok(!requests.some(url => new URL(url).pathname === "/api/node"));
  await endComposition();
  await evaluate('document.getElementById("launcher-query").select()');
  await send("Input.insertText", { text: "ＮＯＤＥ" });
  assert.deepEqual(await evaluate(labels), ["节点管理"]);
  await keyboardActivate("#launcher-query");
  await waitFor("launched Node inventory from Core", 'document.getElementById("node-view").textContent.includes(' + JSON.stringify(input.node) + ')');
  assert.ok(await evaluate('!document.getElementById("launcher").open && document.activeElement.id === "title-node"'));
  await keyboardActivate('#window-node [data-action="minimize"]');
  await keyboardActivate("#nav-tasks");
  await keyboardActivate("#open-launcher");
  assert.deepEqual((await evaluate(labels)).slice(0, 2), ["任务中心", "节点管理"]);
  await send("Input.insertText", { text: "节点" });
  await keyboardActivate("#launcher-apps button");
  await waitFor("restored minimized Node", 'document.getElementById("node-view").textContent.includes(' + JSON.stringify(input.node) + ')');
  assert.equal(await evaluate('document.querySelectorAll("#window-node").length'), 1);
  await click("#logout");
  await waitFor("launcher state cleared after logout", 'document.getElementById("workspace").hidden && document.activeElement.id === "code"');
  assert.deepEqual(await evaluate(labels), []);
  assert.equal(await evaluate('document.getElementById("launcher-query").value'), "");
  assert.deepEqual(exceptions, []);
}

async function verifyLayoutTransfer() {
  const viewport = { width: 1280, height: 860, deviceScaleFactor: 1, mobile: false };
  await send("Emulation.setDeviceMetricsOverride", viewport);
  await keyboardActivate("#nav-node");
  await waitFor("Core Node before layout export", 'document.getElementById("node-view").textContent.includes(' +
    JSON.stringify(input.node) + ")");
  await evaluate('document.querySelector("#window-node [data-geometry=resize]").focus()');
  await send("Input.dispatchKeyEvent", { type: "rawKeyDown", key: "ArrowLeft", code: "ArrowLeft", windowsVirtualKeyCode: 37 });
  await send("Input.dispatchKeyEvent", { type: "keyUp", key: "ArrowLeft", code: "ArrowLeft", windowsVirtualKeyCode: 37 });
  const width = 'document.getElementById("window-node").style.getPropertyValue("--window-width")';
  const savedWidth = await evaluate(width);
  assert.ok(savedWidth.endsWith("px"));
  const workspaceName = "𠮷".repeat(32);
  const overlongName = workspaceName + "𠮷";
  await createWorkspace(overlongName);
  assert.ok(await evaluate('document.getElementById("workspaces").open && document.getElementById("workspace-message").classList.contains("error")'));
  assert.equal(await evaluate('document.getElementById("workspace-name").value'), overlongName);
  assert.equal(await evaluate('document.querySelectorAll("#workspace-list [data-workspace-id]").length'), 1);
  await evaluate('document.getElementById("workspace-name").select()');
  await send("Input.insertText", { text: workspaceName });
  await keyboardActivate("#workspace-name");
  const currentWorkspaceLabel = 'document.getElementById("open-workspaces").textContent';
  const expectedLabel = "工作区 · " + workspaceName;
  assert.equal(await evaluate(currentWorkspaceLabel), expectedLabel);
  await keyboardActivate("#nav-tasks");
  await waitFor("original Task before layout export", 'document.querySelector("#task-rows button") !== null');
  await keyboardActivate('#window-tasks [data-action="minimize"]');
  await keyboardActivate("#nav-files");
  await waitFor("scoped file names before layout export", 'document.getElementById("window-files").textContent.includes("documents")');
  await keyboardActivate("#open-workspaces");
  await keyboardActivate("#export-layout");
  const filename = join(input.downloads, "psios-shell-layout.json");
  for (let attempt = 0; attempt < 160 && !existsSync(filename); attempt += 1) await delay(50);
  const layout = JSON.parse(readFileSync(filename, "utf8"));
  assert.deepEqual(Object.keys(layout).sort(), ["current", "scope", "version", "windows", "workspaces"]);
  assert.equal(layout.version, 1);
  assert.match(layout.scope, /^[0-9a-f]{64}$/);
  assert.deepEqual(layout.workspaces.map(workspace => workspace.name), ["桌面", workspaceName]);
  assert.equal(layout.current, 1);
  assert.equal(layout.windows.find(window => window.id === "tasks").state, "minimized");
  assert.ok(layout.windows.some(window => window.id === "files"));
  for (const privateValue of [input.task, input.volume, input.node, "documents"]) {
    assert.ok(!JSON.stringify(layout).includes(privateValue));
  }

  async function leaveWorkspaces() {
    await keyboardActivate("#close-workspaces");
    await keyboardActivate("#logout");
    await waitFor("paired session closed", 'document.getElementById("workspace").hidden');
  }
  async function importFile(path) {
    const { root } = await send("DOM.getDocument");
    const { nodeId } = await send("DOM.querySelector", { nodeId: root.nodeId, selector: "#layout-file" });
    assert.ok(nodeId > 0);
    await send("DOM.setFileInputFiles", { files: [path], nodeId });
  }

  await leaveWorkspaces();
  for (const foreign of [input.other, input.otherNode]) {
    await pair(foreign.origin, foreign.code);
    await keyboardActivate("#open-workspaces");
    await importFile(filename);
    await waitFor("another Core principal or Node cannot import the layout",
      'document.getElementById("workspace-message").textContent.includes("其他登录身份或节点")');
    assert.equal(await evaluate('document.querySelectorAll("#workspace-list [data-workspace-id]").length'), 1);
    await leaveWorkspaces();
  }

  await pair(input.reader.origin, input.reader.code);
  await keyboardActivate("#open-workspaces");
  for (const lateText of [JSON.stringify(layout), null]) {
    // Hold only the selected file's read. Later imports use the browser's native File.text.
    await evaluate(`document.getElementById("layout-file").addEventListener("change", ({ target }) => {
      const file = target.files[0];
      file.text = () => new Promise((resolve, reject) => {
        target.finishTestRead = text => {
          delete target.finishTestRead;
          delete file.text;
          if (text === null) reject(new Error("late layout read failed"));
          else resolve(text);
        };
      });
    }, { capture: true, once: true })`);
    await importFile(filename);
    await waitFor("pending layout file read", 'typeof document.getElementById("layout-file").finishTestRead === "function"');
    if (lateText === null) await escape();
    else await keyboardActivate("#close-workspaces");
    await keyboardActivate("#open-workspaces");
    const settled = await send("Runtime.evaluate", { awaitPromise: true, returnByValue: true, expression: `(async () => {
      document.getElementById("layout-file").finishTestRead(${JSON.stringify(lateText)});
      await Promise.resolve();
      return [document.getElementById("workspaces").open,
        Array.from(document.querySelectorAll("#workspace-list [data-workspace-id]"), button => button.textContent),
        document.getElementById("workspace-message").textContent];
    })()` });
    assert.ok(!settled.exceptionDetails);
    assert.deepEqual(settled.result.value, [true, ["桌面"], ""]);
  }
  const tampered = join(input.downloads, "duplicate-window.json");
  writeFileSync(tampered, JSON.stringify({ ...layout, windows: [...layout.windows, layout.windows[0]] }));
  await importFile(tampered);
  await waitFor("duplicate window is refused", 'document.getElementById("workspace-message").textContent.includes("格式无效")');
  assert.equal(await evaluate('document.querySelectorAll("#workspace-list [data-workspace-id]").length'), 1);
  const oversized = join(input.downloads, "oversized-layout.json");
  writeFileSync(oversized, " ".repeat(8193));
  await importFile(oversized);
  await waitFor("oversized layout refused", 'document.getElementById("workspace-message").textContent.includes("超过 8 KiB")');
  await importFile(filename);
  await waitFor("saved workspace and minimized Task window restored",
    currentWorkspaceLabel + " === " + JSON.stringify(expectedLabel) + " && " +
    'document.getElementById("nav-tasks").dataset.state === "minimized" && ' +
    'document.getElementById("node-view").textContent === "" && ' +
    'document.getElementById("task-rows").childElementCount === 0 && ' +
    'document.getElementById("nav-files").hidden && document.getElementById("status").textContent.includes("不可用")');
  await keyboardActivate("#open-workspaces");
  await keyboardActivate('#workspace-list [data-workspace-id="0"]');
  await waitFor("saved window reopened through current Core permissions",
    'document.getElementById("node-view").textContent.includes(' + JSON.stringify(input.node) + ")");
  assert.equal(await evaluate(width), savedWidth);
  await keyboardActivate("#nav-tasks");
  await selectTask(input.task);
  await waitFor("independent Task remains available", 'document.getElementById("task-content").textContent.includes("成功")');
  await keyboardActivate("#logout");
  await waitFor("imported layout removed on logout", 'document.getElementById("workspace").hidden && ' +
    '!document.getElementById("layout-file").value && document.getElementById("workspace-layout").hidden');
  assert.deepEqual(exceptions, []);
  const allowedOrigins = new Set([input.origin, input.reader.origin, input.other.origin, input.otherNode.origin]);
  assert.ok(requests.every(url => allowedOrigins.has(new URL(url).origin)));
}

async function openPairingPage(origin) {
  await send("Page.navigate", { url: origin }, 25_000);
  await waitFor("ready pairing page",
    'document.title === "PsiOS Shell" && document.readyState === "complete" && !document.getElementById("pairing").hidden');
}

async function pair(origin, pairingCode) {
  await openPairingPage(origin);
  await evaluate('document.getElementById("code").focus()');
  await send("Input.insertText", { text: pairingCode });
  await send("Input.dispatchKeyEvent", { type: "rawKeyDown", key: "Tab", code: "Tab", windowsVirtualKeyCode: 9 });
  await send("Input.dispatchKeyEvent", { type: "keyUp", key: "Tab", code: "Tab", windowsVirtualKeyCode: 9 });
  assert.ok(await evaluate('document.activeElement.id === "connect"'));
  await send("Input.dispatchKeyEvent", { type: "keyDown", key: "Enter", code: "Enter",
    text: "\r", unmodifiedText: "\r", windowsVirtualKeyCode: 13 });
  await send("Input.dispatchKeyEvent", { type: "keyUp", key: "Enter", code: "Enter", windowsVirtualKeyCode: 13 });
  await waitFor("paired desktop", '!document.querySelector("#workspace").hidden && !document.querySelector("#empty-desktop").hidden');
}

async function verifyPastedPairing() {
  await openPairingPage(input.origin);
  await send("Browser.grantPermissions", { origin: input.origin, permissions: ["clipboardReadWrite", "clipboardSanitizedWrite"] });
  async function paste(value) {
    const written = await send("Runtime.evaluate", {
      expression: "navigator.clipboard.writeText(" + JSON.stringify(value) + ")", awaitPromise: true, userGesture: true,
    });
    assert.ok(!written.exceptionDetails, "could not populate the test clipboard");
    await evaluate('document.getElementById("code").value = ""; document.getElementById("code").focus()');
    const shortcut = { key: "v", code: "KeyV", windowsVirtualKeyCode: 86, modifiers: 2 };
    await send("Input.dispatchKeyEvent", { type: "rawKeyDown", ...shortcut });
    await send("Input.dispatchKeyEvent", { type: "keyUp", ...shortcut });
    await waitFor("clipboard input", 'document.getElementById("code").value.length > 0');
  }

  await paste(input.code + "x");
  assert.equal(await evaluate('document.getElementById("code").value.length'), input.code.length + 1);
  await click("#connect");
  assert.ok(await evaluate('!document.getElementById("code").validity.valid && document.getElementById("workspace").hidden'));
  const attempts = () => requests.filter(url => url === input.origin + "/api/session").length;
  assert.equal(attempts(), 0);

  await paste(" " + input.code + " ");
  await click("#connect");
  await waitFor("desktop after pasting padded code", '!document.getElementById("workspace").hidden');
  assert.equal(attempts(), 1);
  await pair(input.exactPair.origin, input.exactPair.code);
  assert.deepEqual(exceptions, []);
}

async function test() {
  await send("Browser.getVersion", {}, 35_000);
  if (input.downloads) await send("Browser.setDownloadBehavior", { behavior: "allow", downloadPath: input.downloads });
  const { targetId } = await send("Target.createTarget", { url: "about:blank" }, 30_000);
  ({ sessionId } = await send("Target.attachToTarget", { targetId, flatten: true }));
  await send("Page.enable");
  await send("Network.enable");
  await send("Runtime.enable");
  if (input.exactPair) return verifyPastedPairing();
  await pair(input.origin, input.code);
  if (input.layoutTransfer) return verifyLayoutTransfer();
  if (input.fileBrowser) return verifyFiles();
  if (input.fileDownload) return verifyFileDownload();
  if (input.filePreview) return verifyFilePreview();
  if (input.fileEdit) return verifyFileEdit();
  if (input.nodeResolver) return verifyNodeResolver();
  if (input.nodePci) return verifyNodePci();
  if (input.nodeFlatpak) return verifyNodeFlatpak();
  if (input.namedWorkspaces) return verifyNamedWorkspaces();
  if (input.windowGeometry) return verifyWindowGeometry();
  if (input.windowTiling) return verifyWindowTiling();
  if (input.applicationLauncher) return verifyApplicationLauncher();
  assert.ok(await evaluate('document.activeElement.id === "nav-node" && document.querySelectorAll(".app-window:not([hidden])").length === 0'));
  assert.ok(!requests.some(url => ["/api/node", "/api/tasks"].includes(new URL(url).pathname)));
  if (input.projectReview) {
    const project = '#project-rows button[data-project-id="' + input.project + '"]';
    const opener = '#project-content [data-work-item-id="' + input.work_item.resource_id + '"] button';
    const present = selector => 'document.querySelector(' + JSON.stringify(selector) + ') !== null';
    const submit = '.work-item-review button[type="submit"]';
    const reviews = () => requests.filter(url => new URL(url).pathname === "/api/review-work-item").length;
    await keyboardActivate("#nav-projects");
    await waitFor("reviewer's project", present(project));
    await keyboardActivate(project);
    await waitFor("pending review", present(opener));
    await keyboardActivate(opener);
    await waitFor("review controls", present(submit));
    assert.ok(await evaluate('document.querySelector(' + JSON.stringify(submit) + ').disabled'));
    await evaluate('(() => { const select = document.querySelector("#work-item-decision"); select.value = "accept"; ' +
      'select.dispatchEvent(new Event("change")); })()');
    assert.equal(reviews(), 0);
    await keyboardActivate(submit);
    await waitFor("unknown review reply", 'document.querySelector(".work-item-review p").textContent.includes("审核回执未收到")');
    assert.ok(await evaluate('document.querySelector(' + JSON.stringify(submit) + ').disabled'));
    await keyboardActivate('.work-item-review button[type="button"]');
    const details = 'document.querySelector("#work-item-content").textContent';
    await waitFor("durable review from Core", details + '.includes("已验证") && ' +
      details + '.includes(' + JSON.stringify(input.reviewer) + ')');
    assert.ok(!await evaluate(present(submit)));
    assert.equal(reviews(), 1);
    await click("#logout");
    await waitFor("closed review session", 'document.querySelector("#workspace").hidden');
    assert.deepEqual(exceptions, []);
    assert.ok(requests.every(url => new URL(url).origin === input.origin));
    return;
  }
  if (input.projectEvidence) {
    const project = '#project-rows button[data-project-id="' + input.project + '"]';
    const opener = '#project-content [data-work-item-id="' + input.work_item.resource_id + '"] button';
    const present = selector => 'document.querySelector(' + JSON.stringify(selector) + ') !== null';
    function checkpoint(mark) {
      writeSync(input.control_fd, Buffer.from(mark));
      const response = Buffer.alloc(1);
      assert.equal(readSync(input.control_fd, response), 1);
      assert.equal(response.toString(), "K");
    }
    await keyboardActivate("#nav-projects");
    await waitFor("evidence project", present(project));
    await keyboardActivate(project);
    await waitFor("work item with evidence", present(opener));
    checkpoint("R");
    await keyboardActivate(opener);
    const details = 'document.querySelector("#work-item-content")';
    const contains = value => details + '.textContent.includes(' + JSON.stringify(value) + ')';
    await waitFor("fixed work item and its task evidence", [input.evidence_task.resource_id,
      input.evidence_artifact.digest, input.work_item.version, "审核中"].map(contains).join(" && "));
    await verifyDownload(input.evidence_artifact.digest, "#download-work-item-evidence");
    assert.ok(await evaluate(contains("交付说明 <em>原样保留</em>") + ' && !' + details + '.querySelector("em")'));
    assert.ok(!await evaluate(contains("已终止")));
    await send("Emulation.setDeviceMetricsOverride", { width: 360, height: 750, deviceScaleFactor: 1, mobile: true });
    assert.ok(await evaluate('document.documentElement.scrollWidth <= 360 && !document.querySelector("#work-item-detail").hidden'));
    await click("#close-work-item");
    assert.ok(await evaluate('document.activeElement === document.querySelector(' + JSON.stringify(opener) + ') && ' + details + '.textContent === ""'));
    await click(opener);
    await waitFor("reopened task evidence", contains(input.evidence_artifact.digest));
    await click('#window-projects [data-action="minimize"]');
    assert.ok(await evaluate(details + '.textContent === "" && document.querySelector("#work-item-detail").hidden'));
    checkpoint("V");
    await click("#nav-projects");
    await waitFor("revoked project directory", 'document.querySelector("#status-projects").classList.contains("error")');
    assert.ok(await evaluate('!document.querySelector("#project-rows button") && ' + details + '.textContent === ""'));
    await click("#logout");
    await waitFor("closed project session", 'document.querySelector("#workspace").hidden');
    assert.deepEqual(exceptions, []);
    assert.ok(requests.every(url => new URL(url).origin === input.origin));
    return;
  }
  if (input.agentControl) {
    const opener = '#agent-session-rows [data-session-id="' + input.session + '"]';
    const pause = '[data-session-action="pause"]';
    const resume = '[data-session-action="resume"]';
    const exists = selector => 'document.querySelector(' + JSON.stringify(selector) + ') !== null';
    const content = 'document.querySelector("#agent-session-content").textContent';
    const focus = '[document.activeElement.id, document.querySelector(".app-window.focused")?.id]';
    const tasks = ["title-tasks", "window-tasks"];
    const session = ["agent-session-detail", "window-agent-runtime"];
    async function activateControl(selector) {
      if (!input.switchAfterControl) return keyboardActivate(selector);
      await keyboardActivate("#nav-agent-runtime");
      // Run both clicks in one browser task so even a fast real receipt arrives after the switch.
      const switched = await evaluate(`(() => {
        const button = document.querySelector(${JSON.stringify(selector)});
        button.focus();
        button.click();
        document.getElementById("nav-tasks").click();
        return ${focus};
      })()`);
      assert.deepEqual(switched, tasks);
    }
    if (input.switchAfterControl) await keyboardActivate("#nav-tasks");
    await keyboardActivate("#nav-agent-runtime");
    await waitFor("controlled session", exists(opener));
    await keyboardActivate(opener);
    await waitFor("pause control", exists(pause));
    await activateControl(pause);
    const pauseNotice = input.switchAfterControl ? "已提交暂停" : "已重新读取会话";
    await waitFor("completed pause and session reread", exists(resume) + ' && ' +
      content + '.includes("已暂停") && document.querySelector("#status-agent-runtime").textContent.includes(' +
      JSON.stringify(pauseNotice) + ')');
    const pausedFocus = await evaluate(focus);
    await activateControl(resume);
    await waitFor("confirmed resume", exists(pause) + ' && ' + content + '.includes("等待模型") && ' +
      'document.querySelector("#status-agent-runtime").textContent.includes("已提交恢复")');
    assert.equal(requests.filter(url => new URL(url).pathname === "/api/control-agent-session").length, 2);
    const expected = input.switchAfterControl ? tasks : session;
    assert.deepEqual([pausedFocus, await evaluate(focus)], [expected, expected]);
    await click("#logout");
    await waitFor("clear paused session controls", 'document.querySelector("#workspace").hidden && ' + content + ' === ""');
    assert.deepEqual(exceptions, []);
    assert.ok(requests.every(url => new URL(url).origin === input.origin));
    return;
  }
  if (input.agentRuntime) {
    const selector = '#agent-session-rows [data-session-id="' + input.session + '"]';
    const opener = 'document.querySelector(' + JSON.stringify(selector) + ')';
    const rows = 'document.querySelector("#agent-session-rows")';
    const detail = 'document.querySelector("#agent-session-detail")';
    const content = 'document.querySelector("#agent-session-content")';
    const count = rows + '.querySelectorAll("button").length';
    const empty = rows + '.textContent === "" && ' + detail + '.hidden && ' + content + '.textContent === ""';
    await keyboardActivate("#nav-agent-runtime");
    await waitFor("first session page", count + " === 8");
    assert.ok(!await evaluate(opener));
    await click("#agent-sessions-next");
    await waitFor("second session page", opener + " && " + count + " === 1");
    assert.ok(!await evaluate(rows + '.textContent.includes(' + JSON.stringify(input.hidden) + ')'));
    await keyboardActivate(selector);
    const values = 'Object.fromEntries(Array.from(' + content + '.querySelectorAll("dt"), ' +
      'key => [key.textContent, key.nextElementSibling.textContent]))';
    await waitFor("aggregated model usage", values + '["报告输出 Token"] === "3"');
    const usage = await evaluate(values);
    assert.equal(usage["报告输入 Token"], "12");
    assert.equal(usage["已签发调用"], "1");
    assert.equal(usage["状态"], "成功");
    const detailReads = () => requests.filter(url => new URL(url).pathname === "/api/agent-session").length;
    const beforeRefresh = detailReads();
    await keyboardActivate('#window-agent-runtime [data-action="refresh"]');
    await waitFor("refreshed second-page session usage", opener + '?.getAttribute("aria-pressed") === "true" && ' +
      values + '["报告输出 Token"] === "3"');
    assert.equal(detailReads(), beforeRefresh + 1);
    assert.ok(await evaluate('!document.querySelector("#agent-sessions-previous").disabled && ' +
      'document.querySelector("#agent-sessions-next").disabled'));
    assert.ok(!requests.some(url => new URL(url).pathname === "/api/control-agent-session"));
    assert.ok(!await evaluate('document.querySelector("[data-session-action]")'));
    assert.ok(!await evaluate(content + '.textContent.includes("private")'));
    await send("Emulation.setDeviceMetricsOverride", { width: 360, height: 750, deviceScaleFactor: 1, mobile: true });
    assert.ok(await evaluate('document.documentElement.scrollWidth <= 360 && !' + detail + '.hidden'));
    await click("#close-agent-session");
    assert.ok(await evaluate('document.activeElement === ' + opener + ' && ' + content + '.textContent === ""'));
    await click("#agent-sessions-previous");
    await waitFor("return to the first session page", count + " === 8");
    await click("#agent-sessions-next");
    await waitFor("reopen the settled session", opener);
    await click(selector);
    await waitFor("reopened usage", values + '["报告输出 Token"] === "3"');
    await click('#window-agent-runtime [data-action="minimize"]');
    assert.ok(await evaluate(empty));
    writeSync(input.control_fd, Buffer.from("V"));
    const response = Buffer.alloc(1);
    assert.equal(readSync(input.control_fd, response), 1);
    assert.equal(response.toString(), "K");
    await click("#nav-agent-runtime");
    await waitFor("revoked session reader", 'document.querySelector("#status-agent-runtime").classList.contains("error")');
    assert.ok(await evaluate(empty));
    await click("#logout");
    await waitFor("paired desktop cleared", 'document.querySelector("#workspace").hidden && ' + empty);
    assert.deepEqual(exceptions, []);
    assert.ok(requests.every(url => new URL(url).origin === input.origin));
    return;
  }
  if (input.projects) {
    const project = '#project-rows button[data-project-id="' + input.project + '"]';
    const item = '#project-content [data-work-item-id="' + input.work_item + '"]';
    const present = selector => 'document.querySelector(' + JSON.stringify(selector) + ') !== null';
    await keyboardActivate("#nav-projects");
    await waitFor("first project page", 'document.querySelectorAll("#project-rows button").length === 8');
    assert.ok(!await evaluate(present(project)));
    await click("#projects-next");
    await waitFor("second project page", present(project) + ' && document.querySelectorAll("#project-rows button").length === 1');
    assert.ok(!await evaluate('document.querySelector("#project-rows").textContent.includes("无成员资格的项目")'));
    await keyboardActivate(project);
    await waitFor("first work item page", 'document.querySelectorAll("#project-content li").length === 12');
    await click("#work-items-next");
    await waitFor("second work item page", 'document.querySelectorAll("#project-content li").length === 1');
    const secondPageId = await evaluate('document.querySelector("#project-content li").dataset.workItemId');
    const projectReads = () => requests.filter(url => new URL(url).pathname === "/api/projects").length;
    const itemReads = () => requests.filter(url => new URL(url).pathname === "/api/project-work-items").length;
    const beforeProjects = projectReads();
    const beforeItems = itemReads();
    await keyboardActivate('#window-projects [data-action="refresh"]');
    await waitFor("refreshed second work item page",
      'document.querySelectorAll("#project-content li").length === 1 && ' +
      'document.querySelector("#project-content li").dataset.workItemId === ' + JSON.stringify(secondPageId));
    assert.equal(projectReads(), beforeProjects + 1);
    assert.equal(itemReads(), beforeItems + 1);
    assert.equal(await evaluate('document.querySelector(' + JSON.stringify(project) + ').getAttribute("aria-pressed")'), "true");
    assert.ok(await evaluate('!document.querySelector("#projects-previous").disabled && ' +
      '!document.querySelector("#work-items-previous").disabled && document.querySelector("#work-items-next").disabled'));
    if (!await evaluate(present(item))) {
      await click("#work-items-previous");
      await waitFor("blocked item", present(item));
    }
    const selector = 'document.querySelector(' + JSON.stringify(item) + ')';
    assert.deepEqual(await evaluate(`[${selector}.querySelector("strong").textContent, ${selector}.querySelector("b")]`),
      ["<b>核对交付条件</b>", null]);
    assert.ok(await evaluate(`${selector}.textContent.includes("有未完成的依赖") && ${selector}.textContent.includes("优先级 高")`));
    await keyboardActivate(item + " button");
    await waitFor("opened work item detail", '!document.querySelector("#work-item-detail").hidden && ' +
      'document.querySelector("#work-item-title").textContent === "<b>核对交付条件</b>"');
    if (input.criterion) {
      await waitFor("visible work item criterion",
        'document.querySelector("#work-item-content").textContent.includes(' + JSON.stringify(input.criterion) + ')');
    }
    await click('#window-projects [data-action="refresh"]');
    await waitFor("refreshed work item detail", '!document.querySelector("#work-item-detail").hidden && ' +
      'document.querySelector("#work-item-title").textContent === "<b>核对交付条件</b>"');
    await send("Emulation.setDeviceMetricsOverride", { width: 360, height: 750, deviceScaleFactor: 1, mobile: true });
    assert.ok(await evaluate('document.documentElement.scrollWidth <= 360 && !document.querySelector("#project-detail").hidden'));
    await click('#window-projects [data-action="minimize"]');
    assert.ok(await evaluate('document.querySelector("#project-content").textContent === "" && ' +
      'document.querySelector("#project-rows").textContent === "" && document.querySelector("#project-title").textContent === "工作项"'));
    writeSync(input.control_fd, Buffer.from("R"));
    const resumed = Buffer.alloc(1);
    assert.equal(readSync(input.control_fd, resumed), 1);
    assert.equal(resumed.toString(), "K");
    await click("#nav-projects");
    await waitFor("removed project after reopening", '!document.querySelector("#projects-previous").disabled && ' +
      '!document.querySelector("#projects-empty").hidden');
    assert.ok(await evaluate('!(' + present(project) + ') && document.querySelector("#project-detail").hidden'));
    await click("#projects-previous");
    await waitFor("remaining project directory", 'document.querySelectorAll("#project-rows button").length === 8');
    await click("#logout");
    await waitFor("cleared project view", 'document.querySelector("#workspace").hidden && !document.querySelector("#project-rows button")');
    assert.deepEqual(exceptions, []);
    assert.ok(requests.every(url => new URL(url).origin === input.origin));
    return;
  }
  if (input.chatSend) {
    const count = path => requests.filter(url => new URL(url).pathname === path).length;
    async function refreshHistory() {
      // Wait for a newly rendered history page, even when its contents are identical.
      await evaluate('document.querySelector("#chat-content").firstElementChild.dataset.beforeRefresh = "true"');
      await keyboardActivate('#window-chat [data-action="refresh"]');
      await waitFor("reloaded chat history and composer",
        'document.querySelector("#chat-content > :is(.empty, .chat-thread):not([data-before-refresh])") && ' +
        '!document.querySelector("#chat-composer").hidden');
    }
    await click("#nav-chat");
    await waitFor("writable conversation", 'document.querySelector("#chat-rows button") !== null');
    await click('#chat-rows button[data-conversation-id="' + input.conversation + '"]');
    await waitFor("enabled composer", '!document.querySelector("#chat-composer").hidden');
    if (input.chatThreadRoot) {
      await evaluate('document.querySelector("#chat-draft").value = "仅属于主会话的草稿"');
      await click('button[data-thread-id="' + input.chatThreadRoot + '"]');
      await waitFor("thread composer", '!document.querySelector("#chat-thread-back").hidden && ' +
        '!document.querySelector("#chat-composer").hidden');
      assert.equal(await evaluate('document.querySelector("#chat-draft").value'), "");
    }
    await evaluate('document.querySelector("#chat-draft").focus()');
    await send("Input.insertText", { text: "唯一一条交接" });
    await refreshHistory();
    assert.ok(await evaluate('document.querySelector("#chat-draft").value === "唯一一条交接" && ' +
      '!document.querySelector("#chat-draft").readOnly && !document.querySelector("#chat-send").disabled'));
    assert.equal(count("/api/chat-prepare"), 0);
    assert.equal(count("/api/chat-send"), 0);
    await evaluate('document.querySelector("#chat-draft").focus()');
    await send("Input.dispatchKeyEvent", { type: "keyDown", key: "End", code: "End", windowsVirtualKeyCode: 35 });
    await send("Input.dispatchKeyEvent", { type: "keyUp", key: "End", code: "End", windowsVirtualKeyCode: 35 });
    await send("Input.insertText", { text: "消息" });
    assert.equal(await evaluate('document.querySelector("#chat-draft").value'), "唯一一条交接消息");
    await click("#chat-send");
    await waitFor("lost send receipt", 'document.querySelector("#chat-send-status").textContent.includes("待核实")');
    assert.ok(await evaluate('document.querySelector("#chat-draft").readOnly && ' +
      'document.querySelector("#chat-send").textContent === "核对并重试"'));
    writeSync(input.control_fd, Buffer.from("R"));
    const signal = Buffer.alloc(1);
    assert.equal(readSync(input.control_fd, signal), 1);
    assert.equal(signal.toString(), "K");
    await refreshHistory();
    assert.ok(await evaluate('document.querySelector("#chat-draft").readOnly && ' +
      'document.querySelector("#chat-draft").value === "唯一一条交接消息" && ' +
      'document.querySelector("#chat-send").textContent === "核对并重试" && !document.querySelector("#chat-send").disabled && ' +
      'Array.from(document.querySelectorAll(".chat-entry p")).at(-1)?.textContent === "唯一一条交接消息"'));
    assert.equal(count("/api/chat-prepare"), 1);
    assert.equal(count("/api/chat-send"), 1);
    await click("#chat-send");
    await waitFor("authoritative send after retry", 'document.querySelector("#chat-send-status").textContent === "已记录发送回执。" && ' +
      'Array.from(document.querySelectorAll(".chat-entry p")).at(-1)?.textContent === "唯一一条交接消息"');
    assert.equal(count("/api/chat-prepare"), 1);
    assert.equal(count("/api/chat-send"), 2);
    assert.ok(await evaluate('document.querySelectorAll(".chat-entry").length === ' + (input.chatThreadRoot ? 2 : 1) +
      ' && !document.querySelector("#chat-draft").value'));
    await evaluate('document.querySelector("#chat-draft").value = "退出时清除"');
    await click("#logout");
    await waitFor("closed Chat session", 'document.querySelector("#workspace").hidden');
    assert.equal(await evaluate('document.querySelector("#chat-draft").value'), "");
    assert.deepEqual(exceptions, []);
    return;
  }
  if (input.chatRefresh) {
    function checkpoint(mark) {
      writeSync(input.control_fd, Buffer.from(mark));
      const reply = Buffer.alloc(1);
      assert.equal(readSync(input.control_fd, reply), 1);
      assert.equal(reply.toString(), "K");
    }
    const count = path => requests.filter(url => new URL(url).pathname === path).length;
    const roomButton = '#chat-rows button[data-conversation-id="' + input.conversation + '"]';
    const refresh = '#window-chat [data-action="refresh"]';
    await click("#nav-chat");
    await waitFor("first conversation directory page", 'document.querySelectorAll("#chat-rows button").length === 12');
    await click("#chat-next");
    await waitFor("room on second directory page", 'document.querySelector("#chat-rows button")?.textContent === "现场排查"');
    await click(roomButton);
    await waitFor("first history page", 'document.querySelectorAll(".chat-entry").length === 16');
    await click("#chat-history-next");
    await waitFor("second history page", 'document.querySelectorAll(".chat-entry").length === 2 && ' +
      'document.querySelector(".chat-entry p")?.textContent === "现场记录 17\\n<em>以文字显示</em>"');

    checkpoint("N");
    const beforeRefresh = count("/api/conversation-messages");
    await keyboardActivate(refresh);
    await waitFor("refreshed second history page",
      'document.querySelectorAll(".chat-entry").length === 3 && ' +
      'document.querySelector(".chat-entry p")?.textContent === "现场记录 17\\n<em>以文字显示</em>" && ' +
      'document.querySelector(".chat-entry:last-child p")?.textContent === "现场记录 19\\n<em>以文字显示</em>"');
    assert.ok(await evaluate('!document.querySelector("#chat-previous").disabled && ' +
      'document.querySelector("#chat-next").disabled && ' +
      'document.querySelector("#chat-rows button")?.textContent === "现场排查" && ' +
      'document.querySelector(' + JSON.stringify(roomButton) + ')?.getAttribute("aria-pressed") === "true" && ' +
      '!document.querySelector("#chat-detail").hidden && ' +
      'document.querySelector("#chat-title").textContent === "现场排查" && ' +
      '!document.querySelector("#chat-history-previous").disabled && ' +
      'document.querySelector("#chat-history-next").disabled && ' +
      'document.querySelector("#status-chat").textContent === ""'));
    assert.equal(count("/api/conversation-messages"), beforeRefresh + 1);

    checkpoint("E");
    const beforeExpired = count("/api/conversation-messages");
    await keyboardActivate(refresh);
    await waitFor("history fallback after cursor expiry",
      'document.querySelectorAll(".chat-entry").length === 16 && ' +
      'document.querySelector(".chat-entry p")?.textContent === "现场记录 1\\n<em>以文字显示</em>" && ' +
      'document.querySelector("#chat-history-previous").disabled && ' +
      '!document.querySelector("#chat-history-next").disabled');
    assert.ok(await evaluate('!document.querySelector("#chat-previous").disabled && ' +
      'document.querySelector(' + JSON.stringify(roomButton) + ')?.getAttribute("aria-pressed") === "true" && ' +
      '!document.querySelector("#chat-detail").hidden && ' +
      'document.querySelector("#chat-title").textContent === "现场排查" && ' +
      'document.querySelector("#status-chat").textContent === ""'));
    assert.equal(count("/api/conversation-messages"), beforeExpired + 2);
    await click("#chat-history-next");
    await waitFor("fresh second history page",
      'document.querySelectorAll(".chat-entry").length === 3 && ' +
      'document.querySelector(".chat-entry p")?.textContent === "现场记录 17\\n<em>以文字显示</em>"');

    checkpoint("M");
    const beforeRemoved = count("/api/conversation-messages");
    await keyboardActivate(refresh);
    await waitFor("removed room cleared on refresh",
      '!document.querySelector("#chat-empty").hidden && !document.querySelector("#chat-previous").disabled');
    assert.ok(await evaluate('document.querySelector("#chat-rows button") === null && ' +
      'document.querySelector("#chat-detail").hidden && ' +
      'document.querySelector("#chat-content").textContent === "" && ' +
      'document.querySelector("#chat-title").textContent === "会话历史"'));
    assert.equal(count("/api/conversation-messages"), beforeRemoved);
    await click("#chat-previous");
    await waitFor("returned to first directory page", 'document.querySelectorAll("#chat-rows button").length === 12');

    await click('#chat-rows button[data-conversation-id="' + input.direct + '"]');
    await waitFor("accepted direct chat message",
      'document.querySelector(".chat-entry p")?.textContent === "私聊确认"');
    checkpoint("V");
    await keyboardActivate(refresh);
    await waitFor("revoked chat read on refresh",
      'document.querySelector("#status-chat").classList.contains("error")');
    assert.ok(await evaluate('document.querySelector("#chat-rows").textContent === "" && ' +
      'document.querySelector("#chat-detail").hidden && ' +
      'document.querySelector("#chat-content").textContent === "" && ' +
      'document.querySelector("#chat-previous").disabled && ' +
      'document.querySelector("#chat-next").disabled'));

    const readOnly = ["/api/session", "/api/session-end", "/api/conversations", "/api/conversation-messages"];
    assert.ok(requests.map(url => new URL(url).pathname).filter(path => path.startsWith("/api/"))
      .every(path => readOnly.includes(path)));
    await click("#logout");
    await waitFor("closed refreshed Chat", 'document.querySelector("#workspace").hidden');
    assert.deepEqual(exceptions, []);
    assert.ok(requests.every(url => new URL(url).origin === input.origin));
    return;
  }
  if (input.chat) {
    await click("#nav-chat");
    await waitFor("first conversation directory page", 'document.querySelectorAll("#chat-rows button").length === 12');
    assert.equal(await evaluate('document.querySelector("#chat-rows td:nth-child(2)").textContent'), "私聊");
    await click("#chat-next");
    await waitFor("room on second directory page", 'document.querySelector("#chat-rows button")?.textContent === "现场排查"');
    await click("#chat-previous");
    await waitFor("earlier conversations", 'document.querySelectorAll("#chat-rows button").length === 12');
    await click("#chat-next");
    await waitFor("room on second directory page again", 'document.querySelector("#chat-rows button")?.textContent === "现场排查"');
    await click('#chat-rows button[data-conversation-id="' + input.conversation + '"]');
    await waitFor("first permitted message page", 'document.querySelectorAll(".chat-entry").length === 16');
    assert.ok(await evaluate('document.querySelector("#chat-composer").hidden'));
    const firstMessage = await evaluate('(() => { const entry = document.querySelector(".chat-entry"); ' +
      'return {focus: document.activeElement.id, text: entry.querySelector("p").textContent, ' +
      'hasMarkup: !!entry.querySelector("em"), hasThreadButton: !!entry.querySelector("button")}; })()');
    assert.deepEqual(firstMessage, {focus: "chat-detail", text: "现场记录 1\n<em>以文字显示</em>",
      hasMarkup: false, hasThreadButton: false});
    await evaluate('document.querySelector("#chat-search-input").value = "before membership, private"');
    await click("#chat-search-submit");
    await waitFor("hidden history absent from search", 'document.querySelector("#chat-content .empty")?.textContent === "没有匹配消息。"');
    await click("#chat-search-clear");
    await waitFor("unfiltered visible history", 'document.querySelectorAll(".chat-entry").length === 16');
    await click('button[data-thread-id="' + input.chatThreadRoot + '"]');
    await waitFor("visible thread only", 'document.querySelectorAll(".chat-entry").length === 2 && ' +
      'document.querySelector(".chat-entry p").textContent.startsWith("现场记录 2\\n") && ' +
      'Array.from(document.querySelectorAll(".chat-entry p")).at(-1).textContent.startsWith("现场记录 18\\n")');
    assert.ok(await evaluate('document.querySelector("#chat-composer").hidden && !document.querySelector("#chat-thread-back").hidden'));
    await evaluate('document.querySelector("#chat-search-input").value = "记录 18"');
    await click("#chat-search-submit");
    await waitFor("literal search stays in the current thread", 'document.querySelectorAll(".chat-entry").length === 1 && ' +
      'document.querySelector(".chat-entry p").textContent.startsWith("现场记录 18")');
    await click("#chat-thread-back");
    await waitFor("back to unfiltered conversation history", 'document.querySelectorAll(".chat-entry").length === 16 && ' +
      '!document.querySelector("#chat-search-input").value');
    await click("#chat-history-next");
    await waitFor("later messages", 'document.querySelectorAll(".chat-entry").length === 2 && ' +
      'document.querySelector(".chat-entry p")?.textContent.startsWith("现场记录 17")');
    await click('button[data-thread-id="' + input.chatThreadRoot + '"]');
    await waitFor("thread opened from the later page", 'document.querySelector(".chat-entry p")?.textContent.startsWith("现场记录 2")');
    await click("#chat-thread-back");
    await waitFor("restored later conversation page", 'document.querySelectorAll(".chat-entry").length === 2 && ' +
      'document.querySelector(".chat-entry p")?.textContent.startsWith("现场记录 17")');
    await send("Emulation.setDeviceMetricsOverride", {
      width: 360, height: 800, screenWidth: 360, screenHeight: 800, deviceScaleFactor: 1, mobile: true,
    });
    await waitFor("narrow Chat viewport", "window.innerWidth === 360");
    assert.equal(await evaluate("document.documentElement.scrollWidth"), 360);
    await keyboardActivate('#window-chat [data-action="minimize"]');
    assert.ok(await evaluate('document.querySelector("#chat-content").textContent === "" && ' +
      'document.querySelector("#chat-rows").textContent === "" && document.querySelector("#chat-title").textContent === "会话历史"'));
    writeSync(input.control_fd, Buffer.from("R"));
    const signal = Buffer.alloc(1);
    assert.equal(readSync(input.control_fd, signal), 1);
    assert.equal(signal.toString(), "K");
    await keyboardActivate("#nav-chat");
    await waitFor("removed room no longer visible", '!document.querySelector("#chat-empty").hidden');
    assert.ok(await evaluate('document.querySelector("#chat-detail").hidden && ' +
      'document.querySelector("#chat-content").textContent === ""'));
    const readOnly = ["/api/session", "/api/session-end", "/api/conversations", "/api/conversation-messages"];
    assert.ok(requests.map(url => new URL(url).pathname).filter(path => path.startsWith("/api/"))
      .every(path => readOnly.includes(path)));
    await click("#logout");
    await waitFor("closed Chat", 'document.querySelector("#workspace").hidden');
    assert.deepEqual(exceptions, []);
    return;
  }
  if (input.applicationAction) {
    await keyboardActivate("#nav-applications");
    const application = '#application-rows button[data-application-id="' + input.application + '"]';
    await waitFor("scoped application", 'document.querySelector(' + JSON.stringify(application) + ') !== null');
    await keyboardActivate(application);
    const action = input.applicationAction === "Stop" ? "申请停止" : "申请启动";
    await waitFor("application lifecycle request", 'document.querySelector(".application-actions button")?.textContent === ' + JSON.stringify(action));
    await keyboardActivate(".application-actions button");
    await waitFor("the accepted application request", 'document.querySelector(".application-actions button")?.textContent === "查看任务"');
    assert.equal(applicationActionResponse?.response.status, 202);
    const response = await send("Network.getResponseBody", { requestId: applicationActionResponse.requestId });
    const { task_id: taskId } = JSON.parse(response.body);
    assert.match(taskId, /^task-/);
    await keyboardActivate(".application-actions button");
    const content = 'document.querySelector("#task-content").textContent';
    await waitFor("the original application task", '!document.querySelector("#task-detail").hidden && ' +
      content + '.includes(' + JSON.stringify(taskId) + ')');
    if (input.applicationAction === "Start") assert.ok(await evaluate(content + '.includes("等待审批")'));
    await verifyLatestTaskSelection(".application-actions button", taskId);
    assert.equal(requests.filter(url => new URL(url).pathname === "/api/application-action").length, 1);
    await click("#logout");
    await waitFor("cleared application controls", 'document.querySelector("#workspace").hidden && document.querySelector(".application-actions") === null');
    assert.deepEqual(exceptions, []);
    console.log(taskId);
    return;
  }
  if (input.applicationCatalog) {
    await click("#nav-applications");
    await waitFor("first application page", 'document.querySelectorAll("#application-rows button").length === 8');
    await click("#applications-next");
    await waitFor("the last application page", 'document.querySelector("#application-rows button")?.textContent === "catalog-8"');
    await click('#window-applications [data-action="refresh"]');
    await waitFor("refreshed application page", 'document.querySelector("#application-rows button")?.textContent === "catalog-8" && ' +
      '!document.getElementById("applications-previous").disabled');
    await click("#applications-previous");
    await waitFor("return to the first application page", 'document.querySelectorAll("#application-rows button").length === 8');
    await click('#application-rows button[data-application-id="' + input.application + '"]');
    await waitFor("first release page", 'document.querySelectorAll(".release-list li").length === 8');
    assert.ok(await evaluate('document.querySelector(".application-actions") === null'));
    assert.ok(await evaluate('document.activeElement.id === "application-detail" && document.querySelector(".release-list").textContent.includes("已选用")'));
    await click("#releases-next");
    await waitFor("second release page", 'document.querySelectorAll(".release-list li").length === 1 && document.querySelector(".release-list li strong").textContent === "9.0.0"');
    await click('#window-applications [data-action="refresh"]');
    await waitFor("refreshed release page", 'document.querySelectorAll(".release-list li").length === 1 && ' +
      'document.querySelector(".release-list li strong").textContent === "9.0.0" && ' +
      '!document.getElementById("application-detail").hidden');
    await send("Emulation.setDeviceMetricsOverride", {
      width: 360, height: 800, screenWidth: 360, screenHeight: 800, deviceScaleFactor: 1, mobile: true,
    });
    await waitFor("narrow catalog viewport", "window.innerWidth === 360");
    assert.equal(await evaluate("document.documentElement.scrollWidth"), 360);
    await click("#nav-tasks");
    await waitFor("another app stays open", 'document.querySelectorAll("#task-rows button").length > 0');
    await keyboardActivate('#window-applications [data-action="minimize"]');
    assert.ok(await evaluate('document.querySelector("#application-content").textContent === "" && document.querySelector("#application-rows").textContent === ""'));
    writeSync(input.control_fd, Buffer.from("R"));
    const signal = Buffer.alloc(1);
    assert.equal(readSync(input.control_fd, signal), 1);
    assert.equal(signal.toString(), "K");
    await keyboardActivate("#nav-applications");
    await waitFor("release scope checked again", 'document.querySelector("#application-content .error") !== null');
    assert.ok(await evaluate('document.querySelector(".release-list") === null && document.querySelectorAll("#task-rows button").length > 0'));
    await click("#logout");
    await waitFor("cleared catalog on disconnect", 'document.querySelector("#workspace").hidden && document.querySelector("#application-rows").textContent === ""');
    assert.deepEqual(exceptions, []);
    return;
  }
  if (input.navigateBack) {
    await click("#nav-node");
    await waitFor("populated inventory", 'document.querySelector("#node-view").textContent.includes(' + JSON.stringify(input.node) + ')');
    const history = await send("Page.getNavigationHistory");
    const prior = history.entries[history.currentIndex];
    await send("Page.navigate", { url: "about:blank" });
    await waitFor("navigation away", 'location.href === "about:blank"');
    await send("Page.navigateToHistoryEntry", { entryId: prior.id });
    await waitFor("unpaired page after Back", 'document.querySelector("#workspace")?.hidden && !document.querySelector("#pairing").hidden');
    assert.ok(await evaluate('document.querySelector("#principal").textContent === "" && document.querySelector("#node-view").textContent === ""'));
    assert.equal(await evaluate("location.origin"), input.origin);
    assert.deepEqual(exceptions, []);
    return;
  }
  if (input.endSession) {
    await click("#nav-node");
    await waitFor("populated inventory", 'document.querySelector("#node-view").textContent.includes(' + JSON.stringify(input.node) + ')');
    await click("#nav-tasks");
    await waitFor("visible task", 'document.querySelector("#task-rows button") !== null');
    await selectTask(input.task);
    await waitFor("authorized result", 'document.querySelector("#task-content").textContent.includes("成功")');
    await keyboardActivate("#open-launcher");
    await send("Input.insertText", { text: "节点" });
    assert.ok(await evaluate('document.getElementById("launcher").open && document.getElementById("launcher-query").value === "节点"'));
    const reads = requests.filter(url => new URL(url).pathname.startsWith("/api/")).length;
    writeSync(input.control_fd, Buffer.from("R"));
    if (input.realIdle) {
      await delay(270_000);
      assert.ok(await evaluate('!document.querySelector("#workspace").hidden && document.querySelector("#task-content").textContent.includes("成功")'));
      assert.equal(requests.filter(url => new URL(url).pathname.startsWith("/api/")).length, reads);
    }
    const signal = Buffer.alloc(1);
    assert.equal(readSync(input.control_fd, signal), 1);
    assert.equal(signal.toString(), "K");
    await waitFor("redaction after the native Shell session ends", 'document.querySelector("#workspace").hidden');
    assert.ok(await evaluate('document.querySelector("#node-view").textContent === "" && ' +
      'document.querySelector("#task-content").textContent === "" && document.querySelector("#task-rows").textContent === "" && ' +
      'document.querySelector("#principal").textContent === "" && !document.querySelector("#pairing").hidden && ' +
      '!document.getElementById("launcher").open && document.getElementById("launcher-query").value === "" && ' +
      'document.getElementById("launcher-apps").children.length === 0 && document.activeElement.id === "code"'));
    assert.deepEqual(exceptions, []);
    return;
  }
  if (input.control_fd !== undefined) return verifyRevokedWindow();
  await send("Emulation.setDeviceMetricsOverride", {
    width: 1280, height: 860, screenWidth: 1280, screenHeight: 860, deviceScaleFactor: 1, mobile: false,
  });
  await click("#nav-node");
  await waitFor("authorized node", 'document.getElementById("node-view").textContent.includes(' +
    JSON.stringify(input.node) + ')');
  assert.ok(await evaluate('document.activeElement.id === "title-node" && ' +
    'document.getElementById("code").value === "" && document.cookie === "" && ' +
    'localStorage.length === 0 && sessionStorage.length === 0'));

  const reserves = await evaluate(`Array.from(document.querySelectorAll("#node-view .card"))
    .filter(card => ["状态存储", "见证存储"].includes(card.querySelector("h2").textContent))
    .map(card => ({ fields: Object.fromEntries(Array.from(card.querySelectorAll("dt"),
      label => [label.textContent, label.nextElementSibling.textContent])),
      warnings: Array.from(card.querySelectorAll(".reserve-low"), item => item.textContent) }))`);
  const [state, witness] = reserves;
  assert.deepEqual(state.warnings, [input.inode_observed ?
    "可用 inode 已低于预留数量。" : "无法核对本文件系统配置的 inode 预留数量。"]);
  assert.deepEqual(witness.warnings, ["可用字节已低于预留空间。"]);
  assert.equal(state.fields["预留 inode"], 9007199254740991n.toLocaleString("zh-CN"));
  assert.equal(witness.fields["预留 inode"], "0");
  assert.ok(input.inode_observed ? /^[0-9,]+$/.test(state.fields["可用 inode"]) :
    state.fields["可用 inode"] === "文件系统未提供");

  await click("#nav-tasks");
  await waitFor("first page", 'document.querySelectorAll("#task-rows button").length === 20');
  assert.ok(await evaluate(`document.querySelector("#window-node").getBoundingClientRect().right <=
    document.querySelector("#window-tasks").getBoundingClientRect().left &&
    document.querySelector("#active-app").textContent === "任务中心"`));
  assert.ok(await evaluate(`(() => {
    const tasks = document.querySelector("#window-tasks .window-body");
    tasks.scrollTop = tasks.scrollHeight;
    const independent = tasks.scrollTop > 0 && document.scrollingElement.scrollTop === 0 &&
      document.querySelector("#window-node .window-body").scrollTop === 0;
    tasks.scrollTop = 0;
    return independent;
  })()`));
  await click('#window-tasks [data-action="maximize"]');
  assert.ok(await evaluate('document.querySelector("#window-node").hidden && document.querySelector("#window-tasks").classList.contains("maximized")'));
  await click('#window-tasks [data-action="maximize"]');
  assert.ok(await evaluate('!document.querySelector("#window-node").hidden'));
  await click("#nav-node");
  assert.ok(await evaluate('document.activeElement.id === "title-node" && !document.querySelector("#window-tasks").hidden'));
  await click("#nav-tasks");
  await click("#next");
  await waitFor("second page", 'document.querySelectorAll("#task-rows button").length === 2');
  await click("#previous");
  await waitFor("return to first page", 'document.querySelectorAll("#task-rows button").length === 20');

  await send("Emulation.setDeviceMetricsOverride", {
    width: 360, height: 800, screenWidth: 360, screenHeight: 800, deviceScaleFactor: 1, mobile: true,
  });
  await waitFor("narrow viewport", "window.innerWidth === 360");
  await selectTask(input.task);
  await waitFor("visible task result", 'document.getElementById("task-content").textContent.includes("成功") && ' +
    'document.getElementById("task-content").textContent.includes(' + JSON.stringify(input.task) + ')');
  assert.ok(await evaluate('document.activeElement.id === "task-detail" && ' +
    'document.getElementById("task-detail").getBoundingClientRect().bottom > 0 && ' +
    'document.getElementById("task-detail").getBoundingClientRect().top < window.innerHeight'));
  assert.equal(await evaluate("document.documentElement.scrollWidth"), 360);
  assert.ok(input.history.length > 3);
  await click(".task-history summary");
  await waitFor("first history page", 'document.querySelectorAll(".task-history li").length === 3');
  assert.deepEqual(await evaluate('Array.from(document.querySelectorAll(".task-history time"), t => t.dateTime)'),
    input.history.slice(0, 3).map(item => item.at));
  await click(".history-controls button:last-child");
  const last = input.history.at(-1);
  await waitFor("settled history revision", 'document.querySelector(".task-history li:last-child strong")' +
    '?.textContent.includes(' + JSON.stringify(last.reference.version + " · 成功") + ')');
  const historyText = await evaluate('document.querySelector(".task-history ol").textContent');
  assert.ok(historyText.includes(last.run_id) && historyText.includes(last.operation_refs[0].resource_id));
  assert.ok(await evaluate('document.activeElement === document.querySelector(".task-history ol")'));
  assert.equal(await evaluate("document.documentElement.scrollWidth"), 360);
  await click(".history-controls button:first-child");
  await waitFor("previous history page", 'document.querySelector(".task-history strong")?.textContent.startsWith("r1 ·")');
  await click(".task-history summary");
  await waitFor("closed history", 'document.querySelectorAll(".task-history li").length === 0');
  await click("#preview-artifact");
  await waitFor("verified artifact preview", 'document.getElementById("artifact-json")?.textContent.includes(' +
    JSON.stringify(input.node) + ')');
  assert.ok(await evaluate('document.activeElement.id === "artifact-json"'));
  await verifyDownload(input.digest);
  await click("#close-task");
  assert.ok(await evaluate('document.getElementById("task-detail").hidden && ' +
    'document.activeElement.dataset.taskId === ' + JSON.stringify(input.task)));

  await selectTask(input.large_task);
  await waitFor("large artifact reference", 'document.querySelector(".artifact-reference")?.textContent.includes(' +
    JSON.stringify(input.large_digest) + ')');
  await click("#preview-artifact");
  await waitFor("size limit", 'document.querySelector(".artifacts .message")?.textContent.includes("64 KiB")');
  assert.ok((await verifyDownload(input.large_digest)).length > 2 * 128 * 1024);
  await selectTask(input.pending);
  await waitFor("pending Task action", 'document.querySelector(".task-cancel button") !== null');
  await click('#window-tasks [data-action="minimize"]');
  assert.ok(await evaluate(`document.querySelector("#nav-tasks").dataset.state === "minimized" &&
    document.querySelector("#task-content").textContent === "" && document.activeElement.id === "title-node"`));
  await click("#nav-tasks");
  await waitFor("restored pending Task", 'document.querySelector(".task-cancel button") !== null');
  await click('#window-tasks [data-action="close"]');
  assert.ok(await evaluate('document.querySelector("#nav-tasks").dataset.state === "closed" && document.querySelector("#task-rows").textContent === ""'));
  await click("#nav-tasks");
  await waitFor("reopened task list", 'document.querySelectorAll("#task-rows button").length === 20');
  assert.ok(await evaluate('document.querySelector("#task-detail").hidden'));
  await selectTask(input.pending);
  await waitFor("same pending Task", 'document.querySelector(".task-cancel button") !== null');
  const cancelRequests = () => requests.filter(url => new URL(url).pathname === "/api/cancel-pending-task").length;
  assert.equal(cancelRequests(), 0);
  await click(".task-cancel button");
  await waitFor("authoritative cancellation", 'document.getElementById("task-content").textContent.includes("已取消")');
  assert.ok(await evaluate('!document.querySelector(".task-cancel button") && document.activeElement.id === "task-detail"'));
  assert.equal(cancelRequests(), 1);
  await click("#logout");
  await waitFor("cleared session", 'document.getElementById("workspace").hidden && ' +
    'document.getElementById("task-content").textContent === ""');
  assert.ok(await evaluate('document.querySelector("#node-view").textContent === "" && document.querySelectorAll(".app-window:not([hidden])").length === 0'));
  assert.deepEqual(exceptions, []);
  assert.ok(requests.length > 6 && requests.every((url) => new URL(url).origin === input.origin));
}

try {
  await test();
} finally {
  chrome.kill("SIGTERM");
}
