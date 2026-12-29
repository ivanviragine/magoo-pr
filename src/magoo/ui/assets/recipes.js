"use strict";

let loadedRecipe;
let recipeMode = "flow";
let recipeEditable = false;
let formDirty = false;
let yamlDirty = false;
let seatSeq = 0;
let selectedStage;
let validationTimer;
let editorVersion = 0;
let libraryVersion = 0;
let pendingSave;
let recipeCheckVersion = 0;
const reviewerCards = () => [...$("reviewer-seats").children];

const effortFallback = ["low", "medium", "high", "xhigh", "max"];

function blankSeat() {
  return {
    tool: "", model: "", effort: "", instructions: "", skills: [], mcp: [], search_commands: false,
  };
}

function splitList(value) {
  return value.split(",").map(item => item.trim()).filter(Boolean);
}

function toolById(id) {
  return config.tools.find(tool => tool.id === id);
}

function effortsFor(toolId, modelId) {
  const tool = toolById(toolId);
  if (!tool) return effortFallback;
  const model = tool.models?.find(item => item.id === modelId);
  if (tool.effort_requires_model && !modelId) return [];
  return model?.efforts ?? tool.efforts ?? [];
}

function showRecipeError(message) {
  const error = $("recipe-form-error");
  error.hidden = !message;
  error.textContent = message || "";
}

function applyTimeout(value) {
  const match = String(value || "15m").trim().match(/^(\d+(?:\.\d+)?)(s|m|h)?$/);
  $("recipe-timeout-amount").value = match ? match[1] : "15";
  $("recipe-timeout-unit").value = match?.[2] || "m";
}

function timeoutValue() {
  return ($("recipe-timeout-amount").value.trim() || "15") + $("recipe-timeout-unit").value;
}

function applyRecipeLocks() {
  for (const key of ["baseline", "synth", "final"]) {
    $(key + "-seat").hidden = $(key + "-same").checked;
  }
  $("provider-list").hidden = !$("provider-only").checked;
}

function setRecipeEditable(edit) {
  for (const parent of [$("recipe-inspector"), $("description-field")]) {
    for (const field of parent.querySelectorAll("input, select, textarea, button")) {
      field.disabled = !edit;
    }
  }
  $("add-reviewer").hidden = !edit;
  $("recipe-yaml").readOnly = !edit;
  applyRecipeLocks();
}

function mountSeat(seat, inherit = false) {
  const card = document.createElement("div");
  card.className = "seat-fields";
  card.innerHTML = `
    <div class="fields">
      <label>Tool <select data-seat="tool"></select></label>
      <label data-seat="model-field">Model
        <input data-seat="model" placeholder="Recipe default" autocomplete="off" spellcheck="false">
      </label>
      <label data-seat="effort-field">Effort <select data-seat="effort"></select></label>
    </div>
    <details>
      <summary>More for this seat</summary>
      <div class="seat-more">
        <label>Extra instructions <textarea data-seat="instructions" rows="3"></textarea></label>
        <label>Skills
          <input data-seat="skills" placeholder="folder names, separated by commas" autocomplete="off" spellcheck="false">
        </label>
        <label>MCP servers
          <input data-seat="mcp" placeholder="server names, separated by commas" autocomplete="off" spellcheck="false">
        </label>
        <label class="check"><input data-seat="search" type="checkbox"> Allow search commands</label>
      </div>
    </details>`;
  const tool = card.querySelector("[data-seat=tool]");
  const model = card.querySelector("[data-seat=model]");
  const effort = card.querySelector("[data-seat=effort]");
  const list = document.createElement("datalist");
  list.id = "seat-models-" + (++seatSeq);
  model.setAttribute("list", list.id);
  card.append(list);
  const source = seat || {};
  // A blank field can explicitly reset a setting in a YAML override.
  const resets = key => Object.hasOwn(source, key) && !source[key];
  const emptyLabel = key => inherit && !resets(key) ? "Inherit" : "Default";
  if (inherit) model.placeholder = emptyLabel("model");

  function fillTools() {
    const options = [new Option(emptyLabel("tool"), "")];
    for (const item of config.tools) options.push(new Option(item.name, item.id));
    if (source.tool && !config.tools.some(item => item.id === source.tool)) {
      options.push(new Option(source.tool, source.tool));
    }
    tool.replaceChildren(...options);
    tool.value = source.tool || "";
  }

  function syncModel(clear) {
    const chosen = toolById(tool.value);
    if (clear) model.value = "";
    const allowModel = chosen ? chosen.takes_model : Boolean(tool.value || inherit);
    card.querySelector("[data-seat=model-field]").hidden = !(allowModel || model.value.trim());
    list.replaceChildren(...(chosen?.models || []).map(item => new Option(item.id)));
  }

  function fillEfforts(preferred) {
    let efforts = effortsFor(tool.value, model.value.trim());
    const original = model.value === (source.model || "") && tool.value === (source.tool || "");
    if (original && preferred && !efforts.includes(preferred)) efforts = [...efforts, preferred];
    effort.replaceChildren(
      new Option(emptyLabel("effort"), ""),
      ...efforts.map(item => new Option(item, item)),
    );
    effort.value = efforts.includes(preferred) ? preferred : "";
    card.querySelector("[data-seat=effort-field]").hidden = !efforts.length;
  }

  fillTools();
  model.value = source.model || "";
  syncModel(false);
  fillEfforts(source.effort || "");
  card.querySelector("[data-seat=instructions]").value = source.instructions || "";
  card.querySelector("[data-seat=skills]").value = (source.skills || []).join(", ");
  card.querySelector("[data-seat=mcp]").value = (source.mcp || []).join(", ");
  card.querySelector("[data-seat=search]").checked = Boolean(source.search_commands);
  const extras = source.instructions || (source.skills || []).length
    || (source.mcp || []).length || source.search_commands;
  if (extras) card.querySelector("details").open = true;
  tool.addEventListener("change", () => {
    syncModel(true);
    fillEfforts("");
  });
  model.addEventListener("input", () => fillEfforts(effort.value));
  card.read = () => {
    const values = {
      tool: tool.value,
      model: model.value.trim(),
      effort: effort.value,
      instructions: card.querySelector("[data-seat=instructions]").value.trim(),
      skills: splitList(card.querySelector("[data-seat=skills]").value),
      mcp: splitList(card.querySelector("[data-seat=mcp]").value),
      search_commands: card.querySelector("[data-seat=search]").checked,
    };
    if (!inherit) return values;
    return Object.fromEntries(Object.entries(values).filter(([key, value]) => {
      if (["tool", "model", "effort"].includes(key)) return value || resets(key);
      return Object.hasOwn(source, key) || (Array.isArray(value) ? value.length : value);
    }));
  };
  return card;
}

