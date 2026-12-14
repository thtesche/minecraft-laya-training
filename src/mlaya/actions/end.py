from __future__ import annotations

from .predicates import *  # noqa: F401,F403

# --- Phase 5: the Ender Dragon fight (the step after the stronghold) ---
# Design: the Phase 5 plan. The server owns the hard combat - destroying a crystal, leading a bow
# shot, building and timing a perch, the MLG-water reflex, the blast-safety arithmetic - exactly as
# the Nether and stronghold phases leave the hard mechanics to it. This module only reads the loaded
# fight (`endFight` in perception), filters which tool the moment allows, books it on the loaded
# entity, and latches the one goal: the dragon dead. The phase stops there; the return path (egg,
# exit portal, homecoming) is a later phase (memo part2-return-path-deferred).
#
# It mirrors `stronghold.py`: `END_LABELS` the module owns, `end_candidates` the planner splices,
# `resolve_end` the main resolver tries first, and `end_complete` the goal reads.

END_LABELS = frozenset({
    "carve_pumpkin", "enter_the_end", "position_end", "gather_end_stone",
    "destroy_crystal", "shoot_dragon", "prepare_perch", "attack_perch",
})

# The clutter the full End pack sheds ahead of any gathering (run319's end stall): the stronghold
# rooms and the expedition's leftovers the fight never spends. Named because `JUNK_ITEMS` never saw
# them - a full pack of these answered `[INVENTORY_FULL]` on every dig while the loop escalated.
# The protected half is a rule, not a list: mushrooms, bowls and everything edible/healable are
# never junk (mushroom + bowl = stew, and the meal is the fight's only buffer).
END_JUNK_ITEMS = frozenset({
    "furnace", "iron_bars", "mossy_stone_bricks", "flowering_azalea", "azalea",
    FISH_ROD_ITEM, "stick",
})

# Families that are End clutter wherever the colour stands: wool once the bed is laid, logs the
# island never burns, stairs the crystal staircase does not use. The gold helmet joins only while
# diamond armour is worn (`_end_junk`), the Nether-neutral piece otherwise.
END_JUNK_SUFFIXES = ("_wool", "_log", "_stairs")

# The pack is full enough that every gather the fight offers is refused: two free slots at most
# (the same floor the general relief reads, one stack of end stone still needs a slot to land in).
END_PACK_FREE_SLOTS = 2

# The entry window's own breathing room (run321): at the frame the pack arrives full of stronghold
# and expedition clutter, and a crossing on it lands the fight with no slot left - every
# `gather_end_stone`/`drop_junk` answers `[INVENTORY_FULL]`/`[DROP_HOLE_UNAVAILABLE]` from inside.
# Four free slots or fewer counts as tight here: the window sheds first and withholds the crossing
# while the shed can still free a slot (the crossing gate reads the same predicate as the offer).
END_ENTRY_SHED_FREE = 4


def end_complete(gs: GameState) -> bool:
    """The Phase 5 goal: the dragon is dead.

    Latched from a kill receipt (`Agent._note_dragon`), the same shape as `powder_stowed`, never
    read from the fight entities going unloaded - an empty `endFight` list is "nothing loaded", not
    "all dead", so only an observed death closes the run.
    """
    return bool(getattr(gs, "dragon_slain", False))


def _end_phase_active(gs: GameState) -> bool:
    """The run owns the End fight: the end portal stands (stronghold done), the respawn is pinned
    by a bed at the stronghold, and the dragon is not yet dead.

    True in both windows the phase wears: the Overworld beside the portal (the first crossing and
    every death-respawn re-entry) and the End itself. `end_portal_active` and the `slept_at_stronghold`
    latch are the durable proofs the stronghold phase left behind; the live bed scan is not read here
    (it is False the moment the bot steps into the End), so the phase stays owned across the crossing.
    The latch closes on the bed's `respawnSet` - a daytime bed click the host records like a night
    sleep - so the pin needs no separate sleep step.
    """
    return (bool(gs.end_portal_active)
            and bool(getattr(gs, "slept_at_stronghold", False))
            and not end_complete(gs))


