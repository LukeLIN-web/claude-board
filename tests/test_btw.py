"""Tests for /btw aside capture: overlay parsing (core.btwscreen.parse_btw_overlay),
the disk-persisted archive (core.btwlog), and the timeline merge (app.api_timeline).
"""
import types
import unittest
from unittest import mock

import app as appmod
from core import btwcapture, btwlog, btwscreen
from tests.helpers import scratch_dir


# Real capture from a live Claude pane: a /btw aside overlay with a multi-line
# answer. Top border is U+2594 (▔), footer is the "… Esc to close" hint.
_BORDER = "▔" * 60
CAP_BTW = f"""\



{_BORDER}

    /btw name the three primary colors, one word per line, nothing else.

      Red

      Yellow

      Blue

    ↑/↓ to scroll · c to copy · f to fork · Esc to close
"""


# Real capture: several /btw fired in a row stack into one history-carousel
# overlay. The question region lists every /btw; the answer region shows only the
# CURRENT (newest) aside's answer. Footer switches to "←/→ to switch" and gains
# "x to clear history"; it keeps "c to copy · f to fork" once the answer settles.
CAP_MULTI = f"""\
{_BORDER}

    /btw what is recall in one sentence?
    /btw name three primary colors, one per line.

      Red
      Blue
      Yellow

    ←/→ to switch · c to copy · f to fork · x to clear history · Esc to close
"""

# Real capture mid-generation: the answer region is just the animated spinner,
# and the footer LACKS "c to copy · f to fork" (you can't copy an unfinished
# answer) — our settled signal.
CAP_MIDGEN = f"""\
{_BORDER}

    /btw what is recall in one sentence?
    /btw name three primary colors, one per line.

      ✽ Answering…

    ←/→ to switch · x to clear history · Esc to close
"""

# Real capture from a CURRENT Claude build (v2.1.20x): the overlay draws NO ▔
# top border at all. The composer line above still shows the just-submitted
# /btw command (with the ❯ marker), then the stacked question lines, the
# newest aside's answer, and the same carousel footer.
CAP_BORDERLESS = """\

● Background command "re-warm" completed (exit code 0)

❯ /btw why run base too?

  /btw why the 917-question short regime?
  /btw why run base too?

    Two reasons, briefly:
    - same-denominator comparison needs it
    - the gate replay reuses its outputs

  ←/→ to switch · c to copy · f to fork · x to clear history · Esc to close
"""

CAP_BORDERLESS_MIDGEN = """\

❯ /btw why run base too?

  /btw why run base too?

    ✽ Answering…

  Esc to close
"""

# Real capture: an answer taller than the terminal. The overlay's border AND its
# "/btw …" question line are both above the visible top, so the capture opens
# part-way into the answer and the footer is the only anchor left. The composer
# renders BELOW the footer here — the overlay is only drawn under it while it
# fits on screen.
CAP_CLIPPED = """\
    - R4 融合键 —— 优先做。零训练,只需重排 + 四场答题前向。
    - R9 均匀前缀窗臂 —— 也做,顺手就能补。

  ↑/↓ to scroll · c to copy · f to fork · Esc to close

────────────────────────────────────────────────────────────────────────────────
❯
────────────────────────────────────────────────────────────────────────────────
  ⏵⏵ bypass permissions on · 1 shell · ↓ to manage
"""


# Claude 2.1.356 writes the footer in lower case; the rest of the overlay is as it was.
CAP_LOWERCASE = CAP_BORDERLESS.replace("Esc to close", "esc to close")
CAP_LOWERCASE_MIDGEN = CAP_BORDERLESS_MIDGEN.replace("Esc to close", "esc to close")


def _side_chat(rows, *, typed="Ask a side question", keys=True, settled=True):
    """A 2.1.356 side chat as captured: `rows` boxed above an empty composer.
    keys=False is one the user stepped out of (ctrl+x tab)."""
    foot = ("ctrl+x tab to type here · /btw to hide" if not keys
            else "esc to go back · ctrl+x c/f/s to copy/fork/send · ctrl+x x to close" if settled
            else "esc to stop · ctrl+x x to close")
    body = [*rows, "─" * 76, f"❯ {typed}" + (" ⏎" if keys else ""), "  " + foot]
    return "\n".join(["● Done.", "", "╭" + "─" * 76 + "✕─╮",
                      *(f"│ {row:<76} │" for row in body),
                      "╰" + "─" * 78 + "╯", "─" * 80, "❯ ", "─" * 80,
                      "  ⏵⏵ bypass permissions on · ← 2 agents"]) + "\n"


CHAT = _side_chat(["❯ write the numbers 1 to 70 in words, one per line, then a blank line,",
                   "  nothing else", "", "● one", "  two", "", "  three", "↓ 67 more"])


