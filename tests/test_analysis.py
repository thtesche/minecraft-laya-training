"""The analyzer's numbers, checked against a log written by hand.

Every case here is a shape the live logs actually produce: the refusal code in brackets,
a run that walks in place on one label, a death record from the policy stage.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from mlaya import analysis


def action(iteration: int, label: str, *, status="failed", text="", pos=0.0,
           gained=0, health=20.0, food=20.0, progressed=None,
           water=False, swim=None, escalated=False, at=(0, 64, 0), args=None,
           death=None, body_busy=None) -> dict:
    return {
        "ts": 1000 + iteration,
        "stage": "action",
        "iteration": iteration,
        "label": label,
        "tool": "navigate",
        "status": status,
        "text": text,
        "args": args or {},
        "escalated": escalated,
        "progressed": progressed if progressed is not None else (status == "succeeded"),
        "state": {"health": health, "food": food, "position": list(at), "in_water": water,
                  "last_death": death},
        "delta": {
            "pos_delta": pos,
            # The x/z plane the body actually crossed. A tick that only drifts up and back
            # down the same column has a `pos_delta` and no `swim_delta`.
            "swim_delta": pos if swim is None else swim,
            "inventory_delta": {"cobblestone": gained} if gained else {},
        },
        **({"body_busy": body_busy} if body_busy else {}),
    }


def escalation(iteration: int, unresolved: str, plan: dict, chosen: str | None,
               trigger: str | None = None) -> dict:
    """One System 2 call: the label System 1 offered but could not resolve, the model's plan,
    and the label the loop ended up running. `trigger` names which path asked (the newer
    `stall_loop` vs. the original `unresolved_label`); older logs carry no trigger at all."""
    rec = {"ts": 1000 + iteration, "stage": "escalation", "iteration": iteration,
           "label": unresolved, "plan": plan, "chosen": chosen}
    if trigger is not None:
        rec["trigger"] = trigger
    return rec


STALL = [action(i, "leave_nether", text="[NAVIGATION_TARGET_UNSUPPORTED] no path")
         for i in range(7)]
MOVING = [action(i, "explore", status="succeeded", pos=4.0) for i in range(7, 12)]


class TestSummarize(unittest.TestCase):
    def setUp(self):
        self.records = STALL + MOVING + [
            {"stage": "policy", "reason": "death", "iteration": 12, "summary": "died at (-3,72,-9)"},
            {"stage": "policy", "reason": "world_state_restored", "iteration": 13,
             "facts": ["gate_lit", "frame_complete"]},
            {"stage": "defer", "iteration": 14},
        ]
        self.report = analysis.summarize(self.records)

    def test_refusals_count_and_locate(self):
        refusals = self.report["refusals"]
        self.assertEqual(len(refusals), 1)
        self.assertEqual(refusals[0]["code"], "NAVIGATION_TARGET_UNSUPPORTED")
        self.assertEqual(refusals[0]["count"], 7)
        self.assertEqual(refusals[0]["first_iteration"], 0)
        self.assertEqual(refusals[0]["labels"], ["leave_nether"])

    def test_body_busy_ticks_are_counted_and_named(self):
        # run171 it25-47: `leave_nether` answered "No new action started; body owner:
        # hostile_reflex" 23 ticks running while the bot burned to death. The text carries no
        # bracketed code, so this is the only counter that sees it.
        busy = [
            {**action(25 + i, "leave_nether", text="No new action started; body owner: "
                                                     "hostile_reflex.",
                      body_busy="hostile_reflex")}
            for i in range(3)
        ] + [action(28, "leave_nether", text="", status="succeeded")]
        rep = analysis.summarize(busy)
        self.assertEqual(rep["body_busy"]["ticks"], 3)
        self.assertEqual(rep["body_busy"]["longest_streak"], 3)
        self.assertEqual(rep["body_busy"]["labels"], ["leave_nether"])
        self.assertEqual(rep["body_busy"]["owners"], ["hostile_reflex"])
        self.assertEqual(rep["body_busy"]["first_iteration"], 25)
        self.assertIn("Body held by a reflex", analysis.to_markdown(rep))

    def test_stall_window_is_the_whole_ping_pong(self):
        stalls = self.report["stalls"]
        self.assertEqual(len(stalls), 1)
        self.assertEqual(stalls[0]["ticks"], 7)
        self.assertEqual(stalls[0]["start_iteration"], 0)
        self.assertEqual(stalls[0]["end_iteration"], 6)
        self.assertEqual(stalls[0]["codes"], ["NAVIGATION_TARGET_UNSUPPORTED"])

    def test_movement_separates_standing_from_walking(self):
        movement = self.report["movement"]
        self.assertEqual(movement["total_blocks"], 20.0)
        self.assertEqual(movement["still_ticks"], 7)
        self.assertEqual(movement["longest_still_streak"], 7)

    def test_a_tick_that_gains_without_walking_is_not_still(self):
        # run141 spent 8 ticks at the furnace: no step, one iron ingot each. Counting those
        # as standing put still_ratio at 0.84 for a run that was working the whole time.
        report = analysis.summarize([action(i, "smelt_iron", status="succeeded", gained=1)
                                     for i in range(8)])
        self.assertEqual(report["movement"]["still_ticks"], 0)
        self.assertEqual(report["movement"]["still_ratio"], 0.0)
        self.assertEqual(report["stalls"], [])

    def test_deaths_come_from_the_policy_record(self):
        self.assertEqual(self.report["vitals"]["deaths"], 1)
        self.assertEqual(self.report["vitals"]["death_iterations"], [12])

    def test_milestones_are_first_seen_facts(self):
        facts = {m["fact"] for m in self.report["milestones"]}
        self.assertEqual(facts, {"gate_lit", "frame_complete"})

    def test_markdown_carries_the_headline_numbers(self):
        text = analysis.to_markdown(self.report)
        self.assertIn("NAVIGATION_TARGET_UNSUPPORTED", text)
        self.assertIn("it0–it6", text)


class TestWater(unittest.TestCase):
    """How much of a run is spent off the feet, and how much of that swim goes nowhere.

    A body adrift in a flooded pocket travels three blocks straight up and back down on the
    same column every tick (live, run115: 281 rescue walks from (-0.5, 62, 281), `pos_delta`
    3.5 each, never on ground). `pos_delta` calls that movement; the x/z plane says it went
    nowhere, which is the defect the report has to show.
    """

    def setUp(self):
        self.report = analysis.summarize(
            [action(i, "escape_water", status="succeeded", pos=3.5, swim=0.0, water=True)
             for i in range(6)]
            + [action(6, "escape_water", status="succeeded", pos=4.0, swim=4.0, water=True),
               action(7, "mine_coal", status="succeeded", pos=5.0, gained=1)]
        )

    def test_water_ticks_are_counted_and_streaked(self):
        water = self.report["water"]
        self.assertEqual(water["ticks"], 7)
        self.assertEqual(water["ratio"], 0.875)
        self.assertEqual(water["longest_streak"], 7)
        self.assertEqual(water["escape_ticks"], 7)

    def test_adrift_is_a_swim_that_crosses_no_ground(self):
        water = self.report["water"]
        self.assertEqual(water["adrift_ticks"], 6)
        self.assertEqual(water["swim_blocks"], 4.0)

    def test_a_dry_run_reports_no_water(self):
        self.assertEqual(analysis.summarize(MOVING)["water"]["ticks"], 0)

    def test_markdown_names_the_water(self):
        text = analysis.to_markdown(self.report)
        self.assertIn("7 ticks off the feet", text)
        self.assertIn("6 of them adrift", text)


class TestDeathAttribution(unittest.TestCase):
    """Where a death happened and what the server names as its cause.

    The cause string lands two ticks after the policy line (run149: the line between it333
    and it334, `MineAI withered away` first read at it334), and the action record *before*
    the line is the last tick the body still stood where it died: after the line the bot has
    already respawned at the bed, dry, so the tick after says nothing about the water the
    body fell into.
    """

    def test_drowning_is_attributed_to_the_water_the_body_was_in(self):
        records = [
            action(1, "mine_obsidian", status="succeeded", pos=2.0, water=True),
            {"stage": "policy", "reason": "death"},
            action(2, "go_home", status="succeeded", pos=1.0),
            action(3, "go_home", status="succeeded", pos=1.0, death="MineAI drowned"),
        ]
        vitals = analysis.summarize(records)["vitals"]
        self.assertEqual(vitals["deaths"], 1)
        self.assertEqual(vitals["water_deaths"], 1)
        cause = vitals["death_causes"][0]
        self.assertEqual(cause["cause"], "MineAI drowned")
        self.assertTrue(cause["in_water"])
        self.assertTrue(cause["water_death"])

    def test_a_death_on_dry_ground_is_not_a_water_death(self):
        records = [
            action(1, "drop_junk", status="succeeded", pos=1.0, health=0.8),
            {"stage": "policy", "reason": "death"},
            action(2, "drop_junk", status="succeeded", pos=1.0),
            action(3, "get_wood", status="succeeded", pos=1.0, death="MineAI withered away"),
        ]
        vitals = analysis.summarize(records)["vitals"]
        self.assertEqual(vitals["water_deaths"], 0)
        self.assertEqual(vitals["death_causes"][0]["cause"], "MineAI withered away")

    def test_a_drowning_cause_counts_even_when_the_body_has_respawned(self):
        # The footing read can miss: the death line falls between two ticks and the body
        # respawned before the last action record was written. The cause string still stands.
        records = [
            action(1, "explore", status="succeeded", pos=3.0),
            {"stage": "policy", "reason": "death"},
            action(2, "go_home", status="succeeded", pos=1.0, death="MineAI drowned"),
        ]
        vitals = analysis.summarize(records)["vitals"]
        self.assertEqual(vitals["water_deaths"], 1)

    def test_markdown_names_the_cause(self):
        records = [
            action(1, "drop_junk", status="succeeded", pos=1.0, health=0.8),
            {"stage": "policy", "reason": "death"},
            action(2, "get_wood", status="succeeded", pos=1.0, death="MineAI withered away"),
        ]
        text = analysis.to_markdown(analysis.summarize(records))
        self.assertIn("death causes", text)
        self.assertIn("withered away", text)
        self.assertIn("water deaths: 0", text)


class TestLoops(unittest.TestCase):
    """Ticks that walk a long path and end where they began.

    `still_ratio` cannot see a bounce: a bot hopping between two stances moves five blocks every
    tick, which reads as movement. Live, run143 it63-78: `approach_lava` between (-66,8,-67) and
    (-66,7,-73) for 94 ticks while the portal frame still owed ten obsidian.
    """

    A = (-66.5, 8.0, -67.4)
    B = (-66.5, 7.0, -72.9)

    def setUp(self):
        self.report = analysis.summarize(
            [action(i, "approach_lava", status="succeeded", pos=5.6,
                    at=self.A if i % 2 else self.B) for i in range(12)]
            + [action(12, "mine_iron", status="succeeded", pos=6.0, gained=2, at=(10, 64, 10))]
        )

    def test_a_bounce_between_two_stances_is_a_loop(self):
        loops = self.report["loops"]
        self.assertEqual(loops["labels"], 1)
        self.assertEqual(loops["ticks"], 12)
        detail = loops["detail"][0]
        self.assertEqual(detail["label"], "approach_lava")
        self.assertEqual(detail["start_iteration"], 0)
        self.assertEqual(detail["end_iteration"], 11)

    def test_a_walk_that_gets_somewhere_is_not_a_loop(self):
        report = analysis.summarize([action(i, "explore", status="succeeded", pos=6.0,
                                           at=(6 * i, 64, 0)) for i in range(12)])
        self.assertEqual(report["loops"]["labels"], 0)

    def test_a_label_scattered_over_the_run_is_not_one_episode(self):
        # Eight sleep ticks twelve iterations apart hop between two cells, but they are not one
        # bounce: the bot went home, worked elsewhere, came back. The span is what makes an episode.
        report = analysis.summarize([action(i, "sleep", status="succeeded", pos=6.0,
                                           at=self.A if k % 2 else self.B)
                                     for k, i in enumerate(range(0, 100, 12))])
        self.assertEqual(report["loops"]["labels"], 0)

    def test_loops_show_in_the_markdown(self):
        text = analysis.to_markdown(self.report)
        self.assertIn("Loops (12 ticks walking, going nowhere)", text)
        self.assertIn("`approach_lava`", text)

    def test_a_loop_names_the_cells_it_kept_aiming_at(self):
        # The hop is a stance problem, so the report has to say which stances: run145's
        # `approach_lava` bounced between two cells and the log said nothing about either.
        report = analysis.summarize([
            action(i, "approach_lava", status="succeeded", pos=5.6,
                   at=self.A if i % 2 else self.B,
                   args={"x": -66, "y": 8, "z": -72} if i % 2 else {"x": -66, "y": 7, "z": -73})
            for i in range(12)
        ])
        detail = report["loops"]["detail"][0]
        self.assertEqual(detail["targets"], [[-66, 7, -73], [-66, 8, -72]])
        self.assertIn("aimed at 2 cell(s)", analysis.to_markdown(report))

    def test_a_loop_that_ends_shows_in_the_diff(self):
        dry = analysis.summarize([action(i, "mine_iron", status="succeeded", pos=6.0,
                                         gained=1, at=(6 * i, 64, 0)) for i in range(12)])
        diff = analysis.compare(dry, self.report)
        self.assertEqual(diff["deltas"]["loops.ticks"], -12)


class TestSystem2(unittest.TestCase):
    """System 2 calls: the escalation the loop pays when System 1 runs out.

    The tech tree can offer a label whose concrete action cannot be built from the state
    (`resolve` returns None); that is the only path to the generative model, and the run log
    records the call and the action it produced.
    """

    def setUp(self):
        self.report = analysis.summarize([
            escalation(5, "hunt_string", {"action": "hunt_string", "goal": "get string",
                                          "note": "spider nearby"}, "hunt_string"),
            action(5, "hunt_string", status="succeeded", pos=3.0, escalated=True),
            escalation(6, "cook_food", {"error": "missing STRATA_API_KEY"}, None),
            action(6, "explore", status="succeeded", pos=0.0, progressed=False, escalated=True),
        ])

    def test_calls_and_their_outcome_are_counted(self):
        s2 = self.report["system2"]
        self.assertEqual(s2["calls"], 2)
        self.assertEqual(s2["ticks"], 2)
        self.assertEqual(s2["progressed"], 1)
        self.assertEqual(s2["progress_rate"], 0.5)
        self.assertEqual(s2["fallbacks"], 1)
        self.assertEqual(s2["errors"], 1)

    def test_the_trigger_label_and_the_chosen_one_are_listed(self):
        s2 = self.report["system2"]
        self.assertEqual(s2["triggers"], [{"label": "hunt_string", "count": 1},
                                         {"label": "cook_food", "count": 1}])
        self.assertEqual(s2["chosen"][0], {"label": "hunt_string", "count": 1})
        self.assertEqual(s2["calls_detail"][0]["goal"], "get string")

    def test_a_run_that_never_escalates_reports_zero(self):
        self.assertEqual(analysis.summarize(MOVING)["system2"]["calls"], 0)

    def test_the_cache_cost_and_the_plan_ledger_are_measured(self):
        # The escalation conversation is append-only, so a call that prefills its whole prompt cold
        # is the old shape; a later step of a plan already paid for costs no call at all.
        report = analysis.summarize([
            {"ts": 1005, "stage": "escalation", "iteration": 5, "label": "mine_diamond",
             "plan": {"plan": ["drop_junk", "walk_to_drop"], "goal": "shed the pack"},
             "chosen": "drop_junk",
             "telemetry": {"prompt_tokens": 8600, "cached_tokens": 0, "prefill_ms": 24900}},
            action(5, "drop_junk", status="succeeded", pos=1.0, progressed=True, escalated=True),
            {"ts": 1006, "stage": "policy", "reason": "plan_ledger", "iteration": 6,
             "stuck": "mine_diamond", "via": "walk_to_drop", "remaining": []},
            action(6, "walk_to_drop", status="succeeded", pos=4.0, progressed=True),
        ])
        s2 = report["system2"]
        self.assertEqual(s2["median_prefill_ms"], 24900)
        self.assertEqual(s2["cache_hit_ratio"], 0.0)
        self.assertEqual(s2["ledger_steps"], 1)
        self.assertIn("plan step for free", analysis.to_markdown(report))

    def test_markdown_names_the_escalations(self):
        text = analysis.to_markdown(self.report)
        self.assertIn("System 2 escalations (2)", text)
        self.assertIn("`hunt_string` had no action -> `hunt_string`", text)

    def test_quality_rates_measure_the_calls_not_just_count_them(self):
        # One call resolved (hunt_string), one errored out (cook_food): half the calls produced
        # an action, half never reached a plan.
        s2 = self.report["system2"]
        self.assertEqual(s2["resolved"], 1)
        self.assertEqual(s2["resolve_rate"], 0.5)
        self.assertEqual(s2["error_rate"], 0.5)
        self.assertEqual(s2["recurrences"], 0)
        self.assertEqual(s2["recurrence_rate"], 0.0)

    def test_the_same_unresolved_label_coming_back_counts_as_a_recurrence(self):
        report = analysis.summarize([
            escalation(5, "leave_nether", {"action": None}, None),
            escalation(9, "leave_nether", {"action": None}, None),
            escalation(11, "leave_nether", {"plan": ["dig_down"], "action": "dig_down"}, "dig_down"),
        ])
        s2 = report["system2"]
        # Three calls on the same label: the second and third are recurrences of the first.
        self.assertEqual(s2["calls"], 3)
        self.assertEqual(s2["recurrences"], 2)
        self.assertEqual(s2["recurrence_rate"], round(2 / 3, 3))

    def test_the_trigger_kind_is_broken_out(self):
        report = analysis.summarize([
            escalation(5, "explore", {"plan": ["mine_stone"], "action": "mine_stone"},
                       "mine_stone", trigger="stall_loop"),
            escalation(6, "cook_food", {"action": None}, None),
        ])
        # A call with no trigger field (an older log line) folds into `unresolved_label`.
        self.assertEqual(report["system2"]["by_trigger"],
                         [{"kind": "stall_loop", "count": 1},
                          {"kind": "unresolved_label", "count": 1}])
        text = analysis.to_markdown(report)
        self.assertIn("by trigger:", text)


class TestEnd(unittest.TestCase):
    """How the report says a run ended, read from the run's own log line."""

    def test_a_run_cut_short_names_the_failure(self):
        # Live, run145: the world container died mid-run and the end line was an error JSON,
        # so the headline said "stop: unknown" and nothing said why.
        log = Path(tempfile.mkdtemp()) / "run145.log"
        log.write_text('{"error": "perception_blind", "detail": "view_status answered without '
                       'a position; the Minecraft connection is gone"}\n', encoding="utf-8")
        report = analysis.summarize([action(i, "explore", status="succeeded", pos=6.0)
                                     for i in range(6)], log)
        text = analysis.to_markdown(report)
        self.assertIn("stop: **perception_blind**", text)
        self.assertIn("the run stopped reading the world", text)

    def test_a_finished_run_still_names_its_stop(self):
        log = Path(tempfile.mkdtemp()) / "run143.log"
        log.write_text('{"iterations": 200, "stop": "limit", "note": "goal reached"}\n',
                       encoding="utf-8")
        report = analysis.summarize([action(i, "explore", status="succeeded", pos=6.0)
                                     for i in range(6)], log)
        text = analysis.to_markdown(report)
        self.assertIn("stop: **limit**", text)
        self.assertNotIn("stopped reading the world", text)

    def test_the_diff_names_the_baseline_it_used(self):
        diff = analysis.compare(analysis.summarize(MOVING), analysis.summarize(STALL))
        diff["baseline_log"] = "/x/runs/history/decisions-run143.jsonl"
        text = analysis.to_markdown(analysis.summarize(MOVING), diff)
        self.assertIn("Against the baseline (decisions-run143.jsonl)", text)


