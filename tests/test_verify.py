"""Reward signal: `diff` + `progressed` for the overworld -> Nether gate.

The gate's later steps touch no simple inventory gain. Building the frame *spends* obsidian,
and lighting the portal changes no stack at all - it only turns the frame into a
`nether_portal` block. So the diff carries two world-block booleans and the frame is judged by
the obsidian leaving the pack, which is why these are pinned here.
"""
from __future__ import annotations

import unittest

from mlaya.perception import BlockHit, GameState
from mlaya.verify import diff, exploration_reached, progressed


def gs(**kw) -> GameState:
    g = GameState()
    g.inventory = kw.pop("inventory", {})
    for k, v in kw.items():
        setattr(g, k, v)
    return g


def _hit(name: str) -> list[BlockHit]:
    return [BlockHit(name, name, 0, -58, 0, 3.0)]


class CollectSmeltedProgressTest(unittest.TestCase):
    """A refusal is not the quiet first half of a drain.

    Draining the base furnace is two calls: a look into it, which changes nothing, and the
    reach-in, which lands the output in the pack. So an empty inventory delta counts as progress
    on a call that succeeded -- but a *refusal* leaves the delta empty too, and reading that as
    progress reset the stuck count on every attempt. Live, run49: `collect_smelted` answered
    `[CONTAINER_NOT_PRESENT] The loaded target block is furnace, not a supported container` 26
    times running and was never dropped from the offer, because it never looked stuck.
    """

    REFUSAL = "[CONTAINER_NOT_PRESENT] The loaded target block is furnace, not a supported container"

    def test_the_quiet_look_into_an_open_furnace_is_progress(self) -> None:
        self.assertTrue(progressed("collect_smelted", diff(gs(), gs()), ok=True))

    def test_the_items_landing_in_the_pack_are_progress(self) -> None:
        d = diff(gs(inventory={"beef": 2}), gs(inventory={"beef": 2, "cooked_beef": 1}))
        self.assertTrue(progressed("collect_smelted", d))

    def test_a_refusal_is_not_progress_however_empty_the_delta(self) -> None:
        d = diff(gs(), gs())
        self.assertEqual(d["inventory_delta"], {})
        self.assertFalse(progressed("collect_smelted", d, ok=False))

    def test_four_refusals_in_a_row_then_get_dropped(self) -> None:
        # The shape that used to be impossible: the same code, counted four times, reaches the
        # threshold. `_track_stuck` is what reads this verdict, so the guard is what this pins.
        from mlaya.graph import Agent, STUCK_REPEATS
        agent = Agent.__new__(Agent)
        agent.bed_pos = None
        agent._nether_landmarks = []
        agent._stuck_reps = {}
        agent._stuck_code = {}
        agent._stuck_off = {}
        agent.log = []
        d = diff(gs(), gs())
        for _ in range(STUCK_REPEATS):
            ok = False
            agent._track_stuck("collect_smelted", ok, self.REFUSAL,
                               progressed("collect_smelted", d, ok))
        self.assertIn("collect_smelted", agent._stuck_off)