class SideChatTests(unittest.TestCase):
    def test_reads_the_question_and_what_shows_of_the_answer(self):
        self.assertTrue(btwscreen.overlay_open(CHAT))
        self.assertEqual(btwscreen.parse_btw_overlay(CHAT), {
            "question": "write the numbers 1 to 70 in words, one per line, then a blank line, nothing else",
            "answer": "one\ntwo\nthree"})

    def test_a_page_further_down_has_no_question(self):
        got = btwscreen.parse_btw_overlay(_side_chat(["  four", "  five", "↑ 7 more · ↓ 72 more"]))
        self.assertEqual(got, {"question": "", "answer": "four\nfive"})

    def test_the_last_exchange_is_the_one_shown(self):
        got = btwscreen.parse_btw_overlay(_side_chat(
            [" write numbers 1   reply with only word", "❯ first?", "", "● one", "",
             "❯ second?", "", "● │ a │ b │", "  ❯ quoted"]))
        self.assertEqual(got, {"question": "second?", "answer": "│ a │ b │\n❯ quoted"})

    def test_still_answering_is_pending(self):
        for rows in (["❯ why?", "", "✻ Answering…"], ["❯ why?", "", "● Because"]):
            cap = _side_chat(rows, settled=False)
            self.assertEqual(btwscreen.parse_btw_pending(cap), "why?")
            self.assertTrue(btwscreen.overlay_open(cap))
            self.assertIsNone(btwscreen.parse_btw_overlay(cap))

    def test_a_wrapped_footer_still_says_it_is_answering(self):
        cap = _side_chat(["❯ why?", "", "● Because"], settled=False).replace("esc to stop", f"esc to{' ' * 70}│\n│   stop")
        self.assertEqual(btwscreen.parse_btw_pending(cap), "why?")

    def test_a_draft_in_its_input_still_has_the_keys(self):
        self.assertTrue(btwscreen.overlay_open(_side_chat(["❯ why?", "", "● Because"], typed="XYZ ")))

    def test_one_the_user_stepped_out_of_leaves_the_composer_free(self):
        cap = _side_chat(["❯ why?", "", "● Because"], keys=False)
        self.assertFalse(btwscreen.overlay_open(cap))
        self.assertIsNone(btwscreen.parse_btw_overlay(cap))

    def _capture(self, rows, height, at=0, vanish_after=None):
        """capture_full_btw_answer over a side chat `height` rows tall, first seen
        at row `at`: (result, keys sent, the row it is left at)."""
        sent = []

        def cap(_pane):
            nonlocal at
            if vanish_after is not None and len(sent) > vanish_after:
                return {"ok": True, "text": "● Done.\n❯ \n"}
            below = len(rows) - at - height
            more = " · ".join(p for p in (at > 0 and f"↑ {at} more", below > 0 and f"↓ {below} more") if p)
            return {"ok": True, "text": _side_chat(rows[at:at + height] + ([more] if more else []))}

        def keys(_pane, key):
            nonlocal at
            sent.append(key)
            at += {"PageDown": height, "PageUp": -height}.get(key, 0)
            at = max(0, min(at, len(rows) - height))
            return {"ok": True}

        with mock.patch.object(btwscreen.tmux, "capture_pane", side_effect=cap), \
             mock.patch.object(btwscreen.tmux, "send_keys", side_effect=keys), \
             mock.patch.object(btwscreen.time, "sleep"):
            return btwscreen.capture_full_btw_answer("%3"), sent, at

    ROWS = ["❯ first?", "", "● a1", "", "❯ second?", "", *(f"  L{i}" for i in range(20))]
    ROWS[6] = "● L0"

    def test_pages_through_a_tall_answer_and_puts_the_view_back(self):
        got, sent, at = self._capture(self.ROWS, 7, at=4)
        self.assertEqual(got, {"question": "second?", "answer": "\n".join(f"L{i}" for i in range(20))})
        self.assertEqual(set(sent), {"PageUp", "PageDown"})
        self.assertLessEqual(at, 4)

    def test_captures_the_exchange_in_view_not_a_later_one(self):
        got, _, _ = self._capture(self.ROWS, 3)
        self.assertEqual(got, {"question": "first?", "answer": "a1"})

    def test_a_chat_that_fits_needs_no_keys(self):
        got, sent, _ = self._capture(["❯ why?", "", "● Because"], 3)
        self.assertEqual((got["answer"], sent), ("Because", []))

    def test_nothing_when_it_closes_on_the_way(self):
        got, sent, _ = self._capture(self.ROWS, 7, vanish_after=1)
        self.assertEqual((got, len(sent)), (None, 2))


