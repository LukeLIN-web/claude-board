"""Read ~/.claude/sessions/*.json and enrich each with TTY + project metadata."""
from __future__ import annotations

import json
import os
import re
import subprocess
import time
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Iterator, NamedTuple, Optional

# CLAUDE_FLEET_HOME points the board at a fixture tree instead (screenshots, demos, tests).
HOME_BASE = Path(os.environ.get("CLAUDE_FLEET_HOME") or Path.home()).expanduser()
CLAUDE_HOME = HOME_BASE / ".claude"
SESSIONS_DIR = CLAUDE_HOME / "sessions"
PROJECTS_DIR = CLAUDE_HOME / "projects"

# Where core/usage.py runs the throwaway claude it reads /usage from. It is a
# live claude with a session file like any other, so discovery would card it for
# the seconds it lives; `_cwd_visible` keeps it off the board instead. Inside the
# repo so it inherits whatever folder trust the board's own directory has.
PROBE_CWD = Path(__file__).resolve().parents[1] / ".usage-probe"


# What auto-compact's "auto" window, the default, comes to: "near 400K on most
# current 1M models" (Claude Code's changelog).
_AUTO_COMPACT_WINDOW = 400_000


def _read_json(path: Path) -> dict:
    try:
        d = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    return d if isinstance(d, dict) else {}


def claude_context_window(model: str, used: int) -> Optional[int]:
    """The smallest limit on the session's context that `used` tokens still fit
    in: the auto-compact window this host's settings name — the one /autocompact
    saved for `model`, over the one for every model — or the model's own window,
    from the catalogs Claude Code caches. The setting caps nothing: a session
    with auto-compact off, or older than the setting, runs past it."""
    settings = _read_json(CLAUDE_HOME / "settings.json")
    saved = (settings.get("modelSettings") or {}).get(model) or {}
    window = saved.get("autoCompactWindow") or settings.get("autoCompactWindow")
    limits = [window if isinstance(window, int) else _AUTO_COMPACT_WINDOW]
    for f in (CLAUDE_HOME / "cache" / "model-catalog").glob("*-cc.json"):
        config = (_read_json(f).get("catalog") or {}).get("config") or {}
        limits += [(m.get("runtime") or {}).get("max_input_tokens")
                   for m in config.get("models") or () if m.get("id") == model]
    return min((n for n in limits if isinstance(n, int) and n >= used), default=None)


def _cwd_to_project_slug(cwd: str) -> str:
    """Mirror Claude Code's project-dir naming: / _ . all become -"""
    return cwd.replace("/", "-").replace("_", "-").replace(".", "-")


def _is_hidden_cwd(cwd: str) -> bool:
    """Hide internal agent sub-sessions: SDK-spawned agents live under a
    `.slock/agents/...` working dir and are noise on the dashboard, not real
    user windows."""
    return ".slock" in Path(cwd).parts


def _parse_prefixes(env_value: str) -> list[str]:
    """Split a colon/comma-separated list of path prefixes into normalized
    absolute paths. Blank entries are dropped."""
    out: list[str] = []
    for chunk in env_value.replace(",", ":").split(":"):
        chunk = chunk.strip()
        if chunk:
            out.append(os.path.normpath(os.path.expanduser(chunk)))
    return out


# Machine-local visibility filter (default: show everything, so any host that
# leaves these env vars unset is unaffected). Set them per-host — e.g. in a
# gitignored .env.local sourced by run.sh — not in committed code.
#   CLAUDE_FLEET_CWD_INCLUDE — if set, only sessions whose cwd is under one of
#                             these path prefixes are shown.
#   CLAUDE_FLEET_CWD_EXCLUDE — sessions under any of these prefixes are hidden.
# Exclude wins over include. Both are colon/comma-separated prefix lists.
_CWD_INCLUDE = _parse_prefixes(os.environ.get("CLAUDE_FLEET_CWD_INCLUDE", ""))
_CWD_EXCLUDE = _parse_prefixes(os.environ.get("CLAUDE_FLEET_CWD_EXCLUDE", ""))


def _under(cwd: str, prefix: str) -> bool:
    cwd_n = os.path.normpath(cwd)
    # rstrip: the root prefix "/" already ends in the separator, and "//" would
    # match nothing — CLAUDE_FLEET_CWD_INCLUDE=/ hid every session.
    return cwd_n == prefix or cwd_n.startswith(prefix.rstrip(os.sep) + os.sep)


