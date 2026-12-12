"""A1: `recon demo` works offline, prints `[TRUTH] ... result=PASS`, and finishes within 10 seconds (contract 14).

Offline is enforced inside the child process: a `-c` launcher replaces socket connect/resolve
functions with ones that raise before running `recon` as `__main__`.
"""

from __future__ import annotations

import re
import time
from pathlib import Path

import pytest

from conftest import (DEMO_DIR, GEN_FILES, compare_truth, describe_proc, load_truth, needs_recon, read_csv,
                      run_cli)

pytestmark = needs_recon

LIMIT_S = 10.0
BLOCK_NET = (
    "import socket\n"
    "def _blocked(*a, **k):\n"
    "    raise OSError('network access blocked by test harness')\n"
    "socket.socket.connect = _blocked\n"
    "socket.socket.connect_ex = _blocked\n"
    "socket.socket.sendto = _blocked\n"
    "socket.create_connection = _blocked\n"
    "socket.getaddrinfo = _blocked\n"
)
LAUNCH_RECON = BLOCK_NET + (
    "import runpy, sys\n"
    "sys.argv = ['recon'] + sys.argv[1:]\n"
    "runpy.run_module('recon', run_name='__main__', alter_sys=True)\n"
)
TRUTH_RE = re.compile(r"\[TRUTH\] components=(\d+) mismatches=(\d+) scenarios=(\d+) result=(PASS|FAIL)")


def run_demo_offline(cwd: Path, *args) -> tuple[object, float]:
    t0 = time.perf_counter()
    proc = run_cli(["demo", *args], cwd, prefix=["-c", LAUNCH_RECON], timeout=120)
    return proc, time.perf_counter() - t0


def test_network_block_is_effective(tmp_path):
    """Self-test: the launcher's preamble really blocks outbound connections and name resolution."""
    probe = BLOCK_NET + (
        "import socket\n"
        "for fn in (lambda: socket.create_connection(('127.0.0.1', 9), timeout=1),\n"
        "           lambda: socket.getaddrinfo('example.com', 443),\n"
        "           lambda: socket.socket().connect(('127.0.0.1', 9))):\n"
        "    try:\n"
        "        fn(); print('LEAK')\n"
        "    except OSError as e:\n"
        "        print('BLOCKED' if 'blocked by test harness' in str(e) else 'OTHER')\n"
    )
    proc = run_cli([], tmp_path, prefix=["-c", probe])
    assert proc.stdout.split() == ["BLOCKED"] * 3, describe_proc(proc)


@pytest.fixture(scope="module")
def demo_run(tmp_path_factory):
    work = tmp_path_factory.mktemp("a1_demo")
    proc, elapsed = run_demo_offline(work, "--input-dir", work / "in", "--out-root", work / "runs",
                                     "--state-dir", work / "state")
    return work, proc, elapsed


def test_demo_offline_passes_within_limit(demo_run, record_property):
    work, proc, elapsed = demo_run
    record_property("a1_demo_seconds", round(elapsed, 2))
    assert proc.returncode == 0, describe_proc(proc)
    assert elapsed <= LIMIT_S, f"recon demo took {elapsed:.2f}s (limit {LIMIT_S}s)"


def test_demo_stdout_done_then_truth_line(demo_run):
    work, proc, _ = demo_run
    lines = [ln for ln in proc.stdout.splitlines() if ln.strip()]
    done = [i for i, ln in enumerate(lines) if ln.startswith("[DONE] run_dir=")]
    truth_idx = [i for i, ln in enumerate(lines) if ln.startswith("[TRUTH]")]
    assert len(done) == 1 and len(truth_idx) == 1 and truth_idx[0] == done[0] + 1, proc.stdout
    m = TRUTH_RE.fullmatch(lines[truth_idx[0]])
    assert m, lines[truth_idx[0]]
    truth = load_truth(work / "in")
    assert int(m.group(1)) == len(truth["components"])
    assert int(m.group(2)) == 0
    assert int(m.group(3)) == len(truth["scenarios"])
    assert m.group(4) == "PASS"


def test_demo_input_equals_committed_demo_data(demo_run):
    work, proc, _ = demo_run
    assert proc.returncode == 0, describe_proc(proc)
    for name in GEN_FILES:
        assert (work / "in" / name).read_bytes() == (DEMO_DIR / name).read_bytes(), name


def test_demo_results_match_truth_independently(demo_run):
    work, proc, _ = demo_run
    run_dirs = [p for p in (work / "runs").iterdir() if p.is_dir()]
    assert len(run_dirs) == 1, run_dirs
    issues = compare_truth(read_csv(run_dirs[0] / "results.csv")[1], load_truth(work / "in"))
    assert not issues, "\n".join(issues[:30])


def test_demo_overwrites_input_dir_on_rerun(demo_run):
    work, _, _ = demo_run
    proc, _ = run_demo_offline(work, "--input-dir", work / "in", "--out-root", work / "runs2",
                               "--state-dir", work / "state2")
    assert proc.returncode == 0, describe_proc(proc)
    assert TRUTH_RE.search(proc.stdout).group(4) == "PASS"


def test_demo_default_paths(tmp_path):
    """Contract 14: default <output>/demo_input, <output>/runs, <output>/state relative to the working directory."""
    proc, _ = run_demo_offline(tmp_path)
    assert proc.returncode == 0, describe_proc(proc)
    out = tmp_path / "output"  # default output directory name (replaced by "output" on export)
    assert sorted(p.name for p in (out / "demo_input").iterdir()) == sorted(GEN_FILES)
    assert len([p for p in (out / "runs").iterdir() if p.is_dir()]) == 1
    assert (out / "state" / "recon.db").is_file()
