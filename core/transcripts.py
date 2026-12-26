"""Parse ~/.claude/projects/{slug}/{sessionId}.jsonl transcripts."""
from __future__ import annotations

import functools
import hashlib
import json
import os
import re
import threading
from collections import Counter, OrderedDict
from dataclasses import dataclass, field
from datetime import datetime
from itertools import islice
from pathlib import Path
from typing import Iterable, Iterator, Optional

from .textcap import (
    GOAL_CHARS,
    LOOP_CHARS,
    META_CHARS,
    MESSAGE_CHARS,
    TOOL_ARG_CHARS,
    TOOL_RESULT_CHARS,
    cap_text,
    edit_diff,
)

_CMD_NAME_RE = re.compile(r"<command-name>\s*(.*?)\s*</command-name>", re.DOTALL)
_CMD_ARGS_RE = re.compile(r"<command-args>\s*(.*?)\s*</command-args>", re.DOTALL)
# Claude appends this to a recap for the first while. The board has no /config.
_RECAP_HINT_RE = re.compile(r"\s*\(\s*disable recaps in /config\s*\)\s*$")


def _recap_text(d: dict) -> str:
    """An `away_summary` row's recap, minus the config hint."""
    return _RECAP_HINT_RE.sub("", d.get("content") or "").strip()


# Envelopes the CLI writes into a `user` turn that nobody typed, and that carry
# no `isMeta` — so the text is the only marker there is. `<task-notification>` is
# a background task reporting back; `<local-command-stdout>` is a slash command's
# own output echoed into the turn.
_INJECTED_ENVELOPES = ("<task-notification>", "<local-command-stdout>")
# A paste is logged wrapped in `<pasted_content id="c5b9">…</pasted_content id="c5b9">`.
# The id is a per-paste random tag the person never sees in the composer.
_PASTE_TAG_RE = re.compile(r'</?pasted_content\b[^>]*>\n?')
_TN_STATUS_RE = re.compile(r"<status>\s*(.*?)\s*</status>", re.DOTALL)
_TN_SUMMARY_RE = re.compile(r"<summary>\s*(.*?)\s*</summary>", re.DOTALL)
_TN_EVENT_RE = re.compile(r"<event>\s*(.*?)\s*</event>", re.DOTALL)


def is_injected_user_row(d: dict) -> bool:
    """True when a `user` row is the harness talking, not a person typing.

    Four row-level markers, because the CLI added them at different times and a
    fleet runs several versions at once:

      - `isMeta` — a skill's SKILL.md body, a local-command caveat.
      - `promptSource: "system"` — the harness speaking in the user's turn.
      - `origin.kind == "task-notification"` — a background task reporting back.
      - `isCompactSummary` — the summary a compact leaves in place of the
        conversation ("This session is being continued from a previous
        conversation…"), written as the next user turn.

    A prompt typed on an older CLI carries none of them, so the test has to
    stay negative: unmarked means typed. `is_injected_text` catches the rows
    that arrive with no marker at all.
    """
    if d.get("isMeta") or d.get("promptSource") == "system" or d.get("isCompactSummary"):
        return True
    origin = d.get("origin")
    return isinstance(origin, dict) and origin.get("kind") == "task-notification"


def _is_task_notification(text: str) -> bool:
    """True when a text is a background task reporting back."""
    return text.lstrip().startswith("<task-notification>")


def is_injected_text(text: str) -> bool:
    """True when a user row opens with an envelope no person types."""
    return text.lstrip().startswith(_INJECTED_ENVELOPES)


def _clean_task_notification(text: str) -> str:
    """A background-task notification as the one line of it worth reading.

    The harness wraps five XML fields, and the two that say anything — status and
    summary — are the last two: the task id, the tool-use id and the output path
    ahead of them are addressed to the model, and would use up an injected row's
    short cap.
    """
    if not _is_task_notification(text):
        return text
    status = _TN_STATUS_RE.search(text)
    summary = _TN_SUMMARY_RE.search(text)
    fired = _TN_EVENT_RE.search(text)
    if not status and not summary and not fired:
        return text
    head = f"后台任务 {status.group(1)}" if status else "后台任务"
    # A Monitor's summary is the standing description of what it watches, the
    # same on every firing; what changed is in `<event>`.
    body = " — ".join(m.group(1) for m in (summary, fired) if m and m.group(1))
    return f"{head}：{body}" if body else head


def _clean_command_text(text: str) -> str:
    """Render a slash-command envelope as a bare command label.

    Claude logs `/clear` as `<command-name>/clear</command-name>...`. The board
    shows the raw text, so strip the envelope down to `clear` (no leading slash),
    appending any command args. Non-command text is returned unchanged.
    """
    m = _CMD_NAME_RE.search(text)
    if not m:
        return text
    name = m.group(1).lstrip("/")
    args_m = _CMD_ARGS_RE.search(text)
    args = args_m.group(1).strip() if args_m else ""
    return f"{name} {args}".strip()


def _strip_paste_envelope(text: str) -> str:
    """The text of a paste without the `<pasted_content id=…>` tags around it.

    Both tags carry the same id. Each sits on a line of its own, so the line
    break after it goes with it — otherwise a paste in the middle of typed text
    keeps a blank line where each tag was.
    """
    if "<pasted_content" not in text:
        return text
    return _PASTE_TAG_RE.sub("", text).strip()


def clean_user_text(text: str) -> str:
    """A user row's envelope reduced to what it actually says."""
    return _strip_paste_envelope(_clean_task_notification(_clean_command_text(text)))


def event(ts: str, kind: str, text: str = "", *, role: str,
          tool: Optional[str] = None, extra: Optional[dict] = None) -> dict:
    """A timeline event as the page reads one, whichever CLI it came from. `kind`
    is user_text, assistant_text, tool_use, tool_result, …; `role` user,
    assistant or system; `text` is capped by the caller (textcap)."""
    return {"ts": ts, "kind": kind, "text": text, "tool": tool, "role": role,
            "extra": {} if extra is None else extra}


# A line starting with this marks a choice only the user can make. Patrol shows
# the question on the card as a completed turn, without a red bar or browser alert
# (user 2026-11-22); read receipts recognize the same request.
ASK_MARK = "【等 user 定】"


def asked_in(text: str) -> str:
    """The explicit question addressed to the user, or an empty string."""
    for line in (text or "").splitlines():
        line = line.strip().lstrip("*#>- ").strip()
        if line.startswith(ASK_MARK):
            return line[len(ASK_MARK):].strip(" ：:*") or "等 user 定"
    return ""


# The line a dispatcher's timer and its wake script type into its own card: `todo dispatch`,
# `todo dispatch（what got done）` or `todo lead`. It calls for a round and answers nothing.
_ROUND_RE = re.compile(r"todo (?:dispatch|lead)(?:（.*）)?", re.DOTALL)


def _is_automatic(ev: dict) -> bool:
    """True when a user-turn event starts a turn without a word from anyone: the
    harness (a /loop firing, a background task reporting back) or a dispatcher's round."""
    extra = ev.get("extra") or {}
    if extra.get("meta"):
        return extra.get("prompt_source") == "system"
    return bool(_ROUND_RE.fullmatch((ev.get("text") or "").strip()))


def open_question(events: list[dict]) -> Optional[dict]:
    """The latest reply that asks the user (ASK_MARK) if nothing has been typed since,
    else None. Automatic turns answer nothing, so the question outlives their replies."""
    for ev in reversed(events):
        text = (ev.get("text") or "").strip()
        if ev.get("kind") == "assistant_text" and asked_in(text):
            return ev
        if ev.get("kind") == "user_text" and text:
            extra = ev.get("extra") or {}
            if not (extra.get("pending") or extra.get("meta") or _is_automatic(ev)):
                return None
    return None


