/* AI-OS V2 Local Operations Dashboard — 100% live Gateway API integration (zero mocked data). */

const state = {
  apiKey: sessionStorage.getItem("ai_os_api_key") || "",
  activeSessionId: null,
  activeDesktopSessionId: null,
  connected: false,
  workspacePath: "",
  noticeTimer: null,
  readiness: null,
};

const el = (id) => document.getElementById(id);

function showNotice(message, level = "info", { autoHideMs = 0 } = {}) {
  const banner = el("statusBanner");
  const textEl = el("statusBannerText");
  if (!banner || !textEl) return;
  if (state.noticeTimer) {
    clearTimeout(state.noticeTimer);
    state.noticeTimer = null;
  }
  textEl.textContent = String(message || "");
  banner.className = `status-banner banner-${level}`;
  if (autoHideMs > 0) {
    state.noticeTimer = setTimeout(() => {
      banner.classList.add("hidden");
    }, autoHideMs);
  }
}

function hideNotice() {
  const banner = el("statusBanner");
  if (banner) banner.classList.add("hidden");
}

function requireConnected(actionLabel = "perform this action") {
  if (state.connected) return true;
  showNotice(
    state.lang === "ar"
      ? `أدخل مفتاح API في الإعدادات ثم اضغط اتصال لكي تتمكن من ${actionLabel}.`
      : `Connect with your API key in Settings to ${actionLabel}.`,
    "warn",
    { autoHideMs: 5000 }
  );
  if (typeof switchView === "function") switchView("settings");
  const keyInput = el("apiKeyInput");
  if (keyInput) keyInput.focus();
  return false;
}

function formatFriendlyError(actionLabel, err) {
  const raw = String((err && err.message) || err || "");
  const low = raw.toLowerCase();
  const isAr = state.lang !== "en";
  if (low.includes("401") || low.includes("unauthorized") || low.includes("api key")) {
    return isAr
      ? `تعذر ${actionLabel}: مفتاح API غير صحيح أو منتهي. الحل: افتح الإعدادات وأعد إدخال المفتاح الصحيح.`
      : `Could not ${actionLabel}: invalid or expired API key. Fix: open Settings and re-enter a valid key.`;
  }
  if (low.includes("429") || low.includes("rate limit")) {
    return isAr
      ? `تم إيقاف ${actionLabel} مؤقتاً بسبب كثرة الطلبات. الحل: انتظر بضع ثوانٍ ثم أعد المحاولة.`
      : `${actionLabel} was rate-limited. Fix: wait a few seconds and try again.`;
  }
  if (low.includes("timeout") || low.includes("timed out")) {
    return isAr
      ? `انتهت المهلة أثناء ${actionLabel}. الحل: فعّل خيار «تنفيذ في الخلفية» أو قسّم الطلب إلى خطوات أصغر.`
      : `${actionLabel} timed out. Fix: enable "Run in background" or split the task into smaller steps.`;
  }
  if (low.includes("503") || low.includes("offline") || low.includes("failed to fetch") || low.includes("network")) {
    return isAr
      ? `تعذر الاتصال بالخادم أثناء ${actionLabel}. الحل: تأكد من تشغيل البوابة والنموذج المحلي أو السحابي ثم أعد المحاولة.`
      : `Could not reach the server during ${actionLabel}. Fix: verify Gateway and your LLM backend are running.`;
  }
  return isAr ? `حدث خطأ أثناء ${actionLabel}: ${raw}` : `${actionLabel} failed: ${raw}`;
}

function safeRun(actionLabel, fn, { requireAuth = true } = {}) {
  return async (...args) => {
    if (requireAuth && !requireConnected(actionLabel)) return;
    try {
      return await fn(...args);
    } catch (err) {
      showNotice(formatFriendlyError(actionLabel, err), "error", { autoHideMs: 8000 });
    }
  };
}

