// The repository's pictures (docs/images), taken from the real dashboard on one made-up day (demo.js):
// `npm run shots`. Nothing here can reach a backend. Run it again when the dashboard has changed.
import { readFileSync } from 'node:fs'
import { expect, test } from '@playwright/test'
import { NOW, answer } from './demo.js'

const OUT = new URL('../../docs/images/', import.meta.url).pathname
const shot = (name) => ({ path: `${OUT}${name}.png`, animations: 'disabled' })

async function desk(page, theme, height, width = 1600) {
  const unplanned = []
  await page.setViewportSize({ width, height })
  await page.clock.install({ time: new Date(NOW) })
  await page.addInitScript((t) => localStorage.setItem('theme', t), theme)
  await page.route(
    (url) => url.pathname.startsWith('/api/'),
    (route) => {
      const req = route.request()
      const body = answer(req.method(), new URL(req.url()), req.postDataJSON())
      if (body === undefined) unplanned.push(`${req.method()} ${req.url()}`)
      return route.fulfill({ status: body === undefined ? 501 : 200, contentType: 'application/json', body: JSON.stringify(body ?? { success: false, detail: 'not in the demo' }) })
    },
  )
  await page.goto('/')
  await expect(page.getByText('Net liquidation')).toBeVisible()
  await page.evaluate(() => document.fonts.ready)
  await page.addStyleTag({ content: 'header.sticky { position: static !important }' }) // not over the cards further down
  await page.clock.runFor(8000) // a few polls: the book's mean needs five reads
  return unplanned
}
const card = (page, title) => page.locator('section').filter({ has: page.getByRole('heading', { name: title, level: 2, exact: true }) }).last()

for (const theme of ['dark', 'light'])
  test(`dashboard ${theme}`, async ({ page }) => {
    const unplanned = await desk(page, theme, 1100)
    const ticket = card(page, 'Order ticket')
    for (const [field, value] of [['Quantity', '10'], ['Limit', '231.20']]) await ticket.getByLabel(field).fill(value)
    await ticket.getByLabel('Limit').blur()
    const chart = await card(page, 'NVDA').boundingBox()
    await page.screenshot({ ...shot(`dashboard-${theme}`), clip: { x: 0, y: 0, width: 1600, height: chart.y + chart.height + 16 } })
    expect(unplanned).toEqual([])
  })

/** A close-up of a card, all in one format so that the gallery lines up. */
async function closeUp(page, box, name, [left, top], width) {
  await page.mouse.move(0, 0)
  await page.screenshot({ ...shot(name), clip: { x: box.x + left, y: box.y + top, width, height: Math.round(width / 1.64) } })
}
const CLOSE_UPS = {
  // name: [window width, card, what to do first, where in the card it starts, how wide]
  positions: [1040, 'Positions', null, [0, 0], 1008],
  options: [1540, /^Options · /, async (c) => {
    await c.getByRole('button', { name: /Build & price/ }).click()
    await expect(c).toContainText('Max profit')
  }, [446, 62], 1061],
  algos: [1600, 'Algos', null, [0, 0], 1108],
  backtest: [1130, 'Backtests', null, [271, 54], 822],
}
for (const [name, [width, title, first, from, wide]] of Object.entries(CLOSE_UPS))
  test(`close-up ${name}`, async ({ page }) => {
    const unplanned = await desk(page, 'dark', 12_000, width) // the whole page, so nothing scrolls
    const c = page.locator('section').filter({ has: page.getByRole('heading', { name: title, level: 2, exact: typeof title === 'string' }) }).last()
    await first?.(c)
    await closeUp(page, await c.boundingBox(), name, from, wide)
    expect(unplanned).toEqual([])
  })

for (const [view, theme, size] of [['banner', 'dark', [1280, 360]], ['banner', 'light', [1280, 360]], ['social', 'dark', [1280, 640]]])
  test(`${view} ${theme}`, async ({ page }) => {
    await page.setViewportSize({ width: size[0], height: size[1] })
    await page.goto(`/shots/banner.html?view=${view}&theme=${theme}`)
    await expect(page.locator('body')).toHaveAttribute('data-ready', 'yes')
    if (view === 'social') {
      const picture = readFileSync(`${OUT}dashboard-dark.png`).toString('base64')
      await page.locator('.shot').evaluate((img, src) => ((img.src = src), img.decode()), `data:image/png;base64,${picture}`)
    }
    await page.locator('main').screenshot(shot(view === 'social' ? 'social-preview' : `banner-${theme}`))
  })
