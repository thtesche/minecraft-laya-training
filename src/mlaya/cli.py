from __future__ import annotations

import argparse
import asyncio
import json
import time
from pathlib import Path

import httpx

from . import perception
from . import survival
from . import holdout
from .actions import candidates, resolve
from .config import ROOT, load_env, load_settings
from .dataset import TEACHER_GATES
from .graph import Agent
from .mcp import MCPExecutor


def _resolve(path_str: str) -> Path:
    p = Path(path_str)
    return p if p.is_absolute() else ROOT / p


async def _health(settings) -> dict:
    async with httpx.AsyncClient(timeout=10) as client:
        r = await client.get(settings.mcp.health_url)
        r.raise_for_status()
        return r.json()


async def cmd_probe(args) -> int:
    settings = load_settings()
    key = settings.api_key()
    env_file = "yes" if (ROOT / ".env").exists() else "no"
    print(f"env  .env={env_file}  {settings.llm.api_key_env}="
          f"{'set' if key else 'MISSING (System-2 escalation disabled)'}")
    health = await _health(settings)
    mc = health.get("minecraft", {})
    print(f"health ok  transport={health.get('transport')}  bot={mc.get('username')} "
          f"pos={mc.get('position')} food={mc.get('food')} busy={mc.get('busy')}")
    async with MCPExecutor(settings.mcp) as executor:
        tools = await executor.list_tools()
        print(f"tools: {len(tools)}")
        for t in tools:
            print("  -", t.name)
    return 0


async def cmd_decide(args) -> int:
    """Perceive and decide once, without executing a world action."""
    settings = load_settings()
    await _health(settings)
    from .brain import Brain

    async with MCPExecutor(settings.mcp) as executor:
        gs = await perception.build(executor)
        cands = candidates(gs)
        decision = Brain(settings.laya).decide(gs.narrative(), cands, gs)
        action = resolve(decision.action_label, gs)
    print(json.dumps({
        "narrative": gs.narrative(),
        "state": gs.as_state(),
        "candidates": cands,
        "deferred": decision.deferred,
        "note": decision.note,
        "label": decision.action_label,
        "answers": decision.answers,
        "resolved_tool": action.tool if action else None,
        "resolved_args": action.args if action else None,
        "dry_run": "no action executed",
    }, indent=2, ensure_ascii=False, default=str))
    return 0


async def cmd_run(args) -> int:
    settings = load_settings()
    iterations = getattr(args, "iterations", 0) or settings.loop.max_iterations
    settings.loop.max_iterations = iterations
    if getattr(args, "ignore_goal", False):
        settings.loop.stop_when_complete = False
    if getattr(args, "iron_armor", False):
        settings.laya.iron_armor = True
    if getattr(args, "use_observer_better", False):
        settings.loop.use_observer_better = True
        if not settings.observer_api_key():
            print(json.dumps({"warn": "use-observer-better set but "
                             f"{settings.observer.api_key_env} is unset; the observer returns "
                             "empty verdicts and never overrides"}))
    await _health(settings)
    try:
        async with MCPExecutor(settings.mcp) as executor:
            policy = await survival.apply_policy(executor, "apply policy at run start")
            agent = Agent(settings, executor)
            final = await agent.run()
    except perception.PerceptionBlind as exc:
        # One line, not a traceback: the world stopped being readable and the run stopped with it.
        # Anything else would send the user looking through a stack for a sentence about sockets.
        print(json.dumps({"error": "perception_blind", "detail": str(exc),
                          "log": str(settings.log_path())}, ensure_ascii=False))
        return 2
    print(json.dumps({
        "iterations": final.get("iteration"),
        "stop": final.get("stop"),
        "note": final.get("note"),
        "policy": policy,
        "log": str(settings.log_path()),
    }, default=str))
    return 0


