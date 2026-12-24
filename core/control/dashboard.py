"""Self-contained, dependency-free local Control dashboard."""

DASHBOARD_HTML = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Frankenstein Control</title>
<style>
:root{color-scheme:dark;font:15px/1.5 system-ui,sans-serif;background:#10151d;color:#e8edf5}
body{margin:0 auto;max-width:1120px;padding:24px}
header,.toolbar,.actions{display:flex;gap:12px;align-items:center;flex-wrap:wrap}
header{justify-content:space-between}h1{font-size:1.5rem;margin:0}h2{font-size:1.1rem}
section{background:#192230;border:1px solid #344255;border-radius:10px;padding:16px;margin:16px 0}
input,select,button{font:inherit;border-radius:6px;border:1px solid #52647b;padding:8px;background:#111a26;color:inherit}
input[type=password]{min-width:min(420px,80vw)}button{cursor:pointer;background:#263b54}
button:disabled{opacity:.5;cursor:wait}.muted{color:#aab7c8}.error{color:#ff9a9a}
pre{white-space:pre-wrap;overflow-wrap:anywhere;background:#0c121a;padding:12px;border-radius:6px;max-height:420px;overflow:auto}
table{width:100%;border-collapse:collapse}th,td{text-align:left;padding:8px;border-bottom:1px solid #344255;vertical-align:top}
td button{padding:4px 8px}.status{font-weight:600}
@media(max-width:650px){body{padding:12px}table{font-size:13px}th:nth-child(3),td:nth-child(3){display:none}}
</style>
</head>
<body>
<header><h1>Frankenstein Control</h1><span class="muted">Local-only operator dashboard</span></header>
<section>
<h2>Connection</h2>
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
<section>
<div class="toolbar"><h2>Operations</h2><select id="state"><option value="">All states</option><option>queued</option><option>running</option><option>succeeded</option><option>failed</option><option>cancelled</option></select><button id="refresh">Refresh</button></div>
<div id="operations" class="muted">Connect to load operations.</div>
</section>
<section>
<h2>Task inspection</h2>
<div class="toolbar">
<label for="task-id">Task ID</label><input id="task-id" type="text" spellcheck="false" placeholder="Paste task identifier">
<button id="task-get">Inspect task</button><button id="task-progress">Progress</button><button id="task-events">Events</button>
</div>
<pre id="task-output" class="muted">Enter a task ID to inspect its authorized task record and history.</pre>
</section>
<section>
<div class="toolbar"><h2>Pending approvals</h2><button id="approvals-refresh">Refresh approval queue</button></div>
<div id="approvals-output" class="muted">Approval queue has not been loaded.</div>
<p class="muted">Approval decisions require trusted Windows process identity, current task version, policy reference, and policy-context fingerprint. The browser cannot choose the approver identity.</p>
</section>
<section>
<div class="toolbar"><h2>Projects</h2><button id="projects-refresh">Refresh projects</button></div>
<pre id="projects-output" class="muted">Project registry has not been loaded.</pre>
</section>
<section>
<h2>Worker status</h2>
<div class="toolbar"><label for="worker-id">Worker ID</label><input id="worker-id" type="text" spellcheck="false" placeholder="Worker identifier"><button id="worker-refresh">Refresh worker status</button></div>
<pre id="worker-output" class="muted">Worker status has not been loaded.</pre>
</section>
<section>
<div class="toolbar"><h2>Managed services</h2><button id="services">Refresh services</button><button id="environment">Environment</button></div>
<pre id="service-output" class="muted">No service data loaded.</pre>
</section>
<section>
<h2>Operation details</h2>
<div class="actions"><button id="events" disabled>Load events</button><button id="stream" disabled>Stream live events</button><button id="cancel" disabled>Cancel queued operation</button></div>
<pre id="detail" class="muted">Select an operation to inspect it.</pre>
</section>
<script>
"use strict";
let bearerToken = "";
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
  await refreshOperations();
  await refreshApprovals();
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
byId("state").addEventListener("change", () => guarded(refreshOperations));
const taskId = () => {
  const value = byId("task-id").value.trim();
  if (!value) throw new Error("Enter a task ID first.");
  return value;
};
byId("task-get").addEventListener("click", () => guarded(async () => show("task-output", await command("tasks.get", {task_id: taskId()}))));
byId("task-progress").addEventListener("click", () => guarded(async () => show("task-output", await command("tasks.progress", {task_id: taskId(), event_limit: 50}))));
byId("task-events").addEventListener("click", () => guarded(async () => show("task-output", await command("tasks.events", {task_id: taskId(), after_sequence: 0, limit: 200}))));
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
byId("approvals-refresh").addEventListener("click", () => guarded(refreshApprovals));
byId("projects-refresh").addEventListener("click", () => guarded(async () => show("projects-output", (await command("projects.list")).projects)));
byId("worker-refresh").addEventListener("click", () => guarded(async () => {
  const workerId = byId("worker-id").value.trim();
  if (!workerId) throw new Error("Enter a worker ID first.");
  show("worker-output", (await command("workers.status", {worker_id: workerId})).worker);
}));
byId("services").addEventListener("click", () => guarded(async () => show("service-output", (await command("services.list")).services)));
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
