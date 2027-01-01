# -*- coding: utf-8 -*-
"""
Strata 统一配置合并、代码指纹对账与多机自适应算力集群 Mesh 模块（纯标准库）
- 三层配置继承：model_profiles.json -> config/node.local.json -> config/node.patch.json
- 核心联合指纹：core_sha256（前 12 位，统一 LF）+ git_commit + git_dirty
- 异构上下文安全门禁：严格保证 target_safe <= int(guard_safe * 0.90)
- 三态熔断（Closed / Open / HalfOpen）+ 3s 防惊群冷却锁 + 显式直通 / 忙碌溢出 / 超长救援
"""

import copy
import hashlib
import hmac
import json
import os
import re
import subprocess
import threading
import time
import urllib.error
import urllib.request

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

CORE_FINGERPRINT_FILES = (
    "gateway.py",
    "dashboard.py",
    "cluster_mesh.py",
    "launcher.py",
    "stop_services.py",
    "model_profiles.json",
)

DEFAULT_CLUSTER_ID = "CHANGE_ME_CLUSTER_ID"
DEFAULT_CLUSTER_SECRET = "CHANGE_ME_CLUSTER_SECRET"

_LOCAL_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
_REASONING_NAME_RE = re.compile(r"(?:\bo[134]\b|\br1\b|reason|thinking|think|qwq)", re.I)

DEFAULT_NODE_CONFIG = {
    "node_id": "local-node",
    "display_name": "Local Strata Node",
    "node_role": "follower",
    "network": {
        "listen_host": "0.0.0.0",
        "listen_port": 8081,
        "backend_host": "127.0.0.1",
        "backend_port": 8083,
        "backend_api_key": "",
        "queue_timeout_s": 300,
        "backend_timeout_s": 1200,
        "sse_heartbeat_s": 5.0,
    },
    "model": {
        "id": "local-model",
        "name": "Local-Model",
        "local_model_id": "local-model",
        "arch": "auto",
        "backend": "cuda",
        "max_context": 131072,
        "aliases": ["default", "auto", "local", "strata"],
    },
    "engine": {
        "mode": "strata",
        "exe": "",
        "cwd": "",
        "lib_dirs": [],
        "control_dir": "control",
        "tokenizer": "",
        "log": "logs/8083_engine_cpp.log",
        "args": [],
        "runtime_config_path": "",
        "config_payload": {},
        "cmd": [],
        "env": {},
        "ready_paths": ["/health", "/v1/models"],
        "ready_timeout_s": 120,
        "vision": {
            "enabled": False,
            "exe": "",
            "mmproj": "",
            "model": "",
            "gpu": True,
            "elastic_idle_s": 45,
            "max_tokens": 1024,
            "threads": 4,
        },
        "mtp": {"path": "", "mode": "auto", "spec": 3},
        "open_browser": False,
    },
    "gateway": {
        "protocol_translate": {"anthropic": False, "responses": False},
        "continuation": {"enabled": True, "max_rounds": 2},
        "loop_breaker": {"loop_warn": 3, "loop_block": 0, "text_loop_block": None},
        "pruning": {
            "redline_ratio": 0.85,
            "target_ratio": 0.72,
            "responses_redline_ratio": 0.95,
            "reserve_output_tokens": 32768,
            "max_output_cap": 65536,
            "max_total_cap": 114688,
        },
        "output_floor": {
            "enabled": True,
            "low_tokens": 8192,
            "high_tokens": 12288,
            "max_tokens": 16384,
            "min_input_tokens": 256,
            "min_prompt_tokens": 4096,
            "allow_low_tool_floor": True,
        },
        "billing": {
            "standard": "DeepSeek-V4.1-Flash",
            "tier_mode": "auto",
            "quota_cny": 1000.0,
            "quota_usd": 150.0,
        },
        "zh_anchor": {"enabled": False},
    },
    "cluster": {
        "enabled": True,
        "cluster_id": DEFAULT_CLUSTER_ID,
        "cluster_secret": DEFAULT_CLUSTER_SECRET,
        "poll_interval_s": 2.5,
        "poll_timeout_s": 0.8,
        "breaker_fail_threshold": 3,
        "breaker_cooldown_s": 15.0,
        "dispatch_cooldown_s": 3.0,
        "affinity_hot_tokens": 49152,
        "family_policy": "same_family_only",
        "overflow_rescue": True,
        "peers": [],
    },
    "plugins": {
        "zcode_zh_map": False,
        "hermes_sys_zh_map": False,
        "hermes_tools_zh": False,
        "personal_memory": False,
    },
    "engine_profiles": [],
    "sidecars": [],
    "ui": {
        "theme": "auto",
        "auto_select_timeout_s": 0,
    },
}


def deep_merge(base, override):
    """递归 JSON Deep Merge：dict 深度合并，list 与标量直接覆写，忽略 _comment。"""
    out = copy.deepcopy(base) if isinstance(base, dict) else {}
    if not isinstance(override, dict):
        return out
    for k, v in override.items():
        if k == "_comment":
            continue
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


def _read_json_file(path, default=None):
    if not path or not os.path.isfile(path):
        return default, False
    with open(path, "r", encoding="utf-8-sig") as f:
        return json.load(f), True


