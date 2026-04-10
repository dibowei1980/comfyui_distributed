# ComfyUI 局域网分布式服务阶段 A 详细设计

## 1. 文档目标

本设计用于指导《ComfyUI分布式开发总计划》中“阶段 A：项目初始化与基础设施”的具体编码落地，确保后续阶段可在统一工程基线上快速迭代。

阶段 A 目标聚焦以下六项：

- 建立可运行的 Master/Worker 工程骨架。
- 完成统一配置管理（加载、校验、敏感项隔离）。
- 完成结构化日志与链路标识注入（`request_id`、`task_id`）。
- 完成数据库连接、迁移框架与基础主表初始化。
- 完成本地 Docker 启动链路与健康检查闭环。
- 完成抽象存储接口，支持 NAS、Samba 共享和 Master 中转三类部署。

## 2. 范围与非目标

### 2.1 本期范围

- 目录结构落地：`master/`、`worker/`、`shared/`、`deploy/`。
- Master/Worker 进程基础启动能力。
- 配置中心与运行时配置对象。
- 日志初始化与 HTTP 中间件链路注入。
- PostgreSQL 连接池与迁移脚手架。
- `workers`、`worker_gpus`、`tasks` 初始表与索引。
- `/healthz`、`/readyz` 健康检查端点。
- Docker Compose 本地一键启动。
- 存储抽象层与多存储模式切换配置。

### 2.2 非目标

- 任务调度算法实现。
- RunningHub 对外接口完整实现。
- Worker 执行 ComfyUI 工作流能力。
- 模型缓存、映射适配、监控告警。

## 3. 技术基线与约束

### 3.1 语言与运行环境

- Python 3.11+
- PostgreSQL 16
- Docker Compose v2

### 3.2 阶段 A 依赖建议

- Web 服务：FastAPI + Uvicorn
- 配置管理：Pydantic Settings
- 数据访问：SQLAlchemy 2.x
- 迁移管理：Alembic
- 日志：标准 logging + JSON Formatter

### 3.3 约束原则

- 所有服务配置必须来自环境变量，不允许硬编码敏感信息。
- 所有日志统一 JSON 结构，保证后续可直接接入日志平台。
- 数据库 schema 变更只能通过迁移执行，不允许手工改库。
- 健康检查需区分进程存活与依赖可用，避免误判服务可用性。
- 业务模块不直接依赖本地文件路径，统一通过存储接口访问输入输出文件。

## 4. 工程目录详细设计

建议阶段 A 先落地如下目录与职责边界：

```text
comfyUI/
  master/
    app/
      api/
      core/
      db/
      models/
      schemas/
      services/
    main.py
  worker/
    app/
      core/
      heartbeat/
      runtime/
    main.py
  shared/
    config/
    logging/
    constants/
    types/
  deploy/
    docker-compose.yml
    env/
      master.env.example
      worker.env.example
      postgres.env.example
  migrations/
    alembic.ini
    env.py
    versions/
```

模块职责：

- `master/app/api`：健康检查及后续 API 路由挂载点。
- `master/app/core`：应用生命周期、依赖注入、异常映射。
- `master/app/db`：数据库引擎、会话工厂、事务工具。
- `worker/app/runtime`：Worker 生命周期与启动流程。
- `shared/config`：统一配置模型与加载入口。
- `shared/logging`：日志初始化、上下文注入器、字段标准。
- `shared/storage`：抽象存储接口、路径规范、后端实现注册。
- `deploy`：本地和测试环境部署基线。
- `migrations`：数据库变更的唯一入口。

## 5. 配置管理详细设计

### 5.1 配置分层

配置加载优先级（高到低）：

1. 进程环境变量
2. 指定环境文件（`.env`）
3. 代码默认值（仅非敏感项）

### 5.2 配置对象划分

建议定义四类配置对象：

- `AppSettings`：`APP_NAME`、`APP_ENV`、`LOG_LEVEL`、`TIMEZONE`
- `HttpSettings`：`HOST`、`PORT`、`WORKERS`、`READ_TIMEOUT_SEC`
- `DbSettings`：`DB_DSN`、`DB_POOL_SIZE`、`DB_MAX_OVERFLOW`、`DB_POOL_RECYCLE_SEC`、`TASK_ARCHIVE_RETENTION_DAYS`、`TASK_ARCHIVE_BATCH_SIZE`、`TASK_ARCHIVE_INTERVAL_MIN`
- `SecuritySettings`：`WORKER_TOKEN`、`INTERNAL_API_KEY`

另增一类存储配置对象：

- `StorageSettings`：`STORAGE_MODE`、`STORAGE_SHARED_ROOT`、`STORAGE_FILE_SERVER_ROOT`、`MASTER_PROXY_UPLOAD_MAX_MB`、`DOWNLOAD_LOCK_MODE`、`DOWNLOAD_LOCK_TTL_SEC`、`PREHEAT_ANALYSIS_WINDOW_MIN`

另增一类调度策略配置对象：

- `SchedulingSettings`：`VRAM_ESTIMATE_MODE`、`VRAM_ESTIMATE_HEADROOM_RATIO`、`CACHE_AFFINITY_WEIGHT`、`CACHE_STATE_STALE_SEC`

### 5.3 校验规则