async def cmd_policy(args) -> int:
    """Show the server survival policy, optionally applying the working set."""
    settings = load_settings()
    await _health(settings)
    async with MCPExecutor(settings.mcp) as executor:
        applied = None
        if getattr(args, "apply", False):
            applied = await survival.apply_policy(executor, "manual survival policy apply",
                                                  preset=getattr(args, "preset", "base"))
        policy = await survival.read_policy(executor)
    print(json.dumps({
        "applied": applied,
        "revision": policy.get("revision"),
        "lastChange": policy.get("lastChange"),
        "effective": policy.get("effective"),
        "overrides": policy.get("overrides"),
    }, indent=2, ensure_ascii=False, default=str))
    return 0


def cmd_dataset(args) -> int:
    """Build Laya training JSONL from the run log (M3)."""
    from . import dataset as ds

    settings = load_settings()
    logs = [_resolve(p) for p in args.log] if args.log else [settings.log_path()]
    missing = [str(p) for p in logs if not p.exists()]
    if missing:
        print(json.dumps({"error": "run log not found", "missing": missing}))
        return 2

    # The hold-out contract: a registered run is never trained on. Catch it here rather than
    # discovering it later in a score that cannot be interpreted.
    held = {r["run"] for r in holdout.load_registry()}
    clash = sorted({n for n in (holdout.run_of_log(p) for p in logs) if n in held})
    if clash:
        print(json.dumps({
            "error": "these runs are registered as hold-out and cannot be trained on",
            "runs": clash,
            "hint": "mlaya holdout list",
        }))
        return 2

    rows = ds.build_rows(
        logs,
        include_failed=args.include_failed,
        with_danger=not args.no_danger,
        limit=args.limit or None,
        rerender=args.rerender,
        reverify=args.reverify,
        teacher=[_resolve(p) for p in args.teacher] if args.teacher else None,
        teacher_gate=args.teacher_gate,
    )
    if args.danger_only:
        # Gate-only: the measurement is whether a corpus that withholds no intent row at all
        # still costs intent accuracy. `rows` stays as built, so the counts below describe it.
        rows = ds.danger_only(rows)
    train, ev = ds.split(rows, args.eval_frac, args.seed)
    # The class cap goes on the training side only: a balanced eval or hold-out set no longer
    # resembles the ticks the loop meets, and its accuracy stops meaning anything.
    train, balance = ds.balance_danger(train, args.danger_balance, args.seed)

    out = _resolve(args.out)
    ds.write_jsonl(out, train)

    n_danger_yes = sum(1 for r in rows if r.get("expected", {}).get(ds.DANGER_QID) == "yes")
    labels: dict[str, int] = {}
    teacher_rows = 0
    for r in rows:
        if r.get("source") == "teacher":
            teacher_rows += 1
        lab = r.get("expected", {}).get(ds.INTENT_QID)
        if lab is not None:
            labels[lab] = labels.get(lab, 0) + 1

    result = {
        "logs": [str(p) for p in logs],
        "rows": len(rows),
        "train": len(train),
        "eval": len(ev),
        "train_path": str(out),
        "danger_yes": n_danger_yes,
        "balance": balance,
        "teacher_rows": teacher_rows,
        "intent_labels": dict(sorted(labels.items(), key=lambda kv: -kv[1])),
    }
    if ev:
        ev_path = _resolve(args.eval or (settings.train.data_dir + "/eval.jsonl"))
        ds.write_jsonl(ev_path, ev)
        result["eval_path"] = str(ev_path)
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0


def _teacher_out_path(log: Path) -> Path:
    """Where a run log's teacher judgments land: `decisions-runNN.jsonl` -> `teacher-runNN.jsonl`,
    beside the log, so the side-file sits next to the run it reviews."""
    name = log.name
    out = ("teacher-" + name[len("decisions-"):]) if name.startswith("decisions-") \
        else f"teacher-{log.stem}.jsonl"
    return log.parent / out


