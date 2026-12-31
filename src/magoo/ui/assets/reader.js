"use strict";

// Keep the saved reading position local to this browser tab and server session.
const readingKey = tabStorage + "-reader";
const compact = $("compact-reading");
function readingPane() {
  return matchMedia("(max-width: 740px)").matches
    ? document.scrollingElement : document.querySelector(".content");
}
function setCompact(on) {
  compact.setAttribute("aria-pressed", String(on));
  compact.textContent = on ? "Show sidebar" : "Hide sidebar";
  document.querySelector(".app").classList.toggle("compact", on);
}
compact.onclick = () => setCompact(compact.getAttribute("aria-pressed") !== "true");

function captureReader(mount) {
  const value = id => mount.querySelector("#" + id)?.value || "";
  return {
    run: Number(mount.dataset.run), tab: reportTab, top: readingPane().scrollTop,
    compact: compact.getAttribute("aria-pressed") === "true",
    search: value("search"), priority: value("priority"), file: value("file"),
    filters: mount.querySelector("#filter-toggle")?.getAttribute("aria-expanded") === "true",
    history: mount.querySelector("#view-history")?.getAttribute("aria-pressed") === "true",
    expanded: [...mount.querySelectorAll(".finding > details[open]")].map(el => el.parentElement.id),
    documents: [...mount.querySelectorAll(".artifact[open]")].map(el => el.id),
    source: [...mount.querySelectorAll(".artifact .markdown[hidden]")].map(el => el.closest(".artifact").id),
    query: value("artifact-search"),
  };
}

window.addEventListener("pagehide", () => {
  const mount = reportMount();
  try {
    sessionStorage.removeItem(readingKey);
    if (!$("review-workspace").hidden && shownSurface === "report" &&
        mount && mountedRun && mountedRun === viewedRun()) {
      sessionStorage.setItem(readingKey, JSON.stringify(captureReader(mount)));
    }
  } catch { /* Storage is optional for reading. */ }
});

function previousReading() {
  if (incoming || performance.getEntriesByType("navigation")[0]?.type !== "reload") return;
  try {
    const saved = JSON.parse(sessionStorage.getItem(readingKey));
    if (Number.isSafeInteger(saved?.run) && saved.run > 0) return saved;
  } catch { /* Fall back to the active review tab. */ }
}

function restoreReader(mount, saved) {
  const field = id => mount.querySelector("#" + id);
  if (field("search")) {
    for (const id of ["search", "priority", "file"]) field(id).value = saved[id];
    if (saved.filters) field("filter-toggle").click();
    field(saved.history ? "view-history" : "view-open").click();
    for (const row of mount.querySelectorAll(".finding")) {
      row.querySelector("details").open = saved.expanded.includes(row.id);
    }
  }
  for (const doc of mount.querySelectorAll(".artifact")) {
    doc.open = saved.documents.includes(doc.id);
    if (saved.source.includes(doc.id)) doc.querySelector(".source-toggle")?.click();
  }
  if (saved.query && field("artifact-search")) {
    field("artifact-search").value = saved.query;
    field("artifact-search").dispatchEvent(new Event("input"));
  }
  setCompact(saved.compact);
  readingPane().scrollTop = saved.top;
}

function visibleFindings(mount) {
  return [...mount.querySelectorAll("#findings .finding")].filter(row => !row.closest("[hidden]"));
}

function focusFinding(row) {
  row.querySelector("details").open = true;
  const summary = row.querySelector("summary");
  summary.focus({preventScroll: true});
  window.askMagoo?.refresh();
  row.scrollIntoView({block: "start"});
}

document.addEventListener("keydown", event => {
  if (event.defaultPrevented || event.isComposing || event.altKey || event.ctrlKey ||
      event.metaKey || event.shiftKey || !["j", "k"].includes(event.key) ||
      $("review-workspace").hidden || shownSurface !== "report" || reportTab !== "findings" ||
      document.querySelector("dialog[open]") || event.composedPath().some(el =>
        el.isContentEditable || el.matches?.("input,textarea,select,button:not([role=tab]),a"))) return;
  const mount = reportMount();
  if (!mount || !mountedRun || mountedRun !== viewedRun() || mount.querySelector("dialog[open]")) return;
  const rows = visibleFindings(mount);
  if (!rows.length) return;
  const index = rows.indexOf(mount.getRootNode().activeElement?.closest(".finding"));
  const next = event.key === "j" ? Math.min(index + 1, rows.length - 1)
    : index < 0 ? rows.length - 1 : Math.max(index - 1, 0);
  event.preventDefault();
  focusFinding(rows[next]);
});
