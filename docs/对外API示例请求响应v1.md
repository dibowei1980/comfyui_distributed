# 对外 API 示例请求/响应 v1

## 1. 文档说明

本文档基于当前 `master` 已实现接口整理，给出开放平台 v1 推荐开放接口的典型请求与响应示例，供评审、联调和网关接入使用。

说明：

- 示例以当前实现为准，字段命名尽量贴近真实返回
- 成功响应统一使用 `code/message/request_id/data`
- 失败响应统一使用 `code/message/request_id`
- `request_id` 为示例值
- 文档中的鉴权方式分为 Cookie 会话和 Header 身份透传两类，正式外放时建议统一收敛为网关鉴权方案

## 2. 统一响应格式

### 2.1 成功响应

```json
{
  "code": "OK",
  "message": "ok",
  "request_id": "req-demo-001",
  "data": {}
}
```

### 2.2 失败响应

```json
{
  "code": "AUTH_FAILED",
  "message": "authentication required",
  "request_id": "req-demo-002"
}
```

### 2.3 节点映射错误响应

```json
{
  "code": "VALIDATION_ERROR",
  "message": "node mapping failed",
  "request_id": "req-demo-003",
  "node_errors": {
    "12": [
      "prompt is required"
    ]
  }
}
```

## 3. 认证类接口

### 3.1 登录

**接口**

```http
POST /auth/login
Content-Type: application/json
```

**请求示例**

```json
{
  "user_id": "u1001",
  "username": "alice",
  "password": "demo-password",
  "user_role": "user",
  "roles": ["user"],
  "permissions": ["comfy_master:execute"]
}
```

**成功响应示例**

```json
{
  "code": "OK",
  "message": "ok",
  "request_id": "req-login-001",
  "data": {
    "user_id": "u1001",
    "username": "alice",
    "user_role": "user",
    "permissions": ["comfy_master:execute"],
    "roles": ["user"]
  }
}
```

**失败响应示例**

```json
{
  "code": "AUTH_FAILED",
  "message": "用户名或密码错误",
  "request_id": "req-login-002"
}
```

### 3.2 当前用户信息

**接口**

```http
GET /auth/me
Cookie: comfy_master_session=...
```

**成功响应示例**

```json
{
  "code": "OK",
  "message": "ok",
  "request_id": "req-me-001",
  "data": {
    "user_id": "u1001",
    "username": "alice",
    "user_role": "user",
    "permissions": ["comfy_master:execute"],
    "roles": ["user"]
  }
}
```

### 3.3 登出

**接口**

```http
GET /auth/logout?redirect_path=/api/v1/webapp/login-page
Cookie: comfy_master_session=...
```

**成功响应示例**

```json
{
  "code": "OK",
  "message": "ok",
  "request_id": "req-logout-001",
  "data": {
    "logged_out": true,
    "redirect_path": "/api/v1/webapp/login-page",
    "session_id": "sess-123456"
  }
}
```

## 4. WebApp 查询类接口

### 4.1 获取 WebApp 列表

**接口**

```http
GET /webapps?scope=published&page=1&page_size=20&keyword=sdxl
Cookie: comfy_master_session=...
```

**成功响应示例**

```json
{
  "code": "OK",
  "message": "ok",
  "request_id": "req-webapps-001",
  "data": {
    "page": 1,
    "page_size": 20,
    "total": 1,
    "items": [
      {
        "webapp_id": "wa-sdxl-demo",
        "name": "SDXL 文生图",
        "description": "基础文生图工作流",
        "tags": ["sdxl", "text2image"],
        "owner_user_id": "u-admin",
        "owner_username": "admin",
        "created_by": "u-admin",
        "is_published": true,
        "published_at": "2026-04-08T10:20:30+08:00",
        "published_by_user_id": "u-admin",
        "published_by_username": "admin",
        "run_mode": "16g",
        "updated_at": "2026-04-08T10:18:00+08:00"
      }
    ]
  }
}
```

### 4.2 获取 WebApp 详情

**接口**

```http
GET /webapp/wa-sdxl-demo?scope=published
Cookie: comfy_master_session=...
```

**成功响应示例**

