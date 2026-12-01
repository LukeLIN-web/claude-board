"""Async background work (transcripts.extract_background_tasks) and the triage
call built on it (core.patrol).

The card's triage answers one question for someone scanning the board: does this
session need me? Two states are easy to confuse and expensive to mix up — a
session waiting on work that is still running (leave it alone) and one holding a
finished task's notification it never picked up (go type something). Both look
identical from the outside: quiet session, no output, status says busy.
"""
import json
import os
import time
import unittest

from core import patrol, transcripts
from tests.helpers import scratch_dir, write_jsonl


def _launch(tid, name, inp):
    return {"type": "assistant", "timestamp": "2026-09-08T20:40:00Z",
            "message": {"stop_reason": "tool_use",
                        "content": [{"type": "tool_use", "id": tid,
                                     "name": name, "input": inp}]}}


def _end_turn(text):
    return {"type": "assistant", "timestamp": "2026-09-08T20:53:31Z",
            "message": {"stop_reason": "end_turn",
                        "content": [{"type": "text", "text": text}]}}


def _notification(task_id, tool_use_id="", status="completed", summary="Agent finished"):
    tool = f"<tool-use-id>{tool_use_id}</tool-use-id>\n" if tool_use_id else ""
    return (f"<task-notification>\n<task-id>{task_id}</task-id>\n{tool}"
            f"<status>{status}</status>\n<summary>{summary}</summary>\n</task-notification>")


def _queue(op, body, ts="2026-09-08T21:00:33Z"):
    return {"type": "queue-operation", "operation": op, "timestamp": ts, "content": body}


def _delivered(body, ts="2026-09-08T21:16:11Z"):
    """The notification arriving as a user turn — the session took it."""
    return {"type": "user", "timestamp": ts, "message": {"content": body}}


# What each kind of launch answers at once, naming the <task-id> its notices carry.
_LAUNCH_ANSWERS = {
    "Agent": "Async agent launched successfully.\nagentId: {} (internal ID - do not mention to user.",
    "Bash": "Command running in background with ID: {}. Output is being written to: /tmp/x.output",
    "Monitor": "Monitor started (task {}, persistent — runs until TaskStop or session end).",
}
_LAUNCH_INPUTS = {
    "Agent": {"description": "W6 facts"},
    "Bash": {"command": "make", "description": "W6 facts", "run_in_background": True},
    "Monitor": {"command": "tail log", "description": "W6 facts", "persistent": True},
}


def _answered(tid, name, task_id, ts="2026-09-08T20:40:01Z"):
    """The launch's tool_result, as the CLI logs it: a list of text blocks."""
    text = _LAUNCH_ANSWERS[name].format(task_id)
    return {"type": "user", "timestamp": ts,
            "message": {"content": [{"type": "tool_result", "tool_use_id": tid,
                                     "content": [{"type": "text", "text": text}]}]}}


