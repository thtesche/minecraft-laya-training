from __future__ import annotations

import asyncio
import json
import math
import re
from typing import Any, TypedDict

from langgraph.checkpoint.memory import MemorySaver
from langgraph.graph import END, StateGraph

from . import perception
from . import progress
from . import survival
from . import verify as vmod
from .actions import (candidates, inventory_relief, is_hostile_hunt, resolve,
                      INVENTORY_SLOTS,
                      tech_tree_complete, _at_base, _at_surface, _cell, _gear_ready, _in_nether,
                      _overworld,
                      _has, _pick_tier, DIAMOND_PICK_TIER,
                      FLATTEN_BLOCKS, FLATTEN_RADIUS, FLATTEN_UP,
                      UNDIGGABLE_BLOCKS,
                      bed_pad_plan,
                      _frame_complete_at_base, _frame_short_at_base,
                      BED_PORTAL_CLEARANCE, _gate_gap,
                      nether_expedition_complete, stronghold_complete, BLAZE_POWDER_ITEM,
                      FORTRESS_MIN_M, BLAZE_ROD_ITEM, ENDER_EYE_ITEM, END_PORTAL_SOCKETS,
                      _portal_lit_scan, end_complete, _pearl_wave_trip,
                      LAVA_POOL_RETIRE_AFTER, LAVA_POOL_RETIRE_TICKS,
                       STRONGHOLD_FRAME_RELOCATE_MAX)
from .actions.predicates import portal_lighting_blockers
from .brain import Brain, escalate_to_system2, System2Dialogue, trajectory_digest
from .mcp import _find
from .memory import MemoryLog
from .observer import Observer, make_llm_fn
from .config import Settings
from .targets import bed_frame_site, flat_build_site, ground_targets, step_away_cell, _clear

# Safe default when a chosen label cannot be resolved (should be rare; candidates are filtered).
FALLBACK_LABEL = "get_wood"

# Labels whose step needs a destination; the M4 parameter layer picks it from `view_blocks`.
TARGET_LABELS = frozenset({"explore"})

# How many times a stall guard must have taken a label off the offer this run before the loop
# escalates it to System 2 instead of running it into the same loop again. One drop is a single
# bad patch of ground the cooldown handles on its own; this many is a label the withholding only
# paces, which is the structural case the richer escalation exists for.
STALL_ESCALATE_REPEATS = 2

# How many ticks running the observer's same `better` alternative may be force-run before the guard
# lets Laya's own choice through again (`--use-observer-better`). A disagree the observer repeats is
# either right - and resolved within a few forced ticks - or wrong, in which case this keeps it from
# pinning the run into a new loop. Reset when the forced action makes progress or the alternative
# changes (`_run_observer`).
OBSERVER_BETTER_REPEATS = 3

# The late phases where the observer is the primary selector, not a bounded second opinion: the
# stronghold march, the Overworld re-gear window, and the End fight (plan prepare_end_dragon Strang
# B, 2026-11-19). Laya's head never saw these iterations in training, so it chooses them near-blind
# (run281: 16 observer contradictions, one override); the observer did see them. A staged `better`
# is already a *legal* candidate (`_run_observer` gates on `better in candidates`) and still has to
# resolve (`_observer_override`), so it can never pick something illegal - here that legal pick is
# taken every tick, without the `OBSERVER_BETTER_REPEATS` cooldown that paces a bounded override.
# These observer-forced + progressed ticks are the gold labels Strang C trains the head on.
OBSERVER_PRIMARY_PHASES = frozenset({"stronghold", "prepare_end_dragon", "end_dragon"})

# A System-2 plan is a sequence, but only its first step used to be run: of the 44 escalations in
# the last twelve runs, 39 came back with two or more steps and the rest was discarded, so the next
# impasse paid for a whole new 34k-token call. The ledger keeps the remaining steps and takes the
# next one whenever the loop is stuck again - no model call, same `resolve()` and verifier as every
# other action. It expires with the phase it was made for, or after this many ticks, whichever comes
# first, so a plan from a different impasse cannot steer a later one.
PLAN_LEDGER_MAX_STEPS = 6
PLAN_LEDGER_TICKS = 12

# A placed bed within this range of the bot means the bot is standing at a home base a previous
# run (or a manual build) left behind: that bed's ground cell is re-adopted as `base`, so the run
# continues there instead of raising a second base somewhere else.
ADOPT_BED_RADIUS = 12.0
# How far a chest may sit from the re-adopted base and still belong to it (one block of slack
# over the base radius, plus the vertical step a chest is placed at).
ADOPT_CHEST_RADIUS = 4
# How long an *intended* portal crossing keeps the `_in_portal` rescue switched off, in ticks.
# The crossing action blocks until the server settles it and the teleport needs a moment after
# that, so a couple of decisions of slack; a gate the bot merely wandered into is rescued again
# right after (Agent `_note_crossing`).
PORTAL_INTENT_TICKS = 3

# A column's top standable floor sits on a tree canopy when the refusal's highest block is a
# leaf; the ground floor under that canopy is within a tree's height of it. A body standing on
# a listed floor that close to the top is on open surface, not in a cave (Agent `_note_surface`).
SURFACE_CANOPY_TOL = 8

# Tool-result codes that mean "the bot's surroundings block the action". `craft_item` and
# `smelt_item` place a carried workstation beside the bot; in a 1x1 excavation shaft there
# is no replaceable cell, so the tool answers `[WORKSTATION_PLACEMENT_FAILED] ... no_cell`.
# `sleep` places the carried bed the same way and needs two supported cells, so the same
# shaft answers `[BED_PLACEMENT_FAILED] ... no ... flat ground` (live, armour run: three
# wasted ticks). `place_block` names its cell, and a block standing in it answers
# `[PLACE_TARGET_OCCUPIED]` (live, from-zero run: the cell beside the base held `grass_block`,
# so `place_chest` answered it on every tick). Retrying in place loops forever, so the fix is
# to change the surroundings and try again.
# `repeated_movement_failure` is the pathfinder saying the body did not actually move on a
# route it kept re-issuing: the bot is boxed in (live, run10: wedged in a 1-wide flooded shaft,
# every `navigate`, `collect_block` and `build_structure` answered it and the forced
# `escape_water` rescue spun on it forever with no Laya choice and no way out). Treating it as a
# surroundings block lets the same unblock ladder fire -- dig a pocket, then walk to open ground
# -- instead of an infinite forced loop.
# `NO_REACHABLE_MATCHING_TARGETS` is a gather that found its blocks but could reach none of them
# (`contract.ts`: "Every loaded X block was found but none could be reached"), e.g. a tree the
# server refuses to mine for liquid isolation. Retrying in place loops forever (live, run12: the
# bot stood among 56 trees and answered `get_wood` with it every tick); the unblock ladder digs a
# pocket and then walks to open ground, which is exactly the change such a refusal needs.
BLOCKED_CODES = ("WORKSTATION_PLACEMENT_FAILED", "BED_PLACEMENT_FAILED", "PLACE_BLOCK_FAILED",
                 "PLACE_TARGET_OCCUPIED", "repeated_movement_failure",
                 "NO_REACHABLE_MATCHING_TARGETS")
# Tool-result codes from a death-recovery walk (`pick_up_items` with `recover_death_items`) that
# mean the dropped stack will never be recovered: the server reached the site and its 16 m scan
# found nothing (`NO_MATCHING_ITEMS`), or it has no usable death record at all. Retrying in place
# is what stalls the loop -- `recover_drops` owns the tick for the whole recovery window -- so the
# site is written off and the tech tree resumes (see `Agent._note_recover`).
RECOVER_FINAL_CODES = ("NO_MATCHING_ITEMS", "NO_RECORDED_DEATH",
                       "DEATH_DIMENSION_MISMATCH", "DEATH_RECORD_STALE")
# A walk that cannot reach the site is final only once it repeats (`Agent._note_recover`).
RECOVER_UNREACHABLE_CODE = "RECOVERY_SITE_UNREACHABLE"
RECOVER_UNREACHABLE_REPEATS = 3

# A walk refused `no path found` after at most `BOXED_NODES` visited nodes, its closest node
# within `BOXED_CLOSEST_M` of the bot, means the pathfinder cannot leave the pocket the bot
# stands in. The pathfinder's two kinds of failure lie far apart: run90's shut-in bot answered
# 70-78 nodes, a search that really ran out answers some 100,000. `BOXED_REPEATS` such refusals
# from one cell hand the tick to `dig_out` (`Agent._note_boxed`).
#
# `BOXED_CLOSEST_M` used to be 5.0, which only catches a one-cell cage. A search that exhausts
# itself inside 200 nodes has run out of *region*, however that region is shaped: live, run260
# it173-470, a Nether ledge answered 140 nodes with its closest node 29 blocks off, and the bot
# stood on it for 188 ticks with 250 route refusals while `dig_out` never got the tick. An
# elongated pocket is the same trap as a one-cell one, and 40 m is the widest reach a 200-node
# region can have.
BOXED_NODES = 200
BOXED_CLOSEST_M = 40.0
BOXED_REPEATS = 3
# How many cells a trip remembers as proven dead ends (`Agent._note_dead_end`), and how far back
# along the ground the bot physically walked it may aim (`TRAIL_MEMORY`). A march refused at one
# cell is a fact about that cell, not about the world: the way out of a pocket is the ground the
# bot already stood on, so the retreat reads the trail it walked in rather than a bearing that has
# already been turned four times into the same wall.
#
# The trail is a breadcrumb line, not a tick-by-tick record: a waypoint is written only once the
# body has moved `TRAIL_STEP` blocks from the last one. A cell-per-tick trail would be the bounce
# of the last 48 ticks - run260's 153↔171 shuffle - and the way back to the gate would be scrolled
# out of it before the retreat could read it.
DEAD_END_MEMORY = 64
TRAIL_MEMORY = 24
TRAIL_STEP = 32.0
# A body that has not left one cell for `DEAD_END_STANDSTILL` decisions while `DEAD_END_REFUSALS`
# of them were refusals is not working: every offer is refused from the same ground. run260 stood
# on (147.54, 33, -1.46) from it284 to it470 - 188 ticks, 250 route refusals, no death - and the
# run only ended when the harness killed it. The loop says so instead.
DEAD_END_STANDSTILL = 60
DEAD_END_REFUSALS = 25
# `dig_out` rotates through the five sides (`planner`): four horizontal, plus up. Down is not a
# side -- the cell under the feet is the body's own footing (run304). A refused dig turns to the
# next side too, not only one that went through, so one unreachable wall is not dug at forever;
# after this many tries every side has been gone round at least once and the pocket is judged
# undiggable from here, so the latch drops and the tick is freed for the rest of the ladder (live
# run101 it6-181: 176 refused digs at one east wall, the budget spent on a tunnel the build reach
# would never give).
DIG_OUT_MAX_TRIES = 8
# Consecutive `dig_out`s that broke nothing release the latch early (`Agent._note_boxed`): every
# cell a dig asked for was already air, so the faces it cleared prove the pocket open, not sealed,
# and the walk refusals that raised the latch are no seal `dig_out` can answer (live, run304
# it149-152: four `ok` digs with `dug: 0` from a one-block perch over lava -- the fifth side,
# down, broke the bot's own footing and the body fell nine blocks into the lava below). Two open
# faces are two proofs; the tried-sides count stays, so a later episode does not re-dig the air.
DIG_OUT_NOOP_RELEASE = 2
_NO_PATH = re.compile(r"no path found after \d+ ms compute; visited (\d+) nodes"
                      r"(?:, generated \d+)?; closest node was (-?\d+),(-?\d+),(-?\d+)")


def shut_in(text: str | None, pos) -> bool:
    """True when a refusal says the pathfinder cannot leave the cells around `pos`."""
    m = _NO_PATH.search(text or "")
    if m is None or pos is None:
        return False
    closest = (int(m.group(2)) + 0.5, int(m.group(3)), int(m.group(4)) + 0.5)
    return int(m.group(1)) <= BOXED_NODES and math.dist(closest, pos) <= BOXED_CLOSEST_M
# A gathering action is refused with `[INVENTORY_FULL]` once all 36 carried slots are taken; the
# unblock there is not terrain but pack space (stow at the base, else drop), so it routes through
# a separate relief step. A craft the host aborts mid-batch says the same thing in other words -
# "needs inventory room to store 1 crafting_table" - and without reading it the pack stays full and
# every craft fails forever (live, run277 it1-4: four `craft_pickaxe`/`craft_table` ticks refused
# this way while the guard, seeing no `INVENTORY_FULL`, never injected the relief).
INVENTORY_CODES = ("INVENTORY_FULL", "needs inventory room")

# How many identical refusals in a row (same label, same tool-result code, no `progressed`) a
# step may answer before the loop withholds it from the offer for `STUCK_COOLDOWN` ticks. A
# single-candidate step the server refuses forever burns the whole run: live, run16 answered
# `mine_obsidian` -> `[NAVIGATION_TARGET_UNSUPPORTED]` on 215 ticks while it was the only
# candidate, so the last fallback (`explore`/`wait`) never got its turn to move the bot; run11
# (`go_home`, 230 ticks) and run14 (`recover_drops`, 117 ticks) stalled the same way and each
# needed a bespoke latch. This is the generic net under those. The label returns on its own, so a
# refusal that was merely transient is not lost, and the exploring done in between can change the
# world that caused it.
STUCK_REPEATS = 4
STUCK_COOLDOWN = 15

# How many ticks a lava stance stays out of the `approach_lava` walk once the bot has stood on it
# (see `_note_lava_walk`). A countdown, not a lock: the terrain the walk digs can change what the
# scan sees, so the body gets another try after the exploring in between -- but not on the very
# next tick, which is what turns two nearby flows into a hop.
LAVA_WALK_COOLDOWN = 24

# The walking guard, in the same spirit and on the same window: an action that reports walking
# this far and arriving this close to where it started has not been working. `_track_stuck` only
# sees refusals, so a `collect_block` that *succeeds* while shambling was never caught: live, run43
# and run45 each spent an action walking 459 blocks to end 17 from the start -- 27 walked for every
# block gained -- and the loop's own positions looked fine, because the bot really was moving. Two
# such actions in a row and the label is withheld, so the next tick is offered something that goes
# somewhere. The Nether march passes this on merit (609 walked, 396 net), and so does any tick that
# put something in the pack: a hunt that landed pearls is not a shamble however it walked (live,
# run208 it17 - 134.2 walked, 15.8 net, two ender pearls in the same tick). The gain is the same
# reset `_track_orbit` uses, so the two walking guards read a productive tick the same way.
WANDER_WALK = 80.0
WANDER_RATIO = 6.0
WANDER_REPEATS = 2

# The orbiting guard, the cross-tick twin of `_track_wander`: a label that moves every tick yet
# never gets anywhere, bouncing over a handful of cells. `_track_wander` reads one action's own
# travel-to-net ratio, so a single short `explore` that walks four blocks straight looks fine to
# it; the going-nowhere only shows across ticks. The other two guards are blind as well - the step
# succeeds (no refusal for `_track_stuck`) and the position changes every tick (not idle for
# `_track_idle`). Live, run112d it517-599: 83 straight `explore` ticks ping-ponging between
# (-450.5, 1757.6) and (-449.7, 1761.6) - seven cells inside five blocks, every tick `progressed` -
# and the run spent its last iterations there. This sums the path walked across a window of ticks
# against the net ground made good; a window that walked far and ended near where it began is the
# same hopeless ratio measured over ticks instead of within one call. A tick that gains inventory
# or crosses a dimension starts the window over, so a bot working a vein or a grove in place - which
# moves without travelling far either - is never read as orbiting.
ORBIT_WINDOW = 12
ORBIT_WALK = 36.0
ORBIT_RATIO = 5.0

# The bounce guard, the cross-label twin of the orbit guard. `_track_orbit` reads one label's own
# trail, so a ping-pong built out of *two* labels slips through it: live, run227 it76-147, 72
# ticks trading `explore` and `go_home` between (-49.5, 72, 176.5) and (-64.4, 70, 200.4) - 1886
# blocks walked, nothing gained. Each label's trail is a single cell (path 0), so no per-label
# guard can see it; summed over every tick the same window walks 336 and ends 28 from where it
# began. The tether home that produced the bounce is withheld, so the bot stays out and the
# frontier it walks keeps moving.
BOUNCE_WINDOW = 12
BOUNCE_WALK = 36.0
BOUNCE_RATIO = 5.0
BOUNCE_LABELS = ("go_home",)

# How long the run may spend walking back to the chest it last kept before it stops pretending
# that cell is its base. A long walk is the normal case (the live one was 300 m), so this is
# generous, but it is not unbounded: an anchor the bot cannot reach would stand between it and
# every base step, and the run would look for a portal around a site it never chose.
HOME_ANCHOR_TICKS = 60

# The idle guard: a label that succeeds at nothing, `IDLE_REPEATS` ticks running. See
# `_track_idle`. `PASS_TIME_LABELS` are the steps whose job is to change nothing - a lull, a night
# sleep - so exempting them keeps the guard from ending a wait with no work to do instead.
IDLE_REPEATS = 3
PASS_TIME_LABELS = ("wait", "sleep")
# A pass-time label is never *dropped* from the offer (a lull is legitimate), so `_stall_dropped`
# never fills for it and the stall escalation can never catch a run that waits forever on a
# deadlock - the run265 shape: a built portal a blank plane read left unlightable, `candidates`
# down to `wait` alone, 180 ticks at the dark gate, the escalation budget untouched. When a
# pass-time label has changed nothing for this many ticks running, `_guard` asks System 2 for a way
# out (once per window, never removing the label itself from the offer). Set at 10 idle ticks: the
# run265 deadlock never moved a centimetre for 180 ticks, so 10 catches it early; the cost is that a
# genuine daytime lull can now spend one escalation before the run resumes its plan.
IDLE_ESCALATE_REPEATS = 10

# The walk off a junk dropped on open ground is a 3-block `navigate`. A refusal keeps the latch
# set (the junk is still at the bot's feet), so a step that keeps failing - rough Nether terrain
# the 3-block navigate cannot cross - would otherwise wedge the bot on that one candidate forever
# (live, run73: a fortress in view, `step_away_drops` refused on every tick). After this many
# consecutive refusals the walk off is given up and the bot moves on; the junk stays dropped,
# because the bot marches away from it, not over it, so the auto-pickup never reaches it.
STEP_AWAY_GIVE_UP = 3
# A `[DROP_HOLE_UNAVAILABLE]` describes the ground under the bot, not the run: the pit the terrain
# could not make at one cell it can make at the next. run117 latched it at it88 in a gravel pocket
# at (-86, 1, -339) and from then on every one of the run's 127 drops went onto open ground, 115 of
# them picked back up within three ticks. The latch holds only while the bot is within this many
# blocks of the cell that refused, so a bot that walks on gets a pit again.
DROP_HOLE_MEMORY = 12.0
# An open drop is undone by the walk back to the vein the bot was standing on: run117 it126 shed
# 179 cobblestone at (-82.7, -19, -363.6), the step off it went three blocks, and the next tick
# walked back over the pile and carried all of it back. Two drops in a row that come back are a spot
# where dropping does not work, and `drop_junk` is withheld for the same window the other guards use
# so the tick goes to the base chain instead of the two-tick cycle (run117 spent 257 of its 684
# ticks on drop and walk-off).
DROP_UNDONE_GIVE_UP = 2
DROP_UNDONE_REACH = 6.0
# Foreground calls in a row that ran out of `[mcp] action_wait_ms` with the body still held
# (`[BODY_HELD]`) before the run stops with `"stop": "body_held"`. run89's hostile reflex held the
# body in a `fight`/`hold` against a zombie 1.6 m off for nearly three hours - full health, no
# damage, no event - and the loop could only wait; nothing it can send moves a body the reflex
# owns. Two budgets (ten minutes by default) say the server will not hand it back, and an ended
# run with that reason is something the operator sees, where a silent wait is not. run95 spent
# three such pairs of ten minutes each (it268/269, it279/280, it354/355) - both calls of a pair
# naming the *same* action id - and never reached the third in a row, so the guard never fired
# and 18% of the run went into waiting on a body nobody was going to release.
BODY_HELD_STOP = 2
# Ground a held tick has to cross before the body's drift counts as the bot's own walk still
# running rather than a reflex dragging it: live, run151 it55-64, six `[BODY_HELD]` ticks on
# `leave_nether` advanced the body 50-101 blocks each while the dig-scaffold walk worked toward the
# gate. A few blocks per five-minute budget is not a walk: live, run206 it303-305, `collect_block
# netherrack x32` held three ticks naming one action id, the body drifting 6.4, 6.7 and 6.0 blocks
# along the rim of a lava lake while the pack went 29 -> 29 netherrack. The 0.5-block eps read that
# drift as ground made, so the streak never reached `BODY_HELD_STOP` and the run burned five minutes
# a tick on a dig that produced nothing.
HELD_WALK_MIN_BLOCKS = 10.0
# A held tick whose body is owned by a survival reflex is not automatically run89's dead standoff.
# The reflex has its own release limits - the host's volley_wait_ticks (guard) and hold_wait_ticks
# (hold) - and hands the body back when it reaches them. A phase still inside its budget is the
# reflex working, not a deadlock: live, run257 it63-65, `mine_obsidian` held three ticks behind a
# `fight/guard` at 38 ticks against a creeper 2.8 m off while the bot stood in the water it had just
# poured for the obsidian. The loop stopped the run on `body_held` before the reflex released, while
# the operator's own read was that the bot frees itself once the poured water evaporates. Only a
# phase that has reached its limit and still holds is the deadlock the stop is for.
REFLEX_RELEASE_LIMITS = {"guard": 100, "hold": 600}
# Consecutive held ticks a *live* reflex may hold across before the run ends anyway: a reflex that
# never releases (run89's three-hour fight) is still caught, just not on the second tick.
BODY_HELD_LIVE_STOP = 6
# A foreground call the server refuses because one of *its* reflexes owns the body ("No new action
# started; body owner: hostile_reflex", `ACTION_BUSY` with nothing to retrieve). Unlike
# `[BODY_HELD]` it answers at once, so the loop can submit again every second and believe it made a
# tick: live, run171 it25-47 fired 23 `leave_nether` calls in 27 s while the reflex fought a blaze
# spawner, health flat at 10.1, and the bot burned to death. The tick is a deferral - the body is
# the reflex's and the model waits a poll interval - and a burst this long says the server will not
# hand it back, so the run ends as `body_busy` instead of spending the iteration budget on refusals.
BODY_BUSY_STOP = 20

# A death first seen older than this was not this run's to answer (`Agent._rearm_policy`).
DEATH_REAPPLY_AGE_S = 90.0


def _held_reflex_phase(text: str) -> tuple[str, int] | None:
    """(phase, ticks) of the survival reflex holding the body, read from the `[BODY_HELD]` note.

    The note ends `owner <reflex>, waited <s> s, <kind>/<phase>, <ticks> ticks`; None when it names
    no reflex phase (the body held by the foreground action itself, not a reflex).
    """
    m = re.search(r"owner \w+,.*?(\w+)/(\w+), (\d+) ticks", text)
    if not m:
        return None
    return m.group(2), int(m.group(3))


def _hostile_count(gs) -> int:
    """How many hostiles the perception sees - the sum of the per-kind counts, not the kinds.

    `GameState.hostiles` is `(name, count, distance)`, so two packs of blazes read as their total,
    and a held fight that thins the crowd by one is progress even while new blazes keep the kinds.
    """
    return sum(c for _, c, _ in (gs.hostiles or []))

# The summaries the server's survival reflexes write when they act ("hostile: target died; ...",
# "fire: dry footing; ..."): a defer that sees one of these handed the tick to someone. Eating
# ("hunger: ate; ...") is no answer to the danger, so it does not count.
SURVIVAL_EVENT_PREFIXES = ("hostile:", "fire:", "recover footing:", "lava:",
                           "water:", "drowning:")

# A hostile receipt that reports an engagement *ending* rather than a response being made: the
# reflex stood down and the tick went to nobody. `settlement.ts` names these outcomes
# `contact_ended`, `target_lost`, `target_unreachable`, `disengaged`, `cancelled`,
# `capability_limit`. Counting them as acting is what kept the band shut for 26 ticks at the end
# portal in run283, where silverfish came in and out of contact and the loop never got a tick back
# (it3-34 deferred while `craft_pickaxe` and `move_bed_clear` sat offered).
QUIET_HOSTILE_OUTCOMES = ("contact ended", "target lost", "target unreachable", "disengaged",
                          "cancelled", "capability limit")


def survival_acted(events: list[str]) -> bool:
    """Whether a defer tick was answered by a reflex that did something for the body.

    A hostile engagement that ended without a hit is not an answer to the danger: the loop is
    still the only thing that can move the body, and the band has to let it.
    """
    for event in events:
        text = str(event).lower()
        if not text.startswith(SURVIVAL_EVENT_PREFIXES):
            continue
        if text.startswith("hostile:") and any(outcome in text for outcome in QUIET_HOSTILE_OUTCOMES):
            continue
        return True
    return False

_CODE_RE = re.compile(r"\[([A-Z][A-Z_]+)\]")

# The two lines the server prints into every settled result's final progress
# (`formatProgress` in mine-ai-mcp): "**Travel:** 458.9 blocks, including ..." and
# "**Distance from start:** 16.6 blocks." or "... unavailable".
_WALKED_RE = re.compile(r"\*\*Travel:\*\*\s*([\d.]+)\s*blocks")
_NET_RE = re.compile(r"\*\*Distance from start:\*\*\s*([\d.]+)\s*blocks")

# The block the server found where a container was asked for:
# "[CONTAINER_NOT_PRESENT] The loaded target block is air, not a supported ...".
_FOUND_BLOCK_RE = re.compile(r"target block is (?:minecraft:)?([a-z_]+)")
# `[PLACE_TARGET_OCCUPIED] The target cell contains white_bed, ...` -- the block standing in the
# cell a placement was refused at.
_OCCUPIED_BLOCK_RE = re.compile(r"target cell contains (?:minecraft:)?([a-z_]+)")
# `[BUILD_INCOMPLETE] 1 cell still wrong: 1 were refused (-31,71,172: ...)`, per cell.
_REFUSED_CELL_RE = re.compile(r"\((-?\d+),(-?\d+),(-?\d+):")
_CHEST_BLOCKS = frozenset({"chest", "trapped_chest", "barrel"})


def _walk_progress(res) -> tuple[float | None, float | None]:
    """How far an action walked and how far it ended from its start, or None for either.

    The payload first (`_find` walks it, so nesting does not matter), then the result text, which
    carries the same two numbers in every settled answer. Anything unreadable is None: a guard that
    cannot see the walk has no evidence, and must not withhold on a guess.
    """
    data = getattr(res, "data", None)
    walked = _find(data, "distanceTravelledBlocks")
    net = _find(data, "distanceFromStartBlocks")
    if isinstance(walked, (int, float)) and isinstance(net, (int, float)):
        return float(walked), float(net)
    text = getattr(res, "text", None) or ""
    m, n = _WALKED_RE.search(text), _NET_RE.search(text)
    if m is None or n is None:
        return None, None
    return float(m.group(1)), float(n.group(1))


def _yielded(delta: dict | None) -> bool:
    """Whether a tick brought anything into the pack: an item, a worn piece, an off-hand hold.

    What a hunt or a dig lands is its own proof, independent of where the body ended up. A guard
    that only reads the walk calls a hunt that collected three pearls a shamble, which is the
    mistake `_track_orbit` already avoids and `_track_wander` did not.
    """
    delta = delta or {}
    return (any(v > 0 for v in (delta.get("inventory_delta") or {}).values())
            or bool(delta.get("armor_delta")) or bool(delta.get("offhand_delta")))


def _dig_changed_world(res, delta: dict | None) -> bool:
    """Whether a `dig_out` that came back ok actually broke anything.

    `dig_out` is a `build_structure` call for air, and its audit counts the cells it cleared:
    `dug: 0` is a corridor that was already open, a tick in which the pocket changed not at all.
    The count has to come from the payload -- a settled foreground answer arrives as structured
    JSON and the result text is empty (live, run228 it322, it324, it326: three `ok` digs, empty
    text, `pos_delta 0.0`, empty `inventory_delta`). The "Broke N matching blocks" line belongs to
    `collect_block`, not to a build, so reading it here would find nothing.

    Without the count there is no evidence either way: clearing cells to air moves nobody and
    fills nothing, so a silent delta is not a failed dig. An unreadable audit keeps the release
    the dig always had. The pack is the second read when the count is there: blocks that came in
    are blocks that broke.
    """
    dug = _find(getattr(res, "data", None), "dug")
    if isinstance(dug, bool) or not isinstance(dug, (int, float)):
        return True
    return int(dug) > 0 or _yielded(delta)


def _dig_cells(action) -> frozenset:
    """The cells a `build_structure` dig asked to clear (the run324 air proof)."""
    return frozenset((c["x"], c["y"], c["z"])
                     for c in ((getattr(action, "args", None) or {}).get("blocks") or [])
                     if isinstance(c, dict))


def _fail_code(text: str | None) -> str | None:
    """The tool-result code that identifies a refusal, for the stuck-offer guard.

    A bracketed server code (`[NAVIGATION_TARGET_UNSUPPORTED]`, `[NO_MATCHING_ITEMS]`, ...) names
    the failure exactly; when the answer carries none, its first line stands in, so a plain
    repeated answer is still recognised as the same failure.
    """
    match = _CODE_RE.search(text or "")
    if match:
        return match.group(1)
    first = (text or "").strip().splitlines()
    return first[0][:80] if first and first[0] else None


def _body_owner(text: str | None) -> str | None:
    """The reflex that owns the body in a `No new action started; body owner: X` refusal.

    The server answers `ACTION_BUSY` with that sentence when a foreground call is submitted while
    one of its own reflexes holds the body; it is not a `[BODY_HELD]` wait (nothing is running that
    the loop asked for, so there is no action id to retrieve) and it is not a failure code either,
    so no guard saw it. Live, run171 it25-47: 23 `leave_nether` ticks in 27 s while the reactive
    reflex fought a blaze spawner, 10.1 health flat, and the bot burned to death between the two
    guards built for exactly this (`_note_held` wants a `held` status, `_track_stuck` a code).
    """
    match = re.search(r"body owner:\s*([A-Za-z_]+)", text or "")
    return match.group(1) if match else None


def blocked_by_surroundings(text: str | None) -> bool:
    """True when a failed tool result says the surroundings prevent the action."""
    return any(code in (text or "") for code in BLOCKED_CODES)


def blocked_by_inventory(text: str | None) -> bool:
    """True when a failed tool result says the pack is full."""
    return any(code in (text or "") for code in INVENTORY_CODES)


def unblock_action(gs, attempt: int = 0):
    """The step that clears a surroundings block, or None when nothing can.

    First choice is to dig a small pocket where the bot stands (`make_room`): it is cheap
    and keeps the bot next to what it was working on. Only if that pocket did not help
    does the second attempt fall back to walking to open ground (`explore`, M4 target pool).

    A body with no footing gets the step that restores footing instead of a dug pocket.
    `build_structure` air cells around a body that is not standing hung the runtime event loop
    in both `[RUNTIME_UNRESPONSIVE]` incidents -- run115 it527 and run116 it0, each after
    `[WORKSTATION_PLACEMENT_FAILED] crafting_table: no_cell` at (-0.5, 62, 281), `build_structure`
    the only operation still active in each incident's activity record. Nothing that digs needs
    a pickaxe, it needs feet, so the rescue that gets the feet back is the only unblock that can.
    """
    if gs.on_ground is False and gs.pos is not None:
        return resolve("escape_water", gs)
    if attempt < 1:
        action = resolve("make_room", gs)
        if action is not None:
            return action
    targets = ground_targets(gs)
    return resolve("explore", gs, targets[0]) if targets else None


