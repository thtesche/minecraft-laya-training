from __future__ import annotations

from .constants import *  # noqa: F401,F403


def is_hostile_hunt(action: "Action") -> bool:
    """True when a hunt fights back, so it must run in the aggressive hunt stage."""
    return action.tool == "collect_mob_drop" and action.args.get("mob_name") in HOSTILE_HUNTS


def _logs(inv: dict[str, int]) -> int:
    return sum(c for n, c in inv.items() if n == "logs" or n.endswith("_log"))


def _planks(inv: dict[str, int]) -> int:
    return sum(c for n, c in inv.items() if n.endswith("_planks"))


def _plank_units(inv: dict[str, int]) -> int:
    """Planks available once carried logs are accounted for (one log converts into four)."""
    return _planks(inv) + 4 * _logs(inv)


def _first_edible(inv: dict[str, int]) -> str | None:
    """The most nutritious carried food, so the bot eats cooked meat before bread or raw meat."""
    foods = [n for n in inv if n in EDIBLE and inv.get(n, 0) > 0]
    if not foods:
        return None
    return max(foods, key=lambda n: FOOD_SATURATION.get(n, 0.0))


def _edible_count(inv: dict[str, int]) -> int:
    return sum(c for n, c in inv.items() if n in EDIBLE)


def _pick_tier(inv: dict[str, int], tools: dict[str, str]) -> int:
    tier = tools.get("pickaxe")
    if tier:
        value = TIER.get(str(tier).lower())
        if value is not None:
            return value
    best = 0
    for n in inv:
        if n.endswith("_pickaxe"):
            best = max(best, TIER.get(n[: -len("_pickaxe")], 0))
    return best


def _has(inv: dict[str, int], name: str) -> bool:
    return inv.get(name, 0) > 0


def _can_sticks(inv: dict[str, int], logs: int, planks: int) -> bool:
    return inv.get("stick", 0) >= 2 or planks >= 2 or logs >= 1


# How many drops one food hunt asks for, and how many when the meal is urgent. `collect_mob_drop`
# has no range limit: it retargets to the next animal of that kind anywhere loaded until the
# count is met. run89 asked for six chicken with four in sight; the server walked 591 blocks in
# one 178-second action, ending 276 m out, and the hunger fell from 8 to 5 on the way. So the
# count never exceeds the animals of that kind the bot can see, and a hungry or wounded bot asks
# for two - enough to eat, short enough that `eat_food` gets the next tick.
HUNT_BATCH = 6
HUNT_HURRY = 2
ZOMBIE_FLESH_BATCH = 10
# A chicken is hunted only when no other food animal is in reach: one raw chicken per kill, and
# the server's hunger reflex never eats it (`REFLEX_AVOIDED_FOODS`, food poisoning), so a pack of
# raw chicken does not feed a bot whose loop is deferring - run89 died with six of them carried.
FOOD_MOBS_LAST = ("chicken",)


def _nearest_food_mob(gs: GameState, max_range: float | None = None) -> str | None:
    """The nearest food animal in reach, a chicken only when nothing else is (`FOOD_MOBS_LAST`)."""
    best: tuple[bool, float, str] | None = None
    for mob in FOOD_MOBS:
        d = gs.mob_nearest(mob)
        if d is None or (max_range is not None and d > max_range):
            continue
        key = (mob in FOOD_MOBS_LAST, d, mob)
        if best is None or key < best:
            best = key
    return best[2] if best else None


def _mob_count(gs: GameState, name: str) -> int:
    """How many animals of one kind the observation lists (all loaded, nearest first)."""
    return sum(count for n, _, count, _ in gs.mobs if n == name)


def _mob_in_reach(gs: GameState, name: str, max_range: float) -> int:
    """How many of this kind stand within `max_range` of the body, not merely loaded somewhere.

    The distinction is what a hunt turns on: `collect_mob_drop` has no range limit of its own and
    retargets to the next animal of the kind anywhere loaded until the count is met, so a count
    cut by the loaded area is a count the server walks off to find.
    """
    return sum(count for n, _, count, d in gs.mobs
               if n == name and d is not None and d <= max_range)


def _hunt_reach(gs: GameState, mob: str) -> float:
    """The band a hunt of this kind may work in: the food range for an animal, the melee band for
    the zombie `hunt_food` falls back to."""
    return _food_hunt_range(gs) if mob in FOOD_MOBS else ZOMBIE_HUNT_RANGE


def _hunt_count(gs: GameState, mob: str) -> int:
    """Drops one hunt asks for: the batch, or `HUNT_HURRY` when hungry or wounded, and never more
    than the animals of that kind standing within the hunt's own reach, so the server has no
    reason to walk past them.

    The reach cap used to cover `FOOD_MOBS` only, which is how a zombie hunt escaped it: run102
    it43, hunger 17, health 20, no animal within the night's 16 m, one zombie at 24 m, and the
    hunt asked for `ZOMBIE_FLESH_BATCH` = 10 rotten flesh from it. The server walked the body 614
    blocks in 181 s from zombie to zombie, swung at none, and the tick came back `[BODY_HELD]`.
    """
    hungry = gs.food is not None and gs.food < EAT_HUNGER
    hurt = gs.health is not None and gs.health < RECOVER_HEALTH
    if hungry or hurt:
        want = HUNT_HURRY
    else:
        want = HUNT_BATCH if mob in FOOD_MOBS else ZOMBIE_FLESH_BATCH
    return min(want, max(1, _mob_in_reach(gs, mob, _hunt_reach(gs, mob))))


def _food_reserve_walk_wanted(gs: GameState) -> bool:
    """Whether the hunt may walk past the day reach to fill the Nether reserve.

    Four conditions, each one a live failure: only in the lull (`_nether_idle`, so nothing on
    the chain is waiting for the bot), only while the reserve is actually short, only by day
    (the night reach is the hand's own 16 m), and only starting from the base. The last one is
    the point: live, run172 it35-168 the bot sat 93 ticks at its own lit gate while a herd of
    eight chickens, three cows and two sheep stood loaded at 105-108 m - animals present in 174
    of 174 Overworld ticks, never inside the 64 m reach. A walk that starts at home has `go_home`
    on the offer the moment the body leaves it; a walk that starts 150 m out does not, which is
    how run19b stranded in water for 76 ticks.

    Once the walk arrives, the herd is inside the ordinary day reach and the hunt resumes on the
    normal bound, so the widening is a leg toward the food, not a licence to roam.
    """
    return (_nether_idle(gs) and _provisioned(gs) < _food_goal(gs)
            and gs.phase != "night" and _at_base(gs))


def _food_hunt_range(gs: GameState) -> float:
    """How far a food hunt may walk: far in daylight, only at hand after dark.

    The far bound is the reserve walk above, not a general widening of the day reach: run19b
    tried 128 m unconditionally and paid for it in a 76-tick water stranding.
    """
    if gs.phase == "night":
        return FOOD_HUNT_RANGE_NIGHT
    return FOOD_HUNT_RANGE_RESERVE if _food_reserve_walk_wanted(gs) else FOOD_HUNT_RANGE_DAY


# The offer's own long walks, withheld while `_defenceless_at_night` holds (`candidates`). The
# recovery path already stands still in that state; the ordinary offer did not, and run95 it274
# spent a night's `explore` at 20 health and no gear walking straight into a spider and a skeleton.
# Only the walks that go looking for something are here: `go_home` is a walk back to shelter.
DEFENCELESS_WALK_LABELS = ("explore", "get_wood")


def _defenceless_at_night(gs: GameState) -> bool:
    """Night, no weapon in hand and nothing worn: every walk is a walk past the mobs.

    run90 died nine times in the Overworld after the Nether took its kit, every one of them at
    night with no tool and no armour, and most on a walk the loop chose: `recover_drops` back to
    the site a skeleton had just shot it at, or `go_home` to a base where another stood. The
    skeletons and zombies that did it burn at sunrise, so a naked bot waits for the morning
    instead (`_can_recover`, `_recovery_steps`).
    """
    return (gs.phase == "night" and not _armed(gs)
            and not any((m or {}).get("item") for m in gs.armor.values()))


def _armed(gs: GameState) -> bool:
    """Whether the bot carries a weapon a hunt can be walked up with.

    A hunt ends by killing something, and bare hands turn that walk into the run's death:
    run83 offered `hunt_food` and `hunt_wool` at hunger 20, at night, with no tool at all
    (it85), and the food hunt died at (-86,71,14) to a zombie, the day before a skeleton on
    the same kind of walk (with an iron pickaxe but no sword) had already cost the whole
    pack. The bow counts because it shoots a hunt down from distance; a pickaxe does not,
    however often it was carried when the hunt started.
    """
    for kind in ("sword", "bow"):
        tool = str(gs.tools.get(kind) or "none").lower()
        if tool != "none":
            return True
    return False


def _cannot_heal(gs: GameState) -> bool:
    """Wounded, and nothing that heals where the bot stands: no food carried, no regeneration.

    A body with no food in the pack and hunger under `REGEN_HUNGER` neither eats nor regenerates,
    so every tick of work at that health is a tick waiting for the next hit. Whenever the loop has
    the tick in that state it offers `_recovery_steps` alone. run89 began in run88's state - 8.5
    health, hunger 15, no food, in the spider cave - and the gate's `no` handed it the ordinary
    offer (`smelt_iron`, `hunt_wool`, `get_flint`) for fifteen ticks while the hunger fell to 5.
    """
    food = getattr(gs, "food", None)
    return (gs.health is not None and gs.health < RECOVER_HEALTH
            and not _first_edible(getattr(gs, "inventory", None) or {})
            and food is not None and food < REGEN_HUNGER)


def _recovery_owed(gs: GameState) -> bool:
    """`_cannot_heal`, and the survival policy idle: the defer below the band lets go.

    Below `RECOVER_HEALTH` the loop defers every hostile `yes` to the policy, which fights and
    eats - with nothing to eat it does nothing. run88 took cave-spider bites down to 8.5 health at
    it63, hunger 17, not one edible item all run, and deferred the remaining 536 ticks beside the
    spawner: health never moved, and the `hunt_food` offered on it65-76 for a chicken 44 m off was
    deferred with the rest. After `DEFER_QUIET_TICKS` quiet defers `brain.danger_matters` hands
    the tick back for `_recovery_steps`.
    """
    return _cannot_heal(gs) and getattr(gs, "defer_quiet", 0) >= DEFER_QUIET_TICKS


def _must_eat(gs: GameState) -> bool:
    """Food carried, and the body needs it now: hungry, or wounded below the band without the
    hunger to regenerate. Then `eat_food` is the tick's only step.

    Offered beside the work, the meal lost: run89 carried six raw chicken from it16, hunger 5,
    health 8.5, and Laya chose `surface_up` and then `establish_base`; the second walk met a
    drowned at night, and the chicken was still in the pack when the bot died at it21.
    """
    food = getattr(gs, "food", None)
    if food is None or not _first_edible(getattr(gs, "inventory", None) or {}):
        return False
    return food < EAT_HUNGER or (gs.health is not None and gs.health < RECOVER_HEALTH
                                 and food < REGEN_HUNGER)


def _recovery_steps(gs: GameState) -> list[str]:
    """The one step that leads toward food or safety, while `_cannot_heal` holds.

    Food first, because a meal is what heals: the hunt when an animal is in reach. Otherwise
    away from where the bot was hurt - home to the base, or up out of the cave when there is none
    - and with neither, `explore` toward new ground and new animals. No work rides along: a
    `smelt_iron` at 8.5 health beside a spawner is how the next bite finds the bot.

    A naked bot at night may chop trees, hunt if the target is in reach, or craft tools - no
    navigation, just in-place work until sunrise. If no such work is available, wait for sunrise.
    """
    if _hunt_ok(gs) and _food_target(gs) is not None:
        return ["hunt_food"]
    if _defenceless_at_night(gs):
        inv = gs.inventory
        # In-place work only: gather, hunt, craft. No navigation away from this spot.
        if gs.resources.get("logs"):
            return ["get_wood"]
        # Can we craft tools with what we have?
        planks = _planks(inv)
        logs = _logs(inv)
        tier = _pick_tier(inv, gs.tools)
        table = inv.get("crafting_table", 0)
        if (logs >= 1 or planks >= 5) and tier == 0:
            return ["craft_pickaxe"]
        if planks >= 4 and not table:
            return ["craft_table"]
        return []
    # In the Nether the way out of danger is the way home: cross back through the exit portal
    # rather than explore deeper. A death down there drops the whole diamond kit and every rod,
    # and there is no food to hunt and no base to retreat to, so a wounded bot flees with what it
    # has. run93 stood at 9.4 health, hunger 7, nine rods already in the pack and nothing edible:
    # recovery fell through to `explore`, the bot wandered the Nether ~70 ticks, and a blaze
    # burned it down at 4.2 health - the rods and the diamond kit lost with it.
    if _nether_food_walk_wanted(gs):
        # The meal is the recovery: a loaded mushroom 15 m off beats the few hundred blocks back
        # through the gate, because the Overworld the walk home ends in is the place that had
        # nothing to eat (live, run300 it172-183: no edible item anywhere, and recovery could only
        # say go home).
        return ["gather_mushrooms"]
    if _in_nether(gs):
        return ["leave_nether"]
    if gs.base is not None and not _at_base(gs):
        return ["go_home"]
    if gs.base is None and _gear_ready(gs) and gs.pos is not None and not _at_surface(gs):
        return ["surface_up"]
    return ["explore"]


def _hunt_ok(gs: GameState) -> bool:
    """Whether a hunt may be walked: armed, or bare-handed only while starvation bites.

    Unknown hunger is no licence for the unarmed walk - the exception is earned by a meter
    actually at `HUNT_STARVE`, which real states always carry, and none is worth risking a
    death for a meal that the eating reflex would not have needed anyway.
    """
    return _armed(gs) or (gs.food is not None and gs.food <= HUNT_STARVE)




def _first_cookable(inv: dict[str, int]) -> str | None:
    return next((n for n in inv if n in COOKED and inv[n] > 0), None)


def _furnace_fuel(inv: dict[str, int]) -> tuple[str, int] | None:
    """The best carried furnace fuel and how many items one unit of it smelts, or None.

    Coal and charcoal smelt eight items each and are preferred, so their use for iron smelting
    is not stolen; a lava bucket smelts a hundred and is the Nether's own source - the classic
    fuel where the trip already is, and the bucket comes back out of the fuel slot when the burn
    is done; a plank or log smelts one and a half, so a single one cooks exactly one item.
    Requiring coal alone was too strict: a bot carrying a stack of raw meat and plenty of wood
    still could not cook (live, the from-zero run: `coal` was None, so `cook_food` never fired
    and the daytime lull after the gate frame went up fell through to `explore`).
    """
    for name in ("coal", "charcoal"):
        if inv.get(name, 0) > 0:
            return name, 8
    if inv.get("lava_bucket", 0) > 0:
        return "lava_bucket", 100
    for name in inv:
        if name == "logs" or name.endswith("_log") or name.endswith("_planks"):
            return name, 1
    return None


def _smelt_fuel_allowed(gs: GameState, fuel_name: str) -> bool:
    """Whether the `smelt_gold` resolver will accept `fuel_name` right now - one rule for the
    offer and the binding.

    Outside the lull only coal and charcoal may be spent, never wood: wood is crafting material
    the chain still wants, and burning it for gold pulls the bot off the very kit that is meant
    to bank it. A lava bucket joins the allowed set wherever it stands: it is the Nether's own
    fuel, no chain step needs a bucket, and refusing it down there would leave a wave roasting
    its reserve on coal it may not carry. Inside the lull (`_nether_idle`) the kit is done and
    any fuel may be spent.

    The offer side reads the same rule through this function, because the candidate chain stops
    at the first label it offers and `resolve` runs only for the label the tick picked: an offer
    the resolver refuses is a dead tick the barter never gets (DeepSeek review of the barter
    fix, in run310's own pack - 9 ingots, 7 raw, wood alone, gear not ready - offered a smelt
    that could never resolve while the trade stood one elif behind it).
    """
    if fuel_name in ("coal", "charcoal", "lava_bucket"):
        return True
    return _nether_idle(gs)


def _white_wool(inv: dict[str, int]) -> int:
    """White wool only. A coloured fleece cannot be dyed into white, so it is not a bed leaf."""
    return inv.get("white_wool", 0)


def _bed_leaves_ready(inv: dict[str, int]) -> bool:
    """Whether the pack can actually pay for a bed: three white wool, or the twelve string the
    server's plan turns into them. Counting every colour together is what made the loop offer a
    craft the server then refused (live, run160: `gray_wool 1 + light_gray_wool 2` = "3 wool").
    """
    return _white_wool(inv) >= BED_WOOL or inv.get("string", 0) >= BED_STRING_COST


def _has_bed(inv: dict[str, int]) -> bool:
    return any(n.endswith("_bed") for n in inv)


def _crowding_hostiles(gs: GameState, except_name: str | None = None,
                       radius: float = 16.0) -> list[tuple[str, float]]:
    """Hostiles within `radius` that could actually join a fight, the target excluded.

    `NEUTRAL_HOSTILES` are not counted: a piglin or zombified piglin only turns on a player who
    provokes it, and in a fortress it is the crowd that keeps every hunt guard shut. The server
    still owns the body while a provoked one is in reach - this helper only decides whether the
    *model* should start a second fight.
    """
    return [(n, d) for n, k, _, d in gs.mobs
            if k == "hostile" and n != except_name and n not in NEUTRAL_HOSTILES
            and d is not None and d <= radius]


def _safe_spider_hunt(gs: GameState) -> bool:
    """Only farm spider string when the fight is a lone, close, healthy one.

    Hunting hostiles is the single most expensive mistake this bot has made (a
    spider run walked it into a zombie/skeleton pack and cost an iron pickaxe), so
    string farming requires: one spider within 10m, no other hostile within 16m,
    and health at least 16. Provoked-only mobs (`NEUTRAL_HOSTILES`) do not count as
    company.
    """
    spider = gs.mob_nearest("spider")
    if spider is None or spider > 10 or (gs.health or 0) < 16:
        return False
    return not _crowding_hostiles(gs, "spider", 16)


def _safe_string_hunt(gs: GameState) -> bool:
    """Whether one spider is worth walking to for a single missing string.

    `_safe_spider_hunt` guards the *bed* chain, where string comes in threes and a bad fight
    costs the kit. The Nether bow needs one string to be repairable at all, and the strict guard
    made that unreachable: with two string banked and no spider within 10 m of a clear field, the
    bow step dropped out for good (live, run32) and the run could neither fight nor finish. One
    spider is cheap next to a bow-less trip, so this widens the reach and allows a little company,
    while still refusing a mob cluster and a hurt bot.
    """
    spider = gs.mob_nearest("spider")
    if spider is None or spider > STRING_HUNT_RANGE or (gs.health or 0) < 16:
        return False
    return len(_crowding_hostiles(gs, "spider", STRING_HUNT_RANGE)) <= 2


def _zombie_pack_safe(gs: GameState) -> bool:
    """A zombie worth eating: one in range, and no other species close enough to join it."""
    nearest = gs.mob_nearest("zombie")
    if nearest is None or nearest > ZOMBIE_HUNT_RANGE:
        return False
    hostiles = _crowding_hostiles(gs, None, 16)
    return len(hostiles) <= 2 and all(n == "zombie" for n, _ in hostiles)


def _safe_zombie_hunt(gs: GameState) -> bool:
    """Zombies are the skill's overworld food bank, but only in ones and twos.

    Rotten flesh is the most reliable local food, so fall back to it only when the
    target is close, health is comfortable, and no other hostile species is in the
    neighbourhood — a pack is how a hunt turns into a death.
    """
    return _zombie_pack_safe(gs) and (gs.health or 0) >= ZOMBIE_HUNT_HEALTH


def _eating_now(gs: GameState) -> bool:
    """Whether the pack needs a meal this tick, as opposed to a reserve for a later trip.

    Rotten flesh is `EDIBLE` but never `PROVISIONS` (see the chest of 96 that read as a full
    larder), so a zombie hunt cannot move `_provisioned` toward `_food_goal`: asked for as
    banking, it is a hunt that can never end. run102 it43-45: hunger 17, health 20, nothing but a
    zombie in reach; the hunt roamed 614 blocks, came back `[BODY_HELD]`, and the two ticks that
    followed came back `[BODY_HELD]` too - the run ended at 46 iterations on `body_held`.
    """
    return gs.food is None or gs.food <= EAT_HUNGER


def _food_target(gs: GameState) -> tuple[str, str] | None:
    """The safest available food source: a passive animal in walking reach, else a zombie close
    enough to eat off right now.

    The zombie is the emergency branch, not the reserve branch: it is only taken when the pack is
    at or under the eating floor, because its flesh does not count as a provision.
    """
    mob = _nearest_food_mob(gs, _food_hunt_range(gs))
    if mob is not None:
        return mob, FOOD_MOBS[mob]
    # Starving in daylight with nothing inside the ordinary reach: drop the range cap and walk to
    # the nearest loaded food animal. The cap is a thrift rule, not a safety one - `collect_mob_drop`
    # retargets to any loaded animal regardless of distance - and below the starvation floor a far
    # walk to food is the only way off a starve. run107 lost its kit to a Nether death, then burned
    # 365 ticks ping-ponging `explore` <-> `go_home` at its base while the nearest animal (a pig at
    # 113 m) sat past the 64 m day cap: `_cannot_heal` routed every tick to `_recovery_steps`, which
    # found no food target and degenerated into the two-cell loop; hunger fell 6 -> 0, health to 1,
    # and the run starved. Held to daylight so it never reopens the old far night roam.
    if gs.food is not None and gs.food <= HUNT_STARVE and gs.phase != "night":
        mob = _nearest_food_mob(gs)
        if mob is not None:
            return mob, FOOD_MOBS[mob]
        # No animal loaded, and the meter is at the starvation floor: the zombie the run is
        # already fighting is the only food in reach. `_safe_zombie_hunt`'s health floor is the
        # thrift rule for a hunt picked at comfort; below it the alternative is not a safer hunt,
        # it is hunger damage. Live, run297 it434-437: food 1.0, health 8.0, at its own base with
        # zombie#6 engaging the body, and the offer ladder had nothing to propose but `get_wood` -
        # three ticks of gathering logs beside the one food source in reach, while the meter fell
        # to the starvation damage that killed nothing only because the reflex kept landing hits.
        if _zombie_pack_safe(gs):
            return "zombie", "rotten_flesh"
    if _safe_zombie_hunt(gs) and _eating_now(gs):
        return "zombie", "rotten_flesh"
    return None


def _tool_durability(gs: GameState, cls: str) -> tuple[float, str] | None:
    """(fraction remaining, item name) for the active tool of a class, if known."""
    meta = gs.tool_meta.get(cls) or {}
    left, mx, item = meta.get("left"), meta.get("max"), meta.get("item")
    if item and isinstance(left, (int, float)) and isinstance(mx, (int, float)) and mx > 0:
        return (left / mx, str(item))
    return None


def _pickaxe_left(gs: GameState) -> float | None:
    """Absolute uses left on the active pickaxe, when the server reports it."""
    left = (gs.tool_meta.get("pickaxe") or {}).get("left")
    return float(left) if isinstance(left, (int, float)) else None


def _pickaxe_due_for_spare(gs: GameState) -> bool:
    """True when the active pickaxe should already have a fresh same-tier backup carried.

    Two triggers: the classic "about to break" fraction, and an absolute headroom reserve so
    that a single long dig cannot exhaust the tool before the next tick can react.
    """
    d = _tool_durability(gs, "pickaxe")
    if d is None:
        return False
    if d[0] <= LOW_DURABILITY:
        return True
    left = _pickaxe_left(gs)
    return left is not None and left <= MINING_HEADROOM


def _has_spare_pickaxe(gs: GameState, inv: dict[str, int], item: str) -> bool:
    """A same-tier backup is already carried (the active tool counts as the first copy)."""
    active = (gs.tool_meta.get("pickaxe") or {}).get("item")
    return inv.get(item, 0) >= (2 if item == active else 1)


def _replacement_pickaxe(gs: GameState, inv: dict[str, int]) -> str | None:
    """The best pickaxe still craftable when the active one needs a backup.

    Never a downgrade below what the bot already wields: diamond if diamonds are banked,
    else iron, else stone (which still mines iron ore). A wooden one is pointless here
    because `craft_pickaxe` only fires when the bot has no pickaxe at all. Returns None once
    a spare of that kind is already carried, so the reserve cannot craft the same spare twice
    (the server equips a same-tier fresh tool, but a lower-tier spare leaves the worn active
    one in hand - without this guard that would loop until the materials ran out).

    A spare below the wielding tier is never built, whatever the materials: `_spare_gear`
    files it as surplus on the very next tick (it ranks below the best gear carried or held),
    so `replace_tool` crafts it and `stow_surplus` banks it forever (live, run213 it494-517: a
    diamond pickaxe at 8% durability, no diamonds, and a stone-pickaxe offer that banked itself
    every two ticks). Without the materials for a same-tier spare this returns None, and the
    escape is the diamond dig (`mine_diamond` -> `craft_pickaxe_spare`).
    """
    tier = _pick_tier(inv, gs.tools)
    if tier < STONE_PICK_TIER:
        return None
    sticks = _can_sticks(inv, _logs(inv), _planks(inv))
    table = _has(inv, "crafting_table")
    item = None
    if tier >= DIAMOND_PICK_TIER and table and inv.get("diamond", 0) >= 3 and sticks:
        item = "diamond_pickaxe"
    elif tier >= IRON_PICK_TIER and table and inv.get("iron_ingot", 0) >= 3 and sticks:
        item = "iron_pickaxe"
    elif table and inv.get("cobblestone", 0) >= 3 and sticks:
        item = "stone_pickaxe"
    if item is None or TIER.get(item[: -len("_pickaxe")], 0) < tier:
        return None
    if _has_spare_pickaxe(gs, inv, item):
        return None
    return item


def _tier_after_break(gs: GameState) -> int:
    """Best pickaxe tier still carried once the active one has broken."""
    active = (gs.tool_meta.get("pickaxe") or {}).get("item")
    counts = dict(gs.inventory)
    if active and counts.get(active, 0) > 0:
        counts[active] -= 1
    tiers = [TIER.get(name[: -len("_pickaxe")], 0)
             for name, n in counts.items() if n > 0 and name.endswith("_pickaxe")]
    return max(tiers, default=0)


def _can_mine(gs: GameState, block: str) -> bool:
    """Whether the active pickaxe may start a dig on `block`.

    Two conditions: the active tool meets the block's minimum tier, and a break *inside* the
    dig cannot leave the bot below it - the server finishes the block with the swapped-in lower
    tier, which destroys it without a drop. Stone and coal are exempt from the second check:
    they are cheap, and guarding them would deadlock the bootstrap, where a worn wooden pickaxe
    must still be allowed to gather the cobble a stone replacement needs.
    """
    need = ORE_MIN_TIER.get(block, 0)
    if _pick_tier(gs.inventory, gs.tools) < need:
        return False
    if need < STONE_PICK_TIER:
        return True
    return not _pickaxe_due_for_spare(gs) or _tier_after_break(gs) >= need


def _wood_block(gs: GameState) -> str:
    """Which wood a `get_wood` tick should break: a tree, or the wall it is standing in.

    Deep underground at the stronghold there is no tree within reach: live run282 it12-22, the
    nearest log sat 59 m up at the surface while the corridor the bot stood in held 6 181 loaded
    oak planks 20 m off, and four `get_wood` ticks answered
    `[NO_REACHABLE_MATCHING_TARGETS]` on `logs` before the loop dug its way out. The host matches
    a block name exactly (only `logs` is a family selector), so the fallback names the plank the
    scan actually found.
    """
    logs = gs.resource_distance("logs")
    planks = [h for name in STRUCTURE_PLANKS for h in (gs.resources or {}).get(name, [])]
    if not planks:
        return "logs"
    nearest = min(planks, key=lambda h: h.distance)
    # A tree still wins when it is the closer of the two: at the base the logs are a step away
    # and a village's planks are not worth the walk.
    if logs is not None and logs <= nearest.distance:
        return "logs"
    # A plank behind rock needs a pickaxe to dig to it; without one the tick would burn on a
    # wall the body cannot open, and the tree - however far - is the only wood it can get.
    if nearest.distance > PLANK_REACH and _pick_tier(gs.inventory, gs.tools) == 0:
        return "logs"
    return nearest.name


def _worn(gs: GameState, item: str) -> bool:
    """Whether `item` is currently on the armour slots (equipped armour leaves the inventory)."""
    return any((m or {}).get("item") == item for m in gs.armor.values())


def _armor_present(gs: GameState, slot: str) -> bool:
    """A diamond piece counts as done whether it is worn or still waiting in the inventory."""
    item = f"diamond_{slot}"
    return _worn(gs, item) or _has(gs.inventory, item)


def _armor_rank(item: str | None) -> int:
    """The material tier of an armour item name (`iron_chestplate` -> 3), 0 when absent."""
    if not item:
        return 0
    return TIER.get(item.split("_", 1)[0], 0)


def _armor_slot_covered(gs: GameState, slot: str) -> bool:
    """Armour on that slot at iron tier or better, worn or still carried.

    The pre-diamond kit is iron, but a diamond piece already on the slot counts too - the point
    is that the slot is protected, not which tier protects it.
    """
    for tier in ("iron", "diamond", "netherite"):
        item = f"{tier}_{slot}"
        if _worn(gs, item) or _has(gs.inventory, item):
            return True
    return False


def _armor_to_wear(gs: GameState) -> list[str]:
    """Carried armour whose slot is bare or holds a weaker piece, best tier per slot.

    The diamond set is crafted on top of the iron one, so a diamond chestplate worn while the
    iron one sits back in the pack must not be traded away: only a *better* piece is worn, and
    the iron piece it displaced is skipped rather than re-equipped on every tick.

    The helmet slot has a second owner. The gold helmet replaces the diamond one
    (`swap_to_gold_helmet`, so piglins stay neutral) and the swap leaves the diamond helmet in
    the pack; read as "a better piece is waiting", that puts it straight back on the head and the
    two steps undo each other every tick (live, run36: `equip_armor` and `swap_to_gold_helmet`
    alternating, each action succeeding, none of them progress). So the helmet is skipped while
    the gold piece owns the slot: the whole Nether trip, and at the base from the moment the bot
    is about to cross (`_nether_departure_ready`), where the gold piece now goes on before the
    crossing - otherwise the same ping-pong plays out on the Overworld side. On the way home the
    gate is no longer departure-ready (the haul holds it shut), so the diamond helmet goes back on.
    """
    inv = gs.inventory
    out: list[str] = []
    slots = [slot for slot, _ in IRON_ARMOR]
    if ((_in_nether(gs) or _nether_departure_ready(gs))
            and (inv.get(GOLD_HELMET_ITEM, 0) > 0 or _worn(gs, GOLD_HELMET_ITEM))):
        slots = [slot for slot in slots if slot != "helmet"]
    for slot in slots:
        worn = (gs.armor.get(slot) or {}).get("item")
        for tier in ("netherite", "diamond", "iron"):
            item = f"{tier}_{slot}"
            if _has(inv, item):
                if TIER.get(tier, 0) > _armor_rank(worn):
                    out.append(item)
                break
    return out


def _offhand(gs: GameState, item: str) -> bool:
    """Whether `item` currently sits in the off-hand slot (there it leaves the inventory)."""
    return gs.offhand == item


def _has_shield(gs: GameState) -> bool:
    """A shield counts as done whether it is in the off-hand or still waiting in the inventory."""
    return _offhand(gs, SHIELD_ITEM) or _has(gs.inventory, SHIELD_ITEM)


def _has_iron_sword(gs: GameState) -> bool:
    """An iron sword or better, worn (the `sword` tool slot) or still carried."""
    if TIER.get(str(gs.tools.get("sword", "")).lower(), 0) >= IRON_PICK_TIER:
        return True
    return any(_has(gs.inventory, f"{tier}_sword")
               for tier in ("iron", "diamond", "netherite"))


def _combat_ready(gs: GameState) -> bool:
    """The pre-diamond safety kit: an iron sword, a shield and - only when the run asks for it
    (`gs.want_iron_armor`, the `--iron-armor` flag) - iron armour on every slot.

    `mine_diamond` is gated on this, so the bot never dives to y<16 for diamonds unarmed again
    (live, run12: a naked dive died to a zombie and a creeper, and the dropped gear was lost to
    the despawn). The sword and shield are always required; the iron armour is opt-in, since the
    run wears diamond armour once the diamonds are mined and the iron set in between cost run246
    most of its budget.
    """
    if not _has_iron_sword(gs):
        return False
    if not _has_shield(gs):
        return False
    if not gs.want_iron_armor:
        return True
    return all(_armor_slot_covered(gs, slot) for slot, _ in IRON_ARMOR)


def _gear_ready(gs: GameState) -> bool:
    """The Nether-prerequisite gear: diamond pickaxe, diamond sword, the whole armour set
    actually worn, and the shield in the off-hand. The portal chain hangs off this, so a fresh
    run finishes the diamond tier before it ever starts banking obsidian."""
    inv = gs.inventory
    if _pick_tier(inv, gs.tools) < DIAMOND_PICK_TIER:
        return False
    if not (_has(inv, "diamond_sword") or str(gs.tools.get("sword", "")).lower() == "diamond"):
        return False
    for slot, _ in DIAMOND_ARMOR:
        if _worn(gs, f"diamond_{slot}"):
            continue
        # The helmet slot is shared with the gold piece the bot wears for piglin neutrality. Once
        # it puts the gold helmet on at the base before crossing (`swap_to_gold_helmet`), the
        # diamond helmet sits in the pack - held in reserve, not missing - so the kit still counts
        # as ready. Without this the gold swap would read as a bare slot and collapse the whole
        # departure chain the swap hangs off (gear ready -> expedition ready -> the gate itself).
        if slot == "helmet" and _worn(gs, GOLD_HELMET_ITEM) and _has(inv, "diamond_helmet"):
            continue
        return False
    return _offhand(gs, SHIELD_ITEM)


def _armor_worn_out(gs: GameState) -> bool:
    """Any worn diamond armour below durability threshold, or the shield if worn.

    A worn piece below LOW_DURABILITY (15%) counts as short and triggers replacement crafting,
    so the bot wears a full kit instead of risking one that may break out of reach.
    Shield: 336 uses max; checked only if it is actively worn (off-hand slot).
    """
    for slot, _ in DIAMOND_ARMOR:
        if not _worn(gs, f"diamond_{slot}"):
            continue
        meta = gs.armor.get(slot)
        if meta and isinstance(meta.get("left"), (int, float)) and isinstance(meta.get("max"), (int, float)):
            if meta["max"] > 0 and meta["left"] / meta["max"] < LOW_DURABILITY:
                return True
    if _offhand(gs, SHIELD_ITEM):
        meta = gs.armor.get("offhand")
        if meta and isinstance(meta.get("left"), (int, float)) and isinstance(meta.get("max"), (int, float)):
            if meta["max"] > 0 and meta["left"] / meta["max"] < LOW_DURABILITY:
                return True
    return False


def _portal_lit_scan(gs: GameState) -> bool:
    """The raw read: a lit portal block in a chunk the world currently has loaded."""
    return (gs.resource_distance(PORTAL_BLOCK) is not None
            or gs.resource_found.get(PORTAL_BLOCK, 0) > 0)


