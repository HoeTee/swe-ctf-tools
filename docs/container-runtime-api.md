# CTF 题目容器运行时 API 设计

本文只设计题目容器内部 API，不包含 OSS 下载、本地落盘、GZCTF 平台日志拉取和跨日志合并流程。后续镜像部署到云服务器超节点后，外部脚本通过这些 API 获取容器日志或控制容器行为。

## 设计边界

每个题目容器只负责记录本容器内发生的事实：

- 浏览器打开题目页面的时间。
- 浏览器最后一次 heartbeat 时间。
- 用户点击提交后，容器收到 `submission.json` 的时间。
- `submission.json` 内的 `challenge_id` 和 `diff`。
- 评测开始、结束、耗时、是否通过、失败阶段。
- 通过时返回的 `GZCTF_FLAG`，其中已包含 GZCTF 的 TEAM_HASH。

容器不负责判断 team，也不生成 `team_hash`、`flag_hash_sha256` 或 `diff_hash_sha256`。后续匹配规则仍然是：

```text
ctf_flag_team_map.flag == container_audit_log.flag
```

## 认证模型

容器同一个 8080 端口既服务选手页面，也暴露审计/控制 API。因此必须分两类接口：

- 选手接口：不需要 token，只能创建页面会话、heartbeat、提交答案。
- 审计/控制接口：必须携带 `Authorization: Bearer <AUDIT_API_TOKEN>`。

推荐容器环境变量：

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `AUDIT_API_TOKEN` | 空 | 非空时启用审计/控制接口认证。生产环境必须设置。 |
| `AUDIT_LOG_DIR` | `/opt/self-eval/audit` | 容器内审计日志目录。 |
| `AUDIT_SESSION_COOKIE` | `swe_ctf_audit_session` | 浏览器会话 cookie 名。 |
| `AUDIT_HEARTBEAT_SECONDS` | `30` | 前端 heartbeat 建议间隔。 |
| `AUDIT_MAX_LOG_LINES` | `1000` | 单次日志查询最大返回条数。 |

## 日志文件

容器内建议写入 append-only JSONL：

```text
/opt/self-eval/audit/container-events.jsonl
```

每行是一条事件。核心字段：

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `event_id` | string | UUID。 |
| `event_type` | string | `page_opened`、`heartbeat`、`submission_received`、`evaluation_started`、`evaluation_finished`、`container_closed` 等。 |
| `recorded_at` | string | 容器写日志时间，UTC ISO8601。 |
| `session_id` | string | 浏览器会话 ID。 |
| `challenge_id` | string | 镜像固定题目 ID，例如 `CHAL-Q23`。 |
| `submitted_challenge_id` | string/null | 用户上传 JSON 里的 `challenge_id`。 |
| `submission` | object/null | 用户提交内容，至少包含 `challenge_id` 和 `diff`。 |
| `page_opened_at` | string/null | 页面打开时间。 |
| `page_last_seen_at` | string/null | 最后 heartbeat 时间。 |
| `submitted_at` | string/null | 容器收到提交时间。 |
| `eval_started_at` | string/null | 评测开始时间。 |
| `eval_finished_at` | string/null | 评测结束时间。 |
| `eval_duration_seconds` | number/null | 评测耗时。 |
| `solve_duration_seconds` | number/null | 页面打开到最后可观测活动的时长。 |
| `passed` | boolean/null | 是否通过。 |
| `flag` | string/null | 通过时的 `GZCTF_FLAG`。 |
| `failed_step` | string/null | 失败阶段，例如 `apply_model_patch`、`test`。 |
| `log_tail` | string/null | 评测日志尾部，供排错。 |

## 选手侧 API

### `GET /healthz`

健康检查。不给出 flag。

响应：

```json
{
  "status": "ok",
  "challenge_id": "CHAL-Q23",
  "instance_id": "optional-instance-id"
}
```

### `GET /api/runtime/info`

给前端读取当前题目运行信息。不给出 flag。

响应：

