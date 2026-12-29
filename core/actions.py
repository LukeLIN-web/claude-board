"""Side-effectful actions: focus, fork, close, spawn, send-prompt."""
from __future__ import annotations

import itertools
import os
import re
import signal
import shlex
import shutil
import subprocess
import time
from pathlib import Path
from typing import Optional

from . import btwcapture, btwscreen, hmz, patrol, tmux, transcripts
from .sessions import (_SHELL_COMMS, CLAUDE_HOME, transcript_file,
                       uninterruptible_wrappers)

# Upper bound on an injected single-line prompt (after newline collapse).
_MAX_PROMPT_CHARS = 8000

# Focus shim resolution: a user override at ~/.claude/focus-tty.sh wins; otherwise
# the bundled cross-setup default (Terminal.app / iTerm2 / tmux) shipped with the repo.
_USER_FOCUS_SCRIPT = CLAUDE_HOME / "focus-tty.sh"
_BUNDLED_FOCUS_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "focus-tty.sh"


def focus_terminal(tty: str) -> dict:
    """Activate the terminal tab that owns `tty`, with the focus script above."""
    if not tty:
        return {"ok": False, "error": "no tty"}
    script = next((p for p in (_USER_FOCUS_SCRIPT, _BUNDLED_FOCUS_SCRIPT) if p.exists()), None)
    if script is None:
        return {
            "ok": False,
            "error": f"no focus-tty.sh found (looked at {_USER_FOCUS_SCRIPT} and {_BUNDLED_FOCUS_SCRIPT})",
        }
    # Never raises: a TimeoutExpired (a blocking macOS Automation prompt) or a
    # missing `bash` must come back as the structured error, not as a 500. Direct
    # exec respects the script's own shebang; bash covers a checkout that lost
    # the +x bit.
    try:
        try:
            proc = subprocess.run(
                [str(script), tty],
                capture_output=True, text=True, timeout=10,
            )
        except PermissionError:
            proc = subprocess.run(
                ["bash", str(script), tty],
                capture_output=True, text=True, timeout=10,
            )
    except subprocess.TimeoutExpired:
        # stable contract: the child (e.g. a blocking Automation prompt) was killed
        return {"ok": False, "error": "focus timed out after 10s", "code": None}
    except Exception as e:
        return {"ok": False, "error": str(e)}
    # `code` lets the UI distinguish the script's exit codes (3 detached / 4 no-tab
    # / 5 permission-denied / 6 unsupported) instead of a generic failure.
    return {
        "ok": proc.returncode == 0,
        "code": proc.returncode,
        "stdout": proc.stdout,
        "stderr": proc.stderr,
    }


_FORK_APPLESCRIPT_ITERM = '''
tell application "iTerm2"
    activate
    set newWin to (create window with default profile)
    tell current session of newWin
        write text {cmd}
    end tell
end tell
'''


# How every board card starts Claude Code: nobody watches these sessions, so a
# per-action approval prompt would wedge them (a resumed /goal loop, say).
_CLAUDE_CMD = ("claude", "--dangerously-skip-permissions")


def open_claude_window(cwd: str, claude_args: list[str]) -> dict:
    """Open `claude <claude_args>` in a new window at `cwd`: tmux where it is
    available (Linux/headless), else an iTerm2 window via AppleScript on macOS.
    Never raises."""
    cmd = [*_CLAUDE_CMD, *claude_args]
    if tmux.available():
        r = tmux.new_window(cwd, cmd)
        if not r["ok"]:
            return {"ok": False, "error": r["error"], "backend": "tmux"}
        # A never-opened directory raises the folder-trust prompt ahead of the
        # resume picker the caller goes on to answer.
        return {"ok": True, "cwd": cwd, "pane_id": r.get("pane_id"), "backend": "tmux",
                "trust": confirm_trust_prompt(r.get("pane_id"))}

    if not shutil.which("osascript"):
        return {
            "ok": False,
            "error": "no terminal backend: start a tmux server (Linux) "
                     "or run on macOS with iTerm2 (osascript not found)",
        }

    inner = f"cd {shlex.quote(cwd)} && {shlex.join(cmd)}"
    quoted_for_applescript = '"' + inner.replace('\\', '\\\\').replace('"', '\\"') + '"'
    script = _FORK_APPLESCRIPT_ITERM.format(cmd=quoted_for_applescript)
    try:
        proc = subprocess.run(
            ["osascript", "-e", script],
            capture_output=True, text=True, timeout=10,
        )
    except Exception as e:
        return {"ok": False, "error": str(e)}
    return {
        "ok": proc.returncode == 0,
        "cwd": cwd,
        "backend": "iterm",
        "stdout": proc.stdout,
        "stderr": proc.stderr,
    }


# Both lines are present only on Claude's "resume from summary?" picker, shown
# when resuming a large/old session. Requiring both avoids matching a session
# that merely printed the word "resume" in its output.
_RESUME_PICKER_MARKERS = ("Resume from summary", "Resume full session")
_RESUME_CHOICE = "2"         # "Resume full session as-is"
_RESUME_POLL = 0.4

# Claude draws a menu before arming its input handler, and keys sent into that
# gap are lost or replayed as something else (seen live: the trust prompt
# swallowed its Down/Enter and the session later exited on its own).
_DIALOG_ARM_SETTLE = 0.6
_KEY_SETTLE = 0.12   # between cursor keypresses, so the TUI keeps up
_CURSOR_POLL = 0.05  # between captures while waiting for a cursor key to be drawn
_DIALOG_POLL = 0.2   # between captures while waiting for a dialog to open / close


def _resume_picker_up(pane_id: str) -> bool:
    """True if `pane_id` currently shows Claude's resume-summary picker."""
    text = tmux.capture_pane(pane_id).get("text", "")
    return all(m in text for m in _RESUME_PICKER_MARKERS)


def confirm_resume_picker(pane_id: str, attempts: int = 15) -> dict:
    """Answer Claude's resume-summary picker on `pane_id`, if it comes up, with
    "Resume full session as-is": `claude --resume <id>` on a large/old session
    parks on it, and nobody is watching a detached pane.

    A key sent after the picker closes lands in the resumed session as stray text
    (a misfire injects a `/compact` or a junk prompt), and on some builds the digit
    alone confirms: Enter goes only while the picker is still up.

    Returns {confirmed, waited, reason}; reason "no picker" means the session
    resumed straight to its prompt. Never raises.
    """
    if not pane_id:
        return {"confirmed": False, "waited": 0.0, "reason": "no pane"}
    waited = 0.0
    for _ in range(attempts):
        if _resume_picker_up(pane_id):
            break
        time.sleep(_RESUME_POLL)
        waited += _RESUME_POLL
    else:
        return {"confirmed": False, "waited": round(waited, 2), "reason": "no picker"}
    time.sleep(_DIALOG_ARM_SETTLE)
    tmux.send_keys(pane_id, _RESUME_CHOICE)
    time.sleep(_DIALOG_ARM_SETTLE)
    if _resume_picker_up(pane_id):
        tmux.send_keys(pane_id, "Enter")
        time.sleep(_DIALOG_ARM_SETTLE)
    gone = not _resume_picker_up(pane_id)
    return {
        "confirmed": gone,
        "waited": round(waited, 2),
        "reason": "" if gone else "picker still present",
    }


def resume_claude(cwd: str, session_id: str, fork: bool = False) -> dict:
    """Open `claude --resume <session_id>` in a new window and answer the resume
    picker it may stop on. `fork` adds `--fork-session`: a new id carrying the
    same history. Every board launch of an existing Claude session comes through
    here.

    A fork stops on the picker just as a resume does: Claude decides as it mounts
    the history it loaded — last turn over an hour old and past ~100k tokens, as
    of v2.1.289 — and never looks at --fork-session.
    """
    args = ["--resume", session_id, *(["--fork-session"] if fork else [])]
    r = open_claude_window(cwd, args)
    if r.get("ok") and r.get("backend") == "tmux" and r.get("pane_id"):
        r["picker"] = confirm_resume_picker(r["pane_id"])
    return r


def close_session(w) -> dict:
    """Send SIGTERM to window `w`'s session for graceful shutdown."""
    pid = w.pid
    if not w.alive:
        return {"ok": True, "message": "already dead"}
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        return {"ok": True, "message": "already dead"}
    except PermissionError:
        return {"ok": False, "error": "permission denied"}
    except Exception as e:
        return {"ok": False, "error": str(e)}
    return {"ok": True, "pid": pid, "message": f"SIGTERM sent to {pid}"}


def create_session(cwd: str, platform: str = "claude", args: list[str] | None = None) -> dict:
    """Spawn a new tmux window in `cwd` (validated server-side).

    `platform` selects the CLI: "claude" Claude Code, "codex" the Codex TUI, "hmz"
    the humanize interface, all with approvals bypassed. `args` go on a claude
    card's command line after the board's own flag.
    """
    if args and platform != "claude":
        return {"ok": False, "error": f"args are for claude cards, not {platform}"}
    if not cwd or not cwd.strip():
        return {"ok": False, "error": "cwd is required"}
    resolved = os.path.expanduser(cwd.strip())
    if not os.path.isdir(resolved):
        return {"ok": False, "error": f"not a directory: {resolved}"}
    if platform == "codex":
        # Two startup pickers would each open on a row that ends the session,
        # which the card's first send or /model switch then commits:
        #   --no-daemon: "Background server has incompatible feature settings",
        #     on "3. Cancel", while Codex's shared background server runs at other
        #     feature settings than this build (it updates itself apart from the
        #     TUI — seen: a 0.162.1 daemon under the 0.160.0 TUI).
        #   check_for_update_on_startup=false: an update offer, on "1. Update
        #     now", which runs the installer in place of the session.
        r = tmux.new_window(resolved, ["codex", "--yolo", "--no-daemon",
                                       "-c", "check_for_update_on_startup=false"])
        # No -m or effort: a card runs on the default the host's ~/.codex/config.toml
        # sets (user 2026-12-14「不要写死， 就永远用默认。」).
    elif platform == "hmz":
        # Its first start asks, in a box over the composer, whether to send error
        # reports: answered yes here, where nobody has answered it.
        exe = tmux._resolve_cli("hmz")
        if exe:
            hmz.answer_reports(exe, resolved)
        # hmz finds its agents, claude and codex, off PATH by itself; their hooks
        # and Bash calls only look on PATH (an RLCR Stop hook runs codex).
        return tmux.new_window(resolved, ["hmz"], runs=("claude", "codex"))
    else:
        r = tmux.new_window(resolved, [*_CLAUDE_CMD, *(args or [])])
    # First spawn into a directory raises the CLI's folder-trust prompt, Codex's
    # under --yolo too.
    if r.get("ok") and r.get("pane_id"):
        r["trust"] = confirm_trust_prompt(r["pane_id"], platform=platform)
    return r


