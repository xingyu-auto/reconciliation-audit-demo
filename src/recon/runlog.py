"""run.log writer: '<ISO time> [TAG] message'. WARN and ERROR are echoed to stderr."""

from __future__ import annotations

import sys
from datetime import datetime
from pathlib import Path
from typing import TextIO


class RunLog:
    def __init__(self, path: Path, stderr: TextIO | None = None):
        self._fh = path.open("a", encoding="utf-8", newline="\n")
        self._stderr = stderr if stderr is not None else sys.stderr
        self.warn_count = 0
        self.error_count = 0

    def _write(self, tag: str, msg: str) -> None:
        line = f"{datetime.now().astimezone().isoformat(timespec='milliseconds')} [{tag}] {msg}"
        self._fh.write(line + "\n")
        self._fh.flush()
        if tag in ("WARN", "ERROR"):
            if tag == "WARN":
                self.warn_count += 1
            else:
                self.error_count += 1
            try:
                print(f"[{tag}] {msg}", file=self._stderr, flush=True)
            except (OSError, ValueError):
                pass

    def step(self, msg: str) -> None:
        self._write("STEP", msg)

    def info(self, msg: str) -> None:
        self._write("INFO", msg)

    def warn(self, msg: str) -> None:
        self._write("WARN", msg)

    def error(self, msg: str) -> None:
        self._write("ERROR", msg)

    def summary(self, msg: str) -> None:
        self._write("SUMMARY", msg)

    def close(self) -> None:
        self._fh.close()