class NetherProgressTest(unittest.TestCase):
    def test_craft_bucket_needs_a_bucket(self) -> None:
        d = diff(gs(inventory={"iron_ingot": 3}), gs(inventory={"bucket": 1}))
        self.assertTrue(progressed("craft_bucket", d))
        self.assertFalse(progressed("craft_bucket",
                                    diff(gs(inventory={"iron_ingot": 3}),
                                         gs(inventory={"iron_ingot": 1}))))

    def test_fill_bucket_is_the_water_bucket_gain(self) -> None:
        d = diff(gs(inventory={"bucket": 1}), gs(inventory={"water_bucket": 1}))
        self.assertTrue(progressed("fill_bucket", d))

    def test_mine_obsidian_is_the_obsidian_gain(self) -> None:
        d = diff(gs(inventory={}), gs(inventory={"obsidian": 10}))
        self.assertTrue(progressed("mine_obsidian", d))
        # Cobblestone spent closing lava is not obsidian progress.
        self.assertFalse(progressed("mine_obsidian",
                                    diff(gs(inventory={"cobblestone": 5}),
                                         gs(inventory={"cobblestone": 3}))))

    def test_approach_lava_is_the_walk_to_the_pond(self) -> None:
        # The step carries no item and places no block: getting beside the lava is the whole job,
        # because a source only enters the scan once the bot stands near it (live, run114: 66
        # explore/go_home ticks with seven obsidian still owed).
        self.assertTrue(progressed("approach_lava",
                                   diff(gs(pos=(-7.4, 68.0, -55.6)),
                                       gs(pos=(-11.0, 39.0, -5.0)))))
        self.assertFalse(progressed("approach_lava",
                                    diff(gs(pos=(-7.4, 68.0, -55.6)),
                                        gs(pos=(-7.0, 68.0, -55.0)))))

    def test_stow_blaze_powder_is_the_powder_leaving_the_pack(self) -> None:
        # run253 it142-151: the walk counted as progress, so six `stow_blaze_powder` ticks that
        # covered ~1,800 blocks home and back and banked nothing read as six working ticks.
        walked = diff(gs(pos=(-79.5, 78.0, 55.5), inventory={"blaze_powder": 16}),
                      gs(pos=(72.5, 71.0, 311.4), inventory={"blaze_powder": 16}))
        self.assertGreater(walked["pos_delta"], 2)
        self.assertFalse(progressed("stow_blaze_powder", walked, ok=True))
        banked = diff(gs(pos=(-79.5, 78.0, 55.5), inventory={"blaze_powder": 16}),
                      gs(pos=(-79.5, 78.0, 55.5), inventory={}))
        self.assertTrue(progressed("stow_blaze_powder", banked, ok=True))

    def test_get_flint_is_the_flint_gain(self) -> None:
        self.assertTrue(progressed("get_flint", diff(gs(inventory={}),
                                                     gs(inventory={"flint": 1, "gravel": 8}))))
        self.assertFalse(progressed("get_flint", diff(gs(inventory={}),
                                                      gs(inventory={"gravel": 8}))))

    def test_craft_flint_and_steel_is_its_own_gain(self) -> None:
        d = diff(gs(inventory={"flint": 1, "iron_ingot": 1}),
                 gs(inventory={"flint_and_steel": 1}))
        self.assertTrue(progressed("craft_flint_and_steel", d))

    def test_build_portal_is_the_obsidian_leaving_the_pack(self) -> None:
        d = diff(gs(inventory={"obsidian": 10, "cobblestone": 21}),
                 gs(inventory={"cobblestone": 17}))
        self.assertTrue(progressed("build_portal", d))
        self.assertFalse(progressed("build_portal",
                                    diff(gs(inventory={"obsidian": 10}),
                                         gs(inventory={"obsidian": 10}))))

    def test_light_portal_is_the_portal_block_appearing(self) -> None:
        d = diff(gs(), gs(resources={"nether_portal": _hit("nether_portal")}))
        self.assertTrue(progressed("light_portal", d))
        self.assertFalse(progressed("light_portal", diff(gs(), gs())))

    def test_place_bed_is_the_bed_block_appearing(self) -> None:
        d = diff(gs(inventory={"white_bed": 1}),
                 gs(resources={"white_bed": _hit("white_bed")}))
        self.assertTrue(progressed("place_bed", d))
        self.assertFalse(progressed("place_bed",
                                    diff(gs(inventory={"white_bed": 1}),
                                         gs(inventory={}))))

    def test_take_bed_is_the_bed_entering_the_pack(self) -> None:
        # `take_bed` collects a standing bed, so the bed lands in the pack like any gather. It
        # was not in INVENTORY_LABELS, which made all 154 `take_bed` ticks in the archived logs
        # read as wasted ticks - and a wasted tick is dropped from the corpus, so the fine-tune
        # never sees a state in which a stray bed is fetched.
        d = diff(gs(inventory={}, resources={"white_bed": _hit("white_bed")}),
                 gs(inventory={"white_bed": 1}))
        self.assertTrue(progressed("take_bed", d))
        self.assertFalse(progressed("take_bed",
                                    diff(gs(inventory={"white_bed": 1}),
                                         gs(inventory={"white_bed": 1}))))

    def test_the_prep_crafts_are_their_own_gain(self) -> None:
        # These crafts had no rule at all, so every tick that landed its item in the pack read
        # as wasted: live, run269 it131 `craft_pickaxe_spare` (diamond -3, stick -2,
        # diamond_pickaxe +1) -- the very step `_expedition_ready` waits for -- and across the
        # archived logs 93 of 95 spare-pickaxe, 55 of 65 bowl and 14 of 26 stew ticks. A tick
        # the verifier calls wasted is dropped from the corpus, so the fine-tune never sees the
        # pack state in which the expedition is being stocked.
        self.assertTrue(progressed("craft_pickaxe_spare",
                                    diff(gs(inventory={"diamond": 3, "stick": 2}),
                                        gs(inventory={"diamond_pickaxe": 1}))))
        self.assertTrue(progressed("craft_bowl",
                                   diff(gs(inventory={"acacia_planks": 3}),
                                        gs(inventory={"bowl": 1}))))
        self.assertTrue(progressed("craft_stew",
                                   diff(gs(inventory={"red_mushroom": 1, "brown_mushroom": 1}),
                                        gs(inventory={"mushroom_stew": 1}))))
        self.assertTrue(progressed("craft_bed_stronghold",
                                   diff(gs(inventory={"white_wool": 3, "acacia_log": 1}),
                                        gs(inventory={"white_bed": 1}))))
        # Spending the material without the product landing is not the craft working.
        self.assertFalse(progressed("craft_pickaxe_spare",
                                    diff(gs(inventory={"diamond": 3, "stick": 2}),
                                        gs(inventory={"stick": 0}))))


