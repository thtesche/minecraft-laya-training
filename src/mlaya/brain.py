from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from .actions import (CRITERIA, DEFER_QUIET_TICKS, RECOVER_HEALTH, _must_eat,
                      _recovery_owed)
from .config import LLMConfig, LayaConfig
from .observer import DEATH_TRAPS
from .perception import EAT_HUNGER, INVENTORY_SLOTS, _PHASE_ROWS, phase_brief, phase_persona

# Two decisions per tick:
#   in_danger  - binary gate, computed from the perceived state (`danger_from_state`). Yes -> defer
#                to the survival policy. It is no longer a model question: see the note above
#                `danger_floor`.
#   intent     - choose among the actions whose preconditions already hold (built at runtime).
# A `danger` score is added purely for logging / later head training.
DANGER_QID = "in_danger"
INTENT_QID = "intent"
TARGET_QID = "target"
DANGER_Q = {
    "type": "choice",
    "instructions": "Is the bot in immediate danger right now?",
    "criteria": {
        "no": "no: no mob is attacking and health is comfortably high - a hostile that is not "
              "within a few blocks and closing in does not count",
        "yes": "yes: a mob is within a few blocks and attacking now, or health is very low",
    },
}
DANGER_SCORE = {
    "type": "score",
    "instructions": "How dangerous is the situation?",
    "criteria": ["none", "low", "high", "critical"],
}

# The gate is a computed fact, not a model answer.
#
# Three fine-tunes measured it (G1, G1b, G2, 3 repeats each, 1849 hold-out items): raising the
# gate's `yes` recall out of 0,702 works — 0,87-0,89 — and costs 2,5-3,8 pp of intent accuracy
# every time. G2 settled why: a corpus containing *no* intent row at all still lost intent, at the
# same gate gain. `in_danger` and `intent` are both `choice` questions on one head, so any fine-tune
# that moves the gate moves intent, whatever the label mix. The gate gain is real and the price is
# structural.
#
# But the gate's gold labels were never model judgements: they are `danger_floor` below, applied to
# the logged state. A question whose answer we can compute exactly, asked of a head that gets it
# wrong 30 % of the time and pays for every correction in another head's accuracy, is not worth
# asking. So the loop reads the floor off the perceived state instead, and the head is left to the
# one decision it is actually needed for: intent. Recall on the floor's own definition is 1,0 by
# construction, intent is untouched, and no checkpoint is involved.
#
# `DANGER_Q` stays for two things: the dataset and hold-out sets still label gate rows (that is how
# the floor is documented and measured), and a `decide` call with no perception has nothing to
# compute from, so it keeps asking.
DANGER_FLOOR_HEALTH = 8.0     # below this the next hit is fatal
DANGER_BAND_M = 8.0           # a hostile this close can spend a starving body
DANGER_HUNGER = EAT_HUNGER    # the same floor the candidates and the narrative use


def danger_floor(health: Any, food: Any, nearest: Any) -> bool:
    """The gate's floor on raw state values: fatal health, a hostile in contact range, or hunger
    below the eating floor *while* something close can spend it.

    The hunger leg is deliberately conditional. Below `DANGER_HUNGER` the bot neither eats by
    reflex nor regenerates, which is a hazard only while a hit is on the table: the body is already
    wounded (below `DANGER_DEFER_HEALTH`, so regeneration is off and nothing repairs the next hit)
    or a hostile is known inside the band. Hunger on its own — a starving bot with room all around
    it — is a feeding problem, not an attack, and stays out of the floor.

    This is the definition the dataset labels with (`dataset._heuristic_danger` reads it through
    here), so the loop and the labels cannot drift apart.
    """
    if isinstance(health, (int, float)) and health < DANGER_FLOOR_HEALTH:
        return True
    if nearest is not None and nearest <= DANGER_DEFER_M:
        return True
    if not isinstance(food, (int, float)) or food >= DANGER_HUNGER:
        return False
    if isinstance(health, (int, float)) and health < DANGER_DEFER_HEALTH:
        return True
    return nearest is not None and nearest <= DANGER_BAND_M


def danger_from_state(gs: Any) -> bool:
    """`danger_floor` read off a perceived state."""
    return danger_floor(getattr(gs, "health", None), getattr(gs, "food", None),
                        getattr(gs, "nearest_hostile", None))

