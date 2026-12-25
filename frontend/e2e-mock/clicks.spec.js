// Until 2026-12-24 a click on Buy / Sell or on an order type in the ticket sent the order as it stood. So here
// every control on the page is clicked once, with an order ready to go in the ticket. Only the ones named in
// AT_ONCE may send something by a click alone; the others ask first or have nothing to send.
import { expect, test } from '@playwright/test'
import { card, checkDesk, openDesk } from './backend.js'

const AT_ONCE = [
  'Order ticket | button | Buy 3 AAPL market', 'Order ticket | button | Buy', 'Order ticket | button | Sell',
  'Protect | button | Price put', 'Protect | button | Price collar', 'Options · AAPL | button | Build & price',
  'Orders | button | Cancel order 41', 'Orders | button | Cancel order 42', 'Backtests | button | Stop',
]

test.afterEach(checkDesk)

/** The controls in view by name (links and dialogs left out); clicks the first one not in ``past``. */
const clickNext = (page, past) =>
  page.evaluate((past) => {
    const inView = [...document.querySelectorAll('button, select, input[type=checkbox], tbody tr')]
      .filter((e) => e.checkVisibility() && !e.disabled && !e.closest('dialog'))
      .map((e) => {
        const where = e.closest('section')?.querySelector('h2')?.textContent ?? 'Page'
        const label = e.getAttribute('aria-label') || e.closest('label')?.textContent || e.textContent
        return [[where, e.getAttribute('role') ?? e.localName, label.replace(/\s+/g, ' ').trim()].join(' | '), e]
      })
    const [next, e] = inView.find(([name]) => !past.includes(name)) ?? []
    e?.click()
    return { next, names: inView.map(([name]) => name) }
  }, past)

test('a click sends nothing unless it says so', async ({ page }) => {
  test.slow() // over 40 rounds of clicks: 30 s was too short on a busy CI machine (2026-12-25)
  const b = await openDesk(page)
  const t = card(page, 'Order ticket')
  const [clicked, seen] = [[], new Set()]
  for (;;) {
    await card(page, 'Watchlist').getByRole('button', { name: /^AAPL/ }).click()
    await t.getByRole('tab', { name: 'Buy', exact: true }).click()
    await t.getByRole('tab', { name: 'Market', exact: true }).click()
    await t.getByRole('spinbutton', { name: 'Quantity' }).fill('3')
    await expect(t.getByRole('button', { name: 'Buy 3 AAPL market' })).toBeEnabled()
    const { next, names } = await clickNext(page, [...AT_ONCE, ...clicked])
    names.forEach((name) => seen.add(name))
    if (!next) break
    clicked.push(next)
    await page.keyboard.press('Escape') // a dialog that asks first
    expect(b.sent, `sent by a click on "${next}"`).toEqual([])
  }
  expect(clicked.length).toBeGreaterThan(40)
  expect([...seen], 'every name in AT_ONCE is on the page').toEqual(expect.arrayContaining(AT_ONCE))
})
