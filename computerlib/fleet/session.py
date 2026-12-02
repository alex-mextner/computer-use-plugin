"""One persistent MCP stdio session from the hub to one member: `ssh <target> <computer> mcp serve --local-only`.

WHY one long-lived session per member: Desktop Commander keeps its terminal sessions (the PIDs `start_process` returns) inside
its own process, so `read_process_output` and `interact_with_process` only work against the process that started the command.
Every call to a member goes through its single session, concurrent calls multiplexed by JSON-RPC id.
INVARIANTS: the hub speaks first (initialize), then `notifications/initialized`; ids of the hub's requests are its own integers,
so the model's ids never reach a member; a line from the member that is not a response (a notification, a server request) is
dropped (a server request is answered method-not-found so the member never waits for us); a member line larger than
MAX_LINE_BYTES ends the session instead of growing the hub's memory; the member's stderr is kept only as a short tail (read in
bounded pieces), and only what it said before the handshake ended is classified as an ssh/shell failure (afterwards it is mostly
Desktop Commander's own log). A caller may `abandon` a request: its waiter raises RequestCancelled and a late answer is dropped.
Nothing here retries a request that may have reached the member: a call whose answer is lost fails, and the caller
decides (a command may already have run). Only STARTING a session is retried (`start_with_retry`), and only for failures marked
`retryable` (refused, timed out, no route, connection dropped, ssh exit 255): nothing was sent to the member yet.
"""

from __future__ import annotations

import io
import itertools
import json
import subprocess
import threading
import time
from collections import deque
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import cast

from computerlib.jsonvalue import as_dict, is_object

ONLINE = "online"
STARTING = "starting"
OFFLINE = "offline"
PENDING_AUTH = "pending-auth"
UNREACHABLE = "unreachable"
DISABLED = "disabled"

MAX_LINE_BYTES = 32 * 1024 * 1024
_STDERR_TAIL = 2000
_STDERR_LINE_BYTES = 8192
_STREAM_BUFFER = 64 * 1024
_PROTOCOL = "2024-11-05"
IDENTITY_KEY = "computer/member"


class MemberError(Exception):
    """A member that cannot serve right now, with the state `list_machines` shows and a reason that names the cause.
    `retryable`: time may cure it (the machine is booting, its network is not up yet), so starting a session is tried again;
    every other failure needs the owner."""

    def __init__(self, state: str, reason: str, retryable: bool = False) -> None:
        super().__init__(reason)
        self.state = state
        self.reason = reason
        self.retryable = retryable
        self.attempts = 1  # how many starts ran before this was raised (start_with_retry)


class CallTimeout(Exception):
    """No answer within the time given; the session itself may still be fine."""


class RequestCancelled(Exception):
    """The caller gave up on this request (`MemberSession.abandon`); no answer is wanted for it any more."""


def _short(text: str, limit: int = 240) -> str:
    return " ".join(text.split())[-limit:]


def _host_key_changed(name: str, text: str) -> MemberError:
    return MemberError(
        PENDING_AUTH,
        f"the host key of {name} CHANGED since it was pinned ({text}); this can be a reinstall or an attack: check it, then "
        f"remove the old entry from the fleet known_hosts, run `computer chatgpt fleet add {name} <ssh-target>`, compare the "
        "printed fingerprints with the machine's own, then run it again with `--yes`",
    )


def _host_key_unknown(name: str, _text: str) -> MemberError:
    return MemberError(
        PENDING_AUTH,
        f"ssh does not trust the host key of {name} (not in the fleet known_hosts): run "
        f"`computer chatgpt fleet add {name} <ssh-target>`, compare the printed fingerprints with the machine's own, then run it "
        "again with `--yes`",
    )


def _key_refused(name: str, text: str) -> MemberError:
    return MemberError(
        PENDING_AUTH,
        f"the hub's ssh key is not authorised on {name} ({text or 'Permission denied'}): run "
        f"`computer chatgpt fleet install {name} --yes` (it authorises the key using your own ssh access)",
    )


def _no_route(name: str, text: str) -> MemberError:
    return MemberError(OFFLINE, f"{name} cannot be reached over the network ({text})", retryable=True)


def _too_old(name: str, _text: str) -> MemberError:
    return MemberError(
        UNREACHABLE,
        f"`computer` on {name} is too old for fleet mode (no --local-only): run `computer chatgpt fleet install {name} --yes`",
    )


