"""All tmux subprocess interaction lives here (Linux backend for spawn + inject).

Every tmux call goes through `_run`, which returns a structured dict and never
raises out to its caller. Higher layers (actions, routes) rely on that contract.
"""
from __future__ import annotations

import array
import fcntl
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import termios
import threading
import time
from contextlib import contextmanager
from typing import Callable, Optional

from .sessions import proc_environ

_TIMEOUT = 10
# Availability is probed at most once per this many seconds so the 2s dashboard
# poll never spawns a tmux subprocess on every tick.
_AVAILABLE_TTL = 5.0
_available_cache: dict = {}

# pane_for_tty runs for every card on every poll (more for a card the snapshot
# looks at closely), and each lookup used to fork `list-panes -a`. A pane's tty
# never changes, so the tty→pane map is reused for this long; a miss always
# re-lists, so a pane spawned since the last listing is never reported missing.
_PANE_MAP_TTL = 1.0
_pane_map_cache: dict = {}


def _clear_caches() -> None:
    """Reset memoized state (used by tests and on explicit refresh)."""
    _available_cache.clear()
    _pane_map_cache.clear()


# When the board server is itself launched from inside a Claude session, its
# environment carries CLAUDECODE / CLAUDE_CODE_* markers. tmux — and every claude
# we spawn through it — would inherit those and start as a *child session*, which
# does not persist a normal per-project transcript. With no transcript the card's
# timeline reads empty. Strip these so spawned sessions are always top-level.
_CHILD_ENV_KEYS = (
    "CLAUDECODE",
    "CLAUDE_CODE_CHILD_SESSION",
    "CLAUDE_CODE_SESSION_ID",
    "CLAUDE_CODE_SSE_PORT",
    "CLAUDE_CODE_ENTRYPOINT",
    "CLAUDE_CODE_EXECPATH",
)


def _venv_bin_dirs() -> set[str]:
    """The board's own virtualenv `bin` dir(s), or empty if not in a venv.

    `sys.prefix` diverges from `sys.base_prefix` exactly when the interpreter is
    running inside a venv, so it identifies the venv even when the server was
    started via the venv's `bin/uvicorn` without `activate` setting VIRTUAL_ENV.
    """
    dirs: set[str] = set()
    if sys.prefix != getattr(sys, "base_prefix", sys.prefix):
        dirs.add(os.path.join(sys.prefix, "bin"))
    venv = os.environ.get("VIRTUAL_ENV")
    if venv:
        dirs.add(os.path.join(venv, "bin"))
    return {os.path.normpath(d) for d in dirs}


def _spawn_env() -> dict:
    """Process env for spawned sessions, with two kinds of board context removed.

    1. Claude child-session markers (see above) so sessions are top-level.
    2. The board's own virtualenv. run.sh activates it (VENV in
       scripts/env.sh), which prepends its `bin` to PATH and sets VIRTUAL_ENV. Spawned `claude` sessions work
       in arbitrary project directories and must see a clean interpreter —
       otherwise `which python` inside them resolves to the board's venv instead
       of whatever the project expects.
    """
    env = dict(os.environ)
    for k in _CHILD_ENV_KEYS:
        env.pop(k, None)
    bin_dirs = _venv_bin_dirs()
    if bin_dirs:
        for v in _VENV_MARKER_VARS:
            env.pop(v, None)
        path = env.get("PATH", "")
        if path:
            kept = [p for p in path.split(os.pathsep)
                    if p and os.path.normpath(p) not in bin_dirs]
            env["PATH"] = os.pathsep.join(kept)
    return env


def _socket_args() -> list[str]:
    """`-L <name>` server selector, or empty for the default tmux server.

    `FLEET_TMUX_SOCKET=board` makes every call `tmux -L board …`, pinning the board
    to an isolated server (its own socket + server process) instead of the shared
    default one — so spawned cards never land next to unrelated sessions. `-L` is
    a server option and must precede the tmux command. The session within that
    server is still chosen by `_resolve_target`; the socket only picks the server.
    A thread inside `private_server` goes to that server instead.
    """
    name = _server_name()
    return ["-L", name] if name else []


def _server_name() -> str:
    """The `-L` name this thread's calls go to; "" is tmux's default server."""
    return getattr(_private, "server", None) or (os.environ.get("FLEET_TMUX_SOCKET") or "").strip()


def _socket_path(name: str) -> str:
    """The socket file tmux makes for `-L <name>`."""
    return os.path.join(os.environ.get("TMUX_TMPDIR") or "/tmp", f"tmux-{os.getuid()}",
                        name or "default")


# The server a thread's calls go to while it is inside `private_server`. Per
# thread, because the board answers requests on a thread pool: one request's
# private pane must not pull another request's send onto its server.
_private = threading.local()


@contextmanager
def private_server(name: str):
    """Send this thread's tmux calls to server `name` for the block, then kill it.

    For a pane the board opens for its own use: it sits in no session a user
    attaches to, and whatever runs in it goes with the server when the block
    exits, however it exits. tmux leaves the socket file behind on kill-server,
    so that goes too.
    """
    prev = getattr(_private, "server", None)
    _private.server = name
    try:
        yield
    finally:
        _run("kill-server")
        _private.server = prev
        try:
            os.unlink(_socket_path(name))
        except OSError:
            pass


# Env vars that mark the board's own virtualenv. `_spawn_env()` drops them, but a
# `pop` is not an `unset`: a long-lived tmux server started while the venv was
# active still holds these in its own environment and re-injects them into every
# new pane it forks — so a spawned session can inherit VIRTUAL_ENV from the stale
# server even after `_spawn_env()` cleaned the board's PATH. Wrapping the pane
# command in `env -u …` force-unsets them in the spawned process itself, which is
# correct regardless of how old the tmux server's environment is.
_VENV_MARKER_VARS = ("VIRTUAL_ENV", "VIRTUAL_ENV_PROMPT", "PYTHONHOME")


# Where a user-installed CLI lives when the board's own PATH cannot see it.
# `claude` and `codex` install into ~/.local/bin — an entry a login shell adds
# to PATH and a bare environment does not, so a board brought up by a
# supervisor restart, a systemd unit or a cron line never has it. `hmz` is a pip
# entry point, so it lands in the conda base's bin — added to PATH by `conda
# init` in .bashrc, which a bare environment never sources either.
_CLI_FALLBACK_DIRS = ("~/.local/bin", "/usr/local/bin",
                      "~/miniconda3/bin", "~/anaconda3/bin", "~/miniforge3/bin")


def _resolve_cli(name: str) -> Optional[str]:
    """Absolute path to the CLI `name`, or None when it is nowhere on disk.

    A spawned pane does NOT inherit the tmux *server's* PATH: tmux hands it the
    environment of the client that ran `new-window` — the board process. So a
    board whose own PATH lacks ~/.local/bin spawns `claude` into a pane that
    cannot find it, and tmux still creates the window and prints its pane id
    before the exec fails 127 and takes the window with it. That is the spawn
    that reports success and never becomes a card (dashboard toast "Spawned",
    no session anywhere), and it is why the launch must not depend on whichever
    PATH the board happened to be started with.
    """
    if not name:
        return None
    if os.path.isabs(name):
        return name if os.access(name, os.X_OK) else None
    found = shutil.which(name, path=_spawn_env().get("PATH"))
    if found:
        return found
    for d in _CLI_FALLBACK_DIRS:
        candidate = os.path.join(os.path.expanduser(d), name)
        if os.access(candidate, os.X_OK):
            return candidate
    return None


