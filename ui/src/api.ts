import { closeSync, readFileSync } from "node:fs"

import type {
  ApiEnvelope,
  AuditEntry,
  AuditPayload,
  BootstrapPayload,
  DashboardPayload,
  FilePreview,
  FilesPayload,
  InvitePayload,
  LogicalSession,
  LogicalSessionsPayload,
  MachinePayload,
  TerminalPayload,
} from "./types"

const configuredBase = process.env.LOCAL_SHELL_MCP_UI_API_BASE || "http://127.0.0.1:8765/api/ui"

function readLocalUiToken(): string {
  const direct = process.env.LOCAL_SHELL_MCP_UI_LOCAL_TOKEN || ""
  if (direct) return direct
  const rawFd = process.env.LOCAL_SHELL_MCP_UI_LOCAL_TOKEN_FD || ""
  if (!rawFd) return ""
  const fd = Number.parseInt(rawFd, 10)
  if (!Number.isInteger(fd) || fd < 0) return ""
  try {
    return readFileSync(fd, "utf8").trim()
  } finally {
    closeSync(fd)
  }
}

const localToken = readLocalUiToken()
const cliToken = process.env.LOCAL_SHELL_MCP_CLI_LOCAL_TOKEN || ""
export const API_BASE = configuredBase.replace(/\/$/, "")

export function localAuthHeaders(uiToken = localToken, dedicatedCliToken = cliToken): Record<string, string> {
  if (uiToken) return { "X-Local-Shell-MCP-UI-Token": uiToken }
  if (dedicatedCliToken) return { "X-Local-Shell-MCP-CLI-Token": dedicatedCliToken }
  return {}
}

function queryString(params: Record<string, string | number | boolean | null | undefined>): string {
  const search = new URLSearchParams()
  for (const [key, value] of Object.entries(params)) {
    if (value === undefined || value === null || value === "") continue
    search.set(key, String(value))
  }
  const encoded = search.toString()
  return encoded ? `?${encoded}` : ""
}

const REQUEST_TIMEOUT_MS = 45_000

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const controller = new AbortController()
  const externalSignal = init?.signal
  const abortFromExternal = () => controller.abort(externalSignal?.reason)
  if (externalSignal?.aborted) abortFromExternal()
  else externalSignal?.addEventListener("abort", abortFromExternal, { once: true })
  const timeout = setTimeout(() => controller.abort(new Error("Request timed out")), REQUEST_TIMEOUT_MS)
  try {
    const response = await fetch(`${API_BASE}${path}`, {
      ...init,
      redirect: "error",
      signal: controller.signal,
      headers: {
        Accept: "application/json",
        "Content-Type": "application/json",
        ...localAuthHeaders(),
        ...init?.headers,
      },
    })
    const raw = await response.text()
    let payload: ApiEnvelope<T>
    try {
      payload = JSON.parse(raw) as ApiEnvelope<T>
    } catch {
      const detail = raw.replace(/\s+/g, " ").trim().slice(0, 180)
      throw new Error(
        detail
          ? `${response.status} ${response.statusText}: ${detail}`
          : `${response.status} ${response.statusText}`,
      )
    }
    if (!response.ok || !payload.ok) {
      throw new Error(payload.message || payload.error || `${response.status} ${response.statusText}`)
    }
    return payload.data
  } finally {
    clearTimeout(timeout)
    externalSignal?.removeEventListener("abort", abortFromExternal)
  }
}

export const api = {
  bootstrap(): Promise<BootstrapPayload> {
    return request("/bootstrap")
  },
  dashboard(signal?: AbortSignal): Promise<DashboardPayload> {
    return request("/dashboard", { signal })
  },
  machines(): Promise<MachinePayload> {
    return request("/machines")
  },
  sessions(signal?: AbortSignal): Promise<LogicalSessionsPayload> {
    return request("/logical-sessions", { signal })
  },
  sessionDetail(sessionId: string, signal?: AbortSignal): Promise<LogicalSession> {
    return request(`/logical-sessions/detail${queryString({ session_id: sessionId })}`, { signal })
  },
  sessionAction<T = unknown>(action: string, body: Record<string, unknown>): Promise<T> {
    return request(`/logical-sessions/${encodeURIComponent(action)}`, {
      method: "POST",
      body: JSON.stringify(body),
    })
  },
  files(machine: string, path: string, signal?: AbortSignal): Promise<FilesPayload> {
    return request(`/files${queryString({ machine, path })}`, { signal })
  },
  filePreview(
    machine: string,
    path: string,
    columns?: number,
    rows?: number,
    cellAspect?: number,
    signal?: AbortSignal,
  ): Promise<FilePreview> {
    return request(
      `/files/preview${queryString({ machine, path, columns, rows, cell_aspect: cellAspect })}`,
      { signal },
    )
  },
  fileContent(machine: string, path: string): Promise<FilePreview> {
    return request(`/files/content${queryString({ machine, path })}`)
  },
  fileAction<T = unknown>(action: string, body: Record<string, unknown>): Promise<T> {
    return request(`/files/${encodeURIComponent(action)}`, {
      method: "POST",
      body: JSON.stringify(body),
    })
  },
  terminals(machine: string, signal?: AbortSignal): Promise<TerminalPayload> {
    return request(`/terminals${queryString({ machine })}`, { signal })
  },
  terminalRead(machine: string, sessionId: string, lines = 500, signal?: AbortSignal): Promise<{ session_id: string; output: string }> {
    return request(`/terminals/read${queryString({ machine, session_id: sessionId, lines })}`, { signal })
  },
  terminalAction<T = unknown>(action: string, body: Record<string, unknown>): Promise<T> {
    return request(`/terminals/${encodeURIComponent(action)}`, {
      method: "POST",
      body: JSON.stringify(body),
    })
  },
  audit(filters: Record<string, string | number | boolean | null | undefined>, signal?: AbortSignal): Promise<AuditPayload> {
    return request(`/audit${queryString(filters)}`, { signal })
  },
  auditDetail(
    id: string,
    columns?: number,
    rows?: number,
    cellAspect?: number,
    signal?: AbortSignal,
  ): Promise<AuditEntry> {
    return request(`/audit/detail${queryString({ id, columns, rows, cell_aspect: cellAspect })}`, { signal })
  },
  remotes(signal?: AbortSignal): Promise<MachinePayload> {
    return request("/remotes", { signal })
  },
  invite(body: { name?: string; workdir?: string; ttl_s?: number; max_uses?: number }): Promise<InvitePayload> {
    return request("/remotes", {
      method: "POST",
      body: JSON.stringify(body),
    })
  },
  remoteAction<T = unknown>(action: string, body: Record<string, unknown>): Promise<T> {
    return request(`/remotes/${encodeURIComponent(action)}`, {
      method: "POST",
      body: JSON.stringify(body),
    })
  },
}

export function formatError(error: unknown): string {
  if (error instanceof Error) return error.message
  return String(error)
}
