# 在线商品模块整体优化 — 集成 QA 报告

- 集成 worktree：`C:/Users/Administrator/orca/workspaces/geekozon-erp/online-products-integration`
- 集成分支：`dillardarchie/online-products-integration`（基线 `cf7d637`）
- 集成 HEAD：`18b062467f107f338ad04e53061e00d0cb932287`
- 约束执行：未合并 main、未推 origin、未动 5001 主服务与线上数据、浏览器仅只读操作。

## 1. 合并结果

按 WS3 → WS2 → WS1 顺序 `--no-ff` 合入，**三路均无冲突**（ort 策略自动合并），未做人工取舍改动。

| 顺序 | 来源分支 (fork) | 来源 SHA | Merge commit |
|---|---|---|---|
| 1 | `dillardarchie/online-products-dev-backend` | `f147d8ec8af6c9cb99f8f3f994f87e99d3315145` | `5a7829d1b415d1a8f41b36a994648db1d6867e57` |
| 2 | `dillardarchie/online-products-dev-scoreflow` | `f2df5ad7e6ea24efb48ac3e8e203379351b06d49` | `149fc4e1f2772f47c458a9d76232e4e652105aa9` |
| 3 | `dillardarchie/online-products-dev-ui-refactor` | `67ea3edb34d77f985543dca93fed384482baf972` | `18b062467f107f338ad04e53061e00d0cb932287` |

相对基线 `cf7d637` 共 20 文件：+2067 / −487。后端 10 文件（online_products service/router、content_optimizer router/scoring contract/router/service、3 个测试文件、`docs/ws3-backend-contract.md`）；前端 10 文件（OnlineProductsView、ContentOptimizerView、BatchOptimizeDialog、ContentRatingDialog、ScorePlanDrawer、ProductOptimizationStatus、`useScoreOptimizeFlow.ts`、`types.ts`、`scoreFormat.ts`、`contentOptimizer.ts`）。

## 2. 构建（前端）

工作目录 `frontend-vue/`，串行执行：

```text
$ pnpm.cmd build        # vue-tsc --noEmit && vite build
... 3493 modules transformed.
dist/index.html                   0.79 kB │ gzip:   0.46 kB
dist/assets/index-B5UrQ6Q4.css  711.98 kB │ gzip: 105.97 kB
dist/assets/index-DmBlUEtb.js   905.76 kB │ gzip: 301.76 kB
✓ built in 1.75s
EXIT=0
```

结论：**通过**。仅有既有警告（chunk >500kB、`INEFFECTIVE_DYNAMIC_IMPORT` adapter/loader），与本次三路改动无关。构建产物 `dist/assets/index-DmBlUEtb.js` 中静态检索到 `count-by-filter`、`overview`、`sortBy`、`geekozon.op.selection` 均存在（计数 3/11/3/若干），证明合并后前端代码已打入产物。

## 3. 后端测试

```text
$ python -m pytest backend/tests/test_online_products_count_sort.py \
    backend/tests/test_content_optimizer_batch_filter.py \
    backend/tests/test_content_optimizer_scoring.py -q
backend\tests\conftest.py:15: in <module>
    from sqlalchemy import create_engine
E   ModuleNotFoundError: No module named 'sqlalchemy'
EXIT=4
```

结论：**受限（环境）**。本机 `D:\36.Python` 无 sqlalchemy/uvicorn/python-multipart，`pip install` 多次因 PyPI 网络读超时（`ReadTimeoutError: files.pythonhosted.org`）失败，pytest 本身已装（9.2.0）。因此本次未在本环境跑通 WS3 新增测试与 scoring 契约测试；基线已知失败 `test_mixed_media_batch_waits_for_content_then_records_official_scores` 未能区分（未运行到）。需在可联网/已装 `requirements-api.txt` 的环境补跑（建议 WS3 的 standalone `.venv` 或主工作树环境），并与基线做 stash 对照。

## 4. 契约对齐核对（源码级）

### 4.1 排序 sortBy/sortDir
- WS1 发送：库存 `stock`、内容评分 `content_score`、时间 `listed_at`（`OnlineProductsView.vue:221,273`，`toggleSort/sortIndicator/sortAriaSort`），`updated_at` 时不发参数保持向后兼容；后端 422 时自动剥参重试并回退本地当前页排序（`:294-299`）。
- WS3 白名单：`stock/total_stock/total_fbs_stock/content_score/content_rating/score/listed_at/created_at/time/updated_at`，`sortDir∈{asc,desc}`，非法 422（`service.py:58-70`、`docs/ws3-backend-contract.md` §2）。
- **对齐结论：一致**。已知语义偏差见问题清单 P1（`listed_at→created_at` 与前端 `time` 字符串列）。