def _portal_lit(gs: GameState) -> bool:
    """A lit nether portal is standing - the frame is on and the gate is open.

    The raw `resource_found` count counts every hit in a loaded chunk, not just those inside
    `RESOURCE_RADIUS`, and that second reading is what this needs. The proximity read alone makes
    the flag a statement about where the bot is standing rather than about the world: live, run58,
    `portal_lit` came back false while the gate stood lit at `(228,64,222)` and the bot cooked at
    `(357,70,362)`. Two of the gates read this as a fact - `light_portal` is offered when it is
    false - so a bot 190 m out believed it had an unlit gate and would have set about lighting one
    that was already burning. That is run22's shape again, in a different costume.

    So the scan is only half of it: `gs.portal_lit` is the remembered half, latched the way
    `frame_complete` and `powder_stowed` are. A gate whose chunk has unloaded reads unlit, and on a
    world a previous run already lit that is not a detail - run124 started on such a world, crossed
    at it16, and by it40 sat 271 m into the Nether where the base gate read unlit again, putting the
    bucket and flint steps back on the offer. A crossing is proof the gate burns, and the scan names
    it whenever the bot stands close enough to use it.

    The latch is for a gate whose chunk is *not loaded* to confirm it - a bot 190 m out (run58) or
    deep in the Nether (run124), where the scan reads dark only because the gate is far away. At the
    base the frame plane is loaded and scanned every tick, so there the scan is the authority: a
    frame standing in front of the bot (`_frame_started_at_base`) with no `nether_portal` block in
    the whole loaded scan is a gate that is genuinely out. A previous run's ledger can latch
    `gate_lit` true onto a world whose base holds only the unlit obsidian, and trusting the latch
    there deadlocked run204 it186-220: `enter_portal` was offered (the offer reads this flag) but
    `resolve` found no portal cell and fell silently to filler (`get_wood`/`go_home`), while
    `light_portal` stayed off the offer (the whole relight chain is gated on `not _portal_lit`), so
    the dark gate could never be re-lit. `_at_base` keeps this away from the far-gate cases the latch
    is there for.
    """
    if _portal_lit_scan(gs):
        return True
    if _at_base(gs) and _frame_started_at_base(gs):
        return False
    return bool(gs.portal_lit)


def _portal_built(gs: GameState) -> bool:
    """Whether the gate structure stands at the base - the frame is up, lit or not.

    The whole daytime lull used to key on `_portal_lit`, which meant the gate had to be
    *burning* before the run would stock the Nether prep - and so it burned through the entire
    prep window while the bot worked at the base beside its open interior (live, run22: lit at
    it208, in the Nether by it245). The frame standing is the earlier, honest signal: the prep
    belongs to the window the frame is up, and only `light_portal` now waits for the expedition
    to be ready (`_expedition_ready`). A lit portal always has its frame, so this still holds for
    a gate a previous run left standing.
    """
    return _portal_lit(gs) or _frame_started_at_base(gs)


def _in_portal(gs: GameState) -> bool:
    """Whether the bot's own body occupies a lit portal block.

    The shared pathfinder treats a portal block as open, so a `navigate` goal on the far side
    routes the body straight through the gate, and the teleport fires a few seconds later - no
    step ever asked for the crossing (live, run22: the lit gate stood beside the base and the
    bot was in the Nether a few decisions after it was lit). The rescue owns the tick while the
    body is in the gate, so it steps out before the teleport.

    `gs.enter_intent` is the one crossing that *was* asked for: the loop sets it the tick it
    resolves `enter_portal` or `leave_nether` and holds it while the body is in the gate, so the
    rescue stands down for the intended trip and keeps owning every accidental one (Agent
    `_enter_intent`).
    """
    if gs.enter_intent or gs.pos is None:
        return False
    fx, fy, fz = (math.floor(v) for v in gs.pos)
    cells = {(fx, fy, fz), (fx, fy + 1, fz)}
    return any(hit.pos in cells for hit in gs.resources.get(PORTAL_BLOCK, []))


def _leave_portal_target(gs: GameState) -> tuple[float, float, float] | None:
    """A standable cell just outside the gate the bot stands in, or None.

    The home base is the natural step-out (the frame plane sits two blocks east of it), so it wins
    when it is clear of the portal; otherwise the nearest horizontal neighbour that is not itself a
    portal block - and, where the ground scan has read one, a neighbour the scan proves is
    standable. No digging: the frame around the opening must not be damaged by the rescue.

    The base is only a step-out in the dimension it is in. `base` is one field for both worlds, so
    a bot standing in the Nether's own arrival portal was sent toward the *Overworld* base's
    coordinates - which the pathfinder can never reach from there. That refusal is total and
    repeats: `[NAVIGATION_STOPPED] ... no path found, visited 101 nodes` twenty times running,
    with `leave_portal` owning the tick outright, so the expedition never started (live, run53).
    """
    if gs.pos is None:
        return None
    fx, fy, fz = (math.floor(v) for v in gs.pos)
    portal = {hit.pos for hit in gs.resources.get(PORTAL_BLOCK, [])}
    if gs.base is not None and _overworld(gs):
        bx, by, bz = gs.base
        if (bx, by + 1, bz) not in portal and (bx, by + 2, bz) not in portal:
            return (bx + 0.5, by + 1, bz + 0.5)
    # The neighbours start at *two* cells, not one. `navigate` calls the goal reached when the body
    # is within `range` of it - one block by default - so a target one cell away is satisfied by
    # standing exactly where it already stands: the call answers success in five milliseconds
    # without moving anything. Live, run54 and run55 burned 299 then 345 ticks of `leave_portal`
    # all reporting ok, the body on the same obsidian inside the gate, the run a step from the
    # iteration limit. With the target two cells out the identical call walks - measured: the body
    # went from z 34.5 to z 33.66, clear of the portal blocks, which all sit on z 34.
    offsets = ((0, -2), (0, 2), (-2, 0), (2, 0), (0, -3), (0, 3), (-3, 0), (3, 0))
    footings = _known_footings(gs)
    if footings:
        # A cell the ground scan proves the bot can stand in, outside the opening and at least two
        # cells off the body's own column. Live, run198: the bot stood on the frame's bottom
        # obsidian at y=74 inside its own Nether exit, the floor beside the frame was at y=73 and
        # two blocks south of it at y=71, and the first neighbour the blind list offered - (5,74,13)
        # - hung in the air for six hundred ticks.
        options = [c for c in footings
                   if c not in portal
                   and max(abs(c[0] - fx), abs(c[2] - fz)) >= 2
                   and abs(c[1] - fy) <= 2]
        if options:
            cx, cy, cz = min(options, key=lambda c: math.dist(c, (fx, fy, fz)))
            return (cx + 0.5, cy, cz + 0.5)
    # Nothing beside the gate was read as ground: aim at the nearest open neighbour anyway, and the
    # resolve sends it with `build: true` so the server scaffolds to the cell rather than refusing
    # a target with nothing under it.
    for dx, dz in offsets:
        if (fx + dx, fy, fz + dz) not in portal:
            return (fx + dx + 0.5, fy, fz + dz + 0.5)
    return None


# Candidate stances for the gate bed, as offsets from the base anchor in the horizontal plane,
# nearest first. `place_bed` walks the bot onto the first one whose own cell and four orthogonal
# neighbours all clear `BED_PORTAL_CLEARANCE`: the `sleep` server lays the carried bed on the flat
# footprint "beside the bot" (the bed's two cells are two of those five), so proving the whole
# 3x3-less-the-diagonals block clear is what makes the bed clear whichever way it lands. The
# anchor (0,0) is tried first so a base whose gate is already far enough is left untouched.
_BED_STANCE_OFFSETS = tuple(sorted(
    ((dx, dz) for dx in range(-4, 5) for dz in range(-4, 5)),
    key=lambda o: (max(abs(o[0]), abs(o[1])), abs(o[0]) + abs(o[1]), o[0], o[1])))


def _gate_gap(cell: tuple[int, int, int], portal: list) -> int:
    """Chebyshev distance in the horizontal plane from a cell to the nearest lit portal block.

    `portal` is the `nether_portal` hit list; an empty list (nothing lit or loaded) reads as a
    gap no stance can fail on. The vertical axis is ignored on purpose: the hazard the clearance
    guards against is a bed that respawns the bot inside the gate's own footprint, and
    `BED_PORTAL_CLEARANCE` is the plan-view margin the bed keeps from the opening.
    """
    if not portal:
        return 1 << 30
    x, _, z = cell
    return min(max(abs(x - h.pos[0]), abs(z - h.pos[2])) for h in portal)


def _bed_bad_spot(gs: GameState) -> bool:
    """A bed stands within `BED_PORTAL_CLEARANCE` of the lit gate, wherever the base is.

    Sleeping pins the respawn point to the bed's own cell, so such a bed is not a valid gate bed
    even when it sits inside the base box (`_bed_at_base`): the respawn can drop the bot into the
    portal, which teleports it to the Nether within seconds. Live: the bed sat in the opening, the
    bot respawned at the gate, and the Nether followed three seconds later. `take_bed` clears it
    and `place_bed` lays a fresh one clear of the gate. Keyed on the gate being lit - before that
    there is no portal block to be close to, so the prep bed away from the base is untouched.
    """
    portal = gs.resources.get(PORTAL_BLOCK) or []
    if not portal:
        return False
    return any(_gate_gap(hit.pos, portal) < BED_PORTAL_CLEARANCE
               for hit in gs.resources.get("white_bed") or [])


def _bed_in_opening(gs: GameState) -> bool:
    """A standing bed inside the gate frame's own 2x3 opening, lit or not.

    `_bed_bad_spot` measures against *lit* portal blocks, so before the gate burns a bed in the
    opening reads as clear: there is no portal block to be near. The cell is still the one the
    respawn would put the body in the moment the frame lights, and `clear_portal` cannot dig a bed
    out of it (the movement policy protects it), so nothing may sleep in it before the burn either.
    """
    if gs.base is None:
        return False
    opening = set(portal_interior(gs.base))
    cells = [tuple(gs.bed_pos)] if gs.bed_pos is not None else []
    cells += [hit.pos for hit in gs.resources.get("white_bed") or []]
    return any(cell in opening for cell in cells)


def _bed_needs_moving(gs: GameState) -> bool:
    """A standing bed that `take_bed` should pick up: a leftover away from the base, or one laid
    too close to the gate (`_bed_bad_spot`). Both leave a respawn point the gate bed must not be.

    The bed beside the stronghold frame is neither: it is far from the base by design and it is
    the run's new respawn point (live, run186: `take_bed` read it as a leftover, carried it home
    and un-pinned the spawn the bed phase had just set).
    """
    if _bed_at_stronghold(gs):
        return False
    return _bed_off_base(gs) or _bed_bad_spot(gs)


def _clear_of_gate(cell: tuple[int, int, int], portal: list) -> bool:
    """Whether a bed may be laid with the bot standing on `cell`.

    The `sleep` server lays the carried bed on the flat footprint beside the bot, so the cell
    the bot occupies and its four orthogonal neighbours - the two cells a bed can reach from it
    - must all keep `BED_PORTAL_CLEARANCE` from the lit gate.
    """
    x, _, z = cell
    cells = ((x, z), (x - 1, z), (x + 1, z), (x, z - 1), (x, z + 1))
    return all(_gate_gap((cx, cell[1], cz), portal) >= BED_PORTAL_CLEARANCE
               for cx, cz in cells)


def _known_footings(gs: GameState) -> set[tuple[int, int, int]]:
    """Every feet cell the ground scan proves the bot can actually stand in.

    A `view_blocks find` hit with `air` over it is a block with open space above it, so the cell
    directly on top of it is footing `navigate` accepts - except for the blocks in
    `NON_FOOTING_BLOCKS`, which the server will not stand on whatever the scan says is over them.
    The base floor is usually cobblestone the run laid itself, which the soil-only `resources`
    group never lists, so the wider rock cast in `gs.rescue_ground` is read too. An empty set means
    no ground was read at all (a fixture, or a failed scan), which callers treat as "no footing
    information", not "no footing anywhere".
    """
    cells = set()
    for pool in (gs.resources, gs.rescue_ground):
        for hits in pool.values():
            for hit in hits:
                if hit.standable and hit.name not in NON_FOOTING_BLOCKS:
                    cells.add((hit.x, hit.y + 1, hit.z))
    return cells


def _flat_ground_near(gs: GameState) -> bool:
    """Whether a bed can be laid beside the bot: two adjacent cells with open space above and
    solid ground below, within the reach the `sleep` server searches for a footprint.

    A carried bed is only a bed once the server can put it down. Live, run156 it48-55: four
    `sleep` ticks on a slope at (54,67,187) each answered `[BED_PLACEMENT_FAILED] No nearby
    supported 2-block flat ground found to place a bed`, and the ground read there held exactly
    one standable cell - the column the bot was standing on. An empty read is no information, not
    a refusal, so it is trusted the way every other footing caller trusts it.

    The pair has to be at the body's own level. The server's search is a ring of radius 4 around
    the feet, walked at heights 0, -1 and +1 only (`placement-candidates.ts`), so a flat pair
    sixteen blocks up the neighbouring columns is nowhere a bed can go. Live, run159 it46/48: the
    bot stood on a cave floor at y=55, the scan named standable grass at y=71 four cells off in
    plan, the predicate read that as a footprint and `sleep` answered `[BED_PLACEMENT_FAILED]`
    twice.
    """
    footings = _known_footings(gs)
    if not footings or gs.pos is None:
        return True
    x, y, z = math.floor(gs.pos[0]), math.floor(gs.pos[1]), math.floor(gs.pos[2])
    near = {c for c in footings
            if abs(c[1] - y) <= 1 and max(abs(c[0] - x), abs(c[2] - z)) <= BED_FOOTPRINT_REACH}
    return any((cx + dx, cy, cz + dz) in near
               for (cx, cy, cz) in near
               for dx, dz in ((1, 0), (-1, 0), (0, 1), (0, -1)))


def _bed_stance(gs: GameState) -> tuple[int, int, int] | None:
    """The feet cell the bot must stand on for `place_bed`, clear of the gate, or None.

    See `_BED_STANCE_OFFSETS`. The bot's *own* cell is tried first, because it needs no walk at
    all. Asking the bot to step into a different legal neighbour is not safe to do: `navigate`
    settles inside its arrival tolerance, so a bot already close enough to a neighbouring stance
    reports arrival without ever crossing that cell's boundary (live, run29: the lit gate put the
    stance at `(225,64,222)`, the bot stood on the equally legal `(225,64,221)`, and 17 identical
    `navigate` ticks left the carried bed unlaid and the run unable to finish). The clearance test
    is the same either way (`_clear_of_gate`), so a bed laid from the cell the bot already holds is
    exactly as clear of the gate as one laid after a walk.

    Otherwise the stance is a cell the ground scan says is *standable*, nearest-first from the base
    anchor, which leaves a base whose gate is already far enough untouched. Clearance alone is not
    enough: the offset grid walks onto the base anchor's level whatever the ground there is, and
    live run120 the nearest clear cell, `(-11,70,-52)`, sat over a dug-out column whose floor was
    at y=69 - the walk to it is refused `[NAVIGATION_TARGET_UNSUPPORTED] ... the ground in that
    column is at y=69`, and a step that cannot arrive is a step that never lays the bed. Where no
    ground was read at all, the grid is the only information there is, so it is used as before.
    None with no base, or when no cell within the base box is both clear and standable -
    `place_bed` then stands down rather than lay the bed against the gate.
    """
    if gs.base is None:
        return None
    bx, by, bz = gs.base
    portal = gs.resources.get(PORTAL_BLOCK) or []
    if gs.pos is not None:
        cell = (math.floor(gs.pos[0]), math.floor(gs.pos[1]), math.floor(gs.pos[2]))
        # Inside the base box only: the bot must stay where `_at_base` holds and the bed must land
        # within that box (`_bed_off_base` would otherwise take the fresh bed straight back up).
        if (abs(cell[0] - bx) <= BASE_RADIUS and abs(cell[2] - bz) <= BASE_RADIUS
                and abs(cell[1] - (by + 1)) <= BASE_RADIUS + 1
                and _clear_of_gate(cell, portal)):
            return cell
    footings = _known_footings(gs)
    if footings:
        candidates = [c for c in footings
                      if abs(c[0] - bx) <= BASE_RADIUS and abs(c[2] - bz) <= BASE_RADIUS
                      and abs(c[1] - (by + 1)) <= BASE_RADIUS + 1
                      and _clear_of_gate(c, portal)]
        if candidates:
            return min(candidates, key=lambda c: (max(abs(c[0] - bx), abs(c[2] - bz)),
                                                  abs(c[1] - (by + 1)),
                                                  abs(c[0] - bx) + abs(c[2] - bz), c[0], c[2]))
    for dx, dz in _BED_STANCE_OFFSETS:
        cell = (bx + dx, by + 1, bz + dz)
        if _clear_of_gate(cell, portal):
            return cell
    return None


def _at_stance(gs: GameState, cell: tuple[int, int, int]) -> bool:
    """Whether the bot's feet occupy the stance cell, so `sleep` lays the bed exactly there."""
    if gs.pos is None:
        return False
    return (math.floor(gs.pos[0]), math.floor(gs.pos[1]),
            math.floor(gs.pos[2])) == cell


def _bed_placed(gs: GameState) -> bool:
    """A bed block stands nearby - the bed the run places next to the portal."""
    return gs.resource_distance("white_bed") is not None


def _bed_off_base(gs: GameState) -> bool:
    """A bed stands nearby, but not at the base.

    The base bed belongs beside the gate frame, so a bed lying anywhere else is a leftover - the
    respawn bed of an earlier base, or of an earlier run in the same world, that the new base did
    not bring along. Live, run18: the run17 bed sat at y=55 inside the shaft the surface base dug
    for gold, and every `collect_block` stumbled on its half-block top (feet 55.56, no settled
    arrival) while `mine_gold` re-dug the same shaft. `take_bed` picks it up and `place_bed` lays
    it at the base again.

    The box is the one `_at_base` allows the bot itself, so a bed `place_bed` laid where the bot
    stood reads as at the base; a tighter box would make place and take trade the bed every tick.
    The shaft bed is clear of it (live, run18: base y=64, bed y=55, ten below the feet level).
    """
    if gs.base is None:
        return False
    hits = gs.resources.get("white_bed") or []
    if not hits:
        return False
    bx, by, bz = gs.base
    return not any(abs(hit.pos[0] - (bx + 0.5)) <= BASE_RADIUS
                   and abs(hit.pos[1] - (by + 1)) <= BASE_RADIUS + 1
                   and abs(hit.pos[2] - (bz + 0.5)) <= BASE_RADIUS
                   for hit in hits)


def _bed_at_base(gs: GameState) -> bool:
    """A bed stands at the base - the gate bed `place_bed` lays beside the gate frame.

    The one clause the completion gate, `sleep` and `place_bed` all key off: a bed merely
    *loaded* is not it (`_bed_placed`), because the leftover in the base's own shaft would send
    the server to that bed and pin the respawn point off the gate again (live, run19b it25). A
    bed inside the base box but too close to the gate is not it either (`_bed_bad_spot`): it
    would respawn the bot into the portal, so the run takes it up and lays it clear.

    The remembered cell counts when the scan cannot see it: `view_blocks find` reads loaded
    chunks only, so a bot that wandered off base reads no bed at all and would lay a second one
    (live, run121 it80, 280 m from the anchor). `_adopt_bed` forgets the cell the moment the bot
    is back at the base and the scan finds no bed there, so a taken-up or broken bed cannot keep
    this true.

    Before the run has a base there is no base to be *at*: a bed the scan loads then is an
    earlier run's leftover, not the milestone (live, run228 it0-4: the run227 bed 28 m from the
    spawn read as `bed_at_base` until `establish_base` anchored the box and the flag flipped).
    """
    if gs.base is None:
        return False
    if gs.bed_pos is not None and _in_base_box(gs, gs.bed_pos):
        return True
    return _bed_placed(gs) and not _bed_off_base(gs) and not _bed_bad_spot(gs)


def _bed_item_from_wool(inv: dict[str, int]) -> str | None:
    """The bed item name for the colour of which at least BED_WOOL wool is carried.

    Any colour serves: the stronghold bed does not have to be white. The first matching colour
    wins, so a mixed pack picks one and crafts it.
    """
    for color in ("white", "red", "blue", "green", "yellow", "magenta", "light_blue",
                  "orange", "pink", "gray", "light_gray", "cyan", "lime", "purple",
                  "brown", "black"):
        if inv.get(f"{color}_wool", 0) >= BED_WOOL:
            return f"{color}_bed"
    return None


def _bed_item_to_craft(inv: dict[str, int]) -> str | None:
    """The bed the pack can craft right now, or None.

    A coloured bed when three wool of one colour are carried; otherwise a white bed when the
    twelve string the server's plan weaves into three white wool are. This mirrors the base
    `craft_bed`, whose `_bed_leaves_ready` gate already counts string - the stronghold craft used
    to take wool only, so a pack holding enough string (but no wool) offered `hunt_wool` from the
    candidate side yet had the hunt refused on the resolve side (string made `_bed_leaves_ready`
    true), and the two sides deadlocked into an escalation loop (live, run208 it162: 24 string, a
    sheep 90 m off, no wool).
    """
    wool_bed = _bed_item_from_wool(inv)
    if wool_bed is not None:
        return wool_bed
    if inv.get("string", 0) >= BED_STRING_COST:
        return "white_bed"
    return None


def _bed_materials_ready(gs: GameState) -> bool:
    """Bed leaves (three wool of one colour, or twelve string) and enough wood (one log or three
    planks) to craft a bed.

    This is the gate the stronghold phase adds ahead of `locate_stronghold`: no bed materials,
    no trek, because a run that cannot set a new spawn at the stronghold cannot finish there.
    """
    inv = gs.inventory
    return _bed_item_to_craft(inv) is not None and (_logs(inv) >= 1 or _planks(inv) >= 3)


def _bed_at_stronghold(gs: GameState) -> bool:
    """Whether a bed of any colour stands within reach of the stronghold frame.

    Keyed on the remembered frame cell: once the bot has stood at the frame it knows where
    "beside the stronghold" is, and any bed within STRONGHOLD_BED_REACH blocks counts. The reach
    is wider than the bedside cells because the bed the run pins its respawn on may have been dug
    out of the rock a pocket away from the nest (`_bed_pocket_cell`), and a bed that far out is
    still the stronghold's, not a cave leftover.
    """
    if gs.stronghold_frame is None:
        return False
    fx, fy, fz = gs.stronghold_frame
    for hits in gs.resources.values():
        for h in hits:
            if h.name.endswith("_bed"):
                if (abs(h.x - fx) <= STRONGHOLD_BED_REACH
                        and abs(h.z - fz) <= STRONGHOLD_BED_REACH
                        and abs(h.y - fy) <= STRONGHOLD_BED_NEAR_Y):
                    return True
    return False


def _stronghold_bed_hit(gs: GameState):
    """The bed the stronghold sleep would use: the nearest one within reach of the frame."""
    frame = gs.stronghold_frame
    if frame is None:
        return None
    fx, fy, fz = frame
    beds = []
    for key, hits in gs.resources.items():
        for h in hits:
            if not hasattr(h, "pos"):
                continue
            name = getattr(h, "name", None)
            if not isinstance(name, str):
                name = key
            if not (isinstance(name, str) and name.endswith("_bed")):
                continue
            if (abs(h.x - fx) <= STRONGHOLD_BED_REACH
                    and abs(h.z - fz) <= STRONGHOLD_BED_REACH
                    and abs(h.y - fy) <= STRONGHOLD_BED_NEAR_Y):
                beds.append(h)
    if not beds:
        return None
    if gs.pos is None:
        return beds[0]
    x, y, z = gs.pos
    return min(beds, key=lambda h: (h.x - x) ** 2 + (h.y - y) ** 2 + (h.z - z) ** 2)


def _stronghold_bed_cell(gs: GameState) -> tuple[int, int, int] | None:
    """The cell of that bed, as the sleep's exclusion box is measured from it."""
    hit = _stronghold_bed_hit(gs)
    return hit.pos if hit is not None else None


def _bed_sleep_safe(gs: GameState) -> bool:
    """Whether the bed beside the frame can actually be slept in.

    The silverfish spawner stands on the frame ring itself, so the bed laid at the frame sits in
    its exclusion box (live, run280: bed (2093,-9,717), spawner (2091,-10,722), nearest silverfish
    8.0 blocks away -> every night tick refused, the respawn never pinned, the portal never
    entered). When that is the case the bed has to move, not the sleep be retried.
    """
    cell = _stronghold_bed_cell(gs)
    if cell is None:
        return _sleep_safe(gs)
    return _sleep_box_clear(gs, cell)


def _bed_wool_owed(gs: GameState, inv: dict[str, int]) -> str | None:
    """The wool colour the stronghold respawn bed still owes, kept back from the clutter shed.

    A base bed sets `gs.bed_pos`, which makes `_pack_clutter` read every wool as clutter - but on
    the trek to the stronghold frame that base bed is the old spawn being left behind, and the
    carried wool buys the new spawn laid beside the frame. The window is the whole march, both legs:
    the pre-fill walk out to fill the frame (`stronghold_frame` confirmed, portal not yet lit) and
    the post-activation walk back to lay the bed, until a bed stands beside the frame
    (`_bed_at_stronghold`). It keys on the saved frame cell, not `_striding_to_stronghold` itself,
    because that march predicate lives in `stronghold`, imported after this module. Live, run208
    it129: a base bed dropped the 4 white + 1 brown the stronghold craft needed, and with the wool
    gone the bed phase deadlocked (a sheep 90 m off, `hunt_wool` offered but refused on resolve
    because the pack still held string). Only the paying colour is kept, and only while no bed is
    carried yet; other colours and any surplus still shed.
    """
    if _has_bed(inv) or gs.stronghold_frame is None or _bed_at_stronghold(gs):
        return None
    bed_item = _bed_item_from_wool(inv)
    if bed_item is None:
        return None          # the pack pays the bed in string; no wool stack to protect
    return bed_item[: -len("_bed")] + "_wool"


def _bed_pocket_cell(gs: GameState) -> tuple[int, int, int] | None:
    """A cell dug out of the rock, straight away from the nest, for the respawn bed.

    The direction is the axis on which frame and nearest hostile differ most, so the pocket opens
    on the far side of the frame from the spawner: twelve blocks out puts the bed seventeen blocks
    from a nest sitting on the frame ring, past the eight-block box, and still a short walk from
    the portal the respawn has to be within. The navigate digs it - the frame room is closed rock,
    so no scan can call the pocket standable before it is cut.

    With no hostile recorded the anchor is the body itself: an empty `hostile_cells` is an
    *unknown* nest (the scan may simply not have loaded the cage yet, run320), not a clear one, so
    the pocket digs away from where the bot stands instead of trusting its cell.
    """
    if gs.stronghold_frame is None:
        return None
    fx, fy, fz = gs.stronghold_frame
    if gs.hostile_cells:
        nest = min(gs.hostile_cells, key=lambda c: abs(c[0] - fx) + abs(c[2] - fz))
    elif gs.pos is not None:
        nest = (gs.pos[0], gs.pos[1], gs.pos[2])
    else:
        return None
    dx, dz = fx - nest[0], fz - nest[2]
    if abs(dx) >= abs(dz):
        return (fx + (1 if dx >= 0 else -1) * STRONGHOLD_BED_POCKET, fy, fz)
    return (fx, fy, fz + (1 if dz >= 0 else -1) * STRONGHOLD_BED_POCKET)


def _at_bed(gs: GameState, cell: tuple[int, int, int]) -> bool:
    """Whether the body stands within click reach of a bed at `cell`."""
    return gs.pos is not None and _click_gap(gs.pos, [cell]) <= BED_SLEEP_CLICK ** 2


def _spawner_hits(gs: GameState) -> list:
    """Every spawner block the scan lists, nearest first (the Overworld chain group reads them)."""
    return list(gs.resources.get("spawner") or [])


def _spawner_listed(gs: GameState) -> bool:
    """Whether the scan lists a spawner block anywhere in reach: the cage a camp or a bed has to
    keep clear of, read statically rather than waited for its population to load."""
    return bool(_spawner_hits(gs))


def _spawner_clear(gs: GameState, cell: tuple[int, int, int]) -> bool:
    """Whether no listed spawner sits within `STRONGHOLD_SPAWNER_CLEAR` of a bed at `cell`.

    The static complement to `_sleep_box_clear`: the box is measured from *loaded* hostiles, which
    a cage that has not spawned yet (or whose mobs the scan dropped) never contributes.
    """
    cx, cy, cz = cell
    return all((h.x - cx) ** 2 + (h.y - cy) ** 2 + (h.z - cz) ** 2
               > STRONGHOLD_SPAWNER_CLEAR ** 2 for h in _spawner_hits(gs))


def _bed_floor_cells(gs: GameState, fx: int, fy: int, fz: int) -> list[tuple[int, int, int]]:
    """Standable floor cells the scans read within `STRONGHOLD_BED_NEAR` of the frame.

    run320: the stance only ever offered the bot's own cell and four guessed ring cells, while the
    stronghold's end-stone floor sat listed and unread. Ground whitelist only - the spawner and
    ore keys in the same pool are not footing to lay a bed on.
    """
    cells: set[tuple[int, int, int]] = set()
    for pool in (gs.resources, gs.rescue_ground):
        for query in (*RESCUE_GROUND_NAMES, *STRONGHOLD_GROUND_NAMES):
            for h in pool.get(query) or []:
                if (abs(h.x - fx) <= STRONGHOLD_BED_NEAR
                        and abs(h.z - fz) <= STRONGHOLD_BED_NEAR
                        and abs(h.y - fy) <= 2):
                    cells.add((h.x, h.y, h.z))
    return sorted(cells)


def _bed_stronghold_stance(gs: GameState) -> tuple[int, int, int] | None:
    """A clear cell beside the stronghold frame where a bed may be laid and slept in.

    Every scanned standable cell within `STRONGHOLD_BED_NEAR` of the frame is a candidate, plus
    the bot's own cell only when the scan proves ground under it, filtered by the loaded-hostile
    box *and* the static spawner radius, then ordered by frame distance with the far side of the
    cage first. An empty `hostile_cells` with no spawner listed is an unknown nest, not a clear
    one (run320): the pocket dug away from the body is preferred over the bot's own cell. When
    every candidate is in a box, the pocket is the spot. Returns None when nothing is known
    standable and no anchor exists to dig away from.
    """
    if gs.stronghold_frame is None or gs.pos is None:
        return None
    fx, fy, fz = gs.stronghold_frame
    cell = (math.floor(gs.pos[0]), math.floor(gs.pos[1]), math.floor(gs.pos[2]))
    if not gs.hostile_cells and not _spawner_listed(gs):
        pocket = _bed_pocket_cell(gs)
        if pocket is not None:
            return pocket
    near = _bed_floor_cells(gs, fx, fy, fz)
    if _standable_at(gs, cell):
        near.append(cell)
    for dx, dz in ((0, 1), (0, -1), (1, 0), (-1, 0)):
        cand = (fx + dx, fy, fz + dz)
        if _standable_at(gs, cand) and cand not in near:
            near.append(cand)
    clear = [c for c in near if _sleep_box_clear(gs, c) and _spawner_clear(gs, c)]
    if clear:
        return min(clear, key=lambda c: ((c[0] - fx) ** 2 + (c[2] - fz) ** 2,
                                         -max(((h.x - c[0]) ** 2 + (h.z - c[2]) ** 2
                                               for h in _spawner_hits(gs)), default=0),
                                         c))
    return _bed_pocket_cell(gs)


def _standable_at(gs: GameState, cell: tuple[int, int, int]) -> bool:
    """Whether the scan lists a standable block at `cell`."""
    cx, cy, cz = cell
    for hits in gs.resources.values():
        for h in hits:
            if h.x == cx and h.y == cy and h.z == cz:
                return True
    return False


def _nether_idle(gs: GameState) -> bool:
    """The daytime lull once the gate frame stands: the kit is done, the frame is up and only
    the prep (bow, gold helmet, deep food and cobble) and the gate bed are left. The extra
    Nether-prep work (deepening the food reserve, cooking on any fuel, holding at the base) is
    scoped to this window; before it the bot is busy with the chain and must not be pulled off
    it. It keys on the frame (`_portal_built`), not on the lit gate: the gate is only lit when
    the expedition is ready (`_expedition_ready`), so the prep is precisely the work that runs
    *before* the portal burns rather than beside the open interior."""
    return _gear_ready(gs) and _portal_built(gs)


def _food_goal(gs: GameState) -> int:
    """How many edible items to keep banked: the ordinary floor, or the deeper Nether target
    stocked during the lull so the next trip starts with a full supply."""
    return NETHER_FOOD_RESERVE if _nether_idle(gs) else FOOD_RESERVE


def _food_source_in_reach(gs: GameState) -> bool:
    """Whether food the daylight hunt could actually walk to is present: a passive animal within
    the daylight reach, or a zombie within melee reach for its rotten flesh.

    Distance-bounded, unlike the Nether prep steps' "is it loaded anywhere?" test, because a hunt
    must *close the distance* while a mine can tunnel to a merely loaded deposit: keying the
    completion gate off a mob anywhere could hold the run open with nothing it can do (the lull
    then offers only `wait`, and the run stalls). The *daylight* range is used regardless of the
    current phase, so the gate does not read the shorter night range as "no source ever": the run
    sleeps the night and hunts by day, and that `sleep` is what keeps the gate from idling.

    Testing the loaded area instead, to stop the gate flipping when the bot stands in a tunnel,
    was tried live (run19b) and reverted: a gate no hunt within reach can satisfy pushed the run
    into the far hunt below, which is the far worse failure.

    The zombie branch has to carry the same condition the hunt itself does. Rotten flesh is
    `EDIBLE` but never `PROVISIONS`, so a zombie only feeds the reserve when the pack is at the
    eating floor (`_food_target`'s emergency branch); counted unconditionally it made the source
    look reachable while nothing on the offer could take it. Live, run126 it49-100: fifty-two
    `wait` ticks at the base, the reserve short of 64, one zombie at 20.3 m and no animal inside
    the daylight reach - the gate held the expedition on a hunt that was never offered.
    """
    reach = FOOD_HUNT_RANGE_RESERVE if _food_reserve_walk_wanted(gs) else FOOD_HUNT_RANGE_DAY
    return (_nearest_food_mob(gs, reach) is not None
            or (_eating_now(gs)
                and (gs.mob_nearest("zombie") or float("inf")) <= ZOMBIE_HUNT_RANGE))


def _provision_count(counts: dict[str, int]) -> int:
    """How many of these items can actually feed a trip, as opposed to merely be eaten."""
    return sum(c for n, c in counts.items() if n in PROVISIONS)


def _total_edible(gs: GameState) -> int:
    """Every edible item the bot can lay hands on: the pack plus what the chest last held.

    This is the number that decides whether a hunt is worth walking for, and it was the pack
    alone. The bot stood at its own base with a chest full of food and hunted anyway, because
    `_edible_count(inventory)` cannot see across the room from the pack into the chest.

    The two must not be folded into one. What stops a hunt is the total; what has to come along
    into the Nether is the pack, and the chest is at the base - so `_food_reserve_met` counts the
    larder whole (this number) while `_nether_food_secured` reads the pack, and `take_stored_food`
    is what moves the bank into the pack before a crossing.
    """
    return _edible_count(gs.inventory) + sum(gs.banked.values())


