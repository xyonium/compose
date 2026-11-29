#!/usr/bin/env python3
"""bootstrap-config.py — 把分支的 config.yaml 模板变成可部署的真实配置（仅首次 bootstrap 用）。

⚠️ 注意：本脚本仅用于**首次空环境部署 / 灾备重建**；不会修改存量生产命名卷中的 config.yaml。
⚠️ 默认存储后端变更（2026-11）：默认生成 PostgreSQL 16 四库配置（对齐 netbird-pg），
   不再默认生成 SQLite；如需回退 SQLite 需显式加 `--sqlite`。

用法（在部署主机上）：
    # 推荐通过环境变量传 PG 密码（不进 shell 历史与进程列表），或留空由脚本随机生成 32 位密码：
    NB_PG_PASSWORD='...' python3 bootstrap-config.py <真实域名> config.yaml config.yaml [trusted subnet] [edge proxy CIDR]

    # 或经 stdin 传入 PG 密码：
    printf '%s\n' "$NB_PG_PASSWORD" | python3 bootstrap-config.py --pg-password-stdin <真实域名> config.yaml config.yaml ...

    # 例：
    python3 bootstrap-config.py vpn.company.example config.yaml config.yaml \
      "$(docker network inspect reverse-proxy -f '{{(index .IPAM.Config 0).Subnet}}')" \
      192.168.1.1/32

    # 显式使用嵌入式 SQLite（不推荐生产多 peer 规模）：
    python3 bootstrap-config.py --sqlite vpn.company.example config.yaml config.yaml ...

做的事（全部幂等断言，模板变了会报错而不是静默产坏文件；输出文件原子写入并设为 0600）：
  1. 模板中的占位域名 netbird.your-domain.example → 真实域名（分支模板已脱敏）
  2. 3 个 __GENERATE_AT_DEPLOY__ → 随机密钥（authSecret 去 base64 尾 =，与上游一致；
     其余两个保留 =；⚠️ store.encryptionKey 一旦落库永远不可轮换）
  3. trustedHTTPProxies 死值 172.30.0.10/32 → 反代实际源地址段（给了参数才换，同时写入
     trustedPeers 消除 0.0.0.0/0 告警；若给了 edge proxy CIDR 一并追加到 trustedHTTPProxies）
  4. 存储后端（默认 PostgreSQL 16；传 --sqlite 保留模板 SQLite）：
     把 server.store 切换为 postgres（dbname=netbird），并追加 activityStore（netbird_events）、
     authStore（netbird_auth）、accessLogStore（netbird）三段配置（host=netbird-pg:5432,
     user=netbird, sslmode=disable）
  5. 追加外部 STUN/relay 配置（STUN 走边界双栈 3478 + 外部公共 STUN 冗余，relay 走
     rels://relay.<域名>:9443）。relays.secret 自动等于 authSecret，与 relay 容器的
     NB_AUTH_SECRET（项目 env NB_RELAY_AUTH_SECRET）三者同值。

仅用标准库（部署主机可能没有 PyYAML）。
"""
import argparse
import base64
import os
import re
import secrets
import string
import sys
import tempfile

TEMPLATE_DOMAIN = "netbird.your-domain.example"
PG_ALPHABET = string.ascii_letters + string.digits


def b64(strip_padding=False):
    v = base64.b64encode(secrets.token_bytes(32)).decode()
    return v.rstrip("=") if strip_padding else v


def gen_pg_password(length=32):
    return "".join(secrets.choice(PG_ALPHABET) for _ in range(length))


def validate_pg_password(pwd):
    if not pwd:
        sys.exit("错误：PostgreSQL 密码不能为空。")
    if any(ch.isspace() or ch in ("'", '"', "\\") for ch in pwd):
        sys.exit("错误：PostgreSQL 密码不得包含空白字符、引号或反斜杠（避免 libpq DSN / YAML 解析歧义）。")
    return pwd


