#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
把环境变量 NODE_LINK 里的节点链接解析成 sing-box 配置（Windows/Linux 通用）。

支持（与 eooce/Auto-Renew-Bothosting 的 NODE_LINK 协议列表对齐）：
  vless://（tcp/ws/grpc/httpupgrade + tls/reality）、vmess://（base64 JSON）、
  trojan://、hysteria2:// / hy2://、tuic://、anytls://、socks5:// / socks://、ss://（SIP002）
支持多条链接（换行或逗号分隔）；单节点直连，多节点用 urltest 自动选优。

输出：本地入站 127.0.0.1:${LISTEN_PORT:-1080}（socks5）+ 127.0.0.1:${LISTEN_PORT+1}（http）
"""
import base64
import json
import os
import re
import socket
import ssl
import sys
from urllib.parse import urlparse, parse_qs, unquote

LISTEN_PORT = int(os.environ.get("LISTEN_PORT") or 1080)
OUT_FILE = os.environ.get("OUT_FILE") or "config.json"
CHROME_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
             "Chrome/131.0.0.0 Safari/537.36")


def strip_q(path):
    """ws/httpupgrade 路径去掉 ?ed=2560 之类的查询串（sing-box 不支持 early data，带查询串易被 CDN 判 404）。"""
    if not path:
        return "/"
    return path.split("?", 1)[0] or "/"


def info(msg):
    print(f"[INFO] {msg}", flush=True)


def b64d(s):
    s = s.strip().replace("-", "+").replace("_", "/")
    s += "=" * (-len(s) % 4)
    return base64.b64decode(s).decode("utf-8", "replace")


def truthy(v):
    return str(v).strip().lower() in ("1", "true", "yes", "on")


def qget(q, *keys, default=None):
    for k in keys:
        if k in q and q[k]:
            return q[k][0]
    return default


def tls_obj(q, default_sni=None, insecure_default=False):
    tls = {
        "enabled": True,
        "insecure": truthy(qget(q, "insecure", "allowInsecure", "skip-cert-verify", default="0")) or insecure_default,
    }
    sni = qget(q, "sni", "peer", "servername") or default_sni
    if sni:
        tls["server_name"] = sni
    alpn = qget(q, "alpn")
    if alpn:
        tls["alpn"] = [a.strip() for a in alpn.split(",") if a.strip()]
    fp = qget(q, "fp", "fingerprint")
    if fp:
        tls["utls"] = {"enabled": True, "fingerprint": fp}
    return tls


def parse_uri(link, idx):
    """返回 (outbound_dict, 节点名) 或 None"""
    link = link.strip()
    if not link:
        return None
    tag = f"node-{idx}"

    # ---------------- hysteria2 ----------------
    if link.startswith("hysteria2://") or link.startswith("hy2://"):
        u = urlparse(re.sub(r"^hy2://", "hysteria2://", link))
        q = parse_qs(u.query)
        auth = unquote(u.username or "")
        if u.password:
            auth = f"{auth}:{unquote(u.password)}"
        ob = {
            "type": "hysteria2",
            "tag": tag,
            "server": u.hostname,
            "server_port": u.port or 443,
            "password": auth,
            "tls": tls_obj(q, u.hostname, insecure_default=True),
        }
        obfs = qget(q, "obfs")
        if obfs:
            ob["obfs"] = {"type": obfs, "password": qget(q, "obfs-password", "obfs_password", default="")}
        up, down = qget(q, "upmbps", "up"), qget(q, "downmbps", "down")
        if up and str(up).isdigit():
            ob["up_mbps"] = int(up)
        if down and str(down).isdigit():
            ob["down_mbps"] = int(down)
        return ob, unquote(u.fragment) or None

    # ---------------- anytls ----------------
    if link.startswith("anytls://"):
        u = urlparse(link)
        q = parse_qs(u.query)
        auth = unquote(u.username or "")
        if u.password:
            auth = f"{auth}:{unquote(u.password)}"
        ob = {
            "type": "anytls",
            "tag": tag,
            "server": u.hostname,
            "server_port": u.port or 443,
            "password": auth,
            "tls": tls_obj(q, u.hostname, insecure_default=True),
        }
        return ob, unquote(u.fragment) or None

    # ---------------- vless ----------------
    if link.startswith("vless://"):
        u = urlparse(link)
        q = parse_qs(u.query)
        ob = {
            "type": "vless",
            "tag": tag,
            "server": u.hostname,
            "server_port": u.port or 443,
            "uuid": unquote(u.username or ""),
        }
        flow = qget(q, "flow")
        if flow:
            ob["flow"] = flow
        sec = (qget(q, "security", default="none") or "none").lower()
        if sec in ("tls", "reality"):
            tls = tls_obj(q, u.hostname, insecure_default=(sec == "reality"))
            if sec == "reality":
                tls["reality"] = {
                    "enabled": True,
                    "public_key": qget(q, "pbk", default=""),
                    "short_id": qget(q, "sid", default=""),
                }
            ob["tls"] = tls
        net = (qget(q, "type", default="tcp") or "tcp").lower()
        if net == "ws":
            tr = {"type": "ws", "path": strip_q(qget(q, "path", default="/"))}
            host = qget(q, "host")
            tr["headers"] = {"Host": host or (qget(q, "sni") or u.hostname)}
            ob["transport"] = tr
        elif net == "grpc":
            ob["transport"] = {"type": "grpc", "service_name": qget(q, "serviceName", "path", default="")}
        elif net == "httpupgrade":
            tr = {"type": "httpupgrade", "path": strip_q(qget(q, "path", default="/"))}
            host = qget(q, "host")
            tr["headers"] = {"Host": host or (qget(q, "sni") or u.hostname)}
            ob["transport"] = tr
        info(f"vless 参数: security={sec} type={net} sni={qget(q, 'sni', 'peer') or u.hostname} "
             f"host={qget(q, 'host') or '-'} path={qget(q, 'path') or '-'} flow={flow or '-'} "
             f"fp={qget(q, 'fp') or '-'} alpn={qget(q, 'alpn') or '-'}")
        return ob, unquote(u.fragment) or None

    # ---------------- trojan ----------------
    if link.startswith("trojan://"):
        u = urlparse(link)
        q = parse_qs(u.query)
        ob = {
            "type": "trojan",
            "tag": tag,
            "server": u.hostname,
            "server_port": u.port or 443,
            "password": unquote(u.username or ""),
            "tls": tls_obj(q, u.hostname),
        }
        net = (qget(q, "type", default="tcp") or "tcp").lower()
        if net == "ws":
            tr = {"type": "ws", "path": strip_q(qget(q, "path", default="/"))}
            host = qget(q, "host")
            if host:
                tr["headers"] = {"Host": host}
            ob["transport"] = tr
        elif net == "grpc":
            ob["transport"] = {"type": "grpc", "service_name": qget(q, "serviceName", default="")}
        return ob, unquote(u.fragment) or None

    # ---------------- tuic (v5) ----------------
    if link.startswith("tuic://"):
        u = urlparse(link)
        q = parse_qs(u.query)
        uuid = unquote(u.username or "")
        pwd = unquote(u.password or "")
        tls = tls_obj(q, u.hostname, insecure_default=True)
        if not tls.get("alpn"):
            tls["alpn"] = ["h3"]
        ob = {
            "type": "tuic",
            "tag": tag,
            "server": u.hostname,
            "server_port": u.port or 443,
            "uuid": uuid,
            "password": pwd,
            "congestion_control": qget(q, "congestion_control", "congestion", default="bbr"),
            "udp_over_stream": False,
            "zero_rtt_handshake": False,
            "tls": tls,
        }
        info(f"tuic 参数: sni={tls.get('server_name') or '-'} alpn={','.join(tls.get('alpn') or [])} "
             f"congestion={ob['congestion_control']}")
        return ob, unquote(u.fragment) or None

    # ---------------- socks5 / socks ----------------
    if link.startswith("socks5://") or link.startswith("socks://") or link.startswith("socks5h://"):
        u = urlparse(re.sub(r"^socks5h://", "socks5://", link))
        q = parse_qs(u.query)
        user = unquote(u.username or "")
        pwd = unquote(u.password or "")
        if user and ":" not in user:
            # 部分订阅把 user:pass 做成 base64 放在 userinfo 里（socks://base64@host:port）
            try:
                dec = b64d(user)
                if ":" in dec:
                    user, pwd = dec.split(":", 1)
            except Exception:
                pass
        ob = {
            "type": "socks",
            "tag": tag,
            "server": u.hostname,
            "server_port": u.port or 1080,
            "version": "5",
        }
        if user:
            ob["username"] = user
        if pwd:
            ob["password"] = pwd
        info(f"socks5 参数: server={u.hostname}:{u.port or 1080} auth={'yes' if user else 'no'}")
        return ob, unquote(u.fragment) or None

    # ---------------- shadowsocks ----------------
    if link.startswith("ss://"):
        body = link[5:]
        frag = ""
        if "#" in body:
            body, frag = body.split("#", 1)
        q = {}
        if "?" in body:
            body, qs = body.split("?", 1)
            q = parse_qs(qs)
        if "@" in body:
            userinfo, hostpart = body.rsplit("@", 1)
            method = password = ""
            try:
                dec = b64d(userinfo)
                if ":" in dec:
                    method, password = dec.split(":", 1)
            except Exception:
                pass
            if not method:
                plain = unquote(userinfo)
                if ":" in plain:
                    method, password = plain.split(":", 1)
        else:
            dec = b64d(body)
            creds, hostpart = dec.rsplit("@", 1)
            method, password = creds.split(":", 1)
        hp = urlparse("ss://x@" + hostpart)
        ob = {
            "type": "shadowsocks",
            "tag": tag,
            "server": hp.hostname,
            "server_port": hp.port or 443,
            "method": method,
            "password": password,
        }
        if truthy(qget(q, "plugin", default="") or ""):
            pass
        return ob, unquote(frag) or None

    # ---------------- vmess ----------------
    if link.startswith("vmess://"):
        j = json.loads(b64d(link[8:]))
        add = j.get("add")
        port = int(j.get("port") or 443)
        net = (j.get("net") or "tcp").lower()
        tls_flag = str(j.get("tls", "")).lower() in ("tls", "true", "1")
        host = str(j.get("host") or "").strip()
        sni = str(j.get("sni") or "").strip() or host or add
        path = str(j.get("path") or "/")
        if net in ("ws", "websocket", "httpupgrade"):
            path = strip_q(path)
        ob = {
            "type": "vmess",
            "tag": tag,
            "server": add,
            "server_port": port,
            "uuid": j.get("id"),
            "security": j.get("scy") or "auto",
            "alter_id": int(j.get("aid") or 0),
        }
        if tls_flag:
            tls = {"enabled": True, "server_name": sni, "insecure": True}
            alpn = str(j.get("alpn") or "").strip()
            if alpn:
                aps = [a.strip() for a in alpn.split(",") if a.strip()]
                # ws / httpupgrade 必须走 HTTP/1.1；ALPN 带 h2 会让 CDN 协商到 h2 导致握手失败/404
                if net in ("ws", "websocket", "httpupgrade"):
                    aps = [a for a in aps if a.lower() == "http/1.1"] or ["http/1.1"]
                tls["alpn"] = aps
            fp = str(j.get("fp") or "").strip()
            if fp:
                tls["utls"] = {"enabled": True, "fingerprint": fp}
            ob["tls"] = tls
        if net in ("ws", "websocket"):
            tr = {"type": "ws", "path": path}
            # CDN 前置（如 saas.sin.fan）必须带正确的 Host，否则回 404
            tr["headers"] = {"Host": host or sni}
            if truthy(j.get("ed") or "0"):
                pass
            ob["transport"] = tr
        elif net == "httpupgrade":
            tr = {"type": "httpupgrade", "path": path}
            tr["headers"] = {"Host": host or sni}
            ob["transport"] = tr
        elif net == "grpc":
            ob["transport"] = {"type": "grpc", "service_name": j.get("path") or ""}
        elif net == "h2":
            tr = {"type": "http", "path": path}
            tr["host"] = [host or sni]
            ob["transport"] = tr
        elif net == "tcp" and str(j.get("type", "")).lower() == "http":
            tr = {"type": "http", "path": path}
            tr["host"] = [host or sni]
            ob["transport"] = tr
        info(f"vmess 参数: net={net} tls={'tls' if tls_flag else 'none'} sni={sni or '-'} host={host or '-'} "
             f"path={path or '-'} type={j.get('type') or '-'} scy={ob['security']} aid={ob['alter_id']}")
        return ob, j.get("ps") or None

    return None


def slug(name):
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", name.strip()).strip("_")[:32]


def split_links(raw):
    parts = re.split(r"[\r\n,]+", raw or "")
    return [p.strip() for p in parts if p.strip()]


def build_config(links):
    outbounds = []
    for i, link in enumerate(links, 1):
        try:
            r = parse_uri(link, i)
        except Exception as e:
            print(f"[WARN] 节点 {i} 解析失败: {e}", flush=True)
            continue
        if not r:
            print(f"[WARN] 节点 {i} 协议不支持或格式错误: {link[:24]}...", flush=True)
            continue
        ob, name = r
        if name:
            ob["tag"] = f"node-{i}-{slug(name)}"
        outbounds.append(ob)
        info(f"节点 {i}: {ob['tag']}  {ob['type']}  {ob.get('server')}:{ob.get('server_port')}")

    if not outbounds:
        print("[ERROR] 未识别到任何可用节点链接", flush=True)
        sys.exit(1)

    tags = [o["tag"] for o in outbounds]
    route_final = tags[0]
    if len(tags) > 1:
        outbounds.append({
            "type": "urltest",
            "tag": "auto",
            "outbounds": tags,
            "url": "https://www.gstatic.com/generate_204",
            "interval": "3m",
            "tolerance": 50,
        })
        route_final = "auto"
    outbounds.append({"type": "direct", "tag": "direct"})

    cfg = {
        "log": {"level": "info", "timestamp": True},
        "inbounds": [
            {
                "type": "socks",
                "tag": "socks-in",
                "listen": "127.0.0.1",
                "listen_port": LISTEN_PORT,
            },
            {
                "type": "http",
                "tag": "http-in",
                "listen": "127.0.0.1",
                "listen_port": LISTEN_PORT + 1,
            },
        ],
        "outbounds": outbounds,
        "route": {"final": route_final},
    }
    return cfg, len(tags)


def ws_probe(server, port, sni, host, path, timeout=6, ua=None):
    """直接用 TLS socket 发一次 WebSocket 升级请求，返回响应状态行（如 'HTTP/1.1 101 Switching Protocols'）。
    用来判断 404 是 CDN/隧道规则不匹配（参数问题）还是 sing-box 配置问题。"""
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    try:
        ctx.set_alpn_protocols(["http/1.1"])
    except Exception:
        pass
    try:
        with socket.create_connection((server, int(port)), timeout=timeout) as sock:
            with ctx.wrap_socket(sock, server_hostname=sni or server) as ss:
                key = base64.b64encode(os.urandom(16)).decode()
                req = (
                    f"GET {path or '/'} HTTP/1.1\r\n"
                    f"Host: {host or server}\r\n"
                    f"User-Agent: {ua or CHROME_UA}\r\n"
                    "Upgrade: websocket\r\nConnection: Upgrade\r\n"
                    f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n"
                )
                ss.sendall(req.encode())
                ss.settimeout(timeout)
                data = ss.recv(512)
                line = data.split(b"\r\n", 1)[0].decode("latin-1", "replace").strip()
                return line or "(empty response)"
    except Exception as e:
        return f"ERR {type(e).__name__}: {e}"


def _is_101(line):
    parts = (line or "").split()
    return len(parts) >= 2 and parts[1] == "101"


def optimize_ws_outbound(ob):
    """对 ws 节点做握手探测：原始参数 404 时自动尝试 去 ?ed 查询 / Host 改回服务器地址 / SNI 改回服务器地址，
    采用第一个返回 101 的变体；并统一补浏览器 UA、强制 HTTP/1.1（sing-box 默认 Go UA 可能被 CDN 返回 404）。"""
    tr = ob.get("transport") or {}
    if tr.get("type") != "ws":
        return
    server = ob.get("server")
    port = ob.get("server_port") or 443
    tls = ob.get("tls") or {}
    sni = tls.get("server_name") or server
    host = ((tr.get("headers") or {}).get("Host")) or ""
    path = tr.get("path") or "/"

    cands = []

    def add(desc, s2, h2, p2):
        if (s2, h2, p2) not in [(c[1], c[2], c[3]) for c in cands]:
            cands.append((desc, s2, h2, p2))

    if "?" in path:
        add("去掉?query", sni, host, path.split("?", 1)[0])
    add("原始", sni, host, path)
    if host and host != server:
        add("Host改回服务器地址", sni, server, path)
    if sni and sni != server:
        add("SNI改回服务器地址", server, host, path)

    chosen = None
    for desc, s2, h2, p2 in cands:
        line = ws_probe(server, port, s2, h2, p2)
        info(f"握手探测[{ob['tag']}] {desc}: {line}")
        if _is_101(line) and chosen is None:
            chosen = (desc, s2, h2, p2)

    if not chosen:
        info(f"握手探测[{ob['tag']}] 所有变体均未返回 101（404/403 说明 CDN 或隧道规则不匹配，链接参数可能已失效）")
    else:
        desc, s2, h2, p2 = chosen
        # 诊断：同一组参数改用 sing-box 默认的 Go UA 再探一次
        line_go = ws_probe(server, port, s2, h2, p2, ua="Go-http-client/1.1")
        info(f"握手探测[{ob['tag']}] 同参数换 Go UA: {line_go}")
        if desc != "原始":
            info(f"握手探测[{ob['tag']}] 采用变体「{desc}」: sni={s2} host={h2 or '-'} path={p2}")
            if s2 != sni:
                tls["server_name"] = s2
                ob["tls"] = tls
            tr["path"] = p2
            if h2:
                tr.setdefault("headers", {})["Host"] = h2
            else:
                tr.pop("headers", None)

    # 统一收尾：ws 必须走 HTTP/1.1；补浏览器 UA（Go-http-client UA 常被 CDN/WAF 直接 404）
    if ob.get("tls"):
        ob["tls"]["alpn"] = ["http/1.1"]
    headers = tr.setdefault("headers", {})
    headers["User-Agent"] = CHROME_UA
    ob["transport"] = tr


def main():
    raw = os.environ.get("NODE_LINK") or ""
    links = split_links(raw)
    if not links:
        print("[ERROR] NODE_LINK 为空", flush=True)
        sys.exit(1)
    info(f"共识别到 {len(links)} 条节点链接")
    cfg, n = build_config(links)
    if (os.environ.get("SKIP_WS_PROBE") or "").strip() not in ("1", "true", "yes"):
        for ob in cfg["outbounds"]:
            try:
                optimize_ws_outbound(ob)
            except Exception as e:
                print(f"[WARN] 握手探测异常: {e}", flush=True)
    with open(OUT_FILE, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
    info(f"config 已生成（本地 socks5 127.0.0.1:{LISTEN_PORT} / http 127.0.0.1:{LISTEN_PORT + 1}）：{n} 个节点")


if __name__ == "__main__":
    main()
