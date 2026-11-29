# Monitor Intelligence Hub

精简版「Meltwater」——以**品牌为根**的品牌 / 竞品数据情报平台。围绕真实数据采集，把销售、营销、用户之声、网页动态聚合到一个工作区，并支持跨品牌竞品对比。

- 后端：FastAPI + Uvicorn + Pydantic + SQLite（WAL），连接器（Connector）框架驱动真实采集。
- 前端：React + Vite + TypeScript + React Router + TanStack Query + Recharts，Tailwind v4 + Geist，Vercel 风格亮/暗双主题（设计参考根目录 `DESIGN.md`）。
- 网页快照：Playwright 同时生成整页 PNG 与离线 HTML 归档，并结合视觉差异、文本证据和多模态大模型分析网站变化。

## 信息架构

```
品牌（自家 / 竞品）
├── 经营总览        跨维度 KPI 与高优先级信号
├── 销售监控        Amazon / 独立站 / 其他电商 / 线下（时序 + 人工录入）
├── 招聘监控        Boss 直聘 / LinkedIn 职位、JD 变化与员工动态
├── 营销监控        媒体公关 / 广告 / 红人 / 社群 / 社交
├── 用户之声(VoC)   情感·主题分析、预警、责任分派、闭环
├── 网页快照        PNG + 离线网页归档 + 视觉/文本变化与周期分析
└── 数据源采集      连接器控制台（分档采集）

全局：竞品对比 · 品牌管理（品牌 / 产品 / 链接）
```

## 经营总览洞察

经营总览的「经营情报洞察」读取销售、市场、招聘、营销、用户之声和网页动态的可用统计，并结合上一个等长周期和周期末最近 7 天的对照。评论正文、App 版本与评分快照、广告素材、招聘 JD、网页变更按渠道和实体分层抽样；达到读取上限或缺少历史数据时会明确标注，不能把样本量变化直接解释为业务增长。

- **优先关注**：最多 4 条，先呈现客诉、评分、产品/官网变化和关键动作信号，并给出高/中优先级与后续核查方向。
- **深度预测与洞察**：最多 3 条，必须有至少两个板块、两个独立来源组的原始明细支持；展示事实、推断、业务意义、替代解释和后续验证条件。
- 展开证据链可查看原始日期、指标、原文与对应业务明细。份额估算、跨板块重复收录及同源转述不能重复算作独立支持；批量入库的时间集中不能直接视作集中发布。
- 结果沿用 24 小时缓存，可点击「重新研判」更新。未配置模型或模型暂不可用时显示系统统计，不生成动作假设。实现分别位于 `server/overview_evidence.py`、`server/ai.py` 和 `src/components/OverviewResearch.tsx`。

## 数据源分档

| 档位 | 含义 | 连接器 |
| --- | --- | --- |
| 第 1 档 | 免费、无需凭证、可直接采真实数据 | Google News、Reddit 搜索、YouTube/Instagram/TikTok 官方账号、App Store / Google Play 评论、品牌站点分析、网页快照 |
| 第 2 档 | 需配置凭证后启用完整发现 | X 红人 recent search、Instagram / TikTok 关键词与 Hashtag 发现、Meta 广告库、YouTube、Discord、Facebook 群组 |
| 第 3 档 | 难获取，预留接缝 + 手动录入 | Amazon 竞品销量、线下销售 |

第 2 档凭证通过环境变量提供（可选）：

```
YOUTUBE_API_KEY=...
X_BEARER_TOKEN=...         # X API v2 recent search（最近 7 天）
ENSEMBLEDATA_TOKEN=...     # IG / TikTok 关键词与 Hashtag 搜索
REDDIT_BEARER_TOKEN=...
DISCORD_BOT_TOKEN=...
FACEBOOK_ACCESS_TOKEN=...   # 同时用于 Meta 广告库
KEEPA_API_KEY=...           # 第 3 档 Amazon 销量接缝
SELLERSPRITE_SECRET_KEY=... # 卖家精灵 OpenAPI（可选，也可在「设置」中填写）
```

## 销售监控

「销售监控」围绕**链接 → Listing → 每日快照**展开，配置即自动开启监控：

