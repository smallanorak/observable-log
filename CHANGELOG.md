# Changelog

## 1.0.0-dev - 2026-12-30

首个可运行版本。

### 新增

- 单进程 FastAPI + SQLite（WAL / FTS5 trigram）日志与可观测后端。
- 内置日志采集器：inode / 偏移量增量读取、部分行缓冲、`.1` 轮转读取、`copytruncate` 截断检测与损失估算。
- 日志解析：JSON、Spring Boot、ISO 时间戳、nginx 日志格式，自动识别级别与 traceId，入库前脱敏敏感字段。
- 日志 API：查询、过滤、上下文、统计、JSONL / CSV 导出、SSE 实时日志。
- 指标：主机 CPU / 内存 / 磁盘 / 网络，平台自身进程与数据库指标，分钟桶聚合与降采样。
- 健康检查：HTTP / TCP / systemd / none，状态迁移与连续失败阈值。
- 告警引擎：健康、指标、日志突增、无日志、发布失败、证书到期规则，支持持续时长、冷却、静默、确认、恢复通知和抖动抑制。
- 通知渠道：Webhook / SMTP / none。
- 认证与权限：PBKDF2-HMAC-SHA256、会话 Cookie、CSRF、admin / operator / viewer、登录限流、审计日志。
- 前端：原生 HTML / CSS / JS + SVG 图表，包含总览、资源趋势、告警中心、平台自检、设置与用户、服务详情与实时日志。
- 部署：systemd `Type=notify` + `WatchdogSec`、独立看门狗 timer、nginx `/logs/` 反代、logrotate 示例。
- 测试：38 个后端用例覆盖配置、SQL、解析、采集、指标、告警、健康、清理、通知、CLI 和 API。