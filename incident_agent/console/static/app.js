"use strict";

// All server text reaches the page through textContent. Nothing here builds HTML strings.
const REFRESH_MS = 2000;
const REQUEST_TIMEOUT_MS = 10000;
const byId = (id) => document.getElementById(id);

const STATUS = {
  queued: ["Queued", "wait"],
  claimed: ["Starting", "wait"],
  assessing: ["Assessing", "wait"],
  investigating: ["Investigating", "wait"],
  verifying: ["Verifying the diagnosis", "wait"],
  diagnosed: ["Diagnosed", "good"],
  remediation_pending: ["Choosing a remediation", "wait"],
  awaiting_approval: ["Waiting for approval", "wait"],
  remediating: ["Remediating", "wait"],
  closed: ["Closed", "muted"],
  unresolved: ["Unresolved", "bad"],
  no_fault: ["No fault found", "good"],
  budget_stopped: ["Stopped by a budget cap", "bad"],
  provider_failed: ["Failed: model provider error", "bad"],
  planned: ["Planned only (dry run)", "muted"],
  executing: ["Running", "wait"],
  verifying_health: ["Checking health", "wait"],
  succeeded: ["Succeeded", "good"],
  denied: ["Denied", "muted"],
  blocked: ["Blocked by policy", "bad"],
  rolled_back: ["Rolled back", "bad"],
  rollback_failed: ["Rollback failed", "bad"],
  no_action: ["No action", "muted"],
  failed: ["Remediation failed", "bad"],
  supported: ["Supported", "good"],
  contradicted: ["Contradicted", "bad"],
};
// The server refuses to stop anything else. Later states have Approve and Deny.
const STOPPABLE = ["queued", "claimed", "assessing", "investigating", "verifying", "diagnosed", "provider_failed"];
const KINDS = {
  initial_assessment: "Initial assessment",
  progress: "Progress",
  diagnosis: "Diagnosis",
  remediation_status: "Remediation",
};
const CHECKS = {
  supported_verdict: "Supported verdict",
  confidence_and_evidence: "Evidence score",
  allowlist: "Allowlist",
  blast_radius: "Blast radius",
  cooldown: "Cooldown",
  mode: "Policy mode",
};

const state = {
  overview: null,
  detail: null,
  selected: null,
  recent: [],
  olderFeed: [],
  nextBefore: null,
  archive: [],
  nextOffset: null,
  seen: new Map(),
  loaded: false,
  updatedAt: null,
};

function el(tag, options = {}, ...children) {
  const node = document.createElement(tag);
  const { text, className, onclick, focus, ...attributes } = options;
  if (text !== undefined) node.textContent = text;
  if (className) node.className = className;
  if (onclick) node.addEventListener("click", onclick);
  if (focus) node.dataset.focus = focus;
  for (const [name, value] of Object.entries(attributes)) node.setAttribute(name, value);
  node.append(...children.filter(Boolean));
  return node;
}

function label(status) {
  const [text, className] = STATUS[status] || [String(status || "Unknown").replaceAll("_", " "), "muted"];
  return el("span", { text, className });
}

const time = (seconds) => (seconds ? new Date(seconds * 1000).toLocaleTimeString() : "");
const isText = (value) => typeof value === "string" && value !== "";

function elapsed(row) {
  const seconds = Math.max(0, Math.round((row.closed_at || Date.now() / 1000) - row.opened_at));
  const minutes = Math.floor(seconds / 60);
  return minutes >= 60 ? `${Math.floor(minutes / 60)} h ${minutes % 60} min` : `${minutes} min ${seconds % 60} s`;
}

// Replace only rows whose data changed, so focus, scroll, and open sections survive a refresh.
function syncRows(container, rows, emptyText) {
  const wanted = rows.length ? rows : [{ key: "empty", data: emptyText, build: () => el("p", { text: emptyText, className: "muted" }) }];
  const current = new Map([...container.children].map((node) => [node.dataset.key, node]));
  let previous = null;
  for (const row of wanted) {
    const signature = JSON.stringify(row.data);
    let node = current.get(row.key);
    if (!node || node.dataset.signature !== signature) {
      const fresh = row.build();
      fresh.dataset.key = row.key;
      fresh.dataset.signature = signature;
      if (node) replaceKeepingState(node, fresh);
      node = fresh;
    }
    current.delete(row.key);
    const expected = previous ? previous.nextSibling : container.firstChild;
    if (expected !== node) container.insertBefore(node, expected);
    previous = node;
  }
  for (const node of current.values()) removeKeepingFocus(node, container);
}

