// Dashboard check against a RUNNING backend + dashboard (docs/full-check.md, step 5).
// Not part of CI: it needs TWS and the live backend. `npm run e2e` (read-only);
// `E2E_ORDERS=1 npm run e2e` adds a paper order placed and cancelled from the ticket.
import { defineConfig } from '@playwright/test'

export default defineConfig({
  testDir: './e2e',
  // One page at a time: the backend shares IB's pacing and market-data lines.
  workers: 1,
  fullyParallel: false,
  retries: 0,
  timeout: 60_000,
  expect: { timeout: 15_000 },
  reporter: [['list'], ['html', { open: 'never', outputFolder: 'e2e-report' }]],
  outputDir: 'e2e-results',
  use: {
    baseURL: process.env.DASHBOARD_URL || 'http://localhost:5173',
    // The installed Google Chrome: no browser download (`npx playwright install` not needed).
    channel: process.env.E2E_BROWSER_CHANNEL ?? 'chrome',
    headless: !process.env.E2E_HEADED,
    viewport: { width: 1600, height: 1000 },
    trace: 'retain-on-failure',
    screenshot: 'only-on-failure',
  },
})