class HomeBaseProgressTest(unittest.TestCase):
    """The base steps: movement for the walks, the chest entering/leaving the pack, and a
    falling inventory for stow/drop (either way pack space was freed)."""

    def test_walking_home_counts_as_movement(self) -> None:
        d = diff(gs(pos=(0.0, 64.0, 0.0)), gs(pos=(20.0, 64.0, 0.0)))
        self.assertTrue(progressed("establish_base", d))
        self.assertTrue(progressed("go_home", d))
        self.assertFalse(progressed("go_home", diff(gs(pos=(0.0, 64.0, 0.0)),
                                                    gs(pos=(1.0, 64.0, 0.0)))))

    def test_craft_chest_is_the_chest_gain(self) -> None:
        d = diff(gs(inventory={"oak_planks": 8}), gs(inventory={"chest": 1}))
        self.assertTrue(progressed("craft_chest", d))
        self.assertFalse(progressed("craft_chest",
                                    diff(gs(inventory={"oak_planks": 8}),
                                         gs(inventory={"oak_planks": 0}))))

    def test_the_iron_kit_is_its_own_gain(self) -> None:
        # run141: `craft_iron_chestplate` (iron_ingot -8, iron_chestplate +1) read as no
        # progress. A tick the verifier calls wasted is dropped from the dataset, so the
        # fine-tune never saw a state in which armour is being crafted.
        d = diff(gs(inventory={"iron_ingot": 10}),
                 gs(inventory={"iron_ingot": 2, "iron_chestplate": 1}))
        self.assertTrue(progressed("craft_iron_chestplate", d))
        self.assertTrue(progressed("craft_iron_sword",
                                   diff(gs(inventory={"iron_ingot": 2, "stick": 1}),
                                        gs(inventory={"iron_sword": 1}))))
        self.assertFalse(progressed("craft_iron_boots",
                                    diff(gs(inventory={"iron_ingot": 4}), gs(inventory={}))))

    def test_place_chest_is_the_chest_leaving_the_pack(self) -> None:
        d = diff(gs(inventory={"chest": 1}), gs(inventory={}))
        self.assertTrue(progressed("place_chest", d))

    def test_place_furnace_is_the_furnace_leaving_the_pack(self) -> None:
        d = diff(gs(inventory={"furnace": 1}), gs(inventory={}))
        self.assertTrue(progressed("place_furnace", d))

    def test_stow_and_drop_are_any_item_going_down(self) -> None:
        d = diff(gs(inventory={"tuff": 64, "granite": 32}), gs(inventory={"tuff": 0, "granite": 32}))
        self.assertTrue(progressed("stow_surplus", d))
        self.assertTrue(progressed("drop_junk", d))
        self.assertFalse(progressed("stow_surplus",
                                    diff(gs(inventory={"tuff": 64}), gs(inventory={"tuff": 64}))))

    def test_the_walk_to_the_roomy_chest_is_progress_too(self) -> None:
        # A network chest across the base is `stow_surplus` walking, `take_stored_food` walking
        # to it: the step toward the chest is progress as much as the deposit at it is -- and
        # until this a *successful* `withdraw` had no rule at all and always read as no progress.
        walked = diff(gs(pos=(0.0, 64.0, 0.0)), gs(pos=(20.0, 64.0, 0.0)))
        self.assertTrue(progressed("stow_surplus", walked))
        self.assertTrue(progressed("take_stored_food", walked))
        self.assertTrue(progressed("take_stored_food",
                                    diff(gs(inventory={}), gs(inventory={"cooked_beef": 12}))))
        self.assertFalse(progressed("stow_surplus", walked, False))
        self.assertFalse(progressed("take_stored_food", walked, False))


