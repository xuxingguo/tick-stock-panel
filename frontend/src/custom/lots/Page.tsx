import { useEffect, useMemo, useRef, useState, type ReactNode } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { useNavigate } from 'react-router-dom'
import { AlertTriangle, ArrowUpRight, CalendarClock, ClipboardPaste, Pencil, Plus, Search, Trash2, Upload } from 'lucide-react'
import { api, type Lot, type LotImportItem, type LotImportResult } from '@/lib/api'
import { fetchDailyBatchChunked } from '@/lib/klineBatchChunked'
import { QK } from '@/lib/queryKeys'
import { cn } from '@/lib/cn'
import { fmtPct, fmtPrice, fmtVolume, priceColorClass } from '@/lib/format'
import { setUiPref } from '@/lib/uiPrefs'
import { PageHeader } from '@/components/PageHeader'
import { Modal } from '@/components/Modal'
import { DatePicker } from '@/components/DatePicker'
import { DateShortcuts } from '@/components/DateShortcuts'
import { StockPreviewDialog } from '@/components/StockPreviewDialog'
import { toNavItems } from '@/lib/listNav'
import { boardTag } from '@/components/stock-table/primitives'

const emptyDraft = (): Lot => ({
  id: '',
  symbol: '',
  qty: 0,
  cost_price: 0,
  buy_date: '',
  target_pct: 0,
  stop_pct: 0,
  remind_date: '',
  lead_days: 1,
})

/** 剩余天数单元格: 到期日 − 今天, 可为负 = 已超期; 无到期日 → — */
function RemainingDays({ remind }: { remind?: string | null }) {
  if (!remind) return <span className="text-muted/60">—</span>
  const remindMs = new Date(`${remind}T00:00:00`).getTime()
  const today = new Date()
  today.setHours(0, 0, 0, 0)
  const n = Math.floor((remindMs - today.getTime()) / 86400000)
  if (n < 0) return <span className="font-mono text-warning">已超期{-n}天</span>
  return <span className="font-mono text-secondary">{n}天</span>
}

/** 成本 vs 现价的盈亏% (纯价格比例, 无数量参与) */
function CostPnL({ close, cost }: { close?: number; cost: number }) {
  if (close == null || !(cost > 0)) return <span className="text-muted/60">—</span>
  const pnl = (close - cost) / cost
  return <span className={cn('font-mono', priceColorClass(pnl))}>{fmtPct(pnl)}</span>
}

/** 成本 vs 现价的盈亏金额 = (现价 − 成本价) × 数量 */
function CostPnLAmount({ close, cost, qty }: { close?: number; cost: number; qty: number }) {
  if (close == null || !(cost > 0) || !(qty > 0)) return <span className="text-muted/60">—</span>
  const amt = (close - cost) * qty
  return <span className={cn('font-mono', priceColorClass(amt))}>{fmtVolume(amt)}</span>
}

/** 当日盈亏金额 = (现价 − 昨收) × 数量; 当日K未更新(非交易日/盘前)时显示 — */
function DayPnLAmount({
  close,
  prevClose,
  qty,
  isToday,
}: { close?: number; prevClose?: number; qty: number; isToday: boolean }) {
  if (!isToday || close == null || prevClose == null || !(prevClose > 0) || !(qty > 0)) {
    return <span className="text-muted/60">—</span>
  }
  const amt = (close - prevClose) * qty
  return <span className={cn('font-mono', priceColorClass(amt))}>{fmtVolume(amt)}</span>
}

/** 当日盈亏% = 现价 / 昨收 − 1 */
function DayPnL({
  close,
  prevClose,
  isToday,
}: { close?: number; prevClose?: number; isToday: boolean }) {
  if (!isToday || close == null || prevClose == null || !(prevClose > 0)) {
    return <span className="text-muted/60">—</span>
  }
  const pct = (close - prevClose) / prevClose
  return <span className={cn('font-mono', priceColorClass(pct))}>{fmtPct(pct)}</span>
}

/** 千分位金额 — 账户口径 (可用金额/总资产/市值), 与券商软件一致保留 2 位 */
function fmtMoney(v: number | null | undefined): string {
  if (v == null || !Number.isFinite(v)) return '—'
  const sign = v < 0 ? '-' : ''
  return `${sign}${Math.abs(v).toLocaleString('zh-CN', {
    minimumFractionDigits: 2,
    maximumFractionDigits: 2,
  })}`
}

/**
 * 成本价展示: 固定 3 位小数 (与券商软件口径一致)。
 *
 * 必须格式化: 导入时按「成本金额 ÷ 数量」反算, 浮点除法会产出
 * 198.03869999999998 / 0.4480851788756388 这种值, 直接渲染会把表格撑变形。
 * 存储保留原始精度 (盈亏按未 round 的成本算, 与券商对账才不漂移),
 * 只在这里收口显示。
 */
function fmtCost(v: number | null | undefined): string {
  if (v == null || !Number.isFinite(v) || v <= 0) return '—'
  return v.toFixed(3)
}

/** 成本价进入编辑框的值: 去掉浮点尾巴但保留 4 位, 保存后不影响对账 */
function costInputValue(v: number | null | undefined): string {
  if (v == null || !Number.isFinite(v) || v === 0) return ''
  return String(Math.round(v * 1e4) / 1e4)
}

/** 读 localStorage 数值 (与 uiPrefs.ts 的 float / bool01 编码保持一致) */
function readNum(key: string): number | null {
  try {
    const raw = localStorage.getItem(key)
    if (raw == null || raw === '') return null
    const n = Number.parseFloat(raw)
    return Number.isFinite(n) ? n : null
  } catch {
    return null
  }
}

function readBool(key: string): boolean {
  try {
    return localStorage.getItem(key) === '1'
  } catch {
    return false
  }
}

