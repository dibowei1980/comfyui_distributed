# ComfyUI 联调与压测执行清单（命令级）

## 1. 目的

- 把《ComfyUI联调与压测计划》落成可直接执行的联调与压测步骤。
- 输出统一的执行顺序、命令模板、结果归档方式，降低多人联调偏差。

***

## 2. 目录与结果归档约定

建议在仓库根目录创建以下目录用于记录结果：

```powershell
New-Item -ItemType Directory -Force -Path .\artifacts\it | Out-Null
New-Item -ItemType Directory -Force -Path .\artifacts\perf | Out-Null
New-Item -ItemType Directory -Force -Path .\artifacts\perf\raw | Out-Null
New-Item -ItemType Directory -Force -Path .\artifacts\perf\report | Out-Null
```

***

## 3. 环境准备（联调前）

### 3.1 数据库迁移

```powershell
.\comfyui_env\python.exe -m alembic -c .\migrations\alembic.ini upgrade head
```

首次在已有 `comfyui.db` 上执行迁移时，如果出现 `table workers already exists`，先执行：

```powershell
.\comfyui_env\python.exe -m alembic -c .\migrations\alembic.ini stamp head
.\comfyui_env\python.exe -m alembic -c .\migrations\alembic.ini upgrade head
```

### 3.2 代码基础校验

```powershell
.\comfyui_env\python.exe -m pip install -e .
ruff check .
.\comfyui_env\python.exe -m unittest discover -s master/tests -p "test_*.py"
```

### 3.3 关键配置核对（示例）

- Master：
  - `DB_DSN`
  - `RECOVERY_SCAN_INTERVAL_SEC`
  - `REQUEUE_BATCH_SIZE`
  - `SCHEDULER_SCAN_INTERVAL_SEC`（任务侧周期扫描，建议 15，最大 30）
  - `SCHEDULER_STALL_ALERT_SEC`（队列非空且存在可用 worker 的告警阈值，建议 60）
- Worker：
  - `MASTER_URL`
  - `WORKER_ID`
  - `COMFY_WEBAPP_URL`
  - `COMFY_WEBAPP_API_KEY`
  - `MODEL_CACHE_ROOT`
  - `MODEL_CACHE_SOURCE_ROOT`
  - `MODEL_CACHE_MAX_BYTES`
  - `MODEL_CACHE_HIGH_WATERMARK`
  - `MODEL_CACHE_LOW_WATERMARK`
  - `MODEL_CACHE_DEFAULT_TTL_SEC`
  - `DISPATCH_FALLBACK_POLL_INTERVAL_SEC`（worker 兜底拉取派单间隔，建议 5，最大 30）

***

## 4. 联调执行步骤

## 4.1 启动服务（3 个终端）

终端 A（Master）：

```powershell
python -m master.main
```

终端 B（Worker-1）：

```powershell
$env:WORKER_ID="worker-it-1"
python -m worker.main
```

终端 C（Worker-2）：

```powershell
$env:WORKER_ID="worker-it-2"
python -m worker.main
```

## 4.2 提交联调用例任务（PowerShell 示例）

以 `webapp_id=wa-hot` 提交任务：

```powershell
$body = @{
  client_request_id = "it-wa-hot-001"
  priority = 10
  nodeInfoList = @()
} | ConvertTo-Json -Depth 10

Invoke-RestMethod -Method Post `
  -Uri "http://127.0.0.1:8000/api/v1/webapp/wa-hot/task" `
  -ContentType "application/json" `
  -Body $body
```

## 4.3 联调检查 SQL（示例）

验证 `webapp_id` 已入库：

```sql
SELECT id, webapp_id, status, assigned_worker_id, created_at
FROM tasks
ORDER BY id DESC
LIMIT 20;
```

验证热度表：

```sql
SELECT worker_id, webapp_id, heat_score, consecutive_count, last_run_at, updated_at
FROM worker_webapp_heat
ORDER BY updated_at DESC
LIMIT 50;
```

验证模型缓存状态上报：

```sql
SELECT worker_id, model_key, status, ref_count, pin, size_bytes, source, updated_at
FROM worker_model_cache
ORDER BY updated_at DESC
LIMIT 100;
```

验证预热结果落库：

```sql
SELECT id, plan_id, success, detail, reported_at
FROM preheat_reports
ORDER BY reported_at DESC
LIMIT 100;
```

## 4.4 预热监控接口联调（新增）

拉取预热明细（按 `plan_id`）：

```powershell
$workerToken = $env:WORKER_TOKEN
Invoke-RestMethod -Method Get `
  -Uri "http://127.0.0.1:8000/internal/v1/preheat/reports?plan_id=plan-s-1&page=1&page_size=20" `
  -Headers @{ "x-worker-token" = $workerToken }
```

拉取预热明细（按时间窗口）：

```powershell
$start = [System.Uri]::EscapeDataString((Get-Date).AddHours(-1).ToString("o"))
Invoke-RestMethod -Method Get `
  -Uri "http://127.0.0.1:8000/internal/v1/preheat/reports?start_at=$start&page=1&page_size=50" `
  -Headers @{ "x-worker-token" = $workerToken }