def cmd_teacher(args) -> int:
    """Replay an archived run log through the offline teacher path (System 2 + judge).

    Opinion only, written to a side-file `dataset` reads as an extra label source; the verifier
    stays primary. No world action, no touch of the live loop.
    """
    from . import dataset as ds
    from . import teacher as tmod

    settings = load_settings()
    log = _resolve(args.log)
    if not log.exists():
        print(json.dumps({"error": "run log not found", "path": str(log)}))
        return 2
    s2_key = "set" if settings.api_key() else f"MISSING ({settings.llm.api_key_env})"
    judge_key = "set" if settings.judge_api_key() else f"MISSING ({settings.judge.api_key_env})"
    records = ds._read_records(log)

    if args.flip_from:
        # The flip test: the same disagreements, the same judge, the two actions in the opposite
        # slots. System 2 is not asked again - its pick is read from the side-file it wrote.
        side = _resolve(args.flip_from)
        if not side.exists():
            print(json.dumps({"error": "teacher side-file not found", "path": str(side)}))
            return 2
        judgments = ds._read_records(side)
        flips = tmod.flip_verdicts(records, judgments,
                                   tmod.make_judge_fn(settings.judge, settings.judge_api_key(),
                                                     no_think=args.judge_no_think))
        out = _resolve(args.out) if args.out else _teacher_out_path(log).with_name(
            _teacher_out_path(log).stem + "-flip.jsonl")
        ds.write_jsonl(out, flips)
        # The merged side-file is the artifact the dataset reads: every judgment now carries its
        # own flip result, so an unstable verdict can be filtered where labels are taken.
        ds.write_jsonl(side, tmod.apply_flips(judgments, flips))
        flipped = sum(1 for f in flips if f["flip"])
        print(json.dumps({
            "log": str(log),
            "side_file": str(side),
            "flip_path": str(out),
            "judge_key": judge_key,
            "disagreements": len(flips),
            "flipped": flipped,
            "flip_rate": round(flipped / len(flips), 3) if flips else 0.0,
        }, indent=2, ensure_ascii=False))
        return 0

    if args.from_observer:
        obs_log = _resolve(args.from_observer)
        if not obs_log.exists():
            print(json.dumps({"error": "observer log not found", "path": str(obs_log)}))
            return 2
        verdicts = ds._read_records(obs_log)
        judgments = tmod.replay_from_observer(
            records, verdicts,
            judge_fn=tmod.make_judge_fn(settings.judge, settings.judge_api_key(),
                                       no_think=args.judge_no_think),
            picker_fn=tmod.make_picker_fn(settings.judge, settings.judge_api_key(),
                                         no_think=args.judge_no_think),
        )
    else:
        judgments = tmod.run_teacher(records, settings, sample=args.sample,
                                     judge_no_think=args.judge_no_think)

    out = _resolve(args.out) if args.out else _teacher_out_path(log)
    ds.write_jsonl(out, judgments)

    agree = sum(1 for j in judgments if j.get("agree"))
    disagree = sum(1 for j in judgments if j.get("s2_label") is not None and not j.get("agree"))
    verdicts: dict[str, int] = {}
    for j in judgments:
        v = j.get("judge_verdict")
        if v:
            verdicts[v] = verdicts.get(v, 0) + 1
    labelled = sum(1 for j in judgments if j.get("judge_label"))
    summary = {
        "log": str(log),
        "teacher_path": str(out),
        "s2_key": s2_key,
        "judge_key": judge_key,
        "sampled": args.sample or "all",
        "reviewed_ticks": len(judgments),
        "agree": agree,
        "disagree": disagree,
        "judge_verdicts": verdicts,
        "judge_labelled": labelled,
    }
    if args.from_observer:
        summary["observer_covered"] = sum(1 for j in judgments
                                          if j.get("teacher_source") == "observer")
        summary["picker_named"] = sum(1 for j in judgments
                                      if j.get("teacher_source") == "picker")
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    return 0


def _tail_lines(path: Path, offset: int) -> tuple[list[str], int]:
    """Complete (newline-terminated) lines from `offset`; a half-written last line is left for next
    poll. Returns `(lines, new_offset)`; a shrunk file (the run archived its log) resets to 0."""
    size = path.stat().st_size
    if size < offset:
        offset = 0
    with path.open("rb") as f:
        f.seek(offset)
        chunk = f.read()
    nl = chunk.rfind(b"\n")
    if nl == -1:
        return [], offset
    complete = chunk[: nl + 1]
    lines = complete.decode("utf-8", errors="replace").splitlines()
    return lines, offset + len(complete)


