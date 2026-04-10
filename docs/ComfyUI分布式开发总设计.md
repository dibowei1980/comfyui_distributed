## ComfyUI 局域网分布式服务设计方案

### 1. 目标与概述

本方案旨在将 ComfyUI 改造为局域网内可用的分布式服务，实现类似 RunningHub 的任务调度功能。核心目标包括：

- 支持多个 GPU 节点（Worker）加入集群，统一管理和调度。
- 提供任务提交、状态查询、结果获取等 RESTful API，与 RunningHub 兼容。
- 实时监测各节点的 GPU 状态（显存、利用率等），作为调度依据。
- 实现任务池化与调度策略，提升资源利用率。
- 保证系统可扩展、容错，适应局域网环境。

### 2. 整体架构

系统采用经典的 Master-Worker 架构，包含以下核心组件：

- **Master 节点（调度器）**：负责任务接收、队列管理、Worker 状态维护、任务调度和结果存储。对外提供 API 服务。
- **Worker 节点**：运行 ComfyUI 实例，负责执行具体工作流。定期向 Master 上报 GPU 状态，拉取并执行任务，返回结果。
- **共享存储（可选）**：通过统一存储抽象层支持 `shared_mount` 与 `master_proxy` 两种模式，用于存放模型文件、输入图片和输出结果。局域网可挂载共享目录时优先 `shared_mount`，否则退化为 Master 中转。
- **数据库**：持久化存储任务信息、Worker 信息、任务结果元数据。推荐使用 PostgreSQL 或 MySQL。
- **消息队列（可选）**：如果任务量很大，可以使用 Redis 或 RabbitMQ 作为任务缓冲，但 Master 本身可承担队列功能，简化架构。

**架构图描述**：

```
客户端 → Master（API + 调度器）→ 数据库（任务/worker状态）
         ↓
    消息队列（可选）
         ↓
Worker1（ComfyUI + 监测）  Worker2 ... → 共享存储
```

### 3. 组件职责详解

#### 3.1 Master 节点

- **API 服务**：实现 RunningHub 兼容的接口，处理任务提交、查询、取消等请求。
- **任务池管理**：将新任务存入数据库，状态为 pending。支持优先级队列。
- **Worker 注册与心跳**：接收 Worker 注册，维护在线 Worker 列表及其 GPU 状态（显存总量/可用、利用率、温度等）。超时未收到心跳的 Worker 标记为离线。
- **调度器**：定期扫描 pending 任务，根据调度策略分配给合适的 Worker。分配后更新任务状态为 running，并记录 assigned\_worker。
- **结果收集**：接收 Worker 执行完成后的结果（输出文件路径、元数据），更新任务状态为 completed，存储结果信息。
- **容错处理**：如果 Worker 执行失败或超时，将任务重新放回 pending 队列，并可能标记该 Worker 为异常。

#### 3.2 Worker 节点

- **ComfyUI 集成**：每个 Worker 节点旁路运行一个“ComfyUI WebApp（comfyUI_b）”服务（可本地 Docker 部署），Worker 通过 HTTP 调用其 WebApp API 来执行工作流，而不是直接在 Worker 进程内嵌 ComfyUI。
- **Models 缓存管理**：Worker 增加本地模型缓存管理器，将远端模型按需拉取到本地 NVMe 缓存目录，执行前做命中校验，执行后异步更新热度与淘汰状态。
- **状态上报**：定时（如每 5 秒）向 Master 发送心跳包，包含 GPU 指标（通过 `nvidia-smi` 或 `pynvml` 获取）。
- **任务拉取**：Worker 通过长轮询或 WebSocket 从 Master 获取分配给自己的任务。若采用轮询，可每 1-2 秒请求一次。
- **任务执行**：收到任务后，Worker 将 `workflow_json` 动态创建为 WebApp（`POST /api/webapp/create`），再通过 `POST /api/webapp/run` 提交执行，并通过 `GET /api/webapp/task/{task_id}` 轮询状态与进度。
- **输入文件处理**：输入传递采用三种模式：`path_mount`（优先，传文件名/路径）、`restore_file_api`（调用 `POST /api/webapp/restore-file`）、`nodeinfo_base64`（回退，将 Base64 写入 `nodeInfoList.fileContent + originalFilename`）。
- **结果上传**：执行完成后，Worker 通过 `GET /api/webapp/task/{task_id}/download/{filename}` 拉取输出文件并落盘到存储抽象层 `outputs/{task_id}/...`，然后向 Master 回报可下载的输出清单。

