"use strict";

// Keep the controls mounted while polling refreshes the results underneath them.
function createBrowser({tools, count, list, noun, placeholder, scopes, facets, search, render}) {
  let items = [], scope = 0, source = "";
  const panel = $(tools), results = $(list);
  panel.className = "panel browse-tools";
  const query = part("input", "");
  query.type = "search";
  query.placeholder = placeholder;
  query.id = tools + "-search";
  const tabs = part("div", "browse-scopes");
  tabs.setAttribute("role", "group");
  tabs.setAttribute("aria-label", "Show " + noun);
  const switches = scopes.map(([title], index) => {
    const button = part("button", "", title, part("span", "", "0"));
    button.onclick = () => { scope = index; draw(); };
    return button;
  });
  tabs.append(...switches);
  const clear = part("button", "browse-clear", "Clear filters");
  const expand = part("button", "browse-expand");
  expand.setAttribute("aria-expanded", "false");
  expand.onclick = () => expand.setAttribute("aria-expanded", expand.getAttribute("aria-expanded") !== "true");
  const fields = part("div", "browse-facets");
  fields.id = tools + "-facets";
  expand.setAttribute("aria-controls", fields.id);
  const selects = facets.map(([title]) => {
    const select = part("select", "");
    select.setAttribute("aria-label", title);
    select.onchange = draw;
    fields.append(part("label", "", title, select));
    return select;
  });
  panel.append(part("div", "browse-top", tabs, part("label", "", "Filter this list", query), clear),
    expand, fields);

  function reset() {
    query.value = "";
    scope = 0;
    for (const select of selects) select.selectedIndex = 0;
  }
  clear.onclick = () => { reset(); draw(); query.focus(); };
  query.oninput = draw;

  function draw() {
    const term = query.value.trim().toLowerCase();
    const active = selects.filter(s => s.selectedIndex > 0).length;
    expand.textContent = "Filters and sort" + (active ? " (" + active + ")" : "");
    clear.disabled = !active && !term && !scope;
    const filtered = items.filter(item => (!term || search(item, term)) &&
      facets.every(([, , matches], i) => !matches || !selects[i].value || matches(item, selects[i].value)));
    switches.forEach((button, i) => {
      button.setAttribute("aria-pressed", String(i === scope));
      button.lastChild.textContent = filtered.filter(scopes[i][1]).length;
    });
    const found = filtered.filter(scopes[scope][1]);
    $(count).replaceChildren(part("strong", "", found.length + " of " + items.length + " " + noun),
      source ? " · " + source : "");
    if (!found.length) {
      results.replaceChildren(part("p", "browse-empty",
        items.length ? "No matches. Change or clear the filters." : "No " + noun + " here."));
      return;
    }
    results.replaceChildren(render(found, selects.map(s => s.value)));
  }

  return {
    update(rows, description = "", changedAccount = false) {
      items = rows;
      source = description;
      panel.hidden = !items.length;
      if (changedAccount || panel.hidden) reset();
      facets.forEach(([, options], i) => {
        const s = selects[i], previous = s.value;
        const choices = typeof options === "function" ? options(items) : options;
        s.replaceChildren(...choices.map(([value, label]) => new Option(label, value)));
        if (choices.some(([v]) => v === previous)) s.value = previous;
      });
      draw();
    },
  };
}

function choicesFor(all, values, prefix = "") {
  const unique = [...new Set(values.filter(Boolean))].sort((a,b) => a.localeCompare(b));
  return [["", all], ...unique.map(v => [v, prefix + v])];
}

function dateFilter(title, value) {
  return [title, [["", "Any date"], ["1", "Last 24 hours"], ["7", "Last 7 days"],
    ["30", "Last 30 days"], ["older", "Over 30 days"]], (item, range) => {
    const days = (Date.now() - Date.parse(value(item))) / 86400000;
    return range === "older" ? days > 30 : days <= Number(range);
  }];
}

function listDate(caption, value, ended) {
  const date = new Date(value || "");
  if (Number.isNaN(date.getTime())) return part("span", "browse-unknown", "—");
  const label = date.toLocaleDateString(undefined, {month:"short", day:"numeric",
    year: date.getFullYear() === new Date().getFullYear() ? undefined : "numeric"});
  const el = part("time", "", part("span", "date-caption", caption + " "), label);
  el.dateTime = value;
  el.title = caption + " " + date.toLocaleString() +
    (ended ? " · Finished " + new Date(ended).toLocaleString() : "");
  return el;
}

