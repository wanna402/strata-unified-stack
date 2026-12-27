# -*- coding: utf-8 -*-
"""
Strata 统一启动器与 Windows 系统托盘（零重依赖 · 精装 ANSI TUI）
- 全部参数读三层配置：model_profiles.json -> config/node.local.json -> config/node.patch.json
- 彻底去除模型与路径硬编码，支持任意开源模型节点复用
- pystray / PIL / psutil 缺失时自动优雅降级为纯控制台模式
"""

import argparse
import ctypes
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import unicodedata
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
g_log_forwarders = []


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


def get_hardware_summary(control_dir=""):
    gpu_name, vram_gb, vram_used_gb = "CPU 模式", 0.0, 0.0
    ram_gb, ram_avail_gb = 0.0, 0.0
    try:
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        res = subprocess.run(
            ["nvidia-smi", "--query-gpu=name,memory.total,memory.used", "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=2.5, creationflags=flags,
        )
        if res.returncode == 0 and res.stdout.strip():
            parts = [p.strip() for p in res.stdout.strip().splitlines()[0].split(",")]
            gpu_name = parts[0]
            vram_gb = round(float(parts[1]) / 1024.0, 1)
            vram_used_gb = round(float(parts[2]) / 1024.0, 1)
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
        "ram_gb": ram_gb, "ram_avail_gb": ram_avail_gb,
        "cpu_threads": os.cpu_count() or 0, "engine_ver": eng_ver,
    }


def _resolve_path(p):
    if not p:
        return ""
    return p if os.path.isabs(p) else os.path.normpath(os.path.join(BASE_DIR, p))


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