def _provisioned(gs: GameState) -> int:
    """Provisions carried plus banked: the count that answers "is a hunt still worth walking?".

    Carried and banked are one number here, because a hunt can serve either - what goes into the
    pack is decided afterwards, by `take_stored_food`. What is *not* one number is the two kinds
    of food. The chest at the base held 96 rotten flesh and nothing else, and counting it as a
    reserve withheld the hunt that fetches the right sort - a crossing stocked with emergency
    food is worse than the hunting it replaced.
    """
    return _provision_count(gs.inventory) + _provision_count(gs.banked)


def _banked_provisions(gs: GameState) -> dict[str, int]:
    """What the chest holds that counts as trip provisions - never the junk banked beside them.

    Rotten flesh can be eaten but cannot be banked as food (see `_provisioned` for the same
    split). run77's successor ran on this hole: `stow_surplus` deposited 21 rotten flesh into
    the chest, `take_stored_food` withdrew that very stack again, and for ~400 iterations pack
    and chest shed the pile back and forth while the Nether trip it was offered for waited. A
    bank that holds only junk is an empty larder, and provisions that do not exist are not
    fetchable.
    """
    return {n: int(c) for n, c in (gs.banked or {}).items() if n in PROVISIONS and c > 0}


def _pack_food_short(gs: GameState) -> bool:
    """The pack carries under the crossing floor and the chest can top it up.

    The gate and `take_stored_food`'s resolve read this one function, so the step is never
    offered for a pack the withdraw would leave alone, and never refused for one it would fill.
    """
    return (_edible_count(gs.inventory) < FOOD_BANK_KEEP
            and bool(_banked_provisions(gs)))


def _food_reserve_met(gs: GameState) -> bool:
    """Whether the food larder is met, or out of reach.

    The gate holds the run for `_food_goal` - the deep `NETHER_FOOD_RESERVE` in the lull once the
    gate frame stands - but lets the requirement drop out once no source is in reach, the same "unreachable
    material drops out" rule the Nether prep steps follow. So a stocked pack is now part of "the
    overworld is done": if the gate holds, a hunt is offered in the same reach (or the night's
    `sleep` is), so it never stalls; and a world with no animal near can never leave the run
    unable to end.

    The larder is counted whole (`_total_edible`: pack plus the chest's bank). `stow_surplus`
    banks provisions above `FOOD_BANK_KEEP`, so food parked in the chest is food the run still
    owns - a death takes the pack, not the chest. What it does *not* do is feed a crossing on its
    own: `_nether_food_secured` reads the pack, and `take_stored_food` tops it up to that same
    floor first.
    """
    return (_total_edible(gs) >= _food_goal(gs)
            or not _food_source_in_reach(gs))


def _overworld(gs: GameState) -> bool:
    """Whether the bot is in the Overworld. A bed placed in the Nether explodes and water
    evaporates there, so `sleep`, `place_bed` and `fill_bucket` are Overworld-only."""
    dim = str(gs.dimension or "").lower()
    return "nether" not in dim and "end" not in dim


# The fortress bricks and spawners a Nether search recognises, in the order a search prefers them:
# the cage itself, then the structure around it.
FORTRESS_BLOCKS = ("spawner", "nether_bricks", "nether_brick_fence", "nether_brick_stairs")


def _fortress_hit(gs: GameState):
    """The nearest fortress landmark worth walking to, or None.

    Blazes exist only in a Nether fortress, so the bricks and the spawner cage are the landmark
    worth walking to rather than the local greedy step `explore` would otherwise take.

    Two readings the live runs forced. A landmark underfoot is not a destination: run104 stood on a
    spawner at (94,39,86) for 100+ ticks, `navigate` answering `ok` with 0 metres moved. And a cage
    the bot has already walked onto and got nothing out of is searched - offering it again next tick
    is the same 0-metre step (`gs.nether_landmarks`, Agent `_note_landmark`).
    """
    for name in FORTRESS_BLOCKS:
        hit = gs.resource_nearest(name)
        if hit is None or hit.distance < FORTRESS_MIN_M:
            continue
        if hit.pos in gs.nether_landmarks:
            continue
        return hit
    return None


def _nether_search_heading(gs: GameState) -> float:
    """Compass heading for the fortress search: the world's unexplored edge, else due east or west.

    The server remembers which chunks it has observed, so it can name where the unexplored starts
    and point a compass heading at it (`FRONTIER_HEADING_SQL`). Walking that heading is the grid
    search: the frontier moves as the bot covers it, so successive headings turn, sweep and turn
    again -- coverage of the ground nobody has looked at, without a waypoint list or a leg length
    to keep, and without betting on an axis. The stripes were described east-west in one source and
    north-south in another and the loop had no measurement, since it never found a fortress.

    The axis march is the fallback for a tick without a frontier read (no rows, or the read
    failed): east until the bot is level with where the trip came in - or, when the run itself
    saw no crossing, with where the server remembers the last one arriving (`_nether_way_home`) -
    then west. That sweeps one line, which is worse, but it is a line rather than standing still.
    """
    if gs.frontier_heading is not None:
        return gs.frontier_heading
    way_home = _nether_way_home(gs)
    if way_home is None or gs.pos is None:
        return 90.0
    return 270.0 if gs.pos[0] >= way_home[0] else 90.0


def _retreat_heading(gs: GameState) -> float | None:
    """The bearing back along the ground the bot already walked, out of a pocket.

    `explore_frontier` refuses a leg whose end cell cannot be pathed and leaves the body where it
    was. The bearing turns a quadrant per refusal, so after four of them every side of the cell
    has been tried: live, run260 it284-470 turned a quadrant 250 times at (147,33,-1) and never
    left it. The four sides are all walls there, but the ground the bot came in on is not - it
    stood on it, so that column is loaded and pathable. The way out of a pocket is the way back.

    The oldest trail cell that is not itself a written-off dead end is the furthest back the trip
    remembers, and the bearing is the one the host's `unitVectorForHeading` reads as
    `x = sin θ, z = -cos θ`.
    """
    if gs.pos is None or not gs.walked_trail:
        return None
    x, _, z = gs.pos
    for cell in gs.walked_trail:
        cx, cy, cz = cell
        if cell in gs.dead_end_cells:
            continue
        dx, dz = cx - x, cz - z
        if math.hypot(dx, dz) < 4.0:
            continue
        return round(math.degrees(math.atan2(dx, -dz)) % 360.0, 1)
    return None


def _frontier_within_roam_budget(gs: GameState) -> bool:
    """Whether the nearest unobserved chunk edge is close enough for a roam to be a search.

    `explore_frontier` walks to whatever edge the frontier table names, without asking how far it
    is: live, run291 it125-134 the Overworld enderman roam took edges 533 and 505 blocks away, and
    every leg ended with the body four hundred blocks from its own base, the pack's food down from
    20 to 2, no enderman loaded, and the next tick spent `go_home`-ing the distance back. A search
    is ground the bot can reach and cover; past `ENDERMAN_ROAM_M` the same label is a trek that
    spends the food reserve and buys nothing. A tick with no distance read is not a far one: the
    march keeps its heading rather than being withheld on a missing number.
    """
    distance = getattr(gs, "frontier_distance", None)
    if distance is not None and distance > ENDERMAN_ROAM_M:
        return False
    # The missing read is not a far one - unless the body itself is. Live, run297 it400-403: the
    # frontier table answered `frontier has 0 chunks`, so no edge and no distance existed, the
    # bearing fell back to away-from-base, and three legs walked the bot from its own gate to
    # (445,63,8) - 490 blocks out - hunting an enderman it never loaded. A roam is ground near
    # home; a body already past the roam budget is not searching, it is straying.
    if gs.base is not None and gs.pos is not None:
        if math.hypot(gs.pos[0] - gs.base[0], gs.pos[2] - gs.base[2]) > ENDERMAN_ROAM_M:
            return False
    return True


def _heading_off_the_gate(gs: GameState, heading: float | None) -> float | None:
    """Turn a roam's bearing aside when the loaded gate stands on the line it would walk.

    `explore_frontier` is not dimension-scoped: it walks the bearing it is given and takes an
    active portal standing on that line. Live, run297 it376 and it389: the Overworld enderman roam
    launched from (-44,72,-4), two blocks off the base gate, and both legs landed on the Nether-side
    cell (-7,65,-2) and (-4,66,-2) - a toolless bot dropped into piglin country, each crossing
    charged against a pearl-wave cap already spent (trips 6 and 7 of 5). The roam is a search for
    Overworld ground, so it keeps its frontier leg and only the compass line changes: the base does
    not move, and the same bearing is walked on every trip.
    """
    if heading is None:
        return heading
    cell = _exit_portal_cell(gs)
    if cell is None or gs.pos is None:
        return heading
    dx, dz = cell[0] + 0.5 - gs.pos[0], cell[2] + 0.5 - gs.pos[2]
    span = math.hypot(dx, dz)
    # On the doorstep itself the bearing is meaningless and every leg leaves the gate; past the
    # roam budget the gate is not on the way anyway.
    if not NETHER_GATE_APPROACH < span <= ENDERMAN_ROAM_M:
        return heading
    bearing = math.degrees(math.atan2(dx, -dz)) % 360.0
    off = abs((heading - bearing + 180.0) % 360.0 - 180.0)
    if off > GATE_HEADING_AVOID_DEG:
        return heading
    return round((heading + 180.0) % 360.0, 1)


def _clear_march_heading(gs: GameState, base: float) -> float:
    """Turn a march's bearing once per `[EXPLORATION_ROUTE_STOPPED]` in a row.

    `explore_frontier` answers `[EXPLORATION_ROUTE_STOPPED] ... no path or usable partial route
    found` when the pathfinder cannot reach the frontier leg at all, and it leaves the body where
    it was. The next tick therefore asked for the same bearing and hit the same wall: live, run164
    it159-161 stood at (132, 41, 0) and marched east into the same lava sea three times, so
    `nether_travel` never moved and no budget could end the loop. Each stall turns the bearing a
    quadrant (`EXPLORE_STALL_TURN`), so a blocked line is approached from another side; the turn
    count is reset by the first march that actually moves (`graph._note_explore`).

    Once a full turn has been spent at one cell (`EXPLORE_STALL_TURN * stalls >= 360`), the
    quadrants are exhausted and turning again is turning back into a wall already tried. The
    march then aims back along the trail the bot walked in on (`_retreat_heading`), skipping the
    cells that have already refused a route, so the pocket is left rather than paced.

    The turn is applied to whatever the caller aimed at, including a recorded warped forest: a
    direct line that cannot be pathed is still a line to try from another side, and the forest row
    is not lost - it wants the next approach, not the same one.
    """
    stalls = int(getattr(gs, "explore_stalls", 0) or 0)
    if stalls <= 0:
        return base
    if stalls * EXPLORE_STALL_TURN >= 360.0:
        back = _retreat_heading(gs)
        if back is not None:
            return back
    return round((base + EXPLORE_STALL_TURN * stalls) % 360.0, 1)


def _in_nether(gs: GameState) -> bool:
    """Whether the bot stands in the Nether. The mirror of `_overworld`."""
    return "nether" in str(gs.dimension or "").lower()


def _in_end(gs: GameState) -> bool:
    """Whether the bot stands in the End (dimension `the_end`). The mirror of `_in_nether`.

    The End is its own world: no base to walk home to, no tech tree, no stronghold march. So the
    planner short-circuits the whole Overworld/Nether tree on this and offers only the fight.
    """
    return "end" in str(gs.dimension or "").lower()


def _crystals_loaded(gs: GameState) -> bool:
    """Whether any end crystal is loaded on its tower. They heal the dragon, so they fall first."""
    return bool(getattr(gs, "end_crystals", ()))


def _dragon_alive(gs: GameState) -> bool:
    """Whether the dragon is loaded and not yet slain.

    `dragon_slain` is the kill-receipt latch (`Agent._note_dragon`); `dragon_id` is the live
    load. An unloaded dragon reads False here - not a death, just out of render - which is the cue
    to walk to the fountain and reload it, never to close the goal.
    """
    return getattr(gs, "dragon_id", None) is not None and not getattr(gs, "dragon_slain", False)


def _dragon_perched(gs: GameState) -> bool:
    """Whether the loaded dragon is sitting on the fountain, where it is arrow-immune and answered
    with a melee perch rather than a bow shot."""
    return _dragon_alive(gs) and bool(getattr(gs, "dragon_perched", False))


def _end_stone_short(gs: GameState) -> bool:
    """Whether carried end stone is below the reserve the server's crystal staircases draw on."""
    return int(gs.inventory.get(END_STONE, 0)) < END_STONE_RESERVE


def _blaze_rods(inv: dict[str, int]) -> int:
    """Blaze rods carried, counting neither powder nor a chest full of either."""
    return int(inv.get(BLAZE_ROD_ITEM, 0))


def _blaze_powder(inv: dict[str, int]) -> int:
    """Blaze powder carried in the pack."""
    return int(inv.get(BLAZE_POWDER_ITEM, 0))


def _nether_haul_home(gs: GameState) -> bool:
    """A Nether trip is home with its haul still to turn into stowed powder.

    The relaunch path - rebuild the spare pickaxe (`_spare_pickaxe_wanted`), light the gate and
    cross (`_nether_departure_ready`) - used to be gated on `not gs.nether_entered`, so a trip
    already made was neither re-prepared nor re-entered. But that latch is one-way per run and
    never clears: a bot that died in the Nether and respawned home empty-handed still read as
    "trip done", and every relaunch step stayed off. run93 stood at the base on `wait` for ~25
    min (~50 ticks) with one diamond pickaxe left of the kit, no food banked and no bow - the
    second pickaxe it needed to relaunch was never offered because the latch said the trip was
    already behind it.

    What the gate really wants is "a haul is waiting to be processed": rods or powder in the
    pack, turned into the stowed powder that `nether_expedition_complete` latches. A Nether death
    drops both, so an empty-handed return reopens the relaunch; a successful return still holds
    it shut until the powder is crafted and stowed. Rods only ever come from the Nether, so
    before the first trip this is false - identical to the old `not nether_entered` there.

    Two things the flat "anything in the pack" reading missed, both live in run123: a rod left
    over from an earlier run is supply the eye demand already counts, not a haul owed, and a rod
    the pack cannot process is not a pending haul either. At it23-31 the bot carried one
    `blaze_rod`, `craft_blaze_powder` wanted nine rods before it would craft, `stow_blaze_powder`
    had no powder to deposit, and `_nether_departure_ready` read the leftover as a haul still on
    its way in - ten `wait` ticks at (-10.4, 70, -51.5) with a burning gate and a complete kit.

    The same shape came back in run231 and run232 with the powder already in the pack: sixteen
    powder banked, sixteen eyes owed, one rod still carried. `craft_blaze_powder` is not on the
    offer - the pack already holds the whole `_powder_target` - so the rod can never be processed,
    and it held the pearl wave's departure gate shut for seventy-two ticks at the base with only
    `wait` to choose from. A rod is a haul only while the chain still has work for it.
    """
    inv = gs.inventory
    rods, powder = _blaze_rods(inv), _blaze_powder(inv)
    if not (rods or powder):
        return False
    if _eyes_owed(gs) <= 0:
        # The frame is paid for: what the pack holds is spare, not a haul.
        return False
    # A haul only counts while it can actually be banked - the craft needs a table, the deposit
    # a chest with room in it. A rod neither can reach is dead weight, and a rod or powder that
    # every chest has refused is carried supply the eyes can spend directly, not a haul owed to
    # the network (run124 it54: `[CONTAINER_BATCH_INCOMPLETE] ... blaze_powder 0/2`).
    # Powder the eye chain can spend from the pack is already processed - it is the next eye, not
    # a haul still waiting for a lid. run126 it16-100: two powder and one pearl in the pack held
    # the departure gate shut for eighty ticks while the stronghold phase waited on a deposit the
    # eye-fuel rule would never let happen.
    return ((powder > 0 and not _powder_is_eye_fuel(gs)
            and _chest_ready(gs) and _storage_target(gs) is not None)
            or (rods > 0 and _has(inv, "crafting_table")
                and powder < _powder_target(gs)))


def _nether_topup_wanted(gs: GameState) -> bool:
    """Whether the stronghold phase has to send the bot back to the Nether for more powder.

    The fallback the user named: top up blaze rods from the Nether only if needed. It is not a
    normal step - the first expedition banks more powder than the eyes cost - so this stays shut
    while the powder the chain can reach already pays for the eyes it owes. The trigger is the
    demand, not a latch: `eyes owed > carried powder + banked powder`. `gs.powder_exhausted` is
    one way that becomes true (the gate chest came up empty on a withdraw); the other is a bank
    the book says is short of the eyes. Reopening reuses the whole tested Nether chain; a fresh
    stow clears `powder_exhausted` and the eye-crafting resumes.

    It lives here rather than in `stronghold` because `nether_expedition_open` below reads it:
    the gate that reopens the chain has to be visible to the Nether predicates themselves, and
    `predicates` cannot import `stronghold` without a cycle.
    """
    return (nether_expedition_complete(gs) and not gs.end_portal_active
            and _eyes_owed(gs) > _powder_on_hand(gs))


def _nether_pearl_wave_wanted(gs: GameState) -> bool:
    """Whether a pearl wave should run: the rod haul is stowed and the eyes are still owed, with
    pearls to hunt for them. The second reopener of `nether_expedition_open`, beside the powder
    top-up.

    The waves are the user's structure for a Nether that kills easily (docs/stronghold.md, "Nether
    in Wellen"): Welle 1 hauls the rods and banks the powder (`nether_expedition_complete`), and
    only then do the pearl trips begin - gold dug fresh in the Overworld, carried down to barter,
    and endermen hunted in the Nether. The trip is split from the rod haul so a death down there
    drops at most one wave's pearls, not the whole run's progress.

    Two faces, because the trip count means one thing at home and another below. In the Nether the
    wave stays open until the bot comes home, whatever the count, so `leave_nether` is always on the
    pearl ladder (the count is already spent on the crossing). In the Overworld it only relaunches
    with *empty hands* - pearls just brought home are crafted into eyes first, the eye chain owning
    that tick - and only while trips remain: after `PEARL_WAVE_MAX_TRIPS` the Overworld enderman
    roam takes the pearl hunt over (`stronghold._search_enderman_wanted`), so the goal is never
    stranded on an empty Nether.
    """
    if not (nether_expedition_complete(gs) and not gs.end_portal_active
            and _eyes_owed(gs) > 0):
        return False
    if _in_nether(gs):
        return not gs.powder_exhausted
    return (int(gs.inventory.get(ENDER_PEARL_ITEM, 0)) == 0
            and gs.pearl_wave_trips < PEARL_WAVE_MAX_TRIPS)


def _pearl_wave_trip(gs: GameState) -> bool:
    """Whether the bot's Nether trip is a pearl trip rather than a rod trip.

    The planner's Nether block splits on this: a trip made after the rod haul is banked hunts
    pearls, a trip before it (or a powder top-up, where the bank was lost) hunts blazes. The
    top-up is the exception that keeps the rod chain: `powder_stowed` is still latched there, so
    `nether_expedition_complete` reads done, but the eyes cannot be crafted without fresh powder,
    and the trip that reopened the gate is a blaze hunt, not a pearl hunt.

    The latch alone cannot answer the question *below* the gate. `nether_expedition_complete`
    counts powder only when it stands in the Overworld chest or the bot is home with it, so a
    bot that crossed with the powder already in its pack was read as still owing the rod haul:
    live, run200 it0-169, sixteen crossings and sixteen returns, `leave_nether` the only label on
    every Nether tick, `hunt_enderman` never once on offer with sixteen eyes still owed and no
    pearl in the pack. What the split actually asks is whether any rod is still owed - and
    `_rods_target` sizes the haul on the eyes the frame needs, not on nine rods. Powder enough
    in hand or banked means no rod is owed, and the only reason to be down there is pearls.
    """
    return ((nether_expedition_complete(gs) or _rods_target(gs) == 0)
            and not gs.powder_exhausted)


def _frame_eyes(gs: GameState) -> int:
    """Sockets of the end portal frame this run has already filled (`Agent._note_portal`).

    The world's own pre-filled sockets are never read: `view_blocks` names the block, not its
    `eye` state, and `activate_portal` only says it skipped the filled ones. So the frame is
    counted from what the bot actually put into it, and it is only ever *known* complete when the
    server confirms the open portal (`gs.end_portal_active`). Until then twelve is the honest
    upper bound - the chain never under-supplies, and it stops the tick the portal opens.
    """
    return int(gs.frame_eyes)


def _frame_empty(gs: GameState) -> int:
    """Empty sockets in the end portal frame: twelve, minus the ones already filled."""
    if gs.end_portal_active:
        return 0
    return max(0, END_PORTAL_SOCKETS - _frame_eyes(gs))


def _eyes_in_hand(gs: GameState) -> int:
    """Eyes of ender the pack has to hold for the stronghold trip to be worth starting.

    The frame's empty sockets, plus the throw buffer while the estimate has not been made yet.
    """
    return _frame_empty(gs) + (0 if gs.stronghold_estimated else EYE_THROW_BUFFER)


def _eyes_owed(gs: GameState) -> int:
    """Eyes of ender the chain still has to craft, counting the eyes already carried.

    This is the demand the whole chain sizes itself on - the rods the Nether hauls, the powder it
    banks, the pearls it hunts. `stronghold` reads the same function; the Nether gates can only
    reach it through this copy because `predicates` cannot import `stronghold` without a cycle.
    """
    return max(0, _eyes_in_hand(gs) - int(gs.inventory.get(ENDER_EYE_ITEM, 0)))


def _powder_bank(gs: GameState) -> int:
    """Blaze powder the loop booked into the chest at the gate.

    Booked from the stow and withdraw deltas (`Agent._note_stow`, `_note_take_powder`) rather than
    read back from the chest every tick, the same shape as the `powder_stowed` latch.
    `powder_exhausted` is the world's answer that the bank is empty, and it wins over the book.
    """
    return 0 if gs.powder_exhausted else max(0, int(gs.powder_bank))


def _powder_on_hand(gs: GameState) -> int:
    """Powder the eye chain can pay with right now: carried in the pack plus banked in the chest."""
    return _blaze_powder(gs.inventory) + _powder_bank(gs)


def _powder_is_eye_fuel(gs: GameState) -> bool:
    """Powder the eye chain can spend from the pack this tick, so banking it is a round trip.

    A pearl in hand, a table to craft on, eyes still owed, and no more powder carried than the
    eyes cost: the pack's powder is the next eye, not a haul to put in the chest.
    `stow_blaze_powder` and `take_blaze_powder` are both live then, and the model alternates
    between them - run125 it16-47, thirty-two ticks of two powder crossing the chest lid in each
    direction, every transfer counted by `verify` as that label's own progress, so the stuck
    guard never fired and the run burned its whole budget on the lid.
    """
    inv = gs.inventory
    return (_eyes_owed(gs) > 0 and int(inv.get(ENDER_PEARL_ITEM, 0)) > 0
            and _has(inv, "crafting_table") and _blaze_powder(inv) <= _eyes_owed(gs))


