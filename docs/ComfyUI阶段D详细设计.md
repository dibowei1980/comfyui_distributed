# ComfyUI 局域网分布式服务阶段 D 详细设计

## 1. 文档目标

本设计用于指导《ComfyUI分布式开发总设计》与《ComfyUI分布式开发总计划》中“阶段 D：Worker 执行器与模型缓存”的工程落地，重点完成以下能力：

- Worker 通过 HTTP 对接 comfyui_b（ComfyUI WebApp）执行链路。
- Worker 侧 GPU 监测与心跳上报，支撑调度器实时决策。
- Worker 本地模型缓存（L1）与共享源（L2）协同，降低冷启动耗时。
- 执行结果可靠落盘与回传，形成“可重试、可追踪、可回收”的闭环。
- 与阶段 C 的可靠性机制衔接（超时、离线、重试、取消）。

## 2. 范围与非目标

### 2.1 本期范围

- 执行适配器：
  - Worker 调用 comfyui_b WebApp API（提交、轮询、取消、下载输出）。
  - 支持 `webapp_id` 固定复用模式，避免重复创建应用容器。
- 输入输出处理：
  - 输入资源从存储抽象层读取并传递给执行端。
  - 输出文件拉取后写入 `outputs/{task_id}/...` 并向 Master 回传清单。
- 模型缓存管理：
  - `model_key={type}/{name}:{sha256}` 统一标识。
  - 命中校验、下载校验、并发去重、原子落盘、淘汰回收、热点预热。
- 运行时可观测：
  - GPU 指标采集与心跳上报。
  - 执行关键事件结构化日志与最小指标。

### 2.2 非目标

- 阶段 E 的完整告警体系与运维平台化。
- 跨机房缓存复制、对象存储多活一致性。
- 抢占式任务中断与动态 GPU 份额切片。

## 3. 关键设计原则

- 执行链路优先固定 `webapp_id` 复用，避免动态创建 WebApp 带来的额外时延。
- 任务状态以 Master 为唯一真源，Worker 仅上报执行事实与产物元数据。
- `webapp_id` 作为全局业务标识由 Master 统一管理，Worker 仅维护到本地执行实体的映射。
- 模型缓存必须强制 hash 校验，不允许隐式覆盖。
- 所有“下载-校验-落盘”流程必须可中断重试，不产生命名污染。
- 取消与超时语义必须可收敛：尽量温和取消，超窗后由 Master 收敛终态。

## 4. 模块拆分与目录建议

```text
worker/
  app/
    runtime/
      startup.py
      heartbeat_loop.py
      task_poll_loop.py
    executors/
      webapp_executor.py
      webapp_client.py
      output_collector.py
    cache/
      model_cache_manager.py
      model_source_client.py
      cache_index.py
      cache_eviction.py
    gpu/
      nvml_probe.py
    storage/
      storage_adapter.py
```

模块职责：

- `webapp_client.py`：封装 comfyui_b HTTP API，统一超时、重试、错误映射。
- `webapp_executor.py`：执行编排（准备输入 -> 提交 -> 轮询 -> 下载输出 -> 上报）。
- `output_collector.py`：输出文件下载、落盘、清单生成。
- `model_cache_manager.py`：模型依赖解析、命中判定、拉取校验、并发锁。
- `cache_eviction.py`：`LRU + TTL` 淘汰与水位回收。
- `nvml_probe.py`：GPU 指标采样（显存、利用率、温度）。

## 5. 执行链路详细设计

### 5.1 Worker 主循环

1. 启动时完成自检（配置、存储、GPU、comfyui_b 连通）。
2. 定时上报心跳（Worker 状态 + GPU 快照）。
3. 轮询 Master 拉取任务。
4. 若拿到任务：
   - 写入本地执行上下文（request_id/task_id/webapp_id）。
   - 执行前准备（输入资源、模型缓存）。
   - 调用 comfyui_b 执行并持续上报进度。
   - 终态回传结果或错误。

### 5.2 WebApp 执行模式

推荐采用“统一 `webapp_id` + Worker 本地映射”模式：

- Master 下发任务时携带 `webapp_id` 与 `webapp_node_info`。
- Worker 先将全局 `webapp_id` 解析为本地执行标识 `runtime_webapp_id`。
- Worker 使用 `runtime_webapp_id` 调用 comfyui_b 或 ComfyUI 原生 API。

收益：

- 保持 Master 侧 WebApp 语义统一，避免每个 Worker 暴露不同应用标识。
- 避免频繁创建/销毁 Worker 本地执行实体。
- 降低热路径控制面开销。
- 与热度感知调度策略天然对齐（可按 `webapp_id` 维度做亲和分配）。

标识语义约束：