# A `yes` defers the tick unconditionally, so a `yes` the body does not need freezes the loop.
# That is what the zero-shot gate did (run7b: a zombie 9-15 m away in a cave, health and hunger
# full, the bot standing still at diamond depth tick after tick), and the band below was built as
# the runtime guard against it. The gate no longer asks the model, so the false `yes` from a
# narrative it cannot read is gone - but the band still earns its keep on true ones: contact range
# where the server reflex fell silent (run86), a body shut in a pocket, a meal the loop has to eat
# itself. It now decides whether a floor `yes` really hands the tick to the survival policy.
#
# run13 widened this to 8 m and paid for it: a skeleton/creeper hovering 5-8 m - close enough to
# shoot, never closing to a hit - deferred ~60 ticks while the policy idled and the loop froze in
# a cave. So the defer radius is *contact* range, matching the dataset's own danger floor
# (`DANGER_CLOSE_M`); only the labelling ceiling stays wider (see `dataset.DANGER_SAFE_M`).
DANGER_DEFER_M = 4.0
DANGER_DEFER_HEALTH = RECOVER_HEALTH
DANGER_BAND_NOTE = "danger band: the policy owns nothing this tick -> keep working"
DANGER_DEFER_NOTE = "in danger -> survival policy"
# Contact range is still no proof of a fight. run86 stood at a fortress blaze spawner with
# blazes at 2-4 m that no longer attacked: the server's reflex fell silent at 20:25:33 (health
# and hunger full, `busy` false) and the loop deferred 120+ ticks without moving until the run
# cap. After this many defers in a row that took no damage and saw no reflex act, the band
# lets the loop work again; the first hit hands the tick back. Under the health band the quiet
# defers release the tick only when nothing heals in place (`actions._recovery_owed`), and the
# loop then offers food or a retreat alone. `DEFER_QUIET_TICKS` lives in `actions` beside it.
#
# run95 paid for two more holes in the band, both of them a defer that could never end:
#   - the bot suffocated in a wall at 9 health with the nearest hostile 23 m off. The policy has
#     no answer to a body inside a block, so the only step that helps is the loop's own `dig_out`
#     (`gs.boxed_in`), and the band held it for every one of the ten ticks to the death.
#   - at 1 health, hunger 6, two raw chicken in the pack, the offer was `['eat_food']` for the
#     last 138 ticks: an edible in the pack makes `_cannot_heal` false, so the quiet defers never
#     released it, while the server's hunger reflex left the chicken alone (`FOOD_MOBS_LAST`).
#     It died with the meal still carried.
# A meal the body needs now (`actions._must_eat`) and a pocket the pathfinder cannot leave are
# both things the loop can answer and the policy cannot, so each releases the band - the meal
# only with no hostile in contact range, because eating with a mob at 2 m is how the next hit
# finds the bot. `_recovery_owed` stays as it was: it is the case with nothing to eat at all.


def danger_matters(gs: Any) -> bool:
    """Whether a gate `yes` should really hand the tick to the survival policy.

    True when health has dropped below the band or a hostile is inside the defer radius. A mob
    further out, or none parsed at all, with health in hand does not hold the loop back. A
    `None` state (a bare `decide` call, or a caller with no perception) keeps the old,
    unconditional defer.

    Under the band the defer holds while the policy can still heal the body - except when the
    loop owns the only step that helps: `_recovery_owed` (quiet defers, no food carried and
    hunger too low to regenerate - run88's 536 ticks at 8.5 health), a meal the body needs now
    with nothing in contact range (`_must_eat`), or a body shut in a pocket (`gs.boxed_in`).
    `_defer_quiet` is no help in any of the three: a health loss resets it, and a suffocating or
    starving body loses health every tick without the policy doing anything.
    """
    if gs is None:
        return True
    nearest = gs.nearest_hostile
    contact = nearest is not None and nearest <= DANGER_DEFER_M
    if gs.health is not None and gs.health < DANGER_DEFER_HEALTH:
        if _recovery_owed(gs) or getattr(gs, "boxed_in", False):
            return False
        return not (_must_eat(gs) and not contact)
    if getattr(gs, "defer_quiet", 0) >= DEFER_QUIET_TICKS:
        return False
    return contact


INTENT_INSTRUCTIONS = "The bot is safe enough to work. What should it do next?"


def intent_question(candidates: list[str]) -> dict:
    """The `intent` choice question for a set of eligible labels.

    Shared by inference (`Brain._questions`) and the M3 dataset builder, so a fine-tuned
    head is trained on exactly the rendering it meets at inference.
    """
    return {
        "type": "choice",
        "instructions": INTENT_INSTRUCTIONS,
        "criteria": {label: CRITERIA[label] for label in candidates},
    }


TARGET_INSTRUCTIONS = ("Pick the destination to walk to. Prefer open ground that is easy "
                       "to stand on and leads toward new terrain.")
# The brain shortlists targets down to this many before Laya answers (head budget 192
# tokens across options; `predict_shortlist` keeps a handful legible).
TARGET_K = 6


