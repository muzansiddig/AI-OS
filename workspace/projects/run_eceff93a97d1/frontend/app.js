/* TaskFlow Frontend — 100% live integration with FastAPI /api/v1/* endpoints. */

const appState = {
  authMode: "login",
  token: sessionStorage.getItem("taskflow_token") || "",
  user: null,
  tasks: [],
};

const $ = (id) => document.getElementById(id);

function escapeHtml(text) {
  return String(text ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;");
}

function showError(msg) {
  const box = $("alertBanner");
  if (!msg) {
    box.classList.add("hidden");
    box.textContent = "";
    return;
  }
  box.textContent = msg;
  box.classList.remove("hidden");
}

function setLoading(on) {
  $("loadingBar").classList.toggle("hidden", !on);
}

async function apiRequest(path, options = {}) {
  setLoading(true);
  showError("");
  try {
    const res = await fetch(path, {
      ...options,
      headers: {
        "Content-Type": "application/json",
        ...(appState.token ? { Authorization: `Bearer ${appState.token}` } : {}),
        ...(options.headers || {}),
      },
    });
    if (res.status === 204) return null;
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      if (res.status === 401 && appState.token) {
        clearSession();
      }
      throw new Error(data.message || data.detail || `Request failed (HTTP ${res.status})`);
    }
    return data;
  } finally {
    setLoading(false);
  }
}

function clearSession() {
  appState.token = "";
  appState.user = null;
  appState.tasks = [];
  sessionStorage.removeItem("taskflow_token");
  $("authSection").classList.remove("hidden");
  $("dashboardSection").classList.add("hidden");
  $("userControls").classList.add("hidden");
}

function showDashboard(user) {
  appState.user = user;
  $("currentUserBadge").textContent = user.username;
  $("authSection").classList.add("hidden");
  $("dashboardSection").classList.remove("hidden");
  $("userControls").classList.remove("hidden");
}

async function restoreSession() {
  if (!appState.token) return;
  try {
    const data = await apiRequest("/api/v1/auth/me");
    showDashboard(data.user);
    await refreshDashboard();
  } catch {
    clearSession();
  }
}

async function refreshDashboard() {
  const qs = new URLSearchParams();
  if ($("filterStatus").value) qs.set("status", $("filterStatus").value);
  if ($("filterPriority").value) qs.set("priority", $("filterPriority").value);
  if ($("filterSearch").value.trim()) qs.set("search", $("filterSearch").value.trim());
  const suffix = qs.toString() ? `?${qs.toString()}` : "";

  const [listData, summary] = await Promise.all([
    apiRequest("/api/v1/tasks" + suffix),
    apiRequest("/api/v1/tasks/summary"),
  ]);
  appState.tasks = listData.tasks || [];
  $("kpiTotal").textContent = summary.total;
  $("kpiTodo").textContent = summary.todo;
  $("kpiInProgress").textContent = summary.in_progress;
  $("kpiDone").textContent = summary.done;
  renderTasks();
}

function renderTasks() {
  const ul = $("taskList");
  ul.innerHTML = "";
  $("emptyState").classList.toggle("hidden", appState.tasks.length > 0);

  appState.tasks.forEach((task) => {
    const li = document.createElement("li");
    li.className = "task-item";
    li.innerHTML = `
      <div class="task-main">
        <strong>${escapeHtml(task.title)}</strong>
        ${task.description ? `<p class="subtitle">${escapeHtml(task.description)}</p>` : ""}
        <div class="task-meta">
          <span class="badge badge-${escapeHtml(task.status)}">${escapeHtml(task.status.replace("_", " "))}</span>
          <span class="badge badge-${escapeHtml(task.priority)}">${escapeHtml(task.priority)}</span>
          ${task.due_date ? `<span>Due: ${escapeHtml(task.due_date)}</span>` : ""}
        </div>
      </div>
      <div class="task-actions">
        <button class="btn btn-sm" data-act="cycle" data-id="${task.id}">Next Status</button>
        <button class="btn btn-sm" data-act="edit" data-id="${task.id}">Edit</button>
        <button class="btn btn-sm btn-danger" data-act="delete" data-id="${task.id}">Delete</button>
      </div>
    `;
    ul.appendChild(li);
  });
}

