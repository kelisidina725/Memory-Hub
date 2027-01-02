# memory-hub

跨 Agent 的共享记忆与任务交接服务（Claude Desktop / OpenCode / WorkBuddy / 夸克 Agent / DeepSeek Harness 共用；豆包 Agent 仅会话监听）。

## 组成

| 文件 | 作用 |
|---|---|
| `hub.py` | 存储与业务逻辑（SQLite：topics / items / handoffs / events / pending_merges / read_events / tidy_runs） |
| `kernel.py` | 常驻内核：127.0.0.1:47811 HTTP API + 面板；token 在 `config.json`；单实例锁（Windows 命名互斥 `Local\memory-hub-kernel-<port>`，重复启动直接退出）；整理前对 `hub.db` 做快照，中断或异常退出遗留快照时自动回滚 |
| `mcp_stdio.py` | MCP stdio 薄壳（7 个工具），内核未运行时自动拉起 |
| `panel.html` | 本地面板（整合记录 / 读取记录 / 交接卡 / Agent 接入）；记忆库支持多选删除，交接卡支持多选标记完成，会话按 Agent → 文件夹层级（无文件夹归入「默认」）展示并支持多选真实删除 |
| `agents.py` | Agent 接入托管：检测五端（WorkBuddy / OpenCode / Claude Desktop / 夸克 Agent / DeepSeek Harness）、写入 MCP 条目与带标记的指令块、可移除还原；首次运行自动生成 `agents.json`（本机路径，不入库） |
| `import_magpie.py` | 导入 magpie 记忆到本库：优先当前 memorysql 的 `memorysql/memory.db`（active 且未删除），其次旧版 `memory/index.json`；逐条走 `memory_save` 自动去重，可反复执行；`--db` / `--index` 可指定路径。面板「高级设置 → 从 magpie 导入记忆」/ `POST /api/panel/import_magpie` 同逻辑 |
| `ai_tidy.py` / `ai_merge_topics.py` | 语义主题归组与主题合并（模型由 `llm.py` 解析，可手动或定时触发） |
| `ai_distill.py` | 从对话和已有记忆文件提炼记忆（移植 magpie distill）：读取已结束会话与 WorkBuddy/Claude/OpenCode 记忆文件，模型提炼值得记住的条目，用户原话校验，写入走 `memory_save` 自动去重，处理进度记 `distill_sources`；3 并发调用模型（写库主线程串行），429/5xx/超时等自动重试（最多 2 次，退避 1s→2s，遵守 `Retry-After`）、首次限流降级为单并发、连续 3 个来源重试耗尽则熔断停止派发（未处理来源下轮重试），整批总时长上限 15 分钟（`MEMORY_HUB_DISTILL_BUDGET` 可覆盖） |
| `ai_dream.py` | 整理记忆（移植 magpie dream）：模型合并同义记忆为新条目、归档过时记忆，个人信息与整理期间改动过的条目跳过，可撤销 |
| `sessions.py` | 提炼用的只读来源读取：六端会话文件/库解析为对话文本（安静 ≥30 分钟且已收尾），以及已有记忆文件（WorkBuddy 用户画像与工作区 `.workbuddy/memory/*.md`、Claude/OpenCode 指令与记忆文件） |
| `llm.py` | 模型目录：从 magpie 导入供应商与可用模型到 `providers.json` 快照，另支持面板手动添加自定义供应商（`custom_providers.json`，含协议/Base URL/Key/模型，可向上游 `/models` 拉取模型）；magpie 供应商经 magpie 本地网关 `/v1/chat/completions` 调用（网关不可用时对带 `chat` 地址的供应商回退直连），自定义供应商直连自身端点（`chat` 或 `anthropic`）；空=自动（deepseek 下第一个模型，其次首个可用供应商）；调用失败统一抛出 `ChatError`，带 `status` / `retryable` / `retry_after`（429、5xx、408/425、超时与连接类错误可重试，解析 `Retry-After` 秒数或 HTTP 日期） |
| `watcher.py` | 六端来源会话监听：WorkBuddy（`~/.workbuddy/projects/**/*.jsonl`）、OpenCode（`~/.local/share/opencode/opencode.db` 只读）、Claude 本地会话（`~/.claude/projects/**/*.jsonl`）、夸克 Agent（`~/AppData/Local/Quark/User Data/quark-agent/*/projects/*/sessions/*/thread-events.jsonl`）、豆包 Agent（`~/AppData/Local/Doubao/User Data/Default/.doubao/agent_mode/workspace/.sessions/*/agents/*/system/trajectory.jsonl`）、DeepSeek Harness（`~/.dsh/sessions/*/session-*/session.v4.jsonl.zstd`，需 `pyzstd`）；全部只读扫描、默认不自动导出，中断/疑似中断会话在面板手动导出交接卡（返回导出文件路径），另支持历史会话导出、生成接续包、AI 完善 |
| `app.py` | 统一入口：默认=原生窗口+托盘；`--tray` 静默默认；`--kernel` 内核；`--mcp` MCP 薄壳；`--job <script>` 跑整理脚本 |
| `memory-hub.exe` | 统一 exe（窗口/托盘/内核/MCP stdio，按启动参数区分；五端 MCP 配置都指向 `memory-hub.exe --mcp`，二进制不入库） |
| `paths.py` / `autostart.py` | 路径兼容（源码 / frozen）；`clean_env()` 为自启子进程剥离 PyInstaller 的 `_PYI_*`/`_MEIPASS2` 并设置 `PYINSTALLER_RESET_ENVIRONMENT=1`，避免子进程复用父进程 `_MEI` 解压目录导致退出时删目录失败弹窗；开机自启开关（HKCU Run，可随时关） |
| `version.py` | 版本号单一来源（`/api/status`、MCP `serverInfo`、更新比较共用） |
| `updater.py` | 应用内更新：检测 GitHub Releases（API 限流时回退 Atom feed）、镜像优先后台下载 + SHA-256 校验、生成 PowerShell 替换脚本（等进程退出 → 替换 exe → 删下载包与旧 exe 备份 → 重启）、启动清理与待安装包恢复 |
| `build_exe.py` | 重新打包：`python build_exe.py`；构建后生成 `dist/SHA256SUMS.txt`（发布资产之一），中间文件与 spec 放 `build/` |
| `start_kernel.vbs` | 旧版内核启动脚本（自启已改注册表 exe，保留仅兼容） |