#### 3.3 共享存储（NFS 或类似）

所有节点需挂载同一共享存储目录，例如 `/data/comfyui`。该目录下包含：

- `models/`：存放所有模型文件（checkpoints、VAE、LoRA 等），Worker 通过固定路径访问。
- `inputs/`：任务输入图片存放目录，Master 接收用户上传后存入，Worker 执行时读取。
- `outputs/`：任务输出结果存放目录，Worker 将生成图片写入，Master 提供下载。

如果无法部署共享存储，则需 Master 中转文件（输入通过 HTTP 上传，输出通过 HTTP 下载），这会增加 Master 负载和网络延迟，但更通用。

#### 3.4 Worker Models 缓存机制设计

目标：减少 Worker 侧模型加载延迟、降低共享存储抖动、提升任务吞吐和调度稳定性。

缓存分层建议：

- **L1 本地磁盘缓存（Worker 本机）**：目录如 `/var/lib/comfy-model-cache`，优先使用 NVMe。
- **L2 共享模型源**：NFS 或对象存储，作为权威模型源。

模型唯一标识：

- 采用 `model_key = {type}/{name}:{sha256}`，避免同名覆盖。
- 元数据包含 `size_bytes`、`sha256`、`last_access_at`、`pin`、`ttl`。

任务执行前流程：

1. Worker 解析工作流，提取模型依赖清单。
2. 逐个检查本地缓存是否命中且校验通过（文件存在 + sha256 匹配）。
3. 未命中或校验失败时，从 L2 拉取到临时文件并校验 hash，校验通过后原子重命名到缓存目录。
4. 为避免并发重复下载，同一 `model_key` 使用数据库 advisory lock（必要时叠加进程内锁）。
5. 完成后再调用 ComfyUI 执行任务。

淘汰与预热策略：

- 默认 `LRU + TTL` 混合淘汰，目标磁盘水位建议 `high=85%`、`low=70%`。
- 大模型可设 `pin=true` 防止被淘汰（如常用基础 checkpoint）。
- Master 可按任务队列热点下发预热指令，Worker 在空闲时预拉取高频模型。

一致性与安全性：

- 所有模型下载后必须做 `sha256` 校验，不通过立即删除临时文件并上报错误。
- 缓存目录仅允许白名单扩展名和白名单路径，防止路径穿越。
- 模型元数据变更采用版本号或 sha 驱动，禁止隐式覆盖。

监控指标（建议上报）：

- `model_cache_hit_ratio`
- `model_cache_warm_latency_seconds`
- `model_cache_evictions_total`
- `model_cache_bytes_used`
- `model_cache_download_fail_total`

#### 3.5 数据库设计（简化版）

**workers 表**

- id (PK)
- hostname, ip
- status (online/offline)
- gpu\_total\_memory (MB)
- gpu\_used\_memory (MB)
- gpu\_utilization (%)
- last\_heartbeat (timestamp)
- current\_task\_id (FK to tasks, 可为空)

**tasks 表**

- id (PK)
- workflow\_json (text)   # ComfyUI 工作流定义
- input\_files (json)     # 输入文件列表（路径或URL）
- priority (int)
- status (pending/running/completed/failed)
- created\_at
- assigned\_worker\_id (FK)
- started\_at
- completed\_at
- result (json)          # 输出文件列表、元数据
- error\_message

