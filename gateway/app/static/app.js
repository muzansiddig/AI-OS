/* AI-OS V2 Local Operations Dashboard — 100% live Gateway API integration (zero mocked data). */

const state = {
  apiKey: sessionStorage.getItem("ai_os_api_key") || "",
  activeSessionId: null,
  activeDesktopSessionId: null,
  connected: false,
  workspacePath: "",
};

const el = (id) => document.getElementById(id);

function authHeaders() {
  return {
    "Content-Type": "application/json",
    Authorization: `Bearer ${state.apiKey}`,
  };
}

async function apiFetch(path, options = {}) {
  const res = await fetch(path, {
    ...options,
    headers: {
      ...authHeaders(),
      ...(options.headers || {}),
    },
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) {
    throw new Error(data.message || data.detail || `HTTP ${res.status}`);
  }
  return data;
}

function escapeHtml(text) {
  return String(text ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#39;");
}

function setupTabs() {
  document.querySelectorAll(".tab-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll(".tab-btn").forEach((b) => b.classList.remove("active"));
      document.querySelectorAll(".tab-panel").forEach((p) => p.classList.remove("active"));
      btn.classList.add("active");
      el(`tab-${btn.dataset.tab}`).classList.add("active");
    });
  });
}

async function connect() {
  state.apiKey = el("apiKeyInput").value.trim();
  if (!state.apiKey) {
    el("authStatus").textContent = "API key required";
    el("authStatus").className = "auth-status";
    return;
  }
  sessionStorage.setItem("ai_os_api_key", state.apiKey);
  try {
    const sec = await apiFetch("/security/status");
    state.connected = true;
    el("authStatus").textContent = `Connected (${sec.principal})`;
    el("authStatus").className = "auth-status connected";
    el("sandboxBadge").textContent = `Sandbox: ${sec.sandbox.backend}`;
    await Promise.all([
      loadSessions(),
      loadAgents(),
      loadAgency(),
      loadTasks(),
      loadJobs(),
      loadArtifacts(),
      loadMemory(),
      loadWorkspace(""),
      loadMetricsAndLogs(),
      loadConfig(),
      loadDesktopControl(),
    ]);
  } catch (err) {
    state.connected = false;
    el("authStatus").textContent = `Auth failed: ${err.message}`;
    el("authStatus").className = "auth-status";
  }
}

async function loadSessions() {
  const data = await apiFetch("/sessions");
  const list = el("sessionList");
  list.innerHTML = "";
  if (!data.sessions.length) {
    list.innerHTML = '<li class="muted-note">No sessions yet.</li>';
    return;
  }
  data.sessions.forEach((s) => {
    const li = document.createElement("li");
    li.className = `item-row ${s.session_id === state.activeSessionId ? "active" : ""}`;
    li.innerHTML = `
      <span>${escapeHtml(s.title || s.session_id)}</span>
      <button class="btn btn-sm" data-del="${escapeHtml(s.session_id)}">x</button>
    `;
    li.addEventListener("click", async (ev) => {
      if (ev.target.dataset.del) {
        ev.stopPropagation();
        await apiFetch(`/sessions/${encodeURIComponent(ev.target.dataset.del)}`, { method: "DELETE" });
        if (state.activeSessionId === s.session_id) state.activeSessionId = null;
        await loadSessions();
        return;
      }
      await selectSession(s.session_id, s.title);
    });
    list.appendChild(li);
  });
}

async function createSession() {
  const created = await apiFetch("/sessions?title=" + encodeURIComponent("Session " + new Date().toLocaleTimeString()), {
    method: "POST",
  });
  await selectSession(created.session_id, created.title);
  await loadSessions();
}

async function selectSession(sessionId, title) {
  state.activeSessionId = sessionId;
  el("activeSessionTitle").textContent = title || sessionId;
  el("activeSessionId").textContent = sessionId;
  const data = await apiFetch(`/sessions/${encodeURIComponent(sessionId)}/messages`);
  renderMessages(data.messages);
  await Promise.all([loadSessions(), loadTasks()]);
}