function projectLenses() {
  return config.project_lenses || [];
}

function refreshCustomAssignments() {
  for (const card of $("reviewer-seats").children) card.syncCustom?.();
  if (loadedRecipe && recipeMode !== "yaml") {
    setRecipeEditable(recipeEditable);
    if (recipeMode === "coverage") drawMatrix();
    else drawRecipe();
  }
}

function mountReviewer(reviewer) {
  const card = document.createElement("article");
  card.className = "seat-card";
  const remove = document.createElement("button");
  remove.type = "button";
  remove.className = "remove-reviewer";
  remove.textContent = "Remove reviewer";
  remove.onclick = () => {
    if (reviewerCards().length < 2) return;
    selectedStage = card.previousElementSibling || card.nextElementSibling;
    card.remove();
    editRecipe();
    focusInspector();
  };
  const name = document.createElement("label");
  const idInput = document.createElement("input");
  idInput.value = reviewer.id || "reviewer";
  idInput.maxLength = 32;
  idInput.autocomplete = "off";
  idInput.spellcheck = false;
  name.append("Seat name", idInput);
  const seat = mountSeat(reviewer);
  const builtinIds = () => config.lenses.map(item => item.id);
  const selected = new Set(reviewer.lenses === "all" ? builtinIds() : reviewer.lenses);
  const choice = document.createElement("div");
  choice.className = "section-heading";
  const title = document.createElement("strong");
  title.textContent = "Assigned lenses";
  const every = document.createElement("button");
  every.type = "button";
  every.textContent = "Select all nine";
  every.onclick = () => {
    for (const box of boxes) box.checked = true;
    syncLenses();
    editRecipe();
  };
  choice.append(title, every);
  const grid = document.createElement("div");
  grid.className = "lens-grid";
  const choices = (config.lenses || []).map(item => ({...item}));
  const boxes = choices.map(item => {
    const label = document.createElement("label");
    label.className = "check";
    const box = document.createElement("input");
    box.type = "checkbox";
    box.value = item.id;
    box.checked = selected.has(item.id);
    label.append(box, document.createTextNode(item.label));
    grid.append(label);
    return box;
  });
  const customCaption = document.createElement("p");
  customCaption.className = "hint";
  customCaption.textContent = "Project lenses are assigned separately.";
  const customGrid = document.createElement("div");
  customGrid.className = "lens-grid";
  const customBoxes = new Map();
  const checklists = document.createElement("details");
  const summary = document.createElement("summary");
  summary.textContent = "Lens checklists";
  const list = document.createElement("div");
  list.className = "lens-checklist";
  const hint = document.createElement("p");
  hint.className = "hint";
  hint.textContent = "Edit a checklist to replace it for this seat. Clear it to keep that lens's own text.";
  list.append(hint);
  const areas = Object.create(null);
  const overrides = Object.assign(Object.create(null), reviewer.lens_instructions);
  function ensureArea(id, label, baseline) {
    const builtin = (baseline || "").trim();
    if (!areas[id]) {
      const row = document.createElement("label");
      row.dataset.lensRow = id;
      const name = document.createElement("span");
      const area = document.createElement("textarea");
      area.rows = 5;
      area.value = (overrides[id] || builtin).trim();
      area.dataset.baseline = builtin;
      areas[id] = area;
      row.append(name, area);
      list.append(row);
    }
    const row = areas[id].closest("[data-lens-row]");
    row.firstChild.textContent = label;
    if (areas[id].value.trim() === areas[id].dataset.baseline) areas[id].value = builtin;
    areas[id].dataset.baseline = builtin;
  }
  for (const item of config.lenses || []) ensureArea(item.id, item.label, item.instructions);
  if (Object.keys(overrides).length) checklists.open = true;
  checklists.append(summary, list);
  function renderCustomChoices() {
    const defined = projectLenses();
    const known = new Set(defined.map(lens => lens.id));
    const previous = new Map([...customBoxes].map(([id, box]) => [id, box.checked]));
    const missing = [...new Set([...selected, ...previous.keys()])].filter(id =>
      !builtinIds().includes(id) && !known.has(id) && (previous.get(id) ?? selected.has(id)));
    customGrid.replaceChildren();
    customBoxes.clear();
    const rows = [
      ...defined.map(lens => ({id: lens.id, label: lens.heading || lens.id, instructions: lens.instructions})),
      ...missing.map(id => ({id, label: id + " (not in this project)", instructions: ""})),
    ];
    customCaption.hidden = !rows.length;
    customGrid.hidden = !rows.length;
    for (const lens of rows) {
      const label = document.createElement("label");
      label.className = "check";
      const box = document.createElement("input");
      box.type = "checkbox";
      box.value = lens.id;
      box.checked = previous.has(lens.id) ? previous.get(lens.id) : selected.has(lens.id);
      box.addEventListener("change", syncLenses);
      customBoxes.set(lens.id, box);
      label.append(box, document.createTextNode(lens.label));
      customGrid.append(label);
      ensureArea(lens.id, lens.label, lens.instructions);
    }
  }
  const assignedIds = () => {
    const builtin = boxes.filter(box => box.checked).map(box => box.value);
    const extra = [...customBoxes.values()].filter(box => box.checked && box.value).map(box => box.value);
    return [...builtin, ...extra];
  };
  function syncLenses() {
    every.hidden = boxes.every(box => box.checked);
    const assigned = new Set(assignedIds());
    for (const [id, area] of Object.entries(areas)) {
      area.closest("[data-lens-row]").hidden = !assigned.has(id);
    }
  }
  card.lensBoxes = () => [...boxes, ...customBoxes.values()];
  card.syncCustom = () => {
    renderCustomChoices();
    syncLenses();
  };
  for (const box of boxes) box.addEventListener("change", syncLenses);
  card.syncCustom();
  card.append(name, seat, choice, grid, customCaption, customGrid, checklists, remove);
  card.read = () => {
    const ids = assignedIds();
    const onlyBuiltin = ids.every(id => builtinIds().includes(id));
    const lenses = ids.length === boxes.length && onlyBuiltin ? "all" : ids;
    const lens_instructions = Object.create(null);
    for (const id of ids) {
      const area = areas[id];
      if (!area) continue;
      const text = area.value.trim();
      if (text && text !== area.dataset.baseline) lens_instructions[id] = text;
    }
    return {...seat.read(), id: idInput.value.trim(), lenses, lens_instructions};
  };
  return card;
}