def target_question(targets) -> dict:
    """The M4 `target` choice question over `targets.Target` candidates."""
    return {
        "type": "choice",
        "instructions": TARGET_INSTRUCTIONS,
        "criteria": {t.label: t.text for t in targets},
    }


@dataclass
class Decision:
    action_label: str | None
    deferred: bool = False
    candidates: list[str] = field(default_factory=list)
    answers: dict = field(default_factory=dict)
    probabilities: dict = field(default_factory=dict)
    note: str = ""
    # M4 parameter layer: the chosen destination for a label whose step needs one.
    target: Any = None
    target_meta: dict = field(default_factory=dict)


class Brain:
    """System 1: Laya in-process, one forward pass per tick."""

    def __init__(self, cfg: LayaConfig):
        from laya import Router

        kwargs: dict[str, Any] = {"preload": cfg.preload, "default": cfg.model or "multilingual"}
        if cfg.device:
            kwargs["device"] = cfg.device
        if cfg.extra_models:
            # Register (or re-point) checkpoints, e.g. a fine-tune served under `english`.
            kwargs["models"] = dict(cfg.extra_models)
        self._cfg = cfg
        self.router = Router(**kwargs)
        self._embed_fn = None

    def _questions(self, candidates: list[str], gs: Any = None) -> dict[str, dict]:
        """The gate is computed, so it is only asked when there is no state to compute it from."""
        questions: dict[str, dict] = {"danger": DANGER_SCORE}
        if gs is None:
            questions[DANGER_QID] = DANGER_Q
        if len(candidates) > 1:
            questions[INTENT_QID] = intent_question(candidates)
        return questions

    def decide(self, state: str, candidates: list[str], gs: Any = None) -> Decision:
        """One forward pass: the intent over the eligible labels, with the danger gate computed.

        `gs` (the perceived state) is the gate: `danger_from_state` decides `in_danger`, and
        `danger_matters` then decides whether that `yes` really hands the tick to the survival
        policy (see the band above). A caller with no state, and the tests, keep the old path: the
        gate is asked, and its `yes` defers unconditionally.
        """
        questions = self._questions(candidates, gs)
        kwargs: dict[str, Any] = {}
        if self._cfg.model:
            kwargs["model"] = self._cfg.model
        if self._cfg.max_len:
            kwargs["max_len"] = self._cfg.max_len
        if self._cfg.min_confidence:
            kwargs["min_confidence"] = self._cfg.min_confidence

        res = self.router.predict(state, questions, **kwargs)
        answers = res.get("answers", {}) if isinstance(res, dict) else {}
        probabilities = {
            qid: ans.get("probabilities")
            for qid, ans in answers.items()
            if isinstance(ans, dict) and ans.get("probabilities")
        }

        if gs is None:
            in_danger = answers.get(DANGER_QID, {}).get("choice") == "yes"
        else:
            in_danger = danger_from_state(gs)
            # Keep the log's shape: the run log still carries an `in_danger` answer per tick, now
            # the value the loop computed. The dataset reads it as the gate's own answer, and the
            # floor outranks it there, so a band release below cannot turn a dangerous tick into a
            # `no` label.
            answers = {**answers, DANGER_QID: {"choice": "yes" if in_danger else "no",
                                               "computed": True}}
        band = in_danger and not danger_matters(gs)
        if band:
            # The floor says danger, but nothing the survival policy can do owns this tick;
            # keep working instead of standing aside.
            in_danger = False
        if in_danger and "enter_portal" not in candidates:
            # Danger defers to the survival policy, except when entering the portal is ready:
            # the crossing is the escape route from the Overworld and must not be blocked.
            return Decision(None, deferred=True, candidates=candidates,
                            answers=answers, probabilities=probabilities,
                            note=DANGER_DEFER_NOTE)
        note = DANGER_BAND_NOTE if band else ""
        if not candidates:
            return Decision(None, deferred=True, answers=answers,
                            probabilities=probabilities, note="no valid action")
        if len(candidates) == 1:
            return Decision(candidates[0], candidates=candidates, note=note,
                            answers=answers, probabilities=probabilities)
        label = answers.get(INTENT_QID, {}).get("choice")
        if label not in candidates:
            label = candidates[0]
        return Decision(label, candidates=candidates, note=note,
                        answers=answers, probabilities=probabilities)

    def _target_embed_fn(self):
        """Mean-pooled encoder embedder for the shortlist, built once and cached."""
        if self._embed_fn is None:
            from laya.shortlist import cached_embed_fn, embed_fn_from_agent

            agent = self.router.load(self._cfg.model or "multilingual")
            self._embed_fn = cached_embed_fn(embed_fn_from_agent(agent))
        return self._embed_fn

    def choose_target(self, state: str, targets) -> tuple[Any, dict]:
        """Pick one destination from the candidates (M4 parameter layer).

        One candidate needs no model call. Up to `TARGET_K` go through a single normal
        pass; a larger pool is narrowed with `predict_shortlist`, which keeps the option
        texts legible inside the shared head budget. Returns `(target, shortlist_meta)`.
        """
        if not targets:
            return None, {}
        if len(targets) == 1:
            return targets[0], {}

        by_label = {t.label: t for t in targets}
        question = {TARGET_QID: target_question(targets)}
        kwargs: dict[str, Any] = {}
        if self._cfg.model:
            kwargs["model"] = self._cfg.model
        if self._cfg.max_len:
            kwargs["max_len"] = self._cfg.max_len

        meta: dict = {}
        if len(targets) <= TARGET_K:
            res = self.router.predict(state, question, **kwargs)
        else:
            from laya.shortlist import predict_shortlist

            res = predict_shortlist(self.router, state, question, self._target_embed_fn(),
                                    k=TARGET_K, **kwargs)
            meta = (res.get("shortlist") or {}).get(TARGET_QID, {}) if isinstance(res, dict) else {}

        answers = res.get("answers", {}) if isinstance(res, dict) else {}
        choice = answers.get(TARGET_QID, {}).get("choice")
        target = by_label.get(choice)
        if target is None:
            # Fall back to the farthest candidate (ground_targets sorts farthest first).
            target = targets[0]
            meta = {**meta, "fallback": True}
        return target, meta


