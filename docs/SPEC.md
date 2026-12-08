# 数据契约与接口规范（SPEC）

## 1. 核心数据契约

### 1.1 分流请求 (`RouteRequest`)

| 字段 | 类型 | 必填 | 约束说明 |
| --- | --- | --- | --- |
| `request_id` | `str` | 是 | 全局唯一找货报价请求 ID |
| `driver_id` | `str` | 是 | 承运司机唯一标识 |
| `lane_id` | `str` | 是 | 干线 OD 标识（如 `SH-CD`、`GZ-WH`） |
| `quote_amount` | `float` | 是 | 基准推荐报价（元，须 `> 0`） |
| `layer_ids` | `list[str]` | 否 | 指定参与分流的正交层，缺省为全部生效层 |

### 1.2 正交分流裁决单 (`RoutingDecisionTicket`)

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `ticket_id` | `str` | 裁决单流水号 |
| `request_id` | `str` | 对应找货请求 ID |
| `routing_digest` | `str` | 生效路由拓扑与熔断状态的 SHA-256 摘要 |
| `assignments` | `list[LayerAssignment]` | 各正交层命中的桶号、实验 ID、变体与是否基线回切 |
| `fallback_layers` | `list[str]` | 触发熔断自动回切基线的层 ID 列表 |
| `created_at` | `str` | UTC ISO-8601 时间戳 |

### 1.3 爽约护栏与 CUPED 评估请求 (`GuardrailRequest`)

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `layer_id` | `str` | 待评估实验层 |
| `experiment_id` | `str` | 实验组 ID |
| `experiment_start_ts` | `int` | 实验生效 Unix 时间戳（秒），用于严格划分实验前协变量窗口 |
| `pre_history` | `list[PrePeriodRecord]` | 实验前历史配对样本（`recorded_ts < experiment_start_ts`） |
| `control_samples` | `list[ExposureOutcome]` | 对照组曝光/报价成交/放空爽约样本 |
| `treatment_samples` | `list[ExposureOutcome]` | 实验组曝光/报价成交/放空爽约样本 |

### 1.4 熔断/恢复凭证 (`BreakerVoucher`)

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `voucher_id` | `str` | 熔断或恢复凭证 ID |
| `layer_id` | `str` | 目标实验层 ID |
| `action` | `str` | `TRIP` 或 `RECOVER` |
| `from_state` / `to_state` | `str` | 状态迁移前后的状态（`ACTIVE` / `TRIPPED`） |
| `previous_version` / `new_version` | `int` | 乐观锁版本号递增轨迹 |
| `routing_digest` | `str` | 提交后的新路由摘要 |
| `reason` | `str` | 触发原因（爽约飙升 / SRM 严重失配 / 人工介入） |
| `invalidated_modules` | `list[str]` | 已同步完成缓存失效的下游模块列表 |

## 2. HTTP API 协议

所有接口使用 UTF-8 JSON 编码；错误响应统一包含 `error_code` 与 `message` 字段。

### 2.1 `GET /healthz`
返回 `200 OK`：
```json
{
  "status": "ok",
  "routing_digest": "a1b2c3...",
  "degraded_storage": false,
  "storage_path": "/app/data/freight_bid_ab.sqlite3",
  "active_layers": 3
}
```

### 2.2 `GET /routes`
返回已注册路由清单及当前各层状态、版本号与 `routing_digest`。

### 2.3 `POST /api/ab/route`
请求体为 `RouteRequest` JSON；返回 `200 OK` 与 `RoutingDecisionTicket`，并自动写入审计台账。

### 2.4 `POST /api/ab/guardrail`
请求体包含护栏样本与 SRM 观测计数；返回爽约率护栏评估结果、CUPED 纠偏值、SRM 卡方及后验风险评分，以及 `should_trip` 建议。若设置 `auto_trip: true` 且命中熔断条件，则自动调用熔断状态机执行回切。

### 2.5 `POST /api/breaker/trip`
请求体：
```json
{
  "layer_id": "layer_quote_pricing",
  "expected_version": 1,
  "reason": "noshow_rate_spike",
  "trigger_metric": {"noshow_delta": 0.042},
  "actor": "guardrail_monitor"
}
```
版本一致返回 `200 OK` 及 `BreakerVoucher`；版本冲突返回 `409 Conflict`（`ERR_VERSION_CONFLICT`）。

### 2.6 `POST /api/breaker/recover`
请求体：
```json
{
  "layer_id": "layer_quote_pricing",
  "expected_version": 2,
  "reason": "post_fix_verified",
  "actor": "ops_oncall"
}
```
版本一致返回 `200 OK` 及恢复凭证；若层已处于 `ACTIVE` 状态返回 `409 Conflict`（`ERR_INVALID_TRANSITION`）。

### 2.7 `GET /api/ab/journal`
支持查询参数 `?limit=20` 与 `?kind=decision|voucher`，返回绑定 `routing_digest` 的近期裁决单与熔断回切凭证。

## 3. 错误码定义

| 错误码 | HTTP 状态码 | 含义 |
| --- | --- | --- |
| `ERR_INVALID_PAYLOAD` | `400` | 请求 JSON 格式错误或必填参数缺失/越界 |
| `ERR_CYCLIC_DEPENDENCY` | `422` | 实验前置依赖图存在环路，附带显式 `cycle_path` |
| `ERR_BUCKET_CONSERVATION` | `422` | 权重非法（全零或负值）导致无法分配 10,000 桶 |
| `ERR_TEMPORAL_LEAKAGE` | `422` | 协变量样本时间戳晚于实验开始时间，拒绝泄露拟合 |
| `ERR_LAYER_NOT_FOUND` | `404` | 请求的实验层不存在 |
| `ERR_VERSION_CONFLICT` | `409` | SQLite WAL 乐观锁版本号不匹配，拒绝陈旧提交 |
| `ERR_INVALID_TRANSITION` | `409` | 熔断状态机非法迁移（如对运行中层执行恢复） |
| `ERR_NOT_FOUND` | `404` | 未匹配的 HTTP 路径 |