def _computer_missing(name: str, text: str) -> MemberError:
    return MemberError(
        UNREACHABLE, f"`computer` was not found on {name} ({text}): run `computer chatgpt fleet install {name} --yes`"
    )


def _refused(name: str, text: str) -> MemberError:
    return MemberError(
        UNREACHABLE,
        f"{name} refuses ssh connections ({text}): sshd is not running or the port is blocked",
        retryable=True,
    )


def _dropped(name: str, text: str) -> MemberError:
    return MemberError(UNREACHABLE, f"{name} dropped the ssh connection while it was logging in ({text})", retryable=True)


def _ssh_unusable(name: str, text: str) -> MemberError:
    return MemberError(UNREACHABLE, f"ssh cannot be used to reach {name} ({text}): this needs a change here, not time")


def _not_executable(name: str, text: str) -> MemberError:
    return MemberError(
        UNREACHABLE,
        f"the remote shell on {name} refused to run `computer` ({text}): the file is not executable or not readable, fix its "
        f"permissions or run `computer chatgpt fleet install {name} --yes`",
    )


# What ssh (or the member's shell) says -> what it means; the first rule with a matching phrase wins. Only ssh's and the member
# shell's words from before the handshake are read: ssh's own refusal says "Permission denied (publickey...)", while a `computer`
# that is not executable is the shell's bare "Permission denied", so the key rule must come first and be specific.
_RULES: tuple[tuple[tuple[str, ...], Callable[[str, str], MemberError]], ...] = (
    (("remote host identification has changed",), _host_key_changed),
    (("host key verification failed", "no matching host key"), _host_key_unknown),
    (("permission denied (", "publickey", "too many authentication failures"), _key_refused),
    (("permission denied",), _not_executable),
    (
        (
            "timed out", "no route to host", "network is unreachable", "could not resolve", "name or service not known",
            "temporary failure in name resolution",
        ),
        _no_route,
    ),
    (
        (
            "unable to negotiate", "bad configuration option", "bad owner or permissions", "no such identity",
            "is not a public key file", "invalid format",
        ),
        _ssh_unusable,
    ),
    (("unrecognized arguments", "invalid choice"), _too_old),
    (("command not found", "no such file", ": not found"), _computer_missing),
    (("connection refused",), _refused),
    (("connection closed by", "connection reset", "kex_exchange_identification", "broken pipe"), _dropped),
)  # fmt: skip


def classify_failure(name: str, stderr: str, returncode: int | None) -> MemberError:
    """The state and reason for a session that did not start: what ssh (or the member's shell) said before the handshake, read
    as the owner would: key refused, host key refused, no route, refused, or a `computer` that cannot serve."""
    text = _short(stderr)
    low = text.lower()
    for phrases, explain in _RULES:
        if any(phrase in low for phrase in phrases):
            return explain(name, text)
    if returncode == 127:
        return _computer_missing(name, text)
    detail = text or (f"ssh exited with status {returncode}" if returncode is not None else "the connection closed")
    return MemberError(UNREACHABLE, f"the session to {name} failed: {detail}", retryable=returncode == 255)


@dataclass
class _Waiter:
    done: threading.Event
    answer: dict[str, object] | None = None
    failure: MemberError | None = None
    cancelled: bool = False