def load_model_profiles(base_dir=BASE_DIR):
    path = os.path.join(base_dir, "model_profiles.json")
    data, ok = _read_json_file(path, default={})
    if not ok or not isinstance(data, dict):
        return {"profiles": {}, "virtual_profiles": {}}
    return data


def match_model_profile(model_name, profiles_doc=None, base_dir=BASE_DIR):
    """按 match_patterns 正则匹配模型画像；未知模型自动回退 generic_reasoning / generic_chat。"""
    doc = profiles_doc if isinstance(profiles_doc, dict) else load_model_profiles(base_dir)
    profiles = doc.get("profiles") or {}
    raw = str(model_name or "").strip()
    low = raw.lower()

    for family_id, prof in profiles.items():
        if family_id in ("generic_reasoning", "generic_chat") or not isinstance(prof, dict):
            continue
        for pat in prof.get("match_patterns") or []:
            try:
                if pat and re.search(pat, low, re.I):
                    return family_id, copy.deepcopy(prof)
            except re.error:
                continue

    fb_reason = doc.get("default_fallback_reasoning", "generic_reasoning")
    fb_chat = doc.get("default_fallback_chat", "generic_chat")
    if _REASONING_NAME_RE.search(low) and fb_reason in profiles:
        return fb_reason, copy.deepcopy(profiles[fb_reason])
    if fb_chat in profiles:
        return fb_chat, copy.deepcopy(profiles[fb_chat])
    if fb_reason in profiles:
        return fb_reason, copy.deepcopy(profiles[fb_reason])
    return "generic_chat", {
        "display_name": "Built-in Fallback",
        "effort_levels": ["off", "low", "medium", "high"],
        "effort_map": {"none": "off", "minimal": "low", "xhigh": "high", "max": "high"},
        "preserve_thinking": False,
        "capability_tags": ["chat", "tools"],
        "default_max_tokens": 8192,
        "task_matrix": {},
        "auto_spec": {},
    }


def normalize_effort_for_profile(effort, profile):
    """将任意 effort 名称归一化为目标模型画像的合法档位。"""
    if not effort:
        return None
    val = str(effort).strip().lower()
    if not val:
        return None
    legal = [str(x).lower() for x in (profile or {}).get("effort_levels") or ["off", "low", "medium", "high"]]
    emap = {str(k).lower(): str(v).lower() for k, v in ((profile or {}).get("effort_map") or {}).items()}
    if val in legal:
        return val
    mapped = emap.get(val)
    if mapped and mapped in legal:
        return mapped
    if val in ("none", "disabled", "false", "0"):
        return "off" if "off" in legal else legal[0]
    if val in ("xhigh", "max", "extreme"):
        for cand in ("xhigh", "high", "medium", "low"):
            if cand in legal:
                return cand
    if val == "medium":
        return "high" if "high" in legal else (legal[-1] if legal else "medium")
    if val in ("minimal", "low"):
        return "low" if "low" in legal else legal[0]
    default_ef = str((profile or {}).get("default_reasoning_effort") or "").strip().lower()
    if default_ef and default_ef in legal:
        return default_ef
    return legal[-1] if legal else val


def resolve_protocol_translate(gateway_cfg):
    """支持全局布尔值或按协议独立开关（{"anthropic": bool, "responses": bool}）。"""
    pt = (gateway_cfg or {}).get("protocol_translate", False)
    if isinstance(pt, dict):
        return {
            "anthropic": bool(pt.get("anthropic", False)),
            "responses": bool(pt.get("responses", False)),
        }
    flag = bool(pt)
    return {"anthropic": flag, "responses": flag}


def resolve_loop_breaker_config(gateway_cfg, env=None):
    """读取熔断阈值，优先级：环境变量 > node.patch.json/node.local.json > 默认值。"""
    environ = os.environ if env is None else env
    lb = (gateway_cfg or {}).get("loop_breaker") or {}

    def _int_or(val, default):
        try:
            return max(0, int(val))
        except (TypeError, ValueError):
            return default

    loop_warn = _int_or(lb.get("loop_warn", 3), 3)
    if str(environ.get("STRATA_LOOP_WARN") or "").strip():
        loop_warn = _int_or(environ.get("STRATA_LOOP_WARN"), loop_warn)

    loop_block = _int_or(lb.get("loop_block", 0), 0)
    if str(environ.get("STRATA_LOOP_BLOCK") or "").strip():
        loop_block = _int_or(environ.get("STRATA_LOOP_BLOCK"), loop_block)

    raw_tb = lb.get("text_loop_block")
    text_loop_block = loop_block if raw_tb is None else _int_or(raw_tb, loop_block)
    if str(environ.get("STRATA_TEXT_LOOP_BLOCK") or "").strip():
        text_loop_block = _int_or(environ.get("STRATA_TEXT_LOOP_BLOCK"), text_loop_block)

    return {
        "loop_warn": loop_warn,
        "loop_block": loop_block,
        "text_loop_block": text_loop_block,
    }