数据：`data/hub.db`；导出：`exports/`（交接卡 md、会话摘录）；监听状态：`watcher_state.json`；模型目录快照：`providers.json`（由 magpie 导入，不含 key）；自定义供应商：`custom_providers.json`（含本地填写的 key，仅存本机）；日志：`logs/kernel.log`；配置：`config.json`（port + token + tidy + watch + update）；更新暂存：`updates/`（下载完成后保留至重启安装，安装脚本会删除）。以上本机运行数据与私有配置一律不入库（见 `.gitignore`）。

## MCP 工具

`context_brief`（开工/接手一次拉全：交接卡 + 主题记忆 + 最近活动，写读取回执）、
`handoff_save` / `handoff_load`（六段式交接卡）、
`memory_search` / `memory_save`（按主题归组，自动查重）、
`memory_events`（整合记录）、`memory_tidy`（手动整理）。

## 接入位置

五端统一由 `agents.py` 写入（见下节「Agent 接入托管」），配置在 `agents.json`（每端的路径、启用开关、指令注入方式）：

- WorkBuddy：MCP 写在 `~\.workbuddy\mcp.json`；指令以托管块写在 `app-config.json` 的 `personalization.customPrompt`
- OpenCode：MCP 写在 `~\.config\opencode\opencode.json`；指令以托管块追加在 `~\.config\opencode\AGENTS.md`
- Claude Desktop：MCP 写在 `~\AppData\Roaming\Claude\claude_desktop_config.json`；指令无文件入口，经 MCP initialize 的 `instructions` 下发
- 夸克 Agent：MCP 写在 `~\AppData\Local\Quark\User Data\quark-agent\<account>\mcp.json` 与镜像 `~\.quark-agent\mcp.json`（`{"mcpServers":{"memory-hub":{"command":"...memory-hub.exe","args":["--mcp"],"env":{"MEMORY_HUB_AGENT":"quark"}}}}`）；指令经 MCP initialize 的 `instructions` 下发，重启夸克后生效
- DeepSeek Harness（dsh）：MCP 以 `- insert:`（`id: mcp-memory-hub`，`@deepseek-ai/dsh-mcp-client`，`serverName: memory-hub`，`transport: stdio`，`command: "...memory-hub.exe"`，`args: ["--mcp"]`）写在 `$DSH_HOME/profiles/desktop/cordis.patch.yml` 与镜像 `$DSH_HOME/profiles/web/cordis.patch.yml`（默认 `~\.dsh\profiles\...`），env 含 `MEMORY_HUB_AGENT=dsh`；指令经 MCP initialize 下发，重启 dsh 后生效

