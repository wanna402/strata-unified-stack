# CHANGELOG

2026-12-29 v1.1.1 - 引入三段式版本号体系与双机待重启防假同步机制
2026-12-30 v1.1.2 - perf(glimmer,launcher,gateway): 256K q8_0 VRAM headroom, BELOW_NORMAL+0x0F affinity, 24h sticky TTL with fixed initial effort, effort fingerprint & [DONE] telemetry
2026-12-30 v1.1.3 - fix(gateway): retry /metrics once after 60ms so [DONE] reliably logs DFlash draft acceptance
2026-12-30 v1.1.4 - fix(gateway): retry /metrics poll when first hit fell back to status_last_timings without draft counts
2026-12-30 v1.1.5 - fix(gateway): parse draft_n_accepted from response timings so [DONE] logs DFlash acceptance accurately
2026-12-30 v1.2.0 - feat(gateway,dashboard): API channel isolation (self/local-game/rental), rental guardrails and split billing
2026-12-30 v1.2.1 - perf(gateway): default local-game channel to low thinking effort (game:<id>)
2026-12-30 v1.2.2 - fix(gateway): read incoming reasoning_effort before difficulty.apply for local-game low effort
2026-12-30 v1.2.3 - feat(gateway): T7 rental no_aging P0>P2 isolation, block raw chat by default and biz header whitelist
2026-12-30 v1.2.4 - fix(gateway): safe pythonw.exe windowless startup and silence client-abort in _send_json
2026-12-30 v1.2.5 - fix(gateway,dashboard): support basalt v0.12.0 drafting metrics fallback (requests/last_timings), engine.spec/version and fix duplicate label
2026-12-30 v1.2.6 - fix(gateway,dashboard): read basalt v0.12.0 slot ctx_used/prompt_tokens/generated/reused instead of n_prompt_tokens
2026-12-31 v1.2.7 - feat(tools): add video understanding pipeline (ffmpeg frames + faster-whisper) and ignore engine conversation-spill cache
2026-12-31 v1.3.0 - feat(gateway,launcher,dashboard,stop): hot-switch local engine without restarting :8081 gateway, dynamic tray submenu with confirm dialog, and PID-tracked tree cleanup
2026-12-31 v1.3.1 - fix(launcher): use 2-arg pystray callback closure for model switch submenu
2026-12-31 v1.3.2 - fix(stop,gateway,launcher): decode netstat as ASCII under PYTHONUTF8 and stop tray before shutdown
2026-12-31 v1.3.3 - fix(launcher,gateway,stop): unify unbuffered engine log streaming with non-blocking EngineLogTailer across hot-switches (strata/basalt) and ignore /.mimosa/
2026-12-31 v1.3.4 - fix(gateway): add sticky session effort guard (blocking adaptive & explicit effort jitter, X-Strata-Force-Effort override) and separate PrefixDiagnostics content divergence from effort_changed
2026-12-31 v1.3.5 - fix(gateway,cluster_mesh): add Output Cap Floor for no-budget/blocked thinking, forward X-Strata-Force-Effort headers cross-node, and log sid/mt_up in [REQ]
2026-12-31 v1.3.6 - fix(gateway): complete native responses delta and timing fallbacks
2027-01-01 v1.3.7 - feat(gateway,profiles): 新增网关静态规则注入与自动去重、Mistral5 专属中文思考锁定及采样收紧
2027-01-01 v1.3.8 - feat(mesh,gateway): 支持 peer.alias_map 精确一对一跨机别名改写及透传 anthropic-version/anthropic-beta 请求头
2027-01-01 v1.3.9 - feat(profiles): 为 mistral5 与 muse_glimmer 静态注入 [中文自然表达规范]，优化中文表达去机翻与 AI 说教味
2027-01-01 v1.3.10 - feat(gateway,launcher): 新增网关崩溃黑匣子（5MB轮转/faulthandler/异常与退出留痕）、带锁 :8081 看门狗与纯局域网 Mesh 自适应跟版
2027-01-01 v1.3.11 - fix(gateway,profiles): Mistral5 裸奔 ToolName[ARGS]{...} 兜底恢复（流式/非流式双协议）与工具调用前防过渡口白规则
2027-01-02 v1.3.12 - feat(profiles): 中文强势档/偏弱档两档静态输出风格分级注入——一档 zh_lite 轻锁覆盖 qwen4/qwen3_8/deepseek_v4/glm/muse_glimmer，二档 zh_hard 硬锁覆盖 mistral5/llama4/gemma4；mistral5 原 [语言锁定] 升级为硬锁并继承去重标记，[中文自然表达规范] 与 [工具调用纪律] 原样保留
2027-01-02 v1.3.13 - fix(launcher,gateway,stop): 命名互斥锁防重复托盘、以真实运行引擎校正模型状态并破除同名切换短路、停服优先优雅 icon.stop 清理托盘