def _answer_to_user(events: list[dict]) -> Optional[dict]:
    """The latest reply if a person typed the prompt it answers, else None."""
    reply = None
    for ev in reversed(events):
        text = (ev.get("text") or "").strip()
        if ev.get("kind") == "assistant_text" and text and reply is None:
            reply = ev
        if ev.get("kind") == "user_text" and text:
            extra = ev.get("extra") or {}
            if _is_automatic(ev) and reply is not None:
                return None
            if extra.get("pending") or extra.get("meta") or _is_automatic(ev):
                continue
            return reply if extra.get("by", "") in ("", "web") else None
    return None


def reply_cursor(events: list[dict]) -> str:
    """Identity of the latest reply that answers or explicitly asks the user.

    Automatic turns and replies to other agents need no read receipt. Skill
    context is not a new prompt; system-triggered turns are. A new typed prompt
    retires the previous reply. Cards and timelines use the same rule.
    """
    reply = open_question(events) or _answer_to_user(events)
    if reply is None:
        return ""
    payload = json.dumps([reply.get("ts", ""), reply["text"].strip()], ensure_ascii=False)
    return hashlib.sha256(payload.encode()).hexdigest()


# Room for every live card plus the recent sessions the History index enriches
# (history._ENRICH_LIMIT). An LRU smaller than the set it cycles through evicts
# each entry just before its next use, and then it caches nothing.
_MEMO_SIZE = 256
_memo_lock = threading.Lock()


def memo_by_file(fn, size: int = _MEMO_SIZE):
    """Memoize `fn(path, *args)` on the file's (mtime_ns, size) — and on the
    other arguments, which must be hashable.

    The board runs its extractors over every live transcript on every 2 s
    refresh, mostly for sessions that haven't written a byte since. Only for
    functions whose answer depends on nothing but the file and those arguments;
    one that reads the file front to back is better off as a fold_by_file,
    which also keeps up with a file that is still growing.

    One entry per path and arguments (a new stamp replaces the old one), least
    recently used dropped past `size`. The result is shared by every caller
    that gets it, so treat it as read-only.
    """
    cache: OrderedDict[tuple, tuple[tuple[int, int], object]] = OrderedDict()

    @functools.wraps(fn)
    def wrapper(path, *args, **kwargs):
        key = (str(path), args, frozenset(kwargs.items()))
        try:
            st = os.stat(key[0])
        except OSError:
            return fn(path, *args, **kwargs)
        stamp = (st.st_mtime_ns, st.st_size)
        with _memo_lock:
            hit = cache.get(key)
            if hit is not None and hit[0] == stamp:
                cache.move_to_end(key)
                return hit[1]
        # Read outside the lock: a file that grows meanwhile is only ever newer
        # than `stamp`, so the next call sees a new stamp and reads it again.
        value = fn(path, *args, **kwargs)
        with _memo_lock:
            cache[key] = (stamp, value)
            cache.move_to_end(key)
            if len(cache) > size:
                cache.popitem(last=False)
        return value

    return wrapper


def _parse_rows(lines: Iterable[str]) -> Iterator[dict]:
    for line in lines:
        try:
            yield json.loads(line)
        except Exception:
            continue


# How much of each end of the part already folded is kept to recognize the file
# again (see _Fold.same_file).
_FINGERPRINT = 64
_UNSET = object()


class _Fold:
    """One file's progress through a fold_by_file extractor: how far it has been
    read, and the extractor's state over the rows up to there."""

    __slots__ = ("lock", "ident", "offset", "head", "tail", "state", "value")

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.ident: Optional[tuple[int, int]] = None
        self.offset = 0
        self.head = self.tail = b""
        self.state = None
        self.value = _UNSET

    def same_file(self, f, st: os.stat_result) -> bool:
        """Whether the part already folded is still the start of `f`.

        A transcript only ever grows, but a file rewritten in place keeps its
        inode and can come back longer (an editor, a test), so the bytes at
        both ends of the folded part are checked as well as the inode."""
        if (st.st_dev, st.st_ino) != self.ident or st.st_size < self.offset:
            return False
        fd = f.fileno()
        return (os.pread(fd, len(self.head), 0) == self.head
                and os.pread(fd, len(self.tail), self.offset - len(self.tail)) == self.tail)

    def advance(self, f, make):
        st = os.fstat(f.fileno())
        if not self.same_file(f, st):
            self.ident, self.offset = (st.st_dev, st.st_ino), 0
            self.head = self.tail = b""
            self.state, self.value = make(), _UNSET
        start = offset = self.offset
        step = self.state.step
        f.seek(start)
        for line in f:
            if not line.endswith(b"\n"):
                break  # a row still being written: the next call reads it whole
            offset += len(line)
            try:
                d = json.loads(line)
            except Exception:
                continue
            if isinstance(d, dict):
                step(d)
        if offset != start:
            n = min(offset, _FINGERPRINT)
            if not start:
                self.head = os.pread(f.fileno(), n, 0)
            self.offset, self.tail = offset, os.pread(f.fileno(), n, offset - n)
            self.value = _UNSET
        if self.value is _UNSET:
            self.value = self.state.result()
        return self.value


def fold_by_file(make):
    """`make`'s answer for a transcript, read incrementally: path -> result.

    `make()` builds an extractor with `step(row)`, fed each row in file order,
    and `result()`, its answer over the rows so far. Each call reads only what
    was appended since the last one, so a working session — whose file changes
    on every refresh, defeating memo_by_file — costs its new rows rather than a
    full read and parse of a file that runs to hundreds of MB. A file that
    shrinks, is replaced, or is rewritten in place is read again from the top.

    A last line with no newline yet is a row still being written; it waits for
    the next call. `result()` must hand back what later rows can't change (a
    copy of any container it keeps), and callers share it, so it is read-only.
    One entry per path, least recently used dropped past _MEMO_SIZE; callers on
    the same path wait for one another rather than both reading it.
    """
    folds: OrderedDict[str, _Fold] = OrderedDict()

    def wrapper(path):
        key = str(path)
        with _memo_lock:
            fold = folds.get(key)
            if fold is None:
                fold = folds[key] = _Fold()
                if len(folds) > _MEMO_SIZE:
                    folds.popitem(last=False)
            else:
                folds.move_to_end(key)
        with fold.lock:
            try:
                # A big buffer: a first read walks rows of several MB each.
                f = open(key, "rb", buffering=1 << 20)
            except FileNotFoundError:
                return make().result()
            with f:
                try:
                    return fold.advance(f, make)
                except BaseException:
                    fold.ident = None  # stopped partway: start over next time
                    raise

    wrapper.__doc__ = make.__doc__
    return wrapper


def _iter_lines(path: Path) -> Iterable[dict]:
    try:
        with path.open() as f:
            yield from _parse_rows(f)
    except OSError:
        return


_TAIL_BLOCK = 64 * 1024


def reversed_raw_lines(path: str | Path) -> Iterator[str]:
    """A file's lines newest first, read backward in 64 KB blocks only as far as
    the caller goes.

    A transcript runs to tens of MB, and what a card wants sits at its end — but
    not a fixed number of rows from it: after a turn the CLI writes a score of
    bookkeeping rows, and a compaction while idle about eighty more. A final
    line with no newline yet (a row still being written) is kept — parsing it is
    the caller's call. Blank lines are skipped. Nothing if the file is missing.
    """
    try:
        with open(path, "rb") as f:
            pos = f.seek(0, os.SEEK_END)
            parts: list[bytes] = []  # the line the read is inside, its later pieces first
            while pos > 0:
                step = min(_TAIL_BLOCK, pos)
                pos -= step
                f.seek(pos)
                pieces = f.read(step).split(b"\n")
                if len(pieces) == 1:
                    parts.append(pieces[0])
                    continue
                parts.append(pieces[-1])
                for ln in (b"".join(reversed(parts)), *reversed(pieces[1:-1])):
                    if ln.strip():
                        yield ln.decode("utf-8", "replace")
                parts = [pieces[0]]
            ln = b"".join(reversed(parts))
            if ln.strip():
                yield ln.decode("utf-8", "replace")
    except OSError:
        return


