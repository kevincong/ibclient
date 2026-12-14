// The order book card's peek of a book that ended: the one 404 the dashboard e2e accepts
// (dashboard.spec.js `watch`). Plain module, no Playwright, so it can be checked on its own.

/** The order book card's read of one streaming book (`/market/depth/SYM?peek=true...`): 404 once
 * that book has ended. Group 1 = the symbol, URL-encoded. */
export const PEEK = /^\/market\/depth\/([^/?]+)\?(?:.*&)?peek=true(?:&|$)/

/** Moves each set-aside peek 404 (and its console line) back into `failed` / `console` unless an
 * earlier /market/depth/active answer listed its symbol, i.e. the book had been streaming. */
export async function settle(seen) {
  const listed = await Promise.all(seen.actives)
  const ended = new Set()
  for (const e of seen.ended.filter((x) => x.failed)) {
    if (listed.slice(0, e.after).some((symbols) => symbols.includes(e.symbol))) ended.add(e.path)
    else seen.failed.push(e.failed)
  }
  for (const e of seen.ended.filter((x) => x.console && !ended.has(x.path))) seen.console.push(e.console)
  return ended.size
}

