"""Tests for the two new tmux routes and the tmux_available snapshot flag.

httpx/TestClient is not a project dependency, so we exercise the route handler
functions directly (FastAPI's decorator returns the original function) and the
Pydantic request models at the model level.
"""
import asyncio
import contextlib
import json
import os
import time
import types
import unittest
from unittest import mock

import fastapi
import pydantic

import app as appmod
from tests.helpers import assistant_row, codex_rollout, make_window, scratch_dir, user_row, write_jsonl

# Everything _enriched_snapshot reads besides the cards themselves, each at a
# value that adds nothing to a card: no hmz runs, no shells, no permission
# toasts, no pane text (banner, dialog, queue, /btw aside), nothing in the
# transcript, no peers. Stubbed whole so no test here runs `ps` or `tmux` or
# reads a transcript path it made up. patrol.classify stays real: the triage it
# gives the card is what StaleDialogOpenTests is about.
_NEUTRAL = {
    "hmz_window_dicts": (appmod.hmz, []),
    "shell_descendant_counts": (appmod.sessions, {}),
    "mount_hung": (appmod.sessions, {}),
    "pending_by_tty": (appmod.perms, {}),
    "available": (appmod.tmux, True),
    "passive_ttys": (appmod.tmux, set()),
    "codex_pane_model": (appmod.actions, ""),
    "pane_model": (appmod.actions, ""),
    "pane_dialog": (appmod.actions, None),
    "get_pane_queue": (appmod.actions, []),
    "get_pane_tip": (appmod.actions, None),
    "current_task_hint": (appmod.transcripts, None),
    "current_model": (appmod.transcripts, ""),
    "session_activity": (appmod.transcripts, {"skills_used": [], "skill_contents": {}, "memory_ops": []}),
    "extract_background_tasks": (appmod.transcripts, []),
    "session_loop": (appmod.transcripts, None),
    "pending": (appmod.promptqueue, []),
    "maybe_capture": (appmod.btwcapture, None),
    "latest": (appmod.btwlog, None),
    "enabled": (appmod.peers, False),
}


@contextlib.contextmanager
def _snapshot(windows=(), codex=(), **overrides):
    """Run _enriched_snapshot over `windows` (Claude cards, as sessions.snapshot
    lists them) and `codex` (live Codex cards), with every other input at its
    _NEUTRAL value unless named in `overrides` (attribute name → return value).
    Yields the mocks by attribute name, for tests that assert on the calls."""
    unknown = set(overrides) - set(_NEUTRAL)
    if unknown:
        raise TypeError(f"_snapshot: nothing named {sorted(unknown)} is stubbed")
    with contextlib.ExitStack() as stack:
        stubs = {
            "snapshot": stack.enter_context(mock.patch.object(
                appmod.sessions, "snapshot",
                side_effect=lambda: {"windows": list(windows), "counts": {}, "ts": 0})),
            "codex_window_dicts": stack.enter_context(mock.patch.object(
                appmod.codex, "codex_window_dicts", side_effect=lambda: list(codex))),
        }
        for name, (module, value) in _NEUTRAL.items():
            stubs[name] = stack.enter_context(mock.patch.object(
                module, name, return_value=overrides.get(name, value)))
        yield types.SimpleNamespace(**stubs)


class RequestModelTests(unittest.TestCase):
    def test_create_body_requires_cwd(self):
        with self.assertRaises(pydantic.ValidationError):
            appmod.CreateBody()

    def test_prompt_body_requires_text(self):
        with self.assertRaises(pydantic.ValidationError):
            appmod.PromptBody()


class CreateRouteTests(unittest.TestCase):
    """Dispatch only. The route guards on the machine-local cwd filter first, so
    these say the cwd is visible rather than inheriting whether this machine's
    `CLAUDE_FLEET_CWD_INCLUDE` happens to cover /tmp — it doesn't, which is what
    used to fail them here and pass them on a box with no filter set. The guard
    itself is `test_hidden_cwd_is_refused` below."""

    def setUp(self):
        p = mock.patch.object(appmod.sessions, "_cwd_visible", return_value=True)
        p.start()
        self.addCleanup(p.stop)

    def test_dispatches_to_create_session(self):
        for body, platform, args in (({}, "claude", []), ({"platform": "codex"}, "codex", []),
                                     ({"args": ["--autocompact", "180000"]}, "claude", ["--autocompact", "180000"])):
            with self.subTest(platform=platform, args=args), \
                 mock.patch.object(appmod.actions, "create_session", return_value={"ok": True, "pane_id": "%1"}) as m:
                r = appmod.api_window_create(appmod.CreateBody(cwd="/tmp", **body))
            m.assert_called_once_with("/tmp", platform, args)
            self.assertTrue(r["ok"])

    def test_spawn_dirs_keeps_only_existing_dirs(self):
        r = appmod.api_spawn_dirs(appmod.SpawnDirsBody(paths=["/tmp", "/no/such/dir", __file__]))
        self.assertEqual(r, {"ok": True, "paths": ["/tmp"]})

    def test_spawn_dirs_drops_hidden_dirs(self):
        # The spawn itself would be refused (test_hidden_cwd_is_refused), so the
        # picker must not offer it either.
        with mock.patch.object(appmod.sessions, "_cwd_visible", return_value=False):
            r = appmod.api_spawn_dirs(appmod.SpawnDirsBody(paths=["/tmp"]))
        self.assertEqual(r["paths"], [])

    def test_spawn_dirs_asks_the_peer_it_would_spawn_on(self):
        with mock.patch.dict(appmod.peers._peers, {"63": "http://x"}, clear=True), \
             mock.patch.object(appmod.peers, "_request",
                               return_value=(200, {"ok": True, "paths": []})) as m:
            appmod.api_spawn_dirs(appmod.SpawnDirsBody(paths=["/tmp"], host="63"))
        self.assertEqual(m.call_args[0][:3], ("http://x/api/spawn-dirs", "POST", {"paths": ["/tmp"]}))