class WaterRescueProgressTest(unittest.TestCase):
    """The rescue counts the ground it crosses, not the vertical drift of a floating body.

    Live, run115: 281 `escape_water` walks at (-0.5,62,281) each read as progress because the body
    bobbed three blocks up and back down in the same column, so the stuck guard never withheld the
    label and the run ended on the iteration limit still treading water.
    """

    def test_a_swim_across_the_water_is_progress(self) -> None:
        d = diff(gs(pos=(-0.5, 62.4, 281.5), in_water=True, on_ground=False),
                 gs(pos=(4.5, 62.4, 281.5), in_water=True, on_ground=False))
        self.assertTrue(progressed("escape_water", d))

    def test_bobbing_in_the_same_column_is_not(self) -> None:
        d = diff(gs(pos=(-0.5, 62.4, 281.5), in_water=True, on_ground=False),
                 gs(pos=(-0.5, 59.4, 281.5), in_water=True, on_ground=False))
        self.assertFalse(progressed("escape_water", d))

    def test_footing_is_progress_whatever_the_distance(self) -> None:
        d = diff(gs(pos=(-0.5, 62.4, 281.5), in_water=True, on_ground=False),
                 gs(pos=(-0.5, 62.4, 281.5), in_water=False, on_ground=True))
        self.assertTrue(progressed("escape_water", d))


class FishFoodProgressTest(unittest.TestCase):
    """A fishing session is proved by the rod or a fish, never by the generic inventory gain.

    docs/fishing-design.md item 5: `fish_food` is not in `INVENTORY_LABELS`, because a junk-only
    session (a bowl, a bone) is not food progress and a bow-only one is equipment, not food -
    counting either would teach the head the rod worked when the reserve never grew. Pufferfish
    and tropical fish count as catches even though neither sits in `EDIBLE` (pufferfish poisons):
    a session that landed them worked.
    """

    def test_a_fish_landing_is_progress(self) -> None:
        for fish in ("cod", "salmon", "pufferfish", "tropical_fish"):
            d = diff(gs(inventory={}), gs(inventory={fish: 1}))
            self.assertTrue(progressed("fish_food", d), fish)

    def test_the_crafted_rod_is_progress(self) -> None:
        # The craft step the label owns when the pack had no rod: the tree is spent, the rod
        # lands. Sticks and string leaving with the rod landing is the whole proof.
        d = diff(gs(inventory={"stick": 4, "string": 2}),
                 gs(inventory={"stick": 1, "string": 0, "fishing_rod": 1}))
        self.assertTrue(progressed("fish_food", d))

    def test_a_junk_only_session_is_not_progress(self) -> None:
        d = diff(gs(), gs(inventory={"bowl": 1, "leather": 2}))
        self.assertFalse(progressed("fish_food", d))

    def test_a_bow_only_session_is_not_food_progress(self) -> None:
        # The treasure bow is equipment for the End reserve, not a meal: the rule must not read
        # the gain as food progress.
        d = diff(gs(), gs(inventory={"bow": 1}))
        self.assertFalse(progressed("fish_food", d))

    def test_a_spent_rod_with_no_catch_is_not_progress(self) -> None:
        # A session that lost the bobber and landed nothing proves nothing.
        d = diff(gs(inventory={"fishing_rod": 1, "cod": 0}),
                 gs(inventory={"fishing_rod": 0, "cod": 0}))
        self.assertFalse(progressed("fish_food", d))


