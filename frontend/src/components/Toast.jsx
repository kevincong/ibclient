import { useCallback, useState } from 'react'
import clsx from 'clsx'
import { CheckCircle2, X, XCircle } from 'lucide-react'

import { ToastContext } from '../lib/toast'

export function ToastProvider({ children }) {
  const [toasts, setToasts] = useState([])
  const dismiss = (id) => setToasts((t) => t.filter((x) => x.id !== id))
  const push = useCallback((type, text) => {
    const id = Math.random().toString(36).slice(2)
    setToasts((t) => [...t.slice(-3), { id, type, text }])
    setTimeout(() => dismiss(id), type === 'error' ? 8000 : 4000)
  }, [])
  return (
    <ToastContext.Provider value={push}>
      {children}
      <div className="pointer-events-none fixed right-4 bottom-4 z-50 flex w-[min(92vw,380px)] flex-col gap-2" aria-live="polite">
        {toasts.map((t) => (
          <div
            key={t.id}
            className={clsx(
              'pointer-events-auto flex items-start gap-2.5 rounded-lg border bg-surface px-3.5 py-3 text-sm shadow-xl',
              t.type === 'error' ? 'border-loss/40' : 'border-gain/40',
            )}
          >
            {t.type === 'error' ? (
              <XCircle size={17} className="mt-px shrink-0 text-loss" />
            ) : (
              <CheckCircle2 size={17} className="mt-px shrink-0 text-gain" />
            )}
            <p className="flex-1 break-words text-ink">{t.text}</p>
            <button onClick={() => dismiss(t.id)} className="text-ink-3 hover:text-ink" aria-label="Dismiss">
              <X size={15} />
            </button>
          </div>
        ))}
      </div>
    </ToastContext.Provider>
  )
}
