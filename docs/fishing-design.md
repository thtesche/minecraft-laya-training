# Fishing as Overworld food supply — design plan

Status: **brain side implemented** — the label, its offer gate, its resolution and its verify
rule are in `src/mlaya` (commit `4b19e98`, reviewed); the **server** side is in progress:
the `fish` action is being built in `/Users/thtesche/VibeCoding/mine-ai-mcp` (branch
`bot-run`), and the live cast validation waits on it. The food economy downstream of both
needs **no change** — `cod`, `salmon`,
`cooked_cod` and `cooked_salmon` already sit in `EDIBLE`, `COOKED`, `FOOD_SATURATION` and
`PROVISIONS` (`actions/constants.py`), so banked fish counts towards the reserve, the
eating reflex and the Nether food gate exactly like any other meat.

## Why fishing

The Overworld has three food routes today: `hunt_food` (animals or a lone zombie),
the stew pantry fallback (`craft_stew` / `gather_mushrooms`, offered only when no animal
is in reach), and `take_stored_food` / `cook_food` at the base. The gap the fallbacks
were built for is still open when *neither* animals *nor* mushrooms are in reach: the
offer empties and the tick falls to `wait` or `explore`. Live, run153: 23 edibles in the
pack, no animal in reach, and `wait` took the rest of the run.

Fishing closes that gap with a fourth route, and a good one:

- **Wherever water is, food is.** Rivers, lakes and oceans are everywhere in the
  Overworld; the water scan (below) will nearly always have a cell in reach once the
  bot is above ground.
- **It is renewable and combat-free.** A fish never runs away, never fights back and
  does not despawn. The bot stands still for ~20 s per fish instead of walking a hunt
  down — the cheapest food per tick of risk in the game.
- **The catch is more than fish.** Java 1.21, unenchanted rod: 85 % fish (raw cod 51 %,
  raw salmon 21 %, pufferfish 11 %, tropical fish 1.7 %), 10 % junk (bowls — stew
  pantry material! — string, leather, sticks, leather boots), 5 % treasure (bow,
  enchanted book, fishing rod, name tag, saddle, nautilus shell). A fished **bow**
  feeds the End arrow reserve, a fished **bowl** feeds the stew pantry, a fished
  **rod** replaces the one that broke.
- **Everything downstream already speaks fish.** Raw cod/salmon count in
  `_edible_count` / `_provisioned`; `COOKED` maps `cod → cooked_cod` and
  `salmon → cooked_salmon`, so `cook_food` already accepts a fish haul; the eating
  reflex, `take_stored_food` and `_nether_food_secured` all read the same sets.

## What exists today (verified, 2026-12-07)

- **Mineflayer 4.39 ships a fishing plugin, loaded by default**
  (`node_modules/mineflayer/lib/loader.js`: `fishing: require('./plugins/fishing')`).
  `bot.fish()` casts (`activateItem`), waits for the bite particle (`fishing`/`bubble`,
  amount 6, within 1.23 m of the bobber), reels (`activateItem` again) and resolves.
  A destroyed bobber (moving away, interruption) cancels the task. The catch itself
  drops as an item entity at the bobber — the plugin does **not** pick it up; the
  action must confirm the inventory gain.
- **The server has no fishing action.** `raw_action` is documented as the emergency
  wedge ("one short, foreground Mineflayer body attempt … ordinary actions refuse") —
  one `use_item` per call, no planning. Fishing needs cast → wait 5–30 s → reel →
  pickup, repeated; driving that through `raw_action` would be several wedged calls
  per fish with the bobber managed by hand. Rejected; a dedicated action is the
  repo's own pattern (`hunt-mob`, `smelt-item`, `tunnel-to` each own a directory).
- **Vanilla bite timing:** the wait is random 5–30 s per cast (100–600 ticks; Lure
  subtracts 5 s per level). A session of *n* fish is ≈ *n* × 20–35 s.
- **Rod durability:** 64, one lost per catch (~64 fish per rod, more with Unbreaking).
- **The rod is craftable through the server's own planner:** `craft_item` plans from
  `bot.recipesAll` (minecraft-data, vanilla 1.21.4 recipe DB); the fishing rod is a
  vanilla recipe (3 sticks + 2 string, sticks from planks). The recipe probe ran
  2026-12-07: the planner DB resolves it as 3 sticks + 2 string — this doc first
  planned on 3 sticks + 2 planks. The DB has known data gaps elsewhere (stripped-log →
  planks, `utils/craft-plan.ts`), which is why the probe ran at all.
- **The brain's label vocabulary is dynamic.** `intent_question` renders criteria from
  the candidate list at runtime (`brain.py`), shared by inference and the dataset
  builder, so a new label is served zero-shot from day one and collects training rows
  through the normal M3/M5 pipeline. No retrain gates the launch.

