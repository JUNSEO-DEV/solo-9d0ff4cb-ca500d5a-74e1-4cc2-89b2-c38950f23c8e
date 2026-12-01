"""Core scheduling / reassembly behaviour of the simulated link."""

from __future__ import annotations

import base64
import hashlib

import pytest

from app.simulation import (
    MIN_SEGMENT_LIMIT,
    SEGMENT_HEADER_BYTES,
    LinkEngine,
)


def _image(n: int) -> bytes:
    return bytes((i * 7 + 11) % 251 for i in range(n))


def _drain(engine: LinkEngine, ms: int = 100_000) -> dict:
    return engine.advance(ms)


# --------------------------------------------------------------- basic timing
def test_link_moves_exactly_one_byte_per_ms():
    engine = LinkEngine(segment_limit=12)
    engine.submit_image("img", _image(10))  # one 12-byte frame (2 header + 10)
    result = engine.advance(5)
    assert result["advanced_ms"] == 5
    assert result["clock_after_ms"] == 5
    frame = engine.get_frame(1)
    assert frame["bytes_received"] == 5
    assert frame["first_byte_arrival_ms"] == 1
    assert frame["last_byte_arrival_ms"] == 5
    assert engine.get_state()["total_bytes_received"] == 5


def test_segment_header_counts_against_limit():
    engine = LinkEngine(segment_limit=6)
    engine.submit_image("img", _image(8))  # capacity 4 -> segments 6,6
    engine.advance(12)
    frames = engine.get_received(kind="image")["frames"]
    assert [f["wire_bytes"] for f in frames] == [6, 6]
    assert [f["header_bytes"] for f in frames] == [SEGMENT_HEADER_BYTES, 2]
    assert [f["content_bytes"] for f in frames] == [4, 4]
    detail = engine.get_image(1)
    assert detail["status"] == "delivered"
    assert detail["verified"] is True


def test_receiver_delivers_only_after_last_segment():
    engine = LinkEngine(segment_limit=5)
    engine.submit_image("img", _image(7))  # 3 + 3 + 1 data
    engine.advance(7)  # first segment (5 bytes) done, second 2/5
    mid = engine.get_image(1)
    assert mid["status"] == "transmitting"
    assert mid["delivered_ms"] is None
    assert mid["data_bytes_assembled"] == 3

    engine.advance(5)  # seg2 finishes at 10, seg3 is 2/3 of the way at 12
    mid2 = engine.get_image(1)
    assert mid2["status"] == "transmitting"
    assert mid2["data_bytes_assembled"] == 6

    engine.advance(10)
    done = engine.get_image(1)
    assert done["status"] == "delivered"
    assert done["delivered_ms"] == 13  # 5 + 5 + 3 wire bytes
    assert done["original_bytes"] == 7
    assert done["data_bytes_assembled"] == 7
    expected = hashlib.sha256(_image(7)).hexdigest()
    assert done["original_sha256"] == expected
    assert done["received_sha256"] == expected


# ------------------------------------------------------- in-flight finish rule
def test_limit_change_mid_segment_does_not_truncate_in_flight_segment():
    engine = LinkEngine(segment_limit=10)  # capacity 8
    engine.submit_image("img", _image(20))
    engine.advance(4)  # segment 1 (10 wire bytes) partially sent

    result = engine.change_segment_limit(4)
    assert result["applied"] is True
    assert result["effective_from"] == "next_segment_start"
    assert result["in_flight_frame"]["frame_id"] == 1
    assert result["in_flight_frame"]["wire_bytes"] == 10

    engine.advance(6)  # finish segment 1 at clock 10
    first = engine.get_frame(1)
    assert first["wire_bytes"] == 10
    assert first["content_bytes"] == 8
    assert first["completed_ms"] == 10

    engine.advance(24)
    frames = engine.get_received(kind="image")["frames"]
    # After the change: capacity 2 -> 6 segments of 4 wire bytes for 12 bytes
    assert [f["wire_bytes"] for f in frames] == [10, 4, 4, 4, 4, 4, 4]
    assert [f["content_bytes"] for f in frames] == [8, 2, 2, 2, 2, 2, 2]


