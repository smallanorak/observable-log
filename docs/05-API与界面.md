# API 与界面

## 1. 通用约定

- 基础路径：`/api`，通过 nginx 代理时对外前缀为 `/logs/api`。
- 请求和响应使用 UTF-8 JSON。
- 时间参数使用 UTC 毫秒时间戳或 ISO 8601 字符串，服务端统一转换为毫秒存储。
- 鉴权使用 HttpOnly、Secure、SameSite=Lax 的会话 Cookie；状态修改接口需要携带 `X-CSRF-Token` 请求头，令牌在登录响应中返回并写入页面 meta。
- 失败响应格式：

```json
{
  "error": {
    "code": "FORBIDDEN",
    "message": "当前角色无权执行此操作"
  }
}
```

- 列表响应统一包含 `items`，需要分页时包含 `next_cursor`：

```json
{
  "items": [],
  "next_cursor": "1767076800000:12345"
}
```

- 所有查询接口对时间范围设上限：日志查询最大 7 天，指标查询最大 7 天，导出最大 24 小时且不超过 10000 行。

## 2. 认证接口

| 方法 | 路径 | 权限 | 说明 |
|---|---|---|---|
| POST | `/api/auth/login` | 匿名 | 用户名、密码登录，返回用户信息、CSRF Token、会话过期时间 |
| POST | `/api/auth/logout` | 登录 | 注销当前会话 |
| GET | `/api/me` | 登录 | 返回当前用户、角色、权限列表 |
| POST | `/api/users` | admin | 创建用户，返回初始密码仅显示一次 |
| GET | `/api/users` | admin | 用户列表，不返回密码哈希 |
| PATCH | `/api/users/{id}` | admin | 修改角色、启用或禁用用户 |
| POST | `/api/users/{id}/reset-password` | admin | 重置密码，返回一次性初始密码 |

登录接口按 IP 限流，默认每分钟 5 次；连续失败 10 次锁定该 IP 15 分钟并写审计日志。

## 3. 总览与服务接口

| 方法 | 路径 | 权限 | 说明 |
|---|---|---|---|
| GET | `/api/overview` | viewer | 返回服务状态摘要、活跃告警、最近发布、主机指标、最近 1 小时错误数 |
| GET | `/api/services` | viewer | 返回服务目录及当前状态，支持按分组、状态、标签过滤 |
| GET | `/api/services/{id}` | viewer | 服务详情：配置摘要、当前状态、最近检查、当前版本、最近发布 |
| GET | `/api/services/{id}/timeline` | viewer | 服务时间轴：健康变化、告警、发布、错误数聚合 |
| POST | `/api/config/reload` | admin | 重新加载 `log.yaml`、`services.yaml`、`alert-rules.yaml`，失败返回字段错误 |
| GET | `/api/config/status` | admin | 返回配置加载时间、文件路径、校验结果和最近错误 |
| GET | `/api/health/live` | 仅本机直连 | 进程存活探针，返回 `200`；只检查事件循环可响应，不访问数据库；nginx 对 `/logs/api/health/live` 返回 404 |
| GET | `/api/health/ready` | 仅本机直连 | 就绪探针，检查数据库可读、采集线程和告警线程心跳；全部正常返回 `200`，任一项异常返回 `503` 和原因码；nginx 对 `/logs/api/health/ready` 返回 404 |

`/api/health/live` 返回示例：

```json
{"status": "ok", "uptime_sec": 86412}
```

`/api/health/ready` 正常返回示例：

```json
{"status": "ready", "checks": {"db": "ok", "collector": "ok", "alert_engine": "ok"}}
```

就绪探针失败时只返回原因码，不返回堆栈和内部路径：

```json
{"status": "not_ready", "checks": {"db": "ok", "collector": "stalled", "alert_engine": "ok"}}
```

就绪判定：数据库能执行 `SELECT 1`；日志采集最近一次成功轮询距现在不超过 60 秒；告警线程最近一次心跳距现在不超过 60 秒。探针只接受无代理头、来源为 `127.0.0.1` 或 `::1` 的直连请求，经 nginx 转发或携带 `X-Forwarded-For` 的请求返回 404。

`/api/overview` 返回示例：

```json
{
  "host": {
    "cpu_percent": 12.4,
    "mem_used_percent": 61.2,
    "disk_used_percent": 48.1,
    "load1": 0.42
  },
  "services": {
    "total": 8,
    "healthy": 6,
    "degraded": 1,
    "unhealthy": 1,
    "unknown": 0
  },
  "active_alerts": 2,
  "recent_deploys": [],
  "error_count_1h": 7
}
```

## 4. 日志接口

