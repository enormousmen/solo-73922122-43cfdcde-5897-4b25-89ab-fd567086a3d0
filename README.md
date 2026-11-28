# 运单号并行发放切换演练（FastAPI + PostgreSQL）

运单库迁移演练：切换前只有旧库领号，切换瞬间划定两段互不重叠的新号区间，
之后新旧两库短期并行开单，合库时单号不撞。

## 核心设计

**号段划分**：单号为正整数。切换前旧库从游标 `old_cursor`（自 1 起）递增领号，
领到号可以稍晚再写单。值班员提交切换请求 `(max_no, old_need, new_need)` 时：

- 已领出的号为 `[1, old_cursor-1]`（含已写单与已领待写），剩余可用 `free = max_no - (old_cursor-1)`；
- `free < old_need + new_need` → **整体拒绝切换**，状态不变：旧库照常领号，新库仍不能领；
- 否则切换成功：
  - 旧库继续从 `old_cursor` 向上领，**限额 `old_need` 个** → 区间 `[old_cursor, old_cursor+old_need-1]`；
  - 新库从 `max_no` 向下领，**限额 `new_need` 个** → 区间 `[max_no-new_need+1, max_no]`；
  - 两区间互不重叠，且都高于全部已领/已写旧号 ⇒ 新号不会占用已写单或已领待写的号；
  - 切换前旧库已领未写的号，切换后仍可正常写单（台账状态与切换标志无关）。

**并发正确性**（切换与领号并发竞争时同样成立）：

- 所有领号/切换在同一事务内对单行状态表 `allocator_state` 加行锁串行化，
  因此"检查配额 → 发号 → 推进游标"是原子的；并发下每个号只发一次；
- 切换的"计算剩余 → 校验 → 写配额"也在同一把行锁内完成，
  与并发领号要么完全在其前、要么完全在其后，不存在中间态；
- 数据库唯一约束兜底：`number_claims(side, number)` 唯一（同侧同号只发一次）、
  `(side, idempotency_key)` 唯一（幂等重试不重复耗号）、运单表主键唯一；
- 行锁获取一律 `FOR UPDATE NOWAIT` 快速失败，由应用层做有界指数退避重试
  （`_run_serialized`，默认 200 次，约 1ms 起抖动退避）。临界区仅百微秒级，
  重试成本极低；同时避免数据库后端在锁队列中睡眠，对锁唤醒信号异常的环境也免疫；
- 重试耗尽返回 503（可安全重试），业务拒绝返回 409。

**重置（演练清库重跑）** `POST /admin/reset`：

- 三张表（`waybills_old`、`waybills_new`、`number_claims`）用**一条
  `TRUNCATE ... RESTART IDENTITY`** 集合操作清空，不做逐行 `DELETE`：
  单条语句同时作用于三表，要么全清、要么不清；`RESTART IDENTITY` 让台账自增 id
  也回到初始值；同一事务内把 `allocator_state` 恢复初始值（未切换、`old_cursor=1`、
  配额/切换字段置空、`new_remaining=0`、`switched_at=NULL`）；
- 与领号/切换的互斥仍由状态行 `FOR UPDATE NOWAIT` 保证；清库前再用
  **`LOCK TABLE ... IN ACCESS EXCLUSIVE MODE NOWAIT`** 一次性锁住三张表。
  `TRUNCATE` 需要 `ACCESS EXCLUSIVE`，只要存在**未结束的读写事务**
  （持有台账行锁、有未提交写入，甚至只是一个未结束的只读快照）就会冲突；
- 锁冲突时**不重试、不排队**：立即回滚整个重置事务（清空与状态修改全部撤销、
  锁全部释放）并返回 **503 + `Retry-After: 1`**，值班员可稍后重试。
  由于锁请求是 `NOWAIT`，重置不会在数据库里留下等待锁的后端，
  持锁期间的领号/查询照常进行、不会排在重置后面；
- 重置不自动重试（与其它端点相反）：锁冲突意味着确实有人在用表，
  快速失败比让客户端长时间挂起更合适；成功时三张表一起清空、发号状态同时复位；