class BackgroundLedgerTests(unittest.TestCase):
    """extract_background_tasks: launch → completion notification → delivery."""

    def _tasks(self, rows):
        return transcripts.extract_background_tasks(write_jsonl(rows, ensure_ascii=False))

    def test_a_launch_with_no_notification_is_still_running(self):
        got = self._tasks([
            _launch("t1", "Agent", {"description": "W6 facts", "prompt": "go"}),
            _end_turn("挂上了"),
        ])
        self.assertEqual([(t["type"], t["state"]) for t in got], [("agent", "running")])

    def test_a_launch_is_running_even_though_its_tool_result_came_back(self):
        # The trap this module was built on: an async launch answers immediately
        # ("Async agent launched successfully") and works on afterwards, so
        # "tool_use without tool_result" — the old test — matched nothing at all.
        got = self._tasks([
            _launch("t1", "Agent", {"description": "W6 facts"}),
            {"type": "user", "timestamp": "2026-09-08T20:40:01Z",
             "message": {"content": [{"type": "tool_result", "tool_use_id": "t1",
                                      "content": "Async agent launched successfully."}]}},
            _end_turn("挂上了"),
        ])
        self.assertEqual([t["state"] for t in got], ["running"])

    def test_completion_the_session_never_took_is_undelivered(self):
        got = self._tasks([
            _launch("t1", "Agent", {"description": "W6 facts: prompts"}),
            _end_turn("只剩这个子代理"),
            _queue("enqueue", _notification("task1", "t1")),
        ])
        self.assertEqual([(t["state"], t["description"]) for t in got],
                         [("undelivered", "W6 facts: prompts")])
        self.assertEqual(got[0]["ts"], transcripts._parse_ts("2026-09-08T21:00:33Z"))

    def test_a_subagents_own_task_is_not_this_sessions_to_take(self):
        # A forked subagent's background Bash reports into the parent's queue,
        # and the subagent drains it after its current (possibly minutes-long)
        # tool call; the parent sitting idle at end_turn is not the reader.
        got = self._tasks([
            _launch("t1", "Agent", {"description": "land the dev set"}),
            _end_turn("交给后台分支了"),
            _queue("enqueue", _notification("task9", "sub_t7")),
        ])
        self.assertEqual([(t["type"], t["state"]) for t in got], [("agent", "running")])

    def test_completion_removed_from_the_queue_is_settled(self):
        # `remove` is the row that says Claude took the item — the opposite of
        # the item still waiting, though both are `queue-operation` rows.
        got = self._tasks([
            _launch("t1", "Agent", {"description": "W6 facts"}),
            _end_turn("等着"),
            _queue("enqueue", _notification("task1", "t1")),
            _queue("remove", _notification("task1", "t1"), ts="2026-09-08T21:00:34Z"),
        ])
        self.assertEqual(got, [])

    def test_completion_delivered_as_a_user_turn_is_settled(self):
        got = self._tasks([
            _launch("t1", "Agent", {"description": "W6 facts"}),
            _end_turn("等着"),
            _queue("enqueue", _notification("task1", "t1")),
            _delivered(_notification("task1", "t1")),
        ])
        self.assertEqual(got, [])

    def test_the_last_notification_settles_by_task_id_alone(self):
        # A task reports twice and the final one carries no <tool-use-id>, so
        # <task-id> has to be the identity or the two never pair up.
        got = self._tasks([
            _launch("t1", "Agent", {"description": "W6 facts"}),
            _end_turn("等着"),
            _queue("enqueue", _notification("task1", "t1")),
            _queue("enqueue", _notification("task1"), ts="2026-09-08T21:12:35Z"),
            _delivered(_notification("task1")),
        ])
        self.assertEqual(got, [])

    def test_a_progress_event_is_not_a_completion(self):
        got = self._tasks([
            _launch("t1", "Monitor", {"description": "watch the eval", "persistent": True}),
            _end_turn("盯着"),
            _queue("enqueue", _notification("task1", "t1", status="running")),
        ])
        self.assertEqual([t["state"] for t in got], ["running"])

    def test_a_monitor_event_is_not_a_completion(self):
        # What a Monitor actually reports with: an <event>, and no <status> at all.
        event = ("<task-notification>\n<task-id>task1</task-id>\n"
                 "<summary>Monitor event: \"eval\"</summary>\n<event>PROG 8/50</event>\n"
                 "</task-notification>")
        got = self._tasks([
            _launch("t1", "Monitor", {"description": "watch the eval", "persistent": True}),
            _end_turn("盯着"),
            _queue("enqueue", event),
            _queue("remove", event, ts="2026-09-08T21:00:34Z"),
        ])
        self.assertEqual([t["state"] for t in got], ["running"])

    def test_a_task_that_ended_any_other_way_is_over_too(self):
        # A background command exiting non-zero reports `failed`; TaskStop and a
        # dying session report `killed` / `stopped`. Each ends the task as surely
        # as `completed` — read as a progress event, it stayed "running" for good.
        for status in ("failed", "killed", "stopped"):
            with self.subTest(status=status):
                got = self._tasks([
                    _launch("t1", "Bash", {"command": "make", "run_in_background": True}),
                    _end_turn("等着"),
                    _queue("enqueue", _notification("task1", "t1", status=status)),
                    _queue("remove", _notification("task1", "t1", status=status),
                           ts="2026-09-08T21:00:34Z"),
                ])
                self.assertEqual(got, [])
                got = self._tasks([
                    _launch("t1", "Bash", {"command": "make", "run_in_background": True}),
                    _end_turn("等着"),
                    _queue("enqueue", _notification("task1", "t1", status=status)),
                ])
                self.assertEqual([t["state"] for t in got], ["undelivered"])

    def test_a_notice_handed_straight_to_the_session_settles_it(self):
        # An idle session takes the notice at once: no enqueue/remove pair, just
        # the user turn — or, on other transcripts, the queued_command attachment.
        as_attachment = {"type": "attachment", "timestamp": "2026-09-08T21:16:11Z",
                         "attachment": {"type": "queued_command",
                                        "commandMode": "task-notification",
                                        "prompt": _notification("task1", "t1")}}
        for row in (_delivered(_notification("task1", "t1")), as_attachment):
            with self.subTest(row=row["type"]):
                got = self._tasks([
                    _launch("t1", "Bash", {"command": "make", "run_in_background": True}),
                    _end_turn("等着"),
                    row,
                ])
                self.assertEqual(got, [])

    def test_a_flush_settles_what_it_cannot_name(self):
        # `dequeue` carries no content. It shows up alongside real deliveries, so
        # it is read as one: a missed stall is quieter than a false alarm.
        got = self._tasks([
            _launch("t1", "Agent", {"description": "W6 facts"}),
            _end_turn("等着"),
            _queue("enqueue", _notification("task1", "t1")),
            {"type": "queue-operation", "operation": "dequeue",
             "timestamp": "2026-09-08T21:16:11Z", "content": None},
        ])
        self.assertEqual(got, [])

    def test_an_undelivered_completion_with_no_launch_still_reports(self):
        # Nothing to name it with but its own summary — still worth surfacing.
        got = self._tasks([
            _end_turn("在等"),
            _queue("enqueue", _notification("task1", summary="Agent \"scan\" finished")),
        ])
        self.assertEqual([(t["state"], t["description"]) for t in got],
                         [("undelivered", 'Agent "scan" finished')])

    def test_a_notice_with_no_tool_use_id_finds_its_launch_by_the_id_it_was_given(self):
        # A finished agent can report with <task-id> alone. The launch's answer
        # named that id, so the two still pair: otherwise the work read as
        # running for the rest of the session, and an unread notice showed twice.
        for name in _LAUNCH_ANSWERS:
            with self.subTest(name=name):
                launch = [_launch("t1", name, _LAUNCH_INPUTS[name]),
                          _answered("t1", name, "task1"), _end_turn("等着")]
                got = self._tasks([*launch, _queue("enqueue", _notification("task1")),
                                   _delivered(_notification("task1"))])
                self.assertEqual(got, [])
                got = self._tasks([*launch, _queue("enqueue", _notification("task1"))])
                self.assertEqual([(t["state"], t["description"]) for t in got],
                                 [("undelivered", "W6 facts")])

    def test_foreground_work_is_not_tracked(self):
        got = self._tasks([
            _launch("t1", "Bash", {"command": "sleep 600"}),
            _end_turn("跑着"),
        ])
        self.assertEqual(got, [])

    def test_each_kind_of_async_launch_is_tracked(self):
        got = self._tasks([
            _launch("t1", "Bash", {"command": "train.sh", "run_in_background": True}),
            _launch("t2", "Monitor", {"command": "tail log", "persistent": True}),
            _launch("t3", "Agent", {"description": "scan the courts"}),
            _end_turn("三件"),
        ])
        self.assertEqual({t["type"] for t in got}, {"bash_bg", "monitor", "agent"})