class TestMilestones(unittest.TestCase):
    """The chain, read out of the tick's own `progress` block.

    Live: run143 and run145 both reported no Milestones section at all. Only a restored world
    writes `facts`, so the goal metric - how many ticks the chain took - was never measured.
    """

    def _tick(self, iteration: int, **facts) -> dict:
        record = action(iteration, "explore", status="succeeded", pos=6.0,
                       at=(6 * iteration, 64, 0))
        record["state"]["progress"] = facts
        return record

    def test_a_fact_is_milestoned_at_the_tick_it_first_turns_true(self):
        report = analysis.summarize([
            self._tick(0, nether_entered=False, gate_lit=False),
            self._tick(1, nether_entered=True, gate_lit=True),
            self._tick(2, nether_entered=True, gate_lit=True, stronghold_estimated=True),
        ])
        facts = {m["fact"]: m["iteration"] for m in report["milestones"]}
        self.assertEqual(facts["gate_lit"], 2)
        self.assertEqual(facts["stronghold_estimated"], 3)
        self.assertEqual(report["goal"]["ticks_to_stronghold"], 3)
        self.assertFalse(report["goal"]["chain_closed"])
        self.assertEqual(report["goal"]["missing"],
                         ["bed_at_base", "frame_complete", "powder_banked", "end_portal_active"])

    def test_a_closed_chain_is_called_closed(self):
        report = analysis.summarize([self._tick(i, **{f: True for f in analysis.CHAIN_FACTS})
                                     for i in range(5)])
        self.assertTrue(report["goal"]["chain_closed"])
        self.assertEqual(report["goal"]["missing"], [])
        text = analysis.to_markdown(report)
        self.assertIn("Milestones", text)
        self.assertIn("chain closed: True", text)

    def test_the_chain_cost_shows_in_the_diff(self):
        # The same milestone reached thirty ticks earlier is a better run, and the diff has to
        # say so in ticks rather than leaving "chain closed: True" as the whole story.
        baseline = analysis.summarize([self._tick(i, stronghold_estimated=i >= 39)
                                       for i in range(50)])
        current = analysis.summarize([self._tick(i, stronghold_estimated=i >= 9)
                                      for i in range(20)])
        diff = analysis.compare(current, baseline)
        self.assertEqual(diff["deltas"]["goal.ticks_to_stronghold"], -30)


