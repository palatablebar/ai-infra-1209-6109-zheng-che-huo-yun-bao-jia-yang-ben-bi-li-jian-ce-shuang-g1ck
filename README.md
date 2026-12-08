> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# freight_bid_ab — 整车货运报价推荐正交实验分流与爽约飙升熔断引擎

`freight_bid_ab` 面向干线整车货运撮合平台中的报价推荐算法场景，提供确定性正交实验分流、互斥域流量守恒切分、放空爽约率护栏（含实验前协变量 CUPED 纠偏与 Welford 稳健方差）、Sample Ratio Mismatch（SRM）卡方与稳定后验风险检验，以及基于 SQLite WAL 乐观锁的状态机自动熔断与全链路摘要刷新。

## 核心能力

- **确定性正交哈希分桶 (`lane_traffic_hasher`)**：对司机 ID、干线 OD 与实验层盐值执行 SHA-256 哈希，均匀映射至 `10,000` 个流量桶，并提供跨层正交独立性卡方与 Cramér's V 检验。
- **互斥域槽位守恒分配 (`mutex_slot_alloc`)**：采用最大余额法将任意权重比例精确分配至 `10,000` 个连续不重叠的整数桶区间，杜绝舍入漂移与区间重叠。
- **多层正交实验路由与环路拦截 (`ortho_layer_router`)**：支持多层并行正交分流、前置实验依赖图三色 DFS 环检测（显式返回环路路径），并在熔断触发时强制回切基线报价策略。
- **放空爽约率与报价成交率护栏 (`noshow_guardrail`)**：计算放空爽约率、报价成交率及实验组对比增量；使用实验前历史协变量拟合 CUPED 纠偏系数防止未来信息泄露，采用 Welford 在线算法避免大偏移量方差抵消，并对零曝光/空正样本臂安全兜底。
- **SRM 分流失配检测 (`srm_chi_detector`)**：执行皮尔逊卡方拟合优度检验，结合平移 LogSumExp/Softmax 对极端对数似然比计算数值稳定的后验失配风险概率。
- **WAL 乐观锁熔断状态机与摘要失效广播 (`breaker_state_ctl`)**：基于 SQLite WAL `BEGIN IMMEDIATE` 与版本号 CAS 控制实验层的运行/熔断/恢复状态，每次状态迁移重新计算 `routing_digest` 并向路由器、槽位分配器与审计台账广播缓存失效。
- **路由裁决单与熔断回切台账 (`experiment_journal`)**：记录分流裁决单及爽约/SRM 熔断回切凭证，绑定生效时的 `routing_digest`，支持原子临时文件替换落盘。

## 目录结构

```text
.
├── configs/ab_guardrail_policy.json   # 护栏阈值、SRM 显著性与实验层默认策略
├── docs/
│   ├── DESIGN.md                      # 架构拓扑、数据流与状态机设计
│   └── SPEC.md                        # 数据契约、API 协议与错误码规范
├── sample_data/                       # 实验层配置、货运曝光样本与脏 SRM 指标样本
├── src/freight_bid_ab/
│   ├── core/ab_wal_store.py           # SQLite WAL 持久层、乐观锁、只读回退与原子写盘
│   ├── lane_traffic_hasher/           # SHA-256 盐值分桶与层间正交检验
│   ├── mutex_slot_alloc/              # 最大余额法 10,000 桶互斥槽位分配器
│   ├── ortho_layer_router/            # 多层正交路由、环检测与熔断基线回切
│   ├── noshow_guardrail/              # 爽约率护栏、前测 CUPED 与 Welford 方差
│   ├── srm_chi_detector/              # SRM 卡方检验与稳定 LogSumExp 后验风险
│   ├── breaker_state_ctl/             # 熔断状态机与跨模块 routing_digest 广播
│   ├── experiment_journal/            # 裁决单、回切凭证与审计台账
│   ├── cli.py                         # 命令行入口
│   └── server.py                      # 纯标准库 HTTP 诊断与控制服务
└── tests/                             # 单元测试与端到端集成测试
```

## 快速开始

### 本地运行（仅依赖 Python 3.11 标准库）

```bash
# 运行完整单元测试与端到端测试
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v

# 正常演示：正交分流 -> 护栏/SRM 评估 -> 爽约飙升自动熔断 -> 恢复回放
PYTHONPATH=src python3 -m freight_bid_ab.cli demo

# 降级/异常演示：只读存储回退 + 脏数据/极端 SRM 与依赖环路拦截
PYTHONPATH=src python3 -m freight_bid_ab.cli degraded

# 单条找货请求正交分流
PYTHONPATH=src python3 -m freight_bid_ab.cli route-request --driver DRV-8841 --lane SH-CD --quote 6450

# 启动 HTTP 服务（默认端口 8000）
PYTHONPATH=src python3 -m freight_bid_ab.server --host 0.0.0.0 --port 8000
```

### Docker Compose 启动

```bash
docker compose up --build -d
curl -s http://127.0.0.1:18809/healthz
curl -s http://127.0.0.1:18809/routes
```

## HTTP 接口一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `GET` | `/healthz` | 服务健康状态、当前 `routing_digest` 与存储模式 |
| `GET` | `/routes` | 列出已注册 HTTP 路由与当前实验层版本摘要 |
| `POST` | `/api/ab/route` | 执行干线司机/线路多正交层分流，返回裁决单 |
| `POST` | `/api/ab/guardrail` | 评估爽约率护栏与 SRM 风险，返回是否建议熔断 |
| `POST` | `/api/breaker/trip` | 带乐观锁版本号触发实验层熔断并刷新 `routing_digest` |
| `POST` | `/api/breaker/recover` | 带乐观锁版本号恢复已熔断实验层并广播失效 |
| `GET` | `/api/ab/journal` | 查询近期分流裁决单与熔断回切凭证 |
