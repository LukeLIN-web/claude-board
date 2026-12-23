"""Tail /tmp/claude-focus.log for live permission events."""
from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from .transcripts import memo_by_file, tail_raw_lines

FOCUS_LOG = Path("/tmp/claude-focus.log")

# Sample line (from notify.sh, a Claude Code notification hook):
# 2026-01-01 12:00:00 CST notify: project=my-project tty=/dev/ttys000 msg=Bash 需要授权
_LINE_RE = re.compile(r"notify:\s+project=\S+\s+tty=(?P<tty>\S*)\s+msg=(?P<msg>.+?)\s*$")


@dataclass
class PermEvent:
    msg: str


def pending_by_tty() -> dict[str, PermEvent]:
    """For each TTY, the most recent 'needs authorization' event seen.

    The session-level `status == "waiting"` is the source of truth for whether
    a window is *currently* blocked; this map just enriches the dashboard with
    the human-readable reason (the exact text the user saw in the toast).
    """
    return _pending_by_tty(FOCUS_LOG)


# The board asks on every 2 s refresh, and the log only changes when a toast
# fires. The result is shared: read-only.
@memo_by_file
def _pending_by_tty(log: Path) -> dict[str, PermEvent]:
    hits = filter(None, map(_LINE_RE.search, tail_raw_lines(log, 400)))
    return {m["tty"]: PermEvent(m["msg"].strip()) for m in list(hits)[-200:] if m["tty"]}