### 4. API 设计（与 RunningHub 对齐）

假设 RunningHub 的 API 大致如下，我们实现兼容版本：

#### 4.1 提交任务

- **Endpoint**: `POST /api/v1/task`
- **Request Body** (multipart/form-data 或 JSON):
  - `workflow`: ComfyUI 工作流 JSON 字符串
  - `inputs`: 输入文件列表（可选，如初始图片）
  - `priority`: 优先级（默认 0）
- **Response**:

```json
{
  "code": 0,
  "message": "success",
  "data": {
    "task_id": "12345"
  }
}
```

#### 4.2 查询任务状态

- **Endpoint**: `GET /api/v1/task/{task_id}`
- **Response**:

```json
{
  "code": 0,
  "data": {
    "task_id": "12345",
    "status": "pending/running/completed/failed",
    "progress": 0.5,          // 可选，执行进度
    "created_at": "2025-01-01T00:00:00Z",
    "completed_at": null,
    "result": {                // 仅当 completed 时存在
      "outputs": [
        {"filename": "output.png", "url": "http://master:8000/output/12345/output.png"}
      ]
    },
    "error": null
  }
}
```

#### 4.3 获取输出文件

- **Endpoint**: `GET /api/v1/task/{task_id}/output/{filename}`
- 直接返回文件内容（流式）。

#### 4.4 取消任务（可选）

- **Endpoint**: `POST /api/v1/task/{task_id}/cancel`
- **Response**: 成功/失败。

#### 4.5 内部 Worker 接口（不对外暴露）

- Worker 注册: `POST /internal/worker/register` (返回 worker\_id)
- Worker 心跳: `POST /internal/worker/heartbeat` (附带 GPU 状态)
- 拉取任务: `GET /internal/worker/task/poll?worker_id=xxx&timeout=30` (长轮询)
- 提交结果: `POST /internal/worker/task/result` (附带 task\_id, 输出文件列表, 状态)

### 5. GPU 状态监测实现

在每个 Worker 上运行一个守护线程/进程，定期采集 GPU 指标，通过心跳上报给 Master。

**采集方式**：

- 使用 `pynvml` 库（Python 绑定 NVIDIA Management Library）获取显存使用、利用率、温度等。
- 若无 GPU，可上报 CPU 状态（但本方案聚焦 GPU）。

**心跳数据结构**：

```json
{
  "worker_id": "xxx",
  "timestamp": "2025-01-01T00:00:00Z",
  "gpu_count": 1,
  "gpus": [
    {
      "index": 0,
      "total_memory_mb": 8192,
      "used_memory_mb": 2048,
      "utilization_percent": 30,
      "temperature_c": 55
    }
  ]
}
```

Master 收到心跳后更新 workers 表，并计算每个 Worker 的可用资源（total - used）。当某个 Worker 长时间未心跳，将其标记为 offline，并重新调度其正在运行的任务（如果任务仍处于 running 状态）。

### 6. 任务调度策略

调度器运行在 Master 中，可以是一个定期执行的线程（如每秒一次），扫描 pending 任务并按策略分配。

**基本策略**：

1. 从 pending 任务中选择优先级最高的（优先级数值越小越优先，或支持队列顺序）。
2. 对于每个任务，按 `用户显式覆盖 > 历史统计 > 静态解析` 顺序确定显存需求。
3. 筛选当前在线且 GPU 可用显存 >= 任务需求的 Worker。
4. 从符合条件的 Worker 中选择负载最轻的（如显存利用率最低、运行任务数最少）。
5. 将任务分配给该 Worker，更新任务状态为 running，并在 worker 记录当前任务 ID。

**进阶策略**：

- 支持任务优先级队列，可使用数据库排序。
- 支持 Worker 标签（如不同型号 GPU），允许任务指定所需 GPU 类型。
- 支持任务排队等待，若无可用的 Worker，任务保持 pending，后续有空闲 Worker 时立即分配。
- 支持模型缓存亲和调度：优先将任务分配给已缓存所需模型的 Worker，降低冷启动耗时。

