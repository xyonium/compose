# AGENTS.md

本文件写给在 **firecrawl 部署分支**（orphan，与 main 独立）上改研究栈的 agent。
只记「改之前必须知道的事实」：哪些实现只有一份、哪些字段后端看不到、哪些"没结果"
是预期。部署背景见 `README.md`，服务细节见 `papers-service/README.md`。

## 硬约束

1. **检索适配器只有一份**：`papers-service` 不复制、不改写任何检索适配器。唯一实现是
   `xyonium/paper-search` 的 `tool.py`，镜像构建时由 `papers-service/Dockerfile` 用
   `ADD https://raw.githubusercontent.com/xyonium/paper-search/${PAPER_SEARCH_REF}/tool.py`
   打进 `/srv/vendor/tool.py`。`PAPER_SEARCH_REF` **必须是 commit sha**（ADD 远程文件
   按 URL 字符串缓存，传分支名不会刷新）；由 `.github/workflows/papers-service-image.yml`
   解析 paper-search main 后传入。

2. **后端只消费每源适配器**：`papers-service/app/toolwrap.py` 的 `SEARCH_DISPATCH`
   直接调 `tool.py` 的 `t._arxiv_search(...)` 等，不经过 `search_papers` 编排层。
   因此编排层字段（`ignored_sources` / `admin_alert` / DOI 去重 / `duplicates_removed`）
   在后端不可见，**属预期**，不要"修"。

3. **key-gated 源未配 key 返回 `[]` 而非报错**（ieee / zhihuiya / firecrawl / tavily /
   google_scholar 三级链）。"未配置"不是故障；research-proxy 当空结果正常合并。

4. **镜像一律 digest 钉版 + 改 portainer 必同步 merged**：`docker-compose.portainer.yaml` 是唯一手改入口；`docker-compose.yaml` 是生成物，不要手改。每次修改 `docker-compose.portainer.yaml`（含预加载 base64、env、MCP patch、探针）后，必须重新同步生成 `docker-compose.yaml`（例如 `sync-firecrawl` `pin_mode=keep` 或本地 `docker compose config --no-interpolate` 合并并保持既有 digest）。2026-12-28 已钉版 4 个最新上游 digest：`firecrawl`（`v2.11.989`、`@sha256:053461b2...`）、`firecrawl-mcp-server`（`3.47+`、`@sha256:72c69efa...`）、`nuq-postgres`（`@sha256:c2e33ff3...`）、`playwright-service`（`@sha256:937fd57c...`）。`papers-service-image.yml` 的 `paths` 只含 `papers-service/**`（+ 自身），`tool.py` 更新不会触发，靠 `repository_dispatch` 或手动 `workflow_dispatch`。

5. **mcp 版本**：papers-service 固定 `mcp==1.27.2`（升级必须跑
   `papers-service/tests/test_contract.py` + 真实 `/papers/search_papers` 冒烟）；
   OWUI 容器现为 `mcp 2.3.0`；`tool.py` ≥2.9.10 已同时兼容 mcp 1.x/2.x，
   `requirements.txt` 里旧的"与 OWUI 容器内版本一致"约束已过期。

6. **OWUI 部署不归 compose**：`paper-search` 仓库的
   `scripts/deploy_owui_tool.py --check` 比对 OWUI 工具表版本，漂移退出码 1；
   OWUI 侧用该脚本同步，不要在本仓库复制第二份工具实现。

7. **szlib 是登录型显式源**：`papers-service` 的 `SEARCH_DISPATCH` 里有 `szlib`，
   但**不得**进 `search_papers` 的 `sources=all`，也不得进 research-proxy 的
   `PAPER_SOURCES` 默认扇出（首次调用返回 `login_required`，需浏览器登录；
   带 `szlib_login_token` 的服务端请求会阻塞到 300s）。research-proxy 只把它放进
   `PAPER_OPTIONAL_SOURCES` 能力清单；`szlib-mcp` 必须与 papers-service 同 Docker 网络。