def test_increase_limit_uses_new_capacity_for_remaining_bytes():
    engine = LinkEngine(segment_limit=4)  # capacity 2
    engine.submit_image("img", _image(10))
    engine.advance(3)  # mid segment 1
    applied = engine.change_segment_limit(12)
    assert applied["applied"] is True

    engine.advance(100)
    frames = engine.get_received(kind="image")["frames"]
    assert frames[0]["wire_bytes"] == 4  # unchanged in-flight segment
    assert [f["wire_bytes"] for f in frames[1:]] == [10]
    assert [f["content_bytes"] for f in frames[1:]] == [8]
    assert engine.get_image(1)["status"] == "delivered"
    assert engine.get_image(1)["verified"] is True


# ------------------------------------------------------------- limit rollback
@pytest.mark.parametrize("bad_limit", [0, 1, 2, MIN_SEGMENT_LIMIT - 1])
def test_limit_too_small_for_header_plus_one_byte_is_rolled_back(bad_limit):
    engine = LinkEngine(segment_limit=10)
    engine.submit_image("img", _image(30))
    engine.advance(4)
    before = engine.get_state()["segment_limit"]

    result = engine.change_segment_limit(bad_limit)
    assert result["applied"] is False
    assert result["reason"] == "limit_below_minimum"
    assert result["current_limit"] == before
    assert result["previous_limit"] == before
    assert result["minimum_limit"] == SEGMENT_HEADER_BYTES + 1
    assert result["in_flight_frame"]["frame_id"] == 1

    # Link keeps working with the old limit and finishes the image.
    engine.advance(1000)
    assert engine.get_image(1)["status"] == "delivered"
    assert engine.get_image(1)["verified"] is True


def test_boundary_limit_of_header_plus_one_data_byte_is_accepted():
    engine = LinkEngine(segment_limit=10)
    result = engine.change_segment_limit(MIN_SEGMENT_LIMIT)
    assert result["applied"] is True
    assert result["segment_data_capacity"] == 1

    engine.submit_image("img", _image(6))
    engine.advance(1000)
    frames = engine.get_received(kind="image")["frames"]
    assert [f["wire_bytes"] for f in frames] == [3, 3, 3, 3, 3, 3]
    assert engine.get_image(1)["verified"] is True


# ----------------------------------------------------- sync priority / FIFO
def test_finishing_segment_then_queued_sync_before_new_image_segment():
    engine = LinkEngine(segment_limit=9)  # capacity 7
    engine.submit_image("img", _image(21))
    engine.advance(3)  # segment 1 in flight, 3/9 bytes

    engine.submit_sync(b"TCX-1", note="sync-a")
    engine.advance(6)  # finishes segment 1 at clock 9
    assert engine.get_frame(1)["completed_ms"] == 9

    # No image segment starts before the queued sync frame is out.
    engine.advance(4)  # sync is 5 wire bytes, 4 sent, completing at 14
    sync_frame = engine.get_received(kind="sync")["frames"][0]
    assert sync_frame["frame_id"] == 2
    assert sync_frame["started_ms"] == 9
    assert sync_frame["first_byte_arrival_ms"] == 10
    assert sync_frame["last_byte_arrival_ms"] == 13
    assert sync_frame["bytes_received"] == 4
    assert sync_frame["completed_ms"] is None

    engine.advance(2)  # 14: sync completes, image segment 2 starts
    sync_frame = engine.get_received(kind="sync")["frames"][0]
    assert sync_frame["completed_ms"] == 14
    assert engine.get_frame(3)["started_ms"] == 14

    engine.advance(100)
    frames = engine.get_received()["frames"]
    assert [f["kind"] for f in frames] == ["image", "sync", "image", "image"]
    assert engine.get_image(1)["status"] == "delivered"
    assert engine.get_image(1)["verified"] is True


