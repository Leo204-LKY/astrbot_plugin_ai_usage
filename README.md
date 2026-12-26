# astrbot_plugin_ai_usage（AI 额度监控）

定时采集并查询多平台 AI 剩余额度，发送指令即可回复精简文字摘要与手机竖屏可视化趋势图卡。

- **当前版本**：`v1.2.2`
- **AstrBot 版本要求**：`>= 4.9.2`
- **支持平台**：Antigravity（Gemini / Claude+GPT）、Claude Code、千问 Token Plan、Codex

---

## 核心特性

- **多平台统一监控**：一站式覆盖 Antigravity、Claude Code、千问 Token Plan 与 Codex，统一由 SQLite 采样库与绘图引擎驱动。
- **7:3 混合预测与逆向结算平滑**：
  - 多日周期（周/月）采用 **70% 周期累计均速 + 30% 近期窗口速率（默认 24 小时）** 混合估算耗尽时间，并具备冷启动保护（多日周期前 6 小时、短窗口前 10 分钟不输出激进预测），有效抑制开局尖峰抖动。
  - 引入单周期**逆向结算平滑（`suffix_min`）**，在分析与绘图时自动抹平服务端预扣后退回造成的周期内回落尖峰，同时不修改数据库原始记录、不跨越周期重置边界。
- **上周期参考曲线与提前重置识别**：将上一有效周期的消耗轨迹按相对时间偏移对齐至当前周期 X 轴作为淡色参考虚线，并自动识别空闲周期与上周期提前重置（末端空心圆点标记）。
- **AI 品牌标题图标与精简图文模式**：内置 Gemini、Claude、Qwen、OpenAI 品牌图标用于图卡标题栏；成功发送图卡时自动搭配精简文字摘要，关闭出图或出图失败时自动回退完整纯文本报告。
- **周期感知 SQLite 存储保留**：所有平台共用 `usage.db` 并按 `provider` 独立隔离与清理；清理过期数据时始终保留当前周期与最近一个有效上周期，确保参考曲线不断档。
- **6 分组 WebUI 配置与按需启用**：配置划分为 `general`、`access`、`antigravity`、`claude`、`qwen`、`codex` 6 大分组；4 个平台模块默认全部关闭，未启用模块被触发时仅首次提醒、后续静默忽略。
- **统一插件内权限与防误触**：内置 `inherit` / `custom` / `off` 三种本地权限模式与指令前缀校验，不依赖任何第三方插件。

---

## 指令一览

| 指令 | 别名 | 强制刷新参数 | 说明 |
|---|---|---|---|
| `/agy` | — | —（查询时按 180 秒防抖自动补采） | 查询 Antigravity（Gemini / Claude+GPT）5 小时与每周额度及趋势图 |
| `/claude` | — | —（查询时按 180 秒防抖自动补采） | 查询 Claude Code 的 5 小时、每周及模型专项额度，有每周采样时附带趋势曲线 |
| `/qwen` | `/qw`、`/qwen额度` | `/qwen 刷新`（或 `refresh` / `reload`） | 查询千问 Token Plan 额度、参考模型预估可用 Token 与月度消耗曲线；带刷新参数时跳过缓存强制重查 |
| `/codex` | `/cx`、`/codex额度` | `/codex 刷新`（或 `refresh`） | 查询 Codex 5 小时 / 每周额度与生图窗口，绘制每周消耗趋势图；优先在线接口，不可用时自动回退本地 `~/.codex/sessions` 日志 |

> 说明：开启 `require_command_prefix`（默认开启）时，需携带 `/`、`／`、`!` 前缀或通过 `@` / 引用触发指令。

---

## 图表阅读说明

图卡采用深色手机竖屏排版，各视觉元素含义如下：

