#!/usr/bin/env bash
# The lab's lifecycle: world (Docker), MCP host (bun), run (mlaya), viewer (node), report (analyze).
#
#   ./scripts/lab.sh up [--n 1000] [--fresh] [--ignore-goal]  start world, host, viewer, run
#   ./scripts/lab.sh up --iron-armor                          craft the iron armour set before diamond (default: skip it)
#   ./scripts/lab.sh up --no-viewer                           the same, without the live view
#   ./scripts/lab.sh up --fresh --no-run                       setup only (world/host/viewer/probe), no mlaya loop
#   ./scripts/lab.sh up --observe                              also run the read-only observer sidecar (-> runs/observer.jsonl)
#   ./scripts/lab.sh up --use-observer-better                  run the observer IN the loop and take its `better` on a disagree (writes runs/observer.jsonl itself; not with --observe)
#   ./scripts/lab.sh save <name> [--force]                     stop the world, snapshot world + bot ledger together under runs/.lab/saves/<name>
#   ./scripts/lab.sh restore <name>                            stop the world, roll world + ledger back to a snapshot (then `lab.sh up` without --fresh)
#   ./scripts/lab.sh saves                                      list the snapshots and what each holds
#   ./scripts/lab.sh status                                    JSON: world, viewer, host, run, observer, last tick
#   ./scripts/lab.sh analyze [--baseline runs/history/…]       report for the newest log
#   ./scripts/lab.sh report [run number]                        write the finished run's report
#   ./scripts/lab.sh archive [run number]                       archive a stopped run's live logs (decisions/system2/observer) without starting a run
#   ./scripts/lab.sh dataset [flags]                            fine-tuning corpus from every archived run
#   ./scripts/lab.sh viewer [up|down|status]                   the LayaView spectator client alone
#   ./scripts/lab.sh console "op LayaView"                      server console command
#   ./scripts/lab.sh down [--run-only]                         stop run, host, viewer, world
#
# Rules the lab enforces: one run at a time (lock file), a run only starts when the world
# and the host are both healthy, the previous decisions log is archived first, and a run that
# ends writes its own report -- nobody has to ask for the analysis. A watchdog monitors the
# server log for freezes (Watchdog tick timeouts) and terminates the run if detected, preventing
# multi-hour hangs when the server becomes unresponsive.
# Every long-lived process (host, run, observer, watchdog, report watcher, viewer) is started in a
# session of its own via scripts/detach.sh: the shell or app that started `up` can end, and the run
# keeps playing. Stop a run with `lab.sh down`, never by closing its parent.
set -uo pipefail

# `BASH_SOURCE`, not `$0`: the report watcher sources this file (`lab.sh __library`) and `$0` is
# then the watcher's shell, while the repository is still the one this file sits in.
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
MCP_REPO="/Users/thtesche/VibeCoding/mine-ai-mcp"
# The host always runs from our own server branch: the patches the runs need live there.
MCP_BRANCH="bot-run"
# The bot's ledger (action_executions, events, frontier) is what the loop reads back as
# "this world already stands". Keeping it beside the world makes a fresh world actually fresh.
MCP_DATA_ROOT="$REPO/runs/.lab/bot-data"
# Players that get operator rights on every world start. A dedicated server has an empty
# ops list, unlike a singleplayer LAN world where the host is automatically OP. The UUID a
# client uses is not the name-derived offline one, so the lab remembers the UUID the server
# actually assigns and reseeds ops.json before each world start.
OPS_USERS=("Sanskrita" "LayaView")
COMPOSE="$REPO/infra/docker-compose.yml"
STATE="$REPO/runs/.lab"
# Where `save`/`restore` keep their anchors. Each snapshot is a folder holding a copy of the
# world and the matching bot ledger, so a run can start from an End-portal state instead of
# trekking there from nothing (plan prepare_end_dragon, Strang 0). Under runs/.lab so it rides
# with the rest of the lab's own state and a repo checkout never carries a world copy.
SAVES="$STATE/saves"
WORLD="$REPO/infra/world"
OPS_KNOWN="$STATE/ops-known.json"
PY="$REPO/.venv/bin/python"
# Every long-lived process the lab starts goes through this: it puts the command into a session
# of its own, so the shell, app or harness that started `up` cannot take the run down with it
# (runs 251 and 252 died as a whole process group, five processes at once, no traceback and no
# end JSON - see scripts/detach.sh). `$!` stays the pid of the command itself.
DETACH="$REPO/scripts/detach.sh"
MCP_PORT=25575
MC_PORT=25565
# The live view: a spectator client (LayaView) that watches the bot in the browser. It is an
# add-on, never a dependency of a run - see start_viewer.
VIEWER="$REPO/viewer"
VIEWER_PORT=3006
VIEWER_PID="$STATE/viewer.pid"
VIEWER_STATE="$STATE/viewer-state.json"

mkdir -p "$STATE"

log() { printf '%s\n' "$*"; }

# Set by `--fresh` for the length of one `up`: it turns off the host-as-world-proof (see
# `world_ready`) because the world the host is connected to is the one the wipe just deleted.
FRESH_WIPE=0

world_up() {
  # `timeout` because a stalled daemon must not hang the lab: an unreachable container is
  # treated as down, and `up` starts it again.
  timeout 15 docker compose -f "$COMPOSE" ps --format '{{.Name}} {{.State}}' 2>/dev/null | grep -q running
}

host_up() {
  pgrep -f 'src/server/host.ts' >/dev/null 2>&1
}

# The host must run from `bot-run`. A clean tree is switched silently; a dirty one is not
# touched, because a half-applied patch under a running bot is worse than no patch.
ensure_mcp_branch() {
  branch=$(git -C "$MCP_REPO" rev-parse --abbrev-ref HEAD 2>/dev/null)
  if [[ "$branch" == "$MCP_BRANCH" ]]; then
    return 0
  fi
  if [[ -z "$(git -C "$MCP_REPO" status --porcelain)" ]]; then
    git -C "$MCP_REPO" checkout "$MCP_BRANCH" >/dev/null
    log "MCP repo switched from $branch to $MCP_BRANCH"
    return 0
  fi
  log "MCP repo is on '$branch' with uncommitted changes - the host must run from $MCP_BRANCH"
  return 1
}