def write_active_backend(model_name, max_context):
    path = os.path.join(RUNTIME_DIR, "active_backend.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump({
            "model_name": model_name,
            "max_context": int(max_context),
            "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        }, f, ensure_ascii=False, indent=2)


class EngineLogForwarder:
    def __init__(self, proc, prefix="8083_strata_"):
        self.proc = proc
        self.prefix = prefix
        self._lock = threading.Lock()
        self._buf = []
        self._pass = False
        self._last = ""
        self._t = threading.Thread(target=self._run, daemon=True)
        self._t.start()

    def _run(self):
        lp = os.path.join(LOGS_DIR, f"{self.prefix}{time.strftime('%Y%m%d')}.log")
        try:
            with open(lp, "a", encoding="utf-8", errors="replace") as lf:
                for line in self.proc.stdout:
                    s = line.rstrip("\r\n")
                    lf.write(s + "\n")
                    lf.flush()
                    with self._lock:
                        self._last = s
                        if self._pass:
                            print(s, flush=True)
                        else:
                            self._buf.append(s)
                            if len(self._buf) > 200:
                                self._buf = self._buf[-200:]
        except Exception:
            pass

    def last_line(self):
        with self._lock:
            return self._last

    def enable_passthrough(self):
        with self._lock:
            self._pass = True
            self._buf.clear()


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
        self._stop_event = threading.Event()
        self._restart_lock = threading.Lock()
        self._restarting = False
        self.icon = None
        self.available = False

    def _create_icon_image(self, state):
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
        cfg_log = _resolve_path(self.eng_log_cfg) if self.eng_log_cfg else ""
        return self._find_latest_log([
            cfg_log,
            os.path.join(LOGS_DIR, f"{self.eng_port}_strata_{day}.log"),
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
            self._restart_lock.release()

    def restart_gateway_async(self):
        """在独立后台线程重启网关，绝不阻塞托盘 UI 且不触碰引擎端口。"""
        t = threading.Thread(target=self._restart_gateway_worker, daemon=True, name="tray-restart-gw")
        t.start()
        return t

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
            self._stop_event.set()
            try:
                import stop_services
                stop_services.stop_all()
            except Exception:
                pass
            if self.icon:
                self.icon.stop()
            os._exit(0)

        badge = "🟢" if self.state == "running" else ("🟡" if self.state == "gateway_only" else "🔴")
        toggle_label = "🪟 隐藏控制台窗口" if self.console_visible else "🪟 显示控制台窗口"

        return Menu(
            MenuItem(f"{badge} 状态: {self.status_text}", None, enabled=False),
            MenuItem(f"📌 模型: {self.model_name}", None, enabled=False),
            Menu.SEPARATOR,
            MenuItem(f"🌐 打开网关监控大屏 ({self.gw_port})", open_dashboard, default=True),
            MenuItem(f"💬 打开推理引擎对话界面 ({self.eng_port})", open_webui),
            Menu.SEPARATOR,
            MenuItem(f"📊 查看网关日志 ({self.gw_port})", open_gw_log),
            MenuItem(f"📜 查看引擎日志 ({self.eng_port})", open_eng_log),
            MenuItem(f"🔄 重启 {self.gw_port} 网关", restart_gw),
            MenuItem(toggle_label, toggle_console),
            Menu.SEPARATOR,
            MenuItem("⏹️ 安全停止全部服务并退出", stop_and_exit),
        )

    def _refresh_menu(self):
        if not self.icon:
            return
        try:
            self.icon.icon = self._create_icon_image(self.state)
            self.icon.title = f"Strata ({self.gw_port}): {self.status_text} | {self.model_name}"[:120]
            self.icon.menu = self._build_menu()
            self.icon.update_menu()
        except Exception:
            pass

    def _probe_status(self):
        ok_gw, d_gw = probe_json(f"http://127.0.0.1:{self.gw_port}/api/cluster/status", timeout=0.6)
        if not ok_gw:
            ok_gw, d_gw = probe_json(f"http://127.0.0.1:{self.gw_port}/health", timeout=0.6)
        ok_eng, d_eng = probe_json(f"http://127.0.0.1:{self.eng_port}/health", timeout=0.6)

        if ok_gw and (ok_eng or d_gw.get("backend_online") or d_gw.get("backend_up")):
            new_state = "running"
            new_model = d_gw.get("local_model_id") or d_gw.get("model") or d_eng.get("model") or self.model_name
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
            new_model = d_eng.get("model") or self.model_name
        else:
            new_state = "stopped"
            new_status = "未运行 (服务已停止)"
            new_model = "离线"

        changed = (new_state != self.state or new_status != self.status_text or new_model != self.model_name)
        self.state, self.status_text, self.model_name = new_state, new_status, new_model
        return changed

    def _monitor_loop(self):
        while not self._stop_event.is_set():
            if not self._restarting and self._probe_status():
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
        if sys.platform != "win32":
            return "非 Windows 平台（纯控制台模式）"
        try:
            import pystray
            from PIL import Image, ImageDraw  # noqa: F401
        except Exception:
            return "未安装 pystray/PIL（优雅降级为纯控制台模式）"

        self._probe_status()
        self.icon = pystray.Icon(
            "StrataUnifiedTray",
            self._create_icon_image(self.state),
            f"Strata 统一网关 (:{self.gw_port})",
            menu=self._build_menu(),
        )
        self.available = True

        def _setup(icon):
            icon.visible = True
            try:
                icon.notify(
                    f"网关 :{self.gw_port} 状态托盘已启动（绿=运行中 · 青=待机 · 红=离线），右键打开大屏/日志/重启网关。",
                    "Strata 网关监控",
                )
            except Exception:
                pass

        self.icon.run_detached(setup=_setup)
        threading.Thread(target=self._monitor_loop, daemon=True, name="tray-monitor").start()
        return "已激活（绿灯=运行中 · 青灯=待机 · 红灯=离线）"


def print_banner(node_cfg, hw, tray_msg):
    w = _box_w()
    net = node_cfg.get("network") or {}
    mdl = node_cfg.get("model") or {}
    meta = node_cfg.get("_meta") or {}
    sha = cm.compute_core_sha256(BASE_DIR)
    git_c, git_d = cm.get_git_info(BASE_DIR)
    print(_box_top(_c(C_TITLE, f"Strata 统一标准推理栈 · {node_cfg.get('display_name') or node_cfg.get('node_id')}"), w=w))
    print(_box_row(f"{_pad(_c(C_KEY, '节点 / 角色'), 14)} {_c(C_VAL, node_cfg.get('node_id', '-'))} ({node_cfg.get('node_role', '-')})   Git: {git_c}{'*' if git_d else ''}   SHA256: {sha}", w=w))
    print(_box_row(f"{_pad(_c(C_KEY, '模型 / 画像'), 14)} {_c(C_VAL, mdl.get('name', '-'))}  [{meta.get('model_family', '-')}]  ctx={int(mdl.get('max_context', 0)) // 1024}K", w=w))
    print(_box_row(f"{_pad(_c(C_KEY, '端口 / 协议'), 14)} 网关 :{net.get('listen_port', 8081)} → 引擎 :{net.get('backend_port', 8083)}  |  翻译开关: {meta.get('protocol_translate')}", w=w))
    print(_box_row(f"{_pad(_c(C_KEY, 'GPU 显存'), 14)} {hw['gpu_name']}  {_bar(hw['vram_used_gb'], hw['vram_gb'])}", w=w))
    if hw["ram_gb"] > 0:
        print(_box_row(f"{_pad(_c(C_KEY, '系统内存'), 14)} {_bar(hw['ram_gb'] - hw['ram_avail_gb'], hw['ram_gb'])}  CPU {hw['cpu_threads']}T  引擎 v{hw['engine_ver']}", w=w))
    print(_box_row(f"{_pad(_c(C_KEY, '托盘状态'), 14)} {tray_msg}", w=w))
    print(_box_bot(w=w), flush=True)


def start_gateway(node_cfg):
    net = node_cfg.get("network") or {}
    port = int(net.get("listen_port", 8081))
    target = int(net.get("backend_port", 8083))
    host = str(net.get("listen_host", "0.0.0.0"))
    if is_port_open(port):
        ok, _ = probe_json(f"http://127.0.0.1:{port}/health", timeout=0.8)
        print(f"  {_c(C_OK if ok else C_WARN, '✔' if ok else '▲')} 网关 :{port} {'已在运行中' if ok else '端口已被占用'}  {_link(f'http://127.0.0.1:{port}/dashboard')}", flush=True)
        return None
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    proc = subprocess.Popen(
        [sys.executable, GATEWAY_PY, "--host", host, "--listen", str(port), "--target", str(target)],
        cwd=BASE_DIR, creationflags=flags,
    )
    g_child_procs.append(proc)
    for _ in range(45):
        if is_port_open(port):
            print(f"  {_c(C_OK, '✔')} 统一网关 :{port} 已就绪 (PID={proc.pid})  {_link(f'http://127.0.0.1:{port}/dashboard')}", flush=True)
            return proc
        if proc.poll() is not None:
            print(f"  {_c(C_ERR, '✖')} 统一网关 :{port} 异常退出 code={proc.returncode}", flush=True)
            return proc
        time.sleep(0.2)
    print(f"  {_c(C_WARN, '▲')} 统一网关 :{port} 启动超时，请检查 logs/8081_gateway_*.log", flush=True)
    return proc


def start_backend(node_cfg, cfg_path=None, mock=False):
    net = node_cfg.get("network") or {}
    eng = node_cfg.get("engine") or {}
    port = int(net.get("backend_port", 8083))
    if is_port_open(port):
        print(f"  {_c(C_OK, '✔')} 推理引擎 :{port} 已在运行中", flush=True)
        return None
    control_dir = _resolve_path(eng.get("control_dir", "control"))
    ctl_py = os.path.join(control_dir, "python", "python.exe")
    srv_py = os.path.join(control_dir, "serve", "server.py")
    py_exe = ctl_py if os.path.isfile(ctl_py) else sys.executable
    if not os.path.isfile(srv_py):
        print(f"  {_c(C_WARN, '▲')} 未找到引擎服务入口 {srv_py}，跳过自动拉起引擎", flush=True)
        return None
    if mock:
        cmd = [py_exe, srv_py, "--engine", "mock", "--host", "127.0.0.1", "--port", str(port)]
    else:
        cmd = [py_exe, srv_py, "--engine", "strata", "--config", cfg_path, "--host", "127.0.0.1", "--port", str(port)]
    env = dict(os.environ)
    env["PYTHONPATH"] = control_dir
    env["PYTHONNOUSERSITE"] = "1"
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    proc = subprocess.Popen(
        cmd, cwd=control_dir, env=env,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, encoding="utf-8", errors="replace", creationflags=flags,
    )
    g_child_procs.append(proc)
    fwd = EngineLogForwarder(proc)
    g_log_forwarders.append(fwd)
    for _ in range(300):
        if proc.poll() is not None:
            print(f"  {_c(C_ERR, '✖')} 推理引擎 :{port} 退出 code={proc.returncode} ({fwd.last_line()})", flush=True)
            return proc
        if is_port_open(port):
            print(f"  {_c(C_OK, '✔')} 推理引擎 :{port} 已就绪 (PID={proc.pid})", flush=True)
            return proc
        time.sleep(0.2)
    print(f"  {_c(C_WARN, '▲')} 推理引擎 :{port} 仍在装载模型，请稍后查看大屏或日志", flush=True)
    return proc


def main():
    node_cfg, _profile, _doc = cm.load_node_config(BASE_DIR)
    ap = argparse.ArgumentParser(description="Strata 统一启动器")
    ap.add_argument("--mock", action="store_true", help="以 mock 引擎启动后端")
    ap.add_argument("--gateway-only", action="store_true", help="仅启动统一网关与托盘")
    ap.add_argument("--tray-only", action="store_true", help="仅运行系统托盘")
    ap.add_argument("--open-browser", action="store_true", help="启动后自动打开监控大屏")
    ap.add_argument("--ctx", type=int, default=0, help="临时覆盖上下文长度")
    args = ap.parse_args()

    control_dir = _resolve_path((node_cfg.get("engine") or {}).get("control_dir", "control"))
    hw = get_hardware_summary(control_dir)
    tray = StrataTrayManager(node_cfg)
    tray_msg = tray.start()
    print_banner(node_cfg, hw, tray_msg)

    if not args.tray_only:
        if not args.gateway_only:
            mdl = node_cfg.get("model") or {}
            if args.mock:
                write_active_backend(f"{mdl.get('name', 'mock')} (Mock)", args.ctx or mdl.get("max_context", 131072))
                start_backend(node_cfg, mock=True)
            else:
                cfg_path, eff_ctx = build_engine_config(node_cfg, ctx_override=args.ctx)
                write_active_backend(mdl.get("name") or mdl.get("local_model_id") or "local-model", eff_ctx)
                start_backend(node_cfg, cfg_path=cfg_path, mock=False)
        start_gateway(node_cfg)
        if args.open_browser:
            webbrowser.open(f"http://127.0.0.1:{int((node_cfg.get('network') or {}).get('listen_port', 8081))}/dashboard")

    for fwd in g_log_forwarders:
        fwd.enable_passthrough()

    print(f"  {_c(C_OK, '✔')} 启动流程完成。按 Ctrl+C 安全停止全部服务。", flush=True)
    try:
        while True:
            time.sleep(1.0)
    except KeyboardInterrupt:
        print(f"\n  {_c(C_WARN, '▲')} 收到退出信号，正在停止服务...", flush=True)
        try:
            import stop_services
            stop_services.stop_all()
        except Exception:
            pass


if __name__ == "__main__":
    main()