class GoldAndNetherPrepProgressTest(unittest.TestCase):
    """Gold and the Nether-prep steps each net an item, but they were absent from the
    inventory set, so `progressed` answered False even when they worked. Live, `smelt_gold`
    finished (coal -1, gold_ingot +3) and read as no progress."""

    def test_mine_gold_is_the_raw_gold_gain(self) -> None:
        d = diff(gs(inventory={}), gs(inventory={"raw_gold": 5}))
        self.assertTrue(progressed("mine_gold", d))

    def test_smelt_gold_is_the_gold_ingot_gain(self) -> None:
        d = diff(gs(inventory={"raw_gold": 3, "coal": 1}),
                 gs(inventory={"gold_ingot": 3, "coal": 0}))
        self.assertTrue(progressed("smelt_gold", d))

    def test_craft_bow_and_arrows_are_their_own_gain(self) -> None:
        self.assertTrue(progressed("craft_bow",
                                   diff(gs(inventory={"stick": 3}),
                                        gs(inventory={"stick": 3, "bow": 1}))))
        self.assertTrue(progressed("craft_arrows",
                                   diff(gs(inventory={"flint": 1, "stick": 1}),
                                        gs(inventory={"arrow": 4}))))

    def test_craft_gold_helmet_is_the_piece_arriving(self) -> None:
        carried = diff(gs(inventory={"gold_ingot": 5}),
                       gs(inventory={"gold_ingot": 5, "golden_helmet": 1}))
        self.assertTrue(progressed("craft_gold_helmet", carried))
        # A server that auto-equips puts the helmet on the body, not in the pack.
        worn = diff(gs(inventory={"gold_ingot": 5}),
                    gs(inventory={"gold_ingot": 5},
                       armor={"helmet": {"tier": "gold", "item": "golden_helmet"}}))
        self.assertTrue(progressed("craft_gold_helmet", worn))

    def test_hunt_feather_is_the_feather_gain(self) -> None:
        self.assertTrue(progressed("hunt_feather",
                                   diff(gs(inventory={}), gs(inventory={"feather": 2}))))
        self.assertFalse(progressed("hunt_feather",
                                    diff(gs(inventory={"feather": 2}),
                                         gs(inventory={"feather": 2}))))

    def test_skeleton_hunts_are_the_arrow_gain(self) -> None:
        # A bone alone is a kill but no ammunition; the reserve step re-fires until an arrow lands.
        self.assertTrue(progressed("hunt_skeleton",
                                   diff(gs(inventory={}), gs(inventory={"arrow": 2}))))
        self.assertTrue(progressed("camp_skeleton_spawner",
                                   diff(gs(inventory={}), gs(inventory={"arrow": 1}))))
        self.assertFalse(progressed("hunt_skeleton",
                                    diff(gs(inventory={}), gs(inventory={"bone": 1}))))


class PearlHuntProgressTest(unittest.TestCase):
    """The stronghold pearl run had no rule at all, so a working hunt read as no progress: the
    kill that drops a pearl, the roam that loads fresh ground to find an enderman, the banked
    powder withdrawn, the eye assembled. A roam that reads as stuck gets dropped from the offer
    and the bot strands; an unverified tick is thrown to the offline teacher's opinion."""

    def test_hunt_enderman_is_the_pearl_the_kill_drops(self) -> None:
        self.assertTrue(progressed("hunt_enderman",
                                   diff(gs(inventory={}), gs(inventory={"ender_pearl": 1}))))
        # A hunt that moved the bot but dropped no pearl made no progress -- the pearl is the proof.
        self.assertFalse(progressed("hunt_enderman",
                                    diff(gs(pos=(0.0, 64.0, 0.0)), gs(pos=(20.0, 64.0, 0.0)))))

    def test_search_enderman_is_the_ground_it_roams(self) -> None:
        # Pure roam: nothing lands until a hunt, so movement to new ground is the proof, the same
        # rule `explore` uses -- a roam that read as no progress looked stuck and got dropped.
        self.assertTrue(progressed("search_enderman",
                                   diff(gs(pos=(0.0, 64.0, 0.0)), gs(pos=(20.0, 64.0, 0.0)))))
        # A pearl that lands while roaming counts too; standing still does not.
        self.assertTrue(progressed("search_enderman",
                                   diff(gs(inventory={}), gs(inventory={"ender_pearl": 1}))))
        self.assertFalse(progressed("search_enderman",
                                    diff(gs(pos=(0.0, 64.0, 0.0)), gs(pos=(1.0, 64.0, 0.0)))))

    def test_take_blaze_powder_is_the_powder_withdrawn(self) -> None:
        self.assertTrue(progressed("take_blaze_powder",
                                   diff(gs(inventory={}), gs(inventory={"blaze_powder": 6}))))

    def test_craft_ender_eye_is_the_eye_assembled(self) -> None:
        d = diff(gs(inventory={"ender_pearl": 1, "blaze_powder": 1}),
                 gs(inventory={"ender_eye": 1}))
        self.assertTrue(progressed("craft_ender_eye", d))


