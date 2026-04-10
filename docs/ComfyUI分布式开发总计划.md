# ComfyUI 局域网分布式服务开发计划

## 1. 计划目标

基于《ComfyUI分布式开发总设计》与《ComfyUI阶段A详细设计》落地可运行、可运维、可扩展的局域网分布式服务，实现以下目标：

- 完成 RunningHub 兼容接口与 WebApp 语义接口双轨支持。
- 完成可编辑节点与 ComfyUI 节点映射层设计与实现。
- 完成 Master-Worker 调度链路与任务状态机闭环。
- 完成 Worker GPU 监测、模型缓存、结果回传与容错重试。
- 完成 Docker 化部署、健康检查、监控指标与基础运维流程。

## 2. 范围与边界

### 2.1 本期范围

- Master API 服务、内部 Worker 接口、调度器模块。
- Worker 执行器、心跳上报、任务拉取、结果上报。
- 数据库模型与迁移：workers、worker_gpus、tasks、tasks_archive、worker_model_cache、webapp_workflows、webapp_editable_fields。
- 模型缓存机制：L1/L2 分层、hash 校验、并发下载锁、淘汰与预热。
- 节点映射机制：`nodeInfoList -> workflow_json` 映射、类型转换、`nodeId + fieldName` 主键约束、节点级校验。
- Docker Compose 基线部署与健康检查。

### 2.2 非本期范围

- 多租户计费、组织级权限体系。
- 跨地域多机房容灾。
- 复杂抢占式调度与强 SLA 保障。

## 3. 总体里程碑

### M1：基础框架可运行

- Master/Worker 工程骨架完成，服务可启动。
- PostgreSQL 连接、基础配置管理、日志框架完成。

### M2：任务链路打通

- 提交任务、调度分配、Worker 执行、结果回传全流程可用。
- 状态机 `pending -> assigned -> running -> completed/failed/cancelled` 可观测。

### M3：兼容接口与缓存能力上线

- RunningHub 双轨接口完成（通用 workflow + webapp/nodeInfoList）。
- 可编辑节点映射层上线（Node Mapping Adapter + 映射配置表）。
- Worker 模型缓存可用，支持缓存亲和调度。

### M4：运维可交付

- Docker 部署与健康检查完成。
- 监控指标、告警基线、故障与回滚流程可执行。

## 4. 分阶段开发任务（WBS）

### 阶段 A：项目初始化与基础设施

- 建立目录结构：`master/`、`worker/`、`shared/`、`deploy/`。
- 配置管理：环境变量加载、配置校验、敏感配置隔离。
- 结构化日志与请求链路 ID（`request_id`、`task_id`）注入。
- 数据库连接、迁移框架、基础表初始化。
- 存储抽象层落地：支持 `shared_mount` 与 `master_proxy` 双模式。

交付物：

- 可启动的 Master/Worker 基础工程。
- 初始数据库迁移脚本。

验收标准：

- 本地 Docker 环境可启动 PostgreSQL + Master + Worker。
- Master 提供 `/healthz`，Worker 能启动并完成注册前置自检。

### 阶段 B：Master 核心能力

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
- 节点映射层：
  - 建立 `nodeId + fieldName` 到 ComfyUI `node_id + input_path` 的映射规则。
  - 实现 `IMAGE/STRING/LIST` 的类型转换与提交前校验。
  - 实现“每个 webapp 仅保留最新 workflow”的覆盖式重建与失效控制。
  - workflow 发生 `node_id` 变化时，旧映射自动失效并重建。
  - 统一输出 `node_errors` 节点级错误信息。
- 内部接口：
  - Worker 注册、心跳、轮询拉取、结果回传。
- 任务状态机实现与错误码规范。

交付物：

- API 路由与契约实现。
- OpenAPI 文档与示例请求。
- 映射配置管理与映射引擎实现文档。

验收标准：

- 核心接口响应结构符合文档约定。
- Worker 能完成注册。
- 幂等提交 `client_request_id` 生效。
- 错误响应包含 `code/message/request_id`。
- 映射失败返回节点级 `node_errors`，可定位到具体 `nodeId:fieldName`。

### 阶段 C：调度器与可靠性

- 调度器事务派单实现（`FOR UPDATE SKIP LOCKED`）。
- Worker 资源选择：GPU 可用显存、负载、在线状态。
- 超时、重试、离线重排、取消语义实现。
- 离线 Worker 过滤与心跳超时下线逻辑联动。
- 任务进度上报与查询聚合。

交付物：

- 调度器服务模块。
- 容错策略配置项（超时、重试、心跳超时）。

验收标准：