async function loadPublicReadiness() {
  const sbBadge = el("sandboxBadge");
  const llmBadge = el("llmBadge");
  const brandDot = el("brandDot");
  try {
    const res = await fetch("/ready");
    const data = await res.json().catch(() => ({}));
    state.readiness = data;
    if (brandDot && data.ready) brandDot.classList.add("online");

    const sbBackend = (data.sandbox && data.sandbox.backend) || "restricted";
    if (sbBadge) {
      sbBadge.textContent = `Sandbox: ${sbBackend}`;
      sbBadge.className = "badge badge-neutral";
    }

    const llm = data.ollama || {};
    if (llmBadge) {
      if (llm.connected) {
        const label = llm.model || (Array.isArray(llm.models) && llm.models[0]) || llm.provider || "Connected";
        llmBadge.textContent = `LLM: ${label}`;
        llmBadge.className = "badge badge-online";
      } else {
        llmBadge.textContent = "LLM: Offline";
        llmBadge.className = "badge badge-warn";
        llmBadge.title = `Model endpoint unreachable (${llm.url || "local Ollama"}). Configure GEMINI_API_KEY / OPENAI_API_KEY or start local Ollama.`;
      }
    }

    if (!state.connected) {
      if (data.deployment_mode === "vercel_serverless" && !data.auth_configured) {
        showNotice(
          "Cloud deployment detected: set AI_OS_API_KEY (and GEMINI_API_KEY or OPENAI_API_KEY for cloud chat) in Vercel Environment Variables, then redeploy and click Connect.",
          "warn"
        );
      } else if (!llm.connected) {
        showNotice(
          "Gateway is healthy (Schema v" +
            ((data.database && data.database.schema_version) || 10) +
            "), but the LLM backend is offline. Start local Ollama or set GEMINI_API_KEY / OPENAI_API_KEY to enable chat.",
          "info"
        );
      }
    }
  } catch (_err) {
    if (sbBadge) sbBadge.textContent = "Sandbox: Unknown";
    if (llmBadge) {
      llmBadge.textContent = "LLM: Unavailable";
      llmBadge.className = "badge badge-warn";
    }
  }
}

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
      document.querySelectorAll(".tab-btn").forEach((b) => {
        b.classList.remove("active");
        b.setAttribute("aria-selected", "false");
      });
      document.querySelectorAll(".tab-panel").forEach((p) => p.classList.remove("active"));
      btn.classList.add("active");
      btn.setAttribute("aria-selected", "true");
      const panel = el(`tab-${btn.dataset.tab}`);
      if (panel) panel.classList.add("active");
    });
  });
}

function disconnect() {
  sessionStorage.removeItem("ai_os_api_key");
  state.apiKey = "";
  state.connected = false;
  state.activeSessionId = null;
  state.activeDesktopSessionId = null;
  if (el("apiKeyInput")) el("apiKeyInput").value = "";
  if (el("authStatus")) {
    el("authStatus").textContent = "Disconnected";
    el("authStatus").className = "auth-status";
  }
  if (el("disconnectBtn")) el("disconnectBtn").classList.add("hidden");
  if (el("desktopEStopBtn")) el("desktopEStopBtn").classList.add("hidden");
  showNotice("Disconnected and cleared session API key.", "info", { autoHideMs: 4000 });
}