- `webapp_id`：全局业务标识；用于任务路由、热度统计、审计与查询。
- `runtime_webapp_id`：Worker 本地执行标识；仅用于对接 comfyui_b/ComfyUI，不向外部暴露。
- 若 comfyui_b 与全局 `webapp_id` 同名可直接复用；否则必须通过映射层转换。

Worker 绑定处理流程：

- Step 1 本地查绑定：Worker 先查 `webapp_id -> runtime_webapp_id` 本地映射（内存/本地表）。
- Step 2 尝试懒创建/绑定：找不到时，调用本地 comfyui_b侧创建runtime_webapp，成功后写回映射并继续执行。
- Step 3 最终失败收敛：“绑定失败”上报 `failed`，并带明确错误码（如 `WEBAPP_BINDING_NOT_FOUND` / `WEBAPP_BINDING_CREATE_FAILED`）。

### 5.2.1 Master 统一 WebApp 管理接口

为避免“每个 Worker 各自管理应用”的语义分裂，WebApp 生命周期由 Master 统一管理：

- 创建/更新 WebApp：由用户上传 `workflow_json` 到 Master，生成或更新全局 `webapp_id`。
- 查询 WebApp：由 Master 返回 `nodeInfoList` 与可编辑字段元数据。
- 发起任务：统一使用 `POST /api/v1/webapp/{webapp_id}/task`。
- Worker 执行时仅消费 `webapp_id`，并在本地解析为 `runtime_webapp_id`。

当前实现对齐建议：

- 现有 `POST /api/v1/webapp/{webapp_id}/rebuild-mapping` 可作为“更新 WebApp 配置”能力保留。
- 增加显式“创建 WebApp”接口，避免要求调用方先知道 `webapp_id`。

### 5.2.2 热度计算与调度规则

当前实现采用“按 `webapp_id` 统计 Worker 热度，并在派单时优先低热度 Worker”策略：

- 热度记录时机：
  - 仅在任务 `completed` 后记热（失败/取消不加热）。
  - 记录维度为 `(worker_id, webapp_id)`。
- 连续执行计数：
  - 若 `workers.last_webapp_id == 当前 webapp_id`，则 `consecutive_count += 1`。
  - 否则 `consecutive_count = 1`，并更新 `workers.last_webapp_id`。
- 热度增量公式：
  - `heat_score += 1.0 + WEBAPP_HEAT_ALPHA * max(0, consecutive_count - 1)`。
  - 默认 `WEBAPP_HEAT_ALPHA = 0.2`。
- 派单判定规则：
  - 同一 `webapp_id` 下，优先分配给 `heat_score` 更低且有可用并发的 Worker。
  - 热度相同按 `worker_id` 升序打破平局，保证结果稳定。
- 周期衰减规则：
  - 恢复循环周期执行：`heat_score = heat_score * WEBAPP_HEAT_DECAY_FACTOR`。
  - 若衰减后 `< WEBAPP_HEAT_MIN_SCORE`，则直接置 0。
  - 默认 `WEBAPP_HEAT_DECAY_FACTOR = 0.98`，`WEBAPP_HEAT_MIN_SCORE = 0.01`。

### 5.3 执行状态映射

comfyui_b 侧状态统一映射到 Master 状态机：

- `queued/preparing` -> Worker 上报 `running(progress<=10)`。
- `running` -> Worker 按进度增量上报 `running`。
- `success` -> Worker 上报 `completed` 并附 outputs。
- `failed` -> Worker 上报 `failed` + `error_code/error_message`。
- `cancelled` -> Worker 上报 `cancelled`。

### 5.4 取消与超时协同

- Master 下发取消后，Worker 优先调用 comfyui_b cancel API。
- 若执行端在 `CANCEL_GRACE_SEC` 内未收敛，Master 按阶段 C 规则收敛终态。
- Worker 轮询超时、网络超时需区分：
  - 可重试通信错误：短重试后继续；
  - 不可恢复错误：立即失败上报。

超时分类与建议策略：

- `run` 接口超时：
  - 重试 2 次（指数退避）。
  - 仍失败则上报 `failed`，`error_code=WEBAPP_RUN_TIMEOUT`。
- 状态轮询超时：
  - 单次超时不立即失败，继续轮询。
  - 当累计轮询超时超过 `WEBAPP_RUN_TIMEOUT_SEC` 时，上报 `failed`，`error_code=WEBAPP_STATUS_TIMEOUT`。
- 输出下载超时：
  - 每个文件重试 3 次。
  - 仍失败则上报 `failed`，`error_code=OUTPUT_DOWNLOAD_TIMEOUT`。

## 6. 输入输出与存储抽象

### 6.1 输入处理

