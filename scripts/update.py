#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""重庆移动 IPTV 直播源自动更新脚本。

流程：抓取上游单播源 -> 整理分类 -> 同频道多线路聚合 -> (可选) 探测可用性 -> 生成 dist 产物 -> 刷新 README 统计块 -> 为 README 订阅地址补加速前缀。

零第三方依赖，仅使用 Python 3.9+ 标准库。

发布产物固定三个：
    dist/cmcc_cq_unicast.m3u      单播
    dist/cmcc_cq_multicast.m3u    组播
    dist/cmcc_cq_all.m3u          单播 + 组播合并

用法：
    python scripts/update.py                  # 抓取 + 探测（家宽下使用）
    python scripts/update.py --no-check       # 抓取但不探测（CI 环境使用）
    python scripts/update.py collect scan     # 扫描组播网段，找出清单外的频道
    python scripts/update.py collect import --url <外部清单地址>
    python scripts/update.py collect merge --from-file sources/discovered_multicast.txt --apply
"""

from __future__ import annotations

import argparse
import ipaddress
import json
import re
import socket
import struct
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parent.parent

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)

GROUP_CCTV = "央视"
GROUP_SATELLITE = "卫视"
GROUP_LOCAL = "重庆本地"
GROUP_OTHER = "其他"
GROUP_ORDER = [GROUP_CCTV, GROUP_SATELLITE, GROUP_LOCAL, GROUP_OTHER]

UPDATE_NOTE_PREFIX = "# 更新时间："

STATS_BEGIN = "<!-- STATS:BEGIN -->"
STATS_END = "<!-- STATS:END -->"

RAW_SUB_BASE = "https://raw.githubusercontent.com/yangqh102/cq-iptv-sources/main/dist/"

BEIJING = timezone(timedelta(hours=8))

MULTICAST_LINE_RE = re.compile(r"^(?P<name>.+?)\s*,\s*(?P<url>rtp://\S+)\s*$")

RESOLUTION_FILE = "sources/channel_resolution.json"

# 名称尾部标记：线路标记、画质/备用/测试标记，会逐层剥离得到「基准频道名」
LINE_TAG_RE = re.compile(r"\s*[·・]\s*线路\s*\d+\s*$")
NAME_MARK_RE = re.compile(
    r"(?:[（(【\[](?:备|备用|备线|测试|测试源|测试信号)[)）】\]]|UHD|FHD|HD|8K|4K|高清|超清|标清)\s*$",
    re.IGNORECASE,
)
# CCTV 编号统一：CCTV-1 / CCTV 1 / CCTV01 -> CCTV1，CCTV5+ 保留加号
CCTV_RE = re.compile(r"^CCTV[\s\-_·]*0*(\d{1,3})\s*(\+)?", re.IGNORECASE)
NAME_EDGE_CHARS = " \t-·_、｜|"

# 同分辨率时编码优先级：h264 优于 hevc，其余（含未知）排在后面
CODEC_RANK = {"h264": 0, "avc": 0, "h265": 1, "hevc": 1}
CODEC_RANK_UNKNOWN = 2

RESOLUTION_4K = 2160
RESOLUTION_HD = 1080

# 同分辨率档内选择「胜者线路」的优先规则，由 config.json 的 lines.prefer 指定
PREFER_DEFAULT = "h264_then_multicast"
PREFER_ORDERS = {
    "h264_then_multicast": ("codec", "rtp", "order"),
    "multicast_then_h264": ("rtp", "codec", "order"),
    "order": ("order",),
}

# 线路来源类型：组播（rtp）与单播（http）在 all 清单中各自独立去重、并存输出
SOURCE_MULTICAST = "multicast"
SOURCE_UNICAST = "unicast"
SOURCE_ORDER = (SOURCE_MULTICAST, SOURCE_UNICAST)
# 同一频道组播与单播并存且重名时，给单播线路追加的后缀
SUFFIX_UNICAST = "(单播)"


# --------------------------------------------------------------------------- #
# 配置
# --------------------------------------------------------------------------- #
def load_config(path: Path) -> dict:
    with path.open("r", encoding="utf-8") as fh:
        return json.load(fh)


# --------------------------------------------------------------------------- #
# 抓取与解析
# --------------------------------------------------------------------------- #
def fetch_text(url: str, timeout: float) -> str:
    """抓取文本，失败抛异常。"""
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
    for enc in ("utf-8", "gb18030"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def normalize_url(url: str) -> str:
    """上游文件被截断时（URL 以 & 结尾），补上 stbId=3；已有 stbId= 的不动。"""
    url = url.strip()
    if url.endswith("&"):
        if "stbid=" not in url.lower():
            url += "stbId=3"
    return url


def parse_m3u(text: str) -> list[tuple[str, str]]:
    """解析 m3u：名称取 #EXTINF 行最后一个逗号之后，紧邻下一行必须是 http 链接。"""
    entries: list[tuple[str, str]] = []
    pending_name: str | None = None

    for raw in text.splitlines():
        line = raw.strip().lstrip("\ufeff")
        if not line:
            continue

        if line.upper().startswith("#EXTINF"):
            if "," in line:
                pending_name = line.rsplit(",", 1)[1].strip()
            else:
                pending_name = ""
            continue

        if line.startswith("#"):
            continue

        if pending_name is None:
            continue

        if line.lower().startswith("http"):
            entries.append((pending_name or "未命名", normalize_url(line)))

        pending_name = None

    return entries


def parse_multicast(path: Path) -> list[tuple[str, str]]:
    """读取组播清单：每行 `名称,rtp://ip:port`，容忍空行与 # 注释。"""
    entries: list[tuple[str, str]] = []
    if not path.exists():
        return entries

    for raw in path.read_text(encoding="utf-8-sig").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue

        matched = MULTICAST_LINE_RE.match(line)
        if matched:
            entries.append((matched.group("name").strip(), matched.group("url").strip()))
            continue

        parts = line.split(",", 1)
        if len(parts) == 2 and parts[1].strip().lower().startswith("rtp://"):
            entries.append((parts[0].strip(), parts[1].strip()))

    return entries