function placeSeat(host, seat, inherit = false) {
  host.replaceChildren(mountSeat(seat, inherit));
}

function coveredLenses() {
  const all = new Set((config.lenses || []).map(item => item.id));
  const covered = new Set();
  for (const card of $("reviewer-seats").children) {
    const lenses = card.read().lenses;
    if (lenses === "all") return all;
    for (const id of lenses) covered.add(id);
  }
  return covered;
}

function suggestedReviewer() {
  const ids = [...$("reviewer-seats").children].map(card => card.read().id);
  let number = ids.length + 1;
  let id = number === 1 ? "reviewer" : "reviewer-" + number;
  while (ids.includes(id)) {
    number += 1;
    id = "reviewer-" + number;
  }
  const covered = coveredLenses();
  const missing = (config.lenses || []).map(item => item.id).filter(item => !covered.has(item));
  const lenses = missing.length && missing.length < (config.lenses || []).length ? missing : "all";
  return {...blankSeat(), id, lenses};
}

function renderProviders(selected) {
  const known = [...(config.companies || [])];
  const ids = new Set(known.map(item => item.id));
  for (const id of selected || []) {
    if (!ids.has(id)) known.push({id, label: id});
  }
  $("provider-list").replaceChildren(...known.map(company => {
    const label = document.createElement("label");
    label.className = "check";
    const input = document.createElement("input");
    input.type = "checkbox";
    input.value = company.id;
    input.checked = (selected || []).includes(company.id);
    label.append(input, document.createTextNode(company.label));
    return label;
  }));
}

function readRecipeForm() {
  const reporting = {
    min_priority: $("recipe-priority").value,
    confidence: Number($("recipe-confidence").value),
    max_findings: Number($("recipe-max-findings").value),
    verbosity: $("recipe-verbosity").value,
    max_comments: Number($("recipe-comments").value),
  };
  return {
    description: $("recipe-description").value.trim(),
    providers: $("provider-only").checked
      ? [...$("provider-list").querySelectorAll("input:checked")].map(input => input.value)
      : null,
    baseline: $("baseline-same").checked ? null : $("baseline-seat").firstElementChild.read(),
    reviewers: [...$("reviewer-seats").children].map(card => card.read()),
    challenger: {...$("challenger-seat").firstElementChild.read(), rigor: $("challenger-rigor").value},
    synthesizer: $("synth-same").checked ? null : $("synth-seat").firstElementChild.read(),
    final_challenge: $("final-same").checked ? null : $("final-seat").firstElementChild.read(),
    require_baseline_isolation: $("baseline-isolation").checked,
    turn_timeout: timeoutValue(),
    reporting,
  };
}

function writeRecipeForm(doc) {
  const reporting = doc.reporting || {};
  $("recipe-description").value = doc.description || "";
  $("recipe-priority").value = reporting.min_priority || "P2";
  $("recipe-confidence").value = reporting.confidence ?? 70;
  $("recipe-max-findings").value = reporting.max_findings ?? 0;
  $("recipe-verbosity").value = reporting.verbosity || "standard";
  $("recipe-comments").value = reporting.max_comments ?? 10;
  applyTimeout(doc.turn_timeout);
  $("baseline-same").checked = doc.baseline == null;
  placeSeat($("baseline-seat"), doc.baseline);
  const reviewers = doc.reviewers?.length ? doc.reviewers : [{...blankSeat(), id: "reviewer", lenses: "all"}];
  $("reviewer-seats").replaceChildren(...reviewers.map(mountReviewer));
  $("challenger-rigor").value = doc.challenger?.rigor || "standard";
  placeSeat($("challenger-seat"), doc.challenger);
  $("synth-same").checked = !doc.synthesizer;
  placeSeat($("synth-seat"), doc.synthesizer);
  $("final-same").checked = !doc.final_challenge;
  placeSeat($("final-seat"), doc.final_challenge, true);
  $("baseline-isolation").checked = Boolean(doc.require_baseline_isolation);
  loadedRecipe.legacy = doc.combine_challenge_and_classify;
  const limited = Array.isArray(doc.providers);
  $("provider-only").checked = limited;
  $("provider-any").checked = !limited;
  renderProviders(limited ? doc.providers : []);
  const baselineExtras = $("baseline-seat").querySelector("details");
  baselineExtras.hidden = !baselineExtras.open;
  selectedStage = reviewerCards()[0];
  setRecipeEditable(recipeEditable);
}

// Keep the inspector mounted while editing. The map and matrix share its controls,
// including per-seat checklist overrides, omitted fields and custom lens IDs.
function part(tag, css, ...children) {
  const el = document.createElement(tag);
  if (css) el.className = css;
  el.append(...children);
  return el;
}

