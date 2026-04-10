# 用户管理服务 API 文档

本文档基于当前项目实现整理，面向“其他应用端对接本权限管理系统”的场景，重点说明认证方式、核心资源接口、权限模型与典型调用流程。

## 1. 服务信息

- 服务基地址：`http://localhost:8081`
- Swagger UI：`http://localhost:8081/swagger-ui.html`
- OpenAPI JSON：`http://localhost:8081/v3/api-docs`
- OpenID Connect 元数据：`http://localhost:8081/.well-known/openid-configuration`
- JWK Set：`http://localhost:8081/oauth2/jwks`

## 2. 对接方式概览

当前项目同时提供两套对接能力：

### 2.1 业务前后端对接：JWT 登录接口

适用于管理后台、业务系统门户、内部工具等“用户名密码登录后调用业务 API”的场景。

- 登录接口：`POST /auth/login`
- 刷新令牌：`POST /auth/refresh`
- 当前用户：`GET /auth/me`
- 登出撤销：`POST /auth/logout`
- 业务接口统一使用：`Authorization: Bearer <access_token>`

### 2.2 应用间对接：OAuth2 / OIDC 授权中心

适用于服务到服务调用、单点登录、第三方应用接入等场景。

- Token 端点：`POST /oauth2/token`
- 授权端点：`GET /oauth2/authorize`
- 用户信息端点：`GET /userinfo`
- OIDC 登出端点：`POST /connect/logout`
- 公钥发现：`/.well-known/openid-configuration`、`/oauth2/jwks`

说明：

- 当系统未配置客户端回调地址时，默认客户端仅支持 `client_credentials`
- 当配置了回调地址后，支持 `authorization_code`、`refresh_token`、`client_credentials`
- 其他应用可通过 JWK Set 拉取公钥并校验由本系统签发的 JWT

## 3. 认证与令牌

### 3.1 统一请求头

除 `/auth/login`、`/auth/refresh`、OAuth2 元数据、Swagger 等公开接口外，其余业务接口均需：

```http
Authorization: Bearer <access_token>
Content-Type: application/json
```

### 3.2 访问令牌中的权限信息

本系统签发的访问令牌中包含用户当前授权信息，主要包括：

- `roles`：实际为权限主体集合，既可能包含角色标识，如 `ROLE_MANAGER`
- 也可能包含细粒度权限标识，如 `user:read`、`permission:update`
- `user_id`
- `username`

对接方如果只需做资源访问控制，建议优先消费权限标识，如：

- `user:create`
- `user:read`
- `role:update`
- `permission:delete`

## 4. 推荐对接流程

### 4.1 管理后台或业务前端

1. 调用 `POST /auth/login` 获取 `token` 与 `refreshToken`
2. 将 `token` 放入 `Authorization` 请求头
3. 页面刷新或令牌过期后调用 `POST /auth/refresh`
4. 退出登录时调用 `POST /auth/logout`

### 4.2 服务到服务调用

1. 在对接应用中配置本系统为 OAuth2 授权服务器
2. 使用客户端凭证模式调用 `POST /oauth2/token`
3. 使用获取到的 `access_token` 调用受保护接口
4. 如需本地验签，读取 `/.well-known/openid-configuration` 和 `/oauth2/jwks`

### 4.3 对接应用同步权限目录

如果其他系统需要复用权限定义，可按以下顺序同步：

1. 调用 `GET /api/rbac/permissions/groups` 获取权限分组
2. 调用 `GET /api/rbac/permissions` 获取权限列表
3. 按 `groupId / groupName / permissionCode / permissionName` 建立本地权限目录

## 5. 通用返回与错误说明

### 5.1 常见成功状态码

- `200 OK`：查询、创建、更新成功
- `204 No Content`：删除或登出成功

### 5.2 常见错误状态码

- `400 Bad Request`：参数不合法、业务校验失败
- `401 Unauthorized`：未登录、令牌无效、刷新令牌失效
- `403 Forbidden`：已登录但权限不足
- `404 Not Found`：资源不存在
- `409 Conflict`：资源关联冲突，当前状态不允许删除
- `500 Internal Server Error`：服务内部错误

### 5.3 错误体示例

全局异常通常返回：

```json
{
  "error": "Forbidden",
  "message": "Access Denied"
}
```

部分业务接口会返回更具体的 `message`，例如：

```json
{
  "message": "该权限仍关联角色：项目管理员、审计员，请先解除这些角色关联后再删除。"
}
```