def _cwd_visible(cwd: str) -> bool:
    """Whether a session with this working dir passes the machine-local filter.
    The board's own usage probe (core/usage.py) never does, whatever the filter."""
    if cwd and _under(cwd, str(PROBE_CWD)):
        return False
    if any(_under(cwd, p) for p in _CWD_EXCLUDE):
        return False
    return not _CWD_INCLUDE or any(_under(cwd, p) for p in _CWD_INCLUDE)


def _slug_under(slug: str, prefix: str) -> bool:
    prefix_slug = _cwd_to_project_slug(prefix)
    return slug == prefix_slug or slug.startswith(prefix_slug.rstrip("-") + "-")


def slug_visible(slug: str) -> bool:
    """Same filter as `_cwd_visible`, but for a `projects/<slug>` dir name.

    The slug is a lossy encoding of the cwd (/ _ . all become -), so this
    over-matches — not only `a/b` vs `a_b`, but every sibling whose name extends
    an included dir with "-": `proj` lets `proj-evil` through. Prefer
    `transcript_visible` wherever there is a transcript to read."""
    if any(_slug_under(slug, p) for p in _CWD_EXCLUDE):
        return False
    return not _CWD_INCLUDE or any(_slug_under(slug, p) for p in _CWD_INCLUDE)


# transcript path -> the cwd its rows record. A transcript never changes
# directory, so a hit is kept for good; a file with no cwd row yet is re-read.
_TRANSCRIPT_CWD: dict[str, str] = {}


def _transcript_cwd(path: Path) -> str:
    """The cwd a transcript was written from, "" if no row names one yet. Claude
    puts it on its rows; a Codex rollout, in the payload of the session_meta it
    opens with."""
    key = str(path)
    if key in _TRANSCRIPT_CWD:
        return _TRANSCRIPT_CWD[key]
    cwd = ""
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for _, line in zip(range(200), f):
                try:
                    d = json.loads(line)
                except ValueError:
                    continue
                if isinstance(d, dict) and d.get("type") == "session_meta":
                    d = d.get("payload")
                c = d.get("cwd") if isinstance(d, dict) else None
                if isinstance(c, str) and c:
                    cwd = c
                    break
    except OSError:
        return ""
    if cwd:
        _TRANSCRIPT_CWD[key] = cwd
    return cwd


def transcript_visible(path: str | Path) -> bool:
    """Whether a Claude transcript's or Codex rollout's session passes the
    machine-local filter.

    Decided on the cwd the transcript records; the dir's slug, which over-matches
    (see slug_visible), is only the fallback for a file whose rows name no cwd
    yet. For a rollout that is a date dir, which no prefix covers, so an
    allowlist hides it and an exclude list alone does not."""
    if not (_CWD_INCLUDE or _CWD_EXCLUDE):
        return True
    p = Path(path)
    cwd = _transcript_cwd(p)
    return _cwd_visible(cwd) if cwd else slug_visible(p.parent.name)


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def proc_environ(pid: int) -> dict[str, str]:
    """The environment `pid` was started with, or {} where it can't be read."""
    try:
        env = Path(f"/proc/{pid}/environ").read_bytes().split(b"\0")
    except OSError:
        return {}
    return dict(kv.decode(errors="replace").split("=", 1) for kv in env if b"=" in kv)


def _ps_tty(raw: str) -> Optional[str]:
    """The device a `ps` tty column names, or None for a process with no
    controlling terminal ("?", "??") — a background job, not a window."""
    return f"/dev/{raw}" if raw and raw not in ("?", "??") else None


def _proc_cwd(pid: int) -> str:
    """The directory `pid` runs in, "" where /proc can't say."""
    try:
        return os.readlink(f"/proc/{pid}/cwd")
    except OSError:
        return ""


def _proc_start_ms(pid: int) -> int:
    """Immutable process start time (ms) from the /proc/<pid> dir mtime; 0 if the
    process is gone. Constant for the life of the pid, so it makes a stable card-
    ordering anchor — see the started_at note in list_windows."""
    try:
        return int(os.stat(f"/proc/{pid}").st_mtime * 1000)
    except Exception:
        return 0


class Proc(NamedTuple):
    """One process, as `ps` lists it."""
    ppid: int
    stat: str   # raw ps STAT; its first letter is the scheduler state ('D' == uninterruptible sleep)
    tty: str    # controlling terminal, e.g. "pts/3"; "?" (Linux) / "??" (macOS) for none
    comm: str   # process name — what counts as a shell
    args: str   # terminal process's command line; empty when not read


