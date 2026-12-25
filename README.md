# 重庆移动 IPTV 直播源（自动更新）

面向**重庆移动宽带**用户的 IPTV 直播源项目：自动抓取上游单播源、合并手工维护的组播清单，生成可直接订阅的 `m3u` 播放列表，并借 GitHub Actions 每天自动更新。

> 单播源（`http://...m3u8`）只在重庆移动宽带下可达；组播源（`rtp://...`）需处于移动内网并配合 **udpxy / msd_lite** 转单播后才能播放。

---

## 一、项目简介与原理

### 它解决什么问题

IPTV 直播源地址经常变动，手工维护一份清单很快就会失效。本项目把「抓取 → 整理 → 生成 → 提交」整条链路交给脚本与 CI，你只需要订阅一个固定的 GitHub raw 链接，地址永不变，内容每天自动刷新。

### 工作流程

```
上游单播源（多个 CDN 镜像，逐个尝试）
        │  失败则顺延下一个 → 全部失败则沿用 dist 里的旧清单
        ▼
解析 m3u（#EXTINF 名称 + 下一行 URL）
        │  URL 被上游截断（以 & 结尾）自动补 stbId=3
        ▼
按 URL 去重 → 按频道名分组排序
        │
        ├── 组播清单 sources/cmcc_cq_multicast.txt（人工维护，每行 名称,rtp://ip:port）
        ▼
可选可用性探测（--check，仅本地家宽使用）
        ▼
生成 dist/（单播 m3u、组播 m3u、合并 m3u，共三个文件）
        ▼
自动重写本 README 的统计块 → CI 提交推送
```

### 关键设计

| 设计点 | 说明 |
| --- | --- |
| 零第三方依赖 | 只用 Python 标准库（`urllib` / `concurrent.futures` / `argparse` / `re`），Python 3.9+ 直接跑 |
| 多源容错 | `config.json` 里配置多个镜像地址，任一成功即采用；全挂则回退到输出目录内上一版的 `cmcc_cq_unicast.m3u` |
| 探测可开关 | `--check` 只保留探测通过的频道；`--no-check` 全量保留（CI 使用） |
| 不误删 | 探测后若全部失败，脚本会保留原清单并告警，避免一次网络抖动把频道清空 |
| 统计自维护 | 第三节的数据统计块由脚本按 STATS 起止注释标记整段覆盖写入，无需人工更新 |

---

## 二、订阅地址

仓库：`yangqh102/cq-iptv-sources`，分支：`main`

| 文件 | 订阅地址 | 适用场景 |
| --- | --- | --- |
| 单播源 `cmcc_cq_unicast.m3u` | `https://gh-proxy.com/https://raw.githubusercontent.com/yangqh102/cq-iptv-sources/main/dist/cmcc_cq_unicast.m3u` | **首选**。重庆移动宽带家庭网络下直接播放，无需内网和转播服务，电视/盒子/手机都能用 |
| 组播源 `cmcc_cq_multicast.m3u` | `https://gh-proxy.com/https://raw.githubusercontent.com/yangqh102/cq-iptv-sources/main/dist/cmcc_cq_multicast.m3u` | 已在内网跑通 udpxy / msd_lite，且播放器支持 `rtp://` 协议（如部分 Kodi 场景） |
| 合并清单 `cmcc_cq_all.m3u` | `https://gh-proxy.com/https://raw.githubusercontent.com/yangqh102/cq-iptv-sources/main/dist/cmcc_cq_all.m3u` | 单播与组播都想试的场合，一个链接包含全部频道 |

> 上表所有订阅地址已默认走 `gh-proxy.com` 加速；如需直连 `raw.githubusercontent.com`，去掉前缀 `https://gh-proxy.com/` 即可。
> 该前缀由 `scripts/update.py` 每次运行自动维护，可在 `config.json` 的 `proxy_prefix` 字段中修改，或置空以关闭加速前缀。

---

## 三、数据统计

> 本节由 `scripts/update.py` 自动写入，每次运行都会覆盖更新，**请勿手工编辑**标记之间的内容。

<!-- STATS:BEGIN -->

> 更新时间：2026-12-25 08:26:37（北京时间）  
> 单播：**未探测**，共 126 条  
> 组播：**131** 条