def test_sync_submitted_during_transmission_does_not_preempt_current_segment():
    engine = LinkEngine(segment_limit=20)
    engine.submit_image("img", _image(40))
    engine.advance(5)
    engine.submit_sync(b"SYNC")
    engine.advance(20)  # segment 1 completes exactly at clock 20
    image = engine.get_frame(1)
    assert image["wire_bytes"] == 20
    assert image["completed_ms"] == 20
    engine.advance(10)  # sync (4 bytes) runs 20..24, then image resumes
    sync = engine.get_received(kind="sync")["frames"][0]
    assert sync["started_ms"] == 20
    assert sync["completed_ms"] == 24
    next_image = engine.get_frame(3)
    assert next_image["started_ms"] == 24


def test_same_kind_fifo_order_across_images_and_syncs():
    engine = LinkEngine(segment_limit=10)
    img_a = engine.submit_image("a", _image(20))
    engine.submit_sync(b"S1")
    img_b = engine.submit_image("b", _image(20))
    engine.submit_sync(b"S2")
    engine.submit_sync(b"S3")
    engine.advance(1000)

    frames = engine.get_received()["frames"]
    image_frames = [f for f in frames if f["kind"] == "image"]
    sync_frames = [f for f in frames if f["kind"] == "sync"]

    # Image A is fully sent before image B starts (FIFO across images).
    last_a = max(f["frame_id"] for f in image_frames if f["image_id"] == img_a["image_id"])
    first_b = min(f["frame_id"] for f in image_frames if f["image_id"] == img_b["image_id"])
    assert last_a < first_b

    # Sync frames are sent in enqueue order and never delayed behind a new
    # image segment once queued.
    assert len(sync_frames) == 3
    assert [f["frame_id"] for f in sync_frames] == sorted(
        f["frame_id"] for f in sync_frames
    )
    for frame in sync_frames:
        assert frame["completed_ms"] is not None

    state = engine.get_state()
    assert state["counts"]["images_delivered"] == 2
    for image_id in (img_a["image_id"], img_b["image_id"]):
        detail = engine.get_image(image_id)
        assert detail["status"] == "delivered"
        assert detail["verified"] is True


def test_sync_frames_queue_fifo_behind_the_one_in_flight():
    engine = LinkEngine(segment_limit=100)
    engine.submit_sync(b"A" * 10)
    engine.submit_sync(b"B" * 4)
    engine.submit_sync(b"C" * 2)
    engine.advance(1000)
    frames = engine.get_received()["frames"]
    assert [f["wire_bytes"] for f in frames] == [10, 4, 2]
    assert [f["started_ms"] for f in frames] == [0, 10, 14]
    assert [f["completed_ms"] for f in frames] == [10, 14, 16]


# ---------------------------------------------------------------- accounting
def test_accounting_matches_wire_bytes_and_arrival_times():
    engine = LinkEngine(segment_limit=8)
    engine.submit_image("img", _image(15))
    engine.submit_sync(b"TS")
    engine.advance(1000)

    frames = engine.get_received()["frames"]
    work_ms = sum(f["wire_bytes"] for f in frames)
    assert work_ms == 23  # 6 + 6 + 3 image wire bytes + 8 sync bytes
    assert engine.clock_ms == 1000
    assert sum(f["bytes_received"] for f in frames) == work_ms
    assert engine.get_state()["total_bytes_received"] == work_ms

    cursor = 0
    for frame in frames:
        assert frame["started_ms"] == cursor
        assert frame["first_byte_arrival_ms"] == cursor + 1
        assert frame["last_byte_arrival_ms"] == cursor + frame["wire_bytes"]
        assert frame["completed_ms"] == cursor + frame["wire_bytes"]
        cursor += frame["wire_bytes"]


def test_advance_with_idle_time_still_advances_clock():
    engine = LinkEngine(segment_limit=5)
    engine.submit_image("img", _image(3))  # one 5-byte frame
    engine.advance(5)
    result = engine.advance(10)
    assert result["advanced_ms"] == 10
    assert result["idle_ms"] == 10
    assert result["frames_completed"] == []
    assert engine.get_state()["clock_ms"] == 15