def _pane_env_prefix(exe: str, runs: tuple[str, ...] = ()) -> list[str]:
    """`env …` argv prefix for the pane command that runs `exe`; empty if none.

    Two fixes ride on the pane command itself, in the order `env` takes them
    (`-u` options before assignments):

    1. the board's venv markers are force-unset (see _VENV_MARKER_VARS) when
       the board runs inside a venv;
    2. `exe`'s own directory is appended to the pane's PATH when that PATH lacks
       it. Launching by absolute path gets `claude` running in a bare-PATH pane,
       but not what runs inside it: the session's hooks and Bash calls still
       could not find `jq`, `claude` or `codex` in ~/.local/bin, so a project's
       goal-monitor hook died on "jq not on PATH" in every board-spawned card.
       Appended, not prepended: it fills in what the pane could not find and
       never shadows what it already resolves (a conda-base `hmz` must not hand
       its pane conda's `python`).

    `runs` names the CLIs `exe` starts in turn, whose directories are appended
    the same way. An `hmz` found in conda's bin starts `claude` from
    ~/.local/bin, and that claude's hooks look for `codex` on the PATH it was
    handed: with only conda's bin added, an RLCR loop's Stop hook blocked every
    turn on "Codex CLI Not Found".
    """
    prefix = (["env", *(a for v in _VENV_MARKER_VARS for a in ("-u", v))]
              if _venv_bin_dirs() else [])
    # The pane's PATH is the board's spawn PATH: tmux gives a new pane the
    # environment of the client that ran new-window (see _resolve_cli).
    path = _spawn_env().get("PATH", "")
    entries = [p for p in path.split(os.pathsep) if p]
    on_path = {os.path.normpath(p) for p in entries}
    added = []
    for found in (exe, *map(_resolve_cli, runs)):
        d = os.path.dirname(found or "")
        if d and os.path.normpath(d) not in on_path:
            on_path.add(os.path.normpath(d))
            added.append(d)
    if added:
        prefix = (prefix or ["env"]) + [
            "PATH=" + os.pathsep.join([path, *added] if path else added)]
    return prefix


def _run(*args: str, input: Optional[str] = None) -> dict:
    """Run `tmux <args>` and return {ok, rc, stdout, stderr, error}; never raise.
    `input` is fed to tmux's stdin (for `load-buffer -`); otherwise stdin is closed."""
    stdin = {"input": input} if input is not None else {"stdin": subprocess.DEVNULL}
    try:
        cp = subprocess.run(
            ["tmux", *_socket_args(), *args],
            capture_output=True, text=True, timeout=_TIMEOUT,
            env=_spawn_env(),
            **stdin,
        )
    except FileNotFoundError:
        return {"ok": False, "rc": None, "stdout": "", "stderr": "", "error": "tmux not found on PATH"}
    except subprocess.TimeoutExpired:
        return {"ok": False, "rc": None, "stdout": "", "stderr": "", "error": f"tmux timed out after {_TIMEOUT}s"}
    except Exception as e:  # pragma: no cover - defensive; contract is never-raise
        return {"ok": False, "rc": None, "stdout": "", "stderr": "", "error": str(e)}
    ok = cp.returncode == 0
    return {
        "ok": ok,
        "rc": cp.returncode,
        "stdout": cp.stdout,
        "stderr": cp.stderr,
        "error": "" if ok else (cp.stderr.strip() or f"tmux exited {cp.returncode}"),
    }


def _outcome(r: dict) -> dict:
    """A `_run` result as the {ok[, error]} this module's actions return."""
    return {"ok": True} if r["ok"] else {"ok": False, "error": r["error"]}


def available() -> bool:
    """True if tmux is usable. Cached briefly to avoid per-poll subprocesses.

    Probes with `start-server` rather than `list-sessions`: the latter exits
    non-zero when there are zero sessions, which wrongly hid the spawn UI and
    made it impossible to create the first session from the dashboard. Starting
    the server succeeds with zero sessions and is the actual precondition for
    spawning, and is idempotent if a server is already running.
    """
    if os.environ.get("TMUX"):
        return True
    now = time.monotonic()
    cached = _available_cache.get("value")
    ts = _available_cache.get("ts", 0.0)
    if cached is not None and (now - ts) < _AVAILABLE_TTL:
        return cached
    value = _run("start-server")["ok"]
    _available_cache["value"] = value
    _available_cache["ts"] = now
    return value


def _norm_tty(tty: str) -> str:
    t = (tty or "").strip()
    if t.startswith("/dev/"):
        t = t[len("/dev/"):]
    return t


def list_panes() -> list[dict]:
    """All panes across all sessions as dicts: pane_id, tty."""
    r = _run("list-panes", "-a", "-F", "#{pane_id}\t#{pane_tty}")
    if not r["ok"]:
        return []
    panes: list[dict] = []
    for line in r["stdout"].splitlines():
        parts = line.split("\t")
        if len(parts) < 2:
            continue
        panes.append({"pane_id": parts[0], "tty": parts[1]})
    return panes


def passive_ttys(cards: dict[int, str]) -> set[str]:
    """TTYs of parent-controlled helpers, not user cards; `cards` maps each
    card's pid to its tty.

    A process started with FLEET_PASSIVE=1 in its environment is one: that mark
    goes wherever the process does, onto another host over ssh too. Every pane
    on a tmux server other than the board's is one: whatever drives that server
    owns it, and the board could not type into it anyway. On the board's own
    server a pane marked `@fleet-passive` `1` is one. A process names its
    server in its TMUX environment; missing metadata or an unreachable server
    fails open.
    """
    own = os.path.realpath(_socket_path(_server_name()))
    foreign: set[str] = set()
    hidden: set[str] = set()
    for pid, tty in cards.items():
        env = proc_environ(pid)
        if env.get("FLEET_PASSIVE") == "1" and tty:
            hidden.add(tty)
        try:
            socket_path, _, _ = env["TMUX"].rsplit(",", 2)
        except (KeyError, ValueError):
            continue
        if os.path.isabs(socket_path) and os.path.realpath(socket_path) != own:
            foreign.add(socket_path)

    result = _run("list-panes", "-a", "-F", "#{pane_tty}\t#{@fleet-passive}")
    if result["ok"]:
        for line in result["stdout"].splitlines():
            tty, sep, passive = line.partition("\t")
            if sep and tty.startswith("/dev/") and passive == "1":
                hidden.add(tty)
    for socket_path in sorted(foreign):
        result = _run("-S", socket_path, "list-panes", "-a", "-F", "#{pane_tty}")
        if result["ok"]:
            hidden.update(t for t in result["stdout"].split() if t.startswith("/dev/"))
    return hidden


def pane_for_tty(tty: str) -> Optional[str]:
    """Resolve a pane id from a session's tty, or None (never a wrong match)."""
    target = _norm_tty(tty)
    if not target:
        return None
    listed_at, panes = _pane_map_cache.get("map", (float("-inf"), {}))
    if time.monotonic() - listed_at < _PANE_MAP_TTL and target in panes:
        return panes[target]
    now = time.monotonic()
    panes = {}
    for pane in list_panes():
        panes.setdefault(_norm_tty(pane["tty"]), pane["pane_id"])
    _pane_map_cache["map"] = (now, panes)
    return panes.get(target)


