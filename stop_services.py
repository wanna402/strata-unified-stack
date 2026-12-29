# -*- coding: utf-8 -*-
"""安全停止统一网关、推理引擎与所有启用中的 sidecars 侧挂服务（端口读取自三层配置）。"""
import os
import subprocess
import sys
import time

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass


def get_stop_targets(node_cfg=None):
    """返回需要停止的端口目标：{listen_port, backend_port, sidecar_ports: [(name, port), ...]}。"""
    cfg = node_cfg
    if cfg is None:
        try:
            import cluster_mesh as cm
            cfg, _, _ = cm.load_node_config(BASE_DIR)
        except Exception:
            cfg = {}
    net = cfg.get("network") or {}
    sc_ports = []
    for raw in cfg.get("sidecars") or []:
        if not isinstance(raw, dict) or not raw.get("enabled", False):
            continue
        try:
            p = int(raw.get("port") or 0)
        except (TypeError, ValueError):
            p = 0
        if p > 0:
            sc_ports.append((str(raw.get("name") or f"sidecar-{p}"), p))
    return {
        "listen_port": int(net.get("listen_port", 8081)),
        "backend_port": int(net.get("backend_port", 8083)),
        "sidecar_ports": sc_ports,
    }


def kill_port(port):
    pids = set()
    try:
        out = subprocess.run(["netstat", "-ano"], capture_output=True, text=True, timeout=10).stdout
        for line in out.splitlines():
            parts = line.split()
            if len(parts) >= 5 and parts[3] == "LISTENING" and parts[1].endswith(f":{port}"):
                pids.add(parts[4])
    except Exception:
        pass
    for pid in pids:
        if pid != str(os.getpid()):
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)], capture_output=True, timeout=10)
            print(f"[STOP] 已结束端口 {port} 进程 PID={pid}", flush=True)


def kill_strata_exes():
    for proc_name in ("strata-q4-lite.exe", "strata.exe", "strata-vision.exe", "strata-glimmer.exe", "strata-muse.exe"):
        subprocess.run(["taskkill", "/F", "/IM", proc_name], capture_output=True, timeout=10)


def stop_all():
    targets = get_stop_targets()
    gw_port = targets["listen_port"]
    eng_port = targets["backend_port"]
    sc_ports = targets["sidecar_ports"]
    print(f"[STOP] 正在安全停止统一网关 ({gw_port})、推理引擎 ({eng_port}) 与 {len(sc_ports)} 个侧挂服务...", flush=True)
    kill_port(gw_port)
    for name, sp in sc_ports:
        print(f"[STOP] 正在停止侧挂服务 {name} (:{sp})...", flush=True)
        kill_port(sp)
    kill_port(eng_port)
    kill_strata_exes()
    time.sleep(0.5)
    print("[STOP] 所有服务已停止。", flush=True)


if __name__ == "__main__":
    stop_all()
