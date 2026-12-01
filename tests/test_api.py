"""HTTP-level contract tests for the FastAPI surface."""

from __future__ import annotations

import base64
import hashlib

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.simulation import MIN_SEGMENT_LIMIT, SEGMENT_HEADER_BYTES

client = TestClient(app)


@pytest.fixture(autouse=True)
def _reset():
    client.post("/reset")
    yield
    client.post("/reset")


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def _payload(n: int) -> bytes:
    return bytes((i * 13 + 5) % 256 for i in range(n))


def test_docs_and_openapi_are_served():
    assert client.get("/docs").status_code == 200
    assert client.get("/openapi.json").status_code == 200
    schema = client.get("/openapi.json").json()
    for path in (
        "/images",
        "/sync",
        "/segment-limit",
        "/advance",
        "/received",
        "/demo/run",
    ):
        assert path in schema["paths"]


def test_submit_image_and_sync_then_advance_to_delivery():
    payload = _payload(23)
    response = client.post(
        "/images", json={"content_base64": _b64(payload), "name": "cam-42"}
    )
    assert response.status_code == 201
    body = response.json()
    assert body["original_bytes"] == 23
    assert body["sha256"] == hashlib.sha256(payload).hexdigest()

    sync = client.post(
        "/sync", json={"content_base64": _b64(b"TCX"), "note": "mid-image"}
    )
    assert sync.status_code == 201
    assert sync.json()["wire_bytes"] == 3

    client.post("/segment-limit", json={"limit": 12})
    advance = client.post("/advance", json={"ms": 200}).json()
    assert advance["clock_after_ms"] == 200

    detail = client.get("/images/1").json()
    assert detail["status"] == "delivered"
    assert detail["verified"] is True
    assert detail["original_bytes"] == 23
    assert detail["data_bytes_assembled"] == 23
    assert detail["received_sha256"] == detail["original_sha256"]
    assert base64.b64decode(detail["content_base64"]) == payload

    received = client.get("/received", params={"kind": "sync"}).json()
    sync_frame = received["frames"][0]
    assert sync_frame["payload_base64"] == _b64(b"TCX")
    # The sync frame was queued before any segment started, so it takes the
    # line first: 3 bytes at ms 1..3.
    assert sync_frame["started_ms"] == 0
    assert sync_frame["first_byte_arrival_ms"] == 1
    assert sync_frame["completed_ms"] == 3


def test_segment_header_is_inside_limit():
    client.post("/images", json={"content_base64": _b64(_payload(30))})
    client.post("/segment-limit", json={"limit": 9})
    client.post("/advance", json={"ms": 1000})
    detail = client.get("/images/1").json()
    for segment in detail["segments"]:
        assert segment["header_bytes"] == SEGMENT_HEADER_BYTES
        assert segment["wire_bytes"] <= 9
        assert segment["content_bytes"] <= 9 - SEGMENT_HEADER_BYTES
        assert segment["header_hex"] is not None
        # header bit15 marks last segment; seq lives in bits 14..0
        raw = int(segment["header_hex"], 16)
        assert raw & 0x7FFF == segment["segment_seq"]
        assert bool(raw & 0x8000) == segment["last_segment"]
    assert sum(s["content_bytes"] for s in detail["segments"]) == 30


def test_invalid_limit_is_returned_not_applied():
    response = client.post("/segment-limit", json={"limit": 2})
    assert response.status_code == 200
    body = response.json()
    assert body["applied"] is False
    assert body["reason"] == "limit_below_minimum"
    assert body["minimum_limit"] == MIN_SEGMENT_LIMIT
    assert body["previous_limit"] == body["current_limit"]

    assert client.post("/segment-limit", json={"limit": 3}).json()["applied"] is True
    assert client.post("/segment-limit", json={"limit": 5000}).json()[
        "applied"
    ] is False


def test_limit_change_reports_in_flight_frame_that_keeps_its_size():
    client.post("/images", json={"content_base64": _b64(_payload(40))})
    client.post("/segment-limit", json={"limit": 16})
    client.post("/advance", json={"ms": 6})
    body = client.post("/segment-limit", json={"limit": 7}).json()
    assert body["applied"] is True
    assert body["effective_from"] == "next_segment_start"
    assert body["in_flight_frame"]["wire_bytes"] == 16
    assert body["in_flight_frame"]["bytes_received"] == 6

    client.post("/advance", json={"ms": 200})
    detail = client.get("/images/1").json()
    assert detail["segments"][0]["wire_bytes"] == 16
    assert all(s["wire_bytes"] <= 7 for s in detail["segments"][1:])
    assert detail["status"] == "delivered"
    assert detail["verified"] is True


