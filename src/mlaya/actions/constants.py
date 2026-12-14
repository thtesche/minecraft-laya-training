from __future__ import annotations

import math
from dataclasses import dataclass

from ..perception import (AIR_NAMES, EAT_HUNGER, INVENTORY_NEAR_FULL, INVENTORY_SLOTS,
                          PORTAL_BLOCK, REGEN_HUNGER, RESCUE_GROUND_NAMES,
                          STRONGHOLD_GROUND_NAMES, GameState,
                          _in_nether_dimension,
                          frame_obsidian_cells, frame_wanted_blocks, portal_interior)
from ..targets import (EXPLORE_FRONTIER_CHUNKS, EXPLORE_MIN_M, base_target,
                       frontier_heading, nearest_ground)

# Labels Laya may choose among; each maps to a real mine-ai MCP tool.
CRITERIA: dict[str, str] = {
    "escape_water": "swim clear of the water and climb back onto dry ground; the body has no footing, so this owns the tick once the bot has spent a decision off its feet",
    "leave_portal": "step out of a lit nether portal the body is standing in; standing in the gate teleports the bot within seconds, so this owns the tick outright",
    "eat_food": "eat a carried food item to restore hunger",
    "get_wood": "chop a tree and collect logs; the bot has no wood yet, so this comes first",
    "craft_pickaxe": "craft a wooden pickaxe directly from the carried logs; this first wooden tool needs no crafting table (unlike the stone and iron picks that follow), so it is the very first craft of the run",
    "craft_table": "craft a crafting table from logs, needed before any stone/iron/3x3 recipe (but not for the wooden pickaxe)",
    "mine_stone": "mine stone for cobblestone using the pickaxe the bot carries",
    "craft_stone_pickaxe": "craft a stone pickaxe at a crafting table from cobblestone and sticks",
    "mine_iron": "mine iron ore for raw iron using the stone pickaxe the bot carries",
    "mine_coal": "mine coal ore to use as furnace fuel",
    "craft_furnace": "craft a furnace at a crafting table from eight cobblestone",
    "smelt_iron": "smelt raw iron into iron ingots in the furnace the bot carries; one pass loads at most 3 raw iron onto one coal",
    "craft_iron_pickaxe": "craft an iron pickaxe at a crafting table from three iron ingots and sticks",
    "mine_diamond": "mine diamond ore with an iron or better pickaxe to gather diamonds for diamond tools and armour",
    "craft_diamond_pickaxe": "craft a diamond pickaxe from three diamonds and sticks; the best pickaxe the bot can make",
    "craft_pickaxe_spare": "craft the second diamond pickaxe the Nether trip needs; a pickaxe that breaks out there ends the expedition and nothing can be recovered",
    "craft_diamond_sword": "craft a diamond sword from two diamonds and a stick, once the diamond pickaxe exists",
    "equip_armor": "wear the armour pieces the bot crafted (iron first, then diamond), so their protection is active",
    "craft_shield": "craft a shield from six planks and one iron ingot; it blocks attacks while held in the off-hand",
    "equip_shield": "put the crafted shield into the off-hand slot, where it actually blocks attacks",
    "craft_iron_sword": "craft an iron sword from two iron ingots and a stick; the pre-diamond weapon",
    "craft_iron_chestplate": "craft an iron chestplate from eight iron ingots; the most protection per ingot",
    "craft_iron_leggings": "craft iron leggings from seven iron ingots",
    "craft_iron_boots": "craft iron boots from four iron ingots",
    "craft_iron_helmet": "craft an iron helmet from five iron ingots",
    "craft_diamond_chestplate": "craft a diamond chestplate from eight diamonds; the most protection per diamond",
    "craft_diamond_leggings": "craft diamond leggings from seven diamonds",
    "craft_diamond_boots": "craft diamond boots from four diamonds",
    "craft_diamond_helmet": "craft a diamond helmet from five diamonds",
    "sleep": "sleep in a carried bed at night to skip to morning and set the respawn point",
    "craft_bed": "craft a bed from white wool (or string) and planks at a crafting table",
    "hunt_wool": "kill a nearby sheep to collect white wool for a bed",
    "hunt_string": "kill nearby spiders to collect string - the bed's wool, the bow's three, and the fishing rod's two all come from it",
    "hunt_food": "hunt an animal within walking range (far only in daylight), or a lone zombie, to bank food; once the gate frame stands, stock the deeper Nether reserve - the chest at the base counts towards this, so a full chest means no hunt at all",
    "craft_bowl": "craft the stew bowl from three planks at the base before crossing: the Nether has no wood, and every mushroom meal needs a bowl that comes back",
    "craft_stew": "no animal is in reach: brew mushroom stew instead - pick the red or brown mushroom still missing, or craft it from the bowl and both mushrooms, each meal returning its bowl",
    "gather_mushrooms": "pick the red and brown mushrooms within reach to stock the stew pantry: both regrow where they stand, one stack of each is two slots, and a bowl plus one of each brews a meal whose bowl comes back",
    "fish_food": "fish the water within reach: no animal within the daylight reach, so the rod is the food source - standing still for a bite is combat-free food, cod and salmon for the reserve, bowls and string from the junk, an occasional bow; slower than a herd hunt, so it rides the fallback group",
    "take_stored_food": "take cooked food out of the chest at the base and put it in the pack, so the Nether trip is fed from what is already banked rather than hunted again",
    "cook_food": "cook carried raw meat in the furnace at the base (or the carried furnace, set up just for the batch) so it feeds more hunger; cooked meat lasts far longer than bread, and before the Nether trip any carried fuel will do",
    "collect_smelted": "take what a cook left sitting in the furnace at the base back into the pack, so the next cook can start",
    # Nether prep, stocked in the daytime lull once the gate frame stands (see `_nether_prep_steps`).
    "craft_bow": "craft a bow from string and sticks; the server's combat layer fires it for ranged defence, and the End fight needs one bow plus a spare",
    "craft_arrows": "craft arrows from flint, sticks and feathers, so the carried bow has the large End reserve rather than the Nether trip's token sixteen",
    "hunt_feather": "kill a nearby chicken to collect feathers for the End arrow reserve",
    "hunt_skeleton": "kill a skeleton and take the arrows it drops, so the End reserve grows from the mobs that shoot back; a skeleton is a shield fight",
    "camp_skeleton_spawner": "camp the nearest loaded skeleton spawner: wait for skeletons to spawn, kill them for their arrows, then return to the same spawner once; the long farm for the End reserve",
    "mine_gold": "mine gold ore for the helmet that keeps piglins neutral in the Nether",
    "mine_gold_reserve": "mine extra gold ore to trade with piglins in the Nether for ender pearls",
    "smelt_gold": "smelt raw gold into gold ingots in the furnace for the gold helmet",
    "craft_gold_helmet": "craft the gold helmet that keeps piglins from attacking: 5 gold ingots at a crafting table, and it is carried until the Nether trip",
    "replace_tool": "craft a fresh pickaxe to replace the one that is nearly worn out",
    "collect_drops": "pick up items a mob dropped nearby, prioritising arrows and string for the End reserve; also sweeps older drops that are still loaded",
    "recover_drops": "walk back to the last death site and recover the gear dropped there",
    "explore": "walk to new terrain to find missing resources; the last fallback",
    "wait": "hold position at the home base; nothing productive is left in the lull before the expedition; on a cell lava is next to, step onto the nearest dry ground instead",
    "make_room": "dig the block a placement was refused at, or a small pocket, so a carried workstation or bed fits",
    "dig_out": "dig a short tunnel out of the pocket the bot is shut in, so it can walk anywhere again",
    # Home base: one surface anchor the bed, the portal and the chests all stand at.
    "surface_up": "climb back out to open surface ground; the home base, the bed and the portal all belong under open sky, never on a cave floor",
    "establish_base": "walk up to open surface ground and set up the home base there",
    "go_home": "walk back to the home base to place the bed, the portal or store surplus there",
    "craft_chest": "craft a chest from eight planks to store surplus blocks at the base",
    "place_chest": "place the crafted chest at the home base",
    "place_furnace": "place the furnace the bot carries at the home base, so cooking and smelting reuse it instead of setting up a temporary one every time",
    "stow_surplus": "deposit the surplus blocks of a full pack into the chest at the base",
    "flatten_home_base": "level the home base: dig away the stray terrain and the reflex-placed defence blocks that pile up above ground level around the lit gate, so the home ground stays flat",
    "prepare_bed_pad": "build the ground the gate bed stands on: dig the blocks in the bed's footprint beside the frame and stand cobblestone under the cells whose floor is missing, so the bed has a flat pad to lie on",
    # Overworld -> Nether gate (the portal frame and the bed beside it).
    "craft_bucket": "craft a bucket from three iron ingots; a water bucket is how obsidian is made",
    "fill_bucket": "fill the carried bucket with water at a source, ready to pour onto lava",
    "mine_obsidian": "carry a water bucket and mine obsidian: the dig pours the water onto lava, or opens a capped pool itself and pours into that",
    "approach_lava": "walk to the lava the scan can see, so the source that forms obsidian comes into reach",
    "get_flint": "dig gravel for flint, the spark the flint and steel needs",
    "craft_flint_and_steel": "craft flint and steel from flint and an iron ingot to light the portal",
    "clear_portal": "dig stray blocks out of the portal opening so the frame can be built and lit",
    "clear_frame": "break a container or other block the frame build cannot remove from a frame cell, then finish the frame",
    "build_portal": "build the nether portal frame from the ten banked obsidian and four cobblestone corners",
    "light_portal": "strike the built portal frame with the carried flint and steel to light it",
    "place_bed": "place the carried bed beside the gate frame so the respawn point sits at the gate",
    "take_bed": "take the standing respawn bed back up when it lies away from the base or underground, so it can be laid beside the portal",
    "drop_junk": "drop low-value blocks from the full pack so a gathering action has room again",
    "step_away_drops": "walk a few blocks off the junk just dropped on open ground, so the bot cannot pick it up again",
    "enter_portal": "step into the lit gate and cross into the Nether for the blaze rods",
    "swap_to_gold_helmet": "wear the gold helmet instead of the diamond one, so piglins stay neutral in the Nether",
    "hunt_blaze": "kill a blaze and take its blaze rod, nine of which make eighteen blaze powder",
    "barter_pearls": "trade gold ingots with an adult piglin for ender pearls, the other half of an eye of ender",
    "leave_nether": "step back into the Nether exit portal and cross home with the rods",
    "swap_to_diamond_helmet": "wear the diamond helmet again now that the bot is back in the Overworld",
    "craft_blaze_powder": "craft the carried blaze rods into blaze powder, one rod to two powder",
    "stow_blaze_powder": "deposit the blaze powder into the chest at the Overworld portal",
    # The stronghold phase (the step after the Nether haul); see docs/stronghold.md.
    "hunt_enderman": "kill an enderman and take its ender pearl, one of the two halves of an eye of ender",
    "search_enderman": "roam out to new ground to find an enderman, when pearls are still needed and none is in reach to hunt",
    "gather_scaffold": "mine netherrack underfoot to refill the fight's roof, so a pearl wave restocks where it stands instead of walking home for cobblestone",
    "take_blaze_powder": "take the banked blaze powder back out of the chest at the portal, so eyes of ender can be crafted from it",
    "craft_ender_eye": "craft an eye of ender from one ender pearl and one blaze powder; twelve of them open the end portal",
    "locate_stronghold": "throw an eye of ender to find the stronghold, then travel to it and stand at the end portal frame",
    "travel_to_stronghold": "walk to the end portal frame the stronghold search already confirmed, so the fill can start at it",
    "tunnel_to_frame": "dig a dry staircase down to the confirmed end portal frame when it sits deep under the surface, so the body can stand at its sockets",
    "activate_end_portal": "fill the end portal frame's empty sockets with the carried eyes of ender until the portal opens",
    # The stronghold bed phase: after the portal opens, a bed beside the stronghold resets the
    # spawn point so a death in the End does not send the bot back to the old base.
    "craft_bed_stronghold": "craft a bed from any three wool of one colour and enough wood, ready to set the stronghold spawn",
    "move_bed_clear": "take up a bed that stands inside the monster exclusion box around it and re-lay it in a pocket dug clear of the nest, so the respawn pinned at the stronghold is not inside the nest",
    "place_bed_stronghold": "walk to a clear spot beside the stronghold frame and lay the bed there - or re-click a bed already standing - pinning the respawn point at the stronghold; the host records a daytime click like a night sleep, so no night is waited for",
    # Phase 5, the Ender Dragon fight (see `actions/end.py`). The combat tools are the server's;
    # the loop only filters which one the moment allows and books it on the loaded entity.
    "carve_pumpkin": "wear a carried carved pumpkin as a helmet, so looking at an enderman never provokes it in the End; best-effort, never blocks the crossing",
    "enter_the_end": "step into the active end portal beside the stronghold to travel to the End and the dragon fight",
    "position_end": "walk to the central fountain of the End island so the obsidian towers, their crystals and the dragon load as entities to attack",
    "gather_end_stone": "mine end stone from the island for the server's crystal-tower staircases, which it builds from carried end stone when it cannot reach a caged crystal from below",
    "destroy_crystal": "destroy one loaded end crystal on its tower, by bow if one is carried or by a melee staircase otherwise; the crystals heal the dragon and must fall first",
    "shoot_dragon": "fire one full-charge bow shot at the flying dragon's body; the ranged answer while it circles and strafes, limited only by the carried arrows",
    "prepare_perch": "build and verify a low staging notch beside the exit fountain while the dragon flies, so the next landing can be met with a melee blow to the head",
    "attack_perch": "strike the dragon's head during a perch window from the prepared notch, then withdraw before takeoff; the melee answer while it sits on the fountain",
}

