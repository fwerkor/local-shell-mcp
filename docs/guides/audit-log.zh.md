<!-- i18n-source-sha256: 25bb55459e83ee02b923876bad8d288c7a2055c4474f2098d58ce1e4a5e72605 -->
# 审计日志

`local-shell-mcp` 会写入结构化审计记录，帮助还原已连接客户端做过什么。

默认路径：

```text
/workspace/.local-shell-mcp/audit.jsonl
```

## 记录内容

审计记录覆盖这些事件：

- 工具调用开始和结束。
- 命令执行元数据。
- 超时和已处理错误。
- 远程 worker 注册和任务活动。
- 文件链接创建和撤销。
- 适用时的认证相关事件。

服务能识别的敏感参数会被脱敏。

## 读取日志

使用 MCP 工具：

```text
audit_tail
```

也可以直接查看：

```bash
tail -n 100 /workspace/.local-shell-mcp/audit.jsonl
```

## 运维用途

审计日志主要用于：

- 复查修改文件的命令。
- 检查是否使用过远程 worker。
- 调试意外失败。
- 发现文件链接的意外暴露。
- 在公开部署配置错误后支持事件响应。

## 保留策略

活动 `audit.jsonl` 默认受 `LOCAL_SHELL_MCP_MAX_AUDIT_LOG_BYTES` 限制为 20 MB。执行保留维护时，旧记录会移动到 `audit-archive/*.jsonl.zst` 的自包含 Zstandard 归档，而不是直接丢弃；外置的大型 audit payload 也会先写入归档。

压缩归档由 `LOCAL_SHELL_MCP_MAX_AUDIT_ARCHIVE_BYTES` 单独限制，默认 1 GB；超过后优先删除最旧归档。将其设为 `0` 可禁用长期压缩保留。Web UI、Activity/Audit 查询和 `audit_tail` 只读取活动热日志。压缩归档仅作为保留或导出的冷存储，普通 UI 查询不会自动解压归档。

## 限制

审计日志不是沙箱。它能提升可追踪性，但不能阻止已连接模型在配置权限范围内执行操作。
