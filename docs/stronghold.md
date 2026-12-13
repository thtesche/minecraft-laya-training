# Stronghold phase (the step after the Nether haul)

Status: **implemented and live** — the `actions` package split landed first (behaviour-preserving,
`f09edd4`), then the stronghold chain on top of it (`34079f5`); the suite is 1573 green
(2026-11-05). `PHASE_STRONGHOLD` has its real trigger in `phase_persona` (see Perception), the
re-supply after shattered eyes is demand-sized, and the phase now runs **past** the activation: the
run ends with a respawn bed beside the frame and one sleep in it (see *The bed phase after the
portal fires*).

Scope of this phase, as the user set it: **gather eyes of ender, navigate to the stronghold and
remember it, activate the end portal, and top up blaze rods from the Nether only if needed**, then
pin the respawn at the frame. Entering the End and the dragon fight are Phase 5: implemented in
`src/mlaya/actions/end.py` and documented in
[`architecture.md`](architecture.md#phase-5--the-end-and-the-dragon-2026-11-08-71c9b63) — not yet
walked live.

Live status: the chain has been walked for real — runs 179–184 reached and filled the frame, run186
laid and clicked the bed beside it (it9, it11) and then looped: `take_bed` collected the bed back
into the pack (it10, it12) and `go_home` followed, with the goal already counted as reached
(`1ed5b7a` closed that). run187 banked the powder (it540) but hit the 600-iteration limit before
the trek to the fortress began. The bed phase is therefore implemented, exercised in a live world
and covered by tests, but no run has yet finished it end to end from an empty world.

## What the mine-ai server already does for us

Unlike the boat transport, the hard client mechanics are server tools — the agent only filters
valid options and books the call, exactly as everywhere else:

| User step | Server tool | What the tool handles itself |
|---|---|---|
| navigate to the stronghold, remember it | `locate_stronghold` | two phases: `estimate` saves an eye-of-ender triangulation and returns the approximate distance and recommended dragon-fight supplies **without travelling**; `locate` reuses the same `search_id`, travels there, refines with a local throw and confirms the loaded `end_portal_frame` blocks. Recovers dropped eyes; shattered eyes do not invalidate the bearing. The `search_id` is durable per bot+world and survives cancellation and restart. |
| activate the stronghold | `activate_portal` | validates the whole end_portal frame, fills the missing sockets from carried `ender_eye`, confirms every interior portal block, skips filled sockets and already-active portals (so a repeat after cancellation resumes). |
| (later) enter the End | `enter_end_portal` | requires a personal respawn bed within `respawn_within` (default 128) confirmed through this session's `sleep`; `allow_distant_respawn` bypasses only that guard. |

So the agent's work is procurement (eyes) + the phase/candidates/resolve wiring + the goal + the
durable latches — no new navigation or triangulation code.

## The resource that is actually new: ender pearls

An **eye of ender = 1 ender pearl + 1 blaze powder** (`craft_item ender_eye`). The arithmetic for a
target of **16 eyes** (12 to activate + a buffer for throws and for sockets that may be missing an
eye; each socket has a 10% chance of generating pre-filled, but 16 is the safe upper bound):

| Need | Count | Source | Already covered? |
|---|---|---|---|
| Eyes of ender | ≈16 | `craft_item ender_eye` | — |
| Blaze powder | 16 | one blaze rod → two powder | **yes** — the Nether expedition already banks 18 powder (`BLAZE_POWDER`), 2 to spare. The powder is *withdrawn from the gate chest* for crafting; a second Nether trip is only needed if the stock was lost. |
| Ender pearls | 16 | endermen (`collect_mob_drop enderman → ender_pearl`); enderman is already in `HOSTILE_HUNTS`. Overworld at night, or the Nether. | **no** — the one genuinely new chain. |

### Pearls from piglin barter (added 2026-10-28)

The server exposes `barter(piglin_id, item_name, count, gold_budget)`: the bot walks to a loaded
**adult** piglin and offers gold ingots one at a time until the requested net gain is in the pack or
the budget is spent. That is the route the user asked for, and it is now the pearl source the
expedition aims at: the reserve is dug in the lull before a pearl wave, smelted at the base furnace
(there is no coal to smelt with down there), carried through the gate as ingots, and traded in that
same wave - `leave_nether` only takes the tick once the pearl budget is spent or the roam is out of
ground to cover.

The arithmetic the reserve is sized against is unforgiving. A piglin rolls once per ingot, the pearl
entry of that roll is about 2% for a stack of 2-4, so a barter nets roughly **0.06 pearls per ingot**
and sixteen pearls costs on the order of **250 ingots**. `GOLD_BARTER_RESERVE` (16) is therefore a
first experiment, not a supply: it buys about one pearl. The enderman hunt stays as the fallback for
whatever the gold cannot pay for.

Two things the implementation had to learn: `barter` demands an exact loaded adult `entityId`, which
`nearby.mobs` rows carry under `nearest` (perception now keeps those ids in `GameState.piglins`,
adults only - the server refuses a baby), and a piglin has to be within `BARTER_PIGLIN_RANGE` (32 m)
for the trade to be worth a walk, because `barter` navigates to the piglin itself. Beyond that range
the bot marches the frontier instead of chasing one mob - the same off-base drift that stalled the
Overworld pearl hunt (run110).

The reserve is deliberately *not* part of the crossing gate: `_gold_reserve_steps` rides on top of
`_all_nether_prep_steps` rather than inside it, so a bot short of barter gold still walks through the
gate. The helmet is the piglin pass; the reserve is only the pearl budget.

And the route is capped: `BARTER_MAX_ATTEMPTS` (2) barter calls per run, counted by
`graph._note_barter` and read by `_gold_reserve_short` and `_barter_pearls_wanted`. Without the cap
the lull would keep digging gold for a trade that keeps missing until the run ran out of
iterations; once the cap is reached the enderman hunt is the pearl source again.

### The pearl waves (added 2026-10-28)

A death in the Nether drops the whole pack, so the pearl hunt is not bolted onto the rod trip - it
runs in **waves** that come home in between (the user's structure, reversing commit 584a51a, which
had put the barter inside the rods trip because "the bot is already down there"):

- **Welle 1 - rods only.** The expedition brings the blaze powder home and closes (`powder_stowed`,
  or the bot back in the Overworld with powder in the pack → `nether_expedition_complete`). Nothing
  else is attempted down there: no barter, no endermen. The haul is safe at home before any risk is
  taken again.
- **Welle 2+ - gold, barter, endermen.** `_nether_pearl_wave_wanted` reopens `nether_expedition_open`
  the way `_nether_topup_wanted` does, and the Nether block in `planner.candidates` splits on
  `_pearl_wave_trip`: the pearl ladder is `barter_pearls` → `hunt_enderman` → `gather_scaffold` →
  `search_enderman` → `leave_nether`. The gold for the trade is dug in the lull *before that wave*,
  not banked ahead of the rod trip (`_gold_reserve_short` is gated on `nether_expedition_complete`).
  The split reads **whether a rod is still owed**, not only whether the latch fired:
  `nether_expedition_complete` counts powder where it stands in a base chest, so a bot that crossed
  with the powder already in its pack was still read as owing the haul - **live, run200 it0-169**,
  sixteen crossings and sixteen returns, `leave_nether` the only label on every Nether tick, no
  pearl hunted with sixteen eyes owed, because both base chests read full
  (`CONTAINER_BATCH_INCOMPLETE`) and `powder_stowed` never latched. `_rods_target` sizes the haul on
  the eyes the frame needs, so powder enough in hand or banked means no rod is owed and the only
  reason to be down there is pearls. The `powder_exhausted` latch still keeps a top-up a rod trip.
  The same run is why the chest relief owns its tick: with every lid full and the pack at the relief
  threshold, `craft_chest`/`place_chest` is returned as the whole offer rather than sitting beside
  `enter_portal` on it.
- **The cap.** `graph._note_dimension` counts a crossing as a pearl trip only once the powder is
  stowed and the bank is not exhausted (a powder top-up is a rod trip, not a pearl trip). After
  `PEARL_WAVE_MAX_TRIPS` (5) crossings the waves shut and the Overworld `search_enderman` roam
  becomes the fallback, so the goal is never stranded on an empty Nether.

The roam is bounded in metres, not ticks, like the fortress hunt: `NETHER_PEARL_SEARCH_M` (1500 m,
was 900, before that 400) of ground covered. Endermen spawn in the Nether's warped forests, not at
the fortress the rod trip targeted, so an empty stretch has to send the bot home to stow and
relaunch rather than burn the trip wandering. The 400 m leash was too short once the way home
worked: it is walked ground, about half that as the crow flies, and run168 turned home from the
treeline on every trip (it161: 5.5 m from a warped chunk, an enderman at 28.1 m, budget already at
528 m). 900 m covers a round of the mapped forests and `PEARL_MARCH_STALL_LIMIT` still ends a trip
whose route never opens.

The 900 m budget is now 1500 m because the trips that spent it never reached a forest at all: run260
closed its roam at it148 with 898 m of ground covered and the body 495 m from its own gate, and no
warped chunk ever loaded into that trip's scan. Run256 turned home at 475 m out, run239 at 373 m.
Walked metres are roughly half the straight-line reach, so 1500 m samples a strip of world about
twice as wide as 900 m did.

**The roam has a leash to the gate (`NETHER_GATE_LEASH_M`, 400 m).** Metres covered is not metres from
home, and a Nether path is never straight. run203 walked 3998 m of ground and ended 700 m from its own
gate at 4 health, 16 pearls and 9 rods in the pack; the return failed three ticks running -
`[NAVIGATION_STOPPED] ... no path found ... visited 1 nodes`, the body on a one-block pillar with lava
at feet level on every side - and everything the stronghold phase runs on went into that lava. Once the
pack holds pearls or rods, `_nether_haul_leashed` takes the roam off the offer and `leave_nether` takes
the tick. An empty pack is not leashed: nothing is at risk, and a wave sent home with nothing in it is
the round-trip shape run199 spent 461 ticks on.

**The restock is a dig, not a walk home (`gather_scaffold`).** Two things spend the scaffold. The
hunt does: `collect_mob_drop` rebuilds the defensive roof every time the enderman teleports, and
run169 spent 68 then 60 cobblestone on two hunts. Travel does too: `navigate` and `explore_frontier`
place the same blocks as `scaffold`, and run169 it187 bridged with all 122 it carried, after which the
bot stood nine ticks at the same cell with `[NAVIGATION_STOPPED] search timed out after 2000 m` - 6
pearls in the pack and no way home. Either way the wave crosses with `NETHER_COBBLE` (64), so the
second hunt - or the first lava sea - already sits on the `ENDERMAN_HUNT_BLOCKS` (16) floor.

The old ladder answered that by walking home to restock: ~300 m each way, with the pearls it had just
won in the pack the whole time (run169 came home that way with six). Netherrack is the Nether's own
floor, drops itself without a silk touch, roofs a fight and bridges a lava sea as readily as
cobblestone, and `collect_block` digs the closest reachable matches without a coordinate. So
`_scaffold_short` turns the shortage into a dig where the wave stands: below the block floor, on a
healthy bot with a pickaxe, and while the pearls are still owed - the roof's need and the bridge's
need are the same shortage. Each call mines `SCAFFOLD_MINE_BATCH` (32, the server's per-call maximum)
and the label stays offered while the reserve is still short, so a wave that spent everything digs as
often as it needs; the hunt takes the next tick once it is stocked. Once the pearls are in hand the
trip is over and the wave leaves with whatever it carries, and an urgent exit (`_nether_must_return`:
health, food, room) outranks the dig anyway.

**Steering.** A pearl wave walks at a *warped forest*, not at a compass line: the biome is the one
Nether place whose hostile spawn is the enderman itself (no piglins, no blazes, no magma cubes), so
it is where the pearls are. `WARPED_FOREST_SQL` asks the server's `frontier_navigation` for the
nearest recorded chunk whose dominant biome is `warped_forest` and hands `search_enderman` its bearing
(`parse_warped_forest`). The march then asks `explore_frontier` for that **biome**, over
`PEARL_MARCH_CHUNKS` (6) columns: the tool succeeds only when `warped_forest` is observed at the
grounded bot's feet, so the leg stops *in* the forest instead of walking a ray through it and out the
far side. Within `WARPED_ARRIVAL_M` (32 m) the biome target would succeed on its own first check and
re-offer without moving, so the march sweeps the forest underfoot with one-chunk legs on the same
bearing. Without a recorded forest the march takes `gs.frontier_heading` — the
server's own bearing to the nearest unobserved chunk (`FRONTIER_HEADING_SQL`) — which sweeps fresh
ground as the frontier moves. The away-from-base bearing it used before is the same compass line on
every trip, because the base does not move: live, run164 walked three pearl waves down the same
crimson corridor and came home with no pearl. A tick with neither read keeps the axis fallback in
`_nether_search_heading`.

A bearing that cannot be pathed at all is not repeated: `explore_frontier` answers
`[EXPLORATION_ROUTE_STOPPED]` without moving the body, so the next tick would aim at the same wall
(live, run164 it159-161 at `(132, 41, 0)`). `_note_explore` counts those stalls
(`explore_stalls`, logged), `_clear_march_heading` turns the bearing a quadrant each, and after one
full turn (`PEARL_MARCH_STALL_LIMIT`) the wave comes home to relaunch instead of marching in place.

### Why no second Nether trip by default

The chain is rods → powder → pearls → eyes → frame, so the haul is sized on the eyes the frame still
owes, not on the nine-rod goal: sixteen eyes owed means eight rods and sixteen powder, and a frame
that needs nine sockets needs five rods. So "top up blaze rods from the Nether if needed" is a
*fallback*, not a normal step: it reopens only when the powder the chain can reach (carried plus
banked) cannot pay for the eyes it owes (a death on the way back, the chest raided). The relaunch
latch the Nether phase already grew (`_nether_haul_home`, `e812d83`) is the hook for reopening the
expedition.

## Safety gates (carried over, plus new ones)

- **Endermen are dangerous** — they teleport and hit hard, and the hunt happens at night (when the
  run otherwise sleeps). So `hunt_enderman` keeps the health floor (`ENDERMAN_HUNT_HEALTH`) and the
  bounded range of the `_safe_blaze_hunt` shape — but **not** its "no other hostile crowding the
  fight" gate. Endermen spawn at night alongside the usual mob pack, so that gate almost never
  cleared in the dark and the hunt stalled at the base to the run limit (run109 it312-599); the
  diamond kit and shield are expected to carry a crowded pearl fight.
- **No enderman in reach → `search_enderman`, not sleep.** `hunt_enderman` is reactive (it needs an
  enderman already loaded within range, the way `hunt_blaze` needs a loaded fortress). The dedicated
  `search_enderman` roam (`explore_frontier`, steered at a recorded warped forest or the unexplored
  frontier) sends a healthy bot out to load fresh ground until one comes into range, then
  the hunt takes the tick. Without it a bot that banked its powder sat on `wait` to the run limit
  (run109). A wounded bot (`< ENDERMAN_HUNT_HEALTH`) does neither and heals at the base first. The
  roam is dimension-blind now, and the dimension decides both its budget and its bearing: in a pearl
  wave it is bounded by `NETHER_PEARL_SEARCH_M` and steered at the warped forest; in the Overworld it
  only runs once the waves are spent and keeps `frontier_heading`.
- **The respawn bed at the stronghold is the phase's end, not a later seam.** Once the portal
  stands, the chain lays a bed beside the frame and sleeps in it once, so a death in the End
  respawns at the stronghold instead of the base ~1300 blocks away. `enter_end_portal` will later
  require that bed within `respawn_within` (default 128) — this phase is what makes it exist.
- **After the portal: hardening before the dragon.** The entry window beside the frame
  ([architecture.md](architecture.md#phase-5--the-end-and-the-dragon-2026-11-08-71c9b63)) tops the
  arrow reserve up from the skeleton spawners — a listed spawner block opens the camp on its own,
  no loaded cluster required (feathers only the fallback), crafts spares
  while the diamonds last, and holds the crossing at full health/hunger with `END_FOOD_TARGET = 32`
  edibles before `enter_the_end` fires.

## The chain, in the order the bot walks it

Offered only once the Overworld goal and the Nether haul stand (`tech_tree_complete` and
`nether_expedition_complete`), so the stronghold work never competes with the tech tree:

1. **`hunt_enderman`** (`collect_mob_drop enderman → ender_pearl`) until `_pearls >= _eyes_goal`.
   Overworld, safe-hunt gated (health floor + range, crowding tolerated). When no enderman is in
   reach it hands off to **`search_enderman`** (`explore_frontier` steered at the nearest recorded
   warped forest, else the unexplored frontier), which roams new ground until
   one loads; the two never offer together (`_search_enderman_wanted` excludes the in-reach case).
2. **`take_blaze_powder`** — withdraw the banked powder from the gate chest into the pack when the
   carried powder is short of the eyes the phase owes (the mirror of `stow_blaze_powder`).
3. **`craft_ender_eye`** (`craft_item ender_eye`, pearl + powder, needs a crafting table) until
   `_ender_eyes >= _eyes_goal`.
4. **`locate_stronghold`** — `phase: estimate` first (saves the throw, no travel), then
   `phase: locate` with the same `search_id` (refines and confirms the frame). One label; the
   phase is chosen by a loop latch (`gs.stronghold_estimated`, `_note_locate`).
5. **`travel_to_stronghold`** (`navigate` to `gs.stronghold_frame`, `range: 3`) — the leg the locate
   phase never makes: its survey stops the moment a frame *loads*, so a confirmed locate leaves the
   bot beside the estimate rather than beside the frame.
6. **`activate_end_portal`** (`activate_portal` at `_frame_cell(gs)`) — fills the sockets from
   the carried eyes and confirms the active portal.
7. **`hunt_wool` / `hunt_string`** — the bed the trek needs is gathered *before* walking out: a
   bed at the base is the old spawn the run is leaving, so the general bed chain stays shut in this
   window and the phase hunts its own wool (with no sheep and no spider in reach the offer is empty
   and `explore` roams for one).
8. **`drop_junk` + `travel_to_stronghold`** — the same march as before the fill: a full pack sheds
   `STRONGHOLD_MARCH_JUNK` on the ground rather than doubling back to a chest, then walks to the
   confirmed frame. This leg is re-offered after the portal fires, because a death respawns the bot
   at the base (live, run184: two deaths after the 10:40 fill, then it idled at base with no path
   back).
9. **`craft_bed_stronghold` → `place_bed_stronghold`** — the carried bed, or one from carried wool,
   laid within `STRONGHOLD_BED_NEAR` (8 blocks, `STRONGHOLD_BED_NEAR_Y = 4` vertical) of the frame,
   on a footing the ground scan proved. The stance reads every standable floor cell the scans list
   (the stronghold group now reads `end_stone_bricks`), drops candidates inside
   `STRONGHOLD_SPAWNER_CLEAR` (16) of a *listed* spawner block and inside the loaded-hostile box,
   and orders the rest by frame distance with the far side of the cage first (run320/run280). The
   bot's own cell counts only with scan-proven ground under it; empty `hostile_cells` with no
   spawner listed is an unknown nest, not a clear one, and the pocket dug away from the body is
   preferred over it.
10. **The respawn pin closes on the bed click** — `place_bed_stronghold` lays the bed *and*
    clicks it in a single `sleep` call, and the host records that click's respawn exactly like a
    night sleep, so the pin closes the moment the bed stands: there is no separate night sleep
    and no `sleep_stronghold` step waiting on night. The latch
    (`Agent._note_sleep_stronghold`) keys on `action.tool == "sleep"` and the payload's
    `respawnSet` — the walk to the bedside resolves under the same label with `navigate` and
    sets nothing — and a refused click leaves the goal open. The branch is ordered on "is the
    bed already down" rather than "is one carried": a has-bed-first test reads the just-placed
    bed as gone and crafts a second one.

**Pre-trek End supply.** Once the eyes are crafted and the bed or its materials are carried,
`stronghold_candidates` appends `_stronghold_supply_steps` before `locate`/`travel`: only
`craft_bow` and `craft_arrows`, which spend materials already in the pack. The march never doubles
back to the base and `_stronghold_phase` suppresses the lull's whole offer list, so this is the last
chance to turn carried string, flint and feathers into the `END_ARROWS` reserve. The farm steps
(chickens, gravel, skeletons) are deliberately excluded — a 1300-block trek cannot wait on a mob
that may never load. Background in `docs/architecture.md`, "End supply".

## Goal

`stronghold_complete(gs)` — the end portal is active, latched on `activate_portal`'s own success
(`gs.end_portal_active`, `Agent._note_portal`, the same shape as `powder_stowed`); reading the
world back would cost an inspection every tick. `_goal_reached` is an AND over every phase, keeping
the existing rule that a playthrough stops only when *every* phase stands, never the first one that
closes:

```
tech_tree_complete ∧ nether_expedition_complete ∧ stronghold_complete
  ∧ _slept_at_stronghold ∧ end_complete
```

The `_slept_at_stronghold` link is the bed phase's respawn pin: a lit portal alone is not a
finished run while the respawn still points at the base, and `end_complete` is Phase 5's dragon
death. The latch - which `_note_sleep_stronghold` closes on the bed click's `respawnSet`, day or
night - is a **per-run latch only**: it is never read back from the ledger, so a cold start in a
world whose frame is already lit re-walks the bed phase. That is deliberate: a run cannot prove
the pin from the ledger, only that the bed stands and was clicked.

`_stronghold_phase` is the mirror of that goal. It is true while a frame address is known and
either the eyes to fill it are in hand or the bed beside it is still owed, and it is exactly the
window in which `go_home`, `mine_stone` and `stow_surplus` are suppressed from the offer — from
here to the goal nothing is worth walking home for (live, run176: the very first action of the trek
was the home walk, and run184 idled at base after two deaths with no path back).

## Perception

`phase_persona` returns `PHASE_STRONGHOLD` once `nether_expedition_complete` holds and the end
portal is not yet active and the bot is in the Overworld — the first real trigger for the stub. The
head is trained on exactly this rendering, so the sentence has to match the chain the bot is on.

## The `actions` package refactor (lands first)

`actions.py` is 4279 lines and is the file every phase edits; adding the stronghold chain to it
would push it past 5000. Before the feature, `actions.py` becomes a package, **behaviour-preserving**
(the 972-test suite is the gate, and no test monkeypatches `mlaya.actions` internals, so direct
cross-module imports are safe):

- `actions/constants.py` — the module imports, `CRITERIA`, `EDIBLE`, the tier/recipe tables, every
  tuning constant and the `Action` dataclass (current lines ~1–459).
- `actions/predicates.py` — the ~140 `_`-prefixed state predicates and the goal functions
  `tech_tree_complete` / `nether_expedition_complete` (current lines ~460–2822).
- `actions/planner.py` — `candidates()`, `resolve()`, `inventory_relief()` (current lines
  ~2823–4279): the churn surface for any new phase.
- `actions/stronghold.py` — the new phase's constants, predicates, `stronghold_candidates(gs)`,
  `resolve_stronghold(...)` and `stronghold_complete(gs)`; `planner` splices these in.
- `actions/__init__.py` — re-exports the full public **and private** surface of every submodule
  (a `dir()` copy), so `from mlaya.actions import <anything>` keeps working unchanged.

Each submodule re-exports its whole namespace via `__all__ = [n for n in globals() if not
n.startswith("__")]`, so a downstream `from .predicates import *` brings the private helpers too and
no call site is rewritten. Import graph: `constants → predicates → stronghold → planner`, no cycle.
Further splitting `predicates.py` is a possible follow-up, deliberately left for later to keep this
step's risk at zero.

## Resolved: the re-supply is demand-sized (review 2026-10-25, fixed `acd4795` + follow-up)

The initial build was correct, but the *re-supply* after thrown eyes shatter was sized to fixed
constants, not to the eyes still owed. All three parts are now fixed:

- **The Nether top-up is sized to the deficit.** `predicates._rods_target` / `_powder_target`
  return `BLAZE_RODS` / `BLAZE_POWDER` on the first trip (the top-up latch `_nether_topup_wanted`
  is off) and, during a stronghold top-up, `ceil((eyes_owed - carried_powder) / 2)` rods clamped to
  `[1, BLAZE_RODS]` with the matching powder. The Nether chain in `planner` (`hunt_blaze`,
  `leave_nether`, both `craft_blaze_powder` sites) reads these helpers instead of the flat
  constants, so a top-up for two broken eyes kills **one** blaze, not nine. The helpers live in
  `predicates` (not `stronghold`) because `predicates` cannot import `stronghold` without a cycle —
  `_eyes_still_owed` is a local copy of `stronghold._eyes_owed`.
- **`hunt_enderman` targets the eyes owed.** `stronghold_candidates` offers it while
  `_ender_pearls < _eyes_owed(gs)`, and the resolver asks for `_eyes_owed - pearls`, so a re-supply
  no longer over-hunts a dozen teleporting endermen. (`take_blaze_powder` and `craft_ender_eye`
  were already `_eyes_owed`-sized.)
- **A shaved eye after the estimate no longer forces a rebuild.** `END_PORTAL_SOCKETS` (12) is the
  locate-travel floor: the buffer is still built to `ENDER_EYES` (16) before the first `estimate`
  throw, but once `stronghold_estimated` is set the frame needs only twelve, so an eye shattered on
  that throw lets the `locate` travel proceed instead of dragging the bot back to re-craft (and
  maybe back to the Nether). Both the candidate gate and the `locate_stronghold` resolver read
  this floor.
- **The frame no longer dead-ends.** `stronghold_candidates` still returns only `activate_end_portal`
  while the bot carries eyes, but if heavy breakage left it at the frame with **none**, it falls
  through to procurement (hunt pearls, walk back to the gate chest for powder via `take_blaze_powder`
  — `_chest_ready` is distance-independent — craft eyes) and `locate` (durable `search_id`) carries
  it back to finish the frame. `activate_portal` only latches `end_portal_active` on a *full* frame,
  so a partial fill stays not-done; each pass fills ≥ 1 of the twelve sockets and the fill persists,
  so the activate ↔ procurement loop is self-terminating.

## The demand is the frame, not the constant (2026-10-30)

Every step of the chain now sizes itself on one derived number, `predicates._eyes_owed`:

```
eyes owed = (12 - sockets already filled) + throw buffer - eyes in the pack
```

- **`_eyes_in_hand`** is the frame's empty sockets plus the `EYE_THROW_BUFFER` (4) — the buffer only
  while the `estimate` throw has not been made yet, since after it the frame is the only thing the
  eyes are for. `_eyes_owed` subtracts the eyes already carried. `stronghold.py` no longer keeps its
  own copy of this count; it reads the same function the Nether gates do.
- **The sockets already in the frame cannot be read.** `view_blocks` names the block, not its `eye`
  state, and `activate_portal` only reports that it skipped the filled ones. So `gs.frame_eyes` is
  booked from the `ender_eye` inventory delta of each `activate_portal` call (`Agent._note_portal`),
  capped at `END_PORTAL_SOCKETS`. Until the server confirms an open portal, twelve empty sockets is
  the honest upper bound: the chain never under-supplies, and it stops the tick the portal lights.
- **`_rods_target` / `_powder_target`** are `ceil(eyes_owed / 2)` and `min(BLAZE_POWDER, eyes_owed)`
  — two powder to a rod, one powder to an eye. `craft_blaze_powder` now grinds whatever rods the pack
  holds (`min(2 * rods, powder_target - powder)`) instead of waiting for nine.
- **`gs.powder_bank`** is the powder booked into the chest at the gate: seeded from the chest scan,
  then adjusted by every stow and withdraw delta. `powder_exhausted` is the world saying the bank is
  empty, and it wins over the book. The top-up trigger is the demand, not that latch: it opens
  whenever `eyes_owed > carried powder + banked powder`.
- **`_nether_haul_home` means "a haul the chain still needs and can actually bank".** A rod left over
  from an earlier run is supply the demand already counts, and a rod the pack cannot process (no
  crafting table, no chest) is dead weight, not a pending haul. run123 is the case this closed: one
  `blaze_rod` in the pack, no powder, sixteen eyes owed — the leftover rod kept the departure gate
  shut, `craft_blaze_powder` wanted nine rods before it would grind, and the bot spent ten `wait`
  ticks at the lit gate with a complete kit.

## The confirmed frame is an address the loop can walk to (2026-11-03)

`locate_stronghold`'s `locate` phase walks survey rings around the estimate and stops the moment an
`end_portal_frame` *loads*. A chunk loads a full column, so a frame 98 blocks underground counts as
found while the bot is still 108 m away. run173 is that tick: it75 confirmed the frame at
(-269,-36,-1819), `resource_found` said 12, the 64 m scan said nothing, and `activate_end_portal`
resolved to `None` on every tick the label came up — three locate successes, no portal.

- **`gs.stronghold_frame`** is the confirmed cell: latched on the locate result's `confirmation`
  (`Agent._note_locate`), restored at cold start from the server's `stronghold_located` row
  (`perception.STRONGHOLD_FRAME_SQL`) and from the loop's own checkpoint note.
- **`_frame_distance`** is the single read of "how far is the frame": the scan's own number, or the
  straight-line distance to the recorded cell. `_at_stronghold` is that distance against
  `STRONGHOLD_ARRIVAL_RANGE` (3 blocks), not "a frame exists in some loaded chunk".
- **`travel_to_stronghold`** is the leg between the two: `navigate` to the confirmed cell, digging
  allowed. It drops out the tick the body is at the frame, and `locate` is never re-offered while a
  frame position is known.

## The bed phase after the portal fires (2026-11-04/05)

The run's end moved from "the portal is lit" to "the respawn is pinned at the frame". Five defects
hid in a phase no run had walked yet (`ea8b541`), and two more came from live runs:

- **Two `NameError`s on the first call.** `place_bed_stronghold` called `_at_cell`, which is
  defined nowhere (it is `_at_stance`), and `_bed_stronghold_stance` read `STRONGHOLD_BED_NEAR`
  from `stronghold` while living in `predicates`, which is imported *before* `stronghold` — the
  name is not in that module's globals when the function runs. The constant moved to
  `actions/constants.py`.
- **A walk could close the run.** The respawn latch fired on any `ok` `place_bed_stronghold`,
  including the navigate onto the bedside, so the goal held before a bed ever stood. It keys on
  `action.tool == "sleep"`, mirroring `_note_bed`.
- **The trek could not start.** `locate_stronghold` gated the ~1300-block walk on loose bed
  materials; a finished bed did not satisfy it, and once a base bed shut the general bed chain
  nothing re-gathered wool. The trek now takes a carried bed too, and hunts its own wool when it
  has neither.
- **The craft loop.** The portal-active branch tested `_has_bed` first, so the bed the place step
  just spent out of the pack read as gone and the bot crafted a second one instead of sleeping. The
  branch is ordered on `_bed_at_stronghold` first.
- **The return trek was missing** (`4aad50b`): after the fill the bot is usually still at the
  frame, but a death respawns it at the base ~1300 blocks off with nothing offering the way back
  (live, run184: two deaths after the 10:40 fill, then it idled at base). `_stronghold_phase`
  mirrors `stronghold_candidates` so the suppression — and with it `travel_to_stronghold` — stays
  open after the portal fires.
- **A bed taken back out of the ground reopened nothing** (`1ed5b7a`): run186 it10-13, `take_bed`
  hauled the frame bed into the pack and `go_home` followed, with the goal already counted as
  reached. `_stronghold_phase` now closes on the same two facts `_goal_reached` reads — the bed
  stands **and** it was slept in — instead of the sleep alone.

`StrongholdBedPhaseTest` and `SleepStrongholdLatchTest` cover each of these.

## Out of reach / later (deliberately not in this phase)

- **Entering the End and the dragon fight** — Phase 5, now implemented (`end.py`) and owned by the
  planner once the sleep above lands; see
  [`architecture.md`](architecture.md#phase-5--the-end-and-the-dragon-2026-11-08-71c9b63). The
  bed-at-stronghold seam is noted above, and the phase has not been walked live yet.
- **Bartering for pearls** — endermen are faster; `barter` stays a fallback only if the enderman
  hunt proves unreachable in a world.
- **Ender chests, blaze farms, enchanting** — outside this bot's tree, as in the Nether prep.
