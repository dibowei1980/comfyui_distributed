# ComfyUI Master-Worker 统一认证与权限改造实施文档

## 1. 文档目标

本文用于指导当前 `master-worker` 系统补齐“统一登录、权限控制、资源隔离、已发布 WebApp 共享执行”能力，并与现有统一用户权限管理体系完成对接。

本次改造目标如下：

- 对接统一认证服务，用户通过 SSO 登录进入 ComfyUI Master 管理与执行页面。
- 基于 `comfy_master` 权限组控制 WebApp 的创建、执行、编辑、删除能力。
- 保持不同用户创建的 WebApp 相互隔离。
- 支持“已发布 WebApp”被所有具备执行权限的用户使用。
- 为后续审计、运维和扩展授权策略保留清晰接口。

## 2. 外部依赖与约束

### 2.1 SSO 对接约束

依据 `d:\work\devlope\生产协同系统\SSO-service\docs\SSO_API文档.md`，本系统应按以下方式接入：

- 登录入口：`GET /sso/login`
- 登录回调：SSO 完成 OAuth2/OIDC 授权码流程后，跳转回业务系统 `redirect_uri`
- 一次性授权码换会话：`POST /sso/token`
- 会话校验：
  - 浏览器态：`GET /sso/validate`
  - 服务端：`GET /api/sso/session/{sessionId}`
- 登出：
  - 浏览器页：`GET /sso/logout`
  - API：`POST /api/sso/logout`
- 权限获取方式：
  - 优先从 Token 或 Session 中解析 `roles/permissions`
  - 若返回信息不完整，则再调用 `GET http://localhost:8081/auth/me`

对 ComfyUI Master 的直接约束如下：

- 必须以配置驱动方式保存 `client_id`、`client_secret`、`redirect_uri`。
- 不应自行保存账号密码，只接收 SSO 回传的会话与用户身份。
- 应尽量复用 SSO 的会话态，不重复实现认证中心。

### 2.2 权限模型约束

依据 `d:\work\devlope\生产协同系统\user-management-service\docs\权限说明-2026-03-28.md` 中 `comfy_master` 分组，当前明确可用的权限标识如下：

| 权限标识 | 说明 |
| --- | --- |
| `comfy_master:create` | 创建 WebApp |
| `comfy_master:modify` | 编辑 WebApp |
| `comfy_master:delete` | 删除 WebApp |
| `comfy_master:execute` | 执行 WebApp |

注意：

- 当前权限定义中没有单独的 `read` 权限。
- 因此，列表与详情读取需要依附于“管理行为”或“执行行为”进行授权。
- 推荐将“查看自己创建的 WebApp”视为其管理能力的自然组成部分，将“查看已发布 WebApp”视为执行能力的自然组成部分。

## 3. 当前系统现状

### 3.1 已具备能力

当前仓库中，WebApp 多用户隔离已经具备初始基础：

- `master/app/models/entities.py`
  - `WebappWorkflow` 已包含 `owner_user_id`、`owner_username`
- `master/app/repositories/webapp_repo.py`
  - 已支持按 `owner_user_id` 过滤 WebApp 查询与删除
- `master/app/services/webapp_service.py`
  - 已在创建、更新时写入归属人
- `master/app/api/v1/webapp.py`
  - 已对 WebApp 的创建、编辑、删除、执行使用 `UserPrincipal`
  - 已存在 `/auth/login`、`/auth/me`、`/webapp/login-page`、`/webapp/manage-page`
- `master/app/core/auth.py`
  - 已提供 `UserPrincipal`、`require_user_principal`、外部 verifier 预留点

### 3.2 当前缺口

当前实现仍属于“本地头信息注入 + 伪登录”模式，距离统一用户权限管理落地还缺少以下能力：

1. 未真正接入 SSO 登录流程  
   当前用户身份主要来自 `x-user-id`、`x-user-name`、`x-user-role`、`x-user-token` 请求头。

2. 未建立权限判定层  
   现有逻辑只区分 `admin / superadmin` 与普通用户，没有消费 `comfy_master:*` 权限标识。

3. 未支持 WebApp 发布态  
   目前 WebApp 只有“归属用户”语义，没有“已发布后允许他人执行”的状态。