class ParseBtwOverlayTests(unittest.TestCase):
    def test_a_lower_case_footer(self):
        self.assertEqual(btwscreen.parse_btw_overlay(CAP_LOWERCASE), btwscreen.parse_btw_overlay(CAP_BORDERLESS))
        self.assertEqual(btwscreen.parse_btw_pending(CAP_LOWERCASE_MIDGEN), "why run base too?")

    def test_other_panels_that_close_on_esc_are_not_asides(self):
        for panel in ("  Goal\n\n  No goal set\n\n  /goal <condition> to set one\n\n  esc to close\n",
                      "  Login method:  Claude account\n\n  ←/→ to switch · esc to close\n"):
            self.assertFalse(btwscreen.overlay_open("❯ /goal\n\n" + panel))

    def test_multi_aside_takes_newest_qa_only(self):
        # Must pair the LAST /btw question with the shown answer, not swallow the
        # whole history.
        got = btwscreen.parse_btw_overlay(CAP_MULTI)
        self.assertEqual(got["question"], "name three primary colors, one per line.")
        self.assertEqual(got["answer"], "Red\nBlue\nYellow")

    def test_none_while_generating(self):
        # No "c to copy" in the footer => answer not finished => don't latch.
        self.assertIsNone(btwscreen.parse_btw_overlay(CAP_MIDGEN))


    def test_parses_question_and_multiline_answer(self):
        got = btwscreen.parse_btw_overlay(CAP_BTW)
        self.assertEqual(
            got["question"],
            "name the three primary colors, one word per line, nothing else.",
        )
        self.assertEqual(got["answer"], "Red\nYellow\nBlue")

    def test_none_without_footer(self):
        self.assertIsNone(btwscreen.parse_btw_overlay(CAP_BTW.replace("Esc to close", "")))

    def test_borderless_overlay_parses(self):
        # Current Claude builds draw NO ▔ top border; the composer's ❯ marker
        # line is the fallback top anchor. Requiring the border meant every
        # /btw on these builds scraped as "no overlay" and was never archived.
        got = btwscreen.parse_btw_overlay(CAP_BORDERLESS)
        self.assertEqual(got["question"], "why run base too?")
        self.assertEqual(
            got["answer"],
            "Two reasons, briefly:\n- same-denominator comparison needs it\n"
            "- the gate replay reuses its outputs",
        )

    def test_borderless_composer_text_is_not_the_question(self):
        # The ❯ composer line still shows the /btw command while the overlay is
        # open. With the overlay's own /btw lines gone, the question is unknown —
        # it must come back empty rather than be read off the composer.
        stack_removed = CAP_BORDERLESS.replace("  /btw why the 917-question short regime?\n", "")
        stack_removed = stack_removed.replace("  /btw why run base too?\n", "")
        got = btwscreen.parse_btw_overlay(stack_removed)
        self.assertEqual(got["question"], "")
        self.assertNotIn("why run base too", got["answer"])

    def test_clipped_overlay_keeps_the_answer_without_a_question(self):
        # A tall answer pushes the question line off the top of the pane. Reading
        # that as "no overlay" made exactly the longest answers unarchivable, and
        # an aside is unrecoverable once its overlay is dismissed.
        got = btwscreen.parse_btw_overlay(CAP_CLIPPED)
        self.assertEqual(got["question"], "")
        self.assertEqual(
            got["answer"],
            "- R4 融合键 —— 优先做。零训练,只需重排 + 四场答题前向。\n"
            "- R9 均匀前缀窗臂 —— 也做,顺手就能补。",
        )

    def test_none_when_answer_empty(self):
        cap = f"{_BORDER}\n    /btw hi?\n\n    ↑/↓ to scroll · c to copy · f to fork · Esc to close\n"
        self.assertIsNone(btwscreen.parse_btw_overlay(cap))

    def test_none_on_empty(self):
        self.assertIsNone(btwscreen.parse_btw_overlay(""))


class ParseBtwPendingTests(unittest.TestCase):
    """The mid-generation state: overlay open, footer without "c to copy". The
    card shows this live (there is nothing to archive yet), and the dismiss path
    uses it to wait for the answer instead of destroying it."""

    def test_borderless_generating_aside_is_pending(self):
        self.assertEqual(
            btwscreen.parse_btw_pending(CAP_BORDERLESS_MIDGEN),
            "why run base too?",
        )

    def test_question_of_generating_aside(self):
        self.assertEqual(
            btwscreen.parse_btw_pending(CAP_MIDGEN),
            "name three primary colors, one per line.",
        )

    def test_none_when_settled(self):
        # A finished answer is parse_btw_overlay's territory, not pending.
        self.assertIsNone(btwscreen.parse_btw_pending(CAP_MULTI))

    def test_none_when_the_question_is_off_screen(self):
        # The card's live indicator *is* the question, so a clipped overlay has
        # nothing to show — unlike a settled one, whose answer is worth keeping.
        midgen = CAP_CLIPPED.replace("c to copy · f to fork · ", "")
        self.assertIsNone(btwscreen.parse_btw_pending(midgen))

    def test_none_without_overlay(self):
        self.assertIsNone(btwscreen.parse_btw_pending("some normal pane text\n❯ \n"))


class GetBtwAnswerTests(unittest.TestCase):
    def test_none_when_capture_fails(self):
        with mock.patch.object(btwscreen.tmux, "capture_pane",
                               return_value={"ok": False, "error": "no pane", "text": ""}):
            self.assertIsNone(btwscreen.get_btw_answer("%3"))

    def test_scrapes_pane(self):
        with mock.patch.object(btwscreen.tmux, "capture_pane",
                               return_value={"ok": True, "text": CAP_BTW}):
            got = btwscreen.get_btw_answer("%3")
        self.assertEqual(got["answer"], "Red\nYellow\nBlue")


def _btw_frame(answer_lines, question="print the integers", *, overlay=True,
               settled=True, clipped=False):
    """Build a captured-pane string mimicking a /btw overlay at some scroll
    position: ▔ border, the "/btw …" line, the currently-visible answer window,
    then the footer. overlay=False yields a plain (dismissed) pane so
    parse/extract return None; settled=False drops the "c to copy" hint;
    clipped=True drops the border and the question line, which is what a capture
    sees while the top of the overlay is above the visible pane."""
    if not overlay:
        return "some normal pane text\n❯ \n"
    foot = "↑/↓ to scroll · " + ("c to copy · f to fork · " if settled else "") + "Esc to close"
    body = "\n".join(f"      {ln}" for ln in answer_lines)
    if clipped:
        return f"{body}\n\n    {foot}\n"
    return f"{'▔' * 60}\n\n    /btw {question}\n\n{body}\n\n    {foot}\n"