### 4.2 页签计数 / 概览
- WS1 优先 `GET /api/online-products/count-by-filter`（`keyword/group/store`，不含 status 本身），404 时回退旧 `/stats`（`OnlineProductsView.vue:310-332`）；概览调 `/api/online-products/overview`，失败降级本地估算（`:976-990`）。
- WS3 实现：`count-by-filter` 返回 `{stats:{onsale,ready,reviewing,rejected,offline,archived}, total, filteredTotal, appliedFilters}`（`service.py:378-398`）；`overview` 返回 `{onsale, lowScore, lowScoreThreshold, pendingOptimize, addedThisMonth}`（`:401-451`）。
- **对齐结论：字段一致**。WS1 仅消费 `stats/total/filteredTotal` 与 overview 的 `onsale/lowScore/pendingOptimize/addedThisMonth`，不依赖 `appliedFilters/lowScoreThreshold`。注意：当前 5001 旧后端 `/overview` 返回 422、`/count-by-filter` 亦不可用，故浏览器验收时走的是 WS1 的兼容回退路径（见 §5 受限项）。

### 4.3 评分口径与批量上限
- 后端 `score_item()`：未评级 `total=null, officialTotal=null, isEstimated=true, source='unrated'`，公式分只走 `estimatedTotal/formulaTotal`（`contract.py:138-179`）；`MAX_BATCH_ITEMS=1000`（`router.py:32`）、`MAX_SCORING_ITEMS=500`（`scoring/router.py:22`）。
- WS2 消费：`scoreFormat.ts` 用 `ready/source/scoreSource` 判 official/estimated/unrated（`:43-51,120-131`），`ContentOptimizerView.vue:168-173,699-882` 对预估分标注「预估」；`useScoreOptimizeFlow.ts` `BATCH_CHUNK_SIZE=200` 串行分批（`:36,319-362`），与后端 1000 上限兼容。
- **对齐结论：一致**。保留项：前端 `types.ts:111` 的 `ScoreItem.score.total` 仍声明为 `number`，与后端可空不一致，靠运行时判定兜底（见 P1）。

### 4.4 弹窗/跳转契约
- WS1 发送端：`goScoreOptimize()` ≤100 走 `/content-optimizer?ids=…`，>100 写 `sessionStorage geekozon.op.selection`（TTL 30min）后跳转（`OnlineProductsView.vue:961-974`）；单宿主 `<BatchOptimizeDialog>`（`:1615`）。
- WS2 接收端：`ContentOptimizerView.vue:312` 解析 `?ids=` 或 handoff 键，同样只有一个 `<BatchOptimizeDialog>` 宿主（`:978`）；活跃任务键 `geekozon.content-optimizer.active` 两侧一致。
- **对齐结论：一致**。

## 5. 浏览器验收

方法：合并后前端用 Vite dev server 起在 `127.0.0.1:5175`（代理 `/api → 127.0.0.1:5001` 旧后端），Orca 内嵌浏览器自建 tab 只读验收；另对 5001 旧构建做同尺寸对照截图。**未点任何写/执行按钮**（仅点「评分优化」验证未勾选提示、「库存」排序表头验证 aria 状态）。未起合并后后端 5005：本机缺 SQLAlchemy 且 pip 网络超时，无法安全启动合并后后端进程，故 WS3 新端点（count-by-filter/overview/sortBy 服务端）未做真实进程验收，以下项标注受限。

截图清单（`research/shots/`）：

| 文件 | 内容 | 状态 |
|---|---|---|
| `qa-1440-newbuild.png` | 合并后前端 1440×900 | ✅ |
| `qa-1024-newbuild.png` | 合并后前端 1024×768 | ✅ |
| `qa-1440-oldbuild.png` | 5001 旧构建 1440×900 对照 | ✅ |
| `qa-1024-oldbuild.png` | 5001 旧构建 1024×768 对照 | ✅ |

逐项结论：