- **左轴（0–100%）**：实色阶梯折线为当前周期实际已用比例（经周期内逆向结算平滑）；白色实线为当前已过时间的理论匀速已用线，白色淡虚线为后续至重置点的理论参考线。
- **红 / 绿节奏填充**：实际曲线高于理论线时呈**红色填充**（消耗超前，可能提前耗尽）；低于理论线时呈**绿色填充**（节奏健康，仍有余量）。
- **预测虚线与红色 `X`**：自当前时刻按 7:3 混合速率（短窗口为窗口均速）向外延伸的虚线；若预计在重置前达到 100%，将在曲线顶端以**红色 `X`** 标出预计耗尽时间。
- **上周期参考曲线**：半透明虚线表示上一有效周期同阶段的消耗轨迹，并在末端标注上周期最终用量；若上周期曾提前重置，末端会以空心圆点标出。
- **右轴柱状图**：表示固定时间窗内的新增消耗百分比。
- **竖向参考线**：**红色竖虚线**标示当前周期起点与下次重置时间（右端标注具体星期与时间）；**灰色竖线**标示当前时刻。

---

## 快速安装与配置

### 1. 安装插件

任选其一：
- **AstrBot WebUI 安装**：在插件管理页上传本插件压缩包并启用。
- **手动安装**：将插件目录放入 AstrBot 的 `data/plugins/astrbot_plugin_ai_usage`，重启 AstrBot 或在 WebUI 中重载插件。

插件加载时会自动安装 `requirements.txt` 中的依赖：`matplotlib>=3.7`、`aiohttp>=3.9`（Windows 环境额外安装 `tzdata`）。

> **本地图片发送提示**：图卡通过本地文件路径发送，消息协议端（如 NapCat）需与 AstrBot 运行在同一台主机或共享同一本地文件目录。

### 2. 通用设置（`general`）

| 配置项 | 默认值 | 说明 |
|---|---|---|
| `require_command_prefix` | `true` | 开启后仅响应带 `/`、`／`、`!` 前缀或 `@` / 引用触发，防止私聊发送裸词误触 |
| `enable_image_card` | `true` | 开启后附带可视化图卡与精简文字；关闭后仅发送完整文字摘要 |
| `timezone` | `Asia/Shanghai` | 文字报告、图卡与重置提醒共用的时区，例如 `Asia/Tokyo` 或 `UTC` |

### 3. 按需启用各平台模块

> **默认状态**：出于安全与轻量化考虑，4 个平台模块（`agy_enable`、`enable_claude`、`qwen_enable`、`codex_enable`）**默认全部关闭**，请在 WebUI 插件配置中按需开启。

#### Antigravity（`antigravity` 分组）

1. 在运行 AstrBot 的同一系统用户下登录 `agy` CLI，并确认终端执行 `agy -p /usage --output-format json` 能正常输出 JSON。
2. 在 WebUI 中开启 `agy_enable`（默认 `false`）。若 `agy` 不在系统 `PATH` 中，请在 `agy_command` 填写带绝对路径的完整命令。
3. 常用配置项与默认值：
   - `agy_command`：`"agy -p /usage --output-format json"`
   - `agy_timeout`：`90`（命令超时，单位秒）
   - `agy_interval_minutes`：`30`（后台采集间隔，单位分钟，最低 5 分钟）
   - `agy_rate_lookback_hours`：`24`（消耗速率近期统计窗口，单位小时）
   - `agy_retention_days`：`30`（采样数据保留天数）
   - `keep_raw_log`：`true`（是否按天保存原始采集日志到 `raw/`）
   - `raw_log_days`：`30`（原始日志保留天数）