class TestCompare(unittest.TestCase):
    def test_diff_against_a_baseline(self):
        baseline = analysis.summarize(
            STALL + [action(i, "wait", status="succeeded") for i in range(7, 17)]
        )
        current = analysis.summarize(STALL + MOVING)
        diff = analysis.compare(current, baseline)
        # The baseline never moved at all (7 stuck ticks plus 10 waits); the current run
        # covers 20 blocks in 12 ticks, so the per-tick movement gains its full 1.67.
        self.assertEqual(diff["deltas"]["movement.blocks_per_tick"], 1.67)
        self.assertEqual(diff["deltas"]["waits.wait_ticks"], -10)
        self.assertEqual(diff["worse_refusals"], [])

    def test_water_gains_and_losses_show_in_the_diff(self):
        # A run that gets out of the water is a better run, and the diff has to say so.
        baseline = analysis.summarize([action(i, "escape_water", status="succeeded", pos=3.5,
                                             swim=0.0, water=True) for i in range(10)])
        current = analysis.summarize([action(i, "mine_iron", status="succeeded", pos=4.0,
                                            gained=1) for i in range(10)])
        diff = analysis.compare(current, baseline)
        self.assertEqual(diff["deltas"]["water.ratio"], -1.0)
        self.assertEqual(diff["deltas"]["water.adrift_ticks"], -10)


