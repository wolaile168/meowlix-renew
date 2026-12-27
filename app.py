#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Meowlix FreeGP Auto Renew (修复版 2026-12-27)

相对 2026-12-26 版的修复点：
  1. 不再把 Cloudflare 的 cf_clearance / XSRF-TOKEN 误识别为登录会话 Cookie；
     配置了 COOKIE_NAME 时严格使用配置值，只有未配置时才从浏览器 Cookie 里自动识别。
  2. 有效性判定不再只看 /api/client 的 HTTP 200（SPA 外壳也是 200），
     改为「/api/client 返回登录态 JSON」+「概览页未被重定向到登录页」双重校验。
  3. 会话过期时（含被重定向到登录页）自动回退到账号密码登录，而不是直接 exit 1。
  4. 续期按钮、结果提示、Cloudflare 挑战都做了多选择器/多文案兼容，并输出诊断日志。
  5. 只有会话确认有效时才导出 new_cookie.txt / new_cookie_name.txt，
     并写 session_state.json 给工作流判断是否允许回写 Secret。

环境变量：
  SERVER_ID, COOKIE_NAME, COOKIE_VALUE, EMAIL, PASSWORD,
  TG_BOT_TOKEN, TG_CHAT_ID, BROWSER_TZ, BROWSER_LANG, USER_DATA_DIR,
  NOTIFY_COOLDOWN, IS_PROXY, PROXY_SERVER, BASE_URL