| 分组 | 单播 | 组播 |
| --- | ---: | ---: |
| 央视 | 25 | 20 |
| 卫视 | 37 | 41 |
| 重庆本地 | 0 | 10 |
| 其他 | 64 | 60 |

<!-- STATS:END -->

---

## 四、电视端快速开始

手机或电脑先复制对应订阅地址，再按下面的方式导入。推荐顺序：先用**单播**，单播不通再上组播方案。

### TVBox（影视仓 / 蜂蜜影视等衍生版）

1. 打开 TVBox → 进入「设置」→「配置地址」；
2. 把单播订阅地址粘贴到配置地址输入框（部分版本由手机端「推送」写入）；
3. 返回首页，选择「直播」即可看到频道列表。

### Kodi

1. 「设置」→「插件」→ 从库中安装 → 找到 **PVR IPTV Simple Client** 并启用；
2. 打开插件「设置」→「General」→ `M3U Play List URL` 填入单播订阅地址；
3. 「设置」→「PVR 和直播电视」→ 启用「PVR IPTV Simple Client」；
4. 重启 Kodi，进入「电视」→「频道」。

### IPTV Pro（Android 手机 / 电视盒子）

1. 首页「播放列表」→ 右上角「+」→「添加 M3U URL」；
2. 名称随意填，URL 粘贴单播订阅地址，保存；
3. 等待解析完成，进入列表选择频道播放。

### 导入后的注意事项

- 单播地址是 `m3u8`（HLS），播放器需支持 HLS；老旧播放器可能只有声音或黑屏，换 TVBox / Kodi / IPTV Pro 一般正常。
- 频道名后缀是画质规格：`4K` = 2160p、`HD` = 1080p、不带后缀多为 720p/576p；同一频道的不同画质档会各占一条，按画质从高到低排列，卡顿时往下选一档（个别频道未实测分辨率的地址显示为 ` ·线路2`，规则见第十节）。
- 第一次导入解析较慢属正常现象，频道数约一百多，解析完成后会缓存。

---

## 五、重庆本地台与组播转单播

### 为什么需要转单播

`rtp://239.x.x.x:9000` 是组播协议，普通播放器、Wi-Fi 设备基本都不支持，必须在内网有一台设备把组播「接」进来再转成普通 HTTP 流——这就是 udpxy 或 msd_lite 的作用。

### 前提条件

| 环节 | 要求 |
| --- | --- |
| 宽带 | 重庆移动，且已开通 IPTV 业务 |
| 光猫 | IPTV 业务口与内网口打通，组播 VLAN 放通（常见做法是把 IPTV 口与内网口桥接，或让路由器做组播路由转发） |
| 转播服务 | 路由器 / 软路由 / NAS 上运行 udpxy 或 msd_lite（`msd_lite` 端口常见 7088，`udpxy` 常见 4022） |

### 指向固定主机名 udpxy.lan

仓库里的清单是公开的、由 CI 每天自动生成的，不会写死任何私有内网 IP，统一使用固定主机名 `udpxy.lan`：

```
rtp://239.253.112.17:9000  →  http://udpxy.lan:4022/rtp/239.253.112.17:9000
```

为什么用主机名而不是 IP：

- 内网 IP 会被更换：路由器重新分配、换路由器、改网段、光猫重置，`192.168.x.x` 都可能变；写死 IP 的清单会全部失效，而仓库里的文件你也改不了。
- 名字是稳定的：把「名字 → 实际地址」的映射留在你自己的内网，清单只引用名字，换机器、换 IP、换端口都只改绑定。
- 订阅地址人人可用：别人用同一份订阅，各绑各的 `udpxy.lan`，互不影响。

需要区分两类地址：

| 地址 | 是否变化 | 说明 |
| --- | --- | --- |
| `rtp://239.253.112.x:9000` | **不变** | 运营商固定的组播地址，不随家庭网络 IP 变化，因此可以安全地写进仓库清单 |
| `http://udpxy.lan:4022/rtp/...` 中的 `udpxy.lan` | 由你决定 | 只是「哪台设备做转播」的名字，绑定关系在你自己的内网维护 |

