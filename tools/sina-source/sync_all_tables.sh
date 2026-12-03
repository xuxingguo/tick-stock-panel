#!/bin/bash
# 依次跑完财务剩余三表：等当前任务结束 -> 触发下一张 -> 等待 -> 循环
API="http://127.0.0.1:3018/api"
COOKIE="/tmp/tsp_cookie.txt"

login() {
  curl -s -c "$COOKIE" -X POST "$API/auth/login" -H "Content-Type: application/json" \
    -d '{"password":"tsp123456"}' >/dev/null 2>&1
}

status() {
  curl -s -b "$COOKIE" "$API/financials/status" --max-time 20 2>/dev/null
}

# 等待 syncing=False，最多 maxloop 轮（每轮 20 秒）
wait_idle() {
  local label="$1" maxloop="$2" i st
  for i in $(seq 1 "$maxloop"); do
    st=$(status | python -c "
import sys,json
try: d=json.load(sys.stdin)
except Exception: print('parse_error'); raise SystemExit
t=d['tables']
print('syncing=%s ' % d.get('syncing') + ' '.join('%s=%d'%(k,v['rows']) for k,v in t.items()))
" 2>/dev/null)
    echo "[$(date +%H:%M:%S)] $label | $st"
    case "$st" in
      *"syncing=False"*) return 0 ;;
    esac
    sleep 20
  done
  return 1
}

run_table() {
  local table="$1"
  echo "=== 触发 $table ==="
  curl -s -b "$COOKIE" -X POST "$API/financials/sync/$table" --max-time 30
  echo
  wait_idle "$table" 70
}

login
echo "[$(date +%H:%M:%S)] 等待当前任务(income)结束"
wait_idle "income'idle" 60

run_table balance_sheet
run_table cash_flow

echo "=== 最终状态 ==="
status | python -c "
import sys,json
d=json.load(sys.stdin)
print('syncing:',d.get('syncing'))
for k,v in d['tables'].items(): print('  %-14s rows=%-9d symbols=%d' % (k,v['rows'],v['symbols']))
print('last_sync:',d.get('last_sync'))
"
echo "ALL DONE"
