#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Meowlix FreeGP Auto Renew (v11 · SeleniumBase UC 版 2026-12-27)

思路参考 https://github.com/eooce/Auto-Renew-Bothosting ：
  - GitHub Actions 使用 windows-latest（真实桌面会话），浏览器层换成 SeleniumBase UC 模式（undetected chromedriver）；
  - Turnstile 用 4 级点击轮换：uc_gui_click_captcha(pyautogui 真实点击) → cdp.solve_captcha → OS 级坐标点击(ctypes)
    → cdp.click_captcha，以隐藏域 input[name=cf-turnstile-response] 是否拿到 token 判定通过；
  - 代理由 setup_proxy.ps1 调 scripts/build_proxy.py 生成 sing-box 配置，本地 socks5://127.0.0.1:1080。

站点逻辑（freegp.meowlix.cc）：
  1. 只用账号密码登录（EMAIL / PASSWORD，和参考仓库一致），不再依赖随时会过期的 Cookie；
  2. 登录页填写 Email / Password → 通过 Turnstile → 提交 → 校验已离开登录页；
  3. 进入 /server/{SERVER_ID}/overview → 点续期按钮 → 校验提示/请求结果 → 写 session_state.json。

环境变量：
  SERVER_ID, EMAIL, PASSWORD, TG_BOT_TOKEN, TG_CHAT_ID,
  BROWSER_TZ, BROWSER_LANG, IS_PROXY, PROXY_SERVER, HEADLESS, BASE_URL, NOTIFY_COOLDOWN
"""
import ctypes
import hashlib
import json
import os
import random
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone

try:
    import requests
except Exception:  # pragma: no cover
    requests = None

from seleniumbase import SB

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

# --------------------------------------------------------------------------
# 配置
# --------------------------------------------------------------------------
BASE_URL = (os.getenv("BASE_URL") or "https://freegp.meowlix.cc").rstrip("/")
SERVER_ID = (os.getenv("SERVER_ID") or "").strip()
EMAIL = (os.getenv("EMAIL") or "").strip()
PASSWORD = os.getenv("PASSWORD") or ""
TG_BOT_TOKEN = (os.getenv("TG_BOT_TOKEN") or "").strip()
TG_CHAT_ID = (os.getenv("TG_CHAT_ID") or "").strip()
BROWSER_TZ = (os.getenv("BROWSER_TZ") or "").strip()
BROWSER_LANG = (os.getenv("BROWSER_LANG") or "en-US").strip()
NOTIFY_COOLDOWN = (os.getenv("NOTIFY_COOLDOWN") or "false").strip().lower() in ("1", "true", "yes", "on")
IS_PROXY = (os.getenv("IS_PROXY") or "false").strip().lower() in ("1", "true", "yes", "on")
PROXY_SERVER = (os.getenv("PROXY_SERVER") or "").strip()
HEADLESS = (os.getenv("HEADLESS") or "false").strip().lower() in ("1", "true", "yes", "on")

SITE_HOST = re.sub(r"^https?://", "", BASE_URL).split("/")[0]
STATE_FILE = "session_state.json"
SCRIPT_VERSION = "v11.1-2026-12-27-sb"

SESSION_VALID = False
RENEWED = False
NOT_DUE = False
OUTCOME = "failed"
EFFECTIVE_TZ = ""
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
                "outcome": OUTCOME,
                "version": SCRIPT_VERSION,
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


def shot(sb, name):
    try:
        sb.save_screenshot(name)
        log(f"📷 截图: {name}")
        return name
    except Exception as e:
        log(f"⚠️ 截图失败({name}): {e}")
        return None


# --------------------------------------------------------------------------
# JS 工具
# --------------------------------------------------------------------------
def js(sb, script, default=None, errors=None):
    """执行注入 JS（脚本内可直接 return）；execute_script 失败时退回 sb.cdp.evaluate。"""
    try:
        result = sb.execute_script(script)
        return default if result is None else result
    except Exception as e:
        if errors is not None:
            errors.append(f"execute_script: {type(e).__name__}: {e}")
        try:
            result = sb.cdp.evaluate("(function(){ " + script + " })()")
            return default if result is None else result
        except Exception as e2:
            if errors is not None:
                errors.append(f"cdp.evaluate: {type(e2).__name__}: {e2}")
            return default


def body_text(sb):
    return str(js(sb, "return document.body ? (document.body.innerText || '') : '';", "") or "")


# --------------------------------------------------------------------------
# Cloudflare Turnstile（移植自 eooce/Auto-Renew-Bothosting，4 级点击 + token 判定）
# --------------------------------------------------------------------------
TURNSTILE_TOKEN_JS = """
try { if (window.turnstile && window.turnstile.getResponse) {
        var t = window.turnstile.getResponse(); if (t) return t; } } catch (e) {}
var el = document.querySelector('input[name="cf-turnstile-response"]');
return el ? (el.value || '') : '';
"""

TURNSTILE_EXISTS_JS = """
return document.querySelector(
    'input[name="cf-turnstile-response"], iframe[src*="challenges.cloudflare.com"], .cf-turnstile'
) !== null;
"""

TS_COORDS_JS = """
function findWidget(root) {
    var els = root.querySelectorAll(
        'iframe[src*="challenges.cloudflare.com"], .cf-turnstile, [id*="cf-chl"]');
    for (var i = 0; i < els.length; i++) {
        var r = els[i].getBoundingClientRect();
        if (r.width > 50 && r.height > 20) return els[i];
    }
    var all = root.querySelectorAll('*');
    for (var j = 0; j < all.length; j++) {
        if (all[j].shadowRoot) {
            var f = findWidget(all[j].shadowRoot);
            if (f) return f;
        }
    }
    return null;
}
function boxFromTokenInput() {
    var el = document.querySelector('input[name="cf-turnstile-response"]');
    var cur = el ? el.parentElement : null;
    for (var k = 0; k < 6 && cur; k++) {
        var r = cur.getBoundingClientRect();
        if (r.width > 100 && r.width < 600 && r.height > 30 && r.height < 140) return cur;
        cur = cur.parentElement;
    }
    return null;
}
var hit = findWidget(document) || boxFromTokenInput();
if (!hit) return null;
var hr = hit.getBoundingClientRect();
if (hr.y < 0 || hr.y + hr.height > window.innerHeight) {
    try { hit.scrollIntoView({block: "center"}); } catch (e) {}
    hr = hit.getBoundingClientRect();
}
return {cx: Math.round(hr.x + __XPAD__), cy: Math.round(hr.y + hr.height / 2)};
"""

TURNSTILE_STATE_JS = """
function findWidget(root) {
    var els = root.querySelectorAll(
        'iframe[src*="challenges.cloudflare.com"], .cf-turnstile, [id*="cf-chl"]');
    for (var i = 0; i < els.length; i++) {
        var r = els[i].getBoundingClientRect();
        if (r.width > 50 && r.height > 20) return els[i];
    }
    var all = root.querySelectorAll('*');
    for (var j = 0; j < all.length; j++) {
        if (all[j].shadowRoot) {
            var f = findWidget(all[j].shadowRoot);
            if (f) return f;
        }
    }
    return null;
}
var w = findWidget(document);
var ifr = null;
if (w && w.tagName === 'IFRAME') {
    var wr = w.getBoundingClientRect();
    ifr = {x: Math.round(wr.x), y: Math.round(wr.y), w: Math.round(wr.width), h: Math.round(wr.height)};
}
var inp = document.querySelector('input[name="cf-turnstile-response"]');
var tok = '';
try { if (window.turnstile && window.turnstile.getResponse) tok = window.turnstile.getResponse() || ''; } catch (e) {}
if (!tok && inp) tok = inp.value || '';
var env = {};
try {
    env.tz = Intl.DateTimeFormat().resolvedOptions().timeZone;
    env.wd = navigator.webdriver;
    env.lang = navigator.language;
    env.focus = document.hasFocus();
    env.vis = document.visibilityState;
} catch (e) { env.err = String(e); }
return {iframe: ifr, present: !!inp, token: tok.length, ts: typeof window.turnstile, env: env,
        win: [window.screenX, window.screenY, window.outerHeight, window.innerHeight, window.devicePixelRatio]};
