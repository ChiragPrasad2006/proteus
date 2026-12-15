import { useQuery } from '@tanstack/react-query'
import { api } from '@/lib/api'
import type { HealthReport, RuntimeStatus } from '@/types'

/**
 * Poll the local backend health endpoint. Degrades gracefully: when the
 * backend is offline the UI still renders and simply reports "offline".
 */
export function useHealth() {
  return useQuery<HealthReport>({
    queryKey: ['health'],
    queryFn: api.health,
    refetchInterval: 15_000,
    retry: 0,
    staleTime: 5_000,
  })
}

/** Derive the active local model runtime badge shown in the workspace header. */
export function useRuntimeStatus(modelLabel?: string): RuntimeStatus {
  const { data, isLoading, isError } = useHealth()
  const resolvedLabel = data?.generation?.model || data?.qwen?.model || modelLabel || 'qwen3.5:9b'

  if (isLoading) {
    return { label: resolvedLabel, state: 'loading', detail: 'Checking local runtime…' }
  }
  if (isError || !data) {
    return { label: resolvedLabel, state: 'offline', detail: 'Backend not reachable' }
  }
  const generationReady = data.generation?.available === true || data.qwen?.available === true
  if (!generationReady) {
    return { label: resolvedLabel, state: 'offline', detail: 'Model not loaded' }
  }
  const gpu = data.gpu?.available ? `GPU · ${data.gpu.name ?? 'ready'}` : 'CPU'
  return { label: resolvedLabel, state: 'online', detail: gpu }
}
