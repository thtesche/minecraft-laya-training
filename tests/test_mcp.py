"""The foreground gating state machine: a refused submission must be drained and retried.

Live, a `navigate` whose result was never retrieved made the server answer every later
submission with RESULT_NOT_RETRIEVED. The action id lives only in the structured data
(`unretrievedActionId`), so the old text-regex recovery never fired and the run stood still.
"""

from __future__ import annotations

import asyncio
import unittest

from mlaya.config import MCPConfig
from mlaya.mcp import MCPExecutor, _extract, _gated_id

PENDING = "58d1d3e1-8a65-49b8-812a-6eb4587c72f9"
MINE = "c0ffee00-1111-2222-3333-444444444444"


class _Content:
    def __init__(self, text: str) -> None:
        self.text = text


class _Res:
    """Stands in for an mcp CallToolResult."""

    def __init__(self, structured=None, text: str = "", is_error: bool = False) -> None:
        self.structured_content = structured
        self.content = [_Content(text)] if text else []
        self.is_error = is_error


def _refused(pending: str) -> _Res:
    return _Res(
        structured={"response": {"format": "json", "data": {
            "state": "refused",
            "code": "RESULT_NOT_RETRIEVED",
            "error": "No new action started. Call wait_for_action with unretrievedActionId to "
                     "retrieve the preceding full result.",
            "unretrievedActionId": pending,
        }}},
        is_error=True,
        text="No new action started. Call wait_for_action with unretrievedActionId to retrieve "
             "the preceding full result.",
    )


def _settled(action_id: str, status: str = "succeeded") -> _Res:
    return _Res(structured={"response": {"format": "json", "data": {
        "state": "settled",
        "actionId": action_id,
        "output": {"action": "drop_item", "result": {"status": status}},
    }}})


class GatedIdTest(unittest.TestCase):
    def test_pending_id_comes_from_structured_data_not_text(self) -> None:
        res = _extract(_refused(PENDING))
        self.assertFalse(res.ok)
        # The text names only the parameter; the id lives in the structured data.
        self.assertNotIn(PENDING, res.text)
        self.assertEqual(_gated_id(res), ("RESULT_NOT_RETRIEVED", PENDING))

    def test_settled_result_is_not_gated(self) -> None:
        self.assertEqual(_gated_id(_extract(_settled(MINE))), ("", None))


class DrainTest(unittest.IsolatedAsyncioTestCase):
    def _exec(self, script: list) -> tuple[MCPExecutor, list]:
        ex = MCPExecutor(MCPConfig())
        calls: list[tuple[str, dict]] = []

        async def fake(name: str, args: dict):
            calls.append((name, args))
            return script.pop(0)

        ex._raw_call = fake  # type: ignore[assignment]
        return ex, calls

    async def test_refused_submission_drains_then_resubmits(self) -> None:
        ex, calls = self._exec([_refused(PENDING), _settled(PENDING), _settled(MINE)])
        res = await ex.call("drop_item", {"items": [{"item_name": "andesite"}]}, "test")
        self.assertTrue(res.ok)
        self.assertEqual(res.action_id, MINE)
        self.assertEqual([n for n, _ in calls], ["drop_item", "wait_for_action", "drop_item"])
        # each submission carries a fresh submission_id
        self.assertNotEqual(calls[0][1]["submission_id"], calls[2][1]["submission_id"])

    async def test_clean_submission_is_not_retried(self) -> None:
        ex, calls = self._exec([_settled(MINE)])
        res = await ex.call("drop_item", {}, "test")
        self.assertTrue(res.ok)
        self.assertEqual([n for n, _ in calls], ["drop_item"])

    async def test_a_drained_settlement_is_carried_on_the_result(self) -> None:
        # The drain is the only place the loop ever sees an action that outlived its own tick: run273
        # drained a 1400-block `locate_stronghold` to unblock `go_home` and lost the frame the locate
        # had confirmed with the drain.
        ex, calls = self._exec([_refused(PENDING), _settled(PENDING), _settled(MINE)])
        res = await ex.call("drop_item", {}, "test")
        self.assertTrue(res.ok)
        self.assertEqual([d.action_id for d in res.drained], [PENDING])
        self.assertTrue(res.drained[0].settled)

    async def test_a_held_tick_keeps_the_drain_it_already_made(self) -> None:
        ex = MCPExecutor(MCPConfig(max_polls=2))
        script = [_refused(PENDING), _settled(PENDING)]
        calls: list[str] = []

        async def fake(name: str, args: dict):
            calls.append(name)
            return script.pop(0) if script else _held_progress(MINE)

        ex._raw_call = fake  # type: ignore[assignment]
        res = await ex.call("drop_item", {}, "test")
        self.assertEqual(res.status, "held")
        self.assertEqual([d.action_id for d in res.drained], [PENDING])