def capture_tty(tty: Optional[str], scrollback: int = 0) -> Optional[str]:
    """Text of the pane running on `tty` (see capture_pane), or None when there
    is no such pane or it can't be captured."""
    pane = pane_for_tty(tty)
    if pane is None:
        return None
    cap = capture_pane(pane, scrollback=scrollback)
    return cap["text"] if cap["ok"] else None


def _display(pane: str, fmt: str) -> Optional[str]:
    """`fmt` expanded by tmux for `pane` (display-message), or None when tmux
    can't answer or the expansion is empty."""
    r = _run("display-message", "-p", "-t", pane, fmt)
    return (r["stdout"].strip() or None) if r["ok"] else None


def pane_current_command(pane: str) -> Optional[str]:
    """Name of the pane's foreground process (tmux #{pane_current_command}), or
    None when it can't be resolved. Best-effort — callers must fail open."""
    return _display(pane, "#{pane_current_command}")


def pane_alive(pane: str) -> bool:
    """Whether `pane` still exists on the server.

    tmux tears a pane down the moment its command exits, so this is also how a
    spawn that died on exec is told apart from one that is running. Asked of
    the pane *list* rather than of the pane: `display-message -p -t %dead`
    exits 0 with empty output on tmux 3.2 instead of failing, so probing the
    target directly reports every dead pane as a live one.
    """
    return any(p["pane_id"] == pane for p in list_panes())


def exit_copy_mode(pane: str) -> None:
    """Kick `pane` out of copy-mode before injecting keystrokes.

    A pane slips into copy-mode from a mouse scroll or view-mode, and while
    there tmux interprets every injected key as a copy-mode command — send-keys
    text is silently eaten and never reaches the TUI's composer. Best-effort:
    a failed probe is treated as "not in mode" and nothing is sent.
    """
    if _display(pane, "#{pane_in_mode}") == "1":
        _run("send-keys", "-t", pane, "-X", "cancel")


def pane_target(pane: str) -> Optional[str]:
    """Human-addressable target ("session:window.pane") for a pane id, or None."""
    return _display(pane, "#{session_name}:#{window_index}.#{pane_index}")


_DEFAULT_SESSION = "fleet"


def _resolve_target() -> dict:
    """The tmux session that hosts the windows the board opens: {target, exists}.

    `$FLEET_TMUX_SESSION` when set, else the board's own session, `fleet`, and
    never another session on the server. The server may be shared with sessions
    the board did not make, and a window opened in one becomes its active window:
    keys sent to that session by name (`send-keys -t <session>`) then land in the
    new card's composer and run as a prompt. `exists=False` means the session is
    not there yet and the caller creates it.
    """
    target = os.environ.get("FLEET_TMUX_SESSION") or _DEFAULT_SESSION
    r = _run("list-sessions", "-F", "#{session_name}")
    sessions = [ln.strip() for ln in r["stdout"].splitlines() if ln.strip()] if r["ok"] else []
    return {"target": target, "exists": target in sessions}


# A pane id printed by `new-window` says the window was created, not that
# anything is running in it: a command that dies on exec takes the window with
# it milliseconds later. Re-probe the pane before calling a spawn good. A live
# pane answers the first probe, and a dead one is only declared dead once every
# wait has passed — a server too busy to answer one probe must never be
# reported as a failed spawn.
_SPAWN_LANDED_WAITS = (0.15, 0.35, 0.5)


def _spawn_landed(pane_id: str) -> bool:
    """Whether a freshly spawned pane is still there a moment later."""
    for wait in _SPAWN_LANDED_WAITS:
        time.sleep(wait)
        if pane_alive(pane_id):
            return True
    return False


def new_window(cwd: str, cmd: Optional[list[str]] = None,
               runs: tuple[str, ...] = ()) -> dict:
    """Open a new tmux window in `cwd` running `cmd`; returns {ok, pane_id, error?}.

    Defaults to spawning `claude --dangerously-skip-permissions` so the fleet can
    drive new sessions non-interactively (no per-action permission prompts blocking
    the pane). Callers that need a different command — e.g. forking or resuming an
    existing session — pass `cmd` explicitly. `runs` names the CLIs `cmd` starts
    in turn, for the pane's PATH (see _pane_env_prefix).

    The window goes into the session `_resolve_target` names. When that session
    doesn't exist yet, `cmd` is launched as it: a fresh detached session (running
    directly, with no placeholder shell), whether the server is already running
    other sessions or not running at all.
    """
    cmd = cmd or ["claude", "--dangerously-skip-permissions"]
    # Launch by absolute path: the pane gets the board's PATH, not the server's
    # (see _resolve_cli). Refusing here beats spawning a window that dies 127.
    exe = _resolve_cli(cmd[0])
    if exe is None:
        # Name the host: a peer's spawn error shows up on the aggregating
        # board's page, where "the board" would read as the wrong machine.
        return {"ok": False,
                "error": f"{cmd[0]} not found on {socket.gethostname()}: not on "
                         f"its board's PATH or in {', '.join(_CLI_FALLBACK_DIRS)} "
                         f"— install it there, or restart that board from a "
                         f"shell that can run {cmd[0]}"}
    # Force-unset the board's venv markers on the pane command itself so a stale
    # tmux server can't re-inject VIRTUAL_ENV into the spawned session, and give
    # the pane the directories `exe` and `runs` were found in if its PATH lacks them.
    cmd = [*_pane_env_prefix(exe, runs), exe, *cmd[1:]]
    target = _resolve_target()
    # `=name:` is that session and only it. A bare name is first looked up as a
    # window of the server's current session, which can be someone else's (a
    # window there named `fleet…` fails the spawn, "index in use"; a numeric
    # session name opens the window in that other session). Without the `=`,
    # tmux falls back to a prefix and then a pattern match, so a `fleet` whose
    # last window closed after list-sessions resolves to `fleet-ops`.
    window = ("new-window", "-P", "-F", "#{pane_id}",
              "-t", f"={target['target']}:", "-c", cwd, *cmd)
    if target["exists"]:
        r = _run(*window)
    else:
        # The session isn't there yet, and the server may or may not be running.
        # Don't let `new-session` be what forks the server: on some tmux builds
        # that daemon — and the long-lived pane process under it — inherits the
        # stdout/stderr pipe `_run`'s subprocess.run is reading, so the read
        # blocks waiting for an EOF that never comes (the dashboard's
        # "Spawning…" hang on a host with no tmux server). Starting the server in
        # its own call lets it daemonize and close those fds first (on a running
        # server it does nothing); the subsequent new-session then only attaches.
        # A new server numbers its panes from %0 again, so a tty→pane map read
        # off the old one could name a live pane of the new one — drop it. On a
        # running server that only costs the next lookup one re-list.
        _pane_map_cache.clear()
        _run("start-server")
        r = _run("new-session", "-d", "-s", target["target"],
                 "-P", "-F", "#{pane_id}", "-c", cwd, *cmd)
        if not r["ok"] and "duplicate session" in r["stderr"]:
            # A spawn running beside this one created the session first.
            r = _run(*window)
    if not r["ok"]:
        return _outcome(r)
    pane_id = r["stdout"].strip()
    if not pane_id:
        return {"ok": False, "error": "tmux opened the window but reported no pane id"}
    if not _spawn_landed(pane_id):
        return {"ok": False, "pane_id": pane_id,
                "error": f"the spawned pane exited immediately: {' '.join(cmd)}"}
    # A tmux server whose config has an error shows that error in the first pane
    # it opens, in view-mode, and view-mode eats every key sent to the pane: the
    # trust prompt's Down, the resume picker's, the first prompt's text. A
    # new-session above that also started the server opens exactly that first
    # pane, so a board whose server had exited (its own socket, after the last
    # card closed) spawned a card it could not drive. Leave the mode now, before
    # anyone types into it.
    exit_copy_mode(pane_id)
    return {"ok": True, "pane_id": pane_id}