- `APP_ENV` 仅允许 `local/dev/staging/prod`
- `PORT` 范围 `1~65535`
- `DB_DSN` 必须为 `postgresql://` 或 `postgresql+psycopg://`
- `LOG_LEVEL` 限定为 `DEBUG/INFO/WARN/ERROR`
- 生产环境必须启用非空 `WORKER_TOKEN`
- `STORAGE_MODE` 仅允许 `shared_mount/master_proxy`
- `STORAGE_MODE=shared_mount` 时必须配置 `STORAGE_SHARED_ROOT`
- `STORAGE_MODE=master_proxy` 时必须配置 `STORAGE_FILE_SERVER_ROOT` 与 `MASTER_PROXY_UPLOAD_MAX_MB`
- `DOWNLOAD_LOCK_MODE` 仅允许 `db_advisory/local_file_lock`
- `DOWNLOAD_LOCK_MODE=db_advisory` 时要求 Master 数据库可访问
- `DOWNLOAD_LOCK_TTL_SEC` 必须大于模型下载 P99 时长
- `PREHEAT_ANALYSIS_WINDOW_MIN` 建议范围 `5~60`
- `VRAM_ESTIMATE_MODE` 仅允许 `static/history/user_override/hybrid`
- `VRAM_ESTIMATE_HEADROOM_RATIO` 建议范围 `0.05~0.30`
- `CACHE_AFFINITY_WEIGHT` 建议范围 `0~1`
- `CACHE_STATE_STALE_SEC` 超过阈值后缓存状态降级为不可信
- `TASK_ARCHIVE_RETENTION_DAYS` 默认 `15`，最小值建议 `1`
- `TASK_ARCHIVE_BATCH_SIZE` 建议范围 `100~5000`
- `TASK_ARCHIVE_INTERVAL_MIN` 建议范围 `10~1440`

### 5.4 敏感信息隔离

- `*.env.example` 只保留占位符，不放真实秘钥。
- 运行日志中对 `token/password/key` 字段自动脱敏。
- 错误堆栈中禁止输出完整 DSN（仅保留 host/db 名）。

### 5.5 存储模式配置示例

**共享挂载模式（NAS/Samba）**

- `STORAGE_MODE=shared_mount`
- `STORAGE_SHARED_ROOT=/data/comfyui`
- Master 与 Worker 均挂载同一路径

**Master 中转模式**

- `STORAGE_MODE=master_proxy`
- `STORAGE_FILE_SERVER_ROOT=/data/comfyui`
- Worker 不要求共享挂载，由 Master 负责上传下载中转

## 6. 日志与链路追踪详细设计

### 6.1 标准日志字段

统一输出字段：

- `timestamp`
- `level`
- `service`（master/worker）
- `env`
- `request_id`
- `task_id`
- `worker_id`
- `event`
- `message`

### 6.2 注入策略

- Master HTTP 请求入口生成或透传 `X-Request-Id`。
- Worker 与 Master 内部通信时强制携带 `request_id`。
- 与任务相关处理流程中追加 `task_id` 上下文字段。

### 6.3 日志分层

- 访问日志：请求方法、路径、状态码、耗时。
- 业务日志：任务状态变更、Worker 注册、心跳处理。
- 异常日志：异常类型、错误码、摘要堆栈。

## 7. 数据库与迁移详细设计

### 7.1 连接与会话

- 采用 SQLAlchemy Engine + Session 工厂。
- Master 使用短事务模式，每次请求独立 session。
- Worker 阶段 A 不直接写核心业务表，仅保留后续扩展连接能力。

### 7.2 初始数据表定义

阶段 A 建立主表最小可用字段，后续阶段通过新迁移增量扩展。

`workers`：

- `id`（主键）
- `hostname`
- `ip`
- `status`（online/offline/draining）
- `auth_token_hash`
- `last_heartbeat`
- `current_task_count`
- `max_concurrency`
- `created_at`
- `updated_at`

`worker_gpus`：

- `id`（主键）
- `worker_id`（外键）
- `gpu_index`
- `gpu_name`
- `total_memory_mb`
- `used_memory_mb`
- `utilization_percent`
- `temperature_c`
- `updated_at`

`tasks`：

- `id`（主键）
- `client_request_id`（唯一，可空）
- `workflow_json`
- `input_files`
- `priority`
- `status`（pending/assigned/running/completed/failed/cancelled）
- `assigned_worker_id`（外键）
- `retry_count`
- `max_retries`
- `error_code`
- `error_message`
- `created_at`
- `assigned_at`
- `started_at`
- `completed_at`

### 7.3 初始索引

- `tasks(status, priority, created_at)`
- `tasks(client_request_id)` 唯一索引
- `tasks(assigned_worker_id, status)`
- `worker_gpus(worker_id, gpu_index)` 唯一索引
- `workers(status, last_heartbeat)`

### 7.4 迁移执行规范

- 迁移命名：`YYYYMMDDHHMM_<feature>.py`
- 禁止修改已应用迁移文件，只能新增迁移。
- 本地启动流程中先执行迁移再启动应用。

### 7.5 A7 对应数据库增量字段草案

为支持显存预估与缓存亲和调度，建议在阶段 A 先固化字段契约，阶段 B/C 按迁移分批落库。

`tasks` 增量字段：

- `required_vram_mb`（int, nullable）
- `estimated_vram_mb`（int, nullable）
- `vram_estimate_source`（varchar(32), nullable）
- `required_models`（jsonb, nullable）
- `workflow_signature`（varchar(128), nullable）
- `resource_spec_version`（int, default 1）

