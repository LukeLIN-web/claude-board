"""Tests for scripts/gpu_wait.py: picking cards, the claim holders, slots, release.

nvidia-smi and the CUDA probe are stubbed; the claims are real: real holder
processes holding real flocks, in a lock directory of each test's own.
"""
import ctypes
import io
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

import gpu_wait
from tests.helpers import said

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
CARDS = (0, 1, 2)

def wait_for(cond, timeout=10.0):
    end = time.monotonic() + timeout
    while not cond():
        assert time.monotonic() < end
        time.sleep(0.05)


def holders():
    return {card: gpu_wait.claim_holder(gpu_wait.claim_lock(card)) for card in CARDS}


def unclaimed():
    return not any(gpu_wait.held(path) for _, _, path in gpu_wait.claim_locks())


@pytest.fixture
def locks(tmp_path, monkeypatch):
    monkeypatch.setattr(gpu_wait, "LOCK_DIR", str(tmp_path / "locks"))
    os.makedirs(gpu_wait.LOCK_DIR)


@pytest.fixture(autouse=True)
def calm_memory(tmp_path, monkeypatch):
    """The box under test reads as not stalled on memory, whatever the real one does."""
    psi = tmp_path / "pressure_memory"
    psi.write_text("some avg10=0.00 avg60=0.00 avg300=0.00 total=1\nfull avg10=0.00 avg60=0.00 avg300=0.00 total=1\n")
    monkeypatch.setattr(gpu_wait, "MEM_PSI", str(psi))
    return psi


@pytest.fixture
def pipes():
    """``life()``: a pipe's read end for claim holders to read, as gpu_wait makes one for its
    job; they all let go when the test ends."""
    ends = []

    def life():
        r, w = os.pipe()
        ends.append(w)
        return r
    yield life
    for w in ends:
        os.close(w)


@pytest.fixture
def cli(tmp_path, locks):
    """``gpu_wait.py`` as a command on a box whose CUDA 0-2 have 40 GB free, with the claim
    locks in the test's LOCK_DIR and no launch to record claims on."""
    noop = tmp_path / "no_gpu_busy.py"
    noop.write_text("")
    script = tmp_path / "gpu_wait_cli.py"
    script.write_text(f"import sys\nsys.path.insert(0, {str(SCRIPTS)!r})\nimport gpu_wait\n"
                      f"gpu_wait.LOCK_DIR = {gpu_wait.LOCK_DIR!r}\ngpu_wait.BUSY = {str(noop)!r}\n"
                      f"gpu_wait.ecc_bad_gpus = set\ngpu_wait.MEM_PSI = {gpu_wait.MEM_PSI!r}\n"
                      f"gpu_wait.query_free_mb = lambda: {dict.fromkeys(CARDS, 40000)!r}\ngpu_wait.main()\n")
    return [sys.executable, str(script)]


@pytest.fixture
def run(cli):
    """Start a job under gpu_wait on ``num_gpus`` cards; returned once they are claimed."""
    procs = []

    def start(*job, num_gpus=len(CARDS), args=(), **kw):
        p = subprocess.Popen([*cli, "--need-gb", "1", "--num-gpus", str(num_gpus), *args, "--", *job],
                             stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, text=True, **kw)
        procs.append(p)
        assert said(p.stdout).startswith("[gpu_wait] claimed + running on GPU")
        return p
    yield start
    for p in procs:
        p.kill()
        p.wait()


def release(cli, job, *cards):
    return subprocess.run([*cli, "release", str(job), *map(str, cards)], capture_output=True, text=True)


# ── picking cards ──────────────────────────────────────────────────────────────────────


def test_parse_free_mb_maps_index_to_free():
    assert gpu_wait.parse_free_mb("0, 81072\n1, 7553\n2, 52521\n") == {0: 81072, 1: 7553, 2: 52521}
    assert gpu_wait.parse_free_mb("0, 100\n\n  \n1, 200\n") == {0: 100, 1: 200}


def test_free_vram_is_keyed_by_cuda_ordinal_not_smi_index(monkeypatch):
    """A box whose smi index 2 is CUDA-invisible: every higher smi index is one CUDA ordinal
    lower, and the invisible card's free VRAM is out of the pool."""
    smi = "GPU-aaa, 13645\nGPU-bbb, 95320\nGPU-poison, 95320\nGPU-ccc, 1024\nGPU-ddd, 94900\n"
    monkeypatch.setattr(gpu_wait, "_smi", lambda q: smi)
    monkeypatch.setattr(gpu_wait, "cuda_uuids", lambda: {0: "GPU-aaa", 1: "GPU-bbb", 2: "GPU-ccc", 3: "GPU-ddd"})
    assert gpu_wait.query_free_mb() == {0: 13645, 1: 95320, 2: 1024, 3: 94900}