function listTag(text, tone = "") {
  return part("span", "list-tag " + tone, text);
}

function statusTag(text, tone) {
  const badge = listTag(text, tone);
  badge.classList.add("list-status");
  return badge;
}

const prLifecycle = {
  OPEN: ["Waiting", "", "The pull request is still open on GitHub."],
  MERGED: ["Merged", "good", "The pull request was merged on GitHub."],
  CLOSED: ["Closed", "", "The pull request was closed without merging."],
};

function commitStatus(live, reviewedHead) {
  if (!reviewedHead || !live?.head) return "";
  return live.head.toLowerCase() === reviewedHead.toLowerCase() ? "Same commit ID" : "Moved";
}

function pullRequestBadges(live, reviewedHead, unavailableReason = "GitHub did not return a status for this pull request.") {
  const badges = part("div", "list-meta pr-badges");
  if (live === undefined) return badges;
  const [label, tone, explanation] = prLifecycle[live?.state] ||
    ["PR status unavailable", "", unavailableReason];
  const lifecycle = statusTag(label, tone);
  lifecycle.title = explanation;
  badges.append(lifecycle);
  const freshness = commitStatus(live, reviewedHead);
  if (freshness) {
    const moved = freshness === "Moved";
    const commit = listTag(freshness, moved ? "warn" : "good");
    commit.title = moved
      ? `Reviewed ${reviewedHead.slice(0, 10)} · GitHub now ${live.head.slice(0, 10)}`
      : `GitHub head matches the run's reviewed commit ${reviewedHead.slice(0, 10)}.`;
    badges.append(commit);
  }
  return badges;
}

function listHeader(kind, ...columns) {
  const header = part("div", "list-head " + kind, ...columns.map(label => part("span", "", label)));
  header.setAttribute("aria-hidden", "true");
  return header;
}

const inboxState = {login: "", rows: []};
const recentPullRequests = new Map();
let livePullRequests = {};
const runPR = run => run.pull_request ? livePullRequests[run.pull_request.url.toLowerCase()] : null;
const decisions = {APPROVED:"Approved", CHANGES_REQUESTED:"Changes requested", REVIEW_REQUIRED:"Review required"};
const prState = row => row.draft ? "Draft" : decisions[row.decision] || "Open";
const timeValue = value => Date.parse(value) || 0;

function requestPR(row) {
  const run = recentPullRequests.get(row.url.toLowerCase());
  const live = run ? runPR(run) : undefined;
  const state = live === undefined ? {state: "OPEN", head: row.head} : live;
  return [state, run?.pull_request.reviewed_head];
}

function requestRow(row, grouped) {
  const link = part("a", "list-title", row.title);
  link.href = row.url;
  link.target = "_blank";
  link.rel = "noopener noreferrer";
  const meta = part("div", "list-meta", part("span", "list-id",
    (grouped ? "" : row.repository) + "#" + row.number));
  if (row.author) meta.append("@" + row.author);
  if (row.direct) meta.append(listTag("For me", "accent"));
  for (const team of row.teams) meta.append(listTag("@" + team, "team"));
  for (const tag of row.tags) meta.append(listTag(tag, "personal"));
  for (const label of row.labels.slice(0, 3)) meta.append(listTag(label));
  if (row.labels.length > 3) {
    const more = part("button", "more-labels", "+" + (row.labels.length - 3));
    more.title = row.labels.slice(3).join(", ");
    more.onclick = () => more.replaceWith(...row.labels.slice(3).map(name => listTag(name)));
    meta.append(more);
  }
  const edit = part("button", "edit-tags", row.tags.length ? "Edit tags" : "+ Tag");
  edit.setAttribute("aria-label", "Edit personal tags for " + row.repository + "#" + row.number);
  edit.onclick = () => editTags(row);
  meta.append(edit);
  const use = makeButton("Set up review", () => useRequestedPR(row.url));
  const light = makeButton("Ask Magoo", () => askMagoo.open({pr: row.url}));
  for (const button of [use, light]) {
    button.setAttribute("aria-label", button.textContent + " #" + row.number + " from " + row.repository);
  }
  const summary = part("div", "list-summary", link, meta);
  if (row.prior_activity) {
    const {action, url, at} = row.prior_activity;
    const date = new Date(at).toLocaleDateString(undefined, {month:"short", day:"numeric", year:"numeric"});
    const prior = part("a", "prior-activity", "You " + action + " on " + date + " ↗");
    prior.href = url;
    prior.target = "_blank";
    prior.rel = "noopener noreferrer";
    summary.append(part("div", "list-meta", listTag("Possible follow-up", "warn"), prior));
  }
  summary.append(pullRequestBadges(...requestPR(row)));
  const tone = row.draft ? "" : ({APPROVED:"good", CHANGES_REQUESTED:"warn", REVIEW_REQUIRED:"accent"}[row.decision] || "good");
  return part("li", "request-cols list-row",
    summary, statusTag(prState(row), tone),
    listDate("Opened", row.created), listDate("Updated", row.updated),
    part("div", "list-actions", use, light));
}