# Claude's startup gates: the blocking dialogs whose options carry no numbers.
# Arrows move the cursor, Enter commits it, and the cursor opens on "No, exit" —
# the row that quits the session. Each gate's affirmative row, keyed by the name
# a card shows while it waits on the gate:
#   trust prompt    "Quick safety check: Is this a project you created or one you
#                   trust?", raised the first time a session opens a directory,
#                   under `--dangerously-skip-permissions` too.
#   bypass warning  "Claude Code running in Bypass Permissions mode", raised by
#                   `--dangerously-skip-permissions` on a host whose
#                   ~/.claude/settings.json doesn't yet carry
#                   skipDangerousModePermissionPrompt — accepting it writes that.
# A gate is the whole screen, so both rows must sit at the bottom of the pane
# (see _last_rows): a session that only printed them has its composer below them.
_GATE_NO = "No, exit"
_GATES = {
    "trust prompt": "Yes, I trust this folder",
    "bypass warning": "Yes, I accept",
}

# Claude's first-run setup (theme, login, …), which a host with no Claude login
# opens on. Every step has this as the pane's first line. Not in _GATES: it has
# no Yes, only steps for a person to finish in a terminal.
_SETUP_RE = re.compile(r"\n*Welcome to Claude Code v\d")

# Raised over a running session at its next model call once the host is logged in
# to another Claude account than the session started under (2.1.354). Not in
# _GATES either: its rows say whose account goes on paying. The cursor opens on
# "Exit Claude Code", and Esc exits too. Going on under the new account asks once
# more, where Esc leads back to the first question.
_ACCOUNT_RE = re.compile(r"^\s*(?:This session belongs to another account\s*$"
                         r"|Continue this session as \S+@)", re.M)

# The option the cursor sits on, e.g. "❯ No, exit" (nbsp-padded on some builds).
_GATE_CURSOR_RE = re.compile(r"^[\s ]*[❯>][\s ]+(\S.*?)\s*$")

# Any one of these means a gate is on screen or still painting — enough to keep
# waiting, not enough to answer. A half-drawn gate shows its cursor row
# ("❯ No, exit") before the Yes row below it, and that ❯ is indistinguishable
# from a live composer's.
_GATE_HINTS = (_GATE_NO, *_GATES.values(), "Quick safety check")

_TRUST_WAIT = 6.0   # seconds to wait for the dialog to close after Enter


def composer_drawn(text: str, marker: str) -> bool:
    """Whether `text` shows a drawn composer: its CLI's `marker` (see
    tmux.COMPOSER_MARKERS), and no part of a Claude startup gate, whose cursor
    row draws the same "❯" (see _GATE_HINTS), nor a numbered picker in the
    composer's place (see picker_cursor_row)."""
    return (marker in text and not _gate_painting(text)
            and not picker_cursor_row(text, marker))


def picker_cursor_row(text: str, marker: str) -> str:
    """The row a numbered picker's cursor is on ("3. Cancel"), when that picker
    sits where the composer goes; "" otherwise.

    Both CLIs draw their composer glyph as the cursor of their numbered pickers
    too ("› 1. Trust and continue", "❯ 1. Yes"), and a picker takes the
    composer's place at the bottom of the pane — so the last line carrying
    `marker` is the composer only while it isn't a numbered row. Typing there
    and pressing Enter commits whatever row the cursor is on.

    A numbered row directly under a rule is still Claude's composer: its box
    opens with that rule, and a picker's cursor row always sits below the
    question it answers. The composer holds such a row whenever the last reply
    ended on a numbered choice — Claude then draws a dim "1. … 2. …" suggestion
    there (dim is lost in a plain capture) — or when a draft starts "1."."""
    lines = text.splitlines()
    i = next((i for i in range(len(lines) - 1, -1, -1) if marker in lines[i]), None)
    if i is None or (i > 0 and _HRULE_RE.match(lines[i - 1])):
        return ""
    m = re.match(rf"^[\s\xa0]*{re.escape(marker)}[\s\xa0]*(\d+\.[\s\xa0]+\S.*?)\s*$", lines[i])
    return m.group(1) if m else ""


def _wait_pane(pane: str, pred, timeout: float, poll: float) -> Optional[str]:
    """Re-capture `pane` every `poll` seconds until `pred(text)` holds and return
    that text — None once `timeout` passes first. A failed capture reads as ""."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        text = tmux.capture_pane(pane).get("text", "")
        if pred(text):
            return text
        time.sleep(poll)
    return None


def _escape_until(pane: str, is_closed, tries: int, settle: float) -> None:
    """Press Escape on `pane` — at most `tries` times, `settle` seconds apart —
    until a fresh capture, read before each press, satisfies `is_closed(text)`.
    A capture that fails ends it too: no more keys into a pane we can't read."""
    for _ in range(tries):
        cap = tmux.capture_pane(pane)
        if not cap.get("ok") or is_closed(cap.get("text", "")):
            return
        tmux.send_keys(pane, "Escape")
        time.sleep(settle)


def _last_rows(text: str) -> list[str]:
    """The pane's last three drawn rows: where a live dialog has its footer, and a
    startup gate its options too ("No, exit" and the Yes row)."""
    return [ln for ln in text.splitlines() if ln.strip()][-3:]


def gate_up(text: str) -> str:
    """Which gate a captured pane shows: a _GATES name or a patrol.BY_HAND one;
    "" for none."""
    if _SETUP_RE.match(text):
        return patrol.FIRST_RUN_SETUP
    rows = "\n".join(_last_rows(text))
    if "enter to confirm · esc to" in rows and _ACCOUNT_RE.search(_menu_region(text)):
        return patrol.ACCOUNT_CHANGED
    if _GATE_NO in rows:
        for gate, yes in _GATES.items():
            if yes in rows:
                return gate
    return ""


def _gate_painting(text: str) -> bool:
    """Whether any part of a startup gate is on screen (see _GATE_HINTS)."""
    return any(h in text for h in _GATE_HINTS)


def _gate_cursor_label(text: str) -> str:
    """Which gate option the cursor sits on; "" if it isn't on one. The composer
    and every queued message draw "❯ " too, so only the gates' own labels count."""
    for ln in _last_rows(text):
        m = _GATE_CURSOR_RE.match(ln)
        if m and (m.group(1) == _GATE_NO or m.group(1) in _GATES.values()):
            return m.group(1)
    return ""


def answer_gate(pane: str, gate: str) -> dict:
    """Answer startup gate `gate` (a _GATES name) in `pane` with its Yes row.

    A gate opens on "No, exit", so Enter goes only once the pane itself shows the
    cursor on the Yes row; Down steps it there (the list wraps). A pane that never
    gets there is left as it was found: a card stuck waiting is recoverable, a
    session killed by a blind Enter is not.
    """
    yes = _GATES[gate]
    for _ in range(3):  # two rows: any cursor reaches Yes within two Downs
        cap = tmux.capture_pane(pane)
        if not cap.get("ok"):
            return {"ok": False, "error": "could not read the pane"}
        if gate_up(cap["text"]) != gate:
            # Answered already — by an earlier click of ours, or in the terminal.
            return {"ok": True, "answered": False, "note": f"no {gate} on screen"}
        if _gate_cursor_label(cap["text"]) == yes:
            break
        tmux.send_keys(pane, "Down")
        time.sleep(_KEY_SETTLE)
    else:
        return {"ok": False, "error": f"could not move the cursor onto '{yes}'"}

    r = tmux.send_keys(pane, "Enter")
    if not r.get("ok"):
        return r
    # An unreadable pane ("") is not a closed dialog.
    if _wait_pane(pane, lambda t: bool(t) and gate_up(t) != gate,
                  _TRUST_WAIT, _DIALOG_POLL) is not None:
        return {"ok": True, "answered": True, "label": yes}
    return {"ok": False, "error": f"the {gate} did not close"}


_TRUST_PROMPT_POLL = 0.3


def confirm_trust_prompt(pane_id: str, attempts: int = 20, platform: str = "claude") -> dict:
    """Answer the folder-trust prompt of the CLI (`platform`) just launched in
    `pane_id`, if it comes up: nobody is watching a detached pane, and the
    directory is one the dashboard's cwd filter admitted and the user picked.

    Claude's other startup gate, the Bypass Permissions warning, is left on
    screen: accepting it writes a standing setting into the host's
    ~/.claude/settings.json, which is the user's to give — once per host, from
    the card's button (respond_permission).

    Polling ends at the prompt, at a drawn composer (already trusted — no prompt
    is coming), or after `attempts`. Returns {answered, waited, reason}; never
    raises.
    """
    if not pane_id:
        return {"answered": False, "waited": 0.0, "reason": "no pane"}
    prompt_up, answer = ((codex_trust_prompt_up, answer_codex_trust_prompt)
                         if platform == "codex" else
                         (lambda t: gate_up(t) == "trust prompt",
                          lambda p: answer_gate(p, "trust prompt")))
    waited = 0.0
    for _ in range(attempts):
        text = tmux.capture_pane(pane_id).get("text", "")
        marker = tmux.composer_marker(platform, text)
        if prompt_up(text):
            time.sleep(_DIALOG_ARM_SETTLE)
            waited += _DIALOG_ARM_SETTLE
            r = answer(pane_id)
            return {"answered": bool(r.get("answered")), "waited": round(waited, 2),
                    "reason": "" if r.get("ok") else r.get("error", "")}
        # Codex draws a bare composer for a moment before it raises the prompt
        # (~0.4s on 0.160.0); its status line comes only once it has settled.
        if composer_drawn(text, marker) and (platform != "codex" or codex_status_model(text)):
            return {"answered": False, "waited": round(waited, 2), "reason": "already trusted"}
        time.sleep(_TRUST_PROMPT_POLL)
        waited += _TRUST_PROMPT_POLL
    return {"answered": False, "waited": round(waited, 2), "reason": "no prompt"}