def dedup_by_url(entries: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """以 URL 为键去重，保留首次出现的顺序。"""
    seen: set[str] = set()
    result: list[tuple[str, str]] = []
    for name, url in entries:
        key = url.strip()
        if key in seen:
            continue
        seen.add(key)
        result.append((name, key))
    return result


# --------------------------------------------------------------------------- #
# 频道名归一 / 分辨率表 / 多线路聚合
# --------------------------------------------------------------------------- #
def clean_name(text: str) -> str:
    """去掉首尾空白与 - · _ 等连接符号。"""
    return text.strip().strip(NAME_EDGE_CHARS).strip()


def normalize_channel_name(name: str) -> str:
    """归一为「基准频道名」：剥离线路标记与画质/备用/测试标记，统一 CCTV 编号。

    例：`CCTV5+HD(备)` -> `CCTV5+`；`重庆卫视4K(备)` -> `重庆卫视`；
        `CCTV-1` / `CCTV 1` -> `CCTV1`；`云南卫视 ·线路2` -> `云南卫视`。
    归一结果同时用于分组、tvg-id 与多线路聚合，不改变播放名称。
    """
    original = str(name or "")
    text = LINE_TAG_RE.sub("", original)
    for _ in range(6):  # 逐层剥离：`重庆卫视4K(备)` 先掉「(备)」再掉「4K」
        trimmed = clean_name(NAME_MARK_RE.sub("", text))
        if trimmed == text:
            break
        text = trimmed
    text = clean_name(text)

    matched = CCTV_RE.match(text)
    if matched:
        tail = text[matched.end():].strip()
        text = "CCTV%d%s%s" % (
            int(matched.group(1)),
            "+" if matched.group(2) else "",
            tail,
        )
    return text or clean_name(original) or original.strip()


def load_resolution_table(path: Path | None = None) -> dict[str, dict]:
    """读取离线分辨率表 sources/channel_resolution.json。

    表结构：{"_comment": ..., "urls": {"<完整URL>": {"w":宽, "h":高, "codec":编码}}}。
    该表由本地实测生成，CI 使用 --no-check 时只读本地文件、不联网探测；
    文件缺失或损坏时返回空表，全部按「未知分辨率」兜底。
    """
    target = Path(path) if path else (ROOT / RESOLUTION_FILE)
    if not target.exists():
        print("[WARN] 未找到分辨率表 %s，全部按未知分辨率处理" % target, file=sys.stderr)
        return {}
    try:
        data = json.loads(target.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        print(
            "[WARN] 分辨率表读取失败 %s（%s），全部按未知分辨率处理" % (target, exc),
            file=sys.stderr,
        )
        return {}
    urls = data.get("urls") if isinstance(data, dict) else None
    if not isinstance(urls, dict):
        return {}
    return {
        str(key).strip(): value
        for key, value in urls.items()
        if isinstance(value, dict)
    }


def split_url_key(url: str) -> str:
    """取「协议 + 主机 + 路径」作为宽松匹配键，忽略查询串差异。"""
    text = str(url or "").strip()
    parsed = urlsplit(text)
    if not parsed.scheme or not parsed.netloc:
        return text
    return "%s://%s%s" % (parsed.scheme, parsed.netloc, parsed.path)


def build_resolution_index(
    table: dict[str, dict]
) -> tuple[dict[str, dict], dict[str, dict]]:
    """把分辨率表编译成 (精确索引, 宽松索引)，宽松索引忽略查询串差异。"""
    exact: dict[str, dict] = {}
    loose: dict[str, dict] = {}
    for key, value in table.items():
        exact[key] = value
        loose.setdefault(split_url_key(key), value)
    return exact, loose


def resolution_of(url: str, exact: dict[str, dict], loose: dict[str, dict]) -> dict:
    """查某条线路的分辨率信息，表里没有则返回空字典（视为未知）。"""
    return exact.get(str(url).strip()) or loose.get(split_url_key(url)) or {}


def resolution_height(info: dict) -> int:
    """取分辨率高度（像素），未知返回 0。"""
    try:
        return int(info.get("h") or 0)
    except (TypeError, ValueError):
        return 0


def codec_rank(info: dict) -> int:
    """编码优先级：h264 优于 hevc，未知编码排最后。"""
    return CODEC_RANK.get(str(info.get("codec") or "").lower(), CODEC_RANK_UNKNOWN)


def spec_label(base_name: str, height: int) -> str:
    """按分辨率给主线路加规格后缀：2160 -> ` 4K`（带前置空格），1080 -> `HD`，其余不加。

    4K 前缀空格是为了避免与频道编号粘连（`CCTV16 4K` 而不是 `CCTV164K`）；
    HD 维持紧凑写法（`CCTV1HD`），与既有清单保持一致。
    """
    upper = base_name.upper()
    if height >= RESOLUTION_4K:
        return "" if "4K" in upper else " 4K"
    if height >= RESOLUTION_HD:
        return "" if upper.endswith("HD") else "HD"
    return ""


def channel_base(name: str) -> str:
    """显示名 -> 基准频道名（写 tvg-id 用）：先剥离 `(单播)` 来源后缀再归一。"""
    text = str(name).strip()
    if text.endswith(SUFFIX_UNICAST):
        text = text[: -len(SUFFIX_UNICAST)].strip()
    return normalize_channel_name(text)


def prefer_key(url: str, info: dict, prefer: str) -> tuple[int, ...]:
    """同分辨率档内选「胜者线路」的比较键，键越小越优先。

    - `h264_then_multicast`（默认）：编码 h264 优先 > 组播 rtp 优先 > 原清单顺序；
    - `multicast_then_h264`：组播 rtp 优先 > 编码 h264 优先 > 原清单顺序；
    - `order`：完全按原清单顺序。
    未知取值退回默认规则。
    """
    order = PREFER_ORDERS.get(prefer) or PREFER_ORDERS[PREFER_DEFAULT]
    key: list[int] = []
    for token in order:
        if token == "codec":
            key.append(codec_rank(info))
        elif token == "rtp":
            key.append(0 if str(url).strip().lower().startswith("rtp") else 1)
        else:  # "order" 占位，实际由调用处的原下标体现
            key.append(0)
    return tuple(key)


def source_of(url: str) -> str:
    """判定线路来源类型：rtp/udp 视为组播，其余 http(s) 视为单播。"""
    text = str(url).strip().lower()
    if text.startswith("rtp://") or text.startswith("udp://"):
        return SOURCE_MULTICAST
    return SOURCE_UNICAST


def _aggregate_bucket(
    base: str,
    lines: list[tuple[str, str]],
    infos: list[dict],
    collapse: bool,
    prefer: str,
) -> list[tuple[str, str, int, int]]:
    """单个"频道 + 来源类型"桶内部的聚合。

    返回 [(显示名, URL, 分辨率高度, 桶内原始下标)]，供上层做跨桶统一排序与命名。
    """
    ranked = sorted(
        range(len(lines)),
        key=lambda i: (
            -resolution_height(infos[i]),
            codec_rank(infos[i]),
            i,
        ),
    )
    if not collapse:
        primary = base + spec_label(base, resolution_height(infos[ranked[0]]))
        return [
            (
                primary if rank == 0 else "%s ·线路%d" % (primary, rank + 1),
                lines[idx][1],
                resolution_height(infos[idx]),
                idx,
            )
            for rank, idx in enumerate(ranked)
        ]

    # 按分辨率档分组（档位从高到低），每档用 prefer 规则选出唯一胜者
    heights = sorted({resolution_height(infos[i]) for i in ranked}, reverse=True)
    picked: list[tuple[str, str, int, int]] = []
    for height in heights:
        candidates = [i for i in ranked if resolution_height(infos[i]) == height]
        best = min(
            candidates,
            key=lambda i: prefer_key(lines[i][1], infos[i], prefer) + (i,),
        )
        picked.append(
            (base + spec_label(base, height), lines[best][1], height, best)
        )
    return picked


def aggregate_lines(
    entries: list[tuple[str, str]],
    exact: dict[str, dict],
    loose: dict[str, dict],
    collapse: bool = True,
    prefer: str = PREFER_DEFAULT,
    cross_source: bool = False,
) -> list[tuple[str, str]]:
    """同节目多线路聚合：按基准频道名分组，组内按分辨率排序后决定保留哪些线路。

    - 排序：分辨率降序（2160 > 1080 > 720/576 > 未知）> h264 优于 hevc > 原清单顺序；
    - `cross_source=False`（默认，用于 all 清单）：桶按「基准频道名 + 来源类型」
      （rtp 组播 / http 单播）划分，各桶内部独立按分辨率档去重，组播与单播同时保留，
      互不删除；同一频道内统一按分辨率降序排列，分辨率相同时组播在前、再按原清单顺序；
    - `cross_source=True`：跨来源全合并，同一分辨率档在组播与单播之间只留一条；
    - `collapse=True`（默认）：同一分辨率档只留 1 条（编码 h264 优先 > 组播 rtp 优先 >
      原顺序），不同分辨率档各自保留，全部输出；名称 = 基准名 + 该档规格后缀；
    - `collapse=False`：保留全部线路，第 1 条为主线路名 + 规格后缀，其余 ` ·线路N`；
    - 单播线路与同频道的组播线路重名时追加 `(单播)` 后缀（后缀只看名称是否冲突，
      与最终排列位置无关）。
    """
    groups: dict[str, dict[str, list[tuple[str, str]]]] = {}
    order: list[str] = []
    for name, url in entries:
        base = normalize_channel_name(name)
        if base not in groups:
            groups[base] = {src: [] for src in SOURCE_ORDER}
            order.append(base)
        groups[base][source_of(url)].append((name, url))

    result: list[tuple[str, str]] = []
    for base in order:
        buckets = groups[base]
        if cross_source:
            plans = [(None, [item for src in SOURCE_ORDER for item in buckets[src]])]
        else:
            plans = [(src, buckets[src]) for src in SOURCE_ORDER if buckets[src]]

        # 1) 各桶内部先聚合，得到候选线路（含分辨率高度、桶内原始下标、来源）
        rendered: list[list] = []
        for src, lines in plans:
            infos = [resolution_of(url, exact, loose) for _, url in lines]
            for name, url, height, seq in _aggregate_bucket(
                base, lines, infos, collapse, prefer
            ):
                rendered.append([name, url, height, seq, source_of(url)])

        # 2) 命名：(单播) 后缀只看是否与同频道组播线路重名，与输出位置无关
        multicast_names = {item[0] for item in rendered if item[4] == SOURCE_MULTICAST}
        used: set[str] = set()
        for item in rendered:
            candidate = item[0]
            if candidate in multicast_names and item[4] == SOURCE_UNICAST:
                candidate = candidate + SUFFIX_UNICAST
            fallback = candidate
            seq = 2
            while candidate in used:  # 极端同名兜底：追加序号避免歧义
                candidate = "%s(%d)" % (fallback, seq)
                seq += 1
            used.add(candidate)
            item[0] = candidate

        # 3) 同一频道内按「分辨率降序 > 组播优先 > 原清单顺序」统一排序
        rendered.sort(
            key=lambda item: (
                -item[2],
                SOURCE_ORDER.index(item[4]),
                item[3],
            )
        )
        result.extend((item[0], item[1]) for item in rendered)
    return result


# --------------------------------------------------------------------------- #
# 分类
# --------------------------------------------------------------------------- #
def classify(name: str) -> str:
    upper = name.upper()
    if upper.startswith("CCTV") or upper.startswith("CGTN"):
        return GROUP_CCTV
    if "卫视" in name:
        return GROUP_SATELLITE
    if name.startswith("重庆") or "CQTV" in upper:
        return GROUP_LOCAL
    return GROUP_OTHER


def sort_entries(entries: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """按 央视 -> 卫视 -> 重庆本地 -> 其他 排序，组内保持原始顺序。"""
    index = {group: i for i, group in enumerate(GROUP_ORDER)}
    return sorted(entries, key=lambda item: index[classify(normalize_channel_name(item[0]))])


# --------------------------------------------------------------------------- #
# 探测
# --------------------------------------------------------------------------- #
def probe(url: str, timeout: float, magic: str) -> bool:
    """GET 前 512 字节，判断是否以 magic 开头；任何异常均判失效。"""
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            head = resp.read(512)
    except Exception:  # noqa: BLE001 - 网络异常一律判定失效
        return False
    return head.lstrip().startswith(magic.encode("utf-8"))


# --------------------------------------------------------------------------- #
# 输出
# --------------------------------------------------------------------------- #
def now_text() -> str:
    """返回本次运行的统一时间文本（北京时间），供 m3u 注释与 README 统计块共用。"""
    return datetime.now(BEIJING).strftime("%Y-%m-%d %H:%M:%S")


def write_m3u(
    path: Path, entries: list[tuple[str, str]], updated_at: str | None = None
) -> None:
    """写出 m3u：首行 #EXTM3U，第二行为更新时间注释（updated_at 为空则省略）。

    每条 #EXTINF 带 tvg-id（基准频道名，供播放器做台标/节目单匹配）与 group-title。
    """
    lines = ["#EXTM3U"]
    if updated_at:
        lines.append("%s%s（北京时间）" % (UPDATE_NOTE_PREFIX, updated_at))
    for name, url in entries:
        base = channel_base(name)
        lines.append(
            '#EXTINF:-1 tvg-id="%s" group-title="%s",%s' % (base, classify(base), name)
        )
        lines.append(url)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="\n") as fh:
        fh.write("\n".join(lines) + "\n")


def group_counts(entries: list[tuple[str, str]]) -> dict[str, int]:
    counts = {group: 0 for group in GROUP_ORDER}
    for name, _ in entries:
        counts[classify(name)] += 1
    return counts


def render_stats(
    checked: bool,
    total: int,
    alive: int,
    multicast_total: int,
    counts: dict[str, int],
    mcast_counts: dict[str, int] | None = None,
    updated_at: str | None = None,
) -> str:
    now = updated_at or now_text()
    if checked:
        unicast_line = "单播：可用 **%d** / 总数 %d" % (alive, total)
    else:
        unicast_line = "单播：**未探测**，共 %d 条" % total

    lines = [
        STATS_BEGIN,
        "",
        "> 更新时间：%s（北京时间）  " % now,
        "> %s  " % unicast_line,
        "> 组播：**%d** 条" % multicast_total,
        "",
        "| 分组 | 单播 | 组播 |",
        "| --- | ---: | ---: |",
    ]

    mcast_counts = mcast_counts or {}
    for group in GROUP_ORDER:
        lines.append(
            "| %s | %d | %d |"
            % (group, counts.get(group, 0), mcast_counts.get(group, 0))
        )
    lines.append("")
    lines.append(STATS_END)
    return "\n".join(lines)


def update_readme(path: Path, stats_block: str) -> bool:
    if not path.exists():
        return False
    text = path.read_text(encoding="utf-8")
    pattern = re.compile(
        re.escape(STATS_BEGIN) + r".*?" + re.escape(STATS_END), re.DOTALL
    )
    if not pattern.search(text):
        return False
    new_text = pattern.sub(lambda _m: stats_block, text, count=1)
    with path.open("w", encoding="utf-8", newline="\n") as fh:
        fh.write(new_text)
    return True


def ensure_proxy_prefix(text: str, prefix: str) -> str:
    """为 README 中的 dist 订阅地址补加速前缀，已带前缀的不重复叠加。

    按行扫描：命中裸链接 RAW_SUB_BASE 且其前方未紧接 prefix 时补上 prefix；
    已带 prefix 的保持原样；其余文本与换行原样保留。prefix 为空时不改动任何内容。
    """
    if not prefix or RAW_SUB_BASE not in text:
        return text
    out_lines: list[str] = []
    for line in text.splitlines(keepends=True):
        pieces: list[str] = []
        idx = 0
        while True:
            pos = line.find(RAW_SUB_BASE, idx)
            if pos == -1:
                pieces.append(line[idx:])
                break
            pieces.append(line[idx:pos])
            if not line[:pos].endswith(prefix):
                pieces.append(prefix)
            pieces.append(RAW_SUB_BASE)
            idx = pos + len(RAW_SUB_BASE)
        out_lines.append("".join(pieces))
    return "".join(out_lines)


# --------------------------------------------------------------------------- #
# 主流程
# --------------------------------------------------------------------------- #
def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="更新重庆移动 IPTV 直播源（单播抓取 + 组播整理）"
    )
    parser.add_argument(
        "--check", dest="check", action="store_true", help="探测单播可用性（默认开启）"
    )
    parser.add_argument(
        "--no-check",
        dest="check",
        action="store_false",
        help="跳过探测，保留全部条目（CI 环境使用）",
    )
    parser.set_defaults(check=True)
    parser.add_argument("--timeout", type=float, default=None, help="探测超时秒数")
    parser.add_argument("--workers", type=int, default=None, help="探测并发数")
    parser.add_argument(
        "--out",
        default=None,
        metavar="DIR",
        help="输出目录，覆盖 config.json 的 dist_dir（默认 dist）",
    )
    args = parser.parse_args(argv)

    config = load_config(ROOT / "config.json")
    check_cfg = config.get("check", {})
    timeout = float(args.timeout if args.timeout is not None else check_cfg.get("timeout", 8))
    workers = int(args.workers if args.workers is not None else check_cfg.get("workers", 24))
    magic = check_cfg.get("magic", "#EXTM3U")

    dist_dir = ROOT / (args.out or config.get("dist_dir", "dist"))
    dist_dir.mkdir(parents=True, exist_ok=True)
    fallback = dist_dir / "cmcc_cq_unicast.m3u"

    # 1. 抓取单播源
    unicast: list[tuple[str, str]] = []
    for source in config.get("unicast_sources", []):
        try:
            text = fetch_text(source, timeout=max(timeout, 10))
        except Exception as exc:  # noqa: BLE001
            print("[WARN] 抓取失败 %s (%s)" % (source, exc), file=sys.stderr)
            continue

        parsed = parse_m3u(text)
        if parsed:
            unicast = parsed
            print("[INFO] 采用单播源：%s（%d 条）" % (source, len(parsed)))
            break
        print("[WARN] 解析为空 %s" % source, file=sys.stderr)

    # 2. 全部失败则回退到旧清单
    if not unicast:
        if fallback.exists():
            unicast = parse_m3u(fallback.read_text(encoding="utf-8-sig"))
            print(
                "[WARN] 所有上游源均不可用，沿用 %s 中的旧清单（%d 条）"
                % (fallback, len(unicast)),
                file=sys.stderr,
            )
        else:
            print("[ERROR] 无可用单播源，且无兜底文件 %s" % fallback, file=sys.stderr)
            return 1

    unicast = dedup_by_url(unicast)
    unicast = sort_entries(unicast)

    # 3. 组播
    multicast = parse_multicast(ROOT / config.get("multicast_file", "sources/cmcc_cq_multicast.txt"))
    multicast = dedup_by_url(multicast)
    multicast = sort_entries(multicast)

    # 4. 探测
    alive = 0
    if args.check and unicast:
        with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
            futures = [pool.submit(probe, url, timeout, magic) for _, url in unicast]
            results = [f.result() for f in futures]
        alive = sum(1 for ok in results if ok)
        kept = [item for item, ok in zip(unicast, results) if ok]
        print("[INFO] 探测完成：可用 %d / 总数 %d" % (alive, len(unicast)))
        if kept:
            unicast = kept
        else:
            print(
                "[WARN] 探测后无可用条目（可能不在重庆移动网络内），保留原清单以免误删",
                file=sys.stderr,
            )

    # 5. 同节目多线路聚合：分辨率降序；同分辨率只留一条，不同分辨率档全部保留
    lines_cfg = config.get("lines") or {}
    collapse = bool(lines_cfg.get("collapse_same_resolution", True))
    prefer = str(lines_cfg.get("prefer") or PREFER_DEFAULT)
    if prefer not in PREFER_ORDERS:
        print(
            "[WARN] lines.prefer=%r 未支持，回退到 %s" % (prefer, PREFER_DEFAULT),
            file=sys.stderr,
        )
        prefer = PREFER_DEFAULT
    res_exact, res_loose = build_resolution_index(load_resolution_table())
    combined = sort_entries(dedup_by_url(unicast + multicast))
    unicast_lines = aggregate_lines(unicast, res_exact, res_loose, collapse, prefer)
    multicast_lines = aggregate_lines(multicast, res_exact, res_loose, collapse, prefer)
    all_lines = aggregate_lines(
        combined, res_exact, res_loose, collapse, prefer, cross_source=False
    )
    print(
        "[INFO] 多线路聚合（%s，prefer=%s，all 清单按来源分桶）：单播 %d 频道 / %d 条，组播 %d 频道 / %d 条，合并 %d 频道 / %d 条"
        % (
            "同分辨率合并" if collapse else "保留全部线路",
            prefer,
            len({channel_base(name) for name, _ in unicast_lines}),
            len(unicast_lines),
            len({channel_base(name) for name, _ in multicast_lines}),
            len(multicast_lines),
            len({channel_base(name) for name, _ in all_lines}),
            len(all_lines),
        )
    )
    if not collapse and (
        len(unicast_lines), len(multicast_lines), len(all_lines)
    ) != (len(unicast), len(multicast), len(combined)):
        print("[WARN] 聚合前后条目数不一致，请检查 aggregate_lines", file=sys.stderr)
    if len({name for name, _ in unicast_lines}) != len(unicast_lines) or len(
        {name for name, _ in multicast_lines}
    ) != len(multicast_lines):
        print("[WARN] 单播/组播清单内出现重名频道，请检查线路命名", file=sys.stderr)

    # 6. 生成 dist（本次运行统一时间，供 m3u 注释与 README 统计块共用）
    run_time = now_text()
    write_m3u(dist_dir / "cmcc_cq_unicast.m3u", unicast_lines, run_time)
    write_m3u(dist_dir / "cmcc_cq_multicast.m3u", multicast_lines, run_time)
    write_m3u(dist_dir / "cmcc_cq_all.m3u", all_lines, run_time)

    # 7. 刷新 README 统计块（按实际写出的清单条目统计，聚合去重后的数字）
    stats = render_stats(
        checked=bool(args.check),
        total=len(unicast_lines),
        alive=alive if args.check else 0,
        multicast_total=len(multicast_lines),
        counts=group_counts(unicast_lines),
        mcast_counts=group_counts(multicast_lines),
        updated_at=run_time,
    )
    readme = ROOT / "README.md"
    if update_readme(readme, stats):
        print("[INFO] README 统计块已刷新")
    else:
        print("[WARN] README 中未找到 STATS 标记，跳过刷新", file=sys.stderr)

    # 8. 为 README 订阅地址补加速前缀（幂等，可重复运行）
    proxy_prefix = str(config.get("proxy_prefix") or "")
    if readme.exists():
        text = readme.read_text(encoding="utf-8")
        new_text = ensure_proxy_prefix(text, proxy_prefix)
        if new_text != text:
            with readme.open("w", encoding="utf-8", newline="\n") as fh:
                fh.write(new_text)
        if proxy_prefix:
            print("[INFO] README 订阅地址已应用 gh-proxy 前缀")

    print(
        "[DONE] 单播 %d 条，组播 %d 条，合并 %d 条 -> %s"
        % (len(unicast_lines), len(multicast_lines), len(all_lines), dist_dir)
    )
    return 0


# --------------------------------------------------------------------------- #
# 频道采集（collect 子命令）：扫描组播网段 / 导入外部清单 / 合并进主清单
# --------------------------------------------------------------------------- #
DEFAULT_SEGMENT = "239.253.112.0/24"
DEFAULT_PORT = 9000
DEFAULT_COLLECT_OUT = "sources/discovered_multicast.txt"
NAME_MAP_FILE = "sources/channel_name_map.txt"
PLACEHOLDER_PREFIX = "待命名_"
# 扫描只能判定「有码流」，画面为以下状态的地址不纳入清单
IGNORED_NAMES = {"无画面", "无信号", "黑屏", "彩条"}
# 命名表里标记为「待确认」的地址：抓不到视频帧或台标无法判断，暂不并入清单
UNRESOLVED_NAMES = {"待确认"}

RTP_URL_RE = re.compile(r"(?:rtp|udp)://(\d{1,3}(?:\.\d{1,3}){3}):(\d{2,5})")


def is_skip_name(name: str) -> bool:
    return name in IGNORED_NAMES or name in UNRESOLVED_NAMES


def load_name_map(rel_path: str = NAME_MAP_FILE) -> dict[int, str]:
    """读取 IP 末位 -> 频道名 的命名表，格式 `IP末位,频道名`。"""
    path = ROOT / rel_path
    mapping: dict[int, str] = {}
    if not path.exists():
        return mapping
    for raw in path.read_text(encoding="utf-8-sig").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "," not in line:
            continue
        key, name = line.split(",", 1)
        key, name = key.strip(), name.strip()
        if not key.isdigit():
            continue
        mapping[int(key)] = name
    return mapping


def url_last_octet(url: str) -> int | None:
    matched = RTP_URL_RE.search(url)
    if not matched:
        return None
    try:
        return int(matched.group(1).split(".")[-1])
    except ValueError:
        return None


def read_channel_file(path: Path) -> list[tuple[str, str]]:
    """读取 name,url 或 m3u 形式的清单文件，返回 [(name, url)]。"""
    if not path.exists():
        return []
    return read_channel_file_text(path.read_text(encoding="utf-8-sig"))


def probe_multicast(
    ip: str, port: int, timeout: float, min_bytes: int, min_packets: int = 10
) -> dict:
    """加入组播组并尝试收流，判断该地址是否有码流。"""
    result = {"ip": ip, "port": port, "alive": False, "bytes": 0, "packets": 0,
              "kbps": 0.0, "error": ""}
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        sock.bind(("", port))
    except OSError as exc:
        sock.close()
        result["error"] = "bind %d 失败: %s" % (port, exc)
        return result

    mreq = struct.pack("4s4s", socket.inet_aton(ip), socket.inet_aton("0.0.0.0"))
    try:
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)
    except OSError as exc:
        sock.close()
        result["error"] = "加入组播失败: %s" % exc
        return result

    sock.settimeout(0.5)
    start = time.time()
    total = 0
    packets = 0
    try:
        while time.time() - start < timeout:
            if total >= min_bytes and packets >= min_packets:
                break
            try:
                data, _ = sock.recvfrom(65535)
            except socket.timeout:
                continue
            total += len(data)
            packets += 1
    finally:
        sock.close()

    elapsed = max(time.time() - start, 0.001)
    result.update(bytes=total, packets=packets,
                  kbps=round(total * 8 / elapsed / 1000, 1))
    result["alive"] = total >= min_bytes and packets >= min_packets
    return result