4. 任务缺少提交人审计字段  
   `Task` 目前没有独立记录提交用户，后续无法稳定支撑审计、追责和权限追踪。

5. 页面仍是本地演示登录页  
   现有登录页并非统一认证入口，无法满足正式生产环境。

## 4. 目标方案总览

### 4.1 目标架构

```text
浏览器
  -> ComfyUI Master 前端页面
  -> ComfyUI Master 认证入口
  -> SSO Gateway
  -> UPM / 用户权限管理

ComfyUI Master
  -> 校验 SSO Session
  -> 拉取用户身份、角色、权限
  -> 本地构造 UserPrincipal
  -> 路由级权限拦截
  -> WebApp/Task 资源级访问控制
```

### 4.2 核心设计原则

- 认证与权限分离：认证交给 SSO，授权由 Master 基于权限码执行。
- 先做最小可落地闭环：先覆盖 WebApp 创建、编辑、删除、执行四类行为。
- 所有资源访问同时满足“身份合法 + 权限合法 + 资源范围合法”。
- 已发布 WebApp 只开放执行，不默认开放编辑与删除。
- 管理能力优先使用精确权限码，不依赖角色名硬编码。
- 超管角色仅作为兜底旁路，不能替代权限模型本身。

## 5. 权限与资源规则设计

### 5.1 用户身份模型

建议将 `UserPrincipal` 扩展为：

| 字段 | 说明 |
| --- | --- |
| `user_id` | 用户唯一标识 |
| `username` | 用户名 |
| `display_name` | 展示名称，可选 |
| `roles` | 角色集合 |
| `permissions` | 权限标识集合 |
| `session_id` | SSO 会话标识 |
| `access_token` | 如有需要，保存短期访问令牌 |
| `department_id` | 部门标识，可选 |
| `department_name` | 部门名称，可选 |
| `auth_source` | `sso` / `local_stub` |

建议保留以下辅助方法：

- `has_permission(code: str) -> bool`
- `has_any_permission(*codes: str) -> bool`
- `is_super_admin -> bool`

### 5.2 WebApp 资源状态模型

建议在 `webapp_workflows` 表中新增发布相关字段：

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `is_published` | bool | 是否已发布 |
| `published_at` | datetime nullable | 发布时间 |
| `published_by_user_id` | varchar nullable | 发布人 |
| `published_by_username` | varchar nullable | 发布人名称 |

语义说明：

- 未发布 WebApp：仅归属用户本人和超管可见、可编辑、可删除、可执行。
- 已发布 WebApp：
  - 归属用户仍可编辑、删除、取消发布。
  - 其他用户仅在具备 `comfy_master:execute` 时可查看并执行。
  - 其他用户默认不可编辑、不可删除。

### 5.3 任务审计模型

建议在 `tasks` 表新增以下字段：

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `submitted_by_user_id` | varchar nullable | 提交用户 ID |
| `submitted_by_username` | varchar nullable | 提交用户名 |
| `submitted_by_permissions` | jsonb nullable | 提交时权限快照，可选 |

这样可以满足：

- 回溯是谁执行了某个 WebApp
- 审计“用户当时是否具备执行权限”
- 后续扩展任务查询过滤策略

### 5.4 路由权限矩阵

建议采用如下权限矩阵：

