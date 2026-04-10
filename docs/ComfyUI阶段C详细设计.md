# ComfyUI 局域网分布式服务阶段 C 详细设计

## 1. 文档目标

本设计用于指导《ComfyUI分布式开发计划》与《ComfyUI分布式开发总计划》中“阶段 C：调度器与可靠性”的具体编码落地，在阶段 B 的 API 与最小派单闭环基础上，补齐“并发安全派单 + 资源选择 + 故障恢复 + 进度聚合”能力。

阶段 C 目标聚焦以下五项：

- 完成调度器事务派单能力，确保多 Worker 并发下不重复派单。
- 完成 Worker 资源选择能力（在线状态、并发余量、GPU 可用显存、负载）。
- 完成可靠性能力（超时、重试、离线重排、取消语义联动）。
- 完成心跳超时下线与派单过滤、任务回收的一致性联动。
- 完成任务进度上报与查询聚合，支持对外任务状态可观测。

## 2. 范围与非目标

### 2.1 本期范围

- 调度器核心能力：
  - 原子抢占待执行任务（`FOR UPDATE SKIP LOCKED`）。
  - Worker 可执行性过滤（在线、心跳新鲜、并发余量、资源可满足）。
  - 多 Worker 竞争场景下的一致性与幂等保障。
- 可靠性能力：
  - 任务执行超时扫描。
  - Worker 离线任务回收与重排。
  - 重试计数与终态失败策略。
  - `cancelled/cancelling` 语义收敛。
- 任务可观测能力：
  - Worker 进度上报落库与状态聚合查询。
  - 调度/恢复关键日志事件与最小指标埋点。

### 2.2 非目标

- 阶段 D 的 ComfyUI 执行适配与模型缓存命中优化。
- 阶段 E 的完整监控告警体系与运维 Runbook。
- 抢占式调度、跨机房容灾、多租户隔离。

## 3. 技术基线与约束

### 3.1 技术基线

- Python 3.11+
- FastAPI + Uvicorn
- SQLAlchemy 2.x + Alembic
- PostgreSQL 16（生产主路径）

### 3.2 约束原则

- 派单路径必须基于数据库事务完成状态迁移，禁止内存队列先占后写。
- PostgreSQL 生产路径必须使用 `FOR UPDATE SKIP LOCKED` 保证并发安全。
- Worker 是否可派单由“在线状态 + 心跳时效 + 并发余量”共同判定。
- 终态任务不可回退，重试仅在可重试窗口内触发。
- 心跳下线与任务回收必须由统一恢复流程处理，避免双写竞争。
- 所有恢复动作必须记录结构化日志（`event`、`task_id`、`worker_id`、`reason`）。

## 4. 工程目录与模块边界（阶段 C 增量）

建议在阶段 B 代码结构上新增以下模块：

```text
master/
  app/
    services/
      scheduler_service.py
      worker_selector.py
      task_recovery_service.py
      task_timeout_service.py
      task_progress_service.py
    repositories/
      scheduler_repo.py
      task_recovery_repo.py
      worker_snapshot_repo.py
    runtime/
      maintenance_loop.py
```

职责边界：

- `scheduler_service.py`：调度编排入口，完成“可派单校验 -> 原子认领 -> 返回任务”。
- `worker_selector.py`：Worker 资源过滤与排序（硬过滤 + 软排序）。
- `task_recovery_service.py`：离线回收、重排、失败收敛。
- `task_timeout_service.py`：执行超时扫描与处理。
- `task_progress_service.py`：进度写入规则与查询聚合。
- `runtime/maintenance_loop.py`：周期维护任务（下线、超时、回收）调度器。

## 5. 调度器核心流程设计

### 5.1 派单入口语义

阶段 C 维持 Worker 主动 `poll` 模式，`POST /internal/v1/worker/poll` 作为调度入口，流程如下：

1. 先执行心跳超时下线标记（批量）。
2. 读取当前 Worker 快照，校验 `status=online`。
3. 校验并发余量：`current_task_count < max_concurrency`。
4. 触发资源可执行性校验（显存/负载/在线状态）。
5. 在事务内认领一条 `pending` 任务并更新为 `assigned`。
6. 返回已分配任务；无匹配时返回 `task=null`。

### 5.2 原子派单 SQL（生产路径）

```sql
WITH task AS (
  SELECT id
  FROM tasks
  WHERE status = 'pending'
  ORDER BY priority DESC, created_at ASC
  LIMIT 1
  FOR UPDATE SKIP LOCKED
),
assign_task AS (
  UPDATE tasks
  SET status = 'assigned',
      assigned_worker_id = :worker_row_id,
      assigned_at = NOW()
  WHERE id IN (SELECT id FROM task)
  RETURNING id
),
inc_worker AS (
  UPDATE workers
  SET current_task_count = current_task_count + 1
  WHERE id = :worker_row_id
    AND current_task_count < max_concurrency
    AND EXISTS (SELECT 1 FROM assign_task)
  RETURNING id
)
SELECT a.id AS task_id
FROM assign_task a
JOIN inc_worker w ON TRUE;
```