`worker_model_cache` 增量字段：

- `worker_id`（bigint, not null）
- `model_key`（varchar(255), not null）
- `status`（varchar(32), not null，`ready/downloading/invalid/in_use`）
- `ref_count`（int, default 0）
- `pin`（bool, default false）
- `size_bytes`（bigint, nullable）
- `last_access_at`（timestamp, nullable）
- `updated_at`（timestamp, not null）
- `source`（varchar(32), nullable，`heartbeat/task_report/preheat`）

### 7.6 索引、迁移顺序与回填策略草案

建议新增索引：

- `tasks(status, required_vram_mb, priority, created_at)`
- `tasks(vram_estimate_source, created_at)`
- `worker_model_cache(worker_id, model_key)` 唯一索引
- `worker_model_cache(worker_id, updated_at)`
- `worker_model_cache(model_key, status, updated_at)`

建议迁移顺序：

1. `tasks` 增加显存预估与模型依赖字段。
2. 新建或增强 `worker_model_cache` 表及索引。
3. 增加缓存状态上报写入路径的幂等约束。
4. 新建 `tasks_archive` 归档表及查询索引。
5. 增加归档作业写入路径的批处理与幂等约束。
6. 新建 `webapp_workflows` 与 `webapp_editable_fields` 表及索引。
7. 增加历史任务聚合表或物化视图（可选）。

回填策略：

- 旧任务默认 `vram_estimate_source = null`，调度时按保守策略处理。
- `required_models` 对历史任务可延迟回填，仅对新入队任务强制产出。
- `worker_model_cache` 启动初期允许空表，依赖心跳与任务回传逐步收敛。
- `webapp_workflows/webapp_editable_fields` 仅维护当前最新数据，无历史版本回填需求。

### 7.7 任务归档表与定期迁移策略

目标：

- 将历史任务从 `tasks` 主表定期迁移至 `tasks_archive`，控制主表行数并稳定查询性能。
- 默认仅保留近 `15` 天任务在主表，历史任务进入归档表供审计与追溯查询。

`tasks_archive` 建议字段：

- 继承 `tasks` 的核心业务字段（任务状态、错误信息、输入输出、时间戳等）
- `archived_at`（timestamp, not null）
- `archive_reason`（varchar(32), not null，默认 `retention_expired`）

建议索引：

- `tasks_archive(completed_at, status)`
- `tasks_archive(created_at)`
- `tasks_archive(client_request_id)`
- `tasks_archive(archived_at)`

归档规则：

- 仅归档终态任务：`completed/failed/cancelled`
- 条件：`completed_at < now() - interval '{TASK_ARCHIVE_RETENTION_DAYS} days'`
- 默认保留天数：`TASK_ARCHIVE_RETENTION_DAYS=15`

归档作业建议：

- 周期执行：`TASK_ARCHIVE_INTERVAL_MIN` 分钟
- 批量迁移：每批 `TASK_ARCHIVE_BATCH_SIZE` 条，按 `completed_at` 升序处理
- 事务内流程：先插入归档表，再删除主表，确保“要么都成功，要么都回滚”
- 并发控制：使用 `FOR UPDATE SKIP LOCKED` 或归档任务互斥锁，避免多实例重复搬迁

查询策略：

- 默认任务列表与调度仅读 `tasks` 主表
- 任务详情查询可先查 `tasks`，未命中再查 `tasks_archive`
- 若有统一查询接口，可通过 `UNION ALL` 视图暴露，但调度链路禁止依赖归档视图

### 7.8 WebApp 映射持久化表草案

目标：

- 将内嵌 `workflow_json` 与可编辑字段映射分层持久化，仅维护最新快照。
- 保证“覆盖写最新、读取最新”的一致性策略，避免多版本管理复杂度。

`webapp_workflows` 建议字段：

- `id`（主键）
- `webapp_id`（varchar(64), not null）
- `workflow_json`（jsonb, not null）
- `created_by`（varchar(64), nullable）
- `created_at`（timestamp, not null）
- `updated_at`（timestamp, not null）

`webapp_editable_fields` 建议字段：

- `id`（主键）
- `webapp_id`（varchar(64), not null）
- `nodeId`（varchar(64), nullable）
- `nodeName`（varchar(128), nullable）
- `fieldName`（varchar(128), not null）
- `fieldType`（varchar(32), not null）
- `fieldValue`（varchar(500), nullable）
- `widget_container`（json, not null）
- `default_value`（jsonb, nullable）
- `enum_options`（jsonb, nullable）
- `description`（varchar(500), nullable）
- `is_editable`（bool, not null, default true）
- `created_at`（timestamp, not null）
- `updated_at`（timestamp, not null）

建议索引与约束：

- `webapp_workflows(webapp_id)` 唯一索引
- `webapp_workflows(updated_at)`
- `webapp_editable_fields(webapp_id, nodeId, fieldName)` 唯一索引
- `webapp_editable_fields(webapp_id, is_editable)`
- `webapp_editable_fields(fieldType, updated_at)`
- 外键建议：`webapp_editable_fields(webapp_id)` 引用 `webapp_workflows(webapp_id)` 并使用级联删除

写入策略：

