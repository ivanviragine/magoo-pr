"""Interactive terminal wizard for creating custom Magoo YAML recipes."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

from magoo.engine import catalog, routes
from magoo.method.lenses import LENSES
from magoo.recipes.loader import RecipeError, parse_recipe
from magoo.ui.console import console

_KNOWN_COMPANIES: tuple[str, ...] = (
    "anthropic",
    "openai",
    "google",
    "amazon",
    "microsoft",
    "github",
    "cursor",
    "xai",
)


def _pick_seat(
    stage_label: str,
    tools_list: list[dict[str, Any]],
    *,
    allow_inherit_default: bool = True,
) -> dict[str, Any]:
    """Prompt for tool, model, and effort for a single recipe seat."""
    from crossby.ui import prompts

    tool_items: list[str] = []
    tool_hints: list[str] = []
    if allow_inherit_default:
        tool_items.append("Auto-detect installed tool (leave unset)")
        tool_hints.append("uses user default or first installed CLI")
    for info in tools_list:
        status = "installed" if info["installed"] else "not installed"
        tool_items.append(f"{info['name']} ({info['id']})")
        tool_hints.append(status)

    t_idx = prompts.select(
        f"{stage_label}: select AI tool", tool_items, default=0, hints=tool_hints
    )
    if allow_inherit_default and t_idx == 0:
        effort_choices = ["Default effort", "low", "medium", "high", "xhigh", "max"]
        e_idx = prompts.select(f"{stage_label}: reasoning effort", effort_choices, default=3)
        out: dict[str, Any] = {}
        if e_idx > 0:
            out["effort"] = effort_choices[e_idx]
        return out

    chosen = tools_list[t_idx - 1 if allow_inherit_default else t_idx]
    seat: dict[str, Any] = {"tool": str(chosen["id"])}

    models = list(chosen.get("models") or [])
    if models:
        m_items = [
            "Magoo profile default model",
            *[str(m["id"]) for m in models],
            "Custom model ID...",
        ]
        m_hints = [
            "omit the model key and resolve it when planning",
            *[" · ".join(p for p in (m.get("family"), m.get("tier")) if p) for m in models],
            "type any model string",
        ]
        m_idx = prompts.select(
            f"{stage_label}: select model for {chosen['name']}",
            m_items,
            default=0,
            hints=m_hints,
        )
        if m_idx == len(m_items) - 1:
            custom = prompts.input_prompt("Model ID", allow_empty=True).strip()
            if custom:
                seat["model"] = custom
        elif m_idx > 0:
            seat["model"] = m_items[m_idx]
    elif chosen.get("takes_model"):
        custom = prompts.input_prompt(
            f"{stage_label}: model ID for {chosen['name']} (optional)", allow_empty=True
        ).strip()
        if custom:
            seat["model"] = custom

    efforts = list(chosen.get("efforts") or [])
    if efforts and catalog.model_supports_effort(seat["tool"], seat.get("model")):
        e_items = ["Default effort", *efforts]
        default_e = e_items.index("high") if "high" in e_items else 0
        e_idx = prompts.select(f"{stage_label}: reasoning effort", e_items, default=default_e)
        if e_idx > 0:
            seat["effort"] = e_items[e_idx]

    return seat


def build_recipe_interactive(name: str, *, target_dir: Path) -> Path | None:
    """Interactively design, validate, preview, and write a custom Magoo YAML recipe."""
    from crossby.ui import prompts

    if not prompts.is_tty():
        raise RecipeError(
            "`magoo recipe new --interactive` requires an interactive terminal. "
            "Omit `--interactive` to clone a built-in recipe with `--from`."
        )

    dest = target_dir / f"{name}.yml"
    if dest.exists():
        raise RecipeError(f"Recipe already exists: {dest}")

    all_tools = catalog.tools()
    # Put installed tools first so they are easiest to pick.
    ordered_tools = sorted(all_tools, key=lambda t: (not bool(t["installed"]), str(t["id"])))
    if not ordered_tools:
        raise RecipeError("No headless Crossby tools found in catalog.")

    console.rule(f"Interactive recipe builder · {name}")
    description = prompts.input_prompt(
        "Short description",
        default=f"Custom multi-stage review recipe ({name})",
    ).strip()

    # 1. Blind baseline.
    baseline = _pick_seat("Blind baseline (Phase 0)", ordered_tools)

    # 2. Reviewers (1 or more, supporting parallel lens specialists).
    reviewers: list[dict[str, Any]] = []
    used_ids: set[str] = set()
    covered: set[str] = set()

    while True:
        seat_num = len(reviewers) + 1
        uncovered = [slug for slug in LENSES if slug not in covered]
        if uncovered and reviewers:
            console.info(f"Uncovered lenses so far: {', '.join(uncovered)}")
        lens_mode = prompts.select(
            f"Reviewer #{seat_num}: lens assignment",
            ["All 9 lenses", "Select specific lenses"],
            default=1 if reviewers else 0,
        )
        lenses_val: str | list[str]
        if lens_mode == 0:
            lenses_val = "all"
            default_id = "reviewer" if seat_num == 1 else f"reviewer-{seat_num}"
            covered.update(LENSES)
        else:
            lens_list = list(LENSES)
            chosen_indices = prompts.multi_select(
                f"Reviewer #{seat_num}: choose lenses (space to toggle, enter to confirm)",
                lens_list,
            )
            if not chosen_indices:
                console.warn("Select at least one lens (or choose 'All 9 lenses').")
                continue
            chosen_lenses = [lens_list[i] for i in chosen_indices]
            lenses_val = chosen_lenses
            covered.update(chosen_lenses)
            default_id = chosen_lenses[0] if len(chosen_lenses) == 1 else f"reviewer-{seat_num}"

        while default_id in used_ids:
            default_id = f"{default_id}-{seat_num}"
        seat_id = prompts.input_prompt("Reviewer ID", default=default_id).strip() or default_id
        used_ids.add(seat_id)

        seat_data = _pick_seat(f"Reviewer `{seat_id}`", ordered_tools)
        seat_data = {"id": seat_id, **seat_data, "lenses": lenses_val}
        extra_instr = prompts.input_prompt(
            f"Optional extra instructions for `{seat_id}` (leave blank for none)",
            allow_empty=True,
        ).strip()
        if extra_instr:
            seat_data["instructions"] = extra_instr
        reviewers.append(seat_data)

        if not prompts.confirm("Add another parallel reviewer?", default=False):
            break

    # 3. Claim challenger.
    claim_challenger = _pick_seat("Claim challenger (Stage 2)", ordered_tools)
    rigor_choices = ["standard", "strict"]
    r_idx = prompts.select("Claim challenger rigor", rigor_choices, default=0)
    claim_challenger["rigor"] = rigor_choices[r_idx]

    # 4. Reconciler.
    reconciler: dict[str, Any] | None = None
    reuse_ch = prompts.confirm(
        "Reuse the claim challenger's tool/model/effort for Stage 3 reconciler?",
        default=True,
    )
    if not reuse_ch:
        reconciler = _pick_seat("Reconciler (Stage 3)", ordered_tools)

    final_challenger: dict[str, Any] | None = None
    if not prompts.confirm("Reuse the claim challenger configuration for Phase 9?", default=True):
        final_challenger = _pick_seat("Final challenger (Phase 9)", ordered_tools)

    # 5. Reporting policy.
    pri_choices = ["P0", "P1", "P2", "P3"]
    p_idx = prompts.select("Minimum reported priority", pri_choices, default=2)
    conf_raw = prompts.input_prompt("Confidence floor (0-100)", default="70").strip()
    confidence = int(conf_raw) if conf_raw.isdigit() else 70
    confidence = max(0, min(100, confidence))
    max_raw = prompts.input_prompt("Max reported findings (0 = uncapped)", default="0").strip()
    max_findings = int(max_raw) if max_raw.isdigit() else 0
    verb_choices = ["concise", "standard", "detailed"]
    v_idx = prompts.select("Report verbosity", verb_choices, default=1)

    # 6. Optional provider allowlist.
    inferred_companies: set[str] = set()
    for seat_entry in [
        *([baseline] if baseline else []),
        *reviewers,
        claim_challenger,
        *([reconciler] if reconciler else []),
        *([final_challenger] if final_challenger else []),
    ]:
        tool_name = seat_entry.get("tool")
        model_name = seat_entry.get("model")
        if tool_name:
            try:
                from crossby.api import AIToolID

                info = routes.route(AIToolID(str(tool_name)), model_name, project=target_dir)
                inferred_companies.update(info.companies)
            except Exception:
                pass

    prov_mode = prompts.select(
        "Provider company allowlist",
        [
            "No restriction (omit `providers`)",
            f"Lock to inferred companies ({', '.join(sorted(inferred_companies)) or 'none'})",
            "Select allowed companies manually",
        ],
        default=0,
    )
    providers: list[str] | None = None
    if prov_mode == 1 and inferred_companies:
        providers = sorted(inferred_companies)
    elif prov_mode == 2:
        comp_list = list(_KNOWN_COMPANIES)
        c_indices = prompts.multi_select("Allowed provider companies", comp_list)
        if c_indices:
            providers = [comp_list[i] for i in c_indices]

    doc: dict[str, Any] = {
        "name": name,
        "description": description,
    }
    if providers is not None:
        doc["providers"] = providers
    doc["baseline"] = baseline
    doc["reviewers"] = reviewers
    doc["claim_challenger"] = claim_challenger
    if reconciler is not None:
        doc["reconciler"] = reconciler
    if final_challenger is not None:
        doc["final_challenger"] = final_challenger
    doc["turn_timeout"] = "15m"
    doc["reporting"] = {
        "min_priority": pri_choices[p_idx],
        "confidence": confidence,
        "max_findings": max_findings,
        "verbosity": verb_choices[v_idx],
    }

    yaml_text = yaml.safe_dump(doc, sort_keys=False, allow_unicode=True)
    # Validate strictly before showing or saving.
    parse_recipe(yaml_text, name=name)

    console.rule("Generated recipe YAML")
    console.untrusted(yaml_text.rstrip())
    console.empty()

    if not prompts.confirm(f"Save recipe to {dest}?", default=True):
        console.info("Recipe creation cancelled.")
        return None

    target_dir.mkdir(parents=True, exist_ok=True)
    dest.write_text(yaml_text, encoding="utf-8")
    return dest
