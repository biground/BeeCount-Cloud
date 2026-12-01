import { useCallback, useEffect, useRef, useState } from 'react'
import { RefreshCw, Sparkles } from 'lucide-react'
import { useT } from '@beecount/ui'
import { fetchHealthDiagnosis, type HealthDiagnosis, type HealthPeriod } from '@beecount/api-client'
import { useAuth } from '../../context/AuthContext'
import { useLedgers } from '../../context/LedgersContext'

const periods: HealthPeriod[] = ['day', 'week', 'month', 'quarter', 'year']
const percentage = (value: number | null) => value === null ? '—' : `${value}%`
const money = (value: number | null, currency: string) =>
  value === null ? '—' : `${currency} ${value.toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`
const barWidth = (value: number | null) => `${Math.max(0, Math.min(100, value ?? 0))}%`

type ViewProps = {
  data: HealthDiagnosis | null
  period: HealthPeriod
  anchorDate: string
  loading: boolean
  error: boolean
  noLedger?: boolean
  onPeriod: (period: HealthPeriod) => void
  onAnchor: (value: string) => void
  onRefresh: () => void
}

export function HealthDiagnosisView({ data, period, anchorDate, loading, error, noLedger,
  onPeriod, onAnchor, onRefresh }: ViewProps) {
  const t = useT()
  const score = data?.health_score ?? null
  const scoreColor = score === null ? 'hsl(var(--muted))' : score >= 80 ? '#10b981' : score >= 60 ? '#f59e0b' : '#f97373'
  const labelKey: Record<string, string> = {
    '数据不足': 'insufficient', '财务稳健': 'stable', '轻度失衡': 'uneven',
    '拿铁因子警报': 'latteAlert', '需要关注': 'attention',
  }
  const allocation = data && [
    { name: t('healthDiagnosis.needs'), value: data.allocation.needs_ratio, target: 50, color: 'bg-emerald-500' },
    { name: t('healthDiagnosis.wants'), value: data.allocation.wants_ratio, target: 30, color: 'bg-amber-400' },
    { name: t('healthDiagnosis.savings'), value: data.allocation.savings_ratio, target: 20, color: 'bg-sky-500' },
  ]
  const metricCard = 'rounded-2xl border border-border/70 bg-background/75 p-4'
  return (
    <section className="bc-panel overflow-hidden rounded-2xl border border-border/70 bg-card p-4 shadow-sm sm:p-6"
      aria-labelledby="health-diagnosis-title">
      <div className="flex flex-wrap items-start justify-between gap-4">
        <div>
          <p className="mb-1 text-[10px] font-semibold uppercase tracking-[0.22em] text-emerald-600">CONSUMPTION HEALTH</p>
          <h2 id="health-diagnosis-title" className="text-lg font-semibold tracking-tight">{t('healthDiagnosis.title')}</h2>
          <p className="mt-1 text-xs text-muted-foreground">{t('healthDiagnosis.subtitle')}</p>
        </div>
        <button type="button" onClick={onRefresh} disabled={loading || noLedger}
          className="inline-flex items-center gap-2 rounded-xl border border-border px-3 py-2 text-xs font-medium hover:bg-muted disabled:opacity-50">
          <RefreshCw className={`h-3.5 w-3.5 ${loading ? 'animate-spin' : ''}`} aria-hidden />
          {t('healthDiagnosis.refresh')}
        </button>
      </div>
      <div className="mt-5 flex flex-wrap items-center justify-between gap-3">
        <div role="group" aria-label={t('healthDiagnosis.period')} className="inline-flex rounded-xl bg-muted/70 p-1">
          {periods.map((item) => <button key={item} type="button" aria-pressed={item === period}
            onClick={() => onPeriod(item)} className={`rounded-lg px-3 py-1.5 text-xs font-medium transition-colors ${
              item === period ? 'bg-card text-foreground shadow-sm' : 'text-muted-foreground hover:text-foreground'
            }`}>{t(`healthDiagnosis.${item}`)}</button>)}
        </div>
        <label className="flex items-center gap-2 text-xs text-muted-foreground">
          {t('healthDiagnosis.anchor')}
          <input type="date" value={anchorDate} onChange={(event) => { if (event.target.value) onAnchor(event.target.value) }}
            className="rounded-lg border border-border bg-background px-2 py-1.5 text-xs text-foreground" />
        </label>
      </div>
      {noLedger ? <p className="py-8 text-center text-sm text-muted-foreground">{t('healthDiagnosis.selectLedger')}</p> : null}
      {loading ? <p role="status" className="py-8 text-center text-sm text-muted-foreground">{t('healthDiagnosis.loading')}</p> : null}
      {error ? <p role="alert" className="py-8 text-center text-sm text-destructive">{t('healthDiagnosis.error')}</p> : null}
      {!loading && data ? <>
        <div className="mt-5 flex flex-wrap items-center gap-5 rounded-2xl bg-emerald-500/[0.06] p-4 sm:p-5">
          <div className="relative grid h-28 w-28 shrink-0 place-items-center rounded-full"
            style={{ background: `conic-gradient(${scoreColor} ${score ?? 0}%, hsl(var(--muted)) 0)` }}
            aria-label={`${t('healthDiagnosis.score')}: ${score ?? '—'}`}>
            <div className="absolute inset-2 rounded-full bg-card" />
            <div className="relative text-center"><div className="text-3xl font-semibold tabular-nums">{score ?? '—'}</div>
              <div className="text-[10px] text-muted-foreground">/ 100</div></div>
          </div>
          <div className="min-w-0 flex-1">
            <div className="text-xs font-medium text-muted-foreground">{t('healthDiagnosis.score')}</div>
            <div className="mt-1 text-xl font-semibold">{t(`healthDiagnosis.${labelKey[data.label] || 'attention'}`)}</div>
            <div className="mt-2 text-xs leading-5 text-muted-foreground">
              {data.range.start} — {data.range.end_exclusive} ({t('healthDiagnosis.endExclusive')})
              <br />{t('healthDiagnosis.income')} {money(data.totals.income, data.currency)} · {t('healthDiagnosis.expense')} {money(data.totals.expense, data.currency)}
            </div>
          </div>
        </div>
        <div className="mt-4 grid gap-3 md:grid-cols-2 xl:grid-cols-4">
          <article className={metricCard}>
            <p className="text-[10px] font-semibold tracking-wider text-emerald-600">01 · WARREN</p>
            <h3 className="mt-1 text-sm font-semibold">50 / 30 / 20</h3>
            <div className="mt-4 space-y-3">{allocation?.map((row) => <div key={row.name}>
              <div className="mb-1 flex justify-between gap-2 text-xs"><span>{row.name}</span>
                <span className="tabular-nums">{percentage(row.value)} <span className="text-muted-foreground">/ {row.target}%</span></span></div>
              <div className="relative h-1.5 rounded-full bg-muted"><div className={`h-full rounded-full ${row.color}`} style={{ width: barWidth(row.value) }} />
                <span className="absolute -top-0.5 h-2.5 w-px bg-foreground/70" style={{ left: `${row.target}%` }} /></div>
            </div>)}</div>
            <p className="mt-3 text-[11px] leading-4 text-muted-foreground">{t('healthDiagnosis.unclassified')} {money(data.allocation.unclassified, data.currency)}</p>
          </article>
          <article className={metricCard}>
            <p className="text-[10px] font-semibold tracking-wider text-amber-600">02 · ENGEL</p>
            <h3 className="mt-1 text-sm font-semibold">{t('healthDiagnosis.engel')}</h3>
            <p className="mt-4 text-2xl font-semibold tabular-nums">{percentage(data.engel.food_ratio)}</p>
            <p className="mt-1 text-[11px] text-muted-foreground">{t('healthDiagnosis.foodShare')}</p>
            <div className="mt-4 space-y-2 border-t border-border/60 pt-3 text-xs">
              <p className="flex justify-between gap-2"><span>{t('healthDiagnosis.fixed')}</span><b>{percentage(data.engel.fixed_ratio)}</b></p>
              <p className="flex justify-between gap-2"><span>{t('healthDiagnosis.margin')}</span><b>{percentage(data.engel.safety_margin_ratio)}</b></p>
            </div>
          </article>
          <article className={metricCard}>
            <p className="text-[10px] font-semibold tracking-wider text-violet-600">03 · THALER / BACH</p>
            <h3 className="mt-1 text-sm font-semibold">{t('healthDiagnosis.latte')}</h3>
            {data.latte.available ? <>
              <p className="mt-4 text-xl font-semibold tabular-nums">{money(data.latte.annual_spend, data.currency)}</p>
              <p className="mt-1 text-[11px] text-muted-foreground">{t('healthDiagnosis.annualSpend')}</p>
              <div className="mt-4 space-y-2 border-t border-border/60 pt-3 text-xs">
                <p className="flex justify-between gap-2"><span>{t('healthDiagnosis.smallCount')}</span><b>{data.latte.count}</b></p>
                <p className="flex justify-between gap-2"><span>{t('healthDiagnosis.smallTotal')}</span><b>{money(data.latte.total, data.currency)}</b></p>
                <p className="flex justify-between gap-2"><span>{t('healthDiagnosis.compound')}</span><b>{money(data.latte.compound_future_value, data.currency)}</b></p>
              </div>
            </> : <p className="mt-4 text-xs text-muted-foreground">{t('healthDiagnosis.currencyUnavailable')}</p>}
          </article>
          <article className={metricCard}>
            <p className="text-[10px] font-semibold tracking-wider text-sky-600">04 · GOSSEN</p>
            <h3 className="mt-1 text-sm font-semibold">{t('healthDiagnosis.volatility')}</h3>
            <p className="mt-4 text-2xl font-semibold tabular-nums">{percentage(data.volatility.night_ratio)}</p>
            <p className="mt-1 text-[11px] text-muted-foreground">{t('healthDiagnosis.night')}</p>
            <div className="mt-4 space-y-2 border-t border-border/60 pt-3 text-xs">
              <p className="flex justify-between gap-2"><span>{t('healthDiagnosis.weekend')}</span><b>{percentage(data.volatility.weekend_ratio)}</b></p>
              <p className="flex justify-between gap-2"><span>{t('healthDiagnosis.stddev')}</span><b>{money(data.volatility.daily_stddev, data.currency)}</b></p>
              <p className="flex justify-between gap-2"><span>{t('healthDiagnosis.cv')}</span><b>{data.volatility.daily_cv ?? '—'}</b></p>
              <p className="flex justify-between gap-2"><span>{t('healthDiagnosis.previous')}</span><b>{percentage(data.volatility.previous_change_ratio)}</b></p>
              <p className="flex justify-between gap-2"><span>{t('healthDiagnosis.yearOnYear')}</span><b>{percentage(data.volatility.year_change_ratio)}</b></p>
            </div>
          </article>
        </div>
        <div className="mt-4 grid gap-3 md:grid-cols-[1fr_1fr]">
          <div className="rounded-2xl border border-emerald-500/20 bg-emerald-500/[0.04] p-4">
            <div className="flex items-center gap-2 text-sm font-semibold"><Sparkles className="h-4 w-4 text-emerald-600" aria-hidden />
              {data.analysis.source === 'ai' ? t('healthDiagnosis.ai') : t('healthDiagnosis.rules')}</div>
            <p className="mt-2 text-sm leading-6 text-muted-foreground">{data.analysis.summary}</p>
            <p className="mt-2 text-xs leading-5 text-muted-foreground">
              {t('healthDiagnosis.expense')} {money(data.totals.expense, data.currency)} · {t('healthDiagnosis.foodShare')} {percentage(data.engel.food_ratio)} · {t('healthDiagnosis.night')} {percentage(data.volatility.night_ratio)}
            </p>
          </div>
          <div className="rounded-2xl border border-border/70 bg-background/75 p-4">
            <h3 className="text-sm font-semibold">{t('healthDiagnosis.actions')}</h3>
            <ul className="mt-2 space-y-2">{data.analysis.suggestions.map((item, index) => <li key={`${index}-${item}`} className="flex gap-2 text-sm leading-5 text-muted-foreground">
              <span className="font-semibold text-emerald-600">0{index + 1}</span>{item}</li>)}</ul>
          </div>
        </div>
        <p className="mt-4 text-[11px] leading-5 text-muted-foreground">{t('healthDiagnosis.method')}</p>
      </> : null}
    </section>
  )
}