- `shared_mount`：直接读取 `inputs/{task_id}/...`。
- `master_proxy`：由 Master 提供输入下载接口，Worker 拉取后本地暂存。
- IMAGE 节点传递统一使用规范化文件名，禁止路径穿越。

输入传递模式：

- `path_mount`：
  - 前提是 Worker 与 comfyui_b 共享同一挂载路径。
  - Worker 仅传递规范化文件路径或文件名。
- `restore_file_api`：
  - Worker 调用 comfyui_b `restore-file` 接口上传输入文件。
  - 返回恢复后的文件名，再填充到 `nodeInfoList`。
- `nodeinfo_base64`：
  - Worker 将文件内容写入 `nodeInfoList.fileContent + originalFilename`。
  - 仅用于无法共享挂载且无恢复接口场景。

建议配置项：

- `INPUT_DELIVERY_MODE=path_mount|restore_file_api|nodeinfo_base64`

### 6.2 输出处理

- 执行完成后从 comfyui_b 下载输出文件。
- 文件落盘到 `outputs/{task_id}/...`（原子写：tmp -> rename）。
- 生成输出清单：
  - `filename`
  - `relative_path`
  - `size_bytes`
  - `sha256`（可选但建议）
- 上报 Master，由 Master 统一提供外部下载 URL。

## 7. 模型缓存详细设计

### 7.1 分层模型

- L1：Worker 本地 NVMe 缓存目录（高优先级）。
- L2：共享模型源（NFS 或对象存储）。

### 7.2 元数据与键

- `model_key={type}/{name}:{sha256}`
- 元数据字段：
  - `size_bytes`
  - `sha256`
  - `last_access_at`
  - `pin`
  - `ttl_seconds`

### 7.3 命中与拉取流程

1. 解析任务模型依赖。
2. 检查 L1 是否存在且 hash 匹配。
3. 未命中则对 `model_key` 加并发锁（进程内锁 + DB advisory lock 可选）。
4. 从 L2 下载至临时文件。
5. 完成 hash 校验后原子重命名落盘。
6. 更新缓存索引与访问时间。

### 7.4 淘汰策略

- 触发阈值：`high=85%`，回收到 `low=70%`。
- 算法：`LRU + TTL`，`pin=true` 文件跳过。
- 回收批次按文件大小与冷度排序，避免碎片化频繁抖动。

补充约束：

- `pin=true` 文件不参与淘汰，但必须统计 `pinned_bytes` 并设置上限告警。
- 增加周期冷清理任务：对“长期未访问且非 pinned”模型主动删除。
- L2 作为权威源常驻保留，L1 淘汰不做迁移，仅做本地删除。

### 7.5 失败处理

- hash 不匹配：删除临时文件，标记下载失败并上报。
- 源不可达：指数退避重试；超过上限后任务失败上报。
- 锁竞争超时：快速失败并返回明确错误码，避免线程阻塞堆积。

## 8. GPU 监测与心跳

### 8.1 采样内容

- `gpu_count`
- 每卡：
  - `index`
  - `total_memory_mb`
  - `used_memory_mb`
  - `utilization_percent`
  - `temperature_c`

### 8.2 上报频率与策略

- 默认每 5 秒一次。
- 首次启动与任务执行切换时即时上报一次。
- 上报失败短重试，连续失败写告警日志但不阻塞执行主循环。

## 9. 配置项设计（阶段 D 增量）

- `COMFY_WEBAPP_BASE_URL`
- `COMFY_WEBAPP_API_KEY`
- `WORKER_POLL_INTERVAL_SEC`
- `WORKER_HEARTBEAT_INTERVAL_SEC`
- `CANCEL_GRACE_SEC`（默认 `30` 秒，用于取消后等待执行端收敛的宽限时间；超时后 Master 按阶段 C 规则收敛终态）
- `WEBAPP_RUN_TIMEOUT_SEC`
- `WEBAPP_STATUS_POLL_INTERVAL_SEC`
- `MODEL_CACHE_ROOT`
- `MODEL_CACHE_MAX_BYTES`
- `MODEL_CACHE_HIGH_WATERMARK`
- `MODEL_CACHE_LOW_WATERMARK`
- `MODEL_CACHE_DEFAULT_TTL_SEC`
- `MODEL_DOWNLOAD_MAX_RETRY`

水位计算规则：

- `high_bytes = MODEL_CACHE_MAX_BYTES * MODEL_CACHE_HIGH_WATERMARK`
- `low_bytes = MODEL_CACHE_MAX_BYTES * MODEL_CACHE_LOW_WATERMARK`
- 当 `bytes_used > high_bytes` 触发淘汰，回收到 `<= low_bytes` 停止。

## 10. 错误码与日志规范

