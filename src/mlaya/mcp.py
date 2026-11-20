from __future__ import annotations

import asyncio
import json
import re
import uuid
from contextlib import AsyncExitStack
from dataclasses import dataclass
from typing import Any

from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from .config import MCPConfig

SETTLED = {
    "succeeded", "success", "failed", "error", "cancelled", "canceled",
    "completed", "complete", "settled", "done", "partial",
}

# The protocol's own word on an answer (`response.data.state`). Only `accepted` and `pending` name
# an action still running; a refusal, a settlement and a failed store are all final for this call.
RUNNING_STATES = {"accepted", "pending"}

# Stuck-foreground guard: an action that keeps running while getting nowhere. Live, run113 it84:
# `collect_block` asked for 8 obsidian, formed one at the pour, then walked back to a natural
# deposit 124 blocks away - 14 minutes, 2491 blocks travelled, still 2 blocks from where it
# started, checkpoint stuck at 1/8. Elapsed alone is not the tell - a long navigate legitimately
# runs for minutes - the tell is travel that ends where it began.
STUCK_ELAPSED_MS = 240_000
STUCK_TRAVELLED_BLOCKS = 400.0
STUCK_FROM_START_BLOCKS = 10.0
# The other way to get nowhere: not a walk that ends where it began but a body that never left
# the cell. Live, run294 it328-330: `gather_mushrooms` held the foreground for three ticks at
# (-509,33,-142) with the loop answering `[BODY_HELD]` on every one - the guard above could not
# see it, because its tell is 400 blocks of travel and this action travelled none. While the
# foreground owns the body the loop cannot act at all, so a long action that moved nothing is the
# same deadlock wearing different numbers.
STUCK_IDLE_TRAVELLED_BLOCKS = 5.0
# The third shape: a held action whose progress answer carries no numbers at all, so neither guard
# above can read it. Live, run297 it259-263: one action (`959e7aa3…`, owner `collect_mob_drop`) was
# reported held on five ticks in a row, and the body moved the whole time under a `hostile_reflex` -
# so the idle tell (travelled <= 5) was false and the travel tell (400 blocks back to the start)
# never had a payload to read. The only fact left is the count: the same action id held, tick after
# tick, while the loop is locked out of every decision.
STUCK_HELD_REPORTS = 3


def clip(text: str, limit: int = 200) -> str:
    """One-line string, hard-capped so the server's maxLength(200) is honoured."""
    text = " ".join(str(text).split())
    return text[:limit]


@dataclass
class ToolResult:
    ok: bool
    text: str
    data: dict | None
    action_id: str | None
    settled: bool
    status: str | None = None
    raw: Any = None
    # Settled results of *earlier* actions this call had to retrieve before its own submission
    # could start (`RESULT_NOT_RETRIEVED` gating). They are the only record the loop ever gets of
    # a foreground action that outlived the wait budget of the tick that issued it.
    drained: tuple = ()


def _find(obj: Any, *keys: str) -> Any:
    stack = [obj]
    while stack:
        cur = stack.pop()
        if isinstance(cur, dict):
            for k in keys:
                if k in cur and cur[k] is not None:
                    return cur[k]
            stack.extend(cur.values())
        elif isinstance(cur, list):
            stack.extend(cur)
    return None


def _extract(res: Any) -> ToolResult:
    data = getattr(res, "structured_content", None)
    if data is None:
        data = getattr(res, "structuredContent", None)
    text = ""
    for c in getattr(res, "content", None) or []:
        t = getattr(c, "text", None)
        if t:
            text += t
    if data is None and text.lstrip().startswith("{"):
        try:
            parsed = json.loads(text)
            data = parsed if isinstance(parsed, dict) else None
        except json.JSONDecodeError:
            data = None
    ok = not bool(getattr(res, "is_error", False) or getattr(res, "isError", False))

    action_id = None
    status = None
    if isinstance(data, dict):
        action_id = _find(data, "actionId", "action_id")
        status = _find(data, "status")
    if action_id is None:
        m = re.search(r"Action ID[: ]+([0-9a-fA-F-]{8,})", text)
        if m:
            action_id = m.group(1)
    if status is None:
        m = re.search(r"Status:\W{0,4}([A-Za-z_]+)", text)
        if m:
            status = m.group(1).lower()
    # The envelope's `state` decides when it is there. `status` is found by a depth-first search
    # and can be any nested result's: run90's hunt came back `state: settled` with a `partial`
    # result, read as still running, and 900 `wait_for_action` polls - each answered at once with
    # the same settlement - ran out after two minutes as a `[BODY_HELD]` with nobody holding.
    state = _envelope_state(data)
    if isinstance(state, str):
        settled = state not in RUNNING_STATES
    else:
        settled = action_id is None or (status in SETTLED)
    return ToolResult(ok, text, data, action_id, settled, status, res)