_STARTED = transcripts._parse_ts("2026-09-08T20:00:00Z")  # the process's start
_CLEARED = "2026-09-08T20:50:00Z"


def _clear(ts=_CLEARED, **row):
    """The head of a transcript a /clear opened: the caveat, then the command."""
    return [{"type": "mode", "mode": "normal"},
            {"type": "user", "isMeta": True, "timestamp": ts,
             "message": {"content": "<local-command-caveat>The command below was run "
                                    "directly in Claude Code.</local-command-caveat>"}, **row},
            {"type": "user", "timestamp": ts, **row,
             "message": {"content": "<command-name>/clear</command-name>\n"
                                    "<command-message>clear</command-message>\n"
                                    "<command-args></command-args>"}},
            {"type": "system", "subtype": "local_command", "timestamp": ts,
             "content": "<local-command-stdout></local-command-stdout>"}]


class ClearedSessionTests(unittest.TestCase):
    """extract_background_tasks across /clear: the work keeps running, and its
    notices land in the new transcript, which never saw it launched."""

    def setUp(self):
        self.dir = scratch_dir()

    def _file(self, name, rows, written=_CLEARED):
        """A transcript in the project directory, last written at `written`."""
        p = write_jsonl(rows, self.dir / f"{name}.jsonl", ensure_ascii=False)
        at = transcripts._parse_ts(written)
        os.utime(p, (at, at))
        return p

    def _bash(self, tid="t1", task_id="task1", what="train.sh"):
        return [_launch(tid, "Bash", {"command": what, "description": what,
                                      "run_in_background": True}),
                _answered(tid, "Bash", task_id), _end_turn("挂上了")]

    def _tasks(self, path, since=_STARTED):
        return [(t["state"], t["description"])
                for t in transcripts.extract_background_tasks(path, since)]

    def test_work_launched_before_a_clear_is_still_running_after_it(self):
        self._file("old", self._bash())
        new = self._file("new", _clear(), written="2026-09-08T20:55:00Z")
        self.assertEqual(self._tasks(new), [("running", "train.sh")])
        # Without the process's start the new transcript is read alone.
        self.assertEqual(transcripts.extract_background_tasks(new), [])

    def test_its_notice_after_the_clear_settles_it_or_waits_on_a_person(self):
        self._file("old", self._bash())
        notice = _notification("task1", "t1", summary='Background command "train.sh" completed')
        new = self._file("new", [*_clear(), _queue("enqueue", notice)])
        self.assertEqual(self._tasks(new), [("undelivered", "train.sh")])
        with open(new, "a") as f:
            f.write(json.dumps(_queue("remove", notice)) + "\n")
        self.assertEqual(self._tasks(new), [])

    def test_a_flush_after_the_clear_settles_a_notice_queued_before_it(self):
        # The queue outlives the /clear; a `dequeue` names nothing, so it settles
        # whatever was waiting, the old transcript's notices included.
        self._file("old", [*self._bash(), _queue("enqueue", _notification("task1", "t1"))])
        new = self._file("new", [*_clear(), _queue("dequeue", None)])
        self.assertEqual(self._tasks(new), [])

    def test_work_that_finished_before_the_clear_stays_finished(self):
        notice = _notification("task1", "t1")
        self._file("old", [*self._bash(), _queue("enqueue", notice), _queue("remove", notice)])
        new = self._file("new", _clear())
        self.assertEqual(self._tasks(new), [])

    def test_each_clear_back_to_the_process_start_is_read(self):
        self._file("a", self._bash("t1", "task1", "first"), written="2026-09-08T20:30:00Z")
        self._file("b", [*_clear("2026-09-08T20:30:00Z"), *self._bash("t2", "task2", "second")])
        c = self._file("c", _clear(), written="2026-09-08T20:59:00Z")
        self.assertEqual(self._tasks(c), [("running", "first"), ("running", "second")])

    def test_a_clear_from_before_the_process_started_is_not_followed(self):
        # The session was resumed from a cleared transcript: the clear, and the
        # work it carried over, belonged to a process that has since exited.
        self._file("old", self._bash())
        new = self._file("new", _clear())
        self.assertEqual(self._tasks(new, since=transcripts._parse_ts(_CLEARED) + 60), [])

    def test_a_transcript_last_written_at_another_time_is_not_the_one_cleared(self):
        self._file("old", self._bash(), written="2026-09-08T20:49:50Z")
        new = self._file("new", _clear())
        self.assertEqual(self._tasks(new), [])

    def test_of_two_sessions_cleared_in_the_same_second_the_process_picks(self):
        # A dispatcher clears several sessions at once; each new transcript names
        # the session its process started as, on its rows, as the old one did.
        self._file("ours", [{**r, "session_id": "root-a"} for r in self._bash()])
        self._file("theirs", [{**r, "session_id": "root-b"}
                              for r in self._bash("t9", "task9", "someone else's")])
        new = self._file("new", _clear(session_id="root-a"))
        self.assertEqual(self._tasks(new), [("running", "train.sh")])
        # With nothing to tell them apart, neither is read.
        unnamed = self._file("unnamed", _clear())
        self.assertEqual(self._tasks(unnamed), [])


