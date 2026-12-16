# 在线商品集成最终复验（WS1/WS2 返修合入后）

- 集成分支：`dillardarchie/online-products-integration`，合并点 `18b0624`，补验基线 `bcfa679`
- 约束：未合 main、未推 origin、未碰 5001/主工作树、5175 仅只读。

## 返修合入（无冲突）

| 返修 | 来源 commit | Merge commit | 内容 |
|---|---|---|---|
| WS2 | `790abf1` | `9a6a807` | ScoreItem.total 改 number\|null，新增 officialTotal/estimatedTotal/isEstimated/checkedAt/cached，normalize 优先新字段兼容旧后端（types.ts/scoreFormat.ts/ContentOptimizerView.vue） |
| WS1 | `ebcc6ee` | `c48967d` | 行内收敛为编辑/改价/更多（改属性/同步/监控/复制/归档/明细/详情/删除移入「更多」菜单）；≤1100px 隐藏分组/销量/类目/店铺/发布人员/备注/时间，表格 min-width 降至 720px 保底横滚 |

最终集成 HEAD：`c48967d`（见 push 后 ls-remote）。

## 构建与测试

```text
$ pnpm.cmd build   # frontend-vue/
✓ built in 1.26s
EXIT=0            # 仅既有 chunk>500kB / INEFFECTIVE_DYNAMIC_IMPORT 警告

$ <主工作树 venv python> -m pytest tests/test_online_products_count_sort.py \
    tests/test_content_optimizer_batch_filter.py tests/test_content_optimizer_scoring.py -q
47 passed, 10 warnings in 4.68s
EXIT=0
```

## 5175 只读复验（Orca 自建 tab，未点写按钮，console 零错误）

| 检查项 | 结果 | 证据 |
|---|---|---|
| 行内按钮收敛 | ✅ | 行操作实测文本「编辑 改价 更多」（对比返修前「编辑 改价 改属性 同步 监控 更多」6 项） |
| 1440 列与行高 | ✅ | 可见列 产品信息/内容评分/优化状态/产品状态/价格/库存/类目/所属店铺/时间/操作；首行 92px |
| 1024 次级列隐藏不截断 | ✅（库存列靠横滚） | 可见仅 产品信息/内容评分/优化状态/产品状态/价格/库存/操作；类目/所属店铺/时间 offsetParent=null 已隐藏；截图 `research/shots/qa-1024-afterfix.png` 中价格数字完整、操作列「编辑 改价 更…」在视口内，库存列在横滚区（核心列总宽 948px，视口扣除侧栏后需横向滚动，与 WS1 提交说明一致） |

## 遗留问题（均非阻断）

1. **P1 retained**：`listed_at` 仍指向 `created_at`，与前端「时间」列 `time` 字符串不一致（见 integration-qa-backend.md）；1024 下时间列已隐藏，该问题在窄屏不显形，宽屏排序顺序仍可能与文本不一致。待 WS3 确认改指 `time` 或前端改发 `sortBy=time`。
2. **P2**：概览「本页低分」本地估算口径与后端 lowScore 可能不一致；高级筛选 rating 区间仅本地过滤当前页（WS3 补 ratingMin/ratingMax 后改服务端）；构建 chunk 警告为既有。
3. 基线失败 `test_mixed_media_batch_waits_for_content_then_records_official_scores` 仍为已知既有失败，未在本次返修范围（前端返修不影响后端）。

## 结论：可以合并 main

- 三路功能 + 两路返修均已合入集成分支，无冲突；前端构建 exit 0；后端相关测试 47 passed；WS3 三端点进程级验收与 5175 浏览器复验通过。
- 唯一保留的 P1（listed_at 语义）有明确归属（WS3）且不阻断使用，建议合并后紧跟修复或在合并 PR 中登记跟进项。
- 本次仅 push fork 备份分支，未合 main、未推 origin。

## fork 推送

（见提交后 `git ls-remote fork dillardarchie/online-products-integration` 结果，HEAD 与本地一致。）
