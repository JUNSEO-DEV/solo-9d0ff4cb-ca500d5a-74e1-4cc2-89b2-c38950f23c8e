#!/usr/bin/env python3
"""Live self-check against a running instance (default http://127.0.0.1:8000).

Usage: python3 scripts/self_check.py [base_url]
Requires only the Python standard library.
"""

from __future__ import annotations

import base64
import hashlib
import json
import sys
import urllib.request

BASE = sys.argv[1].rstrip("/") if len(sys.argv) > 1 else "http://127.0.0.1:8000"


def call(method: str, path: str, body: dict | None = None) -> dict:
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(
        BASE + path,
        data=data,
        method=method,
        headers={"Content-Type": "application/json"} if data else {},
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        return json.load(resp)


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


def main() -> int:
    image = "".join(
        f"PATROL-CAM line={i:03d} {'ABCDEFGHIJ' * (i % 3 + 1)}\n"
        for i in range(1, 9)
    ).encode()
    sha = hashlib.sha256(image).hexdigest()
    checks: dict[str, object] = {}

    call("POST", "/reset")
    call("POST", "/segment-limit", {"limit": 22})
    img = call("POST", "/images", {"content_base64": b64(image), "name": "self-check"})

    mid = call("POST", "/advance", {"ms": 33})
    in_flight = mid["state"]["in_flight_frame"]
    print(f"t=33ms  in-flight segment #{in_flight['frame_id']} "
          f"wire={in_flight['wire_bytes']} sent={in_flight['bytes_received']}")

    sync = call("POST", "/sync", {
        "content_base64": b64(b"TCX-SYNC clock=33ms"),
        "note": "inserted mid-image",
    })
    print(f"sync queued at t={sync['clock_ms']}ms, position={sync['queued_position']}, "
          f"wire={sync['wire_bytes']}B")

    limit = call("POST", "/segment-limit", {"limit": 40})
    print(f"limit 22 -> 40 applied={limit['applied']}, "
          f"effective_from={limit['effective_from']}")
    rejected = call("POST", "/segment-limit", {"limit": 2})
    print(f"limit 2 rejected={not rejected['applied']}, reason={rejected['reason']}, "
          f"limit still {rejected['current_limit']}")
    checks["invalid_limit_rejected"] = not rejected["applied"]
    checks["limit_unchanged_after_reject"] = rejected["current_limit"] == 40

    tail = call("POST", "/advance", {"ms": 2000})

    detail = call("GET", f"/images/{img['image_id']}")
    checks["delivered"] = detail["status"] == "delivered"
    checks["sha256_matches"] = detail["received_sha256"] == sha
    checks["bytes_match"] = detail["data_bytes_assembled"] == len(image)

    received = call("GET", "/received")
    sync_frames = [f for f in received["frames"] if f["kind"] == "sync"]
    image_frames = [f for f in received["frames"] if f["kind"] == "image"]
    checks["sync_sent_before_image_finished"] = (
        sync_frames[0]["started_ms"] < detail["delivered_ms"]
    )
    checks["sync_payload_intact"] = (
        base64.b64decode(sync_frames[0]["payload_base64"]) == b"TCX-SYNC clock=33ms"
    )
    checks["every_segment_has_header"] = all(
        f["header_bytes"] == 2 for f in image_frames
    )
    checks["no_segment_over_limit"] = max(f["wire_bytes"] for f in image_frames) <= 40
    checks["wire_bytes_accounted"] = (
        sum(f["wire_bytes"] for f in received["frames"])
        == received["total_bytes_received"]
    )

    print("\nsegment timeline (wire bytes / content bytes / start..end ms):")
    for f in image_frames:
        print(f"  frame {f['frame_id']:>2} seq={f['segment_seq']:>2} "
              f"wire={f['wire_bytes']:>2} data={f['content_bytes']:>2} "
              f"{f['started_ms']}..{f['completed_ms']}"
              f"{'  LAST' if f['last_segment'] else ''}")
    print(f"\nsync frame {sync_frames[0]['frame_id']}: "
          f"{sync_frames[0]['started_ms']}..{sync_frames[0]['completed_ms']} ms, "
          f"note={sync_frames[0]['note']}")
    print(f"image delivered at {detail['delivered_ms']} ms "
          f"({detail['original_bytes']}B image + "
          f"{sum(f['wire_bytes'] for f in received['frames']) - detail['original_bytes']}B "
          f"headers+sync)")
    print(f"idle after delivery: {tail['idle_ms']} ms")

    print()
    failed = [k for k, v in checks.items() if not v]
    for key, value in checks.items():
        print(f"  [{'PASS' if value else 'FAIL'}] {key}")
    if failed:
        return 1
    return bit_error_self_check()


def bit_error_self_check() -> int:
    """Live checks for receive-side bit-error injection."""
    image = b"PATROL-CAM bit-error probe: " + bytes(range(32))
    limit = 12  # 2-byte header + 10 data bytes per segment
    checks: dict[str, object] = {}

    def fresh(target_ms: int, bit: int, n_bytes: int = 20, sync: bytes | None = None):
        call("POST", "/reset")
        call("POST", "/segment-limit", {"limit": limit})
        img = call("POST", "/images", {"content_base64": b64(image[:n_bytes])})
        if sync is not None:
            call("POST", "/sync", {"content_base64": b64(sync), "note": "probe"})
        err = call("POST", "/bit-errors", {"target_ms": target_ms, "bit": bit})
        call("POST", "/advance", {"ms": 2000})
        return img, err

    # A. header byte error (seq bit) -> sequence broken, image withheld.
    img, err = fresh(2, 3)
    record = call("GET", f"/bit-errors/{err['error_id']}")
    detail = call("GET", f"/images/{img['image_id']}")
    frames = call("GET", "/received?kind=image")["frames"]
    checks["header_error_applied"] = record["status"] == "applied"
    checks["header_region"] = record["region"] == "header"
    checks["header_frame_and_byte"] = (
        record["frame_id"] == 1 and record["byte_index_in_segment"] == 1
    )
    checks["header_arrival_ms"] = record["arrival_ms"] == 2
    checks["header_image_withheld"] = (
        detail["status"] == "error" and detail["content_base64"] is None
    )
    checks["header_reason_stated"] = (
        detail["delivery_reason"].startswith("withheld:")
        and "segment_header_corrupted" in detail["error"]
    )
    checks["header_sender_sent_all"] = (
        len(frames) == 2 and all(f["completed_ms"] == 12 * (i + 1) for i, f in enumerate(frames))
    )
    print(
        f"\n[A] header bit error  frame={record['frame_id']} byte#{record['byte_index_in_segment']} "
        f"arrival={record['arrival_ms']}ms status={record['status']}\n"
        f"    image={detail['status']} reason={detail['delivery_reason']}\n"
        f"    sender still sent frames={[(f['frame_id'], f['completed_ms']) for f in frames]}"
    )

    # B. data byte error -> full assembly, SHA mismatch, withheld.
    img, err = fresh(3, 1)
    record = call("GET", f"/bit-errors/{err['error_id']}")
    detail = call("GET", f"/images/{img['image_id']}")
    checks["data_error_applied"] = record["status"] == "applied"
    checks["data_region"] = record["region"] == "data"
    checks["data_byte_index"] = record["data_byte_index"] == 0
    checks["data_image_withheld"] = (
        detail["status"] == "error" and detail["content_base64"] is None
    )
    checks["data_sha_mismatch"] = detail["received_sha256"] != detail["original_sha256"]
    checks["data_fully_assembled_but_bad"] = (
        detail["data_bytes_assembled"] == detail["original_bytes"]
    )
    print(
        f"\n[B] data bit error    frame={record['frame_id']} byte#{record['byte_index_in_segment']} "
        f"(data#{record['data_byte_index']}) arrival={record['arrival_ms']}ms\n"
        f"    image={detail['status']} assembled={detail['data_bytes_assembled']}B "
        f"sha_match={detail['received_sha256'] == detail['original_sha256']}"
    )

    # C. target ms without any image byte -> missed, image intact.
    call("POST", "/reset")
    call("POST", "/segment-limit", {"limit": limit})
    img = call("POST", "/images", {"content_base64": b64(image[:10])})
    call("POST", "/advance", {"ms": 12})  # single segment 0..12, then idle
    err = call("POST", "/bit-errors", {"target_ms": 40, "bit": 0})
    call("POST", "/advance", {"ms": 100})
    record = call("GET", f"/bit-errors/{err['error_id']}")
    detail = call("GET", f"/images/{img['image_id']}")
    checks["missed_status"] = (
        record["status"] == "missed"
        and record["reason"] == "no_image_byte_at_target_ms"
    )
    checks["missed_has_no_frame"] = record["frame_id"] is None
    checks["missed_image_delivered"] = (
        detail["status"] == "delivered" and detail["verified"] is True
    )
    print(
        f"\n[C] missed target     status={record['status']} reason={record['reason']} "
        f"image={detail['status']}"
    )

    # D. LAST flag flipped -> receiver waits forever, sender still sends it all.
    # Sync takes 0..3, segment #0 3..15, LAST segment 15..27; its header
    # byte 0 arrives at 16 and bit 7 clears the 0x80 LAST flag.
    img, err = fresh(16, 7, n_bytes=20, sync=b"TCX")
    record = call("GET", f"/bit-errors/{err['error_id']}")
    detail = call("GET", f"/images/{img['image_id']}")
    frames = call("GET", "/received")["frames"]
    checks["last_flag_applied"] = record["status"] == "applied"
    checks["last_flag_image_withheld"] = (
        detail["status"] == "error" and detail["content_base64"] is None
    )
    checks["last_flag_reason"] = "exhausted_without_last_segment" in detail["error"]
    checks["last_flag_all_frames_arrived"] = all(
        f["completed_ms"] is not None for f in frames
    )
    checks["last_flag_frame_sizes_intact"] = all(
        f["wire_bytes"] == f["header_bytes"] + f["content_bytes"] for f in frames
    )
    print(
        f"\n[D] last-flag flipped frame={record['frame_id']} arrival={record['arrival_ms']}ms "
        f"image={detail['status']}\n"
        f"    frames={[(f['kind'], f['started_ms'], f['completed_ms']) for f in frames]}"
    )

    # E. one-shot vs stepped advance must agree.
    def snapshot(chunks):
        call("POST", "/reset")
        call("POST", "/segment-limit", {"limit": limit})
        img = call("POST", "/images", {"content_base64": b64(image[:40])})
        call("POST", "/bit-errors", {"target_ms": 9, "bit": 6})
        for chunk in chunks:
            call("POST", "/advance", {"ms": chunk})
        return (
            call("GET", "/bit-errors")["errors"],
            call("GET", f"/images/{img['image_id']}")["status"],
            call("GET", "/received")["frames"],
        )

    one = snapshot([2000])
    stepped = snapshot([1] * 2000)
    checks["slice_invariance"] = one == stepped
    print(f"\n[E] slice invariance one-shot == 2000x1ms: {one == stepped}")

    print()
    failed = [k for k, v in checks.items() if not v]
    for key, value in checks.items():
        print(f"  [{'PASS' if value else 'FAIL'}] {key}")
    return 0 if not failed else 1


if __name__ == "__main__":
    raise SystemExit(main())