EDIBLE = {
    "bread", "apple", "cooked_beef", "cooked_porkchop", "cooked_chicken",
    "cooked_mutton", "cooked_rabbit", "cooked_cod", "cooked_salmon", "carrot",
    "potato", "baked_potato", "beetroot", "melon_slice", "sweet_berries",
    "rotten_flesh", "dried_kelp", "cookie", "mushroom_stew", "beef", "porkchop",
    "chicken", "mutton", "rabbit", "cod", "salmon",
}

# `EDIBLE` answers "can this be eaten at all", and it has to stay that broad: the reflex will eat
# rotten flesh rather than starve. But a *reserve* is a different question, and one list cannot
# answer both. Live: the chest at the base held 96 rotten flesh and nothing else, so the first cut
# of the banked-chest read read that as a full larder and withheld every hunt - a Nether crossing
# stocked with emergency food, which is worse than the hunting it replaced.
#
# So the three items that cannot carry a trip are named rather than counted:
#   rotten_flesh    4 hunger, and most of it poisons
#   dried_kelp       1 hunger, for a whole stack
#   mushroom_stew    6 hunger but it does not stack: 64 of them are 64 slots
# Rotten flesh is now emergency-only (used by the reflex, not banked), not thrown as junk.
PROVISIONS = frozenset(EDIBLE) - {"rotten_flesh", "dried_kelp", "mushroom_stew"}

# Pickaxe tier by registry prefix (tools[] reports e.g. {"class": "pickaxe", "tier": "wooden"}).
TIER = {"none": 0, "wooden": 1, "golden": 1, "stone": 2, "iron": 3, "diamond": 4, "netherite": 5}
STONE_PICK_TIER = 2
IRON_PICK_TIER = 3
DIAMOND_PICK_TIER = 4

# The game's rule: a block needs a minimum pickaxe tier or it breaks with no drop. There is no
# silk touch here, so iron ore drops raw iron - exactly what `smelt_iron` consumes (the mining
# bindings therefore ask for raw_iron, never for the ore block).
ORE_MIN_TIER = {
    "stone": 1,                      # cobblestone: any pickaxe
    "netherrack": 1,                 # netherrack: any pickaxe, and the Nether restock's block
    "coal_ore": 1,                   # coal: any pickaxe
    "iron_ore": STONE_PICK_TIER,     # wood breaks it; stone already yields raw iron
    "gold_ore": IRON_PICK_TIER,      # stone breaks it; iron or better yields raw gold
    "diamond_ore": IRON_PICK_TIER,   # wood/stone/gold destroy it
    "obsidian": DIAMOND_PICK_TIER,   # only diamond or netherite drop it
}

# Diamond armour in the order the bot should build it: most protection per diamond first
# (chestplate 8 armour / 8 diamonds, leggings 6/7, boots 3/4, helmet 3/5), so a partial set
# is already as useful as it can be. The number is the recipe's diamond cost; the item is
# `diamond_<slot>`. Armour needs no sticks, only a crafting table.
DIAMOND_ARMOR = (("chestplate", 8), ("leggings", 7), ("boots", 4), ("helmet", 5))
DIAMOND_ARMOR_COST = dict(DIAMOND_ARMOR)

# Shield: 6 planks + 1 iron ingot (3x3, so it needs a carried crafting table). It only blocks
# while it sits in the off-hand, so the craft is followed by an `equip` to that slot. Gated
# behind the iron pickaxe so it never spends the first three ingots that pickaxe needs.
SHIELD_ITEM = "shield"
SHIELD_PLANKS = 6
SHIELD_IRON = 1

# The bed's leaves, as the server's craft plan counts them: three *white* wool, or the twelve
# string that recipe turns into them (the 2x2 string -> white_wool shape in the recipe data).
# Wool of another colour is not a leaf: a fleece can only be dyed *from* white, so a pack of
# `gray_wool 1 + light_gray_wool 2` reads as three wool to a total-count gate and as nothing to
# the plan (live, run160 it108-345: `craft_bed` offered 22 times on three mixed-colour fleeces,
# 13 refused `[CRAFT_MATERIALS_MISSING] Missing leaf materials: string x4`, the run ending on
# `wait` with the bed never made).
BED_WOOL = 3
BED_STRING_COST = 12

# Pre-diamond combat kit. The loop used to dive to y<16 for diamonds with only an iron pickaxe;
# live (run12) that naked dive met a zombie and a creeper and died, and the recovery walk could
# not outrun the dropped stack's despawn. Before the first dive the bot now carries an iron
# sword and wears a full iron armour set, with the shield in the off-hand - iron is the only
# pre-diamond sword/armour the tree has. The pieces are ordered most protection per ingot first,
# exactly like the diamond set, so a partial set is already as useful as it can be.
IRON_SWORD_INGOTS = 2
IRON_ARMOR = (("chestplate", 8), ("leggings", 7), ("boots", 4), ("helmet", 5))
IRON_ARMOR_COST = dict(IRON_ARMOR)
# One `mine_iron` is a single `collect_block`, so the goal of a whole iron kit must not become one
# unbounded dig: cap the per-action count and let the loop re-offer the step for the rest.
IRON_MINE_BATCH = 8
# One `smelt_item` puts at most this many of a stack into the furnace. The room test has to use
# the same number as the resolve, or the offer and the action disagree.
SMELT_BATCH = 3
# Cooking gets a larger cap of its own. The raw meat is already gathered (the hunt banks it), so a
# cook in the Nether-prep lull is not interleaved with mining the way iron smelting is - it should
# clear the stock in a few actions, not thirty (run247 cooked ~21 meat three at a time). One coal
# unit smelts eight (`_furnace_fuel`), and a furnace at ~10 s/item cooks eight in ~80 s, well
# inside the action wait budget; so eight is one coal's worth per action.
# Wood is unaffected - its capacity of one binds before this cap does.
COOK_BATCH = 8

