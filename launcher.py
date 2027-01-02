# -*- coding: utf-8 -*-
"""
Strata 统一启动器与 Windows 系统托盘（零重依赖 · 精装 ANSI TUI）
- 全部参数读三层配置：model_profiles.json -> config/node.local.json -> config/node.patch.json
- 彻底去除模型与路径硬编码，支持任意开源模型节点复用
- pystray / PIL / psutil 缺失时自动优雅降级为纯控制台模式
"""

import argparse
import copy
import ctypes
import json
import os
import re
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
import urllib.error
import urllib.request
import webbrowser

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

import cluster_mesh as cm

if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

LOGS_DIR = os.path.join(BASE_DIR, "logs")
RUNTIME_DIR = os.path.join(BASE_DIR, "runtime")
os.makedirs(LOGS_DIR, exist_ok=True)
os.makedirs(RUNTIME_DIR, exist_ok=True)

GATEWAY_PY = os.path.join(BASE_DIR, "gateway.py")
_LOCAL_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
_RE_ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]|\x1b\]8;;.*?\x1b\\")

g_child_procs = []
g_engine_tailer = None

_gateway_ops_lock = threading.Lock()
_gateway_manual_stop = threading.Event()
_gateway_shutting_down = threading.Event()
_failed_sync_commits = set()

WATCHDOG_POLL_S = 15.0
WATCHDOG_PROBE_TIMEOUT_S = 3.0
WATCHDOG_FAIL_THRESHOLD = 2
WATCHDOG_WINDOW_S = 600.0
WATCHDOG_MAX_RESTARTS = 3
WATCHDOG_HEALTHY_RESET_S = 600.0

AUTOSYNC_POLL_S = 60.0
AUTOSYNC_IDLE_CONFIRM_S = 15.0
AUTOSYNC_NET_BACKOFF_S = 300.0
AUTOSYNC_HEALTH_WAIT_S = 15.0
AUTOSYNC_CMD_TIMEOUT_S = 30.0
_AUTOSYNC_CORE_PY = ("gateway.py", "launcher.py", "cluster_mesh.py", "dashboard.py", "stop_services.py")


def _ansi_supported():
    if not (hasattr(sys.stdout, "isatty") and sys.stdout.isatty()):
        return False
    if os.name != "nt":
        return True
    try:
        k32 = ctypes.windll.kernel32
        h = k32.GetStdHandle(-11)
        mode = ctypes.c_uint32()
        return bool(k32.GetConsoleMode(h, ctypes.byref(mode)) and k32.SetConsoleMode(h, mode.value | 0x0004))
    except Exception:
        return False


_ANSI = _ansi_supported()
C_BORDER, C_DIM = "38;5;39", "38;5;240"
C_TITLE, C_KEY, C_VAL, C_MUTED = "1;38;5;51", "38;5;110", "38;5;255", "38;5;245"
C_OK, C_WARN, C_ERR, C_LINK = "1;38;5;82", "1;38;5;220", "1;38;5;203", "4;38;5;81"


def _c(code, text):
    return f"\033[{code}m{text}\033[0m" if _ANSI else str(text)


def _link(url, label=None):
    txt = label or url
    return f"\033]8;;{url}\033\\{_c(C_LINK, txt)}\033]8;;\033\\" if _ANSI else txt


def _vis_len(s):
    clean = _RE_ANSI.sub("", str(s))
    return sum(0 if unicodedata.combining(ch) else (2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1) for ch in clean)


def _pad(s, w):
    return s + " " * max(0, w - _vis_len(s))


def _box_w():
    try:
        cols = shutil.get_terminal_size((96, 30)).columns
    except Exception:
        cols = 96
    return max(80, min(cols - 2, 106))


def _box_top(title="", w=None, bdr=C_BORDER):
    w = w or _box_w()
    if not title:
        return _c(bdr, "╭" + "─" * (w - 2) + "╮")
    lbl = f" {title} "
    return _c(bdr, "╭──") + lbl + _c(bdr, "─" * max(0, w - 4 - _vis_len(lbl)) + "╮")


def _box_row(text, w=None, bdr=C_BORDER):
    w = w or _box_w()
    return _c(bdr, "│ ") + _pad(text, w - 4) + _c(bdr, " │")


def _box_bot(w=None, bdr=C_BORDER):
    w = w or _box_w()
    return _c(bdr, "╰" + "─" * (w - 2) + "╯")


def _bar(used, total, width=14, unit="GB"):
    if total <= 0:
        return _c(C_MUTED, "未探测")
    r = max(0.0, min(1.0, used / total))
    fill = int(round(r * width))
    col = C_OK if r < 0.72 else (C_WARN if r < 0.90 else C_ERR)
    return f"[{_c(col, '█' * fill)}{_c(C_DIM, '░' * (width - fill))}] {used:.1f}/{total:.1f} {unit}"


def is_port_open(port, host="127.0.0.1"):
    try:
        with socket.create_connection((host, int(port)), timeout=0.4):
            return True
    except Exception:
        return False


def probe_json(url, timeout=0.8):
    try:
        with _LOCAL_OPENER.open(urllib.request.Request(url), timeout=timeout) as r:
            if r.status == 200:
                return True, json.loads(r.read().decode("utf-8", errors="replace"))
    except Exception:
        pass
    return False, {}


def _norm_identity_token(val):
    return "".join(ch for ch in str(val or "").lower() if ch.isalnum())


def _profile_identity_tokens(profile_item):
    vals = []
    if isinstance(profile_item, dict):
        for key in ("id", "name", "local_model_id", "family"):
            if profile_item.get(key):
                vals.append(profile_item.get(key))
        mdl = profile_item.get("model")
        if isinstance(mdl, dict):
            for key in ("id", "name", "local_model_id"):
                if mdl.get(key):
                    vals.append(mdl.get(key))
    out = set()
    for v in vals:
        n = _norm_identity_token(v)
        if n:
            out.add(n)
    return out


def probe_backend_identity(port, timeout=0.6):
    """探测真实推理引擎模型标识（/health、/v1/status、/v1/models）。"""
    base = f"http://127.0.0.1:{int(port)}"
    tokens = set()
    family = ""
    health = {}
    online = False
    ok_h, d_h = probe_json(base + "/health", timeout=timeout)
    if ok_h and isinstance(d_h, dict):
        online = True
        health = d_h
        for key in ("model", "name"):
            val = d_h.get(key)
            if isinstance(val, str) and val.strip():
                tokens.add(val.strip())
        fam = d_h.get("family")
        if isinstance(fam, str) and fam.strip():
            family = fam.strip()
            tokens.add(family.strip())
        aliases = d_h.get("aliases")
        if isinstance(aliases, list):
            for a in aliases:
                if isinstance(a, str) and a.strip():
                    tokens.add(a.strip())
    if not tokens:
        ok_s, d_s = probe_json(base + "/v1/status", timeout=timeout)
        if ok_s and isinstance(d_s, dict):
            online = True
            if not health:
                health = d_s
            for key in ("model", "name"):
                val = d_s.get(key)
                if isinstance(val, str) and val.strip():
                    tokens.add(val.strip())
            fam = d_s.get("family")
            if isinstance(fam, str) and fam.strip():
                family = fam.strip()
                tokens.add(family.strip())
    if not tokens:
        ok_m, d_m = probe_json(base + "/v1/models", timeout=timeout)
        if ok_m and isinstance(d_m, dict):
            online = True
            for item in d_m.get("data") or []:
                if not isinstance(item, dict):
                    continue
                for key in ("id", "name"):
                    val = item.get(key)
                    if isinstance(val, str) and val.strip():
                        tokens.add(val.strip())
                aliases = item.get("aliases")
                if isinstance(aliases, list):
                    for a in aliases:
                        if isinstance(a, str) and a.strip():
                            tokens.add(a.strip())
    return {"online": online, "tokens": tokens, "family": family, "health": health}


def match_profile_id_from_identity(profiles, identity):
    if not isinstance(identity, dict) or not identity.get("online"):
        return ""
    norm_tokens = set()
    for tok in identity.get("tokens") or []:
        n = _norm_identity_token(tok)
        if n:
            norm_tokens.add(n)
    fam_norm = _norm_identity_token(identity.get("family"))
    if fam_norm:
        norm_tokens.add(fam_norm)
    if not norm_tokens:
        return ""
    scored = []
    for p in profiles or []:
        if not isinstance(p, dict):
            continue
        pid = str(p.get("id") or "")
        if not pid:
            continue
        p_toks = _profile_identity_tokens(p)
        score = 0
        for t in norm_tokens:
            if t in p_toks:
                score = max(score, 110 if t == fam_norm else 100 + len(t))
            elif fam_norm and t == fam_norm and _norm_identity_token(pid) == fam_norm:
                score = max(score, 115)
            elif len(t) >= 6 and any(len(pt) >= 6 and (t in pt or pt in t) for pt in p_toks):
                score = max(score, 50 + len(t))
        if score > 0:
            scored.append((score, pid))
    if not scored:
        return ""
    scored.sort(key=lambda item: (-item[0], item[1]))
    if len(scored) > 1 and scored[0][0] == scored[1][0]:
        return ""
    return scored[0][1]


def _read_runtime_active_hint_ids():
    """读取 engine.pid（校验存活）与 active_backend.json 中记录的档案线索，按可信度排序。"""
    hints = []
    try:
        import stop_services
        rec = stop_services.read_engine_pid(RUNTIME_DIR)
    except Exception:
        rec = None
    if isinstance(rec, dict):
        pid = int(rec.get("pid") or 0)
        alive = False
        try:
            import stop_services
            alive = stop_services._pid_alive(pid)
            if alive and rec.get("created_at") is not None:
                cur_ct = stop_services._process_create_time(pid)
                if cur_ct is not None and abs(cur_ct - float(rec["created_at"])) > 1.5:
                    alive = False
        except Exception:
            alive = False
        if alive:
            for key in ("profile_id", "profile_name"):
                v = str(rec.get(key) or "").strip().lower()
                if v:
                    hints.append(v)
    ab = os.path.join(RUNTIME_DIR, "active_backend.json")
    if os.path.isfile(ab):
        try:
            with open(ab, "r", encoding="utf-8-sig") as f:
                d = json.load(f)
            if isinstance(d, dict):
                for key in ("profile_id", "model_name"):
                    v = str(d.get(key) or "").strip().lower()
                    if v:
                        hints.append(v)
        except Exception:
            pass
    return hints


def _match_profile_from_hints(profiles, hints):
    for cand in hints or []:
        low = str(cand or "").strip().lower()
        if not low:
            continue
        for p in profiles or []:
            if not isinstance(p, dict):
                continue
            cands = {
                str(p.get(k) or "").strip().lower()
                for k in ("id", "name", "local_model_id")
            }
            if low in cands:
                return str(p.get("id") or "")
    return ""


def resolve_runtime_active_profile_id(profiles, port, use_hints=True):
    ident = probe_backend_identity(port, timeout=0.5)
    matched = match_profile_id_from_identity(profiles, ident)
    if matched:
        return matched
    if use_hints:
        return _match_profile_from_hints(profiles, _read_runtime_active_hint_ids())
    return ""


