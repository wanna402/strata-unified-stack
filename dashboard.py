# -*- coding: utf-8 -*-
"""
Strata 统一极客暗夜监控大屏（零第三方依赖）
- 承袭暗夜玻璃态美学：霓虹青/绿/紫/黄状态指示、速度/缓存/计费/8档自适应/月度热力日历
- 融合实时 nvidia-smi 显卡条、GPU 详情卡与服务端口矩阵
- 新增「🌐 多机算力集群 Mesh」卡片：实时比对 git_commit 与 core_sha256，防版本漂移
- 彻底移除 78.1GB 硬编码，所有数值按实时探针与账本动态渲染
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
    padding: 20px;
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
  .container { max-width: 1420px; margin: 0 auto; }
  .header {
    display: flex; justify-content: space-between; align-items: center;
    padding: 15px 22px; background: rgba(10, 15, 26, 0.86);
    backdrop-filter: blur(18px); border: 1px solid var(--border);
    border-radius: 16px; margin-bottom: 16px; flex-wrap: wrap; gap: 12px;
    box-shadow: 0 8px 32px rgba(0,0,0,0.6), inset 0 1px 0 rgba(255,255,255,0.06);
  }
  .title { font-size: 19px; font-weight: 800; color: #fff; display: flex; align-items: center; gap: 10px; }
  .badge {
    background: rgba(0, 240, 255, 0.12); color: var(--accent);
    font-size: 11px; padding: 3px 9px; border-radius: 6px;
    border: 1px solid rgba(0, 240, 255, 0.35); font-family: var(--mono);
  }
  .badge-ok { background: rgba(0,255,157,0.12); color: var(--accent-green); border-color: rgba(0,255,157,0.4); }
  .badge-warn { background: rgba(250,204,21,0.14); color: var(--accent-yellow); border-color: rgba(250,204,21,0.45); }
  .badge-err { background: rgba(255,51,102,0.14); color: var(--accent-red); border-color: rgba(255,51,102,0.45); }
  .header-actions { display: flex; align-items: center; gap: 9px; flex-wrap: wrap; }
  .btn {
    background: rgba(255,255,255,0.05); border: 1px solid rgba(255,255,255,0.14); color: #e2e8f0;
    padding: 6px 13px; border-radius: 8px; cursor: pointer; font-size: 12px; font-weight: 600;
    font-family: var(--mono); text-decoration: none; transition: all 0.2s;
  }
  .btn:hover { background: rgba(0,240,255,0.15); border-color: var(--accent); color: #fff; }
  .btn:disabled { opacity: 0.55; cursor: not-allowed; }
  .btn-update { border-color: rgba(0,240,255,0.35); color: #e0faff; }
  .btn-update.has-update { border-color: rgba(250,204,21,0.7); box-shadow: 0 0 12px rgba(250,204,21,0.22); }
  .update-bar-panel {
    background: rgba(10, 15, 26, 0.90); border: 1px solid rgba(0,240,255,0.28);
    border-radius: 12px; padding: 11px 16px; margin-bottom: 14px;
    box-shadow: 0 8px 24px rgba(0,0,0,0.45);
  }
  .update-bar-track { width: 100%; height: 8px; background: rgba(255,255,255,0.09); border-radius: 4px; overflow: hidden; }
  .update-bar-fill { height: 100%; width: 0%; border-radius: 4px; background: linear-gradient(90deg, #38bdf8, #00f0ff); transition: width 0.35s ease; }
  .update-bar-fill.restarting { background: linear-gradient(90deg, #00f0ff, #b026ff); animation: pulse 1.6s infinite; }
  .update-bar-fill.success { background: linear-gradient(90deg, #00ff9d, #00f0ff); }
  .update-bar-fill.error { background: linear-gradient(90deg, #ff9900, #ff3366); }
  .pill {
    display: inline-flex; align-items: center; gap: 7px; padding: 5px 11px;
    border-radius: 8px; font-size: 12px; background: rgba(0,0,0,0.42);
    border: 1px solid var(--border); font-family: var(--mono);
  }
  .dot { width: 8px; height: 8px; border-radius: 50%; display: inline-block; }
  .dot-green { background: var(--accent-green); box-shadow: 0 0 9px var(--accent-green); animation: pulse 2s infinite; }
  .dot-blue { background: var(--accent); box-shadow: 0 0 9px var(--accent); }
  .dot-orange { background: var(--accent-orange); box-shadow: 0 0 9px var(--accent-orange); }
  .dot-yellow { background: var(--accent-yellow); box-shadow: 0 0 9px var(--accent-yellow); }
  .dot-red { background: var(--accent-red); box-shadow: 0 0 9px var(--accent-red); }

  .hud {
    background: rgba(10, 15, 26, 0.82); border: 1px solid rgba(0,255,157,0.22);
    border-radius: 14px; padding: 13px 18px; font-size: 12.5px; margin-bottom: 16px;
  }
  .hud-row {
    display: flex; justify-content: space-between; align-items: center;
    flex-wrap: wrap; gap: 10px; padding: 5px 0;
  }
  .hud-row:not(:last-child) { border-bottom: 1px solid rgba(255,255,255,0.06); }

  .grid {
    display: grid; grid-template-columns: repeat(auto-fit, minmax(250px, 1fr));
    gap: 13px; margin-bottom: 16px;
  }
  @media (min-width: 1200px) { .grid { grid-template-columns: repeat(4, 1fr); } }
  .card {
    background: var(--card-bg); border: 1px solid var(--border);
    border-radius: 14px; padding: 15px 17px; position: relative; overflow: hidden;
    transition: all 0.2s; box-shadow: 0 8px 24px rgba(0,0,0,0.45);
  }
  .card::before {
    content: ''; position: absolute; top: 0; left: 0; right: 0; height: 2px;
    background: linear-gradient(90deg, transparent, rgba(56,189,248,0.8), transparent); opacity: 0.45;
  }
  .card:hover { transform: translateY(-2px); border-color: var(--border-hover); background: var(--card-hover-bg); }
  .card-tag { position: absolute; top: 11px; right: 13px; font-family: var(--mono); font-size: 10px; color: rgba(255,255,255,0.22); }
  .card-label { font-size: 11.5px; color: var(--text-muted); font-weight: 600; margin-bottom: 5px; }
  .card-value { font-size: 23px; font-weight: 800; font-family: var(--mono); margin: 5px 0; }
  .card-sub { font-size: 11.5px; color: var(--text-muted); line-height: 1.5; }

  .panel {
    background: var(--card-bg); border: 1px solid var(--border);
    border-radius: 14px; padding: 17px 19px; margin-bottom: 16px;
    box-shadow: 0 8px 26px rgba(0,0,0,0.45);
  }
  .panel-title {
    font-size: 14.5px; font-weight: 700; margin-bottom: 13px;
    display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 10px;
  }

  .mesh-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(310px, 1fr)); gap: 12px; }
  .mesh-card {
    background: rgba(0,0,0,0.42); border: 1px solid rgba(56,189,248,0.2);
    border-radius: 12px; padding: 13px 15px; display: flex; flex-direction: column; gap: 6px;
  }
  .mesh-card.local { border-color: rgba(0,240,255,0.48); background: rgba(0,240,255,0.05); }
  .mesh-card.drift { border-color: rgba(250,204,21,0.55); background: rgba(250,204,21,0.05); }
  .mesh-card.offline { border-color: rgba(255,51,102,0.4); opacity: 0.85; }
  .mesh-kv { font-size: 11.5px; color: var(--text-muted); font-family: var(--mono); line-height: 1.6; }

  .gpu-bar-wrap { width: 100%; height: 8px; background: rgba(255,255,255,0.09); border-radius: 4px; overflow: hidden; margin-top: 6px; }
  .gpu-bar-fill { height: 100%; background: linear-gradient(90deg, #00ff9d, #00f0ff); transition: width 0.3s; }
  .gpu-bar-fill.warn { background: linear-gradient(90deg, #facc15, #ff9900); }
  .gpu-bar-fill.crit { background: linear-gradient(90deg, #ff9900, #ff3366); }

  .ports-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(220px, 1fr)); gap: 11px; }
  .port-box { background: rgba(255,255,255,0.03); border: 1px solid rgba(255,255,255,0.08); border-radius: 10px; padding: 10px 12px; }
  .slots-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(240px, 1fr)); gap: 11px; }
  .slot-card { background: rgba(0,0,0,0.4); border: 1px solid rgba(255,255,255,0.08); border-radius: 11px; padding: 12px; }

  table { width: 100%; border-collapse: collapse; font-size: 12px; }
  th { text-align: left; padding: 9px 11px; color: var(--text-muted); border-bottom: 1px solid rgba(255,255,255,0.08); font-size: 11px; text-transform: uppercase; }
  td { padding: 10px 11px; border-bottom: 1px solid rgba(255,255,255,0.04); font-family: var(--mono); color: #cbd5e1; }
  tr:hover td { background: rgba(0,240,255,0.035); color: #fff; }
  .auto-table th, .auto-table td { white-space: nowrap; padding: 9px 8px; }
  .auto-table th:last-child, .auto-table td:last-child { text-align: right; }
  .auto-table td.auto-sampling { font-size: 11.5px; }
  .key-pill { background: rgba(0,240,255,0.12); color: var(--accent); padding: 2px 7px; border-radius: 5px; font-size: 11px; border: 1px solid rgba(0,240,255,0.28); white-space: nowrap; display: inline-block; }
  .live-q-grid { display: grid; grid-template-columns: 1fr 1.4fr; gap: 12px; }
  @media (max-width: 900px) { .live-q-grid { grid-template-columns: 1fr; } }
  .live-q-box { background: rgba(0,0,0,0.40); border: 1px solid rgba(56,189,248,0.16); border-radius: 10px; padding: 10px 13px; min-height: 54px; }
  .live-q-item { display: flex; justify-content: space-between; align-items: center; gap: 8px; flex-wrap: wrap; font-size: 12px; font-family: var(--mono); padding: 5px 0; }
  .live-q-item:not(:last-child) { border-bottom: 1px solid rgba(255,255,255,0.06); }
  .mesh-tag { background: rgba(176,38,255,0.18); color: #d8b4fe; border: 1px solid rgba(176,38,255,0.45); border-radius: 4px; padding: 1px 5px; font-size: 10px; margin-left: 4px; }

  .heatmap-nav { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
  .btn-nav { background: rgba(255,255,255,0.05); border: 1px solid var(--border); color: #fff; padding: 4px 10px; border-radius: 6px; cursor: pointer; font-size: 12px; font-family: var(--mono); }
  .tab-pills { display: flex; gap: 4px; background: rgba(0,0,0,0.4); padding: 3px; border-radius: 8px; border: 1px solid var(--border); }
  .tab-pill { padding: 4px 10px; border-radius: 6px; font-size: 11.5px; color: var(--text-muted); cursor: pointer; border: none; background: transparent; font-family: var(--mono); }
  .tab-pill.active { background: var(--accent); color: #000; font-weight: 700; }
  .calendar-weekdays { display: grid; grid-template-columns: repeat(7, 1fr); text-align: center; font-size: 11px; color: var(--text-muted); margin-bottom: 6px; }
  .calendar-grid { display: grid; grid-template-columns: repeat(7, 1fr); gap: 6px; }
  .cal-square { height: 46px; border-radius: 8px; display: flex; flex-direction: column; align-items: center; justify-content: center; font-family: var(--mono); font-size: 12px; font-weight: 600; border: 1px solid rgba(255,255,255,0.06); }
  .cal-square.empty { background: transparent; border: none; }
  .cal-square.is-today { outline: 2px solid var(--accent); outline-offset: 2px; }
  .level-0 { background: #0e1422; color: #475569; }
  .level-1 { background: rgba(56,189,248,0.22); color: #bae6fd; }
  .level-2 { background: rgba(56,189,248,0.50); color: #fff; }
  .level-3 { background: rgba(0,255,157,0.65); color: #000; font-weight: 700; }
  .level-4 { background: #00ff9d; color: #000; font-weight: 800; box-shadow: 0 0 10px rgba(0,255,157,0.45); }

  .two-col { display: grid; grid-template-columns: 1fr 1fr; gap: 14px; }
  @media (max-width: 980px) { .two-col { grid-template-columns: 1fr; } }
</style>
</head>
<body>
<div class="container">
  <div class="header">
    <div class="title">
      <span class="dot dot-blue" style="width:10px;height:10px;"></span>
      <span>Strata 统一推理栈</span>
      <span class="badge" id="node-badge">__NODE_ID__ · __NODE_ROLE__</span>
    </div>
    <div class="header-actions">
      <div class="pill" style="border-color:rgba(0,240,255,0.35);">
        <span class="dot dot-green" id="engine-dot"></span>
        <span style="color:var(--text-muted);">MODEL</span>
        <strong id="hdr-model" style="color:#fff;">探测中...</strong>
        <span class="badge" id="hdr-family" style="padding:2px 6px;">-</span>
      </div>
      <div class="pill"><span class="dot dot-orange" id="gpu-dot"></span><span id="hdr-gpu">GPU: 探测中...</span></div>
      <div class="pill"><span class="dot dot-blue" id="mesh-dot"></span><span id="hdr-mesh">Mesh: 探测中</span></div>
      <a href="__BACKEND_URL__/" target="_blank" class="btn">💬 原生 WebUI</a>
      <button class="btn" onclick="refreshAll()">⚡ 刷新</button>
      <button class="btn btn-update" id="btn-update-gw" onclick="triggerGatewayUpdate(false)">🔄 一键更新网关<span id="update-new-badge" class="badge badge-warn" style="display:none;margin-left:6px;padding:1px 5px;font-size:10px;">有新版本</span></button>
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

  <div class="hud">
    <div class="hud-row">
      <div>🚀 <strong>核心栈指纹</strong>：<code id="hud-git">-</code> · SHA256 <code id="hud-sha">-</code> · 画像 <code id="hud-profile">-</code></div>
      <div>🪙 <strong>峰谷计费 (<span id="hud-standard">DeepSeek-V4.1-Flash</span>)</strong>：<span id="hud-tier" class="badge">-</span></div>
    </div>
    <div class="hud-row">
      <div>💰 <strong>今日虚拟算力</strong>：<strong id="hud-today-cny" style="color:#00ff9d;">¥0.0000</strong> (<span id="hud-today-usd" style="color:#38bdf8;">$0.0000</span>) · 本月 <strong id="hud-month-cny" style="color:#00f0ff;">¥0.0000</strong> · 今日请求 <strong id="hud-today-calls">0</strong></div>
      <div>🛡️ <strong>上下文保护</strong>：红线 <code id="hud-redline">-</code> / 单槽 <code id="hud-slot-ctx">-</code> · KV 命中率 <strong id="hud-hitrate" style="color:#00ff9d;">0.0%</strong> · 队列 <strong id="hud-queue">0</strong></div>
    </div>
  </div>

  <!-- 实时 nvidia-smi 显卡条 -->
  <div class="panel" id="gpu-strip-panel" style="padding:13px 18px;">
    <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:8px;font-size:12.5px;">
      <div>🎮 <strong id="gpu-strip-name">NVIDIA GPU 实时监控</strong> <span id="gpu-strip-meta" style="color:var(--text-muted);font-family:var(--mono);margin-left:8px;">-</span></div>
      <div style="font-family:var(--mono);color:#00f0ff;" id="gpu-strip-vram">-</div>
    </div>
    <div class="gpu-bar-wrap"><div class="gpu-bar-fill" id="gpu-bar-fill" style="width:0%;"></div></div>
  </div>

  <!-- 实时执行与排队队列 -->
  <div class="panel" id="live-queue-panel" style="padding:13px 18px;">
    <div class="panel-title" style="margin-bottom:10px;">
      <span>🚦 实时执行与排队队列</span>
      <span id="live-q-summary" class="badge">同步中...</span>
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

  <!-- 8 指标卡片 -->
  <div class="grid">
    <div class="card">
      <div class="card-tag">//01</div>
      <div class="card-label">⚡ Prefill 预填速度</div>
      <div class="card-value" id="c-prefill" style="color:var(--accent);">-- tok/s</div>
      <div class="card-sub" id="c-prefill-sub">今日均速 -- | 峰值 --</div>
    </div>
    <div class="card">
      <div class="card-tag">//02</div>
      <div class="card-label">🔥 Decode 吐字速度</div>
      <div class="card-value" id="c-decode" style="color:var(--accent-green);">-- tok/s</div>
      <div class="card-sub" id="c-decode-sub">今日均速 -- | 峰值 --</div>
    </div>
    <div class="card">
      <div class="card-tag">//03</div>
      <div class="card-label">🧠 单槽容量与活跃占用</div>
      <div class="card-value" id="c-ctx" style="color:var(--accent-blue);">- / -</div>
      <div class="card-sub" id="c-ctx-sub">动态防爆红线 / KV 前缀命中</div>
    </div>
    <div class="card">
      <div class="card-tag">//04</div>
      <div class="card-label">🚀 MTP 投机采纳率</div>
      <div class="card-value" id="c-mtp" style="color:var(--accent-purple);">-</div>
      <div class="card-sub" id="c-mtp-sub">来自 /metrics 统计</div>
    </div>
    <div class="card">
      <div class="card-tag">//05</div>
      <div class="card-label">🚦 准入队列与防霸槽</div>
      <div class="card-value" id="c-queue" style="color:var(--accent-orange);">0 等待</div>
      <div class="card-sub" id="c-queue-sub">持槽: 空闲 | P2 提权 0 次</div>
    </div>
    <div class="card">
      <div class="card-tag">//06</div>
      <div class="card-label">🛡️ 裁剪与断路器</div>
      <div class="card-value" id="c-guard" style="color:var(--accent-yellow);">0 次</div>
      <div class="card-sub" id="c-guard-sub">裁剪节省 0 tok | 循环拦截 0</div>
    </div>
    <div class="card">
      <div class="card-tag">//07</div>
      <div class="card-label">🎮 GPU 显存 / 温度 / 功耗</div>
      <div class="card-value" id="c-gpu" style="color:var(--accent-green);">-</div>
      <div class="card-sub" id="c-gpu-sub">nvidia-smi 实时遥测</div>
    </div>
    <div class="card">
      <div class="card-tag">//08</div>
      <div class="card-label">🖥️ 后端引擎状态</div>
      <div class="card-value" id="c-eng" style="color:#fff;">OFFLINE</div>
      <div class="card-sub" id="c-eng-sub">等待引擎探测</div>
    </div>
  </div>

  <!-- 新增：多机算力集群 Mesh 卡片 -->
  <div class="panel">
    <div class="panel-title">
      <span>🌐 多机算力集群 Mesh 与代码指纹对账</span>
      <span style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;">
        <span id="mesh-isolation-badge" class="badge">隔离状态检查中...</span>
        <span id="mesh-sync-summary" class="badge">检测中...</span>
      </span>
    </div>
    <div class="mesh-grid" id="mesh-grid"></div>
  </div>

  <!-- 端口矩阵 + 槽位 -->
  <div class="two-col">
    <div class="panel">
      <div class="panel-title"><span>🔌 服务端口矩阵</span><span id="ports-ts" style="font-size:11px;color:var(--text-muted);font-family:var(--mono);">-</span></div>
      <div class="ports-grid" id="ports-grid"></div>
    </div>
    <div class="panel">
      <div class="panel-title"><span>⚡ 实时槽位监控</span><span id="slots-ts" style="font-size:11px;color:var(--text-muted);font-family:var(--mono);">-</span></div>
      <div class="slots-grid" id="slots-grid"></div>
    </div>
  </div>

  <!-- 今日分 Key 计费与自适应分布 -->
  <div class="two-col">
    <div class="panel">
      <div class="panel-title"><span>💳 今日分 Key 算力账本</span><span id="bill-total-tag" style="font-size:11px;color:var(--accent-green);font-family:var(--mono);">-</span></div>
      <div style="overflow-x:auto;">
        <table>
          <thead><tr><th>调用方</th><th>次数</th><th>输入 / 输出 (命中)</th><th>虚拟费用 (CNY/USD)</th></tr></thead>
          <tbody id="bill-tbody"></tbody>
        </table>
      </div>
    </div>
    <div class="panel">
      <div class="panel-title"><span>🎯 多维自适应 8 档命中分布</span><span id="auto-tier-tag" style="font-size:11px;color:var(--accent);font-family:var(--mono);">-</span></div>
      <div style="overflow-x:auto;">
        <table class="auto-table">
          <thead><tr><th>档位</th><th>effort / 思考预算</th><th>采样</th><th>命中次数</th></tr></thead>
          <tbody id="auto-tbody"></tbody>
        </table>
      </div>
    </div>
  </div>

  <!-- 最近请求流水 -->
  <div class="panel">
    <div class="panel-title"><span>📜 最近请求实时流水</span><span id="recent-tag" style="font-size:11px;color:var(--text-muted);font-family:var(--mono);">-</span></div>
    <div style="overflow-x:auto;">
      <table>
        <thead><tr><th>时间</th><th>调用方 / 来源</th><th>路由</th><th>档位 / 任务</th><th>输入 / 输出 (缓存)</th><th>状态</th><th>TTFT / TPS</th><th>耗时</th></tr></thead>
        <tbody id="recent-tbody"></tbody>
      </table>
    </div>
  </div>

  <!-- 月度算力热力日历 -->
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
</div>

<script>
let statsCache = null;
let calMetric = 'tokens';
let calYear = new Date().getFullYear();
let calMonth = new Date().getMonth();

function esc(s) {
  return String(s == null ? '' : s).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}
function fmt(n) { return (Number(n) || 0).toLocaleString(); }
function fmtCtx(n) { n = Number(n) || 0; return n > 0 ? Math.round(n / 1024) + 'K' : '-'; }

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

function renderMesh(mesh) {
  const grid = document.getElementById('mesh-grid');
  const sum = document.getElementById('mesh-sync-summary');
  const hDot = document.getElementById('mesh-dot');
  const hTxt = document.getElementById('hdr-mesh');
  if (!mesh || !mesh.local) return;
  const local = mesh.local;
  const peers = mesh.peers || [];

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
  const updBtn = document.getElementById('btn-update-gw');
  const updBadge = document.getElementById('update-new-badge');
  const hasNewFromMaintainer = peers.some(p =>
    p.online && p.node_role === 'maintainer' && p.core_sha256 && p.core_sha256 !== '-' && p.core_sha256 !== local.core_sha256
  ) || (local.node_role === 'follower' && Boolean(mesh.has_drift));
  if (updBtn && updBadge) {
    updBtn.classList.toggle('has-update', hasNewFromMaintainer);
    updBadge.style.display = hasNewFromMaintainer ? 'inline-block' : 'none';
  }
  if (mesh.has_drift) {
    sum.className = 'badge badge-warn';
    sum.innerText = '⚠️ 检测到版本漂移';
    hDot.className = 'dot dot-yellow';
    hTxt.innerText = `Mesh: 漂移 (${onlinePeers}/${peers.length})`;
  } else {
    sum.className = 'badge badge-ok';
    sum.innerText = peers.length ? `✅ 代码同步 (${onlinePeers}/${peers.length} 在线)` : '✅ 单机模式';
    hDot.className = 'dot dot-green';
    hTxt.innerText = peers.length ? `Mesh: ${onlinePeers}/${peers.length} 同步` : 'Mesh: 单机';
  }

  function card(n, isLocal) {
    const syncTag = isLocal
      ? `<span class="badge">本机 · ${esc(n.node_role)}</span>`
      : (n.code_sync === 'synced'
          ? '<span class="badge badge-ok">✅ 代码同步</span>'
          : (n.code_sync === 'drift'
              ? '<span class="badge badge-warn">⚠️ 版本漂移</span>'
              : '<span class="badge badge-err">离线 / 熔断</span>'));
    const cls = isLocal ? 'mesh-card local' : (n.code_sync === 'drift' ? 'mesh-card drift' : (n.online ? 'mesh-card' : 'mesh-card offline'));
    const state = n.backend_online ? (n.is_idle ? '🟢 空闲待命' : '🟠 推理忙碌') : '🔴 引擎离线';
    const vram = n.vram_total_mb > 0 ? `${(n.vram_used_mb/1024).toFixed(1)}/${(n.vram_total_mb/1024).toFixed(1)}GB` : 'N/A';
    const brInfo = !isLocal && n.breaker ? ` · 熔断:${esc(n.breaker.state)}` : '';
    const dirtyTag = n.git_dirty ? ' <span style="color:#facc15;">(dirty)</span>' : '';
    return `<div class="${cls}">
      <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;">
        <strong style="color:#fff;font-size:13.5px;">${esc(n.display_name || n.node_id)}</strong>${syncTag}
      </div>
      <div class="mesh-kv">${state} · 队列: ${n.queue_length || 0}${brInfo}</div>
      <div class="mesh-kv">模型: <span style="color:#fff;">${esc(n.local_model_id || '-')}</span> (${esc(n.model_family || '-')})</div>
      <div class="mesh-kv">上下文: ${fmtCtx(n.slot_ctx)} / 红线 ${fmtCtx(n.guard_redline)} · 视觉: ${n.vision_enabled ? 'ON' : 'OFF'}</div>
      <div class="mesh-kv">VRAM: ${vram} · Decode: ${Number(n.decode_tps || 0).toFixed(1)} tok/s</div>
      <div class="mesh-kv">Git: <code>${esc(n.git_commit || '-')}</code>${dirtyTag} · SHA: <code>${esc(n.core_sha256 || '-')}</code></div>
    </div>`;
  }

  let html = card(local, true);
  peers.forEach(p => { html += card(p, false); });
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

function renderLiveQueue(activeList, waitingList) {
  const actEl = document.getElementById('live-active-list');
  const waitEl = document.getElementById('live-waiting-list');
  const sumEl = document.getElementById('live-q-summary');
  const acts = Array.isArray(activeList) ? activeList : [];
  const waits = Array.isArray(waitingList) ? waitingList : [];
  if (sumEl) {
    sumEl.className = waits.length > 0 ? 'badge badge-warn' : (acts.length > 0 ? 'badge badge-ok' : 'badge');
    sumEl.innerText = `执行 ${acts.length} · 等待 ${waits.length}`;
  }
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
    renderLiveQueue(d.active_requests || conc.active_requests || [], d.waiting_queue || conc.waiting_queue || []);

    document.getElementById('hdr-model').innerText = conc.model_name || '-';
    document.getElementById('hdr-family').innerText = d.model_family || '-';
    document.getElementById('engine-dot').className = 'dot ' + (conc.backend_online ? 'dot-green' : 'dot-red');
    document.getElementById('hud-git').innerText = (d.git_commit || '-') + (d.git_dirty ? '*' : '');
    document.getElementById('hud-sha').innerText = d.core_sha256 || '-';
    document.getElementById('hud-profile').innerText = d.model_family || '-';
    document.getElementById('hud-standard').innerText = d.pricing_standard || 'DeepSeek-V4.1-Flash';
    document.getElementById('hud-tier').innerText = d.active_tier === 'offpeak' ? '🌙 闲时半价' : '☀️ 峰时标准';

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
    document.getElementById('bill-tbody').innerHTML = bRows.length ? bRows.join('') : '<tr><td colspan="4" style="text-align:center;color:var(--text-muted);">今日暂无请求</td></tr>';
    document.getElementById('bill-total-tag').innerText = `今日 ¥${tCny.toFixed(4)} / $${tUsd.toFixed(4)}`;

    const hitRate = tIn > 0 ? (tCac / tIn * 100).toFixed(1) : '0.0';
    document.getElementById('hud-today-cny').innerText = `¥${tCny.toFixed(4)}`;
    document.getElementById('hud-today-usd').innerText = `$${tUsd.toFixed(4)}`;
    document.getElementById('hud-month-cny').innerText = `¥${Number(bm.cost_cny || 0).toFixed(4)}`;
    document.getElementById('hud-today-calls').innerText = fmt(tCalls);
    document.getElementById('hud-redline').innerText = fmtCtx(conc.guard_threshold);
    document.getElementById('hud-slot-ctx').innerText = fmtCtx(conc.slot_ctx);
    document.getElementById('hud-hitrate').innerText = `${hitRate}%`;
    document.getElementById('hud-queue').innerText = String(conc.queue_length || 0);

    // GPU strip & card
    if (gpu.available) {
      const usedG = (gpu.vram_used_mb / 1024).toFixed(1);
      const totG = (gpu.vram_total_mb / 1024).toFixed(1);
      const pct = Math.min(100, Math.round((gpu.vram_used_mb / Math.max(1, gpu.vram_total_mb)) * 100));
      document.getElementById('hdr-gpu').innerText = `GPU: ${usedG}/${totG}GB · ${gpu.gpu_util}% · ${gpu.temp_c}°C`;
      document.getElementById('gpu-dot').className = 'dot ' + (gpu.gpu_util > 15 ? 'dot-green' : 'dot-blue');
      document.getElementById('gpu-strip-name').innerText = gpu.name || 'NVIDIA GPU';
      document.getElementById('gpu-strip-meta').innerText = `算力 ${gpu.gpu_util}% · ${gpu.temp_c}°C · ${gpu.power_w}W`;
      document.getElementById('gpu-strip-vram').innerText = `${usedG} / ${totG} GB (${pct}%)`;
      const fill = document.getElementById('gpu-bar-fill');
      fill.style.width = `${pct}%`;
      fill.className = 'gpu-bar-fill' + (pct >= 92 ? ' crit' : (pct >= 78 ? ' warn' : ''));
      document.getElementById('c-gpu').innerText = `${usedG}/${totG} GB`;
      document.getElementById('c-gpu-sub').innerText = `${gpu.name} · ${gpu.gpu_util}% · ${gpu.temp_c}°C · ${gpu.power_w}W`;
    } else {
      document.getElementById('hdr-gpu').innerText = 'GPU: 未探测';
      document.getElementById('c-gpu').innerText = 'N/A';
      document.getElementById('c-gpu-sub').innerText = '未检测到 nvidia-smi';
    }

    // 8 Cards
    const preLive = sm.prefill_tok_s || spd.prefill_last || 0;
    const decLive = sm.decode_tok_s || spd.decode_last || 0;
    document.getElementById('c-prefill').innerText = preLive ? `${Number(preLive).toFixed(1)} tok/s` : '--';
    document.getElementById('c-prefill-sub').innerText = `今日均速 ${spd.prefill_avg != null ? spd.prefill_avg.toFixed(1) : '--'} | 峰值 ${spd.prefill_max != null ? spd.prefill_max.toFixed(1) : '--'}`;
    document.getElementById('c-decode').innerText = decLive ? `${Number(decLive).toFixed(1)} tok/s` : '--';
    document.getElementById('c-decode-sub').innerText = `今日均速 ${spd.decode_avg != null ? spd.decode_avg.toFixed(1) : '--'} | 峰值 ${spd.decode_max != null ? spd.decode_max.toFixed(1) : '--'}`;
    document.getElementById('c-ctx').innerText = `${fmt(conc.active_prompt_tokens || 0)} / ${fmtCtx(conc.slot_ctx)}`;
    document.getElementById('c-ctx-sub').innerText = `红线 ${fmtCtx(conc.guard_threshold)} · KV 命中率 ${hitRate}%`;

    const off = sm.drafts_offered || 0, acc = sm.drafts_accepted || 0;
    document.getElementById('c-mtp').innerText = off > 0 ? `${(acc / off * 100).toFixed(1)}%` : (conc.backend_online ? '待命中' : '-');
    document.getElementById('c-mtp-sub').innerText = off > 0 ? `采纳 ${fmt(acc)} / 提议 ${fmt(off)}` : '来自 /metrics 投机草稿统计';

    document.getElementById('c-queue').innerText = `${conc.queue_length || 0} 等待`;
    const holder = conc.active_holder ? `${conc.active_holder.label || conc.active_holder.key_id} (${conc.active_holder.held_s || 0}s)` : '空闲';
    document.getElementById('c-queue-sub').innerText = `持槽: ${holder} | P2 提权 ${conc.aging_boosts || 0} 次`;

    document.getElementById('c-guard').innerText = `${fmt(rt.guard_triggers || 0)} 次`;
    document.getElementById('c-guard-sub').innerText = `节省 ${fmt(rt.guard_saved_tokens || 0)} tok | 循环拦截 ${fmt((rt.loop_soft || 0) + (rt.loop_hard || 0))} | 补刀 ${fmt(rt.cont_rounds || 0)}`;

    document.getElementById('c-eng').innerText = conc.backend_online ? (sm.state || 'READY').toUpperCase() : 'OFFLINE';
    document.getElementById('c-eng-sub').innerText = conc.backend_online ? `版本 ${sm.engine_version || '-'} | 运行 ${sm.uptime_s || 0}s` : '后端引擎离线';

    // Slots
    const slots = conc.slots_detail || [];
    document.getElementById('slots-ts').innerText = conc.backend_online ? `活跃 ${conc.text_active || 0}/${conc.text_max || 1}` : '离线';
    document.getElementById('slots-grid').innerHTML = slots.length ? slots.map(s => `<div class="slot-card"><div style="display:flex;justify-content:space-between;font-weight:700;font-size:12px;"><span>Slot #${s.slot_num}</span><span style="color:${s.is_active ? '#00ff9d' : '#94a3b8'};">${esc((s.stage||'idle').toUpperCase())}</span></div><div style="font-size:11px;color:var(--text-muted);font-family:var(--mono);margin-top:4px;">Prompt ${fmt(s.n_prompt)} / ${fmtCtx(s.n_ctx)} (${s.ctx_pct||0}%)</div><div class="gpu-bar-wrap"><div class="gpu-bar-fill" style="width:${Math.min(100, s.ctx_pct||0)}%;"></div></div></div>`).join('') : '<div style="color:var(--text-muted);font-size:12px;">暂无槽位数据</div>';

    // Auto spec table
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

    // Recent table
    const rec = d.recent_requests || [];
    document.getElementById('recent-tag').innerText = `最近 ${rec.length} 条`;
    document.getElementById('recent-tbody').innerHTML = rec.length ? rec.map(r => {
      const hr = r.prompt_tokens > 0 ? ((r.cached_tokens || 0) / r.prompt_tokens * 100).toFixed(0) + '%' : '-';
      return `<tr><td>${esc(r.t || '-')}</td><td><span class="key-pill">${esc(r.client_name || r.key || '-')}</span></td><td>${esc(r.route || 'local')}</td><td title="${esc(r.task || '')}">${esc(fmtTask(r.task))}</td><td>${fmt(r.prompt_tokens)} / ${fmt(r.completion_tokens)} (${hr})</td><td>${r.trimmed ? '✂️ 裁剪' : (r.status || 'OK')}</td><td>${esc(r.ttft || '-')} / ${esc(r.tps || '-')}</td><td>${r.ms || 0}ms</td></tr>`;
    }).join('') : '<tr><td colspan="8" style="text-align:center;color:var(--text-muted);">暂无请求记录</td></tr>';

    if (d.mesh) renderMesh(d.mesh);
    renderCalendar(d.billing_all || {});
  } catch (e) { console.error(e); }
}

async function refreshPorts() {
  try {
    const res = await fetch('/api/ports');
    if (!res.ok) return;
    const d = await res.json();
    document.getElementById('ports-ts').innerText = '更新于 ' + new Date().toLocaleTimeString();
    document.getElementById('ports-grid').innerHTML = (d.ports || []).map(p => `<div class="port-box"><div style="font-size:13px;font-weight:700;">${p.online ? '🟢' : '🔴'} ${esc(p.port)} <span style="font-size:11px;color:var(--text-muted);font-weight:400;">${esc(p.name)}</span></div><div style="font-size:11px;color:var(--text-muted);margin-top:3px;">${esc(p.role || '')}</div><div style="font-size:10.5px;color:#38bdf8;font-family:var(--mono);margin-top:3px;">${esc(p.endpoint || '')}</div></div>`).join('');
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
