<div align="center">

<img src="docs/assets/logo.svg" alt="local-shell-mcp logo" width="152">

# local-shell-mcp

**A self-hosted AI workspace and MCP control plane for shell, files, browsers, and remote machines.**

[![Docs](https://img.shields.io/badge/docs-fwerkor.github.io%2Flocal--shell--mcp-7c3aed?logo=materialformkdocs&logoColor=white)](https://fwerkor.github.io/local-shell-mcp/)
[![CI](https://github.com/fwerkor/local-shell-mcp/actions/workflows/ci.yml/badge.svg)](https://github.com/fwerkor/local-shell-mcp/actions/workflows/ci.yml)
[![dsh.so security](https://www.dsh.so/badge/local-shell-mcp.svg)](https://www.dsh.so/artifact/local-shell-mcp)
[![Release](https://img.shields.io/github/v/release/fwerkor/local-shell-mcp?sort=semver)](https://github.com/fwerkor/local-shell-mcp/releases)
[![Python](https://img.shields.io/badge/python-3.11%2B-3776ab?logo=python&logoColor=white)](https://github.com/fwerkor/local-shell-mcp)
[![Docker](https://img.shields.io/badge/docker-ready-2496ed?logo=docker&logoColor=white)](https://github.com/fwerkor/local-shell-mcp/pkgs/container/local-shell-mcp)
[![License](https://img.shields.io/github/license/fwerkor/local-shell-mcp)](LICENSE)

[Documentation](https://fwerkor.github.io/local-shell-mcp/) · [Quickstart](https://fwerkor.github.io/local-shell-mcp/getting-started/quickstart/) · [Runtime choices](https://fwerkor.github.io/local-shell-mcp/guides/deployment/) · [Web workspace](https://fwerkor.github.io/local-shell-mcp/getting-started/web-workspace/) · [Gemini Task](https://fwerkor.github.io/local-shell-mcp/getting-started/gemini-spark/) · [ChatGPT connector](https://fwerkor.github.io/local-shell-mcp/getting-started/chatgpt-connector/) · [DSH plugin](https://fwerkor.github.io/local-shell-mcp/clients/deepseek-harness/) · [Tools](https://fwerkor.github.io/local-shell-mcp/reference/tools/) · [Releases](https://github.com/fwerkor/local-shell-mcp/releases)

</div>

---

Local-Shell-MCP (LSM) is a self-hosted AI agent workspace and MCP server. Connect your own model API or supported provider account, then work with files, terminals, browsers, desktops and remote machines from one browser application. The same Controller also exposes its tools to external MCP clients such as ChatGPT and Gemini.

```text
WebUI (chat, projects, Agents) ──┐
                                ├── Controller ── local workspace
External MCP clients ── /mcp ───┘       │
                                        ├── outbound-connected Workers
                                        └── external MCP servers

Controller ── model channels ── model providers (WebUI chat)
```

The Controller owns execution, authentication and persistent state. Workers execute tasks on enrolled machines; they do not run the chat service. The intended safety boundary is the container or VM, not the host.

## Features

| Area | Capabilities |
|---|---|
| AI workspace | Streaming chat, conversation history, projects, tags, message bookmarks, attachments and artifact previews. |
| Model channels | OpenAI Chat Completions and Responses, Anthropic Messages, Gemini, compatible gateways, provider plugins and virtual channels. |
| Agent workflows | Reusable Agents, Skills, memory and conversation recall, automatic/manual context compaction, subagents, Goals and scheduled chats. |
| Execution | Shell commands, persistent terminals, tracked jobs, workspace-aware file operations, Git CLI, browser automation and native desktop control. |
| Machine management | Outbound Workers for remote Linux, Windows and macOS environments, machine permissions, file transfer and resource monitoring. |
| MCP interoperability | External MCP clients, nested MCP server management, dynamic tool discovery and the Live Workspace MCP App. |
| Operational controls | Tool approvals, execution limits, workspace scoping, audit logs, secret filtering and revocable file links. |

## Quick start

**Recommended deployment: the standalone single-file Controller executable** from [GitHub Releases](https://github.com/fwerkor/local-shell-mcp/releases/latest). It bundles the Controller and WebUI, runs without a system Python installation or Docker, and needs no repository checkout. Choose the matching binary for your OS/architecture; the following example is for **Linux x86_64**:

```bash
mkdir -p ~/lsm && cd ~/lsm
curl -fL https://github.com/fwerkor/local-shell-mcp/releases/latest/download/local-shell-mcp-linux-x86_64 -o local-shell-mcp
chmod +x local-shell-mcp
./local-shell-mcp --help
openssl rand -hex 32
```

Create a private `.env` file (see the [quickstart](https://fwerkor.github.io/local-shell-mcp/getting-started/quickstart/)). For a local installation, set:

```dotenv
LOCAL_SHELL_MCP_PUBLIC_BASE_URL=http://127.0.0.1:8765
LOCAL_SHELL_MCP_AUTH_MODE=oauth
LOCAL_SHELL_MCP_OAUTH_ADMIN_PIN=replace-with-a-strong-random-pin
LOCAL_SHELL_MCP_OAUTH_JWT_SECRET=replace-with-the-generated-hex-secret
LOCAL_SHELL_MCP_STATE_BACKEND=sqlite
```

For a public deployment, use your HTTPS origin as the public base URL. Export the variables before starting the executable:

```bash
chmod 600 .env
set -a
. ./.env
set +a
mkdir -p workspace
export LOCAL_SHELL_MCP_WORKSPACE_ROOT="$PWD/workspace"
./local-shell-mcp --mode mcp
```

Check `http://127.0.0.1:8765/healthz` and open the WebUI at `http://127.0.0.1:8765/`. For remote access, prefer a public HTTPS server or reverse proxy; Cloudflare Tunnel is not recommended for file-heavy transfers. Keep OAuth enabled on publicly accessible endpoints.

The one-file executable is the **Controller distribution**, not an all-inclusive operating-system image. It uses host-installed task tools and optional external Playwright/browser dependencies. Integrated **chat and projects** are served by the Controller through the [unified web workspace](https://fwerkor.github.io/local-shell-mcp/getting-started/web-workspace/) with a Python backend and SQLite storage; the remote **Worker** is distributed separately. The Worker bundle supports Python 3.8+; the Controller Python package still requires Python 3.11+. Older Python versions may be outside upstream security support, and optional GUI/browser features depend on compatible platform packages. Terminal streaming through an HTTPS proxy requires Python 3.11+; direct TLS and ordinary HTTP CONNECT proxies are supported by the legacy Worker. Prefer a maintained Python release for new deployments.

Other deployment methods remain supported: [Docker Compose](https://fwerkor.github.io/local-shell-mcp/installation/docker/), [Python/pipx/source](https://fwerkor.github.io/local-shell-mcp/installation/python/), and the [VS Code extension](https://fwerkor.github.io/local-shell-mcp/installation/vscode-extension/). See [platform-specific binary installation](https://fwerkor.github.io/local-shell-mcp/installation/binary/) for Windows, macOS, ARM64 and updates.

## WebUI

Open the Controller's service origin (for example, `http://127.0.0.1:8765/`), sign in, and start a conversation. The chat entry is `/c/new`; the legacy `/ui` entry redirects to chat. The React frontend and Python backend are part of LSM. Chat requires the SQLite state backend and an enabled WebUI. The bundled frontend needs neither a JavaScript build toolchain at runtime nor the original LibreChat backend, MongoDB or Meilisearch.

### Connect a model

1. Open the model selector and channel management.
2. Add an API channel with the appropriate protocol, base URL and credentials, or choose **Plugin integration** to connect a supported provider.
3. Discover models automatically or enter model IDs manually where supported. Select a configured model and start a chat.

The endpoint must be reachable from the Controller, not just the browser. Channel configuration is shared on the Controller and requires configuration privileges in authenticated deployments.

| Channel type | Description |
|---|---|
| OpenAI Chat Completions / Responses | OpenAI APIs, compatible gateways and local inference services. Choose the protocol the endpoint actually supports. |
| Anthropic / Gemini | Native Messages and generateContent APIs. |
| Plugin integration | Compatible OpenCode/Magpie provider plugins, installed from a trusted npm package, HTTPS Git repository or local module. Follow the plugin's authentication flow. |
| Virtual channels | Combine existing channels/models into a virtual model with configurable routing, weights and session affinity; nested virtual channels are supported. |

Model context limits can be discovered from provider metadata or configured explicitly per model. Plugin compatibility and model discovery depend on the provider. Provider plugins use a Bun runtime on the Controller (installed or provisioned during plugin setup); install only trusted plugins, as they execute code on the Controller. See [Channels and models](https://fwerkor.github.io/local-shell-mcp/chat/channels/).

### Chat and agent workflows

- **Conversations and projects:** organize work with saved conversations, project defaults, tags, bookmarks, search and archive. Upload attachments, preview artifacts and inspect tool call arguments/results.
- **Agents and Skills:** configure reusable model, instructions, tools and machine permissions; delegate work to subagents or use background tools for longer operations.
- **Context and memory:** inspect token usage and cache statistics when the provider reports them, retrieve relevant memories and conversation history, and compact the model-visible context automatically or manually without deleting the original chat history.
- **Tools:** configure available capabilities and approval policies, including shell/files, browsers, web search, external MCP and remote machines. Review tool calls and their results directly in chat.
- **Automation:** use Goals for multi-turn task continuation and scheduled chats for recurring or continuous work. Schedules can start a new conversation or reuse a conversation. The Controller runs generations and schedules independently of the browser tab; use the stop control to cancel a generation and inspect any separately running jobs.

Start with a read-only task such as listing files in the Controller workspace. Verify the tool output and target machine before allowing writes.

See the [WebUI Chat guide](https://fwerkor.github.io/local-shell-mcp/chat/) for setup and detailed workflows, including [context management](https://fwerkor.github.io/local-shell-mcp/chat/context/), [permissions](https://fwerkor.github.io/local-shell-mcp/chat/permissions/) and [automation](https://fwerkor.github.io/local-shell-mcp/chat/automation/).

### Workspace and operations

The WebUI includes files, terminals, desktops, logical Sessions, jobs, machine management, audit/activity and external MCP management. These share the Controller's execution environment and permissions with chat. The workspace can also be installed as a PWA from an HTTPS origin (or localhost) using the browser's Install app or Add to Home Screen action.

OpenTUI is an optional terminal interface over the same operational APIs, not a prerequisite for the WebUI. Standalone Controller executables and Docker images do not bundle the optional OpenTUI sidecar. For Python/source installations, see the [human interface guide](https://fwerkor.github.io/local-shell-mcp/guides/human-interface/) for native TUI setup.

## Runtime tools and dependencies

The Controller does not bundle every command or programming toolchain. Install the tools required by your tasks on the execution machine. The lean Docker image includes common shell utilities and tmux, but not full language toolchains, office suites, scientific Python packages or browser binaries.

Browser automation requires Playwright and a browser installed in the execution environment:

```bash
python3 -m pip install playwright
python3 -m playwright install chromium
```

For standalone Controllers using a separate Python environment, set `LOCAL_SHELL_MCP_PYTHON_BIN` to its interpreter. Python-wheel installations can use `pip install 'local-shell-mcp[browser]'`; containers may also need system libraries installed with `python -m playwright install --with-deps chromium`. See [Browser automation](https://fwerkor.github.io/local-shell-mcp/guides/browser-automation/).

### Local CLI

With a dedicated local CLI credential, scripts can call the running Controller directly, including its live Worker registry:

```bash
lsm call run_shell --json '{"command":"uname -a"}'
lsm call run_shell --json '{"command":"nvidia-smi","machine":"gpu-node"}'
```

Use `--session s_...` to associate a call with a logical Session. Use the host-only `LOCAL_SHELL_MCP_CLI_LOCAL_TOKEN` or `--token-file` with the matching Controller-side SHA-256 verifier; do not expose this credential to the agent. `--direct` supports local execution without a running Controller, but not remote Workers. See the [human interface guide](https://fwerkor.github.io/local-shell-mcp/guides/human-interface/) for credential setup.

The Worker launcher is management-only; it does not expose the Controller's `call`, TUI or WebUI. Worker credentials cannot initiate Controller tool calls.

## External MCP clients

The built-in WebUI does not require an external MCP client. External clients connect separately using LSM's `/mcp` endpoint; consult [Gemini Task / Custom Apps](https://fwerkor.github.io/local-shell-mcp/getting-started/gemini-spark/) or the [ChatGPT connector](https://fwerkor.github.io/local-shell-mcp/getting-started/chatgpt-connector/).

For full shell, filesystem, remote-worker, and Playwright tools, use ChatGPT Developer Mode or another full MCP client. ChatGPT is a client connection; choose and start a runtime first.

`session_manage` provides one durable logical task context for agent work. A Session is deliberately independent of machine and working directory: it stores the task objective, semantic progress reports, recent execution Activity, and an optional Plan. `session_id` is the only durable task identity. To continue work in another ChatGPT conversation, the user explicitly passes the existing `session_id`, and the new agent calls `session_manage(action="resume", session_id=...)`. Agents do not list or auto-select Sessions from other conversations. They should report the active `session_id` after start/resume, at meaningful progress checkpoints, and before ending a turn, while using `session_manage(action="report", session_id=...)` for semantic progress rather than copying every tool result into the summary. Ordinary tools receive the same task identity as `logical_session_id`.

When the client supports MCP Apps, `workspace_open(session_id=...)` opens the execution view for the explicitly selected Session as a floating MCP App and can expand to fullscreen. The Live Workspace is a reconnectable viewer and collaboration surface, not the owner of task state: closing it or reconnecting MCP does not discard Session progress, Activity, or its Plan. Ordinary MCP tools remain the execution API, while the app adds live operational activity, persistent terminals, file/diff inspection, jobs, remotes, audit data, and the active Session id. Clients that do not render MCP Apps continue to use the normal tool surface unchanged.

`plan_manage(session_id=...)` optionally enables **Goal mode** on that explicit Session for substantial multi-step work. An active Plan is the goal: its steps can be revised as execution changes and, while a Live Workspace is attached, the app can request continuation after 15 minutes without agent tool activity. Automatic continuation is capped at 10 continuation attempts (accepted or rejected) and resumes the same Session before continuing. Blocked, completed, and cancelled Plan statuses are never nudged; an active Plan whose steps are all completed or skipped remains eligible for cleanup continuation so a resumed agent can call `plan_manage(action="finish")`. A Session does not require a Plan.

1. Expose the server through HTTPS.
2. Keep OAuth enabled.
3. Add the MCP endpoint: `https://your-public-host.example.com/mcp`.
4. Complete the OAuth authorization flow.
5. Start with a bounded task and inspect the audit log when needed.

Read the dedicated [ChatGPT connector guide](https://fwerkor.github.io/local-shell-mcp/getting-started/chatgpt-connector/).

## DeepSeek Harness plugin

[![dsh.so install](https://www.dsh.so/badge/install/local-shell-mcp.svg)](https://www.dsh.so/artifact/local-shell-mcp)

The DSH bridge is published separately as `local-shell-mcp-dsh`. With a normal LSM HTTP/MCP service running on the same host, install the plugin into a DSH profile:

```bash
dsh plugin --profile web add local-shell-mcp-dsh
```

The bundle uses an LSM-aware Streamable HTTP bridge and keeps the complete LSM tool surface, including `remote_manage`, `remote_transfer`, browser tools, and Dynamic MCP tools. Each DSH Session receives a stable v4 logical-session identity, so its Logical Session, active run, Activity, and native **Live Workspace** view stay isolated from other DSH conversations and survive DSH-side MCP transport recreation. DSH sees model tools under the normal `mcp__lsm__*` namespace. The DSH npm package follows the same release version as LSM. Repository installs remain useful for development from a checkout.

See the [DeepSeek Harness integration guide](https://fwerkor.github.io/local-shell-mcp/clients/deepseek-harness/).

## VS Code extension runtime

Release assets include `local-shell-mcp-<version>.vsix`. The extension is a runtime launcher for the current VS Code workspace. It starts the same server, checks `/healthz`, copies the MCP URL, and copies a ready-to-paste ChatGPT setup prompt.

Basic flow:

```text
Install executable -> install VSIX -> open a workspace -> Start Server -> copy MCP URL
```

For public ChatGPT access, expose the local server through an HTTPS tunnel and set `local-shell-mcp.publicBaseUrl` in VS Code settings. Keep `local-shell-mcp.allowFullContainer` disabled for direct host usage; enable it only inside disposable containers or VMs.

## Remote workers

Remote worker mode is enabled by default. Create a one-time invite on the control server, paste the generated command on a remote machine, then use the normal tools with their optional `machine` argument. Only worker administration retains `remote_*` names.

This is intended for:

- HPC login nodes or compute nodes behind firewalls.
- NPU/GPU servers without inbound connectivity.
- Lab machines that can make outbound HTTPS requests.
- Temporary build hosts or remote test environments.

See the [remote workers guide](https://fwerkor.github.io/local-shell-mcp/guides/remote-workers/).

To move enrolled workers to another HTTPS ingress of the **same controller**, keep both origins reachable, update the controller and worker runtime, then set `LOCAL_SHELL_MCP_REMOTE_WORKER_MIGRATION_URL=https://new.example.com` on the controller. The target must be an HTTPS origin without a path. Workers validate the controller's enrolled identity, finish active tool requests and preserve their credentials and result outbox before switching. Offline workers receive the offer when they return; old runtimes must upgrade first. A failed verification leaves the old origin selected; after migration the worker can fall back to the previous origin if it is still reachable. The machine list's `info.controller_endpoint` and `info.endpoint_migration_target` report the last poll and desired origin. Keep the original ingress until all required workers have migrated. This option does not change OAuth or the public URL used for new enrollment; configure `LOCAL_SHELL_MCP_PUBLIC_BASE_URL` separately if needed. Existing long-lived connections may still depend on the original ingress until they reconnect. Remove the migration setting to stop offering new moves; this does not undo existing migrations.


## Agent Skills

Skills are discovered from project-level `.agents/skills`, LSM-managed Skills, global `~/.config/agents/skills` and bundled Skills. The Controller ships a `local-shell-mcp_dev-manual` Skill for working on LSM itself. Higher-priority sources override lower-priority Skills with the same name.

This makes the universal Skills CLI layout work directly, for example `npx skills add owner/repo --agent universal -y`. Use `skill_list` to discover installed Skills, `skill_load` to load one instruction set, and `skill_read` to read a related file by the returned Skill-relative path. Changes are detected on the next call; no per-Skill MCP tools are registered and no client reconnect is required.

See the [Agent Skills guide](https://fwerkor.github.io/local-shell-mcp/guides/skills/).

## Tool surface

The public MCP surface includes:

- Live Workspace: `workspace_open` opens the reconnectable MCP App for the current logical Session.
- Shell and jobs: `run_shell`, `run_python`, persistent `shell_*`, and tracked `job_*` tools. Use `run_shell` for Git CLI operations.
- Filesystem: `file_list`, `file_tree`, `file_glob`, `file_grep`, unified `file_read`, native-vision `image_view`, `file_write`, unified `file_edit`, `file_delete`, and `file_patch`.
- Transfer: `remote_transfer` for files or directories across controller and worker endpoints.
- Dynamic MCP: `mcp_manage`, `mcp_tool_search`, `mcp_tool_inspect`, and `mcp_tool_call`. External tools are discovered progressively and never expand LSM's own `tools/list` surface.
- Browser: persistent high-level `browser_session`, `browser_snapshot`, and `browser_act`; `browser_run_script` is the low-level Playwright escape hatch.
- Desktop GUI: `gui_list`, `gui_state`, and `gui_action` for native Linux/Windows/macOS application control with accessibility-first targeting and screenshot fallback; Native WebUI also provides a low-bandwidth WebSocket Desktop stream over the same backends without per-frame tool RPCs.
- File links: `link_create`, `link_list`, `link_revoke`.
- Remote workers: `remote_list` for discovery; `remote_manage` with `invite`, `reset`, `rename`, and `revoke` actions; normal execution tools accept optional `machine`.
- Agent Skills: `skill_list`, `skill_load`, `skill_read`.
- Sessions: `session_manage` for durable task context, progress handoff, agent-run takeover, and cross-run inheritance.
- Planning: `plan_manage` for optional Session-owned Goal mode and automatic continuation.
- Diagnostics: `environment_get` (including version information), `secret_scan`, and `audit_tail`.

Both `run_shell` and `run_python` accept `persist_on_timeout` (default `false`). Set it to
`true` to start the command as a tracked job and wait up to `timeout_s`; if it is still
running, the tool returns `timed_out: true`, `job_id`, and `job_status` without stopping
or rerunning the command. Continue with `job_tail`, `job_list`, and `job_stop`, supplying
the same `machine` for remote jobs. Opted-in calls use the job runner's combined
stdout/stderr log, including when the command finishes within the wait period.

```bash
lsm call run_shell --json '{"command":"make test","timeout_s":10,"persist_on_timeout":true}'
lsm call run_python --json '{"code":"import time; time.sleep(60)","timeout_s":10,"persist_on_timeout":true}'
```

The detailed tool reference, including purpose, inputs, returns, combinations, and notes for every tool, is available in the [docs](https://fwerkor.github.io/local-shell-mcp/reference/tools/).

## Related projects

The following independently maintained projects explore adjacent session, orchestration, and client integrations around LSM:

- [rijuyuezhu/local-shell-mcp](https://github.com/rijuyuezhu/local-shell-mcp) uses a different, execution-oriented session model that binds workspace context and related resources to explicit sessions. It has its own tool surface and release lifecycle.
- [DongYaoZe/localshell-web-supervisor](https://github.com/DongYaoZe/localshell-web-supervisor) is a local reliability and orchestration layer for browser-driven agents using Local Shell MCP. It supervises replaceable browser workers while reconciling durable LSM sessions, Goals/jobs, and actual workspace/Git state, with guarded lease, handoff, takeover, and recovery flows. It is not part of the LSM runtime or release lifecycle.
- [Krittof/gemini-web-bridge-cli](https://github.com/Krittof/gemini-web-bridge-cli) is a terminal client for Gemini Web that supports MCP connectors and recommends Local Shell MCP for local and remote tool execution.

## Star History

<a href="https://www.star-history.com/fwerkor/local-shell-mcp">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://api.star-history.com/svg?repos=fwerkor/local-shell-mcp&amp;type=Date&amp;theme=dark" />
    <source media="(prefers-color-scheme: light)" srcset="https://api.star-history.com/svg?repos=fwerkor/local-shell-mcp&amp;type=Date" />
    <img alt="Star History Chart for fwerkor/local-shell-mcp" src="https://api.star-history.com/svg?repos=fwerkor/local-shell-mcp&amp;type=Date" />
  </picture>
</a>

## Security model

This project intentionally exposes powerful tools. Treat the connected model as having control of the container or VM.

Default protections include:

- Workspace scoping to `/workspace` unless full-container mode is explicitly enabled.
- Command timeouts, output limits, and concurrency limits.
- Default command/path denylists for host-control fragments.
- Shell preflight is a best-effort efficiency guard for common recursive discovery forms (for example `Get-ChildItem -Recurse`, `find`, `rg`, and `grep -R`): it blocks recognized wide unbounded scans, bounds narrower expensive discovery, and redirects agents toward scoped file tools. It is not a shell security boundary.
- Shell subprocess environment filtering for service-side secrets.
- Dynamic stdio MCP servers inherit only a minimal OS environment plus explicitly configured per-server variables; configured environment/header values are stored in a mode-`0600` state file and redacted from tool results and Audit arguments.
- Audit logs at `/workspace/.local-shell-mcp/audit.jsonl`.
- Secret scanning helpers before commits and pushes.
- Tokenized file links with TTL/download limits and revocation.

Hard rules:

1. Do not mount `/var/run/docker.sock`.
2. Do not mount the host root filesystem.
3. Do not expose the service with `LOCAL_SHELL_MCP_AUTH_MODE=none` on a public network.
4. Do not put long-lived credentials in environment variables visible to the model.
5. Prefer single-repository deploy keys or short-lived tokens.
6. Run the service in a disposable container or VM.
7. Treat the `local-shell-mcp-credentials` Docker volume as sensitive.

For vulnerability reporting, read [SECURITY.md](SECURITY.md).

## Configuration

Use [`.env.example`](.env.example) as the configuration reference for the standard setup; for a persistent WebUI deployment, select the SQLite state backend. The [configuration reference](https://fwerkor.github.io/local-shell-mcp/reference/configuration/) documents every environment variable and the optional YAML format for advanced deployments.

Important options:

| Setting | Purpose |
|---|---|
| `LOCAL_SHELL_MCP_PUBLIC_BASE_URL` | Public HTTPS origin used by OAuth and ChatGPT. |
| `LOCAL_SHELL_MCP_AUTH_MODE` | Use `oauth` for public deployments. |
| `LOCAL_SHELL_MCP_ALLOW_FULL_CONTAINER` | Disable workspace restrictions only in disposable containers/VMs. |
| `LOCAL_SHELL_MCP_REMOTE_ENABLED` | Enable or disable remote worker control tools. |
| `LOCAL_SHELL_MCP_REMOTE_WORKER_MIGRATION_URL` | Optional HTTPS origin for enrolled worker endpoint migration (disabled by default). |
| `LOCAL_SHELL_MCP_UI_ENABLED` | Enable or disable the Controller's human interface. |
| `LOCAL_SHELL_MCP_UI_PATH` | Legacy human-interface entry and associated transport paths; default `/ui`. Chat uses the service origin. |
| `LOCAL_SHELL_MCP_STATE_BACKEND` | Controller state backend; SQLite is the runtime default and recommended for a persistent WebUI deployment. |
| `LOCAL_SHELL_MCP_SHELL_ENV_BLOCKLIST` | Environment variables removed from spawned shell processes. |
| `LOCAL_SHELL_MCP_FILE_DOWNLOAD_ENABLED` | Enable tokenized file download links. |

## Development

Install development dependencies and run checks:

```bash
python -m venv .venv
. .venv/bin/activate
pip install -e '.[dev,docs]'
ruff check .
pytest -q
mkdocs build --strict
```

Build the VS Code extension:

```bash
npm --prefix vscode-extension install
npm --prefix vscode-extension run compile
```

Contribution workflow is documented in [CONTRIBUTING.md](CONTRIBUTING.md).

## Project documents

- [Documentation site](https://fwerkor.github.io/local-shell-mcp/)
- [Contributing guide](CONTRIBUTING.md)
- [Security policy](SECURITY.md)
- [Code of conduct](CODE_OF_CONDUCT.md)
- [Support guide](SUPPORT.md)
- [OAuth setup](OAUTH_SETUP.md)
- [License](LICENSE)
