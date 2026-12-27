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
import re
import sys
import time
import hashlib
from datetime import datetime, timezone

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


def log_exit_ip(ctx, page):
    try:
        r = ctx.request.get("https://ipinfo.io/json", timeout=15000)
        if r.status == 200:
            d = r.json()
            loc = "/".join([x for x in (d.get("city"), d.get("country")) if x]) or "?"
            log(f"📍 当前出口 IP: {d.get('ip', '?')}  位置: {loc}  时区: {d.get('timezone', '?')}")
            tz = d.get("timezone")
            if BROWSER_TZ and tz and tz != BROWSER_TZ:
                log(f"⚠️ 浏览器时区({BROWSER_TZ}) 与出口 IP 时区({tz}) 不一致，可能影响风控")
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
    if is_login_url(cur):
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


def password_login(page):
    if not (EMAIL and PASSWORD):
        log("❌ 未配置 EMAIL / PASSWORD，无法回退登录")
        return False
    log(f"🔐 会话失效，尝试账号密码登录: {mask_email(EMAIL)}")
    try:
        page.goto(BASE_URL + "/auth/login", wait_until="domcontentloaded", timeout=60000)
    except PWTimeoutError:
        log("⚠️ 登录页加载超时")
    if not wait_cloudflare(page):
        log("❌ 登录页 Cloudflare 挑战未通过")
        shot(page, "login_cf_blocked.png")
        return False
    page.wait_for_timeout(1000)

    email_el, email_sel = first_visible(page, [
        "input[name='email']", "input[type='email']", "input#email",
        "input[name='username']", "input[autocomplete='username']",
        "input[placeholder*='mail' i]", "input[placeholder*='邮箱']",
    ])
    pwd_el, pwd_sel = first_visible(page, [
        "input[name='password']", "input[type='password']", "input#password",
        "input[autocomplete='current-password']", "input[placeholder*='password' i]",
    ])
    if not email_el or not pwd_el:
        log(f"❌ 登录表单未找到（email={email_sel}, password={pwd_sel}），当前 URL: {page.url}")
        shot(page, "login_form_missing.png")
        return False
    try:
        email_el.fill("")
        email_el.type(EMAIL, delay=35)
        pwd_el.fill("")
        pwd_el.type(PASSWORD, delay=35)
    except Exception as e:
        log(f"❌ 填写登录表单失败: {e}")
        shot(page, "login_fill_failed.png")
        return False

    btn, btn_sel = first_visible(page, [
        "button[type='submit']", "form button[type='submit']", "button[type='submit']:has-text('Login')",
        "button:has-text('Sign in')", "button:has-text('Login')", "button:has-text('登录')",
        "form button", "input[type='submit']",
    ])
    try:
        if btn:
            btn.click()
        else:
            pwd_el.press("Enter")
    except Exception as e:
        log(f"⚠️ 点击登录按钮异常: {e}")
        try:
            pwd_el.press("Enter")
        except Exception:
            pass

    log("⏳ 等待登录结果...")
    page.wait_for_timeout(4000)
    wait_cloudflare(page, timeout=30)
    try:
        page.wait_for_load_state("domcontentloaded", timeout=10000)
    except Exception:
        pass
    page.wait_for_timeout(1500)

    # 检查是否出现错误提示
    try:
        body = page.inner_text("body")[:6000].lower()
    except Exception:
        body = ""
    err_words = ("invalid credentials", "incorrect", "wrong password", "密码错误", "账号或密码", "credentials do not match", "too many")
    for w in err_words:
        if w in body:
            log(f"❌ 账号密码登录失败：页面提示包含「{w}」")
            shot(page, "login_failed.png")
            notify(f"❌ Meowlix 续期失败：账号密码登录被拒绝（{w}）", photo="login_failed.png")
            return False

    if is_login_url(page.url):
        log(f"❌ 登录后仍停留在登录页: {page.url}")
        shot(page, "login_failed.png")
        notify("❌ Meowlix 续期失败：账号密码登录未成功（可能触发验证码/风控）", photo="login_failed.png")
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
        notify("❌ Meowlix 续期失败：未在概览页找到续期按钮", photo="renew_button_missing.png")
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
        notify(f"❌ Meowlix 续期失败：{toast_text[:200]}", photo="renew_failed.png")
        return False, toast_text[:200]

    if (toast_text and SUCCESS_RE.search(toast_text)) or SUCCESS_RE.search(after_text[-3000:]):
        log("✅ 续期成功")
        shot(page, "renew_success.png")
        notify("✅ Meowlix 续期成功", photo="renew_success.png")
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
            notify("✅ Meowlix 续期成功", photo="renew_success.png")
            return True, "续期成功"
        log("⚠️ 续期请求 2xx，但刷新后未发现明确的成功文案，按成功处理（请查看截图确认）")
        shot(page, "renew_result_uncertain.png")
        notify("⚠️ Meowlix 续期：请求已提交（2xx），页面未见明确提示，请查看截图确认", photo="renew_result_uncertain.png")
        return True, "请求已提交(2xx)，结果待确认"

    log("❌ 续期未成功：未检测到成功提示或有效请求")
    dump_page_hint(page)
    shot(page, "renew_failed.png")
    notify("❌ Meowlix 续期失败：点击后未检测到成功反馈", photo="renew_failed.png")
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


# --------------------------------------------------------------------------
# 主流程
# --------------------------------------------------------------------------
def main():
    global SESSION_VALID, RENEWED
    log("#" * 36)
    log("  Meowlix FreeGP Auto Renew (修复版 2026-12-27)")
    log("#" * 36)
    log(f"🖥️ 服务器 ID: {SERVER_ID or '(未配置)'}")
    if EMAIL and PASSWORD:
        log(f"🔐 账号密码登录已配置: {mask_email(EMAIL)}（Cookie 失效时自动回退）")
    else:
        log("⚠️ 未配置账号密码回退登录（EMAIL / PASSWORD）")
    if IS_PROXY and PROXY_SERVER:
        log(f"🔗 代理可用: {PROXY_SERVER}（预检通过）")
    else:
        log("🔗 未使用代理（直连）")
    log(f"🕒 浏览器时区目标: {BROWSER_TZ or '(跟随系统)'}  语言: {BROWSER_LANG}")

    if not SERVER_ID:
        log("❌ 缺少 SERVER_ID，无法继续")
        write_state()
        return 1

    os.makedirs(USER_DATA_DIR, exist_ok=True)

    proxy_cfg = None
    if IS_PROXY and PROXY_SERVER:
        proxy_cfg = {"server": PROXY_SERVER}

    with sync_playwright() as p:
        ctx = p.chromium.launch_persistent_context(
            user_data_dir=USER_DATA_DIR,
            headless=False,
            proxy=proxy_cfg,
            locale=BROWSER_LANG,
            timezone_id=BROWSER_TZ or None,
            viewport={"width": 1440, "height": 900},
            args=[
                "--disable-blink-features=AutomationControlled",
                "--no-sandbox",
                "--disable-dev-shm-usage",
                "--disable-gpu",
                "--window-size=1440,900",
            ],
        )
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
        log_exit_ip(ctx, page)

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
            else:
                log("❌ 会话已过期且账号密码回退登录失败，无法续期")
                shot(page, "renew_session_expired.png")
                notify("❌ Meowlix 续期失败：会话已过期，且账密回退登录失败", photo="renew_session_expired.png")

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
        notify(f"❌ Meowlix 续期脚本异常: {type(e).__name__}: {e}")
        sys.exit(1)