class ClassifyTests(unittest.TestCase):
    """patrol.classify — background_tasks is supplied by app.py before the call."""

    def _classify(self, rows, tasks=(), **over):
        p = write_jsonl(rows, ensure_ascii=False)
        w = {"status": "idle", "idle_seconds": 900, "transcript_path": str(p),
             "background_tasks": list(tasks)}
        w.update(over)
        return patrol.classify(w)

    def _stuck(self, age, **over):
        return {"type": "agent", "description": "W6 facts: prompts", "command": "",
                "state": "undelivered", "ts": time.time() - age, **over}

    def test_an_undelivered_completion_needs_a_person(self):
        got = self._classify([_end_turn("等子代理")],
                             tasks=[self._stuck(15 * 60)])
        self.assertEqual(got["triage"], "stalled")
        self.assertEqual(got["triage_suggestion"], "去终端敲一下")
        self.assertIn("W6 facts: prompts", got["triage_reason"])

    def test_it_outranks_the_session_calling_itself_busy(self):
        # The reason this went unseen: a session holding an undelivered
        # notification keeps reporting `busy`, and the busy shortcut returned
        # "working" before anything looked at the queue.
        got = self._classify([_end_turn("等子代理")],
                             tasks=[self._stuck(15 * 60)],
                             status="busy", idle_seconds=10)
        self.assertEqual(got["triage"], "stalled")

    def test_a_handover_in_flight_is_not_a_stall(self):
        # Delivery normally takes milliseconds; a snapshot must not catch one
        # mid-flight and cry stall.
        got = self._classify([_end_turn("等子代理")],
                             tasks=[self._stuck(2)])
        self.assertEqual(got["triage"], "working")

    def test_work_still_running_is_working(self):
        got = self._classify([_end_turn("挂上了")], tasks=[
            {"type": "bash_bg", "description": "train.sh", "command": "",
             "state": "running", "ts": 0.0}])
        self.assertEqual(got["triage"], "working")
        self.assertIn("train.sh", got["triage_reason"])

    def test_nothing_in_flight_is_finished(self):
        got = self._classify([_end_turn("写完了,等你看")])
        self.assertEqual(got["triage"], "completed")
        self.assertEqual(got["triage_suggestion"], "建议 review")

    def test_prose_about_background_work_does_not_make_a_session_busy(self):
        # There is no keyword fallback any more: a session that merely mentions
        # 后台/monitor is judged by what it actually has in flight, which is
        # nothing.
        got = self._classify([_end_turn("后台那批 monitor 我已经全收掉了,没有在跑的东西")])
        self.assertEqual(got["triage"], "completed")

    def test_a_session_stopped_mid_tool_still_needs_a_person(self):
        got = self._classify([_launch("t1", "Bash", {"command": "pytest"})])
        self.assertEqual(got["triage"], "stalled")
        self.assertEqual(got["triage_suggestion"], "需要用户介入")

    def test_background_work_outranks_a_long_idle(self):
        # Idle past the closeable threshold with a subagent still out: the card
        # must not offer to close it.
        got = self._classify([_end_turn("等它回来")], idle_seconds=7200, tasks=[
            {"type": "agent", "description": "long scan", "command": "",
             "state": "running", "ts": 0.0}])
        self.assertEqual(got["triage"], "working")