def _drain(sock) -> None:
    """排空接收缓冲，避免上一个组的残留包污染本次判定。"""
    sock.setblocking(False)
    try:
        while True:
            sock.recvfrom(65535)
    except OSError:
        pass
    finally:
        sock.setblocking(True)


def _probe_on_socket(
    sock, ip: str, port: int, timeout: float, min_bytes: int, min_packets: int
) -> dict:
    """在已绑定的 socket 上探测单个组播地址，探测完立即 LEAVE。"""
    result = {"ip": ip, "port": port, "alive": False, "bytes": 0, "packets": 0,
              "kbps": 0.0, "error": ""}
    mreq = struct.pack("4s4s", socket.inet_aton(ip), socket.inet_aton("0.0.0.0"))
    try:
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)
    except OSError as exc:
        result["error"] = "加入组播失败: %s" % exc
        return result
    time.sleep(0.02)
    _drain(sock)
    sock.settimeout(0.5)
    start = time.time()
    total = 0
    packets = 0
    try:
        while time.time() - start < timeout:
            if total >= min_bytes and packets >= min_packets:
                break
            try:
                data, _ = sock.recvfrom(65535)
            except socket.timeout:
                continue
            total += len(data)
            packets += 1
    finally:
        try:
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_DROP_MEMBERSHIP, mreq)
        except OSError:
            pass
    elapsed = max(time.time() - start, 0.001)
    result.update(bytes=total, packets=packets,
                  kbps=round(total * 8 / elapsed / 1000, 1))
    result["alive"] = total >= min_bytes and packets >= min_packets
    return result


