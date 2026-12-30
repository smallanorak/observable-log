# 可观测日志平台（observable-log）

**轻量自托管日志与可观测平台：一个 Python 进程 + SQLite，把日志检索、实时跟踪、健康检查、资源趋势、发布记录和告警放进一个页面。**

`Python 3.11+` · `FastAPI` · `SQLite WAL + FTS5` · `原生 HTML/CSS/JS + SVG` · `MIT`

[![License](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
[![version](https://img.shields.io/badge/version-1.0.2-blue)](CHANGELOG.md)
[![Python](https://img.shields.io/badge/python-3.11%2B-3776ab)](requirements.txt)
[![GitHub](https://img.shields.io/badge/GitHub-smallanorak%2Fobservable--log-181717?logo=github)](https://github.com/smallanorak/observable-log)
[![Gitee](https://img.shields.io/badge/Gitee-cxb--work%2Fobservable--log-C71D23?logo=gitee)](https://gitee.com/cxb-work/observable-log)

> 如果这个项目让你少维护一套 ELK / Loki，欢迎点一个 [Star](https://github.com/smallanorak/observable-log)。项目同步维护 GitHub 与 Gitee 两个仓库。

---

## 为什么做这个项目

一台 4C 小服务器上可能跑着几个 Spring Boot jar、一个部署平台、一个 Python 服务、几个静态站和 nginx。日志散落在 `/var/log/apps/*.log`，故障时需要：

- 先 SSH 上机 `tail` / `grep`；
- 再切到 `systemctl status` 看服务是否活着；
- 再翻发布记录确认最近有没有发版；
- 最后才发现磁盘快满或日志被轮转截断了。

`observable-log` 只解决这些问题：**单机、轻量、自托管、开箱即用**。不引入消息队列、不部署独立搜索引擎、不依赖 Kubernetes，也不要求前端构建链。

## 核心能力

| 能力 | 说明 |
|---|---|
| 日志采集 | 内置采集器按文件 inode / 偏移量增量读取，支持部分行缓冲、`.1` 轮转和 `copytruncate` 截断检测 |
| 日志检索 | SQLite FTS5 trigram 全文检索，支持服务、时间范围、级别、关键词、traceId 过滤、上下文查看、JSONL / CSV 导出 |
| 实时日志 | SSE 实时推送，断线自动重连，不装 Agent |
| 日志解析 | 自动识别 JSON、Spring Boot、ISO 时间戳、nginx 访问日志，统一级别与 traceId；入库前脱敏密码、token、Cookie、手机号、邮箱等 |
| 服务健康 | HTTP / TCP / systemd / none 四种探测方式，状态迁移与连续失败阈值 |
| 指标趋势 | 主机 CPU、内存、磁盘、网络；平台进程资源、数据库体积、采集延迟；按服务查看资源趋势与阈值线 |
| 告警中心 | 配置文件定义规则，支持健康、指标、日志突增、无日志、发布失败、证书到期；持续时长、去重、冷却、静默、确认、恢复通知 |
| 发布关联 | 通过 `INGEST_TOKEN` 接收 deploy-hub 或 CI 的发布事件，按服务在时间轴关联日志、指标与发布 |
| 平台自检 | 进程 CPU / RSS / 线程、SSE 连接、数据库体积、采集与写入延迟、清理释放空间等 7 天趋势 |
| 安全 | 本地账号登录、PBKDF2-HMAC-SHA256、会话 Cookie、CSRF、admin / operator / viewer 角色、登录限流、审计日志 |
| 轻量部署 | 单进程，无外部依赖，systemd `Type=notify` + `WatchdogSec`，看门狗独立进程外兜底，资源限制 256MB |

## 界面预览

| 日志工作区 | 总览 |
|---|---|
| ![日志工作区](docs/screenshots/logs-workspace.png) | ![总览](docs/screenshots/overview.png) |

| 资源趋势 | 平台自检 |
|---|---|
| ![资源趋势](docs/screenshots/resources.png) | ![平台自检](docs/screenshots/self-health.png) |

![服务概览](docs/screenshots/service-overview.png)

## 界面与使用路径

- **日志**：独立日志工作区，左侧按服务筛选，默认展示最近 7 天；支持级别、关键词、实时 SSE、上下文查看与加载更多。
- **总览**：所有服务健康状态、活跃告警、最近发布、最近错误一目了然。
- **资源趋势**：主机、平台自身、业务服务的资源曲线，可叠加告警阈值线。
- **告警中心**：按状态筛选，确认、静默、关闭告警。
- **平台自检**：查看平台自身的 CPU、内存、数据库、采集延迟和清理记录。
- **设置与用户**：用户管理、配置热重载、审计日志、配置状态。
- **服务详情**：拆分为「日志」和「服务概览」两个 Tab，从总览点击服务默认进入日志页；服务概览页展示健康检查、发布记录和告警。

入口沿用 `/logs/`，可直接挂到现有 nginx 反向代理下。

## 架构

```mermaid
flowchart LR
    U[浏览器] --> N[nginx /logs/]
    N --> A[observable-log FastAPI 单进程]
    A --> DB[(SQLite WAL + FTS5)]
    A --> W[原生 HTML/CSS/JS + SVG]
    A --> C[内置日志采集器]
    C --> L1["/var/log/apps/*.log"]
    C --> L2["/var/log/nginx/*.log"]
    A --> H[健康检查 HTTP / TCP / systemd]
    A --> M[主机与进程指标]
    A --> AL[告警引擎]
    AL --> NC[Webhook / SMTP]
    A --> AU[审计日志]
```

## 快速开始

环境要求：Python 3.11+，Linux 生产环境需要 SQLite FTS5。

```powershell
# 1. 创建虚拟环境并安装依赖（Windows 示例；Linux 使用 .venv/bin/python）
uv venv .venv
uv pip install --python .venv\Scripts\python.exe -r requirements-dev.txt

# 2. 运行测试
.venv\Scripts\python.exe -m pytest -q tests

# 3. 准备本地配置
Copy-Item config\log.example.yaml config\log.yaml
Copy-Item config\services.example.yaml config\services.yaml
Copy-Item config\alert-rules.example.yaml config\alert-rules.yaml

# 4. 校验配置
$env:LOG_CONFIG_DIR = "$PWD\config"
.venv\Scripts\python.exe -m observable_log.cli check-config

# 5. 启动服务（首次启动必须提供管理员初始账号口令）
$env:LOG_BOOTSTRAP_ADMIN_USER = "admin"
$env:LOG_BOOTSTRAP_ADMIN_PASSWORD = "请替换为至少12位强密码"
$env:INGEST_TOKEN = "请替换为随机长令牌"
.venv\Scripts\python.exe -m uvicorn observable_log.main:app --host 127.0.0.1 --port 8090 --workers 1
```

打开 `http://127.0.0.1:8090/`，使用上一步的管理员账号登录。

## 接入一个业务服务

1. 确保服务日志写入文件，例如 systemd：

```ini
StandardOutput=append:/var/log/apps/lite-erp.log
StandardError=append:/var/log/apps/lite-erp.log
```

2. 在 `services.yaml` 中登记：

```yaml
services:
  - id: lite-erp
    name: Lite ERP
    group: erp
    owner: backend
    systemd_unit: lite-erp.service
    deploy_service: lite-erp
    log_paths:
      - /var/log/apps/lite-erp.log
    health:
      type: http
      url: http://127.0.0.1:8081/actuator/health
      expected_status: 200
      timeout_sec: 3
      interval_sec: 30
      failure_threshold: 2
    tags: [erp, java]
    log_format: auto

log_roots:
  - /var/log/apps
  - /var/log/nginx
```

3. 校验配置并重载：

```bash
/opt/observable-log/.venv/bin/python -m observable_log.cli check-config
```

或在页面「设置与用户」中点击「重新加载配置」，也可以调用 `POST /api/config/reload`。

4. 可选：推送发布事件：

```http
POST /api/ingest/deploy-events
Authorization: Bearer <INGEST_TOKEN>
Content-Type: application/json
```

```json
{
  "deploy_id": "deploy-20261230-001",
  "service_id": "lite-erp",
  "version": "1.2.3",
  "commit_sha": "abc1234",
  "action": "deploy",
  "status": "success",
  "operator": "ci",
  "url": "https://example.com/hub/"
}
```

`service_id` 要与 `services.yaml` 的 `id` 一致；`deploy_id` 是幂等键，重复推送会更新同一条记录。

## 部署

生产部署目录约定：

```text
/opt/observable-log/          程序目录、虚拟环境、releases/<version>
/etc/observable-log/          log.yaml、services.yaml、alert-rules.yaml、log.env
/var/lib/observable-log/      log.db（SQLite）
/var/log/observable-log/      platform.log
```

部署文件：

- [systemd 服务](deploy/observable-log.service)
- [看门狗脚本](deploy/observable-log-watchdog.sh)、[看门狗 service](deploy/observable-log-watchdog.service)、[看门狗 timer](deploy/observable-log-watchdog.timer)
- [nginx 反代片段](deploy/nginx-logs.conf)
- [平台日志轮转](deploy/logrotate-observable-log)
- [环境变量示例](deploy/log.env.example)

完整步骤、升级回滚和从 `logview` 迁移见 [部署与迁移](docs/08-部署与迁移.md)。

## 配置与文档

- [项目配置示例](config/log.example.yaml)
- [服务目录示例](config/services.example.yaml)
- [告警规则示例](config/alert-rules.example.yaml)
- [SQLite 初始化脚本](schema/001_init.sql)

设计文档：

| 文档 | 内容 |
|---|---|
| [需求规格](docs/01-需求规格.md) | 背景、范围、功能需求、非功能指标、验收标准 |
| [总体架构](docs/02-总体架构.md) | 组件、数据流、技术选型、容量估算、故障模式 |
| [数据模型](docs/03-数据模型.md) | 配置模型、SQLite 表、索引、保留与清理 |
| [采集与存储](docs/04-采集与存储.md) | 日志采集、轮转处理、解析脱敏、指标采集、发布事件同步 |
| [API 与界面](docs/05-API与界面.md) | REST API、SSE、页面结构、资源与自检测试图表和交互流程 |
| [告警设计](docs/06-告警设计.md) | 规则模型、状态机、去重冷却、通知通道、默认规则 |
| [安全与权限](docs/07-安全与权限.md) | 登录会话、角色权限、脱敏、审计、系统加固 |
| [部署与迁移](docs/08-部署与迁移.md) | 目录布局、systemd、nginx、升级回滚、从 logview 迁移 |
| [测试与验收](docs/09-测试与验收.md) | 测试范围、用例、性能与故障注入、验收清单 |
| [实施计划](docs/10-实施计划.md) | 阶段划分、任务拆解、依赖、风险与完成定义 |
| [方案自核记录](docs/11-方案自核记录.md) | 需求、数据、接口、权限、部署和测试的一致性核对结果 |
| [落地验证记录](docs/12-落地验证记录.md) | 实现范围、自动化验证结果、目标环境待验证项与已知限制 |
| [项目介绍与推广](docs/13-项目介绍与推广.md) | 产品定位、适用场景、能力对比、接入与推广文案 |

## 当前实现状态

- 后端：配置加载与热重载、SQLite WAL/FTS5、增量采集、解析脱敏、指标聚合、健康检查、告警状态机、保留清理、通知、自检探针、systemd 心跳、看门狗 CLI。
- 前端：总览、资源趋势、告警中心、平台自检、设置与用户、服务详情与实时日志。
- 自动化测试：`38 passed`，覆盖配置、SQL、解析、采集、指标、告警、健康检查、清理、通知、CLI 和 API。
- 已知限制：通知重试队列 / 同服务合并发送、错误聚合 / SLO / OTLP 适配尚未实现；前端未做真实浏览器 E2E。

## 许可

MIT © 2026 smallanorak