| 场景 | 接口/页面 | 权限要求 | 资源范围要求 |
| --- | --- | --- | --- |
| 登录系统 | `/api/v1/auth/sso/*` | 无 | 无 |
| 查看我的 WebApp 列表 | `GET /api/v1/webapps?scope=mine` | `create/modify/delete` 任一，或该用户已有 WebApp | 仅本人 |
| 查看已发布 WebApp 列表 | `GET /api/v1/webapps?scope=published` | `comfy_master:execute` | `is_published=true` |
| 创建 WebApp | `POST /api/v1/webapp` | `comfy_master:create` | 归属本人 |
| 编辑 WebApp | `PUT /api/v1/webapp/{id}` | `comfy_master:modify` | 本人拥有或超管 |
| 重建映射 | `POST /api/v1/webapp/{id}/rebuild-mapping` | `comfy_master:modify` | 本人拥有或超管 |
| 删除 WebApp | `DELETE /api/v1/webapp/{id}` | `comfy_master:delete` | 本人拥有或超管 |
| 批量删除 | `POST /api/v1/webapps/batch-delete` | `comfy_master:delete` | 仅删除本人拥有或超管可管理资源 |
| 执行私有 WebApp | `POST /api/v1/webapp/{id}/task` | `comfy_master:execute` | 本人拥有或超管 |
| 执行已发布 WebApp | `POST /api/v1/webapp/{id}/task` | `comfy_master:execute` | `is_published=true` |
| 发布 WebApp | `POST /api/v1/webapp/{id}/publish` | `comfy_master:modify` | 本人拥有或超管 |
| 取消发布 WebApp | `POST /api/v1/webapp/{id}/unpublish` | `comfy_master:modify` | 本人拥有或超管 |

说明：

- “查看我的 WebApp”由于缺少 read 权限，建议由管理权限派生。
- 若后续统一权限系统补充 `comfy_master:read`，则可平滑切换为显式读取权限。

## 6. 认证对接方案

### 6.1 登录流程

推荐采用“Master 作为业务客户端，浏览器重定向到 SSO”的方式：

1. 用户访问 `/api/v1/webapp/manage-page`
2. 若本地不存在有效业务会话，则 302 到 `/api/v1/auth/sso/login`
3. Master 再 302 到 SSO Gateway `/sso/login?client_id=comfy_master&redirect_uri={master_callback}`
4. 用户在统一认证中心完成登录
5. SSO 回跳 Master 回调地址，携带一次性授权码
6. Master 服务端调用 `POST /sso/token`
7. Master 获取 `session_id` 与用户基本信息
8. Master 根据返回 Token/Session 或调用 UPM `GET /auth/me` 获取权限集合
9. Master 在本地写入安全 Cookie，建立业务态会话
10. 浏览器跳转到 `/api/v1/webapp/manage-page`

### 6.2 会话校验流程

每次业务请求进入 Master 时：

1. 从安全 Cookie 中读取 `session_id`
2. 若本地缓存未命中或即将过期，则调用 `GET /api/sso/session/{sessionId}`
3. 校验客户端凭证 `X-Client-Id`、`X-Client-Secret`
4. 若会话有效，则解析用户身份、角色、权限
5. 构造 `UserPrincipal`
6. 在依赖注入中完成认证与权限校验

推荐策略：

- Master 本地保留短 TTL 用户缓存，例如 1 至 5 分钟。
- 失效后重新向 SSO/UPM 拉取，避免每个请求都访问远端。
- 以 SSO 会话失效作为唯一登录状态判定依据。

### 6.3 登出流程

建议实现：

- `GET /api/v1/auth/logout`
  - 清理 Master 本地 Cookie
  - 可选调用 SSO `GET /sso/logout?client_id=comfy_master&redirect_uri=...`
- 若需要单点登出联动，再接入 SSO 客户端登出回调注册能力

## 7. 代码改造设计

### 7.1 配置层

建议在 `shared/config/settings.py` 新增配置组：

```env
SSO_BASE_URL=http://localhost:8080
SSO_CLIENT_ID=comfy_master
SSO_CLIENT_SECRET=***
SSO_LOGIN_PATH=/sso/login
SSO_TOKEN_PATH=/sso/token
SSO_SESSION_PATH=/api/sso/session
AUTH_COOKIE_NAME=COMFY_MASTER_SESSION
AUTH_COOKIE_SECURE=false
AUTH_CACHE_TTL_SEC=300
AUTH_SUPER_ADMIN_ROLES=ROLE_SUPER_ADMIN
```

目标：

- 所有外部地址、客户端凭证、Cookie 策略、缓存 TTL 均通过配置管理。
- 保持本地环境与生产环境切换简单。

### 7.2 认证核心层

建议新增或重构以下模块：

