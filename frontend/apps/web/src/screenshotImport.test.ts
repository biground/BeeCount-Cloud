import { afterEach, describe, expect, it, vi } from 'vitest'
import { commitScreenshot, previewScreenshot } from '@beecount/api-client'

afterEach(() => vi.unstubAllGlobals())

describe('screenshot import', () => {
  it('previews the selected image and confirms the same draft', async () => {
    const fetchMock = vi.fn()
      .mockResolvedValueOnce(new Response(JSON.stringify({ preview_id: 'preview-1', transaction: { tags: ['网购'] } })))
      .mockResolvedValueOnce(new Response(JSON.stringify({ accepted: 1, results: [] })))
    vi.stubGlobal('fetch', fetchMock)
    const image = new File(['image'], 'bill.png', { type: 'image/png' })
    const preview = await previewScreenshot('token', image, 'home')
    expect(preview.preview_id).toBe('preview-1')
    const [previewUrl, previewOptions] = fetchMock.mock.calls[0]
    expect(previewUrl).toContain('/screenshots/parse?auto_record=false')
    expect(previewOptions.headers.Authorization).toBe('Bearer token')
    expect(previewOptions.body.get('file')).toBe(image)
    expect(previewOptions.body.get('ledger_id')).toBe('home')

    await commitScreenshot('token', preview.preview_id)
    const [, commitOptions] = fetchMock.mock.calls[1]
    expect(commitOptions.body.get('preview_id')).toBe('preview-1')
    expect(commitOptions.body.has('file')).toBe(false)
  })
})