def probe_hosts_serial(
    hosts: list[str],
    port: int,
    timeout: float,
    min_bytes: int,
    min_packets: int,
) -> list[dict]:
    """串行探测一批组播地址：复用同一个 socket 逐组 JOIN，探完立即 LEAVE。

    必须串行，原因有两条实测结论：
    1. Windows 下多个 socket 绑同一端口并各自 JOIN 时，内核只把数据包投递给其中
       一个 socket —— 64 并发扫 239.253.112.0/24 时 195 个有流地址只检出 34 个；
    2. 大批量或高频 JOIN（例如一次加入 254 个组）会打满光猫/路由的 IGMP 表项，
       导致整网段组播转发中断，约 90 秒后才自然恢复。
    """
    results: list[dict] = []
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        sock.bind(("", port))
    except OSError as exc:
        sock.close()
        for ip in hosts:
            results.append({"ip": ip, "port": port, "alive": False, "bytes": 0,
                            "packets": 0, "kbps": 0.0,
                            "error": "bind %d 失败: %s" % (port, exc)})
        return results
    try:
        for ip in hosts:
            results.append(
                _probe_on_socket(sock, ip, port, timeout, min_bytes, min_packets))
    finally:
        sock.close()
    return results


def filter_by_segment(
    items: list[tuple[str, str]], segments: list[str], port_hint: int | None
) -> list[tuple[str, str]]:
    nets = [ipaddress.ip_network(seg, strict=False) for seg in segments]
    kept: list[tuple[str, str]] = []
    for name, url in items:
        matched = RTP_URL_RE.search(url)
        if not matched:
            continue
        try:
            addr = ipaddress.ip_address(matched.group(1))
        except ValueError:
            continue
        if not any(addr in net for net in nets):
            continue
        if port_hint and int(matched.group(2)) != port_hint:
            continue
        kept.append((name or PLACEHOLDER_PREFIX + matched.group(1).split(".")[-1], url))
    return kept