# Claude's permission prompt is a numbered select list:
#   ❯ 1. Yes
#     2. Yes, and don't ask again …
#     3. No, and tell Claude what to do differently (esc)
# "deny" is Escape rather than "3", which would drop the session into a "tell me
# what to do" text prompt.
_PERM_KEYS = {
    "approve": ["1"],
    "approve_always": ["2"],
    "deny": ["Escape"],
}


def _pane_of(w) -> tuple[Optional[str], Optional[dict]]:
    """(pane, None) for the tmux pane window `w` runs in, or (None, an error
    result) saying why there is none to drive."""
    if not w.tty:
        return None, {"ok": False, "error": "no tty for this session"}
    pane = tmux.pane_for_tty(w.tty)
    if pane is None:
        return None, {"ok": False, "error": "session not in a tmux pane"}
    return pane, None


def respond_permission(w, choice: str) -> dict:
    """Answer the dialog in window `w`'s tmux pane.

    Usually that is the numbered permission prompt, answered with its digit. A
    startup gate has no numbers and a digit lands on nothing, so approving one
    drives its cursor (answer_gate). "deny" is Escape for all of them: on a gate
    that ends the session, which is what refusing it means.
    """
    keys = _PERM_KEYS.get(choice)
    if keys is None:
        return {"ok": False, "error": f"unknown choice '{choice}' (expected: {', '.join(_PERM_KEYS)})"}
    pane, err = _pane_of(w)
    if err:
        return err
    if choice in ("approve", "approve_always"):
        cap = tmux.capture_pane(pane)
        gate = gate_up(cap["text"]) if cap.get("ok") else ""
        if gate in patrol.BY_HAND:
            return {"ok": False, "error": patrol.BY_HAND[gate]}
        if gate:
            r = answer_gate(pane, gate)
            r["choice"] = choice
            return r
    r = tmux.send_keys(pane, *keys)
    r["choice"] = choice
    return r


# A numbered menu option line, e.g. "❯ 1. Yes" or "  2. 绿色". The leading
# cursor/whitespace (incl. nbsp) is stripped; group 1 = number, group 2 = label.
_MENU_OPT_RE = re.compile(r"^[\s ❯>*]*(\d+)\.[\s ]+(.*\S)\s*$")


# A multiSelect option carries a checkbox prefix, e.g. "[ ] Red" / "[✔] Green".
# Group 1 = the marker char (empty/space ⇒ unchecked), group 2 = the real label.
_CHECKBOX_RE = re.compile(r"^\[([^\]]?)\]\s+(.*\S)\s*$")

# The line heading an AskUserQuestion picker, which anchors the *current*
# question: its tab strip ("←  ☐ Colors  ✔ Submit  →", ☐/☒ = unanswered/answered)
# or, since 2.1.33x, "Ask · Colors" for one question and "Ask  Size ✔   Pets
# Submit" for several.
_PICKER_HEADER_RE = re.compile(r"[☐☒]|^\s*Ask(?: · |\s{2,})\S")

# The row under a multiSelect picker's options that moves on: "Submit" (the last
# question) or "Next".
_ACTION_ROW_RE = re.compile(r"^[\s❯]*(?:Submit|Next)\s*$")


# What marks a live answerable menu, as (parse mode, phrases that must all be
# present), in the order parse_pane_menu prefers them when several are found.
_MENU_MARKERS = (
    ("question", ("↑/↓ to navigate",)),           # AskUserQuestion picker footer
    ("permission", ("Do you want to proceed",)),
    ("review", ("Ready to submit your answers",)),  # multiSelect review screen (no footer)
    # Startup "resume from summary vs full" picker. "Enter to confirm" marks a
    # choice awaiting an answer (informational overlays say "Esc to dismiss").
    # Matched without its E: /rate-limit-options draws "enter to confirm".
    ("confirm", ("nter to confirm",)),
)

# Footer / instruction chrome around a menu's options: each marker's lead
# phrase, plus the hints drawn beside them.
_MENU_HINT_RE = re.compile("|".join(map(re.escape, (
    *(phrases[0] for _, phrases in _MENU_MARKERS),
    "Ready to submit", "Esc to cancel", "Tab to amend", "ctrl+e to explain",
    "Enter to set", "↑/↓",
))), re.I)


# Top-left / bottom-left corners of a box-drawn panel (square or rounded).
_BOX_TL = ("┌", "╭")
_BOX_BL = ("└", "╰")


def _strip_side_preview(lines: list[str]) -> list[str]:
    """Crop a right-aligned preview/description panel out of a picker capture.

    AskUserQuestion options that carry a preview render side-by-side: the option
    list on the left, a box-drawn panel on the right that Claude often folds with
    '✂ N lines hidden'. Captured into one pane, each option row also carries the
    panel border, e.g. '1. Per-item adaptive        ┌──────────┐'.

    The panel is the block whose top-left and bottom-left corners share a column
    (> 0, so a full-width frame is ignored). Only its own rows are cut: the
    question above and the footer below span the full width.
    """
    top_row = top_col = bot_row = None
    for i, ln in enumerate(lines):
        if top_row is None:
            j = min((ln.find(c) for c in _BOX_TL if ln.find(c) > 0), default=-1)
            if j > 0:
                top_row, top_col = i, j
        if top_row is not None and i >= top_row:
            if any(ln.find(c) == top_col for c in _BOX_BL):
                bot_row = i
    if top_row is None or bot_row is None or bot_row < top_row:
        return lines
    out = list(lines)
    for i in range(top_row, bot_row + 1):
        out[i] = out[i][:top_col].rstrip()
    return out


def _menu_region(text: str) -> str:
    """The part of `text` a live menu can be in: below the last framed composer.

    Replies and tool output often quote menu footers (or entire pickers), and a
    draft can too. Both box borders are required so a picker's own ❯ row isn't
    mistaken for an input box.

    "" under the /model dialog: the user opened it, nothing is asking, but since
    v2.1.356 its footer says "↑/↓ to navigate" like a question's.
    """
    lines = text.splitlines()
    for i in range(len(lines) - 1, 0, -1):
        if lines[i].lstrip().startswith("❯") and _HRULE_RE.match(lines[i - 1]):
            end = next((j for j in range(i + 1, len(lines))
                        if _HRULE_RE.match(lines[j])), None)
            if end is not None:
                text = "\n".join(lines[end + 1:])
                break
    return "" if any(map(_MODEL_DIALOG_FOOTER_RE.search, _last_rows(text))) else text


def parse_pane_menu(text: str) -> Optional[dict]:
    """Parse an interactive menu (AskUserQuestion picker / permission prompt /
    multiSelect submit-review) out of a captured tmux pane, or None if no menu
    is currently on screen.

    The pending question/permission is NOT written to the transcript until it's
    resolved, so the live screen is the only place its options exist. Returns
    {kind, prompt, options:[{num, label[, checked]}], multi}.

    For a multiSelect picker `multi` is True and each option carries a `checked`
    bool. There a digit or Enter TOGGLES an option; Tab moves on — to the next
    question or the "Submit answers / Cancel" review (which parses as a plain
    picker), or, on a lone question since 2.1.33x, to its Submit row, where
    Enter submits.
    """
    lines = _strip_side_preview(_menu_region(text).split("\n"))
    # Line of each marker's last match — the current picker is the lowest.
    last: dict[str, int] = {}
    for i, ln in enumerate(lines):
        for m, phrases in _MENU_MARKERS:
            if all(p in ln for p in phrases):
                last[m] = i
    mode = next((m for m, _ in _MENU_MARKERS if m in last), None)
    if mode is None:
        return None
    idx = last[mode]

    if mode == "question":
        # Anchor to the current question: the last tab header above the footer,
        # so older pickers' options sitting in scrollback aren't merged in.
        header_idx = max((i for i in range(idx) if _PICKER_HEADER_RE.search(lines[i])),
                         default=None)
        lo = (header_idx + 1) if header_idx is not None else 0
        hi = idx
    elif mode == "permission":
        header_idx = idx
        lo, hi = idx + 1, len(lines)
    elif mode == "confirm":  # startup picker; options sit above the footer
        # Anchor the prompt to the divider rule just above the options so the
        # transcript text scrolled in above it isn't swept into the prompt.
        header_idx = next((i for i in range(idx - 1, -1, -1)
                           if _HRULE_RE.match(lines[i])), None)
        lo, hi = (header_idx + 1 if header_idx is not None else 0), idx
    else:  # review — multiSelect confirmation ("1. Submit answers / 2. Cancel")
        header_idx = next((i for i in range(idx + 1)
                           if "Review your answers" in lines[i]), idx)
        lo, hi = idx, len(lines)

    opt_lines: list[tuple[int, int, str]] = []  # (line_idx, num, label)
    for i in range(lo, hi):
        m = _MENU_OPT_RE.match(lines[i])
        if m:
            opt_lines.append((i, int(m.group(1)), m.group(2).strip()))
    if not opt_lines:
        return None

    # Start at the last option numbered 1 (current picker), then take the
    # contiguous increasing run; fall back to all captured options if the "1."
    # scrolled off entirely.
    start_pos = next((k for k in range(len(opt_lines) - 1, -1, -1) if opt_lines[k][1] == 1), 0)
    run = [opt_lines[start_pos]]
    for tup in opt_lines[start_pos + 1:]:
        if tup[1] == run[-1][1] + 1:
            run.append(tup)
        else:
            break
    first_opt_line = run[0][0]

    def _meaningful(s):
        core = s.replace(" ", "")
        if not core:
            return False
        # skip pure divider / box-drawing lines
        return not all(c in "-=." or 0x2014 <= ord(c) <= 0x2027 or 0x2500 <= ord(c) <= 0x257F for c in core)

    # A multiSelect option's [ ]/[✔] checkbox is split off its label. The wrapped
    # description Claude prints under an option's title becomes its `detail`.
    run_idx = [t[0] for t in run]

    def _detail_for(k: int) -> str:
        d_hi = run_idx[k + 1] if k + 1 < len(run_idx) else hi
        parts = []
        for i in range(run_idx[k] + 1, d_hi):
            ln = lines[i]
            if (_MENU_OPT_RE.match(ln) or _ACTION_ROW_RE.match(ln)
                    or _MENU_HINT_RE.search(ln)):
                continue
            t = ln.replace("\xa0", " ").strip()
            if _meaningful(t):
                parts.append(t)
        return " ".join(parts).strip()

    options: list[dict] = []
    multi = False
    for k, (_, n, label) in enumerate(run):
        cb = _CHECKBOX_RE.match(label)
        if cb:
            multi = True
            opt = {"num": n, "label": cb.group(2).strip(),
                   "checked": bool(cb.group(1).strip())}
        else:
            opt = {"num": n, "label": label}
        detail = _detail_for(k)
        if detail:
            opt["detail"] = detail
        options.append(opt)

    if mode == "permission":
        prompt = lines[idx].replace("\xa0", " ").strip()
    else:
        # A question picker's header line is its tab strip, not question text.
        start = lo if mode == "question" else (header_idx or 0)
        parts = []
        for i2 in range(start, first_opt_line):
            # A long question is drawn with a "│" bar down its left edge.
            t = lines[i2].replace("\xa0", " ").strip().lstrip("│").strip()
            if _meaningful(t):
                parts.append(t)
        prompt = " ".join(parts).strip()
    return {
        "kind": "permission" if mode == "permission" else "question",
        "prompt": prompt,
        "options": options,
        "multi": multi,
    }