## tool.py 自动更新链路

```
paper-search main  push tool.py
  └─ paper-search .github/workflows/notify-compose.yml
       │  repository_dispatch: paper-search-updated
       ▼
     compose main .github/workflows/relay-paper-search-updated.yml
       │  workflow_dispatch(ref: firecrawl)   ← repository_dispatch 只在默认分支匹配
       ▼
     compose firecrawl .github/workflows/papers-service-image.yml
       ├─ PAPER_SEARCH_REF = paper-search main 的 sha
       ├─ 构建并 push ghcr.io/xyonium/firecrawl-papers-service
       ├─ 冒烟：docker run 后 GET /healthz，toolVersion 必须等于该 sha 的 tool.py version
       └─ 把新 digest 钉回 docker-compose.portainer.yaml（+ docker-compose.yaml 若命中）
```

- 前置：`paper-search` 仓库 secret `COMPOSE_DISPATCH_TOKEN`（fine-grained PAT，仅
  `xyonium/compose` 的 `contents: write`）。未配置时 notify 工作流只告警、不失败。
- `repository_dispatch` 只匹配默认分支上的工作流，而构建工作流住在 firecrawl 分支，
  所以 main 上有一跳中继（`relay-paper-search-updated.yml`，用 GITHUB_TOKEN 触发
  firecrawl 的 workflow_dispatch）。**删掉中继会让 dispatch 静默无 run**（204 但
  total_count=0，2026-11-19 实测）。
- 无 PAT / 手动升级：Actions → **Build papers-service image** → Run workflow（ref: firecrawl）。
- 旁路漂移检测（不需要 PAT）：镜像带 `org.xyonium.paper-search-ref` 标签，宿主机 cron 跑
  `scripts/check-paper-search-drift.sh`（0=一致，1=落后，2=无法判定），cron 行见脚本头部。

## API 兼容预加载层（`fc-compat`）

- 背景：2026-12-28 升级到上游 `firecrawl` v2.11.989 后，上游 `#5300` 删除了 RunPod OCR 引擎、`#6058` 删除了内置 `research-proxy` 路由与 `RESEARCH_PROXY_URL` 识别。本栈改由扩展兼容层恢复这两组能力，**不是上游官方开关**。
- **唯一源码**：[`scripts/api-compat-preload.js`](scripts/api-compat-preload.js)（源码内严禁出现真实域名/内网主机名/泄露字符串）。
- **确定性嵌入**：`docker-compose.portainer.yaml` 中 `api.command` 的 `# BEGIN FC-COMPAT-PRELOAD` ... `# END FC-COMPAT-PRELOAD` 块由 `python3 scripts/sync-api-compat.py --write` 生成（gzip `mtime=0` + base64 写至 `/tmp/fc-compat.js`）；CI/验收前 `python3 scripts/sync-api-compat.py --check` 必须退出码 0。改动预加载源码后，必须先跑 `--write`，再重生成 merged `docker-compose.yaml`。
- **注入范围**：`NODE_OPTIONS` 仅通过 `exec env NODE_OPTIONS="${NODE_OPTIONS:+...}--require /tmp/fc-compat.js" node dist/src/harness.js --start-docker` 传给目标 node 进程；模块开头检查 `worker_threads.isMainThread`，非主线程立即返回。
- **路由与 schema 扩展**：在 `service.createService` 注入 `fc-compat` 扩展：
  - `routes` 挂在 `routers.v2`：`/v2/search/research/*`、`/v2/research/*`（legacy，2xx JSON 追加 `snake_case` 别名）、`/v2/search/developer`、`/v2/developer/search`、`/v2/developer`（GET/POST → `/v2/code/search`）；`/similar` 必须注册在 `/:id` 之前。**注意**：extension routes 注册在 core auth 之前，当前 `ENV=local`/openAuth 可接受，未来启用鉴权时需评估。
  - `request.search.categories`：接受 `pdf` / `research`（原生 14 站过滤）/ `developer` / `gov`；拒绝 `github`（提示 `CATEGORY_REMOVED`）及 `developer`/`gov` 与其他 category 混用。
  - `hooks["search.plan"]`：`developer` 调 `${RESEARCH_PROXY_URL}/v2/code/search` 映射为 `routedResults`（失败/未设安全回空）；`gov` 清空为 `sources: []`、`routedResults: []`；`research`/`pdf` 原样放行。
  - 旧版客户端兼容：在扩展路由上对 `POST /v2/scrape` 剥离已不被新自托管 API 接受的 `maxAge`（官方 MCP 3.47 也在 400 后做同样回退），否则旧版 web-fetch 客户端会整体 400。
  - `hooks["process.start"]` 角色门控：仅 `api`、`queue-worker`、`nuq-worker`、`nuq-fdb-worker` 安装 OCR wrapper。