def resize_window(pane: str, cols: int, rows: int) -> dict:
    """Size the window holding `pane`. A detached session's window is 80x24, and
    nothing attached will ever widen it. resize-window also pins the window at
    that size (window-size manual); unpinned, it keeps the size while detached
    and takes the size of the next client that attaches."""
    r = _outcome(_run("resize-window", "-t", pane, "-x", str(cols), "-y", str(rows)))
    _run("set-option", "-wu", "-t", pane, "window-size")
    return r


# What a send grows a detached card's window to. Claude Code lays out for the
# rows it has and, when its frame is taller than that, cuts it off at the last
# row instead of scrolling. On tmux's 80x24 a frame topped by the last turn and
# a notice box (a "Bug report drafted" box, 7 rows) had room for two rows of
# draft: the draft's end went below the pane, and every landed check missed it
# (v2.1.326). 80 columns also wrap a draft into the most rows.
_SEND_MIN_COLS, _SEND_MIN_ROWS = 200, 50


def _grow_detached(pane: str) -> None:
    """Grow `pane`'s window to at least _SEND_MIN_COLS x _SEND_MIN_ROWS while no
    client is attached to its session: one that is sizes it, and shows its
    owner the screen at that size."""
    got = (_display(pane, "#{session_attached} #{window_width} #{window_height}") or "").split()
    try:
        attached, cols, rows = map(int, got)
    except ValueError:
        return
    if not attached and (cols < _SEND_MIN_COLS or rows < _SEND_MIN_ROWS):
        resize_window(pane, max(cols, _SEND_MIN_COLS), max(rows, _SEND_MIN_ROWS))


def capture_pane(pane: str, scrollback: int = 0, *, exclude_dim: bool = False) -> dict:
    """Return the text of `pane` as {ok, text} (never raises).

    `scrollback` > 0 includes that many lines of history above the visible area —
    needed for tall interactive menus whose top options scroll off-screen.
    """
    history = ("-S", f"-{scrollback}") if scrollback > 0 else ()
    r = _run("capture-pane", "-p", *(("-e",) if exclude_dim else ()), *history, "-t", pane)
    if not r["ok"]:
        return {"ok": False, "error": r["error"], "text": ""}
    text = _without_dim_text(r["stdout"]) if exclude_dim else r["stdout"]
    return {"ok": True, "text": text}


def _without_dim_text(text: str) -> str:
    """Remove SGR styling and dim ghost text, preserving its line boundaries.

    Codex draws its empty-composer hint dim; matching its plain-text capture
    mistakes short prompts such as 'a' for an unsent draft. Typed text with the
    same words must still count, so distinguish the terminal attribute.
    """
    parts = []
    dim = False
    end = 0
    for match in re.finditer(r"\x1b\[([0-9;]*)m", text):
        chunk = text[end:match.start()]
        parts.append("\n" * chunk.count("\n") if dim else chunk)
        codes = [int(c or 0) for c in match[1].split(";")]
        i = 0
        while i < len(codes):
            code = codes[i]
            if code in (38, 48, 58) and i + 1 < len(codes):
                # Colour components (e.g. palette index 2) aren't attributes.
                i += 5 if codes[i + 1] == 2 else 3
                continue
            if code in (0, 22):
                dim = False
            elif code == 2:
                dim = True
            i += 1
        end = match.end()
    chunk = text[end:]
    parts.append("\n" * chunk.count("\n") if dim else chunk)
    return "".join(parts)


def send_keys(pane: str, *keys: str) -> dict:
    """Send tmux key names (e.g. "1", "Enter", "Escape") into `pane`.

    Unlike send_text, these are interpreted as keys, not literal characters, so
    they drive interactive menus such as Claude's permission prompt.
    """
    return _outcome(_run("send-keys", "-t", pane, *keys))


# A leading "/" opens Claude Code's slash-command autocomplete popup. An Enter
# that arrives in the same instant as the pasted text races that popup and gets
# consumed selecting a completion instead of submitting, so the prompt is lost.
# Waiting this long before Enter lets the popup settle on the typed text.
_SLASH_SETTLE = 0.5

# Codex's TUI composer batches a fast literal-text burst with an Enter that
# lands in the same instant and swallows the Enter — the text stays in the
# composer unsubmitted. A short settle splits the burst from the Enter so it
# registers as a real submit. Applies to EVERY Codex prompt (not just slash),
# so callers pass it explicitly via send_text(settle_before_enter=...).
#
# The catch-up time grows with paste size: a big multi-paragraph prompt is still
# being ingested/re-wrapped when a flat 0.4s Enter arrives, so it gets dropped
# and the prompt sits unsent. Scale the settle with length instead of trusting a
# single magic number, and back it with a submit-verify (see send_text) so the
# rare tail case still self-heals rather than silently stranding the prompt.
_CODEX_ENTER_SETTLE = 0.4          # base/floor
_CODEX_ENTER_SETTLE_PER_KCHAR = 0.5  # extra seconds per 1000 chars pasted
_CODEX_ENTER_SETTLE_MAX = 3.0


# After the submit Enter, re-check the composer this many times, waiting this
# long each round, resending Enter while our text is still stranded there.
_SUBMIT_VERIFY_RETRIES = 3
_SUBMIT_VERIFY_WAIT = 0.4

# What a send reports when the CLI stopped reading after the submit Enter: the
# Enter waits in the pty, so the prompt goes through whenever the CLI wakes.
_UNCONFIRMED_ERROR = ("Enter sent, but the CLI has stopped reading its input — the "
                      "prompt goes through when it wakes. Check the session before "
                      "resending, or it runs twice.")

# Before the submit Enter, confirm the literal text actually reached the
# composer. A busy pane mid-re-render can drop the injected keystrokes outright,
# so a following Enter would submit an empty line and the prompt would vanish
# with no trace. One wait per re-send attempt, escalating: a churning TUI often
# takes well over 0.15s to echo a paste (a stalled one buffers it for seconds),
# and a fixed short wait misreports that lag as a dropped prompt.
_LANDED_VERIFY_WAITS = (0.15, 0.5, 1.2, 2.5)

# How long a CLI gets to read what was typed at it before it counts as having
# stopped reading (polls; a CLI that keeps up costs none of this). A session on
# a host throttled to ~200 MHz took seconds to get through one attempt's keys.
_CLI_READ_POLLS = 200
_CLI_READ_POLL = 0.05

