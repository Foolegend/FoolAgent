/* 拙愚智能 前端：原生 JS，无构建、无第三方依赖。
 * 通过 POST /api/chat 读取 SSE 流，实时渲染 agent 的每个处理步骤。
 */
(() => {
  "use strict";

  // ── DOM ────────────────────────────────────────────────
  const messagesEl = document.getElementById("messages");
  const inputEl = document.getElementById("input");
  const sendBtn = document.getElementById("send");
  const voiceBtn = document.getElementById("voice");
  const speakBtn = document.getElementById("speak");
  const hintTextEl = document.getElementById("hint-text");
  const resetBtn = document.getElementById("reset");
  const statusEl = document.getElementById("status");
  const modelLine = document.getElementById("model-line");
  const configBanner = document.getElementById("config-banner");
  const configBannerText = document.getElementById("config-banner-text");
  const workspaceEl = document.getElementById("workspace");
  const modeEl = document.getElementById("mode");
  const sidebarEl = document.getElementById("sidebar");
  const sessionListEl = document.getElementById("session-list");
  const newSessionBtn = document.getElementById("new-session");
  const sidebarToggleBtn = document.getElementById("sidebar-toggle");
  const sortBtn = document.getElementById("session-sort");
  const manageBtn = document.getElementById("session-manage");
  const bulkBar = document.getElementById("session-bulk");
  const bulkDeleteBtn = document.getElementById("session-delete-selected");
  const selectAllBox = document.getElementById("session-select-all");

  const EMPTY_TEMPLATE = messagesEl.innerHTML;
  const SESSION_KEY = "dayu.session";
  const MODE_KEY = "dayu.mode";
  const SORT_KEY = "dayu.sort";
  const SPEAK_KEY = "dayu.speak";
  const MAX_STEP_LABEL = 999;

  // 操作权限模式：ask = 每次写文件/执行命令都要点允许；auto = 自动放行
  const MODE_LABELS = {
    ask: "每次询问",
    auto: "自动允许",
  };

  const TOOL_META = {
    read: { icon: "📄", label: "读取文件" },
    write: { icon: "✍️", label: "写入文件" },
    edit: { icon: "🩹", label: "编辑文件" },
    bash: { icon: "💻", label: "执行命令" },
    delegate: { icon: "🤝", label: "派给子 agent" },
  };

  const state = {
    busy: false,
    controller: null,
    sessionId: readSession(),
    mode: readMode(),
    sessions: [],
    sort: readSort(),
    managing: false,
    selected: new Set(),
    // 正在后台跑的那一轮：切走会话时不打断它，切回来还能接着看
    running: null,
    voice: "idle",
    voiceDetail: "",
    speak: readSpeak(),
    // 模型没配置好时的原因；非空时页面顶部显示提示并阻止发送
    configError: "",
  };

  const DEFAULT_HINT = "Enter 发送 / Shift+Enter 换行";
  const MAX_VOICE_MS = 120 * 1000;
  const BROWSER_SPEECH_TIMEOUT_MS = 1500;
  let voiceCapture = null;
  let voiceMaxTimer = null;
  let speechTimer = null;
  let speechId = 0;
  let serverSpeechPending = false;
  let infoPollTimer = null;
  const INFO_POLL_MS = 5000;

  // ── 会话 id ────────────────────────────────────────────
  function readSession() {
    try {
      return localStorage.getItem(SESSION_KEY) || "";
    } catch {
      return "";
    }
  }

  function saveSession(id) {
    if (!id) return;
    state.sessionId = id;
    try {
      localStorage.setItem(SESSION_KEY, id);
    } catch {
      /* 隐私模式下 localStorage 不可用，忽略 */
    }
  }

  // ── 会话列表 ───────────────────────────────────────────
  function readSort() {
    try {
      return localStorage.getItem(SORT_KEY) === "name" ? "name" : "time";
    } catch {
      return "time";
    }
  }

  function saveSort(value) {
    try {
      localStorage.setItem(SORT_KEY, value);
    } catch {
      /* 隐私模式下 localStorage 不可用，忽略 */
    }
  }

  function newSessionId() {
    try {
      if (window.crypto && typeof crypto.randomUUID === "function") {
        return crypto.randomUUID().replace(/-/g, "");
      }
    } catch {
      /* 老浏览器没有 randomUUID，走下面的兜底 */
    }
    return Date.now().toString(36) + Math.random().toString(36).slice(2, 10);
  }

  async function getJSON(url) {
    const response = await fetch(url);
    if (!response.ok) {
      let detail = `HTTP ${response.status}`;
      try {
        const data = await response.json();
        if (data && data.error) detail += `：${data.error}`;
      } catch {
        /* 非 JSON 错误体，保留状态码 */
      }
      throw new Error(detail);
    }
    return response.json();
  }

  async function postJSON(url, body) {
    const response = await fetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    return response.json();
  }

  async function refreshSessions() {
    try {
      const data = await getJSON("/api/sessions");
      state.sessions = Array.isArray(data.sessions) ? data.sessions : [];
    } catch (err) {
      console.warn("读取会话列表失败：", err);
      return;
    }
    renderSessionList();
  }

  /** 会话列表当前该显示的条目（含还没落盘的新会话），按当前排序规则排好。 */
  function visibleSessions() {
    const items = state.sessions.slice();
    // 刚建好、还没落盘的会话先占个位置，第一次提问后才出现在磁盘上
    if (state.sessionId && !items.some((item) => item.id === state.sessionId)) {
      items.unshift({ id: state.sessionId, title: "新会话", pending: true });
    }
    if (state.sort === "name") {
      items.sort((a, b) => (a.title || "").localeCompare(b.title || "", "zh-CN"));
    }
    return items;
  }

  function titleOf(id) {
    const found = state.sessions.find((item) => item.id === id);
    return found && found.title ? found.title : id;
  }

  function renderSessionList() {
    if (!sessionListEl) return;
    // 正在改名时别重绘，否则输入框会被刷掉
    if (sessionListEl.querySelector(".session-edit")) return;
    sessionListEl.innerHTML = "";

    const items = visibleSessions();
    if (items.length === 0) {
      const hint = el("div", "session-empty");
      hint.textContent = "还没有会话";
      sessionListEl.appendChild(hint);
      updateBulkBar();
      return;
    }

    const runningId = state.running ? state.running.id : "";
    for (const item of items) {
      const row = el("div", "session-item");
      row.dataset.id = item.id;
      row.title = item.title || "未命名会话";
      if (item.id === state.sessionId) row.classList.add("active");
      if (item.id === runningId) row.classList.add("running");
      if (state.managing && state.selected.has(item.id)) row.classList.add("selected");

      if (state.managing) {
        const check = el("input", "session-check");
        check.type = "checkbox";
        check.checked = state.selected.has(item.id);
        check.disabled = item.id === runningId;
        check.addEventListener("change", () => {
          if (check.checked) state.selected.add(item.id);
          else state.selected.delete(item.id);
          row.classList.toggle("selected", check.checked);
          updateBulkBar();
        });
        row.appendChild(check);
      }

      const title = el("span", "session-title");
      title.textContent = item.title || "未命名会话";
      row.appendChild(title);

      if (!state.managing) {
        const rename = el("button", "session-rename");
        rename.type = "button";
        rename.title = "重命名";
        rename.textContent = "✎";
        rename.addEventListener("click", (event) => {
          event.stopPropagation();
          startRename(row, item);
        });

        const remove = el("button", "session-delete");
        remove.type = "button";
        remove.title = item.id === runningId ? "任务运行中，结束后才能删除" : "删除会话";
        remove.textContent = "🗑";
        remove.disabled = item.id === runningId;
        remove.addEventListener("click", (event) => {
          event.stopPropagation();
          deleteSessions([item.id]);
        });

        row.append(rename, remove);
      }

      row.addEventListener("click", (event) => {
        if (event.target.closest("button, input, .session-edit")) return;
        if (state.managing) {
          if (state.selected.has(item.id)) state.selected.delete(item.id);
          else state.selected.add(item.id);
          renderSessionList();
          updateBulkBar();
          return;
        }
        switchSession(item.id);
      });
      sessionListEl.appendChild(row);
    }
    updateBulkBar();
  }

  function renderSortButton() {
    if (!sortBtn) return;
    sortBtn.title = state.sort === "name" ? "排序：名称" : "排序：最近更新";
    sortBtn.classList.toggle("active", state.sort === "name");
  }

  function toggleSort() {
    state.sort = state.sort === "name" ? "time" : "name";
    saveSort(state.sort);
    renderSortButton();
    renderSessionList();
  }

  function toggleManage() {
    state.managing = !state.managing;
    state.selected.clear();
    if (manageBtn) {
      manageBtn.textContent = state.managing ? "完成" : "管理";
      manageBtn.classList.toggle("active", state.managing);
    }
    renderSessionList();
    updateBulkBar();
  }

  function updateBulkBar() {
    if (!bulkBar) return;
    bulkBar.hidden = !state.managing;
    if (!state.managing) return;

    const runningId = state.running ? state.running.id : "";
    const items = visibleSessions();
    const ids = items.map((item) => item.id);
    for (const id of [...state.selected]) {
      if (!ids.includes(id) || id === runningId) state.selected.delete(id);
    }

    const selectable = ids.filter((id) => id !== runningId);
    const count = state.selected.size;
    if (bulkDeleteBtn) {
      bulkDeleteBtn.disabled = count === 0;
      bulkDeleteBtn.textContent = count > 0 ? `删除所选（${count}）` : "删除所选";
    }
    if (selectAllBox) {
      selectAllBox.checked =
        selectable.length > 0 && selectable.every((id) => state.selected.has(id));
      selectAllBox.indeterminate = count > 0 && !selectAllBox.checked;
    }
  }

  function toggleSelectAll() {
    if (!selectAllBox) return;
    const runningId = state.running ? state.running.id : "";
    state.selected.clear();
    if (selectAllBox.checked) {
      for (const item of visibleSessions()) {
        if (item.id !== runningId) state.selected.add(item.id);
      }
    }
    renderSessionList();
  }

  async function deleteSessions(ids) {
    const runningId = state.running ? state.running.id : "";
    const targets = ids.filter((id) => id && id !== runningId);
    if (targets.length === 0) return;

    const message =
      targets.length === 1
        ? `删除会话「${titleOf(targets[0])}」？`
        : `删除选中的 ${targets.length} 个会话？`;
    if (typeof window.confirm === "function" && !window.confirm(message)) return;

    try {
      await postJSON("/api/session/delete", { session_ids: targets });
    } catch (err) {
      console.warn("删除会话失败：", err);
      return;
    }

    const gone = new Set(targets);
    state.sessions = state.sessions.filter((item) => !gone.has(item.id));
    for (const id of targets) state.selected.delete(id);

    if (gone.has(state.sessionId)) {
      saveSession(newSessionId());
      messagesEl.innerHTML = EMPTY_TEMPLATE;
      setStatus("idle", "空闲");
    }
    renderSessionList();
    refreshSessions();
  }

  /** 行内改名：Enter / 失焦保存，Esc 取消。 */
  function startRename(row, item) {
    if (row.querySelector(".session-edit")) return;
    const titleEl = row.querySelector(".session-title");
    if (!titleEl) return;

    const input = el("input", "session-edit");
    input.type = "text";
    input.maxLength = 60;
    input.value = item.title || "";
    let done = false;

    const finish = async (commit) => {
      if (done) return;
      done = true;
      const value = input.value.trim();
      input.replaceWith(titleEl);
      if (!commit) return;

      titleEl.textContent = value || item.title || "未命名会话";
      try {
        const data = await postJSON("/api/session/title", {
          session_id: item.id,
          title: value,
        });
        item.title = data.title || value || item.title;
        titleEl.textContent = item.title;
        row.title = item.title;
      } catch (err) {
        console.warn("重命名失败：", err);
      }
      refreshSessions();
    };

    input.addEventListener("keydown", (event) => {
      if (event.key === "Enter") {
        event.preventDefault();
        finish(true);
      } else if (event.key === "Escape") {
        event.preventDefault();
        finish(false);
      }
    });
    input.addEventListener("blur", () => finish(true));

    titleEl.replaceWith(input);
    input.focus();
    input.select();
  }

  async function switchSession(id) {
    if (!id) return;
    closeSidebar();
    if (id === state.sessionId) return;
    stopSpeaking();

    // 切走不打断后台任务：请求继续跑，跑完会落盘，切回来还能看到结果。
    saveSession(id);
    renderSessionList();

    // 切回正在跑的那个会话：把实时画面直接挂回来，别去读盘（盘上还没有这一轮）
    if (state.running && state.running.id === id) {
      messagesEl.innerHTML = "";
      if (state.running.userRow) messagesEl.appendChild(state.running.userRow);
      messagesEl.appendChild(state.running.turn.root);
      scrollToBottom(true);
      return;
    }
    await loadHistory(id);
  }

  function startNewSession() {
    // 正在跑的任务留在后台，切回对应会话还能接着看
    stopSpeaking();
    saveSession(newSessionId());
    messagesEl.innerHTML = EMPTY_TEMPLATE;
    setStatus(state.busy ? "running" : "idle", state.busy ? "处理中" : "空闲");
    renderSessionList();
    refreshSessions();
    closeSidebar();
    inputEl.focus();
  }

  async function loadHistory(id) {
    messagesEl.innerHTML = "";
    try {
      const data = await getJSON(
        `/api/history?session_id=${encodeURIComponent(id)}`
      );
      renderHistory(
        Array.isArray(data.messages) ? data.messages : [],
        Array.isArray(data.subagent_events) ? data.subagent_events : []
      );
    } catch (err) {
      console.warn("读取会话历史失败：", err);
    }
    if (!messagesEl.querySelector(".msg")) {
      messagesEl.innerHTML = EMPTY_TEMPLATE;
    }
    scrollToBottom(true);
  }

  function messageText(content) {
    if (typeof content === "string") return content;
    if (Array.isArray(content)) {
      return content
        .filter((block) => block && block.type === "text")
        .map((block) => block.text || "")
        .join("\n");
    }
    return "";
  }

  /** 从 tool_result 的 content 里取纯文本。 */
  function toolResultText(content) {
    if (typeof content === "string") return content;
    if (Array.isArray(content)) {
      return content
        .filter((block) => block && block.type === "text")
        .map((block) => block.text || "")
        .join("\n");
    }
    return "";
  }

  /** 处理步骤标题行可折叠：实时视图和历史回放共用。 */
  function attachTraceToggle(trace, head) {
    head.addEventListener("click", () => {
      trace.classList.toggle("collapsed");
    });
  }

  /** 模型思考块：默认收起，点开看全文。实时视图和历史回放共用。 */
  function renderThinkingBlock(text) {
    const wrap = el("div", "item think");
    const details = el("details");
    const summary = el("summary");
    summary.textContent = `模型思考（${String(text).length} 字符）`;
    const body = el("div", "item-body");
    body.textContent = text;
    details.append(summary, body);
    wrap.appendChild(details);
    return wrap;
  }

  /** 旧会话的历史渲染：按「提问 → 模型轮次」切分，恢复第 1 步 / 第 2 步的编号。 */
  function renderHistory(messages, subagentEvents) {
    // 工具结果在后续的 user 消息里，先建索引，画卡片时才能带上结果
    const results = new Map();
    for (const message of messages) {
      if (!message || message.role !== "user" || !Array.isArray(message.content)) {
        continue;
      }
      for (const block of message.content) {
        if (block && block.type === "tool_result" && block.tool_use_id) {
          results.set(block.tool_use_id, toolResultText(block.content));
        }
      }
    }

    // 子 agent 的过程事件按父工具调用 id 归类
    const subagentByTool = new Map();
    for (const item of subagentEvents) {
      if (!item || typeof item.tool_id !== "string") continue;
      if (!subagentByTool.has(item.tool_id)) subagentByTool.set(item.tool_id, []);
      subagentByTool.get(item.tool_id).push(item.event || {});
    }

    // 一条带正文的 user 消息 = 新一轮提问；之后的 assistant / tool_result 都属于它
    const turns = [];
    for (const message of messages) {
      if (!message || typeof message !== "object") continue;
      if (message.role === "user") {
        const text = messageText(message.content);
        if (text) {
          turns.push({ question: text, parts: [] });
        } else if (turns.length > 0) {
          turns[turns.length - 1].parts.push(message);
        }
      } else if (message.role === "assistant" && turns.length > 0) {
        turns[turns.length - 1].parts.push(message);
      }
    }

    for (const turn of turns) {
      if (turn.question) addUserMessage(turn.question);
      renderHistoryTurn(turn.parts, results, subagentByTool);
    }
  }

  /** 一轮里的每个 assistant 消息就是一步，和实时视图的编号保持一致。 */
  function renderHistoryTurn(parts, results, subagentByTool) {
    const assistants = parts.filter((message) => message.role === "assistant");
    if (assistants.length === 0) return;

    const row = el("div", "msg assistant");
    const avatar = el("div", "avatar");
    avatar.textContent = "F";
    avatar.setAttribute("aria-hidden", "true");
    const body = el("div", "content");

    const trace = el("div", "trace");
    const head = el("div", "trace-head");
    const title = el("span");
    title.textContent = "处理步骤";
    const count = el("span", "trace-count");
    count.textContent = `${assistants.length} 步`;
    head.append(title, count);
    attachTraceToggle(trace, head);

    const steps = el("div", "steps");
    const answerParts = [];

    assistants.forEach((message, index) => {
      const blocks = Array.isArray(message.content) ? message.content : [];
      const hasTools = blocks.some((block) => block && block.type === "tool_use");

      const stepBox = el("div", "step");
      const stepHead = el("div", "step-head");
      const stepIndex = el("span", "step-index");
      stepIndex.textContent = Math.min(index + 1, MAX_STEP_LABEL);
      const stepLabel = el("span", "step-label");
      stepLabel.textContent = `第 ${index + 1} 步`;
      const stepState = el("span", "step-state");
      stepState.textContent = "完成";
      stepHead.append(stepIndex, stepLabel, stepState);

      const items = el("div", "step-items");
      for (const block of blocks) {
        if (!block || typeof block !== "object") continue;
        if (block.type === "thinking" && block.thinking) {
          items.appendChild(renderThinkingBlock(block.thinking));
        } else if (block.type === "text" && block.text) {
          if (hasTools) {
            // 调工具前的过渡性文字：和实时视图一样收进步骤明细
            items.appendChild(renderHistoryNote(block.text));
          } else {
            answerParts.push(block.text);
          }
        } else if (block.type === "tool_use") {
          items.appendChild(renderHistoryTool(block, results, subagentByTool));
        }
      }

      stepBox.append(stepHead, items);
      steps.appendChild(stepBox);
    });

    trace.append(head, steps);
    body.appendChild(trace);

    if (answerParts.length > 0) {
      const answer = el("div", "answer");
      answer.innerHTML = renderMarkdown(answerParts.join("\n\n"));
      body.appendChild(answer);
    }

    row.append(avatar, body);
    messagesEl.appendChild(row);
  }

  function renderHistoryNote(text) {
    const note = el("div", "item note");
    note.innerHTML = renderMarkdown(text);
    return note;
  }

  /** 回放的单步工具卡片：整张可折叠，结果再套一层折叠。 */
  function renderHistoryTool(tool, results, subagentByTool) {
    const meta = TOOL_META[tool.name] || { icon: "⚙️", label: "调用工具" };
    const box = el("details", "tool done");
    box.open = true;

    const toolHead = el("summary", "tool-head");
    const icon = el("span", "tool-icon");
    icon.textContent = meta.icon;
    const label = el("span", "tool-label");
    label.textContent = meta.label;
    const badge = el("span", "tool-name");
    badge.textContent = tool.name || "tool";
    const status = el("span", "tool-status");
    status.textContent = "完成";
    toolHead.append(icon, label, badge, status);

    const args = el("pre");
    args.textContent = formatArgs(tool.name, tool.input || {});
    box.append(toolHead, args);

    const output = results.get(tool.id);
    if (typeof output === "string" && output && looksLikeError(output)) {
      status.textContent = "出错";
      box.classList.add("error");
    }
    if (typeof output === "string" && output) {
      const resultBox = el("details", "tool-result");
      const summary = el("summary");
      summary.textContent = `查看结果（${output.length} 字符）`;
      const pre = el("pre");
      pre.textContent = output;
      resultBox.append(summary, pre);
      box.appendChild(resultBox);
    }

    const events = subagentByTool.get(tool.id);
    if (events && events.length > 0) {
      const log = el("div", "subagent-log");
      renderSubagentStatic(log, events);
      box.appendChild(log);
    }
    return box;
  }

  /** 回放子 agent 的过程：每步一张可折叠小卡片，和实时视图一致。 */
  function renderSubagentStatic(container, events) {
    const pending = new Map();
    for (const event of events) {
      const kind = event && event.type;
      if (kind === "tool_call") {
        const row = el("details", "sub-tool");
        row.open = true;
        const meta = TOOL_META[event.name] || { icon: "⚙️", label: "调用工具" };
        const head = el("summary", "sub-tool-head");
        const icon = el("span", "tool-icon");
        icon.textContent = meta.icon;
        const label = el("span", "tool-label");
        label.textContent = meta.label;
        const badge = el("span", "tool-name");
        badge.textContent = event.name || "tool";
        const status = el("span", "tool-status");
        status.textContent = "运行中…";
        head.append(icon, label, badge, status);

        const args = el("pre", "sub-tool-args");
        args.textContent = formatArgs(event.name, event.input || {});
        const out = el("pre", "sub-tool-out");
        out.hidden = true;

        row.append(head, args, out);
        container.appendChild(row);
        pending.set(event.id || "", { row, status, out });
      } else if (kind === "tool_result") {
        const sub = pending.get(event.id || "");
        if (!sub) continue;
        const text = String(event.output ?? "");
        const failed = looksLikeError(text);
        sub.status.textContent = failed ? "失败" : "完成";
        sub.row.classList.add(failed ? "error" : "done");
        sub.out.hidden = false;
        sub.out.textContent = truncate(text, 1200);
      } else if (kind === "tool_denied") {
        appendSubagentNote(container, `用户拒绝执行 ${event.name || "操作"}`);
      } else if (kind === "error") {
        appendSubagentNote(container, `错误：${event.message || ""}`);
      } else if (kind === "log") {
        appendSubagentNote(container, event.text || "");
      }
    }
  }

  function appendSubagentNote(container, text) {
    if (!text) return;
    const line = el("div", "sub-tool-note");
    line.textContent = text;
    container.appendChild(line);
  }

  function closeSidebar() {
    if (sidebarEl) sidebarEl.classList.remove("open");
  }

  // ── 操作权限模式 ──────────────────────────────────────────
  function readMode() {
    try {
      const saved = localStorage.getItem(MODE_KEY);
      return saved === "auto" ? "auto" : "ask";
    } catch {
      return "ask";
    }
  }

  function saveMode(mode) {
    state.mode = mode === "auto" ? "auto" : "ask";
    try {
      localStorage.setItem(MODE_KEY, state.mode);
    } catch {
      /* 隐私模式下 localStorage 不可用，忽略 */
    }
    renderMode();
  }

  function renderMode() {
    if (!modeEl) return;
    const label = MODE_LABELS[state.mode] || MODE_LABELS.ask;
    modeEl.textContent = label;
    modeEl.classList.toggle("auto", state.mode === "auto");
    modeEl.title =
      state.mode === "auto"
        ? "当前：自动允许写文件 / 执行命令（点一下改回逐次询问）"
        : "当前：写文件 / 执行命令前都要你点允许（点一下改成自动允许）";
  }

  function toggleMode() {
    const next = state.mode === "auto" ? "ask" : "auto";
    saveMode(next);
    if (next === "auto") {
      setStatus("running", "自动允许");
      console.warn("已切到自动允许：agent 的写文件和命令执行不再逐次确认。");
    } else {
      setStatus("idle", "空闲");
    }
  }

  // ── 小工具 ─────────────────────────────────────────────
  function el(tag, className) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    return node;
  }

  // Markdown 渲染在独立文件 web/markdown.js 里，便于单独测试。
  // 如果它没加载成功，退化为「转义 + 换行」，保证内容可读且不会执行 HTML。
  const renderMarkdown =
    (window.FoolMarkdown && window.FoolMarkdown.renderMarkdown) ||
    ((text) =>
      String(text ?? "")
        .replace(/[&<>"']/g, (ch) => ({
          "&": "&amp;",
          "<": "&lt;",
          ">": "&gt;",
          '"': "&quot;",
          "'": "&#39;",
        }[ch]))
        .replace(/\n/g, "<br>"));

  function truncate(text, limit = 600) {
    const str = String(text ?? "");
    if (str.length <= limit) return str;
    return `${str.slice(0, limit)}\n…（共 ${str.length} 字符）`;
  }

  /** 把工具参数整理成一眼能看懂的文本。 */
  function formatArgs(name, args) {
    if (!args || typeof args !== "object") return String(args ?? "");
    switch (name) {
      case "bash": {
        let out = `$ ${args.command ?? ""}`;
        if (args.timeout && args.timeout !== 60) out += `\n# timeout: ${args.timeout}s`;
        return out;
      }
      case "write":
        return `path: ${args.path ?? ""}\n\n${truncate(args.content, 800)}`;
      case "edit":
        return (
          `path: ${args.path ?? ""}\n\n` +
          `--- 原文 ---\n${truncate(args.old_text, 400)}\n\n` +
          `+++ 新文 +++\n${truncate(args.new_text, 400)}`
        );
      case "read": {
        const lines = [`path: ${args.path ?? ""}`];
        if (args.offset) lines.push(`offset: ${args.offset}`);
        if (args.limit && args.limit !== 2000) lines.push(`limit: ${args.limit}`);
        return lines.join("\n");
      }
      case "delegate": {
        const lines = [`agent: ${args.agent ?? ""}`];
        if (args.timeout) lines.push(`timeout: ${args.timeout}s`);
        lines.push("", truncate(args.task, 600));
        return lines.join("\n");
      }
      default:
        return JSON.stringify(args, null, 2);
    }
  }

  function looksLikeError(output) {
    const text = String(output ?? "");
    return /^错误[：:]/.test(text) || /\[exit code\]\s*[1-9]/.test(text);
  }

  // ── 滚动 ───────────────────────────────────────────────
  function nearBottom() {
    return (
      messagesEl.scrollHeight - messagesEl.scrollTop - messagesEl.clientHeight < 160
    );
  }

  // 用户往上翻时暂停自动滚动；翻回底部后恢复。用持续状态而不是每次算，
  // 避免内容快速增高时“刚好不算在底部”导致再也不跟着滚。
  let stickToBottom = true;

  messagesEl.addEventListener(
    "scroll",
    () => {
      stickToBottom = nearBottom();
    },
    { passive: true }
  );

  function scrollToBottom(force = false) {
    if (force) stickToBottom = true;
    if (!stickToBottom) return;
    messagesEl.scrollTo({ top: messagesEl.scrollHeight, behavior: "auto" });
  }

  // ── 状态 ───────────────────────────────────────────────
  function setStatus(kind, text) {
    statusEl.className = `status ${kind}`;
    statusEl.textContent = text;
  }

  function setBusy(busy) {
    state.busy = busy;
    sendBtn.classList.toggle("stop", busy);
    sendBtn.textContent = busy ? "停止" : "发送";
    sendBtn.disabled = false;
    resetBtn.disabled = busy;
    statusEl.setAttribute("aria-busy", busy ? "true" : "false");
  }

  // ── 消息渲染 ───────────────────────────────────────────
  function removeEmptyState() {
    const empty = messagesEl.querySelector(".empty");
    if (empty) empty.remove();
  }

  function addUserMessage(text) {
    const row = el("div", "msg user");
    const bubble = el("div", "user-bubble");
    bubble.textContent = text;
    row.appendChild(bubble);
    messagesEl.appendChild(row);
    return row;
  }

  function createAssistantTurn() {
    const root = el("article", "msg assistant");
    const avatar = el("div", "avatar");
    avatar.textContent = "F";
    avatar.setAttribute("aria-hidden", "true");

    const content = el("div", "content");

    const trace = el("div", "trace");
    trace.hidden = true;
    const traceHead = el("div", "trace-head");
    const traceTitle = el("span");
    traceTitle.textContent = "处理步骤";
    const traceCount = el("span", "trace-count");
    traceCount.textContent = "0 步";
    traceHead.append(traceTitle, traceCount);
    attachTraceToggle(trace, traceHead);
    const steps = el("div", "steps");
    trace.append(traceHead, steps);

    const answer = el("div", "answer");

    const working = el("div", "working");
    const spinner = el("span", "spinner");
    const workingText = el("span");
    workingText.textContent = "Agent 正在处理…";
    working.append(spinner, workingText);

    content.append(trace, answer, working);
    root.append(avatar, content);

    const turn = {
      root,
      hasAnswer: false,
      hasError: false,
      finished: false,
      stepCount: 0,
      currentStep: null,
      tools: new Map(),
      confirms: new Map(),
      liveText: "",
      liveThinking: "",
      thinkingParts: null,
      renderTimer: null,
      spoken: false,

      addStep(number) {
        trace.hidden = false;
        this.stepCount += 1;
        traceCount.textContent = `${this.stepCount} 步`;
        if (this.currentStep) {
          this.currentStep.state.textContent = "完成";
          this.currentStep.box.classList.remove("active");
        }

        const box = el("div", "step active");
        const head = el("div", "step-head");
        const index = el("span", "step-index");
        index.textContent = Math.min(number || this.stepCount, MAX_STEP_LABEL);
        const label = el("span", "step-label");
        label.textContent = `第 ${number || this.stepCount} 步`;
        const stepState = el("span", "step-state");
        stepState.textContent = "进行中";
        head.append(index, label, stepState);
        const items = el("div", "step-items");
        box.append(head, items);
        steps.appendChild(box);

        this.currentStep = { box, items, state: stepState };
      },

      ensureStep() {
        if (!this.currentStep) this.addStep(this.stepCount + 1);
        return this.currentStep;
      },

      addThinking(text) {
        const step = this.ensureStep();
        step.items.appendChild(renderThinkingBlock(text));
      },

      // ── 流式增量 ────────────────────────────────────────
      appendDelta(kind, text) {
        const chunk = String(text ?? "");
        if (!chunk) return;
        if (kind === "thinking") {
          this.liveThinking += chunk;
          this.renderThinking();
          return;
        }
        // 开始输出正文，说明思考结束了
        this.collapseThinking();
        this.liveText += chunk;
        this.scheduleAnswer();
      },

      /** 思考结束：把正在展开的思考块收起来。 */
      collapseThinking() {
        if (this.thinkingParts) this.thinkingParts.details.open = false;
      },

      /** 增量来得很快，攒 50ms 再重绘一次 Markdown。 */
      scheduleAnswer() {
        if (this.renderTimer) return;
        this.renderTimer = setTimeout(() => {
          this.renderTimer = null;
          this.renderAnswer();
        }, 50);
      },

      renderAnswer() {
        if (!this.liveText) return;
        answer.innerHTML = renderMarkdown(this.liveText);
        scrollToBottom();
      },

      renderThinking() {
        const step = this.ensureStep();
        if (!this.thinkingParts) {
          const wrap = el("div", "item think");
          const details = el("details");
          details.open = true; // 思考中先展开，思考结束后再收起
          const summary = el("summary");
          const body = el("div", "item-body");
          details.append(summary, body);
          wrap.appendChild(details);
          step.items.appendChild(wrap);
          this.thinkingParts = { details, summary, body };
        }
        this.thinkingParts.summary.textContent = `模型思考（${this.liveThinking.length} 字符）`;
        this.thinkingParts.body.textContent = this.liveThinking;
      },

      /**
       * 这一步的文字是中间过程（后面还要调工具），从回答区挪进步骤明细。
       * 只有真正结束的最终回答才留在回答区。
       */
      flushLive() {
        if (this.liveThinking) {
          this.collapseThinking();
          this.liveThinking = "";
          this.thinkingParts = null;
        }
        if (this.liveText) {
          const text = this.liveText;
          this.liveText = "";
          this.addNote(text);
          answer.innerHTML = "";
        }
      },

      addNote(text) {
        const step = this.ensureStep();
        const note = el("div", "item note");
        note.innerHTML = renderMarkdown(text);
        step.items.appendChild(note);
      },

      addTool(id, name, args) {
        const step = this.ensureStep();
        const meta = TOOL_META[name] || { icon: "⚙️", label: "调用工具" };
        // 整张卡片可折叠（和历史回放一致）：标题行常驻，参数/结果收进卡片
        const box = el("details", "tool");
        box.open = true;
        const head = el("summary", "tool-head");
        const icon = el("span", "tool-icon");
        icon.textContent = meta.icon;
        const label = el("span", "tool-label");
        label.textContent = meta.label;
        const badge = el("span", "tool-name");
        badge.textContent = name || "tool";
        const status = el("span", "tool-status");
        status.textContent = "运行中…";
        head.append(icon, label, badge, status);

        const argsEl = el("pre");
        argsEl.textContent = formatArgs(name, args);

        // 子 agent 的实时进度（delegate 专用）：嵌套的小工具卡片，边跑边追加
        const logEl = el("div", "subagent-log");
        logEl.hidden = true;

        const resultBox = el("details", "tool-result");
        resultBox.hidden = true;
        const summary = el("summary");
        summary.textContent = "查看结果";
        const outputEl = el("pre");
        resultBox.append(summary, outputEl);

        let bodySummary = null;
        if (name === "delegate") {
          // 派活卡片整体可折叠：标题行常驻，任务描述和子 agent 过程收进 body，
          // 步骤多了点一下就能收起来，不影响看别的。
          const body = el("details", "tool-body");
          body.open = true;
          bodySummary = el("summary", "tool-body-summary");
          bodySummary.textContent = "任务与子 agent 过程";
          body.append(bodySummary, argsEl, logEl);
          box.append(head, body, resultBox);
        } else {
          box.append(head, argsEl, logEl, resultBox);
        }
        step.items.appendChild(box);

        const key = id || `anon-${step.items.children.length}`;
        this.tools.set(key, {
          box, status, resultBox, summary, outputEl, logEl, bodySummary,
        });
      },

      /** 取（并显示）某个 delegate 卡片里的子 agent 进度区。 */
      subagentLog(id) {
        const entry = this.tools.get(id || "");
        if (!entry || !entry.logEl) return null;
        entry.logEl.hidden = false;
        entry.subTools = entry.subTools || new Map();
        return { entry, wrap: entry.logEl };
      },

      /** 子 agent 调了一次工具：在 delegate 卡片里补一张可折叠的小卡片。 */
      addSubagentTool(id, ev) {
        const log = this.subagentLog(id);
        if (!log) return;
        const meta = TOOL_META[ev.name] || { icon: "⚙️", label: "调用工具" };

        // 整张卡片就是一个 <details>：收起时只剩「图标 + 工具名 + 状态」，
        // 点开才看参数和结果，步骤多的时候不会糊成一大片。
        const row = el("details", "sub-tool");
        row.open = true;
        const head = el("summary", "sub-tool-head");
        const icon = el("span", "tool-icon");
        icon.textContent = meta.icon;
        const label = el("span", "tool-label");
        label.textContent = meta.label;
        const badge = el("span", "tool-name");
        badge.textContent = ev.name || "tool";
        const status = el("span", "tool-status");
        status.textContent = "运行中…";
        head.append(icon, label, badge, status);

        const argsEl = el("pre", "sub-tool-args");
        argsEl.textContent = formatArgs(ev.name, ev.input || {});
        const outEl = el("pre", "sub-tool-out");
        outEl.hidden = true;

        row.append(head, argsEl, outEl);
        log.wrap.appendChild(row);
        log.entry.subTools.set(ev.id || "", { row, status, outEl });

        if (log.entry.bodySummary) {
          const count = log.entry.subTools.size;
          log.entry.bodySummary.textContent = `任务与子 agent 过程（${count} 步）`;
        }
      },

      /** 子 agent 的工具跑完了：更新状态和结果。 */
      finishSubagentTool(id, ev) {
        const log = this.subagentLog(id);
        if (!log) return;
        const sub = log.entry.subTools.get(ev.id || "");
        if (!sub) return;
        const text = String(ev.output ?? "");
        const failed = looksLikeError(text);
        sub.status.textContent = failed ? "失败" : "完成";
        sub.row.classList.add(failed ? "error" : "done");
        sub.outEl.hidden = false;
        sub.outEl.textContent = truncate(text, 1200);
      },

      /** 子 agent 的其它提示（被拒绝、出错、普通日志）。 */
      addSubagentNote(id, text) {
        const log = this.subagentLog(id);
        if (!log || !text) return;
        const line = el("div", "sub-tool-note");
        line.textContent = text;
        log.wrap.appendChild(line);
      },

      finishTool(id, name, output) {
        const key = id || "";
        let entry = this.tools.get(key);
        if (!entry) {
          // 极端情况下只收到了结果，补一张卡片，避免信息丢失
          this.addTool(id, name, {});
          entry = this.tools.get(key || `anon-${this.currentStep.items.children.length}`);
        }
        if (!entry) return;
        const text = String(output ?? "");
        const failed = looksLikeError(text);
        entry.status.textContent = failed ? "出错" : "完成";
        entry.box.classList.add(failed ? "error" : "done");
        entry.summary.textContent = `查看结果（${text.length} 字符）`;
        entry.outputEl.textContent = text || "（无输出）";
        entry.resultBox.hidden = false;
        if (failed) entry.resultBox.open = true;
      },

      addError(message) {
        this.hasError = true;
        const step = this.ensureStep();
        const box = el("div", "item error");
        box.textContent = String(message ?? "未知错误");
        step.items.appendChild(box);
      },

      // ── 操作确认 ──────────────────────────────────────────
      addConfirm(id, name, args) {
        const step = this.ensureStep();
        const box = el("div", "confirm");

        const head = el("div", "confirm-head");
        const icon = el("span", "tool-icon");
        icon.textContent = "⚠️";
        const label = el("span", "tool-label");
        label.textContent = "需要你确认";
        const badge = el("span", "tool-name");
        badge.textContent = name || "tool";
        head.append(icon, label, badge);

        const desc = el("pre", "confirm-desc");
        desc.textContent = formatArgs(name, args);

        const actions = el("div", "confirm-actions");
        const allow = el("button", "confirm-allow");
        allow.textContent = "允许";
        allow.type = "button";
        const deny = el("button", "confirm-deny");
        deny.textContent = "拒绝";
        deny.type = "button";
        actions.append(allow, deny);

        const status = el("div", "confirm-status");
        status.textContent = "等待你的选择…";

        box.append(head, desc, actions, status);
        step.items.appendChild(box);

        const send = (approved) => {
          allow.disabled = true;
          deny.disabled = true;
          status.textContent = approved ? "已允许，正在执行…" : "已拒绝";
          fetch("/api/confirm", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ request_id: id, approved }),
          }).catch((err) => {
            status.textContent = `提交失败：${err && err.message ? err.message : err}`;
          });
        };
        allow.addEventListener("click", () => send(true));
        deny.addEventListener("click", () => send(false));

        this.confirms.set(id, { box, allow, deny, status });
      },

      finishConfirm(id, approved, reason) {
        const entry = this.confirms.get(id);
        if (!entry) return;
        entry.allow.disabled = true;
        entry.deny.disabled = true;
        entry.status.textContent = approved
          ? "已允许"
          : reason || "已拒绝";
        entry.box.classList.toggle("denied", !approved);
      },

      setAnswer(text) {
        this.collapseThinking();
        this.hasAnswer = true;
        this.liveText = "";
        answer.innerHTML = renderMarkdown(text);
      },

      finish(kind) {
        if (this.finished) return;
        this.finished = true;
        this.collapseThinking();
        if (this.renderTimer) {
          clearTimeout(this.renderTimer);
          this.renderTimer = null;
        }
        working.remove();
        root.classList.toggle("stopped", kind === "stopped");
        if (this.currentStep) {
          this.currentStep.state.textContent = kind === "stopped" ? "已停止" : "完成";
          this.currentStep.box.classList.remove("active");
        }
      },
    };

    return turn;
  }

  // ── SSE 读取 ───────────────────────────────────────────
  async function readEventStream(body, onEvent) {
    const reader = body.getReader();
    const decoder = new TextDecoder("utf-8");
    let buffer = "";

    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true }).replace(/\r/g, "");

      let boundary;
      while ((boundary = buffer.indexOf("\n\n")) !== -1) {
        const raw = buffer.slice(0, boundary);
        buffer = buffer.slice(boundary + 2);
        const payload = raw
          .split("\n")
          .filter((line) => line.startsWith("data:"))
          .map((line) => line.slice(5).trimStart())
          .join("\n");
        if (!payload) continue;
        try {
          onEvent(JSON.parse(payload));
        } catch (err) {
          console.warn("无法解析 SSE 事件：", raw, err);
        }
      }
    }

    const tail = buffer.trim();
    if (tail.startsWith("data:")) {
      try {
        onEvent(JSON.parse(tail.replace(/^data:\s*/, "")));
      } catch (err) {
        console.warn("无法解析尾部 SSE 事件：", tail, err);
      }
    }
  }

  function handleEvent(ev, turn) {
    switch (ev.type) {
      case "session":
        // 只有还在看这个会话时才把它记成当前会话；
        // 切走之后后台那一轮发来的 session 事件不能把选中项改回去
        if (state.sessionId === ev.session_id || !state.running) {
          saveSession(ev.session_id);
        }
        break;
      case "step":
        // 上一步的文字如果还没定性（后面还要调工具），先挪进步骤明细
        turn.flushLive();
        turn.addStep(ev.step);
        break;
      case "text_delta":
        turn.appendDelta("text", ev.text || "");
        break;
      case "thinking_delta":
        turn.appendDelta("thinking", ev.text || "");
        break;
      case "thinking":
        turn.addThinking(ev.text || "");
        break;
      case "assistant_text":
        turn.addNote(ev.text || "");
        break;
      case "tool_call":
        turn.flushLive();
        turn.addTool(ev.id, ev.name, ev.input);
        break;
      case "tool_result":
        turn.finishTool(ev.id, ev.name, ev.output);
        break;
      case "subagent_event": {
        const sub = ev.event || {};
        switch (sub.type) {
          case "tool_call":
            turn.addSubagentTool(ev.id, sub);
            break;
          case "tool_result":
            turn.finishSubagentTool(ev.id, sub);
            break;
          case "tool_denied":
            turn.addSubagentNote(ev.id, `用户拒绝执行 ${sub.name || "操作"}`);
            break;
          case "error":
            turn.addSubagentNote(ev.id, `错误：${sub.message || ""}`);
            break;
          case "log":
            turn.addSubagentNote(ev.id, sub.text || "");
            break;
          default:
            break;
        }
        break;
      }
      case "confirm":
        turn.addConfirm(ev.id, ev.name, ev.input);
        break;
      case "confirm_result":
        turn.finishConfirm(ev.id, ev.approved, ev.reason);
        break;
      case "error":
        turn.addError(ev.message);
        break;
      case "final":
        turn.setAnswer(ev.text || "");
        speakFinal(turn, ev.text || "");
        break;
      case "done":
        if (!turn.hasAnswer && !turn.hasError && ev.text) {
          turn.setAnswer(ev.text);
          speakFinal(turn, ev.text);
        }
        turn.finish("done");
        // 这一轮结束后标题可能已经自动生成，刷新一下侧栏
        refreshSessions();
        break;
      default:
        break;
    }
  }

  // ── 语音播报 ───────────────────────────────────────────
  function readSpeak() {
    try {
      return localStorage.getItem(SPEAK_KEY) !== "off";
    } catch {
      return true;
    }
  }

  function saveSpeak() {
    try {
      localStorage.setItem(SPEAK_KEY, state.speak ? "on" : "off");
    } catch {
      /* 隐私模式下 localStorage 不可用，忽略 */
    }
  }

  function speechSupported() {
    return Boolean(
      window &&
        window.speechSynthesis &&
        typeof window.speechSynthesis.speak === "function" &&
        typeof window.SpeechSynthesisUtterance === "function"
    );
  }

  function renderSpeakButton() {
    if (!speakBtn) return;
    speakBtn.disabled = false;
    speakBtn.classList.toggle("active", state.speak);
    const label = state.speak
      ? "语音播报：开（点击关闭）"
      : "语音播报：关（点击开启）";
    speakBtn.title = label;
    speakBtn.setAttribute("aria-label", label);
    speakBtn.setAttribute("aria-pressed", state.speak ? "true" : "false");
  }

  function toggleSpeak() {
    state.speak = !state.speak;
    saveSpeak();
    if (!state.speak) stopSpeaking();
    renderSpeakButton();
  }

  function clearSpeechTimer() {
    if (speechTimer) {
      clearTimeout(speechTimer);
      speechTimer = null;
    }
  }

  function stopSpeaking() {
    speechId += 1;
    clearSpeechTimer();
    if (speechSupported()) {
      try {
        window.speechSynthesis.cancel();
      } catch {
        /* 取消失败忽略 */
      }
    }
    if (serverSpeechPending) {
      serverSpeechPending = false;
      postJSON("/api/tts/stop", {}).catch(() => {
        /* 停止请求失败忽略 */
      });
    }
  }

  /**
   * 浏览器语音合成不可用时的兜底：让服务端用系统 TTS 朗读。
   * 例如 snap 版 Chromium 被沙箱限制，speechSynthesis 存在但不出声。
   */
  function speakOnServer(text) {
    if (!state.speak) return;
    serverSpeechPending = true;
    setHintText("正在准备语音播报…");
    const clearHint = () => {
      if (hintTextEl && hintTextEl.textContent === "正在准备语音播报…") {
        setHintText(DEFAULT_HINT);
      }
    };
    postJSON("/api/tts", { text })
      .then((data) => {
        clearHint();
        if (data && data.ok) return;
        serverSpeechPending = false;
        const message = (data && data.error) || "未知错误";
        console.warn("服务端语音播报失败：", message);
        setHintText(`语音播报失败：${message}`, true);
      })
      .catch((err) => {
        clearHint();
        serverSpeechPending = false;
        const message = err && err.message ? err.message : String(err);
        console.warn("语音播报失败：", message);
        setHintText(`语音播报失败：${message}`, true);
      });
  }

  /** 把 Markdown 回答整理成适合朗读的纯文本（去掉代码块与标记符号）。 */
  function speechPlainText(markdown) {
    let text = String(markdown ?? "");
    text = text.replace(/(?:```|~~~)[\s\S]*?(?:```|~~~)/g, " ");
    text = text.replace(/!\[([^\]]*)\]\([^)]*\)/g, "$1");
    text = text.replace(/\[([^\]]+)\]\([^)]*\)/g, "$1");
    text = text.replace(/<[^>]+>/g, " ");
    text = text.replace(/^\s*(?:[-*_]\s*){3,}$/gm, " ");
    text = text.replace(/^\s{0,3}#{1,6}\s+/gm, "");
    text = text.replace(/^\s{0,3}>\s?/gm, "");
    text = text.replace(/^\s*(?:[-*+]|\d+[.)])\s+/gm, "");
    text = text.replace(/\|/g, " ");
    text = text.replace(/[*_~`]+/g, "");
    text = text.replace(/\s+/g, " ").trim();
    return text;
  }

  function getSpeechVoices() {
    if (!speechSupported() || typeof window.speechSynthesis.getVoices !== "function") {
      return [];
    }
    try {
      return window.speechSynthesis.getVoices() || [];
    } catch {
      return [];
    }
  }

  function pickSpeechVoice(lang, voices) {
    const list = Array.isArray(voices) ? voices : getSpeechVoices();
    if (!list.length) return null;
    const lower = String(lang || "").toLowerCase();
    const prefix = lower.slice(0, 2);
    return (
      list.find((voice) => String(voice.lang || "").toLowerCase() === lower) ||
      list.find((voice) =>
        String(voice.lang || "").toLowerCase().startsWith(prefix)
      ) ||
      null
    );
  }

  function speakText(text) {
    if (!state.speak) return;
    const plain = speechPlainText(text);
    if (!plain) return;
    stopSpeaking();
    const id = speechId;
    if (!speechSupported()) {
      speakOnServer(plain);
      return;
    }
    const voices = getSpeechVoices();
    if (!voices.length) {
      // snap 版 Chromium 常见：API 在但没有任何可用声音，直接走服务端
      speakOnServer(plain);
      return;
    }

    const lang =
      (document.documentElement && document.documentElement.lang) || "zh-CN";
    let utterance;
    try {
      utterance = new window.SpeechSynthesisUtterance(plain);
    } catch {
      speakOnServer(plain);
      return;
    }
    utterance.lang = lang;
    const voice = pickSpeechVoice(lang, voices);
    if (voice) utterance.voice = voice;

    const attempt = { started: false, fellBack: false };
    const fallback = () => {
      if (id !== speechId || attempt.started || attempt.fellBack) return;
      attempt.fellBack = true;
      clearSpeechTimer();
      try {
        window.speechSynthesis.cancel();
      } catch {
        /* 取消失败忽略 */
      }
      speakOnServer(plain);
    };
    utterance.onstart = () => {
      if (id !== speechId) return;
      attempt.started = true;
      clearSpeechTimer();
    };
    utterance.onerror = () => fallback();

    try {
      window.speechSynthesis.speak(utterance);
    } catch {
      fallback();
      return;
    }
    clearSpeechTimer();
    speechTimer = setTimeout(fallback, BROWSER_SPEECH_TIMEOUT_MS);
  }

  function speakFinal(turn, text) {
    if (!turn || turn.spoken || !text) return;
    turn.spoken = true;
    speakText(text);
  }

  // ── 语音输入 ───────────────────────────────────────────
  function setHintText(text, isError) {
    if (!hintTextEl) return;
    hintTextEl.textContent = text || DEFAULT_HINT;
    hintTextEl.classList.toggle("error", Boolean(isError));
  }

  function setVoiceState(next, detail) {
    const value =
      next === "starting" ||
      next === "recording" ||
      next === "transcribing" ||
      next === "loading"
        ? next
        : "idle";
    state.voice = value;
    state.voiceDetail = typeof detail === "string" ? detail : "";
    if (voiceBtn) {
      voiceBtn.disabled =
        value === "starting" ||
        value === "transcribing" ||
        value === "loading";
      voiceBtn.classList.toggle("recording", value === "recording");
      voiceBtn.classList.toggle(
        "busy",
        value === "starting" || value === "transcribing" || value === "loading"
      );
      const label =
        value === "recording"
          ? "停止录音"
          : value === "transcribing"
            ? "正在识别语音"
            : value === "loading"
              ? "正在准备语音模型"
              : value === "starting"
                ? "正在启动录音"
                : "语音输入";
      voiceBtn.title = label;
      voiceBtn.setAttribute("aria-label", label);
    }
    if (value === "starting") setHintText("正在启动录音…");
    else if (value === "recording") setHintText("正在录音…再次点击麦克风停止");
    else if (value === "loading") {
      setHintText(state.voiceDetail || "正在准备离线语音模型…");
    } else if (value === "transcribing") {
      setHintText(state.voiceDetail || "正在识别语音…");
    } else if (value === "idle") setHintText(DEFAULT_HINT);
  }

  function showVoiceError(error) {
    const message =
      error && error.message ? error.message : String(error || "未知错误");
    setVoiceState("idle");
    setHintText(`语音输入失败：${message}`, true);
    console.warn("语音输入失败：", message);
  }

  /** 把识别结果插入输入框光标处。 */
  function insertVoiceText(text) {
    const value = typeof text === "string" ? text : "";
    if (!value || !inputEl) return;
    const current = inputEl.value;
    const start =
      inputEl.selectionStart == null ? current.length : inputEl.selectionStart;
    const end = inputEl.selectionEnd == null ? start : inputEl.selectionEnd;
    inputEl.value = current.slice(0, start) + value + current.slice(end);
    const caret = start + value.length;
    if (inputEl.setSelectionRange) inputEl.setSelectionRange(caret, caret);
    resizeInput();
    inputEl.focus();
    inputEl.scrollTop = inputEl.scrollHeight;
  }

  /** 浏览器侧录好的 float PCM 重采样到 16 kHz、编码成 16-bit 单声道 WAV。 */
  function encodeWavBlob(chunks, sampleRate) {
    let total = 0;
    for (const chunk of chunks) total += chunk.length;
    const merged = new Float32Array(total);
    let offset = 0;
    for (const chunk of chunks) {
      merged.set(chunk, offset);
      offset += chunk.length;
    }
    let samples = merged;
    if (sampleRate !== 16000 && sampleRate > 0) {
      const ratio = sampleRate / 16000;
      const length = Math.max(1, Math.round(total / ratio));
      samples = new Float32Array(length);
      const last = Math.max(0, total - 1);
      for (let i = 0; i < length; i += 1) {
        const pos = i * ratio;
        const left = Math.min(Math.floor(pos), last);
        const frac = pos - left;
        const a = total ? merged[left] : 0;
        const b = total ? merged[Math.min(left + 1, last)] : 0;
        samples[i] = a + (b - a) * frac;
      }
    }
    const buffer = new ArrayBuffer(44 + samples.length * 2);
    const view = new DataView(buffer);
    const writeAscii = (offset, text) => {
      for (let i = 0; i < text.length; i += 1) {
        view.setUint8(offset + i, text.charCodeAt(i));
      }
    };
    writeAscii(0, "RIFF");
    view.setUint32(4, 36 + samples.length * 2, true);
    writeAscii(8, "WAVE");
    writeAscii(12, "fmt ");
    view.setUint32(16, 16, true);
    view.setUint16(20, 1, true);
    view.setUint16(22, 1, true);
    view.setUint32(24, 16000, true);
    view.setUint32(28, 32000, true);
    view.setUint16(32, 2, true);
    view.setUint16(34, 16, true);
    writeAscii(36, "data");
    view.setUint32(40, samples.length * 2, true);
    for (let i = 0; i < samples.length; i += 1) {
      const sample = Math.max(-1, Math.min(1, samples[i]));
      view.setInt16(44 + i * 2, sample < 0 ? sample * 0x8000 : sample * 0x7fff, true);
    }
    return new Blob([buffer], { type: "audio/wav" });
  }

  function cleanupVoiceCapture() {
    if (voiceMaxTimer) {
      clearTimeout(voiceMaxTimer);
      voiceMaxTimer = null;
    }
    const capture = voiceCapture;
    voiceCapture = null;
    if (!capture) return null;
    try {
      capture.processor.onaudioprocess = null;
      capture.processor.disconnect();
      capture.source.disconnect();
      capture.gain.disconnect();
    } catch {
      /* 已经断开就忽略 */
    }
    try {
      capture.stream.getTracks().forEach((track) => track.stop());
    } catch {
      /* 已经停止就忽略 */
    }
    try {
      if (capture.context.state !== "closed") capture.context.close();
    } catch {
      /* 忽略关闭失败 */
    }
    return capture;
  }

  async function startVoice() {
    if (state.voice !== "idle") return;
    if (
      typeof navigator === "undefined" ||
      !navigator.mediaDevices ||
      typeof navigator.mediaDevices.getUserMedia !== "function"
    ) {
      showVoiceError("当前浏览器不支持麦克风访问。");
      return;
    }
    const AudioCtx = window.AudioContext || window.webkitAudioContext;
    if (!AudioCtx) {
      showVoiceError("当前浏览器不支持录音。");
      return;
    }
    setVoiceState("starting");
    let stream;
    try {
      stream = await navigator.mediaDevices.getUserMedia({
        audio: {
          channelCount: 1,
          echoCancellation: true,
          noiseSuppression: true,
        },
      });
    } catch (err) {
      showVoiceError(
        err && err.name === "NotAllowedError"
          ? "麦克风权限被拒绝。"
          : err && err.message
            ? err.message
            : err
      );
      return;
    }
    if (state.voice !== "starting") {
      stream.getTracks().forEach((track) => track.stop());
      return;
    }
    let context;
    try {
      context = new AudioCtx();
      if (context.state === "suspended" && context.resume) await context.resume();
      const source = context.createMediaStreamSource(stream);
      const processor = context.createScriptProcessor(4096, 1, 1);
      const gain = context.createGain();
      gain.gain.value = 0;
      const chunks = [];
      processor.onaudioprocess = (event) => {
        if (state.voice !== "recording") return;
        chunks.push(new Float32Array(event.inputBuffer.getChannelData(0)));
      };
      source.connect(processor);
      processor.connect(gain);
      gain.connect(context.destination);
      voiceCapture = {
        stream,
        context,
        source,
        processor,
        gain,
        chunks,
        sampleRate: context.sampleRate || 44100,
      };
      setVoiceState("recording");
      voiceMaxTimer = setTimeout(() => {
        if (state.voice === "recording") void stopVoice();
      }, MAX_VOICE_MS);
    } catch (err) {
      stream.getTracks().forEach((track) => track.stop());
      try {
        if (context && context.close) context.close();
      } catch {
        /* 忽略 */
      }
      showVoiceError(err && err.message ? err.message : err);
    }
  }

  async function stopVoice() {
    if (state.voice !== "recording") return;
    const capture = cleanupVoiceCapture();
    if (!capture) {
      showVoiceError("录音尚未开始。");
      return;
    }
    if (!capture.chunks.length) {
      showVoiceError("没有录到音频。");
      return;
    }
    let blob;
    try {
      blob = encodeWavBlob(capture.chunks, capture.sampleRate);
    } catch (err) {
      showVoiceError(err && err.message ? err.message : err);
      return;
    }
    setVoiceState("transcribing");
    try {
      const response = await fetch("/api/voice/transcribe", {
        method: "POST",
        headers: { "Content-Type": "audio/wav" },
        body: blob,
      });
      if (!response.ok) {
        let detail = `HTTP ${response.status}`;
        try {
          const text = await response.text();
          let data = null;
          try {
            data = JSON.parse(text);
          } catch {
            /* 非 JSON 错误体 */
          }
          if (data && data.error) detail += `：${data.error}`;
          else if (text.trim()) detail += `：${text.trim().slice(0, 160)}`;
        } catch {
          /* 读取错误体失败，保留状态码 */
        }
        throw new Error(detail);
      }
      if (!response.body) throw new Error("当前浏览器不支持流式响应");
      await readEventStream(response.body, (ev) => {
        switch (ev.type) {
          case "voice_state":
            setVoiceState(ev.state, ev.detail);
            break;
          case "voice_text":
            insertVoiceText(ev.text);
            break;
          case "voice_error":
            showVoiceError(ev.message);
            break;
          case "voice_done":
            break;
          default:
            break;
        }
      });
      if (state.voice !== "idle") setVoiceState("idle");
    } catch (err) {
      showVoiceError(err && err.message ? err.message : err);
    }
  }

  // ── 发送 ───────────────────────────────────────────────
  async function send(rawText) {
    if (state.busy) return;
    const text = String(rawText ?? inputEl.value).trim();
    if (!text) return;

    // 这一轮归属哪个会话，在发出去的时候就定下来：
    // 中途切走会话，事件仍然要落到这一轮的 turn 上
    const sessionId = state.sessionId;

    stopSpeaking();
    inputEl.value = "";
    resizeInput();
    removeEmptyState();
    const userRow = addUserMessage(text);

    const turn = createAssistantTurn();
    messagesEl.appendChild(turn.root);
    scrollToBottom(true);

    // 模型没配好：不发给后端干等，直接提示去配置 .env
    if (state.configError) {
      turn.addError(formatConfigError(state.configError));
      turn.finish("error");
      setStatus("error", "未配置模型");
      inputEl.focus();
      return;
    }

    state.controller = new AbortController();
    state.running = { id: sessionId, turn, userRow };
    setBusy(true);
    setStatus("running", "处理中");
    renderSessionList();

    try {
      const response = await fetch("/api/chat", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          message: text,
          session_id: sessionId,
          mode: state.mode,
        }),
        signal: state.controller.signal,
      });

      if (!response.ok) {
        let detail = `HTTP ${response.status}`;
        try {
          const text = await response.text();
          let data = null;
          try {
            data = JSON.parse(text);
          } catch {
            /* 非 JSON 错误体 */
          }
          if (data && data.error) detail += `：${data.error}`;
          else if (text.trim()) detail += `：${text.trim().slice(0, 160)}`;
        } catch {
          /* 读取错误体失败，保留状态码 */
        }
        throw new Error(detail);
      }
      if (!response.body) {
        throw new Error("当前浏览器不支持流式响应");
      }

      await readEventStream(response.body, (ev) => {
        handleEvent(ev, turn);
        // 用户切到别的会话看着呢，别把那一页滚来滚去
        if (state.sessionId === sessionId) scrollToBottom();
      });
      turn.finish("done");
    } catch (err) {
      if (err && err.name === "AbortError") {
        turn.addNote("已停止本轮。服务端会在下一次事件时中断并回滚本轮上下文。");
        turn.finish("stopped");
        setStatus("idle", "已停止");
      } else {
        turn.addError(`请求失败：${err && err.message ? err.message : err}`);
        turn.finish("error");
        setStatus("error", "出错");
      }
    } finally {
      state.controller = null;
      if (state.running && state.running.turn === turn) state.running = null;
      setBusy(false);
      if (turn.hasError) {
        setStatus("error", "出错");
      } else if (statusEl.textContent === "处理中") {
        setStatus("idle", "空闲");
      }
      // 任务可能在别的会话里跑完：刷新侧栏、更新标题 / 运行标记
      renderSessionList();
      refreshSessions();
      // 用户已经切走的话，别把他正在看的会话滚到底、抢走输入焦点
      if (state.sessionId === sessionId) {
        scrollToBottom();
        inputEl.focus();
      }
    }
  }

  // ── 重置 ───────────────────────────────────────────────
  async function resetChat() {
    stopSpeaking();
    if (state.busy) {
      state.controller?.abort();
    }
    const sessionId = state.sessionId;
    if (sessionId) {
      try {
        await fetch("/api/reset", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ session_id: sessionId }),
        });
      } catch {
        /* 服务端不可达也照样清空本地界面 */
      }
    }
    saveSession(newSessionId());
    messagesEl.innerHTML = EMPTY_TEMPLATE;
    setStatus("idle", "空闲");
    renderSessionList();
    refreshSessions();
    inputEl.focus();
  }

  // ── 配置信息 ───────────────────────────────────────────
  function formatConfigError(problem) {
    const detail = problem || "未配置模型";
    return `模型不可用：${detail}。模型配置在项目根目录 .env 中（模板见 .env.example），改完请重启服务并刷新页面。`;
  }

  function setConfigError(problem) {
    state.configError = problem || "";
    if (state.configError) {
      // 模型不可用：隔几秒重查一次，修好配置/网络恢复后自动撤掉提示
      if (!infoPollTimer) {
        infoPollTimer = setInterval(() => {
          void loadInfo();
        }, INFO_POLL_MS);
      }
    } else if (infoPollTimer) {
      clearInterval(infoPollTimer);
      infoPollTimer = null;
    }
    if (!configBanner || !configBannerText) return;
    if (state.configError) {
      configBannerText.textContent = formatConfigError(state.configError);
      configBanner.hidden = false;
    } else {
      configBanner.hidden = true;
      configBannerText.textContent = "";
    }
  }

  async function loadInfo() {
    try {
      const response = await fetch("/api/info", { cache: "no-store" });
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      const info = await response.json();
      const parts = [info.model || "未知模型", info.client || ""];
      if (!info.has_credentials) parts.push("未配置凭据");
      modelLine.textContent = parts.filter(Boolean).join(" · ");
      modelLine.title = info.base_url || "";
      workspaceEl.textContent = `工作目录：${info.workspace || "?"}`;
      workspaceEl.title = info.workspace || "";

      // 后端明确报告配置有问题（缺凭据 / 还是占位值）或短超时探测失败时，
      // 提前提示用户去配模型 / 查网络，不用等发送后超时
      let problem = info.config_error || info.probe_error || "";
      if (!problem && info.has_credentials === false) {
        problem = "未配置模型凭据";
      }
      setConfigError(problem);
    } catch (err) {
      modelLine.textContent = "配置读取失败";
      console.warn("读取 /api/info 失败：", err);
    }
  }

  // ── 输入框 ─────────────────────────────────────────────
  function resizeInput() {
    inputEl.style.height = "auto";
    inputEl.style.height = `${Math.min(inputEl.scrollHeight, 190)}px`;
  }

  inputEl.addEventListener("input", resizeInput);

  inputEl.addEventListener("keydown", (event) => {
    if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
      event.preventDefault();
      if (!state.busy) send();
    }
  });

  sendBtn.addEventListener("click", () => {
    if (state.busy) {
      state.controller?.abort();
      return;
    }
    send();
  });

  if (voiceBtn) {
    voiceBtn.addEventListener("click", () => {
      if (state.voice === "recording") {
        void stopVoice();
        return;
      }
      if (state.voice !== "idle") return;
      void startVoice();
    });
  }

  if (speakBtn) {
    speakBtn.addEventListener("click", toggleSpeak);
  }

  resetBtn.addEventListener("click", resetChat);
  modeEl?.addEventListener("click", toggleMode);
  newSessionBtn?.addEventListener("click", startNewSession);
  sortBtn?.addEventListener("click", toggleSort);
  manageBtn?.addEventListener("click", toggleManage);
  bulkDeleteBtn?.addEventListener("click", () => {
    deleteSessions([...state.selected]);
  });
  selectAllBox?.addEventListener("change", toggleSelectAll);
  sidebarToggleBtn?.addEventListener("click", () => {
    sidebarEl?.classList.toggle("open");
  });

  // 空状态的建议问题用事件委托，重置后依然有效
  messagesEl.addEventListener("click", (event) => {
    const button = event.target.closest(".suggestion");
    if (button && !state.busy) {
      send(button.textContent.trim());
    }
  });

  // ── 启动 ───────────────────────────────────────────────
  loadInfo();
  renderMode();
  renderSpeakButton();
  renderSortButton();
  resizeInput();
  if (!state.sessionId) saveSession(newSessionId());
  refreshSessions();
  loadHistory(state.sessionId);
  inputEl.focus();
})();