mcp_commit() {
  git -C "$MCP_REPO" rev-parse --short HEAD 2>/dev/null
}

run_up() {
  [[ -f "$STATE/run.pid" ]] && kill -0 "$(cat "$STATE/run.pid")" 2>/dev/null
}

# Operator rights for the lab's players. Being in ops.json is not enough: the entry needs a
# permission level above 0, and the UUID must be the one the client actually presents.
seed_ops() {
  mkdir -p "$REPO/infra/world"
  [[ -f "$OPS_KNOWN" ]] || return 0
  "$PY" - "$OPS_KNOWN" "$REPO/infra/world/ops.json" <<'EOF'
import json, sys
known = json.load(open(sys.argv[1]))
ops = [{"uuid": u, "name": n, "level": 4, "bypassesPlayerLimit": False}
       for n, u in known.items()]
open(sys.argv[2], "w").write(json.dumps(ops, indent=2) + "\n")
EOF
  log "ops seeded for $(IFS=' '; echo "${OPS_USERS[*]}")"
}

# The world's own log file is bind-mounted, so it is a faster and steadier readiness signal
# than the Docker log API, which stalls when the daemon is busy. Either source is enough.
# A host that is connected to the world is the third proof: the server is up and playable,
# whatever the log file happens to hold (live: `latest.log` rotated to its tail and the gate
# refused a world the bot was playing in).
world_ready() {
  nc -z -w 1 127.0.0.1 "$MC_PORT" 2>/dev/null || return 1
  grep -q 'Done (' "$REPO/infra/world/logs/latest.log" 2>/dev/null && return 0
  timeout 15 docker compose -f "$COMPOSE" logs world 2>/dev/null | grep -q 'Done (' && return 0
  # A host that is connected is not proof after a wipe: its mineflayer session is holding a
  # world that no longer exists (live, run296: `--fresh` deleted the world, the old host kept
  # reporting `connected`, the gate opened while the server was still unpacking its jars, and
  # the runtime the lab then started timed out joining a server that did not listen yet).
  [[ $FRESH_WIPE == 1 ]] && return 1
  host_connected
}

wait_world() {
  for ((i = 0; i < 120; i++)); do
    if world_ready; then
      return 0
    fi
    sleep 1
  done
  # Say which half of the gate failed: a closed port is a container that is not up,
  # a missing "Done (" is a server that is still generating the world or crashed.
  log "world gate failed after 120 s: port $(nc -z -w 1 127.0.0.1 "$MC_PORT" >/dev/null 2>&1 && echo open || echo closed), 'Done (' in the log $(world_ready && echo yes || echo no)"
  return 1
}

# A host that answers /health but is not connected to the world is not usable: the
# transport is up, the bot is not. `ok` and `minecraft.connected` are the real gate.
host_connected() {
  body=$(curl -s -m 3 "http://127.0.0.1:$MCP_PORT/health")
  [[ -n "$body" ]] && printf '%s' "$body" | "$PY" -c '
import json, sys
d = json.load(sys.stdin)
sys.exit(0 if d.get("ok") and (d.get("minecraft") or {}).get("connected") else 1)
'
}

wait_host() {
  for ((i = 0; i < 60; i++)); do
    if host_connected; then
      return 0
    fi
    sleep 1
  done
  return 1
}

start_host() {
  # A killed host releases port 25575 only when its process is actually gone. Starting
  # too early fails with "port in use" and leaves the lab with no host at all.
  for ((i = 0; i < 20; i++)); do
    nc -z -w 1 127.0.0.1 "$MCP_PORT" 2>/dev/null || break
    sleep 1
  done
  # NAV_FAILURE_TIMEOUT_MS / NAV_PRIMARY_TIMEOUT_MS raise the pathfinder's inline
  # search budgets for a run, to clear the long-route `search timed out ... no path`
  # stops. The failure timeout is the one that fires those stops (the host default is
  # 2000 ms, "search timed out after 2000 ms"); the lab lifts it to 4000 ms so the
  # sparse long-distance searches get twice the compute before they give up. Either
  # var overrides its default; the primary timeout is left at the host default unless set.
  local search_flags=(--search-failure-timeout-ms "${NAV_FAILURE_TIMEOUT_MS:-4000}")
  [[ -n "${NAV_PRIMARY_TIMEOUT_MS:-}" ]] && search_flags+=(--search-primary-timeout-ms "$NAV_PRIMARY_TIMEOUT_MS")
  # `${arr[@]}` on an empty array is an unbound variable in bash 3.2 (the macOS default)
  # under `set -u`, so the host would never start when no search budgets are overridden.
  # The `${arr[@]+...}` form expands to nothing when the array is empty in every bash.
  (cd "$MCP_REPO" && "$DETACH" bun src/server/host.ts --minecraft-host 127.0.0.1 \
    --minecraft-port "$MC_PORT" --username MineAI --version 1.21.4 \
    --data-root "$MCP_DATA_ROOT" ${search_flags[@]+"${search_flags[@]}"} \
    > "$REPO/runs/mcp.log" 2>&1 &)
  log "MCP host search budgets: ${search_flags[*]}"
  echo "$MCP_DATA_ROOT" > "$STATE/host_args"
  log "MCP host starting from $MCP_BRANCH @ $(mcp_commit) (log: runs/mcp.log)"
}

viewer_up() {
  [[ -f "$VIEWER_PID" ]] && kill -0 "$(cat "$VIEWER_PID")" 2>/dev/null
}