# Overworld -> Nether gate. A portal frame is ten obsidian with four cobblestone corners; the
# server's `build_structure portal_frame` builds exactly that from a carried stack, so the
# obsidian is never placed by hand. Obsidian is the one block the bot *makes* rather than finds:
# `mine_obsidian` walks to the nearest lava and pours the carried water onto it, then mines the
# obsidian that forms. The water itself needs a bucket (three iron) and the portal needs flint
# and steel (one flint and one ingot) to light.
PORTAL_OBSIDIAN = 10
PORTAL_CORNERS = 4
PORTAL_BLOCK = "nether_portal"
# --- The Nether expedition (phase 3) ---
# The goal the user set for the first trip: nine blaze rods, which are eighteen blaze powder (one
# rod makes two). The rods are only ever *carried* out of the Nether and turned into powder back
# in the Overworld, where a crafting table exists and the bot is not standing in a lava sea.
BLAZE_RODS = 9
BLAZE_POWDER = BLAZE_RODS * 2
BLAZE_MOB = "blaze"
BLAZE_ROD_ITEM = "blaze_rod"
BLAZE_POWDER_ITEM = "blaze_powder"
# How far a blaze may be for `hunt_blaze` to commit. Blazes hover, so `collect_mob_drop` has to
# close that distance itself; past this the bot is better off walking the fortress bricks first.
BLAZE_HUNT_RANGE = 24.0
# Blazes set themselves on fire when struck and answer with fireballs, so a hunt only starts from a
# healthy bot that is not already in a fight. This mirrors `_safe_spider_hunt`, but sits on the
# regeneration line rather than at the base combat floor: live, run171 it16 hunted a blaze at 15.6
# health, took contact at 15.1 (it17) and burned to death at it48 with nine rods and six pearls in
# the pack. A wounded bot's next fight at a spawner is the reflex's to lose, not a step to offer.
BLAZE_HUNT_HEALTH = 18.0
# How far a fortress landmark has to be to be worth walking to. Live, run104: the bot stood on a
# spawner at (94,39,86) for 100+ ticks, `navigate` answering `ok` with 0 metres moved, because the
# landmark it was told to walk to was the block under its own feet.
FORTRESS_MIN_M = 2.0
# --- The stronghold phase (phase 4) ---
# Twelve sockets activate the end portal. Up to four may generate pre-filled, the estimate and the
# locate each throw an eye, and about one throw in five shatters; sixteen eyes is the safe upper
# bound that still leaves enough after the throws to fill twelve empty sockets. The counts live
# here because the Nether gates need them: `nether_expedition_open` asks whether a top-up trip is
# wanted, and that predicate cannot reach into `stronghold` without an import cycle.
#
# The rod haul is sized on these numbers, not on a flat nine: the chain is rods -> powder -> pearls
# -> eyes -> frame, so the rods owed are the ones the *empty sockets* still need, and a rod carried
# from an earlier run is supply the demand already counts (see `_rods_target`).
END_PORTAL_SOCKETS = 12
# The eyes carried beyond the frame's empty sockets: the estimate throw spends one, and roughly one
# throw in five shatters. Four is the working margin; once the estimate is saved the buffer is no
# longer owed and the frame's sockets alone decide the count.
EYE_THROW_BUFFER = 4
ENDER_PEARL_ITEM = "ender_pearl"
ENDER_EYE_ITEM = "ender_eye"
ENDER_EYES = END_PORTAL_SOCKETS + EYE_THROW_BUFFER
ENDER_PEARLS = ENDER_EYES
# How far a bed may stand from the stronghold frame and still count as "beside it". The bed is the
# run's new respawn point, laid once the portal is lit; it only has to be within the chunk the
# frame loads so a death in the End lands the bot back at the stronghold, not the old base. Lives
# here (not in `stronghold`) because `predicates._bed_at_stronghold`/`_bed_stronghold_stance` read
# it, and `predicates` is imported before `stronghold` - a name defined there is not in this
# module's namespace when those functions run (it would raise `NameError` on the first call).
STRONGHOLD_BED_NEAR = 8
# The static clear radius around a *listed* spawner block: a bed candidate within it is dropped
# even before the loaded-hostile box check, because the cage spawns the moment its population
# loads (run320/run280: the frame room's spawner stood listed and the stance still offered the
# bot's own cell five blocks from it). Static complement to `_sleep_box_clear`, never a
# replacement: a spawner 16+ blocks off cannot refuse the sleep.
STRONGHOLD_SPAWNER_CLEAR = 16
# The vertical slack for the same test: the frame sits in a floor the bot may stand a step above.
STRONGHOLD_BED_NEAR_Y = 4
# How far out the run digs a bed pocket when every cell beside the frame sits inside the nest's
# exclusion box (see `SLEEP_HOSTILE_BOX_X`). Twelve blocks puts the bed clear of a spawner that
# stands on the frame itself, and it is still a short walk from the portal the respawn has to be
# within (the host's `respawn_within` is 128).
STRONGHOLD_BED_POCKET = 12
# The reach `_bed_at_stronghold` counts as "the stronghold bed": the bedside cells plus a pocket
# dug that far out. A bed outside it is a cave bed the run should take back up, not the pin.
STRONGHOLD_BED_REACH = STRONGHOLD_BED_NEAR + STRONGHOLD_BED_POCKET
# How many times the loop may throw away a remembered frame cell and re-locate before it stops
# trying. A `[PORTAL_NO_FRAME]` at the address it holds means the world has no frame there at all,
# and re-throwing the eyes is the only way to get a cell the server can see.
STRONGHOLD_FRAME_RELOCATE_MAX = 3
# When the Nether trip has to end. Blazes hit hard, so the bot leaves at a quarter of its health
# and well before it is hungry; both thresholds are checked on the state, never guessed at runtime.
NETHER_RETURN_HEALTH = 8.0
NETHER_RETURN_FOOD = 8.0
# How far the bot has to search before "no blaze and no fortress anywhere" counts as the end of
# the hunt rather than as open Nether seen for the first time (`_nether_hopeless`).
#
# Metres, not decisions. `NETHER_HOPELESS_AFTER = 24` counted ticks, and a tick is not search:
# live, run70, nineteen of the twenty-four ticks that ended the hunt were `body owner:
# hostile_reflex` - the bot stood at 108 m from its own portal and was shot at, and the budget
# was spent on being shot at.
#
# 1200, up from 700. The old number measured the cost in the world it was written for: its nearest
# fortress stood 580 m straight from the gate at (33,34) to (-300,513), and 400 stopped a hunt that
# had walked the whole way there and was still owed the last 180 - `nether_travel` only counts
# metres covered, and hostile avoidance, lava detours and reflex retreats make the walked line
# longer than the straight one anyway. A fortress per region is the vanilla promise, so a few
# hundred metres is the ordinary price and the long cases are not rare. The budget is a floor, not
# a leash: a fortress loaded into scan suspends the judgement, and the health and food gates end a
# trip that fights badly long before this number matters.
#
# It is 1200 now for the same reason the pearl budget moved to 1500: a hunt that used to spend its
# metres bouncing on one ledge now covers real ground (see `_retreat_heading` and `BOXED_CLOSEST_M`),
# so the detour around a lava sea costs what it actually costs instead of reading as a stall. In the
# current world the rod trips found their fortress within 186-235 m of the gate (run260 it91-110,
# run253 it93, run256 it206), so the extra room is only ever spent where the fortress genuinely is
# not in reach - and the tick backstop (`NETHER_HOPELESS_TICKS`) still ends a trip that walks nothing.
NETHER_SEARCH_M = 1200.0
NETHER_HOPELESS_TICKS = 120
# How many blocks short of the exit portal the way-home walk aims. `navigate` refuses a target
# that is an active portal cell outright (`[NAVIGATION_PORTAL_INTENT_REQUIRED] Use
# enter_nether_portal to enter this active portal`), whatever its `range` - so the walk aims at a
# standable doorstep this many blocks out on the bot's own side instead, clear of the two-wide
# interior and its obsidian frame. Three keeps the stop at the gate's threshold yet well inside
# the scan radius, so the portal block loads and `_exit_portal_cell` crosses on the next tick
# (live, run99 it347-599: the old aim straight at the portal cell was refused 178 times, the
# walk never started, and the bot starved at a gate it could see but never reach).
NETHER_GATE_APPROACH = 3
# How close to a march's compass line the loaded gate has to sit before the line is turned aside
# (`_heading_off_the_gate`). 60 deg is the widest angle a `navigate` route is willing to bend
# around an obstacle: wider than that and the march walks past the gate rather than into it.
GATE_HEADING_AVOID_DEG = 60.0
# How far a lone spider may be for a *single* string (`_safe_string_hunt`, repairing the Nether
# bow). Wider than the bed-chain's spider guard, which is about three strings at once.
STRING_HUNT_RANGE = 24.0
# Nether exit is staged in hops when the distance to the gate is larger than this (meters).
# Pathfinder search timeout is 2000ms, which in sparse/lava-heavy Nether terrain works up to ~120 m.
# Stages the exit into intermediate waypoints (120 m per hop) until close enough for direct crossing.
NETHER_EXIT_STAGING_DISTANCE = 120.0
# How many times a hop the terrain refused may halve before the loop stops shrinking it, and the
# floor it shrinks to. Live, run149: the 120 m hop aimed at the gate's own height landed in mid
# air sixteen times - the same cell, the same `[NAVIGATION_TARGET_UNSUPPORTED]`, the bot never
# moved - while the ground under its own feet was right there. Halving brings the target back onto
# terrain the walk can start from.
NETHER_EXIT_HOP_SHRINKS = 2
NETHER_EXIT_HOP_MIN = 30.0
# The shortest a hop may be cut to by the scaffold the pack carries (see `_exit_hop`). A hop is a
# bridge: one carried block per metre of air it crosses. Below this the pack cannot place anything
# worth walking to, and the tick belongs to digging the blocks the crossing needs, not to a search
# that gives up on eight metres of air.
NETHER_EXIT_HOP_FLOOR = 8.0
# The exit portal stands where the crossing left it, and a ravine or a dug shaft can put the body
# far below that cell. Live, run210 it518-520: the bot stood at (-6.5, 18.0, -2.5) with the gate
# remembered at (-10, 66, -4) - 48 blocks under the frame - and `enter_nether_portal` answered
# `[PORTAL_STOPPED] ... no path or usable partial route found ... closest node was -9,18,-4` three
# ticks in a row. The pathfinder's closest reachable node was the body's own height: a crossing is
# only attempted when the frame stands within this many blocks above the feet, otherwise the exit
# is climbed in steps the way a long walk is staged into hops.
NETHER_EXIT_CLIMB_REACH = 12.0
# Blocks of height one climb step takes, and the floor it shrinks to when the column keeps refusing
# it. 16 is a pillar the 2000 ms search can plan; a 48 block climb in one target is not.
NETHER_EXIT_CLIMB_STEP = 16.0
NETHER_EXIT_CLIMB_MIN = 4.0
# How close the body has to be to the gate's column before the climb takes the tick. The climb aims
# at the gate's own cell, so a bot 100 m off is asked to walk 100 m and pillar up in one navigate:
# the search times out and the exit never starts (live, run290 it44-47, the body 108 m from its
# gate and 17 blocks under it, three hops refused in a row). The staging distance is the walk's
# bound, not the climb's.
NETHER_EXIT_CLIMB_SPAN = 12.0
# How far a wave may walk from its own gate once the pack holds something worth bringing back.
# The pearl budget (`NETHER_PEARL_SEARCH_M`) counts metres *walked*, and a Nether path is never
# straight: run203 covered 3998 m of ground and ended 700 m from the gate, at 4 health, with 16
# pearls and 9 rods in the pack and no route back - the pathfinder answered
# `[NAVIGATION_STOPPED] ... no path found ... visited 1 nodes` three ticks in a row and the bot
# walked into the lava it was boxed in by. A haul is only worth the walk if the walk exists, so
# past this distance a wave that already carries pearls or rods turns for the gate instead of
# covering more ground. 400 m is three of the staged hops below.
NETHER_GATE_LEASH_M = 400.0
# How close the frame of the Nether exit has to be for `light_portal` to strike it. The gate cell
# is remembered from the crossing, so an obsidian within this reach of it is the frame itself; a
# hit further out is a Nether deposit and striking it would be a walk to a gate the scan never
# saw.
NETHER_EXIT_FRAME_REACH = 8.0
# Minimum food items (count >= 24) required in pack before any Nether trip. Without this,
# pearl waves end in starvation (hunger reaching zero) far from home. Nether movement costs hunger
# fast; 24 items give enough margin before NETHER_RETURN_FOOD (8.0) forces the exit.
NETHER_FOOD_MIN_RESERVE = 24
# The same reserve when the pack can brew its own meals: a bowl, a red and a brown mushroom are
# three slots that renew themselves - the bowl comes back from every meal and the mushrooms
# regrow, in the Nether as well (both grow on netherrack). So a bot that can brew does not need a
# 24-item larder before it crosses, only enough to reach the first mushrooms.
#
# This is the floor while the larder can still be filled: below it, `enter_portal` waits for the
# hunt or the pantry. Live, run153: 23 edible items, full hunger, no animal inside the daylight
# reach - `enter_portal` was withheld by one item and `wait` held the base until the iteration
# limit.
NETHER_FOOD_RENEWABLE_RESERVE = 8
# The absolute floor once nothing is reachable at all. The prep gate already lets an unreachable
# reserve drop out, so a burning gate must not wait on food no walk can bring; but crossing with
# an empty pack starves. Live, run193 it505-599: six edibles, a cow at 156 m (past the 128 m
# reserve walk) and no mushroom - `enter_portal` stayed shut for 94 ticks while the only offers
# were `wait` and `sleep`. Below this floor the bot still holds, whatever is (not) in reach.
NETHER_FOOD_EMERGENCY_FLOOR = 4
# The carried floor a food bank leaves in the pack. `stow_surplus` deposits provisions above it
# and `take_stored_food` tops the pack back up to it, so the two can never chase each other
# (run77's pack-and-chest shuttle). It is the same number a crossing wants carried, so the deep
# larder lives in the chest - where a death cannot take it - and this much rides along.
FOOD_BANK_KEEP = NETHER_FOOD_MIN_RESERVE
STEW_ITEM = "mushroom_stew"
BOWL_ITEM = "bowl"
# Both are needed: a stew is one bowl, one red and one brown mushroom.
STEW_MUSHROOMS = ("red_mushroom", "brown_mushroom")
# How many stews one brew makes at most. Stews do not stack, so the bowl comes back and the
# mushrooms are renewable but the slot budget is not - a couple of meals per trip is the idea.
# The batch is a ceiling, never a request: `_stew_brewable` caps the count by the mushrooms and
# bowls the pack actually holds (run170 it32-35 asked for two with one of each carried and was
# refused four ticks running).
STEW_BATCH = 2
# --- The mushroom pantry (`gather_mushrooms`) ---
# Both mushrooms regrow where they stand - on netherrack as much as on overworld soil - so the
# pantry is stock rather than a hunt: one stack of each kind is two slots of food that comes back,
# and the Nether has neither trees nor herds. The cap is a ceiling, never a request: the step stays
# offered while a stack is below it, and Laya decides whether to take the tick. It stops on its own
# once the larder is full, because the offer shares the hunt's reserve gate.
MUSHROOM_CAP = 64
# One `collect_block` call digs at most `MAX_COLLECT_BLOCKS` (32) in the MCP server, so a batch
# larger than that is a call the server cannot answer.
MUSHROOM_BATCH = 32
# The batch while the stew kit is still incomplete - a bowl and one of each kind. A full stack is
# only worth digging once the kit brews, because the kit is what makes the pantry food at all.
# Live, run193 it279: 32 red mushrooms picked while brown was not in the scan, the pack at 34/36,
# and the brown that appeared at it282 could not get a slot - the kit stayed incomplete through the
# death. Seeding one kind first and letting the next tick fetch the other keeps a slot free.
MUSHROOM_SEED = 2
# --- The fishing route (`fish_food`; docs/fishing-design.md) ---
# The fourth Overworld food route, for the gap the other three leave: no animal within the
# daylight reach and no mushroom in the scan. The rod is craftable - three sticks and two string
# (the 2026-12-07 recipe probe: the planner DB resolves it exactly so), and a plank is two sticks,
# so the tree costs `FISH_ROD_STICKS` stick-equivalents - carried sticks plus two per plank unit,
# logs counting as four planks - plus `FISH_ROD_STRING` string. The rod is a 3x3 recipe, so the
# pack must also carry the table it is crafted at.
FISH_ROD_ITEM = "fishing_rod"
FISH_ROD_STICKS = 3
FISH_ROD_STRING = 2
# One `fish` call lands between these many catches, sized to the reserve shortfall (one catch per
# four items short) and clamped, because a bite is a random 5-30 s wait and one call should not
# outlive the executor's 300 s wait. The server stops at the count, at `FISH_SESSION_MS` or on
# interruption, whichever first, and returns what landed - a partial haul is fine.
FISH_CATCH_MIN = 2
FISH_CATCH_MAX = 8
FISH_SESSION_MS = 240_000
# How far the water may sit and still be a fishing spot. The scan reads `RESOURCE_RADIUS` (64 m)
# already, so this is the same bound stated where the predicate lives: a water cell past it is
# not a shore the bot can walk to for a bite.
WATER_REACH = 64.0
# Cells `clear_frame` will not dig even when the build refused them: the frame's own block and the
# fluids and bedrock a `collect_block` cannot safely break. A container the movement policy would
# not dig unasked (a furnace, a chest) is exactly what the step is for, so it is not listed here.
FRAME_UNDIGGABLE = frozenset({"nether_portal", "lava", "flowing_lava", "water", "flowing_water",
                              "fire", "soul_fire", "bedrock"})