def _pumpkin_wearable(gs: GameState) -> bool:
    """A carved pumpkin carried but not yet worn.

    Worn as a helmet it hides the enderman gaze so a look never provokes one. Best-effort: with
    none carried the step never appears and the crossing proceeds on the server's own gaze guard.
    A successful equip spends the pumpkin out of the pack (worn armour leaves the inventory), so
    `_has` falls False and the step drops out on its own - it never loops.
    """
    return _has(gs.inventory, CARVED_PUMPKIN) and not _worn(gs, CARVED_PUMPKIN)


def _end_should_eat(gs: GameState) -> bool:
    """Below the End's health floor with food to eat: heal before booking another attack.

    The acute tick is already `_must_eat`'s (it owns the loop outright); this is the softer floor
    the fight keeps above, because there are no potions or golden apples by design and a meal is the
    only buffer the diamond kit and the MLG water do not already carry.
    """
    return (gs.health is not None and gs.health < END_HEALTH_FLOOR
            and bool(_first_edible(gs.inventory)))


def _end_gather_safe(gs: GameState) -> bool:
    """Whether mining end stone is worth the tick: not wounded below the floor.

    Mirrors `gather_scaffold`'s 'only when healthy' gate - a dig is not a fight, so it waits out a
    wound and lets the heal or the reflex own the low-health tick. The server interrupts the dig
    itself if a hostile reaches it, so no finer danger test is needed here.
    """
    return gs.health is None or gs.health >= END_HEALTH_FLOOR


def end_candidates(gs: GameState) -> list[str]:
    """The Phase 5 steps whose preconditions hold, in the order the fight walks them.

    Two faces behind one function, dispatched on the dimension, the way `stronghold_candidates` is
    Overworld-gated: in the End it is the fight; in the Overworld after the stronghold sleep it is
    the short entry/re-entry window. The planner early-returns this whole list for the End and
    splices it after the stronghold chain for the Overworld; both reach the same function here.
    """
    if _in_end(gs):
        return _end_combat_candidates(gs)
    # The window opens with the portal, not with the bed sleep: run283 stood at the frame with a
    # wooden pickaxe, no sword and no arrows while the bed chain fought the spawner box, and the
    # phase `_phase_key` named `prepare_end_dragon` had no step behind it. The crossing below keeps
    # the respawn guard, so opening the window does not let the body through unpinned.
    if not _overworld(gs) or not _end_regear_window(gs):
        return []
    return _end_entry_candidates(gs)