### 把 udpxy.lan 绑定到实际地址

三选一即可：

| 做法 | 操作 | 适用 |
| --- | --- | --- |
| 路由器 DHCP 静态分配（推荐） | 先在 DHCP 静态地址 / 地址保留（Address Reservation）里把运行 udpxy 的设备按 MAC 固定 IP，再在路由器的本地域名（Local DNS / Hosts）中新增 `udpxy.lan` → 该 IP | 全网设备自动解析，电视、盒子、手机都不用手工配置 |
| 系统 hosts | 在播放设备上加一行 `192.168.1.100 udpxy.lan`：Windows 为 `C:\Windows\System32\drivers\etc\hosts`，Linux/macOS 为 `/etc/hosts` | 路由器不支持本地域名，或只有单台设备要播放 |
| 自建 DNS | 在 AdGuard Home / dnsmasq / Pi-hole 里加一条自定义解析 `udpxy.lan` → udpxy 设备 IP | 已有内网 DNS 的家庭 |

> 端口不写进主机名：`udpxy.lan` 只负责找到那台机器，`4022` 是 udpxy 的监听端口。若你的 udpxy 用了别的端口，把下节替换命令里的 `4022` 改成你的端口即可。

### 批量替换成 http 地址

仓库只发布 `rtp://` 原始组播地址，转换在你自己的内网完成。要一次性把整份组播清单变成 `http://` 地址，做一次文本替换即可：把 `rtp://` 替换成 `http://udpxy.lan:4022/rtp/`，再导入播放器；转播端口不是 4022 就把 `4022` 一并换掉。命令行一次性替换示例：

```bash
# PowerShell：把组播清单里的 rtp:// 全部换成 udpxy 的 http 前缀
(Get-Content dist/cmcc_cq_multicast.m3u -Raw) -replace 'rtp://', 'http://udpxy.lan:4022/rtp/' |
  Set-Content dist/my_udpxy.m3u -Encoding utf8
```

---

## 六、本地运行

在项目根目录执行：

```bash
# 家宽下推荐：抓取 + 探测，只保留真正可用的频道
python scripts/update.py --check

# 不做探测，全量保留（CI 用，或本机网络到不了上游时用）
python scripts/update.py --no-check

# 覆盖默认探测参数（超时秒数 / 并发数）
python scripts/update.py --timeout 5 --workers 32
```

| 参数 | 作用 |
| --- | --- |
| `--check` | 探测可用性，默认开启 |
| `--no-check` | 跳过探测，保留全部条目 |
| `--timeout N` | 覆盖 `config.json` 中的探测超时 |
| `--workers N` | 覆盖探测并发数 |
| `--out DIR` | 覆盖 `config.json` 的 `dist_dir`，把全部生成文件写入该目录（默认 `dist`） |

退出码：抓取与生成均成功为 `0`；既无可用单播源、又无兜底清单时为 `1`。

> 产物统一落在 `dist/`：既是订阅地址指向的发布目录（由 CI 每天生成并提交入库），也是本地运行时的输出目录，两者共用一个路径，不需要额外区分。

### 频道采集（扩充频道池）

`scripts/update.py collect` 用来发现清单里还没有的频道，三种模式：

```bash
# 1) 扫描组播网段：逐个加入组播组看有没有码流，把清单外的有效地址写入候选文件
python scripts/update.py collect scan --segment 239.253.112.0/24

# 多个网段一起扫（可重复传 --segment，或用逗号分隔），并输出扫描报告
python scripts/update.py collect scan --segment 239.253.112.0/24 --segment 239.253.113.0/24 --report sources/scan_report.md

# 只扫清单外的地址，减少耗时
python scripts/update.py collect scan --segment 239.253.112.0/24 --only-free

# 2) 从外部 m3u/txt 导入：只保留落在目标网段/端口的 rtp 地址
python scripts/update.py collect import --url https://example.com/xxx.m3u

# 3) 把候选合并进主清单（默认 dry-run，加 --apply 才写盘）
python scripts/update.py collect merge --from-file sources/discovered_multicast.txt
python scripts/update.py collect merge --from-file sources/discovered_multicast.txt --apply
```

