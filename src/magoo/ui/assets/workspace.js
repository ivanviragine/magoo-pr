"use strict";

const $ = id => document.getElementById(id);
const nav = [...document.querySelectorAll("nav button")];
const launch = $("launch");
const parameters = new URLSearchParams(location.hash.slice(1));
const incoming = parameters.get("token");
if (incoming) {
  sessionStorage.setItem("magoo-token", incoming);
  history.replaceState(null, "", location.pathname);
}
const token = sessionStorage.getItem("magoo-token") || "";
let config;
const tabStates = new Map();
const tabStorage = "magoo-tab-" + token;
const busyStatuses = new Set(["checking", "starting", "running", "stopping"]);
let activeTab;
let tabKey;
let generation = 0;
let runKey;
let commentRun;
let navigation = 0;
let reportRun;
const commentEdits = new Map();
const reviewBody = $("review-body");
let comments;
let draftRows = [];
let approval;
let previewContext;
let previewSeq = 0;
let preparingPreview = false;
let noticeTimeout;
let pinnedRun = null;
let heldSurface = null;
let latestRuns = [];
let reportSeq = 0;
let mountedRun = 0;

async function api(path, body) {
  const options = {headers: {"X-Magoo-Token": token}};
  if (body !== undefined) {
    options.method = "POST";
    options.headers["Content-Type"] = "application/json";
    options.body = JSON.stringify(body);
  }
  const response = await fetch("/api/" + path, options);
  const content = response.headers.get("Content-Type") || "";
  const result = content.startsWith("application/json") ? await response.json() : await response.text();
  if (!response.ok) throw new Error(result.error || "Magoo did not respond.");
  return result;
}

function notify(message) {
  clearTimeout(noticeTimeout);
  $("notice-text").textContent = message;
  $("notice").hidden = false;
  noticeTimeout = setTimeout(() => { $("notice").hidden = true; }, 9000);
}

$("notice-close").onclick = () => {
  clearTimeout(noticeTimeout);
  $("notice").hidden = true;
};

function renderCheckResult(id, status, title = "", reasons = [], hint = "") {
  const panel = $(id);
  panel.hidden = !status;
  if (!status) return;
  const key = JSON.stringify([status, title, reasons, hint]);
  if (panel.dataset.result === key) return;
  panel.dataset.result = key;
  panel.dataset.state = status;
  panel.querySelector("[data-check-title]").textContent = title;
  const list = panel.querySelector("[data-check-reasons]");
  list.replaceChildren(...reasons.map(reason => part("li", "", reason)));
  list.hidden = !reasons.length;
  const note = panel.querySelector("[data-check-hint]");
  note.textContent = hint;
  note.hidden = !hint;
}

function command(button, action) {
  button.addEventListener("click", async () => {
    button.disabled = true;
    try {
      await action();
    } catch (error) {
      notify(error.message);
    } finally {
      button.disabled = false;
    }
  });
}

function makeButton(label, action, primary = false) {
  const button = document.createElement("button");
  button.type = "button";
  button.textContent = label;
  if (primary) button.classList.add("primary");
  command(button, action);
  return button;
}

let shownSurface = "";

function showSurface(name) {
  const state = tabStates.get(activeTab);
  const preview = name === "preview";
  const form = name === "form" || preview;
  const running = name === "running";
  const reading = name === "report" || name === "comments";
  $("review").hidden = !form && !running;
  $("launch").hidden = !form;
  $("review-requests").hidden = name !== "form";
  $("start").hidden = !preview || state.job.status !== "ready";
  $("report").hidden = name !== "report";
  $("comments").hidden = name !== "comments";
  shownSurface = name;
  renderPlanOutcome(state, name);
  renderExecution(state, name);
  renderBrief(preview ? state.job : null);
  renderReportTabs();
  $("report-popout").hidden = !reading;
  $("rail-findings").hidden = name !== "comments";
  if (!reading) {
    $("report-post").hidden = true;
    $("report-resume").hidden = true;
    $("report-follow-up").hidden = true;
  }
}

function page(name) {
  navigation++;
  const reviewMode = ["review", "report", "comments"].includes(name);
  $("review-workspace").hidden = !reviewMode;
  $("runs").hidden = name !== "runs";
  $("recipes").hidden = name !== "recipes";
  $("lenses").hidden = name !== "lenses";
  if (name === "lenses") showLensLibrary();
  if (name === "recipes" && $("recipe-editor").hidden) showRecipeLibrary();
  if (name === "comments") {
    if (reportRun !== commentRun) $("rail-moved").hidden = true;
    pinnedRun = commentRun;
    heldSurface = "comments";
    showSurface("comments");
    loadFindings(pinnedRun).catch(error => notify(error.message));
    renderToolbar("comments");
  } else if (name === "report") {
    heldSurface = null;
    showSurface("report");
  } else if (name === "review") {
    heldSurface = null;
    pinnedRun = null;
    renderActive();
  }
  const current = reviewMode ? "review" : name;
  for (const button of nav) {
    if (button.dataset.page === current) button.setAttribute("aria-current", "page");
    else button.removeAttribute("aria-current");
  }
}

for (const button of nav) button.addEventListener("click", () => page(button.dataset.page));

async function copy(value) {
  try {
    await navigator.clipboard.writeText(value);
    notify("Copied.");
  } catch {
    const dialog = $("copy-fallback");
    const area = dialog.querySelector("textarea");
    area.value = value;
    dialog.showModal();
    area.focus();
    area.select();
  }
}

$("close-copy").onclick = () => $("copy-fallback").close();

function recipeOptions() {
  const groups = {project: "Committed", user: "Personal", starters: "Built-in", drafts: "Project drafts"};
  const select = $("review-recipe");
  const selected = select.value;
  select.replaceChildren();
  select.add(new Option("Use project default", ""));
  const seen = new Set();
  for (const [key, label] of Object.entries(groups)) {
    const names = config.recipes[key].filter(name => !seen.has(name));
    if (!names.length) continue;
    const group = document.createElement("optgroup");
    group.label = label;
    for (const name of names) {
      seen.add(name);
      group.append(new Option(name, name));
    }
    select.append(group);
  }
  if ([...select.options].some(option => option.value === selected)) select.value = selected;
}

function toolControls() {
  const tool = config.tools.find(item => item.id === $("tool").value);
  $("model-field").hidden = !tool?.takes_model;
  $("model").value = "";
  $("models").replaceChildren(...(tool?.models || []).map(model => new Option(model.id, model.id)));
  effortControls("");
}

function effortControls(preferred = $("effort").value) {
  const tool = config.tools.find(item => item.id === $("tool").value);
  const modelId = $("model").value.trim();
  const model = tool?.models?.find(item => item.id === modelId);
  const efforts = (tool?.effort_requires_model && !modelId)
    ? [] : (model?.efforts ?? tool?.efforts ?? []);
  $("effort").replaceChildren(new Option("Recipe default", ""),
    ...efforts.map(effort => new Option(effort, effort)));
  $("effort").value = efforts.includes(preferred) ? preferred : "";
  $("effort-field").hidden = !efforts.length;
}

$("tool").addEventListener("change", toolControls);
$("model").addEventListener("input", () => effortControls());

const statuses = {
  starting: "Starting review",
  stopping: "Stopping review",
  running: "Review running",
  failed: "Review incomplete",
  partial: "Review partially completed",
  stopped: "Review stopped",
  done: "Review complete",
};

const tabBadges = {
  checking: "Checking", ready: "Ready", refused: "Refused", starting: "Starting",
  running: "Running", stopping: "Stopping", failed: "Incomplete", partial: "Partial",
  stopped: "Stopped",
  done: "Complete", empty: "No changes", changed: "Settings changed", "check-failed": "Check failed",
};

function reviewStatus({job, dirty, request, previewError}) {
  if (request === "preview" || job.status === "checking") return "checking";
  if (previewError) return "check-failed";
  const checkFailed = job.status === "failed" && job.preview && !job.execution;
  if (dirty && (checkFailed || ["ready", "refused", "empty"].includes(job.status))) return "changed";
  return checkFailed ? "check-failed" : job.status;
}

function tabLabel(job) {
  const reference = job.options?.target;
  if (!reference) return "Review " + job.tab;
  return targetLabel(reference, job.options?.kind) + (job.run ? " · Run " + job.run : "");
}

