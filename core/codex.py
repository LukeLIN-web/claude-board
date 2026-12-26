"""Parse ~/.codex/sessions/ into HistorySession-compatible objects + timeline.

Also discovers *live* Codex TUI sessions from running processes so they can be
rendered as dashboard cards alongside Claude Code windows. Codex doesn't write a
pid-keyed session file the way Claude does, but a running interactive session
holds its rollout or thread writer lock open — so we map process -> session
via /proc/<pid>/fd (Linux only; degrades to nothing else).
"""
from __future__ import annotations

import functools
import json
import os
import re
import sqlite3
import time
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator, Optional

from . import patrol, sentlog, transcripts
from .textcap import GOAL_CHARS, MESSAGE_CHARS, TOOL_ARG_CHARS, TOOL_RESULT_CHARS, cap_text
from .sessions import (
    HOME_BASE,
    Proc,
    Window,
    _cli_words,
    _cwd_to_project_slug,
    _cwd_visible,
    _exe_index,
    _pid_alive,
    _proc_argv,
    _proc_cwd,
    _proc_start_ms,
    _ps_tty,
    proc_table,
    transcript_visible,
)

CODEX_HOME = HOME_BASE / ".codex"
CODEX_SESSIONS_DIR = CODEX_HOME / "sessions"
SESSION_INDEX = CODEX_HOME / "session_index.jsonl"


@transcripts.memo_by_file
def model_options(path: Path) -> list[dict]:
    """Use this host's Codex catalog so versioned models stay up to date."""
    try:
        models = json.loads(path.read_text()).get("models", [])
        return [{"value": "model:" + m["slug"], "label": m.get("display_name") or m["slug"]}
                for m in models if m.get("visibility") == "list" and m.get("slug")]
    except (OSError, ValueError, AttributeError, TypeError):
        return []

# Installed skills can be built-ins, user skills, or cached plugin skills.
_SKILL_PATH_RE = re.compile(
    r'/\.(?:claude|codex|agents)/(?:skills/|plugins/[^\s\'"`]+/skills/)'
    r'(?:\.system/)?([A-Za-z0-9_-]+)(?:/|\b)')
# Skills can also be read straight from a repository checkout. Require its
# manifest here so an unrelated skills/<name>/data file is not counted.
_REPO_SKILL_PATH_RE = re.compile(
    r'(?<![\w.-])skills/([A-Za-z0-9_-]+)/SKILL\.md(?![\w./-])')
_MEMORY_PATH_RE = re.compile(
    r'(?:/memory/|/\.codex/memories/(?:[A-Za-z0-9_.-]+/)*)([A-Za-z0-9_.-]+)\.md')

# Codex reuses the role=user message shape for synthetic, non-prompt turns it
# injects itself — each wrapped in a lowercase XML-ish tag (<environment_context>,
# <turn_aborted>, <subagent_notification>, <skill>, <codex_internal_context
# source="goal">, …). These are not the user's prompt and must be skipped when
# surfacing "what the user said"; the tag can carry attributes.
_SYNTHETIC_USER_RE = re.compile(r'^<[a-z_]+[\s>]')


def _typed_user_parts(payload: dict) -> list[str]:
    """The typed parts of a role=user message — [] when the message is injected.

    Codex opens a session with one role=user message whose parts are the
    project's AGENTS.md and `<environment_context>`. Only the second part is
    tag-wrapped, so checking parts independently lets the AGENTS.md half through
    as if a person had typed it. A message with any injected part is injected.
    """
    parts: list[str] = []
    for c in (payload.get("content") or []):
        if not isinstance(c, dict) or c.get("type") != "input_text":
            continue
        txt = (c.get("text") or "").strip()
        if not txt:
            continue
        if _SYNTHETIC_USER_RE.match(txt):
            return []
        parts.append(txt)
    return parts


def _event_user_text(payload: dict) -> str:
    """The prompt an `event_msg` payload carries, "" when it carries none.

    A `user_message` event holds it as `message`. Newer Codex builds (seen from
    CLI 0.147) write each turn as thread items instead — `item_completed` events
    carrying an `item` of type UserMessage / AgentMessage / CommandExecution / …
    — and never emit `user_message`. Either is what the person typed, free of the
    injections mixed into the role=user records.
    """
    item = payload.get("item") or {}
    if payload.get("type") == "user_message":
        return (payload.get("message") or "").strip()
    if payload.get("type") == "item_completed" and item.get("type") == "UserMessage":
        parts = [(c.get("text") or "").strip()
                 for c in (item.get("content") or []) if isinstance(c, dict)]
        return "\n".join(p for p in parts if p)
    return ""