function replaceKeepingState(node, fresh) {
  const focused = node.contains(document.activeElement) ? document.activeElement.dataset.focus : null;
  const open = new Set([...node.querySelectorAll("details[open]")].map((item) => item.dataset.name));
  for (const item of fresh.querySelectorAll("details")) item.open = open.has(item.dataset.name);
  const hadFocus = node.contains(document.activeElement);
  node.replaceWith(fresh);
  if (!hadFocus) return;
  const target = focused && [...fresh.querySelectorAll("[data-focus]")].find((item) => item.dataset.focus === focused);
  focusOn(target || fresh);
}

function removeKeepingFocus(node, container) {
  const hadFocus = node.contains(document.activeElement);
  node.remove();
  if (hadFocus) focusOn(container.closest("section").querySelector("h2"));
}

function focusOn(node) {
  if (!node.matches("button, a, summary")) node.tabIndex = -1;
  node.focus({ preventScroll: true });
}

function announce(text) {
  byId("announcer").append(el("p", { text }));
  while (byId("announcer").children.length > 5) byId("announcer").firstChild.remove();
}

async function request(path, options = {}) {
  let response;
  try {
    response = await fetch(path, { ...options, signal: AbortSignal.timeout(REQUEST_TIMEOUT_MS) });
  } catch {
    throw new Error("The console did not answer. Check that it is running, then try again.");
  }
  let body = {};
  try {
    body = await response.json();
  } catch {
    body = {};
  }
  if (response.ok) return body;
  const reference = body.reference ? ` (reference ${body.reference})` : "";
  const failure = new Error(`${body.error || `Request failed with status ${response.status}`}${reference}`);
  failure.status = response.status;
  throw failure;
}

function show(id, text) {
  byId(id).hidden = !text;
  byId(id).textContent = text || "";
}