def cmd_observe(args) -> int:
    """Run the parallel observer: narrate and judge the run alongside Laya, read-only.

    Replay mode walks an archived log once (offline, for testing the story); follow mode tails the
    live decisions log until stopped. Either way it writes one judgment per observation to
    `runs/observer.jsonl` and never touches the bot or any log the loop reads.
    """
    from . import observer as obs_mod

    settings = load_settings()
    log = _resolve(args.log) if args.log else settings.log_path()
    out = _resolve(args.out) if args.out else settings.observer_log_path()
    out.parent.mkdir(parents=True, exist_ok=True)
    key = settings.observer_api_key()
    llm_fn = obs_mod.make_llm_fn(settings.observer, key)

    def sink(record: dict) -> None:
        with out.open("a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")

    observer = obs_mod.Observer(settings.observer, llm_fn, sink)
    print(json.dumps({"observer": "start", "log": str(log), "out": str(out),
                      "key": "set" if key else f"MISSING ({settings.observer.api_key_env})",
                      "mode": "replay" if args.replay else "follow"}), flush=True)

    written = 0
    if args.replay:
        from . import analysis
        for rec in analysis.read_records(log):
            if observer.ingest(rec) is not None:
                written += 1
        print(json.dumps({"observer": "done", "judgments": written}, default=str))
        return 0

    offset = 0
    try:
        while True:
            if not log.exists():
                time.sleep(settings.observer.poll_s)
                continue
            lines, offset = _tail_lines(log, offset)
            sampled = len(lines) > settings.observer.max_lag
            for line in lines:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if observer.ingest(rec, sampled=sampled) is not None:
                    written += 1
            if not lines:
                time.sleep(settings.observer.poll_s)
    except KeyboardInterrupt:
        print(json.dumps({"observer": "stopped", "judgments": written}, default=str))
    return 0


def cmd_analyze(args) -> int:
    """Turn a run log into a defect report: refusals, stalls, movement, milestones, diff."""
    from . import analysis

    settings = load_settings()
    log = _resolve(args.log) if args.log else settings.log_path()
    if not log.exists():
        print(json.dumps({"error": "run log not found", "path": str(log)}))
        return 2

    run_log = _resolve(args.run_log) if args.run_log else None
    if run_log is None:
        candidates = sorted((ROOT / "runs").glob("run*.log"), key=lambda p: p.stat().st_mtime)
        run_log = candidates[-1] if candidates else None

    # The observer verdict log that goes with this run, so the report can join the parallel
    # judge's cache reuse, latency, disagreements and gear visibility to the decisions it judged.
    # `--observer` names it outright; otherwise it is the sibling of the decisions log (the two are
    # archived as `decisions-runNN.jsonl` / `observer-runNN.jsonl`, live as the configured paths).
    if args.observer:
        obs_log = _resolve(args.observer)
    elif "decisions" in log.name:
        obs_log = log.with_name(log.name.replace("decisions", "observer"))
    else:
        obs_log = settings.observer_log_path()
    observer_records = analysis.read_records(obs_log) if obs_log.exists() else None

    records = analysis.read_records(log)
    report = analysis.summarize(records, run_log, observer_records)

    diff = None
    if args.baseline:
        base = _resolve(args.baseline)
        if base.exists():
            diff = analysis.compare(report, analysis.summarize(analysis.read_records(base)))
            diff["baseline_log"] = str(base)

    out = _resolve(args.out) if args.out else _resolve(f"runs/report-{log.stem}.md")
    out.write_text(analysis.to_markdown(report, diff), encoding="utf-8")
    report["report_markdown"] = str(out)
    if diff:
        report["diff"] = diff
    print(json.dumps(report, indent=2, ensure_ascii=False, default=str))
    return 0


def _train_base(settings, name: str = "") -> str:
    """The checkpoint a fine-tune starts from: `--base`, else `[train] base_model`.

    A name the run re-points through `LAYA_EXTRA_MODELS` resolves the same way here, so the
    head is trained on top of the checkpoint the loop actually served. Resolving the bare name
    instead fell back to the built-in `english` from the Hub, discarding every earlier fine-tune.
    """
    name = name or settings.train.base_model
    return str(settings.laya.extra_models.get(name, name))