# LayaView joins the world as a spectator and prismarine-viewer renders it on :3006. The viewer
# reconnects by itself when the world restarts, so it outlives a `--fresh` without help.
# It is an add-on: node missing or the deps not installed is a line in the log, never a reason
# to refuse a run.
start_viewer() {
  if viewer_up; then
    log "viewer already running (pid $(cat "$VIEWER_PID")) - http://localhost:$VIEWER_PORT"
    return 0
  fi
  if ! command -v node >/dev/null 2>&1; then
    log "viewer not started: node is not on the path"
    return 1
  fi
  if [[ ! -d "$VIEWER/node_modules" ]]; then
    log "viewer not started: viewer/node_modules is missing - run: cd viewer && npm install"
    return 1
  fi
  # The braces keep the command substitution's pipe closed: without them the background job
  # inherits it and `$( ... )` waits for a viewer that never exits.
  pid=$( cd "$VIEWER" && { "$DETACH" node viewer.mjs --host 127.0.0.1 --port "$MC_PORT" \
    --view-port "$VIEWER_PORT" --state "$VIEWER_STATE" > "$REPO/runs/viewer.log" 2>&1 & echo $!; } )
  echo "$pid" > "$VIEWER_PID"
  log "viewer starting as LayaView (spectator) -> http://localhost:$VIEWER_PORT, log: runs/viewer.log"
  return 0
}

stop_viewer() {
  if viewer_up; then
    kill "$(cat "$VIEWER_PID")" 2>/dev/null
    rm -f "$VIEWER_PID"
    log "viewer stopped"
  fi
}

# Stop the parallel observer if --observe started one. A no-op when its pid file is absent, so it
# is safe to call unconditionally from both the post-run subshell and `down`.
stop_observer() {
  if [[ -f "$STATE/observe.pid" ]]; then
    kill "$(cat "$STATE/observe.pid")" 2>/dev/null
    rm -f "$STATE/observe.pid"
    log "observer stopped"
  fi
}

# Has the observer written a verdict for the run's last judged tick? The observer tails the live
# decision log a few seconds behind and each verdict is an LLM call, so it is the decision log's
# last action/defer/escalation iteration the observer must reach; everything else it never writes
# a verdict for. Exit 0 once its last-written iteration has caught that target (or there is nothing
# to judge yet), 1 while it is still behind.
observer_caught_up() {
  "$PY" - "$REPO/runs/decisions.jsonl" "$REPO/runs/observer.jsonl" <<'PY'
import json, sys


def last_iteration(path, stages=None):
    last = None
    try:
        handle = open(path, encoding="utf-8")
    except OSError:
        return None
    with handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except Exception:
                continue
            if stages is not None and rec.get("stage") not in stages:
                continue
            it = rec.get("iteration")
            if isinstance(it, int):
                last = it
    return last


target = last_iteration(sys.argv[1], {"action", "defer", "escalation"})
written = last_iteration(sys.argv[2])
sys.exit(0 if target is None or (written is not None and written >= target) else 1)
PY
}

# How many verdicts the observer has written so far. The drain uses it to tell a sidecar that is
# still working through the tail from one that has gone silent.
observer_verdicts() {
  wc -l < "$REPO/runs/observer.jsonl" 2>/dev/null || echo 0
}

# Let the observer finish judging the run's tail before the report reads its log and the sidecar is
# stopped. Reporting or killing it the instant the run ends truncated the archived observer log
# against the decisions it was judging -- the join in `mlaya.analysis` then showed fewer judgments
# than ticks for no real reason, and the dropped verdicts were the run's last and most telling ones
# (a death, the final stall).
#
# Exact catch-up alone is not enough. When the tailer falls behind by more than `[observer] max_lag`
# lines in one read, `Observer.ingest` drops routine ticks on purpose (`sampled and event is None`)
# so the story can catch up - and a dropped tick is never written, so the last-written iteration can
# never reach the target however long we wait. The drain therefore ends on whichever comes first:
# the verdict for the last judgeable tick, or the sidecar going quiet for longer than its slowest
# verdict this run (run251: 62.6s, run247: 74.5s - hence 90s), which is the honest signal that the
# tail it did not write is not coming. A hard bound keeps a wedged sidecar from holding the report
# forever. A no-op without --observe.
wait_observer_drained() {
  [[ $observe == 1 && -f "$STATE/observe.pid" ]] || return 0
  local pid deadline quiet seen now
  pid=$(cat "$STATE/observe.pid")
  deadline=$(( $(date +%s) + 240 ))
  quiet=$(( $(date +%s) + 90 ))
  seen=$(observer_verdicts)
  while kill -0 "$pid" 2>/dev/null; do
    observer_caught_up && break
    now=$(observer_verdicts)
    if [[ $now -gt $seen ]]; then
      # A verdict landed: the sidecar is still working the tail, so the quiet clock restarts.
      seen=$now
      quiet=$(( $(date +%s) + 90 ))
    elif [[ $(date +%s) -ge $quiet ]]; then
      log "observer quiet for 90s - the tail it skipped will not arrive; reporting what it has"
      break
    fi
    if [[ $(date +%s) -ge $deadline ]]; then
      log "observer drain timed out after 240s; reporting what it has written"
      break
    fi
    sleep 2
  done
}

next_run_number() {  max=0
  for f in "$REPO"/runs/run*.log "$REPO"/runs/history/decisions-run*.jsonl; do
    n=$(basename "$f" | sed -n 's/.*run\([0-9]*\).*/\1/p')
    [[ -n "$n" && "$n" -gt "$max" ]] && max="$n"
  done
  echo $((max + 1))
}

# The comparison run is the newest archived log that is long enough to mean something, and
# preferably one that ran to its iteration limit. An aborted run is not a baseline: run 145
# reported against run 144, which died at iteration 5, and every line of that diff said
# "+124 ticks" about a run that never started; run 148 diffed against run 146, cut off at 40
# ticks by the shell timeout that killed it.
BASELINE_MIN_TICKS=100
pick_baseline() {
  fallback=""
  for ((n = $1 - 1; n >= 1; n--)); do
    f="$REPO/runs/history/decisions-run$n.jsonl"
    [[ -f "$f" ]] || continue
    [[ "$(wc -l < "$f")" -ge $BASELINE_MIN_TICKS ]] || continue
    # The run's own end line says whether it finished or was cut short.
    if grep -q '"stop": *"limit"' "$REPO/runs/run$n.log" 2>/dev/null; then
      echo "$f"; return 0
    fi
    [[ -z "$fallback" ]] && fallback="$f"
  done
  [[ -n "$fallback" ]] && { echo "$fallback"; return 0; }
  return 1
}