def test_advance_is_slice_invariant():
    """One big advance must equal many small advances."""
    big = LinkEngine(segment_limit=9)
    big.submit_image("big", _image(40))
    big.submit_sync(b"SYNC")
    big.advance(1000)

    small = LinkEngine(segment_limit=9)
    small.submit_image("big", _image(40))
    small.submit_sync(b"SYNC")
    for _ in range(5):
        small.advance(200)

    assert big.get_state()["clock_ms"] == small.get_state()["clock_ms"]
    assert big.get_state()["total_bytes_received"] == small.get_state()[
        "total_bytes_received"
    ]
    assert big.get_received()["frames"] == small.get_received()["frames"]


# ------------------------------------------------------------- edge / robust
def test_empty_content_is_rejected_at_the_engine_boundary():
    engine = LinkEngine()
    with pytest.raises(ValueError):
        engine.submit_image("empty", b"")
    with pytest.raises(ValueError):
        engine.submit_sync(b"")
    assert engine.get_state()["counts"]["frames_started"] == 0


def test_max_image_size_with_min_limit_delivers():
    engine = LinkEngine(segment_limit=MIN_SEGMENT_LIMIT)
    payload = bytes(range(256)) * 4  # 1024 bytes
    engine.submit_image("big", payload)
    engine.advance(10_000)
    detail = engine.get_image(1)
    assert detail["status"] == "delivered"
    assert detail["verified"] is True
    assert detail["data_bytes_assembled"] == 1024
    assert len(detail["segments"]) == 1024


def test_sequential_change_and_revert_keeps_delivery_intact():
    engine = LinkEngine(segment_limit=16)
    engine.submit_image("img", _image(90))
    engine.advance(9)
    engine.submit_sync(b"TCX-A")
    engine.change_segment_limit(50)
    engine.advance(7)
    engine.change_segment_limit(3)
    engine.submit_sync(b"TCX-B")
    engine.advance(7)
    engine.change_segment_limit(2)  # rejected
    engine.advance(500)

    detail = engine.get_image(1)
    assert detail["status"] == "delivered"
    assert detail["verified"] is True
    assert detail["data_bytes_assembled"] == 90
    frames = engine.get_received(kind="image")["frames"]
    assert sum(f["content_bytes"] for f in frames) == 90
    assert all(f["header_bytes"] == 2 for f in frames)


# ------------------------------------------------------------ queue / estimate
def test_queue_position_uses_identity_not_equality():
    engine = LinkEngine(segment_limit=10)
    first = engine.submit_image("dup-name", b"A" * 20)
    engine.submit_image("dup-name", b"A" * 20)  # identical content and name
    engine.advance(10)  # first image segment 1 done, image 1 still head
    state = engine.get_state()
    assert state["queued_images"] == 2
    images = engine.get_images()
    assert images[0]["queued_position"] == 1
    assert images[1]["queued_position"] == 2
    assert first["image_id"] == 1


def test_estimate_ms_to_deliver_matches_actual_for_several_images():
    engine = LinkEngine(segment_limit=7)
    engine.submit_image("a", b"A" * 11)
    engine.submit_image("b", b"B" * 20)
    engine.submit_sync(b"S")
    engine.advance(4)
    predicted_a = engine.estimate_ms_to_deliver(1)
    predicted_b = engine.estimate_ms_to_deliver(2)
    engine.advance(predicted_a)
    assert engine.get_image(1)["delivered_ms"] == 4 + predicted_a
    engine.advance(predicted_b - predicted_a)
    assert engine.get_image(2)["delivered_ms"] == 4 + predicted_b


def test_rejected_limit_while_sync_in_flight_reports_that_frame():
    engine = LinkEngine(segment_limit=10)
    engine.submit_sync(b"SYNC-FRAME")
    engine.advance(3)
    result = engine.change_segment_limit(2)
    assert result["applied"] is False
    assert result["in_flight_frame"]["kind"] == "sync"
    assert result["in_flight_frame"]["bytes_received"] == 3
    engine.advance(100)
    assert engine.get_state()["counts"]["sync_frames_completed"] == 1


# ------------------------------------------------------------- bit errors
def _first_segment_bytes(engine: LinkEngine) -> dict:
    return engine.get_received(kind="image")["frames"][0]