def _end_entry_candidates(gs: GameState) -> list[str]:
    """The Overworld entry/re-entry window: re-gear locally, then step through.

    Best-effort pumpkin, the MLG water, and - since plan prepare_end_dragon - the kit crafts that
    can run at the frame before the crossing. The window is the phase `_phase_key` calls
    `prepare_end_dragon`: the kit that came back from the Nether is rarely End-ready (run282 stood
    at the frame with a wooden pickaxe, no sword and no arrows), and without steps in this list the
    phase name would be a label with nothing behind it.

    run321 added the pack to that list: a full pack crosses into a fight where every gather is an
    `[INVENTORY_FULL]` refusal and even the shed cannot dig a drop hole, so a tight pack sheds
    `drop_junk` first and the crossing waits for the slots (never longer than the shed can bind -
    the stuck guard and the no-junk-left case both let the body through).
    """
    inv = gs.inventory
    out: list[str] = []
    # Best-effort: wear a carried carved pumpkin so the enderman gaze never provokes one.
    if _pumpkin_wearable(gs):
        out.append("carve_pumpkin")
    # The MLG water bucket is what the survival reflex pours for a fall in the End, and there is no
    # water to scoop and no iron to smelt once across - it is secured here in the Overworld window or
    # not at all. With neither a bucket nor water carried, craft one from the stronghold kit's iron
    # (the generic `craft_bucket` resolver spends three ingots at a temporary table); with only an
    # empty bucket in hand, top it up at a source. Both ride ahead of the crossing so the pour reflex
    # goes down full. Still never a hard gate, though: a pack that can reach neither iron nor a water
    # source crosses on its diamond kit rather than loop forever on an unfillable bucket (the run9
    # fill_bucket no-water-source deadlock the planner's portal chain warns of).
    if (not _has(inv, BUCKET_ITEM) and not _has(inv, WATER_BUCKET)
            and inv.get("iron_ingot", 0) >= BUCKET_IRON):
        out.append("craft_bucket")
    if _has(inv, BUCKET_ITEM) and not _has(inv, WATER_BUCKET):
        out.append("fill_bucket")
    # --- the pack sheds before the crossing (run321) ---
    # The frame is reached with a full pack of stronghold and expedition clutter; crossing on it
    # lands the fight with no slot to spare (INVENTORY_FULL x53 in run321, and by the time the End
    # noticed, neither `gather_end_stone` nor `drop_junk` could free a slot any more). So a tight
    # pack throws its junk here, ahead of the crafts that would fill the freed slots, and the
    # crossing is withheld only while the shed can still bind - the same anti-deadlock shape as the
    # regear gate: nothing droppable (or the ground refuses the toss) and the body crosses anyway.
    shed = (_end_pack_tight(gs)
            and (_droppable(gs, inv) or _end_junk(gs, inv))
            and "drop_junk" not in gs.stuck_labels)
    if shed:
        out.append("drop_junk")
    # --- the re-gear window (plan prepare_end_dragon, A0-rest) ---
    # The crafts that can run at the frame come ahead of the crossing, and the crossing is withheld
    # only while one of them can actually progress this tick. That is the anti-deadlock: when
    # nothing here can advance the kit, the body crosses on what it carries rather than loop on a
    # reserve it cannot build - run280 held the portal shut for eight escalations on an arrow chain
    # that produced a single arrow. `_end_kit_ready` is the same predicate `_phase_key` reads, so
    # the phase and the gate close at the same moment.
    regear = [] if _end_kit_ready(gs) else _end_regear_steps(gs)
    out.extend(regear)
    # The descent gate: full health, full hunger, before the crossing. Below it the wait is a
    # meal (a full belly is what regenerates the health), and the crossing is withheld only while
    # the meal can bind - a pack with nothing edible crosses on its kit rather than loop on a
    # wound it cannot heal here.
    descent = not _end_descent_ready(gs) and bool(_first_edible(gs.inventory))
    if descent:
        out.append("eat_food")
    # Step through the active portal. The cell is the `activate_portal` centre (`end_portal_cell`),
    # or the stronghold frame itself as a fallback. The respawn guard is met by the bed pinned at the
    # stronghold - `_end_phase_active`, not the wider window - so a kit that cannot be topped up here
    # still crosses, but a body that has not pinned its respawn never does; the supply gate is not,
    # and `resolve` carries `allow_low_supplies` when the arrow reserve cannot be built this far
    # from base (`_end_supplies_ready`).
    if (_end_phase_active(gs)
            and (gs.end_portal_cell is not None or gs.stronghold_frame is not None)
            and not regear and not descent and not shed):
        out.append("enter_the_end")
    return out


def _end_pack_full(gs: GameState) -> bool:
    """Two free slots or fewer: every gather the fight offers is an `[INVENTORY_FULL]` refusal."""
    return gs.slots_used >= INVENTORY_SLOTS - END_PACK_FREE_SLOTS


def _end_pack_tight(gs: GameState) -> bool:
    """Four free slots or fewer at the frame: the crossing would land the fight with no room."""
    return gs.slots_used >= INVENTORY_SLOTS - END_ENTRY_SHED_FREE