## 6. 认证接口

### 6.1 用户登录

- 接口：`POST /auth/login`
- 说明：用户名密码登录，返回访问令牌与刷新令牌

请求体：

```json
{
  "username": "root",
  "password": "root123"
}
```

响应体：

```json
{
  "token": "eyJhbGciOiJIUzI1NiJ9...",
  "type": "Bearer",
  "refreshToken": "0f6b7b92-8f65-4e7e-8a99-2c9f7d0a1234",
  "id": "6b0d8c45-0fdd-4d7e-b16a-ff7d8d9f2f31",
  "username": "root",
  "email": "root@example.com",
  "roles": [
    "ROLE_SUPER_ADMIN",
    "user:read",
    "user:create",
    "permission:update"
  ],
  "departmentId": "2f2f9cf0-31d5-4f17-88b2-0876df5d1c56",
  "departmentName": "信息中心"
}
```

### 6.2 获取当前登录用户

- 接口：`GET /auth/me`
- 说明：返回当前访问令牌对应的用户资料

响应特点：

- 返回结构与登录响应基本一致
- `token` 与 `refreshToken` 为空

### 6.3 刷新访问令牌

- 接口：`POST /auth/refresh`
- 说明：刷新令牌采用轮换模式，旧刷新令牌会失效

请求体：

```json
{
  "refreshToken": "0f6b7b92-8f65-4e7e-8a99-2c9f7d0a1234"
}
```

### 6.4 登出

- 接口：`POST /auth/logout`
- 说明：会将 access token 加入黑名单
- 请求头：`Authorization: Bearer <token>`
- 可选请求体：若传入 `refreshToken`，仅撤销该刷新令牌；若不传，则撤销该用户所有未撤销刷新令牌

请求体：

```json
{
  "refreshToken": "0f6b7b92-8f65-4e7e-8a99-2c9f7d0a1234"
}
```

## 7. 用户接口

以下接口统一前缀：`/api/users`

### 7.1 创建用户

- `POST /api/users`
- 所需权限：`user:create`

请求体：

```json
{
  "username": "zhangsan",
  "password": "Passw0rd!",
  "email": "zhangsan@example.com",
  "phoneNumber": "13800000000",
  "departmentId": "2f2f9cf0-31d5-4f17-88b2-0876df5d1c56",
  "roleName": "PROJECT_MANAGER"
}
```

响应体：

```json
{
  "id": "6e9fe04b-6f85-4d10-84b0-7f0854e4f2ff",
  "username": "zhangsan",
  "email": "zhangsan@example.com",
  "phoneNumber": "13800000000",
  "departmentId": "2f2f9cf0-31d5-4f17-88b2-0876df5d1c56",
  "departmentName": "研发部",
  "roles": ["PROJECT_MANAGER"],
  "active": true
}
```

说明：

- `roleName` 实际上传入的是角色编码 `roleCode`

### 7.2 查询全部用户

- `GET /api/users`
- 所需权限之一：`user:read`、`user:read_department`、`project:read_participant`、`task:read_participant`

说明：

- `user:read` 可查看全部用户
- 其他部门级读取权限会按当前用户所属部门过滤

### 7.3 按 ID 查询用户

- `GET /api/users/{id}`

### 7.4 按用户名查询用户

- `GET /api/users/username/{username}`

### 7.5 更新用户

- `PUT /api/users/{id}`
- 所需权限：`user:update`

请求体字段均可选：

```json
{
  "email": "lisi@example.com",
  "phoneNumber": "13900000000",
  "departmentId": "2f2f9cf0-31d5-4f17-88b2-0876df5d1c56",
  "roleName": "AUDITOR",
  "isActive": true
}
```

说明：

- 当前实现异常时会返回 `500`，且响应体可能带 `message` 与 `trace`

### 7.6 删除用户

- `DELETE /api/users/{id}`
- 所需权限：`user:delete`

### 7.7 修改本人密码

- `PUT /api/users/{id}/password`
- 所需权限：已登录
- 约束：管理员或用户本人可修改

请求体：

```json
{
  "password": "NewPassw0rd!"
}
```

### 7.8 管理员重置用户密码

- `PUT /api/users/{id}/reset-password`
- 所需权限：`user:update`

请求体：

```json
{
  "password": "TempPassw0rd!"
}
```

### 7.9 用户搜索

- `GET /api/users/search`
- 支持查询参数：
  - `username`
  - `email`
  - `roleName`
  - `isActive`
  - `createdFrom`
  - `createdTo`