function requestResults(rows, selections) {
  const [view, order] = selections.slice(-2);
  const by = {
    newest: (a,b) => timeValue(b.created) - timeValue(a.created),
    oldest: (a,b) => timeValue(a.created) - timeValue(b.created),
    stale: (a,b) => timeValue(a.updated) - timeValue(b.updated),
    title: (a,b) => a.title.localeCompare(b.title),
    updated: (a,b) => timeValue(b.updated) - timeValue(a.updated),
  };
  rows.sort((a,b) => by[order](a,b) || by.updated(a,b));
  const groups = new Map();
  for (const row of rows) {
    const name = view === "flat" ? "" : row.repository;
    if (!groups.has(name)) groups.set(name, []);
    groups.get(name).push(row);
  }
  const fragment = document.createDocumentFragment();
  for (const [name, group] of groups) {
    const header = listHeader("request-cols", name || "Pull request", "State", "Opened", "Updated", "Actions");
    if (name) header.firstChild.append(part("span", "group-total", String(group.length)));
    const list = part("ul", "request-group", ...group.map(row => requestRow(row, Boolean(name))));
    list.setAttribute("aria-label", name || "Pull requests");
    fragment.append(part("section", "browse-list", header, list));
  }
  return fragment;
}

const requestBrowser = createBrowser({
  tools:"request-tools", count:"review-requests-status", list:"review-requests-list", noun:"review requests",
  placeholder:"Title, #PR, author, team, tag or repository",
  scopes:[["All", () => true], ["For me", r => r.direct], ["My teams", r => r.teams.length],
    ["Follow-ups", r => r.prior_activity]],
  facets:[
    ["Repository", rows => choicesFor("All repositories", rows.map(r => r.repository)), (r,v) => r.repository === v],
    ["Team", rows => choicesFor("All teams", rows.flatMap(r => r.teams), "@"), (r,v) => r.teams.includes(v)],
    ["State", [["","All states"], ["ready","Ready for review"], ["draft","Draft"],
      ...Object.entries(decisions)], (r,v) => v === "ready" ? !r.draft : v === "draft" ? r.draft : !r.draft && r.decision === v],
    ["Label or tag", rows => [
      ["","Labels & tags"],
      ...choicesFor("", rows.flatMap(r => r.tags)).slice(1).map(([tag]) => ["tag:" + tag,"My tag · " + tag]),
      ...choicesFor("", rows.flatMap(r => r.labels)).slice(1).map(([label]) => ["label:" + label,"GitHub · " + label]),
    ], (r,v) => v.startsWith("tag:") ? r.tags.includes(v.slice(4)) : r.labels.includes(v.slice(6))],
    dateFilter("Updated", r => r.updated),
    ["Group by", [["repo","Repository"], ["flat","No grouping"]]],
    ["Sort by", [["updated","Last updated"], ["stale","Least recently updated"],
      ["newest","Newest first"], ["oldest","Oldest first"], ["title","Alphabetical"]]],
  ],
  search: (r,term) => [r.title, r.repository, "#" + r.number, "@" + r.author, prState(r),
    ...pullRequestSearch(...requestPR(r)), ...r.teams.map(team => "@" + team), ...r.labels, ...r.tags]
    .some(v => v.toLowerCase().includes(term)),
  render:requestResults,
});

