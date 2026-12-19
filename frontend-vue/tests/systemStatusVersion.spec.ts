
import { flushPromises, mount } from '@vue/test-utils'
import { beforeEach, describe, expect, it, vi } from 'vitest'

const mocks = vi.hoisted(() => ({
  http: { get: vi.fn(), post: vi.fn(), put: vi.fn() },
}))
vi.mock('@/shared/api/http', () => ({ http: mocks.http }))

import SystemStatus from '../src/modules/system/views/SystemStatus.vue'

function capabilitiesPayload(version: string) {
  return {
    microkernel: {
      status: 'healthy',
      app: 'GeekOzon ERP',
      version,
      architecture: 'FastAPI + Vue3',
      database: { ok: true, error: null },
      registered_engines_count: 8,
      daemon_threads_count: 0,
      active_daemon_names: [],
      worker_executors_count: 8,
    },
    engines: [],
    capabilities: [],
    capability_summary: null,
    topology: { stages: [], flow: [] },
    extension_spec: {
      version: '1.0.0',
      architecture: 'Microkernel',
      principles: [],
      workflow_steps: [],
    },
  }
}

describe('SystemStatus version display', () => {
  beforeEach(() => {
    mocks.http.get.mockReset()
    mocks.http.get.mockImplementation(async (url: string) => {
      if (url === '/api/system/capabilities') {
        return { data: capabilitiesPayload('1.0.0') }
      }
      if (url === '/api/modules') {
        return { data: { modules: [] } }
      }
      throw new Error(`unexpected url: ${url}`)
    })
  })

  it('shows backend microkernel version without -api suffix', async () => {
    const wrapper = mount(SystemStatus)
    await flushPromises()
    const tag = wrapper.find('.version-tag')
    expect(tag.exists()).toBe(true)
    expect(tag.text()).toBe('v1.0.0')
    expect(tag.text()).not.toContain('-api')
  })
})