### 10.1 关键错误码建议

- `WEBAPP_RUN_FAILED`
- `WEBAPP_STATUS_TIMEOUT`
- `WEBAPP_CANCEL_FAILED`
- `WEBAPP_BINDING_NOT_FOUND`
- `WEBAPP_BINDING_CREATE_FAILED`
- `MODEL_CACHE_MISS_DOWNLOAD_FAILED`
- `MODEL_HASH_MISMATCH`
- `OUTPUT_DOWNLOAD_FAILED`
- `WEBAPP_RUN_TIMEOUT`
- `OUTPUT_DOWNLOAD_TIMEOUT`
- `WORKER_ENV_NOT_READY`

### 10.2 结构化日志字段

- `event`
- `request_id`
- `task_id`
- `worker_id`
- `webapp_id`
- `model_key`
- `error_code`
- `latency_ms`

## 11. 时序设计（核心场景）

### 11.1 正常执行

1. Worker poll 获取任务。
2. Worker 准备模型与输入。
3. Worker 调用 comfyui_b run。
4. Worker 轮询状态并上报进度。
5. Worker 下载输出并上报 completed。
6. Master 更新终态并开放结果查询。

### 11.2 执行失败

1. comfyui_b 返回失败。
2. Worker 上报 failed（携带 error_code/message）。
3. Master 按阶段 C 重试策略决定 requeue 或 failed 收敛。

### 11.3 Worker 离线中断

1. Master 心跳超时标记 Worker offline。
2. 阶段 C 恢复循环回收该 Worker 上任务。
3. 任务回退 pending 或失败收敛。

## 12. 数据模型增量

阶段 D 依赖并补充如下字段/表：

- `tasks.webapp_id`：任务对应 WebApp 标识。
- `tasks.webapp_node_info`：执行参数快照（节点可编辑字段）。
- `workers.last_webapp_id`：记录 Worker 最近执行的 WebApp（供热度逻辑参考）。
- `worker_webapp_heat`：
  - `worker_id`
  - `webapp_id`
  - `heat_score`
  - `consecutive_count`
  - `last_run_at`
  - `updated_at`
- `worker_webapp_binding`（Worker 本地持久化，可选）：
  - `worker_id`
  - `webapp_id`
  - `runtime_webapp_id`
  - `binding_status`
  - `updated_at`

索引建议：

- `tasks(status, priority, created_at)`
- `tasks(webapp_id)`
- `worker_webapp_heat(webapp_id, heat_score, worker_id)`
- `worker_webapp_binding(worker_id, webapp_id)` 唯一索引

## 13. 测试设计

### 13.1 单元测试

- WebApp 客户端错误映射与重试策略。
- 模型缓存命中、下载、hash 校验、并发锁行为。
- 输出收集原子写与异常清理。
- 模型依赖解析策略：
  - 优先读取任务 `required_models`。
  - 缺失时按 `class_type -> 字段名` 映射从 `workflow_json` 兜底解析。

### 13.2 集成测试

- Worker 与 Master API 联调（poll/report 全链路）。
- Worker 与 comfyui_b API 联调（run/status/cancel/download）。
- 离线/超时场景与阶段 C 恢复协同。
- 并发竞争场景：
  - 多任务并发请求同一 `model_key`，验证仅一次真实下载。
  - 下载中断后临时文件可清理，重试后可恢复成功。

### 13.3 压测关注点

- 冷启动 vs 热启动时延对比。
- 缓存命中率提升曲线。
- 多 Worker 并发下成功率、P95、重试率。
- 取消与超时收敛稳定性。

## 14. 验收标准（阶段 D）

- Worker 能稳定执行 WebApp 任务并完成结果回传。
- 固定 `webapp_id` 路径可用，热路径不依赖动态创建 WebApp。
- 模型缓存具备命中、校验、淘汰闭环且无脏文件残留。
- 与阶段 C 恢复机制联动稳定：离线、超时、取消场景可收敛。
- 关键日志和指标可定位执行失败根因。

## 15. 实施里程碑（建议）

### D1：执行适配器落地

- 完成 `webapp_client + webapp_executor`。
- 跑通任务执行、进度上报、结果回传主链路。

### D2：缓存能力落地

- 完成模型依赖解析、命中校验、下载校验、并发去重。
- 实现 `LRU + TTL` 回收与缓存统计上报。

### D3：可靠性与联调收敛

- 完成取消、超时、异常映射策略。
- 完成联调与压测基线，达到阶段 D 验收标准。

## 16. 开发任务拆解清单（可直接执行）

### 16.1 Sprint-D1：执行主链路