/** 可编辑金额输入: 失焦/回车提交, 清空 = 回自动值 (null) */
function MoneyInput({
  value,
  onCommit,
  placeholder = '点击输入',
  strong = false,
}: {
  value: number | null
  onCommit: (v: number | null) => void
  placeholder?: string
  strong?: boolean
}) {
  const [draft, setDraft] = useState(value == null ? '' : String(value))
  const [focused, setFocused] = useState(false)

  // 外部值变化 (自动重算/恢复自动) 时同步草稿, 但不要在用户输入时打断
  useEffect(() => {
    if (!focused) setDraft(value == null ? '' : String(value))
  }, [value, focused])

  const commit = () => {
    const raw = draft.replace(/[,，\s元¥]/g, '')
    if (!raw) {
      setDraft('')
      onCommit(null)
      return
    }
    const n = Number.parseFloat(raw)
    if (!Number.isFinite(n)) {
      setDraft(value == null ? '' : String(value))
      return
    }
    onCommit(n)
  }

  return (
    <input
      value={draft}
      onChange={(e) => setDraft(e.target.value)}
      onFocus={(e) => {
        setFocused(true)
        e.currentTarget.select()
      }}
      onBlur={() => {
        setFocused(false)
        commit()
      }}
      onKeyDown={(e) => {
        if (e.key === 'Enter') e.currentTarget.blur()
        if (e.key === 'Escape') {
          setDraft(value == null ? '' : String(value))
          e.currentTarget.blur()
        }
      }}
      inputMode="decimal"
      placeholder={placeholder}
      title="点击可直接输入, 回车确认"
      className={cn(
        'w-32 rounded border-b border-dashed border-border/70 bg-transparent px-0.5 text-right font-mono tabular-nums outline-none transition-colors',
        'hover:border-accent/50 focus:border-accent focus:border-solid',
        strong ? 'text-base font-medium text-foreground' : 'text-sm text-foreground',
        draft === '' && 'text-muted/60',
      )}
    />
  )
}

/** 汇总卡片的一格 */
function Stat({ label, children, hint }: { label: string; children: ReactNode; hint?: ReactNode }) {
  return (
    <div className="min-w-0">
      <div className="text-[10px] uppercase tracking-wide text-muted">{label}</div>
      <div className="mt-0.5 flex items-baseline gap-1.5 whitespace-nowrap">{children}</div>
      {hint && <div className="mt-0.5 text-[10px] text-muted/70">{hint}</div>}
    </div>
  )
}

/** 仓位占比 = 该批市值 / 总资产 (总资产未填时显示 —) */
function PositionPct({
  close,
  qty,
  totalAssets,
}: { close?: number; qty: number; totalAssets: number | null }) {
  if (close == null || !(qty > 0) || totalAssets == null || !(totalAssets > 0)) {
    return <span className="text-muted/60">—</span>
  }
  const pct = (close * qty) / totalAssets
  return (
    <span className="inline-flex items-center justify-end gap-1.5">
      <span className="h-1 w-8 overflow-hidden rounded-full bg-elevated">
        <span
          className="block h-full rounded-full bg-accent/70"
          style={{ width: `${Math.min(100, pct * 100)}%` }}
        />
      </span>
      <span className="font-mono tabular-nums text-secondary">{(pct * 100).toFixed(2)}%</span>
    </span>
  )
}