```

拉取监控卡片聚合统计（成功率/失败数/最近失败）：

```powershell
Invoke-RestMethod -Method Get `
  -Uri "http://127.0.0.1:8000/internal/v1/preheat/reports/summary?plan_id=plan-s-1" `
  -Headers @{ "x-worker-token" = $workerToken }
```

## 4.5 联调结果记录

- 将接口返回、关键日志片段、SQL 查询结果保存到：
  - `artifacts/it/*.json`
  - `artifacts/it/*.log`
  - `artifacts/it/*.sql.txt`
  - `artifacts/it/preheat_reports_*.json`
  - `artifacts/it/preheat_summary_*.json`

## 4.6 调度健康指标检查（新增）

通过调度总览接口检查新增健康指标：

```powershell
Invoke-RestMethod -Method Get `
  -Uri "http://127.0.0.1:8000/api/v1/scheduler/overview?limit=20"
```

重点字段：

- `summary.scheduler_health_metrics.queue_wait_p99_seconds`
- `summary.scheduler_health_metrics.idle_worker_unassigned_duration_seconds`
- `summary.scheduler_health_metrics.dispatch_failure_rate`
- `summary.scheduler_health_metrics.available_worker_ids`
- `summary.scheduler_health_metrics.pending_task_ids`

异常告警事件：

- 日志事件名：`scheduler_stall_alert`
- 触发条件：`pending_count > 0` 且 `available_worker_count > 0` 持续超过 `SCHEDULER_STALL_ALERT_SEC`
- 告警快照字段：`pending_task_ids`、`available_worker_ids`、`stall_duration_seconds`、`queue_wait_p99_seconds`

***

## 5. 压测执行步骤

## 5.1 场景参数表（建议）

- S1 同 webapp 高频：90% `wa-hot`，10% 其他
- S2 多 webapp 混合：10\~30 个 webapp，均匀/Zipf
- S3 波峰波谷：高峰 5 分钟 + 低谷 10 分钟
- S4 故障注入：随机停 Worker、网络抖动

## 5.2 任务生成器建议

- 推荐使用 Python 压测脚本（HTTP 并发提交）输出 CSV/JSON 指标。
- 压测脚本核心输出字段：
  - `req_id`
  - `submit_ts`
  - `assigned_ts`
  - `running_ts`
  - `completed_ts`
  - `status`
  - `worker_id`
  - `webapp_id`

## 5.3 控制组与实验组执行顺序

1. 控制组：关闭热度感知（按原先派单策略）。
2. 实验组：开启热度感知 + 衰减。
3. 每组每场景至少 3 次，取均值与方差。

## 5.4 每轮压测最小输出

- 原始数据：`artifacts/perf/raw/*.jsonl`
- 汇总报表：`artifacts/perf/report/*.md`
- 对照结论：吞吐、P95、错误率、恢复率四项对比表

***

## 6. PostgreSQL 执行计划采集（重点）

在 PostgreSQL 环境采集派单 SQL 执行计划：

```sql
EXPLAIN (ANALYZE, BUFFERS, VERBOSE)
WITH self_worker AS (
    SELECT id
    FROM workers
    WHERE id = :worker_row_id
      AND status = 'online'
      AND current_task_count < max_concurrency
    FOR UPDATE
),
task AS (
    SELECT t.id
    FROM tasks t
    LEFT JOIN worker_webapp_heat sh
      ON sh.worker_id = :worker_row_id
     AND sh.webapp_id = t.webapp_id
    WHERE t.status = 'pending'
      AND EXISTS (SELECT 1 FROM self_worker)
      AND (
        t.webapp_id IS NULL
        OR NOT EXISTS (
            SELECT 1
            FROM workers ow
            LEFT JOIN worker_webapp_heat oh
              ON oh.worker_id = ow.id
             AND oh.webapp_id = t.webapp_id
            WHERE ow.status = 'online'
              AND ow.current_task_count < ow.max_concurrency
              AND ow.id <> :worker_row_id
              AND (
                COALESCE(oh.heat_score, 0) < COALESCE(sh.heat_score, 0)
                OR (
                    COALESCE(oh.heat_score, 0) = COALESCE(sh.heat_score, 0)
                    AND ow.id < :worker_row_id
                )
              )
        )
      )
    ORDER BY t.priority DESC, t.created_at ASC
    LIMIT 1
    FOR UPDATE SKIP LOCKED
)
SELECT id FROM task;
```

将结果保存到 `artifacts/perf/report/explain_*.txt`。

***

## 7. 验收门槛（执行版）

- 联调：关键链路全通过，异常恢复可收敛。
- 压测：
  - 100 并发任务场景：P99 入队到分配时延 < 10s
  - 队列非空且有可用 worker 的异常场景：60s 内触发 `scheduler_stall_alert`
  - 调度层 QPS 达标（目标 ≥ 5000，PostgreSQL 场景）
  - 错误率 < 1%
  - 故障注入后恢复率 > 99%
  - 实验组相对控制组吞吐/时延有可解释改善

***

## 8. 最终交付清单

- `ComfyUI联调与压测计划.md`
- `ComfyUI联调与压测执行清单.md`
- `artifacts/it/*` 联调证据
- `artifacts/perf/raw/*` 原始压测数据
- `artifacts/perf/report/*` 对照分析报告

