import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'

import { beforeAll, beforeEach, describe, expect, it } from 'vitest'

interface LegacyCollectApi {
  buildRichContentField: (container: HTMLElement, attr: Record<string, unknown>) => void
  renderRichInlinePreview: () => void
  previewRichJson: () => void
}

const LEGACY_COLLECT_PATH = resolve(__dirname, '../public/legacy/collect.js')

function loadLegacyCollect(): LegacyCollectApi {
  const code = readFileSync(LEGACY_COLLECT_PATH, 'utf8')
  const storeStub = { subscribe: () => () => undefined }
  const routerStub = { register: () => undefined }
  const executable = code + '\n;return { buildRichContentField, renderRichInlinePreview, previewRichJson };'
  const factory = new Function('window', 'document', 'Store', 'Router', 'console', executable)
  return factory(window, document, storeStub, routerStub, console) as LegacyCollectApi
}

let legacy: LegacyCollectApi

beforeAll(() => {
  legacy = loadLegacyCollect()
})

beforeEach(() => {
  document.body.innerHTML = ''
})

function renderRichContentField() {
  const container = document.createElement('div')
  container.id = 'richContentAttr'
  document.body.appendChild(container)
  legacy.buildRichContentField(container, { id: 11254, name: 'JSON rich content', required: false })

  const textarea = container.querySelector('textarea.attr-field') as HTMLTextAreaElement
  textarea.value = JSON.stringify({
    version: 0.3,
    content: [{
      widgetName: 'raTextBlock',
      title: { items: [{ type: 'text', content: 'Overview' }] },
      text: { items: [{ type: 'text', content: 'Fixture copy for the preview interaction.' }] },
    }],
  })
  legacy.renderRichInlinePreview()
  return container
}

describe('legacy rich-content editor preview', () => {
  it('keeps inline content compact and opens the bounded preview from its summary', () => {
    const container = renderRichContentField()
    const summary = container.querySelector('.rich-preview-summary') as HTMLButtonElement

    expect(summary.textContent).toContain('已有副内容')
    expect(summary.getAttribute('onclick')).toContain('previewRichJson')
    expect(container.querySelector('#richInlinePreview .rc-widget')).toBeNull()
    expect(container.querySelector('#richInlinePreview img')).toBeNull()
    expect(document.getElementById('richPreviewHost')).toBeNull()

    legacy.previewRichJson()
    const host = document.getElementById('richPreviewHost')!
    const preview = host.shadowRoot?.querySelector('.preview-box') as HTMLElement
    expect(preview).not.toBeNull()
    const modalStyles = host.shadowRoot?.querySelector('style')?.textContent || ''
    expect(modalStyles).toContain('max-width:900px; max-height:85vh')
  })

  it('keeps the modal open for shadow content clicks and closes for close-button or backdrop clicks', () => {
    renderRichContentField()
    legacy.previewRichJson()

    let host = document.getElementById('richPreviewHost')!
    const body = host.shadowRoot?.querySelector('.preview-body')!
    body.dispatchEvent(new MouseEvent('click', { bubbles: true, composed: true }))
    expect(document.getElementById('richPreviewHost')).toBe(host)

    host.shadowRoot?.querySelector<HTMLButtonElement>('.preview-close')?.click()
    expect(document.getElementById('richPreviewHost')).toBeNull()

    legacy.previewRichJson()
    host = document.getElementById('richPreviewHost')!
    host.dispatchEvent(new MouseEvent('click', { bubbles: true, composed: true }))
    expect(document.getElementById('richPreviewHost')).toBeNull()
  })
})