export function Lots() {
  const qc = useQueryClient()
  const navigate = useNavigate()
  const [editing, setEditing] = useState<Lot | null>(null) // null=关闭
  const [showImport, setShowImport] = useState(false)
  const [confirmId, setConfirmId] = useState<string | null>(null)
  const [previewSymbol, setPreviewSymbol] = useState<string | null>(null)
  const resetTimer = useRef<ReturnType<typeof setTimeout> | null>(null)

  const lotsQuery = useQuery({ queryKey: QK.lots, queryFn: api.lotsList })
  const lots = lotsQuery.data?.lots ?? []

  const allSymbols = useMemo(() => Array.from(new Set(lots.map(l => l.symbol))), [lots])
  const namesQuery = useQuery({
    queryKey: QK.instrumentNames(allSymbols),
    queryFn: () => api.instrumentNames(allSymbols),
    enabled: allSymbols.length > 0,
    staleTime: 300000,
  })
  const symbolNames = namesQuery.data?.names ?? {}

  // 9999 哨兵: 未记买入日期的排最后
  const sortedLots = useMemo(() => {
    return [...lots].sort((a, b) => (a.buy_date ?? '9999-12-31').localeCompare(b.buy_date ?? '9999-12-31'))
  }, [lots])
  const lotsNavItems = useMemo(
    () => toNavItems(sortedLots.map(l => ({ symbol: l.symbol, name: symbolNames[l.symbol] }))),
    [sortedLots, symbolNames],
  )

  const dailyQuery = useQuery({
    queryKey: QK.lotsKline(allSymbols.join(',')),
    // 后端单次 symbols 上限 400, 分块拉取合并 (响应形状不变)
    queryFn: () => fetchDailyBatchChunked(allSymbols, 5),
    enabled: allSymbols.length > 0,
    staleTime: 60000,
  })
  // 现价 / 昨收 / 最后一根K线日期 —— 当日盈亏要拿最后一根与前一根比
  const priceInfo = useMemo(() => {
    const last: Record<string, number> = {}
    const prev: Record<string, number> = {}
    const lastDate: Record<string, string> = {}
    for (const [sym, rows] of Object.entries(dailyQuery.data?.data ?? {})) {
      const n = rows.length
      const cur = rows[n - 1]
      if (cur?.close != null) last[sym] = Number(cur.close)
      if (cur?.date) lastDate[sym] = String(cur.date)
      const before = rows[n - 2]
      if (before?.close != null) prev[sym] = Number(before.close)
    }
    return { last, prev, lastDate }
  }, [dailyQuery.data])
  const lastPrices = priceInfo.last

  // 本地今天。最后一根日K不是今天(盘前/休市/无实时注入)时, 当日盈亏不展示, 避免拿昨日的涨跌冒充当日
  const todayStr = useMemo(() => {
    const d = new Date()
    const mm = String(d.getMonth() + 1).padStart(2, '0')
    const dd = String(d.getDate()).padStart(2, '0')
    return `${d.getFullYear()}-${mm}-${dd}`
  }, [])
  const isTodayBar = (sym: string) => (priceInfo.lastDate[sym] ?? '').slice(0, 10) === todayStr

  // —— 账户汇总: 可用金额 / 总资产可手工输入, 其余自动推算 ——
  const [cash, setCash] = useState<number | null>(() => readNum('lots_cash_available'))
  const [totalManual, setTotalManualState] = useState<number | null>(() =>
    readBool('lots_total_manual') ? readNum('lots_total_assets') : null,
  )

  const setCashPref = (v: number | null) => {
    setCash(v)
    setUiPref('lots_cash_available', v == null ? null : String(v))
  }
  const setTotalManual = (v: number | null) => {
    setTotalManualState(v)
    setUiPref('lots_total_assets', v == null ? null : String(v))
    setUiPref('lots_total_manual', v == null ? '0' : '1')
  }

  const account = useMemo(() => {
    let costValue = 0 // 持仓成本 = Σ 成本价 × 数量
    let marketValue = 0 // 持仓市值 = Σ 现价 × 数量
    let prevValue = 0 // 昨收市值, 当日盈亏% 的分母
    let dayPnl = 0
    let dayCount = 0
    let pricedCount = 0
    let lotCount = 0
    for (const lot of lots) {
      const qty = Number(lot.qty) || 0
      if (!(qty > 0)) continue
      lotCount += 1
      costValue += (Number(lot.cost_price) || 0) * qty
      const close = lastPrices[lot.symbol]
      if (close == null) continue
      pricedCount += 1
      marketValue += close * qty
      const prev = priceInfo.prev[lot.symbol]
      const isToday = (priceInfo.lastDate[lot.symbol] ?? '').slice(0, 10) === todayStr
      if (isToday && prev != null && prev > 0) {
        dayPnl += (close - prev) * qty
        prevValue += prev * qty
        dayCount += 1
      }
    }
    const autoTotal = cash != null ? cash + marketValue : null
    const totalAssets = totalManual ?? autoTotal
    const pnl = pricedCount > 0 ? marketValue - costValue : null
    return {
      lotCount,
      pricedCount,
      dayCount,
      costValue,
      marketValue,
      autoTotal,
      totalAssets,
      pnl,
      pnlPct: pnl != null && costValue > 0 ? pnl / costValue : null,
      dayPnl,
      dayPnlPct: dayCount > 0 && prevValue > 0 ? dayPnl / prevValue : null,
      // 仓位 = 持仓市值 / 总资产; 总资产未填时为 null
      positionPct: totalAssets != null && totalAssets > 0 ? marketValue / totalAssets : null,
    }
  }, [lots, lastPrices, priceInfo, cash, totalManual, todayStr])

  const del = useMutation({
    mutationFn: api.lotDelete,
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: QK.lots })
      qc.invalidateQueries({ queryKey: QK.monitorRules })
      setConfirmId(null)
    },
  })

  // 删除: 第一次进确认态, 第二次真删, 3 秒后自动复位 (与监控中心一致)
  const handleClickDelete = (id: string) => {
    if (confirmId === id) {
      if (resetTimer.current) clearTimeout(resetTimer.current)
      setConfirmId(null)
      del.mutate(id)
    } else {
      setConfirmId(id)
      if (resetTimer.current) clearTimeout(resetTimer.current)
      resetTimer.current = setTimeout(() => setConfirmId(null), 3000)
    }
  }

  return (
    <div className="flex flex-col h-full">
      <PageHeader title="持仓提醒" subtitle="记录个股 / ETF 买入批次, 自动生成止盈止损 / 到期监控规则" />
      <div className="flex-1 min-h-0 px-3 py-4">
        <div className="mx-auto max-w-[1680px] space-y-4">
          {/* 账户汇总: 只看这一块就能知道账户状况, 不用再翻券商软件 */}
          <div className="rounded-xl border border-border bg-surface/40 px-4 py-3 shadow-sm">
            <div className="flex flex-wrap items-start gap-x-7 gap-y-3">
              <Stat label="可用金额" hint={<span className="text-muted/60">点数字可改</span>}>
                <MoneyInput value={cash} onCommit={setCashPref} placeholder="点此输入" />
                <span className="text-[10px] text-muted">元</span>
              </Stat>

              <Stat label="持仓市值" hint={<span>{account.pricedCount}/{account.lotCount} 只有现价</span>}>
                <span className="font-mono text-sm tabular-nums text-foreground">{fmtMoney(account.marketValue)}</span>
                <span className="text-[10px] text-muted">元</span>
              </Stat>

              <Stat
                label="总资产"
                hint={
                  totalManual != null ? (
                    <button
                      onClick={() => setTotalManual(null)}
                      className="text-accent hover:underline cursor-pointer"
                      title="恢复为 可用金额 + 持仓市值"
                    >
                      手动值 · 恢复自动
                    </button>
                  ) : (
                    <span className="text-muted/60">
                      {cash == null ? '填可用金额后自动' : '自动 = 可用 + 市值'}
                    </span>
                  )
                }
              >
                <MoneyInput value={totalManual ?? account.autoTotal} onCommit={setTotalManual} strong />
                <span className="text-[10px] text-muted">元</span>
              </Stat>

              <Stat
                label="累计盈亏"
                hint={<span className="text-muted/60">成本 {fmtMoney(account.costValue)}</span>}
              >
                <span className={cn('font-mono text-sm tabular-nums', priceColorClass(account.pnl))}>
                  {fmtMoney(account.pnl)}
                </span>
                <span className={cn('font-mono text-[11px]', priceColorClass(account.pnlPct))}>
                  {fmtPct(account.pnlPct)}
                </span>
              </Stat>

              <Stat
                label="当日盈亏"
                hint={account.dayCount === 0 ? <span className="text-muted/60">今日行情未更新</span> : undefined}
              >
                <span className={cn('font-mono text-sm tabular-nums', priceColorClass(account.dayCount ? account.dayPnl : null))}>
                  {account.dayCount ? fmtMoney(account.dayPnl) : '—'}
                </span>
                <span className={cn('font-mono text-[11px]', priceColorClass(account.dayPnlPct))}>
                  {account.dayCount ? fmtPct(account.dayPnlPct) : '—'}
                </span>
              </Stat>
            </div>

            <div className="mt-3 flex items-center gap-2 border-t border-border/50 pt-2.5 text-[11px] text-muted">
              <span className="shrink-0">
                仓位{' '}
                <span className="font-mono text-foreground">
                  {account.positionPct == null ? '—' : `${(account.positionPct * 100).toFixed(2)}%`}
                </span>
              </span>
              <div className="h-1 flex-1 overflow-hidden rounded-full bg-elevated">
                <div
                  className="h-full rounded-full bg-accent transition-all"
                  style={{ width: `${Math.min(100, Math.max(0, (account.positionPct ?? 0) * 100))}%` }}
                />
              </div>
              <span className="shrink-0">
                现金{' '}
                <span className="font-mono text-foreground">
                  {account.positionPct == null ? '—' : `${((1 - account.positionPct) * 100).toFixed(2)}%`}
                </span>
              </span>
            </div>
          </div>

          <div className="flex items-center justify-between">
            <div className="text-xs text-secondary">{lots.length} 个批次</div>
            <div className="flex items-center gap-2">
              <button
                onClick={() => setShowImport(true)}
                title="粘贴券商持仓表格, 自动对齐批次"
                className="inline-flex h-9 items-center gap-1.5 rounded-btn border border-border bg-surface px-3 text-xs font-medium text-secondary transition-colors hover:bg-elevated hover:text-foreground cursor-pointer"
              >
                <Upload className="h-3.5 w-3.5" />导入持仓
              </button>
              <button
                onClick={() => setEditing(emptyDraft())}
                className="inline-flex h-9 items-center gap-1.5 rounded-btn border border-accent/30 bg-accent/10 px-3 text-xs font-medium text-accent transition-colors hover:bg-accent/15 cursor-pointer"
              >
                <Plus className="h-3.5 w-3.5" />新增批次
              </button>
            </div>
          </div>

          {lotsQuery.isLoading ? (
            <div className="rounded-xl border border-dashed border-border px-6 py-12 text-center text-xs text-muted">加载中…</div>
          ) : lotsQuery.isError ? (
            <div className="rounded-xl border border-dashed border-border px-6 py-12 text-center">
              <div className="text-xs text-danger">批次加载失败</div>
              <button
                onClick={() => lotsQuery.refetch()}
                className="mt-2 rounded-btn border border-border px-3 py-1 text-[11px] text-secondary hover:bg-elevated cursor-pointer"
              >
                重试
              </button>
            </div>
          ) : lots.length === 0 ? (
            <div className="rounded-xl border border-dashed border-border px-6 py-12 text-center">
              <div className="text-sm text-muted">还没有批次</div>
              <div className="mt-1 text-[11px] text-muted/70">记录一笔买入后, 系统会按成本价 ± 止盈/止损% 生成价格监控; 填了到期日则自动生成到期提醒。这里只用于生成提醒, 不是持仓记账。</div>
            </div>
          ) : (
            <div className="overflow-hidden rounded-xl border border-border bg-surface/40 shadow-sm">
              <div className="overflow-x-auto">
                <table className="w-full min-w-[1180px] whitespace-nowrap text-left text-xs">
                  <thead>
                    <tr className="border-b border-border/60 bg-surface/60 text-[10px] uppercase tracking-wide text-muted">
                      <th className="px-4 py-2 font-medium">标的</th>
                      <th className="px-2 py-2 font-medium text-right">数量(参考)</th>
                      <th className="px-2 py-2 font-medium text-right">成本价</th>
                      <th className="px-2 py-2 font-medium text-right">仓位占比</th>
                      <th className="px-2 py-2 font-medium text-right">现价</th>
                      <th className="px-2 py-2 font-medium text-right">盈亏金额</th>
                      <th className="px-2 py-2 font-medium text-right">盈亏%</th>
                      <th className="px-2 py-2 font-medium text-right">当日盈亏</th>
                      <th className="px-2 py-2 font-medium text-right">当日盈亏%</th>
                      <th className="px-2 py-2 font-medium text-right">止盈%</th>
                      <th className="px-2 py-2 font-medium text-right">止损%</th>
                      <th className="px-2 py-2 font-medium">买入日期</th>
                      <th className="px-2 py-2 font-medium text-right">剩余天数</th>
                      <th className="px-2 py-2 font-medium">到期提醒</th>
                      <th className="px-3 py-2" />
                    </tr>
                  </thead>
                  <tbody>
                    {sortedLots.map(lot => (
                      <tr key={lot.id} className="border-b border-border/40 last:border-0 hover:bg-elevated/40">
                        <td className="px-4 py-2.5">
                          <button
                            onClick={() => setPreviewSymbol(lot.symbol)}
                            title={`查看 ${lot.symbol} 日K`}
                            className="inline-flex items-center gap-1.5 min-w-0 hover:bg-elevated/50 rounded px-0.5 py-0.5 transition-colors cursor-pointer"
                          >
                            <span className="font-mono font-medium text-foreground">{lot.symbol}</span>
                            {(() => { const b = boardTag(lot.symbol); return b && <span className={`inline-flex items-center justify-center rounded px-1 text-[9px] font-bold leading-tight border ${b.color}`}>{b.label}</span> })()}
                            {symbolNames[lot.symbol] && <span className="text-secondary truncate max-w-28">{symbolNames[lot.symbol]}</span>}
                          </button>
                        </td>
                        <td className="px-2 py-2.5 text-right font-mono text-secondary">{lot.qty}</td>
                        <td className="px-2 py-2.5 text-right font-mono text-foreground">{fmtCost(lot.cost_price)}</td>
                        <td className="px-2 py-2.5 text-right">
                          <PositionPct close={lastPrices[lot.symbol]} qty={lot.qty} totalAssets={account.totalAssets} />
                        </td>
                        <td className="px-2 py-2.5 text-right font-mono text-secondary">{lastPrices[lot.symbol] != null ? fmtPrice(lastPrices[lot.symbol]) : '—'}</td>
                        <td className="px-2 py-2.5 text-right"><CostPnLAmount close={lastPrices[lot.symbol]} cost={lot.cost_price} qty={lot.qty} /></td>
                        <td className="px-2 py-2.5 text-right"><CostPnL close={lastPrices[lot.symbol]} cost={lot.cost_price} /></td>
                        <td className="px-2 py-2.5 text-right"><DayPnLAmount close={lastPrices[lot.symbol]} prevClose={priceInfo.prev[lot.symbol]} qty={lot.qty} isToday={isTodayBar(lot.symbol)} /></td>
                        <td className="px-2 py-2.5 text-right"><DayPnL close={lastPrices[lot.symbol]} prevClose={priceInfo.prev[lot.symbol]} isToday={isTodayBar(lot.symbol)} /></td>
                        <td className="px-2 py-2.5 text-right font-mono text-bull">{lot.target_pct > 0 ? `${lot.target_pct}%` : '—'}</td>
                        <td className="px-2 py-2.5 text-right font-mono text-bear">{lot.stop_pct > 0 ? `${lot.stop_pct}%` : '—'}</td>
                        <td className="px-2 py-2.5 text-muted">{lot.buy_date || '—'}</td>
                        <td className="px-2 py-2.5 text-right"><RemainingDays remind={lot.remind_date} /></td>
                        <td className="px-2 py-2.5">
                          {lot.remind_date ? (
                            <span className="inline-flex items-center gap-1 text-rose-400">
                              <CalendarClock className="h-3 w-3" />
                              {lot.remind_date}
                              {lot.lead_days > 0 && <span className="text-muted">· 提前{lot.lead_days}天</span>}
                            </span>
                          ) : <span className="text-muted/60">—</span>}
                        </td>
                        <td className="px-3 py-2.5">
                          <div className="flex items-center justify-end gap-0.5">
                            <button
                              onClick={() => setEditing(lot)}
                              title="编辑"
                              className="p-1.5 rounded-md text-secondary transition-all hover:bg-accent/10 hover:text-accent cursor-pointer"
                            >
                              <Pencil className="h-3.5 w-3.5" />
                            </button>
                            {confirmId === lot.id ? (
                              <button
                                onClick={() => handleClickDelete(lot.id)}
                                title="再次点击确认删除"
                                className="inline-flex items-center gap-1 rounded-md bg-danger/15 px-1.5 py-0.5 text-[9px] font-medium text-danger border border-danger/30 animate-pulse cursor-pointer"
                              >
                                <Trash2 className="h-2.5 w-2.5" />确认
                              </button>
                            ) : (
                              <button
                                onClick={() => handleClickDelete(lot.id)}
                                title="删除 (同步删除生成的监控规则)"
                                className="p-1.5 rounded-md text-secondary transition-all hover:bg-danger/10 hover:text-danger cursor-pointer"
                              >
                                <Trash2 className="h-3.5 w-3.5" />
                              </button>
                            )}
                          </div>
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </div>
          )}

          <div className="flex items-center justify-center gap-1 text-[11px] text-muted">
            生成的止盈止损 / 到期提醒规则已同步至监控中心
            <button onClick={() => navigate('/monitor')} className="inline-flex items-center gap-0.5 text-accent hover:text-accent/80 cursor-pointer">
              去查看 <ArrowUpRight className="h-3 w-3" />
            </button>
          </div>
        </div>
      </div>

      {editing && <LotDialog lot={editing} onClose={() => setEditing(null)} />}
      {showImport && <ImportLotsDialog onClose={() => setShowImport(false)} />}

      <StockPreviewDialog
        symbol={previewSymbol}
        name={previewSymbol ? symbolNames[previewSymbol] : undefined}
        navList={lotsNavItems}
        onNavigate={(sym) => setPreviewSymbol(sym)}
        onClose={() => setPreviewSymbol(null)}
      />
    </div>
  )
}

function LotDialog({ lot, onClose }: { lot: Lot; onClose: () => void }) {
  const qc = useQueryClient()
  const [draft, setDraft] = useState<Lot>(() => ({ ...lot }))
  const [symbolQuery, setSymbolQuery] = useState('')
  const [error, setError] = useState('')

  // 数字字段用本地字符串承载 (可先清空再输入), 提交时才解析成数值;
  // 否则受控 number + parseFloat 会在清空瞬间把值塞回 0, 导致「0 去不掉」。
  const [nums, setNums] = useState<Record<string, string>>(() => {
    const f = (v: number | undefined | null) => (v == null || v === 0 ? '' : String(v))
    return {
      qty: f(lot.qty), cost_price: costInputValue(lot.cost_price),
      target_pct: f(lot.target_pct), stop_pct: f(lot.stop_pct),
      lead_days: f(lot.lead_days),
    }
  })
  const numField = (key: string) => ({
    value: nums[key] ?? '',
    onChange: (e: React.ChangeEvent<HTMLInputElement>) => setNums(s => ({ ...s, [key]: e.target.value })),
  })

  const symbolSearch = useQuery({
    queryKey: QK.instrumentSearch(symbolQuery, 'stock,etf'),
    queryFn: () => api.instrumentSearch(symbolQuery, 20, 'stock,etf'),
    enabled: symbolQuery.trim().length > 0,
  })

  const save = useMutation({
    mutationFn: (vals: Partial<Lot>) => api.lotSave({ ...draft, ...vals, symbol: draft.symbol.trim() }),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: QK.lots })
      qc.invalidateQueries({ queryKey: QK.monitorRules })
      onClose()
    },
    onError: err => setError(String((err as any)?.message ?? err)),
  })

  const parseNum = (s: string | undefined) => {
    const n = parseFloat(s ?? '')
    return Number.isFinite(n) ? n : 0
  }

  const submit = () => {
    setError('')
    if (!draft.symbol.trim()) return setError('请选择标的')
    const vals: Partial<Lot> = {
      qty: parseNum(nums.qty),
      cost_price: parseNum(nums.cost_price),
      target_pct: parseNum(nums.target_pct),
      stop_pct: parseNum(nums.stop_pct),
      lead_days: Math.floor(parseNum(nums.lead_days)),
    }
    if (!((vals.cost_price ?? 0) > 0)) return setError('成本价必须为正数')
    if ((vals.qty ?? 0) < 0 || (vals.target_pct ?? 0) < 0 || (vals.stop_pct ?? 0) < 0 || (vals.lead_days ?? 0) < 0) {
      return setError('数量 / 百分比 / 提前天数不能为负数')
    }
    if (!((vals.target_pct ?? 0) > 0 || (vals.stop_pct ?? 0) > 0 || draft.remind_date)) {
      return setError('止盈% / 止损% / 到期日 至少设置一项')
    }
    save.mutate(vals)
  }

  return (
    <Modal onClose={onClose} ariaLabel={lot.id ? '编辑批次' : '新增批次'} panelClassName="w-[92vw] max-w-md bg-surface border border-border rounded-card shadow-xl">
      <div className="flex items-center justify-between border-b border-border/60 px-4 py-3">
        <span className="text-sm font-medium text-foreground">{lot.id ? '编辑批次' : '新增批次'}</span>
        <span className="text-[10px] text-muted">保存后自动同步监控规则</span>
      </div>
      <div className="space-y-3 px-4 py-4">
        {/* 标的 */}
        <div className="space-y-1.5">
          <span className="text-[11px] text-muted">标的</span>
          {draft.symbol ? (
            <div className="flex items-center gap-2">
              <span className="inline-flex items-center gap-1 rounded bg-elevated px-2 py-1 font-mono text-[11px] text-secondary">
                {draft.symbol}
                <button onClick={() => setDraft(d => ({ ...d, symbol: '' }))} className="text-muted hover:text-danger cursor-pointer"><span className="text-[10px]">✕</span></button>
              </span>
              <span className="text-[10px] text-muted">点 ✕ 可重选</span>
            </div>
          ) : (
            <div className="relative">
              <input
                value={symbolQuery}
                onChange={e => setSymbolQuery(e.target.value)}
                placeholder="搜索代码或名称..."
                autoFocus
                className="h-9 w-full rounded-btn border border-border bg-base pl-8 pr-3 text-xs text-foreground focus:outline-none focus:border-accent/50"
              />
              <Search className="absolute left-2.5 top-2.5 h-3.5 w-3.5 text-muted" />
              {symbolSearch.data && symbolSearch.data.results.length > 0 && (
                <div className="absolute z-10 mt-1 max-h-48 w-full overflow-auto rounded border border-border bg-surface shadow-lg">
                  {symbolSearch.data.results.map(r => (
                    <button
                      key={r.symbol}
                      onClick={() => { setDraft(d => ({ ...d, symbol: r.symbol })); setSymbolQuery('') }}
                      className="block w-full px-2.5 py-1.5 text-left text-[11px] hover:bg-elevated cursor-pointer"
                    >
                      <span className="font-mono text-foreground/80">{r.symbol}</span>
                      <span className="ml-1.5 text-muted">{r.name}</span>
                    </button>
                  ))}
                </div>
              )}
            </div>
          )}
        </div>

        <div className="grid grid-cols-2 gap-3">
          <label className="space-y-1.5">
            <span className="text-[11px] text-muted">数量 (参考)</span>
            <input type="number" min={0} placeholder="0" {...numField('qty')} className="h-9 w-full rounded-btn border border-border bg-base px-3 text-xs text-foreground" />
          </label>
          <label className="space-y-1.5">
            <span className="text-[11px] text-muted">成本价</span>
            <input type="number" min={0} step="any" placeholder="0" {...numField('cost_price')} className="h-9 w-full rounded-btn border border-border bg-base px-3 text-xs text-foreground" />
          </label>
          <label className="space-y-1.5">
            <span className="text-[11px] text-muted">止盈%</span>
            <input type="number" min={0} step="any" placeholder="0" {...numField('target_pct')} className="h-9 w-full rounded-btn border border-border bg-base px-3 text-xs text-foreground" />
          </label>
          <label className="space-y-1.5">
            <span className="text-[11px] text-muted">止损%</span>
            <input type="number" min={0} step="any" placeholder="0" {...numField('stop_pct')} className="h-9 w-full rounded-btn border border-border bg-base px-3 text-xs text-foreground" />
          </label>
        </div>

        <div className="grid grid-cols-2 gap-3">
          <div className="space-y-1.5">
            <span className="text-[11px] text-muted">买入日期 (可选)</span>
            <DateShortcuts value={draft.buy_date ?? ''} onChange={v => setDraft(d => ({ ...d, buy_date: v || null }))} options={[{ label: '今天', days: 0 }]} />
            <DatePicker value={draft.buy_date ?? ''} onChange={v => setDraft(d => ({ ...d, buy_date: v || null }))} placeholder="不记录" />
          </div>
          <div className="space-y-1.5">
            <span className="text-[11px] text-muted">到期日 (可选)</span>
            <DateShortcuts value={draft.remind_date ?? ''} onChange={v => setDraft(d => ({ ...d, remind_date: v || null }))} options={[{ label: '5天', days: 5 }, { label: '10天', days: 10 }, { label: '15天', days: 15 }]} base={draft.buy_date || undefined} />
            <DatePicker value={draft.remind_date ?? ''} onChange={v => setDraft(d => ({ ...d, remind_date: v || null }))} placeholder="不提醒" />
          </div>
        </div>

        {draft.remind_date && (
          <label className="space-y-1.5">
            <span className="text-[11px] text-muted">提前提醒天数</span>
            <input type="number" min={0} placeholder="1" {...numField('lead_days')} className="h-9 w-full rounded-btn border border-border bg-base px-3 text-xs text-foreground" />
            <span className="block text-[10px] text-muted">提醒仅在交易时段评估; 到期日若逢周末或长假, 请把提前天数调大些 (建议 ≥ 2, 长假更大)</span>
          </label>
        )}

        {error && <div className="rounded border border-danger/30 bg-danger/10 px-3 py-2 text-[11px] text-danger">{error}</div>}
      </div>
      <div className="flex items-center justify-end gap-2 border-t border-border/60 px-4 py-3">
        <button onClick={onClose} className="h-9 rounded-btn border border-border px-3 text-xs text-secondary hover:bg-elevated cursor-pointer">取消</button>
        <button
          onClick={submit}
          disabled={save.isPending}
          className={cn('h-9 rounded-btn px-4 text-xs font-medium bg-accent/90 text-white hover:bg-accent cursor-pointer disabled:opacity-50')}
        >
          {save.isPending ? '保存中...' : '保存'}
        </button>
      </div>
    </Modal>
  )
}