# ucomm leads because it is the one column besides args that can hold spaces
# ("tmux: server"), and args has to come last since it runs to the end of the
# line — so a row is split on the pid/ppid/STAT that follow the name. ucomm is
# the process name: `comm` on Linux, while macOS's `comm` is the executable's
# path, which ps cuts to 16 characters anywhere but the last column.
_PS_FORMAT = "ucomm=,pid=,ppid=,stat=,tty="
_PS_ROW = re.compile(r"^(.*?)\s+(\d+)\s+(\d+)\s+([A-Z]\S*)\s+(\S+)(?:\s+(.*))?$")

# One process snapshot serves every reader of the process table in a tick: a
# `ps -e` costs ~55 ms on a busy host. The 2s watcher tick reads it fresh;
# whatever else runs within the second shares it.
_PROC_TTL = 1.0
_proc_cache: tuple[float, dict[int, Proc]] = (float("-inf"), {})


def _clear_caches() -> None:
    """Forget the cached process table, so the next read runs `ps` (tests that
    stub `ps` call this first)."""
    global _proc_cache
    _proc_cache = (float("-inf"), {})


def _read_ps(*select: str, columns: str = _PS_FORMAT) -> dict[int, Proc]:
    """The processes `ps` lists for `select`, by pid; {} when it fails."""
    try:
        out = subprocess.check_output(
            ["ps", *select, "-o", columns],
            stderr=subprocess.DEVNULL, timeout=5,
        ).decode("utf-8", "replace")
    except Exception:
        return {}
    procs = {}
    for line in out.splitlines():
        m = _PS_ROW.match(line)
        if m:
            comm, pid, ppid, stat, tty, args = m.groups()
            procs[int(pid)] = Proc(int(ppid), stat, tty,
                                   comm.strip().rsplit("/", 1)[-1], args or "")
    return procs


def proc_table(max_age: float = _PROC_TTL) -> dict[int, Proc]:
    """Fresh process metadata, with command lines for terminal processes.

    Reading another process's argv can block in access_remote_vm, so argv is
    asked for only where a card could be: a second pass over the processes on a
    terminal. Where that pass says nothing `args` stays empty, so discovery
    cannot mistake a headless agent for an interactive one.
    A table read within `max_age` seconds is shared; callers must not change it.
    """
    global _proc_cache
    ts, table = _proc_cache
    if time.monotonic() - ts < max_age:
        return table
    table = _read_ps("-e")
    on_terminal = [str(pid) for pid, p in table.items() if _ps_tty(p.tty)]
    if on_terminal:
        for pid, seen in _read_ps("-p", ",".join(on_terminal), columns=_PS_FORMAT + ",args=").items():
            p = table.get(pid)
            # A pid can be reused between the passes: argv goes only to the same process.
            if p and (p.ppid, p.tty, p.comm) == (seen.ppid, seen.tty, seen.comm):
                table[pid] = p._replace(args=seen.args)
    _proc_cache = (time.monotonic(), table)
    return table


# Process names treated as a "shell" when counting background shells per session.
_SHELL_COMMS = {"bash", "sh", "zsh", "dash", "fish", "ksh", "tcsh", "csh", "ash"}


def _children(table: dict[int, Proc]) -> dict[int, list[int]]:
    children: dict[int, list[int]] = {}
    for pid, p in table.items():
        children.setdefault(p.ppid, []).append(pid)
    return children


def _subtree(children: dict[int, list[int]], root: int) -> Iterator[int]:
    """`root` and every process under it, each once."""
    stack = [root]
    seen: set[int] = set()
    while stack:
        cur = stack.pop()
        if cur in seen:
            continue
        seen.add(cur)
        yield cur
        stack.extend(children.get(cur, []))


def shell_descendant_counts(pids: list[int]) -> dict[int, int]:
    """How many shells run under each pid — a session's background shells.
    All zero when `ps` fails."""
    table = proc_table()
    children = _children(table)
    return {pid: sum(1 for cur in _subtree(children, pid)
                     if cur != pid and table[cur].comm in _SHELL_COMMS)
            for pid in pids}


