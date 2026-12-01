"""FastAPI surface for the patrol-camera low-speed link integration API."""

from __future__ import annotations

import base64
import binascii
from typing import Annotated, Any, Optional

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import HTMLResponse

from .models import (
    AdvanceRequest,
    AdvanceResponse,
    BitErrorListResponse,
    BitErrorSubmitRequest,
    BitErrorSubmitResponse,
    BitErrorView,
    DemoBitErrorCase,
    DemoBitErrorRequest,
    DemoBitErrorResult,
    DemoResult,
    DemoRunRequest,
    DemoStep,
    FrameView,
    ImageDetail,
    ImageSubmitRequest,
    ImageSubmitResponse,
    ImageSummary,
    LimitChangeResponse,
    ReceivedResponse,
    SegmentLimitRequest,
    StateView,
    SyncSubmitRequest,
    SyncSubmitResponse,
)
from .simulation import (
    MAX_IMAGE_BYTES,
    MAX_SEGMENT_LIMIT,
    MAX_SYNC_BYTES,
    MIN_SEGMENT_LIMIT,
    SEGMENT_HEADER_BYTES,
    LinkEngine,
)

DESCRIPTION = """
巡检相机低速链路联调 API。

**链路模型**

- 链路带宽固定：每模拟毫秒传输 1 字节。
- 对时帧（time-sync）与图像分段共用这条链路。
- 图像每段前有 2 字节段头（bit15 = 末段标志，bit14..0 = 段序号），
  段头计入占线上限 `wire_bytes = 2 + 数据字节`。
- 分段上限 `segment_limit` 计的是整段占线字节，即段头 + 数据，
  因此可用数据容量为 `segment_limit - 2`。
- 上限小于 3（装不下 2 字节段头和 1 字节数据）时，改动被退回。

**调度规则**

1. 正在发送的段不会被截断，按原长度照常发完。
2. 每个帧边界先送排队的对时帧（同类 FIFO），再续发图像。
3. 新上限在下一次切分新段时生效；剩余图像字节按新上限续切。
4. 接收机按实际收到的段头解析段序号与末段标志，拼齐且校验 SHA-256
   一致后才交付整幅图像。
5. 所有时刻都是模拟时钟毫秒，`advance` 一次可推进任意毫秒。

**误码模拟**

- `POST /bit-errors` 指定未来某个模拟毫秒和一位（0 为最低位，0..7），
  到点只翻转收端在该毫秒收到的那一个图像段字节；段头和数据都算。
- 只作用于收端：发端照原规则发完所有段（包括末段标志被翻坏的情况），
  其他帧的占线和到达时刻不变。
- 该毫秒没有图像字节（线路空闲、在发对时帧、或图像已发完）记为
  `missed`，不改动任何字节。
- 误码记录含帧号、段内字节位置（0 起，段头占前 2 个位置）、到达时刻
  和原/坏字节。坏图不交付，`GET /images/{id}` 会给出 `delivery_reason`。

用 `/demo/run` 可一键复现“传输中途插入对时帧并改上限”的联调场景；
`/demo/bit-error` 一键实测段头误码、数据误码、未命中与末段标志误码。
"""

app = FastAPI(
    title="Patrol Camera Low-Speed Link Integration API",
    description=DESCRIPTION,
    version="1.0.0",
    openapi_tags=[
        {"name": "link", "description": "链路状态与时钟推进"},
        {"name": "images", "description": "图像入队、交付查询"},
        {"name": "sync", "description": "对时帧插入"},
        {"name": "config", "description": "图像分段上限"},
        {"name": "receive", "description": "接收机实际收到的字节与时刻"},
        {"name": "bit-error", "description": "收端误码注入与记录"},
        {"name": "demo", "description": "一键端到端联调演示"},
    ],
)

engine = LinkEngine()


def _decode_base64(value: str, field_name: str) -> bytes:
    try:
        data = base64.b64decode(value, validate=True)
    except (binascii.Error, ValueError):
        raise HTTPException(
            status_code=422,
            detail=f"{field_name} 不是合法的 base64 编码。",
        ) from None
    return data


def _state() -> StateView:
    return StateView(**engine.get_state())


def _image_detail(image_id: int) -> ImageDetail:
    detail = engine.get_image(image_id)
    if detail is None:
        raise HTTPException(status_code=404, detail="图像不存在。")
    return ImageDetail(**detail)


