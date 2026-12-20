#!/usr/bin/env python3
"""校验 SilverMeta 仓库的元数据与攻略图片命名规范。"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CHAR_META_PATH = ROOT / "char_meta.json"
GUIDE_META_PATH = ROOT / "guide_meta.json"
GUIDE_DIR = ROOT / "guide"
AVATAR_DIR = ROOT / "char" / "avatar"
IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp"}


def main() -> int:
    errors: list[str] = []
    warnings: list[str] = []

    char_meta = json.loads(CHAR_META_PATH.read_text(encoding="utf-8"))
    guide_meta = json.loads(GUIDE_META_PATH.read_text(encoding="utf-8"))

    canonical_names: set[str] = set()
    for char_id, entry in char_meta.items():
        name = entry.get("name", "").strip()
        if not name:
            errors.append(f"char_meta.json: {char_id} 缺少 name")
            continue
        if name in canonical_names:
            errors.append(f"char_meta.json: 重复的标准名 {name}")
        canonical_names.add(name)

    special_names = set(guide_meta.get("special_guides", {}).keys())
    valid_stems = canonical_names | special_names

    known_dirs = {p["dir"] for p in guide_meta.get("providers", [])}
    if GUIDE_DIR.is_dir():
        for provider_dir in sorted(GUIDE_DIR.iterdir()):
            if not provider_dir.is_dir():
                continue
            if provider_dir.name not in known_dirs:
                warnings.append(
                    f"guide/{provider_dir.name} 未在 guide_meta.json 中登记（插件仍可动态识别）"
                )
            for file in sorted(provider_dir.iterdir()):
                if not file.is_file() or file.name.startswith("."):
                    continue
                if file.suffix.lower() not in IMAGE_EXTS:
                    warnings.append(f"忽略非图片文件: {file.relative_to(ROOT)}")
                    continue
                stem = re.sub(r"-\d+$", "", file.stem)
                if stem not in valid_stems:
                    errors.append(
                        f"攻略图命名未命中任何标准角色名或专题名: {file.relative_to(ROOT)} (解析名={stem})"
                    )

    if AVATAR_DIR.is_dir():
        for file in sorted(AVATAR_DIR.iterdir()):
            if not file.is_file() or file.name.startswith("."):
                continue
            if file.suffix.lower() not in IMAGE_EXTS:
                warnings.append(f"忽略非图片头像文件: {file.relative_to(ROOT)}")
                continue
            if file.stem not in canonical_names:
                errors.append(
                    f"角色头像命名未命中任何标准角色名: {file.relative_to(ROOT)} (解析名={file.stem})"
                )

    for w in warnings:
        print(f"[WARN] {w}")
    for e in errors:
        print(f"[ERROR] {e}", file=sys.stderr)

    if errors:
        return 1
    print(f"[OK] 校验通过：{len(canonical_names)} 个角色，{len(known_dirs)} 个已登记提供方。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