BUCKET_ITEM = "bucket"
WATER_BUCKET = "water_bucket"
FLINT_ITEM = "flint"
FLINT_STEEL_ITEM = "flint_and_steel"
BUCKET_IRON = 3
FLINT_STEEL_IRON = 1
# Gravel dug for one flint; the drop is a one-in-ten roll, so a batch and a repeat is the plan.
FLINT_GRAVEL = 16
# How close obsidian must be to be mined rather than assumed missing. Water poured on lava forms
# obsidian at the bot's feet; the natural deposit sits tens of blocks down in the same lava caves
# and never comes inside this reach, so the test keeps the dig shallow instead of tunnelling to it.
OBSIDIAN_REACH = 6.0
# How near the bot must be to a lava cell before the bucket can be emptied into it.
POUR_REACH = 4.5
# How far apart two lava cells may be and still be the same pool. The server's own cast search
# groups lava sources within 8 blocks of one another (`LAVA_POOL_RADIUS` in `cast-targets.ts`),
# so a stance inside that radius is a stance of the body the bot already stood beside.
LAVA_POOL_RADIUS = 8.0
# How far in height `approach_lava` will walk to inspect a lava body. The walk exists to close the
# last few blocks before the scan lists the level-0 source, not to descend the map to a flow that may
# never form obsidian: the pathfinder's failures are vertical (the Nether-exit climb leash reads the
# same way), and run148 spent 50 ticks walking down to flows 55 blocks under the base. A body a flat
# walk away is still reached (live, run114: the pond the run's frame was paid from sat 60 blocks off
# the anchor and no source was listed before the walk). Horizontal distance is not capped: the walk
# is how the scan learns about the source, and a flat walk is what the run114 frame needed.
LAVA_WALK_LEASH = 48.0
# Fruitless lava walks on the same pool before it is retired for a while. A walk that ends short of
# its pour stance and is followed by a base step (or another body) can repeat for a whole run -- the
# body covers the same twenty-four blocks, the stance never opens, and no obsidian is formed (live,
# run213 it101-141: twenty `mine_obsidian`/`go_home` round trips). Three strikes retires the pool;
# any obsidian gained clears the count, and the retirement is a countdown, so the pool returns once
# the ground around it has had time to change.
LAVA_POOL_RETIRE_AFTER = 3
LAVA_POOL_RETIRE_TICKS = 120
# How many obsidian one server-side cast asks for. The dig itself opens the pool: `cast-obsidian.ts`
# breaks up to `EXPOSING_BREAKS = 3` blocks of cap to get a sight line, pours, scoops the bucket back
# and mines what formed, all inside one `collect_block`. Six keeps the whole frame within two casts
# while leaving the break budget (requested + `MAX_EXTRA_BREAKS = 4`) room for the three cap blocks.
OBSIDIAN_CAST_BATCH = 6

# Decisions a bot may spend off its feet in water before `escape_water` owns the tick. The rescue
# exists because work that needs the feet planted cannot run from a floating stance, not because a
# floating body can run nothing at all: the server navigates a swim now, so a goal that crosses
# water must get to finish (live, run15: the goal walked east into a flooded flat and the rescue
# walked it straight back -- 155 rescue walks against 30 diamond digs, 157 cancellations, no
# diamonds).
WATER_RESCUE_AFTER = 2

# Low-value carried blocks no recipe here wants. When the pack fills up a gathering action is
# refused with `[INVENTORY_FULL]`, so the loop sheds these to make room. Deliberately excludes
# anything a recipe consumes: cobblestone (portal corners, furnace), planks/logs/sticks, wool,
# string, coal, iron, flint, gravel, obsidian and food.
# Rotten flesh is no longer junk; it is now used as emergency food.
JUNK_ITEMS = ("tuff", "calcite", "diorite", "andesite", "granite", "cobbled_deepslate",
              "deepslate", "dirt", "coarse_dirt", "pointed_dripstone", "lapis_lazuli",
              "leather", "bone", "raw_copper", "glow_ink_sac",
              "egg", "mossy_stone_brick_slab", "sand", "dripstone_block",
              # Decor and drops the chain never crafts, trades or places. Each of these was read
              # in a full pack of a live run and named nowhere in the recipes: amethyst and
              # polished tuff from the stronghold's own rooms, bricks and moss carpet from a
              # leveled base, mossy cobblestone from the same dig, wheat seeds from every grass
              # block the pathfinder walks over, gold nuggets from a piglin barter that only
              # spends ingots, and spider eyes from a spider killed for its string.
              "amethyst_block", "polished_tuff", "brick", "moss_carpet", "mossy_cobblestone",
              "stone_bricks", "glass", "wheat_seeds", "gold_nugget", "spider_eye")