class CreateRouteVisibilityTests(unittest.TestCase):
    def test_hidden_cwd_is_refused(self):
        # Spawning into a dir the board filters out would create a card that the
        # dashboard then refuses to show.
        with mock.patch.object(appmod.sessions, "_cwd_visible", return_value=False), \
             mock.patch.object(appmod.actions, "create_session") as m:
            with self.assertRaises(fastapi.HTTPException) as cm:
                appmod.api_window_create(appmod.CreateBody(cwd="/tmp"))
        self.assertEqual(cm.exception.status_code, 403)
        m.assert_not_called()


class HistoryTimelineVisibilityTests(unittest.TestCase):
    """The archive timeline obeys the cwd allowlist on the transcript's own cwd:
    projects/-shared-ws-proj-evil reads, by its slug, as inside /shared/ws/proj."""

    def setUp(self):
        self.root = scratch_dir()
        write_jsonl([user_row("secret plans", "2026-09-08T20:40:00Z", cwd="/shared/ws/proj-evil")],
                    self.root / "-shared-ws-proj-evil" / "sid1.jsonl")
        env = mock.patch.dict("os.environ", {"CLAUDE_FLEET_CWD_INCLUDE": "/shared/ws/proj",
                                             "CLAUDE_FLEET_CWD_EXCLUDE": ""})
        env.start()
        appmod.sessions._reload_cwd_filters()
        self.addCleanup(lambda: (env.stop(), appmod.sessions._reload_cwd_filters()))
        p = mock.patch.object(appmod.sessions, "PROJECTS_DIR", self.root)
        p.start()
        self.addCleanup(p.stop)

    def test_a_sibling_outside_the_allowlist_is_not_served(self):
        with self.assertRaises(fastapi.HTTPException) as cm:
            appmod.api_history_timeline("sid1")
        self.assertEqual(cm.exception.status_code, 404)


class HistoryTimelineContextTests(unittest.TestCase):
    """The archive timeline says how full the session's context was at its last
    reply, out of the window this host's Claude settings compact against."""

    def setUp(self):
        _allow_only(self, "/shared/ws/proj")
        reply = assistant_row("ok", "2026-09-08T20:41:00Z")
        reply["message"]["usage"] = {"input_tokens": 2, "cache_read_input_tokens": 150_000}
        write_jsonl([user_row("go", "2026-09-08T20:40:00Z", cwd="/shared/ws/proj"), reply],
                    appmod.sessions.PROJECTS_DIR / "-shared-ws-proj" / "sid1.jsonl")
        self.home = scratch_dir()
        p = mock.patch.object(appmod.sessions, "CLAUDE_HOME", self.home)
        p.start()
        self.addCleanup(p.stop)

    def test_out_of_the_configured_window(self):
        (self.home / "settings.json").write_text(json.dumps({"autoCompactWindow": 300_000}))
        self.assertEqual(appmod.api_history_timeline("sid1")["context"],
                         {"used": 150_002, "window": 300_000})

    def test_without_a_configured_window(self):
        self.assertEqual(appmod.api_history_timeline("sid1")["context"],
                         {"used": 150_002, "window": None})


def _allow_only(test, include):
    """Run `test` under CLAUDE_FLEET_CWD_INCLUDE=`include` and no exclude list,
    with an empty ~/.claude/projects, so the archive timeline reaches past it."""
    env = mock.patch.dict("os.environ", {"CLAUDE_FLEET_CWD_INCLUDE": include,
                                         "CLAUDE_FLEET_CWD_EXCLUDE": ""})
    env.start()
    appmod.sessions._reload_cwd_filters()
    test.addCleanup(lambda: (env.stop(), appmod.sessions._reload_cwd_filters()))
    p = mock.patch.object(appmod.sessions, "PROJECTS_DIR", scratch_dir())
    p.start()
    test.addCleanup(p.stop)


def _timeline_404(test, session_id):
    with test.assertRaises(fastapi.HTTPException) as cm:
        appmod.api_history_timeline(session_id)
    test.assertEqual(cm.exception.status_code, 404)


class CodexHistoryTimelineTests(unittest.TestCase):
    """The archive timeline serves a Codex rollout by its whole id only, and
    only while the cwd it records passes the filter."""

    IN = "019a0001-0000-7000-8000-00000000aaaa"
    EVIL = "019a0002-0000-7000-8000-00000000bbbb"

    def setUp(self):
        _allow_only(self, "/shared/ws/proj")
        self.root = scratch_dir()
        p = mock.patch.object(appmod.codex, "CODEX_SESSIONS_DIR", self.root)
        p.start()
        self.addCleanup(p.stop)
        self.inside = codex_rollout(self.root, self.IN, "/shared/ws/proj/x",
                                    [self._prompt("first page")])
        self.evil = codex_rollout(self.root, self.EVIL, "/shared/ws/proj-evil",
                                  [self._prompt("secret plans")])

    @staticmethod
    def _prompt(text):
        return {"timestamp": "2026-10-05T08:00:01Z", "type": "event_msg",
                "payload": {"type": "user_message", "message": text}}

    def _prompts(self, session_id):
        r = appmod.api_history_timeline(session_id)
        self.assertEqual(r["platform"], "codex")
        return [e["text"] for e in r["events"] if e["kind"] == "user_text"]

    def test_a_rollout_outside_the_allowlist_is_not_served(self):
        _timeline_404(self, self.EVIL)
        _timeline_404(self, self.evil.stem)

    def test_an_id_is_matched_whole(self):
        # Any piece of a rollout's name used to find one: here, the hidden one.
        for piece in ("2026", "019a", "rollout", self.EVIL[:8]):
            _timeline_404(self, piece)

    def test_found_by_its_session_id_or_its_file_stem(self):
        # A history row names the id, a search hit the stem.
        self.assertEqual(self._prompts(self.IN), ["first page"])
        self.assertEqual(self._prompts(self.inside.stem), ["first page"])

    def test_archive_includes_activity_and_native_goal_for_the_thread(self):
        with self.inside.open("a") as f:
            f.write(json.dumps({"type": "response_item", "payload": {
                "type": "custom_tool_call", "name": "exec", "input":
                'text(await tools.exec_command({cmd: "cat /home/u/.codex/skills/review/SKILL.md '
                '/home/u/.codex/memories/MEMORY.md"}));',
            }}) + "\n")
        goal = {"text": "Finish the review", "ts": "2026-10-05T08:00:01Z", "source": "codex"}
        for key in (self.IN, self.inside.stem):
            with mock.patch.object(appmod.codex, "session_goal", return_value=goal) as read_goal:
                result = appmod.api_history_timeline(key)
            read_goal.assert_called_once_with(self.IN)
            self.assertEqual(result["goal"], goal)
            self.assertEqual(result["skills_used"], ["review"])
            self.assertEqual(result["memory_ops"], [{"name": "MEMORY", "operation": "read"}])

    def test_served_on_a_host_with_no_claude_projects(self):
        # A host that runs only Codex has no ~/.claude/projects to look in first.
        with mock.patch.object(appmod.sessions, "PROJECTS_DIR", self.root / "no-such-dir"):
            self.assertEqual(self._prompts(self.IN), ["first page"])

    def test_a_paginated_thread_opens_on_its_newest_page(self):
        page = codex_rollout(self.root, self.IN, "/shared/ws/proj/x",
                             [self._prompt("second page")],
                             page="019a0009-0000-7000-8000-00000000cccc",
                             time="2026-10-06T09-00-00")
        os.utime(self.inside, (1000, 1000))
        os.utime(page, (2000, 2000))
        self.assertEqual(self._prompts(self.IN), ["second page"])
        self.assertEqual(self._prompts(self.inside.stem), ["first page"])