const stageNames = {
  baseline: "Blind baseline", challenger: "Draft challenge", synthesizer: "Reconcile & classify",
  final: "Final challenge", reporting: "Reporting",
};
const stagePaths = {
  baseline: "M6 3h9l4 4v14H5V3h1M14 3v5h5M9 12h6M9 16h4",
  reviewer: "M16 8a4 4 0 1 1-8 0a4 4 0 1 1 8 0M4 21v-2a6 5 0 0 1 6-5h4a6 5 0 0 1 6 5v2",
  challenger: "M12 3L4 6v5q0 7 8 10q8-3 8-10V6L12 3ZM12 8v4m0 3v.2",
  synthesizer: "M5 3v4q0 4 4 4h6q4 0 4-4V3M12 11v10m-4-4 4 4 4-4",
  final: "M22 12a10 10 0 1 1-20 0a10 10 0 1 1 20 0M7.5 12l3 3 6-6",
  reporting: "M5 5h14M5 10h14M5 15h10M5 20h7",
};

function stageIcon(id) {
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  const path = document.createElementNS(svg.namespaceURI, "path");
  path.setAttribute("d", stagePaths[id]);
  svg.setAttribute("viewBox", "0 0 24 24");
  svg.setAttribute("aria-hidden", "true");
  svg.append(path);
  return svg;
}

function stageButton(stage, detail, title = stageNames[stage]) {
  const id = typeof stage === "string" ? stage : "reviewer";
  const button = part("button", "stage-button", stageIcon(id), part("strong", "", title),
    part("span", "stage-detail", detail));
  button.type = "button";
  button.dataset.stage = id;
  button.setAttribute("aria-controls", "recipe-inspector");
  button.setAttribute("aria-pressed", String(selectedStage === stage));
  button.onclick = () => {
    selectedStage = stage;
    drawRecipe();
    focusInspector();
  };
  return button;
}

function focusInspector() {
  const panel = $("recipe-inspector");
  panel.focus({preventScroll: true});
  $("inspector-label").scrollIntoView({block: "nearest"});
}

function reviewerTitle(id) {
  return id ? id.charAt(0).toUpperCase() + id.slice(1) : "Unnamed reviewer";
}

function drawRecipe() {
  const doc = readRecipeForm();
  const cards = reviewerCards();
  const index = cards.indexOf(selectedStage);
  for (const panel of $("recipe-inspector").querySelectorAll("[data-editor]")) {
    panel.hidden = panel.dataset.editor !== selectedStage;
  }
  $("reviewer-seats").hidden = index === -1;
  for (const card of cards) {
    card.hidden = card !== selectedStage;
    card.querySelector(".remove-reviewer").hidden = cards.length < 2 || !recipeEditable;
  }
  $("inspector-label").textContent = index >= 0 ? "Reviewer " + (index + 1) + " of " + cards.length
    : selectedStage === "reporting" ? "Output policy" : "Required stage";
  $("inspector-heading").textContent = index >= 0
    ? reviewerTitle(doc.reviewers[index].id) : stageNames[selectedStage];

  const describe = seat => seat.model || seat.tool || "Default tool";
  const baseline = doc.baseline || doc.challenger;
  const parallel = baseline.tool === "claude";
  const timing = !baseline.tool ? "Timing by tool" : parallel ? "Parallel" : "First";
  const baselineNode = stageButton("baseline",
    (doc.baseline ? describe(baseline) : "Uses challenger") + " · " + timing);
  $("recipe-baseline").hidden = parallel;
  $("recipe-baseline").replaceChildren(...(parallel ? [] : [baselineNode]));
  $("reviewer-group-title").textContent = parallel ? "Parallel review"
    : cards.length === 1 ? "Reviewer" : "Parallel reviewers";
  const reviewers = doc.reviewers.map((seat, i) => {
    const n = seat.lenses === "all" ? config.lenses.length : seat.lenses.length;
    return stageButton(cards[i], describe(seat) + " · " + n + (n === 1 ? " lens" : " lenses"),
      reviewerTitle(seat.id));
  });
  if (reviewers.length % 2) reviewers.at(-1).classList.add("full-row");
  $("recipe-reviewers").replaceChildren(...(parallel ? [baselineNode] : []), ...reviewers);
  const final = doc.final_challenge;
  const finalLabel = !final ? "Inherits challenger"
    : final.model || final.tool || (Object.hasOwn(final, "model") ? "Default model" : "Challenger model · overrides");
  $("recipe-stages").replaceChildren(
    stageButton("challenger", (doc.challenger.rigor === "strict" ? "Strict" : "Standard") + " · " + describe(doc.challenger)),
    stageButton("synthesizer", doc.synthesizer ? describe(doc.synthesizer) : "Uses challenger model"),
    stageButton("final", finalLabel),
    stageButton("reporting", doc.reporting.min_priority + " and higher · ≥ " + doc.reporting.confidence + "%")
  );
  const count = cards.length;
  $("recipe-summary").textContent = count + (count === 1 ? " reviewer" : " reviewers")
    + " · " + doc.turn_timeout + " per turn";
  updateCoverage();
}

function updateCoverage() {
  const counts = new Map();
  const extra = new Map(projectLenses().map(lens => [lens.id, lens.heading]));
  for (const card of reviewerCards()) {
    for (const box of card.lensBoxes()) {
      if (box.checked) counts.set(box.value, (counts.get(box.value) || 0) + 1);
    }
  }
  const builtins = new Map(config.lenses.map(lens => [lens.id, lens.label]));
  const missing = config.lenses.filter(lens => !counts.has(lens.id)).map(lens => lens.label);
  const unknown = [...counts.keys()].filter(id => !builtins.has(id) && !extra.has(id));
  const shared = [...counts.keys()].filter(id => counts.get(id) > 1)
    .map(id => builtins.get(id) || extra.get(id) || id);
  const messages = [(builtins.size - missing.length) + " of " + builtins.size + " built-in lenses assigned"];
  if (missing.length) messages.push("Unassigned · " + missing.join(", "));
  if (shared.length) messages.push("Multiple reviewers · " + shared.join(", "));
  if (unknown.length) messages.push("Missing project lenses · " + unknown.join(", "));
  for (const target of [$("lens-coverage"), $("coverage-status")]) {
    target.className = missing.length || unknown.length ? "coverage warning" : "coverage";
    target.replaceChildren(...messages.map((text, i) => part(i ? "span" : "strong", "", text)));
  }
  for (const row of $("coverage-grid").querySelectorAll("[data-lens]")) {
    row.classList.toggle("unassigned", builtins.has(row.dataset.lens) && !counts.has(row.dataset.lens));
  }
}

