"""Tests for the M3 dataset builder (`mlaya.dataset`). Stdlib unittest, no extra deps.

Run: PYTHONPATH=src .venv/bin/python -m unittest discover -s tests -v
"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from mlaya import dataset as ds
from mlaya.actions import CRITERIA
from mlaya.brain import DANGER_Q, DANGER_QID, INTENT_QID, intent_question


def _rec(narrative, candidates, label, *, progressed=True, health=20.0, food=None,
         hostiles=None, answers=None, stage="action", note=None):
    state = {"health": health, "hostiles": hostiles or []}
    if food is not None:
        state["food"] = food
    return {
        "stage": stage,
        "narrative": narrative,
        "candidates": list(candidates),
        "label": label,
        "progressed": progressed,
        "state": state,
        "answers": answers,
        "note": note,
    }


def _write(tmp: Path, records) -> Path:
    p = tmp / "decisions.jsonl"
    p.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")
    return p


class BuildRowsTest(unittest.TestCase):
    def test_multi_candidate_progressed_becomes_row(self):
        with tempfile.TemporaryDirectory() as d:
            p = _write(Path(d), [
                _rec("safe state", ["mine_stone", "get_wood"], "mine_stone"),
            ])
            rows = ds.build_rows(p)
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["state"], "safe state")
        self.assertEqual(row["expected"][INTENT_QID], "mine_stone")
        # The intent question must be byte-for-byte the inference rendering.
        self.assertEqual(row["questions"][INTENT_QID], intent_question(["mine_stone", "get_wood"]))
        # Danger row present, labelled from the (safe) state heuristic.
        self.assertEqual(row["expected"][DANGER_QID], "no")
        self.assertEqual(row["questions"][DANGER_QID], DANGER_Q)

    def test_single_candidate_is_deterministic_and_skipped(self):
        with tempfile.TemporaryDirectory() as d:
            p = _write(Path(d), [
                _rec("safe", ["mine_stone"], "mine_stone"),
            ])
            rows = ds.build_rows(p)
        self.assertEqual(rows, [])

    def test_failed_tick_dropped_by_default_kept_with_flag(self):
        with tempfile.TemporaryDirectory() as d:
            p = _write(Path(d), [
                _rec("safe", ["mine_stone", "get_wood"], "get_wood", progressed=False),
            ])
            self.assertEqual(ds.build_rows(p), [])
            kept = ds.build_rows(p, include_failed=True)
        self.assertEqual(len(kept), 1)
        self.assertEqual(kept[0]["expected"][INTENT_QID], "get_wood")

    def test_a_refused_danger_tick_becomes_a_yes_row(self):
        # A refused action carries no usable intent, but at 0.3 health it is the one example
        # that teaches the gate the low-health `yes` - even with a logged `no`.
        with tempfile.TemporaryDirectory() as d:
            p = _write(Path(d), [
                _rec("hurt", ["eat_food", "hunt_wool"], "eat_food", progressed=False,
                     health=0.3, answers={DANGER_QID: {"choice": "no"}}),
            ])
            rows = ds.build_rows(p)
        self.assertEqual(rows, [{"state": "hurt",
                                 "questions": {DANGER_QID: DANGER_Q},
                                 "expected": {DANGER_QID: "yes"}}])

    def test_a_refused_tick_becomes_a_yes_row_on_hunger_alone(self):
        # Same shape as the low-health case, on the third leg of the floor: wounded under the
        # eating floor, nothing close enough to be the contact-range floor by itself.
        with tempfile.TemporaryDirectory() as d:
            p = _write(Path(d), [
                _rec("hungry and hurt", ["eat_food", "hunt_wool"], "eat_food", progressed=False,
                     health=12.0, food=9.0, answers={DANGER_QID: {"choice": "no"}}),
            ])
            rows = ds.build_rows(p)
        self.assertEqual(rows, [{"state": "hungry and hurt",
                                 "questions": {DANGER_QID: DANGER_Q},
                                 "expected": {DANGER_QID: "yes"}}])

    def test_duplicate_state_and_candidates_deduped(self):
        with tempfile.TemporaryDirectory() as d:
            p = _write(Path(d), [
                _rec("same", ["mine_stone", "get_wood"], "mine_stone"),
                _rec("same", ["mine_stone", "get_wood"], "get_wood"),
            ])
            rows = ds.build_rows(p)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["expected"][INTENT_QID], "mine_stone")

    def test_unknown_candidates_and_labels_ignored(self):
        with tempfile.TemporaryDirectory() as d:
            p = _write(Path(d), [
                _rec("x", ["mine_stone", "not_a_real_label"], "not_a_real_label"),
            ])
            rows = ds.build_rows(p)
        # After filtering unknown labels only one candidate remains -> deterministic -> skipped.
        self.assertEqual(rows, [])

    def test_a_defer_without_a_danger_reason_is_ignored(self):
        with tempfile.TemporaryDirectory() as d:
            p = _write(Path(d), [
                _rec("safe", ["mine_stone", "get_wood"], "mine_stone", stage="defer",
                     answers={DANGER_QID: {"choice": "no"}}, note="no valid action"),
            ])
            rows = ds.build_rows(p)
        self.assertEqual(rows, [])

    def test_a_danger_defer_becomes_a_yes_row(self):
        # A deferred tick produces no action at all, so an action-only dataset would drop it -
        # yet it is the one place a real gate `yes` survives. It becomes a danger-only row.
        with tempfile.TemporaryDirectory() as d:
            p = _write(Path(d), [
                _rec("a skeleton is shooting me", ["mine_stone", "get_wood"], None,
                     stage="defer", answers={DANGER_QID: {"choice": "yes"}},
                     note="in danger -> survival policy"),
            ])
            rows = ds.build_rows(p)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["state"], "a skeleton is shooting me")
        self.assertEqual(rows[0]["expected"], {DANGER_QID: "yes"})
        self.assertNotIn(INTENT_QID, rows[0]["questions"])

    def test_a_danger_defer_is_dropped_without_the_danger_flag(self):
        with tempfile.TemporaryDirectory() as d:
            p = _write(Path(d), [
                _rec("a skeleton is shooting me", ["mine_stone", "get_wood"], None,
                     stage="defer", note="in danger -> survival policy"),
            ])
            rows = ds.build_rows(p, with_danger=False)
        self.assertEqual(rows, [])

    def test_the_danger_note_alone_is_enough(self):
        # Older logs carry the reason in the note but no logged answers.
        with tempfile.TemporaryDirectory() as d:
            p = _write(Path(d), [
                _rec("hurt", ["mine_stone", "get_wood"], None, stage="defer",
                     note="in danger -> survival policy"),
            ])
            rows = ds.build_rows(p)
        self.assertEqual(rows, [{"state": "hurt",
                                 "questions": {DANGER_QID: DANGER_Q},
                                 "expected": {DANGER_QID: "yes"}}])

    def test_limit(self):
        with tempfile.TemporaryDirectory() as d:
            p = _write(Path(d), [
                _rec(f"state {i}", ["mine_stone", "get_wood"], "mine_stone") for i in range(5)
            ])
            rows = ds.build_rows(p, limit=2)
        self.assertEqual(len(rows), 2)

    def test_no_danger_flag(self):
        with tempfile.TemporaryDirectory() as d:
            p = _write(Path(d), [
                _rec("safe", ["mine_stone", "get_wood"], "mine_stone"),
            ])
            rows = ds.build_rows(p, with_danger=False)
        self.assertNotIn(DANGER_QID, rows[0]["questions"])


class DangerLabelTest(unittest.TestCase):
    def test_low_health_is_danger(self):
        self.assertEqual(ds.danger_label({"health": 5.0, "hostiles": []}, None), "yes")

    def test_close_hostile_is_danger(self):
        state = {"health": 20.0, "hostiles": [["zombie", 1, 3.0]]}
        self.assertEqual(ds.danger_label(state, None), "yes")

    def test_far_hostile_is_safe(self):
        state = {"health": 20.0, "hostiles": [["zombie", 1, 12.0]]}
        self.assertEqual(ds.danger_label(state, None), "no")

    def test_heuristic_yes_overrides_a_logged_no(self):
        # The logged `no` at fatal health is the mis-calibration the gate is trained to fix,
        # so the state heuristic wins over it.
        state = {"health": 3.0, "hostiles": []}  # heuristic says yes
        answers = {DANGER_QID: {"choice": "no"}}
        self.assertEqual(ds.danger_label(state, answers), "yes")

    def test_logged_yes_survives_an_ambiguous_state(self):
        # No hostile distance recorded: the state cannot prove safety, so the logged `yes`
        # (the example the gate was missing) still stands.
        state = {"health": 20.0, "hostiles": []}
        answers = {DANGER_QID: {"choice": "yes"}}
        self.assertEqual(ds.danger_label(state, answers), "yes")

    def test_logged_yes_survives_a_hostile_inside_the_band(self):
        # In the ambiguous band between the floor (`DANGER_CLOSE_M`) and the ceiling
        # (`DANGER_SAFE_M`, boundary included) the state cannot decide, so the gate's `yes` is
        # kept.
        answers = {DANGER_QID: {"choice": "yes"}}
        for d in (4.5, 6.0, 8.0):
            state = {"health": 20.0, "hostiles": [["zombie", 1, d]]}
            self.assertEqual(ds.danger_label(state, answers), "yes", f"at {d} m")

    def test_logged_yes_is_dropped_when_the_state_proves_safe(self):
        # A far, known hostile at full health is the over-trigger the runtime band absorbs
        # (live run7b answered `yes` at 9-24 m): the ceiling labels it `no` despite the `yes`.
        state = {"health": 20.0, "hostiles": [["zombie", 1, 12.0]]}
        answers = {DANGER_QID: {"choice": "yes"}}
        self.assertEqual(ds.danger_label(state, answers), "no")

    def test_ceiling_needs_health_above_the_band(self):
        # Low-ish health keeps the logged `yes` even with the mob far away.
        state = {"health": 14.0, "hostiles": [["zombie", 1, 12.0]]}
        answers = {DANGER_QID: {"choice": "yes"}}
        self.assertEqual(ds.danger_label(state, answers), "yes")

    def test_flat_choice_answer_accepted(self):
        answers = {DANGER_QID: "yes"}
        self.assertEqual(ds.danger_label({"health": 20.0}, answers), "yes")

    def test_hunger_below_the_floor_while_wounded_is_danger(self):
        # The hold-out's missed `yes` shape: regeneration is off below `DANGER_SAFE_HEALTH`, so a
        # bot under the eating floor takes the next hit and cannot heal it.
        state = {"health": 12.0, "food": 9.0, "hostiles": []}
        self.assertEqual(ds.danger_label(state, None), "yes")

    def test_hunger_below_the_floor_with_a_mob_in_the_band_is_danger(self):
        state = {"health": 20.0, "food": 10.0, "hostiles": [["zombie", 1, 6.0]]}
        self.assertEqual(ds.danger_label(state, None), "yes")

    def test_hunger_alone_is_not_danger(self):
        # A starving bot with nothing near is a feeding problem, not an attack: the gate must not
        # learn to flinch at dinner.
        state = {"health": 20.0, "food": 6.0, "hostiles": []}
        self.assertEqual(ds.danger_label(state, None), "no")

    def test_hunger_floor_stops_where_the_state_proves_safe(self):
        # The ceiling still outranks the hunger floor: full health and a known mob past the band
        # is the over-trigger the runtime band absorbs.
        state = {"health": 20.0, "food": 10.0, "hostiles": [["zombie", 1, 12.0]]}
        answers = {DANGER_QID: {"choice": "yes"}}
        self.assertEqual(ds.danger_label(state, answers), "no")

    def test_the_hunger_floor_is_the_loop_s_own_eating_floor(self):
        from mlaya.perception import EAT_HUNGER
        self.assertEqual(ds.DANGER_HUNGER, EAT_HUNGER)


class RenderNarrativeTest(unittest.TestCase):
    """A tick is re-read through today's `narrative()` from its logged `state` (A4)."""

    def test_a_tick_with_state_is_rerendered(self):
        rec = {"narrative": "old absolute wording x=1, y=2, z=3",
               "state": {"health": 20.0, "food": 20.0, "position": [1000.0, 72.0, -500.0],
                         "surface": [1000, 72, -500], "on_ground": True, "hostiles": []}}
        out = ds.render_narrative(rec)
        self.assertIn("At the surface", out)
        self.assertNotIn("x=", out)

    def test_a_tick_without_state_keeps_its_logged_narrative(self):
        self.assertEqual(ds.render_narrative({"narrative": "logged only"}), "logged only")

    def test_rerendering_keeps_the_clauses_the_live_tick_had(self):
        # Training must read what inference reads: a re-rendered tick keeps the notification
        # backlog, not just the position and the base.
        rec = {"narrative": "whatever was logged",
               "state": {"health": 20.0, "food": 20.0, "position": [10.0, 60.0, 10.0],
                         "surface": [10, 60, 10], "on_ground": True, "hostiles": [], "unread": 3,
                         "notifications": ["lava: dry footing"]}}
        out = ds.render_narrative(rec)
        self.assertIn("Unread notifications (3): lava: dry footing", out)
        self.assertIn("At the surface", out)

    def test_rerender_changes_the_row_state(self):
        with tempfile.TemporaryDirectory() as d:
            rec = _rec("old absolute x=5", ["mine_stone", "get_wood"], "mine_stone")
            rec["state"] = {"health": 20.0, "food": 20.0, "position": [5.0, 70.0, 5.0],
                            "surface": [5, 70, 5], "on_ground": True, "hostiles": []}
            p = _write(Path(d), [rec])
            plain = ds.build_rows(p)
            rerendered = ds.build_rows(p, rerender=True)
        self.assertEqual(plain[0]["state"], "old absolute x=5")
        self.assertIn("At the surface", rerendered[0]["state"])
        self.assertNotIn("x=", rerendered[0]["state"])

    def test_reverify_relabels_a_roam_the_old_verifier_missed(self):
        # run111's search_enderman roams were logged no-progress (the verifier had no rule for
        # the label), so the corpus threw them away and the teacher's opinion had to fill them.
        # Today's rule reads the logged delta's movement as progress, turning the roam into the
        # verifier positive it is -- without reverify the tick stays unverified.
        with tempfile.TemporaryDirectory() as d:
            rec = _rec("roam state", ["search_enderman", "go_home"], "search_enderman",
                       progressed=False)
            rec["delta"] = {"inventory_delta": {}, "pos_delta": 20.0}
            rec["ok"] = True
            p = _write(Path(d), [rec])
            plain = ds.build_rows(p)
            reverified = ds.build_rows(p, reverify=True)
        self.assertEqual(plain, [])  # logged no-progress, nothing from the old verifier
        self.assertEqual(len(reverified), 1)
        self.assertEqual(reverified[0]["expected"][INTENT_QID], "search_enderman")

    def test_reverify_leaves_a_tick_without_a_delta_on_its_logged_label(self):
        # An old log or a hand-written fixture carries no delta to re-judge; the logged value stands.
        self.assertFalse(ds.reverified_progress({"label": "search_enderman", "progressed": False}))
        self.assertTrue(ds.reverified_progress({"label": "mine_stone", "progressed": True}))

    def test_reverify_rebuilds_the_bed_event_from_the_before_state(self):
        # A held `place_bed` tick beside a bed that already stood there: the old rule read the
        # standing block as a placement (run156 it259-262, `pos_delta` 0.0). The archived record
        # still carries the before-state's resources, so reverify can see the bed was there all
        # along.
        standing = {"label": "place_bed", "ok": False, "progressed": True,
                    "delta": {"inventory_delta": {}, "pos_delta": 0.0, "bed_placed": True},
                    "state": {"resources": {"white_bed": [{"x": 1, "y": 2, "z": 3}]}}}
        self.assertFalse(ds.reverified_progress(standing))
        fresh = dict(standing, state={"resources": {}})
        self.assertTrue(ds.reverified_progress(fresh))


