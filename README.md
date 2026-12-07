<p align="center">
  <img src="docs/images/secondeye-wordmark.svg" width="278" alt="SecondEye">
</p>

# SecondEye 闲鱼盯价助手

[![GitHub Release](https://img.shields.io/github/v/release/Comui520/second-eye?logo=github&logoColor=white&color=303030)](https://github.com/Comui520/second-eye/releases/latest)
[![Docker 镜像](https://img.shields.io/badge/Docker-GHCR-303030?logo=docker&logoColor=white)](https://github.com/Comui520/second-eye/pkgs/container/second-eye)
[![Python](https://img.shields.io/badge/Python-3.11+-303030?logo=python&logoColor=white)](https://www.python.org/)
[![CI](https://github.com/Comui520/second-eye/actions/workflows/ci.yml/badge.svg)](https://github.com/Comui520/second-eye/actions/workflows/ci.yml)

SecondEye 是一个本地开源工具，用于按关键词和价格区间监控闲鱼商品。可配置 LLM 做需求匹配、品相分析和批量性价比判断，并通过多种通知渠道推送结果。

**[实机演示](#实机演示)** · [图文使用教程](docs/guide.md) · [Windows x64 下载](https://github.com/Comui520/second-eye/releases/latest) · [Docker 启动](#快速开始docker-compose) · [更新记录](CHANGELOG.md) · [MIT 许可证](LICENSE)

项目以 **Python + FastAPI + SQLite + Playwright** 为核心，不需要 Node.js/npm。Cookie、任务和分析结果默认保存在部署机器的本地数据库中。

> 本项目仅供个人学习和研究使用。请遵守闲鱼及相关平台的服务条款，控制访问频率并自行承担账号使用风险。

## 实机演示

[![打开 SecondEye 二手机械键盘实录](docs/images/keyboard-demo-cover.jpg)](https://github.com/Comui520/second-eye/releases/download/v0.4.1/SecondEye-v0.4.1-keyboard-demo-zh.mp4)

[下载演示视频（MP4）](https://github.com/Comui520/second-eye/releases/download/v0.4.1/SecondEye-v0.4.1-keyboard-demo-zh.mp4) · 6 分 08 秒 · 普通话男声与中文字幕

## 功能概览

- 关键词、价格区间、排除词和品相要求监控
- 需求匹配、图片品相分析、批量性价比判断
- 降价重评估和重复通知抑制
- 商品与卖家信息、风险提示、价格变化和通知历史
- 从闲鱼详情读取逐规格标价和可选状态，区分搜索价、核实价与待核价
- 闲鱼要求人工验证时暂停监控，用户验证通过且程序复查成功后恢复队列
- Server酱、企业微信机器人、飞书机器人、Gotify 等通知渠道
- Web 设置页、任务队列、运行日志和 SQLite 持久化
- 可选 Jev 类型化判断层：逐件评估、置信度裁决和低置信度回落
- Docker 镜像、noVNC 登录模式和 GitHub Actions CI
- 平台发布时间排序、最近十分钟至三天的结果筛选，以及 Windows 独立启动器

## 支持的平台与部署方式

| 方式 | Windows | macOS | Linux / NAS | 推荐场景 |
| --- | --- | --- | --- | --- |
| Windows 安装包 / 便携版 | Windows 11 x64 实测 | — | — | 双击启动，无需另装 Python 或 Docker |
| Docker Compose | 支持 Docker Desktop | 支持 Docker Desktop | 支持 Docker Engine + Compose | 最可复现的部署方式 |
| uv 本地运行 | 支持 | 支持 | 支持 | 开发、调试、需要本机浏览器登录 |
| Conda 本地运行 | 支持 | 理论上支持 | 理论上支持 | 已经使用 Conda 的环境 |

Docker 是推荐的通用部署方式：应用、Python 依赖、Chromium 和 noVNC 都封装在镜像中，Windows、macOS、Linux 和 NAS 使用同一套 Compose 配置。

## 快速开始：Windows

下载 Windows x64 安装程序，或完整解压同页的便携 ZIP 后双击其中的 `SecondEye.exe`。启动器会打开本机管理页面。进入「设置 → 账号与抓取」扫码登录闲鱼，在「监控任务」填关键词，保存后点「立即执行」。只验证搜索时可以先留空模型设置。需要需求匹配或品相分析时，再配置相应模型。关闭网页后启动器可以继续运行。 [Windows x64 下载](https://github.com/Comui520/second-eye/releases/latest)

安装包自带 Python、Chromium 和应用依赖，不要求 Docker。数据统一保存在 `%LOCALAPPDATA%\SecondEye`，升级与卸载保留数据。已有源码或 Docker 用户请参阅 [Windows 使用说明](docs/windows.md) 后迁移。安装包未进行代码签名，实测系统为 Windows 11 x64。

推荐搭配 Google Chrome 使用。启动器和账号设置提供官方下载入口，闲鱼登录与人工验证窗口会优先使用本机安装的 Chrome。 [Chrome 官方下载](https://www.google.com/intl/zh-CN/chrome/)

从 v0.4.1 起，Windows 安装包和便携版附带 FFmpeg、ffprobe 和所需 DLL，安装后可离线抽帧。Docker 镜像已内置 FFmpeg。

## 搜索时效

默认通过已登录的闲鱼 Web HTTP 搜索查询，接口响应格式变化时用浏览器兼容模式。浏览器会尝试「最新」和「3 天内」等当前页提供的选项，页面只提供普通结果时，以实际返回的排序为准。详情和卖家信息仍通过浏览器获取。新建任务默认每 5 分钟执行，默认抖动为 0。

「命中列表 → 发布时间 → 最近3天」对已采集商品按平台发布时间筛选，窗口为近 72 小时。选中时间筛选后，只显示能确认发布时间的商品。平台查询页数和账号可见范围会影响当轮覆盖。任务进度会显示搜索结果数、使用的搜索方式和截断状态。 [v0.4.1 发行说明](https://github.com/Comui520/second-eye/releases/tag/v0.4.1)

平台索引、分页上限、抓取周期和分析队列都会影响时效，无法保证每件商品发布十分钟内被发现或通知。具体调查和开源项目对比见 [抓取与时效调查](docs/research/2026-11-08-xianyu-search.md)。

HTTP 搜索可以省去打开网页的步骤，仍依赖闲鱼 Web 接口和用户登录。闲鱼小程序合作文档和闲管家公开文档目前查到的是合作应用与卖家管理能力。要用独立来源做全站或垂直品类监控，需要先确认有覆盖对应商品的数据授权，并核对关键词、发布时间、分页和配额，再接入现有采集流程。 [闲鱼合作方接入文档](https://open.goofish.com/doc/development/dev/server.html) · [闲管家商品列表文档](https://s.apifox.cn/3ac13d69-5a38-4536-ae9b-a54001854ef8/api-93586381)

## 快速开始：Docker Compose

### 1. 获取代码并创建配置

~~~bash
git clone https://github.com/Comui520/second-eye.git
cd second-eye
cp .env.example .env
~~~

Windows PowerShell 可以使用：

~~~powershell
Copy-Item .env.example .env
~~~

可以先保留 `.env` 的默认配置，启动后在网页设置页扫码登录。需要模型分析时，再填写 OpenAI 兼容的服务地址、API Key 和模型名称。

### 2. 构建并启动

~~~bash
docker compose up -d --build
~~~

打开：

~~~text
http://127.0.0.1:18000
~~~

查看日志和停止服务：

~~~bash
docker compose logs -f second-eye
docker compose down
~~~

首次构建会下载 Python 依赖、Chromium、Debian 系统包和 noVNC 组件，耗时取决于网络；后续构建会复用 Docker 缓存。

### 3. Docker 登录与人工验证

在 Docker 宿主机临时启用带密码的 noVNC，就能在网页中操作容器浏览器。用源码启动登录模式时，脚本会为 x64 和 ARM64 容器从 Google 的签名软件源安装 Chrome Stable。正式镜像内置 Chromium。 [Google Chrome for Linux](https://support.google.com/chrome/answer/95346)

Linux、macOS 和 NAS 使用 Shell 脚本：

~~~bash
./scripts/start-docker.sh --login
~~~

Windows Docker Desktop 使用 PowerShell 脚本：

~~~powershell
.\scripts\start-docker.ps1 -Login
~~~

脚本会创建或复用 `data/.novnc-password`，并打印 noVNC 地址。默认地址为 `http://127.0.0.1:16080/vnc.html`，可通过 `NOVNC_PORT` 修改端口。

1. 在「设置 → 账号与抓取」打开扫码登录或闲鱼验证窗口。
2. 在 noVNC 用脚本提示的密码连接，并按闲鱼页面提示操作。人工验证时，完成后点击容器浏览器中的「验证完成，继续监控」，等待应用复查原操作。
3. 应用确认成功后，再次执行启动脚本，省略 `--login` 或 `-Login` 即可关闭 noVNC。

使用已有镜像时，设置 `SECOND_EYE_IMAGE` 后运行 `./scripts/start-docker.sh --login --no-build` 或 `.\scripts\start-docker.ps1 -Login -NoBuild`。如果容器构建网络无法连接 Google 软件源，可以设置 `PROXY` 后重试，或先构建普通镜像再用上述参数启动。

noVNC 只在登录或验证期间开启，通过本机、VPN 或受认证的反向代理访问。应用本身没有内置用户认证。

### 4. NAS / Linux 长期运行

在 NAS 或 Linux 主机上，将 .env 中的 BIND_ADDRESS 设置为主机的局域网地址，例如：

~~~env
BIND_ADDRESS=192.168.1.20
~~~

然后启动：

~~~bash
./scripts/start-docker.sh
~~~

访问：

~~~text
http://192.168.1.20:18000
~~~

需要重新登录或人工验证时临时执行 `./scripts/start-docker.sh --login`。完成后再次执行普通启动命令关闭 noVNC。

不要把 BIND_ADDRESS 设置为 0.0.0.0 后直接映射到公网。默认应用和 noVNC 都没有公网安全防护。

## 使用预构建 GHCR 镜像

GitHub Actions 将正式镜像推送到 GHCR。v0.4.1 提供 `linux/amd64` 镜像，ARM64 设备可按前面的源码步骤构建。

~~~bash
docker pull ghcr.io/comui520/second-eye:0.4.1
~~~

如果希望 Compose 使用预构建镜像，可以在启动前设置镜像变量：

~~~bash
SECOND_EYE_IMAGE=ghcr.io/comui520/second-eye:0.4.1 docker compose pull second-eye
SECOND_EYE_IMAGE=ghcr.io/comui520/second-eye:0.4.1 docker compose up -d --no-build
~~~

PowerShell：

~~~powershell
$env:SECOND_EYE_IMAGE = "ghcr.io/comui520/second-eye:0.4.1"
docker compose pull second-eye
docker compose up -d --no-build
~~~

镜像标签使用不带 `v` 的版本号。Git 标签 `v0.4.1` 对应镜像标签 `0.4.1`。 [查看镜像](https://github.com/Comui520/second-eye/pkgs/container/second-eye)

## 本地运行：uv

本地运行适合开发和调试，也可以直接使用宿主机浏览器完成登录。需要 Python 3.11 或更高版本，以及 uv。

~~~bash
uv sync --extra dev
uv run python -m playwright install chromium
uv run python -m goodprice
~~~

访问：

~~~text
http://127.0.0.1:8000
~~~

测试：

~~~bash
uv run pytest -q
~~~

如果系统尚未安装 uv，可以按 uv 官方文档安装；本仓库不静默安装系统级运行时。Windows、macOS、Linux 的命令行用法基本一致，但不同系统的浏览器、权限和代理配置可能不同。

## 本地运行：Conda

已有 Miniconda/Anaconda 的用户可以使用：

~~~bash
conda env create -f environment.yml
conda activate good-price
python -m playwright install chromium
python -m goodprice
~~~

已有环境需要同步依赖时：

~~~bash
conda activate good-price
python -m pip install -e ".[dev]"
python -m playwright install chromium
python -m goodprice
~~~

Conda 不是运行本项目的必需条件；新用户优先选择 Docker 或 uv。

## 配置

### 第一次使用

概览会按登录、新建监控、执行和查看命中的顺序给出下一步。收起后可用导航中的「使用指南」重新打开。任务运行记录会说明失败原因、处理步骤和诊断码。 [跟随图文教程完成第一次搜索](docs/guide.md)

「设置 → 模型与判断」的文本和视觉区都可以获取服务商的模型列表。填写 Base URL 与密钥，获取列表并选择模型后保存。也可以直接填写模型名称。视觉模型的图片输入能力可用「测试连接」确认。

### 规格与价格证据（实验性）

监控任务可在详情页填写目标型号／容量（例如 `iPhone 15 / 256GB`）。
商品页面标价保留为原始观察，不代表目标规格的实际售价；仅明确规格价格才用于预算与性价比判断。
价格私聊、区间价、信息冲突或详情提取失败的商品保留为待确认，不以占位价推荐。
“待询价提醒”需在任务中主动开启，默认不增加外部通知。

命中列表默认显示“预算内与待核价”：已核实且超出任务预算的商品可切换到“已核实超出预算”或“全部预算范围”查看，采集证据仍保留。待核价商品不根据占位标价直接判定预算。价格排序使用已核实的目标规格价，缺少时使用页面标价供浏览排序；后者不用于推荐。

需求匹配和图片品相分析可以在价格或目标规格待核验时独立执行，性价比与正常推荐仍需明确价格和匹配的规格。分析失败会显示对应步骤的原因；视觉模型“测试连接”也会实际发送一张测试图片。登录时先验证闲鱼接口可用，再保存 Cookie。

更新后重新执行监控任务可刷新当前标价。历史上错误记录的小额价格不会被猜测为万元价格批量修改。

商品详情可单独确认／撤销人工报价，默认有效期 7 天；人工报价优先，但证据变化需复核，
过期证据不继续作为推荐依据。人工报价与页面价的来源切换不当作降价。
设置最低品相分后，未核验的图片或多规格共享样品不会绕过门槛。

商品详情加载时，程序会读取网页返回的 SKU 标识、属性、标价和可选状态。即使前台只显示总价区间，只要详情数据提供逐规格报价，SecondEye 的详情页就能显示对应价表。页面标价和核实后的规格价分别展示，有询价条件的报价仍保留待核验。详情数据缺少规格表时，继续读取网页可见规格与 Schema.org Product/Offer。

### 图片与视频证据

设置页的“媒体证据与用量”可配置保留数量、每次原图/帧配额、总输入上限、超时、缓存和解码线程。
视频默认关闭；新安装默认一次最多8张，混合媒体先分配4张原图+4帧，单一媒体可借用余量。
旧数据库默认保持4张上限；提高预算需明确确认费用、延迟、内存、存储和提供商限制，硬件建议不会提高图片数。
模型上限未知时按8张处理，只有确认提供商支持后才可提高（最高16）；不自动拆成多个收费请求。

只处理详情主媒体的直接HTTP(S)资源。blob、HLS/DASH、受保护流及未知页面结构会明确跳过，
不保证所有闲鱼页面的视频组件都能识别。视频仅采样起/中/末画面，不验证音频、整段动作或动态故障。
没有明确规格关联的图片/帧是共享证据，不能据此确认某一SKU的实物品相；任务设置最低品相分时仍需有效评分。

Docker 镜像内置 FFmpeg/ffprobe。本地 uv/Conda 运行时优先复用可用工具；缺少时默认在后台下载对应系统与架构的固定版本，安装到 `DATA_ROOT/media-tools`，无须管理员权限或手动配置 PATH。支持 Windows、Linux、macOS 的 x64/ARM64，设置页“媒体证据与用量”显示下载进度、失败原因和重试按钮。工具准备完成后，后续任务可使用视频抽帧；视频分析开关仍需按需开启。

下载使用已保存的代理设置并校验 SHA256，完整下载缓存保存在 `DATA_ROOT/media-downloads`。网络不通时可配置代理后重试，也可把缓存目录从联网机器复制到离线机器。自动下载可以在设置页关闭，或通过 `MEDIA_TOOLS_AUTO_DOWNLOAD=false` 关闭；关闭后仍可使用已经安装好的工具。手动预下载入口与程序使用同一套校验逻辑：

~~~bash
uv run python -m goodprice.media.tools --destination data/media-tools --cache data/media-downloads
~~~

Linux 预编译包面向 glibc 2.28 及更新系统；Alpine 等环境请优先使用项目 Docker 镜像或系统已提供的 FFmpeg。macOS 的系统运行权限仍由系统管理。下载或工具运行失败会明确提示，不影响网页和图片功能。
视频默认最大100MiB、180秒，下载60秒、解码30秒，缓存1GiB/7天；处理中的视频和临时输出同样计入磁盘预算。
缓存被清理后保留证据摘要与时间位置，页面显示文件不可用；媒体文件通过内部编号访问，不公开签名下载地址或本地路径。
相同内容的签名URL变化不会单独触发重复视觉收费，内容/需求/模型/选图设置变化才使分析缓存失效。

### 导航与设置整理

列表的任务、状态、价格状态、排序、已加载范围会带入详情及操作返回链接。加载更多不再反复请求同一页，
页面返回与原生后退可恢复列表位置；选择商品或操作表单时不自动替换正在使用的列表。
设置分为账号、模型、通知、媒体与资源，单独保存互不覆盖，凭据留空保持原值，清除需明确确认。
页面使用随包提供的 HTMX 和预编译样式，保留现有简洁界面，普通启动不需要连接 CDN 或安装 Node.js。
维护者修改样式类后可按 `goodprice/web/static/THIRD_PARTY.md` 重建 CSS。

设备建议只在本机检测 CPU、内存及容器限额，不上传机器标识或自动提高配置；低占用/均衡仅设置工作并发，
不会增加视觉输入、开启视频或提高访问频率。设置页显示保存配置与内存保护后的实际并发；内存不足时暂缓派发，恢复后继续。

### 分阶段执行与恢复

应用使用单进程协调器，把搜索、详情、解析、媒体、模型、聚合拆成持久化步骤。默认允许两个任务分阶段推进，
抓取、媒体、模型工作并发各1；慢模型期间可继续抓取另一任务。取消原有整任务结束后的固定300秒等待，
保留同账号单页面导航和默认10秒平台间隔。普通启动不需要Redis、Celery或Node.js。

默认模型上限10次HTTP请求/分钟，每轮最多30个详情、60次模型尝试和15分钟墙钟时间；重试也占配额，
429的Retry-After会延后请求。超出预算或工作容量的候选保留游标，下轮继续；暂停、删除或修改任务后拒绝旧结果。
降低并发时先排空正在执行的步骤。浏览器在所属线程内复用，任务间使用独立上下文；同一数据目录只运行一个应用进程。

每个规格按自己的确价与证据独立评分，再在当前有效、已完成的候选中比较。内容、提示词、需求或模型配置变化使缓存失效；
批次成员变化不重新请求已缓存的独立评分。每次视觉输入仍遵守媒体设置，不通过增加图片或自动拆分请求来加速。
本轮分析期间仅价格过期、其他已采集内容未变时，可刷新价格并复用已采集媒体；这不表示媒体被重新下载或核验。

通知按渠道独立持久化，发送前重新检查规格价格和任务条件。已成功渠道不自动重发；进程中断或超时可能显示“结果未知”，
需自行核验后确认重试，可能重复。删除尚未发送的通知会取消其投递，正在发送的通知无法撤回。

持久化和恢复会增加SQLite读写开销，纯本地无网络工作不一定比串行实现快。离线对照可运行
`uv run --locked python scripts/benchmark_stages.py --rounds 3 --output output/benchmark`，
报告相同30件合成商品的覆盖、冷/热模型调用、SQL、耗时和Python资源；压缩逻辑时钟排除真实导航等待，不能用作真实平台提速比例。
本次升级的验证范围和已知开销见 [升级验证记录](docs/validation/2026-10-27-phase3-milestone.md)。

应用现使用无导入副作用的工厂；自定义 ASGI 部署请使用 `uvicorn goodprice.main:create_app --factory`，
原有 `python -m goodprice` 启动方式不变。升级旧库前先停止服务并备份数据库，回退使用旧镜像与备份库成对恢复。

配置文件：

~~~text
.env.example   配置模板
.env           本地配置，不要提交
~~~

主要配置项：

| 配置项 | 作用 |
| --- | --- |
| XIANYU_COOKIE | 闲鱼登录 Cookie；也可以在设置页使用一键登录 |
| LLM_BASE_URL / LLM_API_KEY / LLM_MODEL | OpenAI 兼容文本模型 |
| VISION_BASE_URL / VISION_API_KEY / VISION_MODEL | 图片品相分析模型；不配置时跳过品相分析 |
| SERVERCHAN_SENDKEY | Server酱通知 |
| WECOM_WEBHOOK | 企业微信群机器人 |
| FEISHU_WEBHOOK / FEISHU_SECRET | 飞书机器人及可选签名密钥 |
| GOTIFY_URL / GOTIFY_TOKEN | Gotify 通知 |
| JEV_ENABLED | 启用实验性的 Jev 判断层 |
| JEV_BACKEND / JEV_API_KEY | Jev 后端和可选官方服务密钥 |
| PROXY | Docker 构建及运行时使用的 HTTP 代理 |
| BIND_ADDRESS | Docker 端口绑定地址，默认 127.0.0.1 |
| DEFAULT_CRAWL_INTERVAL_MINUTES | 默认抓取间隔 |
| DEFAULT_CRAWL_JITTER_MINUTES | 请求随机抖动 |

Web 设置页中的配置会保存到数据库，并覆盖 .env 中的默认值。不要把 .env、Cookie、API Key 或 data/ 提交到仓库。

## 数据与备份

Docker 和本地运行都会在项目的 data/ 目录中保存 SQLite 数据库、Cookie、日志和 noVNC 密码文件。建议：

- 定期备份 data/goodprice.db；
- 不要把 data/ 目录上传到公共仓库；
- 不要把 noVNC 端口暴露到公网；
- 迁移到 NAS 时同时迁移数据库和配置，并检查文件权限。

## 发版与分支

日常开发合并到 `main`。发版前同步 `pyproject.toml` 和 `uv.lock` 的版本，更新 `CHANGELOG.md`，并在 `docs/releases/` 写好对应标签的发行说明。

推送 `vX.Y.Z` 标签后，GitHub Actions 会运行三个平台的测试，再构建 Windows x64 发行包和 GHCR 镜像。两个构建都成功后，流程会公开 GitHub Release 和校验文件。 [发布流程](.github/workflows/release.yml)

## 开发与测试

使用 uv：

~~~bash
uv sync --extra dev
uv run pytest -q
~~~

使用 Conda：

~~~bash
conda activate good-price
python -m pytest -q
~~~

Docker 构建校验：

~~~bash
docker compose config --quiet
docker compose build second-eye
~~~

## 项目结构

~~~text
goodprice/crawler/       闲鱼适配器、Playwright 登录与解析
goodprice/analysis/      LLM、视觉分析和 Jev 判断层
goodprice/notify/        通知渠道
goodprice/services/      设置、任务、抓取流水线和队列
goodprice/web/           Web 路由和模板
tests/                   自动化测试
scripts/start-docker.sh  Linux/macOS/NAS 的 Docker 辅助脚本
.github/workflows/       CI 与 GHCR 发版流程
~~~

## 免责声明

- 本工具不保存第三方平台账号密码，只保存用户主动提供或登录产生的 Cookie。
- 请遵守目标平台服务条款，合理控制请求频率。
- 因使用本工具导致的账号限制、数据丢失或其他问题由使用者自行承担。

## 路线图

- [ ] 更多二手平台适配器
- [ ] 收藏链接盯降价 / 下架
- [ ] 更丰富的价格走势图表
- [ ] 通知图片和图文消息
- [ ] 商品视频解析