def _chosen(answers: dict) -> dict:
    """Compact record of Laya's own answers for the log: {qid: choice or score}.

    Kept small on purpose (probabilities are dropped): the M3 dataset needs the `in_danger`
    gate label and the `intent` pick, both of which are here.
    """
    out: dict = {}
    for qid, ans in (answers or {}).items():
        if not isinstance(ans, dict):
            continue
        if "computed" in ans:
            # The gate the loop computed rather than asked (`brain.danger_floor`). The marker stays
            # in the log so the analyzer can tell a run measured on the head from one measured on
            # the floor, and `dataset.danger_label` reads a dict answer as easily as a bare label.
            out[qid] = {"choice": ans["choice"], "computed": True}
        elif "choice" in ans:
            out[qid] = ans["choice"]
        elif "score" in ans:
            out[qid] = ans["score"]
    return out


class AgentState(TypedDict, total=False):
    iteration: int
    before: Any
    decision: Any
    action: Any
    result: Any
    escalated: bool
    deferred: bool
    # The observer's `better` label when this tick was force-run off it (`--use-observer-better`),
    # else None. A declared channel so `_guard`'s value survives into `_verify`'s record (an
    # undeclared key is dropped by the graph before the record reads it); reset to None each tick in
    # `_decide`, like `escalated`, so a once-forced tick does not mark every record after it.
    observer_forced: str
    note: str
    done: bool
    stop: str  # why the loop ended: "goal" (tech tree complete) or "limit"


