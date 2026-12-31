import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'

import { describe, expect, it } from 'vitest'

const LEGACY_COLLECT_PATH = resolve(__dirname, '../public/legacy/collect.js')
const source = readFileSync(LEGACY_COLLECT_PATH, 'utf8')

describe('legacy rich-content editor preview', () => {
  it('keeps the editor preview compact and opens the existing modal on explicit click', () => {
    const inlineRenderer = source.match(/function renderRichInlinePreview\(\) \{[\s\S]*?\n\}/)?.[0] || ''

    expect(inlineRenderer).toContain('已有副内容')
    expect(inlineRenderer).toContain('onclick="previewRichJson(this)"')
    expect(inlineRenderer).not.toContain('_renderRichContentHtml(obj)')
    expect(source).toContain('max-width:900px; max-height:85vh')
    expect(source).toContain("close.addEventListener('click', () => host.remove())")
    expect(source).toContain("host.addEventListener('click', (e) => { if (e.target === host) host.remove(); })")
  })
})
