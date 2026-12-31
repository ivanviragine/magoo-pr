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
