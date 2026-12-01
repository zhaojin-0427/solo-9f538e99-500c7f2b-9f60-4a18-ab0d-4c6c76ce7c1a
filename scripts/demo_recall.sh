#!/usr/bin/env bash
# 岩点批次召回剧情演示（对应 README 第三节的 /docs 点击顺序）：
#   补登现用批号 -> 开工单计划用召回批 -> 登记召回批号并看影响面
#   -> 看板注明召回批号、召回/在办封闭线路均不可开放
#   -> 召回下验收被 409 退回（旧线用料与落地区不变）
#   -> 改填其他批次（版号 +1）-> 旧版号再被退回 -> 新版号验收通过 -> 换用新用料、线路恢复开放
# 用法：./scripts/demo_recall.sh [BASE_URL]   默认 http://localhost:8000
set -u

BASE="${1:-http://localhost:8000}"
PY="python3 -m json.tool"
RECALL_BATCH="YD-REC-2024-07"
SAFE_BATCH="YD-OK-2024-09"

step() { printf '\n==================== %s ====================\n' "$1"; }

# 带状态码的请求，输出 "HTTP <code>" 与响应体
req() {
  local method="$1" path="$2" body="${3:-}"
  if [ -n "$body" ]; then
    curl -sS -o /tmp/demo_recall_resp.json -w 'HTTP %{http_code}\n' -X "$method" \
      -H 'Content-Type: application/json' -d "$body" "$BASE$path"
  else
    curl -sS -o /tmp/demo_recall_resp.json -w 'HTTP %{http_code}\n' -X "$method" "$BASE$path"
  fi
  $PY /tmp/demo_recall_resp.json
}

step "0. 重置为演示初始数据（线路A{1,2}/YD-A-100  B{2,3}/YD-REC-2024-07  C{7,8}/YD-C-200  D{5}/YD-D-300）"
req POST /admin/reset

step "1. 线路列表：每条线已带『现用岩点批号 hold_batches』（补登数据）"
req GET /routes

step "2. 补登线路D 现用批号：现场清点发现 D 也装了 $RECALL_BATCH（补登只记录现状）"
req PUT /routes/4/hold-batches "{\"hold_batches\":[\"YD-D-300\",\"$RECALL_BATCH\"]}"

step "3. 看板：召回尚未登记，四条线全部可开放（补登批号本身不触发停用）"
req GET /front-desk/board

step "4. 线路A 开工换线单 #1：新线落地区 {4,5}，新线用料计划用召回批 $RECALL_BATCH（version=1）"
req POST /routes/1/work-orders "{\"zones\":[4,5],\"hold_batches\":[\"$RECALL_BATCH\"]}"

step "5. 登记召回批号 $RECALL_BATCH（库管收到召回通知）-> 影响面：仍装该批的线路 B、D；计划用该批的在办单 #1"
req POST /recalls "{\"batch\":\"$RECALL_BATCH\",\"notice\":\"岩点批次脆裂风险，厂商召回，立即停用并排查\"}"

step "6. 前台看板：仅线路C 可开放；B/D 带 recall_hits 召回标注；A 被在办单封闭且 planned_recall_hits 注明计划用料含召回"
req GET /front-desk/board

step "7. 验收人按所见 version=1 验收工单 #1（新线用料仍含召回批）-> 期望 409 退回"
req POST /work-orders/1/accept '{"version":1}'

step "8. 退回后查线路A：旧线岩点批号 [YD-A-100] 与落地区 [1,2] 保持原样"
req GET /routes/1

step "9. 改填工单 #1 新线岩点批号为安全批 $SAFE_BATCH（只改批号）-> version 1 -> 2，历史批号留痕"
req PATCH /work-orders/1 "{\"hold_batches\":[\"$SAFE_BATCH\"]}"

step "10. 验收人手里仍是改单前的 version=1 -> 期望 409（批号改填也计入单据版号）"
req POST /work-orders/1/accept '{"version":1}'

step "11. 按最新版号 version=2 验收 -> 期望 200 通过；此时才换用新线用料"
req POST /work-orders/1/accept '{"version":2}'

step "12. 查线路A：落地区已换 [4,5]、岩点批号已换 [$SAFE_BATCH]，无召回标注"
req GET /routes/1

step "13. 召回影响面刷新：仍装召回批的只剩线路 B、D；计划用该批的在办单已为空（#1 已验收换批）"
req GET /recalls/1

step "14. 最终看板：线路A、C 可开放；线路B、D 仍因已装召回批不可开放（等待各自换线验收）"
req GET /front-desk/board

echo
echo "召回剧情演示完成。也可打开 $BASE/docs 在 Swagger UI 中按同样顺序操作。"
echo "自动化断言版剧情（含并发召回/验收竞速）：python3 scripts/recall_e2e_check.py $BASE"