function drawMatrix() {
  const cards = reviewerCards();
  const columns = cards.map(card => new Map(card.lensBoxes().map(box => [box.value, box])));
  const labels = new Map(config.lenses.map(lens => [lens.id, lens.label]));
  for (const lens of projectLenses()) labels.set(lens.id, (lens.heading || lens.id) + " · Project");
  for (const column of columns) {
    for (const id of column.keys()) if (!labels.has(id)) labels.set(id, id + " · Missing");
  }
  const names = cards.map(card => reviewerTitle(card.read().id));
  const head = part("tr", "", ...["Lens", ...names].map(name => part("th", "", name)));
  const body = part("tbody");
  for (const [id, label] of labels) {
    const row = part("tr", "", part("th", "", label));
    row.dataset.lens = id;
    columns.forEach((column, i) => {
      const original = column.get(id);
      const box = part("input");
      box.type = "checkbox";
      box.setAttribute("aria-label", names[i] + " · " + label);
      box.disabled = !recipeEditable || !original;
      box.checked = Boolean(original?.checked);
      box.onchange = () => {
        original.checked = box.checked;
        original.dispatchEvent(new Event("change", {bubbles: true}));
      };
      row.append(part("td", "", part("label", "", box, part("span", "", names[i]))));
    });
    body.append(row);
  }
  $("coverage-grid").replaceChildren(part("table", "", part("thead", "", head), body));
  updateCoverage();
}

$("add-reviewer").onclick = () => {
  selectedStage = mountReviewer(suggestedReviewer());
  $("reviewer-seats").append(selectedStage);
  editRecipe();
  focusInspector();
  selectedStage.querySelector("input").select();
};

const recipeGroups = {project: "Committed", user: "Personal", starters: "Built-in", drafts: "Project draft"};
function recipeGroup(ref) {
  return Object.keys(recipeGroups).find(group => config.recipes[group].includes(ref));
}

async function showRecipeLibrary() {
  const ticket = ++libraryVersion;
  $("comparison").hidden = true;
  $("compare-recipes").disabled = true;
  $("recipe-list").hidden = false;
  $("recipe-editor").hidden = true;
  $("recipe-library").hidden = false;
  const list = $("recipe-list");
  list.textContent = "Reading recipes…";
  try {
    const catalog = await api("recipes");
    if (ticket !== libraryVersion) return;
    config.recipes = catalog.recipes;
    recipeOptions();
    prepareComparison(catalog);
    list.replaceChildren();
    const seen = new Set();
    for (const group of ["drafts", "project", "user", "starters"]) {
      for (const ref of config.recipes[group]) {
        if (seen.has(ref)) continue;
        seen.add(ref);
        const item = catalog.summaries[ref];
        const name = ref.split("/").pop().replace(/\.ya?ml$/, "");
        const heading = part("div", "actions", part("h2", "", name),
          part("span", "recipe-tag", recipeGroups[group]));
        const title = part("div", "recipe-info", heading,
          part("p", item.error ? "inline-error" : "hint", item.error || item.description || ref));
        const details = item.error ? "" : item.reviewers + (item.reviewers === 1 ? " reviewer" : " reviewers")
          + " · " + item.rigor + " · " + item.priority + "+";
        const actions = part("div", "actions");
        if (!item.error || group === "drafts") {
          actions.append(makeButton(group === "drafts" ? "Edit draft" : "Open", () => loadRecipe(ref, false)));
        }
        if (!item.error) actions.append(makeButton("Use as template", () => loadRecipe(ref, true)));
        list.append(part("article", "recipe-row", title, part("span", "hint", details), actions));
      }
    }
  } catch (error) {
    if (ticket === libraryVersion) list.textContent = error.message;
  }
}

function copyName(name) {
  const prefix = ("team-" + name.toLowerCase().replace(/[^a-z0-9_-]/g, "-")).slice(0, 28);
  const taken = Object.values(config.recipes).flat().map(ref => ref.split("/").pop().replace(/\.ya?ml$/, ""));
  let result = prefix;
  for (let n = 2; taken.includes(result); n++) result = prefix + "-" + n;
  return result;
}

async function loadRecipe(ref, template) {
  const ticket = ++libraryVersion;
  const recipe = await api("recipe?ref=" + encodeURIComponent(ref));
  if (ticket !== libraryVersion) return;
  if (template && !recipe.form) throw new Error(recipe.error);
  openRecipe({...recipe, ref}, template);
}

function openRecipe(recipe, template) {
  ++editorVersion;
  clearTimeout(validationTimer);
  clearRecipeCheck();
  $("check-target").value = "";
  toggleRecipePR(false);
  loadedRecipe = template ? {...recipe, draft: "", revision: "", ref: ""} : recipe;
  recipeEditable = template || Boolean(recipe.draft);
  formDirty = template;
  yamlDirty = !recipe.form;
  $("recipe-library").hidden = true;
  $("recipe-editor").hidden = false;
  $("recipe-heading").textContent = template ? "From " + recipe.name : recipe.name;
  $("recipe-source").textContent = template ? "New project draft" : recipeGroups[recipeGroup(recipe.ref)];
  $("recipe-name-field").hidden = !template;
  $("recipe-name").value = template ? copyName(recipe.name) : recipe.name;
  $("recipe-name").required = template;
  $("recipe-yaml").value = recipe.text;
  $("recipe-yaml").readOnly = !recipeEditable;
  $("copy-recipe").hidden = recipeEditable;
  $("review-changes").hidden = !recipeEditable;
  $("recipe-legacy").hidden = true;
  showRecipeError(recipe.error);
  if (recipe.form) writeRecipeForm(recipe.form);
  showRecipeMode(recipe.form ? "flow" : "yaml");
  $("recipe-editor").scrollIntoView({block: "start"});
  if (template) $("recipe-name").select();
}