def verdict(iteration: int, label: str, *, agree=True, risk=None, note="", gear=None,
            reasoned=False, cached=1000, prompt=1200, latency=5.0, phase="diamond_kit",
            progressed=True) -> dict:
    """One observer verdict, shaped like a line of `runs/observer.jsonl`."""
    return {
        "ts": 1000 + iteration,
        "iteration": iteration,
        "phase": phase,
        "event": None,
        "reasoned": reasoned,
        "laya_label": label,
        "progressed": progressed,
        "gear": gear,
        "verdict": {"phase": phase, "agree": agree, "risk": risk, "note": note},
        "telemetry": {"prompt_tokens": prompt, "cached_tokens": cached,
                      "fresh_tokens": prompt - cached, "completion_tokens": 100,
                      "latency_s": latency, "reasoned": reasoned},
    }


class TestObserverJoin(unittest.TestCase):
    def test_no_observer_log_leaves_the_section_out(self):
        report = analysis.summarize(MOVING)
        self.assertIsNone(report["observer"])
        self.assertNotIn("## Observer", analysis.to_markdown(report))

    def test_cache_reuse_counts_cold_ticks_apart(self):
        # The first verdict of a run caches nothing; the rest reuse the warm prefix. The hit rate
        # is the share of the whole run's prompt tokens that came back, not a per-tick average.
        obs = [verdict(0, "get_wood", cached=0, prompt=1000, reasoned=True),
               verdict(1, "craft_pickaxe", cached=900, prompt=1100),
               verdict(2, "mine_iron", cached=950, prompt=1150)]
        cache = analysis.join_observer(MOVING, obs)["cache"]
        self.assertEqual(cache["cold_ticks"], 1)
        self.assertEqual(cache["cached_tokens"], 1850)
        self.assertEqual(cache["hit_rate"], round(1850 / 3250, 3))

    def test_latency_splits_reasoned_from_routine(self):
        obs = [verdict(0, "a", reasoned=True, latency=10.0),
               verdict(1, "b", latency=2.0),
               verdict(2, "c", latency=4.0)]
        lat = analysis.join_observer(MOVING, obs)["latency"]
        self.assertEqual(lat["reasoned_mean_s"], 10.0)
        self.assertEqual(lat["routine_mean_s"], 3.0)
        self.assertEqual(lat["max_s"], 10.0)

    def test_a_disagreement_is_joined_to_the_tick_it_judged(self):
        # The observer logs its judgment; the decision log holds the outcome. The join pairs them
        # so a disagreement carries the refusal code the action actually hit.
        records = [action(5, "surface_up", status="failed",
                          text="[NAVIGATION_STOPPED] no path", progressed=False)]
        obs = [verdict(5, "surface_up", agree=False, risk="failed action",
                       note="Surfacing is needed", progressed=False)]
        joined = analysis.join_observer(records, obs)
        agr = joined["agreement"]
        self.assertEqual(agr["disagree"], 1)
        self.assertEqual(agr["disagree_rate"], 1.0)
        detail = agr["detail"][0]
        self.assertEqual(detail["code"], "NAVIGATION_STOPPED")
        self.assertFalse(detail["progressed"])
        self.assertEqual(detail["risk"], "failed action")

    def test_a_named_loop_is_borne_out_only_when_the_tick_made_no_progress(self):
        # A loop the judge named on a tick that did not progress is a call the loop bears out; the
        # same risk on a tick that advanced the world is a likely false flag and is not counted.
        records = [action(1, "mine_obsidian", status="succeeded", progressed=False),
                   action(2, "cook_food", status="succeeded", progressed=True)]
        obs = [verdict(1, "mine_obsidian", agree=False, risk="loop: no progress", progressed=False),
               verdict(2, "cook_food", agree=False, risk="loop: cook repeats", progressed=True)]
        stalls = analysis.join_observer(records, obs)["stalls"]
        self.assertEqual(stalls["flagged"], 2)
        self.assertEqual(stalls["borne_out"], 1)
        self.assertEqual(stalls["labels"], ["cook_food", "mine_obsidian"])

    def test_gear_visibility_separates_a_seeing_judge_from_a_blind_one(self):
        blind = [verdict(i, "x", gear=None) for i in range(4)]
        self.assertEqual(analysis.join_observer(MOVING, blind)["gear"]["ratio"], 0.0)
        seeing = [verdict(i, "x", gear={"tools": {"pickaxe": "diamond 90%"}}) for i in range(4)]
        g = analysis.join_observer(MOVING, seeing)["gear"]
        self.assertEqual(g["shown"], 4)
        self.assertEqual(g["ratio"], 1.0)

    def test_overrides_pulled_are_counted_apart_from_verdicts(self):
        # A verdict that only names a better label changes nothing; the tick that ran it carries
        # `observer_forced`. The `observer_better` policy line has no outcome of its own, so
        # counting it alone reads as "0 pulled, 0 progressed" (live, run268: 10 pulled, 10
        # progressed).
        records = [action(1, "mine_obsidian", status="succeeded"),
                   action(2, "craft_shield", status="succeeded")]
        records[1]["observer_forced"] = "craft_shield"
        obs = [verdict(1, "mine_obsidian", agree=False, note="Mine obsidian"),
               verdict(2, "craft_shield", agree=False, note="Shield first")]
        ovr = analysis.join_observer(records, obs)["overrides"]
        self.assertEqual(ovr["pulled"], 1)
        self.assertEqual(ovr["progressed"], 1)
        self.assertEqual(ovr["labels"], ["craft_shield"])

    def test_an_observer_that_never_steers_is_named_as_such(self):
        report = analysis.summarize(MOVING, None, [verdict(0, "get_wood")])
        self.assertEqual(report["observer"]["overrides"]["pulled"], 0)
        self.assertIn("never steered", analysis.to_markdown(report))

    def test_the_section_reaches_the_markdown(self):
        obs = [verdict(0, "get_wood", cached=0, prompt=1000),
               verdict(1, "hunt_food", agree=False, risk="side quest",
                       note="not kit work", gear={"offhand": "shield"})]
        report = analysis.summarize(MOVING, None, obs)
        text = analysis.to_markdown(report)
        self.assertIn("## Observer", text)
        self.assertIn("gear visibility", text)
        self.assertIn("side quest", text)