另外 `~\.workbuddy\skills\memory-hub\SKILL.md` 仍保留（WorkBuddy 关键词触发用，不属于托管块）。

## Agent 接入托管（类 magpie 注入）

```bash
cd <项目目录>
python agents.py status        # 五端检测 / MCP / 指令块状态（只读）
python agents.py sync          # 写入或更新（幂等，写前自动备份到 backups\）
python agents.py sync --agent workbuddy
python agents.py remove        # 移除 memory-hub 的 MCP 条目与指令块
```

- 托管标记：`<!-- memory-hub:begin · 由 memory-hub 托管，sync 会覆盖 -->` … `<!-- memory-hub:end -->`；只替换自己那段，其它内容（含 magpie 的托管块）不动
- `agents.json`：顶层 `mcp_exe`（默认同目录 `memory-hub.exe`，旧 `memory-hub-mcp.exe` 自动迁移）；每端的 `detect` / `mcp`（`mcpServers`、`opencode`、`quark-mcp` 或 `dsh-patch` 四种写法，`mirror_paths` 可同步多个配置文件，exe 模式统一带 `args: ["--mcp"]`，OpenCode 写在 `command` 数组里）/ `instructions`（`markdown-block`、`customPrompt`、`none`）/ `enabled`；身份 `MEMORY_HUB_AGENT` 自动写入每端 MCP 条目的 env
- 路径覆盖（多机 / 非标准安装）：`agents.json` 中的路径字段支持 `~`、`$VAR` / `${VAR}`、`%VAR%` 模板，读取时展开；默认路径可用环境变量覆盖：`WORKBUDDY_HOME`、`OPENCODE_CONFIG_DIR` / `OPENCODE_CONFIG`、`CLAUDE_DESKTOP_CONFIG`、`QUARK_AGENT_HOME`、`DSH_HOME`、`XDG_CONFIG_HOME`、`APPDATA`、`LOCALAPPDATA`、`MAGPIE_HOME`；会话监听另支持 `WORKBUDDY_PROJECTS_DIR`、`OPENCODE_DB`、`CLAUDE_PROJECTS_DIR`、`DOUBAO_SESSIONS_DIR`。`python` 默认取当前解释器，可在 `agents.json` 中覆盖
- `mcp_stdio.py`：未设 `MEMORY_HUB_AGENT` 时用 MCP initialize 的 `clientInfo.name` 兜底作 Agent 身份（小写、空格转连字符）
- 面板：「Agent 接入」区一键「同步五端」与状态表；接口 `GET /api/panel/agents_config`、`POST /api/panel/agents_sync`（`{"action":"sync"|"remove","agent":"可选"}`）
- 改完配置需重启对应客户端才生效

## 日常使用

