# 巡检相机低速链路联调 API

巡检相机图像经低速链路回传时的联调服务：可在一幅图像传输到一半时插入对时帧、修改图像分段上限，接收机仍能按段头拼齐并交付原图；也可预约收端误码（指定未来毫秒翻转一位），验证坏图不会被交付。所有时刻与字节都是**确定性模拟**，便于联调复现。

交互式文档：`http://localhost:8000/docs`。

## 启动

```bash
docker compose up --build -d
# 打开 http://localhost:8000/docs：
#   POST /demo/run       一键复现“中途插对时帧 + 改上限”场景
#   POST /demo/bit-error 一键实测段头误码 / 数据误码 / 未命中 / 末段标志误码
docker compose down
```

本地（无 Docker）：

```bash
python3 -m pip install -r requirements.txt
uvicorn app.main:app --host 127.0.0.1 --port 8000
```

测试与自测脚本：

```bash
python3 -m pip install -r requirements-dev.txt
python3 -m pytest                                  # 58 项测试
python3 scripts/self_check.py http://127.0.0.1:8000  # 对运行中的实例做实盘自检（链路 + 误码）
```

## 链路模型

| 规则 | 实现 |
| --- | --- |
| 带宽 | 每模拟毫秒传 1 字节（`BYTES_PER_MS = 1`） |
| 段头 | 每段 2 字节，大端：bit15 = 末段标志，bit14..0 = 零起段序号 |
| 占线上限 | `segment_limit` 计的是**整段**占线字节 = 2 字节段头 + 数据；数据容量 `limit - 2` |
| 下限退回 | `limit < 3`（装不下段头和 1 字节数据）时**不生效**，返回 `applied=false` + `reason`，原值保持不变；`limit > 4096` 同样退回 |
| 正在发的段 | 按开始时的长度照常发完，改上限不截断它 |
| 对时帧 | 无段头；在每个帧边界**优先**发送；同类 FIFO |
| 图像排队 | 图像按入队顺序逐幅发送，同一幅内段号连续；同类 FIFO |
| 改上限生效点 | 下一次**切新段**时；剩余图像字节按新上限续切 |
| 收端交付 | 按实收段头解析段号/末段标志，等整段收齐、序号连续且拼齐后校验 SHA-256，一致才 `delivered`；任一环节不符即 `error`，不交付内容 |
| 误码注入 | `POST /bit-errors` 预约一个**未来**模拟毫秒 + 一位（0 为最低位，0..7）；到点只翻收端在该毫秒收到的那一个图像段字节，段头、数据都算 |
| 误码作用面 | 只改收端收到的字节；发端调度、段长、末段标志和所有帧的占线/到达时刻完全不变 |
| 误码未命中 | 目标毫秒没有图像字节（空闲、在发对时帧、图像已发完或目标早于当前时钟）记为 `missed`，不改任何字节 |

时钟只在 `POST /advance` 推进；未推进时链路停在当前帧边界，入队/改上限/插入对时帧都不消耗时间。

## 端点

| 方法 | 路径 | 用途 |
| --- | --- | --- |
| POST | `/images` | 送入一幅原图（base64 内容，1..32768 字节），入队 |
| POST | `/sync` | 插入对时帧（base64 内容，1..256 字节），可随时插入 |
| POST | `/segment-limit` | 修改分段上限（含段头，最小 3）；不合法则退回 |
| POST | `/advance` | 推进模拟时钟 `ms` 毫秒 |
| POST | `/bit-errors` | 预约收端误码：`target_ms`（未来毫秒）+ `bit`（0 为最低位，0..7） |
| GET | `/bit-errors` | 误码记录列表：命中/未命中、帧号、段内字节位置、到达时刻、原/坏字节 |
| GET | `/bit-errors/{id}` | 单条误码记录 |
| GET | `/state` | 时钟、上限、队列深度、在发帧、计数 |
| GET | `/received` | 每个帧的实收字节数、首/末字节到达时刻、完成时刻；`kind=image|sync` 过滤 |
| GET | `/frames/{id}` | 单帧明细（含段头 hex、对时帧内容） |
| GET | `/images`、`/images/{id}` | 图像状态；单幅含每段明细与已交付内容 |
| POST | `/reset` | 重置链路与接收机 |
| POST | `/demo/run` | 一键演示：中途插对时帧 + 改上限 + 非法上限退回 + 收齐原图 |
| POST | `/demo/bit-error` | 一键实测误码：段头误码、数据误码、未命中、末段标志误码 |

