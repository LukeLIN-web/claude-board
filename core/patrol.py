"""Triage classifier: inspect each session's transcript to determine its state."""
from __future__ import annotations

import time
from pathlib import Path
from typing import Optional

from .transcripts import _blocks, _content, asked_in, memo_by_file, open_question, reversed_rows, timeline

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

# waiting_for of a card stuck on a screen that only a person at its terminal can
# finish (actions.gate_up), and the reason the card gives.
FIRST_RUN_SETUP = "first-run setup"
ACCOUNT_CHANGED = "account changed"
BY_HAND = {
    FIRST_RUN_SETUP: "停在 Claude 的首次启动向导（这台机器没登录 Claude 就会这样），去终端选主题并登录",
    ACCOUNT_CHANGED: "这台机器的 Claude 登录换了账号，去终端选这个会话用哪个（Esc 和光标停着的第一项都会退出会话）",
}

TRIAGE_PRIORITY = {
    "waiting_perm": 0,
    "asking": 0,
    "stalled": 1,
    "completed": 2,
    "working": 3,
    "closeable": 4,
}

def _triage(triage: str, reason: str) -> dict:
    """A card's triage fields."""
    return {"triage": triage, "triage_reason": reason}


def _asking(asked: str) -> dict:
    """Triage for a finished turn that put a question to the user."""
    return {**_triage("completed", f"在问：{asked[:200]}"), "awaiting_reply": True}


@memo_by_file
def _last_assistant_info(transcript_path: str) -> Optional[dict]:
    """stop_reason, the last tool called and the last thing said, off the last
    assistant turn; None without a transcript.

    Whether background work is in flight is not decided here: neither a
    `queue-operation` row (a `remove` says the queue drained) nor the words of
    the message tell. transcripts.extract_background_tasks does."""
    if not Path(transcript_path).exists():
        return None
    last = next((d for d in reversed_rows(transcript_path) if d.get("type") == "assistant"), {})
    blocks = _blocks(_content(last))
    said = next((t for c in reversed(blocks)
                 if c.get("type") == "text" and (t := (c.get("text") or "").strip())), "")
    return {
        "stop_reason": (last.get("message") or {}).get("stop_reason", ""),
        "last_text": said[:200],
        "last_tool": blocks[-1].get("name", "") if blocks and blocks[-1].get("type") == "tool_use" else "",
    }


def classify(window_dict: dict) -> dict:
    """Classify a window dict (from sessions.snapshot) into a triage state.

    Returns the card's triage/triage_reason fields.
    """
    status = window_dict.get("status", "unknown")
    idle = window_dict.get("idle_seconds", 0)
    transcript = window_dict.get("transcript_path")

    if status == "waiting":
        # Not waiting_perm: there is no Yes for that card's Quick Approve to press.
        if by_hand := BY_HAND.get(window_dict.get("waiting_for")):
            return _triage("stalled", by_hand)
        return _triage("waiting_perm", window_dict.get("waiting_for") or "等待授权")

    # Ahead of the busy shortcut: a session holding a finished task's undelivered
    # notification keeps reporting itself busy, and work that is done and unread
    # needs a person, not patience.
    stuck = [t for t in (window_dict.get("background_tasks") or [])
             if t.get("state") == "undelivered"
             and time.time() - (t.get("ts") or 0) >= DELIVERY_GRACE]
    if stuck:
        return _triage("stalled", f"后台任务已完成但通知没被取走{_count(stuck)}，去终端敲一下。{_what(stuck[0])}")

    if status == "busy" and idle < IDLE_THRESHOLD:
        return _triage("working", "正在工作")

    if status == "shell":
        return _triage("working", "shell 进程运行中")

    if not transcript:
        return _triage("closeable", "无 transcript 记录")

    # Async work still out: a backgrounded Bash, a persistent Monitor, a subagent.
    # app.py fills this in before classifying (transcripts.extract_background_tasks).
    # Ahead of the transcript read below, which this answer doesn't need.
    background = window_dict.get("background_tasks") or []
    if background:
        return _triage("working", f"有后台任务在执行{_count(background)}。{_what(background[0])}")

    info = _last_assistant_info(transcript)
    if not info:
        return _triage("closeable", "transcript 为空")

    stop = info["stop_reason"]

    if stop == "end_turn":
        # Not only the last reply: a question asked rounds ago is still open. The same
        # memoized read as the card's reply_cursor (app._claude_card).
        if question := open_question(timeline(transcript, limit=2000)):
            return _asking(asked_in(question["text"]))
        summary = info["last_text"].split("\n")[0][:80]
        if idle >= CLOSEABLE_THRESHOLD:
            return _triage("closeable", f"已完成，空闲 {IDLE}。{summary}")
        return _triage("completed", f"已完成，空闲 {IDLE}。{summary}")

    if stop == "tool_use":
        tool = info["last_tool"]
        if status == "busy":
            return _triage("working", f"正在执行 {tool}" if tool else "正在工作")
        return _triage("stalled", f"停在 {tool}，空闲 {IDLE}" if tool else f"中途停止，空闲 {IDLE}")

    # Fallback
    if idle >= CLOSEABLE_THRESHOLD:
        return _triage("closeable", f"空闲 {IDLE}")
    return _triage("completed" if idle >= IDLE_THRESHOLD else "working", f"空闲 {IDLE}")


def classify_idle(status: str, idle: int, task: str, events: list[dict] = ()) -> dict:
    """Triage for a card with no Claude transcript to read (Codex, hmz): busy is
    working, otherwise the idle time decides, with `task` — what the session is
    on — after the reason. A question still open in `events`, or in `task`, comes
    first. Returns the card's triage fields, as classify does."""
    if status == "busy":
        return _triage("working", "正在工作")
    question = open_question(events)
    if asked := asked_in(question["text"] if question else task):
        return _asking(asked)
    tail = f"。{task}" if task else ""
    if idle >= CLOSEABLE_THRESHOLD:
        return _triage("closeable", f"空闲 {IDLE}{tail}")
    if idle >= IDLE_THRESHOLD:
        return _triage("completed", f"已完成，空闲 {IDLE}{tail}")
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
                   f"{kind} 挂住{many}，{time.strftime('%H:%M', time.localtime(since))} 起没动过，{_MOUNT_FIX[kind]}。{args[:80]}")


def _count(tasks: list) -> str:
    """"（N 件）" when there is more than one; the reason names only the first."""
    return f"（{len(tasks)} 件）" if len(tasks) > 1 else ""


def _what(task: dict) -> str:
    """One line naming a background task, for the card's reason."""
    return (task.get("description") or task.get("command") or "").split("\n")[0][:80]
