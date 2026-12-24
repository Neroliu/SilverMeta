#!/usr/bin/env python3
"""从开源项目 mc-ctrl/SilverPalaceWiki (GPL-3.0) 按需同步角色与动机图鉴数据及图标到 SilverMeta。

生成/更新文件：
- char_meta.json         : 增量补充简繁英别名、星级、元素与职业定位（保留既有标准名）
- motive_meta.json       : 72 把动机的标准名、简繁英别名与星级索引
- wiki/characters.json   : 精简纯中文角色图鉴数据（属性、技能、6 阶人格/命座、简介）
- wiki/motives.json      : 精简纯中文动机图鉴数据（基础属性、副属性、精 1~5 特效、背景）
- char/head/<标准名>.webp : 透明背景高清角色大头特写（非圆形黑框）
- char/bust/<标准名>.webp : 透明背景角色半身卡图（用于图鉴详情页）
- motive/icon/<标准名>.webp : 游戏原生雕花方框动机图标（用于抽卡记录与图鉴）
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
CHAR_META_PATH = ROOT / "char_meta.json"
MOTIVE_META_PATH = ROOT / "motive_meta.json"
WIKI_DIR = ROOT / "wiki"
WIKI_CHARS_PATH = WIKI_DIR / "characters.json"
WIKI_MOTIVES_PATH = WIKI_DIR / "motives.json"
CHAR_HEAD_DIR = ROOT / "char" / "head"
CHAR_BUST_DIR = ROOT / "char" / "bust"
MOTIVE_ICON_DIR = ROOT / "motive" / "icon"

WIKI_RAW_BASE = "https://raw.githubusercontent.com/mc-ctrl/SilverPalaceWiki/main"
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

# 已知角色别名映射：Wiki 中男女主分别叫「雾宁」(1001) 与「海基」(1002)，均归入标准名「侦探」
WIKI_CHAR_NAME_OVERRIDES: dict[int, str] = {
    1001: "侦探",
    1002: "侦探",
}

STAT_LABEL_MAP: dict[str, str] = {
    "MAXHP": "生命值",
    "ATK": "攻击力",
    "DEF": "防御力",
    "ATK_CriticalChance": "暴击率",
    "ATK_CriticalDamage": "暴击伤害",
    "EnergyRecharge": "充能效率",
    "ChargingEfficiency": "充能效率",
    "HealingBonus": "治疗加成",
    "ShieldBonus": "护盾强效",
}


def _zh(obj: object) -> str:
    if isinstance(obj, str):
        return obj.strip()
    if isinstance(obj, dict):
        for key in ("zh", "zh-CN", "zh_CN", "zh-Hans", "cn"):
            val = obj.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    return ""


def _clean_rich_text(text: str) -> str:
    cleaned = re.sub(r"<[^>]+>", "", text or "")
    cleaned = cleaned.replace("\r\n", "\n").replace("\r", "\n")
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


def _icon_png_to_webp_url(icon_path: str) -> str:
    cleaned = (icon_path or "").strip()
    if not cleaned:
        return ""
    if not cleaned.startswith("/"):
        cleaned = "/" + cleaned
    if cleaned.lower().endswith(".png"):
        cleaned = cleaned[:-4] + ".webp"
    return f"{WIKI_RAW_BASE}/wiki/public{cleaned}"


def _build_char_lookup(char_meta: dict[str, dict[str, object]]) -> dict[str, str]:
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


def _slugify_key(en_name: str, fallback_id: int, existing: set[str]) -> str:
    slug = re.sub(r"[^a-z0-9]+", "_", (en_name or "").lower()).strip("_")
    cand = slug or f"item_{fallback_id}"
    while cand in existing:
        cand = f"{cand}_{fallback_id}"
    return cand


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _download_one(
    url: str,
    dest: Path,
    *,
    dry_run: bool,
) -> tuple[str, bool, str]:
    if not url:
        return dest.name, False, "empty_url"
    try:
        with httpx.Client(
            timeout=25.0,
            follow_redirects=True,
            headers={"User-Agent": USER_AGENT},
        ) as client:
            resp = client.get(url)
            if resp.status_code != 200 or not resp.content:
                return dest.name, False, f"http_{resp.status_code}"
            data = resp.content
    except httpx.HTTPError as exc:
        return dest.name, False, f"err_{exc}"

    new_hash = hashlib.sha256(data).hexdigest()
    old_hash = _sha256_file(dest) if dest.is_file() else ""
    if new_hash == old_hash:
        return dest.name, False, "unchanged"

    if not dry_run:
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)
    return dest.name, True, f"updated_{len(data) // 1024}KB"


def _extract_char_stats(raw_stats: object) -> list[dict[str, str]]:
    if not isinstance(raw_stats, list):
        return []
    out: list[dict[str, str]] = []
    wanted = ("MAXHP", "ATK", "DEF", "ATK_CriticalChance", "ATK_CriticalDamage", "ChargingEfficiency")
    seen: set[str] = set()
    for item in raw_stats:
        if not isinstance(item, dict):
            continue
        attr = str(item.get("attribute") or "")
        if attr not in wanted or attr in seen:
            continue
        base = item.get("base")
        if base is None:
            continue
        seen.add(attr)
        is_pct = bool(item.get("is_percent")) or str(item.get("format") or "") == "percent"
        if is_pct:
            try:
                val_num = float(base)
                # 部分百分比字段以小数或基点表示，做直观格式化
                if val_num > 100:
                    val_str = f"{val_num / 100:.1f}%"
                elif val_num <= 1.0:
                    val_str = f"{val_num * 100:.1f}%"
                else:
                    val_str = f"{val_num:.1f}%"
            except (TypeError, ValueError):
                val_str = str(base)
        else:
            try:
                val_str = str(round(float(base)))
            except (TypeError, ValueError):
                val_str = str(base)
        out.append({"key": attr, "label": STAT_LABEL_MAP.get(attr, attr), "value": val_str})
    return out


def _extract_skills(raw_skills: object) -> list[dict[str, str]]:
    if not isinstance(raw_skills, list):
        return []
    skills: list[dict[str, str]] = []
    for sk in raw_skills:
        if not isinstance(sk, dict):
            continue
        stype = _zh(sk.get("type_names")) or f"技能 {sk.get('skill_type', '')}"
        sname = _zh(sk.get("name"))
        if not sname:
            continue
        intro = _clean_rich_text(_zh(sk.get("intro")) or _zh(sk.get("brief_intro")))
        brief = _clean_rich_text(_zh(sk.get("brief_intro")))
        skills.append(
            {
                "type": stype,
                "name": sname,
                "brief": brief,
                "intro": intro,
            }
        )
    return skills


def _extract_personas(raw_personas: object) -> list[dict[str, object]]:
    if not isinstance(raw_personas, list):
        return []
    out: list[dict[str, object]] = []
    for p in raw_personas:
        if not isinstance(p, dict):
            continue
        point = p.get("point")
        pname = _zh(p.get("names"))
        desc = _clean_rich_text(_zh(p.get("descriptions")))
        if not pname and not desc:
            continue
        out.append(
            {
                "point": int(point) if isinstance(point, int) else len(out) + 1,
                "name": pname,
                "description": desc,
            }
        )
    out.sort(key=lambda x: int(x["point"]) if isinstance(x["point"], int) else 99)
    return out


def _format_motive_sub_attr(raw_sub: object) -> tuple[str, str]:
    if not isinstance(raw_sub, dict):
        return "", ""
    names = raw_sub.get("Names")
    values = raw_sub.get("Values")
    formats = raw_sub.get("Formats")
    if not isinstance(names, list) or not names or not isinstance(values, list) or not values:
        return "", ""
    label = _zh(names[0])
    val = values[0]
    fmt = formats[0] if isinstance(formats, list) and formats else ""
    try:
        num = float(val)
        if fmt == "percent":
            # SilverPalaceWiki 动机百分比副属性以基点存储（如 1400 = 14%，1600 = 16%）
            if num >= 100:
                num = num / 100.0
            val_str = f"{num:.1f}".rstrip("0").rstrip(".") + "%"
        else:
            val_str = str(round(num))
    except (TypeError, ValueError):
        val_str = str(val)
    return label, val_str


def sync_wiki_assets(*, dry_run: bool = False) -> tuple[int, int]:
    char_meta: dict[str, dict[str, object]] = json.loads(
        CHAR_META_PATH.read_text(encoding="utf-8")
    )
    char_lookup = _build_char_lookup(char_meta)

    with httpx.Client(
        timeout=35.0,
        follow_redirects=True,
        headers={"User-Agent": USER_AGENT},
    ) as client:
        print("[INFO] 正在拉取 SilverPalaceWiki characters.json & motives.json...")
        chars_raw = client.get(f"{WIKI_RAW_BASE}/WikiOutput/characters.json").json()
        motives_raw = client.get(f"{WIKI_RAW_BASE}/WikiOutput/motives.json").json()

    # 构建元素与职业定位映射
    elements_map: dict[int, str] = {}
    for el in chars_raw.get("elements") or []:
        if isinstance(el, dict) and isinstance(el.get("id"), int):
            elements_map[el["id"]] = _zh(el.get("names"))

    identities_map: dict[int, str] = {}
    for ident in chars_raw.get("identities") or []:
        if isinstance(ident, dict) and isinstance(ident.get("id"), int):
            identities_map[ident["id"]] = _zh(ident.get("names"))

    wiki_chars: dict[str, dict[str, object]] = {}
    download_jobs: list[tuple[str, Path]] = []
    seen_char_std: set[str] = set()
    meta_updates = 0

    raw_char_list = chars_raw.get("characters") or []
    # 只处理 id >= 1000 且 id < 10000 的正式角色（过滤 101..108 剧情变体和 15011 皮肤变体）
    playable_chars = [
        ch
        for ch in raw_char_list
        if isinstance(ch, dict)
        and isinstance(ch.get("id"), int)
        and 1000 <= int(ch["id"]) < 10000
    ]
    playable_chars.sort(key=lambda c: int(c["id"]))

    for ch in playable_chars:
        cid = int(ch["id"])
        names_obj = ch.get("names") or {}
        zh_name = _zh(names_obj)
        zhtw_name = str(names_obj.get("zhtw") or "").strip() if isinstance(names_obj, dict) else ""
        en_name = str(names_obj.get("en") or "").strip() if isinstance(names_obj, dict) else ""
        if not zh_name:
            continue

        mapped_name = WIKI_CHAR_NAME_OVERRIDES.get(cid, zh_name)
        key = char_lookup.get(mapped_name.lower()) or char_lookup.get(zh_name.lower())
        if key is None:
            key = _slugify_key(en_name, cid, set(char_meta.keys()))
            char_meta[key] = {
                "name": mapped_name,
                "aliases": [a for a in dict.fromkeys((mapped_name, zh_name, zhtw_name, en_name)) if a],
            }
            char_lookup[mapped_name.lower()] = key
            meta_updates += 1

        entry = char_meta[key]
        std_name = str(entry.get("name") or mapped_name).strip()
        aliases = list(entry.get("aliases", [])) if isinstance(entry.get("aliases"), list) else []
        changed = False
        for extra in (std_name, zh_name, zhtw_name, en_name):
            if extra and extra not in aliases:
                aliases.append(extra)
                changed = True

        rarity = int(ch.get("rarity") or 4)
        element_name = elements_map.get(int(ch.get("element_id") or 0), "")
        identity_name = identities_map.get(int(ch.get("identity_id") or 0), "")

        if entry.get("rarity") != rarity:
            entry["rarity"] = rarity
            changed = True
        if element_name and entry.get("element") != element_name:
            entry["element"] = element_name
            changed = True
        if identity_name and entry.get("identity") != identity_name:
            entry["identity"] = identity_name
            changed = True
        if changed:
            entry["aliases"] = aliases
            meta_updates += 1

        # 男女侦探共享同一标准名「侦探」，优先取 1001（雾宁）作为主图鉴条目
        if std_name in seen_char_std:
            continue
        seen_char_std.add(std_name)

        icons = ch.get("icons") if isinstance(ch.get("icons"), dict) else {}
        head_url = _icon_png_to_webp_url(str(icons.get("head") or ""))
        bust_url = _icon_png_to_webp_url(
            str(icons.get("card_large") or icons.get("card") or "")
        )
        if head_url:
            download_jobs.append((head_url, CHAR_HEAD_DIR / f"{std_name}.webp"))
        if bust_url:
            download_jobs.append((bust_url, CHAR_BUST_DIR / f"{std_name}.webp"))

        bio_obj = ch.get("bio") if isinstance(ch.get("bio"), dict) else {}
        bio_text = _clean_rich_text(_zh(bio_obj.get("identity")))
        title_text = _zh(ch.get("title"))

        wiki_chars[std_name] = {
            "id": cid,
            "key": key,
            "name": std_name,
            "title": title_text,
            "aliases": aliases,
            "rarity": rarity,
            "element": element_name,
            "identity": identity_name,
            "bio": bio_text,
            "stats": _extract_char_stats(ch.get("stats")),
            "skills": _extract_skills(ch.get("skills")),
            "personas": _extract_personas(ch.get("persona")),
            "head_file": f"{std_name}.webp" if head_url else "",
            "bust_file": f"{std_name}.webp" if bust_url else "",
        }

    # 同步全部动机（Motives）
    motive_meta: dict[str, dict[str, object]] = {}
    wiki_motives: dict[str, dict[str, object]] = {}
    seen_motive_names: set[str] = set()

    raw_motives = motives_raw.get("motives") or []
    raw_motives_sorted = sorted(
        [m for m in raw_motives if isinstance(m, dict) and isinstance(m.get("ID"), int)],
        key=lambda m: (-int(m.get("Rare") or 0), int(m["ID"])),
    )

    for m in raw_motives_sorted:
        mid = int(m["ID"])
        name_obj = m.get("Name") if isinstance(m.get("Name"), dict) else {}
        zh_name = _zh(name_obj)
        if not zh_name or zh_name in seen_motive_names:
            continue
        seen_motive_names.add(zh_name)

        zhtw_name = str(name_obj.get("zhtw") or "").strip()
        en_name = str(name_obj.get("en") or "").strip()
        short_alias = zh_name[:-2] if zh_name.endswith("之谜") and len(zh_name) > 3 else ""
        aliases = [a for a in dict.fromkeys((zh_name, short_alias, zhtw_name, en_name)) if a]

        rarity = int(m.get("Rare") or 3)
        identity_name = identities_map.get(int(m.get("Identity") or 0), "")
        mkey = _slugify_key(en_name, mid, set(motive_meta.keys()))

        motive_meta[mkey] = {
            "id": mid,
            "name": zh_name,
            "aliases": aliases,
            "rarity": rarity,
            "identity": identity_name,
        }

        icon_url = _icon_png_to_webp_url(str(m.get("IconPath") or ""))
        if icon_url:
            download_jobs.append((icon_url, MOTIVE_ICON_DIR / f"{zh_name}.webp"))

        base_stats_raw = m.get("BaseStats") if isinstance(m.get("BaseStats"), dict) else {}
        base_stats: list[dict[str, str]] = []
        for skey in ("ATK", "MAXHP", "DEF"):
            if skey in base_stats_raw and base_stats_raw[skey] is not None:
                base_stats.append(
                    {
                        "key": skey,
                        "label": STAT_LABEL_MAP.get(skey, skey),
                        "value": str(round(float(base_stats_raw[skey]))),
                    }
                )

        sub_label, sub_val = _format_motive_sub_attr(m.get("SubAttribute"))

        effects_out: list[dict[str, object]] = []
        eff_name = ""
        for eff in m.get("Effects") or []:
            if not isinstance(eff, dict):
                continue
            rlv = int(eff.get("RefineLevel") or (len(effects_out) + 1))
            if not eff_name:
                eff_name = _zh(eff.get("EffectName"))
            desc = _clean_rich_text(
                _zh(eff.get("EffectDescriptionFilled")) or _zh(eff.get("EffectDescription"))
            )
            if desc:
                effects_out.append({"level": rlv, "description": desc})

        wiki_motives[zh_name] = {
            "id": mid,
            "key": mkey,
            "name": zh_name,
            "aliases": aliases,
            "rarity": rarity,
            "identity": identity_name,
            "description": _clean_rich_text(_zh(m.get("Description"))),
            "base_stats": base_stats,
            "sub_stat_label": sub_label,
            "sub_stat_value": sub_val,
            "effect_name": eff_name,
            "effects": effects_out,
            "icon_file": f"{zh_name}.webp" if icon_url else "",
        }

    # 并发下载图片资源
    images_updated = 0
    failed_downloads: list[str] = []
    with ThreadPoolExecutor(max_workers=8) as pool:
        futures = {
            pool.submit(_download_one, url, dest, dry_run=dry_run): (url, dest)
            for url, dest in download_jobs
        }
        for fut in as_completed(futures):
            fname, updated, status = fut.result()
            if updated:
                images_updated += 1
            elif status.startswith(("http_", "err_")):
                failed_downloads.append(f"{fname}({status})")

    if not dry_run:
        WIKI_DIR.mkdir(parents=True, exist_ok=True)
        CHAR_META_PATH.write_text(
            json.dumps(char_meta, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        MOTIVE_META_PATH.write_text(
            json.dumps(motive_meta, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        WIKI_CHARS_PATH.write_text(
            json.dumps(
                {
                    "source": "https://github.com/mc-ctrl/SilverPalaceWiki",
                    "license": "GPL-3.0",
                    "characters": wiki_chars,
                },
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        WIKI_MOTIVES_PATH.write_text(
            json.dumps(
                {
                    "source": "https://github.com/mc-ctrl/SilverPalaceWiki",
                    "license": "GPL-3.0",
                    "motives": wiki_motives,
                },
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )

    print(
        f"[DONE] Wiki 资源同步完成（dry_run={dry_run}）："
        f"角色图鉴 {len(wiki_chars)} 名，动机图鉴 {len(wiki_motives)} 把，"
        f"角色元数据变更 {meta_updates} 处，图片更新 {images_updated} 张。"
    )
    if failed_downloads:
        print(f"[WARN] 以下 {len(failed_downloads)} 张图片下载未命中: {failed_downloads[:10]}")
    return len(wiki_chars) + len(wiki_motives), images_updated


def main() -> int:
    parser = argparse.ArgumentParser(description="从 SilverPalaceWiki 同步角色/动机图鉴与图标")
    parser.add_argument("--dry-run", action="store_true", help="仅检查不落盘")
    args = parser.parse_args()
    try:
        sync_wiki_assets(dry_run=args.dry_run)
    except (httpx.HTTPError, RuntimeError, OSError, ValueError) as exc:
        print(f"[ERROR] Wiki 资源同步失败: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
