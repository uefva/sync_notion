#!/usr/bin/env python3
"""
Notion → 本地 Markdown 同步脚本

使用方法：
  1. pip install requests
  2. 复制 conf/config.example.json 为 conf/config.json，并填入 Notion Token
  3. python sync_notion.py

每次运行都会重新拉取当前可同步内容，并刷新 index.md 为本次同步索引。
"""

import os
import json
import re
import sys
import time
import argparse
import threading
import shutil
import unicodedata
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from datetime import datetime
from urllib.parse import urlparse

try:
    import requests
except ImportError:
    print("请先安装 requests: pip install requests")
    sys.exit(1)

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8")

# ============================================================
# ★ 配置区域 ★
# ============================================================

SCRIPT_DIR = Path(os.getcwd())
CONFIG_FILE = SCRIPT_DIR / "conf" / "config.json"

# 默认配置，可在 conf/config.json 中覆盖
NOTION_TOKEN = ""

# 本地同步目录（不存在会自动创建）
OUTPUT_DIR = "./notion_sync"

# 请求间隔（秒），避免触发 Notion API 限频
REQUEST_DELAY = 0.34

# 请求超时（秒），避免网络异常时一直卡住
REQUEST_TIMEOUT = 30

# 并发数量。Notion 接口有限频（平均约 3 次/秒），太高会触发更多 429 重试
MAX_WORKERS = 2

# 是否将图片下载到本地（否则只保留外链）
DOWNLOAD_IMAGES = True

# 图片下载失败后的重试次数
IMAGE_DOWNLOAD_RETRIES = 2

# Notion API 版本
NOTION_VERSION = "2022-06-28"

# 本地镜像清单，用于增量同步和过期文件归档
MANIFEST_NAME = ".sync_manifest.json"
MANIFEST_VERSION = 3

# ============================================================
# Notion API 封装
# ============================================================

HEADERS = {
    "Authorization": f"Bearer {NOTION_TOKEN}",
    "Content-Type": "application/json",
    "Notion-Version": NOTION_VERSION,
}

BASE = "https://api.notion.com/v1"

RATE_LOCK = threading.Lock()
LAST_REQUEST_AT = 0.0
# 全局限频冷却：任一请求收到 429 后，所有线程一起暂停到该时间点，避免其余线程继续撞限频
RATE_LIMIT_UNTIL = 0.0
RATE_LIMIT_COUNT = 0
# 自适应请求间隔：收到 429 后适当放慢，连续成功后逐步恢复到 REQUEST_DELAY
EFFECTIVE_DELAY = None
SUCCESS_STREAK = 0
ADAPTIVE_MAX_DELAY = 5.0
ADAPTIVE_RECOVER_AFTER = 50
VISITED_LOCK = threading.Lock()
PATH_LOCK = threading.Lock()
RESERVED_PATHS = set()
REMOTE_OBJECT_LOCK = threading.Lock()
REMOTE_OBJECT_AVAILABLE = {}
# 本次运行已从 search / query / 详情接口拿到的对象快照（id -> 对象），
# 用于避免对同一页面重复发 GET pages/{id} / databases/{id}，大幅减少请求数
OBJECT_SNAPSHOT_LOCK = threading.Lock()
OBJECT_SNAPSHOT = {}

LAYOUT_CONTAINER_BLOCKS = {
    "column_list",
    "column",
    "breadcrumb",
    "table_of_contents",
    "synced_block",
    "template",
    "link_preview",
}

# Notion 空段落的 Markdown 占位：Markdown 会把连续空行合并，无法表示独立的空段落，
# 用 &nbsp; 渲染出一个空的 <p>&nbsp;</p>，与 Notion 中空段落的位置和数量一致。
EMPTY_PARAGRAPH_MD = "&nbsp;"

CJK_PUNCTUATION_TRANSLATION = str.maketrans({
    "。": ".",
    "．": ".",
    "，": ",",
    "、": ",",
    "；": ";",
    "：": ":",
    "！": "!",
    "？": "?",
    "（": "(",
    "）": ")",
    "【": "[",
    "】": "]",
    "［": "[",
    "］": "]",
    "｛": "{",
    "｝": "}",
    "《": "[",
    "》": "]",
    "〈": "[",
    "〉": "]",
    "「": "'",
    "」": "'",
    "『": "'",
    "』": "'",
    "“": "'",
    "”": "'",
    "‘": "'",
    "’": "'",
    "—": "-",
    "–": "-",
    "…": "...",
})


def update_headers():
    """根据当前 Token 刷新请求头。"""
    HEADERS["Authorization"] = f"Bearer {NOTION_TOKEN}"


