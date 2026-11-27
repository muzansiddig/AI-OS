const API_PREFIX = "/api/v1";
let token = sessionStorage.getItem("tf_token") || "";
async function api(path, opts = {}) {
  const res = await fetch(path, {
    ...opts,
    headers: { "Content-Type": "application/json", ...(token ? { Authorization: "Bearer " + token } : {}) },
  });
  if (!res.ok) throw new Error("HTTP " + res.status);
  return res.status === 204 ? null : res.json();
}
async function loadTasks() {
  const data = await api("/api/v1/tasks");
  return data.tasks || [];
}
async function createTask(title) {
  return api("/api/v1/tasks", { method: "POST", body: JSON.stringify({ title }) });
}
async function loginUser(username, password) {
  const data = await api("/api/v1/auth/login", { method: "POST", body: JSON.stringify({ username, password }) });
  token = data.token;
  sessionStorage.setItem("tf_token", token);
}