def test_sync_priority_and_fifo_via_api():
    client.post("/images", json={"content_base64": _b64(_payload(60))})
    client.post("/segment-limit", json={"limit": 12})
    client.post("/advance", json={"ms": 5})

    for i in range(3):
        r = client.post(
            "/sync",
            json={"content_base64": _b64(f"S{i}".encode()), "note": f"s{i}"},
        )
        assert r.status_code == 201
        assert r.json()["queued_position"] == i + 1

    client.post("/advance", json={"ms": 1000})
    frames = client.get("/received").json()["frames"]
    kinds = [f["kind"] for f in frames]
    first_image = kinds.index("image")
    sync_positions = [i for i, k in enumerate(kinds) if k == "sync"]
    # First segment (image) finishes, then all three queued sync frames,
    # only then image segments resume.
    assert sync_positions == [1, 2, 3]
    assert kinds[4:] == ["image"] * (len(kinds) - 4)
    assert first_image == 0
    notes = [f["note"] for f in frames if f["kind"] == "sync"]
    assert notes == ["s0", "s1", "s2"]


def test_advance_reports_completed_frames_and_state():
    client.post("/images", json={"content_base64": _b64(_payload(20))})
    client.post("/segment-limit", json={"limit": 12})  # 8 data per segment
    result = client.post("/advance", json={"ms": 12}).json()
    assert result["advanced_ms"] == 12
    assert len(result["frames_completed"]) == 1
    assert result["frames_completed"][0]["wire_bytes"] == 12
    # The advance stopped exactly on the frame boundary; the next segment
    # has not been dispatched yet.
    assert result["state"]["in_flight_frame"] is None
    assert result["state"]["total_bytes_received"] == 12

    result = client.post("/advance", json={"ms": 1}).json()
    assert result["state"]["in_flight_frame"]["frame_id"] == 2
    assert result["state"]["in_flight_frame"]["started_ms"] == 12
    assert result["state"]["total_bytes_received"] == 13
    assert result["state"]["queued_images"] == 1


def test_received_arrival_times_and_byte_offsets():
    client.post("/images", json={"content_base64": _b64(_payload(9))})
    client.post("/segment-limit", json={"limit": 5})
    client.post("/advance", json={"ms": 1000})
    frames = client.get("/received").json()["frames"]
    cursor = 0
    for frame in frames:
        assert frame["first_byte_arrival_ms"] == cursor + 1
        assert frame["last_byte_arrival_ms"] == cursor + frame["wire_bytes"]
        assert frame["completed_ms"] == cursor + frame["wire_bytes"]
        cursor = frame["completed_ms"]
    assert client.get("/received", params={"include_sending": False}).json()[
        "frame_count"
    ] == len(frames)


def test_bad_inputs_are_rejected():
    assert client.post("/images", json={"content_base64": "!!!"}).status_code == 422
    assert client.post("/sync", json={"content_base64": ""}).status_code == 422
    assert client.post("/images", json={"content_base64": ""}).status_code == 422
    assert client.post("/advance", json={"ms": 0}).status_code == 422
    assert client.get("/images/999").status_code == 404
    assert client.get("/frames/999").status_code == 404
    assert client.get("/received", params={"kind": "bogus"}).status_code == 422


def test_demo_endpoint_runs_the_integration_scenario():
    response = client.post("/demo/run", json={"initial_limit": 22, "changed_limit": 40})
    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    summary = body["received_summary"]
    assert summary["image_delivered"] is True
    assert summary["image_verified_sha256"] is True
    assert summary["invalid_limit_rejected"] is True
    assert summary["wire_bytes_received"] == summary["wire_bytes_expected"]
    assert summary["assembled_data_bytes"] == summary["original_bytes"]
    assert len(body["sync_frames"]) == 1
    assert body["sync_frames"][0]["completed_ms"] is not None
    # The sync frame starts after the segment that was in flight at submit time.
    assert body["sync_frames"][0]["started_ms"] >= body["steps"][2]["detail"][
        "in_flight_frame"
    ]["started_ms"]
    assert body["image"]["status"] == "delivered"

    # Both old and new segment sizes appear in the delivered segment list.
    sizes = sorted({s["wire_bytes"] for s in body["image"]["segments"]})
    assert len(sizes) >= 2
    assert max(sizes) == 40


