# Nether gold for the pearl barter — why-analysis + design plan

Status: **plan only — nothing implemented, no code changed.** This doc is the deliverable of
the 2026-12-09 investigation into "das richtige Gold" for the pearl route. Every code
reference below was re-verified against the tree on 2026-12-09 (brain `main`, server
`mine-ai-mcp` branch `bot-run` @ `d8dfac7`, Minecraft 1.21.4). Run evidence is from
`runs/history/` (read-only).

## Why

The request: make the Nether gold route work — either (a) barter as an equal candidate in
every pearl wave whenever gold is held, or (b) a Nether gold supply (mine `nether_gold_ore`)
so the wave can make its own barter gold. The ambiguity is real: the two readings need
different work, and the investigation shows (a) is nearly built already while (b) does not
exist at all — but (b) is worthless unless (a)'s economics improve, and (a) is worthless
without a supply. The plan below covers both, phased.

### What run311 actually shows (the causal chain, with it-numbers)

Run311 (8 h 21 m, stopped by the user ~07:35, `lab.sh down --run-only`; last record it360
at 07:33:03) is the most complete evidence yet for this route, because the world was
restored from run310 and the run **started inside the Nether** (facts `gate_lit`,
`frame_complete`, `nether_entered` already true at it0; `decisions-run311.jsonl`).

