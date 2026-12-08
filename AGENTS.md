# Repository Guidelines

## 项目结构与模块组织

本仓库是 AstrBot 的 AI 用量监控插件，Python 源码位于根目录。

- `main.py` 注册插件、处理 `/agy`、`/qwen`、`/codex` 指令，并调度后台采集。
- `*_collectors.py` 负责采集和解析，`*_report.py` 生成文字摘要与图卡，`qwen_estimate.py` 负责千问 Token 估算。
- `store.py` 管理 SQLite 采样数据，`pace.py` 负责周期分析、预测与共用绘图，`gate.py` 处理权限。
- `assets/icons/` 存放图卡图标，`_conf_schema.json` 定义 WebUI 配置，`metadata.yaml` 记录插件元数据。

## 开发与运行

- `python -m pip install -r requirements.txt` 在开发环境中安装插件依赖。AstrBot 加载插件时也会安装这些依赖。
- 将插件放入 AstrBot 4.9.2 或更高版本的 `data/plugins/astrbot_plugin_ai_usage/`，重启 AstrBot 或在 WebUI 重载插件。各采集模块默认关闭，按需启用并配置对应的 CLI 或凭据。
- `python -m compileall -q -x '/\.git/' .` 检查 Python 源码语法。本项目通过 AstrBot 加载，无需单独构建。

## 代码风格与命名

使用 4 空格缩进。模块、函数和变量使用 `snake_case`，类使用 `PascalCase`，常量使用 `UPPER_SNAKE_CASE`，私有辅助函数以 `_` 开头。沿用包内相对导入和现有类型注解风格。修改配置项时，同步检查读取逻辑、`_conf_schema.json` 和 `README.md`。仓库暂无专用格式化或 lint 配置。

## 测试与验证

仓库暂无自动化测试套件，也未配置覆盖率门槛。修改后先运行语法检查，再在 AstrBot 中执行受影响的指令。按改动范围验证缓存与强制刷新、权限拦截、采集失败时的回退，以及关闭图卡后的完整文字摘要。修改周期算法或存储时，用脱敏样本检查重置边界和当前、上一有效周期的留存。

## 提交与 Pull Request

提交消息必须遵循约定式提交（Conventional Commits），使用 `类型(可选范围): 简短英文说明` 格式。常用类型包括 `feat`、`fix`、`docs` 和 `chore`，例如 `fix(codex): handle missing usage data`。

PR 应说明改动原因、受影响的指令或配置及验证结果。有对应 issue 时附上链接，图卡有变化时附截图。提交前移除凭据、原始采集日志和本地数据库。

## 更新日志

本项目遵循 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/) 规范，所有版本记录均基于仓库实际提交历史整理。
