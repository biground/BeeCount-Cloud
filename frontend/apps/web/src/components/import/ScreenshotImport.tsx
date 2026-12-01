import { useCallback, useEffect, useState } from 'react'
import { ImagePlus } from 'lucide-react'
import { Button, Card, CardContent, useLocale, useT, useToast } from '@beecount/ui'
import { commitScreenshot, previewScreenshot, type ScreenshotPreview } from '@beecount/api-client'

import { useAuth } from '../../context/AuthContext'
import { useLedgers } from '../../context/LedgersContext'
import { localizeError } from '../../i18n/errors'

export function ScreenshotImport({ initialLedger }: { initialLedger: string }) {
  const { token } = useAuth()
  const { ledgers } = useLedgers()
  const { locale } = useLocale()
  const t = useT()
  const toast = useToast()
  const [open, setOpen] = useState(false)
  const [ledger, setLedger] = useState('')
  const [busy, setBusy] = useState(false)
  const [preview, setPreview] = useState<ScreenshotPreview | null>(null)
  const [completed, setCompleted] = useState<number | null>(null)
  const target = ledger || initialLedger
  const text = (zh: string, en: string) => locale === 'en' ? en : zh

  const selectImage = useCallback(async (file: File) => {
    if (!target || busy) return
    setBusy(true)
    setPreview(null)
    setCompleted(null)
    try {
      setPreview(await previewScreenshot(token, file, target))
    } catch (err) {
      toast.error(localizeError(err, t))
    } finally {
      setBusy(false)
    }
  }, [target, busy, token, toast, t])

  useEffect(() => {
    if (!open) return
    function paste(event: ClipboardEvent) {
      const file = Array.from(event.clipboardData?.files || []).find((item) => item.type.startsWith('image/'))
      if (file && target && !busy) { event.preventDefault(); void selectImage(file) }
    }
    window.addEventListener('paste', paste)
    return () => window.removeEventListener('paste', paste)
  }, [open, target, busy, selectImage])

  useEffect(() => {
    if (preview && preview.ledger_id !== target) setPreview(null)
  }, [preview, target])

  async function record() {
    if (!preview) return
    setBusy(true)
    try {
      const result = await commitScreenshot(token, preview.preview_id)
      setCompleted(result.accepted)
      setPreview(null)
    } catch (err) {
      toast.error(localizeError(err, t))
    } finally {
      setBusy(false)
    }
  }

  return <Card className="bc-panel border-primary/30">
    <CardContent className="space-y-4 p-4">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h2 className="flex items-center gap-2 text-sm font-semibold"><ImagePlus className="h-4 w-4 text-primary" />
            {text('截图 AI 识图记账', 'AI screenshot recording')}
          </h2>
          <p className="mt-1 text-xs text-muted-foreground">{text('选择、拖入或粘贴截图，检查后记账。', 'Choose, drop or paste a screenshot and review it before recording.')}</p>
        </div>
        <Button variant="outline" size="sm" onClick={() => setOpen(!open)} aria-expanded={open}>
          {open ? text('收起', 'Close') : text('开始识图', 'Start')}
        </Button>
      </div>
      {open && <div className="space-y-4 border-t border-border/60 pt-4"
        onDragOver={(event) => event.preventDefault()}
        onDrop={(event) => { event.preventDefault(); const file = event.dataTransfer.files[0]; if (file) void selectImage(file) }}>
        <p className="text-xs text-muted-foreground">{text('截图会发送至已配置的 AI 服务。', 'The screenshot is sent to the configured AI service.')}</p>
        <div className="flex flex-wrap items-end gap-3">
          <label className="space-y-1 text-xs"><span className="block">{text('目标账本', 'Target ledger')}</span>
            <select className="h-9 rounded-md border border-input bg-background px-2" value={target} disabled={busy}
              onChange={(event) => { setLedger(event.target.value); setPreview(null); setCompleted(null) }}>
              <option value="">{text('请选择账本', 'Choose a ledger')}</option>
              {ledgers.map((item) => <option key={item.ledger_id} value={item.ledger_id}>{item.ledger_name}</option>)}
            </select>
          </label>
          <label className="space-y-1 text-xs"><span className="block">{text('选择图片或按 Ctrl+V 粘贴', 'Choose an image or paste with Ctrl+V')}</span>
            <input type="file" accept="image/png,image/jpeg,image/webp" disabled={busy || !target}
              onChange={(event) => { const file = event.target.files?.[0]; if (file) void selectImage(file); event.target.value = '' }} />
          </label>
        </div>
        {busy && <p role="status" className="text-xs text-muted-foreground">{text('正在处理，请稍候…', 'Processing…')}</p>}
        {completed !== null && <p role="status" className="text-sm text-emerald-600">
          {completed ? text('记账成功。', 'Transaction recorded.') : text('已存在相同账单，未重复入账。', 'This transaction was already recorded.')}
        </p>}
        {preview && <div className="space-y-3 rounded-md bg-muted/40 p-3 text-sm">
          <p>{text('日期', 'Date')}: {new Date(preview.transaction.happened_at).toLocaleString()}</p>
          <p>{text('金额', 'Amount')}: {preview.transaction.amount.toFixed(2)} {preview.transaction.currency}</p>
          <p>{text('类型', 'Type')}: {preview.transaction.type === 'expense' ? text('支出', 'Expense') :
            preview.transaction.type === 'income' ? text('收入', 'Income') : text('转账', 'Transfer')}</p>
          <p>{text('商户', 'Merchant')}: {preview.transaction.merchant || '—'} · {text('账户', 'Account')}: {preview.transaction.account || '—'}</p>
          <p>{text('分类', 'Category')}: {preview.transaction.category || '—'}</p>
          <p>{text('自动标签', 'Tags')}: {preview.transaction.tags.join('、')}</p>
          <Button onClick={() => void record()} disabled={busy}>{text('确认入账', 'Record transaction')}</Button>
        </div>}
      </div>}
    </CardContent>
  </Card>
}
