import js from '@eslint/js'
import globals from 'globals'
import reactHooks from 'eslint-plugin-react-hooks'
import reactRefresh from 'eslint-plugin-react-refresh'
import { defineConfig, globalIgnores } from 'eslint/config'

export default defineConfig([
  globalIgnores(['dist', 'e2e-report', 'e2e-results']),
  {
    files: ['**/*.{js,jsx}'],
    extends: [
      js.configs.recommended,
      reactHooks.configs.flat.recommended,
      reactRefresh.configs.vite,
    ],
    languageOptions: {
      ecmaVersion: 2020,
      globals: globals.browser,
      parserOptions: {
        ecmaVersion: 'latest',
        ecmaFeatures: { jsx: true },
        sourceType: 'module',
      },
    },
    rules: {
      'no-unused-vars': ['error', { varsIgnorePattern: '^[A-Z_]' }],
      // React Compiler rules added in eslint-plugin-react-hooks 7.1. They flag
      // working patterns here (fetch-on-mount effects, the widget delay cache
      // ref); kept visible as warnings until those are refactored.
      'react-hooks/set-state-in-effect': 'warn',
      'react-hooks/refs': 'warn',
    },
  },
  {
    // Playwright: runs in Node, against the running dashboard (npm run e2e) or a simulated backend (e2e:mock, shots)
    files: ['e2e/**/*.js', 'e2e-mock/**/*.js', 'shots/**/*.js', 'playwright*.config.js'],
    languageOptions: { globals: globals.node },
  },
])