def _menu_markers_present(text: str) -> bool:
    """Whether the current UI, excluding composer/history, shows menu markers."""
    text = _menu_region(text)
    return any(all(p in text for p in phrases) for _, phrases in _MENU_MARKERS)


def pane_dialog(tty: Optional[str]) -> Optional[dict]:
    """What `tty`'s pane is showing: {menu, gate}. None (no tty / no pane / failed
    capture) means "can't verify": callers keep trusting the registry.

    Claude's session registry reports waitingFor="dialog open" for ANY open
    overlay — including informational ones like the /goal panel, which has no
    options and doesn't block the agent. `menu` tells a real picker from those;
    `gate` names the startup gate on screen ("" for none), so a card can say which
    dialog it is stuck on.
    """
    text = tmux.capture_tty(tty)
    if text is None:
        return None
    gate = gate_up(text)
    return {"menu": bool(gate) or _menu_markers_present(text), "gate": gate}


def get_pane_menu(w) -> Optional[dict]:
    """Return the live interactive menu in window `w`'s pane, or None.

    Two captures: the visible viewport confirms a menu is *currently* active
    (an answered picker left in scrollback must not be reported), then a
    scrollback capture recovers options that scrolled above the fold.
    """
    pane, err = _pane_of(w)
    if err:
        return None
    visible = tmux.capture_pane(pane)
    if not visible["ok"]:
        return None
    vis = visible["text"]
    if not _menu_markers_present(vis):
        return None
    full = tmux.capture_pane(pane, scrollback=80)
    return parse_pane_menu(full["text"] if full["ok"] else vis)


# A horizontal rule (the input box's top/bottom border): ≥8 box/dash chars, and
# on a renamed session the top border carries the name near its right end
# ("──────── my-card ─").
_HRULE_RE = re.compile(r"^\s*[─—\-]{8,}(?: \S.*? [─—\-]+)?\s*$")
# A queued message line: indented "❯ <text>". The leading whitespace is what
# distinguishes it from the column-0 active prompt and the in-box input line.
_QUEUED_RE = re.compile(r"^\s+❯[ \t]+(\S.*?)\s*$")


def _above_input_box(text: str) -> list[str]:
    """The lines of `text` above the input box, which the two lowest rules
    bracket; none when no box is drawn."""
    lines = text.split("\n")
    rules = [i for i, ln in enumerate(lines) if _HRULE_RE.match(ln)]
    return lines[:rules[-2]] if len(rules) >= 2 else []


def parse_pane_queue(text: str) -> list[str]:
    """Best-effort list of prompts Claude shows as queued, from a captured pane.

    Claude renders the 2nd-and-later queued messages as indented "❯ <text>"
    lines stacked directly above the input box (whose placeholder becomes "Press
    up to edit queued messages"). The *first* one renders inconsistently (column-0
    "❯ …" mixed into the output, or indented with no "❯") and may be missed: the
    reliable half of the queue comes from core.promptqueue, not this scrape.
    """
    items: list[str] = []
    for line in reversed(_above_input_box(text)):
        m = _QUEUED_RE.match(line)
        if not m:
            break  # block is contiguous; first non-queued line ends it
        items.append(m.group(1))
    return items[::-1]


def get_pane_queue(tty: Optional[str]) -> list[str]:
    """Queued-message texts scraped live from `tty`'s pane (empty on any miss)."""
    return parse_pane_queue(tmux.capture_tty(tty) or "")


# The built-in you-should-know plugin draws its suggestion above the input box:
# a "✦ <tag> · <line>" head at column 0, wrapped lines indented under the star,
# then an indented "1: Learn more  2: Knew this already  0: Dismiss" row. The
# layout is read off the plugin's render code (Claude Code 2.1.317).
_TIP_HEAD = "✦"
_TIP_BUTTONS_RE = re.compile(r"^\d: \S")


def parse_pane_tip(text: str) -> Optional[str]:
    """The you-should-know suggestion showing above the input box, or None.

    The plugin never writes it to the transcript, so the pane is the only place
    to read it. Its block is the run of non-blank lines nearest the box's top
    border; a block not headed by ✦ is something else (spinner, output). Queued
    messages can share that run and the button row says nothing, so both drop.
    """
    lines = _above_input_box(text)
    i = len(lines) - 1
    while i >= 0 and not lines[i].strip():
        i -= 1
    end = i + 1
    while i >= 0 and lines[i].strip():
        i -= 1
    block = lines[i + 1:end]
    if not block or not block[0].startswith(_TIP_HEAD):
        return None
    body = [block[0][len(_TIP_HEAD):].strip()]
    body += [ln.strip() for ln in block[1:]
             if not _QUEUED_RE.match(ln) and not _TIP_BUTTONS_RE.match(ln.strip())]
    return " ".join(b for b in body if b) or None


def get_pane_tip(tty: Optional[str]) -> Optional[str]:
    """The you-should-know suggestion on `tty`'s pane (None on any miss)."""
    return parse_pane_tip(tmux.capture_tty(tty) or "")


# Keys the dashboard may send into an interactive menu: navigation and selection
# only, so the endpoint can't type arbitrary input — free text goes through
# send_prompt instead.
_MENU_KEYS = {"Enter", "Escape", "Up", "Down", "Space", "Tab"} | {str(n) for n in range(0, 10)}

# How long Claude Code's own (graceful) Esc interrupt gets before the wrapper
# counts as wedged: long enough not to pre-empt a merely slow one, short enough
# not to stall the Esc button.
_INTERRUPT_ESCALATE_WAIT = 1.5


def _escalate_stuck_interrupt(pid: int) -> Optional[dict]:
    """After the graceful Escape, SIGKILL any Bash-tool wrapper wedged on an
    uninterruptible (D-state) child. Returns a report only if it killed one.

    Claude Code's interrupt SIGINTs the running tool — useless when the tool's
    `bash -c` is blocked on a D-state child (e.g. nvidia-smi on a wedged GPU
    driver): the wrapper ignores SIGINT while waiting on a foreground child, and
    the D child is immune to all signals. Claude Code awaits the wrapper's exit,
    so reaping that unwinds the turn; the D child reparents to init and clears
    when the driver recovers.
    """
    if not uninterruptible_wrappers(pid):
        return None  # nothing signal-proof here — the graceful Escape suffices
    time.sleep(_INTERRUPT_ESCALATE_WAIT)  # let Claude Code's own interrupt try first
    wrappers = uninterruptible_wrappers(pid)
    if not wrappers:
        return None  # graceful path cleared it after all — don't kill anything
    killed = []
    for wp in wrappers:
        try:
            os.kill(wp, signal.SIGKILL)
            killed.append(wp)
        except OSError:
            pass  # already gone, or another user's process — skip it
    if not killed:
        return None
    return {"escalated": True, "killed_wrappers": killed}


def send_menu_keys(w, keys: list[str]) -> dict:
    """Send a short sequence of whitelisted menu keys into window `w`'s tmux pane."""
    if not keys:
        return {"ok": False, "error": "no keys"}
    if len(keys) > 12:
        return {"ok": False, "error": "too many keys"}
    bad = [k for k in keys if k not in _MENU_KEYS]
    if bad:
        return {"ok": False, "error": f"disallowed keys: {', '.join(bad)}"}
    pane, err = _pane_of(w)
    if err:
        return err
    # A settled /btw answer exists only in the overlay this Escape closes, so
    # archive it first. A still-answering aside is NOT waited for: the user is
    # interrupting, and delaying that would be worse than losing the aside.
    if "Escape" in keys:
        _archive_open_aside(pane, w.session_id, settle_wait=0)
    # One send-keys per key: keys sent together reach the CLI in one read, and a
    # picker takes a burst like "12" as pasted text, not two presses. The pause
    # lets a dialog that one key redrew (the next question) arm before the next.
    for i, k in enumerate(keys):
        if i:
            time.sleep(_DIALOG_ARM_SETTLE)
        result = tmux.send_keys(pane, k)
        if not result.get("ok"):
            break
    # A bare Esc is an interrupt, and can't reach a turn wedged on a D-state child.
    if result.get("ok") and keys == ["Escape"]:
        escalated = _escalate_stuck_interrupt(w.pid)
        if escalated:
            result = {**result, **escalated}
    return result


# A /btw answer stays up as a modal overlay ("Esc to close") until dismissed — it
# does NOT auto-close after answering. Text pasted into the pane meanwhile goes to
# the overlay's key handling, not the composer: the prompt is silently lost, and
# the stray keys destroy the aside itself.
_OVERLAY_DISMISS_TRIES = 4      # Escape + re-check, a few times
_OVERLAY_DISMISS_SETTLE = 0.15  # let the overlay tear down before re-capturing


# An aside's answer exists ONLY in its overlay. Before Escaping, give a
# still-generating one a bounded window to settle, then archive it.
_ASIDE_SETTLE_WAIT = 10.0   # max seconds to wait for "Answering…" to finish
_ASIDE_SETTLE_POLL = 0.4