def test_only_an_unrepaired_ecc_error_screens_a_card(monkeypatch):
    smi = ("0, GPU-aaa, 0, No\n"              # rows remapped long ago: lifetime count only
           "1, GPU-bbb, 2, No\n"              # error since the last reset, row not yet remapped
           "2, GPU-ccc, 0, Yes\n"             # a row the card could not remap
           "3, GPU-ddd, [N/A], [N/A]\n")      # ECC off / no row remapper
    monkeypatch.setattr(gpu_wait, "_smi", lambda q: smi)
    monkeypatch.setattr(gpu_wait, "cuda_uuids", lambda: {0: "GPU-aaa", 1: "GPU-bbb", 2: "GPU-ccc", 3: "GPU-ddd"})
    assert gpu_wait.ecc_bad_gpus() == {1, 2}


def test_without_a_cuda_enumeration_no_card_is_claimable(monkeypatch):
    monkeypatch.setattr(gpu_wait, "cuda_uuids", dict)
    monkeypatch.setattr(gpu_wait, "_smi", lambda q: "0, 100\n1, 200\n")   # smi indices are never used
    assert gpu_wait.query_free_mb() == {}


def test_the_enumeration_asks_card_by_card_when_the_whole_fails_and_again_when_none_answers(monkeypatch):
    broken = {"all": True, "one": False}

    def probe(code, cvd=None):
        if cvd is None:
            return "" if broken["all"] else "0, GPU-a\n1, GPU-b\n"
        return "" if broken["one"] else f"0, GPU-{'ab'[int(cvd)]}\n"
    monkeypatch.setattr(gpu_wait, "_probe", probe)
    monkeypatch.setattr(gpu_wait, "_smi", lambda q: "0\n1\n")
    monkeypatch.setattr(gpu_wait, "_CUDA_UUIDS", {})
    broken["one"] = True
    assert gpu_wait.cuda_uuids() == {}
    broken["one"] = False
    assert gpu_wait.cuda_uuids() == {0: "GPU-a", 1: "GPU-b"}
    broken["one"] = True
    assert gpu_wait.cuda_uuids() == {0: "GPU-a", 1: "GPU-b"}   # once found, cached


def test_a_job_under_a_claim_names_its_own_cards_not_the_machines_first(monkeypatch):
    monkeypatch.setattr(gpu_wait, "cuda_uuids", lambda: {0: "GPU-a", 1: "GPU-b", 2: "GPU-c"})
    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "2, GPU-a")
    assert gpu_wait.visible_uuids() == ["GPU-c", "GPU-a"]
    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "")
    assert gpu_wait.visible_uuids() == []
    monkeypatch.delenv("CUDA_VISIBLE_DEVICES")
    assert gpu_wait.visible_uuids() == ["GPU-a", "GPU-b", "GPU-c"]


class Clock:   # stands in for gpu_wait.time
    def __init__(self, times):
        self.times = iter(times)

    def monotonic(self):
        return next(self.times)

    def sleep(self, s):
        pass


def test_the_wait_heartbeat_escalates_to_a_stalled_marker(locks, monkeypatch):
    """A silent wait is indistinguishable from progress: past stall_alert_s every
    heartbeat line carries a greppable STALLED."""
    lines = []
    monkeypatch.setattr(gpu_wait, "time", Clock([0.0, 10.0, 4000.0, 8000.0]))
    monkeypatch.setattr(gpu_wait, "claim_free_gpus", lambda *a, **k: None)
    assert gpu_wait.wait_and_claim_gpus(60, interval_s=1, timeout_s=7000, log=lambda m, **k: lines.append(m),
                                        stall_alert_s=3600, cmd=["job"], life=-1) is None
    assert len(lines) == 2 and "STALLED" not in lines[0] and "STALLED" in lines[1]


def test_the_memory_stall_is_the_share_of_the_last_minute_every_task_waited(calm_memory, monkeypatch):
    calm_memory.write_text("some avg10=50.00 avg60=40.00 avg300=1.00 total=9\n"
                           "full avg10=45.00 avg60=37.50 avg300=1.00 total=8\n")
    assert gpu_wait.memory_stall_pct() == 37.5
    monkeypatch.setattr(gpu_wait, "MEM_PSI", str(calm_memory) + ".absent")   # a kernel without PSI
    assert gpu_wait.memory_stall_pct() == 0.0