- 每次保存 workflow 时，`webapp_workflows` 按 `webapp_id` 执行覆盖式 upsert，仅保留最新一份。
- `webapp_editable_fields` 采用“按 `webapp_id` 全量替换”或幂等 upsert，确保与最新 `workflow_json` 同步。
- `nodeId` 作为节点定位主键；若 workflow 变更导致 `nodeId` 改变，则旧映射视为失效并在重建时被替换。

## 8. 抽象存储接口与部署策略

### 8.1 设计目标

- 统一输入文件写入、输出文件读取、路径解析与 URL 生成能力。
- 让业务层仅依赖 `StorageGateway`，不感知 NAS/Samba/Master 中转差异。
- 支持按环境配置切换存储模式，避免代码分叉。

### 8.2 接口契约

阶段 A 定义统一接口，阶段 B 起在业务中落地调用。

```text
StorageGateway
  save_input(task_id, filename, file_stream) -> StoredObject
  get_input_path(task_id, filename) -> str
  save_output(task_id, filename, local_path) -> StoredObject
  get_output_url(task_id, filename) -> str
  open_stream(task_id, filename, kind=input|output) -> BinaryIO
```

`StoredObject` 字段约定：

- `task_id`
- `filename`
- `storage_mode`
- `absolute_path`
- `download_url`
- `size_bytes`

### 8.3 后端实现划分

- `SharedMountStorage`：适用于 NAS 或 Samba 共享目录，Master/Worker 通过统一挂载路径直接访问。
- `MasterProxyStorage`：适用于无共享目录的普通 PC Worker，Worker 通过 Master 文件接口下载输入并上传输出。

### 8.4 三类部署场景映射

**场景 A：已有 NAS 或可部署 NAS**

- 选型：`SharedMountStorage`
- 要求：所有 Worker 与 Master 挂载同一绝对路径
- 优势：链路最短、吞吐最好、Master 压力最低

**场景 B：只有普通 PC 做 Worker**

- 选型：优先 `SharedMountStorage`
- 实现：由一台性能较好的机器同时承担 Master 和文件服务器（Samba），其他 Worker 挂载该共享路径
- 注意：该机器成为关键节点，需要容量与网络冗余

**场景 C：网络受限或文件极小**

- 选型：`MasterProxyStorage`
- 特点：部署简单但 Master I/O 与带宽压力上升
- 约束：必须执行压力测试，给出可接受并发上限

### 8.5 压测与切换要求

- `master_proxy` 模式需验证上传/下载接口在目标并发下的 P95 延迟与失败率。
- 配置变更后仅需重启服务，不需要改业务代码。
- 任一模式下都保持输入输出路径命名规则一致：`/{inputs|outputs}/{task_id}/{filename}`。

### 8.6 并发下载文件锁策略

- 不将 NFS 文件锁作为唯一并发控制手段，避免锁漂移或锁失效导致重复下载。
- 统一以 `model_key` 作为锁粒度，同一 `model_key` 任一时刻仅允许一个下载流程进入。
- 默认策略使用 `db_advisory` 锁，由 Master/Worker 通过数据库 advisory lock 协同，适配分布式多机场景。
- `local_file_lock` 仅用于单机或确认锁语义可靠的环境，作为降级选项。
- 下载过程采用“临时文件 + hash 校验 + 原子重命名”，即使锁异常也能保证最终一致性。
- 锁超时后需触发下载状态恢复，防止僵尸锁阻塞后续任务。

### 8.7 预热指令与队列分析能力

- 预热指令由 Master 生成，不由 Worker 自行猜测，避免全局最优被局部策略破坏。
- Master 新增队列分析模块，输入为 `pending/assigned` 任务快照和历史执行统计。
- 分析输出为 `preheat_plan`，包含 `model_key`、优先级、目标 Worker 标签和有效期。
- Worker 在空闲窗口执行预热计划，并回报命中状态与失败原因。
- 阶段 A 先落地接口与数据契约，阶段 C/D 再实现完整打分与调度闭环。

`preheat_plan` 最小字段建议：

- `plan_id`
- `model_key`
- `priority`
- `target_selector`
- `expire_at`
- `reason`

### 8.8 淘汰保护与在用模型安全

- 模型淘汰前必须检查“在用状态”，禁止删除正在推理链路中使用的模型。
- 推荐双保险机制：`ref_count` + `pin`。
- `ref_count > 0` 时模型不可淘汰；任务结束后释放引用计数。
- `pin=true` 用于长期保留基础模型，淘汰器默认跳过。
- 淘汰候选仅在 `ref_count=0` 且 `pin=false` 的集合中按 `LRU + TTL` 选择。
- Worker 异常退出时通过租约超时或重启扫描修正引用计数，避免永久占用。

### 8.9 异构 GPU 调度与显存预估输入

- 调度器需考虑 Worker GPU 异构差异，至少纳入显存总量、实时可用显存、当前并发占用三个维度。
- 任务显存需求优先级采用：`user_override > history > static_parse`。
- `static_parse` 通过工作流节点类型、分辨率参数和模型大小估算显存下界。
- 对复杂工作流启用 `history` 学习修正，按 `workflow_signature + model_key_set + resolution` 聚合历史峰值。
- 允许用户显式指定 `required_vram_mb`，作为强约束直接参与调度过滤。
- 预估结果应增加安全冗余：`effective_required_vram_mb = estimated_vram_mb * (1 + headroom_ratio)`。

### 8.10 模型缓存亲和调度输入与状态新鲜度