function unsavedRecipe() {
  return Boolean(loadedRecipe && recipeEditable && (formDirty || !loadedRecipe.ref ||
    $("recipe-yaml").value !== loadedRecipe.text));
}

function recipeStatus() {
  const changed = unsavedRecipe();
  $("recipe-state").textContent = changed ? "Unsaved changes" : recipeEditable ? "Saved draft" : "Read-only";
  $("use-recipe").hidden = changed || !loadedRecipe.ref || Boolean(loadedRecipe.error);
  $("recipe-location").textContent = recipeEditable
    ? loadedRecipe.draft || ".magoo/recipes/" + $("recipe-name").value + ".yml"
    : loadedRecipe.source;
}

function showRecipeMode(mode) {
  recipeMode = mode;
  $("recipe-form").hidden = mode !== "flow";
  $("recipe-coverage").hidden = mode !== "coverage";
  $("recipe-yaml-field").hidden = mode !== "yaml";
  $("description-field").hidden = mode !== "flow";
  $("recipe-summary").hidden = mode === "yaml";
  $("recipe-legacy").hidden = mode === "yaml" || !loadedRecipe.legacy;
  for (const tab of $("recipe-editor").querySelectorAll("[data-mode]")) {
    tab.setAttribute("aria-pressed", String(tab.dataset.mode === mode));
  }
  if (mode === "flow") drawRecipe();
  if (mode === "coverage") {
    drawRecipe();
    drawMatrix();
  }
  recipeStatus();
}

function recipeName() {
  return $("recipe-name").value.trim();
}

async function recipeText() {
  if (!formDirty) return $("recipe-yaml").value;
  for (const input of $("recipe-inspector").querySelectorAll("input[type=number]")) {
    if (!input.value || !input.validity.valid) {
      throw new Error("Check the reporting field “" + input.closest("label").textContent.trim() + "”.");
    }
  }
  const result = await api("recipe-yaml", {name: recipeName(), form: readRecipeForm()});
  return result.text;
}

function parseYaml() {
  return api("recipe-form", {name: recipeName(), text: $("recipe-yaml").value});
}

function recipeCheckBusy(busy) {
  $("check-recipe").disabled = busy;
  $("check-pr").disabled = busy;
}

function clearRecipeCheck() {
  ++recipeCheckVersion;
  $("recipe-check-result").hidden = true;
  recipeCheckBusy(false);
}

function toggleRecipePR(open) {
  $("recipe-pr-check").hidden = !open;
  $("toggle-recipe-pr").setAttribute("aria-expanded", String(open));
  if (open) $("check-target").focus();
}

async function checkRecipe(againstPR) {
  const target = againstPR ? $("check-target").value.trim() : "";
  const id = "recipe-check-outcome";
  const ticket = ++recipeCheckVersion;
  $("recipe-check-result").hidden = false;
  $("recipe-check-plan").hidden = true;
  if (againstPR && !target) {
    renderCheckResult(id, "failed", "Check failed", ["Enter a PR number or GitHub PR URL."]);
    $("check-target").focus();
    return;
  }
  ++editorVersion;
  clearTimeout(validationTimer);
  showRecipeError("");
  recipeCheckBusy(true);
  renderCheckResult(id, "checking", againstPR ? "Checking PR" : "Checking recipe");
  try {
    const name = recipeName();
    const text = await recipeText();
    if (ticket !== recipeCheckVersion) return;
    const reference = recipeEditable ? "" : loadedRecipe.ref;
    const result = await api("recipe-check", {name, text, target, reference});
    if (ticket !== recipeCheckVersion) return;
    if (result.plan) {
      $("recipe-check-text").textContent = result.plan;
      $("recipe-check-plan").open = false;
      $("recipe-check-plan").hidden = false;
    }
    if (result.status === "valid") {
      renderCheckResult(id, "ready", "Recipe valid", [],
        "Recipe fields and lenses passed. Check against a PR to verify the resolved plan.");
    } else if (result.status === "ready") {
      renderCheckResult(id, "ready", "Plan ready", [], result.label);
    } else if (result.status === "refused") {
      renderCheckResult(id, "refused", "Plan refused", result.refusals,
        "Update the recipe or configuration and check the PR again.");
    } else {
      renderCheckResult(id, "empty", "No changes to review", [], result.label);
    }
  } catch (error) {
    if (ticket === recipeCheckVersion) {
      renderCheckResult(id, "failed", "Check failed", [error.message],
        "Address the issue above and check again.");
    }
  } finally {
    if (ticket === recipeCheckVersion) recipeCheckBusy(false);
  }
}

$("check-recipe").onclick = () => checkRecipe(false);
$("check-pr").onclick = () => checkRecipe(true);
$("toggle-recipe-pr").onclick = () => toggleRecipePR($("recipe-pr-check").hidden);
$("check-target").addEventListener("input", clearRecipeCheck);
$("check-target").addEventListener("keydown", event => {
  if (event.key !== "Enter") return;
  event.preventDefault();
  if (!$("check-pr").disabled) checkRecipe(true);
});