示例：

```http
GET /api/users/search?roleName=PROJECT_MANAGER&isActive=true
```

## 8. 角色与权限接口

以下接口统一前缀：`/api/rbac`

### 8.1 创建角色

- `POST /api/rbac/roles`
- 所需权限：`role:create`

请求体：

```json
{
  "roleCode": "PROJECT_MANAGER",
  "roleName": "项目经理",
  "roleType": "BUSINESS",
  "description": "负责项目级授权与人员协同"
}
```

### 8.2 查询角色列表

- `GET /api/rbac/roles`
- 所需权限：`user:read`

说明：

- 响应中默认过滤掉内置 `SUPER_ADMIN`
- 每个角色会返回其已绑定的权限编码集合 `permissions`

### 8.3 更新角色

- `PUT /api/rbac/roles/{roleCode}`
- 所需权限：`role:update`

请求体：

```json
{
  "roleCode": "PROJECT_MANAGER",
  "roleName": "项目经理",
  "roleType": "BUSINESS",
  "description": "负责项目权限配置"
}
```

说明：

- `roleCode` 只作为路径参数定位，不支持改编码

### 8.4 删除角色

- `DELETE /api/rbac/roles/{roleCode}`
- 所需权限：`role:delete`

说明：

- 删除失败时可能返回 `409 Conflict`

### 8.5 为角色分配权限

- `POST /api/rbac/roles/{roleCode}/permissions`
- 所需权限：`role:update`

请求体：

```json
{
  "permissionName": "project:create"
}
```

说明：

- 字段名虽然叫 `permissionName`，实际传入的是权限编码 `permissionCode`

### 8.6 撤销角色权限

- `DELETE /api/rbac/roles/{roleCode}/permissions/{permissionCode}`
- 所需权限：`role:update`

### 8.7 创建权限

- `POST /api/rbac/permissions`
- 所需权限：`permission:create`

请求体：

```json
{
  "permissionCode": "project:create",
  "permissionName": "创建项目",
  "resourceType": "PROJECT",
  "action": "CREATE",
  "description": "允许创建项目",
  "groupId": "4c610da7-df23-4f43-b7d0-3d3e6d0f2a21"
}
```

说明：

- `groupId` 可不传
- 传 `UNASSIGNED` 或空值视为未分组
- 创建失败会返回：

```json
{
  "message": "Permission with code 'project:create' already exists."
}
```

### 8.8 更新权限

- `PUT /api/rbac/permissions/{permissionCode}`
- 所需权限：`permission:update`

请求体：

```json
{
  "permissionCode": "project:create",
  "permissionName": "创建项目",
  "description": "允许创建项目与初始化基础信息"
}
```

说明：

- 当前实现仅支持更新 `permissionName` 与 `description`

### 8.9 查询权限列表

- `GET /api/rbac/permissions`
- 所需权限：`user:read`

响应体示例：

```json
[
  {
    "permissionCode": "project:create",
    "permissionName": "创建项目",
    "resourceType": "PROJECT",
    "action": "CREATE",
    "description": "允许创建项目",
    "groupId": "4c610da7-df23-4f43-b7d0-3d3e6d0f2a21",
    "groupName": "项目管理",
    "roleCount": 1,
    "roleNames": ["项目经理"]
  }
]
```

### 8.10 删除权限

- `DELETE /api/rbac/permissions/{permissionCode}`
- 所需权限：`permission:delete`

当前约束：

- 若权限仅与 root 对应的 `SUPER_ADMIN` 角色有关联，会自动解除关联后删除
- 若权限仍被其他角色关联，则返回 `409 Conflict`

冲突响应示例：

```json
{
  "message": "该权限仍关联角色：项目管理员、审计员，请先解除这些角色关联后再删除。"
}
```

## 9. 权限分组接口

以下接口统一前缀：`/api/rbac/permissions`

### 9.1 查询权限分组

- `GET /api/rbac/permissions/groups`
- 所需权限：`user:read`

响应体示例：

```json
[
  {
    "groupId": "UNASSIGNED",
    "groupName": "未分组",
    "permissionCount": 3
  },
  {
    "groupId": "4c610da7-df23-4f43-b7d0-3d3e6d0f2a21",
    "groupName": "项目管理",
    "permissionCount": 12
  }
]
```

### 9.2 创建权限分组

- `POST /api/rbac/permissions/groups`
- 所需权限：`permission:update`