class TeacherSourceTest(unittest.TestCase):
    """The teacher side-file fills no-progress ticks; the verifier always wins a collision (B4)."""

    def _tick(self, iteration, candidates, label, *, progressed, narrative, state=None):
        rec = _rec(narrative, candidates, label, progressed=progressed)
        rec["iteration"] = iteration
        if state is not None:
            rec["state"] = state
        return rec

    def _teacher(self, rec, judge_label):
        return {"iteration": rec["iteration"],
                "narrative_hash": ds._narrative_hash(ds.render_narrative(rec)),
                "candidates": rec["candidates"], "laya_label": rec["label"],
                "judge_label": judge_label}

    def test_a_no_progress_tick_is_filled_by_the_judge(self):
        with tempfile.TemporaryDirectory() as d:
            rec = self._tick(3, ["mine_stone", "get_wood"], "get_wood",
                             progressed=False, narrative="safe no-progress")
            log = _write(Path(d), [rec])
            tf = Path(d) / "teacher.jsonl"
            tf.write_text(json.dumps(self._teacher(rec, "mine_stone")) + "\n", encoding="utf-8")
            plain = ds.build_rows(log)
            taught = ds.build_rows(log, teacher=tf)
        self.assertEqual(plain, [])  # no progress, nothing from the verifier
        self.assertEqual(len(taught), 1)
        self.assertEqual(taught[0]["expected"][INTENT_QID], "mine_stone")

    def test_a_side_file_from_an_older_renderer_still_joins(self):
        # The narrative hash is a function of the renderer, so a batch of judgments recorded
        # before a wording change would join to nothing and the LLM cost would be wasted. The
        # tick's own identity (iteration, Laya's label, the eligible labels) still matches.
        with tempfile.TemporaryDirectory() as d:
            rec = self._tick(3, ["mine_stone", "get_wood"], "get_wood",
                             progressed=False, narrative="safe no-progress",
                             state={"health": 20.0, "food": 20.0, "position": [5.0, 70.0, 5.0],
                                   "on_ground": True, "hostiles": []})
            log = _write(Path(d), [rec])
            stale = {"iteration": 3, "narrative_hash": "0" * 16,
                     "candidates": ["mine_stone", "get_wood"], "laya_label": "get_wood",
                     "judge_label": "mine_stone"}
            tf = Path(d) / "teacher.jsonl"
            tf.write_text(json.dumps(stale) + "\n", encoding="utf-8")
            taught = ds.build_rows(log, rerender=True, teacher=tf)
        self.assertEqual(len(taught), 1)
        self.assertEqual(taught[0]["expected"][INTENT_QID], "mine_stone")

    def test_a_verdict_that_flips_on_the_slot_swap_is_not_taught(self):
        # The flip test re-judges the same two actions in the opposite slots. A verdict that
        # changes with the letter is a reaction to the letter, and run220 caught four of its
        # seventeen verdicts doing exactly that - those cannot become training labels.
        with tempfile.TemporaryDirectory() as d:
            rec = self._tick(3, ["mine_stone", "get_wood"], "get_wood",
                             progressed=False, narrative="safe no-progress")
            log = _write(Path(d), [rec])
            entry = self._teacher(rec, "mine_stone")
            entry.update({"flip_verdict": "B", "flip_label": "get_wood", "flip": True})
            tf = Path(d) / "teacher.jsonl"
            tf.write_text(json.dumps(entry) + "\n", encoding="utf-8")
            taught = ds.build_rows(log, teacher=tf)
        self.assertEqual(taught, [])

    def test_a_verdict_that_survives_the_swap_is_still_taught(self):
        with tempfile.TemporaryDirectory() as d:
            rec = self._tick(3, ["mine_stone", "get_wood"], "get_wood",
                             progressed=False, narrative="safe no-progress")
            log = _write(Path(d), [rec])
            entry = self._teacher(rec, "mine_stone")
            entry.update({"flip_verdict": "A", "flip_label": "mine_stone", "flip": False})
            tf = Path(d) / "teacher.jsonl"
            tf.write_text(json.dumps(entry) + "\n", encoding="utf-8")
            taught = ds.build_rows(log, teacher=tf)
        self.assertEqual(len(taught), 1)
        self.assertEqual(taught[0]["expected"][INTENT_QID], "mine_stone")

    def test_a_tick_the_teacher_never_reviewed_is_not_filled(self):
        # The fallback must not let a judgment from a different run's same iteration leak in.
        with tempfile.TemporaryDirectory() as d:
            rec = self._tick(3, ["mine_stone", "get_wood"], "get_wood",
                             progressed=False, narrative="safe no-progress")
            log = _write(Path(d), [rec])
            other = {"iteration": 3, "narrative_hash": "1" * 16,
                     "candidates": ["mine_stone", "explore"], "laya_label": "explore",
                     "judge_label": "mine_stone"}
            tf = Path(d) / "teacher.jsonl"
            tf.write_text(json.dumps(other) + "\n", encoding="utf-8")
            rows = ds.build_rows(log, teacher=tf)
        self.assertEqual(rows, [])

    def test_the_verifier_wins_a_progressed_tick(self):
        # Laya's action progressed: the grounded row stands, the judge's dissent is dropped.
        with tempfile.TemporaryDirectory() as d:
            rec = self._tick(3, ["mine_stone", "get_wood"], "get_wood",
                             progressed=True, narrative="safe progressed")
            log = _write(Path(d), [rec])
            tf = Path(d) / "teacher.jsonl"
            tf.write_text(json.dumps(self._teacher(rec, "mine_stone")) + "\n", encoding="utf-8")
            rows = ds.build_rows(log, teacher=tf)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["expected"][INTENT_QID], "get_wood")

    def test_a_judge_label_equal_to_layas_is_not_a_fill(self):
        with tempfile.TemporaryDirectory() as d:
            rec = self._tick(3, ["mine_stone", "get_wood"], "get_wood",
                             progressed=False, narrative="safe")
            log = _write(Path(d), [rec])
            tf = Path(d) / "teacher.jsonl"
            tf.write_text(json.dumps(self._teacher(rec, "get_wood")) + "\n", encoding="utf-8")
            rows = ds.build_rows(log, teacher=tf)
        self.assertEqual([r for r in rows if INTENT_QID in r["expected"]], [])

    def test_the_join_survives_rerender(self):
        # Side-file hashes the canonical re-rendered narrative, so the join holds whether or not
        # the dataset itself is built with rerender.
        state = {"health": 20.0, "food": 20.0, "position": [5.0, 70.0, 5.0],
                 "surface": [5, 70, 5], "on_ground": True, "hostiles": []}
        with tempfile.TemporaryDirectory() as d:
            rec = self._tick(3, ["mine_stone", "get_wood"], "get_wood",
                             progressed=False, narrative="old absolute x=5", state=state)
            log = _write(Path(d), [rec])
            tf = Path(d) / "teacher.jsonl"
            tf.write_text(json.dumps(self._teacher(rec, "mine_stone")) + "\n", encoding="utf-8")
            rows = ds.build_rows(log, teacher=tf, rerender=True)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["expected"][INTENT_QID], "mine_stone")
        self.assertIn("At the surface", rows[0]["state"])