def _end_junk(gs: GameState, inv: dict[str, int]) -> list[str]:
    """The End-pack clutter this tick may throw: the named list, the families, the gold helmet.

    The offer and the resolve name this list through the one function, so an End `drop_junk` never
    goes out empty and an offer never turns into a failed tick. The rule the run319 pack set:
    mushrooms, bowls and everything edible or healable are never junk (stew ingredients, and the
    meal is the fight's only buffer), while the gold helmet sheds only while diamond armour is
    worn - the Nether-neutral piece `_GEAR_KEEP` guards everywhere else.
    """
    keep = set(EDIBLE) | {BOWL_ITEM, "red_mushroom", "brown_mushroom"}
    out = [n for n in inv
           if inv.get(n, 0) > 0 and n not in keep
           and (n in END_JUNK_ITEMS or n == "logs" or n.endswith(END_JUNK_SUFFIXES))]
    if (_has(inv, GOLD_HELMET_ITEM)
            and any(_worn(gs, f"diamond_{slot}") for slot, _ in DIAMOND_ARMOR)):
        out.append(GOLD_HELMET_ITEM)
    return out


def _end_combat_candidates(gs: GameState) -> list[str]:
    """The fight itself, in the End: heal, recover a death's drops, crystals first, then the dragon."""
    inv = gs.inventory
    out: list[str] = []
    # Heal below the floor: a meal is the only buffer, so it comes before any attack.
    if _end_should_eat(gs):
        out.append("eat_food")
    # A death in the End dropped the whole pack on the island; recover it before fighting on. The
    # shared `recover_drops` resolver (`pick_up_items recover_death_items`) carries its own gate
    # `_can_recover`, which already restricts recovery to a death in the current dimension.
    if _can_recover(gs):
        out.append("recover_drops")
    # A near-full pack sheds before any gathering (run319: 36/36 of mushrooms, bowls and junk -
    # `gather_end_stone` and every collect answered [INVENTORY_FULL] while the loop escalated
    # `destroy_crystal` onto the gather step thirty-seven times, the observer naming `drop_junk`
    # every time and the offer list never carrying it). The shed names exactly what
    # `resolve("drop_junk")` will throw - `_droppable`'s four lists, plus `_end_junk` for the End's
    # own clutter (`JUNK_ITEMS` never saw run319's furnace, iron bars, stairs, wool, logs, sticks
    # and rod) - so mushrooms, bowls and anything edible are junk nowhere in the chain (Mushroom
    # Stew stays food). The stuck guard keeps a ground that refuses the toss from owning the run,
    # the same shape the Nether wave uses.
    if (_end_pack_full(gs) and (_droppable(gs, inv) or _end_junk(gs, inv))
            and "drop_junk" not in gs.stuck_labels):
        out.append("drop_junk")
    if _crystals_loaded(gs):
        # Crystals heal the dragon, so they fall first. Keep end stone on hand for the server's
        # melee staircase to a caged crystal: it reports the shortfall before building and re-audits
        # the same layout after an interruption, so a topped-up reserve is never wasted.
        if _end_stone_short(gs) and _end_gather_safe(gs):
            out.append("gather_end_stone")
        out.append("destroy_crystal")
    elif _dragon_alive(gs):
        if _dragon_perched(gs):
            # Sitting: arrow-immune. Strike the head this window; prepare_perch rides along to
            # resume and re-verify the notch if a breath cloud or a hit interrupted it.
            out.append("attack_perch")
            out.append("prepare_perch")
        else:
            # Flying: the bow is the answer. prepare_perch rides along so the staging notch is dug
            # and verified ahead of the next landing rather than scrambled for when it begins.
            out.append("shoot_dragon")
            out.append("prepare_perch")
    else:
        # run322/323: a slain world loads nothing either - the kill receipt must close this branch
        # too, or the tick roams an arena whose entities no longer exist.
        if end_complete(gs):
            return out
        # Nothing loaded, and the dragon not slain (or the goal would have closed): walk to the
        # fountain so the towers, their crystals and the dragon load as entities to attack.
        # run322: standing on the fountain with nothing loaded must not re-offer the walk — the
        # cell is reached, so the tick roams instead and lets the fight entities load.
        at_fountain = (gs.pos is not None
                       and _dist(gs.pos, (END_FOUNTAIN_CELL[0] + 0.5, END_FOUNTAIN_CELL[1],
                                          END_FOUNTAIN_CELL[2] + 0.5)) <= 8)
        out.append("explore" if at_fountain else "position_end")
    return out