- 任务 D1-01：实现 `webapp_client` 基础请求封装（鉴权、超时、重试、错误映射）。
- 任务 D1-02：实现 `webapp_executor` 主流程（run -> poll -> collect -> report）。
- 任务 D1-02A：实现 `webapp_binding_resolver`（`webapp_id -> runtime_webapp_id` 解析与懒加载绑定）。
- 任务 D1-03：实现 `output_collector`（下载、原子落盘、输出清单）。
- 任务 D1-04：对接 Worker `task_poll_loop`，串起任务拉取与执行。
- 任务 D1-05：补齐执行事件日志（开始、进度、成功、失败、取消）。

完成定义：

- 能以固定 `webapp_id` 跑通完整任务执行。
- Worker 可稳定完成全局 `webapp_id` 到本地 `runtime_webapp_id` 的映射并复用。
- 能向 Master 正确回传 `completed/failed/cancelled`。
- 关键错误可映射到统一错误码。

### 16.2 Sprint-D2：缓存主链路

- 任务 D2-01：实现模型依赖解析器（优先 `required_models`，兜底解析 `workflow_json/webapp_node_info`）。
- 任务 D2-02：实现缓存索引与元数据读写（访问时间、大小、hash）。
- 任务 D2-03：实现下载与校验（临时文件 + sha256 校验 + 原子 rename）。
- 任务 D2-04：实现并发去重锁（同 `model_key` 单飞下载）。
- 任务 D2-05：实现回收器（`LRU + TTL`、高低水位回收）。

完成定义：

- 重复任务可稳定命中缓存。
- hash 不一致可阻断执行并上报。
- 缓存目录无半成品/脏文件残留。

### 16.3 Sprint-D3：可靠性与联调

- 任务 D3-01：实现取消链路（Master cancel -> Worker cancel -> 终态上报）。
- 任务 D3-02：实现轮询超时与网络错误分类处理。
- 任务 D3-03：实现 GPU 采样与心跳上报增强。
- 任务 D3-04：打通联调场景（正常、失败、取消、离线回收）。
- 任务 D3-05：完成压测基线脚本与结果采集模板。

完成定义：

- 取消/超时/离线场景可按阶段 C 策略收敛。
- 联调用例全通过，压测数据可复现。

## 17. 接口契约附录（联调用）

### 17.1 Worker -> Master：拉取任务

- Endpoint：`POST /internal/v1/worker/poll`
- Request：

```json
{
  "worker_id": "worker-a"
}
```

- Response（有任务）：

```json
{
  "code": 0,
  "message": "success",
  "data": {
    "code": "OK",
    "task": {
      "task_id": "123",
      "webapp_id": "wa-portrait",
      "webapp_node_info": [
        {
          "nodeId": "39",
          "fieldName": "image",
          "fieldType": "IMAGE",
          "fieldValue": "input.png"
        }
      ],
      "workflow_json": {
        "nodes": []
      }
    }
  }
}
```

- Response（无任务）：

```json
{
  "code": 0,
  "message": "success",
  "data": {
    "code": "NO_TASK",
    "task": null
  }
}
```

### 17.2 Worker -> Master：上报任务状态

- Endpoint：`POST /internal/v1/worker/task/{task_id}/report`
- Request（运行中）：

```json
{
  "worker_id": "worker-a",
  "status": "running",
  "progress": 35
}
```

- Request（完成）：

```json
{
  "worker_id": "worker-a",
  "status": "completed",
  "outputs": [
    {
      "filename": "result.png",
      "path": "outputs/123/result.png"
    }
  ]
}
```

- Request（失败）：

```json
{
  "worker_id": "worker-a",
  "status": "failed",
  "error_code": "WEBAPP_RUN_FAILED",
  "error_message": "remote execution failed"
}
```

### 17.3 Worker -> Master：心跳

- Endpoint：`POST /internal/v1/worker/heartbeat`
- Request：

```json
{
  "worker_id": "worker-a",
  "gpus": [
    {
      "index": 0,
      "total_memory_mb": 24564,
      "used_memory_mb": 8192,
      "utilization_percent": 42,
      "temperature_c": 63
    }
  ]
}
```

### 17.4 Worker -> comfyui_b：执行与查询

- 运行任务：`POST /api/webapp/run`
- 查询状态：`GET /api/webapp/task/{task_id}`
- 取消任务：`POST /api/webapp/task/{task_id}/cancel`
- 下载输出：`GET /api/webapp/task/{task_id}/download/{filename}`
- 恢复输入文件（用于 `restore_file_api` 模式）：`POST /api/webapp/restore-file`

建议运行请求体：

```json
{
  "webappId": "local-wa-001",
  "nodeInfoList": [
    {
      "nodeId": "39",
      "fieldName": "image",
      "fieldType": "IMAGE",
      "fieldValue": "input.png"
    }
  ],
  "apiKey": "optional-api-key",
  "tempFiles": []
}
```

