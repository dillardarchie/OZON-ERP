// 测试环境最少垫片：ResizeObserver、滚动与 requestIdleCallback（避免挂载列表页时触发 legacy 编辑器预加载）
if (typeof globalThis.ResizeObserver === 'undefined') {
  class ResizeObserverStub {
    observe() {}
    unobserve() {}
    disconnect() {}
  }
  ;(globalThis as unknown as { ResizeObserver: typeof ResizeObserverStub }).ResizeObserver = ResizeObserverStub
}

if (typeof window !== 'undefined') {
  const w = window as unknown as { requestIdleCallback?: unknown }
  // 设为永不回调的函数，避免测试挂载 OnlineProductsView 时异步加载 legacy 1.1MB 资源。
  w.requestIdleCallback = () => 0
}

if (typeof Element !== 'undefined') {
  if (!Element.prototype.scrollIntoView) Element.prototype.scrollIntoView = () => undefined
}
