# netbird 分支

NetBird 全功能自建（VPN 管理 + **Agent Network** Beta）。管理面与 endpoint 使用
**同一个 base 域名**，下文统一以 `netbird.your-domain.example` 指代；真实域名不入库，
部署时由部署平台项目 env 注入 `${NETBIRD_DOMAIN}`。

上游没有静态 compose 文件：官方安装入口是交互式脚本 `getting-started.sh`
（内嵌 Dex IdP，无需外部 IdP）。本分支的上游产物由 main 的 `sync-netbird.yml`
在 Action 里 **source 脚本、只调渲染函数（不部署）** 生成，渲染时使用占位域名
`netbird.your-domain.example`——分支任何文件都不含真实域名或拓扑信息。

- 第一次渲染（`REVERSE_PROXY_TYPE=1`，外部 traefik）→ `docker-compose.upstream.yaml`
  （dashboard + netbird-server，标签为固定证书风格 `tls=true`）
- 第二次渲染（`REVERSE_PROXY_TYPE=0` + `ENABLE_PROXY=true`）→ 从中提取 proxy 服务
  → `docker-compose.upstream-proxy.yaml`（proxy 定义始终跟踪上游，非手抄）

## 文件分工

| 文件 | 用途 | 谁来改 |
|---|---|---|
| `docker-compose.upstream.yaml` | 脚本 option 1 渲染原样产物（占位域名） | 只由机器人改 |
| `docker-compose.upstream-proxy.yaml` | 脚本 option 0 渲染后提取的 proxy 片段 | 只由机器人改 |
| `docker-compose.portainer.yaml` | 全部自定义（mirror、密钥外置、agent network、域名 env 模板化） | **只手改这个** |
| `docker-compose.yaml` | 三文件预合并产物，4 个 netbirdio 镜像钉 digest，变量模板保留 | 只由机器人生成 |
| `config.yaml` | 渲染参考模板（占位域名 + 3 个密钥洗成 `__GENERATE_AT_DEPLOY__`） | 只由机器人改 |
| `dashboard.env` / `proxy.env` | 渲染参考件（占位域名；token 为 `__SET_ME__`） | 只由机器人改 |

## 平台项目 env（**6 个登记项：5 个必填 + `JCR_REGISTRY` 可选**）

| 变量 | 说明 | 形态示例 |
|---|---|---|
| `NETBIRD_DOMAIN` 🆕 | 管理面/endpoint 域名。compose 内 4 条 traefik 路由、dashboard 的 4 个 URL、proxy `NB_PROXY_DOMAIN`、relay `rels://relay.${NETBIRD_DOMAIN}:9443` 全部由它派生 | `vpn.company.example` |
| `JCR_REGISTRY` 🆕（可选） | 私服镜像 mirror 主机名。**只写主机名**（不带协议不带路径）。**可不设**：不设/空串时镜像回落 docker.io 官方源 | `registry.company.example` |
| `NETBIRD_CERT_DIR` 🆕 | 宿主机上泛域名证书同步落盘目录（含 `fullchain.pem` + `key.pem`），bind 进 proxy（`/wildcard-certs`）与 relay（`/certs`）。**必须不带前导 `/`**（填 `etc/edge-certs`，不填 `/etc/edge-certs`）——compose 归一化 bind source 时按首字符判断是否绝对路径，写 `/${VAR}` 才能避开拼 cwd 的 bug（compose-go/paths/resolve.go:113） | `opt/traefik-certs/company.example` |
| `NB_PROXY_TOKEN` | proxy 注册到管理面的 token。首次部署先填占位值（proxy 起不来属预期），拿到真 token 后替换重建（见 bootstrap 第 6 步） | `nbx_…` |
| `NB_RELAY_AUTH_SECRET` | relay 与 management 的共享密钥。**必须与 config.yaml 里 `relays.secret`（= `server.authSecret`）同值**，错一个字符表现为 relay 健康但拒绝所有 peer | `openssl rand -base64 32 \| tr -d '='` |
| `NB_PG_PASSWORD` 🆕 | `netbird-pg` 的 `netbird` 用户密码。容器首次 initdb 时由 `POSTGRES_PASSWORD` 消费；**必须与 config.yaml 里四个 store 的 DSN 中 password 同值**。`openssl rand -base64 24 \| tr -d '/+=' \| head -c 32` | 32 位无特殊符号串 |

其余配置全部内联在 compose 里（dashboard env 无密钥；config.yaml 走命名卷）。

## 存储后端：PostgreSQL（2026-11 起）

四个 store 全部走 `netbird-pg`（PostgreSQL 16，独立容器，不暴露宿主端口）：

| store | 数据库 | 说明 |
|---|---|---|
| `server.store` | `netbird` | 主库：peers/groups/policies/networks/zones 等 |
| `server.activityStore` | `netbird_events` | 活动事件（events.db 迁移而来） |
| `server.authStore` | `netbird_auth` | 内嵌 Dex 的 OIDC 数据（idp.db 迁移而来） |
| `server.accessLogStore` | `netbird` | reverse proxy 访问日志，表由服务端自动建 |

