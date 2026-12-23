"""Async background work (transcripts.extract_background_tasks) and the triage
call built on it (core.patrol).

The card's triage answers one question for someone scanning the board: does this
session need me? Two states are easy to confuse and expensive to mix up — a
session waiting on work that is still running (leave it alone) and one holding a
finished task's notification it never picked up (go type something). Both look
identical from the outside: quiet session, no output, status says busy.
"""
import functools
import json
import os
import time
import unittest

from core import patrol, transcripts
from tests.helpers import queue_op, scratch_dir, user_row, write_jsonl


def _launch(tid, name, inp):
    return {"type": "assistant", "timestamp": "2026-09-08T20:40:00Z",
            "message": {"stop_reason": "tool_use",
                        "content": [{"type": "tool_use", "id": tid,
                                     "name": name, "input": inp}]}}


def _end_turn(text):
    return {"type": "assistant", "timestamp": "2026-09-08T20:53:31Z",
            "message": {"stop_reason": "end_turn",
                        "content": [{"type": "text", "text": text}]}}


def _idle_compaction():
    """What Claude Code (2.1.337) writes after a turn when it compacts a session
    that sat idle: bookkeeping rows, the boundary, the summary as a user turn,
    the files and listings it attaches again, and a notice — about eighty rows."""
    book = [{"type": t} for t in ("last-prompt", "custom-title", "agent-name", "mode",
                                  "permission-mode", "session-owner", "atis-latch",
                                  "api-request-route", "data-flow-records")]
    ts = "2026-09-08T21:53:31Z"
    return [*book * 6,
            {"type": "system", "subtype": "compact_boundary", "timestamp": ts,
             "content": "Conversation compacted", "compactMetadata": {"trigger": "auto"}},
            {"type": "user", "timestamp": ts, "isCompactSummary": True,
             "message": {"content": "This session is being continued from a previous "
                                    "conversation that ran out of context."}},
            *[{"type": "attachment", "timestamp": ts, "attachment": {"type": "file"}}] * 12,
            {"type": "system", "subtype": "informational", "timestamp": ts,
             "content": "Compacted while idle, before the prompt cache expired"},
            *book]


def _notification(task_id, tool_use_id="", status="completed", summary="Agent finished"):
    tool = f"<tool-use-id>{tool_use_id}</tool-use-id>\n" if tool_use_id else ""
    return (f"<task-notification>\n<task-id>{task_id}</task-id>\n{tool}"
            f"<status>{status}</status>\n<summary>{summary}</summary>\n</task-notification>")


