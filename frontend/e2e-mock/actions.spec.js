// Every button that changes something: exactly what it sends (requests.json), and that nothing goes out
// before a confirmation where one is asked for.
import { expect, test } from '@playwright/test'
import { CREDIT, ORDER, card, checkDesk, expectSent, fail, health, ok, openDesk, quote, toast } from './backend.js'

const dialog = (page) => page.getByRole('dialog')
const confirm = (page, name) => dialog(page).getByRole('button', { name, exact: true }).click()
const PLACED = { orderId: 900, status: 'Submitted' }

test.afterEach(checkDesk)

async function ticket(page, { side = 'Buy', type, qty, ...fields }) {
  const t = card(page, 'Order ticket')
  await t.getByRole('tab', { name: side, exact: true }).click()
  await t.getByRole('tab', { name: type, exact: true }).click()
  await t.getByRole('spinbutton', { name: 'Quantity' }).fill(String(qty))
  for (const [label, value] of Object.entries(fields)) await t.getByRole('spinbutton', { name: label }).fill(String(value))
  return t
}
const submit = (t) => t.locator('button[type=submit]').click()

// ---- order ticket

test('market order', async ({ page }) => {
  const b = await openDesk(page, { 'POST /orders/market': ok(PLACED) })
  await submit(await ticket(page, { type: 'Market', qty: 3 }))
  await expectSent(b, 'market buy')
  await toast(page, 'BUY 3 AAPL market sent (#900)')
})

for (const [name, session, side, limit] of [
  ['limit in regular hours', 'RTH', 'Buy', 199.5],
  ['limit in extended hours', 'EXT', 'Sell', 201.25],
  // IBKR rejects orders to its old OVERNIGHT venue since 2026-12-06: SMART with outside_rth trades the night
  ['limit overnight', 'OVERNIGHT', 'Buy', 199.5],
]) {
  test(name, async ({ page }) => {
    const b = await openDesk(page, { 'GET /health': health({ session }), 'POST /orders/limit': ok(PLACED) })
    await expect(page.getByRole('banner')).toContainText({ RTH: 'Regular hours', EXT: 'Extended hours', OVERNIGHT: 'Overnight' }[session])
    await submit(await ticket(page, { side, type: 'Limit', qty: 5, Limit: limit }))
    await expectSent(b, name)
  })
}

test('trailing stop', async ({ page }) => {
  const b = await openDesk(page, { 'POST /orders/trailing-stop': ok(PLACED) })
  await submit(await ticket(page, { side: 'Sell', type: 'Trail', qty: 10, 'Trail %': 2.5 }))
  await expectSent(b, 'trailing stop')
})

test('bracket, sized by risk, with a target', async ({ page }) => {
  const b = await openDesk(page, { 'POST /orders/bracket': ok({ parent: { orderId: 901 } }) })
  const t = await ticket(page, { type: 'Bracket', qty: 1, 'Entry limit': 200, Stop: 198, Target: 206 })
  await t.getByRole('spinbutton', { name: 'Size by risk $' }).fill('25') // $25 at $2 a share: 12 shares
  await t.getByRole('button', { name: 'Size', exact: true }).click()
  await submit(t)
  await expectSent(b, 'bracket with a target')
  await toast(page, '#901')
})

test('the button that sends it shows even with all of a bracket\'s fields and a warning', async ({ page }) => {
  await openDesk(page, { 'GET /market/quote/AAPL': quote('AAPL', { spread_pct: 0.006 }) })
  const t = await ticket(page, { type: 'Bracket', qty: 4 })
  await expect(t).toContainText('wider than')
  await expect(t.locator('button[type=submit]')).toBeInViewport({ ratio: 1 })
  await expect(t.getByRole('checkbox', { name: 'Allow outside regular hours' })).toBeInViewport({ ratio: 1 })
})

test('short bracket without a target', async ({ page }) => {
  const b = await openDesk(page, { 'POST /orders/bracket': ok({ parent: { orderId: 901 } }) })
  await submit(await ticket(page, { side: 'Sell', type: 'Bracket', qty: 4, 'Entry limit': 200, Stop: 203 }))
  await expectSent(b, 'bracket without a target')
})

// Until 2026-12-24 each click on one of these tabs sent the order as it stood.
test('choosing a side or an order type sends nothing', async ({ page }) => {
  const b = await openDesk(page, { 'POST /orders/market': ok(PLACED), 'POST /orders/trailing-stop': ok(PLACED) })
  const t = await ticket(page, { type: 'Market', qty: 3 })
  for (const name of ['Sell', 'Trail', 'Buy', 'Limit', 'Market']) await t.getByRole('tab', { name, exact: true }).click()
  await submit(t)
  await expectSent(b, 'market buy')
})

