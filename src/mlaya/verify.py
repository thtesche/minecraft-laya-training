from __future__ import annotations

from .perception import GameState


def diff(before: GameState, after: GameState) -> dict:
    def pos_delta() -> float | None:
        if before.pos and after.pos:
            return round(sum((a - b) ** 2 for a, b in zip(after.pos, before.pos)) ** 0.5, 2)
        return None

    def swim_delta() -> float | None:
        """Horizontal distance covered -- the x/z plane a swim or walk actually crosses.

        `pos_delta` counts vertical drift too, and a body adrift in a flooded pocket travels three
        blocks straight up and back down on the same column every tick (live run115: 281 rescue
        walks at (-0.5,62,281), `pos_delta` 3.5 each, never on ground).
        """
        if before.pos and after.pos:
            return round(((after.pos[0] - before.pos[0]) ** 2
                          + (after.pos[2] - before.pos[2]) ** 2) ** 0.5, 2)
        return None

    inv_delta: dict[str, int] = {}
    for k in set(before.inventory) | set(after.inventory):
        d = after.inventory.get(k, 0) - before.inventory.get(k, 0)
        if d:
            inv_delta[k] = d

    worn_before = {m.get("item") for m in before.armor.values() if m.get("item")}
    worn_after = {m.get("item") for m in after.armor.values() if m.get("item")}
    off_before = {before.offhand} if before.offhand else set()
    off_after = {after.offhand} if after.offhand else set()

    portal_before = before.resource_distance("nether_portal") is not None
    portal_after = after.resource_distance("nether_portal") is not None
    bed_before = before.resource_distance("white_bed") is not None
    bed_after = after.resource_distance("white_bed") is not None

    return {
        "pos_delta": pos_delta(),
        "swim_delta": swim_delta(),
        "health_delta": None if before.health is None or after.health is None
        else round(after.health - before.health, 1),
        "food_delta": None if before.food is None or after.food is None
        else round(after.food - before.food, 1),
        "inventory_delta": inv_delta,
        "armor_delta": sorted(worn_after - worn_before),
        # The other direction. A swap strips the old piece before the new one goes on, and a piece
        # that broke leaves no trace any other way; without this a tick that only removed gear
        # reads as nothing happening, and the idle/orbit guards reset on a set that does not move.
        "armor_removed": sorted(worn_before - worn_after),
        "offhand_delta": sorted(off_after - off_before),
        "offhand_removed": sorted(off_before - off_after),
        "on_ground": after.on_ground,
        "in_water": after.in_water,
        "phase": after.phase,
        # Day/night is a change of the world like any other, and `wait`/`sleep` are the steps that
        # live for it. The idle guard needs it beside the dimension flag: a lull that ends is a
        # tick where something happened.
        "phase_changed": before.phase != after.phase,
        "sleeping": after.sleeping,
        # World-block milestones the inventory cannot show: lighting touches no stack, and a
        # placed bed leaves the pack but exists as a block. The portal frame itself is judged
        # by the obsidian leaving the pack (below), because natural obsidian may already be
        # loaded and would mask the frame in a resource-presence check.
        #
        # `portal_lit`/`bed_placed` are *standing* facts -- a block of that kind within
        # `RESOURCE_RADIUS` of the bot -- so at the base they are true on every tick: 11 755 of
        # the 44 794 archived action ticks saw a gate and 14 775 saw a bed, against 27
        # `light_portal` and 218 `place_bed` ticks that were about one. The `*_new` twins are the
        # events a verifier needs: the block appeared during this tick.
        "portal_lit": portal_after,
        "portal_ignited": portal_after and not portal_before,
        "bed_placed": bed_after,
        "bed_placed_new": bed_after and not bed_before,
        # The portal crossing moves no stack and may move the body not at all: the only proof is
        # that the dimension is not the one the step started in. Kept as a boolean rather than the
        # two dimension strings so the log stays readable.
        "dimension_changed": before.dimension != after.dimension,
    }