def get_hardware_summary(control_dir=""):
    gpu_name, vram_gb, vram_used_gb = "", 0.0, 0.0
    gpu_temp_c, gpu_util = None, None
    ram_gb, ram_avail_gb = 0.0, 0.0
    try:
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        res = subprocess.run(
            ["nvidia-smi", "--query-gpu=name,memory.total,memory.used,temperature.gpu,utilization.gpu", "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=2.5, creationflags=flags,
        )
        if res.returncode == 0 and res.stdout.strip():
            parts = [p.strip() for p in res.stdout.strip().splitlines()[0].split(",")]
            if len(parts) >= 3:
                gpu_name = parts[0]
                vram_gb = round(float(parts[1]) / 1024.0, 1)
                vram_used_gb = round(float(parts[2]) / 1024.0, 1)
            if len(parts) >= 4:
                try:
                    gpu_temp_c = int(float(parts[3]))
                except Exception:
                    pass
            if len(parts) >= 5:
                try:
                    gpu_util = int(float(parts[4]))
                except Exception:
                    pass
    except Exception:
        pass
    try:
        import psutil
        vm = psutil.virtual_memory()
        ram_gb = round(vm.total / (1024 ** 3), 1)
        ram_avail_gb = round(vm.available / (1024 ** 3), 1)
    except Exception:
        pass
    eng_ver = "-"
    if control_dir:
        vf = os.path.join(control_dir, "VERSION")
        if os.path.isfile(vf):
            try:
                eng_ver = open(vf, "r", encoding="utf-8").read().strip() or "-"
            except Exception:
                pass
    return {
        "gpu_name": gpu_name, "vram_gb": vram_gb, "vram_used_gb": vram_used_gb,
        "gpu_temp_c": gpu_temp_c, "gpu_util": gpu_util,
        "ram_gb": ram_gb, "ram_avail_gb": ram_avail_gb,
        "cpu_threads": os.cpu_count() or 0, "engine_ver": eng_ver,
    }


def _resolve_path(p):
    if not p:
        return ""
    return p if os.path.isabs(p) else os.path.normpath(os.path.join(BASE_DIR, p))


def _atomic_write_json(path, data):
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = f"{path}.tmp.{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def get_engine_profiles(node_cfg):
    """读取 engine_profiles 或 models 多模型档案列表（空列表表示沿用顶层 model+engine）。"""
    raw = node_cfg.get("engine_profiles")
    if not isinstance(raw, list) or not raw:
        raw = node_cfg.get("models")
    if not isinstance(raw, list):
        return []
    out = []
    for idx, item in enumerate(raw):
        if isinstance(item, dict):
            p = copy.deepcopy(item)
            p.setdefault("id", p.get("name") or f"profile-{idx + 1}")
            p.setdefault("name", p.get("local_model_id") or p["id"])
            out.append(p)
    return out


def apply_engine_profile(node_cfg, profile_item):
    """将选中的多模型档案深合并进 node_cfg 副本，不污染原始配置。"""
    cfg = copy.deepcopy(node_cfg)
    if not isinstance(profile_item, dict):
        return cfg
    mdl = cfg.setdefault("model", {})
    if isinstance(profile_item.get("model"), dict):
        mdl = cm.deep_merge(mdl, profile_item["model"])
    for key in ("id", "name", "local_model_id", "arch", "backend", "max_context", "aliases"):
        if key in profile_item:
            mdl[key] = copy.deepcopy(profile_item[key])
    cfg["model"] = mdl
    if isinstance(profile_item.get("engine"), dict):
        cfg["engine"] = cm.deep_merge(cfg.get("engine") or {}, profile_item["engine"])
    cfg["_active_profile"] = str(profile_item.get("name") or profile_item.get("id") or "")
    cfg["_active_profile_id"] = str(profile_item.get("id") or "")
    mdl_name = str(mdl.get("name") or mdl.get("id") or "")
    fam_id, fam_prof = cm.match_model_profile(mdl_name, base_dir=BASE_DIR)
    meta = dict(cfg.get("_meta") or {})
    meta["model_family"] = fam_id
    meta["capability_tags"] = list(fam_prof.get("capability_tags") or [])
    cfg["_meta"] = meta
    return cfg


def _resolve_ui_settings(node_cfg, force_preview=False):
    ui = (node_cfg or {}).get("ui") or {}
    theme = str(ui.get("theme") or "auto").strip().lower()
    try:
        timeout_s = max(0, int(ui.get("auto_select_timeout_s", 0)))
    except (TypeError, ValueError):
        timeout_s = 0
    if theme not in ("auto", "rich", "ansi", "minimal"):
        theme = "auto"

    def _has_rich():
        try:
            import rich.console  # noqa: F401
            import rich.panel  # noqa: F401
            import rich.table  # noqa: F401
            return True
        except Exception:
            return False

    if theme == "minimal":
        mode = "minimal"
    elif theme == "ansi":
        mode = "ansi" if (_ANSI or force_preview) else "minimal"
    elif theme == "rich":
        mode = "rich" if _has_rich() else ("ansi" if (_ANSI or force_preview) else "minimal")
    else:
        if _has_rich():
            mode = "rich"
        elif _ANSI or force_preview:
            mode = "ansi"
        else:
            mode = "minimal"
    return mode, timeout_s


def _extract_profile_summary(profile_item, node_cfg):
    explicit = str(profile_item.get("summary") or "").strip()
    if explicit:
        return explicit
    eng = cm.deep_merge((node_cfg or {}).get("engine") or {}, profile_item.get("engine") or {})
    tags = []
    args = [str(x) for x in (eng.get("args") or [])]
    payload = eng.get("config_payload") if isinstance(eng.get("config_payload"), dict) else {}

    def _arg_val(flag):
        if flag in args:
            i = args.index(flag)
            if i + 1 < len(args):
                return args[i + 1]
        return ""

    kv = _arg_val("--kv") or payload.get("kv") or payload.get("kv_cache") or ""
    if kv:
        tags.append(f"KV={kv}")
    spec = (eng.get("mtp") or {}).get("spec") or payload.get("spec") or _arg_val("--spec")
    if spec:
        tags.append(f"spec={spec}")
    pf = _arg_val("--prefill") or payload.get("prefill")
    if pf:
        tags.append(f"prefill={pf}")
    draft = str(payload.get("draft") or payload.get("draft_model") or "")
    if draft:
        tags.append(os.path.basename(draft).replace(".gguf", ""))
    elif (eng.get("mtp") or {}).get("path"):
        tags.append("MTP")
    if (eng.get("vision") or {}).get("enabled") or "--vision" in args:
        tags.append("vision")
    return " · ".join(tags[:4]) if tags else str(eng.get("mode") or "strata")


def _probe_peer_brief(peer, cluster_cfg):
    cid = str((cluster_cfg or {}).get("cluster_id") or "")
    sec = str((cluster_cfg or {}).get("cluster_secret") or "")
    if not cm.is_cluster_configured(cid, sec):
        return False, "本地隔离"
    url = str(peer.get("url") or "").rstrip("/")
    if not url:
        return False, "未配地址"
    hdrs = {"X-Cluster-ID": cid, "X-Cluster-Token": str(peer.get("cluster_secret") or sec)}
    if peer.get("api_key"):
        hdrs["Authorization"] = f"Bearer {peer['api_key']}"
    try:
        req = urllib.request.Request(f"{url}/api/cluster/status", headers=hdrs, method="GET")
        with _LOCAL_OPENER.open(req, timeout=0.5) as r:
            if r.status == 200:
                d = json.loads(r.read().decode("utf-8", errors="replace"))
                st = "空闲" if d.get("is_idle") else "忙碌"
                return True, f"在线 ({st})"
    except Exception:
        pass
    return False, "未启动"


def collect_service_matrix(node_cfg):
    """只读采集本机引擎、网关、已启用 sidecars 与 peers 状态矩阵。"""
    net = node_cfg.get("network") or {}
    eng = node_cfg.get("engine") or {}
    cl = node_cfg.get("cluster") or {}
    gw_port = int(net.get("listen_port", 8081))
    eng_port = int(net.get("backend_port", 8083))
    eng_mode = str(eng.get("mode") or "strata").lower()

    rows = []
    eng_ok = is_port_open(eng_port)
    rows.append(("引擎", f"推理引擎", f":{eng_port} ({eng_mode})", eng_ok, "在线" if eng_ok else "未启动"))
    gw_ok = is_port_open(gw_port)
    rows.append(("网关", f"统一网关", f":{gw_port} (http)", gw_ok, "在线" if gw_ok else "未启动"))
    for sc in get_enabled_sidecars(node_cfg):
        ok = _sidecar_alive(sc)
        rows.append(("侧挂", sc["name"], f":{sc['port']} (sidecar)", ok, "在线" if ok else "未启动"))
    for p in cl.get("peers") or []:
        if not isinstance(p, dict) or not p.get("url"):
            continue
        ok, label = _probe_peer_brief(p, cl)
        name = str(p.get("display_name") or p.get("node_id") or "peer")
        rows.append(("对端", name, str(p["url"]), ok, label))
    return rows


def _cluster_badge_info(node_cfg):
    cl = (node_cfg or {}).get("cluster") or {}
    cid = str(cl.get("cluster_id") or "").strip()
    sec = str(cl.get("cluster_secret") or "").strip()
    if cm.is_cluster_configured(cid, sec):
        return True, f"🔒 {cid}"
    return False, "⚠️ 本地隔离"


def _make_rich_console(force_preview=False):
    from rich.console import Console
    return Console(force_terminal=True if force_preview else None, highlight=False)


def _render_banner_rich(node_cfg, hw, rows, force_preview=False):
    from rich import box
    from rich.panel import Panel
    from rich.table import Table
    from rich.text import Text

    con = _make_rich_console(force_preview)
    net = node_cfg.get("network") or {}
    mdl = node_cfg.get("model") or {}
    meta = node_cfg.get("_meta") or {}
    sha = cm.compute_core_sha256(BASE_DIR)
    git_c, git_d = cm.get_git_info(BASE_DIR)
    role = str(node_cfg.get("node_role") or "follower").upper()
    role_style = "bold bright_green" if role == "MAINTAINER" else "bold cyan"
    iso_ok, iso_txt = _cluster_badge_info(node_cfg)
    iso_style = "bold bright_cyan" if iso_ok else "bold yellow"

    title = Text()
    title.append("⚡ STRATA UNIFIED STACK", style="bold bright_cyan")
    title.append("  ·  ", style="dim")
    title.append(str(node_cfg.get("display_name") or node_cfg.get("node_id") or "node"), style="bold white")
    title.append(f"  [{role}]", style=role_style)

    body = Text()
    body.append("Git ", style="dim")
    body.append(f"{git_c}{'*' if git_d else ''}", style="bold white")
    body.append("  SHA256 ", style="dim")
    body.append(sha, style="bright_cyan")
    body.append("  隔离 ", style="dim")
    body.append(iso_txt, style=iso_style)
    body.append("  端口 ", style="dim")
    body.append(f":{net.get('listen_port', 8081)}→:{net.get('backend_port', 8083)}", style="bright_green")
    body.append("\n模型 ", style="dim")
    body.append(str(mdl.get("name") or mdl.get("local_model_id") or "-"), style="bold white")
    body.append(f"  [{meta.get('model_family', '-')}]  ctx={int(mdl.get('max_context', 0)) // 1024}K", style="cyan")

    con.print(Panel(body, title=title, box=box.ROUNDED, border_style="bright_cyan", padding=(0, 1)))

    # 硬件与算力状态条（无显卡时静默省略 GPU 段）
    hw_parts = []
    if hw.get("vram_gb", 0) > 0:
        ratio = max(0.0, min(1.0, hw["vram_used_gb"] / hw["vram_gb"]))
        bw = 16
        fill = int(round(ratio * bw))
        bar_col = "bright_green" if ratio < 0.72 else ("yellow" if ratio < 0.90 else "bright_red")
        t_txt = f"  {hw['gpu_temp_c']}°C" if hw.get("gpu_temp_c") is not None else ""
        hw_line = Text()
        hw_line.append("🎮 ", style="bold")
        hw_line.append(f"{hw['gpu_name']}  ", style="bold white")
        hw_line.append("█" * fill, style=bar_col)
        hw_line.append("░" * (bw - fill), style="dim")
        hw_line.append(f" {hw['vram_used_gb']:.1f}/{hw['vram_gb']:.1f} GB{t_txt}", style="bright_cyan")
        hw_parts.append(hw_line)
    if hw.get("ram_gb", 0) > 0:
        r_used = max(0.0, hw["ram_gb"] - hw["ram_avail_gb"])
        r_line = Text()
        r_line.append("🧠 内存 ", style="dim")
        r_line.append(f"可用 {hw['ram_avail_gb']:.1f} / 总计 {hw['ram_gb']:.1f} GB (已用 {r_used:.1f} GB)", style="white")
        if hw.get("cpu_threads"):
            r_line.append(f"   CPU {hw['cpu_threads']}T", style="dim")
        if hw.get("engine_ver") and hw["engine_ver"] != "-":
            r_line.append(f"   引擎 v{hw['engine_ver']}", style="dim")
        hw_parts.append(r_line)
    if hw_parts:
        joined = Text("\n").join(hw_parts)
        con.print(Panel(joined, title="[bold bright_green]硬件与算力状态[/]", box=box.ROUNDED, border_style="green", padding=(0, 1)))

    # 服务与侧挂状态矩阵表（单层极简框线，避免双层边框）
    tbl = Table(box=box.SIMPLE_HEAD, header_style="bold bright_cyan", expand=True, padding=(0, 1))
    tbl.add_column("类别", width=6)
    tbl.add_column("服务", min_width=14)
    tbl.add_column("端点 / 模式", min_width=22)
    tbl.add_column("状态", min_width=12)
    for cat, name, ep, ok, label in rows:
        st_txt = f"[bright_green]🟢 {label}[/]" if ok else f"[dim]⚪ {label}[/]"
        tbl.add_row(cat, name, ep, st_txt)
    con.print(Panel(tbl, title="[bold cyan]服务与侧挂状态矩阵[/]", box=box.ROUNDED, border_style="blue", padding=(0, 1)))


def _render_banner_ansi(node_cfg, hw, rows):
    w = _box_w()
    net = node_cfg.get("network") or {}
    mdl = node_cfg.get("model") or {}
    meta = node_cfg.get("_meta") or {}
    sha = cm.compute_core_sha256(BASE_DIR)
    git_c, git_d = cm.get_git_info(BASE_DIR)
    role = str(node_cfg.get("node_role") or "follower").upper()
    iso_ok, iso_txt = _cluster_badge_info(node_cfg)
    disp = str(node_cfg.get("display_name") or node_cfg.get("node_id") or "node")

    print(_box_top(_c(C_TITLE, f"⚡ STRATA UNIFIED STACK · {disp} [{role}]"), w=w))
    print(_box_row(f"Git {_c(C_VAL, f'{git_c}{chr(42) if git_d else chr(0)}'.rstrip(chr(0)))}   SHA256 {_c(C_TITLE, sha)}   隔离 {_c(C_OK if iso_ok else C_WARN, iso_txt)}", w=w))
    print(_box_row(f"模型 {_c(C_VAL, mdl.get('name', '-'))} [{meta.get('model_family', '-')}] ctx={int(mdl.get('max_context', 0)) // 1024}K   端口 :{net.get('listen_port', 8081)} → :{net.get('backend_port', 8083)}", w=w))
    if hw.get("vram_gb", 0) > 0:
        t_txt = f"  {hw['gpu_temp_c']}°C" if hw.get("gpu_temp_c") is not None else ""
        print(_box_row(f"GPU {_c(C_VAL, hw['gpu_name'])}  {_bar(hw['vram_used_gb'], hw['vram_gb'])}{t_txt}", w=w))
    if hw.get("ram_gb", 0) > 0:
        print(_box_row(f"内存 可用 {hw['ram_avail_gb']:.1f} / {hw['ram_gb']:.1f} GB   CPU {hw['cpu_threads']}T   引擎 v{hw['engine_ver']}", w=w))
    print(_box_top(_c(C_KEY, "服务与侧挂状态矩阵"), w=w, bdr=C_DIM))
    for cat, name, ep, ok, label in rows:
        st = _c(C_OK, f"🟢 {label}") if ok else _c(C_MUTED, f"⚪ {label}")
        print(_box_row(f"{_pad(cat, 6)} {_pad(name, 18)} {_pad(ep, 26)} {st}", w=w, bdr=C_DIM))
    print(_box_bot(w=w, bdr=C_DIM), flush=True)


def _render_banner_minimal(node_cfg, hw, rows):
    net = node_cfg.get("network") or {}
    mdl = node_cfg.get("model") or {}
    sha = cm.compute_core_sha256(BASE_DIR)
    git_c, git_d = cm.get_git_info(BASE_DIR)
    role = str(node_cfg.get("node_role") or "follower").upper()
    _, iso_txt = _cluster_badge_info(node_cfg)
    print(f"=== STRATA UNIFIED STACK | {node_cfg.get('display_name') or node_cfg.get('node_id')} [{role}] ===")
    print(f"Git: {git_c}{'*' if git_d else ''} | SHA256: {sha} | 隔离: {iso_txt}")
    print(f"模型: {mdl.get('name', '-')} (ctx={int(mdl.get('max_context', 0)) // 1024}K) | 端口: :{net.get('listen_port', 8081)} -> :{net.get('backend_port', 8083)}")
    if hw.get("vram_gb", 0) > 0:
        t_txt = f" {hw['gpu_temp_c']}C" if hw.get("gpu_temp_c") is not None else ""
        print(f"GPU: {hw['gpu_name']} {hw['vram_used_gb']:.1f}/{hw['vram_gb']:.1f} GB{t_txt}")
    if hw.get("ram_gb", 0) > 0:
        print(f"RAM: 可用 {hw['ram_avail_gb']:.1f}/{hw['ram_gb']:.1f} GB | CPU {hw['cpu_threads']}T")
    for cat, name, ep, ok, label in rows:
        print(f"  [{cat}] {name} | {ep} | {'ON' if ok else 'OFF'} ({label})")


def render_dashboard_banner(node_cfg, hw, theme_mode="auto", force_preview=False):
    rows = collect_service_matrix(node_cfg)
    if theme_mode == "rich":
        try:
            _render_banner_rich(node_cfg, hw, rows, force_preview=force_preview)
            return
        except Exception:
            pass
    if theme_mode == "ansi":
        _render_banner_ansi(node_cfg, hw, rows)
    else:
        _render_banner_minimal(node_cfg, hw, rows)


def render_profile_cards(node_cfg, profiles, theme_mode="auto", force_preview=False):
    """当 engine_profiles >= 2 时渲染带边框编号卡片。"""
    if len(profiles) < 2:
        return
    if theme_mode == "rich":
        try:
            from rich.columns import Columns
            from rich.panel import Panel
            from rich.text import Text
            con = _make_rich_console(force_preview)
            cards = []
            for idx, p in enumerate(profiles, 1):
                ctx_v = int(p.get("max_context") or (p.get("model") or {}).get("max_context") or (node_cfg.get("model") or {}).get("max_context") or 0)
                ctx_tag = f"{ctx_v // 1024}K" if ctx_v > 0 else "-"
                mode_tag = str((p.get("engine") or {}).get("mode") or (node_cfg.get("engine") or {}).get("mode") or "strata")
                mid = str(p.get("local_model_id") or p.get("name") or p.get("id"))
                summary = _extract_profile_summary(p, node_cfg)
                star = " ★ 默认" if idx == 1 else ""
                bdr = "bright_green" if idx == 1 else "bright_cyan"
                txt = Text()
                txt.append(f"[{idx}]{star}\n", style="bold bright_green" if idx == 1 else "bold bright_cyan")
                txt.append(f"{mid}\n", style="bold white")
                txt.append(f"上下文: {ctx_tag}  |  模式: {mode_tag}\n", style="cyan")
                txt.append(summary, style="dim")
                cards.append(Panel(txt, border_style=bdr, padding=(0, 1)))
            con.print(Panel(Columns(cards, equal=True, expand=True), title="[bold bright_cyan]多模型档案选择[/]", border_style="cyan", padding=(0, 1)))
            return
        except Exception:
            pass
    if theme_mode == "ansi":
        w = _box_w()
        print(_box_top(_c(C_TITLE, "多模型档案选择"), w=w, bdr=C_BORDER))
        for idx, p in enumerate(profiles, 1):
            ctx_v = int(p.get("max_context") or (p.get("model") or {}).get("max_context") or (node_cfg.get("model") or {}).get("max_context") or 0)
            ctx_tag = f"{ctx_v // 1024}K" if ctx_v > 0 else "-"
            mid = str(p.get("local_model_id") or p.get("name") or p.get("id"))
            summary = _extract_profile_summary(p, node_cfg)
            star = _c(C_OK, " ★ 默认") if idx == 1 else ""
            print(_box_row(f"{_c(C_TITLE, f'[{idx}]')}{star}  {_c(C_VAL, mid)}  ({ctx_tag})  {_c(C_MUTED, summary)}", w=w))
        print(_box_bot(w=w), flush=True)
    else:
        print("多模型档案:")
        for idx, p in enumerate(profiles, 1):
            ctx_v = int(p.get("max_context") or (p.get("model") or {}).get("max_context") or (node_cfg.get("model") or {}).get("max_context") or 0)
            ctx_tag = f"{ctx_v // 1024}K" if ctx_v > 0 else "-"
            mid = str(p.get("local_model_id") or p.get("name") or p.get("id"))
            summary = _extract_profile_summary(p, node_cfg)
            print(f"  [{idx}]{' *默认' if idx == 1 else ''} {mid} ({ctx_tag}) - {summary}")


def _prompt_with_timeout(prompt_text, timeout_s=0):
    if timeout_s > 0 and os.name == "nt" and hasattr(sys.stdin, "isatty") and sys.stdin.isatty():
        try:
            import msvcrt
            buf = []
            deadline = time.monotonic() + timeout_s
            last_sec = -1
            while True:
                rem = max(0, int(round(deadline - time.monotonic())))
                if rem != last_sec:
                    sys.stdout.write(f"\r{prompt_text} ({rem}s 后默认 1): {''.join(buf)}")
                    sys.stdout.flush()
                    last_sec = rem
                if msvcrt.kbhit():
                    ch = msvcrt.getwch()
                    if ch in ("\r", "\n"):
                        print()
                        return "".join(buf).strip()
                    if ch == "\b":
                        if buf:
                            buf.pop()
                    elif ch in ("\x03", "\x1b"):
                        print()
                        return "q"
                    else:
                        buf.append(ch)
                    sys.stdout.write(f"\r{prompt_text} ({rem}s 后默认 1): {''.join(buf)} ")
                    sys.stdout.flush()
                if time.monotonic() >= deadline:
                    print()
                    return "".join(buf).strip()
                time.sleep(0.08)
        except Exception:
            pass
    try:
        return input(f"{prompt_text}: ").strip()
    except EOFError:
        return ""


def log_stage(tag, msg, level="ok", theme_mode=None):
    ts = time.strftime("%H:%M:%S")
    mode = theme_mode or ("ansi" if _ANSI else "minimal")
    if mode == "rich":
        try:
            col = {"ok": "bright_green", "warn": "yellow", "err": "bright_red", "info": "bright_cyan"}.get(level, "white")
            _make_rich_console(False).print(f"[dim][{ts}][/] [{col}][{tag}][/] {msg}")
            return
        except Exception:
            pass
    if mode == "ansi":
        col = {"ok": C_OK, "warn": C_WARN, "err": C_ERR, "info": C_TITLE}.get(level, C_VAL)
        print(f"{_c(C_MUTED, f'[{ts}]')} {_c(col, f'[{tag}]')} {msg}", flush=True)
    else:
        print(f"[{ts}] [{tag}] {msg}", flush=True)


def render_ready_summary(node_cfg, tray_msg, theme_mode="auto", force_preview=False):
    net = node_cfg.get("network") or {}
    gw_port = int(net.get("listen_port", 8081))
    dash_url = f"http://127.0.0.1:{gw_port}/dashboard"
    api_url = f"http://127.0.0.1:{gw_port}/v1"
    if theme_mode == "rich":
        try:
            from rich.panel import Panel
            from rich.text import Text
            t = Text()
            t.append("🌐 监控大屏  ", style="bright_cyan")
            t.append(f"{dash_url}\n", style="bold underline white")
            t.append("🔌 OpenAI API ", style="bright_green")
            t.append(f"{api_url}\n", style="bold white")
            t.append("💡 托盘提示  ", style="yellow")
            t.append(f"{tray_msg}   (按 Ctrl+C 安全停止全部服务)", style="dim")
            _make_rich_console(force_preview).print(Panel(t, title="[bold bright_green]✅ 服务就绪[/]", border_style="bright_green", padding=(0, 1)))
            return
        except Exception:
            pass
    if theme_mode == "ansi":
        w = _box_w()
        print(_box_top(_c(C_OK, "✅ 服务就绪"), w=w, bdr=C_OK))
        print(_box_row(f"🌐 监控大屏   {_link(dash_url)}", w=w, bdr=C_OK))
        print(_box_row(f"🔌 OpenAI API {_c(C_VAL, api_url)}", w=w, bdr=C_OK))
        print(_box_row(f"💡 托盘提示   {tray_msg} (按 Ctrl+C 安全停止)", w=w, bdr=C_OK))
        print(_box_bot(w=w, bdr=C_OK), flush=True)
    else:
        print(f"=== 服务就绪 ===\n监控大屏: {dash_url}\nOpenAI API: {api_url}\n托盘提示: {tray_msg} (按 Ctrl+C 安全停止)", flush=True)


def select_engine_profile(node_cfg, selector="", interactive=True, theme_mode="auto", timeout_s=0, force_preview=False):
    """选择要启动的模型档案（--profile 优先，其次高亮卡片+倒计时菜单，q 退出返回 None）。"""
    profiles = get_engine_profiles(node_cfg)
    if not profiles:
        return node_cfg
    sel = str(selector or "").strip()
    if sel:
        if sel.isdigit():
            idx = int(sel) - 1
            if 0 <= idx < len(profiles):
                return apply_engine_profile(node_cfg, profiles[idx])
        low = sel.lower()
        for p in profiles:
            cand = " ".join(str(p.get(k) or "") for k in ("id", "name", "local_model_id")).lower()
            if low == str(p.get("id") or "").lower() or low in cand:
                return apply_engine_profile(node_cfg, p)
        log_stage("提示", f"未匹配到档案 '{sel}'，回退默认第 1 项。", "warn", theme_mode)
        return apply_engine_profile(node_cfg, profiles[0])
    if len(profiles) > 1 and interactive and hasattr(sys.stdin, "isatty") and sys.stdin.isatty():
        render_profile_cards(node_cfg, profiles, theme_mode=theme_mode, force_preview=force_preview)
        ans = _prompt_with_timeout("直接回车默认启动第 1 套，输入编号切换，q 退出", timeout_s=timeout_s)
        if ans.lower() == "q":
            return None
        if ans.isdigit() and 1 <= int(ans) <= len(profiles):
            return apply_engine_profile(node_cfg, profiles[int(ans) - 1])
    port = int((node_cfg.get("network") or {}).get("backend_port", 8083))
    try:
        runtime_id = resolve_runtime_active_profile_id(profiles, port)
    except Exception:
        runtime_id = ""
    if runtime_id:
        low = runtime_id.lower()
        for p in profiles:
            if str(p.get("id") or "").strip().lower() == low:
                return apply_engine_profile(node_cfg, p)
    return apply_engine_profile(node_cfg, profiles[0])


def _format_tokens(items, mapping):
    out = []
    for item in items:
        s = str(item)
        for k, v in mapping.items():
            s = s.replace("{" + k + "}", str(v))
        out.append(s)
    return out


def _replace_ctx_in_obj(obj, ctx):
    if isinstance(obj, dict):
        return {
            k: (int(ctx) if k in ("max_context", "max_ctx", "context_length") and isinstance(v, (int, float)) else _replace_ctx_in_obj(v, ctx))
            for k, v in obj.items()
        }
    if isinstance(obj, list):
        return [_replace_ctx_in_obj(x, ctx) for x in obj]
    return obj


def _normalize_cmd(cmd_val, args_val=None):
    if isinstance(cmd_val, list):
        base = [str(x) for x in cmd_val if str(x)]
    elif isinstance(cmd_val, str) and cmd_val.strip():
        base = shlex.split(cmd_val, posix=(os.name != "nt"))
    else:
        base = []
    extra = [str(x) for x in (args_val or [])]
    return base + extra


def build_engine_command_and_config(node_cfg, ctx_override=0, mock=False, write_files=True):
    """按 engine.mode (strata | basalt | command) 构造启动命令与运行时配置。"""
    net = node_cfg.get("network") or {}
    mdl = node_cfg.get("model") or {}
    eng = node_cfg.get("engine") or {}
    mode = str(eng.get("mode") or "strata").strip().lower()
    if mode not in ("strata", "basalt", "command"):
        raise ValueError(f"不支持的 engine.mode: {mode}")
    port = int(net.get("backend_port", 8083))
    host = str(net.get("backend_host", "127.0.0.1"))
    eff_ctx = int(ctx_override or mdl.get("max_context") or 131072)

    if mode == "strata":
        control_dir = _resolve_path(eng.get("control_dir", "control"))
        ctl_py = os.path.join(control_dir, "python", "python.exe")
        srv_py = os.path.join(control_dir, "serve", "server.py")
        py_exe = ctl_py if os.path.isfile(ctl_py) else sys.executable
        cfg_path = os.path.join(RUNTIME_DIR, "engine_config.json")
        if mock:
            cmd = [py_exe, srv_py, "--engine", "mock", "--host", "127.0.0.1", "--port", str(port)]
        else:
            if write_files:
                cfg_path, eff_ctx = build_engine_config(node_cfg, ctx_override=ctx_override)
            cmd = [py_exe, srv_py, "--engine", "strata", "--config", cfg_path, "--host", "127.0.0.1", "--port", str(port)]
        env = dict(os.environ)
        env["PYTHONPATH"] = control_dir
        env["PYTHONNOUSERSITE"] = "1"
        env["PYTHONUNBUFFERED"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        for k, v in (eng.get("env") or {}).items():
            env[str(k)] = str(v)
        return {
            "mode": "strata", "cmd": cmd, "cwd": control_dir, "env": env,
            "runtime_config_path": cfg_path, "server_py": srv_py,
            "ready_paths": [], "ready_timeout_s": int(eng.get("ready_timeout_s", 120)),
            "ctx": eff_ctx,
        }

    # basalt / command 通用模式
    rt_raw = str(eng.get("runtime_config_path") or "").strip()
    rt_path = _resolve_path(rt_raw) if rt_raw else ""
    payload = eng.get("config_payload")
    if isinstance(payload, dict) and payload and rt_path and write_files:
        eff_payload = _replace_ctx_in_obj(copy.deepcopy(payload), eff_ctx) if ctx_override else copy.deepcopy(payload)
        _atomic_write_json(rt_path, eff_payload)

    fmt_map = {
        "port": port, "backend_port": port, "host": host,
        "config_path": rt_path, "ctx": eff_ctx,
        "model_name": str(mdl.get("name") or ""), "model_id": str(mdl.get("id") or ""),
        "base_dir": BASE_DIR,
    }
    raw_cmd = _normalize_cmd(eng.get("cmd") or eng.get("exe"), eng.get("args"))
    cmd = _format_tokens(raw_cmd, fmt_map)
    cwd = _resolve_path(eng.get("cwd", "")) or BASE_DIR
    env = dict(os.environ)
    env["PYTHONUNBUFFERED"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    for k, v in (eng.get("env") or {}).items():
        env[str(k)] = str(v).format(**fmt_map) if "{" in str(v) else str(v)
    ready_paths = [str(p) for p in (eng.get("ready_paths") or ["/health", "/v1/models"]) if str(p).strip()]
    return {
        "mode": mode, "cmd": cmd, "cwd": cwd, "env": env,
        "runtime_config_path": rt_path, "server_py": "",
        "ready_paths": ready_paths, "ready_timeout_s": int(eng.get("ready_timeout_s", 120)),
        "ctx": eff_ctx,
    }


def get_enabled_sidecars(node_cfg):
    out = []
    for raw in node_cfg.get("sidecars") or []:
        if not isinstance(raw, dict) or not raw.get("enabled", False):
            continue
        name = str(raw.get("name") or f"sidecar-{raw.get('port', len(out))}").strip()
        port = int(raw.get("port") or 0)
        health_url = str(raw.get("health_url") or (f"http://127.0.0.1:{port}/health" if port > 0 else "")).strip()
        cmd = _normalize_cmd(raw.get("cmd"), raw.get("args"))
        cwd = _resolve_path(raw.get("cwd", "")) or BASE_DIR
        env = dict(os.environ)
        for k, v in (raw.get("env") or {}).items():
            env[str(k)] = str(v)
        out.append({
            "name": name, "enabled": True, "port": port, "health_url": health_url,
            "cmd": cmd, "cwd": cwd, "env": env, "wait_ready_s": float(raw.get("wait_ready_s", 15.0)),
        })
    return out


def _sidecar_alive(sc):
    if sc.get("port", 0) > 0 and is_port_open(sc["port"]):
        return True
    if sc.get("health_url"):
        ok, _ = probe_json(sc["health_url"], timeout=0.6)
        if ok:
            return True
    return False


def start_sidecars(node_cfg):
    """拉起所有 enabled: true 的可选侧挂服务；已在监听则直接挂载不重复拉起。"""
    sidecars = get_enabled_sidecars(node_cfg)
    started = []
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    for sc in sidecars:
        if _sidecar_alive(sc):
            print(f"  {_c(C_OK, '✔')} 侧挂服务 {sc['name']} (:{sc['port']}) 已在运行中", flush=True)
            continue
        if not sc["cmd"]:
            print(f"  {_c(C_WARN, '▲')} 侧挂服务 {sc['name']} 未配置 cmd，跳过启动", flush=True)
            continue
        safe_name = re.sub(r"[^A-Za-z0-9_.-]+", "_", sc["name"])
        lp = os.path.join(LOGS_DIR, f"sidecar_{safe_name}_{time.strftime('%Y%m%d')}.log")
        lf = open(lp, "a", encoding="utf-8", errors="replace")
        proc = subprocess.Popen(
            sc["cmd"], cwd=sc["cwd"], env=sc["env"],
            stdout=lf, stderr=subprocess.STDOUT, creationflags=flags,
        )
        g_child_procs.append(proc)
        deadline = time.monotonic() + max(1.0, sc["wait_ready_s"])
        ready = False
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                break
            if _sidecar_alive(sc):
                ready = True
                break
            time.sleep(0.25)
        if ready:
            print(f"  {_c(C_OK, '✔')} 侧挂服务 {sc['name']} (:{sc['port']}) 已就绪 (PID={proc.pid})", flush=True)
        elif proc.poll() is not None:
            print(f"  {_c(C_ERR, '✖')} 侧挂服务 {sc['name']} 退出 code={proc.returncode} (日志: {lp})", flush=True)
        else:
            print(f"  {_c(C_WARN, '▲')} 侧挂服务 {sc['name']} (:{sc['port']}) 仍在初始化 (日志: {lp})", flush=True)
        started.append((sc["name"], proc))
    return started


def build_engine_config(node_cfg, ctx_override=0):
    """由三层合并配置动态生成运行时引擎配置至 runtime/engine_config.json（绝不硬编码模型）。"""
    mdl = node_cfg.get("model") or {}
    eng = node_cfg.get("engine") or {}
    ctx = int(ctx_override or mdl.get("max_context") or 131072)
    args = [str(x) for x in (eng.get("args") or [])]
    # 若通过 --ctx 覆写，同步替换 --max-context / --max-ctx 参数值
    if ctx_override:
        for flag in ("--max-context", "--max-ctx"):
            if flag in args:
                idx = args.index(flag)
                if idx + 1 < len(args):
                    args[idx + 1] = str(ctx)

    cfg = {
        "schema_version": 1,
        "model_name": mdl.get("local_model_id") or mdl.get("name") or mdl.get("id") or "local-model",
        "arch": mdl.get("arch") or "auto",
        "backend": mdl.get("backend") or "cuda",
        "exe": _resolve_path(eng.get("exe", "")),
        "cwd": _resolve_path(eng.get("cwd", "")) or os.path.dirname(_resolve_path(eng.get("exe", ""))),
        "lib_dirs": [_resolve_path(d) for d in (eng.get("lib_dirs") or [])],
        "tokenizer": _resolve_path(eng.get("tokenizer", "")),
        "log": _resolve_path(eng.get("log", "logs/8083_engine_cpp.log")),
        "args": args,
        "aliases": list(mdl.get("aliases") or []),
        "open_browser": bool(eng.get("open_browser", False)),
    }
    if eng.get("answer_room") is not None:
        cfg["answer_room"] = bool(eng["answer_room"])
    vis = eng.get("vision") or {}
    if vis.get("enabled") and vis.get("exe") and os.path.isfile(_resolve_path(vis["exe"])):
        cfg["vision"] = {
            "exe": _resolve_path(vis["exe"]),
            "mmproj": _resolve_path(vis.get("mmproj", "")),
            "model": _resolve_path(vis.get("model", "")),
            "gpu": bool(vis.get("gpu", True)),
            "elastic_idle_s": int(vis.get("elastic_idle_s", 45)),
            "max_tokens": int(vis.get("max_tokens", 1024)),
            "threads": int(vis.get("threads", 4)),
        }
    mtp = eng.get("mtp") or {}
    if mtp.get("path") and os.path.exists(_resolve_path(mtp["path"])):
        cfg["qwen4_mtp"] = _resolve_path(mtp["path"])
        cfg["qwen4_mtp_mode"] = str(mtp.get("mode", "auto"))
        if mtp.get("spec"):
            cfg["qwen4_mtp_spec"] = int(mtp["spec"])

    out_path = os.path.join(RUNTIME_DIR, "engine_config.json")
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
    return out_path, ctx


def write_active_backend(model_name, max_context, profile_id="", runtime_dir=None):
    path = os.path.join(runtime_dir or RUNTIME_DIR, "active_backend.json")
    payload = {
        "model_name": model_name,
        "max_context": int(max_context),
        "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    if profile_id:
        payload["profile_id"] = str(profile_id)
    _atomic_write_json(path, payload)


def _read_log_last_line(log_path, start_offset=0, max_bytes=65536):
    if not log_path or not os.path.isfile(log_path):
        return ""
    try:
        size = os.path.getsize(log_path)
        pos = max(0, min(int(start_offset or 0), size))
        if size - pos > max_bytes:
            pos = size - max_bytes
        with open(log_path, "rb") as f:
            f.seek(pos)
            data = f.read()
        lines = [ln.strip() for ln in data.decode("utf-8", errors="replace").splitlines() if ln.strip()]
        return lines[-1] if lines else ""
    except OSError:
        return ""


class EngineLogTailer:
    """非阻塞活跃引擎日志跟踪线程：按 runtime/engine.pid 切换文件，不持有旧进程管道或句柄。"""

    def __init__(self, eng_port, logs_dir=LOGS_DIR, runtime_dir=RUNTIME_DIR, cfg_log="", poll_s=0.2, print_fn=None):
        self.eng_port = int(eng_port or 8083)
        self.logs_dir = logs_dir
        self.runtime_dir = runtime_dir
        self.cfg_log = str(cfg_log or "")
        self.poll_s = max(0.05, float(poll_s))
        self._print_fn = print_fn or (lambda line: print(line, flush=True))
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._pass = False
        self._path = ""
        self._norm_path = ""
        self._pos = 0
        self._pending = b""
        self._last_pid_stat = None
        self._last_pid_rec = None
        self._t = None

    def _norm(self, path):
        return os.path.normcase(os.path.abspath(str(path))) if path else ""

    def _find_fallback_log(self):
        day = time.strftime("%Y%m%d")
        cfg_abs = _resolve_path(self.cfg_log) if self.cfg_log else ""
        candidates = [
            cfg_abs,
            os.path.join(self.logs_dir, f"{self.eng_port}_strata_{day}.log"),
            os.path.join(self.logs_dir, f"{self.eng_port}_basalt_{day}.log"),
            os.path.join(self.logs_dir, f"{self.eng_port}_engine_cpp.log"),
        ]
        for p in candidates:
            if p and os.path.isfile(p):
                return p
        prefix = f"{self.eng_port}_"
        if os.path.isdir(self.logs_dir):
            matched = []
            try:
                for name in os.listdir(self.logs_dir):
                    if name.startswith(prefix) and name.endswith(".log"):
                        fp = os.path.join(self.logs_dir, name)
                        if os.path.isfile(fp):
                            matched.append(fp)
            except OSError:
                return ""
            if matched:
                return max(matched, key=os.path.getmtime)
        return ""

    def _read_pid_record(self):
        pid_file = os.path.join(self.runtime_dir, "engine.pid")
        try:
            st = os.stat(pid_file)
        except OSError:
            return None
        sig = (st.st_mtime_ns, st.st_size)
        if sig == self._last_pid_stat:
            return self._last_pid_rec
        try:
            with open(pid_file, "r", encoding="utf-8") as f:
                rec = json.load(f)
            if not isinstance(rec, dict):
                return None
            rec_port = int(rec.get("port") or 0)
            if rec_port and rec_port != self.eng_port:
                return None
            self._last_pid_stat = sig
            self._last_pid_rec = rec
            return rec
        except Exception:
            return None

    def _attach_locked(self, path, offset=None, jump_to_eof=False):
        norm = self._norm(path)
        if not path or not norm:
            return
        try:
            size = os.path.getsize(path) if os.path.isfile(path) else 0
        except OSError:
            size = 0
        self._path = path
        self._norm_path = norm
        self._pending = b""
        if jump_to_eof:
            self._pos = size
        elif offset is not None:
            self._pos = max(0, min(int(offset), size))
        else:
            # 未知偏移时仅回看尾部最多 64KB，避免切换瞬间刷屏数 MB 历史日志
            self._pos = 0 if size <= 65536 else size - 65536

    def enable_passthrough(self, jump_to_eof=True):
        with self._lock:
            rec = self._read_pid_record()
            rec_log = str((rec or {}).get("log_path") or "").strip()
            target = rec_log if (rec_log and os.path.isfile(rec_log)) else self._find_fallback_log()
            if target:
                self._attach_locked(target, jump_to_eof=jump_to_eof)
            self._pass = True

    def _poll_once(self):
        emit_lines = []
        with self._lock:
            rec = self._read_pid_record()
            rec_log = str((rec or {}).get("log_path") or "").strip()
            rec_off = (rec or {}).get("log_offset")
            if rec_log:
                cand_norm = self._norm(rec_log)
                if cand_norm != self._norm_path:
                    self._attach_locked(rec_log, offset=rec_off, jump_to_eof=(not self._pass))
            elif not self._path:
                fb = self._find_fallback_log()
                if fb:
                    self._attach_locked(fb, jump_to_eof=True)

            if not self._path or not os.path.isfile(self._path):
                return
            try:
                size = os.path.getsize(self._path)
            except OSError:
                return
            if size < self._pos:
                self._pos = 0
                self._pending = b""
            if size == self._pos:
                return
            try:
                with open(self._path, "rb") as f:
                    f.seek(self._pos)
                    chunk = f.read(262144)
                    self._pos = f.tell()
            except OSError:
                return
            if not chunk or not self._pass:
                self._pending = b""
                return
            data = self._pending + chunk
            parts = data.split(b"\n")
            self._pending = parts.pop()
            for raw in parts:
                emit_lines.append(raw.rstrip(b"\r").decode("utf-8", errors="replace"))

        for line in emit_lines:
            if self._stop.is_set():
                break
            try:
                self._print_fn(line)
            except Exception:
                pass

    def _run(self):
        while not self._stop.is_set():
            try:
                self._poll_once()
            except Exception:
                pass
            self._stop.wait(self.poll_s)

    def start(self):
        if self._t is not None and self._t.is_alive():
            return self
        self._stop.clear()
        self._t = threading.Thread(target=self._run, daemon=True, name="engine-log-tailer")
        self._t.start()
        return self

    def stop(self, timeout=0.5):
        self._stop.set()
        if self._t is not None and self._t.is_alive():
            self._t.join(timeout=timeout)


class StrataTrayManager:
    """Windows 右下角托盘（pystray/PIL 缺失时优雅降级为纯控制台模式）。"""

    def __init__(self, node_cfg):
        self.node_cfg = node_cfg
        net = node_cfg.get("network") or {}
        mdl = node_cfg.get("model") or {}
        eng = node_cfg.get("engine") or {}
        self.gw_port = int(net.get("listen_port", 8081))
        self.eng_port = int(net.get("backend_port", 8083))
        self.eng_log_cfg = str(eng.get("log") or "")
        self.state = "stopped"  # running | gateway_only | stopped
        self.model_name = str(mdl.get("name") or mdl.get("local_model_id") or "未加载")
        self.status_text = "未运行"
        self.console_visible = True
        self._gw_online = False
        self.git_commit = "-"
        self.core_sha256 = "-"
        self.git_dirty = False
        self.sync_state = "unknown"  # synced | drift | dirty | offline | unknown
        self.sync_label = "同步检测中"
        self.update_state = "idle"   # idle | running | up_to_date | restarting | error
        self.update_progress = 0
        self.update_message = ""
        self._stop_event = threading.Event()
        self._restart_lock = threading.Lock()
        self._update_lock = threading.Lock()
        self._switch_lock = threading.Lock()
        self._restarting = False
        self._updating = False
        self._switching = False
        self.engine_state = "stopped"  # running | switching | error | stopped
        self.switch_state = "idle"     # idle | switching | error
        self.switch_target = ""
        self.switch_message = ""
        self.switch_error = ""
        self._last_switch_seq = None
        self.profiles = self._load_local_profiles_fallback()
        active_fb = next((p for p in self.profiles if isinstance(p, dict) and p.get("active")), None)
        if active_fb is not None:
            self.active_profile_id = str(active_fb.get("id") or "")
            self.active_profile_name = str(active_fb.get("name") or self.model_name)
        else:
            self.active_profile_id = str(node_cfg.get("_active_profile_id") or "")
            self.active_profile_name = str(node_cfg.get("_active_profile") or self.model_name)
        self._last_profiles_sig = None
        self._last_icon_sig = None
        self.icon = None
        self.available = False

    def _icon_badge_kind(self):
        if self._switching or self.engine_state == "switching":
            return "updating"
        if self._updating or self.update_state in ("running", "restarting"):
            return "updating"
        if self.switch_state == "error" or self.update_state == "error":
            return "error"
        if self.sync_state in ("drift", "dirty"):
            return "pending"
        return "none"

    def _create_icon_image(self, state, badge="none"):
        from PIL import Image, ImageDraw
        size = 64
        img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
        d = ImageDraw.Draw(img)
        if state == "running":
            color = (0, 235, 140, 255)      # 亮翠绿：网关+引擎全在线
        elif state == "gateway_only":
            color = (56, 189, 248, 255)     # 极光青：仅网关在线或引擎待机
        else:
            color = (255, 51, 102, 255)     # 警示红：服务未运行
        d.ellipse([(6, 6), (size - 7, size - 7)], fill=color)
        d.ellipse([(15, 15), (size - 16, size - 16)], fill=(15, 23, 42, 255))
        d.ellipse([(23, 23), (size - 24, size - 24)], fill=(255, 255, 255, 255))
        badge_colors = {
            "pending": (250, 204, 21, 255),   # 琥珀黄：待同步 / 本地有未提交改动
            "updating": (56, 189, 248, 255),  # 极光青：正在更新/重启网关
            "error": (249, 115, 22, 255),     # 警示橙：上次更新失败
        }
        b_col = badge_colors.get(badge)
        if b_col:
            d.ellipse([(36, 36), (62, 62)], fill=(15, 23, 42, 255))
            d.ellipse([(39, 39), (59, 59)], fill=b_col)
        return img

    def _find_latest_log(self, candidates, fallback_prefix=""):
        for p in candidates:
            if p and os.path.isfile(p):
                return p
        if fallback_prefix and os.path.isdir(LOGS_DIR):
            matched = []
            for name in os.listdir(LOGS_DIR):
                if name.startswith(fallback_prefix) and name.endswith(".log"):
                    fp = os.path.join(LOGS_DIR, name)
                    if os.path.isfile(fp):
                        matched.append(fp)
            if matched:
                return max(matched, key=os.path.getmtime)
        return LOGS_DIR

    def _find_latest_gateway_log(self):
        day = time.strftime("%Y%m%d")
        return self._find_latest_log([
            os.path.join(LOGS_DIR, f"{self.gw_port}_gateway_{day}.log"),
            os.path.join(LOGS_DIR, f"{self.gw_port}_main_{day}.log"),
            os.path.join(LOGS_DIR, f"{self.gw_port}_proxy_{day}.log"),
        ], fallback_prefix=f"{self.gw_port}_")

    def _find_latest_engine_log(self):
        day = time.strftime("%Y%m%d")
        rec_log = ""
        try:
            import stop_services
            rec = stop_services.read_engine_pid(RUNTIME_DIR)
            rec_log = str((rec or {}).get("log_path") or "").strip()
        except Exception:
            pass
        cfg_log = _resolve_path(self.eng_log_cfg) if self.eng_log_cfg else ""
        return self._find_latest_log([
            rec_log,
            cfg_log,
            os.path.join(LOGS_DIR, f"{self.eng_port}_strata_{day}.log"),
            os.path.join(LOGS_DIR, f"{self.eng_port}_basalt_{day}.log"),
            os.path.join(LOGS_DIR, f"{self.eng_port}_engine_cpp.log"),
        ], fallback_prefix=f"{self.eng_port}_")

    def _open_path(self, path):
        try:
            target = path if os.path.exists(path) else LOGS_DIR
            if sys.platform == "win32":
                os.startfile(target)
            else:
                webbrowser.open(f"file://{target}")
        except Exception:
            pass

    def _notify(self, msg, title="Strata 网关监控"):
        if self.icon:
            try:
                self.icon.notify(msg, title)
            except Exception:
                pass

    def _restart_gateway_worker(self):
        if not self._restart_lock.acquire(blocking=False):
            return
        if not _gateway_ops_lock.acquire(blocking=False):
            self._restart_lock.release()
            self._notify(f"当前正在执行网关维护或自动跟版，请稍候重试重启 :{self.gw_port}。")
            return
        self._restarting = True
        self.status_text = f"正在重启 {self.gw_port} 网关..."
        self._refresh_menu()
        try:
            import stop_services
            stop_services.kill_port(self.gw_port)
            deadline = time.monotonic() + 3.0
            while is_port_open(self.gw_port) and time.monotonic() < deadline:
                time.sleep(0.1)
            start_gateway(self.node_cfg)
            self._probe_status()
            self._refresh_menu()
            if is_port_open(self.gw_port):
                self._notify(f"网关 :{self.gw_port} 已重启完成（推理引擎 :{self.eng_port} 未受影响）。")
            else:
                self._notify(f"网关 :{self.gw_port} 重启后暂未监听，请查看网关日志。")
        except Exception as e:
            self._notify(f"重启网关 :{self.gw_port} 失败：{e}")
        finally:
            self._restarting = False
            _gateway_ops_lock.release()
            self._restart_lock.release()

    def restart_gateway_async(self):
        """在独立后台线程重启网关，绝不阻塞托盘 UI 且不触碰引擎端口。"""
        t = threading.Thread(target=self._restart_gateway_worker, daemon=True, name="tray-restart-gw")
        t.start()
        return t

    def _post_update_api(self, path, payload, timeout=5.0):
        data = json.dumps(payload or {}).encode("utf-8")
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.gw_port}{path}",
            data=data,
            headers={
                "Content-Type": "application/json",
                "X-Strata-Update-Confirm": "1",
            },
            method="POST",
        )
        try:
            with _LOCAL_OPENER.open(req, timeout=timeout) as r:
                return r.status, json.loads(r.read().decode("utf-8", errors="replace"))
        except urllib.error.HTTPError as e:
            raw = e.read().decode("utf-8", errors="replace") if e.fp else ""
            try:
                return e.code, json.loads(raw)
            except Exception:
                return e.code, {"error": {"message": raw or str(e)}}

    def _confirm_busy_update(self, active_n):
        if sys.platform == "win32" and hasattr(ctypes, "windll"):
            # MB_YESNO(0x04) | MB_ICONQUESTION(0x20) | MB_TOPMOST(0x40000); IDYES == 6
            msg = f"当前有 {active_n} 个活跃或排队请求正在处理，确认仍要检查/更新网关吗？"
            return ctypes.windll.user32.MessageBoxW(0, msg, "Strata 一键更新确认", 0x40024) == 6
        return False

    def _update_gateway_worker(self):
        if not self._update_lock.acquire(blocking=False):
            return
        if not _gateway_ops_lock.acquire(blocking=False):
            self._update_lock.release()
            self._notify("当前正在执行网关维护或自动跟版，请稍候再点更新。")
            return
        self._updating = True
        self.update_state = "running"
        self.update_progress = 5
        self.update_message = "正在提交更新检查..."
        self._refresh_menu()
        try:
            code, d = self._post_update_api("/api/update/start", {"force": False})
            if code != 200:
                msg = (d.get("error") or {}).get("message") or f"HTTP {code}"
                self.update_state = "error"
                self.update_progress = 0
                self.update_message = msg
                self._notify(f"无法启动更新：{msg}")
                return
            if d.get("needs_confirm"):
                n = int(d.get("active_requests") or 1)
                if not self._confirm_busy_update(n):
                    self.update_state = "idle"
                    self.update_progress = 0
                    self.update_message = ""
                    self._notify("已取消更新（当前有活跃请求）。")
                    return
                code, d = self._post_update_api("/api/update/start", {"force": True})
                if code != 200:
                    msg = (d.get("error") or {}).get("message") or f"HTTP {code}"
                    self.update_state = "error"
                    self.update_progress = 0
                    self.update_message = msg
                    self._notify(f"无法启动更新：{msg}")
                    return

            restarting = False
            boot_id = ""
            old_head = ""
            new_head = ""
            deadline = time.monotonic() + 90.0
            while not self._stop_event.is_set() and time.monotonic() < deadline:
                ok_u, u = probe_json(f"http://127.0.0.1:{self.gw_port}/api/update/status", timeout=1.0)
                if not ok_u:
                    if restarting:
                        self.update_progress = min(95, self.update_progress + 1)
                        self.update_message = "网关正在重启切换..."
                        self._refresh_menu()
                    self._stop_event.wait(0.5)
                    continue
                u_st = str(u.get("state") or "idle")
                u_msg = str(u.get("message") or "")
                u_err = str(u.get("error") or "")
                if restarting:
                    boot_changed = bool(u.get("boot_id") and boot_id and u.get("boot_id") != boot_id)
                    head_ready = bool(new_head and u.get("git_commit") == new_head and u_st == "idle")
                    if boot_changed or head_ready:
                        self.update_state = "idle"
                        self.update_progress = 100
                        self.update_message = ""
                        self._probe_status(check_update=False)
                        self._refresh_menu()
                        self._notify(f"网关更新成功：{old_head or '-'} → {new_head or u.get('git_commit') or '-'}")
                        return
                    self.update_progress = min(95, max(self.update_progress + 1, int(u.get("progress") or 88)))
                    self.update_message = u_msg or "正在重启网关..."
                    self._refresh_menu()
                elif u_st == "restarting":
                    restarting = True
                    boot_id = str(u.get("boot_id") or "")
                    old_head = str(u.get("old_head") or "")
                    new_head = str(u.get("new_head") or "")
                    deadline = time.monotonic() + 30.0
                    self.update_state = "restarting"
                    self.update_progress = max(88, int(u.get("progress") or 88))
                    self.update_message = u_msg or "校验通过，正在重启网关..."
                    self._refresh_menu()
                elif u_st == "up_to_date":
                    self.update_state = "up_to_date"
                    self.update_progress = 100
                    self.update_message = u_msg if "本地领先" in u_msg else ""
                    self._probe_status(check_update=False)
                    self._refresh_menu()
                    self._notify(u_msg or f"当前已是最新（{self.git_commit}）")
                    return
                elif u_st == "error":
                    self.update_state = "error"
                    self.update_progress = int(u.get("progress") or 0)
                    self.update_message = f"{u_msg}：{u_err}" if u_err else (u_msg or "更新失败")
                    self._probe_status(check_update=False)
                    self._refresh_menu()
                    self._notify(f"更新失败：{self.update_message[:140]}")
                    return
                else:
                    self.update_state = u_st
                    self.update_progress = int(u.get("progress") or self.update_progress)
                    self.update_message = u_msg
                    self._refresh_menu()
                self._stop_event.wait(0.5)

            if not self._stop_event.is_set():
                self.update_state = "error"
                self.update_message = "等待更新/重启超时，请查看网关日志"
                self._notify(self.update_message)
        except Exception as e:
            self.update_state = "error"
            self.update_message = str(e)
            self._notify(f"一键更新失败：{e}")
        finally:
            self._updating = False
            _gateway_ops_lock.release()
            self._probe_status(check_update=False)
            self._refresh_menu()
            self._update_lock.release()

    def update_gateway_async(self):
        """在独立后台线程触发网关一键更新，绝不阻塞托盘 UI。"""
        if not self._gw_online:
            self._notify(f"网关 :{self.gw_port} 未在线，无法发起一键更新。")
            return None
        t = threading.Thread(target=self._update_gateway_worker, daemon=True, name="tray-update-gw")
        t.start()
        return t

    def _load_local_profiles_fallback(self):
        """网关离线或旧版本时的本地配置回退读取（以真实引擎/运行态线索动态判定 active）。"""
        try:
            cfg, _prof, _doc = cm.load_node_config(BASE_DIR)
        except Exception:
            cfg = self.node_cfg or {}
        raw_profs = get_engine_profiles(cfg)
        out = []
        if raw_profs:
            try:
                active_id = resolve_runtime_active_profile_id(raw_profs, self.eng_port)
            except Exception:
                active_id = ""
            if not active_id:
                active_id = str(self.node_cfg.get("_active_profile_id") or "").strip()
            active_id = active_id.lower()
            for p in raw_profs:
                pid = str(p.get("id") or "")
                pname = str(p.get("name") or p.get("local_model_id") or pid)
                ctx_v = int(p.get("max_context") or (p.get("model") or {}).get("max_context") or (cfg.get("model") or {}).get("max_context") or 0)
                out.append({
                    "id": pid,
                    "name": pname,
                    "local_model_id": str(p.get("local_model_id") or pname),
                    "max_context": ctx_v,
                    "summary": _extract_profile_summary(p, cfg),
                    "active": bool(active_id and pid.lower() == active_id),
                })
            return out
        mdl = cfg.get("model") or {}
        if mdl:
            out.append({
                "id": str(mdl.get("id") or mdl.get("local_model_id") or "default"),
                "name": str(mdl.get("name") or mdl.get("local_model_id") or "default"),
                "local_model_id": str(mdl.get("local_model_id") or mdl.get("name") or "default"),
                "max_context": int(mdl.get("max_context") or 0),
                "summary": "",
                "active": True,
            })
        return out

    def _fetch_model_profiles(self, timeout=0.7):
        return probe_json(f"http://127.0.0.1:{self.gw_port}/api/models/profiles", timeout=timeout)

    def _post_switch_api(self, path, payload, timeout=8.0):
        data = json.dumps(payload or {}).encode("utf-8")
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.gw_port}{path}",
            data=data,
            headers={
                "Content-Type": "application/json",
                "X-Strata-Switch-Confirm": "1",
            },
            method="POST",
        )
        try:
            with _LOCAL_OPENER.open(req, timeout=timeout) as r:
                return r.status, json.loads(r.read().decode("utf-8", errors="replace"))
        except urllib.error.HTTPError as e:
            raw = e.read().decode("utf-8", errors="replace") if e.fp else ""
            try:
                return e.code, json.loads(raw)
            except Exception:
                return e.code, {"error": {"message": raw or str(e)}}

    def _confirm_model_switch(self, profile_name):
        if sys.platform == "win32" and hasattr(ctypes, "windll"):
            msg = (
                f"确认将本地模型切换为 {profile_name} 吗？\n"
                f"切换期间 :{self.eng_port} 引擎将重启约 20~30 秒，:{self.gw_port} 网关保持在线。"
            )
            # MB_YESNO(0x04) | MB_ICONQUESTION(0x20) | MB_TOPMOST(0x40000); IDYES == 6
            return ctypes.windll.user32.MessageBoxW(0, msg, "Strata 模型热切换确认", 0x40024) == 6
        return False

    def _switch_model_worker(self, profile_id, profile_name, skip_confirm=False):
        if not skip_confirm and not self._confirm_model_switch(profile_name):
            return
        if not self._gw_online:
            self._notify(f"网关 :{self.gw_port} 未在线，无法热切换模型。")
            return
        if not self._switch_lock.acquire(blocking=False):
            self._notify("正在切换模型，请勿重复操作。")
            return
        self._switching = True
        self.engine_state = "switching"
        self.switch_state = "switching"
        self.switch_target = profile_name
        self.switch_message = f"正在切换为 {profile_name}..."
        self.switch_error = ""
        self.status_text = f"正在切换模型 → {profile_name}..."
        self._refresh_menu()
        try:
            code, d = self._post_switch_api("/api/models/switch", {"profile": profile_id})
            if code != 200:
                msg = (d.get("error") or {}).get("message") or f"HTTP {code}"
                self.switch_state = "error"
                self.engine_state = "error"
                self.switch_error = msg
                self.switch_message = msg
                self._notify(f"无法切换模型：{msg}")
                return
            if d.get("already_active"):
                self.engine_state = "running"
                self.switch_state = "idle"
                self._notify(f"当前已是模型 {profile_name}。")
                return
            init_st = d.get("status") if isinstance(d.get("status"), dict) else {}
            if init_st.get("switch_seq") is not None:
                self._last_switch_seq = int(init_st["switch_seq"])

            deadline = time.monotonic() + 240.0
            while not self._stop_event.is_set() and time.monotonic() < deadline:
                ok_p, p = self._fetch_model_profiles(timeout=1.5)
                if not ok_p or not isinstance(p, dict):
                    self._stop_event.wait(1.0)
                    continue
                sw_st = str(p.get("switch_state") or "idle")
                eng_st = str(p.get("engine_state") or "")
                self.profiles = list(p.get("profiles") or self.profiles)
                if sw_st == "switching" or eng_st == "switching":
                    self.engine_state = "switching"
                    self.switch_state = "switching"
                    self.switch_message = str(p.get("message") or f"正在切换为 {profile_name}...")
                    self.status_text = f"切换中: {self.switch_message[:32]}"
                    self._refresh_menu()
                    self._stop_event.wait(1.0)
                    continue
                if p.get("switch_seq") is not None:
                    self._last_switch_seq = int(p["switch_seq"])
                if sw_st == "error":
                    err_msg = str(p.get("error") or p.get("message") or "切换失败")
                    self.switch_state = "error"
                    self.engine_state = "error"
                    self.switch_error = err_msg
                    self.switch_message = str(p.get("message") or "切换失败")
                    self._notify(f"模型切换失败：{err_msg[:140]}")
                    return
                act_name = str(p.get("active_profile_name") or p.get("active_model_name") or profile_name)
                self.active_profile_id = str(p.get("active_profile_id") or profile_id)
                self.active_profile_name = act_name
                self.node_cfg["_active_profile_id"] = self.active_profile_id
                self.node_cfg["_active_profile"] = act_name
                self.engine_state = "running"
                self.switch_state = "idle"
                self.switch_error = ""
                self.switch_message = ""
                self.status_text = f"运行中 [{act_name}]"
                self._notify(f"已切换为 {act_name}（:{self.gw_port} 网关全程在线）。")
                return

            if not self._stop_event.is_set():
                self.switch_state = "error"
                self.engine_state = "error"
                self.switch_error = "等待模型切换就绪超时"
                self.switch_message = self.switch_error
                self._notify(f"模型切换超时：{profile_name}，请查看网关或引擎日志。")
        except Exception as e:
            self.switch_state = "error"
            self.engine_state = "error"
            self.switch_error = str(e)
            self.switch_message = str(e)
            self._notify(f"模型切换异常：{e}")
        finally:
            self._switching = False
            self._probe_status(check_update=False)
            self._refresh_menu()
            self._switch_lock.release()

    def switch_model_async(self, profile_id, profile_name, skip_confirm=False):
        """后台线程弹出二次确认并触发不停网关热切，绝不阻塞托盘 UI 线程。"""
        t = threading.Thread(
            target=self._switch_model_worker,
            args=(profile_id, profile_name, skip_confirm),
            daemon=True,
            name="tray-switch-model",
        )
        t.start()
        return t

    def _version_badge_emoji(self):
        if self._switching or self.engine_state == "switching":
            return "⏳"
        if self._updating or self.update_state in ("running", "restarting"):
            return "⏳"
        if self.switch_state == "error" or self.update_state == "error":
            return "🟠"
        if self.sync_state in ("drift", "dirty"):
            return "⚠️"
        if self.sync_state == "synced":
            return "✅"
        return "🏷️"

    def _build_tooltip(self):
        ver = f"{self.git_commit}{'*' if self.git_dirty else ''}"
        if self._switching or self.engine_state == "switching":
            head = f"Strata ({self.gw_port}) {ver} · 切换中→{self.switch_target or '...'}"
        elif self._updating or self.update_state in ("running", "restarting"):
            head = f"Strata ({self.gw_port}) {ver} · 更新中 {self.update_progress}%"
        else:
            sync_short = self.sync_label or "检测中"
            head = f"Strata ({self.gw_port}) {ver} · {sync_short}"
        return f"{head} | {self.status_text} | {self.model_name}"[:120]

    def _is_profile_active(self, pid):
        low = str(pid or "").strip().lower()
        if not low:
            return False
        if self.active_profile_id:
            return low == str(self.active_profile_id).strip().lower()
        for p in self.profiles or []:
            if isinstance(p, dict) and str(p.get("id") or "").strip().lower() == low:
                return bool(p.get("active"))
        return False

    def _verify_running_profile_id(self):
        """点击时实时探针校验真实引擎正在运行的模型档案，避免陈旧 active 短路。"""
        prof_list = self.profiles or self._load_local_profiles_fallback()
        try:
            ident = probe_backend_identity(self.eng_port, timeout=0.5)
            return match_profile_id_from_identity(prof_list, ident)
        except Exception:
            return ""

    def _build_menu(self):
        from pystray import Menu, MenuItem

        def open_dashboard(_i, _it):
            webbrowser.open(f"http://127.0.0.1:{self.gw_port}/dashboard")

        def open_webui(_i, _it):
            webbrowser.open(f"http://127.0.0.1:{self.eng_port}/")

        def open_gw_log(_i, _it):
            self._open_path(self._find_latest_gateway_log())

        def open_eng_log(_i, _it):
            self._open_path(self._find_latest_engine_log())

        def update_gw(_i, _it):
            self.update_gateway_async()

        def restart_gw(_i, _it):
            self.restart_gateway_async()

        def toggle_console(_i, _it):
            if sys.platform == "win32" and hasattr(ctypes, "windll"):
                hwnd = ctypes.windll.kernel32.GetConsoleWindow()
                if hwnd:
                    is_vis = ctypes.windll.user32.IsWindowVisible(hwnd)
                    ctypes.windll.user32.ShowWindow(hwnd, 0 if is_vis else 5)
                    self.console_visible = not bool(is_vis)
                    self._refresh_menu()

        def stop_and_exit(_i, _it):
            _gateway_manual_stop.set()
            _gateway_shutting_down.set()
            self._stop_event.set()
            if g_engine_tailer is not None:
                g_engine_tailer.stop(timeout=0.5)
            if self.icon:
                try:
                    self.icon.stop()
                except Exception:
                    pass
                time.sleep(0.25)
            try:
                import stop_services
                stop_services.stop_all(signal_launcher=False)
                stop_services.clear_launcher_pid(expected_pid=os.getpid(), runtime_dir=RUNTIME_DIR)
            except Exception as e:
                print(f"[STOP] 停止服务时发生异常: {e}", flush=True)
            os._exit(0)

        badge = "🟢" if self.state == "running" else ("🟡" if self.state == "gateway_only" else "🔴")
        ver_icon = self._version_badge_emoji()
        ver_txt = f"{self.git_commit}{'*' if self.git_dirty else ''}"
        sha_txt = f" ({self.core_sha256})" if self.core_sha256 and self.core_sha256 != "-" else ""
        sync_tail = f" · {self.sync_label}" if self.sync_label else ""
        toggle_label = "🪟 隐藏控制台窗口" if self.console_visible else "🪟 显示控制台窗口"
        profile_tag = str(self.active_profile_name or self.node_cfg.get("_active_profile") or self.model_name)
        items = [
            MenuItem(f"{badge} 状态: {self.status_text}", None, enabled=False),
            MenuItem(f"{ver_icon} 版本: {ver_txt}{sha_txt}{sync_tail}", None, enabled=False),
        ]
        if self._switching or self.engine_state == "switching":
            items.append(MenuItem(f"⏳ 切换中: {self.switch_target or '-'}", None, enabled=False))
        elif self.switch_state == "error" and self.switch_message:
            items.append(MenuItem(f"⚠️ 上次切换: {self.switch_message[:38]}", None, enabled=False))
        if self._updating or self.update_state in ("running", "restarting"):
            items.append(MenuItem(f"⏳ 进度: {self.update_progress}% {self.update_message[:30]}", None, enabled=False))
        elif self.update_state == "error" and self.update_message:
            items.append(MenuItem(f"⚠️ 上次更新: {self.update_message[:38]}", None, enabled=False))
        elif self.update_message and "本地领先" in self.update_message:
            items.append(MenuItem(f"⬆️ 提示: {self.update_message[:38]}", None, enabled=False))
        items.append(MenuItem(f"📌 模型: {profile_tag}", None, enabled=False))
        sidecars = get_enabled_sidecars(self.node_cfg)
        for sc in sidecars:
            sc_ok = _sidecar_alive(sc)
            sc_icon = "🟢" if sc_ok else "🔴"
            items.append(MenuItem(f"🧩 侧挂 {sc['name']} (:{sc['port']}): {sc_icon} {'在线' if sc_ok else '离线'}", None, enabled=False))

        if self._updating or self.update_state in ("running", "restarting"):
            upd_label = f"⏳ 正在更新网关 ({self.update_progress}%)..."
            upd_enabled = False
        elif self.sync_state == "drift":
            upd_label = "🔄 一键更新网关 (待同步)"
            upd_enabled = self._gw_online
        elif self.sync_state == "dirty":
            upd_label = "🔄 一键更新网关 (本地有改动)"
            upd_enabled = self._gw_online
        else:
            upd_label = "🔄 一键更新网关 (检查更新)"
            upd_enabled = self._gw_online

        if self._switching or self.engine_state == "switching":
            switch_item = MenuItem(f"⏳ 切换模型中 ({self.switch_target or '...'})...", None, enabled=False)
        else:
            prof_list = self.profiles or self._load_local_profiles_fallback()
            sub_items = []
            for p in prof_list:
                if not isinstance(p, dict):
                    continue
                pid = str(p.get("id") or "")
                pname = str(p.get("name") or p.get("local_model_id") or pid)
                if not pid:
                    continue
                is_act = self._is_profile_active(pid)
                ctx_v = int(p.get("max_context") or 0)
                ctx_tag = f" ({ctx_v // 1024}K)" if ctx_v > 0 else ""
                item_label = f"{pname}{ctx_tag}"

                def _make_pick(_pid, _pname, _is_act):
                    def _on_pick(_i, _it):
                        if self._is_profile_active(_pid):
                            truth_id = self._verify_running_profile_id()
                            if truth_id and truth_id.lower() == _pid.lower():
                                return
                        self.switch_model_async(_pid, _pname)
                    return _on_pick

                def _make_checked(_pid):
                    return lambda _it: self._is_profile_active(_pid)

                sub_items.append(MenuItem(
                    item_label,
                    _make_pick(pid, pname, is_act),
                    checked=_make_checked(pid),
                    enabled=self._gw_online,
                ))
            if not sub_items:
                sub_items.append(MenuItem("（未配置多模型档案）", None, enabled=False))
            switch_item = MenuItem("🔁 切换模型", Menu(*sub_items))

        items.extend([
            Menu.SEPARATOR,
            MenuItem(f"🌐 打开网关监控大屏 ({self.gw_port})", open_dashboard, default=True),
            MenuItem(f"💬 打开推理引擎对话界面 ({self.eng_port})", open_webui),
            switch_item,
            Menu.SEPARATOR,
            MenuItem(upd_label, update_gw, enabled=upd_enabled),
            MenuItem(f"📊 查看网关日志 ({self.gw_port})", open_gw_log),
            MenuItem(f"📜 查看引擎日志 ({self.eng_port})", open_eng_log),
            MenuItem(f"🔁 重启 {self.gw_port} 网关", restart_gw),
            MenuItem(toggle_label, toggle_console),
            Menu.SEPARATOR,
            MenuItem("⏹️ 安全停止全部服务并退出", stop_and_exit),
        ])
        return Menu(*items)

    def _refresh_menu(self):
        if not self.icon:
            return
        try:
            sig = (self.state, self._icon_badge_kind())
            if sig != self._last_icon_sig:
                self.icon.icon = self._create_icon_image(*sig)
                self._last_icon_sig = sig
            self.icon.title = self._build_tooltip()
            self.icon.menu = self._build_menu()
            self.icon.update_menu()
        except Exception:
            pass

    def _probe_status(self, check_update=True):
        ok_mesh, mesh_d = probe_json(f"http://127.0.0.1:{self.gw_port}/api/cluster/mesh", timeout=0.7)
        if ok_mesh and isinstance(mesh_d, dict) and isinstance(mesh_d.get("local"), dict):
            ok_gw = True
            d_gw = mesh_d["local"]
        else:
            mesh_d = None
            ok_gw, d_gw = probe_json(f"http://127.0.0.1:{self.gw_port}/api/cluster/status", timeout=0.6)
            if not ok_gw:
                ok_gw, d_gw = probe_json(f"http://127.0.0.1:{self.gw_port}/health", timeout=0.6)
        eng_ident = probe_backend_identity(self.eng_port, timeout=0.6)
        ok_eng = bool(eng_ident.get("online"))
        d_eng = eng_ident.get("health") if isinstance(eng_ident.get("health"), dict) else {}
        eng_health_model = str(d_eng.get("model") or d_eng.get("name") or "").strip()
        eng_token_model = next(iter(sorted(str(t) for t in (eng_ident.get("tokens") or []) if t)), "")

        if ok_gw and (ok_eng or d_gw.get("backend_online") or d_gw.get("backend_up")):
            new_state = "running"
            if ok_eng:
                new_model = eng_health_model or eng_token_model or d_gw.get("local_model_id") or d_gw.get("model") or self.model_name
            else:
                new_model = d_gw.get("local_model_id") or d_gw.get("model") or self.model_name
            ok_st, st_d = probe_json(f"http://127.0.0.1:{self.gw_port}/v1/stats", timeout=0.5)
            sm = (st_d.get("strata_metrics") or {}) if ok_st else {}
            spd = (st_d.get("speed_today") or {}) if ok_st else {}
            eng_st = str(sm.get("state") or "idle").upper()
            d_tps = sm.get("decode_tok_s") or spd.get("decode_last") or 0
            tps_txt = f" · {d_tps} tok/s" if d_tps else ""
            new_status = f"运行中 [{eng_st}{tps_txt}]"
        elif ok_gw:
            new_state = "gateway_only"
            new_status = f"仅网关在线 ({self.eng_port} 引擎待命/未启动)"
            new_model = d_gw.get("local_model_id") or d_gw.get("model") or "待命"
        elif ok_eng:
            new_state = "gateway_only"
            new_status = f"仅引擎在线 ({self.gw_port} 网关未启动)"
            new_model = eng_health_model or eng_token_model or self.model_name
        else:
            new_state = "stopped"
            new_status = "未运行 (服务已停止)"
            new_model = "离线"

        if ok_gw:
            new_commit = str(d_gw.get("git_commit") or "")
            new_sha = str(d_gw.get("core_sha256") or "")
            new_dirty = bool(d_gw.get("git_dirty"))
            if not new_commit:
                new_commit, local_dirty = cm.get_git_info(BASE_DIR)
                new_dirty = new_dirty or bool(local_dirty)
            if not new_sha:
                new_sha = cm.compute_core_sha256(BASE_DIR)
        else:
            new_commit, new_dirty = cm.get_git_info(BASE_DIR)
            new_sha = cm.compute_core_sha256(BASE_DIR)
        new_commit = new_commit or "-"
        new_sha = new_sha or "-"

        if new_dirty:
            new_sync_state, new_sync_label = "dirty", "本地有未提交改动"
        elif mesh_d is not None:
            peers = mesh_d.get("peers") or []
            online_peers = [p for p in peers if isinstance(p, dict) and p.get("online")]
            if mesh_d.get("has_drift"):
                drift_commits = [
                    str(p.get("git_commit")) for p in peers
                    if isinstance(p, dict) and p.get("code_sync") == "drift" and p.get("git_commit")
                ]
                new_sync_state = "drift"
                new_sync_label = f"待同步(对端{'/'.join(drift_commits)})" if drift_commits else "待同步"
            elif peers:
                new_sync_state, new_sync_label = ("synced", "已同步") if online_peers else ("offline", "对端离线")
            else:
                new_sync_state, new_sync_label = "synced", "单机模式"
        else:
            new_sync_state, new_sync_label = ("offline", "网关离线") if not ok_gw else ("unknown", "同步检测中")

        new_upd_state, new_upd_prog, new_upd_msg = self.update_state, self.update_progress, self.update_message
        if check_update and ok_gw and not self._updating:
            ok_u, u = probe_json(f"http://127.0.0.1:{self.gw_port}/api/update/status", timeout=0.5)
            if ok_u and isinstance(u, dict):
                u_st = str(u.get("state") or "idle")
                u_msg = str(u.get("message") or "")
                u_err = str(u.get("error") or "")
                if u_st in ("running", "restarting"):
                    new_upd_state = u_st
                    new_upd_prog = int(u.get("progress") or 0)
                    new_upd_msg = u_msg
                elif u_st == "error":
                    new_upd_state = "error"
                    new_upd_prog = int(u.get("progress") or 0)
                    new_upd_msg = f"{u_msg}：{u_err}" if u_err else (u_msg or "更新失败")
                elif u_st == "up_to_date" and "本地领先" in u_msg:
                    new_upd_state = "up_to_date"
                    new_upd_prog = 100
                    new_upd_msg = u_msg
                else:
                    new_upd_state, new_upd_prog, new_upd_msg = "idle", 0, ""

        new_eng_state = "running" if new_state == "running" else ("stopped" if new_state == "stopped" else self.engine_state)
        new_sw_state, new_sw_target, new_sw_msg, new_sw_err = self.switch_state, self.switch_target, self.switch_message, self.switch_error
        new_profiles = self.profiles
        new_act_pid, new_act_pname = self.active_profile_id, self.active_profile_name
        notify_ext = None
        if ok_gw and not self._switching:
            ok_mp, mp = self._fetch_model_profiles(timeout=0.6)
            if ok_mp and isinstance(mp, dict):
                if isinstance(mp.get("profiles"), list):
                    new_profiles = mp["profiles"]
                new_act_pid = str(mp.get("active_profile_id") or new_act_pid)
                new_act_pname = str(mp.get("active_profile_name") or mp.get("active_model_name") or new_act_pname)
                mp_eng_st = str(mp.get("engine_state") or "")
                mp_sw_st = str(mp.get("switch_state") or "idle")
                mp_seq = mp.get("switch_seq")
                prev_seq = self._last_switch_seq
                if mp_sw_st == "switching" or mp_eng_st == "switching":
                    new_eng_state = "switching"
                    new_sw_state = "switching"
                    new_sw_target = str(mp.get("target_profile_name") or mp.get("target_profile_id") or "")
                    new_sw_msg = str(mp.get("message") or "")
                    new_sw_err = ""
                    new_state = "gateway_only"
                    new_status = f"正在切换模型 → {new_sw_target or '...'}"
                elif mp_sw_st == "error":
                    new_eng_state = "error"
                    new_sw_state = "error"
                    new_sw_target = str(mp.get("target_profile_name") or mp.get("target_profile_id") or "")
                    new_sw_msg = str(mp.get("message") or "切换失败")
                    new_sw_err = str(mp.get("error") or "")
                    if prev_seq is not None and mp_seq is not None and int(mp_seq) != int(prev_seq):
                        notify_ext = f"模型切换失败：{(new_sw_err or new_sw_msg)[:140]}"
                else:
                    new_eng_state = "running" if mp_eng_st == "running" else new_eng_state
                    new_sw_state = "idle"
                    new_sw_target = ""
                    new_sw_msg = ""
                    new_sw_err = ""
                    if prev_seq is not None and mp_seq is not None and int(mp_seq) != int(prev_seq):
                        notify_ext = f"模型已切换为 {new_act_pname or new_model}。"
                if mp_seq is not None:
                    self._last_switch_seq = int(mp_seq)
        elif not ok_gw:
            new_profiles = self._load_local_profiles_fallback()
            new_eng_state = "stopped" if new_state == "stopped" else new_eng_state

        engine_truth_id = ""
        if ok_eng and new_profiles and new_sw_state != "switching" and not self._switching:
            try:
                engine_truth_id = match_profile_id_from_identity(new_profiles, eng_ident)
            except Exception:
                engine_truth_id = ""
            if engine_truth_id:
                low_t = str(engine_truth_id).lower()
                truth_profile = next(
                    (p for p in new_profiles if isinstance(p, dict) and str(p.get("id") or "").lower() == low_t),
                    None,
                )
                if str(new_act_pid or "").lower() != low_t:
                    new_act_pid = str((truth_profile or {}).get("id") or engine_truth_id)
                if truth_profile is not None:
                    new_act_pname = str(truth_profile.get("name") or truth_profile.get("local_model_id") or new_act_pname)
                new_profiles = [
                    dict(p, active=(str(p.get("id") or "").lower() == low_t))
                    if isinstance(p, dict) else p
                    for p in new_profiles
                ]
                if str(self.node_cfg.get("_active_profile_id") or "").lower() != str(new_act_pid or "").lower():
                    self.node_cfg["_active_profile_id"] = str(new_act_pid or "")
                    self.node_cfg["_active_profile"] = str(new_act_pname or "")
                elif new_act_pname and self.node_cfg.get("_active_profile") != new_act_pname:
                    self.node_cfg["_active_profile"] = str(new_act_pname)

        new_prof_sig = tuple(
            (str(p.get("id") or ""), str(p.get("name") or ""), int(p.get("max_context") or 0), bool(p.get("active")))
            for p in (new_profiles or []) if isinstance(p, dict)
        )

        changed = (
            new_state != self.state
            or new_status != self.status_text
            or new_model != self.model_name
            or ok_gw != self._gw_online
            or new_commit != self.git_commit
            or new_sha != self.core_sha256
            or new_dirty != self.git_dirty
            or new_sync_state != self.sync_state
            or new_sync_label != self.sync_label
            or new_upd_state != self.update_state
            or new_upd_prog != self.update_progress
            or new_upd_msg != self.update_message
            or new_eng_state != self.engine_state
            or new_sw_state != self.switch_state
            or new_sw_target != self.switch_target
            or new_sw_msg != self.switch_message
            or new_act_pid != self.active_profile_id
            or new_act_pname != self.active_profile_name
            or new_prof_sig != self._last_profiles_sig
        )
        self.state, self.status_text, self.model_name = new_state, new_status, new_model
        self._gw_online = ok_gw
        self.git_commit, self.core_sha256, self.git_dirty = new_commit, new_sha, new_dirty
        self.sync_state, self.sync_label = new_sync_state, new_sync_label
        self.update_state, self.update_progress, self.update_message = new_upd_state, new_upd_prog, new_upd_msg
        self.engine_state, self.switch_state, self.switch_target = new_eng_state, new_sw_state, new_sw_target
        self.switch_message, self.switch_error = new_sw_msg, new_sw_err
        self.profiles, self._last_profiles_sig = new_profiles, new_prof_sig
        self.active_profile_id, self.active_profile_name = new_act_pid, new_act_pname
        if notify_ext:
            self._notify(notify_ext)
        return changed

    def _monitor_loop(self):
        while not self._stop_event.is_set():
            if not self._restarting and not self._updating and not self._switching and self._probe_status():
                self._refresh_menu()
            self._stop_event.wait(2.5)

    def stop(self):
        self._stop_event.set()
        if self.icon:
            try:
                self.icon.stop()
            except Exception:
                pass

    def start(self):
        if self.icon is not None:
            return "托盘已激活（复用现有图标，禁止重复创建）"
        if sys.platform != "win32":
            return "非 Windows 平台（纯控制台模式）"
        try:
            import pystray
            from PIL import Image, ImageDraw  # noqa: F401
        except Exception:
            return "未安装 pystray/PIL（优雅降级为纯控制台模式）"

        self._probe_status()
        sig = (self.state, self._icon_badge_kind())
        self._last_icon_sig = sig
        self.icon = pystray.Icon(
            "StrataUnifiedTray",
            self._create_icon_image(*sig),
            self._build_tooltip(),
            menu=self._build_menu(),
        )
        self.available = True

        def _setup(icon):
            icon.visible = True
            try:
                icon.notify(
                    f"网关 :{self.gw_port} 状态托盘已启动（{self.git_commit} · {self.sync_label}），右键可直接查看版本并一键更新。",
                    "Strata 网关监控",
                )
            except Exception:
                pass

        self.icon.run_detached(setup=_setup)
        threading.Thread(target=self._monitor_loop, daemon=True, name="tray-monitor").start()
        return "已激活（绿=运行中 · 青=待机 · 红=离线 · 黄角标=待同步/有改动）"


