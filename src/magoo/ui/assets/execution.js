"use strict";

function elapsed(seconds) {
  const n = Math.round(seconds);
  if (n < 60) return n + "s";
  if (n < 3600) return Math.floor(n / 60) + "m " + n % 60 + "s";
  return Math.floor(n / 3600) + "h " + Math.floor(n / 60) % 60 + "m";
}

function renderEstimate(estimate) {
  const panel = $("estimate");
  panel.hidden = !estimate;
  if (!estimate) return;
  const money = estimate.usd === null ? "Unavailable" : estimate.usd > 0 && estimate.usd < .01
    ? "< $0.01" : "$" + estimate.usd.toFixed(2);
  const metric = (label, value, note) => part("div", "estimate-item",
    part("span", "", label), part("strong", "", value), part("span", "", note));
  const sample = count => count + (count === 1 ? " review" : " reviews");
  panel.replaceChildren(
    metric("Model sessions", String(estimate.sessions), "Up to " + estimate.max_sessions + " with retries"),
    metric("Estimated duration", estimate.samples ? (estimate.seconds < 1 ? "< 1s" : elapsed(estimate.seconds)) : "No history",
      estimate.samples ? sample(estimate.samples) : elapsed(estimate.timeout) + " limit per turn"),
    metric("Estimated cost", money, estimate.cost_samples
      ? sample(estimate.cost_samples) + " with full costs [Calculated · history]" : "No complete USD data"),
    part("p", "hint", "Medians from recent local reviews with matching seats and similar file counts. Costs use only provider-reported charges, including retries.")
  );
}

const stepLabels = {
  snapshot: "Prepare snapshot", baseline: "Blind baseline", challenger: "Draft challenge",
  synthesizer: "Reconcile & classify", "final-challenge": "Final challenge", reporting: "Reporting",
};
const stepStates = {waiting: "Waiting", running: "Running", retrying: "Retrying", passed: "Done",
  failed: "Failed", reused: "Reused", stopped: "Stopped", skipped: "Skipped"};
const stepKey = step => step.phase + "/" + step.id;
const stepName = step => stepLabels[step.phase] || reviewerTitle(step.id);
const stepTime = step => step.seconds == null ? "" : " · " + elapsed(step.seconds);

function activeExecutionSteps(execution) {
  return execution?.steps.filter(step => ["running", "retrying"].includes(step.state)) || [];
}

function activeExecutionPhase(execution) {
  if (!execution) return "";
  const active = activeExecutionSteps(execution);
  if (active.length > 1) return "Parallel review";
  const step = active[0];
  if (!step) return "Between stages";
  if (step.phase !== "reviewer") return stepName(step);
  return step.id === "reviewer" ? "Lens review" : stepName(step) + " review";
}

