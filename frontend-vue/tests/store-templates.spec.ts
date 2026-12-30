import { flushPromises, mount } from '@vue/test-utils'
import { beforeEach, expect, it, vi } from 'vitest'
import StoreTemplates from '@/modules/template/views/StoreTemplates.vue'
import { http } from '@/shared/api/http'

vi.mock('@/shared/api/http', () => ({ http: { get: vi.fn(), put: vi.fn(), delete: vi.fn(), post: vi.fn() } }))
vi.mock('@/shared/toast', () => ({ toast: vi.fn() }))
const root = '/api/templates/listing'
beforeEach(() => {
  vi.mocked(http.get).mockImplementation(async url => ({ data: { list: url.endsWith('/stores')
    ? [{ id: 7, name: 'Store', bindings: { sku: 1, image: 1, video: null } }]
    : [{ id: 1, name: 'First', kind: 'retouch', config: { enableZoom: true } }, { id: 2, name: 'Second', isDefault: true, config: {} }] } }))
})
async function page() {
  const wrapper = mount(StoreTemplates, { global: { stubs: { RouterLink: true } } })
  await flushPromises()
  return wrapper
}

it('confirms replacements and protects unbind with the displayed ID', async () => {
  const wrapper = await page()
  const select = wrapper.get('select')
  const confirm = vi.spyOn(window, 'confirm').mockReturnValue(false)
  await select.setValue('2')
  expect(http.put).not.toHaveBeenCalled()
  confirm.mockReturnValue(true)
  await select.setValue('2')
  await flushPromises()
  expect(http.put).toHaveBeenCalledWith(root + '/stores/7/sku', { templateId: 2, expectedId: 1, replace: true })
  await select.setValue('')
  await flushPromises()
  expect(http.delete).toHaveBeenCalledWith(root + '/stores/7/sku', { params: { expectedId: 1 } })
  expect(wrapper.text()).toContain('未绑定时使用 Second')
})

it('uses existing image library and surfaces conflicts', async () => {
  const wrapper = await page()
  await wrapper.findAll('nav button')[1].trigger('click')
  await flushPromises()
  expect(http.get).toHaveBeenCalledWith('/api/media/watermark/templates')
  expect(wrapper.text()).toContain('改图 · 已绑定 1')
  vi.spyOn(window, 'confirm').mockReturnValue(true)
  vi.mocked(http.put).mockRejectedValueOnce(new Error('绑定已变更'))
  await wrapper.get('select').setValue('2')
  await flushPromises()
  expect(wrapper.get('[role=alert]').text()).toContain('绑定已变更')
})

it('saves slideshow settings through the video library', async () => {
  const wrapper = await page()
  await wrapper.findAll('nav button')[2].trigger('click')
  await flushPromises()
  await wrapper.get('article header button').trigger('click')
  await wrapper.get('form input').setValue('clip')
  await wrapper.get('form select').setValue('1:1')
  await wrapper.get('form').trigger('submit')
  await flushPromises()
  expect(http.post).toHaveBeenCalledWith(root + '/library/video', {
    name: 'clip', enabled: true, isDefault: false,
    config: { mode: 'slideshow', preset: '1:1', durationSec: 10, maxImages: 8 },
  })
})

it('reuses the sample identity and previews saved products by ID', async () => {
  const wrapper = await page()
  await wrapper.get('article header button').trigger('click')
  vi.mocked(http.post).mockResolvedValue({ data: { previewToken: 'demo', skus: [{ offerId: 'B-test' }] } })
  const button = wrapper.findAll('form button').find(el => el.text() === '预览货号')!
  await button.trigger('click')
  await flushPromises()
  await button.trigger('click')
  await flushPromises()
  expect(http.post).toHaveBeenLastCalledWith(root + '/sku/preview', expect.objectContaining({ previewToken: 'demo' }))
  await wrapper.get('input[placeholder="留空使用示例"]').setValue('p1')
  expect(wrapper.get('output').text()).toBe('')
  await button.trigger('click')
  await flushPromises()
  expect(http.post).toHaveBeenLastCalledWith(root + '/sku/preview', { config: expect.any(Object), productId: 'p1' })
  expect(wrapper.get('output').text()).toBe('B-test')
})
