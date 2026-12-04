# astrbot_plugin_ai_usage

定时采集并查询多平台 AI 剩余额度，发送指令回复文字摘要与手机竖屏图表：

| 指令 | 别名 | 说明 |
|---|---|---|
| `/agy` | — | 查询 Antigravity（Gemini / Claude+GPT）5 小时与每周额度及趋势图；开启 `enable_claude` 后同步附带 Claude Code 摘要 |
| `/qwen` | `/qw`、`/qwen额度` | 查询千问 Token Plan 额度、预估可跑 Token 与月度消耗曲线；发 `/qwen 刷新` 强制重查 |
| `/codex` | `/cx`、`/codex额度` | 查询 Codex 5 小时/每周额度与生图窗口；优先在线接口，不可用时自动回退本地 `~/.codex/sessions` 日志；发 `/codex 刷新` 强制重查 |

图表沿用 `v0.1.0` 绘图风格：
- 左轴（0–100%）：阶梯折线为实际已用，白线为理论匀速已用（红/绿填充表示超前或有余量），虚线按近期速率预测，红色 X 标出预计耗尽时间
- 右轴：柱状图表示固定时间窗内的新增消耗
- 红色竖虚线：周期上次/下次重置时间

## 模块结构

- 公共层：`store.py`（SQLite 多来源采样库）、`pace.py`（理论 vs 实际预测曲线引擎）、`gate.py`（白名单门禁）
- Antigravity & Claude：`agy_collectors.py`、`agy_report.py`
- 千问：`qwen_collectors.py`、`qwen_report.py`、`qwen_estimate.py`
- Codex：`codex_collectors.py`、`codex_report.py`

## 安装

1. 将整个文件夹放入 AstrBot 的 `data/plugins/`，重启或在 WebUI 中重载插件（自动安装 `matplotlib`、`aiohttp`、`tzdata`）。
2. 按需配置各数据源：
   - **Antigravity**：使用运行 AstrBot 的同一用户登录 `agy`，确保 `agy -p /usage --output-format json` 可输出 JSON（找不到时在 `agy_command` 中填绝对路径）。原始输出默认按天保存在 `data/plugin_data/astrbot_plugin_ai_usage/raw/agy-YYYY-MM-DD.jsonl`（可通过 `keep_raw_log` 开关）。
   - **Claude Code**（默认关闭）：开启 `enable_claude`，读取 `~/.claude/.credentials.json`。
   - **千问 Token Plan**：安装并登录 `qianwen` CLI（便携版可配置 `qianwen_command` 与 `node_dir`）。
   - **Codex**：配置 `codex_auth_dir`（默认 `./cliproxyapi/auth`）与可选 `codex_proxy_url` 进行在线查询；无在线账号或在线失败时自动回退读取 `codex_home`（默认 `~/.codex`）下的会话日志。
3. 图片通过本地路径发送，QQ 协议端（NapCat 等）需与 AstrBot 在同一台机器上。

## 权限与防误触

- 开启 `require_command_prefix`（默认开启）时，私聊里直接发送裸词 `agy`/`qwen`/`codex` 不会触发指令，需带 `/`、`／`、`!` 前缀或 `@`/引用。
- `/agy`、`/qwen`、`/codex` 统一使用本插件的权限与白名单配置（`gate_enabled`、`whitelist_source`、`admin_ids`、`whitelist_file`，默认白名单路径为 `data/plugin_data/astrbot_plugin_ai_usage/work_whitelist.json`）：
  - `inherit`（默认）：放行 AstrBot 管理员，并叠加本插件配置的 `admin_ids` 与白名单文件（`admins` 私聊/群聊均可使用，`members` 仅限群聊使用）。
  - `custom`：仅校验本插件配置的 `admin_ids` 与白名单文件，不自动放行 AstrBot 管理员。
  - `off`（或关闭 `gate_enabled`）：不限制任何人。

数据统一存放在 `data/plugin_data/astrbot_plugin_ai_usage/usage.db`（SQLite），按 `provider` 独立保留与清理。