1. 在「品牌管理」的销售渠道里填入链接并保存，系统立即开始首次采集：
   - Amazon：填**店铺/品牌页**（如 `https://www.amazon.com/s?me=<卖家ID>&marketplaceID=...`）会展开该店铺的全部在售 Listing；填单品 `/dp/<ASIN>` 则监控单个 Listing。
   - 独立站 DTC：填**店铺/系列页**会发现其商品页；填单品页则监控该页。
2. 每个 Listing 进入 Listing List（`sales_listings`），每天采集一条快照（价格、排名/BSR、评分、评论数、SKU、库存、销量估算）写入 `sales_metrics`，并对标题/图片/SKU/库存做**变更识别**。
3. 在销售监控页可：按**全局维度**（产品聚合总销量）/**渠道维度**查看，按**产品筛选**，给每个 Listing**映射产品**、单独**开关监控**、查看**历史趋势与变更记录**，或**立即同步**。

数据获取采用**可插拔的 Provider 适配器**：

| 渠道 | 默认 Provider | 升级路径 |
| --- | --- | --- |
| Amazon | 尽力爬取（受反爬限制，字段可能不全） | 配置卖家精灵 `secret-key` 后优先用其 OpenAPI（销量/排名更可靠） |
| 独立站 / 其他电商 | 通用爬取（解析 schema.org `Product`/`Offer` JSON-LD） | — |
| 线下 / 其他 | 人工录入 / CSV | — |

> 卖家精灵 OpenAPI 为**独立付费**产品（按接口计费，`secret-key` 请求头），需联系其商务开通；常规网页/插件账号不含 API。未配置时销售监控自动走爬取，配置后无需改动即切换。在「设置」弹窗填写 `secret-key`（也支持 `SELLERSPRITE_SECRET_KEY` 环境变量）。

## 应用商店身份与份额口径

在品牌管理配置 App Store / Google Play 链接后，采集和历史记录展示均以这些链接的应用 ID 为准；某个国家未上架时保留缺失，不用同名搜索结果替代。仅配置 iOS 的品牌不会自动挂上同名 Android 应用。未配置链接时，自动发现必须核对商店提供的开发者网站与品牌官网域名；名称相似或评分较多不再作为官方身份依据。

“App 评分样本份额”使用商店累计评分，并非日期区间内新增下载或硬件销量。Google Play 的全球累计评分按包名只计一次，不混入单个国家统计；App Store 按应用 ID 和国家去重，使用最近一次采集值。评分推算的下载量仅作参考，不重复计权。确认或更换官方应用链接后，通过 `/api/market-share/snapshots/refresh` 重算历史快照；错误原始记录保留用于审计，但不进入该品牌的记录列表和份额统计。

## 招聘监控

招聘监控支持 Boss 直聘、LinkedIn 职位与 LinkedIn 人员动态。通过品牌下 `dimension='hiring'` 的链接配置公司 Jobs/People 采集入口，并按日保存岗位/JD 快照、上下线状态和人员公开动态。公司 People 页发现的普通员工只进入候选名单；手动添加或标记为“重点”的人员会额外按日保存个人页头衔/职位快照并检测履历变化。

BOSS 与 LinkedIn 采用不同采集方式。LinkedIn 保持后台 Cookie 采集；BOSS 使用本机持久化登录浏览器，由 Codex 定时任务每天运行 [`tools/boss_browser_worker.py`](tools/boss_browser_worker.py)。首次运行 `python -m tools.boss_browser_worker --headed --wait-for-login 180`，人工完成登录或安全验证；日常运行 `python -m tools.boss_browser_worker --headless --max-jobs 40`。worker 只读取已配置的 active BOSS 招聘链接，通过现有 `/api/hiring/browser-capture` 入库，不复制 Cookie、不处理或绕过验证码。列表页用于发现岗位，详情页补充 JD 并记录明确的岗位下线；不完整列表不会把未出现的岗位误判为下线。

[`browser_extensions/hiring_capture`](browser_extensions/hiring_capture) 浏览器助手继续作为 BOSS 手动补采工具，可从正常登录且能看到内容的当前列表/详情页一键回传 Monitor。

重点人员页提供“导入企业员工”：从当前品牌启用的 LinkedIn 公司 `/people/` 页面更新员工候选池，再通过搜索、全选或逐人勾选决定哪些公司员工进入持续监控；批量选择不会取消手动添加的重点人员。

招聘监控还提供“招聘组织雷达”：按部门、岗位族、城市和日级新增/下线趋势整理招聘信号，并把 LinkedIn 企业员工显示为可见样本下界。岗位数量代表招聘需求，不等于真实 headcount；每组信号带证据和置信度，避免把公开招聘数据误读为完整组织人数。

在已配置大模型 Token 时，招聘组织雷达可以进一步生成部门与地区的人数区间估算。估算输入包含岗位节奏、岗位分工、城市、可见员工样本和品牌公开元数据；结果只显示区间、假设、证据 ID 与限制，不把模型推断写成实际员工数。结果按窗口缓存 24 小时，可手动重新估算。

## 社媒官方账号自采

在「品牌管理 → 社媒」配置公开账号主页后，系统会立即采集并按日刷新：

- YouTube：公开 Atom feed + 频道页结构化数据 + 网页互动指标。
- Instagram：优先读取公开主页，主页受限时回退到官方公开嵌入页，再尝试无登录 Chromium 接口；采集平台公开提供的近期帖子、粉丝和互动指标。嵌入页通常只提供最近 6 条，不能视为账号全部历史。隐藏的点赞数不记为真实的 0。
- TikTok：公开主页资料 + `yt-dlp` 网页提取，采集最近视频、播放、点赞、评论、转发和粉丝数。
- X：配置 X API v2 Bearer Token 后调用 `recent search`，采集最近 7 天公开帖子、作者和互动指标。

Instagram 封面采集后保存在持久化目录 `data/social-covers/`，避免 CDN 临时链接到期后丢图；历史帖子封面失效时，通过该帖的官方公开嵌入页恢复并缓存。营销监控的社交媒体页展示每个账号的最近状态和错误；部分账号失败或尚未支持时，官方社媒源标记为部分可用，不再统一显示成功。采集失败的账号每小时重试，成功账号按 24 小时刷新。

Instagram / TikTok 的关键词与 Hashtag 发现需要配置 `ENSEMBLEDATA_TOKEN`。Instagram 先用搜索结果发现匹配用户和标签，再读取这些用户的近期公开帖子；TikTok 直接读取关键词和 Hashtag 搜索结果。没有 Token 时只保留有限的公开主页 fallback，不能视为完整关键词监控。X 的官方 recent search 需要 X API Bearer Token，且最多覆盖最近 7 天；没有 Token 时会明确标记为“需配置”。所有路径都只处理公开内容，不绕过登录、验证码、私密账号或平台访问控制。

## 本地运行

前置：Python 3.10+、Node 18+。

```bash
# 1) 后端依赖
pip install -r requirements.txt

# 可选：整页截图（不装则用本机浏览器/栅格文字回退）
pip install playwright && python -m playwright install chromium

# 2) 前端依赖与构建
npm install
npm run build

# 3) 启动（serve 构建产物 + API + /snapshots）
npm run server
# 打开 http://127.0.0.1:8790
```

开发模式（前端热更新，自动代理 /api 与 /snapshots 到 8790）：

```bash
npm run server      # 终端 A
npm run dev         # 终端 B → http://localhost:5173
```

## 阿里云部署与维护

- Monitor 生产环境运行在阿里云服务器 `47.79.224.196`，Kicksonar 运行在独立服务器 `47.82.154.207`。两个项目使用独立 Docker Compose、数据目录和公网入口。
- 推送或合并到 GitHub 的 `main` 分支后，`.github/workflows/deploy-monitor.yml` 会先验证前后端和发布回滚测试，再通过 SSH 传输当前提交的源码归档。阿里云服务器在 `/opt/monitor/.deploy-src` 中利用本机 Docker 层缓存构建镜像；切换前会停止旧容器并备份 SQLite，随后检查内网 API、前端资源和公网入口。启动失败、健康检查失败或 SSH 任务中断时，会一起恢复旧 Compose、旧镜像和数据库。
- GitHub Actions 需要配置 `ALIYUN_MONITOR_SSH_KEY` 和 `ALIYUN_MONITOR_KNOWN_HOSTS` 两个 Actions Secret；部署密钥只用于新 Monitor 服务器。
- 生产 Docker 镜像会安装 Playwright Chromium，用于生成真实网页 PNG；如果时间线出现 `Generated visual snapshot fallback`，应先检查 GitHub Actions、容器日志和 Chromium 资源限制。
- SQLite 数据库与网页快照都存放在新机 `/opt/monitor/data`，容器内挂载到 `/app/data`，避免重新发布后丢失历史数据和截图。
- 每次功能修改或 Bug 修复完成后，应先运行相关测试与 `npm run build`，必要时同步更新 README，然后提交并推送到 GitHub。
- 推送后检查 GitHub Actions、`http://47.79.224.196/api/health` 和生产页面。

### 公网访问口令

登录 HTTPS 网站后，打开「MCP / CLI 接入」。选择 Codex，点击「复制接入消息」，粘贴到 Codex 对话框并发送。消息中的一次性接入码有效期为 10 分钟。Codex 在本机兑换并保存只读密钥，随后调用 `monitor_overview` 查询品牌数和记录数。可在本次页面中撤销接入。公开实例的消息只包含服务地址和连接说明。

Cursor 和 Claude Code 用户可以选择对应客户端，生成密钥并复制完整配置。每把密钥仅能访问只读的 `/mcp`，轮换网站口令后旧密钥失效。

使用自有域名部署时，在应用容器设置 `DOMAIN` 为该主机名。Claude Desktop 的本地连接和独立 CLI 仍可使用页面上的接入包（Python 3.9+）。

在 GitHub Actions 的仓库 Secrets 中设置 `MONITOR_ACCESS_CODE`，再运行 **Deploy Monitor to Aliyun**。把原来的网址和同一个口令发给朋友即可。浏览器会保存 30 天的访问凭证。更换口令并重新发布后，旧凭证随即失效。删除 Secret 后重新发布即可关闭门槛。

首页、API、静态资源和快照都由服务器拦截。健康检查 `/api/health` 继续只返回 `{"ok":true}`。脚本访问可发送 `Authorization: Bearer <口令>`。公网使用 HTTP 时，网络传输是明文的。

本机 Docker Compose 可在 `.env` 设置同名变量。直接运行 Python 时通过进程环境传入，并在 FastAPI 端口打开构建后的站点。

### Codex 代码交付约定

- Codex 完成任何代码修改后，默认必须运行与改动风险相匹配的测试或构建检查。
- 验证通过后，Codex 必须自动将本次相关改动提交并推送到 GitHub，不需要用户重复提醒或另行授权。
- 默认只暂存本次任务涉及的文件或代码片段，不能把工作区中其他未确认的改动一并提交。
- 从默认分支开发时使用 `codex/` 前缀创建分支；推送后创建 PR，并向用户提供分支名、提交记录和 PR 链接。对于用户需要在生产页面核对的改动，交付完成标准还包括合并到 `main`、确认阿里云部署成功，并通过线上 `/api/health` 检查，不能只停留在 Draft PR。
- 如果 GitHub 身份验证、远端权限或分支冲突阻止发布，Codex 应先自行排查和修复；只有确实需要用户完成账号授权时才请求一次必要操作。

### 浏览器采集资源保护

Meta 广告库和 Instagram 浏览器 fallback 在一次性 worker 内运行，同一 API 进程最多运行一个浏览器采集任务。默认任务总时限为 90 秒；主机可用内存或容器可回收余量低于 384 MiB 时暂缓启动，运行时低于 160 MiB 或进程组 RSS 超过 320 MiB 时强制回收 worker 与 Chromium 子进程，并对相同采集器退避 30 分钟。采集开始、结束、进程组内存峰值与错误都会写入应用日志。

采集保留网页正文、脚本、样式和数据接口，阻止加载图片、视频、字体等资源，并限制单次浏览器请求数。小内存环境下 Meta 每次最多采集 200 条、滚动 20 轮；触及预算时保留已采内容并明确标记部分采集，不将未完整加载的结果当作全量。Instagram 优先使用普通网页和公开嵌入页，仅浏览器 fallback 消耗 worker 预算。生产仍保持 640 MiB 容器上限。可通过 `MONITOR_COLLECTOR_*` 环境变量调整阈值。

看门狗通过一次 Docker 查询读取一致的状态；查询超时视为状态未知，跳过恢复。已确认不健康的运行中容器才执行 restart，已退出容器执行 start；仅确认容器不存在时使用 Compose。恢复命令有强制终止上限，同一主机每 10 分钟最多尝试一次恢复。更新脚本后按 `deploy/aliyun/autodeploy/README.md` 的安装命令刷新主机服务。

### 网页快照任务调度

- 每个网页监控任务都可以单独编辑名称、URL、范围、子页上限、运行状态，以及页面检查/完整截图频率。
- 页面检查只抓取可见文本并判断相对最近快照是否发生变化；内存充足时完整快照会启动 Chromium，并在同一次渲染中保存整页 PNG 和自包含 HTML 归档，两种频率独立配置。
- 监控列表展示下次检查时间、下次截图时间及倒计时；暂停任务后自动调度停止，仍可手动点击「立即截图」。
- 当前后台调度器默认每小时扫描一次到期任务，因此实际开始时间可能晚于预计时间少量时间。
- 正常模式的完整截图前会自动逐屏滚动页面，触发懒加载图片、视频、iframe 和背景资源，再回到顶部生成整页 PNG。
- 生产环境的 Chromium 截图运行在一次性 worker 进程中，超时会连同其子进程一起回收，避免截图长期占住 API 线程；Linux 内存压力下也优先回收这个 worker。内存低于安全阈值时自动按视口分块并拼接为整页 PNG，同时生成受限 HTML 归档；内存继续下降时会进入紧急安全模式，使用更窄视口、更小分块并关闭 GPU，仍优先尝试真实整页截图，只有 Chromium 实际失败、超时或被 OOM 回收后才生成栅格回退图。
- 服务重启后调度器默认等待 5 分钟再恢复到期任务；恢复阶段所有后台采集与网页截图共用一个全局浏览器任务槽，并且每轮最多恢复一张网页截图，避免重启后集中启动多个 Chromium。截图超时/OOM 仍按失败退避策略处理，API 健康检查优先保持可用。
- Linux 生产 worker 在安全模式下直接通过 Chromium DevTools 协议驱动浏览器，省去额外的 Playwright 驱动进程；可用内存低于 768 MiB 时启用受限视口、420px 分块、单 renderer、128 MiB JS 堆上限，并跳过 GIF/视频请求，低于 320 MiB 时再启用紧急拼接上限。浏览器仍运行在一次性隔离进程组内，单 worker、640 MiB 容器上限、PID 限制、超时强杀和 OOM 优先回收共同保护小型主机。截图元数据继续使用 `capture_method: playwright` 兼容既有接口，并以 `engine: chromium_cdp` 标明实际引擎。
- HTML 归档会尽量内嵌页面 DOM、CSS、JavaScript、图片和字体，视频只保留封面；归档回放运行在无同源权限的沙箱中，禁止联网、表单提交和外部跳转，避免归档脚本访问 Monitor 的 Cookie/API。
- 交互归档会在用户查看截图时后台预载，切换后显示明确的加载状态；归档文件使用长期缓存和版本参数，重复打开同一快照时可直接命中浏览器缓存。
- 打开单张快照或历史详情弹窗后，后台时间线会暂停继续下载数 MB 的长截图；切换到「变化对比」时，尚未完成的交互归档预载也会暂停，并将局部对比图提升为最高加载优先级。对比模式会先展示可横向切换的 BEFORE / AFTER 视觉区域，再在下方补充文字变更，避免用户只看到 added / removed 文本却误以为对比图缺失；对比图显示明确的加载动画，加载完成后再渐显，避免大文件并发下载造成长时间空白。
- 日期范围相关的动态 API 明确禁止浏览器与代理缓存；切换 24 小时、7/30 天或自定义范围时，统计卡片和时间线会展示加载状态，成功后再显示结果，避免旧的空响应长期缓存或把请求中的空数组误显示成“0 张快照”。
- 为缩短首次打开时间，归档中的大尺寸 PNG/JPEG/WebP 会缩放到回放所需分辨率并重新编码为 WebP，原站脚本移动到正文末尾延迟执行，让页面内容先显示；用于变化分析的原始 PNG 截图不会被压缩。服务启动时会一次性优化 Volume 中的旧归档并同步更新文件大小。
- 普通 HTML 预抓若遇到 HTTP 403/429、超时或其他公开站点访问错误，不会再提前终止快照，而会继续用 Chromium 直接打开真实页面；Chromium 成功后会回传最终 URL、标题和可见文本用于快照及变化分析。Chromium 若返回 `local_rate_limited`、HTTP 429/5xx 等错误占位页，会更换页面并分段重试；直接导航持续受限但预抓 HTML 可用时，则在原站 URL 下重新渲染真实 HTML。所有可信方式都失败时不会写入截图、归档或变化分析，也不会推进上次成功截图时间。任务先按 10、30、60、180 分钟自动补拍，随后每 6 小时恢复重试；连续失败超过 8 次后，完整 Chromium 截图进入 24 小时保护，但系统每小时只做一次轻量 HTML 恢复探测，一旦目标站恢复访问便在下一轮调度立即补拍，无需白等到熔断结束。阿里云生产部署使用独立公网出口，双栈目标站可避开被限流的共享 IPv4 路径。网页截图使用独立调度线程每分钟检查，监控卡片会显示失败次数、限流熔断状态、轻量探测时间和下次补拍倒计时。
- 多个监控任务指向同一个规范化 URL 时，30 分钟内会复用最近一次成功抓取的页面内容，并为每个任务复制独立的 PNG 与 HTML 文件；这样既保留各自完整历史和删除能力，也避免同一公网出口短时间重复访问目标站点而触发 429。
- 归档会为常见注册/营销弹窗的关闭按钮、Cookie 接受/拒绝按钮和 Esc 键提供安全兜底；回放启动及页面变化后都会清除原站遗留的滚动锁，即使克隆 DOM 丢失原事件监听，也能关闭遮挡并继续向下浏览。服务启动时会自动升级 Volume 中已有的 HTML 归档，无需重新截图。
- 单张快照可从卡片右上角或历史详情中删除，系统会二次确认并同步清理 PNG、HTML 与相关分析缓存；「查看更多」提供按年、月和具体抓取时间浏览的完整历史面板。
- 网页快照页复用全局日期范围选择器，支持 24 小时、7/30 天、3/6 个月、1 年和自定义日期；系统统计变化天数、平均变化间隔、严重度、活跃页面，并自动与上一等长周期环比。
- 视觉变化先由本地图像算法计算变化比例和区域；用户点击「生成 AI 分析」后，系统只把最重要的前后截图区域及文本证据交给支持图片输入的大模型，并缓存相同快照集合的分析结果。

### 网页快照存储与模型要求

- 阿里云主机的 `/opt/monitor/data` 持久化目录挂载到容器 `/app/data`。每次完整快照会新增一个原始 PNG 和一个经过回放优化的 HTML 文件；抓取阶段最多处理约 30 MB 资源，写入前会压缩大图，长期运行时仍应配置容量监控和保留策略。
- `Pillow` 用于本地截图差异计算；生产依赖已写入 `requirements.txt`。
- AI 快照分析需要设置页中的模型支持 Anthropic Messages 图片内容块；未配置 Token 时，日期筛选、视觉统计和周期环比仍可正常使用。
- 动态接口、登录态、WebSocket、Canvas、Service Worker、跨域 iframe 和完整视频无法保证离线复原；这类限制会在归档和 AI 分析中标注，不应视为完整的 Web Archive 替代品。

## 快速上手

1. 进入「品牌管理」，输入官网 URL 一键抓取信息创建品牌（可标记竞品），填写监控关键词。
2. 在「数据源采集」对该品牌运行第 1 档连接器（如 Google News）拉取真实数据。
3. 在「网页快照」添加竞品官网 / 定价页，自动截图并跟踪变更。
4. 在「用户之声」录入或导入 CSV 反馈，查看情感 / 主题分析与闭环任务。
5. 用「竞品对比」横向比较多品牌表现。

## 目录结构

```
server/
  app.py            FastAPI 入口（python -m server.app）
  config.py db.py   配置 / 数据层（schema + 迁移 + WAL）
  fetchers.py       带 SSRF 防护的抓取 + RSS/页面解析
  nlp.py records.py 情感/主题分析 + 统一记录读写
  snapshot.py       截图引擎 + 变更分析
  scheduler.py      后台定时采集
  connectors/       连接器框架 + 注册表 + 采集器实现
  domains/          分域 router（brands/content/sales/web/sources/insights）
src/
  lib/              api 客户端、query hooks、格式化
  components/       ui 基础组件、charts、布局壳
  features/         各板块视图
DESIGN.md           Vercel 设计语言参考（来自 awesome-design-md）
```