function renderMessages(messages) {
  const feed = el("messageFeed");
  feed.innerHTML = "";
  if (!messages.length) {
    feed.innerHTML = '<div class="empty-state">No messages in this session yet.</div>';
    return;
  }
  messages.forEach((m) => {
    const div = document.createElement("div");
    div.className = `msg ${m.role === "user" ? "msg-user" : "msg-assistant"}`;
    const c = m.content || {};
    const body = typeof c === "string" ? c : (c.prompt || c.response || JSON.stringify(c));
    const meta = m.role === "assistant" && c.intent
      ? `<div class="msg-meta"><span class="badge badge-neutral">${escapeHtml(c.intent)}</span>${c.state ? `<span class="badge badge-${escapeHtml(c.state)}">${escapeHtml(c.state)}</span>` : ""}</div>`
      : "";
    div.innerHTML = `${meta}<div>${escapeHtml(body)}</div>`;
    feed.appendChild(div);
  });
  feed.scrollTop = feed.scrollHeight;
}

async function loadAgents() {
  const [svcData, healthData] = await Promise.all([
    apiFetch("/services"),
    apiFetch("/services/health"),
  ]);
  const list = el("agentList");
  list.innerHTML = "";
  Object.values(svcData.services).forEach((svc) => {
    const h = healthData.services_health[svc.name] || { healthy: false };
    const badgeClass = h.healthy ? "badge-healthy" : "badge-unhealthy";
    const li = document.createElement("li");
    li.className = "item-row";
    li.title = `${svc.description} | Breaker: ${svc.circuit_state}`;
    li.innerHTML = `
      <span>${escapeHtml(svc.name)} <span class="muted-note">:${svc.port} (${escapeHtml(svc.circuit_state)})</span></span>
      <span class="badge ${badgeClass}">${h.healthy ? "online" : "offline"}</span>
    `;
    list.appendChild(li);
  });
}

async function loadAgency() {
  const [agentsData, runsData] = await Promise.all([
    apiFetch("/agency/agents"),
    apiFetch("/agency/runs"),
  ]);
  const sList = el("specialistList");
  if (sList) {
    sList.innerHTML = "";
    (agentsData.specialists || []).forEach((sp) => {
      const li = document.createElement("li");
      li.className = "item-row";
      li.innerHTML = `<span>${escapeHtml(sp.role)}</span><span class="muted-note">${sp.allowed_tools.length} tools</span>`;
      sList.appendChild(li);
    });
  }
  const rList = el("agencyRunsList");
  if (rList) {
    rList.innerHTML = "";
    if (!(runsData.runs || []).length) {
      rList.innerHTML = '<div class="muted-note">No agency runs executed yet.</div>';
    } else {
      runsData.runs.slice(0, 10).forEach((run) => {
        const card = document.createElement("div");
        card.className = "task-card";
        card.innerHTML = `
          <div style="display:flex;justify-content:space-between;align-items:center;">
            <strong>${escapeHtml(run.agency_type)}</strong>
            <span class="badge badge-${escapeHtml(run.state)}">${escapeHtml(run.state)}</span>
          </div>
          <div>${escapeHtml(run.objective.slice(0, 110))}</div>
          <div class="muted-note">ID: ${escapeHtml(run.run_id)} | Artifacts: ${(run.artifacts || []).length} | Events: ${(run.trace || []).length}</div>
        `;
        rList.appendChild(card);
      });
    }
  }
}

async function launchAgencyRun() {
  const objective = (el("agencyObjectiveInput").value || "").trim();
  if (!objective) return;
  el("runAgencyBtn").disabled = true;
  try {
    await apiFetch("/agency/run", {
      method: "POST",
      body: JSON.stringify({
        objective,
        agency_type: el("agencyTypeSelect").value,
        session_id: state.activeSessionId,
      }),
    });
    el("agencyObjectiveInput").value = "";
    await Promise.all([loadAgency(), loadArtifacts(), loadWorkspace(""), loadMetricsAndLogs()]);
  } catch (err) {
    alert(`Agency run failed: ${err.message}`);
  } finally {
    el("runAgencyBtn").disabled = false;
  }
}