说明：

- `webappId` 为 Worker 侧解析后的本地运行时 WebApp 标识，与 Master 下发的 `webapp_id` 一一映射。
- `apiKey`、`tempFiles` 字段与当前 Worker 调用保持一致。
- `restore-file` 请求体字段与 comfyui_b 保持一致：
  - `fileContent`：Base64 文件内容（必填）
  - `originalFilename`：原始文件名（选填，默认 `"file"`）
- `restore-file` 成功响应与 comfyui_b 保持一致：
  - `code=0`
  - `msg="success"`
  - `data.filename`（恢复后的文件名）
  - `data.originalFilename`（原始文件名）

`restore-file` 请求示例：

```json
{
  "fileContent": "iVBORw0KGgoAAAANSUhEUgAA...",
  "originalFilename": "input.png"
}
```

`restore-file` 响应示例：

```json
{
  "code": 0,
  "msg": "success",
  "data": {
    "filename": "6f5902ac237024bdd0c176cb93063dc4.png",
    "originalFilename": "input.png"
  }
}
```

约束：

- Worker 在 `INPUT_DELIVERY_MODE=restore_file_api` 下，先调用 `restore-file`，再将 `data.filename` 回填到 `nodeInfoList.fieldValue` 后调用 `run`。
- `originalFilename` 建议仅允许文件名，不允许路径分隔符与 `..`。

### 17.5 用户 -> Master：WebApp 管理（统一入口）

- 创建 WebApp：`POST /api/v1/webapp`
- 更新 WebApp 映射：`POST /api/v1/webapp/{webapp_id}/rebuild-mapping`
- 查询 WebApp 元数据：`GET /api/v1/webapp/{webapp_id}`

创建请求示例：

```json
{
  "name": "portrait-v1",
  "workflow_json": {
    "nodes": []
  },
  "created_by": "user-1"
}
```

创建响应示例：

```json
{
  "code": 0,
  "message": "success",
  "data": {
    "webapp_id": "wa-portrait-v1",
    "editable_field_count": 6
  }
}
```

### 17.6 复用 comfyui_b 前后端代码策略

复用目标是“统一业务语义在 Master，执行能力在 Worker/comfyui_b”，避免双写两套 WebApp 真源：

- 后端复用：
  - 复用 comfyui_b 的工作流解析、可编辑字段抽取、参数校验逻辑。
  - 方式优先“提取共享 Python 包（shared/webapp_core）”，由 Master 与 comfyui_b 同时依赖。
  - 若短期无法抽包，先在 Master 保留兼容适配层，接口与字段保持一致。
- 前端复用：
  - 复用 comfyui_b 现有 WebApp 编辑页组件。
  - 页面请求目标改为 Master 的 WebApp 管理接口（创建/更新/查询）。
  - 执行监控页面仍可调用 Master 任务接口，避免直连 Worker。
- 分层边界：
  - Master：WebApp 元数据真源、任务编排、统一鉴权与审计。
  - Worker/comfyui_b：执行引擎与本地运行时绑定，不暴露全局管理语义。

## 18. 迁移与配置落地清单

### 18.1 数据迁移检查项

- `tasks` 表存在字段：
  - `webapp_id`
  - `webapp_node_info`
- `workers` 表存在字段：
  - `last_webapp_id`
- 存在 `worker_webapp_heat` 表与唯一约束：
  - `UNIQUE(worker_id, webapp_id)`
- 索引存在：
  - `tasks(status, priority, created_at)`
  - `tasks(webapp_id)`
  - `worker_webapp_heat(webapp_id, heat_score, worker_id)`

### 18.2 Worker 配置默认值建议

- `WORKER_POLL_INTERVAL_SEC=1`
- `WORKER_HEARTBEAT_INTERVAL_SEC=5`
- `WEBAPP_STATUS_POLL_INTERVAL_SEC=1`
- `WEBAPP_RUN_TIMEOUT_SEC=1800`
- `INPUT_DELIVERY_MODE=path_mount`
- `MODEL_CACHE_MAX_BYTES=214748364800`
- `MODEL_CACHE_HIGH_WATERMARK=0.85`
- `MODEL_CACHE_LOW_WATERMARK=0.70`
- `MODEL_CACHE_DEFAULT_TTL_SEC=604800`
- `MODEL_DOWNLOAD_MAX_RETRY=3`

### 18.3 上线前核对

- 依赖包已安装并锁定版本（含 `python-multipart`、`sqlalchemy`、`alembic`）。
- Worker 与 comfyui_b 网络互通且鉴权可用。
- 缓存目录具备读写权限与容量告警。
- Master/Worker/comfyui_b 日志具备统一 `request_id` 贯通。