class OpenCodeHistoryTimelineTests(unittest.TestCase):
    """The archive timeline serves an OpenCode session only while the directory
    it records passes the filter."""

    def setUp(self):
        import sqlite3
        _allow_only(self, "/shared/ws/proj")
        db = scratch_dir() / "opencode.db"
        conn = sqlite3.connect(db)
        conn.executescript("""
            CREATE TABLE session (id TEXT, title TEXT, directory TEXT,
                                  time_created INTEGER, time_updated INTEGER);
            CREATE TABLE message (id TEXT, session_id TEXT, data TEXT, time_created INTEGER);
            CREATE TABLE part (id TEXT, message_id TEXT, session_id TEXT, data TEXT,
                               time_created INTEGER);
        """)
        for sid, directory in (("ses_in", "/shared/ws/proj/x"),
                               ("ses_evil", "/shared/ws/proj-evil")):
            conn.execute("INSERT INTO session VALUES (?, '', ?, 1, 1)", (sid, directory))
            conn.execute("INSERT INTO message VALUES (?, ?, ?, 1)",
                         (f"m_{sid}", sid, '{"role": "user"}'))
            conn.execute("INSERT INTO part VALUES (?, ?, ?, ?, 1)",
                         (f"p_{sid}", f"m_{sid}", sid, '{"type": "text", "text": "the plans"}'))
        conn.commit()
        conn.close()
        p = mock.patch("core.opencode.OPENCODE_DB", db)
        p.start()
        self.addCleanup(p.stop)

    def test_a_session_outside_the_allowlist_is_not_served(self):
        _timeline_404(self, "ses_evil")

    def test_a_session_inside_it_is(self):
        r = appmod.api_history_timeline("ses_in")
        self.assertEqual([e["text"] for e in r["events"]], ["the plans"])


def _request(**headers):
    return types.SimpleNamespace(headers=headers)


class PromptRouteTests(unittest.TestCase):
    def test_tracking_records_the_text_that_reaches_the_terminal(self):
        w = make_window(session_id="s-controls")
        with mock.patch.object(appmod.sessions, "find_window", return_value=w), \
             mock.patch.object(appmod.actions, "send_prompt", return_value={"ok": True}) as send, \
             mock.patch.object(appmod.promptqueue, "record_sent") as queue, \
             mock.patch.object(appmod.sentlog, "record") as log:
            r = appmod.api_window_prompt(4321, appmod.PromptBody(text="1. \x04乙\r\n2. 乙"), _request())
        self.assertTrue(r["ok"])
        send.assert_called_once_with(w, "1. 乙 2. 乙")
        self.assertEqual(queue.call_args.args, (4321, "1. 乙 2. 乙"))
        self.assertEqual(log.call_args.args, (w.session_id, "1. 乙 2. 乙", "web"))

    def test_a_timer_says_how_often_it_sends(self):
        w = make_window(session_id="s-timer")
        with mock.patch.object(appmod.sessions, "find_window", return_value=w), \
             mock.patch.object(appmod.actions, "send_prompt", return_value={"ok": True}), \
             mock.patch.object(appmod.sentlog, "record") as log:
            appmod.api_window_prompt(4321, appmod.PromptBody(text="todo dispatch", by="todo-wake",
                                                             every=1800), _request())
        self.assertEqual(log.call_args.kwargs["every"], 1800)

    def test_dispatches_to_send_prompt(self):
        # The route now guards on a visible window before sending.
        w = make_window(session_id="s-dispatch")
        with mock.patch.object(appmod.sessions, "find_window", return_value=w), \
             mock.patch.object(appmod.actions, "send_prompt", return_value={"ok": True}) as m:
            r = appmod.api_window_prompt(4321, appmod.PromptBody(text="hi there"), _request())
        m.assert_called_once_with(w, "hi there")
        self.assertTrue(r["ok"])

    def test_prompt_blocked_for_hidden_window(self):
        with mock.patch.object(appmod.sessions, "find_window", return_value=None), \
             mock.patch.object(appmod.actions, "send_prompt") as m:
            with self.assertRaises(fastapi.HTTPException):
                appmod.api_window_prompt(4321, appmod.PromptBody(text="hi there"), _request())
        m.assert_not_called()


