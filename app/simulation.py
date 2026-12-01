"""Deterministic low-speed link simulator.

The simulated line transports exactly one byte per simulated millisecond.
Two logical queues share the line:

* image segments (FIFO per image, FIFO across images), each carrying a
  2-byte segment header that is part of the on-wire segment length;
* time-sync frames (FIFO), which are dispatched with priority at every
  frame boundary.

An image is cut into segments lazily, at the moment a segment starts.  This
is what makes a segment-limit change apply to the *remaining* image bytes
while the segment already on the wire finishes untouched.
"""

from __future__ import annotations

import base64
import hashlib
import os
import struct
import threading
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Optional

BYTES_PER_MS = 1
SEGMENT_HEADER_BYTES = 2
MIN_SEGMENT_LIMIT = SEGMENT_HEADER_BYTES + 1  # header + at least one data byte
MAX_SEGMENT_LIMIT = 4096
MAX_IMAGE_BYTES = 32_768  # 15-bit sequence numbers: 0..32767
MAX_SYNC_BYTES = 256
BIT_ERROR_BIT_COUNT = 8  # bit 0 = least significant bit, bit 7 = most significant
MAX_BIT_ERROR_TARGET_MS = 1_000_000

# 2-byte, big-endian header:
#   bit 15      = LAST segment of the image
#   bits 14..0  = zero-based segment sequence number
_HEADER_LAST_MASK = 0x8000
_HEADER_SEQ_MASK = 0x7FFF

_DEFAULT_LIMIT_FALLBACK = 22


def _default_segment_limit() -> int:
    raw = os.environ.get("DEFAULT_SEGMENT_LIMIT", str(_DEFAULT_LIMIT_FALLBACK))
    try:
        value = int(raw)
    except ValueError:
        return _DEFAULT_LIMIT_FALLBACK
    if MIN_SEGMENT_LIMIT <= value <= MAX_SEGMENT_LIMIT:
        return value
    return _DEFAULT_LIMIT_FALLBACK


@dataclass
class FrameRecord:
    """One frame that has entered the line (complete or still in flight)."""

    frame_id: int
    kind: str  # "image" | "sync"
    wire_bytes: int
    content_bytes: int
    started_ms: int
    header: bytes = b""
    content: bytes = b""
    image_id: Optional[int] = None
    sync_id: Optional[int] = None
    segment_seq: Optional[int] = None
    last_segment: Optional[bool] = None
    note: Optional[str] = None
    bytes_received: int = 0
    rx: bytearray = field(default_factory=bytearray)  # receiver-side bytes
    first_byte_arrival_ms: Optional[int] = None
    last_byte_arrival_ms: Optional[int] = None
    completed_ms: Optional[int] = None
    bit_errors: list[int] = field(default_factory=list)  # single-bit records

    @property
    def completed(self) -> bool:
        return self.completed_ms is not None

    @property
    def header_bytes(self) -> int:
        return len(self.header)

    @property
    def received_wire(self) -> bytes:
        """Exactly what the receiver holds: header bytes then data bytes."""
        return bytes(self.rx[: self.bytes_received])

    @property
    def received_header(self) -> bytes:
        return self.received_wire[: self.header_bytes]

    @property
    def received_content(self) -> bytes:
        return self.received_wire[self.header_bytes :]


@dataclass
class ImageJob:
    image_id: int
    name: str
    content: bytes
    sha256: str
    submitted_ms: int
    enqueue_order: int
    status: str = "queued"  # queued | transmitting | delivered | error
    offset: int = 0
    seq_to_send: int = 0
    expected_seq: int = 0
    segments: list[FrameRecord] = field(default_factory=list)
    reassembled: bytes = b""
    delivered_ms: Optional[int] = None
    verified: bool = False
    error: Optional[str] = None
    failure_ms: Optional[int] = None
    error_segment_frame_id: Optional[int] = None
    error_segment_seq: Optional[int] = None
    # How many further segments the sender still sent after the receiver had
    # already marked this image as failed (and stopped reassembling).
    segments_after_error: int = 0

    @property
    def original_bytes(self) -> int:
        return len(self.content)


