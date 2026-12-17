"""Claude Fleet — FastAPI app: dashboard backend + SSE."""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Callable

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import HTMLResponse
from pydantic import BaseModel
from sse_starlette.sse import EventSourceResponse

from core import actions, auth, btwcapture, btwlog, codex, gpus, history, hmz, memory, opencode, patrol, peers, perms, plans, promptqueue, search, sentlog, sessions, skills, transcripts, tmux, usage

HERE = Path(__file__).parent
STATIC_DIR = HERE / "static"


# ---------- shared in-memory state ----------

# What in a snapshot moves on every tick by itself. Each is left out of the
# watcher's decision to broadcast, or it would re-send the whole board every 2s
# with nothing on it having changed:
#   ts                    when the snapshot was built; the page never shows it.
#   windows[].idle_seconds, windows[].elapsed_s
#                         a card's idle time and a running hmz run's clock, in
#                         seconds as of the snapshot. The page shows each one
#                         advanced by its own clock since the snapshot arrived
#                         (liveSeconds in static/index.html), so a quiet card
#                         goes "3m ago", "4m ago"… without a push.
# Everything else counts, whatever it is called. So a value that grows with the
# clock must not be written into a card's text — "空闲 12m" in a reason would
# re-send the board once a minute per quiet card, every second for a fresh one —
# but go out as seconds in one of the fields above, the text holding a marker
# where the page puts it in (patrol.IDLE, hmz.ELAPSED). What the time decides
# stays on the server and does push: a card turning completed, stalled or
# closeable changes its triage, and the header counts with it.
_TICKING_SNAPSHOT = frozenset({"ts"})
_TICKING_CARD = frozenset({"idle_seconds", "elapsed_s"})


class State:
    def __init__(self) -> None:
        self.last_snapshot: dict = {"windows": [], "counts": {}, "ts": 0}
        # The local half of the snapshot above, served verbatim to a peer board
        # asking what *this* host is running (see api_windows). Kept rather than
        # recomputed: an aggregating peer polls every 2s, and enrichment walks
        # transcripts and scrapes panes.
        self.last_local_snapshot: dict = {"windows": [], "counts": {}, "ts": 0}
        self.last_signature: str = ""
        self.subscribers: set[asyncio.Queue] = set()

    def diff_signature(self, snap: dict) -> str:
        """Everything the page can draw from `snap`, as one string the watcher
        compares with the last one it broadcast.

        The whole snapshot rather than a list of the fields that matter: that
        list was kept by hand, and every field nobody remembered to add to it —
        the triage and its reason, the permission message, the current task,
        background tasks, the header counts — reached the page only once
        something that was on it changed too (a busy session going quiet sat on
        "working" until then). Only the ticking values above are left out, so a
        new field pushes when it changes without anyone listing it here."""
        view = {k: v for k, v in snap.items() if k not in _TICKING_SNAPSHOT}
        view["windows"] = [{k: v for k, v in w.items() if k not in _TICKING_CARD}
                           for w in snap["windows"]]
        # Sorted keys: the same content always reads the same, whatever order
        # the enrichment happened to set a card's fields in.
        return json.dumps(view, sort_keys=True)


state = State()

# The longest the event stream goes without sending anything. Each heartbeat
# says how old the snapshot is: a board stuck mid-refresh (a subprocess waiting
# on a slow disk, say) still answers every request and keeps the stream open,
# so without it the page would go on showing the last cards as current.
HEARTBEAT_S = 5.0


def _snapshot_age(snap: dict) -> float:
    """Seconds since `snap` was built, by this host's clock. Sent as a number
    of seconds, so neither a browser's clock nor a peer's has to agree with
    this one; 0 until the first snapshot exists."""
    ts = snap.get("ts") or 0
    return round(max(0.0, time.time() - ts / 1000), 1) if ts else 0.0


# Model labels read off a session's welcome banner, keyed by (pid, session id).
# The transcript is the primary source (it records what actually answered), but
# it only names a model on assistant rows: from a /clear — or a launch — until
# the session's next reply there is nothing in it to read, and the card's model
# readout would go blank on exactly the idle sessions you are deciding what to
# send next. The banner covers that gap, at the price of a capture-pane, which
# this cache keeps off the 2s poll: a banner never changes within one session id,
# and /clear starts a new one, so the next banner is picked up on its own.
_banner_models: dict[tuple[int, str], tuple[str, float]] = {}
# A miss is cached too — a session whose banner has scrolled away must not be
# re-scraped every tick — but only for a while: a pane caught mid-launch, before
# the banner is painted, has to get a second look or the card stays blank until
# the session first replies.
_BANNER_RETRY = 30.0


