#!/usr/bin/env bash
# /docs 演示的命令行版：两单共用落地区 + 旧验收被退回。
# 用法：./scripts/demo.sh [BASE_URL]   默认 http://localhost:8000
set -u

BASE="${1:-http://localhost:8000}"
PY="python3 -m json.tool"

step() { printf '\n==================== %s ====================\n' "$1"; }

# 带状态码的请求，输出 "HTTP <code>" 与响应体
req() {
  local method="$1" path="$2" body="${3:-}"
  if [ -n "$body" ]; then
    curl -sS -o /tmp/demo_resp.json -w 'HTTP %{http_code}\n' -X "$method" \
      -H 'Content-Type: application/json' -d "$body" "$BASE$path"
  else
    curl -sS -o /tmp/demo_resp.json -w 'HTTP %{http_code}\n' -X "$method" "$BASE$path"
  fi
  $PY /tmp/demo_resp.json
}

step "0. 重置为演示初始数据（线路A{1,2} B{2,3} C{7,8} D{5}）"
req POST /admin/reset

step "1. 前台初始看板：四条线全部可开放"
req GET /front-desk/board

step "2. 线路A 开工，填新落地区 {4,5} -> 工单1 (version=1)"
req POST /routes/1/work-orders '{"zones":[4,5]}'

step "3. 同一线路A 再开一张在办单 -> 期望 409（每条线只开一张在办单）"
req POST /routes/1/work-orders '{"zones":[9]}'

step "4. 线路B 开工，填新落地区 {5,6} -> 工单2；与工单1 共用落地区 5"
req POST /routes/2/work-orders '{"zones":[5,6]}'

step "5. 前台看板：C 可开放；A/B/D 被在办单封闭并注明来源"
req GET /front-desk/board

step "6. 工单1 改填为 {4,9} -> version 1 -> 2；填过的 5 仍在封闭范围"
req PATCH /work-orders/1 '{"zones":[4,9]}'

step "7. 验收人按所见旧版号 version=1 提交工单1 -> 期望 409 退回（单据已改）"
req POST /work-orders/1/accept '{"version":1}'

step "8. 按最新版号 version=2 验收工单1 -> 期望 200 通过；A 换用 {4,9}，仅解除工单1 的封闭"
req POST /work-orders/1/accept '{"version":2}'

step "9. 前台看板：A、C 可开放；B 仍被工单2 封(区域2,3)；D 仍被工单2 经共用区5 封闭"
req GET /front-desk/board

step "10. 工单2 按 version=1 验收通过 -> 全部线路恢复可开放，B 换用 {5,6}"
req POST /work-orders/2/accept '{"version":1}'
req GET /front-desk/board

echo
echo "演示完成。也可打开 $BASE/docs 在 Swagger UI 中按同样顺序操作。"
