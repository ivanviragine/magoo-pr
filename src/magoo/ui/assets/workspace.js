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
let pendingReading;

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
  const choosing = name === "form";
  $("review").hidden = !form && !running;
  $("launch").hidden = !form;
  $("review-requests").hidden = !choosing;
  $("recent-prs").hidden = !choosing || !$("recent-pr-list").childElementCount;
  $("start").hidden = !preview || state.job.status !== "ready";
  $("start-direct").hidden = !$("start").hidden;
  $("report").hidden = name !== "report";
  $("comments").hidden = name !== "comments";
  shownSurface = name;
  setCurrentPage(choosing && isUnused(state) ? "new" : "review");
  renderPlanOutcome(state, name);
  renderScope(form && !state.dirty && !state.previewError && !state.request ? state.job : null);
  renderExecution(state, name);
  renderBrief(preview ? state.job : null);
  renderReportTabs();
  $("report-popout").hidden = !reading;
  $("compact-reading").hidden = name !== "report";
  $("rail-findings").hidden = name !== "comments";
  if (!reading) {
    $("rail-moved").hidden = true;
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
  if (!reviewMode) setCurrentPage(name);
  if (name === "runs" || !$("review-requests").hidden) refreshRunPullRequests();
}

function setCurrentPage(current) {
  if (window.askMagoo) queueMicrotask(askMagoo.refresh);
  for (const button of nav) {
    if (button.dataset.page === current) button.setAttribute("aria-current", "page");
    else button.removeAttribute("aria-current");
  }
}

for (const button of nav) {
  if (button.dataset.page !== "new") button.addEventListener("click", () => page(button.dataset.page));
}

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
  const groups = {project: "Checkout", user: "Personal", starters: "Built-in", drafts: "Project drafts"};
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
  const options = tabStates.get(job.tab)?.options || job.options;
  const reference = options?.target;
  if (!reference) return "Review " + job.tab;
  return targetLabel(reference, options.kind) + (job.run ? " · Run " + job.run : "");
}

function isUnused(state) {
  return state?.job.status === "idle" && !state.dirty && !state.request && !state.previewError;
}

function renderTabs() {
  // New review leads to the unused one, so the list holds only reviews with something in them.
  const tabs = [...tabStates.values()].filter(state => !isUnused(state)).map(state => {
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
  $("reviews-label").hidden = strip.hidden = !tabs.length;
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
    button.title = tabStates.get(job.tab).options.target || label;
    button.className = "review-select";
    button.setAttribute("aria-controls", "review-workspace");
    button.setAttribute("aria-pressed", String(selected));
    const posted = job.delivery?.state === "unconfirmed" ? "Check GitHub"
      : job.delivery?.state === "posted" ? "Posted" : "";
    button.setAttribute("aria-label", [label, badgeLabel, phase, posted, "tab " + job.tab].filter(Boolean).join(", "));
    const title = document.createElement("span");
    title.className = "review-tab-label";
    title.textContent = label;
    const badge = document.createElement("span");
    badge.className = "review-tab-status";
    badge.dataset.state = status;
    badge.textContent = badgeLabel;
    badge.hidden = !badgeLabel;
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
      if (!$("review-workspace").hidden) activeTabButton().focus();
    });
    close.id = "close-tab-" + job.tab;
    close.className = "close-tab";
    close.setAttribute("aria-label", "Close " + label + ", tab " + job.tab);
    close.hidden = busyStatuses.has(job.status);
    wrapper.append(button, close);
    strip.append(wrapper);
  }
  $("review-panel").setAttribute("aria-labelledby", activeTabButton().id);
  const active = $("review-tab-" + activeTab)?.parentElement;
  if (active && strip.scrollWidth > strip.clientWidth) {
    const delta = active.getBoundingClientRect().left - strip.getBoundingClientRect().left;
    if (delta < 0 || delta + active.offsetWidth > strip.clientWidth) strip.scrollLeft += delta;
  }
  if (restoreFocus) ($(focused) || activeTabButton()).focus({preventScroll: true});
}