// ── 导入持仓 (券商表格文本) ──────────────────────────────
const IMPORT_ACTION_META: Record<LotImportItem['action'], { label: string; cls: string }> = {
  create: { label: '新增', cls: 'border-bull/30 bg-bull/15 text-bull' },
  update: { label: '更新', cls: 'border-accent/30 bg-accent/15 text-accent' },
  unchanged: { label: '无变化', cls: 'border-border bg-elevated text-muted' },
  delete: { label: '将删除', cls: 'border-danger/30 bg-danger/15 text-danger' },
  conflict: { label: '冲突', cls: 'border-warning/30 bg-warning/15 text-warning' },
  keep: { label: '保留', cls: 'border-border bg-elevated text-muted' },
}

function ImportLotsDialog({ onClose }: { onClose: () => void }) {
  const qc = useQueryClient()
  const [text, setText] = useState('')
  const [mode, setMode] = useState<'sync' | 'merge'>('sync')
  const [plan, setPlan] = useState<LotImportResult | null>(null)
  const [error, setError] = useState('')
  const [hint, setHint] = useState('')

  // 粘贴后自动预演差异 (dry_run, 只读), 停止输入 500ms 才发请求
  useEffect(() => {
    const t = text.trim()
    if (!t) {
      setPlan(null)
      setError('')
      return
    }
    const timer = setTimeout(() => {
      api
        .lotImport({ text: t, mode, dry_run: true })
        .then(r => {
          setPlan(r)
          setError('')
        })
        .catch(e => {
          setPlan(null)
          setError(String((e as any)?.message ?? e))
        })
    }, 500)
    return () => clearTimeout(timer)
  }, [text, mode])

  const readClipboard = async () => {
    try {
      const t = await navigator.clipboard.readText()
      if (!t.trim()) {
        setHint('剪贴板是空的, 先到券商软件里复制持仓表')
        return
      }
      setText(t)
      setHint('已从剪贴板读取')
    } catch {
      setHint('浏览器不允许读取剪贴板, 请在下方输入框按 Ctrl+V 粘贴')
    }
  }

  const run = useMutation({
    mutationFn: () => api.lotImport({ text: text.trim(), mode }),
    onSuccess: r => {
      if (r.errors?.length) {
        setError(`${r.errors.length} 条失败: ${r.errors.map(e => `${e.symbol} ${e.error}`).join('; ')}`)
        return
      }
      qc.invalidateQueries({ queryKey: QK.lots })
      qc.invalidateQueries({ queryKey: QK.monitorRules })
      onClose()
    },
    onError: e => setError(String((e as any)?.message ?? e)),
  })

  const s = plan?.summary ?? {}
  const parsedCount = plan?.parsed ?? 0
  // 解析不出任何持仓时禁止执行: sync 模式会把现有批次全部当成"多余"删掉
  const actionable = parsedCount > 0 ? (s.create ?? 0) + (s.update ?? 0) + (s.delete ?? 0) : 0

  return (
    <Modal onClose={onClose} ariaLabel="导入持仓" panelClassName="w-[94vw] max-w-3xl bg-surface border border-border rounded-card shadow-xl">
      <div className="flex items-center justify-between border-b border-border/60 px-4 py-3">
        <span className="text-sm font-medium text-foreground">导入持仓</span>
        <span className="text-[10px] text-muted">粘贴券商持仓表, 自动对齐批次</span>
      </div>

      <div className="space-y-3 px-4 py-4">
        <div className="rounded-lg border border-border/60 bg-elevated/30 px-3 py-2 text-[11px] leading-relaxed text-muted">
          在券商软件里选中整个持仓表（含表头）复制，粘贴到下面。支持 Tab / 逗号 / 空格分隔，
          数量取「股票余额 + 在途数量」，成本价按「成本金额 ÷ 数量」还原到分。
        </div>

        <textarea
          value={text}
          onChange={e => setText(e.target.value)}
          spellCheck={false}
          placeholder={'证券名称\t证券代码\t可用余额\t成本价\t成本金额\t…\n海光信息\t="688041"\t200\t198.039\t39607.740\t…'}
          className="h-32 w-full resize-y rounded-btn border border-border bg-elevated/40 p-2 font-mono text-[11px] leading-relaxed text-foreground outline-none focus:border-accent/50"
        />

        <div className="flex flex-wrap items-center gap-2">
          <button
            onClick={readClipboard}
            className="inline-flex h-8 items-center gap-1.5 rounded-btn border border-border px-2.5 text-[11px] text-secondary transition-colors hover:bg-elevated hover:text-foreground cursor-pointer"
          >
            <ClipboardPaste className="h-3.5 w-3.5" />读剪贴板
          </button>
          <button
            onClick={() => { setText(''); setHint('') }}
            className="inline-flex h-8 items-center rounded-btn border border-border px-2.5 text-[11px] text-muted transition-colors hover:bg-elevated hover:text-foreground cursor-pointer"
          >
            清空
          </button>

          <div className="ml-1 flex items-center gap-1 rounded-btn border border-border p-0.5">
            {([
              ['sync', '完全同步'],
              ['merge', '仅新增更新'],
            ] as const).map(([val, label]) => (
              <button
                key={val}
                onClick={() => setMode(val)}
                className={cn(
                  'rounded px-2 py-1 text-[11px] transition-colors cursor-pointer',
                  mode === val ? 'bg-accent/15 font-medium text-accent' : 'text-muted hover:text-foreground',
                )}
              >
                {label}
              </button>
            ))}
          </div>
          <span className="text-[10px] text-muted/70">
            {mode === 'sync' ? '系统有但表格里没有的批次会被删除' : '不删除任何现有批次'}
          </span>

          {hint && <span className="ml-auto text-[10px] text-accent">{hint}</span>}
        </div>

        {error && (
          <div className="flex items-start gap-1.5 rounded-lg border border-danger/30 bg-danger/10 px-3 py-2 text-[11px] text-danger">
            <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0" />
            <span>{error}</span>
          </div>
        )}

        {plan && (
          <div className="space-y-2">
            <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-[11px]">
              <span className="text-muted">
                识别 <span className="font-mono text-foreground">{plan.parsed ?? plan.items.length}</span> 只
              </span>
              {(['create', 'update', 'delete', 'unchanged'] as const).map(k =>
                s[k] ? (
                  <span key={k} className={cn('rounded border px-1.5 py-0.5', IMPORT_ACTION_META[k].cls)}>
                    {IMPORT_ACTION_META[k].label} {s[k]}
                  </span>
                ) : null,
              )}
              {(s.conflict ?? 0) > 0 && (
                <span className="rounded border border-warning/30 bg-warning/15 px-1.5 py-0.5 text-warning">
                  冲突 {s.conflict}
                </span>
              )}
            </div>

            {plan.note && <div className="text-[11px] text-warning">{plan.note}</div>}

            {plan.items.length > 0 && (
              <div className="max-h-60 overflow-y-auto rounded-lg border border-border">
                <table className="w-full whitespace-nowrap text-left text-[11px]">
                  <thead className="sticky top-0 bg-surface/95 backdrop-blur">
                    <tr className="border-b border-border/60 text-[10px] text-muted">
                      <th className="px-2.5 py-1.5 font-medium">动作</th>
                      <th className="px-2 py-1.5 font-medium">代码</th>
                      <th className="px-2 py-1.5 font-medium">名称</th>
                      <th className="px-2 py-1.5 text-right font-medium">数量</th>
                      <th className="px-2.5 py-1.5 text-right font-medium">成本价</th>
                    </tr>
                  </thead>
                  <tbody>
                    {plan.items.map((it, i) => {
                      const meta = IMPORT_ACTION_META[it.action]
                      const qtyChanged = it.prev_qty != null && Math.abs(it.prev_qty - it.qty) > 1e-6
                      const costChanged = it.prev_cost != null && Math.abs(it.prev_cost - it.cost_price) > 1e-5
                      return (
                        <tr key={`${it.symbol}-${i}`} className="border-b border-border/40 last:border-0">
                          <td className="px-2.5 py-1.5">
                            <span className={cn('inline-flex rounded border px-1.5 py-0.5 text-[10px]', meta.cls)}>
                              {meta.label}
                            </span>
                          </td>
                          <td className="px-2 py-1.5 font-mono text-foreground">{it.symbol}</td>
                          <td className="px-2 py-1.5 text-secondary">{it.name || '—'}</td>
                          <td className="px-2 py-1.5 text-right font-mono">
                            {it.prev_qty != null && it.action !== 'create' && it.action !== 'keep' ? (
                              <span className={qtyChanged ? 'text-foreground' : 'text-muted'}>
                                {qtyChanged && <span className="text-muted/60">{it.prev_qty?.toLocaleString('zh-CN')} → </span>}
                                {it.action === 'delete' ? <span className="text-danger line-through">{it.prev_qty?.toLocaleString('zh-CN')}</span> : it.qty.toLocaleString('zh-CN')}
                              </span>
                            ) : (
                              <span className="text-foreground">{it.qty.toLocaleString('zh-CN')}</span>
                            )}
                          </td>
                          <td className="px-2.5 py-1.5 text-right font-mono">
                            {it.action === 'delete' ? (
                              <span className="text-muted line-through">{fmtCost(it.prev_cost)}</span>
                            ) : costChanged && it.action === 'update' ? (
                              <span>
                                <span className="text-muted/60">{fmtCost(it.prev_cost)} → </span>
                                <span className="text-foreground">{fmtCost(it.cost_price)}</span>
                              </span>
                            ) : (
                              <span className="text-foreground">{fmtCost(it.cost_price)}</span>
                            )}
                          </td>
                        </tr>
                      )
                    })}
                  </tbody>
                </table>
              </div>
            )}

            {plan.skipped.length > 0 && (
              <div className="rounded-lg border border-border/60 bg-elevated/30 px-2.5 py-1.5 text-[10px] text-muted">
                跳过 {plan.skipped.length} 行：
                {plan.skipped.slice(0, 3).map((sk, i) => (
                  <span key={i}> {sk.symbol || sk.raw}（{sk.reason}）</span>
                ))}
                {plan.skipped.length > 3 && <span> 等</span>}
              </div>
            )}

            {(s.create ?? 0) > 0 && (
              <div className="text-[10px] text-muted/80">新增批次默认止损 5%，导入后可在批次里单独调整。</div>
            )}
          </div>
        )}
      </div>

      <div className="flex items-center justify-end gap-2 border-t border-border/60 px-4 py-3">
        <button
          onClick={onClose}
          className="h-9 rounded-btn border border-border px-3.5 text-xs text-secondary transition-colors hover:bg-elevated cursor-pointer"
        >
          取消
        </button>
        <button
          onClick={() => run.mutate()}
          disabled={!plan || actionable === 0 || run.isPending}
          className="h-9 rounded-btn bg-accent/90 px-4 text-xs font-medium text-white transition-colors hover:bg-accent cursor-pointer disabled:opacity-40 disabled:cursor-not-allowed"
        >
          {run.isPending ? '导入中…' : actionable > 0 ? `执行导入 (${actionable})` : '无可导入变更'}
        </button>
      </div>
    </Modal>
  )
}