class TeacherGateTest(unittest.TestCase):
    """The teacher labels a no-progress tick, and only through the gate. No soft targets."""

    def _tick(self, iteration, candidates, label, *, progressed, narrative):
        rec = _rec(narrative, candidates, label, progressed=progressed)
        rec["iteration"] = iteration
        return rec

    def _teacher(self, rec, judge_label, **extra):
        j = {"iteration": rec["iteration"],
             "narrative_hash": ds._narrative_hash(ds.render_narrative(rec)),
             "candidates": rec["candidates"], "laya_label": rec["label"],
             "judge_label": judge_label}
        j.update(extra)
        return j

    def _build(self, rec, judge, **kw):
        with tempfile.TemporaryDirectory() as d:
            log = _write(Path(d), [rec])
            tf = Path(d) / "teacher.jsonl"
            tf.write_text(json.dumps(judge) + "\n", encoding="utf-8")
            return ds.build_rows(log, teacher=tf, **kw)

    def _observer_teacher(self, rec, better, repeats, judge_label=None, flip=False):
        return self._teacher(rec, judge_label,
                             teacher_source="observer", s2_label=better,
                             better_repeats=repeats, flip=flip)

    def test_a_progressed_disagreement_keeps_laya_s_own_label(self):
        # The verifier confirmed the tick, so the teacher has nothing to say about it.
        rec = self._tick(3, ["mine_stone", "get_wood"], "get_wood",
                         progressed=True, narrative="safe progressed")
        rows = self._build(rec, self._observer_teacher(rec, "mine_stone", 4))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["expected"][INTENT_QID], "get_wood")
        self.assertNotIn("gold", rows[0])
        self.assertNotIn("source", rows[0])

    def test_a_no_progress_tick_is_filled_with_the_teacher_s_action(self):
        rec = self._tick(3, ["mine_stone", "get_wood"], "get_wood",
                         progressed=False, narrative="safe no-progress")
        rows = self._build(rec, self._observer_teacher(rec, "mine_stone", 2))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["expected"][INTENT_QID], "mine_stone")
        self.assertEqual(rows[0]["source"], "teacher")
        self.assertNotIn("gold", rows[0])

    def test_without_a_teacher_the_no_progress_tick_is_dropped(self):
        rec = self._tick(3, ["mine_stone", "get_wood"], "get_wood",
                         progressed=False, narrative="safe no-progress")
        with tempfile.TemporaryDirectory() as d:
            log = _write(Path(d), [rec])
            rows = ds.build_rows(log)
        self.assertEqual(rows, [])

    def test_no_row_carries_a_soft_gold_target(self):
        rec = self._tick(3, ["mine_stone", "get_wood"], "get_wood",
                         progressed=False, narrative="safe no-progress")
        rows = self._build(rec, self._observer_teacher(rec, "mine_stone", 3))
        self.assertFalse(any("gold" in r for r in rows))

    def test_a_flipped_verdict_is_not_used(self):
        # A slot-biased verdict carries no label: the tick stays unlabelled rather than being
        # filled with an opinion that reversed when the options were swapped.
        rec = self._tick(3, ["mine_stone", "get_wood"], "get_wood",
                         progressed=False, narrative="safe no-progress")
        judge = self._teacher(rec, "mine_stone",
                              flip_verdict="B", flip_label="get_wood", flip=True)
        rows = self._build(rec, judge)
        self.assertEqual(rows, [])

    def test_rep_veto_needs_the_counter_move_named_twice(self):
        rec = self._tick(3, ["mine_stone", "get_wood"], "get_wood",
                         progressed=False, narrative="safe no-progress")
        once = self._build(rec, self._observer_teacher(rec, "mine_stone", 1))
        self.assertEqual(once, [])
        twice = self._build(rec, self._observer_teacher(rec, "mine_stone", 2))
        self.assertEqual(twice[0]["expected"][INTENT_QID], "mine_stone")

    def test_rep_veto_is_blocked_when_the_judge_prefers_laya(self):
        rec = self._tick(3, ["mine_stone", "get_wood"], "get_wood",
                         progressed=False, narrative="safe no-progress")
        rows = self._build(rec, self._observer_teacher(rec, "mine_stone", 4,
                                                       judge_label="get_wood"))
        self.assertEqual(rows, [])

    def test_rep_veto_survives_an_unstable_judge_verdict(self):
        # The judge flipped when the slots swapped, so it has no opinion to veto with; the
        # observer's repeated, candidate-grounded counter-move still stands.
        rec = self._tick(3, ["mine_stone", "get_wood"], "get_wood",
                         progressed=False, narrative="safe no-progress")
        rows = self._build(rec, self._observer_teacher(rec, "mine_stone", 3,
                                                       judge_label="get_wood", flip=True))
        self.assertEqual(rows[0]["expected"][INTENT_QID], "mine_stone")

    def test_the_judge_gate_is_selectable(self):
        rec = self._tick(3, ["mine_stone", "get_wood"], "get_wood",
                         progressed=False, narrative="safe no-progress")
        # Named only once, so the repetition gate rejects it; the judge gate accepts it.
        entry = self._observer_teacher(rec, "mine_stone", 1, judge_label="mine_stone")
        rows = self._build(rec, entry, teacher_gate="judge")
        self.assertEqual(rows[0]["expected"][INTENT_QID], "mine_stone")
        self.assertEqual(self._build(rec, entry, teacher_gate="rep"), [])

    def test_a_side_file_without_repetition_falls_back_to_the_judge(self):
        # Side-files written before the observer carried `better` have no repetition to count; the
        # default gate must not silently throw all of their labels away.
        rec = self._tick(3, ["mine_stone", "get_wood"], "get_wood",
                         progressed=False, narrative="safe no-progress")
        rows = self._build(rec, self._teacher(rec, "mine_stone"))
        self.assertEqual(rows[0]["expected"][INTENT_QID], "mine_stone")

    def test_an_unknown_gate_is_rejected(self):
        rec = self._tick(3, ["mine_stone", "get_wood"], "get_wood",
                         progressed=False, narrative="safe no-progress")
        with self.assertRaises(ValueError):
            self._build(rec, self._teacher(rec, "mine_stone"), teacher_gate="vibes")