class SenderTests(unittest.TestCase):
    """Each line the board types into a session says on the timeline who sent it."""

    def _send(self, w, body, request):
        with mock.patch.object(appmod.sessions, "find_window", return_value=w), \
             mock.patch.object(appmod.actions, "send_prompt", return_value={"ok": True}):
            appmod.api_window_prompt(4321, body, request)

    def _timeline(self, w):
        with mock.patch.object(appmod.sessions, "find_window", return_value=w), \
             mock.patch.object(appmod.actions, "get_pane_menu", return_value=None):
            return [(e["text"], e.get("extra", {}).get("by"))
                    for e in appmod.api_timeline("4321")["events"] if e["kind"] == "user_text"]

    def test_the_page_a_script_and_the_terminal_are_told_apart(self):
        w = make_window(session_id="s-senders")
        t0 = time.time()
        self._send(w, appmod.PromptBody(text="from the page"), _request())
        self._send(w, appmod.PromptBody(text="from a script"), _request(authorization="Bearer x"))
        self._send(w, appmod.PromptBody(text="from the dispatcher", by="dispatcher"),
                   _request(authorization="Bearer x"))
        stamp = lambda dt: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t0 + dt))
        w.transcript_path = str(write_jsonl([
            user_row("from the page", ts=stamp(1)), user_row("from a script", ts=stamp(2)),
            user_row("from the dispatcher", ts=stamp(3)), user_row("at the terminal", ts=stamp(4))]))
        self.assertEqual(self._timeline(w), [
            ("from the page", "web"), ("from a script", "api"),
            ("from the dispatcher", "dispatcher"), ("at the terminal", None)])

    def test_a_line_typed_before_the_send_is_not_the_sent_one(self):
        w = make_window(session_id="s-earlier")
        t0 = time.time()
        stamp = lambda dt: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t0 + dt))
        self._send(w, appmod.PromptBody(text="again"), _request())
        w.transcript_path = str(write_jsonl([user_row("again", ts=stamp(-60)),
                                             user_row("again", ts=stamp(1))]))
        self.assertEqual(self._timeline(w), [("again", None), ("again", "web")])

    def test_a_peer_is_told_who_sent_it_not_the_board_that_passed_it_on(self):
        with mock.patch.object(appmod.peers, "is_peer", return_value=True), \
             mock.patch.object(appmod.peers, "forward_card", return_value={"ok": True}) as fwd:
            appmod.api_window_prompt("hostb:4321", appmod.PromptBody(text="hi"), _request())
        self.assertEqual(fwd.call_args.args[-1], {"text": "hi", "by": "web", "every": 0})


class BtwDismissRouteTests(unittest.TestCase):
    def test_dispatches_to_btwlog_dismiss(self):
        w = mock.Mock(session_id="sess1")
        with mock.patch.object(appmod.sessions, "find_window", return_value=w), \
             mock.patch.object(appmod.btwlog, "dismiss", return_value=True) as m:
            r = appmod.api_btw_dismiss(4321, appmod.BtwDismissBody(id=7))
        m.assert_called_once_with("sess1", 7)
        self.assertTrue(r["ok"])

    def test_error_without_session_id(self):
        w = mock.Mock(session_id=None)
        with mock.patch.object(appmod.sessions, "find_window", return_value=w), \
             mock.patch.object(appmod.btwlog, "dismiss") as m:
            r = appmod.api_btw_dismiss(4321, appmod.BtwDismissBody(id=7))
        m.assert_not_called()
        self.assertFalse(r["ok"])

    def test_blocked_for_hidden_window(self):
        with mock.patch.object(appmod.sessions, "find_window", return_value=None), \
             mock.patch.object(appmod.btwlog, "dismiss") as m:
            with self.assertRaises(fastapi.HTTPException):
                appmod.api_btw_dismiss(4321, appmod.BtwDismissBody(id=7))
        m.assert_not_called()


class SnapshotFlagTests(unittest.TestCase):
    def test_tmux_available_is_reported_with_zero_windows(self):
        for available in (True, False):
            with self.subTest(available=available), _snapshot(available=available):
                self.assertIs(appmod._enriched_snapshot()["tmux_available"], available)


class CardModelTests(unittest.TestCase):
    """The card carries the model the session is actually running on — without it,
    a switch driven from the board changes nothing visible."""

    def setUp(self):
        appmod._banner_models.clear()

    @staticmethod
    def _win(**over):
        # A live, visible session with a transcript; each test changes what it is about.
        return {"pid": 1, "status": "idle", "hidden": False, "alive": True,
                "tty": "pts/1", "transcript_path": "/t.jsonl", "cwd": "/x",
                "name": "s", "updated_at": 0, **over}

    def _run(self, win, model="claude-fable-5", banner=""):
        with _snapshot([win], current_model=model, pane_model=banner):
            return appmod._enriched_snapshot()["windows"][0]

    def test_card_reports_the_running_model(self):
        w = self._run(self._win())
        self.assertEqual(w["model"], "claude-fable-5")
        self.assertEqual(w["model_label"], "Fable 5")

    def test_no_transcript_means_no_model(self):
        w = self._run(self._win(transcript_path=None))
        self.assertEqual(w["model"], "")
        self.assertEqual(w["model_label"], "")

    def test_transcript_wins_over_the_banner(self):
        # The banner says what the session was on when it last started or was
        # cleared; the transcript says what actually answered since. When both
        # speak, the transcript is the one that can't be stale.
        w = self._run(self._win(), banner="Opus 5")
        self.assertEqual(w["model_label"], "Fable 5")
        self.assertEqual(w["model_source"], "transcript")

    def test_cleared_session_falls_back_to_its_banner(self):
        # /clear starts a fresh transcript: no assistant row, hence no model —
        # which is exactly when the card used to go blank.
        w = self._run(self._win(), model="", banner="Opus 5")
        self.assertEqual(w["model_label"], "Opus 5")
        self.assertEqual(w["model_source"], "banner")
        # No id is invented for it — the raw field stays empty.
        self.assertEqual(w["model"], "")

    def test_background_work_is_read_from_the_process_start(self):
        # So a card whose session was cleared still lists the work launched
        # before the /clear (transcripts.extract_background_tasks).
        with _snapshot([self._win(started_at=1_790_000_000_500)]) as m:
            appmod._enriched_snapshot()
        m.extract_background_tasks.assert_called_once_with("/t.jsonl", 1_790_000_000.5)

    def test_unreadable_banner_leaves_the_readout_blank(self):
        w = self._run(self._win(), model="", banner="")
        self.assertEqual(w["model_label"], "")
        self.assertEqual(w["model_source"], "")

    def test_banner_is_scraped_once_per_session_not_once_per_poll(self):
        # A banner is printed at startup and at /clear and never rewritten, so
        # one read answers for the whole session id — the poll runs every 2s and
        # must not spend a capture-pane on each card each time. Proven by the
        # cached answer surviving a pane that has since started saying something
        # else, which cannot happen for real within one session id.
        win = self._win(session_id="abc")
        self.assertEqual(self._run(win, model="", banner="Opus 5")["model_label"],
                         "Opus 5")
        self.assertEqual(self._run(win, model="", banner="Fable 5.1")["model_label"],
                         "Opus 5")

    def test_a_clear_re_reads_the_banner(self):
        # The new session id is the signal that the banner has been reprinted —
        # and that the model may have changed with it.
        first = self._run(self._win(session_id="abc"), model="", banner="Opus 5")
        second = self._run(self._win(session_id="def"), model="", banner="Fable 5.1")
        self.assertEqual(first["model_label"], "Opus 5")
        self.assertEqual(second["model_label"], "Fable 5.1")

    def test_dead_window_is_not_scraped(self):
        with _snapshot([self._win(alive=False, tty=None, transcript_path=None)]) as stubs:
            w = appmod._enriched_snapshot()["windows"][0]
        stubs.pane_model.assert_not_called()
        self.assertEqual(w["model_label"], "")

    def test_hidden_agent_does_not_borrow_its_parents_banner(self):
        # A `.slock` sub-session shares the parent's tty, so the banner in that
        # pane names the parent's model — and sub-agents routinely run on
        # another one.
        with _snapshot([self._win(status="unknown", hidden=True,
                                  cwd="/x/.slock/a")]) as stubs:
            w = appmod._enriched_snapshot()["windows"][0]
        stubs.pane_model.assert_not_called()
        self.assertEqual(w["model_label"], "")

    def test_cache_does_not_outlive_the_session(self):
        # A session that leaves the board takes its cached banner with it, so
        # the cache tracks the board rather than growing an entry per session
        # for the life of the process. Proven by the same pid and session id
        # coming back to a fresh read — which, while cached, it would not get
        # (test_banner_is_scraped_once_per_session_not_once_per_poll).
        win = self._win(session_id="abc")
        self.assertEqual(self._run(win, model="", banner="Opus 5")["model_label"],
                         "Opus 5")
        with _snapshot():
            appmod._enriched_snapshot()  # the session is gone from this poll
        self.assertEqual(self._run(win, model="", banner="Fable 5.1")["model_label"],
                         "Fable 5.1")


