## What and why

<!-- One focused change. Link the issue if there is one. -->

## Evidence

<!-- Tests added, what you ran (pytest, ruff, frontend build), and for order / risk changes the paper end-to-end check. For a strategy change: the metric, the split and the result after fees. State the limits. -->

## Checklist

- [ ] `pytest` and `ruff check backend` / `ruff format --check backend` pass
- [ ] Frontend `npm run lint && npm run build` pass (if touched)
- [ ] Docs updated (README, `docs/`, algo README, CLAUDE.md as relevant)
- [ ] New tests are in their own file, and none writes into `backend/algo/logs/`
- [ ] No secrets, account numbers or unredacted logs