# How many of the run's own action ticks the trajectory digest looks back over. Enough to show
# a loop forming (a label refused a dozen times) without carrying the whole run into the prompt.
DIGEST_WINDOW = 24


def trajectory_digest(history: list[dict], window: int = DIGEST_WINDOW) -> dict:
    """A compact read of where the run has been, built from the decision log System 1 already keeps.

    System 2 used to see only the last five raw records, which is too little to tell a one-off
    refusal from a structural loop: the same label refused twenty times in a row looked the same
    as a label tried once. The digest is the content of `runs/decisions.jsonl` folded down to what
    a next-move decision needs - the recent labels and how each one fared, which labels keep
    failing, and the base/chest ledger - so the model is told the shape of the impasse, not asked
    to re-derive it from a handful of ticks.
    """
    actions = [r for r in history if r.get("stage") == "action"][-window:]
    recent = [
        {
            "label": r.get("label"),
            "ok": bool(r.get("ok")),
            "progressed": bool(r.get("progressed")),
            "status": r.get("status"),
        }
        for r in actions
    ]
    attempts: dict[str, int] = {}
    failures: dict[str, int] = {}
    for r in actions:
        label = str(r.get("label"))
        attempts[label] = attempts.get(label, 0) + 1
        if not r.get("progressed") and r.get("status") != "succeeded":
            failures[label] = failures.get(label, 0) + 1
    # Labels that keep failing without progress are the structural ones - the thing a richer brief
    # is for. Listed worst-first so the model reads the stuck label before the noise.
    repeated_failures = [
        {"label": label, "failed": count, "attempts": attempts.get(label, count)}
        for label, count in sorted(failures.items(), key=lambda kv: -kv[1])
        if count >= 2
    ]
    last_state = next((r.get("state") for r in reversed(actions)
                       if isinstance(r.get("state"), dict)), None) or {}
    ledger = {
        "phase": last_state.get("phase"),
        "dimension": last_state.get("dimension"),
        "base": last_state.get("base"),
        "chest_pos": last_state.get("chest_pos"),
        "furnace_pos": last_state.get("furnace_pos"),
        "banked": last_state.get("banked"),
    }
    return {
        "window": len(actions),
        "recent": recent,
        "repeated_failures": repeated_failures,
        "ledger": ledger,
    }


def _plan_steps(plan: dict | None, allowed_labels: list[str]) -> list[str]:
    """The ordered labels a System-2 reply proposes, from `plan` (a list) or the legacy `action`.

    Filters to only allowed labels; a label outside the set is skipped, not run.
    """
    if not isinstance(plan, dict):
        return []
    steps = plan.get("plan")
    if isinstance(steps, list):
        ordered = [str(s) for s in steps if isinstance(s, str) and str(s) in allowed_labels]
    else:
        action = plan.get("action")
        ordered = [str(action)] if isinstance(action, str) and str(action) in allowed_labels else []
    return ordered