## Server side — the `fish` action (mine-ai-mcp, `bot-run`)

New directory `src/actions/fish/` (`contract.ts`, `fish.ts`, `index.ts`), registered in
`src/actions/catalog.ts`, following the `hunt-mob` shape. Patch path per the lab skill:
`git checkout -b patch-fishing bot-run` → `bun run test` → merge to `bot-run` →
restart the host.

**Input schema**

- `count` — how many catches to land, default 1, bounded (suggest max 8).
- `max_ms` — session time budget, default 240 000 (inside the loop's 300 s
  `action_wait_ms`; the server must bound itself, the loop cannot extend the wait).
- `x, y, z` (optional) — a water cell the loop perceived; without it the action finds
  water itself. The loop passes the cell because it already has the scan (below) and
  the remembered spot.

**Steps the action owns**

1. **Rod.** Refuse with a clear code when no `fishing_rod` is carried (the loop crafts
   one first — the resolver below). Do not craft inside the action: one action, one job.
2. **Stand at the water.** Navigate to a standable cell adjacent to the water cell,
   face it. The bobber lands a few blocks out; the bot must not step away mid-cast.
3. **Cast, wait, reel.** `bot.fish()` per catch. Per-catch timeout ≈ 75 s (covers the
   5–30 s vanilla wait plus a re-cast when the first bobber is lost). On bobber
   destroy: re-cast once, then count the catch as failed and move on.
4. **Prove the catch.** Same evidence standard as `collect_mob_drop`: the catch counts
   only when the **inventory gain is observed** (item entity walked over / auto-picked
   up, delta confirmed), not when the bobber simply empties. Report per catch: item
   registry name, position, pickup evidence, rod durability left.
5. **Bound the session.** Stop at `count`, at `max_ms`, or on interruption — whichever
   first — and return what landed (partial results, like `smelt_item`'s recovered
   slots). The loop's drain mechanism retrieves the settled result even if the action
   outlived the tick that issued it (the `locate_stronghold` precedent in `mcp.py`).
6. **Interruption is normal, not fatal.** The survival reflex owns the body when a
   hostile closes in; the framework reports `suspendedMs` / `interruptions`. The action
   must settle cleanly with what landed so the next tick can re-offer.

**Tests** (`bun test`, per repo pattern): contract parsing, catch accounting against
observed inventory deltas, bobber-loss re-cast, interruption settlement, durability
reporting, and the rod-refusal code.

**Probe before rollout** (no code): with a rod near water on a live host, one
`raw_action use_item` cast + reel, to watch the bobber and catch through the host; and
`view_crafting_requirements` / a craft dry-run for `fishing_rod` to confirm the recipe
is in the DB the planner reads.

## Brain side — the `fish_food` label (mlaya)

1. **Perception — water.** A new `view_blocks find` group, its own call (the group
   budget is eight names per call and every group sits at it): `WATER_NAMES =
   ("water",)`, Overworld-only, hit cap ~8, radius `RESOURCE_RADIUS` (64 m), stored as
   water cells on `GameState` next to `gs.resources`. New predicate `_water_in_reach(gs)`
   = a water cell with a standable neighbour within reach. Flooded-cave water answers
   too — harmless: the shore target just needs a dry cell beside it. Phase 2 (not v1):
   remember the best spot as a persistent landmark (the `REMEMBERED_GATE_SQL` /
   home-base anchor precedent) so a session walks back to the same pond after a death
   or restart; v1 lives off the live scan.
2. **Label.** `fish_food` in `CRITERIA` (`actions/constants.py`), in the repo's voice:
   fish the water in reach — still, combat-free food; cod and salmon for the reserve,
   bowls and string from the junk, an occasional bow; slower than a herd hunt, so it
   rides the fallback group.
3. **Offer gate** (planner, beside the stew fallback at `planner.py` ~190):
   - Overworld (`_overworld`) and `_provisioned(gs) < _food_goal(gs)` — the same
     reserve gate `hunt_food` uses;
   - `not _food_source_in_reach(gs)` — no animal to walk to, so the herd keeps its
     priority (a fish is ~4× slower per food item than a cow hunt);
   - `_water_in_reach(gs)`;
   - rod or materials: `fishing_rod` carried, or enough sticks and string for the
     craft tree — 3 sticks (planks, one plank → two sticks) and 2 string, the exact
     count the 2026-12-07 probe confirmed; the resolver crafts first when the rod is
     missing — the `craft_stew` "two steps in one label" precedent;
   - safety: not `_defenceless_at_night(gs)` — fishing is standing still for ~20 s per
     fish, and run90's night deaths were exactly naked walks; `_armed(gs)` or daylight
     opens the offer. Starvation exception mirroring `_hunt_ok` (`food ≤ HUNT_STARVE`:
     any food route beats any rule);
   - stuck guard: `"fish_food" not in gs.stuck_labels`, like `gather_mushrooms`.
   Laya picks among the fallbacks once they are on the offer together — the same
   "whether to take it is Laya's call" shape the mushroom walk uses.
