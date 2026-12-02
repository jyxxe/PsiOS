export function chatView(request, byId, element, message) {
  const rows = byId("chat-rows");
  const detail = byId("chat-detail");
  const content = byId("chat-content");
  const title = byId("chat-title");
  const notice = byId("status-chat");
  const previous = byId("chat-previous");
  const next = byId("chat-next");
  const earlier = byId("chat-history-previous");
  const later = byId("chat-history-next");
  const threadBack = byId("chat-thread-back");
  const search = byId("chat-search");
  const searchInput = byId("chat-search-input");
  const searchClear = byId("chat-search-clear");
  const searchStatus = byId("chat-search-status");

  let listRevision = 0;
  let historyRevision = 0;
  let directory = [null];
  let nextConversation = null;
  let history = {};
  let roomHistory = {};
  let nextMessage = null;
  let selection = null;
  let selectedName = "";
  const composer = chatComposer(request, byId, message, (id, root) => {
    if (!detail.hidden && selection === id && history.root === root) void loadHistory(id, selectedName, history);
  });

  function clearHistory(keepComposer = false) {
    historyRevision += 1;
    detail.hidden = true;
    if (keepComposer) composer.suspend();
    else composer.hide();
    title.textContent = "会话历史";
    threadBack.hidden = true;
    searchInput.value = "";
    searchClear.hidden = true;
    message(searchStatus, "");
    content.replaceChildren();
    earlier.disabled = later.disabled = true;
  }

  function hide(keepComposer = false) {
    listRevision += 1;
    rows.replaceChildren();
    byId("chat-empty").hidden = true;
    previous.disabled = next.disabled = true;
    clearHistory(keepComposer);
    message(notice, "");
  }

  function reset() {
    directory = [null];
    history = roomHistory = {};
    nextConversation = nextMessage = selection = null;
    selectedName = "";
    hide();
  }

  function renderHistory(items) {
    const thread = element("ol", undefined, "chat-thread");
    for (const item of items) {
      const entry = element("li", undefined, "chat-entry");
      const at = element("time", item.accepted_at);
      at.dateTime = item.accepted_at;
      entry.append(element("strong", item.from, "mono"), at,
                   element("p", item.text ?? "当前消息类型无法显示。"));
      if (!history.root && item.thread_id) {
        const open = element("button", "打开线程");
        open.type = "button";
        open.dataset.threadId = item.thread_id;
        open.addEventListener("click", () => loadHistory(selection, selectedName,
          { root: item.thread_id, term: history.term, focus: true }));
        entry.append(open);
      }
      thread.append(entry);
    }
    const empty = history.term ? "没有匹配消息。" : "当前没有可见消息。";
    content.replaceChildren(items.length ? thread : element("p", empty, "empty"));
  }

  async function loadHistory(id, name, { pages = [null], root = null, term = null, focus = false } = {}) {
    const revision = ++historyRevision;
    if (selection !== id || history.root !== root) {
      composer.hide();
      nextMessage = null;
    }
    selection = id;
    selectedName = name;
    history = { pages, root, term };
    for (const button of rows.querySelectorAll("button")) {
      button.setAttribute("aria-pressed", String(button.dataset.conversationId === id));
    }
    title.textContent = root ? `${name} · 线程` : name;
    threadBack.hidden = !root;
    searchInput.value = term ?? "";
    searchClear.hidden = term === null;
    message(searchStatus, "");
    detail.hidden = false;
    content.replaceChildren(element("p", "正在读取消息…"));
    earlier.disabled = later.disabled = true;
    if (focus) detail.focus();
    try {
      const page = await request("/api/conversation-messages", { id, cursor: pages.at(-1), thread_id: root, contains: term });
      if (revision !== historyRevision) return;
      if (!root) roomHistory = history;
      nextMessage = page.next_cursor;
      renderHistory(page.items);
      composer.show(id, root);
      earlier.disabled = pages.length === 1;
      later.disabled = !nextMessage;
    } catch (error) {
      if (revision !== historyRevision) return;
      if (error.code === "CursorExpired" && pages.length > 1) {
        nextMessage = null;
        await loadHistory(id, name, { root, term, focus });
        return;
      }
      if (error.code === "PermissionDenied" || error.code === "NotFound") {
        history = { pages: [null], root, term };
        nextMessage = null;
      }
      composer.hide();
      content.replaceChildren(element("p", error.message, "message error"));
    }
  }

  async function loadList(pages = directory, selected = selection, savedHistory = history) {
    hide(selected !== null);
    const revision = listRevision;
    message(notice, "正在读取会话…");
    try {
      const page = await request("/api/conversations", { after_id: pages.at(-1) });
      if (revision !== listRevision) return;
      directory = pages;
      nextConversation = page.next_after_id;
      next.disabled = !nextConversation;
      previous.disabled = directory.length === 1;
      const result = document.createDocumentFragment();
      for (const conversation of page.items) {
        const name = element("button", conversation.name);
        name.type = "button";
        name.dataset.conversationId = conversation.id;
        name.setAttribute("aria-pressed", "false");
        name.addEventListener("click", () => loadHistory(conversation.id, conversation.name, { focus: true }));
        const cell = element("td");
        cell.append(name);
        const kind = conversation.kind === "DirectMessage" ? "私聊" : "房间";
        const label = conversation.lifecycle === "Archived" ? kind + " · 已归档" : kind;
        const row = element("tr");
        row.append(cell, element("td", label));
        result.append(row);
      }
      rows.append(result);
      byId("chat-empty").hidden = page.items.length !== 0;
      message(notice, "");
      const restored = page.items.find(conversation => conversation.id === selected);
      if (restored) {
        void loadHistory(restored.id, restored.name, savedHistory);
      } else {
        selection = null;
        history = {};
        nextMessage = null;
        composer.hide();
      }
    } catch (error) {
      if (revision === listRevision) {
        composer.hide();
        message(notice, error.message, true);
      }
    }
  }

  previous.addEventListener("click", () => loadList(directory.slice(0, -1), null));
  next.addEventListener("click", () => loadList([...directory, nextConversation], null));
  earlier.addEventListener("click", () => loadHistory(selection, selectedName,
    { ...history, pages: history.pages.slice(0, -1) }));
  later.addEventListener("click", () => loadHistory(selection, selectedName,
    { ...history, pages: [...history.pages, nextMessage] }));
  threadBack.addEventListener("click", () => loadHistory(selection, selectedName, { ...roomHistory, focus: true }));
  search.addEventListener("submit", event => {
    event.preventDefault();
    if (!selection) return;
    const term = searchInput.value || null;
    if (term && new TextEncoder().encode(term).length > 256) {
      message(searchStatus, "搜索词最多包含 256 个 UTF-8 字节。", true);
      return;
    }
    void loadHistory(selection, selectedName, { root: history.root, term });
  });
  searchClear.addEventListener("click", () => {
    searchInput.focus();
    void loadHistory(selection, selectedName, { root: history.root });
  });
  byId("close-chat").addEventListener("click", () => {
    const button = rows.querySelector('button[aria-pressed="true"]');
    selection = null;
    selectedName = "";
    history = roomHistory = {};
    nextMessage = null;
    clearHistory();
    button?.setAttribute("aria-pressed", "false");
    button?.focus();
  });
  return {
    show: () => loadList(),
    hide,
    reset() { reset(); composer.reset(); },
    capability: composer.capability,
    refresh: () => loadList(),
  };
}


