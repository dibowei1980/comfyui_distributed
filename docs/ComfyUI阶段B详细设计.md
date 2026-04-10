# ComfyUI 局域网分布式服务阶段 B 详细设计

## 1. 文档目标

本设计用于指导《ComfyUI分布式开发总计划》中“阶段 B：Master 核心能力”的具体编码落地，在阶段 A 工程基线之上补齐对外 API、WebApp 对齐接口、节点映射层、内部 Worker 接口与任务状态机，实现首个可用业务闭环。

阶段 B 目标聚焦以下五项：

- 完成对外 API（`/api/v1`）与 OpenAPI 自描述（FastAPI docs）。
- 完成 WebApp 对齐接口（获取应用信息、上传资源、发起 WebApp 任务、输出聚合）。
- 完成节点映射层（`nodeId + fieldName` 主键、类型校验、`node_id` 变化失效控制、`node_errors` 输出）。
- 完成内部 Worker 接口（注册、心跳、轮询拉取、结果回传）与鉴权落地。
- 完成任务状态机与错误码规范，并将错误响应结构统一到对外接口。

## 2. 范围与非目标

### 2.1 本期范围

- 对外接口：
  - `POST /api/v1/task`
  - `GET /api/v1/task/{task_id}`
  - `POST /api/v1/task/{task_id}/cancel`
  - `GET /api/v1/task/{task_id}/output/{filename}`
  - `GET /api/v1/tasks`
- WebApp 对齐接口：
  - `GET /api/v1/webapp/{webapp_id}`
  - `POST /api/v1/resource/upload`
  - `POST /api/v1/webapp/{webapp_id}/task`
  - `GET /api/v1/task/{task_id}/outputs`
- 内部接口：
  - Worker 注册、心跳、轮询拉取、结果回传（token 鉴权）。
- 任务状态机与错误码：请求幂等（`client_request_id`）、统一错误结构、节点级错误透传（`node_errors`）。
- WebApp 工作流最新快照管理与映射重建写入（覆盖式保存）。

### 2.2 非目标

- 阶段 C 的调度器能力（多实例派单、资源选择、行级锁派单策略验收）。
- 阶段 D 的 ComfyUI 执行器与 GPU 监控（pynvml）、模型缓存命中与淘汰等。
- 指标体系与告警基线（阶段 E）。

## 3. 技术基线与约束

### 3.1 语言与运行环境

- Python 3.11+
- PostgreSQL 16
- FastAPI + Uvicorn
- SQLAlchemy 2.x + Alembic

### 3.2 约束原则

- 对外 API 统一 `/api/v1` 前缀，内部 Worker API 走 `/internal/v1` 前缀。
- 所有响应错误统一结构：`code/message/request_id`，禁止裸异常透出。
- 对外请求必须全链路注入 `request_id`，与任务相关流程追加 `task_id`。
- WebApp 映射规则以 `nodeId + fieldName` 作为稳定键；`node_id` 变化时旧映射失效并触发重建。
- 阶段 B 不引入复杂调度策略，但必须保证在单 Master、多个 Worker 的轮询模型下任务不会被重复分配。
- 资源上传安全策略必须可配置：`UPLOAD_ALLOWED_EXTENSIONS`、`UPLOAD_MAX_SIZE_MB`、`UPLOAD_RENAME_STRATEGY=uuid`。
- Worker 心跳基线默认值：`WORKER_HEARTBEAT_INTERVAL_SEC=30`、`WORKER_HEARTBEAT_TIMEOUT_SEC=90`，超时视为离线。
- 节点映射支持两种模式：`MAPPING_STRICT_MODE=true|false`，用于控制“部分失败是否拒绝提交”。
- 阶段 B 增加基础指标埋点：请求耗时、任务计数、派单计数，为阶段 E 指标体系预留。

## 4. 工程目录与模块边界（阶段 B 增量）

在阶段 A 的 `master/app/api` 基础上，阶段 B 增量建议按版本与域拆分：

