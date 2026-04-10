# 对外 API 标准清单 v1

## 1. 文档目的

本文档用于梳理 `master` 当前已具备的服务能力，并形成一版可评审的“对外 API 标准清单 v1”，用于后续开放平台、业务系统接入和权限治理评审。

本文档基于当前代码实现整理，重点区分三类接口：

- 推荐对外开放：适合业务方、平台方、前端页面或第三方系统直接调用
- 条件开放：适合管理后台或受控运营侧调用，不建议直接面向普通业务调用方开放
- 不建议开放：仅限 master 与 worker、预热系统、内部存储链路之间调用

## 2. 路由范围

当前 `master` 实际挂载的主要路由分组如下：

- 健康检查：`/healthz`、`/readyz`
- 通用任务：`/api/v1/task*`
- 资源上传：`/api/v1/resource/*`
- WebApp / 鉴权 / 调度：`/api/v1/webapp*`、`/auth/*`、`/scheduler/*`
- Worker 内部接口：`/internal/v1/worker/*`
- Preheat 内部接口：`/internal/v1/preheat/*`

## 3. 统一约定

### 3.1 返回结构

成功返回统一格式：

```json
{
  "code": "OK",
  "message": "ok",
  "request_id": "xxx",
  "data": {}
}
```

失败返回统一格式：

```json
{
  "code": "AUTH_FAILED",
  "message": "authentication required",
  "request_id": "xxx"
}
```

补充说明：

- 所有成功响应带 `code/message/request_id/data`
- 所有失败响应带 `code/message/request_id`
- 部分节点类错误可能额外带 `node_errors`

### 3.2 鉴权与权限

当前对外业务接口主要依赖以下权限：

- `comfy_master:execute`：运行 WebApp、查看已授权任务
- `comfy_master:create`：创建 WebApp
- `comfy_master:modify`：更新 WebApp、发布、取消发布、重建映射
- `comfy_master:delete`：删除 WebApp

### 3.3 对外开放建议分级

- `建议开放`：可直接纳入外部接入清单
- `条件开放`：建议仅面向管理后台、受控租户、白名单系统开放
- `不建议开放`：仅限内网或系统间调用

## 4. 推荐对外开放 API

### 4.1 认证类

| 接口名 | 方法与路径 | 用途 | 入参 | 出参 | 权限 | 是否建议开放 | 风险说明 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 用户登录 | `POST /auth/login` | 建立用户会话，供页面、控制台或开放平台接入 | `user_id`、`username`、`password`、`user_role`、`roles`、`permissions` | `user_id`、`username`、`user_role`、`permissions`、`roles` | 无显式业务权限，登录成功后带会话 | 建议开放 | 当前支持 stub/SSO 两种模式，若公网开放需接入正式身份源，避免继续依赖 stub 密码 |
| 当前用户信息 | `GET /auth/me` | 查询当前登录用户身份、角色和权限 | Cookie / 会话 | `user_id`、`username`、`user_role`、`permissions`、`roles` | 已登录 | 建议开放 | 需确保会话过期、跨域与 Cookie 策略满足接入场景 |
| 用户登出 | `GET /auth/logout` | 清理当前登录态 | `redirect_path` 可选 | `logged_out`、`redirect_path`、`session_id` | 已登录 | 建议开放 | 若接 SSO，需要联动上游统一登出 |

### 4.2 WebApp 查询与运行类