- 启动面板：双击 `memory-hub.exe`（原生窗口，pywebview 加载内嵌面板；数据/配置/日志仍在同目录）
- 关窗口：隐藏到系统托盘（托盘菜单：显示面板 / 开机自启开关 / 退出）
- 面板地址：http://127.0.0.1:47811/ （浏览器也能开）
- 内核：`memory-hub.exe --kernel`（由 exe 自动拉起）；MCP 调用未连上内核时会自动拉起
- 开机自启：面板「设置」区开关，或托盘菜单；写入 `HKCU\Software\Microsoft\Windows\CurrentVersion\Run\memory-hub`（旧 Startup vbs 已移除）
- 定时 AI 记忆整理：面板「设置」区（默认关闭）。开关 + 每几小时 + 供应商/模型下拉 + 「现在整理」按钮 + 「从 magpie 导入」按钮；配置存在 `config.json` 的 `tidy`（`on` / `model` / `every_hours` / `since` / `last` / `last_try` / `last_result` / `last_error`）。内核每分钟 tick 一次，过了设定间隔且当天尚未成功、开启时间早于该时间点、距上次尝试 ≥30 分钟才触发；失败只记 `last_try`/`last_error`，冷却后重试。首页只有一个「整理记忆」按钮，与设置页「现在整理」走同一后台流水线；首页点「整理记忆」先弹出范围选项「扫描最近 7 天的对话 / 扫描全部历史对话」（`POST /api/panel/ai_tidy {"days": 7|0}`），随后依次跑 对话与记忆文件提炼 → 本地去重 → AI 归组 → 主题合并 → 整理记忆（`ai_distill.py` → `memory_tidy` → `ai_tidy.py` → `ai_merge_topics.py` → `ai_dream.py`；提炼最多每轮 20 段对话，其余下次继续）；整理进行中面板显示已用时长与预计时长（悬停看本次预计的会话数/文件数/记忆条数与耗时），可随时「中断整理」，中断后自动将数据库回滚到本次整理前的快照；设置页不再展示「监听细节」
- 供应商与模型：点「从 magpie 导入」→ `POST /api/settings/models_import` 读取 `~/.config/magpie/providers.json`（未 `off` 且有 key 的供应商）+ magpie 网关 `GET /v1/models`（各供应商实际可用模型与显示名），写入 `memory-hub/providers.json` 快照（只含 id/名称/端点/模型列表，不复制 API key）；面板按供应商→模型两级联动选择，保存值为 `provider/model`，留空=自动
- 模型调用：优先走 magpie 本地网关 `http://<gateway.json addr>/v1/chat/completions`（OpenAI 兼容，`model` 传完整 `provider/model`，可覆盖只支持 Anthropic `/v1/messages` 的供应商，并沿用 magpie 的路由与限流）；网关连接失败且供应商带 `chat` 地址时回退直连（key 实时取自 magpie `providers.json`）。若网关未启动，Anthropic-only 供应商会明确报错
- 自定义供应商：面板「设置」区展开「自定义供应商（手动填写 + 拉取模型）」，填写名称、协议（OpenAI 兼容 = `{Base URL}/chat/completions`；Anthropic = `{Base URL}/v1/messages`）、Base URL、API Key（可留空，本地服务用）后点「拉取模型」：沿用 magpie 逻辑请求上游模型列表（OpenAI 兼容试 `Bearer`、`/models` 与 `/v1/models`；Anthropic 试 `x-api-key` + `anthropic-version` 及 `Bearer`），结果填入模型列表文本框可删减，再「保存供应商」。保存后立即出现在供应商/模型下拉里（标「自定义」），模型调用直连该供应商、不经过 magpie；列表支持编辑（Key 留空保持不变）与删除（删除后若当前所选模型失效会自动回退为「自动」）。自定义配置独立于 magpie 导入快照，重新导入 magpie 不会覆盖
- 五端 MCP 配置已指向 `memory-hub.exe --mcp`（不再依赖 WorkBuddy 的 python 路径）
- 查状态：`GET /api/status`（带 `x-hub-token` 头）；设置：`GET /api/settings`（`tidy.providers` 为供应商及模型树，`tidy.catalog` 为导入信息，`tidy.custom` 为自定义供应商列表，key 仅返回掩码）、`POST /api/settings/autostart {"enabled":true|false}`、`POST /api/settings/tidy {"on":true|false,"hour":0-23,"model":"provider/model"|""}`、`POST /api/settings/models_import {}`（重新导入 magpie 供应商与模型）
- 自定义供应商接口：`POST /api/settings/providers/fetch_models {"api":"chat"|"anthropic","base_url":"...","key":"...","id":"可选，编辑时复用已存 key"}` 返回 `{"models":[...],"endpoint":"..."}`；`POST /api/settings/providers/save {"id":"编辑时传","name":"...","api":"chat"|"anthropic","base_url":"...","key":"...","models":["m1"]|"每行一个"}`；`POST /api/settings/providers/delete {"id":"..."}`
- 会话监听（五端来源，其中四端另有 MCP 接入）：面板「设置」区开关（默认开）+ 「允许额度类中断自动出交接卡」（默认关，不自动导出）；配置存在 `config.json` 的 `watch`（`on` / `auto_handoff` 默认 false / `interval` 默认 30 秒）。内核后台线程轮询五类来源：
  - WorkBuddy：`~/.workbuddy/projects/**/*.jsonl` 增量读取；自动触发条件为 `acp-terminal-state` 的 `stopReason=error` 且 `error.code` 为 `usage_limit_exceeded` 等额度类错误。
  - OpenCode：只读连接 `~/.local/share/opencode/opencode.db`（WAL 安全）；自动触发条件为 `idle` 消息 `outcome=failed` 且 `error.type` 为 `provider.free-limit` 等额度类错误（含 `status=429`）；`interrupted` 只标疑似。正文与工具调用取自 `session_part`（text/tool），目标取 `session_v2.directory`。
  - 夸克：`~/AppData/Local/Quark/User Data/quark-agent/<account>/projects/*/sessions/*/thread-events.jsonl` 增量读取；`turn_completed` 的 `status=error/failed/interrupted/cancelled` 视为终态（`uiErrorCode` 如 `PROVIDER_ERROR` 作为原因），后续真实用户消息/助手输出/工具调用视为恢复；历史错误会话列在「会话监听」，需手动导出。
  - Claude：`~/.claude/projects/**/*.jsonl` 增量读取（跳过 sidechain，忽略 `isMeta` 本地命令记录；字符串与数组型 user 消息都解析）；`system/api_error` 仅在重试耗尽（`retryAttempt >= maxRetries`）或出现合成错误消息（`isApiErrorMessage` / `model=<synthetic>`）时判为终态，消息尾部匹配 429 / rate limit / quota 等额度类才自动出卡，中间重试不误报；错误后有真实活动（助手输出、工具调用/结果、用户新消息）视为已恢复；`[Request interrupted by user]` 结尾标疑似取消（无错误时也识别）。普通聊天窗口的对话在服务端，本地无法覆盖。
  - 豆包 Agent：`~/AppData/Local/Doubao/User Data/Default/.doubao/agent_mode/workspace/.sessions/*/agents/*/system/trajectory.jsonl` 只读增量读取；轨迹无显式终态字段，仅按工具输出错误（如 `DEADLINE_EXCEEDED`、`APPEND_FILE_FAILED`、退出码非 0、429/额度类）、未返回结果的工具调用与 10 分钟无进展判定「疑似中断」，后续真实助手输出或用户消息视为恢复；用户目标优先取轨迹中的 user 消息，缺失时回退同目录 `assignment.md`；豆包永不自动导出，只列候选供手动导出。豆包 MCP 官方插件协议仅支持远程 `streamable-http`/`sse` 且禁止 `localhost`/`127.0.0.1` 与临时隧道，本机也无用户级 `mcp.json`（连接器由云端下发 `connector_id`），故不接入本地 MCP；普通聊天窗口会话在云端，本地无法覆盖。
  - 默认不自动出卡：中断会话只标记为「疑似中断 · 待导出」并列出；仅在手动勾选「允许额度类中断自动出交接卡」后，才把启用时间点（`watcher_state.json` 的 `since`）之后的新额度类中断自动导出；各来源已有会话只列在「会话监听」（`history`），需手动点「导出交接卡」。
  - 疑似中断（`internal_error`、`cancelled`、`interrupted`、10 分钟无进展）不自动出卡，等手动导出。
  - 自动卡带 `source=auto` 与 `session_id`，不顶替人工交接卡，`context_brief` 用 `handoff`（人工优先）+ `handoff_auto` 两个字段返回；同一会话重复中断只更新同一张卡。
  - 导出：`exports/session-<agent>-<id8>.md` 存会话摘录；`POST /api/handoff_export_md {"id":N}` 生成 `exports/handoff-N.md`；`GET /api/handoff_brief?id=N` 返回可直接粘贴的接续包文本；`POST /api/sessions/ai {"handoff_id":N}` 用当前所选模型补全六段（默认手动触发）。手动导出后消息会显示完整导出路径，并附「打开所在文件夹」链接；会话监听区有「打开导出文件夹」按钮，已导出会话行也有「打开文件夹」按钮。`POST /api/open_folder {"path":"..."}`（留空 = 打开 `exports`）用资源管理器打开并选中对应文件，仅允许 memory-hub 目录内路径。
  - 接口：`GET /api/sessions`、`POST /api/sessions/scan`、`POST /api/sessions/export {"session_id":"...","no_md":true}`（`no_md=true` 供面板「复制交接卡」使用：生成交接卡并返回 id，不写会话摘录 md；默认写 `path` 导出文件路径）、`POST /api/sessions/delete {"session_ids":["agent:sid",...],"mode":"local"|"origin"}`（`local` = 仅删软件内记录并记入忽略名单防重扫；`origin` = 连同原 Agent 会话一起删，默认）、`POST /api/settings/watch {"on":bool,"auto_handoff":bool}`、`POST /api/open_folder {"path":"..."}`
  - 面板会话页参照 magpie：左侧按 Agent 分类（WorkBuddy / OpenCode / Claude / 夸克 / 豆包 / DeepSeek Harness），右侧按该 Agent 的文件夹层级树展示，会话挂在所属文件夹下，无文件夹的归入「默认」；支持多选后批量删除，点击删除弹出二选一弹窗：**仅删除软件内的会话**（只移除 `watcher_state.json` 记录并加入 `ignored` 忽略名单，原 Agent 会话不动）或**同时删除原助手的会话**（`origin`：WorkBuddy / Claude 删对应 `.jsonl`；夸克删会话目录；豆包删 agent 会话目录；OpenCode 删 `opencode.db` 中该会话及消息/分段；dsh 删会话目录），后者不可恢复
  - 记忆库：已移除归类筛选侧栏；记忆条目支持多选删除，`POST /api/panel/items_delete {"ids":[...]}` 会把条目标记为 `deleted`（不再检索/展示）、拒绝相关待确认合并并退休空主题
  - 交接卡：支持多选后批量「标记所选完成」，`POST /api/panel/handoff_status_many {"ids":[...],"status":"done"}`

