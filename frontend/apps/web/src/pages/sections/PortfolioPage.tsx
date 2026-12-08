import { useCallback, useEffect, useRef, useState, type FormEvent } from 'react'
import {
  deletePortfolioTrade, fetchPortfolio, fetchPortfolioTrades, parsePortfolioScreenshot, refreshPortfolioQuotes,
  savePortfolioConfig, saveTrades, type FeeConfig, type Money, type PortfolioSummary, type PortfolioTrade,
} from '@beecount/api-client'
import { useAuth } from '../../context/AuthContext'
import { useLedgers } from '../../context/LedgersContext'

const field = 'w-full rounded-md border border-border bg-background px-3 py-2 text-sm'
const button = 'rounded-md border border-border px-3 py-2 text-sm font-medium hover:bg-muted disabled:opacity-50'
const primary = `${button} border-primary bg-primary text-primary-foreground hover:opacity-90`
const money = (n: Money | null | undefined) => n == null ? '—' : Number(n).toLocaleString('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })
const price = (n: Money | null | undefined) => n == null ? '—' : Number(n).toLocaleString('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 4 })
const timeNow = () => new Date(Date.now() + 8 * 3600000).toISOString().slice(0, 16)
const emptyTrade = (): PortfolioTrade => ({ symbol: '', name: '', asset_type: 'stock', side: 'buy', price: '', shares: 0, traded_at: timeNow() })
const toInputTime = (time: string | null | undefined) => time ? time.slice(0, 16) : ''
const prepare = (trade: PortfolioTrade): PortfolioTrade => {
  const result = { ...trade, traded_at: `${toInputTime(trade.traded_at)}:00+08:00`, shares: Number(trade.shares) }
  for (const key of (trade.fee_estimated || []) as Array<'commission' | 'stamp_duty' | 'transfer_fee' | 'total_fee'>) delete result[key]
  delete result.fee_estimated
  delete result.source_type
  delete result.id
  return result
}

export function PortfolioOverview({ data }: { data: PortfolioSummary }) {
  const metrics: Array<[string, Money | null]> = [['持仓市值', data.market_value], ['当日盈亏', data.daily_pnl], ['累计浮动盈亏', data.floating_pnl], ['证券总资产', data.total_assets]]
  return <>
    <div className="grid gap-3 sm:grid-cols-2 xl:grid-cols-4">
      {metrics.map(([label, value]) => <div key={label} className="card p-5">
        <div className="text-sm text-muted-foreground">{label}</div>
        <div className="mt-2 text-2xl font-semibold tabular-nums">{value == null && label === '证券总资产' ? '未设置' : money(value)}</div>
      </div>)}
    </div>
    <div className="card mt-4 overflow-hidden">
      <div className="flex flex-wrap items-baseline justify-between gap-2 border-b border-border p-5">
        <h2 className="text-lg font-semibold">当前持仓</h2>
        <span className="text-xs text-muted-foreground">当日盈亏 =（最新价 − 昨收）× 当前股数</span>
      </div>
      {data.positions.length === 0 ? <p className="p-6 text-sm text-muted-foreground">暂无持仓，添加成交或导入截图开始追踪。</p> :
        <div className="overflow-x-auto"><table className="w-full min-w-[780px] text-left text-sm">
          <thead className="bg-muted/40 text-xs text-muted-foreground"><tr>{['证券', '持仓股数', '摊薄成本', '最新 / 昨收', '持仓市值', '当日盈亏', '浮动盈亏 / 收益率'].map(x => <th key={x} className="px-4 py-3 font-medium">{x}</th>)}</tr></thead>
          <tbody>{data.positions.map(p => <tr key={p.symbol} className="border-t border-border/60 tabular-nums">
            <td className="px-4 py-4"><div className="font-medium">{p.name}</div><div className="text-xs text-muted-foreground">{p.symbol} · {p.asset_type.toUpperCase()}</div></td>
            <td className="px-4 py-4">{p.shares}</td><td className="px-4 py-4">{price(p.cost_per_share)}</td>
            <td className="px-4 py-4">{price(p.price)} / {price(p.previous_close)}<div className="text-xs text-muted-foreground">{p.quote_updated_at ? new Date(p.quote_updated_at).toLocaleString('zh-CN', { timeZone: 'Asia/Shanghai' }) : '暂无行情'}</div></td>
            <td className="px-4 py-4">{money(p.market_value)}</td><td className="px-4 py-4">{money(p.daily_pnl)}</td>
            <td className="px-4 py-4">{money(p.floating_pnl)} / {p.return_rate == null ? '—' : `${money(p.return_rate)}%`}</td>
          </tr>)}</tbody>
        </table></div>}
      {!data.quotes_complete && <p className="border-t border-border p-4 text-sm text-amber-700">部分持仓缺少行情，合计暂不可用。请刷新行情。</p>}
    </div>
  </>
}

function TradeEditor({ value, onChange }: { value: PortfolioTrade; onChange: (v: PortfolioTrade) => void }) {
  const change = (patch: Partial<PortfolioTrade>) => {
    const next = { ...value, ...patch }
    if (['price', 'shares', 'side', 'asset_type'].some(key => key in patch)) {
      for (const key of (value.fee_estimated || []) as Array<'commission' | 'stamp_duty' | 'transfer_fee' | 'total_fee'>) next[key] = null
    }
    onChange(next)
  }
  const feeChange = (key: 'commission' | 'stamp_duty' | 'transfer_fee' | 'total_fee', input: string) => {
    const estimated = (value.fee_estimated || []).filter(k => k !== key)
    if (!input) estimated.push(key)
    onChange({ ...value, [key]: input || null, fee_estimated: estimated,
      ...(key !== 'total_fee' && estimated.includes('total_fee') ? { total_fee: null } : {}) })
  }
  return <><div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-4">
    <label className="text-xs text-muted-foreground">证券代码<input className={field} required pattern="[0-9]{6}" value={value.symbol || ''} onChange={e => change({symbol: e.target.value})} /></label>
    <label className="text-xs text-muted-foreground">证券名称<input className={field} required value={value.name || ''} onChange={e => change({name: e.target.value})} /></label>
    <label className="text-xs text-muted-foreground">类型<select className={field} value={value.asset_type || ''} required onChange={e => change({asset_type: e.target.value as PortfolioTrade['asset_type']})}><option value="">请选择</option><option value="stock">股票</option><option value="etf">ETF</option></select></label>
    <label className="text-xs text-muted-foreground">方向<select className={field} value={value.side || ''} required onChange={e => change({side: e.target.value as PortfolioTrade['side'], ...(e.target.value === 'dividend' ? {price: '0', shares: 0} : value.side === 'dividend' ? {price: '', shares: 0} : {})})}><option value="">请选择</option><option value="buy">买入</option><option value="sell">卖出</option><option value="dividend">分红</option></select></label>
    {value.side === 'dividend' ? <label className="text-xs text-muted-foreground">分红金额<input className={field} type="number" min="0.01" step="0.01" required value={value.gross_amount ?? ''} onChange={e => change({gross_amount: e.target.value, price: '0', shares: 0})} /></label> : <>
      <label className="text-xs text-muted-foreground">成交价 / 期初成本价<input className={field} type="number" min="0.0001" step="0.0001" required value={value.price ?? ''} onChange={e => change({price: e.target.value})} /></label>
      <label className="text-xs text-muted-foreground">股数<input className={field} type="number" min="1" step="1" required value={value.shares || ''} onChange={e => change({shares: Number(e.target.value)})} /></label>
    </>}
    <label className="text-xs text-muted-foreground">成交 / 期初日期（北京时间）<input className={field} type="datetime-local" required value={toInputTime(value.traded_at)} onChange={e => change({traded_at: e.target.value})} /></label>
    <label className="text-xs text-muted-foreground">备注<input className={field} value={value.note || ''} onChange={e => change({note: e.target.value})} /></label>
  </div><details className="mt-3"><summary className="cursor-pointer text-sm text-muted-foreground">核对或手动填写实际手续费</summary><div className="mt-3 grid gap-3 sm:grid-cols-2 lg:grid-cols-4">
    {([['commission', '佣金'], ['stamp_duty', '印花税'], ['transfer_fee', '过户费'], ['total_fee', '手续费总额']] as const).map(([key, label]) => <label key={key} className="text-xs text-muted-foreground">{label}{value.fee_estimated?.includes(key) ? '（预估）' : ''}<input className={field} type="number" min="0" step="0.01" placeholder="按模板计算" value={value[key] ?? ''} onChange={e => feeChange(key, e.target.value)} /></label>)}
  </div></details></>
}

export function PortfolioPage() {
  const { token } = useAuth()
  const { activeLedgerId } = useLedgers()
  const activeLedgerRef = useRef(activeLedgerId)
  activeLedgerRef.current = activeLedgerId
  const [data, setData] = useState<PortfolioSummary | null>(null)
  const [trades, setTrades] = useState<PortfolioTrade[]>([])
  const [fee, setFee] = useState<FeeConfig | null>(null)
  const [manual, setManual] = useState<PortfolioTrade>(emptyTrade)
  const [preview, setPreview] = useState<PortfolioTrade[]>([])
  const [busy, setBusy] = useState(false)
  const [message, setMessage] = useState('')
  const pendingTrades = useRef(new WeakMap<HTMLFormElement, { payload: string; id: string }>())
  const load = useCallback(async () => {
    if (!activeLedgerId) return
    const [summary, rows] = await Promise.all([fetchPortfolio(token, activeLedgerId), fetchPortfolioTrades(token, activeLedgerId)])
    if (activeLedgerRef.current !== activeLedgerId) return
    setData(summary); setFee(summary.fee_config); setTrades(rows)
  }, [activeLedgerId, token])
  useEffect(() => { setData(null); setPreview([]); setTrades([]); if (activeLedgerId) void load().catch(e => setMessage(String(e))) }, [activeLedgerId, load])
  const run = useCallback(async (action: () => Promise<void>) => {
    if (busy) return
    setBusy(true); setMessage('')
    try { await action() } catch (error) { setMessage(error instanceof Error ? error.message : String(error)) } finally { setBusy(false) }
  }, [busy])
  const parse = useCallback((file: Blob) => {
    if (!activeLedgerId) return
    void run(async () => {
      const result = await parsePortfolioScreenshot(token, activeLedgerId, file)
      if (activeLedgerRef.current !== activeLedgerId) return
      setPreview(result.trades); setMessage('请逐项核对识别结果；缺失日期必须手动填写。')
    })
  }, [activeLedgerId, token, run])
  useEffect(() => {
    const onPaste = (event: ClipboardEvent) => {
      const image = Array.from(event.clipboardData?.items || []).find(item => item.type.startsWith('image/'))?.getAsFile()
      if (image) { event.preventDefault(); parse(image) }
    }
    window.addEventListener('paste', onPaste)
    return () => window.removeEventListener('paste', onPaste)
  }, [parse])
  if (!activeLedgerId) return <div className="card p-6">请先选择账本。</div>
  const submit = (event: FormEvent<HTMLFormElement>, rows: PortfolioTrade[], done: () => void) => {
    event.preventDefault()
    const form = event.currentTarget
    void run(async () => {
      const trades = rows.map(prepare)
      const payload = JSON.stringify([activeLedgerId, trades])
      let submission = pendingTrades.current.get(form)
      if (submission?.payload !== payload) {
        const id = Array.from(crypto.getRandomValues(new Uint8Array(16)), byte => byte.toString(16).padStart(2, '0')).join('')
        submission = { payload, id }
        pendingTrades.current.set(form, submission)
      }
      await saveTrades(token, activeLedgerId, trades, submission.id)
      pendingTrades.current.delete(form)
      if (activeLedgerRef.current !== activeLedgerId) return
      done(); await load(); setMessage('已保存成交。')
    })
  }
  return <div className="mx-auto max-w-7xl space-y-4 pb-20">
    <div className="flex flex-wrap items-end justify-between gap-4 py-3">
      <div><p className="text-xs font-medium uppercase tracking-widest text-muted-foreground">Portfolio / A shares</p><h1 className="mt-1 text-2xl font-semibold">A 股持仓</h1><p className="mt-1 text-sm text-muted-foreground">记录成交，追踪持仓估值；证券盈亏不计入消费统计。</p></div>
      <button className={button} disabled={busy} onClick={() => void run(async () => { const r = await refreshPortfolioQuotes(token, activeLedgerId); await load(); setMessage(r.failed.length || r.stale.length ? `行情获取失败或早于缓存：${[...r.failed, ...r.stale].join('、')}，保留已有行情。` : '行情已刷新。') })}>刷新最新股价</button>
    </div>
    {message && <p role="status" className="rounded-md border border-border bg-muted/40 p-3 text-sm">{message}</p>}
    {data ? <PortfolioOverview data={data} /> : <div className="card p-6 text-sm text-muted-foreground">正在加载持仓…</div>}
    <section className="card p-5"><div className="flex flex-wrap items-center justify-between gap-3"><div><h2 className="text-lg font-semibold">截图识别</h2><p className="mt-1 text-sm text-muted-foreground">上传或直接粘贴华宝智投、同花顺成交 / 持仓截图。</p></div>
      <label className={`${primary} cursor-pointer`}>选择图片<input type="file" accept="image/png,image/jpeg,image/webp" className="sr-only" disabled={busy} onChange={e => { if (e.target.files?.[0]) parse(e.target.files[0]); e.target.value = '' }} /></label></div>
      {preview.length > 0 && <form className="mt-5 space-y-4" onSubmit={e => submit(e, preview, () => setPreview([]))}>
        {preview.map((row, i) => <div key={i} className="rounded-lg border border-border p-4"><div className="mb-3 flex items-center justify-between"><span className="text-sm font-medium">{row.source_type === 'position' ? '期初持仓' : '识别成交'} {i + 1}</span><button type="button" className={button} onClick={() => setPreview(preview.filter((_, index) => index !== i))}>移除</button></div>
          <TradeEditor value={row} onChange={value => setPreview(preview.map((item, index) => index === i ? value : item))} />
          <p className="mt-2 text-xs text-muted-foreground">手续费 {row.total_fee == null ? '将按费率计算' : `${money(row.total_fee)}${row.fee_estimated?.includes('total_fee') ? '（预估，保存时重新计算）' : '（截图显示）'}`}。请核对费用与日期。</p>
        </div>)}
        <div className="flex gap-2"><button className={primary} disabled={busy}>确认并保存 {preview.length} 笔</button><button type="button" className={button} onClick={() => setPreview([])}>取消</button></div>
      </form>}
    </section>
    <section className="card p-5"><h2 className="text-lg font-semibold">快捷录入</h2><p className="mb-4 mt-1 text-sm text-muted-foreground">手续费按当前模板计算；实际券商费用可通过截图识别导入。</p>
      <form className="space-y-4" onSubmit={e => submit(e, [manual], () => setManual(emptyTrade()))}><TradeEditor value={manual} onChange={setManual} /><button className={primary} disabled={busy}>保存成交</button></form>
    </section>
    {fee && <section className="card p-5"><h2 className="text-lg font-semibold">手续费与资金</h2><p className="mb-4 mt-1 text-sm text-muted-foreground">证券期初资金指录入的第一笔成交之前的现金；留空时不推测总资产。现金余额 = 期初资金 + 已录入交易净额。</p>
      <form className="space-y-4" onSubmit={e => { e.preventDefault(); void run(async () => { await savePortfolioConfig(token, activeLedgerId, fee); await load(); setMessage('设置已保存，仅影响之后录入的成交。') }) }}>
        <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-4">
          {([['commission_rate', '佣金率（万 1.5 填 0.00015）'], ['stamp_duty_rate', '股票卖出印花税率'], ['transfer_fee_rate', '股票过户费率'], ['initial_cash', '证券期初资金（元，可留空）']] as const).map(([key, label]) => <label key={key} className="text-xs text-muted-foreground">{label}<input className={field} type="number" min="0" step={key === 'initial_cash' ? '0.01' : '0.00001'} value={fee[key] ?? ''} onChange={e => setFee({...fee, [key]: e.target.value || (key === 'initial_cash' ? null : '')})} /></label>)}
        </div><label className="flex items-center gap-2 text-sm"><input type="checkbox" checked={Number(fee.min_commission) === 0} onChange={e => setFee({...fee, min_commission: e.target.checked ? '0' : '5'})} />免五（关闭时每笔佣金最低 5 元）</label>
        <p className="text-xs text-muted-foreground">ETF 不收印花税和过户费。当前证券现金余额：{data?.cash_balance == null ? '未设置' : money(data.cash_balance)} 元。</p><button className={primary} disabled={busy}>保存设置</button>
      </form>
    </section>}
    <section className="card p-5"><h2 className="text-lg font-semibold">成交记录</h2>{trades.length === 0 ? <p className="mt-3 text-sm text-muted-foreground">暂无记录</p> : <div className="mt-3 space-y-2">{[...trades].reverse().map(row => <div key={row.id} className="flex flex-wrap items-center justify-between gap-3 border-t border-border py-3 text-sm"><span>{row.name} {row.symbol} · {row.side === 'buy' ? '买入' : row.side === 'sell' ? '卖出' : '分红'} · {row.shares} 股 · 净额 {money(row.net_amount)} · 费用 {money(row.total_fee)}<span className="ml-2 text-xs text-muted-foreground">{new Date(row.traded_at).toLocaleString('zh-CN', {timeZone: 'Asia/Shanghai'})}</span></span><button className={button} disabled={busy} onClick={() => { if (window.confirm('删除这笔成交？')) void run(async () => { await deletePortfolioTrade(token, activeLedgerId, row.id!); await load() }) }}>删除</button></div>)}</div>}</section>
  </div>
}