**为什么换 PG**：SQLite 是嵌入式单连接（`NewConn` 对 sqlite 强制 `MaxOpenConns=1`，设
`NB_SQL_MAX_OPEN_CONNS` 也会被忽略并告警），peer 规模上百后并发写入排队；PG 池化到
30 连接，且是未来多 management 副本（HA）的硬前提。**代价**：多一个约 30-100 MiB
的 PG 容器，换来并发能力。

**配置位置**：`store` / `activityStore` / `authStore` / `accessLogStore` 四段在
**命名卷内的 config.yaml** 里（不在 git 里），首次部署或迁移时手工写。三库需手工
`CREATE DATABASE`（`netbird` 由 `POSTGRES_DB` 自动建）。

> ⚠️ **`store.encryptionKey` 一旦有数据就永远不能轮换**——它加密库内敏感字段，
> 改了所有已加密数据都读不出来（表现为 `cipher: message authentication failed`）。
> 迁移/重建时必须从旧 config.yaml 原样复制，四个 store 副本间也要保持一致。


## 首次 bootstrap（按序执行）

1. **DNS**（split-horizon，公网/内网各一条，同一域名不同指向）：
   - `netbird.your-domain.example`：公网解析指向你的公网入口（双栈 VPS，见「公网接入架构」），
     内网权威 DNS 指到部署主机的 traefik（断外网时管理面仍可用）；
   - `relay.netbird.your-domain.example`：**内外两份解析统一指向边界防火墙的多 WAN 双栈域名**
     （含主线静态 IPv4/IPv6 + 备线动态 IPv6，由边界 `os-nginx` Stream 监听 `0.0.0.0:9443` / `[::]:9443`
     TCP+UDP 透传到部署主机 relay 容器）。内网各 VLAN 访问边界 WAN IP 直接命中防火墙本机监听，
     **不再依赖 NAT 反射/hairpin**，且断外网时静态 WAN IP 仍留在边界本机可达。
     不要让内网视图返回部署主机的私网地址——远端 peer 拿到它就只能绕隧道，形成
     「要 relay 才能建隧道、要隧道才能到 relay」的死锁。
   - `*.netbird.your-domain.example` 公网泛解析仅在启用「公网访客入口」时才需要
     （agent network endpoint 只在 WG overlay 内解析，默认不需要）。
2. **证书**：泛域名证书须包含 `netbird.your-domain.example` 与 `*.netbird.your-domain.example`
   （后者仅 agent endpoint/访客入口需要），同步到宿主 `NETBIRD_CERT_DIR`。
   **proxy/relay 容器以 UID/GID 1000 运行（非 root）**，同步工具须设置：
   公钥/私钥权限 `0440`、组 `1000`（owner 保持 root），否则容器读不到私钥。
   两个文件名固定为 `fullchain.pem` + `key.pem`（override 环境变量钉死，改名要同步改）。
   ⚠️ relay 与 proxy 不同：**证书只在启动时读一次，每次续期后要
   `docker restart netbird-relay`**（proxy 有 certwatch 热加载，免介入）。
3. **端口预检**（部署主机）：同时检查 TCP 与 UDP，确认 UDP `51821`（proxy WG）、TCP/UDP `9443`（relay）未被占用：
   `ss -tulnp | grep -E ':(51821|9443)\b'` 应为空。
   （`51821` 刻意避开默认 `51820`——边界防火墙自带 NetBird 客户端占用；STUN 已统一由边界 `os-turnserver` 双栈 `3478/udp` + 公共 STUN 承担，部署主机 `relay` 容器不再开放 `3479/udp`。）
4. **生成真实 `config.yaml` 并灌入命名卷**（**仅限首次空机 bootstrap / 灾备重建**；不会改动存量生产卷内已有配置。脚本纯标准库、带断言、默认生成 PostgreSQL 16 四库配置并原子写入 `0600` 权限）：

   ```bash
   curl -fsSL https://raw.githubusercontent.com/xyonium/compose/netbird/config.yaml -o config.yaml
   curl -fsSL https://raw.githubusercontent.com/xyonium/compose/netbird/scripts/bootstrap-config.py -o bootstrap-config.py
   # 推荐先在当前 shell 导出 NB_PG_PASSWORD（与部署平台项目 env 保持同值）；若不设则脚本自动生成 32 位随机密码并打印
   export NB_PG_PASSWORD="$(openssl rand -base64 24 | tr -d '/+=' | head -c 32)"
   python3 bootstrap-config.py <真实域名> config.yaml config.yaml \
     "$(docker network inspect reverse-proxy -f '{{(index .IPAM.Config 0).Subnet}}')" \
     <边界防火墙内网IP>/32
   # 脚本完成：占位域名全域替换、3 个随机密钥、trustedHTTPProxies（反代网段 + 边界透传 IP）
   # 与 trustedPeers 写入、PostgreSQL 16 四库（netbird / netbird_events / netbird_auth + accessLogStore）
   # 配置生成、追加外部 stuns（边界双栈 3478 + 公共 STUN 冗余）与
   # relays（rels://relay.<域名>:9443，relays.secret 自动等于 authSecret）
   grep -c GENERATE config.yaml   # 必须为 0 再继续（server 对占位符会 FATL）：
                                  # decode encryption key: illegal base64 data
   docker volume create netbird_netbird_config
   docker run --rm -v netbird_netbird_config:/cfg -v "$PWD":/src alpine \
     sh -c "cp /src/config.yaml /cfg/config.yaml && chmod 600 /cfg/config.yaml"
   ```

