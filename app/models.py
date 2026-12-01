"""Pydantic request/response models used by the public API and /docs."""

from __future__ import annotations

from typing import Any, Literal, Optional

from pydantic import BaseModel, Field


# ----------------------------------------------------------------- requests
class ImageSubmitRequest(BaseModel):
    content_base64: str = Field(
        ...,
        description="整幅原图的 base64 编码内容（1..32768 字节）。",
        examples=[
            "UEFUUk9MLUNBTS1GUkFNRS0wMDAxLTAwMDItMDAwMy0wMDA0"
        ],
    )
    name: Optional[str] = Field(
        default=None,
        max_length=64,
        description="可读的图像名，缺省自动生成。",
        examples=["patrol-frame-0001"],
    )


class SyncSubmitRequest(BaseModel):
    content_base64: str = Field(
        ...,
        description="对时帧的 base64 编码内容（1..256 字节），对时帧没有段头。",
        examples=["VENYLVNZTkMtMjAyNi0xMi0wMVQwMDowMDowMFp8dGljaz0xNTAw"],
    )
    note: Optional[str] = Field(
        default=None,
        max_length=128,
        description="附注，仅用于演示与检索。",
        examples=["network-management time sync"],
    )


class SegmentLimitRequest(BaseModel):
    limit: int = Field(
        ...,
        description=(
            "新的图像分段上限（字节，含 2 字节段头）。最小值 3，"
            "最大值 4096；小于 3 时改动被退回。"
        ),
        examples=[40, 2],
    )


class AdvanceRequest(BaseModel):
    ms: int = Field(
        ...,
        ge=1,
        le=1_000_000,
        description="推进的模拟毫秒数，链路每毫秒传输 1 字节。",
        examples=[37],
    )


class BitErrorSubmitRequest(BaseModel):
    target_ms: int = Field(
        ...,
        ge=1,
        le=1_000_000,
        description=(
            "误码发生的未来模拟毫秒（绝对时钟，须晚于当前时钟）。"
            "该毫秒收端必须正好在收图像段字节，否则记为未命中（missed）。"
        ),
        examples=[5, 23],
    )
    bit: int = Field(
        ...,
        ge=0,
        le=7,
        description=(
            "要翻转的位：0 为最低位（bit0），7 为最高位（bit7）。"
            "只翻这一位，段头和数据字节都算。"
        ),
        examples=[7, 3],
    )


class DemoRunRequest(BaseModel):
    image_base64: Optional[str] = Field(
        default=None,
        description=(
            "演示用原图内容；缺省时服务端生成一段多行巡检文本。"
            "注意：演示接口会先重置链路状态。"
        ),
    )
    image_name: str = Field(default="patrol-frame-demo", max_length=64)
    initial_limit: int = Field(default=22, ge=3, le=4096)
    changed_limit: int = Field(default=40, ge=3, le=4096)
    advance_before_change_ms: int = Field(default=33, ge=0, le=100_000)
    max_total_ms: int = Field(default=2000, ge=1, le=10_000_000)


# ---------------------------------------------------------------- responses
class FrameView(BaseModel):
    frame_id: int
    kind: Literal["image", "sync"]
    started_ms: int
    header_bytes: int
    content_bytes: int
    wire_bytes: int
    bytes_received: int
    first_byte_arrival_ms: Optional[int]
    last_byte_arrival_ms: Optional[int]
    completed_ms: Optional[int]
    status: Literal["sending", "received"]
    image_id: Optional[int]
    segment_seq: Optional[int]
    last_segment: Optional[bool]
    header_hex: Optional[str]
    received_header_hex: Optional[str] = None
    received_content_hex: Optional[str] = None
    received_segment_seq: Optional[int] = None
    received_last_segment: Optional[bool] = None
    bit_error_ids: list[int] = Field(default_factory=list)
    header_bit_errors: int = 0
    data_bit_errors: int = 0
    note: Optional[str]
    payload_base64: Optional[str]


class StateCounts(BaseModel):
    images_submitted: int
    images_delivered: int
    images_in_error: int
    sync_frames_submitted: int
    sync_frames_completed: int
    frames_started: int
    frames_completed: int
    bit_errors_pending: int = 0
    bit_errors_applied: int = 0
    bit_errors_missed: int = 0


class StateView(BaseModel):
    clock_ms: int
    bandwidth_bytes_per_ms: int
    segment_limit: int
    segment_header_bytes: int
    segment_data_capacity: int
    minimum_segment_limit: int
    maximum_segment_limit: int
    total_bytes_received: int
    queued_images: int
    queued_sync_frames: int
    in_flight_frame: Optional[FrameView]
    counts: StateCounts