def cmd_train(args) -> int:
    """Fine-tune a Laya checkpoint head on the built dataset (M3)."""
    from laya.train import TrainConfig, dry_run, finetune, resolve_checkpoint_dir

    settings = load_settings()
    tcfg = settings.train
    data = _resolve(args.data if args.data else (tcfg.data_dir + "/train.jsonl"))
    if not data.exists():
        print(json.dumps({"error": f"dataset not found: {data}",
                          "hint": "run `mlaya dataset` first"}))
        return 2

    eval_path = args.eval
    if eval_path is None:
        default_eval = _resolve(tcfg.data_dir + "/eval.jsonl")
        eval_path = str(default_eval) if default_eval.exists() else None
    elif eval_path == "":
        eval_path = None
    else:
        eval_path = str(_resolve(eval_path))

    epochs = args.epochs or tcfg.epochs
    loss = args.loss or tcfg.loss
    cfg = TrainConfig(
        epochs=epochs,
        micro_batch=tcfg.micro_batch,
        grad_accum=tcfg.grad_accum,
        loss=loss,
        freeze_encoder=not args.train_encoder,
        shuffle_options=("choice",) if not args.no_shuffle else (),
        eval_data=eval_path,
        seed=args.seed,
    )

    if args.dry_run:
        base = resolve_checkpoint_dir(_train_base(settings, args.base))
        print(json.dumps({"dry_run": True, "data": str(data), "eval_data": eval_path,
                          "base": base, "config": {"epochs": epochs, "loss": loss,
                                                   "freeze_encoder": cfg.freeze_encoder}},
                         indent=2, ensure_ascii=False))
        print(json.dumps(dry_run(str(data), base, cfg), indent=2, ensure_ascii=False, default=str))
        return 0

    base = resolve_checkpoint_dir(_train_base(settings, args.base))
    out = _resolve(args.out) if args.out else _resolve(
        f"{tcfg.out_dir}/minecraft-{time.strftime('%Y%m%d-%H%M%S')}")
    summary = finetune(str(data), base, str(out), cfg, device=args.device or "auto")

    register = json.dumps({tcfg.base_model: str(out)})
    print(json.dumps({
        "base": base,
        "checkpoint": str(out),
        "summary": summary,
        # A name matching a built-in checkpoint re-points it, so the loop picks up the
        # fine-tune under `english` with no code change.
        "register": f"LAYA_EXTRA_MODELS='{register}'",
    }, indent=2, ensure_ascii=False, default=str))
    return 0


