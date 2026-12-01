"""Triage classifier: inspect each session's transcript to determine its state."""
from __future__ import annotations

import time
from pathlib import Path
from typing import Optional

from .transcripts import _tail_lines, memo_by_file, reply_lengths

IDLE_THRESHOLD = 300     # 5 min
CLOSEABLE_THRESHOLD = 3600  # 1 hour
# How long a finished task's notification may sit undelivered before the card
# calls it stuck. Delivery normally takes milliseconds (the notification is
# enqueued and removed in the same tenth of a second), so this is not a tuned
# threshold — it is wide enough that a snapshot can never catch a healthy
# handover mid-flight and flash the card amber.
DELIVERY_GRACE = 60
# Where a reason names how long the card has been idle. The time itself is not
# written in: it grows every second, and a reason that changes by itself would
# have the board re-send every quiet card once a minute (see _TICKING_CARD in
# app.py). The page puts it in from the card's idle_seconds, advanced on its own
# clock, the same way it ticks the card's "3m ago" (cardText in index.html).
IDLE = "{idle}"

TRIAGE_PRIORITY = {
    "waiting_perm": 0,
    "asking": 0,
    "stalled": 1,
    "completed": 2,
    "working": 3,
    "closeable": 4,
}

# A session that ends its turn on a choice only the person can make starts a line of
# its last message with this, and says the question after it; the card then says the
# question where a finished turn says its first line. It stays a finished turn — no red
# bar, no notification (user 2026-11-22: shown on the card, never as a browser alert);
# the answer goes in the send box like any prompt. (Claude's own picker,
# AskUserQuestion, is a dialog and reads as waiting.)
ASK_MARK = "【等 user 定】"

# A long session whose replies have shrunk below this share of its first two
# hours' length gets 回复变短 on its card: a long session's replies shorten as
# its context fills, and its progress tends to flatten with them; a fresh
# context (handoff written, then /clear) restores them. Our own long sessions
# mostly hold their length, so this marks the rare one that doesn't.
SHORTER = 0.6


def asked_in(text: str) -> str:
    """What `text` asks the person, from its first line that starts with ASK_MARK,
    or "" when it asks nothing."""
    for line in (text or "").splitlines():
        line = line.strip().lstrip("*#>- ").strip()
        if line.startswith(ASK_MARK):
            return line[len(ASK_MARK):].strip(" ：:*") or "等 user 定"
    return ""


def _triage(triage: str, reason: str, suggestion: str = "") -> dict:
    """A card's triage fields."""
    return {"triage": triage, "triage_reason": reason, "triage_suggestion": suggestion}


@memo_by_file
def _last_assistant_info(transcript_path: str) -> Optional[dict]:
    """Extract stop_reason, the last tool called and the last thing said in the
    last assistant turn.

    Whether background work is in flight is NOT decided here. It used to be, two
    ways, and both were guesses: any `queue-operation` row after the last
    end_turn counted as work in progress — including `remove`, the row that says
    the queue drained — and failing that, a keyword regex over the assistant's
    last message, so a session that merely mentioned "后台" read as busy. The
    answer comes from unresolved tool calls instead (transcripts.
    extract_background_tasks), which is where it was already computed."""
    p = Path(transcript_path)
    if not p.exists():
        return None

    # Find the last assistant message for stop_reason etc.
    stop_reason = ""
    last_text = ""
    last_tool = ""
    for d in reversed(_tail_lines(p, 40)):
        if d.get("type") != "assistant":
            continue
        msg = d.get("message") or {}
        content = msg.get("content") or []
        stop_reason = msg.get("stop_reason", "")
        if isinstance(content, list) and content:
            if content[-1].get("type") == "tool_use":
                last_tool = content[-1].get("name", "")
            last_text = next((c["text"].strip() for c in reversed(content)
                              if c.get("type") == "text" and c.get("text", "").strip()), "")
        break

    return {
        "stop_reason": stop_reason,
        "last_text": last_text[:200],
        "last_tool": last_tool,
        "asked": asked_in(last_text),
    }


def classify(window_dict: dict) -> dict:
    """Classify a window dict (from sessions.snapshot) into a triage state.

    Returns the card's triage/triage_reason/triage_suggestion fields.
    """
    t = _classify(window_dict)
    tp = window_dict.get("transcript_path")
    lengths = reply_lengths(tp) if tp and t["triage"] in ("working", "completed") else None
    if lengths and lengths[1] < SHORTER * lengths[0]:
        early, recent = lengths
        t["triage_reason"] += (f"。回复变短：近 30 分钟每条 {recent} tok，开头 2 小时 {early}"
                               f"（{round(100 * recent / early)}%），可写交接后 /clear")
    return t