async function loadTasks() {
  const qs = state.activeSessionId ? `?session_id=${encodeURIComponent(state.activeSessionId)}` : "";
  const data = await apiFetch(`/tasks${qs}`);
  const container = el("taskList");
  container.innerHTML = "";
  if (!data.tasks.length) {
    container.innerHTML = '<div class="muted-note">No tasks recorded yet.</div>';
    return;
  }
  data.tasks.slice(0, 15).forEach((t) => {
    const card = document.createElement("div");
    card.className = "task-card";
    card.innerHTML = `
      <div style="display:flex;justify-content:space-between;align-items:center;gap:6px;">
        <strong>${escapeHtml(t.intent)}</strong>
        <span class="badge badge-${escapeHtml(t.state)}">${escapeHtml(t.state)}</span>
      </div>
      <div>${escapeHtml(t.prompt.slice(0, 120))}</div>
      <div class="muted-note">Risk: ${escapeHtml(t.risk_level)} | ID: ${escapeHtml(t.task_id)}</div>
    `;
    const actions = document.createElement("div");
    actions.className = "task-actions";
    if (t.state === "WAITING_FOR_APPROVAL") {
      const approveBtn = document.createElement("button");
      approveBtn.className = "btn btn-sm btn-success";
      approveBtn.textContent = "Approve";
      approveBtn.onclick = () => decideApproval(t.task_id, "approve");
      const rejectBtn = document.createElement("button");
      rejectBtn.className = "btn btn-sm btn-danger";
      rejectBtn.textContent = "Reject";
      rejectBtn.onclick = () => decideApproval(t.task_id, "reject");
      actions.append(approveBtn, rejectBtn);
    } else if (["PENDING", "PLANNING", "READY", "RUNNING"].includes(t.state)) {
      const cancelBtn = document.createElement("button");
      cancelBtn.className = "btn btn-sm btn-danger";
      cancelBtn.textContent = "Cancel";
      cancelBtn.onclick = () => cancelTask(t.task_id);
      actions.append(cancelBtn);
    }
    if (actions.childElementCount) card.appendChild(actions);
    container.appendChild(card);
  });
}

async function loadJobs() {
  const [jobsData, dlqData] = await Promise.all([apiFetch("/jobs"), apiFetch("/jobs/dlq")]);
  const jList = el("jobList");
  jList.innerHTML = "";
  if (!jobsData.jobs.length) {
    jList.innerHTML = '<div class="muted-note">No async jobs submitted.</div>';
  } else {
    jobsData.jobs.slice(0, 15).forEach((j) => {
      const card = document.createElement("div");
      card.className = "task-card";
      card.innerHTML = `
        <div style="display:flex;justify-content:space-between;align-items:center;">
          <strong>${escapeHtml(j.job_id)}</strong>
          <span class="badge badge-${escapeHtml(j.state)}">${escapeHtml(j.state)}</span>
        </div>
        <div>${escapeHtml(j.prompt.slice(0, 100))}</div>
        <div class="muted-note">Attempts: ${j.attempts}/${j.max_attempts} | Trace: ${escapeHtml(j.trace_id)}</div>
      `;
      if (["QUEUED", "RETRY_SCHEDULED", "RUNNING"].includes(j.state)) {
        const cancelBtn = document.createElement("button");
        cancelBtn.className = "btn btn-sm btn-danger";
        cancelBtn.textContent = "Cancel Job";
        cancelBtn.onclick = async () => {
          await apiFetch(`/jobs/${encodeURIComponent(j.job_id)}/cancel`, { method: "POST" });
          await loadJobs();
        };
        card.appendChild(cancelBtn);
      }
      jList.appendChild(card);
    });
  }

  const dlq = el("dlqList");
  dlq.innerHTML = "";
  if (!dlqData.dead_letters.length) {
    dlq.innerHTML = '<div class="muted-note">Dead-letter queue is empty.</div>';
  } else {
    dlqData.dead_letters.slice(0, 10).forEach((d) => {
      const card = document.createElement("div");
      card.className = "task-card";
      card.innerHTML = `
        <strong>${escapeHtml(d.job_id)} (${d.attempts} attempts)</strong>
        <div class="muted-note">${escapeHtml(d.final_error)}</div>
      `;
      dlq.appendChild(card);
    });
  }
}