"""

FIRST_WAIT = 8.0
CLICK_RETRY = 10.0
CLICK_JITTER = 3.0
XPAD = 30


def diag_turnstile_dom(sb, errors=None):
    snap = js(sb, """
        var out = [];
        var ifr = document.querySelectorAll('iframe');
        out.push('top-doc iframes: ' + ifr.length);
        for (var i = 0; i < ifr.length; i++) {
            var r = ifr[i].getBoundingClientRect();
            out.push('iframe w=' + Math.round(r.width) + ' h=' + Math.round(r.height) + ' src=' + (ifr[i].src || '').slice(0, 90));
        }
        var ts = document.querySelectorAll('[class*="turnstile"], [id*="turnstile"], input[name="cf-turnstile-response"]');
        out.push('turnstile-ish elements: ' + ts.length);
        for (var j = 0; j < ts.length; j++) {
            var rr = ts[j].getBoundingClientRect();
            out.push(' - ' + ts[j].tagName + ' w=' + Math.round(rr.width) + ' h=' + Math.round(rr.height));
        }
        out.push('window.turnstile=' + (typeof window.turnstile) + ' readyState=' + document.readyState);
        return out.join('\\n');
    """, "")
    for line in str(snap).splitlines():
        log("   [diag] " + line)
    if errors:
        for err in errors:
            log("   [diag][exec-error] " + str(err)[:200])


def apply_timezone(sb, tz=None):
    """把浏览器时区对齐出口 IP，避免 Turnstile 时区不一致判定。"""
    tz = tz or EFFECTIVE_TZ
    if not tz:
        return
    try:
        sb.driver.execute_cdp_cmd("Emulation.setTimezoneOverride", {"timezoneId": tz})
    except Exception:
        pass


def _cdp_turnstile_iframes(sb):
    """用 CDP 穿透 closed shadow root 找 Turnstile iframe。返回 [{src, box}] 或 None。"""
    try:
        doc = sb.driver.execute_cdp_cmd("DOM.getDocument", {"depth": -1, "pierce": True})
    except Exception:
        return None
    out = []

    def walk(n):
        if n.get("nodeName") == "IFRAME":
            attrs = n.get("attributes") or []
            src = ""
            for i in range(0, len(attrs) - 1, 2):
                if attrs[i] == "src":
                    src = attrs[i + 1]
            if "cloudflare" in src or "challenge" in src:
                box = None
                try:
                    m = sb.driver.execute_cdp_cmd(
                        "DOM.getBoxModel", {"nodeId": n.get("nodeId")})["model"]["border"]
                    box = [round(m[0]), round(m[1]), round(m[2] - m[0]), round(m[5] - m[1])]
                except Exception:
                    pass
                out.append({"src": src[:110], "box": box, "hasDoc": bool(n.get("contentDocument"))})
        for c in (n.get("children") or []):
            walk(c)
        for c in (n.get("shadowRoots") or []):
            walk(c)

    walk(doc.get("root", {}))
    return out


def _activate_window():
    if os.name == "nt" or not shutil.which("xdotool"):
        return
    for cls in ["chrome", "chromium", "Chromium", "Chrome", "google-chrome"]:
        try:
            r = subprocess.run(["xdotool", "search", "--onlyvisible", "--class", cls],
                               capture_output=True, text=True, timeout=3)
            wids = [w for w in r.stdout.strip().split("\n") if w.strip()]
            if wids:
                subprocess.run(["xdotool", "windowactivate", "--sync", wids[0]],
                               timeout=3, stderr=subprocess.DEVNULL)
                time.sleep(0.2)
                return
        except Exception:
            pass


def _windows_mouse_click(x, y):
    try:
        user32 = ctypes.windll.user32
        user32.SetCursorPos(int(x), int(y))
        time.sleep(0.08)
        user32.mouse_event(0x0002, 0, 0, 0, 0)   # LEFTDOWN
        time.sleep(0.03)
        user32.mouse_event(0x0004, 0, 0, 0, 0)   # LEFTUP
        return True
    except Exception:
        return False


def _os_click(x, y):
    """OS 级真实鼠标点击（Windows ctypes / Linux xdotool）。"""
    if os.name == "nt":
        return _windows_mouse_click(x, y)
    if not shutil.which("xdotool"):
        return False
    _activate_window()
    try:
        subprocess.run(["xdotool", "mousemove", "--sync", str(int(x)), str(int(y))],
                       timeout=3, stderr=subprocess.DEVNULL)
        time.sleep(0.15)
        r = subprocess.run(["xdotool", "click", "1"], timeout=2, stderr=subprocess.DEVNULL)
        return r.returncode == 0
    except Exception:
        return False


def _click_turnstile_os(sb, locate_timeout=10, xpad=XPAD):
    """Tier 2: 视口坐标换算成屏幕坐标后 OS 级点击（含 DPI 校正）。"""
    coords = None
    errors = []
    deadline = time.time() + locate_timeout
    script = TS_COORDS_JS.replace("__XPAD__", str(xpad))
    while time.time() < deadline:
        coords = js(sb, script, None, errors)
        if coords:
            break
        time.sleep(1)
    if not coords:
        log("⚠️ 无法定位 Turnstile 坐标, 打印现场诊断:")
        diag_turnstile_dom(sb, errors)
        return False
    try:
        wi = js(sb, "return '' + (window.screenX || 0) + '|' + (window.screenY || 0) + '|' +"
                    " window.outerHeight + '|' + window.innerHeight + '|' +"
                    " (window.devicePixelRatio || 1);", "")
        parts = str(wi).split("|")
        sx, sy = int(float(parts[0] or 0)), int(float(parts[1] or 0))
        bar = int(float(parts[2] or 800)) - int(float(parts[3] or 768))
        dpr = float(parts[4] or 1) or 1.0
        ax = int(coords["cx"]) + sx
        ay = int(coords["cy"]) + sy + bar
        log(f"🖱️ 底层点击 Turnstile ({ax}, {ay}) [dpr={dpr}]")
        _os_click(ax, ay)
        time.sleep(3)
        return True
    except Exception as e:
        log(f"⚠️ 底层点击失败: {e}")
        return False


def click_turnstile(sb, tier=0, locate_timeout=10, xpad=XPAD):
    """单次点击尝试，按 tier 轮换（每轮只点一次，不连点）：
    0: driver.uc_gui_click_captcha() —— SeleniumBase 官方 UC 方案（pyautogui 真实点击）
    1: sb.cdp.solve_captcha()        —— CDP 可信点击
    2: OS 级坐标点击（Windows ctypes / Linux xdotool）
    3: sb.cdp.click_captcha()        —— 兜底
    """
    drv = getattr(sb, "driver", None)
    cdp = getattr(sb, "cdp", None)
    if tier == 0:
        if drv is not None and hasattr(drv, "uc_gui_click_captcha"):
            try:
                log("🖱️ 调用 driver.uc_gui_click_captcha() ...")
                drv.uc_gui_click_captcha()
                return True
            except Exception as e:
                log(f"⚠️ uc_gui_click_captcha 出错: {e}")
        return False
    if tier == 1:
        if cdp is not None and hasattr(cdp, "solve_captcha"):
            try:
                log("🖱️ 调用 sb.cdp.solve_captcha() ...")
                cdp.solve_captcha()
                return True
            except Exception as e:
                log(f"⚠️ solve_captcha 出错: {e}")
        return False
    if tier == 2:
        return _click_turnstile_os(sb, locate_timeout=locate_timeout, xpad=xpad)
    if tier == 3:
        if cdp is not None and hasattr(cdp, "click_captcha"):
            try:
                log("🖱️ 调用 sb.cdp.click_captcha() ...")
                cdp.click_captcha()
                return True
            except Exception as e:
                log(f"⚠️ click_captcha 出错: {e}")
        return False
    return False


def turnstile_token(sb):
    token = js(sb, TURNSTILE_TOKEN_JS, "")
    return token if isinstance(token, str) else ""


def turnstile_exists(sb):
    try:
        return bool(js(sb, TURNSTILE_EXISTS_JS, False))
    except Exception:
        return False


def wait_turnstile_present(sb, timeout=12, interval=1.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if turnstile_exists(sb):
            return True
        time.sleep(interval)
    return False


def solve_turnstile(sb, timeout=120, tag="Turnstile", first_wait=FIRST_WAIT,
                    click_retry=CLICK_RETRY, click_jitter=CLICK_JITTER, xpad=XPAD):
    """轮询 token；每轮最多点一次，轮换 4 种点击方式；点击后等满一轮看 token。"""
    if turnstile_token(sb):
        log(f"✅ {tag}已有 token")
        return True
    deadline = time.time() + timeout
    next_click = time.time() + first_wait
    clicks = 0
    attempts = 0
    while time.time() < deadline:
        if turnstile_token(sb):
            log(f"✅ {tag}已通过(已获取 token)")
            return True
        if time.time() >= next_click:
            clicks += 1
            apply_timezone(sb)
            st = js(sb, TURNSTILE_STATE_JS, {}) or {}
            log(f"🔎 第 {clicks} 轮状态: present={st.get('present')} iframe={st.get('iframe')} "
                f"token={st.get('token')} ts={st.get('ts')} win={st.get('win')} env={st.get('env')}")
            cdp_ifr = _cdp_turnstile_iframes(sb)
            if cdp_ifr is not None:
                log(f"🔎 CDP 穿透 iframe: {cdp_ifr}")
            if st.get("present") or st.get("iframe"):
                tier = attempts % 4
                attempts += 1
                log(f"🖱️ 第 {clicks} 次点击 Turnstile 验证框 (方式 {tier + 1}/4)...")
                click_turnstile(sb, tier=tier, xpad=xpad)
                try:
                    shot(sb, "turnstile_debug.png")
                    time.sleep(1.5)
                    shot(sb, "turnstile_after.png")
                except Exception:
                    pass
            else:
                log(f"⏳ {tag}组件尚未渲染, 不点击, 等待 token...")
            next_click = time.time() + click_retry + random.uniform(0, click_jitter)
        time.sleep(2)
    ok = bool(turnstile_token(sb))
    log(f"{'✅' if ok else '❌'} {tag}{'已通过' if ok else '未通过'}")
    return ok


def handle_turnstile(sb, timeout=120, tag="Turnstile"):
    if not wait_turnstile_present(sb, timeout=20):
        log("ℹ️ 未检测到 Turnstile 组件，视为无需验证")
        return True
    log("🛡️ 处理 Turnstile 验证...")
    return solve_turnstile(sb, timeout=timeout, tag=tag, first_wait=FIRST_WAIT)


# --------------------------------------------------------------------------
# 出口 IP / 时区
# --------------------------------------------------------------------------
def _requests_proxy():
    if not (IS_PROXY and PROXY_SERVER):
        return None
    p = PROXY_SERVER
    if p.startswith("socks5://"):
        p = "socks5h://" + p[len("socks5://"):]
    return {"http": p, "https": p}


def detect_exit_geo():
    if not requests:
        return {}
    proxies = _requests_proxy()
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
        except Exception as e:
            log(f"⚠️ 出口探测({url})失败: {type(e).__name__}: {str(e)[:120]}")
            continue
    return {}


def log_exit_ip(geo):
    if geo:
        loc = "/".join([x for x in (geo.get("city"), geo.get("country")) if x]) or "?"
        log(f"📍 当前出口 IP: {geo.get('ip', '?')}  位置: {loc}  时区: {geo.get('timezone') or '?'}")
    else:
        log("⚠️ 未能获取出口 IP 信息")


# --------------------------------------------------------------------------
# 登录态
# --------------------------------------------------------------------------
def is_login_url(url):
    try:
        path = re.sub(r"^https?://[^/]+", "", url or "").lower()
    except Exception:
        path = (url or "").lower()
    return any(k in path for k in ("/auth/login", "/login", "/signin", "/sign-in", "/auth/signin"))


def page_looks_like_login(sb):
    try:
        if is_login_url(sb.get_current_url() or ""):
            return True
    except Exception:
        pass
    try:
        vis = js(sb, """
            var pw = document.querySelectorAll("input[type='password']");
            for (var i = 0; i < pw.length; i++) {
                var r = pw[i].getBoundingClientRect();
                if (r.width > 0 && r.height > 0) return true;
            }
            return false;
        """, False)
        if vis:
            return True
    except Exception:
        pass
    try:
        body = body_text(sb)[:2500].lower()
        if "sign in to start" in body:
            return True
        if "sign in" in body and "password" in body and ("forgot your password" in body or "continue with discord" in body):
            return True
    except Exception:
        pass
    return False


def wait_cloudflare(sb, timeout=45):
    deadline = time.time() + timeout
    warned = False
    while time.time() < deadline:
        try:
            title = (sb.get_title() or "").lower()
        except Exception:
            title = ""
        blocked = any(k in title for k in ("just a moment", "attention required", "checking your browser"))
        if not blocked:
            try:
                html = (sb.get_page_source() or "")[:4000].lower()
            except Exception:
                html = ""
            blocked = ("cf-chl" in html) or ("challenge-platform" in html and "just a moment" in html)
        if not blocked:
            return True
        if not warned:
            log("⏳ 等待 Cloudflare 校验...")
            warned = True
        sb.sleep(1)
    return False


def open_overview(sb):
    """打开服务器概览页；返回 True 表示仍在概览页（未跳登录）。"""
    url = f"{BASE_URL}/server/{SERVER_ID}/overview"
    log(f"🔄 前往服务器概览页: {url}")
    try:
        sb.open(url)
    except Exception as e:
        log(f"⚠️ 概览页打开异常: {type(e).__name__}: {str(e)[:120]}")
    try:
        sb.wait_for_ready_state_complete()
    except Exception:
        pass
    apply_timezone(sb)
    if not wait_cloudflare(sb):
        log("❌ Cloudflare 挑战未通过（IP 可能被标记或代理不可用）")
        shot(sb, "cf_blocked.png")
        return False
    sb.sleep(2.5)
    cur = ""
    try:
        cur = sb.get_current_url() or ""
    except Exception:
        pass
    if is_login_url(cur) or page_looks_like_login(sb):
        log(f"⚠️ 概览页被重定向到登录页: {cur}")
        return False
    log(f"✅ 已进入服务器概览页: {cur}")
    return True


# --------------------------------------------------------------------------
# 账号密码登录
# --------------------------------------------------------------------------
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


def first_visible(sb, selectors):
    for sel in selectors:
        try:
            if sb.is_element_visible(sel):
                return sel
        except Exception:
            continue
    return None


def fill_field(sb, sel, text):
    """填输入框：优先 WebDriver 真实键入；值不对时用原生 setter + input 事件兜底（兼容 React 受控组件）。"""
    try:
        sb.click(sel)
    except Exception:
        pass
    try:
        sb.type(sel, text)
    except Exception:
        pass
    try:
        cur = js(sb, f"var e=document.querySelector({json.dumps(sel)}); return e ? (e.value || '') : '';", "")
        if cur != text:
            js(sb, """
                var e = document.querySelector(__SEL__);
                if (!e) return false;
                var proto = e instanceof HTMLTextAreaElement ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
                var setter = Object.getOwnPropertyDescriptor(proto, 'value').set;
                e.focus();
                setter.call(e, __VAL__);
                e.dispatchEvent(new Event('input', {bubbles: true}));
                e.dispatchEvent(new Event('change', {bubbles: true}));
                return true;
            """.replace("__SEL__", json.dumps(sel)).replace("__VAL__", json.dumps(text)), False)
            log(f"ℹ️ 输入框 {sel} 已通过 JS 兜底填值")
    except Exception:
        pass


SUBMIT_BTN_JS = """
var cands = document.querySelectorAll("button[type='submit'], form button, button, input[type='submit']");
var RE = /sign\\s*in|log\\s*in|登录|submit/i;
var best = null, bestScore = -1;
for (var i = 0; i < cands.length; i++) {
    var e = cands[i];
    var r = e.getBoundingClientRect();
    if (r.width < 8 || r.height < 8) continue;
    var st = getComputedStyle(e);
    if (st.visibility === 'hidden' || st.display === 'none') continue;
    var txt = (e.innerText || e.value || '').trim();
    var score = 0;
    if (String(e.type || '').toLowerCase() === 'submit') score += 2;
    if (RE.test(txt)) score += 3;
    if (e.closest('form')) score += 1;
    if (score > bestScore) { bestScore = score; best = e; }
}
if (!best || bestScore < 3) return null;
var old = document.querySelectorAll('[data-mw-submit]');
for (var k = 0; k < old.length; k++) old[k].removeAttribute('data-mw-submit');
best.setAttribute('data-mw-submit', '1');
return {text: (best.innerText || best.value || '').trim().slice(0, 40), disabled: !!best.disabled};
"""


def find_submit_button(sb):
    try:
        return js(sb, SUBMIT_BTN_JS, None)
    except Exception:
        return None


def click_tagged(sb, attr):
    """点击被 JS 打了标记的元素；失败退回 JS 原生 click。"""
    sel = f"[{attr}='1']"
    try:
        sb.click(sel)
        return True
    except Exception:
        try:
            return bool(js(sb, f"var e=document.querySelector({json.dumps(sel)}); if(e){{e.click(); return true;}} return false;", False))
        except Exception:
            return False


def password_login(sb):
    if not (EMAIL and PASSWORD):
        log("❌ 未配置 EMAIL / PASSWORD，无法回退登录")
        return False
    log(f"🔐 会话失效，尝试账号密码登录: {mask_email(EMAIL)}")
    for cn in ("cf_clearance", "__cf_bm", "__cfruid"):
        try:
            sb.driver.execute_cdp_cmd("Network.deleteCookies", {"name": cn, "url": BASE_URL + "/"})
        except Exception:
            pass
    try:
        sb.open(BASE_URL + "/auth/login")
        sb.wait_for_ready_state_complete()
    except Exception as e:
        log(f"⚠️ 登录页打开异常: {type(e).__name__}: {str(e)[:120]}")
    apply_timezone(sb)
    if not wait_cloudflare(sb):
        log("❌ 登录页 Cloudflare 挑战未通过")
        shot(sb, "login_cf_blocked.png")
        return False
    deadline = time.time() + 15
    while time.time() < deadline:
        if first_visible(sb, PASSWORD_SELECTORS):
            break
        sb.sleep(1)
    sb.sleep(0.8)

    email_sel = first_visible(sb, EMAIL_SELECTORS)
    pwd_sel = first_visible(sb, PASSWORD_SELECTORS)
    if not email_sel or not pwd_sel:
        log(f"❌ 登录表单未找到（email={email_sel}, password={pwd_sel}）")
        shot(sb, "login_form_missing.png")
        notify(tg_msg("❌ 登录表单未找到", "登录页结构可能已改版，请查看截图"), photo="login_form_missing.png")
        return False
    fill_field(sb, email_sel, EMAIL)
    fill_field(sb, pwd_sel, PASSWORD)
    sb.sleep(1)

    ts_ok = handle_turnstile(sb, timeout=60, tag="登录页 Turnstile")
    if not ts_ok:
        log("🔁 第一次 Turnstile 未通过，刷新登录页重试（2/2）...")
        try:
            sb.refresh()
            sb.wait_for_ready_state_complete()
        except Exception:
            try:
                sb.open(BASE_URL + "/auth/login")
            except Exception:
                pass
        wait_cloudflare(sb, timeout=20)
        sb.sleep(2)
        apply_timezone(sb)
        email_sel = first_visible(sb, EMAIL_SELECTORS)
        pwd_sel = first_visible(sb, PASSWORD_SELECTORS)
        if email_sel and pwd_sel:
            fill_field(sb, email_sel, EMAIL)
            fill_field(sb, pwd_sel, PASSWORD)
            ts_ok = handle_turnstile(sb, timeout=60, tag="登录页 Turnstile(重试)")
        else:
            log("⚠️ 刷新后未找到登录表单，无法重试 Turnstile")
    if not ts_ok:
        shot(sb, "login_turnstile_failed.png")
        notify(tg_msg("❌ 人机校验未通过",
                      "登录页 Cloudflare Turnstile 两次校验均失败；多为出口 IP 被 Cloudflare 标记，"
                      "建议更换 NODE_LINK 节点（住宅/风险更低的 IP）后重试"),
               photo="login_turnstile_failed.png")
        return False

    # 等 Sign in 按钮可用（Turnstile token 生效有延迟）
    info = None
    for _ in range(12):
        info = find_submit_button(sb)
        if info and not info.get("disabled"):
            break
        sb.sleep(1)
    if info and not info.get("disabled"):
        log(f"🖱️ 点击登录按钮: 「{info.get('text')}」")
        click_tagged(sb, "data-mw-submit")
    else:
        log("ℹ️ 登录按钮不可用或未找到，改用回车提交")
        try:
            sb.press_keys(pwd_sel, "\n")
        except Exception:
            pass

    log("⏳ 等待登录结果...")
    deadline = time.time() + 25
    while time.time() < deadline:
        sb.sleep(1)
        try:
            if not page_looks_like_login(sb):
                break
        except Exception:
            pass
    sb.sleep(1.2)

    toast = collect_toast(sb)
    body = (body_text(sb)[:6000] + " " + toast).lower()
    err_words = ("invalid credentials", "incorrect", "wrong password", "password is incorrect",
                 "密码错误", "账号或密码", "credentials do not match", "too many", "invalid email",
                 "these credentials do not match", "login failed", "authentication failed")
    for w in err_words:
        if w in body:
            log(f"❌ 账号密码登录失败：页面提示包含「{w}」")
            shot(sb, "login_failed.png")
            notify(tg_msg("❌ 账号密码登录被拒绝", f"页面提示包含「{w}」，请检查 EMAIL / PASSWORD 配置"), photo="login_failed.png")
            return False

    if page_looks_like_login(sb):
        log(f"❌ 登录后仍停留在登录页: {sb.get_current_url()}")
        shot(sb, "login_failed.png")
        notify(tg_msg("❌ 账号密码登录未成功", "登录后仍停留在登录页（可能触发风控或密码错误），请查看截图"), photo="login_failed.png")
        return False

    log("✅ 账号密码登录成功，已离开登录页")
    return True


# --------------------------------------------------------------------------
# 续期
# --------------------------------------------------------------------------
SUCCESS_RE = re.compile(r"(续期成功|续期完成|续期已成功|延长成功|renew(ed)?\s+success|successfully\s+renewed|renewal\s+(success|complete))", re.I)
FAIL_RE = re.compile(r"(续期失败|续期未成功|暂不可续期|无法续期|尚未到期|冷却|too\s+early|not\s+due|renew\s+failed|error|failed|请稍后再试)", re.I)
COOLDOWN_RE = re.compile(r"(?:renew\s+in|renewal\s+cooldown|冷却)\s*[:：]?\s*(\d{1,2}:\d{2}:\d{2})", re.I)

FIND_RENEW_JS = """
var RE = /续期|立即续期|免费续期|Renew|Extend|延长/i;
var els = document.querySelectorAll("button, a, [role='button'], input[type='submit'], input[type='button']");
var best = null, bestScore = -1;
for (var i = 0; i < els.length; i++) {
    var e = els[i];
    var r = e.getBoundingClientRect();
    if (r.width < 8 || r.height < 8) continue;
    var st = getComputedStyle(e);
    if (st.visibility === 'hidden' || st.display === 'none' || parseFloat(st.opacity) === 0) continue;
    var txt = (e.innerText || e.value || '').trim();
    var meta = txt + ' ' + (e.id || '') + ' ' + String(e.className || '') + ' ' + (e.getAttribute('href') || '');
    if (!RE.test(meta)) continue;
    var score = 1;
    if (RE.test(txt)) score += 2;
    if (String(e.tagName).toUpperCase() === 'BUTTON') score += 1;
    if (e.disabled) score -= 1;
    if (score > bestScore) { bestScore = score; best = e; }
}
if (!best) return null;
var old = document.querySelectorAll('[data-mw-renew]');
for (var k = 0; k < old.length; k++) old[k].removeAttribute('data-mw-renew');
best.setAttribute('data-mw-renew', '1');
return {text: (best.innerText || best.value || '').trim().slice(0, 60), tag: best.tagName,
        disabled: !!best.disabled, cls: String(best.className || '').slice(0, 80)};
