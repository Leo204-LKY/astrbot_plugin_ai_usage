# astrbot_plugin_ai_usage

定时采集 Antigravity 的 5 小时和每周剩余额度。在 QQ 发送 `/usage`（别名：`/额度`、`/quota`），会回复一段文字摘要，以及一张适合手机竖屏查看的图：上面是 Gemini 模型，下面是 Claude / GPT 模型。

每个模型组的图表包含：
- 左轴（0–100%）：折线是每周已用，白线是每周理论已用（从上次重置线性涨到 100%），虚线按当前速率往后推，红色 X 标出预计耗尽的时间
- 右轴：柱是每个采集间隔里新消耗的每周额度
- 红色竖虚线：每周额度的上次重置和下次重置

## 安装（Windows 服务器）

1. 把整个文件夹复制到 AstrBot 的 `data\plugins\` 下，重启 AstrBot 或在 WebUI 里重载插件（会自动安装 `matplotlib` 和 `tzdata`）。
2. 用 **运行 AstrBot 的同一个 Windows 用户** 登录 agy，并确认下面这条命令能输出 JSON：
   ```
   agy -p /usage --output-format json
   ```
   如果 AstrBot 找不到 agy（例如作为服务运行，PATH 不同），在插件配置的 `agy_command` 里写 agy.exe 的完整路径。
3. 图片通过本地路径发送，QQ 协议端（NapCat 等）需要和 AstrBot 在同一台机器上。

## 权限和容错

- 在插件配置的 `allowed_users` 里填 QQ 号，只有这些用户能用 `/usage`；留空则所有人可用。不在列表里的用户会被忽略；`deny_message` 不为空时会回复这段文字。
- 服务器上没装 agy、没有 Claude 凭据或 Codex 目录时，对应来源会被跳过，日志只记一次 info，`/usage` 的摘要里显示「已跳过」，不报错。

## 其他数据源（默认关闭）

| 来源 | 方式 | 说明 |
|---|---|---|
| Claude Code | 读 `~/.claude/.credentials.json`，请求 `api.anthropic.com/api/oauth/usage` | token 过期时需要在服务器上运行一次 `claude` 刷新 |
| Codex | 读 `~/.codex/sessions` 里最新的 `rate_limits` | 只反映最近一次使用 Codex 时的额度 |

开启后只出现在文字摘要里，不出图。

数据存放在 `data/plugin_data/astrbot_plugin_ai_usage/usage.db`（SQLite），默认保留 8 天。

agy 每次的原始输出按天追加到同目录的 `raw/agy-YYYY-MM-DD.jsonl`（每行 `{ts, time, raw}`），默认保留 30 天，用于排查额度重置等问题；可在配置里关闭（`keep_raw_log`）。
