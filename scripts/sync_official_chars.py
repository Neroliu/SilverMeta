#!/usr/bin/env python3
"""从《白银之城》官网角色介绍页动态拉取角色名称与头像，增量更新 char_meta.json 与 char/avatar/。

特点：
1. 不硬编码 Nuxt/Vite 构建 hash，每次从 /zh-cn/roles HTML 动态沿 chunk 依赖链发现角色数据与 PC 头像资源。
2. 保留 char_meta.json 既有标准名与别名（例如「厄什栗」兼容「灰姑娘」、「馨西亚二世」兼容「馨西亚」），
   仅追加官网称号别名（如「红蔷薇·舞者」）及官网新增角色（如「绊生」）。
3. 增量下载头像到 char/avatar/<标准名>.png，仅在内容变化时覆盖，适合每天 GitHub Actions 定时运行。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from collections import deque
from dataclasses import dataclass
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
CHAR_META_PATH = ROOT / "char_meta.json"
AVATAR_DIR = ROOT / "char" / "avatar"
SYNC_STATE_PATH = ROOT / "sync_state.json"

OFFICIAL_BASE = "https://www.silverpalace.cn"
OFFICIAL_ROLES_URL = f"{OFFICIAL_BASE}/zh-cn/roles"
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


@dataclass(frozen=True)
class OfficialRole:
    role_id: int
    raw_name: str
    short_name: str
    avatar_key: str
    avatar_url: str


def split_official_name(raw_name: str) -> tuple[str, str]:
    """拆解官网角色名：如「红蔷薇·舞者」-> (短名='红蔷薇', 全名='红蔷薇·舞者')。"""
    cleaned = raw_name.strip()
    if "·" in cleaned:
        short = cleaned.split("·", 1)[0].strip()
        return (short or cleaned), cleaned
    return cleaned, cleaned


def _extract_js_refs(js_text: str) -> list[str]:
    return list(
        dict.fromkeys(
            re.findall(r'(?:from|import\()\s*["\']\./([^"\']+\.js)["\']', js_text)
        )
    )


def _extract_avatar_urls_from_chunk(js_text: str) -> dict[str, str]:
    mapping: dict[str, str] = {}
    for m in re.finditer(
        r'new URL\("(char_avatar_(\d+)\.[^"]+\.(?:png|webp|jpg))",import\.meta\.url\)',
        js_text,
    ):
        hashed_name = m.group(1)
        idx = m.group(2)
        mapping[f"char_avatar_{idx}.png"] = f"{OFFICIAL_BASE}/_nuxt/{hashed_name}"
    if mapping:
        return mapping

    # 兜底：部分构建模式直接输出 "/_nuxt/char_avatar_N.<hash>.png"
    for m in re.finditer(
        r'["\'](/_nuxt/(char_avatar_(\d+)\.[^"\']+\.(?:png|webp|jpg)))["\']',
        js_text,
    ):
        idx = m.group(3)
        mapping[f"char_avatar_{idx}.png"] = f"{OFFICIAL_BASE}{m.group(1)}"
    return mapping


def _find_pc_asset_chunk(data_js: str, asset_chunks: dict[str, str]) -> str | None:
    """识别 assets_pc 对应的 chunk（高分辨率头像优先于移动端小图）。"""
    pc_var_match = re.search(
        r'"\.\./assets_pc/chars/char_avatar_\d+\.png"\s*:\s*([A-Za-z0-9_$]+)',
        data_js,
    )
    if pc_var_match:
        var_name = re.escape(pc_var_match.group(1))
        for m in re.finditer(
            r'import\{([^}]+)\}from"\./([^"]+\.js)"',
            data_js,
        ):
            imports_block, chunk_name = m.group(1), m.group(2)
            if chunk_name not in asset_chunks:
                continue
            if re.search(rf'(?:\bas\s+{var_name}\b|\b{var_name}\b)', imports_block):
                return chunk_name
    return next(iter(asset_chunks), None)


def fetch_official_roles(client: httpx.Client) -> list[OfficialRole]:
    html_resp = client.get(OFFICIAL_ROLES_URL)
    html_resp.raise_for_status()
    html = html_resp.text

    entry_scripts = list(
        dict.fromkeys(
            m
            for m in re.findall(r'(/_nuxt/[A-Za-z0-9_.-]+\.js)', html)
            if "-legacy" not in m
        )
    )
    if not entry_scripts:
        raise RuntimeError("未在官网 /zh-cn/roles 页面中找到任何 Nuxt 模块脚本")

    route_chunk: str | None = None
    entry_basenames = {s.rsplit("/", 1)[-1] for s in entry_scripts}
    for script_path in entry_scripts:
        js = client.get(f"{OFFICIAL_BASE}{script_path}").text
        m = re.search(
            r'path:"/zh-cn/roles".{0,240}?import\("\./([^"]+\.js)"\)',
            js,
        )
        if m:
            route_chunk = m.group(1)
            break

    if not route_chunk:
        raise RuntimeError("未在 Nuxt 入口脚本中定位到 /zh-cn/roles 路由 chunk")

    visited: set[str] = set()
    queue: deque[tuple[str, int]] = deque([(route_chunk, 0)])
    data_js = ""
    asset_chunks: dict[str, str] = {}

    while queue:
        chunk, depth = queue.popleft()
        if chunk in visited or depth > 3:
            continue
        visited.add(chunk)
        resp = client.get(f"{OFFICIAL_BASE}/_nuxt/{chunk}")
        if resp.status_code != 200:
            continue
        js = resp.text

        if "char_avatar_" in js:
            if "name:" in js and "avatar:" in js and not data_js:
                data_js = js
            elif "new URL(" in js or "/_nuxt/char_avatar_" in js:
                asset_chunks[chunk] = js

        if depth < 3:
            for ref in _extract_js_refs(js):
                if ref not in visited and ref not in entry_basenames:
                    queue.append((ref, depth + 1))

    if not data_js:
        raise RuntimeError("未能发现官网角色数据 chunk")

    chosen_chunk = _find_pc_asset_chunk(data_js, asset_chunks)
    avatar_map: dict[str, str] = {}
    if chosen_chunk and chosen_chunk in asset_chunks:
        avatar_map.update(_extract_avatar_urls_from_chunk(asset_chunks[chosen_chunk]))
    for chunk_name, chunk_js in asset_chunks.items():
        if chunk_name == chosen_chunk:
            continue
        for k, v in _extract_avatar_urls_from_chunk(chunk_js).items():
            avatar_map.setdefault(k, v)

    roles: list[OfficialRole] = []
    seen_ids: set[int] = set()
    for m in re.finditer(
        r'id:(\d+),name:"([^"]+)"[\s\S]{0,650}?avatar:[^(]+\("([^"]+)"\)',
        data_js,
    ):
        role_id = int(m.group(1))
        if role_id in seen_ids:
            continue
        seen_ids.add(role_id)
        raw_name = m.group(2).strip()
        avatar_key = m.group(3).strip()
        short_name, _ = split_official_name(raw_name)
        avatar_url = avatar_map.get(avatar_key, "")
        roles.append(
            OfficialRole(
                role_id=role_id,
                raw_name=raw_name,
                short_name=short_name,
                avatar_key=avatar_key,
                avatar_url=avatar_url,
            )
        )

    if not roles:
        raise RuntimeError("官网角色数据 chunk 解析结果为空")
    return sorted(roles, key=lambda r: r.role_id)


def _build_lookup(char_meta: dict[str, dict[str, object]]) -> dict[str, str]:
    lookup: dict[str, str] = {}
    for key, entry in char_meta.items():
        name = str(entry.get("name", "")).strip()
        if name:
            lookup[name.lower()] = key
        aliases = entry.get("aliases")
        if isinstance(aliases, list):
            for alias in aliases:
                s = str(alias).strip()
                if s:
                    lookup.setdefault(s.lower(), key)
    return lookup


def _make_new_char_key(short_name: str, role_id: int, existing_keys: set[str]) -> str:
    slug = re.sub(r"[^a-z0-9]+", "_", short_name.lower()).strip("_")
    candidate = slug if slug else f"official_{role_id}"
    while candidate in existing_keys:
        candidate = f"{candidate}_{role_id}"
    return candidate


def _file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def sync_official_chars(*, dry_run: bool = False) -> tuple[int, int]:
    """同步官网角色元数据与头像，返回 (新增/更新元数据条数, 新增/更新头像数)。"""
    char_meta: dict[str, dict[str, object]] = json.loads(
        CHAR_META_PATH.read_text(encoding="utf-8")
    )
    lookup = _build_lookup(char_meta)

    headers = {
        "User-Agent": USER_AGENT,
        "Referer": f"{OFFICIAL_BASE}/",
    }
    meta_changes = 0
    avatar_changes = 0

    with httpx.Client(timeout=20.0, follow_redirects=True, headers=headers) as client:
        roles = fetch_official_roles(client)
        print(f"[INFO] 从官网解析到 {len(roles)} 条角色记录")

        # 同名角色（如男女侦探 id=1/2）默认以首个条目作为主头像
        handled_std_names: set[str] = set()

        for role in roles:
            key = lookup.get(role.short_name.lower()) or lookup.get(role.raw_name.lower())
            if key is None:
                key = _make_new_char_key(role.short_name, role.role_id, set(char_meta.keys()))
                aliases = [role.short_name]
                if role.raw_name != role.short_name:
                    aliases.append(role.raw_name)
                char_meta[key] = {
                    "name": role.short_name,
                    "aliases": aliases,
                    "official_id": role.role_id,
                    "official_name": role.raw_name,
                }
                lookup[role.short_name.lower()] = key
                lookup[role.raw_name.lower()] = key
                meta_changes += 1
                print(f"[NEW CHAR] {key}: {role.short_name} (官网: {role.raw_name})")
            else:
                entry = char_meta[key]
                aliases = list(entry.get("aliases", [])) if isinstance(entry.get("aliases"), list) else []
                changed_entry = False
                for extra in (role.short_name, role.raw_name):
                    if extra and extra not in aliases:
                        aliases.append(extra)
                        changed_entry = True
                if entry.get("official_id") is None:
                    entry["official_id"] = role.role_id
                    changed_entry = True
                if entry.get("official_name") != role.raw_name and str(entry.get("name", "")) not in handled_std_names:
                    entry["official_name"] = role.raw_name
                    changed_entry = True
                if changed_entry:
                    entry["aliases"] = aliases
                    meta_changes += 1
                    print(f"[UPDATE META] {key} ({entry.get('name')}): +{role.raw_name}")

            std_name = str(char_meta[key]["name"]).strip()
            if std_name in handled_std_names:
                continue
            handled_std_names.add(std_name)

            if not role.avatar_url:
                print(f"[WARN] 未找到 {std_name} 的头像 URL ({role.avatar_key})")
                continue

            avatar_path = AVATAR_DIR / f"{std_name}.png"
            resp = client.get(role.avatar_url)
            if resp.status_code != 200 or not resp.content:
                print(f"[WARN] 下载头像失败 {std_name}: HTTP {resp.status_code}")
                continue

            new_hash = hashlib.sha256(resp.content).hexdigest()
            old_hash = _file_sha256(avatar_path) if avatar_path.is_file() else ""
            if new_hash == old_hash:
                continue

            avatar_changes += 1
            print(f"[AVATAR] {std_name}.png ({len(resp.content) // 1024} KB) <- {role.avatar_url}")
            if not dry_run:
                AVATAR_DIR.mkdir(parents=True, exist_ok=True)
                avatar_path.write_bytes(resp.content)

    if not dry_run and meta_changes > 0:
        CHAR_META_PATH.write_text(
            json.dumps(char_meta, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

    print(
        f"[DONE] 官网角色同步完成（dry_run={dry_run}）："
        f"元数据变更 {meta_changes} 处，头像更新 {avatar_changes} 个。"
    )
    return meta_changes, avatar_changes


def main() -> int:
    parser = argparse.ArgumentParser(description="同步白银之城官网角色名与头像")
    parser.add_argument("--dry-run", action="store_true", help="仅检查不落盘")
    args = parser.parse_args()
    try:
        sync_official_chars(dry_run=args.dry_run)
    except (httpx.HTTPError, RuntimeError, OSError, ValueError) as exc:
        print(f"[ERROR] 官网角色同步失败: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