class ImageSummary(BaseModel):
    image_id: int
    name: str
    enqueue_order: int
    status: Literal["queued", "transmitting", "delivered", "error"]
    submitted_ms: int
    original_bytes: int
    original_sha256: str
    segments_started: int
    segments_completed: int
    wire_bytes_received: int
    data_bytes_assembled: int
    delivered_ms: Optional[int]
    verified: bool
    error: Optional[str]
    failure_ms: Optional[int] = None
    error_segment_frame_id: Optional[int] = None
    segments_after_error: int = 0
    queued_position: Optional[int]


class ImageDetail(ImageSummary):
    segments: list[FrameView]
    received_sha256: Optional[str]
    content_base64: Optional[str]
    delivery_reason: Optional[str] = None
    bit_error_ids: list[int] = Field(default_factory=list)


class ImageSubmitResponse(BaseModel):
    image_id: int
    enqueue_order: int
    queued_position: int
    name: str
    original_bytes: int
    sha256: str
    submitted_ms: int
    segment_limit_at_submit: int
    clock_ms: int


class SyncSubmitResponse(BaseModel):
    sync_id: int
    enqueue_order: int
    queued_position: int
    wire_bytes: int
    submitted_ms: int
    clock_ms: int


class LimitChangeResponse(BaseModel):
    applied: bool
    reason: Optional[str]
    message: str
    requested_limit: int
    previous_limit: int
    current_limit: int
    minimum_limit: Optional[int] = None
    maximum_limit: Optional[int] = None
    segment_data_capacity: Optional[int] = None
    effective_from: Optional[str] = None
    in_flight_frame: Optional[FrameView]


class AdvanceResponse(BaseModel):
    requested_ms: int
    clock_before_ms: int
    clock_after_ms: int
    advanced_ms: int
    idle_ms: int
    frames_completed: list[FrameView]
    images_delivered: list[ImageSummary]
    state: StateView


class ReceivedResponse(BaseModel):
    clock_ms: int
    total_bytes_received: int
    bytes_per_ms: int
    frame_count: int
    frames: list[FrameView]


class BitErrorSubmitResponse(BaseModel):
    error_id: int
    target_ms: int
    bit: int
    submitted_ms: int
    clock_ms: int
    status: Literal["pending", "applied", "missed"]
    mask_hex: str


class BitErrorView(BaseModel):
    error_id: int
    target_ms: int
    bit: int
    submitted_ms: int
    status: Literal["pending", "applied", "missed"]
    reason: Optional[str] = None
    frame_id: Optional[int] = None
    image_id: Optional[int] = None
    segment_seq: Optional[int] = None
    region: Optional[Literal["header", "data"]] = None
    byte_index_in_segment: Optional[int] = None
    data_byte_index: Optional[int] = None
    segment_bytes: Optional[int] = None
    arrival_ms: Optional[int] = None
    original_byte: Optional[int] = None
    corrupted_byte: Optional[int] = None
    mask_hex: str


class BitErrorListResponse(BaseModel):
    clock_ms: int
    error_count: int
    errors: list[BitErrorView]


class DemoStep(BaseModel):
    step: int
    action: str
    clock_ms: int
    detail: dict[str, Any]


class DemoResult(BaseModel):
    ok: bool
    message: str
    steps: list[DemoStep]
    image: Optional[ImageDetail]
    sync_frames: list[FrameView]
    received_summary: dict[str, Any]
    state: StateView


class DemoBitErrorRequest(BaseModel):
    image_base64: Optional[str] = Field(
        default=None,
        description=(
            "演示用原图内容；缺省时服务端生成一段多行巡检文本。"
            "演示会为每个场景重置链路状态。"
        ),
    )
    image_name: str = Field(default="patrol-frame-bit-error", max_length=64)
    segment_limit: int = Field(default=22, ge=3, le=4096)
    scenarios: list[str] = Field(
        default_factory=lambda: ["header", "data", "missed", "last_flag"],
        description=(
            "要演示的场景：header（段头字节误码）、data（数据字节误码）、"
            "missed（该毫秒没有图像字节）、last_flag（翻坏段头末段标志）。"
        ),
    )
    max_total_ms: int = Field(default=2000, ge=1, le=10_000_000)


class DemoBitErrorCase(BaseModel):
    scenario: str
    ok: bool
    message: str
    target_ms: int
    bit: int
    error: BitErrorView
    image: ImageDetail
    frames: list[FrameView]
    checks: dict[str, Any]


class DemoBitErrorResult(BaseModel):
    ok: bool
    message: str
    cases: list[DemoBitErrorCase]
