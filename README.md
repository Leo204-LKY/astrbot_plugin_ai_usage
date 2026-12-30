# astrbot_plugin_ai_usage（AI 额度监控）

定时采集并查询多平台 AI 剩余额度，发送指令即可回复精简文字摘要与手机竖屏可视化趋势图卡。

- **当前版本**：`v1.2.2`
- 从旧版升级前请先看[备份与迁移](#upgrade)。
- **AstrBot 版本要求**：`>= 4.9.2`
- **支持平台**：Antigravity（Gemini / Claude+GPT）、Claude Code、千问 Token Plan、Codex

---

## 核心特性

- **按需记录和提醒**：支持只查不存、只收提醒、定时记录和单独订阅 Codex 公开公告。
- **多平台统一监控**：一站式覆盖 Antigravity、Claude Code、千问 Token Plan 与 Codex，统一由 SQLite 采样库与绘图引擎驱动。
- **7:3 混合预测与逆向结算平滑**：
  - 多日周期（周/月）采用 **70% 周期累计均速 + 30% 近期窗口速率（周额度默认 24 小时，月度至少取本周期的 15%）** 混合估算耗尽时间，并具备冷启动保护（多日周期前 6 小时、短窗口前 10 分钟不输出激进预测），有效抑制开局尖峰抖动。
  - 引入单周期**逆向结算平滑（`suffix_min`）**，在分析与绘图时自动抹平服务端预扣后退回造成的周期内回落尖峰，同时不修改数据库原始记录、不跨越周期重置边界。
- **上周期参考曲线与提前重置识别**：将上一有效周期的消耗轨迹按相对时间偏移对齐至当前周期 X 轴作为淡色参考虚线，并自动识别空闲周期与上周期提前重置（末端空心圆点标记）。
- **AI 品牌标题图标与精简图文模式**：内置 Gemini、Claude、Qwen、OpenAI 品牌图标用于图卡标题栏；成功发送图卡时自动搭配精简文字摘要，关闭出图或出图失败时自动回退完整纯文本报告。
- **周期感知 SQLite 存储保留**：所有平台共用 `usage.db` 并按 `provider` 独立隔离与清理；清理时保护活动周期与最近一个有效上周期，确保参考曲线不断档。
- **6 分组 WebUI 配置与按需启用**：配置划分为 `general`、`access`、`antigravity`、`claude`、`qwen`、`codex` 6 大分组；4 个平台模块默认全部关闭，未启用模块被触发时仅首次提醒、后续静默忽略。
- **统一插件内权限与防误触**：内置 `inherit` / `custom` / `off` 三种本地权限模式与指令前缀校验，不依赖任何第三方插件。

---

## 指令一览

| 指令 | 别名 | 强制刷新参数 | 说明 |
|---|---|---|---|
| `/agy` | — | `刷新` / `refresh` / `reload` | 查询 Antigravity（Gemini / Claude+GPT）5 小时与每周额度及趋势图 |
| `/claude` | — | `刷新` / `refresh` / `reload` | 查询 Claude Code 的 5 小时、每周及模型专项额度，有每周采样时附带趋势曲线 |
| `/qwen` | `/qw`、`/qwen额度` | `/qwen 刷新`（或 `refresh` / `reload`） | 查询千问 Token Plan 额度、参考模型预估可用 Token 与月度消耗曲线；带刷新参数时跳过缓存强制重查 |
| `/codex` | `/cx`、`/codex额度` | `/codex 刷新`（或 `refresh` / `reload`） | 查询 Codex 5 小时 / 每周额度与生图窗口，绘制每周消耗趋势图；优先在线接口，不可用时自动回退本地 `~/.codex/sessions` 日志 |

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

### 2. 先选择使用方式

四个平台的账号额度默认关闭，Codex 公开公告也默认关闭。按下面的表选择设置，保存后重载插件。首次启用需要在运行 AstrBot 的系统用户下配置账号，纯公告订阅除外。旧版 WebUI 的下拉框可能只显示英文，三种记录方式分别对应 `scheduled`、`manual`、`off`。旧版也可能不折叠高级设置、不能选取会话或不遮盖代理字段。

| 想要的功能 | 允许用指令查询 | 如何记录额度历史 | 个人提醒 | 后台行为 |
|---|---|---|---|---|
| 只在聊天里查余额 | 开 | 不保存历史 | 不选 | 不定时采集 |
| 只在查询时记一笔 | 开 | 仅查询时记录 | 不选 | 取得有效新样本时保存 |
| 只记录额度变化 | 按需 | 定时记录 | 不选 | 定时获取额度并保存，关闭公告时不主动发消息 |
| 只收个人到点提醒 | 按需 | 不保存历史 | 选周期并填会话 | 定时更新截止时间，不追加用量历史 |
| 记录并提醒 | 按需 | 定时记录 | 选周期并填会话 | 一次采集同时更新用量和截止时间 |
| 只收 Codex 公开公告 | **关闭 Codex 账号额度** | 无需设置 | 不选 | 公开公告选“收集并推送”，填写会话。无需个人凭据 |

**“仅查询时记录”不会自动更新提醒。** 如果同时选择了提醒，只有先查询拿到日期才会安排，到期后也需要查询以取得下一次日期。想自动收提醒又不留曲线，请选“不保存历史”。切换模式不会清空过去的历史。关闭图卡只改变回复样式。

### 3. 提醒发到哪里

在各平台的“提醒发到哪个群或私聊”选择会话。旧版没有选择器时可以手动填写。也可以由 AstrBot 管理员在目标会话发送 `/usage_status`，复制返回的完整标识，例如 `aiocqhttp:GroupMessage:123456789`。每行一个，不能只填群号。群内全员可见，查询白名单不限制消息可见范围。

- `/usage_status`（别名 `/额度状态`）显示当前会话标识、本次启动后的更新情况、每个已订阅周期最近的截止时间及配置问题。
- `/usage_test`（别名 `/测试额度提醒`）向管理员当前会话发一条主动测试消息。不会修改订阅或向其他会话发送。
- 上述两条管理指令只允许 AstrBot 管理员使用。查询权限设为“所有人”也不会开放这两条指令。

**查询能用不代表可以主动发送消息。** [AstrBot 4.9.2 的 QQ 官方适配器](https://github.com/AstrBotDevs/AstrBot/blob/v4.9.2/astrbot/core/platform/sources/qqofficial/qqofficial_platform_adapter.py#L132-L137)和 [QQ 官方 Webhook 适配器](https://github.com/AstrBotDevs/AstrBot/blob/v4.9.2/astrbot/core/platform/sources/qqofficial_webhook/qo_webhook_adapter.py#L114-L119) 不支持主动发送。其他版本及 OneBot 可用 `/usage_test` 在目标会话实测。插件按当前宿主校验会话格式，平台明确返回“不支持”后会暂停向此会话推送。修正配置并重载，或重新测试成功后恢复。

个人提醒依据最近取得的截止时间，不保证平台已恢复额度。插件每轮检查后等待 10 秒，网络和消息平台可能造成延迟。相同账号、周期、到期时间和目标的发送结果保存在本机，重启后继续处理。单条失败后从 30 秒开始逐步延长重试间隔，最长 30 分钟。同群其他提醒继续处理，其他会话可并行发送。成功后按事件和目标去重。如果消息实际发出但平台回执丢失，或发送成功后在本地记录前崩溃，重试仍可能重复。

### 4. 通用配置和平台差异

通用设置包括防误触（`require_command_prefix`）、图卡（`enable_image_card`）、显示时区（`timezone`，默认 `Asia/Shanghai`）和历史保留期（`history_days`）。前两项默认开启。

每个平台都有独立的 `query_enabled`（默认开启）、`record_mode`（`scheduled` 定时记录、`manual` 仅查询时记录、`off` 不保存历史），以及更新间隔和接收会话。Antigravity、Claude 和 Codex 的 `reset_windows` 可多选 `5h` 和 `weekly`，默认空。千问只有个人版月度提醒，使用 `qwen_monthly_reset_push`。

| 平台与启用键 | 如何准备账号 | 更新间隔 | 支持的提醒 |
|---|---|---|---|
| Antigravity · `agy_enable` | 登录 agy，确认 `agy -p /usage --output-format json` 能执行 | `agy_interval_minutes` 默认 30 分钟，最低 5 分钟 | Gemini 和 Claude+GPT 的 5 小时、每周额度。需要明确的 ID、周期和绝对时间。仅有相对倒计时无法安排。同一周期同时到期的多组额度合并发送 |
| Claude Code · `enable_claude` | 默认读取 `~/.claude/.credentials.json`。macOS 缺少文件时尝试钥匙串 | `claude_interval_minutes` 默认 30 分钟，最低 5 分钟 | 5 小时和 7 天通用额度。模型专项额度只展示 |
| 千问 · `qwen_enable` | 安装并登录 qianwen CLI | `qwen_interval_minutes` 默认 60 分钟，最低 5 分钟。近期成功更新过会跳过本轮 | 有效个人版，使用 `monthlyCredits.resetTime` 或唯一明确月度档位的 `resetAt`。团队版和只有订阅到期日的情况不安排提醒 |
| Codex · `codex_enable` | 在线模式从工作目录下的 `./cliproxyapi/auth/codex-*.json` 读取认证文件。没有账号或全部在线查询无可用窗口时尝试本地会话 | `codex_interval_minutes` 默认 30 分钟，最低 1 分钟 | 仅在线账号支持 5 小时和每周到点提醒。同一周期同一秒到期会合并显示账号数。离线会话不参与提醒 |

四个平台接收会话分别为 `agy_reset_targets`、`claude_reset_targets`、`qwen_reset_targets` 和 `codex_reset_targets`。未选择周期或未填写有效会话时不发送个人提醒。

#### 高级设置

通常无需展开各平台的 `advanced` 分组。

- Antigravity 可调整 `agy_command`、`agy_timeout`（默认 90 秒）。找不到 agy 时只需替换程序路径，保留参数。排障日志默认关闭。
- Claude 可调整 `claude_credentials_path`。Antigravity、Claude、千问切换账号时请一并修改 `agy_weekly_account`、`claude_account`、`qwen_account` 账号别名，重载后分别记录历史与提醒。留空沿用原记录。
- 千问可设置 `qianwen_command`、便携版 `node_dir` 和 `cli_timeout`（默认 60 秒）。`estimate_model` 默认 `qwen4-max`，`estimate_cache_hit_percent` 填 **93** 代表输入缓存命中率 93%，`estimate_output_ratio_percent` 填 **0.8** 代表输出占比 0.8%。估算只供参考。价格按模型缓存 6 小时，定时采样跳过查价，只提醒时只查套餐状态。
- Codex 可设置 `codex_auth_dir`、`codex_proxy_url`（仅用于账号请求）和 `codex_home`（默认 `~/.codex`，应包含 `sessions`）。离线查询显示记录时间，过期额度显示未知。勾选“只读本地会话记录”后不会发起账号请求，也不能启用个人提醒，公开公告仍独立工作。生图窗口仅在数据目录有外部 `codex_image_limit.json` 快照时展示。
- 查询通常在 2 分钟内复用千问和 Codex 的结果，Antigravity 和 Claude 在 3 分钟内复用最近有效采集。到达已知重置时间后会重新采集。发送“刷新”可立即重查，定时采集独立于手动查询缓存。

#### Codex 公开公告与图卡

`announcements` 独立于账号和个人到点提醒。选择“仅收集”或“收集并推送”后，默认每 10 分钟读取 [Codex Resets 状态](https://codex-resets.com/api/v1/status) 和[历史](https://codex-resets.com/api/v1/resets)。请求不携带账号凭据。默认沿用 Codex 提醒会话。在高级设置的“公开公告单独发到哪里”（`announcement_targets`）选群聊，就可以把个人提醒留在私聊。填入的会话全部无效时会提示错误，不会转发给个人提醒的接收人。**只收个人提醒时请把公告设为“关闭”。**

首次订阅会跳过已发生的旧公告，但仍会推送有效的计划预告。每次启动后先从平台核实旧预告，核实前不推送本地缓存的计划。预告和公开确认分别去重。预计时间已到或预告消失不会生成确认。公告只反映平台消息，个人余额请用 `/codex 刷新` 核对。

`codex_5h_chart` 可单独绘制 5 小时面板，默认在周图副标题中显示摘要。多账号文字列出全部，图卡优先选择有周额度的账号并显示编号。开启 `codex_reset_chart` 后，文字附最近匹配的公告，图上仅在原定到期前采样用量下降超过 5 个百分点且有匹配公告时标记提前重置。关闭公告联网后仍能展示已保存的公告。

<a id="upgrade"></a>
### 5. 备份、升级与回退

**升级前请备份。** 停止 AstrBot 后，可在解压的新插件目录运行下面的本地命令。将两个路径换成实际数据目录和一个尚未创建的备份目录。

```sh
python3 tools/backup_usage.py /path/to/AstrBot/data /path/to/backup-before-upgrade
```

脚本只读取对应插件的配置、默认白名单和 `usage.db`，按原相对路径备份，并校验 SQLite 副本。自定义白名单及外部登录文件需另行保管。备份可能含代理凭据，请限制访问，不要上传或提交。已经被其他版本删除的字段只能从旧备份恢复。

- 首次启动会转换原扁平配置和分组配置。兼容字段在 WebUI 隐藏，供 [AstrBot 配置加载器](https://docs.astrbot.app/dev/star/guides/plugin-config.html) 保留旧值。以后只需调整可见字段。请完整恢复同版本的配置，不要拼接新旧分组。检测到单独恢复旧平台分组时会保留路径和手动记录选项，旧提醒不会自动重新订阅，请核对周期和接收会话。
- 查询权限由“谁可以查询”决定。统一权限的旧版已关闭拦截或选择 `off` 时，完整升级为所有人可查。早期版本各指令权限不同，部分 1.2 之前的 `off` 无法区分是仅开放千问还是全员可查。遇到这种情况，或在新版中只恢复旧权限分组且选了 `off`，会先改为插件白名单，请核对后按需开放。纯数字 QQ 号仅适用于 OneBot，其他平台请确认已加平台名前缀。最早版本的 Codex 离线数据源继续保持离线。原来没有千问独立开关的扁平版本保留原有千问查询和自动采集选择。
- 原先千问、Codex 关闭自动采集时，升级为仅查询时记录。旧公告来源为空列表或格式异常时不自动订阅公告。原有缓存、预测参考、保留期和公告间隔继续生效。千问比例自动转为百分数。
- Codex 在线 5 小时提醒通过同一次采集的周额度账号标识核对旧记录。缺乏足够依据时暂不发送，管理员可用 `/usage_status` 检查并通过 `/codex 刷新` 补充确认。无法访问认证目录时保留待发提醒。确认账号已移除后停止提醒。旧历史仍在原序列，不把无法识别的用量拼到新账号。上轮测试版若已清除了投递凭据，本版会尝试从采样恢复仍有效的计划，无法判定是否已送达的过期消息不会补发。
- 回退前也请停机，备份当前版本。旧版无法表示只提醒、分会话推送等选择。插件保留 1.0.1 起分组版可读的路径、代理和估算参数，已转换的旧推送开关会关闭，避免降级后误发。回退到 1.0.0 或者更早的扁平配置版本必须恢复对应备份，否则会丢失账号路径和权限。需要完整回退时，请恢复对应版本插件和同一备份中的配置、白名单及数据库。不要将旧数据库的 WAL、SHM 文件混入另一份快照。用旧快照恢复后，快照之后的采样和投递记录不会自动合并，请先核对接收会话和待发状态。

### 6. 周图卡套餐倍率折算

`/codex` 和 `/agy` 的周图卡可按套餐倍率估算历史用量。比如从 5× 升到 20×，原来已用 80% 的点会画在约 20%。平台返回的原始百分比仍保存在数据库，当前剩余额度照常显示。确认仍在同一周期时，折算后的点接到主曲线。发生重置时，用虚线显示上周期参考。若在计划重置前切换套餐且无法确认额度延续，则标记「切换前」。此功能仅用于周额度。

- **Codex 在线账户**：在 `codex_weekly_multipliers` 每行填写一条规则，以同一 Plus 周额度作为倍率基准。套餐键可用 `plus`、`pro-100`、`pro-200` 等。在线返回具体套餐时优先使用返回值；若只返回 `pro`，可让对应认证文件名以 `-pro-100.json` 或 `-pro-200.json` 结尾以标明档位。若同时留有同一账户的旧认证文件，应移走过期文件，避免档位冲突。
- **Antigravity**：在 `agy_weekly_account` 填写一个账户别名，在 `agy_weekly_multipliers` 为该别名填写 Gemini 共享周额度倍率。Google AI Pro 可作为 1× 基准。若切换套餐，保持别名并追加生效规则。切换登录账户时，一并更改别名并重载插件。只有确认 `agy` 返回的是 Gemini 共享池时才配置倍率。

每行按 `套餐或账号别名 | 生效时间 | 倍率` 填写，时间需带时区。下面是两组示例，请按实际生效时间和倍率修改。旧版的 JSON 数组仍可使用。

**Codex 套餐示例**

```text
plus | 2026-12-01T00:00:00+08:00 | 1
pro-200 | 2026-12-01T00:00:00+08:00 | 20
```

**Antigravity 账号示例**

```text
my-agy | 2026-12-01T00:00:00+08:00 | 1
my-agy | 2026-12-08T12:00:00+08:00 | 5
```

没有倍率的历史点保留原百分比。旧版 Codex 周历史通过文件名归档，启用稳定账户归档后从首次在线采样开始积累新历史；离线兜底显示最近一次周用量。Antigravity 首次设置账户别名时也单独积累对应账户的周历史。旧记录仍保留在库中，随常规保留策略清理。

---

## 权限与防误触

`/agy`、`/claude`、`/qwen`、`/codex` 全部统一使用本插件的 `access` 分组与 `general.require_command_prefix` 配置：

| 配置项 | 默认值 | 说明 |
|---|---|---|
| `general.require_command_prefix` | `true` | 开启后私聊直接发送裸词 `agy`/`qwen`/`codex` 不会触发，需带 `/`、`／`、`!` 前缀或 `@` / 引用 |
| `access.whitelist_source` | `"inherit"` | 白名单模式，支持 `inherit` / `custom` / `off`（详见下方说明） |
| `access.admin_ids` | `[]` | 允许在私聊和群聊中查询的用户，不授予管理权限 |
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

- **额度历史**保存在 `data/plugin_data/astrbot_plugin_ai_usage/usage.db`。历史保留天数设为 0 表示使用原策略，新装默认 30 天，千问 45 天。保存样本时清理超期数据，活动周期及最近一个有效上周期可额外保留。停用记录不会立即删除已有历史。
- **提醒状态**单独保存截止时间、事件和投递结果。不保存历史模式不追加用量采样，仍需在内存中处理当前额度。开启图卡时数据目录可能有最近生成的图片。公开公告和到点事件在写入新事件时清理超过 30 天的记录。
- **排障日志**由 Antigravity 高级设置中的 `keep_raw_log` 控制，新装默认关闭。写入前会遮盖常见登录字段、授权头和邮箱，日志里仍可能有其他账号信息。只在允许保存历史且开启日志时写入 `raw/agy-YYYY-MM-DD.jsonl`，默认保留 30 天，按 `raw_log_days` 在启动及日常维护时清理。
- **账号凭据**在本机读取。Claude 和 Codex 在线额度查询会向对应服务发送授权信息，公开公告查询不携带账号凭据。请限制配置目录、账号文件和插件数据目录的访问权限。

---

## 模块结构

```text
astrbot_plugin_ai_usage/
├── tools/backup_usage.py # 离线备份配置、白名单和数据库
├── tests/                # 安装依赖后运行 python -m unittest discover -s tests
├── main.py               # 插件入口、指令路由与后台采集调度
├── settings.py           # 配置读取及旧配置迁移
├── store.py              # 周期感知 SQLite 多来源采样库
├── pace.py               # 7:3 混合预测、逆向结算与统一绘图引擎
├── gate.py               # 插件内权限与白名单门禁
├── agy_collectors.py     # Antigravity 采集器
├── agy_report.py         # Antigravity 报告与图卡渲染
├── claude_collectors.py  # Claude Code 采集器
├── claude_report.py      # Claude Code 报告与图卡渲染
├── quota.py              # 解析套餐或账号倍率及生效时间
├── quota_report.py       # 共用额度报告格式
├── qwen_collectors.py    # 千问 Token Plan 采集器
├── qwen_estimate.py      # 千问剩余额度折算可用 Token 估算
├── qwen_report.py        # 千问报告与月度图卡渲染
├── codex_collectors.py   # Codex 在线采集与本地会话日志回退
├── codex_reset_collectors.py # 公开公告采集、各平台提醒文案
├── codex_report.py       # Codex 报告与每周图卡渲染
├── assets/icons/         # 内置品牌图标（gemini / claude / qwen / openai）
├── _conf_schema.json     # 6 分组 WebUI 配置定义
├── metadata.yaml         # 插件元数据
└── requirements.txt      # Python 依赖清单
```
