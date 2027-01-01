// The dashboard's own behaviour against a simulated backend (e2e-mock/backend.js): every button that
// changes something, what it sends, and what the page shows when that is refused. Runs in CI and at any
// hour: `npm run e2e:mock`. Nothing here can reach a real backend: the page's /api calls are answered
// in the browser, and the dev server started below forwards any that slipped through to a closed port.
import { defineConfig } from '@playwright/test'

// By number, as Tailscale reaches the page: a server that listens on [::1] only fails every test here.
const URL = 'http://127.0.0.1:5198'

export default defineConfig({
  testDir: './e2e-mock',
  fullyParallel: true,
  workers: process.env.CI ? 4 : undefined, // the runner's four cores; Playwright takes half by default
  forbidOnly: !!process.env.CI,
  retries: 0,
  timeout: 30_000,
  expect: { timeout: 5_000 },
  reporter: [['list'], ['html', { open: 'never', outputFolder: 'e2e-report' }]],
  outputDir: 'e2e-results',
  use: {
    baseURL: URL,
    channel: process.env.E2E_BROWSER_CHANNEL ?? 'chrome', // installed on GitHub's runners too
    headless: !process.env.E2E_HEADED,
    viewport: { width: 1600, height: 1000 },
    trace: 'retain-on-failure',
    screenshot: 'only-on-failure',
  },
  webServer: {
    command: 'npx vite --port 5198 --strictPort',
    url: URL,
    reuseExistingServer: false, // never a server someone started against the real backend
    env: { API_PROXY_TARGET: 'http://127.0.0.1:9', VITE_API_BASE_URL: '' },
  },
})