def _output_texts(d: dict) -> Iterator[str]:
    """What the model says in rollout row `d`: its message's output_text parts."""
    payload = d.get("payload") or {}
    if d.get("type") != "response_item" or payload.get("type") != "message":
        return
    for c in payload.get("content") or []:
        if isinstance(c, dict) and c.get("type") == "output_text":
            yield c.get("text") or ""


def _tool_output_text(output) -> str:
    """A tool result's text, whether Codex wrote it as a string or as parts."""
    if isinstance(output, list):
        return "\n".join((c.get("text") or "")
                         for c in output if isinstance(c, dict)).strip()
    return str(output or "")


# Codex's `/clear` wipes the TUI screen and conversation context, but it does
# NOT erase the rollout JSONL the card is rendered from — so the card would keep
# showing the pre-clear prompt/response. We record when each session (keyed by
# the stable card pid) was cleared and hide rollout events older than that, so
# the card blanks immediately and refills once a new prompt is sent. In-memory:
# a server restart forgets it, which at worst re-shows old preview text briefly.
_cleared_at_ms: dict[int, int] = {}


def mark_cleared(pid: int) -> None:
    """Record that the card for `pid` was cleared now; older rollout events hide."""
    _cleared_at_ms[pid] = int(time.time() * 1000)


def cleared_at_ms(pid: int) -> int:
    """Epoch-ms the card for `pid` was last cleared, or 0 if never."""
    return _cleared_at_ms.get(pid, 0)


def _before_clear(ts: str, since_ms: int) -> bool:
    """True if rollout-event timestamp `ts` predates the clear cutoff `since_ms`.

    Unparseable timestamps (returns 0) are never hidden — better to show a stray
    line than to blank a card we can't reason about.
    """
    if since_ms <= 0:
        return False
    t = transcripts._parse_ts(ts) * 1000
    return 0 < t < since_ms


def _records(path: Path, tail: int = 0, since_ms: int = 0) -> Iterator[dict]:
    """A rollout's rows — only its last `tail` when set — from the clear cutoff
    `since_ms` on (see mark_cleared); one that isn't a JSON object is skipped."""
    rows = transcripts._tail_lines(path, tail) if tail else transcripts._iter_lines(path)
    return (d for d in rows if isinstance(d, dict)
            and not _before_clear(d.get("timestamp", ""), since_ms))


def _parse_session_meta(path: Path) -> Optional[dict]:
    try:
        with path.open() as f:
            first_line = f.readline()
            d = json.loads(first_line)
            if d.get("type") != "session_meta":
                return None
            return d.get("payload") or {}
    except Exception:
        return None


# Asked for on every 2s tick per live card; after a Clear it reads every row from
# before the clear, until a new prompt is typed.
@transcripts.memo_by_file
def _extract_first_user_input(path: Path, since_ms: int = 0) -> str:
    """Return the user's first real prompt; fall back to the first assistant reply.

    Codex logs a submitted prompt three ways: a clean `event_msg`/`user_message`
    (the text typed into the TUI), the newer `event_msg`/`item_completed` with a
    UserMessage item, and a `response_item` message with role=user carrying
    `input_text`. The role=user shape is *also* used for synthetic injections
    (`<environment_context>`, the AGENTS.md preamble, …), so those are skipped.
    If no user text is found at all, the first assistant `output_text` is used.
    """
    fallback = ""
    try:
        for d in _records(path, since_ms=since_ms):
            payload = d.get("payload") or {}
            typed = ""
            if d.get("type") == "event_msg":
                typed = _event_user_text(payload)
            elif (d.get("type"), payload.get("type"), payload.get("role")) == (
                    "response_item", "message", "user"):
                typed = "\n".join(_typed_user_parts(payload))
            if typed:
                return typed[:300]
            fallback = fallback or next(filter(None, map(str.strip, _output_texts(d))), "")[:300]
    except Exception:
        pass
    return fallback


