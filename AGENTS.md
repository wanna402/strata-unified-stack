# AGENTS.md — 多机防漂移与协作铁律

本仓库为全网统一 Strata 标准推理栈。所有接入本仓库的节点与 AI 代理必须严格遵守以下规则：

## 1. 节点角色与只读保护
- 在 `config/node.local.json` 中检查 `node_role`：
  - 若 `node_role == "follower"`：**严禁修改任何 Git 追踪的核心文件**（`gateway.py`、`dashboard.py`、`cluster_mesh.py`、`launcher.py`、`stop_services.py`、`model_profiles.json`、`start_stack.bat`、`stop_stack.bat`、`tools/*.py`、`plugins/*`）。
  - 所有单机特化差异（端口、模型路径、引擎参数、对端列表、插件开关、协议翻译开关、裁剪水位等）**必须且只能**写入不进 Git 的 `config/node.local.json` 或 `config/node.patch.json`（JSON Deep Merge 覆写）。
  - 若确需修复公共核心代码，应回主建仓机（`node_role == "maintainer"`）修改、提交后，再在从节点运行 `python tools/sync_node.py` 安全同步。

## 2. 严禁触碰的本地资产
- 绝对禁止修改、删除或向 Git 提交：`models/`、`<external-models>/`、`q4-lite/`、`control/`、`engine/`、`config/*.local.json`、`config/node.patch.json`、`runtime/`、`logs/`、`backups/`。

## 3. 代码指纹与版本回报义务
- 任何维护或同步任务完成后，必须在最终回复中明确回报：
  1. `git rev-parse --short HEAD`
  2. `git status --short`
  3. 核心联合指纹 `core_sha256`（可通过 `python tools/check_config.py` 输出查看）
- `dashboard.py` 中的「🌐 多机算力集群 Mesh」卡片会实时比对本机与所有 `peers` 的 `core_sha256`：一致亮绿灯「代码同步」，不一致亮黄灯「版本漂移」。

## 4. 零重依赖与换行规范
- 核心代码仅使用 Python 标准库；`pystray`、`PIL`、`psutil` 仅作可选增强，缺失时必须优雅降级。
- `*.py`、`*.json`、`*.md` 强制 LF；`*.bat`、`*.cmd` 强制 CRLF（见 `.gitattributes`）。