function activeTabButton() {
  return $("review-tab-" + activeTab) || $("new-tab");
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
  if (!kind && /^(local|branch|stash|pr): /.test(target)) {
    const [type, ...label] = target.split(": ");
    const name = label.join(": ");
    if (type === "local") return name.charAt(0).toUpperCase() + name.slice(1);
    return (type === "pr" ? "PR " : type === "stash" ? "Stash " : "Branch ") + name;
  }
  if (kind === "branch") return "Branch " + target;
  if (kind === "stash") return "Stash " + target;
  if (kind === "staged") return "Staged changes";
  if (kind === "local") return "Local changes";
  const pr = target.trim().match(/^#?0*([1-9]\d*)$|^https:\/\/[^/]+\/[^/]+\/[^/]+\/pull\/(\d+)(?:[/?#]|$)/);
  if (pr) return "PR #" + (pr[1] || pr[2]);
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
      "Address the issue above and try again.");
  } else if (status === "failed") {
    renderCheckResult(id, "failed", "Review incomplete", job.message ? [job.message] : []);
  } else if (status === "changed") {
    renderCheckResult(id, "changed", "Settings changed", [], "Start with these settings or preview the changes.");
  } else if (status === "ready") {
    const historical = ["closed", "merged"].includes(job.scope?.state);
    renderCheckResult(id, historical ? "historical" : "ready",
      historical ? "This pull request was " + job.scope.state : "Ready to start", [], job.message);
  } else if (status === "refused") {
    renderCheckResult(id, "refused", "Plan refused", job.brief.refusals,
      "Update the recipe or configuration and preview again.");
  } else if (status === "empty") {
    renderCheckResult(id, "empty", "No changes to review", [], "Choose a target with changes to preview a plan.");
  } else {
    renderCheckResult(id, "");
  }
}

