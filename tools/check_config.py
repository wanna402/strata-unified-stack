# -*- coding: utf-8 -*-
"""校验三层配置合并结果、异构上下文裁剪水位、核心代码指纹，并支持 --init-cluster 一键生成专属隔离标识码。"""
import argparse
import json
import os
import secrets
import shutil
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


def init_cluster_credentials(base_dir=ROOT, force=False):
    """使用 secrets 生成强随机 cluster_id 与 32 字节 cluster_secret 写入 config/node.local.json。"""
    local_path = os.path.join(base_dir, "config", "node.local.json")
    example_path = os.path.join(base_dir, "config", "node.example.json")
    if not os.path.isfile(local_path):
        if os.path.isfile(example_path):
            os.makedirs(os.path.dirname(local_path), exist_ok=True)
            shutil.copy2(example_path, local_path)
        else:
            raise FileNotFoundError("未找到 config/node.local.json 或 config/node.example.json")

    with open(local_path, "r", encoding="utf-8-sig") as f:
        data = json.load(f)
    cl = data.setdefault("cluster", {})
    cur_id = str(cl.get("cluster_id") or "").strip()
    cur_sec = str(cl.get("cluster_secret") or "").strip()

    if cm.is_cluster_configured(cur_id, cur_sec) and not force:
        print(json.dumps({
            "status": "skipped",
            "reason": "cluster_id 与 cluster_secret 已存在（如需覆盖请追加 --force）",
            "file": "config/node.local.json",
            "cluster_id": cur_id,
            "cluster_secret_preview": f"{cur_sec[:6]}***",
        }, ensure_ascii=False, indent=2))
        return 0

    new_id = f"mesh-{secrets.token_hex(4)}"
    new_sec = secrets.token_urlsafe(32)
    cl["cluster_id"] = new_id
    cl["cluster_secret"] = new_sec

    tmp = f"{local_path}.tmp.{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, local_path)

    print(json.dumps({
        "status": "initialized",
        "file": "config/node.local.json",
        "cluster_id": new_id,
        "cluster_secret_preview": f"{new_sec[:6]}***",
        "note": "完整 cluster_secret 已写入 config/node.local.json（已忽略 Git），请同步填入你自己的其他节点。",
    }, ensure_ascii=False, indent=2))
    return 0


def check_version_file(base_dir=ROOT):
    """校验 VERSION 存在、无 BOM、LF 换行且匹配 X.Y.Z。返回 (version, errors)。"""
    path = os.path.join(base_dir, "VERSION")
    errs = []
    if not os.path.isfile(path):
        return "", ["缺少 VERSION 文件"]
    with open(path, "rb") as f:
        raw = f.read()
    has_bom = raw.startswith(b"\xef\xbb\xbf")
    if has_bom:
        errs.append("VERSION 禁止包含 UTF-8 BOM")
    if b"\r" in raw:
        errs.append("VERSION 必须使用 LF 换行")
    try:
        ver = raw.decode("utf-8-sig" if has_bom else "utf-8").strip()
    except UnicodeDecodeError:
        return "", errs + ["VERSION 不是合法 UTF-8 文本"]
    if not cm.VERSION_RE.match(ver):
        errs.append(f"非法 VERSION 格式: {ver!r}（需匹配 X.Y.Z）")
    return ver, errs


def check_version_bump_warning(base_dir=ROOT, disk_version=None):
    """工作区有未提交的核心文件改动且 VERSION 与 HEAD 一致时返回非阻断 warning。"""
    ver = (disk_version if disk_version is not None else cm.read_version(base_dir)).strip()
    if not ver:
        return None
    try:
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        st = subprocess.run(
            ["git", "status", "--porcelain", "--", *cm.CORE_FINGERPRINT_FILES],
            cwd=base_dir, capture_output=True, text=True, timeout=3.0, creationflags=flags,
        )
        if st.returncode != 0 or not st.stdout.strip():
            return None
        changed = []
        for line in st.stdout.splitlines():
            if len(line) > 3:
                rel = line[3:].strip().strip('"')
                if rel and rel not in changed:
                    changed.append(rel)
        hv = subprocess.run(
            ["git", "show", "HEAD:VERSION"],
            cwd=base_dir, capture_output=True, text=True, timeout=3.0, creationflags=flags,
        )
        if hv.returncode != 0:
            return None
        head_ver = hv.stdout.strip()
        if head_ver and head_ver == ver:
            return (
                f"检测到未提交的核心文件改动（{', '.join(changed)}），"
                f"但 VERSION 仍与 HEAD 一致（{ver}）；提交前请运行 python tools/bump_version.py major|minor|patch"
            )
    except Exception:
        return None
    return None


