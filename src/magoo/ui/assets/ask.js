"use strict";

window.askMagoo = (() => {
  const panel = $("ask-panel");
  const tool = $("ask-tool"), model = $("ask-model"), effort = $("ask-effort");
  const indicator = $("ask-tool-icon");
  const question = $("ask-question"), error = $("ask-error"), folder = $("ask-folder");
  const terminal = $("ask-terminal"), select = $("ask-select");
  let initialized = false, running = false, launchPage, version = 0;
  let selected, lastPage = "", draftPage = "", removed = new Set();
  let updates = Promise.resolve(), exitTimer, launching = false;
  const drafts = new Map();

  const grip = $("ask-resize"), expand = $("ask-expand");
  let previousWidth, dragStart;
  function resize(width) {
    panel.style.setProperty("--chat-width", Math.max(410, Math.min(innerWidth, width)) + "px");
  }
  function describeSize() {
    if (!panel.open) return;
    const width = panel.offsetWidth;
    const action = width >= innerWidth ? "Restore chat width" : "Expand chat";
    expand.title = action;
    expand.setAttribute("aria-label", action);
    expand.textContent = width >= innerWidth ? "⤡" : "⤢";
    grip.setAttribute("aria-valuemin", Math.min(410, innerWidth));
    grip.setAttribute("aria-valuemax", innerWidth);
    grip.setAttribute("aria-valuenow", width);
    grip.setAttribute("aria-valuetext", width + " pixels wide");
  }
  expand.onclick = () => {
    if (panel.offsetWidth >= innerWidth) resize(previousWidth || 680);
    else { previousWidth = panel.offsetWidth; resize(innerWidth); }
  };
  grip.onpointerdown = event => {
    if (event.button !== 0) return;
    dragStart = panel.offsetWidth + event.clientX;
    grip.setPointerCapture(event.pointerId);
  };
  grip.onpointermove = event => {
    if (grip.hasPointerCapture(event.pointerId)) resize(dragStart - event.clientX);
  };
  grip.onkeydown = event => {
    const widths = {ArrowLeft: panel.offsetWidth + 32, ArrowRight: panel.offsetWidth - 32,
      Home: 410, End: innerWidth};
    if (!Object.hasOwn(widths, event.key)) return;
    event.preventDefault();
    resize(widths[event.key]);
  };
  new ResizeObserver(describeSize).observe(panel);
  window.addEventListener("resize", describeSize);

  // Use the same marks as Crossby's usage dashboard for the tools it shows.
  const antigravity = "M8 .8Q9 6 15.2 8Q9 10 8 15.2Q7 10 0.8 8Q7 6 8 .8Z";
  const toolShapes = new Map(Object.entries({
    claude: "M8 1.8v12.4M1.8 8h12.4M3.5 3.5l9 9m0-9-9 9",
    codex: "M1.15-6.3a2.25 2.25 0 0 1 2.25 2.25V.05a2.25 2.25 0 0 1-4.5 0v-4.1a2.25 2.25 0 0 1 2.25-2.25Z",
    copilot: "M5.5 3.5h5a4.5 4.5 0 0 1 0 9h-5a4.5 4.5 0 0 1 0-9ZM5.7 7v2m4.6-2v2",
    antigravity,
    "antigravity-cli": antigravity,
    cursor: "M8 1.2 14.2 4.7v6.6L8 14.8l-6.2-3.5V4.7L8 1.2Z M1.8 4.7 8 8.2l6.2-3.5M8 8.2v6.6",
    grok: "M12.5 3.5a6.4 6.4 0 1 0 0 9M4 12.2l8-8.4",
    opencode: "M4 2h8v12H4z M6.5 4.5h3v7h-3z",
    vscode: "m2 5 2-2 7 6.5v-8L14 3v10l-3 1.5v-8L4 13l-2-2 3-3-3-3Z",
  }));

  function toolIcon(id) {
    const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    svg.setAttribute("viewBox", "0 0 16 16");
    svg.setAttribute("class", "ai-tool-icon");
    svg.setAttribute("aria-hidden", "true");
    svg.dataset.tool = id;
    const codex = id === "codex";
    const shape = toolShapes.get(id) || "M1.5 2.5h13v11h-13zM4 5.5 6.5 8 4 10.5M8.5 10.5h3";
    for (let i = 0; i < (codex ? 6 : 1); i++) {
      const path = document.createElementNS(svg.namespaceURI, "path");
      path.setAttribute("d", shape);
      if (codex) path.setAttribute("transform", `translate(8 8) rotate(${i * 60})`);
      svg.append(path);
    }
    return svg;
  }

  let preferredEffort = "";
  effort.onchange = () => { preferredEffort = effort.value; };
  function efforts() {
    const selected = preferredEffort;
    const levels = effortsFor(tool.value, model.value.trim());
    effort.replaceChildren(new Option("Default", ""), ...levels.map(v => new Option(v, v)));
    if (levels.includes(selected)) effort.value = selected;
    effort.disabled = !levels.length;
  }

  function models() {
    const selected = toolById(tool.value);
    indicator.hidden = !selected;
    if (selected) {
      indicator.title = selected.name;
      indicator.setAttribute("aria-label", selected.name);
      indicator.replaceChildren(toolIcon(selected.id));
    }
    const choices = selected?.models || [];
    model.value = "";
    preferredEffort = "";
    $("ask-models").replaceChildren(...choices.map(m => new Option(m.id, m.id)));
    model.disabled = !selected?.takes_model;
    efforts();
  }

  function artifactContext(explicit) {
    const root = reportMount();
    if (!root || mountedRun !== viewedRun()) return "";
    const top = $("rail-sections").getBoundingClientRect().bottom;
    const docs = [...root.querySelectorAll(".artifact[open]:not([hidden])")];
    const doc = explicit || docs.find(el => {
      const rect = el.getBoundingClientRect();
      return rect.bottom > top && rect.top < innerHeight;
    });
    if (!doc) return "";
    const file = doc.querySelector(".file").textContent;
    if (doc.querySelector(".markdown").hidden) return file + " · Markdown source";
    const headings = [...doc.querySelectorAll(".markdown :is(h1,h2,h3,h4,h5,h6)")];
    const heading = headings.filter(el => el.getBoundingClientRect().top <= top + 100).at(-1)
      || headings[0];
    return [file, heading?.textContent.slice(0, 150)].filter(Boolean).join(" · ");
  }

  function current(context = {}) {
    const navPage = document.querySelector("nav [aria-current]")?.dataset.page;
    const page = ["home", "review"].includes(navPage) ? shownSurface : navPage || shownSurface;
    const reading = page === "report" || page === "comments";
    const run = context.run || (context.pr ? null : reading ? viewedRun() :
      page === "running" ? tabStates.get(activeTab)?.job.run : null);
    const kind = ["form", "preview"].includes(page) ? launch.elements.kind.value : "";
    const target = launch.elements.target.value;
    return {
      page, tab: page === "report" ? reportTab : String(activeTab || ""),
      runs: run ? [String(run)] : [], pr: context.pr || (kind === "pr" ? target : ""),
      changes: ["staged", "local"].includes(kind) ? kind : "",
      branch: kind === "branch" ? target : "",
      selected: page === "report" && reportTab === "artifacts" ? artifactContext(context.artifact)
        : page === "report" && reportTab === "findings" && selected?.run === run ? selected.id : "",
      omit: [...removed],
    };
  }

  function display(data) {
    running = Boolean(data.cwd);
    if (running && !exitTimer) exitTimer = setTimeout(checkExit, 1800);
    $("ask-scroll").hidden = running;
    $("ask-stop").hidden = !running;
    terminal.hidden = !running;
    $("ask-settings").hidden = !data.supported;
    $("ask-cli").hidden = data.supported;
    $("ask-start").hidden = !data.supported || running;
    if (running) {
      if (data.url && terminal.getAttribute("src") !== data.url) terminal.src = data.url;
      if (!data.url) error.textContent = "Terminal disconnected. Reopen Ask or end the session.";
      return;
    }
    terminal.removeAttribute("src");
    folder.replaceChildren(...data.folders.map(path => new Option(path, path)));
    folder.value = data.folder;
    select.replaceChildren(new Option("Select a run…", ""),
      ...latestRuns.filter(r => !launchPage.runs.includes(String(r.id)))
        .map(r => new Option("#" + r.id + " · " + r.target, r.id)));
    $("ask-chips").replaceChildren(...Object.entries(data.fields).map(([key, value]) =>
      makeButton(key + " · " + value + " ×", () => {
        const run = key.match(/^run (\d+)$/);
        if (run) launchPage.runs = launchPage.runs.filter(id => id !== run[1]);
        else removed.add(key);
        launchPage.omit = [...removed];
        return preview();
      })));
    $("ask-send").disabled = !tool.value;
    if (!tool.value) error.textContent = "Install Claude Code or Codex to start Ask.";
  }

  async function preview() {
    const index = ++version;
    $("ask-send").disabled = true;
    try {
      const data = await api("ask-context", launchPage);
      if (index === version) display(data);
    } catch (err) {
      if (index !== version) return;
      error.textContent = err.message;
      if (launchPage.folder && err.message.includes("checkout is no longer available")) {
        delete launchPage.folder;
        await preview();
      }
    }
  }

  async function open(context = {}) {
    if (!config) return;
    if (launching) { if (!panel.open) panel.show(); return; }
    if (!initialized) {
      const tools = config.tools.filter(t => ["claude", "codex"].includes(t.id));
      tool.replaceChildren(...tools.map(t => new Option(t.name, t.id)));
      models();
      initialized = true;
    }
    const scope = JSON.stringify({...current(context), omit: []});
    if (running) {
      launchPage = current(context);
    } else if (draftPage !== scope) {
      if (draftPage) drafts.set(draftPage, {page: launchPage, text: question.value});
      const draft = drafts.get(scope);
      drafts.delete(scope);
      removed = new Set(draft?.page.omit);
      launchPage = draft?.page || current(context);
      question.value = draft?.text || "";
      draftPage = scope;
    }
    if (context.quote && !running) {
      const quote = context.quote.slice(0, 4000).replace(/^/gm, "> ");
      const excerpt = "From " + artifactContext(context.artifact) + "\n" + quote;
      if (!question.value.includes(excerpt)) {
        question.value += (question.value ? "\n\n" : "") + excerpt + "\n\n";
      }
    }
    error.textContent = "";
    if (!panel.open) panel.show();
    await preview();
    if (running) {
      if (context.run || context.pr || context.artifact) {
        lastPage = JSON.stringify(current());
        await updatePage(launchPage);
      } else {
        lastPage = "";
        await refresh();
      }
      terminal.focus();
      if (context.quote) {
        if (!$("copy-fallback").open) {
          await copy(context.quote);
          if (!$("copy-fallback").open) notify("Selection copied. Paste it into the active Ask session.");
        }
      }
    } else question.focus();
  }

  async function send(event) {
    event.preventDefault();
    if (running || launching || $("ask-send").disabled) return;
    launching = true;
    const startingPage = JSON.stringify(current());
    question.readOnly = true;
    $("ask-send").disabled = true;
    error.textContent = "";
    try {
      await updates.catch(() => {});
      const data = await api("ask", {page: {...launchPage, folder: folder.value}, tool: tool.value,
        model: model.value.trim(), effort: effort.value, question: question.value.trim()});
      display(data);
      if (!running) throw new Error("The tool exited. Check the installation or start magoo ask in a terminal.");
      question.value = "";
      lastPage = startingPage;
      await refresh();
      terminal.focus();
    } catch (err) {
      error.textContent = err.message;
      $("ask-send").disabled = false;
      if (err.message.includes("checkout is no longer available")) await preview();
    } finally {
      launching = false;
      question.readOnly = false;
    }
  }

  async function checkExit() {
    if (!running) { exitTimer = null; return; }
    try {
      const data = await api("ask-status", {});
      if (!running) { exitTimer = null; return; }
      if (!data.running) {
        exitTimer = null;
        running = false;
        draftPage = "";
        if (panel.open) await open();
        return;
      }
    } catch (err) { error.textContent = err.message; }
    exitTimer = running ? setTimeout(checkExit, 1800) : null;
  }

  function updatePage(page) {
    updates = updates.catch(() => {}).then(() => api("ask-page", page));
    return updates;
  }

  async function refresh() {
    if (!running) return;
    const page = current(), key = JSON.stringify(page);
    if (key === lastPage) return;
    lastPage = key;
    try {
      const data = await updatePage(page);
      if (lastPage === key && running) display(data);
    } catch (err) {
      if (lastPage === key) lastPage = "";
      error.textContent = err.message;
    }
  }

  function selectFinding(event) {
    const finding = event.composedPath().find(el => el.classList?.contains("finding"));
    if (finding) selected = {run: viewedRun(), id: finding.id.replace(/^finding-/, "")};
  }
  $("report-host").addEventListener("click", selectFinding);
  $("report-host").addEventListener("focusin", selectFinding);
  document.addEventListener("click", event => {
    if (!panel.contains(event.target)) queueMicrotask(refresh);
  });
  folder.onchange = () => { launchPage.folder = folder.value; preview(); };
  select.onchange = () => { if (select.value) launchPage.runs.push(select.value); preview(); };
  command($("ask-stop"), async () => {
    running = false;
    await updates.catch(() => {});
    await api("ask-stop", {});
    draftPage = "";
    await open();
  });
  tool.onchange = models;
  model.oninput = efforts;
  $("ask-form").onsubmit = send;
  if (!navigator.platform.includes("Mac")) $("ask-open").querySelector("kbd").textContent = "Ctrl K";
  $("ask-open").onclick = () => open();
  $("ask-close").onclick = () => panel.close();
  question.onkeydown = event => {
    if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
      event.preventDefault();
      $("ask-form").requestSubmit();
    }
  };
  document.addEventListener("keydown", event => {
    if (document.querySelector("dialog:modal")) return;
    if (event.key === "Escape" && panel.open) panel.close();
    if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === "k") {
      event.preventDefault();
      if (panel.open) panel.close();
      else open();
    }
  });
  return {open, refresh};
})();
