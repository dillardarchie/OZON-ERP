# WS3 后端支撑契约（在线商品模块）

基线：`fix/online-products-stock-edit-dialog-ui@cf7d637`。依据方案 v2（M1–M10 冻结）与独立审核报告。本文只记已实现并经测试的契约；未实现的明确标注。

## 1. 状态计数与概览

### `GET /api/online-products/count-by-filter`
参数（与列表同名同义，`status` 除外——传了也不参与分桶）：`keyword`、`group`、`store`、`storeId`、`rating`。

响应：
```json
{
  "stats": {"onsale": 514, "ready": 0, "reviewing": 0, "rejected": 174, "offline": 0, "archived": 0},
  "total": 688,
  "filteredTotal": 688,
  "appliedFilters": {"keyword": "耳机"}
}
```
- 分桶键取现有模型状态枚举 `onsale/ready/reviewing/rejected/offline/archived`；未知状态原样保留在桶内并计入 total（原 `/stats` 会丢未知状态，本次顺带修正）。
- 不传任何筛选时与 `GET /api/online-products/stats` 完全等价（`/stats` 保持不变，只增不删）。

### `GET /api/online-products/overview`
```json
{"onsale": 514, "lowScore": 12, "lowScoreThreshold": 60.0, "pendingOptimize": 3, "addedThisMonth": 40}
```
口径：
- `onsale`：`status='onsale'` 行数；
- `lowScore`：官方 `content_score < 60` **且** `content_groups` 含真实官方分组（dict payload 的非空 `groups`，或非空 list）；无官方分/空缓存占位不计。阈值常量 `service.LOW_SCORE_THRESHOLD`；
- `pendingOptimize`：当前活跃批量组（`pending/running/cancelling`）中 `pending/running` 的 item 涉及的不同商品 id 数；优化表缺失时 0；
- `addedThisMonth`：`created_at` 在本自然月的行数。

## 2. 列表排序 `GET /api/online-products`

新增查询参数（方案 v2 M8 白名单 + 任务别名，指向同一列）：
- `sortBy ∈ {stock, total_stock, total_fbs_stock, content_score, content_rating, score, listed_at, created_at, time, updated_at}`，非法值 **422**；
- `sortDir ∈ {asc, desc}`（默认 desc），非法值 **422**；
- 不传时仍为 `updated_at desc`（+ `id desc` 次级键），向后兼容；响应结构不变。

说明：前端“上架时间”列当前渲染的是 `time` 字符串；`listed_at` 指向 `created_at`（插入时间）。若 WS1 确认“上架时间”应以 `time` 为准，改传 `sortBy=time` 即可（已在白名单内）。

## 3. 批量优化 >200

后端原本无 200 上限（`BatchBody` 无 `max_length`、`batch.start_batch` 无校验），200 的两处截断都在前端（WS2 按 v2 M6/M7 改）。本次后端补齐防御与 filter 形态：

- **上限 `MAX_BATCH_ITEMS = 1000`**（`content_optimizer/router.py`）：`/batch`、`/preflight`、`/ai-image-set` 解析后商品数超过上限 → **400**（明确拒绝，不静默截断）。
- **`BatchBody.filter`**（与 `ids/skus` 并存，去重合并）：
  ```json
  {"filter": {"status": "onsale", "store": "AI-18", "keyword": "耳机"}, "flags": {"optimizeTitle": true}}
  ```
  字段名与列表 GET 同名同义（`status/group/rating/store/storeId/keyword`）；后端按 500/页分页拉取。超过 1000 条同样 400，提示缩小范围或前端自动分批。
- 契约给前端：先 `preflight`（含 filter 支持）→ 按批 ≤1000 调 `start_batch` → 逐组轮询 `GET /batch/progress/{groupId}`（v2 M7 串行分批、统一轮询）。并发双写风险登记：不做后端互斥/幂等（前端按钮防重复 + 已有进行中提示）。

### 评分批量上限
`POST /api/content-optimizer/{score,plan,recheck,auto-optimize}` 与 `/scoring/score` 同步计算，上限 **`MAX_SCORING_ITEMS = 500`**，超限 400。批量执行走 `/batch`（落库后台线程），不受此限、受上面的 1000 约束。

## 4. 评分口径统一

三源优先级（v2 冻结）：官方分 > 预计分（优化后未回读，列表 `listing_status.scoreExpected`）> 未评级（—）。公式分只作预估，必须标注。

- 列表与评级弹窗：官方 `content_score` / `content_groups`（不变）。
- 内容中心契约 `POST /api/content-optimizer/score[/{id}]` 的 `score` 对象：
  ```json
  {
    "total": 18.0,              // 只放官方分；未评级为 null（关键变化）
    "officialTotal": 18.0,      // 官方分或 null
    "estimatedTotal": 13.5,     // 公式预估分
    "formulaTotal": 13.5,       // 同上别名（兼容旧代码）
    "isEstimated": false,       // true 时 total 必然为 null
    "ready": true, "source": "official", "syncedAt": "...", "checkedAt": "...", "cached": false
  }
  ```
  未评级时：`total=null`、`officialTotal=null`、`isEstimated=true`、`ready=false`、`source="unrated"`。**注意兼容**：旧前端若把 `total` 当数字渲染，须改判 `ready/source`——WS2 需同步更新 `types.ts`/`scoreFormat.ts`（本次只增字段不删）。
- 内部 `contract.effective_total()` 保留“官方优先、未评级回落公式”（仅内部计划/缺口计算），对外展示以 `score_item` 为准。
- 双缓存保留不删（v2）：进程内 300s 评分卡缓存与 DB `content_groups` 是两层不同缓存；契约已下发 `checkedAt/cached`，前端显示“缓存 HH:MM”即可，不合并。原生路径 `/scoring/score|plan|recheck` 与别名 `/score|plan|recheck`、旧 `/check`、`/optimize-one` 全部保留（P2 再清理）。

## 5. 测试与兼容

- 新增：`tests/test_online_products_count_sort.py`（count/overview/排序 422/默认兼容）、`tests/test_content_optimizer_batch_filter.py`（filter 解析、超上限 400、250 条 filter 启动）、scoring 契约未评级 + 500 上限用例。
- 更新：`tests/test_content_optimizer_scoring.py::test_contract_score_shape` 改为 superset 断言并校验新字段。
- 命令：`backend/` 下 `python -m pytest tests/test_online_products*.py tests/test_content_optimizer*.py tests/test_online_attribute_edits.py -q`（本机用 standalone `.venv` 解释器）。
- 基线已知失败：`test_mixed_media_batch_waits_for_content_then_records_official_scores` 在 `cf7d637` 基线同样失败（stash 对照已验证），与本次改动无关。

## 6. 未做 / 风险

- 未改表结构、未做数据迁移；未改前端；未动 5001 服务。
- 未在真实库验证 >200 真实写路径（只用内存 SQLite + mock）；未验证 PostgreSQL `created_at` 时区与 `time` 字符串排序的真实数据表现。
- 并发双写无后端拦截（按 v2 登记）；`filter` 全选 >1000 需前端分批。
