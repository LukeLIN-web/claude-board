"""Launch a GPU job that WAITS for a free card instead of stalling or failing.

On shared GPU boxes every card is often fully allocated. Rather than ask a
human which card to use (or crash on OOM), wrap the job: poll every N minutes
until enough cards have enough free VRAM, claim them, pin the job to them via
``CUDA_VISIBLE_DEVICES``, then exec the job in gpu_wait's place. With a max-wait
backstop so it never hangs forever.

Cards are named by **CUDA ordinal** everywhere — the pin, the claim lock,
``--exclude`` and ``release``. On boxes with a CUDA-invisible card the CUDA
ordinal differs from the nvidia-smi index, and using the smi index would send
the job to a different card than the one measured; see ``query_free_mb``.

This is the time-based "recheck every 20 min" behaviour a settings.json hook can
NOT express (hooks fire on events, not on a timer) — a poller is the right tool.

Usage::

  python scripts/gpu_wait.py --need-gb 40 --num-gpus 2 --interval-min 2 --timeout-min 1440 \\
      -- bash run_eval.sh
  python scripts/gpu_wait.py --need-gb 12 --slots 3 -- python sim.py   # up to 3 such jobs share a card
  python scripts/gpu_wait.py --race /shared/runs/x/race -- bash run.sh   # started on several boxes: the first to claim runs it
  python scripts/gpu_wait.py release <job pid> 3 4   # once the job has stopped its processes on CUDA 3 and 4

The wrapped command (everything after ``--``) runs with ``CUDA_VISIBLE_DEVICES``
set to the chosen cards. ``--exclude 3,6`` keeps named cards off-limits; a card
with uncorrectable ECC errors is off-limits the same way (see ``ecc_bad_gpus``).
``--hold`` keeps the claimed cards from looking idle to people who do not use
gpu_wait, for a job that starts every GPU process through ``gpu_hold.py use``
(see gpu_hold.py). Run under a launch of ``gpu_busy.py register`` (it inherited
the registration's lock fd), it records there the cards it claimed, and the launch
stops queuing (see gpu_busy.py). Call gpu_wait, gpu_busy and gpu_hold from one
copy: each reads what the others write.

With ``--ahead``, gpu_wait takes its launch's turn (gpu_busy.py): before every claim
it asks ``gpu_busy.turn`` and claims nothing while a launch registered before its own,
that may take its cards, still waits for them; it looks again every ``WAKE_S``. A
launch waiting in line with nothing ahead (registered, not claimed yet) that needs
several cards (``--num-gpus``, a card of its own each) keeps each card it claims
while it waits for the rest, instead of claiming all at once or none: those cards
are claimed, so no other gpu_wait takes them, and one with nothing on it gets a
ballast (gpu_hold.py) so it does not look idle to those who do not use gpu_wait.
Once it has them all it drops the ballasts and checks that each card's free VRAM
has come back to ``--need-gb`` within ``RETRY_S``; a card whose has not is let go
and waited for again. It lets every card go as soon as a launch stands ahead of it,
or its launch has claimed through another gpu_wait. Should the cards it keeps not
grow for ``KEEP_S``, it lets them go and claims all at once or none from then on: a
job that holds cards while it waits for one this launch keeps (a gpu_wait inside a
running job) would otherwise wait on it until one of them times out; a gpu_wait
inside a running job runs without ``--ahead``, which would put it behind every
launch that waits. Run one waiter per launch: two waiters of one launch waiting at
once both stand at its head.
Outside a launch, ``--ahead`` waits until no launch waits for cards, as
``gpu_busy.py ahead`` does, then claims all its cards at once or none; without
``--ahead`` gpu_wait claims that way whoever waits.

``--race DIR`` starts one job from gpu_waits on several boxes: the first one to
claim makes ``DIR/won`` (an atomic mkdir, on a file system every box shares) and
runs the job; the others let go of their cards and exit ``RACE_LOST``, at once if
they already claimed, else as soon as they see ``DIR/won``. To race again, remove
``DIR/won``.

A claim is an exclusive flock on a claim lock in ``LOCK_DIR`` (box-local: flock
on NFS is a lie), taken and held by the claim's holder, a ``gpu_wait.py claim``
process in a session of its own that carries the job's command, environment and
cwd, so whoever looks the lock's holder up in /proc/locks sees whose job it is.
The holder writes ``pid=<its pid> [slots=<K> need=<MiB>] <the job's command>`` into the lock
(``note``). The holders of a job read one pipe whose write end the job inherits
on fd 10: a holder lets go once no process holds that end, so a job whose top
process was killed while children that inherited fd 10 still run (children
started with Python subprocess's default close_fds=True do not) keeps its cards,
and a job that is gone leaves no claim behind. A job that closes fd 10 (closes every fd above 2,
or redirects onto 10 by number) lets go of its cards at once, while it still
runs on them. Whatever gpu_wait itself inherited (a gpu_busy
registration among them) the holders keep while the job runs; the job gets the
pipe and nothing else. Foreign (non-gpu_wait) processes bypass the locks
entirely; the post-claim free-VRAM recheck narrows that race but nothing can
eliminate a non-cooperative racer.

A card has one claim lock per slot: ``gpu<k>.lock`` (slot 0, the whole-card
lock) and ``gpu<k>.s<s>.lock`` for slot s > 0. A job alone on its cards (the
default, ``--slots 1``) takes slot 0, and only while no other slot of the card is
held. With ``--slots K`` up to K jobs share a card, each holding one slot: slot 0
when it is free, recording ``slots=K`` in it, else the first free slot below K
when slot 0's holder recorded more than one slot. A job on a slot records, beside
``slots=K``, the free VRAM it asked for (``need=<MiB>``, ``--need-gb``) as what it
may come to use on the card. A job taking a slot counts as free only what the
other jobs on the card leave: the card's free VRAM less, for each of them, what it
recorded less what the processes of its job use now (``owed_mb``).

While it waits, gpu_wait looks every ``WAKE_S`` whether a claim on the box has
ended, and tries at once when one has.

A free card is not enough: a job started on a box whose tasks are all stuck
waiting on host memory makes the stall worse, and the stall slows or times out
every job already there. gpu_wait claims nothing while the box's memory PSI
``full avg60`` (the share of the last minute in which every non-idle task waited
on memory) is at or above ``MAX_MEM_STALL_PCT``, and tries again as soon as it
drops below. A kernel without PSI reads as no stall.

``release <job pid> <cards>`` ends the job's claim holders on those cards and
nothing else: the job runs on with its other cards, and must not start anything
on a released card again (its ``CUDA_VISIBLE_DEVICES`` still names it). The job
is named by any of its pids (gpu_wait's own: it became the job); a card is the
job's when a holder of one of its claim locks reads the pipe the job holds. It
refuses, releasing none, when a card is not claimed for that job: unclaimed or
the job of another wrapper.

A job on more than one card never copies card to card: it runs with ``LD_PRELOAD`` of a shim built from
``no_p2p_shim.c`` (the CUDA runtime is told no card reaches another, so such copies go through host memory),
``NCCL_P2P_DISABLE=1`` and ``SGLANG_SKIP_P2P_CHECK=1``. Direct copies between cards hung a card's firmware on one box
and silently corrupted data on others. The shim is compiled once per box into the cache directory, before the wait;
without a C compiler a multi-card job does not start. A one-card job runs as it is.

``LOCK_DIR``, the lock names and the note are the claim protocol every copy of
gpu_wait on a box shares, the copies runs snapshot among them: changing them
lets two pollers load one card.
"""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import math
import os
import re
import signal
import socket
import subprocess
import sys
import time
from datetime import datetime