function chatComposer(request, byId, message, committed) {
  const form = byId("chat-composer");
  const draft = byId("chat-draft");
  const send = byId("chat-send");
  const forget = byId("chat-forget");
  const status = byId("chat-send-status");
  const unconfirmed = new Map();
  let enabled = false;
  let conversation = null;
  let thread = null;
  let revision = 0;
  let busy = false;
  let prepared = null;

  function update() {
    draft.readOnly = busy || prepared !== null;
    send.disabled = busy;
    send.textContent = prepared ? "核对并重试" : "发送";
    forget.hidden = prepared === null;
    forget.disabled = busy;
  }

  function hide() {
    revision += 1;
    conversation = thread = null;
    busy = false;
    prepared = null;
    draft.value = "";
    form.hidden = true;
    message(status, "");
    update();
  }

  function show(id, root) {
    if (!enabled) return;
    if (conversation !== id || thread !== root) {
      hide();
      conversation = id;
      thread = root;
      if (unconfirmed.has(JSON.stringify([id, root]))) message(status, "上次发送结果待核实。请先查看消息。", true);
    }
    form.hidden = false;
  }

  form.addEventListener("submit", async event => {
    event.preventDefault();
    if (busy || !conversation) return;
    const id = conversation;
    const root = thread;
    const scope = JSON.stringify([id, root]);
    const attempt = ++revision;
    busy = true;
    update();
    try {
      if (!prepared) {
        if (new TextEncoder().encode(draft.value).length > 4096) {
          message(status, "消息最多包含 4096 个 UTF-8 字节。", true);
          return;
        }
        message(status, "正在检查消息…");
        const reply = await request("/api/chat-prepare", { id, thread_id: root, text: draft.value });
        if (attempt !== revision) return;
        prepared = reply.prepared;
        update();
      }
      unconfirmed.set(scope, attempt);
      message(status, "正在提交消息…");
      await request("/api/chat-send", { prepared });
      if (unconfirmed.get(scope) === attempt) unconfirmed.delete(scope);
      if (attempt !== revision) return;
      prepared = null;
      draft.value = "";
      message(status, "已记录发送回执。");
      committed(id, root);
    } catch (error) {
      if (attempt !== revision) return;
      const note = prepared ? "发送结果待核实。重试会复用同一请求。" : "";
      message(status, note ? error.message + " " + note : error.message, true);
    } finally {
      if (attempt === revision) {
        busy = false;
        update();
      }
    }
  });

  forget.addEventListener("click", () => {
    prepared = null;
    draft.value = "";
    message(status, "请先查看会话历史，核对上一次发送结果。");
    update();
    draft.focus();
  });
  return {
    show, hide,
    suspend() { form.hidden = true; },
    reset() { hide(); unconfirmed.clear(); },
    capability(value) { enabled = value; },
  };
}
