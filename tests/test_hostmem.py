"""Tests for scripts/hostmem.py: reading the kernel's memory files, and the log it appends to."""
import json
import os

import pytest

import hostmem

BUDDY = """Node 0, zone      DMA      0      0      0      0      0      0      0      0      1      1      2
Node 0, zone   Normal     10      0      0      0      0      0      0      0      0      3      1
Node 1, zone   Normal      5      0      0      0      0      0      0      0      0      0      2
"""


def test_large_free_memory_is_the_nodes_normal_zone_in_blocks_of_2_mib_and_up():
    assert hostmem.large_free_kb(BUDDY, 0, 4) == (3 * 512 + 1 * 1024) * 4   # DMA's blocks and order 0 left out
    assert hostmem.large_free_kb(BUDDY, 1, 4) == 2 * 1024 * 4


def test_psi_lines_become_shares_and_a_running_total():
    psi = hostmem.parse_psi("some avg10=1.50 avg60=0.50 avg300=0.10 total=300\n"
                            "full avg10=1.00 avg60=0.25 avg300=0.05 total=200\n")
    assert psi == {"some_avg10": 1.5, "some_avg60": 0.5, "full_avg10": 1.0, "full_avg60": 0.25, "full_total_us": 200}


def test_each_run_appends_one_line_to_the_months_log(tmp_path, monkeypatch):
    samples = iter([{"t": 1}, {"t": 2}])
    monkeypatch.setattr(hostmem, "sample", lambda: next(samples))
    for _ in range(2):
        hostmem.main(["hostmem.py", str(tmp_path / "log")])
    (log,) = (tmp_path / "log").glob("*.jsonl")
    assert [json.loads(line) for line in log.read_text().splitlines()] == [{"t": 1}, {"t": 2}]


@pytest.mark.skipif(not os.path.exists("/proc/pressure/memory"), reason="kernel without PSI")
def test_a_sample_of_this_box_carries_every_part():
    s = hostmem.sample()
    assert set(s) == {"t", "psi", "load1", "mem", "pinned_kB", "nodes", "vm", "top"}
    assert set(s["mem"]) == set(hostmem.MEM_KEYS) and s["mem"]["MemTotal"] > 0 and s["nodes"] and "full_avg60" in s["psi"]
