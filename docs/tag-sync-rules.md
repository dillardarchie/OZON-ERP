# 商品标签（hashtags / tags / 23171）统一规则

本文是商品主题标签的唯一实现说明，对应决策见 [ADR 0006](adr/0006-商品标签唯一真源与两条入口统一落库.md)。实现代码在 `backend/erp/modules/catalog/tags.py`。

## 1. 字段契约

| 字段 | 位置 | 角色 | 内容 |
| --- | --- | --- | --- |
| `hashtags` | `products.extra.hashtags` | **业务唯一真源** | 原始标签词条列表，不带前导 `#`，保留采集/补全的原始形式，例如 `["Йо йо", "Шар-трансформер"]` |
| `tags` | `products.extra.tags` | **兼容镜像** | 始终与 `hashtags` 写入同一份规范化列表 |
| `tagList` / `labels` | 旧数据/兼容别名 | 只读兼容 | 当 `hashtags`、`tags` 都为空时可作为来源；写入时如键已存在则镜像更新 |
| `attributes[23171]` | `products.attributes` JSON 数组 | **Ozon 发布镜像** | `{"id": 23171, "name": "Хештеги", "value": "<Ozon 字符串>", "values": [{"value": "<Ozon 字符串>"}]}` |

- 没有独立数据库列，不需要 Alembic migration；`catalog._product_to_dict` 会把 `extra` 展平到 API 响应顶层，因此接口能看到 `hashtags` / `tags`。
- 历史商品可能只有 `attributes[23171]`、没有业务字段：读取与发布时回退到 23171；任意一次带标签的写入都会把它同步成统一三字段。

## 2. 规范化与格式化规则

统一实现在 `backend/erp/modules/catalog/tags.py`：

- `normalize_tags(raw) -> list[str]`
  - 接受 `list/tuple/set/str/None` 以及 `{value|name|text}` dict；
  - 去掉前导 `#`、首尾空白、空值；词条内部连续空白折叠成一个空格；
  - 保留原始词条形式（`"Йо йо"`、`"Шар-трансформер"` 不会被提前拆开）；
  - 按出现顺序去重（大小写敏感，`Йо` 与 `йо` 是两个词条）；
  - 最多保留 30 个词条。
- `format_ozon_hashtags(tags) -> str`（与旧 `publish.payload._format_ozon_hashtags` 逐字符一致）
  - 每个最终 token 以 `#` 开头；词条内按空白拆成多个 token；
  - `-` 替换为 `_`；
  - token 去重（大小写敏感，`#Йо` 与 `#йо` 都保留）；
  - 最多 30 个 token。
  - 实测样例：`["Сквиш","Йо йо","Шар-трансформер","Ферромагнитная жидкость","Симпл димпл","Поп иты","Снаперс","Скейт парк","Сквиши","Yo Yo"]`
    → `#Сквиш #Йо #йо #Шар_трансформер #Ферромагнитная #жидкость #Симпл #димпл #Поп #иты #Снаперс #Скейт #парк #Сквиши #Yo`
- `parse_ozon_hashtags(value) -> list[str]`
  - 支持字符串、属性 dict（`value` 或 `values[].value`）、嵌套列表；
  - `#Шар_трансформер` → `"Шар_трансформер"`（下划线保留，再格式化仍是 `#Шар_трансформер`）；
  - `#Йо #йо` → `["Йо", "йо"]`（顺序与大小写保留，再格式化得到原字符串）；
  - 历史未格式化裸词串（如 `Сквиш Йо йо Шар-трансформер`）解析后再格式化会按统一规则补 `#` 并把 `-` 转 `_`。
- `sync_product_tags(target, tags) -> list[str]`
  - 同时写 `hashtags`、`tags`（及已存在的 `tagList`）；
  - 替换所有旧 23171（保留首个旧 23171 的位置），不并列追加；
  - 标签为空时移除旧 23171；
  - 幂等：重复调用同一标签结果不变。