## 自动更新（无需安装包）

- 更新源：GitHub Releases（`kelisidina725/Memory-Hub`，tag `vX.Y.Z`，资产 `memory-hub.exe`、`SHA256SUMS.txt`）。检测优先 GitHub API（`/releases/latest`），限流或不可用时回退 Release Atom feed + `SHA256SUMS.txt`。下载按镜像优先链逐个尝试（默认 `ghfast.top` → `gh-proxy.com` → `ghproxy.net` → 直连 GitHub），源失败、大小不符或校验不一致会自动换下一个源；每个资产必须通过 SHA-256 校验（优先 API `digest`，其次 `SHA256SUMS.txt`）。
- 流程：内核启动约 60 秒后自动检测一次，之后每 15 分钟检查是否已到 24 小时周期；发现新版在后台线程下载到 `updates/vX.Y.Z/`（写入进度、不影响前台），完成后写 `manifest.json` 并进入 `ready`；面板弹窗提醒（稍后 / 立即重启更新），窗口隐藏时由托盘气泡提醒。点「立即重启更新」后内核生成 `%TEMP%\memory-hub-update-*.ps1` 并退出，脚本等待进程退出、结束残留的 `memory-hub`（含旧版 `memory-hub-mcp`）、替换 exe、**删除下载的更新包与 `.old` 旧 exe 备份**，再启动新版 `memory-hub.exe`；替换失败自动用 `.old` 回滚并保留更新包。内核下一次启动会清理残留 `.old`、过期暂存目录，并恢复尚未安装的 `ready` 包。
- 配置：`config.json` 的 `update`（`auto` 默认 true；`last_check`；`mirrors` 自定义镜像前缀列表，支持 `{url}` 占位）。源码运行（未打包）时只检测与提示，不执行替换。
- 接口：`GET /api/update/state`、`POST /api/update/check`、`POST /api/update/download`、`POST /api/update/apply`、`POST /api/settings/update {"auto":bool,"mirrors":[...]}`；`GET /api/settings` 增加 `update`。
- 面板：设置页「软件更新」卡片显示当前版本、自动检测开关、状态/下载进度（百分比、已下载/总量、速度、当前镜像、文件名）、「检查更新 / 重试下载 / 立即重启更新」；下载完成弹窗展示更新说明并支持「稍后 / 立即重启更新」（同一版本只弹一次）。
- 发版步骤：修改 `version.py` 的 `VERSION` → `python build_exe.py` → 覆盖根目录 exe → `gh release create vX.Y.Z dist/memory-hub.exe dist/SHA256SUMS.txt --title vX.Y.Z --notes "更新说明"`（Release 正文即面板展示的更新说明）。