def cmd_holdout(args) -> int:
    """Manage the runs that are never trained on, and score checkpoints against them (M4)."""
    from . import holdout as ho

    if args.action == "add":
        entry = ho.add_run(args.run, _resolve(args.log) if args.log else None, args.note)
        print(json.dumps(entry, indent=2, ensure_ascii=False))
        return 0

    if args.action == "list":
        print(json.dumps({"runs": ho.load_registry()}, indent=2, ensure_ascii=False))
        return 0

    if args.action == "build":
        out = _resolve(args.out) if args.out else ho.DEFAULT_EVAL
        print(json.dumps(ho.build_eval(out, train=[_resolve(t) for t in args.train],
                                       per_run=args.per_run),
                        indent=2, ensure_ascii=False))
        return 0

    if args.action == "eval":
        if not args.ckpt:
            print(json.dumps({"error": "no --ckpt given"}))
            return 2
        print(json.dumps(ho.compare([_resolve(c) for c in args.ckpt]), indent=2, ensure_ascii=False))
        return 0

    if args.action == "train":
        from laya.train import TrainConfig, finetune, resolve_checkpoint_dir

        settings = load_settings()
        tcfg = settings.train
        data = _resolve(args.data if args.data else (tcfg.data_dir + "/train.jsonl"))
        if not data.exists():
            print(json.dumps({"error": f"dataset not found: {data}"}))
            return 2
        base = resolve_checkpoint_dir(_train_base(settings, args.base))
        loss = args.loss or tcfg.loss
        out_prefix = _resolve(args.out) if args.out else _resolve(
            f"{tcfg.out_dir}/minecraft-holdout-candidate")
        checkpoints, trained = [], []
        for seed in range(args.reps):
            out = Path(f"{out_prefix}-s{seed}")
            cfg = TrainConfig(
                epochs=args.epochs or tcfg.epochs,
                micro_batch=tcfg.micro_batch,
                grad_accum=tcfg.grad_accum,
                loss=loss,
                freeze_encoder=not args.train_encoder,
                shuffle_options=("choice",) if not args.no_shuffle else (),
                eval_data=str(ho.DEFAULT_EVAL),
                seed=seed,
            )
            finetune(str(data), base, str(out), cfg, device=args.device or "auto")
            checkpoints.append(str(out))
            trained.append(seed)
        scores = ho.compare([base] + checkpoints)
        deltas = [s["accuracy"] - scores[0]["accuracy"] for s in scores[1:]]
        print(json.dumps({
            "data": str(data),
            "base": base,
            "seeds": trained,
            "checkpoints": checkpoints,
            "holdout_eval": str(ho.DEFAULT_EVAL),
            "scores": scores,
            "candidate_spread": ho.mean_sd(deltas),
        }, indent=2, ensure_ascii=False, default=str))
        return 0

    return 2