def _envelope_state(data: Any) -> Any:
    """`response.data.state` of a JSON answer, or None for a Markdown one."""
    if not isinstance(data, dict):
        return None
    response = data.get("response")
    inner = response.get("data") if isinstance(response, dict) else None
    return inner.get("state") if isinstance(inner, dict) else None


def _held(res: ToolResult, waited_s: float | None = None, drained: tuple = ()) -> ToolResult:
    """The refusal a foreground call ends with when its action did not settle in time.

    Names who holds the body and in what, as far as the last progress answer says: run89's hunt
    sat behind `hostile_reflex` / `fight` / `hold` for 55,712 ticks against a zombie 1.6 m off.
    """
    data = res.data if isinstance(res.data, dict) else {}
    survival = _find(data, "survival") if data else None
    owner = response = None
    if isinstance(survival, dict):
        owner = (survival.get("owner") or {}).get("current")
        response = survival.get("response") or None
    parts = [f"owner {owner or 'unknown'}"]
    if waited_s is not None:
        parts.append(f"waited {waited_s:.0f} s")
    if isinstance(response, dict):
        parts.append(f"{response.get('kind')}/{response.get('phase')}")
        if response.get("phaseTicks") is not None:
            parts.append(f"{response.get('phaseTicks')} ticks")
    text = (f"[BODY_HELD] action {res.action_id} still running after the wait budget; "
            + ", ".join(parts))
    return ToolResult(False, text, res.data, res.action_id, False, status="held", raw=res.raw,
                      drained=drained)


def _gated_id(res: ToolResult) -> tuple[str, str | None]:
    """(code, action_id) when a foreground submission was refused until another result is retrieved.

    The server answers `RESULT_NOT_RETRIEVED` with the id in the *structured* data
    (`unretrievedActionId`), and `ACTION_BUSY` with `activeActionId`; the human-readable text only
    names the parameter, so a regex over the text finds nothing. Live, a `navigate` whose result was
    never retrieved blocked every later tick and the loop stood still.
    """
    data = res.data if isinstance(res.data, dict) else {}
    code = _find(data, "code") if data else None
    for candidate, key in (("RESULT_NOT_RETRIEVED", "unretrievedActionId"),
                           ("ACTION_BUSY", "activeActionId")):
        if candidate not in (res.text or "") and code != candidate:
            continue
        pending = _find(data, key) if data else None
        if isinstance(pending, str):
            return candidate, pending
        m = re.search(r"([0-9a-fA-F]{8}-[0-9a-fA-F-]{4,})", res.text or "")
        return candidate, (m.group(1) if m else None)
    return "", None