def tail_raw_lines(path: str | Path, n: int) -> list[str]:
    """The last `n` lines of a file, oldest first (see reversed_raw_lines)."""
    return list(islice(reversed_raw_lines(path), max(n, 0)))[::-1]


def _tail_lines(path: Path, n: int) -> list[dict]:
    return list(_parse_rows(tail_raw_lines(path, n)))


def reversed_rows(path: str | Path) -> Iterator[dict]:
    """A transcript's rows newest first, read only as far as the caller goes."""
    return _parse_rows(reversed_raw_lines(path))


def _content(d: dict):
    """A row's message content, in whichever shape the CLI logged it."""
    return (d.get("message") or {}).get("content")


def _blocks(content) -> list[dict]:
    """Message content as its blocks: a prompt is logged as a plain string, or as
    a list of blocks once it carries an image, and on some CLI versions always."""
    if isinstance(content, str):
        return [{"type": "text", "text": content}] if content else []
    return [c for c in content if isinstance(c, dict)] if isinstance(content, list) else []


def _content_text(content, sep: str = "") -> str:
    """The text of message content; image bytes have no place on a timeline."""
    return sep.join(c.get("text") or "" for c in _blocks(content) if c.get("type") == "text")


def _tool_uses(d: dict) -> Iterator[tuple[str, dict, dict]]:
    """Each tool call an assistant row makes, as (name, input, block)."""
    if d.get("type") != "assistant":
        return
    for c in _blocks(_content(d)):
        if c.get("type") == "tool_use":
            yield c.get("name", ""), c.get("input") or {}, c


def _memory_name(file_path: str) -> Optional[str]:
    """The memory a Read/Write/Edit of `file_path` touches, or None if it's no
    memory file."""
    if "/memory/" not in file_path:
        return None
    return file_path.rsplit("/", 1)[-1].replace(".md", "")


def _flatten_assistant(d: dict) -> list[dict]:
    ts = d.get("timestamp") or ""
    out: list[dict] = []
    for c in _blocks(_content(d)):
        if c.get("type") == "text":
            out.append(event(ts, "assistant_text", cap_text(c.get("text"), MESSAGE_CHARS),
                             role="assistant"))
        elif c.get("type") == "tool_use":
            out.append(_tool_event(ts, c.get("name", ""), c.get("input") or {}))
    return out


def _tool_event(ts: str, name: str, inp: dict) -> dict:
    """A tool call as its timeline row."""
    file_path = str(inp.get("file_path", ""))
    if name == "Skill":
        return event(ts, "skill_invoke", role="assistant", tool=inp.get("skill", ""),
                     extra={"args": cap_text(inp.get("args"), TOOL_ARG_CHARS)})
    if name in ("Read", "Write", "Edit") and (memory := _memory_name(file_path)) is not None:
        return event(ts, "memory_read" if name == "Read" else "memory_write",
                     role="assistant", tool=memory,
                     extra={"operation": name.lower(), "path": file_path})
    if name == "Edit":
        # An Edit's two strings start out identical, so capping each on its own
        # as below would spend both caps on the shared prefix and show everything
        # except the edit. Send the diff of the two instead of the two.
        extra = {
            "file_path": file_path,
            "diff": edit_diff(inp.get("old_string"), inp.get("new_string")),
        }
        if inp.get("replace_all"):
            extra["replace_all"] = True
        return event(ts, "tool_use", role="assistant", tool=name, extra=extra)
    if name == "AskUserQuestion":
        return _question_event(ts, name, inp)
    preview: dict = {}
    for k, v in islice(inp.items(), 6):
        if isinstance(v, str):
            preview[k] = cap_text(v, TOOL_ARG_CHARS)
        elif isinstance(v, (int, float, bool)) or v is None:
            preview[k] = v
        else:
            preview[k] = f"<{type(v).__name__}>"
    return event(ts, "tool_use", role="assistant", tool=name, extra=preview)


def _question_event(ts: str, name: str, inp: dict) -> dict:
    """An AskUserQuestion call with its questions and every option's label and
    description, structured for the page and as readable text."""
    questions: list[dict] = []
    lines: list[str] = []
    for q in inp.get("questions") or []:
        if not isinstance(q, dict):
            continue
        opts = [{"label": str(o.get("label", ""))[:200], "desc": str(o.get("description", ""))[:400]}
                for o in q.get("options") or [] if isinstance(o, dict)]
        qtext = cap_text(str(q.get("question", "")), MESSAGE_CHARS)
        questions.append({
            "q": qtext,
            "header": str(q.get("header", ""))[:60],
            "multi": bool(q.get("multiSelect", False)),
            "options": opts,
        })
        lines.append(qtext)
        lines.extend(f"  • {o['label']}" + (f" — {o['desc']}" if o["desc"] else "") for o in opts)
    return event(ts, "ask_question", cap_text("\n".join(lines), MESSAGE_CHARS),
                 role="assistant", tool=name, extra={"questions": questions})


def _user_text_event(ts: str, raw: str, injected: bool = False, **extra) -> dict:
    """A user-turn text as its timeline row; `injected` when the row it came on
    is marked as the harness's (is_injected_user_row).

    A prompt someone typed is the point of the timeline, so it gets the
    generous cap. Anything the harness wrote in the user's turn — a skill body, a
    command caveat, a background task reporting back — is worth a trace, not a
    wall, and is flagged `meta` so the board can tell the two apart.
    """
    meta = injected or is_injected_text(raw)
    if meta:
        extra["meta"] = True
    if _is_task_notification(raw):
        extra["prompt_source"] = "system"
    return event(ts, "user_text",
                 cap_text(clean_user_text(raw), META_CHARS if meta else MESSAGE_CHARS),
                 role="user", extra=extra)


def _flatten_user(d: dict) -> list[dict]:
    ts = d.get("timestamp") or ""
    # The markers sit on the envelope, not on `message`.
    injected = is_injected_user_row(d)
    source = {"prompt_source": d["promptSource"]} if d.get("promptSource") else {}
    out: list[dict] = []
    for c in _blocks(_content(d)):
        if c.get("type") == "text":
            out.append(_user_text_event(ts, c.get("text") or "", injected, **source))
        elif c.get("type") == "tool_result":
            result = c.get("content")
            full = (" ".join(x.get("text", "") for x in result if isinstance(x, dict))
                    if isinstance(result, list) else str(result))
            # Sensitive: don't dump full stdout — keep tool output at the short
            # TOOL_RESULT_CHARS cap. The exception is the AskUserQuestion answer
            # echo, which is just the user's own selection (question + chosen
            # option), not tool output, and is worth seeing whole.
            limit = (MESSAGE_CHARS if full.startswith("Your questions have been answered")
                     else TOOL_RESULT_CHARS)
            out.append(event(ts, "tool_result", cap_text(full, limit), role="user"))
    return out


def _flatten_queued_prompt(d: dict) -> list[dict]:
    """A prompt typed while the session was busy, as the user row it never got.

    A queued prompt reaches Claude one of two ways. If the queue drains at the
    end of a turn, Claude logs an ordinary `user` row and the timeline already
    has it. If Claude pulls it off *mid*-turn instead, the only trace is this
    `queued_command` attachment (plus `queue-operation` bookkeeping): no user row
    is ever written.

    The row lands where Claude read the prompt, but `ts` is when it was typed, so
    a prompt that waited out a long tool call shows a time earlier than the row
    above it. `extra.queued` lets the client say why instead of looking like a
    clock that ran backwards.

    Claude queues its own background-task notifications the same way. Nothing on
    the attachment says which is which, so the envelope in the text is what marks
    them.
    """
    a = d.get("attachment") or {}
    text = _content_text(a.get("prompt"))
    if a.get("type") != "queued_command" or not text.strip():
        return []
    return [_user_text_event(d.get("timestamp") or a.get("timestamp") or "", text, queued=True)]