# Fields the escalation state carries for the log and System 1 but that only add noise to a System-2
# brief: the viewer/other player roll call never bears on the next move, and the time-of-day `phase`
# the server fills is null outside the Overworld, where it reads as "phase unknown" over a run phase
# that is in fact well defined. Both are dropped from the System-2 view and the run phase is set
# from `phase_brief` instead.
_SYSTEM2_DROP_FIELDS = ("players",)


def _system2_state_view(state: dict) -> dict:
    """The state as System 2 should read it: the logged view, trimmed and annotated.

    `as_state()` is the log's own vocabulary and must stay whole (`from_state` rebuilds a tick from
    it), so the tailoring happens on a copy. The run phase replaces the empty time-of-day box, the
    home base is marked as the Overworld landmark it always is (System 2 mid-Nether must not read
    the base coordinates as somewhere nearby), and the fields that only add noise are dropped.
    """
    view = {k: v for k, v in state.items() if k not in _SYSTEM2_DROP_FIELDS}
    view["phase"] = phase_brief(state)[0]
    base = state.get("base")
    if base is not None:
        view["base"] = {"pos": list(base), "dimension": "overworld"}
    return view


def _failure_diagnostics(state: dict) -> dict:
    """Why a reaction cannot make progress, computed so System 2 does not re-derive it from raw state.

    The stuck reactions are the ones that need a free slot or a drop in reach, so the brief names the
    pack's fullness and the nearest loaded drop outright: a pinned pack says "shed first", a drop
    tens of blocks out says "walk to it or let it lie", and neither should cost System 2 a guess.
    """
    slots_used = state.get("slots_used")
    diag: dict[str, Any] = {}
    if isinstance(slots_used, int):
        diag["pack"] = {"slots_used": slots_used, "slots_max": INVENTORY_SLOTS,
                        "full": slots_used >= INVENTORY_SLOTS}
    dists = [drop[2] for drop in (state.get("dropped_items") or [])
             if len(drop) > 2 and drop[2] is not None]
    if dists:
        diag["nearest_drop_m"] = round(min(dists), 1)
    return diag


# --------------------------------------------------------------------------- the escalation brief
#
# Measured on a real escalation (run261 it166, the live Strata slot): 34,460 prompt tokens, 95.7 s
# cold prefill, 0 cached. The brief carries its own weight - `recent_history` was eight raw decision
# records, ~25,500 of those tokens, and the trajectory digest says the same thing in ~700. The
# server reuses a prompt prefix only for a pure extension (`scripts/cache_probe.py`: identical
# repeat 34,455/34,460 cached and 0.28 s; the last 500 characters changed 32,768 cached and 4.9 s),
# so a fresh two-message conversation per escalation cannot hit the cache however stable its parts
# are - it diverges at token 0.
#
# The shape that does: a byte-stable system spine (role, phase spine, traps, the action catalogue,
# the schema) and one append-only conversation per run. The catalogue moves into the spine because
# it never changes; each escalation appends its own brief plus what the previous plan actually did,
# so every call after the first prefills only its tail.

ESCALATION_INPUT_BUDGET = 120_000   # fold the oldest exchanges before the story gets this big


def escalation_system() -> str:
    """The byte-stable spine of every escalation in a run - the part the cache holds.

    Built once and never edited mid-run: the phase and the tick's facts ride in the appended turn,
    because a change at token 0 diverges the prompt and throws the whole prefix away. The action
    catalogue belongs here for the same reason - it is the same 108 labels in every run.
    """
    phases = "\n".join(f"- {key}: {goal}" for key, (_, goal) in _PHASE_ROWS.items())
    traps = "\n".join(f"- {t}" for t in DEATH_TRAPS)
    catalogue = "\n".join(f"- {label}: {desc}" for label, desc in CRITERIA.items())
    return (
        "You are the Minecraft survival expert advising a survival bot whose own controller (Laya, "
        "a fast typed decision engine) has run out of moves. You never control the bot directly: "
        "you name the actions it can perform, in the order they should be attempted.\n\n"
        "The run works through these phases in order, each with its goal (the END STATE):\n"
        + phases + "\n\n"
        "Known death traps - flag the risk before it bites:\n" + traps + "\n\n"
        "Every action the bot can ever perform, with what it does:\n" + catalogue + "\n\n"
        "Each escalation appends the phase, the stuck label and the computed reason it keeps "
        "refusing (`failure`), the reading Laya itself gets (`situation`), the digest of the ticks "
        "that led here (`trajectory`), the actions ready this tick (`ready`), and the raw state for "
        "the fields the narrative drops. Propose the shortest ordered sequence of actions that "
        "breaks the impasse, including setup steps: an action outside `ready` may still be the right "
        "first move if clearing its precondition is what unblocks the stuck label. When "
        "`previous_plan` is present it says what your last plan did - do not repeat a step that "
        "already failed.\n\n"
        'Reply with this JSON object: {"plan": [<action labels, best first>], '
        '"goal": <short string>, "note": <why this breaks the loop, short>}.'
    )


