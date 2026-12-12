#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""重庆移动 IPTV 直播源自动更新脚本。

流程：抓取上游单播源 -> 整理分类 -> (可选) 探测可用性 -> 生成 dist 产物 -> 刷新 README 统计块。

零第三方依赖，仅使用 Python 3.9+ 标准库。

用法：
    python scripts/update.py                  # 抓取 + 探测（家宽下使用）
    python scripts/update.py --no-check       # 抓取但不探测（CI 环境使用）
    python scripts/update.py --udpxy udpxy.lan:4022
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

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

BEIJING = timezone(timedelta(hours=8))

MULTICAST_LINE_RE = re.compile(r"^(?P<name>.+?)\s*,\s*(?P<url>rtp://\S+)\s*$")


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
    return sorted(entries, key=lambda item: index[classify(item[0])])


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
    """写出 m3u：首行 #EXTM3U，第二行为更新时间注释（updated_at 为空则省略）。"""
    lines = ["#EXTM3U"]
    if updated_at:
        lines.append("%s%s（北京时间）" % (UPDATE_NOTE_PREFIX, updated_at))
    for name, url in entries:
        lines.append('#EXTINF:-1 group-title="%s",%s' % (classify(name), name))
        lines.append(url)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="\n") as fh:
        fh.write("\n".join(lines) + "\n")


def write_txt(path: Path, entries: list[tuple[str, str]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="\n") as fh:
        for name, url in entries:
            fh.write("%s,%s\n" % (name, url))


def rewrite_udpxy(url: str, base: str) -> str:
    """rtp://ip:port -> http://host:port/rtp/ip:port"""
    if not url.lower().startswith("rtp://"):
        return url
    return base + url[len("rtp://"):]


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
    parser.add_argument(
        "--udpxy",
        nargs="?",
        const="__config__",
        default=None,
        help="额外生成 udpxy 版清单，格式 HOST:PORT（如 udpxy.lan:4022）；省略取值时用 config.json 的 udpxy_template",
    )
    args = parser.parse_args(argv)

    config = load_config(ROOT / "config.json")
    check_cfg = config.get("check", {})
    timeout = float(args.timeout if args.timeout is not None else check_cfg.get("timeout", 8))
    workers = int(args.workers if args.workers is not None else check_cfg.get("workers", 24))
    magic = check_cfg.get("magic", "#EXTM3U")

    dist_dir = ROOT / (args.out or config.get("dist_dir", "dist"))
    dist_dir.mkdir(parents=True, exist_ok=True)
    fallback = dist_dir / "cmcc_cq_unicast.txt"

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
            unicast = parse_multicast_like_txt(fallback)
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

    # 5. 生成 dist（本次运行统一时间，供 m3u 注释与 README 统计块共用）
    run_time = now_text()
    write_m3u(dist_dir / "cmcc_cq_unicast.m3u", unicast, run_time)
    write_m3u(dist_dir / "cmcc_cq_multicast.m3u", multicast, run_time)
    write_m3u(
        dist_dir / "cmcc_cq_all.m3u",
        sort_entries(dedup_by_url(unicast + multicast)),
        run_time,
    )
    write_txt(dist_dir / "cmcc_cq_unicast.txt", unicast)

    if args.udpxy:
        if args.udpxy == "__config__":
            base = config.get("udpxy_template", "http://udpxy.lan:4022/rtp/")
            if not base.endswith("/"):
                base += "/"
        else:
            base = "http://%s/rtp/" % args.udpxy.strip()
        udpxy_entries = [(name, rewrite_udpxy(url, base)) for name, url in multicast]
        write_m3u(dist_dir / "cmcc_cq_unicast_udpxy.m3u", udpxy_entries, run_time)
        print("[INFO] 已生成 udpxy 清单（前缀 %s）：%s" % (base, dist_dir / "cmcc_cq_unicast_udpxy.m3u"))

    # 6. 刷新 README 统计块
    stats = render_stats(
        checked=bool(args.check),
        total=len(unicast),
        alive=alive if args.check else 0,
        multicast_total=len(multicast),
        counts=group_counts(unicast),
        mcast_counts=group_counts(multicast),
        updated_at=run_time,
    )
    readme = ROOT / "README.md"
    if update_readme(readme, stats):
        print("[INFO] README 统计块已刷新")
    else:
        print("[WARN] README 中未找到 STATS 标记，跳过刷新", file=sys.stderr)

    print(
        "[DONE] 单播 %d 条，组播 %d 条 -> %s"
        % (len(unicast), len(multicast), dist_dir)
    )
    return 0


def parse_multicast_like_txt(path: Path) -> list[tuple[str, str]]:
    """读取 `名称,URL` 格式的兜底清单。"""
    entries: list[tuple[str, str]] = []
    if not path.exists():
        return entries
    for raw in path.read_text(encoding="utf-8-sig").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split(",", 1)
        if len(parts) != 2:
            continue
        name, url = parts[0].strip(), parts[1].strip()
        if not url:
            continue
        if not url.lower().startswith(("http", "rtp")):
            continue
        entries.append((name or "未命名", normalize_url(url)))
    return entries


if __name__ == "__main__":
    sys.exit(main())