def _banner_model(w: dict) -> str:
    """The model `w`'s session prints in its welcome banner ("" if unreadable).

    Read from the live pane, so it only answers for a session still running in
    one; a dead or tmux-less window keeps its blank readout rather than borrowing
    a label from somewhere else.
    """
    pid = w.get("pid")
    if not isinstance(pid, int) or not w.get("alive") or not w.get("tty"):
        return ""
    # A `.slock` agent sub-session runs on its parent's tty, so the banner in
    # that pane is the parent's — and a sub-agent is routinely on a different
    # model. Its own transcript answers for it a turn later; until then the card
    # says nothing rather than the window above it.
    if w.get("hidden"):
        return ""
    key = (pid, w.get("session_id") or "")
    hit = _banner_models.get(key)
    if hit and (hit[0] or time.time() - hit[1] < _BANNER_RETRY):
        return hit[0]
    try:
        label = actions.pane_model(w["tty"])
    except Exception:
        label = ""  # scrape failures degrade to no readout, never to a guess
    _banner_models[key] = (label, time.time())
    return label


def _local_snapshot() -> dict:
    """This host's own cards, fully enriched. No peer traffic happens here."""
    snap = sessions.snapshot()
    perm_by_tty = perms.pending_by_tty()
    # Live Codex sessions arrive pre-enriched (codex transcripts have a different
    # shape than Claude's, so they can't go through the loop below). Shell-process
    # counts are platform-agnostic, so we fold their pids into the single ps walk.
    groups = (snap["windows"], codex.codex_window_dicts(), hmz.hmz_window_dicts())

    def pids(ws: list[dict]) -> list[int]:
        return [w["pid"] for w in ws if isinstance(w.get("pid"), int)]

    # Passive helpers belong to their parent workflow. Only suppress cards;
    # discovery, history and session-id lookup still include these sessions.
    passive = tmux.passive_ttys({w["pid"]: w.get("tty") for ws in groups for w in ws
                                 if isinstance(w.get("pid"), int)})
    snap["windows"], codex_windows, hmz_windows = (
        [w for w in ws if w.get("tty") not in passive] for ws in groups)
    every = snap["windows"] + codex_windows + hmz_windows
    shell_counts = sessions.shell_descendant_counts(pids(every))
    for w in every:
        w["shell_proc_count"] = shell_counts.get(w.get("pid"), 0)
    mount_hung = sessions.mount_hung(pids(every))
    for cw in codex_windows:
        # Codex's status line names the model + effort the session is on right
        # now, a /model pick included; the rollout label it arrives with only
        # says what the last turn ran on.
        live = actions.codex_pane_model(cw.get("tty"))
        if live:
            cw["model_label"] = live
            cw["model_source"] = "pane"
    for w in snap["windows"]:
        ev = perm_by_tty.get(w.get("tty"))
        w["permission_msg"] = ev.msg if ev else None
        tp = w.get("transcript_path")
        if tp:
            if not w.get("name"):
                first = history._extract_first_user_text(Path(tp))
                if first:
                    w["first_input"] = first[:100]
            w["current_task"] = transcripts.current_task_hint(tp)
            # The model that last *answered* — a board-driven switch only shows up
            # here once the session replies on the new model, which is the point:
            # the card can't claim a switch the session never actually made.
            w["model"] = transcripts.current_model(tp)
            act = transcripts.session_activity(tp)
            w["skills_used"], w["memory_ops"] = act["skills_used"], act["memory_ops"]
            # From the process's start: work launched before a /clear is still
            # out, in the transcripts the session cleared out of.
            w["background_tasks"] = transcripts.extract_background_tasks(
                tp, (w.get("started_at") or 0) / 1000)
            # A looping prompt is the one background thing a card can't show any
            # other way: it leaves no shell and no task row, so an unmarked card
            # just looks like a session talking to itself every half hour.
            w["loop"] = transcripts.session_loop(tp)
        else:
            w.update(current_task=None, model="", skills_used=[], memory_ops=[],
                     background_tasks=[], loop=None)
        w["model_label"] = transcripts.pretty_model(w["model"])
        w["model_source"] = "transcript" if w["model"] else ""
        if not w["model_label"]:
            banner = _banner_model(w)
            if banner:
                w["model_label"] = banner
                w["model_source"] = "banner"
        # Claude reports waitingFor="dialog open" for ANY open overlay — the
        # /goal panel included, which has nothing to answer and doesn't block
        # the agent. Only a verifiable picker in the pane earns the waiting
        # card (Quick Approve types "1" into the input box otherwise); when
        # the pane shows none, treat the session as busy. An unverifiable
        # pane (no tmux) keeps the conservative waiting card.
        if w.get("status") == "waiting" and w.get("waiting_for") == "dialog open":
            dlg = actions.pane_dialog(w.get("tty"))
            if dlg is not None and not dlg["menu"]:
                w["status"] = "busy"
                w["waiting_for"] = None
            elif dlg is not None and dlg["gate"]:
                # Name the dialog rather than leave the card on "dialog open":
                # a startup gate is answered by its own route (see
                # actions.answer_gate), and its card asks its own question.
                w["waiting_for"] = dlg["gate"]
        # After background_tasks, not before: that list is how patrol tells a
        # session waiting on background work from one waiting on a person.
        w.update(patrol.classify(w))
        w["reply_cursor"] = (transcripts.reply_cursor(sentlog.label(
            w.get("session_id"), transcripts.timeline(tp, limit=2000)))
                             if tp and w["triage"] in ("completed", "closeable") else "")
        # Queued prompts: reliable dashboard-sent items (reconciled against the
        # transcript) plus best-effort TUI-typed items scraped from the pane.
        # A queue only exists while the session is working, which also bounds
        # the extra capture. Real windows report "busy"; hidden `.slock` agent
        # sub-sessions never write a status field (it normalizes to "unknown"),
        # so gate those on being alive instead — their pid+tty still back both
        # the tracker and the pane scrape.
        pid = w.get("pid")
        status = w.get("status")
        if status == "idle" and isinstance(pid, int):
            promptqueue.clear(pid)  # a queue can't outlive an idle session
        if isinstance(pid, int) and (status == "busy" or (w.get("hidden") and w.get("alive"))):
            dash = promptqueue.pending(pid, tp)
            queued = [{"text": t, "source": "dashboard"} for t in dash]
            seen = {promptqueue.norm(t) for t in dash}
            try:
                for t in actions.get_pane_queue(w.get("tty")):
                    nt = promptqueue.norm(t)
                    if nt and nt not in seen:
                        seen.add(nt)
                        queued.append({"text": t, "source": "tui"})
            except Exception:
                pass  # scrape failures degrade to dashboard-only
            w["queued"] = queued
        else:
            w["queued"] = []
        # The you-should-know plugin's suggestion lives only above the input
        # box, so the card shows it while it is up there and not after.
        w["tip"] = actions.get_pane_tip(w.get("tty")) if w.get("alive") else None
        # /btw asides never reach the transcript, so scrape the ephemeral overlay
        # from the pane (best-effort, only while it is on-screen) and latch it to
        # disk. The overlay can be open whether the session is busy or idle, so
        # this isn't gated on the queue's condition. w["btw"] shows the latest archived aside
        # and persists after the overlay is dismissed.
        sid = w.get("session_id")
        pending_q = None
        if isinstance(pid, int) and w.get("tty") and sid:
            # A long answer only shows a slice in the overlay window; recovering the
            # rest means scrolling the pane, so this gates on a cheap top-slice
            # scrape and does the slow scroll-stitch off-thread (core.btwcapture).
            pending_q = btwcapture.maybe_capture(w["tty"], sid)
        w["btw"] = btwlog.latest(sid) if sid else None
        if pending_q is not None:
            # An aside whose answer is still generating: show it live so /btw
            # never looks dead while it works (nothing is archived yet).
            w["btw"] = {"question": pending_q, "answer": "", "pending": True}
    # Over every platform's card, after each has its own triage: a process tree
    # asleep on a hung network mount can't move whatever its transcript says.
    for w in every:
        stuck = mount_hung.get(w.get("pid"))
        if stuck:
            w.update(patrol.classify_mount_hung(stuck))
    # Drop cached banners for pids that are gone, so the cache tracks the board
    # instead of growing an entry per session for the life of the process.
    live = {w.get("pid") for w in snap["windows"]}
    for key in [k for k in _banner_models if k[0] not in live]:
        del _banner_models[key]
    # Merge live Codex and hmz windows in, then address every card. `key` — not pid — is
    # what the UI and the action routes carry: once a peer host's cards sit in
    # the same list, pids alone collide (see core/peers.py).
    snap["windows"].extend(codex_windows + hmz_windows)
    label = peers.local_label()
    for w in snap["windows"]:
        w["host"] = label
        w["key"] = str(w.get("pid"))
    snap["host"] = label
    snap["gpus"] = gpus.local(label)
    # Capability flag for the UI to gate the tmux-backed controls. `available()`
    # is cached, so this does not spawn a tmux subprocess on every 2s poll.
    snap["tmux_available"] = tmux.available()
    _finalize_snapshot(snap)
    return snap