def _classify(window_dict: dict) -> dict:
    status = window_dict.get("status", "unknown")
    idle = window_dict.get("idle_seconds", 0)
    transcript = window_dict.get("transcript_path")

    if status == "waiting":
        return _triage("waiting_perm", window_dict.get("waiting_for") or "等待授权", "去终端批准")

    # Ahead of the busy shortcut, because that is what hid this: a session
    # holding a finished task's undelivered notification keeps reporting itself
    # busy, so the card read "working, nothing to do" for as long as it sat
    # there. Work that is done and unread needs a person, not patience.
    stuck = [t for t in (window_dict.get("background_tasks") or [])
             if t.get("state") == "undelivered"
             and time.time() - (t.get("ts") or 0) >= DELIVERY_GRACE]
    if stuck:
        return _triage("stalled", f"后台任务已完成但通知没被取走{_count(stuck)}。{_what(stuck[0])}",
                       "去终端敲一下")

    if status == "busy" and idle < IDLE_THRESHOLD:
        return _triage("working", "正在工作")

    if status == "shell":
        return _triage("working", "shell 进程运行中")

    if not transcript:
        return _triage("closeable", "无 transcript 记录", "可以关闭")

    # Async work still out: a backgrounded Bash, a persistent Monitor, a subagent.
    # app.py fills this in before classifying (transcripts.extract_background_tasks).
    # Ahead of the transcript read below, which this answer doesn't need.
    background = window_dict.get("background_tasks") or []
    if background:
        return _triage("working", f"有后台任务在执行{_count(background)}。{_what(background[0])}")

    info = _last_assistant_info(transcript)
    if not info:
        return _triage("closeable", "transcript 为空", "可以关闭")

    stop = info["stop_reason"]

    if stop == "end_turn" and info["asked"]:
        return _triage("completed", f"在问：{info['asked'][:200]}", "在下面输入框回答")

    if stop == "end_turn":
        summary = info["last_text"].split("\n")[0][:80]
        if idle >= CLOSEABLE_THRESHOLD:
            return _triage("closeable", f"已完成，空闲 {IDLE}。{summary}", "可以关闭")
        return _triage("completed", f"已完成，空闲 {IDLE}。{summary}", "建议 review")

    if stop == "tool_use":
        tool = info["last_tool"]
        if status == "busy":
            return _triage("working", f"正在执行 {tool}" if tool else "正在工作")
        return _triage("stalled", f"停在 {tool}，空闲 {IDLE}" if tool else f"中途停止，空闲 {IDLE}",
                       "需要用户介入")

    # Fallback
    if idle >= CLOSEABLE_THRESHOLD:
        return _triage("closeable", f"空闲 {IDLE}", "可以关闭")
    return _triage("completed" if idle >= IDLE_THRESHOLD else "working", f"空闲 {IDLE}")


def classify_idle(status: str, idle: int, task: str) -> dict:
    """Triage for a card with no Claude transcript to read (Codex, hmz): busy is
    working, otherwise the idle time decides, with `task` — what the session is
    on — after the reason. Returns the card's triage fields, as classify does."""
    if status == "busy":
        return _triage("working", "正在工作")
    tail = f"。{task}" if task else ""
    if idle >= CLOSEABLE_THRESHOLD:
        return _triage("closeable", f"空闲 {IDLE}{tail}", "可以关闭")
    if idle >= IDLE_THRESHOLD:
        return _triage("completed", f"已完成，空闲 {IDLE}{tail}", "建议 review")
    return _triage("completed", f"空闲 {IDLE}{tail}")


# What frees a card stuck on each kind of mount. Neither is a signal: a process
# asleep on the mount is past SIGKILL.
_MOUNT_FIX = {
    "NFS": "主机的 NFS 挂载要 root 修",
    "FUSE": "中止这个 FUSE 连接（/sys/fs/fuse/connections/<id>/abort）才放得出来，kill -9 没用",
}


def classify_mount_hung(stuck: list[tuple[float, str, str]]) -> dict:
    """Triage for a card whose process tree is asleep on a hung network mount
    (sessions.mount_hung, longest first). It outranks whatever the transcript or
    rollout says: nothing the session runs can move until the host's mount
    recovers, and nothing typed at its terminal changes that."""
    since, args, kind = stuck[0]
    many = f"（{len(stuck)} 个进程）" if len(stuck) > 1 else ""
    return _triage("stalled",
                   f"{kind} 挂住{many}，{time.strftime('%H:%M', time.localtime(since))} 起没动过。{args[:80]}",
                   _MOUNT_FIX[kind])


def _count(tasks: list) -> str:
    """"（N 件）" when there is more than one; the reason names only the first."""
    return f"（{len(tasks)} 件）" if len(tasks) > 1 else ""


def _what(task: dict) -> str:
    """One line naming a background task, for the card's reason."""
    return (task.get("description") or task.get("command") or "").split("\n")[0][:80]
