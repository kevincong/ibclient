import { createContext, useContext } from 'react'

export const ToastContext = createContext(() => {})

/** `toast(type, text)` with type 'success' | 'error'. */
export const useToast = () => useContext(ToastContext)
