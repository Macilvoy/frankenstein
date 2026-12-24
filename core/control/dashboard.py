"""Self-contained, dependency-free local Control dashboard."""

DASHBOARD_HTML = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Frankenstein Control</title>
<style>
:root{color-scheme:dark;--bg:#0b1018;--panel:#131d2a;--panel2:#182536;--line:#2a3b50;--text:#edf3fb;--muted:#9eafc4;--accent:#8ab4f8;--good:#74d6a0;--warn:#f2c879;--bad:#ff9292;font:14px/1.55 Inter,ui-sans-serif,system-ui,-apple-system,"Segoe UI",sans-serif;background:var(--bg);color:var(--text)}
*{box-sizing:border-box}body{margin:0;max-width:1500px;padding:26px clamp(14px,3vw,42px) 64px;margin-inline:auto}
header{display:flex;align-items:center;justify-content:space-between;gap:16px;margin-bottom:20px}h1{font-size:1.65rem;letter-spacing:-.035em;margin:0}h2{font-size:1.05rem;letter-spacing:-.015em;margin:0;font-weight:650}h3{font-size:.9rem;margin:0 0 8px}p{margin:8px 0}.muted,small{color:var(--muted)}header .muted{font-size:.82rem}
nav{display:flex;gap:7px;overflow-x:auto;padding:8px 0 16px;margin-bottom:8px;border-bottom:1px solid var(--line);scrollbar-width:thin}
nav button{white-space:nowrap;border-color:transparent;background:transparent;color:var(--muted);padding:8px 12px}nav button:hover,nav button[aria-current=page]{color:var(--text);background:var(--panel2);border-color:var(--line)}
section{background:var(--panel);border:1px solid var(--line);border-radius:13px;padding:18px;margin:14px 0;min-width:0;box-shadow:0 8px 24px #00000012}
.toolbar,.actions{display:flex;gap:10px;align-items:center;flex-wrap:wrap}.toolbar{margin-bottom:12px}.toolbar h2{margin-right:auto}
input,select,button{font:inherit;border-radius:7px;border:1px solid #3c5069;padding:9px 11px;background:#0e1722;color:inherit;max-width:100%}
input[type=password]{min-width:min(340px,80vw)}input:focus-visible,select:focus-visible,button:focus-visible{outline:2px solid var(--accent);outline-offset:2px}
button{cursor:pointer;background:#203650;transition:background .15s,border-color .15s}button:hover:not(:disabled){background:#294866;border-color:#6c91bb}button:disabled{opacity:.45;cursor:not-allowed}
pre{white-space:pre-wrap;overflow-wrap:anywhere;background:#0b131e;border:1px solid #24364b;padding:13px;border-radius:8px;max-height:460px;overflow:auto;color:#dce8f6;font:12px/1.55 ui-monospace,SFMono-Regular,Consolas,monospace}
table{width:100%;border-collapse:collapse}th,td{text-align:left;padding:10px 9px;border-bottom:1px solid var(--line);vertical-align:top}th{font-size:.75rem;text-transform:uppercase;letter-spacing:.06em;color:var(--muted);font-weight:650}td{overflow-wrap:anywhere}td button{padding:5px 9px}.status{font-weight:650}
#overview{border-color:#354c68;background:linear-gradient(135deg,#17283b,#131d2a 65%)}
.metrics{display:grid;grid-template-columns:repeat(5,minmax(0,1fr));gap:10px;margin-top:14px}
.metric{border:1px solid var(--line);border-radius:10px;padding:13px;background:#0d1723}.metric span{display:block;color:var(--muted);font-size:.76rem}.metric strong{display:block;font-size:1.55rem;line-height:1.3;margin-top:3px;font-weight:650;letter-spacing:-.03em}.metric em{display:block;color:var(--muted);font-style:normal;font-size:.72rem;margin-top:2px}
.split{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1fr);gap:14px}.split section{margin:0}.notice{padding:12px 14px;border:1px dashed #40536b;border-radius:8px;color:var(--muted);background:#0e1722}
#connection{font-weight:600}.error{color:var(--bad)}.good{color:var(--good)}.warning{color:var(--warn)}
@media(max-width:900px){.metrics{grid-template-columns:repeat(3,minmax(0,1fr))}.split{grid-template-columns:1fr}}
@media(max-width:560px){body{padding:14px 10px 40px}header{align-items:flex-start;flex-direction:column}section{padding:13px;margin:10px 0}.metrics{grid-template-columns:repeat(2,minmax(0,1fr))}table{font-size:.8rem}th,td{padding:7px 5px}input,select{width:100%}.toolbar label{width:100%}.toolbar button{flex:1}nav{margin-inline:-4px}}
</style>
</head>
<body>
<header><div><h1>Frankenstein</h1><span class="muted">Local orchestration control center</span></div><span class="muted">Private to this machine · Authenticated</span></header>
<nav aria-label="Dashboard sections">
<button type="button" data-target="overview" aria-current="page">Overview</button>
<button type="button" data-target="operation-workspace">Operations</button>
<button type="button" data-target="task-workspace">Tasks</button>
<button type="button" data-target="approvals">Approvals</button>
<button type="button" data-target="projects">Projects</button>
<button type="button" data-target="execution">Execution</button>
<button type="button" data-target="environment-workspace">Environment</button>
<button type="button" data-target="evaluation">Evaluation</button>
<button type="button" data-target="settings">Settings</button>
</nav>
<section id="settings">
<h2>Connection and security</h2>
<div class="toolbar">
<label for="token">Control bearer token</label>
<input id="token" type="password" autocomplete="off" spellcheck="false" placeholder="Paste local Control token">
<button id="connect">Connect</button>
<input id="new-token" type="password" autocomplete="new-password" spellcheck="false" placeholder="New 32–512 character token">
<button id="rotate-token">Rotate token</button>
<span id="connection" class="muted" role="status">Not connected</span>
</div>
<p class="muted">The token is kept only in this page's memory and is not saved to browser storage.</p>
</section>
<section id="overview">
<div class="toolbar"><h2>System overview</h2><button id="overview-refresh">Refresh overview</button><span id="overview-updated" class="muted" role="status">Not refreshed</span></div>
<div class="metrics" aria-live="polite">
<div class="metric"><span>Tasks (latest 200)</span><strong id="metric-tasks">—</strong><em id="metric-task-detail">Connect to load</em></div>
<div class="metric"><span>Operations (latest 200)</span><strong id="metric-operations">—</strong><em id="metric-operation-detail">Connect to load</em></div>
<div class="metric"><span>Pending approvals (up to 200)</span><strong id="metric-approvals">—</strong><em>Authorization queue</em></div>
<div class="metric"><span>Projects</span><strong id="metric-projects">—</strong><em>Registered projects</em></div>
<div class="metric"><span>Managed services</span><strong id="metric-services">—</strong><em id="metric-service-detail">Status not loaded</em></div>
<div class="metric"><span>Worker</span><strong id="metric-worker">Unknown</strong><em>Enter worker ID below</em></div>
</div>
<div id="recent-tasks" class="muted">Recent task activity has not been loaded.</div>
<div id="overview-alerts" class="muted" role="status">System warnings have not been evaluated.</div>
<p class="muted">Counts and health are shown only when the Control API returns them. A dash or Unknown means the information has not been loaded or is unavailable; it does not mean zero or healthy.</p>
</section>
<section id="operation-workspace">
<div class="toolbar"><h2>Operations</h2><select id="state"><option value="">All states</option><option>queued</option><option>running</option><option>succeeded</option><option>failed</option><option>cancelled</option></select><button id="refresh">Refresh</button></div>
<div id="operations" class="muted">Connect to load operations.</div>
</section>
<section id="task-workspace">
<div class="toolbar"><h2>Task workspace</h2><label for="task-status-filter">State</label><select id="task-status-filter"><option value="">All states</option><option>created</option><option>validating</option><option>context_resolution</option><option>planning</option><option>ready</option><option>executing</option><option>waiting</option><option>review</option><option>escalation</option><option>waiting_for_approval</option><option>completed</option><option>failed</option><option>cancelled</option></select><button id="tasks-refresh">Refresh tasks</button></div>
<form id="task-submit-form">
<h3>Submit a task</h3>
<label for="task-request">Task request</label>
<textarea id="task-request" required maxlength="200000" rows="3" placeholder="Describe the work to be performed"></textarea>
<div class="toolbar">
<label for="task-outcome">Intended outcome</label><input id="task-outcome" type="text" placeholder="Optional outcome">
<label for="task-project">Project ID</label><input id="task-project" type="text" placeholder="Optional registered project">
<label for="task-checkout">Checkout ID</label><input id="task-checkout" type="text" placeholder="Optional checkout UUID">
</div>
<div class="toolbar"><label for="task-requirements">Requirements (one per line)</label><textarea id="task-requirements" rows="2"></textarea><label for="task-criteria">Acceptance criteria (one per line)</label><textarea id="task-criteria" rows="2"></textarea><label for="task-constraints">Constraints (one per line)</label><textarea id="task-constraints" rows="2"></textarea><label for="task-auth-requirements">Authorization requirements (one per line)</label><textarea id="task-auth-requirements" rows="2"></textarea></div>
<button type="submit">Create task</button>
<p class="muted">Creation persists the request only. It does not dispatch a harness or start execution.</p>
</form>
<div id="task-list" class="muted" aria-live="polite">Task list has not been loaded.</div>
<div class="toolbar">
<label for="task-id">Task ID</label><input id="task-id" type="text" spellcheck="false" placeholder="Select a task or paste its ID">
<button id="task-get">Inspect</button><button id="task-progress">Progress</button><button id="task-events">Events</button><button id="task-results">Results</button>
</div>
<div class="toolbar">
<label for="prepare-task-type">Approved task type</label><input id="prepare-task-type" type="text" placeholder="Optional task type">
<label for="prepare-capabilities">Required capabilities (one per line)</label><textarea id="prepare-capabilities" rows="2"></textarea>
<label for="prepare-criteria">Approved acceptance criteria (one per line)</label><textarea id="prepare-criteria" rows="2"></textarea>
<button id="task-prepare" type="button" disabled>Analyze, approve and prepare</button><button id="task-cancel" type="button" disabled>Cancel task</button>
</div>
<pre id="task-output" class="muted">Select a task to inspect its authorized record, progress, events, results and artifacts.</pre>
</section>
<section id="approvals">
<div class="toolbar"><h2>Pending approvals</h2><button id="approvals-refresh">Refresh approval queue</button></div>
<div id="approvals-output" class="muted">Approval queue has not been loaded.</div>
<p class="muted">Approval decisions require trusted Windows process identity, current task version, policy reference, and policy-context fingerprint. The browser cannot choose the approver identity.</p>
</section>
<section id="projects">
<div class="toolbar"><h2>Projects</h2><button id="projects-refresh">Refresh projects</button></div>
<div id="projects-list" class="muted">Project registry has not been loaded.</div>
<pre id="projects-output" class="muted">Select a project to inspect its redacted metadata and configuration.</pre>
</section>
<section id="execution">
<h2>Execution and worker status</h2>
<p class="muted">Capability discovery runs only when requested. Only verified available harness/model combinations and verified capability evidence are presented as executable targets.</p>
<div class="toolbar"><label for="worker-id">Worker ID</label><input id="worker-id" type="text" spellcheck="false" placeholder="Worker identifier"><button id="worker-refresh">Refresh worker status</button><button id="capabilities-refresh">Discover verified targets</button></div>
<pre id="worker-output" class="muted">Worker status has not been loaded.</pre>
<div id="capabilities-output" class="muted">Capability inventory has not been discovered.</div>
</section>
<section id="environment-workspace">
<div class="toolbar"><h2>Environment and managed services</h2><button id="services">Refresh services</button><button id="environment">Environment</button></div>
<pre id="service-output" class="muted">No service data loaded.</pre>
</section>
<section>
<h2>Operation details</h2>
<div class="actions"><button id="events" disabled>Load events</button><button id="stream" disabled>Stream live events</button><button id="cancel" disabled>Cancel queued operation</button></div>
<pre id="detail" class="muted">Select an operation to inspect it.</pre>
</section>
<section id="evaluation">
<div class="toolbar"><h2>Evaluation and optimization</h2><button id="evaluation-refresh">Refresh experiments</button></div>
<p class="muted">Read-only view of persisted experiments, measured samples, paired comparisons, bootstrap uncertainty, human quality reviews, evidence-gated decisions, and promotion/rollback audit. Unknown measurements remain unknown.</p>
<div id="evaluation-list" class="muted">Evaluation experiments have not been loaded.</div>
<div id="evaluation-detail" class="muted">Select an experiment to inspect its evidence.</div>
</section>
<script>
"use strict";
let bearerToken = "";
let overviewTimer = null;
let selectedOperation = "";
let streamCursor = 0;
const byId = id => document.getElementById(id);
const show = (id, value) => { byId(id).textContent = typeof value === "string" ? value : JSON.stringify(value, null, 2); };
const command = async (name, payload = {}, confirmed = false) => {
  if (!bearerToken) throw new Error("Connect with a bearer token first.");
  const response = await fetch("/v1/commands", {
    method: "POST",
    headers: {"Authorization": "Bearer " + bearerToken, "Content-Type": "application/json"},
    body: JSON.stringify({command_id: crypto.randomUUID(), name, payload, confirmed})
  });
  const result = await response.json();
  if (!response.ok) throw new Error(result.error || ("HTTP " + response.status));
  if (!result.success) throw new Error(result.error?.message || "Control command failed.");
  return result.data;
};
const guarded = async fn => {
  try { await fn(); }
  catch (error) { show("detail", error instanceof Error ? error.message : "Request failed."); }
};
const renderOperations = operations => {
  const root = byId("operations");
  root.replaceChildren();
  if (!operations.length) { root.textContent = "No operations found."; return; }
  const table = document.createElement("table");
  const head = document.createElement("tr");
  for (const label of ["ID", "Type", "Submitted", "State", "Inspect"]) {
    const cell = document.createElement("th"); cell.textContent = label; head.appendChild(cell);
  }
  const thead = document.createElement("thead"); thead.appendChild(head); table.appendChild(thead);
  const body = document.createElement("tbody");
  for (const operation of operations) {
    const row = document.createElement("tr");
    for (const value of [operation.operation_id, operation.operation_type, operation.submitted_at, operation.state]) {
      const cell = document.createElement("td"); cell.textContent = String(value ?? ""); row.appendChild(cell);
    }
    const action = document.createElement("td");
    const button = document.createElement("button"); button.textContent = "Inspect";
    button.addEventListener("click", () => selectOperation(operation.operation_id, operation.state));
    action.appendChild(button); row.appendChild(action); body.appendChild(row);
  }
  table.appendChild(body); root.appendChild(table);
};
const refreshOperations = async () => {
  const state = byId("state").value;
  const data = await command("operations.list", state ? {state, limit: 200} : {limit: 200});
  renderOperations(data.operations || []);
};
const selectOperation = async (id, state) => {
  if (selectedOperation !== id) streamCursor = 0;
  selectedOperation = id;
  byId("events").disabled = false;
  byId("stream").disabled = false;
  byId("cancel").disabled = state !== "queued";
  const data = await command("operations.get", {operation_id: id});
  show("detail", data.operation);
};
byId("connect").addEventListener("click", () => guarded(async () => {
  bearerToken = byId("token").value;
  const response = await fetch("/health", {headers: {"Authorization": "Bearer " + bearerToken}});
  if (!response.ok) throw new Error("Authentication failed.");
  show("connection", "Connected");
  if (overviewTimer === null) {
    overviewTimer = setInterval(() => {
      if (bearerToken) refreshOverview().catch(() => {});
    }, 30000);
  }
  const initialLoads = await Promise.allSettled([
    refreshTasks(), refreshOperations(), refreshApprovals(),
    refreshProjects(), refreshEvaluation(), refreshOverview()
  ]);
  if (initialLoads.every(item => item.status === "rejected")) {
    show("connection", "Authenticated, but dashboard data sources are unavailable");
  }
}));
byId("rotate-token").addEventListener("click", () => guarded(async () => {
  const nextToken = byId("new-token").value;
  if (!bearerToken || !/^[A-Za-z0-9._~-]{32,512}$/.test(nextToken)) {
    throw new Error("Connect first and enter a new 32–512 character URL-safe token.");
  }
  if (!confirm("Rotate the in-memory Control bearer token? The previous token will stop working immediately.")) return;
  const response = await fetch("/v1/auth/rotate", {
    method: "POST",
    headers: {"Authorization": "Bearer " + bearerToken, "Content-Type": "application/json"},
    body: JSON.stringify({new_token: nextToken})
  });
  const result = await response.json();
  if (!response.ok || result.success !== true) throw new Error(result.error || "Token rotation failed.");
  bearerToken = nextToken;
  byId("token").value = nextToken;
  byId("new-token").value = "";
  show("connection", "Connected — token rotated in memory");
}));
byId("refresh").addEventListener("click", () => guarded(refreshOperations));
const setMetric = (id, value) => { byId(id).textContent = value === null || value === undefined ? "—" : String(value); };
const refreshOverview = async () => {
  const reads = [
    ["tasks.list", {limit: 200}],
    ["operations.list", {limit: 200}],
    ["tasks.approvals.list", {limit: 200}],
    ["projects.list", {}],
    ["services.list", {}],
  ];
  const results = await Promise.allSettled(reads.map(([name, payload]) => command(name, payload)));
  const [tasks, operations, approvals, projects, services] = results;
  if (tasks.status === "fulfilled") {
    const rows = tasks.value.tasks || [];
    const counts = rows.reduce((acc, item) => { const key = String(item.status || "unknown"); acc[key] = (acc[key] || 0) + 1; return acc; }, {});
    setMetric("metric-tasks", rows.length);
    byId("metric-task-detail").textContent = Object.entries(counts).map(([key, value]) => key + ": " + value).join(" · ") || "No tasks";
    renderRecentTasks(rows.slice(0, 8));
  } else { setMetric("metric-tasks", null); byId("metric-task-detail").textContent = "Unavailable"; byId("recent-tasks").textContent = "Recent tasks unavailable."; }
  if (operations.status === "fulfilled") {
    const rows = operations.value.operations || [];
    const counts = rows.reduce((acc, item) => { const key = String(item.state || "unknown"); acc[key] = (acc[key] || 0) + 1; return acc; }, {});
    setMetric("metric-operations", rows.length);
    byId("metric-operation-detail").textContent = Object.entries(counts).map(([key, value]) => key + ": " + value).join(" · ") || "No operations";
  } else { setMetric("metric-operations", null); byId("metric-operation-detail").textContent = "Unavailable"; }
  if (approvals.status === "fulfilled") setMetric("metric-approvals", (approvals.value.approvals || []).length);
  else setMetric("metric-approvals", null);
  if (projects.status === "fulfilled") setMetric("metric-projects", (projects.value.projects || []).length);
  else setMetric("metric-projects", null);
  if (services.status === "fulfilled") {
    const rows = services.value.services || [];
    setMetric("metric-services", rows.length);
    byId("metric-service-detail").textContent = rows.map(item => item.identifier + ": " + (item.state || "unknown")).join(" · ") || "No services reported";
  } else { setMetric("metric-services", null); byId("metric-service-detail").textContent = "Unavailable"; }
  const workerId = byId("worker-id").value.trim();
  let workerWarning = "";
  if (workerId) {
    try {
      const result = await command("workers.status", {worker_id: workerId});
      const worker = result.worker || {};
      setMetric("metric-worker", worker.state || worker.status || "Unknown");
      if (!worker.state && !worker.status) workerWarning = "Worker state is unknown for " + workerId + ".";
    } catch (_) { setMetric("metric-worker", "Unavailable"); workerWarning = "Worker health is unavailable for " + workerId + "."; }
  } else { setMetric("metric-worker", "Unknown"); workerWarning = "Worker health has not been checked; enter a worker ID."; }
  const failed = results.filter(item => item.status === "rejected").length;
  const alerts = [];
  results.forEach((item, index) => { if (item.status === "rejected") alerts.push(reads[index][0] + " is unavailable."); });
  if (tasks.status === "fulfilled" && (tasks.value.tasks || []).some(item => item.status === "failed")) alerts.push("One or more of the latest 200 tasks has failed; inspect its events and result.");
  if (operations.status === "fulfilled" && (operations.value.operations || []).some(item => item.state === "failed")) alerts.push("One or more recent Control operations failed; inspect operation details.");
  if (approvals.status === "fulfilled" && (approvals.value.approvals || []).length) alerts.push((approvals.value.approvals || []).length + " task(s) are waiting for authorization review.");
  if (services.status === "fulfilled") {
    for (const service of services.value.services || []) {
      if (["degraded", "unhealthy", "failed", "unknown"].includes(String(service.state || "").toLowerCase())) alerts.push("Managed service " + String(service.identifier) + " reports " + String(service.state) + ".");
    }
  }
  if (workerWarning) alerts.push(workerWarning);
  const alertRoot = byId("overview-alerts"); alertRoot.replaceChildren();
  const alertHeading = document.createElement("h3"); alertHeading.textContent = "Actionable warnings"; alertRoot.appendChild(alertHeading);
  if (!alerts.length) alertRoot.append("No warnings were reported by the sources that were successfully checked.");
  else {
    const list = document.createElement("ul");
    for (const alert of alerts) { const item = document.createElement("li"); item.textContent = alert; list.appendChild(item); }
    alertRoot.appendChild(list);
  }
  byId("overview-updated").textContent = "Updated " + new Date().toLocaleTimeString() + (failed ? " · " + failed + " source(s) unavailable" : "");
};
byId("overview-refresh").addEventListener("click", () => guarded(refreshOverview));
document.querySelectorAll("nav [data-target]").forEach(button => button.addEventListener("click", () => {
  const target = document.getElementById(button.dataset.target);
  if (target) target.scrollIntoView({behavior: "smooth", block: "start"});
  document.querySelectorAll("nav [data-target]").forEach(item => item.removeAttribute("aria-current"));
  button.setAttribute("aria-current", "page");
}));
byId("state").addEventListener("change", () => guarded(refreshOperations));
let selectedTask = null;
const taskId = () => {
  const value = byId("task-id").value.trim();
  if (!value) throw new Error("Select a task or enter its identifier first.");
  return value;
};
const lines = id => byId(id).value.split("\n").map(value => value.trim()).filter(Boolean);
const renderRecentTasks = tasks => {
  const root = byId("recent-tasks"); root.replaceChildren();
  const heading = document.createElement("h3"); heading.textContent = "Recent task activity"; root.appendChild(heading);
  if (!tasks.length) { root.append("No tasks found."); return; }
  const list = document.createElement("ul");
  for (const task of tasks) {
    const item = document.createElement("li");
    const button = document.createElement("button"); button.type = "button"; button.textContent = String(task.id) + " · " + String(task.status);
    button.addEventListener("click", () => selectTask(task.id)); item.appendChild(button);
    item.append(" · " + String(task.updated_at || task.created_at || "time unknown")); list.appendChild(item);
  }
  root.appendChild(list);
};
const renderTaskList = tasks => {
  const root = byId("task-list"); root.replaceChildren();
  if (!tasks.length) { root.textContent = "No tasks match this filter."; return; }
  const table = document.createElement("table"), head = document.createElement("tr");
  for (const label of ["Task", "Request", "State", "Version", "Updated", "Inspect"]) {
    const cell = document.createElement("th"); cell.textContent = label; head.appendChild(cell);
  }
  const thead = document.createElement("thead"); thead.appendChild(head); table.appendChild(thead);
  const body = document.createElement("tbody");
  for (const task of tasks) {
    const row = document.createElement("tr");
    for (const value of [task.id, task.request?.request, task.status, task.version, task.updated_at]) {
      const cell = document.createElement("td"); cell.textContent = String(value ?? ""); row.appendChild(cell);
    }
    const action = document.createElement("td"), button = document.createElement("button");
    button.type = "button"; button.textContent = "Inspect";
    button.addEventListener("click", () => selectTask(task.id));
    action.appendChild(button); row.appendChild(action); body.appendChild(row);
  }
  table.appendChild(body); root.appendChild(table);
};
const refreshTasks = async () => {
  const status = byId("task-status-filter").value;
  const data = await command("tasks.list", status ? {limit: 200, status} : {limit: 200});
  renderTaskList(data.tasks || []); renderRecentTasks((data.tasks || []).slice(0, 8));
  return data.tasks || [];
};
const renderTaskDetail = task => {
  const root = byId("task-output"); root.replaceChildren();
  const heading = document.createElement("h3"); heading.textContent = "Task " + String(task.id); root.appendChild(heading);
  const fields = [["State", task.status], ["Version", task.version], ["Created", task.created_at], ["Updated", task.updated_at], ["Attempts", task.attempt_count], ["Current attempt", task.current_attempt_id], ["Project", task.request?.project_id], ["Checkout", task.request?.checkout_id]];
  const list = document.createElement("dl");
  for (const [label, value] of fields) { const dt = document.createElement("dt"), dd = document.createElement("dd"); dt.textContent = label; dd.textContent = value === null || value === undefined ? "Unknown / not set" : String(value); list.append(dt, dd); }
  root.appendChild(list);
  const requestHeading = document.createElement("h4"); requestHeading.textContent = "Request"; root.appendChild(requestHeading);
  const request = document.createElement("p"); request.textContent = task.request?.request || "No request text available."; root.appendChild(request);
  const details = document.createElement("details"), summary = document.createElement("summary"), raw = document.createElement("pre");
  summary.textContent = "Raw task record"; raw.textContent = JSON.stringify(task, null, 2); details.append(summary, raw); root.appendChild(details);
};
const renderTaskProgress = progress => {
  const root = byId("task-output"); root.replaceChildren();
  const heading = document.createElement("h3"); heading.textContent = "Execution progress"; root.appendChild(heading);
  const summary = document.createElement("p"); summary.textContent = "Attempts: " + progress.attempts.length + " · queued: " + progress.queued_attempts + " · running: " + progress.running_attempts + " · succeeded: " + progress.succeeded_attempts + " · failed: " + progress.failed_attempts + " · events: " + progress.event_count; root.appendChild(summary);
  const table = document.createElement("table"), head = document.createElement("tr");
  for (const label of ["Attempt", "State", "Role", "Harness", "Model", "Started", "Finished"]) { const th = document.createElement("th"); th.textContent = label; head.appendChild(th); }
  const thead = document.createElement("thead"); thead.appendChild(head); table.appendChild(thead); const body = document.createElement("tbody");
  for (const attempt of progress.attempts) { const row = document.createElement("tr"); for (const value of [attempt.id, attempt.status, attempt.role_id, attempt.harness_id, attempt.model_id, attempt.started_at, attempt.finished_at]) { const td = document.createElement("td"); td.textContent = String(value ?? "Unknown"); row.appendChild(td); } body.appendChild(row); }
  table.appendChild(body); root.appendChild(table);
  const details = document.createElement("details"), summaryRaw = document.createElement("summary"), raw = document.createElement("pre"); summaryRaw.textContent = "Full progress snapshot"; raw.textContent = JSON.stringify(progress, null, 2); details.append(summaryRaw, raw); root.appendChild(details);
};
const renderTaskEvents = events => {
  const root = byId("task-output"); root.replaceChildren();
  const heading = document.createElement("h3"); heading.textContent = "Task event timeline"; root.appendChild(heading);
  if (!events.length) { root.append("No events recorded."); return; }
  const table = document.createElement("table"), head = document.createElement("tr");
  for (const label of ["Sequence", "Time", "Event", "Actor", "State change", "Payload"]) { const th = document.createElement("th"); th.textContent = label; head.appendChild(th); }
  const thead = document.createElement("thead"); thead.appendChild(head); table.appendChild(thead); const body = document.createElement("tbody");
  for (const event of events) { const row = document.createElement("tr"), change = [event.from_status, event.to_status].filter(Boolean).join(" → "); for (const value of [event.sequence, event.occurred_at, event.event_type, event.actor, change, JSON.stringify(event.payload || {})]) { const td = document.createElement("td"); td.textContent = String(value ?? ""); row.appendChild(td); } body.appendChild(row); }
  table.appendChild(body); root.appendChild(table);
};
const selectTask = async id => {
  byId("task-id").value = id;
  const data = await command("tasks.get", {task_id: id}); selectedTask = data.task;
  renderTaskDetail(data.task);
  byId("task-prepare").disabled = !["created", "planning"].includes(data.task.status);
  byId("task-cancel").disabled = ["completed", "failed", "cancelled"].includes(data.task.status);
};
byId("tasks-refresh").addEventListener("click", () => guarded(async () => { await refreshTasks(); await refreshOverview(); }));
byId("task-status-filter").addEventListener("change", () => guarded(refreshTasks));
byId("task-submit-form").addEventListener("submit", event => guarded(async () => {
  event.preventDefault();
  const request = byId("task-request").value.trim();
  if (!request) throw new Error("Task request is required.");
  if (!confirm("Create this task? It will be persisted but not dispatched.")) return;
  const data = await command("tasks.submit", {
    request, intended_outcome: byId("task-outcome").value,
    project_id: byId("task-project").value.trim() || null,
    checkout_id: byId("task-checkout").value.trim() || null,
    explicit_requirements: lines("task-requirements"),
    acceptance_criteria: lines("task-criteria"),
    user_constraints: lines("task-constraints"),
    authorization_requirements: lines("task-auth-requirements")
  }, true);
  byId("task-submit-form").reset(); await refreshTasks(); await refreshOverview(); await selectTask(data.task.id);
}));
byId("task-get").addEventListener("click", () => guarded(async () => selectTask(taskId())));
byId("task-progress").addEventListener("click", () => guarded(async () => { const data = await command("tasks.progress", {task_id: taskId(), event_limit: 100}); renderTaskProgress(data.progress); }));
byId("task-events").addEventListener("click", () => guarded(async () => { const data = await command("tasks.events", {task_id: taskId(), after_sequence: 0, limit: 200}); renderTaskEvents(data.events || []); }));
byId("task-results").addEventListener("click", () => guarded(async () => {
  const id = taskId();
  const [results, progress] = await Promise.all([
    command("tasks.results", {task_id: id}),
    command("tasks.progress", {task_id: id, event_limit: 100})
  ]);
  const attempts = progress.progress?.attempts || [];
  const artifacts = await Promise.all(attempts.map(async attempt => ({
    attempt_id: attempt.id,
    artifacts: (await command("tasks.artifacts.list", {task_id: id, attempt_id: attempt.id})).artifacts || []
  })));
  show("task-output", {results: results.results || [], attempts, artifacts});
}));
byId("task-prepare").addEventListener("click", () => guarded(async () => {
  const task = selectedTask || (await command("tasks.get", {task_id: taskId()})).task;
  if (!["created", "planning"].includes(task.status)) throw new Error("Only CREATED or resumable PLANNING tasks can be prepared.");
  if (!confirm("Analyze or resume this task, approve the supplied planning constraints, and queue a verified execution attempt? No harness will be dispatched.")) return;
  const data = await command("tasks.prepare", {
    task_id: task.id, expected_version: task.version,
    task_type: byId("prepare-task-type").value.trim() || null,
    required_capabilities: lines("prepare-capabilities"),
    acceptance_criteria: lines("prepare-criteria")
  }, true);
  selectedTask = data.task; show("task-output", data); await refreshTasks(); await refreshOverview();
}));
byId("task-cancel").addEventListener("click", () => guarded(async () => {
  const task = selectedTask || (await command("tasks.get", {task_id: taskId()})).task;
  if (["completed", "failed", "cancelled"].includes(task.status)) throw new Error("This task is already terminal.");
  const reason = prompt("Audited cancellation reason:");
  if (!reason || !reason.trim()) return;
  if (!confirm("Cancel task " + task.id + " at version " + task.version + "?")) return;
  const data = await command("tasks.cancel", {task_id: task.id, expected_version: task.version, reason: reason.trim()}, true);
  selectedTask = data.task; show("task-output", data.task); await refreshTasks(); await refreshOverview();
}));
const refreshApprovals = async () => {
  const data = await command("tasks.approvals.list", {limit: 200});
  const root = byId("approvals-output");
  root.replaceChildren();
  const approvals = data.approvals || [];
  if (!approvals.length) { root.textContent = "No tasks are waiting for approval."; return; }
  const table = document.createElement("table");
  const head = document.createElement("tr");
  for (const label of ["Task", "Version", "Requirements", "Decision"]) {
    const cell = document.createElement("th"); cell.textContent = label; head.appendChild(cell);
  }
  const thead = document.createElement("thead"); thead.appendChild(head); table.appendChild(thead);
  const body = document.createElement("tbody");
  for (const task of approvals) {
    const row = document.createElement("tr");
    const request = task.request || {};
    const requirements = Array.isArray(request.authorization_requirements) ? request.authorization_requirements : [];
    for (const value of [task.id, task.version, requirements.join(", ")]) {
      const cell = document.createElement("td"); cell.textContent = String(value ?? ""); row.appendChild(cell);
    }
    const actions = document.createElement("td");
    const decide = async approved => {
      const policyReference = prompt("Policy reference for this decision:");
      if (!policyReference) return;
      const fingerprint = prompt("Current policy-context SHA-256 fingerprint:");
      if (!fingerprint || !/^[0-9a-f]{64}$/.test(fingerprint)) throw new Error("A lowercase 64-character SHA-256 fingerprint is required.");
      const requirementText = prompt("Requirements covered/rejected (comma-separated):", requirements.join(", "));
      if (requirementText === null) return;
      const selected = requirementText.split(",").map(value => value.trim()).filter(Boolean);
      const reason = prompt("Decision reason:", "") ?? "";
      if (!confirm((approved ? "Approve" : "Reject") + " task " + task.id + " at version " + task.version + "?")) return;
      const payload = {
        task_id: task.id, expected_version: task.version,
        policy_reference: policyReference,
        policy_context_fingerprint: fingerprint,
        reason
      };
      if (approved) {
        payload.requirements_covered = selected;
        payload.expected_policy_context_fingerprint = fingerprint;
      } else payload.requirements_rejected = selected;
      await command(approved ? "tasks.approve" : "tasks.reject", payload, true);
      await refreshApprovals();
    };
    for (const [label, approved] of [["Approve", true], ["Reject", false]]) {
      const button = document.createElement("button");
      button.textContent = label;
      button.addEventListener("click", () => guarded(() => decide(approved)));
      actions.appendChild(button);
    }
    row.appendChild(actions); body.appendChild(row);
  }
  table.appendChild(body); root.appendChild(table);
};
byId("approvals-refresh").addEventListener("click", () => guarded(async () => { await refreshApprovals(); await refreshOverview(); }));
const renderProjects = projects => {
  const root = byId("projects-list"); root.replaceChildren();
  if (!projects.length) { root.textContent = "No registered projects found."; return; }
  const table = document.createElement("table"), head = document.createElement("tr");
  for (const label of ["Project", "Name", "Inspect"]) { const cell = document.createElement("th"); cell.textContent = label; head.appendChild(cell); }
  const thead = document.createElement("thead"); thead.appendChild(head); table.appendChild(thead);
  const body = document.createElement("tbody");
  for (const project of projects) {
    const id = project.project_id || project.id;
    const row = document.createElement("tr");
    for (const value of [id, project.name || project.display_name || "—"]) { const cell = document.createElement("td"); cell.textContent = String(value ?? ""); row.appendChild(cell); }
    const action = document.createElement("td"), button = document.createElement("button");
    button.type = "button"; button.textContent = "Inspect";
    button.addEventListener("click", () => guarded(async () => {
      const detail = await command("projects.get", {project_id: String(id)});
      const root = byId("projects-output"); root.replaceChildren();
      const title = document.createElement("h3"); title.textContent = String(detail.project.name || detail.project.display_name || id); root.appendChild(title);
      const use = document.createElement("button"); use.type = "button"; use.textContent = "Use project and active checkout for new task";
      use.addEventListener("click", () => { byId("task-project").value = String(id); byId("task-checkout").value = detail.project.active_location_id || ""; byId("task-workspace").scrollIntoView({behavior: "smooth", block: "start"}); });
      root.appendChild(use);
      const raw = document.createElement("pre"); raw.textContent = JSON.stringify(detail.project, null, 2); root.appendChild(raw);
    }));
    action.appendChild(button); row.appendChild(action); body.appendChild(row);
  }
  table.appendChild(body); root.appendChild(table);
};
const refreshProjects = async () => {
  const data = await command("projects.list");
  renderProjects(data.projects || []);
  return data.projects || [];
};
byId("projects-refresh").addEventListener("click", () => guarded(async () => { await refreshProjects(); await refreshOverview(); }));
const renderCapabilities = inventory => {
  const root = byId("capabilities-output"); root.replaceChildren();
  const targets = inventory.targets || [], inspections = inventory.harness_inspections || [];
  const heading = document.createElement("h3"); heading.textContent = "Verified execution targets (" + targets.length + ")"; root.appendChild(heading);
  if (!targets.length) root.append("No harness/model combination is currently verified as available.");
  else {
    const table = document.createElement("table"), head = document.createElement("tr");
    for (const label of ["Harness", "Availability", "Model", "Provider", "Context", "Verified capabilities"]) { const cell = document.createElement("th"); cell.textContent = label; head.appendChild(cell); }
    const thead = document.createElement("thead"); thead.appendChild(head); table.appendChild(thead);
    const body = document.createElement("tbody");
    for (const target of targets) {
      const row = document.createElement("tr");
      const values = [
        target.harness?.descriptor?.identifier,
        target.harness?.availability,
        target.model?.identifier,
        target.model?.provider,
        target.model?.context_window,
        (target.verified_capabilities || []).join(", ")
      ];
      for (const value of values) { const cell = document.createElement("td"); cell.textContent = String(value ?? "Unknown"); row.appendChild(cell); }
      body.appendChild(row);
    }
    table.appendChild(body); root.appendChild(table);
  }
  const status = document.createElement("p"); status.textContent = "Harness inspections: " + inspections.length; root.appendChild(status);
  const diagnostics = inventory.diagnostics || [];
  if (diagnostics.length) {
    const list = document.createElement("ul");
    for (const message of diagnostics) { const item = document.createElement("li"); item.textContent = String(message); list.appendChild(item); }
    root.appendChild(list);
  }
  const raw = document.createElement("details"), summary = document.createElement("summary"), pre = document.createElement("pre");
  summary.textContent = "Full capability evidence"; pre.textContent = JSON.stringify(inventory, null, 2); raw.append(summary, pre); root.appendChild(raw);
};
byId("capabilities-refresh").addEventListener("click", () => guarded(async () => {
  const data = await command("capabilities.discover");
  renderCapabilities(data.inventory);
}));
byId("worker-refresh").addEventListener("click", () => guarded(async () => {
  const workerId = byId("worker-id").value.trim();
  if (!workerId) throw new Error("Enter a worker ID first.");
  const worker = (await command("workers.status", {worker_id: workerId})).worker;
  show("worker-output", worker);
  setMetric("metric-worker", worker.state || worker.status || "Unknown");
}));
const renderEvaluationTable = (root, title, headers, rows) => {
  const heading = document.createElement("h4"); heading.textContent = title; root.appendChild(heading);
  if (!rows.length) { const empty = document.createElement("p"); empty.textContent = "No records."; root.appendChild(empty); return; }
  const table = document.createElement("table"), head = document.createElement("tr");
  for (const label of headers) { const cell = document.createElement("th"); cell.textContent = label; head.appendChild(cell); }
  const thead = document.createElement("thead"); thead.appendChild(head); table.appendChild(thead);
  const body = document.createElement("tbody");
  for (const values of rows) {
    const row = document.createElement("tr");
    for (const value of values) { const cell = document.createElement("td"); cell.textContent = String(value ?? "Unknown"); row.appendChild(cell); }
    body.appendChild(row);
  }
  table.appendChild(body); root.appendChild(table);
};
const renderEvaluationList = experiments => {
  const root = byId("evaluation-list"); root.replaceChildren();
  if (!experiments.length) { root.textContent = "No persisted evaluation experiments found."; return; }
  const table = document.createElement("table"), head = document.createElement("tr");
  for (const label of ["Experiment", "Objective", "Baseline", "Comparisons", "Created", "Inspect"]) { const cell = document.createElement("th"); cell.textContent = label; head.appendChild(cell); }
  const thead = document.createElement("thead"); thead.appendChild(head); table.appendChild(thead);
  const body = document.createElement("tbody");
  for (const experiment of experiments) {
    const row = document.createElement("tr");
    for (const value of [experiment.experiment_id, experiment.objective, experiment.baseline_variant, (experiment.comparison_variants || []).join(", "), experiment.created_at]) {
      const cell = document.createElement("td"); cell.textContent = String(value ?? ""); row.appendChild(cell);
    }
    const action = document.createElement("td"), button = document.createElement("button");
    button.type = "button"; button.textContent = "Inspect";
    button.addEventListener("click", () => guarded(() => selectEvaluationExperiment(experiment.experiment_id)));
    action.appendChild(button); row.appendChild(action); body.appendChild(row);
  }
  table.appendChild(body); root.appendChild(table);
};
const renderEvaluationDetail = data => {
  const root = byId("evaluation-detail"); root.replaceChildren();
  const experiment = data.experiment;
  const heading = document.createElement("h3"); heading.textContent = "Experiment " + experiment.experiment_id; root.appendChild(heading);
  const objective = document.createElement("p"); objective.textContent = experiment.objective; root.appendChild(objective);
  const hypothesis = document.createElement("p"); hypothesis.textContent = "Hypothesis: " + experiment.hypothesis; root.appendChild(hypothesis);
  const meta = document.createElement("p");
  meta.textContent = "Baseline: " + experiment.baseline_variant + " · variants: " + (experiment.comparison_variants || []).join(", ") + " · metric definitions: " + (experiment.metric_names || []).join(", ");
  root.appendChild(meta);
  renderEvaluationTable(root, "Run ledger", ["Run", "Task", "Variant", "State", "Started", "Finished"], (data.runs || []).map(run => [run.run_id, run.task_id, run.variant, run.state, run.started_at, run.finished_at]));
  renderEvaluationTable(root, "Measured samples", ["Run", "Workload", "Dataset", "Variant", "Outcome", "Quality", "Input tokens", "Output tokens", "Duration ms", "Cost USD"], (data.samples || []).map(sample => [sample.run_id, sample.workload_id, sample.dataset_version, sample.variant, sample.outcome, sample.quality_score, sample.input_tokens, sample.output_tokens, sample.duration_ms, sample.estimated_cost_usd]));
  renderEvaluationTable(root, "Paired comparisons", ["Variant", "Paired", "All paired", "Success Δ", "Quality Δ", "Tokens Δ", "Duration Δ", "Cost Δ"], (data.comparisons || []).map(entry => {
    const value = entry.comparison || {};
    return [entry.variant, value.paired_sample_count, value.all_samples_paired, value.task_success_rate_delta, value.quality_score_delta, value.average_tokens_per_run_delta, value.average_duration_per_run_delta, value.average_cost_per_run_delta];
  }));
  const intervalRows = [];
  for (const entry of data.uncertainty || []) for (const interval of entry.report?.intervals || []) {
    intervalRows.push([entry.variant, interval.metric, interval.paired_count, interval.mean_delta, interval.lower_bound, interval.upper_bound, interval.probability_improved, interval.improvement_direction]);
  }
  renderEvaluationTable(root, "Paired bootstrap uncertainty (descriptive, not causal proof)", ["Variant", "Metric", "Paired", "Mean Δ", "Lower", "Upper", "P(improved)", "Direction"], intervalRows);
  renderEvaluationTable(root, "Human quality reviews", ["Review", "Run", "Reviewer", "Score", "Criteria", "Evidence references", "Assessed"], (data.quality_reviews || []).map(item => [item.review_id, item.run_id, item.reviewer_id, item.quality_score, JSON.stringify(item.criteria || []), JSON.stringify(item.evidence_references || []), item.assessed_at]));
  renderEvaluationTable(root, "Evidence-gated decisions", ["Decision", "Variant", "Status", "Paired", "Reasons"], (data.decisions || []).map(item => [item.decision_id, item.comparison_variant, item.status, item.paired_sample_count, (item.reasons || []).join("; ")]));
  renderEvaluationTable(root, "Promotion and rollback audit", ["Promotion", "Variant", "State", "Target fingerprint", "Previous fingerprint", "Rollback reason"], (data.promotions || []).map(item => [item.promotion_id, item.variant, item.state, item.target_fingerprint, item.previous_fingerprint, item.rollback_reason]));
  const details = document.createElement("details"), summary = document.createElement("summary"), raw = document.createElement("pre");
  summary.textContent = "Full persisted evaluation snapshot"; raw.textContent = JSON.stringify(data, null, 2); details.append(summary, raw); root.appendChild(details);
};
const selectEvaluationExperiment = async id => {
  const data = await command("evaluation.experiments.get", {experiment_id: id, limit: 500});
  renderEvaluationDetail(data);
};
const refreshEvaluation = async () => {
  const data = await command("evaluation.experiments.list", {limit: 100});
  renderEvaluationList(data.experiments || []);
};
byId("evaluation-refresh").addEventListener("click", () => guarded(refreshEvaluation));

byId("services").addEventListener("click", () => guarded(async () => { show("service-output", (await command("services.list")).services); await refreshOverview(); }));
byId("environment").addEventListener("click", () => guarded(async () => show("service-output", await command("environment.inspect"))));
byId("events").addEventListener("click", () => guarded(async () => {
  if (selectedOperation) show("detail", await command("operations.events", {operation_id: selectedOperation, after_sequence: 0, limit: 500}));
}));
byId("stream").addEventListener("click", () => guarded(async () => {
  if (!selectedOperation) return;
  const response = await fetch("/v1/operations/" + encodeURIComponent(selectedOperation) + "/events/stream?after_sequence=" + streamCursor, {
    headers: {"Authorization": "Bearer " + bearerToken, "Last-Event-ID": String(streamCursor)}
  });
  if (!response.ok || !response.body) throw new Error("Event stream request failed: HTTP " + response.status);
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let output = "";
  let pending = "";
  show("detail", "Streaming operation events from sequence " + streamCursor + "...");
  while (true) {
    const chunk = await reader.read();
    if (chunk.done) break;
    const decoded = decoder.decode(chunk.value, {stream: true});
    output = (output + decoded).slice(-120000);
    pending += decoded;
    const lines = pending.split("\n");
    pending = lines.pop() || "";
    for (const line of lines) {
      if (line.startsWith("id: ") && /^[0-9]+$/.test(line.slice(4))) {
        streamCursor = Math.max(streamCursor, Number(line.slice(4)));
      }
    }
    show("detail", output);
  }
  output += decoder.decode();
  show("detail", output || "No new events.");
}));
byId("cancel").addEventListener("click", () => guarded(async () => {
  if (!selectedOperation || !confirm("Cancel this queued operation?")) return;
  show("detail", await command("operations.cancel", {operation_id: selectedOperation}, true));
  await refreshOperations();
}));

</script>
</body>
</html>
"""
