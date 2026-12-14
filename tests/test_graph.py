"""Failure recovery: an action blocked by the bot's surroundings is unblocked instead of
being retried in place.

Live-validated in the iron chain: after mining ore the bot sat in a 1x1 shaft and
`craft_furnace` answered `[WORKSTATION_PLACEMENT_FAILED] crafting_table: no_cell` on every
tick, so the run never reached the furnace. The fix is a code-level unlock: when the same
label that just failed this way comes up again, dig a small pocket where the bot stands so
the workstation fits (`make_room`), and only on a second try walk to open ground.
The armour run found the same class of block for `sleep`: `[BED_PLACEMENT_FAILED] ... no ...
flat ground` in that shaft, so the stub list now covers both codes.
"""
from __future__ import annotations

import json
from types import SimpleNamespace
import math
import unittest
from unittest import mock

from mlaya import graph, perception, progress
from mlaya.actions import (Action, candidates, nether_expedition_complete, resolve,
                          tech_tree_complete, LAVA_POOL_RETIRE_AFTER, LAVA_POOL_RETIRE_TICKS,
                          STRONGHOLD_FRAME_RELOCATE_MAX)
from mlaya.brain import Decision
from mlaya.config import Settings
from mlaya.graph import (Agent, BODY_BUSY_STOP, BODY_HELD_LIVE_STOP, BODY_HELD_STOP, BOXED_REPEATS, BOUNCE_WINDOW, BOUNCE_LABELS,
                         DIG_OUT_MAX_TRIES, DIG_OUT_NOOP_RELEASE, DEAD_END_REFUSALS, DEAD_END_STANDSTILL, HOME_ANCHOR_TICKS,
                         LAVA_WALK_COOLDOWN, PLAN_LEDGER_TICKS, RECOVER_UNREACHABLE_REPEATS, shut_in, IDLE_REPEATS, IDLE_ESCALATE_REPEATS, PASS_TIME_LABELS,
                         ORBIT_WINDOW, PORTAL_INTENT_TICKS, STALL_ESCALATE_REPEATS, STUCK_COOLDOWN, STUCK_REPEATS,
                         WANDER_RATIO, WANDER_REPEATS, WANDER_WALK,
                         blocked_by_surroundings, unblock_action)
from mlaya.perception import BlockHit, GameState


def gs(**kw) -> GameState:
    g = GameState()
    g.inventory = kw.pop("inventory", {})
    g.tools = kw.pop("tools", {})
    for k, v in kw.items():
        setattr(g, k, v)
    return g


def _ground() -> dict:
    return {"grass_block": [
        BlockHit(query="grass_block", name="grass_block", x=-268, y=95, z=-56,
                 distance=13.4, above="air", below="dirt")]}


class BlockedBySurroundingsTest(unittest.TestCase):
    def test_detects_workstation_placement_failure(self) -> None:
        self.assertTrue(blocked_by_surroundings(
            "[WORKSTATION_PLACEMENT_FAILED] crafting_table: no_cell."))

    def test_detects_bed_placement_failure(self) -> None:
        # Live, armour run: in the same 1x1 shaft `sleep` answered
        # "[BED_PLACEMENT_FAILED] No nearby supported 2-block flat ground found to place a bed."
        self.assertTrue(blocked_by_surroundings(
            "[BED_PLACEMENT_FAILED] No nearby supported 2-block flat ground found to place a bed."))

    def test_ignores_other_failures_and_empty(self) -> None:
        self.assertFalse(blocked_by_surroundings("[HUNT_TARGET_NOT_LOADED] sheep"))
        self.assertFalse(blocked_by_surroundings(""))
        self.assertFalse(blocked_by_surroundings(None))

    def test_detects_a_pathfinder_that_cannot_move(self) -> None:
        # Live, run10: boxed in a 1-wide flooded shaft, the body did not move on any route the
        # pathfinder re-issued, so `navigate`, `collect_block` and `build_structure` all answered
        # this. Treating it as a surroundings block lets the unblock ladder fire instead of the
        # forced `escape_water` rescue spinning on it forever.
        self.assertTrue(blocked_by_surroundings(
            "[NAVIGATION_STOPPED] Pathfinder stopped: repeated_movement_failure: "
            "Server confirmation deadline elapsed."))

    def test_detects_gather_with_no_reachable_target(self) -> None:
        # Live, run12: the bot stood among 56 trees and answered `get_wood` with this every tick
        # (liquid isolation refused every block). The unblock ladder digs a pocket and then walks
        # to open ground, which is the change such a refusal needs.
        self.assertTrue(blocked_by_surroundings(
            "[NO_REACHABLE_MATCHING_TARGETS] Every loaded logs block was found but none could be "
            "reached. Last routing stop: liquid isolation needs a permitted building block or an "
            "empty bucket"))


class WaterTicksTest(unittest.TestCase):
    """The loop counts the decisions the bot spends off its feet in water (`Agent._inject`).

    `escape_water` owns the tick only from `WATER_RESCUE_AFTER` on, so the counter has to rise
    while the bot floats and fall the moment it has ground again (live, run15: the goal crossed a
    flooded flat and the rescue, which owned the tick on sight, walked it straight back).
    """

    def _agent(self) -> Agent:
        agent = Agent.__new__(Agent)  # bypass __init__: no Laya, no MCP session
        agent._slept_at_stronghold = False
        agent._end_entered = False
        agent._dragon_slain = False
        agent._powder_stowed = False
        agent._end_portal_cell = None
        agent.bed_pos = None
        agent._raised = []
        agent._pearl_wave_trips = 0
        agent._nether_landmarks = []
        agent.base = None
        agent.surface = None
        agent.chest_pos = None
        agent._extra_chests = []
        agent._chests_full = set()
        agent._overflow_no_support = set()
        agent._placement_refused = set()
        agent._banked_stores = ()
        agent.banked = {}
        agent.furnace_pos = None
        agent.smoker_pos = None
        agent.build_site = None
        agent._base_adopted = False
        agent._pour_skip = set()
        agent._stance_skip = set()
        agent._rescue_skip = set()
        agent._stuck_code = {}
        agent._stuck_reps = {}
        agent._stuck_off = {}
        agent._bed_base = None
        agent._bed_base_scanned = None
        agent._recover_written_off = set()
        agent._recover_unreachable = (None, 0)
        agent._boxed = (None, 0)
        agent._dig_out_tries = 0
        agent._drop_hole_blocked = False
        agent._drop_hole_cell = None
        agent._drop_junk_cell = None
        agent._drop_junk_items = {}
        agent._drop_undone = 0
        agent._drop_open_pending = False
        agent._defer_quiet = 0
        agent._drop_pos = None
        agent._held_ticks = 0
        agent._drop_heading = None
        agent._heading = None
        agent._chest_blocked = False
        agent._furnace_blocked = False
        agent._furnace_contents = {}
        agent._furnace_occupied = False
        agent._blocked_cell = None
        agent._chest_above = None
        agent._chest_above_name = None
        agent._portal_blocked = []
        agent._frame_complete = False
        agent._refused_frame = set()
        agent._frame_names = {}
        agent._enter_intent_ticks = 0
        agent._nether_entered = False
        agent._nether_travel = 0.0
        agent._nether_last_pos = None
        agent._nether_ticks = 0
        agent._nether_arrival = None
        agent._last_dimension = None
        agent._nether_gate = None
        agent._gate_read = False
        agent._gate_scanned = None
        agent._nether_ticks = 0
        agent._powder_stowed = False
        agent._barter_attempts = 0
        agent._end_portal_active = False
        agent._stronghold_estimated = False
        agent._stronghold_frame = None
        agent._frame_relocates = 0
        agent._powder_exhausted = False
        agent._powder_cells = []
        agent._powder_bank = 0
        agent._frame_eyes = 0
        agent._explore_stalls = 0
        agent._portal_lit = False
        agent._water_ticks = 0
        agent._defer_quiet = 0
        return agent

    def test_counts_the_decisions_off_the_feet(self) -> None:
        agent = self._agent()
        g = gs(in_water=True, on_ground=False)
        for expected in (1, 2, 3):
            agent._inject(g)
            self.assertEqual(g.water_ticks, expected)

    def test_ground_underwater_and_dry_land_both_reset_it(self) -> None:
        agent = self._agent()
        g = gs(in_water=True, on_ground=False)
        agent._inject(g)
        self.assertEqual(g.water_ticks, 1)
        for back in (gs(in_water=True, on_ground=True), gs(in_water=False, on_ground=True),
                     gs(in_water=False, on_ground=False)):
            agent._inject(back)
            self.assertEqual(back.water_ticks, 0)
        agent._inject(g)
        self.assertEqual(g.water_ticks, 1)  # and it starts again from one


class UnblockActionTest(unittest.TestCase):
    def test_first_attempt_digs_a_pocket_in_place(self) -> None:
        a = unblock_action(gs(pos=(-277.5, 87.0, -51.6)))
        self.assertEqual(a.tool, "build_structure")
        cells = a.args["blocks"]
        self.assertEqual(len(cells), 4)
        self.assertTrue(all(c["block_name"] == "air" for c in cells))
        self.assertEqual({(c["x"], c["y"], c["z"]) for c in cells},
                         {(-277, 87, -52), (-279, 87, -52),
                          (-278, 87, -51), (-278, 87, -53)})

    def test_second_attempt_falls_back_to_open_ground(self) -> None:
        a = unblock_action(gs(pos=(-277.5, 87.0, -51.6), resources=_ground()), attempt=1)
        self.assertEqual(a.tool, "navigate")
        self.assertEqual((a.args["x"], a.args["y"], a.args["z"]), (-268, 95, -56))
        self.assertTrue(a.args["dig"] and a.args["scaffold"])

    def test_none_without_pos_or_ground(self) -> None:
        self.assertIsNone(unblock_action(gs()))                       # no pos: no pocket
        self.assertIsNone(unblock_action(gs(pos=(0.0, 60.0, 0.0)), attempt=1))

    def test_a_floating_body_swims_instead_of_digging(self) -> None:
        # Live run115 it527 and run116 it0: `make_room`'s `build_structure` hung the runtime event
        # loop in the water pocket at (-0.5,62,281) -- `build_structure` the only operation still
        # active at both `[RUNTIME_UNRESPONSIVE]` incidents. A body that is not standing gets the
        # rescue, not a dug pocket, whether it is treading water or adrift above it.
        for water in (True, False):
            a = unblock_action(gs(pos=(-0.5, 62.4, 281.5), in_water=water, on_ground=False,
                                  resources={"stone": [BlockHit("stone", "stone", 4, 62, 281, 4.5,
                                                                above="air", below="stone")]}))
            self.assertEqual(a.label, "escape_water")
            self.assertEqual(a.tool, "navigate")
            self.assertEqual((a.args["x"], a.args["y"], a.args["z"]), (4, 63, 281))


class GuardUnblockTest(unittest.IsolatedAsyncioTestCase):
    class _Log:
        def __init__(self) -> None:
            self.records: list = []

        def append(self, rec) -> None:
            self.records.append(rec)

    def _agent(self) -> Agent:
        agent = Agent.__new__(Agent)  # bypass __init__: no Laya, no MCP session
        agent._slept_at_stronghold = False
        agent._end_entered = False
        agent._dragon_slain = False
        agent._powder_stowed = False
        agent._end_portal_cell = None
        agent.bed_pos = None
        agent._raised = []
        agent._pearl_wave_trips = 0
        agent._nether_landmarks = []
        agent.log = self._Log()
        agent._blocked_label = None
        agent._blocked_kind = "surroundings"
        agent._stow_blocked = False
        agent._unblock_attempts = 0
        agent._unblock_done = False
        agent._blocked_cell = None
        agent._placement_refused = set()
        agent._chest_above = None
        agent._chest_above_name = None
        agent._pour_skip = set()
        agent._stance_skip = set()
        agent._rescue_skip = set()
        agent._stuck_code = {}
        agent._stuck_reps = {}
        agent._stuck_off = {}
        agent._bed_base = None
        agent._bed_base_scanned = None
        agent._recover_written_off = set()
        agent._recover_unreachable = (None, 0)
        agent._boxed = (None, 0)
        agent._dig_out_tries = 0
        agent._drop_hole_blocked = False
        agent._drop_hole_cell = None
        agent._drop_junk_cell = None
        agent._drop_junk_items = {}
        agent._drop_undone = 0
        agent._drop_open_pending = False
        agent._defer_quiet = 0
        agent._drop_pos = None
        agent._held_ticks = 0
        agent._drop_heading = None
        agent._heading = None
        agent.settings = Settings()
        return agent

    async def test_first_block_digs_a_pocket(self) -> None:
        agent = self._agent()
        agent._blocked_label = "craft_furnace"
        state = {"before": gs(pos=(-277.5, 87.0, -51.6)),
                 "decision": Decision("craft_furnace")}
        out = await agent._guard(state)
        self.assertEqual(out["action"].tool, "build_structure")
        self.assertEqual(agent._unblock_attempts, 1)
        # The label is kept: it is only cleared once craft_furnace itself succeeds, otherwise
        # the stage-2 `explore` escape below is never reached.
        self.assertEqual(agent._blocked_label, "craft_furnace")
        self.assertEqual(agent.log.records[-1]["reason"], "unblock_surroundings")
        self.assertEqual(agent.log.records[-1]["via"], "make_room")

    async def test_second_block_falls_back_to_navigate(self) -> None:
        agent = self._agent()
        agent._blocked_label = "craft_furnace"
        agent._unblock_attempts = 1
        state = {"before": gs(pos=(-277.5, 87.0, -51.6), resources=_ground()),
                 "decision": Decision("craft_furnace")}
        out = await agent._guard(state)
        self.assertEqual(out["action"].tool, "navigate")
        self.assertEqual(agent.log.records[-1]["via"], "explore")

    async def test_the_label_gets_its_retry_after_the_pocket(self) -> None:
        # Regression, live from-zero run: `smelt_iron` on grass answered
        # `[WORKSTATION_PLACEMENT_FAILED] furnace: no_cell`; the guard then intercepted every
        # retry with `explore`, so the furnace never got to use the pocket `make_room` had just
        # dug and the label stayed blocked for the rest of the run.
        agent = self._agent()
        agent._blocked_label = "craft_furnace"
        first = await agent._guard({"before": gs(pos=(-277.5, 87.0, -51.6)),
                                    "decision": Decision("craft_furnace")})
        self.assertEqual(first["action"].tool, "build_structure")  # make_room
        self.assertTrue(agent._unblock_done)
        # The very next tick the label itself runs, not another unblock step.
        second = await agent._guard({"before": gs(inventory={"crafting_table": 1, "cobblestone": 8}),
                                     "decision": Decision("craft_furnace")})
        self.assertEqual(second["action"].tool, "craft_item")
        self.assertFalse(agent._unblock_done)

    async def test_a_failed_retry_reaches_the_explore_rung(self) -> None:
        agent = self._agent()
        agent._blocked_label = "craft_furnace"
        agent._unblock_attempts = 1
        agent._unblock_done = True  # the pocket ran; the label is retrying
        agent._note_block("craft_furnace", False, "[WORKSTATION_PLACEMENT_FAILED] furnace: no_cell")
        self.assertEqual(agent._blocked_label, "craft_furnace")
        self.assertEqual(agent._unblock_attempts, 1)
        self.assertFalse(agent._unblock_done)
        out = await agent._guard({"before": gs(pos=(-277.5, 87.0, -51.6), resources=_ground()),
                                  "decision": Decision("craft_furnace")})
        self.assertEqual(out["action"].tool, "navigate")
        self.assertEqual(agent.log.records[-1]["via"], "explore")

    async def test_keeps_label_when_not_blocked(self) -> None:
        agent = self._agent()
        state = {"before": gs(inventory={"crafting_table": 1, "cobblestone": 8}),
                 "decision": Decision("craft_furnace")}
        out = await agent._guard(state)
        self.assertEqual(out["action"].tool, "craft_item")

    async def test_a_deferral_with_nothing_blocked_stays_a_deferral(self) -> None:
        # A deferral carries `action_label = None`; `None == None` used to inject `make_room`
        # (live, from-zero run it5) instead of leaving the tick to the survival policy.
        agent = self._agent()
        out = await agent._guard({"before": gs(pos=(-277.5, 87.0, -51.6), resources=_ground()),
                                  "decision": Decision(None, deferred=True)})
        self.assertEqual(out, {"action": None, "deferred": True, "note": ""})

    def test_a_successful_unblock_keeps_the_label_and_the_count(self) -> None:
        # Regression: the shield run's sleep/make_room loop. Clearing the label when the
        # *unblock* succeeds reset the count each time, so the stage-2 explore was unreachable.
        agent = self._agent()
        agent._blocked_label = "sleep"
        agent._unblock_attempts = 1
        agent._note_block("make_room", True, "")
        self.assertEqual(agent._blocked_label, "sleep")
        self.assertEqual(agent._unblock_attempts, 1)

    def test_the_blocked_label_clears_only_when_it_succeeds(self) -> None:
        agent = self._agent()
        agent._blocked_label = "sleep"
        agent._unblock_attempts = 2
        agent._note_block("sleep", False, "[BED_PLACEMENT_FAILED] no flat ground")
        self.assertEqual(agent._blocked_label, "sleep")
        self.assertEqual(agent._unblock_attempts, 2)
        agent._note_block("sleep", True, "")
        self.assertIsNone(agent._blocked_label)
        self.assertEqual(agent._unblock_attempts, 0)

    def test_a_new_block_starts_a_fresh_sequence(self) -> None:
        agent = self._agent()
        agent._note_block("craft_furnace", False, "[WORKSTATION_PLACEMENT_FAILED] no_cell")
        self.assertEqual(agent._blocked_label, "craft_furnace")
        self.assertEqual(agent._unblock_attempts, 0)
        # An unrelated failure is not a surroundings block and must not clear a live one.
        agent._note_block("mine_stone", False, "[HUNT_TARGET_NOT_LOADED] sheep")
        self.assertEqual(agent._blocked_label, "craft_furnace")

    def test_a_full_pack_is_an_inventory_block(self) -> None:
        agent = self._agent()
        agent._note_block("mine_coal", False, "[INVENTORY_FULL] no space for coal_ore.")
        self.assertEqual(agent._blocked_label, "mine_coal")
        self.assertEqual(agent._blocked_kind, "inventory")

    def test_a_craft_aborted_for_want_of_room_is_an_inventory_block(self) -> None:
        # run277 it1-4: the host aborts a craft mid-batch with "needs inventory room to store 1
        # crafting_table". Same cause as [INVENTORY_FULL], different words - and unseen, the guard
        # never injected the relief and four crafts failed in a row with the pack pinned at 36/36.
        agent = self._agent()
        agent._note_block("craft_pickaxe", False,
                          "[CRAFT_EXECUTION_FAILED] Mineflayer stopped while executing the selected "
                          "recipe batch: This crafting execution needs inventory room to store 1 "
                          "crafting_table before the next recipe application.")
        self.assertEqual(agent._blocked_label, "craft_pickaxe")
        self.assertEqual(agent._blocked_kind, "inventory")

    def test_a_craft_that_failed_for_other_reasons_is_not_an_inventory_block(self) -> None:
        agent = self._agent()
        agent._note_block("craft_pickaxe", False,
                          "[CRAFT_EXECUTION_FAILED] Mineflayer stopped while executing the selected "
                          "recipe batch: missing materials.")
        self.assertIsNone(agent._blocked_label)

    async def test_inventory_block_stows_at_the_base_chest(self) -> None:
        agent = self._agent()
        agent._blocked_label = "mine_coal"
        agent._blocked_kind = "inventory"
        g = gs(pos=(-197.5, -46.0, -98.5), inventory={"tuff": 64}, slots_used=36,
               base=(-197, -47, -98), chest_pos=(-197, -46, -97))
        out = await agent._guard({"before": g, "decision": Decision("mine_coal")})
        self.assertEqual(out["action"].tool, "use_container")
        # The relief itself makes room, so the label is freed to run again next tick.
        self.assertIsNone(agent._blocked_label)
        self.assertEqual(agent.log.records[-1]["reason"], "unblock_inventory")

    async def test_inventory_block_drops_without_a_chest(self) -> None:
        agent = self._agent()
        agent._blocked_label = "mine_coal"
        agent._blocked_kind = "inventory"
        g = gs(pos=(-197.5, -46.0, -98.5), inventory={"tuff": 64}, slots_used=36,
               base=(-197, -47, -98))
        out = await agent._guard({"before": g, "decision": Decision("mine_coal")})
        self.assertEqual(out["action"].tool, "drop_item")

    def test_a_refused_placement_cell_is_remembered_and_cleared(self) -> None:
        # Live, from-zero run: `place_chest` targets the cell beside the base anchor, a
        # `grass_block` stood in it, and the server answered on every tick.
        agent = self._agent()
        act = Action("place_chest", "place_block",
                     {"block_name": "chest", "x": -180, "y": 64, "z": -118}, "place the chest")
        agent._note_place(act, False,
                          "[PLACE_TARGET_OCCUPIED] The target cell contains grass_block")
        self.assertEqual(agent._blocked_cell, (-180, 64, -118))
        dig = Action("make_room", "build_structure",
                     {"blocks": [{"x": -180, "y": 64, "z": -118, "block_name": "air"}]}, "dig it")
        agent._note_place(dig, True, "")
        self.assertIsNone(agent._blocked_cell)

    def test_a_bed_in_the_cell_leaves_the_chain_to_the_next_candidate(self) -> None:
        # Live, run154: the gate bed stood on the chest's cell. `place_chest` refused there six
        # times and `make_room` twice answered `movement policy prohibits breaking this block`.
        # A block the dig cannot remove is not a cell to retry: it leaves the candidate list, and
        # `make_room` is not sent at it.
        agent = self._agent()
        act = Action("place_chest", "place_block",
                     {"block_name": "chest", "x": -31, "y": 71, "z": 172}, "place the chest")
        agent._note_place(act, False,
                          "[PLACE_TARGET_OCCUPIED] The target cell contains white_bed, "
                          "which this action will not remove.")
        self.assertEqual(agent._placement_refused, {(-31, 71, 172)})
        self.assertIsNone(agent._blocked_cell)
        dig = Action("make_room", "build_structure",
                     {"blocks": [{"x": -31, "y": 71, "z": 172, "block_name": "air"}]}, "dig it")
        agent._note_place(dig, False,
                          "[BUILD_INCOMPLETE] 1 cell still wrong: 1 were refused "
                          "(-31,71,172: movement policy prohibits breaking this block).")
        self.assertEqual(agent._placement_refused, {(-31, 71, 172)})
        # A diggable block in a different cell still gets the dig.
        act2 = Action("place_chest", "place_block",
                      {"block_name": "chest", "x": -30, "y": 71, "z": 172}, "place the chest")
        agent._note_place(act2, False,
                          "[PLACE_TARGET_OCCUPIED] The target cell contains grass_block")
        self.assertEqual(agent._blocked_cell, (-30, 71, 172))
        self.assertEqual(agent._placement_refused, {(-31, 71, 172)})

    async def test_the_placement_block_digs_the_refused_cell(self) -> None:
        agent = self._agent()
        agent._blocked_label = "place_chest"
        agent._blocked_cell = (-180, 64, -118)
        g = gs(pos=(-178.5, 63.0, -120.4), blocked_cell=(-180, 64, -118))
        out = await agent._guard({"before": g, "decision": Decision("place_chest")})
        self.assertEqual(out["action"].tool, "build_structure")
        self.assertEqual(out["action"].args["blocks"],
                         [{"x": -180, "y": 64, "z": -118, "block_name": "air"}])


class StallEscalationTest(unittest.IsolatedAsyncioTestCase):
    """A label a stall guard keeps dropping is handed to System 2 for a way out, not looped again.

    The stall guards already withhold a looping label for a cooldown and let it back - a band-aid
    that paces the loop without breaking it. Once a label has been dropped `STALL_ESCALATE_REPEATS`
    times it is a structural problem, so the loop asks System 2 over the live candidates instead of
    running the label into the same loop. The model's pick is used only when it resolves to a
    *different* label; otherwise the loop runs the label it would have run anyway.
    """

    class _Log:
        def __init__(self) -> None:
            self.records: list = []

        def append(self, rec) -> None:
            self.records.append(rec)

    def _agent(self) -> Agent:
        agent = Agent.__new__(Agent)  # bypass __init__: no Laya, no MCP session
        agent._slept_at_stronghold = False
        agent._end_entered = False
        agent._dragon_slain = False
        agent._powder_stowed = False
        agent._end_portal_cell = None
        agent._blocked_label = None
        agent.log = self._Log()
        agent.system2_log = self._Log()
        agent.history = []
        agent.settings = Settings()
        return agent

    def _state(self, label: str):
        return {"before": gs(), "decision": Decision(label), "iteration": 7}

    async def test_a_repeatedly_dropped_label_escalates_to_a_resolvable_alternative(self) -> None:
        agent = self._agent()
        agent._stall_dropped = {"explore": STALL_ESCALATE_REPEATS}
        alt = Action("mine_stone", "collect_block", {"block_name": "stone"}, "mine")
        with mock.patch.object(graph, "candidates", return_value=["explore", "mine_stone"]), \
             mock.patch.object(graph, "resolve",
                               side_effect=lambda lbl, g, t=None: alt if lbl in ("explore", "mine_stone") else None), \
             mock.patch.object(graph, "escalate_to_system2",
                               return_value={"plan": ["mine_stone"], "action": "mine_stone"}) as esc:
            out = await agent._guard(self._state("explore"))
        self.assertTrue(out["escalated"])
        self.assertIs(out["action"], alt)
        self.assertEqual(out["note"], "stall -> mine_stone")
        self.assertEqual(agent._stall_escalations, 1)
        esc.assert_called_once()
        # Both logs name the trigger; the side-file carries the brief and the outcome.
        self.assertEqual(agent.log.records[-1]["trigger"], "stall_loop")
        side = agent.system2_log.records[-1]
        self.assertEqual(side["trigger"], "stall_loop")
        self.assertEqual(side["chosen"], "mine_stone")
        self.assertTrue(side["resolved"])
        self.assertTrue(side["still_offered"])

    async def test_the_same_label_back_from_the_model_runs_as_before(self) -> None:
        agent = self._agent()
        agent._stall_dropped = {"explore": STALL_ESCALATE_REPEATS}
        action = Action("explore", "navigate", {}, "walk")
        with mock.patch.object(graph, "candidates", return_value=["explore"]), \
             mock.patch.object(graph, "resolve",
                               side_effect=lambda lbl, g, t=None: action if lbl == "explore" else None), \
             mock.patch.object(graph, "escalate_to_system2",
                               return_value={"plan": ["explore"], "action": "explore"}):
            out = await agent._guard(self._state("explore"))
        # The model only echoed the looping label, so the loop runs it rather than claiming a fix,
        # but the call was still spent against the budget and recorded.
        self.assertIs(out["action"], action)
        self.assertNotIn("escalated", out)
        self.assertEqual(agent._stall_escalations, 1)
        self.assertEqual(agent.system2_log.records[-1]["chosen"], "explore")

    async def test_a_plan_opening_with_the_stuck_label_skips_to_the_next_step(self) -> None:
        # Live, run223 it310: the stall dropped `collect_drops`, and System 2's own fix opened with
        # `collect_drops` - the very label the guard had just withheld. The old loop took that first
        # resolvable step as `chosen`, spent an escalation and ran the loop one more no-progress
        # tick. The looping label is excluded, so the first *different* step the plan offers runs.
        agent = self._agent()
        agent._stall_dropped = {"collect_drops": STALL_ESCALATE_REPEATS}
        stuck = Action("collect_drops", "pick_up_items", {"radius": 16}, "sweep")
        food = Action("take_stored_food", "take_from_chest", {}, "grab the banked food")
        with mock.patch.object(graph, "candidates",
                               return_value=["collect_drops", "take_stored_food"]), \
             mock.patch.object(graph, "resolve",
                               side_effect=lambda lbl, g, t=None: stuck if lbl == "collect_drops"
                               else food if lbl == "take_stored_food" else None), \
             mock.patch.object(graph, "escalate_to_system2",
                               return_value={"plan": ["collect_drops", "take_stored_food"]}):
            out = await agent._guard(self._state("collect_drops"))
        self.assertIs(out["action"], food)
        self.assertTrue(out["escalated"])
        self.assertEqual(out["note"], "stall -> take_stored_food")
        self.assertEqual(agent.system2_log.records[-1]["chosen"], "take_stored_food")

    async def test_below_the_repeat_threshold_no_escalation(self) -> None:
        agent = self._agent()
        agent._stall_dropped = {"explore": STALL_ESCALATE_REPEATS - 1}
        action = Action("explore", "navigate", {}, "walk")
        with mock.patch.object(graph, "resolve",
                               side_effect=lambda lbl, g, t=None: action if lbl == "explore" else None), \
             mock.patch.object(graph, "escalate_to_system2") as esc:
            out = await agent._guard(self._state("explore"))
        self.assertIs(out["action"], action)
        esc.assert_not_called()
        self.assertEqual(agent._stall_escalations, 0)

    async def test_escalations_are_not_capped_per_run(self) -> None:
        # There is no per-run escalation budget any more: a run that keeps tripping the same loop
        # is escalated every time it trips, however many escalations it has already spent.
        agent = self._agent()
        agent._stall_dropped = {"explore": STALL_ESCALATE_REPEATS}
        agent._stall_escalations = 99
        alt = Action("mine_stone", "collect_block", {"block_name": "stone"}, "mine")
        with mock.patch.object(graph, "candidates", return_value=["explore", "mine_stone"]), \
             mock.patch.object(graph, "resolve",
                               side_effect=lambda lbl, g, t=None: alt if lbl in ("explore", "mine_stone") else None), \
             mock.patch.object(graph, "escalate_to_system2",
                               return_value={"plan": ["mine_stone"], "action": "mine_stone"}) as esc:
            out = await agent._guard(self._state("explore"))
        self.assertTrue(out["escalated"])
        esc.assert_called_once()
        self.assertEqual(agent._stall_escalations, 100)

    async def test_a_pinned_pack_sheds_first_without_spending_an_escalation(self) -> None:
        # The clear case: a full pack refuses every gather, so `inventory_relief` settles it on its
        # own and the scarce System-2 budget is left untouched (the run217 compounding failure).
        agent = self._agent()
        agent._stall_dropped = {"collect_drops": STALL_ESCALATE_REPEATS}
        stuck = Action("collect_drops", "pick_up_items", {"radius": 16}, "sweep")
        relief = Action("drop_junk", "drop_item", {"items": [{"item_name": "netherrack"}]}, "shed")
        with mock.patch.object(graph, "candidates", return_value=["collect_drops"]), \
             mock.patch.object(graph, "resolve",
                               side_effect=lambda lbl, g, t=None: stuck if lbl == "collect_drops" else None), \
             mock.patch.object(graph, "inventory_relief", return_value=relief), \
             mock.patch.object(graph, "escalate_to_system2") as esc:
            out = await agent._guard(self._state_with("collect_drops", slots_used=36))
        self.assertIs(out["action"], relief)
        self.assertEqual(out["note"], "stall preselect -> drop_junk")
        esc.assert_not_called()
        self.assertEqual(agent._stall_escalations, 0)
        self.assertEqual(agent.log.records[-1]["reason"], "stall_preselect")

    async def test_a_pack_with_room_escalates_instead_of_preselecting(self) -> None:
        # A drop out of reach with a pack that still has room is not the pinned-pack case, so the
        # controller leaves it to the (now well-informed) escalation rather than shedding blindly.
        agent = self._agent()
        agent._stall_dropped = {"collect_drops": STALL_ESCALATE_REPEATS}
        stuck = Action("collect_drops", "pick_up_items", {"radius": 16}, "sweep")
        with mock.patch.object(graph, "candidates", return_value=["collect_drops"]), \
             mock.patch.object(graph, "resolve",
                               side_effect=lambda lbl, g, t=None: stuck if lbl == "collect_drops" else None), \
             mock.patch.object(graph, "inventory_relief", return_value=None), \
             mock.patch.object(graph, "escalate_to_system2",
                               return_value={"plan": [], "action": None}) as esc:
            out = await agent._guard(self._state_with("collect_drops", slots_used=33))
        esc.assert_called_once()
        self.assertEqual(agent._stall_escalations, 1)

    async def test_the_rest_of_a_plan_runs_on_the_next_stuck_tick(self) -> None:
        """A System-2 plan is a sequence, not a one-shot pick.

        Of the 44 escalations in the last twelve runs, 39 came back with two or more steps and only
        the first was ever run - the next impasse then paid for a whole new call. The remaining steps
        ride in a ledger and are taken, in order, whenever the loop is stuck again.
        """
        agent = self._agent()
        agent._stall_dropped = {"collect_drops": STALL_ESCALATE_REPEATS}
        stuck = Action("collect_drops", "pick_up_items", {"radius": 16}, "sweep")
        shed = Action("drop_junk", "drop_item", {"items": [{"item_name": "netherrack"}]}, "shed")
        walk = Action("walk_to_drop", "navigate", {"x": 3}, "walk")

        def build(lbl, g, t=None):
            return stuck if lbl == "collect_drops" else shed if lbl == "drop_junk" \
                else walk if lbl == "walk_to_drop" else None

        with mock.patch.object(graph, "candidates", return_value=["collect_drops"]), \
             mock.patch.object(graph, "resolve", side_effect=build), \
             mock.patch.object(graph, "inventory_relief", return_value=None), \
             mock.patch.object(graph, "escalate_to_system2",
                               return_value={"plan": ["collect_drops", "drop_junk", "walk_to_drop"]}) as esc:
            first = await agent._guard(self._state_with("collect_drops", slots_used=33))
            second = await agent._guard(self._state_with("collect_drops", slots_used=33))
        self.assertEqual(first["note"], "stall -> drop_junk")
        self.assertEqual(second["note"], "plan step -> walk_to_drop")
        esc.assert_called_once()                      # the second tick spent no model call
        self.assertEqual(agent._stall_escalations, 1)
        self.assertEqual(agent.log.records[-1]["reason"], "plan_ledger")
        self.assertEqual(agent.system2_log.records[-1]["remaining"], ["walk_to_drop"])

    async def test_a_ledger_step_that_no_longer_resolves_is_skipped(self) -> None:
        agent = self._agent()
        agent._stall_dropped = {"collect_drops": STALL_ESCALATE_REPEATS}
        stuck = Action("collect_drops", "pick_up_items", {"radius": 16}, "sweep")
        with mock.patch.object(graph, "candidates", return_value=["collect_drops"]), \
             mock.patch.object(graph, "resolve",
                               side_effect=lambda lbl, g, t=None: stuck if lbl == "collect_drops" else None), \
             mock.patch.object(graph, "inventory_relief", return_value=None), \
             mock.patch.object(graph, "escalate_to_system2",
                               return_value={"plan": ["collect_drops", "craft_table"]}) as esc:
            first = await agent._guard(self._state_with("collect_drops", slots_used=33))
            second = await agent._guard(self._state_with("collect_drops", slots_used=33))
        # `craft_table` cannot be built this tick, so the ledger offers nothing and the loop falls
        # back to Laya's own action and pays for a real escalation. The step stays in the ledger:
        # the plan is only dropped once every remaining step has been tried, and a step that is
        # blocked now may resolve a tick later.
        self.assertIs(first["action"], stuck)
        self.assertEqual(esc.call_count, 2)
        self.assertEqual(agent._stall_escalations, 2)
        self.assertEqual(agent._plan_steps, ["craft_table"])

    async def test_a_ledger_from_another_phase_is_dropped(self) -> None:
        agent = self._agent()
        agent._stall_dropped = {"explore": STALL_ESCALATE_REPEATS}
        agent._plan_steps = ["mine_stone"]
        agent._plan_iteration = 0
        agent._plan_phase = "nether_rods"
        action = Action("explore", "navigate", {}, "walk")
        with mock.patch.object(graph, "resolve",
                               side_effect=lambda lbl, g, t=None: action if lbl == "explore" else None), \
             mock.patch.object(graph, "escalate_to_system2") as esc:
            out = await agent._guard(self._state("explore"))
        self.assertIs(out["action"], action)
        esc.assert_called_once()
        self.assertEqual(agent._plan_steps, [])

    async def test_a_stale_ledger_expires(self) -> None:
        agent = self._agent()
        agent._stall_dropped = {"explore": STALL_ESCALATE_REPEATS}
        agent._plan_steps = ["mine_stone"]
        agent._plan_iteration = -PLAN_LEDGER_TICKS - 10
        agent._plan_phase = perception.phase_brief(gs().as_state())[0]
        action = Action("explore", "navigate", {}, "walk")
        with mock.patch.object(graph, "resolve",
                               side_effect=lambda lbl, g, t=None: action if lbl == "explore" else None), \
             mock.patch.object(graph, "escalate_to_system2") as esc:
            out = await agent._guard(self._state("explore"))
        self.assertIs(out["action"], action)
        esc.assert_called_once()
        self.assertEqual(agent._plan_steps, [])

    async def test_the_next_call_is_told_what_the_last_plan_did(self) -> None:
        """A plan with no feedback re-offers the step that already failed.

        run261 spent eight escalations on one impasse and resolved one: the model never learned that
        its own previous plan ran and did not work. The loop reads the outcome out of the decision
        log it already keeps and appends it to the next brief.
        """
        agent = self._agent()
        agent._stall_dropped = {"collect_drops": STALL_ESCALATE_REPEATS}
        stuck = Action("collect_drops", "pick_up_items", {"radius": 16}, "sweep")
        shed = Action("drop_junk", "drop_item", {"items": []}, "shed")
        seen: list[dict | None] = []

        def ask(cfg, key, state, failure, allowed, trajectory=None, dialogue=None, outcome=None):
            seen.append(outcome)
            return {"plan": ["collect_drops", "drop_junk"], "goal": "shed the pack"}

        with mock.patch.object(graph, "candidates", return_value=["collect_drops"]), \
             mock.patch.object(graph, "resolve",
                               side_effect=lambda lbl, g, t=None: stuck if lbl == "collect_drops"
                               else shed if lbl == "drop_junk" else None), \
             mock.patch.object(graph, "inventory_relief", return_value=None), \
             mock.patch.object(graph, "escalate_to_system2", side_effect=ask):
            await agent._guard(self._state_with("collect_drops", slots_used=33))
            agent.history.append({"stage": "action", "iteration": 8, "label": "drop_junk",
                                  "status": "failed", "progressed": False})
            await agent._guard(self._state_with("collect_drops", slots_used=33))

        self.assertIsNone(seen[0])                                   # nothing to report yet
        self.assertEqual(seen[1]["steps"], ["collect_drops", "drop_junk"])
        self.assertEqual(seen[1]["ran"], [{"label": "drop_junk", "status": "failed",
                                          "progressed": False}])
        self.assertTrue(seen[1]["resolved"])

    async def test_a_long_lull_escalates_even_though_wait_is_never_dropped(self) -> None:
        # The run265 deadlock: a built portal a blank plane read left unlightable, `candidates` down
        # to `wait`. `wait` is never dropped, so `_stall_dropped` stays empty and the stall path
        # above never fires - the idle streak escalates instead, once the lull has run long enough.
        agent = self._agent()
        agent._idle_wait_reps = {"wait": IDLE_ESCALATE_REPEATS}
        waiting = Action("wait", "idle", {}, "hold")
        light = Action("light_portal", "activate_portal", {}, "strike")
        with mock.patch.object(graph, "candidates", return_value=["wait", "light_portal"]), \
             mock.patch.object(graph, "resolve",
                               side_effect=lambda lbl, g, t=None: waiting if lbl == "wait"
                               else light if lbl == "light_portal" else None), \
             mock.patch.object(graph, "escalate_to_system2",
                               return_value={"plan": ["light_portal"], "action": "light_portal"}) as esc:
            out = await agent._guard(self._state("wait"))
        self.assertTrue(out["escalated"])
        self.assertIs(out["action"], light)
        self.assertEqual(out["note"], "idle stall -> light_portal")
        self.assertEqual(agent._stall_escalations, 1)
        esc.assert_called_once()
        self.assertEqual(agent.system2_log.records[-1]["trigger"], "idle_stall")
        self.assertEqual(agent._idle_wait_reps, {})          # the counter re-armed for the next window

    async def test_a_lull_below_the_idle_threshold_does_not_escalate(self) -> None:
        agent = self._agent()
        agent._idle_wait_reps = {"wait": IDLE_ESCALATE_REPEATS - 1}
        waiting = Action("wait", "idle", {}, "hold")
        with mock.patch.object(graph, "resolve",
                               side_effect=lambda lbl, g, t=None: waiting if lbl == "wait" else None), \
             mock.patch.object(graph, "escalate_to_system2") as esc:
            out = await agent._guard(self._state("wait"))
        self.assertIs(out["action"], waiting)
        esc.assert_not_called()
        self.assertEqual(agent._stall_escalations, 0)

    async def test_idle_escalations_are_not_capped_per_run(self) -> None:
        # The idle path escalates regardless of how many escalations the run has already spent.
        agent = self._agent()
        agent._idle_wait_reps = {"wait": IDLE_ESCALATE_REPEATS}
        agent._stall_escalations = 99
        waiting = Action("wait", "idle", {}, "hold")
        light = Action("light_portal", "activate_portal", {}, "strike")
        with mock.patch.object(graph, "candidates", return_value=["wait", "light_portal"]), \
             mock.patch.object(graph, "resolve",
                               side_effect=lambda lbl, g, t=None: waiting if lbl == "wait"
                               else light if lbl == "light_portal" else None), \
             mock.patch.object(graph, "escalate_to_system2",
                               return_value={"plan": ["light_portal"], "action": "light_portal"}) as esc:
            out = await agent._guard(self._state("wait"))
        self.assertTrue(out["escalated"])
        esc.assert_called_once()
        self.assertEqual(agent._stall_escalations, 100)
        self.assertEqual(agent._idle_wait_reps, {})   # the streak re-armed for the next window

    def _state_with(self, label: str, **kw):
        return {"before": gs(**kw), "decision": Decision(label), "iteration": 7}


class PourSkipTest(unittest.TestCase):
    """A pour the server refuses for want of a clickable face is remembered, not retried.

    Live, obsidian run: the surface pond holds one usable cell, the bucket answered
    `[BUCKET_NO_FACE]` there on every tick, and the label was offered again and again. That
    answer is a property of the cell, so the loop has to move on to the next lava source.
    """

    class _Action:
        def __init__(self, tool: str, args: dict) -> None:
            self.tool = tool
            self.args = args

    def _agent(self) -> Agent:
        agent = Agent.__new__(Agent)
        agent._slept_at_stronghold = False
        agent._end_entered = False
        agent._dragon_slain = False
        agent._powder_stowed = False
        agent._end_portal_cell = None
        agent.bed_pos = None
        agent._raised = []
        agent._pearl_wave_trips = 0
        agent._nether_landmarks = []
        agent._pour_skip = set()
        agent._stance_skip = set()
        agent._rescue_skip = set()
        agent._stuck_code = {}
        agent._stuck_reps = {}
        agent._stuck_off = {}
        agent._bed_base = None
        agent._bed_base_scanned = None
        agent._recover_written_off = set()
        agent._recover_unreachable = (None, 0)
        agent._boxed = (None, 0)
        agent._dig_out_tries = 0
        agent._drop_hole_blocked = False
        agent._drop_hole_cell = None
        agent._drop_junk_cell = None
        agent._drop_junk_items = {}
        agent._drop_undone = 0
        agent._drop_open_pending = False
        agent._defer_quiet = 0
        agent._drop_pos = None
        agent._held_ticks = 0
        agent._drop_heading = None
        agent._heading = None
        agent._chest_blocked = False
        agent._furnace_blocked = False
        agent._furnace_contents = {}
        agent._furnace_occupied = False
        agent.furnace_pos = None
        agent.smoker_pos = None
        agent._portal_blocked = []
        agent._frame_complete = False
        agent._refused_frame = set()
        agent._frame_names = {}
        agent._enter_intent_ticks = 0
        agent._nether_entered = False
        agent._nether_travel = 0.0
        agent._nether_last_pos = None
        agent._nether_ticks = 0
        agent._nether_arrival = None
        agent._last_dimension = None
        agent._nether_gate = None
        agent._gate_read = False
        agent._gate_scanned = None
        agent._powder_stowed = False
        agent._barter_attempts = 0
        agent._end_portal_active = False
        agent._stronghold_estimated = False
        agent._stronghold_frame = None
        agent._frame_relocates = 0
        agent._powder_exhausted = False
        agent._powder_cells = []
        agent._powder_bank = 0
        agent._frame_eyes = 0
        agent._explore_stalls = 0
        agent._portal_lit = False
        agent._blocked_cell = None
        agent._chest_above = None
        agent._chest_above_name = None
        agent.build_site = None
        agent._base_adopted = False
        agent._portal_base_scanned = None
        agent.surface = None
        return agent

    def test_remembers_the_refused_cell(self) -> None:
        agent = self._agent()
        agent._note_pour(
            self._Action("use_bucket", {"action": "pour", "x": -129, "y": 66, "z": -30}),
            False, "[BUCKET_NO_FACE] No solid block beside the target cell faces the bot.")
        self.assertEqual(agent._pour_skip, {(-129, 66, -30)})

    def test_ignores_success_other_tools_and_other_failures(self) -> None:
        agent = self._agent()
        pour = {"action": "pour", "x": 1, "y": 2, "z": 3}
        agent._note_pour(self._Action("use_bucket", pour), True, "[BUCKET_NO_FACE]")
        agent._note_pour(self._Action("use_bucket", {"action": "fill"}), False,
                         "[BUCKET_NO_FACE]")
        agent._note_pour(self._Action("navigate", pour), False, "[BUCKET_NO_FACE]")
        agent._note_pour(self._Action("use_bucket", pour), False,
                         "[BUCKET_EMPTY] the bucket carries no water")
        self.assertEqual(agent._pour_skip, set())

    def test_inject_hands_the_set_to_the_state(self) -> None:
        agent = self._agent()
        agent.base = None
        agent.chest_pos = None
        agent._extra_chests = []
        agent._chests_full = set()
        agent._overflow_no_support = set()
        agent._placement_refused = set()
        agent._banked_stores = ()
        agent.banked = {}
        agent._pour_skip = {(-129, 66, -30)}
        agent._lava_retired = {(-129, 67, -30): 3}
        state = agent._inject(gs())
        self.assertEqual(state.pour_skip, frozenset({(-129, 66, -30)}))
        self.assertEqual(state.lava_retired, frozenset({(-129, 67, -30)}))


class NetherLandmarkWriteOffTest(unittest.TestCase):
    """A fortress landmark the explore walk never stepped towards is searched, not retried.

    Live, run104 it155-266: `explore` navigated to the spawner the bot was standing on, the server
    answered `ok` with 0 metres moved, and the identical cell was offered for 112 ticks - magma
    cubes under the feet, no blaze in reach, no rods to get.
    """

    class _Action:
        def __init__(self, label: str, tool: str, args: dict) -> None:
            self.label = label
            self.tool = tool
            self.args = args

    def _agent(self) -> Agent:
        agent = Agent.__new__(Agent)
        agent._slept_at_stronghold = False
        agent._end_entered = False
        agent._dragon_slain = False
        agent._powder_stowed = False
        agent._end_portal_cell = None
        agent.bed_pos = None
        agent._raised = []
        agent._pearl_wave_trips = 0
        agent._nether_landmarks = []
        agent._pour_skip = set()
        agent._stance_skip = set()
        agent._rescue_skip = set()
        agent._stuck_code = {}
        agent._stuck_reps = {}
        agent._stuck_off = {}
        agent._bed_base = None
        agent._bed_base_scanned = None
        agent._recover_written_off = set()
        agent._recover_unreachable = (None, 0)
        agent._boxed = (None, 0)
        agent._dig_out_tries = 0
        agent._drop_hole_blocked = False
        agent._drop_hole_cell = None
        agent._drop_junk_cell = None
        agent._drop_junk_items = {}
        agent._drop_undone = 0
        agent._drop_open_pending = False
        agent._defer_quiet = 0
        agent._drop_pos = None
        agent._held_ticks = 0
        agent._drop_heading = None
        agent._heading = None
        agent._chest_blocked = False
        agent._furnace_blocked = False
        agent._furnace_contents = {}
        agent._furnace_occupied = False
        agent.furnace_pos = None
        agent.smoker_pos = None
        agent._portal_blocked = []
        agent._frame_complete = False
        agent._refused_frame = set()
        agent._frame_names = {}
        agent._enter_intent_ticks = 0
        agent._nether_entered = False
        agent._nether_travel = 0.0
        agent._nether_last_pos = None
        agent._nether_ticks = 0
        agent._nether_arrival = None
        agent._last_dimension = None
        agent._nether_gate = None
        agent._gate_read = False
        agent._gate_scanned = None
        agent._powder_stowed = False
        agent._barter_attempts = 0
        agent._end_portal_active = False
        agent._stronghold_estimated = False
        agent._stronghold_frame = None
        agent._frame_relocates = 0
        agent._powder_exhausted = False
        agent._powder_cells = []
        agent._powder_bank = 0
        agent._frame_eyes = 0
        agent._explore_stalls = 0
        agent._portal_lit = False
        agent._blocked_cell = None
        agent._chest_above = None
        agent._chest_above_name = None
        agent.build_site = None
        agent._base_adopted = False
        agent._portal_base_scanned = None
        agent.surface = None
        agent.base = None
        agent.chest_pos = None
        agent._extra_chests = []
        agent._chests_full = set()
        agent._overflow_no_support = set()
        agent._placement_refused = set()
        agent._banked_stores = ()
        agent.banked = {}
        agent._water_ticks = 0
        return agent

    def test_a_stepless_walk_writes_the_cell_off(self) -> None:
        agent = self._agent()
        agent._note_landmark(self._Action("explore", "navigate",
                                         {"x": 94, "y": 39, "z": 86, "dig": True, "scaffold": True}),
                            {"pos_delta": 0.0}, GameState(pos=(94.4, 40.0, 86.4)))
        self.assertEqual(agent._nether_landmarks, [(94, 39, 86)])

    def test_a_walk_that_reached_the_cage_writes_it_off(self) -> None:
        # Live, run105: the cage at (94,39,86) was re-acquired from 56-113 m out and the walk back
        # *did* move, so the 0-metre rule never fired - the bot ping-ponged 94<->150<->207. A walk
        # that ends standing on the landmark has reached it, however far it came.
        agent = self._agent()
        agent._note_landmark(self._Action("explore", "navigate", {"x": 94, "y": 39, "z": 86}),
                            {"pos_delta": 56.5}, GameState(pos=(94.4, 40.0, 86.4)))
        self.assertEqual(agent._nether_landmarks, [(94, 39, 86)])

    def test_a_walk_still_short_of_the_landmark_keeps_it_open(self) -> None:
        agent = self._agent()
        agent._note_landmark(self._Action("explore", "navigate", {"x": 40, "y": 66, "z": 4}),
                            {"pos_delta": 22.4}, GameState(pos=(20.0, 66.0, 4.0)))
        self.assertEqual(agent._nether_landmarks, [])

    def test_other_labels_and_tools_are_left_alone(self) -> None:
        agent = self._agent()
        on_cell = GameState(pos=(12.4, 65.0, -3.6))
        agent._note_landmark(self._Action("leave_nether", "navigate", {"x": 12, "y": 65, "z": -4}),
                            {"pos_delta": 0.0}, on_cell)
        agent._note_landmark(self._Action("explore", "explore_frontier", {"heading": 90.0}),
                            {"pos_delta": 0.0}, on_cell)
        agent._note_landmark(self._Action("explore", "navigate", {"heading": 90.0}),
                            {"pos_delta": 0.0}, on_cell)
        self.assertEqual(agent._nether_landmarks, [])

    def test_the_note_reaches_the_state(self) -> None:
        agent = self._agent()
        agent._nether_landmarks = [(94, 39, 86)]
        state = agent._inject(GameState())
        self.assertEqual(state.nether_landmarks, frozenset({(94, 39, 86)}))

    def test_coming_home_clears_the_written_off_cages(self) -> None:
        # A new trip searches a new stretch of the world; the cage the last one stood in is not
        # this one's target.
        agent = self._agent()
        agent._nether_landmarks = [(94, 39, 86)]
        agent._last_dimension = "minecraft:the_nether"
        agent._nether_entered = True
        agent._nether_ticks = 40
        agent._nether_travel = 300.0
        agent._nether_last_pos = (94.4, 86.4)
        agent._note_dimension(GameState(dimension="minecraft:overworld", pos=(-179.4, 66.0, 104.6)))
        self.assertEqual(agent._nether_landmarks, [])


def _pond_state(**inv):
    """A geared bot far from a two-cell lava pond, the shape a `mine_obsidian` walk is aimed at.

    Out of pouring reach (`pos` is the origin), so the step has to pick a *stance* beside the
    pond instead of pouring where it stands.
    """
    g = gs(pos=(0.0, 64.0, 0.0), tools={"pickaxe": "diamond", "sword": "diamond"},
           inventory={"crafting_table": 1, "water_bucket": 1, **inv})
    g.armor = {slot: {"item": f"diamond_{slot}"}
               for slot in ("helmet", "chestplate", "leggings", "boots")}
    g.offhand = "shield"
    g.resources = {"lava": [
        BlockHit("lava", "lava", -270, 64, -56, 3.0, above="air", below="stone", level=2),
        BlockHit("lava", "lava", -270, 64, -57, 4.0, above="stone", below="stone", level=0),
    ]}
    return g


class StanceSkipTest(unittest.TestCase):
    """A `mine_obsidian` walk the server refuses for want of footing is not walked again.

    Live, run16: the stance the step picked sat over a deep lava lake, so the server answered
    `[NAVIGATION_TARGET_UNSUPPORTED]` ("No ground was found within 64 blocks below it") on 215
    ticks and the run never made a single obsidian. That answer is a property of the stance cell,
    so the loop stands on another neighbour of the same source, and once every stance of a source
    is refused the step passes over the source itself -- the move `pour_skip` makes for a pour.
    """

    class _Action:
        def __init__(self, label: str, tool: str, args: dict | None = None) -> None:
            self.label = label
            self.tool = tool
            self.args = args or {}

    def _agent(self) -> Agent:
        agent = Agent.__new__(Agent)
        agent._slept_at_stronghold = False
        agent._end_entered = False
        agent._dragon_slain = False
        agent._powder_stowed = False
        agent._end_portal_cell = None
        agent.bed_pos = None
        agent._raised = []
        agent._pearl_wave_trips = 0
        agent._nether_landmarks = []
        agent._pour_skip = set()
        agent._stance_skip = set()
        agent._rescue_skip = set()
        agent._stuck_code = {}
        agent._stuck_reps = {}
        agent._stuck_off = {}
        agent._bed_base = None
        agent._bed_base_scanned = None
        agent._recover_written_off = set()
        agent._recover_unreachable = (None, 0)
        agent._boxed = (None, 0)
        agent._dig_out_tries = 0
        agent._water_ticks = 0
        agent._defer_quiet = 0
        agent._drop_hole_blocked = False
        agent._drop_hole_cell = None
        agent._drop_junk_cell = None
        agent._drop_junk_items = {}
        agent._drop_undone = 0
        agent._drop_open_pending = False
        agent._defer_quiet = 0
        agent._drop_pos = None
        agent._held_ticks = 0
        agent._drop_heading = None
        agent._heading = None
        agent._chest_blocked = False
        agent._furnace_blocked = False
        agent._furnace_contents = {}
        agent._furnace_occupied = False
        agent._blocked_cell = None
        agent._chest_above = None
        agent._chest_above_name = None
        agent._portal_blocked = []
        agent._frame_complete = False
        agent._refused_frame = set()
        agent._frame_names = {}
        agent._enter_intent_ticks = 0
        agent._nether_entered = False
        agent._nether_travel = 0.0
        agent._nether_last_pos = None
        agent._nether_ticks = 0
        agent._nether_arrival = None
        agent._last_dimension = None
        agent._nether_gate = None
        agent._gate_read = False
        agent._gate_scanned = None
        agent._powder_stowed = False
        agent._barter_attempts = 0
        agent._end_portal_active = False
        agent._stronghold_estimated = False
        agent._stronghold_frame = None
        agent._frame_relocates = 0
        agent._powder_exhausted = False
        agent._powder_cells = []
        agent._powder_bank = 0
        agent._frame_eyes = 0
        agent._explore_stalls = 0
        agent._portal_lit = False
        agent.furnace_pos = None
        agent.smoker_pos = None
        agent.chest_pos = None
        agent._extra_chests = []
        agent._chests_full = set()
        agent._overflow_no_support = set()
        agent._placement_refused = set()
        agent._banked_stores = ()
        agent.banked = {}
        agent.base = None
        agent.surface = None
        agent.build_site = None
        agent._base_adopted = False
        agent._portal_base_scanned = None
        agent.log = []
        return agent

    def test_remembers_the_refused_stance(self) -> None:
        agent = self._agent()
        agent._note_stance(
            self._Action("mine_obsidian", "navigate", {"x": -187, "y": -36, "z": 18}),
            False,
            "[NAVIGATION_TARGET_UNSUPPORTED] No usable footing was observed within 1 blocks of "
            "-187, -36, 18. No ground was found within 64 blocks below it.")
        self.assertEqual(agent._stance_skip, {(-187, -36, 18)})

    def test_ignores_success_other_labels_tools_and_codes(self) -> None:
        agent = self._agent()
        stance = {"x": 1, "y": 2, "z": 3}
        refusal = "[NAVIGATION_TARGET_UNSUPPORTED] no footing"
        agent._note_stance(self._Action("mine_obsidian", "navigate", stance), True, refusal)
        agent._note_stance(self._Action("go_home", "navigate", stance), False, refusal)
        agent._note_stance(self._Action("mine_obsidian", "collect_block", stance), False, refusal)
        agent._note_stance(self._Action("mine_obsidian", "navigate", stance), False,
                           "[NAVIGATION_STOPPED] repeated_movement_failure")
        self.assertEqual(agent._stance_skip, set())

    def test_a_stance_the_pathfinder_cannot_reach_is_remembered_too(self) -> None:
        # Live, run148 it109-147: five walks to (-161,20,-86) each ending "search timed out after
        # 2000 ms ... closest node was -162,20,-87". A cell the pathfinder exhausts 20 000 nodes
        # on without arriving is not one the next tick reaches either, and 22 ticks of the same
        # stance is half of that run's 50 loop ticks.
        agent = self._agent()
        agent._note_stance(
            self._Action("approach_lava", "navigate", {"x": -161, "y": 20, "z": -86}),
            False,
            "[NAVIGATION_STOPPED] Pathfinder stopped: search timed out after 2000 ms compute "
            "(limit 2000 ms); no path or usable partial route found; visited 20824 nodes, "
            "generated 40064; closest node was -162,20,-87.")
        self.assertEqual(agent._stance_skip, {(-161, 20, -86)})

    def test_a_stop_that_is_not_a_missing_route_is_not_a_stance(self) -> None:
        # `[NAVIGATION_STOPPED]` also means "the body is held by a reflex", which says nothing
        # about the cell being aimed at.
        agent = self._agent()
        agent._note_stance(self._Action("approach_lava", "navigate", {"x": -161, "y": 20, "z": -86}),
                           False, "[NAVIGATION_STOPPED] Pathfinder stopped: repeated_movement_failure")
        self.assertEqual(agent._stance_skip, set())

    def _res(self, travelled: float, from_start: float):
        """A settled `navigate` answer carrying the server's own walk numbers."""
        return SimpleNamespace(ok=True, text="", data={"terminal": {"output": {"progress": {
            "distanceTravelledBlocks": travelled,
            "distanceFromStartBlocks": from_start}}}})

    def test_a_stance_walk_that_moves_nowhere_is_remembered(self) -> None:
        # Live, run187 it98-160: `mine_obsidian` navigated to the pour stance (-130,67,-30) with
        # `range: 1`, the pathfinder called the cell reached from one block off, and 73 identical
        # successes reported 0.0 blocks travelled. A stance the walk never enters is refused
        # whatever the server calls it.
        agent = self._agent()
        agent._note_stance(
            self._Action("mine_obsidian", "navigate", {"x": -130, "y": 67, "z": -30}),
            True, "", self._res(0.0, 0.0))
        self.assertEqual(agent._stance_skip, {(-130, 67, -30)})
        # The write-off carries no bracketed code, so it leaves a policy mark the report can read
        # (the refusal counter and the orbit guard never see a success with no movement).
        self.assertEqual(agent.log, [{"stage": "policy", "reason": "stance_noop_dropped",
                                      "label": "mine_obsidian", "cell": [-130, 67, -30],
                                      "walked": 0.0, "net": 0.0}])

    def test_a_stance_walk_that_arrived_is_not_a_no_op(self) -> None:
        agent = self._agent()
        agent._note_stance(
            self._Action("mine_obsidian", "navigate", {"x": -130, "y": 67, "z": -30}),
            True, "", self._res(54.26, 54.26))
        agent._note_stance(
            self._Action("approach_lava", "navigate", {"x": -130, "y": 67, "z": -30}),
            True, "", self._res(3.0, 1.0))
        self.assertEqual(agent._stance_skip, set())

    def test_a_success_without_walk_numbers_is_not_a_no_op(self) -> None:
        # No read of the walk is no evidence of a standstill: the guard withholds on numbers, not
        # on a guess.
        agent = self._agent()
        agent._note_stance(self._Action("mine_obsidian", "navigate", {"x": -130, "y": 67, "z": -30}),
                           True, "arrived at -130, 67, -30")
        agent._note_stance(self._Action("mine_obsidian", "navigate", {"x": -130, "y": 67, "z": -30}),
                           True, "", SimpleNamespace(ok=True, text="", data={}))
        self.assertEqual(agent._stance_skip, set())

    def test_a_no_op_stance_walk_of_another_label_is_not_a_stance(self) -> None:
        # `go_home` standing still is not a pour stance; only the lava chain's walks are.
        agent = self._agent()
        agent._note_stance(self._Action("go_home", "navigate", {"x": -99, "y": 70, "z": -75}),
                           True, "", self._res(0.0, 0.0))
        self.assertEqual(agent._stance_skip, set())

    def test_inject_hands_the_set_to_the_state(self) -> None:
        agent = self._agent()
        agent._stance_skip = {(-187, -36, 18)}
        self.assertEqual(agent._inject(gs()).stance_skip, frozenset({(-187, -36, 18)}))

    def test_the_next_tick_walks_to_another_stance(self) -> None:
        # End to end: the refused walk writes the stance off, `_inject` carries it, and the same
        # label now aims at a different neighbour of the source instead of the refused cell.
        agent = self._agent()
        agent._note_stance(
            self._Action("mine_obsidian", "navigate", {"x": -269, "y": 65, "z": -56}),
            False, "[NAVIGATION_TARGET_UNSUPPORTED] no footing")
        action = resolve("mine_obsidian", agent._inject(_pond_state()))
        self.assertEqual(action.tool, "navigate")
        self.assertEqual((action.args["x"], action.args["y"], action.args["z"]),
                         (-270, 65, -55))

    def test_a_no_op_walk_moves_the_offer_to_another_stance(self) -> None:
        # The same chain for the run187 shape: the walk answers success without moving, the stance
        # is written off, and the next tick aims at a different neighbour of the source.
        agent = self._agent()
        agent._note_stance(
            self._Action("mine_obsidian", "navigate", {"x": -269, "y": 65, "z": -56}),
            True, "", self._res(0.0, 0.0))
        action = resolve("mine_obsidian", agent._inject(_pond_state()))
        self.assertEqual(action.tool, "navigate")
        self.assertEqual((action.args["x"], action.args["y"], action.args["z"]),
                         (-270, 65, -55))


class RescueSkipTest(unittest.TestCase):
    """A water-rescue foothold the pathfinder could not swim to is not aimed at again.

    Live, run115: treading water at (-0.5,62,281) for 281 rescue walks, every one aimed at a cave
    floor 29 blocks below and every one answered `[NAVIGATION_STOPPED] ... closest node was
    -1,59,281` -- three blocks under the floating body, twenty-nine above the cell it was aiming
    at. The route to that cell does not exist from the pocket, so the rescue takes the next
    foothold instead of diving at the same one until the iteration limit.
    """

    STOPPED = ("[NAVIGATION_STOPPED] Pathfinder stopped: search timed out after 2000 ms compute "
               "(limit 2000 ms); no path or usable partial route found; closest node was -1,59,281.")

    class _Action:
        def __init__(self, label: str, tool: str, args: dict | None = None) -> None:
            self.label = label
            self.tool = tool
            self.args = args or {}

    def _agent(self) -> Agent:
        agent = Agent.__new__(Agent)
        agent._slept_at_stronghold = False
        agent._end_entered = False
        agent._dragon_slain = False
        agent._powder_stowed = False
        agent._end_portal_cell = None
        agent.bed_pos = None
        agent._raised = []
        agent._pearl_wave_trips = 0
        agent._nether_landmarks = []
        agent._pour_skip = set()
        agent._stance_skip = set()
        agent._rescue_skip = set()
        agent._stuck_code = {}
        agent._stuck_reps = {}
        agent._stuck_off = {}
        agent._bed_base = None
        agent._bed_base_scanned = None
        agent._recover_written_off = set()
        agent._recover_unreachable = (None, 0)
        agent._boxed = (None, 0)
        agent._dig_out_tries = 0
        agent._water_ticks = 0
        agent._defer_quiet = 0
        agent._drop_hole_blocked = False
        agent._drop_hole_cell = None
        agent._drop_junk_cell = None
        agent._drop_junk_items = {}
        agent._drop_undone = 0
        agent._drop_open_pending = False
        agent._drop_pos = None
        agent._held_ticks = 0
        agent._drop_heading = None
        agent._heading = None
        agent._chest_blocked = False
        agent._furnace_blocked = False
        agent._furnace_contents = {}
        agent._furnace_occupied = False
        agent._blocked_cell = None
        agent._chest_above = None
        agent._chest_above_name = None
        agent._portal_blocked = []
        agent._frame_complete = False
        agent._refused_frame = set()
        agent._frame_names = {}
        agent._enter_intent_ticks = 0
        agent._nether_entered = False
        agent._nether_travel = 0.0
        agent._nether_last_pos = None
        agent._nether_ticks = 0
        agent._nether_arrival = None
        agent._last_dimension = None
        agent._nether_gate = None
        agent._gate_read = False
        agent._gate_scanned = None
        agent._powder_stowed = False
        agent._barter_attempts = 0
        agent._end_portal_active = False
        agent._stronghold_estimated = False
        agent._stronghold_frame = None
        agent._frame_relocates = 0
        agent._powder_exhausted = False
        agent._powder_cells = []
        agent._powder_bank = 0
        agent._frame_eyes = 0
        agent._explore_stalls = 0
        agent._portal_lit = False
        agent.furnace_pos = None
        agent.smoker_pos = None
        agent.chest_pos = None
        agent._extra_chests = []
        agent._chests_full = set()
        agent._overflow_no_support = set()
        agent._placement_refused = set()
        agent._banked_stores = ()
        agent.banked = {}
        agent.base = None
        agent.surface = None
        agent.build_site = None
        agent._base_adopted = False
        agent._portal_base_scanned = None
        agent.log = []
        return agent

    def test_remembers_the_foothold_the_swim_timed_out_on(self) -> None:
        agent = self._agent()
        agent._note_rescue(
            self._Action("escape_water", "navigate", {"x": -1, "y": 34, "z": 281}),
            False, self.STOPPED)
        self.assertEqual(agent._rescue_skip, {(-1, 34, 281)})

    def test_ignores_success_other_labels_tools_and_codes(self) -> None:
        agent = self._agent()
        cell = {"x": 1, "y": 2, "z": 3}
        agent._note_rescue(self._Action("escape_water", "navigate", cell), True, self.STOPPED)
        agent._note_rescue(self._Action("explore", "navigate", cell), False, self.STOPPED)
        agent._note_rescue(self._Action("escape_water", "collect_block", cell), False, self.STOPPED)
        agent._note_rescue(self._Action("escape_water", "navigate", cell), False,
                           "[NAVIGATION_TARGET_UNSUPPORTED] no footing")
        self.assertEqual(agent._rescue_skip, set())

    def test_inject_hands_the_set_to_the_state(self) -> None:
        agent = self._agent()
        agent._rescue_skip = {(-1, 34, 281)}
        self.assertEqual(agent._inject(gs()).rescue_skip, frozenset({(-1, 34, 281)}))

    def test_the_next_swim_aims_at_the_other_foothold(self) -> None:
        # End to end, to the run115 block: the stopped walk writes the cell off, `_inject` carries
        # it, and the rescue now climbs to the dry ground above the pocket instead of diving.
        agent = self._agent()
        agent._note_rescue(
            self._Action("escape_water", "navigate", {"x": -1, "y": 34, "z": 281}),
            False, self.STOPPED)
        state = gs(in_water=True, on_ground=False, pos=(-0.5, 62.4, 281.5))
        state.rescue_ground = {
            "stone": [BlockHit("stone", "stone", -1, 33, 281, 29.4, above="cave_air")],
            "cobblestone": [BlockHit("cobblestone", "cobblestone", 4, 70, 281, 8.0, above="air")],
        }
        action = resolve("escape_water", agent._inject(state))
        self.assertEqual(action.tool, "navigate")
        self.assertEqual((action.args["x"], action.args["y"], action.args["z"]), (4, 71, 281))


class LavaWalkTest(unittest.TestCase):
    """A lava body the bot has already stood beside is not walked to again.

    Live, run143 it63-78: `approach_lava` picked the nearest body out of pouring reach; arriving at
    its stance put that body in reach and the next tick sent the bot back to the other one -- 94
    ticks hopping between two stances 5.6 blocks apart beside the same two flows, ten obsidian
    still owed. The walk's own memory is what breaks the hop.
    """

    class _Action:
        def __init__(self, label: str, tool: str, args: dict | None = None) -> None:
            self.label = label
            self.tool = tool
            self.args = args or {}

    def _agent(self) -> Agent:
        agent = Agent.__new__(Agent)
        agent._slept_at_stronghold = False
        agent._end_entered = False
        agent._dragon_slain = False
        agent._powder_stowed = False
        agent._end_portal_cell = None
        agent._lava_walked = {}
        return agent

    def test_records_the_stance_a_walk_ended_on(self) -> None:
        agent = self._agent()
        agent._note_lava_walk(
            self._Action("approach_lava", "navigate", {"x": -66, "y": 8, "z": -72}), True)
        self.assertEqual(agent._lava_walked, {(-66, 8, -72): LAVA_WALK_COOLDOWN})

    def test_a_failed_walk_is_not_a_stance_the_bot_reached(self) -> None:
        agent = self._agent()
        agent._note_lava_walk(
            self._Action("approach_lava", "navigate", {"x": 1, "y": 2, "z": 3}), False)
        self.assertEqual(agent._lava_walked, {})

    def test_only_the_walk_to_the_lava_counts(self) -> None:
        # `mine_obsidian` walks to the same kind of stance, but that tick ends in a pour: the
        # body is being worked, not merely visited.
        agent = self._agent()
        agent._note_lava_walk(self._Action("mine_obsidian", "navigate", {"x": 4, "y": 5, "z": 6}),
                             True)
        agent._note_lava_walk(self._Action("approach_lava", "collect_block", {"x": 7, "y": 8, "z": 9}),
                             True)
        self.assertEqual(agent._lava_walked, {})

    def test_the_stance_returns_when_the_cooldown_runs_out(self) -> None:
        # The walk digs, and a body the bot comes back to later may now show its source. The
        # stance is withheld for `LAVA_WALK_COOLDOWN` ticks, not written off for the run.
        agent = self._agent()
        agent._note_lava_walk(
            self._Action("approach_lava", "navigate", {"x": -66, "y": 8, "z": -72}), True)
        for _ in range(LAVA_WALK_COOLDOWN):
            agent._note_lava_walk(self._Action("explore", "navigate", {}), True)
        self.assertEqual(agent._lava_walked, {})


class LavaPoolRetireTest(unittest.TestCase):
    """A pool the lava walk keeps ending short of is retired, so the base work can run.

    Live, run213 it101-141: the `mine_obsidian` walk to (-130,67,-30) arrived a cell above the
    stance each time, `_at_pour_stance` refused the pour, and `go_home` took the next tick and
    walked the body back -- twenty round trips of ~24 blocks and no obsidian. Every action looked
    fine on its own, so neither `pour_skip` (a refused pour) nor `stance_skip` (a walk that did
    not move) ever fired. The count is per walk and per pool, and any obsidian gained starts it
    over: a pool that works must not be given up.
    """

    class _Action:
        def __init__(self, label: str, tool: str, args: dict | None = None) -> None:
            self.label = label
            self.tool = tool
            self.args = args or {}

    def _agent(self) -> Agent:
        agent = Agent.__new__(Agent)
        agent._slept_at_stronghold = False
        agent._end_entered = False
        agent._dragon_slain = False
        agent._powder_stowed = False
        agent._end_portal_cell = None
        agent._lava_tries = {}
        agent._lava_retired = {}
        agent.log = []
        return agent

    def _walk(self, agent: Agent, cell=(-130, 67, -30), label="mine_obsidian") -> None:
        x, y, z = cell
        agent._note_lava_tries(
            self._Action(label, "navigate", {"x": x, "y": y, "z": z}), {})

    def test_three_fruitless_walks_retire_the_pool(self) -> None:
        agent = self._agent()
        for _ in range(LAVA_POOL_RETIRE_AFTER - 1):
            self._walk(agent)
        self.assertEqual(agent._lava_retired, {})
        self._walk(agent)
        self.assertEqual(agent._lava_retired, {(-130, 67, -30): LAVA_POOL_RETIRE_TICKS})
        self.assertIn("lava_pool_retired", [e.get("reason") for e in agent.log])

    def test_obsidian_gained_starts_the_count_over(self) -> None:
        agent = self._agent()
        self._walk(agent)
        self._walk(agent)
        agent._note_lava_tries(self._Action("mine_obsidian", "collect_block", {}),
                               {"inventory_delta": {"obsidian": 1}})
        self.assertEqual(agent._lava_tries, {})
        self.assertEqual(agent._lava_retired, {})
        # Fresh strikes: two more walks do not retire the pool the gain proved.
        self._walk(agent)
        self._walk(agent)
        self.assertEqual(agent._lava_retired, {})

    def test_only_a_lava_walk_counts(self) -> None:
        agent = self._agent()
        for _ in range(LAVA_POOL_RETIRE_AFTER + 2):
            agent._note_lava_tries(self._Action("go_home", "navigate",
                                                {"x": 1, "y": 2, "z": 3}), {})
            agent._note_lava_tries(self._Action("mine_obsidian", "collect_block",
                                                {"block_name": "obsidian"}), {})
        self.assertEqual(agent._lava_tries, {})
        self.assertEqual(agent._lava_retired, {})

    def test_the_pool_returns_when_the_retirement_runs_out(self) -> None:
        # A countdown, not a lock: the walk digs, so the stance may be open on the next try.
        agent = self._agent()
        agent._lava_retired = {(-130, 67, -30): 2}
        agent._note_lava_tries(self._Action("explore", "navigate", {}), {})
        self.assertEqual(agent._lava_retired, {(-130, 67, -30): 1})
        agent._note_lava_tries(self._Action("explore", "navigate", {}), {})
        self.assertEqual(agent._lava_retired, {})


class TickRecordTest(unittest.TestCase):
    """The cell an action aimed at is written to the log.

    Live, run145: 79 `approach_lava` ticks bounced between two stances, and the log named neither
    cell. The orbit guard, the analyzer and anyone reading the run afterwards had to infer the
    target from the feet alone.
    """

    def test_the_action_target_is_in_the_log(self) -> None:
        import inspect
        src = inspect.getsource(Agent._verify)
        self.assertIn('"args": action.args', src)

    def test_a_march_records_whether_it_reached_ground(self) -> None:
        # A route-stopped `explore` walks 17 blocks without reaching any (run260 it198-203).
        # The server's chunk/biome answer has to ride into the delta so `progressed` - and with
        # it the stuck guard and the observer's loop rule - can tell a bounce from a march.
        import inspect
        src = inspect.getsource(Agent._verify)
        self.assertIn('delta["explore_reached"] = reached', src)


class StuckOfferTest(unittest.TestCase):
    """A label that keeps answering the identical refusal is withheld, so the fallback moves.

    Live, run16: `mine_obsidian` was the *only* candidate and the server refused it identically
    on 215 ticks; because the offer stayed non-empty, the last fallback (`explore`/`wait`) never
    had a turn and the run burned to the iteration limit. The guard catches the repeated refusal
    generically (run11's `go_home` and run14's `recover_drops` stalled the same way, each needing
    a bespoke latch) and hands the tick to the fallback.
    """

    REFUSAL = ("[NAVIGATION_TARGET_UNSUPPORTED] No usable footing was observed within 1 blocks "
               "of -187, -36, 18.")

    def _agent(self) -> Agent:
        agent = Agent.__new__(Agent)
        agent._slept_at_stronghold = False
        agent._end_entered = False
        agent._dragon_slain = False
        agent._powder_stowed = False
        agent._end_portal_cell = None
        agent.bed_pos = None
        agent._raised = []
        agent._pearl_wave_trips = 0
        agent._nether_landmarks = []
        agent._stuck_code = {}
        agent._stuck_reps = {}
        agent._stuck_off = {}
        agent._bed_base = None
        agent._bed_base_scanned = None
        agent._pour_skip = set()
        agent._stance_skip = set()
        agent._rescue_skip = set()
        agent._recover_written_off = set()
        agent._recover_unreachable = (None, 0)
        agent._boxed = (None, 0)
        agent._dig_out_tries = 0
        agent._water_ticks = 0
        agent._defer_quiet = 0
        agent._drop_hole_blocked = False
        agent._drop_hole_cell = None
        agent._drop_junk_cell = None
        agent._drop_junk_items = {}
        agent._drop_undone = 0
        agent._drop_open_pending = False
        agent._defer_quiet = 0
        agent._drop_pos = None
        agent._held_ticks = 0
        agent._drop_heading = None
        agent._heading = None
        agent._chest_blocked = False
        agent._furnace_blocked = False
        agent._furnace_contents = {}
        agent._furnace_occupied = False
        agent._blocked_cell = None
        agent._chest_above = None
        agent._chest_above_name = None
        agent._portal_blocked = []
        agent._frame_complete = False
        agent._refused_frame = set()
        agent._frame_names = {}
        agent._enter_intent_ticks = 0
        agent._nether_entered = False
        agent._nether_travel = 0.0
        agent._nether_last_pos = None
        agent._nether_ticks = 0
        agent._nether_arrival = None
        agent._last_dimension = None
        agent._nether_gate = None
        agent._gate_read = False
        agent._gate_scanned = None
        agent._powder_stowed = False
        agent._barter_attempts = 0
        agent._end_portal_active = False
        agent._stronghold_estimated = False
        agent._stronghold_frame = None
        agent._frame_relocates = 0
        agent._powder_exhausted = False
        agent._powder_cells = []
        agent._powder_bank = 0
        agent._frame_eyes = 0
        agent._explore_stalls = 0
        agent._portal_lit = False
        agent.furnace_pos = None
        agent.smoker_pos = None
        agent.chest_pos = None
        agent._extra_chests = []
        agent._chests_full = set()
        agent._overflow_no_support = set()
        agent._placement_refused = set()
        agent._banked_stores = ()
        agent.banked = {}
        agent.base = None
        agent.surface = None
        agent.build_site = None
        agent._base_adopted = False
        agent._portal_base_scanned = None
        agent.log = []
        return agent

    def test_withholds_the_label_after_repeated_identical_refusals(self) -> None:
        agent = self._agent()
        for _ in range(STUCK_REPEATS):
            agent._track_stuck("mine_obsidian", False, self.REFUSAL, False)
        self.assertEqual(agent._stuck_off.get("mine_obsidian"), STUCK_COOLDOWN)
        self.assertEqual([r["reason"] for r in agent.log], ["stuck_offer_dropped"])

    def test_progress_and_success_reset_the_run(self) -> None:
        agent = self._agent()
        agent._track_stuck("mine_obsidian", False, self.REFUSAL, False)
        agent._track_stuck("mine_obsidian", False, self.REFUSAL, True)  # the world moved on
        agent._track_stuck("mine_obsidian", False, self.REFUSAL, False)
        self.assertEqual(agent._stuck_reps.get("mine_obsidian"), 1)

    def test_a_delivering_tick_clears_the_escalation_count(self) -> None:
        # Live, run291: `eat_food` was withheld twice on a guard false positive, `_stall_dropped`
        # stayed at 2 for the rest of the run, and every later tick where eating resolved went to
        # System 2 or the ledger instead of to the meal - ten escalations while stew sat in the
        # pack and hunger fell to 5. A step that delivers has ended the impasse the count records.
        agent = self._agent()
        for _ in range(STUCK_REPEATS):
            agent._track_stuck("eat_food", False, "[EAT_FOOD_MISSING] no stew", False)
        self.assertEqual(agent._stall_dropped.get("eat_food"), 1)
        agent._track_stuck("eat_food", True, "", True,
                           {"inventory_delta": {"mushroom_stew": -1}, "food_delta": 6.0})
        self.assertNotIn("eat_food", agent._stall_dropped)

    def test_a_tick_that_only_walks_keeps_the_count(self) -> None:
        # The orbit guard's ping-pong succeeds and moves but brings nothing in, so its escalation
        # count survives the tick - the loop it paced is still there.
        agent = self._agent()
        agent._stall_dropped = {"explore": STALL_ESCALATE_REPEATS}
        agent._track_stuck("explore", True, "", True,
                           {"inventory_delta": {}, "food_delta": 0.0, "pos_delta": 4.0})
        self.assertEqual(agent._stall_dropped.get("explore"), STALL_ESCALATE_REPEATS)

    def test_a_different_code_restarts_the_run(self) -> None:
        agent = self._agent()
        agent._track_stuck("mine_obsidian", False, "[CODE_A] x", False)
        agent._track_stuck("mine_obsidian", False, "[CODE_B] x", False)
        self.assertEqual((agent._stuck_code.get("mine_obsidian"),
                          agent._stuck_reps.get("mine_obsidian")), ("CODE_B", 1))

    def test_each_label_keeps_its_own_run(self) -> None:
        agent = self._agent()
        agent._track_stuck("mine_obsidian", False, self.REFUSAL, False)
        agent._track_stuck("get_wood", False, self.REFUSAL, False)
        self.assertEqual(agent._stuck_reps, {"mine_obsidian": 1, "get_wood": 1})

    def test_a_withheld_label_does_not_hide_another_refusing_beside_it(self) -> None:
        # run17: while `build_portal` sat out its window the loop returned early for the whole
        # window, so `light_portal` refusing identically on every tick it got was never counted,
        # never withheld, and burned 150 ticks. Each label is now counted on its own.
        agent = self._agent()
        for _ in range(STUCK_REPEATS):
            agent._track_stuck("build_portal", False, self.REFUSAL, False)
        self.assertIn("build_portal", agent._stuck_off)
        for _ in range(STUCK_REPEATS):
            agent._track_stuck("light_portal", False, self.REFUSAL, False)
        self.assertIn("light_portal", agent._stuck_off)

    def test_the_window_expires_and_the_label_returns(self) -> None:
        agent = self._agent()
        for _ in range(STUCK_REPEATS):
            agent._track_stuck("mine_obsidian", False, self.REFUSAL, False)
        for _ in range(STUCK_COOLDOWN):
            agent._track_stuck("mine_obsidian", False, self.REFUSAL, False)
        self.assertEqual(agent._stuck_off, {})
        self.assertEqual([r["reason"] for r in agent.log][-1], "stuck_offer_restored")

    def test_inject_withholds_only_during_the_window(self) -> None:
        agent = self._agent()
        agent._stuck_off = {"mine_obsidian": 3}
        self.assertEqual(agent._inject(gs()).stuck_labels, frozenset({"mine_obsidian"}))
        agent._stuck_off = {}
        self.assertEqual(agent._inject(gs()).stuck_labels, frozenset())

    def test_candidates_drop_the_withheld_label_and_the_fallback_takes_over(self) -> None:
        # The run16 shape: `mine_obsidian` is the only candidate, so withholding it is what lets
        # the fallback own the tick instead of the run burning to the limit on the same call. The
        # empty base steps and full stone stack keep every other label out of the offer.
        g = _pond_state(cobblestone=20, furnace=1, water_bucket=1)
        g.base = (0, 63, 0)
        self.assertEqual(candidates(g), ["mine_obsidian"])
        g.stuck_labels = frozenset({"mine_obsidian"})
        self.assertEqual(candidates(g), ["explore"])


class DeferCooldownTest(unittest.IsolatedAsyncioTestCase):
    """A defer tick is a tick: the withhold window has to advance on it too.

    Live, run305: `explore`, `wait`, `go_home` and the rest of the ladder were withheld one after
    another on repeated refusals until `candidates()` was empty, and every tick after that
    deferred. The countdown that releases a withheld label ran only on the action-result path
    (`_track_stuck`), and a defer runs no action, so it never ticked down - the window froze, the
    labels never returned, and the loop answered 672 consecutive `no valid action` defers from one
    cell until the iteration limit. `_defer` now advances the window itself.
    """

    class _Log:
        def __init__(self) -> None:
            self.records: list = []

        def append(self, rec) -> None:
            self.records.append(rec)

    def _agent(self) -> Agent:
        agent = Agent.__new__(Agent)  # bypass __init__: no Laya, no MCP session
        agent.log = self._Log()
        agent.history = []
        agent.settings = Settings()
        # The default 10-iteration limit would end the run mid-window; this test is about the
        # withhold countdown, not the limit, so the run has to stay live across all the defers.
        agent.settings.loop.max_iterations = 10_000
        agent._stuck_off = {}
        agent._stuck_reps = {}
        agent._stuck_code = {}
        agent._defer_quiet = 0
        agent._held_ticks = 0
        agent._held_live = 0
        agent._body_busy = 0
        agent._still_ticks = 0
        agent._still_refusals = 0
        # The run keeps going, so the defer branch - the one that ticks the window - is the one
        # taken. The async collaborators are stubbed: none is what this test is about.
        agent._goal_reached = lambda g: False

        async def _noop(*args, **kwargs):
            return None

        async def _observe():
            return gs()

        agent._run_observer = _noop
        agent._rearm_policy = _noop
        agent._write_checkpoint = _noop
        agent._observe = _observe
        return agent

    def _defer_state(self, iteration: int) -> dict:
        return {
            "before": gs(),
            "iteration": iteration,
            "decision": Decision(None, deferred=True, candidates=[], note="no valid action"),
        }

    async def _defer_once(self, agent: Agent, iteration: int) -> None:
        with mock.patch("asyncio.sleep", new=mock.AsyncMock()):
            await agent._defer(self._defer_state(iteration))

    async def test_a_defer_tick_advances_the_withhold_window(self) -> None:
        # Before the fix `_defer` never touched `_stuck_off`, so this countdown would have sat at
        # 3 forever - the freeze that is the run305 deadlock.
        agent = self._agent()
        agent._stuck_off = {"mine_obsidian": 3}
        await self._defer_once(agent, 0)
        self.assertEqual(agent._stuck_off.get("mine_obsidian"), 2)

    async def test_the_window_expires_across_defer_ticks_and_the_label_returns(self) -> None:
        # The escape hatch the planner's fallback comment leans on: once every label is withheld
        # and the offer is empty, the window still runs out on the defers themselves and the
        # label comes back, so the loop can act again instead of deferring to the limit.
        agent = self._agent()
        agent._stuck_off = {"mine_obsidian": STUCK_COOLDOWN}
        for i in range(STUCK_COOLDOWN):
            await self._defer_once(agent, i)
        self.assertEqual(agent._stuck_off, {})
        restored = [r for r in agent.log.records
                    if r.get("reason") == "stuck_offer_restored"]
        self.assertEqual(len(restored), 1)
        self.assertEqual(restored[0]["label"], "mine_obsidian")


class RememberedHomeTest(unittest.IsolatedAsyncioTestCase):
    """A run that lost its base walks back to the chest it last kept.

    `base` is per-run state, so every restart loses it, and the two ways back are both bounded by
    what the world has loaded: the lit portal and the bed are found only within view distance. The
    bot died 300 m from home and the run answered by raising a second base and pouring a second
    portal (live, run47). The chest is the one anchor that is not a read of the world: the server
    keeps every container the bot opened in its own database, which outlives the death, the
    dimension change and the restart.
    """

    class _Read:
        def __init__(self, data):
            self.data = data
            self.text = None

    class _Mcp:
        def __init__(self, rows):
            self.rows = rows
            self.calls: list = []

        async def read(self, tool, args, why):
            self.calls.append((tool, args))
            payload = {"response": {"data": {"result": {"query": {
                "columns": ["block_x", "block_y", "block_z"], "rows": self.rows}}}}}
            return RememberedHomeTest._Read(payload)

    def _agent(self, **over):
        agent = Agent.__new__(Agent)  # bypass __init__: no Laya, no MCP session
        agent._slept_at_stronghold = False
        agent._end_entered = False
        agent._dragon_slain = False
        agent._powder_stowed = False
        agent._end_portal_cell = None
        agent.bed_pos = None
        agent._raised = []
        agent._pearl_wave_trips = 0
        agent._nether_landmarks = []
        agent.base = None
        agent.chest_pos = None
        agent._extra_chests = []
        agent._chests_full = set()
        agent._overflow_no_support = set()
        agent._placement_refused = set()
        agent._banked_stores = ()
        agent.banked = {}
        agent.furnace_pos = None
        agent.smoker_pos = None
        agent._home_anchor = None
        agent._home_ticks = 0
        agent.log = []
        for k, v in over.items():
            setattr(agent, k, v)
        return agent

    # The live run47 world: the chest at (229,62,224) beside a base at (226,63,222), seen from
    # (12,62,463) -- 300 m away, in a different dimension's worth of walking.
    ROWS = [[229, 62, 224]]

    async def test_a_lost_base_walks_the_bot_back_to_the_chest_it_kept(self) -> None:
        agent = self._agent()
        agent.mcp = self._Mcp(self.ROWS)
        await agent._walk_home_to_memory(gs(pos=(12.0, 62.0, 463.0),
                                            dimension="minecraft:overworld"))
        self.assertEqual(agent.chest_pos, (229, 62, 224))
        # The standing cell beside the chest: the same offset `place_chest` uses to put one there.
        self.assertEqual(agent.base, (229, 61, 225))
        self.assertEqual(agent._home_anchor, (229, 62, 224))

    async def test_the_read_happens_once_and_only_without_a_base(self) -> None:
        agent = self._agent()
        mcp = self._Mcp(self.ROWS)
        agent.mcp = mcp
        await agent._walk_home_to_memory(gs(pos=(12.0, 62.0, 463.0)))
        calls = len(mcp.calls)
        self.assertEqual(calls, 1)
        await agent._walk_home_to_memory(gs(pos=(13.0, 62.0, 463.0)))
        self.assertEqual(len(mcp.calls), calls)   # the base is set, so the rescue is done

    async def test_a_world_with_no_remembered_chest_is_left_alone(self) -> None:
        agent = self._agent()
        agent.mcp = self._Mcp([])
        await agent._walk_home_to_memory(gs(pos=(12.0, 62.0, 463.0)))
        self.assertIsNone(agent.base)
        self.assertIsNone(agent.chest_pos)
        self.assertIsNone(agent._home_anchor)

    async def test_the_nether_never_gets_an_overworld_base(self) -> None:
        # The remembered chest is in the Overworld. Guessing a base from a Nether position is how a
        # run ends up building where it cannot come back from.
        agent = self._agent()
        agent.mcp = self._Mcp(self.ROWS)
        await agent._walk_home_to_memory(gs(pos=(10.0, 65.0, 5.0),
                                            dimension="minecraft:the_nether"))
        self.assertIsNone(agent.base)
        self.assertEqual(agent.mcp.calls, [])

    async def test_a_failed_read_leaves_the_run_free_to_base_itself(self) -> None:
        class _Boom:
            async def read(self, *a):
                raise RuntimeError("ACTION_BUSY")
        agent = self._agent()
        agent.mcp = _Boom()
        await agent._walk_home_to_memory(gs(pos=(12.0, 62.0, 463.0)))
        self.assertIsNone(agent.base)

    def test_arriving_retires_the_guess_so_the_real_anchor_can_be_named(self) -> None:
        # The base was guessed from a chest. Keeping it would pour the frame plane at a cell no
        # scan ever checked; dropping it puts the lit portal and the bed back in reach.
        agent = self._agent(_home_anchor=(229, 62, 224), _home_ticks=HOME_ANCHOR_TICKS)
        agent.base = (229, 61, 225)
        agent._settle_home_anchor(gs(pos=(229.5, 61.0, 225.5), base=(229, 61, 225)))
        self.assertIsNone(agent.base)
        self.assertIsNone(agent._home_anchor)

    def test_the_chest_survives_the_guess_being_retired(self) -> None:
        # The chest is a real observation, not part of the guess: it is the one thing this anchor
        # got right, and `stow_surplus`/`stow_blaze_powder` need it to be the real one.
        agent = self._agent(_home_anchor=(229, 62, 224), _home_ticks=HOME_ANCHOR_TICKS)
        agent.base = (229, 61, 225)
        agent.chest_pos = (229, 62, 224)
        agent._extra_chests = []
        agent._chests_full = set()
        agent._overflow_no_support = set()
        agent._placement_refused = set()
        agent._banked_stores = ()
        agent.banked = {}
        agent._settle_home_anchor(gs(pos=(229.5, 61.0, 225.5), base=(229, 61, 225)))
        self.assertEqual(agent.chest_pos, (229, 62, 224))

    def test_a_walk_that_never_arrives_gives_up_instead_of_stalling_forever(self) -> None:
        agent = self._agent(_home_anchor=(229, 62, 224), _home_ticks=1)
        agent.base = (229, 61, 225)
        agent._settle_home_anchor(gs(pos=(12.0, 62.0, 463.0), base=(229, 61, 225)))
        self.assertIsNone(agent.base)
        self.assertEqual([r["reason"] for r in agent.log], ["home_anchor_given_up"])

    def test_the_window_ticks_down_while_the_bot_is_still_walking(self) -> None:
        agent = self._agent(_home_anchor=(229, 62, 224), _home_ticks=HOME_ANCHOR_TICKS)
        agent.base = (229, 61, 225)
        agent._settle_home_anchor(gs(pos=(12.0, 62.0, 463.0), base=(229, 61, 225)))
        self.assertEqual(agent._home_ticks, HOME_ANCHOR_TICKS - 1)
        self.assertEqual(agent.base, (229, 61, 225))

    def test_a_new_base_drops_a_chest_stranded_at_the_base_it_moved_off(self) -> None:
        # run100: `_walk_home_to_memory` seeded `chest_pos` from a previous run's chest 322 blocks
        # away, the guess was given up (`_settle_home_anchor`) and `establish_base` raised a fresh
        # base. The stranded chest must not keep `_chest_ready` true at the new base, or no chest is
        # ever built there and `stow_surplus` walks the pack back to a phantom cell.
        agent = self._agent(_bed_base=None, _furnace_blocked=False, base=(-57, 70, 44),
                            chest_pos=(265, 72, 207), _chests_full={(265, 72, 207)},
                            _banked_stores=(((265, 72, 207), "rotten_flesh", 43),),
                            banked={"rotten_flesh": 43})
        agent._adopt_homebase(gs())
        self.assertIsNone(agent.chest_pos)
        self.assertEqual(agent._banked_stores, ())
        self.assertEqual(agent.banked, {})
        self.assertEqual(agent._chests_full, set())

    def test_a_chest_within_reach_of_the_base_is_kept(self) -> None:
        # The real network: the main chest beside the base at `(bx, by+1, bz+1)` and an overflow at
        # the far end of `STORAGE_SITES`. Both sit inside `ADOPT_CHEST_RADIUS`, so neither strands.
        agent = self._agent(_bed_base=None, _furnace_blocked=False, base=(-57, 70, 44),
                            chest_pos=(-57, 71, 45), _extra_chests=[(-55, 71, 48)])
        agent._adopt_homebase(gs())
        self.assertEqual(agent.chest_pos, (-57, 71, 45))
        self.assertEqual(agent._extra_chests, [(-55, 71, 48)])


class IdleOfferGuardTest(unittest.TestCase):
    """A step that keeps succeeding at nothing is dropped like any other unending offer.

    `_track_stuck` counts refusals and `_track_wander` counts walking that arrives nowhere. Neither
    sees a step the server reports as *succeeded* while the world does not change: live, run54, the
    bot standing in the Nether's arrival portal where the rescue owns the tick outright, and
    `leave_portal` answered ok 299 times in four minutes without moving a centimetre - the target
    cell is one step out and the call succeeds where it stands. 299 iterations, no refusals, no
    walking, nothing.
    """

    class _Delta(dict):
        pass

    def _agent(self):
        agent = Agent.__new__(Agent)  # bypass __init__: no Laya, no MCP session
        agent._slept_at_stronghold = False
        agent._end_entered = False
        agent._dragon_slain = False
        agent._powder_stowed = False
        agent._end_portal_cell = None
        agent.bed_pos = None
        agent._raised = []
        agent._pearl_wave_trips = 0
        agent._nether_landmarks = []
        agent._stuck_off = {}
        agent._idle_reps = {}
        agent._idle_wait_reps = {}
        agent.log = []
        return agent

    @staticmethod
    def _nothing() -> dict:
        return {"inventory_delta": {}, "armor_delta": [], "offhand_delta": [],
                "food_delta": 0, "pos_delta": 0, "phase_changed": False,
                "dimension_changed": False}

    def _some_change(self, **over) -> dict:
        d = self._nothing()
        d.update(over)
        return d

    def test_three_successful_ticks_that_change_nothing_drop_the_label(self) -> None:
        agent = self._agent()
        for _ in range(IDLE_REPEATS):
            agent._track_idle("leave_portal", self._nothing())
        self.assertEqual(agent._stuck_off.get("leave_portal"), STUCK_COOLDOWN)
        self.assertEqual([r["reason"] for r in agent.log], ["idle_offer_dropped"])

    def test_one_tick_that_moved_the_bot_is_not_an_idle_tick(self) -> None:
        # A short walk is progress even under the two blocks `place_bed` counts, so the position
        # is compared exactly rather than by a threshold.
        agent = self._agent()
        for _ in range(IDLE_REPEATS + 2):
            agent._track_idle("leave_portal", self._some_change(pos_delta=1.0))
        self.assertEqual(agent._stuck_off, {})

    def test_a_run_of_idle_ticks_broken_by_one_change_starts_over(self) -> None:
        agent = self._agent()
        agent._track_idle("leave_portal", self._nothing())
        agent._track_idle("leave_portal", self._nothing())
        agent._track_idle("leave_portal", self._some_change(inventory_delta={"beef": 1}))
        self.assertEqual(agent._idle_reps, {})
        for _ in range(IDLE_REPEATS):
            agent._track_idle("leave_portal", self._nothing())
        self.assertIn("leave_portal", agent._stuck_off)

    def test_each_kind_of_change_clears_the_count(self) -> None:
        for delta in (self._some_change(armor_delta=["helmet"]),
                      self._some_change(offhand_delta=["shield"]),
                      self._some_change(food_delta=4),
                      self._some_change(pos_delta=2.0),
                      self._some_change(phase_changed=True),
                      self._some_change(dimension_changed=True)):
            agent = self._agent()
            agent._track_idle("go_home", self._nothing())
            agent._track_idle("go_home", delta)
            self.assertEqual(agent._idle_reps, {}, delta)

    def test_the_steps_that_exist_to_pass_time_are_not_dropped(self) -> None:
        # A lull really does change nothing. Dropping these would end the run's waiting with
        # nothing to do instead of waiting - the opposite of what the guard is for. The no-change
        # streak is still counted (for the escalation path), but the label stays on the offer.
        for label in PASS_TIME_LABELS:
            agent = self._agent()
            for _ in range(IDLE_REPEATS * 3):
                agent._track_idle(label, self._nothing())
            self.assertEqual(agent._stuck_off, {}, label)
            self.assertNotIn(label, agent._stall_dropped)
            self.assertEqual(agent._idle_wait_reps.get(label), IDLE_REPEATS * 3, label)

    def test_a_pass_time_streak_is_cleared_by_a_change_or_a_different_label(self) -> None:
        # Only a genuine run of the same lull builds toward the escalation: a tick that changed
        # something re-arms it, and so does any other label running in between.
        agent = self._agent()
        for _ in range(5):
            agent._track_idle("wait", self._nothing())
        self.assertEqual(agent._idle_wait_reps, {"wait": 5})
        agent._track_idle("wait", self._some_change(pos_delta=3.0))
        self.assertEqual(agent._idle_wait_reps, {})
        for _ in range(4):
            agent._track_idle("wait", self._nothing())
        agent._track_idle("mine_coal", self._nothing())
        self.assertEqual(agent._idle_wait_reps, {})

    def test_the_clock_turning_alone_does_not_re_arm_a_lull(self) -> None:
        # run279 it0-29: the bot held at the stronghold frame for the night sleep, and the day/night
        # flip at it4, it16 and it26 reset the streak every time it neared IDLE_ESCALATE_REPEATS, so
        # the pass-time escalation - the only path out of a run that waits forever - never fired.
        # A phase flip is what the wait is waiting for, not progress.
        agent = self._agent()
        for _ in range(IDLE_ESCALATE_REPEATS):
            agent._track_idle("wait", self._some_change(phase_changed=True))
        self.assertEqual(agent._idle_wait_reps, {"wait": IDLE_ESCALATE_REPEATS})
        self.assertEqual(agent._stuck_off, {})      # the label itself is still not withheld
        # A flip that comes with real movement is still a change.
        agent._track_idle("wait", self._some_change(phase_changed=True, pos_delta=2.0))
        self.assertEqual(agent._idle_wait_reps, {})

    def test_a_label_already_withheld_is_not_counted_again(self) -> None:
        # Same reasoning as the other two guards: while the offer leaves a label out, its ticks
        # say nothing about it.
        agent = self._agent()
        agent._stuck_off["leave_portal"] = STUCK_COOLDOWN
        for _ in range(IDLE_REPEATS * 2):
            agent._track_idle("leave_portal", self._nothing())
        self.assertEqual(agent._idle_reps, {})


class WanderGuardTest(unittest.TestCase):
    """An action that walks a long way and ends where it started is withheld from the offer.

    `_track_stuck` reads refusal codes, so it cannot see this: a wandering action *succeeds*, and
    the position moves every tick, so nothing looked stuck. Live, run43 and run45 each spent an
    action walking 459 blocks to finish 17 from the start -- 27 walked per block gained -- and the
    run managed six decisions in ten minutes while the bot visibly shuffled on the spot.
    """

    class _Res:
        def __init__(self, travelled=None, net=None, ok=True, data=True):
            self.ok = ok
            self.data = {}
            if data and travelled is not None:
                self.data = {"terminal": {"output": {"progress": {
                    "distanceTravelledBlocks": travelled,
                    "distanceFromStartBlocks": net,
                    "current": {"dimension": "minecraft:overworld", "x": 77.5, "z": 183.5},
                }}}}
            self.text = "collected 6x iron_ore"
            if not data and travelled is not None:
                # The server prints the same two numbers into the result text
                # (`formatProgress`), and a client must not depend on the payload keeping its
                # shape: this is the live run43 pair, 458.9 walked and 16.6 net.
                self.text = (f"### Final progress\n**Travel:** {travelled} blocks, including "
                             f"0 during reflexes. **Distance from start:** "
                             f"{'unavailable' if net is None else f'{net} blocks'}.")

    def _agent(self):
        agent = Agent.__new__(Agent)  # bypass __init__: no Laya, no MCP session
        agent._slept_at_stronghold = False
        agent._end_entered = False
        agent._dragon_slain = False
        agent._powder_stowed = False
        agent._end_portal_cell = None
        agent.bed_pos = None
        agent._raised = []
        agent._pearl_wave_trips = 0
        agent._nether_landmarks = []
        agent._wander_reps = {}
        agent._stuck_off = {}
        agent.log = []
        return agent

    def test_withholds_after_two_walks_that_arrive_nowhere(self) -> None:
        agent = self._agent()
        agent._track_wander("mine_iron", self._Res(458.9, 16.6))   # live run43
        self.assertEqual(agent._stuck_off, {})                      # one is not yet a pattern
        self.assertEqual(agent._wander_reps, {"mine_iron": 1})
        agent._track_wander("mine_iron", self._Res(245.5, 24.2))   # live run43
        self.assertEqual(agent._stuck_off.get("mine_iron"), STUCK_COOLDOWN)
        self.assertEqual([r["reason"] for r in agent.log], ["wander_offer_dropped"])

    def test_a_walk_that_gets_somewhere_is_left_alone(self) -> None:
        # The east-west Nether march, live run43: 609 walked, 396 net. It is a long walk, and it
        # is progress; withholding it would break the search that depends on it.
        agent = self._agent()
        for _ in range(5):
            agent._track_wander("explore", self._Res(608.8, 396.1))
        self.assertEqual(agent._stuck_off, {})
        self.assertEqual(agent._wander_reps, {})

    def test_a_short_walk_is_never_wandering(self) -> None:
        # Crafting and smelting walk a few blocks at most. The floor keeps them out of the count
        # entirely, so no allowlist of labels is needed to exempt actions that do not travel.
        agent = self._agent()
        for _ in range(5):
            agent._track_wander("craft_item", self._Res(WANDER_WALK - 1, 0.0))
        self.assertEqual(agent._stuck_off, {})

    def test_the_nether_exit_is_not_wander_guarded(self) -> None:
        # run127 it13-22: two exit walks of 35 blocks each, both toward the gate, read out as
        # 346.4 walked / 35.0 net - the ratio this guard is built for, because the combat reflex
        # keeps derailing the path. Fifteen ticks without `leave_nether` left `explore` as the
        # only Nether offer, the bot walked deeper into the fortress and died with eight rods.
        agent = self._agent()
        nether = gs(pos=(-110.2, 48.0, 79.3), dimension="minecraft:the_nether")
        for _ in range(WANDER_REPEATS + 2):
            agent._track_wander("leave_nether", self._Res(346.4, 35.0), nether)
        self.assertEqual(agent._stuck_off, {})
        self.assertEqual(agent._wander_reps, {})

    def test_the_exit_is_guarded_once_the_crossing_is_made(self) -> None:
        # The exemption is about where the bot is, not about the label. Home in the Overworld, a
        # `leave_nether` that walks 459 blocks and arrives 17 back is a wander like any other.
        agent = self._agent()
        home = gs(pos=(-197.0, 47.0, -98.0), dimension="minecraft:overworld")
        for _ in range(WANDER_REPEATS):
            agent._track_wander("leave_nether", self._Res(458.9, 16.6), home)
        self.assertEqual(agent._stuck_off.get("leave_nether"), STUCK_COOLDOWN)

    def test_one_walk_that_arrives_starts_the_run_over(self) -> None:
        agent = self._agent()
        agent._track_wander("mine_iron", self._Res(458.9, 16.6))
        agent._track_wander("mine_iron", self._Res(20.0, 18.0))
        self.assertEqual(agent._wander_reps, {})

    def test_a_tick_that_collected_is_not_a_wander(self) -> None:
        # Live, run208 it17: `hunt_enderman` walked 134.2 blocks and ended 15.8 from its start -
        # 8.5 walked for every block of net, past the ratio floor - and the same tick landed two
        # ender pearls. A hunt's job is the pearl, not the distance, so the streak must not fill:
        # two such ticks never take the pearl hunt off the offer.
        agent = self._agent()
        haul = {"inventory_delta": {"ender_pearl": 2, "netherrack": -23}}
        for _ in range(WANDER_REPEATS + 1):
            agent._track_wander("hunt_enderman", self._Res(134.2, 15.8), None, haul)
        self.assertEqual(agent._wander_reps, {})
        self.assertEqual(agent._stuck_off, {})
        self.assertEqual(agent.log, [])

    def test_a_worn_or_held_piece_counts_as_a_yield_too(self) -> None:
        agent = self._agent()
        agent._track_wander("hunt_blaze", self._Res(458.9, 16.6), None,
                            {"armor_delta": ["golden_helmet"]})
        self.assertEqual(agent._wander_reps, {})
        agent._track_wander("hunt_blaze", self._Res(458.9, 16.6), None,
                            {"offhand_delta": ["shield"]})
        self.assertEqual(agent._wander_reps, {})

    def test_a_tick_that_gives_items_away_is_still_a_wander(self) -> None:
        # Only a gain is a yield - the reading the orbit guard already applies (run145: 39 of 79
        # `approach_lava` ticks carried a delta that was a loss, junk dropped or a meal eaten). A
        # walk that hands three cobblestone away has not got anywhere, and the ratio still owns it.
        agent = self._agent()
        loss = {"inventory_delta": {"cobblestone": -3}}
        for _ in range(WANDER_REPEATS):
            agent._track_wander("explore", self._Res(458.9, 16.6), None, loss)
        self.assertEqual(agent._stuck_off.get("explore"), STUCK_COOLDOWN)

    def test_no_progress_reported_is_not_evidence(self) -> None:
        # Not every action reports progress, and a read or a refusal carries none. That is not a
        # reason to withhold anything.
        agent = self._agent()
        for _ in range(4):
            agent._track_wander("mine_iron", self._Res())
        self.assertEqual(agent._stuck_off, {})
        self.assertEqual(agent._wander_reps, {})

    def test_a_withheld_label_is_not_counted_again(self) -> None:
        # Same reasoning as the refusal guard: while the offer leaves a label out, its ticks say
        # nothing about it, and counting them would extend the window on the bot's own silence.
        agent = self._agent()
        agent._stuck_off["mine_iron"] = STUCK_COOLDOWN
        agent._track_wander("mine_iron", self._Res(458.9, 16.6))
        agent._track_wander("mine_iron", self._Res(458.9, 16.6))
        self.assertEqual(agent._wander_reps, {})

    def test_the_window_is_a_countdown_and_the_offer_takes_the_label_back(self) -> None:
        agent = self._agent()
        for _ in range(WANDER_REPEATS):
            agent._track_wander("mine_iron", self._Res(458.9, 16.6))
        agent._stuck_reps = {}
        agent._stuck_code = {}
        agent._track_stuck("smelt_iron", True, "", False)   # any tick ticks the window down
        self.assertEqual(agent._stuck_off.get("mine_iron"), STUCK_COOLDOWN - 1)
        agent._stuck_off["mine_iron"] = 1
        agent._track_stuck("smelt_iron", True, "", False)
        self.assertEqual(agent._stuck_off, {})

    def test_the_net_floor_is_the_walked_over_ratio(self) -> None:
        # The floor is `walked / WANDER_RATIO`: exactly on it counts as arriving, a block under
        # it counts as a shamble. Both calls walk the same distance, so the ratio alone decides.
        agent = self._agent()
        at = WANDER_WALK / WANDER_RATIO
        agent._track_wander("explore", self._Res(WANDER_WALK, at))
        self.assertEqual(agent._wander_reps, {})
        agent._track_wander("explore", self._Res(WANDER_WALK, at - 1))
        self.assertEqual(agent._wander_reps, {"explore": 1})

    def test_the_same_walk_read_out_of_the_result_text_is_caught(self) -> None:
        # No progress in the payload at all: the numbers are still in the text, so the guard has
        # to fire on those too.
        agent = self._agent()
        for _ in range(WANDER_REPEATS):
            agent._track_wander("mine_iron", self._Res(458.9, 16.6, data=False))
        self.assertEqual(agent._stuck_off.get("mine_iron"), STUCK_COOLDOWN)

    def test_an_unavailable_distance_is_no_evidence(self) -> None:
        # The server prints "unavailable" when it could not sample the position. A walk with no
        # end point is not proof of a shamble.
        agent = self._agent()
        for _ in range(4):
            agent._track_wander("mine_iron", self._Res(458.9, None, data=False))
        self.assertEqual(agent._stuck_off, {})


class OrbitGuardTest(unittest.TestCase):
    """A step that moves every tick but keeps bouncing over the same cells is withheld.

    The cross-tick twin of the wander guard. A single `explore` tick walks only a few blocks
    straight, so its own travel-to-net ratio is fine and `_track_wander` never fires; the step
    succeeds and the position moves, so `_track_stuck` and `_track_idle` are blind too. Live,
    run112d it517-599: 83 straight `explore` ticks ping-ponging between (-450.5, 1757.6) and
    (-449.7, 1761.6), seven cells inside five blocks, every tick `progressed`, and the run ran out
    its budget there.
    """

    # The live ping-pong, (x, y, z): two cells about four blocks apart, visited alternately.
    CELL_A = (-450.5, 63.0, 1757.62)
    CELL_B = (-449.7, 63.0, 1761.64)

    def _agent(self):
        agent = Agent.__new__(Agent)  # bypass __init__: no Laya, no MCP session
        agent._slept_at_stronghold = False
        agent._end_entered = False
        agent._dragon_slain = False
        agent._powder_stowed = False
        agent._end_portal_cell = None
        agent.bed_pos = None
        agent._raised = []
        agent._pearl_wave_trips = 0
        agent._nether_landmarks = []
        agent._orbit_path = {}
        agent._stuck_off = {}
        agent.log = []
        return agent

    @staticmethod
    def _nothing() -> dict:
        return {"inventory_delta": {}, "armor_delta": [], "offhand_delta": [],
                "food_delta": 0, "pos_delta": 4.0, "phase_changed": False,
                "dimension_changed": False}

    def _pingpong(self, agent, label, n):
        for i in range(n):
            agent._track_orbit(label, self._nothing(),
                               self.CELL_A if i % 2 == 0 else self.CELL_B)

    def test_a_full_window_of_pingpong_drops_the_label(self) -> None:
        agent = self._agent()
        self._pingpong(agent, "explore", ORBIT_WINDOW)
        self.assertEqual(agent._stuck_off.get("explore"), STUCK_COOLDOWN)
        self.assertEqual([r["reason"] for r in agent.log], ["orbit_offer_dropped"])

    def test_the_window_has_to_fill_before_it_fires(self) -> None:
        agent = self._agent()
        self._pingpong(agent, "explore", ORBIT_WINDOW - 1)
        self.assertEqual(agent._stuck_off, {})

    def test_a_straight_march_is_left_alone(self) -> None:
        # Each tick steps a few blocks the same way, so the window walks far and ends far: the
        # frontier roam the pearl search depends on must pass.
        agent = self._agent()
        for i in range(ORBIT_WINDOW * 2):
            agent._track_orbit("explore", self._nothing(), (float(i * 4), 63.0, 0.0))
        self.assertEqual(agent._stuck_off, {})

    def test_a_window_that_never_walks_far_is_not_orbiting(self) -> None:
        # Tiny steps around one spot sum to under the walk floor; that is the idle guard's job,
        # not this one, so nothing here fires.
        agent = self._agent()
        for i in range(ORBIT_WINDOW * 2):
            agent._track_orbit("explore", self._nothing(),
                               (0.1 if i % 2 == 0 else 0.0, 63.0, 0.0))
        self.assertEqual(agent._stuck_off, {})

    def test_a_label_that_never_walks_is_not_orbiting(self) -> None:
        # Live, run291: every `eat_food` tick reported `pos_delta` 0.0 while the roam walked
        # hundreds of blocks between meals. The trail summed those gaps - 2207 walked, 384 net -
        # and withheld the meal twice, which sent the loop to System 2 eight times for a hunger
        # it was already fixing. A tick the label did not walk is not its orbit.
        agent = self._agent()
        for i in range(ORBIT_WINDOW * 2):
            delta = self._nothing()
            delta["pos_delta"] = 0.0
            delta["food_delta"] = 4.0
            agent._track_orbit("eat_food", delta,
                               self.CELL_A if i % 2 == 0 else self.CELL_B)
        self.assertEqual(agent._orbit_path, {})
        self.assertEqual(agent._stuck_off, {})
        self.assertEqual(agent.log, [])

    def test_a_label_that_walks_is_still_measured(self) -> None:
        # The exemption reads the label's own tick, not the label: the same ping-pong with a
        # `pos_delta` on every tick still fills the window and is withheld.
        agent = self._agent()
        self._pingpong(agent, "explore", ORBIT_WINDOW)
        self.assertEqual(agent._stuck_off.get("explore"), STUCK_COOLDOWN)

    def test_a_tick_that_gains_inventory_starts_the_window_over(self) -> None:
        # A bot working a vein bounces over a few cells too; a gained item is real progress,
        # however it moved, so the window resets and the gather is never read as orbiting.
        agent = self._agent()
        for i in range(ORBIT_WINDOW - 1):
            agent._track_orbit("mine_diamond", self._nothing(),
                               self.CELL_A if i % 2 == 0 else self.CELL_B)
        delta = self._nothing()
        delta["inventory_delta"] = {"diamond": 1}
        agent._track_orbit("mine_diamond", delta, self.CELL_B)
        self.assertEqual(agent._orbit_path, {})
        self.assertEqual(agent._stuck_off, {})

    def test_a_tick_that_only_spends_is_not_progress(self) -> None:
        # Live, run145: 79 `approach_lava` ticks hopped between two stances, and 39 of them
        # carried an inventory delta that was a loss - junk dropped, a meal eaten. The window
        # reset on those 39 times and the guard never filled.
        agent = self._agent()
        for i in range(ORBIT_WINDOW * 2):
            delta = self._nothing()
            delta["inventory_delta"] = {"cobblestone": -1}
            agent._track_orbit("approach_lava", delta,
                               self.CELL_A if i % 2 == 0 else self.CELL_B)
        self.assertEqual(agent._stuck_off.get("approach_lava"), STUCK_COOLDOWN)

    def test_a_dimension_crossing_starts_the_window_over(self) -> None:
        agent = self._agent()
        for i in range(ORBIT_WINDOW - 1):
            agent._track_orbit("leave_nether", self._nothing(),
                               self.CELL_A if i % 2 == 0 else self.CELL_B)
        delta = self._nothing()
        delta["dimension_changed"] = True
        agent._track_orbit("leave_nether", delta, self.CELL_B)
        self.assertEqual(agent._orbit_path, {})

    def test_the_steps_that_pass_time_are_exempt(self) -> None:
        for label in PASS_TIME_LABELS:
            agent = self._agent()
            self._pingpong(agent, label, ORBIT_WINDOW * 2)
            self.assertEqual(agent._stuck_off, {}, label)

    def test_a_withheld_label_is_not_counted_again(self) -> None:
        agent = self._agent()
        agent._stuck_off["explore"] = STUCK_COOLDOWN
        self._pingpong(agent, "explore", ORBIT_WINDOW * 2)
        self.assertEqual(agent._orbit_path, {})

    def test_no_position_is_no_evidence(self) -> None:
        agent = self._agent()
        for _ in range(ORBIT_WINDOW * 2):
            agent._track_orbit("explore", self._nothing(), None)
        self.assertEqual(agent._stuck_off, {})


class BounceGuardTest(unittest.TestCase):
    """A two-label ping-pong is invisible to every per-label guard, so it needs its own.

    Live, run227 it76-147: 72 ticks trading `explore` and `go_home` between (-49.5, 72, 176.5) and
    (-64.4, 70, 200.4) - 1886 blocks walked, nothing gained, five obsidian still owed. Each label's
    own trail is a single cell, so `_track_orbit` never sums to `ORBIT_WALK`; the step succeeds, so
    `_track_stuck` has no code, and the body moves, so `_track_idle` and `_track_wander` are blind.
    """

    # The live round trip: base and frontier cell, 28.25 blocks apart, visited alternately.
    CELL_A = (-49.48, 72.0, 176.46)
    CELL_B = (-64.37, 70.0, 200.38)

    def _agent(self):
        agent = Agent.__new__(Agent)  # bypass __init__: no Laya, no MCP session
        agent._slept_at_stronghold = False
        agent._end_entered = False
        agent._dragon_slain = False
        agent._powder_stowed = False
        agent._end_portal_cell = None
        agent.bed_pos = None
        agent._raised = []
        agent._pearl_wave_trips = 0
        agent._nether_landmarks = []
        agent._orbit_path = {}
        agent._bounce_trail = []
        agent._stuck_off = {}
        agent.log = []
        return agent

    @staticmethod
    def _nothing() -> dict:
        return {"inventory_delta": {}, "armor_delta": [], "offhand_delta": [],
                "food_delta": 0, "pos_delta": 28.25, "phase_changed": False,
                "dimension_changed": False}

    def _bounce(self, agent, n):
        for i in range(n):
            label = "explore" if i % 2 == 0 else "go_home"
            agent._track_bounce(label, self._nothing(),
                                self.CELL_A if i % 2 == 0 else self.CELL_B)

    def test_a_two_label_bounce_withholds_the_walk_home(self) -> None:
        agent = self._agent()
        self._bounce(agent, BOUNCE_WINDOW)
        self.assertEqual(agent._stuck_off.get("go_home"), STUCK_COOLDOWN)
        self.assertEqual([r["reason"] for r in agent.log], ["bounce_offer_dropped"])

    def test_the_per_label_guard_does_not_see_it(self) -> None:
        # The same 72 ticks through `_track_orbit`: each label's trail is one cell, so the guard
        # that was supposed to catch this never fills. This is why the bounce guard exists.
        agent = self._agent()
        for i in range(BOUNCE_WINDOW * 2):
            label = "explore" if i % 2 == 0 else "go_home"
            agent._track_orbit(label, self._nothing(),
                               self.CELL_A if i % 2 == 0 else self.CELL_B)
        self.assertEqual(agent._stuck_off, {})

    def test_the_window_has_to_fill_before_it_fires(self) -> None:
        agent = self._agent()
        self._bounce(agent, BOUNCE_WINDOW - 1)
        self.assertEqual(agent._stuck_off, {})

    def test_a_straight_march_is_left_alone(self) -> None:
        # Every tick steps further along the same heading: the window walks far and ends far, so
        # the frontier roam the obsidian search depends on passes.
        agent = self._agent()
        for i in range(BOUNCE_WINDOW * 2):
            agent._track_bounce("explore", self._nothing(), (float(i * 20), 72.0, 0.0))
        self.assertEqual(agent._stuck_off, {})

    def test_a_tick_that_gains_inventory_starts_the_window_over(self) -> None:
        agent = self._agent()
        for i in range(BOUNCE_WINDOW - 1):
            agent._track_bounce("mine_obsidian", self._nothing(),
                                self.CELL_A if i % 2 == 0 else self.CELL_B)
        delta = self._nothing()
        delta["inventory_delta"] = {"obsidian": 1}
        agent._track_bounce("mine_obsidian", delta, self.CELL_B)
        self.assertEqual(agent._bounce_trail, [])
        self.assertEqual(agent._stuck_off, {})

    def test_a_lull_that_changed_nothing_is_exempt(self) -> None:
        # A wait or a sleep that holds the body in place is a legitimate lull: it walks neither
        # toward the tether nor away from it, so it must not fill the window.
        still = self._nothing()
        still["pos_delta"] = 0.0
        for label in PASS_TIME_LABELS:
            agent = self._agent()
            for i in range(BOUNCE_WINDOW * 2):
                agent._track_bounce(label, still,
                                    self.CELL_A if i % 2 == 0 else self.CELL_B)
            self.assertEqual(agent._stuck_off, {}, label)

    def test_a_sleep_that_walks_is_in_the_window(self) -> None:
        # run269 it165-184: 20 ticks trading `go_home` and `sleep` between the base anchor and the
        # gate bed's footing. `sleep` is a pass-time label, and the guard used to clear the trail on
        # every one of them, so the window never filled and the tether home that made the round trip
        # was never withheld. A sleep that moved the body is a walk wearing a lull's name.
        agent = self._agent()
        for i in range(BOUNCE_WINDOW):
            agent._track_bounce("sleep" if i % 2 == 0 else "go_home", self._nothing(),
                                self.CELL_A if i % 2 == 0 else self.CELL_B)
        self.assertEqual(agent._stuck_off.get("go_home"), STUCK_COOLDOWN)

    def test_no_position_is_no_evidence(self) -> None:
        agent = self._agent()
        for _ in range(BOUNCE_WINDOW * 2):
            agent._track_bounce("explore", self._nothing(), None)
        self.assertEqual(agent._stuck_off, {})

    def test_the_guard_names_the_labels_it_withholds(self) -> None:
        # The offer is broken by the tether home, not by the walk out: withholding `explore` too
        # would leave the bot with nothing but `wait`.
        self.assertEqual(BOUNCE_LABELS, ("go_home",))


class FurnaceDrainReadTest(unittest.TestCase):
    """The look into the furnace is how the drain gets its item list, so it must be read.

    `collect_smelted` is two calls: an `inspect` to learn what is in the cell, then a `withdraw`
    of exactly that. The second call can only be built from the first one's answer, and the loop
    was clearing its own state on the successful inspect -- as if looking had emptied the furnace.
    So the step inspected on every tick, sent no `withdraw` at all, and the cook behind it met
    `[FURNACE_NOT_EMPTY]` again (live, run50: five successful `collect_smelted`, nothing drained,
    nothing in the pack).
    """

    ANSWER = {"response": {"data": {"state": "settled", "output": {
        "result": {"status": "succeeded", "container": {
            "blockName": "furnace", "slotCount": 3,
            "contents": [{"slot": 2, "item": "cooked_beef", "count": 1}]}}}}}}

    class _Res:
        def __init__(self, data):
            self.ok = True
            self.text = ""
            self.data = data

    class _Action:
        def __init__(self, label, tool, args=None):
            self.label = label
            self.tool = tool
            self.args = args or {}

    def _agent(self):
        agent = Agent.__new__(Agent)
        agent._slept_at_stronghold = False
        agent._end_entered = False
        agent._dragon_slain = False
        agent._powder_stowed = False
        agent._end_portal_cell = None
        agent.bed_pos = None
        agent._raised = []
        agent._pearl_wave_trips = 0
        agent._nether_landmarks = []
        agent._furnace_blocked = False
        agent._furnace_contents = {}
        agent._furnace_occupied = False
        agent.furnace_pos = None
        agent.smoker_pos = None
        agent.log = []
        return agent

    def _inspect(self, operation="inspect"):
        return self._Action("collect_smelted", "use_container", {"operation": operation,
                                                                "x": 229, "y": 62, "z": 222})

    def test_the_inspect_is_remembered_as_what_the_furnace_holds(self) -> None:
        agent = self._agent()
        agent._note_furnace(self._inspect(), True, "", self._Res(self.ANSWER))
        self.assertEqual(agent._furnace_contents, {"cooked_beef": 1})
        self.assertTrue(agent._furnace_occupied)

    def test_the_withdraw_empties_the_cell(self) -> None:
        agent = self._agent()
        agent._note_furnace(self._inspect(), True, "", self._Res(self.ANSWER))
        agent._note_furnace(self._inspect("withdraw"), True, "", self._Res({}))
        self.assertEqual(agent._furnace_contents, {})
        self.assertFalse(agent._furnace_occupied)

    def test_an_empty_window_leaves_the_furnace_marked_empty(self) -> None:
        agent = self._agent()
        agent._furnace_occupied = True
        empty = {"response": {"data": {"result": {"container": {
            "blockName": "furnace", "contents": []}}}}}
        agent._note_furnace(self._inspect(), True, "", self._Res(empty))
        self.assertFalse(agent._furnace_occupied)

    def test_a_refused_inspect_changes_nothing(self) -> None:
        agent = self._agent()
        agent._furnace_occupied = True
        agent._note_furnace(self._inspect(), False, "[CONTAINER_NOT_PRESENT] not a container")
        self.assertTrue(agent._furnace_occupied)
        self.assertEqual(agent._furnace_contents, {})

    def test_the_second_call_is_now_buildable_from_what_the_first_learned(self) -> None:
        # The end of the whole thing: after the inspect the state names the item, so `resolve`
        # produces a withdraw of it rather than another look.
        from mlaya.actions import candidates, resolve
        agent = self._agent()
        agent._note_furnace(self._inspect(), True, "", self._Res(self.ANSWER))
        agent.furnace_pos = (229, 62, 222)
        agent.smoker_pos = None
        state = gs(inventory={}, base=agent.furnace_pos, furnace_pos=agent.furnace_pos,
                   furnace_occupied=agent._furnace_occupied,
                   furnace_contents=dict(agent._furnace_contents))
        state.base_adopted = frozenset()
        state.pos = (229.5, 62.0, 222.5)
        a = resolve("collect_smelted", state)
        self.assertIsNotNone(a)
        self.assertEqual(a.tool, "use_container")
        self.assertEqual(a.args["operation"], "withdraw")
        self.assertEqual(a.args["items"], [{"item_name": "cooked_beef", "count": 1}])


class FrameCompleteLatchTest(unittest.TestCase):
    """A frame build the server answers `ok` to while spending nothing is not re-offered.

    Live, run25: the frame was finished but the pack still carried nine obsidian, so the
    "resume a partial frame" clause in `candidates` kept offering `build_portal`, and the server
    answered that no-op with a plain success - which resets `_track_stuck`, so no stuck guard ever
    dropped it. The policy chose it on 163 ticks in a row and the bot stood frozen at its own gate.
    `_note_build` reads the answer as "the frame already stands complete"; `candidates` steps over
    the build from then on and the lull work (bow, gold helmet, cobble, food) owns the tick.
    """

    class _Action:
        def __init__(self, label: str) -> None:
            self.label = label

    def _agent(self) -> Agent:
        agent = Agent.__new__(Agent)
        agent._slept_at_stronghold = False
        agent._end_entered = False
        agent._dragon_slain = False
        agent._powder_stowed = False
        agent._end_portal_cell = None
        agent.bed_pos = None
        agent._raised = []
        agent._pearl_wave_trips = 0
        agent._nether_landmarks = []
        agent._frame_complete = False
        agent._refused_frame = set()
        agent._frame_names = {}
        agent._enter_intent_ticks = 0
        agent._nether_entered = False
        agent._nether_travel = 0.0
        agent._nether_last_pos = None
        agent._nether_ticks = 0
        agent._nether_arrival = None
        agent._last_dimension = None
        agent._nether_gate = None
        agent._gate_read = False
        agent._gate_scanned = None
        agent._powder_stowed = False
        agent._barter_attempts = 0
        agent._end_portal_active = False
        agent._stronghold_estimated = False
        agent._stronghold_frame = None
        agent._frame_relocates = 0
        agent._powder_exhausted = False
        agent._powder_cells = []
        agent._powder_bank = 0
        agent._frame_eyes = 0
        agent._explore_stalls = 0
        agent._portal_lit = False
        agent.base = None
        agent.surface = None
        agent.chest_pos = None
        agent._extra_chests = []
        agent._chests_full = set()
        agent._overflow_no_support = set()
        agent._placement_refused = set()
        agent._banked_stores = ()
        agent.banked = {}
        agent.furnace_pos = None
        agent.smoker_pos = None
        agent.build_site = None
        agent._base_adopted = False
        agent._portal_base_scanned = None
        agent._portal_blocked = []
        agent._pour_skip = set()
        agent._stance_skip = set()
        agent._rescue_skip = set()
        agent._stuck_off = {}
        agent._recover_written_off = set()
        agent._recover_unreachable = (None, 0)
        agent._boxed = (None, 0)
        agent._dig_out_tries = 0
        agent._bed_base = None
        agent._bed_base_scanned = None
        agent._water_ticks = 0
        agent._defer_quiet = 0
        agent._drop_hole_blocked = False
        agent._drop_hole_cell = None
        agent._drop_junk_cell = None
        agent._drop_junk_items = {}
        agent._drop_undone = 0
        agent._drop_open_pending = False
        agent._defer_quiet = 0
        agent._drop_pos = None
        agent._held_ticks = 0
        agent._drop_heading = None
        agent._heading = None
        agent._chest_blocked = False
        agent._furnace_blocked = False
        agent._furnace_contents = {}
        agent._furnace_occupied = False
        agent._blocked_cell = None
        agent._chest_above = None
        agent._chest_above_name = None
        return agent

    def test_a_build_that_spends_nothing_latches_the_frame_complete(self) -> None:
        agent = self._agent()
        agent._note_build(self._Action("build_portal"), True, {"inventory_delta": {}})
        self.assertTrue(agent._frame_complete)
        # The loop hands the latch to the state, where `candidates`/`resolve` read it.
        self.assertTrue(agent._inject(gs()).frame_complete)

    def test_a_build_that_places_blocks_is_not_the_latch(self) -> None:
        agent = self._agent()
        agent._note_build(self._Action("build_portal"), True,
                          {"inventory_delta": {"obsidian": -2, "cobblestone": -1}})
        self.assertFalse(agent._frame_complete)
        self.assertFalse(agent._inject(gs()).frame_complete)

    def test_only_a_successful_build_portal_latches_it(self) -> None:
        agent = self._agent()
        agent._note_build(self._Action("mine_obsidian"), True, {"inventory_delta": {}})
        agent._note_build(self._Action("build_portal"), False, {"inventory_delta": {}})
        self.assertFalse(agent._frame_complete)

    def test_the_state_names_which_nether_trip_the_bot_is_on(self) -> None:
        # The phase sentence in front of every prompt has to describe the trip the body is really
        # making: the rod haul, or the pearl wave that follows it (run220 read "killing blazes for
        # blaze rods" on a tick whose only candidate was `search_enderman`).
        agent = self._agent()
        agent._powder_stowed = True
        down = agent._inject(gs(dimension="minecraft:the_nether",
                                inventory={"ender_pearl": 6}))
        self.assertEqual(down.nether_trip, "pearls")
        agent._powder_stowed = False
        down = agent._inject(gs(dimension="minecraft:the_nether",
                                inventory={"blaze_rod": 9}))
        self.assertEqual(down.nether_trip, "rods")

    def test_the_plane_read_latches_a_finished_frame(self) -> None:
        # The build that finishes the frame *spends* its obsidian, so `_note_build` does not latch
        # (that is the no-op build only). The plane read is what proves it finished, and it must
        # latch too: the read goes blank once the bot roams off the base and the chunks unload, and
        # a frame read back as unbuilt reopened the obsidian chain (live run97 it142-145, 290 m out).
        agent = self._agent()
        agent.base = (-197, -47, -98)
        agent._frame_names = {cell: "obsidian"
                              for cell in perception.frame_obsidian_cells(agent.base)}
        self.assertTrue(agent._inject(gs()).frame_complete)
        self.assertTrue(agent._frame_complete)

    def test_a_partial_plane_read_does_not_latch(self) -> None:
        agent = self._agent()
        agent.base = (-197, -47, -98)
        agent._frame_names = {cell: "obsidian"
                              for cell in perception.frame_obsidian_cells(agent.base)[:-1]}
        self.assertFalse(agent._inject(gs()).frame_complete)
        self.assertFalse(agent._frame_complete)

    def test_a_frame_that_lost_obsidian_unlatches(self) -> None:
        # run103: the build spent its ten obsidian at it114 and the plane read latched the frame
        # complete on the next tick; by it191 two of those cells were air again (the pack had
        # picked the two blocks back up at it140). With the latch still set `candidates` stepped
        # over `build_portal`, `light_portal` refused on the same read, and the bot `wait`ed at
        # its own gate with two obsidian in the pack for fifty ticks.
        agent = self._agent()
        agent.base = (-181, 64, 101)
        cells = perception.frame_obsidian_cells(agent.base)
        agent._frame_complete = True
        agent._frame_names = {cell: "obsidian" for cell in cells}
        for cell in cells[2:4]:
            agent._frame_names[cell] = "air"
        self.assertFalse(agent._inject(gs()).frame_complete)
        self.assertFalse(agent._frame_complete)

    def test_the_unlatch_reopens_the_build_with_the_two_blocks_left(self) -> None:
        agent = self._agent()
        agent.base = (-181, 64, 101)
        cells = perception.frame_obsidian_cells(agent.base)
        agent._frame_complete = True
        agent._frame_names = {cell: "obsidian" for cell in cells}
        for cell in cells[2:4]:
            agent._frame_names[cell] = "air"
        g = agent._inject(gs(base=agent.base, pos=(-181.5, 65.0, 101.5), offhand="shield",
                             inventory={"obsidian": 2, "cobblestone": 58, "flint_and_steel": 1},
                             tools={"pickaxe": "diamond", "sword": "diamond"},
                             armor={slot: {"item": f"diamond_{slot}"}
                                    for slot in ("helmet", "chestplate", "leggings", "boots")}))
        self.assertIn("build_portal", candidates(g))

    def test_a_blank_plane_read_keeps_the_latch(self) -> None:
        # The run97 protection stays: a bot roaming off the base reads the plane blank, and a
        # frame read back as unbuilt reopened the obsidian chain 290 m out. A read that names
        # nothing is not the frame talking about itself, so it cannot undo the latch.
        agent = self._agent()
        agent.base = (-197, -47, -98)
        agent._frame_complete = True
        agent._frame_names = {}
        self.assertTrue(agent._inject(gs()).frame_complete)

    def test_an_all_air_plane_read_keeps_the_latch(self) -> None:
        # No obsidian named in the plane at all: nothing here says "our frame is short", so the
        # latch holds and the lull work keeps the tick instead of a rebuild that cannot fill.
        agent = self._agent()
        agent.base = (-197, -47, -98)
        agent._frame_complete = True
        agent._frame_names = {cell: "air"
                             for cell in perception.frame_obsidian_cells(agent.base)}
        self.assertTrue(agent._inject(gs()).frame_complete)


class FrameRefusalTest(unittest.TestCase):
    """A frame cell the build refused is remembered and cleared with an explicit dig.

    `build_structure` cannot dig a container in a frame cell in place: the movement policy
    refuses a break it was not asked for. The build then reports the cell refused on every
    attempt, the frame never closes, and `light_portal` answers `[PORTAL_NO_FRAME]` forever
    (live, run27: run26's furnace stood on the new base's frame corner). `_note_frame_cells`
    reads the cell from the answer so `clear_frame` can dig it with a `collect_block` -- the
    explicit break the policy does allow.
    """

    class _Action:
        def __init__(self, label: str, **args) -> None:
            self.label = label
            self.args = args

    def _agent(self) -> Agent:
        agent = Agent.__new__(Agent)
        agent._slept_at_stronghold = False
        agent._end_entered = False
        agent._dragon_slain = False
        agent._powder_stowed = False
        agent._end_portal_cell = None
        agent.bed_pos = None
        agent._raised = []
        agent._pearl_wave_trips = 0
        agent._nether_landmarks = []
        agent.base = None
        agent.surface = None
        agent.chest_pos = None
        agent._extra_chests = []
        agent._chests_full = set()
        agent._overflow_no_support = set()
        agent._placement_refused = set()
        agent._banked_stores = ()
        agent.banked = {}
        agent.furnace_pos = None
        agent.smoker_pos = None
        agent.build_site = None
        agent._base_adopted = False
        agent._bed_base = None
        agent._bed_base_scanned = None
        agent._pour_skip = set()
        agent._stance_skip = set()
        agent._rescue_skip = set()
        agent._stuck_off = {}
        agent._recover_written_off = set()
        agent._recover_unreachable = (None, 0)
        agent._boxed = (None, 0)
        agent._dig_out_tries = 0
        agent._drop_hole_blocked = False
        agent._drop_hole_cell = None
        agent._drop_junk_cell = None
        agent._drop_junk_items = {}
        agent._drop_undone = 0
        agent._drop_open_pending = False
        agent._defer_quiet = 0
        agent._drop_pos = None
        agent._held_ticks = 0
        agent._drop_heading = None
        agent._heading = None
        agent._chest_blocked = False
        agent._furnace_blocked = False
        agent._furnace_contents = {}
        agent._furnace_occupied = False
        agent._blocked_cell = None
        agent._chest_above = None
        agent._chest_above_name = None
        agent._portal_blocked = []
        agent._frame_complete = False
        agent._refused_frame = set()
        agent._frame_names = {}
        agent._enter_intent_ticks = 0
        agent._nether_entered = False
        agent._nether_travel = 0.0
        agent._nether_last_pos = None
        agent._nether_ticks = 0
        agent._nether_arrival = None
        agent._last_dimension = None
        agent._nether_gate = None
        agent._gate_read = False
        agent._gate_scanned = None
        agent._nether_ticks = 0
        agent._powder_stowed = False
        agent._barter_attempts = 0
        agent._end_portal_active = False
        agent._stronghold_estimated = False
        agent._stronghold_frame = None
        agent._frame_relocates = 0
        agent._powder_exhausted = False
        agent._powder_cells = []
        agent._powder_bank = 0
        agent._frame_eyes = 0
        agent._explore_stalls = 0
        agent._portal_lit = False
        agent._water_ticks = 0
        agent._defer_quiet = 0
        return agent

    _REFUSAL = ("[BUILD_INCOMPLETE] 1 cell still wrong: 1 were refused (229,62,222: movement "
                "policy prohibits breaking this block).")

    def test_a_refused_frame_cell_is_remembered(self) -> None:
        agent = self._agent()
        agent._note_frame_cells(self._Action("build_portal"), False, self._REFUSAL)
        self.assertEqual(agent._refused_frame, {(229, 62, 222)})

    def test_the_cell_rides_into_the_state_with_its_name(self) -> None:
        agent = self._agent()
        agent._note_frame_cells(self._Action("build_portal"), False, self._REFUSAL)
        agent._frame_names = {(229, 62, 222): "furnace"}
        state = agent._inject(gs(base=(228, 62, 222)))
        self.assertEqual(state.refused_frame, ((229, 62, 222),))
        self.assertEqual(state.frame_names, {(229, 62, 222): "furnace"})

    def test_a_refusal_for_another_reason_is_not_remembered(self) -> None:
        agent = self._agent()
        agent._note_frame_cells(self._Action("build_portal"), False,
                                "[BUILD_INCOMPLETE] 1 cell still wrong: 1 were refused (5,6,7: no route).")
        self.assertEqual(agent._refused_frame, set())

    def test_a_finished_build_clears_the_list(self) -> None:
        agent = self._agent()
        agent._note_frame_cells(self._Action("build_portal"), False, self._REFUSAL)
        agent._note_frame_cells(self._Action("build_portal"), True, "")
        self.assertEqual(agent._refused_frame, set())

    def test_clearing_one_cell_drops_only_that_cell(self) -> None:
        agent = self._agent()
        agent._note_frame_cells(
            self._Action("build_portal"), False,
            "[BUILD_INCOMPLETE] 2 cells still wrong: 2 were refused "
            "(229,62,222: movement policy prohibits breaking this block), "
            "(229,66,222: movement policy prohibits breaking this block).")
        agent._note_frame_cells(self._Action("clear_frame", x=229, y=62, z=222), True, "")
        self.assertEqual(agent._refused_frame, {(229, 66, 222)})


class RecoverWriteOffTest(unittest.TestCase):
    """A recovery walk that reaches the death site and finds nothing is not retried.

    Live, run14: `pick_up_items(recover_death_items)` answered `[NO_MATCHING_ITEMS]` at the site
    on every tick while `recover_drops` owned the tick for the whole 300 s window; the bot stood
    there for 40 + 77 ticks, over half the run, instead of resuming the tech tree. The answer is
    definitive (the 16 m scan around the site found nothing), so the site is written off.
    """

    class _Action:
        def __init__(self, label: str) -> None:
            self.label = label

    def _agent(self) -> Agent:
        agent = Agent.__new__(Agent)
        agent._slept_at_stronghold = False
        agent._end_entered = False
        agent._dragon_slain = False
        agent._powder_stowed = False
        agent._end_portal_cell = None
        agent.bed_pos = None
        agent._raised = []
        agent._pearl_wave_trips = 0
        agent._nether_landmarks = []
        agent._recover_written_off = set()
        agent._recover_unreachable = (None, 0)
        agent._boxed = (None, 0)
        agent._dig_out_tries = 0
        agent._pour_skip = set()
        agent._stance_skip = set()
        agent._rescue_skip = set()
        agent._stuck_code = {}
        agent._stuck_reps = {}
        agent._stuck_off = {}
        agent._bed_base = None
        agent._bed_base_scanned = None
        agent._drop_hole_blocked = False
        agent._drop_hole_cell = None
        agent._drop_junk_cell = None
        agent._drop_junk_items = {}
        agent._drop_undone = 0
        agent._drop_open_pending = False
        agent._defer_quiet = 0
        agent._drop_pos = None
        agent._held_ticks = 0
        agent._drop_heading = None
        agent._heading = None
        agent._chest_blocked = False
        agent._furnace_blocked = False
        agent._furnace_contents = {}
        agent._furnace_occupied = False
        agent._blocked_cell = None
        agent._chest_above = None
        agent._chest_above_name = None
        agent._portal_blocked = []
        agent._frame_complete = False
        agent._refused_frame = set()
        agent._frame_names = {}
        agent._enter_intent_ticks = 0
        agent._nether_entered = False
        agent._nether_travel = 0.0
        agent._nether_last_pos = None
        agent._nether_ticks = 0
        agent._nether_arrival = None
        agent._last_dimension = None
        agent._nether_gate = None
        agent._gate_read = False
        agent._gate_scanned = None
        agent._powder_stowed = False
        agent._barter_attempts = 0
        agent._end_portal_active = False
        agent._stronghold_estimated = False
        agent._stronghold_frame = None
        agent._frame_relocates = 0
        agent._powder_exhausted = False
        agent._powder_cells = []
        agent._powder_bank = 0
        agent._frame_eyes = 0
        agent._explore_stalls = 0
        agent._portal_lit = False
        agent.base = None
        agent.chest_pos = None
        agent._extra_chests = []
        agent._chests_full = set()
        agent._overflow_no_support = set()
        agent._placement_refused = set()
        agent._banked_stores = ()
        agent.banked = {}
        agent.furnace_pos = None
        agent.smoker_pos = None
        agent.build_site = None
        agent._base_adopted = False
        agent.surface = None
        return agent

    def test_a_site_found_empty_is_written_off(self) -> None:
        agent = self._agent()
        agent._note_recover(gs(death_pos=(41.45, -22.0, -113.5)),
                            self._Action("recover_drops"), False,
                            "[NO_MATCHING_ITEMS] No matching loaded dropped items were observed.")
        self.assertEqual(agent._recover_written_off, {(41, -22, -114)})

    def test_a_missing_death_record_is_written_off(self) -> None:
        agent = self._agent()
        agent._note_recover(gs(death_pos=(1.0, 2.0, 3.0)),
                            self._Action("recover_drops"), False,
                            "[NO_RECORDED_DEATH] No retained death is available.")
        self.assertEqual(agent._recover_written_off, {(1, 2, 3)})

    def test_ignores_success_other_labels_and_other_failures(self) -> None:
        agent = self._agent()
        death = gs(death_pos=(1.0, 2.0, 3.0))
        # A successful walk (the gear was picked up) must not be written off.
        agent._note_recover(death, self._Action("recover_drops"), True, "[NO_MATCHING_ITEMS]")
        # Only the recovery label; a gather failure with a matching-looking text is ignored.
        agent._note_recover(death, self._Action("get_wood"), False, "[NO_MATCHING_ITEMS]")
        # A transient failure the walk can retry is not final.
        agent._note_recover(death, self._Action("recover_drops"), False,
                            "[RECOVERY_SITE_UNREACHABLE] no route")
        # No death pos to key on: nothing to write off.
        agent._note_recover(gs(), self._Action("recover_drops"), False, "[NO_MATCHING_ITEMS]")
        self.assertEqual(agent._recover_written_off, set())

    def test_inject_hands_the_set_to_the_state(self) -> None:
        agent = self._agent()
        agent._recover_written_off = {(1, 2, 3)}
        self.assertEqual(agent._inject(gs()).recover_written_off, frozenset({(1, 2, 3)}))

    def test_a_site_unreachable_again_and_again_is_written_off(self) -> None:
        # run90: 231 walks from (182.5, 72, 179.5) to a site 50 m off, all
        # `[RECOVERY_SITE_UNREACHABLE]`, until the death record went stale.
        agent = self._agent()
        death = gs(death_pos=(228.74, 72.0, 156.7))
        refused = "[RECOVERY_SITE_UNREACHABLE] no path found after 2 ms compute"
        for _ in range(RECOVER_UNREACHABLE_REPEATS - 1):
            agent._note_recover(death, self._Action("recover_drops"), False, refused)
        # A reflex interruption between them neither counts nor starts over.
        agent._note_recover(death, self._Action("recover_drops"), False,
                            "[HOSTILE_CONTACT] fight response for skeleton#1")
        self.assertEqual(agent._recover_written_off, set())
        agent._note_recover(death, self._Action("recover_drops"), False, refused)
        self.assertEqual(agent._recover_written_off, {(228, 72, 156)})

    def test_a_new_death_site_starts_the_count_over(self) -> None:
        agent = self._agent()
        refused = "[RECOVERY_SITE_UNREACHABLE] no route"
        for _ in range(RECOVER_UNREACHABLE_REPEATS - 1):
            agent._note_recover(gs(death_pos=(1.0, 2.0, 3.0)), self._Action("recover_drops"),
                                False, refused)
        agent._note_recover(gs(death_pos=(9.0, 2.0, 3.0)), self._Action("recover_drops"),
                            False, refused)
        self.assertEqual(agent._recover_written_off, set())

    def test_the_next_tick_stops_offering_the_walk(self) -> None:
        # End to end: the failed walk writes the site off, `_inject` carries it, and the same
        # death is no longer offered (the whole point -- the tech tree resumes instead).
        agent = self._agent()
        g = gs(pos=(41.0, -22.0, -113.0), death_pos=(41.45, -22.0, -113.5),
               last_death_age_s=12.0, dimension="overworld", death_dim="overworld")
        agent._note_recover(g, self._Action("recover_drops"), False,
                            "[NO_MATCHING_ITEMS] No matching loaded dropped items were observed.")
        injected = agent._inject(g)
        self.assertNotIn("recover_drops", candidates(injected))
        self.assertIsNone(resolve("recover_drops", injected))


class BuildSiteSurfaceGateTest(unittest.IsolatedAsyncioTestCase):
    """`_scan_build_site` only proposes a base site on open surface ground.

    A scan taken on a cave floor proposes the floor itself: `flat_build_site` cannot tell that the
    `air` over a mined tunnel is not open sky, which is how run9 anchored its base 89 m down. The
    scan therefore waits until `surface_up` has brought the bot out.
    """

    @staticmethod
    def _geared(**kw) -> GameState:
        g = gs(inventory={"crafting_table": 1, **kw.pop("inventory", {})}, **kw)
        g.tools = {"pickaxe": "diamond", "sword": "diamond"}
        g.armor = {s: {"item": f"diamond_{s}"}
                   for s in ("helmet", "chestplate", "leggings", "boots")}
        g.offhand = "shield"
        return g

    def _agent(self) -> Agent:
        agent = Agent.__new__(Agent)
        agent._slept_at_stronghold = False
        agent._end_entered = False
        agent._dragon_slain = False
        agent._powder_stowed = False
        agent._end_portal_cell = None
        agent.bed_pos = None
        agent._raised = []
        agent._pearl_wave_trips = 0
        agent._nether_landmarks = []
        agent.base = None
        agent.build_site = None
        agent._build_site_scanned = None
        agent.mcp = object()  # any real read would touch this and blow up
        return agent

    async def test_no_scan_before_the_surface_is_known(self) -> None:
        agent = self._agent()
        await agent._scan_build_site(self._geared(pos=(-47.5, -15.0, 4.6)))
        self.assertIsNone(agent._build_site_scanned)

    async def test_no_scan_on_a_deep_cave_floor(self) -> None:
        agent = self._agent()
        g = self._geared(pos=(-47.5, -15.0, 4.6))
        g.surface = (-47, 74, 4)
        await agent._scan_build_site(g)
        self.assertIsNone(agent._build_site_scanned)


class SurfaceNoteTest(unittest.TestCase):
    """`_note_surface` learns the surface cell `surface_up` needs to stand on.

    A height-less `navigate` is the only surface probe the client has: an unambiguous column
    resolves and walks the bot out, an ambiguous one stops with `[NAVIGATION_HEIGHT_REQUIRED]` and
    names the surface. `_at_surface` then gates `establish_base` -- a mined tunnel's `air` overhead
    cannot be told from sky (live, run9: the base landed at y=-16 under a y=73 surface).
    """

    class _Action:
        def __init__(self, label: str, args: dict) -> None:
            self.label = label
            self.args = args

    def _agent(self) -> Agent:
        agent = Agent.__new__(Agent)
        agent._slept_at_stronghold = False
        agent._end_entered = False
        agent._dragon_slain = False
        agent._powder_stowed = False
        agent._end_portal_cell = None
        agent.bed_pos = None
        agent._raised = []
        agent._pearl_wave_trips = 0
        agent._nether_landmarks = []
        agent.surface = None
        agent._surface_wet = set()
        return agent

    def test_a_resolved_probe_records_the_cell_it_walked_to(self) -> None:
        agent = self._agent()
        agent._note_surface(self._Action("surface_up", {"x": -47, "z": 4}), True, "", (-46.55, 74.0, 3.63))
        self.assertEqual(agent.surface, (-47, 74, 3))

    def test_an_ambiguous_probe_records_the_answered_height(self) -> None:
        agent = self._agent()
        text = ("[NAVIGATION_STOPPED] [NAVIGATION_HEIGHT_REQUIRED] Column -47, 4 has highest "
                "block podzol at y=73; observed standable feet heights: 74, -15, -54.")
        agent._note_surface(self._Action("surface_up", {"x": -47, "z": 4}), False, text, None)
        self.assertEqual(agent.surface, (-47, 74, 4))

    def test_a_failed_climb_keeps_the_cell_for_a_retry(self) -> None:
        # The climb carries a height; a failure on the way (a bad path, a timeout) must not throw
        # the known surface away -- the next tick retries the same climb.
        agent = self._agent()
        agent.surface = (-47, 74, 4)
        agent._note_surface(self._Action("surface_up", {"x": -47, "y": 74, "z": 4}), False,
                            "[NAVIGATION_STOPPED] could not reach", None)
        self.assertEqual(agent.surface, (-47, 74, 4))

    def test_other_labels_are_left_alone(self) -> None:
        agent = self._agent()
        agent._note_surface(self._Action("establish_base", {"x": -47, "z": 4}), True, "",
                            (-47.0, 74.0, 4.0))
        self.assertIsNone(agent.surface)

    def test_a_probe_that_found_the_body_on_the_top_floor_is_recorded(self) -> None:
        # Live, run285 it35,38,40,43 and run286 it1: the body stood at y=71 (and y=66) on the
        # grass its own column tops, the probe refused "already at the top" four times, and
        # `establish_base` never ran because only one learned cell counted as surface. The refusal
        # names the column and its top floor; the body never moved, so the position the tick
        # observed is the proof.
        agent = self._agent()
        text = ("[NAVIGATION_STOPPED] Pathfinder stopped: [NAVIGATION_HEIGHT_REQUIRED] Column "
                "-137, -12 has highest block grass_block at y=70; observed standable feet "
                "heights: 71, 37, -1, -25, -53.")
        agent._note_surface(self._Action("surface_up", {"x": -137, "z": -12}), False, text,
                            (-136.35, 71.0, -11.53))
        self.assertEqual(agent._surface_top, {(-137, -12): 71})

    def test_a_body_below_the_named_top_floor_is_not_out(self) -> None:
        # The refusal names the column's top floor; a body five blocks under it is still in the
        # cave and the next tick has to climb.
        agent = self._agent()
        text = ("[NAVIGATION_STOPPED] [NAVIGATION_HEIGHT_REQUIRED] Column -47, 4 has highest "
                "block podzol at y=73; observed standable feet heights: 74, -15, -54.")
        agent._note_surface(self._Action("surface_up", {"x": -47, "z": 4}), False, text,
                            (-47.5, -15.0, 4.6))
        self.assertEqual(agent._surface_top, {})

    def test_the_ground_floor_under_a_tree_canopy_is_out_too(self) -> None:
        # Live, run294 it5: the body stood at y=67 on the grass of a column whose top floor (74)
        # sits on acacia leaves - the refusal listed 67 as standable, but the old test only
        # trusted the maximum floor, so the column never counted as proved, `surface_up` kept
        # coming every tick, and it8 climbed the bot onto the leaves. The ground under a canopy
        # is open surface; a cave floor (-35) is far below the top and stays excluded.
        agent = self._agent()
        text = ("[NAVIGATION_STOPPED] Pathfinder stopped: [NAVIGATION_HEIGHT_REQUIRED] Column "
                "-142, 216 has highest block acacia_leaves at y=73; observed standable feet "
                "heights: 74, 67, -35.")
        agent._note_surface(self._Action("surface_up", {"x": -142, "z": 216}), False, text,
                            (-141.5, 67.0, 216.6))
        self.assertEqual(agent._surface_top, {(-142, 216): 67})

    def test_a_water_probe_remembers_the_column_it_failed_on(self) -> None:
        # Live, run142 it55-57: the probe of (5, -115) answered the same water refusal three
        # ticks running with the body never moving. The refusal names the column the server
        # looked at, and that is the one `surface_up` must never probe again.
        agent = self._agent()
        text = ("[NAVIGATION_STOPPED] Pathfinder stopped: [NAVIGATION_TARGET_WATER] The ground at "
                "5, -116 is water, and no dry ground the bot can stand on lies within 8 blocks of "
                "it; a ground target on a lake sends the bot to the lake bed.")
        agent._note_surface(self._Action("surface_up", {"x": 5, "z": -115}), False, text, None)
        self.assertEqual(agent._surface_wet, {(5, -116)})
        self.assertIsNone(agent.surface)

    def test_a_water_probe_falls_back_to_the_probe_target(self) -> None:
        # The refusal line is the server's wording; if it ever changes, the target the loop sent
        # is still the column that proved wet.
        agent = self._agent()
        agent._note_surface(self._Action("surface_up", {"x": -12, "z": 30}), False,
                            "[NAVIGATION_STOPPED] Pathfinder stopped: [NAVIGATION_TARGET_WATER]",
                            None)
        self.assertEqual(agent._surface_wet, {(-12, 30)})

    def test_a_water_probe_keeps_a_surface_learned_in_another_column(self) -> None:
        agent = self._agent()
        agent.surface = (-47, 74, 4)
        agent._note_surface(self._Action("surface_up", {"x": 5, "z": -115}), False,
                            "[NAVIGATION_TARGET_WATER] The ground at 5, -116 is water", None)
        self.assertEqual(agent.surface, (-47, 74, 4))
        self.assertEqual(agent._surface_wet, {(5, -116)})


class BaseAnchorRepairTest(unittest.TestCase):
    """A home base whose own ground was dug out is re-pinned to the ground the server reports.

    `go_home` navigates to `base.y + 1`; nothing re-checks the anchor against the live world once
    `establish_base` records it. Live, run11: the bot quarried its own base to open air, so the
    anchor kept the old surface height and every `go_home` answered
    `[NAVIGATION_TARGET_UNSUPPORTED] ... The ground in that column is at y=70.` for 230 further
    ticks. Re-pinning to that reported height heals it in one tick; a report that no longer moves
    the anchor drops the base so a fresh flat site is scanned.
    """

    class _Action:
        def __init__(self, label: str, args: dict) -> None:
            self.label = label
            self.args = args

    def _agent(self) -> Agent:
        agent = Agent.__new__(Agent)
        agent._slept_at_stronghold = False
        agent._end_entered = False
        agent._dragon_slain = False
        agent._powder_stowed = False
        agent._end_portal_cell = None
        agent.bed_pos = None
        agent._raised = []
        agent._pearl_wave_trips = 0
        agent._nether_landmarks = []
        agent.base = (419, 73, 594)
        agent.build_site = (419, 73, 594)
        agent._build_site_scanned = (419.0, 594.0)
        return agent

    _UNSUPPORTED = ("[NAVIGATION_TARGET_UNSUPPORTED] No usable footing was observed within 1 "
                    "blocks of 419, 74, 594. The ground in that column is at y=70. Choose an "
                    "observed supported height, or pass build: true to scaffold to this point "
                    "deliberately.")

    def test_the_anchor_is_repinned_to_the_reported_ground(self) -> None:
        agent = self._agent()
        agent._note_base(self._Action("go_home", {"x": 419, "y": 74, "z": 594}), False,
                         self._UNSUPPORTED)
        self.assertEqual(agent.base, (419, 70, 594))
        # The site is kept: only the height was wrong, so no re-scan is forced.
        self.assertEqual(agent.build_site, (419, 73, 594))

    def test_a_report_that_cannot_move_the_anchor_drops_the_base(self) -> None:
        agent = self._agent()
        agent.base = (419, 70, 594)
        agent._note_base(self._Action("go_home", {"x": 419, "y": 71, "z": 594}), False,
                         self._UNSUPPORTED)
        self.assertIsNone(agent.base)
        self.assertIsNone(agent.build_site)
        self.assertIsNone(agent._build_site_scanned)

    def test_a_refusal_at_another_column_leaves_the_base_alone(self) -> None:
        agent = self._agent()
        agent._note_base(self._Action("go_home", {"x": 413, "y": 58, "z": 601}), False,
                         self._UNSUPPORTED)
        self.assertEqual(agent.base, (419, 73, 594))

    def test_ignores_success_other_codes_and_unparseable_text(self) -> None:
        agent = self._agent()
        agent._note_base(self._Action("go_home", {"x": 419, "y": 74, "z": 594}), True,
                         self._UNSUPPORTED)
        agent._note_base(self._Action("go_home", {"x": 419, "y": 74, "z": 594}), False,
                         "[NAVIGATION_STOPPED] repeated_movement_failure")
        agent._note_base(self._Action("go_home", {"x": 419, "y": 74, "z": 594}), False,
                         "[NAVIGATION_TARGET_UNSUPPORTED] no height given")
        self.assertEqual(agent.base, (419, 73, 594))

    def test_no_base_yet_is_left_alone(self) -> None:
        agent = self._agent()
        agent.base = None
        agent._note_base(self._Action("establish_base", {"x": 419, "y": 74, "z": 594}), False,
                         self._UNSUPPORTED)
        self.assertIsNone(agent.base)


class EndFountainHeightTest(unittest.TestCase):
    """`position_end` re-aims at the ground the server names when the cell has no footing.

    Live, run321: the arena's centre column `(0, 64, 0)` has its ground at y=61, so every walk at
    the hardcoded height answered `[NAVIGATION_TARGET_UNSUPPORTED]` - 108 ticks aimed at air above
    the column while the fight never loaded. The refusal names the real height, so the next walk
    stands on ground+1 (the same read-the-server's-answer-back move as the base anchor above).
    """

    class _Action:
        def __init__(self, label: str, tool: str) -> None:
            self.label = label
            self.tool = tool

    _UNSUPPORTED = ("[NAVIGATION_TARGET_UNSUPPORTED] No usable footing was observed within 1 "
                    "blocks of 0, 64, 0. The ground in that column is at y=61. Choose an "
                    "observed supported height, or pass build: true to scaffold to this point "
                    "deliberately.")

    def _agent(self) -> Agent:
        agent = Agent.__new__(Agent)
        agent._end_fountain_y = None
        return agent

    def test_the_walk_re_aims_at_the_reported_ground(self) -> None:
        agent = self._agent()
        agent._note_end_fountain(self._Action("position_end", "navigate"), False,
                                 self._UNSUPPORTED)
        self.assertEqual(agent._end_fountain_y, 62)

    def test_success_other_labels_and_unparseable_text_leave_it_alone(self) -> None:
        agent = self._agent()
        agent._note_end_fountain(self._Action("position_end", "navigate"), True, self._UNSUPPORTED)
        agent._note_end_fountain(self._Action("explore", "navigate"), False, self._UNSUPPORTED)
        agent._note_end_fountain(self._Action("position_end", "navigate"), False,
                                 "[NAVIGATION_STOPPED] repeated_movement_failure")
        self.assertIsNone(agent._end_fountain_y)


class DropHoleTest(unittest.TestCase):
    """A drop whose disposal pit the terrain refuses falls back to the open ground.

    Live, obsidian run: the bot sat in a 1-wide tunnel with a nearly full pack and chose
    `drop_junk` on every tick, but each call answered `[DROP_HOLE_UNAVAILABLE]` (no adjacent
    terrain can be dug into a dry, enclosed pit), so the run stood still. The answer is a
    property of the ground, so the loop remembers it and drops without a pit from then on.
    """

    class _Action:
        def __init__(self, label: str) -> None:
            self.label = label
            self.tool = "drop_item"
            self.args: dict = {}

    def _agent(self) -> Agent:
        agent = Agent.__new__(Agent)
        agent._slept_at_stronghold = False
        agent._end_entered = False
        agent._dragon_slain = False
        agent._powder_stowed = False
        agent._end_portal_cell = None
        agent.bed_pos = None
        agent._raised = []
        agent._pearl_wave_trips = 0
        agent._nether_landmarks = []
        agent._drop_hole_blocked = False
        agent._drop_hole_cell = None
        agent._drop_junk_cell = None
        agent._drop_junk_items = {}
        agent._drop_undone = 0
        agent._drop_open_pending = False
        agent._defer_quiet = 0
        agent._drop_pos = None
        agent._held_ticks = 0
        agent._drop_heading = None
        agent._heading = None
        agent._chest_blocked = False
        agent._furnace_blocked = False
        agent._furnace_contents = {}
        agent._furnace_occupied = False
        agent.furnace_pos = None
        agent.smoker_pos = None
        agent._portal_blocked = []
        agent._frame_complete = False
        agent._refused_frame = set()
        agent._frame_names = {}
        agent._enter_intent_ticks = 0
        agent._nether_entered = False
        agent._nether_travel = 0.0
        agent._nether_last_pos = None
        agent._nether_ticks = 0
        agent._nether_arrival = None
        agent._last_dimension = None
        agent._nether_gate = None
        agent._gate_read = False
        agent._gate_scanned = None
        agent._powder_stowed = False
        agent._barter_attempts = 0
        agent._end_portal_active = False
        agent._stronghold_estimated = False
        agent._stronghold_frame = None
        agent._frame_relocates = 0
        agent._powder_exhausted = False
        agent._powder_cells = []
        agent._powder_bank = 0
        agent._frame_eyes = 0
        agent._explore_stalls = 0
        agent._portal_lit = False
        agent._blocked_cell = None
        agent._chest_above = None
        agent._chest_above_name = None
        agent.build_site = None
        agent._base_adopted = False
        agent._portal_base_scanned = None
        agent.surface = None
        return agent

    def test_the_drop_keeps_the_way_the_bot_walked(self) -> None:
        # The toss flies the way the bot faces, which is the way it last walked; the walk off
        # the drop reads that heading (run87: dug west, tossed west, stepped west into the pile).
        agent = self._agent()
        agent._drop_hole_blocked = True
        agent._drop_hole_cell = None
        agent._drop_junk_cell = None
        agent._drop_junk_items = {}
        agent._drop_undone = 0
        agent._note_heading((-59.5, 85.0, 44.5), (-93.5, 6.0, 35.3))
        agent._note_heading((-93.5, 6.0, 35.3), (-93.6, 6.0, 35.3))
        g = GameState()
        g.pos = (-93.5, 6.0, 35.3)
        agent._note_drop(self._Action("drop_junk"), True, "", g)
        hx, hz = agent._drop_heading
        self.assertLess(hx, -0.9)
        self.assertAlmostEqual(math.hypot(hx, hz), 1.0)

    def test_remembers_the_unavailable_pit(self) -> None:
        agent = self._agent()
        agent._note_drop(self._Action("drop_junk"), False,
                         "[DROP_HOLE_UNAVAILABLE] No adjacent terrain can be excavated into "
                         "a dry, enclosed disposal pit.")
        self.assertTrue(agent._drop_hole_blocked)

    def test_the_refused_pit_keeps_the_cell_it_was_refused_at(self) -> None:
        # The answer is the ground's at one cell, so the cell travels with it. Without it the latch
        # can only be the run's, which is how run117 carried one gravel pocket at (-86, 1, -339)
        # through 127 open-ground drops.
        agent = self._agent()
        g = GameState()
        g.pos = (-86.3, 1.0, -339.5)
        agent._note_drop(self._Action("drop_junk"), False,
                         "[DROP_HOLE_UNAVAILABLE] No adjacent terrain can be excavated into "
                         "a dry, enclosed disposal pit.", g)
        self.assertTrue(agent._drop_hole_blocked)
        self.assertEqual(agent._drop_hole_cell, (-86.3, 1.0, -339.5))

    def test_the_latch_holds_while_the_bot_stands_on_that_ground(self) -> None:
        agent = self._agent()
        agent._drop_hole_blocked = True
        agent._drop_hole_cell = (-86.3, 1.0, -339.5)
        agent._release_hole_memory((-85.9, 1.0, -340.2))
        self.assertTrue(agent._drop_hole_blocked)

    def test_the_latch_releases_once_the_bot_has_walked_on(self) -> None:
        # run117: the pit was refused at it88 in a gravel pocket at (-86, 1, -339); by it126 the
        # bot was digging deepslate thirty blocks away at (-82.7, -19, -363.6), where a pit was
        # never tried again for the rest of the run.
        agent = self._agent()
        agent._drop_hole_blocked = True
        agent._drop_hole_cell = (-86.3, 1.0, -339.5)
        agent._release_hole_memory((-82.7, -19.0, -363.6))
        self.assertFalse(agent._drop_hole_blocked)
        self.assertIsNone(agent._drop_hole_cell)

    def test_ignores_success_and_other_labels(self) -> None:
        agent = self._agent()
        agent._note_drop(self._Action("drop_junk"), True, "[DROP_HOLE_UNAVAILABLE]")
        agent._note_drop(self._Action("stow_surplus"), False, "[DROP_HOLE_UNAVAILABLE]")
        agent._note_drop(self._Action("drop_junk"), False, "[INVENTORY_FULL]")
        self.assertFalse(agent._drop_hole_blocked)

    def test_inject_hands_the_flag_to_the_state(self) -> None:
        agent = self._agent()
        agent.base = None
        agent.chest_pos = None
        agent._extra_chests = []
        agent._chests_full = set()
        agent._overflow_no_support = set()
        agent._placement_refused = set()
        agent._banked_stores = ()
        agent.banked = {}
        agent._pour_skip = set()
        agent._stance_skip = set()
        agent._rescue_skip = set()
        agent._stuck_code = {}
        agent._stuck_reps = {}
        agent._stuck_off = {}
        agent._bed_base = None
        agent._bed_base_scanned = None
        agent._recover_written_off = set()
        agent._recover_unreachable = (None, 0)
        agent._boxed = (None, 0)
        agent._dig_out_tries = 0
        agent._drop_hole_blocked = True
        agent._drop_hole_cell = None
        agent._drop_junk_cell = None
        agent._drop_junk_items = {}
        agent._drop_undone = 0
        agent._drop_open_pending = False
        agent._defer_quiet = 0
        agent._drop_pos = None
        agent._held_ticks = 0
        agent._drop_heading = None
        agent._heading = None
        self.assertTrue(agent._inject(gs()).drop_hole_blocked)


class DropUndoneTest(unittest.TestCase):
    """An open drop the bot walks back over is a drop that never happened.

    Live, run117: from it126 the bot shed its surplus at (-82.7, -19, -363.6), stepped three
    blocks off it, and the next tick walked back over the pile and carried all of it - 179
    cobblestone, 30 tuff, 17 cobbled deepslate. 115 of the run's 125 open drops came back within
    three ticks, and 257 of its 684 ticks went to dropping and walking off.
    """

    class _Action:
        def __init__(self, label: str) -> None:
            self.label = label
            self.tool = "drop_item"
            self.args: dict = {}

    CELL = (-82.7, -19.0, -363.6)
    BACK = (-82.5, -20.0, -363.5)
    DROPPED = {"cobblestone": 179, "cobbled_deepslate": 17, "tuff": 30, "diorite": 3}

    def _agent(self) -> Agent:
        agent = Agent.__new__(Agent)
        agent._slept_at_stronghold = False
        agent._end_entered = False
        agent._dragon_slain = False
        agent._powder_stowed = False
        agent._end_portal_cell = None
        agent.bed_pos = None
        agent._raised = []
        agent._drop_hole_blocked = True
        agent._drop_hole_cell = None
        agent._drop_open_pending = False
        agent._drop_pos = None
        agent._drop_heading = None
        agent._heading = None
        agent._step_away_fails = 0
        agent._drop_junk_cell = None
        agent._drop_junk_items = {}
        agent._drop_undone = 0
        agent._stuck_off = {}
        agent.log = []
        return agent

    def _shed(self, agent) -> None:
        agent._note_drop_undone(self._Action("drop_junk"), True,
                                {"inventory_delta": {k: -v for k, v in self.DROPPED.items()}},
                                self.CELL)

    def _walk_back(self, agent, pos=None) -> None:
        agent._note_drop_undone(self._Action("mine_diamond"), False,
                                {"inventory_delta": {"cobblestone": 179, "tuff": 30,
                                                    "cobbled_deepslate": 17, "diorite": 3}},
                                pos if pos is not None else self.BACK)

    def test_the_open_drop_is_remembered_with_what_went_out(self) -> None:
        agent = self._agent()
        self._shed(agent)
        self.assertEqual(agent._drop_junk_cell, self.CELL)
        self.assertEqual(agent._drop_junk_items, self.DROPPED)

    def test_the_walk_back_over_the_pile_is_an_undone_drop(self) -> None:
        agent = self._agent()
        self._shed(agent)
        self._walk_back(agent)
        self.assertEqual(agent._drop_undone, 1)
        self.assertIsNone(agent._drop_junk_cell)

    def test_a_few_blocks_mined_is_not_the_pile_coming_back(self) -> None:
        # The bot is standing on the vein, so a tick that picks up a handful of cobblestone is
        # the vein, not the pile it shed: only the amount that went out counts as it coming back.
        agent = self._agent()
        self._shed(agent)
        agent._note_drop_undone(self._Action("mine_diamond"), True,
                                {"inventory_delta": {"cobblestone": 7, "diorite": 1}}, self.BACK)
        self.assertEqual(agent._drop_undone, 0)
        self.assertEqual(agent._drop_junk_cell, self.CELL)

    def test_two_undone_drops_withhold_the_label(self) -> None:
        from mlaya.graph import DROP_UNDONE_GIVE_UP, STUCK_COOLDOWN
        agent = self._agent()
        for _ in range(DROP_UNDONE_GIVE_UP):
            self._shed(agent)
            self._walk_back(agent)
        self.assertEqual(agent._stuck_off.get("drop_junk"), STUCK_COOLDOWN)
        self.assertEqual(agent._drop_undone, 0)
        self.assertEqual(agent.log[-1]["reason"], "drop_undone_dropped")

    def test_one_undone_drop_does_not_withhold_it_yet(self) -> None:
        # The first pile may have been picked up by a path that had no way round it; only a spot
        # that undoes the drop twice in a row is given up on.
        agent = self._agent()
        self._shed(agent)
        self._walk_back(agent)
        self.assertNotIn("drop_junk", agent._stuck_off)

    def test_a_pit_drop_leaves_nothing_on_the_ground(self) -> None:
        agent = self._agent()
        agent._drop_hole_blocked = False
        agent._drop_junk_cell = self.CELL
        agent._drop_junk_items = dict(self.DROPPED)
        agent._drop_undone = 1
        agent._note_drop_undone(self._Action("drop_junk"), True,
                                {"inventory_delta": {"cobblestone": -179}}, self.CELL)
        self.assertIsNone(agent._drop_junk_cell)
        self.assertEqual(agent._drop_junk_items, {})
        self.assertEqual(agent._drop_undone, 0)

    def test_walking_away_from_the_pile_releases_it(self) -> None:
        # The junk left behind despawns; a bot that has moved on is not undoing anything, and the
        # count of undone drops starts over for the next spot it sheds at.
        agent = self._agent()
        self._shed(agent)
        agent._note_drop_undone(self._Action("explore"), True,
                                {"inventory_delta": {"cobblestone": 12}}, (-95.0, -19.0, -363.0))
        self.assertIsNone(agent._drop_junk_cell)
        self.assertEqual(agent._drop_undone, 0)


class ChestSupportTest(unittest.TestCase):
    """A refused chest cell is kept out; the chain closes only when no cell is left.

    Live, Nether run: the base stood on a narrow ledge, the cell beside it had no supporting
    block, and `place_chest` answered `[PLACE_NO_SUPPORT]` on every tick, so the run never
    reached the portal. That answer is a property of one cell, not of the ground beside the
    base: the picker names the next candidate, and only a refusal the loop cannot name a cell
    for -- the server chose the spot itself -- gives the chain up.
    """

    class _Action:
        def __init__(self, label: str) -> None:
            self.label = label
            self.tool = "place_block"
            self.args = {"block_name": "chest", "x": 1, "y": 2, "z": 3}

    def _agent(self) -> Agent:
        agent = Agent.__new__(Agent)
        agent._slept_at_stronghold = False
        agent._end_entered = False
        agent._dragon_slain = False
        agent._powder_stowed = False
        agent._end_portal_cell = None
        agent.bed_pos = None
        agent._raised = []
        agent._pearl_wave_trips = 0
        agent._nether_landmarks = []
        agent.base = None
        agent.chest_pos = None
        agent.banked = {}
        agent._extra_chests = []
        agent._chests_full = set()
        agent._overflow_no_support = set()
        agent._placement_refused = set()
        agent._banked_stores = ()
        agent._chest_blocked = False
        agent._furnace_blocked = False
        agent._furnace_contents = {}
        agent._furnace_occupied = False
        agent.furnace_pos = None
        agent.smoker_pos = None
        agent._portal_blocked = []
        agent._frame_complete = False
        agent._refused_frame = set()
        agent._frame_names = {}
        agent._enter_intent_ticks = 0
        agent._nether_entered = False
        agent._nether_travel = 0.0
        agent._nether_last_pos = None
        agent._nether_ticks = 0
        agent._nether_arrival = None
        agent._last_dimension = None
        agent._nether_gate = None
        agent._gate_read = False
        agent._gate_scanned = None
        agent._powder_stowed = False
        agent._barter_attempts = 0
        agent._end_portal_active = False
        agent._stronghold_estimated = False
        agent._stronghold_frame = None
        agent._frame_relocates = 0
        agent._powder_exhausted = False
        agent._powder_cells = []
        agent._powder_bank = 0
        agent._frame_eyes = 0
        agent._explore_stalls = 0
        agent._portal_lit = False
        agent._blocked_cell = None
        agent._chest_above = None
        agent._chest_above_name = None
        agent.build_site = None
        agent._base_adopted = False
        agent._portal_base_scanned = None
        agent.surface = None
        return agent

    def test_a_named_refused_cell_is_kept_out_and_the_chain_stays_open(self) -> None:
        agent = self._agent()
        agent._note_chest(self._Action("place_chest"), False,
                          "[PLACE_NO_SUPPORT] No adjacent solid block can support placement "
                          "into the target cell.")
        self.assertFalse(agent._chest_blocked)
        self.assertEqual(agent._overflow_no_support, {(1, 2, 3)})

    def test_a_refusal_that_names_no_cell_gives_the_chain_up(self) -> None:
        # The server picked the spot itself: the loop has no next candidate to answer with,
        # so every retry is another refusal on the same tick.
        agent = self._agent()
        cellless = self._Action("place_chest")
        cellless.args = {}
        agent._note_chest(cellless, False, "[PLACE_NO_SUPPORT] No adjacent solid block")
        self.assertTrue(agent._chest_blocked)

    def test_ignores_success_and_other_labels(self) -> None:
        agent = self._agent()
        agent._note_chest(self._Action("place_chest"), True, "[PLACE_NO_SUPPORT]")
        agent._note_chest(self._Action("place_bed"), False, "[PLACE_NO_SUPPORT]")
        agent._note_chest(self._Action("place_chest"), False, "[PLACE_BLOCK_FAILED]")
        self.assertFalse(agent._chest_blocked)

    def test_inject_hands_the_flag_to_the_state(self) -> None:
        agent = self._agent()
        agent.base = None
        agent.chest_pos = None
        agent._extra_chests = []
        agent._chests_full = set()
        agent._overflow_no_support = set()
        agent._placement_refused = set()
        agent._banked_stores = ()
        agent.banked = {}
        agent._pour_skip = set()
        agent._stance_skip = set()
        agent._rescue_skip = set()
        agent._stuck_code = {}
        agent._stuck_reps = {}
        agent._stuck_off = {}
        agent._bed_base = None
        agent._bed_base_scanned = None
        agent._recover_written_off = set()
        agent._recover_unreachable = (None, 0)
        agent._boxed = (None, 0)
        agent._dig_out_tries = 0
        agent._drop_hole_blocked = False
        agent._drop_hole_cell = None
        agent._drop_junk_cell = None
        agent._drop_junk_items = {}
        agent._drop_undone = 0
        agent._drop_open_pending = False
        agent._defer_quiet = 0
        agent._drop_pos = None
        agent._held_ticks = 0
        agent._drop_heading = None
        agent._heading = None
        agent._chest_blocked = True
        self.assertTrue(agent._inject(gs()).chest_blocked)


class FurnaceSupportTest(unittest.TestCase):
    """The base furnace follows the chest: a ground that refuses it drops the chain.

    `smelt_item` with a temporary workstation places the carried furnace and collects it again
    before returning, so every cooking call in the lull set a furnace up and tore it down again.
    Standing it at the base once and naming its cell fixes that; when the cell cannot hold it,
    the chain is dropped and cooking falls back to the temporary workstation.
    """

    class _Action:
        def __init__(self, label: str, tool: str = "place_block") -> None:
            self.label = label
            self.tool = tool
            self.args = {"block_name": "furnace", "x": 1, "y": 2, "z": 3}

    def _agent(self) -> Agent:
        agent = Agent.__new__(Agent)
        agent._slept_at_stronghold = False
        agent._end_entered = False
        agent._dragon_slain = False
        agent._powder_stowed = False
        agent._end_portal_cell = None
        agent.bed_pos = None
        agent._raised = []
        agent._pearl_wave_trips = 0
        agent._nether_landmarks = []
        agent._chest_blocked = False
        agent._furnace_blocked = False
        agent._furnace_site_refused = False
        agent._furnace_contents = {}
        agent._furnace_occupied = False
        agent.furnace_pos = None
        agent.smoker_pos = None
        agent.chest_pos = None
        agent._extra_chests = []
        agent._chests_full = set()
        agent._overflow_no_support = set()
        agent._placement_refused = set()
        agent._banked_stores = ()
        agent.banked = {}
        agent._portal_blocked = []
        agent._frame_complete = False
        agent._refused_frame = set()
        agent._frame_names = {}
        agent._enter_intent_ticks = 0
        agent._nether_entered = False
        agent._nether_travel = 0.0
        agent._nether_last_pos = None
        agent._nether_ticks = 0
        agent._nether_arrival = None
        agent._last_dimension = None
        agent._nether_gate = None
        agent._gate_read = False
        agent._gate_scanned = None
        agent._powder_stowed = False
        agent._barter_attempts = 0
        agent._end_portal_active = False
        agent._stronghold_estimated = False
        agent._stronghold_frame = None
        agent._frame_relocates = 0
        agent._powder_exhausted = False
        agent._powder_cells = []
        agent._powder_bank = 0
        agent._frame_eyes = 0
        agent._explore_stalls = 0
        agent._portal_lit = False
        agent._blocked_cell = None
        agent._chest_above = None
        agent._chest_above_name = None
        agent.build_site = None
        agent._base_adopted = False
        agent._portal_base_scanned = None
        agent.surface = None
        return agent

    def test_remembers_the_unsupported_cell(self) -> None:
        agent = self._agent()
        agent._note_furnace(self._Action("place_furnace"), False,
                            "[PLACE_NO_SUPPORT] No adjacent solid block can support placement "
                            "into the target cell.")
        self.assertTrue(agent._furnace_site_refused)
        self.assertFalse(agent._furnace_blocked)

    def test_a_furnace_refused_without_a_cell_is_given_up(self) -> None:
        # The second refusal is the one that means the base holds no oven: the attempt that
        # named no coordinates at all, so the server's own choice of cell was refused too.
        agent = self._agent()
        agent._note_furnace(self._Action("place_furnace"), False, "[PLACE_NO_SUPPORT]")
        cellless = self._Action("place_furnace")
        cellless.args = {"block_name": "furnace"}
        agent._note_furnace(cellless, False, "[PLACE_NO_SUPPORT] No adjacent solid block")
        self.assertTrue(agent._furnace_blocked)

    def test_ignores_success_and_other_labels(self) -> None:
        agent = self._agent()
        agent._note_furnace(self._Action("place_furnace"), True, "[PLACE_NO_SUPPORT]")
        agent._note_furnace(self._Action("place_chest"), False, "[PLACE_NO_SUPPORT]")
        agent._note_furnace(self._Action("place_furnace"), False, "[PLACE_BLOCK_FAILED]")
        self.assertFalse(agent._furnace_blocked)

    def test_inject_hands_the_flag_and_position_to_the_state(self) -> None:
        agent = self._agent()
        agent.base = None
        agent.chest_pos = None
        agent._extra_chests = []
        agent._chests_full = set()
        agent._overflow_no_support = set()
        agent._placement_refused = set()
        agent._banked_stores = ()
        agent.banked = {}
        agent.furnace_pos = (-197, -46, -99)
        agent.smoker_pos = None
        agent._pour_skip = set()
        agent._stance_skip = set()
        agent._rescue_skip = set()
        agent._stuck_code = {}
        agent._stuck_reps = {}
        agent._stuck_off = {}
        agent._bed_base = None
        agent._bed_base_scanned = None
        agent._recover_written_off = set()
        agent._recover_unreachable = (None, 0)
        agent._boxed = (None, 0)
        agent._dig_out_tries = 0
        agent._drop_hole_blocked = False
        agent._drop_hole_cell = None
        agent._drop_junk_cell = None
        agent._drop_junk_items = {}
        agent._drop_undone = 0
        agent._drop_open_pending = False
        agent._defer_quiet = 0
        agent._drop_pos = None
        agent._held_ticks = 0
        agent._drop_heading = None
        agent._heading = None
        agent._furnace_blocked = True
        state = agent._inject(gs())
        self.assertTrue(state.furnace_blocked)
        self.assertEqual(state.furnace_pos, (-197, -46, -99))

    def test_a_placed_furnace_is_remembered_from_the_scan(self) -> None:
        # After a restart the loop has no memory of the furnace, but it is a real block beside
        # the base: the scan re-adopts its cell, so cooking reuses it instead of a temporary one.
        agent = self._agent()
        agent.base = (-197, -47, -98)
        g = gs(resources={"furnace": [BlockHit("furnace", "furnace", -197, -46, -99, 2.0)]})
        agent._adopt_homebase(g)
        self.assertEqual(agent.furnace_pos, (-197, -46, -99))

    def test_a_far_furnace_is_not_adopted(self) -> None:
        agent = self._agent()
        agent.base = (-197, -47, -98)
        g = gs(resources={"furnace": [BlockHit("furnace", "furnace", -150, -46, -99, 40.0)]})
        agent._adopt_homebase(g)
        self.assertIsNone(agent.furnace_pos)

    def test_a_given_up_furnace_is_not_re_adopted(self) -> None:
        # Abandoning the occupied base furnace (`_furnace_blocked`, `furnace_pos` cleared) must
        # not be undone a tick later by the block scan re-adopting the same standing furnace --
        # cooking would target it again and answer `[FURNACE_NOT_EMPTY]` forever.
        agent = self._agent()
        agent.base = (-197, -47, -98)
        agent._furnace_blocked = True
        g = gs(resources={"furnace": [BlockHit("furnace", "furnace", -197, -46, -99, 2.0)]})
        agent._adopt_homebase(g)
        self.assertIsNone(agent.furnace_pos)

    def test_an_occupied_base_furnace_is_drained_rather_than_abandoned(self) -> None:
        # Live, run26: a completed cook could not recover its output (the pack was full), so the
        # furnace held pre-existing output and every later cook answered `[FURNACE_NOT_EMPTY]`.
        # The old answer was to drop the cell and cook in a carried furnace, because no tool could
        # open a furnace. The server now opens one for `inspect`/`withdraw`, so the refusal is now
        # a flag to drain it - the cell stays, and the run keeps its base furnace.
        agent = self._agent()
        agent.base = (-197, -47, -98)
        agent.furnace_pos = (229, 62, 222)
        agent.smoker_pos = None
        agent._note_furnace(self._Action("cook_food", "smelt_item"), False,
                            "[FURNACE_NOT_EMPTY] The furnace has pre-existing output; "
                            "nothing was inserted.")
        self.assertTrue(agent._furnace_occupied)
        self.assertFalse(agent._furnace_blocked)
        self.assertEqual(agent.furnace_pos, (229, 62, 222))

    def test_a_server_that_cannot_open_a_furnace_still_gives_the_cell_up(self) -> None:
        # Without server-side furnace support the drain cannot work, and that is the one case no
        # retry fixes: back to a carried furnace for the batch.
        agent = self._agent()
        agent.furnace_pos = (229, 62, 222)
        agent.smoker_pos = None
        agent._note_furnace(self._Action("collect_smelted", "use_container"), False,
                            "[CONTAINER_OPERATION_UNSUPPORTED] furnace holds input, fuel and "
                            "output slots rather than storage...")
        self.assertTrue(agent._furnace_blocked)
        self.assertIsNone(agent.furnace_pos)

    def test_draining_the_furnace_clears_the_flag(self) -> None:
        agent = self._agent()
        agent.base = (-197, -47, -98)
        agent.furnace_pos = (229, 62, 222)
        agent.smoker_pos = None
        agent._furnace_occupied = True
        agent._note_furnace(self._Action("collect_smelted", "use_container"), True, "")
        self.assertFalse(agent._furnace_occupied)

    def test_a_normal_smelt_failure_leaves_the_furnace_standing(self) -> None:
        agent = self._agent()
        agent.furnace_pos = (229, 62, 222)
        agent.smoker_pos = None
        agent._note_furnace(self._Action("cook_food", "smelt_item"), False,
                            "[SMELT_NO_FUEL] The furnace ran out of fuel.")
        self.assertFalse(agent._furnace_blocked)
        self.assertEqual(agent.furnace_pos, (229, 62, 222))


class ChestLidTest(unittest.TestCase):
    """A block standing on the chest's lid is dug off before the deposit is retried.

    Live, run26: the base sat two blocks under the surface, a cobblestone came to rest directly
    above the chest, and `use_container` answered `[CHEST_BLOCKED]` on every tick -- so the full
    pack could never be unloaded and every gather stayed refused with `[INVENTORY_FULL]`. The
    block is a property of the cell, not of the attempt, so the loop remembers it and the
    deposit's own resolve digs it clear first.
    """

    class _Action:
        def __init__(self, label: str, tool: str = "use_container") -> None:
            self.label = label
            self.tool = tool
            self.args = {"operation": "deposit"}

    def _agent(self) -> Agent:
        agent = Agent.__new__(Agent)
        agent._slept_at_stronghold = False
        agent._end_entered = False
        agent._dragon_slain = False
        agent._powder_stowed = False
        agent._end_portal_cell = None
        agent.bed_pos = None
        agent._raised = []
        agent._pearl_wave_trips = 0
        agent._nether_landmarks = []
        agent._chest_above = None
        agent._chest_above_name = None
        return agent

    def test_remembers_the_block_on_the_lid(self) -> None:
        agent = self._agent()
        agent._note_chest_lid(self._Action("stow_surplus"), False,
                              "[CHEST_BLOCKED] The chest at (229, 62, 224) cannot open: "
                              "cobblestone is directly above it at (229, 63, 224).")
        self.assertEqual(agent._chest_above, (229, 63, 224))

    def test_forgets_it_once_the_stow_succeeds(self) -> None:
        agent = self._agent()
        agent._chest_above = (229, 63, 224)
        agent._note_chest_lid(self._Action("stow_surplus"), True, "")
        self.assertIsNone(agent._chest_above)

    def test_ignores_other_labels_and_other_refusals(self) -> None:
        agent = self._agent()
        agent._note_chest_lid(self._Action("drop_junk", "drop_item"), False, "[CHEST_BLOCKED] x")
        agent._note_chest_lid(self._Action("stow_surplus"), False, "[INVENTORY_FULL] no slot")
        self.assertIsNone(agent._chest_above)

    def test_inject_hands_the_cell_to_the_state(self) -> None:
        agent = self._agent()
        agent.base = None
        agent.chest_pos = None
        agent._extra_chests = []
        agent._chests_full = set()
        agent._overflow_no_support = set()
        agent._placement_refused = set()
        agent._banked_stores = ()
        agent.banked = {}
        agent.furnace_pos = None
        agent.smoker_pos = None
        agent._chest_blocked = False
        agent._furnace_blocked = False
        agent._furnace_contents = {}
        agent._furnace_occupied = False
        agent._portal_blocked = []
        agent._frame_complete = False
        agent._refused_frame = set()
        agent._frame_names = {}
        agent._enter_intent_ticks = 0
        agent._nether_entered = False
        agent._nether_travel = 0.0
        agent._nether_last_pos = None
        agent._nether_ticks = 0
        agent._nether_arrival = None
        agent._last_dimension = None
        agent._nether_gate = None
        agent._gate_read = False
        agent._gate_scanned = None
        agent._powder_stowed = False
        agent._barter_attempts = 0
        agent._end_portal_active = False
        agent._stronghold_estimated = False
        agent._stronghold_frame = None
        agent._frame_relocates = 0
        agent._powder_exhausted = False
        agent._powder_cells = []
        agent._powder_bank = 0
        agent._frame_eyes = 0
        agent._explore_stalls = 0
        agent._portal_lit = False
        agent._blocked_cell = None
        agent.build_site = None
        agent._base_adopted = False
        agent._portal_base_scanned = None
        agent.surface = None
        agent._pour_skip = set()
        agent._stance_skip = set()
        agent._rescue_skip = set()
        agent._stuck_code = {}
        agent._stuck_reps = {}
        agent._stuck_off = {}
        agent._bed_base = None
        agent._bed_base_scanned = None
        agent._recover_written_off = set()
        agent._recover_unreachable = (None, 0)
        agent._boxed = (None, 0)
        agent._dig_out_tries = 0
        agent._drop_hole_blocked = False
        agent._drop_hole_cell = None
        agent._drop_junk_cell = None
        agent._drop_junk_items = {}
        agent._drop_undone = 0
        agent._drop_open_pending = False
        agent._defer_quiet = 0
        agent._drop_pos = None
        agent._held_ticks = 0
        agent._drop_heading = None
        agent._heading = None
        agent._chest_above = (229, 63, 224)
        self.assertEqual(agent._inject(gs()).chest_above, (229, 63, 224))


class GoalStopTest(unittest.TestCase):
    """The run ends early once *every* phase is done, unless that is switched off.

    The Overworld goal closes one tick before the crossing it prepares - lit portal, gear worn,
    bed at the base, prep banked, food reserve met, with `enter_portal` in the offer right behind
    it. Read as a goal on its own it ended every run there, so the Nether only ever ran from a
    wrecked state, the one where the gate had already been broken by a death (live, run29:
    `{"iterations": 180, "stop": "goal"}`, expedition never started).
    """

    def _agent(self, stop_when_complete: bool = True) -> Agent:
        agent = Agent.__new__(Agent)  # bypass __init__: no Laya, no MCP session
        agent._slept_at_stronghold = False
        agent._end_entered = False
        agent._dragon_slain = False
        agent._powder_stowed = False
        agent._end_portal_cell = None
        agent.bed_pos = None
        agent._raised = []
        agent._pearl_wave_trips = 0
        agent._nether_landmarks = []
        agent.settings = Settings()
        agent.settings.loop.max_iterations = 10
        agent.settings.loop.stop_when_complete = stop_when_complete
        agent._held_ticks = 0
        return agent

    @staticmethod
    def _complete() -> GameState:
        # The full overworld goal: diamond kit worn, shield off-hand, the portal lit and the gate
        # bed laid clear of it, and the Nether prep banked (bow + arrows + the cobblestone stack).
        return gs(base=(-270, 64, -57),
                  tools={"pickaxe": "diamond", "sword": "diamond"},
                  inventory={"diamond_sword": 1, "bow": 1, "arrow": 16, "cobblestone": 64},
                  armor={slot: {"item": f"diamond_{slot}"}
                         for slot in ("helmet", "chestplate", "leggings", "boots")},
                  offhand="shield",
                  resources={
                      "nether_portal": [BlockHit("nether_portal", "nether_portal",
                                                 -270, 64, -56, 3.0)],
                      # Two blocks clear of the gate (`BED_PORTAL_CLEARANCE`), as `place_bed` lays
                      # it: a bed in the opening would respawn the bot into the portal.
                      "white_bed": [BlockHit("white_bed", "white_bed", -270, 64, -58, 4.0)],
                  })

    def test_the_goal_ends_the_run_early(self) -> None:
        g = self._complete()
        g.powder_stowed = True          # the expedition is what the overworld goal was preparing
        g.end_portal_active = True      # and the stronghold is what the expedition was for
        g.slept_at_stronghold = True    # bed set and clicked at the stronghold pins the respawn
        g.dragon_slain = True           # and Phase 5's end: the ender dragon is dead
        # The kill lands in the End, where the stronghold bed is out of render: no bed stands beside
        # the frame in `gs.resources`. The goal reads the `slept_at_stronghold` latch for the respawn
        # pin, never a live bed-beside-the-frame scan (which would be False down there and could then
        # never let the dragon-death goal close), so none is seeded here.
        agent = self._agent()
        agent._slept_at_stronghold = True
        self.assertEqual(agent._stop_state(g, 3),
                         {"done": True, "stop": "goal"})

    def test_the_stowed_powder_alone_keeps_the_run_going(self) -> None:
        # The Nether haul is no longer the last phase: the run carries on to the stronghold and
        # stops only once the end portal stands active as well (docs/stronghold.md).
        g = self._complete()
        g.powder_stowed = True
        self.assertEqual(self._agent()._stop_state(g, 3), {"done": False, "stop": ""})

    def test_the_overworld_goal_alone_keeps_the_run_going(self) -> None:
        # The whole point: this is the state the loop reaches one tick before `enter_portal`, and
        # ending there is what kept every run out of the Nether.
        g = self._complete()
        self.assertEqual(self._agent()._stop_state(g, 3), {"done": False, "stop": ""})

    def test_an_incomplete_run_keeps_going(self) -> None:
        self.assertEqual(self._agent()._stop_state(gs(), 3), {"done": False, "stop": ""})

    def test_the_iteration_limit_still_stops(self) -> None:
        self.assertEqual(self._agent()._stop_state(gs(), 10), {"done": True, "stop": "limit"})

    def test_the_goal_stop_can_be_switched_off(self) -> None:
        g = self._complete()
        g.powder_stowed = True
        self.assertEqual(self._agent(stop_when_complete=False)._stop_state(g, 3),
                         {"done": False, "stop": ""})


class ExpeditionDepartureChainTest(unittest.TestCase):
    """From a base found again after a death to a stocked crossing, in one chain.

    This is the question the run has to answer before it can go through the gate, and it is a
    chain rather than a predicate: every step is offered only while its predecessor is done, so a
    gap anywhere shows up as the next step missing rather than as a failure at the gate. The state
    is the live one - base (226,63,222), chest (229,62,224), gate at (228,64,222), ten obsidian,
    the full diamond kit worn - because the numbers are what the gates compare against.
    """

    BASE = (226, 63, 222)
    CHEST = (229, 62, 224)
    GATE = (228, 64, 222)
    NETHER = "minecraft:the_nether"
    OVERWORLD = "minecraft:overworld"

    def _standing(self, **inv):
        """The bot at its base with the expedition already banked, short of what it lacks."""
        stock = dict(flint_and_steel=1, bow=1, arrow=16, cobblestone=64,
                     golden_helmet=1, cooked_mutton=64, white_bed=1, diamond_pickaxe=2,
                     diamond=3, stick=4)
        stock.update(inv)
        # The full diamond kit worn and the shield in the off-hand (`_gear_ready`), not merely
        # carried: the expedition gate asks for the armour on the body.
        g = GameState()
        g.inventory = dict(stock)
        g.tools = {"pickaxe": "diamond", "sword": "diamond"}
        g.armor = {slot: {"item": f"diamond_{slot}"}
                   for slot in ("helmet", "chestplate", "leggings", "boots")}
        g.offhand = "shield"
        # Stand the bot on its base, so the base-only steps are eligible (`_at_base`).
        g.base = self.BASE
        g.pos = (self.BASE[0] + 0.5, self.BASE[1] + 1.0, self.BASE[2] + 0.5)
        g.resources = {
            "nether_portal": [BlockHit("nether_portal", "nether_portal", *self.GATE, 2.0)],
            "obsidian": [BlockHit("obsidian", "obsidian", 226, 64, 221, 2.0)],
            "white_bed": [BlockHit("white_bed", "white_bed", 225, 64, 223, 2.5)],
            "furnace": [BlockHit("furnace", "furnace", 229, 62, 222, 4.5)],
        }
        g.dimension = self.OVERWORLD
        g.chest_pos = self.CHEST
        g.furnace_pos = (229, 62, 222)
        g.health = 20.0
        g.food = 18.0
        return g

    def _agent(self):
        agent = Agent.__new__(Agent)  # bypass __init__: no Laya, no MCP session
        agent._slept_at_stronghold = False
        agent._end_entered = False
        agent._dragon_slain = False
        agent._powder_stowed = False
        agent._end_portal_cell = None
        agent.bed_pos = None
        agent._raised = []
        agent._pearl_wave_trips = 0
        agent._nether_landmarks = []
        agent.settings = Settings()
        # The run's own base: `_inject` carries the agent's anchor into the state, and
        # `_bed_at_base` needs it to tell the gate bed from a leftover.
        agent.base = self.BASE
        agent.surface = None
        agent.chest_pos = None
        agent._extra_chests = []
        agent._chests_full = set()
        agent._overflow_no_support = set()
        agent._placement_refused = set()
        agent._banked_stores = ()
        agent.banked = {}
        agent.furnace_pos = None
        agent.smoker_pos = None
        agent.build_site = None
        agent._base_adopted = False
        agent._bed_base = None
        agent._bed_base_scanned = None
        agent._furnace_blocked = False
        agent._furnace_contents = {}
        agent._furnace_occupied = False
        agent._powder_stowed = False
        agent._barter_attempts = 0
        agent._end_portal_active = False
        agent._stronghold_estimated = False
        agent._stronghold_frame = None
        agent._frame_relocates = 0
        agent._powder_exhausted = False
        agent._powder_cells = []
        agent._powder_bank = 0
        agent._frame_eyes = 0
        agent._explore_stalls = 0
        agent._portal_lit = False
        agent._home_anchor = None
        agent._home_ticks = 0
        agent._pour_skip = set()
        agent._stance_skip = set()
        agent._rescue_skip = set()
        agent._stuck_code = {}
        agent._stuck_reps = {}
        agent._stuck_off = {}
        agent._recover_written_off = set()
        agent._recover_unreachable = (None, 0)
        agent._boxed = (None, 0)
        agent._dig_out_tries = 0
        agent._water_ticks = 0
        agent._defer_quiet = 0
        agent._drop_hole_blocked = False
        agent._drop_hole_cell = None
        agent._drop_junk_cell = None
        agent._drop_junk_items = {}
        agent._drop_undone = 0
        agent._drop_open_pending = False
        agent._defer_quiet = 0
        agent._drop_pos = None
        agent._held_ticks = 0
        agent._drop_heading = None
        agent._heading = None
        agent._chest_blocked = False
        agent._blocked_cell = None
        agent._chest_above = None
        agent._chest_above_name = None
        agent._portal_blocked = []
        agent._frame_complete = False
        agent._refused_frame = set()
        agent._frame_names = {}
        agent._enter_intent_ticks = 0
        agent._nether_entered = False
        agent._nether_travel = 0.0
        agent._nether_last_pos = None
        agent._nether_ticks = 0
        agent._nether_arrival = None
        agent._last_dimension = None
        agent._nether_gate = None
        agent._gate_read = False
        agent._gate_scanned = None
        return agent

    def test_the_gate_is_offered_and_is_the_crossing(self) -> None:
        g = self._standing()
        out = candidates(g)
        self.assertIn("enter_portal", out)
        a = resolve("enter_portal", g)
        self.assertEqual(a.tool, "enter_nether_portal")
        self.assertEqual((a.args["x"], a.args["y"], a.args["z"]), self.GATE)
        # The server pauses a crossing below 32 arrows and this run banks 16, so the crossing
        # would otherwise be refused forever (live, run41).
        self.assertTrue(a.args["allow_low_supplies"])

    def test_the_second_pickaxe_is_the_only_thing_between_the_base_and_the_gate(self) -> None:
        # One pickaxe is not a banked expedition: it breaks in the Nether and nothing is
        # recoverable there (`_can_recover` refuses the dimension on purpose).
        g = self._standing(diamond_pickaxe=1)
        self.assertNotIn("enter_portal", candidates(g))
        self.assertIn("craft_pickaxe_spare", candidates(g))

    def test_the_spare_is_built_from_what_the_run_can_mine(self) -> None:
        g = self._standing(diamond_pickaxe=1, diamond=3, stick=4)
        a = resolve("craft_pickaxe_spare", g)
        self.assertEqual(a.tool, "craft_item")
        self.assertEqual(a.args["items"], [{"item_name": "diamond_pickaxe"}])

    def test_the_spare_fetches_wood_for_its_sticks_instead_of_waiting(self) -> None:
        # run100 it~285-319: one diamond pickaxe, three diamonds, a crafting table and a healthy
        # tool, but no wood. The spare cannot be crafted (no sticks), `mine_diamond` is not short,
        # and the `get_wood` that supplies the sticks was gated on the tool being worn
        # (`_pickaxe_due_for_spare`), not on the trip still wanting its second pickaxe
        # (`_spare_pickaxe_wanted`) -- so the lull fell through to `wait` and the gate was never lit.
        # The table is carried on purpose: without it the `craft_table` plank need masks the bug,
        # offering `get_wood` for the table rather than for the sticks, and the test proves nothing.
        g = self._standing(diamond_pickaxe=1, stick=0, crafting_table=1)
        g.inventory.pop("stick", None)
        out = candidates(g)
        self.assertIn("get_wood", out)
        self.assertNotEqual(out, ["wait"])
        self.assertNotIn("craft_pickaxe_spare", out)   # no sticks yet: offered once the wood is in

    def test_a_walked_away_bot_is_brought_back_for_the_crossing(self) -> None:
        # The gate is base-gated and nothing else pulls a stocked bot home, which is how run30
        # sat fully stocked and lit with `enter_portal` never offered.
        g = self._standing()
        g.pos = (-250.5, 40.0, -120.5)
        self.assertIn("go_home", candidates(g))

    def test_the_run_is_not_finished_by_standing_at_the_gate(self) -> None:
        # The state one tick before the crossing: the overworld goal holds, the expedition has
        # not happened, and the run has to keep going. Ending here is what kept every run out of
        # the Nether (run29, `{"stop": "goal"}` at iteration 180).
        agent = self._agent()
        g = agent._inject(self._standing())
        self.assertTrue(tech_tree_complete(g))
        self.assertFalse(nether_expedition_complete(g))
        self.assertFalse(agent._goal_reached(g))
        self.assertEqual(agent._stop_state(g, 3), {"done": False, "stop": ""})

    def test_the_run_finishes_when_the_portal_is_open_and_the_base_is_in_order(self) -> None:
        agent = self._agent()
        agent._powder_stowed = True
        agent._end_portal_active = True
        agent._slept_at_stronghold = True
        agent._dragon_slain = True       # Phase 5's end: the dragon is dead (latched from the kill)
        g = agent._inject(self._standing())
        g.slept_at_stronghold = True
        # No bed loaded beside the frame: the kill happens in the End, where the Overworld stronghold
        # bed is out of render. The goal takes the respawn pin from the `slept_at_stronghold` latch,
        # not a live frame-bed scan, so it closes all the same.
        self.assertTrue(agent._goal_reached(g))
        self.assertEqual(agent._stop_state(g, 3), {"done": True, "stop": "goal"})

    def test_the_search_down_there_walks_the_unexplored_edge(self) -> None:
        # The crossing is only the start of the trip: down there the step is the fortress search,
        # and it follows the world's frontier rather than a fixed compass line.
        g = gs(pos=(10.5, 65.0, 4.5), dimension=self.NETHER, health=20.0, food=18.0,
               inventory={"diamond_pickaxe": 2}, tools={"pickaxe": "diamond", "sword": "diamond"},
               armor={s: {"item": f"diamond_{s}"} for s in
                      ("helmet", "chestplate", "leggings", "boots")},
               offhand="shield", base=self.BASE)
        g.nether_entered = True
        g.nether_arrival = (10, 65, 4)
        g.frontier_heading = 180.0
        g.golden_helmet = True
        a = resolve("explore", g)
        self.assertEqual(a.tool, "explore_frontier")
        self.assertEqual(a.args["heading"], 180.0)


class PortalOpeningTest(unittest.IsolatedAsyncioTestCase):
    """The loop reads the portal opening while a frame build is pending, so a stray block left
    above the support layer is dug before the build (a base the loop adopted from a standing bed,
    or one taken from the `base_target` fallback, never got the `flat_build_site` clearance
    check). Live, a block in the opening left `light_portal` answering `[PORTAL_NO_FRAME]`."""

    class _Read:
        def __init__(self, cells):
            self.data = {"response": {"data": {"result": {"blocks": {"cells": cells}}}}}
            self.text = None

    class _Mcp:
        def __init__(self, cells):
            self.cells = cells
            self.calls: list = []

        async def read(self, tool, args, why):
            self.calls.append((tool, args))
            return PortalOpeningTest._Read(self.cells)

    @staticmethod
    def _cells(blocked=()):
        return [{"x": x, "y": y, "z": -98,
                 "name": "cobblestone" if (x, y) in blocked else "air"}
                for x in (-195, -194) for y in (-46, -45, -44)]

    def _agent(self, cells) -> Agent:
        agent = Agent.__new__(Agent)
        agent._slept_at_stronghold = False
        agent._end_entered = False
        agent._dragon_slain = False
        agent._powder_stowed = False
        agent._end_portal_cell = None
        agent.bed_pos = None
        agent._raised = []
        agent._pearl_wave_trips = 0
        agent._nether_landmarks = []
        agent.base = (-197, -47, -98)
        agent.chest_pos = None
        agent._extra_chests = []
        agent._chests_full = set()
        agent._overflow_no_support = set()
        agent._placement_refused = set()
        agent._banked_stores = ()
        agent.banked = {}
        agent.furnace_pos = None
        agent.smoker_pos = None
        agent._furnace_blocked = False
        agent._furnace_contents = {}
        agent._furnace_occupied = False
        agent._portal_blocked = []
        agent._frame_complete = False
        agent._refused_frame = set()
        agent._frame_names = {}
        agent._enter_intent_ticks = 0
        agent._nether_entered = False
        agent._nether_travel = 0.0
        agent._nether_last_pos = None
        agent._nether_ticks = 0
        agent._nether_arrival = None
        agent._last_dimension = None
        agent._nether_gate = None
        agent._gate_read = False
        agent._gate_scanned = None
        agent._powder_stowed = False
        agent._barter_attempts = 0
        agent._end_portal_active = False
        agent._stronghold_estimated = False
        agent._stronghold_frame = None
        agent._frame_relocates = 0
        agent._powder_exhausted = False
        agent._powder_cells = []
        agent._powder_bank = 0
        agent._frame_eyes = 0
        agent._explore_stalls = 0
        agent._portal_lit = False
        agent._blocked_cell = None
        agent._chest_above = None
        agent._chest_above_name = None
        agent._base_adopted = False
        agent._portal_base_scanned = None
        agent.surface = None
        agent.mcp = self._Mcp(cells)
        return agent

    async def test_reads_the_opening_and_flags_a_stray_block(self) -> None:
        agent = self._agent(self._cells(blocked={(-195, -46)}))
        await agent._scan_portal_opening(gs(pos=(-196.5, -46.0, -98.5),
                                                  inventory={"flint_and_steel": 1}))
        self.assertEqual(agent._portal_blocked, [(-195, -46, -98)])
        self.assertEqual(agent.mcp.calls[0][0], "view_blocks")

    async def test_a_clear_opening_leaves_nothing_to_dig(self) -> None:
        agent = self._agent(self._cells())
        await agent._scan_portal_opening(gs(pos=(-196.5, -46.0, -98.5),
                                                  inventory={"flint_and_steel": 1}))
        self.assertEqual(agent._portal_blocked, [])

    async def test_skips_without_flint_and_steel_or_a_base(self) -> None:
        agent = self._agent(self._cells())
        await agent._scan_portal_opening(gs(pos=(-196.5, -46.0, -98.5)))
        self.assertEqual(agent.mcp.calls, [])
        agent.mcp.calls.clear()
        agent.base = None
        await agent._scan_portal_opening(gs(pos=(-196.5, -46.0, -98.5),
                                                  inventory={"flint_and_steel": 1}))
        self.assertEqual(agent.mcp.calls, [])

    async def test_skips_once_the_portal_is_lit(self) -> None:
        agent = self._agent(self._cells(blocked={(-195, -46)}))
        g = gs(pos=(-196.5, -46.0, -98.5), inventory={"flint_and_steel": 1},
               resources={"nether_portal": [BlockHit("nether_portal", "nether_portal",
                                                     -195, -46, -98, 3.0)]})
        await agent._scan_portal_opening(g)
        self.assertEqual(agent.mcp.calls, [])

    def test_inject_hands_the_cells_to_the_state(self) -> None:
        agent = self._agent(self._cells())
        agent._portal_blocked = [(-195, -46, -98)]
        agent._pour_skip = set()
        agent._stance_skip = set()
        agent._rescue_skip = set()
        agent._stuck_code = {}
        agent._stuck_reps = {}
        agent._stuck_off = {}
        agent._bed_base = None
        agent._bed_base_scanned = None
        agent._recover_written_off = set()
        agent._recover_unreachable = (None, 0)
        agent._boxed = (None, 0)
        agent._dig_out_tries = 0
        agent._drop_hole_blocked = False
        agent._drop_hole_cell = None
        agent._drop_junk_cell = None
        agent._drop_junk_items = {}
        agent._drop_undone = 0
        agent._drop_open_pending = False
        agent._defer_quiet = 0
        agent._drop_pos = None
        agent._held_ticks = 0
        agent._drop_heading = None
        agent._heading = None
        agent._chest_blocked = False
        agent._furnace_blocked = False
        agent._furnace_contents = {}
        agent._furnace_occupied = False
        agent.furnace_pos = None
        agent.smoker_pos = None
        agent.build_site = None
        self.assertEqual(agent._inject(gs()).portal_blocked, [(-195, -46, -98)])


class BaseTerrainScanTest(unittest.IsolatedAsyncioTestCase):
    """The loop reads the home-base footprint while the gate is lit and the bot is home by day, so
    `flatten_home_base` has exactly the cells piled above ground level to dig (`gs.raised_cells`)
    and `prepare_bed_pad` has the bed's row planned in `gs.bed_pad`.

    What must be true: only cells above the floor `by` are listed (the ground the base stands on is
    never undercut), only removable blocks (`FLATTEN_BLOCKS`) are listed (furniture, the obsidian
    frame and the lit portal are safe by construction), and the list is highest-cell-first then
    nearest-first, so each capped batch takes a scaffold column off the top down and clears the
    cells at the bot's feet before the far corners.
    """

    BASE = (0, 70, 0)

    class _Read:
        def __init__(self, box):
            self.data = {"response": {"data": {"result": {"blocks": {"box": box}}}}}
            self.text = None

    class _Mcp:
        def __init__(self, box):
            self.box = box
            self.calls: list = []

        async def read(self, tool, args, why):
            self.calls.append((tool, args))
            return BaseTerrainScanTest._Read(self.box)

    @classmethod
    def _box(cls, overrides: dict) -> dict:
        """One `view_blocks box` payload over the footprint, air everywhere but the overrides.

        Mirrors `perception.scan_base_box`: centre x at the anchor, half-width 4, the layers the
        read covers (`by` up to `by+4`), each row's `blocks` running x west to east.
        """
        bx, by, bz = cls.BASE
        layers = []
        for y in range(by, by + 5):
            rows = []
            for z in range(bz - 4, bz + 5):
                rows.append({"z": z, "blocks": [overrides.get((x, y, z), "air")
                                                for x in range(bx - 4, bx + 5)]})
            layers.append({"y": y, "rows": rows})
        return {"center": {"x": bx}, "halfWidth": 4, "layers": layers}

    def _agent(self, box) -> Agent:
        agent = Agent.__new__(Agent)
        agent._slept_at_stronghold = False
        agent._end_entered = False
        agent._dragon_slain = False
        agent._powder_stowed = False
        agent._end_portal_cell = None
        agent.base = self.BASE
        agent._raised = []
        agent.mcp = self._Mcp(box)
        return agent

    def _lit_home(self, **kw):
        # `_inject` sets `gs.base` before the scan runs, and `_scan_base_terrain` gates on
        # `_at_base(gs)`, so the state the scan sees carries the anchor.
        bx, by, bz = self.BASE
        return gs(base=self.BASE, pos=(bx + 0.5, by + 1.0, bz + 0.5), phase="day",
                  resources={"nether_portal": [BlockHit("nether_portal", "nether_portal",
                                                         bx + 2, by, bz, 2.0)]}, **kw)

    async def test_lists_the_raised_removable_cells_top_down_then_nearest(self) -> None:
        bx, by, bz = self.BASE
        box = self._box({
            (1, by + 1, 0): "cobblestone",   # a corner bump above the floor -> dug
            (1, by + 2, 0): "dirt",          # the column's higher cell, same footing
            (-2, by + 3, -2): "stone",       # a far scaffold tower top
            (0, by, 0): "grass_block",       # the floor itself -> never dug
            (2, by + 1, 1): "chest",         # furniture -> not in the whitelist
            (-2, by + 1, -2): "obsidian",    # the frame -> not in the whitelist
        })
        agent = self._agent(box)
        await agent._scan_base_terrain(self._lit_home())
        self.assertEqual(agent._raised,
                         [(-2, by + 3, -2), (1, by + 2, 0), (1, by + 1, 0)])
        self.assertEqual(agent.mcp.calls[0][0], "view_blocks")

    async def test_a_flat_base_leaves_nothing_to_level(self) -> None:
        agent = self._agent(self._box({(0, self.BASE[1], 0): "grass_block"}))
        await agent._scan_base_terrain(self._lit_home())
        self.assertEqual(agent._raised, [])

    async def test_no_read_before_the_gate_is_lit(self) -> None:
        agent = self._agent(self._box({(1, self.BASE[1] + 1, 0): "cobblestone"}))
        g = self._lit_home()
        g.resources = {}
        await agent._scan_base_terrain(g)
        self.assertEqual(agent.mcp.calls, [])
        self.assertEqual(agent._raised, [])

    async def test_night_and_off_base_read_nothing(self) -> None:
        bx, by, bz = self.BASE
        box = self._box({(1, by + 1, 0): "cobblestone"})
        agent = self._agent(box)
        night = self._lit_home()
        night.phase = "night"
        await agent._scan_base_terrain(night)
        self.assertEqual(agent.mcp.calls, [])
        agent = self._agent(box)
        away = self._lit_home()
        away.pos = (bx + 40.0, by + 1.0, bz + 40.0)
        await agent._scan_base_terrain(away)
        self.assertEqual(agent.mcp.calls, [])

    async def test_the_same_read_plans_the_bed_pad(self) -> None:
        # One box answers both: the bed's row is dug where a block sits in it and stood
        # cobblestone-under where the run dug the floor out.
        bx, by, bz = self.BASE
        box = self._box({(x, by, z): "stone"
                         for x in range(bx - 4, bx + 5) for z in range(bz - 4, bz + 5)}
                        | {(bx - 1, by, bz + 2): "air",    # a hole under the bed's cell
                           (bx, by + 1, bz + 2): "dirt"})  # a bump in the stance cell
        agent = self._agent(box)
        g = self._lit_home()
        await agent._scan_base_terrain(g)
        self.assertEqual(g.bed_pad, [(bx, by + 1, bz + 2, "air"),
                                     (bx - 1, by, bz + 2, "cobblestone")])

    async def test_a_flat_bed_row_plans_nothing(self) -> None:
        bx, by, bz = self.BASE
        box = self._box({(x, by, z): "stone"
                        for x in range(bx - 4, bx + 5) for z in range(bz - 4, bz + 5)})
        g = self._lit_home()
        await self._agent(box)._scan_base_terrain(g)
        self.assertEqual(g.bed_pad, [])

    async def test_no_pad_is_planned_before_the_gate_is_lit(self) -> None:
        g = self._lit_home()
        g.resources = {}
        await self._agent(self._box({}))._scan_base_terrain(g)
        self.assertEqual(g.bed_pad, [])


class StockedChestReadTest(unittest.IsolatedAsyncioTestCase):
    """The chest read must not be able to fail quietly into looking like an empty chest.

    Written after shipping it: the read was passed `{"query": ...}` where the tool wants `sql`,
    and the `except Exception: return` turned that into a perfectly ordinary empty `banked`. Live
    that reads as "no food is banked", which is the exact state the read exists to disprove - the
    run went on hunting beside a full chest, and nothing in the log said why.
    """

    FULL = {"response": {"data": {"result": {"query": {"rows": [
        [229, 62, 224, '[{"slot":0,"item":"cooked_mutton","count":21},'
                       '{"slot":1,"item":"obsidian","count":64}]']]}}}}}

    class _Read:
        """Stands in for the `ToolResult` the executor hands back, not for the payload."""

        def __init__(self, data):
            self.data, self.text = data, ""

    class _Mcp:
        def __init__(self, data=None, boom: bool = False):
            self.data, self.boom = data, boom
            self.calls: list[tuple[str, dict]] = []

        async def read(self, tool, args, why):
            self.calls.append((tool, args))
            if self.boom:
                raise RuntimeError("Invalid arguments: sql: Missing key")
            return StockedChestReadTest._Read(self.data)

    def _agent(self, mcp) -> Agent:
        agent = Agent.__new__(Agent)
        agent._slept_at_stronghold = False
        agent._end_entered = False
        agent._dragon_slain = False
        agent._powder_stowed = False
        agent._end_portal_cell = None
        agent.bed_pos = None
        agent._raised = []
        agent._pearl_wave_trips = 0
        agent._nether_landmarks = []
        agent.base = (-197, -47, -98)
        agent.chest_pos = (229, 62, 224)
        agent._extra_chests = []
        agent._chests_full = set()
        agent._overflow_no_support = set()
        agent._placement_refused = set()
        agent._banked_stores = ()
        agent.banked = {}
        agent._stock_read = None
        agent._stock_warned = False
        agent.log = []
        agent.mcp = mcp
        return agent

    def _state(self):
        return gs(pos=(0.5, 64.0, 0.5), dimension="minecraft:overworld")

    async def test_the_read_asks_for_the_column_it_needs(self) -> None:
        mcp = self._Mcp(self.FULL)
        agent = self._agent(mcp)
        await agent._note_stocked_chest(self._state())
        self.assertEqual(mcp.calls[0][1]["sql"], perception.REMEMBERED_STOCKS_SQL)
        self.assertEqual(agent.banked, {"cooked_mutton": 21})

    async def test_only_the_edibles_are_kept(self) -> None:
        # The obsidian is in the same column. Carrying it into every state, every narrative and
        # every logged tick would buy nothing: the field exists to answer one question.
        agent = self._agent(self._Mcp(self.FULL))
        await agent._note_stocked_chest(self._state())
        self.assertNotIn("obsidian", agent.banked)

    async def test_a_broken_read_is_logged_not_swallowed(self) -> None:
        agent = self._agent(self._Mcp(boom=True))
        await agent._note_stocked_chest(self._state())
        self.assertEqual(agent.banked, {})
        self.assertEqual([r["reason"] for r in agent.log], ["chest_stock_unreadable"])

    async def test_the_read_is_not_asked_again_from_the_same_cell(self) -> None:
        # It is a database read on every tick of a long run; the loop is the only writer, so the
        # same cell cannot have anything new to say.
        mcp = self._Mcp(self.FULL)
        agent = self._agent(mcp)
        await agent._note_stocked_chest(self._state())
        await agent._note_stocked_chest(self._state())
        self.assertEqual(len(mcp.calls), 1)
        await agent._note_stocked_chest(gs(pos=(40.5, 64.0, 0.5)))
        self.assertEqual(len(mcp.calls), 2)


class PowderStowReadoptionTest(unittest.IsolatedAsyncioTestCase):
    """The powder-stowed milestone must re-derive from the chest after a cold start.

    `_powder_stowed` (= `nether_expedition_complete`) is a loop latch set when a stow deposit
    succeeds; a restart forgets it and `nether_expedition_open` then marches the bot back through
    the gate for nine rods already banked in its own chest. The same database read that finds the
    banked food also sees the banked powder, so a chest holding blaze powder latches the milestone
    from the world instead of from a deposit this process never saw.
    """

    POWDER = {"response": {"data": {"result": {"query": {"rows": [
        [229, 62, 224, '[{"slot":0,"item":"blaze_powder","count":18},'
                       '{"slot":1,"item":"cooked_mutton","count":8}]']]}}}}}
    NO_POWDER = {"response": {"data": {"result": {"query": {"rows": [
        [229, 62, 224, '[{"slot":0,"item":"cooked_mutton","count":8}]']]}}}}}
    OTHER_BASE = {"response": {"data": {"result": {"query": {"rows": [
        [12, 70, 34, '[{"slot":0,"item":"blaze_powder","count":18}]']]}}}}}

    class _Read:
        def __init__(self, data):
            self.data, self.text = data, ""

    class _Mcp:
        def __init__(self, data):
            self.data = data
            self.calls: list[tuple[str, dict]] = []

        async def read(self, tool, args, why):
            self.calls.append((tool, args))
            return PowderStowReadoptionTest._Read(self.data)

    def _agent(self, mcp) -> Agent:
        agent = Agent.__new__(Agent)
        agent._slept_at_stronghold = False
        agent._end_entered = False
        agent._dragon_slain = False
        agent._powder_stowed = False
        agent._end_portal_cell = None
        agent.bed_pos = None
        agent._raised = []
        agent._pearl_wave_trips = 0
        agent._nether_landmarks = []
        agent.base = (-197, -47, -98)
        agent.chest_pos = (229, 62, 224)
        agent._extra_chests = []
        agent._chests_full = set()
        agent._overflow_no_support = set()
        agent._placement_refused = set()
        agent._banked_stores = ()
        agent.banked = {}
        agent._stock_read = None
        agent._stock_warned = False
        agent._powder_stowed = False
        agent._barter_attempts = 0
        agent._powder_cells = []
        agent._powder_bank = 0
        agent._frame_eyes = 0
        agent._explore_stalls = 0
        agent._portal_lit = False
        agent.log = []
        agent.mcp = mcp
        return agent

    def _state(self):
        return gs(pos=(0.5, 64.0, 0.5), dimension="minecraft:overworld")

    async def test_powder_in_the_chest_latches_the_milestone(self) -> None:
        agent = self._agent(self._Mcp(self.POWDER))
        await agent._note_stocked_chest(self._state())
        self.assertTrue(agent._powder_stowed)
        # The cell is remembered so a withdraw after the restart looks in the right chest.
        self.assertIn((229, 62, 224), agent._powder_cells)
        self.assertEqual([r["reason"] for r in agent.log], ["powder_stow_readopted"])

    async def test_an_empty_chest_leaves_the_expedition_open(self) -> None:
        # No powder banked: the latch stays off so a genuine top-up can reopen the gate.
        agent = self._agent(self._Mcp(self.NO_POWDER))
        await agent._note_stocked_chest(self._state())
        self.assertFalse(agent._powder_stowed)
        self.assertEqual(agent._powder_cells, [])
        self.assertEqual(agent.log, [])

    async def test_powder_in_a_chest_this_base_does_not_own_is_ignored(self) -> None:
        # The database lists every container the bot ever opened, in any base or world. Only the
        # cells this base owns count, or a stale chest elsewhere would fake the milestone.
        agent = self._agent(self._Mcp(self.OTHER_BASE))
        await agent._note_stocked_chest(self._state())
        self.assertFalse(agent._powder_stowed)

    async def test_an_already_stowed_latch_is_left_alone(self) -> None:
        # Set this session by the deposit: re-deriving it is harmless and logs nothing new.
        agent = self._agent(self._Mcp(self.POWDER))
        agent._powder_stowed = True
        await agent._note_stocked_chest(self._state())
        self.assertTrue(agent._powder_stowed)
        self.assertEqual(agent.log, [])

    async def test_a_run_that_starts_in_the_nether_still_sees_its_gate_chest(self) -> None:
        # `_walk_home_to_memory` steps out when the bot is down in the Nether, so the run has no
        # adopted base and `network` is empty: the powder a previous run banked at the gate is
        # invisible, and `nether_expedition_open` reopens the haul for rods already in the chest.
        # The gate the ledger lit is the anchor the milestone can be measured against.
        mcp = self._Mcp({"response": {"data": {"result": {"query": {"rows": [
            [-10, 70, -49, '[{"slot":0,"item":"blaze_powder","count":18}]']]}}}}})
        agent = self._agent(mcp)
        agent.base = None
        agent.chest_pos = None
        agent._durable = progress.DurableFacts(gate_cell=(-10, 70, -52))
        await agent._note_stocked_chest(gs(pos=(-469.5, 57.0, 421.5), dimension="the_nether"))
        self.assertTrue(agent._powder_stowed)
        self.assertIn((-10, 70, -49), agent._powder_cells)
        self.assertEqual(agent._powder_bank, 18)

    async def test_the_wider_milestone_read_does_not_widen_the_network(self) -> None:
        # The same chest is not a deposit target: `banked` and `banked_stores` stay filtered to
        # the cells this run owns, so a milestone is not a licence to raid a stranger's lid.
        mcp = self._Mcp({"response": {"data": {"result": {"query": {"rows": [
            [-10, 70, -49, '[{"slot":0,"item":"blaze_powder","count":18},'
                           '{"slot":1,"item":"cooked_mutton","count":8}]']]}}}}})
        agent = self._agent(mcp)
        agent.base = None
        agent.chest_pos = None
        agent._durable = progress.DurableFacts(gate_cell=(-10, 70, -52))
        await agent._note_stocked_chest(gs(pos=(-469.5, 57.0, 421.5), dimension="the_nether"))
        self.assertEqual(agent.banked, {})
        self.assertEqual(agent._banked_stores, ())

    async def test_powder_far_from_any_anchor_is_not_the_run_haul(self) -> None:
        mcp = self._Mcp({"response": {"data": {"result": {"query": {"rows": [
            [400, 70, 400, '[{"slot":0,"item":"blaze_powder","count":18}]']]}}}}})
        agent = self._agent(mcp)
        agent.base = None
        agent.chest_pos = None
        agent._durable = progress.DurableFacts(gate_cell=(-10, 70, -52))
        await agent._note_stocked_chest(gs(pos=(-469.5, 57.0, 421.5), dimension="the_nether"))
        self.assertFalse(agent._powder_stowed)
        self.assertEqual(agent._powder_cells, [])


class WorldBootstrapTest(unittest.IsolatedAsyncioTestCase):
    """A cold start on a half-played world must not read as a fresh one.

    Every latch is `False` at process start, and the two reads that could correct it - the block
    scan and the inventory - only answer inside loaded chunks. The server's own tables are the
    only thing that outlives the restart, and `_bootstrap_world` is where they reach the latches.
    """

    GATE_ARGS = '{"x": -9, "y": 70, "z": -52}'
    LIT = ('{"portal":{"kind":"nether","portalBefore":0,"portalAfter":6,"activated":true},'
           '"status":"succeeded"}')
    END = ('{"portal":{"kind":"end","eyesBefore":5,"eyesAfter":12,'
           '"portalBefore":0,"portalAfter":9,"activated":true},"status":"succeeded"}')

    class _Read:
        def __init__(self, data):
            self.data, self.text = data, ""

    class _Mcp:
        def __init__(self, by_sql):
            self.by_sql = by_sql
            self.sql: list[str] = []

        async def read(self, tool, args, why):
            sql = args["sql"]
            self.sql.append(sql)
            if sql not in self.by_sql:
                raise RuntimeError(f"no such table: {sql}")
            return WorldBootstrapTest._Read(
                {"response": {"data": {"result": {"query": {"rows": self.by_sql[sql]}}}}})

    def _agent(self, mcp) -> Agent:
        agent = Agent.__new__(Agent)  # bypass __init__: no Laya, no MCP session
        agent._slept_at_stronghold = False
        agent._end_entered = False
        agent._dragon_slain = False
        agent._powder_stowed = False
        agent._end_portal_cell = None
        agent.log = []
        agent.mcp = mcp
        agent.base = None
        agent.chest_pos = None
        agent.bed_pos = None
        agent._portal_lit = False
        agent._frame_complete = False
        agent._end_portal_active = False
        agent._stronghold_estimated = False
        agent._stronghold_frame = None
        agent._stronghold_entrance = None
        agent._frame_relocates = 0
        agent._nether_entered = False
        agent._frame_eyes = 0
        agent._pearl_wave_trips = 0
        agent._barter_attempts = 0
        agent._powder_cells = []
        agent._powder_bank = 0
        agent._durable = progress.DurableFacts()
        agent._bootstrapped = False
        return agent

    async def test_the_ledger_latches_what_the_scan_cannot_see(self) -> None:
        mcp = self._Mcp({
            perception.GATE_CHUNK_SQL: [["overworld", -1, -1]],
            perception.PORTAL_LEDGER_SQL: [[self.GATE_ARGS, self.END], [self.GATE_ARGS, self.LIT]],
            perception.BED_LEDGER_SQL: [],
            perception.DIMENSION_LEDGER_SQL: [["the_nether"]],
            perception.BEARING_SQL: [["stronghold", "observed", 120.0]],
            perception.STRONGHOLD_FRAME_SQL: [[json.dumps(
                {"searchId": "stronghold", "dimension": "overworld",
                 "estimate": {"x": -256.0, "z": -1872.0},
                 "confirmation": {"block": "end_portal_frame",
                                  "position": {"x": -269, "y": -36, "z": -1819}}})]],
            perception.CHECKPOINT_READ_SQL: [],
        })
        agent = self._agent(mcp)
        await agent._bootstrap_world(GameState(dimension="minecraft:overworld"))
        self.assertTrue(agent._portal_lit)
        self.assertTrue(agent._frame_complete)
        self.assertTrue(agent._end_portal_active)
        self.assertEqual(agent._frame_eyes, 12)
        self.assertTrue(agent._stronghold_estimated)
        self.assertEqual(agent._stronghold_frame, (-269, -36, -1819))
        self.assertTrue(agent._nether_entered)
        # kit_audit logs when initial inventory lacks diamond gear; that is expected for a cold start.
        reasons = [r["reason"] for r in agent.log]
        self.assertIn("world_state_restored", reasons)
        # The facts the latches now hold are the facts the milestone resolver reads.
        p = progress.progress_of(GameState(dimension="minecraft:overworld"), agent._durable)
        self.assertTrue(p.gate_lit)
        self.assertEqual(p.source["gate_lit"], "ledger")

    async def test_the_ledger_is_read_once_per_run(self) -> None:
        mcp = self._Mcp({sql: [] for sql in (perception.GATE_CHUNK_SQL,
                                            perception.PORTAL_LEDGER_SQL,
                                            perception.BED_LEDGER_SQL,
                                            perception.DIMENSION_LEDGER_SQL,
                                            perception.BEARING_SQL,
                                            perception.STRONGHOLD_FRAME_SQL,
                                            perception.STRONGHOLD_MOUTH_SQL,
                                            perception.CHECKPOINT_READ_SQL)})
        agent = self._agent(mcp)
        for _ in range(3):
            await agent._bootstrap_world(GameState())
        self.assertEqual(len(mcp.sql), 8)

    async def test_a_world_with_nothing_in_it_boots_without_a_latch(self) -> None:
        agent = self._agent(self._Mcp({}))
        await agent._bootstrap_world(GameState())
        self.assertFalse(agent._portal_lit)
        self.assertFalse(agent._end_portal_active)
        self.assertEqual(agent._durable, progress.DurableFacts())

    async def test_the_checkpoint_note_restores_the_counters(self) -> None:
        note = (perception.CHECKPOINT_PREFIX +
                ' {"pearl_wave_trips": 2, "barter_attempts": 4, "powder_cells": [[-196,-46,-98]],'
                ' "powder_bank": 12}')
        mcp = self._Mcp({perception.CHECKPOINT_READ_SQL: [[note]]})
        agent = self._agent(mcp)
        await agent._bootstrap_world(GameState())
        self.assertEqual(agent._pearl_wave_trips, 2)
        self.assertEqual(agent._barter_attempts, 4)
        self.assertEqual(agent._powder_cells, [(-196, -46, -98)])
        self.assertEqual(agent._powder_bank, 12)

    async def test_the_checkpoint_note_restores_the_nether_deposit_latch(self) -> None:
        # run322/323: a restart into a slain dragon's world still failed its goal - the note carries
        # `powder_banked`, but the cold start never read it back, so `nether_expedition_complete`
        # stayed False with the dragon's receipt latched beside it.
        note = (perception.CHECKPOINT_PREFIX +
                ' {"dragon_slain": true, "end_entered": true, "powder_banked": true}')
        mcp = self._Mcp({perception.CHECKPOINT_READ_SQL: [[note]]})
        agent = self._agent(mcp)
        await agent._bootstrap_world(GameState())
        self.assertTrue(agent._dragon_slain)
        self.assertTrue(agent._end_entered)
        self.assertTrue(agent._powder_stowed)

    async def test_the_checkpoint_note_restores_the_frame_address(self) -> None:
        # A restart at the stronghold's doorstep has to walk to the frame the last run found rather
        # than throw the eyes again: the locate phase's survey stops when a chunk loads, so the
        # confirmed cell is the only address a cold start has.
        note = (perception.CHECKPOINT_PREFIX + ' {"stronghold_frame": [-269, -36, -1819]}')
        mcp = self._Mcp({perception.CHECKPOINT_READ_SQL: [[note]]})
        agent = self._agent(mcp)
        await agent._bootstrap_world(GameState())
        self.assertEqual(agent._stronghold_frame, (-269, -36, -1819))

    async def test_the_landmark_row_restores_the_dry_entrance(self) -> None:
        # run317: the digs died on the shore column and the fallback navigated at the seabed cell
        # under the frame - twelve ticks on a column no route reaches. The mouth the tunnel
        # recorded in `stronghold_landmarks` is the walk's address there, and it outlives the
        # process like the frame row does.
        mcp = self._Mcp({
            perception.STRONGHOLD_MOUTH_SQL: [[json.dumps({"x": -312, "y": 68, "z": -1720})]],
        })
        agent = self._agent(mcp)
        await agent._bootstrap_world(GameState(dimension="minecraft:overworld"))
        self.assertEqual(agent._stronghold_entrance, (-312, 68, -1720))

    async def test_the_checkpoint_note_restores_the_entrance(self) -> None:
        # The note carries the entrance the way it carries the frame address: a restart that reads
        # the note alone - the landmark query a world without the table would fail - still walks to
        # the staircase's start instead of the seabed cell.
        note = (perception.CHECKPOINT_PREFIX + ' {"stronghold_entrance": [-312, 68, -1720]}')
        mcp = self._Mcp({perception.CHECKPOINT_READ_SQL: [[note]]})
        agent = self._agent(mcp)
        await agent._bootstrap_world(GameState())
        self.assertEqual(agent._stronghold_entrance, (-312, 68, -1720))


class CheckpointTest(unittest.IsolatedAsyncioTestCase):
    """The loop writes its own counters, and only where a phase boundary is crossed.

    Pearl waves spent, barter rolls made, the cells the powder was stowed into: the server's
    tables record actions, not decisions, so these die with the process unless the loop writes
    them down. `note_save` is a foreground action, so the note has to cost nothing on an ordinary
    tick — written when the milestone set changes, once at the end of the run, never per tick.
    """

    class _Mcp:
        def __init__(self, boom: bool = False):
            self.calls: list[dict] = []
            self.boom = boom

        async def call(self, tool, args, rationale):
            if self.boom:
                raise RuntimeError("note_save refused")
            self.calls.append({"tool": tool, "args": args})
            return SimpleNamespace(ok=True, text="", status="succeeded", action_id=None)

    def _agent(self, mcp) -> Agent:
        agent = Agent.__new__(Agent)  # bypass __init__: no Laya, no MCP session
        agent._slept_at_stronghold = False
        agent._end_entered = False
        agent._dragon_slain = False
        agent._powder_stowed = False
        agent._end_portal_cell = None
        agent.log = []
        agent.mcp = mcp
        agent._powder_bank = 0
        agent._powder_cells = []
        agent._frame_eyes = 0
        agent._end_portal_active = False
        agent._stronghold_estimated = False
        agent._stronghold_frame = None
        agent._stronghold_entrance = None
        agent._frame_relocates = 0
        agent._pearl_wave_trips = 0
        agent._barter_attempts = 0
        agent._durable = progress.DurableFacts()
        agent._checkpoint_written = None
        agent._checkpoint_warned = False
        return agent

    def _state(self, agent: Agent, **kw) -> GameState:
        gs = GameState(dimension="minecraft:overworld", **kw)
        gs.progress = progress.progress_of(gs, agent._durable)
        return gs

    async def test_a_phase_change_writes_one_note_and_a_steady_tick_writes_none(self) -> None:
        mcp = self._Mcp()
        agent = self._agent(mcp)
        gs = self._state(agent)
        await agent._maybe_checkpoint(gs, 1)
        await agent._maybe_checkpoint(gs, 2)
        await agent._maybe_checkpoint(gs, 3)
        self.assertEqual(len(mcp.calls), 1)
        # The gate lighting is a boundary: the note is written again, and only once.
        gs.portal_lit = True
        gs.progress = progress.progress_of(gs, agent._durable)
        await agent._maybe_checkpoint(gs, 4)
        self.assertEqual(len(mcp.calls), 2)
        note = mcp.calls[-1]["args"]["note"]
        self.assertTrue(note.startswith(perception.CHECKPOINT_PREFIX))
        payload = json.loads(note[len(perception.CHECKPOINT_PREFIX):].strip())
        self.assertTrue(payload["gate_lit"])
        self.assertEqual(mcp.calls[0]["args"]["context"], "phase transition at iteration 1")

    async def test_a_quarter_of_the_frame_is_a_boundary(self) -> None:
        mcp = self._Mcp()
        agent = self._agent(mcp)
        agent._stronghold_estimated = True
        gs = self._state(agent)
        await agent._maybe_checkpoint(gs, 1)
        agent._frame_eyes = 3          # still the first quarter
        gs.frame_eyes = agent._frame_eyes
        gs.progress = progress.progress_of(gs, agent._durable)
        await agent._maybe_checkpoint(gs, 2)
        self.assertEqual(len(mcp.calls), 1)
        agent._frame_eyes = 6          # the second quarter: the eye chain moved
        gs.frame_eyes = agent._frame_eyes
        gs.progress = progress.progress_of(gs, agent._durable)
        await agent._maybe_checkpoint(gs, 3)
        self.assertEqual(len(mcp.calls), 2)

    async def test_the_note_carries_the_counters_a_restart_cannot_rederive(self) -> None:
        mcp = self._Mcp()
        agent = self._agent(mcp)
        agent._pearl_wave_trips = 3
        agent._barter_attempts = 5
        agent._powder_bank = 18
        agent._powder_cells = [(-10, 70, -49)]
        agent._frame_eyes = 4
        agent._stronghold_entrance = (-312, 68, -1720)
        gs = self._state(agent)
        await agent._write_checkpoint(gs, "run end at iteration 40")
        payload = json.loads(mcp.calls[0]["args"]["note"][len(perception.CHECKPOINT_PREFIX):])
        self.assertEqual(payload["pearl_wave_trips"], 3)
        self.assertEqual(payload["barter_attempts"], 5)
        self.assertEqual(payload["powder_bank"], 18)
        self.assertEqual(payload["powder_cells"], [[-10, 70, -49]])
        self.assertEqual(payload["frame_eyes"], 4)
        self.assertEqual(payload["stronghold_entrance"], [-312, 68, -1720])
        self.assertTrue(payload["phase"])

    async def test_a_refused_note_is_logged_once_and_does_not_stop_the_run(self) -> None:
        mcp = self._Mcp(boom=True)
        agent = self._agent(mcp)
        gs = self._state(agent)
        for _ in range(3):
            await agent._maybe_checkpoint(gs, 1)
        self.assertEqual([r["reason"] for r in agent.log], ["checkpoint_unwritten"])

    async def test_a_stub_agent_without_a_written_key_still_writes(self) -> None:
        # `Agent.__new__` agents have no `__init__`, so the record of what was written is absent
        # rather than `None`; that is the same as "nothing written yet".
        agent = Agent.__new__(Agent)
        agent._slept_at_stronghold = False
        agent._end_entered = False
        agent._dragon_slain = False
        agent._powder_stowed = False
        agent._end_portal_cell = None
        agent.log = []
        agent.mcp = self._Mcp()
        agent._powder_bank = 0
        agent._powder_cells = []
        agent._frame_eyes = 0
        agent._end_portal_active = False
        agent._stronghold_estimated = False
        agent._stronghold_frame = None
        agent._stronghold_entrance = None
        agent._frame_relocates = 0
        agent._pearl_wave_trips = 0
        agent._barter_attempts = 0
        gs = GameState(dimension="minecraft:overworld")
        gs.progress = progress.progress_of(gs, agent._durable)
        await agent._maybe_checkpoint(gs, 1)
        self.assertEqual(len(agent.mcp.calls), 1)


class ContainerMissingTest(unittest.TestCase):
    """A cell the server calls "not a container" has to leave what the run remembers.

    run83 re-adopted its base from a bed a previous run left standing and took the chest
    cell banked beside it (-45,71,13) on adoption, without the cell ever being looked at;
    the world had given the chest up. Four deposits walked to the empty space, each answered
    `[CONTAINER_NOT_PRESENT] The loaded target block is air, not a chest`, and none of it
    landed: the phantom stayed the deposit's target until the run ended, every `stow_surplus`
    walked empty, and a `take_stored_food` would have paid the same walk for provisions that
    were believed to stand there. The server's word is the evidence: the cell leaves the
    network, its believed provisions leave with it, and the storage chain places a chest
    again -- the next adopted phantom dies the same first death.
    """

    MAIN = (-45, 71, 13)
    OVERFLOW = (-45, 71, 20)

    def _agent(self) -> Agent:
        agent = Agent.__new__(Agent)  # bypass __init__: no Laya, no MCP session
        agent._slept_at_stronghold = False
        agent._end_entered = False
        agent._dragon_slain = False
        agent._powder_stowed = False
        agent._end_portal_cell = None
        agent.bed_pos = None
        agent._raised = []
        agent._pearl_wave_trips = 0
        agent._nether_landmarks = []
        agent.chest_pos = ContainerMissingTest.MAIN
        agent._extra_chests = [ContainerMissingTest.OVERFLOW]
        agent._chests_full = {ContainerMissingTest.OVERFLOW}
        agent._banked_stores = ((ContainerMissingTest.MAIN, "cooked_beef", 4),)
        agent.banked = {"cooked_beef": 4}
        agent.furnace_pos = None
        agent.smoker_pos = None
        agent._furnace_contents = {}
        agent._furnace_occupied = False
        return agent

    def _deposit(self, cell: tuple[int, int, int]) -> Action:
        return Action("stow_surplus", "use_container",
                      {"operation": "deposit", "x": cell[0], "y": cell[1], "z": cell[2],
                       "items": []}, "deposit into the chest")

    def test_the_phantom_main_chest_leaves_the_network(self) -> None:
        agent = self._agent()
        agent._note_container_missing(self._deposit(self.MAIN), False,
                                      "[CONTAINER_NOT_PRESENT] The loaded target block is air, not a chest")
        self.assertIsNone(agent.chest_pos)
        self.assertEqual(agent._extra_chests, [ContainerMissingTest.OVERFLOW])
        self.assertEqual(agent._banked_stores, ())
        self.assertEqual(agent.banked, {})

    def test_the_overflow_cell_drops_from_full_and_keeps_the_main_one(self) -> None:
        agent = self._agent()
        agent._banked_stores = ((ContainerMissingTest.OVERFLOW, "cooked_beef", 4),)
        agent._note_container_missing(self._deposit(self.OVERFLOW), False,
                                      "[CONTAINER_NOT_PRESENT] ...")
        self.assertEqual(agent._extra_chests, [])
        self.assertEqual(agent._chests_full, set())
        self.assertEqual(agent._banked_stores, ())
        self.assertEqual(agent.banked, {})
        self.assertEqual(agent.chest_pos, ContainerMissingTest.MAIN)

    def test_a_furnace_answering_the_same_is_no_station_anymore(self) -> None:
        agent = self._agent()
        agent.furnace_pos = (-45, 71, 11)
        agent._furnace_contents = {"iron_ingot": 2}
        agent._furnace_occupied = True
        act = Action("collect_smelted", "use_container",
                     {"operation": "withdraw", "x": -45, "y": 71, "z": 11, "items": []},
                     "take the furnace output")
        agent._note_container_missing(act, False, "[CONTAINER_NOT_PRESENT] ...")
        self.assertIsNone(agent.furnace_pos)
        self.assertEqual(agent._furnace_contents, {})
        self.assertFalse(agent._furnace_occupied)

    def test_a_standing_furnace_the_server_cannot_open_stays(self) -> None:
        # run49: 119 drains answered this at a real furnace; forgetting it re-adopted the same
        # cell with the occupied flag wiped, and cook and drain refused each other in turn.
        agent = self._agent()
        agent.furnace_pos = (-45, 71, 11)
        agent._furnace_contents = {"iron_ingot": 2}
        agent._furnace_occupied = True
        act = Action("collect_smelted", "use_container",
                     {"operation": "withdraw", "x": -45, "y": 71, "z": 11, "items": []},
                     "take the furnace output")
        agent._note_container_missing(
            act, False, "[CONTAINER_NOT_PRESENT] The loaded target block is furnace, "
                        "not a supported location-owned container.")
        self.assertEqual(agent.furnace_pos, (-45, 71, 11))
        self.assertEqual(agent._furnace_contents, {"iron_ingot": 2})
        self.assertTrue(agent._furnace_occupied)

    def test_a_furnace_cell_turned_to_air_is_forgotten(self) -> None:
        agent = self._agent()
        agent.furnace_pos = (-45, 71, 11)
        agent._furnace_occupied = True
        act = Action("collect_smelted", "use_container",
                     {"operation": "inspect", "x": -45, "y": 71, "z": 11},
                     "look at the furnace")
        agent._note_container_missing(
            act, False, "[CONTAINER_NOT_PRESENT] The loaded target block is air, "
                        "not a supported location-owned container.")
        self.assertIsNone(agent.furnace_pos)
        self.assertFalse(agent._furnace_occupied)

    def test_a_chest_cell_holding_a_furnace_leaves_the_network(self) -> None:
        agent = self._agent()
        agent._note_container_missing(
            self._deposit(self.MAIN), False,
            "[CONTAINER_NOT_PRESENT] The loaded target block is furnace, "
            "not a supported location-owned container.")
        self.assertIsNone(agent.chest_pos)
        self.assertEqual(agent.banked, {})

    def test_a_chest_block_that_is_refused_stays_in_the_network(self) -> None:
        agent = self._agent()
        agent._note_container_missing(
            self._deposit(self.MAIN), False,
            "[CONTAINER_NOT_PRESENT] The loaded target block is chest, not loaded yet.")
        self.assertEqual(agent.chest_pos, ContainerMissingTest.MAIN)
        self.assertEqual(agent.banked, {"cooked_beef": 4})

    def test_a_successful_attempt_forgets_nothing(self) -> None:
        agent = self._agent()
        agent._note_container_missing(self._deposit(self.MAIN), True, "")
        self.assertEqual(agent.chest_pos, ContainerMissingTest.MAIN)

    def test_an_unrelated_cell_leaves_the_remembered_chest_alone(self) -> None:
        agent = self._agent()
        agent._note_container_missing(self._deposit((10, 64, 20)), False,
                                      "[CONTAINER_NOT_PRESENT] ...")
        self.assertEqual(agent.chest_pos, ContainerMissingTest.MAIN)
        self.assertEqual(agent._banked_stores, ((ContainerMissingTest.MAIN, "cooked_beef", 4),))
        self.assertEqual(agent.banked, {"cooked_beef": 4})


class StorageNetworkNotesTest(unittest.IsolatedAsyncioTestCase):
    """How the loop remembers what the server says about storage, chest by chest (run79: the
    `[CONTAINER_BATCH_INCOMPLETE]` deposit became a failed action, the one chest a dead end, and
    102 `wait` ticks followed -- because nothing recorded *which* cell was the one full, let alone
    that a second chest beside it would have had room)."""

    BASE = (-197, -47, -98)
    MAIN = (-197, -46, -97)
    OVERFLOW = (-197, -46, -95)
    FOREIGN = (40, 70, 40)          # a chest of some other base: the database has it, not us

    class _Action:
        def __init__(self, label: str, tool: str, args: dict | None = None) -> None:
            self.label = label
            self.tool = tool
            self.args = args or {}

    class _Read:
        def __init__(self, data):
            self.data, self.text = data, ""

    class _Mcp:
        def __init__(self, data):
            self.data = data
            self.calls: list[tuple[str, dict]] = []

        async def read(self, tool, args, why):
            self.calls.append((tool, args))
            return StorageNetworkNotesTest._Read(self.data)

    # Overflow chest first (the newest observation), then the main one, then a foreign base's.
    ROWS = {"response": {"data": {"result": {"query": {"rows": [
        [-197, -46, -95, '[{"item":"cooked_beef","count":12},{"item":"cobblestone","count":64}]'],
        [-197, -46, -97, '[{"item":"cooked_mutton","count":21},{"item":"rotten_flesh","count":96}]'],
        [40, 70, 40, '[{"item":"golden_carrot","count":3}]']]}}}}}

    def _agent(self, data=None) -> Agent:
        agent = Agent.__new__(Agent)
        agent._slept_at_stronghold = False
        agent._end_entered = False
        agent._dragon_slain = False
        agent._powder_stowed = False
        agent._end_portal_cell = None
        agent.bed_pos = None
        agent._raised = []
        agent._pearl_wave_trips = 0
        agent._nether_landmarks = []
        agent.base = self.BASE
        agent.chest_pos = None
        agent.banked = {}
        agent._extra_chests = []
        agent._chests_full = set()
        agent._overflow_no_support = set()
        agent._placement_refused = set()
        agent._banked_stores = ()
        agent._stock_read = None
        agent._stock_warned = False
        agent._stow_blocked = False
        agent._chest_blocked = False
        agent.log = []
        # The rest of the state `_adopt_homebase` and `_inject` read, for the two tests that
        # walk through them.
        agent.furnace_pos = None
        agent.smoker_pos = None
        agent._furnace_blocked = False
        agent._furnace_contents = {}
        agent._furnace_occupied = False
        agent._bed_base = None
        agent._bed_base_scanned = None
        agent._base_adopted = False
        agent.surface = None
        agent.build_site = None
        agent._pour_skip = set()
        agent._stance_skip = set()
        agent._rescue_skip = set()
        agent._stuck_off = set()
        agent._recover_written_off = set()
        agent._recover_unreachable = (None, 0)
        agent._boxed = (None, 0)
        agent._dig_out_tries = 0
        agent._water_ticks = 0
        agent._defer_quiet = 0
        agent._drop_hole_blocked = False
        agent._drop_hole_cell = None
        agent._drop_junk_cell = None
        agent._drop_junk_items = {}
        agent._drop_undone = 0
        agent._drop_open_pending = False
        agent._defer_quiet = 0
        agent._drop_pos = None
        agent._held_ticks = 0
        agent._drop_heading = None
        agent._heading = None
        agent._blocked_cell = None
        agent._chest_above = None
        agent._chest_above_name = None
        agent._nether_travel = 0.0
        agent._nether_last_pos = None
        agent._nether_ticks = 0
        agent._nether_arrival = None
        agent._last_dimension = None
        agent._nether_gate = None
        agent._gate_read = False
        agent._gate_scanned = None
        agent._powder_stowed = False
        agent._barter_attempts = 0
        agent._end_portal_active = False
        agent._stronghold_estimated = False
        agent._stronghold_frame = None
        agent._frame_relocates = 0
        agent._powder_exhausted = False
        agent._powder_cells = []
        agent._powder_bank = 0
        agent._frame_eyes = 0
        agent._explore_stalls = 0
        agent._portal_lit = False
        agent._portal_blocked = []
        agent._frame_complete = False
        agent._refused_frame = set()
        agent._frame_names = {}
        agent._enter_intent_ticks = 0
        agent._nether_entered = False
        agent._portal_base_scanned = None
        agent.mcp = self._Mcp(data)
        return agent

    def _deposit(self, cell) -> _Action:
        return self._Action("stow_surplus", "use_container",
                            {"operation": "deposit", "x": cell[0], "y": cell[1], "z": cell[2]})

    def test_batch_incomplete_marks_which_chest_closed(self) -> None:
        agent = self._agent()
        agent._note_container(self._deposit(self.MAIN), False,
                              "[CONTAINER_BATCH_INCOMPLETE] Only part of the offered batch fit "
                              "the container. Observed item transfers: gunpowder 0/2, "
                              "cobblestone 0/16")
        self.assertIn(self.MAIN, agent._chests_full)

    def test_a_deposit_that_worked_opens_the_cell_again(self) -> None:
        agent = self._agent()
        agent._chests_full = {self.MAIN}
        agent._note_container(self._deposit(self.MAIN), True, "")
        self.assertEqual(agent._chests_full, set())

    def test_every_other_refusal_leaves_fullness_alone(self) -> None:
        # A deposit broken off by combat contact is not a chest that ran out of space; a
        # `withdraw` says nothing about space at all.
        agent = self._agent()
        agent._note_container(self._deposit(self.MAIN), False, "[HOSTILE_CONTACT]")
        self.assertEqual(agent._chests_full, set())
        withdraw = self._Action("take_stored_food", "use_container",
                                {"operation": "withdraw", "x": self.MAIN[0],
                                 "y": self.MAIN[1], "z": self.MAIN[2]})
        agent._note_container(withdraw, False, "[CONTAINER_BATCH_INCOMPLETE]")
        self.assertEqual(agent._chests_full, set())

    def test_a_settled_transfer_refreshes_what_the_lid_is_believed_to_hold(self) -> None:
        # run202 it97-231: `take_stored_food` withdrew three mutton from the main chest, the server
        # wrote the emptied lid into its ledger, and the loop kept naming those three for 134
        # ticks - 19 `[CONTAINER_BATCH_INCOMPLETE] cooked_mutton 0/3` and 108 `wait` ticks at the
        # base, with the pearl wave waiting at a lit gate. The stock read is throttled by distance
        # (the bot has to walk 16 blocks away), and a bot standing at the chest never does. Every
        # settled transfer, either direction, refusal included, is the moment the ledger changes.
        agent = self._agent()
        agent._stock_read = (59.5, 73.0, 176.0)
        withdraw = self._Action("take_stored_food", "use_container",
                                {"operation": "withdraw", "x": self.MAIN[0],
                                 "y": self.MAIN[1], "z": self.MAIN[2]})
        agent._note_container(withdraw, True, "")
        self.assertIsNone(agent._stock_read)
        agent._stock_read = (59.5, 73.0, 176.0)
        agent._note_container(self._deposit(self.MAIN), False, "[HOSTILE_CONTACT]")
        self.assertIsNone(agent._stock_read)

    def test_only_the_full_message_blocks_the_stow_relief(self) -> None:
        # The old line blocked the deposit relief on any failure, combat included -- and the run
        # dropped what a chest standing right there could have stored.
        act = self._Action("stow_surplus", "navigate", {})
        agent = self._agent()
        agent._note_stow_blocked(act, False, "[HOSTILE_CONTACT]")
        self.assertFalse(agent._stow_blocked)
        agent._note_stow_blocked(act, False, "[CONTAINER_BATCH_INCOMPLETE]")
        self.assertTrue(agent._stow_blocked)
        deposit = self._deposit(self.MAIN)
        agent._note_stow_blocked(deposit, True, "")
        self.assertFalse(agent._stow_blocked)

    def test_an_overflow_chest_grows_the_network_not_the_main_cell(self) -> None:
        agent = self._agent()
        agent.chest_pos = self.MAIN
        agent._chests_full = {self.MAIN}
        place = self._Action("place_chest", "place_block",
                             {"block_name": "chest", "x": self.OVERFLOW[0],
                              "y": self.OVERFLOW[1], "z": self.OVERFLOW[2]})
        agent._note_placed(place)
        self.assertEqual(agent.chest_pos, self.MAIN)          # the main chest keeps its cell
        self.assertEqual(agent._extra_chests, [self.OVERFLOW])
        self.assertNotIn(self.OVERFLOW, agent._chests_full)   # a fresh chest is roomy by definition

    def test_the_first_chest_still_sets_the_main_cell(self) -> None:
        agent = self._agent()
        place = self._Action("place_chest", "place_block",
                             {"block_name": "chest", "x": self.MAIN[0],
                              "y": self.MAIN[1], "z": self.MAIN[2]})
        agent._note_placed(place)
        self.assertEqual(agent.chest_pos, self.MAIN)
        self.assertEqual(agent._extra_chests, [])

    def test_a_probe_that_walked_up_adopts_no_cell(self) -> None:
        # Live, run85: the heightless `surface_up` probe (`navigate` with `x` and `z` only)
        # answered not with `[NAVIGATION_HEIGHT_REQUIRED]` but with a walk -- the first column
        # the server could answer unambiguously -- and `_note_placed`, whose guard checked
        # only `"x"`, raised `KeyError: 'y'` in `verify` and broke the whole run at it31.
        # What names no height names no cell: the success passes by untouched.
        agent = self._agent()
        probe = self._Action("surface_up", "navigate", {"x": -36, "z": 13})
        agent._note_placed(probe)
        self.assertIsNone(agent.chest_pos)
        self.assertEqual(agent.base, self.BASE)
        self.assertEqual(agent._extra_chests, [])

    def test_a_cell_the_server_picked_is_remembered(self) -> None:
        # A `place_block` with no coordinates names no cell in its arguments: the placement
        # evidence the server returns is what says where the furnace actually stands.
        agent = self._agent()
        place = self._Action("place_furnace", "place_block", {"block_name": "furnace"})
        res = SimpleNamespace(data={"result": {"placement": {
            "requestedBlock": "furnace", "target": {"x": -161, "y": 76, "z": -71}, "placed": True}}})
        agent._note_placed(place, res)
        self.assertEqual(agent.furnace_pos, (-161, 76, -71))
        self.assertIsNone(agent.smoker_pos)

    def test_the_grounds_refusal_at_an_overflow_cell_keeps_the_chain(self) -> None:
        # One candidate is refused: the next is picked. Only the main cell's refusal gives the
        # chest chain up (`_chest_blocked`), the old verdict on the base ground.
        agent = self._agent()
        agent.chest_pos = self.MAIN
        refused = self._Action("place_chest", "place_block",
                               {"block_name": "chest", "x": self.OVERFLOW[0],
                                "y": self.OVERFLOW[1], "z": self.OVERFLOW[2]})
        agent._note_chest(refused, False, "[PLACE_NO_SUPPORT] No adjacent solid block")
        self.assertFalse(agent._chest_blocked)
        self.assertEqual(agent._overflow_no_support, {self.OVERFLOW})

    def test_the_grounds_refusal_at_the_main_cell_moves_the_picker_on(self) -> None:
        # run188: the base anchor sat on a one-block shelf, the layout's own cell refused, and
        # that one answer closed the whole chain -- no chest, a pack pinned at 36/36, and 200
        # iterations of `mine_diamond` [INVENTORY_FULL] before the run stalled on `wait`.
        agent = self._agent()
        refused = self._Action("place_chest", "place_block",
                               {"block_name": "chest", "x": self.MAIN[0],
                                "y": self.MAIN[1], "z": self.MAIN[2]})
        agent._note_chest(refused, False, "[PLACE_NO_SUPPORT] No adjacent solid block")
        self.assertFalse(agent._chest_blocked)
        self.assertEqual(agent._overflow_no_support, {self.MAIN})

    def test_a_refusal_with_no_cell_ends_the_chain(self) -> None:
        agent = self._agent()
        cellless = self._Action("place_chest", "place_block", {"block_name": "chest"})
        agent._note_chest(cellless, False, "[PLACE_NO_SUPPORT] No adjacent solid block")
        self.assertTrue(agent._chest_blocked)
        self.assertEqual(agent._overflow_no_support, set())

    async def test_the_network_read_keeps_only_its_own_cells(self) -> None:
        # The database lists every chest this bot ever opened -- including the one a *foreign*
        # base left. What the loop does not own, it cannot bank, and would not know where to
        # walk to fetch.
        agent = self._agent(self.ROWS)
        agent.chest_pos = self.MAIN
        agent._extra_chests = [self.OVERFLOW]
        await agent._note_stocked_chest(gs(pos=(0.5, 64.0, 0.5)))
        self.assertEqual(agent.banked,
                         {"cooked_beef": 12, "cooked_mutton": 21, "rotten_flesh": 96})
        self.assertEqual(agent._banked_stores,
                         ((self.OVERFLOW, "cooked_beef", 12),
                          (self.MAIN, "cooked_mutton", 21), (self.MAIN, "rotten_flesh", 96)))

    async def test_an_unadopted_read_leaves_the_bank_empty_rather_than_guessing(self) -> None:
        # Fresh restart, network unknown: rows exist but no cell is owned -- the aggregate stays
        # empty instead of adopting some other base's chest into the bank.
        agent = self._agent(self.ROWS)
        await agent._note_stocked_chest(gs(pos=(0.5, 64.0, 0.5)))
        self.assertEqual(agent.banked, {})
        self.assertEqual(agent._banked_stores, ())

    def test_a_restart_adopts_the_overflow_chest_next_to_the_main_one(self) -> None:
        # The chest scan sees every chest near the base. Left alone, the network's overflow
        # would go blind after a restart: its provisions stay in the server's database behind a
        # cell the loop no longer owns.
        agent = self._agent()
        agent.chest_pos = self.MAIN
        g = gs(resources={"chest": [BlockHit("chest", "chest", self.MAIN[0], self.MAIN[1],
                                             self.MAIN[2], 1.0),
                                    BlockHit("chest", "chest", self.OVERFLOW[0], self.OVERFLOW[1],
                                             self.OVERFLOW[2], 5.0)]})
        agent._adopt_homebase(g)
        self.assertEqual(agent.chest_pos, self.MAIN)
        self.assertEqual(agent._extra_chests, [self.OVERFLOW])

    def test_inject_carries_the_network_into_the_state(self) -> None:
        agent = self._agent()
        agent.chest_pos = self.MAIN
        agent._extra_chests = [self.OVERFLOW]
        agent._chests_full = {self.MAIN}
        agent._overflow_no_support = {self.OVERFLOW}
        agent._banked_stores = ((self.MAIN, "cooked_mutton", 21),)
        g = agent._inject(gs())
        self.assertEqual(g.extra_chests, (self.OVERFLOW,))
        self.assertEqual(g.chests_full, frozenset({self.MAIN}))
        self.assertEqual(g.overflow_skip, frozenset({self.OVERFLOW}))
        self.assertEqual(g.banked_stores, ((self.MAIN, "cooked_mutton", 21),))


class PortalBaseAdoptTest(unittest.IsolatedAsyncioTestCase):
    """A restart re-anchors the home base on the lit portal a previous run left standing.

    `base` is per-run state, but the portal is a real block; its opening corner inverts
    `_portal_site`, so the adopted base puts the frame plane back on the standing obsidian and
    `go_home` walks the bot to it. Without this the loop drifts off to `explore`, and it cannot
    rebuild a portal either (with flint and steel crafted and the obsidian spent, `mine_obsidian`
    is latched off)."""

    class _Read:
        def __init__(self, data):
            self.data = data
            self.text = None

    class _Mcp:
        def __init__(self, data):
            self.data = data
            self.calls: list = []

        async def read(self, tool, args, why):
            self.calls.append((tool, args))
            return PortalBaseAdoptTest._Read(self.data)

    # A lit portal at x=-154..-153, y=63..65, z=257, read at ~76 m - beyond RESOURCE_RADIUS.
    _FIND = {"response": {"data": {"result": {"blocks": {"find": [
        {"name": "nether_portal", "found": 6, "listed": [
            {"x": -154, "y": 63, "z": 257, "name": "nether_portal", "distance": 76.0},
            {"x": -153, "y": 65, "z": 257, "name": "nether_portal", "distance": 76.4},
        ]},
    ]}}}}}
    _NONE = {"response": {"data": {"result": {"blocks": {"find": [
        {"name": "nether_portal", "found": 0, "listed": []}]}}}}}

    def _agent(self, data) -> Agent:
        agent = Agent.__new__(Agent)  # bypass __init__: no Laya, no MCP session
        agent._slept_at_stronghold = False
        agent._end_entered = False
        agent._dragon_slain = False
        agent._powder_stowed = False
        agent._end_portal_cell = None
        agent.bed_pos = None
        agent._raised = []
        agent._pearl_wave_trips = 0
        agent._nether_landmarks = []
        agent.base = None
        agent.chest_pos = None
        agent._extra_chests = []
        agent._chests_full = set()
        agent._overflow_no_support = set()
        agent._placement_refused = set()
        agent._banked_stores = ()
        agent.banked = {}
        agent.furnace_pos = None
        agent.smoker_pos = None
        agent._furnace_blocked = False
        agent._furnace_contents = {}
        agent._furnace_occupied = False
        agent._base_adopted = False
        agent._portal_base_scanned = None
        agent.surface = None
        agent._blocked_cell = None
        agent._chest_above = None
        agent._chest_above_name = None
        agent.mcp = self._Mcp(data)
        return agent

    @staticmethod
    def _geared(**inv) -> GameState:
        return gs(pos=(-178.5, 68.0, 329.5),
                  tools={"pickaxe": "diamond", "sword": "diamond"},
                  inventory={"crafting_table": 1, **inv},
                  armor={slot: {"item": f"diamond_{slot}"}
                         for slot in ("helmet", "chestplate", "leggings", "boots")},
                  offhand="shield")

    async def test_adopts_the_base_from_a_portal_past_the_scan(self) -> None:
        agent = self._agent(self._FIND)
        await agent._adopt_portal_base(self._geared())
        self.assertEqual(agent.base, (-156, 62, 257))   # corner - (2, 1, 0)
        self.assertTrue(agent._base_adopted)
        self.assertEqual(agent.mcp.calls[0][0], "view_blocks")

    async def test_no_lit_portal_leaves_the_base_unset(self) -> None:
        agent = self._agent(self._NONE)
        await agent._adopt_portal_base(self._geared())
        self.assertIsNone(agent.base)
        self.assertFalse(agent._base_adopted)

    async def test_a_scan_that_found_nothing_does_not_lock_out_the_next_one(self) -> None:
        # Live, run59. The throttle is measured from the cell the bot last looked from, so a
        # *failed* look used to burn that cell - and with it every look from the eight cells
        # around it. The run started with no base, so it walked home, retired its guess, and then
        # `_adopt_portal_base` declined to look again because it had already looked four metres
        # away. The lit gate went unnamed and a second base was raised beside it.
        agent = self._agent(self._NONE)
        await agent._adopt_portal_base(self._geared())
        self.assertIsNone(agent.base)
        self.assertIsNone(agent._portal_base_scanned)     # a failed look is not a look

        # Same cell, gate now in view: the base is found.
        agent.mcp = self._Mcp(self._FIND)
        await agent._adopt_portal_base(self._geared())
        self.assertEqual(agent.base, (-156, 62, 257))

    async def test_the_throttle_still_holds_after_a_scan_that_did_find_the_gate(self) -> None:
        # The other half: the guard is not simply gone. A cell that was read successfully is not
        # re-read while the bot stands on it - and it is read again as soon as it walks off.
        agent = self._agent(self._FIND)
        near = self._geared()
        await agent._adopt_portal_base(near)
        self.assertEqual(agent.base, (-156, 62, 257))

        agent.base = None                     # the anchor retired the guess
        agent.mcp.calls.clear()
        await agent._adopt_portal_base(near)  # same cell, within 8
        self.assertEqual(agent.mcp.calls, [])

        far = gs(pos=(-178.5, 68.0, 341.5),         # 12 blocks on, same kit
                 tools={"pickaxe": "diamond", "sword": "diamond"},
                 inventory={"crafting_table": 1},
                 armor={slot: {"item": f"diamond_{slot}"}
                        for slot in ("helmet", "chestplate", "leggings", "boots")},
                 offhand="shield")
        await agent._adopt_portal_base(far)
        self.assertEqual(len(agent.mcp.calls), 1)
        self.assertEqual(agent.base, (-156, 62, 257))

    async def test_skips_once_a_base_is_set(self) -> None:
        agent = self._agent(self._FIND)
        agent.base = (-1, 2, 3)
        await agent._adopt_portal_base(self._geared())
        self.assertEqual(agent.base, (-1, 2, 3))
        self.assertEqual(agent.mcp.calls, [])

    async def test_skips_before_the_bot_can_light_a_gate(self) -> None:
        # No flint and steel, no diamond kit: nothing in this run has ever built a gate, so a lit
        # portal found now belongs to someone else and adopting it would move the base off a
        # half-built site of our own.
        agent = self._agent(self._FIND)
        await agent._adopt_portal_base(gs(pos=(0.0, 64.0, 0.0)))
        self.assertIsNone(agent.base)
        self.assertEqual(agent.mcp.calls, [])

    async def test_adopts_with_the_flint_and_steel_alone(self) -> None:
        # The case that lost run43 its base: dead in the Nether, no diamond kit, but the flint and
        # steel still in the pack - the gate and the chest a previous run built were standing.
        agent = self._agent(self._FIND)
        await agent._adopt_portal_base(gs(pos=(-178.5, 68.0, 329.5),
                                         inventory={"flint_and_steel": 1}))
        self.assertEqual(agent.base, (-156, 62, 257))
        self.assertTrue(agent._base_adopted)

    async def test_a_diamond_pickaxe_admits_the_gate_without_the_shield(self) -> None:
        # run125: the whole diamond set worn, no shield in the off-hand, no flint and steel in the
        # pack. `_gear_ready` is the departure chain's test and it demands the shield; adoption only
        # has to ask whether this run could have mined the obsidian at all. With the gate shut the
        # base stayed unset for 600 ticks beside a portal the world reported six times.
        agent = self._agent(self._FIND)
        await agent._adopt_portal_base(gs(pos=(-178.5, 68.0, 329.5),
                                         tools={"pickaxe": "diamond", "sword": "diamond"},
                                         inventory={"diamond_pickaxe": 2},
                                         armor={slot: {"item": f"diamond_{slot}"}
                                                for slot in ("helmet", "chestplate", "leggings",
                                                            "boots")}))
        self.assertEqual(agent.base, (-156, 62, 257))
        self.assertTrue(agent._base_adopted)

    async def test_a_bot_at_the_nether_gate_does_not_adopt_it_as_home(self) -> None:
        # A run starts where the previous one left the bot: in the Nether, at the open gate. The
        # corner inversion names an Overworld frame plane, so the down-side portal is not a base -
        # `go_home` would walk to a cell with no bed and no chest.
        agent = self._agent(self._FIND)
        await agent._adopt_portal_base(gs(pos=(-154.5, 63.0, 257.5),
                                         dimension="minecraft:the_nether",
                                         tools={"pickaxe": "diamond", "sword": "diamond"},
                                         inventory={"diamond_pickaxe": 2}))
        self.assertIsNone(agent.base)
        self.assertFalse(agent._base_adopted)

    async def test_the_chest_beside_the_adopted_gate_comes_back_too(self) -> None:
        # The whole point of re-anchoring: the goal stows the blaze powder in the chest at the
        # portal, so a base adopted from the gate has to bring the chest and the furnace with it -
        # live, run43 died in the Nether and would have re-based on open ground, chest included.
        agent = self._agent(self._FIND)
        agent.chest_pos = None
        agent._extra_chests = []
        agent._chests_full = set()
        agent._overflow_no_support = set()
        agent._placement_refused = set()
        agent._banked_stores = ()
        agent.banked = {}
        agent.furnace_pos = None
        agent.smoker_pos = None
        agent._furnace_blocked = False
        await agent._adopt_portal_base(gs(pos=(-178.5, 68.0, 329.5),
                                         inventory={"flint_and_steel": 1}))
        g = gs(pos=(-178.5, 68.0, 329.5), inventory={"flint_and_steel": 1},
               resources={"chest": [BlockHit("chest", "container", -154, 63, 258, 30.0)],
                          "furnace": [BlockHit("furnace", "container", -155, 63, 258, 30.0)]})
        agent._adopt_homebase(g)
        self.assertEqual(agent.chest_pos, (-154, 63, 258))
        self.assertEqual(agent.furnace_pos, (-155, 63, 258))

    def test_inject_hands_the_adopted_flag_to_the_state(self) -> None:
        agent = self._agent(self._FIND)
        agent._base_adopted = True
        agent._pour_skip = set()
        agent._stance_skip = set()
        agent._rescue_skip = set()
        agent._stuck_code = {}
        agent._stuck_reps = {}
        agent._stuck_off = {}
        agent._bed_base = None
        agent._bed_base_scanned = None
        agent._recover_written_off = set()
        agent._recover_unreachable = (None, 0)
        agent._boxed = (None, 0)
        agent._dig_out_tries = 0
        agent._drop_hole_blocked = False
        agent._drop_hole_cell = None
        agent._drop_junk_cell = None
        agent._drop_junk_items = {}
        agent._drop_undone = 0
        agent._drop_open_pending = False
        agent._defer_quiet = 0
        agent._drop_pos = None
        agent._held_ticks = 0
        agent._drop_heading = None
        agent._heading = None
        agent._chest_blocked = False
        agent._furnace_blocked = False
        agent._furnace_contents = {}
        agent._furnace_occupied = False
        agent.furnace_pos = None
        agent.smoker_pos = None
        agent.build_site = None
        agent._portal_blocked = []
        agent._frame_complete = False
        agent._refused_frame = set()
        agent._frame_names = {}
        agent._enter_intent_ticks = 0
        agent._nether_entered = False
        agent._nether_travel = 0.0
        agent._nether_last_pos = None
        agent._nether_ticks = 0
        agent._nether_arrival = None
        agent._last_dimension = None
        agent._nether_gate = None
        agent._gate_read = False
        agent._gate_scanned = None
        agent._powder_stowed = False
        agent._barter_attempts = 0
        agent._end_portal_active = False
        agent._stronghold_estimated = False
        agent._stronghold_frame = None
        agent._frame_relocates = 0
        agent._powder_exhausted = False
        agent._powder_cells = []
        agent._powder_bank = 0
        agent._frame_eyes = 0
        agent._explore_stalls = 0
        agent._portal_lit = False
        self.assertTrue(agent._inject(gs()).base_adopted)


class BedSiteScanTest(unittest.IsolatedAsyncioTestCase):
    """A standing bed becomes the base only once the loop has proven its ground carries the frame.

    Live, run17: the bot slept underground during the iron phase and `_adopt_homebase` took that
    bed as the base with no clearance check, so the frame was raised into a stone roof -- the top
    and western cells stayed stone and `light_portal` answered `[PORTAL_NO_FRAME]` on 150 ticks.
    The scan now reads the ground around the bed, exactly as `_scan_build_site` does for the bot,
    and only a bed whose site fits the frame is adopted.
    """

    class _Read:
        def __init__(self, data):
            self.data = data
            self.text = None

    class _Mcp:
        """A `view_blocks box` reader over a fixed sparse grid (missing cells read as air)."""

        def __init__(self, grid):
            self.grid = grid
            self.calls: list = []

        async def read(self, tool, args, why):
            self.calls.append((tool, args))
            box = args["box"]
            cx, cy, cz = box["x"], box["y"], box["z"]
            hw, hh = box["half_width"], box["half_height"]
            layers = []
            for y in range(cy - hh, cy + hh + 1):
                rows = []
                for z in range(cz - hw, cz + hw + 1):
                    rows.append({"z": z, "blocks": [
                        self.grid.get((x, y, z), "air")
                        for x in range(cx - hw, cx + hw + 1)]})
                layers.append({"y": y, "rows": rows})
            data = {"response": {"data": {"result": {"blocks": {"box": {
                "center": {"x": cx, "y": cy, "z": cz}, "halfWidth": hw,
                "layers": layers}}}}}}
            return BedSiteScanTest._Read(data)

    @staticmethod
    def _grid(ground: int = 63, roof: bool = False) -> dict:
        grid = {}
        for x in range(-6, 10):
            for z in range(-4, 5):
                for y in range(ground + 1, 72):
                    grid[(x, y, z)] = "stone" if roof else "air"
                grid[(x, ground, z)] = "grass_block"
                grid[(x, ground - 1, z)] = "dirt"
        grid[(0, ground + 1, 0)] = "white_bed"      # the bed the run laid
        return grid

    def _agent(self, grid) -> Agent:
        agent = Agent.__new__(Agent)  # bypass __init__: no Laya, no MCP session
        agent._slept_at_stronghold = False
        agent._end_entered = False
        agent._dragon_slain = False
        agent._powder_stowed = False
        agent._end_portal_cell = None
        agent.bed_pos = None
        agent._raised = []
        agent._pearl_wave_trips = 0
        agent._nether_landmarks = []
        agent.base = None
        agent.chest_pos = None
        agent._extra_chests = []
        agent._chests_full = set()
        agent._overflow_no_support = set()
        agent._placement_refused = set()
        agent._banked_stores = ()
        agent.banked = {}
        agent.furnace_pos = None
        agent.smoker_pos = None
        agent._furnace_blocked = False
        agent._furnace_contents = {}
        agent._furnace_occupied = False
        agent._bed_base = None
        agent._bed_base_scanned = None
        agent.mcp = self._Mcp(grid)
        return agent

    @staticmethod
    def _near_bed(**kw) -> GameState:
        return gs(pos=(0.5, 64.0, 0.5), resources={
            "white_bed": [BlockHit("white_bed", "white_bed", 0, 64, 0, 1.0)]}, **kw)

    async def test_a_clear_bed_site_is_recorded_and_adopted(self) -> None:
        agent = self._agent(self._grid())
        g = self._near_bed()
        await agent._scan_bed_site(g)
        self.assertEqual(agent._bed_base, (0, 63, 0))
        self.assertEqual(agent.mcp.calls[0][0], "view_blocks")
        agent._adopt_homebase(g)
        self.assertEqual(agent.base, (0, 63, 0))

    async def test_an_underground_bed_records_no_base(self) -> None:
        agent = self._agent(self._grid(roof=True))
        g = self._near_bed()
        await agent._scan_bed_site(g)
        self.assertIsNone(agent._bed_base)
        agent._adopt_homebase(g)
        self.assertIsNone(agent.base)  # left for `establish_base` to anchor a usable site

    async def test_the_read_is_paid_once_per_bed(self) -> None:
        agent = self._agent(self._grid())
        g = self._near_bed()
        await agent._scan_bed_site(g)
        calls = len(agent.mcp.calls)
        await agent._scan_bed_site(g)
        self.assertEqual(len(agent.mcp.calls), calls)

    async def test_skips_without_a_bed_in_reach(self) -> None:
        agent = self._agent(self._grid())
        await agent._scan_bed_site(gs(pos=(0.5, 64.0, 0.5)))
        self.assertIsNone(agent._bed_base)
        self.assertEqual(agent.mcp.calls, [])

    async def test_skips_once_a_base_is_set(self) -> None:
        agent = self._agent(self._grid())
        agent.base = (-1, 2, 3)
        await agent._scan_bed_site(self._near_bed())
        self.assertEqual(agent.mcp.calls, [])


class SearchIsPaidForInMetresTest(unittest.IsolatedAsyncioTestCase):
    """A search budget has to be spent on searching.

    `_nether_hopeless` counted decisions - twenty-four of them - and a decision is not search.
    Live, run70: nineteen of the twenty-four ticks that ended the hunt were `body owner:
    hostile_reflex`. The bot stood at 108 m from its own portal and was shot at, and the budget
    was spent on being shot at. The hunt ended with zero blaze rods and no fortress in sight, on
    a trip that had barely begun.

    The unit is now ground covered, `nether_travel`, accumulated since the crossing and reset with
    it. `NETHER_HOPELESS_TICKS` stays as the backstop, because a bot the reflex has pinned covers
    no ground at all and something still has to end the trip.
    """

    async def test_standing_still_never_spends_the_budget(self) -> None:
        agent = self._agent()
        g = gs(pos=(40.5, 70.0, -9.5), dimension="minecraft:the_nether")
        agent._note_dimension(g)
        for _ in range(60):
            agent._note_dimension(g)          # the same cell: pinned by the reflex, no ground
        self.assertEqual(agent._nether_travel, 0.0)
        self.assertEqual(agent._nether_ticks, 61)

    async def test_walking_accumulates_ground_covered(self) -> None:
        agent = self._agent()
        agent._note_dimension(gs(pos=(40.5, 70.0, -9.5), dimension="minecraft:the_nether"))
        agent._note_dimension(gs(pos=(60.5, 70.0, -9.5), dimension="minecraft:the_nether"))
        agent._note_dimension(gs(pos=(80.5, 70.0, -9.5), dimension="minecraft:the_nether"))
        self.assertAlmostEqual(agent._nether_travel, 40.0)

    async def test_the_meter_counter_is_in_the_logged_state(self) -> None:
        # Without this the whole thing is unfalsifiable: there would be no way to say afterwards
        # whether the bot searched or stood still. The same rule as the furnace facts.
        from mlaya.perception import GameState
        from mlaya.actions import _nether_hopeless, NETHER_SEARCH_M
        g = GameState(nether_travel=NETHER_SEARCH_M + 1)
        rebuilt = GameState.from_state(g.as_state())
        self.assertEqual(rebuilt.nether_travel, NETHER_SEARCH_M + 1)
        self.assertTrue(_nether_hopeless(rebuilt))
        g.nether_travel = 0.0
        self.assertFalse(_nether_hopeless(GameState.from_state(g.as_state())))

    async def test_the_counter_resets_on_the_way_home(self) -> None:
        agent = self._agent()
        agent._nether_travel = 300.0
        agent._nether_last_pos = (10.0, 10.0)
        agent._note_dimension(gs(pos=(1.0, 64.0, 1.0), dimension="minecraft:overworld"))
        self.assertEqual(agent._nether_travel, 0.0)
        self.assertIsNone(agent._nether_last_pos)

    def _agent(self):
        from mlaya.graph import Agent
        from mlaya.config import Settings
        agent = Agent.__new__(Agent)
        agent._slept_at_stronghold = False
        agent._end_entered = False
        agent._dragon_slain = False
        agent._powder_stowed = False
        agent._end_portal_cell = None
        agent.bed_pos = None
        agent._raised = []
        agent._pearl_wave_trips = 0
        agent._nether_landmarks = []
        agent.settings = Settings()
        agent._enter_intent_ticks = 0
        agent._nether_entered = False
        agent._nether_travel = 0.0
        agent._nether_last_pos = None
        agent._nether_ticks = 0
        agent._nether_travel = 0.0
        agent._nether_last_pos = None
        agent._nether_arrival = None
        agent._last_dimension = None
        agent._nether_gate = None
        agent._gate_read = False
        agent._gate_scanned = None
        return agent


class NetherCrossingTest(unittest.TestCase):
    """The loop side of the Nether trip: the intended crossing, and the trip's goal.

    Two things cannot live in `actions` alone. The `_in_portal` rescue has to stand down for a
    crossing the loop actually chose, and the powder that reaches the chest has to be remembered
    as a fact of the run rather than re-read out of a chest every tick.
    """

    def _agent(self) -> Agent:
        agent = Agent.__new__(Agent)  # bypass __init__: no Laya, no MCP session
        agent._slept_at_stronghold = False
        agent._end_entered = False
        agent._dragon_slain = False
        agent._powder_stowed = False
        agent._end_portal_cell = None
        agent.bed_pos = None
        agent._raised = []
        agent._pearl_wave_trips = 0
        agent._nether_landmarks = []
        agent.base = None
        agent.surface = None
        agent.chest_pos = None
        agent._extra_chests = []
        agent._chests_full = set()
        agent._overflow_no_support = set()
        agent._placement_refused = set()
        agent._banked_stores = ()
        agent.banked = {}
        agent.furnace_pos = None
        agent.smoker_pos = None
        agent.build_site = None
        agent._base_adopted = False
        agent._pour_skip = set()
        agent._stance_skip = set()
        agent._rescue_skip = set()
        agent._stuck_code = {}
        agent._stuck_reps = {}
        agent._stuck_off = {}
        agent._bed_base = None
        agent._bed_base_scanned = None
        agent._recover_written_off = set()
        agent._recover_unreachable = (None, 0)
        agent._boxed = (None, 0)
        agent._dig_out_tries = 0
        agent._drop_hole_blocked = False
        agent._drop_hole_cell = None
        agent._drop_junk_cell = None
        agent._drop_junk_items = {}
        agent._drop_undone = 0
        agent._drop_open_pending = False
        agent._defer_quiet = 0
        agent._drop_pos = None
        agent._held_ticks = 0
        agent._drop_heading = None
        agent._heading = None
        agent._chest_blocked = False
        agent._furnace_blocked = False
        agent._furnace_contents = {}
        agent._furnace_occupied = False
        agent._blocked_cell = None
        agent._chest_above = None
        agent._chest_above_name = None
        agent._portal_blocked = []
        agent._frame_complete = False
        agent._refused_frame = set()
        agent._frame_names = {}
        agent._enter_intent_ticks = 0
        agent._nether_entered = False
        agent._nether_travel = 0.0
        agent._nether_last_pos = None
        agent._nether_ticks = 0
        agent._nether_arrival = None
        agent._last_dimension = None
        agent._nether_gate = None
        agent._gate_read = False
        agent._gate_scanned = None
        agent._nether_ticks = 0
        agent._powder_stowed = False
        agent._barter_attempts = 0
        agent._end_portal_active = False
        agent._stronghold_estimated = False
        agent._stronghold_frame = None
        agent._frame_relocates = 0
        agent._powder_exhausted = False
        agent._powder_cells = []
        agent._powder_bank = 0
        agent._frame_eyes = 0
        agent._explore_stalls = 0
        agent._portal_lit = False
        agent._water_ticks = 0
        agent._defer_quiet = 0
        agent.settings = Settings()
        return agent

    def _in_gate(self) -> GameState:
        """The bot standing in the gate, in the state the loop hands `candidates`."""
        g = gs(pos=(-194.5, -46.0, -97.5), base=(-197, -47, -98), dimension="minecraft:overworld",
               health=20.0, food=18.0)
        # The feet and head cells are portal blocks (the mid-teleport case) and one block east is
        # the frame, so this reads as "halfway through the gate" exactly like a live tick does.
        g.resources = {"nether_portal": [BlockHit("nether_portal", "nether_portal",
                                                  -195, -46, -98, 0.4),
                                         BlockHit("nether_portal", "nether_portal",
                                                  -195, -45, -98, 0.9)],
                       "obsidian": [BlockHit("obsidian", "obsidian", -194, -46, -98, 1.0)]}
        return g

    def test_a_chosen_crossing_stands_the_rescue_down(self) -> None:
        agent = self._agent()
        g = self._in_gate()
        # Untouched by any crossing: the rescue owns the tick, as it must.
        self.assertEqual(candidates(agent._inject(g)), ["leave_portal"])
        agent._note_crossing(Action("enter_portal", "enter_nether_portal",
                                    {"x": -195, "y": -46, "z": -98}, ""))
        self.assertNotEqual(candidates(agent._inject(self._in_gate())), ["leave_portal"])

    def test_the_rescue_comes_back_after_the_crossing_window(self) -> None:
        # The intent is a short countdown, not a switch: a gate the bot walks into later on must
        # be rescued again, or the rescue would be disabled for the rest of the run.
        agent = self._agent()
        agent._note_crossing(Action("enter_portal", "enter_nether_portal",
                                    {"x": -195, "y": -46, "z": -98}, ""))
        for _ in range(PORTAL_INTENT_TICKS):
            agent._note_dimension(self._in_gate())
        self.assertEqual(candidates(agent._inject(self._in_gate())), ["leave_portal"])

    def test_ordinary_actions_never_open_the_window(self) -> None:
        agent = self._agent()
        agent._note_crossing(Action("mine_stone", "collect_block",
                                    {"block_name": "stone", "count": 8}, ""))
        self.assertEqual(candidates(agent._inject(self._in_gate())), ["leave_portal"])

    def test_a_refused_crossing_returns_the_tick_to_the_rescue(self) -> None:
        # Live, run164 it119-121: the bot stood in its own gate, `enter_portal` was offered,
        # and the server answered `[PORTAL_ALREADY_INSIDE]` three times while `leave_portal` —
        # the step that owns a body in the gate — could not take the tick until the intent
        # window had run out. A refusal that names the gate closes the window on the spot.
        agent = self._agent()
        agent._note_crossing(Action("enter_portal", "enter_nether_portal",
                                    {"x": -195, "y": -46, "z": -98}, ""),
                             "[PORTAL_ALREADY_INSIDE] The bot already occupies this nether_portal")
        self.assertEqual(candidates(agent._inject(self._in_gate())), ["leave_portal"])

    def test_a_refusal_that_names_something_else_keeps_the_window(self) -> None:
        # The crossing is still owed: a mob holding the body or a low supply answer must not
        # hand the gate to the rescue and walk the bot back out.
        agent = self._agent()
        agent._note_crossing(Action("enter_portal", "enter_nether_portal",
                                    {"x": -195, "y": -46, "z": -98}, ""),
                             "[HOSTILE_CONTACT] a blaze is in contact")
        self.assertNotEqual(candidates(agent._inject(self._in_gate())), ["leave_portal"])

    def test_a_refused_way_home_returns_the_tick_to_the_rescue_too(self) -> None:
        # Live, run167 it74-76: the bot crossed in with a full pack, `_nether_must_return` sent it
        # straight back, and the server answered `[PORTAL_ALREADY_INSIDE]` three times because the
        # body stood in the destination gate. Every retry re-armed the window, the rescue never
        # fired, and the ladder fell to `explore` - 300 blocks away from its own gate. The same
        # closing rule applies to the way home: step out, then call the crossing from outside.
        agent = self._agent()
        agent._note_crossing(Action("leave_nether", "enter_nether_portal",
                                    {"x": -195, "y": -46, "z": -98}, ""),
                             "[PORTAL_ALREADY_INSIDE] The bot already occupies this nether_portal")
        self.assertEqual(candidates(agent._inject(self._in_gate())), ["leave_portal"])

    def test_a_stopped_march_is_counted_and_a_partial_one_is_not(self) -> None:
        # Live, run164 it159-161: three identical eastward marches from (132, 41, 0) answered
        # "no path or usable partial route found" and the body never moved, so every tick aimed
        # at the same air. A partial route that ran out of chunk columns did move, and turning
        # away from ground that worked would be the wrong lesson.
        agent = self._agent()
        march = Action("search_enderman", "explore_frontier", {"heading": 90.0, "chunks": 8}, "")
        agent._note_explore(march, False,
                            "[EXPLORATION_ROUTE_STOPPED] Pathfinder stopped: search timed out "
                            "after 2000 ms compute; no path or usable partial route found.")
        self.assertEqual(agent._explore_stalls, 1)
        agent._note_explore(march, False,
                            "[EXPLORATION_INCOMPLETE] The bounded route expanded 1/8 requested "
                            "frontier chunk columns.")
        self.assertEqual(agent._explore_stalls, 1)
        # Only marches are counted; an unrelated action's text cannot turn the next bearing.
        agent._note_explore(Action("mine_stone", "collect_block", {}, ""), False,
                            "[EXPLORATION_ROUTE_STOPPED] not this action")
        self.assertEqual(agent._explore_stalls, 1)

    def test_the_first_march_that_moves_clears_the_stall_count(self) -> None:
        agent = self._agent()
        march = Action("explore", "explore_frontier", {"heading": 90.0, "chunks": 8}, "")
        agent._note_explore(march, False, "[EXPLORATION_NO_FORWARD_PROGRESS] no measurable progress")
        agent._note_explore(march, False, "[EXPLORATION_ROUTE_STOPPED] search timed out")
        self.assertEqual(agent._inject(gs()).explore_stalls, 2)
        agent._note_explore(march, True, "")
        self.assertEqual(agent._explore_stalls, 0)
        self.assertEqual(agent._inject(gs()).explore_stalls, 0)

    def test_leaving_the_nether_clears_the_stalls_for_the_next_trip(self) -> None:
        # A stalled march is a fact about one trip's terrain. The next crossing starts at the gate
        # in a new neighbourhood, so the turn budget is not spent by the last trip - and the pearl
        # wave's stall cap cannot lock the hunt out across trips.
        agent = self._agent()
        agent._last_dimension = "minecraft:the_nether"
        agent._explore_stalls = 3
        agent._note_dimension(gs(dimension="minecraft:overworld"))
        self.assertEqual(agent._explore_stalls, 0)

    def test_a_hop_the_ground_refused_is_counted_at_its_cell(self) -> None:
        # Live, run149 it156-161 and it318-320: sixteen identical `[NAVIGATION_TARGET_UNSUPPORTED]`
        # on one 120 m hop. The body never moved, so every tick aimed at the same air.
        agent = self._agent()
        hop = Action("leave_nether", "navigate", {"x": -1460, "y": 66, "z": -519}, "")
        agent._note_nether_hop(hop, False, "[NAVIGATION_TARGET_UNSUPPORTED] no footing")
        self.assertEqual(agent._nether_hop, ((-1460, -519), 1))
        agent._note_nether_hop(hop, False, "[NAVIGATION_TARGET_UNSUPPORTED] no footing")
        self.assertEqual(agent._nether_hop, ((-1460, -519), 2))
        self.assertEqual(agent._inject(GameState()).nether_hop_repeats, 2)
        # A hop that walked is not the terrain saying no.
        agent._note_nether_hop(hop, True, "")
        self.assertEqual(agent._nether_hop, (None, 0))
        # Neither is a mob holding the body.
        agent._note_nether_hop(hop, False, "[HOSTILE_CONTACT] evade response")
        self.assertEqual(agent._nether_hop, (None, 0))

    def test_a_hop_the_pathfinder_could_not_route_is_counted_too(self) -> None:
        # Live, run210 it339-342: three `[NAVIGATION_STOPPED] ... no path or usable partial route
        # found ... visited 97705 nodes` in a row on the 120 m exit hop, the body drifting 23 blocks
        # between attempts. A cell-keyed streak resets on every drift, so the hop stays 120 m and
        # the search times out on the same length forever; the timeout is a fact about the hop, not
        # the cell, so it counts on the hop.
        agent = self._agent()
        stop = ("[NAVIGATION_STOPPED] Pathfinder stopped: search timed out after 2000 ms compute "
                "(limit 2000 ms); no path or usable partial route found; visited 97705 nodes")
        agent._note_nether_hop(Action("leave_nether", "navigate", {"x": 141, "y": 68, "z": 318}, ""),
                              False, stop)
        self.assertEqual(agent._nether_hop, ("hop", 1))
        agent._note_nether_hop(Action("leave_nether", "navigate", {"x": 138, "y": 68, "z": 296}, ""),
                              False, stop)
        self.assertEqual(agent._nether_hop, ("hop", 2))
        self.assertEqual(agent._inject(GameState()).nether_hop_repeats, 2)
        # A stop the reflex held the body through is not the hop being too long.
        agent._note_nether_hop(Action("leave_nether", "navigate", {"x": 138, "y": 68, "z": 296}, ""),
                              False, "[NAVIGATION_STOPPED] repeated_movement_failure")
        self.assertEqual(agent._nether_hop, ("hop", 2))
        # A hop that walked clears it.
        agent._note_nether_hop(Action("leave_nether", "navigate", {"x": 138, "y": 68, "z": 296}, ""),
                              True, "")
        self.assertEqual(agent._nether_hop, (None, 0))

    def test_a_portal_stop_at_the_frame_is_counted_too(self) -> None:
        # Live, run210 it518-520: three `[PORTAL_STOPPED] Portal entry stopped: search timed out ...
        # no path or usable partial route found ... closest node was -9,18,-4` on one exit, the body
        # 48 blocks under its gate. The crossing is the exit walk being refused, so it feeds the
        # same counter `_exit_climb` shrinks on.
        agent = self._agent()
        stop = ("[PORTAL_STOPPED] Portal entry stopped: search timed out after 2000 ms compute "
                "(limit 2000 ms); no path or usable partial route found; visited 82701 nodes, "
                "generated 105778; closest node was -9,18,-4")
        agent._note_nether_hop(Action("leave_nether", "enter_nether_portal",
                                      {"x": -9, "y": 66, "z": -4}, ""), False, stop)
        self.assertEqual(agent._nether_hop, ("hop", 1))
        agent._note_nether_hop(Action("leave_nether", "enter_nether_portal",
                                      {"x": -9, "y": 66, "z": -4}, ""), False, stop)
        self.assertEqual(agent._nether_hop, ("hop", 2))
        # A portal refusal that is not a routing give-up - the wrong target cell - says nothing
        # about the exit walk and must not shrink it.
        agent._note_nether_hop(Action("leave_nether", "enter_nether_portal",
                                      {"x": -9, "y": 66, "z": -4}, ""), False,
                              "[PORTAL_TARGET] Expected active nether_portal at -9,66,-4; observed air.")
        self.assertEqual(agent._nether_hop, ("hop", 2))

    def test_arriving_in_the_nether_is_remembered_with_its_cell(self) -> None:
        # `leave_nether` needs the arrival cell whenever no exit portal block is loaded, and the
        # crossing itself is only observed afterwards as a dimension change - overworld first,
        # Nether after: that is what a crossing looks like from inside a run.
        agent = self._agent()
        agent._note_dimension(gs(pos=(226.5, 64.0, 222.5), dimension="minecraft:overworld"))
        g = gs(pos=(12.5, 65.0, -3.5), dimension="minecraft:the_nether")
        agent._note_dimension(g)
        self.assertTrue(agent._nether_entered)
        self.assertEqual(agent._nether_arrival, (12, 65, -4))
        # Standing still down there must not walk the arrival cell along with the bot.
        agent._note_dimension(gs(pos=(40.5, 70.0, -9.5), dimension="minecraft:the_nether"))
        self.assertEqual(agent._nether_arrival, (12, 65, -4))

    def test_a_run_born_in_the_nether_records_no_arrival(self) -> None:
        # A first tick reading Nether saw no crossing, and the cell it stands says nothing about
        # a portal: it is wherever the last run left the bot. Live, run74: the loop recorded
        # (-469,57,421) as the "arrival" - bare basalt with no obsidian anywhere near - walked
        # the bot back to it from the fortress, and stood it there for `[PORTAL_TARGET] ...
        # observed air` until the bot died. The cold start's way home is the server's memory
        # (`_note_nether_gate`), not the start position.
        agent = self._agent()
        agent._note_dimension(gs(pos=(-469.2, 57.0, 421.5), dimension="minecraft:the_nether"))
        self.assertTrue(agent._nether_entered)              # down there, that much is real
        self.assertIsNone(agent._nether_arrival)            # but no crossing was ever seen
        for _ in range(3):
            agent._note_dimension(gs(pos=(-300.5, 63.0, 513.5), dimension="minecraft:the_nether"))
        self.assertIsNone(agent._nether_arrival)

    def test_the_next_crossing_records_its_own_arrival(self) -> None:
        # The second trip matters too: a run that comes up in the Nether, walks its bot home
        # and goes back down must know the gate it comes through now, not the cold start's
        # nothing. The arrival follows every crossing the run watches over, ever since it
        # stopped being the first Nether position seen.
        agent = self._agent()
        agent._note_dimension(gs(pos=(-469.2, 57.0, 421.5), dimension="minecraft:the_nether"))
        self.assertIsNone(agent._nether_arrival)
        agent._note_dimension(gs(pos=(226.5, 64.0, 222.5), dimension="minecraft:overworld"))
        agent._note_dimension(gs(pos=(12.5, 65.0, -3.5), dimension="minecraft:the_nether"))
        self.assertEqual(agent._nether_arrival, (12, 65, -4))

    def test_a_crossing_after_the_haul_counts_a_pearl_trip(self) -> None:
        # The pearl waves are bounded by trips, not by time in the Nether. The rod trip is not
        # one of them - the powder is not banked yet - and every crossing made after it is.
        agent = self._agent()
        agent._note_dimension(gs(pos=(226.5, 64.0, 222.5), dimension="minecraft:overworld"))
        agent._note_dimension(gs(pos=(12.5, 65.0, -3.5), dimension="minecraft:the_nether"))
        self.assertEqual(agent._pearl_wave_trips, 0)
        agent._powder_stowed = True
        agent._note_dimension(gs(pos=(226.5, 64.0, 222.5), dimension="minecraft:overworld"))
        agent._note_dimension(gs(pos=(12.5, 65.0, -3.5), dimension="minecraft:the_nether"))
        self.assertEqual(agent._pearl_wave_trips, 1)
        # Roaming down there is not another trip; only the crossing is.
        for _ in range(5):
            agent._note_dimension(gs(pos=(30.5, 63.0, 10.5), dimension="minecraft:the_nether"))
        self.assertEqual(agent._pearl_wave_trips, 1)
        agent._note_dimension(gs(pos=(226.5, 64.0, 222.5), dimension="minecraft:overworld"))
        agent._note_dimension(gs(pos=(12.5, 65.0, -3.5), dimension="minecraft:the_nether"))
        self.assertEqual(agent._pearl_wave_trips, 2)
        # The count reaches the state the planner reads, and survives the round trip through
        # the serialization the run log writes.
        self.assertEqual(agent._inject(gs()).pearl_wave_trips, 2)
        self.assertEqual(GameState.from_state(agent._inject(gs()).as_state()).pearl_wave_trips, 2)

    def test_a_powder_top_up_is_not_a_pearl_trip(self) -> None:
        # The top-up trip reopens the gate for blaze rods, not pearls; charging it against the
        # pearl cap would hand the hunt to the Overworld roam before it was ever tried.
        agent = self._agent()
        agent._powder_stowed = True
        agent._powder_exhausted = True
        agent._note_dimension(gs(pos=(226.5, 64.0, 222.5), dimension="minecraft:overworld"))
        agent._note_dimension(gs(pos=(12.5, 65.0, -3.5), dimension="minecraft:the_nether"))
        self.assertEqual(agent._pearl_wave_trips, 0)
        # A fresh stow clears the exhaustion, and the next crossing is a pearl trip again.
        agent._powder_exhausted = False
        agent._note_dimension(gs(pos=(226.5, 64.0, 222.5), dimension="minecraft:overworld"))
        agent._note_dimension(gs(pos=(12.5, 65.0, -3.5), dimension="minecraft:the_nether"))
        self.assertEqual(agent._pearl_wave_trips, 1)

    def test_the_nether_tick_count_resets_at_home(self) -> None:
        # `_nether_hopeless` counts decisions spent down there, so a bot that comes home for any
        # reason has to start the next trip from zero rather than leave on the first tick.
        agent = self._agent()
        for _ in range(5):
            agent._note_dimension(gs(pos=(12.5, 65.0, -3.5), dimension="minecraft:the_nether"))
        self.assertEqual(agent._nether_ticks, 5)
        agent._note_dimension(gs(pos=(226.5, 64.0, 222.5), dimension="minecraft:overworld"))
        self.assertEqual(agent._nether_ticks, 0)

    def test_the_powder_reaching_the_chest_closes_the_goal(self) -> None:
        agent = self._agent()
        deposit = Action("stow_blaze_powder", "use_container",
                         {"operation": "deposit", "x": -196, "y": -46, "z": -98}, "")
        agent._note_stow(deposit, True, {"inventory_delta": {"blaze_powder": -18}})
        self.assertTrue(agent._powder_stowed)
        self.assertTrue(agent._inject(gs()).powder_stowed)

    def test_a_barter_counts_toward_the_cap(self) -> None:
        # The gold reserve is dug only while the barter cap is not reached: a piglin rolls once
        # per ingot and pearls are the rare entry of that roll, so an uncapped route turns the
        # lull into a gold farm. A call the server refused is not an attempt.
        agent = self._agent()
        trade = Action("barter_pearls", "barter",
                       {"piglin_id": 412, "item_name": "ender_pearl", "count": 8,
                        "gold_budget": 8}, "")
        agent._note_barter(trade, True)
        agent._note_barter(trade, False)
        self.assertEqual(agent._inject(gs()).barter_attempts, 1)

    def test_a_refused_deposit_leaves_the_goal_open(self) -> None:
        # A full chest or a blocked lid must not count as done, or the run stops with the haul
        # still in the pack where a death takes it.
        agent = self._agent()
        deposit = Action("stow_blaze_powder", "use_container",
                         {"operation": "deposit", "x": -196, "y": -46, "z": -98}, "")
        agent._note_stow(deposit, False, {"inventory_delta": {}})
        self.assertFalse(agent._powder_stowed)
        agent._note_stow(deposit, True, {"inventory_delta": {}})
        self.assertFalse(agent._powder_stowed)

    def test_a_stow_remembers_the_cell_it_filled(self) -> None:
        # `stow_blaze_powder` deposits into the network's roomy chest, not necessarily
        # `chest_pos`; the stronghold withdraw has to look in the same cell, so the loop
        # books it when the deposit lands.
        agent = self._agent()
        deposit = Action("stow_blaze_powder", "use_container",
                         {"operation": "deposit", "x": -190, "y": -46, "z": -100}, "")
        agent._note_stow(deposit, True, {"inventory_delta": {"blaze_powder": -18}})
        self.assertEqual(agent._powder_cells, [(-190, -46, -100)])
        self.assertEqual(agent._inject(gs()).powder_cells, ((-190, -46, -100),))

    def test_one_empty_lid_does_not_empty_the_bank(self) -> None:
        # A withdraw that comes up empty at the main chest says nothing about the overflow
        # chest the powder actually went into; the top-up only latches once every remembered
        # cell has come up empty.
        agent = self._agent()
        main = Action("stow_blaze_powder", "use_container",
                      {"operation": "deposit", "x": -196, "y": -46, "z": -98}, "")
        agent._note_stow(main, True, {"inventory_delta": {"blaze_powder": -18}})
        agent._powder_cells.append((-190, -46, -100))
        empty = Action("take_blaze_powder", "use_container",
                       {"operation": "withdraw", "x": -196, "y": -46, "z": -98,
                        "items": [{"item_name": "blaze_powder", "count": 16}]}, "")
        agent._note_take_powder(empty, False, "[NO_MATCHING_ITEMS]", {})
        self.assertFalse(agent._powder_exhausted)
        self.assertEqual(agent._powder_cells, [(-190, -46, -100)])
        # The overflow lid comes up empty too: now the bank is out and the top-up opens.
        other = Action("take_blaze_powder", "use_container",
                       {"operation": "withdraw", "x": -190, "y": -46, "z": -100,
                        "items": [{"item_name": "blaze_powder", "count": 16}]}, "")
        agent._note_take_powder(other, False, "[NO_MATCHING_ITEMS]", {})
        self.assertTrue(agent._powder_exhausted)
        self.assertEqual(agent._powder_cells, [])

    def test_a_withdraw_that_brought_powder_keeps_the_cell(self) -> None:
        # The chest may still hold more than the withdraw asked for; the cell stays in play
        # until a visit to it comes up empty.
        agent = self._agent()
        deposit = Action("stow_blaze_powder", "use_container",
                         {"operation": "deposit", "x": -196, "y": -46, "z": -98}, "")
        agent._note_stow(deposit, True, {"inventory_delta": {"blaze_powder": -18}})
        take = Action("take_blaze_powder", "use_container",
                      {"operation": "withdraw", "x": -196, "y": -46, "z": -98,
                       "items": [{"item_name": "blaze_powder", "count": 16}]}, "")
        agent._note_take_powder(take, True, "", {"inventory_delta": {"blaze_powder": 16}})
        self.assertEqual(agent._powder_cells, [(-196, -46, -98)])
        self.assertFalse(agent._powder_exhausted)

    def test_a_fresh_stow_clears_the_exhaustion(self) -> None:
        # The top-up ends where it began: the second haul parks powder in the chest again, the
        # latch reopens the eye-crafting, and the cell the deposit reached is remembered.
        agent = self._agent()
        agent._powder_exhausted = True
        deposit = Action("stow_blaze_powder", "use_container",
                         {"operation": "deposit", "x": -190, "y": -46, "z": -100}, "")
        agent._note_stow(deposit, True, {"inventory_delta": {"blaze_powder": -18}})
        self.assertFalse(agent._powder_exhausted)
        self.assertEqual(agent._powder_cells, [(-190, -46, -100)])

    def test_the_bank_books_the_powder_in_and_out(self) -> None:
        # The rod haul is sized on the eyes the frame still owes, and the only number for "how
        # much powder is already banked" is the one the deposits and withdrawals add up to: a
        # chest that covers the eyes sends the bot back through the gate for nothing.
        agent = self._agent()
        deposit = Action("stow_blaze_powder", "use_container",
                         {"operation": "deposit", "x": -196, "y": -46, "z": -98}, "")
        agent._note_stow(deposit, True, {"inventory_delta": {"blaze_powder": -16}})
        self.assertEqual(agent._powder_bank, 16)
        take = Action("take_blaze_powder", "use_container",
                      {"operation": "withdraw", "x": -196, "y": -46, "z": -98,
                       "items": [{"item_name": "blaze_powder", "count": 6}]}, "")
        agent._note_take_powder(take, True, "", {"inventory_delta": {"blaze_powder": 6}})
        self.assertEqual(agent._inject(gs()).powder_bank, 10)

    def test_the_frame_books_the_eyes_it_took(self) -> None:
        # The sockets already in the frame are sockets the chain no longer owes. The world never
        # reports its own pre-filled ones, so the count is booked from the eyes the activate
        # call spent - a partial fill is still progress toward the twelve.
        agent = self._agent()
        fill = Action("activate_end_portal", "activate_portal",
                      {"x": 100, "y": 60, "z": 200}, "")
        agent._note_portal(fill, False, {"inventory_delta": {"ender_eye": -5}})
        self.assertEqual(agent._frame_eyes, 5)
        self.assertFalse(agent._end_portal_active)
        agent._note_portal(fill, True, {"inventory_delta": {"ender_eye": -7}})
        self.assertEqual(agent._frame_eyes, 12)
        self.assertTrue(agent._end_portal_active)
        self.assertEqual(agent._inject(gs()).frame_eyes, 12)

    def test_the_frame_is_counted_from_the_server_not_the_pack(self) -> None:
        # `activate_portal` reports `portal.eyesAfter` - the eyes standing in the frame, including
        # the ones the world generated filled. A frame that arrived with five seated eyes owes
        # seven, and the rod haul and the pearl waves are sized on that number. The inventory
        # delta alone counted only what this bot put in, so it read a half-filled frame as empty.
        agent = self._agent()
        fill = Action("activate_end_portal", "activate_portal", {"x": 100, "y": 60, "z": 200}, "")
        res = SimpleNamespace(data={"response": {"data": {"result": {
            "portal": {"kind": "end", "eyesBefore": 5, "eyesAfter": 9,
                       "portalBefore": 0, "portalAfter": 9, "activated": True},
            "status": "succeeded"}}}}, text="Activated the end portal.\nFilled sockets: 5 → 9 of 12.")
        agent._note_portal(fill, True, {"inventory_delta": {"ender_eye": -4}}, res)
        self.assertEqual(agent._frame_eyes, 9)
        self.assertTrue(agent._end_portal_active)

    def test_the_text_line_is_enough_when_the_payload_is_not(self) -> None:
        agent = self._agent()
        fill = Action("activate_end_portal", "activate_portal", {"x": 100, "y": 60, "z": 200}, "")
        res = SimpleNamespace(data=None, text="Did not activate the portal.\nFilled sockets: 2 → 6 of 12.")
        agent._note_portal(fill, False, {}, res)
        self.assertEqual(agent._frame_eyes, 6)

    def test_a_refusal_names_the_frame_the_bot_could_not_fill(self) -> None:
        # `[PORTAL_MISSING_EYES]` reports the frame as it stands: seven empty sockets means five
        # eyes are already seated, and the chain owes five, not twelve.
        agent = self._agent()
        fill = Action("activate_end_portal", "activate_portal", {"x": 100, "y": 60, "z": 200}, "")
        res = SimpleNamespace(data=None,
                              text="Did not activate the portal.\n"
                                   "[PORTAL_MISSING_EYES] 7 empty sockets; 3 ender_eye carried.")
        agent._note_portal(fill, False, {}, res)
        self.assertEqual(agent._frame_eyes, 5)
        self.assertFalse(agent._end_portal_active)

    def test_a_frame_the_world_does_not_have_is_forgotten(self) -> None:
        # run271 it61-67: three activations refused at (98,88,407) - a surface cell of
        # short_grass, with no `end_portal_frame` loaded anywhere in the world - while
        # `travel_to_stronghold` kept "succeeding" to it with the body already standing there.
        # The cell came back through the loop's own checkpoint note, so a run that never located
        # a stronghold inherited an address it had never seen. Forgetting it is the only way
        # `locate_stronghold` gets re-offered and the eyes re-throw at a frame the server sees.
        agent = self._agent()
        agent.log = []
        agent._stronghold_frame = (98, 88, 407)
        fill = Action("activate_end_portal", "activate_portal", {"x": 98, "y": 88, "z": 407}, "")
        res = SimpleNamespace(data=None,
                              text="Did not activate the portal.\n"
                                   "[PORTAL_NO_FRAME] the named cell holds short_grass")
        agent._note_portal(fill, False, {}, res)
        self.assertIsNone(agent._stronghold_frame)
        self.assertEqual([r for r in agent.log if r.get("reason") == "stronghold_frame_invalidated"],
                         [{"stage": "policy", "reason": "stronghold_frame_invalidated",
                           "cell": [98, 88, 407], "attempt": 1}])
        # The tick's own read of the world carries the forgotten cell, so the offer falls back to
        # the eye throw rather than a walk to a coordinate nothing has seen.
        self.assertIsNone(agent._inject(gs()).stronghold_frame)

    def test_a_frame_that_only_lacks_eyes_keeps_its_address(self) -> None:
        # `[PORTAL_MISSING_EYES]` is the world confirming the frame stands and owes sockets;
        # throwing it away here would send the run hunting a stronghold it is already standing
        # at, spending eyes it no longer has.
        agent = self._agent()
        agent._stronghold_frame = (98, 88, 407)
        fill = Action("activate_end_portal", "activate_portal", {"x": 98, "y": 88, "z": 407}, "")
        res = SimpleNamespace(data=None,
                              text="Did not activate the portal.\n"
                                   "[PORTAL_MISSING_EYES] 7 empty sockets; 3 ender_eye carried.")
        agent._note_portal(fill, False, {}, res)
        self.assertEqual(agent._stronghold_frame, (98, 88, 407))
        self.assertEqual(agent._frame_relocates, 0)

    def test_the_relocation_stops_after_three_throws(self) -> None:
        # A stronghold the world will not load must not turn the phase into a permanent re-throw:
        # each one costs an eye and a System-2 call. The counter only moves while there is an
        # address to throw away, so it counts re-locations, not refusals.
        agent = self._agent()
        agent.log = []
        agent._stronghold_frame = (98, 88, 407)
        fill = Action("activate_end_portal", "activate_portal", {"x": 98, "y": 88, "z": 407}, "")
        res = SimpleNamespace(data=None, text="[PORTAL_NO_FRAME] the named cell holds short_grass")
        locate = Action("locate_stronghold", "locate_stronghold",
                        {"phase": "locate", "search_id": "stronghold"}, "")
        found = SimpleNamespace(data={"confirmation": {"position": {"x": 200, "y": -40, "z": 300}}},
                                text="Stronghold portal frame observed at 200, -40, 300.")
        for _ in range(STRONGHOLD_FRAME_RELOCATE_MAX):
            agent._note_portal(fill, False, {}, res)
            self.assertIsNone(agent._stronghold_frame)
            agent._note_locate(locate, True, found)
            self.assertEqual(agent._stronghold_frame, (200, -40, 300))
        # The cap is reached: a re-confirmed cell now stands, and the phase stops spending eyes
        # hunting a stronghold it cannot reach.
        agent._note_portal(fill, False, {}, res)
        self.assertEqual(agent._stronghold_frame, (200, -40, 300))
        self.assertEqual(sum(1 for r in agent.log
                             if r.get("reason") == "stronghold_frame_invalidated"),
                         STRONGHOLD_FRAME_RELOCATE_MAX)

    def test_an_earlier_count_is_not_walked_back_by_a_later_partial_fill(self) -> None:
        agent = self._agent()
        agent._frame_eyes = 9
        fill = Action("activate_end_portal", "activate_portal", {"x": 100, "y": 60, "z": 200}, "")
        res = SimpleNamespace(data={"portal": {"kind": "end", "eyesBefore": 9, "eyesAfter": 9}},
                              text="Did not activate the portal.\n[PORTAL_MISSING_EYES] 3 empty sockets; 0 ender_eye carried.")
        agent._note_portal(fill, False, {}, res)
        self.assertEqual(agent._frame_eyes, 9)

    def test_the_locate_keeps_the_frame_it_confirmed(self) -> None:
        # The locate phase reports success the moment a frame chunk loads, not when the body gets
        # there (run173 it75: confirmed at (-269,-36,-1819) while the bot stood 108 m off). Without
        # the cell the loop has no address to walk to, and `activate_end_portal` has nothing to aim
        # at - three locate successes in that run, and never one activate.
        agent = self._agent()
        agent._stronghold_frame = None
        agent._frame_relocates = 0
        locate = Action("locate_stronghold", "locate_stronghold",
                        {"phase": "locate", "search_id": "stronghold"}, "")
        res = SimpleNamespace(data={"phase": "locate", "searchId": "stronghold",
                                    "estimate": {"x": -256.0, "z": -1872.0},
                                    "confirmation": {"block": "end_portal_frame",
                                                     "position": {"x": -269, "y": -36, "z": -1819}}},
                              text="Observed end_portal_frame at -269, -36, -1819.")
        agent._note_locate(locate, True, res)
        self.assertEqual(agent._stronghold_frame, (-269, -36, -1819))
        self.assertEqual(agent._inject(gs()).stronghold_frame, (-269, -36, -1819))
        self.assertEqual(GameState.from_state(agent._inject(gs()).as_state()).stronghold_frame,
                         (-269, -36, -1819))

    def test_the_text_line_is_enough_when_the_payload_is_not(self) -> None:
        agent = self._agent()
        agent._stronghold_frame = None
        agent._frame_relocates = 0
        locate = Action("locate_stronghold", "locate_stronghold", {"phase": "locate"}, "")
        res = SimpleNamespace(data=None, text="Observed end_portal_frame at -269, -36, -1819.")
        agent._note_locate(locate, True, res)
        self.assertEqual(agent._stronghold_frame, (-269, -36, -1819))

    def test_an_estimate_without_a_frame_leaves_the_address_empty(self) -> None:
        # The estimate phase has no y and no confirmation: it saves a bearing, not a cell, and the
        # travel step must not walk to a triangulation.
        agent = self._agent()
        agent._stronghold_frame = None
        agent._frame_relocates = 0
        est = Action("locate_stronghold", "locate_stronghold", {"phase": "estimate"}, "")
        res = SimpleNamespace(data={"phase": "estimate", "estimate": {"x": -256.0, "z": -1872.0}},
                              text="Unconfirmed estimate: -256.0, -1872.0.")
        agent._note_locate(est, True, res)
        self.assertIsNone(agent._stronghold_frame)
        self.assertTrue(agent._stronghold_estimated)

    def test_a_drained_locate_books_the_frame_it_confirmed(self) -> None:
        # run273 it6-8: `locate_stronghold` walked 1400 blocks and confirmed the frame; the next
        # tick's call was gated by RESULT_NOT_RETRIEVED, drained that settlement to get the body,
        # and threw the answer away. `stronghold_frame` stayed empty, `travel_to_stronghold` had no
        # address, and the bot walked home from the stronghold it had just found.
        agent = self._agent()
        agent.log = []
        agent._stronghold_frame = None
        agent._stronghold_estimated = False
        settled = SimpleNamespace(ok=True, action_id="16764d87",
                                  data={"confirmation": {"block": "end_portal_frame",
                                                         "position": {"x": 2090, "y": -10, "z": 720}}},
                                  text="Observed end_portal_frame at 2090, -10, 720.")
        tick = SimpleNamespace(ok=False, action_id="110a77bd", data=None,
                               text="[BODY_HELD] action 110a77bd still running", drained=(settled,))
        agent._note_drained(tick)
        self.assertEqual(agent._stronghold_frame, (2090, -10, 720))
        self.assertTrue(agent._stronghold_estimated)
        self.assertEqual([r["reason"] for r in agent.log
                          if r.get("reason") == "drained_frame_confirmation"],
                         ["drained_frame_confirmation"])

    def test_a_drained_result_without_a_frame_books_nothing(self) -> None:
        # run274 it0: the drained settlement was the previous run's `navigate`, and its start cell
        # (2080, 64, 751) is a body position, not a portal.
        agent = self._agent()
        agent.log = []
        agent._stronghold_frame = None
        settled = SimpleNamespace(ok=True, action_id="110a77bd",
                                  data={"navigation": {"target": {"x": -10, "y": 65, "z": 59},
                                                       "start": {"x": 2080.34, "y": 64, "z": 751.49},
                                                       "end": {"x": -9.57, "y": 66, "z": 59.44}},
                                        "status": "succeeded"},
                                  text="Navigation succeeded.")
        agent._note_drained(SimpleNamespace(data=None, text="", drained=(settled,)))
        self.assertIsNone(agent._stronghold_frame)
        self.assertEqual(agent.log, [])

    def test_a_tunnel_dig_is_counted(self) -> None:
        # run275 it4: the walk to a frame 73 blocks under the surface timed out on the column, and
        # the offer kept coming back. The dig is counted so the cap can hand the tick back to the
        # walk once a staircase the movement policy refuses has been tried three times.
        agent = self._agent()
        agent.log = []
        agent._frame_tunnel_tries = 0
        agent._stronghold_frame = (2090, -10, 720)
        dig = Action("tunnel_to_frame", "tunnel_to",
                     {"target": {"x": 2090, "y": -10, "z": 720}, "search_id": "stronghold"}, "")
        agent._note_frame_tunnel(dig, False, SimpleNamespace(data=None, text="[TUNNEL_NO_DRY_ROUTE]"))
        agent._note_frame_tunnel(dig, True, SimpleNamespace(data=None, text=""))
        self.assertEqual(agent._frame_tunnel_tries, 2)
        self.assertEqual([r["attempt"] for r in agent.log if r.get("reason") == "frame_tunnel_dig"],
                         [1, 2])
        # A walk tick books nothing: the counter is the dig's, not the trek's.
        agent._note_frame_tunnel(Action("travel_to_stronghold", "navigate", {"x": 2090}, ""), True, None)
        self.assertEqual(agent._frame_tunnel_tries, 2)

    def test_a_tunnel_result_books_the_entrance_it_reached(self) -> None:
        # run317: the dig's tries were spent on the shore column and the fallback navigate then
        # sat the bot on the seabed cell under the frame. The mouth the tunnel recorded - carried
        # in every settlement's evidence once the shore step succeeded - is the address the walk
        # can still aim at near a deep frame.
        agent = self._agent()
        agent.log = []
        agent._frame_tunnel_tries = 0
        agent._stronghold_frame = (-269, -36, -1819)
        agent._stronghold_entrance = None
        dig = Action("tunnel_to_frame", "tunnel_to",
                     {"target": {"x": -269, "y": -36, "z": -1819}, "search_id": "stronghold"}, "")
        agent._note_frame_tunnel(dig, False, SimpleNamespace(
            data={"status": "partial", "mouth": {"x": -312, "y": 68, "z": -1720},
                  "reachedTarget": False},
            text="Staircase stopped before the frame."))
        self.assertEqual(agent._stronghold_entrance, (-312, 68, -1720))
        self.assertIn("stronghold_entrance", [r["reason"] for r in agent.log])

    def test_a_dig_that_never_reached_dry_land_books_no_entrance(self) -> None:
        # run317's shape: the shore step died, so the settlement carries `mouth: null` - there
        # is no address to book, and the walk has nothing to aim at near the column.
        agent = self._agent()
        agent.log = []
        agent._frame_tunnel_tries = 0
        agent._stronghold_frame = (-269, -36, -1819)
        agent._stronghold_entrance = None
        dig = Action("tunnel_to_frame", "tunnel_to",
                     {"target": {"x": -269, "y": -36, "z": -1819}, "search_id": "stronghold"}, "")
        agent._note_frame_tunnel(dig, False, SimpleNamespace(
            data={"status": "failed", "mouth": None}, text="Could not reach dry land."))
        self.assertIsNone(agent._stronghold_entrance)

    def test_a_drained_tunnel_books_the_entrance_too(self) -> None:
        # run273's drain shape, applied to the dig: the settlement outlives its own tick, and the
        # mouth inside it is booked the way the frame inside a drained locate is.
        agent = self._agent()
        agent.log = []
        agent._frame_tunnel_tries = 0
        agent._stronghold_frame = (-269, -36, -1819)
        agent._stronghold_entrance = None
        settled = SimpleNamespace(ok=True, action_id="a1",
                                  data={"status": "partial", "mouth": {"x": -312, "y": 68, "z": -1720}},
                                  text="Staircase stopped before the frame.")
        tick = SimpleNamespace(ok=False, action_id="110a77bd", data=None,
                               text="[BODY_HELD] action 110a77bd still running", drained=(settled,))
        agent._note_drained(tick)
        self.assertEqual(agent._stronghold_entrance, (-312, 68, -1720))
        self.assertEqual([r["reason"] for r in agent.log
                          if r.get("reason") == "drained_entrance_confirmation"],
                         ["drained_entrance_confirmation"])

    def test_lighting_the_gate_is_remembered_after_the_bot_walks_off_it(self) -> None:
        # `_portal_lit` is a scan read: the gate only shows up while its chunk is loaded. A run
        # that lights it and then roams must not read it back as unlit and reopen the obsidian
        # chain for a gate that already stands.
        agent = self._agent()
        light = Action("light_portal", "activate_portal", {"x": -10, "y": 70, "z": -49}, "")
        agent._note_gate_lit(light, True, {})
        self.assertTrue(agent._portal_lit)
        self.assertTrue(agent._inject(gs()).portal_lit)

    def test_a_crossing_proves_the_gate_burns(self) -> None:
        # run124 it40-41: 271 m into the Nether, on a world a previous run had already lit, the
        # base gate read unlit and `['fill_bucket', 'get_flint']` came back onto the offer. A body
        # carried through a portal is proof enough that it burns.
        agent = self._agent()
        agent._note_dimension(gs(pos=(12.5, 65.0, -3.5), dimension="minecraft:the_nether"))
        self.assertTrue(agent._portal_lit)
        self.assertTrue(agent._inject(gs()).portal_lit)

    def test_a_scan_that_names_the_portal_latches_it(self) -> None:
        # The latch also seeds from the scan itself, so a gate inherited from an earlier run is
        # remembered the tick the bot stands close enough to see it.
        agent = self._agent()
        g = gs(pos=(-10.4, 70.0, -51.5),
              resources={"nether_portal": [BlockHit("nether_portal", "nether_portal",
                                                   -10, 70, -49, 3.0)]})
        agent._inject(g)
        self.assertTrue(agent._portal_lit)

    def test_the_stowed_expedition_alone_keeps_the_run_going(self) -> None:
        # `powder_stowed` is a latch that only ever sets, while `tech_tree_complete` reads the
        # live world - a creepers' bed or a dropped tool turns it false again. So the run carries
        # on past the deposit until the home base is in order too, and stops on the first tick
        # where both hold. Leaving the world tidy is part of finishing a playthrough.
        agent = self._agent()
        agent.settings.loop.stop_when_complete = True
        agent._powder_stowed = True
        self.assertFalse(agent._goal_reached(agent._inject(gs())))


class RememberedGateTest(unittest.IsolatedAsyncioTestCase):
    """A cold Nether run takes the way home from the server's own memory.

    A run that starts with the bot in the Nether saw no crossing: the one that put the bot down
    there happened while another process was running, and the graph resets with every restart.
    Live, run74: the loop acted as if it knew anyway - it recorded the cell the bot happened to
    stand on at the start as its "arrival", walked 250 blocks to that non-portal, and waited at
    bare basalt for a gate that had never stood there, until the bot died. The server does hold
    the real fact: every crossing gets a `player_dimension_change` event with the position it
    delivered the bot at, kept in the database that outlives the death, the dimension change and
    the restart (`perception.REMEMBERED_GATE_SQL`). The same shape as the remembered chest, for
    the one way out.
    """

    class _Read:
        def __init__(self, data):
            self.data = data
            self.text = None

    class _Mcp:
        def __init__(self, rows):
            self.rows = rows
            self.calls: list = []

        # A portal block the world still holds, for the scan the loop falls back to when the
        # ledger has no crossing (a wiped database still leaves the gate standing).
        blocks: list = []

        async def read(self, tool, args, why):
            self.calls.append((tool, args))
            if tool == "view_blocks":
                listed = [{"x": x, "y": y, "z": z} for x, y, z in self.blocks]
                payload = {"response": {"data": {"result": {"blocks": {"find": [
                    {"name": "nether_portal", "listed": listed}]}}}}}
                return RememberedGateTest._Read(payload)
            payload = {"response": {"data": {"result": {"query": {
                "columns": ["x", "y", "z"], "rows": self.rows}}}}}
            return RememberedGateTest._Read(payload)

    ROWS = [[33.42975, 55, 34.5]]   # the live crossing into the (33,55,34) gate

    async def test_a_cold_nether_run_reads_the_gate_once(self) -> None:
        agent = self._agent()
        mcp = self._Mcp(self.ROWS)
        agent.mcp = mcp
        await agent._note_nether_gate(gs(pos=(12.5, 65.0, -3.5),
                                         dimension="minecraft:the_nether"))
        self.assertEqual(agent._nether_gate, (33, 55, 34))
        self.assertEqual(mcp.calls[0][0], "query_bot_data")
        sql = mcp.calls[0][1]["sql"]
        self.assertIn("player_dimension_change", sql)
        self.assertIn("'the_nether'", sql)
        # One read of the memory per run, not one per tick down there.
        await agent._note_nether_gate(gs(pos=(13.5, 65.0, -3.5),
                                         dimension="minecraft:the_nether"))
        self.assertEqual(len(mcp.calls), 1)

    async def test_the_overworld_owes_no_gate_read(self) -> None:
        # The way out is used in the Nether; a tick at home must not spend the read.
        agent = self._agent()
        agent.mcp = self._Mcp(self.ROWS)
        await agent._note_nether_gate(gs(pos=(226.5, 64.0, 222.5),
                                         dimension="minecraft:overworld"))
        self.assertEqual(agent.mcp.calls, [])
        self.assertIsNone(agent._nether_gate)

    async def test_a_world_that_never_crossed_has_no_gate(self) -> None:
        agent = self._agent()
        mcp = self._Mcp([])
        agent.mcp = mcp
        await agent._note_nether_gate(gs(pos=(12.5, 65.0, -3.5),
                                         dimension="minecraft:the_nether"))
        self.assertIsNone(agent._nether_gate)
        # The memory came back empty, so the loop looked for the block itself - once per
        # position, not once per tick.
        self.assertEqual([c[0] for c in mcp.calls], ["query_bot_data", "view_blocks"])
        await agent._note_nether_gate(gs(pos=(12.9, 65.0, -3.2),
                                         dimension="minecraft:the_nether"))
        self.assertEqual(len(mcp.calls), 2)

    async def test_the_scan_finds_a_gate_the_memory_lost(self) -> None:
        # A ledger reset (`lab.sh up --fresh`, the bot-data wipe) takes the
        # `player_dimension_change` rows with it while the portal block stays in the world.
        # Live, run163: the run started in the Nether with no way home, offered `leave_nether`
        # every tick and deferred three times. The unfiltered scan is what names the gate again.
        agent = self._agent()
        mcp = self._Mcp([])
        mcp.blocks = [(33, 55, 34)]
        agent.mcp = mcp
        await agent._note_nether_gate(gs(pos=(12.5, 65.0, -3.5),
                                         dimension="minecraft:the_nether"))
        self.assertEqual(agent._nether_gate, (33, 55, 34))

    async def test_the_scan_repeats_as_the_bot_walks(self) -> None:
        # A gate whose chunk loads late is still found: the scan is repeated once the bot has
        # moved, but not on every tick from the same ground.
        agent = self._agent()
        mcp = self._Mcp([])
        agent.mcp = mcp
        await agent._note_nether_gate(gs(pos=(12.5, 65.0, -3.5),
                                         dimension="minecraft:the_nether"))
        self.assertEqual(len(mcp.calls), 2)
        mcp.blocks = [(80, 61, 90)]
        await agent._note_nether_gate(gs(pos=(30.5, 65.0, 20.5),
                                         dimension="minecraft:the_nether"))
        self.assertEqual(len(mcp.calls), 3)
        self.assertEqual(agent._nether_gate, (80, 61, 90))

    async def test_a_failed_read_leaves_the_run_its_own_sources(self) -> None:
        # Nothing is owed a gate: a scan the bot walks into, and the arrival of a crossing the
        # run watched, are still its own. A database that will not answer must not strand the
        # loop, and must not cost it another read on every tick either.
        class _Boom:
            async def read(self, *a):
                raise RuntimeError("database gone")
        agent = self._agent()
        agent.mcp = _Boom()
        await agent._note_nether_gate(gs(pos=(12.5, 65.0, -3.5),
                                         dimension="minecraft:the_nether"))
        self.assertIsNone(agent._nether_gate)
        self.assertTrue(agent._gate_read)   # read once means once, even into the failure

    async def test_the_gate_is_injected_into_the_state(self) -> None:
        # A fact the candidates turn on has to be in the state the candidates read, and in the
        # log afterwards: run74's wrong "arrival" was unanswerable from the recorded ticks.
        agent = self._agent()
        agent._nether_gate = (33, 55, 34)
        self.assertEqual(agent._inject(gs()).nether_gate, (33, 55, 34))
        rebuilt = GameState.from_state(agent._inject(gs()).as_state())
        self.assertEqual(rebuilt.nether_gate, (33, 55, 34))

    def _agent(self, **over):
        agent = Agent.__new__(Agent)  # bypass __init__: no Laya, no MCP session
        agent._slept_at_stronghold = False
        agent._end_entered = False
        agent._dragon_slain = False
        agent._powder_stowed = False
        agent._end_portal_cell = None
        agent.bed_pos = None
        agent._raised = []
        agent._pearl_wave_trips = 0
        agent._nether_landmarks = []
        agent.base = None
        agent.surface = None
        agent.chest_pos = None
        agent._extra_chests = []
        agent._chests_full = set()
        agent._overflow_no_support = set()
        agent._placement_refused = set()
        agent._banked_stores = ()
        agent.banked = {}
        agent.furnace_pos = None
        agent.smoker_pos = None
        agent.build_site = None
        agent._base_adopted = False
        agent._pour_skip = set()
        agent._stance_skip = set()
        agent._rescue_skip = set()
        agent._stuck_code = {}
        agent._stuck_reps = {}
        agent._stuck_off = {}
        agent._bed_base = None
        agent._bed_base_scanned = None
        agent._recover_written_off = set()
        agent._recover_unreachable = (None, 0)
        agent._boxed = (None, 0)
        agent._dig_out_tries = 0
        agent._drop_hole_blocked = False
        agent._drop_hole_cell = None
        agent._drop_junk_cell = None
        agent._drop_junk_items = {}
        agent._drop_undone = 0
        agent._drop_open_pending = False
        agent._defer_quiet = 0
        agent._drop_pos = None
        agent._held_ticks = 0
        agent._drop_heading = None
        agent._heading = None
        agent._chest_blocked = False
        agent._furnace_blocked = False
        agent._furnace_contents = {}
        agent._furnace_occupied = False
        agent._blocked_cell = None
        agent._chest_above = None
        agent._chest_above_name = None
        agent._portal_blocked = []
        agent._frame_complete = False
        agent._refused_frame = set()
        agent._frame_names = {}
        agent._enter_intent_ticks = 0
        agent._nether_entered = False
        agent._nether_travel = 0.0
        agent._nether_last_pos = None
        agent._nether_ticks = 0
        agent._nether_arrival = None
        agent._last_dimension = None
        agent._nether_gate = None
        agent._gate_read = False
        agent._gate_scanned = None
        agent._powder_stowed = False
        agent._barter_attempts = 0
        agent._end_portal_active = False
        agent._stronghold_estimated = False
        agent._stronghold_frame = None
        agent._frame_relocates = 0
        agent._powder_exhausted = False
        agent._powder_cells = []
        agent._powder_bank = 0
        agent._frame_eyes = 0
        agent._explore_stalls = 0
        agent._portal_lit = False
        agent._water_ticks = 0
        agent._defer_quiet = 0
        agent._home_anchor = None
        agent._home_ticks = 0
        agent.log = []
        agent.mcp = None
        for k, v in over.items():
            setattr(agent, k, v)
        return agent


class StoppedBuildFrameMarkingTest(unittest.TestCase):
    """A `[BUILD_STOPPED]` that names no cell marks what the frame scan already knows.

    Live, run80: the answer "The build stopped: 2 passes changed nothing; last route
    completed." carries no cell, so `parse_refused_cells` remembered nothing, `clear_frame`
    was never offered and 350 `clear_portal` route digs changed nothing either -- the frame
    closed only at it364, too late in the day. The blocked opening cells and the frame ring
    cells the plane read has named a wrong block stand in for the missing answer:
    `clear_frame` digs each with the explicit `collect_block` the movement policy allows.
    """

    _STOPPED = ("[BUILD_STOPPED] The build stopped: 2 passes changed nothing; "
                "last route completed.")

    class _Action:
        def __init__(self, label: str, **args) -> None:
            self.label = label
            self.args = args

    @staticmethod
    def _agent(**over) -> Agent:
        agent = Agent.__new__(Agent)
        agent._slept_at_stronghold = False
        agent._end_entered = False
        agent._dragon_slain = False
        agent._powder_stowed = False
        agent._end_portal_cell = None
        agent.bed_pos = None
        agent._raised = []
        agent._pearl_wave_trips = 0
        agent._nether_landmarks = []
        agent.base = None
        agent._portal_blocked = []
        agent._frame_names = {}
        agent._refused_frame = set()
        for k, v in over.items():
            setattr(agent, k, v)
        return agent

    def test_a_stopped_build_marks_the_blocked_opening(self) -> None:
        # The cells the scan flagged in the opening are marked for the explicit dig, with
        # nothing else: no base, no plane read, so no ring can be judged.
        agent = self._agent(base=(-45, 70, 10),
                           _portal_blocked=[(-43, 71, 10), (-42, 71, 10)])
        agent._note_frame_cells(self._Action("clear_portal"), False, self._STOPPED)
        self.assertEqual(agent._refused_frame, {(-43, 71, 10), (-42, 71, 10)})

    def test_a_stopped_build_marks_the_wrong_blocks_in_the_frame_ring(self) -> None:
        # run80's blockers were the frame's own cells: a tree in a side obsidian cell,
        # terrain where a cobblestone corner belongs. The plane read names each cell and the
        # ring says which block belongs where: cells already holding their right block, and
        # cells the read has not named, wait.
        agent = self._agent(base=(-45, 70, 10))
        cells = perception.frame_obsidian_cells(agent.base)
        names = {cell: "obsidian" for cell in cells}
        names[cells[2]] = "spruce_log"            # side cell holding a tree
        names[(-44, 73, 10)] = "dirt"             # side cell holding terrain
        names[(-44, 70, 10)] = "cobblestone"      # corner already right
        names[(-41, 70, 10)] = "dirt"             # corner still terrain
        agent._frame_names = names
        agent._note_frame_cells(self._Action("build_portal"), False, self._STOPPED)
        self.assertEqual(agent._refused_frame, {cells[2], (-44, 73, 10), (-41, 70, 10)})

    def test_a_stopped_build_without_a_base_or_scan_marks_nothing(self) -> None:
        agent = self._agent()
        agent._note_frame_cells(self._Action("clear_portal"), False, self._STOPPED)
        self.assertEqual(agent._refused_frame, set())

    def test_the_opening_marking_survives_a_base_without_a_scan(self) -> None:
        # No plane read yet: the blocked opening still stands, the ring simply cannot be
        # judged -- no cell is invented from thin air.
        agent = self._agent(base=(-45, 70, 10), _portal_blocked=[(-43, 72, 10)])
        agent._note_frame_cells(self._Action("clear_portal"), False, self._STOPPED)
        self.assertEqual(agent._refused_frame, {(-43, 72, 10)})

    def test_a_finished_build_clears_the_marked_cells(self) -> None:
        # Same as the refused container before it: the build closing the frame clears the
        # whole list, and one dug cell drops just itself.
        agent = self._agent(base=(-45, 70, 10), _portal_blocked=[(-43, 71, 10)])
        agent._note_frame_cells(self._Action("clear_portal"), False, self._STOPPED)
        agent._note_frame_cells(self._Action("clear_frame", x=-43, y=71, z=10), True, "")
        self.assertEqual(agent._refused_frame, set())
        agent._note_frame_cells(self._Action("build_portal"), True, "")
        self.assertEqual(agent._refused_frame, set())


class BodyHeldStopTest(unittest.TestCase):
    """A body the server's reflex will not hand back ends the run with a reason.

    run89: `hostile_reflex` held the body in `fight`/`hold` against a zombie 1.6 m off for nearly
    three hours, full health, no event. Each tick sat 31 and then 93 minutes in `wait_for_action`
    and the run neither moved nor ended. run95 spent three *pairs* of five-minute waits on one
    held action id each (it268/269, it279/280, it354/355) and never saw a third in a row.
    """

    def _agent(self) -> Agent:
        agent = Agent.__new__(Agent)
        agent._slept_at_stronghold = False
        agent._end_entered = False
        agent._dragon_slain = False
        agent._powder_stowed = False
        agent._end_portal_cell = None
        agent.bed_pos = None
        agent._raised = []
        agent._pearl_wave_trips = 0
        agent._nether_landmarks = []
        agent.settings = Settings()
        agent.settings.loop.max_iterations = 600
        agent.settings.loop.stop_when_complete = True
        agent._held_ticks = 0
        return agent

    def test_two_dead_held_calls_in_a_row_stop_the_run(self) -> None:
        agent = self._agent()
        held = SimpleNamespace(status="held")
        # run89's standoff: full health, no drop, the same lone zombie off the feet - a hold that
        # moves nothing on either side, which is the only kind that counts toward the stop.
        flat = dict(health=20.0, inventory={}, hostiles=[("zombie", 1, 1.6)])
        self.assertEqual(BODY_HELD_STOP, 2)
        for _ in range(BODY_HELD_STOP - 1):
            agent._note_held(held, gs(**flat), gs(**flat))
            self.assertFalse(agent._stop_state(gs(), 10)["done"])
        agent._note_held(held, gs(**flat), gs(**flat))
        self.assertEqual(agent._stop_state(gs(), 10), {"done": True, "stop": "body_held"})

    def test_a_live_reflex_hold_does_not_stop_the_run(self) -> None:
        # run257 it63-65: `mine_obsidian` held three ticks behind a `fight/guard` at 38 ticks
        # against a creeper 2.8 m off while the bot stood in the water it had just poured. The
        # reflex is still inside its release budget (guard limit 100) and will hand the body back,
        # so the run must not die on `body_held` before it does - the operator's "comes out when
        # the water evaporates".
        agent = self._agent()
        flat = dict(health=20.0, inventory={}, hostiles=[("creeper", 1, 2.8)])
        live = SimpleNamespace(status="held",
                               text="[BODY_HELD] action x still running after the wait budget; "
                                    "owner hostile_reflex, waited 302 s, fight/guard, 38 ticks")
        for _ in range(BODY_HELD_STOP + 2):
            agent._note_held(live, gs(**flat), gs(**flat))
            self.assertFalse(agent._stop_state(gs(), 10)["done"])
        self.assertEqual(agent._held_live, BODY_HELD_STOP + 2)

    def test_a_live_reflex_that_never_releases_is_caught_by_the_live_cap(self) -> None:
        # Patience is bounded: a reflex that keeps re-entering its phase without ever releasing is
        # still ended, just not on the second tick.
        agent = self._agent()
        flat = dict(health=20.0, inventory={}, hostiles=[("creeper", 1, 2.8)])
        live = SimpleNamespace(status="held",
                               text="[BODY_HELD] action x still running after the wait budget; "
                                    "owner hostile_reflex, waited 302 s, fight/guard, 38 ticks")
        for _ in range(BODY_HELD_LIVE_STOP - 1):
            agent._note_held(live, gs(**flat), gs(**flat))
        self.assertFalse(agent._stop_state(gs(), 10)["done"])
        agent._note_held(live, gs(**flat), gs(**flat))
        self.assertEqual(agent._stop_state(gs(), 10), {"done": True, "stop": "body_held"})

    def test_a_reflex_past_its_release_limit_still_stops(self) -> None:
        # run89's three-hour fight: the hold phase has reached its 600-tick limit and still holds -
        # the true deadlock the stop is for, not a reflex that is still working.
        agent = self._agent()
        flat = dict(health=20.0, inventory={}, hostiles=[("zombie", 1, 1.6)])
        dead = SimpleNamespace(status="held",
                               text="[BODY_HELD] action x still running after the wait budget; "
                                    "owner hostile_reflex, waited 302 s, fight/hold, 600 ticks")
        for _ in range(BODY_HELD_STOP):
            agent._note_held(dead, gs(**flat), gs(**flat))
        self.assertEqual(agent._stop_state(gs(), 10), {"done": True, "stop": "body_held"})

    def test_a_result_that_came_back_starts_the_count_over(self) -> None:
        agent = self._agent()
        flat = dict(health=20.0, inventory={}, hostiles=[("zombie", 1, 1.6)])
        agent._note_held(SimpleNamespace(status="held"), gs(**flat), gs(**flat))
        agent._note_held(SimpleNamespace(status="held"), gs(**flat), gs(**flat))
        agent._note_held(SimpleNamespace(status="succeeded"), gs(**flat), gs(**flat))
        agent._note_held(SimpleNamespace(status="held"), gs(**flat), gs(**flat))
        self.assertFalse(agent._stop_state(gs(), 10)["done"])

    def test_a_body_owner_refusal_counts_and_logs(self) -> None:
        # run171 it25-47: `leave_nether` answered "No new action started; body owner:
        # hostile_reflex" 23 ticks running. It has no bracketed code and no `held` status, so
        # neither the stuck guard nor `_note_held` saw it - the tick looked like an ordinary one
        # while the bot burned to death beside the spawner.
        agent = self._agent()
        agent._body_busy = 0
        agent.log = []
        busy = SimpleNamespace(status=None,
                               text="No new action started; body owner: hostile_reflex. Wait for "
                                    "physical ownership to become available.")
        owner = agent._note_body_busy(SimpleNamespace(label="leave_nether"), busy)
        self.assertEqual(owner, "hostile_reflex")
        self.assertEqual(agent._body_busy, 1)
        self.assertEqual(agent.log[-1]["reason"], "body_busy")
        self.assertEqual(agent.log[-1]["owner"], "hostile_reflex")

    def test_a_result_that_started_resets_the_body_busy_count(self) -> None:
        agent = self._agent()
        agent._body_busy = 0
        agent.log = []
        busy = SimpleNamespace(status=None, text="No new action started; body owner: hostile_reflex.")
        started = SimpleNamespace(status="succeeded", text="")
        agent._note_body_busy(SimpleNamespace(label="leave_nether"), busy)
        agent._note_body_busy(SimpleNamespace(label="leave_nether"), busy)
        self.assertIsNone(agent._note_body_busy(SimpleNamespace(label="leave_nether"), started))
        self.assertEqual(agent._body_busy, 0)

    def test_a_long_body_busy_burst_ends_the_run(self) -> None:
        agent = self._agent()
        agent._body_busy = 0
        agent.log = []
        busy = SimpleNamespace(status=None, text="No new action started; body owner: hostile_reflex.")
        for _ in range(BODY_BUSY_STOP - 1):
            agent._note_body_busy(SimpleNamespace(label="leave_nether"), busy)
            self.assertFalse(agent._stop_state(gs(), 10)["done"])
        agent._note_body_busy(SimpleNamespace(label="leave_nether"), busy)
        self.assertEqual(agent._stop_state(gs(), 10), {"done": True, "stop": "body_busy"})

    def test_a_winning_hold_does_not_count_toward_the_stop(self) -> None:
        # Live, run106: the held ticks at the blaze spawner ran HP 7->13->20 while the fortress
        # was being cleared, yet two of them ended the run on `body_held`. A hold that heals the
        # bot is the reflex winning the ground it holds, not run89's dead standoff, so it breaks
        # the streak rather than counting - two healing holds in a row never stop the run.
        agent = self._agent()
        held = SimpleNamespace(status="held")
        crowd = [("blaze", 11, 5.0)]
        agent._note_held(held, gs(health=7.0, inventory={}, hostiles=crowd),
                               gs(health=13.0, inventory={}, hostiles=crowd))
        self.assertEqual(agent._held_ticks, 0)
        agent._note_held(held, gs(health=13.0, inventory={}, hostiles=crowd),
                               gs(health=20.0, inventory={}, hostiles=crowd))
        self.assertFalse(agent._stop_state(gs(), 10)["done"])

    def test_a_rod_or_a_thinned_pack_is_progress_too(self) -> None:
        agent = self._agent()
        held = SimpleNamespace(status="held")
        crowd = [("blaze", 11, 5.0)]
        # A rod came in, health flat at full: the haul is still growing.
        agent._note_held(held, gs(health=20.0, inventory={"blaze_rod": 10}, hostiles=crowd),
                               gs(health=20.0, inventory={"blaze_rod": 11}, hostiles=crowd))
        self.assertEqual(agent._held_ticks, 0)
        # The pack thinned by two, no new rod yet: a kill landed.
        agent._note_held(held, gs(health=20.0, inventory={"blaze_rod": 11}, hostiles=crowd),
                               gs(health=20.0, inventory={"blaze_rod": 11}, hostiles=[("blaze", 9, 5.0)]))
        self.assertEqual(agent._held_ticks, 0)

    def test_a_walk_that_makes_ground_is_not_a_deadlock(self) -> None:
        # Live, run151 it55-64: six held `leave_nether` ticks while the dig-scaffold walk the
        # loop had already started advanced the body 869 -> 1043 blocks toward the gate. The
        # guard saw only holds with no heal, rod or thinning and ended the run at it65 with the
        # exit half walked. A held tick whose body crossed ground is the walk still working.
        agent = self._agent()
        held = SimpleNamespace(status="held")
        flat = dict(health=20.0, inventory={}, hostiles=[])
        agent._note_held(held, gs(pos=(869.5, 117.0, 1270.6), **flat),
                               gs(pos=(906.7, 117.0, 1364.5), **flat))
        self.assertEqual(agent._held_ticks, 0)
        # A hold that moved centimetres is still run89's standoff: the count keeps running.
        agent._note_held(held, gs(pos=(906.7, 117.0, 1364.5), **flat),
                               gs(pos=(906.9, 117.0, 1364.7), **flat))
        self.assertEqual(agent._held_ticks, 1)

    def test_a_held_dig_that_drifts_without_yielding_counts_as_a_stall(self) -> None:
        # Live, run206 it303-305: `gather_scaffold` (`collect_block netherrack x32`) held three
        # ticks in a row on one action id, the body drifting 6.4, 6.7 and 6.0 blocks along the rim
        # of a lava lake while the pack went 29 -> 29 netherrack. `HELD_MOVE_EPS` (0.5) read that
        # drift as the walk still making ground, so the streak never reached `BODY_HELD_STOP` and
        # the run burned five minutes a tick on a dig that produced nothing.
        agent = self._agent()
        held = SimpleNamespace(status="held")
        rim = dict(health=20.0, hostiles=[])
        # it303: the dig came back with twenty netherrack - the action is working, the streak breaks.
        agent._note_held(held, gs(pos=(-198.37, 33.0, -346.5), inventory={"netherrack": 9}, **rim),
                               gs(pos=(-192.03, 32.0, -346.49), inventory={"netherrack": 29}, **rim))
        self.assertEqual(agent._held_ticks, 0)
        # it304 and it305: nothing new in the pack, the body dragged six blocks each.
        agent._note_held(held, gs(pos=(-192.03, 32.0, -346.49), inventory={"netherrack": 29}, **rim),
                               gs(pos=(-185.46, 32.0, -347.5), inventory={"netherrack": 29}, **rim))
        self.assertEqual(agent._held_ticks, 1)
        agent._note_held(held, gs(pos=(-185.46, 32.0, -347.5), inventory={"netherrack": 29}, **rim),
                               gs(pos=(-179.5, 32.0, -347.9), inventory={"netherrack": 29}, **rim))
        self.assertEqual(agent._stop_state(gs(), 305), {"done": True, "stop": "body_held"})

    def test_a_held_dig_that_yields_blocks_is_not_a_stall(self) -> None:
        # The same held tick that drifts only a block is progress when the dig put blocks in the
        # pack: the stuck action is still producing, so the guard waits another budget.
        agent = self._agent()
        held = SimpleNamespace(status="held")
        agent._note_held(held, gs(pos=(-198.4, 33.0, -346.5), health=20.0,
                                  inventory={"netherrack": 9}, hostiles=[]),
                        gs(pos=(-197.9, 33.0, -346.6), health=20.0,
                           inventory={"netherrack": 29}, hostiles=[]))
        self.assertEqual(agent._held_ticks, 0)


class FleeStageTest(unittest.IsolatedAsyncioTestCase):
    """`leave_nether` crosses home under the flee stage, so the reflex stops fighting whatever is
    in reach and the walk is not held behind an endless spawner fight.

    Live, run106: two `leave_nether` ticks came back `[BODY_HELD]` 300 s each at a blaze spawner
    (owner hostile_reflex), and the run ended on `body_held` with twelve rods it never carried out.
    """

    class _Action:
        def __init__(self, label: str, tool: str, args: dict | None = None) -> None:
            self.label = label
            self.tool = tool
            self.args = args or {}
            self.rationale = "test"

    def _agent(self, order: list) -> Agent:
        agent = Agent.__new__(Agent)
        agent._slept_at_stronghold = False
        agent._end_entered = False
        agent._dragon_slain = False
        agent._powder_stowed = False
        agent._end_portal_cell = None
        agent.bed_pos = None
        agent._raised = []
        agent._pearl_wave_trips = 0
        agent.log = []

        class _MCP:
            async def call(self, tool, args, rationale):
                order.append(("call", tool))
                return SimpleNamespace(ok=True, text="", status="succeeded", action_id=None)

        agent.mcp = _MCP()
        from mlaya import graph
        for name in ("apply_flee", "apply_hunt", "restore_base"):
            tag = name.replace("apply_", "").replace("restore_base", "restore")

            async def staged(executor, reason, _tag=tag):
                order.append((_tag, reason))
                return {"ok": True}

            original = getattr(graph.survival, name)
            setattr(graph.survival, name, staged)
            self.addCleanup(setattr, graph.survival, name, original)
        return agent

    async def test_leave_nether_runs_under_the_flee_stage(self) -> None:
        order: list = []
        agent = self._agent(order)
        await agent._execute({"action": self._Action("leave_nether", "navigate", {"x": 1})})
        self.assertEqual([k for k, _ in order], ["flee", "call", "restore"])
        self.assertEqual(agent.log[0]["reason"], "flee_stage_on")

    async def test_an_ordinary_nether_walk_is_not_staged(self) -> None:
        order: list = []
        agent = self._agent(order)
        await agent._execute({"action": self._Action("explore", "navigate", {"heading": 90.0})})
        self.assertEqual([k for k, _ in order], ["call"])
        self.assertEqual(agent.log, [])


class DeathPolicyTest(unittest.IsolatedAsyncioTestCase):
    """The survival policy goes back on after every death and every dimension change.

    run90 died nine times in the Overworld, two of them 34 s apart and two 25 s apart, and the
    old age window re-applied the policy for three of the ten deaths. run119 never died on the
    way into the Nether and still lost the policy there: the crossing at it217 read `Death or
    dimension change; defaults restored`, and nothing re-armed it, so eight ticks of a blaze
    hunt ran on the server's cautious default.
    """

    def _agent(self) -> tuple[Agent, list]:
        agent = Agent.__new__(Agent)
        agent._slept_at_stronghold = False
        agent._end_entered = False
        agent._dragon_slain = False
        agent._powder_stowed = False
        agent._end_portal_cell = None
        agent.bed_pos = None
        agent._raised = []
        agent._pearl_wave_trips = 0
        agent._nether_landmarks = []
        agent._death_seen = None
        agent._policy_dim = None
        agent.log = []
        agent.mcp = None
        applied: list[str] = []

        async def apply(executor, reason, preset="base"):
            applied.append(reason)
            return {"ok": True}

        from mlaya import graph
        original = graph.survival.apply_policy
        graph.survival.apply_policy = apply
        self.addCleanup(setattr, graph.survival, "apply_policy", original)
        return agent, applied

    async def test_two_deaths_in_quick_succession_both_reapply(self) -> None:
        agent, applied = self._agent()
        await agent._rearm_policy(gs(last_death_at="2026-10-23T19:12:30Z",
                                     last_death_age_s=4.0))
        await agent._rearm_policy(gs(last_death_at="2026-10-23T19:12:30Z",
                                     last_death_age_s=20.0))
        await agent._rearm_policy(gs(last_death_at="2026-10-23T19:13:04Z",
                                     last_death_age_s=3.0))
        self.assertEqual(len(applied), 2)
        self.assertEqual([e["reason"] for e in agent.log], ["death", "death"])

    async def test_an_old_death_found_at_the_start_is_left_alone(self) -> None:
        agent, applied = self._agent()
        await agent._rearm_policy(gs(last_death_at="2026-10-22T08:00:00Z",
                                     last_death_age_s=50462.0))
        await agent._rearm_policy(gs())
        self.assertEqual(applied, [])

    async def test_crossing_into_the_nether_rearms_the_policy(self) -> None:
        agent, applied = self._agent()
        # The first tick is not a crossing: the policy the run applied at its start stands.
        await agent._rearm_policy(gs(dimension="minecraft:overworld"))
        await agent._rearm_policy(gs(dimension="minecraft:overworld"))
        self.assertEqual(applied, [])
        await agent._rearm_policy(gs(dimension="minecraft:the_nether"))
        self.assertEqual(len(applied), 1)
        self.assertEqual(agent.log[-1]["reason"], "dimension_policy_reapplied")
        self.assertEqual(agent.log[-1]["dimension"], "minecraft:the_nether")
        # Coming back out resets it the same way, and the walk home needs the base stage.
        await agent._rearm_policy(gs(dimension="minecraft:overworld"))
        self.assertEqual(len(applied), 2)

    async def test_a_death_and_a_crossing_on_one_tick_are_answered_separately(self) -> None:
        agent, applied = self._agent()
        await agent._rearm_policy(gs(dimension="minecraft:overworld"))
        await agent._rearm_policy(gs(dimension="minecraft:the_nether",
                                     last_death_at="2026-10-30T10:41:00Z", last_death_age_s=3.0))
        self.assertEqual(len(applied), 2)
        self.assertEqual([e["reason"] for e in agent.log],
                         ["death", "dimension_policy_reapplied"])


class ShutInTest(unittest.TestCase):
    """A pathfinder that cannot leave the pocket hands the tick to `dig_out`.

    run90 stood its last 330 ticks shut in; every walk answered `no path found` after 70-78
    nodes, the closest one beside the bot, where a search that truly runs out visits ~100,000.
    """

    POCKET = ("[NAVIGATION_STOPPED] Pathfinder stopped: no path found after 2 ms compute; "
              "visited 70 nodes, generated 78; closest node was 181,70,184.")
    # run95 it125: the walk began 105 m away and 52 blocks below the cell it was refused at.
    RUN95 = ("[NAVIGATION_STOPPED] Pathfinder stopped: no path found after 0 ms compute; "
             "visited 1 nodes, generated 1; closest node was -216,-2,-367.")
    FAR = ("[NAVIGATION_STOPPED] Pathfinder stopped: no path found after 900 ms compute; "
           "visited 101324 nodes, generated 120000; closest node was 240,70,150.")
    # run96: the body did not move on a re-issued route, reported with no node count for
    # `shut_in` to read. The first code is `[NAVIGATION_STOPPED]`, which is what used to reset
    # the count instead of raising it.
    STUCK = ("[NAVIGATION_STOPPED] Pathfinder stopped: repeated_movement_failure: "
             "Server confirmation deadline elapsed.")
    # run228 it321: refused 3.3 m from the feet cell after 12 nodes, the pocket the bot respawned
    # into after a lava death.
    RUN228 = ("[NAVIGATION_STOPPED] Pathfinder stopped: no path found after 0 ms compute; "
              "visited 12 nodes, generated 12; closest node was -52,33,5")
    # run260 it180: a Nether ledge 18 blocks long. The search exhausted itself in 140 nodes and
    # the closest node it reached was 29 blocks off - the ledge is the whole region, so the pocket
    # is elongated rather than a one-cell cage.
    RUN260 = ("[EXPLORATION_ROUTE_STOPPED] Pathfinder stopped: no path found after 1 ms compute; "
              "visited 140 nodes, generated 148; closest node was 177,33,-2")

    class _Action:
        def __init__(self, label: str) -> None:
            self.label = label

    @staticmethod
    def _dig(dug: int):
        """The settled `build_structure` answer a `dig_out` comes back with: an audit, no text."""
        return SimpleNamespace(ok=True, text="",
                               data={"structure": {"cells": 6, "placed": 0, "dug": dug,
                                                   "correct": 6, "left": [], "missing": []}})

    def _agent(self) -> Agent:
        agent = Agent.__new__(Agent)
        agent._slept_at_stronghold = False
        agent._end_entered = False
        agent._dragon_slain = False
        agent._powder_stowed = False
        agent._end_portal_cell = None
        agent.bed_pos = None
        agent._raised = []
        agent._pearl_wave_trips = 0
        agent._nether_landmarks = []
        agent._boxed = (None, 0)
        agent._dig_out_tries = 0
        return agent

    def test_reads_the_pocket_and_not_a_long_search(self) -> None:
        here = (182.5, 70.0, 181.5)
        self.assertTrue(shut_in(self.POCKET, here))
        self.assertTrue(shut_in("no path found after 1 ms compute; visited 76 nodes, generated "
                                "105; closest node was 178,70,183", here))
        self.assertFalse(shut_in(self.FAR, here))
        # Few nodes but the closest one far off: a ledge to cross, not a pocket.
        self.assertFalse(shut_in("no path found after 24 ms compute; visited 402 nodes, "
                                 "generated 436; closest node was 223,100,16", (364.3, 101, -11.5)))

    def test_an_elongated_ledge_is_a_pocket_too(self) -> None:
        # `BOXED_CLOSEST_M` used to be 5.0, which only catches a cage the body cannot step out of.
        # run260's ledge answered 140 nodes with its closest node 29 blocks off and the bot stood
        # on it for 188 ticks: an elongated pocket is the same trap, and `dig_out` never got the
        # tick because the latch never closed.
        self.assertTrue(shut_in(self.RUN260, (153.68, 33.0, -1.5)))
        # A search that ran far is still not a pocket, however far the closest node is.
        self.assertFalse(shut_in(self.FAR, (153.68, 33.0, -1.5)))

    def test_three_refusals_from_one_cell_shut_the_bot_in(self) -> None:
        agent = self._agent()
        here = gs(pos=(182.5, 70.0, 181.5))
        for label in ("explore", "get_wood", "explore")[:BOXED_REPEATS]:
            self.assertFalse(agent._boxed[1] >= BOXED_REPEATS)
            agent._note_boxed(here, self._Action(label), False, self.POCKET)
        self.assertEqual(agent._boxed, ((182, 70, 181), BOXED_REPEATS))

    def test_a_body_that_cannot_move_shuts_the_bot_in(self) -> None:
        # run96: 100 `explore` from one spawn cell walled in birch logs and leaves, every one
        # `repeated_movement_failure`, never a step. `shut_in` reads no node count off it, so the
        # count rose only once this refusal fed the tunnel directly; before, its
        # `[NAVIGATION_STOPPED]` code reset the count on the very tick that should have raised it.
        agent = self._agent()
        here = gs(pos=(-64.6, 73.0, 3.5))
        self.assertFalse(shut_in(self.STUCK, (-64.6, 73.0, 3.5)))
        for label in ("explore", "explore", "explore")[:BOXED_REPEATS]:
            self.assertFalse(agent._boxed[1] >= BOXED_REPEATS)
            agent._note_boxed(here, self._Action(label), False, self.STUCK)
        self.assertEqual(agent._boxed, ((-65, 73, 3), BOXED_REPEATS))

    def test_a_dug_tunnel_leaves_one_refusal_to_the_next_side(self) -> None:
        agent = self._agent()
        here = gs(pos=(182.5, 70.0, 181.5))
        agent._boxed = ((182, 70, 181), BOXED_REPEATS)
        agent._note_boxed(here, self._Action("dig_out"), True, "")
        self.assertEqual((agent._boxed[1], agent._dig_out_tries), (BOXED_REPEATS - 1, 1))
        agent._note_boxed(here, self._Action("explore"), False, self.POCKET)
        self.assertEqual(agent._boxed[1], BOXED_REPEATS)
        # A walk that got out clears it all: the body left the cell.
        agent._note_boxed(gs(pos=(190.5, 70.0, 181.5)), self._Action("explore"), True, "")
        self.assertEqual((agent._boxed, agent._dig_out_tries), ((None, 0), 0))

    def test_a_refused_dig_turns_to_the_next_side_then_gives_up(self) -> None:
        # run101 it6-181: boxed on a fractional-y perch on the old world's leftover frame, every
        # `dig_out` refused `[BUILD_INCOMPLETE] ... no path found; visited 1 node`. The side only
        # advanced on a dig that went through, so `dig_out_try` stayed 0 and the same east cells
        # were dug at 176 times to the iteration limit. A refused dig now turns to the next side,
        # and once every side has been tried round without giving the latch drops, so the tick is
        # no longer spent on `dig_out` alone.
        refused = ("[BUILD_INCOMPLETE] 3 cells still wrong: 3 were refused (-56,72,45: no path "
                   "found after 0 ms compute; visited 1 nodes, generated 1; closest node was "
                   "-57,72,45)")
        agent = self._agent()
        here = gs(pos=(-56.5, 72.56, 45.5))
        agent._boxed = ((-57, 72, 45), BOXED_REPEATS)
        for n in range(1, DIG_OUT_MAX_TRIES):
            agent._note_boxed(here, self._Action("dig_out"), False, refused)
            self.assertEqual(agent._dig_out_tries, n)   # the side turns on the refusal
            self.assertTrue(agent._boxed[1] >= BOXED_REPEATS)   # still shut in, dig_out still owns the tick
        # Every side tried round and none gave: the latch drops so the rest of the ladder runs.
        agent._note_boxed(here, self._Action("dig_out"), False, refused)
        self.assertEqual((agent._boxed, agent._dig_out_tries), ((None, 0), 0))

    def test_a_dig_that_broke_nothing_keeps_the_tunnel_once(self) -> None:
        # run228 it321-326: respawned in a pocket at (-49,32,5), `get_wood` refused, `dig_out`
        # came back ok with `dug: 0` and nothing moved, and that ok dropped the latch for one
        # tick. The refused walk got the tick back, refused again, and every other tick of the
        # six was a refusal. A dig that cleared no cell -- the corridor it asked for was already
        # air -- changed the pocket no more than the refusal before it, so the first one keeps
        # the tick and turns to the next side.
        agent = self._agent()
        here = gs(pos=(-48.33, 32.0, 5.52))
        for _ in range(BOXED_REPEATS):
            agent._note_boxed(here, self._Action("get_wood"), False, self.RUN228)
        self.assertTrue(agent._boxed[1] >= BOXED_REPEATS)
        agent._note_boxed(here, self._Action("dig_out"), True, "", self._dig(0),
                          {"pos_delta": 0.0, "inventory_delta": {}})
        self.assertEqual(agent._dig_out_tries, 1)   # the side still turns
        self.assertTrue(agent._boxed[1] >= BOXED_REPEATS)   # one open face proves nothing yet
        # run304 it149-152: a second no-op in a row proves a second face open -- open air is no
        # sealed pocket, and the refusals that raised the latch are no seal `dig_out` can answer.
        # The latch drops: the count to zero, the cell remembered, the tried-sides count kept, so
        # the walks get the tick and a later episode does not re-dig the air.
        agent._note_boxed(here, self._Action("dig_out"), True, "", self._dig(0),
                          {"pos_delta": 0.0, "inventory_delta": {}})
        self.assertEqual(agent._boxed, ((-49, 32, 5), 0))
        self.assertEqual(agent._dig_out_tries, 2)
        self.assertFalse(agent._boxed[1] >= BOXED_REPEATS)
        # A refusal from the same cell climbs the count back up without restarting the sides.
        agent._note_boxed(here, self._Action("get_wood"), False, self.RUN228)
        self.assertEqual(agent._boxed, ((-49, 32, 5), 1))
        self.assertEqual(agent._dig_out_tries, 2)   # the sides tried stay tried

    def test_noop_digs_remember_the_air_they_proved(self) -> None:
        # run324 it259-268: digs came back ok with `dug: 0` around (-37,65,-31) and the same air
        # cells were dug again through the escalation cycle. Each no-op dig records the cells it
        # proved air for `gs.air_cells` (the resolvers skip them); a dig that broke blocks proves
        # nothing, and the body leaving the cell forgets the proofs.
        class Dig:
            def __init__(self, cells) -> None:
                self.label = "dig_out"
                self.args = {"blocks": [{"x": x, "y": y, "z": z, "block_name": "air"}
                                        for x, y, z in cells]}

        agent = self._agent()
        here = gs(pos=(-36.5, 65.0, -30.5))
        agent._boxed = ((-37, 65, -30), BOXED_REPEATS)
        agent._note_boxed(here, Dig([(-36, 65, -31), (-36, 66, -31)]), True, "", self._dig(0),
                          {"pos_delta": 0.0, "inventory_delta": {}})
        self.assertEqual(agent._air_cells, frozenset({(-36, 65, -31), (-36, 66, -31)}))
        # A dig that broke blocks proves nothing about air.
        agent._note_boxed(here, Dig([(-37, 65, -32)]), True, "", self._dig(4),
                          {"pos_delta": 0.0, "inventory_delta": {}})
        self.assertEqual(agent._air_cells, frozenset({(-36, 65, -31), (-36, 66, -31)}))
        # A make_room pocket that cleared nothing proves its cells too.
        pocket = Dig([(-38, 65, -31)])
        pocket.label = "make_room"
        agent._note_boxed(here, pocket, True, "", self._dig(0),
                          {"pos_delta": 0.0, "inventory_delta": {}})
        self.assertEqual(agent._air_cells,
                         frozenset({(-36, 65, -31), (-36, 66, -31), (-38, 65, -31)}))
        # The body left the cell: the proofs belonged to the old ground.
        agent._note_boxed(gs(pos=(-30.5, 65.0, -30.5)), Dig([]), True, "", self._dig(0),
                          {"pos_delta": 0.0, "inventory_delta": {}})
        self.assertEqual(agent._air_cells, frozenset())

    def test_a_dig_that_broke_blocks_hands_the_walk_back(self) -> None:
        agent = self._agent()
        here = gs(pos=(-48.33, 32.0, 5.52))
        agent._boxed = ((-49, 32, 5), BOXED_REPEATS)
        agent._note_boxed(here, self._Action("dig_out"), True, "", self._dig(4),
                          {"pos_delta": 0.0, "inventory_delta": {}})
        self.assertEqual((agent._boxed[1], agent._dig_out_tries), (BOXED_REPEATS - 1, 1))
        # One more refusal from the same cell and the tunnel is back on the tick.
        agent._note_boxed(here, self._Action("get_wood"), False, self.RUN228)
        self.assertEqual(agent._boxed[1], BOXED_REPEATS)

    def test_a_dig_that_filled_the_pack_counts_as_a_change(self) -> None:
        # The audit says nothing was cleared, but blocks landed in the pack: cells did break,
        # and the walk gets its turn. A body that left the cell is read by the cell check itself.
        agent = self._agent()
        here = gs(pos=(-48.33, 32.0, 5.52))
        agent._boxed = ((-49, 32, 5), BOXED_REPEATS)
        agent._note_boxed(here, self._Action("dig_out"), True, "", self._dig(0),
                          {"pos_delta": 0.0, "inventory_delta": {"gravel": 3}})
        self.assertEqual(agent._boxed[1], BOXED_REPEATS - 1)

    def test_a_dig_with_no_audit_keeps_the_release_it_always_had(self) -> None:
        # The count is the only read that says whether a cell broke: a dig that cleared air moves
        # nobody and fills nothing, so a silent delta is not a failed dig. Without the audit the
        # tick keeps the benefit of the doubt.
        agent = self._agent()
        here = gs(pos=(182.5, 70.0, 181.5))
        agent._boxed = ((182, 70, 181), BOXED_REPEATS)
        agent._note_boxed(here, self._Action("dig_out"), True, "",
                          SimpleNamespace(ok=True, text="", data=None),
                          {"pos_delta": 0.0, "inventory_delta": {}})
        self.assertEqual((agent._boxed[1], agent._dig_out_tries), (BOXED_REPEATS - 1, 1))

    def test_silent_digs_still_release_after_every_side_gave(self) -> None:
        # The escape hatch is unchanged: a pocket nothing can dig is handed back after
        # DIG_OUT_MAX_TRIES tries so `make_room`, `explore` and System 2 get a turn, rather than
        # the run spending its whole budget on a wall that will not give. The no-op release cannot
        # fire here because every dig that breaks blocks starts the no-op streak over: broken,
        # air, broken, air -- eight tries of a half-giving pocket still end at the max.
        agent = self._agent()
        here = gs(pos=(-48.33, 32.0, 5.52))
        agent._boxed = ((-49, 32, 5), BOXED_REPEATS)
        for n in range(1, DIG_OUT_MAX_TRIES):
            dug = 4 if n % 2 else 0   # odd tries break a block, even tries clear air
            agent._note_boxed(here, self._Action("dig_out"), True, "", self._dig(dug),
                              {"pos_delta": 0.0, "inventory_delta": {}})
            self.assertEqual(agent._dig_out_tries, n)
            # Still latched: a no-op release would have zeroed the count (run304's fix).
            self.assertTrue(agent._boxed[1] >= 1)
        agent._note_boxed(here, self._Action("dig_out"), True, "", self._dig(0),
                          {"pos_delta": 0.0, "inventory_delta": {}})
        self.assertEqual((agent._boxed, agent._dig_out_tries), ((None, 0), 0))

    def test_work_done_in_place_keeps_the_count(self) -> None:
        # run95 it126: the tick after the first refused `go_home`, `collect_drops` succeeded in
        # the very cell the bot was suffocating in. A pickup, a craft or a meal proves nothing
        # about whether the pathfinder can leave, so it must not start the count over.
        agent = self._agent()
        here = gs(pos=(-215.4, -2.0, -366.4))
        agent._note_boxed(here, self._Action("go_home"), False, self.RUN95)
        agent._note_boxed(here, self._Action("collect_drops"), True, "")
        self.assertEqual(agent._boxed, ((-216, -2, -367), 1))
        agent._note_boxed(here, self._Action("go_home"), False, self.RUN95)
        agent._note_boxed(here, self._Action("go_home"), False, self.RUN95)
        self.assertEqual(agent._boxed, ((-216, -2, -367), BOXED_REPEATS))

    def test_moving_or_a_long_search_starts_over(self) -> None:
        agent = self._agent()
        agent._boxed = ((182, 70, 181), 2)
        agent._dig_out_tries = 2
        agent._note_boxed(gs(pos=(190.5, 70.0, 181.5)), self._Action("explore"), False,
                          self.FAR)
        self.assertEqual((agent._boxed, agent._dig_out_tries), ((None, 0), 0))

    def test_the_refusal_counts_at_the_cell_the_walk_ended_in(self) -> None:
        # run95 it125: the tick began at (-299,-54,-402), `go_home` left the body inside the wall
        # and the refusal named that very cell. Read against the pre-action cell it looked like a
        # walk that had simply run out of path, the count stayed at 0 of 3, and the bot answered
        # `go_home` from inside the block until it suffocated.
        agent = self._agent()
        agent._note_boxed(gs(pos=(-215.4, -2.0, -366.4)), self._Action("go_home"), False,
                          self.RUN95)
        self.assertEqual(agent._boxed, ((-216, -2, -367), 1))
        agent._note_boxed(gs(pos=(-215.4, -2.0, -366.4)), self._Action("go_home"), False,
                          self.RUN95)
        self.assertEqual(agent._boxed[1], 2)

    def test_the_pre_action_cell_is_not_what_the_refusal_speaks_about(self) -> None:
        # The same refusal read against the cell the tick *began* in: nothing is near the closest
        # node, so this is the shape that hid the pocket from run95's loop.
        agent = self._agent()
        agent._note_boxed(gs(pos=(-299.4, -54.0, -402.4)), self._Action("go_home"), False,
                          self.RUN95)
        self.assertEqual(agent._boxed, (None, 0))

    def test_inject_hands_it_to_the_state(self) -> None:
        agent = RecoverWriteOffTest._agent(RecoverWriteOffTest())
        agent._boxed = ((182, 70, 181), BOXED_REPEATS)
        agent._dig_out_tries = 2
        agent._water_ticks = 0
        injected = agent._inject(gs(pos=(182.5, 70.0, 181.5)))
        self.assertTrue(injected.boxed_in)
        self.assertEqual(injected.dig_out_try, 2)


class DeadEndTest(unittest.TestCase):
    """A body that has not left one cell while every walk is refused ends the run.

    run260 answered 250 route refusals from (147.54, 33, -1.46) across 188 ticks - no death, no
    movement, no stop. `_stop_state` knew `goal`, `limit`, `body_held` and `body_busy`; a pocket is
    none of those. The same observation writes the trail the bot walked in on and the cells that
    refused a route out of it, which is what lets the march aim back rather than turn a quadrant
    into a wall it has already tried four times.
    """

    RUN260 = ("[EXPLORATION_ROUTE_STOPPED] Pathfinder stopped: no path found after 1 ms compute; "
              "visited 140 nodes, generated 148; closest node was 177,33,-2")

    class _Action:
        def __init__(self, label: str, tool: str = "explore_frontier") -> None:
            self.label = label
            self.tool = tool

    @staticmethod
    def _agent() -> Agent:
        agent = Agent.__new__(Agent)
        agent._slept_at_stronghold = False
        agent._end_entered = False
        agent._dragon_slain = False
        agent._powder_stowed = False
        agent._end_portal_cell = None
        agent.bed_pos = None
        agent._raised = []
        agent._pearl_wave_trips = 0
        agent._nether_landmarks = []
        agent._dead_ends = []
        agent._trail = []
        agent._still_cell = None
        agent._still_ticks = 0
        agent._still_refusals = 0
        agent.settings = Settings()
        agent.settings.loop.max_iterations = 500
        agent.settings.loop.stop_when_complete = True
        agent._held_ticks = 0
        return agent

    def test_a_refusal_writes_the_cell_and_the_trail(self) -> None:
        agent = self._agent()
        agent._note_dead_end(gs(pos=(180.0, 33.0, -1.5)), self._Action("explore"), True, "")
        agent._note_dead_end(gs(pos=(147.54, 33.0, -1.46)), self._Action("explore"), False, self.RUN260)
        self.assertEqual(agent._trail, [(180, 33, -2), (147, 33, -2)])
        self.assertEqual(agent._dead_ends, [(147, 33, -2)])
        self.assertEqual((agent._still_cell, agent._still_ticks, agent._still_refusals),
                         ((147, 33, -2), 1, 1))

    def test_the_trail_is_a_breadcrumb_not_a_tick_record(self) -> None:
        # A waypoint every `TRAIL_STEP` blocks. A cell-per-tick trail would hold run260's
        # 153↔171 shuffle and scroll the way back to the gate out of the memory.
        agent = self._agent()
        for _ in range(100):
            agent._note_dead_end(gs(pos=(147.54, 33.0, -1.46)), self._Action("explore"), False,
                                 self.RUN260)
        self.assertEqual(agent._trail, [(147, 33, -2)])

    def test_a_walk_that_moved_is_not_written_off(self) -> None:
        agent = self._agent()
        agent._note_dead_end(gs(pos=(147.54, 33.0, -1.46)), self._Action("explore"), True, "")
        self.assertEqual(agent._dead_ends, [])
        self.assertEqual(agent._still_refusals, 0)

    def test_leaving_the_cell_starts_the_count_over(self) -> None:
        agent = self._agent()
        for _ in range(DEAD_END_STANDSTILL - 1):
            agent._note_dead_end(gs(pos=(147.54, 33.0, -1.46)), self._Action("explore"), False, self.RUN260)
        agent._note_dead_end(gs(pos=(131.5, 33.0, -1.5)), self._Action("explore"), False, self.RUN260)
        self.assertEqual((agent._still_cell, agent._still_ticks, agent._still_refusals),
                         ((131, 33, -2), 1, 1))

    def test_the_standstill_ends_the_run(self) -> None:
        agent = self._agent()
        here = (147.54, 33.0, -1.46)
        for _ in range(DEAD_END_STANDSTILL):
            agent._note_dead_end(gs(pos=here), self._Action("explore"), False, self.RUN260)
        self.assertEqual(agent._stop_state(gs(pos=here, dimension="the_nether"), 100),
                         {"done": True, "stop": "dead_end"})

    def test_a_run_that_walks_is_not_a_dead_end(self) -> None:
        agent = self._agent()
        for i in range(DEAD_END_STANDSTILL + 5):
            agent._note_dead_end(gs(pos=(150.5 + i, 33.0, -1.5)), self._Action("explore"), False,
                                 self.RUN260)
        self.assertFalse(agent._stop_state(gs(pos=(205.5, 33.0, -1.5), dimension="the_nether"),
                                           100)["done"])

    def test_refusals_alone_are_not_enough(self) -> None:
        # A bot that walks but is refused at every step is working, not shut in: the standstill
        # has to hold for the whole window, not just the refusal count.
        agent = self._agent()
        for i in range(DEAD_END_REFUSALS):
            agent._note_dead_end(gs(pos=(150.5 + i, 33.0, -1.5)), self._Action("explore"), False,
                                 self.RUN260)
        self.assertFalse(agent._stop_state(gs(pos=(175.5, 33.0, -1.5), dimension="the_nether"),
                                           100)["done"])

    def test_inject_hands_the_memory_to_the_state(self) -> None:
        agent = RecoverWriteOffTest._agent(RecoverWriteOffTest())
        agent._dead_ends = [(147, 33, -2)]
        agent._trail = [(131, 33, -2), (147, 33, -2)]
        injected = agent._inject(gs(pos=(147.54, 33.0, -1.46), dimension="the_nether"))
        self.assertEqual(injected.dead_end_cells, frozenset({(147, 33, -2)}))
        self.assertEqual(injected.walked_trail, ((131, 33, -2), (147, 33, -2)))


class SleepStrongholdLatchTest(unittest.TestCase):
    """The stronghold-respawn latch is pinned by the bed click that sets the respawn, day or night.

    `place_bed_stronghold` resolves first to a `navigate` to the bedside and only then to the `sleep`
    that lays or clicks the bed. The latch keys on the label `place_bed_stronghold` and
    `action.tool == "sleep"` (mirroring `_note_bed`): the walk sets no spawn, and with the portal
    lit and a bed at the frame this latch closes the whole run, so latching it on a bare walk would
    end the run before any bed was ever laid. The host records a daytime `activateBlock` respawn
    exactly like a night sleep, so the latch reads the payload's `respawnSet` - the one field both
    the day click and the night sleep set true - and `_note_end_crossing` clears it whenever the
    portal refuses the crossing on the pin.
    """

    class _Action:
        def __init__(self, label: str, tool: str) -> None:
            self.label = label
            self.tool = tool
            self.args = {}

    class _Result:
        def __init__(self, data: dict) -> None:
            self.data = data

    def _agent(self) -> Agent:
        agent = Agent.__new__(Agent)
        agent._slept_at_stronghold = False
        agent._respawn_pin_clears = 0
        agent._end_entered = False
        agent._dragon_slain = False
        agent._end_portal_cell = None
        agent._slept_at_stronghold = False
        agent.log = []
        return agent

    def _night(self) -> "_Result":
        return self._Result({"status": "succeeded",
                            "sleep": {"asleep": True, "morning": True, "respawnSet": True}})

    def _daytime_click(self) -> "_Result":
        # What the host answers a daytime bed click with: `respawnSet: true`, and - since the host
        # records the daytime `activateBlock` respawn like a night sleep - that click now writes the
        # personal respawn the portal guard reads, so `respawnSet` is trustworthy evidence.
        return self._Result({"status": "succeeded",
                            "sleep": {"asleep": False, "morning": False, "respawnSet": True,
                                      "observation": "Respawn point set at the bed, but daytime "
                                      "prevents sleeping (time is 759)."}})

    def test_the_walk_to_the_bed_does_not_latch(self) -> None:
        agent = self._agent()
        agent._note_sleep_stronghold(self._Action("place_bed_stronghold", "navigate"), True, {})
        self.assertFalse(agent._slept_at_stronghold)

    def test_an_unrelated_sleep_does_not_latch(self) -> None:
        agent = self._agent()
        agent._note_sleep_stronghold(self._Action("sleep", "sleep"), True, {})
        agent._note_sleep_stronghold(self._Action("go_home", "navigate"), True, {})
        self.assertFalse(agent._slept_at_stronghold)

    def test_the_daytime_click_latches(self) -> None:
        # The host now records the daytime `activateBlock` respawn, so a bed clicked by day is the
        # same evidence a night sleep is: `respawnSet: true` closes the latch and the run no longer
        # waits for night to pin the spawn. (run276 it10 latched on this click while the server had
        # recorded nothing and three `enter_the_end` ticks were refused; with the host fix the click
        # is real evidence, so latching on it is correct again.)
        agent = self._agent()
        agent._note_sleep_stronghold(self._Action("place_bed_stronghold", "sleep"), True, {},
                                     self._daytime_click())
        self.assertTrue(agent._slept_at_stronghold)

    def test_the_place_that_sleeps_in_the_bed_at_night_latches(self) -> None:
        agent = self._agent()
        agent._note_sleep_stronghold(self._Action("place_bed_stronghold", "sleep"), True, {},
                                     self._night())
        self.assertTrue(agent._slept_at_stronghold)

    def test_a_click_that_sets_no_respawn_does_not_latch(self) -> None:
        # A `sleep` that answers `respawnSet: false` - a refused interaction, a bed the server would
        # not accept - leaves the goal open: nothing was pinned, so the run must keep trying.
        agent = self._agent()
        agent._note_sleep_stronghold(
            self._Action("place_bed_stronghold", "sleep"), True, {},
            self._Result({"status": "succeeded", "sleep": {"asleep": False, "morning": False,
                                                            "respawnSet": False}}))
        self.assertFalse(agent._slept_at_stronghold)

    def test_a_refused_sleep_leaves_the_goal_open(self) -> None:
        agent = self._agent()
        agent._note_sleep_stronghold(self._Action("place_bed_stronghold", "sleep"), False, {})
        self.assertFalse(agent._slept_at_stronghold)

    def test_a_crossing_refused_on_the_pin_clears_the_latch(self) -> None:
        agent = self._agent()
        agent._slept_at_stronghold = True
        agent._note_end_crossing(self._Action("enter_the_end", "enter_end_portal"), False,
                                 "[END_PORTAL_RESPAWN_DISTANT] The last confirmed personal respawn "
                                 "bed is 2204.98 blocks from this portal.")
        self.assertFalse(agent._slept_at_stronghold)
        self.assertEqual(agent.log[-1]["reason"], "respawn_pin_cleared")
        self.assertEqual(agent.log[-1]["attempt"], 1)

    def test_a_crossing_that_went_through_keeps_the_pin(self) -> None:
        agent = self._agent()
        agent._slept_at_stronghold = True
        agent._note_end_crossing(self._Action("enter_the_end", "enter_end_portal"), True,
                                 "Entered the End.")
        self.assertTrue(agent._slept_at_stronghold)
        self.assertEqual(agent.log, [])

    def test_an_unrelated_refusal_keeps_the_pin(self) -> None:
        agent = self._agent()
        agent._slept_at_stronghold = True
        agent._note_end_crossing(self._Action("enter_the_end", "navigate"), False,
                                 "[NAVIGATION_STOPPED] no path found")
        agent._note_end_crossing(self._Action("mine_iron", "mine_block"), False,
                                 "[INVENTORY_FULL] pack full")
        self.assertTrue(agent._slept_at_stronghold)
        self.assertEqual(agent.log, [])


class EndLatchTest(unittest.TestCase):
    """Phase 5's three latches: the End reached, the end-portal cell to step into, the dragon dead.

    `_note_end_entered` reads the dimension of the observation (a resumed run in the End sets it
    too); `_note_portal` picks the interior `center` off an end-kind activation; `_note_dragon`
    closes the run only on the kill receipt, never on the fight entities going unloaded.
    """

    def _agent(self) -> Agent:
        agent = Agent.__new__(Agent)
        agent._end_entered = False
        agent._dragon_slain = False
        agent._end_portal_cell = None
        agent._end_portal_active = False
        agent._frame_eyes = 0
        return agent

    # --- the End reached ---

    def test_an_end_observation_latches_the_entry(self) -> None:
        agent = self._agent()
        agent._note_end_entered(gs(dimension="minecraft:the_end"))
        self.assertTrue(agent._end_entered)

    def test_an_overworld_observation_does_not_latch(self) -> None:
        agent = self._agent()
        agent._note_end_entered(gs(dimension="minecraft:overworld"))
        agent._note_end_entered(gs(dimension="minecraft:the_nether"))
        self.assertFalse(agent._end_entered)

    def test_the_entry_latch_only_ever_sets(self) -> None:
        # A resumed run that is back in the Overworld (a death-respawn) must not read the latch back
        # off: once reached, the End stays reached for the run.
        agent = self._agent()
        agent._note_end_entered(gs(dimension="minecraft:the_end"))
        agent._note_end_entered(gs(dimension="minecraft:overworld"))
        self.assertTrue(agent._end_entered)

    # --- the end-portal cell ---

    def test_an_end_activation_latches_the_centre_cell(self) -> None:
        # `activate_portal` on the end frame reports the interior `center` - the cell the crossing
        # steps into, not the frame corner the locate saved.
        agent = self._agent()
        fill = Action("activate_end_portal", "activate_portal", {"x": 100, "y": 60, "z": 200}, "")
        res = SimpleNamespace(data={"response": {"data": {"result": {
            "portal": {"kind": "end", "center": {"x": 100, "y": 59, "z": 200},
                       "eyesAfter": 12, "activated": True}}}}},
            text="Activated the end portal.\nFilled sockets: 11 → 12 of 12.")
        agent._note_portal(fill, True, {}, res)
        self.assertEqual(agent._end_portal_cell, (100, 59, 200))

    def test_a_non_end_portal_leaves_the_cell_empty(self) -> None:
        # The centre latch guards on `kind == "end"`: a nether activation carries no end cell.
        agent = self._agent()
        fill = Action("activate_end_portal", "activate_portal", {"x": 100, "y": 60, "z": 200}, "")
        res = SimpleNamespace(data={"portal": {"kind": "nether",
                                               "center": {"x": 1, "y": 2, "z": 3}}},
                              text="Filled sockets: 11 → 12 of 12.")
        agent._note_portal(fill, True, {}, res)
        self.assertIsNone(agent._end_portal_cell)

    def test_an_activation_without_a_centre_keeps_the_frame_fallback(self) -> None:
        agent = self._agent()
        fill = Action("activate_end_portal", "activate_portal", {"x": 100, "y": 60, "z": 200}, "")
        res = SimpleNamespace(data={"portal": {"kind": "end", "eyesAfter": 12}},
                              text="Filled sockets: 11 → 12 of 12.")
        agent._note_portal(fill, True, {}, res)
        self.assertIsNone(agent._end_portal_cell)

    # --- the dragon dead ---

    def test_the_kill_receipt_latches_the_goal(self) -> None:
        agent = self._agent()
        kill = Action("shoot_dragon", "shoot_dragon", {"entity_id": 42}, "")
        res = SimpleNamespace(data={"combat": {"outcome": "dragon_died"}}, text="")
        agent._note_dragon(kill, True, res)
        self.assertTrue(agent._dragon_slain)

    def test_the_receipt_text_is_enough_when_the_payload_is_not(self) -> None:
        agent = self._agent()
        kill = Action("attack_perch", "attack_dragon_perch", {"entity_id": 42}, "")
        res = SimpleNamespace(data=None, text="End combat: dragon_died.")
        agent._note_dragon(kill, True, res)
        self.assertTrue(agent._dragon_slain)

    def test_a_cancelled_final_blow_still_latches(self) -> None:
        # `ok` is not required: a strike the server reported as killed, then cancelled the action
        # wrapper on, still killed the dragon.
        agent = self._agent()
        kill = Action("attack_perch", "attack_dragon_perch", {"entity_id": 42}, "")
        res = SimpleNamespace(data={"combat": {"outcome": "dragon_died"}}, text="")
        agent._note_dragon(kill, False, res)
        self.assertTrue(agent._dragon_slain)

    def test_a_crystal_blow_does_not_latch_the_dragon(self) -> None:
        # The crystal tool shares the receipt channel, but an `outcome` that is not `dragon_died`
        # (and no receipt line) leaves the goal open.
        agent = self._agent()
        pop = Action("destroy_crystal", "destroy_end_crystal", {"entity_id": 7}, "")
        res = SimpleNamespace(data={"combat": {"outcome": "crystal_destroyed"}}, text="")
        agent._note_dragon(pop, True, res)
        self.assertFalse(agent._dragon_slain)

    def test_an_empty_arena_is_not_a_dead_dragon(self) -> None:
        # The entities going unloaded is "nothing loaded", not "all dead": a view-status tick with
        # no receipt never latches the kill.
        agent = self._agent()
        look = Action("position_end", "navigate", {"x": 0, "y": 64, "z": 0}, "")
        res = SimpleNamespace(data={"endFight": {"dragons": [], "crystals": []}}, text="")
        agent._note_dragon(look, True, res)
        self.assertFalse(agent._dragon_slain)

    def test_an_unrelated_tool_never_touches_the_goal(self) -> None:
        agent = self._agent()
        other = Action("mine_stone", "collect_block", {}, "")
        res = SimpleNamespace(data={"combat": {"outcome": "dragon_died"}}, text="dragon_died")
        agent._note_dragon(other, True, res)
        self.assertFalse(agent._dragon_slain)


class ObserverBetterOverrideTest(unittest.IsolatedAsyncioTestCase):
    """On the observer's disagree the loop can take its `better` label next tick (`--use-observer-better`).

    Off by default: the override block in `_guard` is gated by `loop.use_observer_better`, so the
    rest of the suite (which builds `Settings()` with the flag off) never reaches it. On, a pending
    `better` that still resolves and differs from Laya's pick is run instead - marked in the record
    and the log - but only when it beats the resolvable/different/cooldown guards, so the worst case
    stays the very action Laya would have run anyway.
    """

    class _Log:
        def __init__(self) -> None:
            self.records: list = []

        def append(self, rec) -> None:
            self.records.append(rec)

    def _agent(self) -> Agent:
        agent = Agent.__new__(Agent)  # bypass __init__: no Laya, no MCP session
        agent._blocked_label = None
        agent._stall_dropped = {}
        agent._stall_escalations = 0
        agent._pending_better = None
        agent._better_forced_label = None
        agent._better_forced_n = 0
        agent.observer = None
        agent.log = self._Log()
        agent.history = []
        agent.settings = Settings()
        agent.settings.loop.use_observer_better = True
        return agent

    def _state(self, label: str):
        return {"before": gs(), "decision": Decision(label), "iteration": 7}

    async def test_a_pending_better_overrides_lazy_label_and_marks_the_record(self) -> None:
        agent = self._agent()
        agent._pending_better = "gather_scaffold"
        laya = Action("gather_mushrooms", "collect_block", {}, "pick")
        alt = Action("gather_scaffold", "collect_block", {"block_name": "dirt"}, "stack")
        with mock.patch.object(graph, "resolve",
                               side_effect=lambda lbl, g, t=None: laya if lbl == "gather_mushrooms"
                               else alt if lbl == "gather_scaffold" else None):
            out = await agent._guard(self._state("gather_mushrooms"))
        self.assertIs(out["action"], alt)
        self.assertEqual(out["observer_forced"], "gather_scaffold")
        self.assertEqual(out["note"], "observer better -> gather_scaffold")
        # One-shot: the pending slot is cleared, and the override is named in the log beside the
        # stall and unblock overrides.
        self.assertIsNone(agent._pending_better)
        self.assertEqual(agent.log.records[-1]["reason"], "observer_better")
        self.assertEqual(agent._better_forced_label, "gather_scaffold")
        self.assertEqual(agent._better_forced_n, 1)

    async def test_no_pending_leaves_layas_action(self) -> None:
        agent = self._agent()
        laya = Action("gather_mushrooms", "collect_block", {}, "pick")
        with mock.patch.object(graph, "resolve",
                               side_effect=lambda lbl, g, t=None: laya if lbl == "gather_mushrooms" else None):
            out = await agent._guard(self._state("gather_mushrooms"))
        self.assertIs(out["action"], laya)
        self.assertNotIn("observer_forced", out)

    async def test_a_better_that_echoes_layas_label_is_no_override(self) -> None:
        agent = self._agent()
        agent._pending_better = "gather_mushrooms"
        laya = Action("gather_mushrooms", "collect_block", {}, "pick")
        with mock.patch.object(graph, "resolve",
                               side_effect=lambda lbl, g, t=None: laya if lbl == "gather_mushrooms" else None):
            out = await agent._guard(self._state("gather_mushrooms"))
        self.assertIs(out["action"], laya)
        self.assertNotIn("observer_forced", out)

    async def test_a_better_that_no_longer_resolves_falls_back_to_laya(self) -> None:
        agent = self._agent()
        agent._pending_better = "gather_scaffold"
        laya = Action("gather_mushrooms", "collect_block", {}, "pick")
        with mock.patch.object(graph, "resolve",
                               side_effect=lambda lbl, g, t=None: laya if lbl == "gather_mushrooms" else None):
            out = await agent._guard(self._state("gather_mushrooms"))
        self.assertIs(out["action"], laya)
        self.assertNotIn("observer_forced", out)

    async def test_the_flag_off_never_overrides(self) -> None:
        agent = self._agent()
        agent.settings.loop.use_observer_better = False
        agent._pending_better = "gather_scaffold"
        laya = Action("gather_mushrooms", "collect_block", {}, "pick")
        alt = Action("gather_scaffold", "collect_block", {}, "stack")
        with mock.patch.object(graph, "resolve",
                               side_effect=lambda lbl, g, t=None: laya if lbl == "gather_mushrooms"
                               else alt if lbl == "gather_scaffold" else None):
            out = await agent._guard(self._state("gather_mushrooms"))
        self.assertIs(out["action"], laya)

    async def test_the_cooldown_stops_forcing_the_same_label_forever(self) -> None:
        # A wrong verdict that keeps naming the same `better` cannot pin the run: after
        # OBSERVER_BETTER_REPEATS forced ticks the guard lets Laya's own choice through again.
        from mlaya.graph import OBSERVER_BETTER_REPEATS
        agent = self._agent()
        agent._better_forced_label = "gather_scaffold"
        agent._better_forced_n = OBSERVER_BETTER_REPEATS
        agent._pending_better = "gather_scaffold"
        laya = Action("gather_mushrooms", "collect_block", {}, "pick")
        alt = Action("gather_scaffold", "collect_block", {}, "stack")
        with mock.patch.object(graph, "resolve",
                               side_effect=lambda lbl, g, t=None: laya if lbl == "gather_mushrooms"
                               else alt if lbl == "gather_scaffold" else None):
            out = await agent._guard(self._state("gather_mushrooms"))
        self.assertIs(out["action"], laya)
        self.assertNotIn("observer_forced", out)

    async def test_a_primary_phase_lifts_the_cooldown(self) -> None:
        # In the late phases (plan prepare_end_dragon Strang B) the observer is the primary
        # selector: a staged `better` that is still a legal candidate is forced every tick, even
        # past OBSERVER_BETTER_REPEATS, because Laya's head never trained on those iterations. The
        # pick still has to resolve, so lifting the cooldown can only ever force a legal move.
        from mlaya.graph import OBSERVER_BETTER_REPEATS
        agent = self._agent()
        agent._better_forced_label = "gather_scaffold"
        agent._better_forced_n = OBSERVER_BETTER_REPEATS  # would bite outside a primary phase
        agent._pending_better = "gather_scaffold"
        laya = Action("gather_mushrooms", "collect_block", {}, "pick")
        alt = Action("gather_scaffold", "collect_block", {}, "stack")
        state = {"before": gs(dimension="minecraft:the_end"),
                 "decision": Decision("gather_mushrooms"), "iteration": 7}
        with mock.patch.object(graph, "resolve",
                               side_effect=lambda lbl, g, t=None: laya if lbl == "gather_mushrooms"
                               else alt if lbl == "gather_scaffold" else None):
            out = await agent._guard(state)
        self.assertIs(out["action"], alt)
        self.assertEqual(out["observer_forced"], "gather_scaffold")
        # The policy line names the phase and marks it as the primary-selector path.
        self.assertEqual(agent.log.records[-1]["phase"], "end_dragon")
        self.assertTrue(agent.log.records[-1]["primary"])

    async def test_an_overworld_lull_still_honours_the_cooldown(self) -> None:
        # Outside the primary phases the bounded override is unchanged: the diamond-kit lull still
        # lets Laya's own choice through once the cooldown is spent.
        from mlaya.graph import OBSERVER_BETTER_REPEATS
        agent = self._agent()
        agent._better_forced_label = "gather_scaffold"
        agent._better_forced_n = OBSERVER_BETTER_REPEATS
        agent._pending_better = "gather_scaffold"
        laya = Action("gather_mushrooms", "collect_block", {}, "pick")
        alt = Action("gather_scaffold", "collect_block", {}, "stack")
        state = {"before": gs(dimension="minecraft:overworld"),
                 "decision": Decision("gather_mushrooms"), "iteration": 7}
        with mock.patch.object(graph, "resolve",
                               side_effect=lambda lbl, g, t=None: laya if lbl == "gather_mushrooms"
                               else alt if lbl == "gather_scaffold" else None):
            out = await agent._guard(state)
        self.assertIs(out["action"], laya)
        self.assertNotIn("observer_forced", out)


class RunObserverIngestTest(unittest.IsolatedAsyncioTestCase):
    """`_run_observer` turns the observer's verdict into (or clears) the pending `better` override."""

    class _Log:
        def __init__(self) -> None:
            self.records: list = []

        def append(self, rec) -> None:
            self.records.append(rec)

    def _agent(self, verdict) -> Agent:
        agent = Agent.__new__(Agent)
        agent._pending_better = None
        agent._better_forced_label = None
        agent._better_forced_n = 0
        agent.observer = SimpleNamespace(ingest=lambda rec: {"verdict": verdict})
        agent.log = self._Log()
        return agent

    def _rec(self, label="gather_mushrooms", candidates=None, progressed=False, stage="action"):
        return {"stage": stage, "label": label,
                "candidates": candidates or ["gather_mushrooms", "gather_scaffold"],
                "progressed": progressed}

    async def test_a_disagree_with_a_valid_better_stages_it(self) -> None:
        agent = self._agent({"agree": False, "better": "gather_scaffold"})
        await agent._run_observer(self._rec())
        self.assertEqual(agent._pending_better, "gather_scaffold")

    async def test_an_agree_clears_the_pending_slot(self) -> None:
        agent = self._agent({"agree": True, "better": None})
        agent._pending_better = "gather_scaffold"  # a stale override from an earlier tick
        await agent._run_observer(self._rec())
        self.assertIsNone(agent._pending_better)

    async def test_a_better_outside_the_candidates_is_ignored(self) -> None:
        agent = self._agent({"agree": False, "better": "mine_diamond"})
        await agent._run_observer(self._rec())
        self.assertIsNone(agent._pending_better)

    async def test_a_better_echoing_layas_label_is_ignored(self) -> None:
        agent = self._agent({"agree": False, "better": "gather_mushrooms"})
        await agent._run_observer(self._rec())
        self.assertIsNone(agent._pending_better)

    async def test_progress_on_the_forced_label_resets_the_cooldown(self) -> None:
        agent = self._agent({"agree": True, "better": None})
        agent._better_forced_label = "gather_scaffold"
        agent._better_forced_n = 2
        await agent._run_observer(self._rec(label="gather_scaffold", progressed=True))
        self.assertIsNone(agent._better_forced_label)
        self.assertEqual(agent._better_forced_n, 0)

    async def test_no_observer_is_a_no_op(self) -> None:
        agent = self._agent({"agree": False, "better": "gather_scaffold"})
        agent.observer = None
        await agent._run_observer(self._rec())
        self.assertIsNone(agent._pending_better)

    async def test_a_defer_tick_stages_no_override_and_clears_pending(self) -> None:
        # A defer is a danger tick the survival policy owns; the observer still judges it (its story
        # has no gap) but its disagreement must not force an action into the danger.
        agent = self._agent({"agree": False, "better": "gather_scaffold"})
        agent._pending_better = "gather_scaffold"  # left over from the action tick before the defer
        await agent._run_observer(self._rec(label=None, stage="defer",
                                            candidates=["gather_mushrooms", "gather_scaffold"]))
        self.assertIsNone(agent._pending_better)

    async def test_a_still_offered_pending_survives_a_gap_tick(self) -> None:
        # The lagging verdict is one-shot: a gap tick that re-proposes nothing (here an unofferable
        # `better`) must not wipe a pending label that is still on the menu, or an override only ever
        # wanted on a fraction of the ticks could never latch (live, run261: craft_flint_and_steel).
        agent = self._agent({"agree": False, "better": "mine_diamond"})  # not in the candidates
        agent._pending_better = "gather_scaffold"
        await agent._run_observer(self._rec())  # candidates still hold gather_scaffold
        self.assertEqual(agent._pending_better, "gather_scaffold")

    async def test_a_pending_no_longer_offered_is_cleared(self) -> None:
        # Once the kept label leaves the candidate menu there is nothing to force, so the slot drops.
        agent = self._agent({"agree": False, "better": "mine_diamond"})
        agent._pending_better = "gather_scaffold"
        await agent._run_observer(self._rec(candidates=["gather_mushrooms", "mine_coal"]))
        self.assertIsNone(agent._pending_better)

    async def test_an_unoffered_better_is_logged_as_a_candidate_gap(self) -> None:
        # A disagree whose `better` the planner never offered this tick cannot be forced (it is
        # illegal), but it marks a gap in the phase's candidate set - the run281 pattern (plan
        # Strang B). It is logged, never staged.
        agent = self._agent({"agree": False, "better": "mine_diamond"})
        await agent._run_observer(self._rec())  # candidates lack mine_diamond
        self.assertIsNone(agent._pending_better)
        rec = agent.log.records[-1]
        self.assertEqual(rec["reason"], "observer_better_unoffered")
        self.assertEqual(rec["better"], "mine_diamond")
        self.assertEqual(rec["laya"], "gather_mushrooms")

    async def test_an_offered_better_is_not_logged_as_a_gap(self) -> None:
        # The gap log is only for the unoffered case: a staged, legal `better` is not a gap.
        agent = self._agent({"agree": False, "better": "gather_scaffold"})
        await agent._run_observer(self._rec())  # gather_scaffold IS offered -> staged, not logged
        self.assertEqual(agent._pending_better, "gather_scaffold")
        self.assertFalse(any(r.get("reason") == "observer_better_unoffered"
                             for r in agent.log.records))


class AgentStateChannelsTest(unittest.TestCase):
    """`observer_forced` must be a declared channel, or the graph drops `_guard`'s value before the
    record reads it - the override then runs but is never marked (the first live run's silent bug).
    """

    def test_observer_forced_is_a_declared_channel(self) -> None:
        self.assertIn("observer_forced", graph.AgentState.__annotations__)

    async def _decide_resets_it(self) -> dict:
        agent = Agent.__new__(Agent)
        agent.brain = SimpleNamespace(decide=lambda *_a, **_k: Decision("mine_stone"))
        return await agent._decide({"before": gs()})

    def test_decide_resets_the_marker_each_tick(self) -> None:
        # Reset in _decide, like `escalated`, so a once-forced tick does not mark every later record.
        import asyncio as _asyncio
        out = _asyncio.run(self._decide_resets_it())
        self.assertIsNone(out["observer_forced"])


if __name__ == "__main__":
    unittest.main()