LOCK_DIR = "/tmp/gpu_wait_locks"
LOCK_NAME = re.compile(r"gpu(\d+)(?:\.s(\d+))?\.lock$")   # card, then slot (none: slot 0)
SELF = os.path.abspath(__file__)
HERE = os.path.dirname(SELF)
HOLD = os.path.join(HERE, "gpu_hold.py")
BUSY = os.path.join(HERE, "gpu_busy.py")
SHIM_SRC = os.path.join(HERE, "no_p2p_shim.c")

STALL_ALERT_S = 3600.0
LOCKS_READS = 10   # /proc/locks comes a page per read: a held lock's line can slip between pages while other locks come and go
RELEASE_WAIT_S = 10.0
HEIR_FD = 10
END = signal.SIGUSR1   # the one signal a claim holder dies of
WAKE_S = 1.0           # a waiting gpu_wait looks this often whether a claim on the box has ended
MEM_PSI = "/proc/pressure/memory"
MAX_MEM_STALL_PCT = 10.0   # quiet boxes sit near 0; boxes dragged down by host memory read 30-90
NOTE_CHARS = 200
RETRY_S = 10.0         # a wait that woke and found no card tries once more this much later: a card's VRAM comes back
                       # seconds after its claim ends (the job's processes exit, a ballast is stopped)
RACE_LOST = 3          # exit status of a gpu_wait whose job another box runs (--race)
RACE_MARK = "won"
ANCESTORS = 64         # how far up the process tree a GPU process is looked for under a job
NEED_ENV = "GPU_WAIT_NEED_MB"   # the claim's need goes to its holder here, not in its argv, which older copies parse
KEEP_S = 3600.0        # a head of the line whose kept cards have not grown this long lets them go (see the module docstring)


def _wait_prefix(waited_s: float, stall_alert_s: float) -> str:
    """``[gpu_wait]``, escalating to a greppable ``STALLED`` marker once the wait
    exceeds ``stall_alert_s`` — a monitor tailing the log alerts on that token
    instead of a silent multi-hour sleep (a wait loop once sat 7 h behind a
    foreign job with no signal)."""
    if waited_s >= stall_alert_s:
        return f"[gpu_wait] STALLED {waited_s / 60:.0f}min:"
    return "[gpu_wait]"


def memory_stall_pct() -> float:
    """The box's memory PSI ``full avg60``: the percent of the last minute in which
    every non-idle task waited on memory; 0 where the kernel has no PSI."""
    try:
        with open(MEM_PSI) as f:
            for line in f:
                if line.startswith("full "):
                    return float(line.split("avg60=")[1].split()[0])
    except OSError:
        pass
    return 0.0


def _pairs(text: str):
    """``key, int`` CSV rows; blank lines ignored."""
    for line in text.splitlines():
        line = line.strip()
        if line:
            key, value = line.split(",")
            yield key.strip(), int(value.strip())


def parse_free_mb(text: str) -> dict[int, int]:
    """Parse ``index, free MiB`` rows (as ``nvidia-smi --query-gpu=index,memory.free
    --format=csv,noheader,nounits`` prints them) into ``{index: free_mb}``; blank
    lines are ignored."""
    return {int(k): v for k, v in _pairs(text)}


ECC_QUERY = "index,uuid,ecc.errors.uncorrected.volatile.total,remapped_rows.failure"


def parse_ecc(text: str) -> list[tuple[int, str, int, bool]]:
    """Parse ``nvidia-smi --query-gpu=<ECC_QUERY> --format=csv,noheader,nounits``
    into ``[(smi_index, uuid, volatile, remap_failed)]``. ``[N/A]`` /
    ``[Not Supported]`` (ECC off, no row remapper) counts as no error."""
    rows = []
    for line in text.splitlines():
        if line.strip():
            index, uuid, volatile, failure = (f.strip() for f in line.split(","))
            rows.append((int(index), uuid, int(volatile) if volatile.isdigit() else 0,
                         failure == "Yes"))
    return rows


_REPORTED: set[str] = set()


def _say(msg: str, file=None, flush: bool = True) -> None:
    """Print ``msg`` under a line with the time, ``[gpu_wait 2026-01-31 09:05:00-08:00]``. The time
    has a line of its own because launch scripts and log watchers match the messages whole,
    from ``^\\[gpu_wait\\]`` to ``$``."""
    now = datetime.now().astimezone().isoformat(sep=" ", timespec="seconds")
    print(f"[gpu_wait {now}]\n{msg}", file=file, flush=flush)


def _say_once(key: str, msg: str) -> None:
    """``[gpu_wait] msg`` on stderr the first time ``key`` comes up this run, not
    on every poll."""
    if key not in _REPORTED:
        _REPORTED.add(key)
        _say(f"[gpu_wait] {msg}", file=sys.stderr)