约束：

- 必须在单事务内完成任务认领与 `workers.current_task_count` 增量更新。
- 必须先认领任务，再更新 Worker 计数，避免“计数+1但无任务”的虚增风险。
- 若 `assign_task` 无返回行，视为“无任务可派”。
- 该语句仅对通过可执行性校验的 Worker 执行。
- 若 Worker 并发已满导致 `inc_worker` 更新行数为 0，事务必须回滚并返回空任务。
- 采用“分配即占用”策略：任务从 `pending -> assigned` 即占用并发计数，避免“已分配未确认”导致超配。

### 5.3 并发计数一致性策略

- 计数来源统一为 `workers.current_task_count`，与任务状态迁移绑定更新。
- 在回收任务（`assigned/running/cancelling -> pending/failed/cancelled`）时，需对原 `assigned_worker_id` 原子执行 `current_task_count = GREATEST(current_task_count - 1, 0)`。
- 任何导致任务离开占用态的迁移都必须包含计数扣减，保证“任务占用数 = Worker 计数”长期一致。
- 不采用“仅 running 占用计数”方案，避免引入“分配确认接口 + 未确认队列”带来的复杂一致性成本。

### 5.4 Worker 可执行性判定

硬过滤条件：

- `worker.status == online`
- `now - worker.last_heartbeat <= WORKER_HEARTBEAT_TIMEOUT_SEC`
- `current_task_count < max_concurrency`
- `worker.available_vram_mb >= task_effective_required_vram_mb`（若任务有资源约束）

软排序（同等可执行候选时）：

- 优先可用显存更高。
- 优先 GPU 利用率更低。
- 优先当前活动任务更少。

## 6. 可靠性设计（超时/重试/离线重排/取消）

### 6.1 离线 Worker 标记与联动

- 周期任务每 `RECOVERY_SCAN_INTERVAL_SEC` 执行一次。
- 离线判定默认采用“连续 N 次超时”策略：仅当连续 `HEARTBEAT_TIMEOUT_CONSECUTIVE_N` 次满足 `now - last_heartbeat > WORKER_HEARTBEAT_TIMEOUT_SEC` 时才标记 `offline`。
- 对时延抖动明显的环境，可进一步增大 `WORKER_HEARTBEAT_TIMEOUT_SEC` 作为保守阈值。
- 离线 Worker 上的 `assigned/running/cancelling` 任务进入回收流程。
- 心跳上报接口更新 `last_heartbeat` 时必须将 `consecutive_timeout_count` 置 0；若当前为 `offline`，可自动切回 `online`。
- 维护循环检测到心跳恢复时，需具备“恢复上线 + 计数清零”兜底逻辑，避免 Worker 卡死在离线态。

### 6.2 任务回收策略

回收规则：

- `assigned` 且超过 `ASSIGNED_EXPIRE_SEC`：统一按重试上限判断；可重试则回退 `pending` 并 `retry_count + 1`，否则置 `failed`。
- `running/cancelling` 且 Worker 离线：同样统一按重试上限判断。
- 只要任务离开占用态（回退 `pending` 或进入终态），都需对原 Worker 原子执行 `current_task_count - 1`。

回收动作要求：

- 必须在事务内完成状态迁移与计数更新。
- 每次回收都写审计日志，包含旧状态、新状态、原因。
- 回收逻辑伪代码：

```python
if retry_count < max_retries:
    status = "pending"
    retry_count += 1
    error_code = "WORKER_OFFLINE_REQUEUE"
else:
    status = "failed"
    error_code = "WORKER_OFFLINE_MAX_RETRIES"
```

### 6.3 执行超时策略

阶段 C 增加执行超时字段与策略：

- 建议新增 `tasks.timeout_at`（nullable timestamp）。
- 任务从 `assigned` 进入 `running` 时计算 `timeout_at = now + TASK_EXEC_TIMEOUT_SEC`。
- 该迁移由 Worker 首次 `report(status=running)` 触发，Master 在同事务内更新状态与 `timeout_at`。
- 若任务仍为 `assigned` 且仅有进度字段上报，不启动执行超时计时。
- 周期扫描 `running` 且 `timeout_at < now` 的任务：
  - 仍可重试时回退 `pending` 并 `retry_count + 1`。
  - 否则标记 `failed`，`error_code=TASK_TIMEOUT`。

### 6.4 取消语义收敛

- `pending/assigned` 收到取消请求：直接置 `cancelled`。
- `running` 收到取消请求：置 `cancelling`，等待 Worker 回传终态。
- 若 `cancelling` 超过 `CANCEL_GRACE_SEC` 仍未回传：
  - 建议强制置 `cancelled`，`error_code=CANCEL_TIMEOUT_FORCED`。