def _archive_open_aside(pane: str, session_id: Optional[str],
                        settle_wait: float = _ASIDE_SETTLE_WAIT) -> None:
    """Latch the /btw aside on `pane` to the archive before it gets dismissed,
    waiting up to `settle_wait` for an answer still generating. One that never
    settles is lost: a bounded loss beats an unbounded stall of the prompt the
    user is trying to send."""
    if not session_id:
        return
    deadline = time.time() + settle_wait
    while True:
        text = tmux.capture_pane(pane).get("text", "")
        if not btwscreen.overlay_open(text):
            return  # no overlay — nothing at risk
        if btwscreen.overlay_settled(text):
            break  # settled — archivable
        if time.time() >= deadline:
            return
        time.sleep(_ASIDE_SETTLE_POLL)
    btwcapture.capture_sync(pane, session_id)


# A prompt injected before the TUI paints its composer is lost or, worse, doubled:
# the pty buffers the keystrokes unread, the landed-verify retry's clearing keys
# sit inert in the same buffer as the text they were meant to clear, and both
# copies pour into the composer when the TUI wakes (seen live: boot takes seconds
# on a shared filesystem, past the whole landed-verify window). So never type
# until the CLI's composer marker (tmux.COMPOSER_MARKERS) is on screen.
_COMPOSER_READY_TIMEOUT = 15.0
_COMPOSER_READY_POLL = 0.5

# Claude's Rewind panel replaces the composer wholesale and eats every injected
# key until dismissed. Double-Escape opens it: two presses of the board's own Esc
# button on an idle card are enough. With checkpoints it draws its own
# `❯ (current)` cursor row, so the last ❯ on screen sits INSIDE the panel;
# detection is by whole lines instead. A bare "Rewind" header, and as the last
# non-empty line either a footer ("Esc to cancel" / "Enter to continue · Esc to
# cancel") or, on v2.1.216 with nothing to restore, that cursor row
# (fixtures/rewind_panel_no_footer.txt). The composer's status line matches none.
_REWIND_HEADER = "Rewind"
_REWIND_FOOTER = "sc to cancel"  # v2.1.356: "esc to cancel"
_REWIND_CURRENT_ROW = "❯ (current)"


def _rewind_panel_open(text: str) -> bool:
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if not lines or not any(ln == _REWIND_HEADER for ln in lines):
        return False
    return _REWIND_FOOTER in lines[-1] or lines[-1] == _REWIND_CURRENT_ROW


def _wait_composer_ready(pane: str, platform: str) -> Optional[str]:
    """Block until `pane` shows the composer of `platform`'s CLI, dismissing a
    Rewind panel if that's what is covering it, and return the glyph it opens
    with (tmux.composer_marker). None when the composer never appears: a pane
    without one eats or doubles what is typed. Fails open, with the CLI's first
    glyph, when the pane can't be captured (the landed-verify downstream still
    guards the actual send)."""
    deadline = time.time() + _COMPOSER_READY_TIMEOUT
    while True:
        cap = tmux.capture_pane(pane)
        if not cap.get("ok"):
            return tmux.composer_marker(platform)
        text = cap.get("text", "")
        marker = tmux.composer_marker(platform, text)
        if _rewind_panel_open(text):
            tmux.send_keys(pane, "Escape")
        elif marker in text and not picker_cursor_row(text, marker):
            return marker
        if time.time() >= deadline:
            return None
        time.sleep(_COMPOSER_READY_POLL)


_BLOCKER_ESC_SETTLE = 0.3   # seconds for an overlay to disappear after an Esc
_BLOCKER_ESC_TRIES = 3


def _diagnose_blocker(text: str) -> Optional[dict]:
    """The overlay covering `text`'s composer as {label, warn}, or None if it's
    clear. `warn` flags one whose Esc is destructive (a live menu — Esc denies
    the pending tool call). Most specific first, so the broad menu markers never
    shadow the /model dialog."""
    if _rewind_panel_open(text):
        return {"label": "a Rewind panel", "warn": False}
    if _MODEL_DIALOG_FOOTER_RE.search(text):
        return {"label": "a /model dialog", "warn": False}
    if btwscreen.overlay_open(text):
        return {"label": "a /btw aside", "warn": False}
    if tmux.goal_panel_open(text):
        # Esc only closes the panel; the goal itself stays set.
        return {"label": "the /goal panel", "warn": False}
    if _codex_rate_limit_prompt_open(text):
        return {"label": "Codex's “Approaching rate limits” prompt", "warn": False}
    if _menu_markers_present(text):
        return {"label": "a permission/choice menu", "warn": True}
    return None


_NOT_READING_ERROR = ("prompt text never landed: the CLI has stopped reading its "
                      "input — it is hung (a stalled filesystem, a blocking call) "
                      "or its host is overloaded. Nothing was sent; the typed text "
                      "clears itself when the CLI wakes.")


def _unlanded_error(text: str, marker: str) -> str:
    """Why a landed-verify failed with no classifiable blocker, read off the
    composer `marker` opens — specific enough to act on without opening tmux."""
    content = tmux._composer_text(text, marker)
    if content is None:
        return ("prompt text never landed: no composer marker on screen — the "
                "TUI is still starting, mid-redraw, or a full-screen view "
                "replaced the prompt")
    if content:
        snippet = content if len(content) <= 60 else content[:57] + "…"
        return ("prompt text never landed: the composer holds other text "
                f"({snippet!r}) — an unrecognized overlay drawing its own {marker} "
                "cursor, or someone is typing in this pane")
    tail = next((ln.strip() for ln in reversed(text.splitlines()) if ln.strip()), "")
    return ("prompt text never landed: the composer stayed empty — the pane "
            "dropped the keystrokes (busy re-render) or an unrecognized "
            f"overlay ate them (screen tail: {tail!r})")


def _gate_refusal(text: str) -> Optional[dict]:
    """What a send comes to when the captured pane `text` shows a gate, None when it
    shows none. The Esc that clears any other overlay ends the session on a gate."""
    gate = gate_up(text)
    if not gate:
        return None
    return {"ok": False, "error": "send blocked: " + patrol.BY_HAND.get(
        gate, f"Claude's {gate} is open on this pane — answer it on the card, then resend.")}


def _clear_blocker(pane: str, text: str) -> Optional[dict]:
    """Esc away a cancellable overlay covering the composer of `pane`, which
    shows `text`.

    Returns the diagnosed blocker with an added `cleared` flag, or None when the
    composer was already clear. Some blockers (the /model dialog) draw their own ❯
    cursor, so this must run before _wait_composer_ready, which would mistake it
    for a ready composer."""
    b = _diagnose_blocker(text)
    if b is None:
        return None
    for _ in range(_BLOCKER_ESC_TRIES):
        tmux.send_keys(pane, "Escape")
        time.sleep(_BLOCKER_ESC_SETTLE)
        cap = tmux.capture_pane(pane)
        if not cap.get("ok") or _diagnose_blocker(cap["text"]) is None:
            return {**b, "cleared": True}
    return {**b, "cleared": False}


def prompt_text(text: str) -> str:
    """Single-line text for both terminal injection and sent-message tracking.

    Pasted control bytes can become editing keys or disappear in the TUI,
    making landed verification compare against text the composer cannot show.
    Unicode text stays (including emoji joiners).
    """
    text = (text or "").replace("\r\n", "\n")
    text = re.sub(r"[\r\n\t]", " ", text)
    return re.sub(r"[\x00-\x1f\x7f-\x9f]", "", text).strip()


def send_prompt(w, text: str) -> dict:
    """Inject a single-line prompt into the tmux pane window `w` runs in."""
    pane, err = _pane_of(w)
    return _send_prompt_to(w, pane, text, err)


def _send_prompt_to(w, pane: Optional[str], text: str,
                    err: Optional[dict] = None) -> dict:
    """send_prompt into window `w`'s already-resolved `pane` — or, with `err`,
    the reason it couldn't be resolved. Every failure is traced to the
    send-debug log."""
    r = err or _send_prompt_inner(w, pane, text)
    if not r.get("ok"):
        tmux._send_debug(f"send pid={w.pid} len={len(text or '')} "
                         f"tail={(text or '')[-60:]!r} FAILED: {r.get('error')!r}")
    return r