def _finalize_snapshot(snap: dict) -> None:
    """Recompute the header counts over every visible (non-hidden) window, put
    the cards in display order and name the card behind each GPU process. Counts go by `triage`, not the raw `status`:
    the header chips filter cards on triage, so a session stuck at status=busy
    but idle past the threshold (triage=completed) must land in the idle tally —
    otherwise it inflates "busy" yet vanishes when you click the busy filter.

    Run over the merged list too, so a peer's cards are counted and ordered
    beside the local ones instead of being appended after them."""
    visible = [w for w in snap["windows"] if not w.get("hidden")]
    busy = [w for w in visible if w.get("triage") == "working"]
    # Waiting on a person: a prompt to approve, or a question to answer.
    waiting = [w for w in visible if w.get("triage") in ("waiting_perm", "asking")]
    snap["counts"] = {
        "total": len(visible),
        "busy": len(busy),
        "waiting": len(waiting),
        "idle": len(visible) - len(busy) - len(waiting),
    }
    # Sort by triage priority (most urgent first), then by idle time.
    snap["windows"].sort(key=lambda w: (
        patrol.TRIAGE_PRIORITY.get(w.get("triage", ""), 99),
        -w.get("updated_at", 0),
    ))
    gpus.attach(snap)


def _enriched_snapshot() -> dict:
    """The board's view: this host's cards plus every peer's, in one list.

    Peer cards come from core.peers' cache, which a background thread refills —
    nothing here waits on the network, so a wedged peer costs its own cards
    going stale and nothing else."""
    local = _local_snapshot()
    # Who reads this board as a peer (peers.POLLED BY): a host that is only
    # someone's peer shows its own cards, and says where the fleet view is.
    local["polled_by"] = peers.polled_by()
    state.last_local_snapshot = local
    if not peers.enabled():
        return local
    # Shallow copy with a fresh window list: the local snapshot is handed to
    # peers verbatim and must not grow their cards back into it.
    merged = dict(local)
    remote = peers.remote_windows()
    merged["windows"] = list(local["windows"]) + remote
    merged["gpus"] = local["gpus"] + peers.remote_gpus()
    merged["peers"] = peers.status()
    # The machine the new-session picker starts on, when not this board's own.
    merged["spawn_host"] = os.environ.get("FLEET_SPAWN_HOST", "").strip()
    # The UI gates the tmux controls on one flag. A card whose own host has no
    # tmux still gets buttons; pressing one returns that host's error, which is
    # a clearer answer than a control that silently isn't there.
    merged["tmux_available"] = bool(local.get("tmux_available")) or any(
        p.get("online") for p in merged["peers"]
    )
    _finalize_snapshot(merged)
    return merged