# A live card asks for its activity every 2s tick.
@transcripts.memo_by_file
def extract_codex_session_activity(path: Path | str, since_ms: int = 0) -> dict:
    """Scan shell commands, code-mode exec calls, and patches for file activity.
    Live views pass their clear cutoff; history keeps all activity. Model and
    effort describe the session even before its first post-clear turn. Read
    again only when the rollout or cutoff changes; callers must not mutate it.
    """
    tally = transcripts.ActivityTally()
    model = ""
    effort = ""

    try:
        for d in _records(Path(path)):
            t = d.get("type", "")
            payload = d.get("payload") or {}

            if t == "turn_context":
                model = payload.get("model") or model
                effort = payload.get("effort") or effort

            if t != "response_item" or _before_clear(d.get("timestamp", ""), since_ms):
                continue
            item_type = payload.get("type")
            name = payload.get("name", "").rsplit(".", 1)[-1]
            patch = name == "apply_patch"
            if item_type == "custom_tool_call" and name in ("exec", "apply_patch"):
                # Code mode wraps tools.exec_command / tools.apply_patch in raw
                # JS, not JSON arguments. Inspect only calls, never injected
                # skill catalogs or paths merely mentioned in user messages.
                cmd = str(payload.get("input") or "")
                workdir = ""
                patch = patch or "tools.apply_patch(" in cmd
                if patch:
                    # A patch's body may mention other skills/memories in code;
                    # only its file headers say which files were changed. A
                    # tools.exec_command example inside that body isn't a call.
                    # Mixed shell/patch batches conservatively count headers
                    # only, since this scanner does not parse JavaScript.
                    cmd = "\n".join(re.findall(
                        r'\*\*\* (?:Add|Update|Delete) File: ([^\r\n\\]+)', cmd))
            elif item_type == "function_call" and name == "exec_command":
                args_str = payload.get("arguments", "")
                try:
                    args = json.loads(args_str) if isinstance(args_str, str) else args_str
                except (TypeError, ValueError):
                    continue
                if not isinstance(args, dict):
                    continue
                cmd = str(args.get("cmd", "") or args.get("command", ""))
                workdir = str(args.get("workdir", ""))
            else:
                continue
            # Codex sets workdir to skill dir, then runs cmd inside it.
            # Need to scan both for skill references.
            haystack = cmd + " " + workdir

            # Skill path mentions (in cmd OR workdir)
            skill_matches = dict.fromkeys(_SKILL_PATH_RE.findall(haystack)
                                          + _REPO_SKILL_PATH_RE.findall(haystack)).keys()
            if skill_matches:
                write_kw = patch or any(k in cmd for k in ("write_file", " > ", " >> ", "tee ", "echo ", "cat <<", "cp ", "mv ", "mkdir", "apply_patch("))
                tally.bash_refs.update(skill_matches)
                (tally.skill_writes if write_kw else tally.skill_reads).update(skill_matches)

            # Memory path mentions. A command can't say edit from write, so an
            # edit counts as a write.
            write_kw = patch or any(k in cmd for k in (" > ", " >> ", "tee ", "echo ", "cat <<", "apply_patch("))
            for mem_name in dict.fromkeys(
                    m.group(1) for m in _MEMORY_PATH_RE.finditer(haystack)
                    if m.group(1) != "MEMORY" or m.group(0).startswith("/.codex/memories/")):
                tally.memory(mem_name, "write" if write_kw else "read")
    except Exception:
        pass

    return {**tally.result(tally.skill_reads | tally.skill_writes),
            "model": model, "effort": effort}


def list_codex_sessions() -> list[dict]:
    """Every rollout under ~/.codex/sessions as history.HistorySession fields,
    newest first; the dicts are shared, so callers must not change them."""
    if not CODEX_SESSIONS_DIR.exists():
        return []
    sessions = [s for f in CODEX_SESSIONS_DIR.rglob("*.jsonl") if (s := _codex_session(f))]
    sessions.sort(key=lambda s: s["transcript_mtime"], reverse=True)
    return sessions