- **OCR wrapper 行为与边界**：包装 `dist/src/scraper/scrapeURL/engines/pdf/pdfParse.js` 的 `scrapePDFWithParsePDF`（通过 `pdf/index.js` 重导出可见且幂等）：
  - `pdf-ocr` 转发 MinerU 时优先走 MinerU 4.x `/v1/tasks`（创建任务 → 上传 → 轮询 → 结果 zip 的 `markdown.md`），404 才回退旧版 `/file_parse`；若 MinerU V1 API 开启鉴权，需要项目 env 的 `MINERU_API_KEY`（compose 透传到 pdf-ocr；缺失会 401 → 降级 `pdf-parse`）；可选 `MINERU_TIER`。
  - 文本 PDF 走 Rust 不触发 OCR；`PDF_OCR_URL` 未设或 `mode === "fast"` 时直调原 `pdfParse`（`fast` 仍抛 `PDFOCRRequiredError`）。
  - 仅处理 `0 < size <= PDF_OCR_MAX_BYTES`（默认 50 MiB，等于上游 PDF 上限）；超时取 `min(PDF_OCR_TIMEOUT_MS, meta.abort.scrapeTimeout())`（默认 240s）。
  - `POST ${PDF_OCR_URL}/${RUNPOD_MU_POD_ID}/runsync`（非空 `RUNPOD_MU_API_KEY` 带 `Bearer`）；HTTP 错误、超时、非 `COMPLETED`、空 markdown 一律回退原 `pdfParse`；`meta.abort` 外部取消直接抛错不回退；不做图片 OCR、无旧 GCS 缓存；temp 文件由外层清理。
- **测试入口**：`scripts/tests/test_api_compat.js`（单测支持无 runtime 直接跑；设 `FC_COMPAT_APP_ROOT=<extracted-app-root>` 跑完整集成测试；直接 import 源码时设 `FC_COMPAT_NO_AUTO_INSTALL=1`）。

## 健康检查与自愈探针

- `api` 探针已从 `/v0/health/readiness` 更新为 **`/health/readiness`**，并扫描 `NUQ_WORKER_START_PORT` 起的 `NUQ_WORKER_COUNT` 个 worker 端口（只要一个 200 即健康）。
- 新版 harness 子进程带绝对路径（形如 `node '/app/dist/src/main.js' <role>`），自愈 `pkill` 正则必须是：
  - `SIGTERM`: `^node (/app/)?dist/src/harness\.js`
  - `SIGKILL`: `^node (/app/)?dist/src/`
- `firecrawl-mcp` 保持 `init: true`（防 PID 1 免疫 `SIGKILL`），自愈 `pkill -KILL -f '^node /tmp/app-root/dist/index\.js$'`。

## firecrawl-mcp 启动 patch（最易漂移）

- 位置：`docker-compose.portainer.yaml` 的 `firecrawl-mcp.command`；启动时把 `/app` 拷到
  `/tmp/app-root`，对 `dist` 做替换后再 `exec`。改补丁只改 portainer，
  `docker-compose.yaml` 是 sync 生成物。