async def _watcher() -> None:
    """Poll sessions every 2s; broadcast deltas to SSE subscribers."""
    while True:
        try:
            # Off the event loop: building a snapshot parses transcripts and
            # runs tmux/ps subprocesses, and doing that on the loop stalls every
            # SSE stream and request (the login page included) for as long as
            # it takes. Comparing and broadcasting stay here, on the loop that
            # owns the subscriber queues.
            snap = await asyncio.to_thread(_enriched_snapshot)
            sig = state.diff_signature(snap)
            state.last_snapshot = snap
            if sig != state.last_signature:
                state.last_signature = sig
                payload = json.dumps(snap)
                for q in list(state.subscribers):
                    try:
                        q.put_nowait(payload)
                    except asyncio.QueueFull:
                        # Each event is a complete snapshot. A slow reader only
                        # needs the latest one, and must stay subscribed: dropping
                        # it here leaves a live heartbeat stream with frozen cards.
                        q.get_nowait()
                        q.put_nowait(payload)
        except Exception as e:
            print(f"[watcher] error: {e}")
        await asyncio.sleep(2)


@asynccontextmanager
async def lifespan(app: FastAPI):
    peers.start()
    gpus.start()
    task = asyncio.create_task(_watcher())
    try:
        yield
    finally:
        task.cancel()


app = FastAPI(title="Claude Fleet", lifespan=lifespan)

# The password gate, if .env.local sets FLEET_AUTH_PASSWORD. This registers the
# login routes and wraps the whole ASGI app, so every route below — and every
# route added later — is behind it by construction. See core/auth.py for why
# there is no loopback exemption. With no password set it is a pass-through and
# the board behaves exactly as it always has on 127.0.0.1; scripts/cf-tunnel.sh
# is the piece that refuses to publish an ungated board.
auth.install(app)


# ---------- routes ----------

@app.get("/", response_class=HTMLResponse)
def index() -> HTMLResponse:
    html = (STATIC_DIR / "index.html").read_text()
    html = _apply_instance_label(html)
    # The UI is a single hand-edited HTML file with no asset versioning, so tell
    # the browser to always revalidate — otherwise a stale cached copy hides new
    # features (e.g. the permission / question controls) until a hard refresh.
    return HTMLResponse(html, headers={"Cache-Control": "no-cache, must-revalidate"})


def _apply_instance_label(html: str) -> str:
    """Stamp a per-host label into the tab title and header so multiple
    dashboards are tellable apart. Defaults to the host IP's last octet
    (e.g. "60"); CLAUDE_FLEET_LABEL overrides it. No label resolved ⇒ HTML is
    returned unchanged. Same label the cards carry as `host` (core/peers.py), so
    the header badge and a local card's badge always agree."""
    label = peers.local_label()
    if not label:
        return html
    html = html.replace(
        "<title>Claude Fleet</title>",
        f"<title>Claude Fleet · {label}</title>",
    )
    html = html.replace(
        "Claude Fleet</h1>",
        'Claude Fleet <span class="text-xs font-normal align-middle bg-slate-200'
        ' text-slate-700 px-1.5 rounded-full">' + label + "</span></h1>",
    )
    return html