# A finished run reports itself. The JSON summary and the markdown go next to the archived log,
# so the next `up` can diff against it without anyone remembering to ask. `analyze` reads the
# end JSON from the newest runs/run*.log, which is still this run's at that moment.
report_run() {
  run_no="${1:-$(cat "$STATE/run_number" 2>/dev/null)}"
  [[ -n "$run_no" ]] || return 0
  log_file="$REPO/runs/decisions.jsonl"
  archived="$REPO/runs/history/decisions-run$run_no.jsonl"
  # Asked for a run by number: report the archived log, not the one the next run is writing.
  if [[ $# -ge 1 && -f "$archived" ]]; then log_file="$archived"; fi
  baseline=$(pick_baseline "$run_no") || baseline=""
  out_md="$REPO/runs/history/report-run$run_no.md"
  out_json="$REPO/runs/history/summary-run$run_no.json"
  # The run's own log carries the end JSON; without it the report reads the newest run's.
  run_log="$REPO/runs/run$run_no.log"
  extra=()
  [[ -f "$run_log" ]] && extra=(--run-log "$run_log")
  if [[ -f "$baseline" ]]; then
    "$PY" -m mlaya.cli analyze --log "$log_file" ${extra[@]+"${extra[@]}"} \
      --baseline "$baseline" --out "$out_md" > "$out_json" 2>&1
  else
    "$PY" -m mlaya.cli analyze --log "$log_file" ${extra[@]+"${extra[@]}"} \
      --out "$out_md" > "$out_json" 2>&1
  fi
  log "run $run_no reported: runs/history/report-run$run_no.md"
}

# `up` archives the live logs right before the next run claims runs/decisions.jsonl, so a
# stopped run's logs stay in the live path until then - and `mlaya dataset --log …` only reads
# what is archived. `archive` performs the same mv by hand, for the run in the state (or the
# number given), without starting anything. It deliberately leaves no empty runs/decisions.jsonl
# behind: an empty file in the live path would be archived over this run's real archive by the
# next `up` (mv to run<no-1>). The loop creates the file itself on its first append.
cmd_archive() {
  run_no="${1:-$(cat "$STATE/run_number" 2>/dev/null)}"
  [[ -n "$run_no" ]] || { log "no run number - nothing to archive"; return 1; }
  if [[ -f "$STATE/run.pid" ]] && kill -0 "$(cat "$STATE/run.pid")" 2>/dev/null; then
    log "run $run_no is still alive (pid $(cat "$STATE/run.pid")) - stop it first: lab.sh down"
    return 1
  fi
  if [[ -f "$STATE/observe.pid" ]] && kill -0 "$(cat "$STATE/observe.pid")" 2>/dev/null; then
    log "the observer is still alive (pid $(cat "$STATE/observe.pid")) - stop it first: lab.sh down"
    return 1
  fi
  local side src dst moved=0
  for side in decisions system2 observer; do
    src="$REPO/runs/$side.jsonl"
    dst="$REPO/runs/history/$side-run$run_no.jsonl"
    [[ -f "$src" ]] || continue
    if [[ -f "$dst" ]]; then
      log "refusing to overwrite runs/history/$side-run$run_no.jsonl - already archived"
      return 1
    fi
    mv "$src" "$dst"
    log "$side.jsonl archived -> runs/history/$side-run$run_no.jsonl"
    moved=1
  done
  [[ $moved -eq 1 ]] || log "nothing to archive - no live logs for run $run_no"
}

cmd_up() {
  n=1000
  fresh=0
  ignore_goal=0
  iron_armor=0
  no_viewer=0
  no_run=0
  observe=0
  use_better=0
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --n) n="${2:-1000}"; shift 2 ;;
      --n=*) n="${1#--n=}"; shift ;;
      --fresh) fresh=1; shift ;;
      --ignore-goal) ignore_goal=1; shift ;;
      --iron-armor) iron_armor=1; shift ;;
      --no-viewer) no_viewer=1; shift ;;
      --no-run) no_run=1; shift ;;
      --observe) observe=1; shift ;;
      --use-observer-better) use_better=1; shift ;;
      *) log "unknown argument: $1"; return 1 ;;
    esac
  done

  # Both the sidecar (--observe) and the in-loop observer (--use-observer-better) write
  # runs/observer.jsonl; running both would have two writers race on the same file.
  if [[ $observe == 1 && $use_better == 1 ]]; then
    log "--observe and --use-observer-better both write runs/observer.jsonl - pick one"
    return 1
  fi

  if run_up; then
    log "a run is already running (pid $(cat "$STATE/run.pid")) - lab up refuses a second one"
    return 1
  fi

  if [[ $fresh == 1 ]]; then
    # The world folder is bind-mounted into the running server. Wiping it while the
    # server is up deletes its working directory under it: the process keeps running,
    # every write fails, and the run looks alive with an empty world. Stop first.
    if world_up; then
      docker compose -f "$COMPOSE" down
      log "world container stopped for the wipe"
    fi
    # The same hazard one folder over: the wipe deletes the host's bot ledger under it, and a
    # host that keeps playing a ledger it no longer has is the stale connection that later
    # vouchs for a world that is not up yet.
    if host_up; then
      pkill -f 'src/server/host.ts'
      log "MCP host stopped for the wipe"
      sleep 2
    fi
    FRESH_WIPE=1
    rm -rf "$REPO/infra/world" "$MCP_DATA_ROOT"
    log "world and the bot's ledger wiped: fresh world from the seed in infra/docker-compose.yml"
  fi

  if ! world_up; then
    seed_ops
    # A stalled daemon must not hang the lab forever (live: `up` sat on this call for 22 h).
    timeout 60 docker compose -f "$COMPOSE" up -d
    log "world container starting"
  fi
  if ! wait_world; then
    log "world did not become ready in 120 s - check: docker compose -f infra/docker-compose.yml logs world"
    return 1
  fi
  log "world ready on 127.0.0.1:$MC_PORT"
  FRESH_WIPE=0

  if ! ensure_mcp_branch; then
    return 1
  fi
  # The host loads its code when it starts, so a patch committed after it came up is not in
  # the running bot. `mcp_commit` records what the host started from: a tree ahead of it means
  # a fix nobody restarted for sits in the repo while the bot plays the old one.
  started_commit=$(cat "$STATE/mcp_commit" 2>/dev/null)
  echo "$(mcp_commit)" > "$STATE/mcp_commit"
  if ! host_up; then
    start_host
  elif [[ "$started_commit" != "$(mcp_commit)" ]]; then
    log "MCP host is running $started_commit but the tree is at $(mcp_commit) - restarting it for the patch"
    pkill -f 'src/server/host.ts'
    sleep 2
    start_host
  elif [[ "$(cat "$STATE/host_args" 2>/dev/null)" != "$MCP_DATA_ROOT" ]]; then
    log "MCP host is running with a stale bot ledger - restarting with $MCP_DATA_ROOT"
    pkill -f 'src/server/host.ts'
    sleep 2
    start_host
  elif ! host_connected; then
    # The world container can restart under a running host; the mineflayer client does not
    # reconnect on its own, and a host with a dead Minecraft connection is not a host.
    log "MCP host is running but not connected to the world - restarting it"
    pkill -f 'src/server/host.ts'
    sleep 2
    start_host
  fi
  if ! wait_host; then
    log "MCP host did not answer /health with a connected bot in 60 s - check runs/mcp.log"
    tail -5 "$REPO/runs/mcp.log" 2>/dev/null
    return 1
  fi
  log "MCP host healthy on 127.0.0.1:$MCP_PORT"

  # The live view rides with the lab: started with the world, stopped with it. A viewer the
  # lab does not manage is a viewer nobody remembers to stop.
  if [[ $no_viewer == 1 ]]; then
    stop_viewer
  else
    start_viewer
  fi

  if ! "$PY" -m mlaya.cli probe; then
    log "probe failed - the host is not usable, the run is not started"
    return 1
  fi

  # --no-run stops here: world, host, viewer and probe are up, but the mlaya loop is not
  # started. The host stands ready for any MCP client to drive the bot directly.
  if [[ $no_run == 1 ]]; then
    log "--no-run: setup complete, no mlaya loop started - the host is ready for MCP clients on 127.0.0.1:$MCP_PORT"
    return 0
  fi

  run_no=$(next_run_number)
  if [[ -f "$REPO/runs/decisions.jsonl" ]]; then
    mv "$REPO/runs/decisions.jsonl" "$REPO/runs/history/decisions-run$((run_no - 1)).jsonl"
    log "previous log archived to runs/history/decisions-run$((run_no - 1)).jsonl"
  fi
  # The System-2 side-file rides along with the decision log so a run's escalations stay paired
  # with it (`mlaya.analysis` joins the two by iteration).
  if [[ -f "$REPO/runs/system2.jsonl" ]]; then
    mv "$REPO/runs/system2.jsonl" "$REPO/runs/history/system2-run$((run_no - 1)).jsonl"
    log "previous System-2 log archived to runs/history/system2-run$((run_no - 1)).jsonl"
  fi
  # The observer's side-file rides along the same way, so a run's parallel narration archives with
  # its decision log (`mlaya.analysis` can join the two by iteration). Archived whether or not the
  # observer ran: the sidecar is opt-in, so without this the previous run's verdicts stay in the
  # live path and status and the report read them as the current run's (live, run263: status showed
  # run262's 86 judgments while the loop was at iteration 5).
  if [[ -f "$REPO/runs/observer.jsonl" ]]; then
    mv "$REPO/runs/observer.jsonl" "$REPO/runs/history/observer-run$((run_no - 1)).jsonl"
    log "previous observer log archived to runs/history/observer-run$((run_no - 1)).jsonl"
  fi

  touch "$REPO/runs/decisions.jsonl"
  args=(-n "$n")
  [[ $ignore_goal == 1 ]] && args+=(--ignore-goal)
  [[ $iron_armor == 1 ]] && args+=(--iron-armor)
  [[ $use_better == 1 ]] && args+=(--use-observer-better)
  cd "$REPO"
  "$DETACH" "$PY" -m mlaya.cli run "${args[@]}" > "$REPO/runs/run$run_no.log" 2>&1 &
  run_pid=$!
  echo "$run_pid" > "$STATE/run.pid"
  echo "$run_no" > "$STATE/run_number"
  # Remember which observer mode this run uses so `status` can report `observer.running` honestly:
  # --use-observer-better runs the observer *inside* the loop process (no observe.pid), --observe
  # starts the sidecar below. Without this marker, status only checks observe.pid and tells a run
  # with the in-loop observer that none is running. No file = observer off.
  rm -f "$STATE/observer_mode"
  if [[ $use_better == 1 ]]; then
    echo "inloop" > "$STATE/observer_mode"
  elif [[ $observe == 1 ]]; then
    echo "sidecar" > "$STATE/observer_mode"
  fi
  touch "$STATE/lock"
  # The parallel observer, opt-in: a read-only sidecar that follows the live decision log and
  # narrates/judges the run alongside Laya, writing runs/observer.jsonl. It touches neither the bot
  # nor any log the loop reads, so it rides outside the run and the watchdog, and is stopped with
  # the run below. Its own stdout goes to runs/observe-run$run_no.log.
  if [[ $observe == 1 ]]; then
    "$DETACH" "$PY" -m mlaya.cli observe > "$REPO/runs/observe-run$run_no.log" 2>&1 &
    echo $! > "$STATE/observe.pid"
    log "observer started (read-only) -> runs/observer.jsonl, runs/observe-run$run_no.log"
  fi
  # The report writes itself once the run's process is gone: nobody has to remember to ask for the
  # analysis, and the next `up` can diff against it straight away. The observer is drained first so
  # its last verdicts land, then stopped so no write races the report's read, and only then is the
  # report produced against a settled pair of logs (a no-op without --observe). It is detached like
  # the run itself: a session that ends while the run is still going must not cost the report, and
  # `lab.sh` sources itself in `__library` mode so the watcher shares the same drain/report code.
  "$DETACH" "${BASH:-/bin/bash}" -c '
    source "$1" __library
    observe=$2
    run_pid=$3
    while kill -0 "$run_pid" 2>/dev/null; do sleep 5; done
    wait_observer_drained; stop_observer; report_run "$4"
  ' report-watcher "$REPO/scripts/lab.sh" "$observe" "$run_pid" "$run_no" &
  echo $! > "$STATE/report.pid"
  # Watchdog monitors the server log for freezes (Can't keep up) and aborts the run.
  "$DETACH" "$REPO/scripts/watchdog.sh" "$run_no" "$REPO/infra/world/logs/latest.log" "$STATE" &
  echo $! > "$STATE/watchdog.pid"
  log "run $run_no started (${args[*]}) -> runs/run$run_no.log, report written on completion"
  return 0
}