```text
master/
  app/
    api/
      v1/
        task.py
        webapp.py
        resource.py
      internal/
        worker.py
      health.py
    core/
      errors.py
      responses.py
      auth.py
    services/
      task_service.py
      webapp_service.py
      mapping_service.py
      worker_service.py
    repositories/
      task_repo.py
      worker_repo.py
      webapp_repo.py
      resource_repo.py
    schemas/
      api_v1.py
      internal_v1.py
```

职责边界：

- `api/v1`：对外接口，输入校验、调用服务层、统一响应封装。
- `api/internal`：Worker 内部接口，强制鉴权与幂等处理。
- `core/errors.py`：错误码、异常类型、异常到响应映射。
- `services/*`：业务编排（状态机、映射应用、上传落盘、回传结果落库）。
- `repositories/*`：数据库读写与事务封装（最小 SQL + ORM 或 Core 均可）。

## 5. 对外 API 详细设计（/api/v1）

### 5.1 通用响应与错误结构

请求头规范：

- `X-Request-Id`：客户端可传入链路 ID；未传入时由 Master 生成并透传到响应 `request_id` 字段。
- 所有对外接口都必须在响应中回写 `request_id`，用于日志检索和问题定位。

成功响应统一结构：

```json
{
  "code": "OK",
  "message": "ok",
  "request_id": "req_xxx",
  "data": {}
}
```

失败响应统一结构：

```json
{
  "code": "VALIDATION_ERROR",
  "message": "fieldValue 类型不支持: object",
  "request_id": "req_xxx",
  "node_errors": {
    "39:image": {
      "error_code": "NODE_FIELD_NOT_FOUND",
      "message": "field image not found in node 39"
    }
  }
}
```

其中：

- `request_id` 来自 `X-Request-Id` 透传或 Master 入口生成。
- `node_errors` 仅在映射/节点覆盖失败时返回，键为 `nodeId:fieldName`。

通用错误示例：

- 参数校验错误：

```json
{
  "code": "VALIDATION_ERROR",
  "message": "request body invalid",
  "request_id": "req_xxx"
}
```

- 认证失败错误：

```json
{
  "code": "AUTH_FAILED",
  "message": "invalid worker token",
  "request_id": "req_xxx"
}
```

- 资源不存在错误：

```json
{
  "code": "RESOURCE_NOT_FOUND",
  "message": "resource file not found",
  "request_id": "req_xxx"
}
```

### 5.2 `POST /api/v1/task`（通用工作流提交）

用途：直接提交工作流 JSON（后续可兼容 RunningHub 的 workflow_id 体系）。

请求体（最小字段）：

```json
{
  "client_request_id": "c_123",
  "priority": 0,
  "workflow_json": {},
  "input_files": [
    {
      "nodeId": "39",
      "fieldName": "image",
      "fileName": "8f2f9d08-38ea-4674-bf8a-f8223a0b6f39.png"
    }
  ]
}
```

规则：

- 若 `client_request_id` 非空：对同一 `client_request_id` 重复提交必须幂等返回同一 `task_id`。
- `workflow_json` 必须为合法 JSON 对象，禁止空值。
- `input_files` 记录“上传后文件名与对应节点”的映射关系，最小字段为 `nodeId/fileName`，建议附带 `fieldName` 便于回溯。
- `input_files.fileName` 必须为资源上传接口返回值，禁止传入路径形式（如 `../xx.png`）。

响应：

```json
{
  "code": "OK",
  "message": "ok",
  "request_id": "req_xxx",
  "data": {
    "task_id": "123"
  }
}
```

### 5.3 `GET /api/v1/task/{task_id}`（任务查询）

响应 `data` 示例：

```json
{
  "task_id": "123",
  "status": "pending",
  "progress": null,
  "outputs": [],
  "failedReason": null
}
```

### 5.4 `POST /api/v1/task/{task_id}/cancel`（取消任务）

规则：

- `pending/assigned` 可直接取消为 `cancelled`。
- `running` 的取消在阶段 B 定义为“请求取消”并落库，具体执行中断在阶段 D 落地。

### 5.5 `GET /api/v1/task/{task_id}/output/{filename}`（输出文件下载）

规则：

