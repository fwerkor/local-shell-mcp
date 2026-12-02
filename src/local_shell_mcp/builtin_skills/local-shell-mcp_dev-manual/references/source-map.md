# Source map and architecture

All paths below are relative to the upstream repository root. Check the target revision with Git before relying on any filename. In the v6 architecture the hosted backend is Python and SQLite; the React frontend is derived from LibreChat, not a separate running LibreChat Node backend.

| Area | Start here |
| --- | --- |
| Entrypoints, config, MCP and REST | `src/local_shell_mcp/main.py`, `settings.py`, `tools.py`, `http_app.py`, `models.py`, `config_management.py` (within that package) |
| Local shell, filesystem and jobs | `shell_ops.py`, `shell_environment.py`, `fs_ops.py`, `patch_ops.py`, `jobs.py`, `session_runtime.py`, `process_utils.py` |
| Worker / remote transport | `remote.py`, `remote_worker.py`, `remote_worker_routes.py`, `remote_worker_service.py`, `remote_worker_state.py`, `remote_worker_installer.py`, `remote_worker_bootstrap.py`, `worker_compat.py`, `remote_transfer.py`, `peer_transfer.py`, `remote_terminal_*.py` |
| Auth and machine policy | `auth.py`, `oauth.py`, `webui/auth.py`, `webui/machine_permissions.py`, `webui/tool_approval.py`, `webui/approval_runtime.py` |
| Agent, conversations, generation | `webui/agent_runtime.py`, `agent_runner.py`, `agent_execution.py`, `conversation_routes.py`, `generation_routes.py`, `generations.py`, `generation_protocol.py`, `message_reducers.py` (within webui) |
| Context, prompts, compression | `webui/context_budget.py`, `context_calibration.py`, `compaction.py`, `tokenizer.py`, `prompt_snapshots.py`, `provider_errors.py` |
| Models and channels | `webui/providers.py`, `provider_profiles.py`, `provider_responses.py`, `provider_tool_protocols.py`, `provider_multimodal.py`, `model_discovery.py`, `model_metadata.py`, `model_oauth.py`, `virtual_channels.py`, `sampling.py` |
| Provider plugins (in the plugin-enabled revision) | `webui/provider_plugins/` (host.mjs, runtime.py, packages.py, accounts.py, flows.py, routes.py); `engineering/provider-plugins.md`; frontend `ProviderPluginDialog.tsx` and `ModelProviders.tsx` under Settings |
| Agent tools / external MCP | `webui/lsm_tool_registry.py`, `mcp_projection.py`, `nested_mcp.py`, `dynamic_mcp.py` (package root), `webui/tool_attachments.py` |
| State, memory, Skills | `sqlite_store.py`, `state_store.py`, `webui/storage.py`, `webui/memory*.py`, `skill_ops.py`, `agent_bridge/skills.py`, `webui/skill_runtime.py`, `webui/skill_routes.py`, `webui/skill_tree_routes.py` |
| Schedules, subagents, graph | `webui/durable_tasks.py`, `schedule_routes.py`, `event_triggers.py`, `subagents.py`, `subagent_task_host.py`, `graph_runtime.py`, `checkpoints.py` |
| Web search, browser, GUI | `search_ops.py`, `webui/web_research.py`, `browser_sessions.py`, `playwright_ops.py`, `gui/`, `desktop_stream.py`, `live_channel*.py` |
| Hosted WebUI frontend | `ui/workspace/client/src/` (components, hooks, data-provider, locales); shared types and API client in `ui/workspace/packages/`; `webui/frontend.py` serves built assets |
| Terminal / other interfaces | `ui/src/`, `tui_runtime.py`, `human_ui.py`, `ui_static/`, `vscode-extension/`, `dsh/` |
| Deployment, packaging and CI | `pyproject.toml`, `hatch_build.py`, `Dockerfile`, `docker-compose.yml`, `npm/`, `snap/`, `scripts/`, `.github/workflows/` |
| Tests and documentation | `tests/`, `docs/guides/`, `docs/reference/`, `engineering/`, `ui/workspace/API_CONTRACT.md`, `ui/workspace/PORTING_MAP.md` |

Unqualified Python filenames in the table belong to the package or the webui subdirectory indicated in that row.

## Data flow

- External MCP: client → controller MCP tool registration → validation and permissions → local operation or remote Worker dispatch → bounded result / audit. The Worker connects outbound to the controller; it is not a second hosted chat backend.
- Hosted chat: React client → authenticated Python web routes → generation / agent runtime → selected provider adapter → streamed events and tool-call handling → conversation persistence → client reducers. Investigate both the raw upstream response and normalized event sequence when behavior differs across protocols.
- Remote operation: controller resolves machine identity, availability and policy → Worker request/response or live stream → operation result. Distinguish heartbeat connectivity from the health of a command, job or terminal.
- Persistent state: use repository APIs and migrations, not ad hoc SQL from route handlers. Inspect the schema at the checked-out revision. SQLite concurrency, transaction boundaries and generation event lifecycle matter; never assume an in-memory cache is the source of truth.
- Skills: `skill_ops.py` merges roots in priority order; `agent_bridge/skills.py` validates/scans/loads files; `webui/skill_runtime.py` applies owner and agent selection and builds the catalog. A Skill is data, not a new MCP tool.

Use `git ls-files` and `rg` to find symbols and callers; locate tests by behavior as well as module names. Do not assume this map is exhaustive.