def append_channels(path: Path, items: list[tuple[str, str]], dry_run: bool = True) -> int:
    """把候选追加进主清单；URL 或 IP 末位已存在的跳过。"""
    existing = parse_multicast(path)
    known_urls = {url for _, url in existing}
    known_ip = {url_last_octet(url) for _, url in existing}
    added: list[tuple[str, str]] = []
    for name, url in items:
        last = url_last_octet(url)
        if url in known_urls or (last is not None and last in known_ip):
            continue
        added.append((name, url))

    print("[merge] 待追加 %d 条（dry-run=%s）" % (len(added), dry_run))
    for name, url in added:
        print("  + %s  %s" % (name, url))
    if dry_run or not added:
        return len(added)

    lines = path.read_text(encoding="utf-8-sig").splitlines() if path.exists() else []
    while lines and not lines[-1].strip():
        lines.pop()
    for name, url in added:
        lines.append("%s,%s" % (name, url))
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="\n") as fh:
        fh.write("\n".join(lines) + "\n")
    print("[merge] 已写入 %s" % path)
    return len(added)


def parse_segments(raw: list[str] | None, collect_cfg: dict) -> list[str]:
    """解析扫描网段：支持重复传参与逗号分隔；缺省回落到 config.collect。"""
    segments: list[str] = []
    for item in raw or []:
        for part in str(item).replace(";", ",").split(","):
            part = part.strip()
            if part:
                segments.append(part)
    if not segments:
        segments = [str(seg) for seg in (collect_cfg.get("segments") or [])]
    if not segments:
        segments = [str(collect_cfg.get("segment") or DEFAULT_SEGMENT)]
    return segments