`scan` 只能在**重庆移动家宽内**运行：它要本机加入 IGMP 组播组收流，GitHub Actions 的境外 runner 收不到，所以采集永远是本地手动动作，CI 只负责发布。扫描开始前会先用 `config.collect.verify_group` 指定的已知有流地址做环境校验，不在组播网内会直接中止，不会写出任何错误结果。

### 组播探测的三条硬约束

实测踩过的坑，改代码时不要"优化"掉：

1. **必须串行**。Windows 下多个 socket 绑同一端口再各自 JOIN 时，内核只把数据包投给其中一个 socket：64 并发扫 `239.253.112.0/24`，195 个有流地址只检出 34 个。`--workers` 传入大于 1 会被忽略。
2. **不能批量 JOIN**。一次加入整段 254 个组会打满光猫/路由的 IGMP 表项，之后整网段收不到任何组播，约 90 秒才自然恢复。脚本每次只 JOIN 一个组，探完立刻 LEAVE。
3. **复用 socket 要排空缓冲**。改探下一个组之前先把接收队列读空，否则上一组的残留包会把新地址误判成有流。

大范围普查时，按段采样（每段取 10~26 个末位地址）比逐地址全扫快两个数量级：频道池在段内分布密集（112 段 254 个地址里 195 个有流），采样命中率足以判定整段有无。确认某段存在码流后，再对该段逐地址串行精扫。


扫描只能判断「有码流」，判断不了「是哪个台」。频道名统一维护在 `sources/channel_name_map.txt`（格式 `IP末位,频道名`）：

- 有名字的地址，`scan` 直接按真名输出，`merge` 按真名入表；
- 标成 `无画面` / `无信号` 的地址在 `merge` 时自动丢弃（有流但黑屏、彩条、测试信号的属于这类）；
- 标成 `待确认` 的地址抓不到视频帧，留在表里待人工核对，暂不并入清单。

人工核对时抓一帧台标截图即可：

```bash
ffmpeg -y -i rtp://239.253.112.246:9000 -frames:v 1 -t 6 preview.jpg
```

### Windows 本机定时

用「任务计划程序」每天自动跑一次本地探测版：

1. 创建基本任务，触发器设为每天 05:00；
2. 操作选「启动程序」，程序填 `python`，参数填 `scripts/update.py --check`，起始位置填项目根目录；
3. 保存后可在「常规」中勾选「不管用户是否登录都要运行」。

---

## 七、GitHub Actions 自动更新

工作流文件：`.github/workflows/update.yml`

| 项 | 配置 |
| --- | --- |
| 触发 | 定时 `cron: '30 20 * * *'`（UTC 20:30 = **北京时间每天 04:30**）＋ 手动 `workflow_dispatch` |
| 运行环境 | `ubuntu-latest` + Python 3.11，**不装任何依赖** |
| 执行命令 | `python scripts/update.py --no-check --out dist` |
| 产物提交 | 生成的三份 m3u（单播、组播、合并）提交到仓库 `dist/` 目录，订阅地址即指向此处 |
| 产物下载 | `actions/upload-artifact@v4` 把 `dist` 打包为产物 `iptv-sources`，保留 30 天 |
| 提交方式 | 原生 git 提交并推送，提交信息 `chore: update sources <日期>` |
| 权限 | 工作流声明 `permissions: contents: write` |

### 为什么 CI 固定用 `--no-check`

GitHub 的机房在境外，而重庆移动的单播源只对**重庆移动网内 IP**开放。境外节点去探测，结果必然是「全部失败」，若 CI 带 `--check`，每天都会把整个频道清单误判为失效后清空。

所以分工明确：

- **CI（境外）**：只做抓取、整理、生成，不做可达性判断 —— `--no-check`；
- **本地（重庆移动宽带）**：需要真实可用性判断时，自己跑 `--check`。

### 手动触发一次

仓库 `Actions` 页 → 左侧选 `Update IPTV Sources` → `Run workflow`。跑完会看到一次自动提交，`dist/` 与 README 统计块随之更新。

### 下载运行产物

每次运行成功都会附带一个名为 `iptv-sources` 的产物包，内容就是当次生成的 `dist/` 全部文件：

