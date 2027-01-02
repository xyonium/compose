# firecrawl

这个分支是部署 firecrawl 的专用分支，与 main 完全独立（orphan branch），只包含部署所需文件。现居 [xyonium/compose](https://github.com/xyonium/compose) 仓库。

> **分支经安全清洗重建（2026-10，单 commit 起点）**：域名、registry 主机名、内网
> 主机名一律不入库——对外域名走 `${FIRECRAWL_DOMAIN}`，私服 mirror 走
> `${JCR_REGISTRY}`，MinerU 地址走 `${MINERU_BASE_URL}`，真实值全部由部署平台
> 项目 env 注入（见下方凭据表）。清洗前历史（含 2026-09 自 xyonium/firecrawl 迁入的
> digest 链）已销毁，仅 backup bundle 留存仓库 backups/（不进 git）。

> **当前上游钉版与兼容层（2026-12-28）**：`docker-compose.yaml` 已通过 compose v5.8.1 重新生成并钉到 2026-12-28 最新 4 个上游 digest（`firecrawl` v2.11.989 / `firecrawl-mcp-server` 3.47+ / `playwright-service` / `nuq-postgres`）。由于上游 `#5300` 删除了 RunPod OCR、`#6058` 删除了内置 `research-proxy` 路由与 `RESEARCH_PROXY_URL` 读取，本栈不再依赖上游官方开关，而是通过唯一源码 [`scripts/api-compat-preload.js`](scripts/api-compat-preload.js) 在 API 启动时注入扩展兼容层（`fc-compat`），恢复扫描件 OCR 与 research/developer 端点及 `categories` 路由。

| 文件 | 用途 | 谁来改 |
|---|---|---|
| `docker-compose.yaml` | **预合并生成文件**：上游 compose + 平台自定义层合并后的最终结果，且 firecrawl 系镜像已按 digest 钉版，部署平台直接使用它（`${VAR}` 变量保留，由平台的项目 env 注入） | **只由机器人/同步流程生成**，手改会被覆盖 |
| `docker-compose.upstream.yaml` | 上游 [firecrawl/firecrawl](https://github.com/firecrawl/firecrawl) 的原样拷贝 | **只由机器人改** |
| `docker-compose.portainer.yaml` | 我们的全部自定义（镜像源、restart、traefik、reverse-proxy 网络、api 兼容预加载与启动 patch、mcp 3.47+ 启动 patch、数据卷） | **要调整部署只改这个文件** |
| `scripts/api-compat-preload.js` | **API 兼容预加载层唯一源码**（`fc-compat` 扩展）：通过 `NODE_OPTIONS=--require` 注入 API 进程，恢复 `research-proxy` 兼容路由、`/v2/search` 的 `categories` 处理及 PDF OCR 兜底包装 | 手改源码后跑 `scripts/sync-api-compat.py --write` 嵌入 portainer compose |
| `scripts/sync-api-compat.py` | 确定性打包脚本：将 `scripts/api-compat-preload.js` 做 gzip(`mtime=0`)+base64 后写入/校验 `docker-compose.portainer.yaml` 的 `# BEGIN FC-COMPAT-PRELOAD` 块 | 按需维护，`--check` 必须通过 |
| `research-proxy/` | research 上游 shim 源码（FastAPI）：桥接 papers-service（/papers/*）+ reach-mcp（/reach/read_url，mcpo）+ GitHub API + UniProt REST（/proteins），让 cloud-only 的 research papers / similar / read / protein lookup / code search 端点自托管可用。镜像由本分支的 `research-proxy-image` workflow 构建到 ghcr 并把 digest 钉回 compose | 手改源码，推送后自动出图+钉版 |
| `papers-service/` | paper-search-mcp 的替代（FastAPI，端口 3200）：research-proxy 的 /papers/* 上游。检索直连公开学术 API（镜像构建时打进 [paper-search](https://github.com/xyonium/paper-search) 仓库 tool.py 的全部直连适配器，含 scholar 三级链），read 轻量直连，读不了 404 由 shim 落 reach-mcp。镜像由 `papers-service-image` workflow 构建+钉版 | 手改源码，推送后自动出图+钉版；tool.py 升级后手动 workflow_dispatch |
| `pdf-ocr/` | PDF/图片 OCR 适配器源码（FastAPI）：实现 RunPod MU serverless 契约（`POST /runpod/v2/{pod_id}/runsync`，PDF）与原生图片 OCR 端点（`POST /v1/ocr`，供 MCP `firecrawl_read_image` `mode: "ocr"` 调用），转发到自托管 MinerU。镜像由 `pdf-ocr-image` workflow 构建+钉版 | 手改源码，推送后自动出图+钉版 |
| `browser-sidecar/` | 供 MCP `firecrawl_browser` 的内部浏览器 sidecar（FastAPI + Playwright + 真实 Google Chrome + Xvfb + 本地 SSRF 校验代理）：`POST /v1/browse` 支持 wait/scroll/click/press/screenshot，返回文本 + MCP image block。仅 `backend` 网络、无公开端口。镜像由 `browser-sidecar-image` workflow 构建+钉版 | 手改源码，推送后自动出图+钉版 |
| `browser-camoucat/`（同 `browser-sidecar/` 代码） | 独立的 Camoucat（Gecko/Former Camoufox）强反爬 sidecar 镜像：`BROWSER_ENGINE=camoucat`，同一 `/v1/browse` API；Gecko SSRF 代理/DoH/WebRTC 加固；空闲自动关闭、按需占内存；仅 `backend` 网络、无公开端口。镜像由 `browser-camoucat-image` workflow 构建+钉版（约 6GB） | 手改源码，推送后自动出图+钉版 |

### firecrawl-mcp 速览（3.47+ 适配）

- `docker-compose.portainer.yaml` 的 `firecrawl-mcp.command` 在启动时将 `/app` 拷到 `/tmp/app-root` 对 `dist` 打补丁后再 `exec node /tmp/app-root/dist/index.js`（2026-12-28 已从 3.37.0 适配至 **3.47+**；`WARN patch drift` 仅告警不崩溃）。
- 环境变量 `FIRECRAWL_MCP_LIBRARY_SKILLS: "false"`（关闭 `firecrawl_save_skill` / library skills 指引），补丁同时禁用所有 cloud-only 工具：`find_tools`、`alexandria_library_*`、`save_skill`、`monitor`、`usage`（credit_usage）、`agent` / `agent_status`、`interact` / `interact_stop`、`job` / `batch`（`registerJobRunTools` + `jobToolsAvailable=false`）、`enrich` / `jobs` / `shopping` / `vault` / `creator-alerts`。`firecrawl_research_lookup_protein` 现在由 `research-proxy` 的 UniProt 端点实现并保持启用。
- `gov_search` 绕过 `client.http` 的 origin pinning（3.47+ 新锚点 `const search = (qs) => client.http.get(...)`，保留 3.37.0 括号平衡扫描 fallback），改用纯 `fetch` 直连 `FIRECRAWL_GOV_BASE_URL`（或默认云端免费档）。
- 启动补丁用 `replaceAll` 向 active search schema 注入 SearXNG `!bang` 引导，清空 12 个 cloud-only 插值常量并清理 3.47 profile/tool 描述残余。
- **实际 `tools/list` 暴露 15 个核心工具**：`firecrawl_scrape`、`firecrawl_map`、`firecrawl_search`、`firecrawl_crawl`、`firecrawl_check_crawl_status`、`firecrawl_parse`、`firecrawl_read_image`、`firecrawl_browser`、`firecrawl_research_search_papers`、`firecrawl_research_inspect_paper`、`firecrawl_research_related_papers`、`firecrawl_research_read_paper`、`firecrawl_research_lookup_protein`、`firecrawl_developer_search`、`firecrawl_gov_search`。
- `firecrawl_browser` 是独立工具，不改变 `firecrawl_scrape` 的 actions/screenshot 语义（后者仍受 Fire Engine 限制）；它调用本栈 `browser-sidecar`，默认 vanilla Playwright + 真实 Chrome，支持 wait/scroll/click/press/screenshot，返回文本 + MCP image block。
- 启动 patch 同时把 `firecrawl_browser` 的使用条件注入 MCP server-level instructions（普通文本用 `firecrawl_scrape`，截图/交互用 `firecrawl_browser`），并移除 `firecrawl_scrape` 描述里自托管不支持的 `screenshots` 字样。

### research-proxy 速览

- **上游 `#6058` 已删除内置 `research-proxy` 路由与 `RESEARCH_PROXY_URL` 识别**。本栈仍为 api 服务配置 `RESEARCH_PROXY_URL=http://research-proxy:3100`，但现在由预加载兼容扩展 `fc-compat`（[`scripts/api-compat-preload.js`](scripts/api-compat-preload.js)）读取该变量，并在 `routers.v2` 上挂回：
  - `/v2/search/research/papers`、`/v2/search/research/papers/:id/similar`、`/v2/search/research/papers/:id`、`/v2/search/research/github`、`/v2/search/research/proteins`（非 legacy，透传上游响应）
  - `/v2/research/papers`、`/v2/research/papers/:id/similar`、`/v2/research/papers/:id`、`/v2/research/github`、`/v2/research/proteins`（legacy 别名，2xx JSON 额外追加 `snake_case` 兼容字段）
  - `/v2/search/developer`、`/v2/developer/search`、`/v2/developer`（`GET` / `POST`，映射至 `/v2/code/search`）
- `firecrawl_research_lookup_protein` 端点（`research-proxy` `/v2/research/proteins`）直连 UniProt REST：只查 reviewed Swiss-Prot，支持 accession/entry name/gene/protein name 与 `organism`（默认 9606），返回 `match: found|ambiguous|not_found`、evidence/GO/paperIds；MCP 启动 patch 不再禁用该工具。
- `/v2/search` 的 `categories` 兼容：`developer` 由 `search.plan` hook 调 `research-proxy` `/v2/code/search` 映射结果；`research` 走上游原生 14 个学术站点过滤；`pdf` 走 `filetype:pdf`；`gov` 返回空集（`sources: []`、`routedResults: []`）；`github` 仍被拒绝并提示已移除。
- 旧客户端 body 兼容：`POST /v2/scrape` 会剥离自托管新版已不接受的 `maxAge`（官方 MCP 3.47 也在 400 后做同样回退；这里仅忽略旧字段，不恢复缓存语义），避免 `dsh-web-firecrawl` 等旧客户端整个 scrape 400。
- **鉴权顺序提示**：extension `routes` 挂载在 core auth 中间件之前；当前部署为 `ENV=local`/openAuth 可接受，**若未来启用 API 鉴权，需注意这些兼容路由会绕过 core auth**。
- 需在项目 env 配：`GITHUB_TOKENS`（逗号分隔多 token 轮询，code search
  10 req/min/token）、`SEMANTIC_SCHOLAR_API_KEY`（可选但强烈建议，否则 S2 易 429）
- `/papers/*` 上游走本栈 papers-service（`PAPERS_BASE_URL` 默认
  `http://papers-service:3200`）；`/reach/read_url` 仍走 mcpo（`REACH_BASE_URL` 默认
  `http://mcpo:8000`，经共享网络 `reverse-proxy` 访问）
- 细节见 `research-proxy/README.md`

### papers-service 速览

- paper-search-mcp 已于 2026-09 退役：research-proxy 的 `/papers/*` 上游从 mcpo 切到
  本服务（形状完全一致，shim 只换 base URL）。mcpo 上只剩 reach-mcp 还在用
- 检索复用 paper-search 仓库 tool.py 的 19 个直连源（构建时打进镜像，与 OWUI 工具同源
  同版本）；read 覆盖 arxiv/semantic/pubmed/pmc/europepmc/hal/crossref/openalex/iacr，
  其余 404 → shim 自动落 reach
- stack env 可配（全可选）：`SEMANTIC_SCHOLAR_API_KEY` `NCBI_API_KEY` `CORE_API_KEY`
  `IEEE_APIKEY` `ZENODO_ACCESS_TOKEN` `ZHIHUIYA_APIKEY`，以及 scholar 链用的
  `FIRECRAWL_BASE_URL`/`TAVILY_BASE_URL`/`APIFY_ROTATOR_BASE_URL`（默认值已指向
  mcpo/api-key-rotator，通常不用动）
- 细节见 `papers-service/README.md`

### searxng 速览

- 2026-12 从 Arcane `open-webui-nogpu` 项目迁入本栈（服务名 `searxng`，容器名
  `firecrawl-searxng`）；配置继续挂宿主机 `/mnt/docker/searxng`（含引擎/出口代理/
  `contact_url` 等，不进 git），缓存使用本栈 named volume `searxng_cache`
- 同时接入 `backend`（api 用 `SEARXNG_ENDPOINT=http://searxng:8080` 直连，不再依赖
  宿主机 `3080` 公网/回环地址）和 `owui`（mcpo 的 reach `/searxng` 工具仍用
  `http://searxng:8080` 访问）；宿主机仍发布 `3080:8080` 供外部 UI 兼容使用
- SearXNG 的引擎启停、海外 `1091`/国内 `1081` 出口分流和 `contact_url` 都在宿主机
  配置文件里维护，本仓库只负责服务定义与网络

### browser-camoucat 速览

- 与 `browser-sidecar` 共用 `browser-sidecar/app` 代码和 `/v1/browse` 契约，但**独立镜像/容器**；Camoucat 0.5.13 需要 `playwright<1.63`，不能与 Chrome 侧车的 Playwright 1.66.1 共用 venv。
- 运行 `BROWSER_ENGINE=camoucat`；`firecrawl_browser` 在 `FIRECRAWL_BROWSER_CAMOUCAT_URL` 非空时暴露可选 `engine: "chrome" | "camoucat"`，默认 `chrome`；未配置时 schema 不暴露 `engine`。**不做自动切换**：Chrome 被 403/429/503 拦截时，`[recovery]` 提示 agent 显式重试一次 Camoucat。
- 资源策略：`mem_limit: 3g`、并发 1、队列 2、`IDLE_SHUTDOWN_SECONDS=180`、`MAX_REQUESTS_PER_LAUNCH=25`、`MAX_BROWSER_AGE_SECONDS=1800`、`BROWSER_MAX_RSS_MB=2200`；空闲时只有 uvicorn+Xvfb（约几十到一百 MiB），浏览器按需冷启动。
- Gecko SSRF 加固：本地 SSRF 代理 + `network.proxy.allow_hijacking_localhost`、`network.trr.mode=5`、关闭 HTTP/3、禁用 WebRTC/prefetch；与 `PlaywrightSession` 共用路由守卫和 context 隔离。
- 限制/风险：Camoucat 是 beta（当前 159.0-beta.54），镜像约 6.1GB；对 TripAdvisor/Nopecha Cloudflare 等 IP/挑战型拦截仍可能失败，不能替代住宅代理/验证码策略。
- 临时禁用：把 `FIRECRAWL_BROWSER_CAMOUCAT_URL` 置空并重启 MCP，即可从 schema/路由移除 Camoucat；Chrome 侧车不受影响。
- 细节见 `browser-sidecar/README.md`

### browser-sidecar 速览

- `firecrawl_browser` 通过 `FIRECRAWL_BROWSER_URL`（默认 `http://browser-sidecar:3200/v1/browse`）调用本栈内部服务；它不改变 `firecrawl_scrape`，也不依赖 Fire Engine。
- 引擎：vanilla Playwright + **真实 Google Chrome**（`channel="chrome"`，Xvfb headed），fresh context/请求；不默认 Patchright/Camoucat；后续可加可选引擎。
- 安全：仅 `backend` 网络、无 ports；拒绝非 http(s)、凭据 URL、单段主机名、内部后缀和非 80/443 端口（可配）；Chrome 通过容器内 `127.0.0.1` 校验 HTTP/CONNECT 代理，DNS 解析后拒绝私网/元数据/回环/保留地址，防 DNS rebinding；无 JS eval / 文件上传 / 下载。
- 支持：`wait`、`scroll`、`click`（CSS/文本/ARIA role）、`press`、`screenshot`（JPEG 默认，最多 3 张/次）；默认动作是一张 viewport 截图；上限 10 actions、timeout 5–60s。
- 生命周期：Chrome 侧车支持 `IDLE_SHUTDOWN_SECONDS`（默认 300，空闲关闭浏览器进程，侧车保持健康）、`MAX_REQUESTS_PER_LAUNCH`（150）、`MAX_BROWSER_AGE_SECONDS`（3600）、`BROWSER_MAX_RSS_MB`（1400，cgroup anon RSS 触发回收）；recycle 前会 drain 活跃请求，回收后下次请求懒启动。
- 文本回退：`firecrawl_browser` 支持 `text_mode: "excerpt" | "full"`（full 默认上限 `MAX_TEXT_FULL_BYTES=24576`）和 `actions: []`（不截图、只取文本），用于 `firecrawl_scrape` 失败后的显式文本恢复；响应带 `engine_used`。MCP instructions 引导 agent 在 403/anti-bot/JS-empty 时升级到 browser，但不自动路由。
- 限制：仅主 frame；无任意 JavaScript eval；无文件上传/下载；无跨请求 session；不做 iframe piercing。
- 部署前确认：`${FIRECRAWL_DOMAIN}` 的 `/mcp` 当前无鉴权，暴露交互式浏览器工具前应确认是否有上游网络鉴权/限流，否则建议先加 Traefik auth 或 IP 限制。
- 细节见 `browser-sidecar/README.md`

### pdf-ocr 速览

- **上游 `#5300` 已删除内置 RunPod OCR 引擎（`runpodMU.js`）**；旧版“api 启动 sed 改 `runpodMU.js`”已废弃。
- 现由预加载兼容模块 [`scripts/api-compat-preload.js`](scripts/api-compat-preload.js) 在 `process.start` 角色门控（`api` / `queue-worker` / `nuq-worker` / `nuq-fdb-worker`）下包装 `dist/src/scraper/scrapeURL/engines/pdf/pdfParse.js` 的 `scrapePDFWithParsePDF`，调用 `POST ${PDF_OCR_URL}/${RUNPOD_MU_POD_ID}/runsync`（compose 默认 `PDF_OCR_URL=http://pdf-ocr:3200/runpod/v2`），由本服务适配到 MinerU 4.x `/v1/tasks`（404 时回退 `/file_parse`）。
- **行为边界（PDF wrapper）**：文本型 PDF 走原生 Rust 提取，不触发 OCR；`fast` 模式跳过 OCR 并交回原 `pdfParse`（仍抛 `PDFOCRRequiredError`）；仅处理 `0 < size <= PDF_OCR_MAX_BYTES`（默认 50 MiB，等于上游 PDF 下载/parse-upload 上限）的文件；HTTP 错误、超时（`PDF_OCR_TIMEOUT_MS`，默认 240s，且受 `scrapeTimeout` 收紧）、非 `COMPLETED` 或空 markdown 一律回退 `pdf-parse`（但 `meta.abort` 外部取消直接抛错不回退）；API 兼容层不做图片 OCR、无旧 GCS 缓存；临时文件由外层清理，wrapper 不删除。
- **图片 OCR（`POST /v1/ocr`）**：接收原始 PNG/JPEG/WebP/GIF 字节（上限 `IMAGE_OCR_MAX_BYTES`，默认 `10485760` 即 10 MiB，与 MCP 对齐；可选 `?timeout_ms=`），按魔数识别格式后转发 MinerU，返回 `{markdown, empty, mime_type, api}`（失败返回 4xx/502 `{error}`）。供 `firecrawl-mcp` 的 `firecrawl_read_image`（`mode: "ocr"`）通过内网 `backend` 调用，无 API 兼容层改动。
- 细节见 `pdf-ocr/README.md`

## 环境变量：超越上游文档的实战理解

上游 `.env.example` 只说了"是什么"，以下是本栈实测出来的"到底怎么配"：

| 变量 | 实战理解 |
|---|---|
| `PARSE_UPLOAD_REF_SECRET` | 两阶段 parse 上传（`/v2/parse/upload-url` → PUT → `/v2/parse?uploadRef=`）的 HMAC 签名密钥。**不配则 upload-url 报错，但 multipart 直传 `/v2/parse` 不需要它**。本栈 api 容器 `ENV=local`（上游 compose 默认值），解锁了内存 storage driver，无需 GCS；签名 ref 结构为 `base64(json).hmac`，含 50MB 上限与过期时间。已实测全流程可用 |
| `PDF_RUST_EXTRACT_ENABLE` | 上游默认**不开**（stringbool）。本栈默认 `true`：用镜像内的 firecrawl-rs 原生 Rust 提取文本型 PDF，质量优于 pdf-parse 兜底 |
| `PDF_OCR_URL` | **由兼容预加载层读取**（上游 `#5300` 已删内置 RunPod OCR）。compose 默认 `http://pdf-ocr:3200/runpod/v2`；若置空/不设则跳过 OCR 直走 `pdf-parse` |
| `PDF_OCR_MAX_BYTES` | 可选（兼容预加载层读取；compose 默认 `52428800` 即 50 MiB，等于上游 PDF 上限）。超过该大小或为空文件时跳过 OCR 回退 `pdf-parse`；更小可降低 Node/OCR 内存峰值 |
| `PDF_OCR_TIMEOUT_MS` | 可选（兼容预加载层读取；compose 默认 `240000` 即 240s）。实际超时取 `min(PDF_OCR_TIMEOUT_MS, meta.abort.scrapeTimeout())`；`/v2/parse` 默认 60s，会被 scrapeTimeout 收紧 |
| `RUNPOD_MU_API_KEY` / `RUNPOD_MU_POD_ID` | **由兼容预加载层读取**（不再有启动 sed）。`RUNPOD_MU_POD_ID` 默认 `local`，拼入 `${PDF_OCR_URL}/${podId}/runsync` 路径；`RUNPOD_MU_API_KEY` 若非空则发 `Bearer` 头（pdf-ocr 适配器忽略） |
| `MINERU_BASE_URL` / `MINERU_BACKEND` | pdf-ocr 的上游：自托管 MinerU 地址与 backend（默认 `pipeline`）。`MINERU_BASE_URL` **无默认（必填）**——真实主机名不入库，由项目 env 注入；为空则 OCR 全 502 降级 pdf-parse，pdf-ocr 启动日志有 warning |
| `MINERU_API_KEY` | pdf-ocr 调 MinerU V1 API 的 Bearer 密钥；MinerU 开启鉴权时必填（与本栈 gpu 环境 `mineru` 项目的同名变量同值）；缺失时 MinerU `/v1/tasks`（或回退的 `/file_parse`）返回 401，OCR 降级 pdf-parse |
| `MINERU_TIER` | 可选 MinerU 4.x PDF/image 档位（`flash` / `basic` / `standard` / `advanced`）；留空由 MinerU 服务端按可用档位选默认 |
| `PDF_MU_V2_*` | **别配**。旧版上游 v2 影子实验变量，已无作用 |
| `CLOUD_SERVICE` | **千万别在 MCP 上设 `true`**：虽能把 parse 工具切成 hosted 两阶段上传，但会连带开启 OAuth + SAFE_MODE，无凭据时 getClient 直接 Unauthorized，全部免 key 用法报废 |
| `RESEARCH_PROXY_URL` | **上游 `#6058` 已不再识别该变量**；现由 API 兼容预加载扩展（`fc-compat`）读取它（compose 配为 `http://research-proxy:3100`），挂回 `/v2/search/research/*`、`/v2/research/*`（legacy）、`/v2/search/developer`、`/v2/developer*` 以及 `/v2/search` 的 `developer` category。不设则兼容路由返回 404，`developer` category 返回空结果 |
| `FIRECRAWL_MCP_LIBRARY_SKILLS` | 可选（MCP 3.47+ 开关）；本栈 compose 默认设为 `"false"`，关闭 `firecrawl_save_skill` 与 library skills 指引 |
| `FIRECRAWL_READ_IMAGE_MAX_BYTES` | `firecrawl_read_image` 读取图片的字节上限（compose 默认 `10485760` 即 10 MiB，同时适用于 `mode: "image"` 和 `mode: "ocr"`）；超过会报错并建议换小图或调高 |
| `FIRECRAWL_IMAGE_OCR_URL` | `firecrawl_read_image` 在 `mode: "ocr"` 下调用的图片 OCR 后端端点（compose 默认 `http://pdf-ocr:3200/v1/ocr`，同在 `backend` 网络；MCP 无需 MinerU 凭据）。置空或缺失时 `mode: "ocr"` 报错 |
| `FIRECRAWL_IMAGE_OCR_TIMEOUT_MS` | `firecrawl_read_image` 在 `mode: "ocr"` 下请求 `pdf-ocr` `/v1/ocr` 的超时上限毫秒数（compose 默认 `120000`，同时作为 `?timeout_ms=` 传入） |
| `FIRECRAWL_BROWSER_URL` | `firecrawl_browser` 调用的浏览器 sidecar 端点（compose 默认 `http://browser-sidecar:3200/v1/browse`，仅 `backend` 网络）；置空则该工具报未配置 |
| `FIRECRAWL_BROWSER_TIMEOUT_MS` | MCP 侧调用 `firecrawl_browser` 的 HTTP 超时上限毫秒数（compose 默认 `90000`，实际取 `max(配置, timeout_ms+5000)` 并封顶 90s） |
| `FIRECRAWL_BROWSER_CAMOUCAT_URL` | 可选 Camoucat 强反爬 sidecar 端点（compose 默认 `http://browser-camoucat:3200/v1/browse`）。置空则 MCP 不暴露 `engine` 参数、不路由 Camoucat；不自动回退 |
| `BROWSER_MAX_CONCURRENT_BROWSES` / `BROWSER_MAX_QUEUE_DEPTH` | sidecar 并发浏览器与等待队列上限（compose 默认 `2` / `4`）；满队列返回 503 |
| `BROWSER_ALLOWED_PORTS` | sidecar+SSRF 代理允许的目标端口（compose 默认 `80,443`）；调大前先评估内网暴露面 |
| `IMAGE_OCR_MAX_BYTES` | `pdf-ocr` 服务 `POST /v1/ocr` 接受的原始图片字节上限（compose 默认 `10485760` 即 10 MiB，与 `FIRECRAWL_READ_IMAGE_MAX_BYTES` 对齐）；超限返回 413 |
| `USE_GO_MARKDOWN_PARSER` | 上游默认**关闭**、SELF_HOST 文档完全没提。本栈默认 `true`：HTML→Markdown 走镜像内的 Go 解析器（koffi `.async` → libuv 线程池），**不占 Node 主事件循环**。不设则回落纯 JS Turndown，在 api 进程内同步跑，3 MB 级大表页实测 100% CPU 卡死数分钟，把整个 `:3002`（含 `/v2/search`）带死 |
| `FIRECRAWL_MCP_ALLOWED_HOSTS` | mcp 服务的 FastMCP Host 白名单（DNS-rebinding 防护）。默认只放行 `localhost`/`127.0.0.1`/`[::1]`，`HOST=0.0.0.0` 属通配会被跳过。**必须填对外域名**（本栈用 `${FIRECRAWL_DOMAIN}`），否则经 traefik 的所有 MCP 调用 403 `Forbidden: Host ... is not allowed`。别图省事写 `*` |

其他容易误判的事实：

- **categories 路由行为（2026-12-28 兼容层现状）**：`/v2/search` 的 `research` 走上游原生 14 个学术站点过滤，`pdf` 走 `filetype:pdf`；`developer` 由 `fc-compat` 的 `search.plan` hook 调 `research-proxy` `/v2/code/search` 映射结果（上游失败或未设时安全回空）；`gov` 在 `/v2/search` 里由兼容层返回空集（独立 `firecrawl_gov_search` 工具走云端/rotator）；`github` 会被 schema 拒绝并提示已移除
- **MCP 法律检索引导**：MCP 3.47 启动 patch 已把 `firecrawl_search` 的 `categories` 收窄为 `research`/`pdf`/`developer`（schema enum 不再含 `gov`），法律/法规问题只引导 `firecrawl_gov_search`；直接调 API 传 `categories:["gov"]` 仍返回空集
- **MCP 图片读取与 OCR 引导**：`firecrawl_scrape` 明确声明只返回文本/图片 URL，不返回图片像素、不做 OCR；需要看图片或识别图片文字时先取图片 URL，再调用 `firecrawl_read_image`（支持 PNG/JPEG/WebP/GIF，默认上限 `FIRECRAWL_READ_IMAGE_MAX_BYTES=10485760`）。`mode` 可选：默认 `"image"` 返回标准 MCP image content block；`"ocr"` 将原始图片字节 POST 至 `pdf-ocr` 的 `POST /v1/ocr`（`FIRECRAWL_IMAGE_OCR_URL`），仅返回提取的 Markdown 文本 block（不返回图片 block）。无 API 兼容层改动；`firecrawl_browser` 为独立工具，工具总数为 15。
- **PDF 管线顺序**：firecrawl-rs（Rust，文本型 PDF 零配置）→ OCR wrapper（`fc-compat` 包装 `scrapePDFWithParsePDF`，调用 `pdf-ocr`→MinerU；仅 `mode !== "fast"` 且 `≤50MiB`，由 `PDF_OCR_MAX_BYTES` 配置）→ pdf-parse（纯 JS 兜底，总在）。任一级失败自动降级下一级（`meta.abort` 除外）
- **MCP 的 parse 工具**：local 模式下 `filePath` 在 **MCP 容器**文件系统上解析，客户端本地路径必 ENOENT。
  工具描述已注入 REMOTE PARSE NOTE 引导 agent 改用 HTTP multipart `POST /v2/parse`；
  NOTE 里的端点域名由容器 env `${FIRECRAWL_DOMAIN}` 生成（2026-10 起不再硬编码）

## 假死与自愈（2026-11-07 事故）

**现象**：容器一直 `Up`、`nuq-reconciler` 等子进程照常打日志，但 `:3002` 从 TCP 握手到首字节
永久无响应；内置 `web_search` / `web_fetch` 与 MCP 的 `firecrawl_search` / `firecrawl_scrape`
全挂，只有人工重启能恢复（本次持续约 1.5 小时）。

**根因**：`/v2/scrape` 走 `skipNuq: true`，整套抓取管线**在 api 进程内**同步执行。抓到大表页
（上游阈值 `MAX_HTML_SIZE_FOR_MARKDOWN_CHECK = 300 KB` 只跳过"质量检查"那次转换，**不跳过
输出 markdown 的转换**）时，纯 JS Turndown 在主线程上把事件循环锁死 → 进程不退出 →
`harness.js` 的 exit 监听与 `restart: unless-stopped` 都不触发。上游 [PR #4433] 描述同一模式。

**现在有两道防线（都落在本分支的 `docker-compose.portainer.yaml`）**：

1. `USE_GO_MARKDOWN_PARSER=true` —— 治本。同一段 3 MB HTML 实测：Go 解析器 1.9 s 且事件循环
   全程可调度（tick 182≈194）；Turndown >4 min 仍卡 R 状态。缺 `.so` 时自动回落，不会更糟。
   **⚠ 升级后回归点**：若上游把该调用改回同步 koffi，这个开关就不再保护主线程，需重新做阻塞测试。
2. `api` 的 `healthcheck` 自愈 —— 兜底。探 `/health/readiness`（纯 liveness，不查依赖；2026-12-28 随新版上游由 `/v0/health/readiness` 更新为 `/health/readiness`），**连续 4 次失败且本容器此前健康过** → `SIGTERM` harness（`^node (/app/)?dist/src/harness\.js`）→ 2s → `pkill -KILL -f '^node (/app/)?dist/src/'` 杀掉整棵 node 树 → 容器退出 → `restart` 策略拉起全套。marker 文件在 `command` 开头清除，冷启动阶段（从未 healthy）绝不误杀。
   （历史：2026-11-07 事故后初版为 `/v0/health/readiness` + `^node dist/src/`，实测注入 `kill -STOP` t=90s 触发、t=105s 自动重启，约 2 分钟自愈。）

**注意**：不要把 `healthcheck` 改成只"标 unhealthy"就完事——Docker 原生**不会**重启 unhealthy
容器，必须由检查自身杀掉进程才能触发 `restart` 策略。

### traefik 会把「非 healthy」的容器直接摘流（含 `starting`）

这条是 2026-11-08 实测确认的，直接决定了自愈的时间预算：造一个 healthcheck 恒失败的容器，
traefik 日志里立刻出现

```
Filtering unhealthy or starting container container=hcprobe-...
```

也就是说 `starting` 与 `unhealthy` 一视同仁，单副本下路由器连 Service 一起被摘，外部拿到的是
**404**。而 Docker 在没配 `start_interval` 时，容器重启后要**等满一个 `interval`** 才跑第一次探针——
换句话说，一次自愈重启会换来 ~30s 的硬断流。

对策：三个服务都配 `start_interval`（api 5s / mcp 2s / playwright 5s），重启后几秒就能判回
`healthy`。实测重启后的 `starting` 窗口从 ≥30s 压到 ≤15s（轮询粒度 15s，实际更短）。

### 三个探针的最终形态

| 服务 | 探什么 | 何时动手 | 副作用/注意事项 |
|---|---|---|---|
| `api` | `GET /health/readiness`（8s）+ 扫 worker 端口 `NUQ_WORKER_START_PORT` 起的 `NUQ_WORKER_COUNT` 个端口（默认 3006–3010，上限 15 个；每个 2s，**只要有一个应答就算过**） | 连续 **4** 次失败且曾健康过 | `SIGTERM` harness（`^node (/app/)?dist/src/harness\.js`）→ 2s → `pkill -KILL -f '^node (/app/)?dist/src/'` 杀**整棵树**（新版 harness 子进程形如 `node '/app/dist/src/main.js' <role>`） |
| `firecrawl-mcp` | `GET /health`（busybox wget，外层 `timeout 5`） | 连续 **3** 次失败且曾健康过 | `pkill -KILL -f '^node /tmp/app-root/dist/index\.js$'`；PID 1 是 tini（`init: true`） |
| `playwright-service` | `GET /health`（node fetch，8s 超时） | 连续 **3** 个周期失败（503 **或** 超时）且曾健康过；或 `activePages` 连续 6 个周期顶满 | 状态文件 `/tmp/pw-hc.json`，用 `/proc/1/stat` 启动戳失效 |

**为什么 api 要扫 worker 端口、而且只要求"有一个活着"**：`/health/readiness`（原 `/v0/health/readiness`）是空壳
（纯 liveness），worker 卡死时它照样 200。2026-11-08 实测：冻住 1 个 nuq-worker 后
`:3006/health` 8 秒无响应，而 api 探针依旧 200、容器依旧 `healthy`——这种"一个 worker 卡死"
本来是看不见的。但 5 个 nuq worker 是分摊干活的，冻 1 个还有 4 个在跑、队列 reconciler 还会
把卡住的活重新派发，**为这个重启整个容器不划算**（会砍掉所有在途任务）。所以规则定为
"**全都没应答才重启**"：扫到的 worker 端口里只要有一个回 200 就判健康。
实测：冻 1 个 → 仍 exit 0 不重启；全部不通 → 第 4 次计数触发自愈。

三条共同的坑（都踩过）：

1. **只杀 `index.js` 不够**（api）：上游 harness 在生产模式（`IS_DEV=false`）的 `terminateProcess`
   只发 SIGTERM、**没有 SIGKILL 兜底**，任一 worker 不响应，容器就永远退不出——自愈反而制造
   了"既不响应也不重启"的死锁。且新版 harness 子进程带绝对路径（`node '/app/dist/src/main.js' <role>`），
   所以正则必须是 `^node (/app/)?dist/src/` 杀全树。
2. **不能用空文件驱动计数**：`n=$(( $(cat 空文件 || echo 0) + 1 ))` 在 dash 下得到 1 而不是报错，
   计数永远卡住（实测 `dash 空文件 -> n=1`）。满盘（ENOSPC）正好是这个形态，自愈会静默失效。
   改成两步 `${n:-0}`，并 `|| n=<阈值>`：写不进就直接放行杀。
3. **自愈原因必须落进 `docker logs`**：`.State.Health.Log` 是只留 **5 条**的环形缓冲
   （三容器实测 `entries=5`），自杀重启 2.5 分钟后死因就被覆盖。三个探针都改成追加写
   `/proc/1/fd/2`，实测能在 `docker logs` 里看到带时间戳的 `[SELF-HEAL] ...` 行。

### mcp 的自愈，以及「PID 1 免疫 SIGKILL」这个坑

`firecrawl-mcp` 也挂了同款自愈：探 FastMCP 自带的 `GET /health`（实测 200，且**豁免**
`allowedHosts` 校验），连续 3 次失败且此前健康过 → `pkill` 掉 node → 容器重启。

**关键陷阱**：该服务命令末尾是 `exec node /tmp/app-root/dist/index.js`，所以不加干预时
**node 就是 PID 1**。而 Linux 内核对 PID namespace 的 init 会**丢弃同一 namespace 内发来的
SIGKILL/SIGSTOP**——`kill -KILL 1` 返回 0 但什么也不会发生。实测：

```
docker exec <c> kill -KILL 1   →  rc=0，容器仍然 running
```

所以必须在服务上加 **`init: true`**（tini 当 PID 1，node 退居子进程，实测变成 PID 7）。
**改这两个服务中任何一个的启动命令时，都要先确认自愈脚本杀的是不是 PID 1。**

另外两个刻意的选择（都不显眼但有用）：

- **`retries` > 自杀阈值**（mcp 4>3，api 5>4）：让进程先被杀掉走重启，而不是先被 Docker 标成
  `unhealthy`。虽然 traefik 对 `starting` 同样摘流（见上），但少一次 `unhealthy` 事件能避免
  Arcane 的部署巡检误判断言失败。
- **探 `GET /health` 而不是 `POST /mcp`**：两者共用同一个 `http.Server` 与事件循环，对"事件
  循环锁死"的检出率相同；但 `/health` 不耦合 MCP 协议头与鉴权，改协议不会把自愈变成自杀循环。

实测注入 `kill -STOP`（等价假死）：t≈62 s 第 3 次失败触发 kill，t=75 s 容器已自动重启并
`healthy`，全程无人工；期间 Docker 状态一直是 `healthy`→`starting`，没经过 `unhealthy`。

[PR #4433]: https://github.com/firecrawl/firecrawl/pull/4433

## 平台项目 env 凭据表

**必填 3 个**（缺一部署即降级/失败）：

| 变量 | 说明 | 形态示例 |
|---|---|---|
| `FIRECRAWL_DOMAIN` 🆕 | 对外 FQDN。api 与 firecrawl-mcp 两组 traefik 路由的 Host、MCP 启动 patch 写入 dist 的 parse 端点全部由它派生 | `firecrawl.example.com` |
| `JCR_REGISTRY` 🆕 | 私服镜像 mirror 主机名。**只写主机名**（不带协议不带路径）。**可不设**：不设/空串时镜像回落 ghcr.io / docker.io 官方源 | `registry.company.example` |
| `MINERU_BASE_URL` 🆕 | pdf-ocr 转发的自托管 MinerU 完整 URL（带端口）。无默认——不配则扫描件 OCR 静默降级 pdf-parse | `http://mineru.internal.example:8800` |

**既有密钥/开关保持不变**：`PARSE_UPLOAD_REF_SECRET`、research-proxy 的 `GITHUB_TOKENS` /
`SEMANTIC_SCHOLAR_API_KEY`、papers-service 的六个可选学术 API key、`UNPAYWALL_EMAIL`
等——均照上节表格及旧项目 env 原样填入。

为什么是预合并单文件：预合并后任何平台只需要一个 compose 文件即可部署，不依赖各平台对
多文件合并 / additional paths 的支持差异（Arcane、手动 `docker compose` 都一样）。

## 部署配置（Arcane）

compose 用本分支的 `docker-compose.yaml`（预合并单文件）；变量配在项目 env（.env）里，不进 git。

2026-10 安全清洗后首备/换机部署：项目 env 除旧变量原样照填外，**新增上表 3 个必填变量**
（`FIRECRAWL_DOMAIN` / `JCR_REGISTRY` / `MINERU_BASE_URL`），否则镜像拉不下来、路由对不上。

从旧仓库（xyonium/firecrawl 的 portainer-stack 分支）切换过来的历史步骤（已完成的迁移参考）：

- 先把旧部署的 env 变量复制出来
- 在 Arcane 新建项目，compose 内容取本分支的 `docker-compose.yaml`，env 原样填入
- compose 里 `name: firecrawl` 已固定项目名，数据卷（firecrawl_redis 等）会自动挂回，**数据不丢**

切换完成后记得启用同步（见下节）；机器人推送更新后按惯例同步到 Arcane 并重建。

## 同步机制

同步工作流在 compose 仓库 `main` 分支的 `.github/workflows/sync-firecrawl.yml`
（GitHub 定时任务只跑默认分支，所以工作流放 main，操作后推回本分支）。
**⚠️ 定时调度当前刻意注释未启用**——等项目切换到本仓库后，到 main 分支把该文件里
`schedule:` 两行的注释去掉即开启（每月 5 日 03:42 UTC / 北京 11:42）；`workflow_dispatch`
手动同步随时可用，在 Actions 页面选 **Sync firecrawl compose** → Run workflow。
旧 fork（xyonium/firecrawl）main 上的 `portainer-stack-sync.yml` 与本仓库无关，fork 删除后自然失效，无需处理。

同步逻辑：

1. 拉取上游最新 compose → `docker-compose.upstream.yaml`
2. 与本分支的 override 合并（`docker compose config --no-interpolate`，保留 `${VAR}` 模板；2026-12-28 本次升级使用 compose v5.8.1 重新生成并钉到最新 4 个上游 digest）
3. **镜像 digest 钉版**：4 个 firecrawl 系上游镜像（`firecrawl` / `playwright-service` /
   `nuq-postgres` / `firecrawl-mcp-server`）按 ghcr 原名解析 digest，纯字面替换写回
   `${JCR_REGISTRY:-…}${JCR_REGISTRY:+…}/...` 模板行（`...@sha256:...`）。`workflow_dispatch` 的 `pin_mode`
   输入：`latest`（默认，解析上游最新——即升级通道）/ `keep`（保留旧产物里的 digest，
   用于不升级只验证合并的受控运行）。5 个自研镜像不在此处钉——由本分支各自的
   build workflow 钉版。
   钉 digest 后镜像更新变成 compose 文件的 diff：新 digest → 文件变化 → 平台重建拉新镜像，
   digest 历史留在 git 里可回滚。
   redis / rabbitmq / foundationdb 是稳定第三方镜像，刻意保持浮动 tag 不钉。
4. 校验合并结果：反向断言（不得出现 certresolver/真实域名）+ 关键配置哨兵 +
   python 结构 smoke（YAML 解析 + 9 个钉版镜像 + env 模板保留），
   再加仓库级 leakage gate（真实域名/标识串残留即失败），通过且有变化才提交推送

上游若做了与 override 不兼容的改动（比如删除/重命名某个 service），Action 会**失败并通知**，
线上保持旧版本不受影响——不会半夜悄悄挂掉。修好后在 Actions 页面手动 Re-run 即可。

回滚：分支上 revert 对应的 sync commit，平台侧重新部署即可（digest 历史都在 git 里）。

注意：若仓库长期无活动，GitHub 可能自动暂停定时任务（会提前发邮件提醒），重新 enable 即可。