"""

NET_HOOK_JS = """
(function(){
  if (window.__mwNetInstalled) return true;
  window.__mwNetInstalled = true;
  window.__mwNet = [];
  var _fetch = window.fetch;
  if (_fetch) {
    window.fetch = function(input, init){
      var m = (init && init.method) || (input && input.method) || 'GET';
      var u = (input && input.url) || String(input);
      var p = _fetch.apply(this, arguments);
      try {
        p.then(function(r){
          try { window.__mwNet.push({m: String(m).toUpperCase(), u: String(r.url || u), s: r.status, t: Date.now()}); } catch(e){}
        }, function(){});
      } catch(e){}
      return p;
    };
  }
  var _open = XMLHttpRequest.prototype.open, _send = XMLHttpRequest.prototype.send;
  XMLHttpRequest.prototype.open = function(m, u){ this.__mwM = m; this.__mwU = u; return _open.apply(this, arguments); };
  XMLHttpRequest.prototype.send = function(){
    var xhr = this;
    try { xhr.addEventListener('loadend', function(){ try { window.__mwNet.push({m: String(xhr.__mwM||'GET').toUpperCase(), u: String(xhr.__mwU||''), s: xhr.status, t: Date.now()}); } catch(e){} }); } catch(e){}
    return _send.apply(this, arguments);
  };
  return true;
})();
"""

COLLECT_TOAST_JS = """
var out = [];
var sels = ['.toast', '.Toastify__toast', '[role="alert"]', '.alert', '.swal2-popup', '.modal.show',
            '[class*="toast" i]', '[class*="notification" i]', '[class*="error" i]'];
