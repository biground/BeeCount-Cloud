import { afterEach, describe, expect, it, vi } from 'vitest'
import { renderToStaticMarkup } from 'react-dom/server'
import { LocaleProvider } from '@beecount/ui'
import { fetchHealthDiagnosis, type HealthDiagnosis } from '@beecount/api-client'
import { dictionaries } from './i18n'
import { HealthDiagnosisView } from './components/dashboard/HealthDiagnosisPanel'

const report: HealthDiagnosis = {
  period: 'month', range: { start: '2026-06-01', end_exclusive: '2026-07-01', days: 30 },
  currency: 'CNY', tz_offset_minutes: 480,
  totals: { income: 1000, expense: 600, savings: 400, count: 6 },
  allocation: { needs: 500, wants: 50, unclassified: 50, needs_ratio: 50, wants_ratio: 5,
    savings_ratio: 40, unclassified_ratio: 5, score: 75 },
  engel: { food_amount: 250, food_ratio: 41.67, fixed_amount: 300, fixed_ratio: 50, safety_margin_ratio: 70, score: 70 },
  latte: { available: true, count: 2, total: 50, annual_spend: 608.33, compound_future_value: 7874.57,
    annual_return_rate: .05, investment_years: 10, score: 80 },
  volatility: { daily_stddev: 107.70, daily_cv: 5.39, night_amount: 50, night_ratio: 8.33,
    weekend_amount: 0, weekend_ratio: 0, previous_expense: 100, previous_change_ratio: 500,
    year_expense: 0, year_change_ratio: null, score: 70 },
  health_score: 76.5, label: '轻度失衡',
  analysis: { source: 'rules', summary: '从记录中观察消费结构。', facts: '本期支出 CNY 600.00。', suggestions: ['为饮品设置预算。'] },
  generated_at: '2026-06-16T00:00:00Z',
}

function render(data: HealthDiagnosis | null) {
  return renderToStaticMarkup(<LocaleProvider dictionaries={dictionaries}>
    <HealthDiagnosisView data={data} period="month" anchorDate="2026-06-15" loading={false} error={false}
      onPeriod={() => {}} onAnchor={() => {}} onRefresh={() => {}} />
  </LocaleProvider>)
}

describe('consumption health diagnosis', () => {
  afterEach(() => vi.unstubAllGlobals())

  it('renders the five periods, four theories and server facts', () => {
    vi.stubGlobal('window', { localStorage: { getItem: () => 'zh-CN' } })
    const html = render(report)
    expect(html).toContain('消费指数健康度诊断')
    expect(html).toContain('50 / 30 / 20')
    expect(html).toContain('恩格尔')
    expect(html).toContain('拿铁')
    expect(html).toContain('76.5')
    expect(html).toContain('41.67%')
    expect(html).toContain('608.33')
    expect(html).toContain('小额消费金额')
    expect(html).toContain('8.33%')
    expect(html).toContain('为饮品设置预算。')
    expect((html.match(/aria-pressed=/g) || [])).toHaveLength(5)
  })

  it('shows insufficient data without fabricating a zero score', () => {
    vi.stubGlobal('window', { localStorage: { getItem: () => 'zh-CN' } })
    const html = render({ ...report, health_score: null, label: '数据不足',
      allocation: { ...report.allocation, needs_ratio: null } })
    expect(html).toContain('数据不足')
    expect(html).not.toContain('76.5')
  })

  it('sends the selected period, date, timezone, and refresh to the API', async () => {
    const fetchMock = vi.fn().mockResolvedValue(new Response(JSON.stringify(report), { status: 200 }))
    vi.stubGlobal('fetch', fetchMock)
    await fetchHealthDiagnosis('token', { ledgerId: 'ledger + id', period: 'quarter',
      anchorDate: '2026-06-15', tzOffsetMinutes: 480, refresh: true })
    const url = String(fetchMock.mock.calls[0][0])
    const query = new URL(url, 'http://localhost').searchParams
    expect(query.get('ledger_id')).toBe('ledger + id')
    expect(query.get('period')).toBe('quarter')
    expect(query.get('anchor_date')).toBe('2026-06-15')
    expect(query.get('tz_offset_minutes')).toBe('480')
    expect(query.get('refresh')).toBe('true')
  })
})
