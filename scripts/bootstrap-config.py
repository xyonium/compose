#!/usr/bin/env python3
"""bootstrap-config.py — 把分支的 config.yaml 模板变成可部署的真实配置。

用法（在部署主机上）：
    python3 bootstrap-config.py <真实域名> config.yaml config.yaml [trusted subnet] [edge proxy CIDR]
    例：
    python3 bootstrap-config.py vpn.company.example config.yaml config.yaml \
      "$(docker network inspect reverse-proxy -f '{{(index .IPAM.Config 0).Subnet}}')" \
      192.168.1.1/32
    # trusted subnet 例：172.18.0.0/16（docker network inspect reverse-proxy 查）
    # edge proxy CIDR 例：192.168.1.1/32（边界防火墙 L4 透传的内网源 IP，可选；
    #   填入后与 trusted subnet 共同写入 trustedHTTPProxies，使经公网反代 + 边界
    #   透传进来的外部 peer 能还原真实公网 IP 与 GeoIP）

做的事（全部幂等断言，模板变了会报错而不是静默产坏文件）：
  1. 模板中的占位域名 netbird.your-domain.example → 真实域名（分支上的模板已脱敏，
     站务平台与风控审计时仓库里不留真实域名）
  2. 3 个 __GENERATE_AT_DEPLOY__ → 随机密钥（authSecret 去 base64 尾 =，与上游脚本一致；
     其余两个保留 =）
  3. trustedHTTPProxies 死值 172.30.0.10/32 → 反代实际源地址段（给了参数才换，同时写入
     trustedPeers 消除 0.0.0.0/0 告警；若给了 edge proxy CIDR 一并追加到 trustedHTTPProxies）
  4. 追加外部 STUN/relay 配置（STUN 走边界双栈 3478 + 外部公共 STUN 冗余，relay 走
     rels://relay.<域名>:9443；server: 块层级由缩进保证：模板最后一个块是 store:，
     文件尾以 2 空格缩进追加即落在 server: 下）。relays.secret 自动等于 authSecret，
     与 relay 容器的 NB_AUTH_SECRET（项目 env NB_RELAY_AUTH_SECRET）三者同值。

仅用标准库（部署主机可能没有 PyYAML）。
"""
import base64
import re
import secrets
import sys

TEMPLATE_DOMAIN = "netbird.your-domain.example"


def b64(strip_padding=False):
    v = base64.b64encode(secrets.token_bytes(32)).decode()
    return v.rstrip("=") if strip_padding else v


def main():
    if len(sys.argv) < 4:
        sys.exit(__doc__)
    domain, src, dst = sys.argv[1], sys.argv[2], sys.argv[3]
    if not re.fullmatch(r"[A-Za-z0-9.-]+", domain) or "." not in domain:
        sys.exit(f"错误：域名 {domain!r} 不像合法主机名")
    trusted = sys.argv[4] if len(sys.argv) > 4 else None
    edge_proxy = sys.argv[5] if len(sys.argv) > 5 else None

    t = open(src).read()
    if "__GENERATE_AT_DEPLOY__" not in t:
        sys.exit("错误：模板里没有占位符——这是已处理过的文件？为避免覆盖密钥，退出。")

    # 1. 占位域名 → 真实域名
    t, nd = re.subn(re.escape(TEMPLATE_DOMAIN), domain, t)
    assert nd >= 3, f"模板中 {TEMPLATE_DOMAIN} 应出现至少 3 次，实际 {nd}——上游模板结构变了，需人工核对"

    # 2. 3 个随机密钥
    relay_secret = b64(strip_padding=True)  # relay 共享密钥（上游脚本对它去尾 =）
    t, n1 = re.subn(r'(?<=authSecret: )"[^"]*"', f'"{relay_secret}"', t, count=1)
    t, n2 = re.subn(r'(?<=sessionCookieEncryptionKey: )"[^"]*"', f'"{b64()}"', t, count=1)
    t, n3 = re.subn(r'(?<=encryptionKey: )"[^"]*"', f'"{b64()}"', t, count=1)
    assert n1 == n2 == n3 == 1, "模板 3 个密钥字段未全部命中——上游模板结构变了，需人工核对"

    # 3. trustedHTTPProxies 死值替换 + trustedPeers 补齐（可选）
    if trusted:
        repl = f'"{trusted}"'
        if edge_proxy:
            repl += f'\n      - "{edge_proxy}"'
        repl += f'\n    trustedPeers:\n      - "{trusted}"'
        t, n = re.subn(r'"172\.30\.0\.10/32"', repl, t, count=1)
        assert n == 1, "trustedHTTPProxies 死值 172.30.0.10/32 未命中"

    # 4. 外部 STUN/relay（STUN 走边界双栈 3478 + 公共 STUN 冗余，relay 走 9443）
    #    （曾在此注入 supportedSyncMessageVersions: 0 兼容 v0.77.x 旧客户端；该值与
    #    上游缺省（Base=0，服务端展开 NetworkMap）完全等价，客户端已全线 0.81.4+，
    #    于 2026-11 撤出。若将来要启用 components envelope 格式，改为注入 1。）
    assert "store:" in t, "模板缺少 store: 块——上游模板结构变了，追加层级需人工核对"
    if not t.endswith("\n"):
        t += "\n"
    t += f"""
  stuns:
    - uri: "stun:relay.{domain}:3478"
      proto: "udp"
    - uri: "stun:stun.miwifi.com:3478"
      proto: "udp"
    - uri: "stun:stun.cloudflare.com:3478"
      proto: "udp"
  relays:
    addresses:
      - "rels://relay.{domain}:9443"
    secret: "{relay_secret}"
    credentialsTTL: "24h"
"""
    open(dst, "w").write(t)
    print(f"OK: {dst}")
    print(f"已填入：域名 {domain}（{nd} 处）+ 3 个随机密钥 + 外部 STUN/relay")
    print("（relays.secret == authSecret，与项目 env 的 NB_RELAY_AUTH_SECRET 同值）。")
    if trusted:
        proxies = [trusted] + ([edge_proxy] if edge_proxy else [])
        print(f"trustedHTTPProxies → {proxies} | trustedPeers → [{trusted}]")
    else:
        print("注意：未给 trusted 子网参数，trustedHTTPProxies 仍是死值（功能可用，"
              "审计日志里客户端地址会是转发地址）。")


if __name__ == "__main__":
    main()