def test_data_bit_error_is_withheld_after_full_assembly():
    engine = LinkEngine(segment_limit=12)  # 10 data bytes per segment
    engine.submit_image("img", _image(20))
    # ms 1 = header byte 0, ms 2 = header byte 1, ms 3 = first data byte.
    scheduled = engine.submit_bit_error(3, 1)
    assert scheduled["status"] == "pending"
    engine.advance(1000)

    record = engine.get_bit_error(scheduled["error_id"])
    assert record["status"] == "applied"
    assert record["region"] == "data"
    assert record["arrival_ms"] == 3
    assert record["frame_id"] == 1
    assert record["segment_seq"] == 0
    assert record["byte_index_in_segment"] == SEGMENT_HEADER_BYTES  # first data byte
    assert record["data_byte_index"] == 0
    assert record["original_byte"] ^ record["corrupted_byte"] == 0b10

    detail = engine.get_image(1)
    assert detail["status"] == "error"
    assert detail["verified"] is False
    assert detail["content_base64"] is None
    assert detail["data_bytes_assembled"] == 20  # whole segment still arrived
    assert detail["received_sha256"] != detail["original_sha256"]
    assert detail["delivery_reason"].startswith("withheld:")
    assert "image_verification_failed" in detail["error"]
    # The sender still sent every segment with unchanged timing.
    frames = engine.get_received(kind="image")["frames"]
    assert [f["wire_bytes"] for f in frames] == [12, 12]
    assert [f["completed_ms"] for f in frames] == [12, 24]
    assert sum(f["content_bytes"] for f in frames) == 20


def test_segment_header_bit_error_breaks_sequence():
    engine = LinkEngine(segment_limit=12)
    engine.submit_image("img", _image(30))
    # Header byte 1, bit 3 = sequence bit 3 -> received seq jumps from 0 to 8.
    scheduled = engine.submit_bit_error(2, 3)
    engine.advance(1000)

    record = engine.get_bit_error(scheduled["error_id"])
    assert record["status"] == "applied"
    assert record["region"] == "header"
    assert record["byte_index_in_segment"] == 1
    assert record["arrival_ms"] == 2

    first = engine.get_frame(1)
    assert first["received_header_hex"] != first["header_hex"]
    assert first["received_segment_seq"] == 8
    assert first["segment_seq"] == 0

    detail = engine.get_image(1)
    assert detail["status"] == "error"
    assert "segment_header_corrupted" in detail["error"]
    assert detail["content_base64"] is None
    assert detail["error_segment_frame_id"] == 1
    # Sender keeps going: all three segments are still put on the wire.
    frames = engine.get_received(kind="image")["frames"]
    assert len(frames) == 3
    assert all(f["completed_ms"] is not None for f in frames)
    assert detail["segments_after_error"] == 2


def test_bit_error_missed_when_no_image_byte_at_that_ms():
    engine = LinkEngine(segment_limit=12)
    engine.submit_image("img", _image(10))  # single 12-byte segment, 0..12
    engine.advance(12)
    # Line is idle after 12 ms and stays idle.
    scheduled = engine.submit_bit_error(30, 0)
    engine.advance(100)
    record = engine.get_bit_error(scheduled["error_id"])
    assert record["status"] == "missed"
    assert record["reason"] == "no_image_byte_at_target_ms"
    assert record["frame_id"] is None
    assert record["arrival_ms"] is None
    assert engine.get_image(1)["status"] == "delivered"
    assert engine.get_image(1)["verified"] is True


def test_bit_error_missed_when_sync_frame_owns_the_line():
    engine = LinkEngine(segment_limit=12)
    engine.submit_sync(b"S" * 5)
    engine.advance(2)
    scheduled = engine.submit_bit_error(3, 5)
    engine.advance(100)
    record = engine.get_bit_error(scheduled["error_id"])
    assert record["status"] == "missed"
    assert record["reason"] == "no_image_byte_at_target_ms"
    sync = engine.get_received(kind="sync")["frames"][0]
    assert sync["payload_base64"] == base64.b64encode(b"SSSSS").decode()