## exe 构建

```bash
cd <项目目录>
python build_exe.py            # dist\memory-hub.exe + dist\SHA256SUMS.txt
copy dist\memory-hub.exe .
```

依赖：`pyinstaller`、`pywebview`（含 pythonnet / clr）、`pystray`、`pillow`（本机已装；WebView2 运行时已在）。`panel.html` 以 `--add-data` 打入 exe；数据文件（config.json / data / logs / backups / agents.json）始终在 exe 同目录，升级只需替换 exe。`--mcp` 以 `--windowed` 构建，MCP stdio 握手与工具调用正常；`--job` 的输出经 `MEMORY_HUB_JOB_OUT` 文件回传内核（windowed 无 stdout 管道）。

## 控制面板

`panel.html` 是观测 + 手动触发的操作台：

**观测**
- 顶部计数卡：主题（记忆归类容器数）/ 记忆条目（实际记忆条数）/ 未完成交接 / 待确认合并 / 整合次数 / 读取记录
- 全局「Agent 筛选」条：默认全部，选择后联动过滤会话监听、交接卡、记忆条目、Agent 读取记录、读取记录（先选 Agent 再看数据）
- Agent 读取记录：每个 Agent 读取次数、最近读取时间与读到的具体内容（记忆概览/搜索结果/交接卡，超长省略、悬停看全文）、是否已读本项目最新交接卡（已读/未读 #id）；概览与设置页统一叫「Agent 读取记录」
- 待确认合并、交接卡（含六段全文）、整合记录（每次整理一行：时间 + 触发来源 + 整合条数，不展示合并详情）、读取记录（MCP 工具实际调用）、记忆条目（最新分页列表，支持按类型筛选与多选删除；不再显示归类筛选）