def exploration_reached(explored: dict | None) -> bool | None:
    """Whether an `explore_frontier` result reached new ground, or None when it carried no such report.

    The server measures a march in chunks (`expandedChunks`) or in the biome it was sent to
    (`biome.status == "entered"`), not in metres walked. A route-stopped leg can carry the body
    seventeen blocks between two lava ledges and expand nothing at all (live, run260 it198-203:
    `[EXPLORATION_ROUTE_STOPPED]`, `pos_delta` 16.6, `expandedChunks` 0). `None` means the action
    resolved to something else (a `navigate` to a fortress in view), where movement is the only
    evidence there is.
    """
    if not isinstance(explored, dict) or "expandedChunks" not in explored:
        return None
    if int(explored.get("expandedChunks") or 0) > 0:
        return True
    biome = explored.get("biome")
    return bool(isinstance(biome, dict) and biome.get("status") == "entered")


def _march_progress(d: dict) -> bool:
    """Movement is exploration progress only when the server confirms the march reached ground."""
    if "explore_reached" in d:
        return bool(d["explore_reached"])
    return moved(d)


def moved(d: dict, minimum: float = 2.0) -> bool:
    """Whether the body covered ground, rather than drifting up and down in place.

    `pos_delta` counts the vertical component, and a body adrift in a flooded pocket climbs and
    sinks the same column every tick (live, run115: 281 `escape_water` walks at (-0.5, 62, 281),
    3.5 blocks each, never on ground). Reading the x/z plane settles that, but a scaffold climb is
    vertical only and still travel, so the tick's own footing keeps it: the vertical read counts
    everywhere except in water without ground. `escape_water` keeps its stricter rule below (a
    swim across the water or footing, nothing else).
    """
    if (d.get("swim_delta") or 0) > minimum:
        return True
    if (d.get("pos_delta") or 0) <= minimum:
        return False
    return not d.get("in_water") or bool(d.get("on_ground"))


# Labels whose progress shows up as a net inventory gain (a drop collected or a craft produced).
INVENTORY_LABELS = {
    "get_wood", "mine_stone", "mine_iron", "mine_coal", "craft_pickaxe", "craft_table",
    "craft_stone_pickaxe", "craft_furnace", "smelt_iron", "craft_iron_pickaxe", "craft_bed",
    # The iron kit. These were missing, so a tick that produced the item still read as no
    # progress: live run141 crafted an iron chestplate (iron_ingot -8, iron_chestplate +1) and
    # the verifier called it a wasted tick. A dropped tick is not only a wrong number in the
    # report - the dataset builder keeps progressed ticks, so the fine-tune never sees a state
    # in which armour is being crafted.
    "craft_iron_sword", "craft_iron_chestplate", "craft_iron_leggings",
    "craft_iron_boots", "craft_iron_helmet",
    "mine_diamond", "craft_diamond_pickaxe", "craft_diamond_sword",
    "craft_diamond_chestplate", "craft_diamond_leggings", "craft_diamond_boots",
    "craft_diamond_helmet", "craft_shield",
    # Gold and the Nether prep. Each nets an item the same way (raw_gold, gold_ingot, a bow, an
    # arrow, a worn gold helmet, a feather), but they were missing here so `progressed` always
    # answered False - live, `smelt_gold` finished (coal -1, gold_ingot +3) and read as no
    # progress, and `mine_gold` gained 5 raw_gold that way too.
    "mine_gold", "smelt_gold", "craft_bow", "craft_arrows", "craft_gold_helmet",
    # The barter route to pearls: the reserve dig nets raw_gold, and a barter that lands pearls
    # nets them (a barter that only spent gold nets nothing, which is the honest reading).
    "mine_gold_reserve", "barter_pearls",
    # `take_bed` collects a standing bed, so the bed lands in the pack like any other gather.
    # It was missing here, which made every one of the 154 `take_bed` ticks in the archived logs
    # read as a wasted tick - and a tick the verifier calls wasted is dropped from the corpus,
    # so the fine-tune never sees the state in which a stray bed is being fetched.
    "take_bed",
    # The crafts that had no rule at all. Live, run269 it131: `craft_pickaxe_spare` answered
    # ok with `diamond: -3, stick: -2, diamond_pickaxe: +1` and the verifier called it a wasted
    # tick - the exact step `_expedition_ready` waits for, so the tick that clears the gate's last
    # requirement reads as doing nothing. Across the archived logs 93 of 95 `craft_pickaxe_spare`,
    # 55 of 65 `craft_bowl` and 14 of 26 `craft_stew` ticks landed their item in the pack and were
    # counted as no-progress.
    "craft_pickaxe_spare", "craft_bowl", "craft_stew",
    "craft_bed_stronghold",
}