class DangerOnlyTest(unittest.TestCase):
    """Gate-only: does a head fitted on gate rows alone still lose intent? (`--danger-only`)"""

    def test_every_intent_question_is_stripped_and_unlabelled_rows_go(self):
        rows = [{"state": "a", "questions": {INTENT_QID: intent_question(["mine_stone",
                                                                         "get_wood"]),
                                             DANGER_QID: DANGER_Q},
                 "expected": {INTENT_QID: "get_wood", DANGER_QID: "no"}},
                {"state": "b", "questions": {DANGER_QID: DANGER_Q},
                 "expected": {DANGER_QID: "yes"}},
                {"state": "c", "questions": {INTENT_QID: intent_question(["mine_stone",
                                                                          "get_wood"])},
                 "expected": {INTENT_QID: "mine_stone"}}]
        out = ds.danger_only(rows)
        self.assertEqual([r["state"] for r in out], ["a", "b"])
        self.assertTrue(all(r["questions"] == {DANGER_QID: DANGER_Q} for r in out))
        self.assertTrue(all(INTENT_QID not in r["expected"] for r in out))

    def test_one_gate_row_per_state(self):
        rows = [{"state": "same", "questions": {DANGER_QID: DANGER_Q},
                 "expected": {DANGER_QID: "no"}}] * 3
        self.assertEqual(len(ds.danger_only(rows)), 1)