# The history index lists every rollout every 30 s — ~1k of them, ~900 MB — so
# this keeps room for them all.
@functools.partial(transcripts.memo_by_file, size=10_000)
def _codex_session(f: Path) -> Optional[dict]:
    """The rollout `f` as history.HistorySession fields; None when its first line
    isn't session_meta."""
    try:
        st = f.stat()
    except OSError:
        return None
    meta = _parse_session_meta(f)
    if not meta:
        return None
    cwd = meta.get("cwd", "")
    activity = extract_codex_session_activity(f)
    return {
        "session_id": meta.get("id", f.stem),
        "project": cwd,
        "project_name": cwd.rsplit("/", 1)[-1] if cwd else f.stem,
        "first_input": _extract_first_user_input(f),
        "first_ts": meta.get("timestamp", ""),
        "last_ts": meta.get("timestamp", ""),
        "transcript_path": str(f),
        "transcript_size": st.st_size,
        "transcript_mtime": int(st.st_mtime * 1000),
        "is_alive": False,
        "platform": "codex",
        "model": activity["model"],
        "skills_used": activity["skills_used"],
        "memory_ops": activity["memory_ops"],
        "skill_breakdown": activity["skill_breakdown"],
        "memory_breakdown": activity["memory_breakdown"],
    }


def find_rollout(session_id: str) -> Optional[Path]:
    """The rollout an archived session's id names, or None.

    The id is one of two things: a search hit's is the rollout's file stem, and
    a history row's the id its session_meta records (see _codex_session). Both
    are matched whole — a substring match handed any short id, "2026" say, an
    arbitrary rollout. The file is named `rollout-<time>-<id>.jsonl`, and a
    thread kept as paginated history (`history_mode: paginated` in its meta)
    goes on in further pages `rollout-<time>-<id>_<page>.jsonl`, each opening
    with that same session_meta: the newest of them is where it stands now.
    """
    if not session_id or not CODEX_SESSIONS_DIR.exists():
        return None
    best: Optional[Path] = None
    best_mtime = -1.0
    for f in CODEX_SESSIONS_DIR.rglob("*.jsonl"):
        if f.stem == session_id:
            return f
        # The name says which files could be its pages; the meta settles it.
        if not (f.stem.endswith("-" + session_id) or f"-{session_id}_" in f.stem):
            continue
        if (_parse_session_meta(f) or {}).get("id") != session_id:
            continue
        try:
            mtime = f.stat().st_mtime
        except OSError:
            continue
        if mtime > best_mtime:
            best, best_mtime = f, mtime
    return best


# An open card's timeline is asked for every 2.5 s, and without `tail` this reads
# the whole rollout.
@transcripts.memo_by_file
def codex_timeline(path: str | Path, limit: int = 60, since_ms: int = 0,
                   tail: int = 0) -> list[dict]:
    """A rollout's events, as transcripts.timeline gives a Claude session's.

    `since_ms` (set after a card's Clear) drops events older than the clear, so
    the timeline reflects the cleared session rather than the untouched rollout.
    `tail`, when set, reads only the rollout's last that many lines.
    """
    events: list[dict] = []
    try:
        for d in _records(Path(path), tail, since_ms):
            t = d.get("type")
            ts = d.get("timestamp", "")
            payload = d.get("payload") or {}

            if t == "event_msg":
                # The user's typed prompt is logged as a `user_message`
                # event with the text in `message` — or, on newer Codex, as
                # an `item_completed` event carrying a UserMessage item.
                # (role=user response_item turns mix in synthetic injections,
                # so they are never the source of a user row.)
                text = _event_user_text(payload)
                if text:
                    text = cap_text(text, MESSAGE_CHARS)
                    # A rollout speaks one of the two shapes, never both. If
                    # a future build emits both, the copies land back to back
                    # (only the ignored role=user record sits between them) —
                    # so drop a prompt that repeats the row just written.
                    prev = events[-1] if events else None
                    if not (prev and prev["kind"] == "user_text"
                            and prev["text"] == text):
                        events.append(transcripts.event(ts, "user_text", text, role="user"))

            elif t == "response_item":
                item_type = payload.get("type", "")
                if item_type in ("function_call", "custom_tool_call"):
                    # A custom tool call is a freeform one — newer Codex runs
                    # every shell command through `exec`, whose call body is
                    # a JS snippet in `input` rather than JSON `arguments`.
                    args = payload.get("arguments")
                    if item_type == "custom_tool_call":
                        args = payload.get("input")
                    events.append(transcripts.event(
                        ts, "tool_use", role="assistant", tool=payload.get("name", "function"),
                        extra={"arguments": cap_text(args, TOOL_ARG_CHARS)}))
                elif item_type in ("function_call_output", "custom_tool_call_output"):
                    events.append(transcripts.event(
                        ts, "tool_result",
                        cap_text(_tool_output_text(payload.get("output")), TOOL_RESULT_CHARS),
                        role="user"))
                for said in _output_texts(d):
                    events.append(transcripts.event(
                        ts, "assistant_text", cap_text(said, MESSAGE_CHARS), role="assistant"))
    except Exception:
        pass
    return events[-limit:]