def _rods_target(gs: GameState) -> int:
    """How many blaze rods the pack has to end up holding for the eyes still owed.

    The chain is rods -> powder -> pearls -> eyes -> frame, so the haul is sized on the demand,
    not on the nine-rod goal: two powder to a rod, one powder to an eye, and the eyes owed are the
    frame's empty sockets plus the throw buffer, minus what is already in the pack. `BLAZE_RODS`
    stays the ceiling - a pack that owes sixteen eyes cannot carry more than nine rods worth of
    powder anyway, and a haul bigger than that is a second trip.

    Going back for nine rods to replace two broken eyes is seven needless fortress fights, each
    one another fireball between the bot and its own portal; carrying a rod from an earlier run
    and being unable to craft it because the target demanded nine is how run123 spent its whole
    Nether phase at the base.
    """
    short = _eyes_owed(gs) - _powder_on_hand(gs)
    if short <= 0:
        return 0
    return min(BLAZE_RODS, -(-short // 2))


def _powder_target(gs: GameState) -> int:
    """How much blaze powder the expedition should end up with (two powder to a rod).

    Exactly the eyes still owed, capped at one trip's haul: the powder is the middle of the chain,
    and the chain only ever needs as much as the frame's empty sockets.
    """
    return min(BLAZE_POWDER, _eyes_owed(gs))


def _safe_blaze_hunt(gs: GameState) -> bool:
    """Whether a blaze is a fight worth starting right now.

    A blaze answers melee by igniting itself and answering with fireballs, and a fortress has
    more of them than one bot can survive at once, so the same guard `_safe_spider_hunt` uses
    applies: one target in reach, the bot healthy, and no other hostile crowding the fight.
    Piglins and zombified piglins are not company: they attack only when provoked, and a
    fortress floor is never empty of them (run119 it221-224: 53 zombified piglins at 9.1 m kept
    the hunt shut while a blaze 3.9 m away shot the bot standing still).
    """
    blaze = gs.mob_nearest(BLAZE_MOB)
    if blaze is None or blaze > BLAZE_HUNT_RANGE or (gs.health or 0) < BLAZE_HUNT_HEALTH:
        return False
    return not _crowding_hostiles(gs, BLAZE_MOB, 16)


def _nether_must_return(gs: GameState) -> bool:
    """Whether the Nether trip has to end now, rods or no rods.

    A death down there drops the whole haul and the diamond kit, so the trip ends on the first
    sign that the bot cannot keep fighting: badly hurt, starving, in lava, or so full that the
    next blaze drop has nowhere to go. The rods already carried are worth the walk home - a pack
    that is only full, with no rod and no powder in it, is not.

    A rod wave below the blaze floor is finished too, haul or no haul: `BLAZE_HUNT_HEALTH` sits
    where it does because a wounded bot cannot win the next spawner fight, and the only steps left
    down there are the walk back and another fight. Live, run171 it16 hunted at 15.6 health, took
    contact at 15.1 and burned to death at the spawner with nine rods aboard; the return trip it
    had already started (it17) was the right answer, offered one fight too late.
    """
    if gs.in_lava:
        return True
    if gs.health is not None and gs.health < NETHER_RETURN_HEALTH:
        return True
    if _blaze_rods(gs.inventory) > 0 and (gs.health or 0) < BLAZE_HUNT_HEALTH:
        return True
    if gs.food is not None and gs.food < NETHER_RETURN_FOOD:
        return True
    # Room for the next drop is a reason to come home only when a haul is already aboard. A pack
    # at the threshold holding kit and scaffold and no rod has nothing to protect, and the walk
    # back through the gate fixes nothing: the pack is emptied at the base chest, and the crossing
    # that just happened is what made the tick count. Live, run199 it0-297: every arrival in the
    # Nether ended on its own third tick on `slots_used 33`, 36 round trips, 461 ticks walking
    # between the two gate cells, zero rods.
    return (gs.slots_used >= INVENTORY_NEAR_FULL
            and (_blaze_rods(gs.inventory) or _blaze_powder(gs.inventory)))


def _nether_gate_distance(gs: GameState) -> float | None:
    """How far the body stands from the gate it came through, or None when no gate is known.

    The same cell `leave_nether` walks to: the portal block the scan loaded, else the crossing the
    run watched or the server remembered. Straight-line distance, because that is the distance the
    staged hops close - the walked metres are always longer.
    """
    gate = _nether_way_home(gs)
    if gate is None or gs.pos is None:
        return None
    return math.dist((gs.pos[0], gs.pos[2]), (gate[0], gate[2]))


def _nether_haul_leashed(gs: GameState) -> bool:
    """Whether a wave that already carries a haul has walked too far from its gate to keep roaming.

    The pearl budget bounds metres walked, not metres from home, and Nether paths are never
    straight: run203 covered 3998 m of ground and ended 700 m from its own gate at 4 health, with
    16 pearls and 9 rods in the pack. The way back then failed three ticks running -
    `[NAVIGATION_STOPPED] ... no path found ... visited 1 nodes`, the body boxed in by lava on a
    one-block pillar - and the whole stronghold phase's material went into that lava. A wave with
    nothing in the pack has nothing to lose by covering more ground, so the leash only bites once
    pearls or rods are aboard: the haul is worth the walk home only while the walk home still
    exists.
    """
    if not _in_nether(gs):
        return False
    if not (_blaze_rods(gs.inventory) or gs.inventory.get(ENDER_PEARL_ITEM, 0)):
        return False
    distance = _nether_gate_distance(gs)
    return distance is not None and distance > NETHER_GATE_LEASH_M


def _rod_wave_search_spent(gs: GameState) -> bool:
    """Whether the rod wave has spent its search budget with a haul already aboard.

    `nether_travel` is the hunt's progress meter - ground actually covered since the crossing,
    reset on the way home - and `NETHER_SEARCH_M` is the budget it is allowed to spend (the same
    read `_nether_hopeless` ends the trip on). The leash bounds distance from the gate; this
    bounds the wandering itself, for the case the leash cannot see: a haul aboard that keeps
    spending the budget without the haul growing. Live, run313 it124-184: six rods aboard since
    it124, the target eight, the search budget crossed at it158 (1208 m) and the bot still on
    `explore` twenty-six ticks later - shield 336 to 92, pickaxe 1561 to 500, not one more rod.
    The fortress was found and stood next to the whole drift (bricks at 1 m in the scan, spawner
    20-160 m off) but never fought: blazes kept loading one to thirty metres away, too crowded
    to hunt (`_safe_blaze_hunt`), and every other escape read shut - `resource_found` held
    ~40k loaded bricks against `_nether_hopeless`, the gate stayed inside the 400 m leash - so
    the wave spent its budget orbiting a fortress it stood beside.

    The haul is what makes the turn honest: with rods in the pack the trip has a yield to
    protect and a chest to bank it in, so the spent budget ends the search and starts the walk
    home - the same read the pearl wave makes when its budget runs out ("home with what pearls
    were got"). The cost of turning late is small: the budget resets on the way home, and the
    demand-sized target (`_rods_target`) re-runs the chain for whatever is still owed on a fresh
    one. Without a haul there is nothing to bank and the trip stays on the hunt's own terms
    (`_nether_hopeless`), so this predicate does not bite: a zero-rod search is not a yield.

    What is *not* part of the read is where the fortress stands. Bricks in the scan's sight do
    not keep this search open the way they keep `_nether_hopeless` shut: hopeless asks whether
    the hunt can still happen, while this asks whether the hunt has been paid for - and run313
    is the answer to that on a tick with bricks one metre away. A trip that stands at the
    fortress for sixty ticks without a rod gained has spent its budget; the fortress being
    visible then is not a reason to spend it again.
    """
    if not _in_nether(gs):
        return False
    if not _blaze_rods(gs.inventory):
        return False
    return (gs.nether_travel or 0.0) >= NETHER_SEARCH_M


def _nether_hopeless(gs: GameState) -> bool:
    """Whether the hunt is over because no blaze is left to reach.

    Blazes only ever reach the state while one is loaded, and a fortress can sit a long walk away
    with nothing between. Hunted out and with fortress bricks nowhere in sight, continuing to
    explore the Nether is not a plan - the bot goes home with the rods it has and finishes the
    chain there (a short haul still becomes powder, and the trip can be run again later).

    The wait is the point: the bot arrives in open Nether, where a `view_blocks find` reaches
    nothing but lava and the fortress is hundreds of blocks off. Judged on the first tick it would
    turn straight round (live, run31: `leave_nether` offered the tick it landed), so the bot has to
    have actually been down there, walking, before nothing counts as hopeless.
    """
    if _safe_blaze_hunt(gs) or gs.mob_nearest(BLAZE_MOB) is not None:
        return False
    if gs.resource_distance("nether_bricks") is not None:
        return False
    if gs.resource_found.get("nether_bricks", 0) > 0:
        return False
    if gs.nether_travel >= NETHER_SEARCH_M:
        return True
    # The backstop. Search is bounded by ground covered, but a bot pinned by the combat reflex
    # covers none, and something has to end the trip anyway.
    return gs.nether_ticks >= NETHER_HOPELESS_TICKS


def _spare_pickaxe_missing(gs: GameState) -> bool:
    """The trip is stocked enough to start mining diamonds for the second pickaxe.

    `craft_pickaxe_spare` only, and only when it can actually be built. Offering it before the
    diamonds were in the pack meant an unresolvable label, which is what escalates the tick to
    System 2: live, run57 burned four model calls per second on a step that could not run, each one
    handed off to a model that then chose `place_bed` or `get_wood`.

    The digging is the other half, and the tech tree never asks for it once the armour and the first
    pickaxe are done - `_next_diamond_item` returns None then - so without an explicit `mine_diamond`
    the expedition would have had no step at all for the diamonds it needs.
    """
    return _spare_pickaxe_craftable(gs)


def _spare_pickaxe_wanted(gs: GameState) -> bool:
    """Whether the banked trip still needs its second pickaxe (`NETHER_PICKAXES`).

    Split from "is it buildable" because the two have to be different questions. Offered while the
    diamonds were still in the ground, the label could not be resolved - and an unresolvable label
    is exactly what escalates the tick to System 2, one model call per second for a step that
    provably cannot run. Live, run57: four escalations on `craft_pickaxe_spare` with one diamond in
    the pack, each handed to a model that then chose `place_bed` or `get_wood`. The right answer was
    neither: the offer should have said "go and mine diamonds".
    """
    inv = gs.inventory
    return (_overworld(gs) and not _nether_haul_home(gs)
            and _expedition_prepared(gs)
            and inv.get("diamond_pickaxe", 0) < NETHER_PICKAXES)


SPARE_PICKAXE_COST = 3        # a diamond pickaxe, like the tech-tree one


def _spare_pickaxe_craftable(gs: GameState) -> bool:
    """Wanted *and* buildable right now: three diamonds and two sticks.

    `craft_diamond_pickaxe` could not do this job - it is a chain step that fires only while
    `tier < DIAMOND_PICK_TIER`, and it was never offered at all.
    """
    inv = gs.inventory
    return (_spare_pickaxe_wanted(gs) and inv.get("diamond", 0) >= SPARE_PICKAXE_COST
            and _can_sticks(inv, _logs(inv), _planks(inv)))


def _diamond_reason(gs: GameState) -> bool:
    """Whether carried diamonds still have a named purpose (a goal not built yet).

    The purpose decides what is *not* surplus: run77 shed 123 diamonds in one `drop_junk`
    while the next armour piece and the trip's second pickaxe were still waiting on them -
    the hoard cap counts them as surplus over one stack, but a goal can outlive a stack.
    """
    return _next_diamond_item(gs) is not None or _spare_pickaxe_wanted(gs)


def _diamond_dig_short(gs: GameState) -> bool:
    """Whether the next diamond goal cannot be paid for yet - so digging earns something.

    run77 was the counter-example: from the first crafted pickaxe on, `mine_diamond` stayed
    offered on every tick - the spare-pickaxe branch asked the *want* question
    (`_spare_pickaxe_wanted`) but never the *pay* question - and the bot mined 140-odd
    diamonds one-per-tick while the armour and the second pickaxe it had already paid for
    sat uncrafted. Digging is a step exactly while the goal is short of its diamonds; a
    goal that is paid for but waiting on a workstation is not cured by more digging
    either - the pack already holds what the dig would bring.
    """
    inv = gs.inventory
    nxt = _next_diamond_item(gs)
    if nxt is not None:
        return inv.get("diamond", 0) < nxt[1]
    if _spare_pickaxe_wanted(gs):
        return inv.get("diamond", 0) < SPARE_PICKAXE_COST
    return False


def _mine_diamond_wanted(gs: GameState) -> bool:
    """One answer to "is digging for diamonds the next thing", for both gates to use.

    `candidates` and `resolve` answered this differently, and the tick that found out was
    escalated to System 2 - an offered label that cannot be resolved looks exactly like a dead
    end, and costs a model call per second for a step that provably cannot run.

    The disagreement was not a missing check but a missing *reason*. The offer came from the
    Nether branch: the trip needs two pickaxes and the bot carries one, so the diamonds are wanted
    for the spare. `resolve` only knew the tech-tree order, which is finished - pickaxe, sword and
    the whole armour set done - so it read "no next diamond item" and refused. Both are now in
    this one predicate, and `resolve` names the same two reasons when it counts the diamonds.
    """
    return (_can_mine(gs, "diamond_ore") and _combat_ready(gs)
            and _diamond_ore_available(gs)
            and (_next_diamond_item(gs) is not None or _spare_pickaxe_wanted(gs))
            and _diamond_dig_short(gs))


def _bowl_available(gs: GameState) -> bool:
    """Whether a stew bowl is carried, or can be made: three planks at a crafting table."""
    inv = gs.inventory
    return inv.get(BOWL_ITEM, 0) > 0 or (_plank_units(inv) >= 3 and _has(inv, "crafting_table"))


def _stew_need(gs: GameState) -> int:
    """How many stews the pack still needs to reach the renewable floor, capped at `STEW_BATCH`."""
    return max(0, min(STEW_BATCH, NETHER_FOOD_RENEWABLE_RESERVE - _edible_count(gs.inventory)))


def _stew_bowls(gs: GameState) -> int:
    """How many stews the pack can bowl: carried bowls plus the planks that make more.

    A bowl only comes back when a stew is *eaten*, so a batch of two needs two bowls. Three planks
    and a carried table are one more bowl, which the server's own plan for the stew crafts.
    """
    inv = gs.inventory
    bowls = int(inv.get(BOWL_ITEM, 0) or 0)
    if _has(inv, "crafting_table"):
        bowls += int(_plank_units(inv) // 3)
    return bowls


def _stew_brewable(gs: GameState) -> int:
    """How many stews the pack can brew right now, without a single walk.

    One bowl, one red and one brown mushroom per stew. The batch is capped by what the pack
    really holds: live, run170 it32-35 asked for `STEW_BATCH` (two) with one red and one brown
    carried, and the server answered `[CRAFT_MATERIALS_MISSING] Missing leaf materials:
    brown_mushroom x1, red_mushroom x1` four ticks running until the stuck guard withheld the
    label. A batch the pack cannot cover is not a craft, it is a dead end.
    """
    if not _bowl_available(gs):
        return 0
    # The stew itself needs no workstation: its recipe is shapeless (bowl, red mushroom, brown
    # mushroom - three ingredients, fits the 2x2 grid), so the server's plan only asks for a
    # table when the bowl has to be made in the same batch. A carried bowl is enough on its own.
    if int(gs.inventory.get(BOWL_ITEM, 0) or 0) <= 0 and not _has(gs.inventory, "crafting_table"):
        return 0
    # The brew still needs a slot for its output. `mushroom_stew` does not stack, and the server
    # reserves the room to store it *before* it spends the ingredients - so even a brew that would
    # free its own three slots is refused when the pack is already full. Live, run (tick 450-452):
    # a stocked pantry at 36/36 answered `[CRAFT_EXECUTION_FAILED] ... needs inventory room to
    # store 1 mushroom_stew (36/36 slots)` three ticks running while the oracle said `drop_junk`.
    if gs.slots_used >= INVENTORY_SLOTS:
        return 0
    inv = gs.inventory
    need = _stew_need(gs) or 1
    mushrooms = min(int(inv.get(n, 0) or 0) for n in STEW_MUSHROOMS)
    return max(0, min(STEW_BATCH, need, _stew_bowls(gs), mushrooms))


def _stew_missing(gs: GameState, need: int | None = None) -> str | None:
    """The mushroom kind the pack is short of for `need` stews, or None when it can brew them.

    A kind the pack carries none of comes first: that is the one a walk has to fetch before
    anything can be brewed, while a kind merely short of the batch can wait for the next tick.
    """
    per_kind = max(1, need if need is not None else _stew_need(gs))
    short = [n for n in STEW_MUSHROOMS
             if int(gs.inventory.get(n, 0) or 0) < per_kind]
    if not short:
        return None
    for name in short:
        if int(gs.inventory.get(name, 0) or 0) <= 0:
            return name
    return short[0]


def _stew_kit(gs: GameState) -> bool:
    """A bowl and both mushrooms carried: meals that renew themselves out of the pack.

    One of each is enough here, whatever the reserve still asks for: the kit is what lets a trip
    cross on the renewable floor, and the batch is grown from the Nether's own mushrooms.
    """
    return _bowl_available(gs) and _stew_missing(gs, 1) is None


def _stew_source_in_reach(gs: GameState) -> bool:
    """Whether a full meal can be made from what the pack carries or can walk to.

    Mushrooms are the one food that grows where there is no herd: a red and a brown beside a
    bowl are a meal, and the bowl comes back from every bite. The scan proves a mushroom is
    *loaded*, which is enough here for the same reason it is enough for a mine - the bot can walk
    to it, unlike an animal that has to still be there when the walk ends.

    A pack that can already brew one counts, even when the batch it is short of is half a walk
    too far: one stew is a meal, and refusing it would be the stall the fallback exists to end.
    """
    if not _bowl_available(gs):
        return False
    # Only a bowl that still has to be made owes a workstation. The stew recipe is shapeless and
    # fits the 2x2 grid, so a pack carrying a bowl can brew at home without a table - which is
    # exactly what run203 it474-479 could not: four bowls, 62 red and 62 brown mushrooms, no
    # table, and four ticks of `[WORKSTATION_NOT_CARRIED] No crafting_table is carried for
    # temporary use`, because the call asked for a temporary workstation it did not carry.
    if int(gs.inventory.get(BOWL_ITEM, 0) or 0) <= 0 and not _has(gs.inventory, "crafting_table"):
        return False
    if _stew_brewable(gs) > 0:
        return True
    # Nothing brews yet, so the only path left is a walk to the mushroom the pack is missing - and
    # a walk fetches no slot. Both kinds already carried with nothing brewing means the brew was
    # withheld for want of room (a full pack, by `_stew_brewable`), and that room a mushroom walk
    # cannot buy: the drop belongs there, not the stew. A kind the pack carries none of wants a
    # fresh slot of its own, which `collect_block` is refused when the pack is near full.
    missing = [n for n in STEW_MUSHROOMS if int(gs.inventory.get(n, 0) or 0) <= 0]
    if not missing or gs.slots_used >= INVENTORY_NEAR_FULL:
        return False
    return all(gs.resource_nearest(n) is not None for n in missing)


def _mushroom_counts(gs: GameState) -> dict[str, int]:
    """How many of each stew mushroom the pack carries."""
    return {n: int(gs.inventory.get(n, 0) or 0) for n in STEW_MUSHROOMS}


def _mushroom_short(gs: GameState) -> str | None:
    """The mushroom kind whose stack is not yet full, or None when both stacks are at the cap.

    The smaller stack first: a stew is one of each, so brewing stops at the shorter of the two and
    filling the taller one first would buy nothing.
    """
    counts = _mushroom_counts(gs)
    short = [n for n in STEW_MUSHROOMS if counts[n] < MUSHROOM_CAP]
    if not short:
        return None
    # Ties go to the kind the scan can actually see. With both stacks empty the "shorter" one is
    # whichever the tuple lists first, and a walk for the kind nobody has loaded is a walk that
    # `_mushroom_pantry_wanted` then refuses - while the other kind stood loaded in the scan
    # (the shape a starving Nether trip has: one mushroom kind in view, the pack holding neither).
    return min(short, key=lambda n: (counts[n], 0 if gs.resource_nearest(n) is not None else 1))


def _mushroom_pantry_wanted(gs: GameState) -> bool:
    """Whether the pantry step has anything to do right now.

    Three things have to hold, and each one is a failure the run has already paid for. A mushroom
    must be loaded in the scan: unlike an animal, a mushroom does not run away or despawn, so a
    loaded one is a meal the walk will still find - offering the step on an empty scan is how
    run175 spent 44 action ticks with not one mushroom picked. The bowl is the other half of the
    recipe: run171 crossed with two red and one brown mushroom and never brewed a meal, and
    gathering a second stack behind a missing bowl is a walk for nothing. And a stack has to fit:
    `collect_block` is refused outright when the pack has no slot for the item it digs.
    """
    kind = _mushroom_short(gs)
    if kind is None or not _bowl_available(gs):
        return False
    if kind not in gs.inventory and gs.slots_used >= INVENTORY_NEAR_FULL:
        # A stack needs a slot of its own: `collect_block` is refused outright when the pack has
        # nowhere to put what it digs, so offering the walk to a full pack is a refused tick.
        return False
    return gs.resource_nearest(kind) is not None


def _water_fishing_hit(gs: GameState) -> BlockHit | None:
    """The nearest water cell the bot can stand beside, or None.

    A water cell alone is not a fishing spot: the rod is cast from a dry bank, so the cell must
    touch standable ground the bot can actually stand on - a footing the ground scans prove
    (`_known_footings`), laterally adjacent at the water's own level, the cell above it being
    where the body would stand. Flooded-cave water answers whenever its wall has a dry cell
    beside it (harmless - the shore target just needs one); open-ocean water with no land near
    does not, which is the right answer: there is nothing to stand on.

    An empty footing set is no information, not "no footing anywhere" (the `_flat_ground_near`
    reading): a fixture or a failed ground scan must not hide the water, so the hit is trusted
    the way every other footing caller trusts it.
    """
    footings = _known_footings(gs)
    best: BlockHit | None = None
    for hits in (gs.water or {}).values():
        for hit in hits:
            if hit.distance > WATER_REACH:
                continue
            if (not footings
                    or any((hit.x + dx, hit.y + 1, hit.z + dz) in footings
                           for dx, _, dz in _LATERAL)):
                if best is None or hit.distance < best.distance:
                    best = hit
    return best


def _water_in_reach(gs: GameState) -> bool:
    """Whether there is water within reach the bot can stand beside to fish.

    The offer gate's water test, and the same test `_water_fishing_hit` answers for the resolve
    (which names the cell the cast aims at), so the two can never disagree about whether the
    rod has water.
    """
    return _water_fishing_hit(gs) is not None


def _fish_rod_ready(gs: GameState) -> bool:
    """Whether the rod can be had: carried, or the pack can pay for the craft tree.

    The rod recipe is three sticks and two string (the 2026-12-07 probe: the planner DB resolves
    it exactly so), and a plank is two sticks, so the tree costs `FISH_ROD_STICKS` stick-
    equivalents - the carried sticks plus two per plank unit, carried logs counting as four planks
    (`_plank_units`, the way every other craft counts wood) - plus `FISH_ROD_STRING` string. The
    rod is a 3x3 recipe, so a table has to be in the pack for the craft to run at all. The resolver
    crafts the rod first when the pack pays but carries none (the `craft_stew` "two steps in one
    label" shape).
    """
    inv = gs.inventory
    if _has(inv, FISH_ROD_ITEM):
        return True
    sticks = inv.get("stick", 0) + 2 * _plank_units(inv)
    return (sticks >= FISH_ROD_STICKS
            and inv.get("string", 0) >= FISH_ROD_STRING
            and _has(inv, "crafting_table"))


def _fish_safe(gs: GameState) -> bool:
    """Whether standing still for a bite is safe: not a naked night walk.

    Fishing is standing still for ~20 s per fish, and run90's night deaths were exactly naked
    walks, so `_armed` or daylight opens the offer. The starvation exception mirrors `_hunt_ok`:
    at `HUNT_STARVE` any food route beats any rule.
    """
    return (not _defenceless_at_night(gs)
            or (gs.food is not None and gs.food <= HUNT_STARVE))


def _fish_food_wanted(gs: GameState) -> bool:
    """Whether the fishing fallback has anything to offer this tick.

    The fourth food route, for the gap the other three leave (docs/fishing-design.md): the hunt
    keeps its priority - a fish is several times slower per food item than a cow hunt, so the rod
    only rides the offer when no animal is within the daylight reach - and the reserve gate is
    `hunt_food`'s. The water must hold a cell the bot can stand beside (`_water_fishing_hit`),
    the safety rule `_fish_safe` owns the night, and the rod is either carried or craftable from
    what the pack pays.
    """
    if not _overworld(gs):
        return False
    if _provisioned(gs) >= _food_goal(gs):
        return False
    if _food_source_in_reach(gs):
        return False
    if not _fish_safe(gs):
        return False
    if not _fish_rod_ready(gs):
        return False
    return _water_fishing_hit(gs) is not None


def _nether_food_secured(gs: GameState) -> bool:
    """Whether the pack can feed a Nether trip.

    Without food carried down, pearl waves end in starvation far from home. Every Nether trip
    (blaze hunt, pearl wave, or powder top-up) must start with `NETHER_FOOD_MIN_RESERVE` edible
    items to survive a long search or emergency return. Banked rotten flesh counts toward the
    reserve: it is in the pack and it is edible, whatever it is worth as a provision.

    Off the pack, not the chest. The deep larder may sit in the bank (`FOOD_BANK_KEEP` is what
    `stow_surplus` leaves carried), but what crosses has to be carried, so a full chest does not
    stand in for it here - `take_stored_food` is the step that moves it across.

    Three ways to fall short of that larder without being stuck at the gate. A pack carrying a
    bowl and both mushrooms brews its own meals - the bowl returns from every bite and the
    mushrooms regrow, in the Nether as much as at home - so it crosses on
    `NETHER_FOOD_RENEWABLE_RESERVE`, the floor below which a larder that can still be filled
    waits. Then, when no animal is in reach and no mushroom can be walked to, the reserve is
    simply not fillable from here: the same unreachable rule the prep gate (`_food_reserve_met`)
    already follows, because the opposite behaviour is a run that waits out its iteration limit
    at a burning gate (live, run153: 23 edibles, full hunger, no animal inside the daylight
    reach, and `enter_portal` withheld by one item while `wait` held the base; live again, run193
    it505-599: six edibles, a cow at 156 m and no mushroom, 94 ticks shut).

    A bank that can top the pack up is a *reachable* source, so it holds the crossing anyway, and
    the withdraw it waits for is a step the planner offers. Below `NETHER_FOOD_EMERGENCY_FLOOR`
    nothing crosses whatever is (not) in reach: a Nether trip on three items starves at the
    fortress, not at the gate.
    """
    carried = _edible_count(gs.inventory)
    packed = carried + gs.banked.get("rotten_flesh", 0)
    if packed >= NETHER_FOOD_MIN_RESERVE:
        return True
    if carried < FOOD_BANK_KEEP and _banked_provisions(gs):
        # The chest already holds the rest of the larder: wait for `take_stored_food` instead of
        # crossing with a pack the base could have filled.
        return False
    if packed < NETHER_FOOD_EMERGENCY_FLOOR:
        return False
    if packed >= NETHER_FOOD_RENEWABLE_RESERVE and _stew_kit(gs):
        return True
    return not (_food_source_in_reach(gs) or _stew_source_in_reach(gs))


def _pack_room_for_haul(gs: GameState) -> bool:
    """Whether the pack can still take what the Nether trip is for.

    The same threshold that ends a trip down there (`_nether_must_return`) is the one a crossing
    has to be under: a bot that walks through the gate with no room left collects nothing, and the
    first tick back in the Nether sends it straight home again. Live, run199 it0-297: 33 of 36
    slots full of kit and Nether leftovers, both base chests read full, nothing in the pack
    droppable - 36 crossings, 36 returns, 461 ticks of walking between (3,74,15) and (59,73,176)
    and zero blaze rods. The gate is the place to say no, because the pack is emptied at the base
    (`craft_chest`, `place_chest`, `stow_surplus`), not down there.
    """
    return gs.slots_used < INVENTORY_NEAR_FULL


def _starvation_cross_open(gs: GameState) -> bool:
    """The crossing the Overworld owes a bot it cannot feed: the Nether's mushrooms are the meal.

    Live, run300 it172-183: the pack held no edible item at all, the nearest food animal was a
    chicken at 102 m against a 64 m day reach and a 16 m night one, no mushroom was loaded in the
    scan, and the run slept twice through the night at food 2 while `hunt_food` was refused
    `[HUNT_TARGET_NOT_LOADED]`. The gate that kept it out of the Nether was not a safety gate: the
    spare diamond pickaxe (`NETHER_PICKAXES`) and the 24-item larder (`_nether_food_secured`) are
    thrift for a fortress haul, and a bot with nothing to eat has no fortress haul to lose. Both
    legs stand in the way of the one food source that never runs out and never walks away.

    What stays required, and why each one is not thrift:

    * `_gear_ready` - the diamond sword, the four armour pieces actually worn, the shield, and one
      diamond pickaxe. Piglins, blazes and a ghast in the open are what a crossing meets, and this
      is the kit that survives them.
    * the gold helmet, worn or carried - piglin neutrality, the one piece a Nether death cannot be
      re-bought.
    * a bed - `_bed_available`, so a gate can light for a run that has not laid one yet, and
      `_bed_at_base` on the crossing itself (which `_nether_departure_ready` asks for on its own):
      a death down there respawns at world spawn, hundreds of blocks from the gate (run223), and a
      starving bot cannot afford that walk twice.
    * `_pack_room_for_haul` - the trip is for food; a full pack collects none of it (run199).
    * `_bowl_available` - a raw mushroom is not food. A stew is one bowl plus one red and one brown
      mushroom, and the bowl comes back from every meal, so the crossing has to carry the one thing
      the Nether does not grow.
    * the whole larder - pack and the chest's bank (`_total_edible`) - below `NETHER_FOOD_EMERGENCY_FLOOR`,
      and neither an animal nor a mushroom walkable from where it stands: a base that could feed the
      bot is `take_stored_food`'s job, not a crossing. The same "no source in reach" rule
      `_food_reserve_met` and `_nether_food_secured` already follow, so this cannot reopen a run that
      merely has not hunted yet.

    The gate may light for this (`_expedition_ready`), because a dark gate makes the whole branch
    unreachable: a run that never had the second pickaxe can never go and get the food. The
    accidental-crossing hazard that put the spare pickaxe on the lighting gate (run53 walked through
    its own burning gate mid-`cook_food`) is answered by `_gear_ready` standing here instead - the
    kit, not the count, is what makes an unintended crossing survivable.
    """
    if not _overworld(gs) or not _gear_ready(gs):
        return False
    if not (_has(gs.inventory, GOLD_HELMET_ITEM) or _worn(gs, GOLD_HELMET_ITEM)):
        return False
    if not (_bed_available(gs) or _bed_at_base(gs)) or not _pack_room_for_haul(gs):
        return False
    if not _bowl_available(gs):
        return False
    if _total_edible(gs) >= NETHER_FOOD_EMERGENCY_FLOOR:
        return False
    return not (_food_source_in_reach(gs) or _stew_source_in_reach(gs))


def _nether_food_walk_wanted(gs: GameState) -> bool:
    """Down there with nothing to eat: the mushroom walk comes before the walk home.

    `_nether_must_return` ends a trip on `gs.food < NETHER_RETURN_FOOD`, and for a rod haul that is
    right - the rods aboard are worth more than the next fight. A food trip has nothing aboard: the
    crossing that just happened carried an empty pack, and the return walk through the gate is a
    few hundred blocks of walking with no meal at either end of it, because the Overworld is exactly
    the place that had no food (live, run300 it172-183: no edible item, no animal inside the reach,
    no mushroom in the scan). The mushroom does not run away and does not despawn, so a loaded one
    is a meal the walk will find; a stew is one bowl and two mushrooms, and the bowl comes back.

    Only the emergency asks for this: at or above `NETHER_FOOD_EMERGENCY_FLOOR` carried, the waves
    keep their own ordering and the return rule stands.
    """
    if not _in_nether(gs):
        return False
    if _edible_count(gs.inventory) >= NETHER_FOOD_EMERGENCY_FLOOR:
        return False
    return _mushroom_pantry_wanted(gs)


def _nether_departure_ready(gs: GameState) -> bool:
    """Whether the Overworld gate is the bot's next job and it has to be standing at the base.

    `enter_portal` is base-gated, and none of the base steps reach a bot that wandered off once
    the expedition is stocked: the frame is already up (`_base_steps_ready`'s build clause needs an
    unlit gate), the bed is already at the base, and the chest has nothing to store. So a bot that
    drifts off after stocking the trip had no way back and the departure could never happen
    (live, run30: fully stocked, portal burning, bot 40 m off in a hole, `enter_portal` never
    offered and no step willing to walk it home).

    The bed at the base is a *requirement* of the crossing, not only an assumption: a death in the
    Nether respawns at the last bed, and without one laid the respawn drops at the world spawn, a
    long walk from the base (live, run223: the lava death at it250 landed 85 blocks off, the bed
    never laid because `enter_portal` won the tick over `place_bed`). `place_bed` only lays the bed
    *after* the gate lights - laid earlier it falls in the open frame and `light_portal` fails on it
    (`_expedition_ready`) - so the bed and the crossing share the post-lighting window, and gating
    the departure on `_bed_at_base` holds `enter_portal` until `place_bed` has run. The same shape
    as the chest gate (`8298a43`): a haul one blaze could take back is not carried out an unprepared
    door.

    The gold helmet counts whether it is in the pack or already worn, not through
    `_all_nether_prep_steps`. That list drops any step whose material it cannot reach *right now*,
    so a bot with no coal has no gold step in it, the empty list reads as "prep done", and the
    crossing opens - into the Nether, where piglins are hostile and the trip dies. A burning gate
    is what makes this reachable: after a death down there the bot comes home to a gate that
    already burns and may have lost the helmet on the way. Worn counts because the bot now puts
    the gold piece on at the base before crossing (`swap_to_gold_helmet`, so no bare diamond
    helmet shows to the piglins on arrival); reading only the pack would make the gate read as
    unstocked the moment the helmet moved to the head and the departure could never finish.

    The bow is deliberately *not* treated this way, and the difference is supply, not importance:
    string needs a spider in reach and run34 waited at its own gate for hours for one, while gold
    ore is minable on demand (`mine_gold`). A gate that waits for gold waits for something that
    always arrives; a gate that waits for a bow waits for luck.

    The spare pickaxe (`NETHER_PICKAXES`) rides on `_expedition_ready`, which gates the *lighting*,
    not only this step - the opposite of where I first put it, and the live run corrected it. A
    burning portal is an open door and the pathfinder walks it like any other block, so a gate that
    lights before the kit is complete is a gate the bot crosses *by accident*: run53 stood in its
    own gate while cooking, the teleport fired mid-action, and it went down with one pickaxe and
    no crossing step at all (`cook_food` at it1782388155 in the Overworld, `the_nether` at
    it1782388156, `enter_portal` never executed). Keeping the gate dark until the trip is stocked
    Keeping the gate dark until the trip is stocked means any crossing - planned or accidental -
    carries the kit. The food emergency is the exception the run300 night wrote about above: it
    crosses on the kit and the bowl instead of the second pickaxe and the 24-item larder, because
    the meal it is going for is on the other side of the gate.
    """
    return (nether_expedition_open(gs) and not _nether_haul_home(gs)
            and _overworld(gs) and _portal_lit(gs) and _expedition_ready(gs)
            and (_has(gs.inventory, GOLD_HELMET_ITEM) or _worn(gs, GOLD_HELMET_ITEM))
            and (_nether_food_secured(gs) or _starvation_cross_open(gs))
            and _pack_room_for_haul(gs)
            and _bed_at_base(gs))


def _exit_portal_cell(gs: GameState) -> tuple[int, int, int] | None:
    """The nearest `nether_portal` block cell in reach, the Nether exit as much as the way in."""
    hits = gs.resources.get(PORTAL_BLOCK) or []
    return hits[0].pos if hits else None


def _way_home_known(gs: GameState) -> bool:
    """Whether `leave_nether` has a cell to walk to: a portal block or the remembered crossing.

    The offer is gated on it, because an offered label that `resolve` turns into None is exactly
    the dead end the loop reads as a stall. Live, run163 it0-6: the bot started in the Nether
    with the ledger wiped, no `nether_arrival`, no `nether_gate` and no portal inside
    `RESOURCE_RADIUS` - `leave_nether` was offered on every tick, resolved to None, and the run
    deferred three times at (-50,125,80) under the bedrock ceiling.
    """
    return _exit_portal_cell(gs) is not None or _nether_way_home(gs) is not None


def _nether_way_home(gs: GameState) -> tuple[int, int, int] | None:
    """The cell the way out of the Nether stands on, when no portal block is loaded.

    Two sources, and they are not equally honest. `nether_arrival` is what this run watched
    cross - since run74 it is recorded off an observed dimension flip only, so it really is the
    portal cell, but it dies with the run. `nether_gate` is the server's memory of the last
    crossing (`perception.REMEMBERED_GATE_SQL`): it outlives the restart and the death, and it
    is the only one that answers when a run begins in the Nether having seen no way in. Neither
    answering means no way home is known, which is not a walk: run74's "arrival" was its own
    start position, and the loop walked the bot 250 blocks to a cell of bare basalt and waited
    there for a gate that never stood on it.

    They disagree only one way, and it is the way that gets the crossing refused. A crossing
    delivers the body at whatever Nether-side partner the link picked, and Minecraft re-links a
    frame when another one stands: live, run297 it496-499, the base gate at (-44,72,-5) delivered
    the bot at (66,34,5) - seventy blocks from the frame it had crossed ten times at (-4,66,-3) -
    and `nether_arrival` moved with it. `leave_nether` then stood the bot on its own arrival cell
    and asked the server to enter a portal there, twice: `[PORTAL_TARGET] Expected active
    nether_portal at (66, 34, 5); observed air`. So when the two name different cells and the
    body is standing on the arrival, the gate is the way home: the delivery cell is where the
    last crossing happened to drop the body, not the frame it came through. Away from both, the
    arrival is still the walk - a fact this run watched outranks a remembered row.
    """
    gate, arrival = gs.nether_gate, gs.nether_arrival
    if (gate is not None and arrival is not None and math.dist(gate, arrival) > 2.0
            and gs.pos is not None and math.dist(gs.pos, arrival) <= 2.0):
        return gate
    if arrival is not None:
        return arrival
    return gate


def _nether_exit_ignite_cell(gs: GameState) -> tuple[int, int, int] | None:
    """The Nether-side frame that stands but does not burn, or None.

    A crossing lights both sides, but the far side can go out while the run is still down there.
    Live, run195 it410-413: the bot stood at its own exit gate with two obsidian in the scan and
    no portal block anywhere, and `leave_nether` answered `[PORTAL_TARGET] Expected active
    nether_portal at (6, 74, 15); observed air` seven times before the ladder fell to `explore`
    and walked it 270 blocks away from the gate it came through.

    The frame is only relightable where it is loaded. The remembered crossing names the cell the
    bot was delivered at, and an obsidian within `NETHER_EXIT_FRAME_REACH` of it is the frame.
    Obsidian is rare in the Nether, so a hit further out is a deposit rather than a gate, and
    lighting that would be a walk to a frame nobody has seen - the run74 shape again.
    """
    if not _in_nether(gs) or _portal_lit_scan(gs):
        return None
    gate = _nether_way_home(gs)
    if gate is None:
        return None
    hit = gs.resource_nearest("obsidian")
    if hit is None:
        return None
    if math.dist((hit.x, hit.y, hit.z), gate) > NETHER_EXIT_FRAME_REACH:
        return None
    return hit.pos


def _igniter_craftable(gs: GameState, inv: dict[str, int]) -> bool:
    """Whether a flint and steel can be made right now: the materials and a free slot.

    The slot is the part a Nether run forgets. Live, run195 it451: the pack held flint x1,
    iron ingots x3 and two crafting tables, and 36 of 36 slots taken - the craft the relight
    needs would have been refused with `[INVENTORY_FULL]` until the shed emptied the pack.
    """
    return (_has(inv, FLINT_ITEM) and inv.get("iron_ingot", 0) >= FLINT_STEEL_IRON
            and _has(inv, "crafting_table") and not _has(inv, FLINT_STEEL_ITEM)
            and gs.slots_used < INVENTORY_SLOTS)


def _exit_hop(gs: GameState) -> float:
    """How far the next hop toward the Nether exit aims.

    A hop keeps its full length until the ground refuses it: the body did not move, so the next
    tick would aim at exactly the same air. Live, run149 it156-161 and it318-320: the 120 m hop
    aimed at the height the gate came in at (y 66) while the bot stood at y 37-77, and
    `[NAVIGATION_TARGET_UNSUPPORTED]` answered sixteen times - "no ground was found within 64
    blocks below it". Halving brings the target back onto the ground the walk starts from. The
    pathfinder's own give-up counts the same way (run210 it339-342: three `[NAVIGATION_STOPPED]`
    timeouts on one 120 m hop, the body drifting 23 blocks between attempts), because a 2000 ms
    search that finds no route at 120 m will find none at 120 m again.

    The hop is also cut to what the pack can place. A hop over open air is a bridge and a bridge
    costs one carried block per metre of it: live, run290 it44-47, hops of 120, 60 and 30 m were
    aimed at a lava sea with 51, 32 and 19 blocks in the pack, and each answered
    `[NAVIGATION_STOPPED] ... search timed out after 4000 ms` - the search explored the whole air
    column it could not fill and never started a step. A hop the scaffold can reach is a hop that
    walks.
    """
    hop = NETHER_EXIT_STAGING_DISTANCE
    for _ in range(min(gs.nether_hop_repeats, NETHER_EXIT_HOP_SHRINKS)):
        hop = max(NETHER_EXIT_HOP_MIN, hop / 2.0)
    # An empty pack bounds nothing: the walk is then bounded by the ground, not by the blocks, and
    # the ladder's `gather_scaffold` offer is what fills it.
    stack = _scaffold_stack(gs)
    return max(NETHER_EXIT_HOP_FLOOR, min(hop, stack)) if stack else hop


def _exit_cell(gs: GameState) -> tuple[int, int, int] | None:
    """The Nether exit as the policy knows it: a portal block in the scan, else the crossing."""
    return _exit_portal_cell(gs) or _nether_way_home(gs)


def _exit_climb_needed(gs: GameState) -> bool:
    """Whether the exit stands a ravine above the body, and the walk is close enough to climb it.

    Live, run210 it518-520: the bot sat at (-6.5, 18.0, -2.5) with the gate remembered at
    (-10, 66, -4) - 48 blocks under the frame - and `enter_nether_portal` answered
    `[PORTAL_STOPPED] ... closest node was -9,18,-4` three ticks in a row. The pathfinder's closest
    reachable node was the body's own height, so the crossing has no route; the column has to be
    climbed. A hop aims at the height the body stands on, so this only bites once the walk is at
    the doorstep stage - a gate 220 m away never needs climbing (run149, run203). The span test is
    what keeps it there: live, run290 it44-47, the body 108 m from its gate and 17 blocks under it
    was handed the climb branch, whose target is the gate's own cell - a 108 m walk and a pillar in
    one navigate, refused three ticks running.
    """
    if gs.pos is None:
        return False
    cell = _exit_cell(gs)
    if cell is None:
        return False
    span = math.dist((gs.pos[0], gs.pos[2]), (cell[0], cell[2]))
    return span <= NETHER_EXIT_CLIMB_SPAN and cell[1] - gs.pos[1] > NETHER_EXIT_CLIMB_REACH


def _exit_climb(gs: GameState) -> float:
    """How many blocks one climb step toward the exit's height takes.

    Shrinks with the same counter as `_exit_hop`: a column the pathfinder cannot route up at 16
    blocks cannot route it up at 16 either, and a shorter pillar is the next thing it can try.
    """
    step = NETHER_EXIT_CLIMB_STEP
    for _ in range(min(gs.nether_hop_repeats, NETHER_EXIT_HOP_SHRINKS)):
        step = max(NETHER_EXIT_CLIMB_MIN, step / 2.0)
    return step


def _furnace_needs_draining(gs: GameState) -> bool:
    """Whether the standing furnace at the base holds output that blocks the next cook.

    `smelt_item` refuses a furnace whose output slot is occupied (`[FURNACE_NOT_EMPTY]`), and the
    loop's old answer was to abandon the cell and cook the next batch in a carried furnace
    (live, run26: a completed cook at a full pack left its output behind and every `cook_food`
    after answered the same refusal, burning a furnace per batch). The output is ordinary items in
    a three-slot window, so `use_container` can take them out - the server accepts `inspect` and
    `withdraw` against a furnace and refuses `deposit`/`organize` for it.

    Keyed on the refusal itself (`gs.furnace_occupied`) rather than on a guess, so the step never
    interrupts a cook that could have run: the loop only looks once the server has said the
    furnace is occupied.
    """
    return gs.furnace_pos is not None and gs.furnace_occupied and not gs.furnace_blocked


def _gold_helmet_worn_out(gs: GameState) -> bool:
    """Whether the gold helmet on the head is close to breaking.

    Piglin neutrality rides on one worn gold piece, and a gold helmet has 77 uses: live, run271
    it7-41, the piece went 73 -> 10 of 77 across thirty-four Nether ticks while the pack held 16
    raw gold, a furnace and a crafting table. Nothing in the Nether branch could turn any of it
    into a spare, so the pass the whole trip is fought around was simply running out.
    """
    meta = gs.armor.get("helmet") or {}
    if meta.get("item") != GOLD_HELMET_ITEM:
        return False
    left, maximum = meta.get("left"), meta.get("max")
    return (isinstance(left, (int, float)) and isinstance(maximum, (int, float))
            and maximum > 0 and left / maximum < LOW_DURABILITY)


def _gold_helmet_made(gs: GameState) -> bool:
    """A gold helmet this trip can count on: in the pack or on the head, and not about to break.

    The worn-out piece is not "made": it is the reason a second one has to be minted, and every
    gold gate that reads the helmet as done while it is on its last use closes the craft that
    would replace it.
    """
    return ((_has(gs.inventory, GOLD_HELMET_ITEM) or _worn(gs, GOLD_HELMET_ITEM))
            and not _gold_helmet_worn_out(gs))


def _piglin_pass_gone(gs: GameState) -> bool:
    """Whether the bot stands in the Nether with nothing gold worn and nothing to wear.

    Piglin neutrality rides on one worn gold piece, and the piece wears out on the head (77 uses)
    or is lost outright to a death down there. Live, run294 it200-206: the golden helmet broke at
    (52,36,-321) with a piglin_brute at 1 block and a piglin at 6; the wave kept offering
    `explore` and `collect_drops` for six ticks, the bot was slain by Piglin, and the whole haul -
    16 raw gold, the diamond helmet, the pickaxe - went with it. A trip that has lost the pass is
    not a trip to keep hunting on: the way home is the only step that can still save the haul, and
    the gold for a new piece is mined where gold can be mined safely - in the Overworld.
    """
    if not _in_nether(gs):
        return False
    if any(_worn(gs, item) for item in GOLD_ARMOUR_ITEMS):
        return False
    return not _has(gs.inventory, GOLD_HELMET_ITEM)


def _gold_helmet_needed(gs: GameState) -> bool:
    """Whether the diamond helmet still stands where a gold one has to go.

    One worn piece of gold armour is enough to keep piglins from attacking on sight, and the
    helmet is the slot it has to share with the diamond piece, so this is the swap both ways.

    The swap is wanted on both sides of the crossing. In the Nether it keeps a trip already down
    there neutral; at the base it goes on *before* the bot crosses, so no bare diamond helmet
    shows to the piglins on arrival (live, run99: both entries - it231, it336 - crossed in the
    diamond helmet and the gold piece went on only at it342, six Nether ticks deep, the bot
    piglin-exposed the whole gap). `_nether_departure_ready` already requires the gold helmet in
    hand, so it only ever reads true where the gate is stocked and about to open.

    A spare in the pack also goes on over a gold piece that is about to break: the slot is
    already gold, so the swap is a replacement rather than a change of tier.
    """
    if not (_in_nether(gs) or _nether_departure_ready(gs)):
        return False
    if _gold_helmet_worn_out(gs):
        return _has(gs.inventory, GOLD_HELMET_ITEM)
    return (_worn(gs, "diamond_helmet")
            and (_has(gs.inventory, GOLD_HELMET_ITEM) or _worn(gs, GOLD_HELMET_ITEM)))


def _bows_held(gs: GameState) -> int:
    """Bows the bot actually owns: one equipped (`tools.bow`) plus any carried in the pack."""
    carried = int(gs.inventory.get(BOW_ITEM, 0))
    equipped = str(gs.tools.get("bow") or "none").lower() != "none"
    return carried + (1 if equipped else 0)


def _end_arrows_wanted(gs: GameState) -> int:
    """Arrows still short of the End fight's reserve. Never negative."""
    return max(0, END_ARROWS - int(gs.inventory.get(ARROW_ITEM, 0)))


def _end_regear_window(gs: GameState) -> bool:
    """The Overworld window beside an active end portal, before the dragon is dead.

    The re-gear crafts need a place to run: the frame stands, the body is still in the Overworld,
    and the fight has not started. Unlike `_end_phase_active` this does not require the respawn to
    be pinned - the kit is built whether or not the bed sleep has happened yet, and the bed chain
    owns the ticks before it.
    """
    return (_overworld(gs) and bool(gs.end_portal_active)
            and not getattr(gs, "dragon_slain", False))


def _end_supplies_ready(gs: GameState) -> bool:
    """Whether the arrow reserve the portal gate asks for can still be filled from where the bot
    stands.

    The host pauses a crossing below 16 edible items or 32 arrows. At the stronghold that reserve
    is out of reach: the arrow chain needs a skeleton camp, chickens or planks for sticks, none of
    which exist 1300 blocks from base in a deepslate portal room, and the run's pickaxe came back
    from the Nether wooden. Holding the portal shut for it burned eight escalations in run280
    without producing a single arrow, while the dragon is fought with crystals and a diamond
    sword. So the crossing takes the same override the Nether crossing does whenever the chain
    that could fill the gate cannot run here.

    The stick is read as `_can_sticks` rather than as a literal `stick` in the pack: a carried log
    crafts one, and a gate that counts only the stick already made would call the chain unrunnable
    while `craft_arrows` still binds.

    The feather and the bow are read for the same reason: `craft_arrows` demands both, so a pack
    missing either cannot bind the craft however complete the rest looks - and a supplies gate
    that ignores them reports the chain as running while it is not, the override never fires, and
    the host's 32-arrow pause escalates the tick instead (the run280 shape with the feather leg
    cut: no feather in the pack, the chain offered as if it could craft, no override, no crossing).
    """
    if _end_arrows_wanted(gs) <= 0:
        return True
    inv = gs.inventory
    return (_has(inv, "crafting_table")
            and inv.get(FLINT_ITEM, 0) > 0
            and _can_sticks(inv, _logs(inv), _planks(inv))
            and inv.get("string", 0) > 0
            and inv.get(FEATHER_ITEM, 0) > 0
            and _bows_held(gs) > 0)


def _end_bows_wanted(gs: GameState) -> int:
    """Bows still short of the reserve (the carried one plus a spare)."""
    return max(0, END_BOWS - _bows_held(gs))


def _end_kit_ready(gs: GameState) -> bool:
    """Whether the kit is good enough to cross into the End, so the re-gear window can stand down.

    `_phase_key` reads this: in the Overworld with the portal lit, a kit that is not ready is the
    `prepare_end_dragon` re-gear window, a ready one is the crossing (`end_dragon`). It is the one
    predicate the phase and the entry gate share, so the window never offers a re-gear step the
    gate would not have waited for.

    The slots the End fight actually uses (plan prepare_end_dragon, Kit-Ziel): the four diamond
    pieces worn and none of them below `END_ARMOR_FLOOR` without a spare to recraft, a diamond
    sword to hand with `END_SWORD_SPARE` riding in the pack while the diamonds for a second one are
    banked, at least one bow, and the 128-arrow reserve. It never gates on a pickaxe or a shield:
    the fight uses neither, so requiring them would hold the window open on gear the crossing does
    not need. The dimension check stays in `_phase_key`; this is the kit test, not the window.

    The arrow reserve is a gate only where it can still be built. `_end_supplies_ready` is the
    escape hatch the crossing already uses: at the stronghold the flint-stick-feather chain needs
    materials the run never carried there, and run280 spent eight escalations holding the portal shut
    for a reserve that produced nothing. Requiring 128 arrows where no chain can run would be that
    same deadlock wearing a phase name. A skeleton loaded in hunt reach is the other place the
    reserve can still be built - the main source - so the window stays open while it can bind.
    """
    inv = gs.inventory
    for slot, _ in DIAMOND_ARMOR:
        if _worn(gs, f"diamond_{slot}"):
            continue
        # The gold-helmet reserve counts as covered, the same exception `_gear_ready` carries: the
        # diamond helmet sits in the pack while the gold piece is worn for piglin neutrality.
        if slot == "helmet" and _worn(gs, GOLD_HELMET_ITEM) and _has(inv, "diamond_helmet"):
            continue
        return False
    if _armor_worn_out(gs):
        return False
    # Spares ride with the kit while the diamonds to craft them are still banked (plan Kit-Ziel):
    # a sword that snaps on the island stays snapped, and the craft only binds while the diamonds
    # last - once they are spent the requirement drops out with the offer instead of holding the
    # window on nothing.
    if (inv.get("diamond", 0) >= 2
            and int(inv.get("diamond_sword", 0)) < END_SWORD_SPARE):
        return False
    if _end_armour_to_replace(gs):
        return False
    if not (_has(inv, "diamond_sword") or str(gs.tools.get("sword", "")).lower() == "diamond"):
        return False
    # A sword at the end of its durability is survivable only with a spare: the island has no wood
    # to plank and no iron to smelt, so a snapped sword stays snapped. Where the server reports no
    # durability at all, the piece is taken at face value rather than held against a number.
    sword = _tool_durability(gs, "sword")
    if (sword and sword[0] < LOW_DURABILITY
            and int(inv.get("diamond_sword", 0)) < END_SWORD_SPARE):
        return False
    if _bows_held(gs) < 1:
        return False
    if _end_arrows_wanted(gs) > 0 and (_end_supplies_ready(gs) or _safe_skeleton_hunt(gs)
                                       or _camp_skeleton_wanted(gs)):
        return False
    return True


def _end_armour_to_replace(gs: GameState) -> list[str]:
    """Worn diamond armour slots below the End durability floor, with a spare to craft.

    The survival floor (`LOW_DURABILITY`) is too late for the dragon fight, and the island (and the
    stronghold) hold no anvil, so there is no repair path (user call): a piece under `END_ARMOR_FLOOR`
    is recrafted, demanded only while the diamonds for it are still banked and no spare already rides
    in the pack. Once the diamonds run out the slot drops out rather than holding the window on a
    craft that cannot bind - the same unreachable-material rule the rest of the kit follows.
    """
    inv = gs.inventory
    table = _has(inv, "crafting_table")
    out: list[str] = []
    for slot, cost in DIAMOND_ARMOR:
        if not _worn(gs, f"diamond_{slot}") or int(inv.get(f"diamond_{slot}", 0)) >= 1:
            continue                      # bare slot or a spare already carried
        meta = gs.armor.get(slot) or {}
        left, mx = meta.get("left"), meta.get("max")
        if not (isinstance(left, (int, float)) and isinstance(mx, (int, float)) and mx > 0):
            continue                      # no durability read: taken at face value
        if left / mx >= END_ARMOR_FLOOR:
            continue
        if table and inv.get("diamond", 0) >= cost:
            out.append(slot)
    return out


def _end_regear_steps(gs: GameState) -> list[str]:
    """The kit crafts the re-gear window can actually advance this tick, or [].

    Every step here is listed only under its own resolver's preconditions, so an offer never turns
    into a failed tick, and the crossing is never withheld for a step that cannot run. Skeleton
    arrows are the reserve's main source and ride along exactly while a skeleton is loaded in hunt
    reach - the same guard the resolve binds on, so the camp/hunt never wait on a mob that may
    never load. Chickens and gravel stay out: the feather and flint fallbacks are supply-chain
    steps, not a frame-side promise (the same reason `_stronghold_supply_steps` keeps the farm out
    of the march).
    """
    inv = gs.inventory
    table = _has(inv, "crafting_table")
    sticks = _can_sticks(inv, _logs(inv), _planks(inv))
    out: list[str] = []
    # The spare sword: the resolver binds it only while none is carried, which is exactly the case
    # once the worn piece is the one in hand.
    if (table and sticks and inv.get("diamond", 0) >= 2 and not _has(inv, "diamond_sword")
            and _pick_tier(inv, gs.tools) >= DIAMOND_PICK_TIER):
        out.append("craft_diamond_sword")
    if _end_bows_wanted(gs) > 0 and table and inv.get("string", 0) >= BOW_STRING and sticks:
        out.append("craft_bow")
    # Armour replacements: a worn piece below the End floor, no spare carried and the diamonds for
    # a new one banked - `craft_diamond_<slot>` binds on exactly those three.
    for slot in _end_armour_to_replace(gs):
        out.append(f"craft_diamond_{slot}")
    if (_end_arrows_wanted(gs) > 0 and _bows_held(gs) > 0 and table and sticks
            and _has(inv, FLINT_ITEM) and _has(inv, FEATHER_ITEM)):
        out.append("craft_arrows")
    # The renewable half of the reserve: a skeleton in hunt reach is a fight the resolve will bind,
    # and a cluster is the spawner camp. Both gate on the loaded mobs themselves, never on a hope -
    # except the camp, which a *listed* spawner block also earns on its own (run320: the cage sat
    # in the scan with no skeletons loaded yet and the camp never ran, the reserve stayed dry).
    if _end_arrows_wanted(gs) > 0 and _safe_skeleton_hunt(gs):
        out.append("hunt_skeleton")
    if _camp_skeleton_wanted(gs) or (_end_arrows_wanted(gs) > 0 and _spawner_listed(gs)):
        out.append("camp_skeleton_spawner")
    return out


def _end_descent_ready(gs: GameState) -> bool:
    """Whether the body is fit to step through: full health, full hunger, pack at the target.

    The descent gate reads the same `gs.health`/`gs.food` the fight and the entry window read -
    one state, no second copy. Below it the wait is a meal: a full belly is what regenerates the
    health, and the stronghold frame has nothing else to heal with. The pack leg counts the edibles
    against `END_FOOD_TARGET` - the run's own buffer above the host's 16-item floor - and drops
    out where no source is in reach, the same unreachable rule `_food_reserve_met` follows: at the
    frame nothing banks more, so the pack crosses as it stands. The gate only ever withholds while
    a meal can actually bind (the entry window checks `_first_edible` beside it), so a pack with
    nothing edible crosses on its kit rather than loop on a wound it cannot heal here.
    """
    if gs.health is not None and gs.health < END_DESCENT_HEALTH:
        return False
    if gs.food is not None and gs.food < END_DESCENT_HUNGER:
        return False
    return (_edible_count(gs.inventory) >= END_FOOD_TARGET
            or not _food_source_in_reach(gs))


def _string_goal(gs: GameState) -> int:
    """String still wanted: twelve for a bed, three per bow the End reserve still owes, or the
    rod's two while the rod is missing."""
    if not _bed_available(gs):
        return 12
    goal = BOW_STRING * _end_bows_wanted(gs)
    # The rod is the string economy's third sink (docs/fishing-design.md): three sticks and two
    # string. In a bed world neither string hunt has a path any more - the bed chain wants the
    # twelve-string bed price, and the End chain stands down while the eyes are owed and asks
    # only while bows are owed - so the two string a missing rod needs are owed here as a floor:
    # never above the bed's twelve or the bows' three-per-owed-bow, but never zero either while
    # the rod is gone (run307: a preserved bed world never assembled a rod). The resolve sizes
    # the hunt to this, and `_supply_drop`/`_drops_to_collect` follow the same debt, so dropped
    # and reflex-killed string count towards the rod too.
    if not _has(gs.inventory, FISH_ROD_ITEM):
        goal = max(goal, FISH_ROD_STRING)
    return goal


def _arrows_pending(gs: GameState) -> bool:
    """The End arrow reserve is short, so the lull keeps crafting and gathering ammunition.

    Also what lets `get_flint` reopen the gravel dig after flint and steel already exists (the
    only other flint sink). Deliberately keyed to the End target, not `NETHER_ARROWS`: sixteen was
    the Nether crossing's token reserve, and stopping there leaves the dragon fight dry.

    Held shut until the eye task is done (`_eyes_owed`): the End reserve is a late supply goal,
    and gathering arrow materials during the Nether/eye phase burned the flint the igniter needs
    and spent ticks hunting ammunition (live, run213: flint struck into arrows at an unlit gate,
    the Nether trip never relit). The arrows are still wanted - for the End, after the stronghold
    portal - so this only defers the pursuit; a skeleton drop picked up meanwhile is kept
    (user call, 2026-11-09).
    """
    return _nether_idle(gs) and _eyes_owed(gs) <= 0 and _end_arrows_wanted(gs) > 0


def _pack_room_for(gs: GameState, item: str, count: int = 1) -> bool:
    """Whether the carried pack can take `count` of `item` without an `[INVENTORY_FULL]` refusal.

    A stack of the item already in hand absorbs up to 64 of its kind; anything else needs a slot of
    its own. Live, run217 it311-599: 36 of 36 slots taken, two arrows lying 7.6 m away, and the
    sweep offered the walk 282 times - the server answered `inventory_full` every single one.
    """
    carried = int(gs.inventory.get(item, 0))
    partial = carried % ITEM_STACK_CAP
    if partial and partial + count <= ITEM_STACK_CAP:
        return True
    return gs.slots_used < INVENTORY_SLOTS


def _supply_drop(gs: GameState) -> tuple[str, float | None, tuple[float, float, float] | None] | None:
    """The nearest loaded arrow or string drop inside the sweep radius, or None.

    `pick_up_items` can filter by exact item and takes a centre, so a supply drop is walked to on
    its own coordinates instead of sweeping a sixteen-block circle and hoovering junk. The list is
    already nearest first (`perception.parse_status`), and an unknown distance is treated as in
    reach: the server reported the entity, so it is loaded.

    Only drops the run still needs count: a finished arrow reserve no longer chases arrow drops,
    and string already at its goal is left where it lies. The sweep is a supply run, not a magnet.
    A drop the pack cannot hold is not a supply run either: the walk costs a tick and the server
    refuses it outright, so a pinned pack gets no offer at all (see `_pack_room_for`).
    """
    arrows_short = _end_arrows_wanted(gs) > 0
    string_short = int(gs.inventory.get("string", 0)) < _string_goal(gs)
    for name, count, dist, pos in gs.dropped_items:
        if count <= 0:
            continue
        if name == ARROW_ITEM and not arrows_short:
            continue
        if name == "string" and not string_short:
            continue
        if name not in (ARROW_ITEM, "string"):
            continue
        if not _pack_room_for(gs, name, count):
            continue
        if dist is None or dist <= DROP_SWEEP_RADIUS:
            return name, dist, pos
    return None


def _supply_drop_in_reach(gs: GameState) -> bool:
    """Whether a dropped arrow or string is close enough to make `collect_drops` worth a tick."""
    return _supply_drop(gs) is not None


def _nearest_loaded_drop(gs: GameState) -> float | None:
    """Distance to the closest loaded dropped item, or None when nothing is loaded.

    `gs.drops` counts kills, not reach: the reflex kills a mob and the bot walks on, so the item
    the kill left can be a long walk back. This reads the one number the sweep actually needs -
    how far the nearest loaded item entity lies - from the scan that already carries it.
    """
    dists = [d for _, _, d, _ in gs.dropped_items if d is not None]
    return min(dists) if dists else None


def _drops_to_collect(gs: GameState) -> bool:
    """Whether `collect_drops` has anything the carried pack can actually take.

    A fresh kill's drops are not named, so that sweep needs a free slot *and* a loaded item inside
    the sweep's own reach: `gs.drops` counts kills, not reachable items, so a kill a hundred blocks
    back still reads as one. Live, run223 it46-389: ten sweeps on drops 34-107 blocks away answered
    `[NO_MATCHING_ITEMS]`, every sweep on a drop within seven blocks succeeded. A supply drop is
    checked item by item in `_supply_drop`; an unnamed kill with nothing loaded yet (`near is None`)
    still gets its one tick - the server reported the kill, the item entity is only not scanned.
    """
    if _supply_drop(gs) is not None:
        return True
    if gs.slots_used >= INVENTORY_SLOTS:
        return False
    near = _nearest_loaded_drop(gs)
    return gs.drops > 0 and (near is None or near <= DROP_SWEEP_RADIUS)


def _skeletons_in_reach(gs: GameState) -> int:
    """Loaded skeletons inside the hunt reach, as the status scan counts them."""
    return sum(count for name, kind, count, dist in gs.mobs
               if name == "skeleton" and dist is not None and dist <= SKELETON_HUNT_RANGE)


def _safe_skeleton_hunt(gs: GameState) -> bool:
    """Whether a skeleton is a fight worth starting right now.

    A skeleton answers from range and hits hard, so the guard needs a shield (the server refuses
    an unshielded hostile quarry outright), a healthy body, and no more than a little company.
    """
    skeleton = gs.mob_nearest("skeleton")
    if skeleton is None or skeleton > SKELETON_HUNT_RANGE:
        return False
    if (gs.health or 0) < SKELETON_HUNT_HEALTH or not _has_shield(gs):
        return False
    return len(_crowding_hostiles(gs, "skeleton", 16)) <= 2


def _camp_skeleton_wanted(gs: GameState) -> bool:
    """Whether a skeleton cluster is worth camping as a spawner.

    The state carries no spawner block read, so the cluster itself is the evidence: three loaded
    skeletons inside the hunt reach is not a random night spawn but a spawner doing its work. The
    camp is only worth its long observation window while the reserve is still well short.
    """
    return (_end_arrows_wanted(gs) >= SKELETON_CAMP_SHORT
            and _skeletons_in_reach(gs) >= SKELETON_CAMP_MIN_MOBS
            and _safe_skeleton_hunt(gs))


def _gold_ore_available(gs: GameState) -> bool:
    """Gold ore to dig for: within the scan, or merely present in a loaded chunk.

    Like `_diamond_ore_available`: a surface bot never lists the gold tens of blocks below it,
    but `collect_block` will tunnel to a named target, so a loaded deposit still justifies the
    dig. Without this the gold helmet could never be built from the surface.
    """
    return (gs.resource_distance(GOLD_ORE) is not None
            or gs.resource_found.get(GOLD_ORE, 0) > 0)


def _gold_goal(inv: dict[str, int]) -> int:
    """Gold ingots still wanted for the helmet, counting raw gold already banked."""
    return max(0, GOLD_HELMET_INGOTS - inv.get(GOLD_INGOT, 0) - inv.get(RAW_GOLD, 0))


def _pearls_owed(gs: GameState) -> int:
    """Ender pearls still needed to craft the eyes of ender, counting the pearls in the pack.

    The pearl half of an eye comes from piglin barter in the Nether (docs/stronghold.md), so the
    expedition sizes its gold reserve and its barter calls on this number. It is the same demand
    `_eyes_owed` states, not a flat sixteen: a frame that needs nine sockets cannot be paid for by
    hunting sixteen teleporting endermen.
    """
    return max(0, _eyes_owed(gs) - int(gs.inventory.get(ENDER_PEARL_ITEM, 0)))


def _gold_ingots_wanted(gs: GameState) -> int:
    """Ingots the pack has to hold for the trip: the helmet piece, plus the barter reserve.

    The helmet is counted only while it is still in the pack - once it is crafted the five ingots
    are gone into it, and only the barter reserve remains to be banked. A helmet worn down past
    the durability floor counts again: those five ingots are about to be lost, and the trip that
    still needs piglins neutral needs them minted a second time.
    """
    inv = gs.inventory
    want = 0
    if not _gold_helmet_made(gs):
        want += GOLD_HELMET_INGOTS
    if _pearls_owed(gs) > 0:
        want += GOLD_BARTER_RESERVE
    return want


def _gold_reserve_short(gs: GameState) -> bool:
    """The piglin barter reserve of gold ingots is not yet banked.

    Deliberately *not* part of `_all_nether_prep_steps`: that list is the crossing gate, and a gate
    that waits for a stack of barter gold waits for a dig the trip does not need to survive. The
    helmet is the piglin pass; the reserve is only the pearl budget. So the reserve is offered in
    the same lull but never holds the gate shut.

    The attempt cap closes the dig: a 16-ingot reserve buys about one pearl, and without the cap
    the lull would dig gold for a barter that keeps missing until the run ran out of iterations.

    Gated on the rod haul being home (`nether_expedition_complete`), because the user wants the
    barter gold dug *in the pearl wave* that spends it, not banked ahead during the rod trip's prep
    ("Gold für Welle 2 erst in Welle 2 abbauen"): the dig runs in the lull before each pearl
    crossing, so a rod trip that dies never dropped a reserve it had not yet needed.
    """
    inv = gs.inventory
    return (nether_expedition_complete(gs)
            and gs.barter_attempts < BARTER_MAX_ATTEMPTS
            and _pearls_owed(gs) > 0
            and inv.get(GOLD_INGOT, 0) + inv.get(RAW_GOLD, 0) < GOLD_BARTER_RESERVE)


def _barter_pearls_wanted(gs: GameState) -> bool:
    """Whether to trade gold with a piglin for pearls right now.

    In the Nether, pearls still owed, gold ingots in the pack, and an adult piglin within
    `BARTER_PIGLIN_RANGE`. The range is the whole point: `barter` navigates to the piglin, and a
    walk to a distant one is the same off-base drift that stalled the Overworld pearl hunt (run110)
    - so beyond the range the bot marches the frontier instead of chasing a single mob.
    """
    if not _in_nether(gs) or _pearls_owed(gs) <= 0:
        return False
    if gs.inventory.get(GOLD_INGOT, 0) <= 0:
        return False
    if gs.barter_attempts >= BARTER_MAX_ATTEMPTS:
        # The route has had its tries; the enderman hunt is the pearl source again.
        return False
    near = gs.piglin_nearest()
    return near is not None and near[1] <= BARTER_PIGLIN_RANGE


def _nether_barter_smelt_wanted(gs: GameState) -> bool:
    """Whether the pearl wave should smelt the raw gold it carried into barter ingots down here.

    The barter spends ingots, and the Nether branch had no step that could make any: the
    helmet-repair smelt only fires on a worn-out piece, and the lull's reserve smelt is
    Overworld-only. Live, run310: the bot crossed with the full 16-ore reserve, a carried furnace
    and three coal, stood piglin-close for most of the trip, and `barter_pearls` was never once a
    candidate - the reserve rode the whole trip as ore. Only material already in the pack is
    offered, the same rule as the helmet-repair smelt: this never digs for gold the trip did not
    carry.
    """
    if not _in_nether(gs) or not _pearl_wave_trip(gs):
        return False
    if _pearls_owed(gs) <= 0 or gs.barter_attempts >= BARTER_MAX_ATTEMPTS:
        return False
    inv = gs.inventory
    if inv.get(RAW_GOLD, 0) < 1 or inv.get(GOLD_INGOT, 0) >= _gold_ingots_wanted(gs):
        return False
    # The offer reads the resolver's fuel rule (`_smelt_fuel_allowed`): outside the lull only
    # coal/charcoal/lava_bucket may be spent, and an offer the resolver refuses is a dead tick -
    # the chain below stops at the first label offered and the barter never gets its turn (the
    # review's case: run310's pack, 9 ingots + 7 raw with wood alone, gear not ready).
    fuel = _furnace_fuel(inv)
    if fuel is None or not _smelt_fuel_allowed(gs, fuel[0]):
        return False
    return _smelting_reach(gs) and _gold_smelt_room(gs)


def _gold_reserve_steps(gs: GameState) -> list[str]:
    """The barter reserve dig, in order, or [] - extra ingots to trade with piglins for pearls.

    Only once the helmet is in hand: a bot that walks up to a piglin without a worn gold piece gets
    torn apart, and the helmet line already digs the gold it needs. Smelting comes before digging,
    so raw gold already in the pack becomes the ingots the barter needs first.

    The smelt is deliberately *not* behind `_gold_reserve_short`: that gate counts raw gold as
    banked gold, which is right for the dig - raw ore in the pack is gold already dug, and digging
    more would waste the trip - but wrong here, because a raw stack cannot be offered to a piglin,
    only ingots can. Live, run310: the lull dug its full 16-ore reserve, the gate then read "not
    short", and `smelt_gold` was never once offered, so the reserve rode the crossing as ore and
    the barter never fired.
    """
    if not _nether_idle(gs):
        return []
    inv = gs.inventory
    if not (_has(inv, GOLD_HELMET_ITEM) or _worn(gs, GOLD_HELMET_ITEM)):
        return []
    if _pearls_owed(gs) <= 0 or gs.barter_attempts >= BARTER_MAX_ATTEMPTS:
        return []
    if (_has(inv, RAW_GOLD) and inv.get(GOLD_INGOT, 0) < _gold_ingots_wanted(gs)
            and _gold_smelt_room(gs)
            and (_smelting_reach(gs) or gs.furnace_pos is not None)):
        return ["smelt_gold"]
    if not _gold_reserve_short(gs):
        return []
    if _can_mine(gs, GOLD_ORE) and _gold_ore_available(gs):
        return ["mine_gold_reserve"]
    return []


def _nether_helmet_repair_steps(gs: GameState) -> list[str]:
    """The gold helmet a Nether trip has to re-mint, in order, or [].

    The piglin pass wears out on the head, and the gold for a spare is usually already in the pack:
    the rod haul and the barter reserve both carry raw gold, and the expedition carries its own
    furnace and table. Every other gold step is gated to the Overworld lull (`_nether_idle`), so
    down here the chain had no offer at all - live, run271 it7-46, the helmet went 73 -> 10 of 77
    with 16 raw gold, a furnace, a crafting table and two coal in the pack, and no step that could
    use any of it. Only material already in reach is offered, the same rule as the prep list: this
    never digs for gold that is not in the pack.
    """
    if not _in_nether(gs) or not _gold_helmet_worn_out(gs) or _has(gs.inventory, GOLD_HELMET_ITEM):
        return []
    inv = gs.inventory
    # The craft needs a slot for the piece it produces: the ingot stack it is made from is only
    # partly spent, so it does not free one itself.
    if inv.get(GOLD_INGOT, 0) >= GOLD_HELMET_INGOTS and _has(inv, "crafting_table") \
            and gs.slots_used < INVENTORY_SLOTS:
        return ["craft_gold_helmet"]
    # The resolver's fuel rule (`_smelt_fuel_allowed`): this branch is returned ahead of the
    # wave's own logic, so an offer the resolver refuses is the dead tick the re-mint cannot
    # afford - outside the lull wood alone does not buy a smelt, coal and lava do.
    fuel = _furnace_fuel(inv)
    if (_has(inv, RAW_GOLD) and fuel is not None and _smelt_fuel_allowed(gs, fuel[0])
            and _smelting_reach(gs) and _gold_smelt_room(gs)
            and inv.get(GOLD_INGOT, 0) < _gold_ingots_wanted(gs)):
        return ["smelt_gold"]
    return []


def _gold_helmet_recovery_steps(gs: GameState) -> list[str]:
    """The gold chain the Overworld has to run again when the piglin pass is no longer there.

    The Nether branch ends the wave the moment the pass is gone (`_piglin_pass_gone`), but coming
    home is only half of it: the gate still burns, the pearl waves still have to walk through it,
    and the gold for a new piece has to be dug, smelted and crafted somewhere. That somewhere is
    the Overworld - the Nether has no safe place to stand and mine while piglins are hostile, and
    the dig, the furnace and the table are all base work (live, run294: the helmet broke at it205
    and the bot died with it; at it206-210 it stood at its own base with 16 raw gold in the pack
    and no step on the list able to use any of it, because every gold step was scoped to the
    daytime lull of `prepare_nether` and the run had moved on to the stronghold).

    The same three steps as the lull's chain, in the same order, gated only on what can progress
    right now. The dig keeps the lull's daylight rule - it tunnels down from the base and the run
    sleeps at night. It is deliberately not part of `_all_nether_prep_steps`: that list is the
    crossing gate of a trip that has not started, and this is the repair of one that already ended.
    """
    if _in_nether(gs) or not _overworld(gs) or _gold_helmet_made(gs) or not _portal_built(gs):
        return []
    inv = gs.inventory
    if inv.get(GOLD_INGOT, 0) >= GOLD_HELMET_INGOTS and _has(inv, "crafting_table"):
        return ["craft_gold_helmet"]
    if (_has(inv, RAW_GOLD) and _smelting_reach(gs) and _gold_smelt_room(gs)
            and inv.get(GOLD_INGOT, 0) < _gold_ingots_wanted(gs)):
        return ["smelt_gold"]
    if (gs.phase != "night" and _can_mine(gs, GOLD_ORE) and _gold_ore_available(gs)):
        return ["mine_gold"]
    return []


def _nether_prep_steps(gs: GameState) -> list[str]:
    """The Nether prep to offer in the daytime lull once the gate frame stands, in order, or [].

    Each step appears only while it can actually make progress, so an unreachable material (no
    spider, no chicken, no gold ore loaded) drops that step out and never blocks the run -- the
    same shape as `hunt_food` needing a `_food_target`. Scoped to `_nether_idle`, so it never
    competes with the chain.

    The gold reserve rides on top of `_all_nether_prep_steps` rather than inside it: the reserve is
    offered in the lull, but it is not part of the crossing gate (see `_gold_reserve_short`).
    """
    steps = _all_nether_prep_steps(gs) + _gold_reserve_steps(gs)
    # The gold dig is a daylight job: it tunnels down from the base, so it is not offered at
    # night (the run sleeps then). It stays in `_all_nether_prep_steps` so the completion gate
    # still counts it as pending -- otherwise nightfall would end the run before the dig.
    if gs.phase == "night":
        steps = [s for s in steps if s not in ("mine_gold", "mine_gold_reserve")]
    return steps


def _all_nether_prep_steps(gs: GameState) -> list[str]:
    """Every prep step whose preconditions hold, without the day/night filter.

    This is the one source both `candidates` (through `_nether_prep_steps`) and
    `tech_tree_complete` read, so the offered steps and the completion gate cannot disagree on
    what the expedition still needs.

    Bow and arrows are no longer part of the prep gate; the expedition departs without them.
    """
    if not _nether_idle(gs):
        return []
    inv = gs.inventory
    table = _has(inv, "crafting_table")
    logs = _logs(inv)
    planks = _planks(inv)
    sticks = _can_sticks(inv, logs, planks)
    out: list[str] = []
    # The chest at the gate. The crossing waits for it (`_base_storage_ready`): a haul carried
    # through the gate is a haul one blaze takes back, and the base has no other lid. Like every
    # other prep step it drops out when it cannot progress - no table, no planks, no cell the
    # ground will hold - so it never leaves a run unable to end. Live, run220: the bot crossed at
    # it181 with sixteen blaze powder in the pack and no chest ever placed.
    if not _chest_ready(gs) and not gs.chest_blocked and _chest_site(gs) is not None:
        if _has(inv, CHEST_ITEM) and _at_base(gs):
            out.append("place_chest")
        elif table and _plank_units(inv) >= CHEST_PLANKS:
            out.append("craft_chest")
    # The stew bowl. The Nether has no wood at all, so the bowl a stew comes back from has to be
    # carried in from the Overworld: a pack with both mushrooms and no bowl has a pantry it cannot
    # open (run171 crossed with 2 red and 1 brown mushroom and never brewed a meal). One craft at
    # the base, three planks, and it rides in the pack for the whole expedition.
    if not _has(inv, BOWL_ITEM) and _plank_units(inv) >= 3 and table:
        out.append("craft_bowl")
    # Gold helmet: mine the ore, smelt it, craft the piece (worn later, in the Nether).
    if not _gold_helmet_made(gs):
        if inv.get(GOLD_INGOT, 0) >= GOLD_HELMET_INGOTS:
            if table:
                out.append("craft_gold_helmet")
        elif _has(inv, RAW_GOLD):
            if _smelting_reach(gs) and _gold_smelt_room(gs):
                out.append("smelt_gold")
        elif _can_mine(gs, GOLD_ORE) and _gold_ore_available(gs):
            out.append("mine_gold")
    return out


def _end_supply_steps(gs: GameState) -> list[str]:
    """The End fight's ranged supply, in the order the lull should work it.

    Only steps that can progress right now are listed, the same shape as `_nether_prep_steps`: no
    chicken, no gravel or no skeleton drops that step out and it can never block the run. It is
    deliberately *not* part of `_all_nether_prep_steps`: the Nether gate departs without a bow
    (commit 4fe43cd removed it after run34 blocked on unreachable spiders), so this reserve must
    never hold the crossing shut. The lull offers it beside the prep; `stronghold_candidates`
    offers the cheap crafts ahead of the one-way trek.

    Scoped to the Overworld because every source lives there: the table, the chickens, the gravel
    and the overworld skeletons. `_nether_idle` is the same daytime work window as the prep.
    """
    if not _nether_idle(gs) or not _overworld(gs):
        return []
    # The whole reserve stands down until the eyes are crafted (`_eyes_owed`). It is a late
    # supply goal for the End fight, and worked during the Nether/eye phase it competed with the
    # igniter for flint and with the expedition for ticks (user call, 2026-11-09). Materials that
    # fall in meanwhile are kept or banked, never re-crafted here until the eyes stand.
    if _eyes_owed(gs) > 0:
        return []
    inv = gs.inventory
    table = _has(inv, "crafting_table")
    sticks = _can_sticks(inv, _logs(inv), _planks(inv))
    arrows_short = _end_arrows_wanted(gs) > 0
    bows_short = _end_bows_wanted(gs) > 0
    out: list[str] = []
    # The spare bow first: string and sticks are in hand, and a broken bow is the one loss the End
    # cannot replace.
    if bows_short and table and inv.get("string", 0) >= BOW_STRING and sticks:
        out.append("craft_bow")
    # Then spend what is carried on arrows: a deterministic craft, one tick per recipe.
    if (arrows_short and _bows_held(gs) > 0 and table and sticks
            and _has(inv, FLINT_ITEM) and _has(inv, FEATHER_ITEM)):
        out.append("craft_arrows")
    # Then restock the two farmed materials, each only while its source is actually loaded.
    if arrows_short and not _has(inv, FEATHER_ITEM) and gs.mob_nearest("chicken") is not None:
        out.append("hunt_feather")
    if arrows_short and not _has(inv, FLINT_ITEM) and gs.resource_distance("gravel") is not None:
        out.append("get_flint")
    # Skeleton arrows are the renewable half of the reserve: they drop arrows *and* bones, and a
    # spawner makes the supply repeatable. The normal hunt comes before the camp.
    if arrows_short and _safe_skeleton_hunt(gs):
        out.append("hunt_skeleton")
    if _camp_skeleton_wanted(gs):
        out.append("camp_skeleton_spawner")
    # No bow and not enough string for one: the spider hunt is the only way into the chain.
    if bows_short and inv.get("string", 0) < BOW_STRING and _safe_string_hunt(gs):
        out.append("hunt_string")
    return out


def _stronghold_supply_steps(gs: GameState) -> list[str]:
    """The cheap End-supply crafts to finish before the one-way trek, or [].

    `_stronghold_phase` suppresses the lull's whole offer list, and the march never doubles back
    to the base. The crafts that spend materials already carried are therefore finished here,
    ahead of `locate`/`travel`: a tick or two, and the body never leaves the line. The farm steps
    (chickens, gravel, skeletons) stay out on purpose - the trek cannot wait on a mob that may
    never load.
    """
    return [step for step in _end_supply_steps(gs)
            if step in ("craft_bow", "craft_arrows")]


def _nether_bank_carried(gs: GameState) -> bool:
    """The banked trip kit, judged as *carried* rather than as "no step is pending".

    Historically this checked the bow, an item that could be unreachable (no spiders), so an
    unreachable bow would not block completion. Now the bow is optional, so this returns True:
    all required items are checked in `_all_nether_prep_steps`.
    """
    return True


def _expedition_prepared(gs: GameState) -> bool:
    """The trip is fully stocked - only the lighting is left.

    The diamond kit, every prep step banked and the deep food reserve met. A bed must be available
    either at hand or at the base (spawn point set). The frame must stand (`_portal_built`): 
    `_all_nether_prep_steps` reports an empty list both once every step is done *and* before the 
    prep window opens, so the frame is what tells a stocked trip apart from one still before its lull.
    """
    return (_gear_ready(gs) and _portal_built(gs) and (_bed_available(gs) or _bed_at_base(gs))
            and not _all_nether_prep_steps(gs)
            and _food_reserve_met(gs))


def _expedition_ready(gs: GameState) -> bool:
    """Whether the gate may be lit now.

    `_expedition_prepared` (the whole trip stocked, a bed at hand) and the spare pickaxe. No hour:
    `place_bed` lays the carried bed the very next tick, by day as well as by night, so no burning
    gate stands unused. `light_portal` requires this, so lighting is the last Overworld act: with
    the frame merely built, unlit, the bot can work at the base for as long as the prep takes
    without ever standing at an open gate. The hour it used to wait for cost run86 some 300
    `wait` ticks between a gate lit by day and the night its bed was held back for.

    The bed is laid *after* the gate lights, not before. The server lays a carried bed on the
    nearest flat two-block footprint, and beside an *unlit* frame that footprint is often the
    open 2x3 opening itself; `clear_portal` cannot remove it (the movement policy protects a bed
    from a route dig), so `light_portal` would answer `[PORTAL_NO_FRAME]` forever. With the gate
    lit the opening holds portal blocks and the bed falls on the ground beside the base instead.
    So the gate lights once a bed is *at hand*, and the bed is laid at once. After that the
    completion gate needs only the bed at the base.

    The chest at the base rides on this gate too (`_base_storage_ready`): a haul that stays in the
    pack is a haul a single blaze takes back, and the loop has no other place to put it. run220
    crossed at it181 with sixteen powder carried and no chest ever built, because `place_chest` was
    only ever an offer next to `enter_portal` and the crossing took the tick.

    The food emergency is the one case that lights without the spare pickaxe (`_starvation_cross_open`):
    a run that never had the second pickaxe would otherwise never reach the one food source its
    Overworld does not have, and the kit `_gear_ready` checks is what makes the crossing survivable
    whether it happens on purpose or by accident.
    """
    if _starvation_cross_open(gs):
        return _portal_built(gs) and _base_storage_ready(gs)
    return (_expedition_prepared(gs)
            and gs.inventory.get("diamond_pickaxe", 0) >= NETHER_PICKAXES
            and _base_storage_ready(gs))


def portal_lighting_blockers(gs: GameState) -> list[str]:
    """Why `light_portal` is not an offered move yet - the unmet lighting prerequisites, in plain words.

    The observer judges toward the phase's end state (a burning gate) but is shown only the
    candidate list, never the gate that deliberately withholds `light_portal`. Lacking that, it
    reads "the portal is never lit" as a loop and its note demands lighting - a move the planner
    correctly refuses while the trip is not stocked (live, the run258 loop: the observer flagged
    "portal must be lit" for ~40 ticks while the pack still held one diamond pickaxe of the two the
    crossing needs). Surfaced in the action record (`graph`) and read by the observer, this names
    the real next need so the critique can point at the candidate that clears it instead.

    Returns [] when the gate already burns, or before the frame build begins - until then the run
    is still phases away from lighting and the list would be noise, not a next step.
    """
    if _portal_lit(gs):
        return []
    if not (_portal_frame_started(gs) or _frame_complete_at_base(gs)):
        return []
    inv = gs.inventory
    out: list[str] = []
    if not _gear_ready(gs):
        out.append("diamond kit not complete and worn")
    if not _frame_complete_at_base(gs):
        out.append("portal frame unfinished")
    if gs.portal_blocked:
        out.append("a block sits in the portal opening")
    if not _has(inv, "flint_and_steel"):
        out.append("no flint and steel")
    if _all_nether_prep_steps(gs):
        out.append("nether prep steps still open")
    if not _food_reserve_met(gs):
        out.append("food reserve below the nether minimum")
    if not (_bed_available(gs) or _bed_at_base(gs)):
        out.append("no bed at hand or at the base")
    pk = inv.get("diamond_pickaxe", 0)
    if pk < NETHER_PICKAXES:
        out.append(f"spare diamond pickaxe missing ({pk}/{NETHER_PICKAXES})")
    if not _base_storage_ready(gs):
        out.append("base chest not ready")
    return out


# What stays in the pack while a chest stands open behind it.
#
# `JUNK_ITEMS` above is a blacklist, and a blacklist can only name the rubbish it already thought
# of: live, the pack held `oak_sapling`, `crying_obsidian`, `light_gray_wool`, `leather`,
# `stone_bricks` and `stone_brick_slab` - six slots, every one of them unusable, none of them on
# the list. The other half is that a blacklist only ever grows when someone notices, while a
# whitelist is the direction the problem runs in: anything *not* named here is surplus by default.
#
# So this is a whitelist, and it is deliberately conservative - every entry is an item that costs
# a slot to replace or a trip to fetch. The two rules that keep it from being dangerous:
#
#   * It only ever feeds `stow_surplus`, a deposit. Wrongly shedding puts the item in the chest,
#     a few blocks away and readable from the server's own database - not in a disposal pit.
#   * Away from the base the whitelist does not apply at all; `drop_junk` still goes by
#     `JUNK_ITEMS` alone, because a drop is not undoable.
KEEP_MATERIALS = frozenset({
    # Bauzeug. Cobblestone is capped at `NETHER_COBBLE` separately - one stack, one slot.
    "cobblestone", "stone", "diorite", "andesite", "granite", "tuff", "dirt", "coarse_dirt",
    "obsidian", "gravel", "sand", "clay",
    # Holz, als Brennstoff und als Bretter. `cook_food` burns a log per item.
    "oak_log", "birch_log", "spruce_log", "jungle_log", "acacia_log", "dark_oak_log",
    "oak_planks", "birch_planks", "spruce_planks", "planks",
    # Stationen und Werkzeug, die man nicht nachbauen kann, ohne die Kette zu verlieren.
    "crafting_table", "furnace", "chest", "bucket", "shield", "flint_and_steel", "bow",
    # Bogen und Pfeile.
    "arrow", "string", "feather", "flint", "stick",
    # The rod: the fourth food route's tool (docs/fishing-design.md), kept the way the bow above
    # is kept - not craftable again without string, and banked it is gone for good (the chest
    # read books edibles only). A rod stowed at the chest is a rod the pond never sees, and the
    # string that made it goes back into the hunt debt.
    FISH_ROD_ITEM,
    # Verarbeitetes und Erze.
    "iron_ingot", "gold_ingot", "copper_ingot", "diamond", "emerald", "lapis_lazuli",
    "coal", "charcoal", "redstone",
    # Nether-Vorbereitung. The bowl is the stew's container, and the Nether has no wood: a bowl
    # filed as surplus into the base chest is a pantry the trip cannot open, and re-crafting it
    # means walking back to a tree.
    "blaze_rod", "blaze_powder", "raw_gold", "raw_iron", "netherite_scrap", "ancient_debris",
    BOWL_ITEM,
    # The stew pantry. Raw mushrooms are not `EDIBLE`: they feed only through a bowl, and a stack
    # of each kind is two slots of food that regrows where it stands. Filed as surplus they end up
    # in the base chest, and no step withdraws them - the Nether has neither trees nor herds.
    "red_mushroom", "brown_mushroom",
    # The stronghold currency. A pearl banked in the chest is a pearl the eye chain cannot spend:
    # `craft_ender_eye` reads the pack, and no step withdraws pearls. run124 it53 filed the wave's
    # four pearls as surplus, and by it54 the bot was hunting endermen again with none in hand.
    "ender_pearl", "ender_eye",
    # Betten. The item is `white_bed`, not `bed` - writing `bed` here kept nothing and would have
    # filed the run's only bed as surplus, which is the exact failure this whitelist has to not
    # have. The wrong colours of *wool* are not kept, but a bed always is: it cannot be made
    # again without a sheep in reach, and the Nether prep stands down until one is laid.
    "white_bed", "red_bed", "blue_bed", "black_bed", "white_wool", "red_wool", "blue_wool",
    "black_wool",
})


def _arrow_mats_to_bank(gs: GameState) -> frozenset[str]:
    """Arrow-reserve materials that belong in the chest, not the pack, during the eye phase.

    The End arrow reserve (`_end_supply_steps`, `_arrows_pending`) stands down until the eyes are
    crafted (`_eyes_owed`), so until then feathers have no sink at all and only fill slots on the
    long Nether run - they belong banked, from where a later hunt rebuilds the reserve once the
    eyes stand. String follows the feathers, but only once a bed stands: its twelve-string price
    is owed before its three-per-bow price is. Flint keeps its place in the pack while the
    Overworld gate still owes an igniter (no `flint_and_steel` carried); once one is struck, flint
    too is clutter and joins the bank. Arrows themselves are never banked here: they are the one
    reserve material the chain does not re-craft, so a skeleton drop stays in hand for the End
    (user call, 2026-11-09).

    Empty once the eyes are in hand: from there the reserve is worked, and it wants its materials
    carried for the deterministic crafts.
    """
    if _eyes_owed(gs) <= 0:
        return frozenset()
    mats = {FEATHER_ITEM}
    # String serves the bed before it serves the bow, and the bed is owed early (`_string_goal`
    # wants twelve until one stands). Banked, a bed's string cannot be got back - the chest read
    # books edibles only - so string leaves the pack with the bed, never before it. The rod is
    # the same keep: while it is missing, its two string are the one open sink this window has
    # (the End chain stands down while the eyes are owed), and banking them is a one-way loss of
    # the rod's only reachable material (run307 it76 banked the run's incidental string while
    # the rod never assembled). String leaves the pack with the bed or with the rod - and only
    # then.
    if _bed_available(gs) and _has(gs.inventory, FISH_ROD_ITEM):
        mats.add("string")
    if _has(gs.inventory, FLINT_STEEL_ITEM):
        mats.add(FLINT_ITEM)
    return frozenset(mats)


def _kit_armour(gs: GameState) -> set[str]:
    """The carried armour a slot still stands on - the piece that keeps it covered.

    `held` in `_keep_in_pack` only sees what is *on* the body, so the best piece of a slot sitting
    in the pack is invisible to the whitelist and gets banked as surplus. `swap_to_gold_helmet`
    makes that the everyday shape: gold goes on for piglin neutrality, the diamond helmet waits in
    the pack, and `_gear_ready` counts it there. Banking it empties the slot, the chain rebuilds it
    from five ingots and five diamonds, and the next `stow_surplus` banks that one too. Live,
    run219: it104 stowed the diamond helmet, it111/113 crafted an iron and a diamond one, it121
    stowed both, it126/128 crafted both again - two full helmet sets burned in 25 ticks while the
    gate stood lit.

    Only the best piece per slot is kept, so the iron chestplate a worn diamond one replaces still
    goes to the chest.
    """
    out: set[str] = set()
    for slot in ("helmet", "chestplate", "leggings", "boots"):
        best, best_rank = None, 0
        for material, rank in _GEAR_RANK.items():
            name = f"{material}_{slot}"
            if rank > best_rank and (_worn(gs, name) or _has(gs.inventory, name)):
                best, best_rank = name, rank
        if best is not None and not _worn(gs, best):
            out.add(best)
    return out


def _keep_in_pack(gs: GameState) -> frozenset[str]:
    """`KEEP_MATERIALS`, plus everything the bot is wearing, holding or has decided to keep.

    Gear is not written out by hand: an item the bot has on or in hand is in this set whatever it
    is called, which is what keeps a whitelist from ever shedding the pickaxe it is mining with.

    Gear is read from *two* fields on purpose. `tool_meta` names the exact item, but it is empty
    whenever the inventory has not been parsed yet, and a whitelist that filed `diamond_pickaxe`
    as surplus in that state would bank the run's best pickaxe. `tools` maps class to tier and is
    always present, so `diamond` + `pickaxe` reconstructs the name. Either field alone is a hole.
    """
    held = {meta.get("item") for meta in list(gs.armor.values()) + list(gs.tool_meta.values())}
    held |= {f"{tier}_{cls}" for cls, tier in (gs.tools or {}).items()
             if tier and tier != "none"}
    keep = KEEP_MATERIALS | set(EDIBLE) | set(_GEAR_KEEP) | {n for n in held if n} | _kit_armour(gs)
    return keep - _arrow_mats_to_bank(gs)


def _surplus_besides_keep(gs: GameState, inv: dict[str, int]) -> list[str]:
    """Carried items that are neither on the whitelist nor worth naming twice.

    Only ever handed to the chest, never to the drop: the chest is three steps away and the
    server keeps its contents in its own database, so a wrong guess here costs one `withdraw`
    later. That asymmetry is the whole reason this function exists next to `JUNK_ITEMS` rather
    than replacing it.
    """
    keep = _keep_in_pack(gs)
    return [n for n in inv if inv.get(n, 0) > 0 and n not in keep and n not in JUNK_ITEMS]


def _go_home_wanted(gs: GameState) -> bool:
    """One reason-list for `go_home`, so the candidate gate and `resolve` cannot disagree.

    Two gates answering the same question differently is how a step gets offered and then refused
    on the same tick - and the refusal looks exactly like a dead end, which is what sends the loop
    to System 2 to explain itself. That is what happened to `craft_pickaxe_spare` in run53, and it
    was already true here for the crossing: `candidates` offered `go_home` when
    `_nether_departure_ready` held, while `resolve` knew only about `_base_steps_ready`.

    Four reasons, in the order they matter:
      some base step is waiting
      the Nether gate is lit and stocked, and the bot's next job only it can do standing there
      it is night and the bed is at the base
      wounded with nothing to heal on (`_cannot_heal`), so the base is the way out
    """
    # Never in the Nether. `base` is one field for both worlds, so its coordinates name a
    # different place down there - 778 m from where the bot actually stood, live, run70. The
    # Nether's way home is `leave_nether`, which crosses through the arrival portal; `navigate`
    # to an Overworld cell is not that, and the pathfinder "succeeds" at it because a path to
    # *some* Nether cell with those numbers exists. The same guard `_leave_portal_target` carries
    # for the same reason, written down there after run53.
    if _in_nether(gs):
        return False
    return (_base_steps_ready(gs) or _nether_departure_ready(gs)
            or (gs.phase == "night" and _bed_at_base(gs)) or _cannot_heal(gs))


def _base_leveling_wanted(gs: GameState) -> bool:
    """`flatten_home_base`: home, in daylight, at a lit gate, with raised blocks to dig.

    The reflex stacks defence scaffold during fights and a buried-and-raised base leaves stray
    terrain above ground level; neither is ever cleared, so the home ground turns lumpy and
    sometimes hides a tunnel mouth. The loop's footprint scan (`gs.raised_cells`,
    `Agent._scan_base_terrain`) lists exactly the removable cells, so the step is offered while
    there is something to level and drops out the moment the ground is flat. Gated on the lit gate
    so the base geometry is final (the frame build and its clearance steps own the tick before that),
    and on daylight only for now, to watch how it grips before it runs at night as well (user call,
    2026-10-30).
    """
    return (gs.base is not None and _at_base(gs) and _overworld(gs)
            and _portal_lit(gs) and gs.phase == "day" and bool(gs.raised_cells))


# A pad cell that is already open enough for a bed: the air variants plus the thin plants a
# placement replaces without a separate dig. Anything else in the cell is a block.
_PAD_OPEN = frozenset({"air", "cave_air", "void_air", "short_grass", "tall_grass",
                       "grass", "fern", "snow", "torch"})


def bed_pad_plan(base: tuple[int, int, int],
                 grid: dict[tuple[int, int, int], str]) -> list[tuple[int, int, int, str]]:
    """The cells `prepare_bed_pad` builds under the gate bed; empty when the ground holds it already.

    `grid` is the one `view_blocks box` read of the base footprint the leveling scan already makes
    (`perception.scan_base_box`), so the pad costs no extra look. Each of the three pad cells is
    read at feet level `by + 1`: open air over a solid block is a bed footprint and needs nothing;
    a block in the cell is dug (`"air"`, the same dig `clear_portal` and `flatten_home_base` use);
    an open cell with nothing under it is filled with cobblestone, the block the base is built from
    and the one the pack always holds. A cell holding something the dig whitelist will not touch -
    a chest, the obsidian frame, the bed itself - makes the whole row unusable and the next row is
    tried, so the bed is never planned onto a block the run cannot remove.
    """
    if base is None or not grid:
        return []
    bx, by, bz = base
    for row in BED_PAD_ROWS:
        plan = []
        for dx, dz in row:
            x, y, z = bx + dx, by + 1, bz + dz
            here = grid.get((x, y, z), "air")
            if here in FLATTEN_BLOCKS:
                plan.append((x, y, z, "air"))
            elif here not in _PAD_OPEN:
                break  # furniture or frame: this row cannot hold the bed
            elif grid.get((x, y - 1, z), "air") in _PAD_OPEN:
                plan.append((x, y - 1, z, BED_PAD_BLOCK))
        else:
            return plan
    return []


def _bed_pad_wanted(gs: GameState) -> bool:
    """`prepare_bed_pad`: a bed is owed at the gate and its planned ground is not yet flat.

    The same gate as the leveling step - home, daylight, lit gate - because the pad is built on the
    footprint scan that scan reads, and the bed only goes down beside a burning gate. The plan is
    empty when the three cells are already open over solid ground, so a base whose bed stands on
    level ground never digs at it; a fill needs the cobblestone to be in the pack, and a plan that
    cannot be carried out is not offered rather than refused every tick.
    """
    if not (gs.base is not None and _at_base(gs) and _overworld(gs)
            and _portal_lit(gs) and gs.phase == "day"):
        return False
    if not gs.bed_pad or not (_has(gs.inventory, "white_bed") or _bed_at_base(gs)):
        return False
    fills = sum(1 for cell in gs.bed_pad if cell[3] != "air")
    return fills <= gs.inventory.get("cobblestone", 0)


def _idle_off_base(gs: GameState) -> bool:
    """A bot with a base, standing off it, in the Overworld - the state the empty-candidate
    fallback walks home from, rather than letting `explore` march it to the horizon.

    `wait` holds an idle bot only *at* the base (`BASE_RADIUS` = 4 m). The moment a step drifts it
    off - a `collect_drops` a few metres out - the empty-candidate fallback used to flip to
    `explore`, which has no tether home: each frontier step pushed the bot further, `wait` never
    re-fired, and the base was lost (live run97 it163-193: a collect_drops to 10 m, then `explore`
    ratcheted 332 -> 652 m out and oscillated there to the run's end). Walking home lands the bot
    back where `wait` can hold it. Once a base exists, there is nothing in the Overworld worth
    walking *outward* for - the next phase waits at the gate the base holds - so home is right
    whenever the lull has run dry. The Nether is excluded: there the fallback `explore` is the
    march to the fortress, not wandering, so `_overworld` keeps this to the Overworld.

    The kit is deliberately *not* part of the test. Live, run218 it167-243: the shield broke in the
    blaze fight (46 of 336 uses left, gone on the next tick), `_gear_ready` requires a shield in the
    off-hand, and this predicate read it - so a bot 643 m from its base with a 36/36 pack and
    nothing nameable to shed was left with `explore` as its only candidate and walked an 11 m
    triangle until the iteration limit. A lost shield is exactly the reason to walk home: the
    furnace, the crafting table and the chest are all there. Night already keeps a defenceless bot
    from the long walk (`_defenceless_at_night`), and a home walk that keeps failing is stuck-listed
    like any other step, after which `explore` takes the tick.

    This is a second, narrower reason than `_go_home_wanted` and shared the same way: the fallback
    offers `go_home` exactly in this state and `resolve` accepts it exactly here, so the two gates
    cannot disagree. It is deliberately read only by the empty-candidate fallback, never added to
    the ordinary offer, so no non-empty candidate set the policy was trained on changes.
    """
    return gs.base is not None and not _at_base(gs) and _overworld(gs)


def _junk_carried(inv: dict[str, int]) -> list[str]:
    """Carried low-value blocks no recipe wants, in the fixed shedding order.

    The named list first, then the families (`JUNK_SUFFIXES`) in inventory order: a sapling is
    never planted and a banner never hung, so every colour of sapling, terracotta and banner is
    clutter wherever the bot stands - not only on the march, where the wider list used to apply.
    """
    out = [n for n in JUNK_ITEMS if inv.get(n, 0) > 0]
    out += [n for n in inv if inv.get(n, 0) > 0 and n.endswith(JUNK_SUFFIXES)
            and n not in JUNK_ITEMS]
    return out


def _hoard_surplus(gs: GameState, inv: dict[str, int]) -> list[dict[str, int]]:
    """Stacks carried far past their keep/cap; drop_item supports optional count.

    Diamonds with a purpose are never surplus: the cap knows how much one keeps wearing,
    not how much the next piece or the trip's second pickaxe still wants. Without the
    exception run77's `drop_junk` shed 123 diamonds onto the ground it then walked back
    to a stack over a cap that counts wearing, not goals.
    """
    out: list[dict[str, int]] = []
    goal_named = _diamond_reason(gs)
    for name, keep in HOARD_KEEP.items():
        cnt = inv.get(name, 0)
        if cnt > keep:
            out.append({"item_name": name, "count": cnt - keep})
    for name, cnt in inv.items():
        if cnt > HOARD_CAP and name not in HOARD_KEEP:
            if name == "diamond" and goal_named:
                continue
            # In the Nether the surplus is the crossing: `navigate` bridges a lava sea one
            # carried block per metre, and the exit walk is staged in hops of up to
            # `NETHER_EXIT_STAGING_DISTANCE`. Shedding the bridge down to the general cap is how
            # run290 ended 108 m from its gate, standing on a bridge it could not extend.
            keep = NETHER_BRIDGE_KEEP if name == SCAFFOLD_BLOCK and _in_nether(gs) else HOARD_CAP
            if cnt > keep:
                out.append({"item_name": name, "count": cnt - keep})
    return out


def _bank_surplus_food(gs: GameState, inv: dict[str, int]) -> list[dict[str, int]]:
    """Provisions the pack carries above `FOOD_BANK_KEEP`, for the chest.

    Food is the one surplus a death makes unrecoverable: the pack goes on the ground, the chest
    does not. `_keep_in_pack` names every edible, so `_surplus_besides_keep` never offers one and
    `drop_junk` can never shed food - this is the chest-only counterpart, and it is bounded by a
    *total* count: two kinds of meat do not keep `FOOD_BANK_KEEP` of each, which is what a
    name-based keep set would otherwise do.

    Raw cuts go first. They cook into the better meal, so the pack eats what is already cooked
    before the chest has to give a portion back; the count is what the reserve measures, so the
    split changes nothing about the gate.
    """
    surplus = _provision_count(inv) - FOOD_BANK_KEEP
    if surplus <= 0:
        return []
    out: list[dict[str, int]] = []
    left = surplus
    for name in sorted((n for n in inv if n in PROVISIONS and inv.get(n, 0) > 0),
                       key=lambda n: (n not in COOKED, -int(inv[n]), n)):
        if left <= 0:
            break
        take = min(int(inv[name]), left)
        if take > 0:
            out.append({"item_name": name, "count": take})
            left -= take
    return out


def _spare_gear(gs: GameState, inv: dict[str, int]) -> list[str]:
    """Carried tools and armour below the best the bot already carries, wears or holds.

    The pack fills with the kit the chain upgraded through (wooden/stone/iron picks, an iron
    sword and iron armour once the diamond set is on). No recipe here wants them and
    `_junk_carried` cannot see them, so a full pack of nothing else never sheds. The "best"
    counts carried, worn and held gear, so the bot only drops pieces a strictly better one
    replaces, and `_GEAR_KEEP` (the gold helmet) is never dropped.
    """
    out: list[str] = []
    for kinds, held in ((_TOOL_KINDS, gs.tools), (_ARMOR_KINDS, {})):
        for kind in kinds:
            best = 0
            for material, rank in _GEAR_RANK.items():
                name = f"{material}_{kind}"
                if (inv.get(name, 0) or _worn(gs, name)
                        or held.get(kind) == material):
                    best = max(best, rank)
            for material, rank in _GEAR_RANK.items():
                name = f"{material}_{kind}"
                if rank < best and name not in _GEAR_KEEP and inv.get(name, 0):
                    out.append(name)
    return out


def _pack_clutter(gs: GameState, inv: dict[str, int]) -> list[str]:
    """Whole stacks whose only use the pack has already covered.

    A slot opens only when a stack is emptied: 19 of 22 wool dropped leaves 3 wool in one slot, so
    a keep count cannot clear a pack of thirty small stacks. Live, run195 it441-443: 36/36 slots,
    nothing on `JUNK_ITEMS`, nothing above `HOARD_CAP`, nothing of a worse tier - `drop_junk` had
    no name to give and every slot-needing action answered `[INVENTORY_FULL]`.
    So the shed asks the other question: is the thing this stack is *for* already in the pack?
    A bed laid makes every wool clutter - except the one colour a still-owed stronghold respawn bed
    is paid in, kept through the march (`_bed_wool_owed`); a built bow and a full arrow reserve make
    feathers, string and the flint behind them clutter; a flint and steel in hand closes the gravel
    dig.
    """
    out: list[str] = []
    bed_laid = gs.bed_pos is not None or any(n.endswith("_bed") for n in inv if inv.get(n, 0))
    if bed_laid:
        kept = _bed_wool_owed(gs, inv)
        out += [n for n in inv if n.endswith("_wool") and inv.get(n, 0) > 0 and n != kept]
    # Feathers, string and flint are clutter only once the End reserve they feed is finished: a
    # full arrow stack *and* the spare bow. At `NETHER_ARROWS` (16) the shed threw away the
    # materials the other 112 arrows were made of.
    if _bows_held(gs) >= END_BOWS and inv.get(ARROW_ITEM, 0) >= END_ARROWS:
        out += [n for n in ("feather", "string", "flint") if inv.get(n, 0) > 0]
    if _has(inv, "flint_and_steel") and inv.get("flint", 0) >= FLINT_GRAVEL:
        out += [n for n in inv if n == "gravel" and inv.get(n, 0) > 0]
    return out


def _droppable(gs: GameState, inv: dict[str, int]) -> bool:
    """What may go on the ground: named junk, spare gear, a crossed cap. Never the whitelist.

    The one-way rule of `KEEP_MATERIALS` - it feeds `stow_surplus` and nothing else - is not a
    preference, it is what makes the whitelist safe. A wrongly shed item lands in a chest three
    steps away and costs one `withdraw`; the same item dropped is gone for good. So the gate that
    offers `drop_junk` has to name exactly the items its resolve will name, and the whitelist is
    not among them.
    """
    return bool(_junk_carried(inv) or _spare_gear(gs, inv) or _pack_clutter(gs, inv)
                or _hoard_surplus(gs, inv))


def _sheddable(gs: GameState, inv: dict[str, int]) -> bool:
    return bool(_junk_carried(inv) or _hoard_surplus(gs, inv) or _spare_gear(gs, inv)
                or _pack_clutter(gs, inv)
                or _surplus_besides_keep(gs, inv) or _bank_surplus_food(gs, inv))


def _combat_blocks_carried(inv: dict[str, int]) -> int:
    """How many blocks the bot can scaffold a fight with (`COMBAT_SCAFFOLD_BLOCKS`).

    The server builds a defensive roof out of these while fighting, and refuses the engagement with
    `[COMBAT_BUILD_MATERIALS_MISSING]` when too few are carried. Netherrack counts as readily as
    cobblestone, so the Nether stock and the Overworld stack are summed together.
    """
    return sum(int(inv.get(name, 0)) for name in COMBAT_SCAFFOLD_BLOCKS)


def _scaffold_stack(gs: GameState) -> int:
    """How many blocks the next route can place - the one item the server selects.

    The server's pathfinder does not choose the biggest stack: `preferredScaffoldItem` walks
    `navigation.scaffold_blocks` in its preference order and takes the first name the bot carries,
    and the search's scaffold budget is that item's count alone. A pack of 2 netherrack, 16
    smooth_basalt and 15 soul_sand can place two blocks on a route, not thirty-three - so a hop
    aimed past two metres of air is a search that gives up, not a walk that starts (live, run290
    it44-47: 51, 32 and 19 netherrack against hops of 120, 60 and 30 m, three
    `[NAVIGATION_STOPPED]` timeouts and a body that never moved).
    """
    inv = gs.inventory or {}
    for name in SCAFFOLD_POLICY_BLOCKS:
        count = int(inv.get(name, 0))
        if count:
            return count
    return 0


def _bridge_short(gs: GameState) -> bool:
    """Whether the exit walk was refused for want of blocks.

    A hop is a bridge: one carried block per metre of air it crosses, and the pathfinder can only
    place the one item it selects (see `_scaffold_stack`). Live, run290 it47: the body stood at
    (115,49,34) with 19 netherrack, the hop aimed 30 m off, and the search's closest node was
    (96,49,34) - exactly nineteen blocks away. The pack, not the terrain, was the shortage.

    The rule waits for that evidence - a hop the ground has already refused - because most of the
    Nether is solid floor and a wave that digs for a gap it was never stopped by is a wave that
    stopped hunting.
    """
    if gs.pos is None or gs.nether_hop_repeats < 1:
        return False
    cell = _exit_cell(gs)
    if cell is None:
        return False
    span = math.dist((gs.pos[0], gs.pos[2]), (cell[0], cell[2]))
    return _scaffold_stack(gs) < min(NETHER_BRIDGE_KEEP, span)


def _chest_ready(gs: GameState) -> bool:
    """A chest has been placed at the base (its coordinates are remembered)."""
    return gs.chest_pos is not None


def _base_storage_ready(gs: GameState) -> bool:
    """Whether the base can bank what a Nether trip brings home.

    The chest at the gate is the only place the haul survives a death down there: one step empties
    the pack, and everything the trip paid for goes with it. Live, run220: the gate lit at it181 and
    the bot crossed on that same tick with sixteen blaze powder in the pack and no chest ever
    placed - `place_chest` sat on the offer beside `enter_portal` and the crossing took the tick.
    Two escapes keep the gate from pinning the run on ground that will not hold a chest: the
    ground's own refusal (`chest_blocked`, `[PLACE_NO_SUPPORT]`), and a base whose every candidate
    cell is already taken or refused, where no chest can stand at all. A third covers the material:
    the eight planks a chest costs come only from `get_wood`, and once the loop has turned that off
    because the loaded world holds no logs, the chest can never be made and a gate waiting for it
    would hold the run shut until the iteration budget ran out.
    """
    return (_chest_ready(gs) or gs.chest_blocked or _chest_site(gs) is None
            or ("get_wood" in gs.stuck_labels and _plank_units(gs.inventory) < CHEST_PLANKS))


def _chest_network(gs: GameState) -> list[tuple[int, int, int]]:
    """Every chest cell the base keeps: the main one first, then the overflow in order."""
    cells: list[tuple[int, int, int]] = []
    if gs.chest_pos is not None:
        cells.append(tuple(gs.chest_pos))
    for cell in gs.extra_chests:
        c = tuple(cell)
        if c not in cells:
            cells.append(c)
    return cells


def _storage_target(gs: GameState) -> tuple[int, int, int] | None:
    """The network chest that should hold the next deposit: the first one the server has not
    already called full. `None` means the network is full through -- a deposit anywhere in it
    would only earn the same `[CONTAINER_BATCH_INCOMPLETE]` again, and the relief builds
    another chest instead of pouring into closed lids.
    """
    full = set(gs.chests_full)
    for cell in _chest_network(gs):
        if cell not in full:
            return cell
    return None


def _storage_reachable(gs: GameState) -> bool:
    """Whether the network's next roomy chest stands within deposit reach of the bot.

    `stow_surplus` works a chest where it stands (`_near_cell`, not the base anchor), so a
    surplus this close is stored now - and is no reason to walk to the base. run82 ran 481
    `go_home` and `stow_surplus` walks between (-45,71,15) and (-43,71,21), every one "ok"
    and walking, a 35-slot pack never shed a block: the deposit was only ever offered at the
    base anchor, while the chest it walked to stood outside that anchor's radius.
    """
    target = _storage_target(gs)
    return target is not None and gs.pos is not None and _near_cell(gs, target)


def _shed_owed(gs: GameState, inv: dict[str, int]) -> bool:
    """Whether a near-full pack owes the roomy chest its surplus before the next trip out.

    The same condition that calls the bot home (`_base_steps_ready`'s surplus clause), so a
    step that walks away from the base must not be offered while it holds: run84 walked
    `mine_obsidian` 27 blocks down to the lava at a full 36/36 pack, `go_home` called it straight
    back on the surplus before the pour, and at the base Laya chose the walk down again over
    `stow_surplus` - a `navigate` that succeeds every time, so no guard ever counted it.
    """
    return (_chest_ready(gs) and gs.slots_used >= INVENTORY_NEAR_FULL
            and _sheddable(gs, inv) and not _storage_full(gs))


def _storage_full(gs: GameState) -> bool:
    """Whether every chest standing at the base the server has declared full."""
    network = _chest_network(gs)
    return bool(network) and all(cell in set(gs.chests_full) for cell in network)


def _chest_candidates(gs: GameState) -> list[tuple[int, int, int]]:
    """Every cell around the base anchor a chest could stand on, the layout's own cell first.

    The candidates march behind the base in +z, past the furnace, the smoker and the frame
    plane; a cell that already has a chest, a bed or the frame's obsidian on it is skipped, as
    is one the ground refused a chest at (`[PLACE_NO_SUPPORT]`, kept per cell so the whole
    chain stays open -- the main ground's refusal is that, a bed the frame cannot use is this).
    A cell the ground refused *and* cannot clear is skipped too: `make_room` digs a cell to free
    it, but a bed there stays (see `UNDIGGABLE_BLOCKS`), so naming it again is a refusal per
    tick. Live, run154: the gate bed covered the layout's own chest cell (-31,71,172), and the
    first chest was named by coordinate rather than from this list - six
    `[PLACE_TARGET_OCCUPIED]` ticks and two digs at a block the movement policy will not break.
    """
    if gs.base is None:
        return []
    bx, by, bz = gs.base
    taken = set(_chest_network(gs))
    taken.update(_bed_cells(gs))
    taken.update(hit.pos for hit in gs.resources.get("obsidian", []))
    for station in (gs.furnace_pos, gs.smoker_pos):
        if station is not None:
            taken.add(tuple(station))
    taken |= set(gs.overflow_skip)
    taken |= set(gs.placement_refused)
    if gs.blocked_cell is not None:
        # The server refused this exact cell and named a diggable block in it: `make_room` clears
        # it, but naming it again before that dig has run is one `[PLACE_TARGET_OCCUPIED]` per tick
        # (live, run223 it305-331). Keep it out of the picker until the dig frees it; a cell that
        # cannot be cleared is already in `placement_refused` above.
        taken.add(tuple(gs.blocked_cell))
    return [(bx + dx, by + 1, bz + dz)
            for dx, dz in (CHEST_SITE_FIRST,) + STORAGE_SITES
            if (bx + dx, by + 1, bz + dz) not in taken]


def _chest_site(gs: GameState) -> tuple[int, int, int] | None:
    """The cell the next chest of the network goes on, or None once none can stand.

    With no chest up yet this is the base's own cell; with one, that cell is in the network and
    the picker moves on to the first free candidate. The first chest and the overflow share one
    picker on purpose: the bed the gate sleep lays is placed by the server on the footprint the
    bot is standing on, so the layout's cell is not known to be free until the bed is down.
    """
    cells = _chest_candidates(gs)
    return cells[0] if cells else None


def _overflow_site(gs: GameState) -> tuple[int, int, int] | None:
    """A cell for the next overflow chest, or None once none can stand.

    The main chest's cell is part of the network, so it is already taken out of the candidates.
    """
    return _chest_site(gs)


def _overflow_buildable(gs: GameState) -> bool:
    """Whether a second base chest can still be raised to relieve a full network.

    A cell to stand it on, and the means to make one: a chest already in the pack, the eight planks
    a craft costs, or the wood to cut them (`get_wood` not yet given up on). The ground's refusal
    (`chest_blocked`) and a world out of trees are the two escapes that keep a full network from
    deadlocking the run - the same shape `_base_storage_ready` gives the first chest.
    """
    inv = gs.inventory
    if gs.chest_blocked or _overflow_site(gs) is None:
        return False
    if _has(inv, CHEST_ITEM) or _plank_units(inv) >= CHEST_PLANKS:
        return True
    return "get_wood" not in gs.stuck_labels


def _powder_needs_securing(gs: GameState) -> bool:
    """Unbanked blaze powder at the base that a chest could hold, with the network full through.

    The pearl wave exists to keep the hard-won blaze haul out of the enderman hunt, where one death
    drops the whole pack and re-runs the fortress trip. Live, run255 it298+: sixteen powder rode the
    base while the only chest stood full, `drop_junk` shed junk past it, and the next crossing would
    have carried the powder down unbanked - the very loss the waves were built to prevent.
    `stow_blaze_powder` cannot deposit into a full network, so this holds the crossing until an
    overflow chest has made room.

    False - and so no hold, no deadlock - when the powder is already safe (`powder_stowed`), is the
    next eye the pack can spend (`_powder_is_eye_fuel`, the run126/run212 case the phase gate keeps
    open), the network still has room (`stow_blaze_powder` owns that deposit), or no second chest can
    be built at all (`_overflow_buildable`).
    """
    inv = gs.inventory
    if not _overworld(gs) or _blaze_powder(inv) <= 0:
        return False
    if gs.powder_stowed or _powder_is_eye_fuel(gs):
        return False
    if not _chest_ready(gs) or not _storage_full(gs):
        return False
    return _overflow_buildable(gs)


def _near_cell(gs: GameState, cell: tuple[int, int, int],
               reach: float = STORAGE_REACH) -> bool:
    """Whether the bot stands over a cell's centre close enough to work it directly.

    A chest's cell sits at the bot's feet level (`by + 1` is the floor the bot walks on), so the
    height test is loose -- a chest one step up a ledge is still in reach of the lid.
    """
    if gs.pos is None:
        return False
    cx, cy, cz = cell
    return (abs(gs.pos[0] - (cx + 0.5)) <= reach and abs(gs.pos[2] - (cz + 0.5)) <= reach
            and abs(gs.pos[1] - cy) <= 2.5)


def _banked_stores(gs: GameState) -> list[tuple[tuple[int, int, int], dict[str, int]]]:
    """The provisions each network chest holds, as `[(cell, {item: count}), ...]`.

    The main chest leads the list -- it is where the bot stands most of the time -- and junk
    stays out of it the same way `_banked_provisions` keeps it out of the aggregate: a store of
    rotten flesh alone is not a larder, and a `take` that walks to fetch it is the round trip
    `stow_surplus` would immediately undo.
    """
    stores: dict[tuple[int, int, int], dict[str, int]] = {}
    for entry in (gs.banked_stores or ()):
        try:
            cell, name, count = entry
            cell = tuple(int(v) for v in cell)
            count = int(count)
        except (TypeError, ValueError):
            continue
        if count > 0 and name in PROVISIONS:
            stores.setdefault(cell, {})[name] = stores.setdefault(cell, {}).get(name, 0) + count
    ordered: list[tuple[tuple[int, int, int], dict[str, int]]] = []
    if gs.chest_pos is not None and tuple(gs.chest_pos) in stores:
        main = tuple(gs.chest_pos)
        ordered.append((main, stores.pop(main)))
    ordered.extend((cell, counts) for cell, counts in stores.items())
    return ordered


def _furnace_site(gs: GameState) -> tuple[int, int, int] | None:
    """The cell the base furnace goes on, or None when the layout cannot name one.

    One block out from the base on the side opposite the chest, clear of the portal's frame
    plane (which runs along z == bz). The one refusal is a placed bed on that exact cell: the
    placement would answer `[PLACE_TARGET_OCCUPIED]` and `make_room` would dig the respawn bed
    away. A cell this refuses is not the end of the furnace - `_furnace_args` then names no
    coordinates at all and the server stands the oven on a cell around the body.
    """
    if gs.base is None:
        return None
    bx, by, bz = gs.base
    cell = (bx, by + 1, bz - 1)
    if any(hit.pos == cell for hit in gs.resources.get("white_bed", [])):
        return None
    return cell


def _furnace_args(gs: GameState) -> dict | None:
    """The `place_block` arguments for the base furnace: the layout's cell, or no cell at all.

    The cell one block out from the base is the one the layout wants, but the ground beside the
    base decides: live, runs 86, 99, 103-110, 148 and 149 answered `[PLACE_NO_SUPPORT]` there -
    no solid block touches it, so the furnace can never stand on it and the run lost its permanent
    oven for the whole run. Once that cell is refused the loop stops naming one: `place_block`
    without coordinates picks the nearest clear, dry, supported cell around the body, the same
    choice the temporary workstation already makes. Two things bound that attempt. The open frame
    is the one cell the server must not take: while the gate is unlit the six interior cells of
    the portal are air, and a furnace standing in one of them closes the gate for good, so the
    cellless attempt waits for the gate to burn. And a bed on the layout's cell is no longer a
    refusal at all - the server never chooses an occupied cell, so the respawn bed stays where it
    is and the furnace simply stands next to it.
    """
    if gs.furnace_site_refused and not _portal_lit(gs):
        return None
    cell = None if gs.furnace_site_refused else _furnace_site(gs)
    if cell is None:
        return {"block_name": "furnace"}
    fx, fy, fz = cell
    return {"block_name": "furnace", "x": fx, "y": fy, "z": fz}


def _furnace_worth_placing(gs: GameState) -> bool:
    """Whether standing the carried furnace at the base is the next thing to do there.

    One predicate for both halves of that job, so the two cannot disagree. `candidates` offers
    `place_furnace` at the base and `go_home` away from it; `_base_steps_ready` separately owes
    the walk home. Those were two independent copies of the same question, and they answered it
    differently: `go_home` fired on the first condition, `place_furnace` on the second, so the bot
    was walked home for a step that was then never offered - 341 of 377 records carrying a furnace
    and not one `place_furnace` to show for it (live, run53).

    The furnace is an optimisation, not a requirement: `_smelt_args` falls back to a temporary
    workstation, so cooking and smelting work anywhere with the carried furnace. That is why the
    window is the lull (`_nether_idle`) - before it the bot is busy with the chain - and why it
    needs no second gate: a walk home is owed exactly when the placement can follow it.

    The walk home is an Overworld walk. `_nether_idle` holds down in the Nether too - the kit is
    done and the frame stands - and there the away-from-base half of the offer named `go_home`,
    which `resolve` refuses on the same tick (`_go_home_wanted`: "Never in the Nether"). Live,
    run162 it164-194: every Nether tick carried the carried furnace's `go_home`, 31 ticks deferred
    on it, and 38 went to System 2 to explain an offer that could not be resolved. The furnace
    belongs at the base, so the whole step is `_overworld`.
    """
    inv = gs.inventory
    return (_nether_idle(gs) and _overworld(gs) and gs.base is not None and not _furnace_ready(gs)
            and not gs.furnace_blocked and _has(inv, "furnace")
            and _furnace_args(gs) is not None)


def _furnace_ready(gs: GameState) -> bool:
    """A furnace stands at the base (its coordinates are remembered).

    When it does, `smelt_item` gets the furnace's coordinates and never places a temporary
    workstation, so the same furnace is reused instead of being set up and torn down on every
    `cook_food`/`smelt_gold` call (live: the bot visibly tore the furnace down between batches).
    """
    return gs.furnace_pos is not None


def _furnace_room(gs: GameState, item: str | None = None, count: int = 1) -> bool:
    """Whether the pack has a free slot for the output `smelt_item` has to recover.

    A smelt that completes with no room leaves its cooked output stuck in the furnace (live,
    run26), and a furnace with pre-existing output refuses the next insert forever. Requiring a
    free slot keeps a cook from stranding itself; when the pack is full the loop sheds
    (`stow_surplus`/`drop_junk`) first.

    Named with the item it feeds, the test is not simply "a slot is free": the input leaves the
    pack before the output comes back, so a smelt that empties the stack it is made of opens the
    very slot its output lands in. Live, run218 it167-243: 36 of 36 slots, one raw iron, nothing
    on any junk list and nothing above a cap - `_furnace_room` read False, `smelt_iron` was never
    offered, the ingot a shield needs was never smelted, and with no shield `_gear_ready` stayed
    false for 77 ticks, closing both the crossing and the walk home.
    """
    if gs.slots_used < INVENTORY_SLOTS:
        return True
    return item is not None and 0 < int(gs.inventory.get(item, 0)) <= max(1, int(count))


def _smelt_room(gs: GameState, item: str, capacity: int | None = None,
                wanted: int | None = None, batch: int = SMELT_BATCH) -> bool:
    """`_furnace_room` for one named smelt, sized exactly as the resolve will size it.

    The count is the one `resolve` will request - the carried stack, the fuel's furnace capacity,
    and how much of the output the run still wants - so the offer never opens a smelt the action
    then has to refuse. `batch` is the resolve's per-action cap: `SMELT_BATCH` for ore, the larger
    `COOK_BATCH` for food, passed by the caller so the two stay in step.
    """
    carried = int(gs.inventory.get(item, 0))
    if carried <= 0:
        return False
    count = min(carried, batch)
    if capacity is not None:
        count = min(count, capacity)
    if wanted is not None:
        count = min(count, wanted)
    return _furnace_room(gs, item, count)


def _gold_smelt_room(gs: GameState) -> bool:
    """Room for the gold smelt, sized exactly as `smelt_gold` sizes its count."""
    inv = gs.inventory
    fuel = _furnace_fuel(inv)
    if fuel is None:
        return False
    wanted = max(0, _gold_ingots_wanted(gs) - inv.get(GOLD_INGOT, 0))
    return _smelt_room(gs, RAW_GOLD, fuel[1], wanted)


def _cooking_station(gs: GameState) -> tuple[int, int, int] | None:
    """The cell food is cooked at: the furnace standing at the base, and nothing else.

    A smoker would cook food twice as fast, and the base layout has room for one beside the
    furnace - but the host's `smelt_item` opens a *furnace* window and answers
    `[FURNACE_NOT_PRESENT] The exact station cell contains smoker, not a furnace` for any other
    block (live, run288 it123/it126: the loop built the smoker it had planned for, then cooked
    twice into it and got refused both times). Naming the smoker's cell is therefore a refusal
    per cook, and the only station the action can open is the furnace.

    `smoker_pos` still tracks a smoker that stands, because it is a block the base plan has to
    keep clear of - it just never cooks in it.
    """
    if not _at_base(gs):
        return None
    return gs.furnace_pos


def _cooking_reach(gs: GameState) -> bool:
    """Where a cook can actually run: standing at the base with a station standing there, or
    carrying the furnace. The same options `resolve` will bind, one rule for offer and binding.

    run78: eight `cook_food` in a row ran into the server's `[WORKSTATION_NOT_CARRIED]`.
    `_furnace_ready` answers "a furnace stands at the base" even when the bot is 200 m out on a
    hunt and carries nothing - but `_smelt_args` names the station's cell only where the body
    stands at it, and otherwise asks for a *temporary* workstation, which is a carried furnace.
    """
    return _has(gs.inventory, "furnace") or _cooking_station(gs) is not None


def _smelting_reach(gs: GameState) -> bool:
    """The same distinction for ore: a smoker would refuse raw iron, so only the furnace counts."""
    return _has(gs.inventory, "furnace") or (_at_base(gs) and gs.furnace_pos is not None)


def _smelt_args(gs: GameState, item_name: str, count: int, fuel_name: str,
                station: tuple[int, int, int] | None = None) -> dict:
    """The `smelt_item` arguments: the cell of the station that suits this input, or a portable one.

    With a station standing at the base *and the bot standing there too*, the call names its exact
    cell and reuses it; otherwise the carried furnace is placed and recovered for this one call.

    Both conditions, not one. Knowing the cell is not the same as standing at it, and naming a
    furnace 190 m away sends the cook to a target the bot has no reason to walk to: live, run58, a
    `cook_food` at `(357,70,362)` with `furnace_pos` `(229,62,222)` in the state - a smelt aimed at
    the base from the far side of the map, answered ok. The temporary workstation is the branch that
    was always there and always worked, so away from the base it is simply the right one.

    `station` is passed rather than inferred so the caller states which block the input belongs
    in: ore and food both go into the furnace, and a cell that is not one is refused by the host
    before the smelt ever starts.
    """
    args: dict = {"item_name": item_name, "count": count, "fuel_item_name": fuel_name}
    if station is None:
        station = gs.furnace_pos if _at_base(gs) else None
    if station is not None and _at_base(gs):
        fx, fy, fz = station
        args.update({"x": fx, "y": fy, "z": fz})
    else:
        args["temporary_workstation"] = True
    return args


def _obsidian_within_reach(gs: GameState) -> bool:
    """Obsidian close enough to mine: what the last water pour formed lies at the bot's feet."""
    hit = gs.resource_nearest("obsidian")
    return hit is not None and hit.distance <= OBSIDIAN_REACH


def _within_reach(gs: GameState, hit, reach: float) -> bool:
    """Whether the bot stands within `reach` of a `view_blocks` hit (needs a known position)."""
    return gs.pos is not None and _dist(gs.pos, hit.pos) <= reach


# The four horizontal steps around a lava cell: the bucket clicks a solid block *beside* the
# pour target, so only a lateral neighbour can be the stance the bot pours from.
_LATERAL = ((1, 0, 0), (-1, 0, 0), (0, 0, 1), (0, 0, -1))


def _is_pour_cell(h: BlockHit, sources: set[tuple[int, int, int]]) -> bool:
    """A lava cell the carried water can actually turn into obsidian.

    Open above, standing on solid ground, and touching a lava source laterally. This is the same
    test `_lava_pour_target` applies; the walk uses it too so it aims at a cell that can be
    poured on rather than at whatever flow happens to be nearest.
    """
    return (h.above in AIR_NAMES and h.below not in (None, "lava") and h.below not in AIR_NAMES
            and any((h.x + dx, h.y, h.z + dz) in sources for dx, _, dz in _LATERAL))


def _lava_retired(gs: GameState, hit: BlockHit) -> bool:
    """Whether the pool this lava cell belongs to has been retired for a while.

    `_note_lava_tries` (graph) books a walk that ended without obsidian, per pool. Retired is
    keyed by the stance cell, so the test groups by `LAVA_POOL_RADIUS` -- the same radius the
    server uses to call lava one pool and the walk uses to remember a body it stood beside.
    """
    return any(_dist(hit.pos, r) <= LAVA_POOL_RADIUS for r in gs.lava_retired)


def _lava_pour_target(gs: GameState) -> BlockHit | None:
    """The nearest lava cell the carried water can actually turn into obsidian, or None.

    Three rules, each paid for live on the surface pond:
      * The water must meet a lava *source* (`level == 0`); flowing lava yields cobblestone.
        Pouring straight *into* a source deletes it, so the target is a lava cell *beside* a
        source -- the poured water then flows onto the source and makes obsidian.
      * The bucket clicks a solid block beside the target cell, so a target over lava or air
        answers `[BUCKET_NO_FACE]`; its `below` must be solid (no air variant and not lava).
      * The cell must be open above: `above` is one of the server's air variants, since
        `cave_air` under an overhang is as good as open `air`. Requiring exactly `"air"` threw
        every cave source away and the run never offered `mine_obsidian` at all (live, from-zero
        run: both lava sources in scan reach sat under `cave_air`, so the bot wandered the
        surface with `explore` alone while the portal chain waited for obsidian).
    Cells the server already refused (`gs.pour_skip`) are passed over, so a stopped-up pond
    does not starve the run of the lava lake further off.
    """
    hits = gs.resources.get("lava") or []
    if not hits:
        return None
    sources = {h.pos for h in hits if h.level == 0}
    if not sources:
        return None
    for h in hits:  # already nearest first
        if h.pos in gs.pour_skip or not _is_pour_cell(h, sources):
            continue
        if _lava_retired(gs, h):
            continue
        # A source whose every walkable stance the server already refused has no footing to
        # pour from (see `_pour_stance`), so the search moves to the next source -- the same
        # move `pour_skip` makes for a refused pour. A cell within pouring reach is poured at
        # directly, so it is not passed over.
        if not _within_reach(gs, h, POUR_REACH):
            options = _stance_options(gs, h)
            if options and all(o in gs.stance_skip for o in options):
                continue
        return h
    return None


def _lava_cast_pool(gs: GameState) -> BlockHit | None:
    """The nearest lava *source* the server's own cast process can work on, or None.

    `_lava_pour_target` needs a cell the bot can see and reach with the bucket: open above, solid
    under, laterally touching a source. A pool under a lid fails all three, and the run then has no
    way to make obsidian at all (live, run148: the only level-0 source in the scan sat at
    (-160, 21, -86) with `above=stone`; `approach_lava` walked 50 ticks to level-2 and level-8
    flows that can never form obsidian while the frame still owed ten blocks).

    The server does not need that cell. `CastTargets.scan` finds every lava source within
    `LOADED_SEARCH_RADIUS = 64` of the feet -- the same radius this scan reads -- and
    `castOntoPool` breaks up to `EXPOSING_BREAKS = 3` blocks of cap to open a sight line before it
    pours. So a source in the listing is a pool the dig can open by itself, and the step hands the
    whole job to it.
    """
    for h in gs.resources.get("lava") or []:  # already nearest first
        if h.level == 0 and not _lava_retired(gs, h):
            return h
    return None


def _stance_options(gs: GameState, target: BlockHit) -> list[tuple[int, int, int]]:
    """The cells to stand in to pour into `target`: *on top of* a lateral neighbour.

    The bucket clicks a solid block *beside* the pour target, so only a lateral neighbour can be
    the stance the bot pours from. Lava neighbours are skipped: the bot may not stand there, and
    there is nothing to stand on either.
    """
    lava = {h.pos for h in (gs.resources.get("lava") or [])}
    return [(target.x + dx, target.y + 1, target.z + dz)
            for dx, _, dz in _LATERAL
            if (target.x + dx, target.y, target.z + dz) not in lava]


def _at_pour_stance(gs: GameState, target: BlockHit) -> bool:
    """Whether the bot's feet are on a cell the carried bucket can actually reach.

    The server decides a pour with one ray (`pourAim`, `USE_RAY_REACH = 4.5`): it stops at the
    first solid face in reach and the liquid lands in the cell in front of that face. Standing on
    the block beside the target is the stance that answers it. The eye sits 1.62 above the feet,
    so the ray from it to the top face of the block under the target leaves the neighbour's column
    1.31 blocks above the target's floor -- clear of that block's ceiling -- and lands in the
    target cell. One cell further out the same ray meets the neighbour's *top* face instead, and
    the pour answers `[BUCKET_NO_FACE]`: live, run160 it7-14, the bot stood two cells short of
    the stance and spent four ticks on that refusal while the frame still owed eight blocks.

    The feet may also be at the target's own level, in the open pocket beside it: the ray then
    descends 1.62 over one block and reaches the same floor face. That is the footing the run160
    pour at (365, 36, 362) succeeded from.
    """
    if gs.pos is None:
        return False
    fx, fy, fz = _cell(gs.pos)
    dx, dz = abs(fx - target.x), abs(fz - target.z)
    return max(dx, dz) == 1 and fy in (target.y, target.y + 1)


def _pour_stance(gs: GameState, target: BlockHit) -> tuple[int, int, int] | None:
    """The cell to stand in to pour into `target`: *on top of* a lateral neighbour.

    Standing at the target's own height is what the live lake pour failed on. The lateral cell
    beside a lava pool is solid rock, and the server refuses to dig that last block next to the
    liquid ("breaking this block would open the route into liquid"), so the pathfinder stopped a
    cell short and diagonally -- where the reference block's face points past the bot and every
    pour answers `[BUCKET_NO_FACE]`. Standing on top of the neighbour is reachable, and that is
    the stance the live lake pour formed obsidian from. Stances the server already refused
    (`gs.stance_skip`, `[NAVIGATION_TARGET_UNSUPPORTED]`: no footing there) are passed over, so a
    stance over a deep lava lake is not walked to twice (live, run16: 215 identical refusals).
    """
    options = [p for p in _stance_options(gs, target) if p not in gs.stance_skip]
    if not options:
        return None
    if gs.pos is None:
        return options[0]
    return min(options, key=lambda p: _dist(gs.pos, p))


def _lava_walk_target(gs: GameState) -> tuple[int, int, int] | None:
    """The stance to walk to when the scan holds lava but no pour-able source.

    A lava *source* only enters the scan once the bot is near it, and `mine_obsidian` is offered
    only while one is. Live, run114: the base anchor sat 118 blocks from the pond that made the
    run's three obsidian, and the base scan listed only two *flows* (level 2 and level 8) 60 m
    away - no level-0 source, so `_lava_pour_target` answered None, `mine_obsidian` closed, and the
    offer fell to the `explore`/`go_home` fallback for 66 ticks while the frame still owed seven
    blocks. The walk is the chain's missing link: standing beside the lava loads the source, and
    the pour step opens on the next tick.

    By the time this runs the scan holds no lava the obsidian step can work at all: no cell the
    bucket can reach (`_lava_pour_target`) and no source the dig could open for itself
    (`_lava_cast_pool`), so every hit here is a flow.
    """
    for h in gs.resources.get("lava") or []:  # already nearest first
        if _within_reach(gs, h, POUR_REACH):
            continue  # already at the lava: `mine_obsidian` owns that tick
        if h.pos in gs.pour_skip or _lava_retired(gs, h):
            continue
        options = [p for p in _stance_options(gs, h) if p not in gs.stance_skip]
        if not options:
            continue
        # A body the bot has already stood beside answered "no source" from that footing; another
        # stance of the same body is the same answer (live, run143: 94 ticks hopping between two
        # stances of the same two flows; run148: 50 ticks hopping between eleven stances of one
        # pool 55 blocks below the base). The grouping is the radius the server itself uses to
        # call lava one pool. The pour step does not read this set, so a source that the closer
        # scan finally lists is still poured at.
        if any(_dist(p, walked) <= LAVA_POOL_RADIUS
               for p in options for walked in gs.lava_walked):
            continue
        if gs.pos is None:
            return options[0]
        stance = min(options, key=lambda p: _dist(gs.pos, p))
        if abs(stance[1] - gs.pos[1]) > LAVA_WALK_LEASH:
            continue  # too far below (or above) to be worth the descent for a flow
        return stance
    return None


def _bed_available(gs: GameState) -> bool:
    """A bed is at hand for `sleep`: carried, standing where the scan can see it, or remembered
    at the base.

    Counting a *placed* bed matters once the bed item has left the pack (a manual base build, or
    a restart): a carried-bed-only test would send the loop off to hunt wool for a second bed
    while one already stands at the base. The remembered cell is the same fact one tick later,
    when the bot has walked out of the base's chunks -- live, run121 it80, which crafted a second
    bed 280 m from a gate bed the run already owned.
    """
    return _has_bed(gs.inventory) or _bed_placed(gs) or _bed_at_base(gs)


def _sleep_ready(gs: GameState) -> bool:
    """Whether `sleep` may run where the bot stands.

    Before the gate is lit the bot sleeps *away* from the base: the server lays the bed "beside
    the bot", and at the base that spot is the portal's own interior, which the later frame build
    or `light_portal` cannot clear (`remove_wrong_blocks` answers "movement policy prohibits
    breaking this block" for a bed). Once the gate is lit the gate bed belongs at the base, and it
    has to be a bed *standing at the base*: counting any loaded bed sent the server to the leftover
    bed in the base's own shaft and pinned the respawn point off the gate again (live, run19b
    it25: the bot stood at the base and slept in the bed nine blocks below). A carried bed is
    `place_bed`'s job first; `take_bed` brings a leftover one home. The switch is the *lit* gate
    (`_portal_lit`), not the bare frame: with the frame up but unlit the opening is still open
    air, so a bed *laid* there blocks `light_portal` - but a bed already standing at the base,
    clear of that opening, is safe whatever the gate is doing.
    """
    if _portal_lit(gs):
        return _at_base(gs) and _bed_at_base(gs)
    # A bed that already stands at the base, outside the open frame, is one the server can click.
    # The hazard this rule guards against is a *carried* bed laid beside the bot inside the still
    # open 2x3 opening; a bed already down west of the frame is not laid again, `sleep` only
    # clicks it. Without this clause a night at a base whose bed is already placed, with nothing in
    # the pack, offers neither `sleep` (the gate is unlit) nor `sleep` off base (`_sleep_off_base`
    # needs a bed to carry), and the fallback holds the bot still (live, run158 it135-162: fifteen
    # `wait` ticks at the anchor, the run's first stall anomaly, while mobs walked up to 26 m away).
    if _at_base(gs) and _bed_at_base(gs) and not _bed_in_opening(gs):
        return True
    return (not _at_base(gs) and not (gs.pos is not None and _underground(gs, gs.pos[1]))
            and _bed_in_sleep_reach(gs))


# How far west of the base anchor the night walk goes before a carried bed may be slept in
# (`_sleep_off_base`). The frame stands east of the anchor (`perception.frame_obsidian_cells`,
# x+1..x+4), so west leads away from it, and three blocks past `BASE_RADIUS` is off the base
# box with the navigate's arrival tolerance to spare.
SLEEP_OFF_BASE_STEP = int(BASE_RADIUS) + 3
# How far from that column a proven footing may sit and still be the night's target: two cells
# keeps the walk west of the anchor and outside the base box, and keeps it short enough that the
# pathfinder has a route to it.
SLEEP_OFF_BASE_REACH = 2


def _sleep_off_base(gs: GameState) -> bool:
    """Night at the base with an unlit frame and a carried bed: walk off the base to sleep.

    `_sleep_ready` forbids sleeping at the base before the gate burns (the bed would land in the
    open 2x3 opening) and allows it anywhere else - but nothing walked the bot anywhere else. With
    the gate still waiting for its spare pickaxe and no diamond ore in view, the night offered
    `wait` alone: run87 stood twelve ticks at its base, bed in the pack, until dawn (it147-158).
    The walk west leaves the frame behind; the bed it lays there is a leftover `take_bed` brings
    home in the day, as it does for every bed slept in away from the base. A gate that may be lit
    now (`_expedition_ready`) keeps the bot at the base: lighting it and `place_bed` beside it is
    the night's work, and the end of the Overworld.
    """
    return (_overworld(gs) and not _portal_lit(gs) and _at_base(gs)
            and _has_bed(gs.inventory) and gs.base is not None
            and not _expedition_ready(gs))


def _sleep_off_base_stance(gs: GameState) -> tuple[int, int, int] | None:
    """The feet cell the night walk aims at: the column west of the anchor, on ground the scan
    actually proves.

    The grid cell `(bx - SLEEP_OFF_BASE_STEP, by + 1, bz)` sits at the *anchor's* level whatever
    the terrain there is. Live, run188 it93-96: the anchor stood on a shelf at y=80, the column
    seven blocks west dropped to a floor at y=72, and four identical `sleep` navigates to
    (-97, 81, 175) answered `[NAVIGATION_TARGET_UNSUPPORTED] ... the ground in that column is at
    y=72` before the stall guard withheld the label. `_bed_stance` reads the ground the same way
    for the bed (run120); the night walk had no such read. A footing back inside the base box is
    no help - `_sleep_ready` only lets the bed be slept in off the base - and one far below the
    anchor's floor is a cave bed, which pins the respawn underground. Where the scan read no
    ground at all, the grid cell is the only information there is, so it is used as before.
    """
    if gs.base is None:
        return None
    bx, by, bz = gs.base
    tx, ty, tz = bx - SLEEP_OFF_BASE_STEP, by + 1, bz
    footings = _known_footings(gs)
    if not footings:
        return (tx, ty, tz)
    near = [c for c in footings
            if abs(c[0] - tx) <= SLEEP_OFF_BASE_REACH and abs(c[2] - tz) <= SLEEP_OFF_BASE_REACH
            and max(abs(c[0] - bx), abs(c[2] - bz)) > BASE_RADIUS
            and not _underground(gs, c[1])]
    if not near:
        return (tx, ty, tz)
    return min(near, key=lambda c: (abs(c[0] - tx) + abs(c[2] - tz), abs(c[1] - ty), c[0], c[2]))


def _underground(gs: GameState, feet_y: float) -> bool:
    """Whether feet (or a bed) at `feet_y` lie well below the surface the base stands on."""
    floor = gs.base[1] + 1 if gs.base is not None else SURFACE_FALLBACK_Y
    return feet_y < floor - SLEEP_DEPTH_TOL


def _sleep_box_clear(gs: GameState, cell: tuple[int, int, int]) -> bool:
    """Whether no loaded hostile sits in the vanilla exclusion box around a bed at `cell`.

    The box is measured from the bed block, not the body: `|dx| <= 8, |dy| <= 5, |dz| <= 8`.
    """
    bx, by, bz = cell
    return not any(abs(hx - bx) <= SLEEP_HOSTILE_BOX_X
                   and abs(hy - by) <= SLEEP_HOSTILE_BOX_Y
                   and abs(hz - bz) <= SLEEP_HOSTILE_BOX_Z
                   for hx, hy, hz in gs.hostile_cells)


def _standing_beds(gs: GameState) -> list[tuple[int, int, int]]:
    """Every bed cell the scan sees, nearest first."""
    beds = []
    for key, hits in gs.resources.items():
        for h in hits:
            # A hit's own name is the bed block; a scan group key is the fallback, since some
            # states carry the group name where the concrete block name should be.
            name = getattr(h, "name", None)
            if not isinstance(name, str):
                name = key
            if isinstance(name, str) and name.endswith("_bed") and hasattr(h, "pos"):
                beds.append(h.pos)
    if gs.pos is None:
        return beds
    x, y, z = gs.pos
    return sorted(beds, key=lambda c: (c[0] - x) ** 2 + (c[1] - y) ** 2 + (c[2] - z) ** 2)


def _sleep_bed_cell(gs: GameState) -> tuple[int, int, int] | None:
    """The bed the `sleep` call would use: the nearest standing bed to the body.

    The host walks to any bed within 32 blocks before laying a carried one, so this is the cell
    its hostile check is centred on. None when no bed stands in the scan.
    """
    beds = _standing_beds(gs)
    return beds[0] if beds else None


def _sleep_safe(gs: GameState) -> bool:
    """No hostile close enough for the game to refuse the sleep.

    Measured from the bed the sleep would use, not from the body: the server's box is centred on
    the bed block (`SLEEP_HOSTILE_BOX_*`). With no bed in the scan, or no hostile cell recorded,
    the older body-centred radius (`SLEEP_HOSTILE_CLEAR`) is the fallback, and it is deliberately
    wider than the game's own eight blocks so a bed is never laid for a sleep that will be refused.
    """
    bed = _sleep_bed_cell(gs)
    if bed is not None and gs.hostile_cells:
        return _sleep_box_clear(gs, bed)
    return gs.nearest_hostile is None or gs.nearest_hostile > SLEEP_HOSTILE_CLEAR


def _unsafe_beds(gs: GameState) -> list:
    """Standing beds laid underground: each one may hold the respawn point inside a cave.

    The bed beside the stronghold frame is the exception: the frame lies underground by nature,
    and that bed is the run's pinned respawn, not a cave leftover (live, run186: the frame bed at
    y=-38 read as a cave bed, `take_bed` became the tick's only step and the bot walked home).
    """
    frame = gs.stronghold_frame
    out = []
    for hit in gs.resources.get("white_bed") or []:
        if not _underground(gs, hit.y):
            continue
        if frame is not None and (abs(hit.x - frame[0]) <= STRONGHOLD_BED_REACH
                                  and abs(hit.z - frame[2]) <= STRONGHOLD_BED_REACH
                                  and abs(hit.y - frame[1]) <= STRONGHOLD_BED_NEAR_Y):
            continue
        out.append(hit)
    return out


def _bed_cells(gs: GameState) -> list[tuple[int, int, int]]:
    """The cells of the gate bed this run knows about.

    The scan's hits inside the base box, plus the remembered `bed_pos` when the base chunks are
    unloaded. A bed is two cells and only one is named, which is enough: the click box wraps the
    whole footprint, so a body beside either half reaches it.
    """
    cells = [h.pos for h in gs.resources.get("white_bed") or [] if _in_base_box(gs, h.pos)]
    if gs.bed_pos is not None and gs.bed_pos not in cells:
        cells.append(gs.bed_pos)
    return cells


def _click_gap(feet: tuple[float, float, float],
               bed: list[tuple[int, int, int]]) -> float:
    """Squared distance from a feet position to the nearest bed's top centre.

    Minecraft takes the bed click from within two blocks of that centre, so this is the number
    `_bed_reachable` tests against `BED_SLEEP_CLICK` and `_bed_reach_stance` sorts by. A cell is
    passed as its centre, the way the body occupies it.
    """
    x, y, z = feet
    return min((x - (bx + 0.5)) ** 2 + (y - (by + 1)) ** 2 + (z - (bz + 0.5)) ** 2
               for bx, by, bz in bed)


def _centre(cell: tuple[int, int, int]) -> tuple[float, float, float]:
    """The centre of a block cell -- where the feet sit when the body stands in it."""
    return (cell[0] + 0.5, cell[1], cell[2] + 0.5)


def _bed_reachable(gs: GameState) -> bool:
    """Whether the body stands close enough for `sleep` to click the gate bed.

    `_bed_at_base` says a bed stands at the base; it says nothing about where the body is, and the
    server's search radius of 32 blocks is not what fails. Live, run121 it100-103: the bot stood at
    (-9.3,70,-52.5) with the bed at (-10,70,-51) - 1.7 blocks off in plan, but a whole block above
    the bed's own level, 5.04 squared, over vanilla's limit - and four identical
    `[BED_SLEEP_REJECTED] bot is not sleeping` ticks followed, each one a tick the run spent at its
    own gate without sleeping.
    """
    bed = _bed_cells(gs)
    if gs.pos is None or not bed:
        return False
    return _click_gap(gs.pos, bed) <= BED_SLEEP_CLICK ** 2


def _bed_reach_stance_at(gs: GameState, bed: list[tuple[int, int, int]]) -> tuple[int, int, int] | None:
    """The feet cell the body must stand on to reach a bed at `bed`, or None.

    The same shape as `_bed_stance`: a cell the ground scan proves standable, nearest to the body,
    that lands inside the click box. `navigate` to a column with no floor is refused outright
    (`[NAVIGATION_TARGET_UNSUPPORTED] ... the ground in that column is y=69`), so guessing a cell
    is worse than standing on one the scan read. Where no ground was read at all, the eight cells
    around the bed at its own level are the only information there is, and the nearest of them is
    tried. The bed's own cells are never a stance -- the block occupies them -- and neither is a
    cell of the lit gate, which would teleport the body before it could sleep.
    """
    if gs.pos is None or not bed:
        return None
    portal = gs.resources.get(PORTAL_BLOCK) or []
    bed_cells = set(bed)

    def usable(cell: tuple[int, int, int]) -> bool:
        return cell not in bed_cells and _gate_gap(cell, portal) >= 1

    def near(cell: tuple[int, int, int]) -> tuple[float, float]:
        return (_click_gap(_centre(cell), bed),
                abs(cell[0] - gs.pos[0]) + abs(cell[2] - gs.pos[2]))

    inside = [c for c in _known_footings(gs)
              if usable(c) and _click_gap(_centre(c), bed) <= BED_SLEEP_CLICK ** 2]
    if inside:
        return min(inside, key=near)
    ring = [(bx + dx, by, bz + dz)
            for bx, by, bz in bed
            for dx in (-1, 0, 1) for dz in (-1, 0, 1) if dx or dz]
    ring = [c for c in ring if usable(c)]
    return min(ring, key=near) if ring else None


def _bed_reach_stance(gs: GameState) -> tuple[int, int, int] | None:
    """The feet cell the bot must stand on for `sleep` to reach the gate bed, or None."""
    return _bed_reach_stance_at(gs, _bed_cells(gs))


def _bed_in_sleep_reach(gs: GameState) -> bool:
    """A bed the `sleep` server can find from here: carried, or standing within its search.

    `_bed_available` counts any bed the scan sees, which is right for "is a second bed owed",
    and wrong for the sleep itself: run86 started at night 51 blocks from the old base's bed,
    the server searches 32, and the exclusive night offer answered `[BED_NOT_FOUND]` on sixteen
    ticks until the morning.
    """
    if any(hit.distance <= SLEEP_BED_REACH for hit in _unsafe_beds(gs)):
        # The server sleeps in a standing bed before it lays the carried one, so a cave bed in
        # its search would take the sleep - and the respawn - back underground.
        return False
    distance = gs.resource_distance("white_bed")
    if distance is not None and distance <= SLEEP_BED_REACH:
        return True
    # Nothing stands nearby to sleep in, so the carried bed has to be laid, and a bed needs a
    # flat two-block footprint beside the body: run156 spent four `sleep` ticks on a slope
    # before the stuck guard withheld the label (it48-55, `[BED_PLACEMENT_FAILED]`).
    return _has_bed(gs.inventory) and _flat_ground_near(gs)


def _at_base(gs: GameState) -> bool:
    """Whether the bot stands at the home base, close enough to lay blocks out there."""
    if gs.base is None or gs.pos is None:
        return False
    bx, by, bz = gs.base
    x, y, z = gs.pos
    return (abs(x - (bx + 0.5)) <= BASE_RADIUS
            and abs(z - (bz + 0.5)) <= BASE_RADIUS
            and abs(y - (by + 1)) <= BASE_RADIUS + 1)


def _in_base_box(gs: GameState, cell: tuple[int, int, int]) -> bool:
    """Whether a block cell lies inside the base box `_at_base` lets the body stand in.

    `_at_base` tests the feet position, which sits at a cell's centre; a remembered block cell is
    compared against the anchor the same way `_bed_stance` compares its candidate cells.
    """
    if gs.base is None:
        return False
    bx, by, bz = gs.base
    x, y, z = cell
    return (abs(x - bx) <= BASE_RADIUS and abs(z - bz) <= BASE_RADIUS
            and abs(y - (by + 1)) <= BASE_RADIUS + 1)


def _dry_surface_foot(gs: GameState, mx: int, mz: int) -> tuple[int, int, int] | None:
    """The nearest feet cell the ground scan shows to be dry open ground, or None.

    `surface_up` needs this when its own column's surface is water: the server resolves a
    height-less `navigate` to that column's top block, and when it is a fluid its shore search
    reaches only 8 blocks (`SHORE_SEARCH_RADIUS`), so a bot under a lake has no way up from
    where it stands (live, run142 it55-57: three identical `[NAVIGATION_TARGET_WATER]` refusals
    at (5.51, -19, -115.34), the body never moving). The ground groups the tick already scanned
    name the footing; `above == "air"` is the open-sky test `BlockHit.standable` is built on, and
    a cell below the bot's feet is a cave floor, not a way out, so it is skipped. Columns the
    loop has already proved wet are skipped too.
    """
    if gs.pos is None:
        return None
    best: tuple[float, tuple[int, int, int]] | None = None
    for pool in (gs.resources, gs.rescue_ground):
        for hits in pool.values():
            for hit in hits:
                if not hit.standable:
                    continue
                col = (hit.x, hit.z)
                if col == (mx, mz) or col in gs.surface_wet:
                    continue
                feet = (hit.x, hit.y + 1, hit.z)
                if feet[1] < math.floor(gs.pos[1]):
                    continue
                dist = math.hypot(hit.x - mx, hit.z - mz)
                if best is None or dist < best[0]:
                    best = (dist, feet)
    return best[1] if best else None


def _at_surface(gs: GameState) -> bool:
    """Whether the bot stands at open surface ground, high enough to anchor the base.

    `gs.surface` is the surface cell the loop last learned for one column (`x, feet_y, z`).
    A cave floor sits far below it, while a mined tunnel's `air` overhead is indistinguishable
    from sky, so the base gate is this depth test rather than any `view_blocks` reading: the bot
    is at the surface only when it stands in that same column and its feet rest on the learned
    floor. Unknown surface, a different column, or feet below that floor is never "at the
    surface" -- the climb has to prove it first.

    The column test is load-bearing: the cell was learned for the probed column, and a bot that
    mined its way under a *different* column must not read as "at the surface" merely because
    that column's height happens to be close. Live, run10: feet on a y=54 cave floor sat within
    the old eight-block tolerance of a y=59 surface learned in another column, so
    `establish_base` fired underground and the walk to it wedged the bot in a flooded shaft.
    `BASE_SURFACE_TOL` now only absorbs the odd slab or one-block dip at the column's own
    surface.
    """
    if gs.pos is None:
        return False
    # Don't consider it "at surface" if in water - could be seabed
    if getattr(gs, "in_water", False):
        return False
    # The server's own proof, column by column: a probe of the column the body stands in that
    # refused with `[NAVIGATION_HEIGHT_REQUIRED]` named that column's highest standable floor,
    # and the feet were already on it. Nothing above it to climb to is open sky (live, run285
    # it35,38,40,43: four probes of four columns, each refusing "already at the top", while
    # `establish_base` stayed unoffered because only one learned cell counted). Being per column,
    # this cannot let a cave floor read as surface: the refusal only ever names the column the
    # body is in, and only when its top floor is the one under its feet.
    top = gs.surface_top.get((math.floor(gs.pos[0]), math.floor(gs.pos[2])))
    if top is not None and abs(gs.pos[1] - top) <= BASE_SURFACE_TOL:
        return True
    if gs.surface is None:
        return False
    sx, sy, sz = gs.surface
    if (math.floor(gs.pos[0]), math.floor(gs.pos[2])) != (sx, sz):
        return False
    # If surface is much below us and we're near water, it's likely seabed
    if sy < gs.pos[1] - 15:
        return False
    return abs(gs.pos[1] - sy) <= BASE_SURFACE_TOL


def _base_steps_ready(gs: GameState) -> bool:
    """Whether some base step is ready to run once the bot is back at the base.

    Used only to justify `go_home`: the bot walks back exactly when there is work that needs
    the base (a frame to raise, a bed to lay, a chest to place once the pack fills, surplus to
    store), never as an idle stroll.
    """
    inv = gs.inventory
    # A base re-adopted from a lit portal a previous run left standing is not reached yet: walk
    # back to it once, so the run finishes at its own gate instead of drifting off to explore.
    # Cleared on arrival (`graph._observe`), so it cannot pull the bot off its work later.
    if gs.base_adopted:
        return True
    can_build = (inv.get("obsidian", 0) >= PORTAL_OBSIDIAN
                 or (inv.get("obsidian", 0) >= 1 and _portal_frame_started(gs)))
    if (_has(inv, FLINT_STEEL_ITEM) and can_build
            and inv.get("cobblestone", 0) >= PORTAL_CORNERS and not _portal_lit(gs)):
        return True
    if _portal_lit(gs) and _has_bed(inv) and not _bed_at_base(gs):
        # Not gated on the night: a bed carried out of the base's own shaft (taken up by
        # `take_bed`) belongs home whatever the hour, and `place_bed` lays it by day. Gated on the
        # night, the bot carried it around all day and never came back (live, run19b it39-40:
        # `take_bed` succeeded in daylight, `go_home` was not offered, and the bed was never laid).
        # Keyed on the *lit* gate, not the bare frame: a carried bed cannot be laid until the gate
        # burns (see `_sleep_ready`), so drawing it home through the unlit prep window would only
        # pull the bot off `mine_gold` and the hunts that leave the base.
        return True
    # The whole trip is stocked and only the lighting is left: it happens at the base (and the
    # bed laid the very next tick), so walk home rather than drift. `light_portal` itself is
    # `_at_base`-gated, so without this the bot that finished the prep away from the base (a gold
    # shaft under it, a feather hunt nearby) would never come back to light the gate. Keyed on
    # `_expedition_prepared`, not `_expedition_ready`: the walk home is worth it before the spare
    # pickaxe the lighting also waits for is made.
    if not _portal_lit(gs) and _expedition_prepared(gs):
        return True
    # In the lull, a carried furnace belongs at the base: walking back lets `place_furnace`
    # stand it there, after which cooking reuses it rather than tearing a temporary one down.
    # The same predicate the offer reads, so the walk is never owed for a step that would not
    # follow it (see `_furnace_worth_placing`: run53 walked home 341 records over a furnace and
    # was never offered the placement).
    if _furnace_worth_placing(gs):
        return True
    # A carried chest only pulls the bot home once the pack is filling, or once the crossing is
    # waiting on it: `light_portal` requires a chest at the base (`_base_storage_ready`), so a
    # chest in the pack is base work whatever the pack's fullness. The pack rule alone left
    # run220's gate dark for its whole lull: the chest was crafted late, the pack stayed light,
    # and nothing ever drew the bot back to stand it.
    if (not gs.chest_blocked and _chest_site(gs) is not None and _has(inv, CHEST_ITEM)
            and not _chest_ready(gs)
            and (gs.slots_used >= INVENTORY_NEAR_FULL or not _portal_lit(gs))):
        return True
    if (_chest_ready(gs) and gs.slots_used >= INVENTORY_NEAR_FULL and _sheddable(gs, inv)
            and not _storage_reachable(gs)):
        # Surplus within reach of the roomy chest is stored now, not carried home first: the
        # walk back and the walk over share one surplus, and where the chest stands outside
        # the base's radius the two hand the bot off to each other forever (run82, 481 ticks).
        return True
    return False


def _portal_iron_goal(gs: GameState) -> int:
    """Ingots the Nether gate still wants: three for the bucket, then one for flint and steel.

    The bucket is checked first because it is the larger spend and consumes its ingots before
    the flint and steel is crafted; each is wanted until that item is carried.
    """
    inv = gs.inventory
    if not (_has(inv, BUCKET_ITEM) or _has(inv, WATER_BUCKET)):
        return BUCKET_IRON
    if not _has(inv, FLINT_STEEL_ITEM):
        return FLINT_STEEL_IRON
    return 0


def _combat_iron_missing(gs: GameState) -> int:
    """Ingots still to bank for the pre-diamond kit: the shield, the sword and each missing piece.

    Counts only what is not built yet, so the goal falls as the pieces are crafted and no ingot
    is quarried twice.
    """
    need = 0
    if not _has_shield(gs):
        need += SHIELD_IRON
    if not _has_iron_sword(gs):
        need += IRON_SWORD_INGOTS
    # Only quarry iron for armour when the run wants the iron set; otherwise the pickaxe, sword
    # and shield are all the iron the pre-diamond kit needs (`--iron-armor` adds the set back).
    if gs.want_iron_armor:
        for slot, cost in IRON_ARMOR:
            if not _armor_slot_covered(gs, slot):
                need += cost
    return need


def _iron_goal(gs: GameState) -> int:
    """Ingots (or raw iron) still wanted: three build an iron pickaxe, or its fresh spare.

    Once that pickaxe exists nothing needs iron any more, so the loop would stop digging it -
    but the shield wants one ingot, and once the whole kit is worn the portal gate wants more
    (a bucket, then flint and steel). This is the single source both `candidates` and
    `resolve` use, so those pulls never reopen a mindless iron quarry.
    """
    inv = gs.inventory
    tier = _pick_tier(inv, gs.tools)
    goal = 3 if (tier < IRON_PICK_TIER or _pickaxe_due_for_spare(gs)) else 0
    if tier >= IRON_PICK_TIER:
        # The pre-diamond kit (shield, iron sword, iron armour) is the reason to keep digging
        # iron after the pickaxe exists; `_combat_iron_missing` is 0 once it is complete.
        goal = max(goal, _combat_iron_missing(gs))
    # `_gear_ready` (not just "has a shield") is the gate, so banking the bucket's three
    # ingots waits until the diamond kit is complete - matching where `craft_bucket` appears.
    if _gear_ready(gs) and not _portal_lit(gs):
        goal = max(goal, _portal_iron_goal(gs))
    return goal


def _portal_site(gs: GameState) -> dict | None:
    """Where to raise the portal frame: its six interior cells start two blocks east of the
    base anchor (or, with no base yet, the bot's own feet), one block above the ground the
    frame stands on. The frame then runs from one block west of that corner out to the east,
    with the bot standing just clear of its western face, so it is never built into itself."""
    if gs.base is not None:
        bx, by, bz = gs.base
        return {"x": bx + 2, "y": by + 1, "z": bz, "axis": "x"}
    if gs.pos is None:
        return None
    mx, my, mz = (math.floor(v) for v in gs.pos)
    return {"x": mx + 2, "y": my, "z": mz, "axis": "x"}


def _portal_frame_started(gs: GameState) -> bool:
    """Whether obsidian already stands where our frame goes.

    The frame is a fixed plane relative to the base (`_portal_site`), so one obsidian hit
    inside that plane means a build ran -- possibly only partly. That is the signal which lets
    `build_portal` resume with what the bot still carries: after a partial build the carried
    count equals the cells left, so the frame can always be finished with the remainder,
    without first re-banking ten blocks (which is impossible once flint and steel is crafted).
    """
    site = _portal_site(gs)
    if site is None:
        return False
    sx, sy, sz = site["x"], site["y"], site["z"]
    # The exact frame-plane read first: `gs.resources` keeps only the four nearest obsidian hits
    # inside `RESOURCE_RADIUS`, so a deep deposit (or an older frame one block over) crowds our
    # own obsidian out and the loop believes no frame stands (live, run28: it re-mined ten
    # obsidian after the frame was already up, then could never light the finished gate).
    if gs.base is not None and gs.frame_names:
        if any(gs.frame_names.get(cell) == "obsidian"
               for cell in frame_obsidian_cells(gs.base)):
            return True
    for hit in gs.resources.get("obsidian", []):
        if hit.z == sz and sx - 1 <= hit.x <= sx + 2 and sy - 1 <= hit.y <= sy + 3:
            return True
    return False


def _frame_blocker(gs: GameState) -> tuple[tuple[int, int, int], str] | None:
    """The first frame cell the build refused that `clear_frame` can dig, with its block name.

    `build_structure` digs a wrong frame cell in place, but the movement policy refuses a break it
    was not asked for, and a *container* always needs that explicit request, so the build reports
    the cell refused on every attempt and the frame never closes (see `Agent._note_frame_cells`).
    The name comes from the frame-plane read (`gs.frame_names`): `collect_block` matches on it, so
    a cell the scan has not named yet -- or one holding the frame's own block, a fluid, or bedrock
    -- waits rather than being dug blind.

    A cell that now holds the block the frame wants there is done, whatever marked it: the
    `[BUILD_STOPPED]` marking reads the plane as it stood *before* the build, so the cells that
    build had just filled were marked too, and run86 dug its own cobblestone corner (-89,68,-6)
    and two freshly laid obsidian (-88,68,-6), (-86,69,-6) back out of the frame.
    """
    wanted = frame_wanted_blocks(gs.base) if gs.base is not None else {}
    for cell in gs.refused_frame:
        name = gs.frame_names.get(cell)
        if name is None or name in AIR_NAMES or name in FRAME_UNDIGGABLE:
            continue
        if wanted.get(cell) == name:
            continue
        return cell, name
    return None


def _frame_started_at_base(gs: GameState) -> bool:
    """Whether our own frame already stands in the base's portal plane.

    `_portal_frame_started` answers against the plane the *base* pins; with no base yet that
    plane is only the bot's own feet, where the answer means nothing, so it stays false here.
    """
    return gs.base is not None and _portal_frame_started(gs)


def _frame_complete_at_base(gs: GameState) -> bool:
    """All ten frame obsidian stand in the base's plane, from the exact frame-plane read.

    `light_portal` used to prove "the build spent its bank" by `obsidian < PORTAL_OBSIDIAN`, but
    the pack can carry a fresh ten again (a restart, or the loop re-mining) and then a *finished*
    frame could never be lit (live, run28). The plane read is the frame's own state, so it needs
    no guess from the pack. The four cobblestone corners are not required: a nether portal needs
    obsidian only in the blocks that touch the opening.
    """
    if gs.base is None or not gs.frame_names:
        return False
    return all(gs.frame_names.get(cell) == "obsidian"
               for cell in frame_obsidian_cells(gs.base))


def _frame_short_at_base(gs: GameState) -> bool:
    """The frame the plane read shows is short: some of its obsidian stands, some does not.

    `Agent._frame_complete` is a one-way latch, and a frame can lose blocks after it fires. Live,
    run103: the build spent its ten obsidian at it114, the plane read latched the frame complete on
    the next tick, and by it191 two of those cells were air again (the pack had picked the two
    blocks back up at it140). With the latch still set `candidates` stepped over `build_portal`,
    `light_portal` refused on the same plane read that now said the frame was *not* finished, and
    the bot stood at its own gate with two obsidian in the pack for fifty ticks. A read that names
    the frame's own obsidian is the frame talking about itself, so it is allowed to undo the latch;
    a blank read (the base chunks unloaded, run97) names nothing and leaves it standing.
    """
    if gs.base is None or not gs.frame_names:
        return False
    cells = frame_obsidian_cells(gs.base)
    standing = sum(1 for cell in cells if gs.frame_names.get(cell) == "obsidian")
    return 0 < standing < len(cells)


def _portal_ignite_cell(gs: GameState) -> tuple[int, int, int] | None:
    """A frame obsidian cell to strike with the flint and steel.

    Prefers the nearest obsidian the scan reports; when the four nearest hits are a deposit or an
    older frame and ours is not among them, the exact frame-plane read names one of our cells.
    """
    hit = gs.resource_nearest("obsidian")
    if hit is not None:
        return (hit.x, hit.y, hit.z)
    if gs.base is not None:
        for cell in frame_obsidian_cells(gs.base):
            if gs.frame_names.get(cell) == "obsidian":
                return cell
    return None


def _frame_needs_obsidian(gs: GameState, inv: dict) -> bool:
    """Whether the obsidian chain still wants to bank blocks for a frame that is not standing.

    The chain used to close the moment `flint_and_steel` existed (`not has_fs`), on the
    assumption that the igniter is only ever crafted *after* the ten blocks are banked. A
    restart breaks that: an igniter carried back into a world whose frame is short -- or whose
    base was re-anchored away from the obsidian already placed -- left `mine_obsidian` switched
    off for the rest of the run, with no way to raise the frame. The frame plane itself tells
    "our frame is up" apart from "we still owe obsidian" where the igniter cannot, so the chain
    gates on that instead: mine while no frame stands at the base and the pack is short.

    `gs.frame_complete` is read ahead of the plane: the plane scan is blank once the base chunks
    unload, so a bot that finished the frame and roamed off read "no frame" and mined a second ten
    for a built gate (live run97 it142-145, 290 m out). The latch is set from the plane the moment
    it showed the frame and is location-independent, so it keeps the chain shut wherever the bot is.
    """
    return (not gs.frame_complete and not _frame_started_at_base(gs)
            and inv.get("obsidian", 0) < PORTAL_OBSIDIAN)


def _next_diamond_item(gs: GameState) -> tuple[str, int] | None:
    """The next diamond thing worth building, and what it costs in diamonds.

    The order is the tech tree: pickaxe (3, unlocks obsidian), then sword (2, needs the
    pickaxe to exist), then the armour set - most protection per diamond first. A worn piece
    below the durability threshold counts as short and needs replacement. `None` means the
    diamond goals are met.
    """
    inv = gs.inventory
    if _pick_tier(inv, gs.tools) < DIAMOND_PICK_TIER:
        return "diamond_pickaxe", 3
    if not _has(inv, "diamond_sword"):
        return "diamond_sword", 2
    for slot, cost in DIAMOND_ARMOR:
        if not _armor_present(gs, slot):
            return f"diamond_{slot}", cost
        # A worn piece below durability threshold counts as short.
        if _worn(gs, f"diamond_{slot}"):
            meta = gs.armor.get(slot)
            if meta and isinstance(meta.get("left"), (int, float)) and isinstance(meta.get("max"), (int, float)):
                if meta["max"] > 0 and meta["left"] / meta["max"] < LOW_DURABILITY:
                    return f"diamond_{slot}", cost
    return None


def _next_iron_armor_item(gs: GameState) -> tuple[str, int] | None:
    """The next iron armour piece to build and its ingot cost, most protection first.

    The mirror of `_next_diamond_item` for the pre-diamond kit, so the craft gate and the iron
    goal share one source.
    """
    for slot, cost in IRON_ARMOR:
        if not _armor_slot_covered(gs, slot):
            return f"iron_{slot}", cost
    return None


def nether_expedition_complete(gs: GameState) -> bool:
    """True when the blaze powder from the first Nether trip stands in the Overworld chest.

    The goal the user set for the first visit: nine blaze rods, eighteen blaze powder, parked in
    the chest at the portal for now. Reading the chest back would cost a `use_container`
    inspection on every tick of a long run, so the deposit is latched by the loop when the action
    reports success (`gs.powder_stowed`, `Agent._note_stow`) - the same shape as `frame_complete`.

    Powder still in the pack does not count while the bot is still below the gate: the point is
    that the haul is safe at home, and a bot that dies on the way back loses the inventory in one
    step. Once it is back in the Overworld the haul is home whatever the lid did with it - run126
    it16-100 came back from the Nether with two powder and one pearl, the deposit rule would not
    let that powder be banked while a pearl was in hand, and the latch never set: the stronghold
    block stayed shut, `craft_ender_eye` and the pearl hunt were never offered, and the run held on
    `wait`.

    Eyes already crafted from that powder are the same haul in its final form. Live, run212
    it356-599: sixteen powder became sixteen eyes in the pack and never touched the chest, so the
    stow latch never set and the expedition read unfinished for the rest of the run. At home that
    kept `nether_expedition_open` true and `enter_portal` on offer, while down at the gate
    `_rods_target` was 0 - nothing owed, nothing to fetch - so every Nether tick said come back.
    The bot crossed the gate 76 times in 213 ticks, 71 of them refused with
    `[PORTAL_ALREADY_INSIDE]`, and never threw an eye.
    """
    return (bool(gs.powder_stowed)
            or (_overworld(gs) and (_blaze_powder(gs.inventory) > 0
                                    or gs.inventory.get(ENDER_EYE_ITEM, 0) > 0)))


def nether_expedition_open(gs: GameState) -> bool:
    """Whether the Nether chain is still being worked, or has been reopened for a powder top-up.

    `nether_expedition_complete` is a one-way latch: once the powder stands in the chest the
    expedition is done for the phase-3 goal, and every gate that reads it - the departure gate,
    the `enter_portal` offer - shuts. But the stronghold phase can need the gate again: the
    banked powder lost, the eyes uncraftable (`_nether_topup_wanted`). Without this predicate a
    top-up could never relaunch - `candidates` reopened the chain, yet `enter_portal` refused on
    the completion latch, and the bot stood home at an empty chest with an open goal.

    The pearl waves are the second reopener (`_nether_pearl_wave_wanted`): once the rod haul is
    stowed the chain reopens for the pearl trips, the Nether side running the pearl ladder rather
    than the blaze hunt (see `planner`).

    A pack with nothing to eat is the third (`_starvation_cross_open`): the completion latch says
    the expedition's goal is met, and that is true of the powder - but a run that cannot feed itself
    in the Overworld has a goal the latch does not know about, and the mushrooms are down there.
    Without this the latch shut the gate on a starving bot that had already crossed once.
    """
    return (not nether_expedition_complete(gs)
            or _nether_topup_wanted(gs)
            or _nether_pearl_wave_wanted(gs)
            or _starvation_cross_open(gs))


def _diamond_craft_ready(gs: GameState, item: str) -> bool:
    """Carried materials for a diamond craft: always a table, sticks only for tool and sword."""
    if not _has(gs.inventory, "crafting_table"):
        return False
    if item.endswith("_pickaxe") or item.endswith("_sword"):
        inv = gs.inventory
        return _can_sticks(inv, _logs(inv), _planks(inv))
    return True  # armour is diamonds only


def tech_tree_complete(gs: GameState) -> bool:
    """True when the overworld goal the loop works toward is fully reached.

    The prerequisite gear (`_gear_ready`): a diamond pickaxe, a diamond sword, all four diamond
    armour pieces actually *worn* - not merely carried, since it is `equip_armor` that puts them
    on - and the shield in the off-hand. Then the overworld -> Nether gate itself: a bed stands
    *at the base* beside the frame to respawn at (a bed merely loaded is not enough: a leftover
    bed from an earlier run satisfies `_bed_placed` while `_bed_off_base` still reports it, so
    the run keeps working until `take_bed`/`place_bed` bring it home; the bed is laid through
    `sleep`, which sets the respawn point by day as well as by night), the Nether prep is finished
    (a bow with arrows, a gold helmet and a deep cobblestone stack are banked, `_all_nether_prep_steps`)
    and the deep food reserve is banked (`_food_reserve_met`, the `NETHER_FOOD_RESERVE`). The
    gate is lit with all of that in place but the bed still carried (`light_portal` requires
    `_expedition_ready`), so the only burning-portal moment before the bed is laid is one tick,
    immediately followed by `place_bed`; only then does this gate close. It must never be
    lit early: the bot works at the base beside the frame, and the pathfinder walks an open gate
    like any block, so a portal burning through the prep window walks the body through it (live,
    run22: lit at it208, the bot stood in its own portal and was in the Nether by it245, with no
    step asking for the crossing). A prep step whose material has no source simply drops out of
    the list - and so does the food reserve once no source is in the loaded area - so an
    unreachable item never leaves the run unable to end.

    Requiring the armour to be worn (not just present) is what lets the loop finish
    `equip_armor` first instead of stopping with the set still in the pack.
    """
    return (_portal_lit(gs) and _gear_ready(gs) and _bed_at_base(gs)
            and not _all_nether_prep_steps(gs) and _nether_bank_carried(gs)
            and _food_reserve_met(gs))


def _dist(a: tuple[float, float, float], b: tuple[float, float, float]) -> float:
    return ((a[0] - b[0]) ** 2 + (a[1] - b[1]) ** 2 + (a[2] - b[2]) ** 2) ** 0.5


def _cell(pos: tuple[float, float, float]) -> tuple[int, int, int]:
    """The block cell a float position names, for keying loop-owned per-cell facts."""
    return (int(math.floor(pos[0])), int(math.floor(pos[1])), int(math.floor(pos[2])))


def _hazard_at_feet(gs: GameState) -> bool:
    """Lava (or fire) within `HAZARD_RADIUS` of the bot, or the bot is standing in it.

    run320: the `wait` fallback held a naked night body on a cell one step from a lava pool.
    The scan lists no fire, so lava hits are what the check reads; `in_lava` catches the bot
    itself already burning.
    """
    if gs.pos is None:
        return False
    if gs.in_lava:
        return True
    fx, fy, fz = _cell(gs.pos)
    for name in ("lava", "fire", "soul_fire"):
        for h in gs.resources.get(name) or []:
            if (h.x - fx) ** 2 + (h.y - fy) ** 2 + (h.z - fz) ** 2 <= HAZARD_RADIUS ** 2:
                return True
    return False


def _safe_step(gs: GameState) -> tuple[int, int, int] | None:
    """The nearest dry standable cell clear of the lava, however far the scan holds it.

    The `escape_water` pattern aimed at the `wait` fallback: the pool is the same ground the
    rescue pulls onto (roofed cells count - a cave ledge beside lava is still dry), and the
    cell itself must sit outside every lava hit's `HAZARD_RADIUS`. run320 it53-54 had no dry
    cell within a step of the feet, so the leash is the scan's own radius, not a short one:
    the nearest dry cell the scan lists wins, however far it sits. The returned cell is the
    footing above the hit.
    """
    if gs.pos is None:
        return None
    lava = [h.pos for h in (gs.resources.get("lava") or [])]
    pool = gs.rescue_ground or gs.resources
    best: tuple[int, int, int] | None = None
    best_d: float | None = None
    for query in (*RESCUE_GROUND_NAMES, "stone"):
        for h in pool.get(query) or []:
            if not h.rescue_standable:
                continue
            dx, dy, dz = h.x - gs.pos[0], h.y - gs.pos[1], h.z - gs.pos[2]
            d = (dx * dx + dy * dy + dz * dz) ** 0.5
            if d < 1.0:
                continue
            if any((h.x - lx) ** 2 + (h.y - ly) ** 2 + (h.z - lz) ** 2 <= HAZARD_RADIUS ** 2
                   for lx, ly, lz in lava):
                continue
            if best_d is None or d < best_d:
                best, best_d = (h.x, h.y + 1, h.z), d
    return best


def _can_recover(gs: GameState) -> bool:
    """A fresh death close by: the dropped gear is still loaded and worth a walk back."""
    if gs.death_pos is None or gs.last_death_age_s is None or gs.pos is None:
        return False
    # A site already walked and found empty is written off (see `Agent._note_recover`): the drop
    # is gone, so the walk can never pay off and offering it again only stalls the loop.
    if _cell(gs.death_pos) in gs.recover_written_off:
        return False
    if gs.last_death_age_s > RECOVER_WINDOW_S:
        return False
    if gs.death_dim and gs.dimension and gs.death_dim != gs.dimension:
        return False
    # Never walk back for a drop in the Nether, whatever the distance or the age. A death down
    # there drops the whole kit on the spot where the bot fell, which in the one place it ever
    # dies is the worst place to walk back into: a fortress ledge, a lava sea, a ghast's reach.
    # The gear is not worth a second trip through the dimension that just killed the bot for it,
    # and the walk back is what the recovery *is* - there is no partial recovery, it is the same
    # dangerous ground with the bot carrying nothing. The cost of the rule is the whole kit, paid
    # in the Overworld where a death costs a walk; the cost of breaking it is a run that cannot
    # finish an expedition twice.
    if _in_nether(gs) or _in_nether_dimension(gs.death_dim):
        return False
    # The mob that dropped the bot is still standing over the gear in the dark. A fresh death
    # inside the scan reach is the exception (run320): the gate refused the gear 15 m away at
    # the death that had just dropped it, and the pack sat one short walk off while the body
    # waited for sunrise. Inside the scan the ground around the drop is read, so the existing
    # danger gates still filter what the walk passes; beyond it the night hold stands.
    if (_defenceless_at_night(gs) and _dist(gs.pos, gs.death_pos) > RECOVER_SCAN_M):
        return False
    if _dist(gs.pos, gs.death_pos) > RECOVER_RANGE:
        return False
    # A death well below the bot has to be dug down to. By hand that is several times slower
    # than with a pickaxe, so the dropped stack can despawn mid-walk (live, run12: the bot
    # respawned on the surface, hand-dug toward a death ~60 blocks down, lost the race and then
    # looped on `get_wood`). Require a pickaxe first; until it is crafted the normal chain
    # (gather wood, craft one) runs, and recovery is offered the moment it exists again.
    if (gs.death_pos[1] < gs.pos[1] - RECOVER_DIG_DEPTH
            and _pick_tier(gs.inventory, gs.tools) < 1):
        return False
    return True


def _diamond_ore_available(gs: GameState) -> bool:
    """Diamond ore to dig for: within the 64 m scan, or merely present in a loaded chunk.

    The listed resource hits are radius-limited, so the nearest diamond ore under a bot standing
    on the surface (y<16) never appears while the bot is over it. `resource_found` counts every
    loaded chunk, and `collect_block` will tunnel to a named target, so a deep deposit still
    justifies offering the dig - otherwise the loop can never leave the surface toward the
    diamonds its next armour piece needs.
    """
    return (gs.resource_distance("diamond_ore") is not None
            or gs.resource_found.get("diamond_ore", 0) > 0)




# Re-export the whole module namespace (public and private) so a downstream
# `from .<module> import *` carries every constant and helper by its original name,
# and `mlaya.actions.__init__` can hand the full surface back out unchanged.
__all__ = [_name for _name in list(globals()) if not _name.startswith("__")]