# ── the claim protocol ───────────────────────────────────────────────────────────


def claim_lock(card: int, slot: int = 0) -> str:
    return os.path.join(LOCK_DIR, f"gpu{card}.lock" if slot == 0 else f"gpu{card}.s{slot}.lock")


def claim_locks() -> list[tuple[int, int, str]]:
    """``(card, slot, path)`` of every claim lock in ``LOCK_DIR``, by card, then slot."""
    try:
        names = os.listdir(LOCK_DIR)
    except OSError:
        return []
    return sorted((int(m[1]), int(m[2] or 0), os.path.join(LOCK_DIR, name))
                  for name in names if (m := LOCK_NAME.match(name)))


def card_locks(card: int) -> list[str]:
    """Card's claim locks: slot 0, then every other slot one has been made for."""
    return [claim_lock(card)] + [path for c, slot, path in claim_locks() if c == card and slot]


def note(pid: int, slots: int, job: list[str], need_mb: int = 0) -> str:
    """What the holder ``pid`` of a claim writes into its lock: ``slots=`` and ``need=`` only on a card shared by more than one job."""
    return f"pid={pid}{f' slots={slots} need={need_mb}' if slots > 1 else ''} {' '.join(job)[:NOTE_CHARS]}\n"


def read_note(path: str) -> tuple[int | None, int, int, str]:
    """``(pid, slots, need MiB, job command)`` from the note in a claim lock; ``(None, 1, 0, "")``
    without one, need 0 when it records none. The pid names whoever wrote it, who may be long gone:
    the holder is the pid /proc/locks lists."""
    try:
        with open(path, errors="replace") as f:
            words = f.readline().split()
    except OSError:
        return None, 1, 0, ""
    pid = int(words[0][4:]) if words and words[0].startswith("pid=") and words[0][4:].isdigit() else None
    slots, need = 1, 0
    if words[1:2] and words[1].startswith("slots=") and words[1][6:].isdigit():
        slots = int(words.pop(1)[6:])
        if words[1:2] and words[1].startswith("need=") and words[1][5:].isdigit():
            need = int(words.pop(1)[5:])
    return pid, slots, need, " ".join(words[1:]) if pid is not None else ""


def shared(card: int) -> bool:
    """The holder of card's slot 0 recorded more than one slot: other jobs may take the card's other slots."""
    return read_note(claim_lock(card))[1] > 1


def file_id(path: str) -> str | None:
    """``path``'s file as /proc/locks names it, ``maj:min:inode``; ``None`` when it does not exist."""
    try:
        st = os.stat(path)
    except OSError:
        return None
    return f"{os.major(st.st_dev):02x}:{os.minor(st.st_dev):02x}:{st.st_ino}"


def flock_table() -> list[tuple[bool, int, str]]:
    """``(waiting, pid, file)`` for every flock /proc/locks lists (a waiter's line
    carries ``->``), ``file`` as ``file_id`` gives it."""
    out = []
    with open("/proc/locks") as f:
        for line in f:
            parts = line.split()[1:]
            waiting = parts[:1] == ["->"]
            parts = parts[waiting:]
            if len(parts) > 4 and parts[0] == "FLOCK":
                out.append((waiting, int(parts[3]), parts[4]))
    return out


def flocks(path: str) -> list[tuple[bool, int]]:
    """``[(waiting, pid)]`` for every flock held or waited for on ``path`` (none when it does not exist)."""
    fid = file_id(path)
    return [] if fid is None else [(waiting, pid) for waiting, pid, f in flock_table() if f == fid]


def held_claims() -> list[tuple[int, str, int]]:
    """``(card, claim lock, holder pid)`` for every claim lock /proc/locks lists as held, from
    one read of it (a line that slips between its pages leaves that claim out)."""
    holder = {f: pid for waiting, pid, f in flock_table() if not waiting}
    return [(card, path, holder[f]) for card, _, path in claim_locks() if (f := file_id(path)) in holder]


def held(path: str) -> bool:
    """Somebody holds an flock on ``path``, this process through an inherited fd included."""
    try:
        fd = os.open(path, os.O_RDONLY)
    except FileNotFoundError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        return False
    except OSError:
        return True
    finally:
        os.close(fd)


def lock_holder(path: str) -> int | None:
    """The pid /proc/locks lists as holder of the flock on ``path``; ``None`` when
    none of ``LOCKS_READS`` reads lists one."""
    for _ in range(LOCKS_READS):
        if pids := [pid for waiting, pid in flocks(path) if not waiting]:
            return pids[0]
    return None


def argv_of(pid: int) -> list[str]:
    """The process's argv; empty once it is gone or exiting."""
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            return f.read().decode(errors="replace").split("\0")[:-1]
    except OSError:
        return []


def exited(pid: int) -> bool:
    """The process is gone or a zombie: it has let go of its files and their locks
    (an exiting process drops its argv before them)."""
    try:
        with open(f"/proc/{pid}/stat") as f:
            return f.read().rpartition(")")[2].split()[0] in ("Z", "X")
    except OSError:
        return True


def is_holder(argv: list[str], path: str) -> bool:
    """``argv`` is that of the holder of claim lock ``path``: ``python …/gpu_wait.py claim <path> <slots> -- <job>``."""
    return argv[2:4] == ["claim", path] and argv[5:6] == ["--"] and os.path.basename(argv[1]) == "gpu_wait.py"


def holder_job(argv: list[str]) -> str:
    """The job's command in a claim holder's argv."""
    return " ".join(argv[6:])[:160]


def claim_holder(path: str) -> int | None:
    """The pid of the claim holder holding claim lock ``path``; ``None`` when the
    lock is free or anything else holds it."""
    pid = lock_holder(path)
    return pid if pid is not None and is_holder(argv_of(pid), path) else None


def key(path: str) -> tuple[int, int] | None:
    try:
        st = os.stat(path)
    except OSError:
        return None
    return st.st_dev, st.st_ino


def open_files(pid: int | str = "self") -> dict[tuple[int, int], int]:
    """Every file process ``pid`` has open, with an fd on it; empty once it is gone.
    A lock fd it inherited makes that lock its own."""
    files = {}
    try:
        fds = os.listdir(f"/proc/{pid}/fd")
    except OSError:
        return files
    for fd in fds:
        if (k := key(f"/proc/{pid}/fd/{fd}")) is not None:
            files[k] = int(fd)
    return files


