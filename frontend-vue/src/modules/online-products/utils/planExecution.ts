/** 提拉计划执行载荷构造（纯函数，供 ScorePlanDrawer 与单测复用）。 */
import { actionTypesToFlags } from '../api/contentOptimizer'
import type { BatchItemAction, BatchOptimizeFlags, GapActionType } from '../types'

export interface PlanExecutionSelectionRow {
  id: number
  actionType: GapActionType
}

export interface PlanExecutionPayload {
  /** 复评商品 ID（包含只有 sync_rating 的商品）。 */
  recheckIds: number[]
  /** 仅带写入动作的商品 ID，不包含纯 sync_rating 商品。 */
  batchIds: number[]
  /** 逐商品动作：每个商品只包含自己的动作 flags，绝不把多商品动作取并集。 */
  batchItems: BatchItemAction[]
  /** 组级 flags 只保留共享执行策略；动作全部走 batchItems。 */
  flags: BatchOptimizeFlags
}

export function buildPlanExecutionPayload(rows: PlanExecutionSelectionRow[]): PlanExecutionPayload {
  const typesByItem = new Map<number, Set<GapActionType>>()
  for (const row of rows) {
    const set = typesByItem.get(row.id) ?? new Set<GapActionType>()
    set.add(row.actionType)
    typesByItem.set(row.id, set)
  }
  const recheckIds = [...typesByItem.keys()]
  const batchItems: BatchItemAction[] = []
  for (const [id, types] of typesByItem) {
    const actionTypes = [...types].filter((type) => type !== 'sync_rating')
    if (!actionTypes.length) continue
    const flags = actionTypesToFlags(actionTypes)
    if (Object.keys(flags).length) batchItems.push({ id, flags })
  }
  return {
    recheckIds,
    batchIds: batchItems.map((item) => item.id),
    batchItems,
    flags: {},
  }
}