## 19. 阶段 D 实现现状与未实现补充（基于当前代码）

### 19.1 已实现能力（已可运行）

- Worker 主链路已打通：注册、心跳、拉取任务、执行、状态上报、输出回传。
- comfyui_b 执行接口已接通：`create`、`run`、`task` 查询、`cancel`、`download`。
- Master 任务状态机闭环已实现：`pending -> assigned -> running -> completed/failed/cancelled`。
- 任务恢复机制已实现：离线 Worker 回收、assigned 超时回收、running 超时回收。
- WebApp 热度记录与低热优先调度已实现，并在恢复循环中执行热度衰减。
- `CANCEL_GRACE_SEC` 配置项已存在于配置模型，默认值 `30` 秒。

### 19.2 未实现能力与补充设计

- 输入传递模式切换未落地：
  - 现状：执行时固定将输入写入 `nodeInfoList.fileContent + originalFilename`。
  - 补充：按 `INPUT_DELIVERY_MODE` 分支执行：
    - `path_mount`：仅回填 `fieldValue=fileName`，不携带 Base64。
    - `restore_file_api`：先调用 `POST /api/webapp/restore-file`（`fileContent`、`originalFilename`），再用返回 `data.filename` 回填 `fieldValue`。
    - `nodeinfo_base64`：保留当前实现作为兜底模式。

- `restore_file_api` 客户端能力未落地：
  - 现状：Worker 的 comfyui_b 客户端无 `restore-file` 调用方法。
  - 补充：新增 `restore_file(file_content_b64, original_filename) -> restored_filename`，失败时区分 `RESTORE_FILE_TIMEOUT` 与 `RESTORE_FILE_FAILED`。

- 取消宽限收敛未落地：
  - 现状：Worker 检测到取消后直接上报 `cancelled`；Master 恢复扫描未使用 `CANCEL_GRACE_SEC`。
  - 补充：任务进入 `cancelling` 后记录 `cancel_requested_at`；超过 `CANCEL_GRACE_SEC` 仍未收到执行端终态时，Master 收敛为 `cancelled` 并释放并发占用。

- 执行超时/重试策略未按配置化落地：
  - 现状：`run`、轮询、下载使用固定 sleep 与默认 HTTP 超时，缺少分项重试与错误码。
  - 补充：
    - `run` 超时重试 2 次（指数退避），最终 `WEBAPP_RUN_TIMEOUT`。
    - 状态轮询累计超时受 `WEBAPP_RUN_TIMEOUT_SEC` 控制，超限 `WEBAPP_STATUS_TIMEOUT`。
    - 输出下载单文件重试 3 次，最终 `OUTPUT_DOWNLOAD_TIMEOUT`。

- Worker GPU 采样上报未落地：
  - 现状：注册时 `gpus=[]`，心跳未携带 GPU 使用率/温度等。
  - 补充：Worker 增加 `pynvml` 采样并在注册与心跳携带 `gpu_index/gpu_name/total_memory_mb/used_memory_mb/utilization_percent/temperature_c`。

- 模型缓存主链路未落地（当前为占位实现）：
  - 现状：`cache_evictor.py`、`preheat_executor.py` 为最小桩实现，未接入任务执行路径。
  - 补充：补齐“命中校验 -> 下载校验 -> 原子落盘 -> 引用保护 -> 水位淘汰 -> 预热执行”闭环，并将缓存状态通过心跳上报到 Master。

- 配置项与代码映射不完整：
  - 现状：文档建议的 `WORKER_POLL_INTERVAL_SEC`、`WEBAPP_STATUS_POLL_INTERVAL_SEC`、`INPUT_DELIVERY_MODE` 尚未进入配置模型并驱动逻辑；`COMFY_WEBAPP_BASE_URL` 在代码侧使用名为 `COMFY_WEBAPP_URL`。
  - 补充：统一配置命名并在 Worker 主循环与执行器中消费对应配置，移除硬编码轮询间隔。

### 19.3 未实现项落地优先级（建议）

- P0：`INPUT_DELIVERY_MODE` 三模式、`restore_file_api` 调用链、取消宽限收敛、配置驱动轮询与超时。
- P1：GPU 采样上报、`run/轮询/下载` 分项重试与错误码细化。
- P2：模型缓存与预热闭环、缓存状态上报与缓存亲和调度增强。

## 20. GPU 状态高实时同步部署与配置说明

### 20.1 同步链路

- Worker 端：
  - 本地维护 GPU 状态缓存（`version/timestamp/signature`）。
  - GPU 变化时主动调用 `POST /internal/v1/worker/gpu-state/push` 推送。
  - 心跳 `POST /internal/v1/worker/heartbeat` 持续携带同一套 `gpu_state_*` 字段。
  - 定时一致性校验：采样值与缓存签名不一致时强制递增版本并立即推送。