def progressed(label: str, d: dict, ok: bool = True) -> bool:
    inv_up = any(v > 0 for v in d["inventory_delta"].values())
    armor_up = bool(d.get("armor_delta"))
    offhand_up = bool(d.get("offhand_delta"))
    if label in INVENTORY_LABELS:
        # A craft normally lands in the pack; a server that auto-equips armour puts the piece
        # straight on the body, so armour_craft progress also shows as armor_delta.
        return inv_up or armor_up or offhand_up
    if label == "equip_armor":
        return armor_up  # the piece leaves the pack for a worn slot
    if label == "equip_shield":
        return "shield" in d.get("offhand_delta", [])  # the shield reaches the off-hand slot
    if label == "hunt_string":
        return d["inventory_delta"].get("string", 0) > 0
    if label == "hunt_feather":
        return d["inventory_delta"].get("feather", 0) > 0
    if label == "hunt_wool":
        return any(k.endswith("_wool") and v > 0 for k, v in d["inventory_delta"].items())
    if label == "hunt_food":
        raw = {"beef", "porkchop", "chicken", "mutton", "rabbit", "rotten_flesh"}
        return any(d["inventory_delta"].get(x, 0) > 0 for x in raw)
    if label == "fish_food":
        # Progress is the rod (the craft step the label owns when the pack had none) or a fish
        # in the pack (a catch landed) - never the generic `inv_up`: a junk-only session (bowls,
        # string, leather) is not food progress, and a bow-only one is equipment, not food, so
        # neither may teach the head otherwise. Pufferfish and tropical fish count as catches
        # even though neither sits in `EDIBLE` (pufferfish poisons): the reserve still only ever
        # reads cod and salmon, but a session that landed them worked.
        catch = {"cod", "salmon", "pufferfish", "tropical_fish"}
        return (d["inventory_delta"].get("fishing_rod", 0) > 0
                or any(d["inventory_delta"].get(x, 0) > 0 for x in catch))
    if label == "cook_food":
        cooked = {"cooked_beef", "cooked_porkchop", "cooked_chicken", "cooked_mutton",
                  "cooked_rabbit", "cooked_cod", "cooked_salmon"}
        return any(d["inventory_delta"].get(x, 0) > 0 for x in cooked)
    if label == "eat_food":
        return (d["food_delta"] or 0) > 0
    if label == "replace_tool":
        return any(k.endswith("_pickaxe") and v > 0 for k, v in d["inventory_delta"].items())
    if label in ("collect_drops", "recover_drops"):
        return inv_up
    if label == "sleep":
        # The night ending or the body asleep is the step's own proof. Since run121 the step can
        # also resolve to a walk onto the footing beside the gate bed (`_bed_reachable`), and
        # closing that last gap is the step working, not the step failing.
        #
        # `phase_changed` is required: `phase` is the *after* read, so `phase != "night"` alone
        # calls any attempt that ended in daylight progress, including one that changed nothing,
        # and `None != "night"` does the same for a tick whose clock could not be read. No
        # archived tick happened to expose it (every daytime attempt there also ended a night),
        # but the rule cannot tell "the night ended" from "it was already day".
        return (bool(d.get("phase_changed")) and d.get("phase") != "night"
                or bool(d.get("sleeping")) or moved(d, 0.5))
    # Overworld -> Nether gate. Each step's own item is the proof; the world-block steps use the
    # booleans above (lighting) or the obsidian leaving the pack (the frame).
    if label == "craft_bucket":
        return d["inventory_delta"].get("bucket", 0) > 0
    if label == "fill_bucket":
        return d["inventory_delta"].get("water_bucket", 0) > 0
    if label == "mine_obsidian":
        return d["inventory_delta"].get("obsidian", 0) > 0
    if label == "approach_lava":
        # The walk is the whole job: closing the distance to the lava is what loads the source
        # the pour step needs, so movement is the proof, not an item.
        return moved(d)
    if label == "get_flint":
        return d["inventory_delta"].get("flint", 0) > 0
    if label == "craft_flint_and_steel":
        return d["inventory_delta"].get("flint_and_steel", 0) > 0
    if label == "build_portal":
        return d["inventory_delta"].get("obsidian", 0) < 0
    if label == "light_portal":
        # The block appearing, not a portal standing near it: `portal_lit` is true on every tick
        # spent at a base whose gate already burns. Archived deltas predate `portal_ignited`, so
        # they fall back to the standing read.
        return bool(d.get("portal_ignited", d.get("portal_lit")))
    if label == "place_bed":
        # The bed appearing once `sleep` runs; the step first walks the bot onto the stance clear
        # of the gate (`place_bed` resolves a `navigate` until the feet are there), so movement is
        # progress too. A bed that merely stands within the scan radius is not a placement: five
        # archived `place_bed` ticks (run156 it259-262, `pos_delta` 0.0, body held by the reflex)
        # read as progress because the base bed was in range, and kept the stuck guard from ever
        # withholding the label.
        return bool(d.get("bed_placed_new", d.get("bed_placed"))) or moved(d)
    # The Nether expedition. A crossing is proved by the dimension it leaves behind (the walk back
    # to the arrival cell is progress until the exit portal is loaded), the helmet swap by the
    # armour slot that changed, and the haul by its own item.
    if label in ("enter_portal", "leave_nether"):
        return d.get("dimension_changed") or moved(d)
    if label in ("swap_to_gold_helmet", "swap_to_diamond_helmet"):
        return bool(d.get("armor_delta"))
    if label == "hunt_blaze":
        return d["inventory_delta"].get("blaze_rod", 0) > 0
    if label in ("hunt_skeleton", "camp_skeleton_spawner"):
        # The hunt's proof is the arrow it was sent for. A bone alone is a skeleton killed but no
        # ammunition gained, and the offer would re-fire forever if that counted.
        return d["inventory_delta"].get("arrow", 0) > 0
    if label == "craft_blaze_powder":
        return d["inventory_delta"].get("blaze_powder", 0) > 0
    if label == "stow_blaze_powder":
        # The powder leaving the pack is the proof. The walk used to count too, and that let the
        # stuck guard sit through run253 it142-151: six stow ticks, ~1,800 blocks covered, sixteen
        # powder still in the pack - every one of them read as progress.
        return d["inventory_delta"].get("blaze_powder", 0) < 0
    # The stronghold run to the eyes of ender. Each pearl action had no rule at all, so a kill that
    # dropped a pearl and a roam that loaded fresh ground both read as no progress -- the stuck
    # tracker never saw the hunt move (so a roam that was working looked stuck), and the dataset
    # threw every one of these ticks away as unverified, handing the whole pearl hunt to the offline
    # teacher's opinion (run111: all eleven teacher fills were `search_enderman` no-progress ticks).
    # `hunt_enderman` proves itself by the pearl the kill drops; `search_enderman` by the ground it
    # roams to find one, since nothing lands until a hunt - the movement rule `explore` gave up
    # (run313: walking counted as the march's progress for sixty ticks), but a pearl hunt's roam is
    # the hunt: it pays in endermen found, and the ground is the only evidence of the search.
    if label == "hunt_enderman":
        return d["inventory_delta"].get("ender_pearl", 0) > 0
    if label == "search_enderman":
        return d["inventory_delta"].get("ender_pearl", 0) > 0 or _march_progress(d)
    if label == "gather_scaffold":
        # The dig pays in the block the roof is built from, and `collect_block` digs only the name
        # it was given (`netherrack`), so a gain of anything else would mean a different call.
        return d["inventory_delta"].get("netherrack", 0) > 0
    if label == "gather_mushrooms":
        # The pantry is stocked by the mushrooms entering the pack; a dig that picked none of them
        # is a walk that found nothing, which is what the stuck guard needs to see.
        return (d["inventory_delta"].get("red_mushroom", 0) > 0
                or d["inventory_delta"].get("brown_mushroom", 0) > 0)
    if label == "take_blaze_powder":
        return d["inventory_delta"].get("blaze_powder", 0) > 0
    if label == "craft_ender_eye":
        return d["inventory_delta"].get("ender_eye", 0) > 0
    if label == "activate_end_portal":
        # The frame fills from the pack: eyes leaving it is the step working. A call the server
        # answers ok to with nothing spent is a frame it already completed or a portal already
        # open, and that is the phase goal, not a stall.
        return d["inventory_delta"].get("ender_eye", 0) < 0 or bool(d.get("portal_lit"))
    if label == "locate_stronghold":
        # The locate is a travel step: covering ground is the step working, and an estimate that
        # saved its bearing has nothing to move.
        return moved(d) or (ok and not d["inventory_delta"])
    # Home base. Walking home (or up to the surface) shows as movement; the chest shows as the
    # item entering or leaving the pack; stowing/dropping shows as any carried item going down.
    if label in ("surface_up", "establish_base", "go_home"):
        return moved(d)
    if label == "escape_water":
        # The rescue worked if the body has footing again. A swim that covers ground counts too,
        # but measured across the water rather than up it: a body bobbing in a flooded pocket moves
        # three blocks straight up and back down on the same column every tick (live run115, 281
        # walks at (-0.5,62,281)), and that vertical drift is not an escape.
        return bool(d.get("on_ground")) or (d.get("swim_delta") or 0) > 2
    if label == "craft_chest":
        return d["inventory_delta"].get("chest", 0) > 0
    if label == "place_chest":
        return d["inventory_delta"].get("chest", 0) < 0
    if label == "place_furnace":
        return d["inventory_delta"].get("furnace", 0) < 0
    if label == "stow_surplus":
        # The deposit shows as any carried item going down; the walk to the network chest that
        # still has room (the one the run79 deadlock never started, having no chest to walk to)
        # shows as movement -- the same shape as `place_bed`'s walk to its cell.
        return any(v < 0 for v in d["inventory_delta"].values()) or (ok and moved(d))
    if label == "drop_junk":
        return any(v < 0 for v in d["inventory_delta"].values())
    if label == "flatten_home_base":
        # The dug blocks either land in the pack (a carried block going up) or the server drops
        # nothing to collect; a successful call with an empty delta is still a cleared cell, while
        # a refusal leaves the delta empty too, so it counts only when the call succeeded (the
        # `collect_smelted` shape), and the stuck guard can retire a cell it keeps failing to break.
        return inv_up or (ok and not d["inventory_delta"])
    if label == "prepare_bed_pad":
        # The pad is built in the world, not in the pack: a dig lands its block in the pack or
        # leaves nothing to collect, and a fill shows as cobblestone leaving it. A refusal leaves
        # the delta empty too, so an empty one counts only when the call succeeded.
        return (inv_up or d["inventory_delta"].get("cobblestone", 0) < 0
                or (ok and not d["inventory_delta"]))
    if label == "take_stored_food":
        # The provisions reaching the pack is the step; walking to the chest of the network that
        # actually holds them is progress too, and until this a successful `withdraw` never was
        # any (`progressed` had no rule for the label at all).
        return any(v > 0 for v in d["inventory_delta"].values()) or (ok and moved(d))
    if label == "collect_smelted":
        # The drain itself is the items landing in the pack. The look before the reach-in has
        # nothing to show, and that empty delta is progress only when the call actually succeeded:
        # a *refusal* leaves the delta empty too, and reading that as progress reset the stuck
        # count on every attempt, so a step the server refused 26 times running was never dropped
        # (live, run49: `[CONTAINER_NOT_PRESENT] The loaded target block is furnace, not a
        # supported container`, offered again on every tick).
        return (any(v > 0 for v in d["inventory_delta"].values())
                or (ok and not d["inventory_delta"]))
    if label == "explore":
        # The march's own progress is the server's answer, not the body's: `explore_reached`
        # says the frontier walk opened ground, and without it a tick only moved. Counting the
        # move made every walk a progress tick - live, run313 it124-184, forty-five ticks of
        # `explore` that covered 1400 m around a fortress it never fought and banked nothing,
        # `progressed` true on thirty-seven of them, so the stuck guard reset on `ok`, the wander
        # guard saw net growth, and the observer was told by its own prompt that a tick reporting
        # `progressed=true` "advanced the world - never a loop". The junk the march vacuumed up
        # on the way (38 of those ticks carried something into the pack) is pack loot, not the
        # label's job either.
        return bool(d.get("explore_reached"))
    return False
