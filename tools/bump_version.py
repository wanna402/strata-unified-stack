# -*- coding: utf-8 -*-
"""三段式版本号推进工具（主.模型.小修 / Major.Minor.Patch）。

用法：
  python tools/bump_version.py major|minor|patch [--dry-run] [--note "简述"]
"""
import argparse
import os
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import cluster_mesh as cm

if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass


def _read_strict_version(base_dir):
    path = os.path.join(base_dir, "VERSION")
    if not os.path.isfile(path):
        raise FileNotFoundError(f"未找到 VERSION 文件: {path}")
    with open(path, "rb") as f:
        raw = f.read()
    if raw.startswith(b"\xef\xbb\xbf"):
        raise ValueError("VERSION 禁止包含 UTF-8 BOM")
    ver = raw.decode("utf-8").strip()
    tup = cm.parse_version_tuple(ver)
    if tup is None:
        raise ValueError(f"非法 VERSION 格式: {ver!r}（必须为 X.Y.Z）")
    return ver, tup


def compute_next_version(current_tuple, part):
    major, minor, patch = current_tuple
    if part == "major":
        return f"{major + 1}.0.0"
    if part == "minor":
        return f"{major}.{minor + 1}.0"
    if part == "patch":
        return f"{major}.{minor}.{patch + 1}"
    raise ValueError(f"未知升位类型: {part!r}（仅支持 major|minor|patch）")


def _atomic_write_bytes(path, data):
    tmp = f"{path}.tmp.{os.getpid()}"
    with open(tmp, "wb") as f:
        f.write(data)
    os.replace(tmp, path)


def bump_version(part, base_dir=ROOT, dry_run=False, note="", today=None):
    old_ver, old_tup = _read_strict_version(base_dir)
    new_ver = compute_next_version(old_tup, part)
    note_clean = " ".join(str(note or "").splitlines()).strip()
    date_str = today or time.strftime("%Y-%m-%d")
    changelog_line = f"{date_str} v{new_ver} - {note_clean}" if note_clean else ""

    if not dry_run:
        _atomic_write_bytes(os.path.join(base_dir, "VERSION"), f"{new_ver}\n".encode("utf-8"))
        if changelog_line:
            cl_path = os.path.join(base_dir, "CHANGELOG.md")
            if os.path.isfile(cl_path):
                with open(cl_path, "rb") as f:
                    existing = f.read().replace(b"\r\n", b"\n")
                if existing and not existing.endswith(b"\n"):
                    existing += b"\n"
                updated = existing + f"{changelog_line}\n".encode("utf-8")
            else:
                updated = f"# CHANGELOG\n\n{changelog_line}\n".encode("utf-8")
            _atomic_write_bytes(cl_path, updated)

    return {
        "part": part,
        "old_version": old_ver,
        "new_version": new_ver,
        "dry_run": bool(dry_run),
        "changelog_line": changelog_line,
    }


def main(argv=None):
    ap = argparse.ArgumentParser(description="Strata 三段式版本号推进工具 (major|minor|patch)")
    ap.add_argument("part", choices=("major", "minor", "patch"), help="major=大改动, minor=模型卡接入, patch=小修")
    ap.add_argument("--dry-run", action="store_true", help="仅预览新版本号与 CHANGELOG 条目，不写入文件")
    ap.add_argument("--note", default="", help="可选：追加一行记录到 CHANGELOG.md")
    args = ap.parse_args(argv)

    try:
        res = bump_version(args.part, base_dir=ROOT, dry_run=args.dry_run, note=args.note)
    except Exception as e:
        print(f"[BUMP] ERROR: {e}", file=sys.stderr)
        return 1

    prefix = "[DRY-RUN] " if res["dry_run"] else "[BUMP] "
    print(f"{prefix}VERSION: {res['old_version']} -> {res['new_version']} ({res['part']})")
    if res["changelog_line"]:
        action = "将追加" if res["dry_run"] else "已追加"
        print(f"{prefix}CHANGELOG {action}: {res['changelog_line']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