def uninterruptible_wrappers(claude_pid: int) -> list[int]:
    """Direct shell children of `claude_pid` whose subtree holds a D-state
    (uninterruptible-sleep) process.

    The one case Esc can't interrupt: `bash -c` waiting on a foreground child
    leaves SIGINT to that child, and a D-state child (an nvidia-smi stuck on a
    wedged GPU driver) is immune to every signal. Claude Code awaits the wrapper
    bash, so SIGKILLing *it* resolves the turn and the child reparents to init.

    Only shells with a D descendant: a long-running command Esc can interrupt is
    left alone, and so is a non-shell child such as the codex mcp-server. The
    table is read fresh, since what this returns gets SIGKILLed.
    """
    table = proc_table(max_age=0)
    children = _children(table)
    return [child for child in children.get(claude_pid, [])
            if table[child].comm in _SHELL_COMMS
            and any(table[cur].stat.startswith("D") for cur in _subtree(children, child))]


# How long a process may wait on a network mount without once getting the CPU
# before its card calls the mount hung. A slow request still answers in seconds.
# A hard NFS mount whose client is stuck in state recovery keeps every reader
# asleep for as long as that lasts (over an hour has been seen), and a FUSE
# request to an sshfs whose ssh is gone is never answered, SIGKILL or not, until
# the connection is aborted (kernels before 6.14 have no FUSE request timeout).
MOUNT_HUNG_AFTER = 120

# Where a process sleeps while its request to a FUSE daemon is out. Not the
# daemon's own side (fuse_dev_do_read): an idle sshfs sleeps there by design.
_FUSE_WAITS = ("request_wait_answer", "fuse_wait")


def _mount_kind(wchan: str) -> Optional[str]:
    """"NFS" or "FUSE" when `wchan` is a wait on that kind of mount, else None."""
    if "nfs" in wchan or wchan.startswith("rpc"):
        return "NFS"
    if wchan.startswith(_FUSE_WAITS):
        return "FUSE"
    return None


def _mount_blocked_since(pid: int, boot: float) -> Optional[tuple[float, str]]:
    """(when `pid` last ran as a wall-clock time, the mount kind) if it is asleep
    on a network mount; None if it isn't, or /proc can't say. `boot` is the wall
    clock at boot: the scheduler stamps se.exec_start in ms since then."""
    try:
        kind = _mount_kind(Path(f"/proc/{pid}/wchan").read_text())
        if kind is None:
            return None
        m = re.search(r"^se\.exec_start\s*:\s*([\d.]+)",
                      Path(f"/proc/{pid}/sched").read_text(), re.M)
    except OSError:
        return None
    return (boot + float(m.group(1)) / 1000, kind) if m else None


def mount_hung(pids: list[int]) -> dict[int, list[tuple[float, str, str]]]:
    """For each pid whose subtree (itself included) holds processes that have
    waited on a network mount for MOUNT_HUNG_AFTER or longer: those processes as
    (since, args, kind), longest first. Pids with none are left out.

    Read further are the D-state processes and the card's own process in any
    state: a FUSE wait starts out interruptible (S), and it was the claude
    process's main thread that sat there. So a healthy host costs the walk and
    one wchan read per card."""
    table = proc_table()
    children = _children(table)
    try:
        now = time.time()
        boot = now - float(Path("/proc/uptime").read_text().split()[0])
    except OSError:
        return {}
    out = {}
    for pid in set(pids):
        stuck = []
        for cur in _subtree(children, pid):
            if cur in table and (cur == pid or table[cur].stat.startswith("D")):
                got = _mount_blocked_since(cur, boot)
                if got is not None and now - got[0] >= MOUNT_HUNG_AFTER:
                    stuck.append((got[0], table[cur].args or table[cur].comm, got[1]))
        if stuck:
            out[pid] = sorted(stuck)
    return out


@dataclass
class Window:
    pid: int
    session_id: str
    cwd: str
    project_name: str
    project_slug: str
    name: Optional[str]
    status: str           # busy | idle | waiting
    waiting_for: Optional[str]
    started_at: int       # ms
    updated_at: int       # ms
    version: str
    tty: Optional[str]
    transcript_path: Optional[str]
    alive: bool
    hidden: bool          # internal `.slock` agent sub-session, shown at page bottom
    platform: str = "claude"   # "claude" | "codex" | "hmz" — which CLI owns this window

    def to_dict(self) -> dict:
        d = asdict(self)
        d["idle_seconds"] = max(0, int(time.time() - self.updated_at / 1000))
        return d