cmd_status() {
  "$PY" - "$REPO" "$(world_up && echo yes || echo no)" "$VIEWER_PORT" <<'EOF'
import json, os, subprocess, sys, time
from pathlib import Path

repo = Path(sys.argv[1])
world_running = sys.argv[2] == "yes"
viewer_port = int(sys.argv[3]) if len(sys.argv) > 3 else 3006
state = repo / "runs" / ".lab"

def running(pattern):
    return subprocess.run(["pgrep", "-f", pattern], capture_output=True).returncode == 0

def pid_alive(path):
    try:
        os.kill(int(path.read_text().strip()), 0)
        return True
    except Exception:
        return False

import urllib.request
try:
    health = json.loads(urllib.request.urlopen("http://127.0.0.1:25575/health", timeout=5).read())
except Exception as exc:
    health = {"error": str(exc)}

records = []
log = repo / "runs" / "decisions.jsonl"
if log.exists():
    for line in log.read_text().splitlines():
        try:
            records.append(json.loads(line))
        except Exception:
            pass

actions = [r for r in records if r.get("stage") == "action"]
last = actions[-1] if actions else {}
state_ = last.get("state", {})
policy = [r for r in records if r.get("stage") == "policy"]
overrides = [r for r in policy if r.get("reason") == "observer_better"]
gaps = [r for r in policy if r.get("reason") == "observer_better_unoffered"]

# The run's phase, not the day/night field the state carries: `prepare_end_dragon` is the
# re-gear window beside the frame, and status has to say which of the late phases the run is
# actually in for the override counts below to mean anything.
try:
    from mlaya.perception import phase_brief
    run_phase = phase_brief(state_)[0] if state_ else None
except Exception:
    run_phase = None

# The host's code is fixed at its start; the repo moves under it. Reporting the tree's HEAD
# as the host's commit would say a patch is in play when the bot is still running the old one.
started_commit = (state / "mcp_commit").read_text().strip() if (state / "mcp_commit").exists() else None
tree_commit = subprocess.run(["git", "-C", "/Users/thtesche/VibeCoding/mine-ai-mcp",
                              "rev-parse", "--short", "HEAD"], capture_output=True, text=True).stdout.strip()

anomalies = []
if running("src/server/host.ts") and started_commit and tree_commit and started_commit != tree_commit:
    anomalies.append(f"host runs MCP {started_commit} while the tree is at {tree_commit} - restart it for the patch")
if running("src/server/host.ts") and not (health.get("minecraft") or {}).get("connected"):
    # The run reads the world through the host. A host that answers /health but is not
    # connected to Minecraft is blind, and every tick after that is a failed perception.
    anomalies.append("host is not connected to the world")
hp, food = state_.get("health"), state_.get("food")
if hp is not None and hp <= 8:
    anomalies.append(f"low health {hp}")
if food is not None and food <= 6:
    anomalies.append(f"low food {food}")
if len(actions) >= 6:
    window = actions[-6:]
    labels = {a.get("label") for a in window}
    moved = sum(abs((a.get("delta") or {}).get("pos_delta", 0)) for a in window)
    if len(labels) <= 2 and moved < 3:
        anomalies.append("stalled: " + "/".join(sorted(str(l) for l in labels)))
# The re-gear window holds the body at the frame only while a kit craft can actually run; when
# none can, the crossing is offered instead. A window that stays open with nothing progressing is
# the shape run280 had, so it is worth naming rather than leaving to the generic stall check.
if run_phase == "prepare_end_dragon" and actions:
    if not any(a.get("progressed") for a in actions[-6:]):
        anomalies.append("re-gear window at the frame: no kit step progressing")

run_no = (state / "run_number").read_text().strip() if (state / "run_number").exists() else ""

# The observer: "sidecar" (opt-in --observe, its own PID file), "inloop" (--use-observer-better,
# running inside the loop process) or off. `running` must be true for either live mode: checking
# only observe.pid reported "running: false" throughout run265/267 although the in-loop observer
# was writing verdicts every tick. The in-loop mode lives exactly as long as the run process.
observer_mode = (state / "observer_mode").read_text().strip() if (state / "observer_mode").exists() else None
observer_pid = pid_alive(state / "observe.pid")
observer_inloop = observer_mode == "inloop" and pid_alive(state / "run.pid")
observer = {"running": observer_pid or observer_inloop, "mode": observer_mode}
obs_log = repo / "runs" / "observer.jsonl"
if obs_log.exists():
    obs_rows = [r for r in (json.loads(l) for l in obs_log.read_text().splitlines() if l.strip())]
    observer["judgments"] = len(obs_rows)
    if obs_rows:
        last_obs = obs_rows[-1]
        observer["last"] = {"iteration": last_obs.get("iteration"),
                            "phase": last_obs.get("phase"),
                            "event": last_obs.get("event"),
                            "verdict": last_obs.get("verdict")}
    # What the override machinery actually did: how many ticks the observer's `better` was
    # force-run, how many disagreements named a label the phase never offered (the candidate-set
    # gap, plan prepare_end_dragon Strang B), and how often it agreed at all.
    observer["overrides"] = len(overrides)
    observer["unoffered_gaps"] = len(gaps)
    agrees = [r.get("verdict", {}).get("agree") for r in obs_rows]
    observer["agreement"] = round(sum(1 for a in agrees if a) / len(agrees), 3) if agrees else None

# The viewer reports itself through --state, so status can tell "the process is alive" apart
# from "LayaView is actually in the world with a camera on the bot".
viewer = {"running": pid_alive(state / "viewer.pid"), "url": f"http://localhost:{viewer_port}"}
try:
    vstate = json.loads((state / "viewer-state.json").read_text())
except Exception:
    vstate = {}
for key in ("connected", "gamemode", "dimension", "camera", "target", "distance", "updatedAt"):
    viewer[key] = vstate.get(key)
if viewer["running"] and not viewer.get("connected"):
    viewer["note"] = "process is up but LayaView is not in the world (reconnecting)"

print(json.dumps({
    "world": {"running": world_running},
    "viewer": viewer,
    "host": {"running": running("src/server/host.ts"),
             "branch": subprocess.run(["git", "-C", "/Users/thtesche/VibeCoding/mine-ai-mcp",
                                       "rev-parse", "--abbrev-ref", "HEAD"],
                                      capture_output=True, text=True).stdout.strip(),
             "commit": started_commit or tree_commit,
             "tree_commit": tree_commit,
             "runtime": (health.get("runtime") or {}).get("state"),
             "connected": (health.get("minecraft") or {}).get("connected"),
             "foreground": health.get("foreground"),
             "bot": (health.get("minecraft") or {}).get("position")},
    "run": {"running": pid_alive(state / "run.pid"),
            "number": run_no or None,
            "log": str(repo / "runs" / f"run{run_no}.log") if run_no else None,
            "iterations": last.get("iteration"),
            "phase": run_phase,
            "last_label": last.get("label"),
            "last_status": last.get("status"),
            "health": hp, "food": food,
            "dimension": state_.get("dimension"),
            "ticks": len(records),
            "anomalies": anomalies},
    "observer": observer,
    "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
}, indent=2, ensure_ascii=False, default=str))
EOF
}