**避免冲突**：每个 Worker 同时只能运行一个任务（ComfyUI 默认单进程）。若 Worker 支持并行（如启动多个 ComfyUI 实例），需在 worker 状态中记录并发任务数。本方案假设单 Worker 单任务。

### 7. 任务执行流程

1. 用户通过 `POST /api/v1/task` 提交任务，包含工作流 JSON 和输入文件（如有）。
   - Master 将输入文件保存到共享存储（如 `/data/inputs/{task_id}/`）。
   - 创建工作流副本，将输入文件路径替换为实际路径（或保持相对路径由 Worker 解析）。
   - 任务存入数据库，状态 pending。
2. 调度器周期性扫描 pending 任务，根据策略分配给某个 Worker，并记录分配。
3. Worker 通过长轮询从 Master 获取任务（请求 `/internal/worker/task/poll`）。
   - 如果有分配给该 Worker 的任务，Master 返回任务详情（工作流 JSON、输入文件路径等）。
   - Worker 收到后，开始执行。
4. Worker 执行任务：
   - 准备环境：确保模型文件在共享存储中存在（若缺失，需下载或报错）。
   - 通过 comfyui_b WebApp API 执行：`POST /api/webapp/run` 提交，`GET /api/webapp/task/{task_id}` 轮询状态与进度。
   - 若收到取消指令，先调用 `POST /api/webapp/task/{task_id}/cancel`，在 `CANCEL_GRACE_SEC` 宽限内等待执行端收敛，超时后由 Master 按取消收敛规则落终态。
   - 执行完成后，Worker 拉取输出并落盘到共享存储（如 `/data/outputs/{task_id}/`）。
   - Worker 收集输出文件列表，通过 `POST /internal/worker/task/result` 通知 Master，附带输出路径。
5. Master 收到结果后：
   - 更新任务状态为 completed，记录输出文件路径。
   - 生成可公开访问的 URL（如 `/api/v1/task/{task_id}/output/{filename}`）。
   - 将 Worker 标记为空闲。
6. 用户通过查询接口获取任务状态和结果。

### 8. 容错与可靠性

- **Worker 崩溃或网络中断**：Master 通过心跳超时（如 30 秒）检测到 Worker 离线，将其状态置为 offline。对于该 Worker 正在运行的任务，将其重新放回 pending 队列，并增加重试计数。若重试次数过多，任务标记为 failed。
- **任务执行超时**：可为每个任务设置超时时间（如 30 分钟），超时后 Master 主动标记为 failed，并释放 Worker。
- **Master 单点故障**：可通过主备模式（如使用 Keepalived）或部署多个 Master 实例共享数据库实现高可用。简单局域网环境可接受单点，定期备份数据库。
- **共享存储故障**：建议使用可靠存储如 NFS 挂载，或使用分布式文件系统（如 GlusterFS）。

### 9. 性能与扩展性

- **Master 性能**：Master 主要处理 API 请求和调度，数据库是瓶颈。可引入 Redis 缓存 Worker 状态和任务队列，减少数据库压力。
- **Worker 水平扩展**：增加 Worker 只需安装 ComfyUI 并配置 Master 地址，自动注册加入集群。
- **任务队列长度**：数据库可轻松支持数万条任务，已完成任务按保留期迁移到 `tasks_archive`。

### 10. 与 RunningHub 接口的一致性

确保 API 的路径、请求/响应格式与 RunningHub 官方文档一致。如有差异，可提供适配层。常用 RunningHub 接口包括：

- 提交任务（含文件上传）
- 查询任务列表
- 查询任务详情
- 获取输出文件
- 取消任务
- 查询 GPU 节点状态（可选）

实现时需特别注意文件上传和下载的 MIME 类型处理。

### 11. 实现步骤建议