5. **首次初始化 PostgreSQL 业务库**（`netbird-pg` 的 `pg_isready` healthy 仅表示服务可连，不代表两个附加库已建；**必须在首次启动 `netbird-server` 前以 `netbird` 用户建库**，确保 owner 为 `netbird`，否则后续 migration 会无权限或 `netbird-server` 持续重启直到补库完成）：

   ```bash
   # 先单独拉起 netbird-pg 并等待 healthy，再幂等创建 netbird_events 与 netbird_auth
   docker compose up -d netbird-pg
   # （若通过 Arcane 直接全栈建项目，先填上表 6 个 env 项拉起后立即执行下述建库，netbird-server 会在重启循环中自动恢复）
   docker exec netbird-pg psql -U netbird -d netbird -tc \
     "SELECT 1 FROM pg_database WHERE datname='netbird_events'" | grep -q 1 || \
     docker exec netbird-pg psql -U netbird -d netbird -c "CREATE DATABASE netbird_events OWNER netbird;"
   docker exec netbird-pg psql -U netbird -d netbird -tc \
     "SELECT 1 FROM pg_database WHERE datname='netbird_auth'" | grep -q 1 || \
     docker exec netbird-pg psql -U netbird -d netbird -c "CREATE DATABASE netbird_auth OWNER netbird;"
   ```

6. **部署平台建项目并注册 proxy token**（compose 用本分支 `docker-compose.yaml`；项目 env 填上表 6 个登记项，`JCR_REGISTRY` 可按需留空，`NB_PROXY_TOKEN` 首次先填占位值）。待 `netbird-server` 正常后取真 token：

   ```bash
   docker exec netbird-server /go/bin/netbird-server admin token create \
     --name "default-proxy" --config /etc/netbird/config.yaml
   ```

   输出 `nbx_...` 填入项目 env `NB_PROXY_TOKEN`，重建项目（此前 proxy 起不来属预期）。
7. **建首个管理员**：浏览器开 `https://netbird.your-domain.example/setup`（仅无用户时可见）。

## Agent Network 验证

1. Dashboard 左侧应出现 **Agent Network** 菜单（Peers/DNS 等常规页面同时保留——
   本部署是完整面板，非 ONLY 模式）。
2. **Agent Network → Providers → Connect Provider**：填入 provider 密钥，
   保存后生成 tunnel-only endpoint（`*.netbird.your-domain.example` 形态）。
3. **Policies → Add Policy**：把 source group 关联到 provider（默认全拒）。
4. 测试设备连 NetBird 客户端后，在 overlay 内 curl endpoint 验证；
   **Usage & Logs** 应记录身份/模型/token/费用。
5. endpoint 证书由 proxy 容器从 `/wildcard-certs`（泛域名证书目录）提供；
   若 TLS 报错先查该挂载路径与证书 SAN。

## 公网接入架构（泛化描述，拓扑已脱敏）

双层入口并行，peer↔peer WireGuard 数据面纯 P2P（STUN 打洞 + relay 兜底）。

**管理面与访客面分离**：管理面域名在 VPS 上只做 L4 SNI 透传（TLS 端到端到内网），
访客服务子域才在 VPS 终结——两边证书、解析、失效互不影响。VPS 上除 SNI 分流器与
访客反代之外没有任何转发中间件。

