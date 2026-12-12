---
AIGC:
    Label: "1"
    ContentProducer: 001191440300708461136T1XGW3
    ProduceID: a0be0be9c06c505a7d3b47d805df2dd0_e38b194af5f711f195f5525400f8a581
    ReservedCode1: CpwZdkZAlLcbZSv76y/HjJEaCottCfelboR+iaGHyE6gMI7NkWwpfkYDtXfgAsWGUY4IbFIOoqYoo9Xk9BCLdb13nRd4XNEHjK+Y+BTQSPureW2VVWJWAZnfZ6h18BASnPL+sdihyMt2W3B1di0wz5EPZnv4GB8wGKpPs6+p5aSRxLMDDC3KAXiRgik=
    ContentPropagator: 001191440300708461136T1XGW3
    PropagateID: a0be0be9c06c505a7d3b47d805df2dd0_e38b194af5f711f195f5525400f8a581
    ReservedCode2: CpwZdkZAlLcbZSv76y/HjJEaCottCfelboR+iaGHyE6gMI7NkWwpfkYDtXfgAsWGUY4IbFIOoqYoo9Xk9BCLdb13nRd4XNEHjK+Y+BTQSPureW2VVWJWAZnfZ6h18BASnPL+sdihyMt2W3B1di0wz5EPZnv4GB8wGKpPs6+p5aSRxLMDDC3KAXiRgik=
---

# 重庆移动 IPTV 直播源（自动更新）

重庆移动 IPTV 直播源集合，由 GitHub Actions 每天定时抓取并生成可直接订阅的 m3u 清单。

> 单播源仅在**重庆移动宽带**下可达；组播源需处于**移动内网**并配合 **udpxy / msd_lite** 转单播后才能播放。

## 一、订阅地址

把下面的 `YOUR_GITHUB_USERNAME` / `YOUR_REPO` 替换成你自己的账号和仓库名。

| 用途 | 订阅地址 | 适用场景 |
| --- | --- | --- |
| 单播（推荐电视/盒子直接用） | `https://raw.githubusercontent.com/YOUR_GITHUB_USERNAME/YOUR_REPO/main/dist/cmcc_cq_unicast.m3u` | 重庆移动宽带，无需内网 |
| 组播（rtp:// 原始地址） | `https://raw.githubusercontent.com/YOUR_GITHUB_USERNAME/YOUR_REPO/main/dist/cmcc_cq_multicast.m3u` | 内网 + udpxy/msd_lite |
| 合并（单播 + 组播） | `https://raw.githubusercontent.com/YOUR_GITHUB_USERNAME/YOUR_REPO/main/dist/cmcc_cq_all.m3u` | 一台设备内同时用 |
| 纯文本清单 | `https://raw.githubusercontent.com/YOUR_GITHUB_USERNAME/YOUR_REPO/main/dist/cmcc_cq_unicast.txt` | 自查 / 二次加工 |

国内访问 GitHub raw 较慢时，可将域名换成加速前缀，例如
`https://gh-proxy.com/https://raw.githubusercontent.com/...`。

## 二、数据统计

<!-- STATS:BEGIN -->

> 更新时间：2026-12-12 15:03:53（北京时间）  
> 单播：**未探测**，共 132 条  
> 组播：**149** 条

| 分组 | 单播 | 组播 |
| --- | ---: | ---: |
| 央视 | 27 | 30 |
| 卫视 | 37 | 50 |
| 重庆本地 | 0 | 21 |
| 其他 | 68 | 48 |

<!-- STATS:END -->

## 三、目录结构

```
cq-iptv-sources/
├── .github/workflows/update.yml   # 每日自动更新
├── scripts/update.py              # 唯一脚本：抓取 → 整理 → (可选) 探测 → 生成 → 刷新统计
├── sources/cmcc_cq_multicast.txt  # 重庆移动组播清单，人工维护：名称,rtp://ip:port
├── dist/                          # 生成物，随仓库提交
├── config.json                    # 上游源、并发、超时等配置
└── README.md
```

## 四、本地运行

```bash
# 有探测：家庭宽带下用，只保留探测通过的频道
python scripts/update.py --check

# 无探测：保留全部条目（CI 用，或本机网络到不了上游时用）
python scripts/update.py --no-check

# 额外生成 udpxy 转单播清单
python scripts/update.py --udpxy 192.168.1.1:4022

# 覆盖探测参数
python scripts/update.py --timeout 5 --workers 32
```

零第三方依赖，Python 3.9+ 即可运行。

## 五、为什么 CI 用 `--no-check`

GitHub Actions 的机房在境外，重庆移动的单播源在境外**必然探测失败**，带 `--check` 跑会把所有频道误判为失效而删光。
因此定时任务固定使用 `--no-check`：只做抓取、整理与生成，不做可达性判断。可用性判断请在你自己的重庆移动宽带下本地执行 `--check`。