1. **环境搭建**：部署共享存储（NFS），确保所有节点可访问。
2. **ComfyUI 改造**：为 ComfyUI 添加 HTTP API 支持（默认已有），并封装启动脚本，便于 Worker 管理。
3. **Worker 开发**：
   - 编写 GPU 监测模块（使用 pynvml）。
   - 实现心跳、任务拉取、执行、结果上报逻辑。
   - 集成 ComfyUI 调用。
4. **Master 开发**：
   - 搭建 Web 框架（Flask/FastAPI）实现 API 接口。
   - 设计数据库模型（SQLAlchemy）。
   - 实现调度器线程。
   - 实现文件上传/下载服务。
5. **测试与优化**：模拟多任务并发，调整调度策略，确保稳定性。

### 12. 总结

本方案通过 Master-Worker 架构将 ComfyUI 转化为分布式服务，实现了任务池化、GPU 状态监测和调度，并提供与 RunningHub 兼容的 API。系统利用共享存储避免大文件传输，采用心跳和长轮询保持轻量通信，具备基本的容错能力。可根据实际需求进一步扩展（如支持多 GPU Worker、任务优先级抢占等）。

### 13. 分阶段实施清单（P0/P1）

#### 13.1 P0（首版上线必须具备）

1. 统一对外 API 路径，全部采用 `/api/v1` 前缀。
2. 建立任务状态机：`pending -> assigned -> running -> completed/failed/cancelled`。
3. 增加任务可靠性字段：`retry_count`、`max_retries`、`timeout_at`、`error_code`。
4. 调度器采用数据库事务和行级锁，避免重复派单。
5. 内部接口加鉴权（节点 token 或 mTLS），防止伪造 Worker 注册和结果上报。
6. Docker 化部署 Master、Worker、PostgreSQL，具备基础健康检查。

#### 13.2 P1（稳定性与运维增强）

1. 支持多 GPU 资源建模与调度。
2. 增加任务幂等提交能力（`client_request_id`）。
3. 增加任务列表查询与分页过滤，完善 RunningHub 常用接口。
4. 增加可观测性：结构化日志、Prometheus 指标、告警规则。
5. 增加滚动升级与回滚流程，支持 Worker 优雅下线（drain）。

### 14. API 契约补充（RunningHub 兼容增强）

#### 14.1 统一接口基线

- 提交任务：`POST /api/v1/task`
- 查询任务：`GET /api/v1/task/{task_id}`
- 取消任务：`POST /api/v1/task/{task_id}/cancel`
- 获取输出：`GET /api/v1/task/{task_id}/output/{filename}`
- 任务列表：`GET /api/v1/tasks?page=1&page_size=20&status=running`

#### 14.1.1 与 RunningHub AI 应用脚本流程对齐项

按 RunningHub AI 应用接入示例，客户端典型流程为：获取可修改节点信息（nodeInfoList）→ 上传资源 → 发起任务 → 轮询状态 → 获取结果链接。为保持兼容，建议补齐以下对外接口：

- 获取 AI 应用信息（含 `nodeInfoList`）：
  - `GET /api/v1/webapp/{webapp_id}`
  - 返回结构包含可编辑节点的 `nodeId`、`fieldName`、`fieldType`、`fieldValue`、`fieldData`。
- 上传资源（图片/文件）：
  - `POST /api/v1/resource/upload`
  - 采用 `multipart/form-data`，返回 `fileName` 与 `fileType`，用于后续填充 IMAGE 类型节点。
- 基于 WebApp + nodeInfoList 发起任务：
  - `POST /api/v1/webapp/{webapp_id}/task`
  - 请求体支持 `nodeInfoList` 覆盖默认节点值，返回 `taskId` 与 `promptTips`。
- 查询任务执行状态与结果：
  - `GET /api/v1/task/{task_id}`
  - 响应应覆盖排队中、运行中、成功、失败（含 `failedReason`）等语义。