def expand_hosts(segments: list[str]) -> list[str]:
    """展开所有网段的可用主机地址。"""
    hosts: list[str] = []
    for seg in segments:
        hosts.extend(str(host) for host in ipaddress.ip_network(seg, strict=False).hosts())
    return hosts


def cmd_scan(args, config: dict) -> int:
    collect_cfg = config.get("collect", {})
    multicast_path = ROOT / config.get("multicast_file", "sources/cmcc_cq_multicast.txt")
    known = {url_last_octet(url) for _, url in parse_multicast(multicast_path)}
    known.discard(None)

    segments = parse_segments(args.segment, collect_cfg)
    port = int(args.port if args.port is not None else collect_cfg.get("port", DEFAULT_PORT))
    timeout = float(args.timeout if args.timeout is not None
                    else collect_cfg.get("probe_timeout", 2.0))
    min_bytes = int(args.min_bytes if args.min_bytes is not None
                     else collect_cfg.get("min_bytes", 8000))
    min_packets = int(args.min_packets if args.min_packets is not None
                       else collect_cfg.get("min_packets", 10))
    # 探测必须串行：多 socket 绑同端口会互相抢包，批量 JOIN 会打挂上游 IGMP 转发。
    workers = 1
    if args.workers and args.workers > 1:
        print("[scan] 忽略 --workers=%d：组播探测只能串行，并行会大量漏检"
              % args.workers)

    # 网络环境校验：先探一个已知有流的对照组。托管 runner 在公网收不到组播，
    # 不加这一步会把整段都判成无流，甚至误清清单。
    verify = (args.verify_group if args.verify_group is not None
              else collect_cfg.get("verify_group", ""))
    if verify:
        ref = probe_multicast(verify, port, max(timeout, 1.5), min_bytes, min_packets)
        if ref["error"]:
            print("[scan][ABORT] 对照组 %s 探测失败：%s" % (verify, ref["error"]))
            return 2
        if not ref["alive"]:
            print("[scan][ABORT] 对照组 %s:%d 收不到码流（%dB / %d 包）。"
                  % (verify, port, ref["bytes"], ref["packets"]))
            print("[scan] 当前环境不在重庆移动组播网络内（如 GitHub 托管 runner），"
                  "扫描结果无意义；已中止，未写入任何文件。")
            print("[scan] 请在家庭宽带本地或自建 self-hosted runner 上执行。")
            return 3
        print("[scan] 环境校验通过：对照组 %s 有流 %dB" % (verify, ref["bytes"]))

    hosts = expand_hosts(segments)
    if args.only_free:
        hosts = [h for h in hosts if url_last_octet("rtp://%s:%d" % (h, port)) not in known]

    print("[scan] 网段 %s 端口 %d 共 %d 个地址（清单已有 %d 条），串行探测，超时 %.1fs"
          % (",".join(segments), port, len(hosts), len(known), timeout))

    started = time.time()
    results = probe_hosts_serial(hosts, port, timeout, min_bytes, min_packets)
    elapsed = time.time() - started

    alive: list[dict] = []
    errors: list[dict] = []
    for res in results:
        if res["error"]:
            errors.append(res)
        elif res["alive"]:
            alive.append(res)

    for res in alive:
        tag = "已知" if url_last_octet("rtp://%s:%d" % (res["ip"], port)) in known else "新增"
        print("  有流 %-16s %dB %.1fkbps [%s]"
              % (res["ip"], res["bytes"], res["kbps"], tag))
    print("[scan] 有流 %d 个，无流 %d 个，错误 %d 个，耗时 %.0fs"
          % (len(alive), len(results) - len(alive) - len(errors), len(errors), elapsed))
    if errors:
        print("[scan] 错误样例：%s -> %s" % (errors[0]["ip"], errors[0]["error"]))
        if "bind" in errors[0]["error"]:
            print("[scan] 端口绑定失败，请检查 %d 端口是否被其他程序占用" % port)
            return 2

    name_map = load_name_map()
    new_items: list[tuple[str, str]] = []
    for res in alive:
        url = "rtp://%s:%d" % (res["ip"], res["port"])
        last = url_last_octet(url)
        if last in known:
            continue
        name = name_map.get(last) or PLACEHOLDER_PREFIX + str(last)
        if is_skip_name(name):
            continue
        new_items.append((name, url))

    out_path = ROOT / args.out
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", encoding="utf-8", newline="\n") as fh:
        fh.write("# 采集时间：%s\n" % time.strftime("%Y-%m-%d %H:%M:%S"))
        fh.write("# 网段：%s 端口：%d 超时：%ss 阈值：%dB/%d包 串行探测\n"
                 % (",".join(segments), port, timeout, min_bytes, min_packets))
        fh.write("# 扫描 %d 个地址，有流 %d 个，其中新增 %d 个\n"
                 % (len(hosts), len(alive), len(new_items)))
        for name, url in new_items:
            fh.write("%s,%s\n" % (name, url))
    print("[scan] 新增候选 %d 条 -> %s" % (len(new_items), args.out))
    for name, url in new_items:
        print("  + %s  %s" % (name, url))

    if args.report:
        report_path = ROOT / args.report
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(
            "# 组播扫描报告\n\n"
            "| 项目 | 值 |\n| --- | --- |\n"
            "| 时间 | %s |\n| 网段 | %s |\n| 端口 | %d |\n"
            "| 探测参数 | 超时 %.1fs，阈值 %dB/%d 包，串行探测 |\n"
            "| 扫描地址 | %d 个 |\n| 有流 | %d 个（清单内 %d，新增 %d） |\n"
            "| 无流 | %d 个 |\n| 错误 | %d 个 |\n| 耗时 | %.0f 秒 |\n"
            % (time.strftime("%Y-%m-%d %H:%M:%S"), ",".join(segments), port,
               timeout, min_bytes, min_packets,
               len(hosts), len(alive), len(alive) - len(new_items), len(new_items),
               len(results) - len(alive) - len(errors), len(errors), elapsed),
            encoding="utf-8",
        )
        print("[scan] 扫描报告已写入 %s" % args.report)

    if args.apply and new_items:
        append_channels(multicast_path, new_items, dry_run=False)
    return 0