_queue = functools.partial(queue_op, ts="2026-09-08T21:00:33Z")
# The notification arriving as a user turn — the session took it.
_delivered = functools.partial(user_row, ts="2026-09-08T21:16:11Z")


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

    def test_a_task_the_session_stopped_itself_is_over(self):
        # TaskStop answers in its own tool_result, and no notice follows: read as
        # nothing, the card said "working" for good and hid what it was asking.
        answer = {"message": "Successfully stopped task: task1 (make)", "task_id": "task1",
                  "task_type": "local_bash", "command": "make"}
        stopped = {"type": "user", "timestamp": "2026-09-08T21:00:33Z", "toolUseResult": answer,
                   "message": {"content": [{"type": "tool_result", "tool_use_id": "t2",
                                            "content": json.dumps(answer)}]}}
        for name in ("Bash", "Monitor", "Agent"):
            with self.subTest(name=name):
                rows = [_launch("t1", name, _LAUNCH_INPUTS[name]), _answered("t1", name, "task1"),
                        _launch("t2", "TaskStop", {"task_id": "task1"}), stopped]
                self.assertEqual(self._tasks([*rows, _end_turn("停了")]), [])
                # A stopped agent does send one; it is not news.
                self.assertEqual(self._tasks([
                    *rows, _queue("enqueue", _notification("task1", "t1", status="killed"))]), [])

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
            _queue("dequeue", ts="2026-09-08T21:16:11Z"),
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
        new = self._file("new", [*_clear(), _queue("dequeue")])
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
        self.assertIn("去终端敲一下", got["triage_reason"])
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

    def test_prose_about_background_work_does_not_make_a_session_busy(self):
        # There is no keyword fallback any more: a session that merely mentions
        # 后台/monitor is judged by what it actually has in flight, which is
        # nothing.
        got = self._classify([_end_turn("后台那批 monitor 我已经全收掉了,没有在跑的东西")])
        self.assertEqual(got["triage"], "completed")

    def test_a_session_stopped_mid_tool_still_needs_a_person(self):
        got = self._classify([_launch("t1", "Bash", {"command": "pytest"})])
        self.assertEqual(got["triage"], "stalled")

    def test_an_idle_compaction_leaves_the_card_on_the_turn_before_it(self):
        # Read from a fixed tail of rows, the card lost the reply behind them:
        # no text, and an hour on "closeable" for a turn still waiting on the
        # person's answer.
        rows = [_end_turn(f"跑完了。\n\n{transcripts.ASK_MARK}A 还是 B？"), *_idle_compaction()]
        got = self._classify(rows, idle_seconds=7200)
        self.assertEqual((got["triage"], got["triage_reason"]), ("completed", "在问：A 还是 B？"))
        self.assertEqual(transcripts.current_task_hint(write_jsonl(rows, ensure_ascii=False)),
                         "跑完了。")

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
                         "NFS 挂住，09:01 起没动过，主机的 NFS 挂载要 root 修。bash /shared/x/log_event.sh")

    def test_counts_the_stuck_processes_and_names_the_first(self):
        got = patrol.classify_mount_hung([(self.SINCE, "bash log_event.sh", "NFS"),
                                          (self.SINCE + 600, "claude", "NFS")])
        self.assertEqual(got["triage_reason"],
                         "NFS 挂住（2 个进程），09:01 起没动过，主机的 NFS 挂载要 root 修。bash log_event.sh")

    def test_a_fuse_hang_says_fuse_and_that_signals_will_not_free_it(self):
        got = patrol.classify_mount_hung([(self.SINCE, "claude", "FUSE")])
        self.assertTrue(got["triage_reason"].startswith("FUSE 挂住，09:01 起没动过，"))
        self.assertIn("abort", got["triage_reason"])
        self.assertIn("kill -9 没用", got["triage_reason"])


class AskedInWordsTests(unittest.TestCase):
    """A turn that ends on a question only the person can answer says the question on
    its card when the session marks it (transcripts.ASK_MARK), and is still a finished turn:
    nothing that alarms (the red bar, a notification) fires for it."""

    def _classify(self, text):
        return patrol.classify({"status": "idle", "idle_seconds": 120,
                                "transcript_path": str(write_jsonl([_end_turn(text)]))})

    def test_a_marked_question_shows_on_a_finished_card(self):
        got = self._classify(f"改完了两处。\n\n{transcripts.ASK_MARK}A 还是 B？\n\n理由见上。")
        self.assertEqual(got["triage"], "completed")
        self.assertEqual(got["triage_reason"], "在问：A 还是 B？")

    def test_the_mark_may_open_a_bullet_or_bold_line(self):
        for line in (f"- {transcripts.ASK_MARK} 要不要合并？", f"**{transcripts.ASK_MARK}** 要不要合并？"):
            with self.subTest(line):
                self.assertEqual(transcripts.asked_in(line), "要不要合并？")

    def test_a_question_without_the_mark_is_a_finished_turn(self):
        self.assertEqual(self._classify("要不要合并？")["triage"], "completed")

    def test_the_mark_quoted_mid_line_asks_nothing(self):
        self.assertEqual(self._classify(f"卡片认 {transcripts.ASK_MARK} 开头的行")["triage"], "completed")
