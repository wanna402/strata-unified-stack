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

## 3. 版本号体系、代码指纹与版本回报义务
- 仓库根目录 `VERSION` 为三段式版本号单一真相源（纯文本 `X.Y.Z`、LF 无 BOM），规则固定为 `主.模型.小修`（`Major.Minor.Patch`）：
  - **Major（第 1 位）**：架构级重构、核心协议/调度重写、重大不兼容升级（升位后第 2、3 位归 0）；
  - **Minor（第 2 位）**：`model_profiles.json` 新增模型卡/家族或新引擎适配（升位后第 3 位归 0）；
  - **Patch（第 3 位）**：Bug 修复、参数/测速/日志/监控小修（直接 +1）。
- **硬性工作流规范**：此后任何涉及仓库跟踪核心代码（`gateway.py`、`dashboard.py`、`launcher.py`、`cluster_mesh.py`、`stop_services.py`、`model_profiles.json` 等）的提交，**提交前必须按三位规则运行 `python tools/bump_version.py major|minor|patch [--note "简述"]` 推进 `VERSION`**，严禁同版本号提交核心代码改动。
- 任何维护或同步任务完成后，必须在最终回复中明确回报：
  1. `VERSION`（以及运行态/磁盘态 `pending_restart`）
  2. `git rev-parse --short HEAD`
  3. `git status --short`
  4. 核心联合指纹 `core_sha256`（可通过 `python tools/check_config.py` 输出查看）
- `dashboard.py` 中的「🌐 多机算力集群 Mesh」卡片会结合双方 `version`、`core_sha256` 与 `pending_restart` 判定同步状态：同版同 SHA 且均无待重启才亮绿灯「✅ 已同步 vX.Y.Z」，任一方待重启标黄「⏳ 待重启生效」，落后/领先/同版不同SHA/旧节点均明确区分。

## 4. 零重依赖与换行规范
- 核心代码仅使用 Python 标准库；`pystray`、`PIL`、`psutil` 仅作可选增强，缺失时必须优雅降级。
- `*.py`、`*.json`、`*.md` 强制 LF；`*.bat`、`*.cmd` 强制 CRLF（见 `.gitattributes`）。

## 5. 集群排查与调优补充规则
- **默认只读与跨边界追查**：排查网关（`:8081`）异常或性能问题时默认只读，且必须顺查下游引擎日志与配置（如 `logs/8083_*`、对应 `basalt`/`strata` 引擎配置与底层引擎日志如 `H:\basalt\configs\`、`C:\Users\Administrator\.cache\basalt\*\engine.log` 及宿主机内存/GPU），不得止步于 `gateway.py`。
- **概念与资产边界**：严格区分 `core_sha256`（核心文件联合指纹）与 `git HEAD`；区分真值配置（`config/node.local.json`、`config/node.patch.json`、外部引擎配置）与运行态派生文件（`runtime/active-basalt.json`），单机调优仅允许落盘真值配置，严禁只改会被覆写的运行态文件或触碰第 2 节本地资产。
- **多模型独立建账**：评估内存/显存上限时，必须按 `总资源 - OS 常驻高点 - 单模型自身固定占用 - 运行缓冲 - 安全留白` 分别计算，严禁用当前运行模型 A 的剩余内存推导模型 B 的上限。