class MountHungTriageTests(unittest.TestCase):
    """patrol.classify_mount_hung — the processes arrive longest-stuck first
    (sessions.mount_hung)."""

    SINCE = time.mktime((2026, 10, 29, 9, 1, 42, 0, 0, -1))

    def test_names_when_it_stopped_and_what_is_stuck(self):
        got = patrol.classify_mount_hung([(self.SINCE, "bash /shared/x/log_event.sh", "NFS")])
        self.assertEqual(got["triage"], "stalled")
        self.assertEqual(got["triage_reason"],
                         "NFS 挂住，09:01 起没动过。bash /shared/x/log_event.sh")
        self.assertEqual(got["triage_suggestion"], "主机的 NFS 挂载要 root 修")

    def test_counts_the_stuck_processes_and_names_the_first(self):
        got = patrol.classify_mount_hung([(self.SINCE, "bash log_event.sh", "NFS"),
                                          (self.SINCE + 600, "claude", "NFS")])
        self.assertEqual(got["triage_reason"],
                         "NFS 挂住（2 个进程），09:01 起没动过。bash log_event.sh")

    def test_a_fuse_hang_says_fuse_and_that_signals_will_not_free_it(self):
        got = patrol.classify_mount_hung([(self.SINCE, "claude", "FUSE")])
        self.assertEqual(got["triage_reason"], "FUSE 挂住，09:01 起没动过。claude")
        self.assertIn("abort", got["triage_suggestion"])
        self.assertIn("kill -9 没用", got["triage_suggestion"])