def session_goal(session_id: str) -> dict | None:
    """Read this thread's native goal, which can change independently of its rollout."""
    if not session_id:
        return None
    try:
        db_uri = (CODEX_HOME / "goals_1.sqlite").resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(db_uri, uri=True, timeout=0.1)) as conn:
            row = conn.execute(
                "SELECT objective, updated_at_ms FROM thread_goals WHERE thread_id = ?",
                (session_id,),
            ).fetchone()
        if not row or not isinstance(row[0], str) or not row[0].strip():
            return None
        ts = datetime.fromtimestamp(row[1] / 1000, timezone.utc).isoformat()
        return {"text": cap_text(row[0], GOAL_CHARS), "ts": ts, "source": "codex"}
    except (sqlite3.Error, OSError, ValueError, TypeError, OverflowError):
        return None


class _ContextUsed:
    """The rollout's latest request: `used`, its input tokens (cached ones are part
    of them), and `window`, the context window Codex reported with it — None
    before the first request."""

    def __init__(self) -> None:
        self.context: Optional[dict] = None

    def step(self, d: dict) -> None:
        p = d.get("payload") or {}
        if d.get("type") != "event_msg" or p.get("type") != "token_count":
            return
        info = p.get("info") or {}
        last = info.get("last_token_usage")
        if last:
            self.context = {"used": int(last.get("input_tokens") or 0),
                            "window": info.get("model_context_window")}

    def result(self) -> Optional[dict]:
        return self.context


context_used = transcripts.fold_by_file(_ContextUsed)


class _TurnOpen:
    """Whether a turn is running. Codex opens every turn with event_msg
    task_started and closes it with task_complete, or turn_aborted when it is
    interrupted; the model thinking between two tool calls, or after a progress
    message, writes nothing for a while and is still mid-turn."""

    def __init__(self) -> None:
        self.open = False

    def step(self, d: dict) -> None:
        if d.get("type") != "event_msg":
            return
        kind = (d.get("payload") or {}).get("type")
        if kind == "task_started":
            self.open = True
        elif kind in ("task_complete", "turn_aborted"):
            self.open = False

    def result(self) -> bool:
        return self.open


turn_open = transcripts.fold_by_file(_TurnOpen)


class _ThreadNames:
    """Each thread's name, the card's name as a Claude session's is. A `/rename`,
    or Codex titling the thread itself, appends a row to the session index; the
    last row for an id is its name."""

    def __init__(self) -> None:
        self.names: dict[str, str] = {}

    def step(self, d: dict) -> None:
        if d.get("id") and d.get("thread_name"):
            self.names[d["id"]] = d["thread_name"]

    def result(self) -> dict[str, str]:
        return dict(self.names)


thread_names = transcripts.fold_by_file(_ThreadNames)


def live_timeline(w: Window, limit: int) -> dict:
    """A live Codex card's events, skills and memory since its last clear."""
    goal, loop = session_goal(w.session_id), sentlog.loop(w)
    if not w.transcript_path:
        return {"events": [], "goal": goal, "loop": loop}
    since = cleared_at_ms(w.pid)
    activity = extract_codex_session_activity(w.transcript_path, since_ms=since)
    return {
        "events": codex_timeline(w.transcript_path, limit=limit, since_ms=since),
        "skills_used": activity["skills_used"],
        "memory_ops": activity["memory_ops"],
        "goal": goal,
        "loop": loop,
        "context": context_used(w.transcript_path),
    }