- 任务在入队前解析工作流，产出 `required_models` 列表，元素为 `model_key`。
- 亲和调度打分需同时看缓存命中数量、模型冷热度、Worker 负载与显存余量。
- `worker_model_cache` 由 Worker 心跳增量上报和任务完成回传双通道更新。
- 调度前若缓存快照超过 `CACHE_STATE_STALE_SEC`，亲和分值降权或回退为资源优先策略。
- 缓存状态更新采用幂等 upsert，避免高并发心跳导致脏写。
- 缓存亲和命中只影响排序，不得绕过显存和在线状态硬约束。

### 8.11 WebApp 工作流编辑与映射重建策略

- WebApp 可直接在应用参数中内嵌 `workflow_json`，提交任务时以该快照作为执行基线。
- 节点映射不作为导入必做步骤，仅在“需要编辑参数”时从 `workflow_json` 动态析出可编辑字段。
- `node_id` 作为 workflow 节点稳定标识，映射主键采用 `nodeId + fieldName`。
- 若 workflow 变更导致 `node_id` 改变，则之前映射关系自动失效，需要重新析出并重建映射。
- 用户编辑后重新保存工作流时，直接覆盖该 webApp 的最新 workflow 与映射，不保留历史版本。
- 编辑入口仅允许“单输入节点”参与映射，存在多个可编辑输入的节点不对外暴露为可编辑项。
- 可编辑输入识别规则：仅提取 `inputs` 中包含 `widget` 的输入项，非 widget 输入不对外暴露。
- 任务提交兼容 `nodeInfoList` 语义，单项字段采用 `nodeId/nodeName/fieldName/fieldValue/fieldType/description`，其中 `fieldName/fieldValue/fieldType` 必填。

### 8.12 WebApp 与 workflow 映射读写规则

定位规则：

- 节点定位采用 `nodeId + fieldName`，服务端按 `webapp_id + nodeId + fieldName` 落库与查询。
- `fieldName` 必须对应目标节点 `inputs` 中可编辑字段，且该字段具备 `widget` 元信息。

`widgets_values` 读写规则：

- 数组型 `widgets_values`：按 `inputs` 中“包含 widget 的输入顺序”计算索引并读写对应值。
- 对象型 `widgets_values`：直接使用 `input_name` 作为键进行读写。
- 写入前必须校验容器类型与定位方式一致；不一致时返回节点级错误。

字段类型映射规则：

- `STRING -> STRING`
- `INT -> INT`
- `FLOAT -> FLOAT`
- `COMBO -> COMBO`，且值必须在可选项列表内
- `BOOLEAN -> BOOLEAN`
- `IMAGEUPLOAD -> IMAGE`，先上传文件再写入文件名
- 其他类型默认不暴露为外部可编辑字段

默认值与提交规则：

- 默认值读取自 workflow 的 `widgets_values`。
- 客户端未传某字段时，沿用工作流原始值或映射默认值。
- `COMBO` 可选项应来自 ComfyUI 节点定义，默认值不代表完整选项集。
- `IMAGE` 类型的 `fieldValue` 为上传接口返回的文件名，如 `a293d89506f9c484f4ea5695f93024a80cd62ef98f4ee4543faba357536b37ec.jpg`。

`nodeInfoList` 字段示例：

```json
{
  "nodeId": "39",
  "nodeName": "LoadImage",
  "fieldName": "image",
  "fieldValue": "a293d89506f9c484f4ea5695f93024a80cd62ef98f4ee4543faba357536b37ec.jpg",
  "fieldType": "IMAGE",
  "description": "上传图像"
}
```

## 9. 健康检查与启动流程

### 9.1 Master 健康检查

- `/healthz`：仅检查进程存活，返回 200 即可。
- `/readyz`：检查数据库连通、迁移版本就绪、关键配置有效。

### 9.2 Worker 启动检查

- 启动阶段检查 `MASTER_URL`、`WORKER_TOKEN`、`WORKER_ID` 配置合法性。
- Worker 自检失败时进程退出并打印结构化错误日志。

### 9.3 启动时序

1. 加载配置并完成校验。
2. 初始化日志上下文。
3. 初始化数据库连接池。
4. 执行迁移版本检查。
5. 启动 HTTP 服务或 Worker Runtime。

## 10. Docker 基线设计

阶段 A 的 `docker-compose.yml` 包含：

- `postgres`
- `master-api`
- `worker`

关键要求：

- `postgres` 通过 `pg_isready` 健康检查。
- `master-api` 依赖 `postgres` 健康后启动。
- Master 暴露 `8000` 端口，提供 `/healthz`。
- Worker 通过环境变量指向 `master-api` 内网地址。
- 共享挂载模式下 Master 与 Worker 必须挂载同一宿主机目录。
- 中转模式下无需 Worker 挂载共享目录，但需暴露 Master 文件上传下载接口。

## 11. 编码任务拆解（阶段 A）

### 11.1 A1 工程骨架

- 初始化 `master/worker/shared/deploy/migrations` 目录。
- 建立 Master 与 Worker 启动入口。

完成定义：

- 两个进程可独立启动，无业务功能时返回基础日志。

### 11.2 A2 配置中心

- 定义配置模型与加载入口。
- 增加配置校验与错误提示。

完成定义：

- 缺失关键配置时应用启动失败且错误可读。

### 11.3 A3 日志体系