# --------------------------------------------------------------- bit errors
def test_bit_error_endpoints_appear_in_openapi():
    schema = client.get("/openapi.json").json()
    assert "/bit-errors" in schema["paths"]
    assert "/bit-errors/{error_id}" in schema["paths"]
    assert "/demo/bit-error" in schema["paths"]
    post = schema["paths"]["/bit-errors"]["post"]
    props = post["requestBody"]["content"]["application/json"]["schema"]
    assert props["$ref"].endswith("BitErrorSubmitRequest")


def test_bit_error_header_case_via_api():
    client.post("/segment-limit", json={"limit": 12})
    client.post("/images", json={"content_base64": _b64(_payload(20))})
    scheduled = client.post("/bit-errors", json={"target_ms": 2, "bit": 3})
    assert scheduled.status_code == 201
    body = scheduled.json()
    assert body["status"] == "pending"
    assert body["mask_hex"] == "08"

    advance = client.post("/advance", json={"ms": 1000}).json()
    assert advance["images_delivered"] == []

    record = client.get(f"/bit-errors/{body['error_id']}").json()
    assert record["status"] == "applied"
    assert record["region"] == "header"
    assert record["frame_id"] == 1
    assert record["byte_index_in_segment"] == 1
    assert record["arrival_ms"] == 2
    assert record["original_byte"] ^ record["corrupted_byte"] == 0x08

    detail = client.get("/images/1").json()
    assert detail["status"] == "error"
    assert detail["content_base64"] is None
    assert detail["delivery_reason"].startswith("withheld:")
    assert "segment_header_corrupted" in detail["error"]
    assert detail["data_bytes_assembled"] == 0  # receiver rejected at segment #0
    assert detail["segments_after_error"] == 1

    frames = client.get("/received", params={"kind": "image"}).json()["frames"]
    assert [f["completed_ms"] for f in frames] == [12, 24]
    assert detail["segments"][0]["received_header_hex"] != detail["segments"][0]["header_hex"]
    assert detail["segments"][0]["header_bit_errors"] == 1

    state = client.get("/state").json()
    assert state["counts"]["bit_errors_applied"] == 1
    assert state["counts"]["images_in_error"] == 1


def test_bit_error_data_case_is_withheld_via_api():
    client.post("/segment-limit", json={"limit": 12})
    client.post("/images", json={"content_base64": _b64(_payload(20))})
    client.post("/bit-errors", json={"target_ms": 5, "bit": 0})
    client.post("/advance", json={"ms": 1000})

    record = client.get("/bit-errors/1").json()
    assert record["status"] == "applied"
    assert record["region"] == "data"
    assert record["data_byte_index"] == 2
    detail = client.get("/images/1").json()
    assert detail["status"] == "error"
    assert detail["data_bytes_assembled"] == 20
    assert detail["delivery_reason"].startswith("withheld:")
    assert client.get("/state").json()["counts"]["images_delivered"] == 0


def test_bit_error_missed_via_api():
    client.post("/segment-limit", json={"limit": 12})
    client.post("/images", json={"content_base64": _b64(_payload(10))})
    client.post("/advance", json={"ms": 12})  # line is now idle
    client.post("/bit-errors", json={"target_ms": 40, "bit": 2})
    client.post("/advance", json={"ms": 100})

    record = client.get("/bit-errors/1").json()
    assert record["status"] == "missed"
    assert record["reason"] == "no_image_byte_at_target_ms"
    assert record["frame_id"] is None
    assert record["byte_index_in_segment"] is None
    assert record["arrival_ms"] is None
    assert client.get("/images/1").json()["status"] == "delivered"
    counts = client.get("/state").json()["counts"]
    assert counts["bit_errors_missed"] == 1
    assert counts["images_delivered"] == 1


