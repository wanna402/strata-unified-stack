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


def _engine_pid_file(runtime_dir=None):
    return os.path.join(runtime_dir or os.path.join(BASE_DIR, "runtime"), "engine.pid")


def launcher_pid_file(runtime_dir=None):
    return os.path.join(runtime_dir or os.path.join(BASE_DIR, "runtime"), "launcher.pid")


def launcher_stop_file(runtime_dir=None):
    return os.path.join(runtime_dir or os.path.join(BASE_DIR, "runtime"), "launcher.stop")


def read_launcher_pid(runtime_dir=None):
    path = launcher_pid_file(runtime_dir)
    if not os.path.isfile(path):
        return None
    try:
        import json
        with open(path, "r", encoding="utf-8") as f:
            d = json.load(f)
        if isinstance(d, dict) and int(d.get("pid") or 0) > 0:
            return d
    except Exception:
        pass
    return None


def write_launcher_pid(pid, runtime_dir=None):
    p = int(pid or 0)
    if p <= 0:
        return
    import json
    path = launcher_pid_file(runtime_dir)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    payload = {
        "pid": p,
        "created_at": _process_create_time(p),
        "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    tmp = f"{path}.tmp.{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def clear_launcher_pid(expected_pid=None, runtime_dir=None):
    path = launcher_pid_file(runtime_dir)
    if not os.path.isfile(path):
        return
    if expected_pid is not None:
        rec = read_launcher_pid(runtime_dir)
        if rec and int(rec.get("pid") or 0) != int(expected_pid):
            return
    try:
        os.remove(path)
    except OSError:
        pass


def _pid_alive(pid):
    p = int(pid or 0)
    if p <= 0:
        return False
    try:
        import psutil
        if not psutil.pid_exists(p):
            return False
        try:
            return psutil.Process(p).status() != psutil.STATUS_ZOMBIE
        except Exception:
            return True
    except ImportError:
        pass
    if os.name == "nt":
        try:
            import ctypes
            from ctypes import wintypes
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            k32.OpenProcess.restype = wintypes.HANDLE
            k32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
            k32.GetExitCodeProcess.restype = wintypes.BOOL
            k32.CloseHandle.argtypes = [wintypes.HANDLE]
            h = k32.OpenProcess(0x1000, False, p)
            if not h:
                return False
            code = wintypes.DWORD()
            ok = k32.GetExitCodeProcess(h, ctypes.byref(code))
            k32.CloseHandle(h)
            return bool(ok and code.value == 259)
        except Exception:
            return False
    try:
        os.kill(p, 0)
        return True
    except OSError:
        return False


def find_launcher_pids(base_dir=None, runtime_dir=None):
    """枚举同目录 launcher.py 进程（排除自身），用于停服时先优雅关闭托盘再兜底强杀。"""
    base = os.path.abspath(base_dir or BASE_DIR)
    target = os.path.normcase(os.path.abspath(os.path.join(base, "launcher.py")))
    pids = set()
    try:
        import psutil
        for proc in psutil.process_iter(["pid", "cmdline"]):
            try:
                pid = int(proc.info.get("pid") or 0)
                if pid <= 0 or pid == os.getpid():
                    continue
                cmdline = [str(x) for x in (proc.info.get("cmdline") or []) if x]
                if not cmdline:
                    continue
                matched = False
                for arg in cmdline:
                    s = arg.strip().strip('"').strip("'")
                    if os.path.basename(s.replace("\\", "/")).lower() != "launcher.py":
                        continue
                    norm = os.path.normcase(os.path.abspath(s))
                    if norm == target:
                        matched = True
                        break
                    if not os.path.isabs(s):
                        try:
                            cwd_cmd = os.path.normcase(os.path.abspath(proc.cwd()))
                        except Exception:
                            cwd_cmd = ""
                        if cwd_cmd == os.path.normcase(base):
                            matched = True
                            break
                if matched:
                    pids.add(pid)
            except Exception:
                continue
    except ImportError:
        ps_cmd = (
            "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8; "
            "Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -and $_.CommandLine.ToLower().Contains('launcher.py') } | "
            "ForEach-Object { \"$($_.ProcessId)`t$($_.CommandLine)\" }"
        )
        try:
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            res = subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps_cmd],
                capture_output=True, timeout=15, creationflags=flags,
            )
            out = (res.stdout or b"").decode("utf-8", errors="ignore")
            for line in out.splitlines():
                if "\t" in line:
                    pid_txt, cmd = line.split("\t", 1)
                else:
                    parts = line.strip().split(None, 1)
                    pid_txt, cmd = (parts[0], parts[1]) if len(parts) == 2 else ("", "")
                if not pid_txt.strip().isdigit():
                    continue
                pid = int(pid_txt.strip())
                if pid == os.getpid():
                    continue
                low = os.path.normcase(cmd.replace("/", "\\"))
                if "launcher.py" in low and (os.path.normcase(base).lower() in low or low.rstrip('"').endswith("launcher.py")):
                    pids.add(pid)
        except Exception:
            pass

    rec = read_launcher_pid(runtime_dir)
    if rec:
        rp = int(rec.get("pid") or 0)
        rec_ct = rec.get("created_at")
        if rp > 0 and rp != os.getpid() and _pid_alive(rp):
            stale = False
            if rec_ct is not None:
                cur_ct = _process_create_time(rp)
                if cur_ct is not None and abs(cur_ct - float(rec_ct)) > 1.5:
                    stale = True
            if not stale:
                pids.add(rp)
    pids.discard(os.getpid())
    return pids