- 通过 `StorageGateway.open_stream(kind=output)` 或输出路径映射进行文件读取。
- 可选实现方式：
  - 直接流式返回文件内容。
  - 返回 302 重定向到内部文件服务 URL（适用于 master_proxy 模式）。

### 5.6 `GET /api/v1/tasks`（任务列表）

参数：

- `page`（默认 1）
- `page_size`（默认 20）
- `status`（可选）

### 5.7 `POST /api/v1/resource/upload`（资源上传）

用途：给 WebApp `IMAGE` 类型字段提供可引用文件名。

请求：`multipart/form-data`，字段名 `file`。

安全与配置要求：

- 允许类型由配置 `UPLOAD_ALLOWED_EXTENSIONS` 控制，例如 `[".png",".jpg",".jpeg",".webp"]`。
- 文件大小由配置 `UPLOAD_MAX_SIZE_MB` 控制，超限返回 `VALIDATION_ERROR`。
- 入库文件名统一重命名为 UUID（保留扩展名），例如 `9a1b...e2f3.png`。
- 上传时必须丢弃原始路径并做文件名净化，防止路径穿越与覆盖风险。
- 原始文件名仅可作为审计字段保存，不可参与文件系统路径拼接。

响应 `data` 示例：

```json
{
  "fileName": "9a1b2c3d-4e5f-6789-abcd-ef0123456789.jpg",
  "fileType": "IMAGE",
  "sizeBytes": 12345,
  "sha256": "..."
}
```

### 5.8 `GET /api/v1/webapp/{webapp_id}`（WebApp 信息）

响应必须包含 `nodeInfoList`，单元素示例：

```json
{
  "nodeId": "39",
  "nodeName": "LoadImage",
  "fieldName": "image",
  "fieldValue": "a293d89506f9c484f4ea5695f93024a80cd62ef98f4ee4543faba357536b37ec.jpg",
  "fieldType": "IMAGE",
  "description": "上传图像",
  "fieldData": null
}
```

来源：

- 优先读取 `webapp_editable_fields` 的最新映射结果（阶段 B 必须可用）。
- 当映射不存在时，返回空数组并要求管理端触发“编辑时析出”流程重建。

### 5.9 `POST /api/v1/webapp/{webapp_id}/task`（基于 WebApp 发起任务）

请求体（最小字段）：

```json
{
  "client_request_id": "c_123",
  "priority": 0,
  "nodeInfoList": []
}
```

处理流程：

1. 读取 `webapp_workflows.workflow_json`（最新快照）。
2. 依据 `nodeInfoList` 应用节点覆盖（详见第 7 节映射引擎）。
3. 写入 `tasks` 表并返回 `task_id`。

### 5.10 `GET /api/v1/task/{task_id}/outputs`（输出聚合）

响应 `data` 示例：

```json
{
  "task_id": "123",
  "items": [
    {"filename": "out.png", "url": "/api/v1/task/123/output/out.png"}
  ]
}
```

## 6. 内部 Worker API 详细设计（/internal/v1）

### 6.1 鉴权

- Worker 请求必须携带 `X-Worker-Token: <WORKER_TOKEN>`。
- Master 校验失败返回 `AUTH_FAILED`，禁止泄露 token 值。

### 6.2 `POST /internal/v1/worker/register`

请求体示例：

```json
{
  "worker_id": "worker-local-1",
  "hostname": "host1",
  "ip": "192.168.1.10",
  "max_concurrency": 1,
  "gpus": [
    {"gpu_index": 0, "gpu_name": "RTX 4090", "total_memory_mb": 24576}
  ]
}
```

规则：

- `worker_id` 由 Worker 配置提供，重复注册需幂等更新 `workers` 与 `worker_gpus` 快照。
- `auth_token_hash` 存储为 token 的安全哈希（`bcrypt`），数据库中不落明文。
- 注册流程需使用事务，更新 `workers` 后删除该 Worker 的旧 GPU 记录，再批量插入新 GPU 快照。
- 事务提交前必须保证 `workers` 与 `worker_gpus` 数据一致。

### 6.3 `POST /internal/v1/worker/heartbeat`

用途：维持在线状态与可选的缓存状态增量上报入口（阶段 D 扩展）。