# Whole families that are rubbish wherever the bot stands, not only on the march: a sapling is
# never planted (the chain grows no tree), a banner and terracotta are never crafted or placed.
# They were march-only clutter (run175), which left a base pack holding six saplings and a stack
# of terracotta that no step could name.
JUNK_SUFFIXES = ("_sapling", "_terracotta", "_banner", "_glazed_terracotta")

# Extra rubbish shed only on the stronghold march (`_striding_to_stronghold`). The descent to the
# frame shovels up deepslate and biome clutter, and the pack still carries Nether leftovers from the
# expedition - but the march never returns to base, so a full pack has to shed on the ground rather
# than walk ~2000 blocks home (run175). These sit on top of `JUNK_ITEMS` and apply *only* in that
# phase: `gravel` and `redstone` are on `KEEP_MATERIALS` for the ordinary run, where a drop would be
# a mistake. Nothing with a recipe or a trade value is here, and no building block (cobblestone,
# stone) or wood (warped/crimson stems and planks are the Nether's only lumber) - only the
# decorative blocks Laya never spends. The user named these on run175's pack; the symmetric
# categories (crimson beside warped, every terracotta/banner/sapling colour) are folded in so a
# crimson forest sheds the same as a warped one and we do not revisit this for the next colour.
STRONGHOLD_MARCH_JUNK = frozenset({
    "bamboo", "spider_eye", "lead", "magma_block", "redstone", "gravel", "red_sand",
    "warped_nylium", "crimson_nylium", "warped_fungus", "crimson_fungus",
    "warped_roots", "crimson_roots", "nether_sprouts", "weeping_vines", "twisting_vines",
    "warped_wart_block", "nether_wart_block", "shroomlight",
    "soul_sand", "soul_soil", "basalt", "smooth_basalt", "blackstone",
})

# Geometry of the gear the tech chain upgrades through, weakest material first. A carried tool
# or armour piece of a lower tier than the best the bot already carries, wears or holds is dead
# weight no recipe here wants, but `_junk_carried` cannot see it either (the name is a real tool),
# so a full pack of nothing else never sheds and every slot-needing action answers
# `[INVENTORY_FULL]` forever (live, run28: a pack of the iron kit and the stone/wooden picks
# stalled on `craft_table` and on every mob drop). The gold helmet keeps piglins off in the
# Nether, so it is never shed even though a diamond helmet outranks it.
_TOOL_KINDS = ("pickaxe", "axe", "shovel", "hoe", "sword")
_ARMOR_KINDS = ("helmet", "chestplate", "leggings", "boots")
_GEAR_RANK = {"leather": 1, "golden": 1, "wooden": 1, "stone": 2, "chainmail": 2, "iron": 3,
              "diamond": 4, "netherite": 5}
_GEAR_KEEP = ("golden_helmet",)

# Home base. The run keeps one anchor on the surface; the bed, the portal frame and the chest
# all stand there, and the bot walks back to it to deploy them. Eight planks make a chest, which
# is how a full pack sheds surplus blocks without scattering them on the ground.
CHEST_ITEM = "chest"
CHEST_PLANKS = 8
# The wood a run deep underground can break without climbing back to a tree: the plank walls of
# the stronghold and mineshaft corridors it is standing inside. `collect_block` matches a block
# name exactly - only `logs` is a family selector on the host - so the request names the exact
# plank the scan found, not a "planks" family.
STRUCTURE_PLANKS = ("oak_planks", "spruce_planks", "birch_planks", "jungle_planks",
                    "acacia_planks", "dark_oak_planks")
# How far off a plank wall has to be for the body to break it without digging to it. The host
# mines within a few blocks of reach, so a plank inside this is already at arm's length; one
# further in sits behind rock, and rock needs a pickaxe.
PLANK_REACH = 6.0
# The overflow cells of the base's storage network, in the order they are filled: behind and
# beside the main chest at `(bx, by+1, bz+1)`, marching in +z -- away from the furnace (at
# `bz-1`) and from the portal's frame plane (which runs along `z == bz`, so no
# candidate ever touches it).
STORAGE_SITES = ((0, 3), (-1, 2), (1, 2), (-1, 1), (1, 1), (-2, 2), (2, 2),
                 (0, 4), (-2, 3), (2, 3), (-2, 1), (2, 1), (-1, 3), (1, 3),
                 (-2, 4), (2, 4))
# The cell the layout wants for the base's first chest, ahead of every overflow candidate.
CHEST_SITE_FIRST = (0, 1)
# Blocks the movement policy will not break without an explicit removal request: the loop's own
# furniture. `make_room` digs a cell to clear a placement, and a bed standing in it stays where it
# is (live, run154: six `place_chest` ticks and two digs against the bed the gate sleep had laid
# on the chest's own cell).
UNDIGGABLE_BLOCKS = frozenset({"white_bed", "crafting_table"})
# How close to a chest's centre the bot must stand for `use_container` to work the cell itself;
# farther off, the storage label walks there under its own name first.
STORAGE_REACH = 4.0
# Hunger at which a hunt is worth walking even with bare hands: below it the starvation
# damage is certain, while the unarmed hunt is only a risk. run83 died twice at hunger 20,
# where nothing at all forced the unarmed walk - so the number sits well under the eating
# reflex (`EAT_HUNGER` 14), which would have let the same walk through at half hunger.
HUNT_STARVE = 8.0
# How close the bot must be to the base to lay blocks out there: feet within this many blocks
# of the anchor in x/z (one more vertically, so a step up or down still counts).
BASE_RADIUS = 4.0
# How far the bot's feet may sit from the surface cell it last learned for *its own* column and
# still count as "on the surface" for the base. The base belongs under open sky, and a mined
# tunnel's `air` reads the same as sky, so the depth below the probed surface is the only reliable
# test. A one-block scoop or slab at the column's own surface still opens to the sky, so a small
# margin stays; anything more is a cave floor, and a cell learned for a *different* column never
# counts at all (`_at_surface`).
BASE_SURFACE_TOL = 2
# How far below the base's own floor the body has to be before climbing out is its own job, with a
# base already standing. Live, run297 it269-272: the bot sat at y=-24 with its base at y=71, the
# eye of ender could not fly, and System 2 named `surface_up` in four plans in a row while the
# resolver refused it every time because a base existed. The plan was unexecutable, so the
# escalation recurred on the same unresolved label.
UNDERGROUND_CLIMB_BLOCKS = 8.0
# How far the respawn bed must stand from the lit gate, measured in blocks (Chebyshev) in the
# horizontal plane between a bed cell and any `nether_portal` block. Sleeping sets the respawn
# point to the bed's *own* cell, so a bed laid in the opening - or against the frame - drops the
# bot straight into the gate on its next death, which teleports it to the Nether within seconds
# (live: the bed sat in the opening, respawn at the gate, the Nether three seconds later, and the
# bed then stood behind the lit gate where it could not be reached). Two blocks is the clearance
# that keeps the bed on the ground *beside* the frame; the `sleep` server lays a carried bed on
# the nearest flat footprint, so `place_bed` walks the bot to a stance whose whole footprint is
# this far from the gate rather than trusting the anchor it happens to stand on.
BED_PORTAL_CLEARANCE = 2

# How far the `sleep` server looks for a standing bed: "[BED_NOT_FOUND] No unoccupied bed found
# within 32 blocks". A bed the scan sees beyond it cannot be slept in from where the bot stands.
SLEEP_BED_REACH = 32.0
# How far the `sleep` server looks for a flat footprint when it has to lay a carried bed:
# `placeCarriedBed` searches bed footprints within four blocks of the body. Live, run156 it48-55:
# four `sleep` ticks on a slope at (54,67,187) each answered "[BED_PLACEMENT_FAILED] No nearby
# supported 2-block flat ground found to place a bed" - the ground read there held exactly one
# standable cell, the one the bot was standing on.
BED_FOOTPRINT_REACH = 4
# The gate bed's ground is built, not found. The frame plane runs along `z == bz` with its bottom
# row on the floor `by`, so the first row the clearance rule leaves open is two cells in front of
# it: at `dz = 1` the cell beside the frame's own column sits one block from the opening, and
# `_clear_of_gate` asks `BED_PORTAL_CLEARANCE` of the stance *and* its four neighbours. The pad is
# one row's three cells at feet level `by + 1`, running west from the anchor: the stance the bot
# stands on and the two cells the bed lies on. The second row, two cells behind the frame, is the
# fallback a chest or the furnace can push the bed onto. `prepare_bed_pad` digs what sits in those
# cells and stands cobblestone under any whose floor is missing - `flatten_home_base` can only
# take ground away, never give any back.
BED_PAD_ROWS = (((0, 2), (-1, 2), (-2, 2)), ((0, -2), (-1, -2), (-2, -2)))
BED_PAD_BLOCK = "cobblestone"
# How close the body has to be for that search to end in a sleep. Minecraft accepts the bed click
# only within two blocks of the bed's top centre (`distanceToSquared(x+0.5, y+1, z+0.5) > 4`
# refuses it), and mineflayer's `sleep` reaches the same check before activating the block. Live,
# run121 it100-103: the bot stood at (-9.3,70,-52.5) with the bed at (-10,70,-51) - 1.7 blocks off
# in plan, but a full block above the bed's own level, 5.04 squared - and four identical
# `[BED_SLEEP_REJECTED] bot is not sleeping` ticks followed.
BED_SLEEP_CLICK = 2.0
# Blocks the ground scan reads with open space over them that the server's pathfinder will not
# accept as a place to stand. A bed is a half-block: the cell above it is not a stance, and a
# `navigate` to that column is refused outright. Live, run153 it77-80: the gate bed at
# (-43,70,89) came back from the scan with `air` over it, `_known_footings` turned the cell above
# it into the sleep stance, and four `sleep` ticks answered "[NAVIGATION_TARGET_UNSUPPORTED] No
# usable footing was observed within 0 blocks of -43, 71, 89. No ground was found within 64 blocks
# below it." A lit gate is not a floor either. Containers are not floors either: live, run187
# it185-230, the base chest at (-99,70,-74) scanned with `air` over it, the cell above it became
# the sleep stance, and 32 `sleep` ticks answered the identical refusal against it. The ground
# query counts a container's own column as empty, so the body walks beside it, never on it.
NON_FOOTING_BLOCKS = ("white_bed", PORTAL_BLOCK, "chest", "trapped_chest", "barrel",
                      "furnace", "smoker", "crafting_table")