def test_a_box_stalled_on_memory_claims_nothing_until_the_stall_lifts(locks, monkeypatch):
    """A free card on a box whose tasks are stuck on host memory is not taken; the
    claim goes through as soon as the stall drops below the bar, not at the next poll."""
    stalls = iter([40.0, 40.0, 2.0, 2.0])   # wait loop, nap, nap, wait loop
    tries, lines = [], []
    monkeypatch.setattr(gpu_wait, "memory_stall_pct", lambda: next(stalls))
    monkeypatch.setattr(gpu_wait, "claim_free_gpus", lambda *a, **k: tries.append(1) or [(0, 1)])
    monkeypatch.setattr(gpu_wait, "time", Clock([0.0, 1.0]))
    assert gpu_wait.wait_and_claim_gpus(60, interval_s=3600, timeout_s=7200, log=lambda m, **k: lines.append(m),
                                        cmd=["job"], life=-1) == [(0, 1)]
    assert tries == [1] and len(lines) == 1 and "waited on memory 40%" in lines[0]


def test_a_claim_is_exclusive_and_all_or_nothing(locks, pipes, monkeypatch):
    monkeypatch.setattr(gpu_wait, "query_free_mb", lambda: {0: 90000, 1: 90000})
    monkeypatch.setattr(gpu_wait, "ecc_bad_gpus", set)
    a = gpu_wait.claim_free_gpus(60, 1, (), ["a"], pipes())
    assert [card for card, _ in a] == [0]                                     # ties go to the lowest ordinal
    assert gpu_wait.claim_free_gpus(60, 2, (), ["b"], pipes()) is None        # one card left: claims none
    wait_for(lambda: not gpu_wait.held(gpu_wait.claim_lock(1)))
    b = gpu_wait.claim_free_gpus(60, 1, (), ["b"], pipes())
    assert [card for card, _ in b] == [1]
    assert gpu_wait.claim_free_gpus(60, 1, (), ["c"], pipes()) is None        # both claimed: no double load
    for _, holder in a + b:
        gpu_wait.end(holder)
    wait_for(unclaimed)
    assert [card for card, _ in gpu_wait.claim_free_gpus(60, 2, (), ["c"], pipes())] == [0, 1]


def test_a_card_that_lost_its_free_vram_after_the_claim_is_let_go(locks, pipes, monkeypatch):
    """A loader outside gpu_wait can take the card between the scan and the claim."""
    scans = iter([{0: 90000}, {0: 500}])
    monkeypatch.setattr(gpu_wait, "query_free_mb", lambda: next(scans))
    monkeypatch.setattr(gpu_wait, "ecc_bad_gpus", set)
    assert gpu_wait.claim_free_gpus(60, 1, (), ["job"], pipes()) is None
    wait_for(unclaimed)


# ── slots ──────────────────────────────────────────────────────────────────────────────


def test_jobs_with_slots_share_a_card_and_a_job_alone_waits_for_all_of_them(locks, pipes):
    a = gpu_wait.claim_card(0, 2, ["sim", "a"], pipes())
    b = gpu_wait.claim_card(0, 2, ["sim", "b"], pipes())
    assert gpu_wait.lock_holder(gpu_wait.claim_lock(0)) == a and gpu_wait.lock_holder(gpu_wait.claim_lock(0, 1)) == b
    assert gpu_wait.read_note(gpu_wait.claim_lock(0)) == (a, 2, 0, "sim a")
    assert gpu_wait.claim_card(0, 2, ["sim", "c"], pipes()) is None   # both slots taken
    assert gpu_wait.claim_card(0, 1, ["alone"], pipes()) is None      # slot 0 is a shared job's
    gpu_wait.end(a)
    wait_for(lambda: not gpu_wait.held(gpu_wait.claim_lock(0)))
    assert gpu_wait.claim_card(0, 1, ["alone"], pipes()) is None      # slot 0 free, but b is still on the card
    wait_for(lambda: not gpu_wait.held(gpu_wait.claim_lock(0)))
    c = gpu_wait.claim_card(0, 2, ["sim", "c"], pipes())
    assert gpu_wait.lock_holder(gpu_wait.claim_lock(0)) == c
    gpu_wait.end(b)
    gpu_wait.end(c)
    wait_for(unclaimed)
    alone = gpu_wait.claim_card(0, 1, ["alone"], pipes())
    assert gpu_wait.read_note(gpu_wait.claim_lock(0)) == (alone, 1, 0, "alone")
    assert gpu_wait.claim_card(0, 2, ["sim", "d"], pipes()) is None   # the card is one job's
    assert not gpu_wait.held(gpu_wait.claim_lock(0, 1))