| 文件 | 作用 |
| --- | --- |
| `master/app/core/auth.py` | `UserPrincipal`、权限判定依赖、通用鉴权入口 |
| `master/app/core/sso_client.py` | 调用 SSO Gateway 获取会话 |
| `master/app/core/upm_client.py` | 调用 UPM `/auth/me` 获取完整权限 |
| `master/app/core/auth_session.py` | 业务态 Cookie 编码、签名、续期 |
| `master/app/core/permission.py` | `require_permission`、`require_any_permission` |

推荐依赖接口：

- `require_authenticated_user`
- `require_permission("comfy_master:create")`
- `require_permission("comfy_master:modify")`
- `require_permission("comfy_master:delete")`
- `require_permission("comfy_master:execute")`

### 7.3 API 路由层

建议将当前 `webapp.py` 中的临时登录逻辑拆分为独立认证路由，例如：

| 路由 | 作用 |
| --- | --- |
| `GET /api/v1/auth/sso/login` | 发起统一登录 |
| `GET /api/v1/auth/sso/callback` | 处理回调 |
| `GET /api/v1/auth/me` | 获取当前登录用户 |
| `GET /api/v1/auth/logout` | 退出登录 |

对现有 WebApp 路由改造如下：

- `POST /api/v1/webapp` 增加 `comfy_master:create` 校验
- `PUT /api/v1/webapp/{id}` 增加 `comfy_master:modify` 校验
- `DELETE /api/v1/webapp/{id}` 和批量删除增加 `comfy_master:delete` 校验
- `POST /api/v1/webapp/{id}/task` 增加 `comfy_master:execute` 校验
- 增加：
  - `POST /api/v1/webapp/{id}/publish`
  - `POST /api/v1/webapp/{id}/unpublish`
  - `GET /api/v1/webapps?scope=published`

### 7.4 数据层

建议改造以下实体与仓储：

1. `WebappWorkflow`
   - 新增发布字段
   - 查询时支持：
     - `owner_user_id`
     - `published_only`
     - `accessible_for_execute`

2. `Task`
   - 新增提交用户字段

3. `WebappRepository`
   - 增加“获取用户可执行 WebApp”的查询接口
   - 增加“发布/取消发布”的更新接口
   - 批量删除时仍按拥有者过滤

4. `TaskService`
   - 提交任务时先判断：
     - 是否本人拥有
     - 或是否已发布且当前用户具备执行权限
   - 写入任务提交者审计信息

### 7.5 前端页面层

现有 `/webapp/login-page` 与 `/webapp/manage-page` 需要从“本地演示”切换为“真实统一登录”模式：

- 登录页只保留“前往统一登录”按钮，不再输入手工用户头
- 管理页进入时先调用 `/api/v1/auth/me`
- 根据权限动态控制按钮显隐：
  - 无 `create` 权限，不显示创建按钮
  - 无 `modify` 权限，不显示编辑/发布按钮
  - 无 `delete` 权限，不显示删除按钮
  - 无 `execute` 权限，不显示执行入口
- 列表增加“发布状态”列
- 列表筛选增加：
  - `mine`
  - `published`
  - `all`（仅超管）

## 8. 数据库迁移建议

建议新增一版迁移，例如：

```text
migrations/versions/202603310001_stage_g_sso_rbac.py
```

迁移内容建议包括：

1. `webapp_workflows`
   - 增加 `is_published`
   - 增加 `published_at`
   - 增加 `published_by_user_id`
   - 增加 `published_by_username`
   - 增加与发布态相关索引

2. `tasks`
   - 增加 `submitted_by_user_id`
   - 增加 `submitted_by_username`
   - 可选增加 `submitted_by_permissions`

3. 历史数据回填
   - 所有历史 WebApp 默认 `is_published=false`
   - 历史任务提交人字段为空，允许兼容

## 9. 分阶段实施计划

### 9.1 第一阶段：认证接通

目标：

- 完成 SSO 登录、回调、退出
- 在 Master 中稳定获得 `UserPrincipal`

输出：

- 新配置项
- SSO/UPM 客户端
- 认证路由
- 安全 Cookie

### 9.2 第二阶段：权限判定落地

目标：

- 在 WebApp 创建、编辑、删除、执行接口上增加权限依赖
- 管理页根据权限动态裁剪操作入口

输出：

- 权限依赖组件
- 路由级鉴权
- 页面按钮显隐