def _sync_frame_views() -> list[dict[str, Any]]:
    received = engine.get_received(kind="sync")
    return received["frames"]


@app.get("/", include_in_schema=False, response_class=HTMLResponse)
def index() -> str:
    return (
        "<html><head><meta charset='utf-8'><title>低速链路联调 API</title></head>"
        "<body style='font-family:system-ui;margin:3rem;line-height:1.7'>"
        "<h1>巡检相机低速链路联调 API</h1>"
        "<p>交互式调试与请求模型见 <a href='/docs'>/docs</a>。</p>"
        "<p>一键复现联调场景：在 /docs 中执行 <code>POST /demo/run</code>。</p>"
        "</body></html>"
    )


@app.get("/health", tags=["link"], summary="存活检查")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/state", response_model=StateView, tags=["link"], summary="当前链路状态")
def get_state() -> StateView:
    return _state()


@app.get(
    "/received",
    response_model=ReceivedResponse,
    tags=["receive"],
    summary="实收字节与到达时刻",
)
def get_received(
    kind: Annotated[
        Optional[str],
        Query(description="按帧类型过滤：image 或 sync；缺省为两类全部。"),
    ] = None,
    include_sending: Annotated[
        bool,
        Query(description="是否包含正在发送、尚未收完的帧。"),
    ] = True,
) -> ReceivedResponse:
    if kind is not None and kind not in ("image", "sync"):
        raise HTTPException(status_code=422, detail="kind 只能是 image 或 sync。")
    result = engine.get_received(kind=kind, include_sending=include_sending)
    return ReceivedResponse(**result)


@app.get(
    "/frames/{frame_id}",
    tags=["receive"],
    summary="单个帧的实收明细",
)
def get_frame(frame_id: int) -> dict[str, Any]:
    frame = engine.get_frame(frame_id)
    if frame is None:
        raise HTTPException(status_code=404, detail="帧不存在。")
    return frame


@app.post(
    "/images",
    response_model=ImageSubmitResponse,
    status_code=201,
    tags=["images"],
    summary="提交一幅原图（入队）",
)
def submit_image(request: ImageSubmitRequest) -> ImageSubmitResponse:
    content = _decode_base64(request.content_base64, "content_base64")
    if not content:
        raise HTTPException(status_code=422, detail="图像内容不能为空。")
    if len(content) > MAX_IMAGE_BYTES:
        raise HTTPException(
            status_code=422,
            detail=f"图像最大 {MAX_IMAGE_BYTES} 字节。",
        )
    result = engine.submit_image(name=request.name, content=content)
    return ImageSubmitResponse(**result)


@app.get(
    "/images",
    response_model=list[ImageSummary],
    tags=["images"],
    summary="列出所有图像的传输与交付状态",
)
def list_images() -> list[ImageSummary]:
    return [ImageSummary(**item) for item in engine.get_images()]


@app.get(
    "/images/{image_id}",
    response_model=ImageDetail,
    tags=["images"],
    summary="单幅图像的段明细与交付内容",
)
def get_image(image_id: int) -> ImageDetail:
    return _image_detail(image_id)


@app.post(
    "/sync",
    response_model=SyncSubmitResponse,
    status_code=201,
    tags=["sync"],
    summary="插入对时帧（可在图像传输中途插入）",
)
def submit_sync(request: SyncSubmitRequest) -> SyncSubmitResponse:
    content = _decode_base64(request.content_base64, "content_base64")
    if not content:
        raise HTTPException(status_code=422, detail="对时帧内容不能为空。")
    if len(content) > MAX_SYNC_BYTES:
        raise HTTPException(
            status_code=422,
            detail=f"对时帧最大 {MAX_SYNC_BYTES} 字节。",
        )
    result = engine.submit_sync(content=content, note=request.note)
    return SyncSubmitResponse(**result)


@app.post(
    "/segment-limit",
    response_model=LimitChangeResponse,
    tags=["config"],
    summary="修改图像分段上限（装不下段头+1 字节时退回）",
)
@app.patch(
    "/segment-limit",
    response_model=LimitChangeResponse,
    include_in_schema=False,
)
def change_segment_limit(request: SegmentLimitRequest) -> LimitChangeResponse:
    return LimitChangeResponse(**engine.change_segment_limit(request.limit))


