#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
把环境变量 NODE_LINK 转换成 sing-box 配置 config.json

NODE_LINK 支持：
  - 多个链接：换行 / 逗号 / 分号 / 空格 / | 分隔均可（一个 Secret 里放多行节点）
  - 多种协议：ss / vmess / vless / trojan / hysteria2(hy2) / hysteria / tuic / anytls / socks5 / http(s)
  - 多节点时生成 urltest 自动选择延迟最低的节点，单节点直接用该节点

用法：python3 scripts/build_proxy.py   （读取 NODE_LINK，写 ./config.json）
"""
import base64
import json
import os
import re
import sys
from urllib.parse import urlparse, parse_qs, unquote

SUPPORTED = "ss / vmess / vless / trojan / hysteria2(hy2) / hysteria / tuic / anytls / socks5 / http(s)"


def b64d(s: str) -> str:
    s = s.strip().replace("-", "+").replace("_", "/")
    s += "=" * (-len(s) % 4)
    return base64.b64decode(s).decode("utf-8", "ignore")


def qs(u) -> dict:
    return {k: v[0] for k, v in parse_qs(u.query, keep_blank_values=True).items()}


def truthy(v) -> bool:
    return str(v or "").strip().lower() in ("1", "true", "yes", "on")


def split_hostport(hp: str):
    hp = hp.strip().rstrip("/")
    if hp.startswith("["):  # IPv6 [::1]:443
        host, _, rest = hp[1:].partition("]")
        port = rest.lstrip(":")
        return host, int(port or 443)
    if hp.count(":") == 1:
        host, port = hp.rsplit(":", 1)
        return host, int(port)
    return hp, 443


def tls_block(q: dict, host: str, default_sni: str = "", alpn: str = "", utls: bool = False) -> dict:
    sni = q.get("sni") or q.get("peer") or q.get("host") or default_sni or host
    tls = {
        "enabled": True,
        "server_name": sni,
        "insecure": truthy(q.get("insecure") or q.get("allowInsecure") or q.get("allow_insecure")),
    }
    if alpn:
        tls["alpn"] = [a for a in alpn.split(",") if a]
    if utls:
        fp = (q.get("fp") or q.get("fingerprint") or "chrome").lower()
        if fp not in ("chrome", "firefox", "safari", "ios", "android", "edge", "360", "qq", "random"):
            fp = "chrome"
        tls["utls"] = {"enabled": True, "fingerprint": fp}
    return tls


def transport_from(q: dict, net: str = "", host: str = ""):
    net = (net or q.get("type") or "tcp").lower()
    if net in ("ws", "websocket"):
        t = {"type": "ws", "path": q.get("path") or "/"}
        h = q.get("host") or q.get("peer") or ""
        if h:
            t["headers"] = {"Host": h}
        return t
    if net == "grpc":
        return {"type": "grpc", "service_name": q.get("serviceName") or q.get("service_name") or q.get("path") or ""}
    if net in ("httpupgrade", "http-upgrade"):
        t = {"type": "httpupgrade", "path": q.get("path") or "/"}
        h = q.get("host") or q.get("peer") or ""
        if h:
            t["headers"] = {"Host": h}
        return t
    if net in ("http", "h2"):
        t = {"type": "http", "path": q.get("path") or "/"}
        h = q.get("host") or host
        if h:
            t["host"] = [h]
        return t
    if net in ("tcp", "raw", "none", ""):
        if (q.get("headerType") or "").lower() == "http":
            t = {"type": "http", "path": q.get("path") or "/"}
            h = q.get("host")
            if h:
                t["host"] = [h]
            return t
        return None
    return None


# ---------------- 各协议解析 ----------------
def parse_ss(link: str) -> dict:
    body = link[len("ss://"):]
    if "#" in body:
        body, frag = body.split("#", 1)
    if "?" in body:
        body, query = body.split("?", 1)
    else:
        query = ""
    q = {k: v[0] for k, v in parse_qs(query, keep_blank_values=True).items()}
    body = body.strip().rstrip("/")
    if "@" in body:
        userinfo, hostport = body.rsplit("@", 1)
        if ":" not in userinfo:
            userinfo = b64d(unquote(userinfo))
        method, password = userinfo.split(":", 1)
    else:
        dec = b64d(unquote(body))
        userinfo, hostport = dec.rsplit("@", 1)
        method, password = userinfo.split(":", 1)
    host, port = split_hostport(hostport)
    out = {"type": "shadowsocks", "server": host, "server_port": port,
           "method": method.strip(), "password": password}
    plugin = q.get("plugin") or ""
    if plugin:
        p = unquote(plugin)
        if p.startswith("obfs-local") or p.startswith("simple-obfs"):
            opts = dict(kv.split("=", 1) for kv in p.split(";")[1:] if "=" in kv)
            out["plugin"] = "obfs-local"
            out["plugin_opts"] = f"obfs={opts.get('obfs', 'http')};obfs-host={opts.get('obfs-host', 'www.bing.com')}"
        elif p.startswith("v2ray-plugin"):
            out["plugin"] = "v2ray-plugin"
            out["plugin_opts"] = p[len("v2ray-plugin"):].lstrip(";")
    return out


def parse_vmess(link: str) -> dict:
    raw = link[len("vmess://"):].split("#", 1)[0]
    v = json.loads(b64d(raw))
    host = str(v.get("add") or v.get("host") or "")
    port = int(v.get("port") or 443)
    out = {
        "type": "vmess",
        "server": host,
        "server_port": port,
        "uuid": str(v.get("id") or ""),
        "security": str(v.get("scy") or v.get("security") or "auto"),
        "alter_id": int(v.get("aid") or 0),
    }
    net = str(v.get("net") or "tcp")
    q = {
        "sni": str(v.get("sni") or ""),
        "host": str(v.get("host") or ""),
        "path": str(v.get("path") or ""),
        "serviceName": str(v.get("path") or ""),
        "headerType": str(v.get("type") or ""),
    }
    if str(v.get("tls") or "").lower() in ("tls", "true", "1"):
        out["tls"] = tls_block(q, host)
    tr = transport_from(q, net, host)
    if tr:
        out["transport"] = tr
    return out


def parse_vless(link: str) -> dict:
    u = urlparse(link)
    q = qs(u)
    host, port = u.hostname or "", int(u.port or 443)
    out = {"type": "vless", "server": host, "server_port": port, "uuid": unquote(u.username or "")}
    flow = q.get("flow") or ""
    if flow:
        out["flow"] = flow
    security = (q.get("security") or "none").lower()
    if security in ("tls", "reality", "xtls"):
        tls = tls_block(q, host, utls=True)
        if security == "reality":
            tls["reality"] = {"enabled": True, "public_key": q.get("pbk", ""), "short_id": q.get("sid", "")}
        out["tls"] = tls
    tr = transport_from(q, q.get("type") or "tcp", host)
    if tr:
        out["transport"] = tr
    return out


def parse_trojan(link: str) -> dict:
    u = urlparse(link)
    q = qs(u)
    host, port = u.hostname or "", int(u.port or 443)
    pwd = unquote(u.username or "") or unquote(u.password or "")
    out = {"type": "trojan", "server": host, "server_port": port, "password": pwd}
    out["tls"] = tls_block(q, host, utls=bool(q.get("fp")))
    tr = transport_from(q, q.get("type") or "tcp", host)
    if tr:
        out["transport"] = tr
    return out


def parse_hysteria2(link: str) -> dict:
    u = urlparse(link)
    q = qs(u)
    host, port = u.hostname or "", int(u.port or 443)
    pwd = unquote(u.username or "")
    if u.password:
        pwd = f"{pwd}:{unquote(u.password)}" if pwd else unquote(u.password)
    out = {"type": "hysteria2", "server": host, "server_port": port, "password": pwd}
    if q.get("obfs"):
        out["obfs"] = {"type": q["obfs"], "password": q.get("obfs-password") or q.get("obfs_password") or ""}
    out["tls"] = tls_block(q, host, alpn=q.get("alpn") or "h3")
    return out


def parse_hysteria(link: str) -> dict:
    u = urlparse(link)
    q = qs(u)
    host, port = u.hostname or "", int(u.port or 443)
    out = {
        "type": "hysteria",
        "server": host,
        "server_port": port,
        "auth_str": q.get("auth") or unquote(u.username or ""),
        "up_mbps": int(q.get("upmbps") or q.get("up") or 50),
        "down_mbps": int(q.get("downmbps") or q.get("down") or 100),
    }
    if q.get("obfs"):
        out["obfs"] = q["obfs"]
    out["tls"] = tls_block(q, host, alpn=q.get("alpn") or "hysteria")
    return out


def parse_tuic(link: str) -> dict:
    u = urlparse(link)
    q = qs(u)
    host, port = u.hostname or "", int(u.port or 443)
    out = {
        "type": "tuic",
        "server": host,
        "server_port": port,
        "uuid": unquote(u.username or ""),
        "password": unquote(u.password or ""),
        "congestion_control": q.get("congestion_control") or "bbr",
        "udp_relay_mode": q.get("udp_relay_mode") or "native",
    }
    out["tls"] = tls_block(q, host, alpn=q.get("alpn") or "h3")
    return out


def parse_anytls(link: str) -> dict:
    u = urlparse(link)
    q = qs(u)
    host, port = u.hostname or "", int(u.port or 443)
    pwd = unquote(u.username or "") or unquote(u.password or "")
    out = {"type": "anytls", "server": host, "server_port": port, "password": pwd}
    out["tls"] = tls_block(q, host)
    return out


def parse_socks(link: str) -> dict:
    u = urlparse(link)
    host, port = u.hostname or "", int(u.port or 1080)
    out = {"type": "socks", "server": host, "server_port": port, "version": "5"}
    if u.username:
        out["username"] = unquote(u.username)
    if u.password:
        out["password"] = unquote(u.password)
    return out


def parse_http(link: str) -> dict:
    u = urlparse(link)
    q = qs(u)
    host, port = u.hostname or "", int(u.port or (443 if u.scheme == "https" else 80))
    out = {"type": "http", "server": host, "server_port": port}
    if u.username:
        out["username"] = unquote(u.username)
    if u.password:
        out["password"] = unquote(u.password)
    if u.scheme == "https":
        out["tls"] = tls_block(q, host)
    return out


PARSERS = {
    "ss": parse_ss,
    "vmess": parse_vmess,
    "vless": parse_vless,
    "trojan": parse_trojan,
    "hysteria2": parse_hysteria2,
    "hy2": parse_hysteria2,
    "hysteria": parse_hysteria,
    "tuic": parse_tuic,
    "anytls": parse_anytls,
    "socks5": parse_socks,
    "socks": parse_socks,
    "http": parse_http,
    "https": parse_http,
}


def split_links(raw: str):
    """支持多行、逗号、分号、空格、| 分隔；忽略空行和 # 注释。"""
    text = raw.replace("\r", "\n")
    for sep in (",", ";", "|", " ", "\t"):
        text = text.replace(sep, "\n")
    links = []
    for line in text.split("\n"):
        line = line.strip()
        if not line or line.startswith("#") or "://" not in line:
            continue
        links.append(line)
    return links