- **2026-12-28 适配 3.47+（现状）**：
  - `gov_search`：新锚点 `const search = (qs) => client.http.get(...)` 改为纯 `fetch`（仍保留 3.37 括号平衡扫描 fallback），`r.ok` 失败时构造 `err.response` 继续走 400→UserError。
  - **禁用 cloud-only 工具策略**（并配合 env `FIRECRAWL_MCP_LIBRARY_SKILLS: "false"` 关闭 `save_skill` / library skills）：
    - `findToolsTool`（含 `unlistEarlierAlexandria` 三元变体）与 `if (dedicatedAlexandria)`
    - `registerJobRunTools`（3.47+ 两处调用）及 `const jobToolsAvailable = false && Boolean(...)`
    - cloud-only suite：`if (!isLocalKeylessStartup()) { registerEnrichTools(...)` → `if (false ...)`（覆盖 `enrich` / `jobs` / `shopping` / `vault` / `creator-alerts`）
    - `registerMonitorTools`、`registerUsageTools`
    - `firecrawl_agent` / `firecrawl_agent_status` / `firecrawl_interact` / `firecrawl_interact_stop`（`firecrawl_research_lookup_protein` 已由 `research-proxy` 的 UniProt 端点实现并保持启用）
  - `!bang` 引导改用 `replaceAll`（3.47 `dedicatedSearchToolFields` 覆盖 `searchToolBaseFields.query`）；清空 12 个 cloud-only 常量（9 个 `ALEXANDRIA_*` + `VAULT_PUBLISHING_INSTRUCTION` / `OPPORTUNITIES_INSTRUCTION` / `OUT_OF_CREDITS_INSTRUCTION`）；清理 3.47 `FULL`/`KEYLESS`/`SEARCH_PROFILE` 指令尾、scrape/query/toolDetail 描述与 billing/feedback 提示。
  - **双层验证清单**（升级必跑，别只看 `Total patched`）：
    1. 在真实最新镜像 `dist` 上执行补丁，确认 **0 `WARN patch drift`**；
    2. 重复执行确认幂等；
    3. 对补丁后 `.js` 跑 `node --check`，对 `command` shell 跑 `sh -n`；
    4. 起服务调 MCP `tools/list`，断言恰好 **15 个核心工具**（`firecrawl_scrape` / `firecrawl_map` / `firecrawl_search` / `firecrawl_crawl` / `firecrawl_check_crawl_status` / `firecrawl_parse` / `firecrawl_read_image` / `firecrawl_browser` / `firecrawl_research_search_papers` / `firecrawl_research_inspect_paper` / `firecrawl_research_related_papers` / `firecrawl_research_read_paper` / `firecrawl_research_lookup_protein` / `firecrawl_developer_search` / `firecrawl_gov_search`），且上述禁用工具均不在列。
- 历史（2026-11-19 适配 3.37.0）：首次引入 gov 括号平衡扫描、`blankConst` 引号感知、`ALEXANDRIA_*` 清空与 `WARN patch drift` 告警框架（只告警、不 crash；已打过的不误报）。
  - 启动日志出现 `WARN patch drift` = 锚点又漂了：拉对应 digest 的镜像，按上述双层验证清单更新。