def reads_pipe_of(holder: int, files: dict[tuple[int, int], int]) -> bool:
    """The claim holder ``holder`` reads a pipe whose write end is among ``files``."""
    return key(f"/proc/{holder}/fd/0") in files


def parent(pid: int) -> int:
    """The process's parent pid; 0 once it is gone."""
    try:
        with open(f"/proc/{pid}/stat") as f:
            return int(f.read().rpartition(")")[2].split()[1])
    except (OSError, ValueError, IndexError):
        return 0


def job_pipe(pid: int, pipes: set[tuple[int, int]]) -> tuple[int, int] | None:
    """Which of ``pipes`` (each the pipe a job's claim holders read) ``pid`` or the nearest process above it holds: the
    job it runs in. A process its job started with every fd closed is found through its parents; one in a job nested
    in another, through the inner job's."""
    for _ in range(ANCESTORS):
        if pid <= 1:
            return None
        if held_pipes := pipes & open_files(pid).keys():
            return min(held_pipes)
        pid = parent(pid)
    return None


def compute_apps() -> dict[str, list[tuple[int, int]]]:
    """``{GPU-uuid: [(pid, used MiB)]}`` of the compute processes nvidia-smi lists; empty when it does not answer."""
    try:
        out = subprocess.check_output(["nvidia-smi", "--query-compute-apps=gpu_uuid,pid,used_memory",
                                       "--format=csv,noheader,nounits"], text=True)
    except Exception:  # noqa: BLE001 — no nvidia-smi / NVML mismatch
        return {}
    apps: dict[str, list[tuple[int, int]]] = {}
    for line in out.splitlines():
        fields = [f.strip() for f in line.split(",")]
        if len(fields) == 3 and fields[1].isdigit() and fields[2].isdigit():
            apps.setdefault(fields[0], []).append((int(fields[1]), int(fields[2])))
    return apps


def owed_mb(cards: set[int], but: int | None = None) -> dict[int, int]:
    """``{card: MiB}``: on each of ``cards`` shared under ``--slots``, what the jobs holding its slots (but the one of
    claim holder ``but``) may still allocate: each one's recorded need less what the processes of its job use now.
    A job that recorded none owes nothing; one whose processes are not found owes all it recorded."""
    jobs: dict[int, list[tuple[tuple[int, int], int]]] = {}
    for card, path, holder in held_claims():
        if card in cards and holder != but and (pipe := key(f"/proc/{holder}/fd/0")) is not None:
            jobs.setdefault(card, []).append((pipe, read_note(path)[2]))
    jobs = {card: on for card, on in jobs.items() if any(need for _, need in on)}
    if not jobs:
        return {}
    apps, uuid_of = compute_apps(), cuda_uuids()
    out = {}
    for card, on in jobs.items():
        pipes, used = {pipe for pipe, _ in on}, {}
        for pid, mb in apps.get(uuid_of.get(card, ""), []):
            if (pipe := job_pipe(pid, pipes)) is not None:
                used[pipe] = used.get(pipe, 0) + mb
        out[card] = sum(max(0, need - used.get(pipe, 0)) for pipe, need in on)
    return out


# ── claiming ─────────────────────────────────────────────────────────────────────


def detach(argv: list[str], **kw) -> subprocess.CompletedProcess:
    """Start ``argv`` in a session of its own, orphaned at once: no child of this
    process, which becomes the job, so the job never sees or reaps it."""
    return subprocess.run(["setsid", "-f", *argv], check=True, **kw)


def end(holder: int) -> None:
    try:
        os.kill(holder, END)
    except ProcessLookupError:
        pass


def hold_claim(path: str, slots: int, job: list[str], need_mb: int = 0) -> None:
    """``claim <claim lock> <slots> [<need MiB>] -- <job>``: take the lock for ``job`` and print
    this process's pid, then keep the lock until stdin reads EOF; exit at once if
    somebody else holds it."""
    signal.signal(END, signal.SIG_DFL)
    signal.pthread_sigmask(signal.SIG_UNBLOCK, {END})
    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(sig, signal.SIG_IGN)
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o666)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return
    os.ftruncate(fd, 0)
    os.write(fd, note(os.getpid(), slots, job, need_mb).encode())
    print(os.getpid(), flush=True)
    os.dup2(2, 1)
    while os.read(0, 4096):
        pass


def try_claim(card: int, cmd: list[str], life: int, slot: int = 0, slots: int = 1, need_mb: int = 0) -> int | None:
    """Claim slot ``slot`` of card ``card`` for ``cmd``: the pid of its claim holder,
    which holds the claim lock until ``life`` (a pipe's read end) reads EOF;
    ``None`` if somebody else holds the lock."""
    out = detach([sys.executable, SELF, "claim", claim_lock(card, slot), str(slots), "--", *cmd],
                 stdin=life, stdout=subprocess.PIPE, close_fds=False, text=True,
                 env={**os.environ, NEED_ENV: str(need_mb)}).stdout
    return int(out) if out else None


def claim_card(card: int, slots: int, cmd: list[str], life: int, need_mb: int = 0) -> int | None:
    """Claim a slot of ``card`` for ``cmd`` (see the module docstring): the pid of its
    claim holder, or ``None`` when the card has no slot this job may take."""
    for slot in range(slots):
        if (holder := try_claim(card, cmd, life, slot, slots, need_mb)) is not None:
            if slots == 1 and any(held(path) for path in card_locks(card)[1:]):
                end(holder)   # other jobs share the card
                return None
            if slot > 0 and not shared(card):
                end(holder)   # slot 0 changed hands to a job alone on the card
                return None
            return holder
        if slot == 0 and not shared(card):
            return None
    return None


