# 采集箱「属性状态」判定规则

采集箱列表/详情的 `attributeStatus`（已补全 / 待补充 / 需处理）是**只读派生值**：
每次读取时用商品当前数据和本地类目库重新计算，不落库、不改库、不调用 Ozon 外网接口。
规则全部集中在：

- 配置文件：`backend/erp/modules/catalog/attribute_status_rules.json`
- 评估器：`backend/erp/modules/catalog/attribute_status.py`

修改 JSON 后无需重启/迁移，下次列表或详情请求即按新规则生效（按文件 mtime+size 热加载；
加载时执行结构校验，非法配置会抛出 `AttributeStatusRulesError`）。改完建议跑：

```bash
# 在 backend/ 下（使用项目 .venv）
python -m pytest -q tests/test_attribute_status.py tests/test_publish_attributes_pipeline.py
```

## 1. 三层状态与判定优先级

| 代码 | 中文 | 含义 |
|---|---|---|
| `complete` | 已补全 | 阻断项全过，且触发到的标准属性槽位都已进入商品 `attributes`，没有配置内的补充缺口 |
| `supplement` | 待补充 | 阻断项全过（可直接发布），但标准属性/来源特征尚未补入 `attributes`，或存在未映射/字典未匹配等缺口 |
| `action` | 需处理 | 存在阻断项：类目未匹配、缺标题/图片/详情、类目必填属性缺失/非法、发布校验不通过等 |

优先级固定为 **`action` → `supplement` → `complete`**（`evaluation.priority`）：

1. **轻量阻断**（按 `blockers` 顺序、纯字段判断）：类目、标题、图片、详情。命中任一直接返回 `action`。
2. **模拟发布链路**：在商品副本上执行与发布/回填完全相同的属性映射
   `publish.payload.map_product_attributes` 和 item 组装 `build_ozon_product_item`：
   - 清理特征占位属性（`stripCharacteristicPlaceholders`，避免导入预置的 `id=None` 占位干扰）；
   - 修复历史 10097 数量后缀 → 提取特征 → 候选属性 → 名称/字典匹配（含 85/8229 预填）→ 清理非法/未映射候选并记录诊断 → 补齐 4191/4389 基线；
   - 发布链路自动注入的 8229/85/9048/4191/4389、视频属性等都会体现在模拟 item 中，因此“会补全的必填项”不会误判 `action`。
3. **深度阻断**：`required_attributes`（用本地类目 schema 校验组装后的 item 是否覆盖必填且字典属性有合法 `dictionary_value_id`）、`publish_validation`（复用 `validate_ozon_product_items`；按 `ignoreErrorPatterns` 剔除与前面重复的通用错误）。本地缺 schema 时跳过，安全降级不误报。
4. **补充缺口**（无阻断时）：
   - `standard_slots`：按触发条件检查**商品已持久化 `attributes`** 是否已填入目标属性；
   - `diagnostics`：模拟映射产生的 `characteristic_unmapped` / `dictionary_value_unmatched` 等按配置计为缺口；
   - `storedUnmappedAttributes`：商品已有 `attributes` 里 `id` 为空且名称未映射到类目的属性（`skipTitles` 内的货号/原产国忽略）；
   - 任一缺口 → `supplement`；全部通过 → `complete`。

每次评估都在 `deepcopy(product)` 上进行，不修改入参/数据库；相同商品多次评估结果一致。
`evaluate` 返回：

```json
{
  "attributeStatus": "supplement",
  "attributeStatusLabel": "待补充",
  "attributeStatusReasons": ["材质 4975 未填入（来源特征：Материал）"]
}
```

详情/列表接口 `GET /api/products`、`GET /api/products/{id}` 都会附带这三个字段；
`GET /api/products` 支持查询参数 `attributeStatus=complete|supplement|action`，可与 `status`、`keyword`、`group` 组合，`total` 与分页按筛选后的结果计算。
前端 `CollectView.vue` 用徽章展示状态，`title` 为判定含义 + 逐行 `attributeStatusReasons`。

## 2. 配置文件逐段说明

### `version` / `documentation` / `description`

规则版本（正整数）与说明。结构不兼容调整时递增 `version`。

### `statuses`

三个状态码对应的 `label`（返回给前端的 `attributeStatusLabel`）和说明。
状态码 `complete/supplement/action` 与前端徽章样式绑定，不要改名。

### `evaluation`

- `priority`：三层优先级（必须恰好包含三个状态码）。
- `mapping.stripCharacteristicPlaceholders`：模拟前是否移除 `characteristics` 预置的 `id=None` 占位属性（默认 `true`，与导入/回填一致）。
- `mapping.resolveLargeDictionaries`：是否允许品牌等大字典的本地解析（评估器把 schema 的 `allow_remote_dictionary` 固定为 `false`，不会访问网络）。
- `slotTargetInSchemaOnly`：标准槽位目标是否只在该属性属于当前类目 schema 时才检查。默认 `false`：配置里新增的标准对所有触发商品生效；若设为 `true`，可避免把非本类目属性算作缺口。