@app.post(
    "/advance",
    response_model=AdvanceResponse,
    tags=["link"],
    summary="推进模拟时钟（每毫秒 1 字节）",
)
def advance(request: AdvanceRequest) -> AdvanceResponse:
    return AdvanceResponse(**engine.advance(request.ms))


@app.post(
    "/bit-errors",
    response_model=BitErrorSubmitResponse,
    status_code=201,
    tags=["bit-error"],
    summary="预约一次收端误码：未来毫秒 + 翻转一位（0 为最低位）",
)
def submit_bit_error(request: BitErrorSubmitRequest) -> BitErrorSubmitResponse:
    try:
        result = engine.submit_bit_error(request.target_ms, request.bit)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    return BitErrorSubmitResponse(**result)


@app.get(
    "/bit-errors",
    response_model=BitErrorListResponse,
    tags=["bit-error"],
    summary="误码记录（帧号 / 段内字节位置 / 到达时刻 / 命中或未命中）",
)
def list_bit_errors() -> BitErrorListResponse:
    return BitErrorListResponse(**engine.get_bit_errors())


@app.get(
    "/bit-errors/{error_id}",
    response_model=BitErrorView,
    tags=["bit-error"],
    summary="单条误码记录",
)
def get_bit_error(error_id: int) -> BitErrorView:
    record = engine.get_bit_error(error_id)
    if record is None:
        raise HTTPException(status_code=404, detail="误码记录不存在。")
    return BitErrorView(**record)


@app.post(
    "/reset",
    response_model=StateView,
    tags=["link"],
    summary="重置链路与接收机",
)
def reset() -> StateView:
    engine.reset()
    return _state()


# ------------------------------------------------------------------- demo
def _demo_image_bytes() -> bytes:
    lines = []
    for i in range(1, 9):
        lines.append(
            f"PATROL-CAM frame=0001 line={i:03d} "
            f"payload={'ABCDEFGHIJ' * (i % 3 + 1)}"
        )
    return ("\n".join(lines) + "\n").encode("utf-8")


