// @vitest-environment jsdom
import { act, StrictMode } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { MemoryRouter } from 'react-router-dom'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { afterEach, expect, it, vi } from 'vitest'
import { TradingPlanPage } from './Page'
import { ExtensionBoundary } from '@/extensions/ExtensionBoundary'

const api = vi.hoisted(() => ({
  tradingPlanCalendar: vi.fn(), tradingPlan: vi.fn(), tradingPlanDates: vi.fn(), tradingPlanScores: vi.fn(),
  saveTradingPlan: vi.fn(), tradingPlanQuotes: vi.fn(), tradingPlanPrices: vi.fn(), syncTradingPlan: vi.fn(),
}))
vi.mock('@/lib/api', () => ({ api }))
vi.mock('@/components/Toast', () => ({ toast: vi.fn() }))
vi.mock('@/components/financials/StockFinancialSearch', () => ({ StockFinancialSearch: () => null }))

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true })
Object.defineProperty(window, 'matchMedia', { configurable: true, value: () => ({
  matches: false, media: '', onchange: null, addListener: vi.fn(), removeListener: vi.fn(),
  addEventListener: vi.fn(), removeEventListener: vi.fn(), dispatchEvent: vi.fn(),
}) })

let container: HTMLDivElement | undefined
let root: Root | undefined
let client: QueryClient | undefined
afterEach(async () => {
  if (root) await act(async () => root!.unmount())
  client?.clear()
  container?.remove()
})

it('opens saved rich text and keeps body clicks from activating the heading menu', async () => {
  const day = '2026-11-19'
  const plan = {
    date: day, schema_version: 1, revision: null, updated_at: null, overall_score: null,
    market_above_ma5: null, matches_mode: null, holdings: [], highest_board_count: null,
    market_sentiment: null, limit_up_count: null, limit_down_count: null, core_theme: '', secondary_theme: '',
    holding_execution: '', target_stocks: '', holding_execution_followed: null, target_stocks_followed: null,
    execution_review: { answer: null, reason: '', stop_loss: '', score: null },
    ma5_review: { answer: null, reason: '', stop_loss: '', score: null },
    ma20_review: { answer: null, reason: '', stop_loss: '', score: null },
    self_assessment: '<span style="font-size: 32px;">字号样式</span><span style="font-size: 24px;"><span><span>嵌套格式</span></span></span>',
  }
  api.tradingPlanCalendar.mockResolvedValue({ year: 2026, today: day, today_is_trading: true, dates: [day], previous: day, latest: day })
  api.tradingPlan.mockResolvedValue(plan)
  api.tradingPlanDates.mockResolvedValue({ dates: [] })
  api.tradingPlanScores.mockResolvedValue({ year: 2026, rows: [] })
  api.tradingPlanQuotes.mockResolvedValue({ rows: [] })
  api.tradingPlanPrices.mockResolvedValue({ date: day, rows: [] })
  api.saveTradingPlan.mockResolvedValue(plan)
  api.syncTradingPlan.mockResolvedValue({ date: day, rows: [] })
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  container = document.createElement('div')
  document.body.appendChild(container)
  root = createRoot(container)
  await act(async () => root!.render(<StrictMode><QueryClientProvider client={client!}>
    <MemoryRouter initialEntries={[`/trading-plan?date=${day}`]}>
      <ExtensionBoundary extensionId="official.trading-plan"><TradingPlanPage /></ExtensionBoundary>
    </MemoryRouter>
  </QueryClientProvider></StrictMode>))
  await act(async () => { await new Promise(resolve => setTimeout(resolve, 200)) })
  expect(container.textContent).not.toContain('official.trading-plan 暂时不可用')
  expect(container.querySelector('.w-e-toolbar')).not.toBeNull()
  expect(container.querySelector('.w-e-text-container[aria-label="自评与总结"]')).not.toBeNull()
  const editor = container.querySelector<HTMLElement>('[data-slate-editor]')!
  expect(editor.textContent).toContain('字号样式')
  expect(editor.textContent).toContain('嵌套格式')

  const headingButton = container.querySelector<HTMLButtonElement>('.w-e-toolbar button')!
  const headingClick = vi.fn()
  headingButton.addEventListener('click', headingClick)
  for (const target of [editor, editor.querySelector<HTMLElement>('[data-slate-string]')!, editor.closest<HTMLElement>('.w-e-text-container')!]) {
    await act(async () => target.click())
    expect(headingClick).not.toHaveBeenCalled()
  }

  await act(async () => headingButton.click())
  expect(headingClick).toHaveBeenCalledTimes(1)
})
