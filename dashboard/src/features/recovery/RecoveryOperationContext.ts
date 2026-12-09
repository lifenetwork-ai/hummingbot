import { createContext, useContext, useEffect } from 'react'
import { useRecoveryController } from './useRecoveryController'
import { useDrawdownRearmController } from './useDrawdownRearmController'

type RecoveryController = ReturnType<typeof useRecoveryController>
type DrawdownRearmController = ReturnType<typeof useDrawdownRearmController>
export type RecoveryOperationContextValue = RecoveryController & { rearm: DrawdownRearmController }
export const RecoveryContext = createContext<RecoveryOperationContextValue | null>(null)

export function useRecoveryOperationLock() {
  const controller = useContext(RecoveryContext)
  if (!controller) throw new Error('useRecoveryOperationLock must be used within RecoveryOperationProvider')
  return controller.lockSessionAndConnections || controller.rearm.lockSessionAndConnections
}

export function useRecoveryOperationContext() {
  const controller = useContext(RecoveryContext)
  if (!controller) throw new Error('useRecoveryOperationContext must be used within RecoveryOperationProvider')
  const activate = controller.activate
  useEffect(() => activate(), [activate])
  return controller
}

export function useDrawdownRearmOperationContext() {
  const controller = useContext(RecoveryContext)
  if (!controller) throw new Error('useDrawdownRearmOperationContext must be used within RecoveryOperationProvider')
  const activate = controller.activate
  useEffect(() => activate(), [activate])
  return controller.rearm
}
