# AI 额度监控

向 AstrBot 发送指令，查询**剩余额度和下次重置时间**，也可以在群聊或私聊接收**重置提醒**。通过**用量趋势图**对比本期和上期的消耗，查看预计耗尽时间。

支持 Codex、Claude Code、千问 Token Plan 和 Antigravity。单独接收 [Codex、Claude Code 和 Antigravity 的公开重置公告](#codex-resets)无需配置账号。

**[AstrBot Cloud 插件页](https://cloud.astrbot.app/plugin/Leo204-LKY/astrbot_plugin_ai_usage)** · 当前版本 `v1.3.2` · 需要 AstrBot `>= 4.9.2` · [更新日志](CHANGELOG.md)

> **从 `v1.2.2` 或更早版本升级到 `v1.3.0` 或更高版本时，请先[备份](#upgrade)。** 插件会在首次加载时自动迁移配置。全新安装可直接开始。

[安装插件](#install) · [首次查询](#start) · **[Docker 配置](#docker)** · [常见问题](#troubleshooting) · [记录与提醒](#modes) · [查询权限](#access) · [图表说明](#charts)

<a id="install"></a>
## 从插件市场安装

1. 在 AstrBot WebUI 打开 **插件 → 插件市场**，搜索 **AI 额度监控** 或 `astrbot_plugin_ai_usage`。
2. 确认作者为 **LKY**，点击「安装」。
3. 打开 **插件 → 已安装**，确认插件已启用且加载成功，然后按需配置一条指令，完成[首次查询](#start)。

[AstrBot v4.30.0 及以上版本的 WebUI](https://docs.astrbot.app/dev/plugin-market/2026-11-25.html) 也支持从 [AstrBot Cloud 插件页](https://cloud.astrbot.app/plugin/Leo204-LKY/astrbot_plugin_ai_usage)发起安装。点击「安装到 AstrBot」，按提示前往自己的 WebUI 确认安装。

<details>
<summary>其他安装方式（仓库链接、ZIP 或手动安装）</summary>

在 WebUI 的「已安装」页面点击「安装插件（+）」，任选一种方式安装。

- 选择「从链接安装」，填入 GitHub 仓库地址 `https://github.com/Leo204-LKY/astrbot_plugin_ai_usage`。
- 选择「从文件安装」，上传插件 ZIP 压缩包。

手动安装时，将插件文件放入 `data/plugins/astrbot_plugin_ai_usage/`，重启 AstrBot 或重载插件。

</details>

## 指令一览

| 聊天指令 | 别名 | 可以查什么 | Docker 配置 |
|---|---|---|---|
| `/agy` | — | Antigravity 的 Gemini、Claude+GPT 5 小时和每周额度 | [安装并登录 agy](#docker-agy) |
| `/claude` | — | Claude Code 5 小时、每周和模型专项额度 | [挂载凭据文件](#docker-files) |
| `/qwen` | `/qw`、`/qwen额度` | 千问 Token Plan 余额、预估可用 Token 和月度消耗 | [安装并登录 qianwen](#docker-qwen) |
| `/codex` | `/cx`、`/codex额度` | Codex 5 小时和每周额度，有生图快照时还会显示生图窗口 | [挂载在线认证目录或离线会话](#docker-files) |

四条指令都支持在指令后加空格和 `刷新`、`refresh` 或 `reload` 来跳过查询缓存，例如 `/qwen 刷新`。

<a id="start"></a>
## 首次查询

**四个平台默认关闭**，只需配置要查询的平台。AstrBot 会自动安装 [Python 依赖](requirements.txt)。`/agy` 和 `/qwen` 还需单独安装并登录对应的 CLI。

1. 使用 Docker 时，按 [Docker 配置指南](#docker)挂载凭据或在容器内登录 CLI。直接部署时，用运行 AstrBot 的系统用户按[平台配置表](#providers)准备账号。
2. 进入 WebUI 的 **插件 → 已安装 → AI 额度监控 → 配置**，找到对应平台，打开「启用额度监控」，保持「指令查询」开启。
3. 「记录模式」默认为「定时记录」。只查余额时选「不保存历史」，保持提醒和公开公告关闭，无需填写接收会话。
4. **保存并重载插件后**，用 AstrBot 管理员账号私聊机器人，发送对应指令，例如 `/codex 刷新`。收到该平台的额度摘要即表示查询成功。

> 查询结果来自插件配置的账号。要让其他人也能查询，请先核对[查询权限](#access)。在群聊中发出的结果对全群可见。

<a id="docker"></a>
## Docker 部署时如何配置查询指令

**插件在 AstrBot 容器里运行。** WebUI 填容器内路径，`~` 指容器内运行用户的家目录。宿主机上安装的程序和登录状态不会自动带入容器。只需配置要用的指令，单独订阅公开公告可以跳过本节。

以下命令在**宿主机的 Compose 项目目录**执行，沿用 [AstrBot 官方示例](https://github.com/AstrBotDevs/AstrBot/blob/master/compose.yml)中的服务名 `astrbot`。如有不同，用第一条命令查服务名并替换。登录 CLI 和测试时请使用与 AstrBot 相同的用户。

```sh
docker compose config --services
docker compose exec -T astrbot sh -c 'id && echo "HOME=$HOME"'
```

使用 `docker run` 部署时，将下文的 `docker compose exec -T astrbot` 换成 `docker exec -i 容器名`。进入终端或交互登录时，将 `docker compose exec astrbot` 换成 `docker exec -it 容器名`。

<a id="docker-files"></a>
### `/codex` 和 `/claude` 读取挂载的文件

这两条指令无需在容器里安装 Codex 或 Claude Code。先确认所需文件存在于 **Docker 宿主机**。如果 AstrBot 部署在服务器上，它无法直接读取你个人电脑上的文件。

| 查询方式 | 宿主机上要准备什么 | WebUI → 对应平台 → 高级设置 |
|---|---|---|
| `/codex` 在线 | CLIProxyAPI 等工具生成的 `codex-*.json`，文件顶层有 `access_token` 和 `account_id`。插件只扫描目录第一层 | 「账号认证目录」`codex_auth_dir` 填 `/run/ai-usage/codex-auth`，关闭「离线模式」 |
| `/codex` 离线 | 使用过 Codex 后，`~/.codex/sessions` 下有包含 `rate_limits` 的 `.jsonl` 会话记录 | 「本地数据目录」`codex_home` 填 **`/run/ai-usage/codex`**，插件会自动追加 `sessions`。只读日志时开启「离线模式」`offline_only` |
| `/claude` | Claude Code 登录后生成的 `.credentials.json`，含有效的 `claudeAiOauth.accessToken`。Linux 容器无法读取宿主机的 macOS 钥匙串 | 「凭据文件路径」`claude_credentials_path` 填 **`/run/ai-usage/claude.json`**，需包含文件名 |

插件不会直接读取 `~/.codex/auth.json`。只有 Codex CLI 使用记录时，可选离线查询。离线模式下，`/codex 刷新` 只会重读会话日志。个人重置提醒需要在线账号。

若想优先在线查询，失败时回退到本地会话，请同时挂载两项 Codex 数据、填好两个路径并关闭「离线模式」。没有匹配的认证文件或全部在线账号都没有可用额度窗口时，插件才会尝试读取日志。

在原 Compose 文件的 `services.astrbot.volumes` 下**只追加需要的挂载行**，保留原有数据卷、端口和其他设置。左侧改为实际宿主机路径，右侧与上表保持一致。如果 CLIProxyAPI 也在容器里，左侧填它映射到宿主机的认证目录。

示例中的 `:ro` 表示[只读挂载](https://docs.docker.com/engine/storage/bind-mounts/)。容器仍能读取文件内容，包括会话中的聊天记录。请只挂载所需文件或目录，认证目录只放要查询的账号。

```yaml
services:
  astrbot:
    volumes:
      - ./data:/AstrBot/data  # 官方示例已有，保留你的原挂载
      # 以下三行按需选用
      - /srv/ai-usage/codex-auth:/run/ai-usage/codex-auth:ro
      - /home/alice/.codex/sessions:/run/ai-usage/codex/sessions:ro
      - /home/alice/.claude/.credentials.json:/run/ai-usage/claude.json:ro
```

确认原有 `/AstrBot/data` 已持久化后，校验配置并[应用挂载变更](https://docs.docker.com/reference/cli/docker/compose/up/)。仅执行 `docker compose restart` 不会应用新增挂载。

```sh
docker compose config -q && docker compose up -d astrbot
```

<details>
<summary>检查容器能否读取挂载的文件（不输出文件名或内容）</summary>

只需看到所选数据源返回 `OK`。这一步检查文件名和读取权限，凭据是否有效还需通过聊天指令验证。

```sh
docker compose exec -T astrbot python - <<'PY'
import os
from pathlib import Path

root = Path("/run/ai-usage")
for name, pattern in [
    ("Codex 在线", "codex-auth/codex-*.json"),
    ("Codex 离线", "codex/sessions/**/*.jsonl"),
    ("Claude Code", "claude.json"),
]:
    readable = any(p.is_file() and os.access(p, os.R_OK) for p in root.glob(pattern))
    print(name, "OK" if readable else "未挂载或不可读")
PY
```

</details>

使用 `docker run` 部署时，在原启动命令的镜像名前加对应的 `-v` 参数，例如 `-v /srv/ai-usage/codex-auth:/run/ai-usage/codex-auth:ro`，保留原数据卷和启动参数并重建容器。

<a id="docker-qwen"></a>
### `/qwen` 在容器内登录千问

先检查容器中的 Node.js 和 npm。若插件提示安装 Node.js 18，请以[千问 CLI 官方要求](https://platform.qianwenai.com/docs/api-reference/preparation/cli)为准，通过 npm 安装需要 **Node.js 20 或更高版本**。缺少运行环境时，先在 AstrBot 镜像中补齐。

```sh
docker compose exec -T astrbot node --version
docker compose exec -T astrbot npm --version
docker compose exec -T astrbot npm install -g @qianwenai/qianwen-cli
docker compose exec -T astrbot sh -c 'command -v qianwen'
```

容器没有浏览器时，分两步授权。在自己的浏览器按第一条命令返回的提示完成授权，再执行后两条命令。最后应返回 Token Plan 状态。

```sh
docker compose exec -T astrbot qianwen auth login --init-only --format json
docker compose exec -T astrbot qianwen auth login --complete --timeout 180
docker compose exec -T astrbot qianwen subscription tokenplan status --format json
```

在「千问 Token Plan → 高级设置」中，「千问 CLI 路径」`qianwen_command` 一般留空。若插件找不到程序，填 `command -v qianwen` 输出的绝对路径，例如 `/usr/local/bin/qianwen`。**只填可执行文件路径**，插件会追加查询参数。若 Node.js 不在运行环境的 `PATH` 中，「Node.js 目录」`node_dir` 填包含 `node` 的目录。

<a id="docker-agy"></a>
### `/agy` 在容器内登录 Antigravity

用 `docker compose exec astrbot bash` 进入容器，按 [Antigravity CLI 的 Linux 安装说明](https://antigravity.google/docs/getting-started/?tab=cli)安装 `agy`，再用 `exit` 回到宿主机。以下按默认安装位置 `$HOME/.local/bin/agy` 演示[无浏览器登录](https://antigravity.google/docs/install/?tab=cli)。在自己的浏览器完成授权，按提示把授权码粘回终端。

```sh
docker compose exec astrbot sh -c '"$HOME/.local/bin/agy" login --no-browser'
docker compose exec -T astrbot sh -c '"$HOME/.local/bin/agy" -p /usage --output-format json'
```

第二条命令应能直接返回额度数据。在「Antigravity → 高级设置 → 额度查询命令」`agy_command` 中填写**带参数的完整命令**。若容器内 `HOME=/root`，可填下面这一行。其他用户请替换成实际绝对路径，插件不会用 Shell 展开 `$HOME` 或 `~`。

```text
/root/.local/bin/agy -p /usage --output-format json
```

> 两个 CLI 都需能在无人值守时查询。临时安装在容器内的程序和登录状态可能随容器重建丢失。长期使用建议将程序安装到自定义镜像中，运行时再登录，按 CLI 的存储方式持久化必要数据。请勿把凭据写入镜像、提交到仓库或将授权码和原始输出发到群里。

### 在聊天中验证

完成所选平台的配置后，确认[「启用额度监控」和「指令查询」](#start)均已打开，保存并重载插件。用管理员账号私聊发送 `/codex 刷新`、`/claude 刷新`、`/qwen 刷新` 或 `/agy 刷新`。还可以发送 `/usage_status` 查看本次启动后的更新情况。

<a id="troubleshooting"></a>
## 常见问题

| 现象 | 优先检查 |
|---|---|
| 指令没回复，或只提示过一次「额度查询未启用」 | 用管理员私聊并带上 `/` 前缀，检查[权限模式](#access)和平台的「启用额度监控」「指令查询」。无权限时默认静默，未启用时每条指令只提示一次 |
| `/codex` 显示「未找到 Codex 账号」或「本地会话」 | 确认容器能读到所选文件。在线查询检查文件名、顶层字段和「离线模式」开关。出现「本地会话」时请以日志采样时间为准 |
| `/claude` 提示凭据过期 | 在维护该凭据的环境中运行 Claude Code 刷新登录，确认容器读到新文件。若宿主机替换了单独挂载的文件，可能需要重新创建容器 |
| 宿主机能查，容器里找不到命令或提示未登录 | 用上面的容器命令复查执行用户、`HOME` 和程序路径。若 `agy` 报钥匙串错误，按[官方排障说明](https://antigravity.google/docs/cli/troubleshooting/)检查容器内的 D-Bus 和密钥环服务 |
| Codex 在线查询连不上代理 | 默认桥接网络中，`127.0.0.1` 指 AstrBot 容器自身。代理与 AstrBot 在[同一 Compose 网络](https://docs.docker.com/compose/how-tos/networking/)时，「账号查询代理」可填服务名和容器端口，例如 `http://proxy:7890` |
| 有文字但没有图卡 | 确认「通用设置 → 额度图卡」已开启且有可绘制的数据。若 NapCat 等协议端需要直接读本地图片，请让它也能通过相同路径读取图卡。可先关闭图卡验证完整文字回复 |

<a id="modes"></a>
## 记录与提醒

按使用场景选择对应平台的设置，保存后重载插件。旧版 WebUI 可能只显示英文选项，定时记录、仅查询时记录、不保存历史分别对应 `scheduled`、`manual`、`off`。旧版也可能不折叠高级设置、不能选取会话或不遮盖代理字段。

| 使用场景 | 指令查询 | 记录模式 | 重置提醒 | 后台行为 |
|---|---|---|---|---|
| 仅查询 | 开 | 不保存历史 | 不选 | 不定时采集 |
| 手动记录 | 开 | 仅查询时记录 | 不选 | 取得有效新样本时保存 |
| 仅定时记录 | 按需 | 定时记录 | 不选 | 定时获取额度并保存，关闭公告时不主动发消息 |
| 仅接收重置提醒 | 按需 | 不保存历史 | 选周期并填会话 | 定时更新截止时间，不追加用量历史 |
| 记录并提醒 | 按需 | 定时记录 | 选周期并填会话 | 一次采集同时更新用量和截止时间 |
| 仅订阅公开重置公告 | 无需设置 | 无需设置 | 不选 | 保持额度监控关闭，将“公开重置公告”设为“收集并推送”，指定接收会话。无需个人凭据 |

**“仅查询时记录”不会自动更新提醒。** 开启重置提醒后，首次查询会安排下一次提醒。每次重置后需重新查询，获取新的重置时间。如需自动提醒且不保存用量，请选择“不保存历史”。切换记录模式会保留已有历史，关闭额度图卡只影响回复样式。

### 提醒接收会话

在对应平台的“提醒接收会话”中选择群聊或私聊。旧版没有选择器时可以手动填写。也可以由 AstrBot 管理员在目标会话发送 `/usage_status`，复制返回的完整标识，例如 `aiocqhttp:GroupMessage:123456789`。每行一个，不能只填群号。群内全员可见，查询白名单不限制消息可见范围。

- `/usage_status`（别名 `/额度状态`）显示当前会话标识、本次启动后的更新情况、每个已订阅周期最近的截止时间及配置问题。
- `/usage_test`（别名 `/测试额度提醒`）向管理员当前会话发一条主动测试消息。不会修改订阅或向其他会话发送。
- 上述两条管理指令只允许 AstrBot 管理员使用。“权限模式”设为“所有人”也不会开放这两条指令。

**查询能用不代表可以主动发送消息。** [AstrBot 4.9.2 的 QQ 官方适配器](https://github.com/AstrBotDevs/AstrBot/blob/v4.9.2/astrbot/core/platform/sources/qqofficial/qqofficial_platform_adapter.py#L132-L137)和 [QQ 官方 Webhook 适配器](https://github.com/AstrBotDevs/AstrBot/blob/v4.9.2/astrbot/core/platform/sources/qqofficial_webhook/qo_webhook_adapter.py#L114-L119) 不支持主动发送。其他版本及 OneBot 可用 `/usage_test` 在目标会话实测。插件按当前宿主校验会话格式，平台明确返回“不支持”后会暂停向此会话推送。修正配置并重载，或重新测试成功后恢复。

个人提醒依据最近取得的截止时间，不保证平台已恢复额度。插件每轮检查后等待 10 秒，网络和消息平台可能造成延迟。相同账号、周期、到期时间和目标的发送结果保存在本机，重启后继续处理。单条失败后从 30 秒开始逐步延长重试间隔，最长 30 分钟。同群其他提醒继续处理，其他会话可并行发送。成功后按事件和目标去重。如果消息实际发出但平台回执丢失，或发送成功后在本地记录前崩溃，重试仍可能重复。

<a id="providers"></a>
## 通用配置和平台差异

通用设置包括指令防误触（`require_command_prefix`）、额度图卡（`enable_image_card`）、显示时区（`timezone`，默认 `Asia/Shanghai`）和历史保留期（`history_days`）。前两项默认开启。

各平台可分别配置以下选项。

- **指令查询**（`query_enabled`）默认开启，关闭后仍可定时记录和接收自动提醒。
- **记录模式**（`record_mode`）支持定时记录（`scheduled`）、仅查询时记录（`manual`）和不保存历史（`off`）。
- **更新间隔（分钟）**控制定时记录和自动提醒的后台更新频率。手动查询的缓存时间独立计算。
- **重置提醒周期**（`reset_windows`）适用于 Antigravity、Claude 和 Codex，可多选 5 小时（`5h`）和每周（`weekly`），默认不选。千问个人版使用“月度重置提醒”（`qwen_monthly_reset_push`）。

| 平台与启用键 | 如何准备账号 | 更新间隔 | 支持的提醒 |
|---|---|---|---|
| Antigravity · `agy_enable` | 登录 agy，确认 `agy -p /usage --output-format json` 能执行 | `agy_interval_minutes` 默认 30 分钟，最低 5 分钟 | Gemini 和 Claude+GPT 的 5 小时、每周额度。需要明确的 ID、周期和绝对时间。仅有相对倒计时无法安排。同一周期同时到期的多组额度合并发送 |
| Claude Code · `enable_claude` | 默认读取 `~/.claude/.credentials.json`。macOS 缺少文件时尝试钥匙串 | `claude_interval_minutes` 默认 30 分钟，最低 5 分钟 | 5 小时和 7 天通用额度。模型专项额度只展示 |
| 千问 · `qwen_enable` | 安装并登录 qianwen CLI | `qwen_interval_minutes` 默认 60 分钟，最低 5 分钟。近期成功更新过会跳过本轮 | 有效个人版，使用 `monthlyCredits.resetTime` 或唯一明确月度档位的 `resetAt`。团队版和只有订阅到期日的情况不安排提醒 |
| Codex · `codex_enable` | 在线模式从工作目录下的 `./cliproxyapi/auth/codex-*.json` 读取认证文件。没有账号或全部在线查询无可用窗口时尝试本地会话 | `codex_interval_minutes` 默认 30 分钟，最低 1 分钟 | 仅在线账号支持 5 小时和每周到点提醒。同一周期同一秒到期会合并显示账号数。离线会话不参与提醒 |

四个平台的“提醒接收会话”分别对应 `agy_reset_targets`、`claude_reset_targets`、`qwen_reset_targets` 和 `codex_reset_targets`。未选择周期或未填写有效会话时不发送个人提醒。

### 高级设置

使用默认路径时通常无需展开「高级设置」（`advanced`）。Docker 用户请按[容器内的实际路径](#docker)填写。

- Antigravity 可调整 `agy_command`、`agy_timeout`（默认 90 秒）。找不到 agy 时只需替换程序路径，保留参数。排障日志默认关闭。
- Claude 可调整 `claude_credentials_path`。Antigravity、Claude、千问切换账号时请一并修改 `agy_weekly_account`、`claude_account`、`qwen_account` 账号别名，重载后分别记录历史与提醒。留空沿用原记录。
- 千问可设置 `qianwen_command`、便携版 `node_dir` 和 `cli_timeout`（默认 60 秒）。`estimate_model` 默认 `qwen4-max`，`estimate_cache_hit_percent` 填 **93** 代表输入缓存命中率 93%，`estimate_output_ratio_percent` 填 **0.8** 代表输出占比 0.8%。估算只供参考。价格按模型缓存 6 小时，定时采样跳过查价，只提醒时只查套餐状态。
- Codex 可设置 `codex_auth_dir`、`codex_proxy_url`（仅用于账号请求）和 `codex_home`（默认 `~/.codex`，应包含 `sessions`）。离线查询显示记录时间，过期额度显示未知。开启“离线模式”后不会发起账号请求，也不能启用个人提醒，公开公告仍独立工作。生图窗口仅在数据目录有外部 `codex_image_limit.json` 快照时展示。
- 查询通常在 2 分钟内复用千问和 Codex 的结果，Antigravity 和 Claude 在 3 分钟内复用最近有效采集。到达已知重置时间后会重新采集。发送“刷新”可立即重查，定时采集独立于手动查询缓存。

<a id="codex-resets"></a>
### Codex、Claude Code 和 Antigravity 公开重置公告

在对应平台将「公开重置公告」（`announcements`）设为「收集并推送」，填写「提醒接收会话」并重载。管理员可在目标会话发 `/usage_status` 核对订阅。无需开启额度监控或个人提醒，公开请求不携带账号凭据。

各平台默认关闭，可单独选「仅收集」或「收集并推送」。默认每 10 分钟更新一次。高级设置中的「公告接收会话」（`announcement_targets`）可单独指定群聊或私聊。留空沿用本平台的提醒会话，填入的会话全部无效时会提示错误并停止推送。首次订阅跳过已发生的旧公告。

| 平台与公开来源 | 公告内容 |
|---|---|
| [Claude Resets](https://claude-resets.com/api/resets) | 只收录 Claude 已确认的重置，过滤政策变更和待核实记录。显示适用套餐或用户范围，可手动使用的重置机会如有截止时间会标明。 |
| [Antigravity Resets](https://antigravity-resets.com/api-docs) | 从[重置历史](https://antigravity-resets.com/api/v1/resets)读取已确认公告，显示来源列出的模型。Gemini 重置不代表 Claude+GPT 同时恢复。 |
| [Codex Resets](https://codex-resets.com/api/v1/status) | 读取状态和[历史](https://codex-resets.com/api/v1/resets)，支持计划预告和确认。 |

Claude 和 Antigravity 可在高级设置中调整「公告更新间隔」（`claude_reset_interval_minutes`、`agy_reset_interval_minutes`，最低 1 分钟）。开启「查询时显示最近公告」（`show_announcement`）后，`/claude` 和 `/agy` 的文字摘要附上本平台最近 7 天内收集到的最新公告。此开关不启动联网采集。公告无法确认个人余额，请用对应指令加「刷新」核对。

「公告附上 X 推文」或「公告附上站点摘要」（`announcement_post`）默认关闭，保留原帖链接。选 `en` 附上英文内容，选 `zh` 由 AstrBot 翻译。Claude 提供站点整理的摘要，Antigravity 和 Codex 提供推文正文，Codex 站点自行观测的重置（`observed`）不附推文。

在「通用设置 → 重置公告翻译模型」（`general.announcement_translation_provider`）中选择各平台共用的聊天模型，留空使用 AstrBot 全局默认聊天模型。**升级前已选“中文翻译”的用户，升级后会自动调用模型，可能消耗模型额度。** 插件只提交公开正文和翻译指令。同一轮推送中，多个接收会话共享同一正文的译文。未配置可用模型、调用失败、超过 15 秒或未返回中文时，直接附英文原文。

在「通用设置 → 高级设置 → 重置公告翻译提示词」（`general.advanced.announcement_translation_prompt`）中可自定义各平台共用的系统提示词，例如指定术语译法。公告正文单独发送，无需占位符。请保留中文输出要求。留空或只填空白字符时使用内置提示词。

#### Codex 计划预告和图卡

首次订阅仍会推送有效的 Codex 计划预告。每次启动后先从平台核实旧预告，核实前不推送本地缓存的计划。预告和公开确认分别去重。预计时间已到或预告消失不会生成确认。公告只反映平台消息，个人余额请用 `/codex 刷新` 核对。

“5 小时独立图表”（`codex_5h_chart`）默认关闭，此时在周图副标题中显示 5 小时摘要。多账号文字列出全部，图卡优先选择有周额度的账号并显示编号。开启“显示重置公告”（`codex_reset_chart`）后，文字附最近匹配的公告，图上仅在原定到期前采样用量下降超过 5 个百分点且有匹配公告时标记提前重置。关闭公告联网后仍能展示已保存的公告。

<a id="charts"></a>
## 图表阅读说明

图卡采用深色竖屏布局，标题栏用品牌图标区分平台。发送图卡时附精简摘要，关闭图卡或出图失败时回复完整文字报告。

- **左轴**显示已用比例（0–100%）。彩色阶梯线表示实际用量，白色实线表示按时间匀速消耗的用量，白色淡虚线延伸到重置点。
- **红色填充**表示消耗快于匀速，可能提前耗尽。**绿色填充**表示消耗慢于匀速。
- **预测虚线**从当前用量向后延伸。如果预计在重置前用完，红色 `X` 标出预计耗尽时间。
- **半透明虚线**对齐上一有效周期的同一阶段，末端标出最终用量。空心圆点表示上周期提前重置。
- **右轴柱状图**显示每个时间段内新增的消耗百分比。**红色竖虚线**标出周期起点和下次重置时间，**灰色竖线**标出当前时刻。

### 耗尽时间如何估算

5 小时额度按本周期平均速度估算，前 10 分钟不预测。周、月额度在周期开始 6 小时后才预测，有足够历史时按 **70% 周期均速 + 30% 近期均速** 估算，否则只用周期均速。周额度默认看最近 24 小时，月额度的近期窗口至少覆盖本周期的 15%。

如果平台先预扣再退回额度，分析和绘图时会在同一周期内平滑短时尖峰（`suffix_min`）。数据库仍保留原始采样，平滑处理不会跨过重置点。

### 周图卡套餐倍率折算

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

<a id="access"></a>
## 权限与防误触

`/agy`、`/claude`、`/qwen`、`/codex` 全部统一使用本插件的 `access` 分组与 `general.require_command_prefix` 配置：

| 配置项 | 默认值 | 说明 |
|---|---|---|
| `general.require_command_prefix` | `true` | 开启后私聊直接发送裸词 `agy`/`claude`/`qwen`/`codex` 不会触发，需带 `/`、`／`、`!` 前缀或 `@` / 引用 |
| `access.whitelist_source` | `"inherit"` | 权限模式，支持 `inherit` / `custom` / `off`（详见下方说明） |
| `access.admin_ids` | `[]` | 查询白名单，允许所列用户在私聊和群聊中查询，不授予管理权限 |
| `access.whitelist_file` | `""` | 白名单文件，填写 JSON 文件路径。留空使用 `data/plugin_data/astrbot_plugin_ai_usage/work_whitelist.json` |
| `access.deny_message` | `""` | 无权限提示，留空则静默拦截查询并阻止后续 LLM 响应 |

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

<a id="upgrade"></a>
## 备份、升级与回退

### 哪些版本需要迁移配置

从 **`v1.2.2` 或更早的发布版** 升级到 **`v1.3.0` 或更高版本** 时，插件会在首次加载时[自动迁移配置](settings.py)。无需手改 JSON 或逐版升级。全新安装无需迁移。

若用过标为 `v1.2.2` 的开发版，且已成功迁移到包含「指令查询」和「记录模式」的配置，升级到 `v1.3.0` 或更高版本时无需重复迁移。

| 升级前的版本 | 迁移内容 | 升级后请核对 |
|---|---|---|
| `v1.0.0` 及以前 | 扁平配置转入六个分组。`v0.1.0` 的 Codex 保持离线。原先没有千问独立开关的版本保留千问查询和采集设置 | 各平台启用状态、账号路径和查询白名单 |
| `v1.0.1` 至 `v1.2.2` | 已使用六分组，原采集设置转为「记录模式」，路径、代理和估算参数移到「高级设置」 | 查询权限、记录模式和高级设置中的路径。Docker 用户请核对容器内路径 |
| 使用过旧提醒开关的开发版 | 旧推送设置转为提醒周期和公开公告选项 | 在目标会话发送 `/usage_status`，核对周期、接收会话和 Codex 公告开关 |

### 升级前备份

停止 AstrBot 后，在解压的新插件目录运行下面的本地命令。将两个路径换成实际数据目录和一个尚未创建的备份目录。Docker 使用 `./data:/AstrBot/data` 时，第一个参数填宿主机上该 `data` 目录的绝对路径。

```sh
python3 tools/backup_usage.py /path/to/AstrBot/data /path/to/backup-before-upgrade
```

脚本只读取对应插件的配置、默认白名单和 `usage.db`，按原相对路径备份，并校验 SQLite 副本。自定义白名单及外部登录文件需另行保管。备份可能含代理凭据，请限制访问，不要上传或提交。已经被其他版本删除的字段只能从旧备份恢复。

### 升级后检查

- 先核对**查询权限**。统一权限的旧版已关闭拦截或选择 `off` 时，完整升级后所有人可查。部分 `v1.2.0` 以前的配置无法区分 `off` 是仅开放千问还是全员可查。遇到这种情况，或只恢复选择了 `off` 的旧权限分组时，插件会先限制为仅白名单可查。纯数字 QQ 号仅适用于 OneBot，其他平台请补齐平台名前缀。
- 原先关闭自动采集的千问和 Codex 会改为**「仅查询时记录」**。旧公告来源为空列表或格式异常时不自动订阅公告。原有缓存、预测参考、保留期和公告间隔继续生效。千问比例自动转为百分数。
- 使用过 **Codex 5 小时提醒**的管理员可用 `/usage_status` 检查状态，通过 `/codex 刷新` 补充账号信息。插件通过同一次采集的周额度账号标识核对旧提醒。无法确认账号时暂停发送，无法访问认证目录时保留待发提醒，确认账号已移除后停止提醒。无法识别的用量留在原历史中。若旧测试版已清除投递凭据，插件会尝试从采样恢复仍有效的计划，无法判定是否已送达的过期消息不会补发。

### 恢复配置与回退

兼容字段在 WebUI 隐藏，供 [AstrBot 配置加载器](https://docs.astrbot.app/dev/star/guides/plugin-config.html) 保留旧值。以后只需调整可见字段。请完整恢复同版本的配置，不要拼接新旧分组。检测到单独恢复旧平台分组时会保留路径和手动记录选项，旧提醒不会自动重新订阅，请核对周期和接收会话。

回退前也请停机，备份当前版本。旧版无法表示只提醒、分会话推送等选择。插件保留 `v1.0.1` 起分组版可读的路径、代理和估算参数，已转换的旧推送开关会关闭，避免降级后误发。**回退到 `v1.0.0` 或更早版本必须恢复对应备份**，否则会丢失账号路径和权限。

需要完整回退时，请恢复对应版本插件和同一备份中的配置、白名单及数据库。不要将旧数据库的 WAL、SHM 文件混入另一份快照。用旧快照恢复后，快照之后的采样和投递记录不会自动合并，请先核对接收会话和待发状态。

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