def test_a_job_taking_a_slot_counts_what_the_others_on_the_card_may_still_use(locks, pipes, monkeypatch):
    """Each job on a shared card records its need; a job taking a slot counts as free what the
    card has less what the others may still allocate: their need less what their job uses now,
    its processes found through their parents when they did not keep the pipe."""
    life, heir = os.pipe()
    a = gpu_wait.claim_card(0, 2, ["sim", "a"], life, need_mb=50000)
    os.close(life)
    job = subprocess.Popen([sys.executable, "-c", "import subprocess; p = subprocess.Popen(['sleep', '60']); "
                            "print(p.pid, flush=True); p.wait()"], pass_fds=(heir,), stdout=subprocess.PIPE, text=True)
    os.close(heir)
    try:
        on_gpu = int(job.stdout.readline())   # started with every fd closed: in the job through its parent
        assert gpu_wait.read_note(gpu_wait.claim_lock(0)) == (a, 2, 50000, "sim a")
        apps = {"GPU-a": [(on_gpu, 20000), (os.getpid(), 9000)]}   # this test's process is in no job
        monkeypatch.setattr(gpu_wait, "cuda_uuids", lambda: {0: "GPU-a", 1: "GPU-b"})
        monkeypatch.setattr(gpu_wait, "compute_apps", lambda: apps)
        monkeypatch.setattr(gpu_wait, "query_free_mb", lambda: {0: 100000, 1: 100000})
        assert gpu_wait.free_mb(2) == {0: 70000, 1: 100000}
        assert gpu_wait.free_mb(1) == {0: 100000, 1: 100000}   # a card of one's own is never shared
        assert gpu_wait.free_mb(2, but=a) == {0: 100000, 1: 100000}
        assert gpu_wait.claim_up_to(80000, 1, {1}, ["sim", "b"], pipes(), slots=2) == []
        apps["GPU-a"] = [(on_gpu, 60000)]   # past its need: owes nothing
        assert gpu_wait.free_mb(2) == {0: 100000, 1: 100000}
        apps.clear()   # its processes not found: owes all it recorded
        assert gpu_wait.free_mb(2) == {0: 50000, 1: 100000}
        [(card, b)] = gpu_wait.claim_up_to(40000, 1, {1}, ["sim", "b"], pipes(), slots=2)
        assert card == 0 and gpu_wait.read_note(gpu_wait.claim_lock(0, 1)) == (b, 2, 40000, "sim b")
        assert gpu_wait.free_mb(2) == {0: 10000, 1: 100000}
    finally:
        job.kill()
        job.wait()


def test_a_job_whose_first_word_looks_like_a_field_keeps_it(locks):
    path = gpu_wait.claim_lock(0)
    Path(path).write_text(gpu_wait.note(7, 1, ["need=5", "x"]))
    assert gpu_wait.read_note(path) == (7, 1, 0, "need=5 x")


def test_a_gpu_process_counts_for_the_innermost_job_it_runs_in(monkeypatch):
    """A job run by a gpu_wait inside another job: its GPU process (30, under the inner job 20, under
    the outer job 10) counts for the inner job, whose pipe 20 holds; one outside both counts for none."""
    outer, inner = (0, 1), (0, 2)
    held = {30: {}, 20: {inner: 10}, 10: {outer: 10}, 40: {}}
    up = {30: 20, 20: 10, 10: 1, 40: 1}
    monkeypatch.setattr(gpu_wait, "open_files", lambda pid: held[pid])
    monkeypatch.setattr(gpu_wait, "parent", lambda pid: up[pid])
    assert gpu_wait.job_pipe(30, {outer, inner}) == inner
    assert gpu_wait.job_pipe(30, {outer}) == outer
    assert gpu_wait.job_pipe(40, {outer, inner}) is None


def test_release_finds_the_jobs_own_slot(cli, run):
    one = ("--slots", "2", "--exclude", "1,2")
    a = run("sleep", "60", num_gpus=1, args=one)
    b = run("sleep", "60", num_gpus=1, args=one)   # slot 1 of CUDA 0
    slot0, slot1 = gpu_wait.claim_lock(0), gpu_wait.claim_lock(0, 1)
    held_by_a = gpu_wait.claim_holder(slot0)
    assert release(cli, b.pid, 0).returncode == 0
    assert gpu_wait.claim_holder(slot1) is None and gpu_wait.claim_holder(slot0) == held_by_a
    r = release(cli, b.pid, 0)
    assert r.returncode == 1 and "GPU 0 is claimed for another job (sleep 60)" in r.stderr
    assert release(cli, a.pid, 0).returncode == 0 and gpu_wait.claim_holder(slot0) is None