def signal_launchers_graceful(timeout_s=5.0, base_dir=None, runtime_dir=None):
    """写入停服信号并等待托盘 launcher 自行 icon.stop() 退出，超时后再强杀残留。"""
    import json
    pids = find_launcher_pids(base_dir=base_dir, runtime_dir=runtime_dir)
    sig_path = launcher_stop_file(runtime_dir)
    if not pids:
        try:
            if os.path.isfile(sig_path):
                os.remove(sig_path)
        except OSError:
            pass
        return set()
    print(f"[STOP] 正在优雅通知托盘启动器退出 pids={sorted(pids)}...", flush=True)
    try:
        os.makedirs(os.path.dirname(sig_path), exist_ok=True)
        tmp = f"{sig_path}.tmp.{os.getpid()}"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"pids": sorted(pids), "requested_at": time.time()}, f)
        os.replace(tmp, sig_path)
        deadline = time.monotonic() + max(0.5, float(timeout_s))
        while time.monotonic() < deadline:
            alive = {p for p in pids if _pid_alive(p)}
            if not alive:
                break
            time.sleep(0.2)
        leftovers = {p for p in pids if _pid_alive(p)}
        for pid in sorted(leftovers):
            print(f"[STOP] 托盘启动器优雅退出超时，强制结束 PID={pid}", flush=True)
            kill_pid_tree(pid)
        if leftovers:
            time.sleep(0.4)
    finally:
        try:
            if os.path.isfile(sig_path):
                os.remove(sig_path)
        except OSError:
            pass
    return pids


def _process_create_time(pid):
    try:
        import psutil
        return round(float(psutil.Process(int(pid)).create_time()), 3)
    except Exception:
        return None


def engine_log_path(port, mode="strata", logs_dir=None, day=None):
    """统一引擎活跃日志文件路径（兼容 strata / basalt / command，按日滚动）。"""
    safe_mode = "".join(ch if ch.isalnum() or ch in "_-" else "_" for ch in str(mode or "strata").strip().lower()) or "engine"
    day_str = str(day or time.strftime("%Y%m%d"))
    return os.path.join(logs_dir or os.path.join(BASE_DIR, "logs"), f"{int(port)}_{safe_mode}_{day_str}.log")