// Every command shows progress, then its success or failure.
async function command(button, progress, path, payload, success) {
  const original = button.textContent;
  button.disabled = true;
  button.textContent = progress;
  show("outcome", "");
  show("failure", "");
  try {
    const body = await request(path, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    show("outcome", typeof success === "function" ? success(body) : success);
  } catch (error) {
    show("failure", `${original} failed. ${error.message}`);
  } finally {
    button.disabled = false;
    button.textContent = original;
    if (button.isConnected && document.activeElement === document.body) button.focus();
  }
  await refresh();
}

function confirmThen(title, text, accept, run) {
  const dialog = byId("confirm");
  byId("confirm-title").textContent = title;
  byId("confirm-text").textContent = text;
  byId("confirm-yes").textContent = accept;
  byId("confirm-yes").onclick = () => { dialog.close(); run(); };
  byId("confirm-no").onclick = () => dialog.close();
  dialog.showModal();
  byId("confirm-no").focus();
}

function definitions(pairs) {
  const list = el("dl");
  for (const [term, value] of pairs) {
    if (value === null || value === undefined || value === "") continue;
    list.append(el("dt", { text: term }), value instanceof Node ? el("dd", {}, value) : el("dd", { text: String(value) }));
  }
  return list;
}

function select(id) {
  state.selected = id;
  refresh();
}

function renderOpenList() {
  const rows = state.overview.open.map((row) => ({
    key: row.id,
    data: [row.status, row.service, row.id === state.selected],
    build: () => el("button", {
      type: "button",
      focus: `open-${row.id}`,
      "aria-pressed": String(row.id === state.selected),
      onclick: () => select(row.id),
    }, el("span", { text: `${row.service}: ` }), label(row.status), el("span", { text: ` (${row.id})`, className: "muted" })),
  }));
  const closed = state.detail && state.detail.investigation.closed_at;
  syncRows(byId("open-list"), rows, closed ? "No open investigation. The one below is closed." : "No open investigation.");
}

// The score with the facts it was computed from, so nobody reads it as a probability.
function evidenceScore(row) {
  if (row.confidence === null || row.confidence === undefined) return null;
  const score = `${Number(row.confidence).toFixed(2)} of 1, not a probability`;
  const known = row.confidence_facts;
  if (!known) return score;
  const listed = (names) => (names && names.length ? names.join(", ") : "none");
  return `${score}. Sources: ${listed(known.sources)}. Cited results that the verifier read: ${known.cited_fetched_by_verifier} of ${known.cited}. Sources that were down: ${listed(known.degraded_sources)}.`;
}

// A closed investigation no longer follows its alert, so its last state is not the current one.
function alertState(row) {
  if (row.alert_state === "resolved") return "resolved";
  return row.closed_at ? "was firing when this investigation closed" : "firing";
}

function renderIncident() {
  const detail = state.detail;
  if (!detail) {
    syncRows(byId("incident"), [], "Nothing has been investigated yet.");
    return;
  }
  const row = detail.investigation;
  const data = { ...row, error: detail.remediator_error, alerts: detail.alerts.length, tokens: detail.budget.input_tokens + detail.budget.output_tokens };
  const build = () => {
    const parts = row.diagnosis_detail || {};
    const names = [...new Set(detail.alerts.map((alert) => alert.alert_name).filter(isText))].join(", ");
    const budget = `${data.tokens.toLocaleString()} of ${detail.budget.token_cap.toLocaleString()} tokens, ${row.provider_attempts || 0} of ${detail.budget.call_cap} model calls. ${detail.budget.cost_cap_note || `Cost ${detail.budget.cost.toFixed(4)} of ${detail.budget.cost_cap}.`}`;
    const time = el("span", { text: elapsed(row) });
    time.dataset.elapsed = "";
    const article = el("article", {}, definitions([
      ["Service", row.status === "no_fault" ? row.service : parts.service || row.service],
      ["Namespace", parts.namespace],
      ["Status", label(row.status)],
      ["Verdict", row.verdict ? label(row.verdict) : "Not reached yet"],
      ["Symptom", parts.symptom || names],
      ["Diagnosis", row.diagnosis || (row.closed_at ? "No diagnosis was reached." : "Not ready yet.")],
      ["Reason", row.outcome_reason || row.provider_error],
      ["Remediator", detail.remediator_error],
      ["Evidence score", row.diagnosis ? evidenceScore(row) : null],
      ["Cited evidence", (row.cited_handles || []).join(", ")],
      ["Alert", `${names || "Unnamed"} (${alertState(row)})`],
      ["Elapsed", time],
      ["Budget", budget],
      ["Investigation", row.id],
    ]));
    const controls = el("div", { className: "choices" }, el("a", { text: "Open trace", href: detail.trace_url, target: "_blank", rel: "noreferrer", focus: "trace" }));
    if (!row.closed_at && STOPPABLE.includes(row.status)) {
      controls.append(el("button", {
        type: "button", text: "Stop investigation", focus: "stop",
        onclick: (event) => {
          const button = event.currentTarget;
          confirmThen("Stop this investigation?", "It ends without a diagnosis and starts no new model calls. Later alerts of this fault do not start it again for 10 minutes. The evidence so far is kept. The fault itself stays.", "Stop investigation",
            () => command(button, "Stopping…", "/api/stop", { investigation_id: row.id }, "The investigation was stopped."));
        },
      }));
    }
    article.append(controls);
    return article;
  };
  syncRows(byId("incident"), [{ key: row.id, data, build }]);
  const clock = byId("incident").querySelector("[data-elapsed]");
  if (clock) clock.textContent = elapsed(row);
}

function checksTable(checks) {
  const body = el("tbody");
  for (const check of checks) {
    const [text, className] = check.passed === true ? ["Pass", "good"] : check.passed === false ? ["Fail", "bad"] : ["Not evaluated", "muted"];
    body.append(el("tr", {}, el("th", { text: CHECKS[check.check_name] || check.check_name, scope: "row" }), el("td", { text, className }), el("td", { text: check.reason })));
  }
  return el("table", {}, el("thead", {}, el("tr", {}, el("th", { text: "Check", scope: "col" }), el("th", { text: "Result", scope: "col" }), el("th", { text: "Reason", scope: "col" }))), body);
}

function actionTitle(action) {
  return `${action.action} on ${action.service}${action.namespace ? ` in ${action.namespace}` : ""}`;
}

function renderApprovals() {
  const rows = state.overview.approvals.map((item) => {
    const { action, investigation } = item;
    const title = actionTitle(action);
    const decide = (button, verb, path) => {
      state.selected = investigation.id;
      return command(button, verb === "Approve" ? "Approving…" : "Denying…", path, { action_id: action.id }, (body) => {
        const status = body.action.status;
        if (status === "executing") return `${title} was approved and is running.`;
        return status === "denied" ? `${title} was denied.` : `${title} did not run: ${body.action.reason || status}.`;
      });
    };
    return {
      key: action.id,
      data: item,
      build: () => el("article", {},
        el("h3", { text: title }),
        definitions([
          ["Target", action.target],
          ["Namespace", action.namespace],
          ["Effect", action.effect],
          ["Diagnosis", investigation.diagnosis],
          ["Evidence score", evidenceScore(investigation)],
          ["Investigation", investigation.id],
        ]),
        el("p", { text: "Cited evidence:" }),
        el("ul", {}, ...item.evidence.map((row) => el("li", { text: `${row.id} (${row.tool_name}): ${facts(row).join("; ")}` }))),
        checksTable(item.policy_checks),
        el("div", { className: "choices" },
          el("button", {
            type: "button", text: "Approve", className: "primary", focus: "approve", "aria-label": `Approve ${title}`,
            onclick: (event) => {
              const button = event.currentTarget;
              confirmThen(`Run ${title}?`, action.effect, `Run ${action.action}`, () => decide(button, "Approve", "/api/approve"));
            },
          }),
          el("button", {
            type: "button", text: "Deny", focus: "deny", "aria-label": `Deny ${title}`,
            onclick: (event) => decide(event.currentTarget, "Deny", "/api/deny"),
          }))),
    };
  });
  syncRows(byId("approvals"), rows, "Nothing is waiting for approval.");
}

function renderActions() {
  const detail = state.detail || { actions: [], policy_checks: [], audit: [] };
  const rows = detail.actions.map((action) => {
    const checks = detail.policy_checks.filter((check) => check.action_id === action.id);
    const stage = checks.some((check) => check.stage === "execution") ? "execution" : "request";
    const shown = checks.filter((check) => check.stage === stage);
    return {
      key: action.id,
      data: [action, shown],
      build: () => el("article", {},
        el("h3", { text: actionTitle(action) }),
        definitions([
          ["Status", label(action.status)],
          ["Decision", action.approval ? `${action.approval.decision === "approve" ? "Approved" : "Denied"} by ${action.approval.actor} at ${time(action.approval.decided_at)}` : null],
          ["Reason", action.reason],
          ["Effect", action.effect],
          ["Checks run", stage === "execution" ? "Again at approval" : "At request"],
        ]),
        checksTable(shown)),
    };
  });
  syncRows(byId("actions"), rows, "No remediation has been evaluated for this investigation.");
}

// Plain facts from the known tool results. Any other shape falls back to its stored summary.
function facts(row) {
  const payload = row.payload || {};
  if (isText(payload.finding)) return [payload.finding];
  if (isText(payload.error)) return [`No data: ${payload.error}`];
  if (Array.isArray(payload.samples)) return payload.samples.map((item) => `${item.metric || "result"} = ${isText(item.value) ? item.value : JSON.stringify(item.value)}`);
  if (Array.isArray(payload.records)) {
    if (!payload.records.length) return ["No matching records."];
    return payload.records.slice(0, 5).map((item) => {
      const text = [item.message, item.detail].filter(isText).join(" ") || JSON.stringify(item);
      return isText(item.commit_sha) ? `${text} (${item.commit_sha})` : text;
    });
  }
  if (Array.isArray(payload.dependencies)) return [`Depends on: ${payload.dependencies.map((item) => item.depends_on).join(", ") || "nothing"}.`];
  if (payload.diff && isText(payload.diff.diff)) return [`${payload.diff.message || payload.sha}: ${payload.diff.diff}`];
  return [row.summary];
}

function renderEvidence() {
  const rows = (state.detail ? state.detail.evidence : []).map((row) => ({
    key: `${state.detail.investigation.id}-${row.id}`,
    data: row.id,
    build: () => {
      const payload = el("details", {}, el("summary", { text: "Full result", focus: `evidence-${row.id}` }), el("pre", { text: JSON.stringify(row.payload, null, 2), tabindex: "0" }));
      payload.dataset.name = row.id;
      const missing = row.payload && row.payload.error;
      return el("article", {},
        el("h3", { text: `${row.id}: ${row.tool_name}` }),
        el("p", { text: time(row.observed_at), className: "muted" }),
        el("ul", missing ? { className: "bad" } : {}, ...facts(row).map((text) => el("li", { text }))),
        payload);
    },
  }));
  syncRows(byId("evidence"), rows, "No evidence has been collected.");
}

// A remediation row names the service it acts on, which can differ from the alerting one.
function feedService(items) {
  const named = items.filter((item) => item.body && item.body.service);
  const source = named.find((item) => !item.body.action) || named[0];
  return source ? source.body.service : "Investigation";
}

function renderFeed() {
  const groups = new Map();
  for (const row of [...state.recent, ...state.olderFeed]) {
    if (!groups.has(row.investigation_id)) groups.set(row.investigation_id, []);
    groups.get(row.investigation_id).push(row);
  }
  const rows = [...groups].map(([id, items]) => ({
    key: id,
    data: items.map((item) => item.id),
    build: () => el("article", {},
      el("h3", { text: `${feedService(items)} (${id})` }),
      el("ul", {}, ...items.map((item) => {
        const body = item.body || {};
        const detail = [body.action && `${body.action} on ${body.service}`, body.diagnosis, body.text, body.reason].filter(isText).join(". ");
        return el("li", {},
          el("span", { text: `${time(item.created_at)} ${KINDS[item.kind] || item.kind}: ` }),
          label(body.status),
          el("span", { text: detail ? `. ${detail}` : "" }));
      }))),
  }));
  syncRows(byId("feed"), rows, "No notifications yet.");
  byId("feed-older").hidden = !state.nextBefore;
}

function renderArchive() {
  const rows = state.archive.map((row) => ({
    key: row.id,
    data: [row.status, row.verdict, row.id === state.selected],
    build: () => el("p", {}, el("button", {
      type: "button", focus: `archive-${row.id}`, "aria-pressed": String(row.id === state.selected),
      onclick: () => { select(row.id); announce(`Showing investigation ${row.id}.`); },
    }, el("span", { text: `${new Date(row.opened_at * 1000).toLocaleString()} ${row.service}: ` }), label(row.status), el("span", { text: ` (${row.id})`, className: "muted" }))),
  }));
  syncRows(byId("archive"), rows, "No investigations are stored.");
  byId("archive-older").hidden = state.nextOffset === null;
}

// Panels that another package adds. Each has its own script, and one that fails leaves the page as it is.
const panels = new Map();
const helpers = { el, syncRows, command, confirmThen, refresh };

function renderExtensions() {
  for (const extension of state.overview.extensions) {
    let panel = panels.get(extension.name);
    if (!panel) {
      panel = createPanel(extension);
      panels.set(extension.name, panel);
    }
    panel.latest = extension;
    renderPanel(panel);
  }
}

function createPanel(extension) {
  const title = `extension-${extension.name}-title`;
  const failure = el("p", { text: "This panel is not available.", className: "bad", hidden: "" });
  const body = el("div");
  byId("extensions").append(el("section", { "aria-labelledby": title }, el("h2", { text: extension.title, id: title }), failure, body));
  const panel = { body, failure, module: null, latest: extension };
  import(extension.module).then(
    (module) => { panel.module = module; renderPanel(panel); },
    (error) => failPanel(panel, error),
  );
  return panel;
}

function failPanel(panel, error) {
  console.error(`The panel ${panel.latest.name} failed.`, error);
  panel.failure.hidden = false;
}

function renderPanel(panel) {
  if (panel.latest.failed) {
    panel.failure.hidden = false;
    return;
  }
  if (!panel.module) return;
  try {
    panel.module.render(panel.body, panel.latest.data, helpers);
    panel.failure.hidden = true;
  } catch (error) {
    failPanel(panel, error);
  }
}

// Say each new approval, failure, and status change once. The first load is not a change.
function announceChanges() {
  const changes = [];
  const note = (key, value, text) => {
    if (state.loaded && state.seen.get(key) !== value) changes.push(text);
    state.seen.set(key, value);
  };
  for (const { action } of state.overview.approvals) note(`approval-${action.id}`, 1, `Approval needed: ${action.action} on ${action.service}.`);
  const rows = new Map(state.overview.open.map((row) => [row.id, row]));
  if (state.detail) rows.set(state.detail.investigation.id, state.detail.investigation);
  for (const row of rows.values()) note(`investigation-${row.id}`, row.status, `${row.service} incident: ${label(row.status).textContent}.`);
  for (const action of state.detail ? state.detail.actions : []) note(`action-${action.id}`, action.status, `${actionTitle(action)}: ${label(action.status).textContent}.`);
  if (changes.length) announce(changes.join(" "));
  state.loaded = true;
}

async function load() {
  const overview = await request("/api/overview");
  const open = overview.open.map((row) => row.id);
  const selected = state.selected || open[0] || (overview.latest && overview.latest.id);
  const [detail, feed] = await Promise.all([
    selected ? request(`/api/investigations/${encodeURIComponent(selected)}`) : null,
    request("/api/feed"),
  ]);
  state.overview = overview;
  state.detail = detail;
  mergeFeed(feed);
  if (byId("archive-details").open) await loadArchive(false);
}

function mergeFeed(feed) {
  // Rows that left the newest page stay visible once older ones were loaded.
  const newest = new Set(feed.notifications.map((row) => row.id));
  if (state.olderFeed.length) {
    state.olderFeed = [...state.recent, ...state.olderFeed].filter((row) => !newest.has(row.id));
  } else {
    state.nextBefore = feed.next_before;
  }
  state.recent = feed.notifications;
}

function render() {
  // A pinned choice stays selected. Without one, the page follows the newest open incident.
  const pinned = state.selected;
  state.selected = state.detail ? state.detail.investigation.id : null;
  renderOpenList();
  renderIncident();
  renderApprovals();
  renderActions();
  renderEvidence();
  renderFeed();
  renderArchive();
  announceChanges();
  renderExtensions();
  if (byId("raw-details").open) {
    const text = JSON.stringify(state.detail, null, 2);
    if (byId("raw").textContent !== text) byId("raw").textContent = text;
  }
  state.selected = pinned;
}

let running = null;
let again = false;

// One refresh at a time. A request made during a refresh runs once after it.
function refresh() {
  if (running) {
    again = true;
    return running;
  }
  running = (async () => {
    do {
      again = false;
      try {
        await load();
        render();
        state.updatedAt = new Date();
        byId("updated").textContent = `Updated ${state.updatedAt.toLocaleTimeString()}`;
        show("stale", "");
      } catch (error) {
        // The selected investigation is gone, so follow the newest one again.
        if (error.status === 404) state.selected = null;
        const last = state.updatedAt ? `Showing data from ${state.updatedAt.toLocaleTimeString()}.` : "No data has loaded.";
        if (byId("stale").hidden) announce("The console data is out of date.");
        show("stale", `This data is out of date. ${last} ${error.message}`);
      }
    } while (again);
  })().finally(() => { running = null; });
  return running;
}

async function loadArchive(more) {
  const offset = more ? state.nextOffset : 0;
  const page = await request(`/api/investigations?offset=${offset}`);
  if (more) {
    const known = new Set(state.archive.map((row) => row.id));
    state.archive = [...state.archive, ...page.investigations.filter((row) => !known.has(row.id))];
    state.nextOffset = page.next_offset;
  } else {
    const fresh = new Set(page.investigations.map((row) => row.id));
    const older = state.archive.filter((row) => !fresh.has(row.id));
    state.archive = [...page.investigations, ...older];
    if (!older.length) state.nextOffset = page.next_offset;
  }
}

async function loadMore(run) {
  try {
    await run();
    render();
  } catch (error) {
    show("failure", `Loading older rows failed. ${error.message}`);
  }
}

byId("feed-older").addEventListener("click", () => loadMore(async () => {
  const page = await request(`/api/feed?before=${state.nextBefore}`);
  state.olderFeed = [...state.olderFeed, ...page.notifications];
  state.nextBefore = page.next_before;
}));
byId("archive-older").addEventListener("click", () => loadMore(() => loadArchive(true)));
byId("archive-details").addEventListener("toggle", refresh);
byId("raw-details").addEventListener("toggle", refresh);

async function poll() {
  await refresh();
  setTimeout(poll, REFRESH_MS);
}
poll();