规则：

- 心跳写入为幂等更新：存在即更新 `last_heartbeat/status/updated_at`，不存在返回 `WORKER_NOT_FOUND`。
- Worker 期望上报间隔为 30 秒，Master 超时阈值为 90 秒（均可配置）。
- 当 `now - last_heartbeat > WORKER_HEARTBEAT_TIMEOUT_SEC` 时，Worker 状态置为 `offline`。
- 任务分配阶段必须过滤 `offline` Worker，避免向离线节点派单。

### 6.4 `POST /internal/v1/worker/poll`

用途：Worker 轮询获取任务。

返回：

- 无任务：`data = {"task": null}`
- 有任务：`data = {"task": {...}}`

派单一致性要求（阶段 B 最小实现）：

- 必须使用数据库事务将任务从 `pending` 原子更新为 `assigned` 并绑定 `assigned_worker_id`，避免被多个 Worker 同时获取。

推荐 SQL（示例）：

```sql
UPDATE tasks
SET status = 'assigned',
    assigned_worker_id = :worker_id,
    assigned_at = NOW()
WHERE id = (
  SELECT id
  FROM tasks
  WHERE status = 'pending'
  ORDER BY priority DESC, created_at ASC
  LIMIT 1
  FOR UPDATE SKIP LOCKED
)
RETURNING *;
```

并发与容量控制：

- `/poll` 前先计算当前 Worker 在 `assigned/running` 状态的任务数。
- 当 `active_task_count >= max_concurrency` 时返回空任务，不再分配。
- 仅对 `status=online` 且未超时的 Worker 执行派单 SQL。

### 6.5 `POST /internal/v1/worker/task/{task_id}/report`

用途：Worker 回传执行结果与输出文件列表。

请求体示例：

```json
{
  "status": "completed",
  "outputs": [{"filename": "out.png", "storage_key": "output/123/out.png"}],
  "error_code": null,
  "error_message": null,
  "node_errors": null
}
```

规则：

- `completed/failed/cancelled` 为终态，重复回传必须幂等（仅允许同值覆盖，禁止终态回退）。

## 7. 节点映射层详细设计（Node Mapping Adapter）

本节实现依据《webApp与workflow文件的映射规则》，以 `nodeId + fieldName` 作为稳定键，将外部 `nodeInfoList` 写入 ComfyUI workflow JSON。

### 7.1 主键与失效规则

- 映射主键：`(webapp_id, nodeId, fieldName)`。
- `node_id` 变化失效：当 workflow 中节点 `id` 发生变化，旧的 `nodeId` 将无法定位，必须触发全量重建；重建后以新 `nodeId` 生成新的映射行。

### 7.2 值读写规则

- `widgets_values` 数组：按 workflow 的 inputs 中带 widget 的输入顺序定位写入。
- `widgets_values` 对象：以 `fieldName` 为 key 直接读写。
- 若 workflow 同时提供 `inputs` 与 `widgets_values`，优先写入 `inputs[fieldName]`，再回填 `widgets_values` 以保持兼容。

### 7.3 类型映射与校验

外部类型与写入规则：

- `STRING/INT/FLOAT/BOOLEAN`：直接写入，进行类型校验。
- `COMBO`：必须校验 `fieldValue` 在 `fieldData` 枚举内（枚举来源：映射重建时从节点定义提取或由管理端预置）。
- `IMAGE`：`fieldValue` 必须为上传接口返回的文件名；写入前进行文件名合法性校验（禁止路径穿越）。

### 7.4 节点级错误输出（node_errors）

- 映射失败、字段不存在、类型不匹配、枚举越界、文件缺失等错误必须汇总为 `node_errors`，并在对外接口返回。
- `node_errors` key 格式：`{nodeId}:{fieldName}`。
- 应用 `nodeInfoList` 时每个字段独立 try-catch，单字段异常不得中断其他字段处理。
- 当 `MAPPING_STRICT_MODE=true` 时，只要存在任意 `node_errors` 即拒绝提交任务。
- 当 `MAPPING_STRICT_MODE=false` 时，允许有效字段继续生效，并在响应中返回 `node_errors`。

