"""Tests for the tmux-backed wrappers in core/actions.py (create_session, send_prompt)."""
import contextlib
import os
import signal
import tempfile
import time
import types
import unittest
from unittest import mock

from core import actions, btwcapture, patrol, sessions
from tests.helpers import fixture_text, user_row, write_jsonl


def _fake_window(tty, platform="claude", session_id=None):
    return types.SimpleNamespace(pid=1234, tty=tty, platform=platform,
                                 session_id=session_id, project_slug="-tmp-proj")


# The card most tests drive: a Claude session on /dev/pts/3 with no session id.
_CARD = _fake_window("/dev/pts/3")

# An idle Claude pane: an empty composer over its status line.
_LIVE_TEXT = "❯ \n⏵⏵ bypass permissions on"
# An idle Codex pane: its composer's placeholder over its status line.
_CODEX_LIVE_TEXT = "› Ask Codex to do anything\n  gpt-6-astra high · /tmp/proj\n"
# At reasoning effort "ultra" Codex opens its composer with `»` instead.
_CODEX_ULTRA_TEXT = "» Ask Codex to do anything\n  gpt-6-astra ultra · /tmp/proj\n"
# Claude's task list, drawn BELOW its composer; every blocked task carries a `›`.
_CLAUDE_TASKS = (
    "  3 tasks (0 done, 1 in progress, 2 open)\n"
    "  ◼ task1: New pool mining + eligibility + dedup\n"
    "  ◻ task2: Render spec v5 › blocked by #1\n"
    "  ◻ task3: Objective function › blocked by #2\n"
)
_CLAUDE_EMPTY_OVER_TASKS = "────────────\n❯ \n────────────\n" + _CLAUDE_TASKS


def _screens(*texts, then=None):
    """A capture_pane stand-in showing `texts` one capture at a time, then `then`
    — the last of `texts` unless given — on every capture after."""
    seq = list(texts)
    rest = texts[-1] if then is None else then

    def capture(*_a, **_k):
        return {"ok": True, "text": seq.pop(0) if seq else rest}
    return capture