# A night sleep away from the base needs open ground and no monster at hand. Minecraft refuses a
# sleep with hostiles near the bed but sets the respawn point first, so a refused sleep still
# pins the respawn wherever the bed was laid: run87 slept at y=-10 in a zombie cave (it193-197,
# five `[BED_HOSTILES_NEARBY]`), the bed stayed, and the bot fought down to 0.2 health with its
# respawn among the zombies. The hostile radius is wider than the game's own eight blocks, so the
# bed is never laid for a sleep that will be refused. Underground means feet (or a bed) more than
# `SLEEP_DEPTH_TOL` below the base floor - or below `SURFACE_FALLBACK_Y` while there is no base -
# where the night changes nothing and a bed is only a respawn point inside rock. The margin is
# wide because the base can stand on a hill above a valley's open ground; reading a valley as a
# cave only skips one sleep, reading a cave as ground lays the respawn in it.
SLEEP_HOSTILE_CLEAR = 12.0
SLEEP_DEPTH_TOL = 16
SURFACE_FALLBACK_Y = 56
# The box the game checks around the *bed* before it lets a sleep happen: any hostile within 8
# blocks horizontally and 5 vertically of the bed block makes `sleep` refuse. The host reads the
# same numbers (`HOSTILE_SLEEP_HORIZONTAL_RANGE`/`HOSTILE_SLEEP_VERTICAL_RANGE`). A bed's spot is
# a different question from the body's: run280's frame bed at (2093,-9,717) sat 8.0 blocks from
# the nearest silverfish while the bot itself stood 4 blocks away, so the body-centred
# `SLEEP_HOSTILE_CLEAR` read "safe" on a bed the server would never let it sleep in.
SLEEP_HOSTILE_BOX_X = 8
SLEEP_HOSTILE_BOX_Y = 5
SLEEP_HOSTILE_BOX_Z = 8

# Passive food animals and the raw drop `collect_mob_drop` should ask for.
FOOD_MOBS = {"cow": "beef", "pig": "porkchop", "chicken": "chicken",
             "sheep": "mutton", "rabbit": "rabbit"}
# Raw -> cooked; cooking needs a carried furnace and fuel.
COOKED = {"beef": "cooked_beef", "porkchop": "cooked_porkchop",
          "chicken": "cooked_chicken", "mutton": "cooked_mutton",
          "rabbit": "cooked_rabbit", "cod": "cooked_cod", "salmon": "cooked_salmon"}
# Saturation each edible restores (Minecraft's hidden hunger buffer): cooked meat keeps the bot
# fed far longer than bread or raw meat, and rotten flesh barely counts. `_first_edible` eats the
# richest carried food first, so a full pack is spent on steak before bread. Golden carrots
# (14.4, the best food in the game) would top the list, but they need carrots and gold, which
# this bot neither farms nor mines -- cooked meat is the richest food within its reach.
FOOD_SATURATION = {
    "cooked_beef": 12.8, "cooked_porkchop": 12.8, "cooked_mutton": 9.6, "cooked_salmon": 9.6,
    "cooked_chicken": 7.2, "mushroom_stew": 7.2,
    "bread": 6.0, "baked_potato": 6.0,
    "cooked_rabbit": 5.0, "cooked_cod": 5.0,
    "carrot": 3.6, "apple": 2.4,
    "beef": 1.8, "porkchop": 1.8, "rabbit": 1.8,
    "chicken": 1.2, "mutton": 1.2, "beetroot": 1.2, "melon_slice": 1.2,
    "rotten_flesh": 0.8,
    "potato": 0.6, "sweet_berries": 0.6, "dried_kelp": 0.6,
    "cod": 0.4, "salmon": 0.4, "cookie": 0.4,
}
# Minimum edible items to keep banked. 16 is the floor held through the tech tree; the Nether
# wants far more -- hunger drains fast while sprinting and fighting there and a death drops the
# whole pack -- so the target deepens in the daytime lull once the gate frame stands (see
# `_food_goal`). The reserve sits at the crossing floor (`NETHER_FOOD_MIN_RESERVE`, 24): the
# lull hunts no deeper than a trip actually carries. Live, run258 it79-126: the frame stood
# and the pack held 46 edibles, yet `light_portal` stayed off the offer for 47 ticks because
# the gate wanted 64 - a hunt past what the expedition can eat.
FOOD_RESERVE = 16
NETHER_FOOD_RESERVE = 24

# Hunger floors for eating live in `perception` now, so the narrative and these gates cannot
# drift apart: the sentence that tells the model "not regenerating" has to mean the same number
# as the gate that withholds nothing. EAT_HUNGER is the survival floor the reflex has always
# used; REGEN_HUNGER is Minecraft's natural regeneration threshold.
HEALTH_MAX = 20.0
# Health under this hands a hostile `yes` to the survival policy (`brain.danger_matters`): the
# body is at risk, so the loop stands aside while the server's reflexes fight and eat.
RECOVER_HEALTH = 15.0
# Defers in a row that took no damage and saw no reflex act (`graph.Agent._note_defer`). After
# this many the policy is not doing anything with the tick: above `RECOVER_HEALTH` the loop
# works again (run86, blazes at a spawner that no longer attacked), and below it the loop takes
# the tick only to recover (`_recovery_owed`).
DEFER_QUIET_TICKS = 5