function drawRequests(changedAccount = false) {
  requestBrowser.update(inboxState.rows, "@" + inboxState.login, changedAccount);
}

async function loadReviewRequests() {
  const refresh = $("refresh-review-requests");
  const warning = $("review-requests-warning");
  if (refresh.disabled) return;
  refresh.disabled = true;
  refresh.textContent = "Refreshing…";
  warning.hidden = true;
  if (!inboxState.login) $("review-requests-status").textContent = "Loading GitHub review requests…";
  try {
    const {login, requests, warnings} = await api("review-requests");
    const changed = login !== inboxState.login;
    inboxState.login = login;
    inboxState.rows = requests.map(r => ({labels: [], tags: [], author: "", ...r}));
    drawRequests(changed);
    warning.textContent = warnings.join(" ");
    warning.hidden = !warnings.length;
  } catch (err) {
    warning.textContent = err.message + (inboxState.login ? " Showing the previous results." : "");
    warning.hidden = false;
    if (!inboxState.login) $("review-requests-status").textContent = "";
  } finally {
    refresh.disabled = false;
    refresh.textContent = "Refresh";
  }
}
$("refresh-review-requests").onclick = () => {
  loadReviewRequests();
  refreshRunPullRequests(true);
};

function editTags(row) {
  const dialog = $("request-tag-dialog"), input = $("tag-input");
  const login = inboxState.login;
  $("tag-target").textContent = row.repository + "#" + row.number + " · " + row.title;
  $("tag-error").textContent = "";
  input.value = row.tags.join(", ");
  const tags = () => input.value.split(",").map(s => s.trim()).filter(Boolean);
  const suggestions = new Set(inboxState.rows.flatMap(r => r.tags).concat(["Urgent", "Follow up", "Waiting"]));
  const chips = [...suggestions].slice(0, 12).map(tag => {
    const button = part("button", "", tag);
    button.type = "button";
    button.onclick = () => {
      const list = tags();
      input.value = (list.includes(tag) ? list.filter(t => t !== tag) : [...list, tag]).join(", ");
      input.oninput();
    };
    return button;
  });
  input.oninput = () => chips.forEach(b => b.setAttribute("aria-pressed", String(tags().includes(b.textContent))));
  input.oninput();
  $("tag-suggestions").replaceChildren(...chips);
  $("tag-cancel").onclick = () => dialog.close();
  $("tag-form").onsubmit = async event => {
    event.preventDefault();
    const values = tags();
    if (values.length > 12 || values.some(t => t.length > 32)) {
      $("tag-error").textContent = "Use up to 12 tags of 32 characters each.";
      return;
    }
    $("tag-save").disabled = true;
    try {
      const saved = await api("review-tags", {login, url: row.url, tags: values});
      if (login === inboxState.login) {
        const current = inboxState.rows.find(r => r.url === row.url);
        if (current) current.tags = saved.tags;
        drawRequests();
      }
      dialog.close();
    } catch (err) { $("tag-error").textContent = err.message; }
    finally { $("tag-save").disabled = false; }
  };
  dialog.showModal();
  input.focus();
}

function runStatus(row) {
  return row.gate_heading ? "Gate failed" : (tabBadges[row.status] || (row.status === "interrupted" ? "Interrupted" : row.status));
}

function findingState(row) {
  if (!row.counts) return "Unknown";
  if (row.counts.blocking) return "Blockers";
  if (Object.keys(row.counts.open).length) return "Non-blocking";
  return row.counts.manual ? "Manual" : "Clean";
}