**手动触发**（动作以 `panel` 身份记入审计）
- 整理记忆（唯一入口，不再单列本地去重按钮）→ `POST /api/panel/ai_tidy`（可选 `{"days": 7|0}` 指定对话扫描范围，默认 7 天；后台线程跑 `ai_distill.py` → 本地 `memory_tidy` → `ai_tidy.py` → `ai_merge_topics.py` → `ai_dream.py`，用设置里选的模型；面板轮询 `/api/status` 的 `ai_tidy` 状态）；本地去重先执行，模型不可用时仍完成去重并提示失败；`POST /api/panel/ai_tidy_cancel` 中断正在进行的整理并自动回滚；`POST /api/panel/tidy` 仍保留供 MCP/工具调用
- 撤销上次整理 → `POST /api/panel/undo_tidy`（移除合并生成的新条目、恢复被合并/归档的条目；整理之后改过的保持不动）
- 归档记忆查看 → `GET /api/panel/list?kind=items&status=archived`；单条恢复 → `POST /api/panel/items_restore`
- 新增记忆 → `POST /api/tool/memory_save`
- 写交接卡 → `POST /api/tool/handoff_save`
- 交接卡「标记完成 / 重新打开」→ `POST /api/panel/handoff_status`（`open` / `done` / `dropped`）
- 搜索测试 → `POST /api/tool/memory_search`；续接测试 → `POST /api/tool/context_brief`（模拟接手，看接力包）
- 确认/拒绝合并 → `POST /api/panel/resolve`
- 会话监听：`立即扫描` → `POST /api/sessions/scan`；`复制交接卡` → `POST /api/sessions/export {"session_id":..., "no_md":true}` + `GET /api/handoff_brief?id=N` 复制到剪贴板（不自动写 md）；`复制接续包` → `GET /api/handoff_brief?id=N`；`导出 md` → `POST /api/handoff_export_md`；`AI 完善` → `POST /api/sessions/ai`（模型用设置里选的模型）；删除所选会话 → `POST /api/sessions/delete`
- 交接卡列表每条带「复制接续包 / 导出 md」，自动卡带「自动 · 会话id前8位」标记；列表左上方可勾选多张后「标记所选完成」
- 设置页「软件更新」：检查更新 / 后台下载进度 / 立即重启更新；下载完成弹窗提醒（稍后或立即重启）