def release(job: int, cards: list[int]) -> None:
    """End ``job``'s claim holders on ``cards``; none when any card is not claimed for
    ``job`` (a pid of the job: it holds the pipe the holders read)."""
    holders, refused = [], []
    files = open_files(job)
    for card in cards:
        claims = [(pid, argv_of(pid)) for path in card_locks(card) if (pid := claim_holder(path)) is not None]
        mine = [(pid, argv) for pid, argv in claims if reads_pipe_of(pid, files)]
        if mine:
            pid, argv = mine[0]
            holders.append((card, pid, holder_job(argv)))
        elif claims:
            refused.append(f"GPU {card} is claimed for another job ({holder_job(claims[0][1])}), not for pid {job}'s")
        else:
            refused.append(f"GPU {card} is not claimed")
    if refused:
        sys.exit("\n".join(f"[gpu_wait] not releasing: {why}" for why in refused))
    for _, pid, _ in holders:
        end(pid)
    deadline = time.monotonic() + RELEASE_WAIT_S
    for card, pid, cmd in holders:
        while not exited(pid):
            if time.monotonic() > deadline:
                sys.exit(f"[gpu_wait] the claim holder of GPU {card} (pid {pid}) is still there after SIGUSR1")
            time.sleep(0.01)
        _say(f"[gpu_wait] released GPU {card} (claimed for: {cmd})")


def free_mb(slots: int, but: int | None = None) -> dict[int, int]:
    """``query_free_mb``; for a job taking a slot (``slots`` > 1), less what the other jobs on each card owe (``owed_mb``)."""
    free = query_free_mb()
    if slots > 1:
        for card, mb in owed_mb(set(free), but).items():
            free[card] -= mb
    return free


def claim_up_to(need_mb: int, num_gpus: int, skip: set[int], cmd: list[str], life: int,
                slots: int = 1) -> list[tuple[int, int]]:
    """Claim up to ``num_gpus`` cards outside ``skip`` with ``need_mb`` free for ``cmd``, most free first —
    ``[(idx, holder pid)]``. A card with no slot this job may take is skipped, and a card that lost its free VRAM
    between the scan and the claim (a non-cooperative loader won the race) is released and skipped."""
    order = sorted(((i, mb) for i, mb in free_mb(slots).items() if i not in skip and mb >= need_mb),
                   key=lambda im: (-im[1], im[0]))
    taken: list[tuple[int, int]] = []
    for idx, _ in order:
        if len(taken) == num_gpus:
            break
        holder = claim_card(idx, slots, cmd, life, need_mb)
        if holder is None:
            continue
        if free_mb(slots, holder).get(idx, 0) < need_mb:
            end(holder)
            continue
        taken.append((idx, holder))
    return taken


def claim_free_gpus(need_gb: float, num_gpus: int, exclude: tuple[int, ...],
                    cmd: list[str], life: int, slots: int = 1) -> list[tuple[int, int]] | None:
    """Pick AND claim ``num_gpus`` cards for ``cmd`` in one step (``claim_up_to``) — ``[(idx, holder pid)]``.
    All-or-nothing: fewer than ``num_gpus`` claimable -> every claim taken is released and ``None`` returned."""
    taken = claim_up_to(int(need_gb * 1024), num_gpus, set(exclude) | ecc_bad_gpus(), cmd, life, slots)
    if len(taken) == num_gpus:
        return taken
    for _, holder in taken:
        end(holder)
    return None


Kept = dict[int, tuple[int, "subprocess.Popen | None"]]   # card -> (claim holder, its ballast)


def keep(kept: Kept, need_mb: int, num_gpus: int, skip: set[int], cmd: list[str], life: int) -> list[tuple[int, int]] | None:
    """One try of a launch at the head of the line: keep the cards in ``kept`` (but one in ``skip`` now, or whose claim
    ended), claim more up to ``num_gpus``, put a ballast on each kept card with nothing on it. With ``num_gpus`` kept,
    drop the ballasts and return those whose VRAM came back (``settle``), emptying ``kept``; let go of a card whose did
    not and return ``None``, as while short."""
    for card, (holder, ballast) in list(kept.items()):
        if card in skip or exited(holder):
            stop(ballast)
            end(holder)
            del kept[card]
    for card, holder in claim_up_to(need_mb, num_gpus - len(kept), skip | set(kept), cmd, life):
        kept[card] = (holder, None)
    if len(kept) < num_gpus:
        import gpu_hold   # gpu_hold imports this module
        for card, (holder, ballast) in kept.items():
            smi_id = cuda_uuids().get(card, str(card))
            if (ballast is None or ballast.poll() is not None) and gpu_hold.card_idle(smi_id):
                kept[card] = (holder, gpu_hold.spawn(smi_id, "ballast", str(card), str(os.getpid())))
        return None
    for card, (holder, ballast) in kept.items():
        stop(ballast)
        kept[card] = (holder, None)
    short = settle(set(kept), need_mb)
    for card in short or ():
        end(kept.pop(card)[0])
    if short is None or short:
        return None
    taken = [(card, holder) for card, (holder, _) in sorted(kept.items())]
    kept.clear()
    return taken


def settle(cards: set[int], need_mb: int) -> set[int] | None:
    """The ``cards`` whose free VRAM has not come back to ``need_mb`` within ``RETRY_S`` (a stopped ballast's comes back
    as it exits); ``None`` when nvidia-smi has not answered by then, which says nothing about them."""
    deadline = time.monotonic() + RETRY_S
    while True:
        free = query_free_mb()
        short = {card for card in cards if free.get(card, 0) < need_mb} if free else None
        if short == set() or time.monotonic() >= deadline:
            return short
        time.sleep(WAKE_S)


def stop(ballast: "subprocess.Popen | None") -> None:
    if ballast is not None:
        ballast.terminate()
        ballast.wait()


def let_go(kept: Kept) -> None:
    for holder, ballast in kept.values():
        stop(ballast)
        end(holder)
    kept.clear()


def turn() -> tuple[list[str], bool]:
    """``gpu_busy.turn``: the launches ahead that still wait, and whether this process's launch waits in line."""
    import gpu_busy   # gpu_busy imports this module
    return gpu_busy.turn()


class RaceLost(Exception):
    """Another box made the race's mark first: it runs the job."""


def race_mark(race: str) -> str:
    return os.path.join(race, RACE_MARK)