async function connect() {
  const input = el("apiKeyInput");
  const btn = el("connectBtn");
  state.apiKey = (input ? input.value : state.apiKey).trim();
  if (!state.apiKey) {
    el("authStatus").textContent = "API key required";
    el("authStatus").className = "auth-status";
    showNotice("Enter your AI_OS_API_KEY in the top-right box first.", "warn", { autoHideMs: 5000 });
    return;
  }
  if (btn) {
    btn.disabled = true;
    btn.textContent = "Connecting...";
  }
  sessionStorage.setItem("ai_os_api_key", state.apiKey);
  try {
    const sec = await apiFetch("/security/status");
    state.connected = true;
    el("authStatus").textContent = `Connected (${sec.principal})`;
    el("authStatus").className = "auth-status connected";
    if (el("disconnectBtn")) el("disconnectBtn").classList.remove("hidden");
    if (el("sandboxBadge") && sec.sandbox) {
      el("sandboxBadge").textContent = `Sandbox: ${sec.sandbox.backend}`;
    }
    hideNotice();
    await Promise.allSettled([
      loadSessions(),
      loadAgents(),
      loadAgency(),
      loadSkills(),
      loadTasks(),
      loadJobs(),
      loadArtifacts(),
      loadMemory(),
      loadWorkspace(""),
      loadMetricsAndLogs(),
      loadConfig(),
      loadDesktopControl(),
      loadDecisions(),
      syncKillSwitch(),
      loadPublicReadiness(),
    ]);
    showNotice(`Connected as ${sec.principal}.`, "success", { autoHideMs: 3500 });
  } catch (err) {
    state.connected = false;
    sessionStorage.removeItem("ai_os_api_key");
    el("authStatus").textContent = `Auth failed`;
    el("authStatus").className = "auth-status";
    if (el("disconnectBtn")) el("disconnectBtn").classList.add("hidden");
    showNotice(`Authentication failed: ${err.message}`, "error", { autoHideMs: 7000 });
  } finally {
    if (btn) {
      btn.disabled = false;
      btn.textContent = "Connect";
    }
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
    const run = await apiFetch("/agency/run", {
      method: "POST",
      body: JSON.stringify({
        objective,
        agency_type: el("agencyTypeSelect").value,
        session_id: state.activeSessionId,
      }),
    });
    el("agencyObjectiveInput").value = "";
    await Promise.all([loadAgency(), loadSkills(), loadArtifacts(), loadWorkspace(""), loadMetricsAndLogs()]);
    if (run && run.proposed_skill) {
      const isAr = state.lang !== "en";
      showNotice(
        isAr
          ? `تم استخراج مهارة Hermes جديدة (${run.proposed_skill.skill_name}@${run.proposed_skill.version}) بانتظار اعتمادك.`
          : `New Hermes skill proposed (${run.proposed_skill.skill_name}@${run.proposed_skill.version}) awaiting approval.`,
        "info",
        { autoHideMs: 8000 }
      );
    }
  } catch (err) {
    showNotice(`Agency run failed: ${err.message}`, "error", { autoHideMs: 7000 });
  } finally {
    el("runAgencyBtn").disabled = false;
  }
}

async function loadSkills() {
  const listEl = el("skillsEvolutionList");
  if (!listEl) return;
  const isAr = state.lang !== "en";
  try {
    const data = await apiFetch("/skills/evolution");
    const items = data.skills || [];
    listEl.innerHTML = "";
    if (!items.length) {
      listEl.innerHTML = `<div class="muted-note">${
        isAr
          ? "لا توجد مهارات مستخلصة بعد. أكمل مشروعاً ليقترح النظام مهارة قابلة لإعادة الاستخدام."
          : "No learned skills yet. Complete a project run to propose a reusable skill."
      }</div>`;
      return;
    }
    items.forEach((sk) => {
      const card = document.createElement("div");
      card.className = "task-card";
      const ver = sk.active_version || sk.latest_version || "1.0.0";
      const m = sk.metrics || {};
      const ratePct = Math.round(Number(m.success_rate || 0) * 100);
      const runs = Number(m.total_runs || 0);
      const badgeCls = sk.active ? "badge-COMPLETED" : "badge-WAITING_FOR_APPROVAL";
      const badgeTxt = sk.active
        ? (isAr ? "مفعّلة" : "Active")
        : (isAr ? "بانتظار الاعتماد" : "Pending Approval");
      card.innerHTML = `
        <div style="display:flex;justify-content:space-between;align-items:center;gap:6px;">
          <strong>${escapeHtml(sk.skill_name)} <span class="muted-note">v${escapeHtml(ver)}</span></strong>
          <span class="badge ${badgeCls}">${escapeHtml(badgeTxt)}</span>
        </div>
        <div class="muted-note">
          ${isAr ? "النجاح" : "Success"}: ${ratePct}% (${runs} ${isAr ? "تشغيل" : "runs"}) | ${isAr ? "المصدر" : "Origin"}: ${escapeHtml(sk.origin || "generated")}
        </div>
      `;
      const actions = document.createElement("div");
      actions.className = "task-actions";
      if (!sk.active) {
        const approveBtn = document.createElement("button");
        approveBtn.className = "btn btn-sm btn-success";
        approveBtn.textContent = isAr ? "اعتماد وتفعيل" : "Approve & Activate";
        approveBtn.onclick = safeRun("approve skill", async () => {
          await apiFetch(`/skills/${encodeURIComponent(sk.skill_name)}/approve?version=${encodeURIComponent(sk.latest_version)}`, { method: "POST" });
          await loadSkills();
        });
        actions.appendChild(approveBtn);
      } else {
        const disableBtn = document.createElement("button");
        disableBtn.className = "btn btn-sm btn-danger";
        disableBtn.textContent = isAr ? "تعطيل" : "Disable";
        disableBtn.onclick = safeRun("deactivate skill", async () => {
          await apiFetch(`/skills/${encodeURIComponent(sk.skill_name)}/deactivate`, { method: "POST" });
          await loadSkills();
        });
        actions.appendChild(disableBtn);
      }
      const prevVersions = (sk.versions || []).filter((v) => v.version !== ver);
      if (prevVersions.length) {
        const rbTarget = prevVersions[0].version;
        const rbBtn = document.createElement("button");
        rbBtn.className = "btn btn-sm";
        rbBtn.textContent = isAr ? `استرجاع v${rbTarget}` : `Rollback v${rbTarget}`;
        rbBtn.onclick = safeRun("rollback skill", async () => {
          await apiFetch(`/skills/${encodeURIComponent(sk.skill_name)}/rollback?target_version=${encodeURIComponent(rbTarget)}`, { method: "POST" });
          await loadSkills();
        });
        actions.appendChild(rbBtn);
      }
      card.appendChild(actions);
      listEl.appendChild(card);
    });
  } catch (err) {
    listEl.innerHTML = `<div class="muted-note">${escapeHtml(err.message)}</div>`;
  }
}