def _held_progress(action_id: str) -> _Res:
    """A `wait_for_action` answer for an action the hostile reflex has suspended (run89)."""
    return _Res(structured={"response": {"format": "json", "data": {
        "state": "pending",
        "wakeReason": "timeout",
        "actionId": action_id,
        "survival": {"owner": {"current": "hostile_reflex"},
                     "response": {"capability": "combat", "kind": "fight", "phase": "hold",
                                  "phaseTicks": 55712}},
    }}})


class WaitBudgetTest(unittest.IsolatedAsyncioTestCase):
    """One foreground call waits at most `action_wait_ms`, drains included.

    run89: the hostile reflex held the body in a fight it could not finish, and each tick sat in
    `wait_for_action` for the full `max_polls` - 31 minutes, and 93 when a refused submission
    drained the held action three times over.
    """

    def _exec(self, answer) -> tuple[MCPExecutor, list]:
        cfg = MCPConfig(action_wait_ms=0)
        ex = MCPExecutor(cfg)
        calls: list[str] = []

        async def fake(name: str, args: dict):
            calls.append(name)
            return answer(name)

        ex._raw_call = fake  # type: ignore[assignment]
        return ex, calls

    async def test_a_held_action_ends_the_call_with_the_holder_named(self) -> None:
        ex, calls = self._exec(lambda name: _held_progress(MINE))
        res = await ex.call("collect_mob_drop", {"mob_name": "sheep"}, "test")
        self.assertFalse(res.ok)
        self.assertEqual(res.status, "held")
        self.assertIn("[BODY_HELD]", res.text)
        self.assertIn("hostile_reflex", res.text)
        self.assertIn("fight/hold", res.text)
        self.assertIn("waited 0 s", res.text)
        self.assertEqual(calls, ["collect_mob_drop"])

    async def test_a_drain_that_does_not_settle_is_not_resubmitted(self) -> None:
        ex, calls = self._exec(lambda name: _refused(PENDING))
        res = await ex.call("collect_mob_drop", {"mob_name": "sheep"}, "test")
        self.assertEqual(res.status, "held")
        self.assertEqual(calls, ["collect_mob_drop"])

    async def test_the_budget_bounds_the_polls(self) -> None:
        cfg = MCPConfig(action_wait_ms=50, poll_ms=10)
        ex = MCPExecutor(cfg)
        polls = 0

        async def fake(name: str, args: dict):
            nonlocal polls
            if name == "wait_for_action":
                polls += 1
                await asyncio.sleep(0.02)
            return _held_progress(MINE)

        ex._raw_call = fake  # type: ignore[assignment]
        res = await ex.call("collect_mob_drop", {}, "test")
        self.assertEqual(res.status, "held")
        self.assertLess(polls, 10)


def _pending(action_id: str) -> _Res:
    """A `wait_for_action` answer for an action still running, its progress naming a status."""
    return _Res(structured={"response": {"format": "json", "data": {
        "state": "pending",
        "wakeReason": "timeout",
        "actionId": action_id,
        "progress": {"actionId": action_id, "action": "collect_mob_drop",
                     "progress": {"status": "succeeded"}},
    }}})


def _oscillating(action_id: str, elapsed: int, travelled: float, from_start: float) -> _Res:
    """A `wait_for_action` answer whose progress runs long, far and back to the start."""
    return _Res(structured={"response": {"format": "json", "data": {
        "state": "pending",
        "wakeReason": "timeout",
        "actionId": action_id,
        "progress": {"actionId": action_id, "action": "collect_block",
                     "progress": {"elapsedMs": elapsed,
                                  "distanceTravelledBlocks": travelled,
                                  "distanceFromStartBlocks": from_start}},
    }}})