function renderScope(job) {
  const panel = $("scope");
  const scope = job?.scope;
  panel.hidden = !scope || !["empty", "ready", "refused"].includes(job.status);
  if (panel.hidden || panel.dataset.preview === job.preview) return;
  panel.dataset.preview = job.preview;
  const tags = part("div", "scope-tags");
  if (scope.state) tags.append(part("strong", "pr-" + scope.state, scope.state.toUpperCase()));
  tags.append(part("strong", "", scope.label));
  if (scope.base) tags.append(part("span", "", "Base · " + scope.base));
  panel.replaceChildren(tags);
  if (scope.staged !== undefined) {
    const counts = part("div", "scope-tags");
    for (const key of ["staged", "unstaged", "untracked"]) {
      counts.append(part("span", key, scope[key] + " " + key));
    }
    if (job.options.kind === "staged") counts.append("Only staged changes included");
    panel.append(counts);
  }
  const n = scope.files.length;
  if (n) {
    const files = part("details", "", part("summary", "", n + (n === 1 ? " changed file" : " changed files")));
    const omitted = new Set(scope.omitted);
    if (omitted.size) panel.append(part("strong", "omitted", omitted.size + " omitted from review"));
    files.open = n <= 5;
    files.append(part("ul", "", ...scope.files.map(path =>
      part("li", omitted.has(path) ? "omitted" : "", path + (omitted.has(path) ? " · omitted" : "")))));
    panel.append(files);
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
  ["artifacts", "Artifacts"],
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
  // The composer is outside the saved report sections.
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
  if (window.askMagoo) askMagoo.refresh();
  // Each tab starts at its top. Never scrollIntoView here: it also scrolls the
  // page behind the workspace, which is meant to stay put.
  document.querySelector(".content").scrollTop = 0;
  if (matchMedia("(max-width: 740px)").matches) $("rail-sections").scrollIntoView({block: "start"});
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
  const options = reading ? facts.options || job.options : tabStates.get(activeTab)?.options;
  const target = targetLabel((reading && facts.target) || options?.target || "", options?.kind);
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
    $("rail-recipe").textContent = [recipe ? "Recipe " + recipe : "",
      surface === "comments" ? facts.counts?.headline || "" : ""]
      .filter(Boolean).join(" · ");
    $("report-resume").hidden = !facts.resumable;
    // A resume corrects a rejected report. Other gate failures need a look at the run first.
    $("report-resume").classList.toggle("primary", !facts.gate_heading || facts.report_rejected);
    $("report-follow-up").hidden = !facts.follow_up;
    $("report-follow-up").textContent = followUpLabel(facts);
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

async function decideFinding(id, finding, reopen) {
  const before = reportMount();
  const request = navigation;
  const position = before ? visibleFindings(before).findIndex(row => row.id === "finding-" + finding) : -1;
  await api(reopen ? "reopen" : "resolve", {run: id, finding_id: finding});
  invalidateReport(id);
  if (commentRun === id && shownSurface === "comments") {
    await openComments(id, {force: true, preserveEdits: true});
  } else {
    if (commentRun === id) {
      rememberComments();
      comments = null;
    }
    if (viewedRun() === id && shownSurface === "report") {
      const saved = before === reportMount() && before ? captureReader(before) : null;
      const triage = saved?.tab === "findings" && request === navigation;
      if (triage) saved.history = false;
      await loadFindings(id, saved);
      const mount = reportMount();
      if (triage && mount && viewedRun() === id && shownSurface === "report" && reportTab === "findings") {
        const row = mount.querySelector("#finding-" + CSS.escape(finding));
        const note = mount.querySelector(".manual");
        if (reopen && row && !row.hidden) {
          const summary = row.querySelector("summary");
          if (summary) summary.parentElement.open = true;
          (summary || row).scrollIntoView({block: "center"});
          summary?.focus({preventScroll: true});
        } else if (!reopen && note) {
          const undo = makeButton("Undo", () => decideFinding(id, finding, true));
          note.setAttribute("role", "status");
          undo.textContent = "Undo " + finding;
          undo.setAttribute("aria-label", undo.textContent + " resolution");
          const rows = visibleFindings(mount);
          const next = rows[Math.min(position, rows.length - 1)];
          if (next) {
            const feedback = part("p", "manual", "Resolved " + finding + " · No fix verified ");
            feedback.setAttribute("role", "status");
            feedback.append(undo);
            next.before(feedback);
            focusFinding(next);
            feedback.scrollIntoView({block: "nearest"});
          } else {
            note.append(" ", undo);
            undo.scrollIntoView({block: "center"});
            undo.focus({preventScroll: true});
          }
        }
      }
    }
  }
  await poll();
}

async function loadFindings(id, saved = null) {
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
      if (mount.querySelectorAll(".finding").length > 1) {
        mount.querySelector("#filters")?.append(part("p", "triage-hint", "J next finding · K previous finding"));
      }
      if (mount.querySelector(".overview.complete")) {
        for (const row of mount.querySelectorAll("[data-status='open'], [data-reopen]")) {
          const reopen = row.hasAttribute("data-reopen");
          const finding = row.id.replace(/^finding-/, "");
          row.querySelector(".row-action")?.append(makeButton(reopen ? "Reopen" : "Mark resolved",
            () => decideFinding(id, finding, reopen)));
        }
      }
      window.mountReport(mount, section => {
        reportTab = section;
        applyReportTab();
      });
    }
    host.hidden = false;
    mountedRun = id;
    const reloading = pendingReading?.run === id;
    if (reloading) {
      saved = pendingReading;
      pendingReading = null;
    }
    reportTab = saved?.tab || "findings";
    applyReportTab();
    if (saved && mount) {
      restoreReader(mount, saved);
      // A fresh shadow root may still be waiting for the report styles.
      for (const link of shadow.querySelectorAll("link")) {
        if (reloading && !link.sheet) link.addEventListener("load", () => {
          if (mount.isConnected && reportTab === saved.tab && shownSurface === "report") {
            readingPane().scrollTop = saved.top;
          }
        }, {once: true});
      }
    }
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
  $("start-direct").disabled = busy;
  $("stop").hidden = !["running", "starting"].includes(job.status) && !(job.status === "checking" && job.launching);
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

let choicesRequest = 0;
async function loadTargetChoices(kind, suggest) {
  const request = ++choicesRequest;
  const hint = $("target-hint");
  hint.hidden = true;
  if (kind !== "branch" && kind !== "stash") return;
  try {
    const data = await api("target-choices");
    if (request !== choicesRequest) return;
    $("branches").replaceChildren(...data.branches.map(name => new Option(name, name)));
    $("stashes").replaceChildren(...data.stashes.map(([ref, subject]) => new Option(subject, ref)));
    launch.elements.base.placeholder = "Auto · " + data.base;
    const branch = kind === "branch";
    const value = branch ? data.current : data.stashes[0]?.[0];
    hint.textContent = branch ? "Current branch · " + data.current + "   /   Default base · " + data.base
      : data.stashes.length ? "Search stashes by number or message." : "No stashes in this checkout.";
    hint.hidden = false;
    // Never fill a field that someone is already typing in.
    const typing = document.activeElement === launch.elements.target;
    if (suggest && value && !typing && !launch.elements.target.value && !launch.elements.target.disabled) {
      launch.elements.target.value = value;
      captureOptions();
    }
  } catch {
    if (request !== choicesRequest) return;
    hint.textContent = "Suggestions unavailable. Enter the reference directly.";
    hint.hidden = false;
  }
}

function targetFields(kind, suggest = false) {
  const local = kind === "local" || kind === "staged";
  const branch = kind === "branch";
  launch.elements.kind.value = kind;
  $("target-reference").hidden = local;
  launch.elements.target.required = !local;
  launch.elements.target.readOnly = local;
  $("target-base").hidden = !branch;
  launch.elements.base.disabled = !branch;
  $("target-label").textContent = branch ? "Branch" : kind === "stash" ? "Stash" : "Pull request";
  launch.elements.target.placeholder = branch ? "Search branches" : kind === "stash" ? "Search stashes" : "Number, #123 or GitHub PR URL";
  if (branch || kind === "stash") launch.elements.target.setAttribute("list", branch ? "branches" : "stashes");
  else launch.elements.target.removeAttribute("list");
  loadTargetChoices(kind, suggest);
  if (local) launch.elements.target.value = kind;
}

$("target-kind").addEventListener("change", event => {
  launch.elements.target.value = "";
  launch.elements.base.value = "";
  launch.elements.prior.value = "";
  showPrior();
  targetFields(event.target.value, true);
});

function restoreOptions(state) {
  const options = state.options;
  launch.elements.target.value = options.target || "";
  launch.elements.base.value = options.base || "";
  targetFields(options.kind || (options.target ? "pr" : config.default_kind || "pr"));
  const recipe = $("review-recipe");
  recipe.querySelector("[data-saved]")?.remove();
  if (options.recipe && ![...recipe.options].some(o => o.value === options.recipe)) {
    const saved = new Option(options.recipe + " (saved name)", options.recipe);
    saved.dataset.saved = "";
    recipe.add(saved);
  }
  recipe.value = options.recipe || "";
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
  }
  if (showReview) page("review");
  renderTabs();
  renderActive();
}

function settingsKey(tab) {
  return tabStorage + "-settings-" + tab;
}

function savedSettings(job) {
  if (job.run || busyStatuses.has(job.status)) return;
  try {
    const saved = JSON.parse(sessionStorage.getItem(settingsKey(job.tab)));
    if (saved && JSON.stringify(job.options) === JSON.stringify(saved.original)) return saved.options;
  } catch { /* Ignore malformed session data. */ }
}

function readJob(job) {
  const state = tabStates.get(job.tab);
  if (state) {
    if (!job.execution || (job.status === "starting" && state.job.status !== "starting")) {
      state.selectedStep = undefined;
    }
    if (job.refresh && job.refresh !== state.job.refresh) notify(job.refresh);
    if (job.preview !== state.job.preview && !state.request) {
      sessionStorage.removeItem(settingsKey(job.tab));
      state.dirty = false;
      state.previewError = undefined;
      state.options = job.options || {};
      if (job.tab === activeTab) restoreOptions(state);
    }
    state.job = job;
  } else {
    const saved = savedSettings(job);
    tabStates.set(job.tab, {job, options: saved || job.options || {}, dirty: Boolean(saved)});
  }
}

function syncTabs(jobs) {
  const ids = new Set(jobs.map(job => job.tab));
  const order = [...tabStates.keys()];
  const previousIndex = order.indexOf(activeTab);
  for (const id of order) {
    if (!ids.has(id)) {
      tabStates.delete(id);
      sessionStorage.removeItem(settingsKey(id));
    }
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
  sessionStorage.setItem(settingsKey(activeTab), JSON.stringify({
    options: state.options, original: state.job.options,
  }));
  state.dirty = true;
  state.previewError = undefined;
  renderTabs();
  renderActive();
}

launch.addEventListener("input", captureOptions);
launch.addEventListener("change", captureOptions);

$("review-tabs").addEventListener("keydown", event => {
  if (!event.target.matches(".review-select")) return;
  const ids = [...tabStates.keys()].filter(id => $("review-tab-" + id));
  const index = ids.indexOf(Number(event.target.id.slice("review-tab-".length)));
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
  let tab = [...tabStates.values()].find(isUnused)?.job.tab;
  if (!tab) {
    const job = await api("new-tab", {});
    generation++;
    readJob(job);
    tab = job.tab;
  }
  activateTab(tab);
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

async function tabAction(action, body = {}) {
  const id = activeTab;
  const state = tabStates.get(id);
  if (!state || state.request) return;
  if (action === "preview" || action === "start") state.previewError = undefined;
  state.request = action;
  renderTabs();
  renderActive();
  try {
    const result = await api(action, {tab: id, ...body});
    generation++;
    if (tabStates.has(id)) {
      readJob(result);
      if (action === "preview" || action === "start") {
        state.dirty = false;
        sessionStorage.removeItem(settingsKey(id));
      }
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
  tabAction(event.submitter?.id === "start-direct" ? "start" : "preview", options);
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
  page("report");
  const request = navigation;
  $("report-post").classList.add("primary");
  $("report-follow-up").classList.remove("primary");
  $("rail-moved").hidden = true;
  await loadFindings(id);
  if (request !== navigation) return;
  renderToolbar("report");
  const status = await prStatus(id);
  if (request !== navigation || reportRun !== id || !status?.moved) return;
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
  const states = [...tabStates.values()];
  return states.find(state => !state.request && state.job.run === id && !busyStatuses.has(state.job.status))
    || states.find(isUnused);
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
    if (!draft.post.disabled) draft.post.click();
  } catch (error) {
    notify(error.message);
  }
});

// A pull request review ends in comments. A local one ends in fixes to check.
const followUpLabel = run => run.follow_up === "local" ? "Check my fixes" : "Follow-up review";

function runActions(run, resume = () => resumeRun(run.id)) {
  const completed = run.status === "done";
  const allowPost = completed && run.target.startsWith("pr:");
  const gateFailed = Boolean(run.gate_heading) && !run.report_rejected;
  const buttons = [makeButton(completed ? "Read report" : "Inspect run",
    () => readReport(run.id), gateFailed || (completed && !allowPost))];
  if (allowPost) {
    buttons.push(makeButton("Edit comments", () => openComments(run.id), true));
  }
  if (run.follow_up) {
    const followUpButton = makeButton(followUpLabel(run), () => followUp(run.id));
    followUpButton.title = "Review the current code and check whether these findings still apply.";
    buttons.push(followUpButton);
  }
  if (run.resumable) buttons.push(makeButton("Resume review", resume, !gateFailed));
  return buttons;
}

function showRuns(runs) {
  latestRuns = runs;
  for (const {job} of tabStates.values()) {
    if (!job.run || job.status !== "running") continue;
    const run = runs.find(item => item.id === job.run);
    if (run) run.phase = activeExecutionPhase(job.execution);
  }
  const key = JSON.stringify(runs);
  if (key === runKey) return;
  runKey = key;
  if (window.askMagoo) askMagoo.refresh();
  updateRunLists(runs);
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
    if (!$("runs").hidden || (!$("review-workspace").hidden && !$("review-requests").hidden)) {
      refreshRunPullRequests();
    }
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
    if (!row.included) continue;
    if (row.replyTarget) {
      replies[row.id] = {thread_id: row.replyTarget.thread_id, body: row.editor.value};
    } else {
      bodies[row.id] = row.editor.value;
    }
  }
  return {bodies, replies};
}

function keptBodies() {
  return Object.fromEntries(draftRows.filter(row => row.included)
    .map(row => [row.id, row.editor.value]));
}

function syncRowPlacement(row) {
  if (row.replyTarget) {
    row.placement.textContent =
      `Reply on existing thread (${row.replyTarget.state}) · ${row.replyTarget.location}`;
    row.post.textContent = "Preview reply";
  } else {
    row.placement.textContent = row.defaultPlacement;
    row.post.textContent = "Preview this comment";
  }
  row.post.setAttribute("aria-label", row.post.textContent + " for " + row.id);
}

function previewDraft(row) {
  if (row.replyTarget) {
    return previewPost({}, $("review-event").value, {
      [row.id]: {thread_id: row.replyTarget.thread_id, body: row.editor.value},
    });
  }
  return previewPost({[row.id]: row.editor.value});
}

function updateCommentCount() {
  const p2Rows = draftRows.filter(row => row.priority === "P2");
  const p2Toggle = $("include-p2");
  $("comment-batch-options").hidden = !p2Rows.length;
  if (p2Rows.length) {
    const checkedP2 = p2Rows.filter(row => row.included).length;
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
  const hasBody = Boolean(reviewBody.value.trim());
  const missingRequestChanges = event === "REQUEST_CHANGES" && !reviewCount && !hasBody;
  const missingComment = event === "COMMENT" && !count && !hasBody;
  $("summary-field").hidden = event !== "APPROVE" || !comments.approval_summary;
  $("include-summary").disabled = preparingPreview || !comments.posting_available;
  $("comment-count").textContent = `${count} selected · ${cap} per batch`;
  $("copy-batch").disabled = !count;
  for (const row of draftRows) {
    const needsBody = event === "REQUEST_CHANGES" && Boolean(row.replyTarget) && !hasBody;
    row.post.disabled = preparingPreview || !comments.posting_available || !row.editor.value.trim() || needsBody;
    row.post.title = needsBody ? "Add a main review comment to request changes with a reply."
      : "Preview only this item with the main comment and selected review action.";
    row.replyHint.hidden = !needsBody;
    row.skip.textContent = row.included ? "Skip" : "Include";
    row.skip.setAttribute("aria-label", row.skip.textContent + " " + row.id);
    row.selection.textContent = row.included ? "Included" : "Skipped";
    row.selection.dataset.included = String(row.included);
  }
  $("preview-post").disabled = preparingPreview || !comments.posting_available ||
    missingComment || missingRequestChanges || blank;
  const reason = comments.moved ? "Use the earlier commit summary or review the new commits."
    : blank ? "Fill in or skip empty comments."
    : missingRequestChanges ? "Add a main review comment or keep a finding as a new draft."
    : missingComment && comments.posting_available
      ? "Write a main comment, include a draft or reply, or choose Approve."
    : "";
  $("preview-post").title = reason;
  if (!preparingPreview) {
    $("preview-post").textContent = event === "APPROVE" && !count
      ? "Preview approval" : "Preview review";
  }
  $("preview-help").textContent = reason;
  $("preview-help").hidden = !reason;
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
  status.textContent = warning || "";
  if (warning || !posted) return;
  const action = {COMMENT: "Comment", APPROVE: "Approval", REQUEST_CHANGES: "Changes requested"};
  const count = comments.posted_items;
  const label = ["Review posted to GitHub", action[comments.posted_event],
    Number.isInteger(count) ? count + (count === 1 ? " item" : " items") : "",
    new Date(posted).toLocaleString()].filter(Boolean).join(" · ");
  const link = document.createElement("a");
  setPRLink(link, "View PR on GitHub ↗");
  link.target = "_blank";
  link.rel = "noopener noreferrer";
  status.append(part("strong", "", label), link,
    makeButton("Start follow-up review", () => followUp(commentRun)),
    part("span", "", "Drafts below are available for another review. Include only what you still want to send."));
}

function setPRLink(element, label) {
  element.hidden = !comments.url;
  if (comments.url) element.href = comments.url;
  element.textContent = label;
}

// Keep unsent edits in this tab across reloads. Never store preview or approval tokens.
function editKey(id, data) {
  return `magoo-comments-${token}-${id}-${data.head}`;
}

function decisionScope(data) {
  return JSON.stringify([data.manual_resolutions, data.comments.map(item => [item.id, item.priority])]);
}

function rememberComments() {
  if (!comments) return;
  const key = editKey(commentRun, comments);
  // Keep drafts for closed findings so reopening can restore edits too.
  const drafts = new Map(commentEdits.get(key)?.drafts);
  const edits = {
    scope: decisionScope(comments),
    postedAt: comments.posted_at,
    reviewBody: reviewBody.value,
    reviewEvent: $("review-event").value,
    includeSummary: $("include-summary").checked,
  };
  for (const row of draftRows) {
    drafts.set(row.id, {
      keep: row.included,
      text: row.editor.value,
      originalBody: row.originalBody,
      priority: row.priority,
      open: row.disclosure.open,
      replyTarget: row.replyTarget,
      question: row.questionInput.value,
      askOpen: !row.ask.hidden,
    });
  }
  edits.drafts = [...drafts];
  commentEdits.set(key, edits);
  try {
    sessionStorage.setItem(editKey(commentRun, comments), JSON.stringify(edits));
  } catch {
    // In-memory navigation still works if browser storage is full.
    notify("Drafts are only in memory. Copy your changes before reloading.");
  }
}

function restoreComments(id, data) {
  let edits = commentEdits.get(editKey(id, data));
  if (!edits) {
    try {
      edits = JSON.parse(sessionStorage.getItem(editKey(id, data)));
      if (Array.isArray(edits?.drafts)) {
        commentEdits.set(editKey(id, data), edits);
        notify("Restored comment selections and edits from this tab.");
      }
    } catch {
      return null;
    }
  }
  if (!Array.isArray(edits?.drafts)) return null;
  return {...edits, drafts: new Map(edits.drafts)};
}

window.addEventListener("pagehide", rememberComments);

async function openComments(id, {force = false, preserveEdits = false} = {}) {
  const request = ++navigation;
  if (!force && commentRun === id && comments) {
    page("comments");
    if (comments.posting_available) {
      showCommentsMoved(id, navigation);
      if (draftRows.length && !comments.overlapChecked) loadOverlaps(id);
    }
    return draftRows;
  }
  if (commentRun !== id || preserveEdits) rememberComments();
  const result = await api("drafts?run=" + id);
  if (request !== navigation) return;
  if (force && !preserveEdits) {
    commentEdits.delete(editKey(id, result));
    sessionStorage.removeItem(editKey(id, result));
  }
  const edits = restoreComments(id, result);
  commentRun = id;
  comments = result;
  draftRows = [];
  reviewBody.value = edits?.reviewBody ?? "";
  const clean = !comments.comments.length;
  // A changed finding set requires a fresh review decision.
  const sameDelivery = (edits?.postedAt ?? null) === (comments.posted_at ?? null);
  const defaultEvent = clean && !comments.posted_at && !comments.manual_resolutions && comments.posting_available
    ? "APPROVE" : "COMMENT";
  $("review-event").value = sameDelivery && edits?.scope === decisionScope(comments)
    ? edits.reviewEvent : defaultEvent;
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
  $("overlap-status").hidden = true;
  $("pr-moved").hidden = true;
  $("comment-drafts").open = true;
  const container = $("comment-list");
  container.replaceChildren();
  if (clean) {
    container.textContent = comments.manual_resolutions
      ? "No open findings. Manual resolutions have not been verified."
      : comments.posting_available
      ? "No open findings. You can leave a main comment or approve the pull request."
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
    const selection = part("span", "draft-selection");
    const edited = edits?.drafts.get(item.id);
    const priorityChanged = Boolean(edited && edited.priority && edited.priority !== item.priority);
    const userEditedText = Boolean(edited && edited.text !== edited.originalBody);
    const included = priorityChanged || !sameDelivery
      ? Boolean(item.preselected) : (edited?.keep ?? Boolean(item.preselected));
    const disclosure = document.createElement("details");
    disclosure.open = edited?.open ?? index === 0;
    const summary = document.createElement("summary");
    summary.textContent = `${item.priority} ${item.id} · ${item.title}`;
    if (item.held_reason) summary.textContent += " · Held back: " + item.held_reason;
    const editor = document.createElement("textarea");
    editor.setAttribute("aria-label", "Markdown draft " + item.id);
    editor.value = (edited && (!priorityChanged || userEditedText)) ? edited.text : item.body;
    editor.rows = 4;
    editor.spellcheck = false;
    editor.addEventListener("input", updateCommentCount);
    const rendered = document.createElement("div");
    rendered.className = "draft-preview";
    rendered.hidden = true;
    function editMarkdown() {
      rendered.hidden = true;
      editor.hidden = false;
      preview.textContent = "Preview Markdown";
      disclosure.open = true;
      editor.focus();
    }
    const preview = makeButton("Preview Markdown", async () => {
      disclosure.open = true;
      if (rendered.hidden) {
        const source = editor.value;
        const {html} = await api("render-markdown", {source, location: item.placement});
        if (editor.value !== source || !editor.isConnected) return;
        // The server Markdown renderer escapes raw HTML and filters links.
        rendered.innerHTML = html;
        rendered.hidden = false;
        editor.hidden = true;
        preview.textContent = "Edit Markdown";
      } else {
        editMarkdown();
      }
    });
    const copyButton = makeButton("Copy", () => copy(editor.value));
    copyButton.setAttribute("aria-label", "Copy draft " + item.id);
    const post = document.createElement("button");
    post.type = "button";
    const skip = makeButton("Skip", () => {
      row.included = !row.included;
      updateCommentCount();
    });
    const replyHint = part("p", "overlap-note", "Add a main review comment to request changes with a reply.");
    const actions = part("div", "actions", preview, copyButton, post, skip);
    const tools = part("div", "actions");
    header.append(tools, actions);
    const placement = document.createElement("span");
    placement.className = "muted draft-placement";
    placement.textContent = item.placement;
    summary.append(selection, placement);
    const overlapBox = document.createElement("div");
    overlapBox.className = "overlap-list";
    overlapBox.hidden = true;
    disclosure.append(summary, editor, rendered);
    const row = {
      id: item.id, priority: item.priority, originalBody: item.body, included, editor,
      disclosure, post, skip, selection, placement, replyHint, defaultPlacement: item.placement,
      overlapBox, replyTarget: sameDelivery ? edited?.replyTarget ?? null : null,
    };
    syncRowPlacement(row);
    post.onclick = () => previewDraft(row);
    const ask = draftAssistant(id, row, tools, editMarkdown, edited);
    article.append(disclosure, overlapBox, header, replyHint, ask);
    container.append(article);
    draftRows.push(row);
  }
  updateCommentCount();
  page("comments");
  // page() advances navigation, so later checks compare against the shown page.
  const shown = navigation;
  if (comments.posting_available) showCommentsMoved(id, shown);
  if (comments.posting_available && draftRows.length) {
    loadOverlaps(id);
  }
  return draftRows;
}

async function showCommentsMoved(id, shown) {
  const status = await prStatus(id);
  if (!status?.moved || shown !== navigation || commentRun !== id) return;
  comments.posting_available = false;
  comments.moved = status;
  $("pr-moved-text").textContent = movedText(status) +
    " You can post a summary of the reviewed commit. " +
    "A follow-up review checks whether each finding still applies.";
  $("pr-moved").hidden = false;
  updateCommentCount();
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
          row.included = true;
        }
        syncRowPlacement(row);
        if (entries.length) renderRowOverlaps(row, entries);
        updateCommentCount();
      },
      isSelected,
    );
    const skipBtn = makeButton("Skip draft", () => {
      row.replyTarget = null;
      row.included = false;
      syncRowPlacement(row);
      if (entries.length) renderRowOverlaps(row, entries);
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

async function loadOverlaps(runId) {
  const snapshot = comments;
  if (snapshot.checking) return;
  snapshot.checking = true;
  const status = $("overlap-status");
  status.hidden = false;
  status.dataset.state = "checking";
  status.textContent = "Checking GitHub discussions…";
  function unavailable(message) {
    status.dataset.state = "warning";
    status.replaceChildren("Thread check incomplete. " + message + " ",
      makeButton("Retry check", () => loadOverlaps(runId)));
  }
  try {
    const result = await api("overlaps?run=" + runId);
    if (comments !== snapshot) return;
    let matched = 0;
    for (const row of draftRows) {
      const entries = result.overlaps?.[row.id] || [];
      if (entries.length) matched++;
      renderRowOverlaps(row, entries);
    }
    if (result.warning) return unavailable(result.warning);
    snapshot.overlapChecked = true;
    status.dataset.state = "checked";
    status.textContent = matched
      ? `GitHub checked · ${matched} ${matched === 1 ? "draft has" : "drafts have"} related discussions.`
      : "GitHub checked · No matching discussions found.";
  } catch (error) {
    if (comments === snapshot) unavailable(error.message);
  } finally {
    snapshot.checking = false;
  }
}

$("include-p2").addEventListener("change", () => {
  const checked = $("include-p2").checked;
  for (const row of draftRows) {
    if (row.priority === "P2") row.included = checked;
  }
  updateCommentCount();
});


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

command($("pr-moved-summary"), () => previewPost({}, "COMMENT", {}, true));

async function previewPost(
  bodies,
  eventChoice = $("review-event").value || "COMMENT",
  replies = {},
  summaryOnly = false,
) {
  const allValues = [...Object.values(bodies), ...Object.values(replies).map(r => r.body)];
  if (preparingPreview || (!summaryOnly && !comments.posting_available) ||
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
      summary: summaryOnly || (eventChoice === "APPROVE" && $("include-summary").checked),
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
    // Changing the verdict must still produce a valid review.
    const noReviewContent = !body.trim() && !Object.keys(bodies).length;
    $("confirm-event").querySelector('[value="REQUEST_CHANGES"]').disabled =
      !summaryOnly && noReviewContent;
    $("confirm-event").querySelector('[value="COMMENT"]').disabled =
      !summaryOnly && noReviewContent && !Object.keys(replies).length;
    setPRLink($("confirm-pr"), comments.destination + " ↗");
    const noun = result.items === 1 ? "item" : "items";
    const actionLabel = result.action_label || "Comment";
    const scope = result.items ? `${result.items} ${noun}` : body.trim() ? "Main comment" : "No inline comments";
    $("confirm-target").textContent = `${actionLabel} · ${scope} · commit ${comments.head.slice(0, 10)}`;
    $("confirm-revision").textContent = `Commit ${comments.head} · digest ${result.digest}`;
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
      $("confirm-event").disabled = summaryOnly;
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
          row.included = false;
          row.replyTarget = null;
          syncRowPlacement(row);
          if (row.overlaps?.length) renderRowOverlaps(row, row.overlaps);
        }
      }
      if (reviewBody.value === batch.reviewBody) reviewBody.value = "";
      comments.posted_at = result.posted_at;
      comments.posted_event = result.event || batch.event;
      comments.posted_items = result.items;
      $("review-event").value = "COMMENT";
      updateCommentCount();
      rememberComments();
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
  for (const lens of lenses) {
    const label = lens.heading && lens.heading !== lens.id ? lens.heading + " (" + lens.id + ")" : lens.id;
    project.append(new Option(label, lens.id));
  }
  const builtin = document.createElement("optgroup");
  builtin.label = "Built-in";
  for (const lens of config.lenses || []) builtin.append(new Option(lens.label, "builtin:" + lens.id));
  select.append(...(lenses.length ? [project, builtin] : [builtin]));
  select.size = Math.min(14, select.options.length + select.children.length);
  if ([...select.options].some(option => option.value === selected && selected)) select.value = selected;
  else select.selectedIndex = 0;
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
$("lens-pick").addEventListener("dblclick", openSelectedLens);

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
    const saved = previousReading();
    pendingReading = saved;
    await poll();
    loadReviewRequests();
    setInterval(poll, 1100);
    const run = saved?.run || Number(parameters.get("run"));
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

window.addEventListener("DOMContentLoaded", connect);