def test_hold_is_for_a_card_of_ones_own(cli):
    r = subprocess.run([*cli, "--slots", "2", "--hold", "--", "true"], capture_output=True, text=True)
    assert r.returncode == 2 and "not with --slots" in r.stderr


# ── the claim holders ──────────────────────────────────────────────────────────────────


def test_release_frees_the_cards_named_and_keeps_the_rest_for_the_job(cli, run):
    job = run("sleep", "60")
    claimed = holders()
    assert None not in claimed.values()
    r = release(cli, job.pid, 1)
    assert r.returncode == 0 and said(io.StringIO(r.stdout)) == "[gpu_wait] released GPU 1 (claimed for: sleep 60)\n"
    assert holders() == {**claimed, 1: None} and gpu_wait.lock_holder(gpu_wait.claim_lock(1)) is None
    assert job.poll() is None
    job.kill()
    job.wait()
    wait_for(unclaimed)


def test_the_claim_lives_while_any_process_of_the_job_does(run):
    job = run("sh", "-c", "sleep 60 & echo $!; wait", num_gpus=1)
    heir = int(job.stdout.readline())
    claimed = holders()
    job.kill()   # its top process, which gpu_wait was, dies; its child runs on
    job.wait()
    try:
        assert holders() == claimed and claimed[0] is not None
    finally:
        os.kill(heir, 9)
    wait_for(unclaimed)


@pytest.mark.parametrize("caller", [None, lambda: signal.signal(gpu_wait.END, signal.SIG_IGN),
                                    lambda: signal.pthread_sigmask(signal.SIG_BLOCK, {gpu_wait.END})],
                         ids=["plain", "caller ignores END", "caller blocks END"])
def test_a_wait_that_falls_short_keeps_no_claim(cli, caller):
    p = subprocess.Popen([*cli, "--need-gb", "1", "--num-gpus", "4", "--interval-min", "1", "--", "true"],
                         stdout=subprocess.PIPE, text=True, preexec_fn=caller)
    try:
        assert "no 4 claimable card(s)" in said(p.stdout)
        wait_for(unclaimed)
        assert p.poll() is None
    finally:
        p.kill()
        p.wait()


def test_the_claim_holder_says_whose_job_it_is(tmp_path, run):
    job = run("sleep", "60", num_gpus=1, cwd=tmp_path, env=dict(os.environ, CLAUDE_CODE_SESSION_ID="session-1"))
    holder = gpu_wait.claim_holder(gpu_wait.claim_lock(0))
    assert Path(gpu_wait.claim_lock(0)).read_text() == f"pid={holder} sleep 60\n"
    assert gpu_wait.argv_of(holder)[4:] == ["1", "--", "sleep", "60"]
    assert b"CLAUDE_CODE_SESSION_ID=session-1" in Path(f"/proc/{holder}/environ").read_bytes().split(b"\0")
    assert os.readlink(f"/proc/{holder}/cwd") == str(tmp_path)
    wait_for(lambda: gpu_wait.argv_of(job.pid) == ["sleep", "60"])   # gpu_wait became the job
    assert b"CUDA_VISIBLE_DEVICES=0" in Path(f"/proc/{job.pid}/environ").read_bytes().split(b"\0")
    assert len(os.listdir(f"/proc/{job.pid}/fd")) == 4   # stdio and the pipe the holder reads
    assert Path(f"/proc/{holder}/stat").read_text().rpartition(")")[2].split()[1] != str(job.pid)


def test_release_refuses_a_card_claimed_for_another_job(cli, run):
    mine = run("sleep", "60", num_gpus=1)
    other = run("sleep", "60", num_gpus=1)   # CUDA 1
    claimed = holders()
    r = release(cli, mine.pid, 0, 1, 2)
    assert r.returncode == 1 and r.stdout == ""
    assert "GPU 1 is claimed for another job (sleep 60)" in r.stderr and "GPU 2 is not claimed" in r.stderr
    assert holders() == claimed
    assert release(cli, other.pid, 1).returncode == 0 and holders() == {**claimed, 1: None}


def test_a_term_sweep_that_reaches_the_claim_holder_keeps_the_claim(cli, run):
    job = run("sleep", "60", num_gpus=1)
    holder = holders()[0]
    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        os.kill(holder, sig)
    time.sleep(0.5)
    assert holders()[0] == holder
    job.kill()
    job.wait()
    wait_for(unclaimed)


