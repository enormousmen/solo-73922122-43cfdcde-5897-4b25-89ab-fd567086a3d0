#!/usr/bin/env bash
# 演示 /admin/reset 在"未结束的读写事务持锁"时的行为：
#   1) 持锁 -> 重置快速退回可重试的 503，三张表与发号状态原封不动；
#   2) 持锁期间 -> 领号与查询照常（不会排在重置后面等锁）；
#   3) 解锁 -> 重置成功，三张表一起清空、发号状态回到初始值，重新领号从 1 开始。
#
# 前置：docker compose up -d --build（api:8000 与 db:5432 已就绪）
# 用法：./examples/reset-demo.sh
# 无 Docker 时可用 PSQL_BIN 指向本机 psql（或固定了 DSN 的包装脚本），例如：
#   printf '#!/bin/sh\nexec psql -X -v ON_ERROR_STOP=1 "postgresql://app:app@localhost:5432/waybills" "$@"\n' > /tmp/pg.sh
#   chmod +x /tmp/pg.sh && PSQL_BIN=/tmp/pg.sh ./examples/reset-demo.sh
set -euo pipefail

BASE="${BASE:-http://localhost:8000}"
DB_SERVICE="${DB_SERVICE:-db}"
DB_USER="${DB_USER:-app}"
DB_NAME="${DB_NAME:-waybills}"
HOLD_SECONDS="${HOLD_SECONDS:-6}"

# 执行 SQL：默认进 compose 的 db 容器；可用 PSQL_BIN 覆盖为单个可执行文件
if [ -n "${PSQL_BIN:-}" ]; then
  psql_db() { "$PSQL_BIN" "$@"; }
else
  psql_db() {
    docker compose exec -T -e PGPASSWORD="${PGPASSWORD:-app}" \
      "$DB_SERVICE" psql -X -v ON_ERROR_STOP=1 -U "$DB_USER" -d "$DB_NAME" "$@"
  }
fi

request() {  # request <方法> <路径> [JSON体] -> 日志到 stderr，状态码到 stdout
  local method="$1" path="$2" body="${3:-}" out code
  if [ -n "$body" ]; then
    out="$(curl -sS -X "$method" "$BASE$path" -H 'Content-Type: application/json' \
      -d "$body" -w $'\n%{http_code}')"
  else
    out="$(curl -sS -X "$method" "$BASE$path" -w $'\n%{http_code}')"
  fi
  code="${out##*$'\n'}"
  {
    echo "==> $method $path ${body}"
    echo "    ${out%$'\n'*}"
    echo "    HTTP $code"
  } >&2
  printf '%s\n' "$code"
}

expect() {  # expect <期望状态码> <实际状态码> <说明>
  [ "$2" = "$1" ] || { echo "FAIL: $3（期望 HTTP $1，实际 $2）"; exit 1; }
  echo "ok    $3"
}

echo "###### 0. 清库并准备数据：领号 #1、#2，用 #1 写单"
expect 200 "$(request POST /admin/reset)" "初始重置成功"
request POST /claims '{"side":"old"}' >/dev/null
request POST /claims '{"side":"old"}' >/dev/null
request POST /waybills '{"side":"old","number":1,"cargo":"钢材 20 吨"}' >/dev/null

echo ""
echo "###### 1. 开一个未结束的读写事务，锁住旧台账记录（模拟值班员正在手工处理）"
HOLD_SQL="BEGIN;
SELECT number, status FROM number_claims
 WHERE side = 'old' AND number = 1
   FOR UPDATE;            -- 持有该行的行锁，事务保持打开
SELECT pg_sleep(${HOLD_SECONDS});    -- 保持持锁状态，给演示留出窗口
ROLLBACK;                 -- 释放锁，不留下任何改动"
echo "--- 发送的 SQL ---"
printf '%s\n' "$HOLD_SQL"
( printf '%s\n' "$HOLD_SQL" | psql_db >/dev/null ) &
HOLDER_PID=$!

# 等持锁事务真正跑起来（pg_sleep 在执行 => FOR UPDATE 已生效）
for _ in $(seq 1 100); do
  sleep 0.1
  running="$(psql_db -tAc \
    "SELECT count(*) FROM pg_stat_activity
      WHERE datname = current_database() AND state = 'active'
        AND query LIKE '%pg_sleep%'" | tr -d '[:space:]')"
  [ -n "$running" ] && [ "$running" != "0" ] && break
done
echo "（持锁事务已就绪，后台 pid=$HOLDER_PID）"

echo ""
echo "###### 2. 持锁时重置：快速退回 503（可重试），本次重置整体撤销"
START=$(date +%s%N)
CODE="$(request POST /admin/reset)"
ELAPSED_MS=$(( ( $(date +%s%N) - START ) / 1000000 ))
expect 503 "$CODE" "持锁时重置退回 503"
echo "      （耗时 ${ELAPSED_MS}ms，未在锁队列里等待）"

echo ""
echo "###### 3. 失败重置没有改动任何数据；持锁期间领号/查询照常"
request GET /state >/dev/null
request GET /claims >/dev/null
request GET '/waybills?side=old' >/dev/null
expect 201 "$(request POST /claims '{"side":"old"}')" "持锁期间领号仍成功"

echo ""
echo "###### 4. 持锁事务回滚（解锁），再重置：三表一起清空并恢复初始发号状态"
wait "$HOLDER_PID"
echo "（解锁完成）"
CODE="$(request POST /admin/reset)"
expect 200 "$CODE" "解锁后重置成功"
request GET /state >/dev/null
request GET /claims >/dev/null
request GET '/waybills?side=old' >/dev/null
request GET '/waybills?side=new' >/dev/null

echo ""
echo "###### 5. 清库后重新领号：从 1 开始"
BODY="$(curl -sS -X POST "$BASE/claims" -H 'Content-Type: application/json' \
  -d '{"side":"old"}' -w $'\n%{http_code}')"
CODE="${BODY##*$'\n'}"
echo "==> POST /claims {\"side\":\"old\"}"
echo "    ${BODY%$'\n'*}"
echo "    HTTP $CODE"
expect 201 "$CODE" "重置后重新领号成功"
case "${BODY%$'\n'*}" in
  *'"number":1'*) echo "ok    清库后重新领号从 1 开始" ;;
  *) echo "FAIL: 清库后重新领号未从 1 开始"; exit 1 ;;
esac

echo ""
echo "演示完成。"
