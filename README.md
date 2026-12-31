# Strata 统一标准推理栈

模型无关、单机补丁文件化、全网文件名统一、异构上下文自适应、集群强隔离防串网、多机自动防漂移的本地推理网关与启动栈。核心代码仅依赖 Python 标准库（`pystray`/`PIL`/`psutil` 缺失时自动优雅降级为纯控制台模式）。

## 标准目录结构
- `gateway.py`：统一智能网关（默认 `:8081` → 后端 `:8083`）
- `dashboard.py`：独立暗夜监控大屏（实时显卡条 + 集群 Mesh 隔离徽章与代码指纹对账灯）
- `cluster_mesh.py`：三层配置合并、指纹对账、双向集群暗号隔离、异构上下文门禁、跨机溢出/救援与三态熔断
- `launcher.py` / `stop_services.py` / `start_stack.bat` / `stop_stack.bat`：统一启动器、托盘与停服入口
- `model_profiles.json`：8 套声明式模型族参数预设库（未知模型自动回退）
- `plugins/`：可选前端插件（按 `config/node.patch.json` 开关按需加载，缺失静默跳过）
- `config/`：`node.example.json` / `node.patch.example.json` / `keys.example.json`（模板入库；`*.local.json` 与 `node.patch.json` 忽略）
- `tools/check_config.py`：配置校验与 `--init-cluster` 专属集群标识码生成工具
- `tools/sync_node.py`：从节点安全同步工具（洁净检查 → `git pull --ff-only` → `py_compile` → `check_config` → 指纹输出）
- `tools/video_understand.py`：视频理解预处理管线（`ffmpeg` 抽帧 + `faster-whisper` 语音转写 → 本地网关视觉模型，支持 `--profile qwen4` / `--profile muse-glimmer`，`--dry-run` 可只做抽帧转写）
- `runtime/`（忽略）：`billing_stats.json`、`speed_stats.json`、`active_backend.json`

## 3 步快速开始（防串网安全初始化）
1. **复制模板**：
   - `config/node.example.json` → `config/node.local.json`
   - `config/node.patch.example.json` → `config/node.patch.json`
   - `config/keys.example.json` → `config/keys.local.json`
2. **生成专属集群标识码与暗号**（未配置或保留 `CHANGE_ME_*` 占位符时会自动禁用跨机探活与溢出，拒绝一切外部跨机请求）：
   ```bash
   python tools/check_config.py --init-cluster
   ```
3. **组网或单机启动**：
   - 多机互通时，将同一组 `cluster_id` 与 `cluster_secret` 填入你自己的多台机器 `config/node.local.json`（例如主节点 `192.168.1.10`、工作节点 `192.168.1.11`），并在 `cluster.peers` 中登记对端地址；
   - 运行 `python tools/check_config.py` 校验通过后，双击 `start_stack.bat`（或 `python launcher.py --gateway-only`）启动。

> [!IMPORTANT]
> 所有跨机请求均强制校验 `X-Cluster-ID` 与 `X-Cluster-Token`（`hmac.compare_digest` 恒定时间比对），任一缺失或不匹配一律返回 HTTP `403 cluster_mismatch`。`cluster_secret` 绝不会出现在监控大屏 HTML 或任何 API 返回中。

## 从节点同步、多引擎与可选扩展
- **多引擎启动器 (`engine.mode`)**：支持 `"strata"`（默认，向后兼容）、`"basalt"` 与 `"command"`；支持在 `engine_profiles` / `models` 中定义多模型档案（交互菜单或 `--profile <id>` 切换），并按 `runtime_config_path` + `config_payload` 原子写出运行时 JSON。
- **可选侧挂服务 (`sidecars`)**：配置 `enabled: true`、`port`、`health_url`、`cmd`、`cwd`、`env`、`wait_ready_s` 后，`start_stack.bat` 自动挂载/拉起，托盘动态展示状态，`stop_stack.bat` 一并安全停止。
- **JSON 熔断阈值 (`gateway.loop_breaker`)**：支持 `loop_warn`（默认 `3`）、`loop_block`（默认 `0`）、`text_loop_block`（默认跟随 `loop_block`）；优先级为 `环境变量 STRATA_LOOP_*` > `node.patch.json / node.local.json` > 默认值。
- **终端界面与单机归档**：支持在 `config/node.patch.json` 中配置 `ui.theme`（`"auto"` / `"rich"` / `"ansi"` / `"minimal"`）与 `ui.auto_select_timeout_s`；运行 `python launcher.py --preview-ui` 可只读预览界面。单机调参历史与本地笔记可放入 `.gitignore` 屏蔽的 `local_archive/` 或 `local_notes/`。
- **三层配置继承**：`model_profiles.json` → `config/node.local.json` → `config/node.patch.json`（JSON Deep Merge）。
- **从节点安全同步**：`python tools/sync_node.py`；`node_role == "follower"` 严禁改动 Git 追踪文件，详见 [AGENTS.md](AGENTS.md)。