class _Clock:
    """A time.time that moves only when time.sleep is called. Mocking sleep alone
    leaves a deadline loop spinning on the wall clock until its budget runs out;
    on this clock the loop polls its whole budget at once."""

    def __init__(self):
        self.now = time.time()

    def time(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


@contextlib.contextmanager
def _pane(*screens, then=None, window=_CARD, pane="%5", foreground="node"):
    """A tmux pane for the code under test to drive, with nothing reaching a real
    tmux server or process table.

    `window` (the card the test drives, yielded as `card`) resolves to `pane`
    (pane_for_tty; None for no pane). capture_pane shows `screens` in turn
    (see _screens; an idle composer when none are given), send_keys and send_text
    succeed, pane_current_command reports `foreground` and exit_copy_mode
    succeeds. Before it types, send_prompt inspects all of these — what's in the
    foreground, copy mode, a /btw aside or dialog covering the composer, whether
    the composer has drawn — so tests that only mocked the send ran that whole
    inspection against this machine's real tmux server. The card's process tree
    holds no uninterruptible Bash wrapper, so a bare Esc never escalates to a
    SIGKILL of a real process. Time runs on a _Clock.

    Yields the mocks by name; `sent` lists the keys of each send_keys call. A test
    whose pane reacts to keys sets the mocks' side_effect itself.
    """
    if not screens and then is None:
        screens = (_LIVE_TEXT,)
    clock = _Clock()
    sent = []

    def send_keys(_pane, *keys):
        sent.append(keys)
        return {"ok": True}

    with mock.patch.object(actions, "uninterruptible_wrappers", return_value=[]) as uw, \
         mock.patch.object(actions.tmux, "pane_for_tty", return_value=pane) as pf, \
         mock.patch.object(actions.tmux, "pane_current_command", return_value=foreground), \
         mock.patch.object(actions.tmux, "exit_copy_mode", return_value={"ok": True}) as ecm, \
         mock.patch.object(actions.tmux, "capture_pane",
                           side_effect=_screens(*screens, then=then)) as cp, \
         mock.patch.object(actions.tmux, "send_keys", side_effect=send_keys) as sk, \
         mock.patch.object(actions.tmux, "send_text", return_value={"ok": True}) as st, \
         mock.patch.object(actions.tmux, "_cli_read_all", return_value=True) as cra, \
         mock.patch.object(actions.time, "sleep", side_effect=clock.sleep) as sl, \
         mock.patch.object(actions.time, "time", side_effect=clock.time):
        yield types.SimpleNamespace(
            card=window, sent=sent, pane_for_tty=pf, exit_copy_mode=ecm, capture_pane=cp,
            send_keys=sk, send_text=st, cli_read_all=cra, sleep=sl, wrappers=uw)


class CreateSessionTests(unittest.TestCase):
    def setUp(self):
        # A spawn now answers the folder-trust prompt in the pane it just made.
        # These tests are about the dispatch; the poll has its own tests below.
        p = mock.patch.object(actions, "confirm_trust_prompt",
                              return_value={"answered": True, "waited": 0.3, "reason": ""})
        self.trust = p.start()
        self.addCleanup(p.stop)

    def test_spawn_answers_the_trust_prompt(self):
        with tempfile.TemporaryDirectory() as d:
            with mock.patch.object(actions.tmux, "new_window",
                                   return_value={"ok": True, "pane_id": "%1"}):
                r = actions.create_session(d)
        self.trust.assert_called_once_with("%1", platform="claude")
        self.assertTrue(r["trust"]["answered"])

    def test_codex_spawn_skips_its_startup_pickers_and_answers_trust(self):
        # Launched plain, Codex can open on a daemon picker whose cursor sits on
        # Cancel (fixtures/codex_daemon_mismatch.txt) or an update offer whose
        # cursor sits on Update now; the flags keep both from being drawn.
        with tempfile.TemporaryDirectory() as d:
            with mock.patch.object(actions.tmux, "new_window",
                                   return_value={"ok": True, "pane_id": "%1"}) as m:
                actions.create_session(d, platform="codex")
        m.assert_called_once_with(d, ["codex", "--yolo", "--no-daemon",
                                      "-c", "check_for_update_on_startup=false"])
        self.trust.assert_called_once_with("%1", platform="codex")

    def test_failed_spawn_is_not_polled(self):
        with tempfile.TemporaryDirectory() as d:
            with mock.patch.object(actions.tmux, "new_window",
                                   return_value={"ok": False, "error": "no server"}):
                r = actions.create_session(d)
        self.assertFalse(r["ok"])
        self.trust.assert_not_called()

    def test_existing_dir_delegates_to_new_window(self):
        with tempfile.TemporaryDirectory() as d:
            with mock.patch.object(actions.tmux, "new_window", return_value={"ok": True, "pane_id": "%1"}) as m:
                r = actions.create_session(d)
            m.assert_called_once_with(d, ["claude", "--dangerously-skip-permissions"])
            self.assertTrue(r["ok"])

    def test_tilde_is_expanded_before_validation(self):
        captured = {}

        def fake_new_window(cwd, cmd):
            captured["cwd"] = cwd
            return {"ok": True, "pane_id": "%2"}

        with mock.patch.object(actions.tmux, "new_window", side_effect=fake_new_window):
            r = actions.create_session("~")
        self.assertTrue(r["ok"])
        self.assertEqual(captured["cwd"], os.path.expanduser("~"))

    def test_empty_cwd_rejected_without_touching_tmux(self):
        with mock.patch.object(actions.tmux, "new_window") as m:
            r = actions.create_session("")
        self.assertFalse(r["ok"])
        self.assertTrue(r["error"])
        m.assert_not_called()

    def test_nonexistent_cwd_rejected_without_touching_tmux(self):
        with mock.patch.object(actions.tmux, "new_window") as m:
            r = actions.create_session("/no/such/dir/really/xyz")
        self.assertFalse(r["ok"])
        m.assert_not_called()

    def test_file_path_rejected(self):
        with tempfile.NamedTemporaryFile() as f:
            with mock.patch.object(actions.tmux, "new_window") as m:
                r = actions.create_session(f.name)
        self.assertFalse(r["ok"])
        m.assert_not_called()


class SendPromptTests(unittest.TestCase):
    def test_happy_path_resolves_pane_and_sends(self):
        with _pane() as p:
            r = actions.send_prompt(p.card, "hello")
        p.pane_for_tty.assert_called_once_with("/dev/pts/3")
        # Claude's busy pane can drop the injected keystrokes, so verify the text
        # lands before Enter (send_text itself checks the composer empties after)
        # — anchored on Claude's `❯` composer marker, never Codex's `›` (a
        # task-list separator here).
        p.send_text.assert_called_once_with("%5", "hello", verify_landed=True, marker="❯")
        self.assertTrue(r["ok"])

    def test_codex_window_gets_settle_before_enter(self):
        with _pane(_CODEX_LIVE_TEXT, window=_fake_window("/dev/pts/3", platform="codex")) as p:
            r = actions.send_prompt(p.card, "hello")
        # Codex gets a length-scaled settle, its submit-verify anchored on
        # Codex's `›` composer marker.
        p.send_text.assert_called_once_with(
            "%5", "hello",
            settle_before_enter=actions.tmux.codex_enter_settle(len("hello")),
            marker="›",
        )
        self.assertTrue(r["ok"])

    def test_newlines_collapsed_to_spaces(self):
        with _pane() as p:
            actions.send_prompt(p.card, "line1\nline2\nline3")
        self.assertEqual(p.send_text.call_args[0][1], "line1 line2 line3")

    def test_pasted_controls_are_removed_before_landed_verification(self):
        for platform, screen in (("claude", _LIVE_TEXT), ("codex", _CODEX_LIVE_TEXT)):
            with self.subTest(platform=platform), \
                 _pane(screen, window=_fake_window("/dev/pts/3", platform)) as p:
                r = actions.send_prompt(p.card, "1. \x04乙, 2. 乙\x00\x03\x1b\x7f\x9b")
            self.assertTrue(r["ok"])
            self.assertEqual(p.send_text.call_args[0][1], "1. 乙, 2. 乙")

    def test_control_only_prompt_is_empty_and_never_typed(self):
        with _pane() as p:
            r = actions.send_prompt(p.card, "\x00\x04\x1b\x7f\r\n\t")
        self.assertEqual(r, {"ok": False, "error": "prompt is empty"})
        p.send_text.assert_not_called()
        p.send_keys.assert_not_called()

    def test_prompt_whitespace_and_unicode_survive(self):
        text = "  中文\r\nline2\rline3\t👩\u200d💻 e\u0301  "
        with _pane() as p:
            r = actions.send_prompt(p.card, text)
        self.assertTrue(r["ok"])
        self.assertEqual(p.send_text.call_args[0][1], "中文 line2 line3 👩\u200d💻 e\u0301")

    def test_shell_foreground_refuses_to_send(self):
        # If the TUI exited or was suspended, the pane's foreground process is
        # its parent shell — injected text would echo at the shell prompt and
        # the submit Enter would EXECUTE the prompt as a shell command.
        for shell in ("bash", "zsh", "-fish"):
            with self.subTest(shell):
                with _pane(foreground=shell) as p:
                    r = actions.send_prompt(p.card, "hello")
                self.assertFalse(r["ok"])
                self.assertIn("shell", r["error"])
                p.send_text.assert_not_called()

    def test_unknown_foreground_command_still_sends(self):
        # The lookup is best-effort: an unrecognized or unresolvable foreground
        # command (node, claude, "") must not block the send.
        for cmd in ("claude", "node", "", None):
            with self.subTest(cmd):
                with _pane(foreground=cmd) as p:
                    r = actions.send_prompt(p.card, "hello")
                self.assertTrue(r["ok"])
                p.send_text.assert_called_once()

    def test_no_pane_returns_explicit_error(self):
        with _pane(pane=None) as p:
            r = actions.send_prompt(p.card, "hello")
        self.assertFalse(r["ok"])
        self.assertEqual(r["error"], "session not in a tmux pane")
        p.send_text.assert_not_called()

    def test_empty_text_rejected_before_send(self):
        with _pane() as p:
            r = actions.send_prompt(p.card, "   \n  ")
        self.assertFalse(r["ok"])
        p.send_text.assert_not_called()

    def test_oversized_text_rejected_before_send(self):
        big = "a" * 8001
        with _pane() as p:
            r = actions.send_prompt(p.card, big)
        self.assertFalse(r["ok"])
        self.assertIn("8000", r["error"])
        p.send_text.assert_not_called()

    def test_max_length_accepted(self):
        ok_text = "a" * 8000
        with _pane() as p:
            r = actions.send_prompt(p.card, ok_text)
        self.assertTrue(r["ok"])
        p.send_text.assert_called_once()

    # A settled /btw answer overlay left on the pane: ▔ border + "Esc to close".
    _BTW_OVERLAY = (
        "▔" * 60 + "\n\n"
        "    /btw what is 2 plus 2\n\n"
        "      2 plus 2 is 4.\n\n"
        "    ↑/↓ to scroll · c to copy · f to fork · Esc to close\n"
    )
    # The same aside mid-generation: footer lacks "c to copy" (not settled).
    _BTW_ANSWERING = (
        "▔" * 60 + "\n\n"
        "    /btw what is 2 plus 2\n\n"
        "      ✽ Answering…\n\n"
        "    ↑/↓ to scroll · Esc to close\n"
    )

    # Current Claude builds (v2.1.20x) draw the same overlay with NO ▔ top
    # border: composer echo of the command, the question stack, the answer,
    # the footer. Lifted from a live pane.
    _BTW_OVERLAY_BORDERLESS = (
        "❯ /btw what is 2 plus 2\n\n"
        "  /btw what is 2 plus 2\n\n"
        "    2 plus 2 is 4.\n\n"
        "  ↑/↓ to scroll · c to copy · f to fork · Esc to close\n"
    )
    _BTW_ANSWERING_BORDERLESS = (
        "❯ /btw what is 2 plus 2\n\n"
        "  /btw what is 2 plus 2\n\n"
        "    · Answering…\n\n"
        "  Esc to close\n"
    )

    def test_open_btw_overlay_is_dismissed_before_send(self):
        # An open /btw overlay is modal: a prompt pasted while it's up is eaten.
        # send_prompt must Escape it (then re-check it cleared) before the paste.
        # Current builds draw no ▔ border. Missing the overlay there means the
        # pasted prompt is eaten by the overlay's key handling, which destroys
        # the aside AND silently loses the prompt (seen live: both /btw answers
        # and the follow-up prompt vanished).
        for name, overlay in (("bordered", self._BTW_OVERLAY),
                              ("borderless", self._BTW_OVERLAY_BORDERLESS)):
            with self.subTest(name):
                with _pane(overlay, _LIVE_TEXT) as p:
                    r = actions.send_prompt(p.card, "hello")
                p.send_keys.assert_any_call("%5", "Escape")
                p.send_text.assert_called_once()
                self.assertTrue(r["ok"])

    def test_no_escape_when_composer_is_clean(self):
        # No overlay -> never touch Escape (it would interrupt a working session).
        with _pane(_LIVE_TEXT) as p:
            r = actions.send_prompt(p.card, "hello")
        p.send_keys.assert_not_called()
        p.send_text.assert_called_once()
        self.assertTrue(r["ok"])

    def test_answering_aside_is_waited_out_and_archived_before_dismiss(self):
        # The aside's answer exists only in the overlay. send_prompt must wait
        # (bounded) for it to settle and archive it BEFORE the dismiss-Escape
        # destroys it — otherwise the answer is unrecoverable.
        for name, answering, settled in (
                ("bordered", self._BTW_ANSWERING, self._BTW_OVERLAY),
                ("borderless", self._BTW_ANSWERING_BORDERLESS, self._BTW_OVERLAY_BORDERLESS)):
            with self.subTest(name):
                with _pane(answering,   # archive: still generating
                           settled,     # archive: settled -> latch
                           settled,     # dismiss: overlay present -> Esc
                           _LIVE_TEXT,  # dismiss: cleared
                           window=_fake_window("/dev/pts/3", session_id="sessX")) as p, \
                     mock.patch.object(btwcapture, "capture_sync") as cs:
                    r = actions.send_prompt(p.card, "hello")
                cs.assert_called_once_with("%5", "sessX")
                p.send_keys.assert_any_call("%5", "Escape")
                self.assertTrue(r["ok"])

    def test_no_archive_without_session_id(self):
        # Windows without a session id (e.g. codex) have no /btw archive to feed.
        with _pane(self._BTW_OVERLAY, _LIVE_TEXT) as p, \
             mock.patch.object(btwcapture, "capture_sync") as cs:
            r = actions.send_prompt(p.card, "hello")
        cs.assert_not_called()
        self.assertTrue(r["ok"])


class SendPromptReadinessTests(unittest.TestCase):
    """send_prompt must not type until a composer marker is on screen.

    Typing into a still-booting TUI is lost or replayed doubled (the retry's
    clearing keys sit unread in the same pty buffer as the text they should clear), and a
    pane wedged on the Rewind panel (double-Escape — e.g. the board's own Esc
    button pressed twice on an idle card) eats every send until dismissed.
    """

    # A freshly spawned Claude still booting: banner painted, no composer yet.
    _BOOTING = (
        " ▐▛███▜▌   Claude Code v2.1.211\n"
        "▝▜█████▛▘  Fable 5 · Claude Max\n"
        "  ▘▘ ▝▝    /shared/ws/proj\n"
    )
    _READY = _BOOTING + _LIVE_TEXT
    # The Rewind panel replacing the composer (lifted from a live wedged pane).
    _REWIND = _BOOTING + "  Rewind\n\n  Nothing to rewind to yet.\n\n  Esc to cancel\n"
    # Same panel in a session WITH checkpoints (lifted live): it draws its own
    # `❯ (current)` cursor row, so the last on-screen ❯ is inside the panel.
    _REWIND_HISTORY = (
        "❯ earlier prompt\n\n● OK\n\n"
        "  Rewind\n\n"
        "  Restore the code and/or conversation to the point before…\n"
        "    earlier prompt\n"
        "    No code changes\n"
        "  ❯ (current)\n\n"
        "  Enter to continue · Esc to cancel\n"
    )
    # Newer builds (seen live on v2.1.216, fixtures/rewind_panel_no_footer.txt)
    # draw NO footer while the panel cursor sits on "(current)": nothing to
    # restore means no "Enter to continue · Esc to cancel" line, so the cursor
    # row itself is the last thing on screen.
    _REWIND_NO_FOOTER = (
        "  建议的第一步:不必先吞 1.82 TB。\n\n"
        "✻ Cooked for 5m 2s\n\n"
        "────────────────────────────────────────\n"
        "  Rewind\n\n"
        "  Restore the code and/or conversation to the point before…\n\n"
        "    reference 精读一下, https://arxiv.org/abs/2607.17423 , 看看可以作为我…\n"
        "    TimeLens2.md +60\n\n"
        "  ❯ (current)\n\n\n"
    )

    # 2.1.356, every key hint in lower case.
    _REWIND_LOWERCASE = _REWIND_HISTORY.replace(
        "Enter to continue · Esc to cancel",
        "↑/↓ to navigate · enter to continue · esc to cancel")

    def _send(self, *screens):
        with _pane(*screens) as p:
            r = actions.send_prompt(p.card, "hello")
        return r, p

    def test_booting_pane_waits_for_composer_then_sends(self):
        # dismiss-overlay probe sees the booting pane, then the readiness loop
        # sees it once more before the composer paints.
        r, p = self._send(self._BOOTING, self._BOOTING, self._READY)
        p.send_text.assert_called_once()
        p.send_keys.assert_not_called()
        self.assertTrue(r["ok"])

    def test_composer_never_ready_fails_without_typing(self):
        r, p = self._send(self._BOOTING)
        p.send_text.assert_not_called()
        self.assertFalse(r["ok"])
        self.assertIn("composer", r["error"])

    def test_rewind_panel_is_escaped_then_send_proceeds(self):
        # With checkpoints, the ❯ cursor row inside the panel must not read as a
        # ready composer; without a footer, the panel is still the panel.
        for name, panel in (("empty", self._REWIND),
                            ("with checkpoints", self._REWIND_HISTORY),
                            ("no footer", self._REWIND_NO_FOOTER),
                            ("lower case", self._REWIND_LOWERCASE)):
            with self.subTest(name):
                r, p = self._send(panel, panel, self._READY)
                p.send_keys.assert_any_call("%5", "Escape")
                p.send_text.assert_called_once()
                self.assertTrue(r["ok"])

    def test_copy_mode_is_cancelled_before_typing(self):
        r, p = self._send(self._READY)
        p.exit_copy_mode.assert_called_once_with("%5")
        p.send_text.assert_called_once()
        self.assertTrue(r["ok"])

    def test_a_task_line_is_not_a_claude_composer(self):
        # Codex's glyph on a Claude pane is a task line, not a place to type.
        r, p = self._send(self._BOOTING + _CLAUDE_TASKS)
        p.send_text.assert_not_called()
        self.assertFalse(r["ok"])
        self.assertIn("composer", r["error"])

    def test_a_codex_startup_picker_is_not_typed_into(self):
        # Its cursor row draws the composer's glyph. Read as a composer, the
        # send typed into it and its Enter picked "3. Cancel": Codex exited and
        # the card went with it. Not Esc'd either — Esc quits from these too.
        codex = _fake_window("/dev/pts/3", platform="codex")
        for name, row in (("codex_daemon_mismatch.txt", "3. Cancel"),
                          ("codex_trust_prompt.txt", "1. Trust and continue")):
            with _pane(fixture_text(name), window=codex) as p:
                r = actions.send_prompt(p.card, "/model")
            p.send_text.assert_not_called()
            self.assertEqual(p.sent, [], name)
            self.assertFalse(r["ok"])
            self.assertIn(row, r["error"])

    def test_codex_pane_waits_for_its_own_composer(self):
        codex = _fake_window("/dev/pts/3", platform="codex")
        with _pane(CODEX_BANNER_BOX, CODEX_BANNER_BOX, _CODEX_LIVE_TEXT, window=codex) as p:
            r = actions.send_prompt(p.card, "hello")
        self.assertTrue(r["ok"])
        self.assertEqual(p.capture_pane.call_count, 3)  # banner twice, then the composer
        self.assertEqual(p.send_text.call_args.kwargs["marker"], "›")

    def test_an_ultra_codex_composer_is_sent_to(self):
        # Waiting for `›` alone, every send to an ultra card failed "composer
        # not on screen" against an idle, empty composer.
        codex = _fake_window("/dev/pts/3", platform="codex")
        with _pane(CODEX_BANNER_BOX, _CODEX_ULTRA_TEXT, window=codex) as p:
            r = actions.send_prompt(p.card, "hello")
        self.assertTrue(r["ok"], r)
        self.assertEqual(p.send_text.call_args.kwargs["marker"], "»")

    def test_a_numbered_suggestion_in_the_composer_is_not_a_picker(self):
        # A reply ending on "1. … 2. …" leaves that choice as Claude's dim
        # suggestion in the empty composer. A renamed session's composer opens
        # with a rule that carries its name.
        for name, rule in (("plain rule", "────────────"),
                           ("named rule", "──────────────────────── hello-project-dispatcher ─")):
            screen = (f"  要么回复里不写 7.5 pt。\n\n{rule}\n"
                      "❯ 1. 确认，先发 RevA 2. 按词云重写，下限提到 7.5 重画\n"
                      "────────────\n"
                      "  ⏵⏵ bypass permissions on (shift+tab to cycle)\n")
            with self.subTest(name), _pane(screen) as p:
                r = actions.send_prompt(p.card, "hello")
                self.assertTrue(r["ok"], r)
                p.send_text.assert_called_once()


def _fail_send(after_text, cli_reading=True):
    """send_prompt on a pane whose composer looks clean until the send, which
    doesn't land; `after_text` is on the pane by the time the failure is
    diagnosed. Returns the result and the send_text mock."""
    with _pane() as p:
        p.cli_read_all.return_value = cli_reading
        p.capture_pane.side_effect = lambda *a, **k: {
            "ok": True, "text": after_text if p.send_text.called else _LIVE_TEXT}
        p.send_text.return_value = {"ok": False, "reason": "unlanded",
                                    "error": "prompt text never landed in composer"}
        r = actions.send_prompt(p.card, "hello")
    return r, p.send_text


class SendPromptBlockerTests(unittest.TestCase):
    """A cancellable overlay covering the composer is auto-Escaped and the send
    retried; the outcome names what was closed. The /model dialog is the case
    that motivated this — it draws its own ❯ cursor, so the readiness check alone
    would type straight into it and the prompt would silently vanish."""

    # A /model dialog (footer + its own ❯ cursor row), lifted from a live pane.
    _MODEL_DIALOG = (
        "  Select model\n"
        "  ❯ 2. Opus ✔  Opus 4.8 with 1M context\n"
        "  Enter to set as default · s to use this session only · Esc to cancel\n"
    )
    # A live permission menu — Esc here means deny, so the note must warn.
    _PERM_MENU = (
        "  Do you want to proceed?\n"
        "  ❯ 1. Yes\n"
        "    2. No\n"
    )

    def _send_with_blocker(self, blocker_text, clears=True):
        """Drive send_prompt with `blocker_text` on the pane. When `clears`, the
        pane goes clean once an Escape is delivered (a dialog that dismisses); when
        not, it stays blocked no matter how many Escapes land."""
        with _pane() as p:
            p.capture_pane.side_effect = lambda *a, **k: {
                "ok": True,
                "text": _LIVE_TEXT if clears and ("Escape",) in p.sent else blocker_text}
            r = actions.send_prompt(p.card, "hello")
        return r, p.send_keys, p.send_text

    def test_model_dialog_is_escaped_then_send_delivers_with_note(self):
        r, sk, st = self._send_with_blocker(self._MODEL_DIALOG)
        sk.assert_any_call("%5", "Escape")
        st.assert_called_once()
        self.assertTrue(r["ok"])
        self.assertIn("/model dialog", r["note"])
        self.assertIn("auto-closed", r["note"])
        self.assertNotIn("⚠", r["note"])  # cancelling /model is not destructive

    def test_permission_menu_autoclose_note_warns_about_denial(self):
        r, sk, st = self._send_with_blocker(self._PERM_MENU)
        sk.assert_any_call("%5", "Escape")
        st.assert_called_once()
        self.assertTrue(r["ok"])
        self.assertIn("permission/choice menu", r["note"])
        self.assertIn("⚠", r["note"])  # Esc denied a pending tool call

    def test_goal_panel_is_escaped_then_send_delivers_with_note(self):
        # A bare /goal leaves its panel over the composer; until something
        # Esc'd it, every send waited 15 s for a composer and gave up.
        for name in ("goal_panel_empty.txt", "goal_panel_active.txt"):
            with self.subTest(name):
                r, sk, st = self._send_with_blocker(fixture_text(name))
                sk.assert_any_call("%5", "Escape")
                st.assert_called_once()
                self.assertTrue(r["ok"])
                self.assertIn("/goal panel", r["note"])
                self.assertNotIn("⚠", r["note"])  # closing it leaves the goal set

    def test_codex_rate_limit_prompt_is_escaped_then_send_delivers_with_note(self):
        # Codex puts its offer of a cheaper model where the composer goes, its
        # cursor on "Switch". Until something Esc'd it, every send to the card,
        # /clear included, failed "a picker is open on this pane".
        codex = _fake_window("/dev/pts/3", platform="codex")
        prompt = fixture_text("codex_rate_limit_prompt.txt")
        with _pane(window=codex) as p:
            p.capture_pane.side_effect = lambda *a, **k: {
                "ok": True, "text": _CODEX_LIVE_TEXT if p.sent else prompt}
            r = actions.send_prompt(p.card, "/clear")
        self.assertEqual(p.sent, [("Escape",)])  # Esc picks no row: the model stays
        p.send_text.assert_called_once()
        self.assertTrue(r["ok"], r)
        self.assertIn("Approaching rate limits", r["note"])
        self.assertNotIn("⚠", r["note"])

    def test_a_codex_reply_quoting_the_rate_limit_prompt_gets_no_escape(self):
        # Under a drawn composer the prompt is history; an Esc there would
        # interrupt a turn in progress.
        codex = _fake_window("/dev/pts/3", platform="codex")
        quoted = fixture_text("codex_rate_limit_prompt.txt") + _CODEX_LIVE_TEXT
        with _pane(quoted, window=codex) as p:
            r = actions.send_prompt(p.card, "hello")
        self.assertEqual(p.sent, [])
        self.assertTrue(r["ok"], r)

    def test_blocker_that_wont_clear_reports_specific_error_without_typing(self):
        r, sk, st = self._send_with_blocker(self._MODEL_DIALOG, clears=False)
        self.assertFalse(r["ok"])
        self.assertIn("/model dialog", r["error"])
        self.assertIn("still open", r["error"])
        st.assert_not_called()  # never type into a pane still covered by a dialog

    def test_a_gate_refuses_the_send_and_gets_no_key(self):
        # Esc, which clears every other overlay, ends the session on a gate.
        for gate, screen in (*((g, opened) for g, opened, _, _ in _GATES), *_BY_HAND):
            with self.subTest(gate), _pane(screen) as p:
                r = actions.send_prompt(p.card, "hello")
                self.assertFalse(r["ok"])
                self.assertIn(patrol.BY_HAND.get(gate, gate), r["error"])
                self.assertEqual(p.sent, [])
                p.send_text.assert_not_called()

    def test_a_gate_raised_during_the_send_is_not_to_be_escaped(self):
        r, _ = _fail_send(_ACCOUNT_CHANGED)
        self.assertFalse(r["ok"])
        self.assertIn(patrol.BY_HAND[patrol.ACCOUNT_CHANGED], r["error"])

    def test_reactive_diagnosis_names_blocker_when_send_fails(self):
        # Composer looks clear, so the send is attempted, but it doesn't land and
        # a dialog is on screen by the time we re-capture — name it, don't report
        # the generic "never landed".
        r, st = _fail_send(self._MODEL_DIALOG)
        st.assert_called_once()
        self.assertFalse(r["ok"])
        self.assertIn("/model dialog", r["error"])
        self.assertNotIn("never landed", r["error"])


    def test_unconfirmed_submit_is_not_turned_into_a_resend(self):
        # The Enter waits in a CLI that stopped reading: the prompt goes through
        # when it wakes, so the outcome must not ask for a resend, whatever is
        # on screen by then.
        unconfirmed = {"ok": False, "reason": "unconfirmed",
                       "error": actions.tmux._UNCONFIRMED_ERROR}
        with _pane() as p:
            p.capture_pane.side_effect = lambda *a, **k: {
                "ok": True,
                "text": self._MODEL_DIALOG if p.send_text.called else _LIVE_TEXT}
            p.send_text.return_value = unconfirmed
            r = actions.send_prompt(p.card, "hello")
        self.assertEqual(r, unconfirmed)


class SendFailureDiagnosisTests(unittest.TestCase):
    """A landed-verify failure with no classifiable blocker must still say what
    the pane looked like — a booting TUI, a busy pane dropping keystrokes, and
    an unrecognized overlay used to collapse into the same generic
    "prompt text never landed in composer"."""

    def test_footerless_rewind_panel_is_named_not_generic(self):
        r, _ = _fail_send(SendPromptReadinessTests._REWIND_NO_FOOTER)
        self.assertFalse(r["ok"])
        self.assertIn("Rewind panel", r["error"])
        self.assertNotIn("never landed", r["error"])

    def test_no_composer_marker_is_reported_as_such(self):
        r, _ = _fail_send(SendPromptReadinessTests._BOOTING)
        self.assertFalse(r["ok"])
        self.assertIn("never landed", r["error"])
        self.assertIn("no composer marker", r["error"])

    def test_empty_composer_reports_dropped_keystrokes(self):
        r, _ = _fail_send(_LIVE_TEXT)
        self.assertFalse(r["ok"])
        self.assertIn("never landed", r["error"])
        self.assertIn("empty", r["error"])

    def test_a_cli_that_stopped_reading_is_named(self):
        # An empty composer here means our text is still unread in the pty, so
        # "dropped the keystrokes or an overlay ate them" sends you the wrong way.
        r, _ = _fail_send(_LIVE_TEXT, cli_reading=False)
        self.assertFalse(r["ok"])
        self.assertIn("stopped reading", r["error"])
        self.assertNotIn("stayed empty", r["error"])

    def test_composer_holding_other_text_is_quoted(self):
        r, _ = _fail_send("❯ some other draft\n⏵⏵ bypass permissions on")
        self.assertFalse(r["ok"])
        self.assertIn("never landed", r["error"])
        self.assertIn("some other draft", r["error"])

    def test_task_list_below_an_empty_composer_is_not_other_text(self):
        # Each blocked task carries a `›` (Codex's composer glyph); read as the
        # composer, the empty one was reported holding "blocked by #2".
        r, _ = _fail_send(_CLAUDE_EMPTY_OVER_TASKS)
        self.assertFalse(r["ok"])
        self.assertIn("stayed empty", r["error"])
        self.assertNotIn("other text", r["error"])


class SendMenuKeysOverlayTests(unittest.TestCase):
    """The dashboard Esc button closes a /btw overlay as a side effect; a settled
    un-archived answer must be latched before that Escape is delivered."""

    _BTW_OVERLAY = SendPromptTests._BTW_OVERLAY
    _BTW_ANSWERING = SendPromptTests._BTW_ANSWERING

    def _run(self, keys, pane_text):
        with _pane(pane_text, window=_fake_window("/dev/pts/3", session_id="sessX")) as p, \
             mock.patch.object(btwcapture, "capture_sync") as cs:
            r = actions.send_menu_keys(p.card, keys)
        return r, p.send_keys, cs

    def test_escape_archives_settled_overlay_first(self):
        r, sk, cs = self._run(["Escape"], self._BTW_OVERLAY)
        cs.assert_called_once_with("%5", "sessX")
        sk.assert_called_once_with("%5", "Escape")
        self.assertTrue(r["ok"])

    def test_escape_does_not_wait_for_generating_aside(self):
        # The user is interrupting; delaying their Escape would be worse than
        # losing the aside they chose to kill.
        r, sk, cs = self._run(["Escape"], self._BTW_ANSWERING)
        cs.assert_not_called()
        sk.assert_called_once_with("%5", "Escape")
        self.assertTrue(r["ok"])

    def test_non_escape_keys_never_probe_the_pane(self):
        r, sk, cs = self._run(["1"], self._BTW_OVERLAY)
        cs.assert_not_called()
        sk.assert_called_once_with("%5", "1")
        self.assertTrue(r["ok"])

    def test_each_key_is_its_own_send(self):
        # Sent in one send-keys, "1" "2" reach a 2.1.339 picker as the text "12"
        # and neither box toggles.
        with _pane() as p:
            actions.send_menu_keys(p.card, ["1", "2", "Enter"])
        self.assertEqual(p.sent, [("1",), ("2",), ("Enter",)])


class SendMenuKeysInterruptEscalationTests(unittest.TestCase):
    """A bare Esc that Claude Code's own interrupt can't honour (turn wedged on a
    D-state child) escalates to a SIGKILL of the Bash-tool wrapper."""

    def _run(self, keys, wrappers, send_ok=True):
        """`wrappers` is a list of returns for successive uninterruptible_wrappers
        calls (the pre-check, then the post-settle re-check)."""
        with _pane(window=_fake_window("/dev/pts/3", session_id="s")) as p, \
             mock.patch.object(actions.os, "kill") as kill:
            p.wrappers.side_effect = wrappers
            p.send_keys.side_effect = lambda *a: {"ok": send_ok}
            r = actions.send_menu_keys(p.card, keys)
        return r, p, kill

    def test_wedged_wrapper_is_force_killed(self):
        r, p, kill = self._run(["Escape"], [[200], [200]])
        p.send_keys.assert_called_once_with("%5", "Escape")  # graceful Esc still sent first
        p.sleep.assert_called_once()                         # gave the graceful path a beat
        kill.assert_called_once_with(200, signal.SIGKILL)
        self.assertTrue(r["escalated"])
        self.assertEqual(r["killed_wrappers"], [200])

    def test_no_dwrapper_never_escalates_and_stays_fast(self):
        r, p, kill = self._run(["Escape"], [[]])
        p.send_keys.assert_called_once_with("%5", "Escape")
        p.sleep.assert_not_called()                          # no settle in the common case
        kill.assert_not_called()
        self.assertNotIn("escalated", r)
        self.assertTrue(r["ok"])

    def test_graceful_interrupt_clearing_after_settle_kills_nothing(self):
        # Pre-check sees the wedge; after the settle it's gone (graceful Esc won).
        r, p, kill = self._run(["Escape"], [[200], []])
        p.sleep.assert_called_once()
        kill.assert_not_called()
        self.assertNotIn("escalated", r)

    def test_non_escape_key_never_escalates(self):
        r, p, kill = self._run(["1"], [[200], [200]])
        p.wrappers.assert_not_called()
        kill.assert_not_called()
        self.assertNotIn("escalated", r)

    def test_escape_combined_with_other_keys_is_not_an_interrupt(self):
        # Only a bare ["Escape"] is the interrupt button; combos are picker nav.
        r, p, kill = self._run(["1", "Escape"], [[200], [200]])
        p.wrappers.assert_not_called()
        kill.assert_not_called()

    def test_failed_send_skips_escalation(self):
        r, p, kill = self._run(["Escape"], [[200], [200]], send_ok=False)
        p.wrappers.assert_not_called()
        kill.assert_not_called()
        self.assertFalse(r["ok"])


_PICKER_TEXT = (
    "This session is 7h old and 192k tokens.\n"
    "  ❯ 1. Resume from summary (recommended)\n"
    "    2. Resume full session as-is\n"
    "    3. Don't ask me again\n"
    "  Enter to confirm · Esc to cancel"
)


class ConfirmResumePickerTests(unittest.TestCase):
    """Auto-answering Claude's 'resume from summary?' picker for fleet resumes."""

    def test_digit_confirms_and_enter_follows_only_while_the_picker_is_up(self):
        for name, screens, keys in (
                # Picker is up at first; still up after the digit (digit only
                # selects); gone after Enter. Expect choice "2" then Enter.
                ("digit selects", [_PICKER_TEXT, _PICKER_TEXT, _LIVE_TEXT],
                 [("2",), ("Enter",)]),
                # Some builds confirm on the digit alone: the picker is gone right
                # after "2", so Enter must NOT be sent (it would land in the live
                # session).
                ("digit confirms", [_PICKER_TEXT, _LIVE_TEXT], [("2",)])):
            with self.subTest(name):
                with _pane(*screens) as p:
                    r = actions.confirm_resume_picker("%0")
                self.assertTrue(r["confirmed"])
                self.assertEqual(p.sent, keys)

    def test_no_picker_sends_nothing(self):
        # A small session resumes straight to a live prompt: never send keys.
        with _pane(_LIVE_TEXT) as p:
            r = actions.confirm_resume_picker("%0", attempts=2)
        self.assertFalse(r["confirmed"])
        self.assertEqual(r["reason"], "no picker")
        p.send_keys.assert_not_called()


class ParsePaneMenuTests(unittest.TestCase):
    """parse_pane_menu reads the live picker/permission menu off a captured pane."""

    def test_single_question_picker(self):
        cap = (
            " \u2610 \u6d4b\u8bd5\n\u6d4b\u8bd5\u95ee\u9898\n"
            "\u276f 1. A\n  2. B\n  3. C\n  4. Type something.\n"
            "  5. Chat about this\n"
            "Enter to select \u00b7 \u2191/\u2193 to navigate \u00b7 Esc to cancel"
        )
        m = actions.parse_pane_menu(cap)
        self.assertEqual(m["kind"], "question")
        self.assertFalse(m.get("multi"))
        self.assertEqual([o["num"] for o in m["options"]], [1, 2, 3, 4, 5])
        self.assertEqual(m["options"][0]["label"], "A")

    def test_multiselect_picker_flags_multi_and_splits_checkboxes(self):
        # Real layout of a multiSelect AskUserQuestion: a tab strip with a
        # "\u2714 Submit" tab, checkboxes on each option, same picker footer.
        cap = (
            "\u2190  \u2610 Colors  \u2714 Submit  \u2192\n"
            "\n"
            "Which colors do you like?\n"
            "\n"
            "\u276f 1. [ ] Red\n  The color red.\n"
            "  2. [\u2714] Green\n  The color green.\n"
            "  3. [ ] Blue\n  The color blue.\n"
            "  4. [ ] Yellow\n  The color yellow.\n"
            "  5. [ ] Type something\n     Submit\n"
            "  6. Chat about this\n"
            "Enter to select \u00b7 \u2191/\u2193 to navigate \u00b7 Esc to cancel"
        )
        m = actions.parse_pane_menu(cap)
        self.assertEqual(m["kind"], "question")
        self.assertTrue(m["multi"])
        self.assertEqual([o["num"] for o in m["options"]], [1, 2, 3, 4, 5, 6])
        # checkbox prefix is stripped from the label and surfaced as `checked`
        self.assertEqual(m["options"][0]["label"], "Red")
        self.assertFalse(m["options"][0]["checked"])
        self.assertEqual(m["options"][1]["label"], "Green")
        self.assertTrue(m["options"][1]["checked"])
        # the "\u2714 Submit" tab strip is chrome, not part of the question text
        self.assertIn("Which colors do you like?", m["prompt"])
        self.assertNotIn("Submit", m["prompt"])

    def test_submit_review_screen_detected_as_picker(self):
        # After Tab on a multiSelect picker, Claude shows a footer-less review
        # screen. The current parser missed it (no "to select"/"proceed" line).
        cap = (
            "\u2190  \u2612 Colors  \u2714 Submit  \u2192\n\n"
            "Review your answers\n\n"
            " \u25cf Which colors do you like?\n   \u2192 Blue, Green\n\n"
            "Ready to submit your answers?\n\n"
            "\u276f 1. Submit answers\n  2. Cancel"
        )
        m = actions.parse_pane_menu(cap)
        self.assertEqual(m["kind"], "question")
        self.assertFalse(m.get("multi"))
        self.assertEqual([o["label"] for o in m["options"]], ["Submit answers", "Cancel"])
        self.assertIn("Ready to submit", m["prompt"])

    def test_resume_summary_confirm_picker(self):
        # Startup "resume from summary?" picker: footer is "Enter to confirm",
        # and the transcript text above the divider rule must NOT leak into the
        # prompt \u2014 only the lines between the rule and the options.
        cap = (
            "  #### Active Tasks\n"
            "  | 0 | some stale transcript row that must be excluded |\n"
            "\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\n"
            "  This session is 4h 21m old and 264.3k tokens.\n\n"
            "  We recommend resuming from a summary.\n\n"
            "  \u276f 1. Resume from summary (recommended)\n"
            "    2. Resume full session as-is\n"
            "    3. Don't ask me again\n\n"
            "  Enter to confirm \u00b7 Esc to cancel"
        )
        m = actions.parse_pane_menu(cap)
        self.assertEqual(m["kind"], "question")
        self.assertFalse(m.get("multi"))
        self.assertEqual([o["num"] for o in m["options"]], [1, 2, 3])
        self.assertEqual(m["options"][0]["label"], "Resume from summary (recommended)")
        self.assertIn("This session is 4h 21m old", m["prompt"])
        self.assertNotIn("stale transcript row", m["prompt"])

    def test_rate_limit_options_picker(self):
        # What a session that hit its usage limit stops on (2.1.354-356). Its
        # footer is lowercase, unlike the resume picker's.
        cap = (
            "  ⎿  You've hit your weekly limit · resets Dec 23, 9pm (America/Los_Angeles)\n\n"
            "❯ /rate-limit-options\n\n"
            "────────────\n"
            "  What do you want to do?\n\n"
            "  ❯ 1. Stop and wait for limit to reset\n"
            "    2. Wait here, then continue automatically at Dec 23, 9pm\n"
            "    3. Switch to usage credits\n\n"
            "  enter to confirm · esc to cancel\n"
            "────────────\n"
        )
        self.assertTrue(actions._menu_markers_present(cap))
        self.assertEqual(actions.parse_pane_menu(cap), {
            "kind": "question", "prompt": "What do you want to do?", "multi": False,
            "options": [
                {"num": 1, "label": "Stop and wait for limit to reset"},
                {"num": 2, "label": "Wait here, then continue automatically at Dec 23, 9pm"},
                {"num": 3, "label": "Switch to usage credits"}]})

    def test_permission_prompt(self):
        cap = (
            "Bash(rm x)\nDo you want to proceed?\n"
            "\u276f 1. Yes\n  2. Yes, and don't ask again\n"
            "  3. No, and tell Claude what to do differently (esc)"
        )
        m = actions.parse_pane_menu(cap)
        self.assertEqual(m["kind"], "permission")
        self.assertEqual(m["options"][0]["label"], "Yes")
        self.assertEqual(len(m["options"]), 3)

    def test_current_picker_isolated_from_older_one_in_scrollback(self):
        # Two pickers in scrollback; the current one's first options are "above
        # the fold". Must return ONLY the current picker, full 1..5.
        cap = (
            " \u2610 old\n\u276f 1. old-a\n  2. old-b\n  3. old-c\n"
            "  4. Type something.\n  5. Chat about this\n"
            "Enter to select \u00b7 \u2191/\u2193 to navigate \u00b7 Esc to cancel\n"
            " \u2610 current\nthe real question\n"
            "\u276f 1. cur-a\n     desc line\n  2. cur-b\n  3. cur-c\n"
            "  4. Type something.\n  5. Chat about this\n"
            "Enter to select \u00b7 \u2191/\u2193 to navigate \u00b7 Esc to cancel\n"
            "  6 tasks (1 done)"
        )
        m = actions.parse_pane_menu(cap)
        self.assertEqual([o["label"] for o in m["options"]],
                         ["cur-a", "cur-b", "cur-c", "Type something.", "Chat about this"])
        self.assertIn("the real question", m["prompt"])

    def test_side_by_side_preview_box_is_stripped(self):
        # AskUserQuestion options with previews render side-by-side: the option
        # list on the left, a box-drawn preview panel on the right that Claude
        # folds with "✂ N lines hidden". Captured into one pane, each option
        # row also carries the panel border; it must not leak into the labels.
        cap = (
            " ☐ Rung definition\n\n"
            "What does the cheapest-correct sweep actually produce as its short/long\n"
            "rungs — fixed absolute token caps, or per-item-adaptive caps?\n\n"
            " 1. Per-item adaptive             ┌────────┐\n"
            "   (two-pass)                     │ rung space = full │\n"
            " 2. Fixed absolute ladder         ├─ ✂ ─ 5 lines hidden ─┤\n"
            "   (as-is)                        └────────┘\n\n"
            "Enter to select · ↑/↓ to navigate · Esc to cancel"
        )
        m = actions.parse_pane_menu(cap)
        self.assertEqual(m["kind"], "question")
        self.assertEqual([o["label"] for o in m["options"]],
                         ["Per-item adaptive", "Fixed absolute ladder"])
        # box-drawing chrome and the fold marker never reach the dashboard
        self.assertNotIn("✂", m["options"][0]["label"])
        self.assertNotIn("┌", m["options"][0]["label"])
        self.assertNotIn("hidden", m["prompt"])
        # the full-width question text above the box is preserved, not cropped
        self.assertIn("per-item-adaptive caps?", m["prompt"])

    # Pickers as Claude Code 2.1.339 draws them, from captured panes: no ☐ tab
    # header, "Ask · <header>" above the question, and a footer per cursor row.
    PICKER_2_1_339 = (
        "❯ ask me which colors\n"
        "────────────────────────────────────────\n"
        "  Ask · Colors\n"
        "  Which colors?\n"
        "  ❯ 1. [ ] Red\n"
        "           A warm, bold primary color.\n"
        "    2. [✔] Green\n"
        "           A cool, natural primary color.\n"
        "    3. [ ] Type something else\n"
        "       Submit\n\n"
        "  ↑/↓ to navigate · Space to toggle · Esc to cancel\n"
    )

    def test_lone_multiselect_question_2_1_339(self):
        m = actions.parse_pane_menu(self.PICKER_2_1_339)
        self.assertEqual(m["kind"], "question")
        self.assertTrue(m["multi"])
        self.assertEqual([(o["label"], o["checked"]) for o in m["options"]],
                         [("Red", False), ("Green", True), ("Type something else", False)])
        self.assertEqual(m["prompt"], "Which colors?")
        self.assertNotIn("detail", m["options"][2])  # the Submit row is not its detail

    def test_cursor_on_the_submit_row_is_still_the_question(self):
        # Tab puts the cursor on Submit and the footer says "Enter to confirm",
        # the resume picker's phrase: still this question, not that picker.
        cap = (self.PICKER_2_1_339.replace("  ❯ 1.", "    1.")
               .replace("       Submit", "  ❯    Submit")
               .replace("Space to toggle", "Enter to confirm"))
        m = actions.parse_pane_menu(cap)
        self.assertTrue(m["multi"])
        self.assertEqual(m["prompt"], "Which colors?")
        self.assertEqual(len(m["options"]), 3)

    def test_long_question_drops_its_left_bar(self):
        cap = self.PICKER_2_1_339.replace("  Which colors?", "  │ Which colors?")
        self.assertEqual(actions.parse_pane_menu(cap)["prompt"], "Which colors?")

    def test_question_tabs_2_1_339(self):
        cap = (
            "────────────────────────────────────────\n"
            "  Ask  Size   Pets   Submit\n"
            "  Which size?\n"
            "  ❯ 1. Small\n"
            "       A small size.\n"
            "    2. Large\n"
            "       A large size.\n"
            "    3. Type something else\n\n"
            "  ↑/↓ to navigate · ←/→ to switch · Enter to select · Esc to cancel\n"
        )
        m = actions.parse_pane_menu(cap)
        self.assertFalse(m["multi"])
        self.assertEqual(m["prompt"], "Which size?")
        self.assertEqual([o["label"] for o in m["options"]],
                         ["Small", "Large", "Type something else"])

    def test_non_menu_output_returns_none(self):
        self.assertIsNone(actions.parse_pane_menu("hello\n1. a list\n2. another\nnormal"))
        self.assertIsNone(actions.parse_pane_menu(""))


def _pane_dialog(text, pane="%9", ok=True):
    """pane_dialog for a card whose pane (`pane`; None for no pane) captures as
    `text` (`ok`=False: the capture failed)."""
    with mock.patch.object(actions.tmux, "pane_for_tty", return_value=pane), \
         mock.patch.object(actions.tmux, "capture_pane",
                           return_value={"ok": ok, "text": text}):
        return actions.pane_dialog("/dev/pts/9")


# Both as 2.1.356 draws them.
_MODEL_DIALOG_2_1_356 = """\
  Select model
  Your pick is the default for new sessions. For other models, use --model.

    1.  Default (recommended)  Opus 5.6 · For complex work and everyday tasks
  ❯ 2.  Haiku 5.5 ✔            Fastest for quick answers

  ↑/↓ to navigate · s to use this session only · enter to save · esc to cancel
"""
_PERMISSION_2_1_356 = """\
 Bash command
 Create empty file probe_file.txt

 Do you want to proceed?
 ❯ 1. Yes
   2. No

 tab to amend · ctrl+x r to report unwanted prompt · esc to cancel
"""


class LowerCaseHintTests(unittest.TestCase):
    def test_the_footer_is_not_the_last_options_detail(self):
        self.assertEqual(actions.parse_pane_menu(_PERMISSION_2_1_356)["options"],
                         [{"num": 1, "label": "Yes"}, {"num": 2, "label": "No"}])

    def test_the_model_dialog_asks_nothing(self):
        self.assertIsNone(actions.parse_pane_menu(_MODEL_DIALOG_2_1_356))
        self.assertFalse(actions._menu_markers_present(_MODEL_DIALOG_2_1_356))

    def test_a_quoted_model_dialog_does_not_hide_a_prompt(self):
        quoted = "● Bash(cat model.txt)\n" + _MODEL_DIALOG_2_1_356 + _PERMISSION_2_1_356
        self.assertTrue(actions._menu_markers_present(quoted))


class PaneMenuActiveTests(unittest.TestCase):
    """pane_dialog's `menu`: pane-level ground truth for whether a session's
    "waiting / dialog open" registry status is actionable. Claude writes
    waitingFor="dialog open" for ANY overlay — including the /goal panel,
    which has nothing to answer — so the dashboard must verify the pane."""

    GOAL_OVERLAY = (
        "──────────────\n"
        "  Goal\n\n"
        "  No goal set\n"
        "  /goal <condition> to set one\n\n"
        "  Esc to dismiss\n"
        "──────────────\n"
        "❯ \n"
        "  ⏵⏵ bypass permissions on (shift+tab to cycle) · esc to interrupt"
    )
    PERMISSION = (
        "Bash(rm x)\nDo you want to proceed?\n"
        "❯ 1. Yes\n  2. No, and tell Claude what to do differently (esc)"
    )
    PICKER = (
        "Which one?\n❯ 1. A\n  2. B\n"
        "Enter to select · ↑/↓ to navigate · Esc to cancel"
    )
    RESUME_PICKER = (
        "  This session is 4h 25m old and 264.3k tokens.\n\n"
        "  ❯ 1. Resume from summary (recommended)\n"
        "    2. Resume full session as-is\n"
        "    3. Don't ask me again\n\n"
        "  Enter to confirm · Esc to cancel"
    )

    def _run(self, text, pane="%9", ok=True):
        d = _pane_dialog(text, pane, ok)
        return d and d["menu"]

    def test_goal_overlay_is_not_an_active_menu(self):
        self.assertIs(self._run(self.GOAL_OVERLAY), False)

    def test_permission_prompt_is_active(self):
        self.assertIs(self._run(self.PERMISSION), True)

    def test_question_picker_is_active(self):
        self.assertIs(self._run(self.PICKER), True)

    def test_multiselect_picker_2_1_339_is_active(self):
        self.assertIs(self._run(ParsePaneMenuTests.PICKER_2_1_339), True)

    def test_resume_summary_picker_is_active(self):
        self.assertIs(self._run(self.RESUME_PICKER), True)

    def test_quoted_menus_above_or_inside_composer_do_not_block_send(self):
        for quoted in (self.PERMISSION, self.PICKER, self.RESUME_PICKER,
                       "Ready to submit your answers\n1. Submit\n2. Cancel"):
            for draft in ("", "Explain ↑/↓ to navigate\n  and Enter to confirm"):
                with self.subTest(quoted=quoted, draft=draft):
                    screen = (quoted + "\n──────────────── card-name ─\n❯ "
                              + draft + "\n────────────────\n"
                              "  ⏵⏵ bypass permissions on\n")
                    self.assertIs(self._run(screen), False)
                    self.assertIsNone(actions.parse_pane_menu(screen))
                    with _pane(screen) as p:
                        self.assertIsNone(actions.get_pane_menu(p.card))
                        r = actions.send_prompt(p.card, "hello")
                    self.assertTrue(r["ok"], r)
                    p.send_text.assert_called_once()
                    self.assertNotIn(("Escape",), p.sent)

    def test_live_menu_below_old_composer_still_blocks(self):
        screen = (self.PICKER + "\n────────────────\n❯ old draft\n"
                  "────────────────\n" + self.PERMISSION)
        self.assertIs(self._run(screen), True)
        self.assertEqual(actions.parse_pane_menu(screen)["kind"], "permission")
        self.assertEqual(actions._diagnose_blocker(screen)["label"],
                         "a permission/choice menu")

    def test_no_tty_is_unknown(self):
        self.assertIsNone(actions.pane_dialog(None))

    def test_no_pane_is_unknown(self):
        self.assertIsNone(self._run(self.GOAL_OVERLAY, pane=None))

    def test_failed_capture_is_unknown(self):
        self.assertIsNone(self._run(self.GOAL_OVERLAY, ok=False))


# A real capture of Claude's /model dialog (v2.1.209), cursor on the session's
# current model — Sonnet here, which is exactly why the row to reach can't be
# found by a fixed number of keypresses.
MODEL_DIALOG = """\
❯ /model
  Select model
  Switch between Claude models. Your pick becomes the default for new sessions.
    1. Default (recommended)  Opus 4.8 with 1M context · Best for everyday, complex tasks
    2. Opus                   Opus 4.8 with 1M context · Best for everyday, complex tasks
    3. Fable                  Fable 5 · Most capable for your hardest and longest-running tasks
  ❯ 4. Sonnet ✔               Sonnet 5 · Efficient for routine tasks
    5. Haiku                  Haiku 4.5 · Fastest for quick answers
  ● High effort (default) ←/→ to adjust
  Enter to set as default · s to use this session only · Esc to cancel
"""


# The same dialog in an 80x24 pane (v2.1.259) — the size the board's sessions
# actually run at. The list becomes a scrolling window: Default is off the top,
# the boundary rows carry ↑/↓ where the cursor would go, and what didn't fit is
# folded into "… +N model".
MODEL_DIALOG_SCROLLED = """\
  Select model
  Switch between Claude models. Your pick becomes the default for new
  sessions. For other/previous model names, specify with --model.

  ↑ 2. Opus (1M context)      Opus 5 with 1M context · Best for everyday,
                              complex tasks
    3. Fable                  Fable 5.1 · Most capable for your hardest and
                              longest-running tasks
    4. Sonnet                 Sonnet 5 · Efficient for routine tasks
    5. Haiku                  Haiku 4.5 · Fastest for quick answers
  ❯ 6. Opus ✔                 Opus 5 · Best for everyday, complex tasks
     … +1 model

  ◉ xHigh effort ←/→ to adjust

  Enter to set as default · s to use this session only · Esc to cancel
"""


# v2.1.358, cursor on the row that folds the older models away: no number, and a
# footer without either key that commits.
MODEL_DIALOG_ON_FOLD = """\
❯ /model
────────────────────────────────────────────────────────────────────────────────
  Select model
  Your pick is the default for new sessions. For other models, use --model.

    1.  Default (recommended)  Opus 5.6 · For complex work and everyday tasks
    2.  Opus 5.6 ✔             For complex work and everyday tasks
    3.  Fable 5.2              For your toughest challenges
    4.  Sonnet 5.6             Most efficient for simpler tasks
    5.  Haiku 5.5              Fastest for quick answers
  ❯ ▸   More models

  ↑/↓ to navigate · enter to expand · esc to cancel
"""
# v2.1.353, cursor on a model that version cannot run: "s" does nothing here.
MODEL_DIALOG_ON_UNSUPPORTED = """\
  Select model
  Your pick is the default for new sessions. For other models, use --model.

    1.  Default (recommended)  Opus 5.5 · For complex work and everyday tasks
    2.  Fable 5.2              For your toughest challenges
    3.  Haiku 5.5 ✔            Fastest for quick answers
  ❯ 4.  Opus 5.6               Not supported in this version of Claude Code
    5.  Sonnet 5.6             Not supported in this version of Claude Code
    ▸   More models

  ↑/↓ to navigate · esc to cancel
"""


class ModelDialogParseTests(unittest.TestCase):
    def test_a_row_that_cannot_be_committed_is_still_the_open_dialog(self):
        # Read as closed, it left the session parked on the dialog, switch "ok".
        for screen in (MODEL_DIALOG_ON_FOLD, MODEL_DIALOG_ON_UNSUPPORTED,
                       MODEL_DIALOG_ON_UNSUPPORTED.replace("esc to", "Esc to")):  # 2.1.339
            self.assertFalse(actions._model_dialogs_closed(screen))
            self.assertEqual(actions._diagnose_blocker(screen),
                             {"label": "a /model dialog", "warn": False})
            self.assertFalse(_pane_dialog(screen)["menu"])

    def test_the_dialog_stands_on_the_composer_mid_turn(self):
        rule = "─" * 80
        for footer in ("  ↑/↓ to navigate · s to use this session only · enter to save · esc to cancel",
                       "  ↑/↓ to navigate · s to use this session only · enter to save · esc\n  to cancel",
                       "  ↑/↓ to navigate · enter to expand · esc to cancel"):
            self.assertFalse(actions._model_dialogs_closed(
                f"  Select model\n{footer}\n{rule}\n❯ \n{rule}\n  ⏵⏵ bypass permissions on\n"))
            # A reply that quotes the footer is not the dialog.
            self.assertTrue(actions._model_dialogs_closed(
                f"● It reads:\n{footer}\n\n✻ Cooked for 2s\n{rule}\n❯ \n{rule}\n"))

    def test_the_fold_is_a_place_for_the_cursor_not_a_model(self):
        rows, cursor = actions._model_dialog_rows(MODEL_DIALOG_ON_FOLD)
        self.assertEqual([n for n, _ in rows], [1, 2, 3, 4, 5])
        self.assertEqual(cursor, actions._MODEL_FOLD_ROW)

    def test_rows_and_cursor(self):
        rows, cursor = actions._model_dialog_rows(MODEL_DIALOG)
        self.assertEqual(
            rows,
            [(1, "Default (recommended)"), (2, "Opus"), (3, "Fable"),
             (4, "Sonnet"), (5, "Haiku")],
        )
        self.assertEqual(cursor, 4)

    def test_no_cursor_when_dialog_absent(self):
        rows, cursor = actions._model_dialog_rows("no dialog here\n")
        self.assertEqual(rows, [])
        self.assertEqual(cursor, 0)

    def test_scroll_marker_rows_are_rows(self):
        # ↑/↓ sit in the cursor's column. Reading them as anything but a row is
        # how the row under the fold went missing from the offered list.
        rows, cursor = actions._model_dialog_rows(MODEL_DIALOG_SCROLLED)
        self.assertEqual(
            rows,
            [(2, "Opus (1M context)"), (3, "Fable"), (4, "Sonnet"),
             (5, "Haiku"), (6, "Opus")],
        )
        self.assertEqual(cursor, 6)

    def test_fold_counter_is_not_a_row(self):
        rows, _ = actions._model_dialog_rows("     … +4 models\n")
        self.assertEqual(rows, [])


class PickModelRowTests(unittest.TestCase):
    """"Opus" is two rows — a 1M one and a bare one — and the dropdown's Opus means
    the 1M row, so the alias has to pick between them."""

    _ROWS = {1: "Default (recommended)", 2: "Opus (1M context)", 3: "Fable",
             4: "Sonnet", 5: "Haiku", 6: "Opus"}

    def test_the_1m_row_wins_over_the_bare_one(self):
        self.assertEqual(actions._pick_model_row(self._ROWS, "opus"), 2)

    def test_each_dropdown_family_reaches_its_row(self):
        # static/index.html claudeModels: Opus is covered above.
        for alias, row in (("fable", 3), ("sonnet", 4), ("haiku", 5)):
            self.assertEqual(actions._pick_model_row(self._ROWS, alias), row, alias)

    def test_first_word_is_the_fallback(self):
        # Nothing is named bare "Default" — the fallback is the only way in.
        self.assertEqual(actions._pick_model_row(self._ROWS, "default"), 1)

    def test_bare_row_when_the_family_has_no_1m_one(self):
        rows = {n: name for n, name in self._ROWS.items() if n != 2}
        self.assertEqual(actions._pick_model_row(rows, "opus"), 6)

    def test_absent_model_is_zero(self):
        self.assertEqual(actions._pick_model_row(self._ROWS, "gpt5"), 0)


class SwitchModelTests(unittest.TestCase):
    """switch_model drives the dialog by keypress, so the tests assert on the keys
    it sends — Enter would save the pick as the user's default, "s" must not."""

    _LOG = sessions.PROJECTS_DIR / "-tmp-proj" / "sess.jsonl"

    def setUp(self):
        self._LOG.unlink(missing_ok=True)

    @contextlib.contextmanager
    def _model_sent(self, *screens):
        """A pane showing `screens`, where sending "/model" always succeeds."""
        with _pane(*screens, window=_fake_window("/dev/pts/9", session_id="sess"),
                   pane="%1") as p, \
             mock.patch.object(actions, "_send_prompt_to", return_value={"ok": True}) as sp:
            p.send_prompt = sp
            yield p

    def _drive(self, alias, cursor_start=4, rows=5, names=None, window=None,
               confirm=False, confirm_cursor=1, confirm_sticks=False,
               redraw=0.0, fold=False, inert=(), commits=None, says="now",
               reopens=True, asks=False):
        """Fake a dialog whose cursor wraps 1..rows and moves on each Down.

        `window` caps how many rows the dialog draws at once, the way Claude does
        in a short pane: the rest is folded behind "… +N models" and the boundary
        rows carry ↑/↓ in the cursor's column. Left None the whole list is drawn.

        `confirm` adds the second dialog Claude raises when the switch happens
        mid-conversation ("Switch model?" — the cached history has to be re-read).
        It carries none of the picker's footer, so a fix that only watches for the
        footer to vanish will call the switch done while the session sits on it.
        Escape backs out of it to the picker, not to the prompt.

        A key acts at once but shows `redraw` seconds later, as on a loaded machine.
        `fold` ends the list on the "More models" row, where "s" does nothing, as on
        the `inert` rows.
        A commit sets the row the cursor is on, or `commits` whatever the cursor
        says, and Claude prints that row's name to the transcript: `says` "now", or
        "" while it holds the line back mid-turn. "/model" opens the dialog on the
        model the session is on, ticked; the second time only if `reopens`. `asks`
        has the running turn raise a permission prompt right after the commit, and
        state["denied"] tells whether an Escape hit it.
        """
        names = (names or ["Default", "Opus", "Fable", "Sonnet", "Haiku"])[:rows]
        stops = rows + fold
        state = {"cursor": cursor_start, "screen": "closed", "on": cursor_start,
                 "confirm_cursor": confirm_cursor, "opened": 0, "denied": False}

        def render():
            if state["screen"] == "closed":
                return "❯ \n"
            if state["screen"] == "permission":
                return "  Do you want to proceed?\n  ❯ 1. Yes\n    2. No\n"
            if state["screen"] == "confirm":
                lines = [
                    "  Switch model?",
                    "  This conversation is cached for the current model. Switching to Fable 5",
                    "  means the full history gets re-read on your next message.",
                ]
                for i, name in enumerate(["Yes, switch to Fable 5", "No, go back"], 1):
                    mark = "❯ " if i == state["confirm_cursor"] else "  "
                    lines.append(f"  {mark}{i}. {name}")
                return "\n".join(lines) + "\n"
            span = min(window or rows, rows)
            lo = min(max(1, state["cursor"] - span // 2), rows - span + 1)
            hi = lo + span - 1
            lines = ["  Select model"]
            for i in range(lo, hi + 1):
                if i == state["cursor"]:
                    mark = "❯ "
                elif i == lo and lo > 1:
                    mark = "↑ "
                elif i == hi and hi < rows:
                    mark = "↓ "
                else:
                    mark = "  "
                tick = " ✔" if i == state["on"] and "✔" not in names[i - 1] else ""
                lines.append(f"  {mark}{i}. {names[i - 1]}{tick}   blurb")
            if span < rows:
                lines.append(f"     … +{rows - span} models")
            on_fold = state["cursor"] > rows
            if fold:
                lines.append(f"  {'❯' if on_fold else ' '} ▸   More models")
            lines.append("  ↑/↓ to navigate · enter to expand · esc to cancel" if on_fold else
                         "  ↑/↓ to navigate · esc to cancel" if state["cursor"] in inert else
                         "  Enter to set as default · s to use this session only · Esc to cancel")
            return "\n".join(lines) + "\n"

        drawn = [(0.0, render())]  # (when it shows, screen)

        def draw():
            drawn.append((actions.time.time() + redraw, render()))

        def capture(pane, scrollback=0):
            now = actions.time.time()
            return {"ok": True, "text": [text for at, text in drawn if at <= now][-1]}

        def commit():
            state["screen"] = "permission" if asks else "closed"
            state["on"] = commits or state["cursor"]
            if says == "now":
                name = names[state["on"] - 1].removesuffix(" ✔")
                if name.startswith("Default"):
                    name = "Opus 5.6 (default)"
                write_jsonl([user_row(
                    f"<local-command-stdout>Set model to `{name}` for this session only"
                    "</local-command-stdout>", "2026-12-25T12:03:46Z")], self._LOG)

        sent = []

        def send_keys(pane, *keys):
            sent.extend(keys)
            for k in keys:
                if state["screen"] == "confirm":
                    if k == "Down":
                        state["confirm_cursor"] = state["confirm_cursor"] % 2 + 1
                    elif k == "Enter":
                        if state["confirm_cursor"] == 1 and not confirm_sticks:
                            commit()
                    elif k == "Escape":
                        state["screen"] = "picker"
                elif state["screen"] == "picker":
                    if k == "Down":
                        state["cursor"] = state["cursor"] % stops + 1
                    elif k == "s" and state["cursor"] <= rows and state["cursor"] not in inert:
                        if confirm:
                            state["screen"] = "confirm"
                        else:
                            commit()
                    elif k == "Escape":
                        state["screen"] = "closed"
                draw()
            return {"ok": True}

        def send_prompt(w, pane, text):
            state["opened"] += 1
            if state["screen"] == "permission":  # what a send does to any overlay
                state["denied"], state["screen"] = True, "closed"
            if state["opened"] == 1 or reopens:
                state["screen"], state["cursor"] = "picker", state["on"]
                draw()
            return {"ok": True}

        with self._model_sent() as p:
            p.capture_pane.side_effect = capture
            p.send_keys.side_effect = send_keys
            p.send_prompt.side_effect = send_prompt
            r = actions.switch_model(p.card, alias)
        return r, sent, state

    def test_a_cursor_drawn_late_still_commits_the_row_asked_for(self):
        # Seen live on 2026-12-25: a screen one Down behind read as "on Opus", and
        # "s" landed on the row under it. The session ran Fable, the switch "ok".
        for start in range(1, 6):
            for redraw in (0.15, 0.3, 1.0):
                with self.subTest(start=start, redraw=redraw):
                    r, _, state = self._drive("opus", cursor_start=start, redraw=redraw)
                    self.assertEqual((state["on"], state["screen"]), (2, "closed"), r)
                    self.assertTrue(r["ok"], r)

    def test_the_answer_is_the_model_claude_names(self):
        r, _, state = self._drive("opus", commits=3)
        self.assertFalse(r["ok"], r)
        self.assertIn("Fable", r["error"])
        self.assertEqual(state["screen"], "closed")

    def test_mid_turn_the_tick_answers(self):
        # Claude prints "Set model to …" only when the turn ends.
        r, sent, state = self._drive("opus", says="", redraw=0.3)
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["model"], "Opus")
        # A second Escape would land on the composer and interrupt the turn.
        self.assertEqual(sent.count("Escape"), 1)
        self.assertEqual(state["screen"], "closed")
        r, _, _ = self._drive("opus", says="", commits=3)
        self.assertFalse(r["ok"], r)
        self.assertIn("Fable", r["error"])

    def test_no_word_from_claude_is_not_a_switch(self):
        r, _, _ = self._drive("opus", says="", reopens=False)
        self.assertFalse(r["ok"], r)
        self.assertIn("did not say", r["error"])

    def test_a_line_from_an_earlier_switch_is_not_this_ones(self):
        write_jsonl([user_row("<local-command-stdout>Set model to `Opus` for this session "
                              "only</local-command-stdout>", "2026-12-25T12:00:00Z")], self._LOG)
        r, _, _ = self._drive("opus", says="", commits=3)
        self.assertFalse(r["ok"], r)

    def test_the_survey_goes_past_the_fold(self):
        # From Haiku, Down reaches the fold before the rows a short pane hides.
        r, _, state = self._drive("fable", cursor_start=5, window=2, fold=True)
        self.assertTrue(r["ok"], r)
        self.assertEqual(state["on"], 3)

    def test_a_row_that_does_not_commit_is_a_failure(self):
        r, _, state = self._drive("opus", inert=(2,))
        self.assertFalse(r["ok"], r)
        self.assertEqual((state["on"], state["screen"]), (4, "closed"))

    def test_the_default_row_goes_by_the_model_it_stands_for(self):
        r, _, state = self._drive("default")
        self.assertEqual(r, {"ok": True, "model": "Default"})
        self.assertEqual(state["opened"], 1)  # the line was enough
        r, _, _ = self._drive("default", commits=2)
        self.assertFalse(r["ok"], r)

    def test_checking_the_switch_does_not_answer_a_permission_prompt(self):
        r, sent, state = self._drive("opus", says="", asks=True)
        self.assertFalse(r["ok"], r)
        self.assertFalse(state["denied"])
        self.assertNotIn("Escape", sent)

    def test_commits_with_s_not_enter(self):
        r, sent, _ = self._drive("fable")
        self.assertTrue(r["ok"], r)
        # The dialog's row name, not the alias that was asked for.
        self.assertEqual(r["model"], "Fable")
        self.assertEqual(sent[-1], "s")
        self.assertNotIn("Enter", sent)

    def test_wraps_around_to_reach_target(self):
        # Cursor starts on Sonnet (4); Fable (3) is reachable only by wrapping.
        # Two laps: 5 Downs to survey the list back to where it started, then 4
        # more to step onto Fable.
        _, sent, state = self._drive("fable", cursor_start=4)
        self.assertEqual(sent.count("Down"), 5 + 4)
        self.assertEqual(state["cursor"], 3)

    def test_survey_leaves_the_cursor_where_it_found_it(self):
        # Already on Sonnet: the survey lap still runs — it is the only way to
        # read the folded rows — but it comes back around and commits in place.
        _, sent, state = self._drive("sonnet", cursor_start=4)
        self.assertEqual(sent, ["Down"] * 5 + ["s"])
        self.assertEqual(state["cursor"], 4)

    def test_unknown_alias_escapes_the_dialog(self):
        r, sent, _ = self._drive("gpt5")
        self.assertFalse(r["ok"])
        self.assertIn("not in the /model dialog", r["error"])
        self.assertEqual(sent, ["Down"] * 5 + ["Escape"])
        self.assertNotIn("s", sent)

    def test_reaches_a_model_folded_out_of_view(self):
        # The regression: in an 80x24 pane the picker draws two rows and folds the
        # rest, so Fable is nowhere on the capture the dialog opens with. Reading
        # the target off that one capture is what reported Fable as not offered.
        r, sent, state = self._drive("fable", cursor_start=1, window=2)
        self.assertTrue(r["ok"], r)
        self.assertEqual(state["cursor"], 3)
        self.assertEqual(sent[-1], "s")

    def test_offered_list_names_the_folded_rows_too(self):
        # A model that really isn't there has to say so against the whole list,
        # not against the two rows that happened to be on screen.
        r, _, _ = self._drive("gpt5", cursor_start=1, window=2)
        self.assertFalse(r["ok"])
        for name in ("Default", "Opus", "Fable", "Sonnet", "Haiku"):
            self.assertIn(name, r["error"])

    def test_opus_lands_on_the_1m_row_not_the_bare_one(self):
        # A session on plain Opus gets its own row below the 1M one, and both
        # answer to "opus". The dropdown's Opus is the 1M row either way.
        r, _, state = self._drive(
            "opus", cursor_start=3, rows=6,
            names=["Default (recommended)", "Opus (1M context)", "Fable",
                   "Sonnet", "Haiku", "Opus ✔"])
        self.assertEqual(state["cursor"], 2)
        # Which width was committed is unreadable anywhere else, so the answer
        # has to name the row rather than echo "opus" back.
        self.assertEqual(r["model"], "Opus (1M context)")

    def test_confirms_the_cached_history_dialog(self):
        # Mid-conversation, "s" raises a second dialog instead of closing. The
        # switch isn't real until that one is answered Yes.
        r, sent, state = self._drive("fable", confirm=True)
        self.assertTrue(r["ok"], r)
        self.assertEqual(state["screen"], "closed")
        self.assertEqual(sent[-2:], ["s", "Enter"])

    def test_confirm_enter_lands_on_yes_not_whatever_is_highlighted(self):
        # Cursor parked on "No, go back": Enter must not be pressed until it's moved.
        r, sent, state = self._drive("fable", confirm=True, confirm_cursor=2)
        self.assertTrue(r["ok"], r)
        self.assertEqual(state["screen"], "closed")
        self.assertEqual(sent[-3:], ["s", "Down", "Enter"])

    def test_confirm_that_never_closes_escapes_out_of_both_dialogs(self):
        # The give-up path waits out the whole _MODEL_DIALOG_WAIT — on _pane's
        # clock, which only moves when the code sleeps.
        r, sent, state = self._drive("fable", confirm=True, confirm_sticks=True)
        self.assertFalse(r["ok"])
        self.assertIn("confirm", r["error"].lower())
        # One Escape only backs out to the picker — the session is left on an open
        # modal unless we keep going until the pane is clean.
        self.assertEqual(state["screen"], "closed")

    def test_dialog_that_opens_after_the_wait_is_escaped(self):
        # A slow pane paints the dialog a beat after the wait gave up on it. The
        # error went back and the session stayed parked on the open modal — the
        # one path out of switch_model that didn't escape.
        state = {"screen": "prompt"}

        def capture(pane, scrollback=0):
            now = actions.time.time()
            # The wait's own deadline, computed the way it computes it.
            state.setdefault("gives_up", now + actions._MODEL_DIALOG_WAIT)
            if state["screen"] == "prompt" and now >= state["gives_up"]:
                state["screen"] = "dialog"
            return {"ok": True, "text": MODEL_DIALOG if state["screen"] == "dialog" else "❯ /model\n"}

        def send_keys(pane, *keys):
            if "Escape" in keys:
                state["screen"] = "closed"
            return {"ok": True}

        with self._model_sent() as p:
            p.capture_pane.side_effect = capture
            p.send_keys.side_effect = send_keys
            r = actions.switch_model(p.card, "fable")
        self.assertFalse(r["ok"])
        self.assertIn("never opened", r["error"])
        p.send_keys.assert_called_once_with("%1", "Escape")
        self.assertEqual(state["screen"], "closed")

    def test_dialog_that_never_opens_gets_no_keys(self):
        with self._model_sent("❯ /model\n") as p:
            r = actions.switch_model(p.card, "fable")
        self.assertIn("never opened", r["error"])
        p.send_keys.assert_not_called()

    def test_codex_takes_the_codex_path(self):
        # The Claude alias rules don't apply: "gpt-5.6-sol" is not alnum, and the
        # codex driver is what answers (here: rejected before any key, no tty).
        r = actions.switch_model(_fake_window(None, platform="codex"), "gpt-5.6-sol")
        self.assertFalse(r["ok"])
        self.assertIn("no tty", r["error"])


# Codex's composer status line, idle and mid-turn, plus the two things near it
# that are NOT the status line: the startup banner box (it names the model too,
# in a different shape) and the /model picker.
CODEX_STATUS_IDLE = """\
• Model changed to gpt-6-astra high
› Ask Codex to do anything
  gpt-6-astra high · /tmp/claude-1000/-home-u-work-myproject/68473c29-b8ca-4346-bc…
"""
CODEX_STATUS_BUSY = """\
› Ask Codex to do anything
  gpt-6-astra medium · /home/u/work/qwen3… Pursuing goal (1m)
"""
CODEX_BANNER_BOX = """\
│ >_ OpenAI Codex (v0.153.4)                          │
│ model:     gpt-6-astra medium   /model to change    │
│ directory: /tmp/claude-1000/…/scratchpad/codexprobe │
"""
CODEX_MODEL_PICKER = """\
  Select Model and Effort
  Access legacy models by running codex -m <model_name> or in your config.toml

  1. gpt-6-astra (default)   Frontier intelligence for the most demanding work.
  2. gpt-5.6-sol             Older coding model for complex work.
  3. gpt-5.6-terra           Older balanced model for straightforward work.
› 4. gpt-5.6-luna (current)  Older fast and efficient model.
  5. gpt-5.5                 Legacy coding model.

  Press enter to confirm or esc to go back
"""
CODEX_EFFORT_PICKER = """\
  Select Reasoning Level for gpt-6-astra
  1. Low                         Fast responses with lighter reasoning
› 2. Medium (default) (current)  Balances speed and reasoning depth for everyday tasks
  3. High                        Greater reasoning depth for complex problems
  4. Extra high                  Extra high reasoning depth for complex problems
  5. More reasoning…             Max and Ultra consume usage limits faster
  Press enter to confirm or esc to go back
"""


class CodexStatusModelTests(unittest.TestCase):
    def test_idle_status_line(self):
        self.assertEqual(actions.codex_status_model(CODEX_STATUS_IDLE), "gpt-6-astra high")

    def test_busy_status_line_carries_the_elapsed_tag(self):
        self.assertEqual(actions.codex_status_model(CODEX_STATUS_BUSY), "gpt-6-astra medium")

    def test_last_status_line_wins(self):
        # A switch reprints the line; the readout is the newest one.
        text = CODEX_STATUS_BUSY + CODEX_STATUS_IDLE
        self.assertEqual(actions.codex_status_model(text), "gpt-6-astra high")

    def test_display_name_is_read_in_the_ids_case(self):
        # 0.160.0's status line names the model as "GPT-6-Astra"; the card's
        # select and the rollout label say "gpt-6-astra".
        text = "› Ask Codex to do anything\n  GPT-6-Astra high · /tmp/proj\n"
        self.assertEqual(actions.codex_status_model(text), "gpt-6-astra high")

    def test_banner_box_and_pickers_are_not_the_status_line(self):
        for text in (CODEX_BANNER_BOX, CODEX_MODEL_PICKER, CODEX_EFFORT_PICKER, "",
                     fixture_text("codex_trust_prompt.txt")):
            self.assertEqual(actions.codex_status_model(text), "", text[:30])


class CodexPickerParseTests(unittest.TestCase):
    def test_model_picker_rows_cursor_and_current(self):
        rows, cursor, current = actions._codex_picker(CODEX_MODEL_PICKER, actions._CODEX_MODEL_PICKER_HEAD)
        self.assertEqual(rows, [(1, "gpt-6-astra"), (2, "gpt-5.6-sol"), (3, "gpt-5.6-terra"),
                                (4, "gpt-5.6-luna"), (5, "gpt-5.5")])
        self.assertEqual((cursor, current), (4, 4))

    def test_effort_picker_keeps_two_word_names_and_drops_tags(self):
        rows, cursor, current = actions._codex_picker(CODEX_EFFORT_PICKER, actions._CODEX_EFFORT_PICKER_HEAD)
        self.assertEqual([n for _, n in rows], ["Low", "Medium", "High", "Extra high", "More reasoning…"])
        self.assertEqual((cursor, current), (2, 2))

    def test_absent_picker_is_none(self):
        self.assertIsNone(actions._codex_picker(CODEX_STATUS_IDLE, actions._CODEX_MODEL_PICKER_HEAD))
        # The other picker's header doesn't stand in for this one.
        self.assertIsNone(actions._codex_picker(CODEX_EFFORT_PICKER, actions._CODEX_MODEL_PICKER_HEAD))

    def test_numbered_rows_above_the_header_are_not_rows(self):
        text = "› 1. Update now\n  2. Skip\n  3. Skip until next version\n" + CODEX_MODEL_PICKER
        rows, cursor, _ = actions._codex_picker(text, actions._CODEX_MODEL_PICKER_HEAD)
        self.assertEqual(rows[0], (1, "gpt-6-astra"))
        self.assertEqual(len(rows), 5)
        self.assertEqual(cursor, 4)


class SwitchCodexModelTests(unittest.TestCase):
    """The codex driver walks two pickers by keypress — three, through "More
    reasoning…" — and the fake below plays them all, with a wrapping cursor,
    the (current) tags the real ones carry, and, given `session_key`, 0.160.0's
    footer: "s session" under every row it commits, but "More reasoning…"."""

    _MODELS = ["gpt-6-astra", "gpt-5.6-sol", "gpt-5.6-terra", "gpt-5.6-luna", "gpt-5.5"]
    _EFFORTS = ["Low", "Medium", "High", "Extra high", "More reasoning…"]
    _ADVANCED = ["Max", "Ultra"]

    def _drive(self, model, effort, current=4, effort_cursor=2, close_sticks=False,
               session_key=False, advanced_current=2, opened_on="closed"):
        state = {"screen": opened_on, "cursor": advanced_current if opened_on == "advanced"
                 else current, "picks": []}
        rows = {"model": self._MODELS, "effort": self._EFFORTS, "advanced": self._ADVANCED}

        def picker(head, names, cursor, current_row):
            lines = [f"  {head}" + (" gpt-x" if head.endswith("for") else "")]
            for i, name in enumerate(names, 1):
                mark = "› " if i == cursor else "  "
                tag = " (current)" if i == current_row else ""
                lines.append(f"{mark}{i}. {name}{tag}  blurb")
            commits = state["screen"] != "model" and names[cursor - 1] != "More reasoning…"
            lines.append("  enter default · s session · esc back" if session_key and commits
                         else "  Press enter to confirm or esc to go back")
            return "\n".join(lines) + "\n"

        def capture(pane, scrollback=0):
            if state["screen"] == "model":
                text = "• an earlier turn\n" + picker(
                    actions._CODEX_MODEL_PICKER_HEAD, self._MODELS, state["cursor"], current)
            elif state["screen"] == "effort":
                text = picker(actions._CODEX_EFFORT_PICKER_HEAD, self._EFFORTS,
                              state["cursor"], effort_cursor)
            elif state["screen"] == "advanced":
                text = picker(actions._CODEX_ADVANCED_PICKER_HEAD, self._ADVANCED,
                              state["cursor"], advanced_current)
            else:
                text = CODEX_STATUS_IDLE
            return {"ok": True, "text": text}

        sent = []

        def commit(key):
            state["picks"].append((state["screen"], state["cursor"], key))
            if state["screen"] == "model":
                state["screen"], state["cursor"] = "effort", effort_cursor
            elif state["screen"] == "effort" and state["cursor"] == 5:
                state["screen"], state["cursor"] = "advanced", advanced_current
            elif not close_sticks:
                state["screen"] = "closed"

        def send_keys(pane, *keys):
            sent.extend(keys)
            for k in keys:
                if k == "Down" and state["screen"] in rows:
                    state["cursor"] = state["cursor"] % len(rows[state["screen"]]) + 1
                elif k == "Enter":
                    commit(k)
                elif k == "s" and session_key and state["screen"] in ("effort", "advanced"):
                    commit(k)
                elif k == "Escape":
                    state["screen"] = {"advanced": "effort", "effort": "model"}.get(
                        state["screen"], "closed")
            return {"ok": True}

        def send_prompt(w, pane, text):
            # Codex refuses a line while a picker covers its composer.
            if state["screen"] != "closed":
                return {"ok": False, "error": "send blocked: a picker is open on this pane"}
            state["screen"], state["cursor"] = "model", current
            return {"ok": True}

        with _pane(window=_fake_window("/dev/pts/9", platform="codex"), pane="%1") as p, \
             mock.patch.object(actions, "_send_prompt_to", side_effect=send_prompt) as sp:
            p.capture_pane.side_effect = capture
            p.send_keys.side_effect = send_keys
            r = actions.switch_model(p.card, model, effort)
        return r, sent, state, sp

    def test_model_and_effort(self):
        r, sent, state, sp = self._drive("gpt-5.6-sol", "high")
        self.assertTrue(r["ok"], r)
        sp.assert_called_once_with(mock.ANY, "%1", "/model")
        self.assertEqual(state["picks"], [("model", 2, "Enter"), ("effort", 3, "Enter")])
        self.assertEqual(r["model"], "gpt-5.6-sol high")
        self.assertFalse(r["session_only"])
        self.assertEqual(state["screen"], "closed")

    def test_commits_for_the_session_where_the_footer_offers_it(self):
        # Enter on such a row is "enter default": it saves to config.toml.
        r, sent, state, _ = self._drive("gpt-5.6-sol", "high", session_key=True)
        self.assertTrue(r["ok"], r)
        self.assertEqual(state["picks"], [("model", 2, "Enter"), ("effort", 3, "s")])
        self.assertTrue(r["session_only"])

    def test_effort_from_an_ultra_session(self):
        # Its effort picker opens on "More reasoning… (current)".
        r, _, state, _ = self._drive("", "xhigh", effort_cursor=5, session_key=True)
        self.assertTrue(r["ok"], r)
        self.assertEqual(state["picks"], [("model", 4, "Enter"), ("effort", 4, "s")])
        self.assertEqual(r["model"], "gpt-5.6-luna extra high")
        self.assertEqual(state["screen"], "closed")

    def test_an_ultra_sessions_own_model_keeps_ultra(self):
        # Its effort picker opens on "More reasoning… (current)", whose Enter
        # opens the picker holding Ultra.
        r, _, state, _ = self._drive("gpt-5.6-luna", "", effort_cursor=5, session_key=True)
        self.assertTrue(r["ok"], r)
        self.assertEqual(state["picks"], [("model", 4, "Enter"), ("effort", 5, "Enter"),
                                          ("advanced", 2, "s")])
        self.assertEqual(r["model"], "gpt-5.6-luna ultra")
        self.assertEqual(state["screen"], "closed")

    def test_a_picker_left_open_is_backed_out_of_first(self):
        # What a board that didn't know "Advanced Reasoning" left on the pane:
        # the /model send was refused for it.
        r, sent, state, sp = self._drive("", "xhigh", effort_cursor=5, session_key=True,
                                         opened_on="advanced")
        self.assertTrue(r["ok"], r)
        self.assertEqual(sent[:3], ["Escape", "Escape", "Escape"])
        sp.assert_called_once_with(mock.ANY, "%1", "/model")
        self.assertEqual(r["model"], "gpt-5.6-luna extra high")

    def test_wraps_down_to_a_row_above_the_cursor(self):
        # Cursor opens on luna (4); sol (2) is reached by wrapping: 4→5→1→2.
        _, sent, _, _ = self._drive("gpt-5.6-sol", "high")
        self.assertEqual(sent[:4], ["Down", "Down", "Down", "Enter"])

    def test_effort_only_keeps_the_current_model(self):
        r, _, state, _ = self._drive("", "xhigh")
        self.assertTrue(r["ok"], r)
        self.assertEqual(state["picks"], [("model", 4, "Enter"), ("effort", 4, "Enter")])
        self.assertEqual(r["model"], "gpt-5.6-luna extra high")

    def test_model_only_keeps_the_effort_the_picker_opens_on(self):
        r, sent, state, _ = self._drive("gpt-6-astra", "")
        self.assertTrue(r["ok"], r)
        self.assertEqual(state["picks"], [("model", 1, "Enter"), ("effort", 2, "Enter")])
        self.assertEqual(r["model"], "gpt-6-astra medium")
        # Nothing pressed in the effort picker but Enter.
        self.assertEqual(sent[sent.index("Enter") + 1:], ["Enter"])

    def test_absent_model_escapes_out(self):
        r, sent, state, _ = self._drive("gpt-9", "high")
        self.assertFalse(r["ok"])
        self.assertIn("not in the Codex model picker", r["error"])
        self.assertIn("gpt-5.6-sol", r["error"])
        self.assertEqual(state["screen"], "closed")
        self.assertNotIn("Enter", sent)

    def test_bad_effort_is_rejected_before_any_key(self):
        r, sent, _, sp = self._drive("gpt-6-astra", "ultra")
        self.assertFalse(r["ok"])
        self.assertIn("ultra", r["error"])
        self.assertEqual(sent, [])
        sp.assert_not_called()

    def test_nothing_to_switch(self):
        r, sent, _, _ = self._drive("", "")
        self.assertFalse(r["ok"])
        self.assertEqual(sent, [])

    def test_picker_that_never_closes_is_a_failure_and_escapes_out(self):
        r, _, state, _ = self._drive("gpt-6-astra", "high", close_sticks=True)
        self.assertFalse(r["ok"])
        self.assertIn("did not close", r["error"])
        self.assertEqual(state["screen"], "closed")


# Claude's first-run folder-trust prompt (v2.1.x), as captured from a pane. Its
# options carry no numbers and the cursor opens on "No, exit" — the two facts
# that make it unanswerable by the numbered-permission path.
_TRUST_PROMPT = (
    "\u2500" * 40 + "\n"
    " Accessing workspace:\n"
    " /tmp/proj\n"
    " Quick safety check: Is this a project you created or one you trust? (Like your\n"
    " own code, a well-known open source project, or work from your team). If not,\n"
    " take a moment to review what's in this folder first.\n"
    " Claude Code'll be able to read, edit, and execute files here.\n"
    " Security guide\n"
    " \u276f No, exit\n"
    "   Yes, I trust this folder\n"
    " Enter to confirm \u00b7 Esc to cancel"
)
# The same dialog after one Down: the cursor has moved onto the Yes row.
_TRUST_PROMPT_ON_YES = _TRUST_PROMPT.replace(
    " \u276f No, exit\n   Yes", "   No, exit\n \u276f Yes")


# Claude's Bypass Permissions warning (2.1.319, captured off a live pane): the
# other startup gate, raised by --dangerously-skip-permissions until the host
# has accepted it once. Same shape as the trust prompt — no numbers, cursor
# opening on "No, exit".
_BYPASS_WARNING = fixture_text("claude_bypass_warning.txt")
_BYPASS_WARNING_ON_YES = _BYPASS_WARNING.replace(
    "\u276f No, exit\n    Yes", "  No, exit\n  \u276f Yes")

# A session that captured another session's trust prompt in its own Bash
# output, then had its Rewind picker opened: every row of the dialog is on
# screen, but the pane's real dialog is the picker drawn below it.
_QUOTED_TRUST_PROMPT = (
    "\u25cf Bash(tmux -L probe capture-pane -p -t p | tail -12)\n"
    + "  \u23bf  " + _TRUST_PROMPT.replace("\n", "\n     ") + "\n"
    "\u25cf Bash(tmux -L probe send-keys -t p Down)\n"
    "  \u23bf  Interrupted \u00b7 What should Claude do instead?\n"
    + "\u2500" * 40 + "\n"
    "  Rewind\n"
    "  Restore the code and/or conversation to the point before\u2026\n"
    "  \u276f (current)\n"
    "  \u2191/\u2193 to navigate \u00b7 Enter to continue \u00b7 Esc to cancel\n"
)

# Each gate as it opens and after one Down, with the name and Yes row it has.
_GATES = (("trust prompt", _TRUST_PROMPT, _TRUST_PROMPT_ON_YES, "Yes, I trust this folder"),
          ("bypass warning", _BYPASS_WARNING, _BYPASS_WARNING_ON_YES, "Yes, I accept"))

# Claude's first-run setup on a host with no login (2.1.358): the theme step's
# options carry no numbers, the login step's do.
_SETUP_STEPS = tuple(fixture_text(f"claude_setup_{step}.txt") for step in ("theme", "login"))

# What Claude (2.1.354) raises over a running session once the host's login is
# another account's.
_ACCOUNT_CHANGED = fixture_text("claude_account_changed.txt")
# What its "Continue" rows ask next.
_ACCOUNT_CONFIRM = (
    "\u2500" * 40 + "\n"
    "  Continue this session as new@example.com (Example Team)?\n\n"
    "  Continuing this conversation in a new account shares its history, including\n"
    "  the files that Claude read, with that account.\n\n"
    "    Continue\n"
    "  \u276f Go Back\n\n"
    "  enter to confirm \u00b7 esc to cancel\n"
    + "\u2500" * 40 + "\n"
)

# Every screen only a person at the terminal can finish, with the name it has.
_BY_HAND = (*((patrol.FIRST_RUN_SETUP, step) for step in _SETUP_STEPS),
            (patrol.ACCOUNT_CHANGED, _ACCOUNT_CHANGED),
            (patrol.ACCOUNT_CHANGED, _ACCOUNT_CONFIRM))


class StartupGateTests(unittest.TestCase):
    """Claude's startup gates: recognizing them, and answering them by cursor.

    Every other dialog the board answers is a numbered list, so "approve" is the
    digit 1. These have no numbers — the digit lands on nothing and the card
    stays waiting — and Enter commits whatever the cursor is on, which starts on
    "No, exit". Both halves are load-bearing: reach the Yes row, and never press
    Enter without having read the cursor onto it.
    """

    def test_recognizes_each_gate(self):
        for gate, opened, on_yes, _ in _GATES:
            with self.subTest(gate):
                self.assertEqual(actions.gate_up(opened), gate)
                self.assertEqual(actions.gate_up(on_yes), gate)

    def test_recognizes_the_first_run_setup(self):
        for step in _SETUP_STEPS:
            self.assertEqual(actions.gate_up(step), patrol.FIRST_RUN_SETUP)
            self.assertEqual(actions.banner_model(step), "")
            # Quoted in a session's output.
            self.assertEqual(actions.gate_up("\u25cf Bash(claude)\n" + step + _LIVE_TEXT), "")

    def test_recognizes_a_changed_account(self):
        for screen in (_ACCOUNT_CHANGED, _ACCOUNT_CONFIRM):
            self.assertEqual(actions.gate_up(screen), patrol.ACCOUNT_CHANGED)
            # Quoted in a session's output, above its composer or its own picker.
            self.assertEqual(actions.gate_up(screen + _LIVE_TEXT), "")
            self.assertEqual(actions.gate_up(screen + _PICKER_TEXT), "")

    def test_other_screens_are_not_gates(self):
        self.assertEqual(actions.gate_up(_PICKER_TEXT), "")
        self.assertEqual(actions.gate_up(_LIVE_TEXT), "")
        # One label alone is a session that printed the words, not the dialog.
        self.assertEqual(actions.gate_up("I said: Yes, I trust this folder"), "")
        self.assertEqual(actions.gate_up("Yes, I accept"), "")
        # Both rows, quoted in a session's output above its own picker.
        self.assertEqual(actions.gate_up(_QUOTED_TRUST_PROMPT), "")

    def test_cursor_label_reads_the_selected_option(self):
        for gate, opened, on_yes, yes in _GATES:
            with self.subTest(gate):
                self.assertEqual(actions._gate_cursor_label(opened), "No, exit")
                self.assertEqual(actions._gate_cursor_label(on_yes), yes)

    def test_cursor_label_ignores_the_composer_prompt(self):
        # The composer and every queued message draw "\u276f " too; neither is an
        # option, and mistaking one for the cursor would commit the wrong row.
        self.assertEqual(actions._gate_cursor_label(_LIVE_TEXT), "")
        self.assertEqual(actions._gate_cursor_label("\u276f do the thing"), "")

    def test_steps_onto_yes_then_confirms(self):
        # Cursor on No, then on Yes after the Down, then the dialog is gone.
        for gate, opened, on_yes, yes in _GATES:
            with self.subTest(gate), _pane(opened, on_yes, _LIVE_TEXT) as p:
                r = actions.answer_gate("%0", gate)
                self.assertTrue(r["ok"])
                self.assertTrue(r["answered"])
                self.assertEqual(r["label"], yes)
                self.assertEqual(p.sent, [("Down",), ("Enter",)])

    def test_never_confirms_a_cursor_it_could_not_move(self):
        # A dialog whose cursor never reaches Yes must be left alone: Enter here
        # would commit "No, exit" and kill the session.
        for gate, opened, _, _ in _GATES:
            with self.subTest(gate), _pane(opened) as p:
                r = actions.answer_gate("%0", gate)
                self.assertFalse(r["ok"])
                self.assertNotIn(("Enter",), p.sent)

    def test_unreadable_pane_sends_nothing(self):
        with _pane() as p:
            p.capture_pane.side_effect = lambda *a, **k: {"ok": False}
            r = actions.answer_gate("%0", "trust prompt")
        self.assertFalse(r["ok"])
        p.send_keys.assert_not_called()

    def test_already_answered_gate_is_a_no_op(self):
        with _pane(_LIVE_TEXT) as p:
            r = actions.answer_gate("%0", "trust prompt")
        self.assertTrue(r["ok"])
        self.assertFalse(r["answered"])
        p.send_keys.assert_not_called()


class RespondPermissionRoutingTests(unittest.TestCase):
    """Which dialog is on screen decides how "approve" is delivered."""

    def _respond(self, *screens, choice="approve"):
        with _pane(*screens, window=_fake_window("/dev/pts/9"), pane="%0") as p:
            r = actions.respond_permission(p.card, choice)
        return r, p.sent

    def test_numbered_permission_still_gets_the_digit(self):
        r, sent = self._respond("Do you want to proceed?\n\u276f 1. Yes\n  2. No")
        self.assertTrue(r["ok"])
        self.assertEqual(sent, [("1",)])

    def test_gate_is_not_answered_with_a_digit(self):
        # The bug this guards: "1" is swallowed by a gate, so the card went on
        # reading "waiting for your input" no matter how often it was clicked.
        # Here the pane never leaves the gate, so the attempt fails — what
        # matters is that it never sent a digit that does nothing.
        for gate, opened, _, _ in _GATES:
            with self.subTest(gate):
                r, sent = self._respond(opened)
                self.assertFalse(r["ok"])
                self.assertNotIn(("1",), sent)

    def test_approve_answers_the_gate_on_screen(self):
        # The route reads the pane once to pick the gate, then answer_gate reads
        # it again before every key.
        for gate, opened, on_yes, _ in _GATES:
            with self.subTest(gate):
                r, sent = self._respond(opened, opened, on_yes, _LIVE_TEXT)
                self.assertTrue(r["answered"])
                self.assertEqual(r["choice"], "approve")
                self.assertEqual(sent, [("Down",), ("Enter",)])

    def test_a_gate_to_finish_by_hand_has_nothing_to_approve(self):
        for gate, screen in _BY_HAND:
            with self.subTest(gate):
                r, sent = self._respond(screen)
                self.assertFalse(r["ok"])
                self.assertEqual(sent, [])

    def test_deny_is_escape_on_a_gate(self):
        for gate, opened, _, _ in _GATES:
            with self.subTest(gate):
                r, sent = self._respond(opened, choice="deny")
                self.assertEqual(sent, [("Escape",)])


class PaneDialogTests(unittest.TestCase):
    """One capture, both facts the snapshot needs about an open dialog. (No tty,
    no pane and a failed capture are PaneMenuActiveTests'.)"""

    def test_a_gate_is_a_menu_and_names_itself(self):
        for gate, opened, _, _ in _GATES:
            with self.subTest(gate):
                self.assertEqual(_pane_dialog(opened), {"menu": True, "gate": gate})

    def test_a_gate_to_finish_by_hand_blocks(self):
        for gate, screen in _BY_HAND:
            with self.subTest(gate):
                self.assertEqual(_pane_dialog(screen), {"menu": True, "gate": gate})

    def test_other_picker_is_a_menu_but_not_a_gate(self):
        self.assertEqual(_pane_dialog(_PICKER_TEXT), {"menu": True, "gate": ""})

    def test_live_pane_has_no_dialog(self):
        self.assertEqual(_pane_dialog(_LIVE_TEXT), {"menu": False, "gate": ""})

    def test_a_quoted_gate_does_not_name_the_dialog(self):
        self.assertEqual(_pane_dialog(_QUOTED_TRUST_PROMPT), {"menu": True, "gate": ""})


class ConfirmTrustPromptTests(unittest.TestCase):
    """Answering the folder-trust prompt on a pane that was just launched.

    The pane is empty for the first moment, then shows either the prompt or a
    live composer. Both endings have to be cheap: a spawn into an already
    trusted directory must not sit through the whole attempt budget.
    """

    def _run(self, caps, default=_LIVE_TEXT, **kw):
        with _pane(*caps, then=default) as p:
            return actions.confirm_trust_prompt("%0", **kw), p.sent

    def test_answers_the_prompt_once_it_paints(self):
        # Two empty polls while Claude boots, then the dialog: cursor on "No,
        # exit" as it opens, on Yes after the Down, gone after the Enter. That
        # cursor row draws "❯" too, and must not read as a live composer.
        r, sent = self._run(["", "", _TRUST_PROMPT,
                             _TRUST_PROMPT, _TRUST_PROMPT_ON_YES, _LIVE_TEXT])
        self.assertTrue(r["answered"])
        self.assertEqual(r["reason"], "")
        self.assertEqual(sent, [("Down",), ("Enter",)])

    def test_settles_before_the_first_keypress(self):
        # Keys sent the instant the dialog paints are swallowed by a TUI that
        # has not armed its input handler yet — and the session exits on its own
        # some moments later. Nothing may be sent before that settle.
        order = []

        # Cursor already on Yes, and the dialog clears once the key lands — so
        # the run ends at the Enter instead of sitting out the confirm wait.
        screens = _screens(_TRUST_PROMPT_ON_YES, _TRUST_PROMPT_ON_YES, then=_LIVE_TEXT)

        def fake_capture(pane, **kw):
            order.append("capture")
            return screens(pane, **kw)

        with mock.patch.object(actions.tmux, "capture_pane", side_effect=fake_capture), \
             mock.patch.object(actions.tmux, "send_keys",
                               side_effect=lambda p, *k: (order.append("key"), {"ok": True})[1]), \
             mock.patch.object(actions.time, "sleep",
                               side_effect=lambda s: order.append(f"sleep{s}")):
            actions.confirm_trust_prompt("%0")
        self.assertIn(f"sleep{actions._DIALOG_ARM_SETTLE}", order)
        self.assertLess(order.index(f"sleep{actions._DIALOG_ARM_SETTLE}"),
                        order.index("key"))

    def test_half_painted_dialog_is_not_mistaken_for_a_composer(self):
        # The cursor row lands on screen a paint before the Yes row. That "❯" is
        # the composer marker; treating it as one here would leave the session
        # parked on the dialog — the exact stuck card this poll exists to stop.
        half = " \u276f No, exit\n"
        r, sent = self._run([half, _TRUST_PROMPT, _TRUST_PROMPT,
                             _TRUST_PROMPT_ON_YES, _LIVE_TEXT])
        self.assertTrue(r["answered"])
        self.assertEqual(sent, [("Down",), ("Enter",)])

    def test_already_trusted_directory_returns_immediately(self):
        r, sent = self._run([_LIVE_TEXT])
        self.assertFalse(r["answered"])
        self.assertEqual(r["reason"], "already trusted")
        self.assertEqual(sent, [])

    def test_budget_runs_out_without_sending_keys(self):
        # A pane that never paints anything: give up, quietly.
        r, sent = self._run([], default="", attempts=2)
        self.assertFalse(r["answered"])
        self.assertEqual(r["reason"], "no prompt")
        self.assertEqual(sent, [])

    def test_bypass_warning_is_left_for_the_user(self):
        # Accepting it writes a standing setting on the host; that is the user's
        # to give, from the card. The spawn neither answers it nor mistakes its
        # "\u276f No, exit" row for a composer.
        r, sent = self._run([], default=_BYPASS_WARNING, attempts=3)
        self.assertFalse(r["answered"])
        self.assertEqual(r["reason"], "no prompt")
        self.assertEqual(sent, [])

    def test_no_pane_is_a_no_op(self):
        self.assertEqual(actions.confirm_trust_prompt("")["reason"], "no pane")


_CODEX_TRUST = fixture_text("codex_trust_prompt.txt")
_CODEX_TRUST_ON_QUIT = (_CODEX_TRUST.replace("› 1. Trust", "  1. Trust")
                        .replace("  2. Quit", "› 2. Quit"))


class CodexTrustPromptTests(unittest.TestCase):
    """Codex's folder-trust prompt, on a pane a codex spawn just made: a
    numbered picker this time, where Esc and "2. Quit" both end the session."""

    def _run(self, caps, default=_CODEX_LIVE_TEXT, **kw):
        with _pane(*caps, then=default, window=_fake_window("/dev/pts/3", "codex")) as p:
            return actions.confirm_trust_prompt("%0", platform="codex", **kw), p.sent

    def test_recognized_by_its_rows(self):
        self.assertTrue(actions.codex_trust_prompt_up(_CODEX_TRUST))
        for text in (_CODEX_LIVE_TEXT, fixture_text("codex_daemon_mismatch.txt"),
                     "  Trust this folder? Codex can read\n"):  # rows not painted yet
            self.assertFalse(actions.codex_trust_prompt_up(text), text[:40])

    def test_answers_with_trust_and_continue(self):
        r, sent = self._run(["", _CODEX_TRUST, _CODEX_TRUST, _CODEX_TRUST, _CODEX_LIVE_TEXT])
        self.assertTrue(r["answered"], r)
        self.assertEqual(r["reason"], "")
        self.assertEqual(sent, [("Enter",)])

    def test_steps_off_quit_before_enter(self):
        r, sent = self._run([_CODEX_TRUST_ON_QUIT, _CODEX_TRUST_ON_QUIT, _CODEX_TRUST_ON_QUIT,
                             _CODEX_TRUST, _CODEX_LIVE_TEXT])
        self.assertTrue(r["answered"], r)
        self.assertEqual(sent, [("Down",), ("Enter",)])

    def test_already_trusted_directory_returns_immediately(self):
        r, sent = self._run([_CODEX_LIVE_TEXT])
        self.assertEqual(r["reason"], "already trusted")
        self.assertEqual(sent, [])

    def test_the_composer_it_flashes_while_booting_is_not_trusted_yet(self):
        # Codex draws a bare composer, no status line under it, before the
        # prompt. Leaving there sent the card's first prompt into the prompt.
        boot = "  >_ OpenAI Codex (v0.160.0)\n› Ask Codex to do anything\n  ? for shortcuts\n"
        r, sent = self._run([boot, boot, _CODEX_TRUST, _CODEX_TRUST, _CODEX_TRUST,
                             _CODEX_LIVE_TEXT])
        self.assertTrue(r["answered"], r)
        self.assertEqual(sent, [("Enter",)])

    def test_its_cursor_row_is_not_a_composer(self):
        self.assertFalse(actions.composer_drawn(_CODEX_TRUST, "›"))
        self.assertTrue(actions.composer_drawn(_CODEX_LIVE_TEXT, "›"))

    def test_an_ultra_composer_is_already_trusted(self):
        r, sent = self._run([_CODEX_ULTRA_TEXT], default=_CODEX_ULTRA_TEXT)
        self.assertEqual(r["reason"], "already trusted")
        self.assertEqual(sent, [])

    def test_another_startup_picker_gets_no_keys(self):
        # The daemon picker opens on Cancel: nothing here may press anything.
        r, sent = self._run([], default=fixture_text("codex_daemon_mismatch.txt"), attempts=3)
        self.assertFalse(r["answered"])
        self.assertEqual(r["reason"], "no prompt")
        self.assertEqual(sent, [])