def load_node_config(base_dir=BASE_DIR, local_override=None, patch_override=None):
    """三层加载：model_profiles.json -> config/node.local.json -> config/node.patch.json。"""
    profiles_doc = load_model_profiles(base_dir)
    sources = ["model_profiles.json"]
    warnings = []

    cfg = copy.deepcopy(DEFAULT_NODE_CONFIG)

    if local_override is not None:
        cfg = deep_merge(cfg, local_override)
        sources.append("<local_override>")
    else:
        local_path = os.path.join(base_dir, "config", "node.local.json")
        local_data, ok = _read_json_file(local_path)
        if ok and isinstance(local_data, dict):
            cfg = deep_merge(cfg, local_data)
            sources.append("config/node.local.json")
        else:
            warnings.append("未找到 config/node.local.json，使用内置默认模板参数")

    if patch_override is not None:
        cfg = deep_merge(cfg, patch_override)
        sources.append("<patch_override>")
    else:
        patch_path = os.path.join(base_dir, "config", "node.patch.json")
        patch_data, ok = _read_json_file(patch_path)
        if ok and isinstance(patch_data, dict):
            cfg = deep_merge(cfg, patch_data)
            sources.append("config/node.patch.json")

    model_name = (cfg.get("model") or {}).get("name") or (cfg.get("model") or {}).get("id") or ""
    family_id, profile = match_model_profile(model_name, profiles_doc)
    cfg["_meta"] = {
        "base_dir": base_dir,
        "sources": sources,
        "warnings": warnings,
        "model_family": family_id,
        "capability_tags": list(profile.get("capability_tags") or []),
        "protocol_translate": resolve_protocol_translate(cfg.get("gateway")),
    }
    return cfg, profile, profiles_doc


def calc_context_guard_thresholds(slot_cap, pruning_cfg=None, is_responses=False):
    """计算动态裁剪红线与目标水位，严格保证 target_safe <= int(guard_safe * 0.90)。"""
    slot_cap = max(1024, int(slot_cap or 131072))
    pcfg = pruning_cfg if isinstance(pruning_cfg, dict) else {}

    if slot_cap <= 16384:
        ratio_redline, ratio_target = 0.70, 0.55
        reserve = 0
    elif slot_cap <= 32768:
        ratio_redline, ratio_target = 0.75, 0.60
        reserve = 0
    else:
        ratio_redline = float(pcfg.get("redline_ratio", 0.85))
        ratio_target = float(pcfg.get("target_ratio", 0.72))
        raw_reserve = int(pcfg.get("reserve_output_tokens", 32768))
        # 小于等于 64K 时最多预留 25% 给输出，防止红线被腰斩到 32K
        reserve = min(max(0, raw_reserve), int(slot_cap * 0.25)) if slot_cap <= 65536 else max(0, raw_reserve)

    if is_responses:
        ratio_redline = max(ratio_redline, float(pcfg.get("responses_redline_ratio", 0.95)))
        reserve = min(reserve, max(4096, int(slot_cap * 0.10))) if slot_cap > 32768 else 0

    raw_redline = int(slot_cap * ratio_redline)
    if slot_cap >= 65536 and reserve > 0:
        guard_safe = min(raw_redline, slot_cap - reserve)
    else:
        guard_safe = raw_redline
    guard_safe = max(512, min(guard_safe, slot_cap))

    raw_target = int(slot_cap * ratio_target)
    max_target = int(guard_safe * 0.90)
    target_safe = max(256, min(raw_target, max_target))
    return guard_safe, target_safe


VERSION_RE = re.compile(r"^\d+\.\d+\.\d+$")


def parse_version_tuple(raw):
    """解析纯文本三段式版本号 X.Y.Z 为 (major, minor, patch) 元组，非法返回 None。"""
    s = str(raw or "").strip()
    if not VERSION_RE.match(s):
        return None
    parts = s.split(".")
    return (int(parts[0]), int(parts[1]), int(parts[2]))


def read_version(base_dir=BASE_DIR):
    """读取根目录 VERSION（严格 UTF-8 无 BOM、匹配 X.Y.Z），缺失或非法返回空串。"""
    path = os.path.join(base_dir, "VERSION")
    if not os.path.isfile(path):
        return ""
    try:
        with open(path, "rb") as f:
            raw = f.read()
        if raw.startswith(b"\xef\xbb\xbf"):
            return ""
        val = raw.decode("utf-8").strip()
        return val if VERSION_RE.match(val) else ""
    except Exception:
        return ""


def evaluate_peer_sync(
    local_version="",
    local_sha="",
    local_pending=False,
    peer_online=False,
    peer_version="",
    peer_sha="",
    peer_pending=False,
):
    """比较双机版本号元组、运行态 SHA 与待重启标记，返回同步状态码。"""
    if not peer_online:
        return "offline"
    if local_pending or peer_pending:
        return "pending_restart"
    p_tup = parse_version_tuple(peer_version)
    if p_tup is None:
        return "legacy"
    l_tup = parse_version_tuple(local_version)
    p_sha = str(peer_sha or "").strip()
    l_sha = str(local_sha or "").strip()
    if l_tup is None:
        return "synced" if (p_sha and p_sha == l_sha) else "drift"
    if p_tup < l_tup:
        return "behind"
    if p_tup > l_tup:
        return "ahead"
    if not p_sha or p_sha != l_sha:
        return "sha_mismatch"
    return "synced"