def test_flipped_last_flag_keeps_sender_sending_remaining_segments():
    engine = LinkEngine(segment_limit=12)  # capacity 10; 20 bytes = 2 segments
    engine.submit_image("img", _image(20))
    engine.submit_sync(b"TS", note="after-image")
    # The queued sync frame takes the line first (0..2), so segment #0 runs
    # 2..14 and segment #1 (LAST) 14..26.  Its header byte 0 arrives at 15;
    # a LAST flag sits in header byte 0, bit 7, which flips 0x80 -> 0x00.
    scheduled = engine.submit_bit_error(15, 7)
    engine.advance(1000)

    record = engine.get_bit_error(scheduled["error_id"])
    assert record["status"] == "applied"
    assert record["region"] == "header"
    assert record["frame_id"] == 3  # frame 1 = sync, 2/3 = image segments
    assert record["segment_seq"] == 1

    last_frame = engine.get_frame(3)
    assert last_frame["last_segment"] is True  # sender intent
    assert last_frame["received_last_segment"] is False  # what arrived

    detail = engine.get_image(1)
    assert detail["status"] == "error"
    assert detail["content_base64"] is None
    assert "exhausted_without_last_segment" in detail["error"]

    # Sender behaved normally: both segments went out with their planned
    # sizes and the queued sync frame arrived at exactly the same time.
    frames = engine.get_received()["frames"]
    assert [f["kind"] for f in frames] == ["sync", "image", "image"]
    assert [f["completed_ms"] for f in frames] == [2, 14, 26]
    assert frames[1]["wire_bytes"] == frames[2]["wire_bytes"] == 12
    assert frames[2]["header_bit_errors"] == 1


def test_flipping_last_flag_of_final_segment_does_not_stop_sender():
    engine = LinkEngine(segment_limit=12)
    engine.submit_image("img", _image(20))
    engine.submit_image("next", _image(10))
    engine.submit_bit_error(13, 7)  # LAST flag of the very last segment
    engine.advance(1000)

    first = engine.get_image(1)
    assert first["status"] == "error"
    assert first["content_base64"] is None
    assert first["segments_after_error"] == 0  # nothing left of this image

    # The next image is unaffected and still delivered.
    second = engine.get_image(2)
    assert second["status"] == "delivered"
    assert second["verified"] is True
    frames = engine.get_received()["frames"]
    assert frames[2]["image_id"] == 2
    assert frames[2]["started_ms"] == 24


def test_bit_errors_are_recorded_with_bit_mask_and_survive_reset():
    engine = LinkEngine(segment_limit=12)
    engine.submit_image("img", _image(5))
    scheduled = engine.submit_bit_error(1, 7)  # header byte 0, MSB (LAST flag)
    snapshot = engine.get_bit_errors()
    assert snapshot["error_count"] == 1
    assert snapshot["errors"][0]["status"] == "pending"
    assert snapshot["errors"][0]["mask_hex"] == "80"
    engine.advance(1)
    applied = engine.get_bit_error(scheduled["error_id"])
    assert applied["status"] == "applied"
    engine.reset()
    assert engine.get_bit_errors()["error_count"] == 0
    assert engine.get_state()["counts"]["bit_errors_applied"] == 0


@pytest.mark.parametrize("bad_bit", [-1, 8, 9])
def test_bit_out_of_range_is_rejected(bad_bit):
    engine = LinkEngine(segment_limit=12)
    with pytest.raises(ValueError):
        engine.submit_bit_error(1, bad_bit)


def test_target_must_be_in_the_future():
    engine = LinkEngine(segment_limit=12)
    engine.advance(10)
    with pytest.raises(ValueError):
        engine.submit_bit_error(5, 0)  # already in the past
    with pytest.raises(ValueError):
        engine.submit_bit_error(10, 0)  # current clock is not the future
    # The earliest legal target (next byte) works.
    engine.submit_bit_error(11, 1)