- `ozon_hashtag_attribute(tags)` 生成标准 23171 属性项；`read_product_tags(product)` 是业务字段优先、23171 回退的统一读取入口；`canonical_tags(product)` 只读业务字段，不回退 23171。

**不要在其他地方手拼 `#` 字符串或直接 append 23171**；所有写入点必须调用本模块。

## 3. 所有写入入口

| 入口 | 代码位置 | 行为 |
| --- | --- | --- |
| 导入采集箱 | `selection/service.py::_asset_to_catalog_payload` | 补全的 `tags`（兼容 `hashtags/tagList/labels`）经 `normalize_tags` 写入 payload 的 `hashtags` 与 `tags`；23171 由 `ozon_hashtag_attribute` 生成带 `#` 的规范字符串和 `values`；写 `entrySource = "selection_import"`。导入仅停留在采集箱，不自动发布。 |
| 直接上架至 Ozon | `publish/service.py::_prepare_product_for_publish` | 当有 `sku` 且（图 ≤1 / 无描述 / 无标签）时调用 `fetch_product_full_detail` 补全。补全结果（`images/detailImages/description/richContent/videos/coverVideoUrl/videoList/categoryPath/characteristics/tags`）先经统一 helper 同步，并在**提交 Ozon 前**完整写回 DB；`entrySource = "direct_publish"`。写回后内存 `product` 用 DB 返回值刷新，后续 payload/属性映射使用同一份字段。Ozon 提交失败时原失败状态逻辑不变，但补全草稿已落库，采集箱可继续编辑。 |
| 编辑保存 | `catalog/service.py::update_product`（`ALLOWED_UPDATE_FIELDS` 已含 `tags/hashtags/tagList/entrySource`） | 更新中含任意标签字段时（优先级 `hashtags → tags → tagList`）调用 `sync_product_tags`，规范化业务字段并同步/清空 23171；`GET /api/products/{id}` 直接回显这些字段。 |
| 重新导入合并 | `catalog/service.py::_merge_existing` | `tags/hashtags/tagList` 纳入 `user_fields` 使智选导入刷新分支可达；**智选重新导入的非空新标签会覆盖旧值/用户手工标签并同步 23171**；新标签为空时保留旧标签。普通采集仍遵循“仅空值填充”的 `user_fields` 语义，不覆盖手工值。 |
| 发布 payload | `publish/payload.py::build_ozon_product_item`、`persist_product_attributes` | 23171 优先级：业务字段 `hashtags → tags → tagList → labels` 非空时以其为准；两者都为空才回退已有 23171（解析后再统一格式化，旧商品仍能发布）。旧 23171 无论多少条都只输出一个规范项。`persist_product_attributes` 写回 attributes 时同步业务标签、替换重复/过期 23171；无业务标签时仅保留单个历史 23171 供发布回退。 |
| 历史回填 | `publish/backfill_tags.py` / `scripts/backfill_product_tags.py` | 只读 Ozon 23171 写回本地 `hashtags/tags/attributes[23171]`，不调用 Ozon 写接口、不改发布状态、不动 `publish_tasks`/线上商品。详见第 5 节。 |
| 前端编辑页 | `frontend-vue/public/legacy/collect.js`（`frontend/js/pages/collect.js` 为保持一致的手工镜像） | `getProductTags` 读取顺序 `hashtags → tags → tagList → attributes[23171]`，统一去 `#`/去重/截断 30；保存时写 `product.hashtags` 与 `product.tags`（原始词条），并按与后端一致的规则生成 23171 的 `value` 与 `values`，空标签移除旧 23171。 |

### 前端线上实际加载说明

- Vue 构建产物运行时由 `frontend-vue/src/legacy/collect/loader.ts` 动态加载 `/legacy/collect.js`；Vite 会把 `frontend-vue/public/legacy/` 原样复制到 `dist/legacy/`。因此线上生效的是 `frontend-vue/public/legacy/collect.js`。
- `frontend/js/pages/collect.js` 是历史目录的同步镜像，当前两文件逐字节一致；`frontend-vue/tests/legacyCollectTags.spec.ts` 同时校验两文件一致，并直接在 jsdom 中执行 `public/legacy/collect.js` 验证读取/格式化/保存逻辑。
- 前端保存后以后端 `PUT /api/products/{id}` 的返回值为准回填内存商品；即使本地先拼的 23171 与后端有细微差异，后端 `update_product` 也会按统一 helper 重新同步并由响应回显，保存后重新打开显示一致。