def test_bit_error_bad_inputs():
    assert client.post("/bit-errors", json={"target_ms": 1, "bit": 8}).status_code == 422
    assert client.post("/bit-errors", json={"target_ms": 1, "bit": -1}).status_code == 422
    assert client.post("/bit-errors", json={"target_ms": 0, "bit": 0}).status_code == 422
    client.post("/advance", json={"ms": 7})
    assert client.post("/bit-errors", json={"target_ms": 7, "bit": 0}).status_code == 422
    assert client.get("/bit-errors/999").status_code == 404
    assert client.post("/bit-errors", json={"target_ms": 8, "bit": 0}).status_code == 201


def test_last_flag_bit_error_does_not_stop_sender_via_api():
    client.post("/segment-limit", json={"limit": 12})
    client.post("/images", json={"content_base64": _b64(_payload(20))})
    client.post("/images", json={"content_base64": _b64(_payload(5))})
    client.post("/sync", json={"content_base64": _b64(b"TCX")})
    # Sync takes 0..3.  Segment #0 runs 3..15, the LAST segment 15..27; its
    # header byte 0 arrives at 16.  Bit 7 clears the LAST flag (0x80 -> 0x00).
    client.post("/bit-errors", json={"target_ms": 16, "bit": 7})
    client.post("/advance", json={"ms": 1000})

    record = client.get("/bit-errors/1").json()
    assert record["status"] == "applied"
    assert record["segment_seq"] == 1
    first = client.get("/images/1").json()
    assert first["status"] == "error"
    assert first["content_base64"] is None
    assert "exhausted_without_last_segment" in first["error"]
    # The sender still sent both segments, then the next image.
    frames = client.get("/received").json()["frames"]
    assert [f["kind"] for f in frames] == ["sync", "image", "image", "image"]
    assert frames[2]["wire_bytes"] == 12  # LAST segment was sent in full
    assert frames[3]["image_id"] == 2
    assert frames[3]["started_ms"] == 27
    assert client.get("/images/2").json()["status"] == "delivered"


def test_bit_error_demo_endpoint_runs_all_scenarios():
    response = client.post("/demo/bit-error", json={})
    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    scenarios = [case["scenario"] for case in body["cases"]]
    assert scenarios == ["header", "data", "missed", "last_flag"]
    for case in body["cases"]:
        assert case["checks"]["arrivals_unaffected_by_error"] is True
        assert case["checks"]["sender_sent_every_segment"] is True
        assert case["checks"]["wire_bytes_received"] == case["checks"][
            "wire_bytes_expected"
        ]
    header = body["cases"][0]
    assert header["error"]["region"] == "header"
    assert header["image"]["status"] == "error"
    assert header["image"]["content_base64"] is None
    data = body["cases"][1]
    assert data["error"]["region"] == "data"
    assert data["image"]["delivered_ms"] is None
    missed = body["cases"][2]
    assert missed["error"]["status"] == "missed"
    assert missed["image"]["status"] == "delivered"
    last_flag = body["cases"][3]
    assert last_flag["error"]["status"] == "applied"
    assert last_flag["image"]["status"] == "error"
    assert last_flag["checks"]["segments_after_error"] == 0


def test_bit_error_demo_rejects_unknown_scenario():
    response = client.post("/demo/bit-error", json={"scenarios": ["bogus"]})
    assert response.status_code == 422
    assert client.post("/demo/bit-error", json={"scenarios": []}).status_code == 422


def test_last_flag_flipped_to_one_does_not_cut_sender_short():
    client.post("/segment-limit", json={"limit": 12})
    client.post("/images", json={"content_base64": _b64(_payload(30))})
    client.post("/images", json={"content_base64": _b64(_payload(5))})
    # Segment #0 header byte 0 arrives at ms 1; bit 7 sets the LAST flag
    # on what is really a middle segment.
    client.post("/bit-errors", json={"target_ms": 1, "bit": 7})
    client.post("/advance", json={"ms": 1000})

    first = client.get("/images/1").json()
    assert first["status"] == "error"
    assert first["content_base64"] is None
    assert "image_length_mismatch" in first["error"]
    assert first["segments_after_error"] == 2
    frames = client.get("/received", params={"kind": "image"}).json()["frames"]
    assert len(frames) == 4  # 3 segments of image 1 + 1 segment of image 2
    assert sum(f["content_bytes"] for f in frames) == 35
    assert client.get("/images/2").json()["status"] == "delivered"
