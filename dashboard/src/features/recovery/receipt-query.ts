import { skipToken, useQuery } from '@tanstack/react-query'
import type { useAdminApi } from '../../core/api/ApiContext'
import { adminQueryOptions } from '../../core/api/queries'

/**
 * Poll one recovery operation receipt. Confirmation tokens are captured through
 * `captureToken` and stripped from the cached data so they never persist in the
 * shared query cache.
 *
 * `cacheScope` isolates this observer's fetch from other controllers polling the
 * same operation (e.g. the technical recovery controller): TanStack Query
 * deduplicates fetches per key, so a shared key would route the token capture
 * into whichever controller's queryFn executed.
 */
export function useSafeRecoveryReceipt(api: ReturnType<typeof useAdminApi>, id: string | undefined, enabled: boolean,
  captureToken?: (token: string, operationId: string) => void, cacheScope: readonly unknown[] = []) {
  const input = id ? { path: { operation_id: id } } : undefined
  const options = adminQueryOptions(api, 'getRecoveryOperation', input)
  return useQuery({
    ...options,
    queryKey: [...options.queryKey, ...cacheScope],
    queryFn: input === undefined ? skipToken : async ({ signal }) => {
      const response = await api.read('getRecoveryOperation', input, signal)
      if (response.confirmation_token) captureToken?.(response.confirmation_token, response.id)
      return { ...response, confirmation_token: null }
    },
    enabled,
  })
}