- Master 端：
  - 接收推送后进入异步事件队列处理（`_GpuSyncProcessor`）。
  - 先做版本号与时间戳校验，过期消息直接丢弃。
  - 异步线程落库 worker/gpu/cache 状态，不阻塞调度主流程。
  - 关键任务派单前执行二次确认（`confirm_worker_gpu`），按最大状态年龄判定是否可调度。

### 20.2 关键配置项（Master）

- 消息队列与异步处理
  - `GPU_SYNC_EVENT_QUEUE_SIZE`：GPU 状态事件队列容量，默认 `2048`。
  - `GPU_SYNC_WORKER_THREADS`：异步消费线程数，默认 `1`。
- 过期判定与二次确认
  - `GPU_SYNC_STALE_TOLERANCE_SEC`：版本相同/时间回退时的容忍窗口，默认 `120` 秒。
  - `GPU_SYNC_CONFIRM_MAX_AGE_SEC`：关键调度前允许的 GPU 状态最大年龄，默认 `5` 秒。
- 调度可用性门槛
  - `GPU_STATE_STALE_SEC`：调度读取 `worker_gpus.updated_at` 时的最大可接受陈旧时间，默认 `300` 秒。
  - `GPU_NORMAL_SUSTAINED_SEC`：GPU 连续正常时长门槛，默认 `10` 秒。

### 20.3 关键配置项（Worker）

- 主动推送与本地缓存校验
  - `GPU_STATE_MONITOR_INTERVAL_SEC`：GPU 变化检测周期，默认 `1` 秒。
  - `GPU_STATE_PUSH_DEBOUNCE_MS`：变化推送防抖窗口，默认 `200` 毫秒。
  - `GPU_STATE_VERIFY_INTERVAL_SEC`：本地缓存与实际 GPU 一致性校验周期，默认 `10` 秒。
- 心跳
  - `WORKER_HEARTBEAT_INTERVAL_SEC`：Worker 心跳周期，默认 `30` 秒。

### 20.4 参数调优建议

- 网络抖动明显（跨机房/高延迟）：
  - 增大 `GPU_SYNC_EVENT_QUEUE_SIZE`（如 `4096~8192`）。
  - 将 `GPU_SYNC_STALE_TOLERANCE_SEC` 适当上调到 `180~300` 秒。
  - 保持 `GPU_SYNC_CONFIRM_MAX_AGE_SEC` 较小（建议 `3~8` 秒）确保关键任务实时性。
- GPU 状态高频波动（多任务并发抢占）：
  - `GPU_STATE_MONITOR_INTERVAL_SEC` 维持 `1` 秒。
  - `GPU_STATE_PUSH_DEBOUNCE_MS` 调整为 `100~300` 毫秒平衡实时性与推送量。
  - 根据 CPU 负载将 `GPU_SYNC_WORKER_THREADS` 提升到 `2~4`。
- 数据库写入压力增大：
  - 优先提高防抖窗口与确认阈值，不建议无限增加消费线程。
  - 保持异步队列有余量，避免 `dropped_queue_full_total` 长期增长。

### 20.5 缓存失效策略

- Worker 本地缓存失效规则：
  - 检测到采样签名变化即失效并刷新缓存，`version + 1`。
  - 校验周期内发现缓存与实测不一致，强制推送并累计 mismatch 计数。
- Master 侧失效规则：
  - 若收到更低版本或明显旧时间戳消息，判定为 stale 并丢弃。
  - 调度路径中若 GPU 记录超过 `GPU_STATE_STALE_SEC`，视为不可派单。
  - 关键任务二次确认若超过 `GPU_SYNC_CONFIRM_MAX_AGE_SEC`，直接拒绝派单并回队列。

### 20.6 监控指标与告警建议

- 可直接读取：
  - `GET /internal/v1/worker/gpu-sync/metrics`
  - `GET /api/v1/scheduler/overview` 的 `summary.gpu_sync_metrics`
- 关键指标：
  - 延迟：`avg_latency_ms`、`last_latency_ms`
  - 一致性：`inconsistency_total`、`dropped_stale_total`
  - 推送成功率：`push_success_rate`
  - 应用成功率：`apply_success_rate`
  - 队列压力：`queue_depth`、`dropped_queue_full_total`
- 告警阈值建议：
  - `push_success_rate < 0.95` 持续 5 分钟告警。
  - `queue_depth` 持续超过队列容量 70% 告警。
  - `dropped_stale_total`、`inconsistency_total` 短时间突增触发网络/时钟排查。