for (var i = 0; i < sels.length; i++) {
    var els;
    try { els = document.querySelectorAll(sels[i]); } catch (e) { continue; }
    for (var j = 0; j < Math.min(els.length, 4); j++) {
        var e = els[j];
        var r = e.getBoundingClientRect();
        if (r.width <= 0 || r.height <= 0) continue;
        var t = (e.innerText || '').trim();
        if (t) out.push(t.slice(0, 200));
    }
}
return out.join(' | ');
"""


def collect_toast(sb):
    try:
        t = js(sb, COLLECT_TOAST_JS, "")
        return re.sub(r"\s+", " ", str(t or "")).strip()
    except Exception:
        return ""


def get_net_log(sb):
    try:
        rows = js(sb, "return window.__mwNet || [];", []) or []
        return rows if isinstance(rows, list) else []
    except Exception:
        return []


def dump_page_hint(sb):
    try:
        log(f"ℹ️ 页面诊断: title={sb.get_title()!r} url={sb.get_current_url()}")
    except Exception:
        pass
    try:
        log("ℹ️ 页面文本片段: " + re.sub(r"\s+", " ", body_text(sb))[:600])
    except Exception:
        pass
    try:
        info = js(sb, """
            var out = {btns: [], iframes: [], dialogs: []};
            var els = document.querySelectorAll("button, a[role='button'], input[type='submit'], input[type='button'], a");
            for (var i = 0; i < els.length && out.btns.length < 40; i++) {
                var e = els[i];
                var r = e.getBoundingClientRect();
                if (r.width < 8 || r.height < 8) continue;
                var t = (e.innerText || e.value || '').trim().replace(/\\s+/g, ' ');
                if (!t) continue;
                out.btns.push(t.slice(0, 30) + (e.disabled ? '(禁用)' : ''));
            }
            var ifr = document.querySelectorAll('iframe');
            for (var j = 0; j < ifr.length; j++) {
                var rr = ifr[j].getBoundingClientRect();
                out.iframes.push(Math.round(rr.width) + 'x' + Math.round(rr.height) + ' ' + String(ifr[j].src || '').slice(0, 70));
            }
            var dlg = document.querySelectorAll('[role="dialog"], [aria-modal="true"], dialog, [class*="modal" i], [class*="dialog" i]');
            for (var k = 0; k < dlg.length; k++) {
                var dr = dlg[k].getBoundingClientRect();
                if (dr.width < 80 || dr.height < 30) continue;
                var dt = (dlg[k].innerText || '').replace(/\\s+/g, ' ').trim();
                if (dt) out.dialogs.push(dt.slice(0, 200));
            }
            return out;
        """, None)
        if isinstance(info, dict):
            log(f"ℹ️ 可见按钮: {info.get('btns')}")
            log(f"ℹ️ 页面 iframe: {info.get('iframes')}")
            if info.get("dialogs"):
                log(f"ℹ️ 可见弹窗: {info.get('dialogs')}")
    except Exception as e:
        log(f"⚠️ 诊断信息收集失败: {e}")
    try:
        net = get_net_log(sb)
        log(f"ℹ️ 网络记录(最近10条): {net[-10:]}")
    except Exception:
        pass


DIALOG_JS = """
var roots = document.querySelectorAll('[role="dialog"], [aria-modal="true"], dialog, [class*="modal" i], [class*="dialog" i]');
var RE_CONFIRM = /(continue with the free plan|continue with free|continue|confirm|renew|extend|yes|ok|确认|确定|继续|续期)/i;
var RE_SKIP = /(discord|google|github|cancel|close|取消|关闭|sign out|logout)/i;
var best = null, bestScore = -1, dlgText = "";
for (var i = 0; i < roots.length; i++) {
    var r = roots[i];
    var rr = r.getBoundingClientRect();
    if (rr.width < 100 || rr.height < 40) continue;
    var st = getComputedStyle(r);
    if (st.visibility === 'hidden' || st.display === 'none' || parseFloat(st.opacity) === 0) continue;
    var txt = (r.innerText || '').replace(/\\s+/g, ' ').trim();
    if (txt && !dlgText) dlgText = txt.slice(0, 300);
    var btns = r.querySelectorAll("button, a, [role='button'], input[type='submit'], input[type='button']");
    for (var j = 0; j < btns.length; j++) {
        var e = btns[j];
        var br = e.getBoundingClientRect();
        if (br.width < 8 || br.height < 8 || e.disabled) continue;
        var est = getComputedStyle(e);
        if (est.visibility === 'hidden' || est.display === 'none') continue;
        var t = (e.innerText || e.value || '').trim();
        if (!t || RE_SKIP.test(t)) continue;
        var score = 0;
        if (RE_CONFIRM.test(t)) score += 3;
        if (/btn-primary|primary|bg-indigo|bg-blue|bg-purple|bg-green|bg-primary|bg-violet/i.test(String(e.className || ''))) score += 2;
        if (t.length <= 40) score += 1;
        if (score > bestScore) { bestScore = score; best = e; }
    }
}
if (!dlgText && !best) return null;
var clicked = null;
if (best && bestScore >= 3) {
    var old = document.querySelectorAll('[data-mw-confirm]');
    for (var k = 0; k < old.length; k++) old[k].removeAttribute('data-mw-confirm');
    best.setAttribute('data-mw-confirm', '1');
    clicked = (best.innerText || best.value || '').trim().slice(0, 40);
}
return {text: dlgText, click: clicked, score: bestScore};
"""


def collect_dialog(sb):
    """查找可见弹窗（role=dialog / modal / dialog 类名）并给最可能的确认按钮打标记。"""
    try:
        r = js(sb, DIALOG_JS, None)
        return r if isinstance(r, dict) else None
    except Exception:
        return None


def click_dialog_confirm(sb):
    """续期弹窗里的确认按钮（如果有）。返回是否点到。"""
    info = collect_dialog(sb)
    if not info or not info.get("click"):
        return False
    log(f"🖱️ 点击弹窗按钮: 「{info.get('click')}」")
    return click_tagged(sb, "data-mw-confirm")


REMAIN_RE = re.compile(
    r"(?:(\d+)\s*(?:d|day|天)\s*)?"
    r"(?:(\d+)\s*(?:h|hr|hour|小时|時)\s*)?"
    r"(?:(\d+)\s*(?:m|min|minute|分钟|分)\s*)?"
    r"(?:(\d+)\s*(?:s|sec|second|秒)\s*)?",
    re.I,
)


def parse_remaining(text):
    """从续期按钮/冷却文案里解析「距离可续期还剩多久」（秒）。
    支持 '8d 22h'、'22h 5m 3s'、'12:34:56'、'8天22小时'、'Renew in 00:10:00' 等；解析不到返回 None。"""
    t = (text or "").strip()
    if not t:
        return None
    low = t.lower()
    # 冒号格式 hh:mm:ss 或 mm:ss
    m = re.search(r"(\d{1,3}):(\d{2})(?::(\d{2}))?", low)
    if m:
        a, b, c = int(m.group(1)), int(m.group(2)), m.group(3)
        secs = a * 3600 + b * 60 + (int(c) if c else 0) if c else a * 60 + b
        return secs
    # 1d 2h 3m 4s 格式（至少要有单位字母，避免把 '8d 22h' 之外的普通数字误判）
    if not re.search(r"\d+\s*(?:d|day|天|h|hr|hour|小时|時|m|min|minute|分钟|分|s|sec|second|秒)", low):
        return None
    total = 0
    found = False
    for num, unit in re.findall(r"(\d+)\s*(d|day|days|天|h|hr|hrs|hour|hours|小时|時|m|min|mins|minute|minutes|分钟|分|s|sec|secs|second|seconds|秒)", low):
        n = int(num)
        if unit.startswith("d") or unit == "天":
            total += n * 86400
        elif unit in ("h", "hr", "hrs", "hour", "hours", "小时", "時"):
            total += n * 3600
        elif unit in ("m", "min", "mins", "minute", "minutes", "分钟", "分"):
            total += n * 60
        else:
            total += n
        found = True
    return total if found else None


def perform_renew(sb):
    info = js(sb, FIND_RENEW_JS, None)
    if not info:
        log("❌ 未找到续期按钮（可能页面结构变化，或当前账号/服务器不满足续期条件）")
        dump_page_hint(sb)
        shot(sb, "renew_button_missing.png")
        notify(tg_msg("❌ 续期失败", "未在概览页找到续期按钮，请查看截图确认页面结构"), photo="renew_button_missing.png")
        return False, "未找到续期按钮"
    global NOT_DUE
    btn_text = str(info.get("text") or "")
    log(f"🔍 找到续期按钮: 「{btn_text.replace(chr(10), ' ')}」 <{info.get('tag')} class={info.get('cls')}>")
    cd = COOLDOWN_RE.search(btn_text)
    if cd:
        log(f"⏳ 未到续期时间（冷却 {cd.group(1)}），静默跳过")
        NOT_DUE = True
        return False, f"未到续期时间(冷却 {cd.group(1)})"
    remain = parse_remaining(btn_text)
    if remain is not None and remain > 60:
        hrs = remain / 3600.0
        log(f"⏳ 未到续期时间（按钮显示还剩 {btn_text.replace(chr(10), ' ')} ≈ {hrs:.1f} 小时），静默跳过")
        NOT_DUE = True
        return False, f"未到续期时间(剩余 {hrs:.1f}h)"
    if info.get("disabled"):
        log(f"⏳ 续期按钮处于禁用状态（可能未到时间或正在处理中）: 「{btn_text.replace(chr(10), ' ')}」，静默跳过")
        NOT_DUE = True
        return False, "按钮禁用"

    before_text = body_text(sb)
    js(sb, NET_HOOK_JS, None)
    log("🖱️ 点击续期按钮...")
    clicked = click_tagged(sb, "data-mw-renew")
    log(f"ℹ️ 点击续期按钮: {'已触发' if clicked else '未命中元素'}")
    sb.sleep(2.5)
    shot(sb, "renew_after_click.png")

    # 点击后可能：① 直接发 POST 并弹 toast；② 弹出确认弹窗（可能有广告页/Turnstile/“Continue with the free plan”/确认按钮）
    start = time.time()
    confirm_clicks = 0
    ts_solves = 0
    last_dialog = ""
    toast = ""
    while time.time() - start < 35:
        # 弹窗里的 Turnstile
        if turnstile_exists(sb) and not turnstile_token(sb):
            if ts_solves < 2:
                ts_solves += 1
                log(f"🛡️ 续期弹窗出现 Turnstile，尝试通过 ({ts_solves}/2)...")
                if not solve_turnstile(sb, timeout=90, tag="续期弹窗 Turnstile"):
                    shot(sb, "renew_turnstile_failed.png")
                    notify(tg_msg("❌ 续期失败", "续期弹窗的 Turnstile 验证未通过"), photo="renew_turnstile_failed.png")
                    return False, "续期弹窗 Turnstile 未通过"
                sb.sleep(1.5)
            else:
                sb.sleep(1)
                continue
        dlg = collect_dialog(sb)
        if dlg:
            dtxt = str(dlg.get("text") or "")
            if dtxt and dtxt[:120] != last_dialog:
                last_dialog = dtxt[:120]
                log(f"💬 续期弹窗文案: {dtxt[:240]}")
            if dlg.get("click"):
                if confirm_clicks < 4:
                    confirm_clicks += 1
                    log(f"🖱️ 点击弹窗按钮: 「{dlg.get('click')}」 ({confirm_clicks}/4)")
                    click_tagged(sb, "data-mw-confirm")
                    sb.sleep(3)
                    continue
            else:
                log("ℹ️ 弹窗内暂未找到可点按钮（可能被广告遮挡或仍在加载），等待...")
        toast = collect_toast(sb) or toast
        if toast and (SUCCESS_RE.search(toast) or FAIL_RE.search(toast)):
            break
        body_now = body_text(sb)
        if SUCCESS_RE.search(body_now[-3000:]) and not dlg:
            break
        if not dlg and not turnstile_exists(sb) and time.time() - start > 8:
            break
        sb.sleep(1)

    sb.sleep(1.5)
    toast = collect_toast(sb) or toast
    if toast:
        log(f"💬 页面提示: {toast[:200]}")
    after_text = body_text(sb)
    net = get_net_log(sb)
    writes = [x for x in net if str(x.get("m", "")).upper() in ("POST", "PUT", "PATCH", "DELETE")]
    resp_status = None
    for x in reversed(writes):
        log(f"📡 续期请求: {x.get('m')} {str(x.get('u'))[:120]} -> HTTP {x.get('s')}")
        try:
            resp_status = int(x.get("s"))
        except Exception:
            resp_status = None
        break

    if toast and FAIL_RE.search(toast) and not SUCCESS_RE.search(toast):
        log(f"❌ 续期失败：{toast[:120]}")
        dump_page_hint(sb)
        shot(sb, "renew_failed.png")
        notify(tg_msg("❌ 续期失败", f"页面提示：{toast[:200]}"), photo="renew_failed.png")
        return False, toast[:200]

    if (toast and SUCCESS_RE.search(toast)) or SUCCESS_RE.search(after_text[-3000:]):
        log("✅ 续期成功")
        shot(sb, "renew_success.png")
        notify(tg_msg("✅ 续期成功"), photo="renew_success.png")
        return True, "续期成功"

    if resp_status is not None and 200 <= resp_status < 300:
        log("ℹ️ 续期请求返回 2xx 且无失败提示，刷新概览页二次确认...")
        sb.sleep(1.5)
        try:
            sb.refresh()
            sb.wait_for_ready_state_complete()
            wait_cloudflare(sb, timeout=20)
            sb.sleep(2)
            new_text = body_text(sb)
        except Exception:
            new_text = after_text
        if SUCCESS_RE.search(new_text[-3000:]) or (before_text and new_text != before_text and not FAIL_RE.search(new_text[-2000:])):
            log("✅ 续期成功（二次确认通过）")
            shot(sb, "renew_success.png")
            notify(tg_msg("✅ 续期成功"), photo="renew_success.png")
            return True, "续期成功"
        log("⚠️ 续期请求 2xx，但刷新后未发现明确的成功文案，按成功处理（请查看截图确认）")
        shot(sb, "renew_result_uncertain.png")
        notify(tg_msg("⚠️ 续期请求已提交", "接口返回 2xx，页面未见明确提示，请查看截图确认"), photo="renew_result_uncertain.png")
        return True, "请求已提交(2xx)，结果待确认"

    log("❌ 续期未成功：未检测到成功提示或有效请求")
    dump_page_hint(sb)
    shot(sb, "renew_failed.png")
    notify(tg_msg("❌ 续期失败", "点击续期后未检测到成功反馈，请查看截图确认"), photo="renew_failed.png")
    return False, "未检测到成功反馈"


# --------------------------------------------------------------------------
# 主流程
# --------------------------------------------------------------------------
def build_sb_kwargs():
    kwargs = {"uc": True, "headless": HEADLESS, "locale_code": BROWSER_LANG}
    chrome_args = []
    if IS_PROXY and PROXY_SERVER:
        kwargs["proxy"] = PROXY_SERVER
        chrome_args.append("--force-webrtc-ip-handling-policy=disable_non_proxied_udp")
    if os.name != "nt":
        kwargs["swiftshader"] = True
        chrome_args.append("--enable-unsafe-swiftshader")
    if chrome_args:
        kwargs["chromium_arg"] = chrome_args
    return kwargs


def main():
    global SESSION_VALID, RENEWED, OUTCOME, EFFECTIVE_TZ
    log("#" * 36)
    log(f"  Meowlix FreeGP Auto Renew (SeleniumBase UC 版 {SCRIPT_VERSION})")
    log("#" * 36)
    log(f"🛠️ 脚本版本: {SCRIPT_VERSION}")
    log(f"🖥️ 服务器 ID: {SERVER_ID or '(未配置)'}")
    if EMAIL and PASSWORD:
        log(f"🔐 登录账号: {mask_email(EMAIL)}")
    else:
        log("⚠️ 未配置账号密码回退登录（EMAIL / PASSWORD）")
    if IS_PROXY and PROXY_SERVER:
        log(f"🔗 代理可用: {PROXY_SERVER}（预检通过）")
    else:
        log("🔗 未使用代理（直连）⚠️ GitHub runner 出口是机房 IP，Cloudflare Turnstile 很难通过，请检查 NODE_LINK")

    geo = detect_exit_geo()
    exit_tz = (geo.get("timezone") or "").strip()
    EFFECTIVE_TZ = BROWSER_TZ
    if exit_tz and BROWSER_TZ and exit_tz != BROWSER_TZ:
        log(f"⚠️ 浏览器时区({BROWSER_TZ}) 与出口 IP 时区({exit_tz}) 不一致，已自动改用出口时区以降低风控/Turnstile 难度")
        EFFECTIVE_TZ = exit_tz
    elif not BROWSER_TZ and exit_tz:
        EFFECTIVE_TZ = exit_tz
        log(f"ℹ️ 未配置 BROWSER_TZ，自动使用出口 IP 时区: {exit_tz}")
    log(f"🕒 浏览器时区: {EFFECTIVE_TZ or '(跟随系统)'}  语言: {BROWSER_LANG}")

    if not SERVER_ID:
        log("❌ 缺少 SERVER_ID，无法继续")
        OUTCOME = "failed"
        write_state()
        return 1

    sb_kwargs = build_sb_kwargs()
    with SB(**sb_kwargs) as sb:
        log_exit_ip(geo)
        apply_timezone(sb)

        # 1) 账号密码登录（唯一登录方式）
        if not password_login(sb):
            OUTCOME = "login_failed"
            write_state()
            log("❌ 账号密码登录失败，终止")
            return 1
        SESSION_VALID = True

        # 2) 进入服务器概览页
        if not open_overview(sb):
            OUTCOME = "overview_failed"
            write_state()
            log("❌ 登录后仍无法进入服务器概览页，终止")
            shot(sb, "renew_overview_blocked.png")
            notify(tg_msg("❌ 无法进入概览页", "账号密码登录成功，但仍无法进入服务器概览页，请检查 SERVER_ID 或账号权限"),
                   photo="renew_overview_blocked.png")
            return 1

        # 3) 续期
        RENEWED, detail = perform_renew(sb)
        if NOT_DUE:
            OUTCOME = "not_due"
            log(f"⏳ 未到续期时间，静默跳过（不推送通知，退出码 0）：{detail}")
            write_state()
            return 0
        OUTCOME = "success" if RENEWED else "failed"
        log(f"🏁 续期结果: {'成功' if RENEWED else '未成功'}（{detail}）")
        write_state()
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