## 六、Windows 本机定时更新

用「任务计划程序」每天调用一次本地探测版：

1. 打开「任务计划程序」→ 创建基本任务，触发器设为每天 05:00；
2. 操作选择「启动程序」，程序填 `python`，参数填 `scripts/update.py --check`，起始位置填项目根目录；
3. 保存后在「常规」中勾选「不管用户是否登录都要运行」（可选）。

## 七、组播转单播（电视上看组播的前提）

光猫/路由器侧：开通 IPTV 业务口，把组播 VLAN 打通（常见做法是把 IPTV 口与内网口做桥接或做组播路由转发）。
内网侧：在路由器或软路由上跑 **udpxy** 或 **msd_lite**（`msd_lite` 端口常配 7088）。

跑起来后把组播地址做一次改写即可：

- udpxy：`rtp://239.253.112.17:9000` → `http://192.168.1.1:4022/rtp/239.253.112.17:9000`
- 也可以直接让脚本帮你生成模板清单：

```bash
python scripts/update.py --udpxy 192.168.1.1:4022
```

生成的模板位于 `dist/cmcc_cq_unicast_udpxy.m3u`（如未执行 `--udpxy` 则不存在），把其中的 IP 和端口改成你自己的 udpxy/msd_lite 地址即可订阅。

## 八、分组说明

脚本按频道名自动打 `group-title`：

| 分组 | 判定规则 |
| --- | --- |
| 央视 | 名称以 `CCTV` / `CGTN` 开头 |
| 卫视 | 名称包含「卫视」 |
| 重庆本地 | 名称以「重庆」开头或包含 `CQTV` |
| 其他 | 以上都不满足 |

输出顺序固定为 央视 → 卫视 → 重庆本地 → 其他，组内保持原始顺序。

## 九、免责声明

本项目所有直播源均收集自公开渠道，仅供个人学习与技术测试使用，请勿用于商业用途或公开传播。
如有侵权，请联系删除，本项目将在 24 小时内移除相关内容。请在下载/使用后 24 小时内删除。

## 十、上传到 GitHub

### 方式一：命令行（推荐）

先在 GitHub 网页上新建一个**空仓库**：`New repository` → 填仓库名（例如 `cq-iptv-sources`）→ 可见性按需选 Public（Public 才能用 raw 链接直接订阅）→ **不要勾选** `Add a README file`、`.gitignore`、`license`，保持仓库完全为空，否则后面 push 会因历史冲突被拒。

然后在项目根目录（`cq-iptv-sources/`，即包含 `config.json` 的那一层）执行：

```bash
git init
git add -A
git commit -m "init: 重庆移动 IPTV 直播源自动更新"
git branch -M main
git remote add origin https://github.com/YOUR_GITHUB_USERNAME/YOUR_REPO.git
git push -u origin main
```

推送时若要求认证，密码处请填写 **Personal Access Token**（GitHub 已不支持账号密码推送）。Token 在 `Settings → Developer settings → Personal access tokens` 生成，勾选 `repo` 权限即可。

### 方式二：网页上传

1. 在空仓库页面点击 `uploading an existing file`（或 `Add file → Upload files`）；
2. 把整个 `cq-iptv-sources` 文件夹里的内容**全部拖入**上传区（注意是文件夹里的内容，不是外层文件夹本身）；
3. `.github` 是隐藏目录，Windows 资源管理器需先在「查看」中勾选「隐藏的项目」才能看到并拖入——**漏掉 `.github/workflows/update.yml` 定时任务就不会运行**；
4. 填写提交说明后点击 `Commit changes`。

网页上传对单次文件数量和大小有限制，本项目体积很小，通常没有影响。

### 上传后必做两步

1. 进入仓库 `Settings → Actions → General`，在 `Workflow permissions` 中选择 **Read and write permissions** 并保存；否则 Actions 用默认令牌推送提交会失败（`.github/workflows/update.yml` 已声明 `permissions: contents: write`，但仓库级开关仍需打开）。
2. 进入 `Actions` 页，左侧选中 `Update IPTV Sources`，点击 `Run workflow` 手动跑一次，确认能正常生成并提交 `dist/` 变更。之后每天北京时间 04:30 会自动执行。

### 最后一步：替换订阅占位符

仓库跑通后，回到本文「一、订阅地址」表格，把地址中的 `YOUR_GITHUB_USERNAME` 与 `YOUR_REPO` 替换成你真实的账号名和仓库名，得到的链接即可直接填入电视端播放器（如 Televizo、IPTV Pro、TiviMate）或路由器的订阅栏。
*（内容由AI生成，仅供参考）*