def print_banner(node_cfg, hw, tray_msg, theme_mode=None, force_preview=False):
    mode = theme_mode or _resolve_ui_settings(node_cfg, force_preview=force_preview)[0]
    render_dashboard_banner(node_cfg, hw, theme_mode=mode, force_preview=force_preview)
    if tray_msg:
        log_stage("托盘", tray_msg, "info", mode)


def resolve_windowless_python(executable=None):
    """基于 sys.executable 同级目录动态定位 pythonw.exe，缺失时回退原 executable。"""
    exe = executable or sys.executable
    if os.name == "nt" and exe:
        py_dir = os.path.dirname(os.path.abspath(exe))
        cand = os.path.join(py_dir, "pythonw.exe")
        if os.path.isfile(cand):
            return cand
    return exe


def _log_launcher_event(port, msg, logs_dir=None):
    """写入当日 {port}_gateway_YYYYMMDD.log（UTF-8 即时 flush）。"""
    target_dir = logs_dir or LOGS_DIR
    try:
        os.makedirs(target_dir, exist_ok=True)
        day = time.strftime("%Y%m%d")
        ts = time.strftime("%Y-%m-%d %H:%M:%S")
        path = os.path.join(target_dir, f"{int(port)}_gateway_{day}.log")
        with open(path, "a", encoding="utf-8", errors="replace") as fp:
            fp.write(f"[{ts}] {msg}\n")
            fp.flush()
    except Exception:
        pass