```mermaid
flowchart TB
    pub["访客浏览器（免 NetBird 客户端）"]
    peer["公司 peer（NetBird client，员工/agent）"]
    vps["公网 VPS<br/>——————————————————————<br/>① L4 SNI 路由器 :443：按 ClientHello 分流<br/>② 访客反代（Caddy 类）:8003<br/>泛通配证书终结 → :8444"]
    pubproxy["VPS 上 netbird-public-proxy 容器<br/>——————————————————————<br/>内嵌 userspace netbird wg netstack<br/>（部署平台独立 compose 管理）"]
    bfw["边界防火墙（公司）<br/>——————————————————————<br/>NetBird client 兼 routing peer<br/>os-nginx L4 Stream：10443/tcp → traefik:443，9443/tcp+udp → relay:9443<br/>os-turnserver：双栈 STUN 3478/udp<br/>Networks 发布内网网段 + 资源域名 + ACL"]
    d1["部署主机（内网控制面）<br/>——————————————————————<br/>traefik :443<br/>management+signal+dashboard :443<br/>netbird-pg（PostgreSQL 16，仅内网）<br/>relay :9443 (tcp/udp，内嵌 STUN 已关)<br/>agent proxy :51821 (udp，WG 内）"]
    dns1["内网权威 DNS（双机冗余）<br/>对内所有内网域名解析"]
    lanres["内网资源<br/>——————————————————————<br/>AI 网关 / 内部服务<br/>（访客 NB-pub 子域 → 指到具体服务）"]
    unbound["边界 DNS（split-horizon）<br/>netbird.your-domain.example → 部署主机 :443<br/>（内网直连；断外网仍可管理）<br/>relay.netbird.your-domain.example → 多 WAN 双栈<br/>（内网直击边界 os-nginx，无需 hairpin）"]

    pub -- "TLS: <服务>.nb-pub.example.com<br/>（公网 DNS）" --> vps
    vps -- "SNI :443 分流 + 终结" --> pubproxy
    pubproxy -- "WireGuard tunneled forward<br/>→ 内网资源 via routing peer" --> bfw
    pubproxy -. "内网 DNS 解析依赖：routing peer 上的<br/>内部 DNS（udp/53，由 ACL 放行）" .-> dns1
    bfw -- "os-nginx L4 透传 → traefik" --> d1
    bfw --> lanres
    peer <-. "P2P WireGuard（打洞后）" .-> bfw
    peer -. "relay 兜底 / STUN：边界多 WAN 双栈" .-> bfw
    bfw -- "os-nginx Stream 9443 tcp/udp → relay" --> d1
    dns1 <-. "split-horizon DNS：<br/>netbird.your-domain.example → 部署主机:443 直连" .-> unbound
    d1 <-. "LAN 管理面回源（443）" .-> bfw
```
_图例：`-.` 虚线 = control/DNS；`-->` 实线带文字 = data path；VPS L4 SNI 用纯 TCP 透传给
部署主机 traefik（TLS 不终结）。_

**分离公开 vs 私有 plane**

| 名称 | 谁可达 | 走的链路 | 证书来源 |
|---|---|---|---|
| 管理面（外部 peer） | 公司 NetBird client | `netbird.your-domain.example` → VPS L4 SNI 透传 → 边界 `os-nginx :10443` → 部署主机 traefik :443 | 部署主机 traefik 泛域名证书 |
| 管理面（内网 peer） | 公司内网设备 | 内网 DNS 直连部署主机 traefik | 同上 |
| 访客面（browser） | 任意 internet 浏览器 | `<服务>.nb-pub.example.com` → VPS 反代 → VPS netbird-public-proxy → WG → routing peer → 内网资源 | VPS 反代自己的泛通配证书 |
| Agent Network endpoint | agent 机上 NetBird client（overlay only） | 本机 WG peer → proxy :8443 | `NETBIRD_CERT_DIR` 泛域名证书（热加载） |
| relay | 任何 peer | `relay.netbird.your-domain.example:9443` → 边界 `os-nginx` L4 Stream 透传 → relay 容器（内网直击边界本机监听，无需 hairpin） | 同目录证书（**启动读一次，续期后要重启**） |
| STUN | 任何 peer | 边界 `os-turnserver` 双栈 `3478/udp` + 外部公共 STUN（miwifi / cloudflare）冗余 | 免证书（免密 STUN Binding） |

**routing peer（必要依赖）**：边界防火墙上的 NetBird client 配成 Networks 的
routing peer——发布内网目标资源（建议按域名资源 + 内网权威 DNS 两条 host 资源配），
ACL 授权源组到目标资源组（DNS 至少放行 UDP 53）。公网 proxy 容器里的内嵌 client
就是靠这条路把外部访客的请求路由进内网、并完成内网 DNS 解析的；没有它，
公网访客链路会在 proxy 日志里报解析失败、浏览器得到 502。

draw.io 可编辑源文件（脱敏版）：[docs/final-architecture.drawio](docs/final-architecture.drawio)。
旧 v1 隧道透传设计历史存档：[docs/public-access-architecture.drawio](docs/public-access-architecture.drawio)（已停用，不要盲目引用）。

## 自定义摘要（docker-compose.portainer.yaml）

- 镜像全部走 `${JCR_REGISTRY:-docker.io}${JCR_REGISTRY:+/docker}/netbirdio/*` mirror（registry 走项目 env），
  4 个主镜像钉 digest（bot 每次 sync 重钉 latest）。
- 域名全 env 化：上游 4 组 traefik router label 在 override 按同 key 全覆盖为
  `Host(\`${NETBIRD_DOMAIN}\`)` 模板（compose label 合并按 key、后者胜），
  dashboard/proxy/relay 的域名相关 env 同理。