```json
{
  "code": "OK",
  "message": "ok",
  "request_id": "req-webapp-detail-001",
  "data": {
    "webapp_id": "wa-sdxl-demo",
    "name": "SDXL 文生图",
    "description": "基础文生图工作流",
    "workflow_json": {
      "nodes": []
    },
    "tags": ["sdxl", "text2image"],
    "owner_user_id": "u-admin",
    "owner_username": "admin",
    "is_published": true,
    "published_at": "2026-04-08T10:20:30+08:00",
    "published_by_user_id": "u-admin",
    "published_by_username": "admin",
    "run_mode": "16g",
    "created_at": "2026-04-08T10:00:00+08:00",
    "updated_at": "2026-04-08T10:18:00+08:00",
    "nodeInfoList": [
      {
        "nodeId": "12",
        "nodeName": "Prompt",
        "fieldName": "text",
        "fieldType": "string",
        "fieldValue": null,
        "displayName": "提示词",
        "description": "输入文生图提示词",
        "required": true,
        "editable": true
      }
    ]
  }
}
```

**失败响应示例**

```json
{
  "code": "RESOURCE_NOT_FOUND",
  "message": "webapp wa-not-exists not found",
  "request_id": "req-webapp-detail-404"
}
```

## 5. 资源上传接口

### 5.1 上传输入资源

**接口**

```http
POST /api/v1/resource/upload
Content-Type: multipart/form-data
```

**请求示例**

```bash
curl -X POST "http://master.example.com/api/v1/resource/upload" \
  -H "Cookie: comfy_master_session=..." \
  -F "file=@input.png"
```

**成功响应示例**

```json
{
  "code": "OK",
  "message": "ok",
  "request_id": "req-upload-001",
  "data": {
    "fileName": "4fd8ad14-31ce-4ad8-9c7c-8c4b7f66a53d.png",
    "fileType": "IMAGE",
    "sizeBytes": 245612,
    "sha256": "0c6ef5c5af5c7f6c20dfb7d7d8601d4f4956d89c2d9f6f4f9a1a8c3412345678"
  }
}
```

**失败响应示例**

```json
{
  "code": "VALIDATION_ERROR",
  "message": "file extension not allowed",
  "request_id": "req-upload-002"
}
```

## 6. 运行类接口

### 6.1 提交 WebApp 任务

**接口**

```http
POST /webapp/wa-sdxl-demo/task
Content-Type: application/json
Cookie: comfy_master_session=...
```

**请求示例**

```json
{
  "client_request_id": "cli-20260408-0001",
  "priority": 10,
  "nodeInfoList": [
    {
      "nodeId": "12",
      "nodeName": "Prompt",
      "fieldName": "text",
      "fieldType": "string",
      "fieldValue": "a cat sitting on the moon",
      "displayName": "提示词",
      "required": true,
      "editable": true
    },
    {
      "nodeId": "35",
      "nodeName": "NegativePrompt",
      "fieldName": "text",
      "fieldType": "string",
      "fieldValue": "low quality, blurry"
    }
  ]
}
```

**成功响应示例**

```json
{
  "code": "OK",
  "message": "ok",
  "request_id": "req-submit-001",
  "data": {
    "task_id": "10001"
  }
}
```

**幂等重放响应示例**

```json
{
  "code": "OK",
  "message": "idempotent replay",
  "request_id": "req-submit-002",
  "data": {
    "task_id": "10001"
  }
}
```

**节点校验失败示例**

```json
{
  "code": "VALIDATION_ERROR",
  "message": "node mapping failed",
  "request_id": "req-submit-003",
  "node_errors": {
    "12": ["text is required"]
  }
}
```

### 6.2 查询任务详情

**接口**

```http
GET /task/10001
Cookie: comfy_master_session=...
```

**成功响应示例**

```json
{
  "code": "OK",
  "message": "ok",
  "request_id": "req-task-001",
  "data": {
    "task_id": "10001",
    "webapp_id": "wa-sdxl-demo",
    "webapp_name": "SDXL 文生图",
    "status": "running",
    "progress": 45,
    "outputs": [],
    "failedReason": null,
    "error_code": null,
    "error_message": null,
    "node_errors": null,
    "nodeInfoList": [
      {
        "nodeId": "12",
        "fieldName": "text",
        "fieldType": "string",
        "fieldValue": "a cat sitting on the moon"
      }
    ],
    "worker_id": "worker-a100-01"
  }
}
```

**失败响应示例**

```json
{
  "code": "TASK_NOT_FOUND",
  "message": "task 10001 not found",
  "request_id": "req-task-404"
}
```

### 6.3 查询任务列表

**接口**

```http
GET /tasks?page=1&page_size=20&status=success&since_days=7
Cookie: comfy_master_session=...
```

**成功响应示例**

