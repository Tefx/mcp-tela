"""MCP stdio framing and envelope inspection without rewriting requests."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import io
import json
import os
import select
from threading import Event
from typing import BinaryIO, TYPE_CHECKING

if TYPE_CHECKING:
    from _typeshed import WriteableBuffer

RequestId = int | str


@dataclass(frozen=True)
class BridgeMessage:
    payload: bytes
    is_content_length_framed: bool


class FramingError(ValueError):
    pass


def read_framed_message(stream: BinaryIO) -> BridgeMessage | None:
    """Read Content-Length or newline framing, preserving the JSON payload."""
    while line := stream.readline():
        if not line.strip():
            continue
        if not line.lower().startswith(b"content-length:"):
            return BridgeMessage(line.rstrip(b"\r\n"), False)
        length = line.partition(b":")[2].strip()
        if not length.isdigit() or len(length) > 18 or int(length) == 0:
            raise FramingError("invalid Content-Length header")
        while True:
            header = stream.readline()
            if header in {b"\r\n", b"\n"}:
                break
            if not header or header.lower().startswith(b"content-length:"):
                raise FramingError("incomplete or ambiguous MCP headers")
        # Read incrementally so an incomplete frame never causes an allocation
        # proportional to an untrusted Content-Length header alone.
        remaining = int(length)
        payload = bytearray()
        while remaining:
            block = stream.read(min(remaining, 64 * 1024))
            if not block:
                raise FramingError("EOF while reading MCP frame body")
            remaining -= len(block)
            payload.extend(block)
        return BridgeMessage(bytes(payload), True)
    return None


def write_framed_message(
    stream: BinaryIO, payload: bytes, *, framed: bool, should_stop: Callable[[], bool]
) -> None:
    if framed:
        parts = (f"Content-Length: {len(payload)}\r\n\r\n".encode("ascii"), payload)
    else:
        # Raw CR/LF cannot occur inside a valid JSON string. Replace only
        # whitespace, without round-tripping tool values through Python types.
        parts = (payload.replace(b"\r", b" ").replace(b"\n", b" "), b"\n")
    try:
        fd = stream.fileno()
    except io.UnsupportedOperation:
        for part in parts:
            stream.write(part)
        stream.flush()
        return
    for part in parts:
        view = memoryview(part)
        while view:
            if should_stop():
                raise InterruptedError("bridge stdout interrupted")
            if select.select([], [fd], [], 0.05)[1]:
                # One writer owns this fd; a pipe writable according to select
                # accepts this many bytes without blocking.
                view = view[os.write(fd, view[: select.PIPE_BUF]) :]


class InterruptibleStdin(io.RawIOBase):
    """Read a POSIX stdio fd without leaving a worker blocked on process exit."""

    def __init__(self, fd: int, stop: Event) -> None:
        super().__init__()
        self._fd = fd
        self._stop = stop

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: WriteableBuffer) -> int:
        view = memoryview(buffer).cast("B")
        while len(view) and not self._stop.is_set():
            if select.select([self._fd], [], [], 0.05)[0]:
                data = os.read(self._fd, len(view))
                view[: len(data)] = data
                return len(data)
        return 0


def rpc_object(payload: bytes) -> dict[str, object] | None:
    try:
        message = json.loads(payload)
    except (ValueError, RecursionError):
        return None
    if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
        return None
    return message


def request_id(value: object) -> RequestId | None:
    if isinstance(value, str) or type(value) is int:
        return value
    return None


def rpc_error(identity: RequestId | None, code: str, message: str) -> bytes:
    return json.dumps(
        {
            "jsonrpc": "2.0",
            "id": identity,
            "error": {"code": -32000, "message": message, "data": {"code": code}},
        },
        separators=(",", ":"),
    ).encode()