统一约定：`wire_bytes = 2 + content_bytes`（对时帧 `wire_bytes = 内容长度`）；`first_byte_arrival_ms`/`last_byte_arrival_ms`/`completed_ms` 都是模拟毫秒；帧 `started_ms` 是它取得线路的时刻。

误码字段约定：

- `error_id`、`target_ms`、`bit`、`mask_hex`（如 bit3 → `08`）。
- `status`：`pending`（尚未推进到该毫秒）/ `applied`（已翻一位）/ `missed`（该毫秒没有图像字节）。
- `region`：`header` 或 `data`；`byte_index_in_segment` 从 0 起，段头占 0、1 两个位置；`data_byte_index` 仅数据误码给出。
- `frame_id`、`image_id`、`segment_seq`、`arrival_ms`（= `target_ms`，即该字节到达时刻）、`original_byte`/`corrupted_byte`。
- 帧视图另有 `received_header_hex`、`received_segment_seq`、`received_last_segment`、`header_bit_errors`、`data_bit_errors`、`bit_error_ids`；`header_hex`/`segment_seq`/`last_segment` 仍表示**发端意图**，方便对照。
- 图像视图新增 `delivery_reason`（交付/扣留原因）、`failure_ms`、`error_segment_frame_id`、`segments_after_error`（收端已判失败后发端仍发出的段数）、`bit_error_ids`。

## 实现要点

- `app/simulation.py` — `LinkEngine`：单线路状态机。`advance` 以帧为粒度推进，帧内按需切分；图像**惰性切段**（`_start_next_frame` 在段开始那一刻才用当前 `segment_limit` 决定长度），因此改上限只影响剩余字节，不需要回滚已发内容。接收端 `_complete_frame` 从**实际收到的段头和数据**解析，而不是读发送端状态。
- 误码实现：`advance` 的字节投递（`_deliver_bytes`）逐毫秒把发送字节写入收端缓冲 `FrameRecord.rx`，到达时刻先解析到期的误码（`_resolve_bit_errors`）：只有该毫秒确有图像段字节到达才异或对应位，否则记 `missed`。由于逐字节推进，无论 `advance` 一次推完还是碎步推进，误码命中对象、记录内容、交付状态和帧到达时刻都一致。发端 `FrameRecord.header/content` 始终不变，因此余段仍按原规则发完。
- `app/main.py` — FastAPI 路由、base64/长度校验、`/demo/run` 场景编排。
- `app/models.py` — Pydantic 请求/响应模型，直接生成 `/docs` 里的交互表单。
- `scripts/self_check.py` — 只用标准库的实盘自检脚本（链路场景 + 四类误码场景）。

## 实测结果

`pytest`：58 项全部通过（引擎 39 项 + HTTP 契约 19 项）。覆盖：1 字节/毫秒计时、段头计入上限、在发段不截断、升/降上限只影响后续段、下限 2 退回且链路继续、上限 3 边界可用、对时帧优先且 FIFO、跨图像 FIFO、到达时刻与字节账目守恒、大幅/碎步推进等价、随机 300 例模糊测试（任意交错插入/改限/推进后所有图像仍逐字节交付）。

误码相关（本次新增）：数据位翻转后整段仍收齐但 SHA-256 不符 → `error` 且不交付；段头位翻转导致收端段序号跳变 → `segment_header_corrupted`；目标毫秒空闲或在发对时帧 → `missed` 且不改字节；翻坏末段 LAST 标志 0→1（中间段）→ 收端凭长度不符判定失败、发端照常发完余段；翻坏 1→0（末段）→ 收端永远等不到末段、不交付，发端已无余段；两种方向都验证发端全部字节发出；目标毫秒必须晚于当前时钟；同一段可叠加多条误码；单次推进与碎步推进结果逐字段一致。

`scripts/self_check.py`（初始上限 22 → 传输中插 19 字节对时帧 → 上限改 40 → 再试上限 2 被退回）：