### 4.1 查询日志

```http
GET /api/logs?service=lite-erp&from=1767076800000&to=1767080400000&level=ERROR&q=timeout&trace_id=...&limit=200&cursor=...
```

| 参数 | 必填 | 说明 |
|---|---|---|
| `service` | 否 | 服务 ID；不传时限制最多同时查询 3 个服务 |
| `from` / `to` | 否 | 时间范围，默认最近 1 小时，最大 7 天 |
| `level` | 否 | 单个级别或逗号分隔的级别列表 |
| `q` | 否 | 关键词，先走 FTS5，短于 3 字符时走 LIKE |
| `trace_id` | 否 | 精确匹配 traceId |
| `limit` | 否 | 默认 200，最大 1000 |
| `cursor` | 否 | 上一页返回的游标 |

返回字段：`id`、`ts`、`service_id`、`level`、`message`、`trace_id`、`source_file`、`line_no`。`raw` 默认不返回，在上下文接口按行返回。

### 4.2 上下文

```http
GET /api/logs/{id}/context?before=20&after=20
```

返回同一服务、同一来源文件、时间相邻的日志行，默认前后各 20 行，最大 200 行；每条记录同时返回 `id`、`ts`、`level`、`raw`、`message`、`trace_id`。

### 4.3 实时跟随

```http
GET /api/logs/stream?service=lite-erp&level=ERROR
Accept: text/event-stream
```

事件格式：

```text
event: log
data: {"id":123,"ts":1767076800123,"service_id":"lite-erp","level":"ERROR","message":"...","trace_id":"..."}

event: heartbeat
data: {"ts":1767076805000}
```

- 每 15 秒发送一次心跳。
- 单用户最多 5 条并发 SSE 连接，超出时返回 429。
- 页面切换服务或关闭标签页时浏览器自动断开；服务端在 30 秒未收到连接存活检测时释放连接。
- 实时流只推送脱敏后的 `message`，不推送完整 `raw`，避免堆栈大包占用带宽。

### 4.4 导出

```http
POST /api/logs/export
```

请求体携带与查询相同的过滤条件，`from` 与 `to` 差值不超过 24 小时；导出 JSONL 或 CSV，最多 10000 行，响应头带文件名，操作写入审计。

### 4.5 日志数量趋势

```http
GET /api/logs/stats?service=lite-erp&from=1767076800000&to=1767080400000&bucket=60&level=ERROR,WARN
```

- `bucket` 为时间桶秒数，支持 60、300、3600；不传时按时间范围自动选择。
- 返回每个时间桶按级别统计的数量，用于服务详情页错误数柱状图，不读取 `metric_rollup`。
- 未传 `service` 时最多返回 3 个服务的汇总；时间范围最大 7 天，`bucket=60` 时最多返回 720 个桶。

返回示例：

```json
{
  "bucket": 60,
  "items": [
    {"ts": 1767076800000, "level": "ERROR", "count": 3},
    {"ts": 1767076800000, "level": "WARN", "count": 7}
  ]
}
```

## 5. 指标、告警与发布接口

| 方法 | 路径 | 权限 | 说明 |
|---|---|---|---|
| GET | `/api/metrics/query` | viewer | 参数：`service`、`metric`（最多 8 个，逗号分隔）、`from`、`to`、`step`（auto/60/300/3600 秒）、`max_points`（默认 720，最大 1440） |
| GET | `/api/metrics/names` | viewer | 返回指标名、单位、分类、可用服务列表和当前最新值 |
| GET | `/api/alerts` | viewer | 参数：`status`、`severity`、`service`、`from`、`to` |
| GET | `/api/alerts/{id}` | viewer | 告警详情和关联服务、版本、最近日志入口 |
| POST | `/api/alerts/{id}/ack` | operator/admin | 确认告警，记录确认人和时间 |
| POST | `/api/alerts/{id}/silence` | operator/admin | 静默到指定时间，支持 1 小时、今天、自定义 |
| POST | `/api/alerts/{id}/resolve` | operator/admin | 手工关闭误报告警，必须填写原因 |
| GET | `/api/alert-rules` | viewer | 返回规则摘要和当前状态 |
| POST | `/api/alert-rules/reload` | admin | 重载规则文件，等同配置重载 |
| GET | `/api/deployments` | viewer | 按服务、时间、状态查询发布事件 |
| POST | `/api/ingest/deploy-events` | 服务令牌 | 接收 deploy-hub 发布事件 |
| GET | `/api/self/health` | admin | 平台自检详情，包含最新指标快照、采集延迟、最近截断事件和清理结果 |
| GET | `/metrics` | 本机直连或 `METRICS_TOKEN` | Prometheus 文本格式的平台自身指标；本机无代理头直连可免认证，经 nginx 或携带代理头时必须带 `Authorization: Bearer <METRICS_TOKEN>`；nginx 默认不对外暴露 `/logs/metrics` |

