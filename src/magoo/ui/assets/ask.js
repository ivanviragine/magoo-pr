"use strict";

window.askMagoo = (() => {
  const panel = $("ask-panel");
  const tool = $("ask-tool"), model = $("ask-model"), effort = $("ask-effort");
  const question = $("ask-question"), mode = $("ask-mode"), pr = $("ask-pr");
  const select = $("ask-select"), log = $("ask-log"), error = $("ask-error");
  let light = false, initialized = false, pending = "", scope = "";
  let runs = [], history = [], openedRun;

  function efforts() {
    const levels = effortsFor(tool.value, model.value);
    effort.replaceChildren(new Option("Default", ""), ...levels.map(v => new Option(v, v)));
    effort.disabled = !levels.length;
  }

  function models() {
    const choices = toolById(tool.value)?.models || [];
    model.replaceChildren(new Option("Default", ""), ...choices.map(m => new Option(m.id, m.id)));
    model.disabled = !choices.length;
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
    $("ask-privacy").textContent = light
      ? "One agent uses the Magoo skill on the diff only. No managed run or GitHub post. " +
        (mode.value === "local" ? "Includes untracked files. " : "") +
        "The selected tool receives the diff and recent chat."
      : "The selected tool receives recent chat and the attached runs’ status, reviewer details and recorded findings. Chat stays in this tab until reload.";
    const suggestions = light ? ["Look for regressions and suggest tests.", "Which changes could block merging?"]
      : runs.length > 1 ? ["What changed between these runs?", "Which findings are still open?"]
      : ["Summarize the blockers and next steps.", "What evidence supports the top finding?"];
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

  function message(who, text, css = "") {
    const item = part("article", css, part("strong", "", who), text);
    log.append(item);
    item.scrollIntoView({block: "nearest"});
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
      tool: tool.value, model: model.value, effort: effort.value,
      mode: light ? mode.value : "runs", runs: light ? [] : runs,
      target: light && mode.value === "pr" ? pr.value.trim() : "",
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
      $("ask-context").textContent = (light ? "Skill review · Diff only · " : "") + reply.label;
      controls();
      message(tool.value + " · " + reply.model, reply.answer);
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
  model.onchange = efforts;
  mode.onchange = refresh;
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