class AskedInWordsTests(unittest.TestCase):
    """A turn that ends on a question only the person can answer says the question on
    its card when the session marks it (patrol.ASK_MARK), and is still a finished turn:
    nothing that alarms (the red bar, a notification) fires for it."""

    def _classify(self, text):
        return patrol.classify({"status": "idle", "idle_seconds": 120,
                                "transcript_path": str(write_jsonl([_end_turn(text)]))})

    def test_a_marked_question_shows_on_a_finished_card(self):
        got = self._classify(f"改完了两处。\n\n{patrol.ASK_MARK}A 还是 B？\n\n理由见上。")
        self.assertEqual(got["triage"], "completed")
        self.assertEqual(got["triage_reason"], "在问：A 还是 B？")

    def test_the_mark_may_open_a_bullet_or_bold_line(self):
        for line in (f"- {patrol.ASK_MARK} 要不要合并？", f"**{patrol.ASK_MARK}** 要不要合并？"):
            with self.subTest(line):
                self.assertEqual(patrol.asked_in(line), "要不要合并？")

    def test_a_question_without_the_mark_is_a_finished_turn(self):
        self.assertEqual(self._classify("要不要合并？")["triage"], "completed")

    def test_the_mark_quoted_mid_line_asks_nothing(self):
        self.assertEqual(self._classify(f"卡片认 {patrol.ASK_MARK} 开头的行")["triage"], "completed")


def _reply(i, minute, tokens, stop="tool_use"):
    """Reply `i`, `minute` minutes into the session, as the two rows (thinking,
    then its last block) Claude Code writes for one API message."""
    ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(1_790_000_000 + minute * 60))
    msg = {"id": f"msg_{i}", "stop_reason": stop, "usage": {"output_tokens": tokens}}
    last = ({"type": "text", "text": "完成"} if stop == "end_turn"
            else {"type": "tool_use", "id": f"t{i}", "name": "Bash", "input": {}})
    return [{"type": "assistant", "timestamp": ts, "message": {**msg, "content": [{"type": "thinking"}]}},
            {"type": "assistant", "timestamp": ts, "message": {**msg, "content": [last]}}]


class ShorterRepliesTests(unittest.TestCase):
    """回复变短: a long session whose replies have shrunk since its first two hours."""

    def _reason(self, late_tokens, late_minute=200):
        rows = [r for i in range(30) for r in _reply(i, i * 4, 1000)]
        rows += [r for i in range(6) for r in _reply(100 + i, late_minute + i * 4, late_tokens,
                                                     "end_turn" if i == 5 else "tool_use")]
        p = write_jsonl(rows)
        return patrol.classify({"status": "idle", "idle_seconds": 600, "transcript_path": str(p),
                                "background_tasks": []})["triage_reason"]

    def test_replies_shrunk_below_the_share_are_named(self):
        self.assertIn("回复变短：近 30 分钟每条 300 tok，开头 2 小时 1000（30%）", self._reason(300))

    def test_replies_holding_their_length_say_nothing(self):
        self.assertNotIn("回复变短", self._reason(800))

    def test_a_session_under_three_hours_says_nothing(self):
        self.assertNotIn("回复变短", self._reason(300, late_minute=130))

    def test_one_reply_split_over_rows_counts_once(self):
        rows = [r for i in range(30) for r in _reply(i, i * 4, 1000)]
        rows += [r for i in range(6) for r in _reply(100 + i, 200 + i, 300)]
        self.assertEqual(transcripts.reply_lengths(write_jsonl(rows)), (1000, 300))