class MCPExecutor:
    """Streamable-HTTP MCP client with the foreground gating state machine."""

    # How a malformed response is answered. A read is side-effect free and retried; a foreground
    # action is not retried, because it may already be running out there.
    _READ_ATTEMPTS = 3
    _RETRY_BACKOFF_S = 1.0
    _MAX_TRANSPORT_FAILURES = 5

    def __init__(self, cfg: MCPConfig):
        self.cfg = cfg
        self._stack: AsyncExitStack | None = None
        self._sess: ClientSession | None = None
        self._lock = asyncio.Lock()
        self._read_timeout = cfg.tool_timeout_ms / 1000
        self._transport_failures = 0
        # Consecutive `[BODY_HELD]` reports per action id, for the count-only guard (`_hold`).
        self._held_counts: dict[str, int] = {}

    async def __aenter__(self) -> "MCPExecutor":
        self._stack = AsyncExitStack()
        streams = await self._stack.enter_async_context(
            streamable_http_client(self.cfg.url, max_sse_event_size=self.cfg.max_sse_event_bytes)
        )
        read, write = streams
        self._sess = await self._stack.enter_async_context(
            ClientSession(read, write, read_timeout_seconds=self._read_timeout)
        )
        await self._sess.initialize()
        return self

    async def __aexit__(self, *exc: Any) -> None:
        if self._stack is not None:
            await self._stack.aclose()

    async def list_tools(self) -> list:
        assert self._sess is not None
        return (await self._sess.list_tools()).tools

    async def _raw_call(self, name: str, args: dict) -> Any:
        assert self._sess is not None
        return await self._sess.call_tool(name, args, read_timeout_seconds=self._read_timeout)

    def _sub(self, tool: str) -> str:
        return f"{self.cfg.submission_prefix}{tool}-{uuid.uuid4().hex[:8]}"

    async def read(self, tool: str, args: dict, rationale: str) -> ToolResult:
        """Ungated read (view_status, read_recent_events, view_blocks, query_bot_data).

        Retried, because a read has no effect on the world: there is nothing to double up and
        nothing to leave half-done, so a blip costs a retry and nothing else. Run59 died on
        `MCPError: Unexpected content type:` - one malformed HTTP response on the way to
        `view_blocks`, and a 600-tick run gone with it. After the last attempt the error is
        re-raised rather than swallowed: a server that cannot be read from is not a server the
        run should keep talking to, and the loop needs perception to decide anything at all.
        """
        payload = {**args, "rationale": clip(rationale), "response_format": "json"}
        for attempt in range(self._READ_ATTEMPTS):
            try:
                res = _extract(await self._raw_call(tool, payload))
            except Exception:
                if attempt == self._READ_ATTEMPTS - 1:
                    self._transport_failures += 1
                    self._check_transport()
                    raise
                await asyncio.sleep(self._RETRY_BACKOFF_S * (attempt + 1))
                continue
            self._transport_failures = 0
            return res
        raise AssertionError("unreachable")

    def _check_transport(self) -> None:
        """Let a run die loudly once the transport has failed outright, never quietly forever.

        A contained write leaves the tick recorded as a refusal, which is what keeps a single
        blip from ending the run. If the server is genuinely gone, every tick would then fail the
        same way and the run would spin to its tick limit with no error to show for it. Five in a
        row is a dead server, not weather.
        """
        if self._transport_failures >= self._MAX_TRANSPORT_FAILURES:
            raise RuntimeError(
                f"[TRANSPORT_DOWN] {self._transport_failures} consecutive transport failures; "
                "the server is not answering")

    async def call(self, tool: str, args: dict, rationale: str) -> ToolResult:
        """Foreground action: serialised, with submission_id and result retrieval.

        A transport failure here is contained rather than retried, and the asymmetry is the whole
        point. The request may well have reached the server: `read` can be repeated because a
        read changes nothing, while a foreground action is already running out there and a second
        submission - which would carry a second `submission_id`, since `_payload` mints a fresh
        one per attempt - could start a second one. So the tick is recorded as a refusal and the
        run carries on; the next tick's perception shows what the world actually did.
        """
        async with self._lock:
            # One budget for the whole call: the drains of earlier actions and our own wait.
            started = asyncio.get_running_loop().time()
            deadline = started + self.cfg.action_wait_ms / 1000
            res = ToolResult(False, "", None, None, False)
            # A drained settlement is the only record the loop ever gets of an action that outlived
            # the tick that issued it. run273 it6-8: `locate_stronghold` walked 1400 blocks and
            # confirmed the frame, the drain retrieved that result to let `go_home` start, and the
            # confirmation was thrown away with the drain - the bot turned around and walked home
            # from the stronghold it had just found.
            drained: list[ToolResult] = []
            for _ in range(3):
                try:
                    res = _extract(await self._raw_call(tool, self._payload(tool, args, rationale)))
                except Exception as exc:
                    self._transport_failures += 1
                    self._check_transport()
                    return ToolResult(False, f"[TRANSPORT] {clip(str(exc), 160)}", None, None,
                                      True, status="transport")
                self._transport_failures = 0
                _, pending = _gated_id(res)
                if pending:
                    # The refusal means *our* action never started, so draining the named result
                    # and resubmitting cannot double-run anything.
                    settled = await self._wait_settled(pending, deadline)
                    if not settled.settled:
                        return await self._hold(settled if settled.data else res,
                                                asyncio.get_running_loop().time() - started,
                                                drained)
                    drained.append(settled)
                    continue
                if not res.ok:
                    res = await self._recover(res, deadline)
                break
            if res.action_id and not res.settled:
                waited = await self._wait_settled(res.action_id, deadline)
                if not waited.settled:
                    return await self._hold(waited if waited.data else res,
                                            asyncio.get_running_loop().time() - started,
                                            drained)
                res = waited
                self._held_counts.pop(res.action_id, None)
            if drained:
                res = ToolResult(res.ok, res.text, res.data, res.action_id, res.settled,
                                 res.status, res.raw, tuple(drained))
            return res

    def _payload(self, tool: str, args: dict, rationale: str) -> dict:
        return {
            **args,
            "submission_id": self._sub(tool),
            "rationale": clip(rationale),
            "wait_timeout_ms": self.cfg.initial_wait_ms,
            "response_format": "json",
        }

    async def _recover(self, res: ToolResult, deadline: float | None = None) -> ToolResult:
        """ACTION_BUSY / lost action id: wait on whatever the server points at."""
        m = re.search(r"([0-9a-fA-F-]{8,})", res.text)
        if m and "ACTION_BUSY" in res.text:
            return await self._wait_settled(m.group(1), deadline)
        return res

    async def _wait_settled(self, action_id: str, deadline: float | None = None) -> ToolResult:
        """Poll an action until it settles, `max_polls` runs out, `deadline` passes, or it is
        cancelled as stuck."""
        res = ToolResult(False, "", None, action_id, False)
        loop = asyncio.get_running_loop()
        for _ in range(self.cfg.max_polls):
            if deadline is not None and loop.time() >= deadline:
                return res
            res = _extract(await self._raw_call("wait_for_action", {
                "action_id": action_id,
                "timeout_ms": self.cfg.poll_ms,
                "rationale": "retrieve the preceding foreground result",
                "response_format": "json",
            }))
            if res.settled:
                return res
            facts = self._stuck_facts(res)
            if facts:
                return await self._cancel_stuck(action_id, facts)
        return res

    async def _hold(self, res: ToolResult, waited_s: float, drained: list) -> ToolResult:
        """End a foreground call that did not settle, and cancel it if the holding repeats.

        `_stuck_facts` reads the progress payload; a held answer that carries none is invisible to
        it, so this counts the reports instead. The count is per action id: a new action starts at
        one, and the same id held `STUCK_HELD_REPORTS` ticks in a row is cancelled the way a stuck
        walk is, because from here the loop cannot decide anything at all.
        """
        held = _held(res, waited_s, tuple(drained))
        if not held.action_id:
            return held
        count = self._held_counts.get(held.action_id, 0) + 1
        self._held_counts[held.action_id] = count
        if count < STUCK_HELD_REPORTS or self._stuck_facts(res):
            return held
        self._held_counts.pop(held.action_id, None)
        facts = f"{count} held reports in a row, {waited_s:.0f} s waited"
        cancelled = await self._cancel_stuck(held.action_id, facts)
        return ToolResult(cancelled.ok, cancelled.text, cancelled.data, cancelled.action_id,
                          cancelled.settled, cancelled.status, cancelled.raw, tuple(drained))

    @staticmethod
    def _stuck_facts(res: ToolResult) -> str | None:
        """The progress facts of an action that runs long and gets nowhere.

        Two shapes of nowhere, and the guard has to see both: the walk that travels far and ends
        where it began, and the action that never moved the body at all (see the constants).
        """
        data = res.data if isinstance(res.data, dict) else {}
        progress = _find(data, "progress")
        if not isinstance(progress, dict):
            return None
        inner = progress.get("progress") if isinstance(progress.get("progress"), dict) else progress
        elapsed = inner.get("elapsedMs")
        travelled = inner.get("distanceTravelledBlocks")
        from_start = inner.get("distanceFromStartBlocks")
        if not (isinstance(elapsed, (int, float)) and elapsed >= STUCK_ELAPSED_MS
                and isinstance(travelled, (int, float))):
            return None
        if (travelled >= STUCK_TRAVELLED_BLOCKS
                and isinstance(from_start, (int, float)) and from_start <= STUCK_FROM_START_BLOCKS):
            return (f"{elapsed / 1000:.0f} s elapsed, {travelled:.0f} blocks travelled, "
                    f"{from_start:.1f} blocks from start")
        if travelled <= STUCK_IDLE_TRAVELLED_BLOCKS:
            return f"{elapsed / 1000:.0f} s elapsed, {travelled:.1f} blocks travelled"
        return None

    async def _cancel_stuck(self, action_id: str, facts: str) -> ToolResult:
        """Release the body from an oscillating action and retrieve its settlement.

        While the foreground owns the body the loop cannot act at all, so the only way out of a
        stuck action is the server's own cancel. Retrieving the result in the same breath keeps
        the next tick from being gated by RESULT_NOT_RETRIEVED.
        """
        cancel = _extract(await self._raw_call("cancel_foreground_action", {
            "action_id": action_id,
            "reason": f"stuck without progress: {facts}",
            "rationale": "cancel the oscillating foreground action so the loop can re-decide",
            "response_format": "json",
        }))
        if _envelope_state(cancel.data) == "refused":
            return cancel
        for _ in range(5):
            settled = _extract(await self._raw_call("wait_for_action", {
                "action_id": action_id,
                "timeout_ms": self.cfg.poll_ms,
                "rationale": "retrieve the cancelled action's result",
                "response_format": "json",
            }))
            if settled.settled:
                return ToolResult(False, f"[STUCK_FOREGROUND] cancelled {action_id}: {facts}",
                                  settled.data, action_id, True, status="cancelled",
                                  raw=settled.raw)
        return ToolResult(False,
                          f"[STUCK_FOREGROUND] cancellation requested for {action_id}: {facts}",
                          cancel.data, action_id, False, status="cancelling")