class StitchBtwTests(unittest.TestCase):
    def test_merges_overlapping_windows(self):
        self.assertEqual(btwscreen._stitch_btw(["a", "b", "c"], ["b", "c", "d"]),
                         ["a", "b", "c", "d"])

    def test_empty_accumulator_takes_new(self):
        self.assertEqual(btwscreen._stitch_btw([], ["a", "b"]), ["a", "b"])

    def test_full_overlap_does_not_grow(self):
        # Bottom reached: the window stopped advancing.
        self.assertEqual(btwscreen._stitch_btw(["a", "b", "c"], ["a", "b", "c"]),
                         ["a", "b", "c"])

    def test_no_overlap_is_a_spliced_frame(self):
        # ↓ moves the answer a few lines inside a window-height view, so two real
        # frames always share lines. None of them shared means the frame was read
        # mid-repaint — concatenating it is what put duplicated blocks in the
        # archive, so it is refused instead.
        self.assertIsNone(btwscreen._stitch_btw(["a", "b"], ["c", "d"]))


class CaptureFullBtwAnswerTests(unittest.TestCase):
    def _run_reads(self, reads):
        """Drive one capture over an explicit list of pane captures, so a test can
        say what each individual read of a scroll position returns."""
        sent = []
        with mock.patch.object(btwscreen.tmux, "capture_pane",
                               side_effect=[{"ok": True, "text": f} for f in reads]), \
             mock.patch.object(btwscreen.tmux, "send_keys",
                               side_effect=lambda pane, *keys: sent.extend(keys) or {"ok": True}), \
             mock.patch.object(btwscreen.time, "sleep"):
            got = btwscreen.capture_full_btw_answer("%3")
        return got, sent

    def _run(self, frames):
        """One logical scroll position per frame, each reading identically twice —
        what a quiet pane looks like to _stable_btw_regions. The first frame is
        served one extra time: the capture probes upward before stitching, and an
        overlay already at the top reads back unchanged after that ↑."""
        return self._run_reads([f for f in [frames[0]] + list(frames) for _ in (0, 1)])

    def test_scrolls_and_stitches_full_answer(self):
        # window of 3 lines, full answer L1..L6, scrolling 1 line per Down until
        # the window clamps at the bottom (last frame == previous).
        frames = [
            _btw_frame(["L1", "L2", "L3"]),
            _btw_frame(["L2", "L3", "L4"]),
            _btw_frame(["L3", "L4", "L5"]),
            _btw_frame(["L4", "L5", "L6"]),
            _btw_frame(["L4", "L5", "L6"]),  # bottom clamp -> stop
        ]
        got, sent = self._run(frames)
        self.assertEqual(got["answer"], "L1\nL2\nL3\nL4\nL5\nL6")
        # One Up confirmed the overlay was already at the top; 4 Downs advanced
        # the window; the view is then restored with 4 Ups.
        self.assertEqual(sent, ["Up"] + ["Down"] * 4 + ["Up"] * 4)

    def test_walks_up_to_the_top_before_stitching(self):
        # The overlay need not be sitting at the top when we find it: the reader
        # scrolls it, and a tall answer opens with its head already off-screen —
        # which is also what hides the question line. The stitch only ever walks
        # down, so without the walk up the head of the answer is dropped and the
        # aside is archived with no question.
        reads = [
            _btw_frame(["L3", "L4"], clipped=True), _btw_frame(["L3", "L4"], clipped=True),
            _btw_frame(["L2", "L3"], clipped=True), _btw_frame(["L2", "L3"], clipped=True),
            _btw_frame(["L1", "L2"]), _btw_frame(["L1", "L2"]),  # top: question back
            _btw_frame(["L1", "L2"]), _btw_frame(["L1", "L2"]),  # Up clamps -> stop
            _btw_frame(["L2", "L3"]), _btw_frame(["L2", "L3"]),
            _btw_frame(["L3", "L4"]), _btw_frame(["L3", "L4"]),
            _btw_frame(["L3", "L4"]), _btw_frame(["L3", "L4"]),  # bottom clamp
        ]
        got, sent = self._run_reads(reads)
        self.assertEqual(got["question"], "print the integers")
        self.assertEqual(got["answer"], "L1\nL2\nL3\nL4")
        self.assertEqual(sent, ["Up"] * 3 + ["Down"] * 3 + ["Up"] * 3)

    def test_none_when_no_overlay(self):
        got, sent = self._run([_btw_frame([], overlay=False)])
        self.assertIsNone(got)
        self.assertEqual(sent, [])  # never touch the keyboard without an overlay

    def test_stops_without_restoring_when_overlay_vanishes_on_the_way_up(self):
        # Same rule as the walk down: once the overlay is gone the arrows drive
        # the composer's history, so stop at once and send nothing further.
        reads = [
            _btw_frame(["L3", "L4"], clipped=True), _btw_frame(["L3", "L4"], clipped=True),
            _btw_frame([], overlay=False),
        ]
        got, sent = self._run_reads(reads)
        self.assertIsNone(got)
        self.assertEqual(sent, ["Up"])

    def test_aborts_without_restoring_when_overlay_vanishes(self):
        # If the overlay disappears mid-scroll, stop immediately and send NO Ups —
        # stray arrows would fall through to the composer (history recall).
        frames = [
            _btw_frame(["L1", "L2", "L3"]),
            _btw_frame(["L2", "L3", "L4"]),
            _btw_frame([], overlay=False),  # gone
        ]
        got, sent = self._run(frames)
        self.assertEqual(got["answer"], "L1\nL2\nL3\nL4")
        self.assertEqual(sent, ["Up", "Down", "Down"])  # no Up restore

    def test_tolerates_a_single_jittery_read(self):
        # One disagreeing read is a redraw caught mid-flight, not an unreadable
        # pane: the third read agrees with the second, so the position is used.
        reads = [
            _btw_frame(["L1", "L2", "L3"]), _btw_frame(["L1", "L2", "L3"]),
            _btw_frame(["L1", "L2", "L3"]), _btw_frame(["L1", "L2", "L3"]),  # at top
            _btw_frame(["L2", "↑/ L3", "L4"]), _btw_frame(["L2", "L3", "L4"]),
            _btw_frame(["L2", "L3", "L4"]),
            _btw_frame(["L2", "L3", "L4"]), _btw_frame(["L2", "L3", "L4"]),  # clamp
        ]
        got, sent = self._run_reads(reads)
        self.assertEqual(got["answer"], "L1\nL2\nL3\nL4")
        self.assertEqual(sent, ["Up", "Down", "Down", "Up", "Up"])

    def test_abandons_round_when_frame_never_settles(self):
        # A pane repainting under us reads differently every time. Stitching such a
        # frame is what duplicated blocks into the archive (and then reopened the
        # capture gate), so the round is abandoned: nothing is returned, and the
        # view is still restored since the overlay is alive.
        reads = [
            _btw_frame(["L1", "L2", "L3"]), _btw_frame(["L1", "L2", "L3"]),
            _btw_frame(["L1", "L2", "L3"]), _btw_frame(["L1", "L2", "L3"]),  # at top
            _btw_frame(["L2", "L3", "L4"]),
            _btw_frame(["L2", "↑/ L3", "L4"]),
            _btw_frame(["L2", "L3", "──── L4"]),
        ]
        got, sent = self._run_reads(reads)
        self.assertIsNone(got)
        self.assertEqual(sent, ["Up", "Down", "Up"])

    def test_abandons_round_when_a_frame_shares_no_lines(self):
        # A spliced frame can read the same twice (the pane settles into the
        # half-applied state) and still be garbage: nothing in it overlaps what
        # was already read. Stitching it anyway grew one aside into several
        # mangled copies, so the round is abandoned and the view restored.
        frames = [
            _btw_frame(["L1", "L2", "L3"]),
            _btw_frame(["X9", "Y9", "Z9"]),
        ]
        got, sent = self._run(frames)
        self.assertIsNone(got)
        self.assertEqual(sent, ["Up", "Down", "Up"])

    def test_no_keystrokes_when_first_frame_never_settles(self):
        # Unstable before the first Down: never touch the keyboard at all.
        reads = [
            _btw_frame(["L1", "L2"]),
            _btw_frame(["L1", "↑/ L2"]),
            _btw_frame(["──── L1", "L2"]),
        ]
        got, sent = self._run_reads(reads)
        self.assertIsNone(got)
        self.assertEqual(sent, [])


