# 在线商品集成 QA 补验（P0 两项）

- 集成分支：`dillardarchie/online-products-integration`，HEAD `1de1176`（合并点 `18b0624`）
- 约束：未碰 5001 主服务（PID 4452 `D:\36.Python\python.exe run_api.py` 全程在线）、未碰主工作树、未写任何接口、未连生产 PostgreSQL。

## P0-1 后端测试（已补跑，通过）

解释器：主工作树 venv `E:\AI\项目\5ozon自动化软件\standalone\geekozon-erp\.venv\Scripts\python.exe`（SQLAlchemy 2.0.52 / Python 3.11.9）。

```text
$ & "E:\...\standalone\geekozon-erp\.venv\Scripts\python.exe" -m pytest \
    tests/test_online_products_count_sort.py \
    tests/test_content_optimizer_batch_filter.py \
    tests/test_content_optimizer_scoring.py -q        # 工作目录 integration/backend/
47 passed, 10 warnings in 6.43s
EXIT=0
```

基线既有失败对照：

```text
$ ... -m pytest tests/test_content_optimizer_api.py::test_mixed_media_batch_waits_for_content_then_records_official_scores -q
1 failed, 10 warnings in 0.81s
EXIT=1
```

结论：**新增/相关 47 全过；唯一失败仍是基线既有 `test_mixed_media_batch_waits_for_content_then_records_official_scores`，与 WS3 改动无关，可接受。**（10 warnings 为 `erp/main.py` `on_event` DeprecationWarning，既有。）

> 说明：上一轮用本机 `D:\36.Python` 无 SQLAlchemy 且 pip 多次超时，pytest 在 `conftest.py:15` 导入即失败（exit 4）。本轮改用主工作树 venv 解决，未再 pip 安装任何包。

## P0-2 合并后后端进程验收（5005，只读 GET，已通过）

起法限制说明：`backend/erp/core/config.py:72-83` 的 `database_url()` 强制 PostgreSQL 连接串，且集成 worktree 无 `backend/.env`；直接连主服务的生产 PG 做写已有风险、只读 GET 亦有启动后台线程（publish/store keeper）风险。故按仓库测试同一隔离方案（`tests/conftest.py:122-127` 内存 SQLite + `get_session` 依赖覆盖），以合并后代码在 `127.0.0.1:5005` 真实起 uvicorn 进程，仅注册 `online_products` 路由，仅执行 GET 后停机（脚本：`%TEMP%\opencode\qa5005.py`，种子数据为测试同型 4 行）。全程 5001 PID 4452 不变，验后 5005 已释放（`SERVER_STOPPED`）。

实际响应片段（脱敏，种子 sku=S1..S4）：

```text
GET /api/online-products/count-by-filter?keyword=&status= -> HTTP 200
{"stats":{"onsale":2,"ready":0,"reviewing":0,"rejected":1,"offline":1,"archived":0},"total":4,"filteredTotal":4,"appliedFilters":{}}

GET /api/online-products/count-by-filter?keyword=headphone -> HTTP 200
{"stats":{"onsale":2,"ready":0,"reviewing":0,"rejected":0,"offline":0,"archived":0},"total":2,"filteredTotal":2,"appliedFilters":{"keyword":"headphone"}}

GET /api/online-products/overview -> HTTP 200
{"onsale":2,"lowScore":1,"lowScoreThreshold":60.0,"pendingOptimize":0,"addedThisMonth":3}

GET /api/online-products?sortBy=stock&sortDir=asc -> HTTP 200
stock_asc: [('S3',0,None),('S1',5,42.5),('S2',50,88.0),('S4',99,30.0)]

GET /api/online-products?sortBy=content_score&sortDir=desc -> HTTP 200
score_desc: [('S2',88.0),('S1',42.5),('S4',30.0),('S3',None)]

GET /api/online-products?sortBy=listed_at&sortDir=asc -> HTTP 200
listed_asc: [('S3','2026-11-20'),('S1','2026-12-01'),('S4','2026-12-15'),('S2','2026-12-10')]
  注：顺序按 created_at（S3=2026-01-05, S1=12-02, S4=12-15, S2=12-20），
      与展示列 time（S2=12-10 在 S4=12-15 之前）不一致，见下方语义问题。

GET /api/online-products?sortBy=bad -> HTTP 422
{"detail":[{"type":"string_pattern_mismatch","loc":["query","sortBy"],...
  "msg":"String should match pattern '^(stock|total_stock|...|listed_at|created_at|time|updated_at)?$'"}]}
```

逐项结论：

| 项 | 结果 |
|---|---|
| count-by-filter 空筛选 200 且含 stats/total/filteredTotal | ✅ total=4, filteredTotal=4 |
| 带 keyword 时 filteredTotal 变化 | ✅ keyword=headphone → total/filteredTotal=2，appliedFilters 回显 keyword |
| overview 200 且含四字段 | ✅ onsale/lowScore/pendingOptimize/addedThisMonth（另含 lowScoreThreshold=60.0） |
| sortBy=stock/content_score/listed_at 各 200 且顺序变化 | ✅ 三次顺序互异（见 SUMMARY） |
| sortBy=bad → 422 | ✅ pattern 校验拒绝 |

### listed_at 语义问题（给 WS3）

`sortBy=listed_at` 实际排 `created_at`（`service.py` SORT_COLUMNS），而前端「时间」列渲染的是 `time` 字符串。本次种子中 `created_at` 与 `time` 故意不一致，实测 `listed_at asc` 顺序 S3,S1,S4,S2 与 `time` 升序 S3,S1,S2,S4 不同——用户点「时间」表头看到的顺序与列内时间文本不一致。若上架时间应以 `time` 为准，WS3 应把 `listed_at` 改指 `time` 列（白名单已有 `time` 别名），或前端表头改发 `sortBy=time`。建议 WS3 确认口径后修正并补一条 `listed_at≠time` 顺序用例。

## 结论更新

- P0-1 ✅、P0-2 ✅：上一报告的两个 P0 已清除；`research/integration-qa.md` 的「暂缓合 main」条件已满足（代码契约 + 构建 + 后端测试 + 进程验收齐备）。
- 剩余为 P1 跟进项：行操作收敛、listed_at 语义确认、前端 ScoreItem.total 可空类型等（见主报告）。
- fork 备份推送见下节（提交后重推）。

## fork 推送

（本节写入时以本次 push 结果为准，见提交信息；未推 origin、未碰 main。）
