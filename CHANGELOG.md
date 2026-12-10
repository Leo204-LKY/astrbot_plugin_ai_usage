# 更新日志（CHANGELOG）

## [1.2.0] - 2026-12-10

### 新增

- 新增 `/claude` 指令，可查询 Claude Code 的 5 小时、每周及模型专项额度，并绘制每周用量曲线。Claude Code 支持独立配置采集间隔、消耗速率统计窗口和采样保留天数，沿用已有采样。

### 变更

- `/agy` 只查询 Antigravity 额度，Claude Code 查询迁移至 `/claude`。
- 更新 Codex、Antigravity Gemini 和 Antigravity Claude/Codex 额度曲线的主题色，Claude Code 曲线使用独立主题色。

---

## [1.1.1] - 2026-12-08

### 修复
- `/agy`、`/qwen` 和 `/codex` 图卡在周期未开始时隐藏当前用量实线，保留最新采样点和已有的上周期参考虚线。

---

## [1.1.0] - 2026-12-08

### 新增
- Codex 和 Antigravity Gemini 周额度图卡支持按套餐倍率折算历史用量。可配置倍率及生效时间，数据库保留原始百分比。

### 变更
- Codex 在线周历史按稳定账户 ID 归档。Antigravity 可配置账户别名，切换登录账户时读取对应的周历史。

---

## [1.0.3] - 2026-12-05

### 优化
- 重写适合公开发布的 `README.md`，并补充完整版本更新日志 `CHANGELOG.md`。
- 按 AstrBot 插件市场规范完善 `metadata.yaml`（补充仓库地址、分类 `utility`、标签与支持平台列表）。

---

## [1.0.2] - 2026-12-05

### 修复
- 移除 `gate.py` 中对第三方插件的耦合，统一 `/agy`、`/qwen`、`/codex` 全部使用本插件本地权限校验。

### 新增
- `access.whitelist_source` 支持 `inherit`（继承 AstrBot 管理员并叠加本插件白名单）、`custom`（仅校验本插件管理员与白名单）与 `off`（不限制）三种模式，并向下兼容旧配置值。

### 优化
- 统一 `main.py` 权限入口 `_check_access`，同步更新 `_conf_schema.json` 与 `README.md` 中的权限说明。

---

## [1.0.1] - 2026-12-05

### 变更
- 重构 `_conf_schema.json`，将配置项归纳为 6 个分组（`general`、`access`、`antigravity`、`claude`、`qwen`、`codex`），同时在读取时向下兼容旧版扁平配置。
- 将 4 个平台模块开关（`agy_enable`、`enable_claude`、`qwen_enable`、`codex_enable`）默认全部调整为关闭，按需启用。

### 优化
- 未启用的模块在收到指令时仅首次回复未启用提示，后续静默忽略并阻止事件继续传递，减少打扰。

---

## [1.0.0] - 2026-12-05

### 新增
- 多日周期（周/月）升级为 **7:3 混合速率预测**（70% 周期累计均速 + 30% 近期窗口速率，默认 24 小时），显著提升耗尽时间预测稳定性。

### 优化
- 增加冷启动保护（多日周期前 6 小时、短窗口前 10 分钟不输出预测），避免周期初期数据过少导致的剧烈抖动。
- 同步更新 `_conf_schema.json`、`agy_report.py`、`codex_report.py` 与 `main.py` 中的速率窗口参数。

---

## [0.5.2] - 2026-12-05

### 新增
- 在 `pace.py` 中引入单周期**逆向结算平滑（`settle_segment` / `suffix_min`）**，消除服务端预扣后退回造成的周期内曲线回落尖峰。

### 优化
- 逆向结算仅对单周期内存浅拷贝生效，不修改原始采样对象与 SQLite 数据库记录，且不跨越周期重置边界。

---

## [0.5.1] - 2026-12-05

### 新增
- 内置 4 枚 AI 品牌图标（`assets/icons/gemini.png`、`claude.png`、`qwen.png`、`openai.png`），在图卡标题栏展示。
- 新增精简文字模式（`compact`）：成功发送图卡时搭配精简摘要，关闭出图或出图失败时自动回退完整纯文本。

### 优化
- 调整 Codex 图卡为每周额度单图展示，信息更聚焦、可读性更高。

---

## [0.5.0] - 2026-12-05

### 新增
- 图表支持绘制**上一有效周期参考曲线**（按相对时间偏移对齐到当前 X 轴的淡色虚线），并支持识别上周期提前重置。
- `store.py` 升级为**周期感知保留策略**：清理超期采样时按 `(provider, window)` 自动保留当前周期与最近一个有效上周期。

### 优化
- 重新设计图表坐标轴、右侧固定时间窗新增消耗柱状图以及标签防重叠布局。

---

## [0.4.0] - 2026-12-05

### 新增
- 合并千问 Token Plan（`/qwen`，别名 `/qw`、`/qwen额度`）与 Codex（`/codex`，别名 `/cx`、`/codex额度`）监控功能，其中 Codex 支持在线接口优先与本地 `~/.codex/sessions` 离线自动回退。
- 新增公共预测与绘图引擎 `pace.py`、白名单门禁 `gate.py` 与千问 Token 折算估算模块 `qwen_estimate.py`。
- 新增 `aiohttp` 依赖以支持在线额度查询。

### 变更
- 将原 `collectors.py` 与 `report.py` 拆分为 `agy_collectors.py`、`agy_report.py` 及各平台独立采集/报告模块；`store.py` 扩展为多 `provider` 共享采样库。

---

## [0.1.0] - 2026-12-04

### 新增
- 初始版本发布：支持 Antigravity（`/agy`）与可选 Claude Code 额度定时采集。
- 提供 SQLite 历史采样存储（`usage.db`）与深色手机竖屏趋势图卡渲染。