def cmd_import(args, config: dict) -> int:
    collect_cfg = config.get("collect", {})
    segments = args.segment_list or collect_cfg.get("segments", [DEFAULT_SEGMENT])
    port_hint = args.port or collect_cfg.get("port", DEFAULT_PORT)

    sources = list(args.url or [])
    if args.config_sources:
        sources += collect_cfg.get("upstream_sources", [])

    collected: list[tuple[str, str]] = []
    for src in sources:
        try:
            if src.lower().startswith(("http://", "https://")):
                text = fetch_text(src, timeout=20)
            else:
                text = (ROOT / src).read_text(encoding="utf-8-sig")
        except Exception as exc:  # noqa: BLE001
            print("[import] 读取失败 %s：%s" % (src, exc))
            continue
        parsed = read_channel_file_text(text)
        kept = filter_by_segment(parsed, segments, port_hint)
        print("[import] %s：解析 %d 条，命中网段 %d 条" % (src, len(parsed), len(kept)))
        collected.extend(kept)

    multicast_path = ROOT / config.get("multicast_file", "sources/cmcc_cq_multicast.txt")
    known_urls = {url for _, url in parse_multicast(multicast_path)}
    new_items: list[tuple[str, str]] = []
    seen = set(known_urls)
    for name, url in collected:
        matched = RTP_URL_RE.search(url)
        if not matched:
            continue
        norm = "rtp://%s:%s" % (matched.group(1), matched.group(2))
        if norm in seen:
            continue
        seen.add(norm)
        new_items.append((name, norm))

    out_path = ROOT / args.out
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", encoding="utf-8", newline="\n") as fh:
        fh.write("# 导入时间：%s\n" % time.strftime("%Y-%m-%d %H:%M:%S"))
        fh.write("# 来源 %d 个，新增 %d 条\n" % (len(sources), len(new_items)))
        for name, url in new_items:
            fh.write("%s,%s\n" % (name, url))
    print("[import] 新增候选 %d 条 -> %s" % (len(new_items), args.out))
    if args.apply and new_items:
        append_channels(multicast_path, new_items, dry_run=False)
    return 0