- 查询任务输出结果（聚合）：
  - `GET /api/v1/task/{task_id}/outputs`
  - 返回输出文件 URL 列表；与单文件下载接口并存。

为降低迁移成本，建议保留“通用工作流提交接口（`POST /api/v1/task`）”与“WebApp 语义接口”双轨模式，通过适配层映射到统一任务引擎。

#### 14.1.2 可编辑节点与 ComfyUI 节点映射设计

该项需要明确设计，且属于 RunningHub 兼容落地的关键路径。建议增加“映射层（Node Mapping Adapter）”，将 `nodeInfoList` 的可编辑字段稳定映射到 ComfyUI 工作流 JSON。

映射目标：

- 将外部字段：`nodeId`、`fieldName`、`fieldType`、`fieldValue`、`fieldData`
- 映射到 ComfyUI 内部：`workflow.nodes[].id`、`inputs` 字段路径、节点类型约束

建议映射规则：

1. 主键定位：优先 `nodeId + fieldName` 精确定位到 ComfyUI 节点输入字段。
2. 类型转换：
   - `IMAGE`：`fieldValue` 使用上传接口返回的 `fileName`，转换为 ComfyUI 可读路径或引用键。
   - `STRING`：直接写入目标输入字段。
   - `LIST`：校验值在 `fieldData` 枚举内，再写入目标输入字段。
3. 路径替换：输入文件路径统一经路径归一化，避免不同 Worker 路径不一致。
4. 变更约束：映射规则以 `nodeId + fieldName` 为主键，`node_id` 若变化则旧映射自动失效并触发重建。
5. 严格校验：映射失败、类型不匹配、枚举越界时直接拒绝提交并返回节点级错误。

建议响应中的节点错误结构：

```json
{
  "node_errors": {
    "39:image": {
      "error_code": "NODE_FIELD_NOT_FOUND",
      "message": "field image not found in node 39"
    }
  }
}
```

建议在任务提交流程中新增步骤：

1. 拉取 `webapp_id` 对应的基础 workflow 模板。
2. 依据映射规则将 `nodeInfoList` 应用到模板副本。
3. 执行提交前校验（必填、类型、枚举、文件存在性、模型可用性）。
4. 校验通过后生成最终 workflow\_json 并入库。

建议新增 WebApp 工作流与可编辑字段配置表（用于可维护性）：

- `webapp_workflows`
  - id (PK)
  - webapp\_id
  - workflow\_json (jsonb)
  - created\_by
  - created\_at
  - updated\_at
- `webapp_editable_fields`
  - id (PK)
  - webapp\_id
  - nodeId
  - nodeName
  - fieldName
  - fieldType
  - fieldValue
  - description
  - created\_at
  - updated\_at

索引建议：

- webapp\_workflows(webapp\_id) 唯一索引（每个 webapp 仅保留最新 workflow）
- webapp\_editable\_fields(webapp\_id, nodeId, fieldName) 唯一索引

#### 14.2 幂等提交

- 请求体新增 `client_request_id` 字段（客户端全局唯一）。
- 当同一 `client_request_id` 重复提交时，服务端返回首次创建的 `task_id`，避免重复生成任务。

#### 14.3 统一错误响应

```json
{
  "code": 40001,
  "message": "invalid workflow",
  "request_id": "req-20260311-xxxx",
  "data": null
}
```

建议错误码分层：

- 4xxxx：请求参数与权限错误
- 5xxxx：系统与依赖错误
- 6xxxx：调度与资源错误（如无可用 GPU）

#### 14.4 状态与字段兼容建议

- 任务状态建议统一映射：`QUEUED -> pending`、`RUNNING -> running`、`SUCCESS -> completed`、`FAILED -> failed`。
- 失败响应建议同时返回 `error_code`、`message`、`failedReason`，兼容脚本侧判定逻辑。
- `promptTips` 建议原样透传并结构化存储，尤其是 `node_errors` 字段，便于定位节点配置错误。
- 不再实现已停止维护的旧查询接口，统一使用任务详情接口承载状态与结果查询。