- 初始化 JSON 日志格式器。
- 实现 request/task 上下文注入。

完成定义：

- 请求日志包含 `request_id`，任务相关日志可挂载 `task_id`。

### 11.4 A4 数据库与迁移

- 初始化 Alembic。
- 创建首个迁移并落地三张表及索引。

完成定义：

- 新库执行迁移后可查询到全部主表。

### 11.5 A5 健康检查与容器化

- 实现 `/healthz`、`/readyz`。
- 完成 Compose 启动链路。

完成定义：

- 本地一条命令启动后，Master 健康可达，Worker 可完成注册前置自检。

### 11.6 A6 存储抽象层

- 定义 `StorageGateway` 抽象接口与对象模型。
- 实现 `SharedMountStorage` 与 `MasterProxyStorage` 两种后端骨架。
- 实现存储模式配置装配与运行时选择。
- 定义下载锁抽象接口，支持 `db_advisory` 与 `local_file_lock` 两种实现。
- 预留 `preheat_plan` 数据契约与 Worker 执行入口。
- 预留缓存引用计数与 `pin` 字段接口，供后续淘汰器接入。

完成定义：

- 业务代码通过统一存储接口完成文件读写。
- 在不改业务代码前提下可切换两种存储模式。
- 在多 Worker 并发下载同一模型时可保证单写入、可恢复、可校验。

### 11.7 A7 调度输入契约预留

- 预留 `required_vram_mb`、`estimated_vram_mb`、`vram_estimate_source` 任务字段契约。
- 预留工作流模型依赖解析接口，输出 `required_models: list[str]`。
- 预留 `worker_model_cache` 快照读写接口与上报节流策略。
- 预留调度打分函数接口，支持“资源硬过滤 + 亲和软排序”。

完成定义：

- 显存预估可接入 `static/history/user_override/hybrid` 四种来源。
- 缓存亲和调度具备可用输入并可按状态新鲜度自动降权。

### 11.8 A8 WebApp 工作流映射契约预留

- 预留 WebApp 内嵌工作流存储字段，支持 `workflow_json` 最新快照管理。
- 预留“编辑时析出”能力：仅在管理端进入编辑流程时提取可编辑节点映射。
- 预留“编辑后重建”能力：每次工作流变更后覆盖式全量重建映射。
- 预留单输入节点过滤规则，确保仅单输入节点允许映射与用户编辑。

完成定义：

- 工作流节点 ID 若变化，旧映射判定失效并需重新重建。
- 映射约束清晰，避免多输入节点引入歧义编辑行为。

## 12. 可编码接口清单（阶段 A 落地骨架）

### 12.1 存储网关接口

建议文件位置：

- `shared/storage/gateway.py`

建议类型与签名：

```python
from dataclasses import dataclass
from typing import BinaryIO, Literal, Protocol

StorageKind = Literal["input", "output"]

@dataclass
class StoredObject:
    task_id: str
    filename: str
    storage_mode: str
    absolute_path: str
    download_url: str | None
    size_bytes: int
    sha256: str | None

class StorageGateway(Protocol):
    def save_input(self, task_id: str, filename: str, file_stream: BinaryIO) -> StoredObject: ...
    def get_input_path(self, task_id: str, filename: str) -> str: ...
    def save_output(self, task_id: str, filename: str, local_path: str) -> StoredObject: ...
    def get_output_url(self, task_id: str, filename: str) -> str: ...
    def open_stream(self, task_id: str, filename: str, kind: StorageKind) -> BinaryIO: ...
```

后端实现骨架：

- `shared/storage/shared_mount.py`：`SharedMountStorage(StorageGateway)`
- `shared/storage/master_proxy.py`：`MasterProxyStorage(StorageGateway)`
- `shared/storage/factory.py`：`build_storage_gateway(settings) -> StorageGateway`

### 12.2 下载锁接口

建议文件位置：

- `shared/storage/download_lock.py`

建议类型与签名：

```python
from contextlib import AbstractContextManager
from typing import Protocol

class DownloadLock(Protocol):
    def acquire(self, model_key: str, owner: str, ttl_sec: int) -> bool: ...
    def release(self, model_key: str, owner: str) -> None: ...
    def heartbeat(self, model_key: str, owner: str, ttl_sec: int) -> None: ...
    def recover_expired(self) -> int: ...

class LockGuard(AbstractContextManager["LockGuard"]):
    def __init__(self, lock: DownloadLock, model_key: str, owner: str, ttl_sec: int) -> None: ...
```

实现映射：

- `DbAdvisoryDownloadLock`：默认实现，适配分布式多 Worker
- `LocalFileDownloadLock`：降级实现，仅单机或锁语义可验证环境使用

### 12.3 预热计划数据契约

建议文件位置：

- `master/app/schemas/preheat_plan.py`
- `master/app/services/preheat_analyzer.py`

建议类型与签名：

```python
from dataclasses import dataclass
from datetime import datetime

@dataclass
class PreheatPlan:
    plan_id: str
    model_key: str
    priority: int
    target_selector: dict
    expire_at: datetime
    reason: str

class PreheatAnalyzer:
    def build_plans(self, window_min: int, limit: int) -> list[PreheatPlan]: ...
```

Worker 执行入口：

