#!/usr/bin/env python3
"""重置（/admin/reset）专项自测：TRUNCATE 清库、持锁 503 回滚、解锁后重领。

需要能直连被测 PostgreSQL（用于模拟"未结束的读写事务"），环境变量：
  BASE_URL     默认 http://localhost:8000
  DATABASE_URL 默认 postgresql://app:app@localhost:5432/waybills

用法: python3 scripts/reset_test.py [BASE_URL]
"""
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor

import httpx
import psycopg

BASE = sys.argv[1] if len(sys.argv) > 1 else os.environ.get("BASE_URL", "http://localhost:8000")
DSN = os.environ.get("DATABASE_URL", "postgresql://app:app@localhost:5432/waybills")

client = httpx.Client(base_url=BASE, timeout=15)
passed = 0

INITIAL_STATE = {
    "switched": False, "max_no": None, "old_cursor": 1, "new_cursor": None,
    "old_remaining": None, "new_remaining": 0, "old_need": None,
    "new_need": None, "switched_at": None,
}


def check(name, cond, extra=""):
    global passed
    if not cond:
        print(f"FAIL  {name}  {extra}")
        sys.exit(1)
    passed += 1
    print(f"ok    {name}")


def claim(side, expect=201):
    r = client.post("/claims", json={"side": side})
    assert r.status_code == expect, f"claim {side} -> {r.status_code}: {r.text}"
    return r.json() if r.status_code == 201 else None


def write(side, number, cargo="测试货物", expect=201):
    r = client.post("/waybills", json={"side": side, "number": number, "cargo": cargo})
    assert r.status_code == expect, f"write {side}#{number} -> {r.status_code}: {r.text}"
    return r.json() if r.status_code == 201 else None


def reset(expect=200):
    t = time.monotonic()
    r = client.post("/admin/reset")
    dt = time.monotonic() - t
    assert r.status_code == expect, f"reset -> {r.status_code}: {r.text}"
    return r, dt


def state():
    return client.get("/state").json()


def snapshot():
    return {
        "state": state(),
        "claims": client.get("/claims").json(),
        "waybills_old": client.get("/waybills", params={"side": "old"}).json(),
        "waybills_new": client.get("/waybills", params={"side": "new"}).json(),
    }


def db():
    """autocommit 连接，用于预置数据 / 查询序列。"""
    return psycopg.connect(DSN, autocommit=True)


def db_tx():
    """显式事务连接，用于模拟未结束的读写事务；调用方负责 commit/rollback/close。"""
    conn = psycopg.connect(DSN)
    conn.execute("BEGIN")
    return conn


def check_reset_empty(label):
    st = state()
    check(f"{label}: 分配器状态恢复初始值", st["allocator"] == INITIAL_STATE, str(st["allocator"]))
    check(f"{label}: 两张运单表清空",
          client.get("/waybills", params={"side": "old"}).json() == []
          and client.get("/waybills", params={"side": "new"}).json() == [])
    check(f"{label}: 领号台账清空", client.get("/claims").json() == [])


