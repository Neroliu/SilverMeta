#!/usr/bin/env python3
"""每日定时拉取《白银之城》角色攻略图的自动化脚本。

支持三类来源（均配置在仓库根目录 sources.json）：
1. bilibili_video_comments（主力）：
   拉取 UP 主空间动态流中的攻略视频，再读取该视频评论区中 UP 主置顶评论（含楼中楼补图）
   与 UP 主本人的带图评论，自动提取高清一图流并映射到国服标准角色名/专题名。
2. bilibili_opus（补充）：
   拉取 UP 主图文动态 / 专栏中的攻略图。
3. direct_urls（兜底）：
   人工登记的直链图片清单，按 SHA-256 增量比对更新。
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

SPACE_FEED_FEATURES = "itemOpusStyle,listOnlyfans,opusBigCover,onlyfansVote"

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
    """从标题/正文中识别唯一目标（单角色攻略优先于泛词「开荒」，明确榜单优先于多角色）。"""
    title_l = title.lower()
    body_l = body.lower()

    # 1. 标题明确命中唯一角色时直接归属该角色（如「灰姑娘攻略！开荒战神」应归属 厄什栗 而非 开荒攻略）
    title_chars: set[str] = set()
    for alias, std_name in char_pairs:
        if alias.lower() in title_l:
            title_chars.add(std_name)
    if len(title_chars) == 1:
        return next(iter(title_chars))

    # 2. 标题未锁定单一角色时，优先匹配专题榜单（如「全角色强度榜」「开荒配队榜」）
    for token, stem in special_pairs:
        if token.lower() in title_l:
            return stem

    # 3. 标题未命中时再看正文/置顶评论
    if not title_chars:
        body_chars: set[str] = set()
        for alias, std_name in char_pairs:
            if alias.lower() in body_l:
                body_chars.add(std_name)
        if len(body_chars) == 1:
            return next(iter(body_chars))
        for token, stem in special_pairs:
            if token.lower() in body_l:
                return stem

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
        signed = {k: _NON_WORD_FILTER.sub("", str(v)) for k, v in params.items()}
        signed["wts"] = str(int(time.time()))
        query = urllib.parse.urlencode(sorted(signed.items()))
        signed["w_rid"] = hashlib.md5((query + self._mixin_key).encode("utf-8")).hexdigest()
        return signed

    def get_season_archives(
        self, mid: int, season_id: int, *, page: int = 1, page_size: int = 30
    ) -> list[dict[str, Any]]:
        """拉取 UP 主指定合集（如 叫我棉被 的「合集·白银之城」）中的视频列表，无 WBI 限流。"""
        resp = self._client.get(
            "https://api.bilibili.com/x/polymer/web-space/seasons_archives_list",
            params={
                "mid": str(mid),
                "season_id": str(season_id),
                "page_num": str(page),
                "page_size": str(page_size),
            },
            headers={"Referer": f"https://space.bilibili.com/{mid}/lists/{season_id}?type=season"},
        )
        resp.raise_for_status()
        payload = resp.json()
        if payload.get("code") != 0:
            raise RuntimeError(
                f"seasons_archives_list 失败 (mid={mid}, season_id={season_id}): "
                f"code={payload.get('code')} msg={payload.get('message')}"
            )
        return list((payload.get("data") or {}).get("archives") or [])

    def get_archives_by_keyword(
        self, mid: int, keyword: str, *, page: int = 1, page_size: int = 30
    ) -> list[dict[str, Any]]:
        """按 UP 主 UID + 关键词精准检索投稿视频（遇 412 自动刷新 spi 重试）。"""
        last_exc: Exception | None = None
        for attempt in range(3):
            if attempt > 0:
                time.sleep(1.2 * attempt)
                self.init_session()
            try:
                resp = self._client.get(
                    "https://api.bilibili.com/x/series/recArchivesByKeywords",
                    params={
                        "mid": str(mid),
                        "keywords": keyword,
                        "ps": str(page_size),
                        "pn": str(page),
                    },
                    headers={"Referer": "https://space.bilibili.com/"},
                )
                if resp.status_code == 412:
                    last_exc = httpx.HTTPStatusError("HTTP 412", request=resp.request, response=resp)
                    continue
                resp.raise_for_status()
                payload = resp.json()
                if payload.get("code") != 0:
                    raise RuntimeError(
                        f"recArchivesByKeywords 失败 (mid={mid}): code={payload.get('code')} msg={payload.get('message')}"
                    )
                return list((payload.get("data") or {}).get("archives") or [])
            except httpx.HTTPError as exc:
                last_exc = exc
                continue
        if last_exc is not None:
            raise last_exc
        return []

    def get_space_feed(self, mid: int, offset: str = "") -> tuple[list[dict[str, Any]], str, bool]:
        params_raw = {"host_mid": str(mid), "features": SPACE_FEED_FEATURES}
        if offset:
            params_raw["offset"] = offset
        params = self._sign_params(params_raw)
        resp = self._client.get(
            "https://api.bilibili.com/x/polymer/web-dynamic/v1/feed/space",
            params=params,
            headers={"Referer": f"https://space.bilibili.com/{mid}/dynamic"},
        )
        resp.raise_for_status()
        payload = resp.json()
        if payload.get("code") != 0:
            raise RuntimeError(
                f"space feed 失败 (mid={mid}): code={payload.get('code')} msg={payload.get('message')}"
            )
        data = payload.get("data") or {}
        return list(data.get("items") or []), str(data.get("offset") or ""), bool(data.get("has_more"))

    def get_video_replies(self, aid: int) -> dict[str, Any]:
        params = self._sign_params({"type": "1", "oid": str(aid), "mode": "3"})
        resp = self._client.get("https://api.bilibili.com/x/v2/reply/wbi/main", params=params)
        resp.raise_for_status()
        payload = resp.json()
        if payload.get("code") != 0:
            raise RuntimeError(
                f"reply main 失败 (aid={aid}): code={payload.get('code')} msg={payload.get('message')}"
            )
        return dict(payload.get("data") or {})

    def get_opus_feed(self, mid: int, page: int = 1) -> tuple[list[dict[str, Any]], bool]:
        params = self._sign_params({"host_mid": str(mid), "page": str(page), "type": "all"})
        resp = self._client.get(
            "https://api.bilibili.com/x/polymer/web-dynamic/v1/opus/feed/space",
            params=params,
        )
        resp.raise_for_status()
        payload = resp.json()
        if payload.get("code") != 0:
            raise RuntimeError(
                f"opus feed 失败 (mid={mid}): code={payload.get('code')} msg={payload.get('message')}"
            )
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
            raise RuntimeError(
                f"opus detail 失败 (id={opus_id}): code={payload.get('code')} msg={payload.get('message')}"
            )
        return dict((payload.get("data") or {}).get("item") or {})

    def download_bytes(self, url: str) -> bytes:
        resp = self._client.get(_normalize_image_url(url))
        resp.raise_for_status()
        return resp.content


def extract_up_comment_pics(
    reply_data: dict[str, Any],
    up_mid: int,
    *,
    min_width: int = 600,
    min_height: int = 800,
    min_aspect_ratio: float = 1.2,
    comment_keywords: list[str] | None = None,
) -> tuple[str, list[str]]:
    """从视频评论区提取 UP 主置顶评论（含楼中楼）及 UP 主热评中的高清一图流。

    过滤规则（防止把 16:9 游戏宣传图/壁纸误收为攻略）：
    - 若图片满足 `height / width >= min_aspect_ratio`（竖版长图），直接通过；
    - 否则仅当评论正文命中 `comment_keywords`（如「一图流」「攻略图」）时才收录横版图。
    """
    messages: list[str] = []
    pic_urls: list[str] = []
    kw_list = [k.lower() for k in (comment_keywords or []) if k.strip()]

    def _collect_from_reply(reply: dict[str, Any]) -> None:
        content = reply.get("content") or {}
        msg = str(content.get("message") or "").strip()
        if msg:
            messages.append(msg)
        msg_l = msg.lower()
        has_guide_kw = bool(kw_list) and any(k in msg_l for k in kw_list)
        for pic in content.get("pictures") or []:
            if not isinstance(pic, dict):
                continue
            url = _normalize_image_url(str(pic.get("img_src") or ""))
            if not url or url in pic_urls:
                continue
            w = int(pic.get("img_width") or 0)
            h = int(pic.get("img_height") or 0)
            if w and h:
                if w < min_width or h < min_height:
                    continue
                ratio = h / w
                if ratio < min_aspect_ratio and not has_guide_kw:
                    continue
            pic_urls.append(url)

    top_upper = (reply_data.get("top") or {}).get("upper")
    if isinstance(top_upper, dict):
        _collect_from_reply(top_upper)
        for sub in top_upper.get("replies") or []:
            if isinstance(sub, dict) and int((sub.get("member") or {}).get("mid") or 0) == up_mid:
                _collect_from_reply(sub)

    # 若置顶评论无图，再检查热评区中 UP 主本人发表的带图评论
    if not pic_urls:
        for reply in reply_data.get("replies") or []:
            if not isinstance(reply, dict):
                continue
            if int((reply.get("member") or {}).get("mid") or 0) == up_mid:
                _collect_from_reply(reply)

    return "\n".join(messages), pic_urls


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


def sync_bilibili_video_comments(
    client: BilibiliClient,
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
    processed: dict[str, Any] = state.setdefault("processed_videos", {})

    for src in enabled:
        provider_dir_name = str(src["provider_dir"]).strip()
        provider_name = str(src.get("provider_name") or provider_dir_name)
        mid = int(src["mid"])
        season_id = int(src.get("season_id") or 0)
        search_keyword = str(src.get("search_keyword") or "白银之城").strip()
        max_pages = max(1, int(src.get("max_pages", 2)))
        req_kws = [str(k).lower() for k in (src.get("required_keywords") or []) if str(k).strip()]
        exc_kws = [str(k).lower() for k in (src.get("exclude_keywords") or []) if str(k).strip()]
        comment_kws = [str(k) for k in (src.get("comment_keywords") or []) if str(k).strip()]
        min_w = int(src.get("min_width", 600))
        min_h = int(src.get("min_height", 800))
        min_ratio = float(src.get("min_aspect_ratio", 1.2))

        print(
            f"[VIDEO] 检查提供方 {provider_name} (mid={mid}, dir={provider_dir_name}, "
            f"season_id={season_id or 'none'}, kw={search_keyword})..."
        )
        videos: list[dict[str, Any]] = []
        seen_bvids: set[str] = set()

        def _append_archives(
            archives: list[dict[str, Any]],
            target_videos: list[dict[str, Any]] = videos,
            seen: set[str] = seen_bvids,
        ) -> None:
            for archive in archives:
                bvid = str(archive.get("bvid") or "").strip()
                if bvid and archive.get("aid") and bvid not in seen:
                    seen.add(bvid)
                    target_videos.append(archive)

        # 1. 优先拉取专属游戏合集（最稳、无 412）
        if season_id > 0:
            for page in range(1, max_pages + 1):
                try:
                    archives = client.get_season_archives(mid, season_id, page=page, page_size=30)
                except (httpx.HTTPError, RuntimeError, ValueError) as exc:
                    print(f"[WARN] 拉取 {provider_name} 合集第 {page} 页失败: {exc}", file=sys.stderr)
                    break
                if not archives:
                    break
                _append_archives(archives)
                if len(archives) < 30:
                    break
                time.sleep(0.4)

        # 2. 补充/回退：按关键词检索投稿视频
        if not videos:
            for page in range(1, max_pages + 1):
                try:
                    archives = client.get_archives_by_keyword(mid, search_keyword, page=page, page_size=30)
                except (httpx.HTTPError, RuntimeError, ValueError) as exc:
                    print(f"[WARN] 检索 {provider_name} 第 {page} 页视频失败: {exc}", file=sys.stderr)
                    break
                if not archives:
                    break
                _append_archives(archives)
                if len(archives) < 30:
                    break
                time.sleep(0.5)

        # 3. 终极兜底：扫空间动态流
        if not videos:
            offset = ""
            for page in range(1, max_pages + 1):
                try:
                    items, offset, has_more = client.get_space_feed(mid, offset=offset)
                except (httpx.HTTPError, RuntimeError, ValueError) as exc:
                    print(f"[WARN] 拉取 {provider_name} 空间动态第 {page} 页失败: {exc}", file=sys.stderr)
                    break
                for item in items:
                    archive = (
                        ((item.get("modules") or {}).get("module_dynamic") or {}).get("major") or {}
                    ).get("archive")
                    if isinstance(archive, dict):
                        _append_archives([archive])
                if not has_more or not offset:
                    break
                time.sleep(0.5)

        # 从旧到新处理，确保新版本攻略视频覆盖旧版攻略图
        for video in reversed(videos):
            bvid = str(video.get("bvid") or "").strip()
            aid = int(video.get("aid") or 0)
            title = str(video.get("title") or "").strip()
            if not bvid or not aid or not title:
                continue

            state_key = f"{provider_dir_name}:{bvid}"
            if state_key in processed:
                continue

            title_l = title.lower()
            if req_kws and not any(kw in title_l for kw in req_kws):
                continue
            if exc_kws and any(kw in title_l for kw in exc_kws):
                continue

            try:
                reply_data = client.get_video_replies(aid)
            except (httpx.HTTPError, RuntimeError, ValueError) as exc:
                print(f"  [WARN] 拉取视频 {bvid} 评论失败: {exc}", file=sys.stderr)
                continue

            comment_text, pic_urls = extract_up_comment_pics(
                reply_data,
                mid,
                min_width=min_w,
                min_height=min_h,
                min_aspect_ratio=min_ratio,
                comment_keywords=comment_kws,
            )
            if not pic_urls:
                # 暂未补置顶图时不写入 processed，等待后续定时任务回查
                print(f"  [WAIT] {bvid} 置顶/UP主评论暂无攻略图: {title[:55]}")
                time.sleep(0.3)
                continue

            target = resolve_guide_target(title, comment_text, char_pairs, special_pairs)
            if not target:
                print(f"  [SKIP] {bvid} 未能识别唯一角色/专题名: {title[:55]}")
                time.sleep(0.3)
                continue

            lock_key = f"{provider_dir_name}/{target}"
            if lock_key in manual_locks:
                print(f"  [LOCK] {lock_key} 已手动锁定，跳过自动覆盖 ({bvid})")
                continue

            print(f"  [MATCH] {bvid} -> {provider_dir_name}/{target} ({len(pic_urls)} 张一图流)")
            img_bytes_list: list[bytes] = []
            for url in pic_urls:
                try:
                    img_bytes_list.append(client.download_bytes(url))
                except (httpx.HTTPError, RuntimeError, ValueError) as exc:
                    print(f"    [WARN] 下载图片失败 {url}: {exc}", file=sys.stderr)
            if not img_bytes_list:
                continue

            written = _write_guide_pages(
                GUIDE_DIR / provider_dir_name, target, img_bytes_list, dry_run=dry_run
            )
            changed_count += 1
            if not dry_run:
                processed[state_key] = {
                    "bvid": bvid,
                    "title": title,
                    "target": target,
                    "files": written,
                    "updated_at": datetime.now(UTC).isoformat(),
                }
            time.sleep(0.5)

    return changed_count


def sync_bilibili_opus(
    client: BilibiliClient,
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

    for src in enabled:
        provider_dir_name = str(src["provider_dir"]).strip()
        provider_name = str(src.get("provider_name") or provider_dir_name)
        mid = int(src["mid"])
        max_pages = max(1, int(src.get("max_pages", 2)))
        req_kws = [str(k).lower() for k in (src.get("required_keywords") or []) if str(k).strip()]
        exc_kws = [str(k).lower() for k in (src.get("exclude_keywords") or []) if str(k).strip()]
        min_w = int(src.get("min_width", 600))
        min_h = int(src.get("min_height", 400))

        print(f"[OPUS] 检查提供方 {provider_name} (mid={mid}, dir={provider_dir_name})...")
        feed_items: list[dict[str, Any]] = []
        for page in range(1, max_pages + 1):
            try:
                items, has_more = client.get_opus_feed(mid, page=page)
            except (httpx.HTTPError, RuntimeError, ValueError) as exc:
                print(f"[WARN] 拉取 {provider_name} 图文第 {page} 页失败: {exc}", file=sys.stderr)
                break
            feed_items.extend(items)
            if not has_more:
                break
            time.sleep(0.5)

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

            title, body, pic_urls = extract_opus_title_body_pics(
                detail, min_width=min_w, min_height=min_h
            )
            full_text_l = f"{title}\n{snippet}\n{body}".lower()
            if req_kws and not any(kw in full_text_l for kw in req_kws):
                continue
            if exc_kws and any(kw in full_text_l for kw in exc_kws):
                continue
            if not pic_urls:
                continue

            target = resolve_guide_target(title or snippet, body, char_pairs, special_pairs)
            if not target:
                print(f"  [SKIP] opus={opus_id} 未能识别唯一角色/专题名: {(title or snippet)[:55]}")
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

            written = _write_guide_pages(
                GUIDE_DIR / provider_dir_name, target, img_bytes_list, dry_run=dry_run
            )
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
    state: dict[str, Any] = _load_json(
        STATE_PATH, {"processed_videos": {}, "processed_opus": {}, "direct_hashes": {}}
    )
    manual_locks = {str(x).strip() for x in (sources.get("manual_locks") or []) if str(x).strip()}
    char_pairs, special_pairs = _build_target_matchers()

    video_sources = list(sources.get("bilibili_video_comments") or [])
    opus_sources = list(sources.get("bilibili_opus") or [])
    direct_sources = list(sources.get("direct_urls") or [])

    changed = 0
    if any(s.get("enabled", True) for s in video_sources + opus_sources):
        with BilibiliClient(cookie=os.environ.get("BILI_COOKIE", "")) as bili_client:
            bili_client.init_session()
            changed += sync_bilibili_video_comments(
                bili_client,
                video_sources,
                state,
                manual_locks,
                char_pairs,
                special_pairs,
                dry_run=args.dry_run,
            )
            changed += sync_bilibili_opus(
                bili_client,
                opus_sources,
                state,
                manual_locks,
                char_pairs,
                special_pairs,
                dry_run=args.dry_run,
            )

    changed += sync_direct_url_sources(
        direct_sources,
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