class HiddenAgentQueueTests(unittest.TestCase):
    """`.slock` agent sub-sessions never write a `status` field (it normalizes to
    "unknown"), yet their pid+tty still back the queue. The Queued list must
    render for them, not only for windows that report `status == "busy"`."""

    def _run(self, win):
        with _snapshot([win], pending=["/btw"]):
            return appmod._enriched_snapshot()

    def test_queue_renders_for_hidden_agent_without_busy_status(self):
        win = {"pid": 4163977, "status": "unknown", "hidden": True, "alive": True,
               "tty": "pts/14", "transcript_path": None, "name": "agent", "cwd": "/x",
               "updated_at": 0}
        out = self._run(win)
        self.assertEqual(out["windows"][0]["queued"],
                         [{"text": "/btw", "source": "dashboard"}])

    def test_dead_hidden_agent_has_no_queue(self):
        win = {"pid": 4163977, "status": "unknown", "hidden": True, "alive": False,
               "tty": None, "transcript_path": None, "name": "agent", "cwd": "/x",
               "updated_at": 0}
        out = self._run(win)
        self.assertEqual(out["windows"][0]["queued"], [])


class DiffSignatureTests(unittest.TestCase):
    """The SSE watcher only broadcasts when `diff_signature` changes, and the
    page only redraws what it is sent. So any change to what the board shows
    must change the signature — a field nobody thought to list included — and a
    value that only moves with the clock must not, or a quiet board is re-sent
    on every 2s tick."""

    def _win(self, queued=(), **over):
        # `key` is the card's address (host-qualified pid); pids only identify a
        # card within one host.
        w = {"pid": 100, "key": "100", "status": "busy", "waiting_for": None,
             "updated_at": 5, "idle_seconds": 40, "queued": list(queued),
             "triage": "working", "triage_reason": "正在工作", "triage_suggestion": "",
             "permission_msg": None, "current_task": None, "background_tasks": []}
        w.update(over)
        return w

    def _sig(self, *windows, **snap):
        return appmod.State().diff_signature(
            {"windows": list(windows), "counts": {}, "ts": 0, **snap})

    def test_queue_change_alone_changes_signature(self):
        # The session stays busy, its updated_at unmoved, while it works through
        # the queue: consuming a prompt must still re-broadcast.
        self.assertNotEqual(
            self._sig(self._win([{"text": "/btw", "source": "dashboard"}])),
            self._sig(self._win([])),
            "consuming a queued prompt must change the broadcast signature")

    def test_btw_change_alone_changes_signature(self):
        # Archiving or dismissing an aside on an otherwise idle session must
        # still broadcast, or the card keeps showing a stale (or dismissed) aside.
        self.assertNotEqual(
            self._sig(self._win(btw={"id": 1, "ts": 0, "question": "q", "answer": "a"})),
            self._sig(self._win(btw=None)),
            "dismissing the card's aside must change the broadcast signature")

    def test_triage_change_alone_changes_signature(self):
        # A busy session that goes quiet keeps status "busy" and its updated_at;
        # only patrol's verdict moves (QuietBoardTests has the header counts).
        self.assertNotEqual(
            self._sig(self._win()),
            self._sig(self._win(triage="completed", triage_reason="已完成，空闲 {idle}。",
                                triage_suggestion="建议 review")),
            "a card turning completed must change the broadcast signature")

    def test_permission_msg_change_alone_changes_signature(self):
        # The pending bar names what the session wants; a new request on a card
        # that was already waiting changes nothing else.
        self.assertNotEqual(
            self._sig(self._win(permission_msg="Claude needs your permission to use Bash")),
            self._sig(self._win(permission_msg="Claude needs your permission to use Write")),
            "a new permission message must change the broadcast signature")

    def test_any_field_changes_signature(self):
        # By construction, not by list: a field added after this test was
        # written counts as soon as it changes.
        for field, before, after in (
                ("current_task", "running tests", "writing the fix"),
                ("background_tasks", [], [{"type": "monitor", "state": "running"}]),
                ("spend_label", "$0.07 · {elapsed}", "$0.08 · {elapsed}"),
                ("a_field_added_later", 1, 2)):
            with self.subTest(field=field):
                self.assertNotEqual(self._sig(self._win(**{field: before})),
                                    self._sig(self._win(**{field: after})))
        with self.subTest(field="counts"):
            self.assertNotEqual(self._sig(self._win(), counts={"busy": 1, "idle": 0}),
                                self._sig(self._win(), counts={"busy": 0, "idle": 1}))
        with self.subTest(field="peers[].online"):
            peer = {"host": "b", "online": True, "error": None}
            self.assertNotEqual(self._sig(self._win(), peers=[peer]),
                                self._sig(self._win(), peers=[{**peer, "online": False}]))

    def test_ticking_values_alone_do_not_change_signature(self):
        # The page advances these on its own clock between snapshots; resending
        # the board for them would mean every tick.
        peer = {"host": "b", "online": True, "error": None}
        self.assertEqual(
            self._sig(self._win(idle_seconds=40, elapsed_s=125.0), ts=1000, peers=[peer]),
            self._sig(self._win(idle_seconds=41, elapsed_s=127.0), ts=3000, peers=[peer]))


