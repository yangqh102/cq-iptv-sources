#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""重庆移动 IPTV 直播源自动更新脚本。

流程：抓取上游单播源 -> 整理分类 -> (可选) 探测可用性 -> 生成 dist 产物 -> 刷新 README 统计块 -> 为 README 订阅地址补加速前缀。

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

    # 5. 生成 dist（本次运行统一时间，供 m3u 注释与 README 统计块共用）
    run_time = now_text()
    write_m3u(dist_dir / "cmcc_cq_unicast.m3u", unicast, run_time)
    write_m3u(dist_dir / "cmcc_cq_multicast.m3u", multicast, run_time)
    write_m3u(
        dist_dir / "cmcc_cq_all.m3u",
        sort_entries(dedup_by_url(unicast + multicast)),
        run_time,
    )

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

    # 7. 为 README 订阅地址补加速前缀（幂等，可重复运行）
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
        "[DONE] 单播 %d 条，组播 %d 条 -> %s"
        % (len(unicast), len(multicast), dist_dir)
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


def cmd_scan(args, config: dict) -> int:
    multicast_path = ROOT / config.get("multicast_file", "sources/cmcc_cq_multicast.txt")
    known = {url_last_octet(url) for _, url in parse_multicast(multicast_path)}
    known.discard(None)

    hosts = [str(host) for host in ipaddress.ip_network(args.segment, strict=False).hosts()]
    if args.only_free:
        hosts = [h for h in hosts if url_last_octet("rtp://%s:%d" % (h, args.port)) not in known]

    print("[scan] 网段 %s 端口 %d 共 %d 个地址（清单已有 %d 条）"
          % (args.segment, args.port, len(hosts), len(known)))

    alive: list[dict] = []
    dead = 0
    for idx, ip in enumerate(hosts, 1):
        res = probe_multicast(ip, args.port, args.timeout, args.min_bytes)
        if res["error"]:
            print("  [%d/%d] %s 错误：%s" % (idx, len(hosts), ip, res["error"]))
            if "bind" in res["error"]:
                print("[scan] 端口绑定失败，请检查端口占用或权限不足")
                return 2
            continue
        if res["alive"]:
            alive.append(res)
            tag = "已知" if url_last_octet("rtp://%s:%d" % (ip, args.port)) in known else "新增"
            print("  [%d/%d] %s 有流 %dB %.1fkbps [%s]"
                  % (idx, len(hosts), ip, res["bytes"], res["kbps"], tag))
        else:
            dead += 1
    print("[scan] 有流 %d 个，无流 %d 个" % (len(alive), dead))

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
        fh.write("# 网段：%s 端口：%d 超时：%ss 阈值：%dB\n"
                 % (args.segment, args.port, args.timeout, args.min_bytes))
        fh.write("# 有流地址 %d 个，其中新增 %d 个\n" % (len(alive), len(new_items)))
        for name, url in new_items:
            fh.write("%s,%s\n" % (name, url))
    print("[scan] 新增候选 %d 条 -> %s" % (len(new_items), args.out))
    for name, url in new_items:
        print("  + %s  %s" % (name, url))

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

    scan = sub.add_parser("scan", help="扫描组播网段，探测有流地址")
    scan.add_argument("--segment", default=collect_cfg.get("segment", DEFAULT_SEGMENT))
    scan.add_argument("--port", type=int, default=collect_cfg.get("port", DEFAULT_PORT))
    scan.add_argument("--timeout", type=float, default=collect_cfg.get("probe_timeout", 2.0))
    scan.add_argument("--min-bytes", type=int, default=collect_cfg.get("min_bytes", 8000))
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