# Claude Code's redraw key. Between repaints the CLI writes only the cells it
# believes changed, so a screen that has come to differ from what it drew stays
# wrong: a retype puts the same diff onto the same wrong cells (seen live: a
# screen changed behind the CLI's back kept failing the landed check through
# every retype, and landed once repainted). Ctrl+L is bound to
# chat:clearInput, whose handler in v2.1.319 is the same as chat:clearScreen's:
# a full repaint from the CLI's own state, the draft kept (seen live in the
# main-screen and the fullscreen renderer, and with the slash popup open; an
# idle CLI repaints in ~0.03s). Every landed-check attempt sends it before its
# clear, so a release that made the key clear the draft as its name says would
# cost nothing.
_REPAINT_KEY = "C-l"


def codex_enter_settle(text_len: int) -> float:
    """Length-scaled settle before Codex's submit Enter (see _CODEX_ENTER_SETTLE)."""
    scaled = _CODEX_ENTER_SETTLE + (text_len / 1000.0) * _CODEX_ENTER_SETTLE_PER_KCHAR
    return min(scaled, _CODEX_ENTER_SETTLE_MAX)


# Footer line of an open /btw aside overlay (the same anchor
# btwscreen._overlay_anchors keys on). While the aside is open, the composer
# line STILL shows the "/btw …" command and the overlay echoes it again below —
# and a resent Enter would dismiss the overlay, killing the aside mid-answer.
# So an on-screen footer means "submitted", never "stranded". Any pre-existing
# overlay was closed by actions.send_prompt before the send, so by verify time
# the footer can only belong to the aside this very submit opened.
_BTW_OVERLAY_FOOTER = "Esc to close"

# The panel a bare `/goal` opens in place of the composer (seen live on
# v2.1.295): "Goal · No goal set · /goal <condition> to set one · Esc to
# dismiss", or, with a goal running, "◎ Goal active · running 2s · Goal: … ·
# /goal clear to stop early · Esc to dismiss". Its `/goal …` hint read as a
# stranded "/goal", so the submit-verify pressed Enter into the panel and
# reported the send failed; and every later send waited out the composer that
# the panel hides. Like the /btw footer, an open panel means our `/goal` went
# through: actions.send_prompt closes any panel already up before it types.
_GOAL_PANEL_FOOTER = "Esc to dismiss"


def goal_panel_open(text: str) -> bool:
    """Whether the /goal panel sits at the foot of the captured screen `text`:
    its footer is the last line, its `/goal …` hint on or just above it. The
    footer alone is not enough — other informational overlays dismiss on Esc
    too — and an ordinary screen ends in the composer's status line."""
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if not lines or not lines[-1].endswith(_GOAL_PANEL_FOOTER):
        return False
    return any(ln.startswith("/goal ") for ln in lines[-3:])

# Claude collapses a paste past ~1000 chars into a "[Pasted text #N]"
# placeholder (multi-line pastes render "[Pasted text #N +M lines]") and keeps
# the full content internally, expanding it on submit. The literal tail is
# never on screen, so requiring it made every long prompt fail landed-verify.
# Matched against the whitespace-squeezed composer region, hence no spaces.
_PASTED_PLACEHOLDER_RE = re.compile(r"\[Pastedtext#\d+[^\]]*\]")


def _needle(text: str) -> str:
    """The distinctive tail of `text` the landed/submitted checks look for,
    whitespace-squeezed so it survives the composer's soft-wrapping."""
    return "".join(text.split())[-24:]


# The glyph each CLI opens its composer line with, by Window.platform. hmz's
# composer is Claude's shape. Every read of a composer — has our text landed,
# is it empty, what is in it — anchors on the DRIVEN CLI's glyph and that one
# only, so every one of them takes it as an argument rather than guessing: the
# other CLI's glyph turns up as ordinary content. Claude draws `›` in its task
# list (" › blocked by #N"), which it puts BELOW the composer; a reader taking
# the last of either glyph as the composer read an empty Claude composer as
# holding "blocked by #N", cleared it blind on every landed-verify attempt, and
# blamed a failed send on "other text" that was never there.
#
# Codex has two: `›`, and at reasoning effort "ultra" a bold magenta `»`
# instead (0.160.0; low through max all draw `›`). Its numbered pickers keep
# `›` as their cursor at every effort. Read with `›` alone, an ultra session
# had no composer on screen, and every send failed "composer not on screen".
COMPOSER_MARKERS = {"claude": ("❯",), "codex": ("›", "»"), "hmz": ("❯",)}


def composer_marker(platform: str, screen: str = "") -> str:
    """The glyph `platform`'s composer opens with on `screen`: of that CLI's
    glyphs, the one drawn last, since the composer sits below everything it
    draws them in. The CLI's first glyph when `screen` shows none, or isn't
    given. Anything not named is driven down Claude's send path, so it is
    read with Claude's glyph too."""
    glyphs = COMPOSER_MARKERS.get(platform, COMPOSER_MARKERS["claude"])
    return max(glyphs, key=screen.rfind)


# A draft taller than the composer's share of the pane scrolls inside it to keep
# the cursor in view: its first row, the one the marker opens, goes off the top,
# and the composer's top rule reads "─── ↑ N more ───" (v2.1.326: past 7 rows on
# a 24-row pane, ~350 CJK chars at 80 columns). Read on the marker alone, every
# long prompt that landed in a detached 80x24 card read as "no composer marker
# on screen", and the send gave up.
_SCROLLED_TOP_RE = re.compile(r"^─+ ↑ \d+ more ─.*\n?", re.M)


def _composer_region(cap: str, marker: str) -> Optional[str]:
    """`cap` from the composer's first row on screen to the end: from the last
    `marker`, or from under a scrolled composer's top rule (_SCROLLED_TOP_RE)
    when that comes later. None when neither is on screen: no composer."""
    start = cap.rfind(marker)
    for m in _SCROLLED_TOP_RE.finditer(cap):
        start = max(start, m.end())
    return cap[start:] if start != -1 else None


def _composer_has_tail(pane: str, text: str, marker: str) -> bool:
    """_tail_in over a fresh capture of `pane`."""
    cap = (capture_pane(pane, exclude_dim=True) if marker in COMPOSER_MARKERS["codex"]
           else capture_pane(pane))
    return _tail_in(cap.get("text", ""), text, marker)


def _tail_in(cap: str, text: str, marker: str) -> bool:
    """True if a distinctive tail of `text` still sits in the composer of the
    captured screen `cap`, stranded and awaiting a submit Enter.

    The composer is _composer_region: from the last `marker` (see
    COMPOSER_MARKERS: anchored on a Claude task line's `›` instead, the region
    starts below the real composer and a landed prompt reads as "never
    landed"), or from under a scrolled composer's top rule. A submitted
    prompt is echoed as a turn ABOVE the marker (same glyph, hence "last") and
    leaves the composer empty (a dim ghost suggestion, never our text).
    Whitespace is squeezed on both sides so the needle survives the composer's
    soft-wrapping and indentation.

    Exception: a /btw aside keeps its command text on the composer line for as
    long as its answer overlay is open, so the overlay footer in the region
    means the prompt DID submit (see _BTW_OVERLAY_FOOTER). So does an open
    /goal panel, whose `/goal …` hint would otherwise match (goal_panel_open).

    No composer on screen means the TUI exited or was suspended and its parent
    shell owns the pty. The injected text still echoes there (line-discipline
    echo at a bash prompt), and matching that echo would make send_text press
    Enter and EXECUTE the prompt as a shell command.
    """
    needle = _needle(text)
    if not needle:
        return False
    region = _composer_region(cap, marker)
    if region is None:
        return False
    if _BTW_OVERLAY_FOOTER in region or goal_panel_open(cap):
        return False
    # Use the same bounds as other composer reads. Codex separates its status
    # and session title with a blank line, without a horizontal bottom rule.
    squeezed = "".join((_composer_text(cap, marker) or "").split())
    if _PASTED_PLACEHOLDER_RE.search(squeezed):
        return True
    return needle in squeezed