# --- Nether prep (the daytime lull once the gate frame stands) ---
# Beyond the deep food reserve, the expedition wants a ranged answer, a piglin pass and building
# material. All of it is stocked in the same lull, so the run reaches the gate fully prepared:
#   * a bow with arrows -- the server's combat layer fires the bow itself (`survival.BASE_CHANGES`
#     `combat.bow`), so the bot only has to *carry* one and keep arrows in the pack; string comes
#     from spiders, feathers from chickens, flint from gravel, sticks from wood.
#   * a gold helmet -- one worn piece of gold armour is all it takes to keep piglins neutral; it
#     is carried until the Nether trip (worn it would displace the diamond helmet).
#   * a deep cobblestone stack for bridging over lava and gaps in the Nether. It is deliberately
#     *not* spent on a shelter around the arrival portal (decided 2026-10-18, docs/nether-prep.md
#     "(B) After arrival"): the exit stays unprotected for now, the way back is what matters.
# Every step is offered only while it can actually progress, so a material with no source (no
# spider, no chicken, no gold ore loaded) drops that step out and never blocks the run.
BOW_ITEM = "bow"
ARROW_ITEM = "arrow"
BOW_STRING = 3
NETHER_ARROWS = 16
# --- The End fight's arrow economy ---
# `NETHER_ARROWS` is the Nether gate's token reserve, not the goal. The dragon fight is fought at
# range against a moving target and spends arrows far faster than a Nether trip ever did, so the
# same supply chain (flint + stick + feather -> four arrows) keeps running through the daytime lull
# and the pearl procurement until this many arrows are banked. The level the entrance policy asks
# for is 32 (`portal-policy.ts`); 128 is four times that, with room for the fight itself.
END_ARROWS = 128
# A bow that breaks cannot be replaced in the End: there is no wood, no string and no crafting
# table down there. One carried spare is cheap next to losing the ranged answer mid-fight.
END_BOWS = 2
# The same argument for the sword. The perch fight is a long melee and a diamond sword lasts 599
# swings; a kit that crosses with one sword and nothing in the pack has no way to replace one that
# snaps on the island. The spare is demanded only once the worn piece is actually near the end
# (`LOW_DURABILITY`), so a full-health sword never holds the portal shut for a second craft.
END_SWORD_SPARE = 1
# --- The descent gate (harden before the dragon) ---
# The body steps through the portal only at full health and full hunger: hunger full is what
# drives the natural regeneration that closes a wound, and the wait below the gate is a meal,
# not a second fight. The gate reads the same `gs.health`/`gs.food` the fight candidates read.
END_DESCENT_HEALTH = 20.0
END_DESCENT_HUNGER = 20.0
# The host pauses the crossing below 16 edible items; 16 is the floor, not the goal. The run's own
# target sits above it so the fight starts with a buffer the island cannot replenish (tunable -
# the descent gate reads this one number). It drops out where no source is in reach, the same
# unreachable rule `_food_reserve_met` follows: at the frame nothing banks more, so the pack
# crosses as it stands.
END_FOOD_TARGET = 32
# A worn diamond armour piece below this fraction is recrafted before the crossing. The survival
# floor (`LOW_DURABILITY`, 15%) is too late for a fight with no anvil on the island - and none at
# the stronghold either, so there is no repair path (user call): the craft is the only replacement,
# demanded only while the diamonds for it are still banked.
END_ARMOR_FLOOR = 0.5
# --- The End fight itself (docs: the Phase 5 plan; the server owns the combat) ---
# The exit fountain the End island generates at the world origin. On arrival the bot stands on an
# obsidian platform offset from it, and nothing of the fight loads until the body is near the
# centre; `position_end` navigates here so the towers, crystals and dragon become loaded entities.
# The height is a guess at the arena's centre: a walk refused for missing footing there re-aims at
# the ground the server names (`Agent._note_end_fountain`, run321's column ground sits at y=61).
END_FOUNTAIN_CELL = (0, 64, 0)
# End stone the loop keeps on hand for the server's crystal-tower staircases. A caged crystal the
# bow cannot clear is reached by a melee staircase the server builds from carried end stone, and it
# reports a shortfall before building; this is the reserve `gather_end_stone` tops back up to, the
# same shape as `gather_scaffold` in the pearl hunt. End stone exists only in the End, so there is
# no Overworld pre-stack - it is mined on the island between crystals.
END_STONE = "end_stone"
END_STONE_RESERVE = 64
# The MCP server refuses a `collect_block` above this (Too big, -32602); every batch the brain
# sends must fit inside it (run322: a 64 end-stone batch was refused outright).
COLLECT_BLOCK_MAX = 32
# Below this health the fight stops attacking and heals instead: there are no potions or golden
# apples by design (consistent with the tech tree), so the only buffer is the diamond kit, the MLG
# water reflex and food eaten back up. `_must_eat` already owns an acute tick; this is the softer
# floor the combat candidates keep above before booking another attack.
END_HEALTH_FLOOR = 12.0
# The carved pumpkin worn as a helmet in the End: it hides the enderman gaze so a look never
# provokes one. Best-effort only - the server also carries a gaze guard - and worn from a carried
# copy, never crafted or carved here (that chain is too brittle to gate the crossing on).
CARVED_PUMPKIN = "carved_pumpkin"
# A carried stack holds 64 of its kind; past that the item needs a slot of its own. The drop
# sweep uses this to refuse a walk the server would answer `[INVENTORY_FULL]` to.
ITEM_STACK_CAP = 64
# How far a loaded dropped arrow/string may lie and still be worth the walk. This is
# `pick_up_items`' own maximum radius, so the sweep can target the drop's exact position.
DROP_SWEEP_RADIUS = 32.0
# Skeleton hunts are shield fights: a skeleton volleys from range and one unlucky exchange at low
# health ends the run. The server refuses a hostile quarry without a shield, so the guard below
# carries `_has_shield` as well as the health floor.
SKELETON_HUNT_RANGE = 24.0
SKELETON_HUNT_HEALTH = 16.0
# A skeleton cluster inside the hunt reach is a spawner worth camping. `collect_mob_drop` remembers
# the closest loaded spawner, waits `observe_for_ms` for quarry, and returns to that same spawner
# once. Camping is only offered below this many banked arrows, with at least this many skeletons
# inside the reach (the cluster is the only spawner evidence the state carries).
SKELETON_CAMP_SHORT = 32
SKELETON_CAMP_MIN_MOBS = 3
SKELETON_CAMP_BATCH = 16
SKELETON_CAMP_OBSERVE_MS = 20000
FEATHER_ITEM = "feather"
# Pickaxes carried into the Nether, the active one included. The expedition digs: netherrack for
# cover, obsidian for a return gate if the arrival portal is gone, and the frame if the bot has to
# re-light on the far side. A pickaxe that breaks out there ends the trip where it stands, and with
# `recover_drops` refusing the Nether (`_can_recover`) there is no way back to the tools - so the
# second one is made here, in the Overworld, where a broken pickaxe costs one craft_item. Live: the
# pack held exactly one `diamond_pickaxe` with the trip stocked and the gate lit.
NETHER_PICKAXES = 2
GOLD_HELMET_ITEM = "golden_helmet"
# Any worn gold armour piece keeps piglins neutral on sight, not only the helmet: the pass the
# whole Nether trip is fought around is one slot of gold, whichever slot it is (`_piglin_pass_gone`).
GOLD_ARMOUR_ITEMS = ("golden_helmet", "golden_chestplate", "golden_leggings", "golden_boots")
GOLD_HELMET_INGOTS = 5
GOLD_ORE = "gold_ore"
RAW_GOLD = "raw_gold"
GOLD_INGOT = "gold_ingot"
# --- Piglin barter for ender pearls (docs/stronghold.md) ---
# The pearl half of an eye of ender comes from trading gold ingots with adult piglins in the
# Nether rather than hunting endermen in the Overworld. Barter is random: a piglin throws back
# one item from its loot pool per ingot offered, so the reserve is a budget, not a guarantee, and
# each call caps the offers it is allowed to make. The gold is smelted at the base furnace before
# the crossing (there is no coal to smelt in the Nether) and carried down as ingots.
GOLD_BARTER_RESERVE = 16
BARTER_GOLD_BUDGET = 8
BARTER_PEARL_BATCH = 8
# How many barter calls one run may make before the route is written off. A piglin rolls once per
# ingot and the pearl entry of that roll is about 2% for 2-4 pearls, so a 16-ingot reserve buys
# roughly one pearl; without a cap the lull would keep digging gold for a barter that keeps
# missing, and the run would end on its iteration budget with the pearls still owed. Once the cap
# is reached the enderman hunt is the pearl source again.
BARTER_MAX_ATTEMPTS = 2
# A piglin must be this close before the bot trades with it: the `barter` call navigates to the
# piglin itself, and a long walk to a distant one is the same off-base drift the Overworld pearl
# hunt stalled on (run110). Beyond this range the bot marches the frontier instead.
BARTER_PIGLIN_RANGE = 32
# --- The pearl waves (docs/stronghold.md, "Nether in Wellen") ---
# The pearls are hunted in waves: the first Nether trip hauls only blaze rods and comes home to
# stow them (a death down there drops the whole pack), and only then do the pearl trips begin -
# gold dug fresh, carried down to barter, and endermen hunted in the Nether. Barter buys roughly
# one pearl a reserve, so most of the sixteen come from kills, and endermen live in the Nether's
# warped forests rather than at the fortress the rod trip targeted - so a pearl trip may have to
# roam to find one. This budget bounds that roam the way `NETHER_SEARCH_M` bounds the fortress
# hunt: metres of ground covered, not decisions, so the reflex ticks the bot stood still being
# shot at do not spend it. It used to be 400, shorter than the fortress budget on the theory that
# a warped forest was not a guaranteed region feature - but 400 m of *walked* ground is only about
# 200 m as the crow flies once the Nether's lava seas and ledges are pathed around, and the nearest
# recorded warped forest sits 76-350 m out (run168: 192 warped chunks mapped, the bot stood in one
# on 2 of ~120 Nether ticks). Every one of those trips turned home within sight of the treeline:
# run168 it161 stood 5.5 m from a warped chunk with an enderman 28 m off and the only offer was
# `collect_drops`, because travel had already passed 528 m.
#
# 1500 m, up from 900, because the trips that spent the old budget never got near a forest. The
# budget counts *walked* metres and a Nether path is never straight, so what 900 m bought was about
# half that as the crow flies: run260 it148 closed the roam at 898 m of ground covered with the
# body 495 m from its own gate, run256 it239 turned home at 475 m out, run239 it150 at 373 m - and
# in run260 no warped forest ever loaded into the scan at all, so the search ended having never
# seen the thing it was for. Doubling the metres doubles the strip of world sampled. The wave is
# still bounded twice over: `PEARL_MARCH_STALL_LIMIT` ends a trip whose routes never open, and
# `NETHER_GATE_LEASH_M` (400 m) turns a wave that already carries pearls or rods back to the gate
# long before this number is reached - the extra ground is only ever spent with an empty pack,
# where nothing is at risk.
NETHER_PEARL_SEARCH_M = 1500.0
# Marches in a row that brought the body nowhere (`[EXPLORATION_ROUTE_STOPPED]`) before the pearl
# wave gives up on the spot and comes home. A stopped march leaves the bot standing where it was,
# so the metre budget above cannot fill: live, run164 it159-161 asked for the same eastward bearing
# from (132, 41, 0) three times and got "no path or usable partial route found" each time — the
# body never moved a block, so `nether_travel` stayed put and the wave would have marched in place
# to the run limit. The marches turn by a quadrant per stall (`EXPLORE_STALL_TURN`) so a blocked
# line is tried from another side; after one full turn with no route at all, a relaunch from the
# gate is the cheaper answer, the same shape as the metre budget.
PEARL_MARCH_STALL_LIMIT = 4
# Degrees the next march turns after one `[EXPLORATION_ROUTE_STOPPED]`: a quadrant, so the four
# stalls the limit above allows sample all of them and the fifth cannot repeat the first.
EXPLORE_STALL_TURN = 90.0
# Chunk columns one pearl march extends the frontier by. The generic explore uses
# `EXPLORE_FRONTIER_CHUNKS` (2), a real step out of worked ground; a pearl march has a destination
# and aims to arrive, so a leg has to be long enough to cross the rest of a crimson corridor rather
# than re-decide every 32 blocks. Six is 96 blocks - under the tool's own eight-chunk ceiling.
PEARL_MARCH_CHUNKS = 6
# How close the nearest recorded warped forest has to be before the march stops aiming *at* it and
# starts sweeping *inside* it. `explore_frontier` with a `biome` target succeeds the moment the
# bot's feet are in that biome (including at the start of the call), so asking for it from inside
# the forest would be an instant no-op that re-offers on every tick. Inside `WARPED_ARRIVAL_M` the
# march switches to short legs (one chunk column) on the same bearing, which keeps the body moving
# through the forest instead.
WARPED_ARRIVAL_M = 32.0
# How many pearl trips the waves make before the Overworld enderman roam takes over as the
# fallback. Each trip crosses, hunts, and comes home to stow whatever pearls it got, so the cap
# bounds the round trips, not the time in any one of them (`_nether_must_return` already does
# that). Five, because a trip that barters once and kills a few endermen brings home two or three
# pearls, so five waves cover the sixteen with room for the ones a trip comes home empty.
PEARL_WAVE_MAX_TRIPS = 5
# How far the Overworld enderman roam may walk to the nearest unobserved chunk edge. The Nether
# march is bounded by `NETHER_PEARL_SEARCH_M` of ground it covers; the Overworld fallback had no
# bound at all, so it marched to whatever the server's frontier table happened to have. Live,
# run291 it125-134: the nearest frontier edge sat 533 and 505 blocks from the base, and each roam
# leg landed the bot there, the next tick's `go_home` walked it back, and the round trip burned the
# pack's food from 20 to 2 without ever loading an enderman. A search whose destination is half a
# kilometre off is a trek, not a search: the roam stays local and the ticks go to the steps that
# can actually open the pearl gate.
ENDERMAN_ROAM_M = 160.0
NETHER_COBBLE = 64
# How far the Nether stack may run below `NETHER_COBBLE` before `mine_stone` refills it. The surplus
# drop leaves exactly `NETHER_COBBLE` (`HOARD_KEEP`), and the next scaffold block took it to 63:
# `mine_stone` came up for the one block, and its `collect_block` hoovered up the whole pile just
# dropped beside the bot (live, run87 it177-179: 63 cobblestone and all the junk back in the pack,
# dropped again the next tick). One `mine_stone` batch of slack keeps the two lines apart.
NETHER_COBBLE_SLACK = 8
# Food hunting is the one gather that walks to a moving target, so it is bounded by
# daylight: a long walk to a distant animal is cheap in daylight, but after dark the bot
# only tops up from animals already at hand. The old unguarded hunt roamed ~180 m at
# night and was killed twice, losing a fresh iron pickaxe. Widening the day reach to 128 to
# make a stricter food gate reachable cost far more than it bought: live (run19b) the hunt
# walked the bot 150-200 m from the base, where the base-range latches re-open the portal
# chain and the bot stranded in water for 76 ticks, so the reach is back to the bound the
# death above produced.
FOOD_HUNT_RANGE_DAY = 64.0
FOOD_HUNT_RANGE_NIGHT = 16.0
# The lull's reserve walk. Live, run172 it35-168: 93 `wait` ticks at a lit gate while a herd
# (8 chickens, 3 cows, 2 sheep) sat loaded at 105-108 m - animals present in 174 of 174
# Overworld ticks, never inside the 64 m day reach. The walk is bounded rather than open
# because the unbounded version is the run19b failure above: it carried the bot 150-200 m out
# and stranded it in water for 76 ticks. `_food_reserve_walk_wanted` is what keeps it bounded
# and starts it from the base.
FOOD_HUNT_RANGE_RESERVE = 128.0
# A zombie hunted for its rotten flesh has to be this close (shared with `_safe_zombie_hunt`,
# which also uses it as the source test for the completion gate).
ZOMBIE_HUNT_RANGE = 24.0
# The health a chosen zombie hunt is picked at. It is a thrift floor, not a survival one: at
# `HUNT_STARVE` the same zombie is eaten regardless (`_food_target`).
ZOMBIE_HUNT_HEALTH = 18.0
# Quarries that fight back, so `collect_mob_drop` must run in the hunt stage.
# Blocks carried far past any plausible need: the run keeps at most this many of each item type
# when shedding surplus (general cap). The hoard keep is explicit for cobblestone so the banked
# Nether stack (`NETHER_COBBLE`) is never dropped.
HOARD_KEEP = {"cobblestone": NETHER_COBBLE}
HOARD_CAP = 64
# ... except the block the Nether crossing is built from. A hop across open air costs one block
# per metre of it, and the exit walk is staged in hops of `NETHER_EXIT_STAGING_DISTANCE` (120 m):
# a pack capped at 64 cannot bridge a gate 108 m off. Live, run290 it42: the shed took 320 of the
# 384 netherrack the march had hoovered down to the 64 cap, five ticks later the body stood at the
# end of a bridge with 19 blocks left and the gate 108 m away over a lava sea, and every hop
# answered `[NAVIGATION_STOPPED] search timed out after 4000 ms`. Two stacks cover the longest
# hop the staging ever asks for.
NETHER_BRIDGE_KEEP = 128