test('the Protect button fills in a GTC stop for the whole position', async ({ page }) => {
  const b = await openDesk(page, { 'POST /orders/stop': ok(PLACED) })
  const t = card(page, 'Order ticket')
  await t.getByRole('button', { name: 'Protect' }).click()
  await submit(t)
  await expectSent(b, 'stop from the ticket')
})

for (const side of ['Buy', 'Sell']) {
  test(`quick ${side.toLowerCase()} goes out at once on paper`, async ({ page }) => {
    const b = await openDesk(page, { 'POST /orders/quick': ok({ orders: [{ type: 'ENTRY' }] }) })
    await card(page, 'Order ticket').getByRole('button', { name: side, exact: true }).click()
    await expectSent(b, `quick ${side.toLowerCase()}`)
    await toast(page, `Quick ${side.toUpperCase()} AAPL: ENTRY`)
  })
}

test('a live account asks before the ticket and quick orders', async ({ page }) => {
  const b = await openDesk(page, {
    'GET /health': health({ mode: 'live_trading' }),
    'POST /orders/market': ok(PLACED),
    'POST /orders/quick': ok({ status: 'sent' }),
  })
  await expect(page.getByRole('banner')).toContainText('LIVE')
  const t = await ticket(page, { type: 'Market', qty: 3 })
  await submit(t)
  await expect(dialog(page)).toContainText('Send BUY 3 AAPL?')
  await confirm(page, 'Cancel')
  await expect(dialog(page)).toHaveCount(0)
  await t.getByRole('button', { name: 'Buy', exact: true }).click()
  await expect(dialog(page)).toContainText('Quick BUY AAPL?')
  await confirm(page, 'Cancel')
  await expect(dialog(page)).toHaveCount(0)
  expect(b.sent, 'cancelled dialogs send nothing').toEqual([])
  await submit(t)
  await confirm(page, 'Send BUY')
  await expect(dialog(page)).toHaveCount(0)
  await t.getByRole('button', { name: 'Buy', exact: true }).click()
  await confirm(page, 'Send BUY')
  await expectSent(b, 'market buy', 'quick buy')
})

// ---- orders, positions, kill switches

test('one order cancels from its row and leaves the list', async ({ page }) => {
  const b = await openDesk(page)
  b.on('POST /orders/cancel/41', () => {
    b.on('GET /orders/open', ok([]))
    return ok({ orderId: 41, cancelled: true })
  })
  const button = page.getByRole('button', { name: `Cancel order ${ORDER.orderId}` })
  await button.click()
  await expectSent(b, 'cancel one order')
  await expect(button).toHaveCount(0)
})

test('a position closes after a confirmation', async ({ page }) => {
  const b = await openDesk(page)
  b.on('POST /positions/close/AAPL', () => {
    b.on('GET /positions/', ok([]))
    return ok({ symbol: 'AAPL', status: 'Submitted' })
  })
  const positions = card(page, 'Positions')
  const close = () => positions.getByRole('row', { name: /^AAPL/ }).getByRole('button', { name: 'Close' }).click()
  await close()
  await dialog(page).getByRole('button', { name: 'Cancel' }).click()
  await expect(dialog(page)).toHaveCount(0)
  expect(b.sent).toEqual([])
  await close()
  await expect(dialog(page)).toContainText('closes 250 shares')
  await confirm(page, 'Close position')
  await expectSent(b, 'close a position')
  await expect(positions).toContainText('No open positions')
})

for (const [button, title, label, key, name, done] of [
  ['Cancel all orders', 'Cancel every open order?', 'Cancel all orders', 'POST /orders/cancel-all', 'cancel all orders', 'Cancel-all sent'],
  ['Flatten all', 'Flatten every position?', 'Flatten all', 'POST /positions/close-all', 'flatten all', 'Flatten-all sent'],
]) {
  test(`${name}: only after its confirmation`, async ({ page }) => {
    const b = await openDesk(page, { [key]: ok([]) })
    const open = () => page.getByRole('banner').getByRole('button', { name: button }).first().click()
    await open()
    await expect(dialog(page)).toContainText(title)
    await confirm(page, 'Cancel')
    await expect(dialog(page)).toHaveCount(0)
    expect(b.sent).toEqual([])
    await open()
    await confirm(page, label)
    await expectSent(b, name)
    await toast(page, done)
  })
}

// ---- Protect card