def test_a_waiting_gpu_wait_takes_a_card_as_soon_as_its_claim_ends(cli, pipes):
    others = [gpu_wait.claim_card(card, 1, ["other"], pipes()) for card in CARDS]
    waiter = subprocess.Popen([*cli, "--need-gb", "1", "--interval-min", "60", "--", "sleep", "60"],
                              stdout=subprocess.PIPE, text=True)
    timer = threading.Timer(10, waiter.kill)   # its next poll is an hour away
    try:
        assert "no 1 claimable card(s)" in said(waiter.stdout)
        timer.start()
        gpu_wait.end(others[1])
        assert said(waiter.stdout) == "[gpu_wait] claimed + running on GPU 1\n"
    finally:
        timer.cancel()
        waiter.kill()
        waiter.wait()


# ── the head of the line keeps its cards; races between boxes ─────────────────────────


class Ballast:
    def __init__(self, card):
        self.card, self.stopped = card, False

    def poll(self):
        return 0 if self.stopped else None

    def terminate(self):
        self.stopped = True

    def wait(self):
        pass


@pytest.fixture
def ballasts(monkeypatch):
    """Ballasts as gpu_hold would start them on idle cards, without touching a real card;
    ``ballasts.busy`` holds the cards someone outside gpu_wait is on."""
    import gpu_hold

    class Started(list):
        busy: set[int] = set()
    started = Started()
    monkeypatch.setattr(gpu_hold, "card_idle", lambda smi_id: int(smi_id[4:]) not in started.busy)
    monkeypatch.setattr(gpu_hold, "spawn", lambda smi_id, mode, card, parent: started.append(Ballast(int(card))) or started[-1])
    monkeypatch.setattr(gpu_wait, "cuda_uuids", lambda: {c: f"GPU-{c}" for c in CARDS})
    monkeypatch.setattr(gpu_wait, "query_free_mb", lambda: dict.fromkeys(CARDS, 40000))
    monkeypatch.setattr(gpu_wait, "ecc_bad_gpus", set)
    monkeypatch.setattr(gpu_wait, "WAKE_S", 0.05)
    monkeypatch.setattr(gpu_wait, "RETRY_S", 0.3)
    return started


def kept_cards():
    return {card for card, *_ in gpu_wait.held_claims()}


def test_the_head_of_the_line_keeps_each_card_it_claims_until_it_has_them_all(locks, pipes, ballasts, monkeypatch):
    others = {card: gpu_wait.claim_card(card, 1, ["other"], pipes()) for card in (1, 2)}
    kept, life = {}, pipes()
    assert gpu_wait.keep(kept, 1024, 2, set(), ["job"], life) is None
    assert list(kept) == [0] and [b.card for b in ballasts] == [0] and not ballasts[0].stopped
    assert gpu_wait.claim_card(0, 1, ["late"], pipes()) is None   # kept: nobody else takes it
    assert gpu_wait.keep(kept, 1024, 2, set(), ["job"], life) is None and len(ballasts) == 1
    gpu_wait.end(others[2])
    wait_for(lambda: not gpu_wait.held(gpu_wait.claim_lock(2)))
    taken = gpu_wait.keep(kept, 1024, 2, set(), ["job"], life)
    assert [card for card, _ in taken] == [0, 2] and kept == {} and ballasts[0].stopped
    assert {card for card, *_ in gpu_wait.held_claims()} == {0, 1, 2}


def test_the_head_puts_no_ballast_on_a_card_someone_is_on(locks, pipes, ballasts):
    gpu_wait.claim_card(2, 1, ["other"], pipes())
    ballasts.busy = {1}
    kept = {}
    assert gpu_wait.keep(kept, 1024, 3, set(), ["job"], pipes()) is None
    assert set(kept) == {0, 1} and [b.card for b in ballasts] == [0]
    gpu_wait.let_go(kept)


def test_the_head_lets_go_of_a_card_whose_vram_does_not_come_back_or_that_went_bad(locks, pipes, ballasts, monkeypatch):
    other = gpu_wait.claim_card(2, 1, ["other"], pipes())
    kept, life = {}, pipes()
    assert gpu_wait.keep(kept, 1024, 3, set(), ["job"], life) is None and set(kept) == {0, 1}
    gpu_wait.end(other)
    wait_for(lambda: not gpu_wait.held(gpu_wait.claim_lock(2)))
    free = {0: 40000, 1: 40000, 2: 40000}
    monkeypatch.setattr(gpu_wait, "query_free_mb", lambda: dict(free))
    real_claim = gpu_wait.claim_up_to

    def claim_then_outsider_on_1(*a):   # an outsider loads onto CUDA 1 while CUDA 2 is claimed
        taken = real_claim(*a)
        free[1] = 500
        return taken
    monkeypatch.setattr(gpu_wait, "claim_up_to", claim_then_outsider_on_1)
    assert gpu_wait.keep(kept, 1024, 3, set(), ["job"], life) is None and set(kept) == {0, 2}
    assert all(b.stopped for b in ballasts)
    wait_for(lambda: kept_cards() == {0, 2})
    assert gpu_wait.keep(kept, 1024, 3, {0}, ["job"], life) is None and set(kept) == {2}   # CUDA 0 went bad
    wait_for(lambda: kept_cards() == {2})
    gpu_wait.let_go(kept)
    wait_for(unclaimed)