### `reasonTemplates`

标准槽位缺口文案模板：`slotMissing`、`slotMissingWithSource`（支持 `{slot}`、`{targets}`、`{sources}`）、
`targetFormat`（`{label}`、`{id}`）、`sourcesSeparator`、`targetsSeparator`。

### `blockers`（阻断条件，按顺序执行）

所有项支持 `enabled: false` 临时关闭；`key` 唯一。

| `type` | 作用 | 关键字段 |
|---|---|---|
| `category` | 类目 ID 缺失 / 自动匹配失败 | `categoryIdFields`、`categoryMatchField`、`categoryMatchedField`、`missingCategoryIdsReason`、`categoryMatchFalseReason` |
| `required_text` | 指定文本字段非空 | `fields`、`reason` |
| `min_list_items` | 列表字段至少 N 项 | `field`、`minCount`、`reason` |
| `any_non_empty` | 指定字段组至少一项非空（详情） | `fields`、`reason` |
| `required_attributes` | 组装后 item 缺少/非法类目必填属性 | `reasonPrefix`、`itemFormat`、`separator`、`ignoreAttributeIds` |
| `publish_validation` | 复用发布前校验错误 | `reasonPrefix`、`errorSeparator`、`ignoreErrorPatterns`（子串忽略） |

默认顺序：类目 → 标题 → 图片 → 详情 → 类目必填属性 → 发布校验。
详情字段为空指 `description/richContent/tags/hashtags/characteristics` 全部为空。

### `standard_slots`（标准属性槽位：区分 complete / supplement）

每个槽位包含：

- `key`（唯一）、`label`（中文名）、`enabled`；
- `trigger`：何时要求该标准：
  - `{"type": "always"}`：所有商品都要求；
  - `{"type": "characteristic_aliases", "aliases": ["Материал", ...]}`：来源特征标题命中任一别名；
  - `{"type": "characteristic_quantity_suffix", "aliases": ["Цвет", ...]}`：颜色类特征值带数量后缀（如 `… , 1 шт.`）；
  - `{"type": "any_of" | "all_of", "conditions": [<trigger>, ...]}`：组合触发。
- `attributeSource`（可选，默认 `stored`）：`stored` 检查商品已落库 `attributes`（默认，决定“已补全/待补充”）；`effective` 检查模拟后的最终属性（仅特殊标准使用）。
- `targets`：目标属性列表：
  - `id`（正整数，槽位内唯一）、`label`、`required`（默认 `true`；`false` 为可选目标，不满足不算缺口）、
  - `dictionary`（`true` 时要求存在合法 `dictionary_value_id`；若 schema 中该属性有 `dictionary_id` 也会自动按字典属性要求）。

判定：触发成立时，任一 `required: true` 的目标在 `stored attributes` 中未填（字典属性需 `dictionary_value_id`，普通属性需非空 `value`/`values`），即产生一条缺口，例如：

- `材质 4975 未填入（来源特征：Материал）`
- `元件数量 7188 未填入（来源特征：Цвет）`
- `抗压玩具类型 22576 未填入`

默认槽位覆盖现有映射规则：

| key | 触发 | 目标 |
|---|---|---|
| `material` | 特征 `Материал/Материалы/材料/材质` | 4975 材质（必需，字典） |
| `color` | 特征 `Цвет/Цвет товара/颜色/商品颜色` | 10097 颜色名称（必需）；10096 商品颜色（可选，字典） |
| `quantity` | 元件数量特征，或颜色值带数量后缀 | 7188 元件数量（必需） |
| `antistress_type` | 特征 `Вид антистресс-игрушки/抗压玩具类型` | 22576 抗压玩具类型（必需，字典） |

> 10096 是可选目标：只填了 10097 颜色名称、10096 字典无匹配时不会判为待补充；只有把 10096 的 `required` 改成 `true` 才会要求它。

### `diagnostics`（映射诊断缺口）

- `gapCodes`：计为缺口的诊断码，默认 `characteristic_unmapped`、`dictionary_value_unmatched`。
  未列出的诊断（如 `type_conflict`、`type_lookup_failed`、`material_value_truncated`）不计缺口。
- `ignore`：按诊断码忽略的例外列表，可带 `attributeId` / `title` / `titleContains`。默认忽略：
  - `dictionary_value_unmatched` 且 `attributeId=10096`（颜色字典可留空）；
  - `type_conflict`、`type_lookup_failed`、`material_value_truncated`（非缺口）。
