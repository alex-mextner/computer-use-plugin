"""The shim's rotating access-log writer under partial writes, write errors and a file left without its last newline."""

from __future__ import annotations

import errno
import os
from pathlib import Path

import pytest

from computerlib.targets.chatgpt.accessview import parse_line
from computerlib.targets.chatgpt.shim import accesslog
from computerlib.targets.chatgpt.shim.accesslog import RotatingLog

T = "2026-11-08T10:00:00.000Z"


def line(n: int) -> str:
    return f"{T} 200 GET /p{n} 1ms client=other"


class Writer:
    """An `os.write` that takes at most `chunk` bytes per call and then fails with `error` once `budget` bytes were accepted."""

    def __init__(self, chunk: int, budget: int | None = None) -> None:
        self.chunk = chunk
        self.budget = budget
        self.real = os.write

    def __call__(self, fd: int, data: bytes | memoryview) -> int:
        if self.budget is not None and self.budget <= 0:
            raise OSError(errno.ENOSPC, "No space left on device")
        take = min(self.chunk, len(data), self.budget if self.budget is not None else len(data))
        written = self.real(fd, bytes(data[:take]))
        if self.budget is not None:
            self.budget -= written
        return written


def records(path: Path) -> list[str | None]:
    return [None if parse_line(text) is None else text for text in path.read_text().splitlines()]


def test_a_short_write_is_completed_and_the_record_stays_intact(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    log = RotatingLog(tmp_path / "access.log", max_bytes=10_000, keep=1)
    monkeypatch.setattr(accesslog.os, "write", Writer(chunk=7))
    log.write(line(1))
    log.write(line(2))
    log.close()
    assert log.dropped == 0
    assert records(tmp_path / "access.log") == [line(1), line(2)]


def test_a_zero_byte_write_is_an_error_not_an_endless_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    log = RotatingLog(tmp_path / "access.log", max_bytes=10_000, keep=1)
    monkeypatch.setattr(accesslog.os, "write", Writer(chunk=0))
    log.write(line(1))
    log.close()
    assert log.dropped == 1
    assert "cannot write the access log" in capsys.readouterr().err


def test_a_short_write_then_enospc_drops_one_line_and_the_next_record_starts_on_its_own_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "access.log"
    log = RotatingLog(path, max_bytes=10_000, keep=1)
    log.write(line(0))
    with monkeypatch.context() as failing:
        failing.setattr(accesslog.os, "write", Writer(chunk=5, budget=12))
        log.write(line(1))
        assert log.dropped == 1
        log.write(line(2))
        assert log.dropped == 2
    assert capsys.readouterr().err.count("cannot write the access log") == 1
    log.write(line(3))
    log.close()
    assert log.dropped == 0  # recovered
    parsed = records(path)
    assert parsed[0] == line(0) and parsed[-1] == line(3)
    assert parsed[1] is None  # the fragment is its own garbage line
    assert path.read_text().endswith("\n") and "\n\n" not in path.read_text()


def test_a_file_that_ends_without_a_newline_is_repaired_before_the_next_record(tmp_path: Path) -> None:
    path = tmp_path / "access.log"
    path.write_text(line(0) + "\n" + line(1)[:20])  # a crash in the middle of a record
    log = RotatingLog(path, max_bytes=10_000, keep=1)
    log.write(line(2))
    log.close()
    assert records(path) == [line(0), None, line(2)]


def test_a_terminated_file_gets_no_extra_blank_line(tmp_path: Path) -> None:
    path = tmp_path / "access.log"
    path.write_text(line(0) + "\n")
    log = RotatingLog(path, max_bytes=10_000, keep=1)
    log.write(line(1))
    log.close()
    assert path.read_text() == line(0) + "\n" + line(1) + "\n"


def test_a_rotation_after_a_partial_write_starts_a_clean_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "access.log"
    size = len(line(1)) + 1
    log = RotatingLog(path, max_bytes=2 * size + 2, keep=2)
    log.write(line(0))
    with monkeypatch.context() as failing:
        failing.setattr(accesslog.os, "write", Writer(chunk=5, budget=5))
        log.write(line(1))
    log.write(line(2))  # does not fit next to the fragment: rotates, and the fresh file must not start with a newline
    log.close()
    assert path.read_text() == line(2) + "\n"
    assert records(Path(f"{path}.1"))[-1] is None