def escalation_tail(
    state: dict,
    failure: dict,
    allowed_labels: list[str],
    trajectory: dict | None = None,
) -> dict:
    """The per-tick part of the brief: everything that changes, in one appended turn.

    `situation` is the same sentence System 1 decides on (`_review_situation`), so the depth band
    (altitude vs. probed open sky), the pack and the nearby mobs are stated rather than re-derived
    from `position`/`on_ground`/`inventory`. The raw view stays beside it for the fields the
    narrative deliberately drops, and sits last so the volatile part is at the end of the turn. The
    action catalogue is not here - it lives in the spine, which is why a tail is a few hundred
    tokens rather than 34k. Kept separate from the call so the brief - the part that shapes the
    answer - is testable without a model behind it.
    """
    phase_slug, phase_goal = phase_brief(state)
    tail = {
        "phase": {"name": phase_slug, "goal": phase_goal},
        "persona": phase_persona(state),
        "failure": {**failure, "diagnostics": _failure_diagnostics(state)},
        "situation": _review_situation(state),
        "ready": sorted(allowed_labels),
        "state": _system2_state_view(state),
    }
    if trajectory is not None:
        tail["trajectory"] = trajectory
    return tail


def _system2_chat(cfg: LLMConfig, api_key: str, messages: list[dict]) -> tuple[str, dict]:
    """One completion, with the server's cache telemetry kept.

    `cache_prompt=true` is the knob the probe established: without it the slot reuses its prefix
    only on an exact repeat. The raw response is read because the OpenAI client drops llama.cpp's
    `timings`, which is where the prefill time lives.
    """
    from openai import OpenAI

    client = OpenAI(base_url=cfg.base_url, api_key=api_key)
    raw = client.chat.completions.with_raw_response.create(
        model=cfg.model,
        # Reasoning model: thinking tokens are emitted before the JSON (the local Strata server
        # reports them as `reasoning_content`), so the cap must leave room for both. `[llm]
        # max_tokens` follows the model's output limit; a user can raise it if the server allows.
        max_tokens=cfg.max_tokens,
        messages=messages,
        response_format={"type": "json_object"},
        extra_body={"cache_prompt": True},
    )
    body = raw.http_response.json()
    usage = body.get("usage") or {}
    timings = body.get("timings") or {}
    choice = (body.get("choices") or [{}])[0]
    message = choice.get("message") or {}
    telemetry = {
        "prompt_tokens": usage.get("prompt_tokens"),
        "cached_tokens": (usage.get("prompt_tokens_details") or {}).get("cached_tokens") or 0,
        "fresh_tokens": (usage.get("prompt_tokens") or 0)
                        - (usage.get("prompt_tokens_details") or {}).get("cached_tokens", 0),
        "completion_tokens": usage.get("completion_tokens"),
        "prefill_ms": round(timings.get("prompt_ms") or 0),
        "finish_reason": choice.get("finish_reason"),
    }
    return message.get("content") or "", telemetry


@dataclass
class System2Dialogue:
    """One append-only conversation per run, so escalation N reuses escalation N-1's prefix.

    The same trick the observer proved out: a story that only ever grows keeps the slot's KV warm,
    and each turn prefills only what was appended. The reply's reasoning chain is not kept - only
    the plan - because the thinking tokens are the bulk of the assistant turn and the next impasse
    does not need them.
    """

    cfg: LLMConfig
    api_key: str | None
    messages: list[dict] = field(default_factory=list)

    def __post_init__(self) -> None:
        if not self.messages:
            self.messages = [{"role": "system", "content": escalation_system()}]

    def turn(self, state: dict, failure: dict, allowed_labels: list[str],
             trajectory: dict | None, outcome: dict | None) -> tuple[dict, dict]:
        """Ask for a way out, keeping the conversation and the telemetry."""
        brief = escalation_tail(state, failure, allowed_labels, trajectory)
        if outcome:
            brief["previous_plan"] = outcome
        self.messages.append({"role": "user", "content": json.dumps(brief, ensure_ascii=False)})
        try:
            text, telemetry = _system2_chat(self.cfg, self.api_key, self.messages)
        except Exception as e:  # escalation must never crash the loop
            return {"error": str(e)}, {"error": str(e)}
        if not text:
            return {"error": "empty model response", "finish_reason": telemetry.get("finish_reason")}, telemetry
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            data = {"error": f"non-JSON model response: {text[:120]}"}
        if not isinstance(data, dict):
            data = {"error": f"non-object model response: {type(data).__name__}"}
        steps = _plan_steps(data, CRITERIA.keys())
        data["plan"] = steps
        data["action"] = steps[0] if steps else None
        self.messages.append({"role": "assistant",
                             "content": json.dumps({"plan": steps, "goal": data.get("goal")},
                                                   ensure_ascii=False)})
        self._trim(telemetry)
        return data, telemetry

    def _trim(self, telemetry: dict) -> None:
        """Fold the oldest exchanges when the conversation nears the input budget.

        A trim is the one moment the cached prefix changes, so it is a deliberate one-off miss
        rather than a slow drift; the spine itself is never touched.
        """
        if (telemetry.get("prompt_tokens") or 0) < ESCALATION_INPUT_BUDGET:
            return
        head, body = self.messages[0], self.messages[1:]
        folded = [m["content"][:200] for m in body[:-6] if m.get("role") == "assistant"]
        self.messages = [head,
                        {"role": "user",
                         "content": "EARLIER ESCALATIONS (folded): " + json.dumps(folded[-8:])},
                        *body[-6:]]