class StuckForegroundTest(unittest.IsolatedAsyncioTestCase):
    """An action that runs for minutes while getting nowhere is cancelled, not waited out.

    Live, run113 it84: `collect_block` asked for 8 obsidian, formed one at the pour, then walked
    back to a natural deposit 124 blocks away - 14 minutes, 2491 blocks travelled, 2 blocks from
    where it started, checkpoint stuck at 1/8. While the foreground owns the body the loop cannot
    act at all, so the executor has to release it with the server's own cancel.
    """

    def _exec(self, script: list) -> tuple[MCPExecutor, list]:
        ex = MCPExecutor(MCPConfig())
        calls: list[str] = []

        async def fake(name: str, args: dict):
            calls.append(name)
            return script.pop(0)

        ex._raw_call = fake  # type: ignore[assignment]
        return ex, calls

    async def test_an_oscillating_action_is_cancelled_and_retrieved(self) -> None:
        script = [
            _oscillating(MINE, 300_000, 1427.0, 2.3),   # submission: pending, already stuck
            _oscillating(MINE, 320_000, 1500.0, 2.4),   # first poll trips the guard
            _Res(structured={"response": {"format": "json", "data": {
                "state": "cancellation_requested", "actionId": MINE,
                "cancellation": {"kind": "cancellation_requested", "action": "collect_block",
                                 "startedAt": "2026-10-29T17:31:00Z"}}}}),
            _settled(MINE, status="cancelled"),
        ]
        ex, calls = self._exec(script)
        res = await ex.call("collect_block", {"block_name": "obsidian"}, "test")
        self.assertFalse(res.ok)
        self.assertEqual(res.status, "cancelled")
        self.assertIn("[STUCK_FOREGROUND]", res.text)
        # The settlement is retrieved in the same breath, so the next tick is not gated.
        self.assertEqual(calls, ["collect_block", "wait_for_action",
                                 "cancel_foreground_action", "wait_for_action"])

    async def test_a_long_walk_that_gets_everywhere_is_not_cancelled(self) -> None:
        # Elapsed alone is not the tell: a navigate that ends far from its start is travelling,
        # not oscillating.
        cfg = MCPConfig(action_wait_ms=50, poll_ms=10)
        ex = MCPExecutor(cfg)
        calls: list[str] = []

        async def fake(name: str, args: dict):
            calls.append(name)
            return _oscillating(MINE, 300_000, 500.0, 480.0)

        ex._raw_call = fake  # type: ignore[assignment]
        res = await ex.call("navigate", {"x": 500, "y": 60, "z": 0}, "test")
        self.assertEqual(res.status, "held")
        self.assertNotIn("cancel_foreground_action", calls)

    async def test_an_action_that_never_moved_the_body_is_cancelled(self) -> None:
        # run294 it328-330: `gather_mushrooms` held the foreground three ticks at (-509,33,-142),
        # every tick answering `[BODY_HELD]`. The oscillating guard reads 400 blocks of travel and
        # this action travelled none, so the deadlock waited out the poll budget instead of ending.
        script = [
            _oscillating(MINE, 260_000, 0.0, 0.4),
            _oscillating(MINE, 300_000, 1.2, 0.6),
            _Res(structured={"response": {"format": "json", "data": {
                "state": "cancellation_requested", "actionId": MINE,
                "cancellation": {"kind": "cancellation_requested", "action": "collect_block"}}}}),
            _settled(MINE, status="cancelled"),
        ]
        ex, calls = self._exec(script)
        res = await ex.call("collect_block", {"block_name": "netherrack"}, "test")
        self.assertFalse(res.ok)
        self.assertEqual(res.status, "cancelled")
        self.assertIn("[STUCK_FOREGROUND]", res.text)
        self.assertEqual(calls, ["collect_block", "wait_for_action",
                                 "cancel_foreground_action", "wait_for_action"])

    async def test_a_short_action_still_in_place_is_not_cancelled(self) -> None:
        # A dig that has not moved yet is not stuck: the guard waits for the elapsed floor.
        cfg = MCPConfig(action_wait_ms=50, poll_ms=10)
        ex = MCPExecutor(cfg)
        calls: list[str] = []

        async def fake(name: str, args: dict):
            calls.append(name)
            return _oscillating(MINE, 30_000, 0.0, 0.0)

        ex._raw_call = fake  # type: ignore[assignment]
        res = await ex.call("collect_block", {}, "test")
        self.assertEqual(res.status, "held")
        self.assertNotIn("cancel_foreground_action", calls)

    async def test_the_same_action_held_three_ticks_is_cancelled(self) -> None:
        # run297 it259-263: one action (`959e7aa3…`, owner `collect_mob_drop`) was reported held on
        # five ticks, and its answers carried no progress numbers - neither the 400-block walk tell
        # nor the never-moved tell could read it. The count of held reports is the only fact left.
        cfg = MCPConfig(action_wait_ms=0)
        ex = MCPExecutor(cfg)
        calls: list[str] = []

        async def fake(name: str, args: dict):
            calls.append(name)
            if name == "cancel_foreground_action":
                return _Res(structured={"response": {"format": "json", "data": {
                    "state": "cancellation_requested", "actionId": MINE,
                    "cancellation": {"kind": "cancellation_requested", "action": "collect_mob"}}}})
            if name == "wait_for_action":
                return _settled(MINE, status="cancelled")
            return _held_progress(MINE)

        ex._raw_call = fake  # type: ignore[assignment]
        for _ in range(2):
            res = await ex.call("hunt_skeleton", {}, "test")
            self.assertEqual(res.status, "held")
        res = await ex.call("collect_drops", {}, "test")
        self.assertEqual(res.status, "cancelled")
        self.assertIn("[STUCK_FOREGROUND]", res.text)
        self.assertEqual(calls, ["hunt_skeleton", "hunt_skeleton", "collect_drops",
                                 "cancel_foreground_action", "wait_for_action"])

    async def test_a_held_action_that_settles_clears_its_count(self) -> None:
        # Two holds, then the action settles: the next action starts fresh at one report, so a
        # later hold is not the third of a run that already ended.
        script = [
            _held_progress(MINE), _held_progress(MINE), _held_progress(MINE),   # held, count 1
            _held_progress(MINE), _held_progress(MINE), _held_progress(MINE),   # held, count 2
            _held_progress(MINE), _settled(MINE),                               # settles
            _held_progress(MINE), _held_progress(MINE), _held_progress(MINE),   # held, count 1
        ]
        cfg = MCPConfig(action_wait_ms=10_000, poll_ms=10, max_polls=2)
        ex = MCPExecutor(cfg)
        calls: list[str] = []

        async def fake(name: str, args: dict):
            calls.append(name)
            return script.pop(0)

        ex._raw_call = fake  # type: ignore[assignment]
        for expect in ("held", "held", "succeeded", "held"):
            res = await ex.call("hunt_skeleton", {}, "test")
            self.assertEqual(res.status, expect)
        self.assertNotIn("cancel_foreground_action", calls)

    async def test_a_cancel_refused_by_the_server_is_reported_not_retried(self) -> None:
        script = [
            _oscillating(MINE, 300_000, 1427.0, 2.3),
            _oscillating(MINE, 320_000, 1500.0, 2.4),
            _Res(structured={"response": {"format": "json", "data": {
                "state": "refused", "code": "NOT_CANCELLABLE",
                "error": "this action cannot be cancelled"}}}, is_error=True),
        ]
        ex, calls = self._exec(script)
        res = await ex.call("collect_block", {}, "test")
        self.assertFalse(res.ok)
        self.assertEqual(calls, ["collect_block", "wait_for_action", "cancel_foreground_action"])
        self.assertNotIn("wait_for_action", calls[3:])


