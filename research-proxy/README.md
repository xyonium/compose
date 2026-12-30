# research-proxy — firecrawl research 上游 shim

实现 firecrawl 的 research-upstream 协议，让自托管 stack 获得 cloud-only 的
research / developer 端点。上游 firecrawl `#6058` 已删除内置的
`controllers/v2/research-proxy.ts` 与 `RESEARCH_PROXY_URL` 路由识别；本栈改由 API
兼容预加载层 [`scripts/api-compat-preload.js`](../scripts/api-compat-preload.js)
（`fc-compat` 扩展）读取 `RESEARCH_PROXY_URL` 并在 `routers.v2` 上重新挂载兼容路径，
然后零校验透传本服务状态码与 JSON（本服务字段形状对齐原上游契约及 firecrawl-mcp
消费端）。

### API 兼容层挂载路径（自托管路由）

| 入口路径（API） | 上游路径（本服务） | 说明 |
|---|---|---|
| `GET /v2/search/research/papers`、`.../papers/:id/similar`、`.../papers/:id`、`.../github`、`.../proteins` | 同后缀 `/v2/research/*` | 主路径，非 legacy，原样透传 |
| `GET /v2/research/papers`、`.../papers/:id/similar`、`.../papers/:id`、`.../github`、`.../proteins` | 同路径 | legacy 别名，2xx JSON 额外追加 `snake_case` 兼容字段（`paper_id` / `primary_id` / `created_date` / `pool_size` / `readme_url` / `content_md` 等） |
| `GET`/`POST /v2/search/developer`、`/v2/developer/search`、`/v2/developer` | `GET /v2/code/search` | developer 检索别名 |
| `POST /v2/search` 的 `categories` | `GET /v2/code/search`（仅 `developer`） | `developer` 映射为 `routedResults`；`research` 走上游原生 14 站过滤；`pdf` 走 `filetype:pdf`；`gov` 返回空集；`github` 拒绝并提示已移除 |

> **鉴权与参数提示**：
> - `fc-compat` 的 extension routes 注册在 core auth 之前；当前 `ENV=local`/openAuth 可接受，未来启用 API 鉴权时需注意。
> - **protein 端点**：`GET /v2/search/research/proteins?protein=...` 直连 UniProt REST（默认 Swiss-Prot reviewed，可选 `organism`），响应形状对齐 Firecrawl research 契约及 `firecrawl_research_lookup_protein` 消费端；`firecrawl-mcp` 启动 patch 已重新开放该工具。
> - **`offset` / `includeText`**：`fc-compat` 已接受并透传 `offset`（非负整数，需与 `query` 同传；无 `query` 带 `k`/`offset` 返回 `400`），但本服务现阶段未支持 reading-order 分页（FastAPI 忽略 `offset`，响应无 `text` 字段时 MCP 会自行提示）；`includeText` 不是 HTTP 查询参数，传入会被 Zod `strictObject` 拒绝并返回 `400 Invalid query parameters`。
> - **404 契约**：`GET /v2/research/papers/{id}` 未找到论文时返回 404 JSON `{success: false, code: "NOT_FOUND", error: "paper metadata not found", detail: "paper not found: <id>"}`（保留 `detail` 向后兼容）。
> - **`authors` 契约**：所有 `PaperHit.authors` 统一归一化为 `list[str] | None`（空值返回 `None`；兼容上游 `str` / `list[str]` / `list[dict]`，避免 `firecrawl-mcp` 3.47+ `fmtAuthors()` 对对象数组调 `.trim()` 抛 `TypeError`）；检索时的作者过滤同时兼容上述三种输入形状。
> - **`sort`**：`fc-compat` 允许并转发给 `/v2/research/papers`，但本服务 `search_papers` 签名暂未消费该参数（FastAPI 忽略）。

## 端点 → 后端