def transcript_file(slug: str, session_id: str) -> Path:
    """Where Claude writes the session's transcript; not there before its first line."""
    return PROJECTS_DIR / slug / f"{session_id}.jsonl"


def _filed_window(path: Path, include_dead: bool = False) -> Optional[Window]:
    """The window a session file names; None for a file that can't be read, a
    session the filter hides, or a dead one unless `include_dead`."""
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or "pid" not in data:
        return None

    cwd = data.get("cwd", "")
    if not _cwd_visible(cwd):
        return None

    pid = int(data["pid"])
    alive = _pid_alive(pid)
    if not alive and not include_dead:
        return None

    session_id = data.get("sessionId", "")
    slug = _cwd_to_project_slug(cwd)
    transcript = transcript_file(slug, session_id)

    # The process's own start, the value list_claude_proc_windows gives the card
    # before this file exists, so it doesn't jump slots when the file appears.
    # The recorded `startedAt` is the ORIGINAL session's on `--resume`; it only
    # stands in for a dead window, which has no /proc. Besides the sort,
    # started_at bounds which /clears the card's background work is read across.
    started_at = (_proc_start_ms(pid) if alive else 0) or int(
        data.get("startedAt", 0))

    return Window(
        pid=pid,
        session_id=session_id,
        cwd=cwd,
        project_name=os.path.basename(cwd) or cwd,
        project_slug=slug,
        name=data.get("name"),
        status=data.get("status", "unknown"),
        waiting_for=data.get("waitingFor"),
        started_at=started_at,
        # `.slock` agent sub-sessions only write `startedAt` (no
        # `updatedAt` heartbeat); fall back so idle isn't computed
        # from the epoch (which renders as ~494593h ago).
        updated_at=int(data.get("updatedAt") or data.get("startedAt", 0)),
        version=str(data.get("version", "")),
        tty=None,
        transcript_path=str(transcript) if transcript.exists() else None,
        alive=alive,
        hidden=_is_hidden_cwd(cwd),
    )


def list_windows(include_dead: bool = False) -> list[Window]:
    table = proc_table()
    windows = []
    for path in SESSIONS_DIR.glob("*.json"):
        if path.name.startswith("session-"):
            continue
        w = _filed_window(path, include_dead)
        if w is not None:
            w.tty = _ps_tty(table[w.pid].tty) if w.alive and w.pid in table else None
            windows.append(w)
    windows.sort(key=lambda w: (-w.updated_at, w.pid))
    return windows


# Claude CLI subcommands / flags that are headless (no interactive TUI) and so
# must never earn a card: `claude mcp …`, `claude -p/--print …` (scripted runs).
_CLAUDE_BG_SUBCOMMANDS = {"mcp", "config", "doctor", "update", "install", "migrate-installer"}
# The options whose value is the session id a resumed Claude is on.
_CLAUDE_RESUME_FLAGS = frozenset({"--resume", "-r", "--continue", "-c"})


def _exe_index(tokens: list[str], name: str) -> int:
    """Index of the `name` executable token (`claude`, `codex`), or -1. Covers
    both a bare `name …` and a node launcher (`node …/bin/name …`): the
    executable is among the first two tokens."""
    for i, t in enumerate(tokens[:2]):
        if os.path.basename(t) == name:
            return i
    return -1


def _cli_words(args: str | list[str], exe: str,
               takes_value: frozenset[str]) -> Optional[tuple[str, list[tuple[str, str]]]]:
    """How `exe` was run, read off a `ps` args string or the real argv (see
    _proc_argv): (first word, options), or None when the command isn't `exe`.

    The first word is the first argument that is neither an option nor the
    value of one in `takes_value` — the subcommand, when it names one; "" when
    there is none. Only that word can name a subcommand: past it is the opening
    prompt, and `claude "fix the mcp config"` is a TUI like any other. Each
    option comes with the value it took, "" for a flag. A value is the next
    argument, unless that is an option itself (`--resume` alone opens a
    picker); `--opt=value` and `-oVALUE` are one argument, so they read as a
    flag."""
    toks = args.split() if isinstance(args, str) else list(args)
    i = _exe_index(toks, exe)
    if i < 0:
        return None
    rest = toks[i + 1:]
    first: Optional[str] = None
    opts: list[tuple[str, str]] = []
    j = 0
    while j < len(rest):
        t = rest[j]
        j += 1
        if t in takes_value and j < len(rest) and not rest[j].startswith("-"):
            opts.append((t, rest[j]))
            j += 1
        elif t.startswith("-"):
            opts.append((t, ""))
        elif first is None:
            first = t
    return first or "", opts


