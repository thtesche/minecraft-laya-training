"""Build a Laya training set from the run log (M3).

The run log (`runs/decisions.jsonl`) records, per executed tick, the compact state we
handed Laya (`narrative`), the eligible labels (`candidates`), the label Laya chose
(`label`), and whether that action made verifiable progress (`progressed`).

The verifier is the reward signal. A tick whose action *progressed* is a positive example
for that action in that state; a tick whose action did not progress carries no known-good
alternative, so it is dropped by default (`--include-failed` keeps it as a plain imitation
row). Training rows are emitted in Laya's own schema -- `{state, questions, expected}` --
using the *same* question builders inference uses (`brain.intent_question`, `brain.DANGER_Q`)
so the head is trained on exactly the rendering it meets at run time.

Why danger rows: Laya's head is selected by question *type* (the checkpoint carries a
`type_emb.`), so `in_danger` and `intent` share one `choice` head. An intent-only dataset
would silently un-train the gate. We therefore add an `in_danger` row per state, labelled
from a documented state heuristic that mirrors the criteria text ("a mob is attacking now or
health is very low"), with a logged Laya answer used only where the heuristic is silent.

Why the gate is still labelled here although the loop stopped asking it (`brain.danger_floor`): the
labels are how the floor is measured — the hold-out set scores a checkpoint's gate against it — and
they are what showed the trade. Three fine-tunes raised gate recall to 0,87-0,89 and each one cost
2,5-3,8 pp of intent, including a corpus with no intent row at all (G2). The head cannot be moved
on one `choice` question without moving the other, which is why the gate left the head.

The heuristic is a *floor*, not a fallback. A logged `no` while the state is unambiguously
dangerous is exactly the zero-shot gate mis-calibration this dataset exists to fix (live: a
tick at 0.3 health with a spider in range still answered `no`), so trusting that answer would
train the error in.

The floor reads three things: fatal health, a hostile inside contact range, and hunger below the
eating floor *while* something close can spend it (wounded, or a hostile in the band). The third
leg is the one the hold-out errors were made of — 17 of 27 `yes` items missed on states carrying
health 4-6, a mob 2-3 m away and hunger under `EAT_HUNGER`, all labelled `no` by the logged gate.

A *ceiling* bounds the label from above: a state that proves itself safe - health comfortably
high and the nearest hostile known to be beyond the ceiling - is a `no` even where the gate
answered `yes`. Without it a logged `yes` for a merely loaded mob is kept, training in the very
over-trigger the loop's danger band absorbs (`brain.danger_matters`): live run7b answered `yes`
at 9-24 m with health 20. Only a state that proves its own safety trips the ceiling; where the
nearest hostile is unknown (an empty `hostiles` list cannot tell "no mob" from "not recorded")
the logged answer still stands.

Where the `yes` examples come from: an action tick where the gate fired still runs (the guard
can override a defer), but the honest danger moments are the *defer* ticks - the bot stood
aside for the server survival reflex. At run time those produce no action, so an action-only
dataset drops every one of them and trains the gate on negatives alone. We therefore emit a
danger-only row for each deferred tick whose label is `yes`, and - because a refused action
in danger (`progressed=False`, e.g. a body owned by the hostile reflex) is the same honest
moment - for each such tick the heuristic calls dangerous, even though it carries no usable
intent.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Iterable

from .actions import CRITERIA
from .brain import (DANGER_BAND_M, DANGER_DEFER_HEALTH, DANGER_DEFER_M, DANGER_FLOOR_HEALTH,
                    DANGER_Q, DANGER_QID, INTENT_QID, danger_floor, intent_question)
from .perception import EAT_HUNGER, GameState
from .verify import progressed as _progressed

# Heuristic `in_danger` label, used only when a state carries no logged Laya answer. Mirrors the
# criteria text: a hostile close enough to be hitting the bot, or health low enough that the next
# hit is fatal. The four values are the loop's own (`brain.danger_floor`), imported rather than
# restated here: the gate the loop computes and the label the loop is scored against are one
# definition, and a drift between them would show up as a training signal that is not a fact.
DANGER_CLOSE_M = DANGER_DEFER_M
DANGER_LOW_HEALTH = DANGER_FLOOR_HEALTH
# The *ceiling* the floor above pairs with: a state this safe is labelled `no` even if the gate
# answered `yes`. Deliberately wider than the loop's defer radius (`brain.DANGER_DEFER_M`, contact
# range since run13): the loop must not stand aside for a merely mid-range mob, but in that same
# ambiguous band the label should still let the gate's own answer stand rather than force `no`.
# Between the floor and this ceiling the logged answer wins.
DANGER_SAFE_M = DANGER_BAND_M
DANGER_SAFE_HEALTH = DANGER_DEFER_HEALTH
# The hunger floor, third leg of the state floor: `EAT_HUNGER` is the same value the candidates
# and the narrative use (`perception.EAT_HUNGER`, `_food_band`), so the label cannot call a state
# dangerous on a threshold the loop does not act on. Hunger alone is not danger — a starving bot
# standing alone on a safe ledge is a feeding problem, not an attack — so it only counts when
# something can spend it: the bot is already wounded (below `DANGER_SAFE_HEALTH`, so natural
# regeneration is off and the next hit is not healed) or a hostile is known inside the band
# (`DANGER_SAFE_M`). That is the state the hold-out errors describe: health 4-6, a mob 2-3 m
# away, hunger under the eating floor — the gate answered `no` on 17 of the 27 `yes` items.
DANGER_HUNGER = EAT_HUNGER


def render_narrative(rec: dict) -> str | None:
    """The narrative a tick reads, re-rendered from its logged `state` when one is present.

    The log stores both the rendered `narrative` and the structured `state` (`as_state`), and
    `GameState.from_state` is the inverse, so an archived tick can be re-read through *today's*
    `narrative()` - the same renderer inference uses. That is what keeps training = inference
    after the renderer changes (the relative-narrative switch): a corpus logged under the old
    absolute wording is rebuilt in the new relative wording instead of being thrown away. When a
    tick carries no usable `state` (an old log, a hand-written fixture) the logged narrative
    stands. The death clause cannot be reconstructed - its age is not in `as_state` - so a
    re-rendered death tick simply drops that one sentence; everything a step keys on survives.
    """
    state = rec.get("state")
    if isinstance(state, dict) and state:
        try:
            rendered = GameState.from_state(state).narrative()
        except Exception:
            rendered = None
        if rendered:
            return rendered
    narrative = rec.get("narrative")
    return narrative if isinstance(narrative, str) and narrative else None


def _standing(rec: dict, name: str) -> bool:
    """Whether the logged before-state already held a block with that name.

    The before-state is in the same record as the delta (`state.resources`), so an archived tick
    can still say whether a gate/bed was already standing there when `light_portal`/`place_bed`
    ran. Old logs that never logged resources answer `False`, which keeps their behaviour.
    """
    state = rec.get("state")
    if not isinstance(state, dict):
        return False
    resources = state.get("resources")
    if not isinstance(resources, dict):
        return False
    return bool(resources.get(name))


def reverified_progress(rec: dict) -> bool:
    """Whether a tick progressed, re-judged from its logged `delta` through today's `verify`.

    The reward signal `progressed` is written at run time by whatever verifier was live then, so a
    later rule change (the pearl hunt getting a rule it never had) leaves the archived corpus
    labelled by the old, blinder verifier. The log stores the raw `delta` (the state diff) and
    `ok` (whether the call succeeded), which is exactly what `verify.progressed` reads, so the
    label can be recomputed offline - the reward-signal twin of `render_narrative` re-reading the
    narrative, and the same training = inference principle. A tick with no logged `delta` (an old
    log, a hand-written fixture) keeps its logged `progressed`.

    Deltas that predate the `portal_ignited` / `bed_placed_new` event fields are completed from
    the record's own before-state here: the standing read alone called a `place_bed` tick beside
    the base bed progress even when nothing was placed, and re-judging it with today's rules must
    not repeat that.
    """
    delta = rec.get("delta")
    label = rec.get("label")
    if not isinstance(delta, dict) or not isinstance(label, str):
        return bool(rec.get("progressed"))
    delta = dict(delta)
    if "portal_ignited" not in delta and "portal_lit" in delta:
        delta["portal_ignited"] = (bool(delta["portal_lit"]) and not _standing(rec, "nether_portal"))
    if "bed_placed_new" not in delta and "bed_placed" in delta:
        delta["bed_placed_new"] = (bool(delta["bed_placed"]) and not _standing(rec, "white_bed"))
    try:
        return bool(_progressed(label, delta, bool(rec.get("ok", True))))
    except Exception:
        return bool(rec.get("progressed"))


def _narrative_hash(narrative: str) -> str:
    """Stable short key for a narrative, used to pin a side-file judgment to its tick."""
    return hashlib.sha256(narrative.encode("utf-8")).hexdigest()[:16]


def _tick_key(judgment: dict) -> tuple[Any, Any, tuple[str, ...]]:
    """A renderer-independent identity for the tick a judgment belongs to.

    The narrative hash is the precise key, but it is a function of *today's* renderer: change one
    clause in `narrative()` and every side-file hash goes stale, and the join then silently adds
    zero rows. `(iteration, Laya's label, the eligible labels)` is logged in both files and cannot
    drift with the wording, so it is the fallback that keeps a reviewed tick joinable.
    """
    return (judgment.get("iteration"), judgment.get("laya_label"),
            tuple(sorted(judgment.get("candidates") or [])))


def _load_teacher(teacher: Path | Iterable[Path] | None) -> tuple[dict, dict]:
    """Index the teacher side-file(s) by narrative hash and, as a fallback, by tick identity.

    Two coordinates, not one, because an iteration number repeats across run logs: the narrative
    hash pins a judgment to the exact tick it reviewed even when several logs are built as one set.
    """
    if teacher is None:
        return {}, {}
    paths = [teacher] if isinstance(teacher, (str, Path)) else list(teacher)
    by_hash: dict[tuple[Any, str], dict] = {}
    by_tick: dict[tuple[Any, Any, tuple[str, ...]], dict] = {}
    for path in paths:
        for j in _read_records(Path(path)):
            h = j.get("narrative_hash")
            if isinstance(h, str):
                by_hash[(j.get("iteration"), h)] = j
            by_tick[_tick_key(j)] = j
    return by_hash, by_tick


TEACHER_GATES = ("rep-veto", "judge", "rep", "union")


def _teacher_label(teacher_map: tuple[dict, dict], rec: dict, narrative: str,
                   candidates: tuple[str, ...], laya_label: Any,
                   gate: str = "rep-veto") -> str | None:
    """The label the teacher carried for this tick, if the gate lets it through.

    The join hash is always taken over the *canonical* re-rendered narrative (what the teacher
    wrote), so a judgment is found whether or not the dataset itself was built with `rerender`.
    When that hash misses - the side-file was generated before a renderer change - the tick is
    still matched by its identity, so an expensive batch of judgments is not thrown away. Only a
    label that is a real candidate here and differs from Laya's own pick counts.

    Two independent things can support a counter-move, and `gate` decides which are required:

      * `judge` - the blind judge sided against Laya and survived the flip test (the slots swapped
        and it still chose the same action). A verdict the flip test caught reversing was about the
        letter, not the action, and is dropped.
      * `rep` - the observer named this same counter-move at least twice in the run. A critique that
        recurs across ticks is a stable read of the state, not a one-tick whim.

      * `rep-veto` (default) - the counter-move recurs, and the judge never clearly preferred Laya's
        own action. The judge need not confirm it; it can only veto it. Live: run252-254, 49
        observer disagreements -> 15 through the judge gate, 22 through this one.
      * `union` - either gate alone is enough.

    The observer is a rolling conversation, so its own earlier verdicts sit in its context:
    repetition is *not* an independent confirmation, which is why the judge keeps a veto.
    """
    if gate not in TEACHER_GATES:
        raise ValueError(f"unknown teacher gate {gate!r}, expected one of {TEACHER_GATES}")
    by_hash, by_tick = teacher_map
    if not by_hash and not by_tick:
        return None
    key = (rec.get("iteration"), _narrative_hash(render_narrative(rec) or narrative))
    j = by_hash.get(key) or by_tick.get((rec.get("iteration"), laya_label,
                                        tuple(sorted(candidates))))
    if not j:
        return None

    def usable(label: Any) -> bool:
        return isinstance(label, str) and label in candidates and label != laya_label

    judge_label = j.get("judge_label")
    judge_stable = bool(judge_label) and not j.get("flip")
    observer_label = j.get("s2_label") if j.get("teacher_source") in ("observer", "picker") else None
    repeats = j.get("better_repeats")
    repeated = int(repeats or 0) >= 2

    if gate == "judge":
        return judge_label if judge_stable and usable(judge_label) else None
    if gate == "rep":
        return observer_label if repeated and usable(observer_label) else None
    if gate == "union":
        if judge_stable and usable(judge_label):
            return judge_label
        return observer_label if repeated and usable(observer_label) else None
    # rep-veto
    if repeats is None:
        # A side-file written before the observer carried `better` has no repetition to count, so
        # the blind judge is the only evidence it offers - use the judge gate for those ticks.
        return judge_label if judge_stable and usable(judge_label) else None
    if not (repeated and usable(observer_label)):
        return None
    if judge_stable and judge_label == laya_label:
        return None  # the blind judge, on its own, clearly preferred what Laya did
    return observer_label


def _read_records(log_path: Path) -> list[dict]:
    if not log_path.exists():
        return []
    out: list[dict] = []
    for line in log_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if isinstance(rec, dict):
            out.append(rec)
    return out


def _min_hostile_distance(state: dict) -> float | None:
    dists: list[float] = []
    for row in state.get("hostiles") or []:
        if isinstance(row, (list, tuple)) and len(row) >= 3:
            d = row[2]
            if isinstance(d, (int, float)):
                dists.append(float(d))
    return min(dists) if dists else None


def _heuristic_danger(state: dict) -> bool:
    """The gate's floor on a logged state dict: `brain.danger_floor`, with the nearest hostile read
    out of the logged `hostiles` list.

    The loop computes its gate through the same function, so a label and a runtime decision cannot
    disagree about what danger means. The hunger leg is conditional for the reason given there:
    calling a starving bot on a safe ledge dangerous would train the gate to flinch at dinner.
    """
    return danger_floor(state.get("health"), state.get("food"), _min_hostile_distance(state))


def _clearly_safe(state: dict) -> bool:
    """State-only safety: health high and the nearest hostile known to be past the band.

    Requires a *known* distance beyond `DANGER_SAFE_M`: an empty or absent `hostiles` list
    cannot tell "no mob" from "not recorded", so it stays ambiguous and does not trip the
    ceiling (the logged answer stands).
    """
    health = state.get("health")
    if not isinstance(health, (int, float)) or health < DANGER_SAFE_HEALTH:
        return False
    d = _min_hostile_distance(state)
    return d is not None and d > DANGER_SAFE_M


def danger_label(state: dict, answers: dict | None) -> str | None:
    """Label for the `in_danger` question.

    The state heuristic is a *floor*: where it says danger the label is `yes` even if the logged
    gate answered `no`. A clearly safe state is a *ceiling*: where it proves safety the label is
    `no` even if the gate answered `yes`. Between the two the logged answer stands, so the gate
    gains the `yes` examples it was missing without learning the far-mob over-trigger. See the
    module docstring.
    """
    if _heuristic_danger(state):
        return "yes"
    if _clearly_safe(state):
        return "no"
    if isinstance(answers, dict):
        ans = answers.get(DANGER_QID)
        if isinstance(ans, dict) and ans.get("choice") in ("yes", "no"):
            return ans["choice"]
        if ans in ("yes", "no"):
            return ans
    return "no"


def _danger_defer_row(narrative: str, answers: dict | None, note: str | None) -> dict | None:
    """A danger-only row for a deferred tick, or None when the defer was not about danger.

    The defer reason is authoritative: either the gate's own logged `in_danger` answer said
    `yes`, or the decision carried the danger note. We deliberately do *not* fall back to the
    state heuristic here - a `no valid action` defer in a state the heuristic calls dangerous
    would otherwise be mislabelled.
    """
    logged = answers.get(DANGER_QID) if isinstance(answers, dict) else None
    choice = logged.get("choice") if isinstance(logged, dict) else logged
    if choice != "yes" and "danger" not in (note or ""):
        return None
    return {"state": narrative,
            "questions": {DANGER_QID: DANGER_Q},
            "expected": {DANGER_QID: "yes"}}


# A ping-pong is a run of ticks that keeps succeeding and gets nowhere: two labels handing the
# bot to each other (run82: `go_home` and `stow_surplus`, 481 ticks, every one "ok" and walking;
# run84: `mine_obsidian` and `go_home`, cobblestone +25 / -25), or one label repeated the same
# way. The verifier reads each tick as progress - a walk moved the bot - so without this filter
# the head learns the loop itself. A window this long with no item gained over it is dropped.
LOOP_MIN_TICKS = 6


def _inventory_delta(rec: dict) -> dict:
    delta = rec.get("delta") if isinstance(rec.get("delta"), dict) else {}
    inv = delta.get("inventory_delta")
    return inv if isinstance(inv, dict) else {}


def _deposited(rec: dict) -> bool:
    """Whether a tick actually put something away: an item left the pack."""
    return any(isinstance(v, (int, float)) and v < 0 for v in _inventory_delta(rec).values())


def _loop_ticks(records: list[dict]) -> set[int]:
    """Indices into `records` of the action ticks inside a ping-pong window (`LOOP_MIN_TICKS`).

    A window is a maximal run of consecutive action ticks that either repeats one label or
    strictly alternates two; it is a loop when no item has a net gain across it.
    """
    acts = [(i, r) for i, r in enumerate(records) if r.get("stage") == "action"]
    out: set[int] = set()
    i = 0
    while i < len(acts):
        a = acts[i][1].get("label")
        b = acts[i + 1][1].get("label") if i + 1 < len(acts) else None
        k = i + 1
        while k < len(acts) and acts[k][1].get("label") == (a if (k - i) % 2 == 0 else b):
            k += 1
        window = acts[i:k]
        net: dict[str, float] = {}
        for _, rec in window:
            for item, v in _inventory_delta(rec).items():
                if isinstance(v, (int, float)):
                    net[item] = net.get(item, 0) + v
        if len(window) >= LOOP_MIN_TICKS and not any(v > 0 for v in net.values()):
            out.update(idx for idx, _ in window)
            i = k
            continue
        i += 1
    return out


def build_rows(
    log_path: Path | Iterable[Path],
    *,
    include_failed: bool = False,
    with_danger: bool = True,
    limit: int | None = None,
    rerender: bool = False,
    reverify: bool = False,
    teacher: Path | Iterable[Path] | None = None,
    teacher_gate: str = "rep-veto",
) -> list[dict]:
    """Turn the run log into `{state, questions, expected}` training rows.

    Action ticks: only those with more than one eligible label carry an `intent` choice; a
    single-candidate tick is deterministic at run time (the filter already picked it), so it
    teaches nothing. Ticks are de-duplicated on (state, candidates). Several logs are read as
    one set; ticks inside a ping-pong window (`_loop_ticks`) teach no intent, and a
    `stow_surplus` counts only when an item actually left the pack.

    Defer ticks: a deferred tick is the bot standing aside for the server survival reflex.
    When the reason is danger that is a labelled `in_danger = yes` example - the case an
    action-only dataset never sees. It becomes a danger-only row. A defer for another reason
    ("no valid action") is ignored.

    `rerender` re-reads each tick's narrative through today's `narrative()` (see
    `render_narrative`), so an archived corpus logged under an older wording trains the head on
    exactly the rendering it meets at run time. `reverify` does the same for the reward signal:
    `progressed` is recomputed from the logged `delta` through today's `verify` (see
    `reverified_progress`), so a verifier rule added after the run - the pearl hunt getting one -
    retroactively turns a roam that worked into the verifier positive it now is, instead of
    leaving it an unverified tick the offline teacher's opinion has to fill.

    `teacher` adds the offline teacher side-file(s) (`teacher.py`) as a second, *opinion* label
    source. It never overrides the verifier: it fills a tick only where the grounded signal
    produced nothing - a teachable tick whose action did not progress - and the counter-move passes
    `teacher_gate`. On any de-dup collision with a verifier row, the verifier wins.

    There is no soft target here. Soft `gold` labels were measured on the hold-out set: the
    hedged intent rows made the head 2.1 pp worse (McNemar 18/6, p = 0.023 over 574 items), and
    every lost item was an intent question - 16 lost, 2 gained, `in_danger` untouched - while the
    hard teacher path sat inside the run-to-run noise band. A label is one action or it is no
    label.
    """
    paths = [log_path] if isinstance(log_path, (str, Path)) else list(log_path)
    records: list[dict] = []
    loops: set[int] = set()
    for path in paths:
        part = _read_records(Path(path))
        loops |= {len(records) + i for i in _loop_ticks(part)}
        records.extend(part)
    teacher_map = _load_teacher(teacher)
    rows: list[dict] = []
    seen: set[tuple[str, tuple[str, ...]]] = set()
    for index, rec in enumerate(records):
        stage = rec.get("stage")
        if stage not in ("action", "defer"):
            continue
        narrative = rec.get("narrative")
        if not isinstance(narrative, str) or not narrative:
            continue
        if rerender:
            rendered = render_narrative(rec)
            if rendered:
                narrative = rendered
        state = rec.get("state") if isinstance(rec.get("state"), dict) else {}

        if stage == "defer":
            if not with_danger:
                continue
            row = _danger_defer_row(narrative, rec.get("answers"), rec.get("note"))
            key = (narrative, ("in_danger",))
            if row is None or key in seen:
                continue
            seen.add(key)
            rows.append(row)
            if limit and len(rows) >= limit:
                break
            continue

        candidates = tuple(c for c in (rec.get("candidates") or []) if c in CRITERIA)
        label = rec.get("label")
        progress = reverified_progress(rec) if reverify else bool(rec.get("progressed"))
        teachable = (len(candidates) >= 2 and label in candidates and index not in loops
                     # The walk to the chest is no deposit: only an item leaving the pack is.
                     and (label != "stow_surplus" or _deposited(rec)))
        # The teacher's counter-move for this tick, if the gate lets it through. It is only ever
        # used below, to label a no-progress tick the verifier dropped; a tick the verifier
        # confirmed keeps Laya's own action whatever the teacher thinks.
        teach = _teacher_label(teacher_map, rec, narrative, candidates, label, gate=teacher_gate)
        if teachable and (progress or include_failed):
            key = (narrative, candidates)
            if key in seen:
                continue
            seen.add(key)

            questions: dict[str, Any] = {INTENT_QID: intent_question(list(candidates))}
            expected: dict[str, Any] = {INTENT_QID: label}
            if with_danger:
                dlabel = danger_label(state, rec.get("answers"))
                if dlabel:
                    questions[DANGER_QID] = DANGER_Q
                    expected[DANGER_QID] = dlabel

            row: dict[str, Any] = {"state": narrative, "questions": questions, "expected": expected}
            rows.append(row)
            if limit and len(rows) >= limit:
                break
            continue

        # Teacher fill (opinion, never over the verifier): a tick that *would* have been a
        # verifier positive but for its action not progressing, where the teacher's counter-move
        # passes the gate. The verifier row for the same (state, candidates) wins any collision -
        # if it was emitted above, this tick already `continue`d; here `key in seen` guards the
        # cross-tick case. A tick Laya progressed on is deliberately not re-labelled here: the
        # grounded signal already owns it, and the teacher's "another would be better" is the weak
        # opinion the plan holds below the verifier.
        if teachable and not progress and not include_failed and teach is not None:
            key = (narrative, candidates)
            if key not in seen:
                seen.add(key)
                questions = {INTENT_QID: intent_question(list(candidates))}
                expected = {INTENT_QID: teach}
                if with_danger:
                    dlabel = danger_label(state, rec.get("answers"))
                    if dlabel:
                        questions[DANGER_QID] = DANGER_Q
                        expected[DANGER_QID] = dlabel
                rows.append({"state": narrative, "questions": questions, "expected": expected,
                            "source": "teacher"})
                if limit and len(rows) >= limit:
                    break
                continue

        # A refused action (no progress) carries no usable intent, but in danger it is a `yes`
        # example for the gate - the low-health tick an action-only dataset would drop.
        if with_danger and _heuristic_danger(state):
            key = (narrative, ("in_danger",))
            if key in seen:
                continue
            seen.add(key)
            rows.append({"state": narrative,
                         "questions": {DANGER_QID: DANGER_Q},
                         "expected": {DANGER_QID: "yes"}})
            if limit and len(rows) >= limit:
                break
    return rows


def _bucket(row: dict, seed: int) -> int:
    h = hashlib.sha256(f"{seed}:{row['state']}".encode("utf-8")).hexdigest()
    return int(h[:8], 16)


def split(rows: list[dict], eval_frac: float = 0.25, seed: int = 1234) -> tuple[list[dict], list[dict]]:
    """Split into (train, eval) by a stable hash of the state, so it is reproducible.

    With very few rows the eval slice is skipped (< 4 rows needs no held-out copy; spending
    a quarter of a 5-row set on one example helps nobody).
    """
    if eval_frac <= 0 or len(rows) < 4:
        return list(rows), []
    ordered = sorted(rows, key=lambda r: _bucket(r, seed))
    n_eval = max(1, round(len(ordered) * eval_frac))
    return ordered[n_eval:], ordered[:n_eval]


def danger_only(rows: list[dict]) -> list[dict]:
    """Keep only the gate: every row loses its `intent` question, rows without a gate label go.

    The point is a measurement, not a better corpus. `in_danger` and `intent` are both `choice`
    questions, so they are fitted through one head — which is why rebalancing the gate cost intent
    accuracy in both G1 runs (intent 0.872-0.895 against the base's 0.9054) even with every intent
    row kept. A corpus that contains *only* gate rows cannot move intent by what it withholds; if
    intent still degrades after training on it, the conflict is in the shared head, and no label
    mix in this corpus will settle it. If intent stands, the trade was the mix and G1's balance
    was simply too aggressive.
    """
    out: list[dict] = []
    seen: set[str] = set()
    for r in rows:
        if r.get("expected", {}).get(DANGER_QID) not in ("yes", "no"):
            continue
        state = r.get("state")
        if state in seen:
            continue
        seen.add(state)
        out.append({"state": state,
                    "questions": {DANGER_QID: DANGER_Q},
                    "expected": {DANGER_QID: r["expected"][DANGER_QID]}})
    return out


def balance_danger(rows: list[dict], ratio: float,
                   seed: int = 1234) -> tuple[list[dict], dict[str, int]]:
    """Cap the `in_danger = no` rows to `ratio` times the `yes` ones; returns `(rows, counts)`.

    The gate is one binary head over a corpus that is 1:8.6 negatives (374 `yes` against 3213
    `no` in the 187-220 corpus), and the hold-out shows what that buys: 17 of the 27 `yes` items
    missed, 8 of the 278 `no` items wrong. Adding *more* intent rows cannot move that — twelve
    fine-tunes on top of the base checkpoint all landed at or below it — so what changes is the
    label mix the head is fitted on.

    `ratio` is the ceiling on negatives per positive (3.0 aims at 1:3). Which negatives survive
    is decided by a stable hash of the state, the same `_bucket` the split uses: the cap is a
    property of the corpus, not of the order the logs were read in, and a rebuild with the same
    seed caps the same rows. Rows that carry no `in_danger` label are untouched — the cap is on
    the gate's class balance, not on the row count.

    A capped negative is **stripped, not deleted**, whenever it carries an intent label: the row
    keeps its `intent` question and loses only the gate question. Deleting the row instead — the
    first version of this function — paid for the gate with intent data: 1666 capped rows were
    1666 intent examples gone, and all three G1 repeats came back with intent 0.9-2.1 pp lower
    while the gate gained 15-18 pp of `yes` recall. The gate's class balance is the thing being
    changed; nothing else in the corpus should move with it. A stripped row that becomes a
    duplicate of a row already kept is dropped, so the cap cannot quietly re-balance intent.

    Only ever apply it to the training side: an eval or hold-out set balanced this way no longer
    resembles the ticks the loop actually meets, and its accuracy stops meaning anything.
    """
    if ratio <= 0:
        return list(rows), {"danger_yes": 0, "danger_no": 0, "danger_no_dropped": 0,
                            "danger_rows_stripped": 0}
    yes = sum(1 for r in rows if r.get("expected", {}).get(DANGER_QID) == "yes")
    negatives = [r for r in rows if r.get("expected", {}).get(DANGER_QID) == "no"]
    keep = round(yes * ratio)
    negatives.sort(key=lambda r: _bucket(r, seed))
    capped = negatives[keep:] if len(negatives) > keep else []
    if not capped:
        return list(rows), {"danger_yes": yes, "danger_no": len(negatives),
                            "danger_no_dropped": 0, "danger_rows_stripped": 0}
    capped_ids = {id(r) for r in capped}
    out: list[dict] = []
    seen: set[tuple] = set()
    stripped = 0
    for r in rows:
        if id(r) not in capped_ids:
            key = (r.get("state"), tuple(sorted((r.get("questions") or {}).keys())))
            if key in seen:
                continue
            seen.add(key)
            out.append(r)
            continue
        questions = {k: v for k, v in (r.get("questions") or {}).items() if k != DANGER_QID}
        expected = {k: v for k, v in (r.get("expected") or {}).items() if k != DANGER_QID}
        if not expected:
            continue                      # a gate-only row: the cap removes it outright
        key = (r.get("state"), tuple(sorted(questions.keys())))
        if key in seen:
            continue                      # the same intent row is already kept unstripped
        seen.add(key)
        stripped += 1
        out.append({**r, "questions": questions, "expected": expected})
    return out, {"danger_yes": yes, "danger_no": len(negatives),
                 "danger_no_dropped": len(capped), "danger_rows_stripped": stripped}


def write_jsonl(path: Path, rows: Iterable[dict]) -> int:
    path.parent.mkdir(parents=True, exist_ok=True)
    n = 0
    with path.open("w", encoding="utf-8") as f:
        for row in rows:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
            n += 1
    return n