def _flatten_recap(d: dict) -> list[dict]:
    """The recap Claude writes when you've been away, as a timeline row.

    Claude logs it as `system`/`away_summary`: two or three sentences of where
    the session got to and what it needs next — for a board read by someone who
    was away by definition, the most useful row in the transcript.

    Its own `kind`, not `assistant_text`: nobody asked for it, it isn't part of
    the turn it sits in, and the client styles it as the standing "where we are"
    rather than as another reply.
    """
    text = _recap_text(d)
    return [event(d.get("timestamp", ""), "recap", cap_text(text, MESSAGE_CHARS),
                  role="system")] if text else []


# "Goal: ship X", "Goal is shipping X", "目标：交付 X". Claude labels the goal
# this way in about half the recaps it writes; the other half state the same
# thing without the label, and guessing which opening sentence counts as a goal
# would put a wrong one on permanent display. Only the labelled ones are taken.
_GOAL_RE = re.compile(r"^\s*(?:goal|目标|本次目标)\s*(?:is\s+|[:：是]\s*)(.+)$",
                      re.IGNORECASE | re.DOTALL)
# End of the first sentence. A semicolon always ends it — Claude uses one to
# hang the current status off the goal ("…on G1 data; the plan is written"), and
# nothing else puts one mid-sentence. A period only ends it when a new sentence
# follows (whitespace, then a capital) or the text does: that lookahead is what
# keeps "pi0.5" and "53.8%" from cutting a goal off one word in.
_SENT_END_RE = re.compile(r"[。！？；;]|[.!?](?=\s+[A-Z(\[\"'])|[.!?]\s*$")


def _first_sentence(text: str) -> str:
    m = _SENT_END_RE.search(text)
    return (text[:m.start()] if m else text).strip()


# A prompt opened with "goal …": the only goal a session on CLI ≥ 2.1.221 has,
# since that build stopped writing recaps. `_clean_command_text` has already
# unwrapped a real `/goal` by the time this sees it, so both spellings land here.
_PROMPT_GOAL_RE = re.compile(r"^\s*goal\b[:：]?\s+(.+)$", re.IGNORECASE | re.DOTALL)


class _SessionGoal:
    """What this session is for, as {text, ts, source} — None if it never said.

    Two sources, newest wins, because either can be the only one present:

      - `recap`: Claude opens a recap with "Goal: …" when the session has a
        standing objective, and repeats it as the work moves. Taken from the
        newest *labelled* recap rather than simply the newest one, since a later
        recap can drop the label while the goal still stands.
      - `prompt`: a prompt the user opened with "goal …" (see _PROMPT_GOAL_RE).
    """

    def __init__(self) -> None:
        self.goal: Optional[dict] = None

    def _offer(self, text: str, ts: str, source: str) -> None:
        text = _first_sentence(text)
        if not text:
            return
        # Ties go to whatever came later in the file: a recap is written after
        # the turn it summarizes, so on an equal stamp it is the fresher word.
        if self.goal is None or _parse_ts(ts) >= _parse_ts(self.goal["ts"]):
            self.goal = {"text": cap_text(text, GOAL_CHARS), "ts": ts, "source": source}

    def step(self, d: dict) -> None:
        t = d.get("type")
        if t == "system" and d.get("subtype") == "away_summary":
            m = _GOAL_RE.match(_recap_text(d))
            if m:
                self._offer(m.group(1), d.get("timestamp", ""), "recap")
            return
        # Anything the user typed, including a prompt Claude took off its queue.
        # No other row holds one, and normalizing an assistant row diffs every
        # Edit in it.
        if t not in ("user", "attachment"):
            return
        for ev in _normalize(d):
            if ev["kind"] != "user_text" or ev["extra"].get("meta"):
                continue
            m = _PROMPT_GOAL_RE.match(ev["text"])
            if m:
                self._offer(m.group(1), ev["ts"], "prompt")

    def result(self) -> Optional[dict]:
        return self.goal


session_goal = fold_by_file(_SessionGoal)


_CRON_STEP_RE = re.compile(r"^\*/(\d+)$")
_CRON_LIST_RE = re.compile(r"^\d+(?:,\d+)*$")


def _cron_every(field: str, period: int) -> Optional[int]:
    """The gap between one cron field's firings, or None if they aren't even.

    Two spellings mean the same cadence. `*/30` is the obvious one; `7,37` is
    what a model writes to spread a fleet's loops across the hour instead of
    firing them all on the same minute, and it is still every 30 minutes. A list
    only counts when it wraps evenly too: `0,10` fires twice an hour, fifty
    minutes apart, and has no single cadence worth printing.

    The same holds for a step, since `*/n` restarts at 0 every period: `*/45`
    fires at :00 and :45 — 45 minutes apart, then 15 — so only a step that
    divides the period is a cadence, exactly as its spelled-out list would be.
    """
    m = _CRON_STEP_RE.match(field)
    if m:
        step = int(m.group(1))
        return step if 0 < step < period and period % step == 0 else None
    if not _CRON_LIST_RE.match(field):
        return None
    vals = sorted({int(v) for v in field.split(",")})
    if len(vals) < 2 or vals[-1] >= period:
        return None
    gaps = {b - a for a, b in zip(vals, vals[1:])}
    gaps.add(period - vals[-1] + vals[0])
    return gaps.pop() if len(gaps) == 1 else None


def _cron_cadence(expr: str) -> str:
    """A cron expression as the cadence it was set for, e.g. "每 30 分钟".

    Only the shapes `/loop` emits are read. Anything else is handed back as the
    expression itself: an unparsed cadence reads as unparsed, while a guessed one
    reads as fact and would sit pinned above the timeline being wrong.
    """
    parts = expr.split()
    if len(parts) != 5:
        return expr
    minute, hour, dom, mon, dow = parts
    if (mon, dow) != ("*", "*"):
        return expr
    if dom == "*" and hour == "*":
        n = _cron_every(minute, 60)
        return f"每 {n} 分钟" if n else expr
    if dom == "*" and minute.isdigit():
        n = _cron_every(hour, 24)
        if n:
            return f"每 {n} 小时"
        if hour.isdigit():
            return f"每天 {int(hour):02d}:{int(minute):02d}"
        return expr
    m = _CRON_STEP_RE.match(dom)
    if m and minute.isdigit() and hour.isdigit():
        return f"每 {m.group(1)} 天"
    return expr


def _delay_cadence(seconds) -> Optional[str]:
    """A ScheduleWakeup delay as a cadence. The tool clamps to one hour, so
    minutes is the only unit this ever has to reach for."""
    try:
        s = int(seconds)
    except (TypeError, ValueError):
        return None
    return f"自定节奏 · 约 {max(1, round(s / 60))} 分钟" if s > 0 else None


# `/loop` hands the next firing its own invocation back, so a self-paced loop's
# stored prompt still carries the slash command it re-enters through.
_LOOP_SELF_PREFIX_RE = re.compile(r"^\s*/loop\s+", re.IGNORECASE)
# What `/loop` stores when nobody typed a task: the runtime swaps the real
# instructions in at fire time, so the sentinel itself says nothing to a reader.
_LOOP_SENTINELS = ("<<autonomous-loop-dynamic>>", "<<autonomous-loop>>")
# A `/loop` invocation, matched on the envelope rather than on the unwrapped
# text. `_clean_command_text` renders it as "loop 30 mins, …", which is
# indistinguishable from prose opening the same way — and "loop through the
# files and fix each" is a sentence, not a schedule. Only the slash command (or
# the Skill call a model makes instead) starts a loop, so only those count.
_LOOP_CMD_RE = re.compile(r"<command-name>\s*/?loop\s*</command-name>", re.IGNORECASE)