"""
import json
import os
import random
import re
import shutil
import subprocess
import sys
import time
import hashlib
from datetime import datetime, timezone, timedelta

try:
    import requests
except Exception:  # pragma: no cover
    requests = None

try:
    from patchright.sync_api import sync_playwright
    from patchright.sync_api import TimeoutError as PWTimeoutError
except Exception:  # pragma: no cover
    from playwright.sync_api import sync_playwright
    from playwright.sync_api import TimeoutError as PWTimeoutError


# --------------------------------------------------------------------------
# 配置
# --------------------------------------------------------------------------
BASE_URL = (os.getenv("BASE_URL") or "https://freegp.meowlix.cc").rstrip("/")
SERVER_ID = (os.getenv("SERVER_ID") or "").strip()
COOKIE_NAME = (os.getenv("COOKIE_NAME") or "").strip()
COOKIE_VALUE = (os.getenv("COOKIE_VALUE") or "").strip()
EMAIL = (os.getenv("EMAIL") or "").strip()
PASSWORD = os.getenv("PASSWORD") or ""
TG_BOT_TOKEN = (os.getenv("TG_BOT_TOKEN") or "").strip()
TG_CHAT_ID = (os.getenv("TG_CHAT_ID") or "").strip()
BROWSER_TZ = (os.getenv("BROWSER_TZ") or "").strip()
BROWSER_LANG = (os.getenv("BROWSER_LANG") or "en-US").strip()
USER_DATA_DIR = (os.getenv("USER_DATA_DIR") or "./patchright_profile").strip()
NOTIFY_COOLDOWN = (os.getenv("NOTIFY_COOLDOWN") or "false").strip().lower() in ("1", "true", "yes", "on")
IS_PROXY = (os.getenv("IS_PROXY") or "false").strip().lower() in ("1", "true", "yes", "on")
PROXY_SERVER = (os.getenv("PROXY_SERVER") or "").strip()

SITE_HOST = re.sub(r"^https?://", "", BASE_URL).split("/")[0]
STATE_FILE = "session_state.json"
SCRIPT_VERSION = "v9-2026-12-27"

# 这些不是登录会话 Cookie，绝不能拿来当会话 Cookie 注入/导出
NON_SESSION_COOKIES = {
    "cf_clearance", "__cf_bm", "__cfruid", "_cfuvid", "cf_chl_2", "cf_chl_prog",
    "xsrf-token", "csrf_token", "csrf-token", "_ga", "_gid", "_gat", "ph_phc",
}
# 自动识别时的正向线索（仅当未配置 COOKIE_NAME 时使用）
SESSION_HINTS = ("session", "remember", "login", "auth", "signed", "token", "sid", "uid")

SESSION_VALID = False
RENEWED = False
NOTIFY_LOG = ".notify_cooldown.json"


# --------------------------------------------------------------------------
# 基础工具
# --------------------------------------------------------------------------
def log(msg):
    print(msg, flush=True)


def now_bj():
    return datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S")


def tg_msg(title, detail=""):
    lines = ["🚀 Meowlix FreeGP 通知", "", title, f"🖥️ 服务器: {SERVER_ID or '(未配置)'}", f"🕒 时间: {now_bj()}"]
    if detail:
        lines.append(detail)
    return "\n".join(lines)


def mask_email(email):
    if not email or "@" not in email:
        return email or "(未配置)"
    name, domain = email.split("@", 1)
    if len(name) <= 2:
        return name[:1] + "***@" + domain
    return name[:2] + "***@" + domain


def write_state():
    try:
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump({
                "session_valid": bool(SESSION_VALID),
                "renewed": bool(RENEWED),
                "ts": datetime.now(timezone.utc).isoformat(),
            }, f, ensure_ascii=False, indent=2)
    except Exception as e:
        log(f"⚠️ 写入 {STATE_FILE} 失败: {e}")


def notify(text, photo=None):
    """发送 Telegram 通知；任何失败都不影响主流程。"""
    if not (TG_BOT_TOKEN and TG_CHAT_ID and requests):
        return
    key = hashlib.sha1((text + (photo or "")).encode("utf-8")).hexdigest()[:12]
    now = time.time()
    cache = {}
    if NOTIFY_COOLDOWN:
        try:
            with open(NOTIFY_LOG, "r", encoding="utf-8") as f:
                cache = json.load(f)
        except Exception:
            cache = {}
        if now - float(cache.get(key, 0)) < 6 * 3600:
            log("ℹ️ 通知处于冷却期，跳过重复推送")
            return
    base = f"https://api.telegram.org/bot{TG_BOT_TOKEN}"
    try:
        if photo and os.path.exists(photo):
            with open(photo, "rb") as fh:
                r = requests.post(base + "/sendPhoto",
                                  data={"chat_id": TG_CHAT_ID, "caption": text[:1000]},
                                  files={"photo": (os.path.basename(photo), fh, "image/png")},
                                  timeout=30)
            if r.status_code == 200:
                log(f"📸 截图已推送到 TG: {os.path.basename(photo)}")
                cache[key] = now
            else:
                log(f"⚠️ TG 图片推送失败: HTTP {r.status_code}")
                photo = None
        if not photo:
            r = requests.post(base + "/sendMessage",
                              data={"chat_id": TG_CHAT_ID, "text": text[:4000],
                                    "disable_web_page_preview": "true"},
                              timeout=30)
            if r.status_code == 200:
                log("📨 已推送 TG 通知")
                cache[key] = now
            else:
                log(f"⚠️ TG 通知失败: HTTP {r.status_code}")
    except Exception as e:
        log(f"⚠️ TG 通知异常: {e}")
    if NOTIFY_COOLDOWN:
        try:
            with open(NOTIFY_LOG, "w", encoding="utf-8") as f:
                json.dump(cache, f)
        except Exception:
            pass


def shot(page, name):
    try:
        page.screenshot(path=name, full_page=False)
        log(f"📷 截图: {name}")
        return name
    except Exception as e:
        log(f"⚠️ 截图失败({name}): {e}")
        return None


def is_login_url(url):
    try:
        path = re.sub(r"^https?://[^/]+", "", url or "").lower()
    except Exception:
        path = (url or "").lower()
    return any(k in path for k in ("/auth/login", "/login", "/signin", "/sign-in", "/auth/signin"))


def page_looks_like_login(page):
    """登录页判定：URL 在登录路径，或页面出现可见的密码输入框 / Sign in 文案。
    兼容 SPA 不换 URL 只在原地渲染登录表单的情况（见 2026-12-27 截图：Sign In 表单）。"""
    try:
        if is_login_url(page.url):
            return True
    except Exception:
        pass
    try:
        pw = page.locator("input[type='password']")
        for i in range(min(pw.count(), 3)):
            if pw.nth(i).is_visible():
                return True
    except Exception:
        pass
    try:
        body = (page.inner_text("body") or "")[:2000].lower()
        if "sign in to start" in body:
            return True
        if "sign in" in body and "password" in body and ("forgot your password" in body or "continue with discord" in body):
            return True
    except Exception:
        pass
    return False


def cookie_jar(ctx):
    try:
        return ctx.cookies([BASE_URL + "/", "https://" + SITE_HOST + "/", "https://meowlix.cc/"])
    except Exception:
        try:
            return ctx.cookies()
        except Exception:
            return []


def cookie_names(ctx):
    seen, out = set(), []
    for c in cookie_jar(ctx):
        n = c.get("name", "")
        if n and n not in seen:
            seen.add(n)
            out.append(n)
    return out


def pick_session_cookie(ctx):
    """返回 (name, value)；只认真正的登录会话 Cookie。"""
    jar = {c.get("name"): c.get("value", "") for c in cookie_jar(ctx)}
    lower = {k.lower(): k for k in jar}

    # 1) 配置的 COOKIE_NAME 优先，且绝不被其他 Cookie 覆盖
    if COOKIE_NAME:
        if COOKIE_NAME.lower() in NON_SESSION_COOKIES:
            log(f"⚠️ 配置的 COOKIE_NAME={COOKIE_NAME} 是 Cloudflare/CSRF Cookie，不是登录会话 Cookie，忽略")
        else:
            real = lower.get(COOKIE_NAME.lower(), COOKIE_NAME)
            return real, jar.get(real, "")

    # 2) 未配置时才自动识别（排除非会话 Cookie）
    for c in cookie_jar(ctx):
        n = c.get("name", "")
        if not n or n.lower() in NON_SESSION_COOKIES:
            continue
        if any(h in n.lower() for h in SESSION_HINTS):
            log(f"ℹ️ 自动识别到会话 Cookie 名: {n}")
            return n, c.get("value", "")
    return None, ""


def wait_cloudflare(page, timeout=45):
    """等待 Cloudflare 5 秒盾 / 挑战通过。返回 True 表示已通过。"""
    deadline = time.time() + timeout
    warned = False
    while time.time() < deadline:
        try:
            title = (page.title() or "").lower()
        except Exception:
            title = ""
        blocked = any(k in title for k in ("just a moment", "attention required", "checking your browser"))
        if not blocked:
            try:
                html = page.content()[:4000].lower()
            except Exception:
                html = ""
            blocked = ("cf-chl" in html) or ("challenge-platform" in html and "just a moment" in html)
        if not blocked:
            return True
        if not warned:
            log("⏳ 等待 Cloudflare 校验...")
            warned = True
        page.wait_for_timeout(1000)
    return False


def detect_exit_geo():
    """启动浏览器前经代理探测出口 IP / 时区，用于让浏览器时区与出口保持一致。"""
    if not requests:
        return {}
    proxies = None
    if IS_PROXY and PROXY_SERVER:
        proxies = {"http": PROXY_SERVER, "https": PROXY_SERVER}
    for url in ("https://ipinfo.io/json", "https://api.ip.sb/geoip"):
        try:
            r = requests.get(url, proxies=proxies, timeout=15, headers={"User-Agent": "Mozilla/5.0"})
            if r.status_code != 200:
                continue
            d = r.json()
            tz = d.get("timezone")
            if isinstance(tz, dict):
                tz = tz.get("id") or tz.get("name")
            return {
                "ip": d.get("ip"),
                "city": d.get("city") or d.get("city_name") or d.get("region"),
                "country": d.get("country") or d.get("country_code"),
                "timezone": (tz or "").strip(),
            }
        except Exception:
            continue
    return {}


def log_exit_ip(ctx, page, geo=None):
    try:
        if not geo:
            r = ctx.request.get("https://ipinfo.io/json", timeout=15000)
            if r.status == 200:
                d = r.json()
                geo = {"ip": d.get("ip"), "city": d.get("city"), "country": d.get("country"),
                       "timezone": (d.get("timezone") or "").strip()}
        if geo:
            loc = "/".join([x for x in (geo.get("city"), geo.get("country")) if x]) or "?"
            log(f"📍 当前出口 IP: {geo.get('ip', '?')}  位置: {loc}  时区: {geo.get('timezone') or '?'}")
            return
    except Exception:
        pass
    try:
        page.goto("https://ipinfo.io/json", wait_until="domcontentloaded", timeout=20000)
        txt = page.inner_text("body")[:2000]
        d = json.loads(txt)
        loc = "/".join([x for x in (d.get("city"), d.get("country")) if x]) or "?"
        log(f"📍 当前出口 IP: {d.get('ip', '?')}  位置: {loc}  时区: {d.get('timezone', '?')}")
    except Exception as e:
        log(f"⚠️ 出口 IP 检测失败: {e}")


# --------------------------------------------------------------------------
# 登录态检测
# --------------------------------------------------------------------------
def looks_authenticated(data):
    if isinstance(data, list):
        return len(data) > 0
    if not isinstance(data, dict) or not data:
        return False
    low = json.dumps(data, ensure_ascii=False)[:800].lower()
    if "unauthenticated" in low or "unauthorized" in low or "guest" in low and len(data) <= 2:
        return False
    if "message" in data and len(data) <= 2 and not any(k in data for k in ("user", "data", "servers")):
        return False
    return any(k in data for k in ("user", "email", "name", "servers", "data", "clients", "id", "username"))


def probe_api_client(ctx):
    """仅作为辅助信号：/api/client 必须是登录态 JSON 才算数，HTML 200 不算。"""
    try:
        r = ctx.request.get(BASE_URL + "/api/client", timeout=20000,
                            headers={"Accept": "application/json, text/plain, */*",
                                     "X-Requested-With": "XMLHttpRequest"})
        body = r.text() or ""
        ct = (r.headers.get("content-type") or "").split(";")[0].strip().lower()
        log(f"🔎 /api/client status={r.status} len={len(body)} ct={ct or '?'}")
        if r.status != 200:
            return False
        if "json" not in ct:
            log("⚠️ /api/client 返回 200 但内容是 HTML（SPA 外壳），不能证明已登录")
            return False
        try:
            data = r.json()
        except Exception:
            return False
        if looks_authenticated(data):
            log("✅ /api/client 返回登录态 JSON")
            return True
        log(f"⚠️ /api/client JSON 不像登录态: keys={list(data.keys())[:8] if isinstance(data, dict) else type(data).__name__}")
        return False
    except Exception as e:
        log(f"⚠️ /api/client 请求异常: {e}")
        return False


def open_overview(page):
    """打开概览页；返回 True 表示仍在概览页（未跳登录）。"""
    url = f"{BASE_URL}/server/{SERVER_ID}/overview"
    log(f"🔄 前往服务器概览页执行续期: {url}")
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=60000)
    except PWTimeoutError:
        log("⚠️ 概览页加载超时，继续检查当前页面状态")
    if not wait_cloudflare(page):
        log("❌ Cloudflare 挑战未通过（IP 可能被标记或代理不可用）")
        shot(page, "cf_blocked.png")
        return False
    try:
        page.wait_for_load_state("networkidle", timeout=15000)
    except Exception:
        pass
    page.wait_for_timeout(1200)
    cur = page.url or ""
    if is_login_url(cur) or page_looks_like_login(page):
        log(f"⚠️ 概览页被重定向到登录页: {cur}")
        return False
    log(f"✅ 已进入服务器概览页: {cur}")
    return True


# --------------------------------------------------------------------------
# 账号密码回退登录
# --------------------------------------------------------------------------
def first_visible(page, selectors):
    for sel in selectors:
        try:
            loc = page.locator(sel)
            n = loc.count()
            for i in range(min(n, 5)):
                el = loc.nth(i)
                if el.is_visible() and el.is_enabled():
                    return el, sel
        except Exception:
            continue
    return None, None


def fill_like_human(el, text):
    """兼容 React/Vue 受控输入框：先聚焦清空，再逐字键入。"""
    try:
        el.click(timeout=5000)
    except Exception:
        pass
    try:
        el.fill("")
    except Exception:
        pass
    try:
        el.press_sequentially(text, delay=40)
    except Exception:
        try:
            el.type(text, delay=40)
        except Exception:
            el.fill(text)


# --------------------------------------------------------------------------
# Cloudflare Turnstile（登录页「Verify you are human」人机校验）
# --------------------------------------------------------------------------
TURNSTILE_SEL = "iframe[src*='challenges.cloudflare.com'], iframe[title*='challenge' i], iframe[title*='turnstile' i]"
TURNSTILE_CHECKING_WORDS = ("verifying", "checking", "processing", "please wait", "请稍候", "验证中", "正在验证", "loading")
_TS_CLICK_SEQ = 0

# 注入到每个页面的隐身补丁：Xvfb 下 Chrome 无 GPU，WebGL 会暴露 SwiftShader 渲染器（Turnstile 的高风险特征），
# 这里改成常见的 Linux 桌面 Intel 核显指纹；同时抹平 runner 上偏低的 CPU/内存指标。
STEALTH_INIT_JS = r"""
(() => {
  try {
    const patch = (proto) => {
      if (!proto || !proto.getParameter) return;
      const orig = proto.getParameter;
      proto.getParameter = function (p) {
        if (p === 37445) return 'Google Inc. (Intel)';
        if (p === 37446) return 'ANGLE (Intel, Mesa Intel(R) UHD Graphics 630 (CFL GT2), OpenGL 4.6 (Core Profile) Mesa 22.0.5)';
        return orig.apply(this, arguments);
      };
    };
    patch(window.WebGLRenderingContext && WebGLRenderingContext.prototype);
    patch(window.WebGL2RenderingContext && WebGL2RenderingContext.prototype);
  } catch (e) {}
  try { Object.defineProperty(navigator, 'hardwareConcurrency', { get: () => 8 }); } catch (e) {}
  try { Object.defineProperty(navigator, 'deviceMemory', { get: () => 8 }); } catch (e) {}
})();
"""


def turnstile_token(page):
    for sel in ("input[name='cf-turnstile-response']", "textarea[name='cf-turnstile-response']"):
        try:
            for el in page.locator(sel).all()[:3]:
                try:
                    v = (el.input_value() or "").strip()
                    if v:
                        return v
                except Exception:
                    continue
        except Exception:
            pass
    return ""


def turnstile_frames(page):
    try:
        return [f for f in page.frames if "challenges.cloudflare.com" in (f.url or "")]
    except Exception:
        return []


def turnstile_state(page):
    """返回 'solved' / 'present' / 'absent'。"""
    if turnstile_token(page):
        return "solved"
    for f in turnstile_frames(page):
        try:
            txt = (f.locator("body").inner_text(timeout=1500) or "").lower()
        except Exception:
            txt = ""
        if any(k in txt for k in ("success", "已验证", "通过", "verified")):
            return "solved"
    present = False
    try:
        present = page.locator(TURNSTILE_SEL).count() > 0
    except Exception:
        present = False
    if not present:
        try:
            present = "verify you are human" in (page.inner_text("body") or "").lower()
        except Exception:
            present = False
    return "present" if present else "absent"


def turnstile_progress(page):
    """返回 'checking'（已点击、正在校验中）或 'idle'（未勾选、可点击）。"""
    for f in turnstile_frames(page):
        try:
            cb = f.locator("input[type='checkbox']").first
            if cb.count() and cb.is_checked():
                return "checking"
        except Exception:
            pass
        try:
            txt = (f.locator("body").inner_text(timeout=1200) or "").lower()
        except Exception:
            txt = ""
        if any(k in txt for k in TURNSTILE_CHECKING_WORDS):
            return "checking"
    return "idle"


def human_warmup(page):
    """点击 Turnstile 前做一点像人的预热：随机移动鼠标、小幅滚动、停顿。"""
    try:
        w = int(page.evaluate("window.innerWidth") or 1440)
        h = int(page.evaluate("window.innerHeight") or 900)
        for _ in range(random.randint(3, 5)):
            page.mouse.move(random.randint(120, max(220, w - 120)),
                            random.randint(150, max(240, h - 150)),
                            steps=random.randint(8, 18))
            page.wait_for_timeout(random.randint(160, 420))
        try:
            d = random.choice([90, 120, 180])
            page.mouse.wheel(0, d)
            page.wait_for_timeout(random.randint(350, 650))
            page.mouse.wheel(0, -d)
            page.wait_for_timeout(random.randint(350, 650))
        except Exception:
            pass
    except Exception:
        pass


def os_click(page, x, y):
    """用 xdotool 发 X11 系统级真实鼠标点击（绕过 CDP 合成事件，最接近真人操作）。"""
    if not shutil.which("xdotool"):
        return False
    try:
        try:
            page.bring_to_front()
        except Exception:
            pass
        m = page.evaluate("({sx: window.screenX, sy: window.screenY, ow: window.outerWidth, oh: window.outerHeight, iw: window.innerWidth, ih: window.innerHeight})")
        ox = max(0.0, (m["ow"] - m["iw"]) / 2.0)
        oy = max(0.0, (m["oh"] - m["ih"]))
        sx, sy = int(m["sx"] + ox + x), int(m["sy"] + oy + y)
        for px, py in ((sx - 60, sy - 25), (sx - 15, sy - 5), (sx, sy)):
            subprocess.run(["xdotool", "mousemove", "--sync", str(px), str(py)],
                           timeout=5, capture_output=True)
            time.sleep(0.12)
        subprocess.run(["xdotool", "click", "1"], timeout=5, capture_output=True)
        return True
    except Exception:
        return False


def _turnstile_target(page):
    """返回 iframe 左侧复选框区域的视口坐标 (x, y) 与 iframe box。"""
    box = None
    try:
        box = page.locator(TURNSTILE_SEL).first.bounding_box()
    except Exception:
        box = None
    if not box or box.get("width", 0) < 40 or box.get("height", 0) < 16:
        return None, None
    # Turnstile 300x65 小组件：复选框在左侧，中心约 (30, h/2)
    return (box["x"] + 30, box["y"] + box["height"] / 2), box


def click_turnstile(page, strategy="label"):
    """按策略点击 Turnstile 复选框；本策略不可用时顺延下一个策略。返回 (描述, 实际策略) 或 (None, None)。
      label —— Playwright locator 直接点 iframe 内的 label / role=checkbox / 可见 input（浏览器自己算元素中心）
      coord —— CDP 真实鼠标坐标点击 iframe 左侧方框（带随机抖动）
      os    —— xdotool 发 X11 系统级点击（最接近真人，绕过 CDP 合成）"""
    global _TS_CLICK_SEQ
    _TS_CLICK_SEQ += 1
    jx = random.uniform(-3, 3)
    jy = random.uniform(-2, 2)
    order = {
        "label": ["label", "coord", "os", "key"],
        "coord": ["coord", "os", "key", "label"],
        "os": ["os", "key", "label", "coord"],
        "key": ["key", "label", "coord", "os"],
    }.get(strategy, ["label", "coord", "os", "key"])

    def by_label():
        for f in turnstile_frames(page):
            for sel in ("label", "[role='checkbox']", "input[type='checkbox']", "#challenge-stage"):
                try:
                    loc = f.locator(sel).first
                    if loc.count() and loc.is_visible():
                        bb = loc.bounding_box()
                        # 只点尺寸像「复选框」的元素，避免点到整块容器
                        if bb and 0 < bb.get("width", 0) <= 140 and 0 < bb.get("height", 0) <= 140:
                            loc.click(timeout=3000)
                            return f"label-click:{sel}@{int(bb['x'] + bb['width'] / 2)},{int(bb['y'] + bb['height'] / 2)}"
                except Exception:
                    continue
        return None

    def by_coord(use_os):
        (tx, ty), _ = _turnstile_target(page)
        if not tx:
            return None
        x, y = tx + jx, ty + jy
        if use_os:
            return f"xdotool({int(x)},{int(y)})" if os_click(page, x, y) else None
        try:
            page.mouse.move(max(0, x - 70), max(0, y - 30))
            page.mouse.move(x - 22, y - 8, steps=12)
            page.mouse.move(x, y, steps=6)
            page.wait_for_timeout(140)
            page.mouse.down()
            page.wait_for_timeout(random.randint(70, 130))
            page.mouse.up()
            return f"mouse({int(x)},{int(y)})"
        except Exception:
            return None

    def by_key():
        """键盘路径：聚焦 iframe 内 checkbox/label 后按空格（真实键盘事件，同样能触发校验）。"""
        for f in turnstile_frames(page):
            for sel in ("input[type='checkbox']", "label", "[role='checkbox']"):
                try:
                    loc = f.locator(sel).first
                    if loc.count() and loc.is_visible():
                        loc.focus(timeout=2000)
                        page.wait_for_timeout(120)
                        page.keyboard.press("Space")
                        return f"key-space:{sel}"
                except Exception:
                    continue
        return None

    for st in order:
        try:
            if st == "label":
                r = by_label()
            elif st == "coord":
                r = by_coord(False)
            elif st == "key":
                r = by_key()
            else:
                r = by_coord(True)
        except Exception:
            r = None
        if r:
            return r, st
    return None, None


def turnstile_diag(page):
    try:
        ifr = page.locator(TURNSTILE_SEL).count()
        tok = len(turnstile_token(page))
        box = None
        try:
            box = page.locator(TURNSTILE_SEL).first.bounding_box()
        except Exception:
            pass
        texts = []
        dom = []
        for f in turnstile_frames(page):
            try:
                texts.append(re.sub(r"\s+", " ", (f.locator("body").inner_text(timeout=1000) or ""))[:60])
            except Exception:
                pass
            for sel in ("label", "[role='checkbox']", "input[type='checkbox']", "button"):
                try:
                    loc = f.locator(sel).first
                    if loc.count():
                        bb = loc.bounding_box()
                        if bb:
                            dom.append(f"{sel}@{int(bb['x'])},{int(bb['y'])},{int(bb['width'])}x{int(bb['height'])}")
                        else:
                            dom.append(f"{sel}:nobox")
                except Exception:
                    pass
        log(f"ℹ️ Turnstile 诊断: iframe={ifr} box={box} token_len={tok} frame_text={texts} dom={dom}")
    except Exception:
        pass


def handle_turnstile(page, timeout=50):
    """登录页 Turnstile 处理：预热 → 等自动通过 → 按 label/coord/os 多策略依次点击 → 校验中耐心等待。"""
    state = turnstile_state(page)
    if state == "absent":
        log("ℹ️ 登录页未检测到 Turnstile 人机校验，直接提交")
        return True
    if state == "solved":
        log("✅ Turnstile 人机校验已通过")
        return True

    log("⏳ 检测到 Cloudflare Turnstile 人机校验（Verify you are human），等待自动通过...")
    human_warmup(page)
    start = time.time()
    deadline = start + timeout
    plan = ["label", "coord", "os", "key", "coord"]
    attempt = 0
    last_attempt = 0.0
    checking_since = 0.0
    while time.time() < deadline:
        if turnstile_state(page) == "solved":
            log(f"✅ Turnstile 人机校验通过（耗时 {int(time.time() - start)}s）")
            return True
        now = time.time()
        if turnstile_progress(page) == "checking":
            if not checking_since:
                checking_since = now
                log("⏳ Turnstile 正在校验中，等待结果...")
            elif now - checking_since > 15:
                log("⚠️ Turnstile 校验超过 15s 无结果，重新尝试点击")
                checking_since = 0.0
                attempt += 1
            else:
                page.wait_for_timeout(800)
                continue
        else:
            checking_since = 0.0
        # 前 3 秒先给托管挑战自动通过的机会
        if now - start < 3:
            page.wait_for_timeout(500)
            continue
        if attempt < len(plan) and now - last_attempt > 6:
            strat = plan[attempt]
            how, used = click_turnstile(page, strat)
            attempt += 1
            last_attempt = now
            if how:
                log(f"🖱️ 点击 Turnstile 复选框 ({attempt}/{len(plan)}, 策略={used}) <- {how}")
            else:
                log(f"⚠️ 策略 {strat} 未找到可点击目标 ({attempt}/{len(plan)})")
            page.wait_for_timeout(1500)
            if attempt <= 2:
                shot(page, f"turnstile_click_{attempt}.png")
            continue
        page.wait_for_timeout(700)
    log("❌ Turnstile 人机校验未通过（超时）")
    turnstile_diag(page)
    return False


EMAIL_SELECTORS = [
    "input[placeholder='Email']", "input[placeholder*='Email' i]", "input[placeholder*='邮箱']",
    "input[placeholder*='you@' i]", "input[placeholder*='name@' i]",
    "input[name='email']", "input[type='email']", "input#email", "input[id*='email' i]",
    "input[name='username']", "input[autocomplete='username']", "input[autocomplete='email']",
    "input[type='text']",
]
PASSWORD_SELECTORS = [
    "input[placeholder='Password']", "input[placeholder*='Password' i]", "input[placeholder*='密码']",
    "input[type='password']", "input[name='password']", "input#password",
    "input[autocomplete='current-password']",
]


def refill_login_form(page):
    """重新定位并填写 Email / Password；成功返回 True。"""
    email_el, _ = first_visible(page, EMAIL_SELECTORS)
    pwd_el, _ = first_visible(page, PASSWORD_SELECTORS)
    if not email_el or not pwd_el:
        return False
    try:
        fill_like_human(email_el, EMAIL)
        fill_like_human(pwd_el, PASSWORD)
        return True
    except Exception as e:
        log(f"⚠️ 重新填写登录表单失败: {e}")
        return False


def password_login(page):
    if not (EMAIL and PASSWORD):
        log("❌ 未配置 EMAIL / PASSWORD，无法回退登录")
        return False
    log(f"🔐 会话失效，尝试账号密码登录: {mask_email(EMAIL)}")
    # 清掉旧的 cf_clearance / __cf_bm（与旧出口 IP 绑定，留着会让 Turnstile 判定更严格）
    try:
        for cn in ("cf_clearance", "__cf_bm", "__cfruid"):
            page.context.clear_cookies(name=cn)
    except Exception:
        pass
    try:
        page.goto(BASE_URL + "/auth/login", wait_until="domcontentloaded", timeout=60000)
    except PWTimeoutError:
        log("⚠️ 登录页加载超时")
    if not wait_cloudflare(page):
        log("❌ 登录页 Cloudflare 挑战未通过")
        shot(page, "login_cf_blocked.png")
        return False
    try:
        page.wait_for_selector("input[type='password']", state="visible", timeout=15000)
    except Exception:
        log("⚠️ 登录表单在 15s 内未出现，继续尝试查找输入框")
    page.wait_for_timeout(800)

    # 登录页实际结构（2026-12-27 截图）：Email 输入框 + Password 输入框 + 紫色 "Sign in" 按钮
    # 另有 Continue with Discord / Forgot your password? / Register 链接，不参与填写。
    email_el, email_sel = first_visible(page, EMAIL_SELECTORS)
    pwd_el, pwd_sel = first_visible(page, PASSWORD_SELECTORS)
    if not email_el or not pwd_el:
        log(f"❌ 登录表单未找到（email={email_sel}, password={pwd_sel}），当前 URL: {page.url}")
        shot(page, "login_form_missing.png")
        notify(tg_msg("❌ 登录表单未找到", "登录页结构可能已改版，请查看截图"), photo="login_form_missing.png")
        return False
    try:
        fill_like_human(email_el, EMAIL)
        fill_like_human(pwd_el, PASSWORD)
    except Exception as e:
        log(f"❌ 填写登录表单失败: {e}")
        shot(page, "login_fill_failed.png")
        notify(tg_msg("❌ 填写登录表单失败", str(e)[:200]), photo="login_fill_failed.png")
        return False

    # Turnstile 人机校验：未通过前 Sign in 按钮是禁用（灰色）状态
    ts_ok = handle_turnstile(page, timeout=45)
    if not ts_ok:
        # 第一次没过：刷新登录页（换一个 Turnstile 挑战实例）重试一次
        log("🔁 第一次 Turnstile 未通过，刷新登录页重试（2/2）...")
        try:
            page.reload(wait_until="domcontentloaded", timeout=45000)
        except Exception:
            try:
                page.goto(BASE_URL + "/auth/login", wait_until="domcontentloaded", timeout=60000)
            except Exception:
                pass
        wait_cloudflare(page, timeout=20)
        page.wait_for_timeout(1500)
        try:
            page.wait_for_selector("input[type='password']", state="visible", timeout=15000)
        except Exception:
            pass
        if refill_login_form(page):
            ts_ok = handle_turnstile(page, timeout=50)
        else:
            log("⚠️ 刷新后未找到登录表单，无法重试 Turnstile")
    if not ts_ok:
        shot(page, "login_turnstile_failed.png")
        notify(tg_msg("❌ 人机校验未通过",
                      "登录页 Cloudflare Turnstile（Verify you are human）两次校验均失败；"
                      "多为出口 IP 被 Cloudflare 标记，建议更换 NODE_LINK 节点（住宅/风险更低的 IP）后重试"),
               photo="login_turnstile_failed.png")
        return False

    btn_selectors = [
        "button:has-text('Sign in')", "button:has-text('Sign In')",
        "button:has-text('Login')", "button:has-text('登录')",
        "button[type='submit']", "form button[type='submit']", "input[type='submit']",
        "form button",
    ]
    btn, btn_sel = first_visible(page, btn_selectors)
    # 等按钮从禁用变为可用（Turnstile token 生效有延迟）
    for _ in range(12):
        try:
            if btn and btn.is_enabled():
                break
        except Exception:
            btn, btn_sel = first_visible(page, btn_selectors)
        page.wait_for_timeout(1000)
    try:
        if btn and btn.is_enabled():
            log(f"🖱️ 点击登录按钮: {btn_sel}")
            btn.click()
        elif btn:
            log("❌ Sign in 按钮仍为禁用状态（Turnstile token 未生效），尝试回车提交")
            pwd_el.press("Enter")
        else:
            log("ℹ️ 未找到登录按钮，改用回车提交")
            pwd_el.press("Enter")
    except Exception as e:
        log(f"⚠️ 点击登录按钮异常: {e}")
        try:
            pwd_el.press("Enter")
        except Exception:
            pass

    log("⏳ 等待登录结果...")
    # 轮询等待离开登录页（最多 25s），期间持续处理 Cloudflare 挑战
    deadline = time.time() + 25
    while time.time() < deadline:
        page.wait_for_timeout(1000)
        wait_cloudflare(page, timeout=8)
        try:
            page.wait_for_load_state("domcontentloaded", timeout=5000)
        except Exception:
            pass
        if not page_looks_like_login(page):
            break
    try:
        page.wait_for_load_state("networkidle", timeout=10000)
    except Exception:
        pass
    page.wait_for_timeout(1200)

    # 检查是否出现错误提示（toast / alert / 正文）
    toast_text = ""
    for sel_toast in [".toast", ".Toastify__toast", "[role='alert']", ".alert", "[class*='toast' i]", "[class*='error' i]"]:
        try:
            loc = page.locator(sel_toast)
            for i in range(min(loc.count(), 4)):
                el = loc.nth(i)
                if el.is_visible():
                    t = (el.inner_text() or "").strip()
                    if t:
                        toast_text += " " + t[:200]
        except Exception:
            continue
    try:
        body = ((page.inner_text("body") or "")[:6000] + " " + toast_text).lower()
    except Exception:
        body = toast_text.lower()
    err_words = ("invalid credentials", "incorrect", "wrong password", "password is incorrect",
                 "密码错误", "账号或密码", "credentials do not match", "too many", "invalid email",
                 "these credentials do not match", "login failed", "authentication failed")
    for w in err_words:
        if w in body:
            log(f"❌ 账号密码登录失败：页面提示包含「{w}」")
            shot(page, "login_failed.png")
            notify(tg_msg("❌ 账号密码登录被拒绝", f"页面提示包含「{w}」，请检查 EMAIL / PASSWORD 配置"), photo="login_failed.png")
            return False

    if page_looks_like_login(page):
        log(f"❌ 登录后仍停留在登录页: {page.url}")
        shot(page, "login_failed.png")
        notify(tg_msg("❌ 会话已过期", "账号密码回退登录未成功（可能触发验证码/风控），请检查 Cookie 与 EMAIL / PASSWORD 配置"), photo="login_failed.png")
        return False

    # 确认拿到了新的会话 Cookie
    name, val = pick_session_cookie(page.context)
    if name and val:
        log(f"✅ 账号密码登录成功，会话 Cookie: {name} (长度={len(val)})")
    else:
        log("⚠️ 登录后页面已跳转，但未识别到会话 Cookie")
    return True


# --------------------------------------------------------------------------
# 续期动作
# --------------------------------------------------------------------------
RENEW_TEXTS = ["续期", "立即续期", "免费续期", "Renew", "Extend", "延长"]
SUCCESS_RE = re.compile(r"(续期成功|续期完成|续期已成功|延长成功|renew(ed)?\s+success|successfully\s+renewed|renewal\s+(success|complete))", re.I)
FAIL_RE = re.compile(r"(续期失败|续期未成功|暂不可续期|无法续期|尚未到期|冷却|too\s+early|not\s+due|renew\s+failed|error|failed|请稍后再试)", re.I)


def find_renew_button(page):
    selectors = []
    for t in RENEW_TEXTS:
        selectors += [
            f"button:has-text('{t}')",
            f"a:has-text('{t}')",
            f"[role='button']:has-text('{t}')",
            f"input[type='submit'][value*='{t}']",
            f"input[type='button'][value*='{t}']",
        ]
    selectors += [
        "button[id*='renew' i]", "button[name*='renew' i]", "button[class*='renew' i]",
        "a[id*='renew' i]", "a[class*='renew' i]", "a[href*='renew' i]",
        "form[action*='renew' i] button", "form[action*='renew' i] input[type='submit']",
        "[data-action*='renew' i]", "[wire\\:click*='renew' i]", "[onclick*='renew' i]",
    ]
    for sel in selectors:
        try:
            loc = page.locator(sel)
            for i in range(min(loc.count(), 6)):
                el = loc.nth(i)
                if el.is_visible() and el.is_enabled():
                    txt = ""
                    try:
                        txt = (el.inner_text() or el.get_attribute("value") or "").strip().replace("\n", " ")[:40]
                    except Exception:
                        pass
                    log(f"🔍 找到续期按钮: 「{txt or '(无文字)'}」 <- {sel}")
                    return el, sel
        except Exception:
            continue
    return None, None


def dump_page_hint(page):
    try:
        title = page.title()
    except Exception:
        title = "?"
    log(f"ℹ️ 页面诊断: title={title!r} url={page.url}")
    try:
        txt = re.sub(r"\s+", " ", page.inner_text("body"))[:400]
        log(f"ℹ️ 页面文本片段: {txt}")
    except Exception:
        pass
    try:
        btns = page.locator("button, a[role='button'], input[type='submit']").all_inner_texts()[:15]
        log(f"ℹ️ 页面按钮/链接: {[b.strip()[:20] for b in btns if b and b.strip()]}")
    except Exception:
        pass


def perform_renew(page):
    btn, sel = find_renew_button(page)
    if not btn:
        log("❌ 未找到续期按钮（可能页面结构变化，或当前账号/服务器不满足续期条件）")
        dump_page_hint(page)
        shot(page, "renew_button_missing.png")
        notify(tg_msg("❌ 续期失败", "未在概览页找到续期按钮，请查看截图确认页面结构"), photo="renew_button_missing.png")
        return False, "未找到续期按钮"

    # 点击前先记录当前到期时间文案，便于判断是否变化
    before_text = ""
    try:
        before_text = page.inner_text("body")
    except Exception:
        pass

    # 点击后可能弹出 confirm 对话框，注册自动确认
    page.on("dialog", lambda d: d.accept())

    log("🖱️ 点击续期按钮...")
    resp_status = None
    try:
        with page.expect_response(lambda r: r.request.method in ("POST", "PUT", "PATCH") and r.status < 500, timeout=15000) as ri:
            btn.click()
        resp_status = ri.value.status
        log(f"📡 续期请求: {ri.value.request.method} {ri.value.url} -> HTTP {resp_status}")
    except Exception:
        # 没抓到请求也继续看页面反馈
        try:
            log("ℹ️ 未捕获到续期 XHR（可能是表单提交/页面跳转）")
        except Exception:
            pass

    page.wait_for_timeout(3500)
    try:
        page.wait_for_load_state("networkidle", timeout=10000)
    except Exception:
        pass
    page.wait_for_timeout(800)

    # 收集提示：toast / alert / modal / 页面正文
    toast_text = ""
    for sel_toast in [".toast", ".Toastify__toast", "[role='alert']", ".alert", ".swal2-popup", ".modal.show", "[class*='toast' i]", "[class*='notification' i]"]:
        try:
            loc = page.locator(sel_toast)
            for i in range(min(loc.count(), 4)):
                el = loc.nth(i)
                if el.is_visible():
                    t = (el.inner_text() or "").strip()
                    if t:
                        toast_text += " " + t[:200]
        except Exception:
            continue
    toast_text = re.sub(r"\s+", " ", toast_text).strip()
    if toast_text:
        log(f"💬 页面提示: {toast_text[:200]}")

    try:
        after_text = page.inner_text("body")
    except Exception:
        after_text = ""

    # 判定顺序：明确失败提示 > 明确成功提示 > 请求 2xx 且无失败提示 > 文本变化
    if toast_text and FAIL_RE.search(toast_text) and not SUCCESS_RE.search(toast_text):
        log(f"❌ 续期失败：{toast_text[:120]}")
        shot(page, "renew_failed.png")
        notify(tg_msg("❌ 续期失败", f"页面提示：{toast_text[:200]}"), photo="renew_failed.png")
        return False, toast_text[:200]

    if (toast_text and SUCCESS_RE.search(toast_text)) or SUCCESS_RE.search(after_text[-3000:]):
        log("✅ 续期成功")
        shot(page, "renew_success.png")
        notify(tg_msg("✅ 续期成功"), photo="renew_success.png")
        return True, "续期成功"

    if resp_status is not None and 200 <= resp_status < 300:
        # 请求成功但页面没有明显文案：刷新概览页二次确认
        log("ℹ️ 续期请求返回 2xx 且无失败提示，刷新概览页二次确认...")
        page.wait_for_timeout(1500)
        try:
            page.reload(wait_until="domcontentloaded", timeout=45000)
            wait_cloudflare(page, timeout=20)
            page.wait_for_timeout(1500)
            new_text = page.inner_text("body")
        except Exception:
            new_text = after_text
        if SUCCESS_RE.search(new_text[-3000:]) or (before_text and new_text != before_text and not FAIL_RE.search(new_text[-2000:])):
            log("✅ 续期成功（二次确认通过）")
            shot(page, "renew_success.png")
            notify(tg_msg("✅ 续期成功"), photo="renew_success.png")
            return True, "续期成功"
        log("⚠️ 续期请求 2xx，但刷新后未发现明确的成功文案，按成功处理（请查看截图确认）")
        shot(page, "renew_result_uncertain.png")
        notify(tg_msg("⚠️ 续期请求已提交", "接口返回 2xx，页面未见明确提示，请查看截图确认"), photo="renew_result_uncertain.png")
        return True, "请求已提交(2xx)，结果待确认"

    log("❌ 续期未成功：未检测到成功提示或有效请求")
    dump_page_hint(page)
    shot(page, "renew_failed.png")
    notify(tg_msg("❌ 续期失败", "点击续期后未检测到成功反馈，请查看截图确认"), photo="renew_failed.png")
    return False, "未检测到成功反馈"


# --------------------------------------------------------------------------
# Cookie 导出
# --------------------------------------------------------------------------
def export_cookie(ctx, env_cookie_name):
    """仅在会话确认有效时调用，避免用失效 Cookie 覆盖有效 Secret。"""
    cookies = cookie_jar(ctx)
    names = [c.get("name", "") for c in cookies]
    log(f"🍪 当前 {SITE_HOST} Cookie: {', '.join(names) if names else '(空)'}")

    name, val = pick_session_cookie(ctx)
    if not name or not val:
        log("⚠️ 未找到可导出的会话 Cookie，跳过导出")
        return

    # 新会话 Cookie 名与当前配置不同 -> 写 new_cookie_name.txt
    if env_cookie_name and name != env_cookie_name:
        with open("new_cookie_name.txt", "w", encoding="utf-8") as f:
            f.write(name)
        log(f"ℹ️ 会话 Cookie 名变更: {env_cookie_name} -> {name}")

    if val != COOKIE_VALUE:
        with open("new_cookie.txt", "w", encoding="utf-8") as f:
            f.write(val)
        log(f"🍪 Cookie 已更新 ({name}), 长度={len(val)} -> new_cookie.txt")
    else:
        log("ℹ️ Cookie 与当前 Secret 一致，无需更新")


def detect_chrome_channel():
    """patchright 官方建议搭配真实 Google Chrome（Turnstile 通过率明显高于 bundled chromium）。
    BROWSER_CHANNEL 环境变量可强制指定；默认检测系统是否装了 Google Chrome。"""
    forced = (os.getenv("BROWSER_CHANNEL") or "").strip()
    if forced:
        return forced
    for path in ("/usr/bin/google-chrome", "/usr/bin/google-chrome-stable", "/opt/google/chrome/chrome"):
        if os.path.exists(path):
            return "chrome"
    return None


def launch_browser(p, proxy_cfg, tz, channel):
    kwargs = dict(
        user_data_dir=USER_DATA_DIR,
        headless=False,
        proxy=proxy_cfg,
        locale=BROWSER_LANG,
        timezone_id=tz or None,
        no_viewport=True,
        args=["--disable-dev-shm-usage", "--window-size=1440,900"],
    )
    if channel:
        try:
            ctx = p.chromium.launch_persistent_context(channel=channel, **kwargs)
            log(f"🌐 浏览器: {channel}（真实 Chrome）")
            return ctx
        except Exception as e:
            log(f"⚠️ 启动 {channel} 失败({e})，回退 patchright chromium")
    try:
        ctx = p.chromium.launch_persistent_context(**kwargs)
        log("🌐 浏览器: patchright chromium")
        return ctx
    except Exception as e:
        log(f"⚠️ 默认参数启动失败({e})，追加 --no-sandbox 重试")
        kwargs["args"] = list(kwargs["args"]) + ["--no-sandbox"]
        ctx = p.chromium.launch_persistent_context(**kwargs)
        log("🌐 浏览器: patchright chromium (--no-sandbox)")
        return ctx


# --------------------------------------------------------------------------
# 主流程
# --------------------------------------------------------------------------
def main():
    global SESSION_VALID, RENEWED
    log("#" * 36)
    log(f"  Meowlix FreeGP Auto Renew (修复版 {SCRIPT_VERSION})")
    log("#" * 36)
    log(f"🛠️ 脚本版本: {SCRIPT_VERSION}")
    log(f"🖥️ 服务器 ID: {SERVER_ID or '(未配置)'}")
    if EMAIL and PASSWORD:
        log(f"🔐 账号密码登录已配置: {mask_email(EMAIL)}（Cookie 失效时自动回退）")
    else:
        log("⚠️ 未配置账号密码回退登录（EMAIL / PASSWORD）")
    if IS_PROXY and PROXY_SERVER:
        log(f"🔗 代理可用: {PROXY_SERVER}（预检通过）")
    else:
        log("🔗 未使用代理（直连）⚠️ GitHub runner 出口是机房 IP，Cloudflare Turnstile 极难通过，请检查 NODE_LINK 是否被代理预检拒绝")
    geo = detect_exit_geo()
    exit_tz = (geo.get("timezone") or "").strip()
    effective_tz = BROWSER_TZ
    if exit_tz and BROWSER_TZ and exit_tz != BROWSER_TZ:
        log(f"⚠️ 浏览器时区({BROWSER_TZ}) 与出口 IP 时区({exit_tz}) 不一致，已自动改用出口时区以降低风控/Turnstile 难度")
        effective_tz = exit_tz
    elif not BROWSER_TZ and exit_tz:
        effective_tz = exit_tz
        log(f"ℹ️ 未配置 BROWSER_TZ，自动使用出口 IP 时区: {exit_tz}")
    log(f"🕒 浏览器时区: {effective_tz or '(跟随系统)'}  语言: {BROWSER_LANG}")

    if not SERVER_ID:
        log("❌ 缺少 SERVER_ID，无法继续")
        write_state()
        return 1

    os.makedirs(USER_DATA_DIR, exist_ok=True)

    proxy_cfg = None
    if IS_PROXY and PROXY_SERVER:
        proxy_cfg = {"server": PROXY_SERVER}

    channel = detect_chrome_channel()
    with sync_playwright() as p:
        ctx = launch_browser(p, proxy_cfg, effective_tz, channel)
        try:
            ctx.add_init_script(STEALTH_INIT_JS)
        except Exception as e:
            log(f"⚠️ 注入隐身脚本失败: {e}")
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        page.set_default_timeout(20000)

        # 1) 注入环境变量里的会话 Cookie（仅当配置了有效的会话 Cookie 名）
        session_name = None
        if COOKIE_VALUE:
            if COOKIE_NAME and COOKIE_NAME.lower() in NON_SESSION_COOKIES:
                log(f"⚠️ COOKIE_NAME={COOKIE_NAME} 属于 Cloudflare/CSRF Cookie，已忽略该配置，改为自动识别")
            if COOKIE_NAME and COOKIE_NAME.lower() not in NON_SESSION_COOKIES:
                session_name = COOKIE_NAME
            else:
                session_name, _ = pick_session_cookie(ctx)
            if session_name:
                try:
                    ctx.add_cookies([{"name": session_name, "value": COOKIE_VALUE, "url": BASE_URL + "/"}])
                    log(f"✅ 已注入环境变量 Cookie: {session_name} (长度={len(COOKIE_VALUE)})")
                except Exception as e:
                    log(f"⚠️ 注入 Cookie 失败: {e}")
            else:
                log("⚠️ 无法确定会话 Cookie 名，跳过注入（将直接尝试访问）")

        # 2) 出口信息
        log_exit_ip(ctx, page, geo)

        # 3) 打开概览页，判断登录态
        ok = open_overview(page)
        if ok:
            SESSION_VALID = True
            probe_api_client(ctx)  # 仅打印辅助信息，不作为判定依据
        else:
            # 会话失效 -> 账密回退登录
            log("❌ 会话已过期，无法续期")
            if password_login(page):
                ok = open_overview(page)
                if ok:
                    SESSION_VALID = True
                else:
                    log("❌ 登录后仍无法进入服务器概览页，终止")
                    shot(page, "renew_overview_blocked.png")
                    notify(tg_msg("❌ 无法进入概览页", "账号密码登录成功，但仍无法进入服务器概览页，请检查 SERVER_ID 或账号权限"),
                           photo="renew_overview_blocked.png")
            else:
                log("❌ 会话已过期且账号密码回退登录失败，无法续期")
                if not (EMAIL and PASSWORD):
                    shot(page, "renew_session_expired.png")
                    notify(tg_msg("❌ 会话已过期", "无法进入概览页，且未配置 EMAIL/PASSWORD 回退登录，请检查 Cookie 配置"),
                           photo="renew_session_expired.png")

        if not SESSION_VALID:
            write_state()
            try:
                ctx.storage_state(path="state.json")
                log("💾 已保存浏览器状态: state.json")
            except Exception:
                pass
            try:
                ctx.close()
            except Exception:
                pass
            return 1

        # 4) 执行续期
        RENEWED, detail = perform_renew(page)

        # 5) 仅在会话有效时导出 Cookie（账密登录成功也算有效）
        export_cookie(ctx, COOKIE_NAME)

        # 6) 保存状态
        try:
            ctx.storage_state(path="state.json")
            log("💾 已保存浏览器状态: state.json")
        except Exception as e:
            log(f"⚠️ 保存 state.json 失败: {e}")

        write_state()
        try:
            ctx.close()
        except Exception:
            pass

    return 0 if RENEWED else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SystemExit:
        raise
    except Exception as e:
        import traceback
        traceback.print_exc()
        try:
            write_state()
        except Exception:
            pass
        notify(tg_msg("❌ 续期脚本异常", f"{type(e).__name__}: {e}"))
        sys.exit(1)