def spawn_gateway_windowless(node_cfg, base_dir=BASE_DIR, python_exe=None, popen_fn=None):
    """跨机通用无窗拉起 :8081 网关（绝不触碰 :8083 推理引擎）。"""
    net = (node_cfg or {}).get("network") or {}
    port = int(net.get("listen_port", 8081))
    target = int(net.get("backend_port", 8083))
    host = str(net.get("listen_host", "0.0.0.0"))
    py_exe = python_exe or resolve_windowless_python(sys.executable)
    gw_py = os.path.join(base_dir, "gateway.py")
    gw_env = dict(os.environ)
    active_pid = str((node_cfg or {}).get("_active_profile_id") or "").strip()
    if active_pid:
        gw_env["STRATA_ACTIVE_PROFILE"] = active_pid
    kw = {
        "cwd": base_dir,
        "env": gw_env,
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
    }
    if os.name == "nt":
        # 不混用 DETACHED_PROCESS 与 CREATE_NO_WINDOW
        kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    else:
        kw["start_new_session"] = True
    launcher_fn = popen_fn or subprocess.Popen
    return launcher_fn(
        [py_exe, gw_py, "--host", host, "--listen", str(port), "--target", str(target)],
        **kw,
    )


def _probe_gateway_health_200(port, timeout=WATCHDOG_PROBE_TIMEOUT_S):
    try:
        with _LOCAL_OPENER.open(f"http://127.0.0.1:{int(port)}/health", timeout=timeout) as r:
            return r.status == 200
    except Exception:
        return False


