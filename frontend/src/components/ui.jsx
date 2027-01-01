import { useEffect, useRef } from 'react'
import clsx from 'clsx'
import { Loader2 } from 'lucide-react'

export function Card({ title, icon: Icon, actions, children, className, headerClassName, bodyClassName }) {
  return (
    <section className={clsx('flex min-w-0 flex-col rounded-xl border border-line bg-surface', className)}>
      {(title || actions) && (
        <header className={clsx('flex items-center justify-between gap-3 border-b border-line px-4 py-2.5', headerClassName)}>
          <h2 className="flex items-center gap-2 text-[13px] font-semibold tracking-wide text-ink-2 uppercase">
            {Icon && <Icon size={15} className="text-ink-3" />}
            {title}
          </h2>
          <div className="flex items-center gap-2">{actions}</div>
        </header>
      )}
      <div className={clsx('min-h-0 flex-1', bodyClassName)}>{children}</div>
    </section>
  )
}

const BADGE = {
  neutral: 'bg-surface-3 text-ink-2',
  accent: 'bg-accent/15 text-accent',
  gain: 'bg-gain/15 text-gain',
  loss: 'bg-loss/15 text-loss',
  warn: 'bg-warn/15 text-warn',
}

export function Badge({ tone = 'neutral', className, children, ...rest }) {
  return (
    <span
      className={clsx('inline-flex items-center gap-1 rounded-md px-1.5 py-0.5 text-[11px] font-semibold whitespace-nowrap', BADGE[tone], className)}
      {...rest}
    >
      {children}
    </span>
  )
}

const BTN = {
  primary: 'bg-accent text-accent-ink hover:brightness-110',
  ghost: 'text-ink-2 hover:bg-surface-2 hover:text-ink',
  outline: 'border border-line text-ink-2 hover:bg-surface-2 hover:text-ink',
  danger: 'bg-loss/15 text-loss hover:bg-loss/25',
  buy: 'bg-long text-white hover:brightness-110',
  sell: 'bg-short text-white hover:brightness-110',
}

/* A button in a form submits it unless its type says otherwise, so only `type="submit"` does here. */
export function Button({ variant = 'outline', size = 'md', type = 'button', loading, disabled, className, children, ...rest }) {
  return (
    <button
      type={type}
      className={clsx(
        'inline-flex items-center justify-center gap-1.5 rounded-lg font-medium transition disabled:cursor-not-allowed disabled:opacity-50',
        size === 'sm' ? 'h-7 px-2.5 text-xs' : 'h-9 px-3.5 text-sm',
        BTN[variant],
        className,
      )}
      disabled={disabled || loading}
      {...rest}
    >
      {loading && <Loader2 size={14} className="animate-spin" />}
      {children}
    </button>
  )
}

export function Segmented({ value, onChange, options, className }) {
  return (
    <div className={clsx('inline-flex rounded-lg bg-surface-2 p-0.5', className)} role="tablist">
      {options.map((o) => (
        <button
          key={o.value}
          type="button"
          role="tab"
          aria-selected={value === o.value}
          onClick={() => onChange(o.value)}
          className={clsx(
            'rounded-md px-2.5 py-1 text-xs font-medium transition',
            value === o.value ? (o.activeClass ?? 'bg-surface-3 text-ink shadow-sm') : 'text-ink-3 hover:text-ink',
          )}
        >
          {o.label}
        </button>
      ))}
    </div>
  )
}

/** A control with its label. The hint is drawn beside the label but comes after the control: a <label>
 * belongs to the first control inside it, so a button in the hint would get the label's clicks. `group`: a
 * set of buttons, whose label must not press the first one. */
export function Field({ label, hint, children, className, group = false }) {
  const Box = group ? 'div' : 'label'
  return (
    <Box className={clsx('grid grid-cols-[1fr_auto] content-start items-baseline gap-y-1', className)} {...(group && { role: 'group', 'aria-label': label })}>
      <span className="text-[11px] font-medium text-ink-3 uppercase">{label}</span>
      <div className="col-span-2 row-start-2 flex min-w-0 flex-col">{children}</div>
      {hint && <span className="col-start-2 row-start-1 text-[11px] font-medium text-ink-3">{hint}</span>}
    </Box>
  )
}

export const inputClass =
  'num h-9 w-full rounded-lg border border-line bg-surface-2 px-2.5 text-sm text-ink placeholder:text-ink-3 focus:border-accent focus:outline-none'

export function Empty({ icon: Icon, title, children }) {
  return (
    <div className="flex flex-col items-center justify-center gap-1.5 px-4 py-10 text-center">
      {Icon && <Icon size={22} className="text-ink-3" />}
      <p className="text-sm font-medium text-ink-2">{title}</p>
      {children && <p className="max-w-xs text-xs text-ink-3">{children}</p>}
    </div>
  )
}

export function Spinner({ label }) {
  return (
    <div className="flex items-center justify-center gap-2 py-10 text-sm text-ink-3">
      <Loader2 size={16} className="animate-spin" /> {label}
    </div>
  )
}

/** Instead of a list whose read has no answer yet: "no positions" would say the account is flat. */
export function Unread({ query, icon, what }) {
  const problem = query.error ?? query.failureReason
  if (!problem) return <Spinner label={`Loading ${what}…`} />
  return (
    <Empty icon={icon} title={`Couldn't read the ${what}`}>
      {problem.message}. This doesn't mean there are none; it keeps trying.
    </Empty>
  )
}

/** Over a list whose reads now fail: it still shows the last good answer. */
export function StaleNote({ query, what }) {
  if (!query.data || !query.isError) return null
  const at = new Date(query.dataUpdatedAt).toLocaleTimeString('en-US', { timeZone: 'America/New_York', hour12: false })
  return (
    <p role="status" className="border-b border-warn/30 bg-warn/10 px-4 py-2 text-xs text-warn">
      The {what} can't be read ({query.error.message}): shown as of {at} ET.
    </p>
  )
}

/** Modal confirmation for anything that sends or cancels orders. */
export function ConfirmDialog({ open, title, children, confirmLabel = 'Confirm', tone = 'danger', loading, disabled, onConfirm, onClose }) {
  const ref = useRef(null)
  useEffect(() => {
    const d = ref.current
    if (!d) return
    if (open && !d.open) d.showModal()
    if (!open && d.open) d.close()
  }, [open])
  return (
    <dialog
      ref={ref}
      onClose={onClose}
      className="m-auto w-[min(92vw,420px)] rounded-xl border border-line bg-surface p-0 text-ink shadow-2xl backdrop:bg-black/60"
    >
      <div className="p-5">
        <h3 className="text-base font-semibold">{title}</h3>
        <div className="mt-2 text-sm text-ink-2">{children}</div>
      </div>
      <div className="flex justify-end gap-2 border-t border-line px-5 py-3">
        <Button variant="ghost" onClick={onClose}>
          Cancel
        </Button>
        <Button variant={tone === 'danger' ? 'sell' : 'primary'} loading={loading} disabled={disabled} onClick={onConfirm}>
          {confirmLabel}
        </Button>
      </div>
    </dialog>
  )
}