@dataclass
class SyncJob:
    sync_id: int
    content: bytes
    note: Optional[str]
    submitted_ms: int
    enqueue_order: int
    frame_id: Optional[int] = None
    started_ms: Optional[int] = None
    completed_ms: Optional[int] = None

    @property
    def wire_bytes(self) -> int:
        return len(self.content)


@dataclass
class BitError:
    """One scheduled receive-side single-bit error."""

    error_id: int
    target_ms: int
    bit: int
    submitted_ms: int
    status: str = "pending"  # pending | applied | missed
    frame_id: Optional[int] = None
    image_id: Optional[int] = None
    segment_seq: Optional[int] = None
    region: Optional[str] = None  # header | data
    byte_index_in_segment: Optional[int] = None  # 0 = first header byte
    segment_bytes: Optional[int] = None
    original_byte: Optional[int] = None
    corrupted_byte: Optional[int] = None
    reason: Optional[str] = None


class LinkEngine:
    """Single simulated line plus a receiver that reassembles images."""

    def __init__(self, segment_limit: Optional[int] = None) -> None:
        self._lock = threading.RLock()
        self._default_segment_limit = (
            segment_limit if segment_limit is not None else _default_segment_limit()
        )
        if not (
            MIN_SEGMENT_LIMIT <= self._default_segment_limit <= MAX_SEGMENT_LIMIT
        ):
            self._default_segment_limit = _DEFAULT_LIMIT_FALLBACK
        self._reset_unlocked()

    # ------------------------------------------------------------------ reset
    def _reset_unlocked(self) -> None:
        self.clock_ms = 0
        self.segment_limit = self._default_segment_limit
        self.image_queue: deque[ImageJob] = deque()
        self.sync_queue: deque[SyncJob] = deque()
        self.images: dict[int, ImageJob] = {}
        self.sync_jobs: dict[int, SyncJob] = {}
        self.frames: list[FrameRecord] = []
        self.active: Optional[FrameRecord] = None
        self.bit_errors: list[BitError] = []
        self.total_bytes_received = 0
        self.next_image_id = 1
        self.next_sync_id = 1
        self.next_frame_id = 1
        self.next_enqueue_order = 1
        self.next_bit_error_id = 1

    def reset(self) -> None:
        with self._lock:
            self._reset_unlocked()

    # --------------------------------------------------------------- submits
    def submit_image(self, name: Optional[str], content: bytes) -> dict[str, Any]:
        if not content:
            raise ValueError("image content must not be empty")
        if len(content) > MAX_IMAGE_BYTES:
            raise ValueError(f"image content exceeds {MAX_IMAGE_BYTES} bytes")
        with self._lock:
            image_id = self.next_image_id
            self.next_image_id += 1
            job = ImageJob(
                image_id=image_id,
                name=name or f"image-{image_id}",
                content=content,
                sha256=hashlib.sha256(content).hexdigest(),
                submitted_ms=self.clock_ms,
                enqueue_order=self.next_enqueue_order,
            )
            self.next_enqueue_order += 1
            self.image_queue.append(job)
            self.images[image_id] = job
            return {
                "image_id": image_id,
                "enqueue_order": job.enqueue_order,
                "queued_position": len(self.image_queue),
                "name": job.name,
                "original_bytes": job.original_bytes,
                "sha256": job.sha256,
                "submitted_ms": job.submitted_ms,
                "segment_limit_at_submit": self.segment_limit,
                "clock_ms": self.clock_ms,
            }

    def submit_sync(self, content: bytes, note: Optional[str] = None) -> dict[str, Any]:
        if not content:
            raise ValueError("sync frame content must not be empty")
        if len(content) > MAX_SYNC_BYTES:
            raise ValueError(f"sync frame content exceeds {MAX_SYNC_BYTES} bytes")
        with self._lock:
            sync_id = self.next_sync_id
            self.next_sync_id += 1
            job = SyncJob(
                sync_id=sync_id,
                content=content,
                note=note,
                submitted_ms=self.clock_ms,
                enqueue_order=self.next_enqueue_order,
            )
            self.next_enqueue_order += 1
            self.sync_queue.append(job)
            self.sync_jobs[sync_id] = job
            sync_ahead = len(self.sync_queue) + (
                1 if self.active is not None and self.active.kind == "sync" else 0
            )
            return {
                "sync_id": sync_id,
                "enqueue_order": job.enqueue_order,
                "queued_position": sync_ahead,
                "wire_bytes": job.wire_bytes,
                "submitted_ms": job.submitted_ms,
                "clock_ms": self.clock_ms,
            }

    # ------------------------------------------------------------- bit errors
    def submit_bit_error(self, target_ms: int, bit: int) -> dict[str, Any]:
        """Schedule one receive-side bit flip for a future simulated millisecond.

        Nothing about the sender's schedule is affected: only the byte the
        receiver is handed at ``target_ms`` is flipped.
        """
        with self._lock:
            if not 0 <= bit < BIT_ERROR_BIT_COUNT:
                raise ValueError(
                    f"bit must be in 0..{BIT_ERROR_BIT_COUNT - 1} (0 is LSB)"
                )
            if not 0 <= target_ms <= MAX_BIT_ERROR_TARGET_MS:
                raise ValueError(
                    f"target_ms must be in 0..{MAX_BIT_ERROR_TARGET_MS}"
                )
            if target_ms <= self.clock_ms:
                # The line only moves forward: a byte can be handed to the
                # receiver no earlier than clock_ms + 1.
                raise ValueError(
                    "target_ms must be in the future: current clock is "
                    f"{self.clock_ms}, earliest target is {self.clock_ms + 1}"
                )
            error = BitError(
                error_id=self.next_bit_error_id,
                target_ms=target_ms,
                bit=bit,
                submitted_ms=self.clock_ms,
            )
            self.next_bit_error_id += 1
            self.bit_errors.append(error)
            return {
                "error_id": error.error_id,
                "target_ms": error.target_ms,
                "bit": error.bit,
                "submitted_ms": error.submitted_ms,
                "clock_ms": self.clock_ms,
                "status": error.status,
                "mask_hex": f"{1 << bit:02x}",
            }

    def _resolve_bit_errors(self, target_ms: int) -> None:
        """Fire every error due at ``target_ms``; the byte just arrived."""
        for error in self.bit_errors:
            if error.status == "pending" and error.target_ms <= target_ms:
                self._apply_bit_error(error)

    def _apply_bit_error(self, error: BitError) -> None:
        frame = self.active
        if frame is None or frame.kind != "image":
            error.status = "missed"
            error.reason = "no_image_byte_at_target_ms"
            return

        # A frame sent from started_ms hands over byte #1 at started_ms + 1,
        # so byte index i arrives at started_ms + 1 + i.  Flip only if this
        # exact millisecond delivered a byte of this image segment.
        index = error.target_ms - frame.started_ms - 1
        if not 0 <= index < frame.bytes_received:
            error.status = "missed"
            error.reason = "no_image_byte_at_target_ms"
            return
        if frame.completed_ms is not None:
            error.status = "missed"
            error.reason = "frame_already_completed"
            return

        original = frame.rx[index]
        mask = 1 << error.bit
        corrupted = original ^ mask
        is_header = index < frame.header_bytes
        error.status = "applied"
        error.frame_id = frame.frame_id
        error.image_id = frame.image_id
        error.segment_seq = frame.segment_seq
        error.region = "header" if is_header else "data"
        error.byte_index_in_segment = index
        error.segment_bytes = frame.wire_bytes
        error.original_byte = original
        error.corrupted_byte = corrupted

        frame.rx[index] = corrupted
        frame.bit_errors.append(error.error_id)

    # ----------------------------------------------------------- limit logic
    def change_segment_limit(self, requested: int) -> dict[str, Any]:
        with self._lock:
            previous = self.segment_limit
            in_flight = None
            if self.active is not None:
                in_flight = self._frame_view(self.active)

            if requested < MIN_SEGMENT_LIMIT:
                return {
                    "applied": False,
                    "reason": "limit_below_minimum",
                    "message": (
                        "上限不足以容纳 2 字节段头和至少 1 字节数据，"
                        "改动已退回。"
                    ),
                    "requested_limit": requested,
                    "previous_limit": previous,
                    "current_limit": self.segment_limit,
                    "minimum_limit": MIN_SEGMENT_LIMIT,
                    "in_flight_frame": in_flight,
                }
            if requested > MAX_SEGMENT_LIMIT:
                return {
                    "applied": False,
                    "reason": "limit_above_maximum",
                    "message": "上限超过联调允许的最大值，改动已退回。",
                    "requested_limit": requested,
                    "previous_limit": previous,
                    "current_limit": self.segment_limit,
                    "maximum_limit": MAX_SEGMENT_LIMIT,
                    "in_flight_frame": in_flight,
                }

            self.segment_limit = requested
            return {
                "applied": True,
                "reason": None,
                "message": (
                    "改动已生效；正在发送的段按原长度发完，"
                    "其后先发送排队的对时帧，再按新上限切分图像。"
                ),
                "requested_limit": requested,
                "previous_limit": previous,
                "current_limit": self.segment_limit,
                "segment_data_capacity": requested - SEGMENT_HEADER_BYTES,
                "effective_from": "next_segment_start",
                "in_flight_frame": in_flight,
            }

    # ---------------------------------------------------------------- advance
    def advance(self, ms: int) -> dict[str, Any]:
        with self._lock:
            clock_before = self.clock_ms
            completed: list[FrameRecord] = []
            delivered: list[ImageJob] = []
            idle_ms = 0
            remaining = ms

            while remaining > 0:
                if self.active is None:
                    if not self._start_next_frame():
                        idle_ms += remaining
                        self.clock_ms += remaining
                        remaining = 0
                        # Errors due during this idle gap hit no image byte.
                        self._resolve_bit_errors(self.clock_ms)
                        break

                frame = self.active
                assert frame is not None
                need = frame.wire_bytes - frame.bytes_received
                step = min(need, remaining)
                self._deliver_bytes(frame, step)
                remaining -= step

                if frame.bytes_received == frame.wire_bytes:
                    frame.completed_ms = self.clock_ms
                    job = self._complete_frame(frame)
                    completed.append(frame)
                    self.active = None
                    if job is not None:
                        delivered.append(job)

            return {
                "requested_ms": ms,
                "clock_before_ms": clock_before,
                "clock_after_ms": self.clock_ms,
                "advanced_ms": self.clock_ms - clock_before,
                "idle_ms": idle_ms,
                "frames_completed": [self._frame_view(f) for f in completed],
                "images_delivered": [self._image_summary(j) for j in delivered],
                "state": self._state_view(),
            }

    def _deliver_bytes(self, frame: FrameRecord, count: int) -> None:
        """Hand ``count`` sender bytes to the receiver, one simulated ms each.

        The receiver sees a copy of the sender's bytes, except where a
        scheduled bit error flips exactly one bit of the byte arriving at
        that millisecond.  Errors fire at byte granularity, so one big
        advance and many small advances hand over identical bytes.
        """
        for _ in range(count):
            arriving_ms = self.clock_ms + 1
            index = frame.bytes_received
            source = frame.header + frame.content
            frame.rx.append(source[index])
            if frame.first_byte_arrival_ms is None:
                frame.first_byte_arrival_ms = arriving_ms
            frame.bytes_received += 1
            frame.last_byte_arrival_ms = arriving_ms
            self.total_bytes_received += 1
            self.clock_ms += 1
            self._resolve_bit_errors(arriving_ms)

    def _start_next_frame(self) -> bool:
        """Dispatch the next frame at the current clock.  No ms elapses here."""
        if self.sync_queue:
            job = self.sync_queue.popleft()
            frame_id = self._new_frame_id()
            frame = FrameRecord(
                frame_id=frame_id,
                kind="sync",
                wire_bytes=job.wire_bytes,
                content_bytes=job.wire_bytes,
                started_ms=self.clock_ms,
                content=job.content,
                note=job.note,
                sync_id=job.sync_id,
            )
            job.frame_id = frame_id
            job.started_ms = self.clock_ms
            self.frames.append(frame)
            self.active = frame
            return True

        if self.image_queue:
            job = self.image_queue[0]
            capacity = self.segment_limit - SEGMENT_HEADER_BYTES
            take = min(capacity, job.original_bytes - job.offset)
            if take <= 0:
                # Defensive: an exhausted head should have been removed.
                job.status = "error"
                job.error = "image_exhausted_without_last_segment"
                self.image_queue.popleft()
                return self._start_next_frame()
            if job.status == "error":
                # Receiver already gave up on this image (e.g. a corrupted
                # segment header); the sender still queues and sends the
                # remaining segments as originally planned.
                job.segments_after_error += 1

            seq = job.seq_to_send
            last = job.offset + take == job.original_bytes
            raw_header = (seq & _HEADER_SEQ_MASK) | (
                _HEADER_LAST_MASK if last else 0
            )
            header = struct.pack(">H", raw_header)
            payload = job.content[job.offset : job.offset + take]
            frame_id = self._new_frame_id()
            frame = FrameRecord(
                frame_id=frame_id,
                kind="image",
                wire_bytes=SEGMENT_HEADER_BYTES + take,
                content_bytes=take,
                started_ms=self.clock_ms,
                header=header,
                content=payload,
                image_id=job.image_id,
                segment_seq=seq,
                last_segment=last,
            )
            job.offset += take
            job.seq_to_send += 1
            job.segments.append(frame)
            if job.status == "queued":
                job.status = "transmitting"
            self.frames.append(frame)
            self.active = frame
            return True

        return False

    def _complete_frame(self, frame: FrameRecord) -> Optional[ImageJob]:
        if frame.kind == "sync":
            job = self.sync_jobs.get(frame.sync_id or 0)
            if job is not None:
                job.completed_ms = self.clock_ms
            return None

        assert frame.image_id is not None
        job = self.images[frame.image_id]
        # The receiver parses only what actually arrived (header and data),
        # never the sender's intended header.
        raw_header = struct.unpack(">H", frame.received_header)[0]
        seq = raw_header & _HEADER_SEQ_MASK
        last = bool(raw_header & _HEADER_LAST_MASK)

        if job.status == "error":
            # Receiver already failed this image; keep draining the wire but
            # do not assemble anything further.
            pass
        elif seq != job.expected_seq:
            job.status = "error"
            job.error = (
                f"segment_header_corrupted: expected sequence "
                f"{job.expected_seq}, received {seq}"
                if frame.header != frame.received_header
                else f"segment_sequence_gap: expected {job.expected_seq}, got {seq}"
            )
            job.error_segment_frame_id = frame.frame_id
            job.error_segment_seq = seq
        else:
            job.reassembled += frame.received_content
            job.expected_seq += 1

        if not last:
            if (
                job.status != "error"
                and len(frame.received_content) < frame.content_bytes
            ):
                # Fewer data bytes arrived than the sender cut: the receiver
                # can never trust this segment's length.
                job.status = "error"
                job.error = (
                    "segment_missing_data_bytes: receiver got "
                    f"{len(frame.received_content)} of {frame.content_bytes}"
                )
                job.error_segment_frame_id = frame.frame_id
                job.error_segment_seq = frame.segment_seq
            return None

        # Last segment arrived (as the receiver saw it): time to decide.
        if job.status != "error" and last:
            if len(job.reassembled) != job.original_bytes:
                # A non-final segment had its LAST flag flipped to 1.
                job.status = "error"
                job.error = (
                    "image_length_mismatch: receiver assembled "
                    f"{len(job.reassembled)} of {job.original_bytes} bytes "
                    "when a LAST-flagged segment arrived"
                )
            elif hashlib.sha256(job.reassembled).hexdigest() != job.sha256:
                job.status = "error"
                job.error = (
                    "image_verification_failed: assembled bytes differ from original"
                )
            else:
                job.status = "delivered"
                job.verified = True
                job.delivered_ms = self.clock_ms

        if job.status == "error":
            job.failure_ms = job.failure_ms or self.clock_ms

        # The sender — not the receiver's view of a header — decides when an
        # image leaves the queue: only once every original byte has been cut
        # into a segment.  A corrupted LAST flag therefore never shortens the
        # transmission; the remaining segments still go out as planned.
        sender_done = job.offset >= job.original_bytes
        if sender_done:
            if job.status in ("queued", "transmitting"):
                job.status = "error"
                job.error = "image_exhausted_without_last_segment"
                job.failure_ms = self.clock_ms
            if self.image_queue and self.image_queue[0] is job:
                self.image_queue.popleft()
        return job if job.status == "delivered" else None

    def _new_frame_id(self) -> int:
        frame_id = self.next_frame_id
        self.next_frame_id += 1
        return frame_id

    def estimate_ms_to_deliver(self, image_id: Optional[int] = None) -> int:
        """Exact wire time remaining until the target image is delivered.

        Only valid while nothing new is submitted and no limit/frame changes
        happen in between.  Sync frames queue ahead of all image segments, so
        their bytes are added first; each queued image is then measured with
        the current segment capacity.
        """
        with self._lock:
            if image_id is not None:
                job = self.images.get(image_id)
                if job is None:
                    raise KeyError(image_id)
                if job.status in ("delivered", "error"):
                    return 0

            total = 0
            if self.active is not None:
                total += self.active.wire_bytes - self.active.bytes_received
            total += sum(job.wire_bytes for job in self.sync_queue)

            capacity = self.segment_limit - SEGMENT_HEADER_BYTES
            for job in self.image_queue:
                data_left = job.original_bytes - job.offset
                segments = (data_left + capacity - 1) // capacity
                total += data_left + SEGMENT_HEADER_BYTES * segments
                if image_id is not None and job.image_id == image_id:
                    return total
            return total

    # ---------------------------------------------------------------- queries
    def get_state(self) -> dict[str, Any]:
        with self._lock:
            return self._state_view()

    def get_received(
        self, kind: Optional[str] = None, include_sending: bool = True
    ) -> dict[str, Any]:
        with self._lock:
            frames = [
                f
                for f in self.frames
                if (kind is None or f.kind == kind)
                and (include_sending or f.completed)
            ]
            return {
                "clock_ms": self.clock_ms,
                "total_bytes_received": self.total_bytes_received,
                "bytes_per_ms": BYTES_PER_MS,
                "frame_count": len(frames),
                "frames": [self._frame_view(f) for f in frames],
            }

    def get_images(self) -> list[dict[str, Any]]:
        with self._lock:
            return [self._image_summary(j) for j in self.images.values()]

    def get_image(self, image_id: int) -> Optional[dict[str, Any]]:
        with self._lock:
            job = self.images.get(image_id)
            return None if job is None else self._image_detail(job)

    def get_frame(self, frame_id: int) -> Optional[dict[str, Any]]:
        with self._lock:
            for frame in self.frames:
                if frame.frame_id == frame_id:
                    return self._frame_view(frame)
            return None

    # ------------------------------------------------------------------ views
    def _state_view(self) -> dict[str, Any]:
        completed_frames = sum(1 for f in self.frames if f.completed)
        return {
            "clock_ms": self.clock_ms,
            "bandwidth_bytes_per_ms": BYTES_PER_MS,
            "segment_limit": self.segment_limit,
            "segment_header_bytes": SEGMENT_HEADER_BYTES,
            "segment_data_capacity": self.segment_limit - SEGMENT_HEADER_BYTES,
            "minimum_segment_limit": MIN_SEGMENT_LIMIT,
            "maximum_segment_limit": MAX_SEGMENT_LIMIT,
            "total_bytes_received": self.total_bytes_received,
            "queued_images": len(self.image_queue),
            "queued_sync_frames": len(self.sync_queue),
            "in_flight_frame": (
                self._frame_view(self.active) if self.active is not None else None
            ),
            "counts": {
                "images_submitted": len(self.images),
                "images_delivered": sum(
                    1 for j in self.images.values() if j.status == "delivered"
                ),
                "images_in_error": sum(
                    1 for j in self.images.values() if j.status == "error"
                ),
                "sync_frames_submitted": len(self.sync_jobs),
                "sync_frames_completed": sum(
                    1 for j in self.sync_jobs.values() if j.completed_ms is not None
                ),
                "frames_started": len(self.frames),
                "frames_completed": completed_frames,
                "bit_errors_pending": sum(
                    1 for e in self.bit_errors if e.status == "pending"
                ),
                "bit_errors_applied": sum(
                    1 for e in self.bit_errors if e.status == "applied"
                ),
                "bit_errors_missed": sum(
                    1 for e in self.bit_errors if e.status == "missed"
                ),
            },
        }

    def _frame_view(self, frame: FrameRecord) -> dict[str, Any]:
        payload_base64 = None
        if frame.kind == "sync" and frame.completed:
            payload_base64 = base64.b64encode(frame.content).decode("ascii")
        # Header bits are read from what the receiver holds, so a corrupted
        # segment header shows up (header_bit_errors > 0) with the raw
        # received bits while last_segment/segment_seq keep the sender intent.
        received_header = frame.received_header
        received_last = (
            bool(struct.unpack(">H", received_header)[0] & _HEADER_LAST_MASK)
            if len(received_header) == SEGMENT_HEADER_BYTES
            else None
        )
        received_seq = (
            struct.unpack(">H", received_header)[0] & _HEADER_SEQ_MASK
            if len(received_header) == SEGMENT_HEADER_BYTES
            else None
        )
        return {
            "frame_id": frame.frame_id,
            "kind": frame.kind,
            "started_ms": frame.started_ms,
            "header_bytes": frame.header_bytes,
            "content_bytes": frame.content_bytes,
            "wire_bytes": frame.wire_bytes,
            "bytes_received": frame.bytes_received,
            "first_byte_arrival_ms": frame.first_byte_arrival_ms,
            "last_byte_arrival_ms": frame.last_byte_arrival_ms,
            "completed_ms": frame.completed_ms,
            "status": "received" if frame.completed else "sending",
            "image_id": frame.image_id,
            "segment_seq": frame.segment_seq,
            "last_segment": frame.last_segment,
            "header_hex": frame.header.hex() if frame.header else None,
            "received_header_hex": (
                received_header.hex() if received_header else None
            ),
            "received_content_hex": (
                frame.received_content.hex() if frame.received_content else None
            ),
            "received_segment_seq": received_seq,
            "received_last_segment": received_last,
            "bit_error_ids": list(frame.bit_errors),
            "header_bit_errors": sum(
                1 for eid in frame.bit_errors if self._bit_error(eid).region == "header"
            ),
            "data_bit_errors": sum(
                1 for eid in frame.bit_errors if self._bit_error(eid).region == "data"
            ),
            "note": frame.note,
            "payload_base64": payload_base64,
        }

    def _queue_position(self, job: ImageJob) -> Optional[int]:
        for index, queued in enumerate(self.image_queue, start=1):
            if queued is job:  # identity, not dataclass equality
                return index
        return None

    def _image_summary(self, job: ImageJob) -> dict[str, Any]:
        return {
            "image_id": job.image_id,
            "name": job.name,
            "enqueue_order": job.enqueue_order,
            "status": job.status,
            "submitted_ms": job.submitted_ms,
            "original_bytes": job.original_bytes,
            "original_sha256": job.sha256,
            "segments_started": len(job.segments),
            "segments_completed": sum(1 for s in job.segments if s.completed),
            "wire_bytes_received": sum(s.bytes_received for s in job.segments),
            "data_bytes_assembled": len(job.reassembled),
            "delivered_ms": job.delivered_ms,
            "verified": job.verified,
            "error": job.error,
            "failure_ms": job.failure_ms,
            "error_segment_frame_id": job.error_segment_frame_id,
            "segments_after_error": job.segments_after_error,
            "queued_position": self._queue_position(job),
        }

    def _image_detail(self, job: ImageJob) -> dict[str, Any]:
        detail = self._image_summary(job)
        detail["segments"] = [self._frame_view(s) for s in job.segments]
        detail["received_sha256"] = (
            hashlib.sha256(job.reassembled).hexdigest()
            if job.reassembled
            else None
        )
        detail["content_base64"] = (
            base64.b64encode(job.reassembled).decode("ascii")
            if job.status == "delivered"
            else None
        )
        detail["delivery_reason"] = self._delivery_reason(job)
        detail["bit_error_ids"] = [
            eid for segment in job.segments for eid in segment.bit_errors
        ]
        return detail

    @staticmethod
    def _delivery_reason(job: ImageJob) -> str:
        if job.status == "delivered":
            return (
                "delivered: receiver reassembled every segment from bytes "
                "actually received and SHA-256 matches the original"
            )
        if job.status == "error":
            reasons = {
                "segment_header_corrupted": "segment header bit error broke "
                "the received sequence number",
                "segment_sequence_gap": "received segment sequence numbers "
                "are not contiguous",
                "image_verification_failed": "SHA-256 of the assembled bytes "
                "does not match the original",
                "image_exhausted_without_last_segment": "the image ran out of "
                "bytes before any segment carried the LAST flag, so the "
                "receiver never saw the end of the image",
                "segment_missing_data_bytes": "a segment arrived with fewer "
                "data bytes than the sender cut",
            }
            code = (job.error or "").split(":", 1)[0]
            explanation = reasons.get(code, "receiver rejected the image")
            return f"withheld: {job.error} ({explanation})"
        if job.status == "transmitting":
            return "withheld: image is still being transmitted"
        return "withheld: image is still queued"

    def _bit_error(self, error_id: int) -> BitError:
        for error in self.bit_errors:
            if error.error_id == error_id:
                return error
        raise KeyError(error_id)

    def get_bit_errors(self) -> dict[str, Any]:
        with self._lock:
            return {
                "clock_ms": self.clock_ms,
                "error_count": len(self.bit_errors),
                "errors": [self._bit_error_view(e) for e in self.bit_errors],
            }

    def get_bit_error(self, error_id: int) -> Optional[dict[str, Any]]:
        with self._lock:
            for error in self.bit_errors:
                if error.error_id == error_id:
                    return self._bit_error_view(error)
            return None

    def _bit_error_view(self, error: BitError) -> dict[str, Any]:
        data_offset = (
            error.byte_index_in_segment - SEGMENT_HEADER_BYTES
            if error.region == "data"
            else None
        )
        return {
            "error_id": error.error_id,
            "target_ms": error.target_ms,
            "bit": error.bit,
            "submitted_ms": error.submitted_ms,
            "status": error.status,
            "reason": error.reason,
            "frame_id": error.frame_id,
            "image_id": error.image_id,
            "segment_seq": error.segment_seq,
            "region": error.region,
            "byte_index_in_segment": error.byte_index_in_segment,
            "data_byte_index": data_offset,
            "segment_bytes": error.segment_bytes,
            "arrival_ms": error.target_ms if error.status == "applied" else None,
            "original_byte": error.original_byte,
            "corrupted_byte": error.corrupted_byte,
            "mask_hex": f"{1 << error.bit:02x}",
        }


engine = LinkEngine()