function localDate() {
  const now = new Date()
  const local = new Date(now.getTime() - now.getTimezoneOffset() * 60000)
  return local.toISOString().slice(0, 10)
}

export function HealthDiagnosisPanel() {
  const { token } = useAuth()
  const { activeLedgerId } = useLedgers()
  const [period, setPeriod] = useState<HealthPeriod>('month')
  const [anchorDate, setAnchorDate] = useState(localDate)
  const [data, setData] = useState<HealthDiagnosis | null>(null)
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState(false)
  const requestId = useRef(0)
  const load = useCallback(async (refresh = false) => {
    const id = ++requestId.current
    setData(null)
    setError(false)
    if (!activeLedgerId) { setLoading(false); return }
    setLoading(true)
    try {
      const result = await fetchHealthDiagnosis(token, { ledgerId: activeLedgerId, period, anchorDate,
        tzOffsetMinutes: -new Date(`${anchorDate}T12:00:00`).getTimezoneOffset(), refresh })
      if (id === requestId.current) setData(result)
    } catch {
      if (id === requestId.current) setError(true)
    } finally {
      if (id === requestId.current) setLoading(false)
    }
  }, [token, activeLedgerId, period, anchorDate])
  useEffect(() => { void load(); return () => { requestId.current++ } }, [load])
  return <HealthDiagnosisView data={data} period={period} anchorDate={anchorDate} loading={loading} error={error}
    noLedger={!activeLedgerId} onPeriod={setPeriod} onAnchor={setAnchorDate} onRefresh={() => { void load(true) }} />
}
