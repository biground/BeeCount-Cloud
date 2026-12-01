import { useEffect, useState } from 'react'
import { Sparkles } from 'lucide-react'
import { Button, Card, CardContent, useLocale, useT, useToast } from '@beecount/ui'
import { commitAiFile, previewAiFile, type AiFilePreview } from '@beecount/api-client'

import { useAuth } from '../../context/AuthContext'
import { useLedgers } from '../../context/LedgersContext'
import { localizeError } from '../../i18n/errors'
import { TransactionsPreviewCard } from './TransactionsPreviewCard'

export function AiFileImport({ initialLedger }: { initialLedger: string }) {
  const { token } = useAuth()
  const { ledgers } = useLedgers()
  const { locale } = useLocale()
  const t = useT()
  const toast = useToast()
  const [open, setOpen] = useState(false)
  const [ledger, setLedger] = useState('')
  const [busy, setBusy] = useState(false)
  const [filename, setFilename] = useState('')
  const [preview, setPreview] = useState<AiFilePreview | null>(null)
  const [completed, setCompleted] = useState<number | null>(null)
  const target = ledger || initialLedger
  const english = locale === 'en'
  const text = (zh: string, en: string) => english ? en : zh
  const fields: Record<string, string> = {
    happened_at: text('日期', 'Date'), amount: text('金额', 'Amount'), type: text('类型', 'Type'),
    category: text('分类', 'Category'), subcategory: text('二级分类', 'Subcategory'),
    account: text('账户', 'Account'), from_account: text('转出账户', 'From account'),
    to_account: text('转入账户', 'To account'), merchant: text('商户', 'Merchant'),
    note: text('备注', 'Note'), tags: text('标签', 'Tags'), currency: text('币种', 'Currency'),
  }

  useEffect(() => {
    if (preview && preview.ledger_id !== target) { setPreview(null); setFilename('') }
  }, [preview, target])

  async function selectFile(file: File) {
    setBusy(true)
    setFilename(file.name)
    setPreview(null)
    setCompleted(null)
    try {
      setPreview(await previewAiFile(token, file, target))
    } catch (err) {
      toast.error(localizeError(err, t))
    } finally {
      setBusy(false)
    }
  }

  async function commit() {
    if (!preview) return
    setBusy(true)
    try {
      const result = await commitAiFile(token, preview.preview_id)
      setCompleted(result.accepted)
      setPreview(null)
    } catch (err) {
      toast.error(localizeError(err, t))
    } finally {
      setBusy(false)
    }
  }

  return (
    <Card className="bc-panel border-primary/30">
      <CardContent className="space-y-4 p-4">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div>
            <h2 className="flex items-center gap-2 text-sm font-semibold"><Sparkles className="h-4 w-4 text-primary" />
              {text('AI 智能导入（CSV / XLSX）', 'AI import (CSV / XLSX)')}
            </h2>
            <p className="mt-1 text-xs text-muted-foreground">
              {text('识别其他记账应用的账单，预览后再导入。', 'Recognize bills from other apps and review before importing.')}
            </p>
          </div>
          <Button variant="outline" size="sm" onClick={() => setOpen(!open)} aria-expanded={open}>
            {open ? text('收起', 'Close') : text('开始识别', 'Start')}
          </Button>
        </div>
        {open && <div className="space-y-4 border-t border-border/60 pt-4">
          <p className="text-xs text-muted-foreground">
            {text('表头、样本及需要识别的行会发送至已配置的 AI 服务。',
              'Headers, samples and ambiguous rows are sent to the configured AI service.')}
          </p>
          <div className="flex flex-wrap items-end gap-3">
            <label className="space-y-1 text-xs">
              <span className="block">{text('导入账本', 'Target ledger')}</span>
              <select className="h-9 rounded-md border border-input bg-background px-2" value={target}
                disabled={busy} onChange={(event) => { setLedger(event.target.value); setPreview(null); setFilename(''); setCompleted(null) }}>
                <option value="">{text('请选择账本', 'Choose a ledger')}</option>
                {ledgers.map((item) => <option key={item.ledger_id} value={item.ledger_id}>{item.ledger_name}</option>)}
              </select>
            </label>
            <label className="space-y-1 text-xs">
              <span className="block">{text('选择文件', 'Choose file')}</span>
              <input type="file" accept=".csv,.xlsx" disabled={busy || !target}
                onChange={(event) => { const file = event.target.files?.[0]; if (file) void selectFile(file); event.target.value = '' }} />
            </label>
            {busy && <span role="status" className="text-xs text-muted-foreground">{text('正在处理，请稍候…', 'Processing…')}</span>}
          </div>
          {filename && <p className="text-xs text-muted-foreground">{text('已选择', 'Selected')}: {filename}</p>}
          {completed !== null && <p role="status" className="text-sm text-emerald-600">
            {text(`导入完成，新增 ${completed} 笔。`, `Import complete: ${completed} transactions added.`)}
          </p>}
          {preview && <div className="space-y-4">
            <div className="rounded-md bg-muted/40 p-3 text-sm">
              <p>{text('识别来源', 'Source')}: {preview.source_format}</p>
              <p>{text('预计导入', 'To import')}: {preview.estimated_count} · {text('重复跳过', 'Duplicates')}: {preview.duplicate_count}
                {preview.ignored_count > 0 && <> · {text('非交易行', 'Non-transaction rows')}: {preview.ignored_count}</>}
              </p>
              {Object.entries(preview.totals_by_currency).map(([currency, totals]) => <p key={currency}>
                {currency} · {text('收入', 'Income')}: {totals.income.toFixed(2)} · {text('支出', 'Expense')}: {totals.expense.toFixed(2)}
              </p>)}
            </div>
            <details className="text-xs">
              <summary className="cursor-pointer font-medium">{text('查看识别的列映射', 'View column mapping')}</summary>
              {Object.entries(preview.sheet_mappings).map(([sheet, mapping]) => <div key={sheet} className="mt-2">
                <strong>{sheet}</strong>: {Object.entries(mapping).filter(([, value]) => value)
                  .map(([key, value]) => `${fields[key] || key} → ${value}`).join(' · ')}
              </div>)}
            </details>
            {preview.ignored_count > 0 && <details className="text-xs text-amber-700">
              <summary className="cursor-pointer">{text('查看未导入的非交易行（最多 10 行）', 'View skipped non-transaction rows (up to 10)')}</summary>
              <pre className="mt-2 overflow-auto whitespace-pre-wrap">{JSON.stringify(preview.ignored_rows, null, 2)}</pre>
            </details>}
            <TransactionsPreviewCard showSourceRowNumbers={false} totalRows={preview.estimated_count} samples={preview.sample_transactions.map((tx, index) => ({
              tx_type: tx.type, amount: String(tx.amount), currency_code: tx.currency, happened_at: tx.happened_at,
              category_name: tx.subcategory || tx.category, parent_category_name: tx.subcategory ? tx.category : null,
              account_name: tx.account, from_account_name: tx.from_account || tx.account, to_account_name: tx.to_account,
              tag_names: tx.tags, note: [tx.merchant, tx.note].filter(Boolean).join(' · '), source_row_number: index + 1,
            }))} />
            <div className="flex items-center justify-between gap-3">
              <span className="text-xs text-muted-foreground">{text('预览有效期至', 'Preview expires at')} {new Date(preview.expires_at).toLocaleTimeString()}</span>
              <Button onClick={() => void commit()} disabled={busy || preview.estimated_count === 0}>
                {text(`确认导入 ${preview.estimated_count} 笔`, `Import ${preview.estimated_count} transactions`)}
              </Button>
            </div>
          </div>}
        </div>}
      </CardContent>
    </Card>
  )
}