def write_engine_pid(pid, port, runtime_dir=None, log_path=None, log_offset=None, profile_id="", profile_name="", mode=""):
    """原子记录最新拉起的推理引擎 PID（含端口、创建时间与活跃日志位置），便于停服清理与控制台实时跟踪。"""
    p = int(pid or 0)
    if p <= 0:
        return
    path = _engine_pid_file(runtime_dir)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    import json
    payload = {
        "pid": p,
        "port": int(port or 0),
        "created_at": _process_create_time(p),
        "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    if log_path:
        payload["log_path"] = os.path.abspath(str(log_path))
    if log_offset is not None:
        try:
            payload["log_offset"] = max(0, int(log_offset))
        except (TypeError, ValueError):
            pass
    if profile_id:
        payload["profile_id"] = str(profile_id)
    if profile_name:
        payload["profile_name"] = str(profile_name)
    if mode:
        payload["mode"] = str(mode)
    tmp = f"{path}.tmp.{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def read_engine_pid(runtime_dir=None):
    path = _engine_pid_file(runtime_dir)
    if not os.path.isfile(path):
        return None
    try:
        import json
        with open(path, "r", encoding="utf-8") as f:
            d = json.load(f)
        if isinstance(d, dict) and int(d.get("pid") or 0) > 0:
            return d
    except Exception:
        pass
    return None


def clear_engine_pid(expected_pid=None, runtime_dir=None):
    path = _engine_pid_file(runtime_dir)
    if not os.path.isfile(path):
        return
    if expected_pid is not None:
        rec = read_engine_pid(runtime_dir)
        if rec and int(rec.get("pid") or 0) != int(expected_pid):
            return
    try:
        os.remove(path)
    except OSError:
        pass


def kill_pid_tree(pid):
    p = int(pid or 0)
    if p <= 0 or p == os.getpid():
        return False
    if os.name == "nt":
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        res = subprocess.run(["taskkill", "/F", "/T", "/PID", str(p)], capture_output=True, timeout=10, creationflags=flags)
        return res.returncode == 0
    import signal
    try:
        os.kill(p, signal.SIGKILL)
        return True
    except ProcessLookupError:
        return False


def kill_recorded_engine_pid(runtime_dir=None):
    """按 runtime/engine.pid 清理最新拉起的引擎进程树（校验创建时间防 PID 复用误杀）。"""
    rec = read_engine_pid(runtime_dir)
    if not rec:
        return False
    pid = int(rec.get("pid") or 0)
    if pid <= 0 or pid == os.getpid():
        clear_engine_pid(expected_pid=pid, runtime_dir=runtime_dir)
        return False
    rec_ct = rec.get("created_at")
    if rec_ct is not None:
        cur_ct = _process_create_time(pid)
        if cur_ct is None:
            clear_engine_pid(expected_pid=pid, runtime_dir=runtime_dir)
            return False
        if abs(cur_ct - float(rec_ct)) > 1.5:
            clear_engine_pid(expected_pid=pid, runtime_dir=runtime_dir)
            return False
    killed = kill_pid_tree(pid)
    if killed:
        print(f"[STOP] 已结束记录的引擎进程树 PID={pid}", flush=True)
    clear_engine_pid(expected_pid=pid, runtime_dir=runtime_dir)
    return killed


def find_listening_pids(port):
    """解析 netstat -ano 返回监听指定端口的 PID 集合（强制 ASCII 解码避免 PYTHONUTF8=1 下 GBK 输出致 stdout=None）。"""
    pids = set()
    if os.name != "nt":
        return pids
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    res = subprocess.run(["netstat", "-ano"], capture_output=True, text=False, timeout=10, creationflags=flags)
    out = (res.stdout or b"").decode("ascii", errors="ignore")
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 5 and parts[3] == "LISTENING" and parts[1].rsplit(":", 1)[-1] == str(port) and parts[4].isdigit():
            pids.add(int(parts[4]))
    return pids


def kill_port(port):
    try:
        pids = find_listening_pids(port)
    except Exception as e:
        print(f"[STOP] 查询端口 {port} 监听进程失败: {e}", flush=True)
        return
    for pid in sorted(pids):
        if pid != os.getpid():
            kill_pid_tree(pid)
            print(f"[STOP] 已结束端口 {port} 进程 PID={pid}", flush=True)


def kill_strata_exes():
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    for proc_name in ("strata-q4-lite.exe", "strata.exe", "strata-vision.exe", "strata-glimmer.exe", "strata-muse.exe"):
        subprocess.run(["taskkill", "/F", "/IM", proc_name], capture_output=True, timeout=10, creationflags=flags)


def stop_all(signal_launcher=True, launcher_timeout_s=5.0, runtime_dir=None):
    targets = get_stop_targets()
    gw_port = targets["listen_port"]
    eng_port = targets["backend_port"]
    sc_ports = targets["sidecar_ports"]
    if signal_launcher:
        try:
            signal_launchers_graceful(timeout_s=launcher_timeout_s, runtime_dir=runtime_dir)
        except Exception as e:
            print(f"[STOP] 优雅通知托盘启动器失败: {e}", flush=True)
    print(f"[STOP] 正在安全停止统一网关 ({gw_port})、推理引擎 ({eng_port}) 与 {len(sc_ports)} 个侧挂服务...", flush=True)
    kill_port(gw_port)
    for name, sp in sc_ports:
        print(f"[STOP] 正在停止侧挂服务 {name} (:{sp})...", flush=True)
        kill_port(sp)
    kill_port(eng_port)
    kill_recorded_engine_pid(runtime_dir=runtime_dir)
    kill_strata_exes()
    if signal_launcher:
        clear_launcher_pid(runtime_dir=runtime_dir)
    time.sleep(0.5)
    print("[STOP] 所有服务已停止。", flush=True)


if __name__ == "__main__":
    stop_all()