def _loop_task_text(prompt: str) -> str:
    """A stored wakeup prompt as the task, minus the `/loop` wrapper."""
    text = _LOOP_SELF_PREFIX_RE.sub("", prompt).strip()
    return "自主循环" if text in _LOOP_SENTINELS else text


class _SessionLoop:
    """The prompt this session keeps re-running, as {text, ts, source, cadence}.

    Three sources, last one in the file wins, since the file is in the order the
    loop was actually set up:

      - `cron`: a recurring `CronCreate`, the fixed-interval mode. The best
        source there is — the schedule and the prompt are the ones registered,
        not the ones asked for, and those differ (`/loop 30 mins …` registers
        `7,37 * * * *` and drops the interval from the prompt).
      - `wakeup`: a `ScheduleWakeup`, the self-paced mode. Re-armed every tick,
        so the stamp tracks the most recent arming rather than the first.
      - `prompt`: a `/loop` invocation, typed or made through the Skill tool.
        Covers the gap between asking for a loop and the model scheduling one —
        and the case where it never did, so it carries no cadence.

    None once stopped: `CronDelete` ends a cron, `ScheduleWakeup(stop=True)` a
    self-paced one.
    """

    def __init__(self) -> None:
        self.loop: Optional[dict] = None

    def _offer(self, text: str, ts: str, source: str, cadence: Optional[str]) -> None:
        text = text.strip()
        if not text:
            return
        self.loop = {"text": cap_text(text, LOOP_CHARS), "ts": ts,
                     "source": source, "cadence": cadence}

    def step(self, d: dict) -> None:
        if d.get("type") == "assistant":
            ts = d.get("timestamp", "")
            for name, inp, _ in _tool_uses(d):
                if name == "Skill" and str(inp.get("skill", "")).lstrip("/") == "loop":
                    self._offer(str(inp.get("args") or ""), ts, "prompt", None)
                elif name == "CronDelete":
                    self.loop = None
                elif name == "CronCreate" and inp.get("recurring"):
                    self._offer(str(inp.get("prompt") or ""), ts, "cron",
                                _cron_cadence(str(inp.get("cron") or "")))
                elif name == "ScheduleWakeup":
                    if inp.get("stop"):
                        self.loop = None
                    else:
                        self._offer(_loop_task_text(str(inp.get("prompt") or "")), ts,
                                    "wakeup", _delay_cadence(inp.get("delaySeconds")))
            return
        # A `/loop` someone typed. Read off the raw row: the envelope is the
        # only thing that distinguishes the command from a sentence about loops.
        if d.get("type") != "user" or is_injected_user_row(d):
            return
        raw = _content_text(_content(d))
        if _LOOP_CMD_RE.search(raw):
            args = _CMD_ARGS_RE.search(raw)
            self._offer(args.group(1) if args else "", d.get("timestamp", ""), "prompt", None)

    def result(self) -> Optional[dict]:
        return self.loop


session_loop = fold_by_file(_SessionLoop)


def _normalize(d: dict) -> list[dict]:
    """One transcript row as its timeline events.

    Every other `system` row (turn_duration, stop_hook_summary, …) and every
    permission-mode row makes none: they land after nearly every turn and say
    nothing a reader of the timeline wants, and as rows they would use up its
    `limit` and pad its count of earlier events.
    """
    t = d.get("type")
    if t == "assistant":
        return _flatten_assistant(d)
    if t == "user":
        return _flatten_user(d)
    if t == "attachment":
        return _flatten_queued_prompt(d)
    if t == "system" and d.get("subtype") == "away_summary":
        return _flatten_recap(d)
    return []


def _row_model(d: dict) -> str:
    """The model that ran an assistant row ("" if none did).

    Claude stamps model "<synthetic>" on rows it writes on the model's behalf —
    "No response requested.", API-error placeholders. Counting those would park a
    card on "<synthetic>" and fake a switch away and back around every one.
    """
    if d.get("type") != "assistant":
        return ""
    model = (d.get("message") or {}).get("model") or ""
    return "" if model.startswith("<") else model


class _CurrentModel:
    """Model id of the session's most recent assistant turn ("" if none yet).

    The last row, not the first (history._extract_model): a session that switched
    model mid-run is *on* the new one, and that's what the board's card claims.
    """

    def __init__(self) -> None:
        self.model = ""

    def step(self, d: dict) -> None:
        self.model = _row_model(d) or self.model

    def result(self) -> str:
        return self.model


current_model = fold_by_file(_CurrentModel)