def escalate_to_system2(
    cfg: LLMConfig,
    api_key: str | None,
    state: dict,
    failure: dict,
    allowed_labels: list[str],
    trajectory: dict | None = None,
    dialogue: System2Dialogue | None = None,
    outcome: dict | None = None,
) -> dict | None:
    """System 2: ask a generative model for a way out when System 1 cannot act (rare).

    The reply is normalised so every caller reads the same shape: `plan` is the ordered list of
    labels the model proposes (best first) and `action` is its first step, kept for the offline
    teacher and the older log readers; `telemetry` is what the server reported about the call.
    `trajectory` is the digest from `trajectory_digest`; passing it is what turns "pick a label"
    into "break this impasse". System 2 sees all available actions, not just the currently-ready
    ones, so it can propose a sequence that achieves preconditions before executing the stuck
    label, and the `failure` brief carries the computed reason (pack fullness, nearest drop) so
    the model is not left to reverse-engineer why the stuck label keeps refusing. `situation`
    carries the sentence System 1 reads, so the depth band (altitude vs. probed open sky), the pack
    and the nearby mobs are stated instead of re-derived from the raw state.

    `dialogue` is the run's append-only conversation; without one the call is a single
    self-contained exchange (the offline teacher and the tests use that path).
    """
    if not api_key:
        return {"error": f"missing {cfg.api_key_env}"}
    dlg = dialogue if dialogue is not None else System2Dialogue(cfg, api_key)
    data, telemetry = dlg.turn(state, failure, allowed_labels, trajectory, outcome)
    data["telemetry"] = telemetry
    return data


def _reasoning_of(message: Any) -> str:
    """The model's thinking, if the server returned it alongside the answer.

    The local Strata server emits the reasoning tokens as a `reasoning_content` field on the
    message (some servers use `reasoning`); the OpenAI client parks unknown fields on
    `model_extra`. Read both so the teacher can record *how* System 2 got to its pick, not only
    the pick - that is the only window onto whether the prompt is helping it decide well.
    """
    for attr in ("reasoning_content", "reasoning"):
        val = getattr(message, attr, None)
        if isinstance(val, str) and val:
            return val
    extra = getattr(message, "model_extra", None) or {}
    for key in ("reasoning_content", "reasoning"):
        val = extra.get(key)
        if isinstance(val, str) and val:
            return val
    return ""


# How many action ticks the review digest looks back over. The raw eight records the reviewer used
# to be handed cost ~67k characters and forced the model to re-count the pack and the mob list by
# hand; twelve label/outcome pairs say the same thing in a few hundred.
REVIEW_DIGEST_WINDOW = 12


def _review_situation(state: dict) -> str:
    """The tick as one readable paragraph - the same rendering System 1 sees.

    `GameState.from_state` is the inverse of the logged state, so an archived tick reads exactly as
    the live loop reads it: milestones first, then health/hunger, depth, distance to base, the chest
    network, the pack, tools, worn armour, hostiles within 16 blocks. That is the digest: the facts a
    next-move decision keys on, already phrased, instead of the raw per-field dump the model has to
    parse and add up itself.
    """
    try:
        from .perception import GameState
        return GameState.from_state(state).narrative()
    except Exception:
        return ""