### 9.3 第三阶段：发布态与共享执行

目标：

- 支持 WebApp 发布/取消发布
- 支持“已发布 WebApp 可被有执行权限用户执行”

输出：

- 表结构升级
- 发布接口
- 可执行资源查询与访问控制

### 9.4 第四阶段：审计与稳定性

目标：

- 任务提交人审计
- 会话缓存与失效恢复
- 错误码与监控补齐

输出：

- 审计字段
- 认证日志
- 权限拒绝日志

## 10. 错误码与返回语义建议

建议补充统一错误码：

| 错误码 | 场景 |
| --- | --- |
| `AUTH_UNAUTHORIZED` | 未登录或会话失效 |
| `AUTH_SESSION_INVALID` | SSO Session 不存在或已过期 |
| `AUTH_PERMISSION_DENIED` | 缺少权限标识 |
| `WEBAPP_FORBIDDEN` | 资源存在但当前用户无权访问 |
| `WEBAPP_NOT_PUBLISHED` | 非所有者尝试访问未发布 WebApp |
| `SSO_UPSTREAM_ERROR` | SSO 服务异常 |
| `UPM_UPSTREAM_ERROR` | UPM 服务异常 |

推荐 HTTP 状态：

- `401`：未认证
- `403`：已认证但无权限
- `404`：资源不可见时对普通用户可返回 404，减少信息泄露

## 11. 验收标准

满足以下条件即可认为本次改造完成：

### 11.1 认证验收

- 未登录用户访问管理页会跳转统一登录
- 登录成功后可在 Master 获取当前用户身份
- SSO 会话过期后，Master 自动拒绝业务请求并重新引导登录

### 11.2 权限验收

- 无 `comfy_master:create` 权限时不能创建 WebApp
- 无 `comfy_master:modify` 权限时不能编辑或发布 WebApp
- 无 `comfy_master:delete` 权限时不能删除 WebApp
- 无 `comfy_master:execute` 权限时不能执行 WebApp，也不能看到已发布执行入口

### 11.3 资源隔离验收

- 用户 A 看不到用户 B 未发布的 WebApp
- 用户 A 不能编辑、删除用户 B 的 WebApp
- 用户 B 将 WebApp 发布后，用户 A 在具备执行权限时可以执行，但仍不可编辑

### 11.4 审计验收

- 每个任务可追踪到提交用户
- 权限拒绝与会话失效具备结构化日志

## 12. 风险与注意事项

- SSO 返回的 Session 信息若不直接带权限集合，必须补调 UPM，不能只依赖当前 `user_role`
- 不要继续使用前端透传 `x-user-*` 作为正式鉴权方式
- Cookie 必须签名，生产环境必须开启 `HttpOnly`、`Secure`、`SameSite`
- 发布态只开放执行，不开放编辑，否则会破坏资源隔离
- 批量删除必须逐条按资源所有权过滤，不能只看请求权限
- 若后续需要更细粒度共享，建议再扩展 ACL 表，而不是在当前阶段提前复杂化

## 13. 推荐落地文件清单

建议优先改造以下文件：

- `shared/config/settings.py`
- `master/app/core/auth.py`
- `master/app/api/v1/webapp.py`
- `master/app/services/webapp_service.py`
- `master/app/services/task_service.py`
- `master/app/repositories/webapp_repo.py`
- `master/app/models/entities.py`
- `master/app/schemas/api_v1.py`
- `master/tests/test_stage_b_api.py`
- `migrations/versions/202603310001_stage_g_sso_rbac.py`

建议新增文件：

- `master/app/api/v1/auth.py`
- `master/app/core/sso_client.py`
- `master/app/core/upm_client.py`
- `master/app/core/auth_session.py`
- `master/app/core/permission.py`

## 14. 结论

当前系统已经完成了“按用户隔离 WebApp”的第一步，但仍缺少真正可上线的统一认证与权限控制能力。建议按“先接通 SSO，再补权限判定，再增加发布态共享执行，最后补审计”的顺序实施。这样可以最大化复用现有 WebApp 管理能力，同时以最小改造成本满足生产环境对统一登录、权限边界和资源隔离的要求。