cmd_analyze() {
  baseline=""
  if [[ ${1:-} == --baseline ]]; then baseline="$2"; fi
  if [[ -n "$baseline" ]]; then
    "$PY" -m mlaya.cli analyze --log "$REPO/runs/decisions.jsonl" --baseline "$baseline"
  else
    "$PY" -m mlaya.cli analyze --log "$REPO/runs/decisions.jsonl"
  fi
}

cmd_report() {
  report_run "${1:-}"
}

# The live view on its own: restart a viewer that dropped, or run one against a world that is
# already up, without touching the host or starting a run.
cmd_viewer() {
  case "${1:-status}" in
    up) start_viewer ;;
    down) stop_viewer ;;
    status)
      if viewer_up; then
        echo "viewer running (pid $(cat "$VIEWER_PID")) - http://localhost:$VIEWER_PORT"
        cat "$VIEWER_STATE" 2>/dev/null || echo '{"connected": null}'
      else
        echo "viewer not running"
      fi
      ;;
    *) echo "usage: lab.sh viewer up|down|status"; return 1 ;;
  esac
}

# The fine-tuning corpus: every archived run plus the live log, rebuilt through today's
# renderer so the head is trained on exactly the wording the loop serves. Extra flags
# (--rerender, --include-failed, --limit …) go straight to `mlaya.cli dataset`.
cmd_dataset() {
  logs=()
  for f in "$REPO"/runs/history/decisions-run*.jsonl; do logs+=(--log "$f"); done
  if [[ -f "$REPO/runs/decisions.jsonl" ]]; then logs+=(--log "$REPO/runs/decisions.jsonl"); fi
  "$PY" -m mlaya.cli dataset "${logs[@]}" --out "$REPO/data/train.jsonl" "$@"
}