const expandedRuns = new Set();
function runRow(run) {
  const target = run.target?.replace(/^pr: /, "PR ") || "Target unavailable";
  const heading = part("strong", "list-title", "Run " + run.id + " · " + target);
  const meta = part("div", "list-meta");
  if (run.recipe) meta.append(listTag(run.recipe, "accent"));
  if (run.phase) meta.append(run.phase);
  if (run.delivery) meta.append(deliveryText(run.delivery));
  if (run.resume_command && !run.resumable) meta.append("Resume with ", part("code", "", run.resume_command));
  const actions = runActions(run);
  const buttons = part("div", "list-actions", actions.shift(),
    makeButton("Ask Magoo", () => askMagoo.open({run: run.id})));
  const row = part("div", "run-row");
  if (actions.length) {
    const extra = part("div", "list-extra actions", ...actions);
    extra.hidden = !expandedRuns.has(run.id);
    const more = part("button", "list-more", "•••");
    more.setAttribute("aria-expanded", String(!extra.hidden));
    more.setAttribute("aria-label", "More actions for run " + run.id);
    more.onclick = () => {
      extra.hidden = !extra.hidden;
      if (extra.hidden) expandedRuns.delete(run.id);
      else expandedRuns.add(run.id);
      more.setAttribute("aria-expanded", String(!extra.hidden));
    };
    buttons.append(more);
    row.append(extra);
  }
  const tone = run.gate_heading || run.status === "failed" ? "bad" :
    run.status === "running" ? "accent" : run.status === "done" ? "" : "warn";
  const counts = part("div", "list-meta");
  if (run.counts) {
    counts.title = run.counts.headline;
    for (const [level, n] of Object.entries(run.counts.open)) {
      counts.append(listTag(level + " · " + n, ["P0","P1"].includes(level) ? "bad" : "warn"));
    }
    if (run.counts.manual) counts.append(listTag(run.counts.manual + " manually resolved", "warn"));
    if (!counts.children.length) counts.append(listTag("Clean","good"));
  } else counts.append(part("span", "browse-unknown", "—"));
  const status = statusTag(runStatus(run), tone);
  if (run.gate_heading) status.title = run.gate_heading;
  const summary = part("div", "list-summary", heading, meta);
  if (run.pull_request || targetKind(run) === "pr") {
    const reason = run.pull_request ? undefined : "This run has no saved GitHub pull request reference.";
    summary.append(pullRequestBadges(runPR(run), run.pull_request?.reviewed_head, reason));
  }
  row.prepend(part("div", "run-cols list-row", summary,
    status, counts, run.started ? listDate("Started", run.started, run.ended) : listDate("Finished", run.ended), buttons));
  return row;
}

const targetKind = r => (r.target || "").split(":")[0];
const runBrowser = createBrowser({
  tools:"run-tools", count:"run-count", list:"run-list", noun:"recent runs",
  placeholder:"Run ID, PR, target, recipe or status",
  scopes:[["All", () => true], ["Running", r => r.status === "running"],
    ["Blockers", r => r.counts?.blocking], ["Resumable", r => r.resumable]],
  facets:[
    ["Status", rows => choicesFor("All statuses", rows.map(runStatus)), (r,v) => runStatus(r) === v],
    ["Recipe", rows => choicesFor("All recipes", rows.map(r => r.recipe)), (r,v) => r.recipe === v],
    ["Target", [["","All targets"],["pr","Pull request"],["local","Local"],["branch","Branch"],["stash","Stash"]],
      (r,v) => targetKind(r) === v],
    ["Findings", [["","All findings"],["Blockers","Blockers"],["Non-blocking","Non-blocking"],["Clean","Clean"],["Manual","Manually resolved"],["Unknown","Unavailable"]],
      (r,v) => v === "Manual" ? r.counts?.manual : findingState(r) === v],
    ["GitHub", [["","Any status"],["posted","Posted"],["unconfirmed","Check GitHub"],["none","Not posted"]],
      (r,v) => (r.delivery?.state || "none") === v],
    dateFilter("Started", r => r.started || r.ended),
    ["Sort by", [["new","Newest first"],["old","Oldest first"],["blocking","Most blockers"],["target","Target name"]]],
  ],
  search:(r,term) => String(r.id) === term || ["Run " + r.id, r.target, r.recipe, r.status, runStatus(r),
    r.phase, findingState(r), deliveryText(r.delivery), ...Object.keys(r.counts?.open || {}),
    ...pullRequestSearch(runPR(r), r.pull_request?.reviewed_head)]
    .some(text => text?.toLowerCase().includes(term)),
  render(rows, selections) {
    const order = selections.at(-1);
    if (order === "old") rows.reverse();
    if (order === "blocking") rows.sort((a,b) => (b.counts?.blocking ?? -1) - (a.counts?.blocking ?? -1));
    if (order === "target") rows.sort((a,b) => a.target.localeCompare(b.target));
    return part("div", "browse-list", listHeader("run-cols", "Review", "Status", "Findings", "Started", "Actions"),
      ...rows.map(runRow));
  },
});

