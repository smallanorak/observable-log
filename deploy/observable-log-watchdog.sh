#!/usr/bin/env bash
# observable-log 进程外看门狗：由 systemd timer 每分钟执行一次。
# 依赖：curl、/opt/observable-log/.venv 中的 observable-log 通知 CLI。
set -u

STATE_DIR="${STATE_DIR:-/var/lib/observable-log-watchdog}"
STATE_FILE="$STATE_DIR/state"
THRESHOLD="${LOG_WATCHDOG_FAIL_THRESHOLD:-2}"
COOLDOWN="${LOG_WATCHDOG_COOLDOWN_SEC:-900}"
TIMEOUT="${LOG_WATCHDOG_TIMEOUT_SEC:-3}"
LIVE_URL="${LOG_WATCHDOG_LIVE_URL:-http://127.0.0.1:8090/api/health/live}"
READY_URL="${LOG_WATCHDOG_READY_URL:-http://127.0.0.1:8090/api/health/ready}"
CLI_PYTHON="${LOG_WATCHDOG_PYTHON:-/opt/observable-log/.venv/bin/python}"

mkdir -p "$STATE_DIR" || exit 1

fail=0
notified=0
last_notify=0
if [[ -f "$STATE_FILE" ]]; then
  read -r fail notified last_notify < "$STATE_FILE" || true
fi

now=$(date +%s)
reason=""
if ! curl -fsS --max-time "$TIMEOUT" "$LIVE_URL" >/dev/null 2>&1; then
  reason="live 端点无响应"
elif ! curl -fsS --max-time "$TIMEOUT" "$READY_URL" >/dev/null 2>&1; then
  reason="ready 端点不可用"
elif [[ -n "${LOG_WATCHDOG_PUBLIC_URL:-}" ]] && ! curl -fsSL --max-time "$TIMEOUT" "$LOG_WATCHDOG_PUBLIC_URL" >/dev/null 2>&1; then
  reason="公网入口不可用"
fi

send() {
  local subject="$1" text="$2"
  if "$CLI_PYTHON" -m observable_log.cli notify --channel default --subject "$subject" --text "$text" >/dev/null 2>&1; then
    return 0
  fi
  logger -t observable-log-watchdog "通知命令失败：$subject"
  if [[ -n "${LOG_WATCHDOG_WEBHOOK_URL:-}" ]]; then
    curl -fsS --max-time 5 -H 'Content-Type: application/json' \
      -d "{\"text\":\"${subject}: ${text}\"}" "$LOG_WATCHDOG_WEBHOOK_URL" >/dev/null 2>&1 || true
  fi
}

if [[ -z "$reason" ]]; then
  if [[ "$notified" == "1" ]]; then
    send "observable-log 恢复" "可观测日志平台健康检查已恢复"
  fi
  fail=0
  notified=0
  last_notify=0
else
  fail=$((fail + 1))
  if (( fail >= THRESHOLD )) && { [[ "$notified" != "1" ]] || (( now - last_notify >= COOLDOWN )); }; then
    logger -t observable-log-watchdog "健康检查失败：$reason failures=$fail"
    send "observable-log 无响应" "可观测日志平台健康检查失败：$reason"
    notified=1
    last_notify=$now
  fi
fi

printf '%s %s %s\n' "$fail" "$notified" "$last_notify" > "$STATE_FILE"