```json
{
  "challenge_id": "CHAL-Q23",
  "display_title": "第 23 题",
  "heartbeat_seconds": 30,
  "server_time_utc": "2026-06-25T13:00:00Z"
}
```

### `POST /api/audit/page-opened`

页面加载后调用。服务端创建或复用浏览器会话，并设置 `AUDIT_SESSION_COOKIE`。

请求体可以为空，也可以包含浏览器侧时间：

```json
{
  "client_time": "2026-06-25T13:00:00.000Z",
  "user_agent": "browser user agent"
}
```

响应：

```json
{
  "session_id": "9d2f...",
  "challenge_id": "CHAL-Q23",
  "page_opened_at": "2026-06-25T13:00:01Z",
  "heartbeat_seconds": 30
}
```

### `POST /api/audit/heartbeat`

前端定时调用，用来估算页面维持时间。浏览器关闭事件不可靠，所以不能只靠 `beforeunload`。

请求：

```json
{
  "session_id": "9d2f...",
  "client_time": "2026-06-25T13:01:00.000Z",
  "page_visible": true
}
```

响应：

```json
{
  "session_id": "9d2f...",
  "page_last_seen_at": "2026-06-25T13:01:00Z",
  "solve_duration_seconds": 59.0
}
```

### `POST /submit` 或 `POST /api/submit`

保留当前提交入口。推荐后续统一为 `/api/submit`，同时兼容 `/submit`。

请求支持 `application/json` 或 `multipart/form-data` 上传 `submission.json`：

```json
{
  "challenge_id": "CHAL-Q23",
  "diff": "diff --git ..."
}
```

评测成功响应：

```json
{
  "job_id": "7a4f...",
  "passed": true,
  "challenge_id": "CHAL-Q23",
  "submitted_challenge_id": "CHAL-Q23",
  "elapsed_seconds": 12.34,
  "eval_started_at": "2026-06-25T13:02:00Z",
  "eval_finished_at": "2026-06-25T13:02:12Z",
  "flag": "flag{...TEAM_HASH...}"
}
```

评测失败响应：

```json
{
  "job_id": "7a4f...",
  "passed": false,
  "challenge_id": "CHAL-Q23",
  "submitted_challenge_id": "CHAL-Q23",
  "failed_step": "test",
  "elapsed_seconds": 12.34,
  "log_tail": "..."
}
```

## 审计 API

以下接口都需要：

```http
Authorization: Bearer <AUDIT_API_TOKEN>
```

### `GET /api/admin/audit/events`

分页查询容器事件。

查询参数：

| 参数 | 默认值 | 说明 |
| --- | --- | --- |
| `limit` | `100` | 最大建议不超过 `AUDIT_MAX_LOG_LINES`。 |
| `offset` | `0` | 偏移量。 |
| `event_type` | 空 | 按事件类型过滤。 |
| `session_id` | 空 | 按页面会话过滤。 |
| `challenge_id` | 空 | 按题目过滤。 |
| `passed` | 空 | `true` 或 `false`。 |
| `since` | 空 | UTC ISO8601 起始时间。 |
| `until` | 空 | UTC ISO8601 截止时间。 |

响应：

```json
{
  "items": [],
  "total": 0,
  "limit": 100,
  "offset": 0
}
```

### `GET /api/admin/audit/submissions`

只返回提交与评测相关记录，便于后续脚本拉取。

响应字段必须包含：

```json
{
  "items": [
    {
      "session_id": "9d2f...",
      "challenge_id": "CHAL-Q23",
      "submitted_challenge_id": "CHAL-Q23",
      "submission": {
        "challenge_id": "CHAL-Q23",
        "diff": "diff --git ..."
      },
      "submitted_at": "2026-06-25T13:02:00Z",
      "eval_started_at": "2026-06-25T13:02:00Z",
      "eval_finished_at": "2026-06-25T13:02:12Z",
      "eval_duration_seconds": 12.34,
      "page_opened_at": "2026-06-25T13:00:01Z",
      "page_last_seen_at": "2026-06-25T13:02:13Z",
      "solve_duration_seconds": 132.0,
      "passed": true,
      "flag": "flag{...TEAM_HASH...}",
      "failed_step": null
    }
  ],
  "total": 1
}
```