| 端点 | 上游预算 | 后端 |
|---|---|---|
| `GET /v2/research/papers` | 30s | papers-service `/papers/search_{src}` **逐源并发扇出**（18s/源，慢源隔离），合并去重 |
| `GET /v2/research/papers/{id}` | 5s | S2 graph → arXiv export → papers-service crossref（doi）fallback 并发竞速 |
| `GET /v2/research/papers/{id}?query=` | 120s | papers-service `read_{source}_paper` → reach `/read_url`（mcpo）fallback；BM25-lite 取 top-k passages |
| `GET /v2/research/papers/{id}/similar` | 10s | S2 recommendations ∪ citations ∪ references；`intent` 关键词 rerank |
| `GET /v2/research/github` | 12s | GitHub repo 搜索 + README 抓取（上游已弃用，2026-11 移除） |
| `GET /v2/research/proteins` | UniProt `HTTP_TIMEOUT`（默认 10s） | UniProt REST `uniprotkb/search` / `uniprotkb/{acc}`（只返回 reviewed Swiss-Prot）；支持 accession / entry name / gene / protein name，按 contract 返回 found / ambiguous / not_found 与 evidence/GO/paperIds |
| `GET /v2/code/search` | 15s | GitHub `/search/code`（text-match 片段）+ `/repos` license 富化 |

注意：`{paper_id}` 用 `:path` 转换器——doi 含 `/`，uvicorn 在路由前解码 `%2F`。

`/papers/*` 上游默认是 **papers-service**（`../papers-service/`，paper-search-mcp 的
替代：直连公开学术 API，复用 paper-search 仓库 tool.py 的适配器）；`/reach/read_url`
仍走 mcpo 的 reach-mcp。两个 base 独立可配，缺省都回落 `MCPO_BASE_URL`（旧行为）。

## GitHub token 池

code search 必须登录（10 req/min/token，独立桶，按 token 不按 IP）。
`GITHUB_TOKENS` 逗号分隔多 token 轮询；403/429 时按 `Retry-After` 冷却该 token 并换下一个。
每 token 自动保持 6.2s code-search 间隔。repo 搜索/README/license 走 core 桶（5000/hr），不做间隔。

## 环境变量

| 变量 | 默认 | 说明 |
|---|---|---|
| `PAPERS_BASE_URL` | `$MCPO_BASE_URL` | /papers/* 上游；生产配 `http://papers-service:3200` |
| `REACH_BASE_URL` | `$MCPO_BASE_URL` | /reach/read_url（reach-mcp 仍在 mcpo 上） |
| `MCPO_BASE_URL` | `http://mcpo:8000` | 上面两个的缺省回落；单独保留无其他用途 |
| `PAPER_SOURCES` | `arxiv,semantic,pubmed,openalex,crossref,europepmc,dblp,hal,pmc` | 扇出源列表 |
| `PAPER_OPTIONAL_SOURCES` | `szlib` | 可选/显式源清单（只出现在 `/healthz` 的 `paperOptionalSources`，**不进扇出**；szlib 需浏览器登录，显式调用走 papers-service） |
| `SEMANTIC_SCHOLAR_API_KEY` | 空 | S2 graph/similar 用；空也能跑但更易 429 |
| `GITHUB_TOKENS` | 空 | 逗号分隔；**空则 code search 返回 503** |
| `UNIPROT_BASE_URL` | `https://rest.uniprot.org` | protein lookup 的 UniProt REST base；compose 可覆盖 |
| `PROTEIN_HTTP_TIMEOUT_SECONDS` | `10` | 单次 UniProt 请求超时；API/兼容层另设 15s 总超时 |
| `LOG_LEVEL` | `INFO` | |

密钥走部署平台项目 env，**不进 git**。

## 部署

镜像由本分支的 `.github/workflows/research-proxy-image.yml` 构建：
推 `research-proxy/**` 改动 → GH Actions buildx 推 `ghcr.io/xyonium/firecrawl-research-proxy`
→ 把 digest 钉回两个 compose 文件 → 部署平台看到 compose diff 拉新镜像。
compose 里引用走私服 mirror 模板：`${JCR_REGISTRY}/ghcr/xyonium/firecrawl-research-proxy`
（registry 主机名由项目 env 注入，不入库）。

本地手动构建：先 `docker pull ${JCR_REGISTRY}/docker/library/python:3.12-slim`
再 `docker tag` 成 `python:3.12-slim`（Dockerfile FROM 直连 docker.io，供 GH runner 用）。

## 后续方向

- ~~paper-search-mcp 桥接~~ → **已替换为 papers-service**（`../papers-service/`，
  2026-09）；mcpo 上只剩 reach-mcp 供 `/reach/read_url`
- min_stars/max_stars/topic 参数当前忽略（GitHub code search 无此 qualifier，需 repo 逐个富化）