def resolve_end(label: str, gs: GameState) -> Action | None:
    """Map an End label to its MCP call, or None if its preconditions fail.

    `planner.resolve` tries this first for the End labels; a label it does not own returns None and
    falls through to the main resolver unchanged (the shared `eat_food`, `fill_bucket`,
    `recover_drops` the End candidates also offer are resolved there, not here).
    """
    inv = gs.inventory
    if label == "carve_pumpkin":
        if not _pumpkin_wearable(gs):
            return None
        return Action(label, "equip",
                      {"items": [{"item_name": CARVED_PUMPKIN, "destination": "head"}]},
                      "wear the carved pumpkin so looking at an enderman never provokes it")
    if label == "enter_the_end":
        cell = gs.end_portal_cell or gs.stronghold_frame
        if cell is None:
            return None
        x, y, z = cell
        args = {"x": int(x), "y": int(y), "z": int(z)}
        if not _end_supplies_ready(gs):
            args["allow_low_supplies"] = True
        return Action(label, "enter_end_portal", args,
                      "step into the active end portal to travel to the End")
    if label == "position_end":
        if not _in_end(gs):
            return None
        x, _, z = END_FOUNTAIN_CELL
        # The hardcoded centre height is a guess; run321's world has the column's ground at y=61
        # and 108 walks aimed at the air above it answered `[NAVIGATION_TARGET_UNSUPPORTED]`. The
        # loop reads the real height back out of that refusal (`_note_end_fountain`) and stands the
        # next walk on it; until then the cell is aimed at as before.
        y = gs.end_fountain_y if gs.end_fountain_y is not None else END_FOUNTAIN_CELL[1]
        return Action(label, "navigate",
                      {"x": x, "y": y, "z": z, "dig": True, "scaffold": True},
                      "walk to the central fountain so the fight entities load")
    if label == "gather_end_stone":
        if not _in_end(gs) or not _end_stone_short(gs):
            return None
        carried = int(inv.get(END_STONE, 0))
        # run322: collect_block caps a call at MAX_COLLECT_BLOCKS; a 64-batch was refused outright
        # (MCP -32602 Too big), so the reserve fills in server-sized batches.
        want = min(END_STONE_RESERVE - carried, COLLECT_BLOCK_MAX)
        return Action(label, "collect_block",
                      {"block_name": END_STONE, "count": want},
                      f"mine end stone for the crystal staircases ({carried}/{END_STONE_RESERVE})")
    if label == "destroy_crystal":
        if not _crystals_loaded(gs):
            return None
        entity_id = gs.end_crystals[0][0]
        return Action(label, "destroy_end_crystal",
                      {"entity_id": entity_id, "weapon": "auto", "approach": "staircase"},
                      "destroy a loaded end crystal before it can heal the dragon")
    if label == "shoot_dragon":
        if not _dragon_alive(gs) or _dragon_perched(gs) or _crystals_loaded(gs):
            return None
        return Action(label, "shoot_dragon",
                      {"entity_id": gs.dragon_id, "hitbox_margin": 0.5},
                      "fire a full-charge bow shot at the flying dragon")
    if label == "prepare_perch":
        if not _dragon_alive(gs) or _crystals_loaded(gs):
            return None
        return Action(label, "prepare_dragon_perch",
                      {"entity_id": gs.dragon_id},
                      "build a low staging notch beside the fountain for the next landing")
    if label == "attack_perch":
        if not _dragon_perched(gs) or _crystals_loaded(gs):
            return None
        return Action(label, "attack_dragon_perch",
                      {"entity_id": gs.dragon_id},
                      "strike the perched dragon's head, then withdraw before takeoff")
    return None


# Re-export the whole module namespace (public and private) so a downstream
# `from .end import *` carries every constant and helper by its original name.
__all__ = [_name for _name in list(globals()) if not _name.startswith("__")]