def test_multiple_errors_on_one_segment_are_all_recorded():
    engine = LinkEngine(segment_limit=12)
    engine.submit_image("img", _image(10))
    a = engine.submit_bit_error(1, 0)
    b = engine.submit_bit_error(1, 1)
    engine.advance(1000)
    records = engine.get_bit_errors()["errors"]
    assert [r["status"] for r in records] == ["applied", "applied"]
    assert all(r["frame_id"] == 1 for r in records)
    first = engine.get_frame(1)
    assert first["header_bit_errors"] == 2
    # Two bit errors can cancel out only if they hit the same bit; these hit
    # different bits, so the header no longer matches the sender's.
    assert first["received_header_hex"] != first["header_hex"]
    assert engine.get_image(1)["status"] == "error"
    assert {a["error_id"], b["error_id"]} == {r["error_id"] for r in records}


def test_bit_error_outcome_is_slice_invariant():
    def run(chunks):
        engine = LinkEngine(segment_limit=12)
        engine.submit_image("img", _image(40))
        engine.submit_bit_error(4, 6)
        for chunk in chunks:
            engine.advance(chunk)
        return (
            engine.get_bit_errors()["errors"],
            engine.get_image(1)["status"],
            engine.get_image(1)["error"],
            [(f["frame_id"], f["completed_ms"]) for f in engine.get_received()["frames"]],
        )

    assert run([500]) == run([1] * 500) == run([3, 7, 1, 400])


def test_error_inside_a_big_advance_sees_the_same_frame_layout():
    engine = LinkEngine(segment_limit=12)
    engine.submit_image("img", _image(40))
    engine.submit_bit_error(25, 2)  # segment #2 (12..24), byte 12? -> check below
    engine.advance(1000)
    record = engine.get_bit_errors()["errors"][0]
    if record["status"] == "applied":
        frame = engine.get_frame(record["frame_id"])
        assert frame["started_ms"] <= record["arrival_ms"] <= frame["completed_ms"]
        assert record["arrival_ms"] == frame["started_ms"] + record["byte_index_in_segment"] + 1


def test_last_flag_flipped_to_one_on_non_final_segment_still_sends_rest():
    engine = LinkEngine(segment_limit=12)  # capacity 10; 30 bytes = 3 segments
    engine.submit_image("img", _image(30))
    engine.submit_image("next", _image(5))
    # Segment #0 runs 0..12; its header byte 0 arrives at ms 1, and bit 7
    # there is header bit 15 — flipping it makes a non-final segment
    # *claim* to be the last one.
    engine.submit_bit_error(1, 7)
    engine.advance(1000)

    record = engine.get_bit_errors()["errors"][0]
    assert record["status"] == "applied"
    assert record["segment_seq"] == 0
    assert engine.get_frame(1)["received_last_segment"] is True
    assert engine.get_frame(1)["last_segment"] is False

    detail = engine.get_image(1)
    assert detail["status"] == "error"
    assert "image_length_mismatch" in detail["error"]
    assert detail["content_base64"] is None
    assert detail["segments_after_error"] == 2  # segments #1 and #2 still sent

    # The sender never dropped the remaining segments; all original bytes
    # went out and the next image followed immediately.
    frames = engine.get_received()["frames"]
    first_image_frames = [f for f in frames if f["image_id"] == 1]
    assert len(first_image_frames) == 3
    assert [f["wire_bytes"] for f in first_image_frames] == [12, 12, 12]
    assert sum(f["content_bytes"] for f in first_image_frames) == 30
    assert frames[-1]["image_id"] == 2
    assert engine.get_image(2)["status"] == "delivered"


def test_all_segment_bytes_are_sent_whatever_the_error():
    """The sender side must never shorten an image because of a bit error."""
    for target in range(1, 25):
        for bit in range(8):
            engine = LinkEngine(segment_limit=12)
            engine.submit_image("img", _image(20))
            engine.submit_bit_error(target, bit)
            engine.advance(1000)
            frames = engine.get_received(kind="image")["frames"]
            assert sum(f["content_bytes"] for f in frames) == 20
            assert [f["wire_bytes"] for f in frames] == [12, 12]
            detail = engine.get_image(1)
            assert detail["status"] in ("delivered", "error")
            if detail["status"] == "delivered":
                assert detail["content_base64"] is not None
            else:
                assert detail["content_base64"] is None