class _ArchiveTest(unittest.TestCase):
    """btwlog archives to a fresh directory, starting from an empty cache; the
    capture side starts with no session locked."""

    def setUp(self):
        for patch in (mock.patch.object(btwlog, "_DIR", scratch_dir()),
                      mock.patch.dict(btwlog._cache, clear=True),
                      mock.patch.dict(btwcapture._session_locks, clear=True)):
            patch.start()
            self.addCleanup(patch.stop)


class BtwLogTests(_ArchiveTest):

    def test_record_and_latest(self):
        e = btwlog.record("sess1", "q1", "a1")
        self.assertIsNotNone(e)
        self.assertEqual(btwlog.latest("sess1")["answer"], "a1")
        self.assertEqual(len(btwlog.entries("sess1")), 1)

    def test_dedupes_identical_tail(self):
        btwlog.record("sess1", "q1", "a1")
        self.assertIsNone(btwlog.record("sess1", "q1", "a1"))
        self.assertEqual(len(btwlog.entries("sess1")), 1)

    def test_appends_distinct(self):
        btwlog.record("sess1", "q1", "a1")
        btwlog.record("sess1", "q2", "a2")
        self.assertEqual(len(btwlog.entries("sess1")), 2)
        self.assertEqual(btwlog.latest("sess1")["question"], "q2")

    def test_empty_answer_not_recorded(self):
        self.assertIsNone(btwlog.record("sess1", "q1", "   "))
        self.assertEqual(btwlog.entries("sess1"), [])

    def test_persists_across_cache_drop(self):
        btwlog.record("sess1", "q1", "a1")
        btwlog._cache.clear()  # simulate a fresh process reading from disk
        self.assertEqual(btwlog.latest("sess1")["answer"], "a1")

    def test_has_slice_matches_any_window_of_the_stored_answer(self):
        # Whatever the overlay happens to be showing: its head right after a
        # stitch, or the middle of the answer once the reader has scrolled.
        btwlog.record("sess1", "q1", "L1\nL2\nL3\nL4")
        self.assertTrue(btwlog.has_slice("sess1", "q1", "L1\nL2"))
        self.assertTrue(btwlog.has_slice("sess1", "q1", "L1\nL2\nL3\nL4"))
        self.assertTrue(btwlog.has_slice("sess1", "q1", "L2\nL3"))

    def test_has_slice_matches_on_the_answer_when_the_question_is_unknown(self):
        # A clipped read has no question line to compare, so the answer carries
        # identity alone — otherwise the gate reopens on every 2s poll and drags
        # the reader's view back to the top of the overlay each time.
        btwlog.record("sess1", "q1", "L1\nL2\nL3\nL4")
        self.assertTrue(btwlog.has_slice("sess1", "", "L2\nL3"))
        self.assertFalse(btwlog.has_slice("sess1", "", "nothing like it"))

    def test_has_slice_false_on_mismatch(self):
        btwlog.record("sess1", "q1", "L1\nL2\nL3\nL4")
        self.assertFalse(btwlog.has_slice("sess1", "q1", "X"))
        self.assertFalse(btwlog.has_slice("sess1", "other", "L1"))
        self.assertFalse(btwlog.has_slice("sess1", "q1", "   "))

    def test_has_slice_ignores_redraw_crumbs(self):
        # The top slice scraped off a repainting pane carries the footer's "↑/"
        # hint and ─ rules, and a redraw re-wraps lines. It must still read as
        # already-archived, or the gate reopens and the overlay is re-scrolled on
        # every 2s poll — the eight-copies-of-one-aside bug.
        btwlog.record("sess1", "q1", "统一到 e11 协议\n不是反过来\n第三行")
        self.assertTrue(btwlog.has_slice("sess1", "q1", "统一到 e11 协议\n↑/不是反过来"))
        self.assertTrue(btwlog.has_slice("sess1", "q1", "────统一到 e11 协议\n不是反\n过来"))
        self.assertTrue(btwlog.has_slice("sess1", "  q1 ", "统一到 e11 协议"))

    def test_has_slice_false_when_probe_is_only_crumbs(self):
        # A read of nothing but crumbs fingerprints to "" — treating that as
        # part of every entry would gate out a genuinely new aside.
        btwlog.record("sess1", "q1", "L1\nL2")
        self.assertFalse(btwlog.has_slice("sess1", "q1", "↑/ ────"))

    def test_dismiss_hides_latest_from_card(self):
        e = btwlog.record("sess1", "q1", "a1")
        self.assertTrue(btwlog.dismiss("sess1", e["id"]))
        self.assertIsNone(btwlog.latest("sess1"))

    def test_dismiss_persists_across_cache_drop(self):
        # The dismissal must survive a fleet restart, or the aside pops back.
        e = btwlog.record("sess1", "q1", "a1")
        btwlog.dismiss("sess1", e["id"])
        btwlog._cache.clear()
        self.assertIsNone(btwlog.latest("sess1"))

    def test_dismiss_unknown_id_is_false(self):
        btwlog.record("sess1", "q1", "a1")
        self.assertFalse(btwlog.dismiss("sess1", 999))
        self.assertIsNotNone(btwlog.latest("sess1"))

    def test_dismissed_stays_in_timeline(self):
        # Dismiss only affects the card's current-state view; the timeline is
        # history and keeps the aside.
        e = btwlog.record("sess1", "q1", "a1")
        btwlog.dismiss("sess1", e["id"])
        evs = btwlog.timeline_events("sess1")
        self.assertEqual([ev["kind"] for ev in evs], ["user_text", "assistant_text"])

    def test_new_aside_after_dismiss_shows_on_card(self):
        e = btwlog.record("sess1", "q1", "a1")
        btwlog.dismiss("sess1", e["id"])
        btwlog.record("sess1", "q2", "a2")
        self.assertEqual(btwlog.latest("sess1")["question"], "q2")

    def test_dismissed_aside_still_dedupes_rescrape(self):
        # The overlay may still be on-screen after a card dismiss; the 2s
        # re-scrape must not resurrect the aside as a fresh entry.
        e = btwlog.record("sess1", "q1", "a1")
        btwlog.dismiss("sess1", e["id"])
        self.assertIsNone(btwlog.record("sess1", "q1", "a1"))
        self.assertIsNone(btwlog.latest("sess1"))

    def test_ids_unique_across_restart(self):
        # Dismiss tombstones reference entries by id, so an id minted after a
        # restart must not collide with one already on disk.
        e1 = btwlog.record("sess1", "q1", "a1")
        btwlog._cache.clear()  # simulate a fresh process
        e2 = btwlog.record("sess1", "q2", "a2")
        self.assertNotEqual(e1["id"], e2["id"])

    def test_timeline_events_shape(self):
        btwlog.record("sess1", "q1", "a1")
        evs = btwlog.timeline_events("sess1")
        self.assertEqual([e["kind"] for e in evs], ["user_text", "assistant_text"])
        self.assertTrue(all(e["extra"]["source"] == "btw" for e in evs))
        self.assertTrue(evs[0]["text"].startswith("/btw "))
        self.assertEqual(evs[1]["text"], "a1")