def test_the_head_keeps_its_cards_while_nvidia_smi_does_not_answer(locks, pipes, ballasts, monkeypatch):
    kept, answer = {}, {"free": dict.fromkeys(CARDS, 40000)}
    monkeypatch.setattr(gpu_wait, "query_free_mb", lambda: dict(answer["free"]))
    real_claim = gpu_wait.claim_up_to

    def claim_then_no_answer(*a):
        taken = real_claim(*a)
        answer["free"] = {}
        return taken
    monkeypatch.setattr(gpu_wait, "claim_up_to", claim_then_no_answer)
    assert gpu_wait.keep(kept, 1024, 2, set(), ["job"], pipes()) is None
    assert set(kept) == {0, 1} and kept_cards() == {0, 1}
    gpu_wait.let_go(kept)


def waiting(monkeypatch, turns, **kw):
    """``wait_and_claim_gpus`` with --ahead for three cards, its launch's ``turn`` the next of ``turns`` at each
    look (the last one from then on); ``lines``: each heartbeat with the cards claimed then, and ``on_log`` called
    with it."""
    turns = list(turns)
    monkeypatch.setattr(gpu_wait, "turn", lambda: turns.pop(0) if len(turns) > 1 else turns[0])
    lines = []

    def log(m, **k):
        lines.append((m, kept_cards()))
        kw.get("on_log", lambda m: None)(m)
    taken = gpu_wait.wait_and_claim_gpus(1, num_gpus=3, interval_s=kw.get("interval_s", 0.2), timeout_s=kw.get("timeout_s", 30),
                                         log=log, cmd=["job"], life=kw["life"], ahead=True, race=kw.get("race"))
    return taken, lines


def test_a_launch_waits_while_one_stands_ahead_and_keeps_nothing_meanwhile(locks, pipes, ballasts, monkeypatch):
    """At the head it keeps a card; once a launch stands ahead it lets it go and claims nothing,
    without waiting for the next poll; once that launch is gone it claims again."""
    line = {"turn": ([], True)}
    other = gpu_wait.claim_card(2, 1, ["other"], pipes())

    def on_log(n):
        if n == 1:
            line["turn"] = (["urgent"], True)
        elif n == 2:
            line["turn"] = ([], True)
            gpu_wait.end(other)
    monkeypatch.setattr(gpu_wait, "turn", lambda: line["turn"])
    lines = []

    def log(m, **k):
        lines.append((m, kept_cards()))
        on_log(len(lines))
    taken = gpu_wait.wait_and_claim_gpus(1, num_gpus=3, interval_s=0.2, timeout_s=30, log=log,
                                         cmd=["job"], life=pipes(), ahead=True)
    assert [card for card, _ in taken] == [0, 1, 2]
    assert "2 of 3 card(s)" in lines[0][0] and lines[0][1] == {0, 1, 2}
    assert "behind urgent in line" in lines[1][0] and lines[1][1] == {2}


def test_a_launch_that_has_claimed_through_another_gpu_wait_lets_its_kept_cards_go(locks, pipes, ballasts, monkeypatch):
    other = gpu_wait.claim_card(2, 1, ["other"], pipes())
    taken, lines = waiting(monkeypatch, [([], True), ([], True), ([], False)], timeout_s=2, life=pipes())
    assert taken is None and "2 of 3" in lines[0][0] and "no 3 claimable" in lines[-1][0]
    wait_for(lambda: kept_cards() == {2})
    gpu_wait.end(other)


def test_a_head_whose_cards_do_not_grow_lets_them_go_and_claims_all_at_once_from_then_on(locks, pipes, ballasts,
                                                                                       monkeypatch):
    monkeypatch.setattr(gpu_wait, "KEEP_S", 0.3)
    other = gpu_wait.claim_card(2, 1, ["other"], pipes())

    def on_log(m):
        if "let them go" in m:
            wait_for(lambda: kept_cards() == {2})
            gpu_wait.end(other)
    taken, lines = waiting(monkeypatch, [([], True)], on_log=on_log, interval_s=0.05, life=pipes())
    assert [card for card, _ in taken] == [0, 1, 2] and "keeping them for the rest" in lines[0][0]