async function loadWorkspace(relPath = "") {
  state.workspacePath = relPath;
  const qs = relPath ? `?path=${encodeURIComponent(relPath)}` : "";
  const data = await apiFetch(`/workspace/files${qs}`);
  el("workspacePath").textContent = `workspace/${data.path === "." ? "" : data.path}`;
  const list = el("workspaceList");
  const preview = el("workspacePreview");
  if (data.type === "file") {
    preview.textContent = data.preview || "(empty file)";
    return;
  }
  preview.textContent = "";
  list.innerHTML = "";
  if (relPath) {
    const up = relPath.includes("/") ? relPath.slice(0, relPath.lastIndexOf("/")) : "";
    const li = document.createElement("li");
    li.className = "item-row";
    li.innerHTML = "<span>.. (parent)</span>";
    li.onclick = () => loadWorkspace(up);
    list.appendChild(li);
  }
  if (!data.entries.length) {
    list.innerHTML += '<li class="muted-note">Empty folder.</li>';
    return;
  }
  data.entries.forEach((entry) => {
    const li = document.createElement("li");
    li.className = "item-row";
    li.innerHTML = `<span>${entry.type === "dir" ? "[dir] " : ""}${escapeHtml(entry.name)}</span><span class="muted-note">${entry.size_bytes} B</span>`;
    li.onclick = () => loadWorkspace(entry.path);
    list.appendChild(li);
  });
}

async function loadMetricsAndLogs() {
  const [mData, auditData] = await Promise.all([apiFetch("/metrics"), apiFetch("/audit?limit=20")]);
  if (mData.process_rss_mb != null) {
    el("rssBadge").textContent = `RAM: ${mData.process_rss_mb} MB`;
  }
  el("metricsBox").textContent = JSON.stringify(mData, null, 2);
  const aList = el("auditList");
  aList.innerHTML = "";
  (auditData.events || []).forEach((ev) => {
    const li = document.createElement("li");
    li.className = "item-row";
    li.innerHTML = `<span>${escapeHtml(ev.event_type)} (${escapeHtml(ev.resource || "-")})</span><span class="badge badge-neutral">${escapeHtml(ev.outcome)}</span>`;
    aList.appendChild(li);
  });
}

async function loadConfig() {
  const cfg = await apiFetch("/config/safe");
  el("configBox").textContent = JSON.stringify(cfg, null, 2);
}

async function decideApproval(taskId, decision) {
  await apiFetch(`/tasks/${encodeURIComponent(taskId)}/approve`, {
    method: "POST",
    body: JSON.stringify({ decision }),
  });
  await Promise.all([loadTasks(), loadArtifacts(), loadMetricsAndLogs()]);
}

async function cancelTask(taskId) {
  await apiFetch(`/tasks/${encodeURIComponent(taskId)}/cancel`, { method: "POST" });
  await loadTasks();
}

async function loadArtifacts() {
  const data = await apiFetch("/artifacts");
  const list = el("artifactList");
  list.innerHTML = "";
  if (!data.artifacts.length) {
    list.innerHTML = '<li class="muted-note">No artifacts generated yet.</li>';
    return;
  }
  data.artifacts.forEach((a) => {
    const li = document.createElement("li");
    li.className = "item-row";
    li.innerHTML = `<span>${escapeHtml(a.name)}</span><span class="muted-note">${a.size_bytes} B</span>`;
    list.appendChild(li);
  });
}

async function loadMemory() {
  const data = await apiFetch("/memory");
  el("memoryInfo").textContent = data.persistent_memory_enabled
    ? `Opt-in memory enabled (${(data.scoped_memory || []).length} scoped items).`
    : "Opt-in persistent memory is disabled by default.";
  renderMemoryList(data.scoped_memory || data.user_memory || []);
}