# One verified-clear pass reads the pane at most this many times; the blind
# fallback queues this many clearing presses. Sized to out-clear the worst
# wrapped paste a composer can hold: anything past ~1000 chars collapses to a
# one-line placeholder, and 1000 double-width CJK chars on a narrow (~60 col)
# pane wrap to ~35 lines.
_CLEAR_VERIFY_TRIES = 40
_CLEAR_BLIND_PRESSES = 40
_CLEAR_POLL = 0.1

# One clearing press. Ctrl-U alone is not enough (seen live on v2.1.286/287):
# it is readline's kill-to-start of the cursor's visual row, so text RIGHT of
# the cursor survives every press. With the cursor parked mid-line, a
# Ctrl-U-only clear left that tail in place, our text was typed in front of
# it, landed-verify still matched (it looks for our tail as a substring), and
# the prompt went out corrupted ("...DONELEFTOVER-tail"). End first takes the
# whole row. Ctrl-U on an emptied row deletes the newline above, but that reads
# as no progress on screen and sent multi-line leftovers to the blind fallback;
# Backspace joins the rows within the same press instead. On an empty composer
# all three keys are no-ops.
_CLEAR_KEYS = ("End", "C-u", "BSpace")

# Chrome the composer is boxed in: horizontal rules in the current borderless
# layout, box borders in older bordered builds.
_CHROME_CHARS = set("─│╭╮╰╯▔ ")


def _composer_text(cap_text: str, marker: str) -> Optional[str]:
    """What is sitting in the composer: its first row on screen (after the
    marker) plus wrapped continuation lines, stopping at the chrome below it
    (rule / box border / blank / the ⏵⏵ status line); of a scrolled composer,
    the rows still on screen. None when no composer is on screen
    (_composer_region). `marker` is the driven CLI's glyph alone (see
    COMPOSER_MARKERS)."""
    region = _composer_region(cap_text, marker)
    if region is None:
        return None
    head, *rest = region.splitlines() or [""]
    parts = [head.removeprefix(marker).strip("│")]
    for ln in rest:
        s = ln.strip()
        if not s or set(s) <= _CHROME_CHARS or s.startswith("⏵⏵"):
            break
        parts.append(ln.strip("│"))
    return "\n".join(p.strip() for p in parts).strip()


def _clear_composer(pane: str, marker: str) -> None:
    """Empty `pane`'s composer — the one `marker` opens — going by what the
    screen shows of it.

    Claude's composer removes at most one visual LINE per clearing press (see
    _CLEAR_KEYS), so a single press leaves most of a partial paste in place —
    the retry then concatenates into a corrupted prompt. Press per line,
    re-reading the pane until the composer is empty. When reading stops making
    progress (a stalled pane never redraws; ghost hint text never deletes) or
    the pane can't be captured, fall back to queueing blind presses: a stalled
    pty delivers them after the buffered text whenever it wakes, clearing it
    line by line, and every extra press is a no-op on an empty composer.

    The screen shows only what the CLI has drawn: not text still on its way in,
    and not text a screen out of step with the CLI has lost. Claude's send path
    clears with _queue_clear instead (see _send_until_landed).
    """
    prev = None
    for _ in range(_CLEAR_VERIFY_TRIES):
        cap = capture_pane(pane)
        content = _composer_text(cap.get("text", ""), marker) if cap.get("ok") else None
        if content == "":
            return
        if content is None or content == prev:
            break  # unreadable or no progress — go blind
        prev = content
        send_keys(pane, *_CLEAR_KEYS)
        time.sleep(_CLEAR_POLL)
    _queue_clear(pane)


def _queue_clear(pane: str) -> None:
    """Queue enough clearing presses to empty the fullest composer, without
    reading the screen. The pty hands them to the CLI in order, after whatever
    was sent before them, so they wipe text the CLI has not read yet as surely
    as text it has drawn; on an empty composer each is a no-op. One send-keys
    carries them all: the CLI takes keys that arrive together in order, one
    after another."""
    send_keys(pane, *(_CLEAR_KEYS * _CLEAR_BLIND_PRESSES))


# Post-mortem trace for the send path: landed-verify attempts append what the
# pane actually showed, so a "never landed" toast can be diagnosed from the
# recorded frames instead of re-probing a pane whose state is long gone.
# Host-suffixed for the same reason as uvicorn's log — the repo dir is on a
# shared mount and instances on other hosts would interleave a single file.
_SEND_DEBUG_LOG = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    f"send_debug.{os.uname().nodename}.log")


# How much of a missed frame a send-debug line keeps.
_DEBUG_FRAME_MAX = 4000


def _send_debug(msg: str) -> None:
    """Best-effort append; a send must never fail because its trace can't."""
    # The test suite drives these same paths with fake panes; keep its noise
    # out of the log an operator reads to debug a real failed send.
    if "PYTEST_CURRENT_TEST" in os.environ:
        return
    try:
        with open(_SEND_DEBUG_LOG, "a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%m-%d %H:%M:%S')} {msg}\n")
    except OSError:
        pass


def _literal_key_arg(text: str) -> str:
    """Escape a trailing semicolon for `send-keys -l`.

    tmux's command parser splits a command sequence on an argument that ENDS
    with an unescaped ";" — even when the argument arrives as its own argv
    element — so a prompt ending in ";" is typed minus its final character.
    The landed-verify's needle then keeps that ";" and can never match: every
    retry misses, the give-up path clears the composer, and the send reports
    "stayed empty" for a prompt that in fact landed. Mid-text semicolons are
    not separators; only the final one needs the escape."""
    return text[:-1] + "\\;" if text.endswith(";") else text


def _send_literal(pane: str, text: str) -> dict:
    """Type `text` into `pane` as literal characters, not key names: {ok[, error]}."""
    return _outcome(_run("send-keys", "-t", pane, "-l", "--", _literal_key_arg(text)))


def _resync_size(pane: str) -> None:
    """Have the program in `pane` re-read the window size, by sending it the
    SIGWINCH a resize sends.

    A program that misses a resize keeps drawing for the old size, and a missed
    shrink hides a long draft from the landed check: Claude Code gives its
    composer a share of the rows it believes it has, so laid out for a taller
    window, its frame runs past the pane's last row. The draft's end, the rule
    and the status line under it all land on that last row, so no wait and no
    retype ever shows the end _tail_in looks for, and an empty composer reads as
    holding the status line. A program already at the right size re-reads the
    same size and redraws nothing.

    The kernel signals a resize to the terminal's foreground process group,
    which is the CLI even when a shell started it; so does this. Linux-only
    (reads /proc) and best-effort: a pane whose process can't be resolved or
    signalled is left as it is."""
    pid = _display(pane, "#{pane_pid}")
    if not pid:
        return
    try:
        with open(f"/proc/{int(pid)}/stat") as f:
            # The fields after "(comm)" (which may hold spaces or parens):
            # state ppid pgrp session tty_nr tpgid ...
            tpgid = int(f.read().rsplit(")", 1)[1].split()[5])
        if tpgid > 0:
            os.killpg(tpgid, signal.SIGWINCH)
    except (OSError, ValueError, IndexError):
        pass