class _ContextUsed:
    """Tokens the session's latest request sent the model — the input side of its
    last main-thread reply, cache reads and writes included (0 before the first).
    A /clear starts a new transcript, so it reads 0 again until the next reply."""

    def __init__(self) -> None:
        self.used = 0

    def step(self, d: dict) -> None:
        if d.get("isSidechain") or not _row_model(d):
            return
        u = d["message"].get("usage") or {}
        self.used = sum(u.get(k) or 0 for k in (
            "input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))

    def result(self) -> int:
        return self.used


context_used = fold_by_file(_ContextUsed)


def pretty_model(raw: str) -> str:
    """Model id -> the label Claude's own /model dialog uses: claude-opus-4-8 ->
    "Opus 4.8". Anything that doesn't parse is passed through unchanged."""
    if not (raw or "").startswith("claude-"):
        return raw
    parts = [t for t in raw.split("-") if t and t != "claude"]
    # Drop the release date suffix (claude-haiku-4-5-20251001).
    parts = [t for t in parts if not (t.isdigit() and len(t) == 8)]
    family = next((t for t in parts if not t.isdigit()), "")
    version = ".".join(t for t in parts if t.isdigit())
    if not family or not version:
        return raw
    return f"{family.capitalize()} {version}"


def _model_change_events(raw: list[dict]) -> dict[int, dict]:
    """Model switches within `raw`, as {index of the row that first ran on the new
    model: event}.

    Read from the assistant rows because that's the model that actually answered:
    a switch that failed to land leaves no trace here (correctly), and one made by
    typing /model in the TUI shows up all the same. The first model seen isn't a
    change — `raw` is only a tail, so its earliest row has no predecessor.
    """
    out: dict[int, dict] = {}
    prev = ""
    for i, d in enumerate(raw):
        model = _row_model(d)
        if not model:
            continue
        if prev and model != prev:
            out[i] = event(d.get("timestamp", ""), "model", f"Model → {pretty_model(model)}",
                           role="system", extra={"model": model})
        prev = model
    return out


def _pending_notice_events(raw: list[dict]) -> dict[int, dict]:
    """Notifications sitting in Claude's queue undelivered, as timeline rows.

    An idle session does not wake for a background task. The CLI writes a
    `queue-operation`/`enqueue` row the moment a Monitor fires and then leaves it
    there — nothing drains the queue until a turn starts, which in practice means
    until someone types; then the lot lands in one burst stamped with the
    *delivery* time. The enqueue row carries the whole notification and the real
    firing time. These are the ones still waiting, placed where they fired; each
    drops out again the moment it lands, so the timeline never shows one twice.

    Matching is by queue position when a row doesn't name what it took: a
    `remove` does, the `dequeue` a newer CLI writes carries no content at all,
    and a Monitor's events can be identical. The queue is FIFO, so every enqueue
    is tracked, typed prompts included: skip those and the positions drift.

    Only what `raw` holds can be reconciled. An enqueue that fell off the head of
    the tail is invisible either way, and a removal whose enqueue fell off finds
    nothing to retire — both leave the row out rather than inventing one.
    """
    queued: list[tuple[int, str]] = []  # (row index, raw content), oldest first

    def retire_exact(text: str) -> bool:
        for n, (_, content) in enumerate(queued):
            if content == text:
                queued.pop(n)
                return True
        return False

    for i, d in enumerate(raw):
        t = d.get("type")
        if t == "queue-operation":
            content = d.get("content")
            content = content if isinstance(content, str) else ""
            if d.get("operation") == "enqueue":
                queued.append((i, content))
            elif not (content and retire_exact(content)) and queued:
                queued.pop(0)
        elif t == "attachment":
            # Claude pulled it off the queue mid-turn. On CLI versions that log
            # no removal row this attachment is the only trace, so it counts —
            # but by text only: the FIFO pop above already covers the rest, and
            # doing it twice would retire a notification still waiting.
            a = d.get("attachment") or {}
            if a.get("type") == "queued_command":
                retire_exact(_content_text(a.get("prompt")))
        elif t == "user" and is_injected_user_row(d):
            content = _content(d)
            if isinstance(content, str):
                retire_exact(content)

    # A typed prompt waiting in the same queue is the dashboard's own "Queued"
    # panel's business, and it already has one.
    return {i: _user_text_event(raw[i].get("timestamp", ""), content, pending=True)
            for i, content in queued if _is_task_notification(content)}


# An open card's timeline is asked for every 2.5 s, and a session that is not
# working has written nothing since the last time.
@memo_by_file
def timeline(path: str | Path, limit: int = 50) -> list[dict]:
    """Return ≤ limit most recent flattened turn events for a transcript."""
    # Read more lines than needed because one jsonl row can expand into several events.
    raw = _tail_lines(Path(path), max(limit * 2, 100))
    switches = _model_change_events(raw)
    pending = _pending_notice_events(raw)
    events: list[dict] = []
    for i, d in enumerate(raw):
        if i in switches:
            events.append(switches[i])
        if i in pending:
            events.append(pending[i])
        events.extend(_normalize(d))
    return events[-limit:]


# What /model prints once a pick commits.
_MODEL_SET_RE = re.compile(r"<local-command-stdout>Set model to `([^`]+)`")


def model_set(path: str | Path, since: int) -> str:
    """The model Claude last said it switched to past byte `since` of the
    transcript, "" if it said none there."""
    try:
        with open(path, "rb") as f:
            f.seek(since)
            said = [m[1] for d in _parse_rows(f)
                    if (m := _MODEL_SET_RE.match(_content_text(_content(d))))]
    except OSError:
        return ""
    return said[-1] if said else ""


def _parse_ts(ts: str) -> float:
    """ISO-8601 timestamp string -> epoch seconds, or 0.0 if unparseable."""
    if not ts:
        return 0.0
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()
    except Exception:
        return 0.0


def consumed_prompt_texts(path: str | Path, since: float) -> list[tuple[float, str]]:
    """Prompts Claude has demonstrably taken, as (epoch_ts, text) at/after `since`.

    Used to reconcile the dashboard's sent-prompt queue. Two independent signals
    count as "Claude took it", and both are needed:

      - a genuine user_text row — the session was idle, so Claude read the prompt
        straight away and logged it as a normal user turn.
      - a `queue-operation` row with operation `remove` — the session was BUSY, so
        the prompt went into Claude's own queue (`enqueue`) and was later pulled
        off it (`remove`). These prompts never get a user row at all, so a
        user-row-only reconcile leaves every busy-time send stuck on the card
        forever. An `enqueue` with no `remove` is still waiting: not consumed.

    Scans the whole transcript rather than a fixed tail: a busy session buries
    the row under hundreds of tool rows, and anything queued has to stay
    matchable until Claude gets to it. `since` (the oldest pending send) bounds
    the result, so an old identical prompt can't clear a freshly queued one.
    """
    return [(ts, text) for ts, text in _consumed_prompts(path) if ts >= since]


class _ConsumedPrompts:
    """consumed_prompt_texts for the whole transcript, before `since` cuts it."""

    def __init__(self) -> None:
        self.out: list[tuple[float, str]] = []

    def step(self, d: dict) -> None:
        t = d.get("type")
        if t == "queue-operation":
            text = d.get("content") or ""
            if d.get("operation") == "remove" and text.strip():
                self.out.append((_parse_ts(d.get("timestamp", "")), text))
        # Only a user row: a queued prompt's `queued_command` attachment is the
        # same delivery the `remove` row above already counted. Counting it twice
        # would let one prompt clear two identical copies off the card, one of
        # which is still waiting in Claude's queue.
        elif t == "user":
            for ev in _normalize(d):
                if ev["kind"] == "user_text" and ev["text"].strip():
                    self.out.append((_parse_ts(ev["ts"]), ev["text"]))

    def result(self) -> list[tuple[float, str]]:
        return list(self.out)


_consumed_prompts = fold_by_file(_ConsumedPrompts)


@memo_by_file
def current_task_hint(path: str | Path) -> Optional[str]:
    """Best-effort one-liner of what this session is currently doing."""
    # Walk back to the most informative event, however many rows came after it.
    for d in reversed_rows(path):
        for ev in reversed(_normalize(d)):
            text = ev["text"].strip()
            if ev["kind"] == "tool_use" and ev["tool"]:
                key_args = ", ".join(f"{k}={v!r}" for k, v in list(ev["extra"].items())[:2])
                return f"{ev['tool']}({key_args})" if key_args else ev["tool"]
            if ev["kind"] == "assistant_text" and text:
                return text.splitlines()[0][:160]
            # Only what a person typed: a task notification or a skill body is
            # the harness talking, and reads as a session doing nothing at all.
            if ev["kind"] == "user_text" and text and not ev["extra"].get("meta"):
                return f"↳ {text.splitlines()[0][:160]}"
    return None


_SKILL_PATH_RE = re.compile(r'/\.claude/skills/([^/]+)/')


class ActivityTally:
    """Skill and memory counts of one session, in the shape every platform's
    session reports: {
        skills_used: [name],
        memory_ops: [{name, operation, content_preview?}] — each (memory, op) once,
        skill_breakdown: {per_skill_invokes, per_skill_reads, per_skill_writes,
                          per_skill_bash_refs},
        memory_breakdown: {per_memory_reads, per_memory_writes, per_memory_edits},
    }. Breakdown counts are not deduplicated."""

    def __init__(self) -> None:
        self.invokes: Counter[str] = Counter()
        self.skill_reads: Counter[str] = Counter()
        self.skill_writes: Counter[str] = Counter()
        self.bash_refs: Counter[str] = Counter()
        self.mem_counts = {"read": Counter(), "write": Counter(), "edit": Counter()}
        self.mem_ops: list[dict] = []
        self._seen: set[tuple[str, str]] = set()

    def memory(self, name: str, op: str) -> Optional[dict]:
        """One `op` on memory `name`. Returns its new memory_ops entry, or None
        when that op on it is there already."""
        self.mem_counts["edit" if op == "patch" else op][name] += 1
        if (name, op) in self._seen:
            return None
        self._seen.add((name, op))
        self.mem_ops.append({"name": name, "operation": op})
        return self.mem_ops[-1]

    def file(self, path: str, op: str) -> Optional[dict]:
        """One `op` (read/write/edit, or OpenCode's patch) on the file at `path`,
        which counts when that is a skill's or a memory — the index, MEMORY.md,
        is none. Returns what memory() does."""
        if m := _SKILL_PATH_RE.search(path):
            (self.skill_reads if op == "read" else self.skill_writes)[m.group(1)] += 1
        name = _memory_name(path)
        return None if name in (None, "MEMORY") else self.memory(name, op)

    def shell(self, cmd: str) -> None:
        """A shell command, counted once for each skill it names."""
        if "skills/" in cmd or "SKILL.md" in cmd:
            self.bash_refs.update(set(_SKILL_PATH_RE.findall(cmd)) or ("_general",))

    def result(self, skills_used: Iterable[str]) -> dict:
        # Plain dicts: history.HistorySession holds these, and dataclasses.asdict
        # rebuilds a Counter from its (key, count) pairs — counting the pairs.
        return {
            "skills_used": list(skills_used),
            "memory_ops": list(self.mem_ops),
            "skill_breakdown": {
                "per_skill_invokes": dict(self.invokes),
                "per_skill_reads": dict(self.skill_reads),
                "per_skill_writes": dict(self.skill_writes),
                "per_skill_bash_refs": dict(self.bash_refs),
            },
            "memory_breakdown": {
                "per_memory_reads": dict(self.mem_counts["read"]),
                "per_memory_writes": dict(self.mem_counts["write"]),
                "per_memory_edits": dict(self.mem_counts["edit"]),
            },
        }


class _SessionActivity:
    """Skill and memory activity of a session, in one pass over its transcript:
    an ActivityTally whose skills_used are the Skill-tool invocations, first use
    first, plus skill_contents: {name: text} — what the first invocation loaded."""

    def __init__(self) -> None:
        self.tally = ActivityTally()
        # A Skill call's result only says "Launching skill"; the body arrives
        # as the next meta user row, which names the call by its tool_use id.
        self.skill_calls: dict[str, str] = {}
        self.skill_contents: dict[str, str] = {}

    def step(self, d: dict) -> None:
        sk = self.skill_calls.pop(d.get("sourceToolUseID") or "", None)
        if sk and d.get("isMeta"):
            self.skill_contents.setdefault(sk, _content_text(_content(d), "\n"))
        t = self.tally
        for name, inp, block in _tool_uses(d):
            if name == "Skill":
                sk = inp.get("skill", "")
                if sk:
                    t.invokes[sk] += 1
                    if sk not in self.skill_contents:
                        self.skill_calls[block.get("id", "")] = sk
            elif name in ("Read", "Write", "Edit"):
                op = t.file(str(inp.get("file_path", "")), name.lower())
                if op and name == "Write":
                    op["content_preview"] = (inp.get("content") or "")[:300]
                elif op and name == "Edit":
                    # Same reason as the timeline card: a raw before/after pair
                    # spends the preview on the prefix both sides share.
                    op["content_preview"] = edit_diff(inp.get("old_string"), inp.get("new_string"), 300)
            elif name == "Bash":
                t.shell(str(inp.get("command", "")))

    def result(self) -> dict:
        return {**self.tally.result(self.tally.invokes),
                "skill_contents": dict(self.skill_contents)}


session_activity = fold_by_file(_SessionActivity)


# The two task-notification fields the ledger below keys on (status and summary
# are already parsed above, for rendering the row). <task-id> is the only field
# every row for a task carries — the final "finished" notification can omit
# <tool-use-id> — so it is the identity; <tool-use-id> joins a notification back
# to the launch that started the work.
_TN_TASK_ID_RE = re.compile(r"<task-id>\s*(.*?)\s*</task-id>", re.DOTALL)
_TN_TOOL_USE_RE = re.compile(r"<tool-use-id>\s*(.*?)\s*</tool-use-id>", re.DOTALL)
# The same <task-id>, named by the launch's own tool_result: "agentId: a2151…"
# (Agent), "running in background with ID: bpyx…" (Bash), "Monitor started (task
# bvtn…" (Monitor). It joins a notification that carries no <tool-use-id> back to
# its launch.
_LAUNCH_TASK_ID_RE = re.compile(r"(?:agentId:|with ID:|Monitor started \(task)\s*(\w+)")


def _async_launch_kind(name: str, inp: dict) -> str:
    """Which kind of async work this tool call starts, or "" if it starts none."""
    if name == "Agent":
        return "agent"
    if name == "Bash" and inp.get("run_in_background"):
        return "bash_bg"
    if name == "Monitor" and inp.get("persistent"):
        return "monitor"
    return ""


@dataclass
class _Ledger:
    """The async work of one transcript: what was launched, what reported over,
    and which of those reports the session took.

    Not "a tool_use with no tool_result": every async launch gets its tool_result
    back *at launch* ("Async agent launched successfully", "Command running in
    background"). What tracks the work is the notifications: the task reports
    completion in a `queue-operation` row, and the session takes delivery in a
    `remove` row or in a user row carrying the same <task-id>. A notice delivered
    without queueing shows up only as that user row, or as a `queued_command`
    attachment, so those count as the report too.

    A ledger rather than the list of tasks, because the list can need several
    transcripts: work launched before a /clear reports after it (see
    extract_background_tasks).
    """
    launched: dict[str, dict] = field(default_factory=dict)  # tool_use_id -> {type, description, command}
    calls: set[str] = field(default_factory=set)             # every tool_use_id this session issued
    task_ids: dict[str, str] = field(default_factory=dict)   # task_id -> tool_use_id of the launch that named it
    notified: dict[str, dict] = field(default_factory=dict)  # task_id -> {tool_use_id, summary, ts}
    delivered: set[str] = field(default_factory=set)         # task_ids the session has taken
    flushed: bool = False  # a `dequeue` came, which settles every notice before it

    def _note_finished(self, body: str, ts: str) -> Optional[str]:
        """Enter a <task-notification> that reports its task over, first report
        per task wins; return its task id, or None if `body` is not one.

        Over means any <status> but "running": a task can also have `failed` (a
        background command exiting non-zero), been `killed` or `stopped`. A
        progress report does not end a task: a Monitor event carries an <event>
        and no <status> at all.
        """
        hit = _TN_TASK_ID_RE.search(body)
        status = _TN_STATUS_RE.search(body)
        if not hit or not status or status.group(1) == "running":
            return None
        summary = _TN_SUMMARY_RE.search(body)
        entry = self.notified.setdefault(
            hit.group(1),
            {"tool_use_id": "", "ts": _parse_ts(ts),
             "summary": summary.group(1) if summary else ""},
        )
        tool_use = _TN_TOOL_USE_RE.search(body)
        if tool_use and not entry["tool_use_id"]:
            entry["tool_use_id"] = tool_use.group(1)
        return hit.group(1)

    def step(self, d: dict) -> None:
        t = d.get("type")
        if t == "assistant":
            for name, inp, c in _tool_uses(d):
                self.calls.add(c.get("id") or "")
                kind = _async_launch_kind(name, inp)
                if kind and c.get("id"):
                    self.launched[c["id"]] = {
                        "type": kind,
                        "description": (inp.get("description") or "")[:200],
                        "command": (inp.get("command") or inp.get("prompt") or "")[:200],
                    }
        elif t == "queue-operation":
            body = d.get("content") or ""
            op = d.get("operation")
            if op == "dequeue":
                # Carries no content, so it cannot be attributed. It appears
                # alongside real deliveries, so read it as one: a missed stall is
                # quieter than a card that cries stall at every flush.
                self.delivered.update(self.notified)
                self.flushed = True
            elif op == "enqueue":
                self._note_finished(body, d.get("timestamp", ""))
            elif hit := _TN_TASK_ID_RE.search(body):
                self.delivered.add(hit.group(1))
        elif t == "user" and not d.get("isSidechain"):
            content = (d.get("message") or {}).get("content")
            hit = _TN_TASK_ID_RE.search(json.dumps(content, ensure_ascii=False))
            if hit:
                self.delivered.add(hit.group(1))
            # A notice handed straight to an idle session never passes the queue,
            # so this row is the only trace that the task finished.
            if isinstance(content, str):
                self._note_finished(content, d.get("timestamp", ""))
                return
            # A TaskStop's answer is the report and its delivery in one: a stopped
            # background command nearly always sends no notice of its own.
            stop = d.get("toolUseResult")
            if isinstance(stop, dict) and str(stop.get("message")).startswith("Successfully stopped task"):
                self.notified.setdefault(stop["task_id"], {
                    "tool_use_id": "", "ts": _parse_ts(d.get("timestamp", "")), "summary": ""})
                self.delivered.add(stop["task_id"])
            for c in _blocks(content):
                if c.get("type") == "tool_result" and c.get("tool_use_id") in self.launched:
                    named = _LAUNCH_TASK_ID_RE.search(
                        json.dumps(c.get("content"), ensure_ascii=False))
                    if named:
                        self.task_ids[named.group(1)] = c["tool_use_id"]
        elif t == "attachment" and not d.get("isSidechain"):
            # The same handover, logged as the queued command it was delivered as —
            # on some transcripts with no enqueue/remove pair around it at all.
            a = d.get("attachment") or {}
            body = a.get("prompt")
            if a.get("type") == "queued_command" and isinstance(body, str):
                task_id = self._note_finished(body, d.get("timestamp", ""))
                if task_id:
                    self.delivered.add(task_id)

    def add(self, later: "_Ledger") -> "_Ledger":
        """Carry on into the transcript `later` was read from."""
        if later.flushed:
            self.delivered.update(self.notified)
            self.flushed = True
        self.launched.update(later.launched)
        self.calls.update(later.calls)
        self.task_ids.update(later.task_ids)
        for task_id, n in later.notified.items():
            entry = self.notified.setdefault(task_id, dict(n))
            entry["tool_use_id"] = entry["tool_use_id"] or n["tool_use_id"]
        self.delivered.update(later.delivered)
        return self

    def result(self) -> "_Ledger":
        return _Ledger().add(self)

    def outstanding(self) -> list[dict]:
        """The work still out (see extract_background_tasks)."""
        out: list[dict] = []
        settled: set[str] = set()  # tool_use_ids whose work has reported over
        for task_id, n in self.notified.items():
            tool_use_id = n["tool_use_id"] or self.task_ids.get(task_id, "")
            settled.add(tool_use_id)
            # A background subagent's own task queues its notice in this transcript
            # too, but under a call this session never made, and the subagent takes
            # it at its next tool boundary — not when someone types here.
            if task_id in self.delivered or (n["tool_use_id"] and n["tool_use_id"] not in self.calls):
                continue
            info = self.launched.get(tool_use_id) or {
                "type": "task", "description": n["summary"][:200], "command": ""}
            out.append({**info, "state": "undelivered", "ts": n["ts"]})
        for tool_use_id, info in self.launched.items():
            if tool_use_id not in settled:
                out.append({**info, "state": "running", "ts": 0.0})
        return out


_background_ledger = fold_by_file(_Ledger)


# How far from the /clear row the transcript it left behind was last written. The
# CLI closes the old file as it opens the new one: on ~300 /clears read, within
# 2.2 s either side, nearly all within a quarter second.
_CLEAR_HANDOFF_S = 3.0
_CLEAR_CHAIN_MAX = 20
# Cleared transcript -> the one it was cleared out of. Kept once found: the old
# file is done being written, so the answer can't change, and finding it again
# would stat the whole project directory per hop on every refresh.
_cleared_out_of: dict[str, Path] = {}


@memo_by_file
def _cleared_at(path: Path) -> float:
    """When the session in `path` opened with a /clear (epoch s), 0.0 if it didn't.

    A cleared transcript starts with the command itself, after the caveat row
    that goes ahead of every local command; the first other user row decides."""
    for d in islice(_iter_lines(path), 20):
        if d.get("type") != "user" or d.get("isMeta"):
            continue
        content = (d.get("message") or {}).get("content")
        m = _CMD_NAME_RE.search(content) if isinstance(content, str) else None
        return _parse_ts(d.get("timestamp", "")) if m and m.group(1) == "/clear" else 0.0
    return 0.0


@memo_by_file
def _root_session(path: Path) -> str:
    """The `session_id` the rows carry: the session the process started as, the
    same on every transcript it clears into. "" when none of the first rows has it.
    """
    for d in islice(_iter_lines(path), 200):
        sid = d.get("session_id")
        if isinstance(sid, str) and sid:
            return sid
    return ""


def _cleared_from(path: Path, cleared: float) -> Optional[Path]:
    """The transcript that a /clear at `cleared` closed to open `path`, or None.

    It sits in the same project directory, last written at the /clear. Two
    sessions in one directory cleared in the same second (a dispatcher clears
    several at once) both qualify; then the process's first session decides."""
    key = str(path)
    if hit := _cleared_out_of.get(key):
        return hit
    found: list[Path] = []
    try:
        with os.scandir(path.parent) as it:
            for e in it:
                if not e.name.endswith(".jsonl") or e.name == path.name:
                    continue
                try:
                    if abs(e.stat().st_mtime - cleared) <= _CLEAR_HANDOFF_S:
                        found.append(Path(e.path))
                except OSError:
                    continue
    except OSError:
        return None
    if len(found) > 1:
        root = _root_session(path)
        found = [p for p in found if root and _root_session(p) == root]
    if len(found) != 1:
        return None  # looked for again next time: the new rows may name the root
    _cleared_out_of[key] = found[0]
    return found[0]


def _clear_chain(path: Path, since: float) -> list[Path]:
    """`path`, then each transcript a /clear left behind on the way to it, newest
    first. Only /clears at or after `since` (epoch s, when the process started)
    count: the transcript a session was resumed from belongs to a process that has
    since exited, and so does whatever work it had out."""
    chain = [path]
    while len(chain) < _CLEAR_CHAIN_MAX:
        cleared = _cleared_at(chain[-1])
        if not cleared or cleared < since:
            break
        prev = _cleared_from(chain[-1], cleared)
        if prev is None or prev in chain:
            break
        chain.append(prev)
    return chain


def extract_background_tasks(path: str | Path, since: float = 0.0) -> list[dict]:
    """Async work this session started and has not finished with, as
    [{type, description, command, state, ts}].

    `state` is "running" while the work is still going, and "undelivered" once it
    has reported completion that the session has not picked up — the work is
    done and its answer is sitting in a queue nobody is draining. That gap is the
    one a person has to close, and it looks exactly like a session still working.

    /clear starts a fresh transcript but keeps the backgrounded work running, and
    its notices land in the new one. With `since`, the process's start (epoch s),
    the transcripts it cleared out of are read first, oldest first; without it,
    `path` alone.
    """
    path = Path(path)
    whole = _Ledger()
    for p in reversed(_clear_chain(path, since) if since else [path]):
        whole.add(_background_ledger(p))
    return whole.outstanding()


class _PlanHistory:
    """Extract chronological plan file mutations from a transcript.

    Returns [{ts, plan_file, operation, version_label, content, diff}].
    Write = full content snapshot. Edit = old_string/new_string diff.
    """

    def __init__(self) -> None:
        self.history: list[dict] = []
        self.write_count: Counter[str] = Counter()
        self.edit_count: Counter[str] = Counter()

    def step(self, d: dict) -> None:
        ts = d.get("timestamp") or ""
        for tool_name, inp, _ in _tool_uses(d):
            if tool_name not in ("Write", "Edit"):
                continue
            fp = str(inp.get("file_path", ""))
            if "/.claude/plans/" not in fp or not fp.endswith(".md"):
                continue
            plan_name = fp.rsplit("/", 1)[-1]
            if tool_name == "Write":
                self.write_count[plan_name] += 1
                self.edit_count[plan_name] = 0
                self.history.append({
                    "ts": ts,
                    "plan_file": plan_name,
                    "operation": "write",
                    "version_label": f"v{self.write_count[plan_name]}",
                    "content": inp.get("content", ""),
                    "diff": None,
                })
            else:
                self.edit_count[plan_name] += 1
                self.history.append({
                    "ts": ts,
                    "plan_file": plan_name,
                    "operation": "edit",
                    "version_label": f"v{self.write_count[plan_name]}.{self.edit_count[plan_name]}",
                    "content": None,
                    "diff": {"old": inp.get("old_string", "")[:2000],
                             "new": inp.get("new_string", "")[:2000]},
                })

    def result(self) -> list[dict]:
        return list(self.history)


extract_plan_history = fold_by_file(_PlanHistory)