class OneAsidePerRunTests(_ArchiveTest):
    """One aside answered once must be ONE timeline row, however many times the
    pane was scraped for it. The archive keeps every capture (which one is best is
    only decidable once the later ones exist); `entries` is what picks."""

    def test_dedupes_a_tail_differing_only_by_crumbs(self):
        # Re-scrape of a still-open overlay, with a redraw crumb painted over it.
        btwlog.record("sess1", "q1", "L1\nL2\nL3")
        self.assertIsNone(btwlog.record("sess1", "q1", "L1\n↑/L2\n─── L3"))
        self.assertEqual(len(btwlog._load("sess1")), 1)

    def test_run_of_captures_is_one_aside(self):
        btwlog.record("sess1", "q1", "L1\nL2\nL3")
        btwlog.record("sess1", "q1", "L1\nL2\nL1\nL2\nL3")   # bad stitch
        btwlog.record("sess1", "q1", "L1\n↑/L2\nL3\nL1\nL2")  # and another
        self.assertEqual(len(btwlog._load("sess1")), 3)          # log keeps all
        got = btwlog.entries("sess1")
        self.assertEqual(len(got), 1)
        self.assertEqual(got[0]["answer"], "L1\nL2\nL3")
        self.assertEqual(len(btwlog.timeline_events("sess1")), 2)

    def test_a_longer_clean_capture_wins(self):
        # The cheap top slice first, then a scroll-stitch that reached further:
        # both are frame-consistent, so the one that saw more of the answer wins.
        btwlog.record("sess1", "q1", "L1\nL2")
        btwlog.record("sess1", "q1", "L1\nL2\nL3\nL4")
        got = btwlog.entries("sess1")
        self.assertEqual(len(got), 1)
        self.assertEqual(got[0]["answer"], "L1\nL2\nL3\nL4")

    def test_a_second_aside_is_its_own_row(self):
        btwlog.record("sess1", "q1", "a1")
        btwlog.record("sess1", "q2", "a2")
        btwlog.record("sess1", "q2", "a2\na2")
        self.assertEqual([e["question"] for e in btwlog.entries("sess1")], ["q1", "q2"])
        self.assertEqual(len(btwlog.timeline_events("sess1")), 4)

    def test_dismiss_survives_collapse(self):
        # The ✕ names whichever capture the card was showing; the aside is what
        # got dismissed, so it must not come back as a different capture of itself.
        btwlog.record("sess1", "q1", "L1\nL2\nL3")
        e2 = btwlog.record("sess1", "q1", "L1\nL2\nL1\nL2\nL3")
        self.assertTrue(btwlog.dismiss("sess1", e2["id"]))
        self.assertIsNone(btwlog.latest("sess1"))
        btwlog._cache.clear()  # and again from disk
        self.assertIsNone(btwlog.latest("sess1"))

    def test_gate_holds_against_the_kept_capture(self):
        # has_slice answers for the aside, not for every capture of it: a read of
        # an archived aside must still close the gate after a bad stitch was
        # logged next to the good capture.
        btwlog.record("sess1", "q1", "L1\nL2\nL3")
        btwlog.record("sess1", "q1", "L1\nL2\nL1\nL2\nL3")
        self.assertTrue(btwlog.has_slice("sess1", "q1", "L1\nL2"))