### `GET /api/admin/audit/sessions`

查看页面会话维持时间。

响应：

```json
{
  "items": [
    {
      "session_id": "9d2f...",
      "challenge_id": "CHAL-Q23",
      "page_opened_at": "2026-06-25T13:00:01Z",
      "page_last_seen_at": "2026-06-25T13:02:13Z",
      "solve_duration_seconds": 132.0,
      "submission_count": 1,
      "last_passed": true
    }
  ],
  "total": 1
}
```

### `GET /api/admin/audit/export`

导出完整 JSONL 或 JSON。

查询参数：

| 参数 | 默认值 | 说明 |
| --- | --- | --- |
| `format` | `jsonl` | `jsonl` 或 `json`。 |
| `since` | 空 | 起始时间。 |
| `until` | 空 | 截止时间。 |

用途：后续脚本批量拉取容器日志。

### `GET /api/admin/audit/summary`

给管理前端或脚本快速展示状态。

响应：

```json
{
  "challenge_id": "CHAL-Q23",
  "sessions": 3,
  "submissions": 2,
  "passed": 1,
  "failed": 1,
  "last_event_at": "2026-06-25T13:02:13Z",
  "container_started_at": "2026-06-25T12:59:50Z"
}
```

## 控制 API

控制接口也必须带 `Authorization: Bearer <AUDIT_API_TOKEN>`。

### `POST /api/admin/control/close`

标记容器即将关闭。实现上可以只写日志，不一定真的退出进程。

请求：

```json
{
  "reason": "platform_cleanup"
}
```

响应：

```json
{
  "ok": true,
  "closed_at": "2026-06-25T13:10:00Z"
}
```

### `POST /api/admin/control/reset-workspace`

重置 `/testbed` 工作区到题目基准 commit。该接口风险较高，只建议调试或容器复用场景使用。

响应：

```json
{
  "ok": true,
  "challenge_id": "CHAL-Q23",
  "base_commit": "..."
}
```

### `POST /api/admin/control/evaluation/cancel`

取消正在运行的评测。当前如果评测是同步阻塞实现，可以先设计为“记录取消请求”，后续改成 job worker 后真正 kill 进程。

请求：

```json
{
  "job_id": "7a4f..."
}
```

响应：

```json
{
  "ok": true,
  "job_id": "7a4f...",
  "state": "cancel_requested"
}
```

## 管理前端展示

如果后续要做一个类似 GZCTF 的容器内管理页面，前端只需要调用：

- `GET /api/admin/audit/summary`：顶部统计。
- `GET /api/admin/audit/sessions`：页面会话和做题时长。
- `GET /api/admin/audit/submissions`：提交答案、评测时间、flag。
- `GET /api/admin/audit/events`：原始事件流。
- `POST /api/admin/control/close`：记录容器关闭。
- `POST /api/admin/control/reset-workspace`：调试重置。

管理前端不要内置 token。token 应由管理员脚本、反向代理或浏览器运行时输入提供。

当前 FastAPI 脚本已提供一个内置管理页面：

```text
GET /admin
```

打开页面后输入 `AUDIT_API_TOKEN`，即可查看 summary、sessions、submissions 和 events。

## 后续 FastAPI 实现建议

实现时建议保持模块边界：

- `audit_store.py`：append/read/filter JSONL。
- `audit_schema.py`：Pydantic models。
- `runtime_api.py`：FastAPI routes。
- `self_eval_runner.py`：现有评测逻辑。
- `static/`：选手页面 JS 调用 `page-opened`、`heartbeat` 和 `submit`。

评测接口可以先保持同步。后续如果需要取消任务或查询 job 状态，再改为后台任务：

- `POST /api/submit` 创建 job。
- `GET /api/jobs/{job_id}` 查询状态。
- `POST /api/admin/control/evaluation/cancel` 取消 job。