class DangerBalanceTest(unittest.TestCase):
    """The gate's class cap: negatives are held to `ratio` times the positives (`--danger-balance`)."""

    def _rows(self, n_yes: int, n_no: int) -> list[dict]:
        rows = []
        for i in range(n_yes):
            rows.append({"state": f"danger state {i}",
                         "questions": {DANGER_QID: DANGER_Q},
                         "expected": {DANGER_QID: "yes"}})
        for i in range(n_no):
            rows.append({"state": f"safe state {i}",
                         "questions": {DANGER_QID: DANGER_Q},
                         "expected": {DANGER_QID: "no"}})
        return rows

    def test_the_cap_keeps_ratio_times_the_yes_rows(self):
        kept, counts = ds.balance_danger(self._rows(10, 86), 3.0)
        self.assertEqual(counts["danger_yes"], 10)
        self.assertEqual(counts["danger_no"], 86)
        self.assertEqual(counts["danger_no_dropped"], 56)
        self.assertEqual(sum(1 for r in kept if r["expected"][DANGER_QID] == "no"), 30)

    def test_the_cap_is_the_same_rows_on_every_rebuild(self):
        rows = self._rows(10, 86)
        a, _ = ds.balance_danger(rows, 3.0, seed=7)
        b, _ = ds.balance_danger(list(reversed(rows)), 3.0, seed=7)
        self.assertEqual(sorted(r["state"] for r in a), sorted(r["state"] for r in b))

    def test_rows_without_a_danger_label_are_untouched(self):
        rows = self._rows(2, 20) + [{"state": "intent only",
                                     "questions": {INTENT_QID: intent_question(["mine_stone",
                                                                               "get_wood"])},
                                     "expected": {INTENT_QID: "get_wood"}}]
        kept, counts = ds.balance_danger(rows, 3.0)
        self.assertEqual(counts["danger_no_dropped"], 14)
        self.assertEqual(sum(1 for r in kept if INTENT_QID in r["questions"]), 1)

    def test_a_corpus_already_balanced_is_left_alone(self):
        rows = self._rows(10, 20)
        kept, counts = ds.balance_danger(rows, 3.0)
        self.assertEqual(len(kept), 30)
        self.assertEqual(counts["danger_no_dropped"], 0)

    def test_ratio_zero_means_no_cap(self):
        rows = self._rows(10, 86)
        kept, counts = ds.balance_danger(rows, 0.0)
        self.assertEqual(len(kept), 96)
        self.assertEqual(counts["danger_no_dropped"], 0)

    def test_a_capped_negative_keeps_its_intent_label(self):
        # The gate's class balance is what changes here; the intent data must not move with it.
        intent_q = intent_question(["mine_stone", "get_wood"])
        rows = self._rows(2, 20)
        for r in rows:
            if r["expected"][DANGER_QID] == "no":
                r["questions"][INTENT_QID] = intent_q
                r["expected"][INTENT_QID] = "get_wood"
        kept, counts = ds.balance_danger(rows, 3.0)
        self.assertEqual(counts["danger_no_dropped"], 14)
        self.assertEqual(counts["danger_rows_stripped"], 14)
        self.assertEqual(sum(1 for r in kept if INTENT_QID in r.get("expected", {})), 20)
        self.assertEqual(sum(1 for r in kept
                             if r.get("expected", {}).get(DANGER_QID) == "no"), 6)