def load_config(config_file=CONFIG_FILE):
    """读取本地配置文件。"""
    try:
        with open(config_file, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            print(f"  ⚠️ 配置文件格式不正确，已忽略: {config_file}")
            return {}
        return data
    except FileNotFoundError:
        return {}
    except Exception as e:
        print(f"  ⚠️ 配置文件读取失败，已忽略: {config_file} ({e})")
        return {}


def current_request_delay():
    """当前生效的请求间隔：自适应放慢后的值，不低于配置的 REQUEST_DELAY。"""
    base = max(float(REQUEST_DELAY or 0), 0.0)
    if EFFECTIVE_DELAY is None:
        return base
    return max(base, EFFECTIVE_DELAY)


def wait_for_rate_slot():
    """控制请求发起间隔 + 全局限频冷却。

    - 请求间隔：所有线程共享 LAST_REQUEST_AT，保证平均速率不超过 1/当前延迟。
    - 全局冷却：任一请求收到 429 后，RATE_LIMIT_UNTIL 会被推后，
      其它线程也一起等待到冷却结束，而不是各自继续撞限频。
    """
    global LAST_REQUEST_AT
    while True:
        with RATE_LOCK:
            now = time.monotonic()
            cooldown = RATE_LIMIT_UNTIL - now
            delay = current_request_delay()
            if cooldown > 0:
                wait_time = cooldown
            elif delay > 0:
                wait_time = LAST_REQUEST_AT + delay - now
            else:
                wait_time = 0
            if wait_time <= 0:
                LAST_REQUEST_AT = now
                return
        # 在锁外睡眠，期间其它线程仍可更新冷却时间；分段醒来重新计算
        time.sleep(min(wait_time, 1.0))


def apply_rate_limit(retry_after_header=None):
    """收到 429 后设置全局冷却时间并自适应放慢请求间隔，返回本次需要等待的秒数。

    优先使用 Notion 返回的 Retry-After；缺失时按连续限频次数指数退避。
    """
    global RATE_LIMIT_UNTIL, RATE_LIMIT_COUNT, EFFECTIVE_DELAY, SUCCESS_STREAK
    retry = None
    if retry_after_header:
        try:
            retry = float(str(retry_after_header).strip())
        except (TypeError, ValueError):
            retry = None
    with RATE_LOCK:
        if retry is None or retry <= 0:
            retry = min(3.0 * (1.5 ** min(RATE_LIMIT_COUNT, 5)), 60.0)
        retry = min(retry, 120.0)
        RATE_LIMIT_COUNT += 1
        SUCCESS_STREAK = 0
        # 自适应放慢：按配置间隔的 1.5 倍递增，最多 ADAPTIVE_MAX_DELAY
        base = max(float(REQUEST_DELAY or 0), 0.0)
        current = current_request_delay()
        if base > 0:
            EFFECTIVE_DELAY = min(max(current * 1.5, base * 1.5), ADAPTIVE_MAX_DELAY)
        # 留 0.5s 余量，避免刚好在窗口边界上再次撞限频
        target = time.monotonic() + retry + 0.5
        if target > RATE_LIMIT_UNTIL:
            RATE_LIMIT_UNTIL = target
    return retry


def note_request_success():
    """连续成功后逐步恢复到配置的请求间隔。"""
    global RATE_LIMIT_COUNT, EFFECTIVE_DELAY, SUCCESS_STREAK
    with RATE_LOCK:
        SUCCESS_STREAK += 1
        if EFFECTIVE_DELAY is None:
            return
        if SUCCESS_STREAK >= ADAPTIVE_RECOVER_AFTER:
            SUCCESS_STREAK = 0
            RATE_LIMIT_COUNT = max(0, RATE_LIMIT_COUNT - 1)
            base = max(float(REQUEST_DELAY or 0), 0.0)
            EFFECTIVE_DELAY = None if EFFECTIVE_DELAY <= base * 1.05 else max(base, EFFECTIVE_DELAY / 1.25)


def error_detail(resp):
    """提取 Notion 错误信息，避免日志过长。"""
    try:
        data = resp.json()
        return data.get("message") or resp.text[:200]
    except Exception:
        return resp.text[:200]


def is_notion_trashed(obj):
    """判断 Notion 对象是否已归档或在回收站中。"""
    return bool(obj.get("archived") or obj.get("in_trash"))


def remember_object(obj):
    """缓存本次运行已获取到的页面/数据库对象，避免后续重复请求详情接口。"""
    if not isinstance(obj, dict):
        return
    obj_id = obj.get("id")
    if not obj_id:
        return
    with OBJECT_SNAPSHOT_LOCK:
        OBJECT_SNAPSHOT[obj_id] = obj


def cached_object(obj_id):
    with OBJECT_SNAPSHOT_LOCK:
        return OBJECT_SNAPSHOT.get(obj_id)


# 单次请求最多尝试次数（含首次请求）
MAX_REQUEST_RETRIES = 10


def notion_request(method, path, params=None, body=None):
    """统一的 Notion API 请求：全局节流 + 429 全局冷却重试 + 网络/5xx 退避重试。"""
    url = f"{BASE}/{path}"
    attempt = 0
    while True:
        attempt += 1
        wait_for_rate_slot()
        try:
            if method == "GET":
                resp = requests.get(url, headers=HEADERS, params=params, timeout=REQUEST_TIMEOUT)
            else:
                resp = requests.post(url, headers=HEADERS, json=body or {}, timeout=REQUEST_TIMEOUT)
        except requests.RequestException as e:
            if attempt >= MAX_REQUEST_RETRIES:
                print(f"  ⚠️ 请求失败: {url} ({e})")
                return None
            backoff = min(2 ** (attempt - 1), 30)
            print(f"  ⚠️ 请求失败，{backoff}s 后重试 ({attempt}/{MAX_REQUEST_RETRIES}): {url} ({type(e).__name__})")
            time.sleep(backoff)
            continue

        if resp.status_code == 429:
            retry = apply_rate_limit(resp.headers.get("Retry-After"))
            if attempt >= MAX_REQUEST_RETRIES:
                print(f"  ⚠️ 持续触发限频，放弃本次请求: {url}")
                return None
            print(f"  ⏳ 触发限频，全局等待 {retry:.0f}s ...")
            # 冷却时间已写入 RATE_LIMIT_UNTIL，下一轮循环开头统一等待
            continue

        if resp.status_code == 401:
            print("❌ Token 无效或没有权限。检查你的 Integration Token。")
            print("   注意：你需要把 Integration 分享到你的工作区顶级页面。")
            print("   参考第二步：页面 ··· → Add connections → 选你的 Integration")
            sys.exit(1)
        if resp.status_code == 404:
            # 可能是页面被删除或无权访问
            print(f"  ⚠️ 404: {url} （跳过）")
            return None
        if resp.status_code in (400, 403):
            print(f"  ⚠️ {resp.status_code}: {url} （跳过: {error_detail(resp)}）")
            return None
        if 500 <= resp.status_code < 600:
            if attempt >= MAX_REQUEST_RETRIES:
                print(f"  ⚠️ {resp.status_code}: {url} （重试次数用尽，跳过）")
                return None
            backoff = min(2 * attempt, 20)
            print(f"  ⚠️ {resp.status_code}: {url}，{backoff}s 后重试 ({attempt}/{MAX_REQUEST_RETRIES})")
            time.sleep(backoff)
            continue

        resp.raise_for_status()
        note_request_success()
        return resp.json()


def notion_get(path, params=None):
    """带限频的 GET 请求"""
    return notion_request("GET", path, params=params)


def notion_post(path, body=None):
    """带限频的 POST 请求"""
    return notion_request("POST", path, body=body)


# ============================================================
# 获取工作区所有页面的递归遍历
# ============================================================

def get_all_pages(cursor=None):
    """获取所有顶级页面（Block Children），包含分页"""
    pages = []
    has_more = True
    start_cursor = cursor

    while has_more:
        params = {"page_size": 100}
        if start_cursor:
            params["start_cursor"] = start_cursor

        # 搜索所有页面
        body = {
            "query": "",
            "sort": {"direction": "descending", "timestamp": "last_edited_time"},
            "page_size": 100,
        }
        if start_cursor:
            body["start_cursor"] = start_cursor

        data = notion_post("search", body)
        if not data:
            break

        results = data.get("results", [])
        for item in results:
            remember_object(item)
        pages.extend(results)
        has_more = data.get("has_more", False)
        start_cursor = data.get("next_cursor")

        # 进度提示
        print(f"  📋 已获取 {len(pages)} 个页面...")

    return pages


def get_block_children(block_id, cursor=None):
    """获取某个 block 的所有子 block"""
    blocks = []
    has_more = True
    start_cursor = cursor

    while has_more:
        params = {"page_size": 100}
        if start_cursor:
            params["start_cursor"] = start_cursor

        data = notion_get(f"blocks/{block_id}/children", params)
        if not data:
            break

        results = data.get("results", [])
        blocks.extend(results)
        has_more = data.get("has_more", False)
        start_cursor = data.get("next_cursor")

    return blocks


SYNCED_BLOCK_LOCK = threading.Lock()
SYNCED_BLOCK_CHILDREN = {}


def get_synced_block_children(block):
    """获取同步块的内容。

    Notion API 对同步块引用（synced_from 不为空）调用 children 接口会返回空列表，
    内容只能从原始同步块上取；同一个原始块在多处被引用时复用缓存。
    """
    synced_data = block.get("synced_block") or {}
    synced_from = synced_data.get("synced_from") or {}
    source_id = synced_from.get("block_id") or block["id"]

    with SYNCED_BLOCK_LOCK:
        if source_id in SYNCED_BLOCK_CHILDREN:
            return SYNCED_BLOCK_CHILDREN[source_id]

    children = get_block_children(source_id)
    if not children and source_id != block["id"]:
        # 兼容接口行为变化：若引用块自己能拿到内容就直接用
        children = get_block_children(block["id"])

    with SYNCED_BLOCK_LOCK:
        SYNCED_BLOCK_CHILDREN[source_id] = children
    return children


# ============================================================
# 图片下载
# ============================================================

def is_downloadable_image_url(url):
    """只下载完整 HTTP(S) 图片链接；相对路径保留原链接。"""
    parsed = urlparse(url or "")
    return parsed.scheme in ("http", "https") and bool(parsed.netloc)


def download_image(url, output_dir, page_id, block_id):
    """下载图片到本地 pages/images/ 目录，返回相对路径"""
    if not is_downloadable_image_url(url):
        return None

    images_dir = output_dir / "images"
    images_dir.mkdir(parents=True, exist_ok=True)

    # 用 URL 的路径部分 + block_id 生成唯一文件名
    parsed = urlparse(url)
    path_part = parsed.path
    ext = os.path.splitext(path_part)[1]
    if not ext or ext not in (".jpg", ".jpeg", ".png", ".gif", ".webp", ".svg", ".bmp"):
        ext = ".png"  # 默认

    # 用完整的 block_id 生成文件名：Notion 的 block_id 全局唯一。
    # 不能只截前 8 位——同一批创建的 block 会共用前缀（常常与所在页面的 id 前缀相同），
    # 那样一页里的多张图片会被写成同一个文件名，后面的图片都复用成第一张。
    safe_name = f"{block_id}{ext}"
    filepath = images_dir / safe_name

    # 已下载过则跳过
    if filepath.exists():
        return filepath

    last_error = None
    attempts = max(1, int(IMAGE_DOWNLOAD_RETRIES) + 1)
    headers = {
        "User-Agent": "Mozilla/5.0",
        "Accept": "image/avif,image/webp,image/apng,image/svg+xml,image/*,*/*;q=0.8",
    }
    for attempt in range(1, attempts + 1):
        try:
            resp = requests.get(url, headers=headers, timeout=REQUEST_TIMEOUT)
            resp.raise_for_status()
            with open(filepath, "wb") as f:
                f.write(resp.content)
            return filepath
        except Exception as e:
            last_error = e
            if attempt < attempts:
                time.sleep(min(2 * attempt, 5))

    print(f"  ⚠️ 图片下载失败，保留原链接 ({url[:60]}...): {last_error}")
    return None


# ============================================================
# Notion 区块 → Markdown 转换
# ============================================================

# 强调样式：外层 → 内层，嵌套时按这个顺序打开、反序关闭
EMPHASIS_STYLES = ("strikethrough", "bold", "italic")
EMPHASIS_MARKERS = {"strikethrough": "~~", "bold": "**", "italic": "*"}


def is_md_punctuation_or_space(ch):
    """CommonMark 意义上的标点/空白：强调标记紧贴这类字符时容易失效，需要特殊处理。"""
    if not ch or ch.isspace():
        return True
    category = unicodedata.category(ch)
    return category.startswith("P") or category.startswith("S")


def escape_md_inline_text(text):
    """转义普通文本里的 Markdown 特殊字符。"""
    return text.replace("*", "\\*").replace("_", "\\_")


def emphasis_intervals(cells):
    """把逐字符的样式标记合并成连续的样式区间，并把首尾的空白/标点移出强调范围。

    Notion 里同一段强调经常被拆成多个 rich_text 片段（例如加粗中间夹一段斜体），
    逐片段包 ** / * 会产生 **a*****b*** 这类连在一起的分隔符，Markdown 会渲染错乱。
    这里按字符合并：每种样式只输出一对标记，嵌套关系由栈维护。
    """
    text = "".join(ch for ch, _ in cells)
    result = {}
    for style in EMPHASIS_STYLES:
        spans = []
        start = None
        for idx, (_, styles) in enumerate(cells):
            active = style in styles
            if active and start is None:
                start = idx
            elif not active and start is not None:
                spans.append((start, idx))
                start = None
        if start is not None:
            spans.append((start, len(cells)))

        cleaned = []
        text_len = len(text)
        for span_start, span_end in spans:
            # 强调标记紧跟空白时（如 ** abc **）CommonMark 不会识别为强调，首尾空白总是移到标记外
            while span_start < span_end and text[span_start].isspace():
                span_start += 1
            while span_end > span_start and text[span_end - 1].isspace():
                span_end -= 1
            # 标记前紧贴标点、后面紧跟普通文字时（如 **abc，**def）CommonMark 判为不闭合，
            # 这种情况才需要把首/尾标点移到标记外侧；正常句尾标点（如 **abc，**）保持原样
            while (
                span_start < span_end
                and is_md_punctuation_or_space(text[span_start])
                and span_start > 0
                and not is_md_punctuation_or_space(text[span_start - 1])
            ):
                span_start += 1
            while (
                span_end > span_start
                and is_md_punctuation_or_space(text[span_end - 1])
                and span_end < text_len
                and not is_md_punctuation_or_space(text[span_end])
            ):
                span_end -= 1
            if span_start < span_end:
                cleaned.append((span_start, span_end))
        result[style] = cleaned
    return result


def render_styled_text(cells):
    """逐字符渲染一段带强调样式的文本。cells: [(字符, 样式集合), ...]"""
    if not cells:
        return ""
    count = len(cells)
    intervals = emphasis_intervals(cells)
    opens_at = {}
    closes_at = {}
    for style in EMPHASIS_STYLES:
        for span_start, span_end in intervals[style]:
            opens_at.setdefault(span_start, []).append(style)
            closes_at.setdefault(span_end, []).append(style)

    out = []
    stack = []

    for idx in range(count + 1):
        closers = closes_at.get(idx, [])
        if closers:
            for style in reversed(list(stack)):
                if style not in closers or style not in stack:
                    continue
                if stack[-1] == style:
                    stack.pop()
                    out.append(EMPHASIS_MARKERS[style])
                    continue
                # 交叉区间（如「加粗+斜体」之后只剩斜体）：先关闭压在它上面的样式，关闭它，再按原顺序重开
                reopened = []
                while stack and stack[-1] != style:
                    reopened.append(stack.pop())
                    out.append(EMPHASIS_MARKERS[reopened[-1]])
                if stack and stack[-1] == style:
                    stack.pop()
                    out.append(EMPHASIS_MARKERS[style])
                if reopened:
                    # 关闭与重开的标记紧挨着会连成 **** 或 ~~~~，插入空 HTML 注释隔开
                    out.append("<!-- -->")
                for top in reversed(reopened):
                    out.append(EMPHASIS_MARKERS[top])
                    stack.append(top)
        for style in opens_at.get(idx, []):
            if style not in stack:
                out.append(EMPHASIS_MARKERS[style])
                stack.append(style)
        if idx < count:
            out.append(escape_md_inline_text(cells[idx][0]))

    while stack:
        out.append(EMPHASIS_MARKERS[stack.pop()])
    return "".join(out)


def rich_text_to_md(rich_text):
    """将 rich_text 数组转换为 Markdown 字符串"""
    if not rich_text:
        return ""

    # 链接（href）作为外层分组，组内再统一处理强调样式
    groups = []
    for rt in rich_text:
        text = rt.get("plain_text", "")
        if not text:
            continue
        href = rt.get("href") or ""
        if groups and groups[-1][0] == href:
            groups[-1][1].append((text, rt.get("annotations", {})))
        else:
            groups.append((href, [(text, rt.get("annotations", {}))]))

    rendered_groups = []
    for href, items in groups:
        parts = []
        styled_cells = []

        def flush():
            if styled_cells:
                parts.append(render_styled_text(styled_cells))
                styled_cells.clear()

        for text, annotations in items:
            if annotations.get("code"):
                flush()
                fence = "``" if "`" in text else "`"
                pad = " " if text.startswith("`") or text.endswith("`") else ""
                parts.append(f"{fence}{pad}{text}{pad}{fence}")
                continue
            styles = frozenset(style for style in EMPHASIS_STYLES if annotations.get(style))
            for ch in text:
                styled_cells.append((ch, styles))
        flush()

        rendered = "".join(parts)
        if href:
            rendered = f"[{rendered}]({href})"
        rendered_groups.append(rendered)

    return "".join(rendered_groups)


def rich_text_to_plain_text(rich_text):
    """将 rich_text 数组转换为纯文本，用于标题和文件名。"""
    return normalize_text_whitespace("".join(rt.get("plain_text", "") for rt in rich_text))


def normalize_text_whitespace(text):
    """Collapse Notion title whitespace so Markdown links and file paths stay single-line."""
    return re.sub(r"\s+", " ", str(text or "")).strip()


def notion_color_to_md(color):
    """Notion 颜色 → 没有直接 Markdown 对应，记录提示"""
    if color and color != "default":
        return f"*[{color}]* "
    return ""


def indent_to_str(indent):
    """缩进既支持整数（层级，每级 2 空格）也支持字符串（列表项下按标记宽度缩进）。"""
    if isinstance(indent, str):
        return indent
    return "  " * int(indent or 0)


def block_to_md(block, indent=0, output_dir=None, page_id="", current_dir=None):
    """将单个 Notion block 转换为 Markdown 行"""
    block_type = block.get("type", "unsupported")
    b_data = block.get(block_type, {})
    indent_str = indent_to_str(indent)
    md = []

    if block_type == "paragraph":
        text = rich_text_to_md(b_data.get("rich_text", []))
        if text.strip():
            md.append(f"{indent_str}{text}\n")
        else:
            # Notion 中的空段落（独立空 block）也要原样保留。
            # Markdown 里连续空行会被合并，无法表达"空段落"，用 &nbsp; 占位：
            # 渲染结果是一个空的 <p>&nbsp;</p>，与 Notion 的空段落视觉一致。
            md.append(f"{indent_str}{EMPTY_PARAGRAPH_MD}\n")

    # Notion 官方只有 heading_1~3，但工作区里出现过 heading_4 等块，统一按级别输出，避免文字丢失
    elif block_type in ("heading_1", "heading_2", "heading_3", "heading_4", "heading_5", "heading_6"):
        level = int(block_type[-1])
        text = rich_text_to_md(b_data.get("rich_text", []))
        md.append(f"\n{indent_str}{'#' * level} {text}\n")

    elif block_type == "bulleted_list_item":
        text = rich_text_to_md(b_data.get("rich_text", []))
        md.append(f"{indent_str}- {text}\n")

    elif block_type == "numbered_list_item":
        text = rich_text_to_md(b_data.get("rich_text", []))
        md.append(f"{indent_str}1. {text}\n")

    elif block_type == "to_do":
        text = rich_text_to_md(b_data.get("rich_text", []))
        checked = b_data.get("checked", False)
        checkbox = "[x]" if checked else "[ ]"
        md.append(f"{indent_str}- {checkbox} {text}\n")

    elif block_type == "toggle":
        text = rich_text_to_md(b_data.get("rich_text", []))
        md.append(f"{indent_str}<details>\n{indent_str}<summary>{text}</summary>\n\n")
        # toggle 的子元素在后面递归处理
        md.append(f"{indent_str}</details>\n")

    elif block_type == "code":
        # 代码块不做强调/转义处理，直接拼接原始文本；内容每一行都带缩进（嵌套在列表项里时必需）
        text = "".join(rt.get("plain_text", "") for rt in b_data.get("rich_text", []))
        lang = b_data.get("language", "")
        if indent_str:
            # 列表项内的代码块：内容每一行（含首行）都要与围栏同缩进，否则会掉出列表项
            text = indent_str + text.replace("\n", f"\n{indent_str}")
        md.append(f"{indent_str}```{lang}\n{text}\n{indent_str}```\n")

    elif block_type == "quote":
        text = rich_text_to_md(b_data.get("rich_text", []))
        # 引用块内的换行（Shift+Enter）也要带上 ">"，否则后续行会掉出引用
        text = text.replace("\n", f"\n{indent_str}> ")
        md.append(f"{indent_str}> {text}\n")

    elif block_type == "divider":
        md.append(f"\n{indent_str}---\n")

    elif block_type == "callout":
        text = rich_text_to_md(b_data.get("rich_text", []))
        emoji = ""
        icon = b_data.get("icon")
        if icon and icon.get("type") == "emoji":
            emoji = icon["emoji"]
        text = text.replace("\n", f"\n{indent_str}> ")
        md.append(f"{indent_str}> {emoji} {text}\n")

    elif block_type == "image":
        caption = rich_text_to_md(b_data.get("caption", []))
        # 图片链接
        image_url = None
        if b_data.get("type") == "external":
            image_url = b_data["external"].get("url")
        elif b_data.get("type") == "file":
            image_url = b_data["file"].get("url")

        if image_url:
            alt = caption or "image"

            # 尝试下载到本地
            local_path = None
            if DOWNLOAD_IMAGES and output_dir:
                local_path = download_image(image_url, output_dir, page_id, block["id"])

            if local_path:
                link_path = relative_markdown_link(local_path, current_dir) if current_dir else str(local_path)
                md.append(f"{indent_str}![{alt}]({link_path})\n")
            else:
                md.append(f"{indent_str}![{alt}]({image_url})\n")

    elif block_type == "bookmark":
        url = b_data.get("url", "")
        caption = rich_text_to_md(b_data.get("caption", []))
        text = caption or url
        md.append(f"{indent_str}- [{text}]({url})\n")

    elif block_type == "embed":
        url = b_data.get("url", "")
        md.append(f"{indent_str}[Embed: {url}]({url})\n")

    elif block_type == "link_preview":
        url = b_data.get("url", "")
        if url:
            md.append(f"{indent_str}[{url}]({url})\n")

    elif block_type in ("file", "pdf", "video", "audio"):
        media_url = None
        if b_data.get("type") == "external":
            media_url = (b_data.get("external") or {}).get("url")
        elif b_data.get("type") == "file":
            media_url = (b_data.get("file") or {}).get("url")
        caption = rich_text_to_md(b_data.get("caption", []))
        name = caption or b_data.get("name") or media_url
        if media_url:
            md.append(f"{indent_str}[{name}]({media_url})\n")

    elif block_type == "equation":
        expression = b_data.get("expression", "")
        md.append(f"{indent_str}$$ {expression} $$\n")

    elif block_type == "table":
        md.append(f"\n{indent_str}<!-- table (rows rendered below) -->\n")

    elif block_type == "table_row":
        cells = b_data.get("cells", [])
        cell_texts = [rich_text_to_md(cell) for cell in cells]
        md.append(f"{indent_str}| {' | '.join(cell_texts)} |\n")

    elif block_type == "unsupported":
        md.append(f"{indent_str}<!-- ⚠️ unsupported block type -->\n")

    elif block_type == "child_page":
        # 子页面在递归中处理，这里只生成链接
        title = b_data.get("title", "untitled")
        page_id = block["id"]
        md.append(f"{indent_str}- [{title}](pages/{page_id}.md)\n")

    elif block_type == "child_database":
        title = b_data.get("title", "untitled")
        db_id = block["id"]
        md.append(f"{indent_str}- [Database: {title}](databases/{db_id}.md)\n")

    return "".join(md)


def sanitize_filename(name):
    """清理非法文件名字符，并统一空白和中文标点。"""
    invalid_chars = '<>:"/\\|?*'
    name = unicodedata.normalize("NFKC", str(name or ""))
    name = normalize_text_whitespace(name)
    name = name.translate(CJK_PUNCTUATION_TRANSLATION)
    name = re.sub(r"\s+", "_", name)
    result = "".join(c if c not in invalid_chars else "_" for c in name)
    result = result.strip(". ")
    return result or "untitled"


def truncate_filename(name, max_length):
    """按文件名长度截断，同时保留至少一个可用字符。"""
    return (name[:max_length]).strip(". ") or "untitled"


def reserve_unique_path(base_path, entity_id=None, manifest=None):
    """保留本次运行中的唯一路径；重名时追加编号。"""
    base_path = Path(base_path)

    with PATH_LOCK:
        index = 1
        while True:
            if index == 1:
                candidate = base_path
            else:
                candidate = base_path.with_name(f"{base_path.stem}_{index}{base_path.suffix}")

            resolved = str(candidate.resolve())
            if resolved not in RESERVED_PATHS:
                RESERVED_PATHS.add(resolved)
                return candidate

            index += 1


def database_content_dir(database_entry):
    """返回数据库条目 Markdown 文件对应的内容目录。"""
    db_path = Path(database_entry["file"])
    if db_path.suffix.lower() == ".md":
        return db_path.with_suffix("")
    return db_path


def load_sync_manifest(output_dir):
    """读取上一次镜像同步清单。"""
    manifest_path = output_dir / MANIFEST_NAME
    try:
        with open(manifest_path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return {}
    except Exception as e:
        print(f"  ⚠️ 同步清单读取失败，将执行较完整同步: {e}")
        return {}

    if isinstance(data, dict) and isinstance(data.get("items"), dict):
        if data.get("version") != MANIFEST_VERSION:
            print("  ℹ️ 同步清单版本已更新，本次执行一次完整重新同步")
            return {}
        return data["items"]
    # 旧版清单（没有版本号/包装结构）同样视为过期，触发一次完整同步
    return {}


def save_sync_manifest(output_dir, items):
    """保存本次镜像同步清单。"""
    manifest_path = output_dir / MANIFEST_NAME
    payload = {
        "version": MANIFEST_VERSION,
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "items": items,
    }
    with open(manifest_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)


def file_exists_for_entry(entry):
    """判断 manifest 条目对应的文件或目录是否仍在本地。"""
    file_path = entry.get("file")
    return bool(file_path and Path(file_path).exists())


def remote_object_available(entry):
    """Check that an unchanged page/database still exists and is not in trash."""
    obj_type = entry.get("object_type")
    obj_id = entry.get("id")
    if not obj_id or obj_type not in ("page", "database"):
        return True

    cache_key = (obj_type, obj_id)
    with REMOTE_OBJECT_LOCK:
        if cache_key in REMOTE_OBJECT_AVAILABLE:
            return REMOTE_OBJECT_AVAILABLE[cache_key]

    # 本次运行里已经通过 search / query / 详情拿到的对象直接判断，不用再发请求
    obj = cached_object(obj_id)
    if not obj:
        path = f"databases/{obj_id}" if obj_type == "database" else f"pages/{obj_id}"
        obj = notion_get(path)
        if obj:
            remember_object(obj)
        else:
            # 请求失败（网络/限频等）不能缓存成“不可用”，否则该页会被当成已删除归档到 _stale
            return False
    available = bool(obj and not is_notion_trashed(obj))

    with REMOTE_OBJECT_LOCK:
        REMOTE_OBJECT_AVAILABLE[cache_key] = available
    return available


def can_reuse_entry(entry, old_items, force_rewrite_ids, verify_remote=False):
    """判断本次是否可以复用旧 Markdown，不重新拉取 block 内容。"""
    old_entry = (old_items or {}).get(entry["id"])
    if not old_entry or entry["id"] in force_rewrite_ids:
        return False
    if old_entry.get("last_edited") != entry.get("last_edited"):
        return False
    old_file = old_entry.get("file")
    if not old_file:
        return False
    if Path(old_file).resolve() != Path(entry["file"]).resolve():
        return False
    if not Path(old_file).exists():
        return False
    if verify_remote and not remote_object_available(entry):
        return False
    return True


def object_parent_info(obj):
    """Return (parent_type, parent_id) from a Notion object."""
    parent = obj.get("parent") or {}
    parent_type = parent.get("type")
    if not parent_type:
        return None, None
    return parent_type, parent.get(parent_type)


def resolve_block_parent(block_id, block_parent_cache):
    """Resolve a block parent chain to the nearest page/database/workspace parent."""
    current_id = block_id
    seen = []

    while current_id:
        if current_id in block_parent_cache:
            resolved = block_parent_cache[current_id]
            for seen_id in seen:
                block_parent_cache[seen_id] = resolved
            return resolved

        if current_id in seen:
            resolved = (None, None)
            break

        seen.append(current_id)
        block = notion_get(f"blocks/{current_id}")
        if not block:
            resolved = (None, None)
            break

        parent_type, parent_id = object_parent_info(block)
        if parent_type == "block_id" and parent_id:
            current_id = parent_id
            continue

        resolved = (parent_type, parent_id)
        break
    else:
        resolved = (None, None)

    for seen_id in seen:
        block_parent_cache[seen_id] = resolved
    return resolved


def search_item_info(item, block_parent_cache=None, from_search=True):
    """把 Notion search 结果规范化为路径规划所需的元数据。"""
    if block_parent_cache is None:
        block_parent_cache = {}

    obj_id = item["id"]
    obj_type = item.get("object", "")
    raw_parent_type, raw_parent_id = object_parent_info(item)
    parent_type = raw_parent_type
    parent_id = raw_parent_id

    if parent_type == "block_id" and parent_id:
        resolved_type, resolved_id = resolve_block_parent(parent_id, block_parent_cache)
        if resolved_type in ("page_id", "database_id", "workspace"):
            parent_type = resolved_type
            parent_id = resolved_id
    title = get_database_title(item) if obj_type == "database" else get_page_title(item)
    return {
        "id": obj_id,
        "object_type": obj_type,
        "title": title,
        "parent_id": parent_id,
        "parent_type": parent_type,
        "raw_parent_id": raw_parent_id,
        "raw_parent_type": raw_parent_type,
        "from_search": from_search,
        "last_edited": item.get("last_edited_time", ""),
        "url": item.get("url", ""),
    }


def build_path_plan(output_dir, search_items):
    """基于当前 Notion 可见对象全集，计算本次同步的目标路径。"""
    RESERVED_PATHS.clear()
    now = datetime.now().isoformat(timespec="seconds")
    block_parent_cache = {}
    item_map = {
        item["id"]: search_item_info(item, block_parent_cache)
        for item in search_items
    }
    planned = {}
    resolving = set()
    missing_parent_cache = set()
    trashed_parent_ids = set()

    def load_missing_parent(parent_type, parent_id):
        if not parent_id or parent_id in item_map:
            return
        if parent_type not in ("page_id", "database_id"):
            return
        cache_key = (parent_type, parent_id)
        if cache_key in missing_parent_cache:
            return
        missing_parent_cache.add(cache_key)

        path = f"pages/{parent_id}" if parent_type == "page_id" else f"databases/{parent_id}"
        parent_obj = notion_get(path)
        if parent_obj and is_notion_trashed(parent_obj):
            trashed_parent_ids.add(parent_id)
            return
        if not parent_obj:
            return
        item_map[parent_id] = search_item_info(parent_obj, block_parent_cache, from_search=False)

    def planned_entry(obj_id):
        if obj_id in planned:
            return planned[obj_id]
        info = item_map.get(obj_id)
        if not info:
            return None
        if obj_id in resolving:
            return None

        resolving.add(obj_id)
        title = info["title"]
        parent_id = info.get("parent_id")
        parent_type = info.get("parent_type")
        object_type = info.get("object_type")

        load_missing_parent(parent_type, parent_id)
        if parent_id in trashed_parent_ids:
            resolving.remove(obj_id)
            return None

        if object_type == "database":
            safe_title = truncate_filename(sanitize_filename(title), 60)
            if parent_type == "page_id" and parent_id in item_map:
                parent_entry = planned_entry(parent_id)
                parent_dir = Path(parent_entry["file"]).with_suffix("") if parent_entry else output_dir / "_orphans"
                base_path = parent_dir / f"{safe_title}.md"
            elif parent_type == "workspace":
                base_path = output_dir / "databases" / f"{safe_title}.md"
            else:
                base_path = output_dir / "_orphans" / f"{safe_title}.md"
            target_path = reserve_unique_path(base_path)
        else:
            max_length = 50 if parent_type == "database_id" else 60
            safe_title = truncate_filename(sanitize_filename(title), max_length)
            if parent_type == "page_id" and parent_id in item_map:
                parent_entry = planned_entry(parent_id)
                parent_dir = Path(parent_entry["file"]).with_suffix("") if parent_entry else output_dir / "_orphans"
                base_path = parent_dir / f"{safe_title}.md"
            elif parent_type == "database_id" and parent_id in item_map:
                parent_entry = planned_entry(parent_id)
                parent_dir = database_content_dir(parent_entry) if parent_entry else output_dir / "_orphans"
                base_path = parent_dir / f"{safe_title}.md"
            elif parent_type == "workspace":
                base_path = output_dir / "pages" / f"{safe_title}.md"
            else:
                base_path = output_dir / "_orphans" / f"{safe_title}.md"
            target_path = reserve_unique_path(base_path)

        resolving.remove(obj_id)
        rel_path = markdown_path(os.path.relpath(str(target_path), str(output_dir)))
        entry = {
            "id": obj_id,
            "object_type": object_type,
            "title": title,
            "parent_id": parent_id,
            "parent_type": parent_type,
            "raw_parent_id": info.get("raw_parent_id"),
            "raw_parent_type": info.get("raw_parent_type"),
            "from_search": info.get("from_search", True),
            "last_edited": info.get("last_edited", ""),
            "file": str(target_path.resolve()),
            "path": rel_path,
            "url": info.get("url", ""),
            "seen_at": now,
        }
        planned[obj_id] = entry
        return entry

    for obj_id in sorted(item_map):
        planned_entry(obj_id)

    return planned


def planned_child_entry(obj_id, title, object_type, parent_id, parent_type, output_dir, planned, parent_dir):
    """为 search 未返回但递归发现的子对象创建兜底路径规划。"""
    if obj_id in planned:
        return planned[obj_id]

    now = datetime.now().isoformat(timespec="seconds")
    if object_type == "database":
        safe_title = truncate_filename(sanitize_filename(title), 60)
        target_path = reserve_unique_path(Path(parent_dir) / f"{safe_title}.md")
    else:
        max_length = 50 if parent_type == "database_id" else 60
        safe_title = truncate_filename(sanitize_filename(title), max_length)
        target_path = reserve_unique_path(Path(parent_dir) / f"{safe_title}.md")

    entry = {
        "id": obj_id,
        "object_type": object_type,
        "title": title,
        "parent_id": parent_id,
        "parent_type": parent_type,
        "last_edited": "",
        "file": str(target_path.resolve()),
        "path": markdown_path(os.path.relpath(str(target_path), str(output_dir))),
        "url": "",
        "seen_at": now,
    }
    planned[obj_id] = entry
    return entry


def relayout_planned_child(obj_id, title, object_type, parent_id, parent_type, output_dir, planned, parent_dir):
    """用递归上下文修正 search 阶段无法定位的子对象路径。"""
    entry = planned.get(obj_id)
    if entry:
        entry_path = Path(entry.get("file", "")).resolve() if entry.get("file") else None
        parent_path = Path(parent_dir).resolve()
        if entry_path and "_orphans/" not in entry.get("path", "") and path_is_relative_to(entry_path, parent_path):
            return entry

    if entry:
        old_file = entry.get("file")
        if old_file:
            RESERVED_PATHS.discard(str(Path(old_file).resolve()))
    else:
        entry = {}

    now = datetime.now().isoformat(timespec="seconds")
    if object_type == "database":
        safe_title = truncate_filename(sanitize_filename(entry.get("title") or title), 60)
        target_path = reserve_unique_path(Path(parent_dir) / f"{safe_title}.md")
    else:
        max_length = 50 if parent_type == "database_id" else 60
        safe_title = truncate_filename(sanitize_filename(entry.get("title") or title), max_length)
        target_path = reserve_unique_path(Path(parent_dir) / f"{safe_title}.md")

    entry.update({
        "id": obj_id,
        "object_type": object_type,
        "title": entry.get("title") or title,
        "parent_id": parent_id,
        "parent_type": parent_type,
        "file": str(target_path.resolve()),
        "path": markdown_path(os.path.relpath(str(target_path), str(output_dir))),
        "seen_at": now,
    })
    planned[obj_id] = entry
    return entry


def changed_or_moved_ids(planned, old_items):
    """找出需要重写的对象，以及因子节点变动需刷新链接的祖先页面。"""
    changed = set()
    for obj_id, entry in planned.items():
        old_entry = (old_items or {}).get(obj_id)
        if not old_entry:
            changed.add(obj_id)
            continue
        if old_entry.get("last_edited") != entry.get("last_edited"):
            changed.add(obj_id)
            continue
        old_file = old_entry.get("file")
        if not old_file or Path(old_file).resolve() != Path(entry["file"]).resolve():
            changed.add(obj_id)
            continue
        if not file_exists_for_entry(old_entry):
            changed.add(obj_id)

    force = set(changed)
    for obj_id in list(changed):
        parent_id = planned.get(obj_id, {}).get("parent_id")
        while parent_id and parent_id in planned:
            force.add(parent_id)
            parent_id = planned[parent_id].get("parent_id")
    return force


def unique_stale_destination(dest):
    """避免 _stale 归档路径撞名。"""
    dest = Path(dest)
    if not dest.exists():
        return dest
    index = 2
    while True:
        candidate = dest.with_name(f"{dest.stem} ({index}){dest.suffix}")
        if not candidate.exists():
            return candidate
        index += 1


def path_is_relative_to(path, parent):
    """兼容 Python 3.8 的 Path.is_relative_to。"""
    try:
        Path(path).resolve().relative_to(Path(parent).resolve())
        return True
    except ValueError:
        return False


def archive_stale_entries(output_dir, old_items, current_items):
    """把旧 manifest 管理但本次不再使用的文件移入 _stale。"""
    if not old_items:
        return

    current_paths = {
        str(Path(entry["file"]).resolve())
        for entry in current_items.values()
        if entry.get("file")
    }
    candidates = []
    for obj_id, old_entry in old_items.items():
        old_file = old_entry.get("file")
        if not old_file:
            continue
        old_path = Path(old_file).resolve()
        if not old_path.exists():
            continue
        current_entry = current_items.get(obj_id)
        if current_entry and Path(current_entry["file"]).resolve() == old_path:
            continue
        if str(old_path) in current_paths:
            continue
        candidates.append(old_path)

    if not candidates:
        return

    managed_paths = {
        Path(entry["file"]).resolve()
        for entry in old_items.values()
        if entry.get("file")
    }
    current_path_objs = {Path(path) for path in current_paths}

    def directory_is_fully_managed(path):
        for child in path.rglob("*"):
            if child.is_file() and child.resolve() not in managed_paths:
                return False
        return True

    stale_root = output_dir / "_stale" / datetime.now().strftime("%Y%m%d-%H%M%S")
    moved_roots = []
    for old_path in sorted(set(candidates), key=lambda p: len(p.parts)):
        if any(old_path == root or path_is_relative_to(old_path, root) for root in moved_roots):
            continue
        if any(path_is_relative_to(current_path, old_path) for current_path in current_path_objs):
            continue
        if old_path.is_dir() and not directory_is_fully_managed(old_path):
            continue
        try:
            rel_path = old_path.relative_to(output_dir)
        except ValueError:
            print(f"  ⚠️ 跳过输出目录外的旧文件: {old_path}")
            continue
        dest = unique_stale_destination(stale_root / rel_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        try:
            shutil.move(str(old_path), str(dest))
            moved_roots.append(old_path)
            print(f"  🗄️  过期归档: {old_path} -> {dest}")
        except Exception as e:
            print(f"  ⚠️ 过期文件归档失败: {old_path} ({e})")


def get_page_title(page):
    """从 page 对象中提取标题"""
    properties = page.get("properties", {})

    # 尝试几种常见的 title 字段名
    for title_field in ["title", "Name", "名前", "名称"]:
        prop = properties.get(title_field, {})
        if prop:
            title_data = prop.get("title", [])
            if title_data:
                return rich_text_to_plain_text(title_data)

    # 对于 database item，尝试第一个 title 类型的属性
    for prop_name, prop_data in properties.items():
        if prop_data.get("type") == "title":
            title_list = prop_data.get("title", [])
            if title_list:
                return rich_text_to_plain_text(title_list)

    return "Untitled"


def get_database_title(database):
    """从 database 对象中提取标题"""
    title_data = database.get("title", [])
    if title_data:
        return rich_text_to_plain_text(title_data)
    return "Untitled"


def yaml_value(value):
    """生成安全的 YAML 字符串标量。"""
    return json.dumps("" if value is None else str(value), ensure_ascii=False)


def markdown_path(path):
    """统一 Markdown 链接里的路径分隔符。"""
    return str(path).replace(os.sep, "/")


def relative_markdown_link(target, current_dir):
    """生成相对当前 Markdown 文件目录的链接。"""
    return markdown_path(os.path.relpath(str(target), str(current_dir)))


def escape_table_cell(text):
    """避免表格单元格中的换行和竖线破坏 Markdown 表格。"""
    return text.replace("\n", "<br>").replace("|", "\\|")


def render_table(block, indent=0):
    """渲染 Notion table block。"""
    indent_str = indent_to_str(indent)
    table_rows = get_block_children(block["id"])
    if not table_rows:
        return "\n"

    md = []
    header = table_rows[0]
    header_cells = header.get("table_row", {}).get("cells", [])
    header_texts = [escape_table_cell(rich_text_to_md(c)) for c in header_cells]
    md.append(f"{indent_str}| {' | '.join(header_texts)} |\n")
    md.append(f"{indent_str}|{'|'.join([' --- '] * len(header_texts))}|\n")

    for row in table_rows[1:]:
        cells = row.get("table_row", {}).get("cells", [])
        cell_texts = [escape_table_cell(rich_text_to_md(c)) for c in cells]
        md.append(f"{indent_str}| {' | '.join(cell_texts)} |\n")

    md.append("\n")
    return "".join(md)


MD_LIST_ITEM_RE = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+")


LIST_ITEM_BLOCK_TYPES = ("bulleted_list_item", "numbered_list_item", "to_do")


def join_markdown_blocks(chunks):
    """拼接块级 Markdown：普通块之间空一行；连续列表项之间只换行。

    Notion 里每个 paragraph/heading 都是独立 block，直接把各行首尾相连会让
    Markdown 把相邻段落合并成一段，所以这里统一补齐块之间的空行。
    """
    parts = []
    prev_is_list = False
    for chunk in chunks:
        core = (chunk or "").strip("\n")
        if not core.strip():
            continue
        first_line = core.split("\n", 1)[0]
        is_list = bool(MD_LIST_ITEM_RE.match(first_line))
        if parts:
            parts.append("\n" if (is_list and prev_is_list) else "\n\n")
        parts.append(core)
        prev_is_list = is_list
    if not parts:
        return ""
    return "".join(parts) + "\n"


def child_indent_for_block(block_type, indent, marker_width):
    """计算一个 block 的各级子块应使用的缩进。

    - 列表项（bulleted/numbered/to_do）：子块缩进 = 父缩进 + 标记宽度（`1. ` = 3，`- ` = 2），
      这样 Markdown 才能把子块识别为该列表项的内容（CommonMark 要求子块缩进不小于标记宽度）。
    - Layout 容器（分栏/同步块等）：不增加缩进，内容平铺。
    - 其它块：子块比父块多缩进一级（2 空格）。
    indent 可以是整数（层级）或字符串（已经是精确的空格前缀）。
    """
    if block_type in LIST_ITEM_BLOCK_TYPES:
        current = indent_to_str(indent)
        width = marker_width if marker_width else 3
        return current + " " * width
    if isinstance(indent, str):
        if block_type in LAYOUT_CONTAINER_BLOCKS:
            return indent
        return indent + "  "
    if block_type in LAYOUT_CONTAINER_BLOCKS:
        return indent
    return indent + 1


def item_marker_width(block_type):
    """列表项的 Markdown 标记宽度：`1. ` = 3，`- ` = 2。"""
    if block_type == "numbered_list_item":
        return 3
    return 2


def render_blocks(blocks, output_dir, page_id, current_dir, indent=0, visited=None, depth=0, old_items=None, planned=None, force_rewrite_ids=None, collected=None, child_parent_dir=None):
    """递归渲染一组 Notion blocks。"""
    chunks = [
        render_block(block, output_dir, page_id, current_dir, indent, visited, depth, old_items, planned, force_rewrite_ids, collected, child_parent_dir)
        for block in blocks
    ]
    chunks = merge_list_continuations(chunks)
    return join_markdown_blocks(chunks)


def render_block(block, output_dir, page_id, current_dir, indent=0, visited=None, depth=0, old_items=None, planned=None, force_rewrite_ids=None, collected=None, child_parent_dir=None):
    """递归渲染单个 Notion block。"""
    block_type = block.get("type")
    b_data = block.get(block_type, {})
    indent_str = indent_to_str(indent)
    child_parent_dir = child_parent_dir or current_dir
    planned = planned if planned is not None else {}
    force_rewrite_ids = force_rewrite_ids or set()

    if block_type == "child_page":
        child_id = block["id"]
        title = normalize_text_whitespace(b_data.get("title", "untitled")) or "untitled"
        relayout_planned_child(child_id, title, "page", page_id, "page_id", output_dir, planned, child_parent_dir)
        child_result = sync_page(child_id, output_dir, visited, old_items, planned, force_rewrite_ids, depth + 1)
        if collected is not None:
            collected.update(child_result)
        child_info = child_result.get(child_id) or planned.get(child_id)
        if child_info:
            title = child_info.get("title", title)
            link = relative_markdown_link(child_info["file"], current_dir)
        else:
            safe_title = sanitize_filename(title)
            safe_title = truncate_filename(safe_title, 60)
            expected_path = child_parent_dir / f"{safe_title}.md"
            link = relative_markdown_link(expected_path, current_dir)
        return f"{indent_str}- [{title}]({link})\n"

    if block_type == "child_database":
        db_id = block["id"]
        title = normalize_text_whitespace(b_data.get("title", "untitled")) or "untitled"
        relayout_planned_child(db_id, title, "database", page_id, "page_id", output_dir, planned, child_parent_dir)
        db_result = sync_database(db_id, output_dir, visited, old_items, planned, force_rewrite_ids, depth + 1)
        if collected is not None:
            collected.update(db_result)
        db_info = db_result.get(db_id) or planned.get(db_id)
        if db_info:
            link = relative_markdown_link(db_info["file"], current_dir)
            return f"{indent_str}- [Database: {title}]({link})\n"
        return f"{indent_str}- Database: {title}\n"

    if block_type == "link_to_page":
        # 页内链接（提及/别名）：指向其他 page 或 database
        target_type = b_data.get("type") or "page_id"
        target_id = b_data.get(target_type)
        if not target_id:
            return ""
        target_entry = planned.get(target_id)
        if target_entry and target_entry.get("file"):
            title = target_entry.get("title") or target_id
            link = relative_markdown_link(target_entry["file"], current_dir)
            return f"{indent_str}- [{title}]({link})\n"
        path = f"databases/{target_id}" if target_type == "database_id" else f"pages/{target_id}"
        target_obj = notion_get(path)
        if target_obj and not is_notion_trashed(target_obj):
            title = get_database_title(target_obj) if target_type == "database_id" else get_page_title(target_obj)
            link = target_obj.get("url") or f"https://www.notion.so/{target_id.replace('-', '')}"
        else:
            title = target_id
            link = f"https://www.notion.so/{target_id.replace('-', '')}"
        return f"{indent_str}- [{title}]({link})\n"

    if block_type == "table":
        return render_table(block, indent)

    if block_type == "synced_block":
        # 同步块（含引用）按原始块内容就地展开，与 Notion 中的显示位置一致
        children = get_synced_block_children(block)
        return render_blocks(children, output_dir, page_id, current_dir, indent, visited, depth, old_items, planned, force_rewrite_ids, collected, child_parent_dir)

    if block_type == "toggle":
        text = rich_text_to_md(b_data.get("rich_text", []))
        children = get_block_children(block["id"]) if block.get("has_children") else []
        toggle_child_indent = indent_to_str(indent) + "  "
        inner = render_blocks(children, output_dir, page_id, current_dir, toggle_child_indent, visited, depth, old_items, planned, force_rewrite_ids, collected, child_parent_dir)
        if inner:
            return f"{indent_str}<details>\n{indent_str}<summary>{text}</summary>\n\n{inner}{indent_str}</details>\n"
        return f"{indent_str}<details>\n{indent_str}<summary>{text}</summary>\n{indent_str}</details>\n"

    md = block_to_md(block, indent=indent, output_dir=output_dir, page_id=page_id, current_dir=current_dir)

    if block.get("has_children"):
        children = get_block_children(block["id"])
        child_indent = child_indent_for_block(block_type, indent, item_marker_width(block_type))
        child_md = render_blocks(children, output_dir, page_id, current_dir, child_indent, visited, depth, old_items, planned, force_rewrite_ids, collected, child_parent_dir)
        if block_type in LIST_ITEM_BLOCK_TYPES and child_md:
            # 列表项带子块：与子块之间空一行，子块再按标记宽度缩进，渲染为嵌套在 <li> 内的块
            md = md.rstrip("\n") + "\n\n" + child_md
        else:
            md += child_md

    return md


def reindent_chunk(chunk, extra):
    """给已渲染好的块级 Markdown 的每一行加缩进前缀（空行保持为空）。"""
    if not chunk or not extra:
        return chunk
    lines = chunk.split("\n")
    out = []
    for ln in lines:
        out.append(ln if not ln.strip() else extra + ln)
    return "\n".join(out)


def merge_list_continuations(chunks):
    """把夹在连续列表项之间的图片等块收进前一个列表项，避免列表被打断重新编号。

    Notion 里常见「编号项 → 图片 → 编号项 → 图片」的排布（图片是页面级 block，
    不是列表项的子块），第一个编号项和第二个编号项在 Notion 里仍是同一个有序列表。
    但 Markdown 里列表项之间夹一个顶层图片会让列表断开，第二个列表重新从 1 开始编号。
    这里把位于两个连续列表项之间的非列表块缩进到前一个列表项的标记宽度，作为其内容保留在原位置，
    渲染后编号保持连续、图片位置不变。
    """
    if not chunks:
        return chunks
    result = list(chunks)
    for idx in range(1, len(result) - 1):
        prev_chunk = result[idx - 1]
        cur_chunk = result[idx]
        next_chunk = result[idx + 1]
        if not prev_chunk or not cur_chunk or not next_chunk:
            continue
        prev_line = prev_chunk.lstrip().split("\n", 1)[0]
        next_line = next_chunk.lstrip().split("\n", 1)[0]
        if not (MD_LIST_ITEM_RE.match(prev_line) and MD_LIST_ITEM_RE.match(next_line)):
            continue
        cur_line = cur_chunk.lstrip().split("\n", 1)[0]
        if MD_LIST_ITEM_RE.match(cur_line):
            continue
        if cur_chunk.strip().startswith("#"):
            continue
        # 只处理「顶层的」非列表块；如果已经被缩进（属于上一项子块）就跳过
        if cur_chunk.startswith(" ") or cur_chunk.startswith("\t"):
            continue
        m = MD_LIST_ITEM_RE.match(prev_chunk)
        width = len(m.group(0)) if m else 3
        result[idx] = reindent_chunk(cur_chunk, " " * width)
    return result


# ============================================================
# 页面同步核心逻辑
# ============================================================

def sync_page(page_id, output_dir, visited=None, old_items=None, planned=None, force_rewrite_ids=None, depth=0):
    """
    递归同步一个 Notion 页面及其所有子页面

    返回: dict {page_id: {"file": 文件路径, "title": 标题, "last_edited": 时间戳}}
    """
    if visited is None:
        visited = set()
    old_items = old_items or {}
    planned = planned if planned is not None else {}
    force_rewrite_ids = force_rewrite_ids or set()

    with VISITED_LOCK:
        if page_id in visited:
            return {}
        visited.add(page_id)

    result = {}
    entry = planned.get(page_id)
    if not entry:
        entry = planned_child_entry(page_id, "Untitled", "page", None, None, output_dir, planned, output_dir / "_orphans")

    if can_reuse_entry(entry, old_items, force_rewrite_ids, verify_remote=True):
        print(f"{'  ' * depth}⏭️  {entry['title']}（未修改）")
        return {page_id: entry}

    # 获取页面信息：search 结果里已经带有完整的 page 对象（properties/icon/url 等），直接复用，省一次请求
    page = cached_object(page_id)
    if not page:
        page = notion_get(f"pages/{page_id}")
    if not page:
        return result
    if is_notion_trashed(page):
        print(f"{'  ' * depth}🚫 跳过回收站页面: {page_id}")
        return result

    title = entry.get("title") or get_page_title(page)
    filepath = Path(entry["file"])
    child_dir = filepath.with_suffix("")

    last_edited = entry.get("last_edited") or page.get("last_edited_time", "")

    print(f"{'  ' * depth}📄 {title}")

    # 获取页面 icon/cover
    icon = page.get("icon") or {}
    icon_text = ""
    if icon.get("type") == "emoji":
        icon_text = icon["emoji"]

    # 构建 Markdown
    md_lines = []

    # YAML frontmatter
    created_time = page.get("created_time", "")
    url = page.get("url", "")
    md_lines.append("---\n")
    md_lines.append(f"title: {yaml_value(title)}\n")

    if icon_text:
        md_lines.append(f"icon: {yaml_value(icon_text)}\n")

    md_lines.append(f"notion_id: {yaml_value(page_id)}\n")
    md_lines.append(f"created: {yaml_value(created_time)}\n")
    md_lines.append(f"last_edited: {yaml_value(last_edited)}\n")
    md_lines.append(f"url: {yaml_value(url)}\n")
    md_lines.append("---\n\n")

    # 大标题
    heading_line = f"{icon_text} {title}" if icon_text else title
    md_lines.append(f"# {heading_line}\n\n")

    # 获取子 block 内容
    blocks = get_block_children(page_id)
    if blocks:
        md_lines.append(render_blocks(blocks, output_dir, page_id, filepath.parent, visited=visited, depth=depth, old_items=old_items, planned=planned, force_rewrite_ids=force_rewrite_ids, collected=result, child_parent_dir=child_dir))

    # 写文件
    filepath.parent.mkdir(parents=True, exist_ok=True)
    with open(filepath, "w", encoding="utf-8") as f:
        f.writelines(md_lines)

    entry.update({
        "title": title,
        "last_edited": last_edited,
        "url": page.get("url", entry.get("url", "")),
        "file": str(filepath.resolve()),
        "path": markdown_path(os.path.relpath(str(filepath), str(output_dir))),
    })
    result[page_id] = entry

    return result


def sync_database_row(row, db_title, db_dir, output_dir, visited=None, old_items=None, planned=None, force_rewrite_ids=None, depth=0):
    """同步 database 中的一条记录。"""
    result = {}
    indent = "  " * depth
    old_items = old_items or {}
    planned = planned if planned is not None else {}
    force_rewrite_ids = force_rewrite_ids or set()
    visited = visited if visited is not None else set()
    row_id = row["id"]
    if is_notion_trashed(row):
        print(f"{indent}  🚫 跳过回收站条目: {row_id}")
        return result

    row_title = get_page_title(row)
    parent_id = search_item_parent_id(row)
    entry = relayout_planned_child(row_id, row_title, "page", parent_id, "database_id", output_dir, planned, db_dir)
    filepath = Path(entry["file"])
    child_dir = filepath.with_suffix("")

    if can_reuse_entry(entry, old_items, force_rewrite_ids, verify_remote=True):
        print(f"{indent}  ⏭️  {entry['title']}（未修改）")
        return {row_id: entry}

    md_lines = []
    last_edited = entry.get("last_edited") or row.get("last_edited_time", "")
    created = row.get("created_time", "")
    url = row.get("url", "")

    md_lines.append("---\n")
    md_lines.append(f"title: {yaml_value(row_title)}\n")
    md_lines.append(f"notion_id: {yaml_value(row_id)}\n")
    md_lines.append(f"database: {yaml_value(db_title)}\n")
    md_lines.append(f"created: {yaml_value(created)}\n")
    md_lines.append(f"last_edited: {yaml_value(last_edited)}\n")
    md_lines.append(f"url: {yaml_value(url)}\n")
    md_lines.append("---\n\n")

    md_lines.append(f"# {row_title}\n\n")

    properties = row.get("properties", {})
    md_lines.append("## 属性\n\n")
    for prop_name, prop_value in properties.items():
        prop_type = prop_value.get("type", "unknown")
        value = ""

        if prop_type == "title":
            value = rich_text_to_md(prop_value.get("title", []))
        elif prop_type == "rich_text":
            value = rich_text_to_md(prop_value.get("rich_text", []))
        elif prop_type == "number":
            value = str(prop_value.get("number", ""))
        elif prop_type == "select":
            select = prop_value.get("select")
            value = select["name"] if select else ""
        elif prop_type == "multi_select":
            items = prop_value.get("multi_select", [])
            value = ", ".join(s["name"] for s in items)
        elif prop_type == "date":
            date = prop_value.get("date")
            if date:
                value = f"{date.get('start', '')} → {date.get('end', '')}"
        elif prop_type == "checkbox":
            value = "✅" if prop_value.get("checkbox") else ""
        elif prop_type == "url":
            value = prop_value.get("url", "")
        elif prop_type == "email":
            value = prop_value.get("email", "")
        elif prop_type == "phone_number":
            value = prop_value.get("phone_number", "")
        elif prop_type == "status":
            status = prop_value.get("status")
            value = status["name"] if status else ""
        elif prop_type == "people":
            people = prop_value.get("people", [])
            value = ", ".join(
                p.get("name", p["id"][:8]) for p in people
            )
        elif prop_type == "files":
            files = prop_value.get("files", [])
            file_links = []
            for f in files:
                name = f.get("name", "file")
                if f.get("type") == "external":
                    file_links.append(f"[{name}]({f['external']['url']})")
                elif f.get("type") == "file":
                    file_links.append(f"[{name}]({f['file']['url']})")
            value = ", ".join(file_links)
        elif prop_type == "relation":
            relations = prop_value.get("relation", [])
            value = ", ".join(r["id"][:8] for r in relations)
        elif prop_type == "rollup":
            value = f"[rollup]"
        elif prop_type == "formula":
            formula = prop_value.get("formula", {})
            formula_type = formula.get("type")
            value = str(formula.get(formula_type, ""))

        display_name = str(prop_name).strip()
        if value and display_name:
            # 属性名首尾空白会让 **名称 ** 无法被 Markdown 识别为加粗，统一去掉
            md_lines.append(f"- **{display_name}**: {value}\n")
        elif value:
            md_lines.append(f"- {value}\n")

    blocks = get_block_children(row_id)
    if blocks:
        md_lines.append("\n## 内容\n\n")
        md_lines.append(render_blocks(blocks, output_dir, row_id, db_dir, visited=visited, depth=depth, old_items=old_items, planned=planned, force_rewrite_ids=force_rewrite_ids, collected=result, child_parent_dir=child_dir))

    filepath.parent.mkdir(parents=True, exist_ok=True)
    with open(filepath, "w", encoding="utf-8") as f:
        f.writelines(md_lines)

    entry.update({
        "title": row_title,
        "last_edited": last_edited,
        "url": row.get("url", entry.get("url", "")),
        "file": str(filepath.resolve()),
        "path": markdown_path(os.path.relpath(str(filepath), str(output_dir))),
    })
    result[row_id] = entry

    return result


def write_database_index(filepath, entry, row_entries, output_dir):
    """为数据库目录生成一个同名 Markdown 入口文件。"""
    filepath = Path(filepath)
    filepath.parent.mkdir(parents=True, exist_ok=True)

    title = entry.get("title") or "Untitled"
    md_lines = []
    md_lines.append("---\n")
    md_lines.append(f"title: {yaml_value(title)}\n")
    md_lines.append("type: database\n")
    md_lines.append(f"notion_id: {yaml_value(entry.get('id', ''))}\n")
    md_lines.append(f"last_edited: {yaml_value(entry.get('last_edited', ''))}\n")
    md_lines.append(f"url: {yaml_value(entry.get('url', ''))}\n")
    md_lines.append("---\n\n")

    md_lines.append(f"# {title}\n\n")
    md_lines.append("## 条目\n\n")

    rows = [row for row in row_entries if row and row.get("file")]
    if rows:
        for row in rows:
            link = relative_markdown_link(row["file"], filepath.parent)
            md_lines.append(f"- [{row.get('title') or 'Untitled'}]({link})\n")
    else:
        md_lines.append("_暂无条目_\n")

    with open(filepath, "w", encoding="utf-8") as f:
        f.writelines(md_lines)

    entry.update({
        "file": str(filepath.resolve()),
        "path": markdown_path(os.path.relpath(str(filepath), str(output_dir))),
    })


def sync_database(db_id, output_dir, visited=None, old_items=None, planned=None, force_rewrite_ids=None, depth=0):
    """
    同步一个 Database 中的所有条目为独立的 Markdown 文件
    """
    result = {}
    indent = "  " * depth
    old_items = old_items or {}
    planned = planned if planned is not None else {}
    force_rewrite_ids = force_rewrite_ids or set()
    visited = visited if visited is not None else set()

    with VISITED_LOCK:
        if db_id in visited:
            return {}
        visited.add(db_id)

    entry = planned.get(db_id)
    if not entry:
        db = notion_get(f"databases/{db_id}")
        if not db or is_notion_trashed(db):
            return result
        db_title = get_database_title(db)
        entry = planned_child_entry(db_id, db_title, "database", None, None, output_dir, planned, output_dir / "_orphans")
        entry["last_edited"] = db.get("last_edited_time", "")
        entry["url"] = db.get("url", "")
    db_title = entry["title"]
    db_file = Path(entry["file"])
    db_dir = database_content_dir(entry)
    db_dir.mkdir(parents=True, exist_ok=True)

    print(f"{indent}🗄️  Database: {db_title}")

    # 查询所有条目
    has_more = True
    start_cursor = None
    row_entries = []

    while has_more:
        body = {"page_size": 100}
        if start_cursor:
            body["start_cursor"] = start_cursor

        data = notion_post(f"databases/{db_id}/query", body)
        if not data:
            break

        rows = data.get("results", [])
        if rows:
            for row in rows:
                remember_object(row)
            workers = max(1, min(MAX_WORKERS, len(rows)))
            with ThreadPoolExecutor(max_workers=workers) as executor:
                futures = {
                    executor.submit(
                        sync_database_row,
                        row,
                        db_title,
                        db_dir,
                        output_dir,
                        visited,
                        old_items,
                        planned,
                        force_rewrite_ids,
                        depth,
                    ): row["id"]
                    for row in rows
                }
                synced_rows = {}
                for future in as_completed(futures):
                    row_id = futures[future]
                    try:
                        row_result = future.result()
                        result.update(row_result)
                        if row_id in row_result:
                            synced_rows[row_id] = row_result[row_id]
                    except Exception as e:
                        print(f"{indent}  ⚠️ 数据库条目同步失败: {e}")
                for row in rows:
                    row_entry = synced_rows.get(row["id"]) or planned.get(row["id"])
                    if row_entry:
                        row_entries.append(row_entry)

        has_more = data.get("has_more", False)
        start_cursor = data.get("next_cursor")

    write_database_index(db_file, entry, row_entries, output_dir)
    result[db_id] = entry

    return result


def sync_search_item(item, output_dir, visited, old_items=None, planned=None, force_rewrite_ids=None):
    """同步 search 返回的一个页面或数据库。"""
    obj_type = item.get("object", "")
    obj_id = item["id"]

    if obj_type == "page":
        return sync_page(obj_id, output_dir, visited, old_items, planned, force_rewrite_ids)

    if obj_type == "database":
        result = sync_database(obj_id, output_dir, visited, old_items, planned, force_rewrite_ids)
        with VISITED_LOCK:
            for rid in result:
                visited.add(rid)
        return result

    return {}


def should_sync_planned_entry(entry, planned, planned_databases):
    """Return True when this planned object must be an explicit sync entry."""
    obj_type = entry.get("object_type")
    parent_type = entry.get("parent_type")
    parent_id = entry.get("parent_id")
    parent_entry = planned.get(parent_id)

    if obj_type == "database":
        return entry.get("from_search", True)
    if parent_type == "page_id":
        if parent_entry and not parent_entry.get("from_search", True):
            return True
        return parent_id not in planned
    if parent_type == "database_id":
        if parent_entry and not parent_entry.get("from_search", True):
            return True
        return parent_id not in planned_databases
    return True


def sync_planned_entry(entry, output_dir, visited, old_items=None, planned=None, force_rewrite_ids=None):
    """Sync a planned object without relying on raw search parent metadata."""
    obj_type = entry.get("object_type", "")
    obj_id = entry["id"]

    if obj_type == "page":
        return sync_page(obj_id, output_dir, visited, old_items, planned, force_rewrite_ids)

    if obj_type == "database":
        result = sync_database(obj_id, output_dir, visited, old_items, planned, force_rewrite_ids)
        with VISITED_LOCK:
            for rid in result:
                visited.add(rid)
        return result

    return {}


def search_item_parent_id(item):
    """从 Notion search 结果中提取父对象 ID。"""
    parent = item.get("parent") or {}
    parent_type = parent.get("type")
    if not parent_type:
        return None
    return parent.get(parent_type)


def is_nested_search_item(item, search_ids):
    """判断 search 结果是否已经会被父页面或父数据库递归同步。"""
    parent = item.get("parent") or {}
    parent_type = parent.get("type")
    if parent_type in ("page_id", "database_id"):
        return True

    parent_id = search_item_parent_id(item)
    return bool(parent_id and parent_id in search_ids)


def build_current_items(planned, all_results, old_items, force_rewrite_ids):
    """Build the manifest/index set, excluding trashed objects and children of skipped parents."""
    current_items = {}
    resolving = set()

    def include_entry(obj_id):
        if obj_id in current_items:
            return True
        if obj_id in resolving:
            return False

        entry = planned.get(obj_id)
        if not entry:
            return False

        resolving.add(obj_id)
        parent_type = entry.get("parent_type")
        parent_id = entry.get("parent_id")
        if parent_type in ("page_id", "database_id") and parent_id in planned:
            if not include_entry(parent_id):
                resolving.remove(obj_id)
                return False

        is_current = (
            obj_id in all_results
            or (
                not entry.get("from_search", True)
                and remote_object_available(entry)
            )
            or can_reuse_entry(entry, old_items, force_rewrite_ids, verify_remote=True)
        )
        if is_current:
            current_items[obj_id] = entry

        resolving.remove(obj_id)
        return is_current

    for obj_id in planned:
        include_entry(obj_id)

    return current_items


def get_index_page(output_dir, all_pages):
    """生成索引页 index.md"""
    md_lines = ["# Notion 同步索引\n\n"]
    md_lines.append(f"*同步时间: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}*\n\n")
    md_lines.append(f"*页面总数: {len(all_pages)}*\n\n")

    md_lines.append("## 页面列表\n\n")

    # 按最后编辑时间排序（倒序）
    sorted_pages = sorted(
        all_pages.items(),
        key=lambda x: x[1].get("last_edited", ""),
        reverse=True,
    )

    for page_id, info in sorted_pages:
        rel_path = markdown_path(os.path.relpath(info["file"], str(output_dir)))
        md_lines.append(f"- [{info['title']}]({rel_path})  \n")

    index_path = output_dir / "index.md"
    with open(index_path, "w", encoding="utf-8") as f:
        f.writelines(md_lines)

    print(f"\n📑 索引文件: {index_path}")


# ============================================================
# 执行入口
# ============================================================

def main():
    global NOTION_TOKEN, OUTPUT_DIR, REQUEST_DELAY, REQUEST_TIMEOUT, MAX_WORKERS, DOWNLOAD_IMAGES, IMAGE_DOWNLOAD_RETRIES

    config = load_config()

    NOTION_TOKEN = config.get("notion_token", NOTION_TOKEN)
    OUTPUT_DIR = config.get("output_dir", OUTPUT_DIR)
    REQUEST_DELAY = float(config.get("request_delay", REQUEST_DELAY))
    REQUEST_TIMEOUT = float(config.get("request_timeout", REQUEST_TIMEOUT))
    MAX_WORKERS = int(config.get("max_workers", MAX_WORKERS))
    DOWNLOAD_IMAGES = bool(config.get("download_images", DOWNLOAD_IMAGES))
    IMAGE_DOWNLOAD_RETRIES = int(config.get("image_download_retries", IMAGE_DOWNLOAD_RETRIES))

    parser = argparse.ArgumentParser(description="Notion → 本地 Markdown 同步")
    parser.add_argument("--output", default=OUTPUT_DIR, help="输出目录")
    parser.add_argument("--token", default=NOTION_TOKEN, help="Notion API Token（覆盖配置文件）")
    parser.add_argument("--delay", type=float, default=REQUEST_DELAY, help="请求间隔（秒）")
    parser.add_argument("--workers", type=int, default=MAX_WORKERS, help="并发任务数量")
    args = parser.parse_args()

    NOTION_TOKEN = args.token
    update_headers()
    OUTPUT_DIR = args.output
    REQUEST_DELAY = args.delay
    MAX_WORKERS = max(1, args.workers)

    if not NOTION_TOKEN or NOTION_TOKEN == "ntn_你的Token":
        print("=" * 60)
        print("❌ 请先设置 Notion API Token！")
        print()
        print(f"  方式一：复制 {CONFIG_FILE.with_name('config.example.json')} 为 {CONFIG_FILE} 并填写 notion_token")
        print("  方式二：运行命令参数 --token \"你的Token\"")
        print()
        print("  获取 Token: https://www.notion.so/my-integrations")
        print("=" * 60)
        sys.exit(1)

    output_dir = Path(OUTPUT_DIR).resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    old_items = load_sync_manifest(output_dir)

    print("🚀 开始同步 Notion 工作区...")
    print(f"📂 输出目录: {output_dir.resolve()}")
    print(f"🧵 并发任务: {MAX_WORKERS}")
    print()

    # 搜索所有页面
    print("🔍 搜索工作区页面...")
    all_pages_data = get_all_pages()
    trashed_count = sum(1 for item in all_pages_data if is_notion_trashed(item))
    all_pages_data = [
        item for item in all_pages_data
        if not is_notion_trashed(item)
    ]
    if trashed_count:
        print(f"🚫 已过滤 {trashed_count} 个回收站/归档对象")
    print(f"✅ 搜索到 {len(all_pages_data)} 个可同步页面/数据库\n")

    planned = build_path_plan(output_dir, all_pages_data)
    force_rewrite_ids = changed_or_moved_ids(planned, old_items)
    print(f"🧭 路径规划: {len(planned)} 个对象，需刷新: {len(force_rewrite_ids)}")

    all_results = {}
    visited = set()
    planned_databases = {
        obj_id for obj_id, entry in planned.items()
        if entry.get("object_type") == "database"
    }
    sync_items = [
        entry for entry in planned.values()
        if should_sync_planned_entry(entry, planned, planned_databases)
    ]

    print(f"🌳 本次调度: {len(sync_items)} 个入口对象")

    workers = max(1, min(MAX_WORKERS, len(sync_items) or 1))
    with ThreadPoolExecutor(max_workers=workers) as executor:
        futures = [
            executor.submit(sync_planned_entry, item, output_dir, visited, old_items, planned, force_rewrite_ids)
            for item in sync_items
        ]
        for future in as_completed(futures):
            try:
                result = future.result()
                all_results.update(result)
                with VISITED_LOCK:
                    visited.update(result.keys())
            except Exception as e:
                print(f"  ⚠️ 同步任务失败: {e}")

    current_items = build_current_items(planned, all_results, old_items, force_rewrite_ids)
    archive_stale_entries(output_dir, old_items, current_items)
    save_sync_manifest(output_dir, current_items)

    print(f"\n{'=' * 40}")
    print(f"✅ 同步完成!")
    print(f"📄 页面/条目: {len(current_items)}")
    print(f"📁 输出目录: {output_dir.resolve()}")

    # 生成索引
    get_index_page(output_dir, current_items)


if __name__ == "__main__":
    main()