- traefik 固定证书风格（`tls=true`，无 certresolver），override 只补 web 入口
  `http2https` 跳转一条。
- `./config.yaml` bind 挂载改为 `netbird_config` 命名卷（密钥不进 git）。
- proxy 私有模式：`NB_PROXY_PRIVATE=true`、无 traefik 路由（`traefik.enable=false`）、
  ACME 关闭、PROXY protocol 关闭——agent 流量走 WG 隧道直连 proxy。
- server 的 gRPC 路由在同一覆盖里补上了 `/management.ProxyService/` 前缀
  （上游 option-1 渲染漏了它；仅将来跨主机注册远程 proxy 时需要，先补齐防忘）。
- dashboard 的 `NETBIRD_CSP` 放行 `wss://relay.${NETBIRD_DOMAIN}:9443`：Dashboard 上的
  RDP/SSH 按钮走 **Browser Client**（浏览器里跑 WASM peer），数据面只走 relay 的 WebSocket，
  而 dashboard 自动生成的 CSP 只会写入 auth 与 management 主机（且把 management 的端口削掉），
  独立子域 + 9443 的 relay 不在策略里就被浏览器静默拒绝拨号——现象是"一直连不上"、
  服务端无连接日志、临时 peer 残留（`DeletePeers: context canceled`）。relay 地址变更需同步改此行。
- 存储后端：`netbird-pg`（PostgreSQL 16，不暴露宿主端口），`netbird-server` 通过
  `depends_on: { netbird-pg: { condition: service_healthy } }` 等待 PG 就绪后再启动。
- 独立 `relay` 容器仅负责 `9443/tcp+udp` 中继（`NB_ENABLE_STUN=false`，已移除旧 `3479/udp` 端口映射；STUN 统一由边界 `os-turnserver :3478` + 公共 STUN 承担）。
- dashboard 的 `NETBIRD_WASM_PATH` 自动与 server 同步钉版：override 声明
  `https://pkgs.netbird.io/wasm/client/latest`，由 `sync-netbird.yml` 在 `pin_mode=latest`
  时按刚钉好的 `netbird-server@<digest>` OCI 注解（`org.opencontainers.image.version`）推导
  `vX.Y.Z` 并 HTTP `HEAD` 验真后写死进 `docker-compose.yaml`（`pin_mode=keep` 时保留旧产物版本；
  若在 override 手写固定 `vX.Y.Z`，两种模式均尊重手写值）。历史教训：wasm 落后 server 会导致
  浏览器 RDP 在 NLA(CredSSP) 冻住 90 秒后被 RST，且新版内置 VNC 需要 `>=v0.84.0` wasm。

## 功能清单与实现要点

只写「原理 → 落地」，踩过的坑收成一句结论。

| 能力 | 状态 | 实现要点 |
|---|---|---|
| 管理面/信令/relay/STUN 自建 | ✅ | 单容器 `netbird-server`（management+signal，PG 16 存储）+ 独立 `relay`（TLS 9443，`NB_ENABLE_STUN=false`）+ 边界 `os-turnserver` 双栈 STUN（3478）与公共 STUN 冗余；traefik 把 `/ws-proxy/`、`/relay`、`/api`、`/oauth2` 转给 server |
| 内嵌 IdP | ✅ | 单容器自带 Dex，`/oauth2` 由 traefik 反代，`/setup` 建首个管理员 |
| Setup Key | ✅ | 3 个 key；批量入网交给 MDM/脚本，不要在面板手点 |
| Networks + routing peer | ✅ | OPNsense 做 routing peer 发布内网资源；ACL 按组放行，DNS 至少放 UDP 53 |
| 访问控制 | ✅ | 组→组 + 端口；浏览器会话的临时策略由服务端自动建删，不用手工维护 |
| 分离 DNS | ✅ | nameserver 组 + match domain 下发内网解析器；**基础设施域名（netbird/relay）不要被内网匹配域劫持**，否则远端 peer 会绕进隧道 |
| 反向代理 / Agent Network | ✅ | `netbird-proxy` 私有模式 + `admin token create`；endpoint 证书走泛域名目录，热加载 |
| 浏览器 RDP | ✅ | 见下方「三条硬约束」 |
| 浏览器 SSH | ⬜ 未验证 | 目标机需启用 NetBird SSH server（44338），与 RDP 共用同一套 relay/CSP |
| Clientless RDP（反向代理 TCP） | ⬜ 未用 | 建 TCP 服务 + IP 白名单，给装不了客户端的第三方 |
| Exit Node | ⬜ 未用 | 当前 routes=0；需要时给 peer 开 exit node 并加策略 |
| Site-to-Site | ⬜ 未用 | 两端 routing peer + 网络互指，替代逐台客户端 |
| Posture Checks | ⬜ 未用 | 版本/EDR 条件接进策略（社区版可用） |
| 外置 IdP（Authentik） | ✅ | 作为**额外**认证源接入，内嵌 Dex 保留未禁用；两种登录方式并存 |
| HA / 外部 signal、relay | ⬜ 未做 | 单实例；扩展时 management 多实例 + 外部 signal/relay |
| 观测 | ⬜ 未做 | `metricsPort: 9090` 已开，未接 Prometheus |

