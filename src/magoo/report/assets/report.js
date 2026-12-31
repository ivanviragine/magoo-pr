"use strict";

let activeRoot = null;

function mountReport(root, selectSection) {
  activeRoot = root;
  (root.documentElement ?? root).classList.add("js");
  const copyStatus = root.querySelector("#copy-status");
  const fallback = root.querySelector("#copy-fallback");
  const textBox = fallback?.querySelector("textarea");
  fallback?.querySelector("button")?.addEventListener("click", () => fallback.close());

  for (const button of root.querySelectorAll("[data-copy]")) {
    button.hidden = false;
    button.addEventListener("click", async () => {
      const value = JSON.parse(button.dataset.copy);
      if (copyStatus) copyStatus.textContent = "";
      try {
        await navigator.clipboard.writeText(value);
        button.textContent = "Copied";
        if (copyStatus) copyStatus.textContent = button.getAttribute("aria-label") + " copied";
        clearTimeout(button.copyTimeout);
        button.copyTimeout = setTimeout(() => {
          button.textContent = button.getAttribute("aria-label").split(" for ")[0];
        }, 1400);
      } catch {
        if (!textBox || !fallback) return;
        textBox.value = value;
        if (!fallback.open) fallback.showModal();
        textBox.focus();
        textBox.select();
      }
    });
  }

  for (const details of root.querySelectorAll("details[data-turn]")) {
    details.addEventListener("toggle", () => {
      const pre = details.querySelector("pre");
      if (details.open && pre && !pre.textContent) {
        pre.textContent = root.querySelector("#" + details.dataset.turn)?.content.textContent || "";
      }
    });
  }

  const run = Number((root.dataset && root.dataset.run) || document.body?.dataset.run || 0);
  const connected = window.parent !== window || root.classList?.contains("report-mount");
  function publish(message) {
    if (window.parent !== window) window.parent.postMessage(message, "*");
    root.dispatchEvent(new CustomEvent(message.type, {bubbles: true, composed: true, detail: message}));
  }
  const posting = root.hasAttribute?.("data-posting-available")
    || document.body?.hasAttribute("data-posting-available");
  if (connected && posting) publish({type: "magoo-report-post-available", run});
  if (connected) {
    for (const button of root.querySelectorAll("[data-post-finding]")) {
      button.hidden = false;
      button.addEventListener("click", () => {
        publish({type: "magoo-preview-finding", run, id: button.dataset.postFinding});
      });
    }
  }

  const filters = root.querySelector("#filters");
  const search = root.querySelector("#search");
  const toggle = root.querySelector("#filter-toggle");
  const priority = root.querySelector("#priority");
  const file = root.querySelector("#file");
  const historyView = root.querySelector("#history");
  const openView = root.querySelector("#open-findings");
  const openButton = root.querySelector("#view-open");
  const historyButton = root.querySelector("#view-history");
  const rows = [...root.querySelectorAll(".finding")];

  function clearFilters() {
    search.value = "";
    priority.value = "";
    file.value = "";
  }

  function filterRows() {
    const query = search.value.trim().toLowerCase().split(/\s+/).filter(Boolean);
    const active = historyView.hidden ? openView : historyView;
    const items = [...active.querySelectorAll(".finding")];
    let visible = 0;
    for (const row of items) {
      const matches = query.every(term => row.dataset.search.toLowerCase().includes(term))
        && (!priority.value || row.dataset.priority === priority.value)
        && (!file.value || row.dataset.file === file.value);
      row.hidden = !matches;
      if (matches) visible++;
    }
    const extra = Number(Boolean(file.value)) + Number(Boolean(priority.value));
    toggle.textContent = extra ? "Filters (" + extra + ")" : "Filters";
    root.querySelector("#clear-filters").hidden = !extra && !query.length;
    const result = root.querySelector("#result-count");
    result.hidden = visible === items.length;
    result.textContent = items.length && !visible
      ? "No findings match these filters."
      : `Showing ${visible} of ${items.length}`;
  }

  function showHistory(show) {
    openView.hidden = show;
    historyView.hidden = !show;
    openButton.setAttribute("aria-pressed", String(!show));
    historyButton.setAttribute("aria-pressed", String(show));
    filterRows();
  }

  if (filters && search && priority && file && historyView && openView) {
    const paths = [...new Set(rows.map(row => row.dataset.file).filter(Boolean))].sort();
    for (const path of paths) file.add(new Option(path, path));
    filters.hidden = false;
    toggle.addEventListener("click", () => {
      const fields = root.querySelector("#filter-fields");
      fields.hidden = !fields.hidden;
      toggle.setAttribute("aria-expanded", String(!fields.hidden));
    });
    search.addEventListener("input", filterRows);
    priority.addEventListener("change", filterRows);
    file.addEventListener("change", filterRows);
    root.querySelector("#clear-filters").addEventListener("click", () => {
      clearFilters();
      filterRows();
      search.focus();
    });
    openButton.addEventListener("click", () => showHistory(false));
    historyButton.addEventListener("click", () => showHistory(true));
    showHistory(false);
  }

  mountDocuments(root);

  function followFragment() {
    let id;
    try {
      id = decodeURIComponent(location.hash.slice(1));
    } catch {
      return;
    }
    const target = id ? root.querySelector("#" + CSS.escape(id)) : null;
    const section = target?.closest(".report-section")?.id;
    if (section) selectSection?.(section);
    if (target?.classList.contains("artifact") && target.hidden) {
      const input = root.querySelector("#artifact-search");
      input.value = "";
      input.dispatchEvent(new Event("input"));
    }
    for (let ancestor = target?.parentElement; ancestor && ancestor !== root; ancestor = ancestor.parentElement) {
      if (ancestor.tagName === "DETAILS") ancestor.open = true;
    }
    if (target?.classList.contains("finding")) {
      if (filters && historyView) {
        clearFilters();
        showHistory(historyView.contains(target));
      }
      const details = target.querySelector("details");
      details.open = true;
      details.querySelector("summary").focus({preventScroll: true});
      target.scrollIntoView();
    } else if (target?.tagName === "DETAILS") {
      target.open = true;
      target.querySelector("summary").focus({preventScroll: true});
      target.scrollIntoView();
    }
    for (const link of root.querySelectorAll("nav a")) {
      if (link.hash === "#" + (section || "findings")) link.setAttribute("aria-current", "location");
      else link.removeAttribute("aria-current");
    }
  }

  for (const link of root.querySelectorAll('a[href^="#"]')) {
    link.addEventListener("click", () => {
      if (link.hash === location.hash) followFragment();
    });
  }
  root.magooFollowFragment = followFragment;
}