class SleepWalkProgressTest(unittest.TestCase):
    """The step onto the gate bed belongs to the sleep.

    `sleep` resolves to a `navigate` when the body is not within click range of the bed
    (`_bed_reachable`), and that walk is a metre at most. Read as no progress, three of them in
    a row would trip the stuck guard and withhold the label for 15 ticks while the night ran out
    (live, run121 it100-103: four `[BED_SLEEP_REJECTED] bot is not sleeping` at (-9.3,70,-52.5)
    against a bed at (-10,70,-51)).
    """

    def test_the_step_onto_the_bed_is_progress(self) -> None:
        d = diff(gs(pos=(-9.3, 70.0, -52.5), phase="night"),
                 gs(pos=(-9.5, 70.0, -51.5), phase="night"))
        self.assertTrue(progressed("sleep", d, ok=True))

    def test_a_sleep_that_moves_nothing_and_ends_nothing_is_not_progress(self) -> None:
        d = diff(gs(pos=(-9.5, 70.0, -51.5), phase="night"),
                 gs(pos=(-9.5, 70.0, -51.5), phase="night"))
        self.assertFalse(progressed("sleep", d, ok=False))


class FlattenHomeBaseProgressTest(unittest.TestCase):
    """Leveling the home base proves itself either way the server can answer.

    `flatten_home_base` digs stray blocks to air (`build_structure`). A dug block that drops to be
    collected shows up as a carried block going up; when the server collects nothing, a successful
    call with an empty delta is still a cleared cell. A refusal leaves the delta empty too, so it
    counts only when the call actually succeeded -- the same shape as `collect_smelted`, so the
    stuck guard can retire a cell it keeps failing to break.
    """

    def test_a_dug_block_landing_in_the_pack_is_progress(self) -> None:
        d = diff(gs(inventory={}), gs(inventory={"cobblestone": 3}))
        self.assertTrue(progressed("flatten_home_base", d))

    def test_a_cleared_cell_that_dropped_nothing_is_progress(self) -> None:
        self.assertTrue(progressed("flatten_home_base", diff(gs(), gs()), ok=True))

    def test_a_refusal_is_not_progress_however_empty_the_delta(self) -> None:
        d = diff(gs(), gs())
        self.assertEqual(d["inventory_delta"], {})
        self.assertFalse(progressed("flatten_home_base", d, ok=False))


class BedPadProgressTest(unittest.TestCase):
    """Building the bed's pad is read in the pack it spends and the blocks it frees.

    `prepare_bed_pad` both digs and places (`build_structure`): a dig either lands the block in
    the pack or leaves nothing to collect, and a fill shows as cobblestone leaving it. A refusal
    leaves the delta empty too, so it counts only when the call actually succeeded - the
    `flatten_home_base` shape.
    """

    def test_a_dig_that_lands_in_the_pack_is_progress(self) -> None:
        d = diff(gs(inventory={}), gs(inventory={"cobblestone": 2}))
        self.assertTrue(progressed("prepare_bed_pad", d))

    def test_a_fill_that_leaves_the_pack_is_progress(self) -> None:
        d = diff(gs(inventory={"cobblestone": 64}), gs(inventory={"cobblestone": 61}))
        self.assertTrue(progressed("prepare_bed_pad", d))

    def test_a_build_that_dropped_nothing_is_progress_when_it_succeeded(self) -> None:
        self.assertTrue(progressed("prepare_bed_pad", diff(gs(), gs()), ok=True))

    def test_a_refusal_is_not_progress(self) -> None:
        self.assertFalse(progressed("prepare_bed_pad", diff(gs(), gs()), ok=False))


class StandingWorldFactsTest(unittest.TestCase):
    """A block that stands there is not an event.

    `portal_lit` and `bed_placed` are proximity reads (within `RESOURCE_RADIUS`) of the *after*
    state, so at a base that already has a gate and a bed they are true on every tick: 11 755 of
    44 794 archived action ticks saw a gate and 14 775 saw a bed, against 27 `light_portal` and
    218 `place_bed` ticks. Read as events they made a refused `place_bed` progress beside the
    base bed (run156 it259-262, `pos_delta` 0.0) and would re-latch a gate the inherited world
    left burning. `portal_ignited` / `bed_placed_new` are the appearance.
    """

    def test_a_gate_that_already_burned_is_not_a_new_ignition(self) -> None:
        lit = {"nether_portal": _hit("nether_portal")}
        d = diff(gs(resources=lit), gs(resources=lit))
        self.assertTrue(d["portal_lit"])
        self.assertFalse(d["portal_ignited"])
        self.assertFalse(progressed("light_portal", d))

    def test_a_bed_already_standing_is_not_a_placement(self) -> None:
        bed = {"white_bed": _hit("white_bed")}
        d = diff(gs(resources=bed), gs(resources=bed))
        self.assertTrue(d["bed_placed"])
        self.assertFalse(d["bed_placed_new"])
        self.assertFalse(progressed("place_bed", d, ok=True))

    def test_the_new_block_is_the_event(self) -> None:
        d = diff(gs(), gs(resources={"nether_portal": _hit("nether_portal")}))
        self.assertTrue(d["portal_ignited"])
        self.assertTrue(progressed("light_portal", d))