@app.get("/api/windows")
def api_windows(request: Request, response: Response) -> dict:
    # A peer board asking what *this* host is running gets the local half only.
    # Without this, two boards configured as each other's peer would each serve
    # the other its own cards back and the page would show every session twice.
    # Built here only until the watcher has built one (ts 0) — not whenever the
    # list is empty, which on a host with no sessions is every poll.
    #
    # Both answers say how old the snapshot is (see HEARTBEAT_S). A peer gets it
    # in the body, which it parses (peers._poll_once); the page in a header,
    # because it skips a body identical to the one it last drew
    # (_applySnapshotText) and a field that grows by the second would make
    # every poll a redraw.
    #
    # A board reading this one as its upstream (peers.VIEW_HEADER) gets the
    # fleet instead: the local half plus the direct peers' cards.
    if request.headers.get(peers.PEER_HEADER):
        peers.note_polled_by(request.headers.get(peers.FROM_HEADER) or "")
        if not state.last_local_snapshot["ts"]:
            state.last_local_snapshot = _local_snapshot()
        local = state.last_local_snapshot
        answer = peers.fleet_view(local) if request.headers.get(peers.VIEW_HEADER) else local
        return {**answer, "age": _snapshot_age(local)}
    if not state.last_snapshot["ts"]:
        state.last_snapshot = _enriched_snapshot()
    response.headers["X-Snapshot-Age"] = str(_snapshot_age(state.last_snapshot))
    return state.last_snapshot


def _on_card(key: str, method: str, tail: str, local: Callable, body: BaseModel | None = None):
    """Run a per-card route where the card lives. A peer's card is forwarded to
    that board as `/api/windows/<pid>/<tail>` with the request body untouched;
    a local one is resolved to its window and handed to `local(w, pid)`.

    A malformed key is a 404, the same answer an unknown pid gets — and a hidden
    session's: `find_window` honors the CLAUDE_FLEET_CWD_INCLUDE/EXCLUDE filter,
    so no action reaches a session the board doesn't show."""
    try:
        host, pid = peers.split_key(key)
    except ValueError:
        raise HTTPException(404, "window not found")
    if host:
        return peers.forward_card(host, pid, method, tail,
                                  body.model_dump() if body is not None else None)
    w = sessions.find_window(pid)
    if not w:
        raise HTTPException(404, "window not found")
    return local(w, pid)


def _claude_panels(tp: str) -> dict:
    """What a Claude transcript pins beside its timeline — on a live card's
    panel and an archived session's alike."""
    if not tp:
        return {"skills_used": [], "skill_contents": {}, "memory_ops": [], "plan_history": [],
                "goal": None, "loop": None, "context": None}
    act = transcripts.session_activity(tp)
    used = transcripts.context_used(tp)
    return {
        "skills_used": act["skills_used"],
        "skill_contents": act["skill_contents"],
        "memory_ops": act["memory_ops"],
        "plan_history": transcripts.extract_plan_history(tp),
        # The session's standing goal, pinned above the timeline so it stays put
        # while the events that stated it scroll away.
        "goal": transcripts.session_goal(tp),
        # The /loop prompt this session keeps re-running, pinned for the same
        # reason — and because it explains turns arriving that nobody just sent.
        "loop": transcripts.session_loop(tp),
        # How full the session's context is, as of its latest reply.
        "context": {"used": used, "window": sessions.claude_context_window()} if used else None,
    }


@app.get("/api/windows/{key}/timeline")
def api_timeline(key: str, limit: int = 2000) -> dict:
    return _on_card(key, "GET", f"timeline?limit={limit}",
                    lambda w, pid: _timeline(w, pid, limit))


def _timeline(w, pid: int, limit: int) -> dict:
    """A local card's timeline panel: its events and what is pinned above them."""
    out = {
        "pid": pid,
        "session_id": w.session_id,
        "project_name": w.project_name,
        "platform": w.platform,
        # Defaults for platforms without Claude's recap, /loop, and menus.
        # Codex supplies its own native goal below.
        **_claude_panels(""),
        "menu": None,
    }
    if w.platform == "codex":
        tl = {**out, **codex.live_timeline(w, limit)}
    elif w.platform == "hmz":
        tl = {**out, **hmz.live_timeline(w, limit)}
    else:
        tp = w.transcript_path or ""
        events = transcripts.timeline(tp, limit=limit) if tp else []
        # Merge in /btw asides — they live only in the fleet's archive (never the
        # transcript). Re-sort by timestamp so they interleave with real turns;
        # only sort when there is something to merge, to avoid perturbing the
        # transcript's own ordering otherwise.
        btw_evs = btwlog.timeline_events(w.session_id) if w.session_id else []
        if btw_evs:
            events = sorted(events + btw_evs,
                            key=lambda e: transcripts._parse_ts(e.get("ts", "")))[-limit:]
        tl = {
            **out,
            "events": events,
            **_claude_panels(tp),
            # Live interactive menu (AskUserQuestion / permission prompt) parsed from
            # the tmux pane — the transcript doesn't record it until it's resolved.
            "menu": actions.get_pane_menu(w),
        }
    # Who sent each line the board typed in; a line without one was typed at the terminal.
    tl["events"] = sentlog.label(w.session_id, tl.get("events") or [])
    tl["reply_cursor"] = transcripts.reply_cursor(tl["events"])
    return tl