### 7.5 映射重建触发与幂等

- 当 workflow 保存或更新时，必须自动触发该 `webapp_id` 的映射重建。
- `webapp_workflows` 更新与 `webapp_editable_fields` 重建必须在同一事务内完成。
- 重建过程要求幂等：先删除 `webapp_editable_fields` 中该 `webapp_id` 全量记录，再插入新提取结果。
- 任一步骤失败需回滚事务，避免出现“workflow 已更新但映射未更新”的不一致状态。

## 8. 任务状态机与错误码规范

### 8.1 状态机

- `pending -> assigned -> running -> completed`
- `running -> cancelling -> cancelled`
- `pending/assigned/running -> failed`
- `pending/assigned -> cancelled`

阶段 B 约束：

- 终态不可回退。
- `running` 下触发取消时优先转为 `cancelling`，由 Worker 轮询或执行循环感知后主动中断并回传 `cancelled`。
- `retry_count/max_retries` 阶段 B 只做记录，不做通用自动重试。
- 失败任务默认由外部手动重试；仅允许为资源竞争类错误（如 GPU 资源不足）预留定向重试开关。

### 8.2 错误码（示例集合）

- `OK`
- `VALIDATION_ERROR`
- `AUTH_FAILED`
- `TASK_NOT_FOUND`
- `TASK_ALREADY_TERMINAL`
- `NODE_FIELD_NOT_FOUND`
- `NODE_TYPE_MISMATCH`
- `NODE_ENUM_OUT_OF_RANGE`
- `RESOURCE_NOT_FOUND`

## 9. 数据库写入策略（阶段 B）

### 9.1 幂等提交（client_request_id）

- `tasks.client_request_id` 建唯一约束（阶段 A 已定义）。
- `POST /api/v1/task` 与 `POST /api/v1/webapp/{webapp_id}/task` 均必须遵循幂等：
  - 首次创建写入新任务。
  - 冲突时读取既有任务并直接返回。
- 高并发下若出现唯一约束冲突，必须捕获异常后按 `client_request_id` 查询既有任务并返回。
- 冲突回退路径需记录告警日志，便于排查客户端重复提交或突发并发。

### 9.2 WebApp workflow 最新快照

- `webapp_workflows`：以 `webapp_id` 唯一约束，仅保留最新一份 workflow JSON，更新采用 upsert 覆盖。
- `webapp_editable_fields`：以 `(webapp_id, nodeId, fieldName)` 唯一约束，重建时先清理或覆盖写入，确保映射与 workflow 一致。
- `webapp_workflows` 与 `webapp_editable_fields` 的更新必须处于同一数据库事务，提交后才对外可见。

## 10. OpenAPI 与示例请求

### 10.1 OpenAPI

- FastAPI 自动生成 OpenAPI，地址：`/docs` 与 `/openapi.json`。
- 文档必须包含：
  - 所有 `/api/v1` 端点
  - 错误响应模型（含 `node_errors`）
  - `X-Request-Id` 头字段说明
  - 各错误码示例（最少覆盖 `VALIDATION_ERROR/AUTH_FAILED/TASK_NOT_FOUND/RESOURCE_NOT_FOUND`）

### 10.2 示例请求（最小）

- 获取 WebApp 信息：`GET /api/v1/webapp/{webapp_id}`
- 上传图片：`POST /api/v1/resource/upload`
- 发起 WebApp 任务：`POST /api/v1/webapp/{webapp_id}/task`
- 查询任务状态：`GET /api/v1/task/{task_id}`
- 下载结果：`GET /api/v1/task/{task_id}/output/{filename}`

### 10.3 错误响应示例（按接口）

- `POST /api/v1/task` 幂等冲突回退：

```json
{
  "code": "OK",
  "message": "idempotent replay",
  "request_id": "req_xxx",
  "data": {"task_id": "123"}
}
```

- `GET /api/v1/task/{task_id}` 任务不存在：

```json
{
  "code": "TASK_NOT_FOUND",
  "message": "task 123 not found",
  "request_id": "req_xxx"
}
```

- `POST /api/v1/resource/upload` 文件超限：