| 接口名 | 方法与路径 | 用途 | 入参 | 出参 | 权限 | 是否建议开放 | 风险说明 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| WebApp 列表 | `GET /webapps` | 查询可管理或可执行的 WebApp 列表 | `scope`、`keyword`、`page`、`page_size` | 分页列表，含 WebApp 基础信息 | `scope=published` 需 `comfy_master:execute`；管理视图需管理权限 | 建议开放 | 建议对外默认仅开放 `scope=published`，避免泄露草稿或他人资产 |
| WebApp 详情 | `GET /webapp/{webapp_id}` | 获取单个 WebApp 的详情、节点映射等 | 路径参数 `webapp_id`，查询参数 `scope` | WebApp 详情 | 同上 | 建议开放 | 建议对外仅允许已发布 WebApp |
| 提交 WebApp 任务 | `POST /webapp/{webapp_id}/task` | 基于已发布 WebApp 提交运行任务 | 路径参数 `webapp_id`；Body：`client_request_id`、`priority`、`nodeInfoList[]` | `task_id`，必要时带 `node_errors` | `comfy_master:execute` | 建议开放 | 这是最核心的对外运行入口；需补充限流、幂等、审计和配额控制 |
| 查询任务结果文件列表 | `GET /task/{task_id}/outputs` | 获取任务输出文件清单及下载地址 | 路径参数 `task_id` | `task_id`、`items[{filename,url}]` | 已登录且具备任务访问权限 | 建议开放 | URL 当前为 master 本地路径风格，若走公网建议加签名或短时下载令牌 |
| 查询任务详情 | `GET /task/{task_id}` | 查询任务状态、进度、错误、输出、归属等 | 路径参数 `task_id` | 任务详情对象 | 已登录且具备任务访问权限 | 建议开放 | 需确认返回内容不暴露内部 worker/GPU 细节给普通租户 |
| 下载输出文件 | `GET /task/{task_id}/output/{filename}` | 下载任务产出文件 | 路径参数 `task_id`、`filename` | 二进制流 | 已登录且具备任务访问权限 | 建议开放 | 需增加文件名白名单、时效控制、下载审计和 CDN/对象存储策略 |
| 取消任务 | `POST /task/{task_id}/cancel` | 取消尚未完成的任务 | 路径参数 `task_id` | 取消结果 | 已登录且具备任务访问权限 | 建议开放 | 需明确 running/cancelling/cancelled 状态机与幂等语义 |
| 任务列表 | `GET /tasks` | 分页查询当前用户任务 | `page`、`page_size`、`status`、`since_days` | 分页任务列表 | 已登录 | 建议开放 | 建议始终按当前用户或租户隔离，不开放全量跨租户检索 |

### 4.3 资源类

| 接口名 | 方法与路径 | 用途 | 入参 | 出参 | 权限 | 是否建议开放 | 风险说明 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 上传资源文件 | `POST /api/v1/resource/upload` | 上传运行所需输入资源文件 | `multipart/form-data`，字段 `file` | 文件存储结果，如文件名、大小、摘要 | 当前代码未显式鉴权 | 条件开放 | 当前实现缺少显式用户鉴权、配额、大小限制、类型白名单；若外放需先补齐安全治理 |

### 4.4 健康检查类

| 接口名 | 方法与路径 | 用途 | 入参 | 出参 | 权限 | 是否建议开放 | 风险说明 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 存活检查 | `GET /healthz` | 检查 master 进程是否存活 | 无 | `{status: ok}` | 无 | 条件开放 | 建议仅给网关、探针、SLB 使用，不建议对公网暴露详细依赖状态 |
| 就绪检查 | `GET /readyz` | 检查数据库和迁移是否就绪 | 无 | `{status: ready}` 或 503 | 无 | 条件开放 | 会暴露依赖就绪状态，建议仅供探针或内网监控使用 |

## 5. 条件开放 API（管理端）

### 5.1 WebApp 资产管理