function renderTabs() {
  const tabs = [...tabStates.values()].map(state => {
    const {job} = state;
    const status = reviewStatus(state);
    const phase = status === "running" ? activeExecutionPhase(job.execution) : "";
    return {job, status, phase};
  });
  const key = JSON.stringify([activeTab, tabs.map(({job, phase, status}) => [
    job.tab, tabLabel(job), job.status, job.gate_heading, status, phase, job.delivery?.state,
  ])]);
  if (key === tabKey) return;
  tabKey = key;
  const focused = document.activeElement?.id;
  const strip = $("review-tabs");
  const restoreFocus = strip.contains(document.activeElement);
  strip.replaceChildren();
  for (const {job, phase, status} of tabs) {
    const selected = job.tab === activeTab;
    const label = tabLabel(job);
    const badgeLabel = job.gate_heading ? "Gate failed" : tabBadges[status] || "";
    const wrapper = document.createElement("div");
    wrapper.className = "review-tab";
    wrapper.setAttribute("role", "presentation");
    const button = document.createElement("button");
    button.type = "button";
    button.id = "review-tab-" + job.tab;
    button.title = job.options?.target || label;
    button.setAttribute("role", "tab");
    button.setAttribute("aria-controls", "review-panel");
    button.setAttribute("aria-selected", String(selected));
    const posted = job.delivery?.state === "unconfirmed" ? "Check GitHub"
      : job.delivery?.state === "posted" ? "Posted" : "";
    button.setAttribute("aria-label", [label, badgeLabel, phase, posted, "tab " + job.tab].filter(Boolean).join(", "));
    button.tabIndex = selected ? 0 : -1;
    const title = document.createElement("span");
    title.className = "review-tab-label";
    title.textContent = label;
    const badge = document.createElement("span");
    badge.className = "review-tab-status";
    badge.dataset.state = status;
    badge.textContent = badgeLabel;
    button.append(title, badge);
    if (phase) button.append(part("span", "review-tab-phase", phase));
    if (posted) {
      const mark = document.createElement("span");
      mark.className = "review-tab-status";
      mark.dataset.state = job.delivery.state === "unconfirmed" ? "unconfirmed" : "posted";
      mark.textContent = posted;
      button.append(mark);
    }
    button.onclick = () => activateTab(job.tab);
    const close = makeButton("×", async () => {
      const {tabs} = await api("close-tab", {tab: job.tab});
      generation++;
      syncTabs(tabs);
      if (!$("review-workspace").hidden) $("review-tab-" + activeTab)?.focus();
    });
    close.id = "close-tab-" + job.tab;
    close.className = "close-tab";
    close.setAttribute("aria-label", "Close " + label + ", tab " + job.tab);
    close.hidden = busyStatuses.has(job.status);
    wrapper.append(button, close);
    strip.append(wrapper);
  }
  if (restoreFocus) ($(focused) || $("review-tab-" + activeTab))?.focus({preventScroll: true});
}

function deliveryText(delivery) {
  if (!delivery) return "";
  if (delivery.state === "unconfirmed") return "Check GitHub";
  let when = "";
  if (delivery.at) {
    const date = new Date(delivery.at);
    if (!Number.isNaN(date.getTime())) {
      when = date.toLocaleString(undefined, {
        month: "short", day: "numeric", hour: "numeric", minute: "2-digit",
      });
    }
  }
  return ["Posted", delivery.action, when].filter(Boolean).join(" · ");
}