def _tick(iteration: int, label: str, *, stage="action", gate=None, note="",
          health_delta=0.0) -> dict:
    """One decided tick, in the shape the log writes: `answers` plus the gate's note."""
    row = {"ts": 1000 + iteration, "stage": stage, "iteration": iteration, "label": label,
           "state": {"health": 20.0, "food": 20.0}, "delta": {"health_delta": health_delta}}
    if gate is not None:
        row["answers"] = {"in_danger": gate}
    if note:
        row["note"] = note
    return row


class TestDangerGate(unittest.TestCase):
    """The gate is a defer switch, so it is measured by what its `yes` values cost."""

    def test_a_model_yes_and_a_computed_yes_are_both_counted(self):
        records = [_tick(0, "mine_stone", gate="yes", note=analysis.DANGER_DEFER_NOTE,
                         stage="defer"),
                   _tick(1, "mine_stone", gate={"choice": "no", "computed": True}),
                   _tick(2, "mine_stone", gate={"choice": "yes", "computed": True},
                         note=analysis.DANGER_DEFER_NOTE, stage="defer")]
        d = analysis._danger(records)
        self.assertEqual((d["yes_ticks"], d["defer_ticks"], d["answered"]), (2, 2, 3))
        self.assertEqual(d["source"], "code")

    def test_a_run_whose_gate_never_computed_reads_as_model(self):
        d = analysis._danger([_tick(0, "get_wood", gate="no")])
        self.assertEqual(d["source"], "model")

    def test_the_band_release_is_counted_against_the_yes_values(self):
        # The floor said danger, the band gave the tick back: a yes that cost nothing.
        records = [_tick(0, "mine_stone", gate={"choice": "yes", "computed": True},
                         note=analysis.DANGER_BAND_NOTE),
                   _tick(1, "mine_stone", gate={"choice": "yes", "computed": True},
                         note=analysis.DANGER_DEFER_NOTE, stage="defer")]
        d = analysis._danger(records)
        self.assertEqual((d["yes_ticks"], d["band_released"], d["band_ratio"]), (2, 1, 0.5))

    def test_a_defer_streak_is_the_freeze_signature(self):
        records = [_tick(i, "hunt_blaze", gate="yes", note=analysis.DANGER_DEFER_NOTE,
                         stage="defer") for i in range(4)]
        records.append(_tick(4, "mine_stone", gate="no"))
        self.assertEqual(analysis._danger(records)["longest_defer_streak"], 4)

    def test_damage_on_a_tick_the_gate_called_safe_is_a_miss(self):
        records = [_tick(0, "explore", gate="no", health_delta=-3.0),
                   _tick(1, "explore", gate="yes", health_delta=-9.0)]
        d = analysis._danger(records)
        self.assertEqual((d["missed_ticks"], d["missed_damage"]), (1, 3.0))
        self.assertEqual(d["worst_miss"]["health"], 3.0)

    def test_an_undecided_tick_is_not_a_no(self):
        # A policy record answers nothing; counting it as a `no` would invent gate negatives.
        d = analysis._danger([{"ts": 1, "stage": "policy", "reason": "death"},
                              _tick(0, "get_wood", gate=None)])
        self.assertEqual((d["answered"], d["ticks"]), (0, 1))

    def test_the_section_reaches_the_markdown_and_the_diff(self):
        records = [_tick(0, "explore", gate={"choice": "no", "computed": True},
                         health_delta=-2.0),
                   _tick(1, "hunt_blaze", gate={"choice": "yes", "computed": True},
                         note=analysis.DANGER_DEFER_NOTE, stage="defer")]
        report = analysis.summarize(records)
        text = analysis.to_markdown(report)
        self.assertIn("## Danger gate", text)
        self.assertIn("damage on ticks the gate called safe: 2.0 HP", text)
        diff = analysis.compare(report, analysis.summarize(records))
        self.assertIn("danger.yes_ratio", diff["deltas"])


if __name__ == "__main__":
    unittest.main()