def main():
    # ---------- 0. TRUNCATE：大量历史数据也瞬时清空，自增 id 回到 1 ----------
    with db() as conn:
        conn.execute("SELECT 1")  # 连接可用性
    reset()
    with db() as conn:
        conn.execute(
            "INSERT INTO number_claims (side, number, status)"
            " SELECT 'old', g, 'written' FROM generate_series(1, 50000) AS g"
        )
        conn.execute(
            "INSERT INTO waybills_old (number, cargo)"
            " SELECT g, '历史货' FROM generate_series(1, 50000) AS g"
        )
    r, dt = reset()
    check(f"0: 5 万行台账下重置仍快速完成({dt*1000:.0f}ms)", dt < 2.0, f"{dt:.3f}s")
    check_reset_empty("0")
    with db() as conn:
        seq = conn.execute(
            "SELECT last_value, is_called FROM number_claims_id_seq"
        ).fetchone()
    check("0: RESTART IDENTITY 使台账自增 id 回到初始", seq == (1, False), str(seq))
    first = claim("old")
    with db() as conn:
        row = conn.execute(
            "SELECT id, side, number FROM number_claims"
        ).fetchone()
    check("0: 重置后首个领号从 1 开始且台账 id=1",
          first["number"] == 1 and row == (1, "old", 1), f"{first} {row}")

    # ---------- 1. 持锁的读写事务挡住清空：快速 503、数据原样、不排队 ----------
    reset()
    claim("old")                      # 1
    claim("old")                      # 2
    write("old", 1, "已写单")
    before = snapshot()
    with db() as conn:
        seq_before = conn.execute(
            "SELECT last_value, is_called FROM number_claims_id_seq"
        ).fetchone()

    holder = db_tx()
    holder.execute(
        "SELECT number FROM number_claims WHERE side = 'old' AND number = 1 FOR UPDATE"
    )
    try:
        r, dt = reset(expect=503)
        check(f"1: 持锁时重置快速退回 503({dt*1000:.0f}ms)", dt < 1.5, f"{dt:.3f}s")
        check("1: 503 带 Retry-After（可重试）", r.headers.get("retry-after") == "1",
              str(dict(r.headers)))
        after_fail = snapshot()
        check("1: 失败重置整体回滚，三表与状态完全不变",
              after_fail == before, f"{after_fail} != {before}")
        with db() as conn:
            seq_after = conn.execute(
                "SELECT last_value, is_called FROM number_claims_id_seq"
            ).fetchone()
        check("1: 失败重置也不改动台账自增序列", seq_after == seq_before,
              f"{seq_after} != {seq_before}")

        # 持锁期间：领号照常（不排在重置后面等锁）
        t = time.monotonic()
        c = claim("old")
        dt_claim = time.monotonic() - t
        check(f"1: 持锁期间领号照常成功且快速({dt_claim*1000:.0f}ms)",
              c["number"] == 3 and dt_claim < 1.5, f"{c} {dt_claim:.3f}s")

        # 持锁期间：查询照常
        t = time.monotonic()
        q_state = client.get("/state")
        q_claims = client.get("/claims")
        q_wb = client.get("/waybills", params={"side": "old"})
        dt_query = time.monotonic() - t
        check(f"1: 持锁期间查询照常成功且快速({dt_query*1000:.0f}ms)",
              q_state.status_code == q_claims.status_code == q_wb.status_code == 200
              and dt_query < 1.5, f"{dt_query:.3f}s")

        # 持锁期间：并发领号也照常（未切换时旧库不限量）
        with ThreadPoolExecutor(max_workers=8) as ex:
            results = list(ex.map(lambda _: client.post("/claims", json={"side": "old"}),
                                  range(8)))
        check("1: 持锁期间 8 个并发领号全部成功",
              all(x.status_code == 201 for x in results),
              str([x.status_code for x in results]))
        nums = sorted(x.json()["number"] for x in results)
        check("1: 持锁期间并发领号号段连续不重复",
              nums == list(range(4, 12)), str(nums))

        # 连续多次重置都快速 503（证明不会把请求积压在锁队列里）
        times = [reset(expect=503)[1] for _ in range(3)]
        check("1: 连续 3 次重置均快速 503（无锁队列积压）",
              all(t < 1.5 for t in times), str([round(t, 3) for t in times]))
    finally:
        holder.rollback()
        holder.close()

    reset()
    check_reset_empty("1: 解锁后")
    first = claim("old")
    check("1: 解锁清库后重新领号从 1 开始", first["number"] == 1, str(first))

    # ---------- 1b. 已切换状态下失败重置：配额/游标/切换时间原样保留 ----------
    reset()
    claim("old")                                  # 1
    client.post("/switch", json={"max_no": 50, "old_need": 2, "new_need": 2})
    claim("new")                                  # 50
    switched_before = snapshot()
    check("1b: 前置状态确为已切换", switched_before["state"]["allocator"]["switched"] is True)

    holder = db_tx()
    holder.execute(
        "SELECT number FROM number_claims WHERE side = 'new' AND number = 50 FOR UPDATE"
    )
    try:
        reset(expect=503)
        check("1b: 失败重置不改动切换态（配额/游标/时间均保留）",
              snapshot() == switched_before, str(snapshot()))
        c = claim("new")
        check("1b: 持锁期间新库领号照常（配额扣减）", c["number"] == 49, str(c))
    finally:
        holder.rollback()
        holder.close()

    reset()
    check_reset_empty("1b: 解锁后")
    check("1b: 重置后回到未切换态，新库不能领号",
          client.post("/claims", json={"side": "new"}).status_code == 409)

    # ---------- 2. 普通只读语句的未结束事务同样挡住清空（TRUNCATE 语义） ----------
    reset()
    claim("old")
    reader = db_tx()
    reader.execute("SELECT count(*) FROM number_claims")   # 只拿 AccessShare
    try:
        _, dt = reset(expect=503)
        check(f"2: 仅有 SELECT 的未结束事务也快速挡住重置({dt*1000:.0f}ms)", dt < 1.5)
        check("2: 该事务提交前数据未变", len(client.get("/claims").json()) == 1)
    finally:
        reader.rollback()
        reader.close()
    reset()
    check_reset_empty("2: 只读事务结束后")

    # ---------- 3. 已锁住旧台账并写单的未提交事务：重置 503，提交后重置清空不残留 ----------
    reset()
    claim("old")   # 1
    claim("old")   # 2
    writer = db_tx()
    writer.execute(
        "SELECT number FROM number_claims WHERE side = 'old' AND number = 2 FOR UPDATE"
    )
    writer.execute(
        "UPDATE number_claims SET status = 'written', written_at = now()"
        " WHERE side = 'old' AND number = 2"
    )
    writer.execute("INSERT INTO waybills_old (number, cargo) VALUES (2, '持锁写单')")
    try:
        _, dt = reset(expect=503)
        check(f"3: 持锁写单事务挡住重置，快速 503({dt*1000:.0f}ms)", dt < 1.5)
        check("3: 未提交运单对查询不可见（重置未误删/误保留）",
              client.get("/waybills", params={"side": "old"}).json() == [])
        check("3: 失败重置后台账与状态未变",
              len(client.get("/claims").json()) == 2
              and state()["allocator"]["old_cursor"] == 3)
    finally:
        writer.commit()
        writer.close()
    check("3: 该写单事务提交后运单存在（重置此前未生效）",
          [w["number"] for w in client.get("/waybills", params={"side": "old"}).json()] == [2])
    reset()
    check("3: 随后重置成功，已提交的持锁写单也不残留运单",
          client.get("/waybills", params={"side": "old"}).json() == [])
    check_reset_empty("3")
    first = claim("old")
    check("3: 清库后重新领号为 1", first["number"] == 1, str(first))

    print(f"\n全部 {passed} 项重置专项自测通过")


if __name__ == "__main__":
    main()