def win(race: str) -> bool:
    """Make the race's mark (an atomic mkdir) and say who made it; ``False`` when another made it first."""
    os.makedirs(race, exist_ok=True)
    try:
        os.mkdir(race_mark(race))
    except FileExistsError:
        return False
    with open(os.path.join(race_mark(race), "by"), "w") as f:
        f.write(f"{socket.gethostname()} pid {os.getpid()} at {time.strftime('%Y-%m-%d %H:%M:%S %z')}\n")
    return True


def winner(race: str) -> str:
    try:
        with open(os.path.join(race_mark(race), "by")) as f:
            return f.read().strip()
    except OSError:
        return "?"


def wait_and_claim_gpus(need_gb: float, *, num_gpus: int = 1, interval_s: float,
                        timeout_s: float, exclude: tuple[int, ...] = (),
                        log=_say, stall_alert_s: float = STALL_ALERT_S,
                        cmd: list[str], life: int, slots: int = 1, ahead: bool = False,
                        race: str | None = None) -> list[tuple[int, int]] | None:
    """Poll until, with ``ahead``, no launch before this one's still waits (``turn``), the box's
    host memory is not stalled (``memory_stall_pct``) and ``num_gpus`` cards are both free AND
    claimable, and claim them for ``cmd`` (``claim_free_gpus``; at the head of the line,
    ``keep``), or ``None`` on timeout; raise ``RaceLost`` once the race's mark is there.
    Between polls it also tries as soon as a claim on the box ends, the stall lifts or the
    line changes (``nap``), and once more ``RETRY_S`` after such a try."""
    start = time.monotonic()
    deadline = start + timeout_s
    next_poll, woke, keeping = start, False, True
    grew: float | None = start
    need_mb = int(need_gb * 1024)
    kept: Kept = {}
    try:
        while True:
            if race and os.path.exists(race_mark(race)):
                raise RaceLost
            claims = set(held_claims())
            stall = memory_stall_pct()
            stalled = stall >= MAX_MEM_STALL_PCT
            line = turn() if ahead else ([], False)
            waiting, in_line = line
            if waiting or stalled:
                grew = None   # the cards kept cannot grow meanwhile: KEEP_S counts again from the next try
            if waiting:
                let_go(kept)
                why = f"behind {', '.join(waiting)} in line"
            elif stalled:
                why = (f"every task on the box waited on memory {stall:g}% of the last minute "
                       f"(claims below {MAX_MEM_STALL_PCT:g}%)")
            elif in_line and keeping and num_gpus > 1 and slots == 1:
                had = len(kept)
                if (taken := keep(kept, need_mb, num_gpus, set(exclude) | ecc_bad_gpus(), cmd, life)) is not None:
                    return taken
                if grew is None or len(kept) > had:
                    grew = time.monotonic()
                elif kept and time.monotonic() - grew >= KEEP_S:
                    let_go(kept)
                    keeping = False
                why = (f"{len(kept)} of {num_gpus} card(s) with {need_gb:g} GB free claimed, keeping them for the rest"
                       if keeping else f"kept cards {KEEP_S / 60:g} min without one more: let them go, "
                                       f"claiming all {num_gpus} at once from now on")
            else:
                let_go(kept)
                if (taken := claim_free_gpus(need_gb, num_gpus, exclude, cmd, life, slots)) is not None:
                    return taken
                why = f"no {num_gpus} claimable card(s) with {need_gb:g} GB free"
            now = time.monotonic()
            if now >= deadline:
                return None
            if now >= next_poll:
                next_poll = now + interval_s
                log(f"{_wait_prefix(now - start, stall_alert_s)} {why}; re-checking in "
                    f"{interval_s / 60:g} min", flush=True)
            until = min(next_poll, deadline, now + RETRY_S if woke else math.inf)

            def changed() -> bool:
                return bool(claims - set(held_claims()) or stalled and memory_stall_pct() < MAX_MEM_STALL_PCT
                            or ahead and turn() != line or race and os.path.exists(race_mark(race)))
            woke = nap(until - now, changed)
    finally:
        let_go(kept)


def nap(seconds: float, changed) -> bool:
    """Sleep ``seconds``, or until ``changed()``, asked every ``WAKE_S``: whether it woke early."""
    for _ in range(math.ceil(seconds / WAKE_S)):
        time.sleep(WAKE_S)
        if changed():
            return True
    return False


# ── which card is which ──────────────────────────────────────────────────────────


def _probe(code: str, cvd: str | None = None) -> str | None:
    """Run a snippet in a throwaway interpreter with CUDA_VISIBLE_DEVICES stripped
    (or set to ``cvd``), so it sees the machine's real CUDA enumeration and leaves
    no CUDA state behind."""
    env = {k: v for k, v in os.environ.items() if k != "CUDA_VISIBLE_DEVICES"}
    if cvd is not None:
        env["CUDA_VISIBLE_DEVICES"] = cvd
    try:
        return subprocess.check_output([sys.executable, "-c", code], text=True,
                                       env=env, stderr=subprocess.DEVNULL)
    except Exception:  # noqa: BLE001 — no CUDA driver / no torch
        return None


def _smi(query: str) -> str | None:
    try:
        return subprocess.check_output(
            ["nvidia-smi", f"--query-gpu={query}", "--format=csv,noheader,nounits"],
            text=True)
    except Exception:  # noqa: BLE001 — no nvidia-smi / NVML mismatch
        return None


UUID_PROBE = ("import ctypes\n"
              "cu = ctypes.CDLL('libcuda.so.1')\n"
              "n = ctypes.c_int()\n"
              "assert cu.cuInit(0) == 0 and cu.cuDeviceGetCount(ctypes.byref(n)) == 0\n"
              "for i in range(n.value):\n"
              "    d, u = ctypes.c_int(), (ctypes.c_ubyte * 16)()\n"
              "    if cu.cuDeviceGet(ctypes.byref(d), i) == 0 and cu.cuDeviceGetUuid(u, d) == 0:\n"
              "        h = bytes(u).hex()\n"
              "        print(f'{i}, GPU-{h[:8]}-{h[8:12]}-{h[12:16]}-{h[16:20]}-{h[20:]}')\n")


def _uuids(out: str | None) -> dict[int, str]:
    return {int(ordinal): uuid.strip() for ordinal, uuid in
            (line.split(",", 1) for line in (out or "").splitlines() if line.strip())}


_CUDA_UUIDS: dict[int, str] = {}


