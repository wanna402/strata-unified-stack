# AGENTS.md — 多机防漂移与协作铁律

本仓库为全网统一 Strata 标准推理栈。所有接入本仓库的节点与 AI 代理必须严格遵守以下规则：

## 1. 节点角色与对等协作规则
- 所有单机特化差异（端口、模型路径、引擎参数、对端列表、插件开关、协议翻译开关、裁剪水位等）**必须且只能**写入不进 Git 的 `config/node.local.json` 或 `config/node.patch.json`（JSON Deep Merge 覆写）。
- **对等更新模式（默认推荐）**：两台节点版本一致且工作区洁净时，任意节点都可作为本次更新源修改核心代码、提交并 `git push origin main`；另一节点通过大屏「一键更新网关」或 `python tools/sync_node.py` 执行 `--ff-only` 快进同步。
- **避免分叉与单边未推送**：严禁两台节点同时各自提交不同改动。
  - 单边改了未提交（`dirty`）：本机先决定提交并 `push`，或清理/暂存（`git stash`）；另一边拉远端不会收到改动。
  - 单边已提交未 `push`：大屏会提示「待同步 / 版本漂移」，本机一键更新会提示「本地领先远端 N 个提交」，补执行 `git push origin main` 后另一边再一键更新。
  - 两边已分叉：`--ff-only` 会安全中止保护，需先在一台手动 `git pull --rebase origin main` 或 merge 解决冲突并 `push`，再同步另一台。
- 若某个节点需要开启严格只读保护，将其 `config/node.local.json` 的 `node_role` 设为 `"follower"` 即可提醒代理不直接改动核心追踪文件。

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
