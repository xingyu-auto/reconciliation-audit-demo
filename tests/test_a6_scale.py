"""A6: `recon run` (Mock) on `generate --charges 10000 --dense` finishes within 60 s and matches truth.json 100%.

Timing covers the `recon run` child process from start to exit (report and audit included,
data generation excluded). Machine facts (CPU, RAM, Python) are recorded as junit properties and,
when the batch runner sets RECON_BATCH_DIR, in <batch>/a6_scale.json.
"""

from __future__ import annotations

import ctypes
import json
import os
import platform
import subprocess
import sys
import time
from pathlib import Path

import pytest

from conftest import (PYTHON, compare_truth, generate, load_truth, needs_recon, read_csv, recon_env)

pytestmark = [needs_recon, pytest.mark.slow]

LIMIT_S = 60.0
SEED = 42


def cpu_name() -> str:
    if sys.platform == "win32":
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"HARDWARE\DESCRIPTION\System\CentralProcessor\0") as k:
                return str(winreg.QueryValueEx(k, "ProcessorNameString")[0]).strip()
        except OSError:
            pass
    return platform.processor() or platform.machine()


def total_ram_gb() -> float | None:
    if sys.platform != "win32":
        return None

    class MemoryStatusEx(ctypes.Structure):
        _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("sullAvailExtendedVirtual", ctypes.c_ulonglong)]

    st = MemoryStatusEx()
    st.dwLength = ctypes.sizeof(st)
    if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(st)):
        return None
    return round(st.ullTotalPhys / 2**30, 1)


MEASURE_PEAK = (
    "import atexit, ctypes, os, runpy, sys\n"
    "class C(ctypes.Structure):\n"
    "    _fields_ = [('cb', ctypes.c_ulong), ('PageFaultCount', ctypes.c_ulong)] + [(n, ctypes.c_size_t) for n in (\n"
    "        'PeakWorkingSetSize', 'WorkingSetSize', 'QuotaPeakPagedPoolUsage', 'QuotaPagedPoolUsage',\n"
    "        'QuotaPeakNonPagedPoolUsage', 'QuotaNonPagedPoolUsage', 'PagefileUsage', 'PeakPagefileUsage')]\n"
    "def _peak():\n"
    "    c = C(); c.cb = ctypes.sizeof(c)\n"
    "    k32 = ctypes.windll.kernel32; k32.GetCurrentProcess.restype = ctypes.c_void_p\n"
    "    if ctypes.windll.psapi.GetProcessMemoryInfo(ctypes.c_void_p(k32.GetCurrentProcess()), ctypes.byref(c), c.cb):\n"
    "        open(os.environ['RECON_PEAK_FILE'], 'w').write(str(c.PeakWorkingSetSize))\n"
    "atexit.register(_peak)\n"
    "sys.argv = ['recon'] + sys.argv[1:]\n"
    "runpy.run_module('recon', run_name='__main__', alter_sys=True)\n"
)


def peak_working_set_mb(case: Path, work: Path) -> float | None:
    """Peak working set of the real interpreter in a separate, untimed run (on Windows a venv python.exe is a
    launcher, so the timed child's own counters would only show the launcher)."""
    if sys.platform != "win32":
        return None
    peak_file = work / "peak.txt"
    proc = subprocess.run([PYTHON, "-c", MEASURE_PEAK, "run", "--config", str(case / "recon.toml"),
                           "--out-root", str(work / "mem_runs"), "--state-dir", str(work / "mem_state")],
                          cwd=work, capture_output=True, text=True, env=recon_env({"RECON_PEAK_FILE": str(peak_file)}),
                          timeout=600)
    if proc.returncode != 0 or not peak_file.is_file():
        return None
    return round(int(peak_file.read_text(encoding="ascii")) / 2**20, 1)


def test_a6_scale_dense_10000(tmp_path, record_property):
    case = tmp_path / "case"
    t0 = time.perf_counter()
    generate(case, SEED, "--charges", "10000", "--dense", cwd=tmp_path, timeout=900)
    gen_s = time.perf_counter() - t0
    truth = load_truth(case)

    out_root, state_dir = tmp_path / "runs", tmp_path / "state"
    cmd = [PYTHON, "-m", "recon", "run", "--config", str(case / "recon.toml"), "--out-root", str(out_root),
           "--state-dir", str(state_dir)]
    t0 = time.perf_counter()
    proc = subprocess.Popen(cmd, cwd=tmp_path, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                            encoding="utf-8", errors="replace", env=recon_env())
    stdout, stderr = proc.communicate(timeout=600)
    run_s = time.perf_counter() - t0

    peak_mb = peak_working_set_mb(case, tmp_path)
    run_dirs = [p for p in out_root.iterdir() if p.is_dir()] if out_root.is_dir() else []
    issues = (compare_truth(read_csv(run_dirs[0] / "results.csv")[1], truth) if proc.returncode == 0
              and len(run_dirs) == 1 else ["run did not produce exactly one run dir"])
    facts = {
        "seed": SEED, "params": truth.get("params"), "components": len(truth["components"]),
        "generate_seconds": round(gen_s, 2), "run_seconds": round(run_s, 2), "limit_seconds": LIMIT_S,
        "run_exit_code": proc.returncode, "truth_mismatches": len(issues), "peak_working_set_mb": peak_mb,
        "cpu": cpu_name(), "logical_cpus": os.cpu_count(), "ram_gb": total_ram_gb(),
        "python": sys.version.split()[0], "platform": platform.platform(),
    }
    for k, v in facts.items():
        record_property(f"a6_{k}", json.dumps(v) if isinstance(v, (dict, list)) else v)
    batch_dir = os.environ.get("RECON_BATCH_DIR")
    if batch_dir and Path(batch_dir).is_dir():
        (Path(batch_dir) / "a6_scale.json").write_text(json.dumps(facts, ensure_ascii=False, indent=1) + "\n",
                                                        encoding="utf-8")

    assert proc.returncode == 0, f"exit={proc.returncode}\n{stdout[-2000:]}\n{stderr[-4000:]}"
    assert not issues, f"{len(issues)} mismatches vs truth.json:\n" + "\n".join(issues[:30])
    assert run_s <= LIMIT_S, f"recon run took {run_s:.1f}s (limit {LIMIT_S}s); facts={facts}"