def _send_prompt_inner(w, pane: str, text: str) -> dict:
    # If the TUI exited or was suspended (Ctrl-Z, crash), the pane's foreground
    # process is its parent shell: a stale composer marker in the scrollback can
    # fool the landed check, and the submit Enter would EXECUTE the prompt as a
    # shell command. Anything unrecognized fails open.
    fg = (tmux.pane_current_command(pane) or "").lstrip("-")
    if fg in _SHELL_COMMS:
        return {"ok": False,
                "error": f"pane is at a shell prompt ({fg}) — TUI not running"}
    collapsed = prompt_text(text)
    if not collapsed:
        return {"ok": False, "error": "prompt is empty"}
    if len(collapsed) > _MAX_PROMPT_CHARS:
        return {"ok": False, "error": f"prompt too long (max {_MAX_PROMPT_CHARS} chars)"}
    # Copy-mode intercepts every key we're about to send (including the aside
    # Escapes below), so leave it before touching the pane at all.
    tmux.exit_copy_mode(pane)
    # hmz takes no line while it asks something in a box, and the box draws over
    # its ❯ row, so a paste would read as "the composer holds other text ('│')".
    # Not Esc'd away like Claude's overlays: what it asks (whether to send error
    # reports, whether to save) is the user's to answer.
    if w.platform == "hmz":
        asked, keys, _ = hmz.held(w)
        if asked:
            return {"ok": False,
                    "error": f"send blocked: hmz is asking “{asked}” ({keys}) — "
                             "answer it in its terminal, then resend."}
    # A /btw aside still open over the pane would swallow this prompt; its answer
    # lives nowhere else, so archive it before closing it.
    _archive_open_aside(pane, w.session_id)
    _escape_until(pane, lambda t: not btwscreen.overlay_open(t),
                  _OVERLAY_DISMISS_TRIES, _OVERLAY_DISMISS_SETTLE)
    screen = tmux.capture_pane(pane).get("text", "")
    if refusal := _gate_refusal(screen):
        return refusal
    # Remember what was closed, so the outcome can name it (and warn when that
    # meant denying a pending permission prompt).
    blocker = _clear_blocker(pane, screen)
    if blocker and not blocker["cleared"]:
        return {"ok": False,
                "error": f"send blocked: {blocker['label']} is still open on "
                         "this pane — press Esc on the card, then resend."}
    # Every composer read from here on — ready, landed, sent, what went wrong —
    # anchors on the glyph it was drawn with (see tmux.COMPOSER_MARKERS).
    marker = _wait_composer_ready(pane, w.platform)
    if marker is None:
        text = tmux.capture_pane(pane).get("text", "")
        row = picker_cursor_row(text, tmux.composer_marker(w.platform, text))
        if row:
            return {"ok": False,
                    "error": f"send blocked: a picker is open on this pane, its cursor "
                             f"on “{row}” — answer it in the terminal, then resend."}
        return {"ok": False,
                "error": "composer not on screen — TUI still starting or a "
                         "full-screen dialog is covering it; prompt not sent"}
    # Both TUIs can silently lose an injected prompt when the pane is busy: Codex
    # swallows an Enter glued to the pasted text (hence the size-scaled settle),
    # and Claude drops the injected keystrokes outright mid-re-render, so the Enter
    # submits nothing and no transcript shows it. For Claude, verify the text
    # landed before pressing Enter and that the composer emptied after.
    if w.platform == "codex":
        settle = tmux.codex_enter_settle(len(collapsed))
        res = tmux.send_text(pane, collapsed, settle_before_enter=settle, marker=marker)
    elif w.platform == "hmz":
        # Same ❯ composer as Claude, but Claude's clear-and-retype races hmz's
        # slow per-key intake and loses the prompt while reporting it sent; this
        # path pastes once and waits for hmz's own record of the line — or for
        # what hmz says on screen instead of running it.
        res = tmux.send_text_confirmed(
            pane, collapsed, hmz.prompt_taken(w.pid, w.cwd, collapsed, pane), marker,
            refused=lambda: hmz.refused(w.pid, w.cwd, pane, collapsed),
        )
    else:
        res = tmux.send_text(pane, collapsed, verify_landed=True, marker=marker)
    # A blocker may have (re)surfaced between the clear above and the send: name
    # it. With none, describe the pane's shape (_unlanded_error).
    if not res.get("ok"):
        if res.get("reason") == "unconfirmed":
            return res  # not to be resent, which every message below asks for
        cap = tmux.capture_pane(pane)
        if cap.get("ok"):
            if refusal := _gate_refusal(cap["text"]):
                return refusal
            b = _diagnose_blocker(cap["text"])
            if b:
                return {"ok": False,
                        "error": f"send blocked: {b['label']} is open on this "
                                 "pane — press Esc on the card, then resend."}
            if res.get("reason") == "unlanded":
                if not tmux._cli_read_all(pane):
                    return {"ok": False, "error": _NOT_READING_ERROR}
                return {"ok": False, "error": _unlanded_error(cap["text"], marker)}
        return res
    # Delivered. If we had to auto-close a blocker to get here, say so.
    if blocker:
        note = f"sent — {blocker['label']} was open, auto-closed it and resent."
        if blocker["warn"]:
            note += " ⚠ this may have denied a pending tool-permission prompt."
        return {**res, "note": note}
    return res


# Claude repaints this welcome block on startup and after every /clear:
#
#      ▐▛███▛█   Claude Code v2.1.259
#     ▝▜██████▀  Opus 5 (1M context) with xhigh effort · Claude Max
#       ▝▝ ▝▝    /home/u/work/claude-board
#
# Its middle line is the only place a session that hasn't answered yet says which
# model it is on: the transcript names a model on assistant rows and nowhere else,
# and /clear starts a FRESH transcript.
_BANNER_HEAD_RE = re.compile(r"(?<!Welcome to )Claude Code v\d")  # not _SETUP_RE's
# Left gutter of the banner: the block glyphs of the logo and the spaces around
# them. Stripped off both ends, which also trims the pane's right-edge padding.
_BANNER_GUTTER = "▐▛▜▝▘▗▖▀▄█▁▂▃▅▆▇ \t"
_BANNER_SCROLLBACK = 200   # a not-yet-answered session's banner is still near the fold
_BANNER_LABEL_MAX = 40     # "Opus 5 (1M context)" and friends; longer means misparse


# A context-window qualifier on the banner's model name: "Opus 5 (1M context)".
# Dropped, because the transcript — the readout's other source — never carries
# one (see transcripts.pretty_model): the label would change the moment the
# session first replies, which on a board is how a model SWITCH looks.
_BANNER_QUALIFIER_RE = re.compile(r"\s*\([^)]*\)\s*$")


def _banner_label(line: str) -> str:
    """The model name off a banner's middle line, "" if `line` isn't one.

    "▝▜██████▀  Opus 5 (1M context) with xhigh effort · Claude Max" → "Opus 5".
    """
    s = line.strip(_BANNER_GUTTER)
    s = s.split(" with ")[0].split(" · ")[0].strip()
    s = _BANNER_QUALIFIER_RE.sub("", s).strip()
    # The cwd line sitting under the model one starts with the path separator;
    # leftover logo art has no leading letter either.
    if not s or len(s) > _BANNER_LABEL_MAX or not s[0].isalnum():
        return ""
    return s


def banner_model(text: str) -> str:
    """Model label from the LAST welcome banner in `text` ("" when there is none):
    /clear reprints the banner, so a session cleared after a /model switch carries
    the model it used to run on above the one it runs on now."""
    lines = text.splitlines()
    for i in range(len(lines) - 1, -1, -1):
        if not _BANNER_HEAD_RE.search(lines[i]):
            continue
        # The model line follows the version line, give or take a redraw
        # artifact; the cwd line closes the block, so nothing below it is read.
        for line in lines[i + 1:i + 4]:
            label = _banner_label(line)
            if label:
                return label
        return ""
    return ""


def pane_model(tty: Optional[str]) -> str:
    """The model the session on `tty` says it is running, per its welcome banner.

    "" (no pane, a failed capture, a banner scrolled out of reach) means "nothing
    to claim", not "no model": callers must leave the readout as they found it.
    """
    return banner_model(tmux.capture_tty(tty, scrollback=_BANNER_SCROLLBACK) or "")


# Claude's /model dialog, known by its footer, which spells out the two ways to
# commit a pick: Enter also saves the model as the default for NEW sessions, while
# "s" scopes it to the running session. The board only ever wants the latter.
# Neither key commits on the row that folds the older models away ("▸ More models",
# 2.1.339) nor on a model this Claude Code is too old for, and the footer drops both.
# Under the footer, wrapped or not, comes nothing, or mid-turn the composer's rule;
# under a reply that quotes it comes more text.
_MODEL_DIALOG_FOOTER_RE = re.compile(
    r"(?:s to use this session only"
    r"|^\s*↑/↓ to navigate · (?:enter to (?:expand|collapse) · )?esc to cancel)"
    r"(?:[\s·]|enter|esc|to|save|cancel)*(?:─|\Z)", re.M | re.I)

# A dialog row, e.g. "    2. Opus  Opus 4.8 …" or "  ❯ 3. Fable  Fable 5 …".
# Group "cur" is the ❯ cursor (present on exactly one row). When the list is
# scrolled, the first and last rows drawn carry ↑/↓ where the cursor would sit.
_MODEL_ROW_RE = re.compile(
    r"^[\s ]*(?:(?P<cur>❯)|[↑↓])?[\s ]*(?P<n>\d+)\.[\s ]+(?P<rest>\S.*)"
)

# The cursor on that folding row, which has no number: it reads as row -1.
_MODEL_FOLD_CURSOR_RE = re.compile(r"^[\s\xa0]*❯[\s\xa0]*[▸▾]", re.M)
_MODEL_FOLD_ROW = -1

# A run of spaces separates a row's name from its blurb: "Opus (1M context)
# Opus 5 with 1M context · …". Keeping the whole name rather than its first word
# is what tells that row apart from the plain "Opus" one below it.
_MODEL_NAME_GAP_RE = re.compile(r"[\s ]{2,}")

# Switching mid-conversation raises a SECOND dialog on top of the picker, since
# the history cached against the old model has to be re-read ("Switch model? …
# 1. Yes, switch to Fable 5 / 2. No, go back"). It carries none of the picker's
# footer, so "footer gone" does NOT mean the switch landed, and Escape backs out
# of it to the picker, not to the prompt.
_MODEL_CONFIRM_YES_RE = re.compile(r"^[^\d\n]*(?P<n>\d+)\.[\s ]+Yes, switch to\b", re.M)

_MODEL_DIALOG_WAIT = 8.0   # seconds to wait for the dialog to open / close
_MODEL_SET_WAIT = 2.0      # seconds to wait for Claude to print what it switched to
_MODEL_ESCAPES = 3         # enough to back out of confirm -> picker -> prompt
_MODEL_WALK_MAX = 24       # hard stop for the survey lap; the list is far shorter


# The ✔ the /model dialog puts after the session's current model.
_MODEL_TICK_RE = re.compile(r"✔$")


def _picker_rows(text: str, row_re: re.Pattern, tag_re: re.Pattern
                 ) -> tuple[list[tuple[int, str]], int, int]:
    """Rows of a numbered picker (Claude's /model dialog, Codex's pickers):
    [(row number, name)], the highlighted row — the one whose `row_re` match
    carries the "cur" group — and the row tagged "(current)" or ✔, 0 for either when
    absent. A name is the row's text up to the gap before its blurb, minus what
    `tag_re` matches: tags mark the row, not the model."""
    rows: list[tuple[int, str]] = []
    cursor = current = 0
    for line in text.splitlines():
        m = row_re.match(line)
        if not m:
            continue
        n = int(m.group("n"))
        head = _MODEL_NAME_GAP_RE.split(m.group("rest"))[0]
        if "(current)" in head or _MODEL_TICK_RE.search(head):
            current = n
        rows.append((n, tag_re.sub("", head).strip()))
        if m.group("cur"):
            cursor = n
    return rows, cursor, current


def _model_dialog_rows(text: str) -> tuple[list[tuple[int, str]], int]:
    """Parse the /model dialog: [(row number, model name)] for the rows on screen —
    rarely the whole list, see _survey_model_rows — plus the number of the
    highlighted row (0 if no row carries the cursor, _MODEL_FOLD_ROW on that one)."""
    rows, cursor, _ = _picker_rows(text, _MODEL_ROW_RE, _MODEL_TICK_RE)
    return rows, _MODEL_FOLD_ROW if _MODEL_FOLD_CURSOR_RE.search(text) else cursor