@app.get("/api/windows/{key}/plan")
def api_plan(key: str) -> dict:
    return _on_card(key, "GET", "plan", lambda w, pid: {
        "pid": pid, "plan": plans.plan_for_session(w.name, w.transcript_path)})


@app.get("/api/search")
def api_search(q: str, limit: int = 60) -> dict:
    if not q.strip():
        return {"hits": [], "q": q}
    try:
        return {"hits": search.search(q, limit=limit), "q": q}
    except subprocess.TimeoutExpired:
        return {"hits": [], "q": q, "error": f"search ran past {search._TIMEOUT}s"}
    except OSError as e:
        return {"hits": [], "q": q, "error": str(e)}


@app.post("/api/windows/{key}/focus")
def api_focus(key: str) -> dict:
    return _on_card(key, "POST", "focus", lambda w, pid: (
        actions.focus_terminal(w.tty) if w.tty
        else {"ok": False, "error": "no tty available for this pid"}))


def _on_host(body: BaseModel, path: str, local: Callable[[], dict]) -> dict:
    """Run a route that names a `host` on the board that runs that host
    (peers.forward_host). Anything else — empty, or this host's own label — runs here."""
    if peers.is_peer(body.host):
        return peers.forward_host(body.host, path, body.model_dump())
    return local()


class CreateBody(BaseModel):
    cwd: str
    platform: str = "claude"  # "claude" | "codex" | "hmz"
    # Which board runs the spawn. Empty (or this host's own label) means here;
    # a configured peer label spawns on that machine, in that machine's paths.
    host: str = ""
    # More arguments for the claude command line (platform "claude" only), e.g.
    # ["--autocompact", "180000"] for a card that should compact sooner.
    args: list[str] = []


class PromptBody(BaseModel):
    text: str
    # Who is sending it, shown on the line in the timeline (core/sentlog.py). A script
    # names itself; left out, the request says: `api` with the bearer token, else `web`.
    by: str = ""
    # Seconds until the sender types into the session again, for one on a timer (sentlog.loop).
    every: float = 0


@app.post("/api/windows/create")
def api_window_create(body: CreateBody) -> dict:
    def create() -> dict:
        if not sessions._cwd_visible(body.cwd):
            raise HTTPException(403, "cwd is hidden by the dashboard filter")
        return actions.create_session(body.cwd, body.platform, body.args)
    return _on_host(body, "/api/windows/create", create)


class SpawnDirsBody(BaseModel):
    paths: list[str]
    host: str = ""


@app.post("/api/spawn-dirs")
def api_spawn_dirs(body: SpawnDirsBody) -> dict:
    """The subset of `paths` a spawn on `host` would accept: directories that
    exist there and pass that board's cwd filter — the same two checks
    api_window_create makes. Lets the New session picker offer the directories
    other machines' cards are in, without offering one that only exists on them
    (a host-local /home path, say)."""
    return _on_host(body, "/api/spawn-dirs", lambda: {"ok": True, "paths": [
        p for p in body.paths[:200]
        if sessions._cwd_visible(p) and os.path.isdir(os.path.expanduser(p))]})


class UsageBody(BaseModel):
    host: str = ""
    cli: str = "claude"


@app.post("/api/usage")
def api_usage(body: UsageBody) -> dict:
    """`cli`'s plan usage on `host`, Claude's or Codex's: how much of each limit
    is gone and when it resets (core/usage.py). Each machine has its own login,
    so a peer's is read by the peer's board."""
    return _on_host(body, "/api/usage", lambda: usage.read_usage(body.cli))


def _send_recorded(w, pid: int, text: str, by: str = "web", every: float = 0) -> dict:
    """Type `text` into window `w`'s session and, if that worked, record it as
    sent from the dashboard — what the card's Queued list is built from
    (promptqueue) — and for whom (sentlog)."""
    text = actions.prompt_text(text)
    # Stamp the send time before the keystrokes: send_prompt types, verifies the
    # composer and verifies the submit, which takes long enough that Claude's own
    # transcript row for the prompt can predate a post-send stamp (see record_sent).
    sent_at = time.time()
    r = actions.send_prompt(w, text)
    if r.get("ok"):
        promptqueue.record_sent(pid, text, ts=sent_at)
        sentlog.record(w.session_id, text, by, ts=sent_at, every=every)
    return r


@app.post("/api/windows/{key}/prompt")
def api_window_prompt(key: str, body: PromptBody, request: Request) -> dict:
    # Named before a peer's card is forwarded: the peer sees this board's token, not
    # the page or script that sent it.
    body.by = body.by or ("api" if request.headers.get("authorization") else "web")
    return _on_card(key, "POST", "prompt",
                    lambda w, pid: _send_recorded(w, pid, body.text, body.by, body.every), body)


