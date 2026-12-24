// The repository's pictures: `npm run shots` (shots/shots.spec.js).
import { defineConfig } from '@playwright/test'

const PORT = 5197

export default defineConfig({
  testDir: './shots',
  workers: 1, // the link preview shows the dashboard picture taken before it
  reporter: 'list',
  outputDir: 'e2e-results',
  use: { baseURL: `http://localhost:${PORT}`, channel: process.env.E2E_BROWSER_CHANNEL ?? 'chrome', deviceScaleFactor: 2 },
  webServer: {
    command: `npx vite --port ${PORT} --strictPort`,
    url: `http://localhost:${PORT}`,
    reuseExistingServer: false,
    env: { API_PROXY_TARGET: 'http://127.0.0.1:9', VITE_API_BASE_URL: '' },
  },
})