def _parse_claude_proc(args: str | list[str]) -> Optional[str]:
    """The session id an interactive Claude TUI was resumed on, "" when its
    command line — a `ps` args string, or the real argv (see _proc_argv) — names
    none; None for a command that isn't a Claude TUI."""
    cli = _cli_words(args, "claude", _CLAUDE_RESUME_FLAGS)
    if cli is None:
        return None
    first, opts = cli
    if any(o in ("-p", "--print") for o, _ in opts):
        return None  # headless scripted run, not a TUI
    if first in _CLAUDE_BG_SUBCOMMANDS:
        return None  # `claude mcp`, `claude config`, … → headless
    return next((v for o, v in reversed(opts) if o in _CLAUDE_RESUME_FLAGS and v), "")


def _proc_argv(pid: int, args: str) -> str | list[str]:
    """`pid`'s real argv from /proc, or `args` back when it can't be had.

    `ps -o args` joins argv with spaces, so an opening prompt reads as loose
    words — and one of them can be `-p`, which made `claude "explain what -p
    does"` look like a scripted run. /proc keeps the arguments apart. It is only
    trusted while it still joins to exactly what ps printed: by now the pid may
    have exited and been reused, and a process may have rewritten its own argv.
    """
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return args
    argv = raw.decode("utf-8", "replace").split("\0")
    if argv and argv[-1] == "":
        argv.pop()
    return argv if " ".join(argv) == args else args


def _parse_ps_claude(pid: int, args: str) -> Optional[str]:
    """_parse_claude_proc for one `ps` row, on the real argv when it's a claude."""
    if _exe_index(args.split(), "claude") < 0:
        return None  # not claude: no /proc read for every process on the host
    return _parse_claude_proc(_proc_argv(pid, args))


def _discover_proc_transcript(slug: str, start_ms: int, claimed_sids: set[str]) -> Optional[Path]:
    """The transcript a Claude process started at `start_ms` is writing, judged
    by time alone: the newest in its cwd's project dir written since then that no
    other window claims. None until it completes a first turn.
    """
    newest = None  # (mtime_ms, path)
    for f in (PROJECTS_DIR / slug).glob("*.jsonl"):
        if f.stem in claimed_sids:
            continue
        try:
            mtime_ms = f.stat().st_mtime * 1000
        except OSError:
            continue
        # A 2-min grace absorbs /proc start-time vs first-write skew; anything
        # older than that belongs to an earlier session in the same cwd.
        if mtime_ms >= start_ms - 120_000 and (newest is None or mtime_ms > newest[0]):
            newest = (mtime_ms, f)
    return newest[1] if newest else None


def _newer(a: Path, b: Path) -> bool:
    """Whether `a` was written after `b`, or `b` can't be read."""
    try:
        return a.stat().st_mtime > b.stat().st_mtime
    except OSError:
        return True