# A snapshot name has to be a single path segment: it becomes a folder under runs/.lab/saves, so
# a slash or a leading dash would write outside the saves dir or look like a flag.
valid_save_name() {
  case "$1" in
    ""|-*|*/*|.|..) return 1 ;;
    *) return 0 ;;
  esac
}

# Copy a tree verbatim, mirror-deleting anything stale in the destination. rsync is on every macOS;
# the `/` on the source copies the contents, not the directory itself, so src and dst line up.
copy_tree() {
  rsync -a --delete "$1/" "$2/"
}

# Stop the world container so the server flushes its region files before a snapshot is copied or
# swapped. A world copied while the server is writing it is the `--fresh`-wipe hazard in reverse:
# half-written chunks. The host and viewer are left alone - they hold no world files, only a
# connection the next `up` re-establishes. A no-op when the world is already down.
flush_world() {
  if world_up; then
    timeout 90 docker compose -f "$COMPOSE" down
    log "world container stopped (region files flushed)"
  fi
}

cmd_save() {
  name=""
  force=0
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --force) force=1; shift ;;
      -*) log "unknown argument: $1"; return 1 ;;
      *) name="$1"; shift ;;
    esac
  done
  if ! valid_save_name "$name"; then
    log "usage: lab.sh save <name> [--force]   (name: no slash, no leading dash)"
    return 1
  fi
  # A run writing the world is exactly the inconsistent state a snapshot must not capture: the
  # ledger and the region files move apart tick by tick. Stop the run first, by hand, so the save
  # is a decision and not a surprise mid-play.
  if run_up; then
    log "a run is in progress (pid $(cat "$STATE/run.pid")) - stop it first: lab.sh down"
    return 1
  fi
  dest="$SAVES/$name"
  if [[ -e "$dest" && $force == 0 ]]; then
    log "snapshot '$name' already exists - pass --force to overwrite it"
    return 1
  fi
  if [[ ! -d "$WORLD" ]]; then
    log "no world at $WORLD to save - start one with lab.sh up first"
    return 1
  fi
  flush_world
  mkdir -p "$dest"
  copy_tree "$WORLD" "$dest/world"
  # The ledger may legitimately not exist yet (a world never driven by the loop). Copy it when it
  # is there, and record its absence so a restore recreates that same empty-ledger start.
  if [[ -d "$MCP_DATA_ROOT" ]]; then
    copy_tree "$MCP_DATA_ROOT" "$dest/bot-data"
    had_ledger=true
  else
    rm -rf "$dest/bot-data"
    had_ledger=false
  fi
  # A little provenance beside the copy: when it was taken, which server commit the ledger was
  # written by, and the run it came from - so `saves` can show it and a restore is traceable.
  "$PY" - "$dest/save.json" "$name" "$had_ledger" "$(mcp_commit)" \
         "$(cat "$STATE/run_number" 2>/dev/null)" <<'EOF'
import json, sys, time
path, name, had_ledger, commit, run = sys.argv[1:6]
json.dump({"name": name, "saved_at": time.strftime("%Y-%m-%d %H:%M:%S"),
           "had_ledger": had_ledger == "true", "mcp_commit": commit or None,
           "from_run": run or None},
          open(path, "w"), indent=2)
open(path, "a").write("\n")
EOF
  log "snapshot '$name' saved -> $dest (world + $([[ $had_ledger == true ]] && echo ledger || echo 'empty ledger'))"
  log "the world is stopped; resume play with: lab.sh up   (restore later with: lab.sh restore $name)"
}

cmd_restore() {
  name="${1:-}"
  if ! valid_save_name "$name"; then
    log "usage: lab.sh restore <name>"
    return 1
  fi
  src="$SAVES/$name"
  if [[ ! -d "$src/world" ]]; then
    log "no snapshot '$name' at $src - list them with: lab.sh saves"
    return 1
  fi
  if run_up; then
    log "a run is in progress (pid $(cat "$STATE/run.pid")) - stop it first: lab.sh down"
    return 1
  fi
  flush_world
  # World and ledger roll back together, or the loop reads a world its ledger does not match (the
  # "diese Welt steht schon" inconsistency the plan warns of). Wipe both, then lay the snapshot
  # down - a snapshot taken without a ledger restores to no ledger, the same empty start it had.
  rm -rf "$WORLD"
  mkdir -p "$WORLD"
  copy_tree "$src/world" "$WORLD"
  rm -rf "$MCP_DATA_ROOT"
  if [[ -d "$src/bot-data" ]]; then
    mkdir -p "$MCP_DATA_ROOT"
    copy_tree "$src/bot-data" "$MCP_DATA_ROOT"
    ledger="ledger"
  else
    ledger="empty ledger"
  fi
  log "snapshot '$name' restored (world + $ledger)"
  log "start from it with: lab.sh up            (NOT --fresh - that wipes the world you just restored)"
}

cmd_saves() {
  if [[ ! -d "$SAVES" ]] || [[ -z "$(ls -A "$SAVES" 2>/dev/null)" ]]; then
    log "no snapshots yet - make one with: lab.sh save <name>"
    return 0
  fi
  "$PY" - "$SAVES" <<'EOF'
import json, os, sys
from pathlib import Path
saves = Path(sys.argv[1])
rows = []
for d in sorted(p for p in saves.iterdir() if p.is_dir()):
    meta = {}
    f = d / "save.json"
    if f.exists():
        try:
            meta = json.load(open(f))
        except Exception:
            meta = {}
    has_world = (d / "world").is_dir()
    has_ledger = (d / "bot-data").is_dir()
    rows.append((d.name, meta.get("saved_at", "?"), meta.get("from_run") or "-",
                 "world" if has_world else "NO WORLD",
                 "ledger" if has_ledger else "no ledger"))
w = max((len(r[0]) for r in rows), default=4)
for name, when, run, world, ledger in rows:
    print(f"  {name:<{w}}  {when}  run {run:<4}  {world}, {ledger}")
EOF
}

cmd_down() {
  if run_up; then
    kill "$(cat "$STATE/run.pid")" 2>/dev/null
    kill "$(cat "$STATE/watchdog.pid")" 2>/dev/null
    stop_observer
    rm -f "$STATE/run.pid" "$STATE/report.pid" "$STATE/watchdog.pid" "$STATE/observer_mode" "$STATE/lock"
    log "run stopped"
  fi
  if [[ ${1:-} != --run-only ]]; then
    stop_viewer
    if host_up; then
      pkill -f 'src/server/host.ts'
      log "MCP host stopped"
    fi
    docker compose -f "$COMPOSE" down
    log "world container stopped"
  fi
}

cmd_host_test() {
  ensure_mcp_branch || return 1
  log "running the server test suite on $MCP_BRANCH @ $(mcp_commit)"
  (cd "$MCP_REPO" && bun run test)
}

cmd_op() {
  if [[ $# -eq 0 ]]; then
    echo "usage: lab.sh op <player>   (the player must be online)"
    return 1
  fi
  cmd_console "op $*"
  "$PY" - "$REPO/infra/world/ops.json" "$OPS_KNOWN" "$*" <<'EOF'
import json, os, sys
world, known_path, name = sys.argv[1], sys.argv[2], sys.argv[3]
known = json.load(open(known_path)) if os.path.exists(known_path) else {}
try:
    entries = json.load(open(world))
except Exception:
    entries = []
for e in entries:
    if e.get("name") == name and e.get("level", 0) > 0:
        known[name] = e["uuid"]
        print(f"{name} is op (uuid {e['uuid']}); remembered for every future world start")
        break
else:
    print(f"{name} is not in ops.json - the console grants op only to a player who is online")
json.dump(known, open(known_path, "w"), indent=2)
EOF
}

cmd_console() {
  if [[ $# -eq 0 ]]; then
    echo "usage: lab.sh console \"op LayaView\""
    return 1
  fi
  docker compose -f "$COMPOSE" exec world sh -c 'printf "%s\n" "$1" > /tmp/minecraft-input' sh "$*"
}

# Sourced (`source lab.sh __library`) only the definitions above are wanted: the report watcher
# reuses `wait_observer_drained`/`stop_observer`/`report_run` from its own detached shell instead of
# duplicating that drain logic. Every other invocation runs the command below.
case "${1:-status}" in
  __library) return 0 2>/dev/null || exit 0 ;;
  up) shift; cmd_up "$@" ;;
  save) shift; cmd_save "$@" ;;
  restore) shift; cmd_restore "$@" ;;
  saves) cmd_saves ;;
  status) cmd_status ;;
  analyze) shift; cmd_analyze "$@" ;;
  report) shift; cmd_report "$@" ;;
  archive) shift; cmd_archive "$@" ;;
  dataset) shift; cmd_dataset "$@" ;;
  viewer) shift; cmd_viewer "$@" ;;
  console) shift; cmd_console "$@" ;;
  op) shift; cmd_op "$*" ;;
  host-test) cmd_host_test ;;
  down) shift; cmd_down "$@" ;;
  *) echo "usage: lab.sh up|save|restore|saves|status|analyze|report|archive|viewer|host-test|down" ; exit 1 ;;
esac
