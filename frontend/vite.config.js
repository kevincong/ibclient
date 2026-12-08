import process from 'node:process'
import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'
import tailwindcss from '@tailwindcss/vite'

// The backend the dev server forwards /api to. The browser never calls the backend directly,
// so the page and its data share one origin: no CORS, and the backend stays on 127.0.0.1.
const API_TARGET = process.env.API_PROXY_TARGET || 'http://127.0.0.1:8000'

// https://vite.dev/config/
export default defineConfig({
  plugins: [react(), tailwindcss()],
  server: {
    // Tailscale Serve (`tailscale serve --bg 5173`, docs/setup.md) reaches the dashboard as
    // https://<machine>.<tailnet>.ts.net; Vite refuses host names it doesn't know.
    allowedHosts: ['.ts.net'],
    proxy: {
      '/api': {
        target: API_TARGET,
        rewrite: (path) => path.replace(/^\/api/, ''),
      },
    },
  },
})