// Only the latest edit can publish a validation result. Validation never replaces inputs.
function editRecipe() {
  const ticket = ++editorVersion;
  clearTimeout(validationTimer);
  clearRecipeCheck();
  showRecipeError("");
  if (recipeMode === "yaml") {
    yamlDirty = true;
  } else {
    formDirty = true;
    loadedRecipe.legacy = false;
    $("recipe-legacy").hidden = true;
    applyRecipeLocks();
    if (recipeMode === "flow") drawRecipe();
    else updateCoverage();
  }
  recipeStatus();
  validationTimer = setTimeout(async () => {
    try {
      if (recipeMode === "yaml") await parseYaml();
      else await recipeText();
    } catch (error) {
      if (ticket === editorVersion) showRecipeError(error.message);
    }
  }, 300);
}

// Serialize conversions and review so a late response cannot overwrite a later edit.
async function editorAction(action) {
  const editor = $("recipe-editor");
  if (editor.inert) return;
  editor.inert = true;
  ++editorVersion;
  clearTimeout(validationTimer);
  showRecipeError("");
  try {
    await action();
  } catch (error) {
    showRecipeError(error.message);
    $("recipe-form-error").scrollIntoView({block: "nearest"});
  } finally {
    editor.inert = false;
  }
}

async function switchRecipeMode(mode) {
  if (mode === recipeMode) return;
  if (mode === "yaml" && formDirty) {
    $("recipe-yaml").value = await recipeText();
    formDirty = false;
    yamlDirty = false;
  } else if (recipeMode === "yaml" && yamlDirty) {
    const {form} = await parseYaml();
    writeRecipeForm(form);
    yamlDirty = false;
  }
  showRecipeMode(mode);
}

for (const tab of $("recipe-editor").querySelectorAll("[data-mode]")) {
  tab.onclick = async () => {
    if (tab.dataset.mode === recipeMode) return;
    await editorAction(() => switchRecipeMode(tab.dataset.mode));
    if (recipeMode === tab.dataset.mode) tab.focus({preventScroll: true});
  };
}
$("recipe-editor").addEventListener("input", event => {
  if (event.target.closest("#coverage-grid, #recipe-check")) return;
  if (event.target.type === "checkbox" || event.target.type === "radio" || event.target.tagName === "SELECT") return;
  editRecipe();
});
$("recipe-editor").addEventListener("change", event => {
  if (event.target.closest("#coverage-grid, #recipe-check")) return;
  if (event.target.type === "checkbox" || event.target.type === "radio" || event.target.tagName === "SELECT") editRecipe();
});

$("back-recipes").onclick = () => {
  if (unsavedRecipe() && !confirm("Discard unsaved changes and return to Recipes?")) return;
  ++editorVersion;
  clearTimeout(validationTimer);
  clearRecipeCheck();
  loadedRecipe = null;
  showRecipeLibrary();
};
window.addEventListener("beforeunload", event => {
  if (unsavedRecipe()) {
    event.preventDefault();
    event.returnValue = true;
  }
});
command($("new-recipe"), () => loadRecipe("standard", true));
$("copy-recipe").onclick = () => openRecipe(loadedRecipe, true);

async function useRecipe(ref) {
  const active = tabStates.get(activeTab);
  if (!active || active.request || active.job.status !== "idle") {
    const job = await api("new-tab", {});
    generation++;
    readJob(job);
    activateTab(job.tab);
  } else {
    page("review");
  }
  $("review-recipe").value = ref;
  if ($("review-recipe").value !== ref) throw new Error("Reload the recipe before previewing.");
  captureOptions();
  launch.elements.target.focus();
}

command($("use-recipe"), () => useRecipe(loadedRecipe.ref));

async function reviewRecipe() {
  const name = recipeName();
  if (!$("recipe-name-field").hidden && !$("recipe-name").checkValidity()) {
    throw new Error("Use 1–32 lowercase letters, digits, hyphens or underscores for the draft name.");
  }
  const text = await recipeText();
  const result = await api("recipe-changes", {name, text, original: loadedRecipe.text});
  const path = loadedRecipe.draft || ".magoo/recipes/" + name + ".yml";
  $("changes-path").textContent = path;
  $("recipe-save-error").hidden = true;
  const diff = $("recipe-diff");
  diff.replaceChildren();
  for (const line of result.diff) {
    const css = line.startsWith("+") ? "added" : line.startsWith("-") ? "deleted" : "";
    diff.append(part("span", css, line + "\n"));
  }
  if (!result.diff.length) diff.textContent = text;
  if (result.legacy) diff.prepend(part("span", "legacy-note", "New reviews keep challenge and classification separate.\n"));
  pendingSave = {name, text, draft: loadedRecipe.draft, revision: loadedRecipe.revision};
  $("recipe-changes").showModal();
}

$("recipe-editor").onsubmit = event => {
  event.preventDefault();
  if (recipeEditable) editorAction(reviewRecipe);
};
$("cancel-recipe").onclick = () => $("recipe-changes").close();
$("recipe-changes").oncancel = event => {
  if ($("recipe-changes").inert) event.preventDefault();
};

async function saveRecipe() {
  const dialog = $("recipe-changes");
  if (dialog.inert || !pendingSave) return;
  dialog.inert = true;
  try {
    const result = await api("recipe", pendingSave);
    for (const state of tabStates.values()) {
      if (state.job.options?.recipe === result.reference &&
          ["ready", "checking", "refused"].includes(state.job.status)) state.dirty = true;
    }
    config.recipes = result.recipes;
    recipeOptions();
    dialog.close();
    pendingSave = null;
    formDirty = false;
    loadedRecipe = null;
    $("recipe-editor").hidden = true;
    const draft = result.recipes.drafts.includes(result.reference);
    if (draft) await loadRecipe(result.reference, false);
    else await showRecipeLibrary();
    notify(draft ? "Project draft saved." : "Recipe saved. It now matches the committed version.");
  } catch (error) {
    if (dialog.open) {
      $("recipe-save-error").textContent = error.message;
      $("recipe-save-error").hidden = false;
    } else {
      notify("Draft saved. " + error.message);
      if (!loadedRecipe) showRecipeLibrary();
    }
  } finally {
    dialog.inert = false;
  }
}
$("save-recipe").onclick = saveRecipe;