@app.post("/api/windows/{key}/clear")
def api_window_clear(key: str) -> dict:
    """Send /clear and blank the card's pre-clear preview.

    Claude, Codex and hmz all have /clear. Claude starts a fresh transcript so
    its card empties on its own, but Codex's /clear leaves the rollout JSONL
    intact, and hmz's clears only its screen — so we also stamp a per-pid clear
    time that hides older events from the card and timeline (see
    codex.mark_cleared, hmz.cleared_at_ms)."""
    def clear(w, pid: int) -> dict:
        r = _send_recorded(w, pid, "/clear")
        if r.get("ok"):
            codex.mark_cleared(pid)
        return r
    return _on_card(key, "POST", "clear", clear)


class ModelBody(BaseModel):
    model: str = ""   # Claude: a /model dialog family ("opus", "sonnet", …); Codex: a model name
    effort: str = ""  # Codex only: low | medium | high | xhigh


@app.post("/api/windows/{key}/model")
def api_window_model(key: str, body: ModelBody) -> dict:
    """Switch this session's model (Claude: for the running session only).

    Not a plain `/model <alias>` prompt: that form also saves the pick as the
    user's default for new sessions. actions.switch_model drives the dialog and
    commits with "s" instead (see its docstring). A Codex card goes through its
    two-step picker with `model` and/or `effort`, committed with its "s" key too
    where it has one; `session_only` in the answer says whether it did, and when
    not, the pick also rewrote ~/.codex/config.toml."""
    return _on_card(key, "POST", "model",
                    lambda w, pid: actions.switch_model(w, body.model, body.effort), body)


class PermissionBody(BaseModel):
    choice: str  # approve | approve_always | deny


@app.post("/api/windows/{key}/permission")
def api_window_permission(key: str, body: PermissionBody) -> dict:
    return _on_card(key, "POST", "permission",
                    lambda w, pid: actions.respond_permission(w, body.choice), body)


class MenuKeysBody(BaseModel):
    keys: list[str]  # e.g. ["2"], ["Enter"], ["Escape"]


@app.post("/api/windows/{key}/keys")
def api_window_keys(key: str, body: MenuKeysBody) -> dict:
    return _on_card(key, "POST", "keys",
                    lambda w, pid: actions.send_menu_keys(w, body.keys), body)


@app.post("/api/windows/{key}/close")
def api_close(key: str) -> dict:
    return _on_card(key, "POST", "close", lambda w, pid: actions.close_session(w))


class BtwDismissBody(BaseModel):
    id: int  # btwlog entry id (w["btw"].id on the card)


@app.post("/api/windows/{key}/btw/dismiss")
def api_btw_dismiss(key: str, body: BtwDismissBody) -> dict:
    """Hide the card's archived /btw aside. Card-state only: the aside stays in
    the archive and the timeline (that's history), it just stops occupying the
    card."""
    def dismiss(w, pid: int) -> dict:
        if not w.session_id:
            return {"ok": False, "error": "window has no session id"}
        if not btwlog.dismiss(w.session_id, body.id):
            return {"ok": False, "error": "aside not found"}
        return {"ok": True}
    return _on_card(key, "POST", "btw/dismiss", dismiss, body)


@app.get("/api/locate/{session_id}")
def api_locate(session_id: str) -> dict:
    """Reverse lookup: session id (or unique >=8-char prefix) → tmux pane.

    External tools that hold a session id — overseer skills, scripts, humans
    reading a transcript filename — use this to find where the session lives
    instead of reverse-engineering pane contents."""
    w = sessions.find_window_by_session(session_id)
    if not w:
        raise HTTPException(404, "no session matches that id")
    pane = tmux.pane_for_tty(w.tty) if w.tty else None
    return {
        "window": w.to_dict(),
        "tmux_pane": pane,
        "tmux_target": tmux.pane_target(pane) if pane else None,
    }


@app.get("/api/history")
def api_history(q: str = "", page: int = 1, limit: int = 30) -> dict:
    return history.list_sessions(q=q or None, page=page, limit=limit)


@app.get("/api/history/{session_id}/timeline")
def api_history_timeline(session_id: str, limit: int = 2000) -> dict:
    # Claude Code transcripts — none at all on a host that runs only Codex or
    # OpenCode, where there is no projects/ dir to list.
    projects = sessions.PROJECTS_DIR
    for proj_dir in (projects.iterdir() if projects.is_dir() else ()):
        f = proj_dir / f"{session_id}.jsonl"
        if f.exists():
            if not sessions.transcript_visible(f):
                raise HTTPException(404, "session not found")
            fp = str(f)
            events = transcripts.timeline(fp, limit=limit)
            # The pinned panels too: what the session was for is still worth
            # reading in the archive.
            return {
                "session_id": session_id, "project_slug": proj_dir.name,
                "events": events, "platform": "claude",
                **_claude_panels(fp),
            }
    # Codex rollouts, judged like Claude's on the cwd they record.
    f = codex.find_rollout(session_id)
    if f:
        if not sessions.transcript_visible(f):
            raise HTTPException(404, "session not found")
        events = codex.codex_timeline(str(f), limit=limit)
        activity = codex.extract_codex_session_activity(f)
        thread_id = (codex._parse_session_meta(f) or {}).get("id", session_id)
        return {
            "session_id": session_id, "project_slug": "codex",
            "events": events, "platform": "codex",
            "skills_used": activity["skills_used"],
            "memory_ops": activity["memory_ops"],
            "goal": codex.session_goal(thread_id),
            "context": codex.context_used(f),
        }
    # OpenCode sessions (SQLite), judged on the directory the session records.
    try:
        directory = opencode.session_directory(session_id)
        events = (opencode.opencode_timeline(session_id, limit=limit)
                  if directory is not None and sessions._cwd_visible(directory) else [])
    except Exception:
        events = []
    if events:
        return {"session_id": session_id, "project_slug": "opencode", "events": events, "platform": "opencode"}
    raise HTTPException(404, "transcript not found")