def _pty_unread(tty: str) -> Optional[int]:
    """Bytes typed at terminal `tty` that its program has not read yet; None
    when the queue can't be read. Linux-only."""
    try:
        fd = os.open(tty, os.O_RDONLY | os.O_NOCTTY | os.O_NONBLOCK)
        try:
            queued = array.array("i", [0])
            fcntl.ioctl(fd, termios.FIONREAD, queued)
            return queued[0]
        finally:
            os.close(fd)
    except OSError:
        return None


def _cli_read_all(pane: str) -> bool:
    """Wait for the CLI in `pane` to read everything typed at it; False if it
    still hasn't after _CLI_READ_POLLS.

    The screen says nothing about keys the CLI has not read: until then an
    empty composer means only that it is behind. A pane whose queue can't be
    read counts as read, leaving the caller's own wait to cover it — and says
    so in the send-debug log, since the send then went without this check."""
    tty = _display(pane, "#{pane_tty}")
    for _ in range(_CLI_READ_POLLS):
        unread = _pty_unread(tty) if tty else None
        if unread is None:
            _send_debug(f"read-check pane={pane} tty={tty!r} queue unreadable, not checked")
            return True
        if not unread:
            return True
        time.sleep(_CLI_READ_POLL)
    return False


def _send_until_landed(pane: str, text: str, marker: str) -> bool:
    """Send `text` literally into `pane`, confirming it reached the composer.

    A busy pane can drop the injected keystrokes during a re-render, so the text
    never arrives and a following Enter submits nothing — the prompt vanishes
    with no transcript trace (the dashboard then shows a phantom "Queued"). Re-
    send until the composer holds our text, clearing the composer before EVERY
    attempt (see _queue_clear) so nothing already sitting there can
    concatenate into a corrupted prompt.
    Returns False if the text never lands after the retries — the caller then
    reports the failure rather than pressing Enter on a lost prompt.

    The check reads the screen, and the screen can be out of step with the CLI
    in three ways:

    * A CLI that missed a shrink draws a long draft's end below the last row,
      where it never shows (see _resync_size), so the size is resynced before
      anything is read. A pane too short for the CLI's frame cuts the draft's
      end off the same way (see _SEND_MIN_ROWS), so a detached one is grown
      first.
    * A screen can differ from what the CLI drew, which no retype repairs (see
      _REPAINT_KEY), so every attempt starts with a repaint.
    * A busy or stalled CLI has not drawn what it has not read: the pty buffers
      our text, possibly for seconds, while the screen still shows the empty
      composer. So an attempt is judged only once the CLI has read it
      (_cli_read_all). Judged sooner it reads as a miss, and the retry's clear
      wipes the copy the CLI was about to draw: on a host throttled to ~200 MHz
      each attempt's keys outlasted the early waits, and only the last wait
      could ever see the text. A CLI that stops reading ends the send, with
      nothing more piled on it.
      Cleared by the screen, a retry would send no clearing press and type a
      second copy behind the first, and the check, which matches a tail, would
      pass the doubled draft to Enter (seen live: a CLI stalled for a second
      got three copies). So every attempt clears blind (_queue_clear), queued
      behind everything already sent, and so does giving up: when the CLI
      wakes, the late text is wiped, "never landed" stays true, and nothing is
      left to join the next send. A blind clear also wipes a leftover that a
      screen out of step shows as empty.
    """
    _grow_detached(pane)
    _resync_size(pane)
    for attempt, wait in enumerate(_LANDED_VERIFY_WAITS):
        # Clear before every attempt, the FIRST one included. Whatever is in the
        # composer when we arrive takes the lead and our text lands appended to
        # it — and the landed check below matches a TAIL, so the concatenation
        # reads as a clean landing and the Enter submits the corrupted prompt.
        # The leftover is usually the board's own previous send: submit-verify
        # gives up with the text still sitting there, so pressing the card's
        # Clear on a wedged session typed "/clear", failed to submit it, and the
        # next Clear submitted the literal text "/clear/clear" — which Claude
        # answers as prose ("type /clear on its own line") instead of clearing,
        # leaving the session unclearable from the board for good.
        send_keys(pane, _REPAINT_KEY)
        _queue_clear(pane)
        literal = _send_literal(pane, text)
        if not literal["ok"]:
            _send_debug(f"landed pane={pane} attempt={attempt} "
                        f"send-keys FAILED: {literal.get('error')!r}")
            return False
        if not _cli_read_all(pane):
            _send_debug(f"landed pane={pane} attempt={attempt} CLI is not reading its input")
            break
        time.sleep(wait)
        # One capture, both judged and logged: a miss records the very frame it
        # was decided on, not a later one the pane has since redrawn.
        cap = capture_pane(pane).get("text", "")
        if _tail_in(cap, text, marker):
            if attempt:
                _send_debug(f"landed pane={pane} attempt={attempt}")
            return True
        # The composer region, bounded since the log is never rotated: a draft
        # cut off by the pane's last row and one cut off by a stale screen
        # differ only past the draft's head.
        region = _composer_region(cap, marker)
        frame = ("".join(region.split())[:_DEBUG_FRAME_MAX] if region is not None
                 else f"NO-MARKER tail={cap[-120:]!r}")
        _send_debug(f"landed pane={pane} attempt={attempt} wait={wait} MISS "
                    f"needle={_needle(text)!r} frame={frame!r}")
    _queue_clear(pane)  # wipe the buffered text on wake
    _send_debug(f"landed pane={pane} gave up after {attempt + 1} attempts")
    return False


