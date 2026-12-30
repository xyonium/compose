# pdf-ocr — firecrawl PDF / 图片 OCR 适配器

上游 firecrawl `#5300` 已删除内置 RunPod OCR 引擎（`runpodMU.ts`），旧版“api 启动 sed
改写 `api.runpod.ai/v2/`”方式已废弃。本服务实现：

- **PDF OCR（RunPod serverless 契约）**：`POST /runpod/v2/{pod_id}/runsync`，由 API 兼容预加载层
  [`scripts/api-compat-preload.js`](../scripts/api-compat-preload.js) 包装 `pdfParse.js`
  后调用，将 PDF 转发到自托管 MinerU（优先 4.x `/v1/tasks`，404 时回退 `/file_parse`），让扫描件/图片型 PDF 走自己的 GPU 而不是付费 RunPod。
- **图片 OCR（内部直连契约）**：`POST /v1/ocr`，供 Firecrawl MCP `firecrawl_read_image` 调用，接收原始图片字节并直接转发给 MinerU 原生图片识别接口（不转 PDF）。

## 接线方式与行为边界

1. 本服务暴露 `POST /runpod/v2/{pod_id}/runsync`，入队即同步执行，成功永远返回
   `COMPLETED`（firecrawl 不会进入 status 轮询分支）
2. api 容器通过 `NODE_OPTIONS=--require /tmp/fc-compat.js` 加载兼容扩展，仅在
   `process.start` 的 OCR 角色（`api` / `queue-worker` / `nuq-worker` /
   `nuq-fdb-worker`）下包装 `dist/src/scraper/scrapeURL/engines/pdf/pdfParse.js`
   的 `scrapePDFWithParsePDF`，调用 `${PDF_OCR_URL}/${RUNPOD_MU_POD_ID}/runsync`
   （`pdf/index.js` 重导出可见，幂等安装）
3. stack env 里 `PDF_OCR_URL` 默认 `http://pdf-ocr:3200/runpod/v2`（置空则跳过 OCR
   直走 `pdf-parse`）；`RUNPOD_MU_POD_ID` 默认 `local`；`RUNPOD_MU_API_KEY` 非空时
   发送 `Bearer` 头（适配器忽略）
4. **行为边界**：
   - 文本型 PDF 走容器内原生 Rust 提取，不触发本服务
   - `fast` 模式（`mode === "fast"`）跳过 OCR 并交回原 `pdfParse`（仍抛 `PDFOCRRequiredError`）
   - 仅处理 `0 < size <= PDF_OCR_MAX_BYTES`（compose 默认 50 MiB，等于上游 PDF 下载/parse-upload 上限）的 PDF
   - 本服务失败一律返回 502；preload wrapper 对 HTTP 错误、超时（`PDF_OCR_TIMEOUT_MS`，compose 默认 240s，且受 `meta.abort.scrapeTimeout()` 收紧）、非 `COMPLETED` 或空 markdown 一律回退容器内 `pdf-parse`（但 `meta.abort` 外部取消直接抛错不回退）
   - **PDF `runsync` 端点不做图片 OCR，无旧 GCS 缓存**（严格校验 `%PDF`）；临时 PDF 文件由外层清理，wrapper 不删除。图片 OCR 请走独立内部端点 `POST /v1/ocr`。

## 图片 OCR 端点（`POST /v1/ocr`）

供 Firecrawl MCP `firecrawl_read_image` 调用（与 PDF-only 的 `runsync` 分离）：

- **请求**：请求体为原始图片字节；可选查询参数 `timeout_ms`（整数毫秒，默认 `120000`，下限 `10s`，上限 `MINERU_TIMEOUT_S`；非法或非正数安全回退到默认值）。
- **格式识别**：严格按魔数（magic bytes）嗅探，不信任 `Content-Type` 头或 URL 文件名。支持 PNG、JPEG、WebP、GIF；空 body 或不支持/非法格式返回 `400`；超过 `IMAGE_OCR_MAX_BYTES`（默认 `10485760`，即 10 MiB）返回 `413`。
- **直传 MinerU 原生图片**：MinerU 4.x `/v1/tasks` 原生支持图片输入（并自行处理长图），因此直接发送原始图片字节，**不做 PDF 转换**，也不需要 Pillow。
- **规范文件名与参数**：MinerU 按文件名后缀校验类型，服务端按嗅探结果派生规范文件名：`image.png` / `image.jpg` / `image.webp` / `image.gif`。
  - v1 `/v1/tasks`：固定传 `ocr_mode: "ocr"`，且**不传 `page_range`**（MinerU 对图片会拒绝 `page_range`）。
  - legacy `/file_parse`（v1 返回 404 时自动回退）：multipart 上传使用对应图片 MIME 类型（`image/png`、`image/jpeg`、`image/webp`、`image/gif`），且不传 `end_page_id`。