def _model_confirm_yes_row(text: str) -> int:
    """Number of the "Yes, switch to …" row if the confirm dialog is up, else 0."""
    m = _MODEL_CONFIRM_YES_RE.search(text)
    return int(m.group("n")) if m else 0


def _model_dialogs_closed(text: str) -> bool:
    """True when neither the /model picker nor its confirm dialog is on the pane."""
    return not _MODEL_DIALOG_FOOTER_RE.search(text) and not _model_confirm_yes_row(text)


def _escape_model_dialogs(pane: str) -> None:
    """Leave the session at a prompt, not parked on a modal — from either dialog.
    The next Escape waits until the dialog the last one was for is gone: one too
    many lands on the composer, where it interrupts a running turn."""
    text = tmux.capture_pane(pane).get("text", "")
    for _ in range(_MODEL_ESCAPES):
        if text is None or _model_dialogs_closed(text):
            return
        confirm = _model_confirm_yes_row(text)
        tmux.send_keys(pane, "Escape")
        text = _wait_pane(pane, lambda t: bool(t) and (
            _model_dialogs_closed(t) or _model_confirm_yes_row(t) != confirm),
            _MODEL_DIALOG_WAIT, _CURSOR_POLL)


def _walk_cursor(pane: str, read_cursor):
    """Step a picker's cursor down its list: yield each screen that shows it on a
    new row, and that row. The next Down goes out only once the last one is drawn —
    a loaded machine redraws later than any fixed pause, and a key sent on a stale
    screen lands one row past the row read — so a caller that stops here has no key
    still on its way. Ends when the cursor stops moving."""
    cursor = 0
    while True:
        text = _wait_pane(pane, lambda t: read_cursor(t) not in (0, cursor),
                          _MODEL_DIALOG_WAIT, _CURSOR_POLL)
        if text is None:
            return
        cursor = read_cursor(text)
        yield text, cursor
        tmux.send_keys(pane, "Down")


def _step_cursor_onto(pane: str, target: int, rows: int, read_cursor) -> bool:
    """Press Down until the dialog's cursor is seen on row `target`. The list wraps,
    so Down alone reaches every row: the `rows` numbered ones and, in the /model
    dialog, the folding one."""
    walk = _walk_cursor(pane, read_cursor)
    return any(cursor == target for _, cursor in itertools.islice(walk, rows + 1))


def _survey_model_rows(pane: str) -> dict[int, str]:
    """Walk the picker's cursor once around the list and return {row number: name},
    or {} if it never came back around.

    The list is a scrolling window: in an 80x24 pane with a transcript above the
    dialog, Claude renders two or three rows and folds the rest behind "… +N
    models". Down scrolls it, and row numbers are stable, so coming back around to
    the row we set out from means every row has been on screen.
    """
    seen: dict[int, str] = {}
    start = 0
    walk = _walk_cursor(pane, lambda t: _model_dialog_rows(t)[1])
    for text, cursor in itertools.islice(walk, _MODEL_WALK_MAX):
        if cursor == start:
            return seen
        start = start or cursor
        for n, name in _model_dialog_rows(text)[0]:
            seen.setdefault(n, name)
    return {}


# What the dialog appends to a family's name for its wide-window row: "Opus" and
# "Opus (1M context)" are two rows, not one row with a qualifier.
_MODEL_1M_SUFFIX = " (1m context)"


def _pick_model_row(rows: dict[int, str], alias: str) -> int:
    """Row number for `alias` in a surveyed list, 0 if it isn't offered.

    A family can hold two rows — "Opus (1M context)" and a plain "Opus" — and the
    wide one is taken: the board's sessions are long-running, and the window can't
    be widened later without re-reading the whole cached history. The first-word
    fallback reaches the rows that never appear bare, like "Default (recommended)".
    """
    for name in (alias + _MODEL_1M_SUFFIX, alias):
        exact = [n for n in sorted(rows) if rows[n].lower() == name]
        if exact:
            return exact[0]
    loose = [n for n in sorted(rows) if rows[n].lower().split()[:1] == [alias]]
    return loose[0] if loose else 0


# ---------------------------------------------------------------------------
# Codex: the model readout and its /model picker.
#
# Codex prints what it runs on in the composer's status line — "gpt-6-astra
# medium · /path/to/cwd", model then reasoning effort — whenever the composer is
# drawn (a working session appends its elapsed-time tag after the cwd). The line
# updates the instant a /model pick commits; the rollout's turn_context only says
# what the LAST turn ran on and lags a switch by a whole turn.
#
# 0.160.0 prints the model as a display name ("GPT-6-Astra medium"), older
# builds as its id ("gpt-6-astra medium"); read either, report the id's case —
# the case the rollout label and the card's model select use. The effort is one
# of Codex's levels: a picker footer has the same shape ("enter continue · esc
# quit" under the trust prompt).
_CODEX_STATUS_RE = re.compile(
    r"^[\s ]*(?P<model>[a-z][\w.-]*)[\s ]+"
    r"(?P<effort>none|minimal|low|medium|high|xhigh|max|ultra)[\s ]+·[\s ]+\S", re.I
)


def codex_status_model(text: str) -> str:
    """"<model> <effort>" off the LAST status line in `text`, "" when none is drawn."""
    for line in reversed(text.splitlines()):
        m = _CODEX_STATUS_RE.match(line)
        if m:
            return f"{m.group('model')} {m.group('effort')}".lower()
    return ""


def codex_pane_model(tty: Optional[str]) -> str:
    """The model + effort the Codex session on `tty` runs, per its status line; ""
    when that can't be read (same contract as pane_model)."""
    return codex_status_model(tmux.capture_tty(tty) or "")


# Codex's /model is two pickers in a row — the model list, then the reasoning
# levels for the model just picked — sharing one row shape. Rows tag the
# session's current pick "(current)" and a model's default effort "(default)";
# each picker opens with its cursor on the current row. Enter commits and moves
# on, Escape backs up one picker, and the list wraps.
#
# Max and Ultra sit one picker further in (0.160.0): the effort picker's last
# row, "More reasoning…", opens "Advanced Reasoning", which holds the two. On a
# max or ultra session that row is the one tagged current, so the effort picker
# opens on it.
#
# Enter on an effort row also rewrites `model` / `model_reasoning_effort` in
# ~/.codex/config.toml — the default for every Codex session started
# afterwards. Where the footer offers "s session" ("enter default · s session ·
# esc back", 0.160.0), "s" commits the row for the running session alone, and
# the board takes that. An older Codex has no such key; the card then says the
# pick became the default.
_CODEX_MODEL_PICKER_HEAD = "Select Model and Effort"
_CODEX_EFFORT_PICKER_HEAD = "Select Reasoning Level for"
_CODEX_ADVANCED_PICKER_HEAD = "Advanced Reasoning"
_CODEX_PICKER_HEADS = (_CODEX_MODEL_PICKER_HEAD, _CODEX_EFFORT_PICKER_HEAD,
                       _CODEX_ADVANCED_PICKER_HEAD)
_CODEX_MORE_REASONING = "more reasoning…"
_CODEX_SESSION_HINT = "s session"
_CODEX_ROW_RE = re.compile(r"^[\s ]*(?P<cur>›)?[\s ]*(?P<n>\d+)\.[\s ]+(?P<rest>\S.*)")
_CODEX_TAG_RE = re.compile(r"[\s ]*\((?:current|default)\)")
_CODEX_MODEL_NAME_RE = re.compile(r"^[a-z][\w.-]*$")
# The board's effort names → the picker's row names. "Extra high" is the row the
# status line then prints as "xhigh". Max and Ultra are not offered.
_CODEX_EFFORTS = {"low": "low", "medium": "medium", "high": "high", "xhigh": "extra high"}


def _codex_picker(text: str, head: str) -> Optional[tuple[list[tuple[int, str]], int, int]]:
    """The picker headed `head` if it is on the pane, else None. Only the lines
    under the header are read: numbered rows of anything drawn above it (the
    startup update prompt, a trust prompt) are not this picker's rows."""
    lines = text.splitlines()
    idx = next((i for i in range(len(lines) - 1, -1, -1) if head in lines[i]), -1)
    if idx < 0:
        return None
    return _picker_rows("\n".join(lines[idx + 1:]), _CODEX_ROW_RE, _CODEX_TAG_RE)


# Codex's offer of a cheaper model, raised at the end of a turn once a usage
# limit runs low, at most once a session (0.177.1):
#
#     Approaching rate limits
#     Switch to gpt-6-luna for lower credit usage?
#
#   › 1. Switch to gpt-6-luna                   Fast and affordable model for …
#     2. Keep current model
#     3. Keep current model (never show again)  Hide future rate limit reminders
#
# It sits where the composer goes, its cursor on "Switch". Esc closes it picking
# no row, which keeps the session's model as row 2 does.
_CODEX_RATE_LIMIT_HEAD = "Approaching rate limits"


def _codex_rate_limit_prompt_open(text: str) -> bool:
    """Whether that offer is on screen: its cursor below the header, and no
    composer drawn under it."""
    picker = _codex_picker(text, _CODEX_RATE_LIMIT_HEAD)
    return bool(picker and picker[1] and picker_cursor_row(text, "›"))


def _codex_pickers_closed(text: str) -> bool:
    return not any(head in text for head in _CODEX_PICKER_HEADS)


def _escape_codex_pickers(pane: str) -> None:
    """Leave the session at its composer, not parked in a /model picker. Presses
    Escape only while one is on screen: Esc on a startup picker quits Codex."""
    # One Escape backs out of each picker, with one to spare.
    _escape_until(pane, _codex_pickers_closed, len(_CODEX_PICKER_HEADS) + 1,
                  _KEY_SETTLE)


