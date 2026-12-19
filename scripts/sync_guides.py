#!/usr/bin/env python3
"""每日定时拉取《白银之城》角色攻略图的自动化脚本。

支持两类来源（均配置在仓库根目录 sources.json）：
1. bilibili_opus：通过 B 站图文动态/专栏接口（spi + WBI 签名，可选 BILI_COOKIE）
   按 UP 主 UID 扫描包含「白银之城」关键词的新图文攻略，自动映射到国服标准角色名或专题名并下载。
2. direct_urls：人工登记的直链图片列表，按 SHA-256 增量检测更新。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import time
import urllib.parse
from datetime import UTC, datetime
from io import BytesIO
from pathlib import Path
from typing import Any, Self

import httpx
from PIL import Image

ROOT = Path(__file__).resolve().parent.parent
CHAR_META_PATH = ROOT / "char_meta.json"
GUIDE_META_PATH = ROOT / "guide_meta.json"
SOURCES_PATH = ROOT / "sources.json"
STATE_PATH = ROOT / "sync_state.json"
GUIDE_DIR = ROOT / "guide"

DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

MIXIN_KEY_ENC_TAB = [
    46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35,
    27, 43, 5, 49, 33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13,
    37, 48, 7, 16, 24, 55, 40, 61, 26, 17, 0, 1, 60, 51, 30, 4,
    22, 25, 54, 21, 56, 59, 6, 63, 57, 62, 11, 36, 20, 34, 44, 52,
]

_NON_WORD_FILTER = re.compile(r"[!'()*]")


def _load_json(path: Path, default: Any) -> Any:
    if not path.is_file():
        return default
    return json.loads(path.read_text(encoding="utf-8"))


def _save_json(path: Path, data: Any) -> None:
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _build_target_matchers() -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
    """构建 (匹配词, 国服标准名) 列表，按匹配词长度降序排列避免短词误命中。"""
    char_meta: dict[str, dict[str, Any]] = _load_json(CHAR_META_PATH, {})
    guide_meta: dict[str, Any] = _load_json(GUIDE_META_PATH, {})

    char_pairs: list[tuple[str, str]] = []
    for entry in char_meta.values():
        std_name = str(entry.get("name", "")).strip()
        if not std_name:
            continue
        aliases = [std_name, *(str(a).strip() for a in entry.get("aliases", []) if str(a).strip())]
        for alias in dict.fromkeys(aliases):
            # 过短的纯英文缩写容易误匹配，要求中文>=2或英文>=3
            if alias.isascii() and len(alias) < 3:
                continue
            if len(alias) < 2:
                continue
            char_pairs.append((alias, std_name))

    special_pairs: list[tuple[str, str]] = []
    for stem, aliases in (guide_meta.get("special_guides") or {}).items():
        all_tokens = [stem, *(str(a).strip() for a in (aliases or []) if str(a).strip())]
        for token in dict.fromkeys(all_tokens):
            if len(token) >= 2:
                special_pairs.append((token, stem))

    char_pairs.sort(key=lambda x: -len(x[0]))
    special_pairs.sort(key=lambda x: -len(x[0]))
    return char_pairs, special_pairs


def resolve_guide_target(
    title: str,
    body: str,
    char_pairs: list[tuple[str, str]],
    special_pairs: list[tuple[str, str]],
) -> str | None:
    """从动态标题/正文中识别唯一目标（优先专题榜关键词，其次单角色攻略）。"""
    title_l = title.lower()
    body_l = body.lower()

    # 1. 标题明确命中的专题榜单优先（如「全角色强度榜」「开荒配队榜」）
    for token, stem in special_pairs:
        if token.lower() in title_l:
            return stem

    # 2. 标题中命中单一角色时直接归属该角色
    title_chars: set[str] = set()
    for alias, std_name in char_pairs:
        if alias.lower() in title_l:
            title_chars.add(std_name)
    if len(title_chars) == 1:
        return next(iter(title_chars))

    # 3. 标题未命中时再看正文（避免多角色汇总贴误标为单角色）
    if not title_chars:
        for token, stem in special_pairs:
            if token.lower() in body_l:
                return stem
        body_chars: set[str] = set()
        for alias, std_name in char_pairs:
            if alias.lower() in body_l:
                body_chars.add(std_name)
        if len(body_chars) == 1:
            return next(iter(body_chars))

    return None


def _normalize_image_url(url: str) -> str:
    url = url.strip()
    if url.startswith("//"):
        return "https:" + url
    if url.startswith("http://"):
        return "https://" + url[len("http://") :]
    return url


def _convert_to_jpg_bytes(raw: bytes) -> bytes:
    with Image.open(BytesIO(raw)) as img:
        if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
            rgba = img.convert("RGBA")
            bg = Image.new("RGB", rgba.size, (18, 22, 32))
            bg.paste(rgba, mask=rgba.split()[3])
            rgb = bg
        elif img.mode != "RGB":
            rgb = img.convert("RGB")
        else:
            rgb = img
        buf = BytesIO()
        rgb.save(buf, format="JPEG", quality=92, optimize=True)
        return buf.getvalue()


def _write_guide_pages(
    provider_dir: Path,
    target_name: str,
    images: list[bytes],
    *,
    dry_run: bool,
) -> list[str]:
    """按 SilverUID 命名规范落盘：<标准名>.jpg、<标准名>-1.jpg ... 并清理多余旧分页。"""
    written_names: list[str] = []
    if not dry_run:
        provider_dir.mkdir(parents=True, exist_ok=True)

    for idx, img_bytes in enumerate(images):
        jpg_bytes = _convert_to_jpg_bytes(img_bytes)
        filename = f"{target_name}.jpg" if idx == 0 else f"{target_name}-{idx}.jpg"
        written_names.append(filename)
        if dry_run:
            continue
        dest = provider_dir / filename
        if dest.is_file() and dest.read_bytes() == jpg_bytes:
            continue
        dest.write_bytes(jpg_bytes)

    # 清理同名不同后缀或多余序号的旧图
    if not dry_run and provider_dir.is_dir():
        pattern = re.compile(rf"^{re.escape(target_name)}(?:-\d+)?\.[^.]+$", re.IGNORECASE)
        keep = {n.lower() for n in written_names}
        for existing in provider_dir.iterdir():
            if existing.is_file() and pattern.match(existing.name) and existing.name.lower() not in keep:
                existing.unlink(missing_ok=True)

    return written_names


class BilibiliClient:
    """轻量 B 站 WBI + spi 客户端（无需登录，亦支持通过 BILI_COOKIE 增强稳定性）。"""

    def __init__(self, cookie: str = "", timeout: float = 15.0):
        headers = {
            "User-Agent": DEFAULT_UA,
            "Referer": "https://www.bilibili.com/",
        }
        if cookie.strip():
            headers["Cookie"] = cookie.strip()
        self._client = httpx.Client(headers=headers, timeout=timeout, follow_redirects=True)
        self._mixin_key: str = ""

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def init_session(self) -> None:
        if "Cookie" not in self._client.headers:
            spi = self._client.get("https://api.bilibili.com/x/frontend/finger/spi").json()
            data = spi.get("data") or {}
            if data.get("b_3"):
                self._client.cookies.set("buvid3", str(data["b_3"]), domain=".bilibili.com")
            if data.get("b_4"):
                self._client.cookies.set("buvid4", str(data["b_4"]), domain=".bilibili.com")

        nav = self._client.get("https://api.bilibili.com/x/web-interface/nav").json()
        wbi_img = (nav.get("data") or {}).get("wbi_img") or {}
        img_url = str(wbi_img.get("img_url") or "")
        sub_url = str(wbi_img.get("sub_url") or "")
        if not img_url or not sub_url:
            raise RuntimeError(f"无法获取 B 站 WBI 密钥: code={nav.get('code')} msg={nav.get('message')}")
        img_key = img_url.rsplit("/", 1)[-1].split(".")[0]
        sub_key = sub_url.rsplit("/", 1)[-1].split(".")[0]
        raw = img_key + sub_key
        self._mixin_key = "".join(raw[i] for i in MIXIN_KEY_ENC_TAB)[:32]

    def _sign_params(self, params: dict[str, str]) -> dict[str, str]:
        signed = {
            k: _NON_WORD_FILTER.sub("", str(v))
            for k, v in params.items()
        }
        signed["wts"] = str(int(time.time()))
        query = urllib.parse.urlencode(sorted(signed.items()))
        signed["w_rid"] = hashlib.md5((query + self._mixin_key).encode("utf-8")).hexdigest()
        return signed

    def get_opus_feed(self, mid: int, page: int = 1) -> tuple[list[dict[str, Any]], bool]:
        params = self._sign_params({"host_mid": str(mid), "page": str(page), "type": "all"})
        resp = self._client.get(
            "https://api.bilibili.com/x/polymer/web-dynamic/v1/opus/feed/space",
            params=params,
        )
        resp.raise_for_status()
        payload = resp.json()
        if payload.get("code") != 0:
            raise RuntimeError(f"opus feed 失败 (mid={mid}): code={payload.get('code')} msg={payload.get('message')}")
        data = payload.get("data") or {}
        return list(data.get("items") or []), bool(data.get("has_more"))

    def get_opus_detail(self, opus_id: str) -> dict[str, Any]:
        params = self._sign_params({"id": str(opus_id)})
        resp = self._client.get(
            "https://api.bilibili.com/x/polymer/web-dynamic/v1/opus/detail",
            params=params,
        )
        resp.raise_for_status()
        payload = resp.json()
        if payload.get("code") != 0:
            raise RuntimeError(f"opus detail 失败 (id={opus_id}): code={payload.get('code')} msg={payload.get('message')}")
        return dict((payload.get("data") or {}).get("item") or {})

    def download_bytes(self, url: str) -> bytes:
        resp = self._client.get(_normalize_image_url(url))
        resp.raise_for_status()
        return resp.content


def extract_opus_title_body_pics(
    detail_item: dict[str, Any],
    *,
    min_width: int = 600,
    min_height: int = 400,
) -> tuple[str, str, list[str]]:
    title = ""
    body_parts: list[str] = []
    pic_urls: list[str] = []

    def _accept_pic(pic: dict[str, Any]) -> None:
        url = _normalize_image_url(str(pic.get("url") or ""))
        if not url or url in pic_urls:
            return
        w = int(pic.get("width") or 0)
        h = int(pic.get("height") or 0)
        if w and h and (w < min_width or h < min_height):
            return
        pic_urls.append(url)

    for module in detail_item.get("modules") or []:
        mtype = module.get("module_type")
        if mtype == "MODULE_TYPE_TITLE":
            title = str((module.get("module_title") or {}).get("text") or "").strip()
        elif mtype == "MODULE_TYPE_TOP":
            album = ((module.get("module_top") or {}).get("display") or {}).get("album") or {}
            for pic in album.get("pics") or []:
                if isinstance(pic, dict):
                    _accept_pic(pic)
        elif mtype == "MODULE_TYPE_CONTENT":
            for para in (module.get("module_content") or {}).get("paragraphs") or []:
                if not isinstance(para, dict):
                    continue
                text_nodes = ((para.get("text") or {}).get("nodes")) or []
                for node in text_nodes:
                    word = (node.get("word") or {}).get("words") if isinstance(node, dict) else None
                    if word:
                        body_parts.append(str(word))
                pic_obj = para.get("pic") or {}
                for pic in pic_obj.get("pics") or []:
                    if isinstance(pic, dict):
                        _accept_pic(pic)

    return title, "\n".join(body_parts), pic_urls


def sync_bilibili_sources(
    sources: list[dict[str, Any]],
    state: dict[str, Any],
    manual_locks: set[str],
    char_pairs: list[tuple[str, str]],
    special_pairs: list[tuple[str, str]],
    *,
    dry_run: bool,
) -> int:
    enabled = [s for s in sources if s.get("enabled", True)]
    if not enabled:
        return 0

    changed_count = 0
    processed: dict[str, Any] = state.setdefault("processed_opus", {})
    bili_cookie = os.environ.get("BILI_COOKIE", "")

    with BilibiliClient(cookie=bili_cookie) as client:
        client.init_session()

        for src in enabled:
            provider_dir_name = str(src["provider_dir"]).strip()
            provider_name = str(src.get("provider_name") or provider_dir_name)
            mid = int(src["mid"])
            max_pages = max(1, int(src.get("max_pages", 3)))
            req_kws = [str(k).lower() for k in (src.get("required_keywords") or []) if str(k).strip()]
            exc_kws = [str(k).lower() for k in (src.get("exclude_keywords") or []) if str(k).strip()]
            min_w = int(src.get("min_width", 600))
            min_h = int(src.get("min_height", 400))

            print(f"[BILI] 检查提供方 {provider_name} (mid={mid}, dir={provider_dir_name})...")
            feed_items: list[dict[str, Any]] = []
            for page in range(1, max_pages + 1):
                try:
                    items, has_more = client.get_opus_feed(mid, page=page)
                except (httpx.HTTPError, RuntimeError, ValueError) as exc:
                    print(f"[WARN] 拉取 {provider_name} 第 {page} 页失败: {exc}", file=sys.stderr)
                    break
                feed_items.extend(items)
                if not has_more:
                    break
                time.sleep(0.5)

            # 从旧到新处理，确保较新的攻略帖自然覆盖旧版本攻略图
            for item in reversed(feed_items):
                opus_id = str(item.get("opus_id") or "").strip()
                if not opus_id:
                    continue
                state_key = f"{provider_dir_name}:{opus_id}"
                if state_key in processed:
                    continue

                snippet = str(item.get("content") or "").strip()
                snippet_l = snippet.lower()
                if req_kws and not any(kw in snippet_l for kw in req_kws):
                    continue
                if exc_kws and any(kw in snippet_l for kw in exc_kws):
                    continue

                try:
                    detail = client.get_opus_detail(opus_id)
                except (httpx.HTTPError, RuntimeError, ValueError) as exc:
                    print(f"[WARN] 拉取 opus {opus_id} 详情失败: {exc}", file=sys.stderr)
                    continue

                title, body, pic_urls = extract_opus_title_body_pics(detail, min_width=min_w, min_height=min_h)
                full_text_l = f"{title}\n{snippet}\n{body}".lower()
                if req_kws and not any(kw in full_text_l for kw in req_kws):
                    continue
                if exc_kws and any(kw in full_text_l for kw in exc_kws):
                    continue
                if not pic_urls:
                    print(f"  [SKIP] opus={opus_id} 无符合尺寸要求的攻略图")
                    continue

                target = resolve_guide_target(title or snippet, body, char_pairs, special_pairs)
                if not target:
                    print(f"  [SKIP] opus={opus_id} 未能识别唯一角色/专题名: {(title or snippet)[:60]}")
                    continue

                lock_key = f"{provider_dir_name}/{target}"
                if lock_key in manual_locks:
                    print(f"  [LOCK] {lock_key} 已手动锁定，跳过自动覆盖")
                    continue

                print(f"  [MATCH] opus={opus_id} -> {provider_dir_name}/{target} ({len(pic_urls)} 张图)")
                img_bytes_list: list[bytes] = []
                for url in pic_urls:
                    try:
                        img_bytes_list.append(client.download_bytes(url))
                    except (httpx.HTTPError, RuntimeError, ValueError) as exc:
                        print(f"    [WARN] 下载图片失败 {url}: {exc}", file=sys.stderr)
                if not img_bytes_list:
                    continue

                written = _write_guide_pages(GUIDE_DIR / provider_dir_name, target, img_bytes_list, dry_run=dry_run)
                changed_count += 1
                if not dry_run:
                    processed[state_key] = {
                        "target": target,
                        "files": written,
                        "updated_at": datetime.now(UTC).isoformat(),
                    }
                time.sleep(0.5)

    return changed_count


def sync_direct_url_sources(
    direct_entries: list[dict[str, Any]],
    state: dict[str, Any],
    manual_locks: set[str],
    *,
    dry_run: bool,
) -> int:
    if not direct_entries:
        return 0

    changed_count = 0
    direct_hashes: dict[str, str] = state.setdefault("direct_hashes", {})

    with httpx.Client(headers={"User-Agent": DEFAULT_UA}, timeout=20.0, follow_redirects=True) as client:
        for entry in direct_entries:
            provider_dir_name = str(entry.get("provider_dir") or "").strip()
            target = str(entry.get("target") or "").strip()
            urls = [str(u).strip() for u in (entry.get("urls") or []) if str(u).strip()]
            if not provider_dir_name or not target or not urls:
                continue

            lock_key = f"{provider_dir_name}/{target}"
            if lock_key in manual_locks:
                print(f"[LOCK] {lock_key} 已手动锁定，跳过直链更新")
                continue

            downloaded: list[bytes] = []
            hasher = hashlib.sha256()
            failed = False
            for url in urls:
                try:
                    resp = client.get(_normalize_image_url(url))
                    resp.raise_for_status()
                    downloaded.append(resp.content)
                    hasher.update(resp.content)
                except (httpx.HTTPError, ValueError) as exc:
                    print(f"[WARN] 直链下载失败 {lock_key} ({url}): {exc}", file=sys.stderr)
                    failed = True
                    break
            if failed or not downloaded:
                continue

            digest = hasher.hexdigest()
            if direct_hashes.get(lock_key) == digest:
                continue

            print(f"[DIRECT] 更新 {lock_key} ({len(downloaded)} 张图)")
            _write_guide_pages(GUIDE_DIR / provider_dir_name, target, downloaded, dry_run=dry_run)
            changed_count += 1
            if not dry_run:
                direct_hashes[lock_key] = digest

    return changed_count


def main() -> int:
    parser = argparse.ArgumentParser(description="定时拉取《白银之城》攻略图到 SilverMeta 仓库")
    parser.add_argument("--dry-run", action="store_true", help="仅检查匹配情况，不写入本地文件")
    args = parser.parse_args()

    sources: dict[str, Any] = _load_json(SOURCES_PATH, {})
    state: dict[str, Any] = _load_json(STATE_PATH, {"processed_opus": {}, "direct_hashes": {}})
    manual_locks = {str(x).strip() for x in (sources.get("manual_locks") or []) if str(x).strip()}
    char_pairs, special_pairs = _build_target_matchers()

    changed = 0
    changed += sync_bilibili_sources(
        list(sources.get("bilibili_opus") or []),
        state,
        manual_locks,
        char_pairs,
        special_pairs,
        dry_run=args.dry_run,
    )
    changed += sync_direct_url_sources(
        list(sources.get("direct_urls") or []),
        state,
        manual_locks,
        dry_run=args.dry_run,
    )

    if not args.dry_run and changed > 0:
        _save_json(STATE_PATH, state)

    print(f"[DONE] 同步检查完成，本次更新 {changed} 组攻略（dry_run={args.dry_run}）。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
