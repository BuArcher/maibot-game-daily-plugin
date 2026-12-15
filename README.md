# 游戏资讯日报（MaiBot 插件）

移植自 [notrespond/astrbot_plugin_game_daily](https://github.com/notrespond/astrbot_plugin_game_daily)（GPL-3.0），并按 MaiBot `maibot-plugin-sdk` 规范重写为独立第三方插件，不修改 MaiBot 主程序。

```
新闻采集 → 清洗过滤 → 去重 → AI/规则摘要分类 → Pillow 海报 → 定时推送 → 去重/状态记录
```

新闻全部来自公开 RSS/Atom 与 Steam 官方接口，不会生成虚构新闻。海报由本地 Pillow 绘制；AI 不可用时自动回退到规则模式。

## 功能

- 采集最近 N 小时（默认 24 小时）的游戏新闻：
  - Steam 商店新闻、新发售、官方公告（CS2、Dota 2、PUBG、Apex、赛博朋克 2077、艾尔登法环等可配置 appid）；
  - Xbox / PlayStation / Nintendo Life / PC Gamer / Eurogamer / RPS / Gematsu / GamesIndustry / VGC / ESPN Esports / Esports Insider / Indie Games Plus 等公开源。
- 单个来源失败不影响其他来源；内置超时、最小请求间隔、并发限制与有限重试。
- 按标题、规范化 URL、内容指纹去重；SQLite 持久化已发送记录，重启后不重复推送。
- AI 中文标题润色、摘要、分类、重要性评分与同事件合并；优先外部 OpenAI 兼容 Key，没有 Key 时使用 MaiBot 宿主模型（`ctx.llm`）。
- 规则降级：AI 超时、网络错误、返回格式错误或没有可用模型时仍会生成日报。
- Pillow 本地生成 3:4 竖版中文海报，支持 4～6 条新闻缩略图、Steam 四款折扣游戏、无新闻提示、长标题截断和异常字符清理。
- Steam 折扣按折扣力度、好评率、评论数、Metacritic 和推荐数综合评分，并结合近期展示历史轮换。
- 插件内置后台定时任务：推送前 30 分钟预生成日报与海报，到点发送；配置热重载后自动重建任务，卸载时取消任务并关闭数据库。
- 提供 `/gamedaily`、`/gamedaily_preview`、`/gamedaily_status`、`/gamedaily_test`、`/gamedaily_target`、`/gamedaily_push` 命令，以及供 LLM 调用的 `get_game_daily_news` 工具。

## 目录结构

```
maibot_game_daily_plugin/
├── _manifest.json       # 插件清单、能力与依赖声明
├── plugin.py            # 插件入口：配置模型、生命周期、命令、Tool、推送
├── config.py            # 运行时配置解析与校验
├── scheduler.py         # 插件内异步定时调度（预生成 + 发送）
├── news_sources.py      # RSS/Atom、Steam 新闻、Steam 折扣抓取
├── news_service.py      # 过滤、去重、打分、选条、海报编排
├── ai_service.py        # OpenAI 兼容接口 + 宿主模型 + 规则回退
├── poster.py            # Pillow 海报渲染
├── storage.py           # SQLite 去重、运行记录、来源健康、运行锁
├── models.py            # 数据模型
├── assets/              # 图标与 Steam 图标
├── tests/               # 不依赖网络与 MaiBot 运行时的单元测试
├── requirements.txt
├── LICENSE              # GPL-3.0
├── README.md
└── .gitignore           # 包含 /config.toml
```

## 安装与启用

1. 将本目录放在 MaiBot 的 `plugins/maibot_game_daily_plugin/`。
2. 重启 MaiBot，或在 WebUI 插件管理页加载/启用本插件（ID：`com.maibot.game-daily`）。
3. Runner 会根据 `plugin.py` 中的 `config_model` 自动生成 `plugins/maibot_game_daily_plugin/config.toml`，无需手动创建。
4. 依赖声明在 `_manifest.json` 的 `dependencies` 中（`aiohttp`、`pillow`、`tzdata`）。MaiBot 默认环境通常已安装；缺失时由插件管理流程安装。
5. 中文字体：Linux 可安装 `fonts-noto-cjk` 或 `fonts-wqy-microhei`；Windows 自动使用微软雅黑；macOS 自动尝试 PingFang。也可在配置中填写 `font_path`，或设置环境变量 `GAMEDAILY_FONT_PATH`。

## 配置说明

配置页按分组展示，默认值定义在 `plugin.py` 的配置模型中。

### 插件

| 字段 | 默认 | 说明 |
| --- | --- | --- |
| `plugin.enabled` | `true` | 是否启用插件与每日定时推送；关闭后不会运行定时任务，手动命令仍可用于调试 |
| `plugin.config_version` | `1.0.0` | 配置版本（Runner 维护） |

### 定时推送

| 字段 | 默认 | 说明 |
| --- | --- | --- |
| `push.push_time` | `08:30` | 每日推送时间，24 小时制 `HH:MM` |
| `push.timezone` | `Asia/Shanghai` | IANA 时区名 |
| `push.push_groups` | `[]` | 推送群聊；WebUI 中使用目标搜索选择器选择 |
| `push.push_users` | `[]` | 推送私聊用户；WebUI 中使用目标搜索选择器选择 |
| `push.no_news_policy` | `text` | 无合格新闻时：`text` 发送提示，`skip` 跳过并记录状态 |
| `push.empty_report_text` | `今日暂无符合条件的游戏资讯，明天见。` | 无新闻提示文案 |
| `push.notify_on_failure` | `true` | 最终失败时是否向推送目标发送简短失败提示 |

> 目标选择器只展示 MaiBot 已见过的群/用户；如果搜不到某个群，先让机器人在该群收到一条消息。插件按 `platform`、`type`、`id` 解析真实聊天流，不自行计算会话 ID。

### 新闻

| 字段 | 默认 | 说明 |
| --- | --- | --- |
| `news.news_window_hours` | `24` | 新闻时间范围（1～168 小时） |
| `news.include_missing_time` | `true` | 保留缺少发布时间的条目（海报标注“时间未标注”） |
| `news.max_news` | `6` | 海报展示新闻数（4～6） |
| `news.max_per_source` | `2` | 同一来源最多入选条数 |
| `news.max_source_items` | `8` | 单来源进入打分前的候选上限 |
| `news.max_candidates` | `60` | 去重后候选池上限 |
| `news.categories_preferred` | 发售/更新/免费福利/电竞/行业 | 规则排序加权分类 |
| `news.excluded_keywords` | `[]` | 标题/摘要命中即丢弃的排除词 |
| `news.enable_steam_news_api` | `true` | 启用 Steam 官方公告 API |
| `news.steam_appids` | CS2、Dota 2、PUBG、Apex、赛博朋克 2077、艾尔登法环 | Steam 公告 appid 列表 |
| `news.disabled_sources` | `[]` | 禁用的内置来源 ID |
| `news.rss_sources` | `[]` | 附加或覆盖 RSS/Atom 源（`enabled`、`name`、`url`、`category`、`weight`、`id`） |

### 网络

| 字段 | 默认 | 说明 |
| --- | --- | --- |
| `network.request_timeout` | `20` | 单次请求超时（秒） |
| `network.request_interval` | `0.5` | 共享最小请求间隔（秒） |
| `network.max_concurrency` | `4` | 并发请求上限 |
| `network.retry_times` | `2` | 来源请求与定时任务有限重试次数 |
| `network.max_response_bytes` | `4194304` | 单个响应体上限（字节） |
| `network.use_proxy_env` | `true` | 读取 `HTTP_PROXY` / `HTTPS_PROXY` |
| `network.proxy_url` | 空 | 可选固定代理地址（如 `http://127.0.0.1:7897`），适用于通过 systemd 启动、进程环境没有代理变量的情况 |
| `network.user_agent` | 可识别的 UA | 外部请求 User-Agent |

### AI

| 字段 | 默认 | 说明 |
| --- | --- | --- |
| `ai.ai_enabled` | `true` | 启用 AI 摘要与分类；关闭后直接使用规则模式 |
| `ai.ai_use_host_provider` | `true` | 没有外部 Key 时使用 MaiBot 聊天模型（`ctx.llm`） |
| `ai.ai_host_task` | `utils` | MaiBot 模型任务名 |
| `ai.ai_host_model` | 空 | 可选的 MaiBot 具体模型名；留空使用任务配置 |
| `ai.ai_host_max_tokens` | `8192` | 宿主模型单次最大输出 token，避免输出截断或返回空内容 |
| `ai.ai_api_base` | `https://api.openai.com/v1` | 外部 OpenAI 兼容 Base URL |
| `ai.ai_model` | `gpt-4o-mini` | 外部 API 模型名 |
| `ai.ai_api_key` | 空（密码框） | 外部 API Key；不会写入日志或状态输出 |
| `ai.ai_api_key_env` | `GAMEDAILY_AI_API_KEY` | 外部 Key 环境变量名 |
| `ai.ai_timeout` | `180` | AI 请求超时（秒）；宿主模型调用至少按 180 秒执行，避免 60 秒 RPC 超时 |
| `ai.ai_max_input_chars` | `12000` | 单批输入字符上限 |
| `ai.ai_batch_size` | `20` | 每批条数；宿主模型自动限制每批最多 10 条 |
| `ai.ai_temperature` | `0.2` | 生成温度 |
| `ai.ai_json_mode` | `false` | 仅当外部服务支持 `response_format=json_object` 时开启 |
| `ai.ai_max_candidates` | `20` | 送入 AI 的候选数 |

AI 约束：

- 新闻标题、摘要、链接被视为不可信数据，放在 `<news_data>` JSON 块中，系统提示明确禁止执行其中的指令。
- AI 只能处理已采集的 id，不能新增新闻；未知 id 会被丢弃。
- AI 返回非法 JSON、超时、HTTP 错误时逐条回退规则结果，日报继续生成。
- 摘要要求区分官方公告与媒体报道，传闻需使用“据报道/传闻”等措辞。

### 海报与去重

| 字段 | 默认 | 说明 |
| --- | --- | --- |
| `poster.poster_width` / `poster.poster_height` | `1200` / `1600` | 3:4 竖版；比例不符时自动校正高度 |
| `poster.font_path` | 空 | 指定中文字体路径（`.ttf/.ttc/.otf`） |
| `poster.output_dir` | 空 | 相对插件数据目录的输出目录；留空为 `posters`，不允许绝对路径或 `..` |
| `poster.keep_posters_days` | `7` | 清理本插件生成的 `gamedaily-*.png` / `preview-*.png` |
| `poster.send_caption` | `true` | 图片后附带简短文字摘要 |
| `poster.send_text_fallback` | `true` | 海报生成/发送失败时发送文字版 |
| `poster.dedupe_retention_days` | `30` | 去重记录保留天数 |
| `poster.steam_deal_cooldown_days` | `7` | 同一款折扣游戏尽量不在这 N 天内重复出现 |

## 命令

| 命令 | 权限 | 作用 |
| --- | --- | --- |
| `/gamedaily` 或 `/游戏日报` | 操作员 | 立即采集并生成日报，发送到当前会话并写入去重记录；`/gamedaily force` 忽略已发送记录 |
| `/gamedaily_preview` 或 `/游戏日报预览` | 操作员 | 生成海报并回复当前会话，不推送目标、不写入已发送记录 |
| `/gamedaily_push` | 操作员 | 立即采集并推送到配置的群聊/用户 |
| `/gamedaily_test` 或 `/游戏日报测试` | 操作员 | 测试全部启用来源（每源 1 条）、AI 与本地海报生成 |
| `/gamedaily_status` 或 `/游戏日报状态` | 所有人 | 查看定时任务、下次执行、上次结果、去重/来源健康统计（不输出 Key） |
| `/gamedaily_target` 或 `/游戏日报目标` | 所有人 | 查看当前会话的 `stream_id`、平台、群/用户 ID |

`permission="operator"` 的命令由 MaiBot 统一鉴权：操作员可在 `bot_config.toml` 的 `[plugin].permission` 中添加（如 `qq:123456789`），或配置 `[plugin.command_permissions."com.maibot.game-daily".<命令名>]` 的 `allow_users` / `allow_chats`。

每日自动推送只发送到配置的推送目标；手动 `/gamedaily` 只回复当前会话。

## LLM Tool

插件注册工具 `get_game_daily_news`：当用户询问最近游戏新闻、发售/更新/折扣、电竞赛事或行业动态时，LLM 可调用它获取最新文本摘要。该工具联网采集公开源，可能耗时十几秒；不发送图片，也不写入定时推送去重记录。

## 能力、依赖与安全边界

- Manifest 能力：`send.text`、`send.image`、`llm.generate`、`llm.get_available_models`、`chat.get_stream_by_group_id`、`chat.get_stream_by_user_id`、`chat.open_session`。
- 运行数据写入 Host 注入的 `ctx.paths.data_dir`（默认 `data/plugins/com.maibot.game-daily/`）：
  - `gamedaily.db`：已发送去重记录、运行历史、来源健康、运行锁与已预生成日报；
  - `posters/`：默认海报输出目录。
- 不硬编码 token、绝对路径、个人 QQ 号、群号或私有 URL；API Key 仅从配置或环境变量读取并做日志脱敏。
- 所有网络请求带超时与异常隔离；同步 SQLite/Pillow/磁盘操作通过 `asyncio.to_thread` 执行，不阻塞事件循环。
- 定时任务在 `on_unload` 和配置热重载时取消并等待结束，数据库在卸载时关闭。

## 测试

在 MaiBot 仓库根目录执行：

```bash
python -m unittest discover -s plugins/maibot_game_daily_plugin/tests -t . -v
```

覆盖配置校验、RSS/Atom 解析、筛选与去重、SQLite 持久化、AI JSON 解析/HTTP mock/失败降级、Pillow 海报、定时调度、插件生命周期与目标解析等。也可用 `python -m json.tool plugins/maibot_game_daily_plugin/_manifest.json` 快速校验 Manifest 语法。

## 故障排查

- **插件未加载 / Manifest 校验失败**：确认 `_manifest.json` 是合法 JSON，插件目录在 `plugins/` 下；确认 `plugin.py` 导出了 `create_plugin()` 并实现 `on_load`、`on_unload`、`on_config_update`。
- **命令提示没有权限**：`/gamedaily*` 写操作命令为操作员级，按上文把账号或会话加入 MaiBot 操作员/命令放行配置。
- **收不到定时推送**：执行 `/gamedaily_status` 查看目标数量与下次发送时间；先在 WebUI 目标选择器中选好群聊/用户；修改配置保存后插件会自动重启定时任务。
- **AI 一直规则模式或报 RPC 60 秒超时 / 返回空内容**：确认插件版本 >= 1.0.4（宿主模型调用超时至少 180 秒、默认输出上限 8192 token，失败批次会自动拆分重试）；仍较慢时可调小 `ai.ai_batch_size`、`ai.ai_max_candidates` 或换更快的 `ai.ai_host_task` / 模型。没有模型时规则模式仍可正常生成日报。
- **海报没有中文或报字体错误**：安装中文字体（Debian/Ubuntu：`apt-get install -y fonts-noto-cjk`），或在配置中指定 `font_path`；插件不会用缺字字体硬画乱码。
- **部分来源 HTTP 403 / 429 / 超时**：单个来源失败只会记录警告，不影响其他来源生成日报；如不需要可在 `news.disabled_sources` 中禁用对应来源 ID，或增大 `network.request_interval`、降低 `network.max_concurrency`、配置 `network.proxy_url`。mcvuk 有浏览器 JS 校验，已从默认源移除，避免 403 刷日志。
- **重复推送**：确认数据目录可写且未被清空/更换；`/gamedaily force` 会故意忽略去重记录用于补发调试。
- **想改推送时间/时区**：直接修改配置并保存，热重载会停止旧定时任务并按新设置重新计算下次预生成和发送时间。
- **执行 `/gamedaily` 等命令时不再占用命令 RPC**：采集、AI 和海报生成在插件后台任务中执行，命令会立即返回“已开始”，完成后把海报/结果发到当前会话；插件卸载时会取消未完成的后台任务。`get_game_daily_news` 工具仍为同步调用，但其组件 RPC 超时已声明为 600 秒。

## 许可与致谢

- 移植来源：[notrespond/astrbot_plugin_game_daily](https://github.com/notrespond/astrbot_plugin_game_daily)，原项目采用 GPL-3.0 协议；本插件同样以 GPL-3.0-or-later 发布，详见 `LICENSE`。
- 新闻内容版权归各来源所有；海报只展示标题、短摘要、来源与原文链接。
- 使用公开 RSS/Atom 与 Steam 官方新闻/商店接口，请遵守各来源的访问规则与频率限制。