test('protect: the stop, two ATR away', async ({ page }) => {
  const b = await openDesk(page, { 'POST /orders/stop': ok(PLACED) })
  await card(page, 'Protect').getByRole('button', { name: 'Place stop' }).click()
  expect(b.sent).toEqual([])
  await confirm(page, 'Place order')
  await expectSent(b, 'protect with a stop')
})

test('protect: the market hedge in regular hours', async ({ page }) => {
  const b = await openDesk(page, { 'POST /orders/market': ok(PLACED) })
  await card(page, 'Protect').getByRole('button', { name: 'Place hedge' }).click()
  await confirm(page, 'Place order')
  await expectSent(b, 'protect with a market hedge')
})

test('protect: a put, priced then bought', async ({ page }) => {
  const b = await openDesk(page, { 'POST /options/order': ok(PLACED) })
  const protect = card(page, 'Protect')
  await protect.getByRole('button', { name: 'Price put' }).click()
  await protect.getByRole('button', { name: 'Buy put' }).click()
  await confirm(page, 'Place order')
  await expect.poll(() => b.actions.length).toBe(1)
  b.sent = b.actions
  await expectSent(b, 'protect with a put')
})

// ---- options

test('an option strategy: previewed, confirmed, sent as previewed', async ({ page }) => {
  const b = await openDesk(page, { 'POST /options/order': ok(PLACED) })
  const panel = card(page, 'Options · AAPL')
  await panel.getByRole('button', { name: 'Build & price' }).click()
  await expect(panel.getByRole('heading', { name: 'Bull call spread × 1' })).toBeVisible()
  await expectSent(b, 'preview a strategy')
  await panel.getByRole('button', { name: 'Place order' }).click()
  await expect(dialog(page)).toContainText('paper')
  expect(b.actions).toEqual([])
  await confirm(page, 'Send order')
  await expectSent(b, 'preview a strategy', 'place a debit spread')
})

test('a credit strategy sized by risk sends a negative limit', async ({ page }) => {
  const b = await openDesk(page, { 'POST /options/order': ok(PLACED) })
  const panel = card(page, 'Options · AAPL')
  await panel.getByRole('combobox', { name: 'Strategy' }).selectOption(CREDIT.strategy)
  await panel.getByText('size by risk').click()
  await panel.getByRole('spinbutton', { name: 'Days to expiry' }).fill('30')
  await panel.getByRole('button', { name: 'Build & price' }).click()
  await expect(panel).toContainText('Collect')
  await panel.getByRole('combobox', { name: 'TIF' }).selectOption('GTC')
  await panel.getByRole('button', { name: 'Place order' }).click()
  await confirm(page, 'Send order')
  await expectSent(b, 'preview a strategy sized by risk', 'place a credit spread')
})

test('legs picked from the chain are priced together', async ({ page }) => {
  const b = await openDesk(page)
  const panel = card(page, 'Options · AAPL')
  await panel.getByRole('tab', { name: 'Chain' }).click()
  await panel.getByRole('button', { name: '5.25' }).click() // the 200 call's ask: buy
  await panel.getByRole('button', { name: '1.95' }).click() // the 210 call's bid: sell
  await panel.getByRole('spinbutton', { name: 'Contracts' }).fill('2')
  await panel.getByRole('button', { name: 'Price legs' }).click()
  await expect(panel.getByRole('heading', { name: 'Custom position × 2' })).toBeVisible()
  await expectSent(b, 'preview picked legs')
  expect(b.reads.some((p) => p.startsWith('/options/quotes/AAPL?expiry=20300118'))).toBe(true)
})

test('an option position closes by its contract id', async ({ page }) => {
  const b = await openDesk(page, { 'POST /options/positions/close/7001': ok({ orderId: 902, limitPrice: 5.4 }) })
  const panel = card(page, 'Options · AAPL')
  await panel.getByRole('tab', { name: /^Positions/ }).click()
  await panel.getByRole('button', { name: 'Close' }).click()
  await confirm(page, 'Close position')
  await expectSent(b, 'close an option position')
  await toast(page, 'Closing at 5.40 (#902)')
})

// ---- algos

const algoCard = (page, title) => card(page, 'Algos').locator('div.rounded-xl').filter({ has: page.getByRole('heading', { name: title }) })