def build_config(links):
    nodes = []
    for idx, link in enumerate(links, 1):
        scheme = link.split("://", 1)[0].lower()
        parser = PARSERS.get(scheme)
        if not parser:
            print(f"[WARN] 第 {idx} 条协议 {scheme} 不支持，已跳过（支持: {SUPPORTED}）")
            continue
        try:
            node = parser(link)
            if not node.get("server") or not node.get("server_port"):
                raise ValueError("缺少 server / port")
            name = ""
            if "#" in link and scheme not in ("vmess",):
                name = unquote(link.split("#", 1)[1])[:24]
            tag = f"node-{idx}-{scheme}"
            if name:
                tag = f"node-{idx}-{re.sub(r'[^0-9A-Za-z_-]', '', name)[:16] or scheme}"
            node["tag"] = tag
            nodes.append(node)
            print(f"[INFO] 节点 {idx}: {tag}  {node['type']}  {node['server']}:{node['server_port']}")
        except Exception as e:
            print(f"[WARN] 第 {idx} 条解析失败（{scheme}）: {type(e).__name__}: {e}")
            continue

    if not nodes:
        raise SystemExit(f"[ERROR] 没有解析到任何可用节点（支持: {SUPPORTED}）")

    outbounds = list(nodes)
    route = None
    if len(nodes) > 1:
        tags = [n["tag"] for n in nodes]
        outbounds.append({
            "type": "urltest",
            "tag": "auto",
            "outbounds": tags,
            "url": "https://www.gstatic.com/generate_204",
            "interval": "3m",
            "tolerance": 80,
        })
        route = {"final": "auto"}

    listen_port = int(os.environ.get("LISTEN_PORT", "1081"))
    cfg = {
        "log": {"level": "warn"},
        "inbounds": [{"type": "http", "listen": "127.0.0.1", "listen_port": listen_port}],
        "outbounds": outbounds,
    }
    if route:
        cfg["route"] = route
    return cfg, nodes


def main():
    raw = os.environ.get("NODE_LINK", "").strip()
    if not raw:
        print("[INFO] NODE_LINK 为空，跳过")
        return 0
    links = split_links(raw)
    if not links:
        print("[ERROR] NODE_LINK 中没有识别到链接")
        return 1
    print(f"[INFO] 共识别到 {len(links)} 条节点链接")
    cfg, nodes = build_config(links)
    with open("config.json", "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
    print(f"[INFO] config.json 已生成（本地 HTTP 代理 127.0.0.1:{os.environ.get('LISTEN_PORT', '1081')}）：{len(nodes)} 个节点"
          + ("（多节点，urltest 自动选择最低延迟）" if len(nodes) > 1 else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