class QuietBoardTests(unittest.TestCase):
    """The same through _enriched_snapshot and the real patrol: what time alone
    decides is broadcast, and time alone otherwise is not. Each snapshot is a
    tick of the watcher, the card's idle_seconds what sessions.snapshot would
    have measured by then."""

    def setUp(self):
        done = {"type": "assistant", "timestamp": "2026-08-10T21:26:21Z",
                "message": {"role": "assistant", "stop_reason": "end_turn",
                            "content": [{"type": "text", "text": "Done."}]}}
        stuck = {"type": "assistant", "timestamp": "2026-08-10T21:26:21Z",
                 "message": {"role": "assistant", "stop_reason": "tool_use",
                             "content": [{"type": "tool_use", "name": "Bash", "input": {}}]}}
        self.done, self.stuck = write_jsonl([done]), write_jsonl([stuck])

    def _card(self, pid, transcript, idle, status="idle"):
        return {"pid": pid, "status": status, "waiting_for": None, "hidden": False,
                "alive": True, "tty": f"/dev/pts/{pid}", "transcript_path": str(transcript),
                "name": f"w{pid}", "cwd": "/x", "session_id": "", "updated_at": 1_000,
                "idle_seconds": idle}

    def _tick(self, *cards):
        with _snapshot(cards):
            return appmod._enriched_snapshot()

    def test_a_busy_session_going_quiet_is_broadcast(self):
        # Five minutes after its last write a busy session counts as done:
        # status, updated_at and everything else on the card stay as they were.
        before = self._tick(self._card(1, self.done, 290, status="busy"))
        after = self._tick(self._card(1, self.done, 302, status="busy"))
        self.assertEqual((before["windows"][0]["triage"], after["windows"][0]["triage"]),
                         ("working", "completed"))
        self.assertEqual((before["counts"]["busy"], after["counts"]["busy"]), (1, 0))
        st = appmod.State()
        self.assertNotEqual(st.diff_signature(before), st.diff_signature(after),
                            "working → completed must be broadcast")

    def test_quiet_cards_are_not_rebroadcast_as_their_idle_time_grows(self):
        # A completed and a stalled card over half an hour, a minute rolling over
        # on the way: nothing to send, so the page must have nothing stale — the
        # words stay put and the time is a number it advances itself.
        ticks = [self._tick(self._card(1, self.done, 600 + dt), self._card(2, self.stuck, 600 + dt))
                 for dt in (0, 2, 61, 1800)]
        st = appmod.State()
        self.assertEqual(len({st.diff_signature(t) for t in ticks}), 1)
        for i in range(2):
            with self.subTest(card=i):
                self.assertEqual(len({t["windows"][i]["triage_reason"] for t in ticks}), 1)
                self.assertIn(appmod.patrol.IDLE, ticks[0]["windows"][i]["triage_reason"])
                self.assertEqual([t["windows"][i]["idle_seconds"] for t in ticks],
                                 [600, 602, 661, 2400])

    def test_a_quiet_card_turning_closeable_is_broadcast(self):
        before = self._tick(self._card(1, self.done, 3599))
        after = self._tick(self._card(1, self.done, 3601))
        self.assertEqual((before["windows"][0]["triage"], after["windows"][0]["triage"]),
                         ("completed", "closeable"))
        st = appmod.State()
        self.assertNotEqual(st.diff_signature(before), st.diff_signature(after))

    def test_passive_helpers_are_absent_but_regular_idle_and_busy_cards_remain(self):
        for platform in ("claude", "codex", "hmz"):
            for status, triage in (("idle", "completed"), ("busy", "working"),
                                   ("waiting", "waiting_perm")):
                with self.subTest(platform=platform, status=status):
                    idle = self._card(1, self.done, 600)
                    busy = self._card(2, self.done, 0, status="busy")
                    helper = {**self._card(3, self.done, 600, status=status),
                              "platform": platform, "triage": triage}
                    original = dict(helper)
                    with _snapshot(
                        [idle, busy] + ([helper] if platform == "claude" else []),
                        codex=[helper] if platform == "codex" else [],
                        hmz_window_dicts=[helper] if platform == "hmz" else [],
                        passive_ttys={helper["tty"]},
                    ) as stubs:
                        snap = appmod._enriched_snapshot()
                    self.assertEqual({w["pid"] for w in snap["windows"]}, {1, 2})
                    self.assertEqual(snap["counts"],
                                     {"total": 2, "busy": 1, "waiting": 0, "idle": 1})
                    self.assertEqual(helper, original)
                    stubs.shell_descendant_counts.assert_called_once_with([1, 2])
                    stubs.codex_pane_model.assert_not_called()

    def test_removing_passive_marker_restores_the_card_on_the_next_snapshot(self):
        helper = {**self._card(3, self.done, 600),
                  "platform": "codex", "triage": "completed"}
        with _snapshot(codex=[helper], passive_ttys={helper["tty"]}):
            hidden = appmod._enriched_snapshot()
        with _snapshot(codex=[helper]):
            restored = appmod._enriched_snapshot()
        self.assertEqual(hidden["windows"], [])
        self.assertEqual([w["pid"] for w in restored["windows"]], [3])
        self.assertEqual(restored["counts"]["total"], 1)
        st = appmod.State()
        self.assertNotEqual(st.diff_signature(hidden), st.diff_signature(restored))

    def test_local_passive_marker_does_not_hide_a_peer_with_the_same_tty(self):
        local = self._card(3, self.done, 600)
        peer = {**local, "host": "other", "key": "other:3", "triage": "completed"}
        with _snapshot([local], passive_ttys={local["tty"]}, enabled=True), \
             mock.patch.object(appmod.peers, "remote_windows", return_value=[peer]), \
             mock.patch.object(appmod.peers, "status", return_value=[]):
            snap = appmod._enriched_snapshot()
        self.assertEqual([w["key"] for w in snap["windows"]], ["other:3"])
        self.assertEqual(snap["counts"]["total"], 1)