### 6.5 重试上限与失败收敛

- 使用 `retry_count` 与 `max_retries` 作为唯一重试判据。
- 任一恢复动作若触发重试，必须统一更新 `retry_count`。
- 达到上限后必须收敛为 `failed`，禁止无限回退 `pending`。

### 6.6 维护循环生命周期管理

- 维护循环需随 FastAPI 生命周期启动与停止（建议挂载在 `lifespan` 启停钩子）。
- 每轮扫描必须独立异常捕获，单次失败仅记录日志并进入下一轮，禁止循环整体退出。
- 同时部署多个 Master 实例时，需增加单活保护（数据库排他锁或分布式锁）以避免重复回收。
- 维护循环执行与 API 事务共享数据库时，需限制单轮批处理规模，防止连接池被长事务占满。

## 7. 任务进度上报与查询聚合

### 7.1 上报入口

- 复用 `POST /internal/v1/worker/task/{task_id}/report`。
- 非终态上报允许 `status=running` + `progress` 增量更新。

### 7.2 进度写入规则

- `progress` 取值区间 `[0, 100]`。
- 同任务进度仅允许单调不降写入（避免乱序回退）。
- 终态任务写入时强制：
  - `completed` -> `progress=100`
  - `failed/cancelled` -> 保留最后有效进度
- 推荐使用条件更新防止乱序回退：

```sql
UPDATE tasks
SET progress = :new_progress,
    last_progress_at = NOW()
WHERE id = :task_id
  AND :new_progress >= progress;
```

- 当受影响行数为 0 时，记录告警日志（乱序上报或终态任务写保护触发）。

### 7.3 查询聚合规则

- `GET /api/v1/task/{task_id}` 返回 `status/progress/outputs/failedReason`。
- 若任务在归档表，查询逻辑保持“主表优先、归档兜底”。

## 8. 数据库增量设计（阶段 C）

### 8.1 字段增量建议

`tasks`：

- `timeout_at`（timestamp, nullable）
- `last_progress_at`（timestamp, nullable）
- `schedule_attempt`（int, default 0，可选，每次调度尝试时 +1，用于分析调度抖动，区别于执行重试 `retry_count`）

`workers`：

- 核心派单输入：`last_heartbeat/status/max_concurrency/current_task_count`。
- `current_task_count` 由“分配即占用 + 回收扣减”策略维护，与任务状态迁移同事务更新。
- `consecutive_timeout_count`（int, default 0，连续心跳超时计数，由维护循环递增、心跳上报清零）

### 8.2 索引建议

- `tasks(status, priority, created_at)`（已有，保留）
- `tasks(status, assigned_at)`（回收扫描主路径，可按 PostgreSQL 评估 `WHERE assigned_worker_id IS NOT NULL` 部分索引）
- `tasks(status, timeout_at)`（超时扫描）
- `workers(status, last_heartbeat)`（下线扫描，可按规模评估 `WHERE status='online'` 部分索引）
- 避免过度索引：以实际查询计划与写入放大结果作为最终落地依据。

### 8.3 迁移约束

- 仅新增迁移，不修改历史迁移文件。
- 新字段默认值需兼容存量数据，避免全表重写锁表。

## 9. 配置项详细设计（阶段 C 新增）

建议新增以下配置项：

- `RECOVERY_SCAN_INTERVAL_SEC`（默认 5，范围 1~60）
- `ASSIGNED_EXPIRE_SEC`（默认 60，范围 10~600）
- `TASK_EXEC_TIMEOUT_SEC`（默认 1800，范围 60~86400）
- `CANCEL_GRACE_SEC`（默认 30，范围 5~300）
- `REQUEUE_BATCH_SIZE`（默认 200，范围 10~2000）
- `HEARTBEAT_TIMEOUT_CONSECUTIVE_N`（默认 2，范围 1~10）

校验规则：

- `TASK_EXEC_TIMEOUT_SEC > ASSIGNED_EXPIRE_SEC`
- `ASSIGNED_EXPIRE_SEC < WORKER_HEARTBEAT_TIMEOUT_SEC`
- `REQUEUE_BATCH_SIZE` 不得超过单次事务可承受行数阈值
- `HEARTBEAT_TIMEOUT_CONSECUTIVE_N >= 1`
- `REQUEUE_BATCH_SIZE` 需按实际数据库负载分环境调优，避免事务膨胀与长事务阻塞。
- `REQUEUE_BATCH_SIZE` 支持运行时动态调优（配置热更新或滚动发布调整）。

## 10. 可编码接口清单（阶段 C）

### 10.1 调度服务接口

建议文件位置：

- `master/app/services/scheduler_service.py`

建议签名：