### 浏览器 RDP 的三条硬约束

1. **CSP**：dashboard 只自动把 auth/management 主机写进 `connect-src`（且削端口），
   relay 在独立子域 + 9443，必须用 `NETBIRD_CSP` 显式放行，否则浏览器静默拒绝拨号。
2. **wasm 版本**：默认版本由 dashboard 镜像决定，落后 server 会导致 CredSSP 阶段卡死；
   用 `NETBIRD_WASM_PATH` 钉到与 server 同代。
3. **凭据格式**：用户名**不要带 `@`**——弹窗会把 `user@domain` 拆成 NTLM 的 user/domain，
   微软账户因此认证失败；而 `MicrosoftAccount\upn` 又被 IronRDP 判为 mixed format。
   **微软账户登录的机器，用本地短名 `.\<SAM名>` + 微软账户密码即可**（短名是 Windows
   按邮箱前 5 个字符自动派生的，可能和你现在的邮箱对不上，用 `whoami` 查实际值），
   短名不含 `@`，不触发拆分。NLA 保持开启，不要为排障关掉。

### 多 WAN 双栈容灾与边界 L4 透传（2026-11 演进）

为避免单条静态 IPv4 宽带中断导致外部节点失联，同时保持控制面留在公司内网（断外网优先保障内网），边界与 VPS 入口按以下规则收敛：

1. **边界统一 `os-nginx` L4 Stream 透传（取代原 NAT 端口转发）**：
   - 监听 `0.0.0.0` + `[::]` 双栈，不做 TLS 终结、不开 `PROXY protocol`：
     - `10443/tcp` → 部署主机 Traefik `:443`（`proxy_timeout 3600s`，供管理面 + 外置 OIDC 回源，防火墙仅放行公网 VPS 节点 Alias）
     - `9443/tcp` → 部署主机 Relay `:9443`（`proxy_timeout 3600s`，WebSocket / 浏览器 RDP）
     - `9443/udp` → 部署主机 Relay `:9443`（`proxy_timeout 60s` 对齐 pf `udp.multiple`，QUIC 中继）
   - 关键约束：**`worker_processes` 必须为 `1`**（OPNsense `os-nginx` 模板不带 `reuseport`，多 worker 会打断 QUIC 四元组会话）；`worker_connections` 建议 `4096`；`error_log_level` 设 `warn`。
2. **公网 VPS Caddy 多路径自动故障转移**：
   - 管理面与外置 OIDC 均使用 Caddy `dynamic multi` + `dynamic a`（`refresh 30s` 自动跟踪备线动态 IPv6 DDNS）+ `lb_policy first` + `fail_duration 3m` + `dial_timeout 1.5s` + `tls_timeout 2s`，按「主线静态 v4 → 备线动态 v6 → 主线静态 v6」顺序秒级自动切换。
3. **多 WAN `reply-to` 与 PPPoE IPv6 MSS 避坑**：
   - 每个 WAN 口的入站放行规则（`10443/tcp`、`9443/tcp+udp`、`3478/udp`）**必须按单个 WAN 接口分别建规则**，不能把多个 WAN 勾在同一条多接口规则里——否则 OPNsense 不会自动附加 `reply-to`，非默认 WAN 线路的回包会按默认路由错误发出。
   - 若备线为 PPPoE（MTU `1492`）而默认路由在 `1500` 接口上，FreeBSD 回复 SYN-ACK 可能按 `1500` 宣告 MSS 导致 TLS ClientHello 撞上 8 字节黑洞；在 PPPoE 接口设置 **MSS `1480`**（自动生成 IPv4 `1440` / IPv6 `1420` 钳位）即可根治。
4. **STUN 双栈与外部冗余**：
   - 自建 STUN 复用边界防火墙本机 `os-turnserver`（`coturn` 双栈 `3478/udp`，免密 STUN Binding 与 NetBird 兼容，**不要开 `secure-stun`**；若同时启用 TURN，注意保护密钥并按需限制内网 peer 访问）；
   - `config.yaml` 中同时并列外部公共 STUN（`stun.miwifi.com:3478`、`stun.cloudflare.com:3478`），确保内网节点打洞与单线故障时 IPv4 P2P 仍可用。
