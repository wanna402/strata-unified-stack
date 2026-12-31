# -*- coding: utf-8 -*-
"""
Strata 统一极客暗夜监控大屏（零第三方依赖）
- 五区同域聚合布局：顶栏与硬件引擎总览 → 性能 4 卡 → 队列与槽位 → 账本与自适应策略 → 集群 Mesh 与端口矩阵
- 速度卡片采用“当前连贯任务窗口（Burst）”Token 加权均速与有效峰值，与 Mesh 本机卡片共用同一数据源
- 投机解码卡片按 /metrics.engine.drafting 动态识别 DFlash-2 / MTP，零硬编码节点/模型/容量
"""

import html as _html

DASHBOARD_HTML = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Strata 统一推理栈 · 实时算力与集群治理大屏</title>
<style>
  :root {
    --bg: #060911;
    --card-bg: rgba(13, 19, 33, 0.78);
    --card-hover-bg: rgba(18, 27, 46, 0.92);
    --border: rgba(56, 189, 248, 0.16);
    --border-hover: rgba(56, 189, 248, 0.45);
    --accent: #00f0ff;
    --accent-blue: #38bdf8;
    --accent-green: #00ff9d;
    --accent-purple: #b026ff;
    --accent-orange: #ff9900;
    --accent-red: #ff3366;
    --accent-yellow: #facc15;
    --text: #f1f5f9;
    --text-muted: #8493a8;
    --mono: 'JetBrains Mono', 'Cascadia Code', 'Consolas', monospace;
  }
  * { box-sizing: border-box; margin: 0; padding: 0; }
  body {
    background-color: var(--bg);
    color: var(--text);
    font-family: 'Inter', 'Segoe UI', 'Microsoft YaHei', sans-serif;
    padding: 18px 20px 28px;
    min-height: 100vh;
    background-image:
      radial-gradient(circle at 14px 14px, rgba(56, 189, 248, 0.045) 1px, transparent 1px),
      radial-gradient(circle at 48% 0%, rgba(0, 240, 255, 0.08) 0%, transparent 56%),
      radial-gradient(circle at 100% 100%, rgba(176, 38, 255, 0.08) 0%, transparent 56%);
    background-size: 24px 24px, 100% 100%, 100% 100%;
    overflow-x: hidden;
  }
  @keyframes pulse {
    0% { transform: scale(1); opacity: 1; }
    50% { transform: scale(1.35); opacity: 0.45; }
    100% { transform: scale(1); opacity: 1; }
  }
  .container { max-width: 1460px; margin: 0 auto; display: flex; flex-direction: column; gap: 14px; }
  .zone { display: flex; flex-direction: column; gap: 12px; min-width: 0; }

  /* 区 1: 顶栏与硬件引擎总览条 */
  .header {
    display: flex; justify-content: space-between; align-items: center;
    padding: 12px 18px; background: rgba(10, 15, 26, 0.88);
    backdrop-filter: blur(18px); border: 1px solid var(--border);
    border-radius: 15px; gap: 12px; flex-wrap: nowrap;
    box-shadow: 0 8px 30px rgba(0,0,0,0.58), inset 0 1px 0 rgba(255,255,255,0.06);
  }
  .title {
    font-size: 18px; font-weight: 800; color: #fff;
    display: flex; align-items: center; gap: 9px; white-space: nowrap; flex-shrink: 0;
  }
  .header-actions {
    display: flex; align-items: center; gap: 7px; flex-wrap: nowrap;
    min-width: 0; justify-content: flex-end;
  }
  .model-pill { max-width: 400px; overflow: hidden; }
  .model-pill strong { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; max-width: 240px; display: inline-block; vertical-align: bottom; }
  @media (max-width: 1240px) {
    .header { flex-wrap: wrap; }
    .header-actions { flex-wrap: wrap; justify-content: flex-start; width: 100%; }
  }

  .badge {
    background: rgba(0, 240, 255, 0.12); color: var(--accent);
    font-size: 11px; padding: 3px 8px; border-radius: 6px;
    border: 1px solid rgba(0, 240, 255, 0.34); font-family: var(--mono);
    white-space: nowrap; flex-shrink: 0;
  }
  .badge-ok { background: rgba(0,255,157,0.12); color: var(--accent-green); border-color: rgba(0,255,157,0.4); }
  .badge-warn { background: rgba(250,204,21,0.14); color: var(--accent-yellow); border-color: rgba(250,204,21,0.45); }
  .badge-err { background: rgba(255,51,102,0.14); color: var(--accent-red); border-color: rgba(255,51,102,0.45); }
  .badge-muted { background: rgba(148,163,184,0.12); color: #cbd5e1; border-color: rgba(148,163,184,0.28); }
  .btn {
    background: rgba(255,255,255,0.05); border: 1px solid rgba(255,255,255,0.14); color: #e2e8f0;
    padding: 6px 11px; border-radius: 8px; cursor: pointer; font-size: 11.5px; font-weight: 600;
    font-family: var(--mono); text-decoration: none; transition: all 0.2s;
    white-space: nowrap; flex-shrink: 0; display: inline-flex; align-items: center; gap: 5px;
  }
  .btn:hover { background: rgba(0,240,255,0.15); border-color: var(--accent); color: #fff; }
  .btn:disabled { opacity: 0.55; cursor: not-allowed; }
  .btn-update { border-color: rgba(0,240,255,0.35); color: #e0faff; }
  .btn-update.has-update { border-color: rgba(250,204,21,0.7); box-shadow: 0 0 12px rgba(250,204,21,0.22); }

  .update-bar-panel {
    background: rgba(10, 15, 26, 0.90); border: 1px solid rgba(0,240,255,0.28);
    border-radius: 12px; padding: 11px 16px;
    box-shadow: 0 8px 24px rgba(0,0,0,0.45);
  }
  .update-bar-track { width: 100%; height: 8px; background: rgba(255,255,255,0.09); border-radius: 4px; overflow: hidden; }
  .update-bar-fill { height: 100%; width: 0%; border-radius: 4px; background: linear-gradient(90deg, #38bdf8, #00f0ff); transition: width 0.35s ease; }
  .update-bar-fill.restarting { background: linear-gradient(90deg, #00f0ff, #b026ff); animation: pulse 1.6s infinite; }
  .update-bar-fill.success { background: linear-gradient(90deg, #00ff9d, #00f0ff); }
  .update-bar-fill.error { background: linear-gradient(90deg, #ff9900, #ff3366); }

  .pill {
    display: inline-flex; align-items: center; gap: 6px; padding: 5px 10px;
    border-radius: 8px; font-size: 11.5px; background: rgba(0,0,0,0.42);
    border: 1px solid var(--border); font-family: var(--mono);
    white-space: nowrap; flex-shrink: 0;
  }
  .dot { width: 8px; height: 8px; border-radius: 50%; display: inline-block; flex-shrink: 0; }
  .dot-green { background: var(--accent-green); box-shadow: 0 0 9px var(--accent-green); animation: pulse 2s infinite; }
  .dot-blue { background: var(--accent); box-shadow: 0 0 9px var(--accent); }
  .dot-orange { background: var(--accent-orange); box-shadow: 0 0 9px var(--accent-orange); }
  .dot-yellow { background: var(--accent-yellow); box-shadow: 0 0 9px var(--accent-yellow); }
  .dot-red { background: var(--accent-red); box-shadow: 0 0 9px var(--accent-red); }

  .hw-strip {
    background: rgba(10, 15, 26, 0.84); border: 1px solid rgba(0,255,157,0.22);
    border-radius: 14px; padding: 12px 18px;
    box-shadow: 0 8px 24px rgba(0,0,0,0.45);
  }
  .hw-top {
    display: flex; justify-content: space-between; align-items: center;
    gap: 14px; flex-wrap: wrap; font-size: 12.5px;
  }
  .hw-gpu-info { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; min-width: 0; }
  .hw-right { display: flex; align-items: center; gap: 12px; flex-wrap: wrap; font-family: var(--mono); font-size: 12px; }
  .hw-eng-box {
    display: inline-flex; align-items: center; gap: 8px;
    padding: 4px 10px; border-radius: 8px;
    background: rgba(0,0,0,0.45); border: 1px solid rgba(56,189,248,0.22);
    white-space: nowrap;
  }
  .hw-divider { color: rgba(255,255,255,0.2); }

  /* 区 2: 核心推理性能 4 卡 */
  .perf-grid {
    display: grid; grid-template-columns: repeat(4, minmax(0, 1fr));
    gap: 13px;
  }
  @media (max-width: 1120px) { .perf-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); } }
  @media (max-width: 640px) { .perf-grid { grid-template-columns: 1fr; } }

  .card {
    background: var(--card-bg); border: 1px solid var(--border);
    border-radius: 14px; padding: 15px 17px; position: relative; overflow: hidden;
    transition: all 0.2s; box-shadow: 0 8px 24px rgba(0,0,0,0.45); min-width: 0;
  }
  .card::before {
    content: ''; position: absolute; top: 0; left: 0; right: 0; height: 2px;
    background: linear-gradient(90deg, transparent, rgba(56,189,248,0.8), transparent); opacity: 0.45;
  }
  .card:hover { transform: translateY(-2px); border-color: var(--border-hover); background: var(--card-hover-bg); }
  .card-tag { position: absolute; top: 11px; right: 13px; font-family: var(--mono); font-size: 10px; color: rgba(255,255,255,0.24); }
  .card-label { font-size: 11.5px; color: var(--text-muted); font-weight: 600; margin-bottom: 5px; padding-right: 34px; }
  .card-value { font-size: 24px; font-weight: 800; font-family: var(--mono); margin: 5px 0 6px; white-space: nowrap; }
  .card-sub { font-size: 11.5px; color: var(--text-muted); line-height: 1.5; font-family: var(--mono); }
  .card-tip { cursor: help; border-bottom: 1px dashed rgba(56,189,248,0.32); display: inline-block; }

  /* 通用面板与双栏 */
  .panel {
    background: var(--card-bg); border: 1px solid var(--border);
    border-radius: 14px; padding: 16px 18px; min-width: 0;
    box-shadow: 0 8px 26px rgba(0,0,0,0.45);
  }
  .panel-title {
    font-size: 14px; font-weight: 700; margin-bottom: 12px;
    display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 8px;
  }
  .two-col { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 13px; }
  @media (max-width: 1024px) { .two-col { grid-template-columns: 1fr; } }

  /* 区 3: 队列准入 + 槽位水位 */
  .adm-strip {
    display: flex; align-items: center; gap: 10px; flex-wrap: wrap;
    padding: 8px 12px; margin-bottom: 11px; border-radius: 10px;
    background: rgba(0,0,0,0.38); border: 1px solid rgba(255,153,0,0.2);
    font-size: 12px; font-family: var(--mono);
  }
  .adm-kpi { display: inline-flex; align-items: center; gap: 5px; }
  .live-q-grid { display: grid; grid-template-columns: 1fr 1.2fr; gap: 10px; }
  @media (max-width: 720px) { .live-q-grid { grid-template-columns: 1fr; } }
  .live-q-box { background: rgba(0,0,0,0.40); border: 1px solid rgba(56,189,248,0.16); border-radius: 10px; padding: 10px 12px; min-height: 62px; }
  .live-q-item { display: flex; justify-content: space-between; align-items: center; gap: 8px; flex-wrap: wrap; font-size: 11.5px; font-family: var(--mono); padding: 4px 0; }
  .live-q-item:not(:last-child) { border-bottom: 1px solid rgba(255,255,255,0.06); }
  .mesh-tag { background: rgba(176,38,255,0.18); color: #d8b4fe; border: 1px solid rgba(176,38,255,0.45); border-radius: 4px; padding: 1px 5px; font-size: 10px; margin-left: 4px; }

  .slots-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(260px, 1fr)); gap: 11px; }
  .slot-card { background: rgba(0,0,0,0.40); border: 1px solid rgba(56,189,248,0.18); border-radius: 11px; padding: 12px 14px; display: flex; flex-direction: column; gap: 8px; }
  .slot-head { display: flex; justify-content: space-between; align-items: center; gap: 8px; font-size: 12.5px; font-weight: 700; }
  .slot-metrics { display: flex; justify-content: space-between; align-items: baseline; flex-wrap: wrap; gap: 6px; font-family: var(--mono); font-size: 12px; }
  .slot-bar-track { position: relative; width: 100%; height: 10px; background: rgba(255,255,255,0.09); border-radius: 5px; overflow: visible; }
  .slot-bar-fill { height: 100%; border-radius: 5px; background: linear-gradient(90deg, #00f0ff, #38bdf8); transition: width 0.3s; }
  .slot-bar-fill.warn { background: linear-gradient(90deg, #facc15, #ff9900); }
  .slot-bar-fill.crit { background: linear-gradient(90deg, #ff9900, #ff3366); }
  .slot-redline-mark { position: absolute; top: -3px; bottom: -3px; width: 2px; background: var(--accent-red); box-shadow: 0 0 7px var(--accent-red); border-radius: 1px; }
  .slot-foot { display: flex; justify-content: space-between; align-items: center; font-size: 11px; color: var(--text-muted); font-family: var(--mono); }

  /* 区 4: 业务通道分账 + 账本与自适应策略 + 流水与热力日历 */
  .channel-grid {
    display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 12px;
  }
  @media (max-width: 1024px) { .channel-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); } }
  @media (max-width: 640px) { .channel-grid { grid-template-columns: 1fr; } }
  .channel-card {
    container-type: inline-size;
    background: rgba(0,0,0,0.40); border: 1px solid rgba(56,189,248,0.2);
    border-radius: 12px; padding: 13px 15px; display: flex; flex-direction: column; gap: 8px;
    min-width: 0; position: relative; overflow: hidden;
  }
  .channel-card::before {
    content: ''; position: absolute; top: 0; left: 0; right: 0; height: 2px; opacity: 0.85;
  }
  .channel-card.ch-self::before { background: linear-gradient(90deg, #00f0ff, #38bdf8); }
  .channel-card.ch-game::before { background: linear-gradient(90deg, #00ff9d, #38bdf8); }
  .channel-card.ch-rental::before { background: linear-gradient(90deg, #ff9900, #b026ff); }
  .channel-card.ch-rental.paused { border-color: rgba(255,51,102,0.45); }
  .channel-head { display: flex; justify-content: space-between; align-items: center; gap: 8px; flex-wrap: wrap; }
  .channel-head h3 { font-size: 13.5px; font-weight: 700; color: #fff; margin: 0; }
  .channel-kpi-row { display: flex; justify-content: space-between; align-items: baseline; gap: 8px; flex-wrap: wrap; font-family: var(--mono); }
  .channel-tokens { font-size: 20px; font-weight: 800; color: #fff; }
  .channel-share { font-size: 12px; font-weight: 700; }
  .channel-bar { width: 100%; height: 6px; border-radius: 3px; background: rgba(255,255,255,0.08); overflow: hidden; }
  .channel-bar-fill { height: 100%; border-radius: 3px; transition: width 0.3s; }
  .channel-meta { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 4px 10px; font-size: 11.5px; font-family: var(--mono); color: var(--text-muted); }
  .channel-meta strong { color: #e2e8f0; font-weight: 600; }
  .ch-details { font-size: 11px; font-family: var(--mono); border-top: 1px dashed rgba(255,255,255,0.09); padding-top: 6px; }
  .ch-details summary { cursor: pointer; color: #94a3b8; user-select: none; list-style: none; }
  .ch-details summary::-webkit-details-marker { display: none; }
  .ch-details summary:hover { color: #e2e8f0; }
  .ch-sub-list { display: flex; flex-direction: column; gap: 4px; margin-top: 6px; }
  .ch-sub-row { display: flex; justify-content: space-between; align-items: center; gap: 8px; flex-wrap: wrap; color: #cbd5e1; padding: 3px 6px; border-radius: 6px; background: rgba(255,255,255,0.03); }
  .ch-badge {
    display: inline-flex; align-items: center; gap: 4px; padding: 2px 7px; border-radius: 5px;
    font-size: 11px; font-weight: 700; font-family: var(--mono); white-space: nowrap;
    border: 1px solid transparent;
  }
  .ch-badge-self { background: rgba(0,240,255,0.12); color: #00f0ff; border-color: rgba(0,240,255,0.32); }
  .ch-badge-game { background: rgba(0,255,157,0.12); color: #00ff9d; border-color: rgba(0,255,157,0.34); }
  .ch-badge-xiuxian { background: rgba(16,185,129,0.16); color: #34d399; border-color: rgba(52,211,153,0.42); }
  .ch-badge-tetris { background: rgba(56,189,248,0.16); color: #7dd3fc; border-color: rgba(125,211,252,0.42); }
  .ch-badge-rental { background: rgba(255,153,0,0.16); color: #ffb84d; border-color: rgba(255,153,0,0.45); }
  .table-region { overflow-x: auto; max-inline-size: 100%; container-type: inline-size; }
  .bill-summary-strip {
    display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 8px;
    padding: 8px 12px; margin-bottom: 10px; border-radius: 10px;
    background: rgba(0,255,157,0.05); border: 1px solid rgba(0,255,157,0.2);
    font-size: 12px; font-family: var(--mono);
  }
  .gpu-bar-wrap { width: 100%; height: 8px; background: rgba(255,255,255,0.09); border-radius: 4px; overflow: hidden; margin-top: 8px; }
  .gpu-bar-fill { height: 100%; background: linear-gradient(90deg, #00ff9d, #00f0ff); transition: width 0.3s; }
  .gpu-bar-fill.warn { background: linear-gradient(90deg, #facc15, #ff9900); }
  .gpu-bar-fill.crit { background: linear-gradient(90deg, #ff9900, #ff3366); }

  table { width: 100%; border-collapse: collapse; font-size: 12px; }
  th { text-align: left; padding: 8px 10px; color: var(--text-muted); border-bottom: 1px solid rgba(255,255,255,0.08); font-size: 11px; text-transform: uppercase; white-space: nowrap; }
  td { padding: 9px 10px; border-bottom: 1px solid rgba(255,255,255,0.04); font-family: var(--mono); color: #cbd5e1; }
  tr:hover td { background: rgba(0,240,255,0.035); color: #fff; }
  .auto-table th, .auto-table td { white-space: nowrap; padding: 8px; }
  .auto-table th:last-child, .auto-table td:last-child { text-align: right; }
  .auto-table td.auto-sampling { font-size: 11.5px; }
  .key-pill { background: rgba(0,240,255,0.12); color: var(--accent); padding: 2px 7px; border-radius: 5px; font-size: 11px; border: 1px solid rgba(0,240,255,0.28); white-space: nowrap; display: inline-block; }

  .heatmap-nav { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
  .btn-nav { background: rgba(255,255,255,0.05); border: 1px solid var(--border); color: #fff; padding: 4px 10px; border-radius: 6px; cursor: pointer; font-size: 12px; font-family: var(--mono); }
  .tab-pills { display: flex; gap: 4px; background: rgba(0,0,0,0.4); padding: 3px; border-radius: 8px; border: 1px solid var(--border); }
  .tab-pill { padding: 4px 10px; border-radius: 6px; font-size: 11.5px; color: var(--text-muted); cursor: pointer; border: none; background: transparent; font-family: var(--mono); }
  .tab-pill.active { background: var(--accent); color: #000; font-weight: 700; }
  .calendar-weekdays { display: grid; grid-template-columns: repeat(7, 1fr); text-align: center; font-size: 11px; color: var(--text-muted); margin-bottom: 6px; }
  .calendar-grid { display: grid; grid-template-columns: repeat(7, 1fr); gap: 6px; }
  .cal-square { height: 44px; border-radius: 8px; display: flex; flex-direction: column; align-items: center; justify-content: center; font-family: var(--mono); font-size: 12px; font-weight: 600; border: 1px solid rgba(255,255,255,0.06); }
  .cal-square.empty { background: transparent; border: none; }
  .cal-square.is-today { outline: 2px solid var(--accent); outline-offset: 2px; }
  .level-0 { background: #0e1422; color: #475569; }
  .level-1 { background: rgba(56,189,248,0.22); color: #bae6fd; }
  .level-2 { background: rgba(56,189,248,0.50); color: #fff; }
  .level-3 { background: rgba(0,255,157,0.65); color: #000; font-weight: 700; }
  .level-4 { background: #00ff9d; color: #000; font-weight: 800; box-shadow: 0 0 10px rgba(0,255,157,0.45); }

  /* 区 5: 集群 Mesh 与紧凑端口矩阵 */
  .mesh-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(310px, 1fr)); gap: 12px; margin-bottom: 13px; }
  .mesh-card {
    background: rgba(0,0,0,0.42); border: 1px solid rgba(56,189,248,0.2);
    border-radius: 12px; padding: 13px 15px; display: flex; flex-direction: column; gap: 5px;
  }
  .mesh-card.local { border-color: rgba(0,240,255,0.48); background: rgba(0,240,255,0.05); }
  .mesh-card.drift { border-color: rgba(250,204,21,0.55); background: rgba(250,204,21,0.05); }
  .mesh-card.offline { border-color: rgba(255,51,102,0.4); opacity: 0.85; }
  .mesh-kv { font-size: 11.5px; color: var(--text-muted); font-family: var(--mono); line-height: 1.55; }
  .ports-section { border-top: 1px solid rgba(255,255,255,0.08); padding-top: 12px; }
  .ports-head { display: flex; justify-content: space-between; align-items: center; margin-bottom: 9px; font-size: 12.5px; font-weight: 700; color: #e2e8f0; }
  .ports-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(260px, 1fr)); gap: 10px; }
  .port-box {
    display: flex; justify-content: space-between; align-items: center; gap: 12px; flex-wrap: wrap;
    background: rgba(255,255,255,0.03); border: 1px solid rgba(255,255,255,0.08);
    border-radius: 10px; padding: 9px 13px;
  }
  .port-url { font-size: 11.5px; color: #38bdf8; font-family: var(--mono); }
</style>
</head>
<body>
<div class="container">
  <!-- 区 1 · 顶部全局栏与硬件总览条 -->
  <section id="zone-top" class="zone">
    <div class="header">
      <div class="title">
        <span class="dot dot-blue" style="width:10px;height:10px;"></span>
        <span>Strata 统一推理栈</span>
        <span class="badge" id="node-badge">__NODE_ID__ · __NODE_ROLE__</span>
      </div>
      <div class="header-actions">
        <div class="pill model-pill" style="border-color:rgba(0,240,255,0.35);">
          <span class="dot dot-green" id="engine-dot"></span>
          <strong id="hdr-model" style="color:#fff;">探测中...</strong>
          <span class="badge" id="hdr-family" style="padding:2px 6px;">-</span>
        </div>
        <div class="pill"><span class="dot dot-blue" id="mesh-dot"></span><span id="hdr-mesh">Mesh: 探测中</span></div>
        <a href="__BACKEND_URL__/" target="_blank" class="btn">💬 原生 WebUI</a>
        <button class="btn" onclick="refreshAll()">⚡ 刷新</button>
        <button class="btn btn-update" id="btn-update-gw" onclick="triggerGatewayUpdate(false)">🔄 一键更新网关<span id="update-new-badge" class="badge badge-warn" style="display:none;margin-left:4px;padding:1px 5px;font-size:10px;">待同步</span></button>
        <button class="btn" onclick="exportStats()">📦 导出 JSON</button>
      </div>
    </div>

    <div class="update-bar-panel" id="update-bar-panel" style="display:none;">
      <div style="display:flex;justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap;font-size:12px;margin-bottom:7px;">
        <span id="update-bar-msg" style="color:var(--text);">准备检查更新...</span>
        <span id="update-bar-pct" style="font-family:var(--mono);color:var(--accent);font-weight:700;">0%</span>
      </div>
      <div class="update-bar-track"><div class="update-bar-fill" id="update-bar-fill"></div></div>
    </div>

    <div class="hw-strip" id="gpu-strip-panel">
      <div class="hw-top">
        <div class="hw-gpu-info">
          <span class="dot dot-orange" id="gpu-dot"></span>
          <strong>🎮 <span id="gpu-strip-name">NVIDIA GPU 实时监控</span></strong>
          <span id="gpu-strip-meta" style="color:var(--text-muted);font-family:var(--mono);font-size:12px;">-</span>
        </div>
        <div class="hw-right">
          <span style="color:#00f0ff;font-weight:700;" id="gpu-strip-vram">-</span>
          <div class="hw-eng-box" id="hw-eng-box">
            <span class="dot dot-red" id="hw-eng-dot"></span>
            <span style="color:var(--text-muted);">引擎</span>
            <strong id="c-eng" style="color:#fff;">OFFLINE</strong>
            <span class="hw-divider">|</span>
            <span id="c-eng-ver" style="color:#38bdf8;">v-</span>
            <span class="hw-divider">|</span>
            <span id="c-eng-uptime" style="color:var(--text-muted);">运行 -</span>
          </div>
        </div>
      </div>
      <div class="gpu-bar-wrap"><div class="gpu-bar-fill" id="gpu-bar-fill" style="width:0%;"></div></div>
    </div>
  </section>

  <!-- 区 2 · 核心推理性能区（4 张等宽卡片一行） -->
  <section id="zone-perf" class="zone">
    <div class="perf-grid">
      <div class="card" id="card-prefill">
        <div class="card-tag">//01</div>
        <div class="card-label">⚡ Prefill 预填速度</div>
        <div class="card-value" id="c-prefill" style="color:var(--accent);">--</div>
        <div class="card-sub"><span id="c-prefill-sub" class="card-tip">本轮均速 -- (0次) | 峰值 --</span></div>
      </div>
      <div class="card" id="card-decode">
        <div class="card-tag">//02</div>
        <div class="card-label">🔥 Decode 吐字速度</div>
        <div class="card-value" id="c-decode" style="color:var(--accent-green);">--</div>
        <div class="card-sub"><span id="c-decode-sub" class="card-tip">本轮均速 -- (0次) | 峰值 --</span></div>
      </div>
      <div class="card" id="card-spec">
        <div class="card-tag">//03</div>
        <div class="card-label" id="c-spec-label">🚀 投机解码采纳率</div>
        <div class="card-value" id="c-spec" style="color:var(--accent-purple);">-</div>
        <div class="card-sub" id="c-spec-sub">来自 /metrics 投机草稿统计</div>
      </div>
      <div class="card" id="card-guard">
        <div class="card-tag">//04</div>
        <div class="card-label">🛡️ 缓存与安全防护</div>
        <div class="card-value" id="c-guard" style="color:var(--accent-yellow);">KV 命中 0.0%</div>
        <div class="card-sub" id="c-guard-sub">裁剪 0 次 (省 0 tok) | 循环拦截 0 | 补刀 0</div>
      </div>
    </div>
  </section>

  <!-- 区 3 · 调度、队列与槽位运行区（双栏并排） -->
  <section id="zone-runtime" class="zone two-col">
    <div class="panel" id="live-queue-panel">
      <div class="panel-title">
        <span>🚦 队列与准入调度</span>
        <span id="live-q-summary" class="badge">同步中...</span>
      </div>
      <div class="adm-strip">
        <span class="adm-kpi" style="color:var(--accent-orange);">等待: <strong id="c-queue">0</strong></span>
        <span class="hw-divider">|</span>
        <span class="adm-kpi">持槽: <strong id="c-queue-holder" style="color:#fff;">空闲</strong></span>
        <span class="hw-divider">|</span>
        <span class="adm-kpi">P2 提权: <strong id="c-queue-boosts" style="color:var(--accent-yellow);">0 次</strong></span>
        <span class="hw-divider">|</span>
        <span class="adm-kpi" style="color:var(--text-muted);">并发上限: <strong id="c-queue-slots" style="color:#38bdf8;">-</strong></span>
      </div>
      <div class="live-q-grid">
        <div class="live-q-box">
          <div style="font-size:11px;color:var(--text-muted);margin-bottom:6px;font-weight:600;">正在执行 (Active)</div>
          <div id="live-active-list"><span style="color:var(--text-muted);font-size:12px;">当前空闲</span></div>
        </div>
        <div class="live-q-box">
          <div style="font-size:11px;color:var(--text-muted);margin-bottom:6px;font-weight:600;">排队等待 (Waiting)</div>
          <div id="live-waiting-list"><span style="color:#00ff9d;font-size:12px;">✅ 当前队列空闲</span></div>
        </div>
      </div>
    </div>

    <div class="panel" id="slots-panel">
      <div class="panel-title">
        <span>🧠 实时槽位与上下文水位</span>
        <span id="slots-ts" class="badge">探测中...</span>
      </div>
      <div class="slots-grid" id="slots-grid"><div style="color:var(--text-muted);font-size:12px;">暂无槽位数据</div></div>
    </div>
  </section>

  <!-- 区 4 · 业务通道分账、算力账本与自适应策略区 -->
  <section id="zone-billing" class="zone">
    <div class="panel" id="channel-panel">
      <div class="panel-title">
        <span>📊 业务通道用量分账</span>
        <span style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
          <span id="rental-status-pill" class="badge badge-muted">出租状态探测中...</span>
          <div class="tab-pills" role="tablist" aria-label="分账统计维度">
            <button type="button" class="tab-pill active" id="ch-scope-today" onclick="setChannelScope('today', this)">今日</button>
            <button type="button" class="tab-pill" id="ch-scope-all" onclick="setChannelScope('all_time', this)">历史累计</button>
          </div>
        </span>
      </div>
      <div class="channel-grid" id="channel-grid">
        <article class="channel-card ch-self"><header class="channel-head"><h3>个人自用</h3><span class="badge">加载中</span></header></article>
      </div>
    </div>

    <div class="two-col">
      <div class="panel">
        <div class="panel-title">
          <span>💳 今日分 Key 算力账本</span>
          <span style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;">
            <span id="hud-tier" class="badge">-</span>
            <span id="bill-total-tag" style="font-size:11px;color:var(--accent-green);font-family:var(--mono);">-</span>
          </span>
        </div>
        <div class="bill-summary-strip">
          <span>💰 今日 <strong id="hud-today-cny" style="color:#00ff9d;">¥0.0000</strong> (<span id="hud-today-usd" style="color:#38bdf8;">$0.0000</span>) · 本月 <strong id="hud-month-cny" style="color:#00f0ff;">¥0.0000</strong></span>
          <span style="color:var(--text-muted);">今日请求 <strong id="hud-today-calls" style="color:#fff;">0</strong> · 基准 <span id="hud-standard">DeepSeek-V4.1-Flash</span></span>
        </div>
        <div style="overflow-x:auto;">
          <table>
            <thead><tr><th>调用方</th><th>次数</th><th>输入 / 输出 (命中)</th><th>虚拟费用 (CNY/USD)</th></tr></thead>
            <tbody id="bill-tbody"></tbody>
          </table>
        </div>
      </div>
      <div class="panel">
        <div class="panel-title">
          <span>🎯 多维自适应 8 档命中分布</span>
          <span id="auto-tier-tag" class="badge">-</span>
        </div>
        <div style="overflow-x:auto;">
          <table class="auto-table">
            <thead><tr><th>档位</th><th>effort / 思考预算</th><th>采样</th><th>命中次数</th></tr></thead>
            <tbody id="auto-tbody"></tbody>
          </table>
        </div>
      </div>
    </div>

    <div class="panel">
      <div class="panel-title"><span>📜 最近请求实时流水</span><span id="recent-tag" style="font-size:11px;color:var(--text-muted);font-family:var(--mono);">-</span></div>
      <div tabindex="0" role="region" aria-label="最近请求实时流水" class="table-region">
        <table>
          <thead><tr><th>时间</th><th>通道</th><th>调用方 / 来源</th><th>路由</th><th>档位 / 任务</th><th>输入 / 输出 (缓存)</th><th>状态</th><th>TTFT / TPS</th><th>耗时</th></tr></thead>
          <tbody id="recent-tbody"></tbody>
        </table>
      </div>
    </div>

    <div class="panel">
      <div class="panel-title">
        <span>📅 月度算力热力日历</span>
        <div class="heatmap-nav">
          <div class="tab-pills">
            <button class="tab-pill active" onclick="setMetric('tokens', this)">Tokens</button>
            <button class="tab-pill" onclick="setMetric('calls', this)">请求数</button>
            <button class="tab-pill" onclick="setMetric('cost', this)">虚拟价值</button>
          </div>
          <button class="btn-nav" onclick="shiftMonth(-1)">◀ 上月</button>
          <span id="cal-label" style="font-family:var(--mono);font-size:12px;min-width:80px;text-align:center;">-</span>
          <button class="btn-nav" onclick="shiftMonth(1)">下月 ▶</button>
        </div>
      </div>
      <div class="calendar-weekdays"><div>日</div><div>一</div><div>二</div><div>三</div><div>四</div><div>五</div><div>六</div></div>
      <div class="calendar-grid" id="cal-grid"></div>
    </div>
  </section>

  <!-- 区 5 · 集群 Mesh 与节点运维信息区（统一放底部） -->
  <section id="zone-cluster" class="zone">
    <div class="panel">
      <div class="panel-title">
        <span>🌐 多机算力集群 Mesh 与代码指纹对账</span>
        <span style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;">
          <span id="mesh-fp-badge" class="badge badge-muted">v- · Git - · SHA -</span>
          <span id="mesh-isolation-badge" class="badge">隔离状态检查中...</span>
          <span id="mesh-sync-summary" class="badge">检测中...</span>
        </span>
      </div>
      <div class="mesh-grid" id="mesh-grid"></div>
      <div class="ports-section">
        <div class="ports-head">
          <span>🔌 服务端口矩阵</span>
          <span id="ports-ts" style="font-size:11px;color:var(--text-muted);font-family:var(--mono);">-</span>
        </div>
        <div class="ports-grid" id="ports-grid"></div>
      </div>
    </div>
  </section>
</div>

<script>
let statsCache = null;
let calMetric = 'tokens';
let channelScope = 'today';
const chDetailsOpen = { 'local-game': null, 'rental': null };
let calYear = new Date().getFullYear();
let calMonth = new Date().getMonth();

function setChannelScope(scope, el) {
  channelScope = scope === 'all_time' ? 'all_time' : 'today';
  const b1 = document.getElementById('ch-scope-today');
  const b2 = document.getElementById('ch-scope-all');
  if (b1) b1.classList.toggle('active', channelScope === 'today');
  if (b2) b2.classList.toggle('active', channelScope === 'all_time');
  if (statsCache) renderChannelBilling(statsCache.channel_billing || {}, statsCache.rental_status || {});
}

function fmtTokCompactSafe(n) {
  n = Number(n) || 0;
  if (n >= 1000000) return (n / 1000000).toFixed(2) + 'M';
  if (n >= 1000) return (n / 1000).toFixed(1) + 'K';
  return String(n);
}

function renderChannelBadge(r) {
  const ch = String((r && r.channel) || 'self');
  const sub = String((r && r.channel_sub) || ch);
  let cls = 'ch-badge-self';
  let txt = String((r && r.channel_label) || '自用');
  if (ch === 'local-game') {
    if (sub === 'local-game:xiuxian') { cls = 'ch-badge-xiuxian'; if (!r.channel_label) txt = '游戏·修仙'; }
    else if (sub === 'local-game:tetris') { cls = 'ch-badge-tetris'; if (!r.channel_label) txt = '游戏·方块'; }
    else { cls = 'ch-badge-game'; if (!r.channel_label) txt = '本地游戏'; }
  } else if (ch === 'rental') {
    cls = 'ch-badge-rental';
    if (!r.channel_label) txt = '算力租用';
  }
  return `<span class="ch-badge ${cls}" title="${esc(sub)}">${esc(txt)}</span>`;
}

function renderChannelBilling(cb, rentalStatus) {
  const grid = document.getElementById('channel-grid');
  const pill = document.getElementById('rental-status-pill');
  if (!grid) return;
  const scopeData = (cb && cb[channelScope]) || {};
  const rs = rentalStatus || {};
  const rentOpen = rs.enabled !== false;
  const rData = scopeData.rental || {};
  const rlCnt = Number(rData.calls_rate_limited || 0) + Number(rData.calls_rejected || 0);
  if (pill) {
    pill.className = rentOpen ? 'badge badge-ok' : 'badge badge-err';
    pill.innerText = rentOpen
      ? `出租已开启 · 限流 ${rs.rpm_limit != null ? rs.rpm_limit : 20}/分 · 上限 ${rs.max_tokens_cap != null ? rs.max_tokens_cap : 2048} tok${rlCnt > 0 ? ' · 拦截 ' + rlCnt : ''}`
      : `出租已暂停 (503)${rlCnt > 0 ? ' · 拦截 ' + rlCnt : ''}`;
  }
  const defs = [
    { key: 'self', title: '👤 个人自用', prio: 'P0/原级', cls: 'ch-self', color: '#00f0ff', subTitle: '通道说明：Hermes / Claude / Codex / 自用 Key' },
    { key: 'local-game', title: '🎮 本地游戏', prio: 'P1', cls: 'ch-game', color: '#00ff9d', subTitle: '游戏子标签明细 (X-Game-Id)' },
    { key: 'rental', title: '💸 算力租用', prio: 'P2 闲时', cls: 'ch-rental' + (rentOpen ? '' : ' paused'), color: '#ff9900', subTitle: '租户 / 卡密明细 (X-Rental-Id)' },
  ];
  grid.innerHTML = defs.map(def => {
    const b = scopeData[def.key] || {};
    const calls = Number(b.calls || 0);
    const ok = Number(b.calls_ok || 0);
    const fail = Number(b.calls_failed || 0);
    const rl = Number(b.calls_rate_limited || 0);
    const rej = Number(b.calls_rejected || 0);
    const pt = Number(b.prompt_tokens || 0);
    const ct = Number(b.completion_tokens || 0);
    const tot = Number(b.total_tokens || (pt + ct));
    const share = Number(b.token_share_pct || 0);
    const avgMs = Number(b.avg_latency_ms || 0);
    const cny = Number(b.cost_cny || 0);
    const subs = b.sub_tags && typeof b.sub_tags === 'object' ? Object.entries(b.sub_tags) : [];
    const subTip = subs.length
      ? subs.map(([sk, sv]) => `${sv.label || sk}: ${sv.calls_ok || 0}次 / ${fmtTokCompactSafe(sv.total_tokens)} tok`).join(' | ')
      : '';
    const extraBadge = def.key === 'rental'
      ? `<span class="badge ${rentOpen ? 'badge-ok' : 'badge-err'}">${rentOpen ? '开启' : '已暂停'}</span>`
      : `<span class="badge badge-muted">${esc(def.prio)}</span>`;
    const isOpen = chDetailsOpen[def.key] !== null ? Boolean(chDetailsOpen[def.key]) : (subs.length > 0);
    const subBlock = def.key === 'self'
      ? `<div class="ch-details" style="color:var(--text-muted);">${esc(def.subTitle)}</div>`
      : `<details class="ch-details"${isOpen ? ' open' : ''} ontoggle="chDetailsOpen['${def.key}']=this.open">
           <summary>▾ ${esc(def.subTitle)} (${subs.length})</summary>
           <div class="ch-sub-list">
             ${subs.length ? subs.map(([sk, sv]) =>
               `<div class="ch-sub-row"><span>${esc(sv.label || sk)}</span><span><b>${fmt(sv.calls)}</b> 次 (成功 ${fmt(sv.calls_ok)}${sv.calls_failed ? '/败 ' + fmt(sv.calls_failed) : ''}) · ${fmtTokCompactSafe(sv.total_tokens)} tok</span></div>`
             ).join('') : '<div class="ch-sub-row" style="color:var(--text-muted);">暂无子标签记录</div>'}
           </div>
         </details>`;
    const blockedTxt = def.key === 'rental' ? ` / 限流 ${fmt(rl)} / 拒 ${fmt(rej)}` : (rl > 0 ? ` / 限流 ${fmt(rl)}` : '');
    return `<article class="channel-card ${def.cls}"${subTip ? ` title="${esc(subTip)}"` : ''}>
      <header class="channel-head"><h3>${def.title}</h3>${extraBadge}</header>
      <div class="channel-kpi-row">
        <strong class="channel-tokens" style="color:${def.color};">${fmt(tot)} <span style="font-size:11px;font-weight:400;color:var(--text-muted);">tok</span></strong>
        <span class="channel-share" style="color:${def.color};">占比 ${share.toFixed(1)}%</span>
      </div>
      <div class="channel-bar"><div class="channel-bar-fill" style="width:${Math.min(100, Math.max(0, share)).toFixed(1)}%;background:${def.color};"></div></div>
      <div class="channel-meta">
        <span>请求: <strong>${fmt(calls)}</strong> (成 ${fmt(ok)} / 败 ${fmt(fail)}${blockedTxt})</span>
        <span>均耗: <strong>${avgMs > 0 ? avgMs.toFixed(0) + 'ms' : '-'}</strong></span>
        <span>入/出: <strong>${fmtTokCompactSafe(pt)} / ${fmtTokCompactSafe(ct)}</strong></span>
        <span>估费: <strong>¥${cny.toFixed(4)}</strong></span>
      </div>
      ${subBlock}
    </article>`;
  }).join('');
}

function esc(s) {
  return String(s == null ? '' : s).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}
function fmt(n) { return (Number(n) || 0).toLocaleString(); }
function fmtCtx(n) { n = Number(n) || 0; return n > 0 ? Math.round(n / 1024) + 'K' : '-'; }
function fmtUptime(s) {
  s = Math.max(0, Math.floor(Number(s) || 0));
  if (s >= 3600) return `${Math.floor(s / 3600)}h ${Math.floor((s % 3600) / 60)}m`;
  if (s >= 60) return `${Math.floor(s / 60)}m ${s % 60}s`;
  return `${s}s`;
}
function resolveSpecLabel(sm, modelFamily) {
  const drafting = String((sm && sm.drafting) || '').toLowerCase();
  if (/dflash[-_]?2/.test(drafting)) return 'DFlash-2';
  if (/dflash/.test(drafting)) return 'DFlash';
  if (/mtp/.test(drafting)) return 'MTP';
  if (drafting) return String(sm.drafting);
  if (String(modelFamily || '').toLowerCase() === 'muse_glimmer') return 'DFlash-2';
  if (Number((sm && sm.mtp) || 0) > 0) return 'MTP';
  if (Number((sm && sm.spec) || 0) > 0) return `Spec-${sm.spec}`;
  return '';
}
function buildSpeedTooltip(kind, spd, avg, max, maxAt, samples, tokens, sec, tAvg, tMax, tSamples, tTokens) {
  const winMin = Math.round((Number(spd.window_timeout_s) || 300) / 60);
  const winMax = Number(spd.window_max_samples) || 20;
  const gates = spd.min_gates || {};
  const gateTxt = kind === 'prefill'
    ? `门槛: prompt_eval >= ${gates.prefill_tokens || 64} tok 且 prefill >= ${gates.prefill_ms || 50}ms`
    : `门槛: eval >= ${gates.decode_tokens || 16} tok 且 decode >= ${gates.decode_ms || 100}ms`;
  const lines = [
    `连贯任务窗口 (间隔 ≤${winMin} 分钟 · 最多近 ${winMax} 笔 · Token 加权平均)`,
    `${gateTxt}`,
  ];
  if (samples > 0) {
    const span = Number(spd.burst_span_s || 0).toFixed(1);
    const idle = spd.burst_idle_s != null ? `${Number(spd.burst_idle_s).toFixed(0)}s` : '-';
    lines.push(`本轮累计: ${fmt(tokens)} tok / ${Number(sec || 0).toFixed(2)}s (${samples} 笔) · 跨度 ${span}s · 距上次 ${idle}`);
    lines.push(`本轮均速: ${avg != null ? avg.toFixed(1) : '--'} tok/s · 峰值: ${max != null ? max.toFixed(1) : '--'} tok/s${maxAt ? ' @ ' + maxAt : ''}`);
  } else {
    lines.push('本轮窗口: 暂无达标样本');
  }
  lines.push(`今日参考: 均速 ${tAvg != null ? tAvg.toFixed(1) : '--'} | 峰值 ${tMax != null ? tMax.toFixed(1) : '--'} | ${fmt(tSamples || 0)} 笔 | ${fmt(tTokens || 0)} tok`);
  return lines.join('\\n');
}

function setMetric(m, el) {
  calMetric = m;
  document.querySelectorAll('.tab-pill').forEach(b => b.classList.remove('active'));
  if (el) el.classList.add('active');
  if (statsCache) renderCalendar(statsCache.billing_all || {});
}
function shiftMonth(delta) {
  calMonth += delta;
  if (calMonth < 0) { calMonth = 11; calYear -= 1; }
  if (calMonth > 11) { calMonth = 0; calYear += 1; }
  if (statsCache) renderCalendar(statsCache.billing_all || {});
}

function renderCalendar(billAll) {
  document.getElementById('cal-label').innerText = `${calYear}-${String(calMonth + 1).padStart(2, '0')}`;
  const first = new Date(calYear, calMonth, 1).getDay();
  const days = new Date(calYear, calMonth + 1, 0).getDate();
  const today = new Date().toISOString().slice(0, 10);

  function dayAgg(key) {
    const bucket = billAll[key] || {};
    let calls = 0, tok = 0, cny = 0, usd = 0;
    Object.values(bucket).forEach(r => {
      if (!r || typeof r !== 'object') return;
      calls += Number(r.calls || 0);
      tok += Number(r.prompt_tokens || 0) + Number(r.completion_tokens || 0);
      const rc = Number(r.cost_cny || 0);
      cny += rc;
      usd += r.cost_usd != null ? Number(r.cost_usd) : rc * 0.15;
    });
    return { calls, tok, cny, usd };
  }

  let maxV = 1;
  for (let d = 1; d <= days; d++) {
    const k = `${calYear}-${String(calMonth + 1).padStart(2, '0')}-${String(d).padStart(2, '0')}`;
    const a = dayAgg(k);
    const v = calMetric === 'calls' ? a.calls : (calMetric === 'cost' ? a.cny : a.tok);
    if (v > maxV) maxV = v;
  }

  let html = '';
  for (let i = 0; i < first; i++) html += '<div class="cal-square empty"></div>';
  for (let d = 1; d <= days; d++) {
    const k = `${calYear}-${String(calMonth + 1).padStart(2, '0')}-${String(d).padStart(2, '0')}`;
    const a = dayAgg(k);
    const v = calMetric === 'calls' ? a.calls : (calMetric === 'cost' ? a.cny : a.tok);
    let lvl = 0;
    if (v > 0) {
      const r = v / maxV;
      lvl = r > 0.75 ? 4 : r > 0.45 ? 3 : r > 0.15 ? 2 : 1;
    }
    const sub = v > 0 ? (calMetric === 'cost' ? '¥' + v.toFixed(2) : (v >= 10000 ? (v / 10000).toFixed(1) + 'w' : v)) : '-';
    html += `<div class="cal-square level-${lvl} ${k === today ? 'is-today' : ''}" title="${k}: 请求 ${a.calls} | Tokens ${fmt(a.tok)} | ¥${a.cny.toFixed(4)} ($${a.usd.toFixed(4)})"><span>${d}</span><span style="font-size:9px;opacity:0.85;">${sub}</span></div>`;
  }
  document.getElementById('cal-grid').innerHTML = html;
}

function exportStats() {
  if (!statsCache) return;
  const blob = new Blob([JSON.stringify(statsCache, null, 2)], { type: 'application/json' });
  const a = document.createElement('a');
  a.href = URL.createObjectURL(blob);
  a.download = `strata_stats_${new Date().toISOString().slice(0,10)}.json`;
  a.click();
}

function parseVerTuple(raw) {
  const s = String(raw || '').trim();
  const m = /^(\\d+)\\.(\\d+)\\.(\\d+)$/.exec(s);
  return m ? [Number(m[1]), Number(m[2]), Number(m[3])] : null;
}
function cmpVerTuple(a, b) {
  for (let i = 0; i < 3; i++) {
    if (a[i] !== b[i]) return a[i] < b[i] ? -1 : 1;
  }
  return 0;
}
function evalPeerSyncClient(local, p) {
  if (!p.online) return 'offline';
  if (local.pending_restart || p.pending_restart) return 'pending_restart';
  const pTup = parseVerTuple(p.version);
  if (!pTup) return 'legacy';
  const lTup = parseVerTuple(local.version);
  const pSha = (p.core_sha256 && p.core_sha256 !== '-') ? String(p.core_sha256) : '';
  const lSha = (local.core_sha256 && local.core_sha256 !== '-') ? String(local.core_sha256) : '';
  if (!lTup) return (pSha && pSha === lSha) ? 'synced' : 'drift';
  const cmp = cmpVerTuple(pTup, lTup);
  if (cmp < 0) return 'behind';
  if (cmp > 0) return 'ahead';
  return (!pSha || pSha !== lSha) ? 'sha_mismatch' : 'synced';
}

function renderMesh(mesh, meta) {
  const grid = document.getElementById('mesh-grid');
  const sum = document.getElementById('mesh-sync-summary');
  const hDot = document.getElementById('mesh-dot');
  const hTxt = document.getElementById('hdr-mesh');
  const fpBadge = document.getElementById('mesh-fp-badge');
  if (!mesh || !mesh.local) return;
  const local = mesh.local;
  const peers = mesh.peers || [];
  const lVer = local.version ? String(local.version) : '';

  if (fpBadge) {
    const gTxt = (local.git_commit || '-') + (local.git_dirty ? '*' : '');
    const fam = (meta && meta.model_family) || local.model_family || '-';
    const vTxt = local.pending_restart
      ? `${lVer ? 'v' + lVer : '未知'} → ⏳待重启${local.disk_version && local.disk_version !== local.version ? ' v' + local.disk_version : ''}`
      : (lVer ? 'v' + lVer : '-');
    fpBadge.innerText = `${vTxt} · Git ${gTxt} · SHA ${local.core_sha256 || '-'} · ${fam}`;
  }

  const isoBadge = document.getElementById('mesh-isolation-badge');
  if (isoBadge) {
    if (mesh.cluster_configured) {
      isoBadge.className = 'badge badge-ok';
      isoBadge.innerText = `🔒 集群已隔离: ${mesh.cluster_id || '-'}`;
    } else {
      isoBadge.className = 'badge badge-warn';
      isoBadge.innerText = '⚠️ 未配置集群暗号 (本地隔离)';
    }
  }

  const onlinePeers = peers.filter(p => p.online).length;
  const peerStatuses = peers.map(p => ({ p, sync: evalPeerSyncClient(local, p) }));
  const hasPending = Boolean(mesh.has_pending_restart || local.pending_restart || peerStatuses.some(x => x.sync === 'pending_restart'));
  const hasPeerDrift = Boolean(mesh.has_drift || peerStatuses.some(x => ['drift', 'behind', 'ahead', 'sha_mismatch', 'legacy'].includes(x.sync)));
  const updBtn = document.getElementById('btn-update-gw');
  const updBadge = document.getElementById('update-new-badge');
  if (updBtn && updBadge) {
    updBtn.classList.toggle('has-update', hasPeerDrift);
    updBadge.style.display = hasPeerDrift ? 'inline-block' : 'none';
  }
  if (hasPending) {
    sum.className = 'badge badge-warn';
    sum.innerText = '⏳ 待重启生效';
    hDot.className = 'dot dot-yellow';
    hTxt.innerText = 'Mesh: 待重启';
  } else if (hasPeerDrift) {
    sum.className = 'badge badge-warn';
    sum.innerText = '⚠️ 检测到版本差异';
    hDot.className = 'dot dot-yellow';
    hTxt.innerText = `Mesh: 差异 (${onlinePeers}/${peers.length})`;
  } else {
    sum.className = 'badge badge-ok';
    sum.innerText = peers.length
      ? `✅ 已同步 ${lVer ? 'v' + lVer + ' ' : ''}(${onlinePeers}/${peers.length} 在线)`
      : `✅ 单机模式${lVer ? ' v' + lVer : ''}`;
    hDot.className = 'dot dot-green';
    hTxt.innerText = peers.length ? `Mesh: ${onlinePeers}/${peers.length} 同步` : 'Mesh: 单机';
  }

  function syncBadgeHtml(syncCode, p) {
    const pVer = p.version ? String(p.version) : '';
    if (syncCode === 'synced') return `<span class="badge badge-ok">✅ 已同步${lVer ? ' v' + esc(lVer) : ''}</span>`;
    if (syncCode === 'pending_restart') return '<span class="badge badge-warn">⏳ 待重启生效</span>';
    if (syncCode === 'behind') return `<span class="badge badge-warn">⬇️ 落后 (v${esc(pVer)} &lt; v${esc(lVer)})</span>`;
    if (syncCode === 'ahead') return `<span class="badge badge-warn">⬆️ 领先 (v${esc(pVer)} &gt; v${esc(lVer)})</span>`;
    if (syncCode === 'sha_mismatch') return '<span class="badge badge-warn">⚠️ 同版不同SHA</span>';
    if (syncCode === 'legacy') return `<span class="badge badge-warn">⬇️ 旧节点(需更新${lVer ? '至 v' + esc(lVer) : ''})</span>`;
    if (syncCode === 'drift') return '<span class="badge badge-warn">⚠️ 版本漂移</span>';
    return '<span class="badge badge-err">离线 / 熔断</span>';
  }

  function verLabelHtml(n) {
    const v = n.version ? `v${esc(n.version)}` : '';
    const dv = n.disk_version ? `v${esc(n.disk_version)}` : '';
    if (n.pending_restart) {
      if (v && dv && dv !== v) return `${v} → <span style="color:#facc15;">⏳待重启 ${dv}</span>`;
      if (v) return `${v} → <span style="color:#facc15;">⏳待重启</span>`;
      return '<span style="color:#facc15;">⏳待重启</span>';
    }
    return v || '旧节点';
  }

  function card(n, isLocal, syncCode) {
    const syncTag = isLocal
      ? (n.pending_restart
          ? `<span class="badge badge-warn">⏳ 本机待重启 · ${esc(n.node_role)}</span>`
          : `<span class="badge">本机 · ${esc(n.node_role)}</span>`)
      : syncBadgeHtml(syncCode, n);
    const cls = isLocal
      ? (n.pending_restart ? 'mesh-card local drift' : 'mesh-card local')
      : (syncCode === 'synced' ? 'mesh-card' : (n.online ? 'mesh-card drift' : 'mesh-card offline'));
    const state = n.backend_online ? (n.is_idle ? '🟢 空闲待命' : '🟠 推理忙碌') : '🔴 引擎离线';
    const vram = n.vram_total_mb > 0 ? `${(n.vram_used_mb/1024).toFixed(1)}/${(n.vram_total_mb/1024).toFixed(1)}GB` : 'N/A';
    const brInfo = !isLocal && n.breaker ? ` · 熔断:${esc(n.breaker.state)}` : '';
    const dirtyTag = n.git_dirty ? ' <span style="color:#facc15;">(dirty)</span>' : '';
    const decVal = Number(n.decode_tps || 0);
    const decTxt = decVal > 0 ? `${decVal.toFixed(1)} tok/s` : '--';
    return `<div class="${cls}">
      <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;">
        <strong style="color:#fff;font-size:13.5px;">${esc(n.display_name || n.node_id)}</strong>${syncTag}
      </div>
      <div class="mesh-kv">${state} · 队列: ${n.queue_length || 0}${brInfo}</div>
      <div class="mesh-kv">模型: <span style="color:#fff;">${esc(n.local_model_id || '-')}</span> (${esc(n.model_family || '-')})</div>
      <div class="mesh-kv">上下文: ${fmtCtx(n.slot_ctx)} / 红线 ${fmtCtx(n.guard_redline)} · 视觉: ${n.vision_enabled ? 'ON' : 'OFF'}</div>
      <div class="mesh-kv">VRAM: ${vram} · Decode: <strong style="color:${isLocal ? '#00ff9d' : '#e2e8f0'};">${decTxt}</strong></div>
      <div class="mesh-kv">${verLabelHtml(n)} · Git: <code>${esc(n.git_commit || '-')}</code>${dirtyTag} · SHA: <code>${esc(n.core_sha256 || '-')}</code></div>
    </div>`;
  }

  let html = card(local, true, 'local');
  peerStatuses.forEach(({ p, sync }) => { html += card(p, false, sync); });
  grid.innerHTML = html;
}

const TASK_LABELS = {
  math_algorithm: '🧮 数理与审计',
  deep_engineering: '🔥 深度攻坚',
  coding_standard: '🎯 常规编码',
  agent_tool_err: '🩺 工具排错',
  general_balanced: '⚖️ 常规分析',
  agent_tool: '🔧 工具流转',
  lightweight: '🪶 轻量问答',
  quick_reply: '⚡ 极速短答',
  coding: '🎯 编程开发',
  math: '🧮 数学逻辑',
  tools: '🔧 工具调用',
  rag: '📚 知识检索',
  writing: '✍️ 文学创作',
  chat: '💬 通用对话',
};
function fmtTask(t) {
  if (!t) return '-';
  const key = String(t).replace(/^auto:/, '');
  return TASK_LABELS[key] || String(t);
}
function fmtTokCompact(n) {
  n = Number(n) || 0;
  return n >= 1000 ? Math.round(n / 1024) + 'K tok' : n + ' tok';
}
function fmtAutoNum(v) {
  if (v === null || v === undefined || v === '') return '-';
  const n = Number(v);
  if (!Number.isFinite(n)) return String(v);
  return Number.isInteger(n) ? n.toFixed(1) : String(n);
}
function fmtAutoRowCells(sp, policy) {
  const s = (sp && typeof sp === 'object') ? sp : {};
  const p = (policy && typeof policy === 'object') ? policy : {};
  const effort = s.effort || '-';
  const rawBudget = s.budget ?? 0;
  const isNativeThinking = Boolean(
    s.disable_thinking_budget || p.disable_thinking_budget ||
    ((s.forced_thinking || p.forced_thinking) && Number(rawBudget) === 0)
  );
  const effortText = isNativeThinking ? `${effort} / 原生` : `${effort} / ${fmt(rawBudget)}`;
  const effortTitle = isNativeThinking ? '强制思考，无 token 预算截断' : '';
  const hasMinP = s.min_p !== null && s.min_p !== undefined && s.min_p !== '' && Number.isFinite(Number(s.min_p)) && Number(s.min_p) > 0;
  const samplingText = hasMinP
    ? `${fmtAutoNum(s.temperature)} / ${fmtAutoNum(s.top_p)} / min_p ${Number(s.min_p)}`
    : `${s.temperature ?? '-'} / ${s.top_p ?? '-'}`;
  return { effortText, effortTitle, samplingText };
}

function renderLiveQueue(activeList, waitingList, conc) {
  const actEl = document.getElementById('live-active-list');
  const waitEl = document.getElementById('live-waiting-list');
  const sumEl = document.getElementById('live-q-summary');
  const acts = Array.isArray(activeList) ? activeList : [];
  const waits = Array.isArray(waitingList) ? waitingList : [];
  const waitCnt = Number((conc && conc.queue_length) || waits.length || 0);
  if (sumEl) {
    sumEl.className = waitCnt > 0 ? 'badge badge-warn' : (acts.length > 0 ? 'badge badge-ok' : 'badge');
    sumEl.innerText = `执行 ${acts.length} · 等待 ${waitCnt}`;
  }
  document.getElementById('c-queue').innerText = `${waitCnt} 等待`;
  const holder = conc && conc.active_holder ? `${conc.active_holder.label || conc.active_holder.key_id} (${conc.active_holder.held_s || 0}s)` : '空闲';
  document.getElementById('c-queue-holder').innerText = holder;
  document.getElementById('c-queue-boosts').innerText = `${(conc && conc.aging_boosts) || 0} 次`;
  document.getElementById('c-queue-slots').innerText = `${(conc && conc.active_text) || 0} / ${(conc && conc.max_slots) || 1} 槽`;
  if (actEl) {
    actEl.innerHTML = acts.length ? acts.map(a => {
      const mtag = a.via_mesh ? '<span class="mesh-tag">[Mesh]</span>' : '';
      return `<div class="live-q-item"><span><span class="key-pill" style="border-color:rgba(0,255,157,0.45);color:#00ff9d;">🟢 ${esc(a.client || '-')}</span>${mtag}</span><span style="color:var(--text-muted);">${esc(fmtTask(a.tier))} · ${fmtTokCompact(a.prompt_tokens)} · ${Number(a.elapsed_s || 0).toFixed(1)}s</span></div>`;
    }).join('') : '<span style="color:var(--text-muted);font-size:12px;">当前空闲</span>';
  }
  if (waitEl) {
    waitEl.innerHTML = waits.length ? waits.map(w => {
      const mtag = w.via_mesh ? '<span class="mesh-tag">[Mesh]</span>' : '';
      return `<div class="live-q-item"><span>#${esc(w.pos)} ⏳ <span class="key-pill">${esc(w.client || '-')}</span>${mtag} [${esc(w.priority || 'P1')}]</span><span style="color:var(--text-muted);">等 ${Number(w.wait_s || 0).toFixed(1)}s · ${fmtTokCompact(w.prompt_tokens)}</span></div>`;
    }).join('') : '<span style="color:#00ff9d;font-size:12px;">✅ 当前队列空闲</span>';
  }
}

function renderSlots(conc, hitRate) {
  const slots = (conc && conc.slots_detail) || [];
  const slotCap = Number((conc && conc.slot_ctx) || 0);
  const redline = Number((conc && conc.guard_threshold) || 0);
  const tsEl = document.getElementById('slots-ts');
  tsEl.className = conc.backend_online ? (conc.text_active > 0 ? 'badge badge-ok' : 'badge') : 'badge badge-err';
  tsEl.innerText = conc.backend_online ? `活跃 ${conc.text_active || 0}/${conc.text_max || 1} · 上限 ${fmtCtx(slotCap)}` : '引擎离线';
  document.getElementById('slots-grid').innerHTML = slots.length ? slots.map(s => {
    const cap = Number(s.n_ctx || slotCap || 1);
    const used = Number(s.n_prompt || 0);
    const pct = Math.min(100, Math.max(0, Number(s.ctx_pct != null ? s.ctx_pct : (used / cap * 100))));
    const rl = redline > 0 ? redline : 0;
    const rlPct = rl > 0 ? Math.min(100, Math.max(0, rl / cap * 100)) : 0;
    const fillCls = rlPct > 0 && pct >= rlPct ? 'crit' : (rlPct > 0 && pct >= rlPct * 0.8 ? 'warn' : '');
    const stText = (s.stage || 'idle').toUpperCase();
    const stBadgeCls = s.is_active ? 'badge badge-ok' : 'badge badge-muted';
    const rlMark = rlPct > 0 ? `<div class="slot-redline-mark" style="left:${rlPct.toFixed(1)}%;" title="防爆红线 ${fmtCtx(rl)} (${rlPct.toFixed(0)}%)"></div>` : '';
    const slotKv = (s.is_active && s.kv_hit_pct != null) ? `${Number(s.kv_hit_pct).toFixed(1)}%` : `${esc(hitRate)}%`;
    const slotKvLabel = (s.is_active && s.kv_hit_pct != null) ? `当前 KV 命中 ${slotKv}` : `KV 命中 ${slotKv}`;
    const genSuffix = (s.is_active && Number(s.generated || 0) > 0) ? ` <span style="color:var(--accent-green);font-size:11px;">(生成 +${fmt(s.generated)})</span>` : '';
    return `<div class="slot-card">
      <div class="slot-head">
        <span>Slot #${esc(s.slot_num)}</span>
        <span class="${stBadgeCls}">${esc(stText)}</span>
      </div>
      <div class="slot-metrics">
        <strong style="color:#fff;">${fmt(used)}${genSuffix} <span style="color:var(--text-muted);font-weight:400;">/ ${fmtCtx(cap)}</span></strong>
        <span style="color:${fillCls === 'crit' ? 'var(--accent-red)' : (fillCls === 'warn' ? 'var(--accent-yellow)' : 'var(--accent)')};">${pct.toFixed(1)}%</span>
      </div>
      <div class="slot-bar-track">
        <div class="slot-bar-fill ${fillCls}" style="width:${pct.toFixed(1)}%;"></div>
        ${rlMark}
      </div>
      <div class="slot-foot">
        <span>🔴 红线 ${fmtCtx(rl)}${rlPct > 0 ? ' (' + rlPct.toFixed(0) + '%)' : ''}</span>
        <span>${slotKvLabel}</span>
      </div>
    </div>`;
  }).join('') : '<div style="color:var(--text-muted);font-size:12px;">暂无槽位数据</div>';
}

async function refreshStats() {
  try {
    const res = await fetch('/v1/stats');
    if (!res.ok) return;
    const d = await res.json();
    statsCache = d;

    const conc = d.concurrency || {};
    const gpu = d.gpu || {};
    const spd = d.speed_today || {};
    const sm = d.strata_metrics || {};
    const bt = d.billing_today || {};
    const bm = d.billing_month || {};
    const rt = d.runtime || {};

    // 区 1: 顶栏 + 硬件与引擎合并条
    const gwEngState = String(d.engine_state || '').toLowerCase();
    const swInfo = (d.switch && typeof d.switch === 'object') ? d.switch : {};
    const isSwitching = gwEngState === 'switching' || swInfo.switch_state === 'switching';
    const isSwitchErr = !isSwitching && swInfo.switch_state === 'error';
    const swTarget = swInfo.target_profile_name || swInfo.target_profile_id || '';
    document.getElementById('hdr-model').innerText = isSwitching
      ? `切换中 → ${swTarget || '...'}`
      : (conc.model_name || '-');
    document.getElementById('hdr-family').innerText = d.model_family || '-';
    document.getElementById('engine-dot').className = 'dot ' + (isSwitching ? 'dot-yellow' : (conc.backend_online ? 'dot-green' : 'dot-red'));

    if (gpu.available) {
      const usedG = (gpu.vram_used_mb / 1024).toFixed(1);
      const totG = (gpu.vram_total_mb / 1024).toFixed(1);
      const pct = Math.min(100, Math.round((gpu.vram_used_mb / Math.max(1, gpu.vram_total_mb)) * 100));
      document.getElementById('gpu-dot').className = 'dot ' + (gpu.gpu_util > 15 ? 'dot-green' : 'dot-blue');
      document.getElementById('gpu-strip-name').innerText = gpu.name || 'NVIDIA GPU';
      document.getElementById('gpu-strip-meta').innerText = `算力 ${gpu.gpu_util}% · ${gpu.temp_c}°C · ${gpu.power_w}W`;
      document.getElementById('gpu-strip-vram').innerText = `VRAM ${usedG} / ${totG} GB (${pct}%)`;
      const fill = document.getElementById('gpu-bar-fill');
      fill.style.width = `${pct}%`;
      fill.className = 'gpu-bar-fill' + (pct >= 92 ? ' crit' : (pct >= 78 ? ' warn' : ''));
    } else {
      document.getElementById('gpu-dot').className = 'dot dot-red';
      document.getElementById('gpu-strip-name').innerText = 'GPU 未探测';
      document.getElementById('gpu-strip-meta').innerText = '未检测到 nvidia-smi';
      document.getElementById('gpu-strip-vram').innerText = 'N/A';
    }
    const engState = isSwitching
      ? 'SWITCHING'
      : (isSwitchErr ? 'ERROR' : (conc.backend_online ? String(sm.state || 'READY').toUpperCase() : 'OFFLINE'));
    document.getElementById('hw-eng-dot').className = 'dot ' + (
      isSwitching ? 'dot-yellow'
      : (isSwitchErr ? 'dot-red'
      : (conc.backend_online ? (engState === 'IDLE' || engState === 'READY' ? 'dot-green' : 'dot-orange') : 'dot-red'))
    );
    document.getElementById('c-eng').innerText = engState;
    document.getElementById('c-eng-ver').innerText = conc.backend_online && !isSwitching ? `v${String(sm.engine_version || '-').replace(/^v/, '')}` : (isSwitching ? `${Number(swInfo.progress || 0)}%` : '离线');
    const engUpEl = document.getElementById('c-eng-uptime');
    engUpEl.innerText = isSwitching
      ? `切换 → ${swTarget || '...'}`
      : (isSwitchErr ? (swInfo.message || '切换异常').slice(0, 26) : (conc.backend_online ? `运行 ${fmtUptime(sm.uptime_s)}` : '等待启动'));
    engUpEl.title = isSwitchErr ? (swInfo.error || swInfo.message || '') : '';

    // 账本聚合（供区 2 KV 命中率与区 4 账本使用）
    let tCalls = 0, tIn = 0, tOut = 0, tCac = 0, tCny = 0, tUsd = 0;
    const bRows = [];
    Object.entries(bt).forEach(([k, v]) => {
      if (!v || typeof v !== 'object') return;
      const rc = Number(v.cost_cny || 0);
      const ru = v.cost_usd != null ? Number(v.cost_usd) : rc * 0.15;
      tCalls += Number(v.calls || 0);
      tIn += Number(v.prompt_tokens || 0);
      tOut += Number(v.completion_tokens || 0);
      tCac += Number(v.cached_tokens || 0);
      tCny += rc; tUsd += ru;
      const hr = v.prompt_tokens > 0 ? ((v.cached_tokens || 0) / v.prompt_tokens * 100).toFixed(1) : '0.0';
      bRows.push(`<tr><td><span class="key-pill">${esc(v.name || k)}</span></td><td><b>${fmt(v.calls)}</b></td><td>${fmt(v.prompt_tokens)} / ${fmt(v.completion_tokens)} <span style="color:#00ff9d;font-size:11px;">(${hr}%)</span></td><td style="color:#00ff9d;font-weight:700;">¥${rc.toFixed(4)} <span style="color:var(--text-muted);font-size:11px;">($${ru.toFixed(4)})</span></td></tr>`);
    });
    const hitRate = tIn > 0 ? (tCac / tIn * 100).toFixed(1) : '0.0';

    // 区 2: 性能 4 卡
    const preLive = Number(spd.prefill_display_tps != null ? spd.prefill_display_tps : (spd.prefill_last || 0));
    const decLive = Number(spd.decode_display_tps != null ? spd.decode_display_tps : (spd.decode_last || 0));
    document.getElementById('c-prefill').innerText = preLive > 0 ? `${preLive.toFixed(1)} tok/s` : '--';
    document.getElementById('c-prefill-sub').innerText =
      `本轮均速 ${spd.prefill_avg != null ? spd.prefill_avg.toFixed(1) : '--'} (${spd.prefill_samples || 0}次) | 峰值 ${spd.prefill_max != null ? spd.prefill_max.toFixed(1) : '--'}`;
    document.getElementById('c-prefill-sub').title = buildSpeedTooltip(
      'prefill', spd, spd.prefill_avg, spd.prefill_max, spd.prefill_max_at,
      spd.prefill_samples || 0, spd.prefill_tokens || 0, spd.prefill_sec || 0,
      spd.today_prefill_avg, spd.today_prefill_max, spd.today_prefill_samples, spd.today_prefill_tokens
    );

    document.getElementById('c-decode').innerText = decLive > 0 ? `${decLive.toFixed(1)} tok/s` : '--';
    document.getElementById('c-decode-sub').innerText =
      `本轮均速 ${spd.decode_avg != null ? spd.decode_avg.toFixed(1) : '--'} (${spd.decode_samples || 0}次) | 峰值 ${spd.decode_max != null ? spd.decode_max.toFixed(1) : '--'}`;
    document.getElementById('c-decode-sub').title = buildSpeedTooltip(
      'decode', spd, spd.decode_avg, spd.decode_max, spd.decode_max_at,
      spd.decode_samples || 0, spd.decode_tokens || 0, spd.decode_sec || 0,
      spd.today_decode_avg, spd.today_decode_max, spd.today_decode_samples, spd.today_decode_tokens
    );

    const specLabel = resolveSpecLabel(sm, d.model_family);
    const specTitlePrefix = specLabel ? `${specLabel} ` : '';
    const off = Number(sm.drafts_offered || 0), acc = Number(sm.drafts_accepted || 0);
    const dSrc = String(sm.drafts_source || '');
    const srcHint = dSrc.startsWith('recent_') ? `近 ${dSrc.slice(7)} 笔` : (dSrc === 'last_timings' ? '最近 1 笔' : '累计');
    document.getElementById('c-spec-label').innerText = `🚀 ${specTitlePrefix}投机解码采纳率`;
    document.getElementById('c-spec').innerText = off > 0 ? `${(acc / off * 100).toFixed(1)}%` : (conc.backend_online ? '待命中' : '-');
    document.getElementById('c-spec-sub').innerText = off > 0 ? `采纳 ${fmt(acc)} / 提议 ${fmt(off)} (${srcHint})` : `来自 /metrics ${specLabel || '投机解码'} 草稿统计`;

    const loopCnt = Number(rt.loop_soft || 0) + Number(rt.loop_hard || 0);
    document.getElementById('c-guard').innerText = `KV 命中 ${hitRate}%`;
    document.getElementById('c-guard-sub').innerText = `裁剪 ${fmt(rt.guard_triggers || 0)} 次 (省 ${fmt(rt.guard_saved_tokens || 0)} tok) | 循环拦截 ${fmt(loopCnt)} | 补刀 ${fmt(rt.cont_rounds || 0)}`;
    document.getElementById('card-guard').title = `今日缓存命中 ${fmt(tCac)} / ${fmt(tIn)} tok | 上下文红线 ${fmtCtx(conc.guard_threshold)} / 单槽 ${fmtCtx(conc.slot_ctx)}`;

    // 区 3: 队列与准入 + 槽位与上下文水位
    renderLiveQueue(d.active_requests || conc.active_requests || [], d.waiting_queue || conc.waiting_queue || [], conc);
    renderSlots(conc, hitRate);

    // 区 4: 业务通道分账 + 账本 + 自适应 8 档
    renderChannelBilling(d.channel_billing || {}, d.rental_status || {});
    document.getElementById('hud-standard').innerText = d.pricing_standard || 'DeepSeek-V4.1-Flash';
    document.getElementById('hud-tier').innerText = d.active_tier === 'offpeak' ? '🌙 闲时半价' : '☀️ 峰时标准';
    document.getElementById('hud-today-cny').innerText = `¥${tCny.toFixed(4)}`;
    document.getElementById('hud-today-usd').innerText = `$${tUsd.toFixed(4)}`;
    document.getElementById('hud-month-cny').innerText = `¥${Number(bm.cost_cny || 0).toFixed(4)}`;
    document.getElementById('hud-today-calls').innerText = fmt(tCalls);
    document.getElementById('bill-tbody').innerHTML = bRows.length ? bRows.join('') : '<tr><td colspan="4" style="text-align:center;color:var(--text-muted);">今日暂无请求</td></tr>';
    document.getElementById('bill-total-tag').innerText = `¥${tCny.toFixed(4)} / $${tUsd.toFixed(4)}`;

    const aspec = d.auto_spec || {};
    const acounts = d.auto_counts || {};
    const ppolicy = d.profile_policy || {};
    document.getElementById('auto-tier-tag').innerText = d.model_family || '-';
    const order = ['math_algorithm','deep_engineering','coding_standard','agent_tool_err','general_balanced','agent_tool','lightweight','quick_reply'];
    document.getElementById('auto-tbody').innerHTML = order.map(k => {
      const sp = aspec[k] || {};
      const cnt = acounts[k] || 0;
      const cell = fmtAutoRowCells(sp, ppolicy);
      const tAttr = cell.effortTitle ? ` title="${esc(cell.effortTitle)}"` : '';
      return `<tr style="${cnt ? '' : 'opacity:0.65;'}"><td title="${esc(k)}">${esc(TASK_LABELS[k] || k)}</td><td${tAttr}>${esc(cell.effortText)}</td><td class="auto-sampling">${esc(cell.samplingText)}</td><td style="color:${cnt ? '#00f0ff' : 'var(--text-muted)'};font-weight:700;">${cnt}</td></tr>`;
    }).join('');

    const rec = d.recent_requests || [];
    document.getElementById('recent-tag').innerText = `最近 ${rec.length} 条`;
    document.getElementById('recent-tbody').innerHTML = rec.length ? rec.map(r => {
      const hr = r.prompt_tokens > 0 ? ((r.cached_tokens || 0) / r.prompt_tokens * 100).toFixed(0) + '%' : '-';
      return `<tr><td>${esc(r.t || '-')}</td><td>${renderChannelBadge(r)}</td><td><span class="key-pill">${esc(r.client_name || r.key || '-')}</span></td><td>${esc(r.route || 'local')}</td><td title="${esc(r.task || '')}">${esc(fmtTask(r.task))}</td><td>${fmt(r.prompt_tokens)} / ${fmt(r.completion_tokens)} (${hr})</td><td>${r.trimmed ? '✂️ 裁剪' : (r.status || 'OK')}</td><td>${esc(r.ttft || '-')} / ${esc(r.tps || '-')}</td><td>${r.ms || 0}ms</td></tr>`;
    }).join('') : '<tr><td colspan="9" style="text-align:center;color:var(--text-muted);">暂无请求记录</td></tr>';

    // 区 5: 集群 Mesh + 热力日历
    if (d.mesh) renderMesh(d.mesh, d);
    renderCalendar(d.billing_all || {});
  } catch (e) { console.error(e); }
}

async function refreshPorts() {
  try {
    const res = await fetch('/api/ports');
    if (!res.ok) return;
    const d = await res.json();
    document.getElementById('ports-ts').innerText = '更新于 ' + new Date().toLocaleTimeString();
    document.getElementById('ports-grid').innerHTML = (d.ports || []).map(p =>
      `<div class="port-box">
        <div><span style="font-size:13px;font-weight:700;">${p.online ? '🟢' : '🔴'} ${esc(p.port)}</span> <span style="font-size:11.5px;color:#fff;font-weight:600;margin-left:4px;">${esc(p.name)}</span><div style="font-size:11px;color:var(--text-muted);margin-top:2px;">${esc(p.role || '')}</div></div>
        <div class="port-url">${esc(p.endpoint || '')}</div>
      </div>`
    ).join('');
  } catch (e) {}
}

let updatePollTimer = null;
let updateResetTimer = null;
let updateRestartState = { active: false, bootId: '', oldHead: '', newHead: '', deadline: 0, pct: 88 };

function setUpdateBar(pct, msg, cls) {
  const panel = document.getElementById('update-bar-panel');
  const fill = document.getElementById('update-bar-fill');
  const msgEl = document.getElementById('update-bar-msg');
  const pctEl = document.getElementById('update-bar-pct');
  if (panel) panel.style.display = 'block';
  const clamped = Math.max(0, Math.min(100, Math.round(Number(pct) || 0)));
  if (fill) {
    fill.style.width = clamped + '%';
    fill.className = 'update-bar-fill' + (cls ? ' ' + cls : '');
  }
  if (msgEl) msgEl.innerText = msg || '';
  if (pctEl) pctEl.innerText = clamped + '%';
}

function stopUpdatePoll() {
  if (updatePollTimer) { clearInterval(updatePollTimer); updatePollTimer = null; }
}

function setUpdateBtnDisabled(disabled) {
  const btn = document.getElementById('btn-update-gw');
  if (btn) btn.disabled = Boolean(disabled);
}

function resetUpdateUiLater(delayMs) {
  if (updateResetTimer) clearTimeout(updateResetTimer);
  updateResetTimer = setTimeout(() => { setUpdateBtnDisabled(false); }, delayMs);
}

async function pollUpdateStatus() {
  if (updateRestartState.active && Date.now() > updateRestartState.deadline) {
    stopUpdatePoll();
    updateRestartState.active = false;
    setUpdateBar(95, '❌ 重启等待超时（超过 30s 未恢复响应），请手动检查托盘或网关日志', 'error');
    setUpdateBtnDisabled(false);
    return;
  }
  try {
    const res = await fetch('/api/update/status', { cache: 'no-store' });
    if (!res.ok) {
      if (updateRestartState.active) {
        updateRestartState.pct = Math.min(95, updateRestartState.pct + 1);
        setUpdateBar(updateRestartState.pct, '网关正在切换重启中，等待恢复响应...', 'restarting');
      }
      return;
    }
    const d = await res.json();
    if (updateRestartState.active) {
      const bootChanged = Boolean(d.boot_id && updateRestartState.bootId && d.boot_id !== updateRestartState.bootId);
      const headReady = Boolean(updateRestartState.newHead && d.git_commit === updateRestartState.newHead && d.state === 'idle');
      if (bootChanged || headReady) {
        stopUpdatePoll();
        const oldH = updateRestartState.oldHead || '-';
        const newH = updateRestartState.newHead || d.git_commit || '-';
        updateRestartState.active = false;
        setUpdateBar(100, `🎉 更新成功（${oldH} → ${newH}），正在刷新...`, 'success');
        setTimeout(() => { location.reload(); }, 800);
        return;
      }
      updateRestartState.pct = Math.min(95, updateRestartState.pct + 1);
      setUpdateBar(updateRestartState.pct, d.message || '校验通过，正在重启网关...', 'restarting');
      return;
    }
    if (d.state === 'running') {
      setUpdateBar(d.progress || 10, d.message || '正在执行更新...', '');
    } else if (d.state === 'up_to_date') {
      stopUpdatePoll();
      const head = d.new_head || d.git_commit || '-';
      const sha = d.new_sha || d.core_sha256 || '-';
      const extra = (d.message && d.message.includes('本地领先')) ? ' ' + d.message.slice(d.message.indexOf('（本地领先')) : '';
      setUpdateBar(100, `✅ 已是最新（${head} · ${sha}）${extra}`, 'success');
      resetUpdateUiLater(2000);
    } else if (d.state === 'restarting') {
      updateRestartState = {
        active: true,
        bootId: d.boot_id || '',
        oldHead: d.old_head || '',
        newHead: d.new_head || '',
        deadline: Date.now() + 30000,
        pct: Math.max(88, Number(d.progress) || 88),
      };
      setUpdateBar(updateRestartState.pct, d.message || '校验通过，正在重启网关...', 'restarting');
    } else if (d.state === 'error') {
      stopUpdatePoll();
      const errTxt = d.error ? `${d.message || '更新失败'}：${d.error}` : (d.message || '更新失败');
      setUpdateBar(d.progress || 0, `❌ ${errTxt}`, 'error');
      setUpdateBtnDisabled(false);
    }
  } catch (e) {
    if (updateRestartState.active) {
      updateRestartState.pct = Math.min(95, updateRestartState.pct + 1);
      setUpdateBar(updateRestartState.pct, '网关正在重启（短暂断连重试中）...', 'restarting');
    }
  }
}

async function triggerGatewayUpdate(force) {
  if (updateResetTimer) { clearTimeout(updateResetTimer); updateResetTimer = null; }
  stopUpdatePoll();
  updateRestartState.active = false;
  setUpdateBtnDisabled(true);
  setUpdateBar(5, '正在提交更新检查请求...', '');
  try {
    const res = await fetch('/api/update/start', {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'X-Strata-Update-Confirm': '1',
      },
      body: JSON.stringify(force ? { force: true } : {}),
    });
    const d = await res.json().catch(() => ({}));
    if (!res.ok) {
      const msg = (d.error && d.error.message) ? d.error.message : `HTTP ${res.status}`;
      setUpdateBar(0, `❌ 无法启动更新：${msg}`, 'error');
      setUpdateBtnDisabled(false);
      return;
    }
    if (d.needs_confirm) {
      const n = Number(d.active_requests) || 1;
      const ok = window.confirm(`当前有 ${n} 个活跃或排队请求正在处理，确认仍要继续检查/更新网关吗？`);
      if (ok) {
        return triggerGatewayUpdate(true);
      }
      const panel = document.getElementById('update-bar-panel');
      if (panel) panel.style.display = 'none';
      setUpdateBtnDisabled(false);
      return;
    }
    const st = d.status || {};
    if (st.state === 'restarting') {
      updateRestartState = {
        active: true,
        bootId: st.boot_id || '',
        oldHead: st.old_head || '',
        newHead: st.new_head || '',
        deadline: Date.now() + 30000,
        pct: Math.max(88, Number(st.progress) || 88),
      };
      setUpdateBar(updateRestartState.pct, st.message || '校验通过，正在重启网关...', 'restarting');
    } else {
      setUpdateBar(st.progress || 10, st.message || '正在检查更新...', '');
    }
    updatePollTimer = setInterval(pollUpdateStatus, 400);
    pollUpdateStatus();
  } catch (e) {
    setUpdateBar(0, `❌ 请求更新接口失败：${e}`, 'error');
    setUpdateBtnDisabled(false);
  }
}

function refreshAll() { refreshStats(); refreshPorts(); }
setInterval(refreshStats, 2000);
setInterval(refreshPorts, 4000);
refreshAll();
</script>
</body>
</html>
"""


def render_dashboard_html(node_id="local-node", node_role="follower", backend_url="http://127.0.0.1:8083"):
    """按当前节点信息渲染大屏 HTML（零外链阻塞、零硬编码容量）。"""
    return (
        DASHBOARD_HTML
        .replace("__NODE_ID__", _html.escape(str(node_id)))
        .replace("__NODE_ROLE__", _html.escape(str(node_role)))
        .replace("__BACKEND_URL__", _html.escape(str(backend_url).rstrip("/")))
    )
