# -*- coding: utf-8 -*-
"""
Strata 统一核心网关 (gateway.py · 默认 :8081 -> 后端 :8083 · 纯标准库)
- 三层配置继承：model_profiles.json -> config/node.local.json -> config/node.patch.json
- 模型无关多维难度引擎 v8.0 + 会话粘性锁 + /think /nothink + 思考/输出解耦
- P0/P1/P2 优先级 + P2 防饿死 + 同级 key_id 轮转防霸槽 + 补刀让路保序
- 三协议全阶段保活心跳（Anthropic message_start 后发 event: ping）+ 断连 <=0.2s 秒摘除
- 四路死循环检测（同参/同名/difflib 0.78 复读/Responses 循环）+ 软折叠与写盘 shell 豁免
- 全量 count_tokens（含 tools/分级超时/10m 熔断+EMA）+ 两阶段 PR #19841 原子裁剪 + usage 回补
- DeepSeek-V4.1-Flash 峰谷计费（CNY+USD）与速度统计 5s 防抖原子落盘
- 全三协议多机反代（显式直通 / 忙碌溢出 / 超长救援 / X-Strata-Hop 防环路）
"""

import argparse
import atexit
import collections
import copy
import datetime
import difflib
import faulthandler
import hashlib
import http.client
import ipaddress
import json
import os
import py_compile
import re
import secrets
import select
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from socketserver import ThreadingMixIn
from urllib.parse import parse_qs, quote, unquote, urlparse

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

import cluster_mesh as cm
import launcher
import stop_services
from dashboard import render_dashboard_html

LOGS_DIR = os.environ.get("STRATA_LOGS_DIR") or os.path.join(BASE_DIR, "logs")
RUNTIME_DIR = os.environ.get("STRATA_RUNTIME_DIR") or os.path.join(BASE_DIR, "runtime")
CONFIG_DIR = os.path.join(BASE_DIR, "config")
os.makedirs(LOGS_DIR, exist_ok=True)
os.makedirs(RUNTIME_DIR, exist_ok=True)

CRASH_LOG_MAX_BYTES = 5 * 1024 * 1024
_CRASH_LOCK = threading.Lock()
_CRASH_STATE = {"installed": False, "logs_dir": "", "fp": None, "path": ""}
_ORIG_EXCEPTHOOK = sys.excepthook
_ORIG_THREADING_EXCEPTHOOK = getattr(threading, "excepthook", None)
_EXIT_STATE = {"installed": False, "logs_dir": "", "logged": False, "reason": "normal", "orig_handlers": {}}


def _is_windowless_process():
    exe = os.path.basename(sys.executable or "").lower()
    return (sys.stderr is None) or (exe in ("pythonw.exe", "pythonw"))


def _rotate_crash_log_if_needed(crash_path, max_bytes=CRASH_LOG_MAX_BYTES):
    """启动时若崩溃日志超过阈值，则原子覆盖轮转为 .prev。"""
    try:
        if os.path.isfile(crash_path) and os.path.getsize(crash_path) > int(max_bytes):
            os.replace(crash_path, f"{crash_path}.prev")
            return True
    except OSError:
        pass
    return False


def _write_crash_text(fp, text):
    if fp is None or fp.closed:
        return
    with _CRASH_LOCK:
        try:
            fp.write(text)
            fp.flush()
        except Exception:
            pass


def install_crash_blackbox(
    logs_dir=None,
    max_bytes=CRASH_LOG_MAX_BYTES,
    redirect_stderr=False,
    enable_fault=True,
    force=False,
):
    """启用 gateway_crash.log 轮转、faulthandler 与主/子线程未捕获异常黑匣子。"""
    target_dir = logs_dir or LOGS_DIR
    if not force and _CRASH_STATE["installed"] and _CRASH_STATE["logs_dir"] == target_dir:
        fp = _CRASH_STATE["fp"]
        if redirect_stderr and fp is not None and not fp.closed:
            sys.stderr = fp
        return dict(_CRASH_STATE)

    os.makedirs(target_dir, exist_ok=True)
    crash_path = os.path.join(target_dir, "gateway_crash.log")
    rotated = _rotate_crash_log_if_needed(crash_path, max_bytes=max_bytes)

    old_fp = _CRASH_STATE.get("fp")
    try:
        fp = open(crash_path, "a", encoding="utf-8", errors="replace", buffering=1)
    except OSError:
        fp = open(os.devnull, "w", encoding="utf-8")

    if redirect_stderr:
        sys.stderr = fp

    if enable_fault:
        try:
            faulthandler.enable(file=fp, all_threads=True)
        except Exception:
            pass

    def _crash_excepthook(exc_type, exc_value, exc_tb):
        if issubclass(exc_type, KeyboardInterrupt):
            _EXIT_STATE["reason"] = "signal:KeyboardInterrupt"
            if callable(_ORIG_EXCEPTHOOK):
                _ORIG_EXCEPTHOOK(exc_type, exc_value, exc_tb)
            return
        ts = time.strftime("%Y-%m-%d %H:%M:%S")
        _EXIT_STATE["reason"] = f"uncaught:{exc_type.__name__}"
        tb_txt = "".join(traceback.format_exception(exc_type, exc_value, exc_tb))
        _write_crash_text(fp, f"[{ts}] [UNCAUGHT-MAIN] {exc_type.__name__}: {exc_value}\n{tb_txt}")
        if callable(_ORIG_EXCEPTHOOK) and sys.stderr is not fp and sys.stderr is not None:
            _ORIG_EXCEPTHOOK(exc_type, exc_value, exc_tb)

    def _crash_threading_excepthook(args):
        if args.exc_type is not None and issubclass(args.exc_type, SystemExit):
            return
        ts = time.strftime("%Y-%m-%d %H:%M:%S")
        tname = getattr(getattr(args, "thread", None), "name", "unknown")
        exc_name = getattr(args.exc_type, "__name__", str(args.exc_type))
        tb_txt = "".join(traceback.format_exception(args.exc_type, args.exc_value, args.exc_traceback))
        _write_crash_text(fp, f"[{ts}] [UNCAUGHT-THREAD:{tname}] {exc_name}: {args.exc_value}\n{tb_txt}")
        if callable(_ORIG_THREADING_EXCEPTHOOK) and sys.stderr is not fp and sys.stderr is not None:
            _ORIG_THREADING_EXCEPTHOOK(args)

    sys.excepthook = _crash_excepthook
    if hasattr(threading, "excepthook"):
        threading.excepthook = _crash_threading_excepthook

    _CRASH_STATE.update({
        "installed": True,
        "logs_dir": target_dir,
        "fp": fp,
        "path": crash_path,
        "rotated": rotated,
    })
    if old_fp is not None and old_fp is not fp and old_fp not in (sys.stdout, sys.stderr):
        try:
            old_fp.close()
        except Exception:
            pass
    return dict(_CRASH_STATE)


def _write_exit_log_direct(logs_dir, reason):
    """直接追加 [EXIT] 记录到当日 8081_gateway_YYYYMMDD.log（不抢 LOG._lock 防信号死锁）。"""
    try:
        os.makedirs(logs_dir, exist_ok=True)
        day = time.strftime("%Y%m%d")
        ts = time.strftime("%Y-%m-%d %H:%M:%S")
        path = os.path.join(logs_dir, f"8081_gateway_{day}.log")
        line = f"[{ts}] [EXIT] reason={reason} pid={os.getpid()}\n"
        with open(path, "a", encoding="utf-8", errors="replace") as fp:
            fp.write(line)
            fp.flush()
    except Exception:
        pass


def _record_exit_once(reason=None, logs_dir=None):
    if _EXIT_STATE["logged"]:
        return False
    _EXIT_STATE["logged"] = True
    eff_reason = reason or _EXIT_STATE.get("reason") or "normal"
    _EXIT_STATE["reason"] = eff_reason
    _write_exit_log_direct(logs_dir or _EXIT_STATE.get("logs_dir") or LOGS_DIR, eff_reason)
    return True


def install_exit_hooks(logs_dir=None):
    """注册 atexit 与 SIGINT/SIGTERM（Windows 含 SIGBREAK）退出留痕，不改变原有退出码与清理。"""
    target_dir = logs_dir or LOGS_DIR
    if _EXIT_STATE["installed"] and _EXIT_STATE["logs_dir"] == target_dir:
        return
    _EXIT_STATE["installed"] = True
    _EXIT_STATE["logs_dir"] = target_dir
    _EXIT_STATE["logged"] = False
    _EXIT_STATE["reason"] = "normal"

    atexit.register(lambda: _record_exit_once(logs_dir=target_dir))

    sig_names = ["SIGINT", "SIGTERM"]
    if hasattr(signal, "SIGBREAK"):
        sig_names.append("SIGBREAK")

    for sname in sig_names:
        sig = getattr(signal, sname, None)
        if sig is None:
            continue
        try:
            prev = signal.getsignal(sig)
            _EXIT_STATE["orig_handlers"][sig] = prev

            def _make_handler(_sig, _sname, _prev):
                def _handler(signum, frame):
                    _record_exit_once(reason=f"signal:{_sname}", logs_dir=target_dir)
                    if callable(_prev):
                        _prev(signum, frame)
                        return
                    if _prev == signal.SIG_DFL:
                        signal.signal(_sig, signal.SIG_DFL)
                        os.kill(os.getpid(), _sig)
                return _handler

            signal.signal(sig, _make_handler(sig, sname, prev))
        except (ValueError, OSError):
            pass


if sys.platform == "win32":
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if _is_windowless_process():
        install_crash_blackbox(LOGS_DIR, redirect_stderr=True, enable_fault=True)
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        if sys.stderr is not None and not _is_windowless_process():
            sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

_LOCAL_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
LOCAL_HOSTS = {"127.0.0.1", "::1", "localhost", "::ffff:127.0.0.1"}

# ============================================================
#  1. 日志工具（单日单一文件累加）
# ============================================================
class DailyLogWriter:
    def __init__(self, log_dir=LOGS_DIR):
        self.log_dir = log_dir
        self._lock = threading.Lock()
        self._fps = {}

    def write_line(self, role, msg, echo=True):
        ts = time.strftime("%Y-%m-%d %H:%M:%S")
        line = f"[{ts}] {msg}"
        if echo:
            try:
                print(line, flush=True)
            except Exception:
                pass
        day = time.strftime("%Y%m%d")
        key = (role, day)
        with self._lock:
            fp = self._fps.get(key)
            if fp is None:
                for (r, d), old in list(self._fps.items()):
                    if d != day:
                        try:
                            old.close()
                        except Exception:
                            pass
                        self._fps.pop((r, d), None)
                os.makedirs(self.log_dir, exist_ok=True)
                fp = open(os.path.join(self.log_dir, f"8081_{role}_{day}.log"),
                          "a", encoding="utf-8", errors="replace")
                self._fps[key] = fp
            try:
                fp.write(line + "\n")
                fp.flush()
            except Exception:
                pass


LOG = DailyLogWriter()


def _env_pos_float(name, default):
    raw = os.environ.get(name, "").strip()
    if not raw:
        return float(default)
    try:
        v = float(raw)
        return v if v > 0 else float(default)
    except ValueError:
        return float(default)


def _client_sock_eof(sock):
    """非阻塞探测对端是否已关闭连接（FIN/RST）。"""
    if sock is None:
        return False
    try:
        r, _, _ = select.select([sock], [], [], 0)
        if not r:
            return False
        return len(sock.recv(1, socket.MSG_PEEK)) == 0
    except BlockingIOError:
        return False
    except (BrokenPipeError, ConnectionResetError, OSError, ValueError):
        return True


def _is_local_ip(ip):
    s = str(ip or "").strip().lower()
    return s in LOCAL_HOSTS or s.startswith("127.")


def _is_private_or_local_ip(ip):
    if _is_local_ip(ip):
        return True
    addr = _parse_valid_lan_ipv4(ip)
    return addr is not None and any(addr in net for net in _PRIV_IPV4_NETS)


def _split_host_port(host_hdr, default_port=80):
    s = str(host_hdr or "").strip()
    if not s:
        return "", default_port
    if s.startswith("["):
        end = s.find("]")
        if end < 0:
            return "", default_port
        host = s[1:end].lower()
        rest = s[end + 1:]
        if rest.startswith(":") and rest[1:].isdigit():
            return host, int(rest[1:])
        return host, default_port
    if s.count(":") == 1:
        h, p = s.split(":", 1)
        if p.isdigit():
            return h.lower(), int(p)
    return s.lower(), default_port


def _is_same_origin_url(url_str, host_hdr):
    raw = str(url_str or "").strip()
    if not raw or raw.lower() == "null":
        return False
    try:
        parsed = urlparse(raw)
    except Exception:
        return False
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return False
    def_port = 443 if parsed.scheme == "https" else 80
    req_host, req_port = _split_host_port(host_hdr, default_port=def_port)
    if not req_host:
        return False
    try:
        src_port = parsed.port if parsed.port is not None else def_port
    except ValueError:
        return False
    return parsed.hostname.lower() == req_host and src_port == req_port


_TUN_IPV4_NET = ipaddress.ip_network("198.18.0.0/15")
_PRIV_IPV4_NETS = (
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
)


def _parse_valid_lan_ipv4(raw_ip):
    """解析并校验有效 IPv4（先解包 ::ffff:），拒绝未指定/回环/链路本地/TUN 网段。"""
    s = str(raw_ip or "").strip()
    if not s:
        return None
    try:
        addr = ipaddress.ip_address(s)
    except ValueError:
        return None
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    if not isinstance(addr, ipaddress.IPv4Address):
        return None
    if (
        addr.is_unspecified
        or addr.is_loopback
        or addr.is_link_local
        or addr.is_multicast
        or addr.is_reserved
        or addr in _TUN_IPV4_NET
    ):
        return None
    return addr


def _ipv4_lan_rank(addr):
    for i, net in enumerate(_PRIV_IPV4_NETS):
        if addr in net:
            return i
    return len(_PRIV_IPV4_NETS)


def _extract_ip_tag(raw_ip, fallback_tag="local"):
    """从有效 IPv4（含 ::ffff: 映射）提取最后一段；无效/回环/链路本地/TUN 则回退 fallback_tag。"""
    addr = _parse_valid_lan_ipv4(raw_ip)
    if addr is not None:
        return str(addr).rsplit(".", 1)[1]
    fb = str(fallback_tag or "").strip()
    if not fb or fb == "0" or ":" in fb or ("." in fb and _parse_valid_lan_ipv4(fb) is None):
        return "local"
    return fb


def _detect_local_lan_ip(cfg_lan_ip=""):
    """探测本机首选局域网 IPv4（优先 config network.lan_ip），避开未指定/回环/链路本地/TUN 网段。"""
    cand_addr = _parse_valid_lan_ipv4(cfg_lan_ip)
    if cand_addr is not None:
        return str(cand_addr)
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.settimeout(0.2)
        try:
            s.connect(("8.8.8.8", 80))
            ip_addr = _parse_valid_lan_ipv4(s.getsockname()[0])
            if ip_addr is not None:
                return str(ip_addr)
        finally:
            s.close()
    except Exception:
        pass
    cands = []
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            a = _parse_valid_lan_ipv4(info[4][0])
            if a is not None and a not in cands:
                cands.append(a)
    except Exception:
        pass
    try:
        a = _parse_valid_lan_ipv4(socket.gethostbyname(socket.gethostname()))
        if a is not None and a not in cands:
            cands.append(a)
    except Exception:
        pass
    if cands:
        cands.sort(key=_ipv4_lan_rank)
        return str(cands[0])
    return ""


def _hdr_encode(value, safe="-_.~"):
    """出站请求头统一百分号编码：HTTP 头只能按 latin-1 传输，中文节点名/前端名由此不再触发编码异常。"""
    return quote(str(value or ""), safe=safe)


def _hdr_decode(value):
    """入站来源头解码，还原发送端编码前的原始名称，避免 %20%E... 噪音进入展示名与账本。"""
    return unquote(str(value or "").strip())


def _assert_latin1_headers(headers):
    """出站前自检：请求头只能按 latin-1 传输，发现未编码值直接点名，避免被兜底逻辑误报成对端不可达。"""
    bad = []
    for name, val in headers.items():
        try:
            str(val).encode("latin-1")
        except (UnicodeEncodeError, UnicodeDecodeError):
            bad.append(str(name))
    if bad:
        raise ValueError(f"出站请求头含未编码的非 ASCII 字符: {', '.join(sorted(bad))}")


def resolve_client_identity(raw_ip, base_name, origin_ip_hdr="", origin_client_hdr="",
                            local_ip="", local_ip_tag="local", is_mesh_verified=False,
                            origin_key_hdr="", origin_node_hdr="", transit_key="", key_display_name=None):
    """统一解析客户端来源 IP 末段与展示名 <ip_tag>-<tool_name>（防重复前缀与无效/TUN IP）。

    跨机来源头仅在集群验签通过后采信。展示名依次取：来源客户端名、来源 Key 在本机的规范名、
    来源 Key 特征码；三者皆空才回退到传输 Key 的名称。bill_key 是账本与队列的归属键，
    同样优先归属到来源前端，避免各前端跨机后被混进同一个传输 Key 的桶里。
    """
    o_ip = str(origin_ip_hdr or "").strip() if is_mesh_verified else ""
    o_cli = _hdr_decode(origin_client_hdr) if is_mesh_verified else ""
    o_key = _hdr_decode(origin_key_hdr) if is_mesh_verified else ""
    o_node = _hdr_decode(origin_node_hdr) if is_mesh_verified else ""
    via_mesh = bool(is_mesh_verified and (o_ip or o_cli or o_key))
    o_addr = _parse_valid_lan_ipv4(o_ip)
    r_addr = _parse_valid_lan_ipv4(raw_ip)
    l_addr = _parse_valid_lan_ipv4(local_ip)
    if o_addr is not None:
        eff_ip = str(o_addr)
    elif r_addr is not None:
        eff_ip = str(r_addr)
    elif l_addr is not None:
        eff_ip = str(l_addr)
    else:
        eff_ip = ""
    origin_ip_tag = _extract_ip_tag(eff_ip, fallback_tag=local_ip_tag)
    transit_name = str(base_name or "client").strip() or "client"
    transit_kid = str(transit_key or "").strip()
    tool_name = o_cli
    if not tool_name and o_key:
        local_name = ""
        if key_display_name:
            try:
                local_name = str(key_display_name(o_key) or "").strip()
            except Exception:
                local_name = ""
        tool_name = local_name or o_key
    if not tool_name:
        tool_name = transit_name
    bill_key = o_key or o_cli or transit_kid or transit_name
    prefix = f"{origin_ip_tag}-"
    client_label = tool_name if tool_name.startswith(prefix) else f"{prefix}{tool_name}"
    return {
        "client_label": client_label,
        "base_name": tool_name,
        "origin_ip": eff_ip,
        "origin_ip_tag": origin_ip_tag,
        "via_mesh": via_mesh,
        "origin_node": o_node,
        "bill_key": bill_key,
    }


def _atomic_write_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.tmp.{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


# ============================================================
#  2. 可选插件按需加载（缺失静默跳过）
# ============================================================
class PluginHost:
    def __init__(self, node_cfg, base_dir=BASE_DIR):
        self.cfg = (node_cfg or {}).get("plugins") or {}
        self.plugins_dir = os.path.join(base_dir, "plugins")
        self.zcode_probe = None
        self.zcode_translate_responses = None
        self.hermes_is_chat = None
        self.hermes_translate_system = None
        self.hermes_tools_zh = {}
        self.personal_memory = None
        self._load_all()

    def _load_all(self):
        if not os.path.isdir(self.plugins_dir):
            return
        if self.plugins_dir not in sys.path:
            sys.path.insert(0, self.plugins_dir)
        if self.cfg.get("zcode_zh_map"):
            try:
                import zcode_zh_map as zm
                self.zcode_probe = getattr(zm, "is_connectivity_probe", None)
                self.zcode_translate_responses = getattr(zm, "translate_responses_body", None)
            except Exception:
                pass
        if self.cfg.get("hermes_sys_zh_map"):
            try:
                import hermes_sys_zh_map as hm
                self.hermes_is_chat = getattr(hm, "is_hermes_chat_body", None)
                self.hermes_translate_system = getattr(hm, "translate_hermes_system_body", None)
            except Exception:
                pass
        if self.cfg.get("hermes_tools_zh"):
            p = os.path.join(self.plugins_dir, "hermes_tools_zh.json")
            if os.path.isfile(p):
                try:
                    with open(p, "r", encoding="utf-8") as f:
                        d = json.load(f)
                    if isinstance(d, dict):
                        self.hermes_tools_zh = d
                except Exception:
                    pass
        if self.cfg.get("personal_memory"):
            try:
                import personal_memory as pm
                self.personal_memory = pm
            except Exception:
                pass

    def apply_hermes_tools(self, body):
        if not self.hermes_tools_zh or not isinstance(body, dict):
            return
        tools = body.get("tools")
        if not isinstance(tools, list):
            return
        for t in tools:
            fn = t.get("function") if isinstance(t, dict) else None
            if not isinstance(fn, dict):
                continue
            entry = self.hermes_tools_zh.get(fn.get("name") or "")
            if isinstance(entry, dict) and isinstance(entry.get("description"), str):
                fn["description"] = entry["description"]

    def memory_context(self, query, max_chars=2000):
        if not self.personal_memory or not query:
            return ""
        try:
            if os.environ.get("GATEWAY_DYNAMIC_MEMORY") == "1":
                ctx = self.personal_memory.get_relevant_context(query, max_items=2)
            else:
                ctx = self.personal_memory.get_doctrines_text()
            return str(ctx)[:max_chars] if ctx else ""
        except Exception:
            return ""


# ============================================================
#  3. GPU 遥测、鉴权特征码与优先级
# ============================================================
class GPUTelemetry:
    def __init__(self, interval=2.5):
        self.interval = interval
        self._lock = threading.Lock()
        self._status = {
            "available": False, "name": "未探测",
            "vram_used_mb": 0, "vram_total_mb": 0,
            "gpu_util": 0, "temp_c": 0, "power_w": 0,
        }
        self._stop = threading.Event()
        self._thread = None

    def start(self):
        if self._thread is None:
            self._thread = threading.Thread(target=self._loop, daemon=True, name="gpu-telemetry")
            self._thread.start()

    def stop(self):
        self._stop.set()

    def _probe_once(self):
        try:
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            res = subprocess.run(
                ["nvidia-smi", "--query-gpu=name,memory.used,memory.total,utilization.gpu,temperature.gpu,power.draw",
                 "--format=csv,noheader,nounits"],
                capture_output=True, text=True, timeout=2.0, creationflags=flags,
            )
            if res.returncode == 0 and res.stdout.strip():
                parts = [p.strip() for p in res.stdout.strip().splitlines()[0].split(",")]
                if len(parts) >= 6:
                    def _n(x):
                        try:
                            return int(float(x))
                        except Exception:
                            return 0
                    with self._lock:
                        self._status = {
                            "available": True, "name": parts[0],
                            "vram_used_mb": _n(parts[1]), "vram_total_mb": _n(parts[2]),
                            "gpu_util": _n(parts[3]), "temp_c": _n(parts[4]), "power_w": _n(parts[5]),
                        }
        except Exception:
            pass

    def _loop(self):
        while not self._stop.is_set():
            self._probe_once()
            self._stop.wait(self.interval)

    def get_status(self):
        with self._lock:
            return dict(self._status)


class KeyManager:
    _UA_RULES = (
        (re.compile(r"(?<![a-z0-9])claude[-_\s]?(?:code|cli)(?![a-z0-9])", re.I), "ClaudeCode(UA)"),
        (re.compile(r"(?<![a-z0-9])claude[-_\s]?desktop(?![a-z0-9])|(?<![a-z0-9])claude(?:/|\s|$)", re.I), "Claude桌面(UA)"),
        (re.compile(r"(?<![a-z0-9])codex(?![a-z0-9])", re.I), "Codex(UA)"),
        (re.compile(r"(?<![a-z0-9])opencode(?![a-z0-9])", re.I), "OpenCode(UA)"),
        (re.compile(r"(?<![a-z0-9])hermes(?![a-z0-9])", re.I), "Hermes(UA)"),
        (re.compile(r"(?<![a-z0-9])(?:deepseek[-_\s]?harness|dsh)(?![a-z0-9])", re.I), "DSH(UA)"),
        (re.compile(r"(?<![a-z0-9])trae(?![a-z0-9])", re.I), "TRAE(UA)"),
        (re.compile(r"(?<![a-z0-9])zcode(?![a-z0-9])", re.I), "ZCode(UA)"),
        (re.compile(r"(?<![a-z0-9])qwen[-_\s]?code(?![a-z0-9])", re.I), "QwenCode(UA)"),
        (re.compile(r"(?<![a-z0-9])work[-_\s]?buddy(?![a-z0-9])", re.I), "WorkBuddy(UA)"),
        (re.compile(r"(?<![a-z0-9])cline(?![a-z0-9])", re.I), "Cline(UA)"),
        (re.compile(r"(?<![a-z0-9])cherry(?:[-_\s]?studio)?(?![a-z0-9])", re.I), "Cherry(UA)"),
    )

    def __init__(self, path=None):
        self.path = path or os.path.join(CONFIG_DIR, "keys.local.json")
        self._lock = threading.Lock()
        self._mtime = -1.0
        self._keys = {}
        self._rental_cfg = {
            "rental_enabled": True,
            "allow_raw_chat": False,
            "rpm_limit": 20,
            "max_tokens_cap": 2048,
            "paused_message": "当前算力未开放出租",
        }
        self.reload()

    def reload(self):
        try:
            mt = os.path.getmtime(self.path) if os.path.isfile(self.path) else -1.0
        except OSError:
            mt = -1.0
        with self._lock:
            if mt == self._mtime:
                return
            data = {}
            rental_cfg = {
                "rental_enabled": True,
                "allow_raw_chat": False,
                "rpm_limit": 20,
                "max_tokens_cap": 2048,
                "paused_message": "当前算力未开放出租",
            }
            if mt >= 0:
                try:
                    with open(self.path, "r", encoding="utf-8-sig") as f:
                        loaded = json.load(f)
                    if isinstance(loaded, dict):
                        raw_rent = loaded.get("_rental")
                        if isinstance(raw_rent, dict):
                            if "rental_enabled" in raw_rent:
                                rental_cfg["rental_enabled"] = bool(raw_rent.get("rental_enabled"))
                            if "allow_raw_chat" in raw_rent:
                                rental_cfg["allow_raw_chat"] = bool(raw_rent.get("allow_raw_chat"))
                            if raw_rent.get("rpm_limit") is not None:
                                try:
                                    rental_cfg["rpm_limit"] = max(0, int(raw_rent.get("rpm_limit")))
                                except (TypeError, ValueError):
                                    pass
                            if raw_rent.get("max_tokens_cap") is not None:
                                try:
                                    rental_cfg["max_tokens_cap"] = max(0, int(raw_rent.get("max_tokens_cap")))
                                except (TypeError, ValueError):
                                    pass
                            if raw_rent.get("paused_message"):
                                rental_cfg["paused_message"] = str(raw_rent.get("paused_message"))[:120]
                        for k, v in loaded.items():
                            if k in ("_comment", "_rental", "_rental_keys") or not isinstance(v, dict):
                                continue
                            data[k] = v
                        raw_rkeys = loaded.get("_rental_keys")
                        if isinstance(raw_rkeys, list):
                            for item in raw_rkeys:
                                if not isinstance(item, dict):
                                    continue
                                rk = str(item.get("key") or "").strip()
                                if not rk:
                                    continue
                                entry = dict(item)
                                entry.pop("key", None)
                                entry["channel"] = "rental"
                                entry.setdefault("priority", 2)
                                entry.setdefault("enabled", True)
                                entry.setdefault("name", f"租用:{entry.get('rental_id') or 'card'}")
                                data[rk] = entry
                except Exception:
                    pass
            self._keys = data
            self._rental_cfg = rental_cfg
            self._mtime = mt

    def get_rental_config(self):
        self.reload()
        with self._lock:
            return dict(self._rental_cfg)

    @classmethod
    def detect_client(cls, user_agent="", x_title="", referer="", session_hdr_name=""):
        probe = " ".join(s for s in (user_agent, x_title, referer) if s)
        for pat, label in cls._UA_RULES:
            if probe and pat.search(probe):
                return label
        if "opencode" in (session_hdr_name or "").lower():
            return "OpenCode(HDR)"
        if "claude" in (session_hdr_name or "").lower():
            return "ClaudeCode(HDR)"
        return ""

    def get_entry(self, key_id):
        self.reload()
        with self._lock:
            if key_id in self._keys:
                return dict(self._keys[key_id])
            low = str(key_id or "").lower()
            for k, v in self._keys.items():
                if k.lower() == low:
                    return dict(v)
        return None

    def get_quota(self, key_id, default_cny=1000.0, default_usd=150.0):
        cfg = self.get_entry(key_id) or {}
        q_cny = float(cfg.get("quota_cny", default_cny))
        if cfg.get("quota_usd") is not None:
            q_usd = float(cfg["quota_usd"])
        elif cfg.get("quota_cny") is not None:
            q_usd = round(q_cny * 0.15, 4)
        else:
            q_usd = float(default_usd)
        return round(max(0.0, q_cny), 4), round(max(0.0, q_usd), 4)

    def authenticate(self, headers, client_ip="", session_hdr_name=""):
        self.reload()
        token = (
            (headers.get("x-api-key") or "").strip()
            or (headers.get("api-key") or "").strip()
            or re.sub(r"^Bearer\s+", "", (headers.get("Authorization") or ""), flags=re.I).strip()
        )
        is_local = _is_local_ip(client_ip)
        ua_label = self.detect_client(
            headers.get("User-Agent", ""),
            headers.get("X-Title", ""),
            headers.get("HTTP-Referer", ""),
            session_hdr_name=session_hdr_name,
        )
        if not token:
            if is_local:
                return True, "local", ua_label or "本机默认通道"
            return False, "", "缺少 API Key（局域网访问需携带有效 Key）"
        entry = self.get_entry(token)
        if entry:
            if not entry.get("enabled", True):
                if str(entry.get("channel") or "").strip().lower() in ("rental", "local-game"):
                    return False, token[:32], "API Key 已停用"
            else:
                name = entry.get("name", token)
                if is_local and (entry.get("detect_ua") or token in ("local", "demo")) and ua_label:
                    name = ua_label
                return True, token, name
        if is_local:
            return True, token[:32], ua_label or token[:32]
        return False, token[:32], "API Key 无效或未启用"


_VALID_CHANNELS = ("self", "local-game", "rental")
_ALLOWED_RENTAL_BIZ = {
    "tetris-move": 180,
    "xiuxian-commentary": 160,
    "drama-outline": 600,
}
_TRUSTED_CHANNEL_RELAY_KEYS = {"admin", "v100-32g", "sk-strata", "local"}
_GAME_LABELS = {
    "xiuxian": "游戏·修仙",
    "tetris": "游戏·方块",
}


def _sanitize_sub_tag(raw, fallback=""):
    s = re.sub(r"[^a-zA-Z0-9_-]", "", str(raw or "").strip()).lower()[:32]
    return s or fallback


def format_channel_label(channel, sub_tag=""):
    if channel == "local-game":
        gid = sub_tag.split(":", 1)[1] if ":" in sub_tag else ""
        if gid in _GAME_LABELS:
            return _GAME_LABELS[gid]
        return f"游戏·{gid}" if gid and gid != "general" else "本地游戏"
    if channel == "rental":
        rid = sub_tag.split(":", 1)[1] if ":" in sub_tag else "default"
        return "算力租用" if rid in ("", "default") else f"租用·{rid}"
    return "自用"


def resolve_channel(key_id="", key_entry=None, headers=None, is_mesh_verified=False, client_ip=""):
    """解析请求业务通道，返回 (channel, sub_tag, display_label)。严格禁止 rental/local-game 越权提级到 self。"""
    headers = headers or {}
    entry = key_entry if isinstance(key_entry, dict) else {}
    entry_ch = str(entry.get("channel") or "").strip().lower()
    hdr_ch = str(headers.get("X-Client-Channel") or "").strip().lower()
    hdr_game = _sanitize_sub_tag(headers.get("X-Game-Id"))
    hdr_rent = _sanitize_sub_tag(headers.get("X-Rental-Id"))

    if entry_ch == "rental":
        rid = hdr_rent or _sanitize_sub_tag(entry.get("rental_id"), "default")
        sub = f"rental:{rid}"
        return "rental", sub, format_channel_label("rental", sub)

    if entry_ch == "local-game":
        gid = hdr_game or _sanitize_sub_tag(entry.get("game_id"), "general")
        sub = f"local-game:{gid}"
        return "local-game", sub, format_channel_label("local-game", sub)

    can_trust_hdr = (
        bool(is_mesh_verified)
        or str(key_id or "").lower() in _TRUSTED_CHANNEL_RELAY_KEYS
        or _is_local_ip(client_ip)
    )
    if can_trust_hdr:
        if hdr_ch == "rental":
            rid = hdr_rent or "default"
            sub = f"rental:{rid}"
            return "rental", sub, format_channel_label("rental", sub)
        if hdr_ch in ("local-game", "game") or (hdr_game and hdr_ch != "self"):
            gid = hdr_game or "general"
            sub = f"local-game:{gid}"
            return "local-game", sub, format_channel_label("local-game", sub)

    return "self", "self", "自用"


def resolve_priority(key_id="", headers=None, model_name="", key_manager=None, virtual_profiles=None, channel=""):
    ch = str(channel or "").strip().lower()
    if ch == "rental":
        return 2
    if ch == "local-game":
        if key_manager is not None:
            entry = key_manager.get_entry(key_id)
            if entry and isinstance(entry.get("priority"), int) and not isinstance(entry.get("priority"), bool):
                if entry["priority"] in (1, 2):
                    return int(entry["priority"])
        return 1
    headers = headers or {}
    hdr = str(headers.get("x-priority") or "").strip().lower()
    if hdr in ("high", "p0", "0"):
        return 0
    if hdr in ("low", "p2", "2", "batch", "bg"):
        return 2
    if hdr in ("normal", "medium", "p1", "1"):
        return 1
    m_low = str(model_name or "").strip().lower()
    vp = (virtual_profiles or {}).get(m_low)
    if isinstance(vp, dict) and vp.get("priority_hint") in (0, 1, 2):
        return int(vp["priority_hint"])
    if key_manager is not None:
        entry = key_manager.get_entry(key_id)
        if entry and isinstance(entry.get("priority"), int) and not isinstance(entry.get("priority"), bool):
            if entry["priority"] in (0, 1, 2):
                return int(entry["priority"])
    for part in os.environ.get("STRATA_PRIORITY_MAP", "").split(","):
        if ":" not in part:
            continue
        k, v = part.rsplit(":", 1)
        if k.strip().lower() == str(key_id or "").strip().lower():
            try:
                return max(0, min(2, int(v.strip())))
            except ValueError:
                pass
    return 1


# ============================================================
#  4. 计费与纯净速度持久化追踪器（5s 防抖 + 原子落盘）
# ============================================================
PRICING_TABLE = {
    "peak": {
        "in_hit_m": 0.04, "in_miss_m": 2.00, "out_m": 8.00, "image_each": 0.0015,
        "in_hit_m_usd": 0.006, "in_miss_m_usd": 0.30, "out_m_usd": 1.20, "image_each_usd": 0.0002,
    },
    "offpeak": {
        "in_hit_m": 0.02, "in_miss_m": 1.00, "out_m": 4.00, "image_each": 0.00075,
        "in_hit_m_usd": 0.003, "in_miss_m_usd": 0.15, "out_m_usd": 0.60, "image_each_usd": 0.0001,
    },
}


class SlidingWindowRateLimiter:
    """线程安全的 60s 滑动窗口限流器（按 Key / 租户桶隔离）。"""

    def __init__(self, window_s=60.0):
        self.window_s = float(window_s)
        self._lock = threading.Lock()
        self._hits = {}

    def allow(self, bucket_key, limit):
        lim = int(limit or 0)
        if lim <= 0:
            return True, 0
        now = time.monotonic()
        cutoff = now - self.window_s
        with self._lock:
            dq = self._hits.get(bucket_key)
            if dq is None:
                dq = collections.deque()
                self._hits[bucket_key] = dq
            while dq and dq[0] <= cutoff:
                dq.popleft()
            if len(dq) >= lim:
                retry = max(1, int(round(self.window_s - (now - dq[0]))))
                return False, retry
            dq.append(now)
            return True, 0


def _empty_channel_bucket():
    return {
        "calls": 0,
        "calls_ok": 0,
        "calls_failed": 0,
        "calls_rate_limited": 0,
        "calls_rejected": 0,
        "prompt_tokens": 0,
        "cached_tokens": 0,
        "completion_tokens": 0,
        "total_tokens": 0,
        "latency_ms_sum": 0,
        "cost_cny": 0.0,
        "cost_usd": 0.0,
    }


def _add_channel_stats(dst, status, p_tok, c_tok, cac_tok, latency_ms, cost_cny, cost_usd):
    dst["calls"] = int(dst.get("calls") or 0) + 1
    if status == "ok":
        dst["calls_ok"] = int(dst.get("calls_ok") or 0) + 1
    elif status == "rate_limited":
        dst["calls_rate_limited"] = int(dst.get("calls_rate_limited") or 0) + 1
    elif status == "paused":
        dst["calls_rejected"] = int(dst.get("calls_rejected") or 0) + 1
    else:
        dst["calls_failed"] = int(dst.get("calls_failed") or 0) + 1
    pt = max(0, int(p_tok or 0))
    ct = max(0, int(c_tok or 0))
    cac = max(0, min(int(cac_tok or 0), pt))
    dst["prompt_tokens"] = int(dst.get("prompt_tokens") or 0) + pt
    dst["cached_tokens"] = int(dst.get("cached_tokens") or 0) + cac
    dst["completion_tokens"] = int(dst.get("completion_tokens") or 0) + ct
    dst["total_tokens"] = int(dst.get("total_tokens") or 0) + pt + ct
    dst["latency_ms_sum"] = int(dst.get("latency_ms_sum") or 0) + max(0, int(latency_ms or 0))
    dst["cost_cny"] = round(float(dst.get("cost_cny") or 0.0) + float(cost_cny or 0.0), 6)
    dst["cost_usd"] = round(float(dst.get("cost_usd") or 0.0) + float(cost_usd or 0.0), 6)


def _merge_channel_stats(dst, src):
    for k in ("calls", "calls_ok", "calls_failed", "calls_rate_limited", "calls_rejected",
              "prompt_tokens", "cached_tokens", "completion_tokens", "total_tokens", "latency_ms_sum"):
        dst[k] = int(dst.get(k) or 0) + int(src.get(k) or 0)
    for k in ("cost_cny", "cost_usd"):
        dst[k] = round(float(dst.get(k) or 0.0) + float(src.get(k) or 0.0), 6)


class ChannelBillingTracker:
    """按业务通道（self / local-game / rental）及其子标签独立记账，5s 防抖 + 原子落盘。"""

    def __init__(self, path=None, flush_s=5.0):
        self.path = path or os.path.join(RUNTIME_DIR, "channel_billing_stats.json")
        self.flush_s = float(flush_s)
        self._lock = threading.Lock()
        self._dirty = False
        self._last_write = 0.0
        self._data = self._load()
        atexit.register(lambda: self.flush(force=True))

    def _load(self):
        if os.path.isfile(self.path):
            try:
                with open(self.path, "r", encoding="utf-8-sig") as f:
                    d = json.load(f)
                if isinstance(d, dict):
                    return d
            except Exception:
                pass
        return {}

    def record_outcome(self, channel="self", sub_tag="self", status="ok",
                       prompt_tok=0, completion_tok=0, cached_tok=0,
                       latency_ms=0, cost_cny=0.0, cost_usd=0.0):
        ch = channel if channel in _VALID_CHANNELS else "self"
        sub = str(sub_tag or ch)
        day = time.strftime("%Y-%m-%d")
        with self._lock:
            day_map = self._data.setdefault(day, {})
            ch_rec = day_map.get(ch)
            if not isinstance(ch_rec, dict):
                ch_rec = _empty_channel_bucket()
                ch_rec["sub_tags"] = {}
                day_map[ch] = ch_rec
            _add_channel_stats(ch_rec, status, prompt_tok, completion_tok, cached_tok, latency_ms, cost_cny, cost_usd)
            if sub and sub != ch:
                subs = ch_rec.setdefault("sub_tags", {})
                sub_rec = subs.get(sub)
                if not isinstance(sub_rec, dict):
                    sub_rec = _empty_channel_bucket()
                    subs[sub] = sub_rec
                _add_channel_stats(sub_rec, status, prompt_tok, completion_tok, cached_tok, latency_ms, cost_cny, cost_usd)
            self._dirty = True
            self._flush_locked(force=False)

    def _flush_locked(self, force=False):
        if not self._dirty:
            return
        now = time.monotonic()
        if not force and (now - self._last_write) < self.flush_s:
            return
        try:
            _atomic_write_json(self.path, self._data)
            self._dirty = False
            self._last_write = now
        except Exception:
            pass

    def flush(self, force=False):
        with self._lock:
            self._flush_locked(force=force)

    @staticmethod
    def _finalize_scope(scope_map):
        out = {}
        tot_tok = 0
        for ch in _VALID_CHANNELS:
            raw = scope_map.get(ch) or {}
            b = _empty_channel_bucket()
            _merge_channel_stats(b, raw)
            b["total_tokens"] = int(b["prompt_tokens"]) + int(b["completion_tokens"])
            tot_tok += b["total_tokens"]
            ok_n = int(b["calls_ok"])
            b["avg_latency_ms"] = round(b["latency_ms_sum"] / ok_n, 1) if ok_n > 0 else 0.0
            subs_out = {}
            raw_subs = raw.get("sub_tags") if isinstance(raw.get("sub_tags"), dict) else {}
            for sk, sv in raw_subs.items():
                if not isinstance(sv, dict):
                    continue
                sb = _empty_channel_bucket()
                _merge_channel_stats(sb, sv)
                sb["total_tokens"] = int(sb["prompt_tokens"]) + int(sb["completion_tokens"])
                s_ok = int(sb["calls_ok"])
                sb["avg_latency_ms"] = round(sb["latency_ms_sum"] / s_ok, 1) if s_ok > 0 else 0.0
                sb["label"] = format_channel_label(ch, sk)
                subs_out[sk] = sb
            b["sub_tags"] = subs_out
            out[ch] = b
        for ch in _VALID_CHANNELS:
            out[ch]["token_share_pct"] = round(out[ch]["total_tokens"] * 100.0 / tot_tok, 1) if tot_tok > 0 else 0.0
        return out

    def summary(self, today=None):
        eff_today = today or time.strftime("%Y-%m-%d")
        with self._lock:
            snap = copy.deepcopy(self._data)
        today_raw = snap.get(eff_today) if isinstance(snap.get(eff_today), dict) else {}
        all_raw = {}
        for day, day_map in snap.items():
            if not re.match(r"^\d{4}-\d{2}-\d{2}$", str(day)) or not isinstance(day_map, dict):
                continue
            for ch in _VALID_CHANNELS:
                src = day_map.get(ch)
                if not isinstance(src, dict):
                    continue
                dst = all_raw.setdefault(ch, dict(_empty_channel_bucket(), sub_tags={}))
                _merge_channel_stats(dst, src)
                raw_subs = src.get("sub_tags") if isinstance(src.get("sub_tags"), dict) else {}
                dst_subs = dst.setdefault("sub_tags", {})
                for sk, sv in raw_subs.items():
                    if not isinstance(sv, dict):
                        continue
                    sd = dst_subs.setdefault(sk, _empty_channel_bucket())
                    _merge_channel_stats(sd, sv)
        return {
            "today": self._finalize_scope(today_raw),
            "all_time": self._finalize_scope(all_raw),
        }


class BillingTracker:
    def __init__(self, path=None, billing_cfg=None, flush_s=5.0):
        self.path = path or os.path.join(RUNTIME_DIR, "billing_stats.json")
        bcfg = billing_cfg or {}
        self.standard = str(bcfg.get("standard") or "DeepSeek-V4.1-Flash")
        self.tier_mode = str(os.environ.get("STRATA_BILL_TIER") or bcfg.get("tier_mode") or "auto").lower()
        self.default_quota_cny = float(os.environ.get("STRATA_QUOTA_CNY") or bcfg.get("quota_cny", 1000.0))
        self.default_quota_usd = float(os.environ.get("STRATA_QUOTA_USD") or bcfg.get("quota_usd", 150.0))
        self.flush_s = float(flush_s)
        self._lock = threading.Lock()
        self._dirty = False
        self._last_write = 0.0
        self._data = self._load()
        atexit.register(lambda: self.flush(force=True))

    def _load(self):
        if os.path.isfile(self.path):
            try:
                with open(self.path, "r", encoding="utf-8-sig") as f:
                    d = json.load(f)
                if isinstance(d, dict):
                    return d
            except Exception:
                pass
        return {}

    def current_pricing(self, now=None):
        if self.tier_mode == "peak":
            return "peak", PRICING_TABLE["peak"]
        if self.tier_mode == "offpeak":
            return "offpeak", PRICING_TABLE["offpeak"]
        dt = now or datetime.datetime.now()
        tier = "offpeak" if (2 <= dt.hour < 8) else "peak"
        return tier, PRICING_TABLE[tier]

    def pricing_meta(self, now=None):
        tier, r = self.current_pricing(now)
        return tier, {
            "standard": self.standard,
            "tier": tier,
            "pricing_cny_per_1m": {
                "input_cache_hit": r["in_hit_m"], "input_cache_miss": r["in_miss_m"],
                "output": r["out_m"], "image_each": r["image_each"],
            },
            "pricing_usd_per_1m": {
                "input_cache_hit": r["in_hit_m_usd"], "input_cache_miss": r["in_miss_m_usd"],
                "output": r["out_m_usd"], "image_each": r["image_each_usd"],
            },
        }

    def calc_cost(self, prompt_tok, completion_tok, cached_tok=0, images=0, now=None):
        pt = max(0, int(prompt_tok or 0))
        ct = max(0, int(completion_tok or 0))
        cac = max(0, min(int(cached_tok or 0), pt))
        miss = max(0, pt - cac)
        img = max(0, int(images or 0))
        tier, r = self.current_pricing(now)
        cny = (miss / 1e6) * r["in_miss_m"] + (cac / 1e6) * r["in_hit_m"] + (ct / 1e6) * r["out_m"] + img * r["image_each"]
        usd = (miss / 1e6) * r["in_miss_m_usd"] + (cac / 1e6) * r["in_hit_m_usd"] + (ct / 1e6) * r["out_m_usd"] + img * r["image_each_usd"]
        return {
            "standard": self.standard, "tier": tier,
            "prompt_tokens": pt, "cached_tokens": cac, "miss_tokens": miss, "completion_tokens": ct,
            "cost_cny": round(cny, 6), "cost_usd": round(usd, 6),
        }

    def record(self, key_id, key_name, prompt_tok, completion_tok, cached_tok=0, images=0, bucket_key=None, origin_ip_tag=""):
        info = self.calc_cost(prompt_tok, completion_tok, cached_tok=cached_tok, images=images)
        day = time.strftime("%Y-%m-%d")
        eff_bucket = str(bucket_key or key_id)
        with self._lock:
            bucket = self._data.setdefault(day, {})
            rec = bucket.setdefault(eff_bucket, {
                "key_id": key_id,
                "name": key_name or key_id, "calls": 0,
                "prompt_tokens": 0, "cached_tokens": 0, "completion_tokens": 0,
                "cost_cny": 0.0, "cost_usd": 0.0,
            })
            rec["key_id"] = key_id
            if origin_ip_tag:
                rec["origin_ip_tag"] = origin_ip_tag
            if key_name:
                rec["name"] = key_name
            rec["calls"] = int(rec.get("calls") or 0) + 1
            rec["prompt_tokens"] = int(rec.get("prompt_tokens") or 0) + info["prompt_tokens"]
            rec["cached_tokens"] = int(rec.get("cached_tokens") or 0) + info["cached_tokens"]
            rec["completion_tokens"] = int(rec.get("completion_tokens") or 0) + info["completion_tokens"]
            rec["cost_cny"] = round(float(rec.get("cost_cny") or 0.0) + info["cost_cny"], 6)
            rec["cost_usd"] = round(float(rec.get("cost_usd") or 0.0) + info["cost_usd"], 6)
            self._dirty = True
            self._flush_locked(force=False)
        return info

    def _flush_locked(self, force=False):
        if not self._dirty:
            return
        now = time.monotonic()
        if not force and (now - self._last_write) < self.flush_s:
            return
        try:
            _atomic_write_json(self.path, self._data)
            self._dirty = False
            self._last_write = now
        except Exception:
            pass

    def flush(self, force=False):
        with self._lock:
            self._flush_locked(force=force)

    def snapshot_all(self):
        with self._lock:
            return copy.deepcopy(self._data)

    def summary(self, key_id=None, start_date=None, end_date=None):
        snap = self.snapshot_all()
        calls = pt = cac = ct = 0
        cny = usd = 0.0
        daily = []
        for day in sorted(snap.keys()):
            if not re.match(r"^\d{4}-\d{2}-\d{2}$", str(day)):
                continue
            if start_date and day < start_date:
                continue
            if end_date and day > end_date:
                continue
            entries = snap.get(day)
            if not isinstance(entries, dict):
                continue
            d_cny = d_usd = 0.0
            for kid, rec in entries.items():
                if not isinstance(rec, dict):
                    continue
                if key_id and kid != key_id and rec.get("key_id") != key_id:
                    continue
                rc = float(rec.get("cost_cny") or 0.0)
                ru = float(rec["cost_usd"]) if rec.get("cost_usd") is not None else round(rc * 0.15, 6)
                calls += int(rec.get("calls") or 0)
                pt += int(rec.get("prompt_tokens") or 0)
                cac += int(rec.get("cached_tokens") or 0)
                ct += int(rec.get("completion_tokens") or 0)
                cny += rc
                usd += ru
                d_cny += rc
                d_usd += ru
            if d_cny > 0 or d_usd > 0:
                try:
                    ts = int(datetime.datetime.strptime(day, "%Y-%m-%d").timestamp())
                except Exception:
                    ts = 0
                daily.append({
                    "date": day, "timestamp": ts,
                    "cost_cny": round(d_cny, 6), "cost_usd": round(d_usd, 6),
                    "line_items": [{"name": self.standard, "cost": round(d_usd * 100.0, 4)}],
                })
        return {
            "calls": calls, "prompt_tokens": pt, "cached_tokens": cac,
            "completion_tokens": ct, "cost_cny": round(cny, 6), "cost_usd": round(usd, 6),
            "daily_costs": daily,
        }


class AutoCountsTracker:
    """8 档自适应命中计数按日落盘器（5s 防抖 + 原子写 + 跨 0 点自动切日）。"""

    def __init__(self, path=None, flush_s=5.0):
        self.path = path or os.path.join(RUNTIME_DIR, "auto_counts.json")
        self.flush_s = float(flush_s)
        self._lock = threading.Lock()
        self._dirty = False
        self._last_write = 0.0
        self._day = time.strftime("%Y-%m-%d")
        self._counts = self._load_today(self._day)
        atexit.register(lambda: self.flush(force=True))

    def _load_today(self, day):
        if os.path.isfile(self.path):
            try:
                with open(self.path, "r", encoding="utf-8-sig") as f:
                    d = json.load(f)
                if isinstance(d, dict) and d.get("date") == day and isinstance(d.get("counts"), dict):
                    out = {}
                    for k, v in d["counts"].items():
                        iv = int(v or 0)
                        if iv > 0:
                            out[str(k)] = iv
                    return out
            except Exception:
                pass
        return {}

    def _roll_day_locked(self):
        today = time.strftime("%Y-%m-%d")
        if today != self._day:
            self._day = today
            self._counts = {}
            self._dirty = True

    def increment(self, tier_key):
        k = str(tier_key or "").strip()
        if not k:
            return
        with self._lock:
            self._roll_day_locked()
            self._counts[k] = self._counts.get(k, 0) + 1
            self._dirty = True
            self._flush_locked(force=False)

    def snapshot(self):
        with self._lock:
            self._roll_day_locked()
            return dict(self._counts)

    def _flush_locked(self, force=False):
        if not self._dirty:
            return
        now = time.monotonic()
        if not force and (now - self._last_write) < self.flush_s:
            return
        try:
            _atomic_write_json(self.path, {"date": self._day, "counts": self._counts})
            self._dirty = False
            self._last_write = now
        except Exception:
            pass

    def flush(self, force=False):
        with self._lock:
            self._flush_locked(force=force)


class SpeedTracker:
    BURST_IDLE_RESET_S = 300.0
    BURST_MAX_SAMPLES = 20
    MIN_PREFILL_TOKENS = 64
    MIN_PREFILL_MS = 50.0
    MIN_DECODE_TOKENS = 16
    MIN_DECODE_MS = 100.0
    MAX_PREFILL_TPS = 25000.0
    MAX_DECODE_TPS = 800.0

    def __init__(self, path=None, flush_s=5.0, keep_days=30,
                 burst_idle_s=BURST_IDLE_RESET_S, burst_max_samples=BURST_MAX_SAMPLES):
        self.path = path or os.path.join(RUNTIME_DIR, "speed_stats.json")
        self.flush_s = float(flush_s)
        self.keep_days = int(keep_days)
        self.burst_idle_s = float(burst_idle_s)
        self.burst_max_samples = max(1, int(burst_max_samples))
        self._lock = threading.Lock()
        self._dirty = False
        self._last_write = 0.0
        self._data = self._load()
        if self._sanitize_all_locked():
            self._dirty = True
            self._flush_locked(force=True)
        atexit.register(lambda: self.flush(force=True))

    def _load(self):
        if os.path.isfile(self.path):
            try:
                with open(self.path, "r", encoding="utf-8-sig") as f:
                    d = json.load(f)
                if isinstance(d, dict):
                    return d
            except Exception:
                pass
        return {}

    @staticmethod
    def _empty_bucket():
        return {"samples": 0, "tokens": 0, "sec": 0.0, "max_tps": 0.0, "max_at": "", "last_tps": 0.0}

    @staticmethod
    def _empty_burst(model=""):
        return {"model": str(model or ""), "started_ts": 0.0, "last_ts": 0.0, "prefill": [], "decode": []}

    @classmethod
    def _valid_sample(cls, name, tok, sec):
        try:
            tok_i = int(tok or 0)
            sec_f = float(sec or 0.0)
        except (TypeError, ValueError):
            return None
        if tok_i <= 0 or sec_f <= 0:
            return None
        ms = sec_f * 1000.0
        if name == "prefill":
            if tok_i < cls.MIN_PREFILL_TOKENS or ms < cls.MIN_PREFILL_MS:
                return None
            cap = cls.MAX_PREFILL_TPS
        else:
            if tok_i < cls.MIN_DECODE_TOKENS or ms < cls.MIN_DECODE_MS:
                return None
            cap = cls.MAX_DECODE_TPS
        tps = tok_i / sec_f
        if not (0.0 < tps <= cap):
            return None
        return tok_i, round(sec_f, 4), round(tps, 1)

    def _sanitize_all_locked(self):
        changed = False
        # 清洗历史日桶中由 0.05s 除零/突发造成的脏峰值（如 1480.0、1420.0、40960.0）
        for key, day_obj in list(self._data.items()):
            if not re.match(r"^\d{4}-\d{2}-\d{2}$", str(key)) or not isinstance(day_obj, dict):
                continue
            for name, cap in (("decode", self.MAX_DECODE_TPS), ("prefill", self.MAX_PREFILL_TPS)):
                b = day_obj.get(name)
                if not isinstance(b, dict):
                    continue
                mx = float(b.get("max_tps") or 0.0)
                if mx > cap:
                    b["max_tps"] = 0.0
                    b["max_at"] = ""
                    changed = True
                lt = float(b.get("last_tps") or 0.0)
                if lt > cap:
                    b["last_tps"] = 0.0
                    changed = True
        burst = self._data.get("_burst")
        if not isinstance(burst, dict):
            self._data["_burst"] = self._empty_burst()
            return True
        clean = self._empty_burst(burst.get("model") or "")
        latest_ts = 0.0
        earliest_ts = 0.0
        for name in ("prefill", "decode"):
            raw_list = burst.get(name)
            if not isinstance(raw_list, list):
                if raw_list is not None:
                    changed = True
                continue
            kept = []
            for item in raw_list:
                if not isinstance(item, dict):
                    changed = True
                    continue
                v = self._valid_sample(name, item.get("tokens"), item.get("sec"))
                if v is None:
                    changed = True
                    continue
                tok_i, sec_f, tps = v
                ts = float(item.get("ts") or 0.0)
                hms = str(item.get("hms") or "")
                kept.append({"ts": round(ts, 3), "hms": hms, "tokens": tok_i, "sec": sec_f, "tps": tps})
            if len(kept) > self.burst_max_samples:
                kept = kept[-self.burst_max_samples:]
                changed = True
            clean[name] = kept
            for item in kept:
                if item["ts"] > 0:
                    latest_ts = max(latest_ts, item["ts"])
                    earliest_ts = item["ts"] if earliest_ts <= 0 else min(earliest_ts, item["ts"])
        if len(clean["prefill"]) != len(burst.get("prefill") or []) or len(clean["decode"]) != len(burst.get("decode") or []):
            changed = True
        clean["started_ts"] = round(earliest_ts or float(burst.get("started_ts") or 0.0), 3) if (clean["prefill"] or clean["decode"]) else 0.0
        clean["last_ts"] = round(latest_ts or float(burst.get("last_ts") or 0.0), 3) if (clean["prefill"] or clean["decode"]) else 0.0
        if clean != burst:
            self._data["_burst"] = clean
            changed = True
        return changed

    def record(self, decode_tps=None, decode_tok=0, decode_sec=0.0,
               prefill_tps=None, prefill_tok=0, prefill_sec=0.0,
               model="", now_ts=None):
        ts = time.time() if now_ts is None else float(now_ts)
        lt = time.localtime(ts)
        day = time.strftime("%Y-%m-%d", lt)
        hms = time.strftime("%H:%M:%S", lt)
        valid_pairs = []
        for name, tok, sec in (
            ("decode", decode_tok, decode_sec),
            ("prefill", prefill_tok, prefill_sec),
        ):
            v = self._valid_sample(name, tok, sec)
            if v is not None:
                valid_pairs.append((name, v[0], v[1], v[2]))
        if not valid_pairs:
            return {"recorded": [], "burst_reset": False}
        eff_model = str(model or "").strip()
        burst_reset = False
        with self._lock:
            d = self._data.setdefault(day, {"decode": self._empty_bucket(), "prefill": self._empty_bucket()})
            burst = self._data.get("_burst")
            if not isinstance(burst, dict):
                burst = self._empty_burst(eff_model)
                self._data["_burst"] = burst
            prev_model = str(burst.get("model") or "").strip()
            last_ts = float(burst.get("last_ts") or 0.0)
            if (eff_model and prev_model and eff_model != prev_model) or (last_ts > 0 and (ts - last_ts) > self.burst_idle_s):
                burst = self._empty_burst(eff_model or prev_model)
                self._data["_burst"] = burst
                burst_reset = True
            if eff_model:
                burst["model"] = eff_model
            if not float(burst.get("started_ts") or 0.0):
                burst["started_ts"] = round(ts, 3)
            burst["last_ts"] = round(ts, 3)
            for name, tok_i, sec_f, tps in valid_pairs:
                b = d.setdefault(name, self._empty_bucket())
                b["samples"] = int(b.get("samples") or 0) + 1
                b["tokens"] = int(b.get("tokens") or 0) + tok_i
                b["sec"] = round(float(b.get("sec") or 0.0) + sec_f, 4)
                b["last_tps"] = tps
                if tps > float(b.get("max_tps") or 0.0):
                    b["max_tps"] = tps
                    b["max_at"] = hms
                blist = burst.setdefault(name, [])
                blist.append({"ts": round(ts, 3), "hms": hms, "tokens": tok_i, "sec": sec_f, "tps": tps})
                if len(blist) > self.burst_max_samples:
                    burst[name] = blist[-self.burst_max_samples:]
            days = sorted(k for k in self._data if re.match(r"^\d{4}-\d{2}-\d{2}$", str(k)))
            for old in days[:-self.keep_days]:
                self._data.pop(old, None)
            self._dirty = True
            self._flush_locked(force=False)
        return {"recorded": [p[0] for p in valid_pairs], "burst_reset": burst_reset}

    def _flush_locked(self, force=False):
        if not self._dirty:
            return
        now = time.monotonic()
        if not force and (now - self._last_write) < self.flush_s:
            return
        try:
            _atomic_write_json(self.path, self._data)
            self._dirty = False
            self._last_write = now
        except Exception:
            pass

    def flush(self, force=False):
        with self._lock:
            self._flush_locked(force=force)

    @staticmethod
    def _fmt_bucket(b):
        if not isinstance(b, dict) or not int(b.get("samples") or 0):
            return {"avg": None, "max": None, "max_at": "", "last": None, "samples": 0, "tokens": 0, "sec": 0.0}
        tok = int(b.get("tokens") or 0)
        sec = float(b.get("sec") or 0.0)
        avg = round(tok / sec, 1) if sec > 0 else None
        mx = float(b.get("max_tps") or 0.0)
        lt = float(b.get("last_tps") or 0.0)
        return {
            "avg": avg,
            "max": round(mx, 1) if mx > 0 else None,
            "max_at": b.get("max_at", "") if mx > 0 else "",
            "last": round(lt, 1) if lt > 0 else None,
            "samples": int(b.get("samples") or 0),
            "tokens": tok,
            "sec": round(sec, 4),
        }

    @staticmethod
    def _fmt_burst_list(items):
        if not isinstance(items, list) or not items:
            return {"avg": None, "max": None, "max_at": "", "last": None, "samples": 0, "tokens": 0, "sec": 0.0}
        tok = sum(int(x.get("tokens") or 0) for x in items)
        sec = sum(float(x.get("sec") or 0.0) for x in items)
        best = max(items, key=lambda x: float(x.get("tps") or 0.0))
        last = items[-1]
        return {
            "avg": round(tok / sec, 1) if sec > 0 else None,
            "max": round(float(best.get("tps") or 0.0), 1),
            "max_at": str(best.get("hms") or ""),
            "last": round(float(last.get("tps") or 0.0), 1),
            "samples": len(items),
            "tokens": tok,
            "sec": round(sec, 4),
        }

    def summary(self, day=None, model="", now_ts=None):
        now = time.time() if now_ts is None else float(now_ts)
        dkey = day or time.strftime("%Y-%m-%d", time.localtime(now))
        eff_model = str(model or "").strip()
        with self._lock:
            d = copy.deepcopy(self._data.get(dkey) or {})
            raw_burst = copy.deepcopy(self._data.get("_burst") or self._empty_burst())
        b_model = str(raw_burst.get("model") or "").strip()
        model_mismatch = bool(eff_model and b_model and eff_model != b_model)
        burst = self._empty_burst(eff_model) if model_mismatch else raw_burst
        pre = self._fmt_burst_list(burst.get("prefill"))
        dec = self._fmt_burst_list(burst.get("decode"))
        t_pre = self._fmt_bucket(d.get("prefill"))
        t_dec = self._fmt_bucket(d.get("decode"))
        all_ts = [float(x.get("ts") or 0.0) for x in (burst.get("prefill") or []) + (burst.get("decode") or []) if float(x.get("ts") or 0.0) > 0]
        started_ts = min(all_ts) if all_ts else 0.0
        last_ts = max(all_ts) if all_ts else 0.0
        idle_s = round(max(0.0, now - last_ts), 1) if last_ts > 0 else None
        span_s = round(max(0.0, last_ts - started_ts), 1) if (started_ts > 0 and last_ts > 0) else 0.0
        return {
            "day": dkey,
            "model": eff_model or b_model,
            "window_mode": "burst",
            "window_timeout_s": int(self.burst_idle_s),
            "window_max_samples": self.burst_max_samples,
            "burst_active": bool(last_ts > 0 and (now - last_ts) <= self.burst_idle_s),
            "burst_idle_s": idle_s,
            "burst_span_s": span_s,
            "burst_started_at": time.strftime("%H:%M:%S", time.localtime(started_ts)) if started_ts > 0 else "",
            "burst_last_at": time.strftime("%H:%M:%S", time.localtime(last_ts)) if last_ts > 0 else "",
            "decode_avg": dec["avg"], "decode_max": dec["max"], "decode_max_at": dec["max_at"],
            "decode_last": dec["last"], "decode_samples": dec["samples"],
            "decode_tokens": dec["tokens"], "decode_sec": dec["sec"],
            "decode_display_tps": dec["last"] or dec["avg"] or 0.0,
            "prefill_avg": pre["avg"], "prefill_max": pre["max"], "prefill_max_at": pre["max_at"],
            "prefill_last": pre["last"], "prefill_samples": pre["samples"],
            "prefill_tokens": pre["tokens"], "prefill_sec": pre["sec"],
            "prefill_display_tps": pre["last"] or pre["avg"] or 0.0,
            "today_decode_avg": t_dec["avg"], "today_decode_max": t_dec["max"],
            "today_decode_samples": t_dec["samples"], "today_decode_tokens": t_dec["tokens"],
            "today_prefill_avg": t_pre["avg"], "today_prefill_max": t_pre["max"],
            "today_prefill_samples": t_pre["samples"], "today_prefill_tokens": t_pre["tokens"],
            "min_gates": {
                "prefill_tokens": self.MIN_PREFILL_TOKENS,
                "prefill_ms": int(self.MIN_PREFILL_MS),
                "decode_tokens": self.MIN_DECODE_TOKENS,
                "decode_ms": int(self.MIN_DECODE_MS),
            },
        }


# ============================================================
#  5. 单槽准入队列：P0/P1/P2 + 防饿死 + 同级轮转防霸槽 + 补刀保序
# ============================================================
def _resolve_max_slots(node_cfg=None, default=1):
    """按优先级解析并发槽位：STRATA_MAX_SLOTS > node.local.json (gateway.max_slots / max_slots) > 默认值(1)。"""
    env_slots = os.environ.get("STRATA_MAX_SLOTS", "").strip()
    if env_slots:
        try:
            return max(1, int(env_slots)), "env:STRATA_MAX_SLOTS"
        except ValueError:
            pass
    cfg = node_cfg if isinstance(node_cfg, dict) else {}
    gw = cfg.get("gateway") if isinstance(cfg.get("gateway"), dict) else {}
    for src, raw in (
        ("config:gateway.max_slots", gw.get("max_slots")),
        ("config:max_slots", cfg.get("max_slots")),
    ):
        if raw is not None and not isinstance(raw, bool):
            try:
                val = int(raw)
                if val >= 1:
                    return val, src
            except (TypeError, ValueError):
                pass
    return max(1, int(default)), "default"


class ConcurrencyQueue:
    def __init__(self, target_host="127.0.0.1", target_port=8083, max_slots=1,
                 backend_api_key="", default_model="local-model", default_ctx=131072,
                 queue_timeout_s=300.0, aging_after=2, max_slots_source="default"):
        self.target_host = target_host
        self.target_port = int(target_port)
        self.backend_api_key = backend_api_key
        env_slots = os.environ.get("STRATA_MAX_SLOTS", "").strip()
        if env_slots:
            try:
                max_slots = int(env_slots)
                max_slots_source = "env:STRATA_MAX_SLOTS"
            except ValueError:
                pass
        self.max_slots = max(1, int(max_slots))
        self.max_slots_source = str(max_slots_source or "default")
        self.queue_timeout_s = _env_pos_float("STRATA_QUEUE_TIMEOUT", queue_timeout_s)
        self.aging_after = max(1, int(aging_after))
        self._lock = threading.Lock()
        self._qcond = threading.Condition()
        self._paused = False
        self._waiters = []
        self._active_map = {}
        self._seq = 0
        self._req_seq = 0
        self.active_text = 0
        self.active_holder = None
        self.last_served_key = ""
        self.total_aging_boosts = 0
        self.current_model_alias = default_model
        self.current_total_ctx = int(default_ctx or 131072)
        self.current_slot_count = 1
        self._ctx_ttl_s = 5.0
        self._total_ctx_ts = 0.0
        self._slot_ctx_cache = 0
        self._slot_ctx_ts = 0.0
        self._cached_status = None
        self._cached_status_ts = 0.0
        self._cached_metrics = {}
        self._seen_req_ids = []
        self._seen_req_id_set = set()
        self._last_timings_at = 0.0
        self._tls = threading.local()

    def _get_json(self, path, timeout=0.9):
        headers = {}
        if self.backend_api_key:
            headers["Authorization"] = f"Bearer {self.backend_api_key}"
        req = urllib.request.Request(
            f"http://{self.target_host}:{self.target_port}{path}",
            headers=headers, method="GET",
        )
        with _LOCAL_OPENER.open(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8", errors="replace"))

    def get_active_model_name(self, live_model=None):
        if live_model:
            m = str(live_model)
            with self._lock:
                self.current_model_alias = m
            return m
        try:
            st = self._get_json("/v1/status", timeout=0.6)
            if st.get("model"):
                m = str(st["model"])
                with self._lock:
                    self.current_model_alias = m
                return m
        except Exception:
            pass
        ab = os.path.join(RUNTIME_DIR, "active_backend.json")
        if os.path.isfile(ab):
            try:
                with open(ab, "r", encoding="utf-8-sig") as f:
                    m = json.load(f).get("model_name")
                if m:
                    with self._lock:
                        self.current_model_alias = m
                    return m
            except Exception:
                pass
        with self._lock:
            return self.current_model_alias

    def get_current_total_ctx(self, force=False):
        now_m = time.monotonic()
        if not force:
            with self._lock:
                if self._total_ctx_ts > 0 and (now_m - self._total_ctx_ts) < self._ctx_ttl_s:
                    return self.current_total_ctx
        try:
            st = self._get_json("/v1/status", timeout=0.7)
            ctx = (st.get("context") or {}).get("native") or st.get("cache_max_tokens")
            slots = (st.get("concurrency") or {}).get("serving") or 1
            if isinstance(ctx, int) and ctx > 0:
                with self._lock:
                    self.current_total_ctx = ctx
                    self.current_slot_count = max(1, int(slots))
                    self._total_ctx_ts = time.monotonic()
                return ctx
        except Exception:
            pass
        with self._lock:
            self._total_ctx_ts = time.monotonic()
            return self.current_total_ctx

    def get_current_slot_ctx(self, force=False):
        now_m = time.monotonic()
        if not force:
            with self._lock:
                if self._slot_ctx_cache > 0 and (now_m - self._slot_ctx_ts) < self._ctx_ttl_s:
                    return self._slot_ctx_cache
        total = self.get_current_total_ctx(force=force)
        try:
            slots = self._get_json("/slots", timeout=0.7)
            if isinstance(slots, list) and slots:
                sc = slots[0].get("n_ctx")
                val = int(sc) if (isinstance(sc, int) and sc > 0) else max(4096, total // len(slots))
                with self._lock:
                    self._slot_ctx_cache = val
                    self._slot_ctx_ts = time.monotonic()
                return val
        except Exception:
            pass
        with self._lock:
            val = max(4096, total // max(1, self.current_slot_count))
            self._slot_ctx_cache = val
            self._slot_ctx_ts = time.monotonic()
            return val

    def get_strata_metrics(self):
        try:
            m = self._get_json("/metrics", timeout=0.8)
            v1 = {}
            try:
                v1 = self._get_json("/v1/status", timeout=0.6)
            except Exception:
                pass
            live = m.get("live") or {}
            totals = m.get("totals") or {}
            engine = m.get("engine") or {}
            last_t = v1.get("last_timings") or {}
            live_pre = float(live.get("prefill_tok_s_mean") or 0.0)
            live_dec = float(live.get("tok_s") or live.get("tok_s_mean") or 0.0)
            d_off = int(totals.get("drafts_offered") or 0)
            d_acc = int(totals.get("drafts_accepted") or 0)
            d_src = "totals" if d_off > 0 else ""
            if d_off <= 0:
                reqs = m.get("requests") if isinstance(m.get("requests"), list) else []
                r_off = sum(int(r.get("drafts_offered") or 0) for r in reqs if isinstance(r, dict))
                r_acc = sum(int(r.get("drafts_accepted") or 0) for r in reqs if isinstance(r, dict))
                if r_off > 0:
                    d_off, d_acc, d_src = r_off, r_acc, f"recent_{len(reqs)}"
                elif int(last_t.get("draft_n") or 0) > 0:
                    d_off = int(last_t.get("draft_n") or 0)
                    d_acc = int(last_t.get("draft_n_accepted") or 0)
                    d_src = "last_timings"
            spec_n = int(engine.get("spec") or 0)
            lookup_n = int(engine.get("lookup") or 0)
            summary = {
                "state": live.get("state", "unknown"),
                "queued": live.get("queued", 0),
                "live_prefill_tok_s": round(live_pre, 1) if live_pre > 0 else 0.0,
                "live_decode_tok_s": round(live_dec, 1) if live_dec > 0 else 0.0,
                "prefill_tok_s": live_pre or float(last_t.get("prompt_per_second") or 0.0),
                "decode_tok_s": live_dec or float(last_t.get("predicted_per_second") or 0.0),
                "drafts_offered": d_off,
                "drafts_accepted": d_acc,
                "drafts_source": d_src,
                "drafting": str(engine.get("drafting") or ""),
                "spec": spec_n,
                "lookup": lookup_n,
                "mtp": engine.get("mtp"),
                "totals_prompt_tokens": int(totals.get("prompt_tokens") or totals.get("prompt") or 0),
                "totals_reused_tokens": int(totals.get("reused") or 0),
                "engine_version": engine.get("version") or engine.get("engine") or v1.get("engine") or "-",
                "uptime_s": v1.get("uptime_s", 0),
                "last_timings": last_t,
            }
            with self._lock:
                self._cached_metrics = summary
            return summary
        except Exception:
            with self._lock:
                return dict(self._cached_metrics)

    def fetch_request_timings(self, t_up=0.0, expect_prompt=0, expect_output=0, expect_cached=0, has_images=False):
        """抓取本轮刚完成请求的引擎侧精确计时（兼容 strata-glimmer 多图 reused > prompt_tokens / q4-lite / basalt），避免重复记账。"""
        def _close(a, b):
            if b <= 0 or a <= 0:
                return True
            return abs(int(a) - int(b)) <= max(4, int(b * 0.08))

        exp_p = max(0, int(expect_prompt or 0))
        exp_c = max(0, int(expect_cached or 0))
        exp_o = max(0, int(expect_output or 0))

        try:
            m = self._get_json("/metrics", timeout=0.45)
            reqs = m.get("requests") if isinstance(m, dict) else None
            if isinstance(reqs, list) and reqs:
                ordered = sorted(
                    (r for r in reqs if isinstance(r, dict)),
                    key=lambda r: float(r.get("time") or 0.0),
                    reverse=True,
                )
                with self._lock:
                    seen = set(self._seen_req_id_set)
                for r in ordered[:8]:
                    rid = str(r.get("id") or "")
                    rtime = float(r.get("time") or 0.0)
                    if rid and rid in seen:
                        continue
                    if t_up > 0 and rtime > 0 and rtime < (t_up - 2.5):
                        continue
                    pt = int(r.get("prompt_tokens") or 0)
                    reused = int(r.get("reused") or 0)
                    out_t = int(r.get("output_tokens") or r.get("engine_generated") or 0)
                    if not _close(out_t, exp_o):
                        continue
                    # strata-glimmer /metrics.requests[].prompt_tokens 漏算展开图片 token：仅在 reused > pt 或明确含图且 exp_p > pt 时放宽 pt 8% 校验
                    img_mismatch = (reused > pt) or (bool(has_images) and exp_p > pt > 0)
                    if img_mismatch:
                        if exp_c > 0 or reused > 0:
                            if not _close(reused, exp_c):
                                continue
                        elif exp_p > 0 and pt < int(exp_p * 0.5):
                            continue
                    elif not _close(pt, exp_p):
                        continue
                    if rid:
                        with self._lock:
                            self._seen_req_ids.append(rid)
                            self._seen_req_id_set.add(rid)
                            while len(self._seen_req_ids) > 200:
                                old_id = self._seen_req_ids.pop(0)
                                self._seen_req_id_set.discard(old_id)
                    eff_pt = max(exp_p, pt, reused)
                    p_eval = max(0, eff_pt - reused)
                    p_ms = float(r.get("prompt_ms") or 0.0)
                    d_ms = float(r.get("decode_ms") or 0.0)
                    decode_tok_s = float(r.get("decode_tok_s") or 0.0)
                    ttft_ms = float(r.get("ttft_s") or 0.0) * 1000.0
                    if p_ms > 0 or d_ms > 0:
                        out_t_d = {
                            "source": "metrics",
                            "prompt_eval_tokens": p_eval,
                            "prefill_ms": p_ms,
                            "eval_tokens": out_t,
                            "decode_ms": d_ms,
                            "decode_tok_s": max(0.0, decode_tok_s),
                            "ttft_ms": max(0.0, ttft_ms),
                            "cached_tokens": reused,
                            "prompt_tokens": eff_pt,
                        }
                        if r.get("drafts_offered") is not None:
                            out_t_d["drafts_offered"] = int(r.get("drafts_offered") or 0)
                        if r.get("drafts_accepted") is not None:
                            out_t_d["drafts_accepted"] = int(r.get("drafts_accepted") or 0)
                        return out_t_d
        except Exception:
            pass
        try:
            v1 = self._get_json("/v1/status", timeout=0.45)
            lt = v1.get("last_timings") if isinstance(v1, dict) else None
            if isinstance(lt, dict):
                at = float(lt.get("at") or 0.0)
                with self._lock:
                    prev_at = self._last_timings_at
                if at > 0 and at != prev_at and (t_up <= 0 or at >= (t_up - 2.5)):
                    p_n = int(lt.get("prompt_n") or 0)
                    c_n = int(lt.get("cache_n") or 0)
                    o_n = int(lt.get("predicted_n") or 0)
                    if _close(p_n + c_n, exp_p) and _close(o_n, exp_o):
                        with self._lock:
                            self._last_timings_at = at
                        p_ms = float(lt.get("prompt_ms") or 0.0)
                        d_ms = float(lt.get("predicted_ms") or 0.0)
                        decode_tok_s = float(lt.get("predicted_per_second") or 0.0)
                        ttft_ms = float(lt.get("ttft_ms") or (float(lt.get("ttft_s") or 0.0) * 1000.0))
                        if p_ms > 0 or d_ms > 0:
                            return {
                                "source": "status_last_timings",
                                "prompt_eval_tokens": max(0, p_n),
                                "prefill_ms": p_ms,
                                "eval_tokens": max(0, o_n),
                                "decode_ms": d_ms,
                                "decode_tok_s": max(0.0, decode_tok_s),
                                "ttft_ms": max(0.0, ttft_ms),
                                "cached_tokens": max(0, c_n),
                                "prompt_tokens": max(0, p_n + c_n),
                            }
        except Exception:
            pass
        return None

    def set_paused(self, paused):
        """热切换期间暂停发放本地槽位，恢复后唤醒全部排队请求。"""
        with self._qcond:
            self._paused = bool(paused)
            if not self._paused:
                self._grant_locked()
            self._qcond.notify_all()

    def reset_backend_cache(self, model_name=None, total_ctx=None):
        """热切换就绪后重置旧后端上下文/指标缓存，避免脏数据残留。"""
        with self._lock:
            if model_name:
                self.current_model_alias = str(model_name)
            if isinstance(total_ctx, int) and total_ctx > 0:
                self.current_total_ctx = total_ctx
            self._total_ctx_ts = 0.0
            self._slot_ctx_ts = 0.0
            self._slot_ctx_cache = 0
            self._cached_status = None
            self._cached_status_ts = 0.0
            self._cached_metrics = {}
            self._seen_req_ids.clear()
            self._seen_req_id_set.clear()
            self._last_timings_at = 0.0

    def _grant_locked(self):
        if self._paused:
            return 0
        granted = 0
        while self._waiters and self.active_text < self.max_slots:
            for w in self._waiters:
                if w["base_priority"] == 2 and not w.get("no_aging") and w["passed"] >= self.aging_after and not w["boosted"]:
                    w["boosted"] = True
                    w["priority"] = -1
                    self.total_aging_boosts += 1
                    LOG.write_line("gateway", f"[AGING] P2 后台任务被插队 {w['passed']} 次，提权至队首 ({w['label']})")
            # 同优先级内按 key_id 轮转防霸槽：刚服务过的 key 靠后，其余按入队 seq FIFO
            pick = min(
                self._waiters,
                key=lambda x: (
                    x["priority"],
                    1 if (self.last_served_key and x["key_id"] == self.last_served_key) else 0,
                    x["seq"],
                ),
            )
            for o in self._waiters:
                if o is not pick and o["base_priority"] == 2 and not o.get("no_aging") and pick["priority"] < o["priority"]:
                    o["passed"] += 1
            self._waiters.remove(pick)
            pick["granted"] = True
            self.active_text += 1
            self.last_served_key = pick["key_id"]
            now_ts = time.time()
            self.active_holder = {
                "key_id": pick["key_id"],
                "label": pick["label"],
                "priority": pick["base_priority"],
                "started_at": now_ts,
            }
            self._active_map[pick["req_id"]] = {
                "req_id": pick["req_id"],
                "client": pick["client"],
                "origin_ip_tag": pick["origin_ip_tag"],
                "priority": f"P{pick['base_priority']}",
                "tier": pick["tier"],
                "model": pick["model"],
                "prompt_tokens": int(pick["prompt_tokens"] or 0),
                "started_at": now_ts,
                "via_mesh": bool(pick["via_mesh"]),
            }
            granted += 1
        if granted:
            self._qcond.notify_all()
        return granted

    def acquire(self, timeout=None, priority=1, label="", key_id="",
                cancel_event=None, client_sock=None, reuse_seq=None, reuse_boosted=False, reuse_passed=0,
                meta=None):
        prio = max(0, min(2, int(priority)))
        eff_timeout = self.queue_timeout_s if timeout is None else float(timeout)
        eff_key = str(key_id or label or "")
        m = meta if isinstance(meta, dict) else {}
        if (cancel_event is not None and cancel_event.is_set()) or _client_sock_eof(client_sock):
            return False
        start = time.monotonic()
        with self._qcond:
            if reuse_seq is None:
                self._seq += 1
                seq = self._seq
            else:
                seq = int(reuse_seq)
                self._seq = max(self._seq, seq)
            req_id = str(m.get("req_id") or "")
            if not req_id:
                self._req_seq += 1
                req_id = f"r{self._req_seq}"
            me = {
                "seq": seq,
                "req_id": req_id,
                "priority": -1 if reuse_boosted else prio,
                "base_priority": prio,
                "passed": int(reuse_passed or 0),
                "boosted": bool(reuse_boosted),
                "no_aging": bool(m.get("no_aging", False)),
                "granted": False,
                "label": label,
                "key_id": eff_key,
                "client": str(m.get("client") or label or eff_key),
                "origin_ip_tag": str(m.get("origin_ip_tag") or ""),
                "tier": str(m.get("tier") or ""),
                "model": str(m.get("model") or ""),
                "prompt_tokens": int(m.get("prompt_tokens") or 0),
                "via_mesh": bool(m.get("via_mesh", False)),
                "enqueued_at": float(m.get("enqueued_at") or time.time()),
            }
            self._waiters.append(me)
            self._grant_locked()
            while not me["granted"]:
                if (cancel_event is not None and cancel_event.is_set()) or _client_sock_eof(client_sock):
                    if me in self._waiters:
                        self._waiters.remove(me)
                        self._qcond.notify_all()
                    return False
                left = eff_timeout - (time.monotonic() - start)
                if left <= 0:
                    if me in self._waiters:
                        self._waiters.remove(me)
                        self._qcond.notify_all()
                    return False
                self._qcond.wait(min(0.15, left))
                self._grant_locked()
        self._tls.ticket = me
        return True

    def release(self, req_id=None):
        tk = getattr(self._tls, "ticket", None)
        rid = req_id or (tk.get("req_id") if isinstance(tk, dict) else None)
        with self._qcond:
            if rid and rid in self._active_map:
                self._active_map.pop(rid, None)
            self.active_text = max(0, self.active_text - 1)
            if self.active_text == 0:
                self.active_holder = None
                self._active_map.clear()
            self._grant_locked()
            self._qcond.notify_all()
        self._tls.ticket = None

    def yield_slot(self, timeout=None, cancel_event=None, client_sock=None):
        """补刀前让路：释放槽位并保留原入队序号 seq、老化 bonus、passed 计数与元数据重新排队。"""
        tk = getattr(self._tls, "ticket", None)
        if not tk:
            return True
        seq, prio, label, key_id = tk["seq"], tk["base_priority"], tk["label"], tk["key_id"]
        boosted, passed = tk["boosted"], tk.get("passed", 0)
        saved_meta = {
            "req_id": tk.get("req_id"), "client": tk.get("client"),
            "origin_ip_tag": tk.get("origin_ip_tag"), "tier": tk.get("tier"),
            "model": tk.get("model"), "prompt_tokens": tk.get("prompt_tokens"),
            "via_mesh": tk.get("via_mesh"), "enqueued_at": tk.get("enqueued_at"),
            "no_aging": bool(tk.get("no_aging", False)),
        }
        self.release(req_id=tk.get("req_id"))
        return self.acquire(
            timeout=timeout, priority=prio, label=label, key_id=key_id,
            cancel_event=cancel_event, client_sock=client_sock,
            reuse_seq=seq, reuse_boosted=boosted, reuse_passed=passed,
            meta=saved_meta,
        )

    def yield_and_reacquire(self, timeout=None, cancel_event=None, client_sock=None):
        """兼容旧调用别名。"""
        return self.yield_slot(timeout=timeout, cancel_event=cancel_event, client_sock=client_sock)

    def snapshot(self):
        now = time.time()
        with self._qcond:
            holder = None
            if self.active_holder:
                st = float(self.active_holder["started_at"])
                holder = {**self.active_holder, "held_s": round(max(0.0, now - st), 1)}
            active_list = [
                {
                    "req_id": v["req_id"],
                    "client": v["client"],
                    "origin_ip_tag": v["origin_ip_tag"],
                    "priority": v["priority"],
                    "tier": v["tier"],
                    "model": v["model"],
                    "prompt_tokens": v["prompt_tokens"],
                    "elapsed_s": round(max(0.0, now - float(v["started_at"])), 1),
                    "via_mesh": bool(v["via_mesh"]),
                }
                for v in sorted(self._active_map.values(), key=lambda x: x["started_at"])
            ]
            ordered_w = sorted(
                self._waiters,
                key=lambda x: (
                    x["priority"],
                    1 if (self.last_served_key and x["key_id"] == self.last_served_key) else 0,
                    x["seq"],
                ),
            )
            waiting_list = [
                {
                    "pos": idx,
                    "req_id": w["req_id"],
                    "client": w["client"],
                    "origin_ip_tag": w["origin_ip_tag"],
                    "priority": f"P{w['base_priority']}",
                    "tier": w["tier"],
                    "model": w["model"],
                    "prompt_tokens": w["prompt_tokens"],
                    "wait_s": round(max(0.0, now - float(w["enqueued_at"])), 1),
                    "via_mesh": bool(w["via_mesh"]),
                }
                for idx, w in enumerate(ordered_w, 1)
            ]
            return {
                "active_text": self.active_text,
                "max_slots": self.max_slots,
                "queue_length": len(self._waiters),
                "active_holder": holder,
                "active_requests": active_list,
                "waiting_queue": waiting_list,
                "aging_boosts": self.total_aging_boosts,
            }

    def is_busy(self):
        with self._qcond:
            return self.active_text >= self.max_slots or len(self._waiters) > 0

    def get_dynamic_status(self, pruning_cfg=None):
        now = time.time()
        qsnap = self.snapshot()
        with self._qcond:
            is_paused = self._paused
        if is_paused:
            with self._lock:
                fallback_ctx = self.current_total_ctx
                mname = self.current_model_alias
            guard_t, _ = cm.calc_context_guard_thresholds(fallback_ctx, pruning_cfg)
            return {
                "backend_online": False,
                "model_name": mname,
                "total_ctx": fallback_ctx,
                "slot_ctx": fallback_ctx,
                "guard_threshold": guard_t,
                "text_active": 0,
                "text_max": 0,
                "active_prompt_tokens": 0,
                "slots_detail": [],
                **qsnap,
            }
        try:
            v1 = self._get_json("/v1/status", timeout=0.9)
            slots_data = self._get_json("/slots", timeout=0.9)
            sm = self.get_strata_metrics()
            total_ctx = int((v1.get("context") or {}).get("native") or self.current_total_ctx)
            slot_ctx = total_ctx
            active_n = 0
            active_pt = 0
            slots_detail = []
            if isinstance(slots_data, list):
                for idx, s in enumerate(slots_data):
                    n_ctx = int(s.get("n_ctx") or total_ctx)
                    slot_ctx = n_ctx
                    is_p = bool(s.get("is_processing"))
                    p_base = int(s.get("prompt_tokens") or 0)
                    g_cur = int(s.get("generated") or 0)
                    reused_n = int(s.get("reused") or 0)
                    n_pr = int(
                        s.get("ctx_used")
                        or (p_base + g_cur if (p_base or g_cur) else 0)
                        or s.get("n_prompt_tokens")
                        or s.get("n_prompt")
                        or 0
                    )
                    if is_p:
                        active_n += 1
                        active_pt = max(active_pt, n_pr)
                    raw_state = str(s.get("state") or "").strip().lower()
                    if not is_p:
                        stage = "idle"
                    elif raw_state in ("reading", "prefill") or sm.get("state") == "reading":
                        stage = "prefill"
                    else:
                        stage = "generating"
                    slots_detail.append({
                        "slot_num": int(s.get("id", idx)) + 1,
                        "is_active": is_p,
                        "stage": stage,
                        "n_ctx": n_ctx,
                        "n_prompt": n_pr,
                        "prompt_tokens": p_base,
                        "generated": g_cur,
                        "reused": reused_n,
                        "tok_s": round(float(s.get("tok_s") or 0.0), 1),
                        "kv_hit_pct": round(reused_n / p_base * 100.0, 1) if p_base > 0 else None,
                        "ctx_pct": round(n_pr / max(1, n_ctx) * 100.0, 1),
                    })
            guard_t, _ = cm.calc_context_guard_thresholds(slot_ctx, pruning_cfg)
            st = {
                "backend_online": True,
                "model_name": self.get_active_model_name(live_model=v1.get("model")),
                "total_ctx": total_ctx,
                "slot_ctx": slot_ctx,
                "guard_threshold": guard_t,
                "text_active": active_n,
                "text_max": max(1, len(slots_detail)),
                "active_prompt_tokens": active_pt,
                "slots_detail": slots_detail,
                **qsnap,
            }
            with self._lock:
                self._cached_status = st
                self._cached_status_ts = now
            return st
        except Exception:
            with self._lock:
                if self._cached_status and (now - self._cached_status_ts) < 2.5:
                    out = dict(self._cached_status)
                    out.update(qsnap)
                    return out
            fallback_ctx = self.current_total_ctx
            guard_t, _ = cm.calc_context_guard_thresholds(fallback_ctx, pruning_cfg)
            return {
                "backend_online": False,
                "model_name": self.get_active_model_name(),
                "total_ctx": fallback_ctx,
                "slot_ctx": fallback_ctx,
                "guard_threshold": guard_t,
                "text_active": 0,
                "text_max": 0,
                "active_prompt_tokens": 0,
                "slots_detail": [],
                **qsnap,
            }


# ============================================================
#  6. 文本提取、会话头透传与二分前缀指纹诊断
# ============================================================
_PASS_SESSION_HEADERS = (
    "x-opencode-session-id", "x-opencode-session", "x-llm-flow-id",
    "x-claude-code-session-id", "x-session-id", "x-session-affinity",
    "x-grok-conv-id", "x-grok-session-id",
)
_FORCE_EFFORT_HEADERS = ("x-strata-force-effort", "x-force-effort", "x-effort-override")
_PASS_PEER_HEADERS = _PASS_SESSION_HEADERS + (
    "X-Client-Channel", "X-Game-Id", "X-Rental-Id", "X-Strata-Rental-Biz",
    "X-Strata-Force-Effort", "X-Force-Effort", "X-Effort-Override",
    "anthropic-version", "anthropic-beta",
)
_TRUTHY_HEADER_VALUES = frozenset({"1", "true", "yes", "on", "force"})
_INJECTED_PREFIXES = (
    "<system-reminder", "<hindsight", "<untrusted-memory", "<compacted-summary",
    "<available_skills>", "current runtime context", "time sampled",
    "the approval policy changed", "this is an automatically generated checkpoint",
)
_DATA_URI_IMG_RE = re.compile(r"data:image/[^;\"']+;base64,[A-Za-z0-9+/=]+")
_RE_CJK_BLOCK = re.compile(
    r"[\u1100-\u11FF\u2E80-\u303F\u3040-\u30FF\u3400-\u4DBF\u4E00-\u9FFF"
    r"\uA960-\uA97F\uAC00-\uD7AF\uF900-\uFAFF\uFE30-\uFE4F\uFF00-\uFFEF\U00020000-\U0003FFFF]+"
)


def _extract_text(c):
    if c is None:
        return ""
    if isinstance(c, str):
        return c
    if isinstance(c, list):
        return "".join(
            p.get("text", "") for p in c
            if isinstance(p, dict) and p.get("type") in ("text", "input_text", "output_text")
        )
    return str(c)


def _is_injected_block(text):
    t = (text or "").lstrip().lower()
    return (not t) or any(t.startswith(p) for p in _INJECTED_PREFIXES)


def extract_client_session_id(headers):
    for h in _PASS_SESSION_HEADERS:
        v = (headers.get(h) or "").strip()
        if v:
            return v[:200], h
    return "", ""


def extract_force_effort(headers):
    if not headers:
        return False, ""
    lower_map = {str(k).strip().lower(): str(v or "").strip().lower() for k, v in headers.items()}
    for h in _FORCE_EFFORT_HEADERS:
        if lower_map.get(h, "") in _TRUTHY_HEADER_VALUES:
            return True, h
    return False, ""


def compute_conv_id(msgs=None, inp=None, instr=None, key_name=""):
    seq = msgs if (isinstance(msgs, list) and msgs) else (inp if isinstance(inp, list) else [])
    if not seq:
        return "-"
    sys_parts = [instr] if (isinstance(instr, str) and instr.strip()) else []
    sys_parts.extend(
        _extract_text(m.get("content")) for m in seq
        if isinstance(m, dict) and m.get("role") in ("system", "developer")
    )
    first_user = ""
    fallback = ""
    for m in seq:
        if isinstance(m, dict) and m.get("role") == "user":
            txt = _extract_text(m.get("content"))
            if not fallback:
                fallback = txt
            if not _is_injected_block(txt):
                first_user = txt
                break
    raw = f"{key_name}\x00{''.join(sys_parts)[:4000]}\x00{(first_user or fallback)[:400]}"
    return hashlib.sha1(raw.encode("utf-8", "replace")).hexdigest()[:8]


class PrefixDiagnostics:
    def __init__(self, keep=32, warn_ratio=0.5, warn_min_tok=20000):
        self.keep = int(keep)
        self.warn_ratio = float(os.environ.get("STRATA_CACHE_WARN", warn_ratio))
        self.warn_min_tok = int(os.environ.get("STRATA_CACHE_WARN_MIN", warn_min_tok))
        self._lock = threading.Lock()
        self._prev_fp = {}
        self._last_cache = {}

    @staticmethod
    def _common_prefix_len(a, b):
        lo, hi = 0, min(len(a), len(b))
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if a[:mid] == b[:mid]:
                lo = mid
            else:
                hi = mid - 1
        return lo

    def fingerprint(self, body, sid, path, effort=""):
        if not isinstance(body, dict):
            return "", False
        msgs = body.get("messages") or body.get("input") or []
        if not isinstance(msgs, list) or not msgs:
            return "", False
        eff = str(effort or "").strip()
        tools_txt = json.dumps(body.get("tools") or "", ensure_ascii=False)
        sys_extra = str(body.get("system") or body.get("instructions") or "")
        parts = [json.dumps(m, ensure_ascii=False) for m in msgs]
        content_txt = tools_txt + "\x00" + sys_extra + "\x00" + "\x00".join(parts)
        # 纳入实际生效的 reasoning_effort，防止 System Header 切换时指纹漏报
        all_txt = f"eff={eff}\x00" + content_txt
        h = hashlib.sha1(all_txt.encode("utf-8", "replace")).hexdigest()[:8]
        key = (sid, path)
        now = time.monotonic()
        diverged = False
        detail = f"all={h} eff={eff or '-'} n={len(msgs)}"
        with self._lock:
            prev = self._prev_fp.get(key)
            self._prev_fp[key] = (all_txt, now, eff, content_txt)
            if len(self._prev_fp) > self.keep:
                for k, _ in sorted(self._prev_fp.items(), key=lambda kv: kv[1][1])[:-self.keep]:
                    self._prev_fp.pop(k, None)
        if prev is not None:
            old_txt = prev[0]
            old_eff = prev[2] if len(prev) >= 3 else ""
            old_content = prev[3] if len(prev) >= 4 else old_txt
            if old_eff != eff:
                diverged = True
                detail += f" effort_changed:{old_eff or '-'}->{eff or '-'}"
            lcp = self._common_prefix_len(old_content, content_txt)
            if lcp < len(old_content) * 0.9:
                diverged = True
                detail += f" div@{lcp}/{len(old_content)}"
        return detail, diverged

    def check_cache_cliff(self, sid, prompt_tok, cached_tok, fp_info=""):
        if prompt_tok < self.warn_min_tok:
            return False
        rate = cached_tok / max(1, prompt_tok)
        with self._lock:
            prev_rate = self._last_cache.get(sid)
            self._last_cache[sid] = rate
            if len(self._last_cache) > 256:
                self._last_cache.pop(next(iter(self._last_cache)))
        if prev_rate is not None and prev_rate >= 0.4 and rate < prev_rate * self.warn_ratio:
            LOG.write_line(
                "gateway",
                f"[CACHE] 断崖 sid={sid}: {prev_rate*100:.1f}% -> {rate*100:.1f}% "
                f"(cached={cached_tok}/{prompt_tok}) {fp_info}",
            )
            return True
        return False


# ============================================================
#  7. 多维难度引擎 v8.0 + 会话粘性锁 + 思考/输出解耦
# ============================================================
_EFFORT_RANK = {"none": 0, "off": 0, "low": 1, "minimal": 1, "medium": 2, "high": 3, "xhigh": 4, "max": 4, "extreme": 4}
_TOOL_ERROR_RE = re.compile(
    r"(Traceback|SyntaxError|TypeError|ValueError|PermissionError|FileNotFoundError|"
    r"Error:|Exception|Failed|exit code:\s*[1-9]\d*|exit status\s+[1-9]\d*|"
    r"timed out|blocked:|command not found|不是内部或外部命令)",
    re.I,
)
_RE_MATH_LATEX = re.compile(r"(\\int|\\sum|\\prod|\\frac|\\sqrt|O\s*\(\s*N)", re.I)
_RE_MATH_DOMAIN = re.compile(
    r"(数学证明|严格证明|数学归纳|反证法|微积分|微分方程|概率分布|贝叶斯|矩阵特征|线性规划|"
    r"动态规划|算法复杂度|公式推导|数学建模|最优解|财务对账|多表核验|勾稽关系|"
    r"\bproof\b|\btheorem\b|\bdynamic programming\b|\beigenvalue\b)",
    re.I,
)
_RE_CODE_DOMAIN = re.compile(
    r"(```|def\s+\w+|class\s+\w+|import\s+\w+|function\s*\(|\bSELECT\b|\bUPDATE\b|\bpython\b|"
    r"\bjavascript\b|\btypescript\b|\bjava\b|c\+\+|\bgolang\b|\brust\b|\bsql\b|\bpowershell\b|"
    r"\.py\b|\.json\b|\.bat\b|traceback|syntaxerror|\bbug\b|报错|异常|代码|脚本|函数|接口|网关|重构|调试|编译|审查)",
    re.I,
)
_RE_HARD_SIGNALS = re.compile(
    r"(架构|重构|系统设计|底层原理|源码|并发|多线程|异步|竞态|死锁|内存泄漏|性能调优|压测|基准测试|"
    r"根因|深度排查|全盘|完整实现|从零实现|安全漏洞|迁移方案|回滚|幂等|解耦|跨机|分布式|多阶段|"
    r"\barchitecture\b|\brefactor\b|\bconcurrency\b|\bdeadlock\b|\brace condition\b|\broot\s*cause\b|\bmigration\b)",
    re.I,
)
_RE_MULTI_STEP = re.compile(r"(phase\s*[0-9一二三四]|阶段\s*[0-9一二三四]|步骤\s*[0-9一二三四]|(?:^|\n)\s*1[\.、)].+(?:\n.*){0,6}(?:^|\n)\s*2[\.、)])", re.I)
_RE_CONSTRAINTS = re.compile(r"(边界条件|严禁|必须同时|严格按照|兼容性|零改动|不破坏|原子性|单元测试|回归测试|验收标准)", re.I)
_RE_LIGHTWEIGHT = re.compile(r"(翻译|润色|改错字|转成\s*json|提炼摘要|一句话|提取字段|列出目录|重命名|是什么|怎么查|解释一下|简单说)", re.I)
_QUICK_CONFIRMS = ("继续", "好的", "好", "行", "收到", "明白", "没问题", "确认", "下一步", "开始", "执行", "同意", "你好", "ok", "okay", "yes", "sure", "continue", "proceed")
_TOOL_MARKERS = ("tool call", "tool result", "command output", "exit code", "stdout:", "stderr:", "[tool_result]")
_INLINE_THINK_RE = re.compile(r"(?:^|\s)/think(?:\s|$)", re.I)
_INLINE_NOTHINK_RE = re.compile(r"(?:^|\s)/nothink(?:\s|$)", re.I)

TASK_ALIAS = {
    "coding": ("code", "dev", "program", "编程", "开发", "代码"),
    "math": ("math", "数学", "逻辑", "logic", "reason"),
    "tools": ("tool", "json", "工具", "function", "agent"),
    "rag": ("rag", "知识", "检索", "search", "kb"),
    "writing": ("writ", "写作", "创作", "文学"),
    "chat": ("chat", "闲聊", "general", "default", "qa"),
}


class DifficultyEngine:
    def __init__(self, profile, profiles_doc, sticky_enabled=None, sticky_ttl_s=86400, conv_max=256, lock_min_tokens=None, lock_min_msgs=None):
        self.profile = profile or {}
        self.profiles_doc = profiles_doc or {}
        self.virtual_profiles = self.profiles_doc.get("virtual_profiles") or {}
        self.sticky_enabled = (os.environ.get("STRATA_EFFORT_STICKY", "1") != "0") if sticky_enabled is None else bool(sticky_enabled)
        self.sticky_ttl_s = int(os.environ.get("STRATA_EFFORT_TTL", str(sticky_ttl_s)))
        self.conv_max = int(os.environ.get("STRATA_CONV_EFFORT_MAX", str(conv_max)))
        self.lock_min_tokens = max(0, int(os.environ.get("STRATA_EFFORT_LOCK_MIN_TOKENS", "8192"))) if lock_min_tokens is None else max(0, int(lock_min_tokens))
        self.lock_min_msgs = max(1, int(os.environ.get("STRATA_EFFORT_LOCK_MIN_MSGS", "4"))) if lock_min_msgs is None else max(1, int(lock_min_msgs))
        self._lock = threading.Lock()
        self._conv_effort = {}

    @staticmethod
    def _unpack_conv(entry):
        if not entry:
            return "", 0, 0.0, False
        if len(entry) >= 4:
            return str(entry[0]), int(entry[1] or 0), float(entry[2] or 0.0), bool(entry[3])
        return str(entry[0]), int(entry[1] or 0), float(entry[2] or 0.0), False

    def _prune_conv_locked(self, now):
        for k in [k for k, v in self._conv_effort.items() if now - self._unpack_conv(v)[2] > self.sticky_ttl_s]:
            self._conv_effort.pop(k, None)
        if len(self._conv_effort) > self.conv_max:
            for k, _ in sorted(self._conv_effort.items(), key=lambda kv: self._unpack_conv(kv[1])[2])[:len(self._conv_effort) - self.conv_max]:
                self._conv_effort.pop(k, None)

    def _get_spec(self, label):
        specs = self.profile.get("auto_spec") or {}
        row = specs.get(label) or specs.get("general_balanced") or {}
        return (
            row.get("effort", "medium"),
            int(row.get("budget", 6144)),
            float(row.get("temperature", 0.7)),
            float(row.get("top_p", 0.9)),
            float(row.get("presence_penalty", 0.3)),
        )

    def _resolve_sticky(self, sid, effort, budget, lock_mode=False, msg_count=0, default_effort="high", initial_effort="", est_tokens=0, force_effort=False, allow_upgrade=True):
        """会话级 Sticky Effort 判定。返回 (chosen_ef, chosen_bg, stuck, blocked, prev_ef)。"""
        fixed_init = str(initial_effort or "").strip().lower()
        cand_ef = str(effort or "").strip().lower()
        cand_bg = 0 if lock_mode else int(budget or 0)
        eff_tok = max(0, int(est_tokens or 0))
        qualifies_lock = bool(fixed_init) or (msg_count >= self.lock_min_msgs) or (eff_tok >= self.lock_min_tokens)
        anchor_val = fixed_init or default_effort

        if force_effort:
            if self.sticky_enabled and sid and sid != "-":
                now = time.time()
                with self._lock:
                    self._prune_conv_locked(now)
                    prev = self._conv_effort.get(sid)
                    prev_ef, _pb, _pt, prev_locked = self._unpack_conv(prev)
                    chosen = cand_ef or str(effort or "")
                    self._conv_effort[sid] = (chosen, cand_bg, now, prev_locked or qualifies_lock)
                    return chosen, cand_bg, False, False, prev_ef
            return cand_ef or effort, cand_bg, False, False, ""

        if not self.sticky_enabled or not sid or sid == "-":
            if lock_mode and qualifies_lock and fixed_init:
                return anchor_val, 0, True, False, ""
            return (cand_ef or effort), cand_bg, False, False, ""

        now = time.time()
        with self._lock:
            self._prune_conv_locked(now)
            prev = self._conv_effort.get(sid)
            if prev is not None:
                prev_ef, _pb, _pt, prev_locked = self._unpack_conv(prev)
                prev_low = prev_ef.strip().lower()
                if not cand_ef or cand_ef == prev_low:
                    self._conv_effort[sid] = (prev_ef, cand_bg, now, prev_locked or qualifies_lock)
                    return prev_ef, cand_bg, False, False, prev_ef
                if prev_locked:
                    # 达到锁定条件后双向锁死，阻止 high <-> low/none/xhigh 震荡破坏 KV 前缀
                    self._conv_effort[sid] = (prev_ef, cand_bg, now, True)
                    return prev_ef, cand_bg, True, True, prev_ef
                prev_rank = _EFFORT_RANK.get(prev_low, 0)
                cand_rank = _EFFORT_RANK.get(cand_ef, 0)
                if allow_upgrade and cand_rank > prev_rank:
                    self._conv_effort[sid] = (cand_ef, cand_bg, now, qualifies_lock)
                    return cand_ef, cand_bg, False, False, prev_ef
                # 未硬锁阶段同样严禁降档（或同级别名来回抖动）
                self._conv_effort[sid] = (prev_ef, cand_bg, now, qualifies_lock)
                return prev_ef, cand_bg, True, True, prev_ef

            if lock_mode:
                chosen = anchor_val if (qualifies_lock and (fixed_init or not cand_ef)) else (cand_ef or default_effort)
                self._conv_effort[sid] = (chosen, 0, now, qualifies_lock)
                return chosen, 0, bool(qualifies_lock and fixed_init), False, ""

            chosen = cand_ef or str(effort or "")
            self._conv_effort[sid] = (chosen, cand_bg, now, qualifies_lock)
            return chosen, cand_bg, False, False, ""

    def _sticky(self, sid, effort, budget, lock_mode=False, msg_count=0, default_effort="high", initial_effort="", est_tokens=0, force_effort=False):
        chosen, bg, stuck, _blocked, _prev = self._resolve_sticky(
            sid, effort, budget,
            lock_mode=lock_mode, msg_count=msg_count,
            default_effort=default_effort, initial_effort=initial_effort,
            est_tokens=est_tokens, force_effort=force_effort,
        )
        return chosen, bg, stuck

    def _remember(self, sid, effort, budget, locked=None):
        if not sid or sid == "-":
            return
        with self._lock:
            prev = self._conv_effort.get(sid)
            _pe, _pb, _pt, prev_locked = self._unpack_conv(prev)
            keep_lock = prev_locked if locked is None else bool(locked)
            self._conv_effort[sid] = (str(effort), int(budget or 0), time.time(), keep_lock)

    def classify(self, messages):
        if not isinstance(messages, list) or not messages:
            ef, bg, *_ = self._get_spec("lightweight")
            return "lightweight", ef, bg, 0, "空消息"

        total_chars = 0
        tool_turns = 0
        recent_tool_texts = []
        for m in messages:
            if not isinstance(m, dict):
                continue
            r = m.get("role", "")
            t = _extract_text(m.get("content"))
            total_chars += len(t)
            if r == "assistant" and m.get("tool_calls"):
                tool_turns += 1
            if r in ("tool", "function"):
                recent_tool_texts.append(t)
            elif r == "user":
                ts = t.lstrip()
                if ts and not _is_injected_block(ts) and any(ts.lower().startswith(mk) for mk in _TOOL_MARKERS):
                    recent_tool_texts.append(t)
        recent_err_cnt = sum(1 for txt in recent_tool_texts[-4:] if _TOOL_ERROR_RE.search(txt))

        # 倒序跳过 harness 注入块定位真实最后一条消息
        probe_role, probe_txt = "", ""
        for m in reversed(messages):
            if not isinstance(m, dict):
                continue
            r = m.get("role", "")
            t = _extract_text(m.get("content")).strip()
            if r == "user" and _is_injected_block(t):
                continue
            probe_role, probe_txt = r, t
            break

        is_tool_turn = probe_role in ("tool", "function") or (
            probe_role == "user" and any(probe_txt.lower().startswith(mk) for mk in _TOOL_MARKERS)
        )
        if is_tool_turn:
            if _TOOL_ERROR_RE.search(probe_txt):
                label = "deep_engineering" if recent_err_cnt >= 2 else "agent_tool_err"
                sc = 5 if recent_err_cnt >= 2 else 3
                why = f"连续工具报错x{recent_err_cnt}" if recent_err_cnt >= 2 else "工具报错堆栈"
            else:
                label, sc, why = "agent_tool", 1, f"工具流转(第{max(1, tool_turns)}轮)"
            ef, bg, *_ = self._get_spec(label)
            return label, ef, bg, sc, why

        user_query = ""
        for m in reversed(messages):
            if isinstance(m, dict) and m.get("role") == "user":
                txt = _extract_text(m.get("content")).strip()
                if txt and not _is_injected_block(txt) and not any(txt.lower().startswith(mk) for mk in _TOOL_MARKERS):
                    user_query = txt
                    break
        if not user_query:
            if tool_turns > 0:
                if recent_err_cnt >= 2:
                    label, sc, why = "deep_engineering", 5, f"连续工具报错x{recent_err_cnt}"
                elif recent_err_cnt >= 1:
                    label, sc, why = "agent_tool_err", 3, "工具报错堆栈"
                else:
                    label, sc, why = "agent_tool", 1, f"工具流转(第{tool_turns}轮)"
                ef, bg, *_ = self._get_spec(label)
                return label, ef, bg, sc, why
            ef, bg, *_ = self._get_spec("lightweight")
            return "lightweight", ef, bg, 0, "无人类提问"

        qlen = len(user_query)
        qlow = user_query.lower()
        if qlen <= 20 and any(qlow == c or qlow.startswith(c) for c in _QUICK_CONFIRMS):
            if not _RE_CODE_DOMAIN.search(user_query) and not _RE_HARD_SIGNALS.search(user_query):
                ef, bg, *_ = self._get_spec("quick_reply")
                return "quick_reply", ef, bg, 0, "短确认"

        has_latex = bool(_RE_MATH_LATEX.search(user_query))
        is_math = has_latex or bool(_RE_MATH_DOMAIN.search(user_query))
        is_code = bool(_RE_CODE_DOMAIN.search(user_query))
        hard_hits = len({m.group(0).lower() for m in _RE_HARD_SIGNALS.finditer(user_query)})
        has_code_or_trace = ("```" in user_query) or bool(_TOOL_ERROR_RE.search(user_query))
        is_multi = bool(_RE_MULTI_STEP.search(user_query)) or len({m.group(0).lower() for m in _RE_CONSTRAINTS.finditer(user_query)}) >= 2
        ctx_heavy = total_chars >= 90000 or tool_turns >= 4 or recent_err_cnt >= 1

        if qlen < 120 and _RE_LIGHTWEIGHT.search(user_query) and hard_hits == 0 and not is_math and not has_code_or_trace and not is_multi:
            if not is_code or qlen < 60:
                ef, bg, *_ = self._get_spec("lightweight")
                return "lightweight", ef, bg, 1, "轻量指令"

        score = 2 if (is_code or is_math) else 1
        reasons = ["数理"] if is_math else (["工程"] if is_code else [])
        if qlen >= 800:
            score += 2
            reasons.append(f"超长提示({qlen})")
        elif qlen >= 280:
            score += 1
            reasons.append(f"长提示({qlen})")
        if hard_hits >= 2:
            score += 2
            reasons.append(f"硬核词x{hard_hits}")
        elif hard_hits == 1:
            score += 1
            reasons.append("硬核词")
        if is_multi:
            score += 1
            reasons.append("多步/约束")
        if has_code_or_trace:
            score += 1
            reasons.append("含代码/报错")
        if ctx_heavy:
            score += 1
            reasons.append("深上下文")

        if is_math and (score >= 4 or hard_hits >= 1 or has_latex):
            label = "math_algorithm"
        elif score >= 4:
            label = "deep_engineering"
        elif is_code or is_math:
            label = "coding_standard"
        else:
            label = "general_balanced"
        ef, bg, *_ = self._get_spec(label)
        return label, ef, bg, score, "+".join(reasons) or "常规文本"

    def apply(self, body, task_header="", requested_model="", key_name="", sid="-", proto="", force_effort=False, est_tokens=None):
        if not isinstance(body, dict):
            return "chat", {"sid": sid, "effort": None, "sticky": False, "client_tiny_cap": False, "effort_blocked": False, "effort_forced": bool(force_effort)}
        raw_msgs = body.get("messages") or []
        is_responses_input = (not raw_msgs) and bool(body.get("input"))
        eff_proto = str(proto or ("responses" if is_responses_input else "chat")).strip().lower()
        msgs = _responses_input_to_messages(body.get("input")) if is_responses_input else raw_msgs
        eff_sid = sid if (sid and sid != "-") else "-"
        if eff_sid == "-":
            conv_anchor = compute_conv_id(msgs, body.get("input"), body.get("instructions"), key_name=key_name)
            if conv_anchor and conv_anchor != "-":
                eff_sid = f"gw-{conv_anchor}"
        if est_tokens is not None:
            eff_est_tok = max(0, int(est_tokens))
        else:
            eff_est_tok = sum(len(_extract_text(m.get("content"))) for m in msgs if isinstance(m, dict)) // 3
        req_low = str(requested_model or "").strip().lower()
        meta = {
            "sid": eff_sid, "sticky": False, "effort": None, "effort_field": "", "score": None, "reason": "",
            "output_budget": None, "client_tiny_cap": False, "virtual_profile": None,
            "no_thinking_budget": False, "budget_stripped": False,
            "effort_blocked": False, "effort_blocked_from": "", "effort_blocked_to": "",
            "effort_forced": bool(force_effort),
        }

        # 虚拟档位预设（叠加模型画像的 virtual_overrides）
        vp_cfg = None
        if req_low in self.virtual_profiles:
            vp_cfg = copy.deepcopy(self.virtual_profiles[req_low])
            ov = (self.profile.get("virtual_overrides") or {}).get(req_low) or {}
            vp_cfg.update(ov)
            meta["virtual_profile"] = req_low

        # 内联 /think /nothink 指令（仅检查最后一条真实人类 user 消息）
        inline_mode = None
        for m in reversed(msgs):
            if isinstance(m, dict) and m.get("role") == "user":
                txt = _extract_text(m.get("content"))
                if _is_injected_block(txt):
                    continue
                if _INLINE_NOTHINK_RE.search(txt):
                    inline_mode = "nothink"
                elif _INLINE_THINK_RE.search(txt):
                    inline_mode = "think"
                break

        raw_mt = body.get("max_tokens") if body.get("max_tokens") is not None else body.get("max_completion_tokens")
        if raw_mt is not None:
            try:
                mt_i = int(raw_mt)
                meta["output_budget"] = max(1, mt_i)
                if mt_i < 256 and not body.get("reasoning_budget_tokens"):
                    meta["client_tiny_cap"] = True
            except Exception:
                pass

        forced_thinking = bool(self.profile.get("forced_thinking"))
        no_thinking_budget = bool(self.profile.get("disable_thinking_budget") or forced_thinking)
        meta["no_thinking_budget"] = no_thinking_budget
        lock_effort = bool(self.profile.get("lock_session_effort"))
        lock_initial_effort = str(self.profile.get("lock_initial_effort") or "").strip().lower()
        default_effort = str(self.profile.get("default_reasoning_effort") or "").strip().lower() or "high"
        sampling_cfg = self.profile.get("sampling") if isinstance(self.profile.get("sampling"), dict) else {}
        drop_top_k = bool(sampling_cfg.get("drop_top_k"))

        ctk = body.get("chat_template_kwargs")
        if not isinstance(ctk, dict):
            ctk = {}
        anth_th = body.get("thinking") if isinstance(body.get("thinking"), dict) else None
        anth_oc = body.get("output_config") if isinstance(body.get("output_config"), dict) else None
        anth_effort = anth_oc.get("effort") if (anth_oc is not None and anth_oc.get("effort") is not None and str(anth_oc.get("effort")).strip() != "") else None
        anth_effort_off = (anth_effort is not None and str(anth_effort).strip().lower() in ("none", "off"))
        resp_reasoning = body.get("reasoning") if isinstance(body.get("reasoning"), dict) else None
        resp_effort = resp_reasoning.get("effort") if (resp_reasoning is not None and resp_reasoning.get("effort") is not None and str(resp_reasoning.get("effort")).strip() != "") else None
        resp_effort_off = (resp_effort is not None and str(resp_effort).strip().lower() in ("none", "off"))
        chat_effort = body.get("reasoning_effort") if (body.get("reasoning_effort") is not None and str(body.get("reasoning_effort")).strip() != "") else None
        chat_effort_off = (chat_effort is not None and str(chat_effort).strip().lower() in ("none", "off"))
        base_thinking_disabled = (
            inline_mode == "nothink"
            or ctk.get("enable_thinking") is False
            or body.get("enable_thinking") is False
            or (anth_th is not None and anth_th.get("type") == "disabled")
            or (vp_cfg is not None and vp_cfg.get("enable_thinking") is False)
        )
        effort_off_flag = chat_effort_off or resp_effort_off or anth_effort_off
        thinking_disabled = base_thinking_disabled or effort_off_flag
        if forced_thinking:
            base_thinking_disabled = False
            thinking_disabled = False
            if ctk.get("enable_thinking") is False:
                ctk.pop("enable_thinking", None)
            if body.get("enable_thinking") is False:
                body.pop("enable_thinking", None)
            if inline_mode == "think":
                ctk["enable_thinking"] = True
                body["enable_thinking"] = True
                body["chat_template_kwargs"] = ctk
        elif inline_mode == "nothink":
            ctk["enable_thinking"] = False
            body["enable_thinking"] = False
            body["reasoning_effort"] = "off"
            body["chat_template_kwargs"] = ctk
        elif inline_mode == "think":
            ctk["enable_thinking"] = True
            body["enable_thinking"] = True
            body["chat_template_kwargs"] = ctk
            base_thinking_disabled = False
            thinking_disabled = False

        # 采纳社区修复：画像配置 preserve_thinking: true 且未显式剥离时强制保留历史思考；强制思考画像无条件保留
        strip_env = os.environ.get("STRATA_STRIP_THINKING", "0") == "1"
        if forced_thinking:
            ctk["preserve_thinking"] = True
            body["chat_template_kwargs"] = ctk
        elif self.profile.get("preserve_thinking") and not strip_env:
            ctk["preserve_thinking"] = True
            body["chat_template_kwargs"] = ctk
        elif strip_env and not is_responses_input:
            self._strip_hist_thinking(raw_msgs)

        # 显式 X-Task-Type 优先，其次虚拟档位，其次多维分类器 v8.0
        task = None
        h_low = (task_header or "").strip().lower()
        for tname, keys in TASK_ALIAS.items():
            if h_low and (h_low == tname or any(k in h_low for k in keys)):
                task = tname
                break

        default_mt = int(self.profile.get("default_max_tokens") or 24576)
        if task and task in (self.profile.get("task_matrix") or {}):
            fields = dict(self.profile["task_matrix"][task])
            meta["reason"] = f"显式头({task})"
        elif vp_cfg is not None:
            task = f"profile:{req_low}"
            fields = {
                "temperature": sampling_cfg.get("temperature", vp_cfg.get("temperature", 0.7)) if sampling_cfg else vp_cfg.get("temperature", 0.7),
                "top_p": sampling_cfg.get("top_p", vp_cfg.get("top_p", 0.9)) if sampling_cfg else vp_cfg.get("top_p", 0.9),
                "top_k": None if drop_top_k else (self.profile.get("sampling_thinking") or {}).get("top_k", 20),
                "min_p": sampling_cfg.get("min_p", 0.0) if sampling_cfg else 0.0,
                "presence_penalty": None if sampling_cfg else vp_cfg.get("presence_penalty", 0.3),
                "reasoning_effort": vp_cfg.get("effort", "low"),
                "reasoning_budget_tokens": 0 if no_thinking_budget else vp_cfg.get("budget", 4096),
                "max_tokens": default_mt,
            }
            meta["reason"] = f"虚拟档位({req_low})"
        else:
            dyn_label, dyn_ef, dyn_bg, dyn_sc, dyn_why = self.classify(msgs)
            meta["score"] = dyn_sc
            meta["reason"] = dyn_why
            dyn_ef = cm.normalize_effort_for_profile(dyn_ef, self.profile) or (default_effort if forced_thinking else dyn_ef)
            _ef0, _bg0, tp, top_p, pp = self._get_spec(dyn_label)
            task = f"auto:{dyn_label}"
            samp_base = (self.profile.get("sampling_non_thinking") if thinking_disabled else self.profile.get("sampling_thinking")) or {}
            fields = {
                "temperature": sampling_cfg.get("temperature", tp) if sampling_cfg else (samp_base.get("temperature", tp) if thinking_disabled else tp),
                "top_p": sampling_cfg.get("top_p", top_p) if sampling_cfg else (samp_base.get("top_p", top_p) if thinking_disabled else top_p),
                "top_k": None if drop_top_k else samp_base.get("top_k", 20),
                "min_p": sampling_cfg.get("min_p", samp_base.get("min_p", 0.0)) if sampling_cfg else samp_base.get("min_p", 0.0),
                "presence_penalty": None if sampling_cfg else (samp_base.get("presence_penalty", pp) if thinking_disabled else pp),
                "reasoning_effort": "off" if thinking_disabled else dyn_ef,
                "reasoning_budget_tokens": 0 if (thinking_disabled or no_thinking_budget) else dyn_bg,
                "max_tokens": default_mt,
            }

        # 统一会话级 Sticky Effort 护栏：同时覆盖自适应路由与客户端隐式/交替传入的 effort 字段（含 none/off）
        if vp_cfg is None and not base_thinking_disabled:
            inline_override = (inline_mode is not None)
            if eff_proto == "anthropic" and anth_effort is not None:
                raw_cand, explicit_src = anth_effort, True
            elif eff_proto == "responses" and resp_effort is not None:
                raw_cand, explicit_src = resp_effort, True
            elif chat_effort is not None:
                raw_cand, explicit_src = chat_effort, True
            elif resp_effort is not None:
                raw_cand, explicit_src = resp_effort, True
            else:
                raw_cand, explicit_src = fields.get("reasoning_effort"), False

            if thinking_disabled:
                cand_norm = str(raw_cand or "off").strip().lower()
            else:
                cand_norm = cm.normalize_effort_for_profile(raw_cand, self.profile) or (default_effort if forced_thinking else str(raw_cand or "").strip().lower())
            cand_bg = 0 if (thinking_disabled or no_thinking_budget) else int(body.get("reasoning_budget_tokens") or fields.get("reasoning_budget_tokens") or 0)

            if force_effort or inline_override:
                resolved_ef, resolved_bg, _stuck, _blocked, prev_ef = self._resolve_sticky(
                    eff_sid, cand_norm, cand_bg,
                    lock_mode=lock_effort, msg_count=len(msgs),
                    default_effort=default_effort,
                    initial_effort="",
                    est_tokens=eff_est_tok, force_effort=True,
                )
                if force_effort and prev_ef != resolved_ef:
                    meta["reason"] = f"{meta['reason']}|强制切换({prev_ef or '-'}->{resolved_ef})".strip("|")
                    LOG.write_line(
                        "gateway",
                        f"[CACHE] 显式强制切换 effort sid={eff_sid}: {prev_ef or '-'} -> {resolved_ef} "
                        f"(绕过 Sticky 保护)",
                    )
            else:
                prev_known = False
                if lock_effort and self.sticky_enabled and eff_sid and eff_sid != "-":
                    with self._lock:
                        prev_known = eff_sid in self._conv_effort
                use_init = lock_initial_effort if not explicit_src else ""
                auto_anchor_cand = "" if (lock_effort and not explicit_src and not prev_known and (bool(lock_initial_effort) or len(msgs) >= self.lock_min_msgs or eff_est_tok >= self.lock_min_tokens)) else cand_norm
                resolved_ef, resolved_bg, stuck, blocked, prev_ef = self._resolve_sticky(
                    eff_sid, auto_anchor_cand, cand_bg,
                    lock_mode=lock_effort, msg_count=len(msgs),
                    default_effort=default_effort,
                    initial_effort=use_init,
                    est_tokens=eff_est_tok, force_effort=False, allow_upgrade=True,
                )
                meta["sticky"] = stuck
                if blocked:
                    meta["effort_blocked"] = True
                    meta["effort_blocked_from"] = cand_norm
                    meta["effort_blocked_to"] = resolved_ef
                    meta["reason"] = f"{meta['reason']}|拦截抖动({cand_norm}->{resolved_ef})".strip("|")
                    if effort_off_flag and _EFFORT_RANK.get(str(resolved_ef).lower(), 0) > 0:
                        thinking_disabled = False
                    fields["reasoning_effort"] = resolved_ef
                    fields["reasoning_budget_tokens"] = resolved_bg
                    if chat_effort is not None:
                        body["reasoning_effort"] = resolved_ef
                        chat_effort = resolved_ef
                        chat_effort_off = False
                    if resp_effort is not None:
                        r_out = dict(resp_reasoning) if isinstance(resp_reasoning, dict) else {}
                        r_out["effort"] = resolved_ef
                        body["reasoning"] = r_out
                        resp_reasoning = r_out
                        resp_effort = resolved_ef
                        resp_effort_off = False
                    if anth_effort is not None:
                        oc_out = dict(anth_oc) if isinstance(anth_oc, dict) else {}
                        oc_out["effort"] = resolved_ef
                        body["output_config"] = oc_out
                        anth_oc = oc_out
                        anth_effort = resolved_ef
                        anth_effort_off = False
                    LOG.write_line(
                        "gateway",
                        f"[CACHE] 已拦截 effort 抖动 sid={eff_sid}: 保留 {resolved_ef} 以保护 KV 缓存 "
                        f"(拦截 {cand_norm}->{resolved_ef}, lock={'session' if lock_effort else f'tok={eff_est_tok},n={len(msgs)}'})",
                    )
                else:
                    if not explicit_src and not thinking_disabled:
                        fields["reasoning_effort"] = resolved_ef
                        fields["reasoning_budget_tokens"] = resolved_bg
                    if lock_effort and not explicit_src and not prev_known and (bool(lock_initial_effort) or len(msgs) >= self.lock_min_msgs or eff_est_tok >= self.lock_min_tokens):
                        meta["sticky"] = True
                        meta["reason"] = f"多轮缓存锚定({resolved_ef})"

        # 按协议原生字段落位 effort，避免 /v1/messages 与 /v1/responses 静默丢弃顶层 reasoning_effort
        if eff_proto == "anthropic":
            if anth_effort is not None and not thinking_disabled:
                norm = cm.normalize_effort_for_profile(anth_effort, self.profile)
                if not norm and forced_thinking:
                    norm = default_effort
                eff_out = norm or str(anth_effort)
                oc_out = dict(anth_oc) if anth_oc is not None else {}
                oc_out["effort"] = eff_out
                body["output_config"] = oc_out
                if vp_cfg is not None:
                    self._remember(eff_sid, eff_out, 0)
                meta["effort"] = eff_out
                meta["effort_field"] = "output_config.effort"
            elif not thinking_disabled:
                ef_val = cm.normalize_effort_for_profile(fields.get("reasoning_effort"), self.profile)
                if not ef_val and forced_thinking:
                    ef_val = default_effort
                if ef_val:
                    oc_out = dict(anth_oc) if anth_oc is not None else {}
                    oc_out["effort"] = ef_val
                    body["output_config"] = oc_out
                    meta["effort"] = ef_val
                    meta["effort_field"] = "output_config.effort"
                if not no_thinking_budget and body.get("reasoning_budget_tokens") is None and fields.get("reasoning_budget_tokens"):
                    body["reasoning_budget_tokens"] = int(fields["reasoning_budget_tokens"])
            else:
                meta["effort"] = str(anth_effort) if anth_effort_off else "off"
                meta["effort_field"] = "output_config.effort" if anth_effort_off else ""
            body.pop("reasoning_effort", None)
        elif eff_proto == "responses":
            if resp_effort is not None and not thinking_disabled:
                norm = cm.normalize_effort_for_profile(resp_effort, self.profile)
                if forced_thinking:
                    norm = norm or default_effort
                    r_out = dict(resp_reasoning) if resp_reasoning is not None else {}
                    r_out["effort"] = norm
                    body["reasoning"] = r_out
                    if vp_cfg is not None:
                        self._remember(eff_sid, norm, 0)
                    meta["effort"] = norm
                else:
                    norm = norm or str(resp_effort)
                    if vp_cfg is not None:
                        self._remember(eff_sid, norm, body.get("reasoning_budget_tokens") or 0)
                    meta["effort"] = str(resp_effort)
                meta["effort_field"] = "reasoning.effort"
            elif not thinking_disabled:
                ef_val = cm.normalize_effort_for_profile(fields.get("reasoning_effort"), self.profile)
                if not ef_val and forced_thinking:
                    ef_val = default_effort
                if ef_val:
                    r_out = dict(resp_reasoning) if resp_reasoning is not None else {}
                    r_out["effort"] = ef_val
                    body["reasoning"] = r_out
                    meta["effort"] = ef_val
                    meta["effort_field"] = "reasoning.effort"
                if not no_thinking_budget and body.get("reasoning_budget_tokens") is None and fields.get("reasoning_budget_tokens"):
                    body["reasoning_budget_tokens"] = int(fields["reasoning_budget_tokens"])
            else:
                meta["effort"] = str(resp_effort) if resp_effort_off else "off"
                meta["effort_field"] = "reasoning.effort" if resp_effort_off else ""
            if chat_effort is None:
                body.pop("reasoning_effort", None)
            elif not thinking_disabled:
                norm_c = cm.normalize_effort_for_profile(chat_effort, self.profile)
                if not norm_c and forced_thinking:
                    norm_c = default_effort
                if norm_c:
                    body["reasoning_effort"] = norm_c
        elif body.get("reasoning_effort") is not None and not thinking_disabled:
            norm = cm.normalize_effort_for_profile(body["reasoning_effort"], self.profile)
            if not norm and forced_thinking:
                norm = default_effort
            if norm:
                body["reasoning_effort"] = norm
            if forced_thinking and resp_effort is not None:
                r_out = dict(resp_reasoning) if isinstance(resp_reasoning, dict) else {}
                r_out["effort"] = cm.normalize_effort_for_profile(resp_effort, self.profile) or default_effort
                body["reasoning"] = r_out
            if vp_cfg is not None:
                self._remember(eff_sid, body["reasoning_effort"], 0 if no_thinking_budget else (body.get("reasoning_budget_tokens") or 0))
            meta["effort"] = body["reasoning_effort"]
            meta["effort_field"] = "reasoning_effort"
        elif resp_effort is not None and not thinking_disabled:
            norm = cm.normalize_effort_for_profile(resp_effort, self.profile)
            if forced_thinking:
                norm = norm or default_effort
                r_out = dict(resp_reasoning) if isinstance(resp_reasoning, dict) else {}
                r_out["effort"] = norm
                body["reasoning"] = r_out
                if vp_cfg is not None:
                    self._remember(eff_sid, norm, 0)
                meta["effort"] = norm
            else:
                # 尊重并原样保留 Responses 客户端显式传入的 reasoning.effort（未被 Sticky 拦截时）
                norm = norm or str(resp_effort)
                if vp_cfg is not None:
                    self._remember(eff_sid, norm, body.get("reasoning_budget_tokens") or 0)
                meta["effort"] = str(resp_effort)
            meta["effort_field"] = "reasoning.effort"
        elif not thinking_disabled:
            ef_val = cm.normalize_effort_for_profile(fields.get("reasoning_effort"), self.profile)
            if not ef_val and forced_thinking:
                ef_val = default_effort
            if ef_val:
                body["reasoning_effort"] = ef_val
                meta["effort"] = ef_val
                meta["effort_field"] = "reasoning_effort"
            if not no_thinking_budget and body.get("reasoning_budget_tokens") is None and fields.get("reasoning_budget_tokens"):
                body["reasoning_budget_tokens"] = int(fields["reasoning_budget_tokens"])
        else:
            if chat_effort_off and not forced_thinking:
                norm_off = cm.normalize_effort_for_profile(chat_effort, self.profile) or "off"
                body["reasoning_effort"] = norm_off
                meta["effort"] = norm_off
                meta["effort_field"] = "reasoning_effort"
            else:
                meta["effort"] = str(resp_effort) if resp_effort_off else "off"

        if no_thinking_budget:
            stripped_bg = False
            for bk in ("reasoning_budget_tokens", "thinking_budget", "thinking_budget_tokens", "thinking_token_budget"):
                if bk in body:
                    body.pop(bk, None)
                    stripped_bg = True
            if isinstance(body.get("thinking"), dict):
                th_out = dict(body["thinking"])
                if "budget_tokens" in th_out:
                    th_out.pop("budget_tokens", None)
                    stripped_bg = True
                if forced_thinking and th_out.get("type") == "disabled":
                    th_out["type"] = "enabled"
                    stripped_bg = True
                body["thinking"] = th_out
            meta["budget_stripped"] = stripped_bg

        for k in ("temperature", "top_p", "top_k", "min_p", "presence_penalty"):
            if drop_top_k and k == "top_k":
                body.pop("top_k", None)
                continue
            if body.get(k) is None and fields.get(k) is not None:
                body[k] = fields[k]
        if meta["output_budget"] is None:
            meta["output_budget"] = int(fields.get("max_tokens", default_mt))
        if body.get("max_tokens") is None and body.get("max_completion_tokens") is None and not (is_responses_input and body.get("max_output_tokens") is not None):
            body["max_tokens"] = int(fields.get("max_tokens", default_mt))
        return task, meta

    @staticmethod
    def _strip_hist_thinking(msgs):
        keep_latest = True
        for m in reversed(msgs):
            if not isinstance(m, dict) or m.get("role") != "assistant":
                continue
            if keep_latest:
                keep_latest = False
                continue
            m.pop("reasoning_content", None)
            c = m.get("content")
            if isinstance(c, list):
                m["content"] = [p for p in c if not (isinstance(p, dict) and p.get("type") in ("thinking", "reasoning"))]


_FLOOR_TOOL_ENG_TASKS = frozenset({
    "agent_tool", "agent_tool_err", "deep_engineering", "coding_standard",
    "math_algorithm", "tools", "coding", "math",
})


def resolve_output_floor_config(gateway_cfg, env=None):
    """读取 gateway.output_floor 配置，优先级：环境变量 > node.patch.json/node.local.json > 默认值。"""
    environ = os.environ if env is None else env
    raw = (gateway_cfg or {}).get("output_floor") if isinstance(gateway_cfg, dict) else None
    cfg = raw if isinstance(raw, dict) else {}

    def _int_or(val, default, floor=256):
        try:
            return max(floor, int(val))
        except (TypeError, ValueError):
            return default

    enabled = bool(cfg.get("enabled", True))
    raw_en = str(environ.get("STRATA_MT_FLOOR") or "").strip().lower()
    if raw_en in ("0", "false", "off", "no"):
        enabled = False
    elif raw_en in ("1", "true", "yes", "on"):
        enabled = True

    low_tokens = _int_or(cfg.get("low_tokens", 8192), 8192)
    if str(environ.get("STRATA_MT_FLOOR_LOW") or "").strip():
        low_tokens = _int_or(environ.get("STRATA_MT_FLOOR_LOW"), low_tokens)

    high_tokens = _int_or(cfg.get("high_tokens", 12288), 12288)
    if str(environ.get("STRATA_MT_FLOOR_HIGH") or "").strip():
        high_tokens = _int_or(environ.get("STRATA_MT_FLOOR_HIGH"), high_tokens)

    max_tokens = _int_or(cfg.get("max_tokens", 16384), 16384)
    if str(environ.get("STRATA_MT_FLOOR_MAX") or "").strip():
        max_tokens = _int_or(environ.get("STRATA_MT_FLOOR_MAX"), max_tokens)

    return {
        "enabled": enabled,
        "low_tokens": low_tokens,
        "high_tokens": high_tokens,
        "max_tokens": max_tokens,
        "min_input_tokens": _int_or(cfg.get("min_input_tokens", 256), 256, floor=1),
        "min_prompt_tokens": _int_or(cfg.get("min_prompt_tokens", 4096), 4096, floor=0),
        "allow_low_tool_floor": bool(cfg.get("allow_low_tool_floor", True)),
    }


def decouple_thinking_output(body, n_ctx, est_prompt_tok, meta, pruning_cfg=None, prio=1, output_floor_cfg=None, channel="self", task_label=""):
    """按实时 slot_ctx 缩放解耦思考预算与正文输出预算（保留客户端 <256 热身保护与受控保底抬升）。"""
    if not isinstance(body, dict):
        return 0, 0, False
    if meta.get("client_tiny_cap"):
        mt = int(body.get("max_tokens") or body.get("max_completion_tokens") or 0)
        return mt, mt, False
    pcfg = pruning_cfg or {}
    max_out_cap = max(8192, int(os.environ.get("STRATA_MAX_OUTPUT_CAP") or pcfg.get("max_output_cap", 65536)))
    max_tot_cap = max(16384, int(os.environ.get("STRATA_MAX_TOTAL_CAP") or pcfg.get("max_total_cap", 114688)))

    ctk = body.get("chat_template_kwargs")
    anth_th = body.get("thinking") if isinstance(body.get("thinking"), dict) else None
    eff_lv = str(meta.get("effort") or "").strip().lower()
    thinking_disabled = (
        (isinstance(ctk, dict) and ctk.get("enable_thinking") is False)
        or body.get("enable_thinking") is False
        or (anth_th is not None and anth_th.get("type") == "disabled")
        or eff_lv in ("off", "none")
    )
    n_ctx = max(8192, int(n_ctx or 131072))
    safe_out_cap = min(max_out_cap, max(2048, int(n_ctx * 0.45)))
    raw_out = meta.get("output_budget") or body.get("max_tokens") or body.get("max_completion_tokens") or 24576
    raw_out_i = int(raw_out)
    out_budget = min(max(256, raw_out_i), safe_out_cap)
    body.pop("max_completion_tokens", None)

    think_budget = 0
    if not thinking_disabled and not meta.get("no_thinking_budget"):
        if body.get("reasoning_budget_tokens"):
            try:
                think_budget = max(think_budget, int(body["reasoning_budget_tokens"]))
            except Exception:
                pass
        if anth_th and anth_th.get("type") == "enabled" and anth_th.get("budget_tokens"):
            try:
                think_budget = max(think_budget, int(anth_th["budget_tokens"]))
            except Exception:
                pass

    ctx_rem = max(2048, n_ctx - max(0, int(est_prompt_tok or 0)) - 2048)
    total_cap = min(max_tot_cap, max(4096, int(n_ctx * 0.65)), ctx_rem)
    if think_budget > 0:
        min_ratio = (think_budget * 4 + 2) // 3 + 512
        desired = max(out_budget + think_budget, min_ratio)
        if desired <= total_cap:
            body["max_tokens"] = desired
        else:
            guar_out = min(out_budget, max(2048, total_cap // 3))
            avail_think = min(think_budget, max(512, total_cap - guar_out), max(512, int(total_cap * 0.75)))
            body["max_tokens"] = total_cap
            if body.get("reasoning_budget_tokens") is not None:
                body["reasoning_budget_tokens"] = avail_think
            if anth_th and anth_th.get("type") == "enabled" and anth_th.get("budget_tokens") is not None:
                anth_th["budget_tokens"] = avail_think
        return out_budget, int(body["max_tokens"]), True

    cur_mt = min(out_budget, ctx_rem)
    floor_cfg = output_floor_cfg if isinstance(output_floor_cfg, dict) else resolve_output_floor_config(None)
    vp = str(meta.get("virtual_profile") or "").strip().lower()
    blocked = bool(meta.get("effort_blocked"))
    no_bg = bool(meta.get("no_thinking_budget"))
    task_core = str(task_label or "").strip().lower()
    if task_core.startswith("auto:"):
        task_core = task_core[5:]
    eligible_base = (
        bool(floor_cfg.get("enabled", True))
        and str(channel or "self").strip().lower() == "self"
        and raw_out_i >= int(floor_cfg.get("min_input_tokens", 256))
        and not thinking_disabled
        and not meta.get("effort_forced")
        and vp != "strata-nothink"
        and not (vp == "strata-fast" and not blocked)
    )
    if eligible_base:
        is_high = eff_lv in ("high", "xhigh", "max")
        is_low_tool = (
            bool(floor_cfg.get("allow_low_tool_floor", True))
            and eff_lv == "low"
            and task_core in _FLOOR_TOOL_ENG_TASKS
            and max(0, int(est_prompt_tok or 0)) >= int(floor_cfg.get("min_prompt_tokens", 4096))
        )
        if (no_bg and (is_high or is_low_tool)) or ((not no_bg) and blocked and is_high):
            if eff_lv in ("xhigh", "max"):
                target_floor = int(floor_cfg.get("max_tokens", 16384))
            elif eff_lv in ("medium", "high"):
                target_floor = int(floor_cfg.get("high_tokens", 12288))
            else:
                target_floor = int(floor_cfg.get("low_tokens", 8192))
            new_mt = min(total_cap, target_floor)
            if new_mt > cur_mt:
                body["max_tokens"] = new_mt
                meta["mt_floor_from"] = cur_mt
                meta["mt_floor_to"] = new_mt
                return out_budget, new_mt, False

    body["max_tokens"] = cur_mt
    return out_budget, cur_mt, False


# ============================================================
#  8. 四路死循环检测 + 软折叠逃逸与写盘 shell 豁免
# ============================================================
TEXT_LOOP_RATIO = 0.78
TEXT_LOOP_MIN_CHARS = 20
TEXT_LOOP_KEEP = 12
_RESP_ERR_RE = re.compile(
    r"(?:^fatal error:|incompatible payload|rejected before execution|unavailable tool|"
    r"unknown tool|no such tool|does not exist|tool .* failed|^exit code:\s*[1-9]\d*|command timed out)",
    re.I,
)
_SHELL_TOOLS = {"terminal", "execute_code", "bash", "shell", "run_command", "process_manage"}
_MUTATING_TOOLS = {"edit", "write", "write_file", "edit_file", "apply_edits", "apply_patch", "multi_edit", "notebook_edit", "patch", "skill_manage", "memory"}
_SHELL_WRITE_RE = re.compile(
    r">>|>|<<|--in-place|\b(mkdir|touch|mv|cp|rm|tee|sed|awk|patch|git|curl|wget|scp|rsync|tar|unzip|pip|npm|uv)\b"
    r"|write_file|open\s*\(|\.write\s*\(|shutil\.|os\.(remove|rename|makedirs|mkdir)|Set-Content|Out-File|New-Item",
    re.I,
)


def _norm_text_loop(t, keep=400):
    t = re.sub(r"[\s\u3000]+", "", t or "")
    t = re.sub(r"[，。！？、；：,.!?;:\"'“”‘’（）()\[\]【】<>《》\-—_~`…·|/\\*#>]+", "", t)
    return t[:keep]


def _sim_text_loop(a, b):
    if not a or not b or len(a) < TEXT_LOOP_MIN_CHARS or len(b) < TEXT_LOOP_MIN_CHARS:
        return 0.0
    return difflib.SequenceMatcher(None, a[-400:], b[-400:]).ratio()


def _is_anth_tool_result_only(msg):
    """判定 Anthropic user 消息是否仅包含 tool_result 块（无其他非注入文本）。"""
    if not isinstance(msg, dict) or msg.get("role") != "user":
        return False
    c = msg.get("content")
    if not isinstance(c, list) or not c:
        return False
    saw_tr = False
    for b in c:
        if not isinstance(b, dict):
            return False
        bt = b.get("type")
        if bt == "tool_result":
            saw_tr = True
        elif bt == "text" and _is_injected_block(str(b.get("text") or "")):
            continue
        else:
            return False
    return saw_tr


def _collect_tool_runs(msgs, limit=40):
    sigs, names = [], []
    for m in reversed(msgs or []):
        if not isinstance(m, dict):
            continue
        role = m.get("role")
        if role in ("tool", "function"):
            continue
        if role == "user":
            if _is_anth_tool_result_only(m) or _is_injected_block(_extract_text(m.get("content"))):
                continue
            break
        if role == "assistant":
            out_sig, out_names = [], []
            tcs = m.get("tool_calls")
            if isinstance(tcs, list) and tcs:
                for tc in tcs:
                    if not isinstance(tc, dict):
                        continue
                    fn = tc.get("function") if isinstance(tc.get("function"), dict) else tc
                    nm = fn.get("name")
                    out_sig.append([nm, fn.get("arguments")])
                    if nm and nm not in out_names:
                        out_names.append(nm)
            elif isinstance(m.get("content"), list):
                for b in m["content"]:
                    if isinstance(b, dict) and b.get("type") == "tool_use":
                        nm = b.get("name")
                        out_sig.append([nm, b.get("input")])
                        if nm and nm not in out_names:
                            out_names.append(nm)
            if not out_sig:
                break
            sigs.append(json.dumps(out_sig, ensure_ascii=False, sort_keys=True))
            names.append(out_names)
            if len(sigs) >= limit:
                break
    return sigs, names


def detect_tool_loop(msgs):
    sigs, _ = _collect_tool_runs(msgs)
    if not sigs:
        return None, 0
    run = 1
    for s in sigs[1:]:
        if s == sigs[0]:
            run += 1
        else:
            break
    return sigs[0], run


def detect_tool_name_loop(msgs):
    _, names = _collect_tool_runs(msgs)
    if not names or not names[0]:
        return None, 0
    run = 1
    for ns in names[1:]:
        if ns == names[0]:
            run += 1
        else:
            break
    return "/".join(names[0]), run


def detect_assistant_text_loop(msgs):
    """difflib 0.78 助手正文复读检测（兼容单句与 A/B 交替复读）。"""
    bodies = []
    for m in reversed(msgs or []):
        if not isinstance(m, dict):
            continue
        role = m.get("role")
        if role == "user":
            if _is_injected_block(_extract_text(m.get("content"))):
                continue
            break
        if role != "assistant":
            continue
        txt = _extract_text(m.get("content"))
        if txt.strip() and not _is_injected_block(txt):
            bodies.append(txt)
            if len(bodies) >= TEXT_LOOP_KEEP:
                break
    if len(bodies) < 3:
        return 0, "", 0
    bodies.reverse()
    norms = [_norm_text_loop(b) for b in bodies]
    tail = [len(norms) - 1]
    variants = {norms[-1]}
    for k in range(len(norms) - 2, -1, -1):
        cand = norms[k]
        if len(cand) < TEXT_LOOP_MIN_CHARS:
            break
        best = max((_sim_text_loop(cand, norms[j]) for j in tail[-4:]), default=0.0)
        if best < TEXT_LOOP_RATIO:
            break
        tail.append(k)
        variants.add(cand)
    if len(tail) < 3:
        return 0, "", 0
    return len(tail), bodies[-1][:120], len(variants)


FUNCTIONS_EXEC_CUSTOM_HINT = (
    'Tool schema note: Call functions.exec as a custom tool '
    '(namespace="functions", name="exec") with raw JavaScript code calling '
    'tools.exec_command(...), NOT as a JSON function_call like {"command": "..."}.'
)


def _resp_output_text(val):
    if isinstance(val, str):
        return val
    if isinstance(val, (list, dict)):
        return _extract_text(val) or json.dumps(val, ensure_ascii=False)
    return str(val or "")


def _responses_input_to_messages(inp):
    """将 /v1/responses input 转为只读消息视图供难度引擎分类（不写回请求体）。"""
    if isinstance(inp, str):
        return [{"role": "user", "content": inp}] if inp.strip() else []
    if not isinstance(inp, list):
        return []
    out = []
    for item in inp:
        if not isinstance(item, dict):
            continue
        t = item.get("type")
        if t == "reasoning":
            continue
        if t in ("function_call", "custom_tool_call"):
            raw_name = item.get("name") or ""
            ns = item.get("namespace")
            full_name = f"{ns}.{raw_name}" if ns and raw_name else raw_name
            payload = item.get("arguments") if t == "function_call" else item.get("input")
            out.append({
                "role": "assistant",
                "content": "",
                "tool_calls": [{"function": {"name": full_name, "arguments": payload}}],
            })
        elif t in ("function_call_output", "custom_tool_call_output"):
            out.append({"role": "tool", "content": _resp_output_text(item.get("output"))})
        elif item.get("role") in ("user", "assistant", "system", "developer", "tool", "function"):
            out.append({"role": item["role"], "content": item.get("content", "")})
    return out


def apply_responses_sampling(body, profile=None):
    """对 /v1/responses 注入稳妥默认采样（倒序跳过注入块与 reasoning，零 Prefix Cache 损耗）。"""
    if not isinstance(body, dict):
        return
    eff_profile = profile
    if eff_profile is None and body.get("model"):
        fam_id, matched = cm.match_model_profile(body.get("model"))
        if fam_id == "mistral5" or (isinstance(matched.get("sampling"), dict) and matched["sampling"].get("drop_top_k")):
            eff_profile = matched
    elif profile is not None:
        eff_profile = profile
    samp = (eff_profile or {}).get("sampling") if isinstance((eff_profile or {}).get("sampling"), dict) else None
    if samp and samp.get("drop_top_k"):
        if body.get("temperature") is None and samp.get("temperature") is not None:
            body["temperature"] = samp["temperature"]
        if body.get("top_p") is None and samp.get("top_p") is not None:
            body["top_p"] = samp["top_p"]
        if body.get("min_p") is None and samp.get("min_p") is not None:
            body["min_p"] = samp["min_p"]
        body.pop("top_k", None)
        return
    inp = body.get("input")
    is_tool_turn = False
    if isinstance(inp, list):
        for item in reversed(inp):
            if not isinstance(item, dict):
                continue
            t = item.get("type")
            if t == "reasoning":
                continue
            if item.get("role") == "user" and _is_injected_block(_extract_text(item.get("content"))):
                continue
            if t in ("function_call_output", "custom_tool_call_output"):
                is_tool_turn = True
            break
    if body.get("temperature") is None:
        body["temperature"] = (samp.get("temperature") if (samp and samp.get("temperature") is not None) else 0.7)
    if body.get("top_p") is None:
        body["top_p"] = (samp.get("top_p") if (samp and samp.get("top_p") is not None) else (0.90 if is_tool_turn else 0.95))
    if body.get("top_k") is None:
        body["top_k"] = (samp.get("top_k") if (samp and samp.get("top_k") is not None) else ((eff_profile or {}).get("sampling_thinking") or {}).get("top_k", 20))
    if body.get("min_p") is None and samp and samp.get("min_p") is not None:
        body["min_p"] = samp["min_p"]
    if body.get("presence_penalty") is None and not samp:
        body["presence_penalty"] = 0.3


_ADDITIONAL_TOOLS_META_KEYS = frozenset({"type", "role", "id", "name", "tools", "additional_tools"})
_ADDITIONAL_TOOLS_PAYLOAD_KEYS = frozenset({"content", "text", "parts", "output", "input", "arguments"})


def _is_pure_additional_tools_item(item):
    """判定 additional_tools 条目是否仅承载工具声明与元信息（无实际消息载荷）。"""
    for k, v in item.items():
        if k in _ADDITIONAL_TOOLS_META_KEYS:
            continue
        if k in _ADDITIONAL_TOOLS_PAYLOAD_KEYS and v in (None, "", []):
            continue
        return False
    return True


def _append_unique_ns_members(target_ns, members, member_seen):
    if not members:
        return
    t_list = target_ns.get("tools")
    if not isinstance(t_list, list):
        t_list = []
        target_ns["tools"] = t_list
    for m in members:
        if not isinstance(m, dict):
            continue
        mk = (m.get("type"), m.get("name"))
        if mk in member_seen:
            continue
        member_seen.add(mk)
        t_list.append(copy.deepcopy(m))


def hoist_responses_additional_tools(body):
    """将 /v1/responses input 中的 additional_tools 幂等抬升到顶层 body['tools']。"""
    if not isinstance(body, dict):
        return False
    inp = body.get("input")
    if not isinstance(inp, list) or not inp:
        return False
    if not any(isinstance(it, dict) and it.get("type") == "additional_tools" for it in inp):
        return False

    tools = None
    ns_map = {}
    seen = set()

    def _init_tools_index():
        nonlocal tools
        cur = body.get("tools")
        tools = cur if isinstance(cur, list) else []
        body["tools"] = tools
        for t in tools:
            if not isinstance(t, dict):
                continue
            t_type = t.get("type")
            t_name = t.get("name")
            if t_type == "namespace" and isinstance(t_name, str) and t_name:
                if t_name in ns_map:
                    continue
                m_seen = set()
                if isinstance(t.get("tools"), list):
                    for m in t["tools"]:
                        if isinstance(m, dict):
                            m_seen.add((m.get("type"), m.get("name")))
                ns_map[t_name] = (t, m_seen)
            else:
                seen.add((t_type, t.get("namespace") or None, t_name))

    new_inp = []
    changed = False
    for item in inp:
        if not (isinstance(item, dict) and item.get("type") == "additional_tools"):
            new_inp.append(item)
            continue
        extracted = []
        for field in ("tools", "additional_tools"):
            val = item.get(field)
            if isinstance(val, list):
                extracted.extend(t for t in val if isinstance(t, dict))
        if not extracted:
            new_inp.append(item)
            continue
        if tools is None:
            _init_tools_index()
        changed = True
        for cand in extracted:
            c_type = cand.get("type")
            c_name = cand.get("name")
            if c_type == "namespace" and isinstance(c_name, str) and c_name:
                if c_name in ns_map:
                    target_ns, m_seen = ns_map[c_name]
                    members = cand.get("tools") if isinstance(cand.get("tools"), list) else []
                    _append_unique_ns_members(target_ns, members, m_seen)
                else:
                    new_ns = copy.deepcopy(cand)
                    raw_members = new_ns.get("tools") if isinstance(new_ns.get("tools"), list) else None
                    m_seen = set()
                    if raw_members is not None:
                        dedup_members = []
                        for m in raw_members:
                            if not isinstance(m, dict):
                                dedup_members.append(m)
                                continue
                            mk = (m.get("type"), m.get("name"))
                            if mk in m_seen:
                                continue
                            m_seen.add(mk)
                            dedup_members.append(m)
                        new_ns["tools"] = dedup_members
                    tools.append(new_ns)
                    ns_map[c_name] = (new_ns, m_seen)
            else:
                key = (c_type, cand.get("namespace") or None, c_name)
                if key in seen:
                    continue
                seen.add(key)
                tools.append(copy.deepcopy(cand))
        if not _is_pure_additional_tools_item(item):
            new_inp.append(item)

    if not changed:
        return False
    body["input"] = new_inp
    return True


def _has_custom_functions_exec(tools_obj, inherited_ns=""):
    if not isinstance(tools_obj, list):
        return False
    for t in tools_obj:
        if not isinstance(t, dict):
            continue
        t_type = str(t.get("type") or "")
        if t_type == "namespace" and isinstance(t.get("tools"), list):
            if _has_custom_functions_exec(t["tools"], inherited_ns=str(t.get("name") or inherited_ns)):
                return True
            continue
        ns = str(t.get("namespace") or inherited_ns)
        if ns == "functions" and str(t.get("name") or "") == "exec" and t_type == "custom":
            desc = str(t.get("description") or "")
            fmt = t.get("format")
            fmt_s = json.dumps(fmt, ensure_ascii=False) if isinstance(fmt, (dict, list)) else str(fmt or "")
            blob = f"{desc} {fmt_s}".lower()
            if "tools.exec_command" in blob or "lark" in blob:
                return True
    return False


def apply_responses_custom_exec_hint(body):
    """仅当声明 functions.exec custom JS 工具时，幂等追加单行提示到 instructions 末尾。"""
    if not isinstance(body, dict):
        return False
    found = _has_custom_functions_exec(body.get("tools"))
    if not found and isinstance(body.get("input"), list):
        for item in body["input"]:
            if not isinstance(item, dict):
                continue
            if _has_custom_functions_exec(item.get("additional_tools")):
                found = True
                break
            if item.get("type") == "additional_tools" and _has_custom_functions_exec(item.get("tools")):
                found = True
                break
    if not found:
        return False
    instr = body.get("instructions")
    if instr is None:
        body["instructions"] = FUNCTIONS_EXEC_CUSTOM_HINT
        return True
    if not isinstance(instr, str):
        return False
    if FUNCTIONS_EXEC_CUSTOM_HINT in instr:
        return False
    body["instructions"] = (instr.rstrip() + "\n" + FUNCTIONS_EXEC_CUSTOM_HINT) if instr.strip() else FUNCTIONS_EXEC_CUSTOM_HINT
    return True


def apply_static_system_inject(
    body,
    profile=None,
    profiles_doc=None,
    proto="chat",
    channel="self",
    client_tiny_cap=False,
    output_budget=None,
    env=None,
):
    """按固定静态规则幂等注入系统提示并自动去重（零动态变量依赖，保证多轮 KV 前缀恒定）。"""
    if not isinstance(body, dict):
        return "off"
    environ = os.environ if env is None else env
    if str(environ.get("STRATA_SYS_INJECT", "")).strip() == "0":
        return "off"
    if channel != "self" or proto == "count_tokens" or client_tiny_cap:
        return "off"

    # 极短输出上限（<= 256，排除 Responses 0/-1 无上限语义）视为探针请求，跳过注入
    for cap_val in (output_budget, body.get("max_tokens"), body.get("max_completion_tokens"), body.get("max_output_tokens")):
        if cap_val is None or isinstance(cap_val, bool):
            continue
        try:
            if 0 < int(cap_val) <= 256:
                return "off"
        except (TypeError, ValueError):
            pass

    defaults = (profiles_doc or {}).get("system_inject_defaults") if isinstance(profiles_doc, dict) else None
    if not isinstance(defaults, dict) or not defaults.get("enabled", True):
        return "off"
    candidates = []
    if isinstance(defaults.get("rules"), list):
        candidates.extend(defaults["rules"])
    extra = (profile or {}).get("system_inject_extra") if isinstance(profile, dict) else None
    if isinstance(extra, list):
        candidates.extend(extra)
    if not candidates:
        return "off"

    # 扫描目标字段与 messages/input 中的 system/developer 文本，避免与前端规则叠罗汉
    hay_parts = [
        _extract_text(body.get("instructions")),
        _extract_text(body.get("system")),
    ]
    for seq_key in ("messages", "input"):
        seq = body.get(seq_key)
        if not isinstance(seq, list):
            continue
        for item in seq:
            if isinstance(item, dict) and item.get("role") in ("system", "developer"):
                hay_parts.append(_extract_text(item.get("content")))
    haystack = "\n".join(p for p in hay_parts if p)

    to_add = []
    injected_ids = []
    dedup_count = 0
    for rule in candidates:
        if not isinstance(rule, dict):
            continue
        txt = str(rule.get("text") or "").strip()
        if not txt:
            continue
        markers = [str(m) for m in (rule.get("dedupe_markers") or []) if m]
        if any(mk in haystack for mk in markers) or txt in haystack:
            dedup_count += 1
            continue
        to_add.append(txt)
        injected_ids.append(str(rule.get("id") or f"r{len(injected_ids) + 1}"))
        haystack = f"{haystack}\n{txt}" if haystack else txt

    if not to_add:
        return "dedup" if dedup_count > 0 else "off"
    block = "\n\n".join(to_add)

    if proto == "responses":
        instr = body.get("instructions")
        if instr is None or (isinstance(instr, str) and not instr.strip()):
            body["instructions"] = block
        elif isinstance(instr, str):
            body["instructions"] = instr.rstrip() + "\n\n" + block
        else:
            return "off"
    elif proto in ("anthropic", "messages"):
        sys_val = body.get("system")
        if sys_val is None or (isinstance(sys_val, str) and not sys_val.strip()):
            body["system"] = block
        elif isinstance(sys_val, str):
            body["system"] = sys_val.rstrip() + "\n\n" + block
        elif isinstance(sys_val, list):
            sys_val.append({"type": "text", "text": block})
        else:
            return "off"
    else:
        msgs = body.get("messages")
        if not isinstance(msgs, list):
            body["messages"] = [{"role": "system", "content": block}]
        else:
            target_msg = next((m for m in msgs if isinstance(m, dict) and m.get("role") in ("system", "developer")), None)
            if target_msg is None:
                msgs.insert(0, {"role": "system", "content": block})
            else:
                content = target_msg.get("content")
                if content is None or (isinstance(content, str) and not content.strip()):
                    target_msg["content"] = block
                elif isinstance(content, str):
                    target_msg["content"] = content.rstrip() + "\n\n" + block
                elif isinstance(content, list):
                    content.append({"type": "text", "text": block})
                else:
                    return "off"

    return ",".join(injected_ids)


def check_responses_loop_block(rg, loop_warn, loop_block, text_loop_block):
    """判定 /v1/responses 四路告警与 409 硬熔断（loop_block==0 时绝不拦截 exact/error/name）。"""
    exact_n = rg["exact"][1]
    name_n = rg["name"][1]
    err_n = rg["error"][1]
    txt_n = rg["text"][0]
    warn_hit = (
        (loop_warn > 0 and (exact_n >= loop_warn or err_n >= loop_warn or txt_n >= loop_warn))
        or name_n >= 8
    )
    reasons = []
    if loop_block > 0 and exact_n >= loop_block:
        reasons.append(f"exact={exact_n}")
    if loop_block > 0 and err_n >= loop_block:
        reasons.append(f"error={err_n}")
    if loop_block > 0 and name_n >= max(45, loop_block * 9):
        reasons.append(f"name={name_n}")
    if text_loop_block > 0 and txt_n >= text_loop_block:
        reasons.append(f"text_rep={txt_n}")
    return warn_hit, bool(reasons), ", ".join(reasons)


def detect_responses_loop_guards(inp):
    empty = {"exact": (None, 0), "name": (None, 0), "error": (None, 0), "text": (0, "", 0)}
    if not isinstance(inp, list) or not inp:
        return empty
    exact_sigs, call_names, err_sigs, bodies = [], [], [], []
    scanned = 0
    for item in reversed(inp):
        if not isinstance(item, dict):
            continue
        scanned += 1
        if scanned > 200:
            break
        role, t = item.get("role"), item.get("type")
        if role == "user":
            if _is_injected_block(_extract_text(item.get("content"))):
                continue
            break
        if t in ("function_call", "custom_tool_call"):
            fn = f"{item.get('namespace')}.{item.get('name')}" if item.get("namespace") else (item.get("name") or "")
            payload = item.get("arguments") if t == "function_call" else item.get("input")
            exact_sigs.append(json.dumps([fn, payload], ensure_ascii=False, sort_keys=True))
            if fn:
                call_names.append(fn)
        elif t in ("function_call_output", "custom_tool_call_output"):
            out_s = re.sub(r"\s+", " ", _resp_output_text(item.get("output")).strip())
            sig = out_s[:160] if (out_s and (_RESP_ERR_RE.search(out_s) or out_s.lower().startswith(("error:", "fatal ")))) else None
            err_sigs.append(sig)
        elif role == "assistant" and t in (None, "message"):
            txt = _extract_text(item.get("content"))
            if txt.strip() and not _is_injected_block(txt) and len(bodies) < TEXT_LOOP_KEEP:
                bodies.append(txt)
    def _streak(seq):
        if not seq or seq[0] is None:
            return None, 0
        run = 1
        for x in seq[1:]:
            if x == seq[0]:
                run += 1
            else:
                break
        return seq[0], run
    text_hit = (0, "", 0)
    if len(bodies) >= 3:
        bodies.reverse()
        norms = [_norm_text_loop(b) for b in bodies]
        tail = [len(norms) - 1]
        variants = {norms[-1]}
        if len(norms[-1]) >= 12:
            for k in range(len(norms) - 2, -1, -1):
                cand = norms[k]
                if len(cand) < 12:
                    break
                if max((difflib.SequenceMatcher(None, cand[-400:], norms[j][-400:]).ratio() for j in tail[-4:]), default=0.0) < TEXT_LOOP_RATIO:
                    break
                tail.append(k)
                variants.add(cand)
            if len(tail) >= 3:
                text_hit = (len(tail), bodies[-1][:120], len(variants))
    return {"exact": _streak(exact_sigs), "name": _streak(call_names), "error": _streak(err_sigs), "text": text_hit}


def preprocess_agent_loop_breaker(messages, loop_block=0):
    """2 楼连续报错软折叠逃逸 + 写盘 shell 命令豁免，返回 (new_msgs, squeezed, soft_hit, reason, hard_hit, hard_reason)。

    硬熔断仅在 loop_block > 0 时触发；“连续 45 次工具调用无写盘进展”降级为软告警日志，避免误杀长只读排查。
    """
    if not isinstance(messages, list) or len(messages) < 4:
        return messages, 0, False, "", False, ""
    markers = ("blocked:", "[loop guard]", "has now been blocked or failed", "permission denied", "duplicate tool result omitted", "exit status 9009", "command not found", "不是内部或外部命令")
    def _is_blk(c):
        low = str(c or "").lower()
        return any(k in low for k in markers)
    def _is_asst_tc(m):
        return isinstance(m, dict) and m.get("role") == "assistant" and bool(m.get("tool_calls"))

    new_msgs, i, squeezed, reasons = [], 0, 0, []
    while i < len(messages):
        m = messages[i]
        if _is_asst_tc(m) and i + 1 < len(messages) and messages[i + 1].get("role") in ("user", "tool") and _is_blk(messages[i + 1].get("content")):
            pairs = []
            while i + 1 < len(messages) and _is_asst_tc(messages[i]) and messages[i + 1].get("role") in ("user", "tool") and _is_blk(messages[i + 1].get("content")):
                pairs.append((messages[i], messages[i + 1]))
                i += 2
            if len(pairs) >= 2:
                new_msgs.extend(pairs[0])
                skipped = len(pairs) - 2
                if skipped > 0:
                    squeezed += skipped * 2
                    new_msgs.append({"role": "user", "content": f"[Strata 网关断路器] 已折叠此前连续 {skipped} 轮重复失败工具调用，请更换策略。"})
                    reasons.append(f"折叠{skipped}轮失败")
                new_msgs.extend(pairs[-1])
                continue
            new_msgs.extend(pairs[0])
            continue
        new_msgs.append(m)
        i += 1

    soft_hit = bool(reasons)
    hard_hit, hard_reason = False, ""
    if loop_block > 0 and squeezed >= 6:
        hard_hit, hard_reason = True, f"累计超过 {squeezed // 2} 轮重复失败死循环"

    # 静默重复检测（写盘 shell 命令视作有进展并豁免；长只读排查仅记 WARNING 不硬熔断）
    trailing, trailing_turns = [], 0
    for m in reversed(new_msgs):
        if not isinstance(m, dict):
            continue
        r = m.get("role")
        if r == "user":
            if not str(m.get("content") or "").startswith("[Strata 网关"):
                break
        elif r == "assistant" and isinstance(m.get("tool_calls"), list) and m["tool_calls"]:
            progressed = False
            turn_sigs = []
            for tc in m["tool_calls"]:
                fn = (tc.get("function") or {}) if isinstance(tc, dict) else {}
                nm = str(fn.get("name") or "").strip().lower()
                raw_a = fn.get("arguments")
                norm_a = json.dumps(raw_a, sort_keys=True, ensure_ascii=False) if isinstance(raw_a, dict) else str(raw_a or "").strip()
                if nm in _MUTATING_TOOLS or (nm in _SHELL_TOOLS and _SHELL_WRITE_RE.search(norm_a)):
                    progressed = True
                    break
                turn_sigs.append((nm, norm_a))
            if progressed:
                break
            if turn_sigs:
                trailing.extend(turn_sigs)
                trailing_turns += 1
    if trailing:
        cnt = {}
        for sig in trailing:
            cnt[sig] = cnt.get(sig, 0) + 1
        top, max_rep = max(cnt.items(), key=lambda kv: kv[1])
        rep_limit = max(5, loop_block) if loop_block > 0 else 0
        if rep_limit > 0 and max_rep >= rep_limit:
            hard_hit, hard_reason = True, f"工具 {top[0]} 同参重复 {max_rep} 次（静默死循环）"
        elif max_rep >= 3:
            soft_hit = True
            reasons.append(f"静默重复{top[0]}x{max_rep}")
        if len(trailing) >= 45:
            soft_hit = True
            reasons.append(f"连续 {trailing_turns} 轮/{len(trailing)} 次工具调用无写盘进展")
    return new_msgs, squeezed, soft_hit, "; ".join(reasons), hard_hit, hard_reason


# ============================================================
#  9. 工具 Schema 清洗、假 <tool_call> 消毒与可选 XML 提取
# ============================================================
_XML_TOOL_BLOCK_RE = re.compile(r"<tool_call>\s*(.*?)\s*</tool_call>", re.S | re.I)
_XML_FUNC_RE = re.compile(r"<(?:function|invoke)(?:\s*=\s*[\"']?([^\s\"'>/]+)[\"']?|\s+name\s*=\s*[\"']?([^\s\"'>/]+)[\"']?)\s*>(.*?)</(?:function|invoke)>", re.S | re.I)
_XML_PARAM_RE = re.compile(r"<parameter(?:\s*=\s*[\"']?([^\s\"'>/]+)[\"']?|\s+name\s*=\s*[\"']?([^\s\"'>/]+)[\"']?)\s*>(.*?)</parameter>", re.S | re.I)


def sanitize_schema(obj, depth=0):
    if depth > 12 or not isinstance(obj, dict):
        return obj, 0
    fixes = 0
    out = {}
    for k, v in obj.items():
        if k in ("$schema", "additionalProperties") and k == "$schema":
            fixes += 1
            continue
        if isinstance(v, dict):
            cv, cf = sanitize_schema(v, depth + 1)
            out[k] = cv
            fixes += cf
        elif isinstance(v, list):
            nl = []
            for it in v:
                if isinstance(it, dict):
                    cv, cf = sanitize_schema(it, depth + 1)
                    nl.append(cv)
                    fixes += cf
                else:
                    nl.append(it)
            out[k] = nl
        else:
            out[k] = v
    if out.get("type") == "object" and "properties" not in out:
        out["properties"] = {}
        fixes += 1
    return out, fixes


def sanitize_tools(tools):
    if not isinstance(tools, list):
        return tools, 0
    out, total = [], 0
    for t in tools:
        if not isinstance(t, dict):
            continue
        tc = copy.deepcopy(t)
        fn = tc.get("function") if isinstance(tc.get("function"), dict) else None
        if fn and isinstance(fn.get("parameters"), dict):
            fn["parameters"], cf = sanitize_schema(fn["parameters"])
            total += cf
        elif isinstance(tc.get("input_schema"), dict):
            tc["input_schema"], cf = sanitize_schema(tc["input_schema"])
            total += cf
        out.append(tc)
    return out, total


def strip_fake_tool_xml(text):
    """无 tools 声明时消毒模型幻觉出的假 <tool_call>...</tool_call> XML。"""
    if not isinstance(text, str) or "<tool_call" not in text.lower():
        return text, False
    cleaned = _XML_TOOL_BLOCK_RE.sub("", text).replace("<tool_calls>", "").replace("</tool_calls>", "").strip()
    return cleaned, cleaned != text.strip()


def parse_tool_call_xml(text):
    if not isinstance(text, str) or not text:
        return text, []
    low = text.lower()
    if "<tool_call" not in low and "<function" not in low and "<invoke" not in low:
        return text, []
    calls = []
    def _coerce(raw):
        v = (raw or "").strip()
        if v and (v[0] in "{[\"" or v in ("true", "false", "null") or re.fullmatch(r"-?\d+(?:\.\d+)?", v)):
            try:
                return json.loads(v)
            except Exception:
                pass
        return v
    def _parse_block(blk):
        got = []
        for fm in _XML_FUNC_RE.finditer(blk or ""):
            nm = fm.group(1) or fm.group(2) or ""
            args = {pm.group(1) or pm.group(2): _coerce(pm.group(3)) for pm in _XML_PARAM_RE.finditer(fm.group(3)) if (pm.group(1) or pm.group(2))}
            if nm:
                got.append({"name": nm, "arguments": json.dumps(args, ensure_ascii=False)})
        if got:
            return got
        try:
            obj = json.loads((blk or "").strip())
            if isinstance(obj, dict) and obj.get("name"):
                ar = obj.get("arguments", {})
                return [{"name": obj["name"], "arguments": ar if isinstance(ar, str) else json.dumps(ar, ensure_ascii=False)}]
        except Exception:
            pass
        return []
    def _repl(m):
        got = _parse_block(m.group(1))
        if not got:
            return m.group(0)
        calls.extend(got)
        return ""
    cleaned = _XML_TOOL_BLOCK_RE.sub(_repl, text)
    if not calls and ("<function" in low or "<invoke" in low):
        for fm in list(_XML_FUNC_RE.finditer(cleaned)):
            nm = fm.group(1) or fm.group(2) or ""
            if nm:
                args = {pm.group(1) or pm.group(2): _coerce(pm.group(3)) for pm in _XML_PARAM_RE.finditer(fm.group(3)) if (pm.group(1) or pm.group(2))}
                calls.append({"name": nm, "arguments": json.dumps(args, ensure_ascii=False)})
                cleaned = cleaned.replace(fm.group(0), "")
    return (cleaned.strip(), calls) if calls else (text, [])


_MISTRAL_ARGS_MARKER = "[ARGS]{"


def _is_ascii_ident_char(ch):
    return bool(ch) and ord(ch) < 128 and (ch.isalnum() or ch in "_-")


def _reject_json_constant(val):
    raise ValueError(f"Non-standard JSON constant: {val}")


def _extract_allowed_tool_names(tools):
    if not isinstance(tools, list):
        return frozenset()
    names = set()
    for t in tools:
        if not isinstance(t, dict):
            continue
        fn = t.get("function") if isinstance(t.get("function"), dict) else None
        nm = fn.get("name") if fn else t.get("name")
        if isinstance(nm, str) and nm.strip():
            names.add(nm.strip())
    return frozenset(names)


def _is_mistral5_family(node_cfg=None, profile=None):
    fam = str(((node_cfg or {}).get("_meta") or {}).get("model_family") or "").strip().lower()
    if not fam and isinstance(profile, dict):
        fam = str(profile.get("family") or "").strip().lower()
    return fam == "mistral5"


def _scan_json_object(text, start_idx):
    """严格 JSON 字符串/转义感知大括号深度计数。返回 ('ok', end) | ('incomplete', None) | ('invalid', None)。"""
    n = len(text)
    if start_idx >= n or text[start_idx] != "{":
        return "invalid", None
    depth = 0
    in_str = False
    esc = False
    for i in range(start_idx, n):
        ch = text[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return "ok", i + 1
    return "incomplete", None


def _parse_strict_json_object(raw_json):
    try:
        obj = json.loads(raw_json, parse_constant=_reject_json_constant)
    except (ValueError, TypeError):
        return None
    return obj if isinstance(obj, dict) else None


def _find_mistral_args_trigger(text, allowed_sorted, prev_char=""):
    """在 text 中查找首个合法边界的 <ToolName>[ARGS]{，返回 (start, name, json_start) 或 None。"""
    pos = 0
    marker_len = len(_MISTRAL_ARGS_MARKER)
    while True:
        mpos = text.find(_MISTRAL_ARGS_MARKER, pos)
        if mpos < 0:
            return None
        for nm in allowed_sorted:
            start = mpos - len(nm)
            if start < 0 or not text.startswith(nm, start):
                continue
            left_ch = text[start - 1] if start > 0 else prev_char
            if not _is_ascii_ident_char(left_ch):
                return start, nm, mpos + marker_len - 1
        pos = mpos + marker_len


def extract_leaked_mistral_tool_calls(text, allowed_tool_names):
    """兜底提取 Mistral5 漏吐 [TOOL_CALLS] 的 <ToolName>[ARGS]{...} 裸奔工具调用。"""
    if not isinstance(text, str) or _MISTRAL_ARGS_MARKER not in text or not allowed_tool_names:
        return text, []
    allowed_sorted = tuple(sorted({n for n in allowed_tool_names if isinstance(n, str) and n}, key=len, reverse=True))
    if not allowed_sorted:
        return text, []
    calls = []
    text_parts = []
    emit_pos = 0
    scan_pos = 0
    while scan_pos < len(text):
        sub = text[scan_pos:]
        prev_ch = text[scan_pos - 1] if scan_pos > 0 else ""
        hit = _find_mistral_args_trigger(sub, allowed_sorted, prev_char=prev_ch)
        if hit is None:
            break
        rel_start, nm, rel_json_start = hit
        start = scan_pos + rel_start
        json_start = scan_pos + rel_json_start
        status, end = _scan_json_object(text, json_start)
        if status == "ok":
            raw_json = text[json_start:end]
            if _parse_strict_json_object(raw_json) is not None:
                if start > emit_pos:
                    text_parts.append(text[emit_pos:start])
                calls.append({"name": nm, "arguments": raw_json})
                emit_pos = end
                scan_pos = end
                continue
        elif status == "incomplete":
            break
        scan_pos = json_start + 1
    if not calls:
        return text, []
    if emit_pos < len(text):
        text_parts.append(text[emit_pos:])
    return "".join(text_parts).strip(), calls


def _recover_nonstream_mistral_tool_calls(data, allowed_tool_names, wire_proto="chat"):
    """非流式响应兜底恢复裸奔 <ToolName>[ARGS]{...}。返回恢复的工具名列表（空表示未命中）。"""
    if not isinstance(data, dict) or not allowed_tool_names:
        return []
    recovered_names = []
    if wire_proto == "anthropic":
        content = data.get("content")
        if not isinstance(content, list):
            return []
        if any(isinstance(b, dict) and b.get("type") == "tool_use" for b in content):
            return []
        new_blocks = []
        changed = False
        for blk in content:
            if isinstance(blk, dict) and blk.get("type") == "text" and isinstance(blk.get("text"), str) and blk["text"]:
                cleaned, calls = extract_leaked_mistral_tool_calls(blk["text"], allowed_tool_names)
                if calls:
                    changed = True
                    if cleaned:
                        new_blocks.append({**blk, "text": cleaned})
                    for tc in calls:
                        new_blocks.append({
                            "type": "tool_use",
                            "id": f"toolu_m5_{secrets.token_hex(8)}",
                            "name": tc["name"],
                            "input": json.loads(tc["arguments"]),
                        })
                        recovered_names.append(tc["name"])
                    continue
            new_blocks.append(blk)
        if changed:
            data["content"] = new_blocks
            data["stop_reason"] = "tool_use"
        return recovered_names

    choices = data.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        return []
    ch0 = choices[0]
    msg0 = ch0.get("message")
    if not isinstance(msg0, dict) or msg0.get("tool_calls"):
        return []
    txt = msg0.get("content")
    if not isinstance(txt, str) or not txt:
        return []
    cleaned, calls = extract_leaked_mistral_tool_calls(txt, allowed_tool_names)
    if not calls:
        return []
    msg0["content"] = cleaned
    msg0["tool_calls"] = [
        {
            "id": f"call_m5_{secrets.token_hex(8)}",
            "type": "function",
            "function": {"name": tc["name"], "arguments": tc["arguments"]},
        }
        for tc in calls
    ]
    ch0["finish_reason"] = "tool_calls"
    return [tc["name"] for tc in calls]


class _MistralToolBuffer:
    """流式滑窗缓冲：仅在尾部可能构成 <ToolName>[ARGS]{ 前缀或处于 [ARGS]{ 捕获态时暂缓吐出。"""

    def __init__(self, allowed_tool_names):
        self._allowed = tuple(sorted({n for n in (allowed_tool_names or ()) if isinstance(n, str) and n}, key=len, reverse=True))
        self._triggers = tuple(f"{n}{_MISTRAL_ARGS_MARKER}" for n in self._allowed)
        self._first_chars = frozenset(t[0] for t in self._triggers if t)
        self._max_trig_len = max((len(t) for t in self._triggers), default=0)
        self._buf = ""
        self._prev_char = ""

    def _safe_prefix_len(self, text):
        if not self._triggers or not text:
            return len(text)
        start_i = max(0, len(text) - self._max_trig_len + 1)
        for i in range(start_i, len(text)):
            ch = text[i]
            if ch not in self._first_chars:
                continue
            left_ch = text[i - 1] if i > 0 else self._prev_char
            if _is_ascii_ident_char(left_ch):
                continue
            tail = text[i:]
            for trig in self._triggers:
                if trig.startswith(tail):
                    return i
        return len(text)

    def feed(self, chunk):
        if not chunk:
            return []
        self._buf += chunk
        out = []
        while self._buf:
            hit = _find_mistral_args_trigger(self._buf, self._allowed, prev_char=self._prev_char)
            if hit is None:
                safe = self._safe_prefix_len(self._buf)
                if safe > 0:
                    seg = self._buf[:safe]
                    out.append(("text", seg))
                    self._prev_char = seg[-1]
                    self._buf = self._buf[safe:]
                break
            start, nm, json_start = hit
            if start > 0:
                seg = self._buf[:start]
                out.append(("text", seg))
                self._prev_char = seg[-1]
                self._buf = self._buf[start:]
                json_start -= start
                start = 0
            status, end = _scan_json_object(self._buf, json_start)
            if status == "incomplete":
                break
            if status == "ok":
                raw_json = self._buf[json_start:end]
                if _parse_strict_json_object(raw_json) is not None:
                    out.append(("tool_call", nm, raw_json))
                    self._prev_char = "}"
                    self._buf = self._buf[end:]
                    continue
            # JSON 校验失败：原样放行触发片段，继续扫描后续内容
            bad_end = end if status == "ok" else (json_start + 1)
            seg = self._buf[:bad_end]
            out.append(("text", seg))
            self._prev_char = seg[-1]
            self._buf = self._buf[bad_end:]
        return out

    def flush(self):
        if not self._buf:
            return []
        seg = self._buf
        self._buf = ""
        self._prev_char = seg[-1]
        return [("text", seg)]


class _MistralToolStreamRecoverer:
    """SSE 流式兜底恢复器，兼容原生 Anthropic /v1/messages 与 OpenAI /v1/chat/completions。"""

    def __init__(self, allowed_tool_names, wire_proto="anthropic"):
        self.wire_proto = wire_proto
        self.buf = _MistralToolBuffer(allowed_tool_names)
        self.recovered_names = []
        self._deferred_ws = ""
        self._next_idx = 0
        self._idx_map = {}
        self._text_active_orig_idx = None
        self._text_block_idx = None
        self._text_open = False
        self._text_emitted_any = False
        self._chunk_id = "chatcmpl-gw"
        self._chunk_model = ""
        self._chunk_created = 0
        self._next_tc_idx = 0

    @staticmethod
    def _anth_evt(evt_type, payload):
        return f"event: {evt_type}\ndata: {json.dumps(payload, ensure_ascii=False)}".encode("utf-8")

    def _emit_items(self, items, flush_ws=False):
        out = []
        if self.wire_proto == "anthropic":
            for kind, *rest in items:
                if kind == "text":
                    txt = rest[0]
                    if not txt:
                        continue
                    if not self._text_open and self.recovered_names and not txt.strip() and not flush_ws:
                        self._deferred_ws += txt
                        continue
                    if self._deferred_ws:
                        txt = self._deferred_ws + txt
                        self._deferred_ws = ""
                    if not self._text_open:
                        if self._text_block_idx is None:
                            self._text_block_idx = self._next_idx
                            self._next_idx += 1
                        out.append(self._anth_evt("content_block_start", {
                            "type": "content_block_start",
                            "index": self._text_block_idx,
                            "content_block": {"type": "text", "text": ""},
                        }))
                        self._text_open = True
                    self._text_emitted_any = True
                    out.append(self._anth_evt("content_block_delta", {
                        "type": "content_block_delta",
                        "index": self._text_block_idx,
                        "delta": {"type": "text_delta", "text": txt},
                    }))
                elif kind == "tool_call":
                    nm, raw_json = rest
                    self._deferred_ws = ""
                    if self._text_open:
                        out.append(self._anth_evt("content_block_stop", {
                            "type": "content_block_stop",
                            "index": self._text_block_idx,
                        }))
                        self._text_open = False
                        self._text_block_idx = None
                    if self._text_block_idx is not None:
                        tc_idx = self._text_block_idx
                        self._text_block_idx = None
                    else:
                        tc_idx = self._next_idx
                        self._next_idx += 1
                    tid = f"toolu_m5_{secrets.token_hex(8)}"
                    out.append(self._anth_evt("content_block_start", {
                        "type": "content_block_start",
                        "index": tc_idx,
                        "content_block": {"type": "tool_use", "id": tid, "name": nm, "input": {}},
                    }))
                    out.append(self._anth_evt("content_block_delta", {
                        "type": "content_block_delta",
                        "index": tc_idx,
                        "delta": {"type": "input_json_delta", "partial_json": raw_json},
                    }))
                    out.append(self._anth_evt("content_block_stop", {
                        "type": "content_block_stop",
                        "index": tc_idx,
                    }))
                    self.recovered_names.append(nm)
            return out

        for kind, *rest in items:
            if kind == "text":
                txt = rest[0]
                if not txt:
                    continue
                if self.recovered_names and not txt.strip() and not flush_ws:
                    self._deferred_ws += txt
                    continue
                if self._deferred_ws:
                    txt = self._deferred_ws + txt
                    self._deferred_ws = ""
                out.append(_sse_chunk(self._chunk_id, self._chunk_model, self._chunk_created, {"content": txt}, None).rstrip(b"\n"))
            elif kind == "tool_call":
                nm, raw_json = rest
                self._deferred_ws = ""
                tc_delta = [{
                    "index": self._next_tc_idx,
                    "id": f"call_m5_{secrets.token_hex(8)}",
                    "type": "function",
                    "function": {"name": nm, "arguments": raw_json},
                }]
                self._next_tc_idx += 1
                out.append(_sse_chunk(self._chunk_id, self._chunk_model, self._chunk_created, {"tool_calls": tc_delta}, None).rstrip(b"\n"))
                self.recovered_names.append(nm)
        return out

    def _flush_pending(self):
        items = self.buf.flush()
        if items:
            return self._emit_items(items, flush_ws=True)
        # 仅在未恢复 tool_use 时冲刷纯空白，避免 tool_use 块后出现多余空换行块
        if self._deferred_ws and not self.recovered_names:
            ws = self._deferred_ws
            self._deferred_ws = ""
            return self._emit_items([("text", ws)], flush_ws=True)
        self._deferred_ws = ""
        return []

    def process_event(self, evt_bytes):
        if self.wire_proto == "anthropic":
            return self._process_anthropic_event(evt_bytes)
        return self._process_chat_event(evt_bytes)

    def _process_anthropic_event(self, evt_bytes):
        lines = evt_bytes.decode("utf-8", errors="replace").splitlines()
        data_raw = None
        for ln in lines:
            if ln.startswith("data:"):
                data_raw = ln[5:].strip()
        if not data_raw or not data_raw.startswith("{"):
            return [evt_bytes]
        try:
            j = json.loads(data_raw)
        except Exception:
            return [evt_bytes]
        if not isinstance(j, dict):
            return [evt_bytes]
        etype = j.get("type")

        if etype == "content_block_start":
            orig_idx = int(j.get("index", 0))
            cb = j.get("content_block") if isinstance(j.get("content_block"), dict) else {}
            cb_type = cb.get("type")
            out = []
            if self._text_active_orig_idx is not None:
                out.extend(self._flush_pending())
                if self._text_open:
                    out.append(self._anth_evt("content_block_stop", {"type": "content_block_stop", "index": self._text_block_idx}))
                    self._text_open = False
                self._text_active_orig_idx = None
                self._text_block_idx = None
            mapped_idx = self._next_idx
            self._next_idx += 1
            self._idx_map[orig_idx] = mapped_idx
            if cb_type == "text":
                self._text_active_orig_idx = orig_idx
                self._text_block_idx = mapped_idx
                self._text_open = False
                self._text_emitted_any = False
                init_txt = cb.get("text")
                if isinstance(init_txt, str) and init_txt:
                    out.extend(self._emit_items(self.buf.feed(init_txt)))
                return out
            j["index"] = mapped_idx
            out.append(self._anth_evt("content_block_start", j))
            return out

        if etype == "content_block_delta":
            orig_idx = int(j.get("index", 0))
            delta = j.get("delta") if isinstance(j.get("delta"), dict) else {}
            if orig_idx == self._text_active_orig_idx and delta.get("type") == "text_delta" and isinstance(delta.get("text"), str):
                return self._emit_items(self.buf.feed(delta["text"]))
            if orig_idx in self._idx_map:
                j["index"] = self._idx_map[orig_idx]
            return [self._anth_evt("content_block_delta", j)]

        if etype == "content_block_stop":
            orig_idx = int(j.get("index", 0))
            if orig_idx == self._text_active_orig_idx:
                out = self._flush_pending()
                if self._text_open:
                    out.append(self._anth_evt("content_block_stop", {"type": "content_block_stop", "index": self._text_block_idx}))
                    self._text_open = False
                elif not self._text_emitted_any and not self.recovered_names:
                    idx = self._text_block_idx if self._text_block_idx is not None else self._next_idx
                    out.append(self._anth_evt("content_block_start", {"type": "content_block_start", "index": idx, "content_block": {"type": "text", "text": ""}}))
                    out.append(self._anth_evt("content_block_stop", {"type": "content_block_stop", "index": idx}))
                self._text_active_orig_idx = None
                self._text_block_idx = None
                return out
            if orig_idx in self._idx_map:
                j["index"] = self._idx_map[orig_idx]
            return [self._anth_evt("content_block_stop", j)]

        if etype == "message_delta":
            out = []
            if self._text_active_orig_idx is not None:
                out.extend(self._flush_pending())
                if self._text_open:
                    out.append(self._anth_evt("content_block_stop", {"type": "content_block_stop", "index": self._text_block_idx}))
                    self._text_open = False
                self._text_active_orig_idx = None
                self._text_block_idx = None
            if self.recovered_names:
                delta = j.get("delta") if isinstance(j.get("delta"), dict) else {}
                delta["stop_reason"] = "tool_use"
                j["delta"] = delta
            out.append(self._anth_evt("message_delta", j))
            return out

        if etype == "message_stop":
            out = []
            if self._text_active_orig_idx is not None:
                out.extend(self._flush_pending())
                if self._text_open:
                    out.append(self._anth_evt("content_block_stop", {"type": "content_block_stop", "index": self._text_block_idx}))
                    self._text_open = False
                self._text_active_orig_idx = None
                self._text_block_idx = None
            out.append(evt_bytes)
            return out

        return [evt_bytes]

    def _process_chat_event(self, evt_bytes):
        lines = evt_bytes.decode("utf-8", errors="replace").splitlines()
        out = []
        for ln in lines:
            s = ln.strip()
            if not s or s.startswith(":"):
                if s:
                    out.append(s.encode("utf-8"))
                continue
            if not s.startswith("data:"):
                out.append(ln.encode("utf-8"))
                continue
            payload_s = s[5:].strip()
            if payload_s == "[DONE]":
                out.extend(self._flush_pending())
                out.append(b"data: [DONE]")
                continue
            if not payload_s.startswith("{"):
                out.append(ln.encode("utf-8"))
                continue
            try:
                j = json.loads(payload_s)
            except Exception:
                out.append(ln.encode("utf-8"))
                continue
            if not isinstance(j, dict):
                out.append(ln.encode("utf-8"))
                continue
            if j.get("id"):
                self._chunk_id = j["id"]
            if j.get("model"):
                self._chunk_model = j["model"]
            if j.get("created"):
                self._chunk_created = j["created"]
            choices = j.get("choices")
            if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
                out.append(b"data: " + json.dumps(j, ensure_ascii=False).encode("utf-8"))
                continue
            ch0 = choices[0]
            delta = ch0.get("delta") if isinstance(ch0.get("delta"), dict) else None
            fin = ch0.get("finish_reason")
            if delta and delta.get("tool_calls"):
                out.extend(self._flush_pending())
                out.append(b"data: " + json.dumps(j, ensure_ascii=False).encode("utf-8"))
                continue
            if delta and isinstance(delta.get("content"), str) and delta["content"]:
                content_txt = delta["content"]
                other_delta = {k: v for k, v in delta.items() if k != "content"}
                if other_delta:
                    j_other = copy.deepcopy(j)
                    j_other["choices"][0]["delta"] = other_delta
                    j_other["choices"][0]["finish_reason"] = None
                    out.append(b"data: " + json.dumps(j_other, ensure_ascii=False).encode("utf-8"))
                out.extend(self._emit_items(self.buf.feed(content_txt)))
                if fin is not None:
                    out.extend(self._flush_pending())
                    j_fin = copy.deepcopy(j)
                    j_fin["choices"][0]["delta"] = {}
                    if self.recovered_names:
                        j_fin["choices"][0]["finish_reason"] = "tool_calls"
                    out.append(b"data: " + json.dumps(j_fin, ensure_ascii=False).encode("utf-8"))
                continue
            if fin is not None:
                out.extend(self._flush_pending())
                if self.recovered_names:
                    ch0["finish_reason"] = "tool_calls"
                out.append(b"data: " + json.dumps(j, ensure_ascii=False).encode("utf-8"))
                continue
            out.append(b"data: " + json.dumps(j, ensure_ascii=False).encode("utf-8"))
        return out

    def flush(self):
        out = self._flush_pending()
        if self.wire_proto == "anthropic" and self._text_open:
            out.append(self._anth_evt("content_block_stop", {"type": "content_block_stop", "index": self._text_block_idx}))
            self._text_open = False
            self._text_active_orig_idx = None
            self._text_block_idx = None
        return out


def translate_anthropic_to_openai(body, model_name):
    msgs = []
    sys_p = body.get("system")
    if isinstance(sys_p, str) and sys_p.strip():
        msgs.append({"role": "system", "content": sys_p.strip()})
    elif isinstance(sys_p, list):
        st = "\n".join(b.get("text", "") for b in sys_p if isinstance(b, dict))
        if st.strip():
            msgs.append({"role": "system", "content": st.strip()})
    for m in body.get("messages") or []:
        if not isinstance(m, dict):
            continue
        role, c = m.get("role", "user"), m.get("content", "")
        if isinstance(c, str):
            msgs.append({"role": role, "content": c})
            continue
        if isinstance(c, list):
            texts, tcs, trs, imgs = [], [], [], []
            for b in c:
                if not isinstance(b, dict):
                    continue
                bt = b.get("type")
                if bt == "text":
                    texts.append(b.get("text", ""))
                elif bt == "image":
                    src = b.get("source") or {}
                    if src.get("type") == "base64":
                        imgs.append({"type": "image_url", "image_url": {"url": f"data:{src.get('media_type','image/jpeg')};base64,{src.get('data','')}"}})
                elif bt == "tool_use":
                    tcs.append({"id": b.get("id", "call_0"), "type": "function", "function": {"name": b.get("name", ""), "arguments": json.dumps(b.get("input", {}), ensure_ascii=False)}})
                elif bt == "tool_result":
                    trs.append({"role": "tool", "tool_call_id": b.get("tool_use_id", ""), "content": _extract_text(b.get("content"))})
            if role == "user":
                if imgs:
                    blocks = ([{"type": "text", "text": "\n".join(texts)}] if texts else []) + imgs
                    msgs.append({"role": "user", "content": blocks})
                elif texts:
                    msgs.append({"role": "user", "content": "\n".join(texts)})
                msgs.extend(trs)
            elif role == "assistant":
                am = {"role": "assistant", "content": "\n".join(texts)}
                if tcs:
                    am["tool_calls"] = tcs
                msgs.append(am)
    out = {"model": model_name, "messages": msgs, "max_tokens": body.get("max_tokens", 16384), "stream": bool(body.get("stream", False))}
    if body.get("tools"):
        out["tools"] = [{"type": "function", "function": {"name": t.get("name", ""), "description": t.get("description", ""), "parameters": t.get("input_schema", {"type": "object", "properties": {}})}} for t in body["tools"] if isinstance(t, dict)]
    return out


def translate_openai_to_anthropic(oai, req_model):
    ch = (oai.get("choices") or [{}])[0]
    msg = ch.get("message") or {}
    blocks = []
    if msg.get("reasoning_content"):
        blocks.append({"type": "thinking", "thinking": msg["reasoning_content"]})
    if msg.get("content"):
        blocks.append({"type": "text", "text": msg["content"]})
    for tc in msg.get("tool_calls") or []:
        fn = tc.get("function") or {}
        try:
            inp = json.loads(fn.get("arguments") or "{}")
        except Exception:
            inp = {}
        blocks.append({"type": "tool_use", "id": tc.get("id", "toolu_0"), "name": fn.get("name", ""), "input": inp})
    if not blocks:
        blocks.append({"type": "text", "text": ""})
    u = oai.get("usage") or {}
    fin = ch.get("finish_reason", "stop")
    stop = "tool_use" if (fin == "tool_calls" or msg.get("tool_calls")) else ("max_tokens" if fin == "length" else "end_turn")
    return {
        "id": oai.get("id", f"msg_{int(time.time()*1000)}"), "type": "message", "role": "assistant",
        "model": req_model, "content": blocks, "stop_reason": stop, "stop_sequence": None,
        "usage": {"input_tokens": u.get("prompt_tokens", 0), "output_tokens": u.get("completion_tokens", 0)},
    }


def translate_responses_to_openai(body, model_name):
    msgs = []
    if isinstance(body.get("instructions"), str) and body["instructions"].strip():
        msgs.append({"role": "system", "content": body["instructions"].strip()})
    inp = body.get("input")
    if isinstance(inp, str):
        msgs.append({"role": "user", "content": inp})
    elif isinstance(inp, list):
        for it in inp:
            if not isinstance(it, dict):
                continue
            t = it.get("type")
            if t in ("function_call", "custom_tool_call"):
                raw_a = it.get("arguments") if t == "function_call" else json.dumps({"input": it.get("input", "")}, ensure_ascii=False)
                msgs.append({"role": "assistant", "content": "", "tool_calls": [{"id": it.get("call_id", "call_0"), "type": "function", "function": {"name": it.get("name", ""), "arguments": raw_a if isinstance(raw_a, str) else json.dumps(raw_a, ensure_ascii=False)}}]})
            elif t in ("function_call_output", "custom_tool_call_output"):
                msgs.append({"role": "tool", "tool_call_id": it.get("call_id", "call_0"), "content": _extract_text(it.get("output"))})
            elif it.get("role"):
                msgs.append({"role": it["role"], "content": it.get("content", "")})
    out = {"model": model_name, "messages": msgs, "max_tokens": body.get("max_output_tokens") or 16384, "stream": bool(body.get("stream", False))}
    if body.get("tools"):
        tools = []
        for t in body["tools"]:
            if not isinstance(t, dict):
                continue
            if t.get("type") == "function" and t.get("name"):
                tools.append({"type": "function", "function": {"name": t["name"], "description": t.get("description", ""), "parameters": t.get("parameters", {"type": "object", "properties": {}})}})
            elif t.get("type") == "custom" and t.get("name"):
                tools.append({"type": "function", "function": {"name": t["name"], "description": t.get("description", ""), "parameters": {"type": "object", "properties": {"input": {"type": "string"}}, "required": ["input"]}}})
        if tools:
            out["tools"] = tools
    return out


def translate_openai_to_responses(oai, req_model):
    ch = (oai.get("choices") or [{}])[0]
    msg = ch.get("message") or {}
    txt = msg.get("content") or ""
    tcs = list(msg.get("tool_calls") or [])
    if not tcs and txt:
        txt, xml_calls = parse_tool_call_xml(txt)
        tcs = [{"id": f"call_xml_{i}", "function": c} for i, c in enumerate(xml_calls)]
    output = []
    if txt:
        output.append({"id": f"msg_{int(time.time()*1000)}", "type": "message", "role": "assistant", "status": "completed", "content": [{"type": "output_text", "text": txt, "annotations": []}]})
    for tc in tcs:
        fn = tc.get("function") or {}
        output.append({"id": f"fc_{tc.get('id','0')}", "type": "function_call", "status": "completed", "call_id": tc.get("id", "call_0"), "name": fn.get("name", ""), "arguments": fn.get("arguments") or "{}"})
    u = oai.get("usage") or {}
    return {
        "id": oai.get("id", f"resp_{int(time.time()*1000)}"), "object": "response", "status": "completed", "model": req_model,
        "output": output, "output_text": txt,
        "usage": {"input_tokens": u.get("prompt_tokens", 0), "output_tokens": u.get("completion_tokens", 0), "total_tokens": u.get("total_tokens", 0)},
    }


# ============================================================
#  10. 异构上下文自适应防爆修剪（C层估算 + 全量 count_tokens + EMA + PR #19841）
# ============================================================
def _count_images(obj):
    n = 0
    if isinstance(obj, dict):
        if obj.get("type") in ("image", "image_url", "input_image"):
            return 1
        for v in obj.values():
            n += _count_images(v)
    elif isinstance(obj, list):
        for x in obj:
            n += _count_images(x)
    return n


def rough_estimate_tokens(obj):
    """C 层正则快算：图片固定按 1024 tok 计，跳过 base64 data URI；CJK 1 tok/字，其余 3.6 字符/tok。"""
    img_n = _count_images(obj)
    try:
        s = obj if isinstance(obj, str) else json.dumps(obj, ensure_ascii=False)
    except Exception:
        s = str(obj)
    if "data:image/" in s:
        s = _DATA_URI_IMG_RE.sub("", s)
    cjk = sum(len(m.group(0)) for m in _RE_CJK_BLOCK.finditer(s))
    other = max(0, len(s) - cjk)
    return max(1, int(cjk + other / 3.6) + img_n * 1024)


def payload_has_images(body):
    return _count_images(body) > 0 if isinstance(body, dict) else False


class ContextGuard:
    def __init__(self, backend_host="127.0.0.1", backend_port=8083, backend_api_key="", pruning_cfg=None):
        self.backend_host = backend_host
        self.backend_port = int(backend_port)
        self.backend_api_key = backend_api_key
        self.pruning_cfg = pruning_cfg or {}
        self._lock = threading.Lock()
        self._off_until = 0.0
        self._ema = 1.0

    def calibrate(self, est, actual):
        if not est or not actual or est < 800 or actual <= 0:
            return
        r = actual / est
        if 0.4 <= r <= 2.5:
            with self._lock:
                self._ema = round(self._ema * 0.8 + r * 0.2, 4)

    def _to_anthropic_tools(self, tools):
        out = []
        for t in tools or []:
            if not isinstance(t, dict):
                continue
            fn = t.get("function") if isinstance(t.get("function"), dict) else None
            if fn:
                out.append({"name": fn.get("name", ""), "description": fn.get("description", ""), "input_schema": fn.get("parameters", {"type": "object", "properties": {}})})
            elif t.get("name"):
                out.append({"name": t["name"], "description": t.get("description", ""), "input_schema": t.get("input_schema") or t.get("parameters") or {"type": "object", "properties": {}}})
        return out

    def count_tokens_exact(self, payload):
        with self._lock:
            if time.time() < self._off_until:
                return None
        msgs = payload.get("messages") or []
        sys_txt = "\n".join(_extract_text(m.get("content")) for m in msgs if isinstance(m, dict) and m.get("role") in ("system", "developer"))
        if isinstance(payload.get("system"), str):
            sys_txt = (payload["system"] + "\n" + sys_txt).strip()
        elif isinstance(payload.get("system"), list):
            sys_txt = (_extract_text(payload["system"]) + "\n" + sys_txt).strip()
        anth_msgs = [
            {"role": "assistant" if m.get("role") == "assistant" else "user", "content": _extract_text(m.get("content"))}
            for m in msgs if isinstance(m, dict) and m.get("role") not in ("system", "developer")
        ]
        if not anth_msgs:
            return None
        req_obj = {"model": "x", "system": sys_txt, "messages": anth_msgs}
        anth_tools = self._to_anthropic_tools(payload.get("tools"))
        if anth_tools:
            req_obj["tools"] = anth_tools
        raw = json.dumps(req_obj, ensure_ascii=False).encode("utf-8")
        override = float(os.environ.get("STRATA_COUNT_TIMEOUT", "0") or "0")
        timeout = override if override > 0 else (10.0 if len(raw) < 200_000 else (20.0 if len(raw) < 800_000 else 35.0))
        headers = {"Content-Type": "application/json"}
        if self.backend_api_key:
            headers["Authorization"] = f"Bearer {self.backend_api_key}"
        try:
            req = urllib.request.Request(f"http://{self.backend_host}:{self.backend_port}/v1/messages/count_tokens", data=raw, headers=headers, method="POST")
            with _LOCAL_OPENER.open(req, timeout=timeout) as r:
                return int(json.loads(r.read().decode("utf-8")).get("input_tokens", 0))
        except Exception as e:
            with self._lock:
                self._off_until = time.time() + 600.0
            LOG.write_line("gateway", f"[COUNT] count_tokens 不可用({type(e).__name__})，熔断 600s 改用 EMA={self._ema}")
            return None

    def estimate(self, payload, is_responses=False):
        raw = rough_estimate_tokens(payload)
        with self._lock:
            return max(1, int(raw * self._ema))

    def enforce(self, payload, slot_cap, is_responses=False):
        """两阶段 PR #19841 原子裁剪：1) 压旧工具输出保前缀；2) 成对原子丢弃并清孤立 tool_call_id。"""
        if not isinstance(payload, dict):
            return payload, False, 0
        msgs = payload.get("messages")
        if not isinstance(msgs, list) or not msgs:
            return payload, False, 0
        guard_safe, target_safe = cm.calc_context_guard_thresholds(slot_cap, self.pruning_cfg, is_responses=is_responses)
        sys_top = payload.get("system")
        tools_obj = payload.get("tools") or []
        est_obj = {"messages": msgs, "tools": tools_obj}
        if sys_top:
            est_obj["system"] = sys_top
        raw_est = rough_estimate_tokens(est_obj)
        with self._lock:
            cur = max(1, int(raw_est * self._ema))
        if cur <= guard_safe:
            return payload, False, 0

        exact = self.count_tokens_exact(payload)
        if exact is not None:
            if exact <= guard_safe:
                self.calibrate(raw_est, exact)
                return payload, False, 0
            scale = min(1.0, max(0.45, exact / max(1, raw_est)))
            cur = exact
        else:
            scale = self._ema

        def _est(mlist):
            obj = {"messages": mlist, "tools": tools_obj}
            if sys_top:
                obj["system"] = sys_top
            return max(1, int(rough_estimate_tokens(obj) * scale))

        new_msgs = [copy.deepcopy(m) for m in msgs]
        # 阶段 1：压缩已消费旧工具输出（兼容 OpenAI role=tool 与 Anthropic user.content[].tool_result，保留最新 3 条原文）
        tool_refs = []
        for i, m in enumerate(new_msgs):
            if not isinstance(m, dict):
                continue
            if m.get("role") == "tool":
                tool_refs.append((i, None))
            elif m.get("role") == "user" and isinstance(m.get("content"), list):
                for j, b in enumerate(m["content"]):
                    if isinstance(b, dict) and b.get("type") == "tool_result":
                        tool_refs.append((i, j))
        for i, j in (tool_refs[:-3] if len(tool_refs) > 3 else []):
            target_obj = new_msgs[i] if j is None else new_msgs[i]["content"][j]
            txt = _extract_text(target_obj.get("content"))
            if len(txt) > 600:
                target_obj["content"] = f"[tool output omitted by gateway: {len(txt)} chars]"
        new_tok = _est(new_msgs)

        # 阶段 2：成对原子丢弃并清理孤立 tool_call_id / tool_use_id
        if new_tok > target_safe and len(new_msgs) > 4:
            sys_m = [m for m in new_msgs if m.get("role") in ("system", "developer")]
            conv = [m for m in new_msgs if m.get("role") not in ("system", "developer")]
            anchor = conv[0] if (conv and conv[0].get("role") == "user" and not _is_anth_tool_result_only(conv[0])) else None
            rest = conv[1:] if anchor else conv
            while new_tok > target_safe and len(rest) > 2:
                cut = 1
                while cut < len(rest) and (rest[cut].get("role") != "user" or _is_anth_tool_result_only(rest[cut])):
                    cut += 1
                rest = rest[cut:]
                assembled = list(sys_m) + ([anchor] if anchor else []) + rest
                valid_ids = set()
                for m in assembled:
                    if not isinstance(m, dict) or m.get("role") != "assistant":
                        continue
                    for tc in (m.get("tool_calls") or []):
                        if isinstance(tc, dict) and tc.get("id"):
                            valid_ids.add(tc["id"])
                    if isinstance(m.get("content"), list):
                        for b in m["content"]:
                            if isinstance(b, dict) and b.get("type") == "tool_use" and b.get("id"):
                                valid_ids.add(b["id"])
                cleaned_rest = []
                for m in rest:
                    if not isinstance(m, dict):
                        continue
                    if m.get("role") in ("tool", "function") and m.get("tool_call_id") and m.get("tool_call_id") not in valid_ids:
                        continue
                    if m.get("role") == "user" and isinstance(m.get("content"), list):
                        kept_blocks = [
                            b for b in m["content"]
                            if not (isinstance(b, dict) and b.get("type") == "tool_result" and b.get("tool_use_id") and b.get("tool_use_id") not in valid_ids)
                        ]
                        if not kept_blocks:
                            continue
                        if len(kept_blocks) != len(m["content"]):
                            m = dict(m)
                            m["content"] = kept_blocks
                    cleaned_rest.append(m)
                rest = cleaned_rest
                new_msgs = list(sys_m) + ([anchor] if anchor else []) + rest
                new_tok = _est(new_msgs)

        pc = dict(payload)
        pc["messages"] = new_msgs
        saved = max(0, cur - new_tok)
        LOG.write_line("gateway", f"[GUARD] 裁剪 {cur:,} -> {new_tok:,} tok (节省 {saved:,}, 红线 {guard_safe:,}, 目标 {target_safe:,})")
        return pc, saved > 0, saved


def adjust_usage_for_client(usage_obj, guard_triggered=False, guard_saved=0):
    if not guard_triggered or guard_saved <= 0 or not isinstance(usage_obj, dict):
        return usage_obj
    out = dict(usage_obj)
    for k in ("prompt_tokens", "total_tokens", "input_tokens"):
        if isinstance(out.get(k), int):
            out[k] += int(guard_saved)
    return out


def _extract_usage_owner(payload):
    """定位 Chat / Anthropic / Responses（含嵌套 response.usage）中持有非空 usage 字典的对象。"""
    if not isinstance(payload, dict):
        return None, None
    u_top = payload.get("usage")
    if isinstance(u_top, dict) and u_top:
        return payload, u_top
    msg = payload.get("message")
    if isinstance(msg, dict) and isinstance(msg.get("usage"), dict) and msg["usage"]:
        return msg, msg["usage"]
    resp = payload.get("response")
    if isinstance(resp, dict) and isinstance(resp.get("usage"), dict) and resp["usage"]:
        return resp, resp["usage"]
    return None, None


def _parse_usage_tokens(usage_obj, prev_p=0, prev_c=0, prev_cac=0, prev_reas=0):
    """统一解析 prompt/completion/cached/reasoning token；兼容 OpenAI Chat/Responses 与 Anthropic 原生拆分语义。"""
    if not isinstance(usage_obj, dict):
        return prev_p, prev_c, prev_cac, prev_reas
    has_prompt = "prompt_tokens" in usage_obj and usage_obj.get("prompt_tokens") is not None
    has_input = "input_tokens" in usage_obj and usage_obj.get("input_tokens") is not None
    has_cc = "cache_creation_input_tokens" in usage_obj and usage_obj.get("cache_creation_input_tokens") is not None
    has_cr = "cache_read_input_tokens" in usage_obj and usage_obj.get("cache_read_input_tokens") is not None
    if has_prompt:
        p_tok = max(0, int(usage_obj.get("prompt_tokens") or 0)) or prev_p
    elif has_cc or has_cr:
        # Anthropic 原生拆分语义：总输入 = input_tokens + cache_creation_input_tokens + cache_read_input_tokens
        total_in = (
            max(0, int(usage_obj.get("input_tokens") or 0))
            + max(0, int(usage_obj.get("cache_creation_input_tokens") or 0))
            + max(0, int(usage_obj.get("cache_read_input_tokens") or 0))
        )
        p_tok = (total_in or prev_p) if (has_input or has_cc) else max(prev_p, total_in)
    elif has_input:
        raw_in = max(0, int(usage_obj.get("input_tokens") or 0))
        # message_delta 缺失缓存拆分字段时，不得用更小的 input_tokens 覆盖 message_start 的 prev_p
        p_tok = raw_in if raw_in >= prev_p else prev_p
    else:
        p_tok = prev_p
    c_tok = int(usage_obj.get("completion_tokens") or usage_obj.get("output_tokens") or prev_c)
    ptd = usage_obj.get("prompt_tokens_details") if isinstance(usage_obj.get("prompt_tokens_details"), dict) else {}
    itd = usage_obj.get("input_tokens_details") if isinstance(usage_obj.get("input_tokens_details"), dict) else {}
    otd = usage_obj.get("output_tokens_details") if isinstance(usage_obj.get("output_tokens_details"), dict) else {}
    if "cached_tokens" in ptd and ptd.get("cached_tokens") is not None:
        cac_tok = max(0, int(ptd.get("cached_tokens") or 0))
    elif "cached_tokens" in itd and itd.get("cached_tokens") is not None:
        cac_tok = max(0, int(itd.get("cached_tokens") or 0))
    elif has_cr:
        cac_tok = max(0, int(usage_obj.get("cache_read_input_tokens") or 0))
    else:
        cac_tok = prev_cac
    reas_tok = int(otd.get("reasoning_tokens") or prev_reas)
    return p_tok, c_tok, cac_tok, reas_tok


_RESPONSES_OUTPUT_DELTA_TYPES = frozenset({
    "response.reasoning_text.delta",
    "response.reasoning_summary_text.delta",
    "response.output_text.delta",
    "response.function_call_arguments.delta",
    "response.custom_tool_call_input.delta",
})


def _iter_sse_json_objects(evt_bytes):
    data_lines = []
    for ln in evt_bytes.decode("utf-8", errors="ignore").splitlines():
        s = ln.strip()
        if not s.startswith("data:"):
            continue
        d = s[5:]
        if d.startswith(" "):
            d = d[1:]
        data_lines.append(d)
    if not data_lines:
        return
    candidates = []
    if len(data_lines) > 1:
        candidates.append("\n".join(data_lines).strip())
    candidates.extend(data_lines)
    for payload_s in candidates:
        payload_s = payload_s.strip()
        if not payload_s.startswith("{"):
            continue
        try:
            obj = json.loads(payload_s)
        except Exception:
            continue
        if isinstance(obj, dict):
            yield obj


def _responses_event_has_output(evt_bytes):
    for obj in _iter_sse_json_objects(evt_bytes):
        if obj.get("type") not in _RESPONSES_OUTPUT_DELTA_TYPES:
            continue
        delta = obj.get("delta")
        if isinstance(delta, str) and delta:
            return True
        if isinstance(delta, dict) and any(isinstance(v, str) and v for v in delta.values()):
            return True
    return False


def _extract_responses_timings(payload):
    if not isinstance(payload, dict):
        return None
    if isinstance(payload.get("timings"), dict):
        return payload["timings"]
    response = payload.get("response")
    if isinstance(response, dict) and isinstance(response.get("timings"), dict):
        return response["timings"]
    return None


def _extract_responses_timings_from_sse_event(evt_bytes):
    if b"timings" not in evt_bytes:
        return None
    for obj in _iter_sse_json_objects(evt_bytes):
        timings = _extract_responses_timings(obj)
        if timings is not None:
            return timings
    return None


def _response_ttft_ms(timings):
    if not isinstance(timings, dict):
        return None
    try:
        value = float(timings.get("ttft_ms") or 0.0)
        if value <= 0.0:
            value = float(timings.get("ttft_s") or 0.0) * 1000.0
    except (TypeError, ValueError):
        return None
    return int(round(value)) if value > 0.0 else None


def _resolve_display_speed(sm, spd):
    """统一主卡片与 Mesh 本机卡片的实时/展示速度口径：推理中取实时流速度，空闲取本轮有效末值/加权均速。"""
    sm = sm if isinstance(sm, dict) else {}
    spd = spd if isinstance(spd, dict) else {}
    state = str(sm.get("state") or "").lower()
    is_live = state not in ("", "idle", "unknown", "ready")
    pre_live = float(sm.get("live_prefill_tok_s") or 0.0) if is_live else 0.0
    dec_live = float(sm.get("live_decode_tok_s") or 0.0) if is_live else 0.0
    pre_disp = pre_live or float(spd.get("prefill_last") or spd.get("prefill_avg") or 0.0)
    dec_disp = dec_live or float(spd.get("decode_last") or spd.get("decode_avg") or 0.0)
    return round(pre_disp, 1), round(dec_disp, 1)


def _normalize_response_timings(timings):
    """标准化 OpenAI/llama.cpp/basalt 响应中的 timings 字段。"""
    if not isinstance(timings, dict):
        return None
    p_n = timings.get("prompt_n")
    p_ms = float(timings.get("prompt_ms") or 0.0)
    d_n = timings.get("predicted_n")
    d_ms = float(timings.get("predicted_ms") or 0.0)
    try:
        decode_tok_s = max(0.0, float(timings.get("decode_tok_s") or timings.get("predicted_per_second") or 0.0))
    except (TypeError, ValueError):
        decode_tok_s = 0.0
    if p_ms <= 0 and d_ms <= 0:
        return None
    out_t_d = {
        "source": "response_timings",
        "prompt_eval_tokens": max(0, int(p_n or 0)),
        "prefill_ms": max(0.0, p_ms),
        "eval_tokens": max(0, int(d_n or 0)),
        "decode_ms": max(0.0, d_ms),
        "decode_tok_s": decode_tok_s,
        "ttft_ms": float(_response_ttft_ms(timings) or 0.0),
        "cached_tokens": max(0, int(timings.get("cache_n") or 0)),
    }
    if timings.get("drafts_offered") is not None:
        out_t_d["drafts_offered"] = int(timings.get("drafts_offered") or 0)
    elif timings.get("draft_n") is not None:
        out_t_d["drafts_offered"] = int(timings.get("draft_n") or 0)
    if timings.get("drafts_accepted") is not None:
        out_t_d["drafts_accepted"] = int(timings.get("drafts_accepted") or 0)
    elif timings.get("draft_n_accepted") is not None:
        out_t_d["drafts_accepted"] = int(timings.get("draft_n_accepted") or 0)
    elif timings.get("draft_accepted") is not None:
        out_t_d["drafts_accepted"] = int(timings.get("draft_accepted") or 0)
    return out_t_d


def _extract_timings_from_sse_event(evt_bytes):
    """从 SSE 事件块中提取可选的 timings 字典。"""
    for ln in evt_bytes.decode("utf-8", errors="ignore").splitlines():
        s = ln.strip()
        if not s.startswith("data:"):
            continue
        payload_s = s[5:].strip()
        if not payload_s.startswith("{"):
            continue
        try:
            obj = json.loads(payload_s)
        except Exception:
            continue
        if isinstance(obj, dict) and isinstance(obj.get("timings"), dict):
            return obj["timings"]
    return None


def _update_usage_from_sse_event(evt_bytes, p_tok, c_tok, cac_tok, reas_tok):
    """从完整 SSE 事件块提取 usage，兼容单行/多行 data:（有或无空格）及嵌套 response.usage。"""
    data_lines = []
    for ln in evt_bytes.decode("utf-8", errors="ignore").splitlines():
        s = ln.strip()
        if not s.startswith("data:"):
            continue
        d = s[5:]
        if d.startswith(" "):
            d = d[1:]
        data_lines.append(d)
    if not data_lines:
        return p_tok, c_tok, cac_tok, reas_tok
    joined = "\n".join(data_lines).strip()
    if len(data_lines) > 1 and joined.startswith("{"):
        try:
            _, u = _extract_usage_owner(json.loads(joined))
            if isinstance(u, dict):
                return _parse_usage_tokens(u, p_tok, c_tok, cac_tok, reas_tok)
            return p_tok, c_tok, cac_tok, reas_tok
        except Exception:
            pass
    for raw_ln in data_lines:
        payload_s = raw_ln.strip()
        if not payload_s.startswith("{"):
            continue
        try:
            _, u = _extract_usage_owner(json.loads(payload_s))
        except Exception:
            continue
        if isinstance(u, dict):
            p_tok, c_tok, cac_tok, reas_tok = _parse_usage_tokens(u, p_tok, c_tok, cac_tok, reas_tok)
    return p_tok, c_tok, cac_tok, reas_tok


# ============================================================
#  11. 自动补刀辅助（空回复 / 截断续写 + 接缝去重 + 让路保序）
# ============================================================
CONT_ENABLE = os.environ.get("STRATA_CONT", "1").lower() not in ("0", "false", "off", "no")
CONT_MAX_ROUNDS = max(0, int(os.environ.get("STRATA_CONT_MAX", "2")))
CONT_EMPTY_NUDGE = "继续。直接给出结果；需要调用工具就调用，否则直接输出正文。"
CONT_CUT_NUDGE = (
    "从上面断掉的位置继续写，紧接最后一个字符往下写；"
    "不要重复已经写过的内容，不要重新开头，不要再解释，直接续写正文。"
)
WORKSTYLE_MARK = "【开工方式】"
_WORKSTYLE_BLOCK_RE = re.compile(r"\n*【开工方式】[\s\S]*?(?=\n{2,}|\Z)")


def _resolve_cont_config(gateway_cfg):
    """读取 gateway.continuation 配置，环境变量 STRATA_CONT / STRATA_CONT_MAX 优先覆盖。"""
    cc = (gateway_cfg or {}).get("continuation") or {}
    enabled = bool(cc.get("enabled", True))
    max_rounds = max(0, int(cc.get("max_rounds", 2)))
    if "STRATA_CONT" in os.environ:
        enabled = os.environ["STRATA_CONT"].strip().lower() not in ("0", "false", "off", "no")
    if "STRATA_CONT_MAX" in os.environ:
        try:
            max_rounds = max(0, int(os.environ["STRATA_CONT_MAX"].strip()))
        except ValueError:
            pass
    return enabled, max_rounds


def _looks_done(text):
    """正文是否已经自然收尾。"""
    t = (text or "").rstrip()
    if not t:
        return False
    if t.endswith("```"):
        return True
    return t[-1] in "。！？!?…：:；;|）)]}】》\"'”’`"


def _needs_cont(finish, text, has_tools, compl_t, max_tok, enabled=None):
    """严格判定是否需要补刀，返回 '' / 'empty' / 'cut'。"""
    eff_en = CONT_ENABLE if enabled is None else bool(enabled)
    if not eff_en or has_tools or finish not in ("stop", "length"):
        return ""
    t = (text or "").strip()
    if max_tok and max_tok < 256:
        return "empty" if not t else ""
    if not t:
        return "empty"
    hard = bool(max_tok and compl_t and compl_t >= max_tok - 2)
    if finish == "length" or hard:
        if len(t) < 20000 and not _looks_done(t):
            return "cut"
        return ""
    if len(t) < 40 and compl_t >= 300 and not _looks_done(t):
        return "cut"
    return ""


def _stitch(a, b):
    """拼接续写块并消除接缝重叠字符。"""
    a = a or ""
    b = b or ""
    if not a:
        return b
    if not b:
        return a
    last = a[-1:]
    if last.isalnum() or ("\u4e00" <= last <= "\u9fff"):
        bb = b.lstrip("\r\n")
        if bb:
            b = bb
    for k in range(min(60, len(a), len(b)), 3, -1):
        if a.endswith(b[:k]):
            return a + b[k:]
    return a + b


def _merge_overlap(a, b):
    return _stitch(a, b)


def _strip_workstyle(text):
    if not isinstance(text, str) or WORKSTYLE_MARK not in text:
        return text
    return _WORKSTYLE_BLOCK_RE.sub("", text).strip()


def _build_cont_body(body, partial_text, mode, max_tokens_cap=24576, profile=None):
    """构造非流式补刀请求：强关思考（强制思考画像例外）、封顶正文预算、剥除开工提示。"""
    b = copy.deepcopy(body)
    b["stream"] = False
    b.pop("stream_options", None)
    if (profile or {}).get("forced_thinking"):
        ctk = dict(b.get("chat_template_kwargs")) if isinstance(b.get("chat_template_kwargs"), dict) else {}
        ctk.pop("enable_thinking", None)
        ctk["preserve_thinking"] = True
        b["chat_template_kwargs"] = ctk
        if b.get("enable_thinking") is False:
            b.pop("enable_thinking", None)
        b.pop("reasoning_budget_tokens", None)
        b.pop("thinking_budget", None)
    else:
        b["chat_template_kwargs"] = {"enable_thinking": False}
        b["enable_thinking"] = False
        b["reasoning_budget_tokens"] = 512
    if isinstance(b.get("max_tokens"), int) and b["max_tokens"] > int(max_tokens_cap):
        b["max_tokens"] = int(max_tokens_cap)
    msgs = list(b.get("messages") or [])
    for m in msgs:
        if isinstance(m, dict) and m.get("role") == "system":
            c = m.get("content")
            if isinstance(c, str) and WORKSTYLE_MARK in c:
                m["content"] = _strip_workstyle(c)
            elif isinstance(c, list):
                for part in c:
                    if isinstance(part, dict) and isinstance(part.get("text"), str) and WORKSTYLE_MARK in part["text"]:
                        part["text"] = _strip_workstyle(part["text"])
    if mode == "cut" and (partial_text or "").strip():
        msgs += [
            {"role": "assistant", "content": partial_text},
            {"role": "user", "content": CONT_CUT_NUDGE},
        ]
        b.pop("tools", None)
        b.pop("tool_choice", None)
    else:
        msgs += [{"role": "user", "content": CONT_EMPTY_NUDGE}]
    b["messages"] = msgs
    return b


def _sse_chunk(cid, model, created, delta, finish):
    pkt = {
        "id": cid or "chatcmpl-gw",
        "object": "chat.completion.chunk",
        "created": created or int(time.time()),
        "model": model or "",
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
    }
    return b"data: " + json.dumps(pkt, ensure_ascii=False).encode("utf-8") + b"\n\n"


def _tc_deltas(tools):
    out = []
    for i, tc in enumerate(tools or []):
        fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
        name = fn.get("name") or tc.get("name") or "unknown_tool"
        args = fn.get("arguments") if fn else tc.get("arguments")
        if isinstance(args, (dict, list)):
            args = json.dumps(args, ensure_ascii=False)
        out.append({
            "index": i,
            "id": tc.get("id") or f"call_gw{i}",
            "type": "function",
            "function": {"name": name, "arguments": args or "{}"},
        })
    return out


def _inject_usage_cost(usage_obj, bill_info):
    if not isinstance(usage_obj, dict) or not isinstance(bill_info, dict):
        return
    usage_obj["cost"] = bill_info["cost_usd"]
    usage_obj["cost_details"] = {
        "currency": "CNY",
        "standard": bill_info["standard"],
        "tier": bill_info["tier"],
        "cost_cny": bill_info["cost_cny"],
        "cost_usd": bill_info["cost_usd"],
        "cached_tokens": bill_info["cached_tokens"],
        "miss_tokens": bill_info["miss_tokens"],
    }


# ============================================================
#  12. 安全快进自更新与 HTTP 服务器 / 处理器
# ============================================================
_RESTART_HELPER_CODE = r"""
import json, os, socket, subprocess, sys, time

cfg = json.loads(sys.argv[1])
base_dir = cfg["base_dir"]
port = int(cfg["port"])
old_pid = int(cfg["old_pid"])
delay_s = float(cfg["delay_s"])
cmd = list(cfg["cmd"])
log_path = cfg["log_path"]
my_pid = os.getpid()

def log(msg):
    try:
        os.makedirs(os.path.dirname(log_path), exist_ok=True)
        with open(log_path, "a", encoding="utf-8", errors="replace") as f:
            f.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}\n")
    except Exception:
        pass

def port_open(p):
    try:
        with socket.create_connection(("127.0.0.1", p), timeout=0.3):
            return True
    except OSError:
        return False

def kill_pid_only(pid):
    if pid <= 0 or pid == my_pid:
        return
    if os.name == "nt":
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        # 严禁加 /T，避免作为旧网关子进程的重启助手连带终止自己
        subprocess.run(["taskkill", "/F", "/PID", str(pid)], capture_output=True, timeout=10, creationflags=flags)
    else:
        import signal
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass

def find_listening_pids(p):
    pids = set()
    if os.name == "nt":
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            res = subprocess.run(["netstat", "-ano"], capture_output=True, text=False, timeout=10, creationflags=flags)
            out = (res.stdout or b"").decode("ascii", errors="ignore")
            for line in out.splitlines():
                parts = line.split()
                if len(parts) >= 5 and parts[3] == "LISTENING" and parts[1].rsplit(":", 1)[-1] == str(p):
                    if parts[4].isdigit():
                        pids.add(int(parts[4]))
        except Exception as e:
            log(f"netstat error: {e}")
    return pids

log(f"restart scheduled port={port} old_pid={old_pid} delay={delay_s}s")
time.sleep(max(0.1, delay_s))

targets = set(find_listening_pids(port))
if old_pid > 0:
    targets.add(old_pid)
targets.discard(my_pid)
for pid in sorted(targets):
    log(f"stopping pid={pid} (no /T)")
    kill_pid_only(pid)

deadline = time.monotonic() + 6.0
while port_open(port) and time.monotonic() < deadline:
    time.sleep(0.1)
if port_open(port):
    for pid in sorted(find_listening_pids(port) - {my_pid}):
        kill_pid_only(pid)
    time.sleep(0.5)

if port_open(port):
    log(f"ERROR port {port} still occupied; abort spawn")
    sys.exit(2)

kw = {
    "cwd": base_dir,
    "stdin": subprocess.DEVNULL,
    "stdout": subprocess.DEVNULL,
    "stderr": subprocess.DEVNULL,
    "close_fds": True,
    "env": os.environ.copy(),
}
if os.name == "nt":
    # 不混用 DETACHED_PROCESS 与 CREATE_NO_WINDOW
    kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
else:
    kw["start_new_session"] = True

proc = subprocess.Popen(cmd, **kw)
log(f"spawned new gateway pid={proc.pid}")
ready_deadline = time.monotonic() + 12.0
while time.monotonic() < ready_deadline:
    if proc.poll() is not None:
        log(f"ERROR new gateway exited early code={proc.returncode}")
        sys.exit(3)
    if port_open(port):
        log(f"OK gateway listening on :{port} pid={proc.pid}")
        sys.exit(0)
    time.sleep(0.2)
log(f"WARN gateway :{port} not ready within 12s pid={proc.pid}")
"""


def _spawn_detached_gateway_restart(base_dir, listen_port, old_pid, restart_cmd=None, logs_dir=LOGS_DIR, delay_s=0.8):
    """拉起独立无窗重启助手，仅终止监听 listen_port 的旧网关进程并重启（绝不碰引擎/MCP/托盘）。"""
    gw_py = os.path.join(base_dir, "gateway.py")
    if restart_cmd is None:
        extra_args = [a for a in sys.argv[1:] if a != "--selftest"]
        restart_cmd = [sys.executable, gw_py, *extra_args]
    cfg = {
        "base_dir": base_dir,
        "port": int(listen_port),
        "old_pid": int(old_pid),
        "delay_s": float(delay_s),
        "cmd": list(restart_cmd),
        "log_path": os.path.join(logs_dir, f"{int(listen_port)}_update_restart.log"),
    }
    kw = {
        "cwd": base_dir,
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
        "env": os.environ.copy(),
    }
    if os.name == "nt":
        # 不混用 DETACHED_PROCESS 与 CREATE_NO_WINDOW
        kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    else:
        kw["start_new_session"] = True
    return subprocess.Popen([sys.executable, "-c", _RESTART_HELPER_CODE, json.dumps(cfg)], **kw)


class GatewayUpdateManager:
    """线程安全的网关快进更新状态机：仅允许固定只读/快进 Git 动作，严禁 reset --hard。"""

    _CORE_PY_FILES = ("gateway.py", "cluster_mesh.py", "dashboard.py")

    def __init__(
        self,
        base_dir,
        node_role="follower",
        listen_port=8081,
        boot_id="",
        restart_callback=None,
        active_count_fn=None,
        version_state_fn=None,
        logs_dir=LOGS_DIR,
    ):
        self.base_dir = base_dir
        self.node_role = str(node_role or "follower")
        self.listen_port = int(listen_port or 8081)
        self.boot_id = boot_id or secrets.token_hex(8)
        self.restart_callback = restart_callback
        self.active_count_fn = active_count_fn or (lambda: 0)
        self.version_state_fn = version_state_fn
        self.logs_dir = logs_dir
        self._lock = threading.Lock()
        self._state = {
            "state": "idle",
            "progress": 0,
            "step": "idle",
            "message": "就绪",
            "node_role": self.node_role,
            "old_head": "",
            "new_head": "",
            "old_sha": "",
            "new_sha": "",
            "boot_id": self.boot_id,
            "updated": False,
            "error": "",
        }

    def _set(self, **kwargs):
        with self._lock:
            self._state.update(kwargs)

    def snapshot(self):
        with self._lock:
            return dict(self._state)

    def status_payload(self):
        git_commit, _ = cm.get_git_info(self.base_dir)
        disk_sha = cm.compute_core_sha256(self.base_dir)
        out = self.snapshot()
        out["git_commit"] = git_commit
        if self.version_state_fn is not None:
            vs = self.version_state_fn()
            out["version"] = vs["running_version"]
            out["disk_version"] = vs["disk_version"]
            out["core_sha256"] = vs["running_core_sha256"]
            out["disk_core_sha256"] = vs["disk_core_sha256"]
            out["pending_restart"] = vs["pending_restart"]
        else:
            out["core_sha256"] = disk_sha
        out["boot_id"] = self.boot_id
        out["node_role"] = self.node_role
        out["active_requests"] = int(self.active_count_fn() or 0)
        return out

    def _run_cmd(self, cmd, timeout_s=20.0):
        env = os.environ.copy()
        env["GIT_TERMINAL_PROMPT"] = "0"
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        kw = {
            "cwd": self.base_dir,
            "capture_output": True,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "timeout": timeout_s,
            "env": env,
        }
        if os.name == "nt":
            kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        return subprocess.run(cmd, **kw)

    def _git_head(self, short=False):
        args = ["git", "rev-parse", "--short", "HEAD"] if short else ["git", "rev-parse", "HEAD"]
        r = self._run_cmd(args, timeout_s=10.0)
        return r.stdout.strip() if r.returncode == 0 else ""

    def _merge_head_exists(self):
        r = self._run_cmd(["git", "rev-parse", "--git-dir"], timeout_s=5.0)
        if r.returncode != 0 or not r.stdout.strip():
            return False
        gdir = r.stdout.strip()
        if not os.path.isabs(gdir):
            gdir = os.path.join(self.base_dir, gdir)
        return os.path.exists(os.path.join(gdir, "MERGE_HEAD"))

    def _rollback_to(self, old_full_head):
        if self._merge_head_exists():
            try:
                self._run_cmd(["git", "merge", "--abort"], timeout_s=15.0)
            except Exception:
                pass
        cur = self._git_head(short=False)
        if old_full_head and cur and cur != old_full_head:
            self._run_cmd(["git", "reset", "--keep", old_full_head], timeout_s=15.0)

    def _verify_after_pull(self, old_full_head, cur_full_head):
        targets = list(self._CORE_PY_FILES)
        try:
            dr = self._run_cmd(["git", "diff", "--name-only", old_full_head, cur_full_head], timeout_s=10.0)
            if dr.returncode == 0:
                for line in dr.stdout.splitlines():
                    rel = line.strip()
                    if rel.endswith(".py") and rel not in targets:
                        targets.append(rel)
        except Exception:
            pass
        base_abs = os.path.abspath(self.base_dir)
        with tempfile.TemporaryDirectory() as pyc_dir:
            for idx, rel in enumerate(targets):
                fp = os.path.abspath(os.path.join(self.base_dir, rel))
                if not (fp == base_abs or fp.startswith(base_abs + os.sep)):
                    continue
                if os.path.isfile(fp):
                    py_compile.compile(fp, cfile=os.path.join(pyc_dir, f"{idx}.pyc"), doraise=True)
        chk_py = os.path.join(self.base_dir, "tools", "check_config.py")
        if os.path.isfile(chk_py):
            cr = self._run_cmd([sys.executable, chk_py], timeout_s=20.0)
            if cr.returncode != 0:
                detail = (cr.stderr or cr.stdout or "").strip()[:300]
                raise RuntimeError(f"check_config.py 失败: {detail or f'exit {cr.returncode}'}")

    def start(self, force=False):
        with self._lock:
            if self._state["state"] in ("running", "restarting"):
                return {
                    "started": False,
                    "already_running": True,
                    "needs_confirm": False,
                    "status": dict(self._state),
                }
            active = int(self.active_count_fn() or 0)
            if active > 0 and not force:
                return {
                    "started": False,
                    "already_running": False,
                    "needs_confirm": True,
                    "active_requests": active,
                    "status": dict(self._state),
                }
            self._state.update({
                "state": "running",
                "progress": 5,
                "step": "starting",
                "message": "正在初始化更新检查...",
                "old_head": "",
                "new_head": "",
                "old_sha": "",
                "new_sha": "",
                "updated": False,
                "error": "",
            })
            snap = dict(self._state)
        t = threading.Thread(target=self._run_update, daemon=True, name="gw-update")
        t.start()
        return {"started": True, "already_running": False, "needs_confirm": False, "status": snap}

    def _run_update(self):
        old_full_head = ""
        old_head = ""
        old_sha = ""
        try:
            self._set(progress=10, step="check_clean", message="检查工作区洁净度...")
            old_full_head = self._git_head(short=False)
            old_head = self._git_head(short=True) or "unknown"
            old_sha = cm.compute_core_sha256(self.base_dir)
            self._set(old_head=old_head, old_sha=old_sha)
            st = self._run_cmd(["git", "status", "--short"], timeout_s=10.0)
            if st.returncode != 0:
                err = (st.stderr or st.stdout or "git status 失败").strip()[:300]
                self._set(state="error", progress=10, step="check_clean", message="工作区检查失败", error=err)
                return
            if st.stdout.strip():
                self._set(
                    state="error", progress=10, step="check_clean",
                    message="工作区存在未提交改动，已中止更新",
                    error="检测到未提交改动，请先处理本地改动后再更新（绝不自动覆盖）。",
                )
                return

            self._set(progress=30, step="fetch", message="正在获取远端 origin/main 信息...")
            try:
                ft = self._run_cmd(["git", "fetch", "origin", "main"], timeout_s=25.0)
            except subprocess.TimeoutExpired:
                self._set(state="error", progress=30, step="fetch", message="拉取远端超时", error="git fetch origin main 超时（25s），请检查网络后重试。")
                return
            if ft.returncode != 0:
                err = (ft.stderr or ft.stdout or "git fetch 失败").strip()[:300]
                self._set(state="error", progress=30, step="fetch", message="获取远端失败", error=err)
                return

            self._set(progress=50, step="compare", message="正在对比本地与远端提交...")
            rl = self._run_cmd(["git", "rev-list", "--left-right", "--count", "HEAD...origin/main"], timeout_s=10.0)
            if rl.returncode != 0:
                err = (rl.stderr or rl.stdout or "版本对比失败").strip()[:300]
                self._set(state="error", progress=50, step="compare", message="版本对比失败", error=err)
                return
            parts = rl.stdout.strip().split()
            if len(parts) != 2 or not parts[0].isdigit() or not parts[1].isdigit():
                self._set(state="error", progress=50, step="compare", message="版本对比输出异常", error=rl.stdout.strip()[:200])
                return
            ahead, behind = int(parts[0]), int(parts[1])
            if behind == 0:
                msg = f"当前已是最新（{old_head} · {old_sha}）"
                if ahead > 0:
                    msg += f"（本地领先远端 {ahead} 个提交）"
                self._set(
                    state="up_to_date", progress=100, step="up_to_date",
                    message=msg, new_head=old_head, new_sha=old_sha, updated=False, error="",
                )
                return

            self._set(progress=62, step="pull", message=f"发现 {behind} 个新提交，正在快进拉取...")
            try:
                pl = self._run_cmd(["git", "pull", "--ff-only", "origin", "main"], timeout_s=30.0)
            except subprocess.TimeoutExpired:
                if self._merge_head_exists():
                    self._rollback_to(old_full_head)
                self._set(state="error", progress=62, step="pull", message="快进拉取超时", error="git pull --ff-only origin main 超时（30s）。")
                return
            cur_full_head = self._git_head(short=False)
            if pl.returncode != 0:
                if old_full_head and cur_full_head and cur_full_head != old_full_head:
                    self._rollback_to(old_full_head)
                elif self._merge_head_exists():
                    self._run_cmd(["git", "merge", "--abort"], timeout_s=15.0)
                err = (pl.stderr or pl.stdout or "git pull --ff-only 失败").strip()[:300]
                self._set(state="error", progress=62, step="pull", message="快进拉取失败（未重启）", error=err)
                return
            if old_full_head and cur_full_head == old_full_head:
                msg = f"当前已是最新（{old_head} · {old_sha}）"
                self._set(
                    state="up_to_date", progress=100, step="up_to_date",
                    message=msg, new_head=old_head, new_sha=old_sha, updated=False, error="",
                )
                return

            self._set(progress=76, step="verify", message="正在执行语法编译与配置门禁校验...")
            try:
                self._verify_after_pull(old_full_head, cur_full_head)
            except Exception as exc:
                # 仅在 pull 之后 HEAD 已相对 old_head 变动时执行回滚
                if old_full_head and cur_full_head and cur_full_head != old_full_head:
                    try:
                        self._rollback_to(old_full_head)
                    except Exception:
                        pass
                cm.get_git_info(self.base_dir, force=True)
                rb_sha = cm.compute_core_sha256(self.base_dir)
                self._set(
                    state="error", progress=76, step="rollback",
                    message=f"校验失败，已自动回滚至 {old_head}",
                    new_head=old_head, new_sha=rb_sha, updated=False,
                    error=str(exc)[:300],
                )
                return

            new_head, _ = cm.get_git_info(self.base_dir, force=True)
            new_sha = cm.compute_core_sha256(self.base_dir)
            self._set(
                state="restarting", progress=88, step="restarting",
                message=f"校验通过，正在重启 {self.listen_port} 网关...",
                new_head=new_head, new_sha=new_sha, updated=True, error="",
            )
            cb = self.restart_callback
            if cb is None:
                _spawn_detached_gateway_restart(
                    self.base_dir, self.listen_port, os.getpid(), logs_dir=self.logs_dir,
                )
            else:
                cb(os.getpid())
        except Exception as exc:
            self._set(
                state="error", step="error",
                message="更新过程发生异常",
                error=f"{type(exc).__name__}: {exc}"[:300],
            )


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


def match_profile_id_from_identity(profiles, identity):
    """按后端真实返回的模型名/family/aliases 匹配本机 profiles，返回唯一档案 id（空串表示未确认）。"""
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


def _http_get_local_json(url, headers=None, timeout_s=0.6):
    try:
        req = urllib.request.Request(url, headers=dict(headers or {}), method="GET")
        with _LOCAL_OPENER.open(req, timeout=timeout_s) as r:
            if r.status == 200:
                return json.loads(r.read().decode("utf-8", errors="replace"))
    except Exception:
        pass
    return None


def probe_backend_identity(backend_host, backend_port, backend_api_key="", timeout_s=0.6):
    """探测真实推理引擎的模型标识（/health、/v1/status、/v1/models），作为状态单一事实源。"""
    hdrs = {}
    if backend_api_key:
        hdrs["Authorization"] = f"Bearer {backend_api_key}"
    base_url = f"http://{backend_host}:{int(backend_port)}"
    tokens = set()
    family = ""
    online = False
    for path in ("/health", "/v1/status"):
        d = _http_get_local_json(base_url + path, hdrs, timeout_s=timeout_s)
        if not isinstance(d, dict):
            continue
        online = True
        for key in ("model", "name"):
            val = d.get(key)
            if isinstance(val, str) and val.strip():
                tokens.add(val.strip())
        fam = d.get("family")
        if isinstance(fam, str) and fam.strip():
            family = fam.strip()
            tokens.add(family.strip())
        aliases = d.get("aliases")
        if isinstance(aliases, list):
            for a in aliases:
                if isinstance(a, str) and a.strip():
                    tokens.add(a.strip())
    d_models = _http_get_local_json(base_url + "/v1/models", hdrs, timeout_s=timeout_s)
    if isinstance(d_models, dict):
        online = True
        for item in d_models.get("data") or []:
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
    return {"online": online, "tokens": tokens, "family": family}


class EngineSwitchManager:
    """不停网关（:8081）热切换推理引擎（:8083）管理器：互斥锁、优雅停机、调度保留、失败不崩网关。"""

    def __init__(
        self,
        base_dir,
        node_cfg,
        backend_host="127.0.0.1",
        backend_port=8083,
        backend_api_key="",
        active_profile_id="",
        active_profile_name="",
        queue=None,
        gpu=None,
        logs_dir=LOGS_DIR,
        runtime_dir=RUNTIME_DIR,
        on_switched=None,
        stop_fn=None,
        start_fn=None,
        health_fn=None,
        drain_timeout_s=10.0,
        graceful_wait_s=None,
        vram_wait_s=10.0,
    ):
        self.base_dir = base_dir
        self.node_cfg = copy.deepcopy(node_cfg or {})
        self.backend_host = str(backend_host or "127.0.0.1")
        self.backend_port = int(backend_port or 8083)
        self.backend_api_key = str(backend_api_key or "")
        self.queue = queue
        self.gpu = gpu
        self.logs_dir = logs_dir
        self.runtime_dir = runtime_dir
        self.on_switched = on_switched
        self._stop_fn = stop_fn
        self._start_fn = start_fn
        self._health_fn = health_fn
        self.drain_timeout_s = max(0.0, float(drain_timeout_s))
        self.graceful_wait_s = float(graceful_wait_s if graceful_wait_s is not None else (5.0 if os.name == "nt" else 10.0))
        self.vram_wait_s = max(0.0, float(vram_wait_s))

        self._lock = threading.Lock()
        self._switch_lock = threading.Lock()
        self._reconcile_lock = threading.Lock()
        self._last_reconcile_ts = 0.0
        self._ready_event = threading.Event()
        self._ready_event.set()
        self._proc = None

        pid, pname = self._resolve_initial_active(self.node_cfg, active_profile_id, active_profile_name)
        self.active_profile_id = pid
        self.active_profile_name = pname
        self._state = {
            "switch_state": "idle",  # idle | switching | error
            "switch_seq": 0,
            "progress": 0,
            "step": "idle",
            "message": "就绪",
            "error": "",
            "target_profile_id": "",
            "target_profile_name": "",
            "started_at": 0.0,
            "finished_at": 0.0,
            "elapsed_s": 0.0,
        }

    def _read_active_backend_file(self):
        ab = os.path.join(self.runtime_dir, "active_backend.json")
        if not os.path.isfile(ab):
            return {}
        try:
            with open(ab, "r", encoding="utf-8-sig") as f:
                d = json.load(f)
            return d if isinstance(d, dict) else {}
        except Exception:
            return {}

    def _fetch_backend_identity(self, timeout_s=0.6):
        return probe_backend_identity(
            self.backend_host, self.backend_port, self.backend_api_key, timeout_s=timeout_s,
        )

    def _engine_record_profile_id(self, profiles):
        rec = stop_services.read_engine_pid(self.runtime_dir)
        if not rec:
            return ""
        pid = int(rec.get("pid") or 0)
        if pid <= 0 or not self._pid_alive(pid):
            return ""
        rec_ct = rec.get("created_at")
        if rec_ct is not None:
            cur_ct = stop_services._process_create_time(pid)
            if cur_ct is not None and abs(cur_ct - float(rec_ct)) > 1.5:
                return ""
        cands = [
            str(rec.get("profile_id") or "").strip().lower(),
            str(rec.get("profile_name") or "").strip().lower(),
        ]
        for cand in cands:
            if not cand:
                continue
            for p in profiles or []:
                for k in ("id", "name", "local_model_id"):
                    if str(p.get(k) or "").strip().lower() == cand:
                        return str(p.get("id") or "")
        return ""

    def _apply_runtime_profile(self, base_cfg, target, detected_id, detected_name):
        eff_cfg = launcher.apply_engine_profile(base_cfg, target)
        mdl = eff_cfg.get("model") or {}
        mdl_name = str(mdl.get("name") or mdl.get("local_model_id") or detected_name)
        try:
            profiles_doc = cm.load_model_profiles(self.base_dir)
            fam_id, new_profile = cm.match_model_profile(mdl_name, profiles_doc)
        except Exception:
            fam_id, new_profile = "", {}
        eff_cfg.setdefault("_meta", {})["model_family"] = fam_id
        eff_cfg["_meta"]["capability_tags"] = list((new_profile or {}).get("capability_tags") or [])
        eff_ctx = int(mdl.get("max_context") or 131072)
        with self._lock:
            self.node_cfg = copy.deepcopy(eff_cfg)
            self.active_profile_id = detected_id
            self.active_profile_name = detected_name
        os.environ["STRATA_ACTIVE_PROFILE"] = detected_id
        try:
            launcher.write_active_backend(
                mdl_name, eff_ctx, profile_id=detected_id, runtime_dir=self.runtime_dir,
            )
        except Exception:
            pass
        if callable(self.on_switched):
            try:
                self.on_switched(eff_cfg, new_profile or {}, detected_id, detected_name)
            except Exception as exc:
                LOG.write_line("gateway", f"[SYNC] 同步运行态配置回调异常: {exc}")
        elif self.queue is not None and hasattr(self.queue, "reset_backend_cache"):
            try:
                self.queue.reset_backend_cache(model_name=mdl_name, total_ctx=eff_ctx)
            except Exception:
                pass

    def _reconcile_active_from_runtime(self, base_cfg=None, force=False):
        """以实际在线引擎为单一事实源校正 active_profile_id/name 与运行态配置。"""
        if base_cfg is None:
            base_cfg, _prof, _doc = self._load_fresh_config()
        profiles = launcher.get_engine_profiles(base_cfg)
        if not profiles:
            return ""
        now = time.monotonic()
        if not force and self._last_reconcile_ts and (now - self._last_reconcile_ts) < 1.0:
            return ""
        with self._reconcile_lock:
            if not force and self._last_reconcile_ts and (time.monotonic() - self._last_reconcile_ts) < 1.0:
                return ""
            ident = self._fetch_backend_identity(timeout_s=0.6)
            self._last_reconcile_ts = time.monotonic()
            if not isinstance(ident, dict) or not ident.get("online"):
                return ""
            detected = match_profile_id_from_identity(profiles, ident)
            if not detected:
                detected = self._engine_record_profile_id(profiles)
            if not detected:
                return ""
            target = self._find_profile(base_cfg, detected)
            if target is None:
                return ""
            did = str(target.get("id") or detected)
            dname = str(target.get("name") or target.get("local_model_id") or did)
            with self._lock:
                cur_id = str(self.active_profile_id or "")
                cur_name = str(self.active_profile_name or "")
            if did.lower() != cur_id.lower() or dname != cur_name:
                LOG.write_line(
                    "gateway",
                    f"[SYNC] 按实际运行引擎校正活跃档案: {cur_id or '-'}({cur_name or '-'}) -> {did}({dname})",
                )
                self._apply_runtime_profile(base_cfg, target, did, dname)
            return did

    def _backend_identity_matches_profile(self, base_cfg, profile_id, timeout_s=0.6):
        if not profile_id:
            return False
        ident = self._fetch_backend_identity(timeout_s=timeout_s)
        if not isinstance(ident, dict) or not ident.get("online"):
            return False
        profiles = launcher.get_engine_profiles(base_cfg)
        matched = match_profile_id_from_identity(profiles, ident)
        return bool(matched and matched.lower() == str(profile_id).lower())

    def _resolve_initial_active(self, node_cfg, active_profile_id="", active_profile_name=""):
        profiles = launcher.get_engine_profiles(node_cfg)
        mdl = node_cfg.get("model") or {}
        if not profiles:
            return (
                str(active_profile_id or mdl.get("id") or mdl.get("local_model_id") or "default"),
                str(active_profile_name or mdl.get("name") or mdl.get("local_model_id") or "local-model"),
            )
        ab = self._read_active_backend_file()
        candidates = [
            str(active_profile_id or "").strip(),
            str(ab.get("profile_id") or "").strip(),
            str(ab.get("model_name") or "").strip(),
            str(mdl.get("local_model_id") or "").strip(),
            str(mdl.get("name") or "").strip(),
        ]
        for cand in candidates:
            if not cand:
                continue
            low = cand.lower()
            for p in profiles:
                for k in ("id", "name", "local_model_id"):
                    if str(p.get(k) or "").strip().lower() == low:
                        return str(p.get("id") or ""), str(p.get("name") or p.get("local_model_id") or p.get("id") or "")
        p0 = profiles[0]
        return str(p0.get("id") or ""), str(p0.get("name") or p0.get("local_model_id") or p0.get("id") or "")

    def _load_fresh_config(self):
        try:
            return cm.load_node_config(self.base_dir)
        except Exception:
            return copy.deepcopy(self.node_cfg), {}, cm.load_model_profiles(self.base_dir)

    def _build_safe_profiles(self, node_cfg, active_id):
        raw_profs = launcher.get_engine_profiles(node_cfg)
        mdl = node_cfg.get("model") or {}
        eng = node_cfg.get("engine") or {}
        profiles_doc = cm.load_model_profiles(self.base_dir)
        out = []
        if raw_profs:
            for p in raw_profs:
                pid = str(p.get("id") or "")
                pname = str(p.get("name") or p.get("local_model_id") or pid)
                local_mid = str(p.get("local_model_id") or (p.get("model") or {}).get("local_model_id") or pname)
                ctx_v = int(p.get("max_context") or (p.get("model") or {}).get("max_context") or mdl.get("max_context") or 0)
                arch_v = str(p.get("arch") or (p.get("model") or {}).get("arch") or mdl.get("arch") or "")
                mode_v = str((p.get("engine") or {}).get("mode") or eng.get("mode") or "strata").lower()
                fam_id, _ = cm.match_model_profile(pname or local_mid, profiles_doc)
                out.append({
                    "id": pid,
                    "name": pname,
                    "local_model_id": local_mid,
                    "max_context": ctx_v,
                    "arch": arch_v,
                    "family": fam_id,
                    "mode": mode_v,
                    "summary": launcher._extract_profile_summary(p, node_cfg),
                    "active": bool(active_id and pid.lower() == active_id.lower()),
                })
            return out
        pname = str(mdl.get("name") or mdl.get("local_model_id") or "local-model")
        pid = str(active_id or mdl.get("id") or mdl.get("local_model_id") or "default")
        fam_id, _ = cm.match_model_profile(pname, profiles_doc)
        return [{
            "id": pid,
            "name": pname,
            "local_model_id": str(mdl.get("local_model_id") or pname),
            "max_context": int(mdl.get("max_context") or 0),
            "arch": str(mdl.get("arch") or ""),
            "family": fam_id,
            "mode": str(eng.get("mode") or "strata").lower(),
            "summary": "",
            "active": True,
        }]

    def _find_profile(self, node_cfg, selector):
        sel = str(selector or "").strip().lower()
        if not sel:
            return None
        profiles = launcher.get_engine_profiles(node_cfg)
        for field in ("id", "name", "local_model_id"):
            for p in profiles:
                if str(p.get(field) or "").strip().lower() == sel:
                    return p
        if not profiles:
            mdl = node_cfg.get("model") or {}
            cands = {
                str(mdl.get("id") or "").strip().lower(),
                str(mdl.get("name") or "").strip().lower(),
                str(mdl.get("local_model_id") or "").strip().lower(),
            }
            if sel in cands and sel:
                return {"id": str(mdl.get("id") or sel), "name": str(mdl.get("name") or sel)}
        return None

    def _probe_json_path(self, path, timeout_s=0.7):
        hdrs = {}
        if self.backend_api_key:
            hdrs["Authorization"] = f"Bearer {self.backend_api_key}"
        url = f"http://{self.backend_host}:{self.backend_port}{path}"
        try:
            req = urllib.request.Request(url, headers=hdrs, method="GET")
            with _LOCAL_OPENER.open(req, timeout=timeout_s) as r:
                if r.status == 200:
                    raw = r.read().decode("utf-8", errors="replace")
                    try:
                        json.loads(raw)
                    except Exception:
                        pass
                    return True
        except Exception:
            pass
        return False

    def _probe_backend_online(self, ready_paths=None, timeout_s=0.7):
        if self._health_fn is not None:
            try:
                return bool(self._health_fn())
            except Exception:
                return False
        if not launcher.is_port_open(self.backend_port, self.backend_host):
            return False
        paths = [str(p).strip() for p in (ready_paths or ("/health", "/v1/models")) if str(p).strip()]
        for rp in paths:
            if self._probe_json_path(rp, timeout_s=timeout_s):
                return True
        return False

    def _set(self, **kwargs):
        with self._lock:
            self._state.update(kwargs)

    def snapshot(self):
        with self._lock:
            out = dict(self._state)
            out["active_profile_id"] = self.active_profile_id
            out["active_profile_name"] = self.active_profile_name
            return out

    def is_switching(self):
        with self._lock:
            return self._state["switch_state"] == "switching"

    def error_message(self):
        with self._lock:
            return str(self._state.get("error") or self._state.get("message") or "切换失败")

    def wait_if_switching(self, timeout_s=60.0, client_sock=None):
        """请求到达时若正在热切，挂起等待就绪或及时响应断连/失败/超时。"""
        if not self.is_switching():
            return "ready"
        deadline = time.monotonic() + max(1.0, float(timeout_s))
        while not self._ready_event.is_set():
            if _client_sock_eof(client_sock):
                return "disconnected"
            rem = deadline - time.monotonic()
            if rem <= 0:
                return "timeout"
            self._ready_event.wait(min(0.2, rem))
        with self._lock:
            return "error" if self._state["switch_state"] == "error" else "ready"

    def summary_payload(self, backend_online=True):
        """供 /v1/stats 使用的轻量快照（不触发磁盘重载或后端探测）。"""
        snap = self.snapshot()
        sw_st = snap["switch_state"]
        if sw_st == "switching":
            eng_st = "switching"
        elif sw_st == "error" or not backend_online:
            eng_st = "error"
        else:
            eng_st = "running"
        snap["engine_state"] = eng_st
        return snap

    def get_status_payload(self):
        base_cfg, _prof, _doc = self._load_fresh_config()
        snap = self.snapshot()
        if snap["switch_state"] != "switching":
            try:
                self._reconcile_active_from_runtime(base_cfg=base_cfg, force=False)
            except Exception:
                pass
            snap = self.snapshot()
        sw_st = snap["switch_state"]
        if sw_st == "switching":
            backend_online = False
            eng_st = "switching"
        else:
            backend_online = self._probe_backend_online(timeout_s=0.6)
            eng_st = "running" if (backend_online and sw_st != "error") else "error"
        labels = {"running": "运行中", "switching": "切换中", "error": "异常"}
        with self._lock:
            cur_cfg = copy.deepcopy(self.node_cfg)
        mdl = cur_cfg.get("model") or {}
        meta = cur_cfg.get("_meta") or {}
        profiles = self._build_safe_profiles(base_cfg, snap["active_profile_id"])
        return {
            **snap,
            "engine_state": eng_st,
            "status_label": labels[eng_st],
            "backend_online": backend_online,
            "active_model_name": str(mdl.get("name") or snap["active_profile_name"] or ""),
            "active_local_model_id": str(mdl.get("local_model_id") or mdl.get("name") or ""),
            "active_max_context": int(mdl.get("max_context") or 0),
            "active_family": str(meta.get("model_family") or ""),
            "profiles": profiles,
        }

    def start_switch(self, selector):
        sel = str(selector or "").strip()
        if not sel:
            return {"ok": False, "code": 400, "error": "缺少目标模型档案参数 profile"}
        base_cfg, _prof, profiles_doc = self._load_fresh_config()
        target = self._find_profile(base_cfg, sel)
        if target is None:
            return {"ok": False, "code": 404, "error": f"未找到模型档案: {sel}"}

        if not self._switch_lock.acquire(blocking=False):
            return {
                "ok": False,
                "code": 409,
                "already_switching": True,
                "error": "正在切换模型，请勿重复操作",
                "status": self.snapshot(),
            }
        try:
            target_id = str(target.get("id") or "")
            target_name = str(target.get("name") or target.get("local_model_id") or target_id)
            with self._lock:
                cur_sw = self._state["switch_state"]
            running_id = ""
            if cur_sw != "switching":
                try:
                    running_id = self._reconcile_active_from_runtime(base_cfg=base_cfg, force=True)
                except Exception:
                    running_id = ""
            with self._lock:
                is_same = bool(
                    target_id and running_id
                    and target_id.lower() == running_id.lower()
                )
                cur_sw = self._state["switch_state"]
            if (
                is_same
                and cur_sw != "error"
                and self._backend_identity_matches_profile(base_cfg, target_id, timeout_s=0.6)
                and self._probe_backend_online(timeout_s=0.6)
            ):
                self._switch_lock.release()
                return {
                    "ok": True,
                    "started": False,
                    "already_active": True,
                    "status": self.get_status_payload(),
                }
            with self._lock:
                self._state["switch_seq"] += 1
                self._state.update({
                    "switch_state": "switching",
                    "progress": 5,
                    "step": "draining",
                    "message": f"正在准备切换为 {target_name}...",
                    "error": "",
                    "target_profile_id": target_id,
                    "target_profile_name": target_name,
                    "started_at": time.time(),
                    "finished_at": 0.0,
                    "elapsed_s": 0.0,
                })
                snap = dict(self._state)
                snap["active_profile_id"] = self.active_profile_id
                snap["active_profile_name"] = self.active_profile_name
            self._ready_event.clear()
            if self.queue is not None:
                self.queue.set_paused(True)
            t = threading.Thread(
                target=self._run_switch,
                args=(base_cfg, profiles_doc, target, target_id, target_name),
                daemon=True,
                name="gw-model-switch",
            )
            t.start()
            return {"ok": True, "started": True, "already_active": False, "status": snap}
        except Exception as exc:
            if self.queue is not None:
                self.queue.set_paused(False)
            self._ready_event.set()
            self._switch_lock.release()
            return {"ok": False, "code": 500, "error": f"启动切换任务失败: {exc}"}

    def _find_port_pids(self, port):
        try:
            return stop_services.find_listening_pids(port)
        except Exception as e:
            LOG.write_line("gateway", f"[SWITCH] 查询端口 :{port} 监听进程失败: {e}")
            return set()

    def _pid_alive(self, pid):
        p = int(pid or 0)
        if p <= 0:
            return False
        try:
            import psutil
            return psutil.pid_exists(p) and psutil.Process(p).status() != psutil.STATUS_ZOMBIE
        except Exception:
            pass
        if os.name == "nt":
            try:
                flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
                res = subprocess.run(["tasklist", "/FI", f"PID eq {p}", "/NH"], capture_output=True, text=False, timeout=5, creationflags=flags)
                out = (res.stdout or b"").decode("ascii", errors="ignore")
                return str(p) in out
            except Exception:
                return False
        try:
            os.kill(p, 0)
            return True
        except OSError:
            return False

    def _get_vram_used_mb(self):
        if self.gpu is None:
            return 0
        try:
            st = self.gpu.get_status()
            return int(st.get("vram_used_mb") or 0) if st.get("available") else 0
        except Exception:
            return 0

    def _stop_old_engine(self):
        if self._stop_fn is not None:
            self._stop_fn(self.backend_port)
            with self._lock:
                self._proc = None
            return
        targets = set(self._find_port_pids(self.backend_port))
        with self._lock:
            owned_proc = self._proc
        if owned_proc is not None and owned_proc.poll() is None:
            targets.add(int(owned_proc.pid))
        rec = stop_services.read_engine_pid(self.runtime_dir)
        if rec:
            rec_pid = int(rec.get("pid") or 0)
            rec_ct = rec.get("created_at")
            if rec_pid > 0 and rec_pid != os.getpid():
                if rec_ct is None:
                    targets.add(rec_pid)
                else:
                    cur_ct = stop_services._process_create_time(rec_pid)
                    if cur_ct is not None and abs(cur_ct - float(rec_ct)) <= 1.5:
                        targets.add(rec_pid)
        targets.discard(os.getpid())
        targets = {p for p in targets if p > 0}
        pre_vram = self._get_vram_used_mb()

        # 先尝试优雅停止（Windows 对独立进程组发 CTRL_BREAK_EVENT，POSIX 发 SIGTERM）
        if targets:
            LOG.write_line("gateway", f"[SWITCH] 正在优雅停止旧 :{self.backend_port} 引擎进程 pids={sorted(targets)}")
            if os.name == "nt":
                if owned_proc is not None and owned_proc.poll() is None and owned_proc.pid != os.getpid():
                    try:
                        os.kill(owned_proc.pid, signal.CTRL_BREAK_EVENT)
                    except Exception:
                        pass
            else:
                for pid in sorted(targets):
                    try:
                        os.kill(pid, signal.SIGTERM)
                    except ProcessLookupError:
                        pass
            deadline = time.monotonic() + self.graceful_wait_s
            while time.monotonic() < deadline:
                port_open = launcher.is_port_open(self.backend_port, self.backend_host)
                alive = [p for p in targets if self._pid_alive(p)]
                if not port_open and not alive:
                    break
                time.sleep(0.25)

        # 超时或仍存在残留监听时强制按进程树清理
        leftover = set(self._find_port_pids(self.backend_port)) | {p for p in targets if self._pid_alive(p)}
        leftover.discard(os.getpid())
        for pid in sorted(leftover):
            LOG.write_line("gateway", f"[SWITCH] 优雅停止超时，强制清理进程树 PID={pid}")
            stop_services.kill_pid_tree(pid)

        port_deadline = time.monotonic() + 10.0
        while launcher.is_port_open(self.backend_port, self.backend_host) and time.monotonic() < port_deadline:
            time.sleep(0.2)
        if os.name == "nt" and launcher.is_port_open(self.backend_port, self.backend_host):
            stop_services.kill_strata_exes()
            extra_dl = time.monotonic() + 5.0
            while launcher.is_port_open(self.backend_port, self.backend_host) and time.monotonic() < extra_dl:
                time.sleep(0.2)
        if launcher.is_port_open(self.backend_port, self.backend_host):
            raise RuntimeError(f"端口 :{self.backend_port} 仍被占用，旧引擎未能退出")

        # 确认显存回落（设上限避免桌面程序占用显存时永久阻塞）
        if pre_vram > 4096 and self.vram_wait_s > 0:
            target_vram = max(2048, int(pre_vram * 0.45))
            v_dl = time.monotonic() + self.vram_wait_s
            while time.monotonic() < v_dl:
                cur_vram = self._get_vram_used_mb()
                if cur_vram <= target_vram:
                    break
                time.sleep(0.5)
            else:
                if os.name == "nt":
                    stop_services.kill_strata_exes()
                    time.sleep(1.0)

        stop_services.clear_engine_pid(runtime_dir=self.runtime_dir)
        with self._lock:
            self._proc = None

    def _read_log_tail(self, log_path, start_offset=0, max_chars=700):
        if not log_path or not os.path.isfile(log_path):
            return ""
        try:
            size = os.path.getsize(log_path)
            pos = max(0, min(int(start_offset or 0), size))
            with open(log_path, "rb") as f:
                if pos > 0:
                    f.seek(pos)
                txt = f.read().decode("utf-8", errors="replace")
            lines = [ln.strip() for ln in txt.splitlines() if ln.strip()]
            return " | ".join(lines[-8:])[-max_chars:]
        except Exception:
            return ""

    def _start_new_engine(self, eff_cfg, spec, target_id="", target_name=""):
        if self._start_fn is not None:
            return self._start_fn(eff_cfg, spec)
        if spec["mode"] == "strata" and spec["server_py"] and not os.path.isfile(spec["server_py"]):
            raise RuntimeError(f"未找到引擎服务入口: {spec['server_py']}")
        if not spec["cmd"]:
            raise RuntimeError(f"engine.mode={spec['mode']} 未配置启动命令 cmd")
        os.makedirs(self.logs_dir, exist_ok=True)
        log_path = stop_services.engine_log_path(self.backend_port, spec["mode"], logs_dir=self.logs_dir)
        log_fh = open(log_path, "ab", buffering=0)
        start_offset = 0
        try:
            start_offset = log_fh.tell()
            label = target_name or (eff_cfg.get("model") or {}).get("name") or target_id or spec["mode"]
            id_tag = f" ({target_id}, mode={spec['mode']})" if target_id else f" (mode={spec['mode']})"
            marker = (
                f"\n=== [HOT-SWITCH] 切换至 {label}{id_tag} [{time.strftime('%Y-%m-%d %H:%M:%S')}] ===\n"
                f"cmd={spec['cmd']}\n"
            )
            log_fh.write(marker.encode("utf-8", errors="replace"))
            log_fh.flush()
            eng = eff_cfg.get("engine") or {}
            low_prio = bool(eng.get("low_priority", True))
            reserve_cores = int(eng.get("reserve_cores", 2))
            kw = {
                "cwd": spec["cwd"],
                "env": spec["env"],
                "stdin": subprocess.DEVNULL,
                "stdout": log_fh,
                "stderr": subprocess.STDOUT,
            }
            if os.name == "nt":
                flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                if low_prio:
                    flags |= launcher.BELOW_NORMAL_PRIORITY_CLASS
                kw["creationflags"] = flags
            else:
                kw["start_new_session"] = True
            proc = subprocess.Popen(spec["cmd"], **kw)
            launcher._apply_engine_process_limits(
                proc,
                low_priority=low_prio,
                reserve_cores=reserve_cores,
                log_fn=lambda m: LOG.write_line("gateway", f"[SWITCH] {m}"),
            )
            stop_services.write_engine_pid(
                proc.pid, self.backend_port, runtime_dir=self.runtime_dir,
                log_path=log_path, log_offset=start_offset,
                profile_id=target_id, profile_name=label, mode=spec["mode"],
            )
            with self._lock:
                self._proc = proc
            return proc, log_path, start_offset
        finally:
            try:
                log_fh.close()
            except Exception:
                pass

    def _run_switch(self, base_cfg, profiles_doc, target_profile, target_id, target_name):
        t_start = time.monotonic()
        try:
            LOG.write_line("gateway", f"[SWITCH] 开始热切换模型 -> id={target_id} name={target_name}")
            # 1) 排空在途请求（有超时保护）
            if self.queue is not None and self.drain_timeout_s > 0:
                drain_dl = time.monotonic() + self.drain_timeout_s
                while time.monotonic() < drain_dl:
                    act_n = int(self.queue.snapshot().get("active_text") or 0)
                    if act_n <= 0:
                        break
                    self._set(progress=10, step="draining", message=f"等待 {act_n} 个在途请求完成...")
                    time.sleep(0.2)

            # 2) 优雅停止旧 :8083 进程并确认端口/显存释放
            self._set(progress=25, step="stopping", message=f"正在停止旧 :{self.backend_port} 引擎...")
            self._stop_old_engine()

            # 3) 从全新基础配置合并目标档案（严防上一模型参数泄漏）
            self._set(progress=42, step="starting", message=f"正在启动 {target_name}...")
            eff_cfg = launcher.apply_engine_profile(base_cfg, target_profile)
            write_files = self._start_fn is None
            spec = launcher.build_engine_command_and_config(eff_cfg, write_files=write_files)
            proc, log_path, start_offset = self._start_new_engine(
                eff_cfg, spec, target_id=target_id, target_name=target_name,
            )

            # 4) 轮询健康检查等待新引擎就绪
            ready_paths = spec.get("ready_paths") or ["/health", "/v1/models"]
            ready_timeout_s = max(10, int(spec.get("ready_timeout_s") or 120))
            poll_dl = time.monotonic() + ready_timeout_s
            while time.monotonic() < poll_dl:
                if proc is not None and proc.poll() is not None:
                    stop_services.clear_engine_pid(expected_pid=proc.pid, runtime_dir=self.runtime_dir)
                    tail = self._read_log_tail(log_path, start_offset)
                    raise RuntimeError(f"新引擎退出 code={proc.returncode}" + (f" | {tail}" if tail else ""))
                if self._probe_backend_online(ready_paths=ready_paths, timeout_s=0.8):
                    break
                el = time.monotonic() - t_start
                pct = min(92, 50 + int(el / max(1.0, float(ready_timeout_s)) * 42))
                self._set(progress=pct, step="health_check", message=f"等待 {target_name} 就绪 ({int(el)}s)...")
                time.sleep(0.4)
            else:
                if proc is not None and proc.poll() is None:
                    LOG.write_line("gateway", f"[SWITCH] 健康检查超时，清理挂起的新引擎进程树 PID={proc.pid}")
                    stop_services.kill_pid_tree(proc.pid)
                    stop_services.clear_engine_pid(expected_pid=proc.pid, runtime_dir=self.runtime_dir)
                    with self._lock:
                        if self._proc is proc:
                            self._proc = None
                tail = self._read_log_tail(log_path, start_offset)
                raise RuntimeError(f"等待 :{self.backend_port} 健康检查超时 ({ready_timeout_s}s)" + (f" | {tail}" if tail else ""))

            # 5) 就绪后原子切换运行态配置与元数据
            mdl = eff_cfg.get("model") or {}
            mdl_name = str(mdl.get("name") or mdl.get("local_model_id") or target_name)
            fam_id, new_profile = cm.match_model_profile(mdl_name, profiles_doc)
            eff_cfg.setdefault("_meta", {})["model_family"] = fam_id
            eff_cfg["_meta"]["capability_tags"] = list(new_profile.get("capability_tags") or [])
            eff_ctx = int(mdl.get("max_context") or 131072)
            launcher.write_active_backend(mdl_name, eff_ctx, profile_id=target_id, runtime_dir=self.runtime_dir)
            os.environ["STRATA_ACTIVE_PROFILE"] = target_id
            if callable(self.on_switched):
                self.on_switched(eff_cfg, new_profile, target_id, target_name)
            with self._lock:
                self.node_cfg = copy.deepcopy(eff_cfg)
                self.active_profile_id = target_id
                self.active_profile_name = target_name
            elapsed = round(time.monotonic() - t_start, 1)
            self._set(
                switch_state="idle",
                progress=100,
                step="ready",
                message=f"已切换为 {target_name}（{elapsed}s）",
                error="",
                finished_at=time.time(),
                elapsed_s=elapsed,
            )
            LOG.write_line("gateway", f"[SWITCH-OK] 已切换为 id={target_id} name={target_name} ctx={eff_ctx} family={fam_id} elapsed={elapsed}s")
        except Exception as exc:
            elapsed = round(time.monotonic() - t_start, 1)
            err_txt = f"{type(exc).__name__}: {exc}"[:500] if not isinstance(exc, RuntimeError) else str(exc)[:500]
            LOG.write_line("gateway", f"[SWITCH-ERR] 目标={target_name}({target_id}) 耗时={elapsed}s err={err_txt}")
            self._set(
                switch_state="error",
                step="error",
                message=f"切换至 {target_name} 失败",
                error=err_txt,
                finished_at=time.time(),
                elapsed_s=elapsed,
            )
        finally:
            if self.queue is not None:
                self.queue.set_paused(False)
            self._ready_event.set()
            self._switch_lock.release()

    def stop_owned_engine(self):
        """仅在网关收到前台 Ctrl+C 退出时清理当前由网关热切拉起的引擎进程树（不影响无 /T 的网关更新重启）。"""
        with self._lock:
            proc = self._proc
            self._proc = None
        if proc is not None and proc.poll() is None:
            LOG.write_line("gateway", f"[SWITCH] 网关退出，清理当前引擎进程树 PID={proc.pid}")
            stop_services.kill_pid_tree(proc.pid)
            stop_services.clear_engine_pid(expected_pid=proc.pid, runtime_dir=self.runtime_dir)


class ExclusiveThreadingHTTPServer(ThreadingMixIn, HTTPServer):
    daemon_threads = True
    allow_reuse_address = os.name != "nt"

    def server_bind(self):
        if os.name == "nt" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            try:
                self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            except Exception:
                pass
        super().server_bind()


class StrataGatewayServer(ExclusiveThreadingHTTPServer):
    def __init__(self, server_address, handler_cls, node_cfg, profile, profiles_doc, base_dir=BASE_DIR, active_profile_id="", active_profile_name=""):
        self.base_dir = base_dir
        self.node_cfg = node_cfg
        self.profile = profile
        self.profiles_doc = profiles_doc
        net = node_cfg.get("network") or {}
        mdl = node_cfg.get("model") or {}
        gw = node_cfg.get("gateway") or {}
        self.backend_host = str(net.get("backend_host", "127.0.0.1"))
        self.backend_port = int(net.get("backend_port", 8083))
        self.backend_api_key = str(net.get("backend_api_key", ""))
        self.backend_timeout_s = _env_pos_float("STRATA_BACKEND_TIMEOUT_S", net.get("backend_timeout_s", 1200.0))
        self.local_lan_ip = _detect_local_lan_ip(net.get("lan_ip", ""))
        self.local_ip_tag = _extract_ip_tag(self.local_lan_ip, fallback_tag="local")
        self.proto_translate = cm.resolve_protocol_translate(gw)
        self.cont_enabled, self.cont_max_rounds = _resolve_cont_config(gw)
        lb_cfg = cm.resolve_loop_breaker_config(gw)
        self.loop_warn = lb_cfg["loop_warn"]
        self.loop_block = lb_cfg["loop_block"]
        self.text_loop_block = lb_cfg["text_loop_block"]
        self.default_max_tokens = int((profile or {}).get("default_max_tokens") or 24576)
        self.pruning_cfg = gw.get("pruning") or {}
        self.output_floor_cfg = resolve_output_floor_config(gw)
        self.heartbeat_s = _env_pos_float("STRATA_SSE_HEARTBEAT_S", net.get("sse_heartbeat_s", 5.0))
        self.plugins = PluginHost(node_cfg, base_dir)
        self.key_manager = KeyManager(os.path.join(base_dir, "config", "keys.local.json"))
        self.gpu = GPUTelemetry()
        self.billing = BillingTracker(os.path.join(RUNTIME_DIR, "billing_stats.json"), gw.get("billing"))
        self.channel_billing = ChannelBillingTracker(os.path.join(RUNTIME_DIR, "channel_billing_stats.json"))
        self.channel_limiter = SlidingWindowRateLimiter(window_s=60.0)
        self.speed = SpeedTracker(os.path.join(RUNTIME_DIR, "speed_stats.json"))
        eff_max_slots, eff_max_slots_src = _resolve_max_slots(node_cfg, default=1)
        self.queue = ConcurrencyQueue(
            self.backend_host, self.backend_port,
            max_slots=eff_max_slots,
            max_slots_source=eff_max_slots_src,
            backend_api_key=self.backend_api_key,
            default_model=mdl.get("name") or mdl.get("id") or "local-model",
            default_ctx=mdl.get("max_context", 131072),
            queue_timeout_s=net.get("queue_timeout_s", 300.0),
        )
        self.difficulty = DifficultyEngine(profile, profiles_doc)
        self.ctx_guard = ContextGuard(self.backend_host, self.backend_port, self.backend_api_key, self.pruning_cfg)
        self.prefix_diag = PrefixDiagnostics()
        self.mesh = cm.ClusterMesh(node_cfg, base_dir=base_dir)
        self.switcher = EngineSwitchManager(
            base_dir=base_dir,
            node_cfg=node_cfg,
            backend_host=self.backend_host,
            backend_port=self.backend_port,
            backend_api_key=self.backend_api_key,
            active_profile_id=active_profile_id,
            active_profile_name=active_profile_name,
            queue=self.queue,
            gpu=self.gpu,
            logs_dir=LOGS_DIR,
            runtime_dir=RUNTIME_DIR,
            on_switched=self.apply_switched_model,
        )
        self.boot_id = secrets.token_hex(8)
        listen_port = int(net.get("listen_port", 8081))
        self.updater = GatewayUpdateManager(
            base_dir=base_dir,
            node_role=node_cfg.get("node_role", "follower"),
            listen_port=listen_port,
            boot_id=self.boot_id,
            active_count_fn=lambda: int(self.queue.snapshot().get("active_text") or 0) + int(self.queue.snapshot().get("queue_length") or 0),
            version_state_fn=self.mesh.get_version_state,
        )
        self.runtime_lock = threading.Lock()
        self.runtime_stats = {"guard_triggers": 0, "guard_saved_tokens": 0, "loop_soft": 0, "loop_hard": 0, "cont_rounds": 0}
        self.auto_counts = AutoCountsTracker(os.path.join(RUNTIME_DIR, "auto_counts.json"))
        self.recent = []
        super().__init__(server_address, handler_cls)

    def apply_switched_model(self, eff_cfg, new_profile, profile_id, profile_name):
        """热切换就绪回调：原子更新网关、难度引擎、队列缓存与 Mesh 本地视图。"""
        mdl = eff_cfg.get("model") or {}
        mdl_name = str(mdl.get("name") or mdl.get("local_model_id") or profile_name)
        eff_ctx = int(mdl.get("max_context") or 131072)
        with self.runtime_lock:
            self.node_cfg = copy.deepcopy(eff_cfg)
            self.profile = copy.deepcopy(new_profile or {})
            self.default_max_tokens = int((new_profile or {}).get("default_max_tokens") or 24576)
        with self.difficulty._lock:
            self.difficulty.profile = copy.deepcopy(new_profile or {})
            self.difficulty._conv_effort.clear()
        self.queue.reset_backend_cache(model_name=mdl_name, total_ctx=eff_ctx)
        with self.mesh._lock:
            self.mesh.node_cfg = copy.deepcopy(eff_cfg)

    def local_cluster_status(self, conc=None, sm=None, spd=None):
        st = conc if isinstance(conc, dict) else self.queue.get_dynamic_status(self.pruning_cfg)
        eff_sm = sm if isinstance(sm, dict) else self.queue.get_strata_metrics()
        eff_spd = spd if isinstance(spd, dict) else self.speed.summary(model=st["model_name"])
        _pre_disp, dec_disp = _resolve_display_speed(eff_sm, eff_spd)
        is_sw = self.switcher.is_switching() if hasattr(self, "switcher") else False
        return self.mesh.build_local_status(
            backend_online=(False if is_sw else st["backend_online"]),
            is_idle=(False if is_sw else ((not self.queue.is_busy()) and st["text_active"] == 0)),
            queue_length=st["queue_length"],
            active_holder=st["active_holder"],
            slot_ctx=st["slot_ctx"],
            guard_redline=st["guard_threshold"],
            decode_tps=dec_disp,
            gpu_status=self.gpu.get_status(),
            active_requests=st.get("active_requests"),
            waiting_queue=st.get("waiting_queue"),
        )

    def record_request_speed(self, model="", p_tok=0, cac_tok=0, c_tok=0,
                             ttft_ms=None, dec_wall_s=None, has_img=False,
                             response_timings=None, t_up=0.0,
                             allow_backend_poll=True, usage_has_compl=True, log_ctx=None,
                             native_responses=False):
        """统一采集并按门槛记录 Prefill/Decode 速度，返回用于流水展示的 (ttft_ms, decode_tps)。"""
        eng = _normalize_response_timings(response_timings)
        if (eng is None or eng.get("drafts_offered") is None or eng.get("drafts_accepted") is None) and allow_backend_poll:
            polled = self.queue.fetch_request_timings(
                t_up=t_up, expect_prompt=int(p_tok or 0), expect_output=int(c_tok or 0),
                expect_cached=int(cac_tok or 0), has_images=bool(has_img),
            )
            if polled is None or (polled.get("source") != "metrics" and polled.get("drafts_offered") is None):
                # 后端可能先更新 last_timings 后写入 /metrics.history，短等一次再补采 DFlash 字段
                time.sleep(0.06)
                polled2 = self.queue.fetch_request_timings(
                    t_up=t_up, expect_prompt=int(p_tok or 0), expect_output=int(c_tok or 0),
                    expect_cached=int(cac_tok or 0), has_images=bool(has_img),
                )
                if polled2 is not None and (polled is None or polled2.get("drafts_offered") is not None):
                    polled = polled2
            if eng is None:
                eng = polled
            elif native_responses and isinstance(polled, dict):
                for key in ("prompt_eval_tokens", "prefill_ms", "eval_tokens", "decode_ms", "cached_tokens", "decode_tok_s", "ttft_ms"):
                    if not eng.get(key) and polled.get(key) is not None:
                        eng[key] = polled[key]
                for key in ("drafts_offered", "drafts_accepted"):
                    if polled.get(key) is not None:
                        eng[key] = polled[key]
            elif polled is not None:
                if polled.get("drafts_offered") is not None:
                    eng["drafts_offered"] = polled["drafts_offered"]
                if polled.get("drafts_accepted") is not None:
                    eng["drafts_accepted"] = polled["drafts_accepted"]
        pre_tok = 0
        pre_sec = 0.0
        dec_tok = 0
        dec_sec = 0.0
        eff_ttft_ms = ttft_ms
        if eng is not None:
            pre_tok = int(eng.get("prompt_eval_tokens") or 0)
            pre_sec = float(eng.get("prefill_ms") or 0.0) / 1000.0
            dec_tok = int(eng.get("eval_tokens") or 0)
            dec_sec = float(eng.get("decode_ms") or 0.0) / 1000.0
            if native_responses and dec_tok <= 0 and c_tok > 0:
                dec_tok = int(c_tok)
            if native_responses and dec_sec <= 0.0 and dec_tok > 0:
                try:
                    decode_tok_s = float(eng.get("decode_tok_s") or 0.0)
                except (TypeError, ValueError):
                    decode_tok_s = 0.0
                if decode_tok_s > 0.0:
                    dec_sec = dec_tok / decode_tok_s
                elif dec_wall_s is not None and dec_wall_s > 0.0:
                    wall_s = float(dec_wall_s)
                    if ttft_ms is None and (eng.get("ttft_ms") or eng.get("prefill_ms")):
                        fallback_ttft_ms = eng.get("ttft_ms") or eng.get("prefill_ms")
                        wall_s = max(0.0, wall_s - float(fallback_ttft_ms) / 1000.0)
                    if wall_s > 0.0:
                        dec_sec = wall_s
            if eff_ttft_ms is None and native_responses and eng.get("ttft_ms"):
                eff_ttft_ms = int(round(float(eng["ttft_ms"])))
            if eff_ttft_ms is None and eng.get("prefill_ms"):
                eff_ttft_ms = int(round(float(eng["prefill_ms"])))
        else:
            if p_tok and ttft_ms is not None and ttft_ms > 0:
                pre_tok = max(0, int(p_tok) - max(0, int(cac_tok or 0)))
                pre_sec = float(ttft_ms) / 1000.0
            if usage_has_compl and c_tok and dec_wall_s is not None and dec_wall_s > 0:
                dec_tok = int(c_tok)
                dec_sec = float(dec_wall_s)
        # 图像编码会显著拉长 prompt_ms，避免污染纯文本 Prefill 速度统计
        raw_pre_tok, raw_pre_sec = pre_tok, pre_sec
        if has_img:
            pre_tok = 0
            pre_sec = 0.0
        self.speed.record(
            decode_tok=dec_tok, decode_sec=dec_sec,
            prefill_tok=pre_tok, prefill_sec=pre_sec,
            model=model,
        )
        valid_dec = self.speed._valid_sample("decode", dec_tok, dec_sec)
        disp_tps = valid_dec[2] if valid_dec is not None else 0.0
        if isinstance(log_ctx, dict):
            eff_pt = max(int(p_tok or 0), int(eng.get("prompt_tokens") or 0) if eng else 0)
            eff_cac = int(eng.get("cached_tokens") if (eng and eng.get("cached_tokens") is not None) else (cac_tok or 0))
            pf_tps = (raw_pre_tok / raw_pre_sec) if (raw_pre_tok > 0 and raw_pre_sec > 0) else 0.0
            dec_tps = (dec_tok / dec_sec) if (dec_tok > 0 and dec_sec > 0) else 0.0
            cac_pct = (eff_cac * 100.0 / eff_pt) if eff_pt > 0 else 0.0
            d_off = eng.get("drafts_offered") if eng else None
            d_acc = eng.get("drafts_accepted") if eng else None
            draft_s = (
                f"{int(d_acc)}/{int(d_off)}({int(d_acc) * 100.0 / int(d_off):.1f}%)"
                if (d_off is not None and d_acc is not None and int(d_off) > 0) else "-"
            )
            LOG.write_line(
                "gateway",
                f"[DONE] sid={log_ctx.get('sid', '-')} proto={log_ctx.get('proto', '-')} "
                f"task={log_ctx.get('task', '-')} effort={log_ctx.get('effort') or '-'} "
                f"cached={eff_cac}/{eff_pt}({cac_pct:.1f}%) "
                f"pf={raw_pre_tok}@{pf_tps:.1f}{' (img)' if has_img else ''} "
                f"dec={dec_tok}@{dec_tps:.1f} draft={draft_s} "
                f"ttft={eff_ttft_ms if eff_ttft_ms is not None else '-'}ms "
                f"ms={log_ctx.get('ms', 0)} status={log_ctx.get('status', 'OK')}",
            )
        return eff_ttft_ms, disp_tps

    def record_recent(self, entry):
        task = str(entry.get("task") or "")
        with self.runtime_lock:
            self.recent.append(entry)
            if len(self.recent) > 40:
                self.recent = self.recent[-40:]
        if task.startswith("auto:"):
            self.auto_counts.increment(task[5:])


def _build_stats_auto_spec(profile):
    """透传 auto_spec 并附加 min_p 与思考预算策略字段（不改动原始 profile，兼容旧字段）。"""
    prof = profile if isinstance(profile, dict) else {}
    raw = prof.get("auto_spec") or {}
    if not isinstance(raw, dict):
        return {}
    samp = prof.get("sampling") if isinstance(prof.get("sampling"), dict) else {}
    forced = bool(prof.get("forced_thinking"))
    no_budget = bool(prof.get("disable_thinking_budget") or forced)
    out = {}
    for k, v in raw.items():
        if not isinstance(v, dict):
            continue
        row = dict(v)
        if "min_p" not in row and samp.get("min_p") is not None:
            row["min_p"] = samp["min_p"]
        if no_budget:
            row["disable_thinking_budget"] = True
        if forced:
            row["forced_thinking"] = True
        out[k] = row
    return out


class GatewayHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    def _send_cors(self):
        origin = self.headers.get("Origin") if getattr(self, "headers", None) else None
        self.send_header("Access-Control-Allow-Origin", origin or "*")
        if origin:
            self.send_header("Access-Control-Allow-Credentials", "true")
            self.send_header("Vary", "Origin")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        allow_h = "Content-Type, Authorization, x-api-key, api-key, anthropic-version, x-priority, x-task-type, x-client-channel, x-game-id, x-rental-id, x-strata-rental-biz"
        req_h = self.headers.get("Access-Control-Request-Headers") if getattr(self, "headers", None) else None
        if req_h:
            allow_h = ", ".join(dict.fromkeys([h.strip() for h in (allow_h + "," + req_h).split(",") if h.strip()]))
        self.send_header("Access-Control-Allow-Headers", allow_h)

    def _send_json(self, code, data):
        raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
        try:
            self.send_response(code)
            self._send_cors()
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            pass

    def _send_error_json(self, code, msg):
        self._send_json(code, {"error": {"message": msg, "type": "gateway_error", "code": code}})

    def _send_sse_error(self, msg, code=503, proto="chat", wfile_lock=None):
        if proto == "anthropic":
            frame = f"event: error\ndata: {json.dumps({'type': 'error', 'error': {'type': 'overloaded_error', 'message': msg}}, ensure_ascii=False)}\n\n"
        elif proto == "responses":
            frame = f"event: error\ndata: {json.dumps({'type': 'error', 'code': 'gateway_error', 'message': msg}, ensure_ascii=False)}\n\n"
        else:
            frame = f"data: {json.dumps({'error': {'message': msg, 'type': 'gateway_error', 'code': code}}, ensure_ascii=False)}\n\ndata: [DONE]\n\n"
        raw = frame.encode("utf-8")
        try:
            if wfile_lock:
                with wfile_lock:
                    self.wfile.write(raw)
                    self.wfile.flush()
            else:
                self.wfile.write(raw)
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass

    def _auth_full(self, is_mesh_verified=False):
        srv = self.server
        client_ip = self.client_address[0] if self.client_address else ""
        _, shdr = extract_client_session_id(self.headers)
        ok, kid, base_name = srv.key_manager.authenticate(self.headers, client_ip, session_hdr_name=shdr)
        if not ok:
            self._send_error_json(401, base_name)
            return None
        ident = resolve_client_identity(
            raw_ip=client_ip,
            base_name=base_name,
            origin_ip_hdr=self.headers.get("X-Strata-Origin-IP", ""),
            origin_client_hdr=self.headers.get("X-Strata-Origin-Client", ""),
            local_ip=srv.local_lan_ip,
            local_ip_tag=srv.local_ip_tag,
            is_mesh_verified=is_mesh_verified,
            origin_key_hdr=self.headers.get("X-Strata-Origin-Key", ""),
            origin_node_hdr=self.headers.get("X-Strata-Origin-Node", ""),
            transit_key=kid,
            key_display_name=lambda k: (srv.key_manager.get_entry(k) or {}).get("name"),
        )
        return kid, ident

    def _auth(self):
        res = self._auth_full(is_mesh_verified=False)
        return (res[0], res[1]["client_label"]) if res is not None else None

    def _check_mgmt_access(self, require_confirm=False, confirm_header="X-Strata-Update-Confirm"):
        client_ip = self.client_address[0] if self.client_address else ""
        if not _is_private_or_local_ip(client_ip):
            self._send_error_json(403, "仅允许本机回环或私有局域网访问管理接口")
            return False
        if not require_confirm:
            return True
        if str(self.headers.get(confirm_header) or "").strip() != "1":
            self._send_error_json(403, f"缺少确认请求头 {confirm_header}: 1")
            return False
        sec_site = str(self.headers.get("Sec-Fetch-Site") or "").strip().lower()
        if sec_site and sec_site not in ("same-origin", "none"):
            self._send_error_json(403, "拒绝跨站管理请求")
            return False
        host_hdr = str(self.headers.get("Host") or "").strip()
        origin = self.headers.get("Origin")
        referer = self.headers.get("Referer")
        if origin is not None:
            if not _is_same_origin_url(origin, host_hdr):
                self._send_error_json(403, "拒绝跨源管理请求（Origin 不匹配）")
                return False
        elif referer is not None:
            if not _is_same_origin_url(referer, host_hdr):
                self._send_error_json(403, "拒绝跨源管理请求（Referer 不匹配）")
                return False
        return True

    def _check_update_access(self, require_confirm=False):
        return self._check_mgmt_access(require_confirm=require_confirm, confirm_header="X-Strata-Update-Confirm")

    def do_OPTIONS(self):
        self.send_response(204)
        self._send_cors()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        srv = self.server
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"

        if path in ("/health", "/api/health", "/ping"):
            st = srv.queue.get_dynamic_status(srv.pruning_cfg)
            vs = srv.mesh.get_version_state()
            sw = srv.switcher.summary_payload(backend_online=st["backend_online"])
            self._send_json(200, {
                "status": "ok", "service": "strata-gateway",
                "node_id": srv.node_cfg.get("node_id"), "backend_up": st["backend_online"],
                "engine_state": sw["engine_state"],
                "model": st["model_name"],
                "active_profile_id": sw["active_profile_id"],
                "active_profile_name": sw["active_profile_name"],
                "version": vs["running_version"],
                "disk_version": vs["disk_version"], "core_sha256": vs["running_core_sha256"],
                "disk_core_sha256": vs["disk_core_sha256"], "pending_restart": vs["pending_restart"],
            })
            return

        if path == "/api/cluster/status":
            client_ip = self.client_address[0] if self.client_address else ""
            has_mesh_hdr = any(self.headers.get(h) for h in ("X-Cluster-ID", "X-Cluster-Token", "X-Strata-Hop"))
            if not _is_local_ip(client_ip) or has_mesh_hdr:
                ok_c, code_c, msg_c = srv.mesh.verify_cluster_headers(self.headers)
                if not ok_c:
                    LOG.write_line("gateway", f"[CLUSTER-AUTH] 拒绝 /api/cluster/status from={client_ip} code={code_c}")
                    self._send_json(403, {"error": {"code": code_c, "message": msg_c}})
                    return
            self._send_json(200, srv.local_cluster_status())
            return

        if path == "/api/cluster/mesh":
            client_ip = self.client_address[0] if self.client_address else ""
            if not _is_local_ip(client_ip):
                ok_c, code_c, msg_c = srv.mesh.verify_cluster_headers(self.headers)
                if not ok_c:
                    LOG.write_line("gateway", f"[CLUSTER-AUTH] 拒绝 /api/cluster/mesh from={client_ip} code={code_c}")
                    self._send_json(403, {"error": {"code": code_c, "message": msg_c}})
                    return
            self._send_json(200, srv.mesh.build_mesh_snapshot(srv.local_cluster_status()))
            return

        if path == "/dashboard":
            html_txt = render_dashboard_html(
                node_id=srv.node_cfg.get("node_id", "local-node"),
                node_role=srv.node_cfg.get("node_role", "follower"),
                backend_url=f"http://127.0.0.1:{srv.backend_port}",
            ).encode("utf-8")
            self.send_response(200)
            self._send_cors()
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(html_txt)))
            self.end_headers()
            self.wfile.write(html_txt)
            return

        if path == "/api/update/status":
            if not self._check_update_access(require_confirm=False):
                return
            self._send_json(200, srv.updater.status_payload())
            return

        if path == "/api/models/profiles":
            if not self._check_mgmt_access(require_confirm=False):
                return
            self._send_json(200, srv.switcher.get_status_payload())
            return

        if path == "/api/ports":
            st = srv.queue.get_dynamic_status(srv.pruning_cfg)
            port_l = int((srv.node_cfg.get("network") or {}).get("listen_port", 8081))
            ports = [
                {"port": port_l, "name": "统一网关", "online": True, "role": "三协议入口 / 调度 / 集群 Mesh", "endpoint": f"http://127.0.0.1:{port_l}/v1"},
                {"port": srv.backend_port, "name": "推理引擎", "online": st["backend_online"], "role": f"模型 {st['model_name']}", "endpoint": f"http://127.0.0.1:{srv.backend_port}/v1"},
            ]
            self._send_json(200, {"ports": ports})
            return

        if path in ("/v1/models", "/models"):
            if self._auth() is None:
                return
            st = srv.queue.get_dynamic_status(srv.pruning_cfg)
            mdl = srv.node_cfg.get("model") or {}
            eng_cfg = srv.node_cfg.get("engine") or {}
            vis_en = bool((eng_cfg.get("vision") or {}).get("enabled", False)) or ("--mmproj" in [str(x) for x in (eng_cfg.get("args") or [])])
            payload = srv.mesh.build_models_payload(
                local_model_id=mdl.get("local_model_id") or st["model_name"],
                local_ctx=st["slot_ctx"] or mdl.get("max_context", 131072),
                virtual_profiles=srv.profiles_doc.get("virtual_profiles"),
                vision_enabled=vis_en,
                backend_online=(False if srv.switcher.is_switching() else st["backend_online"]),
                local_family=(srv.node_cfg.get("_meta") or {}).get("model_family", ""),
            )
            self._send_json(200, payload)
            return

        if path == "/api/gate":
            if self._auth() is None:
                return
            self._send_json(200, {"gate": srv.queue.snapshot()})
            return

        if path in ("/api/speed", "/v1/api/speed"):
            if self._auth() is None:
                return
            model_name = srv.queue.get_active_model_name()
            sm = srv.queue.get_strata_metrics()
            spd = srv.speed.summary(model=model_name)
            pre_disp, dec_disp = _resolve_display_speed(sm, spd)
            spd["prefill_display_tps"] = pre_disp
            spd["decode_display_tps"] = dec_disp
            self._send_json(200, {"status": "ok", "speed_today": spd})
            return

        if path in ("/v1/stats", "/stats", "/v1/billing", "/billing"):
            if self._auth() is None:
                return
            today = time.strftime("%Y-%m-%d")
            month = today[:7]
            bill_all = srv.billing.snapshot_all()
            m_sum = srv.billing.summary(start_date=f"{month}-01", end_date=f"{month}-31")
            tier, pmeta = srv.billing.pricing_meta()
            ch_bill = srv.channel_billing.summary(today=today)
            rent_cfg = srv.key_manager.get_rental_config()
            conc = srv.queue.get_dynamic_status(srv.pruning_cfg)
            sm = srv.queue.get_strata_metrics()
            spd = srv.speed.summary(today, model=conc["model_name"])
            pre_disp, dec_disp = _resolve_display_speed(sm, spd)
            spd["prefill_display_tps"] = pre_disp
            spd["decode_display_tps"] = dec_disp
            lstat = srv.local_cluster_status(conc=conc, sm=sm, spd=spd)
            sw_sum = srv.switcher.summary_payload(backend_online=conc["backend_online"])
            ac = srv.auto_counts.snapshot()
            with srv.runtime_lock:
                rt = dict(srv.runtime_stats)
                rec = list(reversed(srv.recent[-25:]))
            self._send_json(200, {
                "status": "ok", "today": today, "month": month,
                "engine_state": sw_sum["engine_state"], "switch": sw_sum,
                "model_family": (srv.node_cfg.get("_meta") or {}).get("model_family"),
                "git_commit": lstat["git_commit"], "git_dirty": lstat["git_dirty"],
                "version": lstat["version"], "disk_version": lstat["disk_version"],
                "core_sha256": lstat["core_sha256"], "disk_core_sha256": lstat["disk_core_sha256"],
                "pending_restart": lstat["pending_restart"],
                "pricing_standard": pmeta["standard"], "active_tier": tier,
                "billing_today": bill_all.get(today, {}), "billing_month": m_sum,
                "billing_all": bill_all, "channel_billing": ch_bill,
                "rental_status": {
                    "enabled": bool(rent_cfg.get("rental_enabled", True)),
                    "allow_raw_chat": bool(rent_cfg.get("allow_raw_chat", False)),
                    "rpm_limit": int(rent_cfg.get("rpm_limit", 20)),
                    "max_tokens_cap": int(rent_cfg.get("max_tokens_cap", 2048)),
                    "paused_message": str(rent_cfg.get("paused_message") or "当前算力未开放出租"),
                },
                "speed_today": spd,
                "gpu": srv.gpu.get_status(), "concurrency": conc,
                "active_requests": conc.get("active_requests") or [],
                "waiting_queue": conc.get("waiting_queue") or [],
                "strata_metrics": sm,
                "runtime": rt, "auto_spec": _build_stats_auto_spec(srv.profile),
                "profile_policy": {
                    "forced_thinking": bool(srv.profile.get("forced_thinking")),
                    "disable_thinking_budget": bool(srv.profile.get("disable_thinking_budget") or srv.profile.get("forced_thinking")),
                    "preserve_thinking": bool(srv.profile.get("preserve_thinking")),
                },
                "auto_counts": ac, "recent_requests": rec,
                "mesh": srv.mesh.build_mesh_snapshot(lstat),
            })
            return

        if path in ("/user/balance", "/v1/user/balance"):
            auth = self._auth()
            if auth is None:
                return
            kid, kname = auth
            tot = srv.billing.summary(key_id=kid)
            q_cny, q_usd = srv.key_manager.get_quota(kid, srv.billing.default_quota_cny, srv.billing.default_quota_usd)
            tier, _ = srv.billing.current_pricing()
            self._send_json(200, {
                "is_available": True,
                "balance_infos": [
                    {"currency": "CNY", "total_balance": f"{max(0.0, q_cny - tot['cost_cny']):.4f}", "granted_balance": f"{q_cny:.4f}", "topped_up_balance": "0.0000"},
                    {"currency": "USD", "total_balance": f"{max(0.0, q_usd - tot['cost_usd']):.4f}", "granted_balance": f"{q_usd:.4f}", "topped_up_balance": "0.0000"},
                ],
                "strata_meta": {"key": kid, "name": kname, "standard": srv.billing.standard, "tier": tier, "used_cny": tot["cost_cny"], "used_usd": tot["cost_usd"]},
            })
            return

        if path in ("/v1/dashboard/billing/subscription", "/dashboard/billing/subscription"):
            auth = self._auth()
            if auth is None:
                return
            _, q_usd = srv.key_manager.get_quota(auth[0], srv.billing.default_quota_cny, srv.billing.default_quota_usd)
            self._send_json(200, {"object": "billing_subscription", "has_payment_method": True, "soft_limit_usd": q_usd, "hard_limit_usd": q_usd, "access_until": 2524608000})
            return

        if path in ("/v1/dashboard/billing/usage", "/dashboard/billing/usage"):
            auth = self._auth()
            if auth is None:
                return
            qs = parse_qs(parsed.query)
            s = srv.billing.summary(key_id=auth[0], start_date=(qs.get("start_date") or [None])[0], end_date=(qs.get("end_date") or [None])[0])
            self._send_json(200, {"object": "list", "daily_costs": [{"timestamp": d["timestamp"], "line_items": d["line_items"]} for d in s["daily_costs"]], "total_usage": round(s["cost_usd"] * 100.0, 4)})
            return

        if path in ("/v1/auth/key", "/auth/key"):
            auth = self._auth()
            if auth is None:
                return
            today = time.strftime("%Y-%m-%d")
            tot = srv.billing.summary(key_id=auth[0])
            day_s = srv.billing.summary(key_id=auth[0], start_date=today, end_date=today)
            _, q_usd = srv.key_manager.get_quota(auth[0], srv.billing.default_quota_cny, srv.billing.default_quota_usd)
            self._send_json(200, {"data": {"label": auth[1], "usage": tot["cost_usd"], "usage_daily": day_s["cost_usd"], "limit": q_usd, "limit_remaining": round(max(0.0, q_usd - tot["cost_usd"]), 6)}})
            return

        if path in ("/v1/credits", "/credits"):
            auth = self._auth()
            if auth is None:
                return
            tot = srv.billing.summary(key_id=auth[0])
            _, q_usd = srv.key_manager.get_quota(auth[0], srv.billing.default_quota_cny, srv.billing.default_quota_usd)
            self._send_json(200, {"data": {"total_credits": q_usd, "total_usage": tot["cost_usd"]}})
            return

        self._send_error_json(404, f"Unknown endpoint: {path}")

    def _read_body(self):
        clen = int(self.headers.get("Content-Length") or "0")
        if clen > 100 * 1024 * 1024:
            raise ValueError("Payload too large (>100MB)")
        return self.rfile.read(clen) if clen > 0 else b""

    def _proxy_to_peer(self, peer, raw_body, key_name, rewrite_model="", mode="explicit",
                       origin_ip="", origin_client="", origin_key=""):
        srv = self.server
        if rewrite_model and raw_body:
            try:
                obj = json.loads(raw_body.decode("utf-8"))
                if isinstance(obj, dict):
                    obj["model"] = rewrite_model
                    raw_body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            except Exception:
                pass
        u = urlparse(peer["url"])
        host, port = u.hostname, u.port or (443 if u.scheme == "https" else 80)
        # 来源头透传真实前端：来源 IP（回环已映射为本机 lan_ip）、规范前端名（不带 IP 前缀）与原始 Key 特征码。
        # 节点间鉴权仍用 peer["api_key"]，对端即使没配这把局部 Key 也不会 401；四个头统一编码才能上路。
        eff_origin_ip = str(origin_ip or srv.local_lan_ip or "127.0.0.1")
        headers = {
            "Content-Type": self.headers.get("Content-Type", "application/json"),
            "Content-Length": str(len(raw_body)),
            "X-Strata-Hop": "1",
            "X-Strata-Origin-Node": _hdr_encode(srv.node_cfg.get("display_name") or srv.node_cfg.get("node_id")),
            "X-Strata-Origin-IP": eff_origin_ip,
            "X-Strata-Origin-Client": _hdr_encode(origin_client or key_name),
            "X-Strata-Origin-Key": _hdr_encode(origin_key),
        }
        headers.update(srv.mesh.build_outbound_headers(peer))
        if peer.get("api_key"):
            headers["Authorization"] = f"Bearer {peer['api_key']}"
        for sh in _PASS_PEER_HEADERS:
            if self.headers.get(sh):
                headers[sh] = self.headers[sh]
        conn = resp = None
        try:
            _assert_latin1_headers(headers)
            srv.mesh.mark_dispatched(peer["node_id"])
            conn = (http.client.HTTPSConnection if u.scheme == "https" else http.client.HTTPConnection)(host, port, timeout=srv.backend_timeout_s)
            conn.request("POST", self.path, body=raw_body, headers=headers)
            resp = conn.getresponse()
            srv.mesh.record_peer_result(peer["node_id"], resp.status < 500)
            LOG.write_line("main", f"[PEER:{mode}] {key_name} -> {peer['node_id']} {self.path} status={resp.status}")
            self.send_response(resp.status)
            self._send_cors()
            self.send_header("Content-Type", resp.getheader("Content-Type") or "application/json; charset=utf-8")
            clen = resp.getheader("Content-Length")
            if clen:
                self.send_header("Content-Length", clen)
            else:
                self.send_header("Connection", "close")
                self.close_connection = True
            self.send_header("X-Strata-Route", f"{mode}:{peer['node_id']}")
            self.end_headers()
            while True:
                chunk = resp.read(4096)
                if not chunk:
                    break
                try:
                    self.wfile.write(chunk)
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, OSError):
                    break
        except Exception as e:
            srv.mesh.record_peer_result(peer["node_id"], False, str(e))
            LOG.write_line("gateway", f"[PEER-FAIL] mode={mode} {key_name} -> {peer['node_id']} {self.path} err={e!r}")
            if not getattr(self.wfile, "closed", False):
                try:
                    self._send_error_json(502, f"Peer {peer['node_id']} ({peer['url']}) 不可达: {e}")
                except Exception:
                    pass
        finally:
            for obj in (resp, conn):
                try:
                    if obj is not None:
                        obj.close()
                except Exception:
                    pass

    def do_POST(self):
        t0 = time.time()
        srv = self.server
        path = urlparse(self.path).path.rstrip("/") or "/"
        if path == "/api/update/start":
            if not self._check_update_access(require_confirm=True):
                return
            try:
                raw_body = self._read_body()
                payload = json.loads(raw_body.decode("utf-8")) if raw_body else {}
            except Exception as e:
                self._send_error_json(400, f"Invalid JSON body: {e}")
                return
            if not isinstance(payload, dict):
                self._send_error_json(400, "Request body must be a JSON object")
                return
            extra_keys = [k for k in payload.keys() if k != "force"]
            if extra_keys:
                self._send_error_json(400, f"不接受额外参数: {', '.join(extra_keys)}")
                return
            force = payload.get("force", False)
            if not isinstance(force, bool):
                self._send_error_json(400, "force 必须为布尔值")
                return
            res = srv.updater.start(force=force)
            self._send_json(200, res)
            return
        if path == "/api/models/switch":
            if not self._check_mgmt_access(require_confirm=True, confirm_header="X-Strata-Switch-Confirm"):
                return
            try:
                raw_body = self._read_body()
                payload = json.loads(raw_body.decode("utf-8")) if raw_body else {}
            except Exception as e:
                self._send_error_json(400, f"Invalid JSON body: {e}")
                return
            if not isinstance(payload, dict):
                self._send_error_json(400, "Request body must be a JSON object")
                return
            extra_keys = [k for k in payload.keys() if k != "profile"]
            if extra_keys:
                self._send_error_json(400, f"不接受额外参数: {', '.join(extra_keys)}")
                return
            profile_sel = payload.get("profile")
            if not isinstance(profile_sel, str) or not profile_sel.strip():
                self._send_error_json(400, "profile 必须为非空字符串")
                return
            res = srv.switcher.start_switch(profile_sel)
            if not res.get("ok"):
                code = int(res.get("code") or 500)
                body_out = {"started": False, "error": {"message": res.get("error") or "切换失败", "type": "gateway_error", "code": code}}
                if res.get("already_switching"):
                    body_out["already_switching"] = True
                if "status" in res:
                    body_out["status"] = res["status"]
                self._send_json(code, body_out)
                return
            self._send_json(200, {
                "started": bool(res.get("started")),
                "already_active": bool(res.get("already_active")),
                "status": res.get("status"),
            })
            return
        # 任何携带跨机标识或跳数头的 POST 请求，必须先通过恒定时间 cluster_id + secret 双向校验
        is_mesh_req = any(self.headers.get(h) for h in ("X-Strata-Hop", "X-Cluster-ID", "X-Cluster-Token", "X-Strata-Origin-Node"))
        if is_mesh_req:
            ok_c, code_c, msg_c = srv.mesh.verify_cluster_headers(self.headers)
            if not ok_c:
                cip = self.client_address[0] if self.client_address else ""
                LOG.write_line("gateway", f"[CLUSTER-AUTH] 拒绝跨机 POST {self.path} from={cip} code={code_c}")
                self._send_json(403, {"error": {"code": code_c, "message": msg_c}})
                return
        auth = self._auth_full(is_mesh_verified=is_mesh_req)
        if auth is None:
            return
        kid, ident = auth
        kname = ident["client_label"]
        origin_ip_tag = ident["origin_ip_tag"]
        via_mesh = ident["via_mesh"]
        # 跨机请求把账本与流水归属到来源前端，不再混进节点传输 Key 的桶
        bill_key = ident.get("bill_key") or kid
        bill_bucket = f"{origin_ip_tag}:{bill_key}"
        client_ip_raw = self.client_address[0] if self.client_address else ""
        key_entry = srv.key_manager.get_entry(kid)
        channel, channel_sub, channel_label = resolve_channel(
            key_id=kid, key_entry=key_entry, headers=self.headers,
            is_mesh_verified=is_mesh_req, client_ip=client_ip_raw,
        )
        # 兼容 /v1/v1/* 错误前缀
        if path.startswith("/v1/v1/"):
            path = path[3:]
        if path not in ("/v1/chat/completions", "/chat/completions", "/v1/messages", "/v1/messages/count_tokens", "/v1/responses", "/responses", "/v1/completions"):
            self._send_error_json(404, f"Unknown POST endpoint: {path}")
            return
        try:
            raw_body = self._read_body()
            body = json.loads(raw_body.decode("utf-8")) if raw_body else {}
        except Exception as e:
            self._send_error_json(400, f"Invalid JSON body: {e}")
            return
        if not isinstance(body, dict):
            self._send_error_json(400, "Request body must be a JSON object")
            return

        # 算力租用与单 Key 护栏（热加载配置，优先于对端转发与本地入队）
        rental_biz = ""
        if channel == "rental":
            rent_cfg = srv.key_manager.get_rental_config()
            if not rent_cfg.get("rental_enabled", True):
                tot_ms = int((time.time() - t0) * 1000)
                srv.channel_billing.record_outcome(channel, channel_sub, status="paused", latency_ms=tot_ms)
                srv.record_recent({"t": time.strftime("%H:%M:%S"), "key": bill_key, "client_name": kname, "channel": channel, "channel_sub": channel_sub, "channel_label": channel_label, "route": "blocked", "task": "-", "prompt_tokens": 0, "completion_tokens": 0, "cached_tokens": 0, "trimmed": False, "ttft": "-", "tps": "-", "ms": tot_ms, "status": "PAUSED(503)"})
                self._send_json(503, {"error": {"code": "rental_disabled", "message": rent_cfg.get("paused_message") or "当前算力未开放出租"}})
                return
            rental_biz = str(self.headers.get("X-Strata-Rental-Biz") or "").strip().lower()
            if not rent_cfg.get("allow_raw_chat", False) and rental_biz not in _ALLOWED_RENTAL_BIZ:
                tot_ms = int((time.time() - t0) * 1000)
                srv.channel_billing.record_outcome(channel, channel_sub, status="paused", latency_ms=tot_ms)
                srv.record_recent({"t": time.strftime("%H:%M:%S"), "key": bill_key, "client_name": kname, "channel": channel, "channel_sub": channel_sub, "channel_label": channel_label, "route": "blocked", "task": "-", "prompt_tokens": 0, "completion_tokens": 0, "cached_tokens": 0, "trimmed": False, "ttft": "-", "tps": "-", "ms": tot_ms, "status": "BLOCK_RAW(403)"})
                self._send_json(403, {"error": {"code": "raw_chat_disabled", "message": "对外租用通道已禁止通用对话接口，请使用专用业务接口 /rent/biz/*"}})
                return
            g_rpm = int(rent_cfg.get("rpm_limit") or 0)
            k_rpm = int((key_entry or {}).get("rpm") or 0)
            eff_rpm = min(g_rpm, k_rpm) if (g_rpm > 0 and k_rpm > 0) else (g_rpm or k_rpm)
            if eff_rpm > 0:
                ok_rl, retry_s = srv.channel_limiter.allow(f"rental:{kid}:{channel_sub}", eff_rpm)
                if not ok_rl:
                    tot_ms = int((time.time() - t0) * 1000)
                    srv.channel_billing.record_outcome(channel, channel_sub, status="rate_limited", latency_ms=tot_ms)
                    srv.record_recent({"t": time.strftime("%H:%M:%S"), "key": bill_key, "client_name": kname, "channel": channel, "channel_sub": channel_sub, "channel_label": channel_label, "route": "blocked", "task": "-", "prompt_tokens": 0, "completion_tokens": 0, "cached_tokens": 0, "trimmed": False, "ttft": "-", "tps": "-", "ms": tot_ms, "status": "RATE_LIMIT(429)"})
                    raw_rl = json.dumps({"error": {"code": "rate_limited", "message": f"算力租用触发限流（{eff_rpm} 次/分钟），请 {retry_s}s 后重试"}}, ensure_ascii=False).encode("utf-8")
                    self.send_response(429)
                    self._send_cors()
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.send_header("Retry-After", str(retry_s))
                    self.send_header("Content-Length", str(len(raw_rl)))
                    self.end_headers()
                    self.wfile.write(raw_rl)
                    return
            if path != "/v1/messages/count_tokens":
                g_cap = int(rent_cfg.get("max_tokens_cap") or 0)
                k_cap = int((key_entry or {}).get("max_tokens_cap") or 0)
                eff_cap = min(g_cap, k_cap) if (g_cap > 0 and k_cap > 0) else (g_cap or k_cap)
                biz_cap = _ALLOWED_RENTAL_BIZ.get(rental_biz, 0)
                if biz_cap > 0:
                    eff_cap = min(eff_cap, biz_cap) if eff_cap > 0 else biz_cap
                if eff_cap > 0:
                    clamped = False
                    for tk in ("max_tokens", "max_completion_tokens", "max_output_tokens"):
                        if tk in body and body[tk] is not None:
                            try:
                                tv = int(body[tk])
                                if tv > eff_cap or tv <= 0:
                                    body[tk] = eff_cap
                                    clamped = True
                            except (TypeError, ValueError):
                                body[tk] = eff_cap
                                clamped = True
                    if not any(tk in body for tk in ("max_tokens", "max_completion_tokens", "max_output_tokens")):
                        body["max_tokens"] = eff_cap
                        clamped = True
                    if clamped:
                        raw_body = json.dumps(body, ensure_ascii=False).encode("utf-8")
        elif (key_entry or {}).get("rpm"):
            k_rpm = int((key_entry or {}).get("rpm") or 0)
            if k_rpm > 0:
                ok_rl, retry_s = srv.channel_limiter.allow(f"key:{kid}", k_rpm)
                if not ok_rl:
                    tot_ms = int((time.time() - t0) * 1000)
                    srv.channel_billing.record_outcome(channel, channel_sub, status="rate_limited", latency_ms=tot_ms)
                    srv.record_recent({"t": time.strftime("%H:%M:%S"), "key": bill_key, "client_name": kname, "channel": channel, "channel_sub": channel_sub, "channel_label": channel_label, "route": "blocked", "task": "-", "prompt_tokens": 0, "completion_tokens": 0, "cached_tokens": 0, "trimmed": False, "ttft": "-", "tps": "-", "ms": tot_ms, "status": "RATE_LIMIT(429)"})
                    self._send_error_json(429, f"触发单 Key 限流（{k_rpm} 次/分钟），请 {retry_s}s 后重试")
                    return

        # count_tokens 直通
        if path == "/v1/messages/count_tokens":
            if srv.switcher.is_switching():
                self._send_error_json(503, "模型热切换中，请稍后重试")
                return
            self._forward_raw_simple(path, raw_body)
            return

        proto = "anthropic" if path == "/v1/messages" else ("responses" if path.endswith("/responses") else "chat")
        req_model = str(body.get("model") or "")
        is_stream = bool(body.get("stream", False))

        # 插件按需处理（缺失静默跳过；原地修改函数返回 bool/统计 dict，不可覆盖 body）
        if proto == "responses":
            hoist_responses_additional_tools(body)
        if proto == "responses" and srv.plugins.zcode_translate_responses:
            try:
                srv.plugins.zcode_translate_responses(body)
            except Exception:
                pass
        elif proto == "chat" and srv.plugins.hermes_is_chat and srv.plugins.hermes_translate_system:
            try:
                if srv.plugins.hermes_is_chat(body):
                    srv.plugins.hermes_translate_system(body)
            except Exception:
                pass
        if srv.plugins.hermes_tools_zh and proto == "chat":
            srv.plugins.apply_hermes_tools(body)
        if srv.plugins.personal_memory and proto == "chat":
            msgs = body.get("messages") or []
            last_u = next((_extract_text(m.get("content")) for m in reversed(msgs) if isinstance(m, dict) and m.get("role") == "user"), "")
            mem = srv.plugins.memory_context(last_u[-2000:])
            if mem:
                sys_m = next((m for m in msgs if isinstance(m, dict) and m.get("role") == "system"), None)
                if sys_m:
                    sys_m["content"] = f"{mem}\n\n{_extract_text(sys_m.get('content'))}"
                else:
                    msgs.insert(0, {"role": "system", "content": mem})

        # 估算与多机路由决策
        est_tok = srv.ctx_guard.estimate(body, is_responses=(proto == "responses"))
        slot_ctx = srv.queue.get_current_slot_ctx()
        local_redline, _ = cm.calc_context_guard_thresholds(slot_ctx, srv.pruning_cfg, is_responses=(proto == "responses"))
        has_img = payload_has_images(body)
        route = srv.mesh.resolve_route(
            requested_model=req_model,
            est_tokens=est_tok,
            has_images=has_img,
            local_busy=srv.queue.is_busy(),
            local_guard_redline=local_redline,
            local_family=(srv.node_cfg.get("_meta") or {}).get("model_family", ""),
            is_hot_session=(est_tok >= srv.mesh.affinity_hot_tokens and len(body.get("messages") or body.get("input") or []) >= 6),
            has_hop_header=bool(self.headers.get("X-Strata-Hop")),
        )
        if route["action"] == "reject_loop":
            self._send_error_json(508, route["reason"])
            return
        if route["action"] == "peer":
            peer = route["peer"]
            if route["mode"] == "explicit" and (not peer["online"] or peer["breaker"]["state"] == "Open"):
                self._send_error_json(503, f"目标节点 {peer['node_id']} 当前离线或熔断打开")
                return
            self._proxy_to_peer(
                peer, raw_body, kname,
                rewrite_model=route.get("rewrite_model", ""), mode=route["mode"],
                origin_ip=ident["origin_ip"], origin_client=ident["base_name"],
                origin_key=kid,
            )
            return

        # 本地请求遇到热切换时在此挂起等待（不阻塞对端转发），就绪后重新读取新模型参数
        if srv.switcher.is_switching():
            sw_res = srv.switcher.wait_if_switching(
                timeout_s=min(60.0, srv.queue.queue_timeout_s),
                client_sock=getattr(self, "connection", None),
            )
            if sw_res == "disconnected":
                return
            if sw_res == "error":
                self._send_error_json(503, f"模型热切换失败: {srv.switcher.error_message()}")
                return
            if sw_res == "timeout":
                sw_snap = srv.switcher.snapshot()
                raw_503 = json.dumps({
                    "error": {
                        "message": f"模型热切换中（{sw_snap.get('target_profile_name') or ''}），等待就绪超时，请稍后重试",
                        "type": "gateway_error",
                        "code": 503,
                    }
                }, ensure_ascii=False).encode("utf-8")
                self.send_response(503)
                self._send_cors()
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Retry-After", "10")
                self.send_header("Content-Length", str(len(raw_503)))
                self.end_headers()
                self.wfile.write(raw_503)
                return
            slot_ctx = srv.queue.get_current_slot_ctx(force=True)
            local_redline, _ = cm.calc_context_guard_thresholds(slot_ctx, srv.pruning_cfg, is_responses=(proto == "responses"))

        # 协议翻译开关（默认 0.1.94 原生三协议直通）
        translated_from = None
        target_path = path
        active_model = srv.queue.get_active_model_name()
        if proto == "anthropic" and srv.proto_translate.get("anthropic"):
            body = translate_anthropic_to_openai(body, active_model)
            target_path = "/v1/chat/completions"
            translated_from = "anthropic"
        elif proto == "responses" and srv.proto_translate.get("responses"):
            body = translate_responses_to_openai(body, active_model)
            target_path = "/v1/chat/completions"
            translated_from = "responses"
        else:
            body["model"] = active_model

        # 工具清洗
        sanitized_n = 0
        if body.get("tools"):
            body["tools"], sanitized_n = sanitize_tools(body["tools"])

        # 会话停放 ID 与前缀指纹
        client_sid, _ = extract_client_session_id(self.headers)
        conv_sid = compute_conv_id(body.get("messages"), body.get("input"), body.get("instructions"), key_name=kname)
        upstream_sid = client_sid or f"gw-{conv_sid}"

        # 死循环断路器（合体：四路 + 软折叠/写盘 shell 豁免）
        if target_path in ("/v1/chat/completions", "/chat/completions", "/v1/messages"):
            loop_warn = srv.loop_warn
            loop_block = srv.loop_block
            text_loop_block = srv.text_loop_block
            msgs = body.get("messages") or []
            msgs, _sq, soft_hit, swhy, hard_hit, hwhy = preprocess_agent_loop_breaker(msgs, loop_block=loop_block)
            body["messages"] = msgs
            if soft_hit:
                with srv.runtime_lock:
                    srv.runtime_stats["loop_soft"] += 1
                LOG.write_line("gateway", f"[LOOP][WARNING] sid={upstream_sid} {swhy}")
            if loop_block > 0 and hard_hit:
                with srv.runtime_lock:
                    srv.runtime_stats["loop_hard"] += 1
                self._send_error_json(409, f"死循环断路器硬熔断: {hwhy}")
                return
            _sig, exact_n = detect_tool_loop(msgs)
            _nm, name_n = detect_tool_name_loop(msgs)
            txt_n, _snip, _var = detect_assistant_text_loop(msgs)
            if (loop_warn > 0 and (exact_n >= loop_warn or txt_n >= loop_warn)) or name_n >= 8:
                with srv.runtime_lock:
                    srv.runtime_stats["loop_soft"] += 1
                LOG.write_line("gateway", f"[LOOP] sid={upstream_sid} exact={exact_n} name={name_n} text_rep={txt_n}")
                hit_exact = loop_block > 0 and exact_n >= loop_block
                hit_text = text_loop_block > 0 and txt_n >= text_loop_block
                if hit_exact or hit_text:
                    with srv.runtime_lock:
                        srv.runtime_stats["loop_hard"] += 1
                    self._send_error_json(409, f"检测到重复循环 (exact={exact_n}, text_rep={txt_n})")
                    return
        elif proto == "responses":
            apply_responses_custom_exec_hint(body)
            apply_responses_sampling(body, profile=srv.profile)
            rg = detect_responses_loop_guards(body.get("input"))
            warn_hit, hard_hit, hard_reason = check_responses_loop_block(
                rg, srv.loop_warn, srv.loop_block, srv.text_loop_block,
            )
            if warn_hit:
                with srv.runtime_lock:
                    srv.runtime_stats["loop_soft"] += 1
                LOG.write_line("gateway", f"[LOOP-RESP] sid={upstream_sid} {rg}")
            if hard_hit:
                with srv.runtime_lock:
                    srv.runtime_stats["loop_hard"] += 1
                self._send_error_json(409, f"检测到 Responses 重复循环 ({hard_reason})")
                return

        # 自适应难度分级 + 思考/输出解耦
        native_responses = bool(
            proto == "responses" and translated_from is None and channel not in ("rental", "local-game")
        )
        eff_proto = "chat" if translated_from else proto
        in_oc_ef = (body.get("output_config") or {}).get("effort") if isinstance(body.get("output_config"), dict) else None
        in_r_ef = (body.get("reasoning") or {}).get("effort") if isinstance(body.get("reasoning"), dict) else None
        in_re_ef = body.get("reasoning_effort")
        in_bg = (body.get("thinking") or {}).get("budget_tokens") if isinstance(body.get("thinking"), dict) else body.get("reasoning_budget_tokens")
        in_samp = (body.get("temperature"), body.get("top_p"), body.get("top_k"), in_oc_ef or in_r_ef or in_re_ef, in_bg)
        force_effort, force_effort_hdr = extract_force_effort(self.headers)
        task_label, adapt_meta = srv.difficulty.apply(
            body, task_header=self.headers.get("X-Task-Type", ""),
            requested_model=req_model, key_name=kname, sid=upstream_sid, proto=eff_proto,
            force_effort=force_effort, est_tokens=est_tok,
        )
        # 本地游戏 / 外部租用通道默认强制低思考快速档（租用不可通过头信息提权思考开销）
        if channel == "rental" or (channel == "local-game" and not self.headers.get("X-Task-Type")):
            has_explicit_think = False if channel == "rental" else any(x is not None for x in (in_oc_ef, in_r_ef, in_re_ef, in_bg))
            if not has_explicit_think:
                if channel == "rental":
                    task_label = f"rental:{rental_biz or 'raw'}"
                else:
                    gid_tag = channel_sub.split(":", 1)[1] if ":" in channel_sub else "fast"
                    task_label = f"game:{gid_tag}"
                ef_field = str(adapt_meta.get("effort_field") or "reasoning_effort")
                prof_levels = [str(lv).lower() for lv in ((srv.profile or {}).get("effort_levels") or [])]
                fast_ef = "low" if (not prof_levels or "low" in prof_levels) else prof_levels[0]
                if ef_field == "output_config":
                    oc = body.get("output_config") if isinstance(body.get("output_config"), dict) else {}
                    oc["effort"] = fast_ef
                    body["output_config"] = oc
                elif ef_field == "reasoning":
                    rc = body.get("reasoning") if isinstance(body.get("reasoning"), dict) else {}
                    rc["effort"] = fast_ef
                    body["reasoning"] = rc
                else:
                    body["reasoning_effort"] = fast_ef
                    ef_field = "reasoning_effort"
                adapt_meta["effort"] = fast_ef
                adapt_meta["effort_field"] = ef_field
                adapt_meta["sticky"] = False
                if isinstance(body.get("thinking"), dict) and body["thinking"].get("budget_tokens"):
                    body["thinking"].pop("budget_tokens", None)
                    adapt_meta["budget_stripped"] = True
                if body.get("reasoning_budget_tokens"):
                    body.pop("reasoning_budget_tokens", None)
                    adapt_meta["budget_stripped"] = True
        prio = resolve_priority(kid, self.headers, req_model, srv.key_manager, srv.profiles_doc.get("virtual_profiles"), channel=channel)

        # 异构上下文自适应防爆修剪
        guard_triggered, guard_saved = False, 0
        if "messages" in body:
            body, guard_triggered, guard_saved = srv.ctx_guard.enforce(body, slot_ctx, is_responses=(proto == "responses"))
            if guard_triggered:
                with srv.runtime_lock:
                    srv.runtime_stats["guard_triggers"] += 1
                    srv.runtime_stats["guard_saved_tokens"] += guard_saved
            decouple_thinking_output(
                body, slot_ctx, est_tok, adapt_meta, srv.pruning_cfg,
                prio=prio, output_floor_cfg=srv.output_floor_cfg,
                channel=channel, task_label=task_label,
            )

        sys_inj_tag = apply_static_system_inject(
            body,
            profile=srv.profile,
            profiles_doc=srv.profiles_doc,
            proto=eff_proto,
            channel=channel,
            client_tiny_cap=bool(adapt_meta.get("client_tiny_cap")),
            output_budget=adapt_meta.get("output_budget"),
        )

        guard_tag = ""
        if adapt_meta.get("effort_blocked"):
            guard_tag += f" blocked={adapt_meta.get('effort_blocked_from')}->{adapt_meta.get('effort_blocked_to')}"
        if adapt_meta.get("effort_forced"):
            guard_tag += f" forced={force_effort_hdr or '1'}"
        if adapt_meta.get("mt_floor_to"):
            guard_tag += f" mt_up={adapt_meta.get('mt_floor_from')}->{adapt_meta.get('mt_floor_to')}"
        if sys_inj_tag and sys_inj_tag != "off":
            guard_tag += f" sys_inj={sys_inj_tag}"
        short_sid = upstream_sid[:12] if upstream_sid else "-"
        LOG.write_line(
            "gateway",
            f"[REQ] sid={short_sid} proto={eff_proto} task={task_label} "
            f"effort={adapt_meta.get('effort')}({adapt_meta.get('effort_field') or '-'}) "
            f"sticky={bool(adapt_meta.get('sticky'))}{guard_tag} "
            f"in=({in_samp[0]},{in_samp[1]},{in_samp[2]},ef={in_samp[3]},bg={in_samp[4]}) "
            f"out=({body.get('temperature')},{body.get('top_p')},{body.get('top_k')},{body.get('min_p')},mt={body.get('max_tokens')}) "
            f"strip_bg={bool(adapt_meta.get('budget_stripped'))}",
        )

        fp_info, _div = srv.prefix_diag.fingerprint(body, upstream_sid, target_path, effort=str(adapt_meta.get("effort") or ""))
        has_tools = bool(body.get("tools"))
        mistral_tool_names = (
            _extract_allowed_tool_names(body.get("tools"))
            if (has_tools and proto in ("anthropic", "chat") and _is_mistral5_family(srv.node_cfg, srv.profile))
            else frozenset()
        )
        wire_proto = "chat" if translated_from else proto
        send_bytes = json.dumps(body, ensure_ascii=False).encode("utf-8")

        # 单槽排队 + 全阶段保活 + 断连秒摘除
        wfile_lock = threading.Lock()
        cancel_ev = threading.Event()
        hb_stop = threading.Event()
        last_write = [time.monotonic()]
        sse_sent = False
        anth_started = [False]
        client_gone = [False]
        upstream_ref = {"conn": None, "resp": None}
        up_lock = threading.Lock()
        hb_thread = None
        acquired = False

        def _abort_upstream():
            with up_lock:
                r_o, c_o = upstream_ref["resp"], upstream_ref["conn"]
                sock = getattr(c_o, "sock", None) if c_o else None
            if sock:
                for fn in (lambda: sock.shutdown(socket.SHUT_RDWR), sock.close):
                    try:
                        fn()
                    except Exception:
                        pass
            for o in (r_o, c_o):
                try:
                    if o:
                        o.close()
                except Exception:
                    pass

        def _hb_loop():
            poll_s = min(0.25, max(0.05, srv.heartbeat_s / 10.0))
            while not hb_stop.is_set() and not cancel_ev.is_set():
                hb_stop.wait(poll_s)
                if hb_stop.is_set() or cancel_ev.is_set():
                    break
                if (time.monotonic() - last_write[0]) < srv.heartbeat_s:
                    continue
                with wfile_lock:
                    if hb_stop.is_set() or cancel_ev.is_set() or client_gone[0]:
                        break
                    if (time.monotonic() - last_write[0]) < srv.heartbeat_s:
                        continue
                    ping = (b'event: ping\ndata: {"type":"ping"}\n\n' if (proto == "anthropic" and anth_started[0]) else b": strata-keepalive\n\n")
                    try:
                        self.wfile.write(ping)
                        self.wfile.flush()
                        last_write[0] = time.monotonic()
                    except (BrokenPipeError, ConnectionResetError, OSError):
                        client_gone[0] = True
                        cancel_ev.set()
                        break
            if cancel_ev.is_set():
                _abort_upstream()

        try:
            if is_stream:
                try:
                    self.send_response(200)
                    self._send_cors()
                    self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                    self.send_header("Cache-Control", "no-cache")
                    self.send_header("X-Accel-Buffering", "no")
                    self.send_header("Connection", "close")
                    self.close_connection = True
                    self.end_headers()
                    sse_sent = True
                    with wfile_lock:
                        self.wfile.write(b": strata-gateway queued\n\n")
                        self.wfile.flush()
                        last_write[0] = time.monotonic()
                except (BrokenPipeError, ConnectionResetError, OSError):
                    return
                hb_thread = threading.Thread(target=_hb_loop, daemon=True)
                hb_thread.start()

            q_meta = {
                "client": kname,
                "origin_ip_tag": origin_ip_tag,
                "channel": channel,
                "channel_sub": channel_sub,
                "channel_label": channel_label,
                "tier": task_label,
                "model": body.get("model") or active_model,
                "prompt_tokens": int(est_tok or 0),
                "via_mesh": via_mesh,
                "no_aging": (channel == "rental"),
            }
            if not srv.queue.acquire(
                priority=prio, label=kname, key_id=bill_bucket,
                cancel_event=cancel_ev,
                client_sock=None if is_stream else getattr(self, "connection", None),
                meta=q_meta,
            ):
                if cancel_ev.is_set() or client_gone[0]:
                    return
                hb_stop.set()
                if hb_thread:
                    hb_thread.join(timeout=1.0)
                    hb_thread = None
                msg = f"排队超时 ({srv.queue.queue_timeout_s:.0f}s)"
                srv.channel_billing.record_outcome(channel, channel_sub, status="failed", latency_ms=int((time.time() - t0) * 1000))
                srv.record_recent({"t": time.strftime("%H:%M:%S"), "key": bill_key, "client_name": kname, "channel": channel, "channel_sub": channel_sub, "channel_label": channel_label, "route": "local", "task": task_label, "prompt_tokens": 0, "completion_tokens": 0, "cached_tokens": 0, "trimmed": guard_triggered, "ttft": "-", "tps": "-", "ms": int((time.time() - t0) * 1000), "status": "QUEUE_TIMEOUT(503)"})
                if sse_sent:
                    self._send_sse_error(msg, 503, proto=proto, wfile_lock=wfile_lock)
                else:
                    self._send_error_json(503, msg)
                return
            acquired = True
            if cancel_ev.is_set() or client_gone[0]:
                return

            up_hdrs = {
                "Content-Type": "application/json",
                "Content-Length": str(len(send_bytes)),
                "x-session-id": upstream_sid,
            }
            if srv.backend_api_key:
                up_hdrs["Authorization"] = f"Bearer {srv.backend_api_key}"
            if self.headers.get("anthropic-version"):
                up_hdrs["anthropic-version"] = self.headers["anthropic-version"]

            t_up = time.time()
            conn = http.client.HTTPConnection(srv.backend_host, srv.backend_port, timeout=srv.backend_timeout_s)
            conn.connect()
            with up_lock:
                upstream_ref["conn"] = conn
            conn.request("POST", target_path, body=send_bytes, headers=up_hdrs)
            resp = conn.getresponse()
            with up_lock:
                upstream_ref["resp"] = resp

            if resp.status != 200:
                err_raw = resp.read().decode("utf-8", errors="replace")[:1000]
                hb_stop.set()
                if hb_thread:
                    hb_thread.join(timeout=1.0)
                    hb_thread = None
                if sse_sent:
                    self._send_sse_error(f"上游 {resp.status}: {err_raw}", resp.status, proto=proto, wfile_lock=wfile_lock)
                else:
                    self._send_error_json(resp.status, err_raw)
                srv.channel_billing.record_outcome(channel, channel_sub, status="failed", latency_ms=int((time.time() - t0) * 1000))
                srv.record_recent({"t": time.strftime("%H:%M:%S"), "key": bill_key, "client_name": kname, "channel": channel, "channel_sub": channel_sub, "channel_label": channel_label, "route": "local", "task": task_label, "prompt_tokens": 0, "completion_tokens": 0, "cached_tokens": 0, "trimmed": guard_triggered, "ttft": "-", "tps": "-", "ms": int((time.time() - t0) * 1000), "status": f"ERR({resp.status})"})
                return

            if is_stream:
                # 仅对 OpenAI Chat Completions 原生流式且无 tools 声明启用尾部暂扣与自动补刀
                use_stream_cont = (proto == "chat" and translated_from is None and not has_tools)
                if use_stream_cont:
                    st_res = self._stream_chat_with_continuation(
                        resp=resp, body=body, upstream_sid=upstream_sid,
                        t_up=t_up, est_tok=est_tok,
                        guard_triggered=guard_triggered, guard_saved=guard_saved,
                        has_tools=has_tools, wfile_lock=wfile_lock,
                        last_write=last_write, cancel_ev=cancel_ev,
                        client_gone=client_gone, abort_upstream=_abort_upstream,
                        cont_enabled=srv.cont_enabled, cont_max_rounds=srv.cont_max_rounds,
                        max_tokens_cap=srv.default_max_tokens,
                    )
                    acquired = st_res["acquired"]
                    p_tok, c_tok, cac_tok = st_res["p_tok"], st_res["c_tok"], st_res["cac_tok"]
                    cont_prompt, cont_rounds = st_res["cont_prompt"], st_res["cont_rounds"]
                    ttft_ms = st_res["ttft_ms"]
                    main_compl_t, t_stream_end = st_res["main_compl_t"], st_res["t_stream_end"]
                    tot_ms = int((time.time() - t0) * 1000)
                    srv.ctx_guard.calibrate(est_tok, p_tok)
                    srv.prefix_diag.check_cache_cliff(upstream_sid, p_tok, cac_tok, fp_info)
                    bill_p = p_tok + cont_prompt
                    bill_c = min(bill_p, cac_tok + cont_prompt)
                    bill_info = srv.billing.record(bill_key, kname, bill_p, c_tok, cached_tok=bill_c, images=1 if has_img else 0, bucket_key=bill_bucket, origin_ip_tag=origin_ip_tag)
                    srv.channel_billing.record_outcome(channel, channel_sub, status="ok", prompt_tok=bill_p, completion_tok=c_tok, cached_tok=bill_c, latency_ms=tot_ms, cost_cny=bill_info["cost_cny"], cost_usd=bill_info["cost_usd"])
                    # Decode 速度只统计纯净主流式阶段，绝不被补刀耗时污染；不硬钳 0.05s 避免制造假峰值
                    dec_wall_s = (t_stream_end - (t_up + ((ttft_ms or 0) / 1000.0))) if ttft_ms is not None else None
                    status_str = f"OK(cont={cont_rounds})" if cont_rounds else ("ABORT" if st_res["aborted"] else "OK")
                    eff_ttft_ms, tps = srv.record_request_speed(
                        model=active_model,
                        p_tok=p_tok, cac_tok=cac_tok, c_tok=main_compl_t,
                        ttft_ms=ttft_ms, dec_wall_s=dec_wall_s, has_img=has_img,
                        response_timings=st_res.get("timings"), t_up=t_up,
                        allow_backend_poll=(cont_rounds == 0 and not st_res["aborted"]),
                        usage_has_compl=bool(st_res.get("usage_has_compl", False)),
                        log_ctx={"sid": upstream_sid, "proto": eff_proto, "task": task_label, "effort": adapt_meta.get("effort"), "ms": tot_ms, "status": status_str},
                    )
                    srv.record_recent({"t": time.strftime("%H:%M:%S"), "key": bill_key, "client_name": kname, "channel": channel, "channel_sub": channel_sub, "channel_label": channel_label, "route": "local", "task": task_label, "prompt_tokens": p_tok, "completion_tokens": c_tok, "cached_tokens": cac_tok, "trimmed": guard_triggered, "ttft": f"{eff_ttft_ms}ms" if eff_ttft_ms is not None else "-", "tps": f"{tps:.1f}" if tps else "-", "ms": tot_ms, "status": status_str})
                else:
                    ttft_ms = None
                    p_tok = c_tok = cac_tok = reas_tok = 0
                    stream_timings = None
                    buf = b""
                    m5_recoverer = _MistralToolStreamRecoverer(mistral_tool_names, wire_proto=wire_proto) if mistral_tool_names else None
                    while not cancel_ev.is_set():
                        chunk = resp.read(4096)
                        if not chunk:
                            break
                        if ttft_ms is None and not native_responses:
                            ttft_ms = int((time.time() - t_up) * 1000)
                        if buf.endswith(b"\r") and chunk.startswith(b"\n"):
                            buf = buf[:-1] + chunk.replace(b"\r\n", b"\n")
                        else:
                            buf += chunk.replace(b"\r\n", b"\n")
                        if proto == "anthropic" and b"message_start" in buf:
                            anth_started[0] = True
                        while b"\n\n" in buf:
                            evt, buf = buf.split(b"\n\n", 1)
                            if native_responses and ttft_ms is None and _responses_event_has_output(evt):
                                ttft_ms = int((time.time() - t_up) * 1000)
                            out_evt = self._process_sse_event(evt, guard_triggered, guard_saved, has_tools, translated_from)
                            out_evts = m5_recoverer.process_event(out_evt) if m5_recoverer is not None else [out_evt]
                            if out_evts:
                                payload_bytes = b"".join(item + b"\n\n" for item in out_evts)
                                with wfile_lock:
                                    try:
                                        self.wfile.write(payload_bytes)
                                        self.wfile.flush()
                                        last_write[0] = time.monotonic()
                                    except (BrokenPipeError, ConnectionResetError, OSError):
                                        client_gone[0] = True
                                        cancel_ev.set()
                                        break
                            p_tok, c_tok, cac_tok, reas_tok = _update_usage_from_sse_event(evt, p_tok, c_tok, cac_tok, reas_tok)
                            et = _extract_responses_timings_from_sse_event(evt) if native_responses else _extract_timings_from_sse_event(evt)
                            if et is not None:
                                stream_timings = et
                        if client_gone[0]:
                            break
                    if buf and not client_gone[0]:
                        if buf.strip():
                            if native_responses and ttft_ms is None and _responses_event_has_output(buf):
                                ttft_ms = int((time.time() - t_up) * 1000)
                            out_buf = self._process_sse_event(buf, guard_triggered, guard_saved, has_tools, translated_from)
                            out_evts = m5_recoverer.process_event(out_buf) if m5_recoverer is not None else [out_buf]
                            p_tok, c_tok, cac_tok, reas_tok = _update_usage_from_sse_event(buf, p_tok, c_tok, cac_tok, reas_tok)
                            et = _extract_responses_timings_from_sse_event(buf) if native_responses else _extract_timings_from_sse_event(buf)
                            if et is not None:
                                stream_timings = et
                        else:
                            out_evts = [] if m5_recoverer is not None else [buf]
                        if m5_recoverer is not None:
                            out_evts.extend(m5_recoverer.flush())
                        if out_evts:
                            payload_bytes = b"".join((item + b"\n\n") if m5_recoverer is not None else item for item in out_evts)
                            with wfile_lock:
                                try:
                                    self.wfile.write(payload_bytes)
                                    self.wfile.flush()
                                except Exception:
                                    pass
                    elif m5_recoverer is not None and not client_gone[0]:
                        flushed = m5_recoverer.flush()
                        if flushed:
                            payload_bytes = b"".join(item + b"\n\n" for item in flushed)
                            with wfile_lock:
                                try:
                                    self.wfile.write(payload_bytes)
                                    self.wfile.flush()
                                except Exception:
                                    pass
                    if m5_recoverer is not None and m5_recoverer.recovered_names:
                        LOG.write_line("gateway", f"[MISTRAL-TOOL-RECOVER] count={len(m5_recoverer.recovered_names)} tools={','.join(m5_recoverer.recovered_names)}")
                    t_stream_end = time.time()
                    tot_ms = int((t_stream_end - t0) * 1000)
                    srv.ctx_guard.calibrate(est_tok, p_tok)
                    srv.prefix_diag.check_cache_cliff(upstream_sid, p_tok, cac_tok, fp_info)
                    bill_info = srv.billing.record(bill_key, kname, p_tok, c_tok, cached_tok=cac_tok, images=1 if has_img else 0, bucket_key=bill_bucket, origin_ip_tag=origin_ip_tag)
                    srv.channel_billing.record_outcome(channel, channel_sub, status="ok", prompt_tok=p_tok, completion_tok=c_tok, cached_tok=cac_tok, latency_ms=tot_ms, cost_cny=bill_info["cost_cny"], cost_usd=bill_info["cost_usd"])
                    if native_responses:
                        dec_wall_s = max(0.0, t_stream_end - t_up - ((ttft_ms or 0) / 1000.0))
                    else:
                        dec_wall_s = (t_stream_end - (t_up + ((ttft_ms or 0) / 1000.0))) if ttft_ms is not None else None
                    eff_ttft_ms, tps = srv.record_request_speed(
                        model=active_model,
                        p_tok=p_tok, cac_tok=cac_tok, c_tok=c_tok,
                        ttft_ms=ttft_ms, dec_wall_s=dec_wall_s, has_img=has_img,
                        response_timings=stream_timings, t_up=t_up,
                        allow_backend_poll=(not client_gone[0]),
                        usage_has_compl=(c_tok > 0),
                        log_ctx={"sid": upstream_sid, "proto": eff_proto, "task": task_label, "effort": adapt_meta.get("effort"), "ms": tot_ms, "status": "OK"},
                        native_responses=native_responses,
                    )
                    srv.record_recent({"t": time.strftime("%H:%M:%S"), "key": bill_key, "client_name": kname, "channel": channel, "channel_sub": channel_sub, "channel_label": channel_label, "route": "local", "task": task_label, "prompt_tokens": p_tok, "completion_tokens": c_tok, "cached_tokens": cac_tok, "trimmed": guard_triggered, "ttft": f"{eff_ttft_ms}ms" if eff_ttft_ms is not None else "-", "tps": f"{tps:.1f}" if tps else "-", "ms": tot_ms, "status": "OK"})
            else:
                raw_resp = resp.read()
                t_resp_end = time.time()
                data = json.loads(raw_resp.decode("utf-8", errors="replace"))
                if native_responses:
                    main_resp_timings = _extract_responses_timings(data)
                else:
                    main_resp_timings = data.get("timings") if isinstance(data, dict) and isinstance(data.get("timings"), dict) else None
                native_ttft_ms = _response_ttft_ms(main_resp_timings) if native_responses else None
                _, main_u0 = _extract_usage_owner(data)
                main_p0, main_c0, main_cac0, _ = _parse_usage_tokens(main_u0) if isinstance(main_u0, dict) else (0, 0, 0, 0)
                # 非流式补刀（与流式补刀共用判定、拼接与让路保序逻辑）
                cont_rounds = 0
                cont_prompt = 0
                if target_path.endswith("/chat/completions") and isinstance(data, dict) and not has_tools:
                    mt = int(body.get("max_tokens") or 0)
                    while cont_rounds < srv.cont_max_rounds:
                        ch0 = (data.get("choices") or [{}])[0]
                        msg0 = ch0.get("message") or {}
                        fin0 = ch0.get("finish_reason")
                        content0 = msg0.get("content") or ""
                        tcs0 = msg0.get("tool_calls") or []
                        u0 = data.get("usage") if isinstance(data.get("usage"), dict) else {}
                        mode = _needs_cont(fin0, content0, bool(tcs0), int(u0.get("completion_tokens") or 0), mt, enabled=srv.cont_enabled)
                        if not mode:
                            break
                        _abort_upstream()
                        if not srv.queue.yield_slot(cancel_event=cancel_ev, client_sock=getattr(self, "connection", None)):
                            acquired = False
                            break
                        cont_rounds += 1
                        with srv.runtime_lock:
                            srv.runtime_stats["cont_rounds"] += 1
                        cb = _build_cont_body(body, content0, mode, max_tokens_cap=srv.default_max_tokens, profile=srv.profile)
                        c_data = self._call_backend_sync("/v1/chat/completions", cb, upstream_sid)
                        if not c_data:
                            break
                        c_ch = (c_data.get("choices") or [{}])[0]
                        c_msg = c_ch.get("message") or {}
                        c_text = c_msg.get("content") or ""
                        c_tools = c_msg.get("tool_calls") or []
                        c_u = c_data.get("usage") if isinstance(c_data.get("usage"), dict) else {}
                        msg0["content"] = _stitch(content0, c_text)
                        if c_tools:
                            msg0["tool_calls"] = c_tools
                            ch0["finish_reason"] = "tool_calls"
                        else:
                            c_compl = int(c_u.get("completion_tokens") or 0)
                            ch0["finish_reason"] = "length" if (mt and c_compl >= mt - 2) else "stop"
                        if isinstance(data.get("usage"), dict):
                            data["usage"]["completion_tokens"] = int(data["usage"].get("completion_tokens") or 0) + int(c_u.get("completion_tokens") or 0)
                            data["usage"]["total_tokens"] = int(data["usage"].get("prompt_tokens") or 0) + int(data["usage"]["completion_tokens"])
                        cont_prompt += int(c_u.get("prompt_tokens") or 0)
                        if c_tools or not c_text or _looks_done(msg0["content"]):
                            break
                # Mistral5 裸奔 ToolName[ARGS]{...} 兜底恢复（仅限携带 tools 且命中 mistral5 家族）
                if mistral_tool_names:
                    m5_names = _recover_nonstream_mistral_tool_calls(data, mistral_tool_names, wire_proto=wire_proto)
                    if m5_names:
                        LOG.write_line("gateway", f"[MISTRAL-TOOL-RECOVER] count={len(m5_names)} tools={','.join(m5_names)}")
                # 假 <tool_call> 消毒（无 tools 时）
                if not has_tools and isinstance(data, dict) and data.get("choices"):
                    m0 = data["choices"][0].get("message") or {}
                    if isinstance(m0.get("content"), str):
                        cleaned, changed = strip_fake_tool_xml(m0["content"])
                        if changed:
                            m0["content"] = cleaned
                usage_owner, u = _extract_usage_owner(data)
                if isinstance(u, dict):
                    p_tok, c_tok, cac_tok, _reas_tok = _parse_usage_tokens(u)
                    srv.ctx_guard.calibrate(est_tok, p_tok)
                    srv.prefix_diag.check_cache_cliff(upstream_sid, p_tok, cac_tok, fp_info)
                    bill_p = p_tok + cont_prompt
                    bill_c = min(bill_p, cac_tok + cont_prompt)
                    bill_info = srv.billing.record(bill_key, kname, bill_p, c_tok, cached_tok=bill_c, images=1 if has_img else 0, bucket_key=bill_bucket, origin_ip_tag=origin_ip_tag)
                    _inject_usage_cost(u, bill_info)
                    usage_owner["usage"] = adjust_usage_for_client(u, guard_triggered, guard_saved)
                    tot_ms = int((time.time() - t0) * 1000)
                    srv.channel_billing.record_outcome(channel, channel_sub, status="ok", prompt_tok=bill_p, completion_tok=c_tok, cached_tok=bill_c, latency_ms=tot_ms, cost_cny=bill_info["cost_cny"], cost_usd=bill_info["cost_usd"])
                    eff_ttft_ms, tps = srv.record_request_speed(
                        model=active_model,
                        p_tok=main_p0 or p_tok, cac_tok=main_cac0 or cac_tok, c_tok=main_c0 or c_tok,
                        ttft_ms=native_ttft_ms,
                        dec_wall_s=(max(0.0, t_resp_end - t_up - ((native_ttft_ms or 0) / 1000.0)) if native_responses else None),
                        has_img=has_img,
                        response_timings=main_resp_timings, t_up=t_up,
                        allow_backend_poll=(cont_rounds == 0),
                        usage_has_compl=bool(main_c0 or c_tok),
                        log_ctx={"sid": upstream_sid, "proto": eff_proto, "task": task_label, "effort": adapt_meta.get("effort"), "ms": tot_ms, "status": f"OK(cont={cont_rounds})" if cont_rounds else "OK"},
                        native_responses=native_responses,
                    )
                    srv.record_recent({"t": time.strftime("%H:%M:%S"), "key": bill_key, "client_name": kname, "channel": channel, "channel_sub": channel_sub, "channel_label": channel_label, "route": "local", "task": task_label, "prompt_tokens": p_tok, "completion_tokens": c_tok, "cached_tokens": cac_tok, "trimmed": guard_triggered, "ttft": f"{eff_ttft_ms}ms" if eff_ttft_ms is not None else "-", "tps": f"{tps:.1f}" if tps else "-", "ms": tot_ms, "status": f"OK(cont={cont_rounds})" if cont_rounds else "OK"})
                else:
                    tot_ms = int((time.time() - t0) * 1000)
                    srv.channel_billing.record_outcome(channel, channel_sub, status="ok", latency_ms=tot_ms)
                    srv.record_recent({"t": time.strftime("%H:%M:%S"), "key": bill_key, "client_name": kname, "channel": channel, "channel_sub": channel_sub, "channel_label": channel_label, "route": "local", "task": task_label, "prompt_tokens": 0, "completion_tokens": 0, "cached_tokens": 0, "trimmed": guard_triggered, "ttft": "-", "tps": "-", "ms": tot_ms, "status": "OK"})
                if translated_from == "anthropic":
                    data = translate_openai_to_anthropic(data, req_model or active_model)
                elif translated_from == "responses":
                    data = translate_openai_to_responses(data, req_model or active_model)
                self._send_json(200, data)
        except Exception as e:
            LOG.write_line("gateway", f"[ERROR] {path} {type(e).__name__}: {e}")
            srv.channel_billing.record_outcome(channel, channel_sub, status="failed", latency_ms=int((time.time() - t0) * 1000))
            srv.record_recent({"t": time.strftime("%H:%M:%S"), "key": bill_key, "client_name": kname, "channel": channel, "channel_sub": channel_sub, "channel_label": channel_label, "route": "local", "task": task_label, "prompt_tokens": 0, "completion_tokens": 0, "cached_tokens": 0, "trimmed": guard_triggered, "ttft": "-", "tps": "-", "ms": int((time.time() - t0) * 1000), "status": "ERR(502)"})
            if sse_sent:
                self._send_sse_error(f"网关异常: {e}", 502, proto=proto, wfile_lock=wfile_lock)
            elif not getattr(self.wfile, "closed", False):
                try:
                    self._send_error_json(502, f"网关异常: {e}")
                except Exception:
                    pass
        finally:
            # 必须先停止心跳线程并 join(1.0s)，再释放槽位和关闭上游
            hb_stop.set()
            if hb_thread is not None:
                hb_thread.join(timeout=1.0)
            _abort_upstream()
            if acquired:
                srv.queue.release()

    def _stream_chat_with_continuation(
        self, resp, body, upstream_sid, t_up, est_tok,
        guard_triggered, guard_saved, has_tools,
        wfile_lock, last_write, cancel_ev, client_gone, abort_upstream,
        cont_enabled=True, cont_max_rounds=2, max_tokens_cap=24576,
        cont_caller=None,
    ):
        """OpenAI Chat Completions 流式尾部暂扣与空回复/截断自动补刀（含让路保序）。"""
        srv = self.server
        acquired = True
        ttft_ms = None
        chunk_id, chunk_model, chunk_created = "chatcmpl-gw", str(body.get("model") or ""), int(time.time())
        usage = {}
        stream_timings = None
        out_text = []
        seen_tc = bool(has_tools)
        finish_reason = None
        held_finish = None   # dict (JSON 对象)
        held_usage = None    # dict (仅携带 usage 无 finish_reason 的独立块)
        held_done = False
        buf = b""

        def _write_raw(raw_bytes):
            if client_gone[0] or cancel_ev.is_set():
                return False
            with wfile_lock:
                if client_gone[0] or cancel_ev.is_set():
                    return False
                try:
                    self.wfile.write(raw_bytes)
                    self.wfile.flush()
                    last_write[0] = time.monotonic()
                    return True
                except (BrokenPipeError, ConnectionResetError, OSError):
                    client_gone[0] = True
                    cancel_ev.set()
                    return False

        def _handle_event(evt_bytes):
            nonlocal ttft_ms, chunk_id, chunk_model, chunk_created, usage, stream_timings, seen_tc, finish_reason, held_finish, held_usage, held_done
            lines = evt_bytes.decode("utf-8", errors="replace").splitlines()
            for ln in lines:
                s = ln.strip()
                if not s:
                    continue
                if s.startswith(":"):
                    if not _write_raw(s.encode("utf-8") + b"\n\n"):
                        return
                    continue
                if not s.startswith("data:"):
                    continue
                payload_s = s[5:].strip()
                if payload_s == "[DONE]":
                    held_done = True
                    continue
                if not payload_s.startswith("{"):
                    if not _write_raw(s.encode("utf-8") + b"\n\n"):
                        return
                    continue
                try:
                    j = json.loads(payload_s)
                except Exception:
                    if not _write_raw(s.encode("utf-8") + b"\n\n"):
                        return
                    continue
                if not isinstance(j, dict):
                    continue
                if j.get("id"):
                    chunk_id = j["id"]
                if j.get("model"):
                    chunk_model = j["model"]
                if j.get("created"):
                    chunk_created = j["created"]
                if isinstance(j.get("usage"), dict):
                    usage = {**usage, **j["usage"]}
                if isinstance(j.get("timings"), dict):
                    stream_timings = j["timings"]

                choices = j.get("choices") or []
                ch0 = choices[0] if choices and isinstance(choices[0], dict) else None
                delta = ch0.get("delta") if (ch0 and isinstance(ch0.get("delta"), dict)) else None
                fin = ch0.get("finish_reason") if ch0 else None

                if delta:
                    if delta.get("tool_calls"):
                        seen_tc = True
                    if isinstance(delta.get("content"), str) and "<tool_call" in delta["content"].lower() and not seen_tc:
                        delta["content"], _ = strip_fake_tool_xml(delta["content"])
                    has_vis = bool(delta.get("content") or delta.get("reasoning_content") or delta.get("reasoning"))
                    if has_vis and ttft_ms is None:
                        ttft_ms = int((time.time() - t_up) * 1000)
                    if isinstance(delta.get("content"), str) and delta["content"]:
                        out_text.append(delta["content"])

                if fin is not None:
                    finish_reason = fin
                    # 若同一 chunk 同时带正文/思考与 finish_reason，先立即转发增量并清空暂扣块防重复
                    if delta and (delta.get("content") or delta.get("reasoning_content") or delta.get("reasoning")):
                        fwd = copy.deepcopy(j)
                        fwd.pop("usage", None)
                        fwd["choices"][0]["finish_reason"] = None
                        if not _write_raw(b"data: " + json.dumps(fwd, ensure_ascii=False).encode("utf-8") + b"\n\n"):
                            return
                        j_held = copy.deepcopy(j)
                        hd = j_held["choices"][0].get("delta")
                        if isinstance(hd, dict):
                            hd.pop("content", None)
                            hd.pop("reasoning_content", None)
                            hd.pop("reasoning", None)
                        held_finish = j_held
                    else:
                        held_finish = j
                    continue

                if isinstance(j.get("usage"), dict) and not choices:
                    held_usage = j
                    continue
                if isinstance(j.get("usage"), dict) and not (delta and (delta.get("content") or delta.get("reasoning_content") or delta.get("reasoning") or delta.get("tool_calls"))):
                    held_usage = j
                    continue

                if not _write_raw(b"data: " + json.dumps(j, ensure_ascii=False).encode("utf-8") + b"\n\n"):
                    return

        while not cancel_ev.is_set() and not client_gone[0]:
            chunk = resp.read(4096)
            if not chunk:
                break
            buf += chunk.replace(b"\r\n", b"\n")
            while b"\n\n" in buf:
                evt, buf = buf.split(b"\n\n", 1)
                _handle_event(evt)
                if cancel_ev.is_set() or client_gone[0]:
                    break
        if buf.strip() and not cancel_ev.is_set() and not client_gone[0]:
            _handle_event(buf)

        # 在补刀开始前锁定纯净主流式结束时间与主生成 token 数
        t_stream_end = time.time()
        raw_main_compl = int(usage.get("completion_tokens") or usage.get("output_tokens") or 0)
        usage_has_compl = raw_main_compl > 0
        main_compl_t = raw_main_compl
        if not main_compl_t and out_text:
            main_compl_t = rough_estimate_tokens("".join(out_text))

        cont_rounds = 0
        cont_prompt = 0
        caller = cont_caller or (lambda payload: self._call_backend_sync("/v1/chat/completions", payload, upstream_sid))
        mt = int(body.get("max_tokens") or 0)
        mode = _needs_cont(finish_reason, "".join(out_text), seen_tc, main_compl_t, mt, enabled=cont_enabled) if (not cancel_ev.is_set() and not client_gone[0]) else ""

        while mode and cont_rounds < cont_max_rounds and not cancel_ev.is_set() and not client_gone[0]:
            # 先显式关闭已读完的主上游连接释放单槽，再保留原 seq 与老化 bonus 让路重新排队
            abort_upstream()
            if not srv.queue.yield_slot(cancel_event=cancel_ev, client_sock=None):
                acquired = False
                break
            if cancel_ev.is_set() or client_gone[0]:
                break
            cont_rounds += 1
            with srv.runtime_lock:
                srv.runtime_stats["cont_rounds"] += 1
            cb = _build_cont_body(body, "".join(out_text), mode, max_tokens_cap=max_tokens_cap, profile=srv.profile)

            box, done_ev = {}, threading.Event()
            def _run_cont():
                try:
                    box["data"] = caller(cb)
                except Exception as exc:
                    box["err"] = str(exc)
                finally:
                    done_ev.set()
            threading.Thread(target=_run_cont, daemon=True).start()
            while not done_ev.wait(0.2):
                if cancel_ev.is_set() or client_gone[0]:
                    break
            if cancel_ev.is_set() or client_gone[0]:
                break

            c_data = box.get("data")
            if not isinstance(c_data, dict):
                LOG.write_line("gateway", f"[CONT] 流式第 {cont_rounds} 次补刀失败: {box.get('err', 'empty_response')}")
                break
            c_ch = (c_data.get("choices") or [{}])[0]
            c_msg = c_ch.get("message") or {}
            c_text = c_msg.get("content") or ""
            c_tools = c_msg.get("tool_calls") or []
            c_usage = c_data.get("usage") if isinstance(c_data.get("usage"), dict) else {}

            prev_text = "".join(out_text)
            delta_text = ""
            if c_text:
                stitched = _stitch(prev_text, c_text)
                delta_text = stitched[len(prev_text):] if stitched.startswith(prev_text) else c_text
                if delta_text:
                    out_text.append(delta_text)
                    for i in range(0, len(delta_text), 240):
                        if not _write_raw(_sse_chunk(chunk_id, chunk_model, chunk_created, {"content": delta_text[i:i + 240]}, None)):
                            break
            if c_tools and not cancel_ev.is_set() and not client_gone[0]:
                _write_raw(_sse_chunk(chunk_id, chunk_model, chunk_created, {"tool_calls": _tc_deltas(c_tools)}, None))
                seen_tc = True
                finish_reason = "tool_calls"

            c_compl = int(c_usage.get("completion_tokens") or 0)
            c_pr = int(c_usage.get("prompt_tokens") or 0)
            cont_prompt += c_pr
            usage["completion_tokens"] = int(usage.get("completion_tokens") or 0) + c_compl
            base_pt = int(usage.get("prompt_tokens") or est_tok or 0)
            usage["total_tokens"] = base_pt + int(usage["completion_tokens"])
            LOG.write_line("gateway", f"[CONT] 流式 {mode} -> 第{cont_rounds}次: +{len(delta_text)}字/{len(c_tools)}工具")

            if cancel_ev.is_set() or client_gone[0] or c_tools or not delta_text:
                if not c_tools and delta_text:
                    finish_reason = "stop"
                break
            finish_reason = "length" if (mt and c_compl >= mt - 2) else "stop"
            if _looks_done("".join(out_text)) and not (mt and c_compl >= mt - 2):
                break
            mode = "cut"

        p_tok = int(usage.get("prompt_tokens") or est_tok or 0)
        c_tok = int(usage.get("completion_tokens") or 0)
        if not c_tok and out_text:
            c_tok = rough_estimate_tokens("".join(out_text))
        cac_tok = int((usage.get("prompt_tokens_details") or {}).get("cached_tokens") or 0)

        # 收尾补发：usage 块 -> 更新后的 finish_reason 块 -> 唯一一次 [DONE]
        if not cancel_ev.is_set() and not client_gone[0]:
            bill_p = p_tok + cont_prompt
            bill_c = min(bill_p, cac_tok + cont_prompt)
            pre_bill = srv.billing.calc_cost(bill_p, c_tok, cached_tok=bill_c)
            if held_usage is not None or (usage and held_finish is not None and isinstance(held_finish.get("usage"), dict)):
                out_u = dict(usage)
                out_u["prompt_tokens"] = p_tok
                out_u["completion_tokens"] = c_tok
                out_u["total_tokens"] = p_tok + c_tok
                _inject_usage_cost(out_u, pre_bill)
                out_u = adjust_usage_for_client(out_u, guard_triggered, guard_saved)
                if held_usage is not None:
                    held_usage["usage"] = out_u
                    _write_raw(b"data: " + json.dumps(held_usage, ensure_ascii=False).encode("utf-8") + b"\n\n")
                if held_finish is not None and isinstance(held_finish.get("usage"), dict):
                    held_finish["usage"] = out_u
            if held_finish is not None:
                if finish_reason and held_finish.get("choices"):
                    held_finish["choices"][0]["finish_reason"] = finish_reason
                _write_raw(b"data: " + json.dumps(held_finish, ensure_ascii=False).encode("utf-8") + b"\n\n")
            else:
                _write_raw(_sse_chunk(chunk_id, chunk_model, chunk_created, {}, finish_reason or "stop"))
            _write_raw(b"data: [DONE]\n\n")

        return {
            "acquired": acquired,
            "aborted": bool(cancel_ev.is_set() or client_gone[0]),
            "p_tok": p_tok,
            "c_tok": c_tok,
            "cac_tok": cac_tok,
            "cont_prompt": cont_prompt,
            "cont_rounds": cont_rounds,
            "ttft_ms": ttft_ms,
            "main_compl_t": main_compl_t,
            "usage_has_compl": usage_has_compl,
            "timings": stream_timings,
            "t_stream_end": t_stream_end,
            "out_text": "".join(out_text),
            "finish_reason": finish_reason,
        }

    def _process_sse_event(self, evt_bytes, guard_triggered, guard_saved, has_tools, translated_from):
        if not guard_triggered and has_tools:
            return evt_bytes
        lines = evt_bytes.decode("utf-8", errors="replace").splitlines()
        out = []
        for ln in lines:
            if ln.startswith("data:") and ln[5:].strip().startswith("{"):
                try:
                    j = json.loads(ln[5:].strip())
                    if guard_triggered and isinstance(j.get("usage"), dict):
                        j["usage"] = adjust_usage_for_client(j["usage"], True, guard_saved)
                    if not has_tools and isinstance(j.get("choices"), list):
                        for ch in j["choices"]:
                            delta = ch.get("delta") if isinstance(ch, dict) else None
                            if isinstance(delta, dict) and isinstance(delta.get("content"), str) and "<tool_call" in delta["content"].lower():
                                delta["content"], _ = strip_fake_tool_xml(delta["content"])
                    ln = "data: " + json.dumps(j, ensure_ascii=False)
                except Exception:
                    pass
            out.append(ln)
        return "\n".join(out).encode("utf-8")

    def _call_backend_sync(self, path, payload, session_id):
        srv = self.server
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        hdrs = {"Content-Type": "application/json", "x-session-id": session_id}
        if srv.backend_api_key:
            hdrs["Authorization"] = f"Bearer {srv.backend_api_key}"
        try:
            req = urllib.request.Request(f"http://{srv.backend_host}:{srv.backend_port}{path}", data=raw, headers=hdrs, method="POST")
            with _LOCAL_OPENER.open(req, timeout=300) as r:
                return json.loads(r.read().decode("utf-8", errors="replace"))
        except Exception:
            return None

    def _forward_raw_simple(self, path, raw_body):
        srv = self.server
        hdrs = {"Content-Type": "application/json"}
        if srv.backend_api_key:
            hdrs["Authorization"] = f"Bearer {srv.backend_api_key}"
        try:
            req = urllib.request.Request(f"http://{srv.backend_host}:{srv.backend_port}{path}", data=raw_body, headers=hdrs, method="POST")
            with _LOCAL_OPENER.open(req, timeout=35) as r:
                data = r.read()
                self.send_response(r.status)
                self._send_cors()
                self.send_header("Content-Type", r.headers.get("Content-Type") or "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
        except Exception as e:
            self._send_error_json(502, str(e))


def main():
    base_cfg, profile, profiles_doc = cm.load_node_config(BASE_DIR)
    net = base_cfg.get("network") or {}
    ap = argparse.ArgumentParser(description="Strata 统一核心网关")
    ap.add_argument("--host", default=net.get("listen_host", "0.0.0.0"))
    ap.add_argument("--listen", type=int, default=int(net.get("listen_port", 8081)))
    ap.add_argument("--target", type=int, default=int(net.get("backend_port", 8083)))
    ap.add_argument("--selftest", action="store_true", help="无后端启动自检后退出")
    args = ap.parse_args()
    base_cfg.setdefault("network", {})["listen_host"] = args.host
    base_cfg["network"]["listen_port"] = args.listen
    base_cfg["network"]["backend_port"] = args.target

    active_pid = str(os.environ.get("STRATA_ACTIVE_PROFILE") or "").strip().lower()
    if not active_pid:
        ab_path = os.path.join(RUNTIME_DIR, "active_backend.json")
        if os.path.isfile(ab_path):
            try:
                with open(ab_path, "r", encoding="utf-8-sig") as f:
                    active_pid = str(json.load(f).get("profile_id") or "").strip().lower()
            except Exception:
                pass
    raw_profs = launcher.get_engine_profiles(base_cfg)
    resolved_pid, resolved_pname = "", ""
    node_cfg = copy.deepcopy(base_cfg)

    def _apply_for_profile(selector_low):
        nonlocal node_cfg, profile, resolved_pid, resolved_pname
        sel = str(selector_low or "").strip().lower()
        if not sel:
            return False
        for p_item in raw_profs:
            cands = {
                str(p_item.get("id") or "").strip().lower(),
                str(p_item.get("name") or "").strip().lower(),
                str(p_item.get("local_model_id") or "").strip().lower(),
            }
            if sel not in cands:
                continue
            node_cfg = launcher.apply_engine_profile(base_cfg, p_item)
            mdl = node_cfg.get("model") or {}
            fam_id, profile = cm.match_model_profile(mdl.get("name") or mdl.get("id") or "", profiles_doc)
            node_cfg.setdefault("_meta", {})["model_family"] = fam_id
            node_cfg["_meta"]["capability_tags"] = list(profile.get("capability_tags") or [])
            resolved_pid = str(p_item.get("id") or "")
            resolved_pname = str(p_item.get("name") or p_item.get("local_model_id") or resolved_pid)
            return True
        return False

    if active_pid:
        _apply_for_profile(active_pid)

    # 启动时以真实在线引擎为最高优先级，纠正静态 env / active_backend.json 残留造成的错位
    boot_host = str((base_cfg.get("network") or {}).get("backend_host", "127.0.0.1"))
    boot_key = str((base_cfg.get("network") or {}).get("backend_api_key", ""))
    boot_ident = probe_backend_identity(boot_host, args.target, boot_key, timeout_s=0.8)
    boot_pid = match_profile_id_from_identity(raw_profs, boot_ident) if boot_ident.get("online") else ""
    if boot_pid:
        if boot_pid.lower() != resolved_pid.lower():
            LOG.write_line(
                "gateway",
                f"[BOOT] 按实际运行引擎校正活跃档案: {resolved_pid or '-'} -> {boot_pid}",
            )
        _apply_for_profile(boot_pid)
    elif not resolved_pid:
        rec = stop_services.read_engine_pid(RUNTIME_DIR)
        rid = str((rec or {}).get("profile_id") or "").strip().lower()
        if rid:
            _apply_for_profile(rid)
    node_cfg.setdefault("network", {})["listen_host"] = args.host
    node_cfg["network"]["listen_port"] = args.listen
    node_cfg["network"]["backend_port"] = args.target

    srv = StrataGatewayServer(
        (args.host, 0 if args.selftest else args.listen),
        GatewayHandler,
        node_cfg,
        profile,
        profiles_doc,
        base_dir=BASE_DIR,
        active_profile_id=resolved_pid,
        active_profile_name=resolved_pname,
    )
    if args.selftest:
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            with _LOCAL_OPENER.open(f"http://127.0.0.1:{port}/health", timeout=2.0) as r:
                print(r.read().decode("utf-8"))
            return
        finally:
            srv.shutdown()
            srv.server_close()

    install_crash_blackbox(LOGS_DIR, redirect_stderr=_is_windowless_process(), enable_fault=True)
    install_exit_hooks(LOGS_DIR)
    srv.gpu.start()
    srv.mesh.start()
    LOG.write_line(
        "gateway",
        f"[START] node={node_cfg.get('node_id')} role={node_cfg.get('node_role')} "
        f"listen={args.host}:{args.listen} backend={srv.backend_host}:{srv.backend_port} "
        f"max_slots={srv.queue.max_slots}({srv.queue.max_slots_source}) "
        f"family={node_cfg['_meta']['model_family']} ver={srv.mesh.running_version or '-'} sha={srv.mesh.core_sha256} "
        f"translate={srv.proto_translate}",
    )
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        srv.switcher.stop_owned_engine()
    finally:
        srv.mesh.stop()
        srv.gpu.stop()
        srv.billing.flush(force=True)
        srv.speed.flush(force=True)
        srv.server_close()


if __name__ == "__main__":
    main()