HOSTILE_HUNTS = {"spider", "zombie", "skeleton", "creeper", "enderman",
                 "witch", "blaze", "piglin", "zombified_piglin"}

# Mobs the server files under `kind: hostile` that do not start a fight on their own. Piglins and
# zombified piglins turn on a player only when provoked - by a hit, or by a ghast fireball that
# bounces back - and a fortress is full of them, so counting them as company closes every hunt
# guard. Live, run119 it221-224: a blaze 3.9 m away was never hunted because 53 zombified piglins
# stood 9.1 m off, and the bot took fireballs standing still with `hunt_blaze` never offered.
NEUTRAL_HOSTILES = frozenset({"piglin", "zombified_piglin"})

# The blocks the server will place while fighting - the `navigation.scaffold_blocks` the survival
# policy admits (`survival.BASE_CHANGES`). An enderman hunt roofs itself over as the mob teleports,
# and `collect_mob_drop` refuses with `[COMBAT_BUILD_MATERIALS_MISSING]` when fewer than six of
# these are carried at the build cell. Kept in step with `survival.py` by hand - predicates must
# not import the policy module.
#
# The three Nether names are the ones the pack actually holds down there. The admitted list is
# Overworld stock, and a bot stranded on a bridge answers `[NAVIGATION_STOPPED]` because the
# pathfinder may only place blocks from it: live, run290 it44-47, the body stood at (96,49,34) on
# a one-wide netherrack bridge with the gate 108 m away over a lava sea, carrying 19 netherrack,
# 16 smooth_basalt, 15 soul_sand and 7 blackstone - and every hop timed out. All three are full
# cubes with safe support, so they bridge and roof as readily as netherrack.
#
# The order is the policy's own preference order, and it is not cosmetic: `preferredScaffoldItem`
# takes the *first* carried name on the list and the route search counts only that item's stack
# (`remainingScaffolds = inventory.get(scaffold.itemType)`). A pack of 2 netherrack and 16
# smooth_basalt bridges two metres, not eighteen - see `_scaffold_stack`.
#
# Soul sand is deliberately not on the list. The policy validator only asks whether a block item
# is registered, but the selection that uses it asks for a full cube with safe support, and soul
# sand's collision box is 7/8 tall (`parkourTakeoff: "short"`, `navigate.test.ts`'s
# `[0,0,0,1,0.875,1]`): it is neither a scaffold the pathfinder may place nor a roof the combat
# reflex can build. Listing it would let `_scaffold_stack` count blocks the server can never put
# down.
SCAFFOLD_POLICY_BLOCKS = (
    "dirt", "cobblestone", "cobbled_deepslate",
    "netherrack", "basalt", "end_stone",
    "smooth_basalt", "blackstone",
)
COMBAT_SCAFFOLD_BLOCKS = frozenset(SCAFFOLD_POLICY_BLOCKS)
# How many scaffold blocks the bot must carry before an enderman hunt is offered. The server's
# defensive roof needs six at the selected cell; the fight rebuilds the roof each teleport, so a
# hunt started on bare six runs dry on the first one. Sixteen is a working reserve well under the
# `NETHER_COBBLE` (64) stack the wave carries, so a normally stocked trip clears it and only a
# depleted bot sits the hunt out (live, run112d it240-243: five netherrack left, the roof wanted
# six, and `hunt_enderman` refused four ticks running until the stuck guard dropped it). Short of
# the reserve with an enderman in reach, the pearl wave mines its own roof where it stands
# (`gather_scaffold`) instead of walking home for it.
ENDERMAN_HUNT_BLOCKS = 16
# How many blocks one `gather_scaffold` call digs. 32 is `collect_block`'s own per-call maximum
# (`MAX_COLLECT_BLOCKS` in the MCP server), so a single call refills a depleted wave to a full
# complement; the label stays offered while the reserve is still short, so a wave that spent
# everything digs as many calls as it needs.
SCAFFOLD_MINE_BATCH = 32
# The block the Nether restock digs. Netherrack is the Nether's own floor - `collect_block` digs
# the closest reachable matches without a coordinate - it drops itself without a silk touch, and
# it counts toward `COMBAT_SCAFFOLD_BLOCKS` as readily as cobblestone (run169 came home from a
# warped forest with 7 netherrack and no cobblestone, after two hunts spent 128).
SCAFFOLD_BLOCK = "netherrack"

# --- Home-base leveling (`flatten_home_base`) ---
# The survival reflex stacks scaffold blocks during a fight, and a buried-and-raised base leaves
# stray terrain, and neither is ever cleared, so the home ground turns lumpy and sometimes hides a
# tunnel mouth. Once the gate is lit and the base is settled, a daytime maintenance step digs these
# back to air. The region is the base footprint, read in one `view_blocks box` whose half-width the
# server caps at 4 (a 9x9 column field centred on the anchor, which is why `FLATTEN_RADIUS` is 4 and
# must match `perception.scan_base_box`); `FLATTEN_UP` is how many rows above the ground floor `by`
# are cleared, enough for a scaffold tower the reflex roofs itself over with.
FLATTEN_RADIUS = 4
FLATTEN_UP = 4
# At most this many cells dug per call: `build_structure` runs one route search per cell and a long
# list has watchdog-killed the server, so the scan re-reads and the rest falls to the next tick (the
# `clear_portal` four-cell cap, a touch higher since these sit right at the bot's feet).
FLATTEN_BATCH = 8
# The blocks `flatten_home_base` will dig: ordinary terrain and the scaffold the combat reflex
# places (`COMBAT_SCAFFOLD_BLOCKS`). A whitelist, not a blacklist, so the base's own furniture is
# safe by construction -- a chest, furnace, smoker, crafting table, bed, the obsidian frame and a
# lit portal block are none of these and are never dug. Cobblestone *is* listed on purpose: the
# portal's four cobblestone corners are only needed while the frame is built and the gate works
# without them, so a corner left standing above ground level is cleared like any other bump
# (user call, 2026-10-30). Only cells above the floor `by` are ever dug, so the ground the bed and
# furniture stand on is never undercut, and the two lower corners (at `by`) stay bedded in the soil.
FLATTEN_BLOCKS = COMBAT_SCAFFOLD_BLOCKS | frozenset({
    "dirt", "coarse_dirt", "rooted_dirt", "grass_block", "podzol", "mud", "clay",
    "stone", "cobblestone", "cobbled_deepslate", "deepslate", "tuff", "calcite",
    "andesite", "diorite", "granite", "dripstone_block", "gravel", "sand", "red_sand",
    "sandstone", "snow_block", "moss_block",
})

# M2d reactions. An active tool at or below this fraction of its maximum is replaced
# before it breaks; a death this recent, this close, is worth walking back to.
LOW_DURABILITY = 0.15
# The reaction only runs between ticks, but one long `collect_block` (a tunnel to a distant
# vein) can spend far more than 15% inside a single action - live, that broke an iron pickaxe
# mid-mine and dropped the bot to stone, forcing a full iron rebuild. So the active pickaxe is
# additionally backed up once its *absolute* headroom falls to this many uses: the fresh
# same-tier spare is then already carried, and the server swaps it in the instant the active
# one breaks, so the tier (and with it `mine_diamond`) never goes away.
MINING_HEADROOM = 80
# Gear recovery walks back to the last death site. The dropped stack's despawn timer only ticks
# while its chunk is loaded, so a death that happened while the bot was far away (a respawn at the
# base, hundreds of blocks off) is still worth the walk: the window is the ambient 5-minute item
# despawn, the range one long trek out. Live, a 230 m death was written off as a total loss.
RECOVER_WINDOW_S = 300.0
RECOVER_RANGE = 320.0
# A fresh death inside the scan reach lifts `_can_recover`'s naked-night gate (run320): the
# scan reads the ground the drop lies on, so the danger gates have seen what walks there. The
# radius is the resource scan's own (`perception.RESOURCE_RADIUS`); a death beyond it is
# walked blind and the night hold keeps refusing it.
RECOVER_SCAN_M = 64.0
# Lava (or fire) within this many blocks of the feet makes standing still burning: the `wait`
# fallback steps onto dry ground clear of it instead of holding (run320 it53-54: the night hold
# sat one block from a lava pool at (-271,-39,-1819) and burned there for 17 HP).
HAZARD_RADIUS = 3.0
# A death this far below the bot has to be dug down to. By hand that is several times slower than
# with a pickaxe, so the dropped stack can despawn while the bot digs toward it (live, run12: the
# bot respawned on the surface, hand-dug toward a death ~60 blocks down, lost the race and then
# looped on `get_wood`). Recovery is only offered for such a death once a pickaxe is carried;
# until then the normal chain (gather wood, craft one) runs first and recovery is offered again.
RECOVER_DIG_DEPTH = 4


@dataclass
class Action:
    label: str
    tool: str
    args: dict
    rationale: str


# Re-export the whole module namespace (public and private) so a downstream
# `from .<module> import *` carries every constant and helper by its original name,
# and `mlaya.actions.__init__` can hand the full surface back out unchanged.
__all__ = [_name for _name in list(globals()) if not _name.startswith("__")]