@app.post(
    "/demo/run",
    response_model=DemoResult,
    tags=["demo"],
    summary="一键演示：中途插入对时帧 + 改分段上限，接收机仍收齐原图",
)
def run_demo(request: DemoRunRequest) -> DemoResult:
    engine.reset()
    content = (
        _decode_base64(request.image_base64, "image_base64")
        if request.image_base64
        else _demo_image_bytes()
    )
    if not content:
        raise HTTPException(status_code=422, detail="图像内容不能为空。")
    if len(content) > MAX_IMAGE_BYTES:
        raise HTTPException(status_code=422, detail=f"图像最大 {MAX_IMAGE_BYTES} 字节。")
    if not (MIN_SEGMENT_LIMIT <= request.initial_limit <= MAX_SEGMENT_LIMIT):
        raise HTTPException(
            status_code=422,
            detail=f"initial_limit 需在 {MIN_SEGMENT_LIMIT}..{MAX_SEGMENT_LIMIT}。",
        )
    if not (MIN_SEGMENT_LIMIT <= request.changed_limit <= MAX_SEGMENT_LIMIT):
        raise HTTPException(
            status_code=422,
            detail=f"changed_limit 需在 {MIN_SEGMENT_LIMIT}..{MAX_SEGMENT_LIMIT}。",
        )

    steps: list[DemoStep] = []
    submitted = engine.submit_image(name=request.image_name, content=content)
    steps.append(
        DemoStep(
            step=1,
            action="submit_image",
            clock_ms=engine.clock_ms,
            detail=submitted,
        )
    )

    limit_result = engine.change_segment_limit(request.initial_limit)
    if not limit_result["applied"]:
        raise HTTPException(status_code=422, detail=limit_result["message"])
    steps.append(
        DemoStep(
            step=2,
            action="set_initial_segment_limit",
            clock_ms=engine.clock_ms,
            detail=limit_result,
        )
    )

    if request.advance_before_change_ms:
        advanced = engine.advance(request.advance_before_change_ms)
        steps.append(
            DemoStep(
                step=3,
                action="advance_into_mid_transmission",
                clock_ms=engine.clock_ms,
                detail={
                    "advanced_ms": advanced["advanced_ms"],
                    "frames_completed": advanced["frames_completed"],
                    "in_flight_frame": advanced["state"]["in_flight_frame"],
                    "segment_limit": advanced["state"]["segment_limit"],
                },
            )
        )

    sync_note = "mid-image time sync"
    sync_payload = (
        f"TCX-SYNC {request.image_name} clock={engine.clock_ms}ms".encode("utf-8")
    )
    sync_result = engine.submit_sync(content=sync_payload, note=sync_note)
    steps.append(
        DemoStep(
            step=4,
            action="insert_sync_frame",
            clock_ms=engine.clock_ms,
            detail=sync_result,
        )
    )

    limit_after = engine.change_segment_limit(request.changed_limit)
    steps.append(
        DemoStep(
            step=5,
            action="change_segment_limit",
            clock_ms=engine.clock_ms,
            detail=limit_after,
        )
    )

    rejected = engine.change_segment_limit(SEGMENT_HEADER_BYTES)
    steps.append(
        DemoStep(
            step=6,
            action="try_invalid_limit_and_expect_rollback",
            clock_ms=engine.clock_ms,
            detail=rejected,
        )
    )

    predicted_ms = engine.estimate_ms_to_deliver(submitted["image_id"])
    clock_at_prediction = engine.clock_ms
    if predicted_ms > request.max_total_ms:
        raise HTTPException(
            status_code=422,
            detail=f"预计还需 {predicted_ms} ms 才能交付，超过 max_total_ms。",
        )
    advanced = engine.advance(predicted_ms)
    steps.append(
        DemoStep(
            step=7,
            action="advance_until_delivery",
            clock_ms=engine.clock_ms,
            detail={
                "predicted_ms_to_deliver": predicted_ms,
                "advanced_ms": advanced["advanced_ms"],
                "idle_ms": advanced["idle_ms"],
                "delivered_images": [
                    d["image_id"] for d in advanced["images_delivered"]
                ],
            },
        )
    )

    detail = engine.get_image(submitted["image_id"])
    assert detail is not None
    sync_frames = _sync_frame_views()
    received_frames = engine.get_received()["frames"]
    image_frames = [f for f in received_frames if f["kind"] == "image"]
    expected_wire = sum(f["wire_bytes"] for f in received_frames)

    checks = {
        "image_delivered": detail["status"] == "delivered",
        "image_verified_sha256": detail["verified"],
        "original_bytes": detail["original_bytes"],
        "assembled_data_bytes": detail["data_bytes_assembled"],
        "delivered_ms": detail["delivered_ms"],
        "predicted_additional_ms": predicted_ms,
        "predicted_delivery_ms": clock_at_prediction + predicted_ms,
        "delivery_matched_prediction": (
            detail["delivered_ms"] == clock_at_prediction + predicted_ms
        ),
        "sync_frames_sent_during_image_transfer": len(sync_frames),
        "sync_frame_completed_ms": [f["completed_ms"] for f in sync_frames],
        "segment_limit_after_change": engine.segment_limit,
        "segment_limits_seen_by_segments": sorted(
            {
                f["header_bytes"] + f["content_bytes"] for f in image_frames
            }
        ),
        "frames_received": len(received_frames),
        "wire_bytes_received": sum(f["wire_bytes"] for f in received_frames),
        "wire_bytes_expected": expected_wire,
        "invalid_limit_rejected": not rejected["applied"],
        "segment_header_bytes": SEGMENT_HEADER_BYTES,
        "image_data_capacity_after_change": engine.segment_limit - SEGMENT_HEADER_BYTES,
    }

    ok = bool(
        checks["image_delivered"]
        and checks["image_verified_sha256"]
        and checks["assembled_data_bytes"] == checks["original_bytes"]
        and checks["invalid_limit_rejected"]
        and checks["wire_bytes_received"] == checks["wire_bytes_expected"]
        and checks["delivery_matched_prediction"]
        and len(sync_frames) == 1
        and all(f["completed_ms"] is not None for f in sync_frames)
    )
    message = (
        "对时帧已在原图传输中途插入并送达；分段上限改动生效，"
        "装不下段头的改动被退回；接收机按段头拼齐原图并校验通过。"
        if ok
        else "演示未通过，请检查步骤明细。"
    )

    return DemoResult(
        ok=ok,
        message=message,
        steps=steps,
        image=ImageDetail(**detail),
        sync_frames=sync_frames,
        received_summary=checks,
        state=_state(),
    )