1. 打开仓库 `Actions` 页 → 左侧 `Update IPTV Sources`；
2. 点进某次运行记录，页面底部 `Artifacts` 区域点击 `iptv-sources` 下载 zip；
3. 解压后即为 `cmcc_cq_unicast.m3u`、`cmcc_cq_multicast.m3u`、`cmcc_cq_all.m3u` 三份清单。

产物保留 30 天，过期自动清理；长期使用建议直接订阅 `dist/` 里的原始链接，不必反复下载。若该次运行没有生成任何文件，上传步骤会直接失败（`if-no-files-found: error`），便于第一时间发现抓取异常。


---

## 八、目录结构

```
cq-iptv-sources/
├── .github/
│   └── workflows/
│       └── update.yml             # 每日 04:30（北京时间）自动更新工作流
├── scripts/
│   └── update.py                  # 唯一脚本：抓取 → 整理 → (可选)探测 → 生成 → 刷新统计；附带 collect 采集子命令
├── sources/
│   ├── cmcc_cq_multicast.txt      # 组播清单，人工维护：每行 名称,rtp://ip:port
│   ├── channel_name_map.txt       # 组播命名表：IP末位,频道名
│   └── discovered_*.txt           # collect 产出的候选清单（本地生成，不入库）
├── dist/                          # 发布目录（订阅地址指向此处），由 CI 生成并提交
│   ├── cmcc_cq_unicast.m3u        # 单播
│   ├── cmcc_cq_multicast.m3u      # 组播
│   └── cmcc_cq_all.m3u            # 单播 + 组播合并
├── config.json                    # 上游源列表、并发、超时、采集网段
├── requirements.txt               # 零依赖声明（执行 pip install 无实际安装）
├── .gitignore
└── README.md
```

改上游源、调探测并发、改采集网段，都只需要动 `config.json`，不用改代码。

---

## 九、分组规则

脚本按频道名自动写入 `group-title`，同一分组内保持原始顺序：

| 分组 | 判定规则（自上而下匹配，命中即止） |
| --- | --- |
| 央视 | 名称以 `CCTV` 或 `CGTN` 开头 |
| 卫视 | 名称包含「卫视」 |
| 重庆本地 | 名称以「重庆」开头，或包含 `CQTV` |
| 其他 | 以上都不满足（剧场、少儿动画、纪实、购物等） |

输出顺序固定为 **央视 → 卫视 → 重庆本地 → 其他**。

> 说明：因为「卫视」规则先于「重庆本地」，`重庆卫视` 会被归入卫视组；纯本地频道（重庆新闻、重庆影视、重庆社会与法 等）归入重庆本地组。

想调整分组，改 `scripts/update.py` 里的 `classify()` 与 `GROUP_ORDER` 即可。

---

## 十、同节目去重与画质档（同频道聚合）

同一节目在清单里常有多条地址（不同 IP、备份源、不同画质）。脚本会把它们按「基准频道名」聚合，**同一分辨率只保留一条，不同分辨率各留一条**，画质高的排在前面。这样频道列表不会堆满重复条目，但高画质与低画质仍可各自选到。

聚合只在「同源」范围内做：`cmcc_cq_unicast.m3u` 在单播内部去重、`cmcc_cq_multicast.m3u` 在组播内部去重；`cmcc_cq_all.m3u` 则按「频道 + 来源类型」分桶，组播桶与单播桶各自去重后**并存输出**，互不删除。