function renderExecution(state, surface) {
  const box = $("execution");
  const job = state?.job;
  const run = job?.execution;
  const preview = surface === "preview";
  box.hidden = !run || (run.seconds === null && !preview) || surface === "comments" || surface === "home"
    || (pinnedRun != null && pinnedRun !== job.run);
  if (box.hidden) return;
  const live = surface === "running";
  const identity = [job.tab, job.run, job.preview, surface].join("/");
  if (box.dataset.job !== identity) {
    box.dataset.job = identity;
    box.open = live || job.status !== "done";
  }
  const steps = run.steps;
  const done = steps.filter(s => ["passed", "reused"].includes(s.state)).length;
  const failed = steps.filter(s => s.state === "failed").length;
  const running = activeExecutionSteps(run);
  const summary = preview ? [run.recipe, steps.length + " stages"] :
    [run.recipe, done + "/" + steps.length + " complete",
      failed ? failed + " failed" : "", running.length ? running.length + " active" : "", elapsed(run.seconds)];
  $("execution-title").textContent = preview ? "Review plan" : "Execution map";
  $("execution-summary").textContent = summary.filter(Boolean).join(" · ");
  const selected = steps.find(s => stepKey(s) === state.selectedStep)
    || steps.find(s => ["failed", "retrying", "stopped"].includes(s.state))
    || running[0] || (preview ? steps[0] : steps.at(-1));
  const map = $("execution-map");
  const detail = $("execution-detail");
  // A clock tick must not replace buttons under the pointer or steal keyboard focus.
  const stamp = JSON.stringify([identity, job.status, state.selectedStep, steps],
    (key, value) => key === "seconds" ? undefined : value);
  if (box.dataset.stamp === stamp) {
    if (preview) return;
    const byKey = new Map(steps.map(step => [stepKey(step), step]));
    for (const button of map.querySelectorAll("button")) {
      const step = byKey.get(button.dataset.step);
      button.querySelector(".step-state").textContent = stepStates[step.state] + stepTime(step);
    }
    detail.querySelector(".step-state").textContent = stepStates[selected.state] + stepTime(selected);
    return;
  }
  box.dataset.stamp = stamp;
  const focused = map.contains(document.activeElement) && document.activeElement.dataset.step;
  const following = detail.contains(document.activeElement);
  const parallel = steps.filter(s => s.phase === "reviewer" || s.phase === "baseline");
  function node(s) {
    const icon = {"final-challenge": "final", snapshot: "baseline"}[s.phase] || s.phase;
    const meta = [s.model || s.tool, s.attempt > 1 ? "Attempt " + s.attempt : ""].filter(Boolean).join(" · ");
    const identity = ["reviewer", "baseline"].includes(s.phase) && s.tone
      ? "reviewer tone-" + s.tone : "";
    const copy = part("span", "step-text", part("strong", identity, stepName(s)));
    if (meta) copy.append(part("small", "", ...(s.tool ? [toolIcon(s.tool)] : []), meta));
    const badge = part("span", "step-state", stepStates[s.state] + stepTime(s));
    badge.hidden = preview;
    const button = part("button", "step-node", stageIcon(icon), copy, badge);
    button.type = "button";
    button.dataset.step = stepKey(s);
    button.dataset.state = s.state;
    button.setAttribute("aria-pressed", String(s === selected));
    button.setAttribute("aria-controls", "execution-detail");
    button.onclick = () => {
      state.selectedStep = stepKey(s);
      renderExecution(state, surface);
    };
    return button;
  }
  const path = [];
  for (const step of steps) {
    if (!parallel.includes(step)) path.push(node(step));
    else if (step === parallel[0]) {
      const group = part("div", "step-group", part("strong", "",
        parallel.length === 1 ? "Reviewer" : "Parallel review"), ...parallel.map(node));
      path.push(group);
    }
  }
  map.replaceChildren(...path);
  if (focused) [...map.querySelectorAll("button")].find(b => b.dataset.step === focused)?.focus({preventScroll: true});
  const status = part("p", "step-state", stepStates[selected.state] + stepTime(selected));
  status.dataset.state = selected.state;
  status.hidden = preview;
  detail.replaceChildren(status, part("h2", "", stepName(selected)));
  const item = (label, value) => detail.append(part("div", "step-fact",
    part("small", "", label), value instanceof Node ? value : part("p", "", value)));
  if (selected.tool) {
    item("Tool and model", part("p", "", toolIcon(selected.tool),
      selected.tool + " · " + (selected.model || "Default model")));
    item("Effort", selected.effort || "Default");
  }
  if (selected.attempt) item("Attempt", String(selected.attempt));
  if (selected.state === "reused") item("Resume", "Reused the validated result from this run.");
  if (selected.lenses.length) {
    const lenses = part("div", "step-lenses");
    for (const id of selected.lenses) {
      const lens = config.lenses.find(l => l.id === id);
      lenses.append(part("span", "recipe-tag", ...(lens ? [lensIcon(id)] : []), lens?.label || id));
    }
    item("Assigned lenses", lenses);
  }
  if (selected.detail) item(selected.state === "retrying" ? "Previous attempt" : "Details", selected.detail);
  if (selected.phase === "snapshot" && !selected.detail) item("Target", job.options?.target || "Saved snapshot");
  if (selected.phase === "reporting" && !selected.detail) item("Output", "Verify the review evidence and prepare local drafts.");
  if (live && state.selectedStep) {
    const follow = part("button", "", "Follow active stage");
    follow.type = "button";
    follow.onclick = () => {
      state.selectedStep = undefined;
      renderExecution(state, surface);
      map.querySelector('[aria-pressed=true]')?.focus();
    };
    detail.append(follow);
    if (following) follow.focus({preventScroll: true});
  }
}