# ---------------------------------------------------- demo: receive bit errors
_DEMO_BIT_ERROR_SCENARIOS = ("header", "data", "missed", "last_flag")


def _demo_bit_error_target(scenario: str, content: bytes, limit: int) -> tuple[int, int]:
    """Return (target_ms, bit) for a deterministic scenario.

    With segment_limit bytes per segment (header included) the first
    segment runs ms 0..limit, so its first byte (header byte 0) arrives at
    ms 1 and its second byte (header byte 1) at ms 2.  Data bytes follow.
    """
    capacity = limit - SEGMENT_HEADER_BYTES
    if scenario == "header":
        # Header byte 1 carries the sequence number: bit 3 of byte 1 is
        # sequence bit 3, so the received sequence jumps by 8.
        return 2, 3
    if scenario == "data":
        return 3, 1  # first data byte of segment #0, bit 1
    if scenario == "missed":
        total_wire = _wire_bytes_for(content, limit)
        return total_wire + 5, 0  # well after the last byte, line idle
    if scenario == "last_flag":
        # Final segment header byte 0, bit 7 = header bit 15 = LAST flag.
        last_segment_start = _last_segment_start_ms(content, limit)
        return last_segment_start + 1, 7
    raise ValueError(f"unknown scenario {scenario!r}")


def _wire_bytes_for(content: bytes, limit: int) -> int:
    capacity = limit - SEGMENT_HEADER_BYTES
    segments = (len(content) + capacity - 1) // capacity
    return len(content) + SEGMENT_HEADER_BYTES * segments


def _last_segment_start_ms(content: bytes, limit: int) -> int:
    capacity = limit - SEGMENT_HEADER_BYTES
    segments = (len(content) + capacity - 1) // capacity
    return (segments - 1) * limit


def _run_demo_bit_error_case(
    scenario: str, content: bytes, limit: int
) -> DemoBitErrorCase:
    engine.reset()
    engine.change_segment_limit(limit)
    submitted = engine.submit_image(name=f"bit-error-{scenario}", content=content)
    target_ms, bit = _demo_bit_error_target(scenario, content, limit)
    scheduled = engine.submit_bit_error(target_ms, bit)
    engine.advance(max(target_ms, _wire_bytes_for(content, limit)) + 50)

    error = engine.get_bit_error(scheduled["error_id"])
    assert error is not None
    detail = engine.get_image(submitted["image_id"])
    assert detail is not None
    frames = engine.get_received(kind="image")["frames"]

    total_wire = _wire_bytes_for(content, limit)
    arrival_times_unchanged = all(
        f["started_ms"] is not None
        and f["first_byte_arrival_ms"] == f["started_ms"] + 1
        and f["last_byte_arrival_ms"] == f["started_ms"] + f["wire_bytes"]
        and f["completed_ms"] == f["started_ms"] + f["wire_bytes"]
        for f in frames
    )
    wire_bytes_complete = sum(f["wire_bytes"] for f in frames) == total_wire
    sender_sent_all = sum(f["content_bytes"] for f in frames) == len(content)

    checks: dict[str, Any] = {
        "scenario": scenario,
        "target_ms": target_ms,
        "bit": bit,
        "error_status": error["status"],
        "error_reason": error["reason"],
        "error_frame_id": error["frame_id"],
        "error_region": error["region"],
        "error_byte_index_in_segment": error["byte_index_in_segment"],
        "error_arrival_ms": error["arrival_ms"],
        "segments_wire_bytes": [f["wire_bytes"] for f in frames],
        "segments_completed_ms": [f["completed_ms"] for f in frames],
        "arrivals_unaffected_by_error": arrival_times_unchanged,
        "wire_bytes_received": sum(f["wire_bytes"] for f in frames),
        "wire_bytes_expected": total_wire,
        "sender_sent_every_segment": sender_sent_all and wire_bytes_complete,
        "image_status": detail["status"],
        "image_delivery_reason": detail["delivery_reason"],
        "image_error": detail["error"],
        "delivered_content_base64": detail["content_base64"],
        "original_bytes": detail["original_bytes"],
        "segments_after_error": detail["segments_after_error"],
    }

    if scenario == "header":
        ok = bool(
            error["status"] == "applied"
            and error["region"] == "header"
            and detail["status"] == "error"
            and detail["content_base64"] is None
            and checks["arrivals_unaffected_by_error"]
        )
        message = (
            "段头字节被翻位：收端按实收段头解析出错误段序号，"
            "拼接中断；坏图不交付，发端仍按原规则发完全部段。"
        )
    elif scenario == "data":
        ok = bool(
            error["status"] == "applied"
            and error["region"] == "data"
            and detail["status"] == "error"
            and detail["content_base64"] is None
            and detail["received_sha256"] != detail["original_sha256"]
            and checks["sender_sent_every_segment"]
        )
        message = (
            "数据字节被翻位：整段收齐后拼装校验 SHA-256 不一致，"
            "坏图不交付；其余段到达时刻不变。"
        )
    elif scenario == "missed":
        ok = bool(
            error["status"] == "missed"
            and error["reason"] == "no_image_byte_at_target_ms"
            and error["frame_id"] is None
            and detail["status"] == "delivered"
            and detail["verified"] is True
        )
        message = (
            "该毫秒线路已空闲、没有图像字节：误码记为未命中，"
            "未改动任何字节，原图正常交付。"
        )
    else:  # last_flag
        ok = bool(
            error["status"] == "applied"
            and error["region"] == "header"
            and detail["status"] == "error"
            and detail["content_base64"] is None
            and len(frames) == len(
                range(0, len(content), limit - SEGMENT_HEADER_BYTES)
            )
            and all(f["completed_ms"] is not None for f in frames)
        )
        message = (
            "末段标志被翻坏：收端误以为还有后续段而不交付；"
            "发端不清状态，仍按原规则把余段全部发完，其他帧时刻不变。"
        )

    return DemoBitErrorCase(
        scenario=scenario,
        ok=ok,
        message=message,
        target_ms=target_ms,
        bit=bit,
        error=BitErrorView(**error),
        image=ImageDetail(**detail),
        frames=[FrameView(**f) for f in frames],
        checks=checks,
    )