def cuda_uuids() -> dict[int, str]:
    """``{cuda_ordinal: GPU-uuid}`` — the CUDA enumeration, asked of the CUDA driver
    (libcuda) and cached per process once it finds a card.

    This is the ONLY authority on which physical card a ``CUDA_VISIBLE_DEVICES``
    value selects, and the two orderings genuinely disagree: a card CUDA cannot
    see (some boxes have one) is absent here but still occupies an nvidia-smi
    index, shifting every higher smi index by one. The driver is asked rather than
    torch: on such a box torch's ``device_count()`` over-reports and its first CUDA
    call asserts. Reading UUIDs creates no context. When the whole enumeration
    fails (one bad card can fail it), each ordinal is asked in a process of its
    own; an empty answer is not cached, so the next poll asks again.

    The keys are the machine's ordinals whatever this process's own
    ``CUDA_VISIBLE_DEVICES`` says: a job running under a claim that wants its own
    card asks ``visible_uuids()``, never ``cuda_uuids()[0]``.
    """
    global _CUDA_UUIDS
    if not _CUDA_UUIDS:
        found = _uuids(_probe(UUID_PROBE))
        if not found:
            for i in range(len((_smi("index") or "").split())):
                if one := _uuids(_probe(UUID_PROBE, cvd=str(i))):
                    found[i] = one[0]
        _CUDA_UUIDS = found
    return _CUDA_UUIDS


def visible_uuids() -> list[str]:
    """The cards this process's ``CUDA_VISIBLE_DEVICES`` selects, as UUIDs in its
    order: what a job started by ``gpu_wait`` calls to name the card(s) it was
    given. Unset means every card; an entry that is already a UUID is kept."""
    uuid_of = cuda_uuids()
    pin = os.environ.get("CUDA_VISIBLE_DEVICES")
    if pin is None:
        return [uuid_of[i] for i in sorted(uuid_of)]
    return [e if e.startswith("GPU-") else uuid_of[int(e)]
            for e in (x.strip() for x in pin.split(",")) if e]


def query_free_mb() -> dict[int, int]:
    """Live ``{cuda_ordinal: free_mb}`` — keys are CUDA ordinals, NOT smi indices.

    That distinction is the whole point: these keys are handed straight to
    ``CUDA_VISIBLE_DEVICES`` and used to name the per-card claim lock, so keying
    on smi indices would both land the job on a different card than the one it
    measured and record the claim against a card nobody is using. Free VRAM is
    read passively from nvidia-smi and joined onto the CUDA enumeration by UUID;
    a card with no CUDA counterpart drops out of the pool, which is what makes
    the "poison card reports 95G free" mirage unpickable.

    No usable nvidia-smi (NVML driver/library mismatch — smi refuses to init
    while CUDA still works) falls back to torch's own ``mem_get_info``, still
    CUDA-keyed. Empty dict (no card to claim this poll) when the CUDA enumeration
    finds none or every probe fails: smi indices are never used.
    """
    uuid_of = cuda_uuids()
    if not uuid_of:
        _say_once("enumeration", "the CUDA driver enumerates no card; asking again every poll")
        return {}
    smi = _smi("uuid,memory.free")
    if smi is not None:
        free = dict(_pairs(smi))
        return {i: free[u] for i, u in uuid_of.items() if u in free}
    out = _probe("import torch\n"
                 "for i in range(torch.cuda.device_count()):\n"
                 "    try: print(f'{i}, {torch.cuda.mem_get_info(i)[0] >> 20}')\n"
                 "    except Exception: pass\n")
    return {} if out is None else parse_free_mb(out)


def ecc_bad_gpus() -> set[int]:
    """Cards with an unrepaired uncorrectable ECC error, keyed like
    ``query_free_mb``: CUDA ordinals joined by UUID; a CUDA-invisible card is
    already out of the pool. Unrepaired: one since the last GPU reset (the reset
    remaps its row), or a row the card could not remap. The lifetime count is no
    screen: a card whose rows were all remapped keeps it forever and is healthy.

    Such a card reads 0 MiB used, so most-free-first picks it first and the job
    dies (``cudaErrorECCUncorrectable``, NCCL init) or hangs. A failed query
    (old driver, field unsupported, no smi) screens nothing and never fails the
    claim.
    """
    smi = _smi(ECC_QUERY)
    try:
        rows = None if smi is None else parse_ecc(smi)
    except ValueError:  # an output shape we do not know: same as no answer
        rows = None
    if rows is None:
        _say_once("query", "uncorrected-ECC query failed; cards are NOT screened "
                  "for ECC errors")
        return set()
    ordinal_of = {u: i for i, u in cuda_uuids().items()}
    bad = set()
    for index, uuid, volatile, remap_failed in rows:
        gpu = ordinal_of.get(uuid)
        if gpu is not None and (volatile or remap_failed):
            bad.add(gpu)
            _say_once(uuid, f"skipping GPU {gpu} (nvidia-smi index {index}, {uuid}) "
                      f"for uncorrectable ECC errors: {volatile} since its last reset, "
                      f"row remap failed: {remap_failed}")
    return bad