def compute_core_sha256(base_dir=BASE_DIR, files=CORE_FINGERPRINT_FILES):
    """计算核心文件联合 SHA-256（前 12 位），统一 LF 换行确保跨平台完全一致。"""
    h = hashlib.sha256()
    for rel in files:
        p = os.path.join(base_dir, rel)
        h.update(f"FILE:{rel}\n".encode("utf-8"))
        if os.path.isfile(p):
            with open(p, "rb") as f:
                data = f.read().replace(b"\r\n", b"\n")
            h.update(data)
        else:
            h.update(b"<MISSING>")
        h.update(b"\n---\n")
    return h.hexdigest()[:12]


_git_cache = {"ts": 0.0, "base": "", "val": ("unknown", False)}
_git_lock = threading.Lock()


def get_git_info(base_dir=BASE_DIR, ttl_s=5.0, force=False):
    """读取 (git_commit, git_dirty)，带 5s TTL 缓存，无 Git 环境安全回退。"""
    now = time.monotonic()
    with _git_lock:
        if not force and _git_cache["base"] == base_dir and (now - _git_cache["ts"]) < ttl_s:
            return _git_cache["val"]
    commit = "unknown"
    dirty = False
    try:
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        rc = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=base_dir, capture_output=True, text=True, timeout=2.0, creationflags=flags,
        )
        if rc.returncode == 0 and rc.stdout.strip():
            commit = rc.stdout.strip()
        rs = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=base_dir, capture_output=True, text=True, timeout=2.0, creationflags=flags,
        )
        if rs.returncode == 0:
            dirty = bool(rs.stdout.strip())
    except Exception:
        pass
    val = (commit, dirty)
    with _git_lock:
        _git_cache["ts"] = now
        _git_cache["base"] = base_dir
        _git_cache["val"] = val
    return val


class PeerCircuitBreaker:
    """三态熔断器：Closed -> 连续失败 N 次 -> Open (冷却 cooldown_s) -> HalfOpen 试探。"""

    def __init__(self, fail_threshold=3, cooldown_s=15.0):
        self.fail_threshold = max(1, int(fail_threshold))
        self.cooldown_s = max(1.0, float(cooldown_s))
        self.state = "Closed"
        self.failures = 0
        self.open_until = 0.0

    def allow_request(self, now=None):
        now = time.monotonic() if now is None else now
        if self.state == "Open":
            if now >= self.open_until:
                self.state = "HalfOpen"
                return True
            return False
        return True

    def record_success(self):
        self.failures = 0
        self.state = "Closed"
        self.open_until = 0.0

    def record_failure(self, now=None):
        now = time.monotonic() if now is None else now
        self.failures += 1
        if self.state == "HalfOpen" or self.failures >= self.fail_threshold:
            self.state = "Open"
            self.open_until = now + self.cooldown_s

    def snapshot(self, now=None):
        now = time.monotonic() if now is None else now
        if self.state == "Open" and now >= self.open_until:
            return {"state": "HalfOpen", "failures": self.failures, "cooldown_left_s": 0.0}
        left = max(0.0, self.open_until - now) if self.state == "Open" else 0.0
        return {"state": self.state, "failures": self.failures, "cooldown_left_s": round(left, 1)}


def _peer_matches_model(peer, model_name):
    """检查请求模型名是否显式命中 peer 的 models / alias_map / aliases / local_model_id。返回 (hit, canonical_id)。"""
    low = str(model_name or "").strip().lower()
    if not low:
        return False, ""
    models = [str(x).strip() for x in (peer.get("models") or []) if str(x).strip()]
    alias_map = peer.get("alias_map")
    aliases = [str(x).strip() for x in (peer.get("aliases") or []) if str(x).strip()]
    default_canon = models[0] if models else ""
    for m in models:
        if m.lower() == low:
            return True, m
    if isinstance(alias_map, dict):
        for k, v in alias_map.items():
            ks = str(k).strip() if isinstance(k, str) else ""
            vs = str(v).strip() if isinstance(v, str) else ""
            if ks and vs and ks.lower() == low:
                return True, vs
    for a in aliases:
        if a.lower() == low:
            return True, default_canon or a
    st_mid = str((peer.get("_status") or {}).get("local_model_id") or "").strip()
    if st_mid and st_mid.lower() == low:
        return True, st_mid
    return False, ""


def _family_compatible(local_family, peer_family, policy="same_family_only"):
    lf = str(local_family or "").strip().lower()
    pf = str(peer_family or "").strip().lower()
    if policy == "compatible_tier":
        return bool(pf)
    if not lf or not pf:
        return False
    return lf == pf


def is_cluster_configured(cluster_id, cluster_secret):
    """未配置或含 CHANGE_ME 占位符时视为未初始化，强制隔离防串网。"""
    cid = str(cluster_id or "").strip()
    sec = str(cluster_secret or "").strip()
    if not cid or not sec:
        return False
    if "CHANGE_ME" in cid.upper() or "CHANGE_ME" in sec.upper():
        return False
    return True


def _hdr_get_ci(headers, name):
    if not headers:
        return ""
    low = name.lower()
    if hasattr(headers, "items"):
        for k, v in headers.items():
            if str(k).lower() == low:
                return str(v or "").strip()
    return ""