def read_channel_file_text(text: str) -> list[tuple[str, str]]:
    """从文本内容解析 name,url 或 m3u 形式的清单。"""
    items: list[tuple[str, str]] = []
    pending_name: str | None = None
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.upper().startswith("#EXTINF"):
            pending_name = line.rsplit(",", 1)[1].strip() if "," in line else ""
            continue
        if line.startswith("#"):
            continue
        if line.lower().startswith(("http://", "https://", "rtp://", "udp://", "rtsp://")):
            items.append((pending_name or "", line))
            pending_name = None
            continue
        if "," in line:
            name, url = line.split(",", 1)
            items.append((name.strip(), url.strip()))
            pending_name = None
    return items


def cmd_merge(args, config: dict) -> int:
    multicast_path = ROOT / config.get("multicast_file", "sources/cmcc_cq_multicast.txt")
    src = ROOT / (args.from_file or args.out)
    items = read_channel_file(src)
    if not items:
        print("[merge] 没有可合并的候选文件：%s" % src)
        return 1

    name_map = load_name_map()
    named: list[tuple[str, str]] = []
    dropped = 0
    for name, url in items:
        last = url_last_octet(url)
        if name.startswith(PLACEHOLDER_PREFIX) and last in name_map:
            name = name_map[last]
        if is_skip_name(name):
            dropped += 1
            continue
        named.append((name, url))
    if dropped:
        print("[merge] 跳过无效画面 %d 条" % dropped)
    append_channels(multicast_path, named, dry_run=not args.apply)
    return 0


def build_collect_parser() -> argparse.ArgumentParser:
    config = load_config(ROOT / "config.json")
    collect_cfg = config.get("collect", {})
    multicast_default = config.get("multicast_file", "sources/cmcc_cq_multicast.txt")

    parser = argparse.ArgumentParser(
        prog="update.py collect",
        description="频道采集：扫描组播网段或导入外部清单，扩充 sources 里的频道池",
    )
    sub = parser.add_subparsers(dest="mode", required=True)

    scan = sub.add_parser("scan", help="扫描组播网段，探测有流地址（支持多网段并行全量扫描）")
    scan.add_argument("--segment", action="append",
                      help="扫描网段，可重复传入或用逗号分隔；默认取 config.collect.segments")
    scan.add_argument("--port", type=int, default=None,
                      help="组播端口，默认取 config.collect.port")
    scan.add_argument("--timeout", type=float, default=None,
                      help="单地址探测超时秒数，默认取 config.collect.probe_timeout")
    scan.add_argument("--min-bytes", type=int, default=None,
                      help="判定有流的字节阈值，默认取 config.collect.min_bytes")
    scan.add_argument("--min-packets", type=int, default=None,
                      help="判定有流的包数阈值，默认取 config.collect.min_packets")
    scan.add_argument("--workers", type=int, default=None,
                      help="已废弃：组播探测必须串行，传入大于 1 会被忽略")
    scan.add_argument("--verify-group", default=None,
                      help="扫描前用该已知有流地址校验网络环境；传空字符串跳过校验")
    scan.add_argument("--report", default="", help="扫描报告输出路径（Markdown）")
    scan.add_argument("--only-free", action="store_true", help="只扫主清单里没有的地址")
    scan.add_argument("--out", default=DEFAULT_COLLECT_OUT, help="候选文件输出路径")
    scan.add_argument("--apply", action="store_true", help="扫描后直接并入主清单")
    scan.set_defaults(func=cmd_scan)

    imp = sub.add_parser("import", help="从外部 m3u/txt 导入目标网段频道")
    imp.add_argument("--url", action="append", help="外部清单地址或本地路径（可多次）")
    imp.add_argument("--config-sources", action="store_true",
                     help="同时使用 config.json 的 collect.upstream_sources")
    imp.add_argument("--segment-list", nargs="*", help="允许的网段，默认取 config.collect.segments")
    imp.add_argument("--port", type=int, default=0, help="只保留该端口的地址")
    imp.add_argument("--out", default=DEFAULT_COLLECT_OUT, help="候选文件输出路径")
    imp.add_argument("--apply", action="store_true", help="导入后直接并入主清单")
    imp.set_defaults(func=cmd_import)

    merge = sub.add_parser("merge", help="把候选文件合并进主清单")
    merge.add_argument("--from-file", default="", help="候选文件，默认取 scan/import 的输出")
    merge.add_argument("--out", default=DEFAULT_COLLECT_OUT)
    merge.add_argument("--apply", action="store_true", help="真正写盘（默认 dry-run）")
    merge.set_defaults(func=cmd_merge)

    return parser


def collect_main(argv: list[str]) -> int:
    """collect 子命令入口：`update.py collect scan|import|merge ...`。"""
    if argv and argv[0] == "collect":
        argv = argv[1:]
    args = build_collect_parser().parse_args(argv)
    return args.func(args, load_config(ROOT / "config.json"))


if __name__ == "__main__":
    _argv = sys.argv[1:]
    if _argv and _argv[0] in ("collect", "scan", "import", "merge"):
        sys.exit(collect_main(_argv))
    sys.exit(main())
