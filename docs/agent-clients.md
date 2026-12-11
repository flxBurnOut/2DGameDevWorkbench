# Agent 客户端接入

Codex、Antigravity、OpenCode 和 WorkBuddy 通过同一个 `2d-game-workbench` 服务使用 Forge。各客户端共用[对话指南](../workbench/conversation-guide.md)、工具和任务记录。浏览器展示由各自宿主处理。

## 快速导航

| 需求 | 文档 |
| --- | --- |
| 按任务选入口 | [工作台文档入口](README.md) |
| 人物与物件共同完成一次动作 | [交互事件指南](../workbench/guides/interaction-event.md) |
| 资产制作与交付流程 | [资产制作 Skill](../.agents/skills/2d-game-workbench/SKILL.md) |
| Godot 资源与代码接入 | [游戏工程 Skill](../.agents/skills/forge-game-engineering/SKILL.md) |
| 工具清单、任务状态与分页读取 | [工具与任务语义](agent-client-tools.md) |
| WorkBuddy 首次开页与页面跟随 | [预览与页面跟随](agent-preview-follow.md) |
| 客户端行为验收场景 | [客户端验收](agent-client-validation.md) |
| 底层接口与字段契约 | [连接器契约](connector-contract.md) |
| 安装启动与服务排错 | [操作手册](operations-manual.md) |

## MCP 配置