```json
{
  "code": "VALIDATION_ERROR",
  "message": "file size exceeds limit 20MB",
  "request_id": "req_xxx"
}
```

- `POST /api/v1/webapp/{webapp_id}/task` 映射失败：

```json
{
  "code": "VALIDATION_ERROR",
  "message": "node mapping failed",
  "request_id": "req_xxx",
  "node_errors": {
    "39:image": {
      "error_code": "NODE_FIELD_NOT_FOUND",
      "message": "field image not found in node 39"
    }
  }
}
```

## 11. 测试计划（阶段 B）

- 单元测试：
  - 映射引擎：类型校验、枚举越界、字段不存在、`node_errors` 输出结构。
  - 映射模式：`MAPPING_STRICT_MODE=true|false` 下的提交行为差异。
  - 幂等：同 `client_request_id` 重复提交返回同 `task_id`。
- 集成测试：
  - 上传 -> WebApp 发起任务 -> 内部 poll -> report -> 对外查询与下载。
  - Worker token 鉴权失败路径。
  - 多 Worker 同时轮询 `/poll`，验证同一任务不会被重复派发。
  - 相同 `client_request_id` 并发提交，验证唯一约束冲突回退与返回一致性。
- 性能测试：
  - 压测 `/internal/v1/worker/poll` 在高并发下的响应时间、吞吐与错误率。
  - 压测 `POST /api/v1/task` 并发幂等冲突场景，为阶段 C 优化提供基线数据。

## 12. 编码任务拆解（阶段 B）

### 12.1 B1 对外 API 框架与响应规范

- `api/v1` 路由与统一响应封装。
- 全链路异常映射与错误码落地。

完成定义：

- 任一端点在异常情况下返回 `code/message/request_id`，无裸堆栈泄露。

### 12.2 B2 任务接口与幂等

- `POST /api/v1/task` 与 `GET /api/v1/task/{task_id}`、`GET /api/v1/tasks`。
- `client_request_id` 幂等与唯一约束冲突处理。

完成定义：

- 重复提交不重复创建任务，返回同 `task_id`。

### 12.3 B3 资源上传与下载

- `POST /api/v1/resource/upload` 与输出下载/聚合接口。
- 输入输出通过 `StorageGateway` 统一读写。

完成定义：

- 上传返回可被 `IMAGE` 类型引用的 `fileName`，下载接口可正确返回文件。

### 12.4 B4 WebApp 接口与 workflow 快照

- `GET /api/v1/webapp/{webapp_id}` 输出 `nodeInfoList`。
- `POST /api/v1/webapp/{webapp_id}/task` 应用节点覆盖并创建任务。

完成定义：

- `nodeInfoList` 输出字段与总计划示例一致，字段覆盖后任务可落库。

### 12.5 B5 节点映射层与节点级错误

- 映射重建、覆盖写入、`node_id` 变化失效规则落地。
- 映射失败返回 `node_errors`，可定位到 `nodeId:fieldName`。

完成定义：

- `LIST/IMAGE/COMBO` 等异常输入时返回可追踪 `node_errors`，符合总计划验收。

### 12.6 B6 内部 Worker 接口与鉴权

- Worker 注册、心跳、轮询拉取、结果回传。
- token 鉴权与幂等写入。

完成定义：

- Worker 能完成注册（阶段 B 验收项），并可通过 poll/report 形成最小闭环。

### 12.7 B7 资源文件管理

- 上传文件类型与大小配置校验落地。
- 文件名统一 UUID 重命名与路径穿越防护。
- `input_files` 结构标准化（`nodeId/fieldName/fileName`）并写入任务。

完成定义：

- 恶意文件名与超限文件被拦截，合法上传文件可被任务与映射层稳定引用。

### 12.8 B8 映射重建接口

- 提供管理端触发映射重建 API（如 `POST /api/v1/webapp/{webapp_id}/rebuild-mapping`）。
- 保存 workflow 与重建 editable fields 采用单事务原子提交。
- 重建采用“先删后插”并支持重复调用幂等。

完成定义：

- 管理端可手动触发重建且不会产生重复脏数据，workflow 与映射数据始终一致。