def no_p2p_shim() -> str:
    """The shim's shared object, compiled from ``SHIM_SRC`` into the cache directory the first time a box needs it
    (named by the source's hash, written under a temporary name and renamed, so racing builds do not clash)."""
    with open(SHIM_SRC, "rb") as f:
        digest = hashlib.sha256(f.read()).hexdigest()[:12]
    cache = os.path.join(os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache"), "claude-board")
    out = os.path.join(cache, f"no_p2p_shim.{digest}.so")
    if not os.path.exists(out):
        os.makedirs(cache, exist_ok=True)
        tmp = f"{out}.{os.getpid()}.tmp"
        subprocess.run(["cc", "-shared", "-fPIC", "-O2", "-o", tmp, SHIM_SRC], check=True)
        os.replace(tmp, out)
    return out


def no_p2p_env(env: dict, shim: str) -> dict:
    """``env`` for a job on several cards: the shim first in ``LD_PRELOAD`` (what the job had there stays), NCCL
    and SGLang told not to go card to card."""
    preload = [p for p in env.get("LD_PRELOAD", "").replace(":", " ").split() if p != shim]
    return dict(env, LD_PRELOAD=" ".join([shim, *preload]), NCCL_P2P_DISABLE="1", SGLANG_SKIP_P2P_CHECK="1")


def main(argv: list[str] | None = None) -> None:
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["claim"]:
        hold_claim(argv[1], int(argv[2]), argv[4:], int(os.environ.pop(NEED_ENV, "0")))
        return
    if argv[:1] == ["release"]:
        ap = argparse.ArgumentParser(prog="gpu_wait.py release",
                                     description="release the job's claims on these cards, keeping its others; "
                                                 "stop the job's processes on them first")
        ap.add_argument("job", type=int, help="pid of a process of the job (gpu_wait's own pid: it became the job)")
        ap.add_argument("cards", type=int, nargs="+", help="CUDA ordinals")
        args = ap.parse_args(argv[1:])
        release(args.job, args.cards)
        return
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--need-gb", type=float, default=60.0,
                    help="free VRAM each claimed card must have (per card)")
    ap.add_argument("--num-gpus", type=int, default=1,
                    help="how many cards to claim (all at once or none; a launch at the head of the line keeps "
                         "each one it claims while it waits for the rest)")
    ap.add_argument("--slots", type=int, default=1,
                    help="jobs that may share one card, each holding one of its slots (default: the card is the job's alone)")
    ap.add_argument("--interval-min", type=float, default=20.0)
    ap.add_argument("--timeout-min", type=float, default=1440.0)
    ap.add_argument("--stall-alert-min", type=float, default=60.0,
                    help="after this long waiting, heartbeat lines carry a "
                         "greppable STALLED marker (monitor-alert hook)")
    ap.add_argument("--exclude", default="",
                    help="comma-separated CUDA ordinals to skip (NOT nvidia-smi "
                         "indices; they differ where a card is CUDA-invisible)")
    ap.add_argument("--ahead", action="store_true",
                    help="take the launch's turn (gpu_busy.py): claim nothing while a launch before it that may take "
                         "its cards still waits for them, and, at the head of the line, keep each card claimed while "
                         "waiting for the rest")
    ap.add_argument("--hold", action="store_true",
                    help="while the claim lives, hold each claimed card's free VRAM "
                         "whenever it is idle (gpu_hold.py); the job must start its "
                         "GPU processes through `gpu_hold.py use`")
    ap.add_argument("--fill-headroom-mb", type=int, default=None,
                    help="with --hold: once the job has settled on a card, fill the "
                         "card's free VRAM down to this many MiB (gpu_hold.py)")
    ap.add_argument("--race", metavar="DIR",
                    help="a directory every box sees: of gpu_waits started with it on several boxes, the first to "
                         "claim runs the job, the others exit %d" % RACE_LOST)
    ap.add_argument("cmd", nargs=argparse.REMAINDER,
                    help="-- then the command to run on the freed card(s)")
    args = ap.parse_args(argv)

    cmd = args.cmd[1:] if args.cmd and args.cmd[0] == "--" else args.cmd
    if not cmd:
        ap.error("no command given after --")
    if args.slots < 1:
        ap.error("--slots must be at least 1")
    if args.hold and args.slots > 1:
        ap.error("--hold keeps each card for one job: not with --slots")
    if args.fill_headroom_mb is not None and not args.hold:
        ap.error("--fill-headroom-mb needs --hold")
    exclude = tuple(int(x) for x in args.exclude.split(",") if x.strip())
    try:   # before the wait: a box that cannot build it fails now, not once the cards are claimed
        shim = no_p2p_shim() if args.num_gpus > 1 else None
    except (OSError, subprocess.CalledProcessError) as e:
        _say(f"[gpu_wait] cannot build the no-P2P shim for a {args.num_gpus}-card job ({e}); not starting it",
             file=sys.stderr)
        sys.exit(2)
    os.makedirs(LOCK_DIR, exist_ok=True)

    life, heir = os.pipe()   # the claim holders read `life`; the job inherits `heir`
    try:
        taken = wait_and_claim_gpus(args.need_gb, num_gpus=args.num_gpus,
                                    interval_s=args.interval_min * 60,
                                    timeout_s=args.timeout_min * 60, exclude=exclude, ahead=args.ahead,
                                    stall_alert_s=args.stall_alert_min * 60,
                                    cmd=cmd, life=life, slots=args.slots, race=args.race)
    except RaceLost:
        taken = []
    if taken is None:
        _say(f"[gpu_wait] timed out after {args.timeout_min:g} min — no "
             f"{args.num_gpus} free card(s)", file=sys.stderr)
        sys.exit(2)
    if args.race and not (taken and win(args.race)):
        for _, holder in taken:
            end(holder)
        _say(f"[gpu_wait] {winner(args.race)} runs the job ({race_mark(args.race)}); not running it here",
             file=sys.stderr)
        sys.exit(RACE_LOST)
    pin = ",".join(str(g) for g, _ in taken)
    _say(f"[gpu_wait] claimed + running on GPU {pin}")
    # gpu_busy finds the launch by the registration fd this process inherited
    subprocess.run([sys.executable, BUSY, "claimed", pin], close_fds=False)
    if args.hold:   # not handed `heir`: a hold must not keep the claim alive
        fill = [] if args.fill_headroom_mb is None else ["--fill-mb", str(args.fill_headroom_mb)]
        for g, holder in taken:
            detach([sys.executable, HOLD, "hold", str(g), str(holder), cuda_uuids().get(g, str(g)), *fill])
    os.dup2(heir, HEIR_FD)   # above the 3-9 a job script redirects by number (exec 3>&1 4>&2)
    os.set_inheritable(HEIR_FD, True)   # dup2 onto itself leaves the flag
    os.closerange(3, HEIR_FD)
    os.closerange(HEIR_FD + 1, os.sysconf("SC_OPEN_MAX"))
    for sig in (signal.SIGPIPE, signal.SIGXFSZ):   # Python ignores these; exec would pass that on
        signal.signal(sig, signal.SIG_DFL)
    env = dict(os.environ, CUDA_VISIBLE_DEVICES=pin)
    os.execvpe(cmd[0], cmd, no_p2p_env(env, shim) if shim else env)


if __name__ == "__main__":
    main()