class TimelineMergeTests(unittest.TestCase):
    def _timeline(self, real, btw):
        w = types.SimpleNamespace(transcript_path="/x.jsonl", platform="claude",
                                  session_id="sess1", project_name="proj")
        with mock.patch.object(appmod.sessions, "find_window", return_value=w), \
             mock.patch.object(appmod.transcripts, "timeline", return_value=real), \
             mock.patch.object(appmod.btwlog, "timeline_events", return_value=btw), \
             mock.patch.object(appmod.transcripts, "session_activity",
                               return_value={"skills_used": [], "skill_contents": {}, "memory_ops": []}), \
             mock.patch.object(appmod.transcripts, "extract_plan_history", return_value=[]), \
             mock.patch.object(appmod.actions, "get_pane_menu", return_value=None):
            return appmod.api_timeline(123)

    def test_merges_btw_events_sorted_by_ts(self):
        real = [{"ts": "2026-07-01T21:20:00.000Z", "kind": "assistant_text",
                 "text": "later real turn", "tool": None, "role": "assistant", "extra": {}}]
        btw = [{"ts": "2026-07-01T21:10:00.000Z", "kind": "user_text",
                "text": "/btw q", "tool": None, "role": "user", "extra": {"source": "btw"}}]
        out = self._timeline(real, btw)
        # earlier /btw event sorts before the later real turn
        self.assertEqual(out["events"][0]["extra"].get("source"), "btw")
        self.assertEqual(out["events"][-1]["text"], "later real turn")

    def test_no_merge_when_no_asides(self):
        real = [{"ts": "2026-07-01T21:20:00.000Z", "kind": "assistant_text",
                 "text": "only turn", "tool": None, "role": "assistant", "extra": {}}]
        out = self._timeline(real, [])
        self.assertEqual(len(out["events"]), 1)