async function loadTasks() {
  const qs = state.activeSessionId ? `?session_id=${encodeURIComponent(state.activeSessionId)}` : "";
  const data = await apiFetch(`/tasks${qs}`);
  const container = el("taskList");
  container.innerHTML = "";
  const isAr = state.lang !== "en";
  if (!data.tasks.length) {
    container.innerHTML = `<div class="muted-note">${isAr ? "لا توجد مهام مسجلة بعد." : "No tasks recorded yet."}</div>`;
    return;
  }
  const latest = data.tasks[0];
  if (latest && typeof setExecutionStep === "function") {
    const st = String(latest.state || "").toUpperCase();
    if (st === "PLANNING" || st === "PENDING") setExecutionStep("plan");
    else if (st === "RUNNING" || st === "READY") setExecutionStep("write");
    else if (st === "WAITING_FOR_APPROVAL") setExecutionStep("review");
    else if (st === "COMPLETED") setExecutionStep("done");
  }
  data.tasks.slice(0, 15).forEach((t) => {
    const card = document.createElement("div");
    const waiting = t.state === "WAITING_FOR_APPROVAL";
    card.className = waiting ? "task-card approval-card" : "task-card";
    const explainLine = waiting
      ? `<div class="approval-explain">${
          isAr
            ? `طلب موافقة: سينفّذ النظام عملية (${escapeHtml(t.intent)}) بمستوى مخاطرة (${escapeHtml(t.risk_level)}). راجع الطلب قبل الموافقة.`
            : `Approval required: the system will execute (${escapeHtml(t.intent)}) with risk level (${escapeHtml(t.risk_level)}). Review before approving.`
        }</div>`
      : "";
    card.innerHTML = `
      <div style="display:flex;justify-content:space-between;align-items:center;gap:6px;">
        <strong>${escapeHtml(t.intent)}</strong>
        <span class="badge badge-${escapeHtml(t.state)}">${escapeHtml(t.state)}</span>
      </div>
      <div>${escapeHtml(t.prompt.slice(0, 140))}</div>
      ${explainLine}
      <div class="muted-note">${isAr ? "المخاطرة" : "Risk"}: ${escapeHtml(t.risk_level)} | ID: ${escapeHtml(t.task_id)}</div>
    `;
    const actions = document.createElement("div");
    actions.className = "task-actions";
    if (waiting) {
      const approveBtn = document.createElement("button");
      approveBtn.className = "btn btn-sm btn-success";
      approveBtn.textContent = isAr ? "موافقة" : "Approve";
      approveBtn.onclick = () => decideApproval(t.task_id, "approve");
      const rejectBtn = document.createElement("button");
      rejectBtn.className = "btn btn-sm btn-danger";
      rejectBtn.textContent = isAr ? "رفض" : "Reject";
      rejectBtn.onclick = () => decideApproval(t.task_id, "reject");
      actions.append(approveBtn, rejectBtn);
    } else if (["PENDING", "PLANNING", "READY", "RUNNING"].includes(t.state)) {
      const cancelBtn = document.createElement("button");
      cancelBtn.className = "btn btn-sm btn-danger";
      cancelBtn.textContent = isAr ? "إلغاء" : "Cancel";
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
  if (!requireConnected("send prompts")) return;
  const input = el("promptInput");
  const prompt = input.value.trim();
  if (!prompt) return;
  input.value = "";
  el("sendBtn").disabled = true;
  el("sendBtn").textContent = "Sending...";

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
      feed.scrollTop = feed.scrollHeight;
      await Promise.allSettled([loadJobs(), loadMetricsAndLogs()]);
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
      const feed = el("messageFeed");
      if (feed) feed.scrollTop = feed.scrollHeight;
      await Promise.allSettled([loadSessions(), loadTasks(), loadArtifacts(), loadMetricsAndLogs()]);
    }
  } catch (err) {
    const feed = el("messageFeed");
    const errDiv = document.createElement("div");
    errDiv.className = "msg msg-assistant";
    errDiv.textContent = `Error: ${err.message}`;
    feed.appendChild(errDiv);
    feed.scrollTop = feed.scrollHeight;
  } finally {
    el("sendBtn").disabled = false;
    el("sendBtn").textContent = "Send";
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
if (el("statusBannerClose")) el("statusBannerClose").addEventListener("click", hideNotice);
if (el("connectBtn")) el("connectBtn").addEventListener("click", connect);
if (el("disconnectBtn")) el("disconnectBtn").addEventListener("click", disconnect);
if (el("apiKeyInput")) {
  el("apiKeyInput").addEventListener("keydown", (ev) => {
    if (ev.key === "Enter") {
      ev.preventDefault();
      connect();
    }
  });
}
if (el("promptInput")) {
  el("promptInput").addEventListener("keydown", (ev) => {
    if (ev.key === "Enter" && !ev.shiftKey) {
      ev.preventDefault();
      if (el("chatForm")) el("chatForm").requestSubmit();
    }
  });
}

if (el("newSessionBtn")) el("newSessionBtn").addEventListener("click", safeRun("create a session", createSession));
if (el("refreshAgentsBtn")) el("refreshAgentsBtn").addEventListener("click", safeRun("refresh agents", loadAgents));
if (el("refreshAgencyBtn")) el("refreshAgencyBtn").addEventListener("click", safeRun("refresh agency runs", loadAgency));
if (el("refreshSkillsBtn")) el("refreshSkillsBtn").addEventListener("click", safeRun("refresh skills", loadSkills));
if (el("refreshDecisionsBtn")) el("refreshDecisionsBtn").addEventListener("click", safeRun("refresh decisions", loadDecisions));
if (el("killSwitchBtn")) el("killSwitchBtn").addEventListener("click", safeRun("toggle kill switch", toggleKillSwitch));
if (el("refreshDesktopBtn")) el("refreshDesktopBtn").addEventListener("click", safeRun("refresh desktop control", loadDesktopControl));
if (el("desktopEStopBtn")) el("desktopEStopBtn").addEventListener("click", safeRun("trigger desktop E-Stop", () => triggerDesktopEStop()));
if (el("desktopTabEStopBtn")) el("desktopTabEStopBtn").addEventListener("click", safeRun("trigger desktop E-Stop", () => triggerDesktopEStop()));
if (el("runAgencyBtn")) el("runAgencyBtn").addEventListener("click", safeRun("launch agency run", launchAgencyRun));
if (el("refreshTasksBtn")) el("refreshTasksBtn").addEventListener("click", safeRun("refresh tasks", loadTasks));
if (el("refreshJobsBtn")) el("refreshJobsBtn").addEventListener("click", safeRun("refresh jobs", loadJobs));
if (el("refreshArtifactsBtn")) el("refreshArtifactsBtn").addEventListener("click", safeRun("refresh artifacts", loadArtifacts));
if (el("refreshWorkspaceBtn")) el("refreshWorkspaceBtn").addEventListener("click", safeRun("browse workspace", () => loadWorkspace("")));
if (el("refreshMetricsBtn")) el("refreshMetricsBtn").addEventListener("click", safeRun("refresh metrics", loadMetricsAndLogs));
if (el("refreshConfigBtn")) el("refreshConfigBtn").addEventListener("click", safeRun("load safe config", loadConfig));
if (el("memorySearchBtn")) el("memorySearchBtn").addEventListener("click", safeRun("search memory", searchMemory));
if (el("clearMemoryBtn")) {
  el("clearMemoryBtn").addEventListener(
    "click",
    safeRun("clear memory", async () => {
      await apiFetch("/memory", { method: "DELETE" });
      state.activeSessionId = null;
      el("messageFeed").innerHTML = '<div class="empty-state">Memory cleared.</div>';
      await Promise.allSettled([loadSessions(), loadMemory()]);
      showNotice("Owner memory cleared.", "info", { autoHideMs: 4000 });
    })
  );
}
if (el("chatForm")) {
  el("chatForm").addEventListener("submit", async (ev) => {
    setExecutionStep("plan");
    await sendPrompt(ev);
    if (state.connected) setExecutionStep("done");
  });
}

// --- Stage 1 UI Navigation, Theme, RTL/LTR Language, Examples, Stepper, & Advanced Mode ---
state.lang = localStorage.getItem("ai_os_lang") || "ar";
state.theme = localStorage.getItem("ai_os_theme") || "light";

const I18N = {
  ar: {
    nav_home: "الرئيسية",
    nav_projects: "مشاريعي",
    nav_files: "الملفات",
    nav_settings: "الإعدادات",
    active_session_label: "المحادثة الحالية",
    new_chat: "+ محادثة جديدة",
    hero_title: "ماذا تريد أن تنجز؟",
    hero_subtitle: "اكتب طلبك بلغة عادية، وسيتولى النظام التخطيط والتنفيذ والتحقق قبل تسليم النتيجة.",
    opt_memory: "تذكّر تفضيلاتي",
    opt_async: "تنفيذ في الخلفية",
    btn_start: "ابدأ التنفيذ",
    step_plan: "نخطط",
    step_write: "نكتب",
    step_test: "نختبر",
    step_review: "نراجع",
    step_done: "جاهز",
    tasks_approvals_title: "المهام وطلبات الموافقة",
    btn_refresh: "تحديث",
    connect_hint_tasks: "اتصل بمفتاح API من الإعدادات لعرض المهام والموافقات.",
    feed_title: "سجل المحادثة والنتائج",
    empty_feed: "اكتب طلبك في الصندوق أعلاه للبدء. إذا لم تكن متصلاً بعد، أدخل مفتاح API في قسم الإعدادات.",
    sessions_title: "المحادثات السابقة",
    artifacts_title: "المخرجات والملفات الناتجة",
    agency_title: "تنفيذ مشروع متكامل",
    files_title: "ملفات مساحة العمل",
    memory_title: "الذاكرة المحفوظة",
    auth_title: "الاتصال والمصادقة",
    desktop_title: "التحكم الآمن بالحاسوب",
    adv_title: "الوضع المتقدم",
    adv_subtitle: "يعرض المهام المتعثرة، المقاييس، السجلات، القرارات، والوكلاء للمطورين.",
  },
  en: {
    nav_home: "Home",
    nav_projects: "Projects",
    nav_files: "Files",
    nav_settings: "Settings",
    active_session_label: "Active Conversation",
    new_chat: "+ New Chat",
    hero_title: "What would you like to get done?",
    hero_subtitle: "Describe your task in plain language. AI-OS plans, executes, tests, and verifies before delivering.",
    opt_memory: "Remember preferences",
    opt_async: "Run in background",
    btn_start: "Start Task",
    step_plan: "Plan",
    step_write: "Write",
    step_test: "Test",
    step_review: "Review",
    step_done: "Ready",
    tasks_approvals_title: "Tasks & Approvals",
    btn_refresh: "Refresh",
    connect_hint_tasks: "Connect with your API key in Settings to view tasks and approvals.",
    feed_title: "Conversation & Results",
    empty_feed: "Type your request above to begin. If not connected yet, enter your API key in Settings.",
    sessions_title: "Recent Conversations",
    artifacts_title: "Generated Files & Outputs",
    agency_title: "Multi-Step Project",
    files_title: "Workspace Files",
    memory_title: "Saved Memory",
    auth_title: "Connection & Authentication",
    desktop_title: "Safe Computer Control",
    adv_title: "Advanced Mode",
    adv_subtitle: "Shows failed jobs, metrics, audit logs, routing decisions, and agents for developers.",
  },
};

function switchView(viewName) {
  document.querySelectorAll(".nav-item[data-view]").forEach((btn) => {
    const active = btn.dataset.view === viewName;
    btn.classList.toggle("active", active);
    btn.setAttribute("aria-selected", active ? "true" : "false");
  });
  document.querySelectorAll(".view-panel").forEach((panel) => {
    panel.classList.toggle("active", panel.id === `view-${viewName}`);
  });
  const sb = el("appSidebar");
  if (sb) sb.classList.remove("open");
  const mm = el("mobileMenuBtn");
  if (mm) mm.setAttribute("aria-expanded", "false");
}

function applyLang(lang) {
  const chosen = lang === "en" ? "en" : "ar";
  state.lang = chosen;
  localStorage.setItem("ai_os_lang", chosen);
  document.documentElement.lang = chosen;
  document.documentElement.dir = chosen === "ar" ? "rtl" : "ltr";
  const dict = I18N[chosen];
  document.querySelectorAll("[data-i18n]").forEach((node) => {
    const key = node.getAttribute("data-i18n");
    if (key && dict[key]) node.textContent = dict[key];
  });
  if (el("langToggleBtn")) {
    el("langToggleBtn").textContent = chosen === "ar" ? "English" : "العربية";
  }
}

function applyTheme(theme) {
  const chosen = theme === "dark" ? "dark" : "light";
  state.theme = chosen;
  localStorage.setItem("ai_os_theme", chosen);
  document.documentElement.setAttribute("data-theme", chosen);
  if (el("themeToggleBtn")) {
    el("themeToggleBtn").textContent =
      state.lang === "ar"
        ? chosen === "dark"
          ? "فاتح"
          : "داكن"
        : chosen === "dark"
          ? "Light"
          : "Dark";
  }
}

function setExecutionStep(activeStep) {
  const order = ["plan", "write", "test", "review", "done"];
  const idx = order.indexOf(activeStep);
  document.querySelectorAll("#executionStepper .step-item").forEach((item) => {
    const stepIdx = order.indexOf(item.dataset.step || "");
    item.classList.remove("active", "done");
    if (idx >= 0 && stepIdx >= 0) {
      if (stepIdx < idx || (activeStep === "done" && stepIdx === idx)) {
        item.classList.add("done");
      } else if (stepIdx === idx) {
        item.classList.add("active");
      }
    }
  });
}

document.querySelectorAll(".nav-item[data-view]").forEach((btn) => {
  btn.addEventListener("click", () => switchView(btn.dataset.view || "home"));
});

if (el("mobileMenuBtn")) {
  el("mobileMenuBtn").addEventListener("click", () => {
    const sb = el("appSidebar");
    if (!sb) return;
    const isOpen = sb.classList.toggle("open");
    el("mobileMenuBtn").setAttribute("aria-expanded", isOpen ? "true" : "false");
  });
}

if (el("langToggleBtn")) {
  el("langToggleBtn").addEventListener("click", () => {
    applyLang(state.lang === "ar" ? "en" : "ar");
    applyTheme(state.theme);
  });
}

if (el("themeToggleBtn")) {
  el("themeToggleBtn").addEventListener("click", () => {
    applyTheme(state.theme === "light" ? "dark" : "light");
  });
}

if (el("advancedModeToggle") && el("advancedPanel")) {
  el("advancedModeToggle").addEventListener("click", () => {
    const isHidden = el("advancedPanel").classList.toggle("hidden");
    el("advancedModeToggle").setAttribute("aria-expanded", isHidden ? "false" : "true");
    el("advancedModeToggle").textContent =
      state.lang === "ar"
        ? isHidden
          ? "إظهار الوضع المتقدم"
          : "إخفاء الوضع المتقدم"
        : isHidden
          ? "Show Advanced Mode"
          : "Hide Advanced Mode";
  });
}

document.querySelectorAll("#examplePromptBtns .example-chip").forEach((chip) => {
  chip.addEventListener("click", () => {
    const p = el("promptInput");
    if (!p) return;
    p.value = chip.getAttribute("data-prompt") || chip.textContent.trim();
    p.focus();
  });
});

applyLang(state.lang);
applyTheme(state.theme);

loadPublicReadiness();
if (state.apiKey) {
  el("apiKeyInput").value = state.apiKey;
  connect();
}