class Agent:
    # The world's durable record, read once by `_bootstrap_world`. A class default rather than an
    # `__init__` assignment so a stub agent built with `Agent.__new__` still has one: the
    # milestone resolver reads it on every tick, and an empty `DurableFacts` is exactly "the
    # ledger said nothing". It is never mutated in place, only replaced.
    _durable: progress.DurableFacts = progress.DurableFacts()

    # Columns whose `surface_up` probe answered `[NAVIGATION_TARGET_WATER]`. The class default is
    # for the same reason as `_durable`: a stub agent built with `Agent.__new__` reads it through
    # `_inject`, and an empty set is exactly "no column has proved wet yet". It is never mutated
    # in place, only replaced with a fresh set.
    _surface_wet: frozenset[tuple[int, int]] = frozenset()

    # Columns whose `surface_up` probe refused with `[NAVIGATION_HEIGHT_REQUIRED]` while the body
    # already stood on the floor that refusal named: the column is open to sky at that height, and
    # re-probing it only adds another refusal. Class default for the same reason as `_durable` --
    # a stub agent reads it through `_inject`, and an empty dict is "nothing proved yet". It is
    # never mutated in place, only replaced with a fresh dict.
    _surface_top: dict[tuple[int, int], int] = {}

    # Stances an `approach_lava` walk already ended on, with the ticks left in their cooldown.
    # Class default for the same reason as `_durable`: a stub agent built with `Agent.__new__`
    # reads it through `_inject`, and an empty dict is exactly "no lava body has been stood
    # beside yet". `_note_lava_walk` rebinds a fresh dict, so the default is never mutated.
    _lava_walked: dict[tuple[int, int, int], int] = {}

    # The feet-cells of the last ticks across *every* label, the bounce guard's trail
    # (`_track_bounce`). Class default for the same reason as `_lava_walked`: a stub agent built
    # with `Agent.__new__` reads it, and an empty list is exactly "no tick has been counted yet".
    # `_track_bounce` rebinds a fresh list, so the shared default is never written.
    _bounce_trail: list[tuple[float, float, float]] = []

    # The nearest lava cell the scan ever listed, kept after the scan loses it (`_note_lava_seen`).
    # Class default for the same reason as `_lava_walked`: None is exactly "no lava has been seen".
    _lava_seen: tuple[int, int, int] | None = None

    # Fruitless walks per lava pool and the pools retired by them, with the ticks left. The same
    # class-default reason as `_lava_walked`: an empty dict is exactly "no walk has failed yet".
    # `_note_lava_tries` rebinds fresh dicts, so the defaults are never mutated.
    _lava_tries: dict[tuple[int, int, int], int] = {}
    _lava_retired: dict[tuple[int, int, int], int] = {}

    # The cell the base layout wants for the furnace has no footing, so the next attempt names no
    # cell at all. Class default for the same reason as `_durable`: a stub agent built with
    # `Agent.__new__` reads it through `_inject`, and False is exactly "no furnace placement has
    # been refused yet".
    _furnace_site_refused: bool = False

    # The refused Nether-exit hop and its repeat count. Class default for the same reason as
    # `_durable`: a stub agent built with `Agent.__new__` reads it through `_inject`, and `(None, 0)`
    # is exactly "no hop has been refused yet".
    _nether_hop: tuple[tuple[int, int] | None, int] = (None, 0)

    # How many `dig_out`s in a row came back having broken nothing (`dug: 0`): every cell the dig
    # asked for was already air, so the faces it cleared prove the pocket open, not sealed, and the
    # shut-in latch is no seal `dig_out` can answer (`DIG_OUT_NOOP_RELEASE`, `_note_boxed`). Class
    # default for the same reason as `_durable`: a stub agent built with `Agent.__new__` reads it in
    # `_note_boxed` on the central result path, and 0 is exactly "no no-op dig counted yet". The
    # counter is rebound (never mutated in place), so the shared default is never written.
    _dig_out_noops: int = 0

    # The cells the no-op digs from the cell the body stands on proved air (`_note_boxed`,
    # `GameState.air_cells`). Class defaults for the same reason as `_dig_out_noops`: a stub agent
    # built with `Agent.__new__` reads them. Both are rebound (never mutated in place).
    _air_cell: tuple[int, int, int] | None = None
    _air_cells: frozenset = frozenset()

    # How many times each label has been taken off the offer by a stall guard this run, and how
    # many stall/idle-triggered escalations have been spent. The count is observability only: there
    # is no longer a per-run cap, so it never gates an escalation. Class defaults for the same
    # reason as `_lava_walked`: a stub agent built with `Agent.__new__` reads them in `_guard`, and
    # an empty dict / zero is exactly "no label has looped yet". The guards rebind a fresh dict
    # (never mutate in place), so the shared class default is never written.
    _stall_dropped: dict[str, int] = {}
    _stall_escalations: int = 0
    # The pass-time idle streak the escalation path reads (`_track_idle` -> `_guard`). Class default
    # for the same reason as `_stall_dropped`, and an empty dict is "no lull is running"; it is
    # rebound, never mutated in place, so the shared default is never written.
    _idle_wait_reps: dict[str, int] = {}

    # Whether this run wants the pre-diamond iron armour set, from `config.laya.iron_armor` (the
    # `--iron-armor` flag), injected onto every GameState (`_inject`). Class default for the same
    # reason as `_durable`: a stub agent built with `Agent.__new__` reads it through `_inject`, and
    # False is exactly the default "no iron armour, dive for diamond behind the sword and shield".
    _want_iron_armor: bool = False

    # The observer's pending `better` override and the forced-alternative cooldown
    # (`--use-observer-better`). A disagree with a concrete alternative is stashed in `_verify` and
    # consumed by the next `_guard`, then cleared; the label/count pair caps how many ticks running
    # the same alternative may be forced (`OBSERVER_BETTER_REPEATS`). Class defaults for the same
    # reason as `_stall_dropped`: a stub agent built with `Agent.__new__` reads them in `_guard`,
    # and None/0 is exactly "no override pending, nothing forced yet". The in-process observer
    # itself is built only when the flag is on, so off it stays None and the loop never pays a call.
    _pending_better: str | None = None
    _better_forced_label: str | None = None
    _better_forced_n: int = 0
    observer: Any = None

    # The run's System-2 conversation and the plan it last produced. Class defaults for the same
    # reason as `_stall_dropped`: a stub agent built with `Agent.__new__` reads them in `_escalate`
    # and `_ledger_action`, and None/[] is exactly "no escalation yet, nothing to run". The dialogue
    # is created on the first escalation, so a run that never escalates never pays for it.
    _system2: Any = None
    _plan_steps: list[str] = []
    _plan_iteration: int = 0
    _plan_phase: str | None = None
    _last_plan: dict | None = None

    def __init__(self, settings: Settings, executor):
        self.settings = settings
        self._want_iron_armor = settings.laya.iron_armor
        self.mcp = executor
        self.brain = Brain(settings.laya)
        self.log = MemoryLog(settings.log_path())
        # The dedicated System-2 side-file: one record per escalation with the full brief sent and
        # the plan that came back, kept apart from the decision log so the escalations can be
        # scored on their own (`mlaya.analysis`). Archived per run beside `decisions.jsonl`.
        self.system2_log = MemoryLog(settings.system2_log_path())
        self.history: list[dict] = []
        # Opt-in (`--use-observer-better`): the parallel observer, run in-process so its `better`
        # verdict can steer the next tick rather than only the training set. Built only when the
        # flag is on - off, it stays None and the loop never pays the per-tick call. Its verdict
        # stream still lands in `runs/observer.jsonl` (the report and the teacher's --from-observer
        # path read it), so with the flag on the standalone `mlaya observe` process is redundant.
        self.observer = None
        self.observer_log = None
        if settings.loop.use_observer_better:
            self.observer_log = MemoryLog(settings.observer_log_path())
            llm_fn = make_llm_fn(settings.observer, settings.observer_api_key())
            self.observer = Observer(settings.observer, llm_fn, self.observer_log.append)
        # The server restores default policy on death and on a dimension change; re-apply once for
        # each. The death the policy was last re-applied for (or found already old), by its server
        # timestamp, and the dimension it was last armed against.
        self._death_seen: str | None = None
        self._policy_dim: str | None = None
        # Label whose last attempt failed because the surroundings blocked it; the next
        # tick changes the surroundings before retrying it (`blocked_by_surroundings`).
        self._blocked_label: str | None = None
        # What kind of block that was: "surroundings" (dig a pocket / walk to open ground) or
        # "inventory" (make pack room). It chooses the unblock step and when the label clears.
        self._blocked_kind = "surroundings"
        # A deposit into the base chest failed (the chest is full): the inventory relief then
        # drops instead of retrying a deposit that cannot free anything.
        self._stow_blocked = False
        # How many unblock steps have been spent on that label: pocket first, then explore.
        self._unblock_attempts = 0
        # Set right after an unblock step: the next time the blocked label is chosen it runs
        # instead of being intercepted again. Without it the guard answers every retry with a
        # fresh unblock step, so the label can never succeed and stays blocked for the rest of
        # the run (live: `smelt_iron` on grassy ground, the guard answered `explore` forever
        # while the furnace never got its retry). It is only set for a terrain fix; the
        # inventory relief removes the cause itself, so it frees the label immediately.
        self._unblock_done = False
        # Home base: the surface anchor the loop chooses once (see `establish_base`) and the
        # placed chest there. Both are per-run only and injected into each GameState.
        self.base: tuple[int, int, int] | None = None
        self.chest_pos: tuple[int, int, int] | None = None
        self.banked: dict[str, int] = {}
        # The storage network grown at the base: the overflow chests placed after the first one
        # (`chest_pos` keeps the main chest), the cells the server called full and the candidate
        # cells whose ground refused a chest. Per-run state like `chest_pos` itself: a restart
        # forgets them until the server's container database or the next placement names them.
        self._extra_chests: list[tuple[int, int, int]] = []
        self._chests_full: set[tuple[int, int, int]] = set()
        self._overflow_no_support: set[tuple[int, int, int]] = set()
        # Candidate cells whose block the ground will not dig out (`Agent._note_place`): a bed the
        # gate sleep laid on the chest's cell, or any cell `make_room` was refused at. Per-run
        # state like `chest_pos`; naming such a cell again is the same refusal per tick.
        self._placement_refused: set[tuple[int, int, int]] = set()
        # What each chest of the network last held, per cell, as `(cell, item, count)` triples --
        # the same read that aggregates `banked`, kept per chest (`_note_stocked_chest`) because
        # `take_stored_food` has to reach into the chest that actually holds the provisions.
        self._banked_stores: tuple = ()
        self._stock_read: tuple[float, float, float] | None = None
        self._stock_warned = False
        # The furnace stood at the base (`place_furnace`), remembered so `cook_food`/`smelt_gold`
        # reuse its cell instead of placing a temporary workstation each call. Re-adopted from a
        # scan after a restart, like the chest.
        self.furnace_pos: tuple[int, int, int] | None = None
        self.smoker_pos: tuple[int, int, int] | None = None
        # The gate bed, remembered from the `sleep` that laid it or from a scan at the base. A bed
        # is only visible while the base chunks are loaded, so without this a bot that wanders off
        # reads the respawn bed as still owed and crafts a second one (live, run121 it80). Per-run
        # like `chest_pos`: a restart re-adopts it from the world the moment the bot walks back.
        self.bed_pos: tuple[int, int, int] | None = None
        # Whether `base` came from the world rather than from an `establish_base` this run: a lit
        # portal a previous run left standing (`_adopt_portal_base`). While the bot has not reached
        # it yet, `base_adopted` rides in the GameState and `go_home` walks it back, so a restart
        # finishes at its own portal instead of drifting off to explore.
        self._base_adopted = False
        # Position of the last "is there a lit portal anywhere?" scan, so the extra read runs
        # while the base is still unset but not on every tick (`_adopt_portal_base`).
        self._portal_base_scanned: tuple[float, float] | None = None
        # Level ground the base scan proposed for the portal frame (`targets.flat_build_site`).
        # Per-run like `base`; `_build_site_scanned` remembers where the last box read was taken
        # so standing still does not pay for the same scan every tick.
        self.build_site: tuple[int, int, int] | None = None
        self._build_site_scanned: tuple[float, float] | None = None
        # The base a standing bed anchors, but only once `_scan_bed_site` has proven its ground
        # fits the frame (`targets.bed_frame_site`). `_bed_base_scanned` remembers which bed cell
        # that read was taken for, so the two box reads are paid once per bed, not every tick.
        self._bed_base: tuple[int, int, int] | None = None
        self._bed_base_scanned: tuple[int, int, int] | None = None
        # The surface cell `(x, feet_y, z)` the loop last learned for the bot's column, or None
        # while unknown. `surface_up` asks the server for it (a `navigate` without a height) and
        # `_verify` reads the answer back into here; it is what keeps `establish_base` off a cave
        # floor, since a mined tunnel's `air` reads exactly like open sky. Per-run, like `base`.
        self.surface: tuple[int, int, int] | None = None
        # Columns whose `surface_up` probe answered `[NAVIGATION_TARGET_WATER]`. A column the
        # server already named water cannot be climbed out of -- the same probe answers the same
        # way every tick -- so the next probe aims at another one (see `planner.surface_up`).
        self._surface_wet: set[tuple[int, int]] = set()
        self._surface_top: dict[tuple[int, int], int] = {}
        # Lava cells a pour already failed on with `[BUCKET_NO_FACE]`. That answer is
        # structural -- no solid block beside that cell faces the bot -- so retrying it can
        # only fail again; remembering it lets the next tick pour elsewhere (live: the
        # surface pond holds one usable cell and the obsidian would never be made there).
        self._pour_skip: set[tuple[int, int, int]] = set()
        # Stances a `mine_obsidian` walk was refused at (`[NAVIGATION_TARGET_UNSUPPORTED]`): the
        # cell beside that lava has no footing (live, run16: the stance sat over a deep lava lake
        # and the same walk was answered on 215 ticks). The next tick stands on another neighbour
        # of the same source, and once every stance of a source is refused the step moves to the
        # next source (`_lava_pour_target`), exactly as `pour_skip` does for a refused pour.
        self._stance_skip: set[tuple[int, int, int]] = set()
        # Standing cells an `escape_water` navigate was stopped at (`[NAVIGATION_STOPPED]`): the
        # pathfinder cannot reach that cell from the water pocket the body is floating in, so the
        # rescue aims at the next foothold instead of diving at the same one every tick.
        self._rescue_skip: set[tuple[int, int, int]] = set()
        # Stances an `approach_lava` walk ended on. A lava body the bot has already stood beside
        # without a level-0 source appearing has no footing left to try, so the walk moves on to
        # the next body instead of hopping back (see `_note_lava_walk`).
        self._lava_walked: dict[tuple[int, int, int], int] = {}
        # The stuck-offer guard, one run per label: the last refusal code and the count of
        # identical failures for that label, and the ticks left in the cooling-off window that
        # withholds it (see `STUCK_REPEATS`/`STUCK_COOLDOWN` and `_track_stuck`). Per label, not a
        # single slot: while one label sat out its window the loop returned early and never counted
        # a *different* label failing on every tick it got (live, run17: `build_portal` was withheld
        # for 15 ticks, during which `light_portal` answered `[PORTAL_NO_FRAME]` 150 times without
        # ever reaching the threshold).
        self._stuck_reps: dict[str, int] = {}
        self._stuck_code: dict[str, str | None] = {}
        self._stuck_off: dict[str, int] = {}
        # The walking guard's own count per label (`_track_wander`), separate from `_stuck_reps`:
        # a wandering action is not a refusal and must not reset or advance the refusal run.
        self._wander_reps: dict[str, int] = {}
        # The orbiting guard's own trail per label (`_track_orbit`): the recent feet-cells a label
        # ended on, capped at `ORBIT_WINDOW`. Separate again - a bounce over the same cells is
        # neither a refusal nor a wander nor an idle tick, so it must not disturb the other counts.
        self._orbit_path: dict[str, list[tuple[float, float, float]]] = {}
        # The bounce guard's trail across *all* labels (`_track_bounce`), capped at
        # `BOUNCE_WINDOW`. Its own list again: a two-label ping-pong is invisible to every
        # per-label trail, so it cannot be read out of `_orbit_path`.
        self._bounce_trail: list[tuple[float, float, float]] = []
        # The remembered chest a lost base is walked back to, and the decisions left to get there
        # (see `_walk_home_to_memory`/`_settle_home_anchor` and `HOME_ANCHOR_TICKS`).
        self._home_anchor: tuple[int, int, int] | None = None
        self._home_ticks: int = 0
        # The idle guard's own count per label (`_track_idle`), separate again: a step that
        # succeeds at nothing is neither a refusal nor a wander, and must not disturb either run.
        self._idle_reps: dict[str, int] = {}
        # The pass-time idle streak (`_track_idle`): a `wait`/`sleep` that changes nothing, counted
        # here where the other guards exempt it, so `_guard` can escalate past `IDLE_ESCALATE_REPEATS`
        # without dropping the label from the offer. Holds one label at a time; any other tick clears
        # it, so only a genuine run of the same lull builds.
        self._idle_wait_reps: dict[str, int] = {}
        # Death cells whose recovery walk already reached them and found nothing
        # (`[NO_MATCHING_ITEMS]` and the other final codes): `_can_recover` stops offering the
        # walk there, so the bot does not stand at an emptied death site until the window runs
        # out (live, run14: two loops, 117 ticks in all, after the kit was already lost).
        self._recover_written_off: set[tuple[int, int, int]] = set()
        # The death cell the last recovery walks could not reach, and how many in a row
        # (`[RECOVERY_SITE_UNREACHABLE]`): `RECOVER_UNREACHABLE_REPEATS` of them write it off.
        self._recover_unreachable: tuple[tuple[int, int, int] | None, int] = (None, 0)
        # The cell the last walks were refused from as shut in, and how many in a row
        # (`_note_boxed`); and how many tunnels `dig_out` has dug from that cell.
        self._boxed: tuple[tuple[int, int, int] | None, int] = (None, 0)
        self._dig_out_tries = 0
        # Decisions spent off the feet in water (`GameState.water_ticks`): the rescue waits out
        # the first ones so a crossing the server can swim is not torn up on sight (live, run15).
        self._water_ticks = 0
        # Defers in a row that met no damage and no survival reflex (`_note_defer`).
        self._defer_quiet = 0
        # Foreground calls in a row that ended `[BODY_HELD]` (`_note_held`).
        self._held_ticks = 0
        # Consecutive `[BODY_HELD]` ticks a *live* reflex (still inside its release budget) held
        # across, so a reflex that never releases is still caught by `BODY_HELD_LIVE_STOP`.
        self._held_live = 0
        # Foreground calls in a row the server refused with "body owner: <reflex>" (`_note_body_busy`).
        self._body_busy = 0
        # A `drop_junk` whose disposal pit the terrain refused (`[DROP_HOLE_UNAVAILABLE]`): while the
        # bot stays by that cell the relief drops the surplus on the open ground instead. That still
        # frees the slots it is for, and unlike the pit dig it cannot fail, so the loop cannot stall
        # on it. The refusal is the ground's, not the run's, so the cell it happened at is kept and
        # the latch is released once the bot has walked away from it (`DROP_HOLE_MEMORY`).
        self._drop_hole_blocked = False
        self._drop_hole_cell: tuple[float, float, float] | None = None
        # After dropping junk on open ground (no pit), step away so items aren't re-collected.
        self._drop_open_pending = False
        self._drop_pos: tuple[float,float,float]|None = None
        # The junk an open drop left on the ground and how much of each item it was, so the tick that
        # carries it back into the pack can be read as a drop that never happened (`_note_drop_undone`).
        self._drop_junk_cell: tuple[float, float, float] | None = None
        self._drop_junk_items: dict[str, int] = {}
        # Open drops in a row that were walked back over; `DROP_UNDONE_GIVE_UP` of them withholds the
        # label for `STUCK_COOLDOWN` ticks.
        self._drop_undone = 0
        # The way the bot last walked (`_note_heading`), and its value when the drop was made.
        self._heading: tuple[float, float] | None = None
        self._drop_heading: tuple[float, float] | None = None
        # Consecutive refused `step_away_drops` since the last drop; `STEP_AWAY_GIVE_UP` of them
        # releases the walk off so a step that cannot be made cannot wedge the bot.
        self._step_away_fails = 0
        # The ground read around that drop (`_scan_drop_ground`), the drop it was read for, and
        # the cells a walk off it was already refused at.
        self._drop_grid: dict = {}
        self._drop_grid_at: tuple[float, float, float] | None = None
        self._drop_refused: set[tuple[int, int, int]] = set()
        # A `place_chest` the base's ground refused (`[PLACE_NO_SUPPORT]`): no solid block
        # touches the cell beside the base, so the chest cannot stand there. Retrying can only
        # fail again, so the chain is dropped and the relief falls back to `drop_junk` (live,
        # Nether run: the answer came on every tick and the run never reached the portal).
        self._chest_blocked = False
        # A `place_furnace` the base's ground refused (`[PLACE_NO_SUPPORT]`): same as the chest,
        # the cell beside the base cannot hold it. The chain is dropped so `cook_food` falls back
        # to the temporary workstation `smelt_item` places itself.
        self._furnace_blocked = False
        # The layout's cell beside the base has no footing: the next attempt names no cell and
        # lets the server pick one it can support (`_furnace_args`). Only that attempt failing
        # gives the permanent furnace up.
        self._furnace_site_refused = False
        # What the base furnace was last seen to hold, from a `use_container inspect`. Empty until
        # `collect_smelted` looks; `_note_furnace` clears it once the furnace has been emptied, so
        # the step stops interrupting cooks.
        self._furnace_contents: dict[str, int] = {}
        # A `smelt_item` refused this furnace as occupied (`[FURNACE_NOT_EMPTY]`). That is the
        # signal to drain it, not a reason to give the cell up.
        self._furnace_occupied = False
        # The exact cell a placement was refused at because a block stood in it
        # (`[PLACE_TARGET_OCCUPIED]`): `make_room` digs that cell clear, since a pocket around
        # the bot need not even touch it (the chest cell sits beside the base, not the bot).
        self._blocked_cell: tuple[int, int, int] | None = None
        # The opaque block the server found sitting on the base chest's lid (`[CHEST_BLOCKED]`,
        # `perception.parse_block_above`): `stow_surplus` digs that exact cell before opening the
        # chest again, since the lid cannot swing under a full cube (live, run26: the buried base
        # put a cobblestone on the chest and the full pack could never be unloaded).
        self._chest_above: tuple[int, int, int] | None = None
        self._chest_above_name: str | None = None
        # Cells of the portal opening (`perception.portal_interior`) that hold a stray block,
        # read while a frame build is pending. `clear_portal` digs them, so a block left above
        # the support layer cannot stall the gate (live: a bed in the opening left
        # `light_portal` answering `[PORTAL_NO_FRAME]` on every tick).
        self._portal_blocked: list[tuple[int, int, int]] = []
        # Cells of the base footprint holding a block piled above ground level, read by
        # `_scan_base_terrain` while the gate is lit and the bot is home by day. `flatten_home_base`
        # digs them back to air; empty means the ground is flat and the step is not offered.
        self._raised: list[tuple[int, int, int]] = []
        # A `build_portal` the server answered `ok` to while it spent nothing (`_note_build`):
        # the frame already stands complete. The step's "resume a partial frame" clause would
        # otherwise re-offer the build on a finished frame for as long as any obsidian is left
        # in the pack, and a policy that keeps choosing it freezes the run at the base (live,
        # run25: 163 identical `build_portal` ticks on a finished frame, the bot at its base).
        self._frame_complete = False
        # Whether the base gate burns, remembered rather than re-scanned: the scan only names a
        # portal in a loaded chunk, so a bot 270 m into the Nether reads its own lit gate as unlit
        # and the base chain reopens (run124 it40-41). Latched by the scan, by `light_portal`, and
        # by any crossing - a body carried through a portal proves it burns.
        self._portal_lit = False
        # Frame cells a `build_structure` refused to dig (`_note_frame_cells`): a container the
        # movement policy will not break unasked. `clear_frame` digs each with the explicit
        # `collect_block` the policy allows, and the build resumes once the cell is clear.
        self._refused_frame: set[tuple[int, int, int]] = set()
        # The block name of each cell of the frame plane, from the frame scan
        # (`perception.scan_frame_volume`). `clear_frame` needs the name to hand `collect_block`.
        self._frame_names: dict[tuple[int, int, int], str] = {}
        # The crossing the loop is *intending* (`enter_portal` / `leave_nether`), so the
        # `_in_portal` rescue stands down while the body is in the gate. Counted down per observe
        # (`_note_dimension`) so a gate the bot merely walked into can never keep it switched off.
        self._enter_intent_ticks = 0
        # The Nether has been entered at least once, and where the bot landed doing it. The
        # Overworld gate is then closed (`enter_portal` stops being offered) and `leave_nether`
        # has a cell to walk back to when no exit portal block is loaded in the scan. The
        # arrival is recorded off an observed crossing only: a first tick that reads Nether
        # (`_last_dimension` is None) saw no crossing, and its position is wherever the last
        # run left the bot, not a gate - which is exactly what run74 took for the way home.
        # The server's own memory of the last crossing (`_nether_gate`) is what stands in for
        # those runs instead, read once (`_note_nether_gate`).
        self._nether_entered = False
        self._nether_arrival: tuple[int, int, int] | None = None
        self._last_dimension: str | None = None
        self._nether_gate: tuple[int, int, int] | None = None
        self._gate_read = False
        # Where the last "is there a lit portal loaded?" read was taken (`_note_nether_gate`),
        # so the fallback scan runs as the bot walks instead of on every Nether tick.
        self._gate_scanned: tuple[float, float] | None = None
        # The hop toward the Nether exit the terrain refused, and how many times in a row at the
        # same cell (`_note_nether_hop`): a refused hop leaves the body where it was, so the same
        # aim would be refused again until it is shortened.
        self._nether_hop: tuple[tuple[int, int] | None, int] = (None, 0)
        # Marches that got no route at all, in a row (`_note_explore`): a stopped march leaves the
        # body where it was, so the next bearing would be the same wall. Turned a quadrant per
        # stall (`_clear_march_heading`) and capped for a pearl wave (`PEARL_MARCH_STALL_LIMIT`).
        self._explore_stalls = 0
        # Cells a march or hop was refused a route from this trip, and the breadcrumb line of
        # ground the body walked, oldest first (`_note_dead_end`). Together they are the way
        # back: the retreat aims at the oldest waypoint that is not itself a dead end.
        self._dead_ends: list[tuple[int, int, int]] = []
        self._trail: list[tuple[int, int, int]] = []
        # The cell the body has been standing on, and how long (`_note_dead_end`): the pair that
        # ends a run that has walked nowhere (`DEAD_END_STANDSTILL`/`DEAD_END_REFUSALS`).
        self._still_cell: tuple[int, int, int] | None = None
        self._still_ticks = 0
        self._still_refusals = 0
        self._nether_ticks = 0
        self._nether_travel = 0.0
        self._nether_last_pos: tuple[float, float] | None = None   # (x, z) of the last tick
        # The blaze powder reached the chest at the Overworld portal (`_note_stow`): the phase-3
        # goal. Latched on the deposit's own success, the same shape as `_frame_complete`.
        self._powder_stowed = False
        # The stronghold phase's latches (docs/stronghold.md), each set on its action's own
        # result: the open end portal (`_note_portal`, the phase goal), the saved eye-of-ender
        # bearing (`_note_locate`) and a gate chest out of powder (`_note_take_powder`).
        self._end_portal_active = False
        self._stronghold_estimated = False
        self._powder_exhausted = False
        # The stronghold respawn pin: set once `place_bed_stronghold` reports `respawnSet`, which
        # the host now records for a daytime bed click exactly as for a night sleep, so the run's
        # end criterion (portal active + bed at stronghold + respawn pinned) can close without a
        # separate night sleep. A portal that refuses the crossing on the respawn pin clears it
        # again (see `_note_sleep_stronghold` and `_note_end_crossing`).
        self._slept_at_stronghold = False
        self._respawn_pin_clears = 0
        # Phase 5's latches (the End fight), each set on its own action's receipt: the End has been
        # entered at least once (`_note_end_entered`, on an `enter_end_portal` success), the dragon
        # has died (`_note_dragon`, from a kill receipt - the run's goal), and the Overworld cell of
        # the active end portal to step into (`_note_portal`, the `activate_portal` centre). Each only
        # ever sets, the same shape as `_end_portal_active`; a cold restart rebuilds them from the
        # logged state (`_restore_world`), so a run resumed in the End does not re-ask them.
        self._end_entered = False
        self._dragon_slain = False
        self._end_portal_cell: tuple[int, int, int] | None = None
        # The height `position_end` was refused at, read back out of the server's
        # `[NAVIGATION_TARGET_UNSUPPORTED]` answer (`_note_end_fountain`): the walk re-aims at it
        # instead of the hardcoded fountain cell, whose column may have its ground lower (run321).
        self._end_fountain_y: int | None = None
        # The end portal frame the locate phase confirmed (`_note_locate`): the cell the bot has to
        # walk to before `activate_end_portal` can aim at anything. A locate "succeeds" the moment a
        # frame chunk loads, so this is the only record of where the frame actually is.
        self._stronghold_frame: tuple[int, int, int] | None = None
        # The dry shore a `tunnel_to` established for that frame (`_note_frame_tunnel`, restored
        # from the server's `stronghold_landmarks` row): the staircase's start, and the walk's only
        # address near a deep column once the dig's tries are spent (run317's dead end navigated
        # at the seabed cell under the frame and timed out on it twelve ticks running).
        self._stronghold_entrance: tuple[int, int, int] | None = None
        # How many times a `[PORTAL_NO_FRAME]` has thrown that address away (see `_note_portal`).
        self._frame_relocates = 0
        # How many staircase digs the loop has tried for that frame (`_note_frame_tunnel`): the
        # walk cannot reach a frame buried under the surface, so the dig is capped rather than
        # offered forever (see `STRONGHOLD_TUNNEL_TRIES`).
        self._frame_tunnel_tries = 0
        # Pearl trips the waves have made (`_note_dimension`), counted once the rod haul is
        # stowed so the rod trip itself never counts. After `PEARL_WAVE_MAX_TRIPS` the Overworld
        # enderman roam takes over; a per-run latch, reset on a cold start like `_barter_attempts`.
        self._pearl_wave_trips = 0
        # Barter calls the run has made (`_note_barter`). The gold reserve is dug only while the
        # cap is not reached, so a route that keeps missing pearls does not turn the lull into a
        # permanent gold farm.
        self._barter_attempts = 0
        # The cells a powder stow actually deposited into (`_note_stow`): the network's roomy
        # chest, not necessarily `chest_pos`. `take_blaze_powder` withdraws from these, and the
        # exhaustion latch only fires once every remembered cell has come up empty.
        self._powder_cells: list[tuple[int, int, int]] = []
        # Blaze powder the loop booked into the remembered chest cells, counted from the stow and
        # withdraw deltas. The rod haul is sized on the eyes the frame still owes, and the only
        # honest way to know how much of that powder is already banked is to book it here.
        self._powder_bank = 0
        # Sockets of the end portal frame this run has filled, from the eyes `activate_portal`
        # spent (`_note_portal`). The world's own pre-filled sockets are never reported.
        self._frame_eyes = 0
        # Fortress landmark cells the bot has already stood on with nothing to show for it
        # (`_note_landmark`); `_fortress_hit` refuses them, so the Nether search moves on instead
        # of re-walking a cage it is already on.
        self._nether_landmarks: list[tuple[int, int, int]] = []
        # The world's own record of what is already built, read once (`_bootstrap_world`) from the
        # server's durable database, and the checkpoint this loop wrote for the same world. Every
        # milestone the run decides on is resolved against these in `progress.progress_of`.
        self._durable: progress.DurableFacts = progress.DurableFacts()
        self._bootstrapped = False
        # The milestone set the last checkpoint note was written for. A tuple, never a method:
        # `_checkpoint_key` is the function that computes it, `_checkpoint_written` the record of
        # what was written, so a phase change is a difference between the two.
        self._checkpoint_written: tuple | None = None
        self._checkpoint_warned = False
        self.graph = self._build()

    async def _bootstrap_world(self, gs) -> None:
        """Once per run: read what this world already contains, and stand it in the latches.

        A cold start on a half-played world is the case this exists for. The ~40 loop latches
        come back `False`/`[]`, and the two world reads that could correct them -- `view_blocks`
        and the inventory -- only answer inside loaded chunks. A run that restarts 300 m from its
        base therefore sees no gate, no bed, no chest and no frame, and the honest reading of that
        is "nothing has been built yet": the obsidian chain reopens, the bed is crafted again, the
        rod haul is re-run for powder sitting in a chest the bot cannot see (run47 poured a second
        portal beside a lit one for exactly this reason).

        The server's own tables answer across the death, the dimension and the restart, so they
        are read once at the start and written into the same latches the actions set. Nothing here
        is a new kind of truth: it is the ledger taking the place of a scan that cannot reach.

        The reads are individually guarded. A world with no ledger rows, a table the server has
        not created yet and a transport blip all look the same -- an absent fact -- and the
        milestone then falls back to the scan and the latch exactly as it did before.
        """
        if self._bootstrapped:
            return
        self._bootstrapped = True
        try:
            facts = await progress.bootstrap_progress(self.mcp)
        except Exception as exc:
            self.log.append({"stage": "policy", "reason": "world_ledger_unreadable",
                            "error": str(exc)[:160]})
            return
        self._durable = facts
        restored = []
        if facts.gate_lit and not self._portal_lit:
            self._portal_lit = True
            restored.append("gate_lit")
        if (facts.frame_complete or facts.gate_lit) and not self._frame_complete:
            self._frame_complete = True
            restored.append("frame_complete")
        if facts.end_portal_active and not self._end_portal_active:
            self._end_portal_active = True
            restored.append("end_portal_active")
        if facts.frame_eyes > self._frame_eyes:
            self._frame_eyes = facts.frame_eyes
            restored.append("frame_eyes")
        if facts.stronghold_estimated and not self._stronghold_estimated:
            self._stronghold_estimated = True
            restored.append("stronghold_estimated")
        if facts.stronghold_frame and not self._stronghold_frame:
            self._stronghold_frame = facts.stronghold_frame
            restored.append("stronghold_frame")
        if facts.stronghold_entrance and not self._stronghold_entrance:
            self._stronghold_entrance = facts.stronghold_entrance
            restored.append("stronghold_entrance")
        if facts.nether_entered and not self._nether_entered:
            self._nether_entered = True
            restored.append("nether_entered")
        # The counters only this run knows: how many pearl waves it already spent, how many
        # barter rolls the gold reserve has burned. The checkpoint note is the only source.
        if facts.pearl_wave_trips > self._pearl_wave_trips:
            self._pearl_wave_trips = facts.pearl_wave_trips
            restored.append("pearl_wave_trips")
        if facts.barter_attempts > self._barter_attempts:
            self._barter_attempts = facts.barter_attempts
            restored.append("barter_attempts")
        note = facts.checkpoint
        if note:
            cells = note.get("powder_cells")
            if isinstance(cells, list):
                for cell in cells:
                    if (isinstance(cell, (list, tuple)) and len(cell) == 3
                            and tuple(cell) not in self._powder_cells):
                        self._powder_cells.append(tuple(cell))
                if self._powder_cells:
                    restored.append("powder_cells")
            bank = note.get("powder_bank")
            if isinstance(bank, int) and bank > self._powder_bank:
                self._powder_bank = bank
                restored.append("powder_bank")
            frame = note.get("stronghold_frame")
            if isinstance(frame, (list, tuple)) and len(frame) == 3 and not self._stronghold_frame:
                self._stronghold_frame = tuple(int(v) for v in frame)
                restored.append("stronghold_frame")
            entrance = note.get("stronghold_entrance")
            if (isinstance(entrance, (list, tuple)) and len(entrance) == 3
                    and not self._stronghold_entrance):
                self._stronghold_entrance = tuple(int(v) for v in entrance)
                restored.append("stronghold_entrance")
            # Phase 5: the stronghold sleep, the End crossing, the dragon's death and the portal
            # cell. A restart in the Overworld entry window reads these back so the End candidates
            # reopen (the sleep already pinned the respawn) instead of re-running the bed chain.
            if note.get("slept_at_stronghold") and not self._slept_at_stronghold:
                self._slept_at_stronghold = True
                restored.append("slept_at_stronghold")
            if note.get("end_entered") and not self._end_entered:
                self._end_entered = True
                restored.append("end_entered")
            if note.get("dragon_slain") and not self._dragon_slain:
                self._dragon_slain = True
                restored.append("dragon_slain")
            # run322/323: the Nether deposit latch rides in the same note as `powder_banked`, and a
            # cold start that read only the dragon's receipt still failed `nether_expedition_complete`
            # - the run could not close its goal into a world whose powder had been banked long ago.
            if note.get("powder_banked") and not self._powder_stowed:
                self._powder_stowed = True
                restored.append("powder_banked")
            portal_cell = note.get("end_portal_cell")
            if (isinstance(portal_cell, (list, tuple)) and len(portal_cell) == 3
                    and not self._end_portal_cell):
                self._end_portal_cell = tuple(int(v) for v in portal_cell)
                restored.append("end_portal_cell")
            fountain_y = note.get("end_fountain_y")
            if isinstance(fountain_y, int) and self._end_fountain_y is None:
                self._end_fountain_y = fountain_y
                restored.append("end_fountain_y")
        if restored:
            self.log.append({"stage": "policy", "reason": "world_state_restored",
                             "facts": restored, "gate": facts.gate_cell})
        # Explicit equipment audit: report missing pieces so re-armament is visible at cold start
        self._audit_kit(gs)

    def _audit_kit(self, gs) -> None:
        """Report any missing pieces of the diamond kit at cold start.
        
        The kit_worn milestone is scan-based (live), so a missing piece reopens the tree. This audit
        logs what is missing so the re-armament is visible in the narrative.
        """
        from .actions.predicates import _armor_present, _has, DIAMOND_ARMOR, DIAMOND_PICK_TIER, _pick_tier
        missing = []
        inv = gs.inventory
        tier = _pick_tier(inv, gs.tools)
        if tier < DIAMOND_PICK_TIER:
            missing.append("diamond_pickaxe")
        if not _has(inv, "diamond_sword"):
            missing.append("diamond_sword")
        for slot, _ in DIAMOND_ARMOR:
            if not _armor_present(gs, slot):
                missing.append(f"diamond_{slot}")
        if missing:
            self.log.append({"stage": "policy", "reason": "kit_audit",
                           "missing": missing})

    def _inject(self, gs):
        """Carry the loop-owned facts perception cannot see into the GameState."""
        self._adopt_homebase(gs)
        gs.base = self.base
        gs.want_iron_armor = self._want_iron_armor
        gs.surface = self.surface
        gs.surface_wet = frozenset(self._surface_wet)
        gs.surface_top = dict(self._surface_top)
        gs.chest_pos = self.chest_pos
        gs.banked = dict(self.banked)
        gs.banked_stores = self._banked_stores
        gs.extra_chests = tuple(self._extra_chests)
        gs.chests_full = frozenset(self._chests_full)
        gs.overflow_skip = frozenset(self._overflow_no_support)
        gs.placement_refused = frozenset(self._placement_refused)
        gs.nether_travel = self._nether_travel
        gs.barter_attempts = self._barter_attempts
        gs.furnace_pos = self.furnace_pos
        gs.smoker_pos = self.smoker_pos
        gs.bed_pos = self.bed_pos
        gs.base_adopted = self._base_adopted
        gs.build_site = self.build_site
        gs.pour_skip = frozenset(self._pour_skip)
        gs.stance_skip = frozenset(self._stance_skip)
        gs.rescue_skip = frozenset(self._rescue_skip)
        gs.lava_walked = frozenset(self._lava_walked)
        gs.lava_retired = frozenset(self._lava_retired)
        gs.lava_seen = self._lava_seen
        gs.stuck_labels = frozenset(self._stuck_off)
        gs.recover_written_off = frozenset(self._recover_written_off)
        gs.boxed_in = self._boxed[1] >= BOXED_REPEATS
        gs.dig_out_try = self._dig_out_tries
        gs.air_cells = self._air_cells
        # One decision off the feet in water, counted here so `candidates` can hold the rescue
        # back for its first moments (live, run15).
        self._water_ticks = self._water_ticks + 1 if (gs.in_water and not gs.on_ground) else 0
        gs.water_ticks = self._water_ticks
        gs.defer_quiet = self._defer_quiet
        self._release_hole_memory(gs.pos)
        gs.drop_hole_blocked = self._drop_hole_blocked
        gs.drop_open_pending = self._drop_open_pending
        gs.drop_pos = self._drop_pos
        gs.drop_heading = self._drop_heading
        gs.drop_away = (step_away_cell(self._drop_grid, self._drop_pos, gs.pos,
                                       frozenset(self._drop_refused), self._drop_heading)
                        if self._drop_open_pending and self._drop_pos is not None else None)
        gs.chest_blocked = self._chest_blocked
        gs.furnace_blocked = self._furnace_blocked
        gs.furnace_site_refused = self._furnace_site_refused
        gs.furnace_contents = dict(self._furnace_contents)
        gs.furnace_occupied = self._furnace_occupied
        gs.blocked_cell = self._blocked_cell
        gs.chest_above = self._chest_above
        gs.chest_above_name = self._chest_above_name
        gs.portal_blocked = list(self._portal_blocked)
        gs.raised_cells = list(self._raised)
        gs.refused_frame = tuple(sorted(self._refused_frame))
        gs.frame_names = dict(self._frame_names)
        # The frame-plane read only exists with the base chunks loaded, so a bot that finished the
        # frame and walked off reads it back as blank, `_frame_needs_obsidian` sees "no frame", and
        # the obsidian chain reopens for a gate already built (live run97 it142-145: 290 m out, a
        # blank scan, a second ten obsidian mined). Latch completion the moment the plane shows it -
        # the same one-way flag `_note_build` sets from a no-op build - so it holds wherever the bot
        # roams and a later blank scan can never read the frame back to unbuilt.
        if _frame_short_at_base(gs):
            # The latch is one-way, and a frame can lose blocks after it fires: live, run103 -
            # ten obsidian spent at it114, the plane read latched it complete, two of those cells
            # were air again by it191, and the bot held the two blocks in its pack and `wait`ed at
            # its own gate for fifty ticks while `build_portal` stayed stepped over. The read that
            # names the frame's own obsidian is the frame talking about itself, so it may undo the
            # latch; a blank read names nothing and leaves it standing (run97).
            self._frame_complete = False
        elif not self._frame_complete and (_frame_complete_at_base(gs) or _portal_lit_scan(gs)):
            # A lit portal block in a loaded chunk is the frame standing: the server never places
            # one into a short frame (`[PORTAL_NO_FRAME]`), so the latch can fire from the scan even
            # when the frame plane itself is blank (base chunks unloaded after the build).
            self._frame_complete = True
        gs.frame_complete = self._frame_complete
        # The gate burns or it does not, and the scan only answers that while its chunk is loaded.
        # Latched here the way `frame_complete` is, so a bot standing away from the base - or on the
        # far side of the gate, in the Nether - does not read a lit portal as an unlit one.
        if _portal_lit_scan(gs):
            self._portal_lit = True
        gs.portal_lit = self._portal_lit
        gs.enter_intent = self._enter_intent_ticks > 0
        gs.nether_entered = self._nether_entered
        gs.nether_arrival = self._nether_arrival
        gs.nether_gate = self._nether_gate
        gs.nether_hop_repeats = self._nether_hop[1]
        gs.explore_stalls = getattr(self, "_explore_stalls", 0)
        gs.nether_ticks = self._nether_ticks
        gs.powder_stowed = self._powder_stowed
        gs.end_portal_active = self._end_portal_active
        gs.slept_at_stronghold = getattr(self, "_slept_at_stronghold", False)
        gs.stronghold_estimated = self._stronghold_estimated
        gs.stronghold_frame = self._stronghold_frame
        gs.stronghold_entrance = getattr(self, "_stronghold_entrance", None)
        gs.powder_exhausted = self._powder_exhausted
        gs.frame_tunnel_tries = getattr(self, "_frame_tunnel_tries", 0)
        gs.pearl_wave_trips = self._pearl_wave_trips
        gs.powder_cells = tuple(self._powder_cells)
        gs.powder_bank = self._powder_bank
        gs.frame_eyes = self._frame_eyes
        gs.nether_landmarks = frozenset(self._nether_landmarks)
        gs.dead_end_cells = frozenset(getattr(self, "_dead_ends", ()))
        gs.walked_trail = tuple(getattr(self, "_trail", ()))
        gs.end_entered = self._end_entered
        gs.dragon_slain = self._dragon_slain
        gs.end_portal_cell = self._end_portal_cell
        gs.end_fountain_y = getattr(self, "_end_fountain_y", None)
        # Which Nether trip the body is on, derived from the same predicate the planner's Nether
        # block splits on, so the phase sentence the model reads describes the trip it is really
        # making (see `perception._phase_key`).
        gs.nether_trip = "pearls" if _pearl_wave_trip(gs) else "rods"
        # The one milestone object, resolved after every latch above has been copied in, so the
        # ledger, the scan and the run's own bookkeeping meet in one place with one precedence.
        gs.progress = progress.progress_of(gs, self._durable)
        return gs

    async def _scan_build_site(self, gs) -> None:
        """Look for level ground to raise the base on, while the base is still unset.

        The portal frame only fits where its whole bottom row stands on level ground, so the
        base scan reads two boxes around the bot -- its own level and four above
        (`perception.scan_ground` + `targets.flat_build_site`). Skipped once a site is found or
        a base is adopted, before the diamond kit exists (the base is not raised yet) and while
        the bot is still below the surface (`_at_surface` -- a cave floor is not a base site);
        re-run only after the bot has moved a few blocks, so it does not pay for the reads
        every tick.
        """
        if self.base is not None or self.build_site is not None or gs.pos is None:
            return
        if not _gear_ready(gs):
            return
        if not _at_surface(gs):
            # No surface learned yet, or the bot is still on a cave floor: a scan here would
            # propose the cave floor itself, whose mined `air` overhead reads exactly like sky
            # (`flat_build_site` cannot tell). Wait until `surface_up` has brought the bot out.
            return
        px, _, pz = gs.pos
        at = self._build_site_scanned
        if at is not None and abs(at[0] - px) + abs(at[1] - pz) < 4.0:
            return
        self._build_site_scanned = (px, pz)
        grid: dict = {}
        # Two reads: the bot's own level, and four above it. The single box reaches only ±3,
        # and a frame site needs four clear cells above its ground, so one read alone can only
        # confirm ground at or below the bot's feet -- useless to a bot that stands in a dip
        # with the level ground overhead.
        for dy in (0, 4):
            grid.update(perception.parse_box(await perception.scan_ground(self.mcp, gs.pos, dy)))
        self.build_site = flat_build_site(grid, gs.pos)

    async def _scan_bed_site(self, gs) -> None:
        """Prove the site a nearby standing bed anchors can carry the portal frame, once.

        `_adopt_homebase` re-anchors the base on a bed a restart (or an early `sleep`) left in the
        world, and that path never met `establish_base`'s `flat_build_site` clearance. A bed the
        run laid underground or on a slope then pins the base where the frame cannot be raised
        (live, run17: the base sat nine blocks under the surface and the frame's top and west cells
        stayed stone). This reads the ground around the bed -- its own level and four above, as
        `_scan_build_site` does for the bot -- and records the base only when
        `targets.bed_frame_site` accepts it, so a bad site falls through to `establish_base`. The
        read is kept per bed cell, so it is paid once.
        """
        if self.base is not None or gs.pos is None:
            return
        bed = gs.resource_nearest("white_bed")
        if bed is None or bed.distance > ADOPT_BED_RADIUS:
            self._bed_base = None
            self._bed_base_scanned = None
            return
        at = (bed.x, bed.y, bed.z)
        if self._bed_base_scanned == at:
            return
        self._bed_base_scanned = at
        grid: dict = {}
        for dy in (0, 4):
            grid.update(perception.parse_box(
                await perception.scan_ground(self.mcp, (bed.x, bed.y, bed.z), dy)))
        self._bed_base = (bed.x, bed.y - 1, bed.z) if bed_frame_site(grid, bed) else None

    async def _scan_drop_ground(self, gs) -> None:
        """Read the ground around an open drop once, so the walk off it aims at real footing.

        One `view_blocks box` per drop, paid only while the walk off it is still owed; the
        cell itself is picked on every tick from this read (`targets.step_away_cell`), passing
        over the cells a walk was refused at.
        """
        if not self._drop_open_pending or self._drop_pos is None:
            self._drop_grid, self._drop_grid_at = {}, None
            return
        if self._drop_grid_at == self._drop_pos:
            return
        self._drop_grid_at = self._drop_pos
        self._drop_refused.clear()
        try:
            self._drop_grid = perception.parse_box(await perception.scan_ground(
                self.mcp, self._drop_pos, 0,
                "read the ground around the junk just dropped to find footing to step away to"))
        except Exception:
            self._drop_grid = {}

    async def _observe(self):
        """One perception read, with the loop-owned facts and the base-site scan folded in."""
        gs = await perception.build(self.mcp)
        await self._bootstrap_world(gs)
        await self._adopt_portal_base(gs)
        await self._scan_bed_site(gs)
        await self._scan_drop_ground(gs)
        await self._walk_home_to_memory(gs)
        await self._note_nether_gate(gs)
        await self._note_stocked_chest(gs)
        self._note_dimension(gs)
        gs = self._inject(gs)
        await self._scan_build_site(gs)
        await self._scan_portal_opening(gs)
        await self._scan_base_terrain(gs)
        if self._base_adopted and _at_base(gs):
            # The re-adopted base has been reached: from here behave as if the run raised it.
            self._base_adopted = False
        self._settle_home_anchor(gs)
        return gs

    async def _walk_home_to_memory(self, gs) -> None:
        """Stand a provisional base on the chest this bot last kept, so a run can walk home again.

        `base` is per-run state, so a restart loses it, and both ways back are bounded by what the
        world has loaded: the lit portal and the bed a previous run left are found only within view
        distance, which after a death in the Nether is nowhere near the base. That is not a rare
        edge - the bot died 300 m from home, the bed at the base was gone, and the run answered by
        raising a second base on open ground and pouring a second portal with obsidian it had to
        mine again (live, run47, `establish_base` at (19,73,476) beside 4 fresh obsidian).

        The chest is different. The server keeps every container the bot has opened in its own
        database, and a read of that database is not a read of the world: the entry outlives the
        death, the dimension change and the restart, and it answers from any distance. So the
        standing cell beside it becomes a provisional base and `go_home` walks the bot there. On
        arrival `_settle_home_anchor` drops the guess, because by then the real anchor is in view
        distance and the portal and bed scans can name it properly. The chest alone cannot: it is
        placed at base+(0,1,1), but `_adopt_homebase` also accepts any chest within four blocks, so
        its position does not determine the base and must not be treated as if it did.

        One read, once per run, and only while the run has no base at all. This is the rescue, not
        the normal path: a run that has never kept a chest finds nothing and carries on.
        """
        if self.base is not None or self.chest_pos is not None or gs.pos is None:
            return
        if "nether" in str(gs.dimension or "").lower():
            # The remembered chest is in the Overworld. Guessing a base from a Nether position is
            # how a run ends up building where it cannot come back from.
            return
        try:
            home = await perception.remembered_home(self.mcp)
        except Exception:
            return
        if home is None:
            return
        self._home_anchor = home
        self._home_ticks = HOME_ANCHOR_TICKS
        self.chest_pos = home
        self.base = (home[0], home[1] - 1, home[2] + 1)

    async def _note_nether_gate(self, gs) -> None:
        """Read the server's own memory of the last crossing, once, while the bot is in the Nether.

        A run that starts with the bot in the Nether has no crossing to record the exit cell
        from: the one that put the bot down there happened while another process was running,
        and the graph resets with every restart. It is not without the fact though, because
        the server is not: it writes a `player_dimension_change` event with the position it
        delivered the bot at, in the database that outlives the death, the dimension change and
        the restart (`perception.REMEMBERED_GATE_SQL`). That is the way home out of the Nether,
        and the alternative is what run74 did with a "arrival" of its own making: 250 blocks of
        walking to the cell it started on, then standing at bare basalt for a gate that was
        never there, the bot dying down where no drop is ever coming back.

        The same read of memory `_walk_home_to_memory` makes, once per run and paid only when
        the bot stands where the answer is used: the overworld tick does not owe it.

        A wiped database answers nothing - `lab.sh up --fresh` and a `--ledger` reset both take
        the `player_dimension_change` rows with them - and then the run starts in the Nether with
        no way home at all: `leave_nether` was offered every tick, resolved to None, and the tick
        deferred (live, run163 it0-6, standing at y=125 under the bedrock ceiling). The portal
        block itself is still in the world, so when the memory is silent the scan in
        `scan_portal_corner` names it: unfiltered by `RESOURCE_RADIUS`, repeated as the bot walks
        (`_gate_scanned`) so a gate whose chunk loads late is still found.
        """
        if "nether" not in str(gs.dimension or "").lower():
            return
        if self._nether_gate is not None:
            return
        if not self._gate_read:
            self._gate_read = True
            try:
                gate = await perception.remembered_gate(self.mcp)
            except Exception:
                gate = None
            if gate is not None:
                self._nether_gate = gate
                return
        if gs.pos is None:
            return
        px, pz = gs.pos[0], gs.pos[2]
        at = self._gate_scanned
        if at is not None and abs(at[0] - px) + abs(at[1] - pz) < 8.0:
            return
        self._gate_scanned = (px, pz)
        try:
            self._nether_gate = await perception.scan_portal_corner(self.mcp)
        except Exception:
            return

    async def _note_stocked_chest(self, gs) -> None:
        """Read what every Overworld chest the network owns last held; keep the edibles.

        The same database read `_walk_home_to_memory` makes, one column wider. It is a read of the
        server's memory rather than of the world, so it answers from the Nether, from 300 blocks
        away and after a restart, and it costs no `use_container` inspection on the tick.

        Every chest of the network, not the newest one: a storage network grows past its first
        chest, and a read bound to one cell would lose the provisions standing in the overflow --
        the total that stops hunts would come up one container short and the run would hunt
        beside its own base again. The database knows no network (it lists every container the
        bot has ever opened, in any base, in any world), so the loop filters the rows to the
        cells it placed or adopted: what it owns is what it banks.

        Edibles only: the count exists to answer "is there food banked?", and every other item in
        the chest would be carried into every state, the narrative and every logged tick for
        nothing. A snapshot from the last observation is the right shape - the loop is the only
        writer, so what the chest held when the bot last touched it is what the bot put there.
        """
        if self._stock_read is not None and gs.pos is not None:
            dx = abs(self._stock_read[0] - gs.pos[0]) + abs(self._stock_read[2] - gs.pos[2])
            if dx < 16.0:
                return
        try:
            res = await self.mcp.read("query_bot_data",
                                    {"sql": perception.REMEMBERED_STOCKS_SQL},
                                    "read what the chests at the base last held")
            rows = perception.parse_remembered_stocks(perception.coerce(res.data, res.text))
        except Exception as exc:
            # Loudly, once, and only while it has never worked. Swallowed, a wrong argument name
            # and a genuinely empty chest look identical - both leave `banked` empty - and the read
            # would then quietly fail to prevent the hunt it exists to prevent. Logged rather than
            # raised: a chest that cannot be read is not a reason to stop the run.
            if not self._stock_warned:
                self._stock_warned = True
                self.log.append({"stage": "policy", "reason": "chest_stock_unreadable",
                                 "error": str(exc)[:160]})
            return
        self._stock_read = gs.pos
        network = {tuple(self.chest_pos)} if self.chest_pos is not None else set()
        network |= {tuple(cell) for cell in self._extra_chests}
        # The milestone's chest set, which is wider than the network when the run has no base
        # yet. A bot that starts in the Nether never adopts one: `_walk_home_to_memory` steps out
        # down there, so `network` is empty and the powder a previous run banked at the gate is
        # invisible to the latch that gates the whole stronghold phase -- `nether_expedition_open`
        # then reopens and marches the bot back through the gate for rods already in a chest it
        # cannot see. For the milestone, a chest is the base's chest when it holds powder and
        # stands beside the gate the ledger recorded lighting, or beside the home the loop
        # remembered. The network filter that `stow_surplus` and `take_stored_food` use is
        # untouched: a milestone is not a licence to raid somebody else's container.
        milestone = set(network)
        anchor = self._gate_anchor()
        if self.chest_pos is None and anchor is not None:
            for cell, counts in rows:
                if cell in milestone or int(counts.get(BLAZE_POWDER_ITEM, 0)) <= 0:
                    continue
                if (abs(cell[0] - anchor[0]) <= progress.GATE_CHEST_RADIUS
                        and abs(cell[2] - anchor[2]) <= progress.GATE_CHEST_RADIUS):
                    milestone.add(cell)
        edible: dict[str, int] = {}
        stores: list[tuple] = []
        powder_cells: list[tuple] = []
        for cell, counts in rows:
            if cell not in milestone:
                continue
            if int(counts.get(BLAZE_POWDER_ITEM, 0)) > 0:
                powder_cells.append(cell)
            if cell not in network:
                continue
            for name, count in counts.items():
                if name in perception.EDIBLE_NAMES and int(count) > 0:
                    edible[name] = edible.get(name, 0) + int(count)
                    stores.append((cell, name, int(count)))
        # The same read answers the question the rod gate asks: how much blaze powder the network
        # actually holds. Booked from the world rather than from the run's own arithmetic, the
        # demand-sized haul (`_rods_target`) knows whether the eyes are already paid for instead
        # of trusting a book a raided chest would have falsified.
        self._powder_bank = sum(int(counts.get(BLAZE_POWDER_ITEM, 0))
                                for cell, counts in rows if cell in milestone)
        self.banked = edible
        self._banked_stores = tuple(stores)
        self._adopt_powder_stow(powder_cells)

    def _gate_anchor(self) -> tuple[int, int, int] | None:
        """The cell the base's gate stands on, for measuring a chest against it.

        The run's own chest, then its base, then the gate the server's ledger recorded lighting --
        in that order, because the loop's own anchor is the only one it can act on, and the
        ledger's is the only one that survives a cold start. None when neither knows: a world
        with no recorded gate has no anchor to measure a chest against, and the milestone stays
        unclaimed rather than guessed.
        """
        if self.chest_pos is not None:
            return tuple(self.chest_pos)
        if self.base is not None:
            return tuple(self.base)
        if self._durable.gate_cell is not None:
            return self._durable.gate_cell
        return None

    def _adopt_powder_stow(self, powder_cells: list[tuple]) -> None:
        """Re-derive the powder-stowed milestone from the chest a previous run filled.

        `_powder_stowed` (= `nether_expedition_complete`) is the loop latch set when a stow
        deposit succeeds (`_note_stow`); a cold start forgets it, and `nether_expedition_open`
        then reads True again and marches the bot back through the gate for nine rods it already
        banked - the most dangerous stretch of the run, re-run for powder sitting in its own chest.
        The powder is a real deposit, though, and the server's container database answers it across
        the restart (the read `_note_stocked_chest` just made, filtered to the cells this base
        owns). So blaze powder standing in a network chest latches the milestone from the world,
        the same fact the deposit would have set: the first Nether haul is behind the bot.

        One-way and only ever set True: a chest drained of its powder (withdrawn and spent) leaves
        the latch untouched, and `_note_take_powder`/`_nether_topup_wanted` own that reopening. The
        cells are remembered too (`_powder_cells`), so a withdraw after a restart looks in the same
        chest the stow used rather than reading an empty main chest and re-hauling a top-up it does
        not owe.
        """
        if not powder_cells:
            return
        for cell in powder_cells:
            if cell not in self._powder_cells:
                self._powder_cells.append(cell)
        if not self._powder_stowed:
            self._powder_stowed = True
            self.log.append({"stage": "policy", "reason": "powder_stow_readopted",
                             "cells": powder_cells})

    def _settle_home_anchor(self, gs) -> None:
        """Retire the provisional base once the bot stands on it, or when the window runs out.

        On arrival the guess has done its job and has to go: the base it named is a guess, and a run
        that kept it would go on pouring the frame plane at a cell it never checked --
        `flat_build_site` only ever cleared the site the run chose for itself. With `base` unset
        again, the lit portal and the bed are within view distance and `_adopt_portal_base` /
        `_adopt_homebase` name the real one on the next tick. If neither is standing,
        `establish_base` raises a fresh site where the bot actually stands, which is the right
        answer when there is genuinely nothing left to go back to.
        """
        if self._home_anchor is None:
            return
        if _at_base(gs):
            self._home_anchor = None
            self._home_ticks = 0
            self.base = None
            return
        self._home_ticks -= 1
        if self._home_ticks > 0:
            return
        # The walk did not arrive in `HOME_ANCHOR_TICKS` decisions. Stop guessing: an anchor the
        # bot cannot reach would stand between it and every base step, and the stuck guard would
        # then have to unpick a stall that was never the world's fault.
        self.log.append({"stage": "policy", "reason": "home_anchor_given_up",
                         "cell": self._home_anchor, "ticks": HOME_ANCHOR_TICKS})
        self._home_anchor = None
        self._home_ticks = 0
        self.base = None

    def _note_dimension(self, gs) -> None:
        """Count down a standing crossing intent and remember the Nether arrival.

        The intent is a tick count, not a flag that a gate is seen: the crossing action blocks
        until the server settles it and the teleport needs a moment after that, so the rescue has
        to stay down for a bounded number of ticks around the crossing and then come straight back
        - a gate the bot merely walked into must never keep the rescue switched off for good.

        Arrival is read off the observed dimension rather than off the action result, because that
        is what actually puts the bot in the Nether — but only off a crossing the run observed:
        a dimension that flips from not-Nether to Nether. A first tick that already reads Nether
        saw no crossing, and the cell it stands on says nothing about a portal; it is wherever the
        previous run left the bot, and treating it as the arrival is what run74 did: (-469,57,421)
        of bare basalt, walked back to, mistaken for the way home until the bot died
        (`_note_nether_gate` is the cold start's real source).
        """
        dim = str(gs.dimension or "").lower()
        previous = self._last_dimension
        crossed = "nether" in dim and self._last_dimension is not None \
            and "nether" not in self._last_dimension
        self._last_dimension = dim
        if self._enter_intent_ticks > 0:
            self._enter_intent_ticks -= 1
        if "nether" in dim:
            # Standing in the Nether is itself proof the gate burns: nothing carries a body through
            # an unlit portal. The scan read of the base gate is gone down here (its chunk is not
            # loaded), so without this the run forgets its own lit gate the moment it crosses.
            self._portal_lit = True
            self._nether_ticks += 1
            if not self._nether_entered:
                self._nether_entered = True
                self._nether_travel = 0.0
            if crossed and gs.pos is not None:
                # Every crossing the run watches over is its own: after the bot comes home and
                # goes back down, the next trip's exit cell is the one this line records.
                self._nether_arrival = (math.floor(gs.pos[0]), math.floor(gs.pos[1]),
                                        math.floor(gs.pos[2]))
                # A crossing made once the rod haul is already stowed is a pearl trip, and the cap
                # on those (`PEARL_WAVE_MAX_TRIPS`) is what hands the pearl hunt back to the
                # Overworld roam. Counted on the crossing itself, not on arrival or exit, so one
                # trip is one count however long the bot roams down there. A powder top-up is not
                # one: the bank is empty there and the trip is a blaze hunt, so charging it against
                # the pearl cap would close the waves before the pearls were ever hunted.
                if self._powder_stowed and not self._powder_exhausted:
                    self._pearl_wave_trips += 1
            elif gs.pos is not None and self._nether_last_pos is not None:
                # Ground covered since the crossing, which is the only thing a search budget can
                # honestly be spent on. `nether_ticks` counted decisions, and a decision is not
                # search: live, run70, nineteen of the twenty-four ticks that ended the hunt were
                # `body owner: hostile_reflex` - the bot stood at 108 m from its own portal and
                # was shot at, and the search had not begun.
                self._nether_travel += math.dist((gs.pos[0], gs.pos[2]),
                                                 self._nether_last_pos)
            if gs.pos is not None:
                self._nether_last_pos = (gs.pos[0], gs.pos[2])
        else:
            self._nether_ticks = 0
            self._nether_last_pos = None
            # Reset on the way home as well as on arrival. Left alone, the next trip would start
            # with the last trip's ground already counted and end its search before it began.
            self._nether_travel = 0.0
            # Same for the cages already written off: a new trip searches a new stretch of the
            # world, and the fortress the last one stood in is not this one's target.
            self._nether_landmarks = []
            # The trail and the dead ends are the same trip's geography. Coming back down, the bot
            # walks a new stretch of the world; keeping the last trip's cells would aim the retreat
            # at ground it has not stood on this time.
            self._dead_ends = []
            self._trail = []
            self._still_cell = None
            self._still_ticks = 0
            self._still_refusals = 0
            # A stalled march is a fact about one trip's terrain; a new trip starts at the gate
            # with a new neighbourhood, so the turn budget is not spent by the last one. Only the
            # crossing clears it - an Overworld tick must keep its own count, or the roam there
            # would turn a quadrant per tick and never hold a bearing.
            if "nether" in (previous or ""):
                self._explore_stalls = 0

    def _note_explore(self, action, ok: bool, text: str | None) -> None:
        """Count marches that brought the body nowhere, and clear the count when one moves.

        `explore_frontier` leaves the bot standing when the pathfinder finds no route at all
        (`[EXPLORATION_ROUTE_STOPPED] ... no path or usable partial route found`), so the next tick
        asked for the same heading and hit the same wall: live, run164 it159-161 stood at
        (132, 41, 0) and marched east into the same lava sea three times. `nether_travel` never
        moved a block there, so no metre budget could end the loop.

        Only a *route* failure counts. `[EXPLORATION_INCOMPLETE]` did move the body - it just ran
        out of chunk columns - and treating it as a stall would turn away from ground that worked.
        The count is reset by the first march that moves (success or partial).
        """
        if getattr(action, "tool", None) != "explore_frontier":
            return
        stalls = getattr(self, "_explore_stalls", 0)
        if ok:
            self._explore_stalls = 0
            return
        stopped = text or ""
        if ("EXPLORATION_ROUTE_STOPPED" in stopped or "EXPLORATION_NO_FORWARD_PROGRESS" in stopped
                or "EXPLORATION_FAILED" in stopped):
            self._explore_stalls = stalls + 1

    def _note_dead_end(self, after, action, ok: bool, text: str | None) -> None:
        """Write down the cell a walk was refused from, and how long the body has stood on it.

        Three things come out of one observation, all read off the same cell:

        * the **trail** - a breadcrumb line of the ground the body walked this trip, one waypoint
          every `TRAIL_STEP` blocks, oldest first. Ground the bot stood on is ground the pathfinder
          can path to, so the trail is the way out of a pocket and the way back to the gate
          (`_retreat_heading`).
        * the **dead ends** - the cells a route was refused from. A march aimed back into one of
          them is the same refusal next tick, so the retreat skips them.
        * the **standstill** - decisions on one cell with no movement. run260 answered 250 route
          refusals from (147,33,-1) over 188 ticks; nothing in the loop could call that finished.

        A march that moved is not a dead end at the cell it started from, and a cell the body
        leaves starts the count over: the pocket is the ground under the feet, not the ground the
        tick began on (see `_note_boxed` for the same post-action reading).
        """
        if after.pos is None:
            return
        cell = _cell(after.pos)
        if self._still_cell == cell:
            self._still_ticks += 1
        else:
            self._still_cell = cell
            self._still_ticks = 1
            self._still_refusals = 0
        if not ok:
            self._still_refusals += 1

        if not self._trail or math.dist(self._trail[-1], cell) >= TRAIL_STEP:
            self._trail.append(cell)
            if len(self._trail) > TRAIL_MEMORY:
                self._trail.pop(0)

        stopped = text or ""
        if ("EXPLORATION_ROUTE_STOPPED" in stopped or "repeated_movement_failure" in stopped
                or shut_in(stopped, after.pos)):
            if cell not in self._dead_ends:
                self._dead_ends.append(cell)
                if len(self._dead_ends) > DEAD_END_MEMORY:
                    # The oldest write-off is the one the bot has since walked away from.
                    self._dead_ends.pop(0)

    def _note_landmark(self, action, delta: dict, after) -> None:
        """Write off a fortress landmark the search reached and found no blaze at.

        `explore` in the Nether navigates to the nearest spawner or brick. A real blaze fortress
        answers with a blaze in reach, so `hunt_blaze` - not `explore` - takes the tick; a lone
        magma-cube cage or a bastion scrap does not, yet it stays the nearest `_fortress_hit`, so
        the search navigates straight back to it the moment the frontier march steps off it.
        Writing it off only on a 0-metre step was not enough: once the underfoot rule marched the
        body away, every return walk *did* move (live, run105: the cage at (94,39,86) re-acquired
        from 56-113 m out, the bot ping-ponging 94<->150<->207 every other tick). So a landmark the
        body has *reached* - arrived within `FORTRESS_MIN_M`, whether it walked there or was already
        standing on it (run104 it155-266, 112 ticks on that same cage) - is searched and written
        off, and `_fortress_hit` skips it for the rest of the trip.
        """
        if action.label != "explore" or action.tool != "navigate":
            return
        cell = (action.args.get("x"), action.args.get("y"), action.args.get("z"))
        if None in cell or cell in self._nether_landmarks:
            return
        reached = after.pos is not None and math.dist(after.pos, cell) < FORTRESS_MIN_M
        if reached or (delta.get("pos_delta") or 0.0) < 1.0:
            self._nether_landmarks.append(cell)

    async def _adopt_portal_base(self, gs) -> None:
        """Re-anchor the home base on a lit portal a previous run left standing, once.

        `base` is per-run state, so a restart loses it - but the portal is a real block, and its
        opening corner inverts `actions._portal_site`. Adopting it puts the frame plane back on
        the standing obsidian so `_base_steps_ready` and `go_home` walk the bot back, instead of
        `establish_base` raising a second portal (impossible anyway once the flint and steel is
        crafted and the obsidian is spent). A fresh run finds no lit portal, so the base pick is
        unchanged; the scan only runs while the base is still unset and moves with the bot.

        The gear gate was the wrong question. The diamond kit is what *lights* a gate; it is not
        what recognises one, and a bot that died in the Nether came back without it - so it could
        never re-adopt the gate and chest it had already built, and `establish_base` raised a
        fresh base instead, frame and all, with the ten obsidian gone in the same death (live,
        run43: the lit gate and the chest stood at `(226,63,222)` and the run re-based on open
        ground). What the gate has to ask is whether this run could have built a gate at all: a
        flint and steel, or the diamond pickaxe obsidian is mined with. The full kit - shield in
        the off-hand included - is the departure chain's question, not this one, and reading it
        here cost run125 its base: the whole diamond set worn, no shield, no flint and steel, six
        lit portal blocks twelve metres away, and 600 ticks with no anchor to go home to.
        """
        if self.base is not None or gs.pos is None or not _overworld(gs):
            return
        # The corner inversion is an Overworld frame plane: a run that starts in the Nether, at the
        # gate a previous trip left open, must not read that gate as its base, or `go_home` walks to
        # a coordinate in a dimension where the bed and the chest are not.
        # What this run could have *built a gate with*, not the whole Nether kit. `_gear_ready` is
        # the departure chain's test and it demands the shield in the off-hand; run125 wore the
        # full diamond set but carried no shield and no flint and steel, so the gate stayed shut,
        # `base` was never adopted, and the bot spent 600 ticks beside its own lit portal with
        # `go_home`, `enter_portal` and the chest relief all off the offer. Obsidian comes out of
        # the ground with a diamond pickaxe, so that is the capability adoption asks for.
        if not (_has(gs.inventory, "flint_and_steel")
                or _pick_tier(gs.inventory, gs.tools) >= DIAMOND_PICK_TIER):
            return
        px, _, pz = gs.pos
        at = self._portal_base_scanned
        if at is not None and abs(at[0] - px) + abs(at[1] - pz) < 8.0:
            return
        try:
            corner = await perception.scan_portal_corner(self.mcp)
        except Exception:
            return
        if corner is None:
            # A scan that found nothing must not burn the position. The throttle above is
            # measured from the cell the bot stood on when it last looked, so recording a *failed*
            # look locks out every look from the eight cells around it - and the one cell that has
            # to see the gate is the one the bot walks to after `_settle_home_anchor` drops its
            # guess. Live, run59: the run started with no base and no chest, so `_walk_home_to_memory`
            # named the remembered chest's cell, the bot walked there, the guess was retired, and
            # `_adopt_portal_base` then declined to look again - the throttle remembered the cell
            # from the failed scan at spawn, four metres away. So the lit gate and the chest at
            # `(226,63,222)` were never re-adopted, and `establish_base` raised a second base
            # `(229,62,226)`, eight metres from the run's own burning portal.
            #
            # Recorded on success only, which is also when the throttle earns its keep: a base that
            # was adopted is set, and line 593 short-circuits the whole method. What the throttle
            # still prevents is a second look while the bot stands on a cell it has already read,
            # and a scan that finds nothing costs 2 ms.
            return
        self._portal_base_scanned = (px, pz)
        self.base = (corner[0] - 2, corner[1] - 1, corner[2])
        self._base_adopted = True

    async def _scan_portal_opening(self, gs) -> None:
        """Read the portal opening while a frame build is pending, so a stray block is dug.

        The base scan (`flat_build_site`) only proves clearance for a site *it* chose; a base the
        loop adopted from a standing bed, or one taken from the `base_target` fallback, never got
        that check. A block left in the opening above the support layer would be built around and
        `activate_portal` would answer `[PORTAL_NO_FRAME]` forever. One cheap `view_blocks cells`
        read of the six opening cells fills `gs.portal_blocked` for `clear_portal`. Gated on the
        flint and steel being carried and the portal unlit, which is exactly the build window.
        """
        if self.base is None or gs.pos is None or "flint_and_steel" not in gs.inventory:
            return
        if gs.resource_nearest("nether_portal") is not None:
            return
        try:
            names = perception.parse_cells(
                await perception.scan_frame_volume(self.mcp, self.base))
        except Exception:
            return
        # Every cell of the frame plane, for `clear_frame`: a border cell the build refused needs
        # its block name to be dug with the explicit `collect_block` (`_note_frame_cells`).
        self._frame_names = names
        if any(name == perception.PORTAL_BLOCK for name in names.values()):
            # A base re-adopted from a standing portal (`_adopt_portal_base`): the opening already
            # holds the lit portal's own blocks, which are not a stray block to dig.
            self._portal_blocked = []
            return
        self._portal_blocked = [cell for cell in perception.portal_interior(self.base)
                                if not _clear(names.get(cell))]

    async def _scan_base_terrain(self, gs) -> None:
        """List the blocks piled above ground level around the base, for `flatten_home_base`.

        The same read plans the gate bed's pad (`bed_pad_plan`, `prepare_bed_pad`) into
        `gs.bed_pad`: one box of the footprint answers both, so building the bed's ground costs
        no extra look.

        The survival reflex stacks scaffold during fights and a buried-and-raised base leaves stray
        terrain; neither is ever cleared, so the home ground turns lumpy and sometimes hides a
        tunnel mouth. Once the gate is lit and the bot is home by day, one `view_blocks box` read of
        the footprint names every cell above the floor `by` that holds a removable block
        (`FLATTEN_BLOCKS`). Furniture, the obsidian frame and the lit portal are not in the whitelist
        and are never listed, and the floor itself (`by`) is never dug, so nothing the base stands on
        is undercut. Gated tight so it reads nothing while the base is still being built or the bot is
        away; the empty list then drops the step out of the offer.
        """
        if (self.base is None or gs.pos is None or gs.phase != "day"
                or not _at_base(gs)
                or gs.resource_nearest(perception.PORTAL_BLOCK) is None):
            self._raised = []
            gs.bed_pad = []
            return
        bx, by, bz = self.base
        try:
            grid = perception.parse_box(await perception.scan_base_box(self.mcp, self.base))
        except Exception:
            self._raised = []
            gs.bed_pad = []
            return
        raised = [cell for cell, name in grid.items()
                  if by < cell[1] <= by + FLATTEN_UP
                  and max(abs(cell[0] - bx), abs(cell[2] - bz)) <= FLATTEN_RADIUS
                  and name in FLATTEN_BLOCKS]
        # Lowest-tower-first and nearest-first: a scaffold column comes off cleanly from the top of
        # the batch down, and the cells right at the bot's feet go before the far corners, so each
        # capped batch is the most useful one.
        fx, _fy, fz = gs.pos
        raised.sort(key=lambda c: (-c[1], (c[0] - fx) ** 2 + (c[2] - fz) ** 2))
        self._raised = raised
        # The same grid answers the bed's ground: `flatten_home_base` can only take blocks away,
        # so a bed that fails on a hole beside the frame stays unfixed however often the ground is
        # dug. `bed_pad_plan` reads the bed's row and names the digs and the fills.
        gs.bed_pad = bed_pad_plan(self.base, grid)

    def _adopt_homebase(self, gs) -> None:
        """Re-adopt a home base and chest a previous run left standing in the world.

        `base` and `chest_pos` are per-run state, so a restart loses them - but the bed and the
        chest are real blocks. When the bot stands at a placed bed whose ground can carry the
        frame (`_scan_bed_site` proved it, `targets.bed_frame_site`), that bed's ground cell becomes
        the base again, and a chest a few blocks away is remembered with it, so the home-base steps
        (sleep, stow) keep working at the old base instead of building a second one. A bed whose
        site fails the check -- laid underground or on a slope -- is left alone, so the run anchors
        a base the frame can actually stand on instead.
        """
        if self.base is None and self._bed_base is not None:
            self.base = self._bed_base
        if self.base is not None:
            # Every chest the network owns sits within reach of the base it belongs to -- the main
            # one at `(bx, by+1, bz+1)` and each overflow in `STORAGE_SITES` fall inside
            # `ADOPT_CHEST_RADIUS`, and adoption below only ever takes a chest that close. A cell
            # that does not is a leftover of a base this run has moved off: `_walk_home_to_memory`
            # seeds `chest_pos` from the server's cross-run memory while the run has no base, and
            # when that remembered home proves unreachable (`_settle_home_anchor` gives it up) and
            # `establish_base` raises a fresh base elsewhere, the inherited chest is stranded. Kept,
            # it makes `_chest_ready` true at the new base, so `place_chest`/`craft_chest` is never
            # offered there and `stow_surplus` walks the pack back to a phantom cell -- run100
            # it67-88 chased a stale (265,72,207) 322 blocks from its (-57,70,44) base until a
            # deposit finally met `[CONTAINER_NOT_PRESENT]` there. Drop the stranded cells so the
            # new base builds and works its own.
            bx, by, bz = self.base
            network = ([tuple(self.chest_pos)] if self.chest_pos is not None else []) \
                + [tuple(c) for c in self._extra_chests]
            for cx, cy, cz in network:
                if (abs(cx - bx) > ADOPT_CHEST_RADIUS or abs(cz - bz) > ADOPT_CHEST_RADIUS
                        or abs(cy - (by + 1)) > ADOPT_CHEST_RADIUS):
                    self._forget_chest_cell((cx, cy, cz))
        if self.chest_pos is None and self.base is not None:
            bx, by, bz = self.base
            for hit in gs.resources.get("chest", []):
                if (abs(hit.x - bx) <= ADOPT_CHEST_RADIUS
                        and abs(hit.z - bz) <= ADOPT_CHEST_RADIUS
                        and abs(hit.y - (by + 1)) <= ADOPT_CHEST_RADIUS):
                    self.chest_pos = hit.pos
                    # A chest adopted at the base after the stock read already ran (the bot
                    # spawned on its base) joins the network too late for this tick's read. Clear
                    # the throttle so the next `_note_stocked_chest` re-reads the now-owned cell
                    # and `_adopt_powder_stow` can latch from a chest the bot never walked up to.
                    self._stock_read = None
                    break
        elif self.chest_pos is not None and self.base is not None:
            # The restart's network: the chest scan sees every chest near the base, not the main
            # one only. A network chest left standing would otherwise go blind -- its provisions
            # stay in the server's database but behind a cell the loop no longer owns, and the
            # filtered stock read stops seeing what it owned yesterday.
            bx, by, bz = self.base
            for hit in gs.resources.get("chest", []):
                if (abs(hit.x - bx) <= ADOPT_CHEST_RADIUS
                        and abs(hit.z - bz) <= ADOPT_CHEST_RADIUS
                        and abs(hit.y - (by + 1)) <= ADOPT_CHEST_RADIUS
                        and hit.pos != self.chest_pos and hit.pos not in self._extra_chests):
                    self._extra_chests.append(hit.pos)
                    self._stock_read = None
        if self.smoker_pos is None and self.base is not None:
            bx, by, bz = self.base
            for hit in gs.resources.get("smoker", []):
                if (abs(hit.x - bx) <= ADOPT_CHEST_RADIUS
                        and abs(hit.z - bz) <= ADOPT_CHEST_RADIUS
                        and abs(hit.y - (by + 1)) <= ADOPT_CHEST_RADIUS):
                    self.smoker_pos = hit.pos
                    break
        if self.furnace_pos is None and self.base is not None and not self._furnace_blocked:
            bx, by, bz = self.base
            for hit in gs.resources.get("furnace", []):
                if (abs(hit.x - bx) <= ADOPT_CHEST_RADIUS
                        and abs(hit.z - bz) <= ADOPT_CHEST_RADIUS
                        and abs(hit.y - (by + 1)) <= ADOPT_CHEST_RADIUS):
                    self.furnace_pos = hit.pos
                    break
        self._adopt_bed(gs)

    def _adopt_bed(self, gs) -> None:
        """Adopt the gate bed the world already has, and forget one that is no longer there.

        `bed_pos` is per-run like `base`, so a restart loses it; the bed is a real block, and the
        first tick that walks back into the base's chunks names it again -- which is what lets
        `sleep` and the completion gate work without laying a second bed. The other direction
        matters as much: a remembered cell whose bed was taken up or broken would keep
        `_bed_at_base` true over empty ground and close `tech_tree_complete` on a respawn point
        that does not exist. Forgetting is only safe when the scan actually ran *at* the base: an
        empty resource list is no information, and a bot 280 m off base cannot see its own bed
        either (live, run121 it80: `craft_bed` fired at (228,72,-336) for a bed three cells from
        the anchor). A bed inside the box but within `BED_PORTAL_CLEARANCE` of the lit gate is not
        the gate bed, so it is not remembered as one.
        """
        if self.base is None:
            return
        bx, by, bz = self.base
        portal = gs.resources.get("nether_portal") or []
        hits = [h for h in gs.resources.get("white_bed", [])
                if abs(h.x - bx) <= ADOPT_CHEST_RADIUS and abs(h.z - bz) <= ADOPT_CHEST_RADIUS
                and abs(h.y - (by + 1)) <= ADOPT_CHEST_RADIUS
                and _gate_gap(h.pos, portal) >= BED_PORTAL_CLEARANCE]
        if hits:
            self.bed_pos = min(hits, key=lambda h: h.distance).pos
            return
        if self.bed_pos is not None and gs.resources and _at_base(gs):
            self.bed_pos = None

    async def _perceive(self, state: AgentState) -> dict:
        gs = await self._observe()
        return {"iteration": 0, "before": gs, "done": False, "note": "", "escalated": False,
                "deferred": False}

    async def _decide(self, state: AgentState) -> dict:
        gs = state["before"]
        decision = self.brain.decide(gs.narrative(), candidates(gs), gs)
        if not decision.deferred and decision.action_label in TARGET_LABELS:
            # M4 parameter layer: turn "where?" into a Laya choice over grounded candidates.
            targets = ground_targets(gs)
            if targets:
                target, meta = self.brain.choose_target(gs.narrative(), targets)
                decision.target = target
                decision.target_meta = meta
        return {"decision": decision, "escalated": False, "deferred": False,
                "observer_forced": None}

    async def _guard(self, state: AgentState) -> dict:
        gs = state["before"]
        decision = state["decision"]
        # `_blocked_label is not None` matters: a deferral carries `action_label = None`, and
        # `None == None` would otherwise inject an unblock step instead of letting the
        # server-side survival policy own that tick.
        if self._blocked_label is not None and self._blocked_label == decision.action_label:
            if self._unblock_done:
                # The surroundings were changed for this label (`make_room`, then `explore`);
                # let the label itself run now, otherwise the guard intercepts it on every tick
                # and it can never succeed. It only clears in `_note_block` if it succeeds; a
                # fresh failure takes the next rung of the ladder (pocket -> explore).
                self._unblock_done = False
            elif self._blocked_kind == "inventory":
                # The pack was full. Make room (deposit at the base chest, else drop the
                # surplus) and let the blocked label run again next tick: unlike a terrain
                # fix, this step removes the cause itself, so the label must not stay blocked.
                action = inventory_relief(gs, allow_stow=not self._stow_blocked)
                if action is not None:
                    self._blocked_label = None
                    self._unblock_attempts = 0
                    self.log.append({"stage": "policy", "reason": "unblock_inventory",
                                     "blocked": decision.action_label, "via": action.label})
                    return {"action": action, "note": f"unblock -> {action.label}"}
            else:
                # The same label failed because the surroundings blocked it. Clear a pocket
                # (or, on a second try, move to open ground) first, then let the label retry.
                action = unblock_action(gs, self._unblock_attempts)
                if action is not None:
                    self._unblock_attempts += 1
                    self._unblock_done = True
                    self.log.append({"stage": "policy", "reason": "unblock_surroundings",
                                     "blocked": decision.action_label, "via": action.label})
                    return {"action": action, "note": f"unblock -> {action.label}"}
        action = resolve(decision.action_label, gs, decision.target)
        if action is not None:
            # The label builds and would run - but if a stall guard has had to take it off the
            # offer this run again and again (`STALL_ESCALATE_REPEATS`), running it once more only
            # re-enters the loop the withholding keeps pacing rather than solving. Ask System 2 for
            # a way out instead. Its pick is used only when it resolves to a *different* label, so
            # the worst case is the very action the loop would have run anyway. There is no per-run
            # escalation budget: a run that keeps tripping the same loop is escalated every time it
            # trips, and the plan ledger below runs the remaining steps of an already-paid plan
            # before a new model call is spent.
            if (not decision.deferred
                    and self._stall_dropped.get(decision.action_label, 0) >= STALL_ESCALATE_REPEATS):
                # The clear case needs no model: a pinned pack refuses every gather, and shedding
                # it is the universal unblock. Live, run217 it311-599: 36/36 slots and one loaded
                # arrow let `collect_drops` refuse `[INVENTORY_FULL]` 282 times. Shedding first here
                # settles the obvious impasse deterministically and leaves the model for the
                # genuinely ambiguous ones.
                relief = self._preselect_fix(gs, decision.action_label)
                if relief is not None:
                    self.log.append({"stage": "policy", "reason": "stall_preselect",
                                     "stuck": decision.action_label, "via": relief.label})
                    return {"action": relief, "note": f"stall preselect -> {relief.label}"}
                # A plan System 2 already paid for beats a second 34k-token call: run its next step
                # before spending another escalation on the same impasse.
                iteration = state.get("iteration", 0)
                led = self._ledger_action(gs, frozenset({decision.action_label}) | set(gs.stuck_labels),
                                         iteration)
                if led is not None:
                    self.log.append({"stage": "policy", "reason": "plan_ledger",
                                     "iteration": iteration, "stuck": decision.action_label,
                                     "via": led.label, "remaining": self._plan_steps})
                    return {"action": led, "note": f"plan step -> {led.label}"}
                self._stall_escalations += 1
                alt, chosen, _ = self._escalate(
                    gs, "stall_loop", decision.action_label, iteration,
                    exclude=frozenset({decision.action_label}) | set(gs.stuck_labels))
                if alt is not None and chosen != decision.action_label:
                    return {"action": alt, "escalated": True, "note": f"stall -> {chosen}"}
            # A pass-time label never fills `_stall_dropped`, so the stall path above can never catch
            # a run that waits forever on a deadlock - the run265 shape: a built portal a blank plane
            # read left unlightable, `candidates` down to `wait`, 180 ticks at the dark gate with
            # nothing ever reaching the model. When a pass-time label has changed nothing for
            # `IDLE_ESCALATE_REPEATS` ticks running (`_track_idle` counts the streak in
            # `_idle_wait_reps`), ask System 2 for a way out: once per window (the counter re-arms),
            # the ledger first like the stall path, and never the label itself off the offer, so a
            # model that finds nothing better simply leaves the run waiting.
            if (not decision.deferred
                    and decision.action_label in PASS_TIME_LABELS
                    and self._idle_wait_reps.get(decision.action_label, 0) >= IDLE_ESCALATE_REPEATS):
                self._idle_wait_reps = {}
                iteration = state.get("iteration", 0)
                led = self._ledger_action(
                    gs, frozenset({decision.action_label}) | set(gs.stuck_labels), iteration)
                if led is not None:
                    self.log.append({"stage": "policy", "reason": "plan_ledger",
                                     "iteration": iteration, "stuck": decision.action_label,
                                     "via": led.label, "remaining": self._plan_steps})
                    return {"action": led, "note": f"plan step -> {led.label}"}
                self._stall_escalations += 1
                alt, chosen, _ = self._escalate(
                    gs, "idle_stall", decision.action_label, iteration,
                    exclude=frozenset({decision.action_label}) | set(gs.stuck_labels))
                if alt is not None and chosen != decision.action_label:
                    return {"action": alt, "escalated": True, "note": f"idle stall -> {chosen}"}
            # Observer `better` override (opt-in, `--use-observer-better`): on its last disagree the
            # observer named one candidate it would rather have run. Take it this tick, but only when
            # it resolves to a *different* action than the one Laya just built, and never the same
            # alternative past `OBSERVER_BETTER_REPEATS` ticks running - the worst case is Laya's own
            # action. Placed after the deterministic unblock and stall paths so it never pre-empts
            # them.
            if self.settings.loop.use_observer_better and not decision.deferred:
                forced = self._observer_override(gs, decision.action_label,
                                                 state.get("iteration", 0))
                if forced is not None:
                    return forced
            return {"action": action}
        if decision.deferred:
            # In danger or nothing valid: the server-side survival policy owns this tick.
            return {"action": None, "deferred": True, "note": decision.note}
        iteration = state.get("iteration", 0)
        led = self._ledger_action(gs, frozenset({decision.action_label}), iteration)
        if led is not None:
            self.log.append({"stage": "policy", "reason": "plan_ledger",
                             "iteration": iteration, "stuck": decision.action_label,
                             "via": led.label, "remaining": self._plan_steps})
            return {"action": led, "note": f"plan step -> {led.label}"}
        alt, chosen, _ = self._escalate(
            gs, "unresolved_label", decision.action_label, iteration)
        if alt is not None:
            return {"action": alt, "escalated": True, "note": f"escalated -> {chosen}"}
        return {"action": resolve(FALLBACK_LABEL, gs), "escalated": True,
                "note": f"fallback -> {FALLBACK_LABEL}"}

    def _preselect_fix(self, gs, unresolved_label: str | None) -> Any:
        """A deterministic unblock for the stall cases that need no model, else None.

        Only the pinned-pack case is clear enough to settle here: a full pack refuses every gather,
        so `inventory_relief` (deposit, grow the chest network, or drop junk) is the unblock whatever
        the stuck label was. The relief must resolve to a *different* label - a stuck `drop_junk`
        cannot be its own relief - and the whole thing stays off the System-2 budget. Every other
        impasse (a drop out of reach, a mob that will not come) is left to the escalation, which now
        reads the computed reason in `failure.diagnostics` and need not guess.
        """
        if gs.slots_used is None or gs.slots_used < INVENTORY_SLOTS:
            return None
        relief = inventory_relief(gs)
        if relief is not None and relief.label != unresolved_label:
            return relief
        return None

    def _observer_override(self, gs, laya_label: str | None, iteration: int = 0):
        """Consume the observer's pending `better` verdict as this tick's action, or None.

        The in-process observer judges each executed tick in `_verify`; a disagree that named a
        single candidate different from Laya's choice is stashed in `_pending_better`. Here that
        label is taken for the next tick - one-shot (cleared on read; a fresh verdict sets the
        next) - but only when it still resolves and is not the very label Laya chose, and never the
        same alternative past `OBSERVER_BETTER_REPEATS` ticks running (the cooldown that keeps a
        wrong verdict from pinning the run into a new loop).

        In the late phases (`OBSERVER_PRIMARY_PHASES`) the cooldown is lifted: there the observer is
        the primary selector, because Laya's head never trained on those iterations and the observer
        did. The pick is always a legal candidate that still resolves, so lifting the cooldown can
        only ever force a legal move - and it is these forced-and-progressed ticks that Strang C
        trains the head on. The forced action is marked in the decision record (`observer_forced`)
        so the report can tell it from a Laya choice, and a `policy` line names it in the log beside
        the stall and unblock overrides, with the phase and whether it was the primary selector.
        """
        better = self._pending_better
        self._pending_better = None
        if not better or better == laya_label:
            return None
        primary = perception.phase_brief(gs)[0] in OBSERVER_PRIMARY_PHASES
        if (not primary and self._better_forced_label == better
                and self._better_forced_n >= OBSERVER_BETTER_REPEATS):
            return None
        built = resolve(better, gs)
        if built is None:
            return None
        if self._better_forced_label == better:
            self._better_forced_n += 1
        else:
            self._better_forced_label, self._better_forced_n = better, 1
        self.log.append({"stage": "policy", "reason": "observer_better",
                         "iteration": iteration, "laya": laya_label, "via": better,
                         "phase": perception.phase_brief(gs)[0], "primary": primary})
        return {"action": built, "observer_forced": better,
                "note": f"observer better -> {better}"}

    async def _run_observer(self, record: dict) -> None:
        """Feed one executed tick to the in-process observer and stage any `better` override.

        Off (`observer is None`, the default) this is a no-op. The observer's LLM call is blocking,
        so it runs in a worker thread to keep the loop's event loop free. A disagreement becomes a
        pending override only when its `better` is one of this tick's candidates and differs from
        Laya's label (the same guard the teacher's --from-observer path uses).

        A staged `better` is then kept alive across intervening ticks for as long as it is still on
        the menu: the verdict lands from the worker thread several ticks late (avg ~8s, up to
        minutes), and the slot is one-shot, so a single gap tick that did not re-propose the label
        used to wipe it before `_decide` could consume it - live, run261: `craft_flint_and_steel`
        was wanted on 18 ticks and forced on none, because it was only intermittently offered and
        every gap tick cleared the slot. What still ends an override at once: an agree (no quarrel
        left), a defer (a danger tick the survival policy owns), or the label leaving the candidates.
        The repeat cap (`OBSERVER_BETTER_REPEATS`) bounds how often it is actually run, and a forced
        alternative that just made progress clears its cooldown, so the cap never cuts off an
        override that is actually breaking the loop.
        """
        if self.observer is None:
            return
        out = await asyncio.to_thread(self.observer.ingest, record)
        verdict = out.get("verdict") if isinstance(out, dict) else None
        better = verdict.get("better") if isinstance(verdict, dict) else None
        agree = verdict.get("agree") if isinstance(verdict, dict) else None
        candidates_n = record.get("candidates") or []
        laya_label = record.get("label")
        # Only an *action* tick stages an override: a defer is a danger tick the survival policy
        # owns, so its disagreement clears any pending `better` rather than forcing an action into
        # the danger. The same resolvable/different guard the teacher's --from-observer path uses.
        if (record.get("stage") == "action" and agree is False and isinstance(better, str)
                and better in candidates_n and better != laya_label):
            self._pending_better = better
        elif (record.get("stage") == "action" and agree is not True
              and self._pending_better is not None and self._pending_better in candidates_n):
            # Keep the one-shot slot alive across a gap tick while the label is still offered (see
            # the docstring): the lagging verdict would otherwise be wiped before it could be run.
            pass
        else:
            self._pending_better = None
        # Instrument the contradictions the gate cannot act on: a disagree whose `better` the
        # planner never offered this tick (`not in candidates`). This is the run281 pattern - 16 of
        # 24 observer disagreements named a label the phase did not propose, so only one became an
        # override. It is not a move we can force (an unoffered label is illegal, and forcing it
        # blind is exactly what Strang B refuses), but it marks a gap in the candidate set for that
        # phase - better widened there than the gate opened. Logged, not staged; the pending slot
        # above is untouched.
        if (record.get("stage") == "action" and agree is False and isinstance(better, str)
                and better != laya_label and better not in candidates_n):
            state = record.get("state")
            phase = perception.phase_brief(state)[0] if isinstance(state, dict) and state else None
            self.log.append({"stage": "policy", "reason": "observer_better_unoffered",
                             "iteration": record.get("iteration"), "phase": phase,
                             "laya": laya_label, "better": better, "candidates": candidates_n})
        if record.get("label") == self._better_forced_label and record.get("progressed"):
            self._better_forced_label, self._better_forced_n = None, 0

    def _plan_outcome(self) -> dict | None:
        """What the last System-2 plan actually did, appended to the next brief.

        A model that proposed a plan has no idea whether it worked, so without this it re-offers the
        step that already failed (run261 spent eight escalations on one impasse and resolved one).
        Read from the decision log the loop already keeps, so it costs no extra call.
        """
        last = self._last_plan
        if not last:
            return None
        steps = set(last["steps"])
        ran = [{"label": r.get("label"), "status": r.get("status"),
                "progressed": bool(r.get("progressed"))}
               for r in self.history
               if r.get("stage") == "action" and r.get("iteration", 0) > last["iteration"]
               and r.get("label") in steps][-4:]
        return {"iteration": last["iteration"], "goal": last["goal"], "steps": last["steps"],
                "ran": ran, "resolved": last["resolved"]}

    def _ledger_action(self, gs, exclude: frozenset, iteration: int) -> Any:
        """The next step of a System-2 plan that still stands, or None.

        Free: the model call was already paid for. A step is taken only when it still resolves to a
        real action - the same `resolve()` guard every other label passes - and is not a label the
        stall guards are already withholding. The plan dies with the phase it was made for, after
        `PLAN_LEDGER_TICKS`, or once every remaining step has been tried, so a plan from one impasse
        cannot steer a later one.
        """
        steps = self._plan_steps
        if not steps:
            return None
        if iteration - self._plan_iteration > PLAN_LEDGER_TICKS:
            self._plan_steps = []
            return None
        if perception.phase_brief(gs.as_state())[0] != self._plan_phase:
            self._plan_steps = []
            return None
        for i, label in enumerate(steps):
            if label in exclude:
                continue
            built = resolve(label, gs)
            if built is not None:
                self._plan_steps = steps[i + 1:]
                return built
        self._plan_steps = []
        return None

    def _escalate(self, gs, trigger: str, unresolved_label: str | None,
                  iteration: int, exclude: frozenset = frozenset()) -> tuple[Any, str | None, dict | None]:
        """Ask System 2 for a way out, run the first proposed step that resolves, record the call.

        Returns `(action, chosen_label, raw_plan)`: the concrete action to run (or None), the label
        it came from, and the model's raw reply. A compact `stage: escalation` line still goes to
        the decision log so the older readers and the report keep working; the full brief that was
        sent, the plan and whether it resolved go to the System-2 side-file, where the escalations
        are scored on their own (`mlaya.analysis`).

        `exclude` drops plan steps that are not a way out of *this* stall: the stall guard already
        withholds the looping label, so a plan that opens with it (live, run223 it310: System 2's
        own fix led with `collect_drops`, the very label the stall had dropped) would otherwise be
        taken as `chosen`, spend an escalation, and run the loop for another tick. Skipping those
        steps keeps the first *different* step the model offered.

        The steps after the chosen one are not discarded: they become the ledger the next stuck tick
        reads before spending another escalation (`_ledger_action`), and the plan is appended to the
        run's System-2 conversation, so the next call prefills only its own tail.
        """
        allowed = list(candidates(gs))
        trajectory = trajectory_digest(self.history)
        world = gs.as_state()
        still_offered = (unresolved_label in allowed) if unresolved_label else None
        failure = {"trigger": trigger, "label": unresolved_label, "still_offered": still_offered}
        if self._system2 is None:
            self._system2 = System2Dialogue(self.settings.llm, self.settings.api_key())
        plan = escalate_to_system2(
            self.settings.llm, self.settings.api_key(), world, failure, allowed,
            trajectory=trajectory, dialogue=self._system2, outcome=self._plan_outcome(),
        )
        steps = plan.get("plan") if isinstance(plan, dict) else None
        steps = steps if isinstance(steps, list) else []
        chosen: str | None = None
        action = None
        # The excluded labels (the looping label and the stuck set) are a *preference*, not a ban:
        # the first resolvable step that is a real way out wins, but if the model offered nothing
        # else that resolves, the loop still runs the echoed label as before - the worst case is
        # the very action it would have run anyway (`exclude` only spares the wasted detour).
        for label in steps:
            if label in exclude:
                continue
            built = resolve(label, gs)
            if built is not None:
                chosen, action = label, built
                break
        if action is None:
            for label in steps:
                built = resolve(label, gs)
                if built is not None:
                    chosen, action = label, built
                    break
        # What is left of the plan, in the order the model gave it, for the next stuck tick: the
        # steps after the one just run, not the ones the guards had to skip on the way to it.
        if chosen in steps:
            self._plan_steps = steps[steps.index(chosen) + 1:][:PLAN_LEDGER_MAX_STEPS]
        else:
            self._plan_steps = steps[:PLAN_LEDGER_MAX_STEPS]
        self._plan_iteration = iteration
        self._plan_phase = perception.phase_brief(world)[0]
        self._last_plan = {"iteration": iteration,
                           "goal": plan.get("goal") if isinstance(plan, dict) else None,
                           "steps": steps, "chosen": chosen, "resolved": chosen is not None}
        self.log.append({"stage": "escalation", "iteration": iteration, "trigger": trigger,
                         "label": unresolved_label, "plan": plan, "steps": steps,
                         "chosen": chosen})
        self.system2_log.append({
            "iteration": iteration,
            "trigger": trigger,
            "unresolved": unresolved_label,
            "still_offered": still_offered,
            "allowed": allowed,
            "trajectory": trajectory,
            "state": world,
            "plan": plan,
            "steps": steps,
            "chosen": chosen,
            "resolved": chosen is not None,
            "remaining": self._plan_steps,
            "telemetry": plan.get("telemetry") if isinstance(plan, dict) else None,
        })
        return action, chosen, plan

    async def _execute(self, state: AgentState) -> dict:
        action = state["action"]
        # A hostile hunt runs in the aggressive hunt stage; the base combat floor
        # would otherwise block the engagement ([HUNT_CAPABILITY_BLOCKED]). Restore
        # immediately afterwards: the zero floor would otherwise hold the body and
        # block navigation until the next policy change.
        #
        # `leave_nether` is the opposite case and gets the opposite stage: it is a `navigate`
        # the model issued to cross home with the haul done, and the base floor keeps the reflex
        # fighting whatever is in reach - at a blaze spawner that is an endless fight that holds
        # the body and never lets the walk start (run106: two held `leave_nether` ticks, 300 s
        # each, ended the run on `body_held` with twelve rods aboard). The flee stage raises the
        # pursuit floor past full health so the reflex evades instead of fighting and the walk
        # home runs. Restored to base the same way, the moment the crossing settles.
        hunting = is_hostile_hunt(action)
        fleeing = action.label == "leave_nether"
        if hunting:
            await survival.apply_hunt(self.mcp, f"open the hunt stage for {action.label}")
            self.log.append({"stage": "policy", "reason": "hunt_stage_on",
                             "label": action.label})
        elif fleeing:
            await survival.apply_flee(self.mcp, f"open the flee stage for {action.label}")
            self.log.append({"stage": "policy", "reason": "flee_stage_on",
                             "label": action.label})
        try:
            res = await self.mcp.call(action.tool, action.args, action.rationale)
        finally:
            if hunting or fleeing:
                await survival.restore_base(
                    self.mcp, f"restore the base stage after {action.label}")
        return {"result": res}

    async def _defer(self, state: AgentState) -> dict:
        decision = state["decision"]
        record = {
            "stage": "defer",
            "iteration": state.get("iteration", 0),
            "state": state["before"].as_state(),
            "narrative": state["before"].narrative(),
            "candidates": decision.candidates,
            "note": decision.note,
            "answers": _chosen(getattr(decision, "answers", {})),
        }
        self.log.append(record)
        self.history.append({"stage": "defer", "note": decision.note})
        # The in-process observer judges defers too, so its story has no gap at a danger tick (the
        # standalone sidecar ingests them the same way). A defer stages no override - the survival
        # policy owns a danger tick - so `_run_observer` only clears any pending `better` here.
        await self._run_observer(record)
        iteration = state.get("iteration", 0) + 1
        gs = state["before"]
        stop = self._stop_state(gs, iteration)
        if not stop["done"]:
            await asyncio.sleep(self.settings.mcp.poll_ms / 1000)
            gs = await self._observe()
            # A death in a defer tick (the reflex's fight lost) needs the policy back too.
            await self._rearm_policy(gs)
            self._note_defer(state["before"], gs)
            # A withheld label's window is paced in ticks, and this is one: no action ran, so the
            # countdown `_track_stuck` advances on the action path must advance here too, or the
            # deadlock the withhold paces out never ends (run305: 672 frozen `no valid action`).
            self._tick_stuck_cooldown()
            gs.defer_quiet = self._defer_quiet
        else:
            # The run is over: the last counters are worth the note even here. A defer tick is
            # the survival policy holding the body, so this is the only checkpoint a defer writes.
            await self._write_checkpoint(gs, f"run end at iteration {iteration}")
        return {"before": gs, "iteration": iteration, **stop}

    def _note_defer(self, before, after) -> None:
        """Count the defers in which the survival policy had nothing to do.

        A defer hands the tick to the server's reflexes; one that took no damage and in which
        no reflex reported acting (`SURVIVAL_EVENT_PREFIXES`) handed it to nobody. A hit or a
        reflex outcome starts the count over (see `brain.DEFER_QUIET_TICKS`).
        """
        hurt = (before.health is not None and after.health is not None
                and after.health < before.health)
        acted = survival_acted(after.events)
        self._defer_quiet = 0 if (hurt or acted) else self._defer_quiet + 1

    async def _hold_wait(self, action, ok: bool) -> None:
        """Let a successful `wait` pass real time before the next decision.

        `wait` is a navigate to the anchor the bot already stands on, so it settles at once and
        every tick of it was about a second: run86 lit its gate by day and burned ~300 of its 600
        iterations at the base before the night came. Holding `[loop] wait_hold_s` per tick makes
        a ten-minute day some twenty decisions. The server's reflexes guard the body meanwhile,
        as they do during any long action, and the hold ends on the next observation.
        """
        if action.label != "wait" or not ok:
            return
        hold = float(self.settings.loop.wait_hold_s or 0)
        if hold > 0:
            await asyncio.sleep(hold)

    def _refresh_after(self, gs) -> None:
        """Hand the facts learned after the observation to the state the next tick decides on.

        `_verify` observes first and then reads the result into the loop's own facts, but the
        observation already carried the old ones (`_inject`), and the next `decide` uses that very
        state. So every fact learned here acted one tick late: run87 sent each `surface_up` probe
        twice (`[NAVIGATION_HEIGHT_REQUIRED]` at it58 and it59, it64/65, it68/69) because the
        height the first refusal named only reached the state of the tick after the second, and a
        withheld label still owned the tick it was withheld on. Only plain copies here - `_inject`
        also counts ticks (`water_ticks`) and must run once per observation.
        """
        gs.surface = self.surface
        gs.surface_wet = frozenset(self._surface_wet)
        gs.surface_top = dict(self._surface_top)
        gs.frame_complete = self._frame_complete
        gs.portal_lit = self._portal_lit
        gs.powder_stowed = self._powder_stowed
        gs.end_portal_active = self._end_portal_active
        gs.slept_at_stronghold = getattr(self, "_slept_at_stronghold", False)
        gs.stronghold_estimated = self._stronghold_estimated
        gs.stronghold_frame = self._stronghold_frame
        gs.stronghold_entrance = getattr(self, "_stronghold_entrance", None)
        gs.powder_exhausted = self._powder_exhausted
        gs.frame_tunnel_tries = getattr(self, "_frame_tunnel_tries", 0)
        gs.pearl_wave_trips = self._pearl_wave_trips
        gs.powder_cells = tuple(self._powder_cells)
        gs.powder_bank = self._powder_bank
        gs.frame_eyes = self._frame_eyes
        gs.nether_landmarks = frozenset(self._nether_landmarks)
        gs.dead_end_cells = frozenset(getattr(self, "_dead_ends", ()))
        gs.walked_trail = tuple(getattr(self, "_trail", ()))
        gs.end_entered = self._end_entered
        gs.dragon_slain = self._dragon_slain
        gs.end_portal_cell = self._end_portal_cell
        gs.end_fountain_y = getattr(self, "_end_fountain_y", None)
        gs.nether_trip = "pearls" if _pearl_wave_trip(gs) else "rods"
        gs.stuck_labels = frozenset(self._stuck_off)
        gs.defer_quiet = self._defer_quiet
        # `_note_boxed` runs after this tick's observation (it needs the post-action cell), so
        # the pocket it just learned about would otherwise only reach the state of the tick
        # after. One tick is the whole difference between a tunnel and suffocating (run95).
        gs.boxed_in = self._boxed[1] >= BOXED_REPEATS
        gs.dig_out_try = self._dig_out_tries
        gs.air_cells = self._air_cells
        gs.progress = progress.progress_of(gs, self._durable)

    def _milestones(self, gs) -> progress.Progress:
        return gs.progress or progress.progress_of(gs, self._durable)

    def _checkpoint_key(self, gs) -> tuple:
        """The milestone set that defines the phase the run is in.

        A change here is a phase boundary: the gate lit, the bed laid, the frame finished, the
        powder banked, the bearing saved, the portal opened, a quarter of the frame filled. Those
        are the moments worth writing down, and a run crosses a handful of them.
        """
        p = self._milestones(gs)
        return (p.gate_lit, p.frame_complete, p.bed_at_base, p.powder_banked,
                p.stronghold_estimated, self._stronghold_frame is not None,
                p.end_portal_active, p.frame_eyes // 4,
                self._slept_at_stronghold, self._end_entered, self._dragon_slain)

    async def _write_checkpoint(self, gs, reason: str) -> None:
        """Save the counters no ledger can prove, so a restart can pick the run up.

        Pearl waves spent, barter rolls made, the cells the powder was stowed into: the server's
        own tables record actions, not decisions, and the loop is the only writer of these. The
        note is durable per bot and world, so a cold start reads it back in
        `progress.bootstrap_progress`.

        `note_save` is a foreground action, which is why this is called only at a phase boundary
        and never while a reflex is holding the body: a note per tick would be a call the loop
        cannot afford and would pin the bot in place. A failure is logged once and dropped -- a
        run that cannot write its own memory is not a run that should stop.
        """
        p = self._milestones(gs)
        payload = {
            "phase": perception.phase_persona(gs),
            "gate_lit": p.gate_lit,
            "frame_complete": p.frame_complete,
            "bed_at_base": p.bed_at_base,
            "powder_banked": p.powder_banked,
            "powder_bank": self._powder_bank,
            "powder_cells": [list(cell) for cell in self._powder_cells],
            "frame_eyes": self._frame_eyes,
            "end_portal_active": self._end_portal_active,
            "stronghold_estimated": self._stronghold_estimated,
            "stronghold_frame": list(self._stronghold_frame) if self._stronghold_frame else None,
            "stronghold_entrance": (list(self._stronghold_entrance)
                                    if self._stronghold_entrance else None),
            "pearl_wave_trips": self._pearl_wave_trips,
            "barter_attempts": self._barter_attempts,
            # Phase 5: the stronghold sleep that pins the respawn, the End crossing, the dragon's
            # death, and the portal cell to step into - the counters no server table proves, so a
            # restart in the Overworld entry window or in the End resumes without re-asking them.
            "slept_at_stronghold": self._slept_at_stronghold,
            "end_entered": self._end_entered,
            "dragon_slain": self._dragon_slain,
            "end_portal_cell": list(self._end_portal_cell) if self._end_portal_cell else None,
        }
        try:
            await self.mcp.call("note_save",
                                {"note": perception.CHECKPOINT_PREFIX + " " + json.dumps(payload),
                                 "context": reason},
                                "checkpoint the run's counters so a restart can resume the phase")
            self._checkpoint_written = self._checkpoint_key(gs)
        except Exception as exc:
            if not self._checkpoint_warned:
                self._checkpoint_warned = True
                self.log.append({"stage": "policy", "reason": "checkpoint_unwritten",
                                 "error": str(exc)[:160]})

    async def _maybe_checkpoint(self, gs, iteration: int) -> None:
        """Write the checkpoint when the phase changed.

        `getattr` rather than a direct read because a stub agent built with `Agent.__new__` has no
        `__init__`: `None` there means "nothing written yet", which is the same as a fresh run.
        """
        if self._checkpoint_key(gs) != getattr(self, "_checkpoint_written", None):
            await self._write_checkpoint(gs, f"phase transition at iteration {iteration}")

    def _note_hurt(self, before, after) -> None:
        """A hit while the loop works hands the next contact back to the survival policy."""
        if (before.health is not None and after.health is not None
                and after.health < before.health):
            self._defer_quiet = 0

    def _goal_reached(self, gs) -> bool:
        """Whether the run is finished: every phase, not the first one that closes.

        `tech_tree_complete` is the *first* phase and it closes one tick before the crossing it
        prepares: lit portal, gear worn, bed at the base, prep banked, food reserve met - and
        `enter_portal` sitting in the offer right behind it. Read as a goal on its own it ended
        every run exactly there, which is why the Nether only ever ran from a wrecked state: the
        goal had to be *broken* (a death, lost gear, a re-based home) to keep the loop going
        (live, run29: `{"iterations": 180, "stop": "goal"}` with the expedition never started, and
        runs 42-47 crossing only because run43's death had already undone the gate).

        So the phases are an AND, not an OR. The order of play is Overworld, then the Nether trip,
        then whatever comes after it; a run that stops on its first finished phase is not a
        playthrough. The asymmetry is deliberate and worth keeping: `nether_expedition_complete`
        reads a latch that only ever sets (`gs.powder_stowed`), while `tech_tree_complete` reads
        the live world and can go false again - a creepers' bed, a dropped tool. So the run may
        continue past the deposit until the home base is in order too, and it will stop on the
        first tick where both hold. The cost is that a run which never finds a fortress no longer
        stops early; it runs to the iteration limit and says `"stop": "limit"`, which is the
        honest report for an unfinished playthrough. The stronghold phase joins the AND the same
        way (docs/stronghold.md): its latch (`gs.end_portal_active`) only ever sets too. Phase 5,
        the dragon fight, is the last link: `end_complete` reads the kill-receipt latch
        (`gs.dragon_slain`), which also only ever sets, so the run stops on the first tick where
        every phase through the dragon's death holds.

        The dragon dies in the End, and the respawn pin is read there from the `_slept_at_stronghold`
        latch, never from a live bed scan. `_bed_at_stronghold` is deliberately out of this AND: it
        reads `gs.resources` for a bed beside the frame and has no remembered-cell fallback, so it is
        False the moment the bot is in the End (the Overworld bed is not loaded there) and with it in
        the AND the dragon-death goal could never close. `_bed_at_base` stays sound across the
        crossing only because it falls back to the remembered `gs.bed_pos`; the stronghold bed has no
        such latch, so the sleep latch carries the respawn proof in its place.
        """
        return (bool(self.settings.loop.stop_when_complete)
                and tech_tree_complete(gs) and nether_expedition_complete(gs)
                and stronghold_complete(gs)
                and getattr(self, "_slept_at_stronghold", False)
                and end_complete(gs))

    def _stop_state(self, gs, iteration: int) -> dict:
        """`done`/`stop` for the next state: the goal ends the run early, else the limit does -
        or a body the server's reflexes will not hand back (`BODY_HELD_STOP`, `BODY_BUSY_STOP`)."""
        goal = self._goal_reached(gs)
        limit = iteration >= self.settings.loop.max_iterations
        held = (self._held_ticks >= BODY_HELD_STOP
                or getattr(self, "_held_live", 0) >= BODY_HELD_LIVE_STOP)
        busy = getattr(self, "_body_busy", 0) >= BODY_BUSY_STOP
        # Nothing on the ladder moves the body and every walk is refused from the same cell: the
        # pocket is proven, and the remaining iterations would only add refusals to the report.
        dead_end = (getattr(self, "_still_ticks", 0) >= DEAD_END_STANDSTILL
                    and getattr(self, "_still_refusals", 0) >= DEAD_END_REFUSALS)
        return {"done": goal or limit or held or busy or dead_end,
                "stop": "goal" if goal else ("body_held" if held else
                                             ("body_busy" if busy else
                                              ("dead_end" if dead_end else
                                               ("limit" if limit else ""))))}

    def _note_held(self, res, before, after) -> None:
        """Count the foreground calls in a row that ran out of wait budget with the body held.

        A defer between them does not reset the count - it calls nothing and so learns nothing
        about the body - only an action whose result came back does.

        But a held tick that moved the fight forward is not run89's dead standoff (three hours
        against one zombie 1.6 m off, nothing changing): the reflex is winning the ground it holds.
        A hold that healed the bot, brought in a blaze rod, or thinned the pack is progress, so it
        breaks the streak rather than counting toward the stop - run106's holds ran HP 7->13->20
        and rods 10->12 while a blaze spawner was being cleared, yet `BODY_HELD_STOP` ended the run
        as though the body were simply stuck. The stuck action's own output counts too: a dig that
        put blocks in the pack, or a walk that carried the body `HELD_WALK_MIN_BLOCKS` of ground.
        Drift is not output - run206's held `collect_block` dragged the body six blocks a tick for
        three ticks and never added a netherrack, which the old 0.5-block eps read as a walk still
        running. Only a hold that moved none of these - the true deadlock - is counted.
        """
        if getattr(res, "status", None) != "held":
            self._held_ticks = 0
            self._held_live = 0
            return
        healed = (after.health or 0) > (before.health or 0)
        rods = after.inventory.get(BLAZE_ROD_ITEM, 0) > before.inventory.get(BLAZE_ROD_ITEM, 0)
        thinned = _hostile_count(after) < _hostile_count(before)
        # What the held action itself brought in. A dig that is working puts blocks in the pack; a
        # body the reflex shuffles along a rim it cannot cross brings nothing.
        yielded = any(count > before.inventory.get(item, 0)
                      for item, count in after.inventory.items())
        walked = (before.pos is not None and after.pos is not None
                  and math.dist(before.pos, after.pos) >= HELD_WALK_MIN_BLOCKS)
        # A reflex still inside its own release budget is working, not deadlocked: the obsidian cast
        # wedged behind a `fight/guard` frees itself when the reflex reaches its limit (the operator's
        # "comes out when the water evaporates"). Only a phase at or past its limit - run89's
        # three-hour fight - is the deadlock the stop is for.
        phase = _held_reflex_phase(getattr(res, "text", "") or "")
        live = phase is not None and phase[1] < REFLEX_RELEASE_LIMITS.get(phase[0], 0)
        self._held_live = getattr(self, "_held_live", 0) + 1 if live else 0
        self._held_ticks = 0 if (healed or rods or thinned or yielded or walked or live) else self._held_ticks + 1

    def _note_body_busy(self, action, res) -> str | None:
        """Count and log a tick the server refused because a reflex owns the body.

        Returns the owner so the tick can say so in the record and wait a poll interval before
        asking again. The count resets on the first result that came back, because that is the
        reflex handing the body over.
        """
        owner = _body_owner(getattr(res, "text", "") or "")
        if owner is None:
            self._body_busy = 0
            return None
        self._body_busy = getattr(self, "_body_busy", 0) + 1
        self.log.append({"stage": "policy", "reason": "body_busy", "label": action.label,
                         "owner": owner, "ticks": self._body_busy})
        return owner

    async def _hold_body_busy(self) -> None:
        """Give a body the server's reflex owns one poll interval before asking again.

        The refusal is instant, so without a pause the loop submits a fresh call every second and
        each one is another iteration spent on nothing (run171: 23 of them beside a blaze spawner).
        The pause is the deferral this tick really is - the reflex is driving.
        """
        poll = float(self.settings.mcp.poll_ms or 0) / 1000.0
        if poll > 0:
            await asyncio.sleep(poll)

    def _note_block(self, label: str, ok: bool, text: str | None) -> None:
        """Update the surroundings-block bookkeeping from one action's result.

        The blocked label is cleared only once *it* finally succeeds. A successful unblock
        (`make_room`) must not clear it: otherwise the stage-2 `explore` escape is unreachable
        and `make_room` retries forever (live: `sleep` in a 1x1 shaft alternated
        sleep/make_room for the rest of the run, and the shield run burned 12 of 16 ticks on it).
        Balance is kept by `_unblock_done`: the guard lets the label run exactly once per
        unblock step, so the pocket gets its retry while the ladder still reaches `explore`.
        """
        if label == self._blocked_label:
            if ok:
                self._blocked_label = None
                self._unblock_attempts = 0
                self._unblock_done = False
            else:
                # It failed again right after its unblock step: the guard takes the next rung
                # of the ladder (pocket -> explore) on the following tick. The count is kept.
                self._unblock_done = False
        elif not ok and blocked_by_inventory(text):
            # A full pack is not terrain: the unblock makes room (stow at the base, else drop),
            # and that frees the label to run again on the next tick.
            self._blocked_label = label
            self._blocked_kind = "inventory"
            self._unblock_attempts = 0
            self._unblock_done = False
        elif not ok and blocked_by_surroundings(text):
            self._blocked_label = label
            self._blocked_kind = "surroundings"
            self._unblock_attempts = 0
            self._unblock_done = False

    def _note_pour(self, action, ok: bool, text: str | None) -> None:
        """Remember a lava cell a pour was refused at, so it is never poured at again.

        `[BUCKET_NO_FACE]` says no solid block beside that cell faces the bot: a property of
        the cell and the terrain around it, not of the attempt. The obsidian step reads the set
        back out of the GameState (`pour_skip`) and looks for the next lava source, which is
        what carries the run from a stopped-up surface pond to the lava lake further off.
        """
        args = action.args or {}
        if ok or action.tool != "use_bucket" or args.get("action") != "pour":
            return
        if "BUCKET_NO_FACE" not in (text or ""):
            return
        pos = (args.get("x"), args.get("y"), args.get("z"))
        if all(isinstance(v, int) for v in pos):
            self._pour_skip.add(pos)

    def _note_stance(self, action, ok: bool, text: str | None, res=None) -> None:
        """Remember a pour stance the walk cannot actually stand on, so it is never walked to again.

        Two refusals on the `mine_obsidian` or `approach_lava` walk both say the same thing about
        the cell: it cannot be stood on.
          * `[NAVIGATION_TARGET_UNSUPPORTED]` - the server found no footing there: the cell over
            the lava's neighbour is air, or the lake below is too deep to stand on (live, run16:
            one stance over a deep lava lake answered the identical refusal on 215 ticks and the
            run never made a single obsidian).
          * `[NAVIGATION_STOPPED]` with no route - the pathfinder ran out of compute before it
            got there (live, run148: five walks to (-161,20,-86), each ending "search timed out
            after 2000 ms ... closest node was -162,20,-87", 22 ticks of the same stance while the
            frame still owed obsidian). A cell the pathfinder cannot reach from the lava pocket
            it is standing in is not one the next tick will reach either.

        A walk the server answered with *success* but that moved the body nowhere says the same
        thing: `range: 1` lets the pathfinder call the stance reached from one block off, the
        pour rule disagrees, and the identical navigate repeats every tick (live, run187
        it98-160: 73 successes to (-130,67,-30) with 0.0 movement, the frame owing obsidian the
        whole time). A stance the walk never arrives in is refused whatever the server calls it.

        It is a property of the stance cell, not of the attempt, so the step reads the set back
        out of the GameState (`stance_skip`), stands on another neighbour, and once every stance
        of that source is refused `_lava_pour_target` passes over the source itself -- the move
        `pour_skip` makes for a refused pour.
        """
        if action.label not in ("mine_obsidian", "approach_lava") or action.tool != "navigate":
            return
        args = action.args or {}
        pos = (args.get("x"), args.get("y"), args.get("z"))
        if not all(isinstance(v, int) for v in pos):
            return
        if ok:
            walked, net = _walk_progress(res) if res is not None else (None, None)
            if walked == 0 and net == 0:
                self._stance_skip.add(pos)
                # A `success` with no movement carries no bracketed code, so the refusal counter
                # and the orbit guard are both blind to it (run187 spent 73 such ticks unseen).
                # Leave a mark so the next report can tell the stance was written off, not reached.
                self.log.append({"stage": "policy", "reason": "stance_noop_dropped",
                                 "label": action.label, "cell": list(pos),
                                 "walked": walked, "net": net})
            return
        text = text or ""
        # `[NAVIGATION_STOPPED]` covers two different failures. "no path or usable partial route
        # found ... closest node was ..." is the pathfinder exhausting its budget on a cell it
        # cannot reach; "repeated_movement_failure" is the body being held by a reflex, which says
        # nothing about the cell. Only the first is a property of the stance.
        unreachable = ("NAVIGATION_STOPPED" in text
                       and ("no path" in text or "no usable route" in text))
        if "NAVIGATION_TARGET_UNSUPPORTED" not in text and not unreachable:
            return
        self._stance_skip.add(pos)

    def _note_rescue(self, action, ok: bool, text: str | None) -> None:
        """Remember a water-rescue foothold the pathfinder could not swim to.

        `[NAVIGATION_STOPPED]` on an `escape_water` walk says the search ran out of compute before
        it found a route to that cell: live run115, 281 rescue walks from (-0.5,62,281) aimed at a
        cave floor 29 blocks below, each one ending "visited 30902 nodes ... closest node was
        -1,59,281" -- three blocks under the floating body, twenty-nine above the floor it was
        aiming at. Reachability is a property of the cell and the pocket around it, not of the
        attempt, so the rescue reads the set back out of the GameState (`rescue_skip`) and swims to
        the next foothold, exactly as `stance_skip` moves past a refused pour stance.
        """
        if ok or action.label != "escape_water" or action.tool != "navigate":
            return
        if "NAVIGATION_STOPPED" not in (text or ""):
            return
        args = action.args or {}
        pos = (args.get("x"), args.get("y"), args.get("z"))
        if all(isinstance(v, int) for v in pos):
            self._rescue_skip.add(pos)

    def _note_lava_walk(self, action, ok: bool) -> None:
        """Remember the stance an `approach_lava` walk ended on, so that body is not walked to again.

        A lava body shows up in the scan as *flows* long before its level-0 source is close enough
        to be listed, so the walk is the chain's link to the pour. Live, run143: the walk picked the
        nearest body not yet in pouring reach; arriving at it put the next body in reach, and the
        tick after that sent the bot back to the first -- 94 `approach_lava` ticks hopping between
        two stances 5.6 blocks apart beside the same two flows, while the frame still owed ten
        obsidian. Standing beside a body once is the whole test: if no source appeared from that
        footing, another stance of the same body is the same test. The memory is a
        `LAVA_WALK_COOLDOWN` countdown rather than a lock: the walk digs, the scan changes, and the
        body gets another try once the ticks in between have had their effect.
        """
        walked = {pos: left - 1 for pos, left in self._lava_walked.items() if left > 1}
        if ok and action.label == "approach_lava" and action.tool == "navigate":
            args = action.args or {}
            pos = (args.get("x"), args.get("y"), args.get("z"))
            if all(isinstance(v, int) for v in pos):
                walked[pos] = LAVA_WALK_COOLDOWN
        self._lava_walked = walked

    def _note_lava_tries(self, action, delta: dict | None) -> None:
        """Retire a lava pool whose walk keeps ending without obsidian.

        The chains around the pond each have their own memory: `pour_skip` a refused cell,
        `stance_skip` a stance with no footing, `lava_walked` a body `approach_lava` already
        inspected. None of them sees the shape that cost run213 twenty round trips: the walk
        *succeeds* and moves, but it ends a cell above the pour stance (the block over it still
        standing), `_at_pour_stance` refuses the pour, and a base step (`go_home`) takes the next
        tick and pulls the body the same twenty-four blocks back. it101-141 walked ~560 blocks,
        formed no obsidian, and nothing was withheld because every action looked fine on its own.

        So the count is per walk, not per refusal: a `mine_obsidian`/`approach_lava` navigate
        that ends with no obsidian in the pack books one try against its target cell. At
        `LAVA_POOL_RETIRE_AFTER` the whole pool (grouped by `LAVA_POOL_RADIUS`, as the walk and
        the server both do) is retired for `LAVA_POOL_RETIRE_TICKS`, which closes `mine_obsidian`
        and `approach_lava` and lets the base work that keeps stealing the tick actually run.
        Any obsidian gained -- a pour that formed a block, a cast that mined one -- starts the
        count over: the pool is working and must not be given up.

        A countdown, not a lock: the walk digs, the scan changes, and the same pool may be the
        one that works after the ticks in between.
        """
        retired = {pos: left - 1 for pos, left in self._lava_retired.items() if left > 1}
        gained = int(((delta or {}).get("inventory_delta") or {}).get("obsidian", 0) or 0)
        if gained > 0:
            # It worked: forget every strike against it and let the cooldown run out.
            self._lava_tries = {}
            self._lava_retired = retired
            return
        if action.label not in ("mine_obsidian", "approach_lava") or action.tool != "navigate":
            self._lava_retired = retired
            return
        pos = (action.args or {}).get("x"), (action.args or {}).get("y"), (action.args or {}).get("z")
        if not all(isinstance(v, int) for v in pos):
            self._lava_retired = retired
            return
        tries = dict(self._lava_tries)
        tries[pos] = tries.get(pos, 0) + 1
        if tries[pos] >= LAVA_POOL_RETIRE_AFTER:
            tries.pop(pos, None)
            retired[pos] = LAVA_POOL_RETIRE_TICKS
            self.log.append({"stage": "policy", "reason": "lava_pool_retired",
                             "cell": list(pos), "tries": LAVA_POOL_RETIRE_AFTER})
        self._lava_tries = tries
        self._lava_retired = retired

    def _tick_stuck_cooldown(self) -> None:
        """Advance every withheld label's countdown by one tick.

        The window paces a withholding in ticks, and a tick is a tick whether or not an action
        ran on it. A defer hands the tick to the survival policy and runs no action, so the
        countdown that only `_track_stuck` (the action-result path) advanced would freeze on it -
        live, run305: the last labels went to the withhold list one after another until the offer
        was empty, and from then on every tick deferred, so the windows never ticked down, the
        labels never returned and the loop answered 672 consecutive `no valid action` defers from
        one cell. The very mechanism meant to break that deadlock only ran on the action ticks the
        deadlock had stopped producing, so deferring has to advance it too.
        """
        for held in list(self._stuck_off):
            self._stuck_off[held] -= 1
            if self._stuck_off[held] <= 0:
                del self._stuck_off[held]
                self.log.append({"stage": "policy", "reason": "stuck_offer_restored",
                                 "label": held})

    def _track_stuck(self, label: str, ok: bool, text: str | None,
                     progressed: bool, delta: dict | None = None) -> None:
        """Withhold a label that keeps answering the identical refusal without progress.

        See `STUCK_REPEATS`/`STUCK_COOLDOWN`. Any success, any `progressed` tick, or a *different*
        refusal code starts that label's run of identical ones over, so only a genuine standstill
        is caught. The window is a countdown, not a lock: the label returns on its own, which keeps
        the offer honest and lets the loop retry it after it has moved somewhere new.

        Each label is counted on its own. The window of one is ticked down here first, so it never
        shields another: previously a single withheld label made the loop return early for the
        whole window, and a second label refusing on every tick it got went uncounted (live, run17:
        `build_portal` withheld for 15 ticks, `light_portal` answering `[PORTAL_NO_FRAME]` 150 times
        beside it and never reaching the threshold).

        A tick that brings something in also clears the label's escalation count. `_stall_dropped`
        records *this* impasse, not the label's record for the run: once the step delivers, the
        withholding has paced nothing. Live, run291: the orbit guard took `eat_food` off the offer
        twice on a false positive, the count stayed at 2 for the rest of the run, and every later
        tick where eating resolved went to System 2 or the ledger instead of to the meal - ten
        escalations while stew sat in the pack and hunger fell to 5.
        """
        self._tick_stuck_cooldown()
        if ok or progressed:
            self._stuck_reps.pop(label, None)
            self._stuck_code.pop(label, None)
            if _yielded(delta) or (delta or {}).get("food_delta", 0) > 0:
                self._stall_dropped.pop(label, None)
            return
        code = _fail_code(text)
        if code is None:
            return
        if label in self._stuck_off:
            # Withheld right now: the offer left it out, so this tick is not evidence against it.
            return
        if self._stuck_code.get(label) == code:
            self._stuck_reps[label] = self._stuck_reps.get(label, 0) + 1
        else:
            self._stuck_code[label] = code
            self._stuck_reps[label] = 1
        if self._stuck_reps[label] >= STUCK_REPEATS:
            self._stuck_reps[label] = 0
            self._stuck_off[label] = STUCK_COOLDOWN
            self._stall_dropped = {**self._stall_dropped,
                                   label: self._stall_dropped.get(label, 0) + 1}
            self.log.append({"stage": "policy", "reason": "stuck_offer_dropped",
                             "label": label, "code": code, "ticks": STUCK_COOLDOWN})

    def _track_wander(self, label: str, res, gs=None, delta: dict | None = None) -> None:
        """Withhold a label that keeps walking without arriving, per `WANDER_*`.

        The server reports each action's own progress: `distanceTravelledBlocks` is how far the bot
        walked for it, `distanceFromStartBlocks` how far from where it started it ended. A label
        whose ratio of the first to the second is hopeless is not working, whatever it answers -
        and it *does* answer, which is why `_track_stuck` never saw it: it has no failure code to
        read, and the position changes every tick, so nothing looked stuck. Live, run43 and run45:
        one `collect_block` walked 458.9 blocks to end 16.6 from its start (27:1), another 245.5
        to end 24.2, and each took minutes, so the run managed six decisions in ten minutes.

        The window is the same countdown as `_track_stuck`, so the label returns on its own and a
        walk that merely crossed rough ground is not lost. Progress of any kind -- a different
        ratio, a short walk, no progress reported at all -- starts that label's run over.

        A tick that put something in the pack is progress too, however it moved: the yield is the
        step's job and the body's displacement is not. Live, run208 it17 - `hunt_enderman` walked
        134.2 blocks and ended 15.8 from its start, and the same tick landed two ender pearls; the
        guard read the hunt as a shamble and took the pearl hunt off the offer for fifteen ticks.
        `_track_orbit` has read a gain as progress since run145; this makes the two guards agree.

        The numbers are read from the structured payload where it carries them and from the result
        text otherwise, because the server prints both: `formatProgress` writes `**Travel:**` and
        `**Distance from start:**` into every settled result, so the guard does not depend on the
        payload keeping its shape. "unavailable" is no evidence, and neither is a missing line.
        """
        travelled, net = _walk_progress(res)
        if travelled is None or net is None:
            return
        if label in self._stuck_off:
            # Withheld right now: it was not offered, so its tick says nothing about the label.
            return
        # The Nether exit is not a wander. `leave_nether` is the only way out with the haul
        # aboard, and a walk the combat reflex keeps interrupting reports exactly the ratio the
        # guard is built to catch: a lot walked, little net. run127 it13-22: two exit walks of 35
        # blocks each, both toward the gate, read as 346.4 walked / 35.0 net and took
        # `leave_nether` off the offer for fifteen ticks. With the way home gone the Nether block
        # fell through to `explore`, the bot walked deeper into the fortress and died at it22 with
        # eight rods in the pack. Every attempt moves toward the portal, so the exit is retried
        # rather than pruned; `_track_stuck` still owns a walk that stops moving at all.
        if label == "leave_nether" and gs is not None and _in_nether(gs):
            self._wander_reps.pop(label, None)
            return
        if _yielded(delta):
            # The hunt or the dig delivered: pearls, rods, mushrooms, the mined block. Where the
            # body ended up says nothing about a step whose whole job is a yield.
            self._wander_reps.pop(label, None)
            return
        if travelled < WANDER_WALK or net >= travelled / WANDER_RATIO:
            self._wander_reps.pop(label, None)
            return
        self._wander_reps[label] = self._wander_reps.get(label, 0) + 1
        if self._wander_reps[label] < WANDER_REPEATS:
            return
        self._wander_reps[label] = 0
        self._stuck_off[label] = STUCK_COOLDOWN
        self._stall_dropped = {**self._stall_dropped,
                               label: self._stall_dropped.get(label, 0) + 1}
        self.log.append({"stage": "policy", "reason": "wander_offer_dropped",
                         "label": label, "walked": round(float(travelled), 1),
                         "net": round(float(net), 1), "ticks": STUCK_COOLDOWN})

    def _track_idle(self, label: str, delta: dict) -> None:
        """Withhold a label that keeps succeeding at nothing (`IDLE_REPEATS`/`PASS_TIME_LABELS`).

        `_track_stuck` counts refusals and `_track_wander` counts walking that arrives nowhere.
        Neither can see a step the server reports as *succeeded* while the world does not change at
        all, so nothing ever accumulates: live, run54 - the bot standing in the Nether's arrival
        portal, where the rescue owns the tick outright, and `leave_portal` answered ok 299 times in
        four minutes without moving a centimetre, because the target cell is one step out and the
        call succeeds where it stands. 299 iterations, none of them refusals, none of them walking.

        "Nothing changed" is read from the whole tick, not from `progressed`: no item gained or
        lost, nothing worn or held differently, no food, no movement, no phase and no dimension. A
        short walk is progress even when it is under the two blocks `place_bed` counts, so the
        position is compared exactly.

        The steps whose whole purpose is to pass time are not *dropped*, because a lull really does
        change nothing and withholding them would end the run's waiting with nothing to do instead.
        But their no-change streak is still counted (`_idle_wait_reps`), so `_guard` can escalate a
        run that waits forever on a deadlock (run265) past `IDLE_ESCALATE_REPEATS` without ever
        taking the label off the offer. Everything else that succeeds and achieves nothing is a step
        that is not doing its job, and the window is the same countdown as the other two guards so it
        returns on its own.
        """
        # Everything but the clock: an item gained or lost, gear changed, a meal eaten, feet moved,
        # a dimension crossed.
        moved = (any(delta.get("inventory_delta") or {})
                 or delta.get("armor_delta") or delta.get("armor_removed")
                 or delta.get("offhand_delta") or delta.get("offhand_removed")
                 or (delta.get("food_delta") or 0) != 0
                 or (delta.get("pos_delta") or 0) != 0
                 or delta.get("dimension_changed"))
        changed = moved or delta.get("phase_changed")
        if label in PASS_TIME_LABELS:
            # Count the lull's no-change run for the escalation path; any change, or a different
            # label next tick, re-arms it. The dict holds one label at a time.
            # For a lull the phase flip alone is not ground gained - it is the clock the wait is
            # waiting on (the night sleep at the stronghold bed). It comes every ~10 ticks, the
            # same length as the escalation window, so counting it re-arms the streak exactly as it
            # reaches the threshold and a run pinned at the frame waits forever without ever asking
            # System 2 (live, run279 it0-29: 27 consecutive `wait` ticks beside the lit portal, the
            # streak reset by the flips at it4, it16 and it26, zero escalations).
            self._idle_wait_reps = (
                {label: self._idle_wait_reps.get(label, 0) + 1} if not moved else {})
            self._idle_reps.pop(label, None)
            return
        # A tick spent on anything else is not the lull continuing: clear the pass-time streak so
        # only a genuine run of the same wait reaches the escalation threshold.
        self._idle_wait_reps = {}
        if label in self._stuck_off:
            return
        if changed:
            self._idle_reps.pop(label, None)
            return
        self._idle_reps[label] = self._idle_reps.get(label, 0) + 1
        if self._idle_reps[label] < IDLE_REPEATS:
            return
        self._idle_reps[label] = 0
        self._stuck_off[label] = STUCK_COOLDOWN
        self._stall_dropped = {**self._stall_dropped,
                               label: self._stall_dropped.get(label, 0) + 1}
        self.log.append({"stage": "policy", "reason": "idle_offer_dropped",
                         "label": label, "ticks": IDLE_REPEATS,
                         "window": STUCK_COOLDOWN})

    def _track_orbit(self, label: str, delta: dict,
                     pos: tuple[float, float, float] | None) -> None:
        """Withhold a label that moves every tick but never gets anywhere (`ORBIT_*`).

        The cross-tick twin of `_track_wander`: that guard reads one action's own travel-to-net
        ratio, so a short straight `explore` walk looks fine; this one keeps the feet-cells a label
        ended on and measures the same ratio over a window of ticks. A window that walked far
        (`ORBIT_WALK`) yet ended near where it began (`ORBIT_RATIO`) is a bounce going nowhere, and
        the label is withheld on the same countdown as the other three guards so it returns on its
        own once the exploring between has changed the world.

        A tick that gains inventory, armour or off-hand, or crosses a dimension, is real progress
        however it moved, so it starts the window over - a bot working a vein or a grove bounces
        over a few cells too, and only the fruitless bounce is caught. The steps that exist to pass
        time are exempt, like the idle guard, and a label already withheld is not counted against.

        A tick whose own action did not move the body is no evidence either: the trail measures the
        distance between the cells a label ended on, and when the label itself stands still that
        distance belongs to whatever ran in between. Live, run291: every `eat_food` tick reported
        `pos_delta` 0.0, yet the window summed the 2207 blocks the roam walked between meals and
        read the meal as an orbit - twice, which took eating off the offer and paid eight System-2
        calls for a hunger the loop was already fixing.
        """
        if label in PASS_TIME_LABELS:
            self._orbit_path.pop(label, None)
            return
        if label in self._stuck_off:
            # Withheld right now: the offer left it out, so this tick is not evidence against it.
            return
        if pos is None:
            return
        # Only a *gain* is progress. Live, run145: 79 `approach_lava` ticks hopped between two
        # stances and 39 of them carried an inventory delta that was a loss - junk dropped, a
        # meal eaten. A tick that walks five blocks and gives three cobblestone away has not got
        # anywhere, and the window reset on it 39 times so the guard never filled.
        if _yielded(delta) or (delta or {}).get("dimension_changed"):
            self._orbit_path.pop(label, None)
            return
        if (delta or {}).get("pos_delta", 0.0) < 0.5:
            # The label did not walk this tick, so the gap to the previous one is not its orbit.
            self._orbit_path.pop(label, None)
            return
        trail = self._orbit_path.setdefault(label, [])
        trail.append((float(pos[0]), float(pos[1]), float(pos[2])))
        if len(trail) > ORBIT_WINDOW:
            del trail[0]
        if len(trail) < ORBIT_WINDOW:
            return
        path = sum(math.dist(trail[i], trail[i + 1]) for i in range(len(trail) - 1))
        net = math.dist(trail[0], trail[-1])
        if path < ORBIT_WALK or net >= path / ORBIT_RATIO:
            return
        self._orbit_path.pop(label, None)
        self._stuck_off[label] = STUCK_COOLDOWN
        self._stall_dropped = {**self._stall_dropped,
                               label: self._stall_dropped.get(label, 0) + 1}
        self.log.append({"stage": "policy", "reason": "orbit_offer_dropped",
                         "label": label, "walked": round(path, 1),
                         "net": round(net, 1), "ticks": STUCK_COOLDOWN})

    def _note_lava_seen(self, gs) -> None:
        """Remember the nearest lava cell the scan listed, so the walk back to it can be offered.

        A lava source only enters the scan within `POUR_REACH` of the body. A bot that walked away
        from the pond it made its obsidian at reads "no lava anywhere", and with no obsidian in the
        scan either the whole obsidian chain has no step left (live, run227 it76-147: five blocks
        still owed, nothing offered, 72 ticks of `explore`/`go_home`). The last cell the scan saw
        is the address of that pond, and walking back to it re-loads the source.
        """
        hits = (gs.resources or {}).get("lava") or []
        if not hits or gs.pos is None:
            return
        nearest = min(hits, key=lambda h: math.dist(h.pos, gs.pos))
        cell = (int(nearest.pos[0]), int(nearest.pos[1]), int(nearest.pos[2]))
        if self._lava_seen is None or math.dist(cell, gs.pos) < math.dist(self._lava_seen, gs.pos):
            self._lava_seen = cell

    def _track_bounce(self, label: str, delta: dict,
                      pos: tuple[float, float, float] | None) -> None:
        """Withhold the fallback's tether home when the run walks without getting anywhere.

        `_track_orbit` measures one label's own trail, so a bounce built out of *two* labels is
        invisible to it: `go_home` ends on the base cell every time it is offered and `explore` on
        the frontier cell, and neither trail on its own ever sums to `ORBIT_WALK`. This reads the
        feet-cells of every tick. A window that walked `BOUNCE_WALK` and ended within
        `BOUNCE_RATIO` of where it began is a bounce whatever the labels were, and the label that
        pulls the bot back is the one that turns two one-way steps into a round trip.

        A tick that gains inventory or crosses a dimension is real progress and starts the window
        over, exactly as the orbit guard reads it, so a bot working a vein in place is never caught.

        A pass-time label is exempt only when it changed nothing. A lull that holds the body in
        place walks neither toward the tether nor away from it, so it cannot be evidence of a
        bounce -- but `sleep` resolves to a `navigate` whenever the gate bed is out of click reach,
        and a round trip made of `go_home` and such a sleep is exactly the shape this guard exists
        for. Live, run269 it165-184: 20 ticks trading `go_home` and `sleep` between the base anchor
        (-9.6, 66, 59.5) and the bed's footing (-13.6, 69, 63.35), every `sleep` a 6.34-block walk
        and every `go_home` the walk back. Clearing the trail on every second tick kept the window
        at two entries, so it never reached `BOUNCE_WINDOW` and the tether that made the round trip
        was never withheld.
        """
        if label in PASS_TIME_LABELS and (delta or {}).get("pos_delta", 0.0) < 0.5:
            return
        if pos is None:
            return
        if _yielded(delta) or (delta or {}).get("dimension_changed"):
            self._bounce_trail = []
            return
        trail = list(self._bounce_trail)
        trail.append((float(pos[0]), float(pos[1]), float(pos[2])))
        if len(trail) > BOUNCE_WINDOW:
            del trail[0]
        self._bounce_trail = trail
        if len(trail) < BOUNCE_WINDOW:
            return
        path = sum(math.dist(trail[i], trail[i + 1]) for i in range(len(trail) - 1))
        net = math.dist(trail[0], trail[-1])
        if path < BOUNCE_WALK or net >= path / BOUNCE_RATIO:
            return
        self._bounce_trail = []
        for lbl in BOUNCE_LABELS:
            self._stuck_off[lbl] = STUCK_COOLDOWN
            self._stall_dropped = {**self._stall_dropped,
                                   lbl: self._stall_dropped.get(lbl, 0) + 1}
        self.log.append({"stage": "policy", "reason": "bounce_offer_dropped",
                        "labels": list(BOUNCE_LABELS), "walked": round(path, 1),
                        "net": round(net, 1), "ticks": STUCK_COOLDOWN})

    def _note_surface(self, action, ok: bool, text: str | None,
                      pos: tuple[float, float, float] | None) -> None:
        """Learn the surface cell from a `surface_up` probe or climb.

        A height-less `navigate` to an ambiguous column stops with
        `[NAVIGATION_HEIGHT_REQUIRED]` and names the surface (`perception.parse_surface_height`);
        an unambiguous one walks the bot to open sky, so its own new feet cell is the surface.
        Either answer feeds `_at_surface`, which is what lets `establish_base` run -- the base
        may only be anchored on open-sky ground, and a mined tunnel's `air` overhead cannot be
        told from sky by any `view_blocks` reading (live, run9: the base landed at y=-16 under a
        y=73 surface). A failed *climb* (the request did carry a height) keeps the cell as it
        was, so the next tick simply retries it. A refusal that names the column and a top floor
        the body is already standing on is recorded in `_surface_top`, the proof `_at_surface`
        uses so that column is never probed again.
        """
        if action.label != "surface_up":
            return
        if "NAVIGATION_TARGET_WATER" in (text or ""):
            # The column's surface is a fluid and the server's shore search (8 blocks) found
            # nothing dry, so the probe has learned something: this column has no way up. Without
            # the memory the loop re-probes it every tick (live, run142 it55-57: three identical
            # `[NAVIGATION_STOPPED] ... [NAVIGATION_TARGET_WATER]` answers at (5.51, -19, -115.34)
            # with the body never moving). The refusal names the column it looked at; the probe's
            # own target is the fallback.
            args = action.args or {}
            col = perception.parse_water_column(text or "")
            if col is None and isinstance(args.get("x"), int) and isinstance(args.get("z"), int):
                col = (args["x"], args["z"])
            if col is not None:
                self._surface_wet = set(self._surface_wet) | {col}
            return
        # Never anchor the base to a surface learned while the bot is in water or floating.
        gs = getattr(self, "gs", None)
        if gs is not None and getattr(gs, "in_water", False):
            return
        if ok and pos is not None:
            if gs is not None and getattr(gs, "in_water", False):
                return
            self.surface = (math.floor(pos[0]), math.floor(pos[1]), math.floor(pos[2]))
            return
        if "y" in (action.args or {}):
            return
        y = perception.parse_surface_height(text or "")
        if y is not None:
            # Don't learn a surface from a water column - the highest standable feet
            # might be the seabed, not open ground suitable for a base.
            if gs is not None and getattr(gs, "in_water", False):
                return
            # Extra guard: if the parsed surface is way below the bot's current level
            # and bot is in/near water, it's likely seabed
            if gs is not None and gs.pos is not None and getattr(gs, "in_water", False) is False:
                # If bot is in water state or near water, be cautious
                pass
            self.surface = (int(action.args["x"]), y, int(action.args["z"]))
            # The same refusal also names the column it looked at. When the body's own feet are
            # already on that column's highest standable floor, the pathfinder stopped because
            # there is nothing above it to climb to: the bot is out. Without that proof the loop
            # re-probes every column it steps into (live, run285 it35,38,40,43: four probes, four
            # columns, four "you are already at the top" refusals, and `establish_base` never ran
            # because `_at_surface` only trusted the one learned cell).
            top = perception.parse_column_top(text or "")
            if top is not None and pos is not None:
                (cx, cz), floor, floors = top
                feet = math.floor(pos[1])
                # Standing on the column's top floor: nothing above to climb, the bot is out.
                # Standing on a lower floor the refusal itself lists as standable, within a tree's
                # height of that top, is the ground under a canopy - open surface too (live, run294
                # it5: "Column -142, 216 has highest block acacia_leaves at y=73; standable feet
                # heights: 74, 67, -35" with feet at 67; the column never counted as proved, the
                # probe kept coming, and it8 even climbed the bot onto the leaves). A cave floor is
                # far below the column's top, so it stays excluded by the same test.
                if abs(feet - floor) <= 1 or (feet in floors and floor - feet <= SURFACE_CANOPY_TOL):
                    self._surface_top = {**self._surface_top, (cx, cz): feet}

    def _note_crossing(self, action, text: str = "") -> None:
        """Stand the `_in_portal` rescue down around a crossing the loop asked for.

        The rescue exists to step a body out of a gate it wandered into. The intended crossing is
        the one case where that undoes the plan, so the tick a crossing label is chosen opens a
        short window (`_enter_intent_ticks`) in which `_in_portal` stands down - long enough for
        the action to settle and the teleport to fire, short enough that the next accidental gate
        still gets rescued.

        A crossing the server refuses because the body already stands in the gate closes the
        window again on the spot: the intent is what keeps the rescue down, so leaving it open
        only offers the crossing again on the next tick. Live, run164 it119-121: three
        `[PORTAL_ALREADY_INSIDE]` refusals at the base gate while `leave_portal` - the one step
        that owns that body - was not on the offer, and the rescue could only take the tick three
        ticks later, once the window had run out.

        Both directions of the crossing are covered. `leave_nether` is the same tool call from the
        other side (`enter_nether_portal`), and run167 it74-76 was the expensive case: the bot
        crossed in, its pack was full, `_nether_must_return` sent it straight back, and the server
        answered `[PORTAL_ALREADY_INSIDE]` three times because the body stood in the destination
        gate. Each retry re-armed the window, so the rescue never fired; the ladder fell to
        `explore` and walked the bot 300 blocks away from its own gate, where the wave was stranded
        with no route home.
        """
        if action.label in ("enter_portal", "leave_nether"):
            self._enter_intent_ticks = PORTAL_INTENT_TICKS
            # The junk left on open ground is in the other dimension now: the walk-back belongs to
            # the cell it landed in, and offering it from across a gate would aim the bot at
            # coordinates that mean nothing here.
            self._drop_open_pending = False
            self._drop_pos = None
            self._step_away_fails = 0
        if (action.label in ("enter_portal", "leave_nether")
                and "PORTAL_ALREADY_INSIDE" in (text or "")):
            # The gate has the body: let `_in_portal` hand the tick to `leave_portal`, which steps
            # it out so the next crossing call starts from outside the portal (the server wants
            # the body outside it before `enter_nether_portal` crosses).
            self._enter_intent_ticks = 0

    def _note_stow(self, action, ok: bool, delta: dict) -> None:
        """Remember that the blaze powder reached the chest at the portal (the phase-3 goal).

        Latched on the deposit's own success and on the pack actually losing the powder, so a
        refused deposit (full chest, lid blocked) leaves the goal open and the step in the offer.
        """
        if action.label != "stow_blaze_powder" or not ok:
            return
        if (delta.get("inventory_delta", {}) or {}).get("blaze_powder", 0) < 0:
            self._powder_stowed = True
            # The bank the eye chain sizes its rod haul on: what the deposit put in the chest.
            self._powder_bank += -delta["inventory_delta"]["blaze_powder"]
            # A fresh stow refills the chest a stronghold withdraw had found empty: the
            # second-Nether top-up is done and `take_blaze_powder` may offer again.
            self._powder_exhausted = False
            # Remember where the powder actually went: `stow_blaze_powder` deposits into the
            # network's roomy chest, which may be an overflow chest rather than `chest_pos`.
            # The withdraw has to look in the same cell, or it reads an empty main chest and
            # sends the bot back through the gate for powder that is sitting a few blocks away.
            args = action.args or {}
            cell = (args.get("x"), args.get("y"), args.get("z"))
            if None not in cell and cell not in self._powder_cells:
                self._powder_cells.append(cell)

    def _note_take_powder(self, action, ok: bool, text: str | None, delta: dict) -> None:
        """Remember that the gate chest holds no more blaze powder for the eyes.

        Only a withdraw that reached the chest counts: one that succeeded, or one the server
        answered with the chest's own shortfall (`[NO_MATCHING_ITEMS]`,
        `[CONTAINER_BATCH_INCOMPLETE]`). If that withdraw put no powder in the pack, the bank is
        empty and the eyes still owed can only be paid for by a second Nether trip
        (`predicates._nether_topup_wanted`). A walk to the chest or a fight on the way says nothing
        about what is inside it.
        """
        if action.label != "take_blaze_powder" or action.tool != "use_container":
            return
        reached = ok or any(code in (text or "")
                            for code in ("NO_MATCHING_ITEMS", "CONTAINER_BATCH_INCOMPLETE"))
        if not reached:
            return
        # A withdraw moves powder out of the chest and into the pack, so the bank shrinks by
        # exactly what the pack gained.
        self._powder_bank -= (delta.get("inventory_delta", {}) or {}).get(BLAZE_POWDER_ITEM, 0)
        if (delta.get("inventory_delta", {}) or {}).get(BLAZE_POWDER_ITEM, 0) <= 0:
            # The cell the withdraw stood at is out of powder; the bank is only truly empty
            # when every cell a stow remembered has come up empty. A top-up aimed at the main
            # chest while the powder sits in an overflow chest is a walk to the wrong lid, not
            # a lost haul.
            args = action.args or {}
            cell = (args.get("x"), args.get("y"), args.get("z"))
            if None not in cell:
                self._powder_cells = [c for c in self._powder_cells if c != cell]
            if not self._powder_cells:
                self._powder_exhausted = True

    def _note_barter(self, action, ok: bool) -> None:
        """Count a piglin barter the run actually made.

        The cap (`BARTER_MAX_ATTEMPTS`) is what keeps the gold reserve from becoming a permanent
        gold farm: a piglin rolls once per ingot and pearls are the rare entry of that roll, so
        every further reserve digs gold for a trade that keeps missing. Only a call the server
        accepted counts - a refusal (no loaded piglin, a baby) is not an attempt, and the stuck
        guard already cools that one down.
        """
        if action.label == "barter_pearls" and ok:
            self._barter_attempts += 1

    def _note_locate(self, action, ok: bool, res=None) -> None:
        """Remember that the eye-of-ender estimate is saved, and where the frame stands.

        `locate_stronghold` keeps the bearing under the durable `search_id` on the server; the
        loop only needs to know the `estimate` phase succeeded once to send `locate` next.

        The `locate` phase's confirmation is the frame's coordinates, and the loop has to keep them.
        The survey stops the moment a frame *loads* (run173 it75: confirmed at (-269,-36,-1819)
        while the bot stood 108 m away, 98 blocks above it), so the call reports success without
        ever bringing the body to the frame, and `activate_end_portal` - which aims at a cell the
        64 m scan has to see - has nothing to aim at. The confirmed cell is what the travel step
        walks to.
        """
        if action.label != "locate_stronghold":
            return
        if ok and (action.args or {}).get("phase") == "estimate":
            self._stronghold_estimated = True
        frame = perception.parse_frame_confirmation(getattr(res, "data", None))
        if frame is None:
            match = re.search(r"end_portal_frame at (-?\d+),\s*(-?\d+),\s*(-?\d+)",
                              getattr(res, "text", "") or "")
            if match:
                frame = tuple(int(v) for v in match.groups())
        if frame is not None:
            self._stronghold_frame = frame

    def _note_drained(self, res) -> None:
        """Book the durable facts of an earlier action this tick had to drain to get the body.

        A foreground action that outlives its own tick is retrieved by the *next* tick's call, which
        the server gates with `RESULT_NOT_RETRIEVED`: the executor drains it, gets the settlement,
        and resubmits - discarding the answer. run273 it6-8: `locate_stronghold` walked 1400 blocks
        and confirmed the frame at (2090, -10, 720), the drain retrieved that result so `go_home`
        could start, and the confirmation went with it. `stronghold_frame` stayed empty,
        `travel_to_stronghold` had no address, and the bot turned around and walked home from the
        stronghold it had just found.

        Only facts a settlement proves on its own are booked here - the frame cell is the one that
        costs a run, and a drained tunnel's mouth the one that costs the walk near a deep column
        (run317's dead end). A delta is not recoverable from a drain: the before/after pair
        belongs to the tick that ran the action, not to the one that drained it.
        """
        for settled in getattr(res, "drained", ()):
            frame = perception.parse_frame_confirmation(getattr(settled, "data", None))
            if frame is None:
                match = re.search(r"end_portal_frame at (-?\d+),\s*(-?\d+),\s*(-?\d+)",
                                  getattr(settled, "text", "") or "")
                if match:
                    frame = tuple(int(v) for v in match.groups())
            if frame is not None and self._stronghold_frame != frame:
                self._stronghold_frame = frame
                self._stronghold_estimated = True
                self.log.append({"stage": "policy", "reason": "drained_frame_confirmation",
                                 "action_id": settled.action_id, "frame": list(frame)})
            mouth = perception.parse_stronghold_mouth(getattr(settled, "data", None))
            if mouth is not None and getattr(self, "_stronghold_entrance", None) != mouth:
                self._stronghold_entrance = mouth
                self.log.append({"stage": "policy", "reason": "drained_entrance_confirmation",
                                 "action_id": settled.action_id, "entrance": list(mouth)})

    def _note_frame_tunnel(self, action, ok: bool, res=None) -> None:
        """Count a staircase dig toward the confirmed frame.

        A frame buried under the surface has no pathfinder route, so the dig is the only step that
        can put the body at the sockets. It is capped rather than offered forever: a staircase the
        movement policy refuses (water or lava in the way) would otherwise own the phase tick after
        tick, and after `STRONGHOLD_TUNNEL_TRIES` the offer falls back to the walk, which at least
        keeps the label moving toward an escalation instead of digging the same column.
        """
        if action.label != "tunnel_to_frame":
            return
        self._frame_tunnel_tries = getattr(self, "_frame_tunnel_tries", 0) + 1
        self.log.append({"stage": "policy", "reason": "frame_tunnel_dig",
                        "attempt": self._frame_tunnel_tries,
                        "frame": list(self._stronghold_frame or []), "ok": bool(ok)})
        # The dig's dry shore, recorded by the server under the same `search_id` and carried in
        # every settlement's evidence once the shore step succeeded: the walk's address near a
        # deep column once the tries are spent (run317's dead end was a navigate at the seabed
        # cell under the frame). A dig that died before the shore step has no mouth to book.
        mouth = perception.parse_stronghold_mouth(getattr(res, "data", None))
        if mouth is not None and getattr(self, "_stronghold_entrance", None) != mouth:
            self._stronghold_entrance = mouth
            self.log.append({"stage": "policy", "reason": "stronghold_entrance",
                            "entrance": list(mouth), "attempt": self._frame_tunnel_tries})

    def _note_portal(self, action, ok: bool, delta: dict, res=None) -> None:
        """Remember that the end portal stands active (the stronghold goal), and how far the
        frame is filled.

        `activate_portal` confirms every interior portal block before it answers ok, so its own
        success is the latch, the same shape as `_note_stow`; a refused fill leaves the goal open.

        The sockets are read from the server, not from the pack. `activate_portal` reports
        `portal.eyesAfter` -- the eyes standing in the frame, including the ones the world
        generated filled -- and it reports it on a refusal too: `[PORTAL_MISSING_EYES] {missing}
        empty sockets` names the frame as it is. The inventory delta was the only source before,
        so a frame that arrived with five eyes already seated was counted as empty, and the rod
        haul and the pearl waves were sized for twelve eyes the phase never owed. The delta stays
        as the fallback for an answer that carries neither the structured portal nor the text line.
        """
        if action.label != "activate_end_portal":
            return
        text = getattr(res, "text", "") or ""
        eyes = None
        portal = perception.parse_portal_result(getattr(res, "data", None))
        if isinstance(portal, dict):
            value = portal.get("eyesAfter")
            if isinstance(value, int) and not isinstance(value, bool):
                eyes = value
            # The end-kind portal names the cell to step into (`center`), which is the one the
            # crossing (`enter_the_end`) aims at - the interior block, not the frame corner the
            # locate saved. Latched here off the activation evidence so Phase 5 never has to guess
            # it; `stronghold_frame` stays the fallback for an answer that carried no centre.
            if portal.get("kind") == "end":
                center = portal.get("center")
                if isinstance(center, dict) and all(isinstance(center.get(k), (int, float))
                                                    for k in ("x", "y", "z")):
                    self._end_portal_cell = (int(center["x"]), int(center["y"]), int(center["z"]))
        if eyes is None:
            match = re.search(r"Filled sockets: (\d+)\s*→\s*(\d+) of 12", text)
            if match:
                eyes = int(match.group(2))
        if eyes is None:
            match = re.search(r"\[PORTAL_MISSING_EYES\] (\d+) empty sockets", text)
            if match:
                eyes = END_PORTAL_SOCKETS - int(match.group(1))
        if eyes is not None:
            self._frame_eyes = max(self._frame_eyes, min(END_PORTAL_SOCKETS, eyes))
        else:
            spent = -(delta.get("inventory_delta", {}) or {}).get(ENDER_EYE_ITEM, 0)
            if spent > 0:
                self._frame_eyes = min(END_PORTAL_SOCKETS, self._frame_eyes + spent)
        if ok:
            self._end_portal_active = True
        # A frame address the world does not have is not an address. `[PORTAL_NO_FRAME]` on the end
        # portal says the cell the loop named holds no obsidian frame at all: run271 it61-67, three
        # activations refused at (98,88,407) - a surface cell of short_grass, with no
        # `end_portal_frame` loaded anywhere in the world - while `travel_to_stronghold` kept
        # "succeeding" to it with the body already standing there. That cell came back through the
        # loop's own checkpoint note, so a run that never located a stronghold inherited a
        # coordinate it had never seen. Forgetting it puts `locate_stronghold` back on the offer and
        # the eye throw re-confirms a frame the server can actually see; the cap keeps a stronghold
        # the world will not load from turning the phase into a permanent re-throw.
        elif "PORTAL_NO_FRAME" in text and self._stronghold_frame is not None:
            self._frame_relocates += 1
            if self._frame_relocates <= STRONGHOLD_FRAME_RELOCATE_MAX:
                lost = self._stronghold_frame
                self._stronghold_frame = None
                self.log.append({"stage": "policy", "reason": "stronghold_frame_invalidated",
                                 "cell": list(lost), "attempt": self._frame_relocates})

    def _note_sleep_stronghold(self, action, ok: bool, delta: dict, res=None) -> None:
        """Latch that the respawn point is pinned at the stronghold.

        `place_bed_stronghold` lays the bed and clicks it in one `sleep` call, and the host records a
        daytime `activateBlock` respawn exactly as it records a night sleep, so the latch closes on
        `respawnSet` - the one field both the day click and the night sleep set true. The walk to the
        spot resolves under the same label with the `navigate` tool and sets nothing, so the latch
        keys on `action.tool == "sleep"`, mirroring `_note_bed` - without it a bare walk to the
        bedside would close the run's end criterion (portal + bed at stronghold + this latch) before
        any bed was ever laid. A refused `sleep` (respawnSet false) leaves the goal open.

        This used to close only on a real sleep's `asleep`/`morning` payload, because the daytime
        click recorded nothing and run276 it10-15 saw three `enter_the_end` ticks refused with
        `[END_PORTAL_RESPAWN_DISTANT]` while the guard still counted the base bed, 2205 blocks off.
        The host now records the day click, so `respawnSet` is trustworthy evidence again and the
        latch follows it; the separate night sleep is no longer needed to pin the spawn.
        """
        if action.label != "place_bed_stronghold":
            return
        if action.tool != "sleep":
            return
        if not ok:
            return
        sleep = _find(getattr(res, "data", None), "sleep") or {}
        if bool(sleep.get("respawnSet")):
            self._slept_at_stronghold = True

    def _note_end_crossing(self, action, ok: bool, text: str) -> None:
        """Un-latch the stronghold respawn pin when the portal refuses the crossing on it.

        The host's entry guard accepts the crossing only when the last *recorded* personal respawn is
        within `respawn_within=128` of the portal. The daytime bed click now records one just like a
        night sleep, so the latch the pin closes on is trustworthy - but a bed broken or moved after
        the pin, or any other guard refusal, would otherwise keep `enter_the_end` offered and refused
        forever: the end phase stays active, the stronghold bed phase returns an empty offer because
        it reads the same latch, and the tick falls to whatever else is on the table (live, run276:
        three refusals, then `mine_iron`/`craft_table` churn 160 blocks away). Clearing it puts the
        one step the run actually needs back on the offer - re-lay or re-click the bed at the frame -
        and the crossing goes through on the next attempt.
        """
        if action.tool != "enter_end_portal":
            return
        match = re.search(r"END_PORTAL_RESPAWN_(DISTANT|STALE|UNKNOWN)", text or "")
        if match is None or not self._slept_at_stronghold:
            return
        self._slept_at_stronghold = False
        self._respawn_pin_clears += 1
        self.log.append({"stage": "policy", "reason": "respawn_pin_cleared",
                        "code": match.group(0), "attempt": self._respawn_pin_clears})

    def _note_end_entered(self, after) -> None:
        """Latch that the End has been reached at least once.

        Read off the dimension the observation lands in, not off the crossing call's ok: a restart
        resumed in the End sets it the same way, and a crossing the server answered ok to but that
        had not yet teleported would set it a tick early. Only ever sets, the same shape as
        `_end_portal_active`; Phase 5 uses it only for the log and the resume note.
        """
        if "end" in str(getattr(after, "dimension", "") or "").lower():
            self._end_entered = True

    def _note_dragon(self, action, ok: bool, res=None) -> None:
        """Latch the run's goal: the ender dragon is dead.

        The only truth that closes Phase 5. It is read from the kill receipt, never from the fight
        entities going unloaded - an empty `endFight` list is "nothing loaded", not "all dead", so
        a dragon that flew out of render would end the run falsely. The End-combat tools all answer
        with the same evidence (`combat.outcome`), and the final blow reports `dragon_died`; the
        formatted text (`End combat: dragon_died.`) is the fallback when the structured answer is
        absent. Only ever sets; once true the goal and the stronghold suppression both read it.
        """
        if action.tool not in ("destroy_end_crystal", "shoot_dragon",
                               "prepare_dragon_perch", "attack_dragon_perch"):
            return
        outcome = _find(getattr(res, "data", None), "outcome")
        if outcome == "dragon_died":
            self._dragon_slain = True
            return
        # The structured answer is the first source; the receipt line is the fallback for a result
        # that carried only text. `ok` is not required - a cancelled final blow still killed it.
        if "dragon_died" in (getattr(res, "text", "") or ""):
            self._dragon_slain = True

    def _note_build(self, action, ok: bool, delta: dict) -> None:
        """Remember that the frame build has nothing left to place.

        A `build_portal` the server answers `ok` to while it spends no obsidian and no
        cobblestone has placed every cell it can: the frame already stands complete, and
        re-sending the same structure is a no-op the server still calls a success. That success
        resets `_track_stuck`, so `candidates`' "resume a partial frame" clause would keep the
        step in the offer for as long as a leftover block sits in the pack, and a policy that
        keeps choosing it freezes the run at the base (live, run25: 163 identical `build_portal`
        ticks on a finished frame, the bot standing at its own gate the whole time). Marked here
        so `candidates` and `resolve` drop the step for the rest of the run.
        """
        if action.label != "build_portal" or not ok:
            return
        if not any(delta.get("inventory_delta", {}).values()):
            self._frame_complete = True

    def _note_gate_lit(self, action, ok: bool, delta: dict) -> None:
        """Remember that the base gate burns, from the action that lit it.

        `_portal_lit` is a scan read, and a portal only shows up in a loaded chunk: a bot that
        lights the gate and walks 270 m away, or crosses into the Nether, reads its own gate as
        unlit and the obsidian/bucket/flint chain comes back onto the offer (run124 it40-41). The
        ignite's own success is the latch, the same shape as `_note_stow`; the delta carries the
        server's `portal_ignited` read from the tick's after-observation -- the block *appearing*,
        not a gate that already burns within the scan radius (an inherited world keeps the base
        gate standing across runs).
        """
        if action.label == "light_portal" and (ok or delta.get("portal_ignited")):
            self._portal_lit = True

    def _note_frame_cells(self, action, ok: bool, text: str | None) -> None:
        """Remember the frame cells the build refused, so `clear_frame` digs them explicitly.

        `build_structure` removes a wrong block in a frame cell by digging it in place, but the
        movement policy refuses a break it was not asked for, and a *container* always needs that
        explicit request: `[BUILD_INCOMPLETE] ... 1 were refused (229,62,222: movement policy
        prohibits breaking this block).` The build then fails on every attempt, the frame never
        closes, and `light_portal` never runs (live, run27: run26's furnace stood on the new base's
        frame corner). The refused cells are remembered here and `clear_frame` digs each with the
        explicit `collect_block` the policy does allow; a finished build clears the whole list, and
        `clear_frame` drops just the cell it broke.

        A `[BUILD_STOPPED]` names no cell ("2 passes changed nothing; last route completed"), so
        parsing it remembers nothing -- live, run80, 350 `clear_portal` ticks learned nothing:
        the route dig and the build stopped on blocks the route could not change, and the frame
        closed only at it364, too late in the day for the run's last hour. What the frame scan
        already holds stands in for the missing answer: the blocked opening cells, plus every
        frame ring cell the plane read has named a wrong block (a tree in an obsidian cell,
        terrain in a cobblestone corner). `clear_frame` digs those by name -- the explicit break
        is the one the movement policy allows -- and the build resumes on what the pack carries.
        """
        if action.label == "clear_frame":
            if ok and {"x", "y", "z"} <= set(action.args):
                self._refused_frame.discard((int(action.args["x"]), int(action.args["y"]),
                                             int(action.args["z"])))
            return
        if action.label not in ("build_portal", "clear_portal"):
            return
        if ok:
            self._refused_frame.clear()
            return
        self._refused_frame.update(perception.parse_refused_cells(text))
        if "[BUILD_STOPPED]" in (text or ""):
            blocked = set(self._portal_blocked)
            if self.base is not None:
                wanted = perception.frame_wanted_blocks(self.base)
                blocked |= {cell for cell, name in self._frame_names.items()
                            if cell in wanted and name and not _clear(name)
                            and wanted[cell] != name}
            self._refused_frame.update(blocked)

    def _note_base(self, action, ok: bool, text: str | None) -> None:
        """Repair a home base whose anchor cell has lost its footing.

        `go_home`, `wait`, `place_chest` and `place_furnace` all navigate to `base.y + 1`, so a
        base whose own ground has been dug out answers `[NAVIGATION_TARGET_UNSUPPORTED]` on every
        tick. The anchor is recorded once at `establish_base`; nothing re-checks it against the
        live world, so a base the bot later quarries (or a creeper blows, or sand falls from) spins
        the loop forever on a target that cannot be stood on. Live, run11: after `establish_base`
        the bot excavated its own base to open air, and the next 230 `go_home` ticks all answered
        the identical refusal while the run never advanced.

        The refusal names the ground the server *did* find in that column, so the anchor is simply
        re-pinned to it -- the same "read the height back out of the server's answer" move as
        `_note_surface`. If the report no longer moves the anchor (the same height it already
        holds), the site is not repairable in place, so the base is dropped and the loop anchors a
        fresh one from a new `flat_build_site` scan. Both paths are bounded: one tick to heal, one
        to reset, never the unbroken retry.
        """
        if ok or self.base is None:
            return
        if "NAVIGATION_TARGET_UNSUPPORTED" not in (text or ""):
            return
        args = getattr(action, "args", None) or {}
        bx, by, bz = self.base
        # Only a step aimed at the base anchor itself can repair or invalidate it; a refusal from
        # any other destination is a different problem.
        if args.get("x") != bx or args.get("z") != bz:
            return
        y = perception.parse_ground_height(text or "")
        if y is None:
            return
        if y == by:
            # The server reports the anchor's own height as still unsupported: the site is gone.
            # Drop it so the next tick re-establishes a base on a fresh scan.
            self.base = None
            self.build_site = None
            self._build_site_scanned = None
            return
        self.base = (bx, y, bz)

    def _note_end_fountain(self, action, ok: bool, text: str | None) -> None:
        """Re-pin the `position_end` walk to the ground the server actually found.

        The fountain cell `(0, 64, 0)` is a guess at the arena's centre height; run321's world has
        its ground at y=61 there, so every walk answered `[NAVIGATION_TARGET_UNSUPPORTED] No usable
        footing ... The ground in that column is at y=61` - 108 ticks aimed at air above the
        column. The refusal names the real height, so the next walk stands on ground+1 instead
        (the same read-the-server's-answer-back move as `_note_base`). One tick to heal, then the
        walk proceeds; a world whose ground sits elsewhere heals the same way.
        """
        if ok or action.label != "position_end" or action.tool != "navigate":
            return
        if "NAVIGATION_TARGET_UNSUPPORTED" not in (text or ""):
            return
        y = perception.parse_ground_height(text or "")
        if y is not None:
            self._end_fountain_y = y + 1

    def _release_hole_memory(self, pos: tuple[float, float, float] | None) -> None:
        """Let a pit the terrain refused be tried again once the bot has walked away from it.

        `[DROP_HOLE_UNAVAILABLE]` is the ground's answer at the cell the bot stood on, not the
        run's: run117 got it at it88 in a gravel pocket at (-86, 1, -339) and from then on every
        one of the run's 127 drops went onto open ground, 115 of them picked back up within three
        ticks, while the deepslate the bot dug through a hundred blocks later could have held a pit.
        """
        if not self._drop_hole_blocked or self._drop_hole_cell is None or pos is None:
            return
        dx, dy, dz = (pos[0] - self._drop_hole_cell[0],
                      pos[1] - self._drop_hole_cell[1],
                      pos[2] - self._drop_hole_cell[2])
        if dx * dx + dy * dy + dz * dz > DROP_HOLE_MEMORY * DROP_HOLE_MEMORY:
            self._drop_hole_blocked = False
            self._drop_hole_cell = None

    def _note_drop(self, action, ok: bool, text: str | None, gs=None) -> None:
        """Remember where a `drop_junk` left its junk where it can be gathered back, so the next
        tick walks off it.

        Two facts are kept apart, because only one of them is about the body. A refused pit
        (`[DROP_HOLE_UNAVAILABLE]`) is the ground's answer at the cell the bot stood on, and it
        holds only while the bot is still there (`_release_hole_memory`) -- the drop then goes onto
        open ground, where it still frees the slot. But a drop that lands where the items can be
        walked back over is not finished when the tool returns: it is finished three blocks away.
        That is open ground (the toss falls under the bot's own feet) and, now that the Nether
        digs its pit too, a pit the server could not plug (`[DROP_HOLE_OPEN]` - it dug the cell
        but had no block left to seal it, so the discards lie in an open shaft). A pit it *did*
        plug is closed behind the bot and arms nothing. `drop_open_pending` carries the unfinished
        step until `step_away_drops` closes it.

        The position is recorded on the drop itself rather than read later, because by the time
        the walk-back runs the bot has already started moving off it.
        """
        if action.label != "drop_junk":
            return
        if ok:
            # The toss landed. It needs the walk-off exactly when the items are NOT sealed in a
            # plugged pit: on open ground (the terrain refused a pit, `_drop_hole_blocked`) or in
            # a pit the server dug but could not plug (`[DROP_HOLE_OPEN]` - no block left to seal
            # it, or the plug failed). A plugged pit is closed behind the bot (the server already
            # steps back HOLE_CLEARANCE=3), so it arms nothing.
            open_landing = self._drop_hole_blocked or "DROP_HOLE_OPEN" in (text or "")
            if open_landing and gs is not None and gs.pos is not None:
                self._drop_open_pending = True
                self._drop_pos = (gs.pos[0], gs.pos[1], gs.pos[2])
                self._drop_heading = self._heading
                self._step_away_fails = 0
            return
        if "DROP_HOLE_UNAVAILABLE" in (text or ""):
            self._drop_hole_blocked = True
            self._drop_hole_cell = gs.pos if gs is not None else None

    def _note_drop_undone(self, action, ok: bool, delta: dict,
                         pos: tuple[float, float, float] | None,
                         text: str | None = None) -> None:
        """Count a drop that landed open as one the bot walks back over and that never happened.

        Open means the discards lie where they can be gathered again: on the ground, or in a pit
        the server could not plug (`[DROP_HOLE_OPEN]`). A pit it *did* plug is closed behind the
        bot, so the surplus stays gone. An open drop lands at the bot's own feet, and the walk off
        it ends three blocks away - which is exactly the cell the vein it was working is three
        blocks from. run117 it126 shed 179 cobblestone, 30 tuff and
        eleven other stacks at (-82.7, -19, -363.6), the step off it went three blocks, and the next
        tick walked back and carried all of it: 115 of the run's 125 open drops came back within
        three ticks, and 257 of its 684 ticks went to dropping and walking off.

        The pile is remembered with the amount of each item that went out of the pack. A tick that
        brings at least that much of any of them back near that cell is the pile being hoovered up,
        not the vein being worked: mining two blocks away gains a handful, never the whole stack that
        was just shed. Two of those in a row say the spot cannot be shed at, and `drop_junk` is
        withheld for the same countdown the other guards use so the tick goes to the base chain
        instead - a chest to craft and stand, a bed, the search - and the junk left behind despawns.
        """
        if action.label == "drop_junk":
            if not ok:
                return
            if self._drop_hole_blocked or "DROP_HOLE_OPEN" in (text or ""):
                # Open ground (the terrain refused a pit) or a pit the server could not plug
                # (`[DROP_HOLE_OPEN]`): the discards lie where the bot can walk back over them.
                self._drop_junk_cell = pos
                self._drop_junk_items = {k: -v for k, v in
                                        (delta.get("inventory_delta") or {}).items() if v < 0}
            else:
                # The surplus went into a hole the server plugged: nothing is on the ground to
                # come back, and an earlier pile is stale.
                self._drop_junk_cell = None
                self._drop_junk_items = {}
                self._drop_undone = 0
            return
        if self._drop_junk_cell is None or pos is None:
            return
        dx, dy, dz = (pos[0] - self._drop_junk_cell[0],
                      pos[1] - self._drop_junk_cell[1],
                      pos[2] - self._drop_junk_cell[2])
        if dx * dx + dy * dy + dz * dz > DROP_UNDONE_REACH * DROP_UNDONE_REACH:
            # The bot has left the pile behind: the drop did its job, and the count starts over.
            self._drop_junk_cell = None
            self._drop_junk_items = {}
            self._drop_undone = 0
            return
        gained = {k: v for k, v in (delta.get("inventory_delta") or {}).items() if v > 0}
        if not any(gained.get(item, 0) >= amount for item, amount in self._drop_junk_items.items()):
            return
        self._drop_junk_cell = None
        self._drop_junk_items = {}
        self._drop_undone += 1
        if self._drop_undone < DROP_UNDONE_GIVE_UP:
            return
        self._drop_undone = 0
        self._stuck_off["drop_junk"] = STUCK_COOLDOWN
        self.log.append({"stage": "policy", "reason": "drop_undone_dropped",
                        "label": "drop_junk", "ticks": STUCK_COOLDOWN})

    def _note_heading(self, before, after) -> None:
        """Keep the way the bot last walked, as a unit vector in the horizontal plane.

        Neither the observation nor the server names the bot's facing, but a navigate or a dig
        leaves the body looking the way it went, and an open `drop_junk` tosses that way. A tick
        that moved less than a block keeps the old heading: the drop itself, a craft or a failed
        step do not turn the bot round.
        """
        if before is None or after is None:
            return
        dx, dz = after[0] - before[0], after[2] - before[2]
        length = math.hypot(dx, dz)
        if length >= 1.0:
            self._heading = (dx / length, dz / length)

    def _note_step_away(self, action, ok: bool) -> None:
        """Close the walk-off once the bot has actually made it, so the offer disappears.

        On success the junk is safely off the bot's feet and the latch clears. A refusal keeps
        it: the junk is still there, and dropping the flag would leave the drop unfinished with
        nothing left to finish it. But a step that keeps failing (rough Nether terrain the 3-block
        navigate cannot cross) would wedge the bot on that one candidate forever, so after
        `STEP_AWAY_GIVE_UP` consecutive refusals the walk off is given up and the latch clears -
        the bot moves on, and the junk stays dropped because the bot marches away from it, not
        over it.
        """
        if action.label != "step_away_drops":
            return
        if ok:
            self._drop_open_pending = False
            self._drop_pos = None
            self._step_away_fails = 0
            return
        args = getattr(action, "args", None) or {}
        cell = (args.get("x"), args.get("y"), args.get("z"))
        if all(isinstance(v, int) for v in cell):
            # The next tick picks another standable cell from the same read.
            self._drop_refused.add(cell)
        self._step_away_fails += 1
        if self._step_away_fails >= STEP_AWAY_GIVE_UP:
            self._drop_open_pending = False
            self._drop_pos = None
            self._step_away_fails = 0

    def _note_result(self, action, ok: bool, res=None) -> None:
        """Report one result to the two latches that read its outcome.

        The walk-off is reported both ways: `STEP_AWAY_GIVE_UP` releases the latch inside
        `_note_step_away` on a refusal, and it must actually see the refusals - the call sat
        under the success guard, so a walk-off the terrain refused on every try never reached
        the give-up (live, run81: a cliff top answered `[NAVIGATION_TARGET_UNSUPPORTED]` 470
        times in a row while the latch, the exclusive offer and the run cap burned together).
        `_note_placed` adopts cells the server said were placed, which is a success-only fact.
        """
        self._note_step_away(action, ok)
        if ok:
            self._note_placed(action, res)

    def _note_chest(self, action, ok: bool, text: str | None) -> None:
        """Remember which cell beside the base cannot hold a chest.

        `[PLACE_NO_SUPPORT]` is a property of the cell, not of the attempt: the picker names the
        next candidate and the chain stays open. Live, run188: the base anchor sat on a
        one-block shelf, the layout's own cell answered `[PLACE_NO_SUPPORT]`, and that single
        answer closed the whole chain -- no chest ever stood, the pack pinned at 36/36,
        `mine_diamond` came back `[INVENTORY_FULL]` 42 times, and the run ended in a `wait`
        stall at the base.
        The chain is given up only when the refusal names no cell at all: the server chose the
        spot itself, so the loop has no next candidate to answer with and every retry is another
        refusal on the same tick. Once the picker has no cell left, `_chest_site` is None and the
        chain closes by itself -- the flag is not needed for that.
        """
        if ok or action.label != "place_chest":
            return
        if "PLACE_NO_SUPPORT" not in (text or ""):
            return
        args = getattr(action, "args", None) or {}
        cell = (args.get("x"), args.get("y"), args.get("z"))
        if not all(isinstance(v, int) for v in cell):
            self._chest_blocked = True
            return
        self._overflow_no_support.add(cell)

    def _note_container(self, action, ok: bool, text: str | None) -> None:
        """Track the storage network's fullness, chest by chest.

        The server answers a deposit `[CONTAINER_BATCH_INCOMPLETE] ... Observed item transfers:
        gunpowder 0/2, cobblestone 0/16` when the named chest cannot take what the bot offered
        (live, run79): not a mistake of the action but the cell's storage space running out. The
        relief needs exactly that knowledge per cell -- which chest closed, so the deposit aims
        at the next one, and the network may only grow once every one of them closed. A deposit
        that succeeds into a cell opens it again: the server kept something, or a `withdraw`
        emptied it, and a full-mark that outlives the space under it would grow chests nobody
        asked for.
        """
        if action.tool != "use_container":
            return
        args = getattr(action, "args", None) or {}
        operation = args.get("operation")
        if operation not in ("deposit", "withdraw"):
            return
        cell = (args.get("x"), args.get("y"), args.get("z"))
        if not all(isinstance(v, int) for v in cell):
            return
        # A transfer is the only write the network ever gets, and it is also the moment the
        # server records what the lid now holds. The stock read is throttled by distance (the
        # bot has to walk 16 blocks away before it re-reads), so a bot standing at the chest
        # keeps the contents it believed before the transfer: live, run202 it97-231, `take_stored_food`
        # withdrew three mutton, the ledger wrote the emptied chest, and the loop kept aiming at
        # those three for 134 ticks - 19 `[CONTAINER_BATCH_INCOMPLETE] cooked_mutton 0/3` and 108
        # `wait` ticks at its own base while the pearl wave waited at the lit gate. Any settled
        # transfer, in either direction and whether it landed, makes the next tick read the world
        # again.
        self._stock_read = None
        if operation != "deposit":
            return
        if not ok and "CONTAINER_BATCH_INCOMPLETE" in (text or ""):
            self._chests_full.add(cell)
        elif ok:
            self._chests_full.discard(cell)

    def _note_container_missing(self, action, ok: bool, text: str | None) -> None:
        """A cell the server calls not-a-container is dropped from what the run remembers.

        `[CONTAINER_NOT_PRESENT] The loaded target block is air, ...` is the one answer the
        storage network had no use for: run83 re-adopted its base from a bed a previous run
        left standing and took the chest cell banked beside it on adoption -- four blocks
        away, never checked -- while the world had given that chest up. Four deposits walked
        to the empty space, each answered by the same message, and none of it landed: the
        phantom stayed the deposit's target for the rest of the run, `stow_surplus` walked
        its ticks empty and `take_stored_food` would have done the same to the provisions
        believed to stand there. What the server names cannot stand: the cell leaves the
        network, the provisions believed in it leave with it, and the storage chain places a
        chest again -- adoption is not special-cased, the next phantom dies the same first
        death. A station cell whose block is gone is no station either.

        Only a block that is not what the cell was remembered as says the station is gone. The
        same code also names a block that stands and is merely refused: run49 answered every
        furnace drain `... is furnace, not a supported location-owned container` 119 times, a
        real furnace a server without furnace support could not open. Forgetting that one
        brought it straight back through `_adopt_homebase` with its occupied flag wiped, and
        the cook and the drain refused each other in turn; it stays, and the stuck guard drops
        the drain as before. A message that names no block is the server's word alone.
        """
        if ok or "CONTAINER_NOT_PRESENT" not in (text or ""):
            return
        args = getattr(action, "args", None) or {}
        cell = (args.get("x"), args.get("y"), args.get("z"))
        if not all(isinstance(v, int) for v in cell):
            return
        found = _FOUND_BLOCK_RE.search(text or "")
        block = found.group(1) if found else None
        if block is None or block not in _CHEST_BLOCKS:
            self._forget_chest_cell(cell)
        if (self.furnace_pos is not None and tuple(self.furnace_pos) == cell
                and block != "furnace"):
            self.furnace_pos = None
            self._furnace_contents = {}
            self._furnace_occupied = False
        if (self.smoker_pos is not None and tuple(self.smoker_pos) == cell
                and block != "smoker"):
            self.smoker_pos = None

    def _forget_chest_cell(self, cell: tuple) -> None:
        """Drop one cell from the storage network, with the provisions believed in it."""
        if self.chest_pos is not None and tuple(self.chest_pos) == cell:
            self.chest_pos = None
        if cell in {tuple(c) for c in self._extra_chests}:
            self._extra_chests = [c for c in self._extra_chests if tuple(c) != cell]
        self._chests_full.discard(cell)
        stores = [s for s in self._banked_stores if tuple(s[0]) != cell]
        if len(stores) != len(self._banked_stores):
            self._banked_stores = tuple(stores)
            banked: dict[str, int] = {}
            for _, name, count in stores:
                banked[name] = banked.get(name, 0) + count
            self.banked = banked

    def _note_chest_lid(self, action, ok: bool, text: str | None) -> None:
        """Remember the block sitting on the base chest's lid, so `stow_surplus` digs it.

        `[CHEST_BLOCKED]` says an opaque full cube stands directly above the chest and its lid
        cannot open (`perception.parse_block_above` names that cell). It is a property of the
        block, not of the attempt, so the cell is remembered and the deposit's own resolve digs
        it clear before opening again. Cleared on any `stow_surplus` success -- the dig, or the
        deposit that follows it -- so the dig runs once and the chest is then opened.
        """
        if action.label != "stow_surplus":
            return
        if ok:
            self._chest_above = None
            self._chest_above_name = None
            return
        cell = perception.parse_block_above(text or "")
        if cell is not None:
            self._chest_above = cell
            name = perception.parse_chest_blocker_name(text or "")
            if name is not None:
                self._chest_above_name = name

    def _note_nether_hop(self, action, ok: bool, text: str | None) -> None:
        """Count a hop toward the Nether exit that the ground refused.

        A hop the ground refuses leaves the body exactly where it was, so the next tick aims at the
        same air and gets the same answer (live, run149: sixteen `[NAVIGATION_TARGET_UNSUPPORTED]`
        on one 120 m hop, "no ground was found within 64 blocks below it"). Counting the repeats is
        what lets `_exit_hop` halve the aim; a hop that walked, or one a reflex held the body
        through (`[HOSTILE_CONTACT]`, `[NAVIGATION_STOPPED] repeated_movement_failure`), says
        nothing about the hop and clears the count.

        The pathfinder exhausting its budget is a refusal of the hop as well: `[NAVIGATION_STOPPED]
        ... no path or usable partial route found ... visited 97705 nodes` is the 2000 ms search
        giving up on a 120 m walk through sparse Nether ground (live, run210 it339-342: three of
        them in a row, the body drifting 23 blocks between attempts). That one is keyed on the hop
        rather than the cell, because the drift moves the aim every tick while the hop stays the
        same length - counting cells would reset the streak each tick and the hop would never
        shrink. `enter_nether_portal` answers the same way when the frame stands a ravine above the
        body (`[PORTAL_STOPPED]`, run210 it518-520), so the crossing counts too: it is the exit walk
        being refused, and `_exit_climb` shrinks on the same counter.
        """
        if action.label != "leave_nether":
            return
        if ok:
            self._nether_hop = (None, 0)
            return
        text = text or ""
        footing = "NAVIGATION_TARGET_UNSUPPORTED" in text
        unreachable = (("NAVIGATION_STOPPED" in text or "PORTAL_STOPPED" in text)
                       and ("no path" in text or "no usable route" in text))
        if not (footing or unreachable):
            return
        args = getattr(action, "args", None) or {}
        key = (args.get("x"), args.get("z")) if footing else "hop"
        if key == self._nether_hop[0]:
            self._nether_hop = (key, self._nether_hop[1] + 1)
        else:
            self._nether_hop = (key, 1)

    def _note_furnace(self, action, ok: bool, text: str | None, res=None) -> None:
        """Give up a base furnace the loop can no longer use, so cooking falls back to a
        temporary workstation.

        Two refusals mean the standing furnace is finished. `[PLACE_NO_SUPPORT]` on the
        `place_furnace` itself: no solid block touches the cell beside the base. That is one cell,
        not the ground under the whole base, so the attempt after it names no coordinates and the
        server picks a supported cell; only when that one is refused too is the furnace given up.
        `[FURNACE_NOT_EMPTY]` on a `smelt_item`: the furnace still holds output, which
        used to be the end of that cell too - no MCP tool could open a furnace, so the loop dropped
        the cell and cooked in a carried one instead (live, run26: a completed cook at a full pack
        left its output behind and every `cook_food` after answered the same refusal).

        The server now opens a furnace for `use_container inspect` and `withdraw`, so that refusal
        is no longer fatal: `collect_smelted` empties the furnace and the cook retries. The cell is
        only dropped when the drain itself is refused, which is the case no retry can fix.
        """
        if ok:
            if action.label == "collect_smelted" and action.tool == "use_container":
                if (getattr(action, "args", None) or {}).get("operation") == "inspect":
                    # The look is how the loop learns what is in there. Treating it as a finished
                    # drain threw that away and cleared the occupied flag, so the next tick cooked
                    # into a furnace the loop believed empty and met the same refusal again.
                    contents = perception.parse_furnace_contents(getattr(res, "data", None))
                    self._furnace_contents = contents
                    self._furnace_occupied = bool(contents)
                else:
                    self._furnace_contents = {}
                    self._furnace_occupied = False
            return
        text = text or ""
        if action.label == "collect_smelted" and "CONTAINER_OPERATION_UNSUPPORTED" in text:
            # A server without furnace support: back to cooking in a carried furnace.
            self._furnace_blocked = True
            self.furnace_pos = None
            return
        if action.label == "place_furnace":
            if "PLACE_NO_SUPPORT" in text:
                if {"x", "y", "z"} <= set(getattr(action, "args", None) or {}):
                    # One cell has no footing, which is not the same as the base holding no
                    # furnace at all: the next attempt names no cell and the server stands it on
                    # the nearest supported one (live, runs 86, 99, 103-110, 148, 149: a single
                    # refusal at (-160, 76, -73) closed the base oven for the whole run).
                    self._furnace_site_refused = True
                else:
                    self._furnace_blocked = True
            return
        if action.tool == "smelt_item" and "FURNACE_NOT_EMPTY" in text:
            # Not the end of the cell: flag that it is occupied so `collect_smelted` drains it.
            self._furnace_occupied = True

    def _note_place(self, action, ok: bool, text: str | None) -> None:
        """Remember the cell a placement was refused at, and the cells that cannot be cleared.

        `[PLACE_TARGET_OCCUPIED]` names that cell (`place_block` args): the block standing there
        is the whole cause, and only digging that exact cell lets the placement land. Live,
        from-zero run: the cell beside the base held `grass_block` and `place_chest` answered
        the code on every tick. `make_room` reads the cell back out of the GameState.

        A block the movement policy will not break is a different answer: digging it is not on
        offer, so the cell leaves the candidate list instead of being named again. Live, run154
        it125-162: the gate bed lay on the chest's own cell, `place_chest` refused there six times
        and `make_room` twice answered `movement policy prohibits breaking this block` - twelve
        ticks on a bed the run needs where it stands.
        """
        args = getattr(action, "args", None) or {}
        cell = (args.get("x"), args.get("y"), args.get("z"))
        if not ok and "PLACE_TARGET_OCCUPIED" in (text or "") and all(
                isinstance(v, int) for v in cell):
            self._blocked_cell = cell
            found = _OCCUPIED_BLOCK_RE.search(text or "")
            if found and found.group(1) in UNDIGGABLE_BLOCKS:
                # The block in the cell is one the dig cannot remove: the next chest goes to the
                # next candidate, and `make_room` is not sent to dig what it cannot dig.
                self._placement_refused.add(cell)
                self._blocked_cell = None
            return
        if not ok and action.label == "make_room":
            # The dig itself was refused at a named cell: that cell cannot be cleared, so the
            # picker never names it again.
            for x, y, z in _REFUSED_CELL_RE.findall(text or ""):
                self._placement_refused.add((int(x), int(y), int(z)))
            return
        if ok and action.label == "make_room":
            # The pocket that dug that cell succeeded: the next tick the placement retries (see
            # `_unblock_done`), so the cell no longer needs digging.
            self._blocked_cell = None

    def _note_recover(self, gs, action, ok: bool, text: str | None) -> None:
        """Write off a death site once a recovery there reports the drops are gone.

        `pick_up_items(recover_death_items)` answers `[NO_MATCHING_ITEMS]` when it reaches the
        death site and its 16 m scan finds nothing left to pick up (the stack despawned, burnt,
        or never existed): a definitive answer, not a transient one, since the walk already
        happened. `_can_recover` keeps offering the walk for the whole window regardless, so the
        reaction owns every tick and the bot stands at the site until the window expires -- and a
        fresh death resets the window. Live, run14: 40 + 77 ticks burned in two such loops, over
        half the run, and the second only ended when the 300 s window ran out. Remembering the
        cell drops the offer at once; a later death elsewhere is a different cell, still walked.
        A site the walk cannot reach is written off once `RECOVER_UNREACHABLE_REPEATS` walks to
        it in a row were refused that way.
        """
        if action.label != "recover_drops":
            return
        if ok or gs.death_pos is None:
            self._recover_unreachable = (None, 0)
            return
        cell = _cell(gs.death_pos)
        if RECOVER_UNREACHABLE_CODE in (text or ""):
            # One unreachable walk can be a mob in the way or a door the next tick opens; the
            # same cell refused again and again is terrain. run90 asked 231 times from one spot
            # (182.5, 72, 179.5) for a site 50 m off until the death record went stale.
            last, reps = self._recover_unreachable
            reps = reps + 1 if last == cell else 1
            self._recover_unreachable = (cell, reps)
            if reps >= RECOVER_UNREACHABLE_REPEATS:
                self._recover_written_off.add(cell)
            return
        # A walk the reflex interrupted (`[HOSTILE_CONTACT]`, the body held) says nothing about
        # the route either way, so it leaves the count where it was.
        if any(code in (text or "") for code in RECOVER_FINAL_CODES):
            self._recover_written_off.add(cell)

    def _note_boxed(self, gs, action, ok: bool, text: str | None,
                    res=None, delta: dict | None = None) -> None:
        """Count the walks refused from one cell because the bot is shut in (`shut_in`).

        Any label counts: whatever walks fails the same way from a pocket. The body leaving the
        cell, or a walk whose `no path` search ran far, starts over; a step that works where it
        stands (a craft, a meal, a pickup, or a tick the reflex interrupted) says nothing about
        the pocket and leaves the count as it was. A `dig_out` that broke blocks leaves the count
        one short, so a single further refusal from the same cell digs the next side at once
        instead of after three more failed walks. A `dig_out` that broke nothing -- every cell it
        was asked to clear already air -- changes the pocket no more than the refusal before it,
        so the first one keeps the count and the tunnel keeps the tick (live, run228 it321-326:
        three `ok` digs with `dug: 0` each handed the tick back to a walk that refused again,
        every other tick a refusal). But a second no-op in a row proves a second face open: open
        air is no sealed pocket, and the latch drops for the rest of the ladder (live, run304
        it149-152: four no-ops from a perch over lava, the next side the bot's own footing).

        `gs` is the state *after* the action, and it has to be: the refusal names the cell the
        pathfinder started from, which is where the body ended up, not where the tick began.
        Read against the pre-action cell, a walk that moved first and failed at its destination
        does not look shut in at all. run95 it125 walked 105 m and 52 blocks up, was refused with
        `visited 1 nodes` at -216,-2,-367, and the count stayed at 0 because the tick had begun
        far away. `ok` resets nothing in place either: the very next tick recovered drops in the
        same buried cell, and that success would have wiped the one refusal already counted.
        """
        if gs.pos is None:
            return
        cell = _cell(gs.pos)
        if cell != self._air_cell:
            # The air proofs belong to the cell they were dug from: the body moving off is new
            # ground, and the set starts empty there (run324).
            self._air_cell = cell
            self._air_cells = frozenset()
        last, reps = self._boxed
        if action.label == "dig_out":
            if ok:
                self._dig_out_tries += 1
                if _dig_changed_world(res, delta):
                    self._dig_out_noops = 0
                    self._boxed = (cell, BOXED_REPEATS - 1)
                else:
                    self._dig_out_noops += 1
                    # `dug: 0` proves every cell the dig asked for is air: remember them so the
                    # resolver turns to the next side instead of re-digging the same openness
                    # (run324 it264-265).
                    self._air_cells = self._air_cells | _dig_cells(action)
                    if self._dig_out_noops >= DIG_OUT_NOOP_RELEASE:
                        # Two digs in a row came back air: the faces they cleared are open, the
                        # pocket is no sealed box, and the refusals that raised the latch are no
                        # seal this step can answer. The latch drops -- the count to zero, the
                        # cell remembered, the tried-sides count kept -- and the walks get the
                        # tick; a refusal from the same cell climbs the count back up without
                        # starting the sides over.
                        self._boxed = (cell, 0)
                        self._dig_out_noops = 0
                    elif self._dig_out_tries >= DIG_OUT_MAX_TRIES:
                        # Every side tried round and none broke anything: the pocket cannot be dug
                        # out of from here, the same release a refused dig gives.
                        self._boxed = (None, 0)
                        self._dig_out_tries = 0
                        self._dig_out_noops = 0
                    else:
                        self._boxed = (cell, BOXED_REPEATS)
                return
            # A dig_out that could not even start -- `[BUILD_INCOMPLETE] ... no path found after
            # 0 ms; visited 1 node` -- means the build reach cannot touch *this* side's cells from
            # the perch the bot stands on. Turn to the next side on the refusal too, not only on a
            # dig that went through: otherwise one unreachable wall is dug at forever, with
            # `dig_out_try` frozen at the side it started on (live run101 it6-181, 176 refusals at
            # the same east cells from a fractional-y perch on the old world's leftover frame).
            self._dig_out_tries += 1
            if self._dig_out_tries >= DIG_OUT_MAX_TRIES:
                # Every side tried round and none would give: the pocket cannot be dug out of from
                # here. Drop the latch so the tick stops going to `dig_out` alone and the shut-in
                # ladder and System 2 get to try something else, rather than the run spending its
                # whole budget on a tunnel the build reach refuses.
                self._boxed = (None, 0)
                self._dig_out_tries = 0
                self._dig_out_noops = 0
            else:
                self._boxed = (cell, reps)
            return
        # Any other tick says nothing about the dig faces: the streak of no-op digs starts over.
        self._dig_out_noops = 0
        if cell != last:
            reps = 0
            self._boxed = (None, 0)
            self._dig_out_tries = 0
        if ok:
            if action.label == "make_room" and not _dig_changed_world(res, delta):
                # A pocket that cleared nothing proved its cells air, same as a no-op `dig_out`
                # (run324 it259-267: the same four cells dug three times over).
                self._air_cells = self._air_cells | _dig_cells(action)
            return
        if shut_in(text, gs.pos) or "repeated_movement_failure" in (text or ""):
            # `repeated_movement_failure` is the body not moving on a re-issued route: the bot is
            # physically enclosed, the same shut-in as a short `no path` search but reported with
            # no node count for `shut_in` to read. It counts as `blocked_by_surroundings` too, so
            # the unblock ladder (`make_room`, then `explore`) answers it first -- but neither a
            # feet pocket nor another walk frees a bot walled in on every side (live, run96: 100
            # `explore` from one spawn cell in birch logs and leaves, never a step, the ladder
            # cycling make_room/explore the whole run). Counting it toward the tunnel lets
            # `dig_out` take over once the ladder has proven it cannot, and carve a way out. Left
            # out of the `elif` below, which would otherwise read its `[NAVIGATION_STOPPED]` code
            # and reset the count on the very refusal that should raise it.
            self._boxed = (cell, reps + 1)
        elif _fail_code(text) == "NAVIGATION_STOPPED" or "no path found" in (text or ""):
            self._boxed = (None, 0)

    def _note_stow_blocked(self, action, ok: bool, text: str) -> None:
        """Only the server's full message blocks the deposit as relief.

        A failed deposit was enough once, whatever the reason said on it: a single
        `[HOSTILE_CONTACT]` off the walk, or a lid dig interrupted by combat, kept the loop
        dropping what a chest standing right there could have stored. The full message blocks
        -- and a deposit that works again opens the relief.
        """
        if action.label != "stow_surplus":
            return
        if ok:
            self._stow_blocked = False
        elif "CONTAINER_BATCH_INCOMPLETE" in text:
            self._stow_blocked = True

    def _note_bed(self, action, ok: bool, res=None, before=None) -> None:
        """Remember the bed cell the `sleep` server used, and forget one taken out of the world.

        The bed block *is* the respawn point, and it is the only place the server ever names it:
        `view_status` carries no spawn field and the bot's SQLite has no respawn table, so the
        `sleep` response's `bedPosition` is the whole read. It comes back on a failed sleep too --
        the cell the server tried to click -- which is exactly what the reach step needs next tick.
        A `take_bed` that succeeded removed the bed, so a cell remembered against it would keep
        `_bed_at_base` true over an empty space.

        But `take_bed` collects the *nearest* standing bed, and a leftover from an earlier run
        taken 180 m off base is not the gate bed: forgetting the latch for it drops
        `bed_at_base` for a tick over a bed that still stands (live, run228 it304-305). The
        latch is only cleared when the bed the scan saw nearest is the remembered one, or when
        the scan saw no bed at all and the cell cannot be told apart.
        """
        if action.label == "take_bed" and ok:
            if self.bed_pos is not None:
                hits = (before.resources.get("white_bed") or []) if before is not None else []
                nearest = min(hits, key=lambda h: h.distance) if hits else None
                if nearest is None or (abs(nearest.x - self.bed_pos[0]) <= 1
                                       and abs(nearest.z - self.bed_pos[2]) <= 1):
                    self.bed_pos = None
            return
        if action.label != "place_bed" or action.tool != "sleep":
            return
        bed = _find(getattr(res, "data", None), "bedPosition")
        if isinstance(bed, dict) and all(isinstance(bed.get(k), int) for k in ("x", "y", "z")):
            self.bed_pos = (bed["x"], bed["y"], bed["z"])

    def _note_placed(self, action, res=None) -> None:
        """Remember the cell of a placement that just succeeded.

        `establish_base` reports the surface cell through its navigate target; the base anchor
        is the ground block under the feet it walked to. `place_chest` names the cell it placed
        into, remembered so `use_container` can reach it later -- and since run79 the second
        chest of the network names *its* cell with the same label: `chest_pos` keeps the main
        one (the blaze powder bank at the portal and the lid dig hang on it), the new cell joins
        the overflow a deposit can look for room in. A chest just stood is by definition roomy;
        any full-mark on its cell is now history. The furnace and the smoker latch on their
        placement's own success, the same shape: a station that answered
        `[PLACE_TARGET_OCCUPIED]` is not standing, and a remembered cell that is not there would
        send every later cook to an empty space. A cell the server does not know yet names no
        coordinates: the `surface_up` probe `navigate {x,z}` names the column, not the cell --
        run85's first probe that found an unambiguous surface and walked, met a guard that
        checked only `x` and died on `KeyError: 'y'` in `verify`, the whole run with it. A
        coordinate-less `place_block` is the other kind of unnamed cell: the server chose it, and
        the placement evidence in the result is what names it.
        """
        args = action.args or {}
        if not {"x", "y", "z"} <= set(args):
            if action.label in ("place_furnace", "place_smoker"):
                placement = _find(getattr(res, "data", None), "placement")
                target = placement.get("target") if isinstance(placement, dict) else None
                if isinstance(target, dict) and all(isinstance(target.get(k), int)
                                                    for k in ("x", "y", "z")):
                    cell = (target["x"], target["y"], target["z"])
                    if action.label == "place_furnace":
                        self.furnace_pos = cell
                    else:
                        self.smoker_pos = cell
            return
        cell = (int(args["x"]), int(args["y"]), int(args["z"]))
        if action.label == "establish_base":
            self.base = (cell[0], cell[1] - 1, cell[2])
        elif action.label == "place_chest":
            if self.chest_pos is None:
                self.chest_pos = cell
            elif cell != self.chest_pos and cell not in self._extra_chests:
                self._extra_chests.append(cell)
            self._chests_full.discard(cell)
        elif action.label == "place_furnace":
            self.furnace_pos = cell
        elif action.label == "place_smoker":
            self.smoker_pos = cell

    async def _verify(self, state: AgentState) -> dict:
        before = state["before"]
        action = state["action"]
        res = state["result"]
        # Remember a surroundings block so the next tick changes the surroundings before
        # retrying it (see `_note_block` for the clearing rule).
        _ok = getattr(res, "ok", False)
        _text = getattr(res, "text", "")
        self._note_block(action.label, _ok, _text)
        self._note_pour(action, _ok, _text)
        self._note_stance(action, _ok, _text, res)
        self._note_rescue(action, _ok, _text)
        self._note_lava_walk(action, _ok)
        self._note_base(action, _ok, _text)
        self._note_end_fountain(action, _ok, _text)
        self._note_drop(action, _ok, _text, before)
        self._note_chest(action, _ok, _text)
        self._note_chest_lid(action, _ok, _text)
        self._note_container(action, _ok, _text)
        self._note_container_missing(action, _ok, _text)
        self._note_furnace(action, _ok, _text, res)
        self._note_nether_hop(action, _ok, _text)
        self._note_explore(action, _ok, _text)
        self._note_frame_cells(action, _ok, _text)
        self._note_place(action, _ok, _text)
        self._note_bed(action, _ok, res, before)
        self._note_recover(before, action, _ok, _text)
        # Opened before the action runs: the rescue has to be down on the *next* tick, while the
        # crossing settles and the teleport fires.
        self._note_crossing(action, _text)
        self._note_stow_blocked(action, _ok, _text)
        self._note_result(action, _ok, res)
        await self._hold_wait(action, _ok)
        after = await self._observe()
        delta = vmod.diff(before, after)
        # A march that reached no new ground is not progress even when the body covered metres:
        # `explore_frontier` reports the chunks it expanded (or the biome it entered), and a
        # route-stopped leg between two ledges walks 17 blocks with `expandedChunks: 0` (live,
        # run260 it198-203). Without the server's own count a 17-block bounce read as progress,
        # which reset the stuck guard and told the observer never to call the loop a loop.
        if action.label in ("explore", "search_enderman"):
            reached = vmod.exploration_reached(_find(getattr(res, "data", None), "explored"))
            if reached is not None:
                delta["explore_reached"] = reached
        # After the observation, not before: the `no path found` refusal names the cell the walk
        # started from, which is where the action left the body (see `_note_boxed`).
        self._note_boxed(after, action, _ok, _text, res, delta)
        self._note_dead_end(after, action, _ok, _text)
        self._note_heading(before.pos, after.pos)
        # `surface_up` answers itself through the position it lands on (a resolved probe) or
        # through the height the server names when it refuses to guess (an ambiguous column);
        # both are read here, after the observation, and gate `establish_base` next tick.
        self._note_surface(action, _ok, _text, after.pos)
        await self._rearm_policy(after)
        self._note_held(res, before, after)
        self._note_lava_tries(action, delta)
        busy_owner = self._note_body_busy(action, res)
        if busy_owner is not None:
            await self._hold_body_busy()
        self._note_hurt(before, after)
        self._note_drop_undone(action, _ok, delta, after.pos, _text)
        self._note_build(action, _ok, delta)
        self._note_gate_lit(action, _ok, delta)
        self._note_stow(action, _ok, delta)
        self._note_take_powder(action, _ok, _text, delta)
        self._note_locate(action, _ok, res)
        self._note_frame_tunnel(action, _ok, res)
        self._note_drained(res)
        self._note_barter(action, _ok)
        self._note_portal(action, _ok, delta, res)
        self._note_sleep_stronghold(action, _ok, delta, res)
        self._note_end_crossing(action, _ok, _text)
        self._note_end_entered(after)
        self._note_dragon(action, _ok, res)
        self._note_landmark(action, delta, after)
        progressed = vmod.progressed(action.label, delta, _ok)
        self._track_stuck(action.label, _ok, _text, progressed, delta)
        # After the stuck guard: it owns the countdown and the offer window, and a wandering
        # action is not a refusal, so the two runs of counts do not disturb each other.
        self._track_wander(action.label, res, after, delta)
        self._track_idle(action.label, delta)
        self._track_orbit(action.label, delta, after.pos)
        self._note_lava_seen(after)
        self._track_bounce(action.label, delta, after.pos)
        self._refresh_after(after)
        record = {
            "stage": "action",
            "iteration": state.get("iteration", 0),
            "state": before.as_state(),
            "narrative": before.narrative(),
            "candidates": state["decision"].candidates,
            "label": action.label,
            "tool": action.tool,
            # The cell the action aimed at. Without it a walk loop is only visible as a position
            # ping-pong, never as the target the brain kept choosing (live, run145: 79 ticks of
            # `approach_lava` between two stances, and the log said nothing about which cells).
            "args": action.args or {},
            "escalated": state.get("escalated", False),
            "ok": bool(getattr(res, "ok", False)),
            "status": getattr(res, "status", None),
            "text": (getattr(res, "text", "") or "")[:400],
            "delta": delta,
            "progressed": progressed,
            "answers": _chosen(getattr(state["decision"], "answers", {})),
        }
        if state.get("observer_forced"):
            # This tick ran the observer's `better` alternative, not Laya's pick. Named in the
            # record so the report counts observer overrides apart from Laya's own choices and the
            # System-2 escalations (which carry `escalated`).
            record["observer_forced"] = state["observer_forced"]
        if busy_owner is not None:
            # The tick the server refused because a reflex owns the body. Named in the record so
            # the report can count them: the text carries no bracketed code, and `refusals` reads
            # codes only (run171: 23 of these were invisible to every counter but the raw text).
            record["body_busy"] = busy_owner
        if state["decision"].note:
            # The danger band rewriting a gate `yes` shows here, so the run log does not read as
            # "the gate said yes and the bot worked anyway" without a reason.
            record["note"] = state["decision"].note
        blocked = portal_lighting_blockers(before)
        if blocked:
            # Why `light_portal` is not on the candidate list this tick. The observer reasons toward
            # the phase end state (a lit gate) but sees only the candidates; without this it reads a
            # deliberately gated milestone as a loop and demands lighting the planner refuses. Named
            # here, the observer points at the candidate that clears the blocker instead.
            record["blocked_goal"] = {"action": "light_portal", "needs": blocked}
        target = getattr(state["decision"], "target", None)
        if target is not None:
            record["target"] = getattr(target, "label", str(target))
            meta = getattr(state["decision"], "target_meta", None)
            if meta:
                record["target_meta"] = meta
        self.log.append(record)
        self.history.append(record)
        await self._run_observer(record)
        iteration = state.get("iteration", 0) + 1
        stop = self._stop_state(after, iteration)
        # The phase boundary is written after the tick's facts are folded in, and never while the
        # body is still held by a reflex: a held tick ran nothing, and a note is a foreground call.
        if stop["done"]:
            await self._write_checkpoint(after, f"run end at iteration {iteration}")
        elif getattr(res, "status", None) != "held":
            await self._maybe_checkpoint(after, iteration)
        return {"before": after, "iteration": iteration, **stop}

    async def _rearm_policy(self, gs) -> None:
        """The server restores default policy on death and on a dimension change; re-arm for both.

        A death is told apart by its server timestamp, not by its age. run90 died ten times,
        six of them within six minutes at night, and the old age window (re-arm only once a death
        is over 120 s old) re-applied the policy for three: a death 34 s after the last one found
        it still disarmed, and the bot fought zombies naked on the server's default. A death
        first seen when it is already old (the run's start, after a restart) is noted, not
        answered: the policy the run applied at its start already stands over it.

        The same reset happens when the body changes dimension, and no death has to occur for it.
        Live, run119: the portal crossing at it217 read `Death or dimension change; defaults
        restored` - `engage_min_health` back to 12, `hostile_avoidance_multiplier` back to 1, raw
        food back to `emergency_only` - and nothing re-armed it, so the ticks that followed at a
        blaze spawner were reflex evasions with `hunt_blaze` never offered. The first tick of a run
        is not a crossing: whatever dimension the bot starts in, the policy the run applied at its
        start already stands there.
        """
        key = getattr(gs, "last_death_at", None)
        age = getattr(gs, "last_death_age_s", None)
        if key is not None and age is not None and key != self._death_seen:
            self._death_seen = key
            if age <= DEATH_REAPPLY_AGE_S:
                summary = await survival.apply_policy(self.mcp, "re-apply after death")
                self.log.append({"stage": "policy", "reason": "death", "summary": summary})

        dim = str(gs.dimension or "").lower()
        if not dim:
            return
        if self._policy_dim is None:
            self._policy_dim = dim
            return
        if dim != self._policy_dim:
            self._policy_dim = dim
            summary = await survival.apply_policy(self.mcp, f"re-apply after crossing to {dim}")
            self.log.append({"stage": "policy", "reason": "dimension_policy_reapplied",
                            "dimension": dim, "summary": summary})

    def _after_guard(self, state: AgentState) -> str:
        return "execute" if state.get("action") is not None else "defer"

    def _route(self, state: AgentState) -> str:
        return END if state.get("done") else "decide"

    def _build(self):
        graph = StateGraph(AgentState)
        graph.add_node("perceive", self._perceive)
        graph.add_node("decide", self._decide)
        graph.add_node("guard", self._guard)
        graph.add_node("execute", self._execute)
        graph.add_node("defer", self._defer)
        graph.add_node("verify", self._verify)
        graph.set_entry_point("perceive")
        graph.add_edge("perceive", "decide")
        graph.add_edge("decide", "guard")
        graph.add_conditional_edges("guard", self._after_guard,
                                    {"execute": "execute", "defer": "defer"})
        graph.add_edge("execute", "verify")
        graph.add_conditional_edges("verify", self._route, {"decide": "decide", END: END})
        graph.add_conditional_edges("defer", self._route, {"decide": "decide", END: END})
        return graph.compile(checkpointer=MemorySaver())

    async def run(self) -> dict:
        config = {
            "configurable": {"thread_id": "mlaya"},
            "recursion_limit": 6 * self.settings.loop.max_iterations + 10,
        }
        return await self.graph.ainvoke({}, config)