# ---------- live session discovery (running codex TUIs as dashboard cards) ----------

# How much of a live card's rollout is read each tick, for the helpers below.
_CARD_TAIL = 120


def _last_assistant_text(events: list[dict]) -> str:
    """Most recent assistant output_text in a rollout's tail `events`, used as
    the card's current-task hint."""
    for d in reversed(events):
        for said in map(str.strip, _output_texts(d)):
            if said:
                return said.split("\n")[0][:120]
    return ""


def _last_turn_error(events: list[dict]) -> Optional[str]:
    """Human-readable error of the LATEST completed turn in a rollout's tail
    `events`, or None.

    Codex records each turn's outcome as an event_msg/task_complete; a failed
    turn carries `error.message`, usually a JSON blob whose text lives at
    error.message inside it (e.g. a 400 for an unsupported model). Only the most
    recent task_complete counts — a later successful turn clears the card.
    """
    for d in reversed(events):
        payload = d.get("payload") or {}
        if d.get("type") != "event_msg" or payload.get("type") != "task_complete":
            continue
        err = payload.get("error")
        msg = str(err.get("message") or "").strip() if isinstance(err, dict) else ""
        try:
            inner = json.loads(msg)
            msg = str(inner["error"]["message"]) or msg
        except Exception:
            pass
        return msg[:300] or None
    return None


def _is_subagent_rollout(path: str) -> bool:
    """Whether this rollout belongs to a subagent thread rather than the user's.

    `spawn_agent` starts a child thread that writes its OWN rollout *from the
    same process*, so the parent's fd table holds both. Its session_meta names
    the parent (`parent_thread_id`) and records how it was started
    (`source: {"subagent": {"thread_spawn": …}}`); a top-level user thread has
    neither. Unreadable meta ⇒ False: a rollout we can't classify is treated as
    the user's.
    """
    meta = _parse_session_meta(Path(path))
    if not meta:
        return False
    if meta.get("parent_thread_id"):
        return True
    src = meta.get("source")
    return isinstance(src, dict) and "subagent" in src


def _rollout_fd(fd_dir: str) -> Optional[str]:
    """The rollout the process at `fd_dir` (a /proc/<pid>/fd) is on, or None: the
    newest user thread's among its open JSONL and thread-writer-lock fds.

    Codex can close the JSONL between writes while keeping its thread writer
    lock open. That lock names the exact thread, whose newest history page is
    resolved by find_rollout, just as in the archive. A lock file merely left
    on disk is not evidence of a live session.

    One process can hold several rollouts at once, in any listdir order: a TUI
    that continues after a finished turn opens a new one and keeps the old fd,
    so the newest by mtime is the live one; and a `spawn_agent` subagent writes
    its own rollout from this same process and is the newest while it runs, so a
    subagent's wins only when no user thread is among the fds.
    """
    best: Optional[str] = None
    best_rank = (False, -1.0)  # (a user's thread, mtime)
    for target in _fd_targets(fd_dir):
        if thread := _locked_thread(target):
            rollout = find_rollout(thread)
            if rollout is None:
                continue
            target = str(rollout)
        if "rollout-" in target and target.endswith(".jsonl") and str(CODEX_SESSIONS_DIR) in target:
            try:
                mtime = os.stat(target).st_mtime
            except OSError:
                mtime = 0.0
            rank = (not _is_subagent_rollout(target), mtime)
            if rank > best_rank:
                best, best_rank = target, rank
    return best


def _fd_targets(fd_dir: str) -> Iterator[str]:
    """The path each open fd in `fd_dir` (a /proc/<pid>/fd) points at."""
    try:
        names = os.listdir(fd_dir)
    except OSError:
        return
    for n in names:
        try:
            yield os.readlink(os.path.join(fd_dir, n))
        except OSError:
            continue


def _locked_thread(target: str) -> str:
    """The thread whose writer lock `target` is, or "". Codex takes the lock when
    it starts a thread, before the thread's first turn writes its rollout."""
    path = Path(target)
    if path.parent == CODEX_SESSIONS_DIR.parent / "thread-writer-locks" and path.suffix == ".lock":
        return path.stem
    return ""