class SleepDayTimeTest(unittest.TestCase):
    """The night *ending* is progress; ending in daylight is not.

    `phase` in the delta is the *after* read, so `phase != "night"` counts a daytime attempt as
    progress whatever happened before it - and `None != "night"` likewise for a tick without a
    clock. The three archived daytime failures all happened to also end a night, so the flaw never
    fired there; the rule still cannot tell the two apart.
    """

    def test_a_failed_daytime_sleep_is_not_progress(self) -> None:
        d = diff(gs(pos=(-9.5, 70.0, -51.5), phase="day"),
                 gs(pos=(-9.5, 70.0, -51.5), phase="day"))
        self.assertFalse(progressed("sleep", d, ok=False))

    def test_a_night_that_ended_is_progress(self) -> None:
        d = diff(gs(pos=(-9.5, 70.0, -51.5), phase="night"),
                 gs(pos=(-9.5, 70.0, -51.5), phase="day"))
        self.assertTrue(progressed("sleep", d))


class MovementReadTest(unittest.TestCase):
    """Travel is ground covered, not the vertical drift of a floating body.

    The `escape_water` rule already knew this; every other movement rule read `pos_delta`, which
    carries the up-and-down of a body in a flooded pocket (run115: 3.5 blocks a tick, 281 ticks).
    A scaffold climb is vertical only and still travel, so it stays counted.

    `explore` left this class behind in run313: the march's progress is the server's answer
    (`explore_reached`), not the body's - see `MarchProgressTest`.
    """

    def test_bobbing_in_a_flooded_pocket_is_not_an_explore(self) -> None:
        d = diff(gs(pos=(-0.5, 62.4, 281.5), in_water=True, on_ground=False),
                 gs(pos=(-0.5, 59.4, 281.5), in_water=True, on_ground=False))
        self.assertGreater(d["pos_delta"], 2)
        self.assertEqual(d["swim_delta"], 0.0)
        self.assertFalse(progressed("explore", d))

    def test_a_scaffold_climb_under_explore_is_only_walk(self) -> None:
        # run313 it124-184: forty-five `explore` ticks covered 1400 m of ground around a fortress
        # the bot never fought, and every one read `progressed` because the body moved. A climb or
        # a march under `explore` is the body's displacement, which is not the label's progress -
        # the labels that own the walk (`approach_lava`, `take_stored_food`) still read it.
        d = diff(gs(pos=(0.5, 62.0, 0.5), in_water=False, on_ground=False),
                 gs(pos=(0.5, 65.0, 0.5), in_water=False, on_ground=False))
        self.assertGreater(d["pos_delta"], 2)
        self.assertFalse(progressed("explore", d))