class MountHungCardTests(unittest.TestCase):
    """A card whose process tree is asleep on a hung network mount reads stalled,
    whatever its own transcript or rollout says, on every platform."""

    def test_the_hang_outranks_the_card_s_own_triage(self):
        busy = write_jsonl([{"type": "assistant", "timestamp": "2026-10-29T16:00:00Z",
                             "message": {"role": "assistant", "stop_reason": "tool_use",
                                         "content": [{"type": "tool_use", "name": "Bash", "input": {}}]}}])
        claude = {"pid": 1, "status": "busy", "waiting_for": None, "hidden": False,
                  "alive": True, "tty": "/dev/pts/1", "transcript_path": str(busy),
                  "name": "w1", "cwd": "/x", "session_id": "", "updated_at": 1_000,
                  "idle_seconds": 0}
        healthy = {**claude, "pid": 2, "tty": "/dev/pts/2", "name": "w2"}
        codex = {"pid": 7, "platform": "codex", "status": "busy", "hidden": False,
                 "alive": True, "tty": "pts/7", "cwd": "/x", "name": None,
                 "updated_at": 0, "triage": "working", "triage_reason": "正在工作"}
        stuck = [(time.time() - 3600, "bash /shared/x/log_event.sh", "NFS")]
        with _snapshot([claude, healthy], codex=[codex], mount_hung={1: stuck, 7: stuck}):
            snap = appmod._enriched_snapshot()
        got = {w["pid"]: w for w in snap["windows"]}
        for pid in (1, 7):
            with self.subTest(pid=pid):
                self.assertEqual(got[pid]["triage"], "stalled")
                self.assertTrue(got[pid]["triage_reason"].startswith("NFS 挂住"))
        self.assertEqual(got[2]["triage"], "working")
        self.assertEqual(snap["counts"]["busy"], 1)


class StaleDialogOpenTests(unittest.TestCase):
    """Claude writes status="waiting" / waitingFor="dialog open" for ANY open
    overlay — including the /goal panel, which has nothing to answer and does
    not block the agent. Such a window must not raise the red waiting card
    (Quick Approve would type "1" into the input box) nor count as waiting in
    the header; a verifiable picker in the pane keeps the normal behavior."""

    def _run(self, dialog):
        win = {"pid": 100, "status": "waiting", "waiting_for": "dialog open",
               "hidden": False, "alive": True, "tty": "/dev/pts/9",
               "transcript_path": None, "name": "w", "cwd": "/x",
               "updated_at": int(time.time() * 1000), "idle_seconds": 0}
        with _snapshot([win], pane_dialog=dialog):
            return appmod._enriched_snapshot()["windows"][0]

    def test_dialog_without_menu_is_not_waiting(self):
        w = self._run({"menu": False, "gate": ""})
        self.assertNotEqual(w["triage"], "waiting_perm")
        self.assertNotEqual(w["status"], "waiting")

    def test_dialog_with_real_menu_stays_waiting(self):
        w = self._run({"menu": True, "gate": ""})
        self.assertEqual(w["triage"], "waiting_perm")
        self.assertEqual(w["status"], "waiting")

    def test_unverifiable_pane_stays_waiting(self):
        # tmux can't see the pane: keep the conservative waiting card.
        w = self._run(None)
        self.assertEqual(w["triage"], "waiting_perm")
        self.assertEqual(w["status"], "waiting")

    def test_startup_gate_is_named_on_the_card(self):
        # "dialog open" tells the user nothing, and a startup gate is answered
        # by its own route — so the card has to say which dialog it is stuck on.
        for gate in ("trust prompt", "bypass warning"):
            with self.subTest(gate):
                w = self._run({"menu": True, "gate": gate})
                self.assertEqual(w["triage"], "waiting_perm")
                self.assertEqual(w["waiting_for"], gate)
                self.assertEqual(w["triage_reason"], gate)


class CodexCardModelTests(unittest.TestCase):
    """A Codex card reads its model + effort off the pane's status line when it
    can, and off the rollout (what the last turn ran on) otherwise."""

    def _card(self):
        return {"pid": 7, "platform": "codex", "status": "idle", "hidden": False,
                "alive": True, "tty": "pts/7", "transcript_path": "/r.jsonl",
                "cwd": "/x", "name": None, "updated_at": 0, "triage": "",
                "model": "gpt-6-astra", "effort": "medium",
                "model_label": "gpt-6-astra medium", "model_source": "transcript"}

    def _run(self, pane_label):
        with _snapshot(codex=[self._card()], codex_pane_model=pane_label) as stubs:
            w = appmod._enriched_snapshot()["windows"][0]
        stubs.codex_pane_model.assert_called_once_with("pts/7")
        return w

    def test_status_line_wins(self):
        w = self._run("gpt-5.6-sol high")
        self.assertEqual(w["model_label"], "gpt-5.6-sol high")
        self.assertEqual(w["model_source"], "pane")

    def test_rollout_label_stands_without_a_readable_pane(self):
        w = self._run("")
        self.assertEqual(w["model_label"], "gpt-6-astra medium")
        self.assertEqual(w["model_source"], "transcript")


class ModelRouteTests(unittest.TestCase):
    def test_body_fields_are_optional(self):
        self.assertEqual(appmod.ModelBody(effort="high").model, "")
        self.assertEqual(appmod.ModelBody(model="opus").effort, "")

    def test_route_hands_both_fields_to_the_switch(self):
        with mock.patch.object(appmod.sessions, "find_window") as rw, \
             mock.patch.object(appmod.actions, "switch_model",
                               return_value={"ok": True}) as sw:
            appmod.api_window_model("1234", appmod.ModelBody(model="gpt-5.6-sol", effort="high"))
        sw.assert_called_once_with(rw.return_value, "gpt-5.6-sol", "high")