async function searchMemory() {
  const q = el("memorySearchInput").value.trim();
  if (!q) {
    await loadMemory();
    return;
  }
  const data = await apiFetch(`/memory/search?q=${encodeURIComponent(q)}`);
  el("memoryInfo").textContent = `Search matches for "${q}": ${data.results.length}`;
  renderMemoryList(data.results);
}

function renderMemoryList(items) {
  const list = el("memoryList");
  list.innerHTML = "";
  items.forEach((item) => {
    const li = document.createElement("li");
    li.className = "item-row";
    const text = item.content || item.value || "";
    li.innerHTML = `<span>${escapeHtml(item.namespace ? `[${item.namespace}] ` : "")}${escapeHtml(item.key)}: ${escapeHtml(text.slice(0, 40))}</span>`;
    list.appendChild(li);
  });
}

async function sendPrompt(ev) {
  ev.preventDefault();
  if (!state.connected) {
    alert("Connect with your local API key first.");
    return;
  }
  const input = el("promptInput");
  const prompt = input.value.trim();
  if (!prompt) return;
  input.value = "";
  el("sendBtn").disabled = true;

  try {
    if (el("asyncJobToggle").checked) {
      const job = await apiFetch("/jobs", {
        method: "POST",
        body: JSON.stringify({ prompt, session_id: state.activeSessionId }),
      });
      const feed = el("messageFeed");
      const note = document.createElement("div");
      note.className = "msg msg-assistant";
      note.textContent = `Enqueued background job ${job.job_id} (state: ${job.state}, trace: ${job.trace_id}). Inspect progress in the Jobs tab.`;
      feed.appendChild(note);
      await Promise.all([loadJobs(), loadMetricsAndLogs()]);
    } else {
      const res = await apiFetch("/chat", {
        method: "POST",
        body: JSON.stringify({
          prompt,
          session_id: state.activeSessionId,
          use_persistent_memory: el("persistentMemToggle").checked,
        }),
      });
      state.activeSessionId = res.session_id;
      el("activeSessionTitle").textContent = prompt.slice(0, 50);
      el("activeSessionId").textContent = res.session_id;
      const msgs = await apiFetch(`/sessions/${encodeURIComponent(res.session_id)}/messages`);
      renderMessages(msgs.messages);
      await Promise.all([loadSessions(), loadTasks(), loadArtifacts(), loadMetricsAndLogs()]);
    }
  } catch (err) {
    const feed = el("messageFeed");
    const errDiv = document.createElement("div");
    errDiv.className = "msg msg-assistant";
    errDiv.textContent = `Error: ${err.message}`;
    feed.appendChild(errDiv);
  } finally {
    el("sendBtn").disabled = false;
  }
}

async function loadDecisions() {
  const box = el("decisionsList");
  if (!box) return;
  try {
    const data = await apiFetch("/decisions?limit=25");
    box.textContent = "";
    const items = data.decisions || [];
    if (!items.length) {
      const empty = document.createElement("div");
      empty.className = "muted-note";
      empty.textContent = "No decision records yet.";
      box.appendChild(empty);
      return;
    }
    items.forEach((d) => {
      const card = document.createElement("div");
      card.className = "task-card";
      const head = document.createElement("div");
      head.style.display = "flex";
      head.style.justifyContent = "space-between";
      const title = document.createElement("strong");
      title.textContent = `${d.decision_type} -> ${d.selected_option}`;
      const badge = document.createElement("span");
      badge.className = "badge badge-neutral";
      badge.textContent = `${d.outcome} (${Math.round((d.confidence || 0) * 100)}%)`;
      head.appendChild(title);
      head.appendChild(badge);
      const body = document.createElement("div");
      body.className = "muted-note";
      body.textContent = d.explanation || "";
      card.appendChild(head);
      card.appendChild(body);
      box.appendChild(card);
    });
  } catch (err) {
    box.textContent = `Failed to load decisions: ${err.message}`;
  }
}

async function syncKillSwitch() {
  const btn = el("killSwitchBtn");
  if (!btn) return;
  try {
    const ks = await apiFetch("/admin/kill-switch");
    btn.dataset.active = ks.active ? "true" : "false";
    btn.textContent = ks.active ? "Kill Switch: ACTIVE" : "Kill Switch: OFF";
  } catch (_err) {
    // ignore before connect
  }
}