### 5.1 指标查询返回格式

`GET /api/metrics/query` 返回每条曲线独立的 `series`，并附带匹配当前服务、指标的阈值线：

```json
{
  "from": 1767076800000,
  "to": 1767080400000,
  "step": 60,
  "series": [
    {
      "service": "_host",
      "metric": "cpu_percent",
      "unit": "%",
      "points": [
        {"ts": 1767076800000, "avg": 12.4, "min": 9.1, "max": 18.7, "count": 4}
      ]
    }
  ],
  "thresholds": [
    {"rule_id": "cpu-high", "name": "CPU 使用率过高", "severity": "high", "operator": ">=", "value": 90}
  ]
}
```

- 服务相关的指标查询传入服务 `id`；主机资源传入 `service=_host`；平台自检传入 `service=_log`。
- 单条曲线点数超过 `max_points` 时服务端按时间桶二次聚合，返回点数不超过限制。
- 没有数据时返回空 `series` 和 `thresholds`，不返回 500；前端显示“暂无指标数据”。
- 阈值线只从已启用的 `metric` 类型告警规则中提取，按 `service` 和 `metric` 匹配；动态阈值规则返回按当前配置计算后的 `value`；没有匹配规则时返回空数组。

`POST /api/ingest/deploy-events` 使用独立 `INGEST_TOKEN`，不占用用户会话，令牌放在 `log.env`，请求体字段见采集与存储文档。

## 6. 事件流

```http
GET /api/events/stream
Accept: text/event-stream
```

推送事件类型：

| event | data | 触发 |
|---|---|---|
| `service_status` | `service_id`、`status`、`since` | 健康状态变化 |
| `alert` | `id`、`rule_id`、`service_id`、`severity`、`status`、`summary` | 告警产生、确认、恢复 |
| `deploy` | `deploy_id`、`service_id`、`version`、`status` | 收到发布事件 |
| `overview` | 与 `/api/overview` 相同的摘要 | 每 10 秒或状态变化时 |

页面默认订阅该事件流，浏览器不支持或连接失败时退回 15 秒轮询 `/api/overview`。

## 7. 页面设计

全局导航包括：总览、资源、服务（按分组展开或进入服务详情）、告警、平台自检（仅管理员）、设置（仅管理员）。

### 7.1 总览页 `/logs/`

- 顶部显示平台名称、当前用户、角色、退出按钮。
- 状态条：服务总数、健康数、异常数、活跃告警数、主机 CPU/内存/磁盘占用。
- 资源卡片：CPU、内存、磁盘、Load 四张卡片，显示当前值、最近 24 小时迷你趋势（SVG sparkline）和阈值状态；点击进入资源趋势页。
- 服务卡片列表：每张卡片显示服务名、分组、状态色、当前版本、最近发布相对时间、最近 1 小时错误数、活跃告警数；点击进入服务详情。
- 右侧或下方：活跃告警列表，显示级别、服务、摘要、持续时间、确认按钮。
- 最近发布列表：服务、版本、结果、时间、操作人。
- 页面每 10 秒更新；SSE 可用时由事件驱动更新，减少轮询。

### 7.2 资源趋势页 `/logs/resources`

面向运维的独立主机资源看板，所有图表读取 `service=_host` 的聚合指标。

顶部控制栏：

- 时间范围：1 小时、6 小时、24 小时、7 天，以及自定义起止时间；默认 1 小时。
- 自动刷新：默认 30 秒，可切换为 1 分钟、5 分钟或关闭。
- 图例开关：可隐藏或显示单条曲线；每张图下方提供“表格”按钮查看数据点。

图表网格：

| 图表 | 指标 | 类型 |
|---|---|---|
| CPU 使用率 | `cpu_percent` | 折线图，叠加 CPU 告警阈值虚线 |
| 系统负载 | `load1`、`load5`、`load15` | 多曲线折线图 |
| 内存使用率 | `mem_used_percent`、`swap_used_percent` | 多曲线折线图 |
| 磁盘使用率 | `disk_used_percent` | 折线图，叠加磁盘告警阈值线 |
| 磁盘可用空间 | `disk_free_gb` | 折线图，Y 轴单位 GB |
| inode 使用率 | `inode_used_percent` | 折线图 |

服务资源排行表：

