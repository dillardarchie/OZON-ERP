import type { AppModule } from '@/app/contracts'
import PatrolView from './views/PatrolView.vue'

export const patrolModule: AppModule = {
  key: 'patrol',
  label: '巡查跟卖',
  description: '巡查跟卖商品、查看跟卖店铺、投诉文案、改价、小黑盒与跟卖保护（踢跟卖）',
  group: '运营工具',
  groupOrder: 20,
  order: 3,
  routes: [{ path: '/patrol', name: 'patrol', component: PatrolView }],
  navigation: [{ label: '巡查跟卖', path: '/patrol', icon: 'radar', order: 1 }],
}