```json
{
  "code": "OK",
  "message": "ok",
  "request_id": "req-tasks-001",
  "data": {
    "page": 1,
    "page_size": 20,
    "total": 2,
    "retention_days": 7,
    "oldest_created_at": "2026-04-01T00:00:00+08:00",
    "items": [
      {
        "task_id": "10001",
        "webapp_id": "wa-sdxl-demo",
        "webapp_name": "SDXL 文生图",
        "status": "success",
        "submitted_by_user_id": "u1001",
        "submitted_by_username": "alice",
        "progress": 100,
        "worker_id": "worker-a100-01",
        "assigned_worker_id": "worker-a100-01",
        "created_at": "2026-04-08T11:00:00+08:00",
        "priority": 10,
        "retry_count": 0,
        "max_retries": 3,
        "schedule_attempt": 1,
        "error_code": null,
        "error_message": null,
        "failedReason": null,
        "node_errors": null
      }
    ]
  }
}
```

### 6.4 查询任务输出文件列表

**接口**

```http
GET /task/10001/outputs
Cookie: comfy_master_session=...
```

**成功响应示例**

```json
{
  "code": "OK",
  "message": "ok",
  "request_id": "req-outputs-001",
  "data": {
    "task_id": "10001",
    "items": [
      {
        "filename": "result.png",
        "url": "/api/v1/task/10001/output/result.png"
      }
    ]
  }
}
```

### 6.5 下载任务输出文件

**接口**

```http
GET /task/10001/output/result.png
Cookie: comfy_master_session=...
```

**成功响应示例**

```http
HTTP/1.1 200 OK
Content-Type: application/octet-stream

<binary stream>
```

### 6.6 取消任务

**接口**

```http
POST /task/10001/cancel
Cookie: comfy_master_session=...
```

**成功响应示例**

```json
{
  "code": "OK",
  "message": "ok",
  "request_id": "req-cancel-001",
  "data": {
    "task_id": "10001",
    "status": "cancelling"
  }
}
```

## 7. 管理类接口示例

### 7.1 创建 WebApp

**接口**

```http
POST /webapp
Content-Type: application/json
Cookie: comfy_master_session=...
```

**请求示例**

```json
{
  "name": "SDXL 文生图",
  "description": "基础文生图工作流",
  "workflow_json": {
    "nodes": []
  },
  "tags": ["sdxl", "text2image"],
  "webapp_id": "wa-sdxl-demo",
  "run_mode": "16g"
}
```

**成功响应示例**

```json
{
  "code": "OK",
  "message": "ok",
  "request_id": "req-create-webapp-001",
  "data": {
    "webapp_id": "wa-sdxl-demo",
    "owner_user_id": "u-admin",
    "owner_username": "admin",
    "editable_field_count": 3
  }
}
```

### 7.2 发布 WebApp

**接口**

```http
POST /webapp/wa-sdxl-demo/publish
Cookie: comfy_master_session=...
```

**成功响应示例**

```json
{
  "code": "OK",
  "message": "ok",
  "request_id": "req-publish-001",
  "data": {
    "webapp_id": "wa-sdxl-demo",
    "is_published": true,
    "published_at": "2026-04-08T12:00:00+08:00",
    "published_by_user_id": "u-admin",
    "published_by_username": "admin"
  }
}
```

## 8. 调度观测接口示例

### 8.1 调度概览

**接口**

```http
GET /scheduler/overview?limit=60
Cookie: comfy_master_session=...
```

**成功响应示例**

```json
{
  "code": "OK",
  "message": "ok",
  "request_id": "req-scheduler-001",
  "data": {
    "summary": {
      "total_tasks": 12,
      "task_status_counts": {
        "pending": 2,
        "running": 1,
        "success": 9
      },
      "total_workers": 3,
      "online_workers": 2,
      "busy_workers": 1
    },
    "workers": [
      {
        "worker_id": "worker-a100-01",
        "hostname": "node-a100-01",
        "ip": "10.0.0.8",
        "status": "online",
        "current_task_count": 1,
        "max_concurrency": 2,
        "last_webapp_id": "wa-sdxl-demo",
        "last_webapp_name": "SDXL 文生图",
        "heartbeat_delay_sec": 3,
        "heartbeat_timeout_sec": 30,
        "gpu_total_memory_mb": 81920,
        "gpus": []
      }
    ],
    "recent_tasks": [],
    "recent_scheduling_logs": [],
    "generated_at": "2026-04-08T12:10:00+08:00"
  }
}
```

## 9. 联调建议

- 对外运行主链路建议按“登录 → 查询可发布 WebApp → 上传资源 → 提交任务 → 轮询任务 → 获取输出”串联测试
- `client_request_id` 建议由调用方生成并保证幂等
- 对下载接口建议后续收敛为签名 URL 或网关鉴权下载
- 对资源上传接口建议补齐用户鉴权与配额治理后再正式外放