def main():
    ap = argparse.ArgumentParser(description="Strata 配置校验与集群隔离初始化工具")
    ap.add_argument("--init-cluster", action="store_true", help="生成强随机 cluster_id 与 cluster_secret 写入 config/node.local.json")
    ap.add_argument("--force", action="store_true", help="配合 --init-cluster 覆盖已有集群标识码与暗号")
    args = ap.parse_args()

    if args.init_cluster:
        return init_cluster_credentials(ROOT, force=args.force)

    cfg, profile, _doc = cm.load_node_config(ROOT)
    meta = cfg.get("_meta") or {}
    net = cfg.get("network") or {}
    mdl = cfg.get("model") or {}
    gw = cfg.get("gateway") or {}
    pruning = gw.get("pruning") or {}
    cl = cfg.get("cluster") or {}
    cl_ok = cm.is_cluster_configured(cl.get("cluster_id"), cl.get("cluster_secret"))
    sha = cm.compute_core_sha256(ROOT)
    git_c, git_d = cm.get_git_info(ROOT, force=True)

    errors = []
    warnings = list(meta.get("warnings") or [])
    version_str, ver_errs = check_version_file(ROOT)
    errors.extend(ver_errs)
    bump_warn = check_version_bump_warning(ROOT, disk_version=version_str)
    if bump_warn:
        warnings.append(bump_warn)
    if not cfg.get("node_id"):
        errors.append("缺少 node_id")
    if cfg.get("node_role") not in ("maintainer", "follower"):
        errors.append(f"非法 node_role: {cfg.get('node_role')}")
    for pkey in ("listen_port", "backend_port"):
        pv = net.get(pkey)
        if not isinstance(pv, int) or not (1 <= pv <= 65535):
            errors.append(f"非法端口 {pkey}={pv}")

    ctx_checks = {}
    for cap in (65536, 131072, 327680, 524288, int(mdl.get("max_context") or 131072)):
        g_safe, t_safe = cm.calc_context_guard_thresholds(cap, pruning)
        ok = t_safe <= int(g_safe * 0.90)
        ctx_checks[f"{cap // 1024}K"] = {"guard_safe": g_safe, "target_safe": t_safe, "ok": ok}
        if not ok:
            errors.append(f"{cap // 1024}K 水位异常: target={t_safe} > 0.90*guard={int(g_safe * 0.90)}")

    raw_profs = cfg.get("engine_profiles") or cfg.get("models") or []
    prof_summary = []
    for idx, p_item in enumerate(raw_profs):
        if not isinstance(p_item, dict):
            continue
        pid = p_item.get("id") or f"profile-{idx + 1}"
        p_mid = p_item.get("local_model_id") or (p_item.get("model") or {}).get("local_model_id") or mdl.get("local_model_id")
        p_name = p_item.get("name") or (p_item.get("model") or {}).get("name") or mdl.get("name")
        p_ctx = p_item.get("max_context") or (p_item.get("model") or {}).get("max_context") or mdl.get("max_context")
        if not isinstance(p_ctx, int) or p_ctx <= 0:
            errors.append(f"engine_profile[{pid}] 非法 max_context={p_ctx}")
        p_fam, _ = cm.match_model_profile(p_name)
        prof_summary.append({"id": pid, "local_model_id": p_mid, "family": p_fam, "max_context": p_ctx})

    summary = {
        "node_id": cfg.get("node_id"),
        "display_name": cfg.get("display_name"),
        "node_role": cfg.get("node_role"),
        "version": version_str,
        "git_commit": git_c,
        "git_dirty": git_d,
        "core_sha256": sha,
        "sources": meta.get("sources"),
        "warnings": warnings,
        "network": {"listen": f"{net.get('listen_host')}:{net.get('listen_port')}", "backend": f"{net.get('backend_host')}:{net.get('backend_port')}", "backend_timeout_s": net.get("backend_timeout_s")},
        "model": {"name": mdl.get("name"), "local_model_id": mdl.get("local_model_id"), "family": meta.get("model_family"), "max_context": mdl.get("max_context"), "capability_tags": meta.get("capability_tags")},
        "profile_policy": {"preserve_thinking": profile.get("preserve_thinking"), "effort_levels": profile.get("effort_levels"), "agent_tool": (profile.get("auto_spec") or {}).get("agent_tool")},
        "protocol_translate": meta.get("protocol_translate"),
        "loop_breaker": cm.resolve_loop_breaker_config(gw),
        "engine_mode": str((cfg.get("engine") or {}).get("mode") or "strata").lower(),
        "engine_profiles_count": len(raw_profs),
        "engine_profiles": prof_summary,
        "sidecars_enabled": [s.get("name") for s in (cfg.get("sidecars") or []) if isinstance(s, dict) and s.get("enabled")],
        "plugins": cfg.get("plugins"),
        "pruning": pruning,
        "ctx_thresholds": ctx_checks,
        "cluster_isolation": {
            "configured": cl_ok,
            "cluster_id": str(cl.get("cluster_id") or "") if cl_ok else "UNCONFIGURED",
            "secret_status": "configured(redacted)" if cl_ok else "unconfigured_isolated",
        },
        "peers": [{"node_id": p.get("node_id"), "url": p.get("url"), "models": p.get("models")} for p in (cl.get("peers") or []) if isinstance(p, dict)],
        "errors": errors,
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