function targetLabel(target, kind) {
  if (!target) return "";
  if (kind === "branch") return "Branch " + target;
  if (kind === "stash") return "Stash " + target;
  if (kind === "staged") return "Staged changes";
  if (kind === "local") return "Local changes";
  if (/^https?:\/\//.test(target) || /^\d+$/.test(target)) return "PR #" + target.split("/").at(-1);
  return target;
}

function surfaceFor({job, dirty, request, previewError}) {
  if (["starting", "running", "stopping"].includes(job.status)) return "running";
  if (job.run && ["done", "failed", "partial", "stopped"].includes(job.status)) return "report";
  if (!dirty && !previewError && request !== "preview" && job.execution?.seconds === null) return "preview";
  return "form";
}

function renderPlanOutcome(state, surface) {
  const id = "plan-outcome";
  if (!state || (surface !== "form" && surface !== "preview")) {
    renderCheckResult(id, "");
    return;
  }
  const {job, previewError} = state;
  const status = reviewStatus(state);
  if (status === "checking") {
    renderCheckResult(id, "checking", "Checking", [], "Reading the target and checking the recipe.");
  } else if (status === "check-failed") {
    renderCheckResult(id, "failed", "Check failed", [previewError || job.message || "The plan could not be checked."],
      "Address the issue above and select Preview plan to try again.");
  } else if (status === "failed") {
    renderCheckResult(id, "failed", "Review incomplete", job.message ? [job.message] : []);
  } else if (status === "changed") {
    renderCheckResult(id, "changed", "Settings changed", [], "Preview the plan again to check these settings.");
  } else if (status === "ready") {
    renderCheckResult(id, "ready", "Ready to start", [], job.message);
  } else if (status === "refused") {
    renderCheckResult(id, "refused", "Plan refused", job.brief.refusals,
      "Update the recipe or configuration and preview again.");
  } else if (status === "empty") {
    renderCheckResult(id, "empty", "No changes to review", [], "Choose a target with changes to preview a plan.");
  } else {
    renderCheckResult(id, "");
  }
}

function renderBrief(job) {
  const brief = job?.brief;
  const panel = $("brief");
  panel.hidden = !brief;
  if (!brief || panel.dataset.preview === job.preview) return;
  panel.dataset.preview = job.preview;
  renderEstimate(brief.estimate);
  $("brief-access").replaceChildren(...brief.access.map(line => part("p", "", line)));
  $("brief-capacity").replaceChildren(...brief.capacity.map(choice => part("p", "",
    `${choice.candidate} · ${choice.eligible ? "eligible" : "ineligible"} · ${choice.reason}`
  )));
  $("plan").textContent = job.plan;
  $("plan-details").open = false;
}

const reportTabs = [
  ["findings", "Findings"],
  ["review-evidence", "Review evidence"],
  ["draft-comments", "Draft comments"],
];
let reportTab = "findings";

function reportMount() {
  return $("report-host").shadowRoot?.querySelector(".report-mount") || null;
}

// Only the sections this run has get a tab. Draft comments exist for pull requests only.
function availableReportTabs() {
  const mount = reportMount();
  return reportTabs.filter(([id]) => mount?.querySelector(":scope > #" + id));
}

function renderReportTabs() {
  const bar = $("rail-sections");
  const available = availableReportTabs();
  const reading = shownSurface === "report" || shownSurface === "comments";
  bar.hidden = !reading || $("report-host").hidden || !available.length;
  const key = available.map(([id]) => id).join();
  if (bar.dataset.tabs !== key) {
    bar.dataset.tabs = key;
    bar.replaceChildren(...available.map(([id, label]) => {
      const button = document.createElement("button");
      button.type = "button";
      button.id = "report-tab-" + id;
      button.dataset.section = id;
      button.setAttribute("role", "tab");
      button.textContent = label;
      button.onclick = () => selectReportTab(id);
      return button;
    }));
  }
  // The Post to GitHub page is not one of these sections, so nothing is selected there.
  const selected = shownSurface === "report" ? reportTab : null;
  const focusable = available.some(([id]) => id === selected) ? selected : available[0]?.[0];
  for (const button of bar.querySelectorAll("button")) {
    const on = button.dataset.section === selected;
    button.setAttribute("aria-selected", String(on));
    button.tabIndex = button.dataset.section === focusable ? 0 : -1;
  }
}

// Show one section of the mounted report. Called on mount and when a tab is chosen.
function applyReportTab() {
  const mount = reportMount();
  if (!mount) return;
  const available = availableReportTabs();
  if (!available.some(([id]) => id === reportTab)) reportTab = available[0]?.[0] || "findings";
  mount.dataset.tab = reportTab;
  for (const [id, label] of available) {
    const panel = mount.querySelector(":scope > #" + id);
    panel.setAttribute("role", "tabpanel");
    panel.setAttribute("aria-label", label);
    if (id === reportTab) panel.open = true;
  }
  renderReportTabs();
}

function selectReportTab(id) {
  heldSurface = null;
  showSurface("report");
  reportTab = id;
  applyReportTab();
  // Each tab starts at its top. Never scrollIntoView here: it also scrolls the
  // page behind the workspace, which is meant to stay put.
  document.querySelector(".content").scrollTop = 0;
}

$("rail-sections").addEventListener("keydown", event => {
  const buttons = [...$("rail-sections").querySelectorAll("button")];
  const at = buttons.indexOf(event.target.closest("button"));
  const next = {
    ArrowLeft: (at + buttons.length - 1) % buttons.length,
    ArrowRight: (at + 1) % buttons.length,
    Home: 0,
    End: buttons.length - 1,
  }[event.key];
  if (at < 0 || next === undefined) return;
  event.preventDefault();
  buttons[next].focus();
  selectReportTab(buttons[next].dataset.section);
});

function factsFor(runId) {
  const saved = latestRuns.find(run => run.id === runId) || {};
  const job = tabStates.get(activeTab)?.job;
  if (job?.run !== runId) return saved;
  return {
    ...saved,
    ...job,
    recipe: job.options?.recipe || saved.recipe,
    target: job.options?.target || saved.target,
  };
}

function renderToolbar(surface) {
  const job = tabStates.get(activeTab)?.job || {status: "idle"};
  const runId = pinnedRun || job.run;
  const reading = surface === "report" || surface === "comments";
  const facts = reading && runId ? factsFor(runId) : {};
  const target = targetLabel((reading && facts.target) || job.options?.target || "",
    reading ? facts.options?.kind : job.options?.kind);
  if (!target && job.status === "idle") {
    $("rail-title").textContent = "Review a change";
    $("rail-status").textContent = "Choose a target and a recipe.";
    $("rail-recipe").textContent = "";
  } else if (surface === "running") {
    $("rail-title").textContent = target || (statuses[job.status] || "Review");
    $("rail-status").textContent = [statuses[job.status], job.run ? "Run " + job.run : ""]
      .filter(Boolean).join(" · ");
    $("rail-recipe").textContent = "";
  } else if (reading && runId) {
    const status = facts.status || job.status;
    const stateLabel = facts.gate_heading || (status === "done" ? "Complete" : (statuses[status] || ""));
    $("rail-title").textContent = target || ("Run " + runId);
    $("rail-status").textContent = ["Run " + runId, stateLabel, deliveryText(facts.delivery)]
      .filter(Boolean).join(" · ");
    const recipe = facts.recipe || facts.options?.recipe || "";
    $("rail-recipe").textContent = [recipe ? "Recipe " + recipe : "", facts.counts?.headline || ""]
      .filter(Boolean).join(" · ");
    $("report-resume").hidden = !facts.resumable;
    $("report-resume").classList.toggle("primary", !facts.gate_heading);
    $("report-follow-up").hidden = !facts.follow_up;
  } else {
    $("rail-title").textContent = target || "Review a pull request";
    $("rail-status").textContent = "";
    $("rail-recipe").textContent = "";
  }
}

let loadingRun = 0;

function invalidateReportLoad() {
  reportSeq++;
  loadingRun = 0;
}

function invalidateReport(id) {
  if (mountedRun === id) mountedRun = 0;
  if (loadingRun === id) invalidateReportLoad();
}

async function loadFindings(id) {
  if (!id || loadingRun === id) return;
  if (loadingRun) invalidateReportLoad();
  reportRun = id;

  const host = $("report-host");
  const cached = mountedRun === id ? reportMount() : null;
  if (cached) {
    host.hidden = false;
    renderReportTabs();
    $("report-post").hidden = !cached.hasAttribute("data-posting-available");
    return;
  }

  const seq = ++reportSeq;
  loadingRun = id;
  host.hidden = true;
  renderReportTabs();
  $("report-post").hidden = true;
  try {
    const response = await fetch("/api/report-fragment?run=" + id, {
      headers: {"X-Magoo-Token": token},
    });
    const html = await response.text();
    if (seq !== reportSeq) return;
    if (!response.ok) {
      let message = "Magoo did not respond.";
      try { message = JSON.parse(html).error || message; } catch { /* HTML error pages stay generic. */ }
      throw new Error(message);
    }
    const shadow = host.shadowRoot || host.attachShadow({mode: "open"});
    shadow.innerHTML =
      `<link rel="stylesheet" href="/report.css"><link rel="stylesheet" href="/markdown.css">${html}`;
    const mount = shadow.querySelector(".report-mount");
    if (mount) {
      window.mountReport(mount, section => {
        reportTab = section;
        applyReportTab();
      });
    }
    host.hidden = false;
    mountedRun = id;
    reportTab = "findings";
    applyReportTab();
    $("report-post").hidden = !mount?.hasAttribute("data-posting-available");
  } catch (error) {
    if (seq === reportSeq) throw error;
  } finally {
    if (seq === reportSeq) loadingRun = 0;
  }
}

function renderActive() {
  const state = tabStates.get(activeTab);
  if (!state) return;
  const {job, dirty, request, previewError} = state;
  const busy = busyStatuses.has(job.status) || Boolean(request);
  const surface = surfaceFor(state);
  for (const input of launch.querySelectorAll("input, select")) input.disabled = busy;
  $("clear-prior").disabled = busy;
  $("preview").disabled = busy;
  $("start").disabled = busy || dirty || Boolean(previewError) || job.status !== "ready";
  $("preview").classList.toggle("primary", $("start").disabled);
  $("stop").hidden = !["running", "starting"].includes(job.status);
  $("stop").disabled = Boolean(request);
  let shown = surface;
  if (!$("review-workspace").hidden) {
    if (pinnedRun) {
      shown = heldSurface === "comments" && commentRun === pinnedRun ? "comments" : "report";
      showSurface(shown);
      loadFindings(pinnedRun).catch(error => notify(error.message));
    } else {
      heldSurface = null;
      showSurface(surface);
      if (surface === "report") {
        loadFindings(job.run).catch(error => notify(error.message));
      }
    }
  }
  renderToolbar(shown);
}

function targetFields(kind) {
  const local = kind === "local" || kind === "staged";
  const branch = kind === "branch";
  launch.elements.kind.value = kind;
  $("target-reference").hidden = local;
  launch.elements.target.required = !local;
  launch.elements.target.readOnly = local;
  $("target-base").hidden = !branch;
  launch.elements.base.disabled = !branch;
  $("target-label").textContent = branch ? "Branch" : kind === "stash" ? "Stash" : "Pull request";
  launch.elements.target.placeholder = branch ? "feature" : kind === "stash" ? "stash@{0}" : "GitHub PR URL or number";
  if (local) launch.elements.target.value = kind;
}

$("target-kind").addEventListener("change", event => {
  launch.elements.target.value = "";
  launch.elements.base.value = "";
  launch.elements.prior.value = "";
  showPrior();
  targetFields(event.target.value);
});

function restoreOptions(state) {
  const options = state.options;
  launch.elements.target.value = options.target || "";
  launch.elements.base.value = options.base || "";
  targetFields(options.kind || "pr");
  $("review-recipe").value = options.recipe || "";
  $("tool").value = options.tool || "";
  toolControls();
  $("model").value = options.model || "";
  effortControls(options.effort || "");
  $("customize").open = state.customize ?? Boolean(options.tool);
  launch.elements.prior.value = options.prior || "";
  showPrior();
}

function showPrior() {
  const prior = launch.elements.prior.value;
  $("prior-note").hidden = !prior;
  $("prior-text").textContent = prior
    ? `Follow-up to run ${prior}: checks whether its findings still apply.`
    : "";
}

$("clear-prior").onclick = () => {
  launch.elements.prior.value = "";
  showPrior();
  captureOptions();
};

function activateTab(id, showReview = true) {
  const state = tabStates.get(id);
  if (!state) return;
  if (id !== activeTab) {
    const previous = tabStates.get(activeTab);
    if (previous) previous.customize = $("customize").open;
    activeTab = id;
    sessionStorage.setItem(tabStorage, String(id));
    restoreOptions(state);
    $("review-panel").setAttribute("aria-labelledby", "review-tab-" + id);
  }
  if (showReview) page("review");
  renderTabs();
  renderActive();
}

function readJob(job) {
  const state = tabStates.get(job.tab);
  if (state) {
    if (!job.execution || (job.status === "starting" && state.job.status !== "starting")) {
      state.selectedStep = undefined;
    }
    if (job.preview !== state.job.preview && !state.dirty && !state.request) {
      state.previewError = undefined;
      state.options = job.options || {};
      if (job.tab === activeTab) restoreOptions(state);
    }
    state.job = job;
  } else {
    tabStates.set(job.tab, {job, options: job.options || {}, dirty: false});
  }
}

function syncTabs(jobs) {
  const ids = new Set(jobs.map(job => job.tab));
  const order = [...tabStates.keys()];
  const previousIndex = order.indexOf(activeTab);
  for (const id of order) {
    if (!ids.has(id)) tabStates.delete(id);
  }
  for (const job of jobs) readJob(job);
  const selected = ids.has(activeTab) ? activeTab
    : jobs[Math.min(Math.max(previousIndex, 0), jobs.length - 1)]?.tab;
  const preferred = activeTab === undefined ? Number(sessionStorage.getItem(tabStorage)) : selected;
  activateTab(ids.has(preferred) ? preferred : selected, false);
}

function captureOptions() {
  const state = tabStates.get(activeTab);
  if (!state) return;
  state.options = Object.fromEntries(
    ["kind", "base", "target", "recipe", "tool", "model", "effort", "prior"]
      .map(name => [name, launch.elements[name].value])
  );
  state.dirty = true;
  state.previewError = undefined;
  renderTabs();
  renderActive();
}

launch.addEventListener("input", captureOptions);
launch.addEventListener("change", captureOptions);

$("review-tabs").addEventListener("keydown", event => {
  if (event.target.getAttribute("role") !== "tab") return;
  const ids = [...tabStates.keys()];
  const index = ids.indexOf(activeTab);
  const next = {
    ArrowLeft: (index + ids.length - 1) % ids.length,
    ArrowRight: (index + 1) % ids.length,
    Home: 0,
    End: ids.length - 1,
  }[event.key];
  if (next === undefined) return;
  event.preventDefault();
  activateTab(ids[next]);
  $("review-tab-" + activeTab).focus();
});

async function newReviewTab() {
  const job = await api("new-tab", {});
  generation++;
  readJob(job);
  activateTab(job.tab);
  launch.elements.target.focus();
}

command($("new-tab"), newReviewTab);

async function useRequestedPR(url) {
  const state = tabStates.get(activeTab);
  if (state?.job.status !== "idle" || state.dirty || state.request) await newReviewTab();
  targetFields("pr");
  launch.elements.target.value = url;
  captureOptions();
  launch.elements.target.focus();
}

function renderReviewRequestGroup(label, requests) {
  const group = document.createDocumentFragment();
  const heading = document.createElement("h4");
  heading.textContent = label;
  const list = document.createElement("ul");
  list.className = "request-group";
  for (const request of requests) {
    const row = document.createElement("li");
    const detail = document.createElement("div");
    detail.className = "request-detail";
    const link = document.createElement("a");
    link.textContent = `#${request.number} ${request.title}`;
    link.href = request.url;
    link.target = "_blank";
    link.rel = "noopener noreferrer";
    detail.append(link);
    if (request.teams.length) {
      const teams = document.createElement("p");
      teams.className = "muted";
      teams.textContent = request.teams.map(team => "@" + team).join(", ");
      detail.append(teams);
    }
    const use = makeButton("Use PR", () => useRequestedPR(request.url));
    use.setAttribute("aria-label", `Use PR #${request.number} from ${request.repository}`);
    const light = makeButton("Skill review", () => askMagoo.open({pr: request.url}));
    light.setAttribute("aria-label", `Skill review #${request.number} from ${request.repository}`);
    row.append(detail, part("div", "actions", use, light));
    list.append(row);
  }
  group.append(heading, list);
  return group;
}

function renderReviewRequests(requests) {
  const repos = new Map();
  for (const request of requests) {
    if (!repos.has(request.repository)) repos.set(request.repository, []);
    repos.get(request.repository).push(request);
  }
  const groups = document.createDocumentFragment();
  for (const [repository, rows] of repos) {
    const section = document.createElement("section");
    section.className = "request-repo";
    const name = document.createElement("h3");
    name.textContent = repository;
    section.append(name);
    const direct = rows.filter(row => row.direct);
    const teams = rows.filter(row => !row.direct);
    if (direct.length) section.append(renderReviewRequestGroup("Requested directly", direct));
    if (teams.length) section.append(renderReviewRequestGroup("Requested via teams", teams));
    groups.append(section);
  }
  $("review-requests-list").replaceChildren(groups);
}

async function loadReviewRequests() {
  const refresh = $("refresh-review-requests");
  const status = $("review-requests-status");
  const warning = $("review-requests-warning");
  if (refresh.disabled) return;
  refresh.disabled = true;
  status.textContent = "Loading GitHub review requests…";
  warning.hidden = true;
  try {
    const {login, requests, warnings} = await api("review-requests");
    renderReviewRequests(requests);
    const count = requests.length;
    status.textContent = count
      ? `${count} open ${count === 1 ? "PR" : "PRs"} for @${login}`
      : `No open review requests found for @${login}.`;
    warning.textContent = warnings.join(" ");
    warning.hidden = !warnings.length;
  } catch (error) {
    renderReviewRequests([]);
    status.textContent = error.message;
  } finally {
    refresh.disabled = false;
  }
}

$("refresh-review-requests").addEventListener("click", loadReviewRequests);

async function tabAction(action, body = {}) {
  const id = activeTab;
  const state = tabStates.get(id);
  if (!state || state.request) return;
  if (action === "preview") state.previewError = undefined;
  state.request = action;
  renderTabs();
  renderActive();
  try {
    const result = await api(action, {tab: id, ...body});
    generation++;
    if (tabStates.has(id)) {
      readJob(result);
      if (action === "preview") state.dirty = false;
    }
  } catch (error) {
    if (action === "preview") state.previewError = error.message;
    else notify(error.message);
  } finally {
    state.request = undefined;
    renderTabs();
    renderActive();
  }
}

launch.addEventListener("submit", event => {
  event.preventDefault();
  if ($("preview").disabled) return;
  const options = Object.fromEntries(new FormData(launch));
  options.prior = options.prior ? Number(options.prior) : null;
  tabAction("preview", options);
});

$("start").onclick = () => {
  const state = tabStates.get(activeTab);
  if (state?.job.status === "ready" && !state.dirty && !state.previewError) {
    tabAction("start", {preview: state.job.preview});
  }
};

$("stop").onclick = () => tabAction("stop");

async function readReport(id) {
  pinnedRun = id;
  heldSurface = null;
  $("review-workspace").hidden = false;
  $("runs").hidden = true;
  $("recipes").hidden = true;
  for (const button of nav) {
    if (button.dataset.page === "review") button.setAttribute("aria-current", "page");
    else button.removeAttribute("aria-current");
  }
  showSurface("report");
  $("report-post").classList.add("primary");
  $("report-follow-up").classList.remove("primary");
  $("rail-moved").hidden = true;
  await loadFindings(id);
  renderToolbar("report");
  const status = await prStatus(id);
  if (pinnedRun !== id || reportRun !== id || !status?.moved) return;
  $("rail-moved").hidden = false;
  $("rail-moved").textContent = movedText(status);
  $("report-follow-up").classList.add("primary");
  $("report-post").classList.remove("primary");
}

async function prStatus(id) {
  try {
    return await api("pr-status?run=" + id);
  } catch {
    // Without GitHub access the follow-up action stays available; posting rechecks anyway.
    return null;
  }
}

function movedText(status) {
  return status.head_moved
    ? `The PR has new commits since this review (reviewed ${status.reviewed_head.slice(0, 10)}, ` +
      `now ${status.current_head.slice(0, 10)}).`
    : "The PR's base changed since this review.";
}

function reusableTab(id) {
  // Prefer the tab already showing this run, then an unused tab, over opening another.
  const states = [...tabStates.values()].filter(state => !state.request);
  return states.find(state => state.job.run === id && !busyStatuses.has(state.job.status))
    || states.find(state => state.job.status === "idle" && !state.dirty);
}

async function resumeRun(id) {
  const reusable = reusableTab(id);
  const job = await api("resume", reusable ? {run: id, tab: reusable.job.tab} : {run: id});
  invalidateReport(id);
  generation++;
  readJob(job);
  activateTab(job.tab);
}

async function followUp(id) {
  let state = reusableTab(id);
  if (!state) {
    const created = await api("new-tab", {});
    generation++;
    readJob(created);
    state = tabStates.get(created.tab);
  }
  // The follow-up replaces this tab's settings with the reviewed run's.
  state.dirty = false;
  const job = await api("follow-up", {tab: state.job.tab, run: id});
  generation++;
  readJob(job);
  activateTab(job.tab);
}

function viewedRun() {
  return pinnedRun || reportRun;
}

command($("report-popout"), async () => {
  const {url} = await api("open-report", {run: viewedRun()});
  const link = document.createElement("a");
  link.href = url;
  link.target = "_blank";
  link.rel = "noopener noreferrer";
  document.body.append(link);
  link.click();
  link.remove();
});

command($("report-post"), () => openComments(viewedRun()));
command($("report-resume"), () => resumeRun(viewedRun()));
command($("report-follow-up"), () => followUp(viewedRun()));
command($("rail-findings"), () => selectReportTab("findings"));
command($("pr-moved-follow-up"), () => followUp(commentRun));

$("report-host").addEventListener("magoo-report-post-available", event => {
  if (event.detail?.run !== viewedRun()) return;
  $("report-post").hidden = false;
});
$("report-host").addEventListener("magoo-preview-finding", async event => {
  const message = event.detail;
  if ($("report-post").hidden || !message || message.run !== viewedRun() ||
      typeof message.id !== "string") return;
  try {
    const rows = await openComments(message.run);
    const draft = rows?.find(row => row.id === message.id);
    if (!draft) return;
    $("comment-drafts").open = true;
    draft.disclosure.open = true;
    draft.post.focus();
    await previewPost({[draft.id]: draft.editor.value});
  } catch (error) {
    notify(error.message);
  }
});

function runActions(run, resume = () => resumeRun(run.id)) {
  const completed = run.status === "done";
  const allowPost = completed && run.target.startsWith("pr:");
  const gateFailed = Boolean(run.gate_heading);
  const buttons = [makeButton(completed ? "Read report" : "Inspect run",
    () => readReport(run.id), gateFailed || (completed && !allowPost))];
  if (allowPost) {
    buttons.push(makeButton("Post to GitHub", () => openComments(run.id), true));
    const followUpButton = makeButton("Follow-up review", () => followUp(run.id));
    followUpButton.title = "Review the PR's current head and check whether these findings still apply.";
    buttons.push(followUpButton);
  }
  if (run.resumable) buttons.push(makeButton("Resume review", resume, !gateFailed));
  return buttons;
}

function showRuns(runs) {
  latestRuns = runs;
  const key = JSON.stringify(runs);
  if (key === runKey) return;
  runKey = key;
  if (window.askMagoo) askMagoo.refresh();
  const container = $("run-list");
  container.replaceChildren();
  if (!runs.length) container.textContent = "No saved runs for this repository.";
  for (const run of runs) {
    const row = document.createElement("div");
    row.className = "run-row";
    const info = document.createElement("div");
    const heading = document.createElement("strong");
    heading.textContent = `Run ${run.id} · ${run.target || "Target unavailable"}`;
    const detail = document.createElement("p");
    detail.className = "muted";
    const stateLabel = run.gate_heading || (run.status === "done" ? "Complete" : (statuses[run.status] || run.status));
    detail.textContent = [run.recipe, stateLabel, deliveryText(run.delivery)].filter(Boolean).join(" · ");
    if (run.resume_command && !run.resumable) {
      const command = document.createElement("code");
      command.textContent = run.resume_command;
      detail.append(" · Resume with ", command);
    }
    info.append(heading, detail);
    const actions = document.createElement("div");
    actions.className = "actions";
    actions.append(...runActions(run), makeButton("Ask Magoo", () => askMagoo.open({run: run.id})));
    row.append(info, actions);
    container.append(row);
  }
}

let polling = false;
async function poll() {
  if (polling) return;
  polling = true;
  const requestGeneration = generation;
  try {
    const {tabs, runs} = await api("status");
    if (requestGeneration === generation) syncTabs(tabs);
    showRuns(runs);
  } catch (error) {
    notify(error.message);
  } finally {
    polling = false;
  }
}

function keptSelection() {
  const bodies = {};
  const replies = {};
  for (const row of draftRows) {
    if (!row.keep.checked) continue;
    if (row.replyTarget) {
      replies[row.id] = {thread_id: row.replyTarget.thread_id, body: row.editor.value};
    } else {
      bodies[row.id] = row.editor.value;
    }
  }
  return {bodies, replies};
}

function keptBodies() {
  return Object.fromEntries(draftRows.filter(row => row.keep.checked)
    .map(row => [row.id, row.editor.value]));
}

function syncRowPlacement(row) {
  if (row.replyTarget) {
    row.placement.textContent =
      `Reply on existing thread (${row.replyTarget.state}) · ${row.replyTarget.location}`;
    row.post.textContent = "Post reply";
  } else {
    row.placement.textContent = row.defaultPlacement;
    row.post.textContent = "Post to GitHub";
  }
}

function updateCommentCount() {
  const p2Rows = draftRows.filter(row => row.priority === "P2");
  const p2Toggle = $("include-p2");
  $("comment-batch-options").hidden = !p2Rows.length;
  if (p2Rows.length) {
    const checkedP2 = p2Rows.filter(row => row.keep.checked).length;
    p2Toggle.checked = checkedP2 === p2Rows.length;
    p2Toggle.indeterminate = checkedP2 > 0 && checkedP2 < p2Rows.length;
  } else {
    p2Toggle.checked = false;
    p2Toggle.indeterminate = false;
  }
  const {bodies, replies} = keptSelection();
  const bodyValues = Object.values(bodies);
  const replyValues = Object.values(replies).map(r => r.body);
  const allValues = [...bodyValues, ...replyValues];
  const count = allValues.length;
  const reviewCount = bodyValues.length;
  const blank = allValues.some(body => !body.trim());
  const cap = comments.cap;
  const event = $("review-event").value || "COMMENT";
  const hasSummary = Boolean(reviewBody.value.trim());
  const allowsEmpty = event === "APPROVE" ||
    (event === "REQUEST_CHANGES" && (reviewCount > 0 || hasSummary));
  const missingRequestChanges = event === "REQUEST_CHANGES" && !reviewCount && !hasSummary;
  const missingComment = event === "COMMENT" && !count;
  $("summary-field").hidden = event !== "APPROVE" || !comments.approval_summary;
  $("include-summary").disabled = preparingPreview || !comments.posting_available;
  $("comment-count").textContent = `${count} selected · ${cap} maximum`;
  $("copy-batch").disabled = !count;
  for (const row of draftRows) {
    row.post.disabled = preparingPreview || !comments.posting_available || !row.editor.value.trim();
  }
  $("preview-post").disabled = preparingPreview || !comments.posting_available ||
    (!count && !allowsEmpty) || missingRequestChanges || count > cap || blank;
  const reason = comments.moved ? "Posting is paused until a follow-up review of the new commits."
    : count > cap ? `Select up to ${cap} comments.`
    : blank ? "Fill in or skip empty comments."
    : missingRequestChanges ? "Add a main review comment or keep a finding as a new draft."
    : missingComment && comments.posting_available
      ? "Keep a finding, or choose Approve to approve without comments."
    : "";
  $("preview-post").title = reason;
  if (!preparingPreview) {
    $("preview-post").textContent = event === "APPROVE" && !count
      ? "Preview approval" : "Preview GitHub review";
  }
  $("comment-count").textContent += reason ? " · " + reason : "";
}

function commentError(message = "") {
  $("comment-error").textContent = message;
  $("comment-error").hidden = !message;
}

function showDelivery() {
  const warning = comments.warning;
  const posted = comments.posted_at;
  const status = $("delivery-status");
  status.hidden = !warning && !posted;
  status.dataset.state = warning ? "warning" : "posted";
  status.textContent = warning || (posted
    ? `Review posted to GitHub · ${new Date(posted).toLocaleString()}`
    : "");
}

function setPRLink(element, label) {
  element.hidden = !comments.url;
  if (comments.url) element.href = comments.url;
  element.textContent = label;
}

async function openComments(id, {force = false, preserveEdits = false} = {}) {
  const request = ++navigation;
  if (!force && commentRun === id && comments) {
    page("comments");
    if (comments.posting_available) showCommentsMoved(id, navigation);
    return draftRows;
  }
  if (commentRun !== undefined && (commentRun !== id || !force || preserveEdits)) {
    commentEdits.set(commentRun, {
      reviewBody: reviewBody.value,
      reviewEvent: $("review-event").value,
      includeSummary: $("include-summary").checked,
      drafts: new Map(draftRows.map(row => [
        row.id, {
          keep: row.keep.checked,
          text: row.editor.value,
          originalBody: row.originalBody,
          priority: row.priority,
          open: row.disclosure.open,
          replyTarget: row.replyTarget,
        },
      ])),
    });
  }
  const result = await api("drafts?run=" + id);
  if (request !== navigation) return;
  if (force && !preserveEdits) commentEdits.delete(id);
  const edits = commentEdits.get(id);
  commentRun = id;
  comments = result;
  draftRows = [];
  reviewBody.value = edits?.reviewBody ?? "";
  const clean = !comments.comments.length;
  // A clean review has nothing to comment on, so approval is the useful default.
  $("review-event").value = edits?.reviewEvent ??
    (clean && comments.posting_available ? "APPROVE" : "COMMENT");
  $("include-summary").checked = edits?.includeSummary ?? true;
  $("summary-preview").open = false;
  // The server renderer escapes raw HTML and filters links from the Markdown.
  $("summary-html").innerHTML = comments.approval_summary?.html || "";
  $("comment-target").textContent =
    `${comments.destination} · Run ${id} · ${comments.head.slice(0, 10)}`;
  $("comment-target").title = comments.head;
  setPRLink($("comment-pr"), "Open pull request ↗");
  commentError();
  showDelivery();
  $("pr-moved").hidden = true;
  $("comment-drafts").open = true;
  const container = $("comment-list");
  container.replaceChildren();
  if (clean) {
    container.textContent = comments.posting_available
      ? "No open findings. Approve the pull request with Magoo's review summary, " +
        "your own main comment, or both."
      : "No open findings to post.";
  }
  if (!comments.posting_available) {
    const reason = document.createElement("p");
    reason.textContent = comments.posting_reason || "Review the PR against its current base to post.";
    container.append(reason);
  }
  for (const [index, item] of comments.comments.entries()) {
    const article = document.createElement("article");
    article.className = "draft";
    const header = document.createElement("div");
    header.className = "draft-heading";
    const keep = document.createElement("input");
    keep.type = "checkbox";
    const edited = edits?.drafts.get(item.id);
    const priorityChanged = Boolean(edited && edited.priority && edited.priority !== item.priority);
    const userEditedText = Boolean(edited && edited.text !== edited.originalBody);
    keep.checked = priorityChanged ? Boolean(item.preselected) : (edited?.keep ?? Boolean(item.preselected));
    keep.addEventListener("change", updateCommentCount);
    const label = document.createElement("label");
    label.className = "keep";
    keep.setAttribute("aria-label", "Keep " + item.id + " in batch");
    label.append(keep, "Keep in batch");
    const disclosure = document.createElement("details");
    disclosure.open = edited?.open ?? index === 0;
    const summary = document.createElement("summary");
    summary.textContent = `${item.priority} ${item.id} · ${item.title}`;
    const editor = document.createElement("textarea");
    editor.setAttribute("aria-label", "Markdown draft " + item.id);
    editor.value = (edited && (!priorityChanged || userEditedText)) ? edited.text : item.body;
    editor.rows = 5;
    editor.spellcheck = false;
    editor.addEventListener("input", updateCommentCount);
    const rendered = document.createElement("div");
    rendered.className = "draft-preview";
    rendered.hidden = true;
    const preview = makeButton("Preview Markdown", async () => {
      disclosure.open = true;
      if (rendered.hidden) {
        const source = editor.value;
        const {html} = await api("render-markdown", {source});
        if (editor.value !== source) return;
        // The server Markdown renderer escapes raw HTML and filters links.
        rendered.innerHTML = html;
        rendered.hidden = false;
        editor.hidden = true;
        preview.textContent = "Edit Markdown";
      } else {
        rendered.hidden = true;
        editor.hidden = false;
        preview.textContent = "Preview Markdown";
        editor.focus();
      }
    });
    const copyButton = makeButton("Copy", () => copy(editor.value));
    copyButton.setAttribute("aria-label", "Copy draft " + item.id);
    const post = document.createElement("button");
    post.type = "button";
    post.textContent = "Post to GitHub";
    post.setAttribute("aria-label", `Post ${item.id} to GitHub`);
    const actions = document.createElement("div");
    actions.className = "actions";
    actions.append(preview, copyButton, post);
    header.append(label, actions);
    const placement = document.createElement("span");
    placement.className = "muted draft-placement";
    placement.textContent = item.placement;
    summary.append(placement);
    const overlapBox = document.createElement("div");
    overlapBox.className = "overlap-list";
    overlapBox.hidden = true;
    const discussPanel = document.createElement("details");
    discussPanel.className = "discuss-panel";
    const discussSummary = document.createElement("summary");
    discussSummary.textContent = "Discuss with challenger";
    const revNote = document.createElement("p");
    revNote.className = "muted";
    revNote.textContent =
      `Inspected revision: ${comments.head.slice(0, 10)} · If the PR changed, start a fresh review.`;
    revNote.title = comments.head;
    const discussControls = document.createElement("div");
    discussControls.className = "discuss-controls";
    const questionInput = document.createElement("input");
    questionInput.type = "text";
    questionInput.placeholder =
      "Ask a focused question (e.g., Does the caller already guard this?)";
    questionInput.setAttribute("aria-label", `Question for ${item.id}`);
    const askBtn = document.createElement("button");
    askBtn.type = "button";
    askBtn.textContent = "Ask challenger";
    const discussResult = document.createElement("div");
    discussResult.className = "discuss-result";
    discussResult.hidden = true;
    discussControls.append(questionInput, askBtn);
    discussPanel.append(discussSummary, revNote, discussControls, discussResult);
    disclosure.append(summary, editor, rendered);
    article.append(disclosure, overlapBox, discussPanel, header);
    container.append(article);
    const row = {
      id: item.id,
      priority: item.priority,
      originalBody: item.body,
      keep,
      editor,
      disclosure,
      post,
      placement,
      defaultPlacement: item.placement,
      overlapBox,
      discussPanel,
      discussResult,
      replyTarget: edited?.replyTarget ?? null,
    };
    syncRowPlacement(row);
    const savedDiscussions = comments.discussions?.[item.id] || [];
    if (savedDiscussions.length) {
      renderRowDiscussion(id, row, savedDiscussions[savedDiscussions.length - 1]);
    }
    askBtn.onclick = async () => {
      askBtn.disabled = true;
      askBtn.textContent = "Checking snapshot…";
      commentError();
      try {
        const disc = await api("discuss", {
          run: id,
          finding_id: item.id,
          question: questionInput.value.trim(),
          current_draft: row.editor.value,
        });
        if (commentRun !== id) return;
        renderRowDiscussion(id, row, disc);
        discussPanel.open = true;
      } catch (error) {
        commentError(error.message);
      } finally {
        askBtn.disabled = false;
        askBtn.textContent = "Ask challenger";
      }
    };
    post.onclick = () => {
      if (row.replyTarget) {
        const currentEvent = $("review-event").value || "COMMENT";
        const replyEvent = (currentEvent === "REQUEST_CHANGES" && !reviewBody.value.trim())
          ? "COMMENT" : currentEvent;
        previewPost({}, replyEvent, {
          [row.id]: {thread_id: row.replyTarget.thread_id, body: row.editor.value},
        });
      } else {
        previewPost({[row.id]: row.editor.value});
      }
    };
    draftRows.push(row);
  }
  updateCommentCount();
  page("comments");
  // page() advances navigation, so later checks compare against the shown page.
  const shown = navigation;
  if (comments.posting_available) showCommentsMoved(id, shown);
  if (comments.posting_available && draftRows.length) {
    loadOverlaps(id, shown);
  }
  return draftRows;
}

async function showCommentsMoved(id, shown) {
  const status = await prStatus(id);
  if (!status?.moved || shown !== navigation || commentRun !== id) return;
  comments.posting_available = false;
  comments.moved = status;
  $("pr-moved-text").textContent = movedText(status) +
    " Posting is paused because comments would point at the reviewed code. " +
    "A follow-up review checks whether each finding still applies.";
  $("pr-moved").hidden = false;
  updateCommentCount();
}

function renderRowDiscussion(runId, row, disc) {
  const box = row.discussResult;
  box.replaceChildren();
  box.hidden = false;
  const out = disc.output || {};
  const heading = document.createElement("p");
  const verdictStrong = document.createElement("strong");
  const prioritySuffix = out.priority ? ` (${out.priority})` : "";
  verdictStrong.textContent = `Verdict: ${out.verdict || "unknown"}${prioritySuffix}`;
  const revSpan = document.createElement("span");
  revSpan.className = "muted";
  const revShort = String(disc.inspected_revision || "").slice(0, 10);
  revSpan.textContent = ` · inspected ${revShort} · discussion ${disc.discussion_id}`;
  revSpan.title = disc.inspected_revision || "";
  heading.append(verdictStrong, revSpan);
  box.append(heading);
  if (disc.question) {
    const qLine = document.createElement("p");
    qLine.className = "muted";
    qLine.textContent = `Question: ${disc.question}`;
    box.append(qLine);
  }
  for (const [label, val] of [
    ["Challenge", out.challenge],
    ["Plausibility", out.plausibility],
    ["Dominance", out.dominance],
    ["Specificity", out.specificity],
    ["Rationale", out.rationale],
  ]) {
    if (!val) continue;
    const line = document.createElement("p");
    line.textContent = `${label}: ${val}`;
    box.append(line);
  }
  for (const ref of out.code_evidence || []) {
    const span = ref.end_line !== ref.start_line
      ? `${ref.start_line}-${ref.end_line}` : String(ref.start_line);
    const evLine = document.createElement("p");
    evLine.className = "muted";
    evLine.textContent = `Evidence: ${ref.path}:${span} — ${ref.excerpt}`;
    box.append(evLine);
  }
  if (!disc.evidence_verified && disc.evidence_errors?.length) {
    const warn = document.createElement("p");
    warn.className = "overlap-note";
    warn.textContent = `Snapshot evidence check failed: ${disc.evidence_errors.join("; ")}`;
    box.append(warn);
  }
  const actions = document.createElement("div");
  actions.className = "actions";
  if (out.proposed_draft) {
    actions.append(makeButton("Accept proposed draft", () => {
      row.editor.value = out.proposed_draft;
      row.disclosure.open = true;
      updateCommentCount();
      notify(`Updated draft text for ${row.id}.`);
    }));
  }
  actions.append(makeButton("Skip for this delivery", () => {
    row.keep.checked = false;
    row.replyTarget = null;
    syncRowPlacement(row);
    if (row.overlaps?.length) renderRowOverlaps(row, row.overlaps);
    updateCommentCount();
  }));
  if (disc.applied) {
    const appliedNote = document.createElement("span");
    appliedNote.className = "muted";
    appliedNote.textContent = "Official revision applied";
    actions.append(appliedNote);
  } else if (disc.proposes_official_change && disc.evidence_verified &&
      disc.current_priority === row.priority) {
    const applyBtn = makeButton("Apply official revision (recheck gate)", async () => {
      const requestToken = navigation;
      applyBtn.disabled = true;
      applyBtn.textContent = "Rechecking final gate…";
      commentError();
      try {
        const rev = await api("apply-revision", {
          run: runId,
          finding_id: row.id,
          discussion_id: disc.discussion_id,
        });
        invalidateReport(runId);
        if (viewedRun() === runId && !$("review-workspace").hidden &&
            (shownSurface === "report" || shownSurface === "comments")) {
          loadFindings(runId).catch(error => notify(error.message));
        }
        notify(`Applied official revision ${rev.revision_id} (${rev.status} · ${rev.priority}).`);
        if (requestToken === navigation && commentRun === runId) {
          await openComments(runId, {force: true, preserveEdits: true});
        }
      } catch (error) {
        if (requestToken === navigation && commentRun === runId) {
          commentError(error.message);
          applyBtn.disabled = false;
          applyBtn.textContent = "Apply official revision (recheck gate)";
        } else {
          notify(error.message);
        }
      }
    }, true);
    actions.append(applyBtn);
  }
  box.append(actions);
}

function renderRowOverlaps(row, entries) {
  row.overlaps = entries;
  row.overlapBox.replaceChildren();
  row.overlapBox.hidden = !entries.length;
  for (const overlap of entries) {
    const card = document.createElement("div");
    card.className = "overlap-card";
    const isSelected = row.replyTarget?.thread_id === overlap.thread_id;
    card.dataset.selected = String(isSelected);
    const meta = document.createElement("div");
    meta.className = "overlap-meta";
    const left = document.createElement("div");
    const badge = document.createElement("span");
    badge.className = "overlap-state";
    badge.textContent = overlap.state;
    const loc = document.createElement("code");
    loc.textContent = " " + overlap.location;
    left.append(badge, loc);
    if (typeof overlap.url === "string" && overlap.url.startsWith("https://")) {
      const link = document.createElement("a");
      link.href = overlap.url;
      link.target = "_blank";
      link.rel = "noopener noreferrer";
      link.textContent = " Open thread ↗";
      left.append(link);
    }
    const right = document.createElement("div");
    right.className = "actions";
    const replyBtn = makeButton(
      isSelected ? "Use new draft instead" : "Reply on this thread",
      () => {
        if (row.replyTarget?.thread_id === overlap.thread_id) {
          row.replyTarget = null;
        } else {
          row.replyTarget = {
            thread_id: overlap.thread_id,
            url: overlap.url,
            state: overlap.state,
            location: overlap.location,
          };
          row.keep.checked = true;
        }
        syncRowPlacement(row);
        renderRowOverlaps(row, entries);
        updateCommentCount();
      },
      isSelected,
    );
    const skipBtn = makeButton("Skip draft", () => {
      row.replyTarget = null;
      row.keep.checked = false;
      syncRowPlacement(row);
      renderRowOverlaps(row, entries);
      updateCommentCount();
    });
    right.append(replyBtn, skipBtn);
    meta.append(left, right);
    const reason = document.createElement("p");
    reason.textContent = `Likely match: ${overlap.reason}`;
    card.append(meta, reason);
    if (overlap.context_note) {
      const note = document.createElement("p");
      note.className = "overlap-note";
      note.textContent = overlap.context_note;
      card.append(note);
    }
    row.overlapBox.append(card);
  }
}

async function loadOverlaps(runId, requestToken) {
  try {
    const result = await api("overlaps?run=" + runId);
    if (requestToken !== navigation || commentRun !== runId) return;
    const byId = result.overlaps || {};
    for (const row of draftRows) {
      const entries = byId[row.id] || [];
      if (entries.length) renderRowOverlaps(row, entries);
    }
  } catch (_error) {
    // Non-fatal: users can still review and post drafts normally.
  }
}

$("include-p2").addEventListener("change", () => {
  const checked = $("include-p2").checked;
  for (const row of draftRows) {
    if (row.priority === "P2") row.keep.checked = checked;
  }
  updateCommentCount();
});

command($("comment-report"), () => readReport(commentRun));
command($("copy-batch"), () => copy(Object.values(keptBodies()).join("\n\n---\n\n")));

$("comment-form").addEventListener("submit", event => {
  event.preventDefault();
  if (!$("preview-post").disabled) {
    const {bodies, replies} = keptSelection();
    previewPost(bodies, $("review-event").value, replies);
  }
});

reviewBody.addEventListener("input", () => {
  if (comments) updateCommentCount();
});
$("review-event").addEventListener("change", () => {
  if (comments) updateCommentCount();
});

async function previewPost(
  bodies,
  eventChoice = $("review-event").value || "COMMENT",
  replies = {},
) {
  const allValues = [...Object.values(bodies), ...Object.values(replies).map(r => r.body)];
  if (preparingPreview || !comments.posting_available ||
      allValues.some(body => !body.trim())) return;
  const seq = ++previewSeq;
  preparingPreview = true;
  $("preview-post").textContent = "Preparing preview…";
  $("send-review").disabled = true;
  $("confirm-event").disabled = true;
  $("review-event").disabled = true;
  updateCommentCount();
  commentError();
  const run = commentRun;
  const request = navigation;
  const body = reviewBody.value;
  previewContext = {run, bodies, replies, reviewBody: body};
  try {
    const result = await api("preview-post", {
      run,
      bodies,
      replies,
      review_body: body,
      event: eventChoice,
      summary: eventChoice === "APPROVE" && $("include-summary").checked,
    });
    if (request !== navigation || seq !== previewSeq) {
      if (result.approval) await api("cancel-post", {run, approval: result.approval});
      return;
    }
    if (!result.approval) {
      commentError(result.message || "No comments are ready to post.");
      return;
    }
    approval = {
      run,
      token: result.approval,
      bodies,
      replies,
      reviewBody: body,
      event: result.event,
    };
    // The server renderer escapes raw HTML and filters links from the Markdown.
    $("payload").innerHTML = result.html || (result.event === "APPROVE"
      ? "<p class='muted'>Approval only. No inline comments or review body.</p>"
      : "<p class='muted'>No inline comments or review body.</p>");
    $("payload-source").open = false;
    $("payload-source").querySelector("pre").textContent = result.markdown;
    $("confirm-event").value = result.event || "COMMENT";
    setPRLink($("confirm-pr"), comments.destination + " ↗");
    const noun = result.items === 1 ? "item" : "items";
    const actionLabel = result.action_label || "Comment";
    $("confirm-target").textContent =
      `${actionLabel} · ${result.items} ${noun} · reviewed commit ${comments.head} · digest ${result.digest}`;
    $("confirm-error").textContent = (result.warnings || []).join(" ");
    $("send-review").disabled = false;
    if (!$("confirm-post").open) $("confirm-post").showModal();
  } catch (error) {
    if (request === navigation && seq === previewSeq) {
      if ($("confirm-post").open) {
        $("confirm-error").textContent = error.message;
      } else {
        commentError(error.message);
      }
    }
  } finally {
    if (seq === previewSeq) {
      preparingPreview = false;
      $("confirm-event").disabled = false;
      $("review-event").disabled = false;
      updateCommentCount();
    }
  }
}

$("confirm-event").addEventListener("change", async () => {
  if (preparingPreview) return;
  const nextEvent = $("confirm-event").value;
  const previous = approval;
  const context = previous || previewContext;
  if (!context || previous?.event === nextEvent) return;
  const seq = ++previewSeq;
  approval = undefined;
  $("send-review").disabled = true;
  $("confirm-event").disabled = true;
  $("review-event").disabled = true;
  $("confirm-error").textContent = "";
  $("review-event").value = nextEvent;
  if (previous) {
    try {
      await api("cancel-post", {run: previous.run, approval: previous.token});
    } catch (error) {
      notify(error.message);
    }
  }
  if (seq !== previewSeq || !$("confirm-post").open || !previewContext) {
    if (seq === previewSeq) {
      $("confirm-event").disabled = false;
      $("review-event").disabled = false;
    }
    return;
  }
  await previewPost(context.bodies, nextEvent, context.replies || {});
});

command($("copy-preview"), () => copy($("payload-source").querySelector("pre").textContent));
$("cancel-post").onclick = () => $("confirm-post").close();
$("confirm-post").addEventListener("close", () => {
  previewSeq++;
  const batch = approval;
  approval = undefined;
  previewContext = undefined;
  preparingPreview = false;
  $("confirm-event").disabled = false;
  $("review-event").disabled = false;
  if (batch) {
    api("cancel-post", {run: batch.run, approval: batch.token})
      .catch(error => notify(error.message));
  }
});
$("confirm-post").addEventListener("cancel", event => {
  if ($("cancel-post").disabled) event.preventDefault();
});
$("send-review").onclick = async () => {
  if (!approval) return;
  $("send-review").disabled = true;
  $("send-review").textContent = "Posting review…";
  $("cancel-post").disabled = true;
  try {
    const batch = approval;
    approval = undefined;
    const result = await api("post", {run: batch.run, approval: batch.token});
    $("confirm-post").close();
    if (result.posted) {
      for (const row of draftRows) {
        if (batch.bodies[row.id] === row.editor.value ||
            batch.replies?.[row.id]?.body === row.editor.value) {
          row.keep.checked = false;
          row.replyTarget = null;
          syncRowPlacement(row);
          if (row.overlaps?.length) renderRowOverlaps(row, row.overlaps);
        }
      }
      if (reviewBody.value === batch.reviewBody) reviewBody.value = "";
      updateCommentCount();
      comments.posted_at = result.posted_at;
      comments.warning = "";
      showDelivery();
      if (result.audit_error) commentError(result.audit_error);
    } else if (result.status === "unconfirmed") {
      comments.posting_available = false;
      updateCommentCount();
      comments.warning = result.message;
      showDelivery();
    } else {
      commentError(result.message || "No comments were posted.");
    }
  } catch (error) {
    $("confirm-error").textContent = error.message;
  } finally {
    approval = undefined;
    $("send-review").textContent = "Post review to GitHub";
    $("cancel-post").disabled = false;
  }
};

let lensRevision = "";

function showLensError(message) {
  const node = $("lens-error");
  node.hidden = !message;
  node.textContent = message || "";
}

function showLensLibrary() {
  const problems = config.lens_errors || [];
  const banner = $("lens-library-error");
  banner.hidden = !problems.length;
  banner.textContent = problems.join(" ");
  fillLensPicker();
}

function fillLensPicker() {
  const select = $("lens-pick");
  const selected = select.value;
  select.replaceChildren();
  const project = document.createElement("optgroup");
  project.label = "This project";
  const lenses = projectLenses();
  if (!lenses.length) project.append(new Option("No project lenses yet", ""));
  for (const lens of lenses) {
    const label = lens.heading && lens.heading !== lens.id ? lens.heading + " (" + lens.id + ")" : lens.id;
    project.append(new Option(label, lens.id));
  }
  const builtin = document.createElement("optgroup");
  builtin.label = "Built-in";
  for (const lens of config.lenses || []) builtin.append(new Option(lens.label, "builtin:" + lens.id));
  select.append(project, builtin);
  if ([...select.options].some(option => option.value === selected && selected)) select.value = selected;
}

function setLensFields(fields) {
  $("lens-editor").hidden = false;
  $("lens-editor-title").textContent = fields.title;
  $("lens-source").textContent = fields.source;
  $("lens-id").value = fields.id;
  $("lens-id").disabled = !fields.editable || Boolean(fields.revision);
  $("lens-title").value = fields.heading;
  $("lens-title").disabled = !fields.editable;
  $("lens-checklist").value = fields.checklist;
  $("lens-checklist").disabled = !fields.editable;
  $("save-lens").hidden = !fields.editable;
  $("delete-lens").hidden = !fields.canDelete;
  lensRevision = fields.revision || "";
  showLensError("");
}

function openSelectedLens() {
  const value = $("lens-pick").value;
  if (!value) {
    showLensError("Add a lens, or choose one from the list.");
    return;
  }
  if (value.startsWith("builtin:")) {
    const id = value.slice("builtin:".length);
    const lens = (config.lenses || []).find(item => item.id === id);
    setLensFields({
      title: lens.label,
      source: "Built-in lens. Use it as a template to start your own, or replace its checklist on one reviewer seat.",
      id,
      heading: lens.label,
      checklist: lens.instructions,
      editable: false,
      revision: "",
      canDelete: false,
    });
    return;
  }
  const lens = projectLenses().find(item => item.id === value);
  if (!lens) return;
  const path = ".magoo/lenses/" + lens.id + ".yml";
  setLensFields({
    title: lens.heading || lens.id,
    source: lens.source === "draft"
      ? "Draft in this checkout. Reviews started here use it. Commit " + path
        + " to the base branch so the command line and your team use it too."
      : "Committed in this project. Saving writes a draft of " + path + ".",
    id: lens.id,
    heading: lens.heading,
    checklist: lens.instructions,
    editable: true,
    revision: lens.revision,
    canDelete: true,
  });
}

function applyLensCatalog(catalog) {
  config.project_lenses = catalog.lenses || [];
  config.lens_errors = catalog.errors || [];
  refreshCustomAssignments();
  if (!$("lenses").hidden) showLensLibrary();
}

$("open-lens").addEventListener("click", openSelectedLens);

function templateLensId(base) {
  const taken = new Set([...(config.lenses || []).map(item => item.id), ...projectLenses().map(item => item.id)]);
  for (let number = 1; ; number++) {
    const suffix = number === 1 ? "" : "-" + number;
    const id = base.slice(0, 32 - suffix.length) + suffix;
    if (!taken.has(id)) return id;
  }
}

$("template-lens").addEventListener("click", () => {
  const value = $("lens-pick").value;
  if (!value) {
    showLensError("Choose a lens to copy.");
    return;
  }
  const builtin = value.startsWith("builtin:");
  const id = builtin ? value.slice("builtin:".length) : value;
  const lens = builtin
    ? (config.lenses || []).find(item => item.id === id)
    : projectLenses().find(item => item.id === id);
  if (!lens) return;
  const name = builtin ? lens.label : lens.heading || lens.id;
  setLensFields({
    title: "New lens from " + name,
    source: "A copy of " + name + ". Nothing is saved until you save it, and the original stays as it is. "
      + "Every recipe in this project can assign it.",
    id: templateLensId(id + (builtin ? "-project" : "-copy")),
    heading: builtin ? name + " (project)" : name + " (copy)",
    checklist: lens.instructions,
    editable: true,
    revision: "",
    canDelete: false,
  });
  $("lens-id").disabled = false;
  $("lens-id").focus();
});
$("new-lens").addEventListener("click", () => {
  setLensFields({
    title: "New lens",
    source: "Choose a short name such as billing. Every recipe in this project can assign it.",
    id: "",
    heading: "",
    checklist: "",
    editable: true,
    revision: "",
    canDelete: false,
  });
  $("lens-id").disabled = false;
  $("lens-id").focus();
});
$("lens-editor").addEventListener("submit", async event => {
  event.preventDefault();
  if ($("save-lens").hidden) return;
  showLensError("");
  $("save-lens").disabled = true;
  try {
    const id = $("lens-id").value.trim().toLowerCase();
    const catalog = await api("lens", {
      id,
      heading: $("lens-title").value.trim(),
      instructions: $("lens-checklist").value.trim(),
      revision: lensRevision,
    });
    applyLensCatalog(catalog);
    $("lens-pick").value = id;
    openSelectedLens();
    notify("Lens saved.");
  } catch (error) {
    showLensError(error.message);
  } finally {
    $("save-lens").disabled = false;
  }
});
$("delete-lens").addEventListener("click", async () => {
  showLensError("");
  $("delete-lens").disabled = true;
  try {
    const catalog = await api("delete-lens", {
      id: $("lens-id").value.trim().toLowerCase(),
      revision: lensRevision,
    });
    applyLensCatalog(catalog);
    $("lens-editor").hidden = true;
    notify("Lens removed from this checkout.");
  } catch (error) {
    showLensError(error.message);
  } finally {
    $("delete-lens").disabled = false;
  }
});

async function connect() {
  try {
    config = await api("config");
    $("project").textContent = config.project;
    recipeOptions();
    $("tool").replaceChildren(new Option("Use recipe tool, model, and effort", ""),
      ...config.tools.map(tool => new Option(tool.name, tool.id)));
    toolControls();
    $("startup").hidden = true;
    await poll();
    loadReviewRequests();
    setInterval(poll, 1100);
    const run = Number(parameters.get("run"));
    try {
      if (Number.isSafeInteger(run) && run > 0) await readReport(run);
      else if (parameters.get("pr")) await useRequestedPR(parameters.get("pr"));
    } catch (error) {
      if (pinnedRun === run) pinnedRun = null;
      notify(error.message);
    }
  } catch (error) {
    $("startup").hidden = false;
    $("startup").textContent = error.message;
  }
}

connect();