def _run_git_cmd(args, base_dir=BASE_DIR, timeout_s=AUTOSYNC_CMD_TIMEOUT_S):
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    kw = {
        "cwd": base_dir,
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": timeout_s,
        "env": env,
    }
    if os.name == "nt":
        kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    return subprocess.run(["git", *args], **kw)


def _is_non_ff_error(text):
    low = str(text or "").lower()
    return any(tok in low for tok in (
        "not possible to fast-forward",
        "divergent branches",
        "non-fast-forward",
        "would be overwritten",
        "aborting",
        "cannot fast-forward",
    ))


def _read_autosync_gate(base_dir=BASE_DIR):
    """读取本机 config/node.local.json 的 (auto_sync, node_role)，缺省安全关闭。"""
    local_path = os.path.join(base_dir, "config", "node.local.json")
    try:
        if not os.path.isfile(local_path):
            return False, "follower"
        with open(local_path, "r", encoding="utf-8-sig") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return False, "follower"
        auto_sync = data.get("auto_sync") is True
        role = str(data.get("node_role") or "follower").strip().lower()
        return auto_sync, role
    except Exception:
        return False, "follower"


def _select_autosync_peer(mesh_data, local_disk_ver, failed_commits):
    """从 /api/cluster/mesh 快照筛选严格更新且洁净的在线 maintainer 节点。"""
    local_tup = cm.parse_version_tuple(local_disk_ver)
    if local_tup is None or not isinstance(mesh_data, dict):
        return None
    best = None
    best_tup = local_tup
    for peer in mesh_data.get("peers") or []:
        if not isinstance(peer, dict):
            continue
        if not peer.get("online"):
            continue
        if str(peer.get("node_role") or "").strip().lower() != "maintainer":
            continue
        if peer.get("git_dirty") is not False:
            continue
        commit = str(peer.get("git_commit") or "").strip()
        if not commit or commit in ("-", "unknown") or commit in failed_commits:
            continue
        p_ver = str(peer.get("version") or "").strip()
        p_tup = cm.parse_version_tuple(p_ver)
        if p_tup is None or p_tup <= best_tup:
            continue
        best_tup = p_tup
        best = {
            "node_id": str(peer.get("node_id") or ""),
            "version": p_ver,
            "git_commit": commit,
        }
    return best