async function toggleKillSwitch() {
  const btn = el("killSwitchBtn");
  if (!btn || !state.connected) return;
  const nextActive = btn.dataset.active !== "true";
  await apiFetch(`/admin/kill-switch?active=${nextActive ? "true" : "false"}&reason=dashboard_toggle`, {
    method: "POST",
  });
  await syncKillSwitch();
}

// --- Desktop Visual Control & Permanent E-Stop (100% live Gateway API) ---

async function triggerDesktopEStop(sessionId) {
  const targetId = sessionId || state.activeDesktopSessionId;
  if (!targetId || !state.connected) return;
  await apiFetch(`/desktop/sessions/${encodeURIComponent(targetId)}/stop`, {
    method: "POST",
    body: JSON.stringify({ reason: "emergency_stop_ui_button" }),
  });
  await loadDesktopControl();
}

function renderDesktopLiveFrame(activeSession) {
  const topEStop = el("desktopEStopBtn");
  const tabEStop = el("desktopTabEStopBtn");
  const frameApp = el("desktopFrameApp");
  const frameState = el("desktopFrameState");
  const frameBody = el("desktopFrameBody");
  const frameTtl = el("desktopFrameTtl");
  if (!frameApp || !frameState || !frameBody || !frameTtl) return;

  const liveStates = new Set(["ACTIVE", "PAUSED", "APPROVED", "WINDOW_CHANGED"]);
  if (!activeSession) {
    state.activeDesktopSessionId = null;
    if (topEStop) topEStop.classList.add("hidden");
    if (tabEStop) tabEStop.disabled = true;
    frameApp.textContent = "No active desktop session";
    frameState.textContent = "IDLE";
    frameState.className = "badge badge-neutral";
    frameBody.textContent = "Screen content hidden by default. Full screenshot preview requires explicit owner approval.";
    frameTtl.textContent = "TTL: --";
    return;
  }

  state.activeDesktopSessionId = activeSession.session_id;
  const isLive = liveStates.has(activeSession.state);
  if (topEStop) {
    topEStop.classList.toggle("hidden", !isLive);
    topEStop.dataset.sessionId = activeSession.session_id;
  }
  if (tabEStop) {
    tabEStop.disabled = !isLive;
    tabEStop.dataset.sessionId = activeSession.session_id;
  }
  const appLabel = activeSession.active_app
    ? `${activeSession.active_app} (${activeSession.active_window_title || activeSession.active_window_id || "window"})`
    : `Apps: ${(activeSession.allowed_apps || []).join(", ") || "none"}`;
  frameApp.textContent = appLabel;
  frameState.textContent = activeSession.state;
  frameState.className = `badge badge-${activeSession.state}`;
  frameTtl.textContent = `TTL: ${Math.max(0, Math.round(activeSession.remaining_ttl_seconds || 0))}s | Approval: ${activeSession.approval_status}`;

  if (activeSession.allow_full_screenshot) {
    frameBody.textContent = `Full screenshot preview explicitly approved for ${activeSession.session_id}. Active window: ${activeSession.active_window_id || "none"}.`;
  } else {
    frameBody.textContent = "Sensitive screen content hidden by default (privacy shield active). Only non-sensitive window metadata is shown.";
  }
}