test('an algo starts with the sessions picked', async ({ page }) => {
  const b = await openDesk(page, { 'POST /algos/top_trade_rate/start': ok({ status: 'started', pid: 5, sessions: ['RTH', 'EXT'] }) })
  await algoCard(page, 'Top Trade Rate').getByRole('button', { name: 'Start' }).click()
  await expect(dialog(page)).toContainText('Positions are flattened before it would be outside its sessions.')
  await expect(dialog(page)).not.toContainText('It costs money')
  const boxes = dialog(page).getByRole('checkbox')
  await boxes.nth(0).uncheck()
  await expect(dialog(page).getByRole('button', { name: 'Start' })).toBeDisabled() // no session left
  await boxes.nth(0).check()
  await boxes.nth(1).check()
  await confirm(page, 'Start')
  await expectSent(b, 'start an algo')
  await toast(page, 'Top Trade Rate started (pid 5) for RTH + EXT')
})

test('a retired algo warns before it starts', async ({ page }) => {
  const b = await openDesk(page)
  await algoCard(page, 'Old Idea').getByRole('button', { name: 'Start' }).click()
  await expect(dialog(page)).toContainText('Retired: No edge in any period')
  await expect(dialog(page)).toContainText('It holds positions overnight, some for days. It costs money to run: up to $3 a day.')
  await confirm(page, 'Cancel')
  expect(b.sent).toEqual([])
})

test('a recorder starts without a session list', async ({ page }) => {
  const b = await openDesk(page, { 'POST /algos/book_recorder/start': ok({ status: 'started', pid: 6 }) })
  await page.getByRole('region', { name: 'Data recorders' }).getByRole('button', { name: 'Start' }).click()
  await expect(dialog(page)).toContainText('no orders')
  await confirm(page, 'Start')
  await expectSent(b, 'start a recorder')
})

test('an algo stops, or stops and flattens', async ({ page }) => {
  const b = await openDesk(page, { 'POST /algos/gap_continuation/stop': (r) => ok({ status: r.path.includes('flatten') ? 'flattening' : 'stopped', pid: 77 }) })
  const gap = algoCard(page, 'Gap Continuation')
  await gap.getByRole('button', { name: 'Stop', exact: true }).click()
  await expect(dialog(page)).toContainText('stay open with their broker stops')
  await confirm(page, 'Stop')
  await expectSent(b, 'stop an algo')
  await gap.getByRole('button', { name: 'Stop & flatten' }).click()
  await confirm(page, 'Stop & flatten')
  await expectSent(b, 'stop an algo', 'stop and flatten an algo')
  await expect(gap).toContainText('Flattening…')
  await expect(gap.getByRole('button', { name: 'Stop & flatten' })).toBeDisabled() // not twice
})

// ---- backtests

test('a backtest and a sweep start from the form', async ({ page }) => {
  const b = await openDesk(page, { 'POST /backtests/run': ok({ id: 'bt_running' }) })
  const newRun = card(page, 'Backtests').getByRole('button', { name: 'New backtest' })
  await newRun.click()
  await dialog(page).getByLabel('From').fill('2026-12-01')
  await dialog(page).getByLabel('Overrides').fill('STOP_VOL_MULT=2.0')
  await confirm(page, 'Run backtest')
  await expectSent(b, 'run a backtest')
  await expect(dialog(page)).toHaveCount(0)
  await newRun.click()
  await dialog(page).getByRole('tab', { name: 'Sweep' }).click()
  await expect(dialog(page).getByRole('button', { name: 'Run sweep' })).toBeDisabled() // no grid yet
  await dialog(page).getByLabel('Grid').fill('STOP_VOL_MULT=1.0,2.0')
  await confirm(page, 'Run sweep')
  await expectSent(b, 'run a backtest', 'run a sweep')
})

test('a backtest is deleted after a confirmation, a running one stopped', async ({ page }) => {
  const b = await openDesk(page, { 'DELETE /backtests/bt_empty': ok({}), 'POST /backtests/bt_running/stop': ok({}) })
  const panel = card(page, 'Backtests')
  await panel.getByRole('button', { name: 'Delete this backtest' }).click()
  await confirm(page, 'Cancel')
  expect(b.sent).toEqual([])
  await panel.getByRole('button', { name: 'Delete this backtest' }).click()
  await confirm(page, 'Delete')
  await expectSent(b, 'delete a backtest')
  await panel.getByRole('list', { name: 'Backtests, newest first' }).getByRole('button').nth(1).click()
  await panel.getByRole('button', { name: 'Stop', exact: true }).click()
  await expectSent(b, 'delete a backtest', 'stop a backtest')
})

test('a double click sends one order', async ({ page }) => {
  const b = await openDesk(page, {
    'POST /orders/quick': async () => {
      await new Promise((r) => setTimeout(r, 600))
      return fail(503, 'late')
    },
  })
  await card(page, 'Order ticket').getByRole('button', { name: 'Buy', exact: true }).dblclick()
  await toast(page, 'late')
  await expectSent(b, 'quick buy')
})