def list_claude_proc_windows(
    known_pids: set[int], known_ttys: set[str], known_sids: set[str] = frozenset()
) -> list[Window]:
    """Running interactive `claude` processes with no `~/.claude/sessions/<pid>.json`
    yet: a fresh spawn, or a `claude --resume <id>` parked on Claude's "resume
    from summary?" picker, which register one only once the session starts.
    The `known_*` are the file-based windows', which these never repeat.
    Linux-only (reads /proc); [] elsewhere.
    """
    if not Path("/proc").is_dir():
        return []
    # (pid, tty, resumed session id) of every `claude` TUI, in ps order.
    procs = [(pid, _ps_tty(p.tty), resumed) for pid, p in proc_table().items()
             if (resumed := _parse_ps_claude(pid, p.args)) is not None]

    windows: list[Window] = []
    seen_ttys = set(known_ttys)
    # A transcript another window owns is off-limits to a fresh spawn. That
    # includes every resumed id up front: a resume refreshes its file's mtime,
    # and a fresh spawn earlier in ps order would adopt it.
    claimed_sids = {*known_sids, *(resumed for _, _, resumed in procs)}
    for pid, tty, session_id in procs:
        # No terminal: a daemon, not a window. One card per terminal.
        if not tty or tty in seen_ttys or pid in known_pids or not _pid_alive(pid):
            continue
        cwd = _proc_cwd(pid)
        if not _cwd_visible(cwd):
            continue
        seen_ttys.add(tty)

        slug = _cwd_to_project_slug(cwd)
        start = _proc_start_ms(pid) or int(time.time() * 1000)

        # `claude --resume <id>` may go on in a new session id, freezing the
        # file of the one it was given: a transcript written since the process
        # started and newer than that file is the live one. A fresh spawn names
        # no file at all.
        transcript = transcript_file(slug, session_id) if session_id else None
        found = _discover_proc_transcript(slug, start, claimed_sids)
        if found and (transcript is None or _newer(found, transcript)):
            session_id, transcript = found.stem, found
        claimed_sids.add(session_id)
        try:
            updated = int(transcript.stat().st_mtime * 1000) if transcript else start
        except OSError:
            updated = start

        windows.append(Window(
            pid=pid,
            session_id=session_id or f"claude-{pid}",
            cwd=cwd,
            project_name=os.path.basename(cwd) or cwd or f"claude-{pid}",
            project_slug=slug,
            name=None,
            # The snapshot checks this against the pane (app._claude_card): it stays
            # waiting on a real menu, the resume picker say, and turns busy otherwise.
            status="waiting",
            waiting_for="dialog open",
            started_at=start,
            updated_at=updated,
            version="",
            tty=tty,
            transcript_path=str(transcript) if transcript and transcript.exists() else None,
            alive=True,
            hidden=_is_hidden_cwd(cwd),
        ))
    return windows


def _unfiled_claude_windows(filed: list[Window]) -> list[Window]:
    """The live `claude` processes `filed` (list_windows) doesn't already hold.
    A process with a session file is that file's session alone: rediscovered
    from /proc it would guess its id from the newest transcript in its cwd,
    which can be another session's — a just-closed one, which a resume then
    "focuses" on this unrelated pane instead of relaunching."""
    live = [w for w in filed if w.alive]
    return list_claude_proc_windows({w.pid for w in live},
                                    {w.tty for w in live if w.tty},
                                    {w.session_id for w in live if w.session_id})


def _all_windows() -> Iterator[Window]:
    """Every window the board can resolve, cheapest source first and lazily, so
    a lookup that hits early never pays for the process discovery after it."""
    filed = list_windows(include_dead=True)
    yield from filed
    yield from _unfiled_claude_windows(filed)
    # Late import: both import this module.
    from . import codex, hmz
    for discover in (codex.list_codex_windows, hmz.list_hmz_windows):
        try:
            yield from discover()
        except Exception:
            pass


def find_window(pid: int) -> Optional[Window]:
    # A card already names its pid. Resolve its native record directly rather
    # than scanning every process's argv (one unrelated job can stall ps).
    path = SESSIONS_DIR / f"{pid}.json"
    if path.exists():
        w = _filed_window(path)
        if w is None or w.pid != pid:
            return None
        try:
            raw = subprocess.check_output(
                ["ps", "-p", str(pid), "-o", "tty="],
                stderr=subprocess.DEVNULL, timeout=5,
            ).decode().strip()
        except (OSError, subprocess.SubprocessError):
            raw = ""
        w.tty = _ps_tty(raw)
        return w
    return next((w for w in _all_windows() if w.pid == pid), None)


def find_window_by_session(session_id: str) -> Optional[Window]:
    """Resolve a window by its Claude/Codex/hmz session id, or a unique prefix.

    This is the reverse lookup of `find_window`: humans and external tools
    (skills, monitors, scripts) usually hold a session id — e.g. from a
    transcript filename — not a pid. Prefixes must be >= 8 chars to avoid
    accidental matches; an ambiguous prefix resolves to nothing rather than
    to the wrong session.
    """
    sid = (session_id or "").strip().lower()
    if not sid:
        return None

    prefix_matches: list[Window] = []
    for w in _all_windows():
        wid = (w.session_id or "").lower()
        if wid == sid:
            return w
        if len(sid) >= 8 and wid.startswith(sid):
            prefix_matches.append(w)
    if len(prefix_matches) == 1:
        return prefix_matches[0]
    return None


def snapshot() -> dict:
    """Top-level state for the dashboard. The header `counts` are the app
    layer's (app._finalize_snapshot): they go by triage, which it attaches."""
    wins = list_windows()
    wins.extend(_unfiled_claude_windows(wins))
    return {
        "windows": [w.to_dict() for w in wins],
        "ts": int(time.time() * 1000),
    }
