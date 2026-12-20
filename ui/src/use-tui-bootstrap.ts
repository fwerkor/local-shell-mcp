import { useCallback, useEffect, useRef, useState } from "react"
import { api, formatError } from "./api"
import type { BootstrapPayload } from "./types"

export const BOOTSTRAP_RETRY_MS = 8_000
export const BOOTSTRAP_IDLE_MS = 30_000

export function useTuiBootstrap() {
  const [bootstrap, setBootstrap] = useState<BootstrapPayload | null>(null)
  const [machine, setMachine] = useState("local")
  const [status, setStatus] = useState("")
  const [connectionError, setConnectionError] = useState("")
  const bootstrapRequest = useRef(0)
  const connectedRef = useRef(false)

  const loadBootstrap = useCallback(async () => {
    const requestId = ++bootstrapRequest.current
    try {
      const payload = await api.bootstrap()
      if (requestId !== bootstrapRequest.current) return
      setBootstrap(payload)
      setMachine((current) =>
        payload.machines.machines.some((item) => item.name === current) ? current : "local",
      )
      connectedRef.current = true
      setConnectionError("")
    } catch (error) {
      if (requestId === bootstrapRequest.current) {
        connectedRef.current = false
        setConnectionError(`Connection failed: ${formatError(error)}`)
      }
    }
  }, [])

  useEffect(() => {
    let cancelled = false
    let timer: ReturnType<typeof setTimeout> | undefined
    const schedule = () => {
      const delay = connectedRef.current ? BOOTSTRAP_IDLE_MS : BOOTSTRAP_RETRY_MS
      timer = setTimeout(() => {
        void tick()
      }, delay)
    }
    const tick = async () => {
      await loadBootstrap()
      if (!cancelled) schedule()
    }
    void tick()
    return () => {
      cancelled = true
      bootstrapRequest.current += 1
      if (timer) clearTimeout(timer)
    }
  }, [loadBootstrap])

  const connectionStatus = bootstrap
    ? `Ready · ${bootstrap.machines.counts.total || bootstrap.machines.machines.length} machines`
    : "Connecting to local-shell-mcp…"
  return {
    bootstrap, machine, setMachine, loadBootstrap, setStatus,
    status: connectionError || status || connectionStatus,
  }
}