4. **Resolve.** `fish_food` → `Action(label, "fish", {count, max_ms, water cell})`.
   `count` sized to the shortfall and the budget: `ceil((goal - provisioned) / 4)`
   clamped `[2, 8]` (a fish haul is slow; one call should not outlive the 300 s
   executor wait). No rod → first resolve to `craft_item {fishing_rod}` (temporary
   workstation when the table is missing, as the other crafts do).
5. **Verify** (`verify.py`): a dedicated rule beside `hunt_food` — progress is
   `fishing_rod` gained (the craft step) **or** any of
   `{cod, salmon, pufferfish, tropical_fish}` gained (a catch landed). Not the generic
   `INVENTORY_LABELS` `inv_up`: a junk-only session (leather, sticks) is not food
   progress and must not teach the head otherwise.
6. **Timing and stalls.** One call spans 15–60 s per catch; the executor waits up to
   `action_wait_ms` (300 s) with `wait_for_action` polling — a 2–8 fish session fits,
   and the server's own `max_ms` keeps it inside. Every settled call lands an inventory
   delta, so the stall detector (six ticks, one label, no gain) sees progress and does
   not ping-pong the label off the offer. `wait_hold_s` is unrelated (that is the
   `wait` label's hold).
7. **Dataset / training.** The label flows through `decisions.jsonl` → `dataset.py`
   (the same `intent_question` rendering) with no vocabulary change. Zero-shot from
   day one; after a run or two, check the hold-out on `fish_food` rows and fold them
   into the next RLCD round if the head misreads the new criteria.
8. **Narrative.** Name the water cell in the state narrative so a System-2 escalation
   sees the fishing spot (small; can ride phase 2).

## What does not change

- **Goal and tech tree.** `tech_tree_complete` and the stop condition are untouched —
  fishing is a supply strategy, not a milestone. No new latch.
- **Food economy.** `EDIBLE`, `PROVISIONS`, `COOKED`, `FOOD_SATURATION`, `eat_food`,
  `cook_food`, `take_stored_food`, `_nether_food_secured`: all already count fish.
  Pufferfish and tropical fish are *not* in `EDIBLE` today; v1 counts them as catches
  in the verify rule but does not feed them to the reserve (pufferfish poisons —
  adding it to `EDIBLE` later needs the poison caveat on `_first_edible`).
- **Nether.** Fishing is Overworld-only by request and by nature (no water down
  there); the Nether reserve keeps its mushroom-stew route.

## Rollout

1. **Server probe** (rod + water on a live host, `raw_action` one cast; recipe probe).
2. **Server patch**: `patch-fishing` off `bot-run` → `src/actions/fish/` + catalog +
   tests → `bun run test` → merge to `bot-run` → `lab.sh down --run-only && lab.sh up`.
3. **Brain patch**: water scan + `_water_in_reach` + label + offer gate + resolve +
   verify rule → `uv run pytest tests/ -q` green (1818 tests stay green; every new
   test fails without its change, per repo rule).
4. **Live validation**: `lab.sh up` on a world with water near the run area (a
   snapshot base beside a pond via `lab.sh save/restore` removes the seed lottery),
   watch `status`; the report must show `fish_food` offers, landed catches, reserve
   growth, no new stall window. Diff against the baseline report.
5. **Attribute** any defect to brain vs server (two runs, same `mcp_commit` → brain),
   fix within the lab skill's boundary, re-run.

## Open points

- **Rod recipe in the planner's DB** — resolved by the probe (2026-12-07): the
  planner DB resolves `fishing_rod` as 3 sticks + 2 string, not the 3 sticks + 2
  planks this doc first planned on, so the brain's material check pays sticks (from
  planks) plus two string. No explicit-recipe fallback and no stew-route fallback
  needed.
- **`view_blocks find "water"` semantics** — flowing vs source, flooded caves, lily
  pads on top; the hit cap and the standable-neighbour test absorb most of it, but the
  first live scan should be read once to size the cap.
- **Bite variance** — a 30 s wait on every cast of an 8-fish session would brush the
  300 s executor ceiling; the server's `max_ms` + partial results is the answer, and
  the count sizing above keeps the typical session well inside.
- **Pufferfish in `EDIBLE`** — deferred; poison makes `_first_edible` a footgun while
  wounded.
- **Treasure bows** — a fished bow needs no special handling (the combat controller
  already fires a carried bow), but the verify rule must not count a bow-only session
  as food progress (it does not: the rule keys on fish and the rod).