```
t=33ms  in-flight segment #2 wire=22 sent=11
sync queued at t=33ms, position=1, wire=19B
limit 22 -> 40 applied=True, effective_from=next_segment_start
limit 2 rejected=True, reason=limit_below_minimum, limit still 40

  frame  1 seq= 0 wire=22 data=20 0..22
  frame  2 seq= 1 wire=22 data=20 22..44
  frame  4 seq= 2 wire=40 data=38 63..103
  ...
  frame 11 seq= 9 wire=34 data=32 343..377  LAST
sync frame 3: 44..63 ms, note=inserted mid-image
image delivered at 377 ms (338B image + 39B headers+sync)
```

解读：改上限时 #2 段已发 11/22 字节，仍按 22 字节发完（22..44）；44 处对时帧插队 19 字节（44..63）；63 起按新上限 40 续切（每段 38 字节数据）；末段 34 字节带末段标志，接收机 377 ms 拼齐 338 字节并通过 SHA-256。链路段 10 项 + 误码段 22 项，共 32 项自检全 PASS。

`/demo/run` 默认参数结果：`ok=true`，图像 490 字节 + 15 帧，实收 555 字节 = 预计 555 字节，交付时刻 555 ms 与预测一致，段长依次为 22（改动前）/34/40（改动后），非法上限退回。

`scripts/self_check.py` 误码段（上限 12，即每段 2 字节段头 + 10 字节数据）实跑结果：

```
[A] header bit error  frame=1 byte#1 arrival=2ms status=applied
    image=error reason=withheld: segment_header_corrupted: expected sequence 0, received 8
    sender still sent frames=[(1, 12), (2, 24)]
[B] data bit error    frame=1 byte#2 (data#0) arrival=3ms
    image=error assembled=20B sha_match=False
[C] missed target     status=missed reason=no_image_byte_at_target_ms image=delivered
[D] last-flag flipped frame=3 arrival=16ms image=error
    frames=[('sync', 0, 3), ('image', 3, 15), ('image', 15, 27)]
[E] slice invariance  one-shot == 2000x1ms: True
```

`/demo/bit-error` 默认四场景：`header` 段头序号位（ms2，byte#1，bit3）、`data` 首个数据字节（ms3，byte#2，bit1）、`missed`（线路空闲毫秒）、`last_flag`（末段段头 byte#0 的 bit7）。四例均 `ok=true`；`missed` 场景原图正常交付，其余三例 `delivery_reason` 以 `withheld:` 开头并给出具体原因。

## 余项与边界

- **单进程内存态**：`LinkEngine` 是进程内单例，`/demo/run` 与 `/reset` 会清空全部状态；多副本/多 worker 不共享。如需持久或多实例，需外置状态与加锁（引擎已用 `RLock`）。
- **无真实网卡/波特率**：按题设“每毫秒 1 字节”的抽象模型；未做串口、时钟漂移与重传。误码是“预约毫秒 + 预约位”的确定性单比特翻转，不是随机噪声模型；一次预约只翻一位，未做多位突发错误。
- **误码目标须晚于当前时钟**：链路时间只前进，早于/等于当前时钟的预约返回 422；未做“补翻已收字节”。
- **未命中判定**：目标毫秒没有图像段字节即 `missed`（空闲、在发对时帧、图像已发完）；不会顺延到下一个字节。
- **坏图内容不交付**：`content_base64` 仅 `delivered` 时给出；误码导致 `error` 时只保留 `received_sha256`、已拼字节数与失败原因供排查。
- **分段上限范围为 3..4096**、图像 ≤ 32768 字节（段号 15 位）、对时帧 ≤ 256 字节；超范围请求返回 422。
- **对时帧无段头**：按题面只有图像分段带 2 字节段头；对时帧整帧占线。
- **未提交 Docker 实跑记录**：本沙箱无 Docker 守护进程（`docker` 命令不存在），Dockerfile/Compose 按标准镜像验证过依赖安装与启动路径（在干净目录用 `requirements.txt` 装依赖后起 uvicorn，`/docs` 与自检均通过），但 `docker compose up` 本身未在此环境执行，需在具备 Docker 的机器上复核。
- 未做鉴权、限流、跨进程通知；`/demo/run` 会重置状态，属演示专用接口。