def send_text(
    pane: str,
    text: str,
    settle_before_enter: float = 0.0,
    verify_landed: bool = False,
    *,
    marker: str,
) -> dict:
    """Send `text` literally into `pane`, then a separate Enter to submit it.

    `marker` is the composer glyph of the CLI in `pane` (composer_marker); every
    check below reads the composer it opens.

    `settle_before_enter` pauses between the pasted text and the Enter. Some TUIs
    (Codex always; Claude when a slash-command popup is open) coalesce a rapid
    text burst with an immediately-following Enter and drop the Enter instead of
    submitting; the settle lets the composer catch up. The slash case is detected
    here; platform-wide needs (e.g. Codex) are passed in by the caller. When both
    apply, the longer wait wins.

    `verify_landed` (Claude) confirms the literal text actually reached the
    composer before Enter, re-sending it if a busy-pane re-render dropped the
    keystrokes — otherwise the Enter submits an empty line and the prompt is
    lost. After Enter, the composer is checked to have actually emptied, and
    Enter resent a couple of times while the prompt is still sitting there, so an
    under-tuned settle (Codex) can't silently strand a prompt — and so can't
    Claude's slash popup, which even after the settle can consume the Enter
    selecting the highlighted completion, leaving the command (e.g. "/clear") in
    the composer unsubmitted; the resent Enter then submits it for real. An
    Enter is resent only once the CLI has read the one before it; a CLI that
    stops reading ends the send as "unconfirmed", with nothing more queued.
    """
    if verify_landed:
        if not _send_until_landed(pane, text, marker):
            return {"ok": False, "error": "prompt text never landed in composer",
                    "reason": "unlanded"}
    else:
        literal = _send_literal(pane, text)
        if not literal["ok"]:
            return literal
    delay = settle_before_enter
    if text.lstrip().startswith("/"):
        delay = max(delay, _SLASH_SETTLE)
    if delay > 0:
        time.sleep(delay)
    enter = send_keys(pane, "Enter")
    if not enter["ok"]:
        return enter
    for resends in range(_SUBMIT_VERIFY_RETRIES + 1):
        # A composer the Enter hasn't reached proves nothing, and another Enter
        # would only queue behind it: when the CLI wakes, the first submits the
        # prompt and a send reported unsent has gone through after all.
        if not _cli_read_all(pane):
            _send_debug(f"submit pane={pane} CLI is not reading after {resends + 1} Enter(s)")
            return {"ok": False, "error": _UNCONFIRMED_ERROR, "reason": "unconfirmed"}
        time.sleep(_SUBMIT_VERIFY_WAIT)
        if not _composer_has_tail(pane, text, marker):
            return {"ok": True}
        if resends == _SUBMIT_VERIFY_RETRIES:
            break
        resent = send_keys(pane, "Enter")
        if not resent["ok"]:
            return resent
    return {"ok": False, "error": "prompt still unsent after retries"}


# A bracketed paste lands in hmz's composer in ~0.06s whatever its length. The
# length-scaled wait is for a TUI that hasn't turned bracketed paste on, where
# tmux delivers the paste as plain keystrokes and hmz re-renders per key (850
# chars of CJK took 1s that way, 1700 took 2.4s). Polled, so a quick landing
# costs nothing; nothing is resent meanwhile.
_CONFIRMED_LANDED_BASE = 3.0
_CONFIRMED_LANDED_PER_KCHAR = 3.0
_CONFIRMED_LANDED_MAX = 12.0
_CONFIRMED_POLL = 0.1
# After each Enter, how long to look for the TUI's own record of the line before
# deciding the Enter didn't take.
_CONFIRMED_TOOK_WAIT = 3.0
# Once taken, how long to watch for the TUI refusing it on screen (hmz answers
# a `$flow` it doesn't have from a worker, a moment after writing the line down).
_CONFIRMED_REFUSAL_WAIT = 1.5


def _shown_above_composer(pane: str, text: str, marker: str) -> bool:
    """True if the tail of `text` is on screen above an empty composer — the
    one `marker` opens: the line was submitted and echoed into the transcript."""
    needle = _needle(text)
    cap = capture_pane(pane).get("text", "")
    idx = cap.rfind(marker)
    if not needle or idx == -1 or _composer_text(cap, marker):
        return False
    return needle in "".join(cap[:idx].split())


def _paste(pane: str, text: str) -> dict:
    """Paste `text` into `pane` as one bracketed paste.

    Through a uniquely named buffer (buffers are server-wide, and two sends can
    overlap), loaded from stdin rather than argv, and deleted by the paste. -p
    brackets it when the app has asked for bracketed paste, so the app takes it
    as one Paste rather than a key per character; -r keeps a newline a newline
    instead of tmux's default CR, which an app without bracketed paste would
    read as Enter."""
    name = f"fleet-send-{os.getpid()}-{time.monotonic_ns()}"
    loaded = _run("load-buffer", "-b", name, "-", input=text)
    if not loaded["ok"]:
        return loaded
    pasted = _run("paste-buffer", "-p", "-r", "-d", "-b", name, "-t", pane)
    if not pasted["ok"]:
        _run("delete-buffer", "-b", name)
    return pasted


def send_text_confirmed(
    pane: str,
    text: str,
    took: Callable[[], bool],
    marker: str,
    refused: Optional[Callable[[], str]] = None,
) -> dict:
    """Paste `text` into `pane` once, Enter, and succeed only when `took()` says
    the TUI actually took the line — and, given `refused`, didn't then answer it
    with a refusal (what `refused()` returns) instead of acting on it.

    For hmz, where _send_until_landed + submit-verify lose prompts and report
    them sent (seen live: a 621-char prompt, ok returned, nothing ran). Typed a
    key at a time, a long prompt takes hmz seconds to ingest, and hmz resolves
    bound keys — Backspace, Ctrl-U, End — on its app pump AHEAD of the
    characters still queued at its editor. So the first 0.15s landed check
    missed, the clear-and-retype fired mid-ingest, the clear keys jumped the
    queue, the two copies and the clears interleaved, and the Enter sent an
    editor that ended up empty — which hmz ignores, and which an "is our tail
    gone from the composer" check reads as a submit.

    So the text goes in as one paste (see _paste), once, never resent, and is
    given as long as its length could need to land; and after Enter an emptied
    composer counts for nothing — only `took()`, the caller's positive evidence,
    does. Enter is resent only while the text still sits in the composer.
    """
    _clear_composer(pane, marker)
    pasted = _paste(pane, text)
    if not pasted["ok"]:
        return _outcome(pasted)
    wait = min(_CONFIRMED_LANDED_BASE + len(text) / 1000.0 * _CONFIRMED_LANDED_PER_KCHAR,
               _CONFIRMED_LANDED_MAX)
    deadline = time.time() + wait
    while not _composer_has_tail(pane, text, marker):
        if time.time() >= deadline:
            _clear_composer(pane, marker)
            _send_debug(f"confirmed pane={pane} never landed in {wait:.1f}s")
            return {"ok": False, "error": "prompt text never landed in composer",
                    "reason": "unlanded"}
        time.sleep(_CONFIRMED_POLL)
    for _ in range(_SUBMIT_VERIFY_RETRIES):
        enter = send_keys(pane, "Enter")
        if not enter["ok"]:
            return enter
        until = time.time() + _CONFIRMED_TOOK_WAIT
        while time.time() < until:
            time.sleep(_CONFIRMED_POLL)
            if took():
                return _not_refused(refused)
        if not _composer_has_tail(pane, text, marker):
            break  # the composer let go of it and nothing took it; Enter won't help
    stranded = _composer_has_tail(pane, text, marker)
    _send_debug(f"confirmed pane={pane} not taken, stranded={stranded}")
    if stranded:
        return {"ok": False, "error": "prompt still unsent after retries"}
    return {"ok": False,
            "error": "the composer emptied but the prompt was never taken — not sent"}


def _not_refused(refused: Optional[Callable[[], str]]) -> dict:
    """The outcome of a line the TUI took: ok, unless it says no to it on screen.
    Taken and refused is no send: nothing runs, and the draft is kept."""
    if refused is None:
        return {"ok": True}
    until = time.time() + _CONFIRMED_REFUSAL_WAIT
    while True:
        said = refused()
        if said:
            _send_debug(f"confirmed taken, then refused: {said!r}")
            return {"ok": False, "error": f"taken but not run — {said}"}
        if time.time() >= until:
            return {"ok": True}
        time.sleep(_CONFIRMED_POLL)
