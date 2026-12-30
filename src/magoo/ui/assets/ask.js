"use strict";

window.askMagoo = (() => {
  const panel = $("ask-panel");
  const tool = $("ask-tool"), model = $("ask-model"), effort = $("ask-effort");
  const indicator = $("ask-tool-icon");
  const question = $("ask-question"), mode = $("ask-mode"), pr = $("ask-pr");
  const select = $("ask-select"), log = $("ask-log"), error = $("ask-error");
  let light = false, initialized = false, pending = "", scope = "";
  let runs = [], history = [], openedRun;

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

  function controls() {
    const busy = Boolean(pending);
    $("ask-settings").disabled = busy;
    $("ask-settings").hidden = Boolean(scope);
    $("ask-context").hidden = !scope;
    $("ask-new").disabled = busy;
    $("ask-send").hidden = busy;
    $("ask-send").disabled = !tool.value || (!light && !runs.length);
    $("ask-send").textContent = light && !scope ? "Review diff" : "Send";
    $("ask-stop").hidden = !busy;
    question.disabled = busy;
    question.placeholder = scope ? "Ask a follow-up…" : light
      ? "Optional focus, e.g. check retry behavior…" : "Ask about findings, evidence or progress…";
  }

  function refresh() {
    if (!panel.open || scope || pending) return;
    const available = latestRuns.filter(r => !runs.includes(r.id));
    select.replaceChildren(new Option(latestRuns.length ? "Choose a run…" : "No saved runs yet", ""),
      ...available.map(r => new Option(`Run ${r.id} · ${r.target} · ${r.status}`, r.id)));
    select.disabled = !available.length || runs.length >= 3;
    $("ask-chips").replaceChildren(...runs.map(id => {
      const run = latestRuns.find(r => r.id === id);
      const chip = part("button", "", `Run ${id} · ${run?.target || run?.status || "Selected"} ×`);
      chip.type = "button";
      chip.setAttribute("aria-label", "Remove run " + id);
      chip.onclick = () => { runs = runs.filter(n => n !== id); refresh(); };
      return chip;
    }));
    $("ask-run-context").hidden = light;
    $("ask-diff-context").hidden = !light;
    $("ask-discuss").setAttribute("aria-pressed", String(!light));
    $("ask-light").setAttribute("aria-pressed", String(light));
    pr.hidden = mode.value !== "pr";
    $("ask-github-option").hidden = light ? mode.value !== "pr" :
      !runs.some(id => {
        const run = latestRuns.find(r => r.id === id);
        return !run || run.target?.startsWith("pr:");
      });
    const github = !$("ask-github-option").hidden && $("ask-github").checked;
    $("ask-privacy").textContent = light
      ? "One agent uses the Magoo skill on the diff only. No managed run or GitHub post. " +
        (mode.value === "local" ? "Includes untracked files. " : "") +
        "The selected tool receives the diff and recent chat." +
        (github ? " Follow-ups also include GitHub comments, reviews and threads." : "")
      : "The selected tool receives recent chat and the attached runs’ status, reviewer details and recorded findings." +
        (github ? " Each reply checks GitHub comments, reviews and inline threads." : "");
    const suggestions = light ? ["Look for regressions and suggest tests.", "Which changes could block merging?"]
      : runs.length > 1 ? ["What changed between these runs?", "Which findings are still open?"]
      : ["Summarize the blockers and next steps.", "What evidence supports the top finding?"];
    if (github && !light) suggestions.push("Do any GitHub comments already cover these findings? Link the matching threads.");
    $("ask-suggestions").replaceChildren(...suggestions.map(text => {
      const button = part("button", "", text);
      button.type = "button";
      button.onclick = () => { question.value = text; question.focus(); };
      return button;
    }));
    controls();
  }

  function currentRun() {
    if ($("review-workspace").hidden) return null;
    return ["report", "comments"].includes(shownSurface) ? viewedRun() : tabStates.get(activeTab)?.job.run;
  }

  function reset(context = {}) {
    if (pending) return;
    history = [];
    scope = "";
    log.replaceChildren();
    question.value = error.textContent = "";
    openedRun = currentRun();
    const run = context.run || openedRun || latestRuns[0]?.id;
    runs = run ? [run] : [];
    const kind = context.pr ? "pr" : launch.elements.kind.value;
    pr.value = context.pr || (kind === "pr" ? launch.elements.target.value.trim() : "");
    light = Boolean(context.pr) || !run || Boolean(!context.run && !openedRun &&
      !$("review-workspace").hidden && (pr.value || ["local", "staged"].includes(kind)));
    mode.value = ["local", "staged"].includes(kind) ? kind : "pr";
    refresh();
    if (!tool.value) error.textContent = "No installed AI tools found. Check magoo tools and restart the workspace.";
  }

  function open(context = {}) {
    if (!config) return;
    const specific = context.run || context.pr;
    if (specific && !pending && (scope || question.value) &&
        !confirm("Start a new chat for this selection? This clears the current chat and draft.")) return;
    if (!panel.open) panel.show();
    if (!initialized) {
      tool.replaceChildren(...config.tools.map(t => new Option(t.name, t.id)));
      models();
      initialized = true;
      reset(context);
    } else if (!pending && (specific || (!scope && !question.value && currentRun() &&
        currentRun() !== openedRun))) reset(context);
    else refresh();
    if (!pending) question.focus();
  }

  function message(who, text, css = "", id = "") {
    const by = part("strong", "", who);
    if (id) by.prepend(toolIcon(id));
    const item = part("article", css, by, text);
    log.append(item);
    item.scrollIntoView({block: css === "ask-user" ? "nearest" : "start"});
    return item;
  }

  async function send(event) {
    event.preventDefault();
    if (pending || $("ask-send").disabled) return;
    error.textContent = "";
    if (light && mode.value === "pr" && !pr.value.trim()) {
      error.textContent = "Enter a PR number or URL.";
      pr.focus();
      return;
    }
    const text = question.value.trim() || (light && !scope ? "Review this diff and prioritize the findings." : "");
    if (!text) { question.focus(); return; }
    const turn = {
      tool: tool.value, model: model.value.trim(), effort: effort.value,
      mode: light ? mode.value : "runs", runs: light ? [] : runs,
      target: light && mode.value === "pr" ? pr.value.trim() : "",
      github: !$("ask-github-option").hidden && $("ask-github").checked,
      question: text, history, scope,
    };
    pending = crypto.randomUUID();
    const item = message("You", text, "ask-user");
    question.value = "";
    $("ask-progress").textContent = light && !scope ? "Reviewing the diff…" : "Reading the evidence…";
    controls();
    try {
      const reply = await api("ask", {request_id: pending, turn});
      scope = reply.scope;
      history = [...history, {question: text, answer: reply.answer}].slice(-6);
      $("ask-context").textContent = (light ? "Skill review · " : "") + reply.label;
      controls();
      const body = part("div", "ask-reply");
      // Only the server's sanitized review Markdown renderer supplies HTML.
      body.innerHTML = reply.html;
      for (const source of reply.sources) body.append(part("p", "ask-source", "GitHub · " + source));
      message((toolById(turn.tool)?.name || turn.tool) + " · " + reply.model + " · " + reply.route, body, "", turn.tool);
    } catch (err) {
      item.remove();
      question.value = text;
      error.textContent = err.message;
    } finally {
      pending = "";
      $("ask-progress").textContent = "";
      controls();
      if (panel.open) question.focus();
    }
  }

  if (!navigator.platform.includes("Mac")) $("ask-open").querySelector("kbd").textContent = "Ctrl K";
  $("ask-open").onclick = () => open();
  $("ask-close").onclick = () => panel.close();
  $("ask-new").onclick = () => { reset(); question.focus(); };
  $("ask-discuss").onclick = () => { light = false; refresh(); };
  $("ask-light").onclick = () => { light = true; refresh(); };
  select.onchange = () => { if (select.value) runs.push(Number(select.value)); refresh(); };
  tool.onchange = models;
  model.oninput = efforts;
  mode.onchange = refresh;
  $("ask-github").onchange = refresh;
  $("ask-form").onsubmit = send;
  $("ask-stop").onclick = async () => {
    const id = pending;
    try {
      await api("ask-stop", {request_id: id});
      if (pending === id) $("ask-progress").textContent = "Stopping…";
    } catch (err) { if (pending === id) error.textContent = err.message; }
  };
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
  window.addEventListener("pagehide", () => {
    if (pending) fetch("/api/ask-stop", {
      method: "POST", keepalive: true, headers: {"Content-Type": "application/json", "X-Magoo-Token": token},
      body: JSON.stringify({request_id: pending}),
    }).catch(() => {});
  });
  return {open, refresh};
})();