def _relaunch(session_id: str, fork: bool) -> dict:
    """Open history session `session_id` again in the directory it ran in (home
    if the index has none) — under a new id with `fork`. Answers the "resume
    from summary?" picker a large/old session parks on (see
    actions.resume_claude), so the card isn't left stuck on a menu."""
    s = history.get(session_id)
    if s is None:
        return {"ok": False, "error": "session not found in index"}
    cwd = s.project or str(Path.home())
    r = actions.resume_claude(cwd, session_id, fork=fork)
    r.update({"action": "forked" if fork else "resumed", "session_id": session_id, "cwd": cwd})
    return r


@app.post("/api/history/{session_id}/resume")
def api_history_resume(session_id: str) -> dict:
    # If the session is alive, focus it instead of opening a new window.
    w = sessions.find_window_by_session(session_id)
    if w and w.alive and w.tty:
        result = actions.focus_terminal(w.tty)
        return {"ok": result.get("ok", False), "action": "focused", "session_id": session_id, "pid": w.pid}
    return _relaunch(session_id, fork=False)


@app.post("/api/history/{session_id}/fork")
def api_history_fork(session_id: str) -> dict:
    return _relaunch(session_id, fork=True)


@app.get("/api/skills/{name}/sessions")
def api_skill_sessions(name: str) -> dict:
    """Reverse lookup: which sessions touched this skill, with per-session counts."""
    return history.sessions_touching(name, "skill_breakdown", history.SKILL_KINDS)


@app.get("/api/memory/{name}/sessions")
def api_memory_sessions(name: str) -> dict:
    """Reverse lookup: which sessions read/wrote this memory."""
    return history.sessions_touching(name, "memory_breakdown", history.MEMORY_KINDS)


@app.get("/api/memory/{name}")
def api_memory_detail(name: str) -> dict:
    d = memory.memory_detail(name)
    if not d:
        raise HTTPException(404, "memory not found")
    return d


@app.get("/api/skills")
def api_skills() -> dict:
    session_count, activity = history.skill_totals()
    all_skills = skills.list_all_skills()
    for s in all_skills:
        name = s["name"]
        n = {field: c[name] for field, c in activity.items()}
        s["session_count"] = session_count[name]
        s["invoke_count"] = n["invoke"]
        s["reads"] = n["reads"]
        s["writes"] = n["writes"]
        s["bash_refs"] = n["bash_refs"]
        s["total_activity"] = sum(n.values())
    all_skills.sort(key=lambda s: (-s["total_activity"], -s["invoke_count"], s["name"]))
    return {"skills": all_skills}


@app.get("/api/memory")
def api_memory(project: str | None = None) -> dict:
    reads, writes = history.memory_session_counts()
    result = memory.list_memories(project_slug=project)
    for group_mems in result.get("groups", {}).values():
        for m in group_mems:
            stem = m.get("file_stem", m["name"])
            m["read_sessions"] = reads[stem]
            m["write_sessions"] = writes[stem]
    return result


@app.get("/api/events")
async def api_events(request: Request) -> EventSourceResponse:
    queue: asyncio.Queue = asyncio.Queue(maxsize=1)
    state.subscribers.add(queue)

    def heartbeat() -> dict:
        return {"event": "heartbeat",
                "data": json.dumps({"age": _snapshot_age(state.last_snapshot)})}

    async def event_gen():
        # Send the current snapshot once immediately, and how old it is: it can
        # be minutes old on a board stuck mid-refresh. Every later snapshot is
        # sent as soon as it is built, so it needs no age of its own.
        yield {"event": "snapshot", "data": json.dumps(state.last_snapshot)}
        yield heartbeat()
        try:
            while True:
                if await request.is_disconnected():
                    break
                try:
                    payload = await asyncio.wait_for(queue.get(), timeout=HEARTBEAT_S)
                    yield {"event": "snapshot", "data": payload}
                except asyncio.TimeoutError:
                    yield heartbeat()
        finally:
            state.subscribers.discard(queue)

    return EventSourceResponse(event_gen())