async function loadDesktopControl() {
  const capBox = el("desktopCapabilitiesBox");
  const listBox = el("desktopSessionsList");
  const stepsBox = el("desktopStepsList");
  if (!capBox || !listBox || !stepsBox) return;

  try {
    const [caps, sessData] = await Promise.all([
      apiFetch("/desktop/capabilities"),
      apiFetch("/desktop/sessions"),
    ]);
    const livePlatforms = (caps.supported_live_platforms || []).join(", ") || "none (safe default / mock only)";
    capBox.textContent = `Backend: ${caps.backend_name} | Host: ${caps.host_os} | Verified Live OS: ${livePlatforms}`;

    const sessions = sessData.sessions || [];
    listBox.innerHTML = "";
    stepsBox.innerHTML = "";

    const primary =
      sessions.find((s) => ["ACTIVE", "PAUSED", "APPROVED", "WINDOW_CHANGED"].includes(s.state)) ||
      sessions[0] ||
      null;

    let primaryDetail = null;
    if (primary) {
      primaryDetail = await apiFetch(`/desktop/sessions/${encodeURIComponent(primary.session_id)}`);
    }
    renderDesktopLiveFrame(primaryDetail);

    if (!sessions.length) {
      listBox.innerHTML = '<div class="muted-note">No desktop control sessions created yet.</div>';
      stepsBox.innerHTML = '<div class="muted-note">No desktop steps executed yet.</div>';
      return;
    }

    sessions.forEach((s) => {
      const card = document.createElement("div");
      card.className = "task-card";
      const actionsText = (s.allowed_actions || []).join(", ") || "none";
      const appsText = (s.allowed_apps || []).join(", ") || "none";
      const reasonLine = s.failure_reason || s.stop_reason ? `<div class="muted-note">Reason: ${escapeHtml(s.failure_reason || s.stop_reason)}</div>` : "";
      card.innerHTML = `
        <div class="panel-header" style="margin-bottom:2px;">
          <strong>${escapeHtml(s.session_id)}</strong>
          <span class="badge badge-${escapeHtml(s.state)}">${escapeHtml(s.state)}</span>
        </div>
        <div class="muted-note">Apps: ${escapeHtml(appsText)} | Approval: ${escapeHtml(s.approval_status)} | TTL: ${Math.max(0, Math.round(s.remaining_ttl_seconds || 0))}s</div>
        <div class="muted-note">Actions: ${escapeHtml(actionsText)}</div>
        ${reasonLine}
      `;
      const btnRow = document.createElement("div");
      btnRow.className = "task-actions";

      if (s.state === "PENDING_APPROVAL") {
        const approveBtn = document.createElement("button");
        approveBtn.className = "btn btn-sm btn-primary";
        approveBtn.textContent = "Approve";
        approveBtn.addEventListener("click", async () => {
          await apiFetch(`/desktop/sessions/${encodeURIComponent(s.session_id)}/approve`, {
            method: "POST",
            body: JSON.stringify({
              plan_digest: s.plan_digest,
              allow_full_screenshot: false,
              approval_source: "ui_authenticated",
              approval_location: "local_dashboard",
            }),
          });
          await loadDesktopControl();
        });
        btnRow.appendChild(approveBtn);
      }

      if (s.state === "APPROVED") {
        const actBtn = document.createElement("button");
        actBtn.className = "btn btn-sm btn-primary";
        actBtn.textContent = "Activate";
        actBtn.addEventListener("click", async () => {
          await apiFetch(`/desktop/sessions/${encodeURIComponent(s.session_id)}/activate`, { method: "POST" });
          await loadDesktopControl();
        });
        btnRow.appendChild(actBtn);
      }

      if (s.state === "ACTIVE") {
        const pauseBtn = document.createElement("button");
        pauseBtn.className = "btn btn-sm";
        pauseBtn.textContent = "Pause";
        pauseBtn.addEventListener("click", async () => {
          await apiFetch(`/desktop/sessions/${encodeURIComponent(s.session_id)}/pause`, { method: "POST" });
          await loadDesktopControl();
        });
        btnRow.appendChild(pauseBtn);
      }

      if (s.state === "PAUSED" || s.state === "WINDOW_CHANGED") {
        const resumeBtn = document.createElement("button");
        resumeBtn.className = "btn btn-sm btn-primary";
        resumeBtn.textContent = "Resume";
        resumeBtn.addEventListener("click", async () => {
          await apiFetch(`/desktop/sessions/${encodeURIComponent(s.session_id)}/resume`, { method: "POST" });
          await loadDesktopControl();
        });
        btnRow.appendChild(resumeBtn);
      }

      if (!["STOPPED", "APPROVAL_EXPIRED", "APPROVAL_REVOKED", "FAILED", "APP_LIMIT_REACHED"].includes(s.state)) {
        const stopBtn = document.createElement("button");
        stopBtn.className = "btn btn-sm btn-estop";
        stopBtn.textContent = "توقف كل التحكم";
        stopBtn.addEventListener("click", () => triggerDesktopEStop(s.session_id));
        btnRow.appendChild(stopBtn);

        const revBtn = document.createElement("button");
        revBtn.className = "btn btn-sm btn-danger";
        revBtn.textContent = "Revoke";
        revBtn.addEventListener("click", async () => {
          await apiFetch(`/desktop/sessions/${encodeURIComponent(s.session_id)}/revoke`, {
            method: "POST",
            body: JSON.stringify({ reason: "revoked_from_dashboard" }),
          });
          await loadDesktopControl();
        });
        btnRow.appendChild(revBtn);
      }

      card.appendChild(btnRow);
      listBox.appendChild(card);
    });

    const steps = (primaryDetail && primaryDetail.steps) || [];
    if (!steps.length) {
      stepsBox.innerHTML = '<div class="muted-note">No desktop steps executed yet.</div>';
    } else {
      steps.forEach((st) => {
        const sc = document.createElement("div");
        sc.className = "task-card";
        sc.innerHTML = `
          <div class="panel-header" style="margin-bottom:2px;">
            <span><strong>${escapeHtml(st.action)}</strong> (${escapeHtml(st.app_name || "-")})</span>
            <span class="badge badge-${escapeHtml((st.status || "info").toUpperCase())}">${escapeHtml(st.status)}</span>
          </div>
          <div class="muted-note">Target: ${escapeHtml(st.target_identifier || "-")} | ${escapeHtml(st.duration_ms ?? 0)} ms</div>
          ${st.failure_or_stop_reason ? `<div class="muted-note">Failure/Stop: ${escapeHtml(st.failure_or_stop_reason)}</div>` : ""}
        `;
        stepsBox.appendChild(sc);
      });
    }
  } catch (err) {
    capBox.textContent = `Desktop control status error: ${err.message}`;
  }
}

