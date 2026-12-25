import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { describe, expect, it } from 'vitest'

import { patrolModule } from '../src/modules/patrol'
import PatrolView from '../src/modules/patrol/views/PatrolView.vue'
import { appModules, navigationGroups } from '../src/app/module-registry'
import router from '../src/app/router'
import { placeholderRoutes } from '../src/app/placeholder-routes'

describe('巡查跟卖模块注册与导航', () => {
  it('patrolModule 元数据与路由', () => {
    expect(patrolModule.key).toBe('patrol')
    expect(patrolModule.label).toBe('巡查跟卖')
    expect(patrolModule.group).toBe('运营工具')
    expect(patrolModule.groupOrder).toBe(20)
    expect(patrolModule.routes).toEqual([{ path: '/patrol', name: 'patrol', component: PatrolView }])
    expect(patrolModule.navigation).toEqual([{ label: '巡查跟卖', path: '/patrol', icon: 'radar', order: 1 }])
  })

  it('appModules 注册 patrolModule，且路由可解析到 patrol', () => {
    expect(appModules).toContain(patrolModule)
    const resolved = router.resolve('/patrol')
    expect(resolved.name).toBe('patrol')
    expect(resolved.matched.some((record) => record.components?.default === PatrolView)).toBe(true)
    // 占位路由未被占用
    expect(placeholderRoutes.some((r) => r.path === '/patrol')).toBe(false)
  })

  it('导航：运营工具（groupOrder 20）→ 跟卖监控 下有巡查跟卖与跟卖下架占位', () => {
    const group = navigationGroups.find((g) => g.label === '运营工具')
    expect(group).toBeTruthy()
    expect(group!.order).toBe(20)
    const parent = group!.items.find((item) => item.label === '跟卖监控')
    expect(parent).toBeTruthy()
    expect(parent!.icon).toBe('shield-alert')
    const children = parent!.children ?? []
    expect(children).toContainEqual({ label: '巡查跟卖', path: '/patrol', icon: 'radar', order: 1 })
    expect(children).toContainEqual({ label: '跟卖下架', path: '/hijack-remove', icon: 'shield-off', order: 0 })
    const hijack = children.find((c) => c.path === '/hijack-remove')
    expect(hijack).toBeTruthy()
    expect(placeholderRoutes.some((r) => r.path === '/hijack-remove')).toBe(true)
  })

  it('AppShell 注册 radar 图标并把 /patrol 纳入 online-workspace 布局', () => {
    const source = readFileSync(resolve(__dirname, '../src/app/shell/AppShell.vue'), 'utf8')
    expect(source).toMatch(/import\s*\{[^}]*\bRadar\b[^}]*\}\s*from\s*'lucide-vue-next'/)
    expect(source).toContain('radar: Radar')
    expect(source).toContain("route.path === '/patrol'")
    expect(source).toContain("'online-workspace'")
  })
})