## 4. 新增标签相关属性时改哪里

1. 先改 `backend/erp/modules/catalog/tags.py` 的常量/格式化/解析逻辑；如需兼容新的旧字段别名，把字段名加入 `TAG_SOURCE_FIELDS` 并同步各读取入口（`catalog/service.py`、`publish/service.py`、`selection/service.py`、前端 `getProductTags`）。
2. 复用 `format_ozon_hashtags` / `parse_ozon_hashtags` / `sync_product_tags` / `ozon_hashtag_attribute`，不要在业务模块内重复实现。
3. 检查 `publish/payload.py::build_ozon_product_item` 与 `persist_product_attributes` 的 23171 同步优先级，保持“业务字段优先、旧属性回退”。
4. 检查 `catalog/attribute_status_rules.json` 的 detail 字段与 `content_optimizer/attributes.py`（`HASHTAG_ID=23171` 只读展示）是否需要同步。
5. 在 `backend/tests/test_product_tags.py` 补 helper、两条入口、编辑保存、重导入、payload、回填与幂等用例；前端改 `collect.js` 时同步 `frontend/js/pages/collect.js` 并运行 `frontend-vue` 测试与构建。

## 5. 历史回填命令与解析策略

默认 dry-run（只读 Ozon、只打印预览，不写本地库）；`--apply` 才写本地 `products`。仅处理**已发布且有 `ozonProductId`** 的商品，未发布的空标签商品不在回填范围，需重新导入/触发补全或在编辑页手工补标签。

```bash
# 预览单个商品（示例：截图商品；位置参数与 --product 均可）
python -m erp.modules.publish.backfill_tags id_58511c38b5
python -m erp.modules.publish.backfill_tags --product id_58511c38b5
python scripts/backfill_product_tags.py id_58511c38b5

# 确认后写入本地库
python -m erp.modules.publish.backfill_tags id_58511c38b5 --apply
python -m erp.modules.publish.backfill_tags --product id_58511c38b5 --apply
python scripts/backfill_product_tags.py id_58511c38b5 --apply

# 批量预览/写入全部已发布且有 Ozon 商品 ID 的商品（可用 --limit 限制数量）
python -m erp.modules.publish.backfill_tags --all
python -m erp.modules.publish.backfill_tags --all --limit 50
python -m erp.modules.publish.backfill_tags --all --apply
```

- 读取接口：复用 `ozon_client.get_products_attributes`（`/v4/product/info/attributes`，只读）；店铺凭据通过既有 `store_service.get_store_credentials` 读取，不打印/不记录密钥。
- 解析策略：取返回 attributes 中 23171，按第 2 节规则解析为词条后调用 `sync_product_tags` 回填 `hashtags`/`tags` 与本地 23171。`#Шар_трансформер` 回填为 `"Шар_трансформер"`，再次格式化仍输出 `#Шар_трансформер`；`#Йо #йо` 回填为 `["Йо", "йо"]`，再发布得到同一字符串。
- 幂等：第二次运行结果为 `unchanged`、`updated=false`，不改任何字段。
- 安全边界：不调用 Ozon 写接口、不自动重新发布、不修改 `publish_tasks`/`publish_records`/商品发布状态、不触碰线上商品。无 `ozonProductId`、无可用凭据、Ozon 无该商品属性、Ozon 23171 为空分别返回 `skipped_*` 状态。
- 若目标商品 `storeId` 为空，会只读查询最近 `PublishTask`/`PublishRecord` 的 `store_id` 定位店铺；仍无法定位时跳过（可先在本地补齐店铺关联或直接提供带 `storeId` 的商品）。
