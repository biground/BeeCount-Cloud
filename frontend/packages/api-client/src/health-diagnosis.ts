import { authedGet } from './http'

export type HealthPeriod = 'day' | 'week' | 'month' | 'quarter' | 'year'
export type HealthDiagnosis = {
  period: HealthPeriod
  range: { start: string; end_exclusive: string; days: number }
  currency: string
  tz_offset_minutes: number
  totals: { income: number; expense: number; savings: number; count: number }
  allocation: { needs: number; wants: number; unclassified: number; needs_ratio: number | null;
    wants_ratio: number | null; savings_ratio: number | null; unclassified_ratio: number | null; score: number | null }
  engel: { food_amount: number; food_ratio: number | null; fixed_amount: number; fixed_ratio: number | null;
    safety_margin_ratio: number | null; score: number }
  latte: { available: boolean; count: number | null; total: number | null; annual_spend: number | null;
    compound_future_value: number | null; annual_return_rate: number; investment_years: number; score: number | null }
  volatility: { daily_stddev: number; daily_cv: number | null; night_amount: number; night_ratio: number | null;
    weekend_amount: number; weekend_ratio: number | null; previous_expense: number; previous_change_ratio: number | null;
    year_expense: number; year_change_ratio: number | null; score: number }
  health_score: number | null
  label: string
  analysis: { source: 'ai' | 'rules'; summary: string; facts: string; suggestions: string[] }
  generated_at: string
}

export async function fetchHealthDiagnosis(token: string, options: {
  ledgerId: string; period: HealthPeriod; anchorDate: string; tzOffsetMinutes: number; refresh?: boolean
}): Promise<HealthDiagnosis> {
  const query = new URLSearchParams({ ledger_id: options.ledgerId, period: options.period,
    anchor_date: options.anchorDate, tz_offset_minutes: String(options.tzOffsetMinutes),
    refresh: String(!!options.refresh) })
  return authedGet<HealthDiagnosis>(`/analytics/health-diagnosis?${query}`, token)
}