```python
class SchedulerService:
    def poll_for_worker(self, worker_id: str) -> dict: ...
```

返回结构建议：

```json
{
  "task": null,
  "code": "SUCCESS | NO_TASK | WORKER_INVALID | RESOURCE_INSUFFICIENT"
}
```

### 10.2 恢复服务接口

建议文件位置：

- `master/app/services/task_recovery_service.py`
- `master/app/services/task_timeout_service.py`

建议签名：

```python
class TaskRecoveryService:
    def mark_timeout_workers_offline(self, timeout_sec: int) -> int: ...
    def recover_offline_tasks(self, batch_size: int) -> int: ...
    def recover_stuck_assigned_tasks(self, assigned_expire_sec: int, batch_size: int) -> int: ...

class TaskTimeoutService:
    def fail_or_retry_timeout_tasks(self, now_ts: int, batch_size: int) -> int: ...
```

### 10.3 进度服务接口

建议文件位置：

- `master/app/services/task_progress_service.py`

建议签名：

```python
class TaskProgressService:
    def update_progress(self, task_id: int, progress: int, status: str | None) -> None: ...
    def get_task_view(self, task_id: int) -> dict: ...
```

## 11. 编码任务拆解（阶段 C）

### 11.1 C1 调度原子认领与并发控制

- 固化 PostgreSQL 原子认领 SQL。
- 补齐多 Worker 并发下的一致性测试。

完成定义：

- 并发 `poll` 不出现同一任务双分配。

### 11.2 C2 Worker 资源过滤与排序

- 实现硬过滤（在线、心跳、并发、显存）。
- 实现软排序（可用显存、负载、活跃任务数）。

完成定义：

- 资源不足 Worker 不会拿到任务，资源更优 Worker 优先拿到任务。

### 11.3 C3 离线回收与重排

- 下线扫描、任务回收、`assigned` 超时回收、重试/失败收敛。

完成定义：

- Worker 宕机后任务可按策略回收并重试，达到上限后失败。

### 11.4 C4 超时与取消语义

- 执行超时扫描与处理。
- `cancelling` 超时收敛策略。

完成定义：

- 超时任务可按配置失败或重试，取消任务状态可收敛为终态。

### 11.5 C5 进度聚合与查询

- 进度上报写入与单调校验。
- 对外查询聚合字段完善。

完成定义：

- `GET /api/v1/task/{task_id}` 可稳定返回实时进度与终态结果。

## 12. 测试计划（阶段 C）

- 单元测试：
  - 原子派单 SQL 的并发一致性。
  - Worker 过滤与排序规则。
  - 超时/离线/取消状态迁移分支。
  - 进度单调写入与终态保护。
- 集成测试：
  - 多 Worker 并发 `poll` 无重复派单。
  - 多 Worker 并发 `poll` 下任务计数无虚增、无负数。
  - Worker 下线后 `running` 任务回收重排。
  - Worker 离线后重新心跳可恢复 `online` 并继续接收任务。
  - 超时任务按重试上限收敛到 `failed`。
  - `running -> cancelling -> cancelled` 链路闭环。
- 稳定性测试：
  - 心跳抖动与网络抖动下的误判率。
  - 恢复批处理在高队列长度下的吞吐与锁等待。
  - `REQUEUE_BATCH_SIZE` 在不同数据库负载下的长事务风险与锁竞争曲线。

## 13. 验收清单

- 多 Worker 并发轮询下无重复派单。
- 心跳超时 Worker 能被自动下线并参与派单过滤。
- 离线 Worker 的 `assigned/running` 任务可按策略回收。
- 任务超时后按配置执行失败或重试收敛。
- `retry_count/max_retries` 生效且无无限重试。
- 取消语义完整：`pending/assigned` 直接取消、`running` 可收敛终态。
- 任务进度可上报、可查询、终态不可回退。
- 阶段 C 配置项具备校验与默认值。
- 核心恢复动作具备结构化日志可追踪。

## 14. 风险与缓解

- 心跳抖动导致误下线：设置合理超时阈值并要求连续失败判定。
- 大批量回收导致锁竞争：小批量分段处理并限制单次事务行数。
- 超时阈值配置过小导致误失败：分环境配置并在压测后固化默认值。
- 恢复流程并发执行导致状态竞争：统一通过状态条件更新与幂等写入。
- 进度乱序上报导致回退：强制进度单调校验与终态保护。

## 15. 阶段 C 完成出口条件

满足以下条件即可进入阶段 D：

- 调度器原子派单、资源过滤、并发控制全部通过集成验收。
- 离线回收、超时处理、重试收敛、取消语义全部完成并可复现。
- 对外任务查询具备稳定进度聚合能力。
- 阶段 C 验收清单全部通过。
- 阶段 C 关键配置项、迁移脚本与测试用例完成评审并可执行。