新增只读/操作接口：`GET /api/panel/agents`、`GET /api/panel/list?kind=items`、`POST /api/panel/items_delete`、`POST /api/panel/handoff_status_many`、`POST /api/sessions/delete`、`POST /api/panel/ai_tidy_cancel`、`GET /api/update/state`、`POST /api/update/check`、`POST /api/update/download`、`POST /api/update/apply`、`POST /api/settings/update`；`/api/status` 增加 `version`（来自 `version.py`）、`started_at`、`uptime_sec`、`ai_tidy`（含 `running` / `steps` / `ok` / `cancelled` / `cancel_requested` / `cancel_message` / `estimate`）。

## 整理策略

- **红线：涉及用户个人信息的记忆一律不整理**（姓名、手机号、邮箱、住址、证件号、账号密码、健康、财务、家庭关系等，`hub.is_personal_memory` 判定，偏宽松宁可不整理）：不参与写入查重/待确认合并、不参与 `memory_tidy`、AI 归组按主题卡整卡跳过、主题合并整卡跳过，也不作为合并目标；MCP 说明同步提示 Agent 不要将这类内容写入共享记忆。
- 写入 `memory_save`：与现有条目相似度 ≥ 0.82 视为重复不新增；0.55–0.82 归入候选主题并进入「待确认合并」队列。
- `memory_tidy`：字符串级重复合并（不删数据，标 `merged`）；每次整理（手动 / AI / 定时 / 确认合并）在 `tidy_runs` 写一行汇总：`at`、`actor`、`total`（整合条数 = 去重合并条数 + 归组迁入其他主题的条数），详情事件仍存 `events` 供 `memory_events` 追溯，但面板只展示汇总。
- 提炼记忆（`ai_distill.py`，移植 magpie distill）：每轮整理先读两类来源——(1) 六端已结束对话（最后活动早于 30 分钟前、所选范围内，每轮最多 20 段；范围由 `MEMORY_HUB_DISTILL_DAYS` 控制，默认 7 天、0=全部）；(2) 已有记忆文件（WorkBuddy `~/.workbuddy/memory/*_memory.md` 画像、各工作区 `.workbuddy/memory/*.md`、Claude/OpenCode 指令与记忆文件）。模型按 magpie 提示词提炼 persona/preference/decision/pitfall/fact；对话条目必须带用户原话 `quote` 且校验确实出现在用户消息里，否则丢弃；已有记忆作为「Already known」避免重复；结果经 `memory_save` 自动去重/待确认。每个来源的内容摘要与结果记在 `distill_sources`，未变的不再重读；出错只记错误不推进，下次重试。并发与时序：最多 3 个来源同时调用模型（写库在主线程串行）；429/5xx/408/超时/连接类错误自动重试最多 2 次（退避 1s → 2s，上游 `Retry-After` 最多等 30s），首次可重试错误即把并发降为 1（当轮有效），连续 3 个来源重试耗尽仍失败则熔断、停止派发剩余来源（未处理来源不写记录，下轮重试）；整批默认 15 分钟预算（`MEMORY_HUB_DISTILL_BUDGET`），到点不再派发新任务、等在途完成。耗时预估按单个来源 35 秒、按并发折算批次。
- 语义归组（`ai_tidy.py`）与主题合并（`ai_merge_topics.py`）可手动触发，也可由定时任务按设置每天执行一次（成功后写 `tidy.last`；手动执行同样更新）。
- 整理记忆（`ai_dream.py`，移植 magpie 的 dream）：按范围（全局 + 各项目，每范围最多 120 条）调用模型，把说同一件事的多条记忆合并成一条新记忆（原条目标 `merged`，记录在 `tidy_changes`），把过时/不再成立的记忆归档（标 `archived`，存 `archived_why`，不再出现在检索、概览与记忆库默认视图，可在记忆库「已归档」查看并单条恢复）。个人信息类记忆整主题卡跳过；整理期间被改过（`updated_at` 变化）的条目跳过。`tidy_runs` 增加 `dream_merged` / `archived` / `distilled` / `distilled_sources` 计数。
- 撤销上次整理（`POST /api/panel/undo_tidy`）：对最近一次未撤销的 `tidy_changes` 批次生效——删除合并生成的新条目，恢复被合并/归档的原条目与原主题；整理之后被改过、单条恢复过或再次整理的条目保持不动（计为保留）。