| 接口名 | 方法与路径 | 用途 | 入参 | 出参 | 权限 | 是否建议开放 | 风险说明 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 创建 WebApp | `POST /webapp` | 创建新的 WebApp | `name`、`description`、`workflow_json`、`tags`、`webapp_id`、`run_mode` | 创建后的 WebApp 信息 | `comfy_master:create` | 条件开放 | 属于资产生产能力，不宜开放给普通调用方 |
| 更新 WebApp | `PUT /webapp/{webapp_id}` | 更新名称、描述、标签、运行档位、节点映射等 | 路径参数 `webapp_id`；Body 支持 `name`、`description`、`workflow_json`、`tags`、`run_mode`、`nodeInfoList` | 更新后的 WebApp 信息 | `comfy_master:modify` | 条件开放 | 涉及工作流变更，需审计和版本控制 |
| 删除 WebApp | `DELETE /webapp/{webapp_id}` | 删除单个 WebApp | 路径参数 `webapp_id` | 删除结果 | `comfy_master:delete` | 条件开放 | 删除具有破坏性，建议引入软删除或二次确认 |
| 批量删除 WebApp | `POST /webapps/batch-delete` | 批量删除多个 WebApp | `webapp_ids[]` | 批量删除结果 | `comfy_master:delete` | 条件开放 | 高危操作，建议只允许后台管理员使用 |
| 重建节点映射 | `POST /webapp/{webapp_id}/rebuild-mapping` | 根据 workflow 重新生成节点映射 | `workflow_json` | 重建后的映射结果 | `comfy_master:modify` | 条件开放 | 容易影响运行兼容性，需灰度验证 |
| 发布 WebApp | `POST /webapp/{webapp_id}/publish` | 将 WebApp 标记为可执行 | 路径参数 `webapp_id` | 发布结果 | `comfy_master:modify` | 条件开放 | 建议串联审核流程，避免草稿误开放 |
| 取消发布 WebApp | `POST /webapp/{webapp_id}/unpublish` | 取消外部可见和可执行状态 | 路径参数 `webapp_id` | 取消发布结果 | `comfy_master:modify` | 条件开放 | 需明确对已提交任务是否有影响 |

### 5.2 调度与节点观测

| 接口名 | 方法与路径 | 用途 | 入参 | 出参 | 权限 | 是否建议开放 | 风险说明 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 调度概览 | `GET /scheduler/overview` | 查看 worker、GPU、近期任务、调度日志、调度指标 | `limit` | `summary`、`workers`、`recent_tasks`、`recent_scheduling_logs`、`generated_at` | 当前代码未显式权限控制 | 条件开放 | 含节点状态、GPU 利用率、调度日志、内部指标，不建议直接面向普通业务系统开放 |

## 6. 不建议对外开放 API

### 6.1 Worker 控制面

| 接口名 | 方法与路径 | 用途 | 入参 | 出参 | 权限 | 是否建议开放 | 风险说明 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| Worker 注册 | `POST /internal/v1/worker/register` | worker 向 master 注册自身信息 | `worker_id`、`hostname`、`ip`、`max_concurrency`、`gpus[]` | 注册结果 | `X-Worker-Token` | 不建议开放 | 属于集群控制协议，若泄露会导致伪造节点接入 |
| Worker 心跳 | `POST /internal/v1/worker/heartbeat` | 上报心跳、GPU、缓存、状态版本 | `worker_id`、`status`、`gpus[]` 等 | 心跳处理结果 | `X-Worker-Token` | 不建议开放 | 会影响节点在线状态与调度结果 |
| Worker 状态全量上报 | `POST /internal/v1/worker/state/report` | 上报完整运行状态 | 运行状态与 GPU 快照 | 上报结果 | `X-Worker-Token` | 不建议开放 | 属于内部同步协议 |
| GPU 状态推送 | `POST /internal/v1/worker/gpu-state/push` | 推送实时 GPU 状态 | `worker_id`、`gpu_state_version`、`gpu_state_timestamp`、`gpus[]` | 是否 accepted | `X-Worker-Token` | 不建议开放 | 会直接影响调度重确认 |
| GPU 同步指标 | `GET /internal/v1/worker/gpu-sync/metrics` | 查看 GPU 同步指标 | 无 | 指标数据 | `X-Worker-Token` | 不建议开放 | 属于内部诊断能力 |
| Worker 拉取任务 | `POST /internal/v1/worker/poll` | worker 向 master 轮询取任务 | `worker_id` | 待执行任务 | `X-Worker-Token` | 不建议开放 | 核心派单协议，不能外放 |
| 派单 ACK | `POST /internal/v1/worker/task/ack` | worker 确认派单接收 | `worker_id`、`items[]` | ACK 结果 | `X-Worker-Token` | 不建议开放 | 直接影响任务状态机 |
| 任务执行回报 | `POST /internal/v1/worker/task/{task_id}/report` | worker 回报任务完成、失败、进度 | `worker_id`、`status`、`outputs`、`error_code`、`error_message` 等 | 回报结果 | `X-Worker-Token` | 不建议开放 | 若伪造调用会污染任务结果 |