class BtwCaptureGateTests(_ArchiveTest):
    """The gate that decides whether to fire the (slow, key-injecting) full-answer
    scroll-stitch: skip when the aside is already fully archived, and never run two
    at once for the same session."""

    def setUp(self):
        super().setUp()
        for patch in (
                mock.patch.object(btwcapture.tmux, "pane_for_tty", return_value="%3"),
                # Run the "background" work synchronously so the test is deterministic.
                mock.patch.object(
                    btwcapture.threading, "Thread",
                    side_effect=lambda target, args=(), daemon=None: types.SimpleNamespace(
                        start=lambda: target(*args)))):
            patch.start()
            self.addCleanup(patch.stop)

    def test_captures_and_stores_new_aside(self):
        slice_ov = {"question": "q1", "answer": "L1\nL2"}
        full = {"question": "q1", "answer": "L1\nL2\nL3\nL4\nL5\nL6"}
        with mock.patch.object(btwcapture.btwscreen, "get_btw_state",
                               return_value={"settled": slice_ov}), \
             mock.patch.object(btwcapture.btwscreen, "capture_full_btw_answer",
                               return_value=full) as cf:
            got = btwcapture.maybe_capture("/dev/pts/9", "sess1")
        cf.assert_called_once()
        self.assertIsNone(got)
        self.assertEqual(btwlog.latest("sess1")["answer"], "L1\nL2\nL3\nL4\nL5\nL6")

    def test_skips_already_archived_aside(self):
        btwlog.record("sess1", "q1", "L1\nL2\nL3\nL4\nL5\nL6")
        slice_ov = {"question": "q1", "answer": "L1\nL2"}  # top slice of the stored full answer
        with mock.patch.object(btwcapture.btwscreen, "get_btw_state",
                               return_value={"settled": slice_ov}), \
             mock.patch.object(btwcapture.btwscreen, "capture_full_btw_answer") as cf:
            btwcapture.maybe_capture("/dev/pts/9", "sess1")
        cf.assert_not_called()  # already have it — no key injection

    def test_skips_archived_aside_read_part_way_in(self):
        # The reader scrolled the overlay, so the cheap read is a middle window
        # with no question line on it. It is still the aside we already have, and
        # firing the stitch would drag their view back to the top every 2s poll.
        btwlog.record("sess1", "q1", "L1\nL2\nL3\nL4\nL5\nL6")
        slice_ov = {"question": "", "answer": "L3\nL4"}
        with mock.patch.object(btwcapture.btwscreen, "get_btw_state",
                               return_value={"settled": slice_ov}), \
             mock.patch.object(btwcapture.btwscreen, "capture_full_btw_answer") as cf:
            btwcapture.maybe_capture("/dev/pts/9", "sess1")
        cf.assert_not_called()

    def test_skips_when_no_overlay(self):
        with mock.patch.object(btwcapture.btwscreen, "get_btw_state", return_value=None), \
             mock.patch.object(btwcapture.btwscreen, "capture_full_btw_answer") as cf:
            btwcapture.maybe_capture("/dev/pts/9", "sess1")
        cf.assert_not_called()

    def test_generating_aside_returns_pending_question(self):
        # Mid-generation: nothing to archive, but the question is surfaced so the
        # card can show a live "answering…" state instead of nothing.
        with mock.patch.object(btwcapture.btwscreen, "get_btw_state",
                               return_value={"pending": "what is recall?"}), \
             mock.patch.object(btwcapture.btwscreen, "capture_full_btw_answer") as cf:
            got = btwcapture.maybe_capture("/dev/pts/9", "sess1")
        cf.assert_not_called()
        self.assertEqual(got, "what is recall?")


class CaptureSyncTests(_ArchiveTest):
    """Blocking archive for callers about to destroy the overlay (dismiss-Escape
    before a new prompt, the dashboard Esc button): the answer exists nowhere
    else, so it must be latched before the Escape, not on a later poll."""

    def test_archives_full_answer_before_returning(self):
        slice_ov = {"question": "q1", "answer": "L1\nL2"}
        full = {"question": "q1", "answer": "L1\nL2\nL3"}
        with mock.patch.object(btwcapture.btwscreen, "get_btw_answer", return_value=slice_ov), \
             mock.patch.object(btwcapture.btwscreen, "capture_full_btw_answer",
                               return_value=full):
            btwcapture.capture_sync("%3", "sess1")
        self.assertEqual(btwlog.latest("sess1")["answer"], "L1\nL2\nL3")
        self.assertFalse(btwcapture._session_lock("sess1").locked())

    def test_falls_back_to_top_slice_when_stitch_fails(self):
        # A truncated answer beats a vanished one.
        slice_ov = {"question": "q1", "answer": "L1\nL2"}
        with mock.patch.object(btwcapture.btwscreen, "get_btw_answer", return_value=slice_ov), \
             mock.patch.object(btwcapture.btwscreen, "capture_full_btw_answer",
                               side_effect=RuntimeError("pane gone")):
            btwcapture.capture_sync("%3", "sess1")
        self.assertEqual(btwlog.latest("sess1")["answer"], "L1\nL2")

    def test_noop_when_already_archived(self):
        btwlog.record("sess1", "q1", "L1\nL2\nL3")
        slice_ov = {"question": "q1", "answer": "L1\nL2"}
        with mock.patch.object(btwcapture.btwscreen, "get_btw_answer", return_value=slice_ov), \
             mock.patch.object(btwcapture.btwscreen, "capture_full_btw_answer") as cf:
            btwcapture.capture_sync("%3", "sess1")
        cf.assert_not_called()

    def test_noop_when_no_overlay(self):
        with mock.patch.object(btwcapture.btwscreen, "get_btw_answer", return_value=None), \
             mock.patch.object(btwcapture.btwscreen, "capture_full_btw_answer") as cf:
            btwcapture.capture_sync("%3", "sess1")
        cf.assert_not_called()