5. **真实客户端 IP 还原（必配）**：
   - 经「公网 VPS Caddy → 边界 `os-nginx :10443` → 部署主机 Traefik」链路时，Traefik 追加的 `X-Forwarded-For` 右侧末位是边界防火墙内网 IP（如 `192.168.1.1`）；
   - `netbird-server` 从右向左剥离可信代理 IP，必须在 `config.yaml` 的 `server.reverseProxy` 同时配齐：
     - `trustedHTTPProxies`：包含 Traefik 所在 Docker 网段 **与边界防火墙内网 IP `/32`**；
     - `trustedPeers`：设为 Traefik 所在 Docker 网段（同时消除 `TrustedPeers contains 0.0.0.0/0` 告警）。
   - 配好后外部 peer 的真实公网 IP 与 GeoIP（国家/城市）立刻恢复准确。

### relay 可达性（跨 VLAN 的关键）

relay 必须有一个**所有 peer 都能到达的地址**。采用边界 `os-nginx` 双栈监听后，公网/内网两份解析统一指向边界的多 WAN 双栈域名（`relay.<域>` → 边界 `9443/tcp+udp`）：
- 外部 peer 走移动/电信任意可用 WAN IP；
- 内网任意 VLAN peer 访问同一 WAN IP 直接命中边界本机监听（`This Firewall:9443`，需在对应内网 VLAN 放行 `TCP/UDP 9443 → This Firewall`），**无需 NAT 反射**，延迟 <1ms 且 UDP 回包源地址严格一致。

```mermaid
flowchart LR
    ext["外部 peer<br/>家里 / 出差"] -- "9443 tcp/udp<br/>（多 WAN 双栈）" --> bfw
    lan["内网 peer<br/>任意 VLAN"] -- "同一域名 9443<br/>（直击 This Firewall）" --> bfw
    bfw["边界防火墙 os-nginx<br/>0.0.0.0 / [::]:9443<br/>L4 Stream 透传"] -- "LAN 直连" --> relay["relay 容器<br/>部署主机:9443"]
    relay -- "WireGuard 帧" --> tgt["目标 peer"]
```

> 不要改成「内网解析到部署主机私网 IP、公网解析到 WAN IP」：远端 peer 一旦拿到私网地址，就必须先有到
> routing peer 的隧道才能连 relay，而隧道的建立又可能依赖 relay —— 死锁。

### 运维备注

- **临时 peer**：浏览器 RDP 会话会建临时 peer + 临时策略，断开后 **10 分钟**自动删；
  从未连上过的临时 peer 不会进清理链表，只有**重启 `netbird-server`** 才会被
  `LoadInitialPeers` 收进去（启动后约 10 分钟批量删）。排查时先重启再观察，别手工删库。

## 公网访客入口的回退方案（当前不启用）

若 VPS 上的公网 proxy 入口要退役、改由部署主机本机对外暴露访客面：

1. override 给 proxy 加回 TCP passthrough 标签，`HostSNIRegexp` 收敛到
   `^.+\.netbird.your-domain.example$`（**不得**用上游的 `HostSNI(*)`，会接管共享
   traefik 上其他栈的 443 流量）；
2. proxy 开 `NB_PROXY_ACME_CERTIFICATES=true`（tls-alpn-01）或继续用静态证书；
3. 内网 DNS 把 `*.服务子域` 指到部署主机（split-horizon）；
4. 需要保真实客户端 IP 时再上 PROXY protocol v2（宿主 traefik 加 file provider
   的 serversTransport 片段 + `NB_PROXY_PROXY_PROTOCOL=true`）。

**当前不实施**：VPS 外置访客入口已满足需求，管理面 mapping 简洁。

## proxy 工作机制（Agent Network 数据面）

```mermaid
flowchart LR
    subgraph peers["Peers（WireGuard overlay）"]
        A["Agent 设备<br/>Claude Code / Codex<br/>（不带任何 API key）"]
        B["管理员浏览器"]
    end

    subgraph host["部署主机 · compose 项目 netbird"]
        P["<b>proxy 容器</b><br/>内嵌 userspace WG netstack :8443<br/>TLS 用泛域名证书（热加载）<br/><br/>① WG 源 IP → peer 身份+组<br/>② 解析模型/流式标记<br/>③ 路由+策略+配额+guardrail<br/>④ 剥离客户端认证头，注入 provider key<br/>⑤ 转发 → 响应计量 → 回写"]
        S["<b>netbird-server</b><br/>management+signal<br/>providers/policies/limits/usage"]
        D["<b>dashboard</b>（管理 UI）"]
        T["宿主 traefik :443<br/>（proxy 不经过它）"]
    end

    L["上游 LLM（公网）<br/>OpenAI / Anthropic / 网关<br/>key 只存服务端"]

    A -- "WG 隧道内 HTTPS<br/>xxx.example.com" --> P
    P -- "注入 key 后转发" --> L
    P <-. "身份/策略查询 + 用量回写<br/>内网 :80" .-> S
    S -. "控制面下发" .-> P
    B -- "443 管理" --> T
    T --> D
    T --> S
```