- **适用范围**：`NOWAIT` 只用于重置自身的加锁，因此重置永不排队、也永不被
  长时间占用数据库后端。普通领号/写单仍是阻塞式取锁：若重置正在成功提交的
  短暂窗口内到达，它们会短暂等待后继续（本机"6 路领号 + 连续 10 次重置"混战实测
  p50≈5ms、最坏≈0.3s）；反过来，若已有长时间未结束事务占着表，普通请求本就会
  等待该事务，这与重置无关（重置此时已 503 退出，不会加剧排队）；
- 已被写单事务锁住的旧台账记录：若该事务未结束，重置 503 且其未提交运单不可见；
  该事务提交后若仍有运单，重置成功时会被一并清空，不会留下运单。


## 目录结构

```
app/
  main.py        # FastAPI 端点与分配/切换/重置逻辑
  db.py          # 连接池、启动时幂等建表
  schema.sql     # DDL（compose 初始化与应用自检共用）
scripts/
  selftest.py          # 功能自测（27 项断言）
  concurrency_test.py  # 并发自测（16 项断言，asyncio 并发客户端）
  reset_test.py        # 重置专项自测（40 项断言，含持锁 503/回滚/解锁重领）
examples/
  api-requests.sh      # 可运行的 curl 全流程示例（含结束清库重跑）
  reset-demo.sh        # 持锁时重置退回 503、领号照常、解锁后清库重领的演示
  reset-lock-demo.sql  # 上述演示的 SQL 部分：开事务锁台账 20s 后 ROLLBACK
docker-compose.yml     # db(postgres:16) + api 一键启动
Dockerfile             # 应用镜像
```

## 运行

```bash
docker compose up --build -d     # 启动 postgres + api(8000)
curl http://localhost:8000/health
```

## API 一览

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/claims` | 领号 `{side: old\|new, idempotency_key?}` → 201/409 |
| POST | `/waybills` | 写单 `{side, number, cargo}`，须为已领待写状态 → 201/409 |
| POST | `/switch` | 切换 `{max_no, old_need, new_need}` → 200（含两段区间）/409 |
| GET | `/state` | 分配器状态与领号/写单计数 |
| GET | `/claims`、`/waybills?side=` | 台账与运单查询（核验用） |
| POST | `/admin/reset` | 【仅演练】清空重来：三表 TRUNCATE + 状态复位 → 200；被未结束事务挡住 → 503（可重试） |

可运行示例：`./examples/api-requests.sh`、`./examples/reset-demo.sh`（先 `docker compose up`）。

## 重置的锁语义（为什么持锁时返回 503 而不是等待）

`TRUNCATE` 要求目标表上的 `ACCESS EXCLUSIVE` 锁，它与任何未结束事务持有的锁
（`SELECT ... FOR UPDATE` 的 `RowShareLock`、写入的 `RowExclusiveLock`、
甚至普通查询的 `AccessShareLock`）都不兼容。若按普通 `DELETE` 或阻塞式 `TRUNCATE`
处理，重置会排在锁队列里，后续领号/查询又会排在重置后面，整条业务被一个手工事务拖死。

因此重置的加锁顺序是：

```sql
BEGIN;
SELECT ... FROM allocator_state WHERE id = TRUE FOR UPDATE NOWAIT;      -- 与领号/切换互斥
LOCK TABLE waybills_old, waybills_new, number_claims
     IN ACCESS EXCLUSIVE MODE NOWAIT;                                   -- 与所有未结束事务互斥
TRUNCATE waybills_old, waybills_new, number_claims RESTART IDENTITY;    -- 三表原子清空
UPDATE allocator_state SET switched = FALSE, max_no = NULL, old_cursor = 1,
       new_cursor = NULL, old_remaining = NULL, new_remaining = 0,
       old_need = NULL, new_need = NULL, switched_at = NULL WHERE id = TRUE;