def review_payload(state: dict, history: list[dict], candidates: list[str],
                   blocked_goal: dict | None = None) -> dict:
    """The digested brief System 2 reads for one review tick.

    Ordered for the server's prompt cache: the phase line, then the candidate descriptions (both
    change rarely), then the situation and the trajectory, which change every tick. Nothing in here
    is a raw field dump - the reviewer is given the reading, not the data it would have to read.

    `blocked_goal`, when given, is the phase's end-state action the engine is withholding this tick
    and the prerequisites still unmet (`graph`/`portal_lighting_blockers`). It sits beside the
    candidates - the slowly-changing block it belongs with - so a reviewer that would otherwise read
    an unlit gate as a loop sees why the milestone move is absent and points at the candidate that
    clears the first unmet need instead.
    """
    phase_slug, phase_goal = phase_brief(state)
    payload = {
        "phase": {"name": phase_slug, "goal": phase_goal},
        "candidates": {label: CRITERIA.get(label, "") for label in candidates},
    }
    if blocked_goal:
        payload["blocked_goal"] = blocked_goal
    payload["situation"] = _review_situation(state)
    payload["trajectory"] = trajectory_digest(history, window=REVIEW_DIGEST_WINDOW)
    return payload


# The neutral review framing, apart from the escalation one on purpose. The escalation prompt
# tells the model its controller is *stuck* and to break an impasse - true when the live loop has
# run out of moves, but a bias when the offline teacher asks the same model to grade an ordinary
# tick where nothing is stuck. Here the task is a plain choice among the same candidates System 1
# weighed, so the two systems answer the same question and their picks can be compared cleanly.
def review_with_system2(
    cfg: LLMConfig,
    api_key: str | None,
    state: dict,
    history: list[dict],
    candidates: list[str],
    digest: bool = True,
) -> dict:
    """System 2 as an offline reviewer: pick the single best action among `candidates`.

    No impasse framing, no full action catalogue, no failure/trajectory brief - the model sees the
    same state and the same candidate set System 1 chose from and names the one it would pick.
    Returns `{action, note, reasoning}` (or `{error}`); `reasoning` is the server's thinking when it
    returns it. This is the teacher path only; the live loop keeps `escalate_to_system2`.
    """
    if not api_key:
        return {"error": f"missing {cfg.api_key_env}"}
    options = [c for c in candidates if c in CRITERIA]
    if not options:
        return {"error": "no known candidates to review"}
    try:
        from openai import OpenAI

        client = OpenAI(base_url=cfg.base_url, api_key=api_key)
        phase_slug, phase_goal = phase_brief(state)
        # Ordered for the server's prompt cache: the fully static instruction block first (identical
        # on every call, so its KV is reused run-long), then the slowly-changing phase line, then the
        # per-tick payload. The response format already forces a JSON object, so the schema is stated
        # once and plainly - no "reply only with JSON, no markdown" plea for the model to spend
        # thinking tokens second-guessing.
        system = (
            "You are a Minecraft survival expert reviewing one decision a survival bot faced on its "
            "way to a full diamond kit, the Nether, and the End. You are given the run phase, the "
            "candidate actions available at this tick, a plain description of the situation, and a "
            "digest of the ticks leading up to it. Choose the single candidate action that best "
            "advances survival and progress right now. Judge only on the merits - you are not told "
            "which action the bot actually chose. "
            'Reply with this JSON object: {"action": <one candidate label>, "note": <short reason>}.'
        )
        if digest:
            payload = review_payload(state, history, options)
        else:
            # The raw view, kept for A/B measurements against the digest.
            payload = {
                "phase": {"name": phase_slug, "goal": phase_goal},
                "candidates": {label: CRITERIA.get(label, "") for label in options},
                "state": _system2_state_view(state),
                "recent_history": history[-8:],
            }
        # Measured against the live Strata server: the Qwen build there ignores `/no_think`,
        # `thinking_budget` and `enable_thinking` - the reasoning chain stays (and gets longer),
        # so there is no thinking lever for the reviewer. The judge's lever is OpenRouter's
        # `reasoning` control instead, which does work (see `make_judge_fn`).
        r = client.chat.completions.create(
            model=cfg.model,
            max_tokens=cfg.max_tokens,
            messages=[{"role": "system", "content": system},
                      {"role": "user", "content": json.dumps(payload, ensure_ascii=False)}],
            response_format={"type": "json_object"},
        )
        choice = r.choices[0]
        content = choice.message.content
        reasoning = _reasoning_of(choice.message)
        if not content:
            return {"error": "empty model response", "finish_reason": choice.finish_reason,
                    "reasoning": reasoning}
        data = json.loads(content)
        if not isinstance(data, dict):
            return {"error": f"non-object model response: {type(data).__name__}",
                    "reasoning": reasoning}
        action = data.get("action")
        return {
            "action": action if isinstance(action, str) and action in options else None,
            "note": str(data.get("note") or ""),
            "reasoning": reasoning,
        }
    except Exception as e:  # the teacher is offline tooling; never crash the batch
        return {"error": str(e)}