class MemberSession:
    """The hub's end of the stdio session to `name`. Thread-safe: any number of threads may call `request` at once."""

    def __init__(self, name: str, argv: Sequence[str]) -> None:
        self.name = name
        self._argv = list(argv)
        self._proc: subprocess.Popen[bytes] | None = None
        self._out: io.BufferedReader | None = None
        self._err: io.BufferedReader | None = None
        self._stderr_thread: threading.Thread | None = None
        self._write_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._waiters: dict[int, _Waiter] = {}
        self._ids = itertools.count(1)
        self._stderr: deque[str] = deque(maxlen=40)
        self._hello_stderr: deque[str] = deque(maxlen=40)  # what ssh and the member's shell said before the handshake ended
        self._ready = False
        self._failure: MemberError | None = None
        self.initialize_result: dict[str, object] = {}
        self.last_used = time.monotonic()
        self.inflight = 0

    # ---- lifecycle ------------------------------------------------------------------------------------------------------

    def start(self, hub_version: str, timeout: float) -> dict[str, object]:
        """Spawn ssh, run the MCP handshake and return the member's initialize result; raises MemberError. A start that fails
        at any step leaves no process behind."""
        try:
            # Unbuffered raw pipes: stdin writes are whole-buffer loops under a lock; stdout/stderr get a BufferedReader view
            # in _handshake so readline is not one syscall per byte. close() closes these raw pipes, never the views, so it
            # cannot block on a reader thread's buffer lock.
            proc = subprocess.Popen(self._argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0)
        except OSError as error:
            raise MemberError(UNREACHABLE, f"cannot start ssh for {self.name}: {error}") from error
        self._proc = proc
        try:
            return self._handshake(proc, hub_version, timeout)
        except BaseException:
            self.close()
            raise

    def _handshake(self, proc: subprocess.Popen[bytes], hub_version: str, timeout: float) -> dict[str, object]:
        self._out = io.BufferedReader(cast("io.RawIOBase", proc.stdout), _STREAM_BUFFER)
        self._err = io.BufferedReader(cast("io.RawIOBase", proc.stderr), _STREAM_BUFFER)
        self._stderr_thread = threading.Thread(target=self._read_stderr, daemon=True, name=f"fleet-{self.name}-stderr")
        self._stderr_thread.start()
        threading.Thread(target=self._read_stdout, daemon=True, name=f"fleet-{self.name}-stdout").start()
        params: dict[str, object] = {
            "protocolVersion": _PROTOCOL,
            "capabilities": {},
            "clientInfo": {"name": "computer-fleet-hub", "version": hub_version},
        }
        try:
            answer = self.request("initialize", params, timeout)
        except CallTimeout:
            if proc.poll() is None:
                # ssh is still up and said nothing it could explain: what the member logged before going quiet is no verdict on
                # the silence, so the state is unreachable and the timeout is named; the last line is only detail.
                last = _short(self._hello_stderr[-1]) if self._hello_stderr else ""
                said = f"; it last said: {last}" if last else ""
                raise MemberError(
                    UNREACHABLE, f"the session to {self.name} failed: no answer to the MCP handshake within {timeout:g} s{said}"
                ) from None
            raise self._explain(f"no answer to the MCP handshake within {timeout:g} s") from None
        if not is_object(answer.get("result")):
            raise MemberError(
                UNREACHABLE, f"{self.name} answered the handshake with an error: {_short(json.dumps(answer.get('error')))}"
            )
        self.notify("notifications/initialized", {})
        self.initialize_result = as_dict(answer["result"])
        return self.initialize_result

    def alive(self) -> bool:
        proc = self._proc
        return proc is not None and proc.poll() is None and self._failure is None

    def close(self) -> None:
        proc = self._proc
        self._fail(MemberError(UNREACHABLE, f"the session to {self.name} was closed"))
        if proc is None:
            return
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()

    # ---- requests -------------------------------------------------------------------------------------------------------

    def request(
        self, method: str, params: dict[str, object], timeout: float, on_id: Callable[[int], None] | None = None
    ) -> dict[str, object]:
        """The whole response (`result` or `error`) to this request; MemberError when the session dies first, CallTimeout when
        nothing arrived in `timeout` seconds, RequestCancelled after `abandon` (the request is then forgotten: a late answer
        is dropped)."""
        request_id = next(self._ids)
        waiter = _Waiter(threading.Event())
        with self._state_lock:
            if self._failure is not None:
                raise self._failure
            self._waiters[request_id] = waiter
        try:
            if on_id is not None:
                on_id(request_id)
            self._send({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}, waiter)
            if not waiter.done.wait(timeout):
                raise CallTimeout
        finally:
            with self._state_lock:
                self._waiters.pop(request_id, None)
        if waiter.cancelled:
            raise RequestCancelled
        if waiter.failure is not None:
            raise waiter.failure
        assert waiter.answer is not None
        return waiter.answer

    def abandon(self, request_id: int) -> None:
        """Stop waiting for `request_id` at once: its blocked `request` raises RequestCancelled. An unknown id (already
        answered, timed out or never sent) is ignored."""
        with self._state_lock:
            waiter = self._waiters.get(request_id)
        if waiter is not None:
            waiter.cancelled = True
            waiter.done.set()

    def notify(self, method: str, params: dict[str, object]) -> None:
        self._send({"jsonrpc": "2.0", "method": method, "params": params})

    def _send(self, message: dict[str, object], waiter: _Waiter | None = None) -> None:
        """Write `message`; a request passes its `waiter` and is not written once that was abandoned. The check is under the write
        lock, so a cancel notification written after `abandon` can never reach the member ahead of the request it cancels."""
        proc = self._proc
        data = memoryview(json.dumps(message, separators=(",", ":")).encode() + b"\n")
        try:
            assert proc is not None and proc.stdin is not None
            with self._write_lock:
                if waiter is not None and waiter.cancelled:
                    raise RequestCancelled
                while data:  # a raw pipe write may be short
                    data = data[proc.stdin.write(data) :]
        except (OSError, ValueError, AssertionError):
            raise self._explain("the connection closed while sending") from None

    # ---- the member's side ----------------------------------------------------------------------------------------------

    def _explain(self, fallback: str) -> MemberError:
        """The error for a session that is gone. Before the handshake ended: ssh's own words when it said any (key refused, no
        route, ...), else `fallback`. After it: a plain 'session ended' with at most the last stderr line, because by then the
        stderr is mostly Desktop Commander's own log and says nothing about why ssh or the shell failed."""
        if self._failure is not None and self._failure.state != UNREACHABLE:
            return self._failure
        proc = self._proc
        if proc is not None:
            try:
                proc.wait(timeout=0.5)  # a dying ssh has its last words (the reason) still to say
            except subprocess.TimeoutExpired:
                pass
            if self._stderr_thread is not None and proc.poll() is not None:
                self._stderr_thread.join(timeout=0.5)
        if self._ready:
            last = self._stderr[-1] if self._stderr else ""
            detail = f"{fallback}; its last stderr line: {_short(last)}" if last else fallback
            return MemberError(UNREACHABLE, f"the session to {self.name} ended ({detail})")
        code = proc.poll() if proc is not None else None
        text = " ".join(self._hello_stderr)
        if not text.strip():
            return MemberError(UNREACHABLE, f"the session to {self.name} failed: {fallback}", retryable=code == 255)
        return classify_failure(self.name, text, code)

    def _fail(self, failure: MemberError) -> None:
        with self._state_lock:
            if self._failure is None:
                self._failure = failure
            waiters = list(self._waiters.values())
        for waiter in waiters:
            if waiter.answer is None and waiter.failure is None:
                waiter.failure = failure
            waiter.done.set()

    def _read_stderr(self) -> None:
        err = self._err
        assert err is not None
        try:
            # Bounded read: a member that never ends a stderr line must not grow the hub's memory (long lines arrive in pieces).
            for raw in iter(lambda: err.readline(_STDERR_LINE_BYTES), b""):
                line = raw.decode("utf-8", "replace").strip()[-_STDERR_TAIL:]
                self._stderr.append(line)
                if not self._ready:
                    self._hello_stderr.append(line)
        except (OSError, ValueError):
            pass

    def _read_stdout(self) -> None:
        proc = self._proc
        assert proc is not None
        try:
            if not self._pump_stdout(proc):
                return
        except (OSError, ValueError):
            pass
        except Exception as error:  # noqa: BLE001 - whatever kills the reader must still fail the waiters, never strand them
            proc.kill()
            self._fail(MemberError(UNREACHABLE, f"the hub could not read from {self.name} ({type(error).__name__})"))
            return
        proc.wait()
        self._fail(self._explain("the connection closed"))

    def _pump_stdout(self, proc: subprocess.Popen[bytes]) -> bool:
        """Dispatch lines until EOF (True) or an oversized line, which ends the session (False)."""
        out = self._out
        assert out is not None
        while True:
            raw = out.readline(MAX_LINE_BYTES + 1)
            if not raw:
                return True
            if len(raw) > MAX_LINE_BYTES and not raw.endswith(b"\n"):
                self._fail(
                    MemberError(
                        UNREACHABLE, f"{self.name} sent a message over {MAX_LINE_BYTES // 2**20} MiB; the session was ended"
                    )
                )
                proc.kill()
                return False
            self._dispatch(raw)

    def _dispatch(self, raw: bytes) -> None:
        try:
            loaded: object = json.loads(raw)
        except (ValueError, RecursionError):  # not JSON, or nested so deep the parser gives up: drop the line, keep reading
            return
        if not is_object(loaded):
            return
        message = as_dict(loaded)
        if "method" in message:
            if "id" in message:
                self._send_quietly(
                    {
                        "jsonrpc": "2.0",
                        "id": message["id"],
                        "error": {"code": -32601, "message": "not supported by the fleet hub"},
                    }
                )
            return
        self._ready = True  # the first response means the handshake got past ssh and the shell
        message_id = message.get("id")
        waiter = self._waiters.get(message_id) if isinstance(message_id, int) else None
        if waiter is not None:
            waiter.answer = message
            waiter.done.set()

    def _send_quietly(self, message: dict[str, object]) -> None:
        try:
            self._send(message)
        except MemberError:
            pass