@app.post(
    "/demo/bit-error",
    response_model=DemoBitErrorResult,
    tags=["demo"],
    summary="一键实测：段头误码 / 数据误码 / 未命中 / 末段标志误码",
)
def run_bit_error_demo(request: DemoBitErrorRequest) -> DemoBitErrorResult:
    bad = [s for s in request.scenarios if s not in _DEMO_BIT_ERROR_SCENARIOS]
    if bad:
        raise HTTPException(
            status_code=422,
            detail=(
                "scenarios 只能取 "
                + "/".join(_DEMO_BIT_ERROR_SCENARIOS)
                + f"；收到 {bad}。"
            ),
        )
    if not request.scenarios:
        raise HTTPException(status_code=422, detail="scenarios 不能为空。")
    if not (MIN_SEGMENT_LIMIT <= request.segment_limit <= MAX_SEGMENT_LIMIT):
        raise HTTPException(
            status_code=422,
            detail=f"segment_limit 需在 {MIN_SEGMENT_LIMIT}..{MAX_SEGMENT_LIMIT}。",
        )
    content = (
        _decode_base64(request.image_base64, "image_base64")
        if request.image_base64
        else _demo_image_bytes()
    )
    if not content:
        raise HTTPException(status_code=422, detail="图像内容不能为空。")
    if len(content) > MAX_IMAGE_BYTES:
        raise HTTPException(status_code=422, detail=f"图像最大 {MAX_IMAGE_BYTES} 字节。")

    cases = [
        _run_demo_bit_error_case(scenario, content, request.segment_limit)
        for scenario in request.scenarios
    ]
    predicted_total = max(
        max(c.target_ms, _wire_bytes_for(content, request.segment_limit))
        for c in cases
    )
    if predicted_total > request.max_total_ms:
        raise HTTPException(
            status_code=422,
            detail=(
                f"演示最长需要推进 {predicted_total} ms，超过 max_total_ms。"
            ),
        )
    ok = all(case.ok for case in cases)
    return DemoBitErrorResult(
        ok=ok,
        message=(
            "误码模拟符合预期：段头误码导致拼段失败、数据误码导致校验失败，"
            "坏图均不交付；未命中不改动字节；发端始终把余段按原规则发完。"
            if ok
            else "有场景未通过，请查看各 case 的 checks。"
        ),
        cases=cases,
    )