- `worker/app/runtime/preheat_executor.py`
- `def pull_preheat_plans(worker_id: str, limit: int) -> list[PreheatPlan]`
- `def execute_preheat(plan: PreheatPlan) -> bool`
- `def report_preheat_result(plan_id: str, success: bool, detail: str | None) -> None`

### 12.4 引用计数与 pin 淘汰保护接口

建议文件位置：

- `worker/app/runtime/model_usage_guard.py`
- `worker/app/runtime/cache_evictor.py`

建议类型与签名：

```python
from dataclasses import dataclass

@dataclass
class ModelUsageState:
    model_key: str
    ref_count: int
    pin: bool
    lease_expire_at: float | None

class ModelUsageGuard:
    def acquire_ref(self, model_key: str, task_id: str, lease_sec: int) -> None: ...
    def release_ref(self, model_key: str, task_id: str) -> None: ...
    def recover_leases(self) -> int: ...

class CacheEvictor:
    def select_candidates(self, max_bytes_to_free: int) -> list[str]: ...
    def evict(self, model_key: str) -> bool: ...
```

淘汰前置条件：

- 仅当 `ref_count == 0` 且 `pin is False` 才允许淘汰
- 任务执行路径必须成对调用 `acquire_ref/release_ref`

### 12.5 关键时序（编码约束）

并发下载时序：

1. Worker 解析任务得到 `model_key`
2. 进入 `DownloadLock.acquire`
3. 二次检查本地是否已有且 hash 正确
4. 下载至临时文件并校验 hash
5. 原子重命名到目标路径
6. `DownloadLock.release`

任务执行与淘汰时序：

1. 任务开始前 `ModelUsageGuard.acquire_ref`
2. 执行期间淘汰器跳过 `ref_count > 0` 或 `pin=true` 模型
3. 任务结束后 `ModelUsageGuard.release_ref`
4. 异常退出由 `recover_leases` 修复引用状态

预热时序：

1. Master 周期调用 `PreheatAnalyzer.build_plans`
2. Worker 空闲时拉取计划并执行预热
3. Worker 回传预热结果
4. Master 基于反馈更新后续计划优先级

### 12.6 显存预估与缓存亲和接口

建议文件位置：

- `master/app/services/workflow_model_parser.py`
- `master/app/services/vram_estimator.py`
- `master/app/services/scheduler_scorer.py`
- `master/app/services/worker_cache_state.py`

建议类型与签名：

```python
from dataclasses import dataclass
from typing import Literal

VramEstimateSource = Literal["static_parse", "history", "user_override", "hybrid"]

@dataclass
class TaskResourceSpec:
    task_id: str
    required_models: list[str]
    estimated_vram_mb: int
    required_vram_mb: int | None
    vram_estimate_source: VramEstimateSource

class WorkflowModelParser:
    def parse_required_models(self, workflow_json: dict) -> list[str]: ...

class VramEstimator:
    def estimate(self, workflow_json: dict, required_models: list[str], user_required_vram_mb: int | None) -> TaskResourceSpec: ...

class WorkerCacheStateStore:
    def upsert_heartbeat_snapshot(self, worker_id: str, models: list[str], updated_at_ts: int) -> None: ...
    def get_fresh_models(self, worker_id: str, stale_sec: int) -> list[str]: ...

class SchedulerScorer:
    def score(self, task_spec: TaskResourceSpec, worker_id: str) -> float: ...
```

调度约束：

- 先执行显存与在线状态硬过滤，再执行缓存亲和与负载软排序
- 当缓存快照过期时，`SchedulerScorer` 自动降低亲和权重
- `user_required_vram_mb` 一旦给定，不被历史学习覆盖

### 12.7 调度字段持久化访问接口

建议文件位置：

- `master/app/repositories/task_resource_repo.py`
- `master/app/repositories/worker_cache_repo.py`

建议类型与签名：

```python
from typing import Literal

class TaskResourceRepository:
    def upsert_resource_spec(
        self,
        task_id: str,
        required_models: list[str],
        estimated_vram_mb: int | None,
        required_vram_mb: int | None,
        source: Literal["static_parse", "history", "user_override", "hybrid"],
        workflow_signature: str | None,
    ) -> None: ...

    def get_resource_spec(self, task_id: str) -> dict | None: ...

class WorkerCacheRepository:
    def upsert_cache_item(
        self,
        worker_id: str,
        model_key: str,
        status: str,
        ref_count: int,
        pin: bool,
        updated_at_ts: int,
        source: Literal["heartbeat", "task_report", "preheat"],
    ) -> None: ...

    def list_fresh_cache_items(self, worker_id: str, stale_sec: int) -> list[dict]: ...
```

实现约束：

- `upsert` 必须幂等，避免心跳并发写导致状态回退
- 调度读取默认走“最近快照”，过期数据由调用方降权处理

### 12.8 WebApp 工作流映射接口

建议文件位置：

- `master/app/services/webapp_workflow_store.py`
- `master/app/services/workflow_editable_extractor.py`
- `master/app/services/webapp_mapping_rebuilder.py`

建议类型与签名：