class SettledStateTest(unittest.IsolatedAsyncioTestCase):
    """The envelope's `state` says whether an action settled, not a nested `status`.

    run90 it76: a hunt that collected two of six chicken settled with result status `partial`,
    which the depth-first `status` search read as still running. Every `wait_for_action` answered
    at once with the same settlement, 900 polls ran out in two minutes, and the tick ended
    `[BODY_HELD] ... owner unknown` while nothing held the body.
    """

    def test_a_partial_settlement_is_settled(self) -> None:
        res = _extract(_settled(MINE, status="partial"))
        self.assertTrue(res.settled)
        self.assertEqual(res.status, "partial")

    def test_a_pending_answer_is_running_whatever_its_progress_says(self) -> None:
        self.assertFalse(_extract(_pending(MINE)).settled)

    def test_an_acceptance_is_running(self) -> None:
        res = _extract(_Res(structured={"response": {"format": "json", "data": {
            "state": "accepted", "actionId": MINE, "action": "collect_mob_drop",
            "admittedAt": "2026-10-23T21:00:00Z"}}}))
        self.assertFalse(res.settled)

    def test_a_markdown_answer_still_reads_its_status_line(self) -> None:
        res = _extract(_Res(text=f"Action ID: {MINE}\nStatus: partial"))
        self.assertTrue(res.settled)

    async def test_a_partial_hunt_is_retrieved_once(self) -> None:
        script = [_pending(MINE), _settled(MINE, status="partial")]
        ex = MCPExecutor(MCPConfig())
        calls: list[str] = []

        async def fake(name: str, args: dict):
            calls.append(name)
            return script.pop(0)

        ex._raw_call = fake  # type: ignore[assignment]
        res = await ex.call("collect_mob_drop", {"mob_name": "chicken"}, "test")
        self.assertNotEqual(res.status, "held")
        self.assertEqual(res.status, "partial")
        self.assertEqual(calls, ["collect_mob_drop", "wait_for_action"])