// Compare the source configurations without loading either into the editable draft.
let comparisonVersion = 0;

function prepareComparison(catalog) {
  const names = Object.keys(catalog.summaries).filter(ref => !catalog.summaries[ref].error);
  $("compare-recipes").disabled = names.length < 2;
  function fill(id, preferred, fallback) {
    const select = $(id);
    select.replaceChildren(...names.map(ref =>
      new Option(ref.split("/").pop().replace(/\.ya?ml$/, "") + " · " + recipeGroups[recipeGroup(ref)], ref)
    ));
    select.value = names.includes(preferred) ? preferred : names[fallback];
  }
  fill("compare-left", "standard", 0);
  fill("compare-right", "deep", 1);
  if (names.length > 1 && $("compare-left").value === $("compare-right").value) {
    $("compare-right").value = names.find(ref => ref !== $("compare-left").value);
  }
}

function comparisonFacts(form) {
  const rows = new Map();
  const reviewerLenses = new Map(config.lenses.map(l => [l.id, []]));
  const lensLabels = new Map([...config.lenses.map(l => [l.id, l.label]),
    ...projectLenses().map(l => [l.id, l.heading + " · Project (" + l.id + ")"])]);
  function seat(title, value, inherit = false) {
    if (!value) {
      rows.set(title, "Uses challenger settings");
      return;
    }
    function choice(key) {
      if (value[key]) return value[key];
      const toolChanged = value.tool && value.tool !== form.challenger.tool;
      if (inherit && !Object.hasOwn(value, key) && !(key === "model" && toolChanged)) {
        return "Inherit " + key;
      }
      return "Default " + key;
    }
    const details = [choice("tool"), choice("model"), choice("effort")];
    rows.set(title, details.join(" · "));
    const explicit = key => inherit && Object.hasOwn(value, key);
    if (value.instructions || explicit("instructions")) rows.set(title + " instructions", value.instructions || "Cleared");
    if (value.skills?.length || explicit("skills")) rows.set(title + " skills", value.skills.join(", ") || "None");
    if (value.mcp?.length || explicit("mcp")) rows.set(title + " MCP", value.mcp.join(", ") || "None");
    if (value.search_commands || explicit("search_commands")) rows.set(title + " search", value.search_commands ? "Allowed" : "Off");
  }
  rows.set("Reviewer count", String(form.reviewers.length));
  seat("Blind baseline", form.baseline);
  for (const reviewer of form.reviewers) {
    const title = "Reviewer · " + reviewer.id;
    seat(title, reviewer);
    const ids = reviewer.lenses === "all" ? config.lenses.map(l => l.id) : reviewer.lenses;
    for (const id of ids) {
      if (!reviewerLenses.has(id)) reviewerLenses.set(id, []);
      reviewerLenses.get(id).push(reviewer.id);
    }
    for (const [id, text] of Object.entries(reviewer.lens_instructions)) {
      rows.set(title + " · " + id + " checklist", text);
    }
  }
  seat("Draft challenge", form.challenger);
  rows.set("Challenge rigor", form.challenger.rigor);
  seat("Reconcile & classify", form.synthesizer);
  seat("Final challenge", form.final_challenge, true);
  rows.set("Baseline isolation", form.require_baseline_isolation ? "Required" : "Best effort");
  rows.set("Providers", form.providers?.join(", ") ?? "Any");
  rows.set("Timeout per turn", form.turn_timeout);
  const policy = form.reporting;
  rows.set("Reporting threshold", policy.min_priority + " and higher · ≥ " + policy.confidence + "%");
  rows.set("Finding limit", String(policy.max_findings || "Unlimited"));
  rows.set("Comment limit", String(policy.max_comments));
  rows.set("Writing", policy.verbosity);
  for (const [id, names] of reviewerLenses) {
    rows.set("Lens · " + (lensLabels.get(id) || id), names.join(", ") || "Unassigned");
  }
  return rows;
}

async function compareRecipes() {
  const ticket = ++comparisonVersion;
  const output = $("comparison-result");
  const inputs = [$("compare-left"), $("compare-right")];
  output.textContent = "Reading recipe files…";
  try {
    const results = await Promise.all(inputs.map(input => api("recipe?ref=" + encodeURIComponent(input.value))));
    if (ticket !== comparisonVersion) return;
    const [left, right] = results.map(recipe => {
      if (recipe.error) throw new Error(recipe.error);
      return comparisonFacts(recipe.form);
    });
    const head = part("tr", "", part("th", "", "Setting"),
      ...inputs.map(select => part("th", "", select.selectedOptions[0].textContent)));
    const body = part("tbody");
    const keys = [...new Set([...left.keys(), ...right.keys()])];
    const position = key => key.startsWith("Lens · ") ? 2 : key.startsWith("Reviewer · ") ? 1 : 0;
    for (const key of keys.sort((a, b) => position(a) - position(b))) {
      const a = left.get(key), b = right.get(key);
      const row = part("tr", a === b ? "same" : "different", part("th", "", key),
        part("td", "", a ?? "—"), part("td", "", b ?? "—"));
      body.append(row);
    }
    const table = part("table", "", part("thead", "", head), body);
    const total = body.querySelectorAll(".different").length;
    const count = total === 1 ? "1 different setting" : total + " different settings";
    output.replaceChildren(part("p", "hint", total ? count : "No differences in the settings shown."), table);
  } catch (error) {
    if (ticket === comparisonVersion) output.textContent = error.message;
  }
}

$("compare-recipes").onclick = () => {
  $("recipe-list").hidden = true;
  $("comparison").hidden = false;
  $("compare-recipes").disabled = true;
  $("compare-left").focus();
  compareRecipes();
};
$("close-comparison").onclick = () => {
  ++comparisonVersion;
  $("recipe-list").hidden = false;
  $("comparison").hidden = true;
  $("compare-recipes").disabled = false;
  $("compare-recipes").focus();
};
$("compare-left").onchange = $("compare-right").onchange = compareRecipes;