def _unwritten_thread(fd_dir: str) -> str:
    """The newest thread the process at `fd_dir` holds the lock of, or "" — for
    a card with no rollout yet, the session its first prompt goes to. Thread ids
    are UUIDv7, so the newest is the greatest."""
    return max((t for target in _fd_targets(fd_dir) if (t := _locked_thread(target))),
               default="")


def _top_codex_ancestor(fd_pid: int, table: dict[int, Proc]) -> int:
    """Walk up from the fd-holding inner process to the launcher process.

    The launcher (e.g. `node … codex --yolo`) is the right pid to expose as the
    card: killing it tears down the whole session, and it shares the tty with
    the inner binary so tmux-backed controls still resolve.
    """
    tty = table[fd_pid].tty
    cur = fd_pid
    seen = {cur}
    while True:
        pp = table[cur].ppid
        info = table.get(pp)
        if not info or pp in seen:
            break
        if "codex" in info.args and info.tty == tty:
            cur = pp
            seen.add(cur)
        else:
            break
    return cur


# Codex subcommands that run headless/background, not an interactive TUI — these
# are spawned by editors or by Claude's codex MCP and shouldn't appear as cards.
_BG_SUBCOMMANDS = {"mcp-server", "app-server", "exec"}
# The options of `codex` itself that take a value, as `codex --help` lists them
# (codex-cli 0.160.0). The value has to be stepped over to reach the subcommand:
# the VS Code / Cursor extension runs `codex -c features.code_mode_host=true
# app-server`. (`-i` takes one or more files; a second one is taken for the first
# word, and names no subcommand.)
_CODEX_VALUE_OPTS = frozenset({
    "-c", "--config", "--enable", "--disable", "--remote", "--remote-auth-token-env",
    "-i", "--image", "-m", "--model", "--local-provider", "-p", "--profile",
    "-s", "--sandbox", "-C", "--cd", "--add-dir", "-a", "--ask-for-approval",
})


def _is_interactive_codex(args: str | list[str]) -> bool:
    """True for an interactive Codex TUI process (`codex`, `codex --yolo`,
    `codex resume …`, `codex "a prompt"`); False for non-codex procs and
    background subcommands. `args` is a `ps` args string or the real argv."""
    cli = _cli_words(args, "codex", _CODEX_VALUE_OPTS)
    return cli is not None and cli[0] not in _BG_SUBCOMMANDS


