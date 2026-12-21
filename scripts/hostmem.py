"""Append one line of this box's host-memory state to a monthly log; cron runs it every minute.

A shared box slows to a crawl when its tasks wait on memory, and by the time
someone looks, whoever pushed it there may be gone. One JSON line a minute
answers when it happened and whose processes held the memory then:

- ``psi``: ``/proc/pressure/memory``, the share of the last 10 s / 60 s in which
  some task (``some``) or every non-idle task (``full``) waited on memory, and
  ``full``'s running total in microseconds.
- ``mem``: ``/proc/meminfo`` fields in kB. ``MemAvailable`` counts page cache
  the kernel can drop; ``MemFree`` is what an allocation gets without reclaim, and
  ``Inactive(file)`` is the page cache reclaim takes first.
- ``pinned_kB``: pages pinned through ``pin_user_pages`` (pinned host memory such
  as a CUDA-registered buffer): the kernel can neither reclaim nor move them. A
  kernel counter, not one process's exact share.
- ``nodes``: per NUMA node, free kB and free kB in blocks of 2 MiB or more (the
  Normal zone's ``/proc/buddyinfo`` orders 9 and up on 4 KiB pages): plenty of
  free memory in small pieces still fails a huge-page or contiguous allocation.
- ``vm``: ``/proc/vmstat`` counters since boot (direct reclaim, compaction, NUMA
  migration, swap-out, OOM kills); a reader takes differences between lines.
- ``top``: the processes this account can see holding the most memory nothing
  can reclaim (anonymous plus shared memory), as ``[pid, user, anon kB, shmem kB,
  command]``.

Lines go to ``<dir>/<UTC year-month>.jsonl``. Keep ``<dir>`` on the box's own
disk, so a stalled network mount never blocks the sampler, and take a box-local
lock so a run stuck reading /proc does not pile up behind itself::

  * * * * * flock -n $HOME/tmp/hostmem/.lock timeout 50 python3 <this file> $HOME/tmp/hostmem
"""
from __future__ import annotations

import json
import os
import pwd
import sys
import time

VM_KEYS = ("pgscan_direct", "pgscan_kswapd", "allocstall_movable", "compact_stall", "compact_fail",
           "numa_hint_faults", "numa_pages_migrated", "thp_fault_fallback", "pswpout", "oom_kill")
MEM_KEYS = ("MemTotal", "MemFree", "MemAvailable", "Cached", "Inactive(file)", "Shmem", "AnonPages",
            "SReclaimable", "SwapTotal", "SwapFree", "Dirty")
TOP = 8
CMD_CHARS = 120


def read(path: str) -> str:
    with open(path) as f:
        return f.read()


def parse_psi(text: str) -> dict:
    """``some``/``full`` lines -> ``{"some_avg10": .., "full_avg60": .., "full_total_us": ..}``."""
    out = {}
    for line in text.splitlines():
        kind, *fields = line.split()
        kv = dict(f.split("=") for f in fields)
        out[f"{kind}_avg10"] = float(kv["avg10"])
        out[f"{kind}_avg60"] = float(kv["avg60"])
        if kind == "full":
            out["full_total_us"] = int(kv["total"])
    return out


def parse_kv(text: str, keys) -> dict:
    """``Name: value [kB]`` (meminfo, status) or ``name value`` (vmstat) lines, the keys asked for."""
    out = {}
    for line in text.splitlines():
        parts = line.replace(":", " ").split()
        if len(parts) >= 2 and parts[0] in keys:
            out[parts[0]] = int(parts[1])
    return out


def large_free_kb(buddyinfo: str, node: int, page_kb: int, min_order: int = 9) -> int:
    """Free kB of node ``node``'s Normal zone held in blocks of order ``min_order`` and up."""
    for line in buddyinfo.splitlines():
        head, _, counts = line.partition("zone")
        zone, *orders = counts.split()
        if zone == "Normal" and int(head.split()[1].rstrip(",")) == node:
            return sum(int(n) << o for o, n in enumerate(orders) if o >= min_order) * page_kb
    return 0


def nodes(page_kb: int) -> dict:
    base = "/sys/devices/system/node"
    buddy = read("/proc/buddyinfo")
    out = {}
    for name in sorted(os.listdir(base)):
        if name.startswith("node") and name[4:].isdigit():
            n = int(name[4:])
            free = 0
            for line in read(f"{base}/{name}/meminfo").splitlines():
                if line.split()[2:3] == ["MemFree:"]:
                    free = int(line.split()[3])
            out[n] = {"free_kB": free, "free_2M_kB": large_free_kb(buddy, n, page_kb)}
    return out


def top_processes() -> list:
    rows = []
    for pid in os.listdir("/proc"):
        if not pid.isdigit():
            continue
        try:
            st = parse_kv(read(f"/proc/{pid}/status"), ("Uid", "RssAnon", "RssShmem"))
            with open(f"/proc/{pid}/cmdline", "rb") as f:
                cmd = f.read(4 * CMD_CHARS).replace(b"\0", b" ").decode(errors="replace").strip()
        except OSError:   # gone, or not ours to read
            continue
        anon, shmem = st.get("RssAnon", 0), st.get("RssShmem", 0)
        if anon + shmem:
            rows.append((anon + shmem, int(pid), st.get("Uid", -1), anon, shmem, cmd[:CMD_CHARS]))
    rows.sort(reverse=True)
    out = []
    for _, pid, uid, anon, shmem, cmd in rows[:TOP]:
        try:
            user = pwd.getpwuid(uid).pw_name
        except KeyError:
            user = str(uid)
        out.append([pid, user, anon, shmem, cmd])
    return out


def sample() -> dict:
    page_kb = os.sysconf("SC_PAGE_SIZE") // 1024
    vm = parse_kv(read("/proc/vmstat"), VM_KEYS + ("nr_foll_pin_acquired", "nr_foll_pin_released"))
    pinned = vm.pop("nr_foll_pin_acquired", 0) - vm.pop("nr_foll_pin_released", 0)
    return {
        "t": int(time.time()),
        "psi": parse_psi(read("/proc/pressure/memory")),
        "load1": float(read("/proc/loadavg").split()[0]),
        "mem": parse_kv(read("/proc/meminfo"), MEM_KEYS),
        "pinned_kB": pinned * page_kb,
        "nodes": nodes(page_kb),
        "vm": vm,
        "top": top_processes(),
    }


def main(argv: list[str]) -> None:
    out_dir = argv[1]
    os.makedirs(out_dir, exist_ok=True)
    line = json.dumps(sample(), separators=(",", ":")) + "\n"
    path = os.path.join(out_dir, time.strftime("%Y-%m.jsonl", time.gmtime()))
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
    try:
        os.write(fd, line.encode())
    finally:
        os.close(fd)


if __name__ == "__main__":
    main(sys.argv)
