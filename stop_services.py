# -*- coding: utf-8 -*-
"""安全停止 Strata 统一网关与推理引擎（端口读取自三层配置）"""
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


def _configured_ports():
    try:
        import cluster_mesh as cm
        cfg, _, _ = cm.load_node_config(BASE_DIR)
        net = cfg.get("network") or {}
        return int(net.get("listen_port", 8081)), int(net.get("backend_port", 8083))
    except Exception:
        return 8081, 8083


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
    for proc_name in ("strata-q4-lite.exe", "strata.exe", "strata-vision.exe"):
        subprocess.run(["taskkill", "/F", "/IM", proc_name], capture_output=True, timeout=10)


def stop_all():
    gw_port, eng_port = _configured_ports()
    print(f"[STOP] 正在安全停止统一网关 ({gw_port}) 与推理引擎 ({eng_port})...", flush=True)
    kill_port(gw_port)
    kill_port(eng_port)
    kill_strata_exes()
    time.sleep(0.5)
    print("[STOP] 所有 Strata 服务已停止。", flush=True)


if __name__ == "__main__":
    stop_all()
