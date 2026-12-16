#!/usr/bin/env bash
# 安装禅道工时补记的本地定时任务（幂等，可重复执行）
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BIN_DIR="${HOME}/bin"
CONF_DIR="${HOME}/.config/zentao-worklog"
LOG_DIR="${HOME}/.local/state/zentao-worklog"
CONF="${CONF_DIR}/config.json"
TARGET="${BIN_DIR}/fill_worklog.py"
CRON_LINE="0 22 * * 1-5 ${TARGET} >> ${LOG_DIR}/cron.log 2>&1"

if ! command -v python3 >/dev/null 2>&1; then
  echo "错误: 未找到 python3，请先安装 Python 3" >&2
  exit 1
fi

mkdir -p "${BIN_DIR}" "${CONF_DIR}" "${LOG_DIR}"
install -m 755 "${SCRIPT_DIR}/fill_worklog.py" "${TARGET}"

if [ -f "${CONF}" ]; then
  echo "配置文件已存在，保留: ${CONF}"
else
  install -m 600 "${SCRIPT_DIR}/config.example.json" "${CONF}"
  echo "已生成配置文件: ${CONF}"
fi

if ! command -v crontab >/dev/null 2>&1; then
  echo
  echo "未检测到 crontab，请手动添加下面这行定时任务:"
  echo "  ${CRON_LINE}"
  exit 0
fi

current="$(crontab -l 2>/dev/null || true)"
if printf '%s\n' "${current}" | grep -Fq "${TARGET}"; then
  echo "定时任务已存在，跳过: ${CRON_LINE}"
else
  { [ -n "${current}" ] && printf '%s\n' "${current}"; printf '%s\n' "${CRON_LINE}"; } | crontab -
  echo "已添加定时任务: ${CRON_LINE}"
fi

echo
echo "下一步:"
echo "  1. 填写 ${CONF} 中的 base_url / account / password"
echo "  2. 试运行: python3 ${TARGET} --dry-run"