def _mesh_local_is_idle(mesh_data):
    loc = mesh_data.get("local") if isinstance(mesh_data, dict) else None
    if not isinstance(loc, dict):
        return False
    return (loc.get("is_idle") is True) and (int(loc.get("queue_length") or 0) == 0)


def _verify_synced_repo(base_dir, old_head, new_head, run_cmd_fn=None):
    """对拉取后的代码执行临时目录 py_compile 与 check_config.py 校验。"""
    targets = list(_AUTOSYNC_CORE_PY)
    env = os.environ.copy()
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    kw_base = {
        "cwd": base_dir,
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": AUTOSYNC_CMD_TIMEOUT_S,
        "env": env,
    }
    if os.name == "nt":
        kw_base["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)

    def _exec(cmd, extra_env=None, timeout_s=AUTOSYNC_CMD_TIMEOUT_S):
        if run_cmd_fn is not None:
            return run_cmd_fn(cmd, extra_env=extra_env, timeout_s=timeout_s)
        kw = dict(kw_base)
        kw["timeout"] = timeout_s
        if extra_env:
            e = dict(env)
            e.update(extra_env)
            kw["env"] = e
        return subprocess.run(cmd, **kw)

    dr = _exec(["git", "diff", "--name-only", old_head, new_head], timeout_s=10.0)
    changed_files = []
    if dr.returncode == 0:
        for line in (dr.stdout or "").splitlines():
            rel = line.strip().replace("\\", "/")
            if rel:
                changed_files.append(rel)
                if rel.endswith(".py") and rel not in targets:
                    targets.append(rel)

    base_abs = os.path.abspath(base_dir)
    py_files = []
    for rel in targets:
        fp = os.path.abspath(os.path.join(base_dir, rel))
        if (fp == base_abs or fp.startswith(base_abs + os.sep)) and os.path.isfile(fp):
            py_files.append(fp)

    with tempfile.TemporaryDirectory(prefix="strata_sync_pyc_") as pyc_dir:
        if py_files:
            cr_py = _exec(
                [sys.executable, "-B", "-m", "py_compile", *py_files],
                extra_env={"PYTHONPYCACHEPREFIX": pyc_dir},
                timeout_s=AUTOSYNC_CMD_TIMEOUT_S,
            )
            if cr_py.returncode != 0:
                detail = (cr_py.stderr or cr_py.stdout or "").strip()[:240]
                return False, changed_files, f"py_compile failed: {detail or cr_py.returncode}"

    chk_py = os.path.join(base_dir, "tools", "check_config.py")
    if os.path.isfile(chk_py):
        cr = _exec([sys.executable, "-B", chk_py], timeout_s=20.0)
        if cr.returncode != 0:
            detail = (cr.stderr or cr.stdout or "").strip()[:240]
            return False, changed_files, f"check_config exit={cr.returncode}: {detail}"
        try:
            summary = json.loads((cr.stdout or "").strip())
            errs = summary.get("errors") or []
            if errs:
                return False, changed_files, f"check_config errors={errs}"
        except Exception as exc:
            return False, changed_files, f"check_config invalid json: {exc}"
    return True, changed_files, ""


def _gateway_watchdog_tick(
    state,
    node_cfg,
    ops_lock=None,
    is_manual_stop=None,
    is_shutting_down=None,
    is_switching=None,
    probe_health_fn=None,
    port_open_fn=None,
    start_fn=None,
    log_fn=None,
    now_fn=None,
    fail_threshold=WATCHDOG_FAIL_THRESHOLD,
    window_s=WATCHDOG_WINDOW_S,
    max_restarts=WATCHDOG_MAX_RESTARTS,
    healthy_reset_s=WATCHDOG_HEALTHY_RESET_S,
):
    """执行单次 :8081 看门狗巡检（便于离线单测驱动，绝不触碰 :8083）。"""
    lock = ops_lock if ops_lock is not None else _gateway_ops_lock
    now = now_fn() if now_fn is not None else time.monotonic()
    gw_port = int(((node_cfg or {}).get("network") or {}).get("listen_port", 8081))
    _log = log_fn or (lambda m: _log_launcher_event(gw_port, m))
    _probe = probe_health_fn or (lambda p: _probe_gateway_health_200(p, timeout=WATCHDOG_PROBE_TIMEOUT_S))
    _port_open = port_open_fn or is_port_open
    _start = start_fn or spawn_gateway_windowless
    _manual = is_manual_stop or _gateway_manual_stop.is_set
    _shutting = is_shutting_down or _gateway_shutting_down.is_set
    _switching = is_switching or (lambda: False)

    if _manual() or _shutting() or _switching():
        state["consecutive_failures"] = 0
        state["healthy_since"] = None
        return "skipped_state"
    if lock.locked():
        state["consecutive_failures"] = 0
        return "skipped_locked"

    if _probe(gw_port):
        state["consecutive_failures"] = 0
        if state["healthy_since"] is None:
            state["healthy_since"] = now
        elif (now - state["healthy_since"]) >= healthy_reset_s:
            if state["restart_timestamps"] or state["circuit_open"]:
                state["restart_timestamps"].clear()
                state["circuit_open"] = False
                _log(f"[WATCHDOG] :{gw_port} healthy continuously for {int(healthy_reset_s)}s; counter reset")
        return "healthy"

    state["healthy_since"] = None
    state["consecutive_failures"] += 1
    if state["consecutive_failures"] < fail_threshold:
        return "fail_pending"

    if _manual() or _shutting() or _switching() or lock.locked():
        state["consecutive_failures"] = 0
        return "skipped_state_or_lock"
    if _port_open(gw_port):
        _log(f"[WATCHDOG] /health failed x{state['consecutive_failures']} but :{gw_port} is still listening; skip restart")
        return "port_occupied"

    cutoff = now - window_s
    state["restart_timestamps"] = [t for t in state["restart_timestamps"] if t > cutoff]
    if state["circuit_open"] or len(state["restart_timestamps"]) >= max_restarts:
        if not state["circuit_open"]:
            state["circuit_open"] = True
            _log(f"[WATCHDOG] circuit-breaker tripped ({len(state['restart_timestamps'])} restarts in {int(window_s)}s)")
        return "circuit_open"

    if not lock.acquire(blocking=False):
        state["consecutive_failures"] = 0
        return "skipped_locked"
    try:
        if _manual() or _shutting() or _switching() or _port_open(gw_port):
            state["consecutive_failures"] = 0
            return "aborted_in_lock"
        _start(node_cfg)
        state["restart_timestamps"].append(now)
        state["consecutive_failures"] = 0
        _log(f"[WATCHDOG] auto-restarted :{gw_port} ({len(state['restart_timestamps'])}/{max_restarts} in {int(window_s)}s)")
        return "restarted"
    except Exception as exc:
        _log(f"[WATCHDOG] auto-restart :{gw_port} failed: {exc}")
        return "restart_error"
    finally:
        lock.release()


def _gateway_watchdog_loop(
    node_cfg,
    stop_event,
    is_switching=None,
    poll_interval_s=WATCHDOG_POLL_S,
):
    state = {
        "consecutive_failures": 0,
        "restart_timestamps": [],
        "healthy_since": None,
        "circuit_open": False,
    }
    while not stop_event.is_set():
        stop_event.wait(poll_interval_s)
        if stop_event.is_set():
            break
        _gateway_watchdog_tick(
            state,
            node_cfg,
            is_switching=is_switching,
        )


def _lan_autosync_tick(
    state,
    node_cfg,
    base_dir=BASE_DIR,
    ops_lock=None,
    failed_commits=None,
    stop_event=None,
    read_gate_fn=None,
    read_version_fn=None,
    probe_mesh_fn=None,
    probe_health_fn=None,
    is_manual_stop=None,
    is_shutting_down=None,
    is_switching=None,
    git_fn=None,
    verify_fn=None,
    kill_port_fn=None,
    port_open_fn=None,
    start_fn=None,
    log_fn=None,
    wait_fn=None,
    now_fn=None,
    idle_confirm_s=AUTOSYNC_IDLE_CONFIRM_S,
    net_backoff_s=AUTOSYNC_NET_BACKOFF_S,
    health_wait_s=AUTOSYNC_HEALTH_WAIT_S,
):
    """执行单次纯局域网 Mesh 自适应跟版检查（仅在需要时触发 Git 与受锁重启）。"""
    lock = ops_lock if ops_lock is not None else _gateway_ops_lock
    blacklist = failed_commits if failed_commits is not None else _failed_sync_commits
    now = now_fn() if now_fn is not None else time.monotonic()
    gw_port = int(((node_cfg or {}).get("network") or {}).get("listen_port", 8081))
    _log = log_fn or (lambda m: _log_launcher_event(gw_port, m))
    _gate = read_gate_fn or (lambda: _read_autosync_gate(base_dir))
    _ver = read_version_fn or (lambda: cm.read_version(base_dir))
    _mesh = probe_mesh_fn or (lambda p: probe_json(f"http://127.0.0.1:{int(p)}/api/cluster/mesh", timeout=2.0))
    _health = probe_health_fn or (lambda p: _probe_gateway_health_200(p, timeout=1.5))
    _manual = is_manual_stop or _gateway_manual_stop.is_set
    _shutting = is_shutting_down or _gateway_shutting_down.is_set
    _switching = is_switching or (lambda: False)
    _git = git_fn or (lambda args, timeout_s=AUTOSYNC_CMD_TIMEOUT_S: _run_git_cmd(args, base_dir=base_dir, timeout_s=timeout_s))
    _verify = verify_fn or (lambda old_h, new_h: _verify_synced_repo(base_dir, old_h, new_h))
    _port_open = port_open_fn or is_port_open
    _start = start_fn or spawn_gateway_windowless
    _wait = wait_fn or (stop_event.wait if stop_event is not None else time.sleep)

    if kill_port_fn is None:
        def _kill_gw(p):
            import stop_services
            stop_services.kill_port(p)
        _kill = _kill_gw
    else:
        _kill = kill_port_fn

    if now < float(state.get("backoff_until") or 0.0):
        return "backoff"
    if _manual() or _shutting() or _switching() or lock.locked():
        return "skipped_state_or_lock"

    auto_sync, role = _gate()
    if (auto_sync is not True) or (str(role or "").strip().lower() == "maintainer"):
        return "disabled"

    ok_m, mesh_d = _mesh(gw_port)
    if not ok_m or not isinstance(mesh_d, dict):
        return "mesh_unavailable"

    local_ver = _ver()
    target = _select_autosync_peer(mesh_d, local_ver, blacklist)
    if target is None:
        return "no_update"

    if not _mesh_local_is_idle(mesh_d):
        return "busy_defer"

    # 二次确认空闲，绝不打断正在生成的对话
    _wait(idle_confirm_s)
    if stop_event is not None and stop_event.is_set():
        return "stopped"
    if _manual() or _shutting() or _switching() or lock.locked():
        return "skipped_state_or_lock"

    ok_m2, mesh_d2 = _mesh(gw_port)
    if not ok_m2 or not isinstance(mesh_d2, dict):
        return "mesh_unavailable"
    target2 = _select_autosync_peer(mesh_d2, _ver(), blacklist)
    if target2 is None:
        return "no_update"
    if not _mesh_local_is_idle(mesh_d2):
        return "busy_defer"

    if not lock.acquire(blocking=False):
        return "skipped_locked"
    try:
        if _manual() or _shutting() or _switching():
            return "skipped_state"

        peer_ver = target2["version"]
        peer_commit = target2["git_commit"]

        st = _git(["status", "--short"], timeout_s=10.0)
        if st.returncode != 0:
            _log(f"[AUTO-SYNC] git status failed; skipped v{peer_ver} ({peer_commit})")
            return "git_status_error"
        if (st.stdout or "").strip():
            _log(f"[AUTO-SYNC] local workspace dirty; skipped v{peer_ver} ({peer_commit})")
            return "local_dirty"

        hr = _git(["rev-parse", "HEAD"], timeout_s=10.0)
        old_head = (hr.stdout or "").strip() if hr.returncode == 0 else ""
        if not old_head:
            _log("[AUTO-SYNC] failed to read HEAD; aborted")
            return "head_error"

        try:
            ft = _git(["fetch", "origin"], timeout_s=AUTOSYNC_CMD_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            state["backoff_until"] = now + net_backoff_s
            _log(f"[AUTO-SYNC] git fetch origin timed out; backoff {int(net_backoff_s)}s")
            return "network_backoff"
        if ft.returncode != 0:
            state["backoff_until"] = now + net_backoff_s
            err = (ft.stderr or ft.stdout or "").strip()[:180]
            _log(f"[AUTO-SYNC] git fetch origin failed ({err}); backoff {int(net_backoff_s)}s")
            return "network_backoff"

        try:
            pl = _git(["pull", "--ff-only", "origin", "main"], timeout_s=AUTOSYNC_CMD_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            state["backoff_until"] = now + net_backoff_s
            _log(f"[AUTO-SYNC] git pull timed out; backoff {int(net_backoff_s)}s")
            return "network_backoff"
        if pl.returncode != 0:
            detail = (pl.stderr or pl.stdout or "").strip()[:220]
            if _is_non_ff_error(detail):
                blacklist.add(peer_commit)
                _log(f"[AUTO-SYNC] non-fast-forward pull failed; skipped v{peer_ver} ({peer_commit}): {detail}")
                return "non_ff_skipped"
            state["backoff_until"] = now + net_backoff_s
            _log(f"[AUTO-SYNC] git pull failed ({detail}); backoff {int(net_backoff_s)}s")
            return "network_backoff"

        nr = _git(["rev-parse", "HEAD"], timeout_s=10.0)
        new_head = (nr.stdout or "").strip() if nr.returncode == 0 else ""
        if not new_head or new_head == old_head:
            state["backoff_until"] = now + net_backoff_s
            _log(f"[AUTO-SYNC] origin/main still at {old_head[:7]} (peer v{peer_ver} not on remote); backoff {int(net_backoff_s)}s")
            return "remote_not_ready"

        try:
            ok_v, changed_files, v_err = _verify(old_head, new_head)
        except Exception as exc:
            ok_v, changed_files, v_err = False, [], f"{type(exc).__name__}: {exc}"

        if not ok_v:
            _git(["reset", "--hard", old_head], timeout_s=15.0)
            blacklist.add(peer_commit)
            _log(f"[AUTO-SYNC] rolled back to {old_head[:7]} (verify failed for v{peer_ver} {peer_commit}): {v_err}")
            return "rolled_back_verify"

        def _restart_and_wait_200():
            _kill(gw_port)
            close_deadline = time.monotonic() + 5.0
            while _port_open(gw_port) and time.monotonic() < close_deadline:
                time.sleep(0.1)
            _start(node_cfg)
            deadline = time.monotonic() + health_wait_s
            while time.monotonic() < deadline:
                if _health(gw_port):
                    return True
                time.sleep(0.25)
            return False

        if not _restart_and_wait_200():
            _kill(gw_port)
            close_deadline = time.monotonic() + 3.0
            while _port_open(gw_port) and time.monotonic() < close_deadline:
                time.sleep(0.1)
            _git(["reset", "--hard", old_head], timeout_s=15.0)
            try:
                _start(node_cfg)
            except Exception as exc:
                _log(f"[AUTO-SYNC] rollback restart failed: {exc}")
            blacklist.add(peer_commit)
            _log(f"[AUTO-SYNC] rolled back to {old_head[:7]} (healthcheck failed for v{peer_ver} {peer_commit})")
            return "rolled_back_health"

        new_ver = _ver() or peer_ver
        note = "（:8081 已生效，launcher.py 将在下次重启时接班）" if "launcher.py" in changed_files else ""
        _log(f"[AUTO-SYNC] synced to v{new_ver} ({new_head[:7]}){note}")
        return "synced"
    finally:
        lock.release()


def _lan_autosync_loop(node_cfg, stop_event, is_switching=None, poll_interval_s=AUTOSYNC_POLL_S):
    state = {"backoff_until": 0.0}
    while not stop_event.is_set():
        stop_event.wait(poll_interval_s)
        if stop_event.is_set():
            break
        _lan_autosync_tick(state, node_cfg, stop_event=stop_event, is_switching=is_switching)


def start_gateway(node_cfg, theme_mode=None):
    net = node_cfg.get("network") or {}
    port = int(net.get("listen_port", 8081))
    target = int(net.get("backend_port", 8083))
    if is_port_open(port):
        ok, _ = probe_json(f"http://127.0.0.1:{port}/health", timeout=0.8)
        log_stage("网关", f":{port} {'已在运行中，直接挂载' if ok else '端口已被占用'}", "ok" if ok else "warn", theme_mode)
        return None
    log_stage("网关", f"正在启动统一网关 :{port} → :{target} ...", "info", theme_mode)
    proc = spawn_gateway_windowless(node_cfg, base_dir=BASE_DIR)
    g_child_procs.append(proc)
    for _ in range(45):
        if is_port_open(port):
            log_stage("就绪", f"统一网关 :{port} 已就绪 (PID={proc.pid})", "ok", theme_mode)
            return proc
        if proc.poll() is not None:
            log_stage("错误", f"统一网关 :{port} 异常退出 code={proc.returncode}", "err", theme_mode)
            return proc
        time.sleep(0.2)
    log_stage("网关", f":{port} 启动超时，请检查 logs/{port}_gateway_*.log", "warn", theme_mode)
    return proc


def _wait_backend_ready(port, ready_paths=None, timeout_s=120, proc=None):
    deadline = time.monotonic() + max(1.0, float(timeout_s))
    paths = [str(p) for p in (ready_paths or []) if str(p).strip()]
    while time.monotonic() < deadline:
        if proc is not None and proc.poll() is not None:
            return "exited"
        if is_port_open(port):
            if not paths:
                return "ready"
            for rp in paths:
                ok, _ = probe_json(f"http://127.0.0.1:{port}{rp}", timeout=0.8)
                if ok:
                    return "ready"
        time.sleep(0.25)
    return "timeout"


BELOW_NORMAL_PRIORITY_CLASS = 0x00004000


def _calc_engine_affinity_mask(reserve_cores=2, ncpu=None):
    """计算推理引擎 CPU 亲和掩码：留出最后 reserve_cores 颗逻辑核给系统与前台。"""
    total = int(ncpu if ncpu is not None else (os.cpu_count() or 1))
    res = max(0, int(reserve_cores or 0))
    if res <= 0 or total <= 2 or res >= total:
        return (1 << max(1, total)) - 1, max(1, total), max(1, total)
    keep = max(1, total - res)
    return (1 << keep) - 1, keep, total


def _apply_engine_process_limits(proc, low_priority=True, reserve_cores=2, theme_mode=None, log_fn=None):
    """在 Windows 下将引擎进程设为 BELOW_NORMAL 并绑核，子进程将继承优先级与亲和性。"""
    if os.name != "nt":
        return
    from ctypes import wintypes
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.SetPriorityClass.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    k32.SetPriorityClass.restype = wintypes.BOOL
    k32.SetProcessAffinityMask.argtypes = [wintypes.HANDLE, ctypes.c_size_t]
    k32.SetProcessAffinityMask.restype = wintypes.BOOL
    handle = getattr(proc, "_handle", None)
    if not handle:
        return
    parts = []
    if low_priority:
        if k32.SetPriorityClass(handle, BELOW_NORMAL_PRIORITY_CLASS):
            parts.append("priority=BELOW_NORMAL")
        else:
            parts.append(f"priority_err={ctypes.get_last_error()}")
    mask, keep, total = _calc_engine_affinity_mask(reserve_cores)
    if keep < total:
        if k32.SetProcessAffinityMask(handle, mask):
            parts.append(f"affinity=0x{mask:02x} ({keep}/{total} cores)")
        else:
            parts.append(f"affinity_err={ctypes.get_last_error()}")
    if parts:
        msg = f"[launcher] {' '.join(parts)}"
        if callable(log_fn):
            log_fn(msg)
        else:
            log_stage("调度", msg, "info", theme_mode)


def start_backend(node_cfg, cfg_path=None, mock=False, ctx_override=0, theme_mode=None):
    net = node_cfg.get("network") or {}
    port = int(net.get("backend_port", 8083))
    if is_port_open(port):
        ident = probe_backend_identity(port, timeout=0.5)
        h = ident.get("health") if isinstance(ident.get("health"), dict) else {}
        actual_model = str(h.get("model") or h.get("name") or "").strip()
        extra = f"（实际运行模型: {actual_model}）" if actual_model else ""
        log_stage("引擎", f"推理引擎 :{port} 已在运行中，直接挂载{extra}", "ok", theme_mode)
        return None
    spec = build_engine_command_and_config(node_cfg, ctx_override=ctx_override, mock=mock, write_files=True)
    if spec["mode"] == "strata" and spec["server_py"] and not os.path.isfile(spec["server_py"]):
        log_stage("引擎", f"未找到引擎服务入口 {spec['server_py']}，跳过自动拉起", "warn", theme_mode)
        return None
    if not spec["cmd"]:
        log_stage("引擎", f"engine.mode={spec['mode']} 未配置启动命令 cmd，跳过自动拉起", "warn", theme_mode)
        return None
    log_stage("引擎", f"正在启动 [{spec['mode']}] :{port} ...", "info", theme_mode)
    eng = node_cfg.get("engine") or {}
    low_prio = bool(eng.get("low_priority", True))
    reserve_cores = int(eng.get("reserve_cores", 2))
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    if os.name == "nt":
        flags |= getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        if low_prio:
            flags |= BELOW_NORMAL_PRIORITY_CLASS
    import stop_services
    os.makedirs(LOGS_DIR, exist_ok=True)
    log_path = stop_services.engine_log_path(port, spec["mode"], logs_dir=LOGS_DIR)
    mdl = node_cfg.get("model") or {}
    prof_id = str(node_cfg.get("_active_profile_id") or "")
    prof_label = str(node_cfg.get("_active_profile") or mdl.get("name") or mdl.get("local_model_id") or spec["mode"])
    log_fh = open(log_path, "ab", buffering=0)
    start_offset = 0
    try:
        start_offset = log_fh.tell()
        marker = f"\n--- [start {time.strftime('%Y-%m-%d %H:%M:%S')}] mode={spec['mode']} profile={prof_label} ---\n"
        log_fh.write(marker.encode("utf-8", errors="replace"))
        log_fh.flush()
        proc = subprocess.Popen(
            spec["cmd"], cwd=spec["cwd"], env=spec["env"],
            stdin=subprocess.DEVNULL, stdout=log_fh, stderr=subprocess.STDOUT,
            creationflags=flags,
        )
        _apply_engine_process_limits(proc, low_priority=low_prio, reserve_cores=reserve_cores, theme_mode=theme_mode)
        try:
            stop_services.write_engine_pid(
                proc.pid, port, runtime_dir=RUNTIME_DIR,
                log_path=log_path, log_offset=start_offset,
                profile_id=prof_id, profile_name=prof_label, mode=spec["mode"],
            )
        except Exception:
            pass
    finally:
        # 立即关闭父进程持有的写句柄，避免锁文件或残留句柄影响后续热切与日志读取
        try:
            log_fh.close()
        except Exception:
            pass
    g_child_procs[:] = [p for p in g_child_procs if p.poll() is None]
    g_child_procs.append(proc)
    state = _wait_backend_ready(port, ready_paths=spec["ready_paths"], timeout_s=spec["ready_timeout_s"], proc=proc)
    if state == "ready":
        log_stage("就绪", f"推理引擎 [{spec['mode']}] :{port} 已就绪 (PID={proc.pid})", "ok", theme_mode)
    elif state == "exited":
        stop_services.clear_engine_pid(expected_pid=proc.pid, runtime_dir=RUNTIME_DIR)
        last_line = _read_log_last_line(log_path, start_offset)
        log_stage("错误", f"推理引擎 [{spec['mode']}] :{port} 退出 code={proc.returncode} ({last_line})", "err", theme_mode)
    else:
        log_stage("引擎", f"[{spec['mode']}] :{port} 仍在装载模型，请稍后查看大屏或日志", "warn", theme_mode)
    return proc


_LAUNCHER_MUTEX_NAME = "Local\\StrataStack_Launcher_Mutex"
_LAUNCHER_MUTEX_HANDLE = None


def acquire_launcher_mutex(mutex_name=_LAUNCHER_MUTEX_NAME):
    """Windows 命名互斥锁防止重复 launcher/双托盘；返回 False 表示已有实例存活。"""
    global _LAUNCHER_MUTEX_HANDLE
    if os.name != "nt":
        return True
    try:
        from ctypes import wintypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
        k32.CreateMutexW.restype = wintypes.HANDLE
        k32.GetLastError.argtypes = []
        k32.GetLastError.restype = wintypes.DWORD
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        k32.CloseHandle.restype = wintypes.BOOL
        handle = k32.CreateMutexW(None, False, str(mutex_name))
        last_err = int(ctypes.get_last_error())
        if not last_err:
            last_err = int(k32.GetLastError())
        if not handle:
            return True
        if last_err == 183:  # GetLastError() == 183 (ERROR_ALREADY_EXISTS)
            try:
                k32.CloseHandle(handle)
            except Exception:
                pass
            return False
        _LAUNCHER_MUTEX_HANDLE = handle
        return True
    except Exception:
        return True


def _log_launcher_singleton(msg):
    try:
        os.makedirs(LOGS_DIR, exist_ok=True)
        path = os.path.join(LOGS_DIR, f"launcher_{time.strftime('%Y%m%d')}.log")
        with open(path, "a", encoding="utf-8", errors="replace") as fp:
            fp.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}\n")
            fp.flush()
    except Exception:
        pass


def _start_launcher_stop_watcher(tray, bg_stop, theme_mode=None):
    """监听 stop_services 写入的优雅停服信号：先 icon.stop() 清理托盘，再退出进程。"""
    def _watch():
        try:
            import stop_services
            sig_path = stop_services.launcher_stop_file(RUNTIME_DIR)
        except Exception:
            sig_path = os.path.join(RUNTIME_DIR, "launcher.stop")
        my_pid = os.getpid()
        while not tray._stop_event.is_set():
            try:
                if os.path.isfile(sig_path):
                    with open(sig_path, "r", encoding="utf-8") as f:
                        req = json.load(f)
                    pids = [int(x) for x in ((req or {}).get("pids") or [])]
                    if my_pid in pids:
                        log_stage("提示", "收到外部停服信号，正在优雅关闭托盘并退出...", "warn", theme_mode)
                        _gateway_manual_stop.set()
                        _gateway_shutting_down.set()
                        bg_stop.set()
                        tray._stop_event.set()
                        if g_engine_tailer is not None:
                            try:
                                g_engine_tailer.stop(timeout=0.5)
                            except Exception:
                                pass
                        tray.stop()
                        time.sleep(0.45)
                        try:
                            import stop_services
                            stop_services.clear_launcher_pid(expected_pid=my_pid, runtime_dir=RUNTIME_DIR)
                        except Exception:
                            pass
                        os._exit(0)
            except Exception:
                pass
            time.sleep(0.25)
    t = threading.Thread(target=_watch, daemon=True, name="launcher-stop-watch")
    t.start()
    return t


def main():
    if not acquire_launcher_mutex():
        msg = f"[LAUNCHER] 检测到已有 Strata 启动器存活（互斥锁 {_LAUNCHER_MUTEX_NAME}），本次启动已退出以避免重复托盘。"
        try:
            print(msg, flush=True)
        except Exception:
            pass
        _log_launcher_singleton(msg)
        return
    node_cfg, _profile, _doc = cm.load_node_config(BASE_DIR)
    ap = argparse.ArgumentParser(description="Strata 统一启动器（支持 strata / basalt / command 与 sidecars）")
    ap.add_argument("--mock", action="store_true", help="以 mock 引擎启动后端（strata 模式）")
    ap.add_argument("--gateway-only", action="store_true", help="仅启动统一网关与托盘")
    ap.add_argument("--tray-only", action="store_true", help="仅运行系统托盘")
    ap.add_argument("--open-browser", action="store_true", help="启动后自动打开监控大屏")
    ap.add_argument("--ctx", type=int, default=0, help="临时覆盖上下文长度")
    ap.add_argument("--profile", default="", help="按编号/ID/关键字选择 engine_profiles 中的模型档案")
    ap.add_argument("--preview-ui", action="store_true", help="仅只读预览启动器 TUI 界面后直接退出（不启停任何服务）")
    args = ap.parse_args()

    theme_mode, auto_timeout = _resolve_ui_settings(node_cfg, force_preview=args.preview_ui)
    control_dir = _resolve_path((node_cfg.get("engine") or {}).get("control_dir", "control"))
    hw = get_hardware_summary(control_dir)

    if args.preview_ui:
        profiles = get_engine_profiles(node_cfg)
        preview_cfg = apply_engine_profile(node_cfg, profiles[0]) if profiles else node_cfg
        render_dashboard_banner(preview_cfg, hw, theme_mode=theme_mode, force_preview=True)
        render_profile_cards(preview_cfg, profiles, theme_mode=theme_mode, force_preview=True)
        return

    render_dashboard_banner(node_cfg, hw, theme_mode=theme_mode)
    backend_port = int((node_cfg.get("network") or {}).get("backend_port", 8083))
    existing_profile = None
    if not args.gateway_only and not args.tray_only:
        if is_port_open(backend_port):
            profs_all = get_engine_profiles(node_cfg)
            try:
                running_id = match_profile_id_from_identity(
                    profs_all, probe_backend_identity(backend_port, timeout=0.6),
                )
            except Exception:
                running_id = ""
            if running_id:
                for p in profs_all:
                    if str(p.get("id") or "").lower() == str(running_id).lower():
                        existing_profile = p
                        break
        if existing_profile is not None:
            ep_name = str(existing_profile.get("name") or existing_profile.get("local_model_id") or existing_profile.get("id"))
            if args.profile:
                sel_low = str(args.profile).strip().lower()
                cands = {str(existing_profile.get(k) or "").lower() for k in ("id", "name", "local_model_id")}
                if sel_low and sel_low not in cands and not sel_low.isdigit():
                    log_stage(
                        "引擎",
                        f":{backend_port} 已运行实际模型 [{ep_name}]，忽略 --profile {args.profile} 并以实际运行引擎为准。",
                        "warn", theme_mode,
                    )
            chosen_cfg = apply_engine_profile(node_cfg, existing_profile)
            log_stage("引擎", f"检测到 :{backend_port} 已有引擎运行 [{ep_name}]，按实际运行引擎对齐启动配置", "info", theme_mode)
        else:
            chosen_cfg = select_engine_profile(
                node_cfg, selector=args.profile, interactive=True,
                theme_mode=theme_mode, timeout_s=auto_timeout,
            )
        if chosen_cfg is None:
            log_stage("提示", "已取消启动。", "info", theme_mode)
            return
        node_cfg = chosen_cfg

    try:
        import stop_services
        stop_services.write_launcher_pid(os.getpid(), runtime_dir=RUNTIME_DIR)
    except Exception:
        pass

    bg_stop = threading.Event()
    tray = StrataTrayManager(node_cfg)
    tray_msg = tray.start()
    log_stage("托盘", tray_msg, "info", theme_mode)
    _start_launcher_stop_watcher(tray, bg_stop, theme_mode=theme_mode)

    if not args.tray_only:
        if not args.gateway_only:
            mdl = node_cfg.get("model") or {}
            eff_ctx = args.ctx or mdl.get("max_context", 131072)
            label = f"{mdl.get('name', 'mock')} (Mock)" if args.mock else (mdl.get("name") or mdl.get("local_model_id") or "local-model")
            if not is_port_open(backend_port) or existing_profile is not None:
                write_active_backend(label, eff_ctx, profile_id=str(node_cfg.get("_active_profile_id") or ""))
            start_backend(node_cfg, mock=args.mock, ctx_override=args.ctx, theme_mode=theme_mode)
        sc_list = get_enabled_sidecars(node_cfg)
        if sc_list:
            log_stage("侧挂", f"正在检查/拉起 {len(sc_list)} 个侧挂服务...", "info", theme_mode)
            start_sidecars(node_cfg)
        start_gateway(node_cfg, theme_mode=theme_mode)
        if args.open_browser:
            webbrowser.open(f"http://127.0.0.1:{int((node_cfg.get('network') or {}).get('listen_port', 8081))}/dashboard")

    render_ready_summary(node_cfg, tray_msg, theme_mode=theme_mode)
    global g_engine_tailer
    if not args.tray_only:
        eng_cfg = node_cfg.get("engine") or {}
        eng_port = int((node_cfg.get("network") or {}).get("backend_port", 8083))
        g_engine_tailer = EngineLogTailer(
            eng_port, logs_dir=LOGS_DIR, runtime_dir=RUNTIME_DIR,
            cfg_log=str(eng_cfg.get("log") or ""),
        )
        g_engine_tailer.enable_passthrough(jump_to_eof=True)
        g_engine_tailer.start()
        _is_sw = lambda: bool(tray._switching or tray.engine_state == "switching")
        threading.Thread(
            target=_gateway_watchdog_loop,
            args=(node_cfg, bg_stop),
            kwargs={"is_switching": _is_sw},
            daemon=True,
            name="gw-watchdog",
        ).start()
        threading.Thread(
            target=_lan_autosync_loop,
            args=(node_cfg, bg_stop),
            kwargs={"is_switching": _is_sw},
            daemon=True,
            name="lan-autosync",
        ).start()
    try:
        while True:
            time.sleep(1.0)
    except KeyboardInterrupt:
        _gateway_shutting_down.set()
        bg_stop.set()
        log_stage("提示", "收到退出信号，正在停止全部服务...", "warn", theme_mode)
        if g_engine_tailer is not None:
            g_engine_tailer.stop(timeout=0.5)
        tray.stop()
        time.sleep(0.25)
        try:
            import stop_services
            stop_services.stop_all(signal_launcher=False)
            stop_services.clear_launcher_pid(expected_pid=os.getpid(), runtime_dir=RUNTIME_DIR)
        except Exception as e:
            log_stage("错误", f"停止服务时发生异常: {e}", "err", theme_mode)


if __name__ == "__main__":
    main()