在已[安装依赖](../README.md#开始使用)的仓库根目录执行所在客户端的一条命令。默认只打印配置，适合检查或合并到现有配置。

```powershell
node scripts/agent-mcp-config.mjs codex
node scripts/agent-mcp-config.mjs antigravity
node scripts/agent-mcp-config.mjs opencode
```

首次配置且目标文件不存在时，在对应命令末尾加 `--write`。也可以执行 `npm run mcp:config -- codex --write`、`npm run mcp:config -- antigravity --write` 或 `npm run mcp:config -- opencode --write`。脚本使用本机 Node、服务脚本与仓库根目录的绝对路径。它只新建项目配置，遇到已有文件会停止。保留其他服务器和原有审批策略，只合并 Forge 条目。迁移仓库或升级 Node 后核对路径。

这些本地项目配置只在本机保存。模型密钥留在 Forge 服务端，配置中无需添加。不要为了解决工具不可见而关闭宿主审批。支持相对工作目录的其他客户端可参考 [STDIO 配置](../.mcp.json)，请将工作目录设为仓库根。手动启动 `npm run workbench:mcp` 后等待协议消息是正常行为。

### Codex

1. 在受信任的仓库中使用 `.codex/config.toml`，服务器表名为 `[mcp_servers."2d-game-workbench"]`。已有用户级同名配置时核对生效的工作目录和启用状态。见 [Codex MCP 配置](https://developers.openai.com/codex/mcp/)。
2. 在项目根运行 `codex mcp get 2d-game-workbench` 检查生效配置。在 CLI 用 `/mcp` 查看工具。桌面端更新配置后重新连接该服务，按需新开对话刷新工具列表。

### Antigravity

1. IDE 和 CLI 支持项目级 `.agents/mcp_config.json`，条目在 `mcpServers` 下。IDE 可从 `MCP Servers → Manage MCP Servers → View raw config` 查看配置，CLI 用 `/mcp` 查看连接。见 [Antigravity MCP 配置](https://antigravity.google/docs/mcp/)。
2. 在 Antigravity App 中打开 `Customizations → Installed → MCP Servers`，用 `Copy Config File Path` 确认当前实际读取的文件。若项目条目未加载，将生成的 `2d-game-workbench` 条目合并到该文件的 `mcpServers`，避免同名重复注册。对该服务执行 `Restart`。

### OpenCode

1. OpenCode V2 支持项目级 `.opencode/opencode.json`（与根目录 `opencode.json(c)` 合并时优先级更高），条目位于 `mcp.servers["2d-game-workbench"]`，采用 `type: "local"`、`protocol: "legacy"`，并通过 `environment.FORGE_MCP_HOST = "opencode"` 启用按需预览与原生图片块返回。OpenCode V2 默认启用 Code Mode（`codemode: true`），如需在原生工具列表中直接暴露工具，可在该服务器条目中设置 `"codemode": false`。见 [OpenCode MCP 配置](https://opencode.ai/docs/mcp-servers)。
2. 配置保存后 OpenCode 会自动热重载（无需重启；必要时在对话中运行 `/reload`）。在项目根运行 `opencode mcp list` 或在界面执行 `/mcps` 确认状态为 `connected`。

### 验证连接与工具

在客户端中直接调用以下只读工具，区分宿主挂载、服务兼容性和实际页面到达。**无需提交任何生成请求。**

| 步骤 | 应观察到的结果 |
| --- | --- |
| `workbench_get_environment({})` | 项目配置下的 Codex / Antigravity / OpenCode 返回 `mcp.host` 和 `mcp.version`。检查 `pipeline.online`、`pipeline.capabilities.interactionEvent.compatible`。`keyConfigured` 仅指 PixelLab |
| `workbench_list_capabilities({})` 和 `workbench_get_guidance({"topic":"interaction-event"})` | 列表包含交互事件，能读到冻结、授权、恢复与交付说明 |
| `workbench_interaction_event({"operation":"list"})` | 返回 `items` 和 `offline`。空列表也可说明入口可用，不能证明模型已开通 |

如果只有部分工具可用，检查客户端允许或禁用的工具列表、是否仍连接旧进程，再按[验收场景](agent-client-validation.md)复查。CLI 后备成功只能证明运行时可用。Codex、Antigravity 和 OpenCode 支持无页面工作，按需[显示指定事件](agent-preview-follow.md)。

### WorkBuddy 识别与重信任

可在配置中为本 server 添加 `env: {"FORGE_MCP_HOST":"workbuddy"}`（初始化 `clientInfo.name` 含 WorkBuddy/CodeBuddy 时也会自动识别）。仅连接 MCP 不会开页，首次对话开页规则见[预览协议](agent-preview-follow.md)。

修改命令、参数或环境变量名称会变更宿主信任指纹；若配置存在但原生工具未挂载，按以下三步处理：
1. 在宿主连接器管理中找到 `2d-game-workbench`，核对新命令后重新点击“信任 / 信任并启用”；
2. 重新连接该 server 并新建或刷新对话；
3. 在对话中直接调用原生 `workbench_get_environment` 确认挂载成功（不要手改宿主内部审批文件）。

## 按需读取指导

- `workbench_list_capabilities` 返回简短 `conversationGuidance` 与主题索引；
- `workbench_get_guidance({topic})` 按 `manifest.json` 中登记的 `agentAssets.guidanceTopics` 返回对应正文（省略 `topic` 返回概览，拒绝任意路径）；
- CLI `npm run workbench -- agent guidance --json` 与 HTTP `POST /v1/agent/guidance` 共用同一入口，只读且不创建任务。

## CLI 后备

客户端无法加载 MCP 时，在仓库根目录通过 CLI 调用同一运行时：

```powershell
npm run workbench -- list --json
node scripts/workbench.mjs agent guidance --input-json '{"topic":"interaction-event"}' --json
node scripts/workbench.mjs agent interaction-event --input-json '{"operation":"list"}' --json
npm run workbench -- agent interactable-template --input-json '{"kind":"toggle","name":"门"}' --json
npm run workbench -- describe interactable-editor --json
npm run workbench -- run interactable-editor --input examples/requests/interactable-export.json --json
npm run workbench -- status <task-id> --json
```

共享交互物工程可用 `npm run workbench -- agent documents --json` 发现，并用 `agent document-get|document-create|document-save|document-apply|document-restore|document-validate|document-simulate|document-adopt-image|document-motion-bindings` 配合 `--input <json-file>` 操作（经由 Runtime Bridge 执行，Bridge 离线时报错退出）。

关于 Browser WebMCP 页面级工具以及本地回环与远端托管的网络边界，见[系统架构](architecture.md#1-服务拓扑与调用边界)。

若终端会改写 JSON 引号，可把参数对象存成临时 JSON 文件，使用 `--input 文件名.json` 代替 `--input-json`。MCP 专用的展示选项不传给 CLI。

## 常见问题排查

| 现象 | 检查项 |
| --- | --- |
| 客户端看不到 server | 确认项目已信任、工作目录为仓库根、Node 版本符合要求，并重载配置 |
| 工具列表为空或过旧 | 运行 `npm run workbench -- doctor --json` 后重启 MCP server |
| 返回 `awaiting_configuration` | 按任务提示配置所需环境变量或凭据 |
| 序列帧任务长期 `running` | 用 `get`/`status` 查原 job，检查 `http://127.0.0.1:7860` 健康状态 |
| Web 看不到 Agent 任务 | 确认 Runtime Bridge 在 `127.0.0.1:8790` 运行，核对 `WORKBENCH_RUNTIME_URL` |
| 托管页面连不上本机任务 | 属正常网络边界；远程使用需部署带认证与 TLS 的远端 runtime |
| 产物路径缺失 | 将任务视为未完成或失败，查看 `result.json` 与适配器报错 |
