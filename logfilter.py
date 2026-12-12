"""Command execution and log compression for ``sniper.py exec``."""
from __future__ import annotations

import hashlib
import os
import re
import signal
import subprocess
import tempfile
import time
from pathlib import Path

READ_CAP = 8 * 1024 * 1024  # bytes of a log loaded into memory (head + tail)
KEEP_LOGS = 20
CONTEXT = 5
BLOCK_CAP = 60

_ANSI = re.compile(
    r"\x1b\[[0-?]*[ -/]*[@-~]"              # CSI: colours, cursor movement
    r"|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)"   # OSC: titles, hyperlinks
    r"|\x1b[@-Z\\-_]"                       # two-byte escapes
)
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

_PASSING = re.compile(
    r"^\S+::\S+ PASSED(\s+\[ *\d+%\])?$"            # pytest -v
    r"|^\S*\s*[.sxX]+\s+\[ *\d+%\]$"                # pytest progress dots
    r"|^.+ \.\.\. ok$"                              # unittest -v, cargo test
    r"|^\s*[✓✔√] .*$"                # jest, vitest, mocha
    r"|^\s*PASS\s+\S+.*$|^PASS$"                    # jest file line, go
    r"|^=== RUN\s|^\s*--- PASS:|^ok\s+\S+\s+[\d.]+s"  # go test
    r"|^ok \d+\b"                                   # TAP
)
_FAILURE = re.compile(
    r"^Traceback \(most recent call last\):"
    r"|^=+ (FAILURES|ERRORS) =+$"
    r"|^_{3,} .+ _{3,}$"
    r"|^(FAIL|ERROR): "
    r"|^\s*--- FAIL:"
    r"|^\s*[✕✗×] "
    r"|^\s*● .+ › "
    r"|\b(error|Error|ERROR)\b\s*(\[\w+\])?:"
    r"|^\S+\.\w+:\d+(:\d+)?: (error|fatal error)"
    r"|^npm ERR!|^panic: |^thread '.*' panicked"
    r"|\b\w*(Error|Exception): "
)
_BOUNDARY = re.compile(r"^_{3,} .+ _{3,}$|^={3,} .+ ={3,}$|^={20,}$")
_COUNTED = re.compile(
    r"^_{3,} .+ _{3,}$|^(FAIL|ERROR): |^\s*--- FAIL:|^\s*[✕✗×] "
    r"|^\S+\.\w+:\d+(:\d+)?: (error|fatal error)|^Traceback \(most recent call last\):"
)


def log_dir() -> Path:
    """Private per-user directory holding full, uncompressed outputs."""
    uid = os.getuid() if hasattr(os, "getuid") else "user"
    path = Path(tempfile.gettempdir()) / f"sniper-{uid}"
    path.mkdir(mode=0o700, exist_ok=True)
    return path


def new_log(prefix: str, key: str, suffix: str) -> Path:
    """A fresh file in :func:`log_dir`; the oldest beyond ``KEEP_LOGS`` are removed."""
    directory = log_dir()
    old = sorted(directory.glob(f"{prefix}-*"), key=lambda p: p.stat().st_mtime)
    for stale in old[:-KEEP_LOGS + 1] if len(old) >= KEEP_LOGS else []:
        stale.unlink(missing_ok=True)
    digest = hashlib.sha256(f"{key}{time.time_ns()}".encode()).hexdigest()[:10]
    return directory / f"{prefix}-{digest}{suffix}"


def run(command: str | list[str], timeout: float) -> tuple[int, Path]:
    """Run ``command`` with stdout+stderr streamed to a log file.

    A string runs through the shell; a list is executed directly. stdin is
    closed so an interactive prompt cannot hang the caller. On timeout the
    whole process group is killed and the exit code is 124.
    """
    log = new_log("exec", str(command), ".log")
    with open(log, "wb") as sink:
        process = subprocess.Popen(
            command, shell=isinstance(command, str), stdout=sink,
            stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, start_new_session=True,
        )
        try:
            code = process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                process.kill()
            process.wait()
            sink.write(f"\n[sniper: killed after {timeout:g}s timeout]\n".encode())
            return 124, log
    return (128 - code if code < 0 else code), log