```python
from dataclasses import dataclass

@dataclass
class EditableNodeField:
    webapp_id: str
    nodeId: str | None
    widget_container: str 
    nodeName: str | None
    fieldName: str
    fieldType: str
    fieldValue: str | int | float | bool | None
    description: str | None

class WebappWorkflowStore:
    def save_embedded_workflow(self, webapp_id: str, workflow_json: dict) -> None: ...
    def get_workflow(self, webapp_id: str) -> dict: ...

class WorkflowEditableExtractor:
    def extract_single_input_fields(self, workflow_json: dict) -> list[EditableNodeField]: ...

class WebappMappingRebuilder:
    def rebuild(self, webapp_id: str, workflow_json: dict) -> int: ...

class WorkflowWidgetValueAccessor:
    def read_default(self, node: dict, input_name: str) -> str | int | float | bool | None: ...
    def write_value(self, node: dict, input_name: str, field_value: str | int | float | bool) -> None: ...

class WorkflowOverrideApplier:
    def apply_node_info_list(self, workflow_json: dict, node_info_list: list[dict]) -> dict: ...
```

实现约束：

- 映射重建键为 `webapp_id + nodeId + fieldName`，`node_id` 是节点标识主键
- `extract_single_input_fields` 仅返回单输入节点字段，多输入节点一律过滤
- 每次 `save_embedded_workflow` 后必须触发 `rebuild`
- workflow 变更导致 `nodeId` 改变时，旧映射立即失效并要求重建
- `WorkflowWidgetValueAccessor` 必须同时支持数组型与对象型 `widgets_values` 的读写
- `apply_node_info_list` 在写入前执行类型校验，`COMBO` 值必须命中可选项

## 13. 验收清单

- 目录结构与模块职责符合本设计文档。
- Master/Worker 能在本地与 Docker 两种模式启动。
- 配置加载和校验机制生效，敏感字段不泄漏。
- 日志结构字段完整，支持链路关联。
- 数据库迁移可重复执行且幂等。
- `/healthz`、`/readyz` 语义正确可区分存活与就绪。
- NAS/Samba 场景下 Worker 可直接访问共享目录读写任务文件。
- Master 中转场景下 Worker 不挂载共享目录仍可完成输入输出传输。
- 并发下载模型时不会出现同一 `model_key` 的重复落盘和脏文件可见。
- 淘汰器不会删除 `ref_count>0` 或 `pin=true` 的模型。
- 存在可下发、可执行、可回报的预热计划数据契约。
- 任务可产出 `required_models` 与显存预估来源字段用于调度。
- 显存调度支持用户显式指定并优先于历史或静态估算。
- `worker_model_cache` 状态可增量更新并按新鲜度参与亲和打分。
- `tasks` 与 `worker_model_cache` 增量字段迁移可执行且具备回填方案。
- 历史终态任务可按保留期迁移至 `tasks_archive`，主表查询性能保持稳定。
- `webapp_workflows` 与 `webapp_editable_fields` 表仅维护最新数据并支持覆盖式重建。
- WebApp 工作流重导入后若 `node_id` 变化，旧映射判定失效并需重建后生效。
- 对外可编辑项仅包含单输入节点，避免多输入节点编辑歧义。
- `widgets_values` 数组型与对象型节点都可正确读写默认值与覆盖值。
- `nodeInfoList` 覆盖写入可兼容 `nodeId/nodeName/fieldName/fieldValue/fieldType/description` 并通过类型校验。

## 14. 风险与缓解

- 配置项增长导致维护困难：使用分组配置对象并强制类型校验。
- 数据库迁移冲突：统一迁移提交流程并禁止改历史版本。
- 日志字段不一致：统一日志封装，不允许业务模块直接拼 JSON。
- 本地环境漂移：通过 Compose 固化依赖版本。
- Master 中转导致 I/O 瓶颈：设置并发上限并基于压测结果确定切换阈值。
- 共享目录权限不一致：统一 uid/gid 与挂载权限策略。
- NFS 锁语义不稳定导致重复下载：默认使用数据库 advisory lock 并配合原子重命名。
- 预热计划误判导致无效下载：引入有效期、优先级和反馈闭环，持续修正策略。
- 引用计数泄漏导致无法淘汰：加入租约超时回收和重启一致性扫描。
- 复杂工作流显存预估偏差：引入历史学习与用户显式覆盖双保险。
- 缓存状态滞后导致误调度：基于快照新鲜度降权并设置幂等增量上报。
- 增量字段上线导致迁移窗口变长：采用分批迁移与延迟回填降低锁表风险。
- 归档任务与在线写入竞争锁资源：采用小批量分片迁移与低峰期调度，必要时按 `completed_at` 分段执行。
- 覆盖式更新 workflow 与映射重建不一致：将 workflow 保存与映射重建放入同一事务并加唯一约束兜底。
- `node_id` 变更导致历史映射失效：在提交流程增加映射存在性校验并提示用户重新映射。
- 多输入节点开放编辑导致参数歧义：强制单输入节点过滤并在接口层做硬校验。
- `widgets_values` 容器识别错误导致写入错位：写入前强制校验容器类型并返回节点级错误。

## 15. 阶段 A 完成出口条件

满足以下条件即可进入阶段 B：

- 工程骨架、配置、日志、数据库、健康检查均完成并可运行。
- 三张主表迁移在全新数据库上一次成功。
- 本地 Docker 启动后 Master 健康检查稳定通过。
- 阶段 A 验收清单全部通过。
- 存储抽象层在 `shared_mount` 与 `master_proxy` 两种模式下均可完成基础联通验证。
- 可编码接口清单已完成评审，类名与方法签名可直接进入实现阶段。
- A7 对应数据库增量字段与索引草案已评审，可直接进入迁移实现。
