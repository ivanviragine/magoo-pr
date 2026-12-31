"use strict";

// A panel can be rebuilt while a question is being answered.
const pendingDraftAsks = new Map();

// Draft questions run against the reviewed snapshot. Only an explicit revision can change the report.
function draftAssistant(run, row, tools, editMarkdown, edits) {
  const panel = $("draft-assistant").content.firstElementChild.cloneNode(true);
  const field = panel.querySelector("textarea");
  const send = panel.querySelector("[data-ask]");
  const status = panel.querySelector("[role=status]");
  const answer = panel.querySelector(".draft-answer");
  const context = panel.querySelector("[data-context]");
  const snapshot = comments;
  const history = snapshot.discussions[row.id] || [];
  const {id, editor} = row;
  const key = JSON.stringify([run, id]);
  const toggle = makeButton("Ask Magoo", () => show(panel.hidden));
  const undo = makeButton("Undo rewrite", () => {
    changeDraft(previous);
    undo.hidden = true;
    status.textContent = "Original wording restored.";
  });
  let previous;
  undo.hidden = true;
  tools.append(toggle, undo);
  panel.id = "draft-ask-" + id;
  panel.setAttribute("aria-label", "Ask Magoo about " + id);
  toggle.setAttribute("aria-controls", panel.id);
  toggle.setAttribute("aria-label", "Ask Magoo about " + id);
  field.setAttribute("aria-label", "Question about " + id);
  field.value = edits?.question || "";
  row.questionInput = field;
  row.ask = panel;
  context.textContent = `${id} · Current draft · Reviewed commit ${comments.head.slice(0, 10)}`;
  const hint = "Enter to ask · Shift+Enter for a new line. Magoo checks the reviewed commit without editing it.";
  status.textContent = hint;
  function show(open) {
    panel.hidden = !open;
    toggle.setAttribute("aria-expanded", String(open));
    if (open) {
      row.disclosure.open = true;
      if (panel.isConnected) {
        field.focus({preventScroll: true});
        panel.scrollIntoView({block: "nearest"});
        field.scrollIntoView({block: "nearest"});
      }
    }
  }
  show(Boolean(edits?.askOpen));

  const prompts = [
    ["Check the claim", "Does the reviewed code support this claim? Check callers and existing guards."],
    ["Already addressed?", "Is this already addressed in the reviewed code or a matching discussion?"],
    ["Soften tone", "Rewrite the comment in one friendly sentence. Keep the technical point precise."],
    ["Suggest a fix", "Suggest a concrete fix in the comment, based on the reviewed code."],
    ["Blocking?", "Should this block the merge? Explain the impact and who is affected."],
  ];
  const choices = panel.querySelector(".draft-prompts");
  for (const [label, prompt] of prompts) {
    choices.append(makeButton(label, () => {
      field.value = prompt;
      field.focus();
      field.select();
      field.dispatchEvent(new Event("input", {bubbles: true}));
    }));
  }
  field.oninput = () => { send.disabled = !field.value.trim() || field.readOnly; };
  field.oninput();
  field.onkeydown = event => {
    if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
      event.preventDefault();
      send.click();
    }
  };
  send.onclick = async () => {
    const question = field.value.trim();
    if (!question || field.readOnly) return;
    const draft = editor.value;
    const matches = (row.overlaps || []).filter(t => !row.replyTarget || t.thread_id === row.replyTarget.thread_id);
    const thread = matches.slice(0, 3).map(t => `${t.location} (${t.state}) ${t.excerpt}`).join("\n");
    const request = api("discuss", {
      run, finding_id: id, current_draft: draft, question, thread_context: thread.slice(0, 6000),
    });
    const pending = {request, draft, question};
    pendingDraftAsks.set(key, pending);
    await follow(pending);
  };

  const current = () => panel.isConnected && comments === snapshot;

  async function follow(pending) {
    field.value = pending.question;
    field.readOnly = true;
    send.disabled = true;
    choices.hidden = true;
    status.textContent = "Checking the reviewed code… You can keep editing.";
    try {
      const disc = await pending.request;
      if (!current()) return;
      field.value = "";
      if (!history.some(item => item.discussion_id === disc.discussion_id)) history.push(disc);
      status.textContent = "Answer ready.";
      render(disc, pending.draft);
      if (panel.contains(document.activeElement)) answer.scrollIntoView({block: "nearest"});
    } catch (error) {
      status.textContent = error.message;
    } finally {
      // A replacement may still be fetching history captured before this answer.
      if (current() && pendingDraftAsks.get(key) === pending) pendingDraftAsks.delete(key);
      field.readOnly = false;
      choices.hidden = false;
      field.oninput();
    }
  }

  function changeDraft(text) {
    editor.value = text;
    editMarkdown();
    editor.dispatchEvent(new Event("input", {bubbles: true}));
  }
  let checkSuggestion;
  editor.addEventListener("input", () => {
    undo.hidden = true;
    checkSuggestion?.();
  });

  function render(disc, source) {
    const out = disc.output;
    answer.hidden = false;
    answer.replaceChildren();
    checkSuggestion = null;
    if (disc.question) answer.append(part("p", "hint", disc.question));
    const response = part("div", "draft-response");
    // Both HTML fields use the server's restricted Markdown renderer.
    response.innerHTML = disc.answer_html;
    answer.append(response);
    const suggestion = out.proposed_draft;
    if (suggestion?.trim() && suggestion !== editor.value) {
      const use = makeButton("Use this wording", () => {
        checkSuggestion = null;
        changed.hidden = true;
        previous = editor.value;
        changeDraft(suggestion);
        undo.hidden = false;
        controls.replaceChildren(part("span", "hint", "Draft updated. The report is unchanged."));
      }, true);
      const controls = part("div", "actions", use, makeButton("Keep my draft", () => {
        checkSuggestion = null;
        changed.hidden = true;
        controls.replaceChildren(part("span", "hint", "Draft unchanged."));
        editMarkdown();
      }));
      const changed = part("p", "overlap-note", "Your draft has changed. Check the wording before replacing it.");
      changed.setAttribute("role", "status");
      if (source === undefined) changed.textContent = "Saved suggestion. Compare it with your current draft before replacing it.";
      checkSuggestion = () => { changed.hidden = source === editor.value; };
      checkSuggestion();
      const preview = part("div", "draft-suggestion");
      preview.innerHTML = disc.suggestion_html;
      answer.append(part("strong", "", "Suggested comment"), preview, changed, controls);
    }
    const evidence = part("details", "draft-evidence", part("summary", "", "Evidence and reasoning"));
    for (const [label, text] of [["Code checked", out.challenge], ["Reachability", out.plausibility],
      ["Related risks", out.dominance], ["What changed", out.specificity]]) {
      if (text) evidence.append(part("p", "", part("strong", "", label + ". "), text));
    }
    for (const [i, ref] of out.code_evidence.entries()) {
      const end = ref.start_line === ref.end_line ? "" : "-" + ref.end_line;
      evidence.append(part("code", "evidence tone-teal", `${ref.path}:${ref.start_line}${end}`));
      const snippet = disc.excerpts_html?.[i];
      if (snippet) {
        // Only the server's escaped code renderer supplies HTML.
        const block = part("div", "");
        block.innerHTML = snippet;
        evidence.append(block);
      } else {
        evidence.append(part("pre", "", ref.excerpt));
      }
    }
    evidence.append(part("p", "hint", `${disc.model} · ${disc.inspected_revision.slice(0, 10)} · ${disc.discussion_id}`));
    answer.append(evidence);
    if (!disc.evidence_verified) {
      answer.append(part("p", "overlap-note", "Evidence could not be verified. " + disc.evidence_errors.join(" ")));
    }
    if (disc.applied) {
      answer.append(part("p", "hint", "Report updated after recheck."));
    } else if (disc.proposes_official_change && disc.evidence_verified && disc.current_priority === row.priority) {
      const change = disc.proposed_status === "refuted" ? "Refute " + id
        : `Change ${id} from ${row.priority} to ${disc.proposed_priority}`;
      const apply = makeButton("Recheck and update report", async () => {
        apply.textContent = "Rechecking…";
        try {
          const result = await api("apply-revision", {run, finding_id: id, discussion_id: disc.discussion_id});
          invalidateReport(run);
          notify(`Report updated · ${id} · ${result.status} · ${result.priority}`);
          if (commentRun === run && shownSurface === "comments" && !$("review-workspace").hidden) {
            await openComments(run, {force: true, preserveEdits: true});
          } else {
            if (commentRun === run) {
              rememberComments();
              comments = null;
            }
            if (viewedRun() === run && shownSurface === "report") await loadFindings(run);
          }
        } finally {
          apply.textContent = "Recheck and update report";
        }
      });
      answer.append(part("details", "draft-revision", part("summary", "", change + "?"),
        part("p", "", "This reruns the final check and updates the saved finding if it passes. Nothing is posted."), apply));
    }
    if (history.length > 1) {
      const earlier = part("details", "", part("summary", "", "Previous questions"));
      for (const prior of history.slice(0, -1).reverse()) {
        earlier.append(part("p", "hint", prior.question), part("p", "", prior.output.rationale));
      }
      answer.append(earlier);
    }
  }
  if (history.length) render(history.at(-1));
  const pending = pendingDraftAsks.get(key);
  if (pending) follow(pending);
  return panel;
}