| 检查项 | 结论 | 证据 |
|---|---|---|
| 1440 核心列一屏可见/无遮挡 | 通过 | 列：产品信息/内容评分/优化状态/产品状态/价格/库存/类目/所属店铺/操作 同屏（新构建截图） |
| 行高约 90–120px | 通过 | 实测首行 92px（旧构建 171px） |
| 三列排序可请求 | 受限通过 | 点「库存」表头按钮 → 按钮文案「库存 ↓」、`aria-sort=descending`、行数正常、无控制台错误；因 5001 为旧后端，实际走参数剥除+本地排序回退，服务端 sortBy 200 未验证 |
| 评分图例 | 通过 | 概览条右侧「●≥80 优 ●50–79 良 ●<50 差」 |
| 页签计数/更多状态 | 通过（兼容路径） | 「全部(688)/在售中(514)/审核不通过(174)」+「更多状态 ▾」；数据来自旧 `/stats` 回退（旧后端），count-by-filter 未验证 |
| 工具栏精简 | 通过 | 仅 同步产品/评分优化/同步内容评级/批量操作▾/列设置（旧构建 9 个按钮平铺） |
| 行内操作 ≤3+更多 | 部分失败 | 实测行操作为「编辑 改价 改属性 同步 监控 更多」共 6 项，未收敛到 ≤3+更多（见 P1） |
| 未勾选批量评分提示 | 通过 | 点击「评分优化」→ toast「请先勾选商品」，URL 不变 |
| 概览条 | 通过（降级口径） | 「总数 688 · 在售 514 · 待优化 0 · 本页低分(<60) 10」；overview 接口在旧后端 422 走本地估算，未验证 WS3 口径 |
| 控制台错误 | 通过 | 两尺寸下 `console` 均为空 |

## 6. 问题清单

### P0（合并 main 前必须处理）

1. **后端测试未在本环境跑通**：缺 SQLAlchemy 且 pip 网络超时，退出码 4（conftest 导入失败）。需在可安装 `requirements-api.txt` 的环境补跑 `test_online_products_count_sort.py`、`test_content_optimizer_batch_filter.py`、`test_content_optimizer_scoring.py`（含基线失败 `test_mixed_media_batch_waits_for_content_then_records_official_scores` 对照）。指派：WS3/集成环境。
2. **WS3 后端未真实进程验收**：`count-by-filter/overview/sortBy` 服务端路径仅源码级核对；5001 旧后端实测 `/overview` 返回 422。需起合并完成端（独立端口 5005）验三端点 200 与字段后再合 main。指派：WS3。

### P1（建议修复后合并 / 合并后紧跟）

1. 行操作未收敛到「≤3+更多」：现为编辑/改价/改属性/同步/监控/更多 6 项。指派：WS1。
2. `listed_at` 指向 `created_at`，与前端「时间」列渲染的 `time` 字符串语义不一致；WS3 契约已登记，建议确认改指向 `time`。指派：WS3+WS1。
3. 前端 `ScoreItem.score.total: number` 与后端可空 `null` 不一致，且缺 `officialTotal/estimatedTotal/isEstimated` 类型字段（运行时靠 `scoreFormat` 兜底）。指派：WS2。
4. 1024 宽下库存/类目/时间列被横向截断（截图可见），窄屏降级优先级建议把次级列改隐藏而非仅横滚。指派：WS1。

### P2

1. 概览「本页低分」为当前页本地估算，与后端 `lowScore`（官方 groups 口径，阈值 60）可能不一致，接入 overview 后需统一文案口径。指派：WS1。
2. 高级筛选 rating 区间仅本地过滤当前页（`:237-241`），WS3 补 `ratingMin/ratingMax` 后改服务端过滤。指派：WS3+WS1。
3. 前端构建 chunk >500kB 与 INEFFECTIVE_DYNAMIC_IMPORT 警告（既有）。指派：WS1。

## 7. 是否可合并 main

**代码层面可合并**：三路无冲突合并、契约字段对齐、前端构建 exit 0、合并后前端浏览器只读验收核心项通过。
**流程上暂缓合 main**：先完成 P0 两项（补跑后端 pytest 并对照基线、起合并后端验 WS3 三端点），再合 main。P1 可并行跟进修复。

## 8. 备份推送

集成分支本地 HEAD `b669e4a`（含本报告与截图，合并点 `18b0624`）；执行 `git push -u fork HEAD` 时 GitHub 连接失败（`Connection was reset` / `Failed to connect to github.com:443`，exit 128），网络恢复后需重推备份。未推 origin、未碰 main。