### 15. 数据库迁移草案（面向多 GPU 与可靠性）

#### 15.1 workers 表（建议）

- id (PK)
- hostname
- ip
- status (online/offline/draining)
- auth\_token\_hash
- heartbeat\_timeout\_sec
- last\_heartbeat
- current\_task\_count
- max\_concurrency
- created\_at
- updated\_at

#### 15.2 worker\_gpus 表（新增）

- id (PK)
- worker\_id (FK -> workers.id)
- gpu\_index
- gpu\_name
- total\_memory\_mb
- used\_memory\_mb
- utilization\_percent
- temperature\_c
- power\_w
- updated\_at

#### 15.3 tasks 表（增强）

- id (PK)
- client\_request\_id (unique, nullable)
- workflow\_json (text)
- input\_files (json)
- priority (int, default 0)
- required\_vram\_mb (int, nullable)
- estimated\_vram\_mb (int, nullable)
- vram\_estimate\_source (varchar, nullable)
- required\_models (jsonb, nullable)
- workflow\_signature (varchar, nullable)
- resource\_spec\_version (int, default 1)
- required\_gpu\_label (varchar, nullable)
- status (pending/assigned/running/completed/failed/cancelled)
- retry\_count (int, default 0)
- max\_retries (int, default 2)
- assigned\_worker\_id (FK)
- timeout\_at
- progress (numeric(5,2), default 0)
- result (json)
- error\_code
- error\_message
- created\_at
- assigned\_at
- started\_at
- completed\_at

#### 15.4 tasks\_archive 表（新增）

- 同 `tasks` 关键字段结构，支持按 `completed_at` 分段归档与查询

#### 15.5 索引建议

- tasks(status, priority, created\_at)
- tasks(assigned\_worker\_id, status)
- tasks(client\_request\_id)
- worker\_gpus(worker\_id, gpu\_index)
- workers(status, last\_heartbeat)

#### 15.6 worker\_model\_cache 表（新增，支持缓存亲和调度）

- id (PK)
- worker\_id (FK -> workers.id)
- model\_key
- model\_type
- model\_name
- model\_version
- sha256
- size\_bytes
- cache\_path
- hit\_count
- last\_access\_at
- pinned (bool, default false)
- ttl\_expire\_at
- status (ready/downloading/in\_use/invalid)
- ref\_count
- pin\_source
- created\_at
- updated\_at

索引建议：

- worker\_model\_cache(worker\_id, model\_key)
- worker\_model\_cache(model\_key, status)
- worker\_model\_cache(last\_access\_at)

#### 15.7 webapp\_workflows 表（新增，保存最新工作流快照）

- id (PK)
- webapp\_id
- workflow\_json (jsonb)
- created\_by
- created\_at
- updated\_at

索引建议：

- webapp\_workflows(webapp\_id)

#### 15.8 webapp\_editable\_fields 表（新增，支持可编辑节点映射）

- id (PK)
- webapp\_id
- nodeId
- nodeName
- fieldName
- fieldType
- fieldValue
- description
- created\_at
- updated\_at

索引建议：

- webapp\_editable\_fields(webapp\_id, nodeId, fieldName)

### 16. 调度器事务流程（避免重复派单）

```sql
BEGIN;

SELECT id
FROM tasks
WHERE status = 'pending'
ORDER BY priority ASC, created_at ASC
FOR UPDATE SKIP LOCKED
LIMIT 1;

SELECT w.id
FROM workers w
JOIN worker_gpus g ON g.worker_id = w.id
WHERE w.status = 'online'
  AND w.current_task_count < w.max_concurrency
  AND (g.total_memory_mb - g.used_memory_mb) >= :required_vram_mb
ORDER BY g.utilization_percent ASC, w.current_task_count ASC
FOR UPDATE SKIP LOCKED
LIMIT 1;

UPDATE tasks
SET status = 'assigned',
    assigned_worker_id = :worker_id,
    assigned_at = NOW()
WHERE id = :task_id;

UPDATE workers
SET current_task_count = current_task_count + 1,
    updated_at = NOW()
WHERE id = :worker_id;

COMMIT;
```

