import { API_BASE, authedDelete, authedGet, authedPost, authedPut } from './http'
import { extractApiError } from './errors'

export type Money = string | number
export type FeeConfig = { commission_rate: Money; min_commission: Money; stamp_duty_rate: Money; transfer_fee_rate: Money; initial_cash: Money | null }
export type PortfolioTrade = {
  id?: string; symbol: string; name: string; asset_type: 'stock' | 'etf'; side: 'buy' | 'sell' | 'dividend'
  price: Money; shares: number; traded_at: string; note?: string; gross_amount?: Money | null
  commission?: Money | null; stamp_duty?: Money | null; transfer_fee?: Money | null; total_fee?: Money | null
  net_amount?: Money; source_type?: string; fee_estimated?: string[]
}
export type Position = {
  symbol: string; name: string; asset_type: string; shares: number; cost_basis: Money; cost_per_share: Money
  price: Money | null; previous_close: Money | null; market_value: Money | null; daily_pnl: Money | null
  floating_pnl: Money | null; return_rate: Money | null; quote_updated_at: string | null
}
export type PortfolioSummary = {
  positions: Position[]; market_value: Money | null; daily_pnl: Money | null; floating_pnl: Money | null
  cash_balance: Money | null; total_assets: Money | null; quotes_complete: boolean; fee_config: FeeConfig
}
const path = (suffix: string, ledger: string) => `/portfolio/${suffix}?ledger_id=${encodeURIComponent(ledger)}`
export const fetchPortfolio = (token: string, ledger: string) => authedGet<PortfolioSummary>(path('summary', ledger), token)
export const fetchPortfolioTrades = (token: string, ledger: string) => authedGet<PortfolioTrade[]>(path('trades', ledger), token)
export const refreshPortfolioQuotes = (token: string, ledger: string) => authedPost<{ updated: string[]; stale: string[]; failed: string[] }>(path('refresh-quotes', ledger), token, {})
export const savePortfolioConfig = (token: string, ledger: string, config: FeeConfig) => authedPut<FeeConfig>(path('fee-config', ledger), token, config)
export const saveTrades = (token: string, ledger: string, trades: PortfolioTrade[], operationId?: string) =>
  authedPost(path('trades', ledger), token, { trades, operation_id: operationId })
export const deletePortfolioTrade = (token: string, ledger: string, id: string) => authedDelete(path(`trades/${encodeURIComponent(id)}`, ledger), token)
export async function parsePortfolioScreenshot(token: string, ledger: string, file: Blob): Promise<{ trades: PortfolioTrade[] }> {
  const form = new FormData()
  form.append('file', file, 'screenshot.png')
  form.append('ledger_id', ledger)
  const response = await fetch(`${API_BASE}/portfolio/screenshot/parse`, { method: 'POST', headers: { Authorization: `Bearer ${token}` }, body: form })
  if (!response.ok) throw await extractApiError(response)
  return response.json()
}