| 项 | 规则 |
| --- | --- |
| 聚合依据 | 频道名归一后的「基准名」：去掉尾部 `(备)` `（备）` `(测试)` `HD` `4K` `高清` 等标记（可多层剥离），`CCTV-1`、`CCTV 1` 统一为 `CCTV1`，`CCTV5+` 保留加号，忽略首尾空格与 `-·_` |
| 档位排序 | 分辨率降序 **2160 > 1080 > 720/576 > 未知**；同分辨率时 **h264 优于 hevc**；仍相同则保持清单原顺序（稳定排序） |
| 同分辨率去重 | 同一档位只留 1 条，胜者规则：**编码 h264 优先 > 组播 `rtp://` 优先 > 清单原顺序**，其余同档重复地址不再输出 |
| 来源分桶（仅 all 清单） | 桶键为「基准名 + 来源类型」：`rtp://` 入组播桶，`http(s)://` 入单播桶；两个桶内部各自按上面的规则做同分辨率去重，**跨桶不比较、不删除** |
| 排列顺序（仅 all 清单） | 同一频道内统一按分辨率降序排列（2160 > 1080 > 720/576 > 未知），分辨率相同时组播在前、再按清单原顺序；同频道的线路始终相邻 |
| `(单播)` 后缀（仅 all 清单） | 频道只有一种来源时命名不加后缀；两种来源并存时，组播线路沿用「基准名 + 画质标签」，单播线路若与任一已输出的组播线路重名则追加 `(单播)`（如 `CCTV1HD` 与 `CCTV1HD(单播)`），未重名则不加；`tvg-id` 始终写基准频道名，不影响台标与节目单匹配 |
| 命名 | 每档按自己的分辨率加标签：2160 → ` 4K`（**带前置空格**，避免与频道编号粘连，如 `CCTV16 4K`、`重庆卫视 4K`），1080 → `HD`（紧凑写法，如 `CCTV1HD`；基准名已带 HD 则不重复），720/576 → 不加标签；同频道出现多档时按画质从高到低相邻排列 |
| ` ·线路N` 后缀 | 仅在 `collapse_same_resolution: false`（保留全部线路）时出现；默认聚合模式下不使用 |
| 排序数据 | 来自离线实测表 `sources/channel_resolution.json`（键为完整播放 URL，值为宽高与编码）。CI 用 `--no-check` **不联网探测**，只读本地表；表里查不到的地址按「未知分辨率」排在该频道最后 |
| 分组与台标 | 同一频道的各档相邻排列且 `group-title` 相同；每条 `#EXTINF` 都带 `tvg-id="基准频道名"`，播放器可据此匹配台标与节目单 |

举例：`重庆卫视` 有 2160 与 1080 两组组播地址，在组播清单里输出 `重庆卫视 4K`（`rtp://239.253.112.138:9000`）与 `重庆卫视HD`（`rtp://239.253.112.1:9000`）；在 all 清单里再额外保留它的单播线路，因与已输出的 `重庆卫视HD` 重名，命名为 `重庆卫视HD(单播)`。`CCTV5+` 的两条 1080p 组播地址分辨率相同，只留编码 h264、优先组播的那一条，输出 `CCTV5+HD`；其单播线路在 all 清单中输出为 `CCTV5+HD(单播)`。

### 为什么 all 清单不跨源合并

组播（`rtp://`）只在重庆移动宽带内网可用，且要自己跑 udpxy / msd_lite 转单播；单播（`http://`）可以在手机与外网直连。若把两者放进同一分辨率档「只留一条」，胜者规则会偏向组播，结果是外网与手机端整段频道失效。所以 all 清单改为**同源内去重、组播与单播并存**：既压掉重复 IP，又保证每条线路都能被对应场景使用。

同一频道出现 `重庆卫视HD` 与 `重庆卫视HD(单播)` 两条，含义是「画质相同，但一条组播、一条单播」，按自己的网络环境挑一条即可。

同一频道内的输出顺序始终是「分辨率从高到低」，分辨率相同时组播在前。例如 `云南卫视HD`（单播 1080）会排在 `云南卫视`（组播 576）之前；`CCTV16 4K`（组播 2160）→ `CCTV16HD`（单播 1080）→ `CCTV16`（单播未实测）。

### 怎么选画质档

同一频道在播放器里会出现多条，名称后缀就是画质档：

- **TVBox（影视仓 / 蜂蜜影视等）**：进入「直播」的频道列表，找 `重庆卫视 4K` / `重庆卫视HD` 这类名称，带宽够就选 `4K`，卡顿就降到 `HD` 或无标签的标清档；
- **Kodi（PVR IPTV Simple Client）**：电视 → 频道 里按名称选档；更新订阅后需先「设置 → PVR 和直播电视 → 清空频道数据 / 重新载入播放列表」才会出现新增档位；
- **IPTV Pro / 其它播放器**：播放列表里按名称后缀挑档位即可，同一频道不同档位互不冲突；
- 单播（`http://`）与组播（`rtp://`）可能同时出现在一个频道下，组播需先按第五节跑通 udpxy / msd_lite 才能播放。