def list_codex_windows() -> list[Window]:
    """Discover running interactive Codex sessions as Window objects.

    Detection is process-first (grouped by controlling tty) rather than purely
    fd-based: a freshly launched `codex` doesn't open its rollout transcript
    until the first turn, so a card must appear from the live process alone and
    get its session_id/transcript filled in once the rollout exists.

    Linux-only (reads /proc); returns [] on any platform without it.
    """
    if not Path("/proc").is_dir():
        return []
    table = proc_table()
    names = thread_names(SESSION_INDEX)

    # Group interactive codex processes (launcher + inner binary) by their tty;
    # one foreground tty == one session.
    by_tty: dict[str, list[int]] = {}
    for pid, info in table.items():
        tty = _ps_tty(info.tty)
        if not tty:
            continue
        # On the real argv (see _proc_argv), read only for a codex: ps joins it
        # with spaces, which splits a `-c` value that has one and makes a
        # prompt that begins "exec …" read as the subcommand.
        if (_exe_index(info.args.split(), "codex") < 0
                or not _is_interactive_codex(_proc_argv(pid, info.args))):
            continue
        by_tty.setdefault(tty, []).append(pid)

    windows: list[Window] = []
    seen: set[int] = set()
    for tty, pids in by_tty.items():
        # The inner binary holds the rollout or its thread writer lock.
        rollout = None
        fd_pid = None
        for pid in pids:
            rp = _rollout_fd(f"/proc/{pid}/fd")
            if rp:
                rollout, fd_pid = rp, pid
                break
        anchor = fd_pid or min(pids)
        card_pid = _top_codex_ancestor(anchor, table)
        if card_pid in seen or not _pid_alive(card_pid):
            continue
        seen.add(card_pid)

        cwd = next(filter(None, map(_proc_cwd, (anchor, card_pid, *pids))), "")
        meta = (_parse_session_meta(Path(rollout)) or {}) if rollout else {}
        cwd = cwd or meta.get("cwd", "") or ""
        # The machine-local filter (CLAUDE_FLEET_CWD_INCLUDE/EXCLUDE), as every
        # other card has it — on both cwds a Codex card has: the one it shows,
        # and the one its rollout records, whose timeline the card serves. They
        # need not agree (`codex resume --all` picks up a session started in any
        # dir), and the archive judges that rollout on the cwd it records.
        if not _cwd_visible(cwd) or (rollout and not transcript_visible(rollout)):
            continue

        # The page sorts cards by started_at and never displays it. Not the
        # rollout meta's timestamp: `codex resume` reuses an old rollout, and a
        # session that flips between the rollout and the just-launched fallback
        # would see it jump by hours, reshuffling its card mid-turn.
        started_at = _proc_start_ms(card_pid)

        if rollout:
            rp = Path(rollout)
            try:
                updated_at = int(rp.stat().st_mtime * 1000)
            except OSError:
                updated_at = started_at
            status = "busy" if turn_open(rp) else "idle"
            session_id = meta.get("id", rp.stem)
            version = str(meta.get("cli_version", ""))
            transcript = str(rp)
        else:
            # No turn has run on its thread yet, so no rollout: show the card
            # anyway, under its thread's id, so what the board sends it now is
            # filed where the rollout will be (sentlog). Keyed by pid only until
            # Codex has made the thread.
            status = "idle"
            updated_at = started_at
            session_id = max((_unwritten_thread(f"/proc/{pid}/fd")
                              for pid in pids), default="") or f"codex-{card_pid}"
            version = ""
            transcript = None

        windows.append(Window(
            pid=card_pid,
            session_id=session_id,
            cwd=cwd,
            project_name=os.path.basename(cwd) or (cwd or session_id),
            project_slug=_cwd_to_project_slug(cwd),
            name=names.get(session_id),
            status=status,
            waiting_for=None,
            started_at=started_at,
            updated_at=updated_at,
            version=version,
            # The launcher shares the tty its group was found on (see
            # _top_codex_ancestor).
            tty=tty,
            transcript_path=transcript,
            alive=True,
            hidden=False,
            platform="codex",
        ))

    windows.sort(key=lambda w: (-w.updated_at, w.pid))
    return windows


def codex_window_dicts() -> list[dict]:
    """Live codex windows as fully-enriched dashboard dicts (skills/memory/
    triage/current_task), ready to merge into the snapshot alongside Claude
    windows. Shell-process counts are filled in by the caller (platform-agnostic).
    """
    out: list[dict] = []
    for w in list_codex_windows():
        d = w.to_dict()
        tp = Path(w.transcript_path) if w.transcript_path else None
        since = cleared_at_ms(w.pid)
        activity = extract_codex_session_activity(tp, since_ms=since) if tp else {}
        model, effort = activity.get("model", ""), activity.get("effort", "")
        tail = list(_records(tp, _CARD_TAIL, since)) if tp else []
        current_task = _last_assistant_text(tail)
        # What the card may be asking, and its read receipt: nothing to read while busy.
        events = (codex_timeline(tp, limit=2000, since_ms=since)
                  if tp and w.status != "busy" else [])
        d.update({
            "permission_msg": None,
            "first_input": (_extract_first_user_input(tp, since) if tp else "")[:100],
            "current_task": current_task or None,
            "last_error": _last_turn_error(tail),
            **patrol.classify_idle(w.status, d.get("idle_seconds", 0), current_task, events),
            "skills_used": activity.get("skills_used", []),
            "memory_ops": activity.get("memory_ops", []),
            "background_tasks": [],
            # Codex has no /loop: a dispatcher's timer is a script typing into it.
            "loop": sentlog.loop(w),
            "queued": [],
            # What the last turn ran on, per the rollout. The card prefers the
            # pane's status line (app._local_snapshot), which also knows about a
            # switch no turn has run on yet; this is the readout without a pane.
            "model": model,
            "effort": effort,
            "model_label": " ".join(filter(None, (model, effort))),
            "model_source": "transcript" if model else "",
            "model_options": model_options(CODEX_HOME / "models_cache.json"),
        })
        d["reply_cursor"] = transcripts.reply_cursor(sentlog.label(w.session_id, events))
        out.append(d)
    return out
