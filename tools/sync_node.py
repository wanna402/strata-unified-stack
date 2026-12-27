# -*- coding: utf-8 -*-
"""从节点一键安全同步工具：洁净检查 -> git pull --ff-only -> py_compile -> check_config -> 打印指纹。"""
import os
import py_compile
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import cluster_mesh as cm

if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass


def _run(cmd):
    return subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True)


def main():
    print("[SYNC] 1/4 检查 Git 工作区洁净度...", flush=True)
    st = _run(["git", "status", "--porcelain"])
    if st.returncode != 0:
        print(f"[SYNC] ERROR: git status 失败: {st.stderr.strip()}", flush=True)
        return 1
    if st.stdout.strip():
        print("[SYNC] ERROR: 工作区存在未提交改动，拒绝自动同步（请先清理或回主建仓机处理）：", flush=True)
        print(st.stdout.strip(), flush=True)
        return 1

    print("[SYNC] 2/4 拉取远端更新 (git pull --ff-only)...", flush=True)
    pl = _run(["git", "pull", "--ff-only"])
    if pl.returncode != 0:
        print(f"[SYNC] ERROR: git pull --ff-only 失败: {pl.stderr.strip() or pl.stdout.strip()}", flush=True)
        return 1
    print(pl.stdout.strip() or "Already up to date.", flush=True)

    print("[SYNC] 3/4 编译校验全部核心 Python 文件...", flush=True)
    py_targets = [
        "gateway.py", "dashboard.py", "cluster_mesh.py",
        "launcher.py", "stop_services.py",
        os.path.join("tools", "check_config.py"), os.path.join("tools", "sync_node.py"),
    ]
    for rel in py_targets:
        fp = os.path.join(ROOT, rel)
        if os.path.isfile(fp):
            py_compile.compile(fp, doraise=True)
    print(f"[SYNC] py_compile PASS ({len(py_targets)} files)", flush=True)

    print("[SYNC] 4/4 运行配置校验 (tools/check_config.py)...", flush=True)
    chk = subprocess.run([sys.executable, os.path.join(ROOT, "tools", "check_config.py")], cwd=ROOT)
    if chk.returncode != 0:
        print("[SYNC] ERROR: 配置校验失败！", flush=True)
        return chk.returncode

    commit, dirty = cm.get_git_info(ROOT, force=True)
    sha = cm.compute_core_sha256(ROOT)
    print(f"[SYNC] OK git_commit={commit} dirty={dirty} core_sha256={sha}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