def atomic_write_secret(path, content):
    dst_dir = os.path.dirname(os.path.abspath(path)) or "."
    fd, tmp_path = tempfile.mkstemp(prefix=".config.yaml.", dir=dst_dir)
    try:
        os.chmod(tmp_path, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, path)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def build_parser():
    p = argparse.ArgumentParser(
        description="将脱敏的 config.yaml 模板生成可部署配置（默认 PostgreSQL 16，原子写入 0600）。",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("domain", help="真实管理面域名（如 vpn.company.example）")
    p.add_argument("src", help="输入模板路径（如 config.yaml）")
    p.add_argument("dst", help="输出配置路径（支持与 src 同路径原地原子替换）")
    p.add_argument("trusted", nargs="?", default=None, help="Traefik 所在 Docker 网段 CIDR（如 172.18.0.0/16）")
    p.add_argument("edge_proxy", nargs="?", default=None, help="边界防火墙 L4 透传内网源 IP CIDR（如 192.168.1.1/32）")
    p.add_argument(
        "--pg-password-stdin",
        action="store_true",
        help="从标准输入读取一行作为 PostgreSQL 密码（优先级高于 NB_PG_PASSWORD 环境变量）",
    )
    p.add_argument(
        "--sqlite",
        action="store_true",
        help="显式保留嵌入式 SQLite 后端（默认使用 PostgreSQL 16 四库配置）",
    )
    return p


def resolve_pg_password(args):
    if args.sqlite:
        if args.pg_password_stdin:
            sys.exit("错误：--sqlite 与 --pg-password-stdin 互斥。")
        if os.environ.get("NB_PG_PASSWORD"):
            print("提示：已指定 --sqlite，忽略环境变量 NB_PG_PASSWORD。", file=sys.stderr)
        return None, False

    if args.pg_password_stdin:
        raw = sys.stdin.readline()
        if not raw:
            sys.exit("错误：--pg-password-stdin 未读取到输入。")
        return validate_pg_password(raw.rstrip("\r\n")), False

    env_pwd = os.environ.get("NB_PG_PASSWORD")
    if env_pwd is not None:
        return validate_pg_password(env_pwd), False

    return gen_pg_password(32), True


def main():
    parser = build_parser()
    args = parser.parse_args()

    domain, src, dst = args.domain, args.src, args.dst
    if not re.fullmatch(r"[A-Za-z0-9.-]+", domain) or "." not in domain:
        sys.exit(f"错误：域名 {domain!r} 不像合法主机名")
    trusted = args.trusted
    edge_proxy = args.edge_proxy

    pg_password, pg_generated = resolve_pg_password(args)

    with open(src, "r", encoding="utf-8") as f:
        t = f.read()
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

    # 4. 存储后端（默认 PostgreSQL 16 四库；--sqlite 保持模板默认）
    assert "store:" in t, "模板缺少 store: 块——上游模板结构变了，追加层级需人工核对"
    if not t.endswith("\n"):
        t += "\n"

    if not args.sqlite:
        def pg_dsn(dbname):
            return f"host=netbird-pg port=5432 user=netbird password={pg_password} dbname={dbname} sslmode=disable"

        t, ns = re.subn(
            r'(?m)^(  store:\n    )engine: "sqlite"$',
            rf'\1engine: "postgres"\n    dsn: "{pg_dsn("netbird")}"',
            t,
            count=1,
        )
        assert ns == 1, '模板 store.engine: "sqlite" 未命中——上游模板结构变了，需人工核对'

        t += f"""
  activityStore:
    engine: "postgres"
    dsn: "{pg_dsn("netbird_events")}"

  authStore:
    engine: "postgres"
    dsn: "{pg_dsn("netbird_auth")}"

  accessLogStore:
    engine: "postgres"
    dsn: "{pg_dsn("netbird")}"
"""

    # 5. 外部 STUN/relay（STUN 走边界双栈 3478 + 公共 STUN 冗余，relay 走 9443）
    #    注：v0.84.0 起上游默认 supportedSyncMessageVersions 已翻转为 1（ComponentNetworkMap），
    #    老客户端会自动协商降级；极端情况如需强制全量回退 Base(0)，可在此追加
    #    `supportedSyncMessageVersions: 0`。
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

    atomic_write_secret(dst, t)

    backend_desc = "SQLite（显式 --sqlite）" if args.sqlite else "PostgreSQL 16（netbird / netbird_events / netbird_auth + accessLogStore）"
    print(f"OK: {dst}（权限 0600，原子写入）")
    print(f"已填入：域名 {domain}（{nd} 处）+ 3 个随机密钥 + 外部 STUN/relay + 存储后端：{backend_desc}")
    print("（relays.secret == authSecret，请与部署平台项目 env 的 NB_RELAY_AUTH_SECRET 保持同值）。")
    if not args.sqlite:
        if pg_generated:
            print(f"已随机生成 NB_PG_PASSWORD（请同步写入部署平台项目 env，勿遗失）：{pg_password}")
        else:
            print("已使用外部传入的 NB_PG_PASSWORD 写入四段 PG DSN（请确认与部署平台项目 env 一致）。")
        print("首次部署记得在 netbird-pg 中以 netbird 用户创建 netbird_events 与 netbird_auth 两库。")
    print("⚠️ 警告：server.store.encryptionKey 一旦有数据永远不可轮换，请妥善备份 config.yaml。")
    if trusted:
        proxies = [trusted] + ([edge_proxy] if edge_proxy else [])
        print(f"trustedHTTPProxies → {proxies} | trustedPeers → [{trusted}]")
    else:
        print("注意：未给 trusted 子网参数，trustedHTTPProxies 仍是死值（功能可用，"
              "审计日志里客户端地址会是转发地址）。")


if __name__ == "__main__":
    main()