function openEditModal(task) {
  $("editTaskId").value = String(task.id);
  $("editTitle").value = task.title;
  $("editDescription").value = task.description || "";
  $("editStatus").value = task.status;
  $("editPriority").value = task.priority;
  $("editDueDate").value = task.due_date || "";
  $("editModal").classList.remove("hidden");
}

function closeEditModal() {
  $("editModal").classList.add("hidden");
}

$("loginTabBtn").addEventListener("click", () => {
  appState.authMode = "login";
  $("loginTabBtn").classList.add("active");
  $("registerTabBtn").classList.remove("active");
  $("authSubmitBtn").textContent = "Login";
});

$("registerTabBtn").addEventListener("click", () => {
  appState.authMode = "register";
  $("registerTabBtn").classList.add("active");
  $("loginTabBtn").classList.remove("active");
  $("authSubmitBtn").textContent = "Create Account";
});

$("authForm").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  try {
    const endpoint = appState.authMode === "register" ? "/api/v1/auth/register" : "/api/v1/auth/login";
    const data = await apiRequest(endpoint, {
      method: "POST",
      body: JSON.stringify({
        username: $("authUsername").value.trim(),
        password: $("authPassword").value,
      }),
    });
    appState.token = data.token;
    sessionStorage.setItem("taskflow_token", data.token);
    $("authPassword").value = "";
    showDashboard(data.user);
    await refreshDashboard();
  } catch (err) {
    showError(err.message);
  }
});

$("logoutBtn").addEventListener("click", async () => {
  try {
    await apiRequest("/api/v1/auth/logout", { method: "POST" });
  } catch {
    // Clear client session even if token already expired
  }
  clearSession();
});

$("createTaskForm").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  try {
    await apiRequest("/api/v1/tasks", {
      method: "POST",
      body: JSON.stringify({
        title: $("taskTitle").value.trim(),
        description: $("taskDescription").value.trim(),
        priority: $("taskPriority").value,
        due_date: $("taskDueDate").value || null,
      }),
    });
    $("taskTitle").value = "";
    $("taskDescription").value = "";
    $("taskDueDate").value = "";
    await refreshDashboard();
  } catch (err) {
    showError(err.message);
  }
});

$("taskList").addEventListener("click", async (ev) => {
  const btn = ev.target.closest("button[data-act]");
  if (!btn) return;
  const id = Number(btn.dataset.id);
  const task = appState.tasks.find((t) => t.id === id);
  if (!task) return;

  try {
    if (btn.dataset.act === "edit") {
      openEditModal(task);
    } else if (btn.dataset.act === "delete") {
      await apiRequest(`/api/v1/tasks/${id}`, { method: "DELETE" });
      await refreshDashboard();
    } else if (btn.dataset.act === "cycle") {
      const next = task.status === "todo" ? "in_progress" : task.status === "in_progress" ? "done" : "todo";
      await apiRequest(`/api/v1/tasks/${id}`, {
        method: "PATCH",
        body: JSON.stringify({ status: next }),
      });
      await refreshDashboard();
    }
  } catch (err) {
    showError(err.message);
  }
});

$("editTaskForm").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  const id = Number($("editTaskId").value);
  try {
    await apiRequest(`/api/v1/tasks/${id}`, {
      method: "PATCH",
      body: JSON.stringify({
        title: $("editTitle").value.trim(),
        description: $("editDescription").value.trim(),
        status: $("editStatus").value,
        priority: $("editPriority").value,
        due_date: $("editDueDate").value || "",
      }),
    });
    closeEditModal();
    await refreshDashboard();
  } catch (err) {
    showError(err.message);
  }
});

$("cancelEditBtn").addEventListener("click", closeEditModal);
$("refreshBtn").addEventListener("click", () => refreshDashboard().catch((e) => showError(e.message)));
$("filterStatus").addEventListener("change", () => refreshDashboard().catch((e) => showError(e.message)));
$("filterPriority").addEventListener("change", () => refreshDashboard().catch((e) => showError(e.message)));
$("filterSearch").addEventListener("input", () => refreshDashboard().catch((e) => showError(e.message)));

restoreSession();