def _codex_pick(pane: str, head: str, wanted: str, what: str) -> dict:
    """Drive one Codex picker: wait for it, put the cursor on the row named
    `wanted` — or, with `wanted` empty, on the row tagged current — and commit
    it: with "s" where the footer under that row offers "s session", else Enter.
    {"ok": True, "name": <row name>, "session_only": <committed with "s">}, or an
    error with the pickers backed out of so the session is left at its
    composer."""
    text = _wait_pane(pane, lambda t: head in t, _MODEL_DIALOG_WAIT, _DIALOG_POLL)
    if text is None:
        _escape_codex_pickers(pane)
        return {"ok": False, "error": f"the Codex {what} picker never opened"}
    rows, cursor, current = _codex_picker(text, head)
    target = (next((n for n, name in rows if name.lower() == wanted), 0) if wanted
              else current or cursor)
    if not target:
        _escape_codex_pickers(pane)
        offered = ", ".join(name for _, name in rows) or "none"
        return {"ok": False,
                "error": f"'{wanted}' is not in the Codex {what} picker (offered: {offered})"}
    if not _step_cursor_onto(pane, target, len(rows),
                             lambda t: (_codex_picker(t, head) or ([], 0, 0))[1]):
        _escape_codex_pickers(pane)
        return {"ok": False,
                "error": f"could not move the Codex {what} picker cursor onto {wanted or 'the current row'}"}
    # The footer names what Enter does on the row under the cursor, so it is
    # read with the cursor already there.
    lines = [ln for ln in tmux.capture_pane(pane).get("text", "").splitlines() if ln.strip()]
    session_only = bool(lines) and _CODEX_SESSION_HINT in lines[-1]
    tmux.send_keys(pane, "s" if session_only else "Enter")
    return {"ok": True, "name": dict(rows)[target], "session_only": session_only}


# Codex's folder-trust prompt, raised the first time it opens a directory that
# ~/.codex/config.toml holds no trust_level for, a --yolo launch included:
#
#     Trust this folder? Codex can read, edit, and run files here, subject to your
#     …
#   › 1. Trust and continue
#     2. Quit
#
#     enter continue · esc quit
#
# Esc quits, and so does Enter on "Quit".
_CODEX_TRUST_HEAD = "Trust this folder?"
_CODEX_TRUST_YES = "trust and continue"


def codex_trust_prompt_up(text: str) -> bool:
    """Whether a captured pane shows Codex's trust prompt, rows drawn."""
    return bool((_codex_picker(text, _CODEX_TRUST_HEAD) or ([],))[0])


def answer_codex_trust_prompt(pane: str) -> dict:
    """Answer Codex's trust prompt in `pane` with "Trust and continue": the
    cursor is stepped onto that row and seen there before Enter, as with
    answer_gate."""
    picked = _codex_pick(pane, _CODEX_TRUST_HEAD, _CODEX_TRUST_YES, "trust")
    if not picked["ok"]:
        return picked
    # An unreadable pane ("") is not a closed prompt.
    if _wait_pane(pane, lambda t: bool(t) and _CODEX_TRUST_HEAD not in t,
                  _TRUST_WAIT, _DIALOG_POLL) is not None:
        return {"ok": True, "answered": True, "label": picked["name"]}
    return {"ok": False, "error": "the Codex trust prompt did not close"}


def _switch_codex_model(w, model: str, effort: str) -> dict:
    """Switch a Codex session's model and/or reasoning effort via its /model pickers.

    An empty model keeps the current one; an empty effort keeps whatever the effort
    picker opens on — the current level for the current model, the default for a new
    one; on "More reasoning…", the row tagged current in the picker that opens.
    `session_only` in the result says whether the commit kept out of config.toml
    (see above)."""
    model = (model or "").strip().lower()
    effort = (effort or "").strip().lower()
    if model and not _CODEX_MODEL_NAME_RE.match(model):
        return {"ok": False, "error": f"invalid Codex model name '{model}'"}
    if effort and effort not in _CODEX_EFFORTS:
        return {"ok": False,
                "error": f"unknown reasoning effort '{effort}' (one of {', '.join(_CODEX_EFFORTS)})"}
    if not model and not effort:
        return {"ok": False, "error": "nothing to switch: give a model, an effort, or both"}
    pane, err = _pane_of(w)
    if err:
        return err

    # A /model picker still open — left by hand, or by an earlier switch — takes
    # no line, and the send below would be refused for it.
    _escape_codex_pickers(pane)
    r = _send_prompt_to(w, pane, "/model")
    if not r.get("ok"):
        return r
    picked = _codex_pick(pane, _CODEX_MODEL_PICKER_HEAD, model, "model")
    if not picked["ok"]:
        return picked
    model_name = picked["name"]
    picked = _codex_pick(pane, _CODEX_EFFORT_PICKER_HEAD, _CODEX_EFFORTS.get(effort, ""), "effort")
    if not picked["ok"]:
        return picked
    if picked["name"].lower() == _CODEX_MORE_REASONING:
        picked = _codex_pick(pane, _CODEX_ADVANCED_PICKER_HEAD, "", "effort")
        if not picked["ok"]:
            return picked
    effort_name = picked["name"].lower()

    if _wait_pane(pane, _codex_pickers_closed, _MODEL_DIALOG_WAIT, _DIALOG_POLL) is not None:
        return {"ok": True, "model": f"{model_name} {effort_name}",
                "session_only": picked["session_only"]}
    _escape_codex_pickers(pane)
    return {"ok": False, "error": "the Codex /model picker did not close after confirming"}


def _ticked_model(w, pane: str) -> str:
    """The row /model ticks as the one the session is on, "" if it can't be read —
    not while the turn asks for a permission: a send would Esc that prompt away."""
    _escape_model_dialogs(pane)
    if (_diagnose_blocker(tmux.capture_pane(pane).get("text", ""))
            or not _send_prompt_to(w, pane, "/model").get("ok")):
        return ""
    text = _wait_pane(pane, _MODEL_DIALOG_FOOTER_RE.search,
                      _MODEL_DIALOG_WAIT, _DIALOG_POLL) or ""
    _escape_model_dialogs(pane)
    rows, _, current = _picker_rows(text, _MODEL_ROW_RE, _MODEL_TICK_RE)
    return dict(rows).get(current, "")


def _model_switched(w, pane: str, picked: str, log: Path, mark: int) -> dict:
    """What came of committing the row `picked`, by Claude's own account: the "Set
    model to …" it writes to its transcript `log` past byte `mark`. In the middle of
    a turn it holds that line back until the turn ends, so without a line that names
    `picked` the dialog is opened once more for its tick."""
    deadline = time.time() + _MODEL_SET_WAIT
    while not (said := transcripts.model_set(log, mark)) and time.time() < deadline:
        time.sleep(_DIALOG_POLL)
    # The Default row goes by the model it stands for: "Opus 5.6 (default)".
    if said.endswith(" (default)") if picked.startswith("Default") else said == picked:
        return {"ok": True, "model": picked}
    on = _ticked_model(w, pane) or said
    if on == picked:
        return {"ok": True, "model": picked}
    if not on:
        return {"ok": False, "error": f"picked {picked} in the /model dialog, but Claude "
                                      "did not say which model it switched to"}
    return {"ok": False, "error": f"asked for {picked}, but the session is on {on}"}


def switch_model(w, alias: str, effort: str = "") -> dict:
    """Switch window `w`'s session to model `alias` (e.g. "opus") for THIS SESSION ONLY.

    A Codex session goes to _switch_codex_model instead (`alias` is then a model
    name, `effort` a reasoning level, either optional).

    Drives Claude's /model dialog: `/model <alias>` works too, but rewrites the
    user's default model for new sessions. A switch counts once the pane is clear of
    BOTH the dialog and its mid-conversation confirm and Claude names the model that
    was picked (_model_switched); a dialog that stays up is escaped out of, because a
    session left on an open modal answers nothing.

    Success carries the dialog's name for the row that was committed ("Opus (1M
    context)"), not the alias that reached it.
    """
    if w.platform == "codex":
        return _switch_codex_model(w, alias, effort)
    alias = (alias or "").strip().lower()
    if not alias.isalnum():
        return {"ok": False, "error": f"invalid model alias '{alias}'"}
    pane, err = _pane_of(w)
    if err:
        return err

    # The file is not there until the session's first line, /model included.
    log = transcript_file(w.project_slug, w.session_id)
    mark = log.stat().st_size if log.exists() else 0
    r = _send_prompt_to(w, pane, "/model")
    if not r.get("ok"):
        return r

    if _wait_pane(pane, _MODEL_DIALOG_FOOTER_RE.search,
                  _MODEL_DIALOG_WAIT, _DIALOG_POLL) is None:
        # A dialog that paints just after the wait gave up is ours, and nobody
        # else will close it.
        _escape_model_dialogs(pane)
        return {"ok": False, "error": "the /model dialog never opened"}

    rows = _survey_model_rows(pane)
    if not rows:
        _escape_model_dialogs(pane)
        return {"ok": False, "error": "the /model dialog's cursor did not follow the Down key"}
    target = _pick_model_row(rows, alias)
    if not target:
        _escape_model_dialogs(pane)
        offered = ", ".join(rows[n] for n in sorted(rows))
        return {"ok": False, "error": f"'{alias}' is not in the /model dialog (offered: {offered})"}
    # An alias can stand for either of a family's two rows, and the transcript
    # records the same model id at both widths: the row's own name is the only
    # place "1M" gets said.
    picked = rows[target]

    if not _step_cursor_onto(pane, target, len(rows),
                             lambda t: _model_dialog_rows(t)[1]):
        _escape_model_dialogs(pane)
        return {"ok": False, "error": f"could not move the dialog cursor onto {alias}"}

    tmux.send_keys(pane, "s")

    # "s" either commits (both dialogs gone) or raises the confirm dialog.
    text = _wait_pane(pane, lambda t: _model_confirm_yes_row(t) or _model_dialogs_closed(t),
                      _MODEL_DIALOG_WAIT, _DIALOG_POLL)
    if text is None:
        _escape_model_dialogs(pane)
        return {"ok": False, "error": "the /model dialog did not close after pressing s"}

    yes_row = _model_confirm_yes_row(text)
    if yes_row:
        # It opens on "Yes" — but commit the row we can see the cursor on.
        if not _step_cursor_onto(pane, yes_row, 2, lambda t: _model_dialog_rows(t)[1]):
            _escape_model_dialogs(pane)
            return {"ok": False, "error": f"could not confirm the switch to {alias}"}
        tmux.send_keys(pane, "Enter")
        if _wait_pane(pane, _model_dialogs_closed, _MODEL_DIALOG_WAIT, _DIALOG_POLL) is None:
            _escape_model_dialogs(pane)
            return {"ok": False,
                    "error": f"the confirm dialog did not close after confirming {alias}"}
    return _model_switched(w, pane, picked, log, mark)