def read_log(path: Path) -> str:
    """Read a log, keeping only the head and tail of very large files."""
    size = path.stat().st_size
    with open(path, "rb") as handle:
        if size <= READ_CAP:
            data = handle.read()
        else:
            head = handle.read(READ_CAP // 2)
            handle.seek(size - READ_CAP // 2)
            data = head + b"\n[sniper: middle of log skipped]\n" + handle.read()
    return data.decode("utf-8", "replace")


def clean(raw: str) -> list[str]:
    """Strip ANSI and control characters; keep only the final carriage-return frame."""
    lines = []
    for line in _ANSI.sub("", raw).replace("\r\n", "\n").split("\n"):
        line = _CONTROL.sub("", line.rsplit("\r", 1)[-1]).rstrip()
        lines.append(line)
    while lines and not lines[-1]:
        lines.pop()
    return lines


def collapse(lines: list[str]) -> list[str]:
    """Fold consecutive repeats of a 1-8 line block into one copy plus ``[xN]``."""
    out: list[str] = []
    i, n = 0, len(lines)
    while i < n:
        for width in range(1, 9):
            block = lines[i:i + width]
            if len(block) < width or not any(block):
                continue
            repeats = 1
            while lines[i + repeats * width:i + (repeats + 1) * width] == block:
                repeats += 1
            if repeats > 1:
                out.extend(block)
                unit = "line" if width == 1 else f"{width}-line block"
                out.append(f"  [previous {unit} repeated x{repeats}]")
                i += repeats * width
                break
        else:
            out.append(lines[i])
            i += 1
    return out


def strip_passing(lines: list[str]) -> tuple[list[str], int]:
    kept = [line for line in lines if not _PASSING.search(line)]
    return kept, len(lines) - len(kept)


def first_failure(lines: list[str]) -> tuple[int, int] | None:
    """Half-open line range of the first failure block, or ``None``."""
    start = next((i for i, line in enumerate(lines) if _FAILURE.search(line)), None)
    if start is None:
        return None
    if re.match(r"^=+ (FAILURES|ERRORS) =+$", lines[start]) and start + 1 < len(lines):
        start += 1
    limit = min(len(lines), start + BLOCK_CAP)
    end = start + 1
    if lines[start].startswith("Traceback"):
        while end < limit and (not lines[end] or lines[end][0].isspace()):
            end += 1
        return start, min(end + 1, limit)
    saw_text = False
    while end < limit:
        line = lines[end]
        if _BOUNDARY.search(line):
            break
        if not line and saw_text and not _BOUNDARY.search(lines[start]):
            break
        saw_text = saw_text or bool(line)
        end += 1
    return start, end


def compress(raw: str, exit_code: int, log: Path | None = None) -> str:
    """Reduce command output to what a reader needs.

    Success: cleaned, de-duplicated output minus passing-test lines.
    Failure: the first failure block with five lines of context either side
    and the final summary line. With no recognisable failure marker the whole
    cleaned output is returned so nothing is hidden.
    """
    cleaned = clean(raw)
    lines, passed = strip_passing(collapse(cleaned))
    header = [f"exit={exit_code}"]
    if passed:
        header.append(f"{passed} passing lines hidden")
    block = first_failure(lines) if exit_code else None
    if block is None:
        body = lines
    else:
        start, end = block
        failures = sum(1 for line in lines if _COUNTED.search(line))
        if failures > 1:
            header.append(f"first of {failures} failures")
        lo, hi = max(0, start - CONTEXT), min(len(lines), end + CONTEXT)
        body = lines[lo:hi]
        tail = next((line for line in reversed(lines) if line), "")
        if hi < len(lines) and tail:
            body += [f"[... {len(lines) - hi} lines ...]", tail]
    if log is not None and (block is not None or passed):
        header.append(f"full log {log} ({len(cleaned)} lines)")
    return "\n".join([" | ".join(header)] + body)