class TransportTest(unittest.IsolatedAsyncioTestCase):
    """A malformed HTTP response is answered, not obeyed.

    Live, run59: `MCPError: Unexpected content type:` on the way to `view_blocks` ended a
    600-tick run outright. `_raw_call` had no exception handling at all, so one unreadable
    response took the process down.

    The asymmetry is the whole design. A read has no effect on the world, so it is retried - there
    is nothing to double up. A foreground action may already be running out there, and `_payload`
    mints a fresh `submission_id` per attempt, so a resubmission could start a second one. That
    one is contained instead: the tick is recorded as a refusal and the run goes on.
    """

    def _exec(self, script: list, failures: int = 0) -> tuple[MCPExecutor, list]:
        ex = MCPExecutor(MCPConfig())
        ex._RETRY_BACKOFF_S = 0.0          # no waiting in tests
        calls: list[tuple[str, dict]] = []

        left = [failures]

        async def fake(name: str, args: dict):
            calls.append((name, args))
            if left[0] > 0:
                left[0] -= 1
                raise RuntimeError("Unexpected content type:")
            return script.pop(0)

        ex._raw_call = fake  # type: ignore[assignment]
        return ex, calls

    async def test_a_read_survives_one_malformed_response(self) -> None:
        ex, calls = self._exec([_settled(MINE)], failures=1)
        res = await ex.read("view_status", {}, "test")
        self.assertTrue(res.ok)
        self.assertEqual(len(calls), 2)      # asked again, got an answer

    async def test_a_read_that_never_answers_still_raises(self) -> None:
        # Contained forever would be worse: perception is what every decision is made from, and a
        # run talking to a server that cannot answer it is a run spinning to its tick limit.
        ex, calls = self._exec([], failures=99)
        with self.assertRaises(RuntimeError):
            await ex.read("view_status", {}, "test")
        self.assertEqual(len(calls), MCPExecutor._READ_ATTEMPTS)

    async def test_a_write_that_loses_its_answer_is_never_submitted_twice(self) -> None:
        ex, calls = self._exec([], failures=99)
        res = await ex.call("drop_item", {}, "test")
        self.assertFalse(res.ok)
        self.assertTrue(res.text.startswith("[TRANSPORT]"))
        # One call. A second submission would carry a second submission_id and could start a
        # second drop for a request the server may already have accepted.
        self.assertEqual([n for n, _ in calls], ["drop_item"])

    async def test_five_blind_writes_end_the_run_loudly(self) -> None:
        # The containment must not become a spin: a dead server fails every tick the same way,
        # and a run that reaches its tick limit with nothing to show for it hides the cause.
        ex, calls = self._exec([], failures=99)
        for _ in range(MCPExecutor._MAX_TRANSPORT_FAILURES - 1):
            self.assertFalse((await ex.call("drop_item", {}, "test")).ok)
        with self.assertRaises(RuntimeError) as caught:
            await ex.call("drop_item", {}, "test")
        self.assertIn("[TRANSPORT_DOWN]", str(caught.exception))
        self.assertEqual(len(calls), MCPExecutor._MAX_TRANSPORT_FAILURES)


if __name__ == "__main__":
    unittest.main()
