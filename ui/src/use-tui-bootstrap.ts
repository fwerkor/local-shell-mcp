import { useCallback, useEffect, useRef, useState } from "react"
import { api, formatError } from "./api"
import type { BootstrapPayload } from "./types"

export function useTuiBootstrap() {
  const [bootstrap, setBootstrap] = useState<BootstrapPayload | null>(null)
  const [machine, setMachine] = useState("local")
  const [status, setStatus] = useState("")
  const [connectionError, setConnectionError] = useState("")
  const bootstrapRequest = useRef(0)

  const loadBootstrap = useCallback(async () => {
    const requestId = ++bootstrapRequest.current
    try {
      const payload = await api.bootstrap()
      if (requestId !== bootstrapRequest.current) return
      setBootstrap(payload)
      setMachine((current) =>
        payload.machines.machines.some((item) => item.name === current) ? current : "local",
      )
      setConnectionError("")
    } catch (error) {
      if (requestId === bootstrapRequest.current) {
        setConnectionError(`Connection failed: ${formatError(error)}`)
      }
    }
  }, [])

  useEffect(() => {
    void loadBootstrap()
    const timer = setInterval(() => void loadBootstrap(), 8_000)
    return () => {
      bootstrapRequest.current += 1
      clearInterval(timer)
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