# Pauses between attempts to start a session, in seconds; the last one repeats. Short, so a machine that comes up mid-wait is
# reached within seconds; module-level so a test can shrink them.
RETRY_DELAYS = (1.0, 2.0, 4.0, 8.0)
_RETRY_SLICE = 0.25  # a pause is taken in slices so a cancel or a closing hub ends it at once
# A retry is only begun when at least this much of the budget is left for it, and the last attempt gets no more than is left:
# ssh itself waits up to 5 s for a connection (ssh.session_argv), so a shorter attempt could report a timeout the machine would
# not have given.
_MIN_ATTEMPT = 6.0


@dataclass(frozen=True)
class Started:
    session: MemberSession
    result: dict[str, object]
    attempts: int
    seconds: float  # how long the successful attempt took, without the pauses and failures before it


def start_with_retry(
    make: Callable[[], MemberSession],
    hub_version: str,
    timeout: float,
    budget: float,
    limit: float,
    on_retry: Callable[[int, float, MemberError], None] = lambda attempt, wait, error: None,
    cancelled: Callable[[], bool] = lambda: False,
) -> Started:
    """Start a session made by `make`, trying again while the member fails in a way that time can cure (`MemberError.retryable`:
    still booting, network not up yet). A retry is begun only while `budget` seconds from now leave room for its pause and an
    attempt; no attempt runs past `limit` seconds from now (the connector gives up on its request then), so a retry gets the whole
    `timeout` (a cold start may need it) unless `limit` cuts it. Only a start is retried, never a request: nothing a user asked
    for has been sent yet, so trying again cannot run anything twice. A permanent failure (key refused, host key, `computer`
    missing) and the last failure when the budget is used up are raised as they are, `attempts` saying how many starts ran.
    `on_retry(next_attempt, pause_seconds, error)` is told before each pause; RequestCancelled when `cancelled()` turns true."""
    now = time.monotonic()
    deadline, hard = now + budget, now + limit
    floor = min(timeout, _MIN_ATTEMPT)  # what an attempt needs to say anything: a shorter one only reports its own cut-off
    attempt = 1
    failure: MemberError | None = None
    while True:
        session = make()  # may itself take seconds (the hub resolves the ssh target here), so the timeout is taken after it
        began = time.monotonic()
        attempt_timeout = min(timeout, hard - began)
        if attempt_timeout < floor:
            session.close()
            if failure is not None:
                raise failure  # `make` took the time this attempt needed
            raise MemberError(
                UNREACHABLE,
                f"the session to {session.name} was not started: this call waited so long for it that the connector (which gives "
                "up on a request after about 100 s) is no longer waiting; retry the call",
            )
        try:
            result = session.start(hub_version, attempt_timeout)
            return Started(session, result, attempt, time.monotonic() - began)
        except MemberError as error:
            error.attempts = attempt
            failure = error
            pause = RETRY_DELAYS[min(attempt, len(RETRY_DELAYS)) - 1]
            if not error.retryable or min(deadline, hard) - time.monotonic() < pause + floor:
                raise
            on_retry(attempt + 1, pause, error)
        except Exception:
            session.close()  # whatever else went wrong: the ssh process of this attempt is not left behind
            raise
        _pause(pause, cancelled)
        attempt += 1


def _pause(seconds: float, cancelled: Callable[[], bool]) -> None:
    end = time.monotonic() + seconds
    while (left := end - time.monotonic()) > 0:
        if cancelled():
            raise RequestCancelled
        time.sleep(min(_RETRY_SLICE, left))
    if cancelled():
        raise RequestCancelled