请求体：

```json
{
  "groupName": "项目管理"
}
```

### 9.3 重命名权限分组

- `PUT /api/rbac/permissions/groups/{groupId}`
- 所需权限：`permission:update`

请求体：

```json
{
  "groupName": "项目权限"
}
```

### 9.4 删除空权限分组

- `DELETE /api/rbac/permissions/groups/{groupId}`
- 所需权限：`permission:update`

说明：

- 仅允许删除空分组
- 分组下仍存在权限时返回 `409 Conflict`

### 9.5 批量移动权限到分组

- `POST /api/rbac/permissions/group-moves`
- 所需权限：`permission:update`

请求体：

```json
{
  "targetGroupId": "4c610da7-df23-4f43-b7d0-3d3e6d0f2a21",
  "permissionCodes": [
    "project:create",
    "project:update"
  ]
}
```

说明：

- `targetGroupId` 传空或 `UNASSIGNED` 表示移动到未分组

## 10. 部门接口

以下接口统一前缀：`/api/departments`

### 10.1 查询部门列表

- `GET /api/departments`
- 所需权限：已登录

### 10.2 创建部门

- `POST /api/departments`
- 所需权限：`department:create`

请求体：

```json
{
  "departmentName": "研发部",
  "description": "产品研发与技术实现"
}
```

### 10.3 更新部门

- `PUT /api/departments/{id}`
- 所需权限：`department:update`

### 10.4 删除部门

- `DELETE /api/departments/{id}`
- 所需权限：`department:delete`

## 11. 审计接口

以下接口统一前缀：`/api/audits`

### 11.1 分页查询审计日志

- `GET /api/audits`
- 所需权限：`user:read`

支持查询参数：

- `username`
- `action`
- `resourceType`
- `success`
- `userId`
- `from`
- `to`
- `page`
- `size`

示例：

```http
GET /api/audits?action=permission:delete&success=false&page=0&size=20
```

响应体为 Spring Data `Page` 结构，典型字段包括：

- `content`
- `totalElements`
- `totalPages`
- `size`
- `number`

### 11.2 获取审计筛选项

- `GET /api/audits/facets`
- 所需权限：`user:read`

响应体：

```json
{
  "usernames": ["root", "zhangsan"],
  "actions": ["user:create", "permission:delete"],
  "resourceTypes": ["User", "Permission"]
}
```

## 12. OAuth2 / OIDC 接口

### 12.1 客户端凭证模式获取令牌

- `POST /oauth2/token`
- 认证方式：`client_secret_basic`
- 请求头：`Authorization: Basic <base64(clientId:clientSecret)>`
- 请求体：`application/x-www-form-urlencoded`

示例：

```http
POST /oauth2/token
Authorization: Basic <base64(clientId:clientSecret)>
Content-Type: application/x-www-form-urlencoded

grant_type=client_credentials&scope=profile
```

### 12.2 授权码模式

当系统已配置客户端回调地址时，可使用：

- 授权端点：`GET /oauth2/authorize`
- Token 端点：`POST /oauth2/token`
- 回调地址：由客户端配置决定

### 12.3 第三方登录

项目已预留第三方 OAuth2 登录接入能力：

- 登录入口：`GET /oauth2/authorization/{registrationId}`
- 默认回调：`/login/oauth2/code/{registrationId}`

说明：

- 第三方登录成功后，系统会返回与 `/auth/login` 同结构的 `JwtResponse`

## 13. 对接建议

### 13.1 其他应用接入权限控制

建议最少同步以下数据：

- 角色：`GET /api/rbac/roles`
- 权限分组：`GET /api/rbac/permissions/groups`
- 权限目录：`GET /api/rbac/permissions`

建议本地保存字段：

- `roleCode`
- `roleName`
- `permissionCode`
- `permissionName`
- `resourceType`
- `action`
- `groupId`
- `groupName`

### 13.2 其他应用只做统一认证

如果外部应用只需要认证而不直接调用业务管理接口，建议优先使用 OAuth2 / OIDC：

- 通过 `/.well-known/openid-configuration` 自动发现端点
- 通过 `/oauth2/jwks` 校验 JWT
- 根据 access token 内的权限声明做本地授权

### 13.3 权限编码设计建议

当前系统权限编码已采用较稳定的资源动作格式，推荐外部应用沿用：

- `user:create`
- `user:read`
- `role:update`
- `project:create`
- `permission:delete`

这样可以避免不同系统之间权限语义不一致。