### 想恢复「保留全部线路」的旧行为

在 `config.json` 顶层加（或改）以下开关，然后重跑 `python scripts/update.py --no-check --out dist`：

```json
"lines": {
  "collapse_same_resolution": false,
  "prefer": "h264_then_multicast"
}
```

| 配置项 | 取值 | 说明 |
| --- | --- | --- |
| `collapse_same_resolution` | `true`（默认，缺省即此值） | 同分辨率合并为一条，不同分辨率档全部保留 |
|  | `false` | 回退到旧行为：保留全部线路，第 1 条为主线路，其余命名为 `主线路名 ·线路2`、` ·线路3`… |
| `prefer` | `h264_then_multicast`（默认） | 同档内选胜者：编码 h264 优先 > 组播 rtp 优先 > 原顺序 |
|  | `multicast_then_h264` | 同档内选胜者：组播 rtp 优先 > 编码 h264 优先 > 原顺序 |
|  | `order` | 同档内直接取清单中靠前的那条 |

`lines` 整段省略时按 `collapse_same_resolution: true` 处理；`prefer` 写了未支持的取值会打印警告并回退到 `h264_then_multicast`。

all 清单的「同源分桶」由 `scripts/update.py` 的 `aggregate_lines(..., cross_source=False)` 控制：默认 `False` 即上述「同源去重、跨源并存」；改成 `True` 会退回跨来源全合并（同分辨率档在组播与单播之间只留一条，外网/手机可能缺线路），一般不需要动。

---

## 十一、常见问题

### 1. 有些频道打不开怎么办

按失效规模分级处理：

| 情况 | 判断 | 处理方式 |
| --- | --- | --- |
| 少量频道失效（几条到十几条） | 上游个别流下线，属正常波动 | 无需处理，等次日自动更新；急用可在本地跑 `--check` 拿一份干净清单 |
| 大批频道失效（半数以上） | 上游换了地址或被限流 | 改 `config.json` 的 `unicast_sources` 换一个可用上游；或用本地 `--check` 生成的 `dist/` 覆盖仓库 |
| 全部失效 | 要么不在移动网络内，要么上游全挂 | 先确认自己的网络；再手动打开上游 m3u 看是否还有内容；若上游已死，改 `unicast_sources` 或等它恢复 |

`dist/cmcc_cq_unicast.m3u` 是兜底清单：上游全部抓取失败时脚本会沿用它，防止生成空文件。

### 2. 在国外 / 外地能用吗

不能。单播源只对重庆移动宽带开放，境外或其它运营商访问会超时。这是源本身的限制，不是脚本或仓库的问题。

### 3. Actions 跑了但没提交，报权限错误

到仓库 `Settings → Actions → General → Workflow permissions`，选择 **Read and write permissions** 并保存。工作流虽然声明了 `contents: write`，但仓库级开关仍需打开，否则默认只读令牌推送会失败。

### 4. 统计块为什么不能手改

第三节统计块由 STATS 起止注释标记界定，标记之间是脚本的输出区，每次运行都会整段覆盖。要改展示格式，改 `scripts/update.py` 的 `render_stats()`，不要直接改 README。

### 5. 组播频道全是黑的

说明播放器拿到的还是 `rtp://` 地址，或者没有可用的转播服务。请按「五、重庆本地台与组播转单播」先在自家内网跑通 udpxy / msd_lite，再把组播清单里的 `rtp://` 替换成 `http://你的转播地址/rtp/` 后播放。

### 6. 想自己加频道

- 组播频道：编辑 `sources/cmcc_cq_multicast.txt`，每行 `名称,rtp://ip:port`，空行和 `#` 注释会被忽略；
- 单播频道：改 `config.json` 的 `unicast_sources`（换上游），或在下游自行拼接。

---

## 十二、免责声明

本项目所有直播源均收集自公开渠道，仅供个人学习与技术测试使用，请勿用于商业用途或公开传播。

如有侵权，请联系仓库作者删除，本项目将在 24 小时内移除相关内容。请在下载或使用后 24 小时内删除。
