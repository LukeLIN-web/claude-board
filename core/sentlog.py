"""Who sent each line the board typed into a session.

A line typed into a pane reaches the transcript as a user row like any other, so a
transcript cannot tell a person at the page from a script calling the API, nor either
from somebody typing at the terminal. The board is the one sender that knows, and says so
here: every line it sends is logged with `by`, and a timeline's user rows that match one
carry it (`extra.by`). A row with none was typed at the terminal.

`by` is what the sender named itself (the prompt body's `by`), else `api` for a request
carrying the bearer token and `web` for the page. A board forwarding a card's prompt to a
peer names it first, so the peer logs who sent it, not the board that passed it on.

A sender that types into a session on a timer says so with `every` (loop): the timer is
then the session's loop, as a `/loop` is a Claude session's.

One JSONL per session under ~/.claude/fleet_sentlog, the place of the board's other own
logs (btwlog); a disk failure only loses the label.
"""
from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from .promptqueue import norm
from .sessions import Window
from .textcap import LOOP_CHARS, cap_text
from .transcripts import _parse_ts, fold_by_file

_DIR = Path.home() / ".claude" / "fleet_sentlog"
# A sent line waits in the session's own queue while it is busy, so its row can come
# long after the send; one that never shows within this long is not matched.
_WINDOW_S = 24 * 3600


def _path(session_id: str) -> Path:
    return _DIR / f"{session_id.replace('/', '_')}.jsonl"


def record(session_id: Optional[str], text: str, by: str, ts: Optional[float] = None,
           every: float = 0) -> None:
    """Log that the board sent `text` to `session_id` for `by`. `ts` is taken before the
    keys go out, as promptqueue.record_sent's is. `every`: `by` sends again once the
    session is idle and that many seconds have passed (see loop)."""
    n = norm(text)
    if not session_id or not n:
        return
    row = {"ts": time.time() if ts is None else ts, "norm": n, "by": by}
    if every > 0:
        row["every"] = every
    try:
        _DIR.mkdir(parents=True, exist_ok=True)
        with _path(session_id).open("a") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
    except OSError:
        pass


def _sent(session_id: str) -> list[dict]:
    try:
        with _path(session_id).open() as f:
            return [json.loads(line) for line in f if line.strip()]
    except (OSError, ValueError):
        return []


def label(session_id: Optional[str], events: list[dict]) -> list[dict]:
    """`events` with `extra.by` on each typed user row the board sent: each send matches
    the first row of the same text at or after it, in send order. Labelled rows are
    copies, since the events may be a cache's."""
    sent = sorted(_sent(session_id), key=lambda s: s["ts"]) if session_id else []
    if not sent:
        return events
    out = list(events)
    rows = [i for i, e in enumerate(out)
            if e.get("kind") == "user_text" and not (e.get("extra") or {}).get("meta")]
    for s in sent:
        for i in rows:
            e = out[i]
            if s["ts"] - 2 <= _parse_ts(e.get("ts", "")) <= s["ts"] + _WINDOW_S and norm(e.get("text", "")) == s["norm"]:
                out[i] = {**e, "extra": {**(e.get("extra") or {}), "by": s["by"]}}
                rows.remove(i)
                break
    return out


# How far past due a timer's next line may run before it counts as stopped: the sender
# checks every couple of minutes, and a board restart holds a send back a little.
_TIMER_GRACE_S = 600


class _Timer:
    """The session's latest line sent with `every`."""

    def __init__(self) -> None:
        self.last: Optional[dict] = None

    def step(self, d: dict) -> None:
        if d.get("every"):
            self.last = d

    def result(self) -> Optional[dict]:
        return self.last


_timer = fold_by_file(_Timer)


def _cadence(every: float) -> str:
    m = max(1, round(every / 60))
    return f"每 {m // 60} 小时" if m % 60 == 0 else f"每 {m} 分钟"


def loop(w: Window, now: Optional[float] = None) -> Optional[dict]:
    """The line a sender outside session `w` types into it on a timer, as the banner a
    `/loop` gets (transcripts.session_loop): {text, ts, source, cadence, by}. Codex has no
    `/loop`, so a script there is the timer. None once the timer has stopped, which shows
    as a card idle past the timer's next line."""
    t = _timer(_path(w.session_id)) if w.session_id else None
    if not t:
        return None
    now = time.time() if now is None else now
    if w.status == "idle" and now - max(w.updated_at / 1000, t["ts"] + t["every"]) > _TIMER_GRACE_S:
        return None
    return {"text": cap_text(t["norm"], LOOP_CHARS),
            "ts": datetime.fromtimestamp(t["ts"], timezone.utc).isoformat(),
            "source": "sender", "by": t["by"], "cadence": _cadence(t["every"])}