- **it0–it2 — the only Nether phase (3 ticks of 320).** The bot held 3 `gold_ingot`
  (run310 legacy), a gold helmet worn (83 % durability), a piglin at 26.5 m, phase
  `nether_pearls`.
  - it0: candidates `[drop_junk]` only — `junk_full` branch owned the tick
    (`planner.py:788-791`; `slots_used` 36, 290 netherrack). Barter was *not* withheld by
    a gold gate; the tick simply belonged to shedding.
  - it1: candidates `[gather_mushrooms, barter_pearls]` — **barter was offered**. Laya
    chose mushrooms; the observer disagreed ("Gold helmet is worn, piglins safe - barter
    gold for pearls instead"), one of 14 overrides (`observer-run311.jsonl`).
  - it2: `barter_pearls` chosen, args `{piglin_id: 47247, count: 8, gold_budget: 3}`.
    Delta: `gold_ingot` −3, `spectral_arrow` +8, `leather` +4, **0 pearls**; status
    `partial`; `barter_attempts` → 1. Observer: "Bartering correct aim; partial likely
    from thin gold supply."
  - it3: defer tick. The bot **died to a Zombified Piglin** (first `last_death` at it4;
    observer `event=death` at it4) and respawned at the Overworld base bed.
- **it4–it360 — the rest of the run was Overworld.** 317 of 320 action records are
  overworld; the bot never re-entered the Nether.
- **The gold ledger, Overworld.** it60 `mine_gold` count=5 **FAILED** (`INVENTORY_FULL`,
  the first refusal of the run); it63 `mine_gold` +5 raw; it65–66 `smelt_gold` ×3 and ×2
  → 5 ingots; it67 `craft_gold_helmet` (−5 ingots, +1 golden_helmet); it69
  `mine_gold_reserve` count=16 → +16 raw; it70–80 `smelt_gold` ×6 → **16 ingots**; it81
  `establish_base`. Final it360: 16 `gold_ingot` **in the pack**, `banked={}`,
  `banked_stores=[]` — mined, smelted, carried, never spent (`report-run311.md` Nachtrag:
  smelt_gold ×8 over the run, final `gold_ingot` 16).
- **The pearls.** 2 pearls, both from Overworld enderman combat: `hunt_enderman` offered
  and chosen at it27 and it244 (`pearl_max` 2 at it245); `search_enderman` chosen 20×.
  2 eyes crafted at it298.
- **Why the 16-ingot reserve was never spent.** The base moved: it was [-240,58,212] at
  it4 (beside the Nether gate [-239,59,210]); at it82 a NEW base was established at
  [-664,65,-139], ~550 m from the old gate. Endgame it352–360: `enter_portal` offered 6×
  (it352, 353, 354, 356, 357, 360), chosen 0×; System-2 escalated 4× ("enter_portal had
  no action" — the resolver returned `None`, replaced by `stow_surplus`/`get_wood`/
  `craft_chest`). Cause: the offer gate (`planner.py:887-900`, `_at_base and
  _nether_departure_ready and not _powder_needs_securing`) passed via the latched
  `portal_lit=True`, but the resolver (`planner.py:1801-1803`) needs `_exit_portal_cell(gs)`
  — the nearest `nether_portal` block in `gs.resources` — and the it352 resources held no
  `nether_portal` key: the old gate was 550 m away and unloaded. An offer/resolver
  mismatch of exactly the shape `_way_home_known`'s docstring warns about
  (`predicates.py:2519-2528`). This is a **separate defect** (open question 5), not gold
  scope — but it is why the reserve died in the pack.

### The two summaries the investigation was asked for

**(a) Why Nether gold mining was never offered.** It does not exist, by design and by
omission:

- `nether_gold_ore` appears **nowhere** in `src/` or `tests/` (grep, 2026-12-09).
- The gold chain names one block: `GOLD_ORE = "gold_ore"` (`constants.py:823`);
  `_gold_ore_available` reads the `"gold_ore"` scan/`resource_found`
  (`predicates.py:3028-3036`) — a block that does not generate in the Nether.
- Every offer path is Overworld-gated: the prep lull at `planner.py:1087-1088`
  (`_overworld(gs) and not _stronghold_phase(gs)` → `_nether_prep_steps`), the helmet
  recovery at `planner.py:1095-1096` (`_overworld(gs) and _at_base(gs)`).
- The design intent is explicit in the code: `_gold_helmet_recovery_steps` docstring,
  `predicates.py:3210-3211` — "the Nether has no safe place to stand and mine while
  piglins are hostile, and the dig, the furnace and the table are all base work";
  `planner.py:1082-1083` — a prep step "that digs from the base has no base in the Nether
  to dig from". The one-shot reserve design (`GOLD_BARTER_RESERVE = 16`,
  `constants.py:832`; `BARTER_MAX_ATTEMPTS = 2` rationale at `constants.py:835-840`:
  "a 16-ingot reserve buys roughly one pearl; without the cap the lull would keep digging
  gold for a barter that keeps missing") predates any question of a Nether supply — the
  reserve was meant to be dug once, in the Overworld lull, and spent.
- History confirms no Nether source was ever considered: `584a51a` introduced barter +
  reserve; `2909829` the pearl waves; `740242c` "barter reserve is ingots, not ore" (the
  run310 case: 16 raw gold rode the whole trip, `barter_pearls` never once a candidate —
  the comment at `planner.py:792-797`); `fe3be79` the smelt fuel rule.
- **The data twist that reshapes scope (b):** `nether_gold_ore` does **not** drop raw
  gold. Verified against the exact 1.21.4 data the server pins
  (`mine-ai-mcp/node_modules/minecraft-data`, `data/pc/1.21.4/blocks.json`):
  `nether_gold_ore` `drops: [1045]` = **gold nugget**, `harvestTools` = every pickaxe
  (wooden included); `gold_ore` `drops: [845]` = raw gold, `harvestTools` = iron+.
  Vanilla: 2–6 nuggets per block (more with Fortune); 9 nuggets craft 1 ingot
  (`minecraft.wiki/w/Nether_Gold_Ore`, fetched 2026-12-09). So the request's
  "drop raw_gold → existing smelt path" assumption is false: the conversion is a **craft**
  (the recipe is in the pinned DB: 3×3 of item 1045 → result 846 ×1, verified), and
  `gold_nugget` is today on the **junk-drop list** (`JUNK_ITEMS`, `constants.py:525` —
  the comment there: "gold nuggets from a piglin barter that only spends ingots").
  `_junk_carried` (`predicates.py:3742-3752`) would shed every mined nugget. Mining
  without reversing that is mining to throw the haul away.

**(b) Why barter never fired to effect in run311.** It fired once — it2, with the 3
ingots it had, for 0 pearls — and then the route died for four separate reasons, in
order of weight:

1. **No supply.** After it2 the pack held 0 ingots; nothing in the Nether could make
   more (scope (a) above). `_barter_pearls_wanted` requires `gold_ingot > 0`
   (`predicates.py:3105-3106`), so the label correctly vanished.
2. **No return trip.** The 16 ingots dug at it69–80 could only be spent down there; the
   endgame `enter_portal` mismatch (above) kept the bot home.
3. **The odds.** A piglin rolls once per ingot; the pearl entry is ~2 % for 2–4 pearls
   (`docs/stronghold.md:61`: ≈ 0.06 pearls per ingot). 3 ingots ≈ nothing; even 16 buys
   roughly one pearl (`constants.py:836-837`).
4. **Ladder order.** An enderman in reach outranks barter (`planner.py:762-773`, the
   run168 rationale), and `smelt_gold`/`drop_junk` sit above barter too
   (`planner.py:788-799`). Moot in run311 — the Nether phase was 3 ticks — but it is the
   standing competition scope (i) has to weigh.

Note what run311 does **not** show: the bot was never gold-less *choosing* enderman-hunt
over barter. Both `hunt_enderman` ticks (it27, it244) were Overworld, where barter cannot
fire at all by design (`_in_nether` gate, `predicates.py:3103`). The user's impression
"barter never offered" is half wrong: it was offered in the only Nether phase (it1, it2);
what never happened is a Nether phase *with gold to spend and time to spend it*.

## What exists today (verified 2026-12-09)

- **Constants** (`constants.py:818-844`): `GOLD_HELMET_INGOTS = 5`, `GOLD_ORE =
  "gold_ore"`, `RAW_GOLD`, `GOLD_INGOT`, `GOLD_BARTER_RESERVE = 16`,
  `BARTER_GOLD_BUDGET = 8` (max ingots per barter call; resolver `planner.py:1830-1844`),
  `BARTER_PEARL_BATCH = 8`, `BARTER_MAX_ATTEMPTS = 2`, `BARTER_PIGLIN_RANGE = 32`;
  `SMELT_BATCH = 3` (`constants.py:211`); `NETHER_PICKAXES = 2`.
- **Barter predicate** `_barter_pearls_wanted` (`predicates.py:3095-3111`): in the
  Nether + pearls owed + ingots > 0 + attempts < 2 + an adult piglin within 32 m (the
  server's `barter` demands an exact loaded adult `entityId`, `docs/stronghold.md:66`).
- **Reserve predicate** `_gold_reserve_short` (`predicates.py:3072-3092`):
  `nether_expedition_complete` + attempts < 2 + owed > 0 + `ingot + raw < 16`; gated on
  the rod haul being home per the user's "Gold für Welle 2 erst in Welle 2 abbauen"
  (docstring quote, `predicates.py:3083-3086`). The lull dig that serves it is
  `mine_gold_reserve` (`predicates.py:3142-3171`, resolver `planner.py:1745-1755`).
- **Smelt path** `_nether_barter_smelt_wanted` (`predicates.py:3114-3139`) + ladder slot
  (`planner.py:792-797`): converts carried raw gold to ingots down there before the wave
  roams for endermen it cannot pay with (the run310 fix, `740242c`).
- **Pearl-wave ladder** (`planner.py:751-825`, `_pearl_wave_trip` branch), verified
  order: `hunt_enderman` (762) → `gather_scaffold` (774) → `gather_mushrooms` (781) →
  `leave_nether`/`explore` (786) → `drop_junk` (788) → `smelt_gold` (792) →
  `barter_pearls` (798) → `gather_scaffold` (800) → `leave_nether` leash (809) →
  `search_enderman` (815) → `leave_nether` (820). (Doc drift: `docs/stronghold.md:94`
  still describes the ladder as "barter_pearls → hunt_enderman → …" from 2026-10-28; the
  code moved barter below the hunt on the run168 evidence.)
- **Scans** (`perception.py:24-121`): `RESOURCE_NAMES` sits at the eight-name `view_blocks
  find` budget; `CHAIN_NAMES` has 7 (includes `gold_ore`, comment: "that call takes at
  most eight names"); `NETHER_CHAIN_NAMES` has 4 (`nether_bricks`, `nether_brick_fence`,
  `nether_brick_stairs`, `spawner`), read only in the Nether, at `FORTRESS_RADIUS = 256`.
- **Junk and keep lists**: `JUNK_ITEMS` includes `gold_nugget` (`constants.py:514-525`);
  `_junk_carried` feeds `drop_junk` (`predicates.py:3742-3752`); the base-stow whitelist
  `KEEP_MATERIALS` (`predicates.py:3480-3516`) has `raw_gold`, `gold_ingot` — but not
  `gold_nugget`.
- **Resolver hardening gap**: `mine_gold`/`mine_gold_reserve` (`planner.py:1738-1755`)
  carry **no explicit dimension check**; they are Overworld-only by their offer gates and
  by the scan name alone. Harmless today, one predicate away from a bug the moment a
  Nether gold label shares the resolver shape.
- **Server side** (`mine-ai-mcp`, `bot-run` @ `d8dfac7`, MC 1.21.4):
  - `barter` exists (`src/actions/barter/`): contract `piglin_id`, `item_name`, `count`
    (default 1), `gold_budget` (nonneg); the action handles the piglin inspecting gold and
    re-routing when it moves.
  - `collect-block` is generic: `block_name` via `registryNameSchema` (optional
    `minecraft:` prefix), a mineability decision from the registry materials, no dimension
    allowlist and no Overworld-only gate (`src/actions/collect-block/contract.ts`,
    `collect-block.ts:151`, `src/world/tool-tiers.ts` `harvestTier`).
  - `view-blocks` accepts any valid registry name (`unknownBlock` fires only for names
    Minecraft does not have — `src/actions/view-blocks/contract.ts:172`);
    `nether_gold_ore` is valid, so a scan group needs no server change.
  - `craft_item` is a recursive planner over the pinned 1.21.4 recipe DB
    (`src/actions/crafting.ts`); the 9-nugget → 1-ingot recipe is in that DB (verified
    above), so a `craft_gold_ingot` call plans with no server change.
  - `smelt-item` is generic; there is no vanilla smelt recipe for nuggets (correctly —
    the conversion is crafting, not smelting).
  - **Conclusion: the server needs nothing for the core loop.** Probes below confirm it
    live before any brain code ships.
- **Game mechanics, wiki-verified 2026-12-09** (`minecraft.wiki/w/Piglin`,
  `/w/Nether_Gold_Ore`): piglins are neutral on sight while the player wears **any** gold
  armour — but they turn hostile when **provoked**, and "nearby gold-related blocks being
  destroyed (including nether gold ore)" is provocation, *even while wearing gold*.
  Zombified piglins ignore gold entirely (run311's killer). Nether gold ore: any pickaxe
  drops it, 2–6 nuggets per block, Fortune raises the count.

## Scope

Two readings of "das richtige Gold", one plan:

- **(i) Barter as an equal candidate in every pearl wave when gold is held.** The
  investigation shrinks this: at offer level barter already fires whenever ingots are held
  (run311 it1–it2 proves it — both labels were candidates on the same tick). What blocks
  it is (1) supply — the reason scope (ii) exists; (2) `BARTER_MAX_ATTEMPTS = 2`, which
  writes the route off after two calls; (3) ladder placement below `smelt_gold`/`drop_junk`
  (minor, and defensible); (4) `hunt_enderman` outranking it when an enderman is in reach
  (deliberate, run168). So (i) is a **decision**, not a build: keep or raise the cap, and
  whether barter moves up the ladder.
- **(ii) `nether_gold_ore` mining.** The real build, and it is not the simple version the
  request imagined: nuggets, not raw gold; craft, not smelt; a junk-list reversal; a
  piglin-provocation safety gate; and a conversion step that needs a crafting table the
  wave kit does not currently guarantee.

**Together or separate:** one design, two phases, both landing before the next training
run. Phase 1 = supply (scan, labels, resolver, conversion, junk reversal) — verifiable on
its own (mine, keep, convert, hold ingots). Phase 2 = the cap/ladder decisions from (i),
taken on phase 1's live evidence rather than guessed now. Phase 2 may turn out to be a
one-constant change; that is the point of ordering them this way.

**The 2-trade cap and the 16-ingot reserve — keep for v1.** The cap's rationale
(`constants.py:835-840`) was "without the cap the lull would keep digging gold for a
barter that keeps missing" — an Overworld-dig argument. Nether mining weakens it (supply
is local, no lull dig to burn), which makes a demand-based cap discussable — but not
before a run shows what the supply actually yields. `GOLD_BARTER_RESERVE = 16` stays: at
≈ 0.06 pearls/ingot it buys about one pearl, and 16 ingots of nuggets is 24–72 ore blocks
— a raise multiplies the dig before the yield is known.

**Interaction with the Overworld wave-2 reserve design: complement, not replace.** The
Overworld lull dig stays — the helmet (5 ingots) must exist *before* the crossing
(`_nether_departure_ready`, `predicates.py:2505-2510`), and no Nether mine can feed that:
the pass gates the trip, so Nether gold can only ever be trip-supply. The helmet-recovery
chain (`_gold_helmet_recovery_steps`, `predicates.py:3204-3231`) likewise stays
Overworld-only — and the provocation gate below makes the two consistent: a wave whose
pass is gone ends (`_piglin_pass_gone`) before any mining could start, so Nether gold can
never become the helmet's source by accident. The reserve stays Overworld-mined for v1;
Nether gold is a **top-up in the wave that spends it** — literally the user's "Welle 2"
rule, applied one dimension deeper.

**The endgame `enter_portal` mismatch is a separate defect** (run311 it352–360, above).
It is named here because it is the reason a 16-ingot reserve went unspent, and because
any proof of this design needs the bot to actually make the return crossing — but the fix
(offer/resolver agreement on the portal cell, the `_way_home_known` shape) belongs to its
own change with its own tests.

## Server side

No code expected. Verify by probe on a live host before the brain patch ships (project
rule: server first):

1. `view_blocks find {block_names: ["nether_gold_ore"]}` in the Nether — names accepted,
   hits listed (the scan group's premise).
2. `collect_block {block_name: "nether_gold_ore", count: 4}` with any pickaxe — drops
   land as `gold_nugget` (the data says so; the live host confirms the mineflayer path).
3. `craft_item {items: [{item_name: "gold_ingot"}]}` holding 9 nuggets — the planner DB
   resolves the 3×3 recipe (verified in the pinned data; the probe confirms the live
   planner, which has known gaps elsewhere per `docs/fishing-design.md`).
4. One `barter` call beside an adult piglin with a gold helmet worn — the route run311
   it2 already exercised; a re-check costs nothing.

If any probe fails, a server patch branch (`patch-nether-gold` off `bot-run`) follows the
`fish` pattern (`docs/fishing-design.md`, Rollout); otherwise the server is untouched and
the rollout order degenerates to "brain patch, then live proof".

## Brain side — the change list

1. **Perception — the scan.** Add `"nether_gold_ore"` to `NETHER_CHAIN_NAMES`
   (`perception.py:91`): 4 → 5 names, inside the eight-name call budget, and the group is
   read Nether-only, so no Overworld noise. Hits land in the state's nether resources
   where `_nether_gold_ore_available` can read them; add the name to `NAMED_RESOURCES`
   (`perception.py:120-121`) so the narrative names a visible deposit. The group's
   `FORTRESS_RADIUS = 256` reads ore well past mining distance — fine: a hit is a heading,
   the dig walks to it.
2. **Constants** (`actions/constants.py`): `NETHER_GOLD_ORE = "nether_gold_ore"`,
   `GOLD_NUGGET = "gold_nugget"`, `NUGGETS_PER_INGOT = 9`; an `ORE_MIN_TIER` entry
   `"nether_gold_ore": 1` (tier 1 = any pickaxe; the data's `harvestTools` includes the
   wooden pickaxe — comment the contrast with `gold_ore`'s iron tier, `constants.py:168`);
   **remove `"gold_nugget"` from `JUNK_ITEMS`** (`constants.py:525`) with a comment
   naming the reversal (it was junk only while no step consumed it; the barter nuggets the
   old comment saw are now craftable supply); **add `"gold_nugget"` to `KEEP_MATERIALS`**
   (`predicates.py:3480-3516`, next to `raw_gold`) so a base `stow_surplus` files nuggets
   instead of treating them as surplus-by-default.
3. **Labels** (`CRITERIA`, `constants.py`): two new, in the repo's voice —
   `mine_nether_gold`: "mine nether gold ore for barter gold: any pickaxe drops it, and it
   yields nuggets — nine to an ingot"; `craft_gold_ingot`: "craft 9 gold nuggets into an
   ingot at the table — the Nether's own gold needs no furnace". Both served zero-shot
   through the dynamic criteria rendering (the `fish_food` pattern,
   `docs/fishing-design.md` brain-side 3/7). `verify.py`'s label list (pattern at
   `verify.py:144`) gains both.
4. **Predicates** (`actions/predicates.py`):
   - `_nether_gold_ore_available(gs)` — mirror `_gold_ore_available` (`3028-3036`) on the
     new scan name.
   - `_nether_barter_gold_wanted(gs)` — in the Nether + pearl wave + owed > 0 + attempts <
     cap + carried value (`gold_ingot + gold_nugget // 9`) below the wave's want: the
     offer predicate for `mine_nether_gold`.
   - `_piglin_provocation_safe(gs)` — no piglin within `PIGLIN_PROVOKE_M = 16` (new
     constant; the wiki says "nearby" without a number — 16 m is the conservative half of
     `BARTER_PIGLIN_RANGE`, tunable on live evidence). Wearing the gold helmet does **not**
     exempt this: breaking gold blocks provokes piglins even in gold (wiki, above). The pass
     itself stays required — `_piglin_pass_gone` already ends the wave without it, so the
     gate composes with the existing one rather than replacing it.
   - Ladder placement (`planner.py:751-825`): `mine_nether_gold` and `craft_gold_ingot`
     go **below** `barter_pearls`/`smelt_gold` and **above** `search_enderman` — a wave
     with gold in hand barters first; a wave with nuggets and a table converts first; a
     wave with neither digs before it marches the frontier for an enderman it cannot pay
     with. Urgent steps (hunt in reach, scaffold, food, return rules, leash) keep their
     ranks untouched.
5. **Resolvers** (`actions/planner.py`):
   - `mine_nether_gold` → `collect_block {block_name: NETHER_GOLD_ORE, count: sized to
     the shortfall}` with a **hard `_in_nether(gs)` check** in the resolver — the lesson
     of the Overworld gates is that the offer side is not the last line. Count sizing:
     one call for the shortfall, bounded inside the 300 s executor wait (a small patch is
     a few dozen blocks; `collect_block` walks and mines).
   - `craft_gold_ingot` → `craft_item {items: [{item_name: GOLD_INGOT, count:
     floor(nuggets / 9)}]}`, gated on a **carried crafting table** (3×3 recipe; mirror
     `craft_gold_helmet`, `planner.py:1794-1800`). The kit question is open question 3:
     the departure kit does not guarantee a table, so v1 converts opportunistically and
     the offer simply stays dark without one.
   - **Harden `mine_gold`/`mine_gold_reserve`** (`planner.py:1738-1755`) with an explicit
     `not _in_nether(gs)`: one line each, same shape as the new resolver's gate, so the
     Overworld-only intent survives any future refactor that moves the offer gates.
6. **Reserve accounting.** `_gold_reserve_short` (`predicates.py:3088-3092`) counts
   `ingot + raw`; extend to `ingot + raw + nugget // 9` so a wave carrying nuggets is not
   re-dug for gold it already holds in another form. Same reading for the want side of
   `_nether_barter_smelt_wanted`/`_gold_ingots_wanted` where raw is counted — keep the
   change minimal and test-driven (every new test fails without its change, repo rule).
7. **Verify** (`verify.py`): `mine_nether_gold` progress = `gold_nugget` gained (not the
   generic `inv_up` — a session that broke ore and picked up nothing is not progress);
   `craft_gold_ingot` progress = `gold_ingot` gained with nuggets down by a multiple of 9.
8. **Timing and stalls.** Both steps land inventory deltas inside one tick each
   (collect, craft), so the stall detector sees progress; no `wait_hold_s` involvement.
   The provocation gate can make the label flicker off while a piglin wanders near — the
   same shape as `_safe_enderman_hunt`'s reach gate, and Laya picks among whatever the
   tick offers.
9. **Dataset / training.** New labels flow through `decisions.jsonl` → `dataset.py` with
   no vocabulary change; zero-shot from day one; check the hold-out on the new rows after
   a run or two (the `fish_food` pattern).
10. **Tests** (`tests/`): offer-gate tests (Nether-only, owed > 0, cap, provocation
    radius, pass required), resolver tests (hard dimension gate on all three gold labels,
    count sizing, craft count from nuggets), junk-reversal tests (nuggets not dropped by
    `drop_junk`; `stow_surplus` keeps them), predicate tests (`_nether_gold_ore_available`,
    `_nether_barter_gold_wanted`, reserve accounting with nuggets), `ORE_MIN_TIER` entry.
    `uv run pytest tests/ -q` stays green; every new test fails without its change.

## What does not change

- **The Overworld gold chain.** `mine_gold`, `mine_gold_reserve`, `smelt_gold`,
  `craft_gold_helmet`, the lull dig and the daylight rule (`predicates.py:3246-3250`) —
  untouched. The helmet is still dug, smelted and crafted at the base; Nether gold never
  feeds it.
- **The barter economics constants.** `GOLD_BARTER_RESERVE = 16`, `BARTER_MAX_ATTEMPTS = 2`,
  `BARTER_GOLD_BUDGET = 8`, `BARTER_PIGLIN_RANGE = 32` — v1 keeps all four; phase 2
  decides the cap on evidence.
- **The server's barter, collect-block, craft-item and smelt-item actions** — all already
  generic enough (verified above).
- **The wave machinery.** Leash (`_nether_haul_leashed`), food gate, scaffold logic,
  `_pearls_owed`, `PEARL_WAVE_MAX_TRIPS` — untouched; the new labels slot into the ladder
  without reordering anything above them.
- **The helmet-recovery chain** (`predicates.py:3204-3231`) — Overworld-only by design and
  by the provocation gate's composition with `_piglin_pass_gone`.
- **Goal and tech tree.** No new milestone, no latch; gold supply is strategy, not progress.

## Rollout

1. **Server probes** (no code, live host): the four probes above. A failing probe opens a
   server patch branch first (`patch-nether-gold` off `bot-run` → `bun run test` → merge →
   host restart); a passing one leaves the server untouched.
2. **Brain patch**: constants + perception + predicates + planner + verify per the change
   list → `uv run pytest tests/ -q` green, every new test failing without its change.
3. **Targeted live proof before the next training run** (project rule): a world snapshot
   with the gate lit, the helmet worn and a Nether deposit nearby (`lab.sh save/restore`
   removes the seed lottery). The report must show: `nether_gold_ore` scan hits,
   `mine_nether_gold` offered and resolved, **nuggets kept, not dropped**,
   `craft_gold_ingot` firing once nine are carried with a table, barter spending converted
   ingots, no new stall window. Diff against the run311 baseline report.
4. **Attribute** any defect to brain vs server (two runs, same `mcp_commit` → brain), fix
   within the lab skill's boundary, re-run.

## Open points

1. **"Das richtige Gold" — (a) or (b)?** This plan covers both, but (a) needs no build
   (barter is already an equal offer when gold is held — run311 it1). Confirm the ask is
   (b)'s supply; if (a) alone was meant, the answer is "already true, nothing to do" plus
   the cap decision.
2. **The cap, once supply exists.** Keep `BARTER_MAX_ATTEMPTS = 2`, or make it
   demand-based (spend while owed > 0 and the wave holds gold)? Phase 2, on phase 1's
   live yield data — a 16-ingot reserve buys ≈ 1 pearl, so the honest question is whether
   barter is a pearl route at all or a supplement to enderman hunting.
3. **The crafting table in the wave kit.** Nugget → ingot needs a 3×3 table; the departure
   kit does not guarantee one. Carry one (a slot of the wave's pack) or convert only when
   a table happens to ride along? v1 converts opportunistically; a kit change is a
   one-line decision if the live proof shows waves routinely arriving table-less.
4. **The provocation radius.** The wiki names no number for "nearby"; `PIGLIN_PROVOKE_M =
   16` is a starting guess. Tune on the live proof (a piglin that turned hostile at 20 m says the
   constant is wrong in the cheap direction).
5. **The `enter_portal` endgame defect** (run311 it352–360: offer gate passes on latched
   `portal_lit`, resolver needs a portal cell in the scan, the relocated base has none 550 m
   away). Fix in this scope or as its own defect? It is the reason run311's 16 ingots died
   in the pack, and any live proof of this design needs return crossings to work — but it
   deserves its own tests and its own report line either way.

## Risks

- **The nugget economy is slow.** 2–6 nuggets per block, 9 per ingot: a 16-ingot reserve
  is 24–72 blocks of digging, and a wave could spend most of its trip mining. Mitigations:
  count sizing bounded inside the executor wait, the leash and return rules untouched, the
  cap still 2 — and phase 2 exists precisely to price this out.
- **Provocation draws packs.** Mining near piglins turns them hostile even in gold;
  zombified piglins are hostile regardless (run311's death). The 16 m gate is a guess;
  worst case it is too permissive and a wave eats a fight — the same risk class the
  enderman hunt already carries.
- **The junk reversal regresses pack hygiene.** Barter-miss nuggets now accumulate
  instead of shedding. They are craftable, so accumulation is supply, not litter — but
  `_hoard_surplus`/`stow_surplus` at the base must know them (hence the `KEEP_MATERIALS`
  entry) or run-base packs grow a nugget stack nothing reads.
- **Ladder churn moves the trained candidate distribution.** New labels are zero-shot, but
  the offer composition a pearl wave sees changes; the hold-out on the new rows is the
  check (change list 9), and phase 2's reordering is deferred until that data exists.
- **Scan noise.** `nether_gold_ore` rides the 256 m landmark group; patches are sparse, so
  hits should be rare — but a lava-filled cavern full of ore reads as "mine here" from 200 m
  away, and the dig's walk is the wave's risk budget. The leash bounds it; the live proof
  reads the first scan's hit count to size any cap.