class MarchProgressTest(unittest.TestCase):
    """A failed march between two stances covers ground without reaching any of it.

    Live, run260 it198-203: `[EXPLORATION_ROUTE_STOPPED]` on every tick, the body bouncing
    between x=155 and x=172 with `pos_delta` ~16.6, and `expandedChunks: 0`. Reading that walk as
    progress reset the stuck guard and told the observer - which repeats the loop rule verbatim -
    it advanced the world and must not be called a loop.
    """

    @staticmethod
    def _bounce() -> dict:
        return diff(gs(pos=(172.0, 33.0, -1.5)), gs(pos=(155.0, 33.0, -1.5)))

    def test_a_route_stopped_bounce_is_not_progress(self) -> None:
        d = self._bounce()
        self.assertGreater(d["pos_delta"], 2)
        d["explore_reached"] = False
        self.assertFalse(progressed("explore", d))
        self.assertFalse(progressed("search_enderman", d))

    def test_new_ground_is_progress_even_on_a_short_leg(self) -> None:
        d = diff(gs(pos=(0.0, 64.0, 0.0)), gs(pos=(1.0, 64.0, 0.0)))
        d["explore_reached"] = True
        self.assertTrue(progressed("explore", d))
        self.assertTrue(progressed("search_enderman", d))

    def test_older_records_without_the_flag_read_the_march_or_not_at_all(self) -> None:
        # `explore` without the server's report is the walk it used to count as progress: run313
        # spent sixty of those ticks circling a fortress it never fought, `progressed` true on
        # every one, and the observer's own prompt forbade it to call that a loop. A record with
        # no exploration report now reads as no progress for `explore`; the pearl hunt keeps the
        # movement read, because its roam is the hunt and the ground is its only evidence.
        self.assertFalse(progressed("explore", self._bounce()))
        self.assertTrue(progressed("search_enderman", self._bounce()))

    def test_a_pearl_still_counts_when_the_march_reached_nothing(self) -> None:
        d = self._bounce()
        d["inventory_delta"] = {"ender_pearl": 1}
        d["explore_reached"] = False
        self.assertTrue(progressed("search_enderman", d))

    def test_the_flag_is_read_from_the_frontier_result(self) -> None:
        self.assertTrue(exploration_reached({"expandedChunks": 2, "newChunksRecorded": 2}))
        self.assertFalse(exploration_reached({"expandedChunks": 0, "newChunksRecorded": 0}))
        self.assertTrue(exploration_reached({"expandedChunks": 0,
                                             "biome": {"status": "entered"}}))
        self.assertIsNone(exploration_reached(None))
        self.assertIsNone(exploration_reached({"status": "failed"}))


class ArmorRemovalTest(unittest.TestCase):
    """Both directions of an armour change are recorded.

    A swap strips the old piece before the new one goes on, and a broken piece leaves no other
    trace; `armor_delta` holds only what was put on, so the removal was invisible to the idle
    guard.
    """

    def test_a_swap_records_both_the_piece_on_and_the_piece_off(self) -> None:
        d = diff(gs(armor={"helmet": {"item": "diamond_helmet"}}),
                 gs(armor={"helmet": {"item": "golden_helmet"}}))
        self.assertEqual(d["armor_delta"], ["golden_helmet"])
        self.assertEqual(d["armor_removed"], ["diamond_helmet"])


class ScaffoldRestockProgressTest(unittest.TestCase):
    """`gather_scaffold` is proved by the block it digs, not by any gain.

    A pearl wave short of roof blocks mines netherrack underfoot (`collect_block`), and the tick
    pays in netherrack. Reading any inventory gain as progress would let a tick that picked up
    something else reset the stuck guard on a dig that never happened.
    """

    def test_the_netherrack_landing_in_the_pack_is_progress(self) -> None:
        d = diff(gs(inventory={"cobblestone": 5}), gs(inventory={"cobblestone": 5,
                                                                  "netherrack": 32}))
        self.assertTrue(progressed("gather_scaffold", d))

    def test_another_gain_is_not_this_dig(self) -> None:
        d = diff(gs(inventory={}), gs(inventory={"cobblestone": 5}))
        self.assertFalse(progressed("gather_scaffold", d))

    def test_walking_to_the_dig_is_not_the_dig(self) -> None:
        d = diff(gs(pos=(0.5, 65.0, 0.5)), gs(pos=(8.5, 65.0, 0.5)))
        self.assertFalse(progressed("gather_scaffold", d))


class MushroomPantryProgressTest(unittest.TestCase):
    """`gather_mushrooms` is proved by the mushrooms, not by any gain.

    The pantry is stocked by a `collect_block` dig on a mushroom name, so the tick pays in red or
    brown mushrooms. Counting any inventory gain would let a tick that picked up something else
    clear the stuck guard on a walk that found nothing.
    """

    def test_a_mushroom_landing_in_the_pack_is_progress(self) -> None:
        d = diff(gs(inventory={"bowl": 1}), gs(inventory={"bowl": 1, "red_mushroom": 12}))
        self.assertTrue(progressed("gather_mushrooms", d))

    def test_another_gain_is_not_this_walk(self) -> None:
        d = diff(gs(inventory={}), gs(inventory={"cobblestone": 5}))
        self.assertFalse(progressed("gather_mushrooms", d))

    def test_walking_to_the_patch_is_not_the_pick(self) -> None:
        d = diff(gs(pos=(0.5, 65.0, 0.5)), gs(pos=(9.5, 65.0, 0.5)))
        self.assertFalse(progressed("gather_mushrooms", d))


if __name__ == "__main__":
    unittest.main()
