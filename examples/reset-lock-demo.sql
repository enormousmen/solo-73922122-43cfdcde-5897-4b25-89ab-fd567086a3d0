-- 重置持锁行为演示（SQL 部分）
--
-- 目的：展示 POST /admin/reset 在"未结束的 PostgreSQL 读写事务"持锁时的表现。
-- 用法（docker compose 环境）：
--   # 终端 A：开一个事务锁住旧台账记录并保持 20 秒
--   docker compose exec db psql -U app -d waybills -f /dev/stdin < examples/reset-lock-demo.sql
--   # 终端 B：在持锁期间调用重置，应快速返回 503；随后领号照常
--   curl -i -X POST localhost:8000/admin/reset
--   curl -i -X POST localhost:8000/claims -H 'Content-Type: application/json' -d '{"side":"old"}'
--
-- 说明：本文件只读 + 持锁，最后 ROLLBACK，不会修改任何数据。

\set ON_ERROR_STOP on

BEGIN;

-- 1) 锁住一条旧台账记录（行锁 -> number_claims 上的 RowShareLock）
--    这会与重置请求的 ACCESS EXCLUSIVE 冲突。
SELECT number, status
  FROM number_claims
 WHERE side = 'old' AND number = 1
   FOR UPDATE;

-- 2) 持锁 20 秒，给另一个终端留出调用重置 / 领号 / 查询的窗口。
--    在此期间：
--      POST /admin/reset  -> 503 + Retry-After（本次重置整体回滚）
--      POST /claims       -> 201（领号照常，不排在重置后面）
--      GET  /state|/claims|/waybills -> 200
SELECT pg_sleep(20);

-- 3) 释放锁，不留下任何改动。
ROLLBACK;