- 多 Worker 并发下无重复派单。
- Worker 宕机后任务可回收并重试。
- 任务超时后按策略失败或重试。

### 阶段 D：Worker 执行器与模型缓存

- ComfyUI 执行适配器（通过本机/同节点 Docker 运行的 “ComfyUI WebApp（comfyUI_b）” 对接原生 ComfyUI：创建 WebApp、提交执行、状态轮询、取消与输出文件拉取）。
- GPU 监测模块（pynvml）与心跳上报。
- 模型缓存管理器：
  - `model_key = {type}/{name}:{sha256}`
  - 命中校验、下载校验、原子落盘、advisory lock 去重下载。
  - `LRU + TTL` 淘汰、pinned 保留、热点预热。
- 缓存亲和调度所需缓存元数据上报。

交付物：

- Worker 执行器。
- 模型缓存管理模块与 `worker_model_cache` 数据同步逻辑。

验收标准：

- 重复任务命中缓存，冷启动显著下降。
- 模型 hash 校验失败可阻断并上报。
- 缓存水位达到阈值可触发淘汰回收。

### 阶段 E：部署、监控与运维

- Docker Compose 完整化：Master/Worker/Postgres/可选 Redis。
- 健康检查：`/healthz`、`/readyz`。
- 指标暴露与告警基线：
  - `tasks_pending_total`
  - `task_schedule_latency_seconds`
  - `task_success_ratio`
  - `workers_online_total`
  - `model_cache_hit_ratio`
- 运维流程：扩缩容、drain、滚动升级、回滚、故障处置。

交付物：

- `deploy/` 下可执行部署文件。
- 运维 runbook（启动、升级、回滚、排障）。

验收标准：

- 全链路在 Docker 环境稳定运行。
- 关键指标可采集，故障演练流程可执行。

## 5. 数据与接口实施清单

### 5.1 数据库迁移顺序

1. `workers`、`worker_gpus`、`tasks` 主表。
2. `worker_model_cache` 缓存表与索引。
3. `tasks_archive` 归档表与迁移脚本。
4. `webapp_workflows`、`webapp_editable_fields` 及其唯一索引。
5. 任务查询高频索引与归档保留策略。

### 5.2 接口实施优先级

1. 必做：任务提交/查询/结果下载、Worker 注册心跳拉取结果回传。
2. 必做：WebApp 节点信息、资源上传、WebApp 任务提交。
3. 必做：可编辑节点映射规则、类型校验、`node_id` 变更失效控制、节点错误透传。
4. 增强：任务列表分页、输出聚合接口、节点错误详情透传。

## 6. 测试计划

### 6.1 测试层次

- 单元测试：状态机、调度选择、缓存命中与淘汰策略。
- 集成测试：Master 与 Worker 接口联调、数据库事务正确性。
- 端到端测试：从上传资源到生成结果的完整链路。
- 稳定性测试：多任务并发、Worker 异常、网络抖动、磁盘水位压力。

### 6.2 关键测试用例

- 重复 `client_request_id` 不重复创建任务。
- 两个调度实例并发派单不出现同任务双分配。
- Worker 心跳超时后 running 任务被重排。
- 模型缓存命中率随任务重复执行提升。
- hash 不一致模型文件被拒绝并记录错误。
- `LIST` 字段越界、`IMAGE` 文件缺失、字段不存在时返回可追踪 `node_errors`。
- workflow 导入后若 `node_id` 改变，旧映射自动失效并重建后生效。

## 7. 风险与应对

- 共享存储抖动导致任务延迟：引入本地模型缓存与预热机制。
- 调度并发冲突：采用数据库锁与原子状态迁移。
- 模型版本漂移：强制 `sha256` 标识与校验，禁止隐式覆盖。
- Worker 异构导致表现不一致：加入 Worker 标签与能力声明。
- 运维升级中断任务：执行 drain 再滚动升级。
- 应用模板升级导致字段错写：以 `nodeId + fieldName` 作为稳定键，并对 `node_id` 变化执行失效重建。

## 8. 角色分工建议

- 后端（Master）：接口、状态机、调度器、数据库。
- Worker 端：ComfyUI 适配、GPU 监测、缓存管理、结果上报。
- 运维：容器化、存储挂载、监控告警、发布回滚。
- 测试：接口契约、端到端链路、故障注入与回归。

## 9. 发布准入标准（Go/No-Go）

- P0 接口全部可用，核心路径通过端到端回归。
- 调度、重试、取消、超时、离线重排全部通过验收。
- 模型缓存命中、校验、淘汰逻辑通过稳定性测试。
- 部署与回滚流程完成演练并可复现。
- 监控与日志覆盖核心故障场景，可定位问题根因。