class ClusterMesh:
    """多机算力集群探针、熔断、路由决策与指纹对账中心（含 cluster_id + secret 双向强隔离）。"""

    def __init__(self, node_cfg, base_dir=BASE_DIR, fetcher=None):
        self.base_dir = base_dir
        self.node_cfg = node_cfg or copy.deepcopy(DEFAULT_NODE_CONFIG)
        self.cluster_cfg = self.node_cfg.get("cluster") or {}
        self.cluster_id = str(self.cluster_cfg.get("cluster_id") or "").strip()
        self.cluster_secret = str(self.cluster_cfg.get("cluster_secret") or "").strip()
        self.mesh_configured = is_cluster_configured(self.cluster_id, self.cluster_secret)
        self.isolation_state = "isolated" if self.mesh_configured else "unconfigured"
        self.enabled = bool(self.cluster_cfg.get("enabled", True)) and self.mesh_configured
        self.poll_interval_s = max(0.5, float(self.cluster_cfg.get("poll_interval_s", 2.5)))
        self.poll_timeout_s = max(0.2, float(self.cluster_cfg.get("poll_timeout_s", 0.8)))
        self.dispatch_cooldown_s = max(0.0, float(self.cluster_cfg.get("dispatch_cooldown_s", 3.0)))
        self.affinity_hot_tokens = int(self.cluster_cfg.get("affinity_hot_tokens", 49152))
        self.family_policy = str(self.cluster_cfg.get("family_policy", "same_family_only"))
        self.overflow_rescue = bool(self.cluster_cfg.get("overflow_rescue", True))
        self.fail_threshold = int(self.cluster_cfg.get("breaker_fail_threshold", 3))
        self.cooldown_s = float(self.cluster_cfg.get("breaker_cooldown_s", 15.0))
        self._fetcher = fetcher or self._http_fetch_status

        self._lock = threading.Lock()
        self._peers = []
        for idx, raw in enumerate(self.cluster_cfg.get("peers") or []):
            if not isinstance(raw, dict) or not raw.get("url"):
                continue
            p = copy.deepcopy(raw)
            p["node_id"] = str(p.get("node_id") or f"peer-{idx}")
            p["url"] = str(p["url"]).rstrip("/")
            p["display_name"] = str(p.get("display_name") or p["node_id"])
            p["_breaker"] = PeerCircuitBreaker(self.fail_threshold, self.cooldown_s)
            p["_online"] = False
            p["_status"] = None
            p["_last_ok_ts"] = 0.0
            p["_last_err"] = ""
            p["_last_dispatch_ts"] = 0.0
            self._peers.append(p)

        self.core_sha256 = compute_core_sha256(self.base_dir)
        self.running_core_sha256 = self.core_sha256
        self.running_version = read_version(self.base_dir)
        self._stop = threading.Event()
        self._thread = None

    def get_version_state(self):
        """冻结运行态与实时磁盘态版本/指纹对比，识别待重启生效状态。"""
        disk_ver = read_version(self.base_dir)
        disk_sha = compute_core_sha256(self.base_dir)
        pending = (self.running_version != disk_ver) or (self.running_core_sha256 != disk_sha)
        return {
            "version": self.running_version,
            "running_version": self.running_version,
            "disk_version": disk_ver,
            "core_sha256": self.running_core_sha256,
            "running_core_sha256": self.running_core_sha256,
            "disk_core_sha256": disk_sha,
            "pending_restart": pending,
        }

    def build_outbound_headers(self, peer=None):
        """生成跨机探活与反代必须携带的集群隔离请求头（支持 peer 单独覆写暗号）。"""
        if not self.mesh_configured:
            return {}
        secret = str((peer or {}).get("cluster_secret") or self.cluster_secret).strip()
        return {
            "X-Cluster-ID": self.cluster_id,
            "X-Cluster-Token": secret,
        }

    def verify_cluster_headers(self, headers):
        """使用 hmac.compare_digest 恒定时间双向校验 X-Cluster-ID 与 X-Cluster-Token。"""
        if not self.mesh_configured:
            return False, "cluster_mismatch", "Cluster ID or secret mismatch"
        got_id = _hdr_get_ci(headers, "X-Cluster-ID")
        got_tok = _hdr_get_ci(headers, "X-Cluster-Token")
        if not got_id or not got_tok:
            return False, "cluster_mismatch", "Cluster ID or secret mismatch"
        id_ok = hmac.compare_digest(got_id.encode("utf-8"), self.cluster_id.encode("utf-8"))
        tok_ok = hmac.compare_digest(got_tok.encode("utf-8"), self.cluster_secret.encode("utf-8"))
        if not (id_ok and tok_ok):
            return False, "cluster_mismatch", "Cluster ID or secret mismatch"
        return True, "ok", ""

    def _http_fetch_status(self, peer, timeout_s):
        if not self.mesh_configured:
            raise RuntimeError("cluster_unconfigured")
        url = f"{peer['url']}/api/cluster/status"
        headers = self.build_outbound_headers(peer)
        api_key = str(peer.get("api_key") or "").strip()
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        req = urllib.request.Request(url, headers=headers, method="GET")
        with _LOCAL_OPENER.open(req, timeout=timeout_s) as resp:
            if resp.status != 200:
                raise RuntimeError(f"HTTP {resp.status}")
            return json.loads(resp.read().decode("utf-8", errors="replace"))

    def start(self):
        if not self.enabled or not self.mesh_configured or not self._peers or self._thread is not None:
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._poll_loop, daemon=True, name="cluster-mesh")
        self._thread.start()

    def stop(self):
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=1.5)
            self._thread = None

    def _poll_loop(self):
        while not self._stop.is_set():
            self.poll_once()
            self._stop.wait(self.poll_interval_s)

    def poll_once(self, now=None):
        if not self.mesh_configured or not self.enabled:
            return
        now = time.monotonic() if now is None else now
        for peer in self._peers:
            with self._lock:
                br = peer["_breaker"]
                if not br.allow_request(now=now):
                    peer["_online"] = False
                    continue
            try:
                data = self._fetcher(peer, self.poll_timeout_s)
                if not isinstance(data, dict):
                    raise ValueError("invalid cluster status payload")
                with self._lock:
                    peer["_status"] = data
                    peer["_online"] = True
                    peer["_last_ok_ts"] = now
                    peer["_last_err"] = ""
                    peer["_breaker"].record_success()
            except Exception as e:
                with self._lock:
                    peer["_online"] = False
                    peer["_last_err"] = f"{type(e).__name__}: {e}"
                    peer["_breaker"].record_failure(now=now)

    def mark_dispatched(self, peer_node_id, now=None):
        now = time.monotonic() if now is None else now
        with self._lock:
            for p in self._peers:
                if p["node_id"] == peer_node_id:
                    p["_last_dispatch_ts"] = now
                    return

    def record_peer_result(self, peer_node_id, ok, err="", now=None):
        now = time.monotonic() if now is None else now
        with self._lock:
            for p in self._peers:
                if p["node_id"] == peer_node_id:
                    if ok:
                        p["_breaker"].record_success()
                        p["_online"] = True
                        p["_last_ok_ts"] = now
                        p["_last_err"] = ""
                    else:
                        p["_breaker"].record_failure(now=now)
                        p["_last_err"] = str(err or "proxy_failed")
                        if p["_breaker"].state == "Open":
                            p["_online"] = False
                    return

    def update_peer_status_for_test(self, peer_node_id, status_dict, online=True, now=None):
        """供纯内存隔离自测注入对端状态快照。"""
        now = time.monotonic() if now is None else now
        with self._lock:
            for p in self._peers:
                if p["node_id"] == peer_node_id:
                    p["_status"] = copy.deepcopy(status_dict)
                    p["_online"] = bool(online)
                    if online:
                        p["_last_ok_ts"] = now
                        p["_breaker"].record_success()
                    return True
        return False

    def _peer_view(self, p, now, local_version=None, local_sha=None, local_pending=False):
        st = p.get("_status") or {}
        br = p["_breaker"].snapshot(now=now)
        p_sha = str(st.get("core_sha256") or "").strip()
        p_disk_sha = str(st.get("disk_core_sha256") or p_sha).strip()
        p_ver = str(st.get("version") or "").strip()
        p_disk_ver = str(st.get("disk_version") or p_ver).strip()
        p_pending = bool(st.get("pending_restart", False)) or (
            ("disk_version" in st and p_disk_ver != p_ver)
            or ("disk_core_sha256" in st and p_disk_sha != p_sha)
        )
        online = bool(p.get("_online")) and br["state"] != "Open"
        l_ver = self.running_version if local_version is None else local_version
        l_sha = self.running_core_sha256 if local_sha is None else local_sha
        code_sync = evaluate_peer_sync(
            local_version=l_ver,
            local_sha=l_sha,
            local_pending=bool(local_pending),
            peer_online=online,
            peer_version=p_ver,
            peer_sha=p_sha,
            peer_pending=p_pending,
        )
        return {
            "node_id": p["node_id"],
            "display_name": st.get("display_name") or p["display_name"],
            "node_role": st.get("node_role") or "unknown",
            "url": p["url"],
            "api_key": p.get("api_key", ""),
            "cluster_secret": p.get("cluster_secret", ""),
            "models": list(p.get("models") or []),
            "aliases": list(p.get("aliases") or []),
            "online": online,
            "backend_online": bool(st.get("backend_online")) if online else False,
            "is_idle": bool(st.get("is_idle")) if online else False,
            "queue_length": int(st.get("queue_length") or 0),
            "active_holder": st.get("active_holder"),
            "local_model_id": st.get("local_model_id") or (p["models"][0] if p.get("models") else ""),
            "model_family": st.get("model_family") or p.get("fallback_family", ""),
            "capability_tags": list(st.get("capability_tags") or []),
            "slot_ctx": int(st.get("slot_ctx") or p.get("fallback_context") or 0),
            "guard_redline": int(st.get("guard_redline") or 0),
            "vision_enabled": bool(st.get("vision_enabled") if "vision_enabled" in st else p.get("fallback_vision", False)),
            "decode_tps": float(st.get("decode_tps") or 0.0),
            "vram_used_mb": int(st.get("vram_used_mb") or 0),
            "vram_total_mb": int(st.get("vram_total_mb") or 0),
            "git_commit": str(st.get("git_commit") or "-"),
            "version": p_ver,
            "disk_version": p_disk_ver,
            "core_sha256": p_sha or "-",
            "disk_core_sha256": p_disk_sha or "-",
            "pending_restart": p_pending,
            "git_dirty": bool(st.get("git_dirty", False)),
            "code_sync": code_sync,
            "breaker": br,
            "last_err": p.get("_last_err", ""),
            "cooldown_ready": (now - float(p.get("_last_dispatch_ts") or 0.0)) >= self.dispatch_cooldown_s,
        }

    def resolve_route(
        self,
        requested_model="",
        est_tokens=0,
        has_images=False,
        local_busy=False,
        local_guard_redline=0,
        local_family="",
        is_hot_session=False,
        has_hop_header=False,
        now=None,
    ):
        """决定本次请求走本机还是跨机 peer（显式点名 / 超长救援 / 忙碌溢出）。"""
        now = time.monotonic() if now is None else now
        if not self.mesh_configured or not self.enabled or not self._peers:
            return {"action": "local", "reason": "cluster_unconfigured_isolated" if not self.mesh_configured else "mesh_disabled"}

        with self._lock:
            peers_snap = [(p, self._peer_view(p, now)) for p in self._peers]

        # 1) 显式点名直通（先检查环路保护）
        for raw_p, view in peers_snap:
            hit, canon = _peer_matches_model(raw_p, requested_model)
            if hit:
                if has_hop_header:
                    return {
                        "action": "reject_loop",
                        "status": 508,
                        "reason": f"检测到 X-Strata-Hop，拒绝将 {requested_model} 再次跨机反代至 {view['node_id']}",
                    }
                rewrite = canon if (canon and str(requested_model).strip().lower() != canon.lower()) else ""
                return {
                    "action": "peer",
                    "mode": "explicit",
                    "peer": view,
                    "rewrite_model": rewrite,
                    "reason": f"explicit_model:{canon or requested_model}",
                }

        # 入站已携带 X-Strata-Hop，严禁二次溢出
        if has_hop_header:
            return {"action": "local", "reason": "hop_no_secondary_overflow"}

        def _eligible(view, require_idle=True, require_cooldown=True):
            if not view["online"] or not view["backend_online"]:
                return False, "offline"
            if view["breaker"]["state"] == "Open":
                return False, "breaker_open"
            if require_idle and (not view["is_idle"] or view["queue_length"] > 0):
                return False, "busy"
            if require_cooldown and not view["cooldown_ready"]:
                return False, "dispatch_cooldown"
            if not _family_compatible(local_family, view["model_family"], self.family_policy):
                return False, "family_mismatch"
            if has_images and not view["vision_enabled"]:
                return False, "no_vision"
            redline = view["guard_redline"]
            if redline > 0 and est_tokens > redline:
                return False, "capacity_exceeded"
            return True, "ok"

        # 2) 超长上下文跨机救援（免在本机强剪枝）
        if self.overflow_rescue and local_guard_redline > 0 and est_tokens > local_guard_redline:
            candidates = []
            for _raw_p, view in peers_snap:
                ok, _why = _eligible(view, require_idle=True, require_cooldown=False)
                if ok and view["guard_redline"] >= est_tokens and view["guard_redline"] > local_guard_redline:
                    candidates.append(view)
            if candidates:
                best = max(candidates, key=lambda v: (v["guard_redline"], v["slot_ctx"]))
                return {
                    "action": "peer",
                    "mode": "overflow_rescue",
                    "peer": best,
                    "rewrite_model": best["local_model_id"],
                    "reason": f"overflow_rescue:{est_tokens}>{local_guard_redline}->{best['guard_redline']}",
                }

        # 3) 本机忙碌自动溢出（热长会话留本地保 KV）
        if local_busy:
            if is_hot_session and est_tokens >= self.affinity_hot_tokens:
                return {"action": "local", "reason": "hot_session_affinity"}
            candidates = []
            for _raw_p, view in peers_snap:
                ok, _why = _eligible(view, require_idle=True, require_cooldown=True)
                if ok:
                    candidates.append(view)
            if candidates:
                best = max(candidates, key=lambda v: (v["guard_redline"], v["decode_tps"]))
                return {
                    "action": "peer",
                    "mode": "busy_overflow",
                    "peer": best,
                    "rewrite_model": best["local_model_id"],
                    "reason": f"busy_overflow:est={est_tokens}->{best['node_id']}",
                }

        return {"action": "local", "reason": "local_default"}

    def build_local_status(
        self,
        backend_online=False,
        is_idle=True,
        queue_length=0,
        active_holder=None,
        slot_ctx=0,
        guard_redline=0,
        decode_tps=0.0,
        gpu_status=None,
        active_requests=None,
        waiting_queue=None,
    ):
        meta = self.node_cfg.get("_meta") or {}
        model_cfg = self.node_cfg.get("model") or {}
        eng_cfg = self.node_cfg.get("engine") or {}
        gpu = gpu_status or {}
        git_commit, git_dirty = get_git_info(self.base_dir)
        vs = self.get_version_state()
        vision_en = bool((eng_cfg.get("vision") or {}).get("enabled", False)) or ("--mmproj" in [str(x) for x in (eng_cfg.get("args") or [])])
        eff_ctx = int(slot_ctx or model_cfg.get("max_context") or 0)
        eff_redline = int(guard_redline or calc_context_guard_thresholds(eff_ctx, (self.node_cfg.get("gateway") or {}).get("pruning"))[0])
        return {
            "node_id": self.node_cfg.get("node_id", "local-node"),
            "display_name": self.node_cfg.get("display_name", "Local Node"),
            "node_role": self.node_cfg.get("node_role", "follower"),
            "cluster_id": self.cluster_id if self.mesh_configured else "UNCONFIGURED",
            "cluster_isolated": bool(self.mesh_configured),
            "backend_online": bool(backend_online),
            "is_idle": bool(is_idle),
            "queue_length": int(queue_length or 0),
            "active_holder": active_holder,
            "active_requests": list(active_requests or []),
            "waiting_queue": list(waiting_queue or []),
            "local_model_id": model_cfg.get("local_model_id") or model_cfg.get("name") or "local-model",
            "model_family": meta.get("model_family", "generic_chat"),
            "capability_tags": list(meta.get("capability_tags") or []),
            "slot_ctx": eff_ctx,
            "guard_redline": eff_redline,
            "vision_enabled": vision_en,
            "decode_tps": round(float(decode_tps or 0.0), 1),
            "vram_used_mb": int(gpu.get("vram_used_mb") or 0),
            "vram_total_mb": int(gpu.get("vram_total_mb") or 0),
            "git_commit": git_commit,
            "version": vs["running_version"],
            "disk_version": vs["disk_version"],
            "core_sha256": vs["running_core_sha256"],
            "disk_core_sha256": vs["disk_core_sha256"],
            "pending_restart": vs["pending_restart"],
            "git_dirty": bool(git_dirty),
        }

    def build_mesh_snapshot(self, local_status):
        now = time.monotonic()
        vs = self.get_version_state()
        ls = local_status if isinstance(local_status, dict) else {}
        local_ver = str(ls.get("version") if "version" in ls else vs["running_version"] or "")
        local_sha = str(ls.get("core_sha256") if "core_sha256" in ls else vs["running_core_sha256"] or "")
        local_pending = bool(ls.get("pending_restart") if "pending_restart" in ls else vs["pending_restart"])
        with self._lock:
            peers_out = []
            for p in self._peers:
                v = self._peer_view(p, now, local_version=local_ver, local_sha=local_sha, local_pending=local_pending)
                v.pop("api_key", None)
                v.pop("cluster_secret", None)
                peers_out.append(v)
        has_pending_restart = local_pending or any(bool(p.get("pending_restart")) for p in peers_out if p.get("online"))
        has_drift = any(p["code_sync"] in ("drift", "behind", "ahead", "sha_mismatch", "legacy") for p in peers_out)
        all_synced = (not has_pending_restart) and all(p["code_sync"] in ("synced", "offline") for p in peers_out)
        return {
            "enabled": self.enabled,
            "cluster_configured": self.mesh_configured,
            "cluster_id": self.cluster_id if self.mesh_configured else "UNCONFIGURED",
            "isolation_state": self.isolation_state,
            "family_policy": self.family_policy,
            "overflow_rescue": self.overflow_rescue,
            "affinity_hot_tokens": self.affinity_hot_tokens,
            "all_synced": all_synced,
            "has_drift": has_drift,
            "has_pending_restart": has_pending_restart,
            "local": local_status,
            "peers": peers_out,
        }

    def build_models_payload(self, local_model_id, local_ctx, virtual_profiles=None, vision_enabled=False, backend_online=True, local_family=""):
        """动态 /v1/models 广播：本机与各 peer 的 context_length / max_model_len 均优先采用实时探针值。"""
        now = time.monotonic()
        now_ts = int(time.time())
        data = []

        def _entry(mid, ctx, owned_by="strata-local", status="ok", vis=False, extra=None):
            item = {
                "id": mid,
                "object": "model",
                "created": now_ts,
                "owned_by": owned_by,
                "context_length": int(ctx or 0),
                "max_model_len": int(ctx or 0),
                "meta": {"n_ctx": int(ctx or 0), "context_length": int(ctx or 0), "max_model_len": int(ctx or 0)},
                "status": {"value": status},
                "architecture": {
                    "input_modalities": ["text", "image"] if vis else ["text"],
                    "output_modalities": ["text"],
                },
            }
            if extra:
                item.update(extra)
            return item

        local_extra = {"model_family": local_family} if local_family else None
        data.append(_entry(
            local_model_id,
            local_ctx,
            owned_by=self.node_cfg.get("node_id", "local"),
            status="loaded" if backend_online else "offline",
            vis=vision_enabled,
            extra=local_extra,
        ))
        for vp_name, vp_cfg in (virtual_profiles or {}).items():
            if isinstance(vp_cfg, dict):
                vp_extra = {"profile_label": vp_cfg.get("label", vp_name)}
                if local_family:
                    vp_extra["model_family"] = local_family
                data.append(_entry(
                    vp_name,
                    local_ctx,
                    owned_by="strata-profile",
                    status="loaded" if backend_online else "offline",
                    vis=vision_enabled,
                    extra=vp_extra,
                ))

        with self._lock:
            for p in self._peers:
                v = self._peer_view(p, now)
                ctx = v["slot_ctx"] or int(p.get("fallback_context") or 0)
                st_val = "loaded" if v["backend_online"] else ("online" if v["online"] else "offline")
                seen = set()
                for mid in (v["models"] or ([v["local_model_id"]] if v["local_model_id"] else [])):
                    if mid and mid not in seen:
                        seen.add(mid)
                        data.append(_entry(
                            mid,
                            ctx,
                            owned_by=v["node_id"],
                            status=st_val,
                            vis=v["vision_enabled"],
                            extra={"model_family": v["model_family"], "peer_url": v["url"]},
                        ))
        return {"object": "list", "data": data}