COMMIT;   -- 任一步 NOWAIT 失败 => 整个事务回滚，接口返回 503 + Retry-After: 1
```

`NOWAIT` 让冲突在毫秒内暴露：重置直接失败退出，数据库里不留等待锁的后端，
持锁事务的提交/回滚也不会被重置阻塞。值班员看到 503 后稍后重试即可。

## 自测

```bash
pip install -r requirements-dev.txt     # httpx；pgserver 仅用于无 Docker 时本地起 PG
python scripts/selftest.py              # 功能流程：领号/写单/拒绝切换/切换/并行领号/幂等
python scripts/concurrency_test.py      # 并发：切换与领号竞争、配额精确、同号并发写单
# 重置专项（需直连数据库以模拟未结束事务；DSN 与 BASE_URL 可配）：
DATABASE_URL=postgresql://app:app@localhost:5432/waybills \
  python scripts/reset_test.py          # 默认 BASE_URL=http://localhost:8000
```

### 实测结果（本机自测，真实 PostgreSQL 16.2）

- 功能自测 **27/27 通过**（多轮）；
- 并发自测 **16/16 通过 × 15 轮**：30 个领号与切换同刻竞争，号段互不重叠、
  配额精确消耗、切换前已领待写号切换后可写、同号 8 并发写单恰好 1 个成功、
  号不足时切换被拒且旧库 10 个并发领号全部成功；
- 重置专项 **40/40 通过**：
  - 5 万行台账下 TRUNCATE 重置约 30ms（不再逐行删除），自增 id 从 1 重新开始；
  - 未结束的写事务持锁台账行时，重置约 3ms 返回 503 并带 `Retry-After`，
    三表、发号状态与台账自增序列**完全不变**；连续多次重置均快速 503，
    数据库内无等待锁的后端；
  - 持锁期间领号、查询、8 个并发领号全部照常成功，不排在重置后面；
  - 仅含 `SELECT` 的未结束事务同样快速挡住重置（TRUNCATE 语义）；
  - 持锁写单事务提交后再重置，其运单被一并清空，无残留；
  - 已切换状态下失败重置，配额/游标/`switched_at` 原样保留；
  - 解锁后重置成功：三表一起清空、状态回到初始值、重新领号从 1 开始；
- 混战压测：每轮 15 领号 + 3 切换 + 2 重置 + 5 查询并发，共 20 轮，零异常，
  台账无重复、`old_cursor` 与已领数始终一致；20 个并发重置在持锁时全部快速 503，
  解锁后首个重置成功。
- 另做 30 轮"切换被拒+并发领号"压力循环，全部通过。

### 本沙箱环境备注（不影响交付物）

本开发沙箱禁止跨进程信号（`kill` 一律 EACCES，PostgreSQL 日志实锤
`could not send signal: Permission denied`），会破坏 PG 的锁唤醒机制
（等待者依赖 SIGUSR1 唤醒，丢失后只能靠一次性 deadlock 闹钟兜底，
闹钟过后授予才到达的等待将永久睡眠）。这正是锁等待改用
`NOWAIT + 应用层重试`的原因之一：数据库后端从不睡眠，对该类环境免疫。
正常 Docker 宿主机信号机制完整，两种写法都能正确工作。
另外本沙箱有 256 的 pid 上限，压测客户端因此使用 asyncio 单线程并发。

## 未完成项 / 后续可做

- 本沙箱无 Docker，compose/Dockerfile 未实际构建运行（已静态校验；
  应用与真实 PostgreSQL 的完整功能、并发与重置测试均在本机直接跑通）；
  镜像与 compose 文件未改动，沿用原有数据卷 `pgdata`，`docker compose up --build -d` 即可启动；
- 新库写单目前也只校验本侧台账，未做"合库后新旧运单表合并"的后续演练；
- 未接认证鉴权（演练内网接口）；`/admin/reset` 生产应删除或加保护
  （当前无鉴权，任何可达客户端都能清库）；
- 未做请求级超时/限流与锁等待可观测指标（重试次数、耗时直方图）；
- 幂等键并发首发的极端竞争依赖唯一索引兜底，冲突方会经历一次事务回滚后重读，
  未做更细的 409 语义区分；
- 重置返回 503 时未区分"具体是谁在持锁"（只给通用提示与 `Retry-After`），
  值班员需自行排查未结束事务；如需更友好，可在 503 响应中附带 `pg_stat_activity` 摘要。