function pullRequestSearch(live, reviewedHead) {
  return [prLifecycle[live?.state]?.[0] || "", commitStatus(live, reviewedHead)];
}

let recentPRKey;
function renderRecentPullRequests() {
  const runs = [...recentPullRequests.values()].slice(0, 5);
  const key = JSON.stringify(runs.map(run => [run.id, run.target, run.pull_request, runPR(run)]));
  if (key === recentPRKey) return;
  recentPRKey = key;
  $("recent-pr-list").replaceChildren(...runs.map(run => {
    const label = run.target?.replace(/^pr: /, "PR ") || "Pull request";
    const link = part("a", "list-title", label);
    link.href = run.pull_request.url;
    link.target = "_blank";
    link.rel = "noopener noreferrer";
    const summary = part("div", "list-summary", link,
      pullRequestBadges(runPR(run), run.pull_request.reviewed_head));
    return part("li", "list-row recent-pr-row", summary, part("div", "list-actions",
      makeButton("View run " + run.id, () => readReport(run.id))));
  }));
  $("recent-prs").hidden = $("review-requests").hidden || !runs.length;
}

let reviewedPullRequestsKey;
function updateRunLists(runs) {
  recentPullRequests.clear();
  for (const run of runs) {
    if (!run.pull_request) continue;
    const url = run.pull_request.url.toLowerCase();
    if (!recentPullRequests.has(url)) recentPullRequests.set(url, run);
  }
  const key = JSON.stringify([...recentPullRequests].map(([url, run]) => [url, run.pull_request.reviewed_head]));
  if (key !== reviewedPullRequestsKey) {
    reviewedPullRequestsKey = key;
    if (inboxState.login && inboxState.rows.length) drawRequests();
  }
  $("refresh-run-prs").hidden = !recentPullRequests.size;
  if (!recentPullRequests.size) showPRRefreshWarning(false);
  runBrowser.update(runs);
  renderRecentPullRequests();
}

let nextPRCheck = 0;
let checkedPRs;
let refreshQueued = false;

function showPRRefreshWarning(unavailable) {
  for (const id of ["recent-prs-warning", "run-prs-warning"]) {
    const warning = $(id);
    warning.hidden = !unavailable;
    if (unavailable && !warning.textContent) {
      warning.textContent = "Some PR statuses could not refresh. Showing previous statuses where available.";
    }
  }
}

async function refreshRunPullRequests(force = false) {
  const button = $("refresh-run-prs");
  if (!recentPullRequests.size) return;
  if (button.disabled) {
    refreshQueued ||= force;
    return;
  }
  const urls = [...recentPullRequests.keys()].sort();
  const key = urls.join("\n");
  if (!force && key === checkedPRs && Date.now() < nextPRCheck) return;
  button.disabled = true;
  try {
    const data = await api("run-pull-requests" + (force ? "?refresh=1" : "")).catch(() => null);
    if (urls.length !== recentPullRequests.size || urls.some(url => !recentPullRequests.has(url))) {
      refreshQueued = true;
      return;
    }
    const unavailable = new Set(data?.unavailable_hosts);
    const next = Object.fromEntries(urls.map(url => {
      const failed = !data || unavailable.has(new URL(url).hostname);
      return [url, (failed ? livePullRequests[url] : data.pull_requests[url]) || null];
    }));
    if (JSON.stringify(livePullRequests) !== JSON.stringify(next)) {
      livePullRequests = next;
      runBrowser.update(latestRuns);
      renderRecentPullRequests();
      if (inboxState.login && inboxState.rows.length) drawRequests();
    }
    checkedPRs = key;
    const failed = !data || unavailable.size > 0;
    showPRRefreshWarning(failed && recentPullRequests.size > 0);
    nextPRCheck = Date.now() + (failed ? 15000 : 60000);
  } finally {
    button.disabled = false;
    if (refreshQueued) {
      refreshQueued = false;
      refreshRunPullRequests(true);
    }
  }
}

$("refresh-run-prs").onclick = () => refreshRunPullRequests(true);