class HistoryLaunchRouteTests(unittest.TestCase):
    """Resume and fork from History open the session the same way, and both
    answer the resume picker the launch may stop on."""

    def _launch(self, route, opened=None):
        opened = opened or {"ok": True, "backend": "tmux", "pane_id": "%7"}
        with mock.patch.object(appmod.history, "get", return_value=mock.Mock(project="/tmp/proj")), \
             mock.patch.object(appmod.sessions, "find_window_by_session", return_value=None), \
             mock.patch.object(appmod.actions, "open_claude_window",
                               return_value=dict(opened)) as ocw, \
             mock.patch.object(appmod.actions, "confirm_resume_picker",
                               return_value={"confirmed": True, "waited": 0.4, "reason": ""}) as crp:
            r = route("sessX")
        return r, ocw, crp

    def test_fork_answers_the_resume_picker(self):
        r, ocw, crp = self._launch(appmod.api_history_fork)
        ocw.assert_called_once_with("/tmp/proj", ["--resume", "sessX", "--fork-session"])
        crp.assert_called_once_with("%7")
        self.assertEqual(r["action"], "forked")
        self.assertTrue(r["picker"]["confirmed"])

    def test_resume_answers_the_resume_picker(self):
        r, ocw, crp = self._launch(appmod.api_history_resume)
        ocw.assert_called_once_with("/tmp/proj", ["--resume", "sessX"])
        crp.assert_called_once_with("%7")
        self.assertEqual(r["action"], "resumed")

    def test_a_window_outside_tmux_has_no_pane_to_answer(self):
        r, _, crp = self._launch(appmod.api_history_fork, {"ok": True, "backend": "iterm"})
        crp.assert_not_called()
        self.assertNotIn("picker", r)


def _get(headers=None):
    from starlette.requests import Request
    raw = [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]
    return Request({"type": "http", "method": "GET", "path": "/api/windows",
                    "headers": raw, "query_string": b""})


class SnapshotAgeTests(unittest.TestCase):
    """A board stuck mid-refresh keeps answering with its last snapshot; every
    way the snapshot leaves the board says how old it is."""

    def setUp(self):
        built = int((time.time() - 30) * 1000)
        for attr, snap in (("last_snapshot", {"windows": [], "counts": {}, "ts": built}),
                           ("last_local_snapshot", {"windows": [], "counts": {}, "ts": built})):
            patch = mock.patch.object(appmod.state, attr, snap)
            patch.start()
            self.addCleanup(patch.stop)

    def test_age_counts_from_the_snapshot_build(self):
        self.assertAlmostEqual(appmod._snapshot_age(appmod.state.last_snapshot), 30, delta=2)
        self.assertEqual(appmod._snapshot_age({"ts": 0}), 0.0)

    def test_the_page_gets_the_age_in_a_header_and_the_body_untouched(self):
        """The page skips a body identical to the last one it drew; an age
        in the body would make every poll a redraw."""
        resp = fastapi.Response()
        body = appmod.api_windows(_get(), resp)
        self.assertIs(body, appmod.state.last_snapshot)
        self.assertNotIn("age", body)
        self.assertAlmostEqual(float(resp.headers["x-snapshot-age"]), 30, delta=2)

    def test_a_peer_gets_the_age_in_the_body(self):
        body = appmod.api_windows(_get({appmod.peers.PEER_HEADER: "1"}), fastapi.Response())
        self.assertAlmostEqual(body["age"], 30, delta=2)
        self.assertNotIn("age", appmod.state.last_local_snapshot,
                         "the age is per answer, not part of the kept snapshot")

    def test_the_stream_opens_with_the_snapshot_then_its_age(self):
        async def opening():
            resp = await appmod.api_events(_get())
            it = resp.body_iterator
            try:
                return [await it.__anext__(), await it.__anext__()]
            finally:
                await it.aclose()

        snap, beat = asyncio.run(opening())
        self.assertEqual(snap["event"], "snapshot")
        self.assertEqual(beat["event"], "heartbeat")
        self.assertAlmostEqual(json.loads(beat["data"])["age"], 30, delta=2)


class SlowSnapshotStreamTests(unittest.IsolatedAsyncioTestCase):
    """A slow reader must catch up and keep receiving changes after a backlog."""

    async def test_backlog_delivers_latest_state_and_keeps_subscription(self):
        st = appmod.State()
        request = mock.Mock()
        request.is_disconnected = mock.AsyncMock(return_value=False)

        async def publish(snapshots):
            with mock.patch.object(appmod.asyncio, "to_thread", new=mock.AsyncMock(
                    side_effect=snapshots)), mock.patch.object(
                    appmod.asyncio, "sleep", new=mock.AsyncMock(
                        side_effect=[None] * (len(snapshots) - 1) + [asyncio.CancelledError()])):
                with self.assertRaises(asyncio.CancelledError):
                    await appmod._watcher()

        with mock.patch.object(appmod, "state", st):
            response = await appmod.api_events(request)
            stream = response.body_iterator
            try:
                await anext(stream)  # initial snapshot
                await anext(stream)  # initial heartbeat
                # A suspended tab/tunnel misses more than the former 32-slot
                # queue. The permission has cleared by the time it reads again.
                snapshots = [{"windows": [{"key": "peer:100", "updated_at": i,
                                           "triage": "waiting_perm" if i < 39 else "working"}],
                              "counts": {}, "ts": i} for i in range(40)]
                await publish(snapshots)
                event = await anext(stream)
                self.assertEqual(event["event"], "snapshot")
                self.assertEqual(json.loads(event["data"]), snapshots[-1])

                next_snapshot = {**snapshots[-1], "windows": [], "ts": 40}
                await publish([next_snapshot])
                event = await anext(stream)
                self.assertEqual(event["event"], "snapshot")
                self.assertEqual(json.loads(event["data"]), next_snapshot)
            finally:
                await stream.aclose()
            self.assertFalse(st.subscribers)