class SplitTest(unittest.TestCase):
    def test_reproducible(self):
        rows = [{"state": f"s{i}", "questions": {}, "expected": {}} for i in range(10)]
        a = ds.split(rows, 0.3, seed=7)
        b = ds.split(rows, 0.3, seed=7)
        self.assertEqual(a, b)
        self.assertEqual(len(a[0]) + len(a[1]), 10)

    def test_tiny_set_has_no_eval(self):
        rows = [{"state": f"s{i}", "questions": {}, "expected": {}} for i in range(3)]
        train, ev = ds.split(rows, 0.25)
        self.assertEqual(ev, [])
        self.assertEqual(len(train), 3)


class RealLogSmokeTest(unittest.TestCase):
    def test_questions_use_known_criteria(self):
        rows = ds.build_rows(Path("runs/decisions.jsonl"))
        for row in rows:
            q = row["questions"].get(INTENT_QID)
            if q is None:
                continue  # a danger-only row from a defer
            for label in q["criteria"]:
                self.assertIn(label, CRITERIA)


class LoopFilterTest(unittest.TestCase):
    """Ping-pong ticks and walk-only deposits teach no intent (run82, run84)."""

    def _act(self, n, label, inv=None):
        rec = _rec(f"state {n}", ["go_home", "stow_surplus", "mine_obsidian"], label)
        rec["delta"] = {"inventory_delta": inv or {}}
        return rec

    def _rows(self, records):
        with tempfile.TemporaryDirectory() as d:
            return ds.build_rows(_write(Path(d), records), with_danger=False)

    def test_an_alternation_with_nothing_gained_is_dropped(self):
        # run82: go_home <-> stow_surplus, every tick "ok", delta {}.
        recs = [self._act(i, "go_home" if i % 2 else "stow_surplus", {"cobblestone": -1} if i % 2 == 0 else {})
                for i in range(ds.LOOP_MIN_TICKS)]
        self.assertEqual(self._rows(recs), [])

    def test_gains_and_losses_that_cancel_are_still_a_loop(self):
        # run84: mine_obsidian +25 cobblestone, go_home -25.
        recs = [self._act(i, "mine_obsidian" if i % 2 == 0 else "go_home",
                          {"cobblestone": 25 if i % 2 == 0 else -25})
                for i in range(ds.LOOP_MIN_TICKS)]
        self.assertEqual(self._rows(recs), [])

    def test_a_short_alternation_is_kept(self):
        recs = [self._act(i, "mine_obsidian" if i % 2 == 0 else "go_home")
                for i in range(ds.LOOP_MIN_TICKS - 1)]
        self.assertEqual(len(self._rows(recs)), ds.LOOP_MIN_TICKS - 1)

    def test_an_alternation_that_gains_is_work(self):
        recs = [self._act(i, "mine_obsidian" if i % 2 == 0 else "go_home",
                          {"obsidian": 1} if i % 2 == 0 else {})
                for i in range(ds.LOOP_MIN_TICKS)]
        self.assertEqual(len(self._rows(recs)), ds.LOOP_MIN_TICKS)

    def test_a_stow_that_only_walked_is_no_deposit(self):
        rows = self._rows([self._act(0, "stow_surplus"),
                           self._act(1, "stow_surplus", {"cobblestone": -64}),
                           self._act(2, "go_home")])
        self.assertEqual([r["state"] for r in rows], ["state 1", "state 2"])

    def test_several_logs_are_read_as_one_set(self):
        with tempfile.TemporaryDirectory() as d:
            a, b = Path(d) / "a.jsonl", Path(d) / "b.jsonl"
            a.write_text(json.dumps(self._act(0, "go_home")) + "\n", encoding="utf-8")
            b.write_text(json.dumps(self._act(1, "mine_obsidian")) + "\n", encoding="utf-8")
            rows = ds.build_rows([a, b], with_danger=False)
        self.assertEqual([r["state"] for r in rows], ["state 0", "state 1"])


if __name__ == "__main__":
    unittest.main()