Worker 拉取到任务后，调用确认接口将任务状态从 `assigned` 变更为 `running`。若 Worker 在确认超时窗口内未确认，Master 自动回滚任务到 `pending`。

### 17. Docker 部署基线（便于落地运维）

#### 17.1 服务拆分

- `master-api`：外部 API、内部 Worker API、文件服务
- `scheduler`：可与 master 同进程，也可独立服务
- `worker`：ComfyUI 执行器与心跳上报
- `postgres`：任务与节点元数据
- `redis`：可选，做缓存与队列加速

#### 17.2 docker-compose 基线示例

```yaml
services:
  postgres:
    image: postgres:16
    environment:
      POSTGRES_USER: comfy
      POSTGRES_PASSWORD: comfy_pwd
      POSTGRES_DB: comfy_cluster
    volumes:
      - pgdata:/var/lib/postgresql/data
    healthcheck:
      test: ["CMD-SHELL", "pg_isready -U comfy -d comfy_cluster"]
      interval: 10s
      timeout: 5s
      retries: 5

  master-api:
    image: your-registry/comfy-master:latest
    environment:
      DB_DSN: postgresql://comfy:comfy_pwd@postgres:5432/comfy_cluster
      STORAGE_ROOT: /data/comfyui
      API_PORT: 8000
    ports:
      - "8000:8000"
    volumes:
      - /data/comfyui:/data/comfyui
    depends_on:
      postgres:
        condition: service_healthy
    healthcheck:
      test: ["CMD", "curl", "-f", "http://localhost:8000/healthz"]
      interval: 10s
      timeout: 5s
      retries: 5

  worker:
    image: your-registry/comfy-worker:latest
    environment:
      MASTER_URL: http://master-api:8000
      STORAGE_ROOT: /data/comfyui
      WORKER_TOKEN: replace_with_secure_token
      MODEL_CACHE_ROOT: /var/lib/comfy-model-cache
      MODEL_CACHE_MAX_BYTES: "500000000000"
      MODEL_CACHE_HIGH_WATERMARK: "0.85"
      MODEL_CACHE_LOW_WATERMARK: "0.70"
    volumes:
      - /data/comfyui:/data/comfyui
      - /var/lib/comfy-model-cache:/var/lib/comfy-model-cache
    deploy:
      resources:
        reservations:
          devices:
            - driver: nvidia
              count: all
              capabilities: [gpu]

volumes:
  pgdata:
```

#### 17.3 生产建议

- 镜像版本使用语义化版本号和 Git SHA 双标识。
- 模型目录使用只读挂载，输入输出目录独立挂载。
- 使用反向代理统一 TLS 与限流策略。

### 18. 运维手册最小章节（建议纳入上线标准）

#### 18.1 健康检查

- `/healthz`：进程存活
- `/readyz`：数据库可用、调度器可用、存储可访问

#### 18.2 观测指标

- 队列长度：`tasks_pending_total`
- 调度延迟：`task_schedule_latency_seconds`
- 任务成功率：`task_success_ratio`
- Worker 在线数：`workers_online_total`
- GPU 利用率：`worker_gpu_utilization_percent`

#### 18.3 故障处理

- Worker 心跳超时后自动标记 `offline` 并重排任务。
- 任务超时后自动失败并按 `max_retries` 重试。
- 超过重试上限进入人工处理队列。

#### 18.4 升级与回滚

1. 将 Worker 切换 `draining`，停止接收新任务。
2. 等待运行中任务完成后滚动替换镜像。
3. Master 升级采用蓝绿或滚动，保留旧版本镜像可回滚。
4. 回滚后按 `request_id` 与 `task_id` 对账，确保任务一致性。