- `firecrawl_search` 的 `categories` schema 已不再暴露 `gov`（仅 research/pdf/developer），法律检索一律引导 `firecrawl_gov_search`；`request.search.categories` 在 API 侧仍兼容 gov 但返回空集。
- Camoucat v2B：同源码独立镜像 `browser-camoucat`；`BROWSER_ENGINE=camoucat`，Gecko SSRF 加固；`firecrawl_browser` 仅在 `FIRECRAWL_BROWSER_CAMOUCAT_URL` 非空时暴露 `engine: "chrome" | "camoucat"`，默认 chrome，不做 auto；Chrome 403/429/503 的 `[recovery]` 提示 agent 至多显式重试一次 camoucat。资源：3g/并发1/空闲180s/25请求回收/30min年龄/2200MB RSS。工具总数仍 15。
- `firecrawl_browser` 由 MCP 启动 patch 额外注册（独立于 `firecrawl_scrape`）：输入 `url` 与可选 `actions`（`wait` / `scroll` / `click` / `press` / `screenshot`；默认一张 viewport 截图）、`viewport`、`timeout_ms`、`include_elements`，通过 `FIRECRAWL_BROWSER_URL`（compose 默认 `http://browser-sidecar:3200/v1/browse`，仅 `backend` 网络）调用 `browser-sidecar/`。sidecar 使用 vanilla Playwright + 真实 Google Chrome + Xvfb，带本地校验 HTTP/CONNECT 代理防 SSRF/DNS rebinding；限制主 frame、无 JS eval、无文件上传/下载；返回文本 + MCP image block。`firecrawl_scrape` 的 actions/screenshot 仍受 Fire Engine 限制，不因本工具改变。工具总数 **15**。 启动 patch 还会把普通文本用 scrape、截图/交互用 browser 的指引写入 server-level instructions，并删去 scrape 描述中与自托管不符的 screenshots 字样。 失败升级指引：403/429/503、`SCRAPE_ALL_ENGINES_FAILED`、超时、空/JS-required/anti-bot 页面时显式调用 `firecrawl_browser`（纯文本用 `actions: []` + `text_mode: "full"`）；404/410/401 不升级；不会自动路由。
- `firecrawl_read_image` 由 MCP 启动 patch 额外注册：输入图片 URL 与可选 `mode: "image" | "ocr"`（默认 `"image"`），内部先调用 API `formats: ["rawBase64"]` 并校验 PNG/JPEG/WebP/GIF 魔数与大小上限（默认 `FIRECRAWL_READ_IMAGE_MAX_BYTES=10485760`）。`mode: "image"` 返回 MCP image content block；`mode: "ocr"` 将原始字节 POST 至 `FIRECRAWL_IMAGE_OCR_URL`（默认 `http://pdf-ocr:3200/v1/ocr`，超时 `FIRECRAWL_IMAGE_OCR_TIMEOUT_MS=120000`，仅通过 `backend` 网络访问 `pdf-ocr`，MCP 不持 MinerU 凭据），返回纯 Markdown 文本 block（不返回 image block；空文本提示改用 `mode: "image"`）。`pdf-ocr` 侧通过 `IMAGE_OCR_MAX_BYTES=10485760` 对齐上限。`firecrawl_scrape` 的 guidance 仍明确只返回文本/图片 URL、不返回图像像素且不做 OCR，并引导调用 `firecrawl_read_image`（可选 `mode: "image"` / `mode: "ocr"`）；无 API 兼容层改动；`firecrawl_browser` 为独立工具，工具总数 **15**。
- 改完 portainer 后跑 `sync-firecrawl`（`pin_mode=keep`）或本地合并才会进 `docker-compose.yaml`。

## 验收

- **API 兼容预加载**：
  - `python3 scripts/sync-api-compat.py --check`（必须返回 `OK` / 退出码 0）
  - `python3 scripts/sync-api-compat.py --compose docker-compose.yaml --check`（校验 merged 产物一致）
  - `node --test scripts/tests/test_api_compat.js`（单测）
  - `FC_COMPAT_APP_ROOT=<extracted-app-root> node --test scripts/tests/test_api_compat.js`（使用本地解压的 Firecrawl API runtime 跑全套集成测试）
- **papers-service**：
  - Actions 运行的 **Smoke test /healthz** 日志里 `toolVersion=<x>` 与
    `tool.py version = <x>` 一致。
  - 部署后在能访问服务网络的机器上：
    `curl -s http://papers-service:3200/healthz | jq .toolVersion`。
  - 改动 `requirements.txt` / tool.py 兼容逻辑后至少跑：
    `cd papers-service && PAPER_SEARCH_TOOL_PATH=/path/to/paper-search/tool.py python3 -m pytest tests/ -q`