### 6.2 预热控制面

| 接口名 | 方法与路径 | 用途 | 入参 | 出参 | 权限 | 是否建议开放 | 风险说明 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 拉取预热计划 | `POST /internal/v1/preheat/pull` | worker 拉取待执行预热计划 | `worker_id`、`limit` | 计划列表 | `X-Worker-Token` | 不建议开放 | 内部资源管理接口 |
| 回报预热结果 | `POST /internal/v1/preheat/report` | 回报预热计划执行结果 | `plan_id`、`success`、`detail` | 回报结果 | `X-Worker-Token` | 不建议开放 | 属于内部优化闭环 |
| 预热报告列表 | `GET /internal/v1/preheat/reports` | 查询预热报告 | `plan_id`、时间范围、分页 | 报告分页结果 | `X-Worker-Token` | 不建议开放 | 面向系统诊断，非业务能力 |
| 预热报告汇总 | `GET /internal/v1/preheat/reports/summary` | 汇总预热执行结果 | `plan_id`、时间范围 | 汇总指标 | `X-Worker-Token` | 不建议开放 | 非业务接口 |

### 6.3 内部文件接口

| 接口名 | 方法与路径 | 用途 | 入参 | 出参 | 权限 | 是否建议开放 | 风险说明 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 内部文件上传 | `POST /internal/file/{task_id}/{filename}` | 按任务上传输入或输出文件 | 路径参数 `task_id`、`filename`，查询参数 `kind`，文件流 | 文件存储结果 | 当前无额外显式业务鉴权 | 不建议开放 | 面向内部链路设计，若外放需重做鉴权与签名机制 |
| 内部文件下载 | `GET /internal/file/{task_id}/{filename}` | 按任务下载输入或输出文件 | 路径参数 `task_id`、`filename`，查询参数 `kind` | 二进制流 | 当前无额外显式业务鉴权 | 不建议开放 | 路径和文件访问面过宽，不适合直接外放 |

## 7. 建议纳入开放平台 v1 的最小集

建议优先开放以下接口，组成一套稳定、收敛、便于治理的 v1 能力：

1. `POST /auth/login`
2. `GET /auth/me`
3. `GET /webapps?scope=published`
4. `GET /webapp/{webapp_id}?scope=published`
5. `POST /resource/upload`
6. `POST /webapp/{webapp_id}/task`
7. `GET /task/{task_id}`
8. `GET /task/{task_id}/outputs`
9. `GET /task/{task_id}/output/{filename}`
10. `POST /task/{task_id}/cancel`
11. `GET /tasks`

## 8. v1 上线前补齐项

在正式对外前，建议补齐以下治理能力：

- 为 `POST /api/v1/task` 明确定位：若保留对外能力，需补齐用户鉴权；若不开放，建议收敛为内部或弃用
- 为 `POST /api/v1/resource/upload` 增加鉴权、租户隔离、大小限制、类型白名单、配额控制、病毒扫描
- 为下载类接口增加签名 URL、限时访问或网关鉴权
- 为运行类接口增加 QPS 限流、并发配额、幂等键规范、调用审计和错误码字典
- 为管理类接口增加操作审计、变更审批、版本回滚和软删除能力
- 为 `/scheduler/overview` 增加权限控制，避免普通用户查看集群运行明细

## 9. 评审结论建议

- `master` 已具备对外提供“WebApp 运行平台”所需的核心能力
- 最适合作为统一对外运行入口的是 `POST /webapp/{webapp_id}/task`
- 管理类接口建议与运行类接口分域、分权限、分网关策略
- Worker、预热、内部文件链路不建议纳入对外 API 范围
- 若要形成正式开放平台版本，建议以“已发布 WebApp + 任务运行/查询 + 文件上传下载”作为第一阶段能力边界