要点：**agent 流量全程在 WireGuard 隧道内，不经过 traefik 或任何公网入口**；
身份来自 WG peer 映射（隧道即凭证），endpoint 仅 overlay 内可达；
provider key 只存服务端，客户端永远拿不到（keyless）。
draw.io 可编辑源文件（脱敏版）：[docs/proxy-architecture.drawio](docs/proxy-architecture.drawio)。

## 升级与回滚 Runbook

> ⚠️ **不可逆数据库迁移警告**：升级跨越 `v0.83.0`（PR #8426 拆分 `peer_connections` / `management_instances` 表并回填）与 `v0.84.0`（PR #8541 新增 `hardware_uuid` 列）等版本时，**只切回旧镜像 digest 无法干净回滚**，必须同步还原升级前的 PostgreSQL 备份。

### 受控升级步骤（严禁在未停自动 sync / 未备份前直接跑 `pin_mode=latest`）

1. **暂停 Arcane 自动 GitOps Sync**：防止 `@every 500m` 周期在维护窗口外自动拉起重建或部署。
2. **记录升级前基线并做冷一致性备份（部署主机执行，备份落盘在 PG 容器与数据卷之外）**：

   ```bash
   BACKUP_DIR="/opt/backups/netbird-$(date +%F-%H%M)"
   mkdir -p "$BACKUP_DIR" && chmod 700 "$BACKUP_DIR"

   # 记录升级前 4 个镜像 digest 与 compose 状态
   docker inspect --format '{{.Name}} {{.Config.Image}} {{.Image}}' \
     netbird-server netbird-dashboard netbird-proxy netbird-relay > "$BACKUP_DIR/images.txt"

   # 备份命名卷内真实 config.yaml（含不可轮换的 store.encryptionKey、secrets 与四库 DSN）
   docker run --rm -v netbird_netbird_config:/cfg:ro -v "$BACKUP_DIR":/out alpine \
     cp /cfg/config.yaml /out/config.yaml && chmod 600 "$BACKUP_DIR/config.yaml"

   # 停止 netbird-server 写入，避免 pg_dumpall 跨三库（netbird / netbird_events / netbird_auth）快照不一致
   docker stop netbird-server
   docker exec netbird-pg pg_dumpall -U netbird > "$BACKUP_DIR/pg-all.sql"
   chmod 600 "$BACKUP_DIR/pg-all.sql"
   test -s "$BACKUP_DIR/pg-all.sql" && grep -q "CREATE DATABASE netbird_auth" "$BACKUP_DIR/pg-all.sql"
   # （推荐）用临时 postgres:16-alpine 容器抽验 pg-all.sql 可无错导入
   ```

3. **触发受控版本同步（锁死目标版本，避免备份窗口内上游发新版混入未审核迁移）**：

   ```bash
   # 仅合并结构变更（不升级镜像与 WASM）：
   gh workflow run sync-netbird.yml --ref main -f pin_mode=keep

   # 受控升级到已审核版本（注意：server/proxy/relay tag 无前导 v，dashboard tag 带前导 v）：
   gh workflow run sync-netbird.yml --ref main \
     -f pin_mode=latest \
     -f target_server_version=0.84.0 \
     -f target_dashboard_version=v2.100.0
   ```

4. **审核生成的 `docker-compose.yaml` diff**，确认 4 个 `@sha256:` digest 与 `NETBIRD_WASM_PATH` 符合预期。
5. **在 Arcane UI 手动点 Sync 部署并核验**：
   - `docker logs netbird-server`：确认迁移成功（无 `cipher: message authentication failed` / SQL 报错）；
   - Dashboard 验证：Peers 在线状态、外置 Authentik 登录、Agent Network 调用与 Access Log `REASON` 列、浏览器 RDP/VNC 拨号。
6. **核验无误后再恢复 Arcane 自动 GitOps Sync**。

### 回滚步骤

1. **先暂停 Arcane 自动 GitOps Sync**（否则自动 sync 会把新版 `docker-compose.yaml` 再次推回）。
2. **停止 `netbird-server`（及按需停止 `proxy`）**，切断数据库写入。
3. **恢复升级前 PostgreSQL 备份**（在 `netbird-pg` 清空/重建三库后导入 `$BACKUP_DIR/pg-all.sql`，确保角色与 `netbird` / `netbird_events` / `netbird_auth` 一致）并确认 `netbird_netbird_config` 卷内 `config.yaml` 与升级前一致。
4. **回退 `netbird` 分支 `docker-compose.yaml`**（`git revert` 对应 sync commit 或在 Arcane 切回旧版部署历史）后手动点 Sync 重建。
5. **验证恢复正常后再恢复 Arcane 自动 GitOps Sync**。

- 关闭 Agent Network：`docker-compose.portainer.yaml` 删掉
  `NETBIRD_AGENT_NETWORK_ENABLED` 与 proxy 定制，跑 `pin_mode=keep` 合并后重建（数据在 `netbird_*` 卷里，随时可加回）。