- `ignoreOptionalTargetDiagnostics`（默认 `true`）：可选目标（如 10096）的诊断不单独计缺口。
- `skipGapWhenLocalDictionaryMissing`（默认 `true`）：本地缺类目 schema 时忽略映射诊断，本地缺某属性字典值时忽略该属性的 `dictionary_value_unmatched` 诊断（映射无法判定，不误报，也不访问网络补全）。
- `reasonTemplates`：诊断原因文案，支持 `{title}`、`{value}`、`{attributeId}`、`{code}`。
- `storedUnmappedAttributes`：商品已存的无 id 属性是否计缺口（`enabled`、`reasonTemplate`、`skipTitles`）。
  同一标题已被诊断或槽位来源特征报告时不会重复输出。

## 3. 如何修改 / 新增标准（只改配置）

### 示例 A：新增目标属性 ID 12345（按来源特征触发）

在 `standard_slots` 追加：

```json
{
  "key": "extra_12345",
  "label": "扩展属性",
  "enabled": true,
  "description": "来源特征含 Объем, мл 时要求属性 12345",
  "trigger": {
    "type": "characteristic_aliases",
    "aliases": ["Объем, мл", "Объем"]
  },
  "targets": [
    {"id": 12345, "label": "容量", "required": true}
  ]
}
```

不需要改 `attribute_status.py`。刷新列表后，带该特征但 `attributes` 中无 12345 的商品会出现
`容量 12345 未填入（来源特征：Объем, мл）`；补入 12345 后恢复。

### 示例 B：所有商品都要求某属性

```json
{
  "key": "always_12345",
  "label": "必配属性",
  "enabled": true,
  "trigger": {"type": "always"},
  "targets": [{"id": 12345, "label": "必配属性", "required": true}]
}
```

### 示例 C：调整忽略/必需口径

- 不再允许 10096 留空：把 `color` 槽位中 10096 的 `"required": true`（并删掉 `diagnostics.ignore` 中 10096 的例外）。
- 让某类字典未匹配不计缺口：从 `diagnostics.gapCodes` 移除对应码，或追加 `ignore` 规则。
- 临时关闭某条阻断：给对应 blocker 设 `"enabled": false`。

改完 JSON 后建议直接运行 `pytest -q tests/test_attribute_status.py` 验证规则加载和三层场景。

## 4. 接口与导入阶段

- `GET /api/products`：每条记录新增 `attributeStatus`、`attributeStatusLabel`、`attributeStatusReasons`；
  新增可选查询参数 `attributeStatus`（空 = 全部），支持与 `status`、`keyword`、`group` 组合，返回的 `total`/分页为筛选后结果。
- `GET /api/products/{id}`：同样返回三个字段。
- 导入采集箱（`POST /api/selection/assets/to-catalog` → `selection.service.assets_to_catalog`）与
  “上架至 Ozon”（`assets_publish`）都会在 `catalog_service.collect_product` 后调用
  `backfill_attributes.backfill_product_attributes(..., quiet=True)`：
  导入即执行与发布链路一致的映射并持久化归一化后的 `attributes` 与 `characteristics`；
  重复导入幂等（按 `originalUrl`/SKU 合并，已有有效属性不被覆盖，特征占位属性会在映射前清理）。
- 历史商品不会自动重写；需要补齐时使用既有回填 CLI（只读本地库）：

```bash
cd backend
python -m erp.modules.publish.backfill_attributes id_58511c38b5 --dry-run
python -m erp.modules.publish.backfill_attributes --all
```

## 5. 边界与限制

- **仅本地只读**：评估使用 `LocalCategorySchema` 覆盖 `CategorySchema` 的远程回退入口，
  `bilingual_attributes` 只读 `category.service.get_attributes_with_dict`，`attribute_values` 只读本地字典，
  品牌等大字典匹配设置 `allow_remote_dictionary = false`，循环内绝不访问 Ozon 接口。
  类目 schema 与字典按 `(descriptionCategoryId, typeId[, attributeId])` 在同一次请求的评估器内缓存复用。
- **本地缺数据安全降级**：本地无类目 schema 时跳过必填与发布校验、忽略映射诊断，仅按标准槽位判断；
  本地无字典值时忽略 `dictionary_value_unmatched` 诊断，不误报字典缺口，但目标属性因无法写入
  `dictionary_value_id` 仍可能显示未填入（不会联网兜底）。
- **与发布结果不保证 100% 等价**：状态是采集箱数据的确定性只读评估，不执行 Ozon 侧审核/词法校验；
  导入/发布 worker 补全数据后刷新列表即可看到最新状态。规则为确定性代码，不依赖 LLM。
- **性能**：列表会为返回的每一行做一次副本映射与组装，schema/字典在同一评估器内共享；
  大分页（如 200 条）会带来一定 CPU 开销，但无任何网络阻塞。
- **规则非法时**：`load_attribute_status_rules` 抛出 `AttributeStatusRulesError`，列表/详情不会静默用错配置；
  单行商品数据异常时降级为一条「待补充」兜底，不阻断整个列表。