**额度重置提醒（可选）**：启用 Antigravity 后，可分别开启 `agy_5h_reset_push` 和 `agy_weekly_reset_push`，两项默认关闭。在 `agy_reset_targets` 每行填写一个群聊或私聊的完整 [AstrBot 会话标识 unified_msg_origin](https://docs.astrbot.app/en/dev/star/guides/send-message.html)，保存后重载插件。

提醒使用 `agy` JSON 中 Gemini 和 Claude+GPT 明确的额度桶 ID、窗口及绝对重置时间。每个额度桶到点向每个会话提醒一次。同一窗口同时到期的额度合成一条，时间跟随通用设置。若配置了 `agy_weekly_account`，两个提醒窗口都用该别名区分账户，切换登录账户时请一并更新别名。

#### Claude Code（`claude` 分组）

1. 在本机完成 Claude Code 登录，确认凭据文件存在（默认 `~/.claude/.credentials.json`）。
2. 在 WebUI 中开启 `enable_claude`（默认 `false`），按需调整 `claude_credentials_path`（默认 `"~/.claude/.credentials.json"`）。
3. 发送 `/claude` 查询 Claude Code 额度。后台采集间隔 `claude_interval_minutes` 默认 30 分钟（最低 5 分钟），消耗速率统计窗口 `claude_rate_lookback_hours` 默认 24 小时，采样保留 `claude_retention_days` 默认 30 天。

**额度重置提醒（可选）**：启用 Claude Code 后，可分别开启 `claude_5h_reset_push`（5 小时）和 `claude_weekly_reset_push`（7 天通用额度）。两项默认关闭。在 `claude_reset_targets` 每行填写一个群聊或私聊的完整 [AstrBot 会话标识 unified_msg_origin](https://docs.astrbot.app/en/dev/star/guides/send-message.html)，保存后重载插件。留空则不发送。

插件使用最近一次记录的窗口重置时间，每 10 秒检查待到期的窗口。到点后，每个窗口向每个配置会话提醒一次。Bot 在通用设置的时区下显示时间（如 `UTC+8`）。下次重置时间由后续采集更新，缺少重置时间的窗口不安排提醒。

#### 千问 Token Plan（`qwen` 分组）

1. 在本机安装并登录 `qianwen` CLI。
2. 在 WebUI 中开启 `qwen_enable`（默认 `false`）。正常安装时 `qianwen_command` 与 `node_dir` 留空即可自动探测；若使用便携版 Node/CLI，请填写 `qianwen_command`（完整路径）与 `node_dir`。
3. 常用配置项与默认值：
   - `cli_timeout`：`60`（命令超时，单位秒）
   - `period`：`"month"`（用量统计周期，支持 `today`、`week`、`month`、`last-month` 或 `YYYY-MM`）
   - `cache_seconds`：`120`（查询缓存时长，单位秒；发 `/qwen 刷新` 可强制跳过缓存）
   - `qwen_auto_collect`：`true`（是否开启后台定时采集以积累月度曲线）
   - `qwen_interval_minutes`：`60`（后台采集间隔，单位分钟；刚手动查询过会自动去重跳过）
   - `qwen_retention_days`：`45`（采样保留天数，建议不少于 35 天以覆盖整月曲线）
   - `estimate_model`：`"qwen4-max"`（折算预估可用 Token 时的参考模型）
   - `estimate_cache_hit`：`0.93`（估算输入缓存命中率，范围 `0~1`）
   - `estimate_output_ratio`：`0.008`（估算输出 Token 占比，范围 `0~1`）

**个人版月度额度重置提醒（可选）**：启用千问后，开启 `qwen_monthly_reset_push`（默认关闭），在 `qwen_reset_targets` 每行填写一个群聊或私聊的完整 [AstrBot 会话标识 unified_msg_origin](https://docs.astrbot.app/en/dev/star/guides/send-message.html)，保存后重载插件。

插件使用个人版额度的 `monthlyCredits.resetTime`，也支持有明确月度标识的档位 `resetAt`。到点向每个配置会话提醒一次，时间跟随通用设置。开启后台采集可自动更新下次重置时间，关闭后台采集时可用 `/qwen 刷新` 更新。

#### Codex（`codex` 分组）

1. 在 WebUI 中开启 `codex_enable`（默认 `false`）。
2. 支持**在线优先 + 离线自动兜底**两种模式：
   - **在线模式（优先）**：配置 `codex_auth_dir`（`cliproxyapi` 认证文件目录，留空默认 `./cliproxyapi/auth`）；需要代理时填写 `codex_proxy_url`（例如 `http://127.0.0.1:7890`，留空直连）。
   - **离线兜底（自动回退）**：无在线认证文件或在线查询失败时，自动读取 `codex_home`（默认 `"~/.codex"`）下 `sessions` 会话日志中的最近使用记录。离线采样和相对重置时间以日志事件时间为准，旧日志缺少时间时使用文件修改时间。
3. 常用配置项与默认值：
   - `codex_cache_seconds`：`120`（查询缓存时长，单位秒；发 `/codex 刷新` 可强制跳过缓存）
   - `codex_auto_collect`：`true`（是否开启后台定时采集）
   - `codex_interval_minutes`：`30`（后台采集间隔，单位分钟，最低 1 分钟）
   - `codex_rate_lookback_hours`：`24`（消耗速率近期统计窗口，单位小时）
   - `codex_retention_days`：`30`（采样数据保留天数）

#### Codex 5 小时额度图

`codex_5h_chart` 默认关闭，5 小时剩余额度和重置时间显示在周图副标题中。开启后，`/codex` 在有 5 小时采样时单独绘制该面板。此开关独立于公告监控和重置标记。

#### Codex 重置公告（可选）

开启 `codex_enable` 和 `codex_reset_monitor`（默认关闭），保存后重载插件。插件每隔 `codex_reset_interval_minutes` 分钟（默认 10，最低 1）读取 [Codex Resets 状态](https://codex-resets.com/api/v1/status) 和[重置历史](https://codex-resets.com/api/v1/resets)最新一页，收录带 X 原帖链接的常规和可累积重置（含平台观测记录）。请求不携带账号凭据，独立于 `codex_auto_collect`。在 `codex_reset_sources` 每行填写一个来源，目前只支持默认的 `codex-resets.com`，清空后停止轮询。

- **图表**：开启 `codex_reset_chart`（默认关闭）后，`/codex` 在周和 5 小时面板仅为已确认的提前重置添加「上周期 xx% · 重置」标签。原定到期前用量须下降超过 5 个百分点，且公告时间落在相邻两次采样之间或前后 1 小时内。正常到期、套餐倍率切换或只有公告时不标记。文字摘要显示采样窗口内最近一条公告及原帖。时间按插件时区显示。公告无法确认个人额度是否恢复，周期和预测仍由账号采样计算。
- **推送**：开启 `codex_reset_push`（默认关闭），在 `codex_reset_targets` 每行填写一个完整的 [AstrBot 会话标识 unified_msg_origin](https://docs.astrbot.app/en/dev/star/guides/send-message.html)，例如 `aiocqhttp:GroupMessage:123456789`，请使用实际平台实例和会话值。留空不发。接收会话由管理员指定，命令白名单限制查询者，群内所有成员均可看到公开公告。提醒按通用设置中的时区显示发布时间和生效时间，自动隐藏缺失的适用范围、生效时间等字段。发送 `/codex 刷新` 可核实个人额度。
- **计划重置预告**：开启上述推送后，首次轮询也会推送仍有效的计划，显示预计最晚时间和原帖。数据源记录新的实际重置后再推送确认。仅到达预计时间或预告消失不会触发确认。预告和确认分别去重，预告不参与图卡标记或周期计算。
- **到点提醒**：开启监控和主动推送后，按需开启 `codex_weekly_reset_push` 和 `codex_5h_reset_push`（默认关闭）。按各在线账号最新采样记录的周额度和 5 小时截止时间，每 10 秒检查一次，到点向配置的群或私聊各提醒一次。建议开启后台采集以获取后续周期。清空公告来源可只收到到点提醒。平台公告独立推送。
- **历史与重试**：只开监控可积累历史。首次启用来源或会话时跳过启用前已发生的重置。按原帖和会话记录发送结果，重启后继续，失败会话下轮重试。关闭监控停止推送，已保存公告仍可展示。监控运行时清理超过 30 天的记录。来源不可用时继续读取本地记录。

扩展来源时，在 `codex_reset_collectors.py` 的 `SOURCES` 注册异步采集函数，返回 `list[Reset]`，转载同一原帖需使用相同的事件键（如 `x:原帖数字ID`）。

#### 周图卡套餐倍率折算

`/codex` 和 `/agy` 的周图卡可按套餐倍率估算历史用量。比如从 5× 升到 20×，原来已用 80% 的点会画在约 20%。平台返回的原始百分比仍保存在数据库，当前剩余额度照常显示。确认仍在同一周期时，折算后的点接到主曲线。发生重置时，用虚线显示上周期参考。若在计划重置前切换套餐且无法确认额度延续，则标记「切换前」。此功能仅用于周额度。

- **Codex 在线账户**：在 `codex_weekly_multipliers` 填写 JSON 数组，以同一 Plus 周额度作为倍率基准。套餐键可用 `plus`、`pro-100`、`pro-200` 等。在线返回具体套餐时优先使用返回值；若只返回 `pro`，可让对应认证文件名以 `-pro-100.json` 或 `-pro-200.json` 结尾以标明档位。若同时留有同一账户的旧认证文件，应移走过期文件，避免档位冲突。
- **Antigravity**：在 `agy_weekly_account` 填写一个账户别名，在 `agy_weekly_multipliers` 为该别名填写 Gemini 共享周额度倍率。Google AI Pro 可作为 1× 基准。若切换套餐，保持别名并追加生效规则。切换登录账户时，一并更改别名并重载插件。只有确认 `agy` 返回的是 Gemini 共享池时才配置倍率。
- 每条规则的 `from` 是实际生效时间，使用带时区的 ISO 时间。每个采样使用采集时最新生效的规则。以下数值和时间用来演示格式，请换成账户实际适用的倍率和日期。

```json
[
  {"plan": "plus", "from": "2026-12-01T00:00:00+08:00", "multiplier": 1},
  {"plan": "pro-200", "from": "2026-12-01T00:00:00+08:00", "multiplier": 20}
]
```

```json
[
  {"account": "my-agy", "from": "2026-12-01T00:00:00+08:00", "multiplier": 1},
  {"account": "my-agy", "from": "2026-12-08T12:00:00+08:00", "multiplier": 5}
]
```

没有倍率的历史点保留原百分比。旧版 Codex 周历史通过文件名归档，启用稳定账户归档后从首次在线采样开始积累新历史；离线兜底显示最近一次周用量。Antigravity 首次设置账户别名时也单独积累对应账户的周历史。旧记录仍保留在库中，随常规保留策略清理。

---

## 权限与防误触

`/agy`、`/claude`、`/qwen`、`/codex` 全部统一使用本插件的 `access` 分组与 `general.require_command_prefix` 配置：

| 配置项 | 默认值 | 说明 |
|---|---|---|
| `general.require_command_prefix` | `true` | 开启后私聊直接发送裸词 `agy`/`qwen`/`codex` 不会触发，需带 `/`、`／`、`!` 前缀或 `@` / 引用 |
| `access.gate_enabled` | `true` | 白名单拦截总开关；关闭后所有人可用 |
| `access.whitelist_source` | `"inherit"` | 白名单模式，支持 `inherit` / `custom` / `off`（详见下方说明） |
| `access.admin_ids` | `[]` | 本插件管理员用户 ID 列表，在私聊与群聊中均放行 |
| `access.whitelist_file` | `""` | 白名单 JSON 文件路径；留空自动使用 `data/plugin_data/astrbot_plugin_ai_usage/work_whitelist.json` |
| `access.deny_message` | `""` | 非白名单用户触发时的提示语；留空则静默拦截不回复（并阻止后续 LLM 响应） |

**白名单兼容与迁移**

`admin_ids`、文件中的 `admins` 和 `members` 均支持 `平台名:用户ID`。平台名使用 AstrBot 适配器名称，用户 ID 区分大小写。旧版 5～11 位纯数字 QQ 号仍可直接用于 `aiocqhttp`，也可沿用成员对象的 `qq` 或 `id` 字段。其他平台请补齐平台名前缀，尤其是之前使用纯数字 ID 的 Telegram 用户。无法识别平台时不匹配本地白名单。

```json
{
  "admins": ["123456789", "telegram:123456789"],
  "members": [{"qq": "987654321"}, {"id": "lark:ou_example"}, "discord:123456789012345678"]
}
```

**三种 `whitelist_source` 模式说明**：

- `inherit`（默认）：自动放行 AstrBot 管理员，并叠加本插件的 `admin_ids` 与 `whitelist_file`（白名单中 `admins` 私聊与群聊均可用，`members` 仅限群聊使用）。
- `custom`：仅校验本插件配置的 `admin_ids` 与 `whitelist_file`，不自动放行 AstrBot 管理员。
- `off`：关闭白名单限制，不限制任何人。

---

## 数据存储与隐私说明

- **统一采样库**：采样记录保存在 `data/plugin_data/astrbot_plugin_ai_usage/usage.db`（SQLite），各平台通过 `provider` 字段独立隔离与清理。
- **周期感知清理**：执行过期清理时，系统会自动保护每个平台窗口的**当前周期**与**最近一个有效上周期**，避免超过保留天数后丢失参考曲线。
- **可选原始日志**：Antigravity 开启 `keep_raw_log`（默认 `true`）时，原始输出按天保存在 `data/plugin_data/astrbot_plugin_ai_usage/raw/agy-YYYY-MM-DD.jsonl`，超过 `raw_log_days`（默认 30 天）自动清理；不需要排障时可关闭。
- **本地只读凭据与隐私安全**：本插件仅在本地以只读方式调用 CLI 或读取本地凭据/会话文件（如 `~/.claude/.credentials.json`、`~/.codex`、`codex_auth_dir`），**绝不上传任何凭据、Token 或聊天内容到第三方服务器**；聊天中的采集错误提示不回显原始命令输出或本地凭据路径。开启原始日志时，请限制数据目录的访问权限。

---

## 模块结构

```text
astrbot_plugin_ai_usage/
├── tests/                # 安装依赖后运行 python -m unittest discover -s tests
├── main.py               # 插件入口、指令路由与后台采集调度
├── store.py              # 周期感知 SQLite 多来源采样库
├── pace.py               # 7:3 混合预测、逆向结算与统一绘图引擎
├── gate.py               # 插件内权限与白名单门禁
├── agy_collectors.py     # Antigravity 采集器
├── agy_report.py         # Antigravity 报告与图卡渲染
├── claude_collectors.py  # Claude Code 采集器
├── claude_report.py      # Claude Code 报告与图卡渲染
├── quota_report.py       # 共用额度报告格式
├── qwen_collectors.py    # 千问 Token Plan 采集器
├── qwen_estimate.py      # 千问剩余额度折算可用 Token 估算
├── qwen_report.py        # 千问报告与月度图卡渲染
├── codex_collectors.py   # Codex 在线采集与本地会话日志回退
├── codex_report.py       # Codex 报告与每周图卡渲染
├── assets/icons/         # 内置品牌图标（gemini / claude / qwen / openai）
├── _conf_schema.json     # 6 分组 WebUI 配置定义
├── metadata.yaml         # 插件元数据
└── requirements.txt      # Python 依赖清单
```