def main(argv: list[str] | None = None) -> int:
    load_env()
    parser = argparse.ArgumentParser("mlaya")
    sub = parser.add_subparsers(dest="cmd")
    sub.add_parser("probe", help="health check + tools/list")
    sub.add_parser("decide", help="perceive + decide once (dry run, no action)")
    run = sub.add_parser("run", help="run the decision loop")
    run.add_argument("-n", "--iterations", type=int, default=0)
    run.add_argument("--ignore-goal", action="store_true",
                     help="keep looping past a completed tech tree (dataset collection)")
    run.add_argument("--iron-armor", action="store_true",
                     help="craft the pre-diamond iron armour set before diving for diamond "
                          "(default: dive behind the iron sword and shield, wear diamond armour)")
    run.add_argument("--use-observer-better", action="store_true",
                     help="run the parallel observer in-process and, on a disagree, take its "
                          "proposed `better` label on the next tick (default: off, the observer "
                          "stays an out-of-process, read-only narrator). The override is capped and "
                          "resolvable-only. With this on the loop writes runs/observer.jsonl itself, "
                          "so do not also run the standalone `mlaya observe`")
    pol = sub.add_parser("policy", help="show/apply the server survival policy")
    pol.add_argument("--apply", action="store_true", help="apply a policy stage")
    pol.add_argument("--preset", choices=["base", "hunt"], default="base",
                     help="base (cautious travel) or hunt (aggressive combat floor)")

    dset = sub.add_parser("dataset", help="build Laya training JSONL from the run log")
    dset.add_argument("--log", action="append", default=[],
                      help="run log to read; repeat for several (default: the configured log)")
    dset.add_argument("--out", default="data/train.jsonl", help="training JSONL path")
    dset.add_argument("--eval", default="", help="held-out JSONL path (empty = write only train)")
    dset.add_argument("--eval-frac", type=float, default=0.25, help="eval split fraction")
    dset.add_argument("--seed", type=int, default=1234, help="split seed")
    dset.add_argument("--limit", type=int, default=0, help="cap rows (0 = all)")
    dset.add_argument("--include-failed", action="store_true",
                      help="also keep ticks whose action made no progress (plain imitation)")
    dset.add_argument("--no-danger", action="store_true",
                      help="omit in_danger rows (only if the gate is trained elsewhere)")
    dset.add_argument("--danger-only", action="store_true",
                      help="keep only the gate: every row loses its intent question and rows "
                           "without an in_danger label are dropped. A measurement, not a corpus "
                           "to serve — it asks whether a head fitted on gate rows alone still "
                           "loses intent accuracy")
    dset.add_argument("--rerender", action="store_true",
                      help="re-render each tick's narrative from its logged state with today's "
                           "renderer (rebuild an archived corpus in the current wording)")
    dset.add_argument("--reverify", action="store_true",
                      help="recompute progressed from each tick's logged delta with today's "
                           "verifier (a rule added after the run re-labels the archived corpus)")
    dset.add_argument("--danger-balance", type=float, default=0.0, metavar="RATIO",
                      help="cap the `in_danger = no` rows on the training side to RATIO times the "
                           "`yes` rows (0 = off). The gate is one binary head over a 1:8.6 corpus; "
                           "3.0 aims at 1:3. Never applied to the eval split")
    dset.add_argument("--teacher", action="append", default=[],
                      help="teacher side-file (runs/history/teacher-runNN.jsonl) as an extra "
                           "label source; repeat for several. The verifier stays primary")
    dset.add_argument("--teacher-gate", default="rep-veto", choices=TEACHER_GATES,
                      help="which evidence lets a teacher counter-move through to a label on a "
                           "no-progress tick: rep-veto (observer named it >=2x in the run and the "
                           "judge never preferred Laya's own action, default), judge (judge sided "
                           "against Laya and survived the flip test), rep (repetition alone), "
                           "union (either)")

    tch = sub.add_parser("teacher", help="replay a run log through the offline teacher path "
                                         "(System 2 + blind judge) into a side-file")
    tch.add_argument("--log", required=True, help="archived run log to review")
    tch.add_argument("--out", default="",
                     help="teacher side-file (default: teacher-<run>.jsonl beside the log)")
    tch.add_argument("--sample", type=int, default=0,
                     help="review only N teachable ticks, spread evenly across the run (0 = all); "
                          "the unreviewed ticks still feed S2's history context. One S2 call is "
                          "~2 min against the local server, so a rich run needs a sample")
    tch.add_argument("--flip-from", default="",
                     help="instead of running the teacher, re-judge the disagreements in this "
                           "side-file with the blind pair's A/B slots swapped (the flip test)")
    tch.add_argument("--judge-no-think", action="store_true",
                     help="turn off the blind judge's reasoning chain (OpenRouter `reasoning off`): "
                          "measured ~30x faster per verdict. The local Qwen reviewer has no such "
                          "lever - the Strata server ignores /no_think")
    tch.add_argument("--from-observer", default="",
                     help="use the live observer log as System 2 instead of replaying S2 per tick: "
                          "the observer's verdict decides agreement, and only its disagreements cost "
                          "a picker call (a blind best-of-N pick over the tick's candidates)")

    ana = sub.add_parser("analyze", help="turn a run log into a defect report: refusals, "
                                         "stalls, movement, milestones, diff against a baseline")
    ana.add_argument("--log", default="", help="decisions log (default: the configured log)")
    ana.add_argument("--baseline", default="",
                     help="an earlier run's log to compare against (runs/history/decisions-runNN.jsonl)")
    ana.add_argument("--run-log", default="",
                     help="the run's own log carrying the end JSON (default: newest runs/run*.log)")
    ana.add_argument("--observer", default="",
                     help="the parallel observer's verdict log to join (default: the decisions "
                          "log's sibling observer-runNN.jsonl, or the configured observer log)")
    ana.add_argument("--out", default="", help="markdown report path (default runs/report-<log>.md)")

    obs = sub.add_parser("observe", help="run the parallel observer: narrate and judge the run "
                                         "alongside Laya, read-only (replay an archived log or "
                                         "follow the live one)")
    obs.add_argument("--log", default="", help="decisions log (default: the configured log)")
    obs.add_argument("--replay", action="store_true",
                     help="walk the log once offline instead of following it live")
    obs.add_argument("--out", default="",
                     help="observer log to write (default runs/observer.jsonl); use a distinct "
                          "path when replaying an archived run so the live sidecar is not mixed in")

    trn = sub.add_parser("train", help="fine-tune a Laya checkpoint head on the dataset")
    trn.add_argument("--data", default="", help="training JSONL (default data/train.jsonl)")
    trn.add_argument("--base", default="",
                     help="checkpoint to start from: a name or a directory (default [train] base_model)")
    trn.add_argument("--eval", default=None, help="held-out JSONL (default auto-detect)")
    trn.add_argument("--seed", type=int, default=0,
                     help="training seed. Note: the pipeline is not deterministic on MPS and the "
                          "seed is not the source of the noise - the same data, config and seed "
                          "gave 0.9369 / 0.9279 / 0.9324, while seeds 0/1/2 all gave 0.8621. "
                          "Repeat the run (`holdout train --reps`) to measure the spread")
    trn.add_argument("--out", default="", help="checkpoint output dir")
    trn.add_argument("--epochs", type=int, default=0)
    trn.add_argument("--loss", choices=["rlcd", "soft-ce"], default="")
    trn.add_argument("--device", default="", help="auto|cpu|mps|cuda")
    trn.add_argument("--train-encoder", action="store_true",
                     help="also train the encoder (default: heads only)")
    trn.add_argument("--no-shuffle", action="store_true",
                     help="disable option-order augmentation for choice questions")
    trn.add_argument("--dry-run", action="store_true",
                     help="inspect the dataset and build items without loading weights")

    hol = sub.add_parser("holdout", help="runs that are never trained on, and the checkpoint "
                                         "comparison against them (M4)")
    hol_sub = hol.add_subparsers(dest="action")
    hadd = hol_sub.add_parser("add", help="register a finished run as hold-out")
    hadd.add_argument("--run", type=int, required=True, help="run number (its log is auto-found)")
    hadd.add_argument("--log", default="", help="explicit decisions log path")
    hadd.add_argument("--note", default="", help="why this run is held out")
    hol_sub.add_parser("list", help="show the registry")
    hbuild = hol_sub.add_parser("build", help="write the combined hold-out eval JSONL")
    hbuild.add_argument("--out", default="", help="default data/holdout-eval.jsonl")
    hbuild.add_argument("--train", action="append", default=[],
                        help="training file to check for overlap; repeat for every corpus the "
                             "candidate checkpoints were trained on")
    hbuild.add_argument("--per-run", type=int, default=0,
                       help="cap rows per registered run so one long run does not dominate the "
                           "set (0 = take all)")
    heval = hol_sub.add_parser("eval", help="score checkpoints on the hold-out set")
    heval.add_argument("--ckpt", action="append", default=[],
                       help="checkpoint dir; the first is the reference for McNemar")
    htrain = hol_sub.add_parser("train", help="train one config `reps` times and report the spread "
                                             "against the hold-out set")
    htrain.add_argument("--data", default="", help="training JSONL")
    htrain.add_argument("--base", default="", help="checkpoint to start from")
    htrain.add_argument("--loss", default="", choices=["rlcd", "soft-ce"])
    htrain.add_argument("--reps", type=int, default=3,
                       help="repeat runs (default 3). The seed varies, but the spread comes from "
                           "RLCD sampling and MPS, not the seed")
    htrain.add_argument("--epochs", type=int, default=0)
    htrain.add_argument("--device", default="", help="auto|cpu|mps|cuda")
    htrain.add_argument("--out", default="", help="output prefix; each seed gets -sN")
    htrain.add_argument("--train-encoder", action="store_true")
    htrain.add_argument("--no-shuffle", action="store_true")

    args = parser.parse_args(argv)
    cmd = args.cmd or "run"
    if cmd == "probe":
        return asyncio.run(cmd_probe(args))
    if cmd == "decide":
        return asyncio.run(cmd_decide(args))
    if cmd == "policy":
        return asyncio.run(cmd_policy(args))
    if cmd == "dataset":
        return cmd_dataset(args)
    if cmd == "analyze":
        return cmd_analyze(args)
    if cmd == "observe":
        return cmd_observe(args)
    if cmd == "teacher":
        return cmd_teacher(args)
    if cmd == "train":
        return cmd_train(args)
    if cmd == "holdout":
        return cmd_holdout(args)
    return asyncio.run(cmd_run(args))


if __name__ == "__main__":
    raise SystemExit(main())