window.addEventListener("hashchange", () => {
  if (activeRoot === document || activeRoot?.isConnected) activeRoot?.magooFollowFragment?.();
});

window.mountReport = mountReport;

if (document.getElementById("filters") || document.getElementById("review-evidence") || document.querySelector(".finding")) {
  mountReport(document);
  document.magooFollowFragment?.();
}

// The portable report and workspace use the same reader. All text, including
// extracted headings and selected quotes, stays text rather than becoming HTML.
function mountDocuments(root) {
  const section = root.querySelector("#artifacts");
  if (!section) return;
  const docs = [...section.querySelectorAll(".artifact")];
  if (!docs.length) return;
  const name = doc => doc.querySelector("summary .file").textContent;
  const search = document.createElement("input");
  search.type = "search";
  search.id = "artifact-search";
  search.placeholder = "Search all phase documents";
  search.setAttribute("aria-label", search.placeholder);
  const count = document.createElement("span");
  count.className = "muted";
  count.setAttribute("role", "status");
  const controls = document.createElement("div");
  controls.className = "reader-tools";
  controls.append(search, count);
  section.querySelector(".rows").before(controls);
  const text = docs.map(doc => [
    ...[...doc.querySelector("summary").children].map(el => el.textContent),
    JSON.parse(doc.querySelector("[data-copy]").dataset.copy),
  ].join(" ").toLowerCase());
  function filter() {
    const query = search.value.trim().toLowerCase();
    let matches = 0;
    docs.forEach((doc, index) => {
      doc.hidden = !text[index].includes(query);
      if (!doc.hidden) matches++;
    });
    count.textContent = matches ? matches + " of " + docs.length + " documents" : "No matching documents";
    for (const doc of docs) {
      for (const button of doc.querySelectorAll("[data-step]")) {
        const target = neighbor(doc, Number(button.dataset.step));
        button.disabled = !target;
        button.title = target ? name(target) : "No more matching phases";
      }
    }
  }
  function neighbor(doc, step) {
    for (let i = docs.indexOf(doc) + step; docs[i]; i += step) {
      if (!docs[i].hidden) return docs[i];
    }
  }
  function reveal(doc, heading) {
    if (doc.hidden) {
      search.value = "";
      filter();
    }
    doc.open = true;
    const target = heading || doc.querySelector("summary");
    target.focus({preventScroll: true});
    (heading || doc).scrollIntoView({block: "start"});
  }
  search.oninput = filter;
  search.onkeydown = event => {
    const first = docs.find(doc => !doc.hidden);
    if (first && event.key === "Enter" && !event.isComposing) {
      event.preventDefault();
      reveal(first);
    }
  };
  const targets = new Map();
  const locations = new Map();
  for (const row of root.querySelectorAll(".finding")) {
    const label = row.querySelector(".location")?.textContent;
    if (label) locations.set(label, locations.has(label) ? null : row);
    targets.set(row.id.slice(8), row);
  }
  const phases = new Map();
  for (const doc of docs) {
    phases.set(name(doc), doc);
    phases.set(doc.querySelector(".phase").textContent, doc);
  }
  function linkReferences(doc, body) {
    const tree = document.createTreeWalker(body, NodeFilter.SHOW_TEXT);
    const nodes = [];
    while (tree.nextNode()) nodes.push(tree.currentNode);
    for (const node of nodes) {
      const parent = node.parentElement;
      if (parent.closest("a, pre, button")) continue;
      const code = parent.closest("code");
      const fragment = document.createDocumentFragment();
      let end = 0;
      for (const match of node.data.matchAll(/\b(?:F\d+|Phase \d+|[\w.-]+\.md)\b|[\w./-]+:\d+(?:-\d+)?/g)) {
        const key = match[0];
        // Ignore partial paths, e.g. the suffix of "long name.py:8", inside code.
        if (code && key !== code.textContent) continue;
        let target = locations.get(key) || phases.get(key);
        // Candidate IDs in early phases can be renumbered by classification.
        if (doc.id === "artifact-classification" || doc.id === "artifact-final-challenge") {
          target ||= targets.get(key);
        }
        if (!target || target === doc) continue;
        const link = document.createElement("a");
        link.setAttribute("href", "#" + target.id);
        link.textContent = key;
        link.title = target.querySelector("summary").textContent.trim();
        fragment.append(node.data.slice(end, match.index), link);
        end = match.index + key.length;
      }
      if (end) node.replaceWith(fragment, node.data.slice(end));
    }
  }
  const workspace = root.classList?.contains("report-mount");
  function button(label, action) {
    const el = document.createElement("button");
    el.type = "button";
    el.textContent = label;
    el.onclick = action;
    return el;
  }
  for (const doc of docs) {
    const panel = doc.querySelector(".document");
    const body = panel.querySelector(".markdown");
    const copy = panel.querySelector("[data-copy]");
    const source = document.createElement("pre");
    source.className = "document-source";
    source.hidden = true;
    source.tabIndex = 0;
    const tools = document.createElement("div");
    tools.className = "reader-tools";
    const outline = document.createElement("select");
    outline.setAttribute("aria-label", "Jump to a section in " + name(doc));
    outline.add(new Option("Jump to section…", ""));
    const headings = [...body.querySelectorAll("h1,h2,h3,h4,h5,h6")];
    headings.forEach((heading, index) => {
      heading.tabIndex = -1;
      outline.add(new Option(heading.textContent, String(index)));
    });
    outline.hidden = !headings.length;
    outline.onchange = () => {
      if (outline.value === "") return;
      reveal(doc, headings[Number(outline.value)]);
      outline.value = "";
    };
    const mode = button("Source", () => {
      body.hidden = !body.hidden;
      source.hidden = !body.hidden;
      if (body.hidden && !source.textContent) source.textContent = JSON.parse(copy.dataset.copy);
      mode.textContent = body.hidden ? "Rendered" : "Source";
      outline.hidden = body.hidden || !headings.length;
    });
    mode.className = "source-toggle";
    tools.append(outline, mode, copy);
    if (workspace) {
      let quote = "";
      const ask = button("Ask Magoo", () => {
        window.askMagoo.open({artifact: doc, quote});
        quote = "";
        ask.textContent = "Ask Magoo";
      });
      const capture = () => {
        const tree = root.getRootNode();
        const selection = tree.getSelection?.() || window.getSelection();
        const range = selection?.getComposedRanges?.({shadowRoots: [tree]})[0];
        const start = range?.startContainer || selection?.anchorNode;
        const end = range?.endContainer || selection?.focusNode;
        quote = panel.contains(start) && panel.contains(end) ? selection.toString().trim() : "";
        ask.textContent = quote ? "Ask about selection" : "Ask Magoo";
      };
      panel.addEventListener("pointerup", event => {
        if (!tools.contains(event.target)) capture();
      });
      panel.addEventListener("keyup", event => { if (event.shiftKey) capture(); });
      ask.onmousedown = event => event.preventDefault();
      tools.append(ask);
    }
    const steps = document.createElement("div");
    steps.className = "reader-tools phase-steps";
    for (const step of [-1, 1]) {
      const move = button(step < 0 ? "← Previous phase" : "Next phase →", () => {
        const next = neighbor(doc, step);
        if (next) reveal(next);
      });
      move.dataset.step = String(step);
      steps.append(move);
    }
    panel.prepend(tools);
    panel.append(source, steps);
    linkReferences(doc, body);
  }
  filter();
}