- 按进程内存 `process_rss_mb`、打开文件数 `process_fd_count` 降序显示最近 1 小时最新值。
- 显示健康检查耗时 `health_latency_ms` 和端口状态 `port_open`。
- 点击服务行进入对应服务详情页。

图表交互：

- 鼠标悬浮显示时间点、主值 `avg`、范围 `min~max` 和采样点数。
- 图表底部显示当前时间范围；空数据时显示“暂无指标数据，采集后自动显示”，请求失败时显示重试按钮。
- 阈值线使用与告警级别对应的颜色和虚线样式，图例中注明规则名和阈值。
- 悬浮提示使用绝对时间和相对时间两种格式。

### 7.3 服务详情页 `/logs/services/{id}`

- 顶部摘要：状态、健康检查地址和耗时、最近成功时间、当前版本、负责人、systemd 单元。
- 时间轴：横向展示最近 24 小时的发布、告警、健康状态变化和错误数柱状图；鼠标悬停显示事件详情，点击发布标记跳转到发布平台链接。
- 日志区：
  - 过滤栏：时间范围（15 分钟、1 小时、6 小时、24 小时、7 天、自定义）、级别多选、关键词、traceId、跟随开关、导出按钮。
  - 结果列表：时间、级别、消息摘要、traceId、来源文件；点击行展开上下文查看完整堆栈。
  - 实时跟随时新行追加到底部，暂停跟随不清空已有结果。
- 指标区：带时间范围切换的趋势图，包含 `process_rss_mb`、`process_fd_count`、`health_latency_ms`、`port_open`、`service_up`；每张图可显示阈值线，数据来自 `/api/metrics/query`。
- 日志趋势区：按分钟统计的 `ERROR`、`WARN` 柱状图，来自 `/api/logs/stats`，时间范围与上方指标区同步。
- 告警区：当前活跃告警和历史告警，支持确认和静默。

### 7.4 告警页 `/logs/alerts`

- 顶部筛选：状态、级别、服务、时间范围。
- 列表列：状态、级别、服务、规则名、首次触发、持续时长、当前值、操作。
- 详情抽屉：规则说明、阈值、关联发布、跳转服务日志、确认/静默/关闭。
- 管理员可见规则列表和重载按钮，规则只读展示，编辑通过配置文件完成。

### 7.5 平台自检页 `/logs/self`

仅管理员可见，用于查看平台自身是否健康。

顶部摘要卡片：

- 平台进程 CPU、RSS、线程数、SSE 连接数。
- 数据库大小、采集延迟、最近一次清理时间与释放空间。
- 最近 24 小时采集失败次数、通知失败次数。

趋势图：

| 图表 | 指标 |
|---|---|
| 平台进程资源 | `log_process_cpu_percent`、`log_process_rss_mb` |
| 并发与线程 | `log_thread_count`、`log_sse_connections` |
| 数据库与存储 | `log_db_size_mb`、`log_rows`、`log_cleanup_freed_mb` |
| 采集与写入 | `log_ingest_lag_ms`、`log_db_write_latency_ms`、`log_truncation_events` |
| 告警处理 | `log_alert_eval_ms`、`log_notify_failures` |

- 提供最近 1 小时、6 小时、24 小时、7 天范围。
- 显示采集偏移状态表：服务、文件、最近读取时间、延迟秒数、状态。
- 显示最近截断事件：服务、文件、时间、估算损失字节数，并提供跳转对应服务日志的入口。
- 页面只读，不提供重启或修改配置入口；配置操作在设置页完成。

### 7.6 设置页 `/logs/settings`

管理员可见：

- 配置加载状态：当前文件、最近加载时间、校验错误。
- 用户管理：新增、禁用、修改角色、重置密码。
- 数据状态：数据库大小、各服务日志占用、最近清理时间、采集偏移状态，提供进入平台自检页的链接。
- 通知渠道测试：发送一条测试消息，不记录敏感内容。

### 7.7 交互、图表与响应式

- 最小支持 360px 宽度：卡片单列，表格可横向滚动，日志过滤栏折叠为“筛选”按钮，图表高度自适应并保持可读。
- 所有时间显示相对时间和绝对时间，鼠标悬停显示完整时间。
- 空状态给出当前过滤条件说明和清空按钮，不显示空白页面；图表空数据、加载中、加载失败分别有独立状态。
- 危险操作（删除用户、关闭告警）需要二次确认，表单输入在提交前校验。
- 图表使用原生 SVG 绘制，带 `role="img"`、`aria-label` 和可切换的数据表格；不依赖颜色单独传递状态。
- 页面不加载外部 CDN 资源，静态文件随平台发布；静态资源文件名带版本查询参数，升级后可刷新缓存。