- **响应（200 JSON）**：
  ```json
  {
    "markdown": "<识别文本>",
    "empty": false,
    "mime_type": "image/png",
    "api": "v1"
  }
  ```
  其中 `api` 为 `"v1"` 或 `"legacy"`。空白/纯空白 OCR 结果视为正常 `200`（`markdown: ""`、`empty: true`），不会误报 502；MinerU 或网络异常仍返回 `502`（`{"error": "..."}`）。

## MinerU 契约

优先使用 MinerU 4.x V1 任务接口：`POST /v1/tasks`（JSON：`files`、`output_formats=["default"]`、可选 `tier`/`page_range`）
→ `PUT upload.url`（带该接口给出的 headers 与 Bearer）→ 轮询 `GET /v1/tasks/{id}` →
下载 `result_url` 的 zip，读取 `markdown.md`。未配置 `MINERU_API_KEY` 时请求不带 Authorization；
MinerU 开启鉴权后会 401。服务端不支持 `/v1/tasks`（404）时回退旧版
`POST /file_parse`（multipart：`files`=PDF binary；`return_md=true`、`backend`、`end_page_id`），
响应 `results.{name}.md_content`；旧版异步任务轮询 `/tasks/{id}`。

## 环境变量

### API 侧（兼容预加载层读取）

| 变量 | 默认 | 说明 |
|---|---|---|
| `PDF_OCR_URL` | `http://pdf-ocr:3200/runpod/v2`（compose 默认） | OCR 适配器基地址；置空/不设则跳过 OCR 直走 `pdf-parse` |
| `PDF_OCR_MAX_BYTES` | `52428800`（50 MiB） | 触发 OCR 的文件大小上限（字节）；空文件或超限回退 `pdf-parse`；compose 已透传 |
| `PDF_OCR_TIMEOUT_MS` | `240000`（240s） | API 侧调用 OCR 的超时上限（ms），还会被 `meta.abort.scrapeTimeout()` 收紧；compose 已透传 |
| `RUNPOD_MU_POD_ID` | `local` | 拼入 `/{pod_id}/runsync` 路径 |
| `RUNPOD_MU_API_KEY` | `local` | 非空时带 `Authorization: Bearer ...`（适配器忽略） |

### pdf-ocr 服务侧

| 变量 | 默认 | 说明 |
|---|---|---|
| `MINERU_BASE_URL` | **无（必填）** | MinerU API 地址——真实主机名不入库，由项目 env 经 compose `${MINERU_BASE_URL}` 注入；为空则所有 OCR 请求 502（firecrawl 降级 pdf-parse），启动日志有 warning |
| `MINERU_API_KEY` | 空 | MinerU V1 API 开启 `MINERU_API_KEY` Bearer 鉴权时必填（值同 MinerU 项目）；空则不带 Authorization，MinerU 会返回 401，OCR 降级 pdf-parse |
| `MINERU_BACKEND` | `pipeline` | MinerU backend（pipeline / vlm-engine / hybrid-engine …） |
| `MINERU_TIER` | 空 | 可选 MinerU 4.x PDF/image 档位（`flash` / `basic` / `standard` / `advanced`）；留空由服务端按支持顺序选默认 |
| `MINERU_TIMEOUT_S` | `300` | 单个 MinerU 任务的硬上限（秒）；compose 已透传；请求里的 scrapeTimeout / `timeout_ms` 可进一步收紧 |
| `IMAGE_OCR_MAX_BYTES` | `10485760`（10 MiB） | `POST /v1/ocr` 接受的原始图片最大字节数；超限返回 `413` |
| `LOG_LEVEL` | `INFO` | |

## 验收

- 预加载同步与回归：`python3 scripts/sync-api-compat.py --check` 与
  `FC_COMPAT_APP_ROOT=<extracted-app-root> node --test scripts/tests/test_api_compat.js`
  （覆盖成功渲染、502/非 `COMPLETED`/空 markdown/超时回退、`fast`/超限/`PDF_OCR_URL` 未设跳过、`meta.abort` 透传、temp 文件保留）。
- `pdf-ocr` 单测：在安装了 `pdf-ocr/requirements.txt` 与 `pytest` 的环境中运行 `python3 -m pytest pdf-ocr/tests -q`（覆盖 `/v1/ocr` 四种图片格式魔数识别、400/413/502、空结果 200 `empty=true`、legacy 回退 MIME、`timeout_ms` 容错及 `runsync` PDF-only 行为回归）。
- 运行时探活：容器网络内 `curl -s http://pdf-ocr:3200/healthz` 确认与 MinerU 连通。

## 部署

镜像由本分支的 `.github/workflows/pdf-ocr-image.yml` 构建：推 `pdf-ocr/**` 改动 →
GH Actions buildx 推 `ghcr.io/xyonium/firecrawl-pdf-ocr` → digest 钉回两个 compose
→ 部署平台看到 compose diff 拉新镜像。compose 引用走私服 mirror 模板：
`${JCR_REGISTRY}/ghcr/xyonium/firecrawl-pdf-ocr`（registry 主机名由项目 env 注入）。

本地手动构建同 research-proxy：先经 mirror pull base image 再 tag。