setupTabs();
el("connectBtn").addEventListener("click", async () => {
  await connect();
  if (state.connected) {
    await Promise.all([loadDecisions(), syncKillSwitch()]);
  }
});
el("newSessionBtn").addEventListener("click", createSession);
el("refreshAgentsBtn").addEventListener("click", loadAgents);
el("refreshAgencyBtn").addEventListener("click", loadAgency);
if (el("refreshDecisionsBtn")) el("refreshDecisionsBtn").addEventListener("click", loadDecisions);
if (el("killSwitchBtn")) el("killSwitchBtn").addEventListener("click", toggleKillSwitch);
if (el("refreshDesktopBtn")) el("refreshDesktopBtn").addEventListener("click", loadDesktopControl);
if (el("desktopEStopBtn")) el("desktopEStopBtn").addEventListener("click", () => triggerDesktopEStop());
if (el("desktopTabEStopBtn")) el("desktopTabEStopBtn").addEventListener("click", () => triggerDesktopEStop());
el("runAgencyBtn").addEventListener("click", launchAgencyRun);
el("refreshTasksBtn").addEventListener("click", loadTasks);
el("refreshJobsBtn").addEventListener("click", loadJobs);
el("refreshArtifactsBtn").addEventListener("click", loadArtifacts);
el("refreshWorkspaceBtn").addEventListener("click", () => loadWorkspace(""));
el("refreshMetricsBtn").addEventListener("click", loadMetricsAndLogs);
el("refreshConfigBtn").addEventListener("click", loadConfig);
el("memorySearchBtn").addEventListener("click", searchMemory);
el("clearMemoryBtn").addEventListener("click", async () => {
  await apiFetch("/memory", { method: "DELETE" });
  state.activeSessionId = null;
  el("messageFeed").innerHTML = '<div class="empty-state">Memory cleared.</div>';
  await Promise.all([loadSessions(), loadMemory()]);
});
el("chatForm").addEventListener("submit", sendPrompt);

if (state.apiKey) {
  el("apiKeyInput").value = state.apiKey;
  connect();
}
