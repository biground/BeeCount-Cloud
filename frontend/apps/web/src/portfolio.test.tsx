import { afterEach, describe, expect, it, vi } from 'vitest'
import { renderToStaticMarkup } from 'react-dom/server'
import { fetchPortfolio, parsePortfolioScreenshot, saveTrades, type PortfolioSummary } from '@beecount/api-client'
import { PortfolioOverview } from './pages/sections/PortfolioPage'
import { parseRoute, routePath } from './state/router'

const summary: PortfolioSummary = {
  positions: [{ symbol: '600519', name: '贵州茅台', asset_type: 'stock', shares: 60,
    cost_basis: '530.25', cost_per_share: '8.8375', price: '13', previous_close: '11',
    market_value: '780', daily_pnl: '120', floating_pnl: '249.75', return_rate: '47.10', quote_updated_at: '2026-06-03T15:00:00+08:00' }],
  market_value: '780', daily_pnl: '120', floating_pnl: '249.75', cash_balance: null,
  total_assets: null, quotes_complete: true, fee_config: { commission_rate: '.00015', min_commission: '5', stamp_duty_rate: '.0005', transfer_fee_rate: '.00001', initial_cash: null },
}

describe('A-share portfolio', () => {
  afterEach(() => vi.unstubAllGlobals())
  it('renders holdings and unknown cash without inventing total assets', () => {
    const html = renderToStaticMarkup(<PortfolioOverview data={summary} />)
    expect(html).toContain('贵州茅台')
    expect(html).toContain('780.00')
    expect(html).toContain('249.75')
    expect(html).toContain('8.8375')
    expect(html).toContain('未设置')
  })
  it('routes to the portfolio page', () => {
    expect(parseRoute('/app/portfolio')).toEqual({ kind: 'app', ledgerId: '', section: 'portfolio' })
    expect(routePath({kind: 'app', ledgerId: '', section: 'portfolio'})).toBe('/app/portfolio')
  })
  it('sends the ledger and preview batch to the server', async () => {
    const fetchMock = vi.fn().mockImplementation(async () => new Response(JSON.stringify(summary), { status: 200 }))
    vi.stubGlobal('fetch', fetchMock)
    await fetchPortfolio('token', 'a + b')
    expect(new URL(String(fetchMock.mock.calls[0][0]), 'http://localhost').searchParams.get('ledger_id')).toBe('a + b')
    await saveTrades('token', 'a + b', [{ symbol: '600519', name: '贵州茅台', asset_type: 'stock', side: 'buy', price: '10', shares: 100, traded_at: '2026-06-01T10:00:00+08:00' }], 'trade-submit')
    const body = JSON.parse(fetchMock.mock.calls[1][1].body)
    expect(body.trades).toHaveLength(1)
    expect(body.operation_id).toBe('trade-submit')
  })
  it('uploads pasted images as multipart previews without recording them', async () => {
    const fetchMock = vi.fn().mockImplementation(async () => new Response(JSON.stringify({trades: []}), { status: 200 }))
    vi.stubGlobal('fetch', fetchMock)
    await parsePortfolioScreenshot('token', 'ledger', new Blob(['image'], {type: 'image/png'}))
    expect(String(fetchMock.mock.calls[0][0])).toContain('/portfolio/screenshot/parse')
    expect(fetchMock.mock.calls[0][1].body.get('ledger_id')).toBe('ledger')
    expect(fetchMock.mock.calls[0][1].body.get('file')).toBeTruthy()
  })
})