def test_kept_cards_are_let_go_on_timeout_and_when_another_box_runs_the_job(tmp_path, locks, pipes, ballasts,
                                                                            monkeypatch):
    gpu_wait.claim_card(2, 1, ["other"], pipes())
    taken, _ = waiting(monkeypatch, [([], True)], timeout_s=0.3, life=pipes())
    assert taken is None
    wait_for(lambda: kept_cards() == {2})
    race = tmp_path / "race"

    def won_elsewhere(m):
        assert kept_cards() == {0, 1, 2} and gpu_wait.win(str(race))
    with pytest.raises(gpu_wait.RaceLost):
        waiting(monkeypatch, [([], True)], on_log=won_elsewhere, race=str(race), interval_s=60, life=pipes())
    wait_for(lambda: kept_cards() == {2})


def test_a_wait_woken_by_a_claim_that_ended_tries_again_a_little_later(locks, pipes, monkeypatch):
    """The card a claim let go may not show its VRAM free yet; it is tried again ``RETRY_S`` on,
    not at the next poll an hour later."""
    monkeypatch.setattr(gpu_wait, "WAKE_S", 0.05)
    monkeypatch.setattr(gpu_wait, "RETRY_S", 0.3)
    monkeypatch.setattr(gpu_wait, "ecc_bad_gpus", set)
    others = [gpu_wait.claim_card(card, 1, ["other"], pipes()) for card in CARDS]
    looks = []

    def free():
        if not gpu_wait.held(gpu_wait.claim_lock(1)):
            looks.append(1)
        return {card: 40000 if len(looks) > 1 else 0 for card in CARDS}
    monkeypatch.setattr(gpu_wait, "query_free_mb", free)
    taken = gpu_wait.wait_and_claim_gpus(1, interval_s=3600, timeout_s=5, log=lambda m, **k: gpu_wait.end(others[1]),
                                         cmd=["job"], life=pipes())
    assert [card for card, _ in taken] == [1]


def test_of_gpu_waits_racing_on_several_boxes_one_runs_the_job(tmp_path, cli, run):
    race = tmp_path / "race"
    first = run("sleep", "60", num_gpus=1, args=("--race", str(race)))
    wait_for(lambda: gpu_wait.argv_of(first.pid) == ["sleep", "60"])
    assert (race / "won" / "by").read_text().split()[1:3] == ["pid", str(first.pid)]
    late = subprocess.run([*cli, "--need-gb", "1", "--race", str(race), "--", "sleep", "60"],
                          capture_output=True, text=True, timeout=30)
    assert late.returncode == gpu_wait.RACE_LOST and "runs the job" in late.stderr
    assert {card for card, *_ in gpu_wait.held_claims()} == {0}


# ── no copies between cards ────────────────────────────────────────────────────────────


def job_env(pid):
    return dict(kv.split(b"=", 1) for kv in Path(f"/proc/{pid}/environ").read_bytes().split(b"\0") if b"=" in kv)


def test_a_job_on_several_cards_copies_through_host_memory_and_a_one_card_job_runs_as_it_is(tmp_path, run):
    env = {k: v for k, v in os.environ.items() if k not in ("NCCL_P2P_DISABLE", "SGLANG_SKIP_P2P_CHECK")}
    env.update(XDG_CACHE_HOME=str(tmp_path), LD_PRELOAD="/opt/other.so")
    two = run("sleep", "60", num_gpus=2, env=env)
    wait_for(lambda: gpu_wait.argv_of(two.pid) == ["sleep", "60"])
    e = job_env(two.pid)
    first, *rest = e[b"LD_PRELOAD"].decode().split()
    assert Path(first).parent == tmp_path / "claude-board" and rest == ["/opt/other.so"]
    assert e[b"NCCL_P2P_DISABLE"] == b"1" and e[b"SGLANG_SKIP_P2P_CHECK"] == b"1"
    shim = ctypes.CDLL(first)   # the runtime is told no card reaches another
    can = ctypes.c_int(1)
    assert shim.cudaDeviceCanAccessPeer(ctypes.byref(can), 0, 1) == 0 and can.value == 0
    two.kill()
    two.wait()
    one = run("sleep", "60", num_gpus=1, env=env)
    wait_for(lambda: gpu_wait.argv_of(one.pid) == ["sleep", "60"])
    e = job_env(one.pid)
    assert e[b"LD_PRELOAD"] == b"/opt/other.so" and b"NCCL_P2P_DISABLE" not in e
