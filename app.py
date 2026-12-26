#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Meowlix FreeGP 自动续期（优化版 2026-12-26）
- 登录方式二选一 / 自动回退：
  1) 账号密码登录（EMAIL + PASSWORD）：浏览器内填表 → 过登录页 Turnstile → 自动提交 → 拿到会话 Cookie
  2) Cookie 会话注入（COOKIE_VALUE / state.json，跳过登录页 Turnstile）
  Cookie 有效时优先复用；Cookie 无效或未配置时自动用账号密码登录
- Patchright 持久化上下文 + 有头 Chromium（Xvfb），时区/语言跟随代理出口 IP
- 冷却期（如 7d 1h Renew now）识别为未到时间，正常退出 exit 0
- Renew / 确认弹窗优先用 Playwright 可信点击（失败回退 JS click）
- 每次运行后保存 state.json；Cookie 有变化才写 new_cookie.txt 供 Workflow 回写 Secret
- 关键节点与任何异常（含浏览器启动失败）都会推 Telegram
"""

from __future__ import annotations

import asyncio
import json
import os
import random
import re
import socket
import sys
import time
import traceback
from typing import Optional
from urllib.parse import urlparse

import requests
from patchright.async_api import async_playwright, Page, BrowserContext

# ---------- 配置 ----------
SERVER_ID = os.environ.get("SERVER_ID", "1161ba23").strip()
TG_BOT_TOKEN = os.environ.get("TG_BOT_TOKEN", "").strip()
TG_CHAT_ID = os.environ.get("TG_CHAT_ID", "").strip()

COOKIE_NAME = os.environ.get("COOKIE_NAME", "").strip() or "pterodactyl_session"
# 旧版默认值 SGSESSION 与本站实际会话 Cookie 名不符，自动纠正
if COOKIE_NAME == "SGSESSION":
    COOKIE_NAME = "pterodactyl_session"
COOKIE_VALUE = os.environ.get("COOKIE_VALUE", "").strip()

# 账号密码登录（Cookie 失效/未配置时自动使用）
EMAIL = (
    os.environ.get("MEOWLIX_EMAIL")
    or os.environ.get("EMAIL")
    or os.environ.get("MEOWLIX_USER")
    or os.environ.get("USERNAME")
    or ""
).strip()
PASSWORD = (os.environ.get("MEOWLIX_PASSWORD") or os.environ.get("PASSWORD") or "").strip()
LOGIN_TIMEOUT = int(os.environ.get("LOGIN_TIMEOUT", "120"))
LOGIN_RETRY = int(os.environ.get("LOGIN_RETRY", "2"))

BASE_URL = "https://freegp.meowlix.cc"
COOKIE_DOMAIN = "freegp.meowlix.cc"
LOGIN_URL = f"{BASE_URL}/auth/login"
SERVER_URL = f"{BASE_URL}/server/{SERVER_ID}/overview"
CLIENT_API_URL = f"{BASE_URL}/api/client"

IS_PROXY = os.environ.get("IS_PROXY", "false").lower() == "true"
PROXY_SERVER = os.environ.get("PROXY_SERVER", "http://127.0.0.1:1081").strip()

# 浏览器环境（2026-12-26 优化：时区/语言/窗口/持久化目录可配）
BROWSER_TZ = os.environ.get("BROWSER_TZ", "").strip()
BROWSER_LANG = os.environ.get("BROWSER_LANG", "en-US").strip() or "en-US"
USER_DATA_DIR = os.environ.get("USER_DATA_DIR", "./patchright_profile").strip() or "./patchright_profile"
HEADLESS = os.environ.get("HEADLESS", "false").lower() == "true"
NOTIFY_COOLDOWN = os.environ.get("NOTIFY_COOLDOWN", "true").lower() != "false"
NAV_TIMEOUT = int(os.environ.get("NAV_TIMEOUT", "60000"))

STATE_FILE = "state.json"
NEW_COOKIE_FILE = "new_cookie.txt"
NEW_COOKIE_NAME_FILE = "new_cookie_name.txt"

_EXIT_TZ = ""


# ---------- 通知与截图 ----------
def format_tg_detail(title: str, detail: str = "") -> str:
    ts = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(time.time() + 8 * 3600))
    text = (
        f"🚀 Meowlix FreeGP 通知\n\n"
        f"{title}\n"
        f"🖥️ 服务器: {SERVER_ID}\n"
        f"⏱️ 时间: {ts}"
    )
    if detail:
        text += f"\n{detail}"
    return text


def send_tg(icon: str, title: str, detail: str = "") -> None:
    if not TG_BOT_TOKEN or not TG_CHAT_ID:
        print("ℹ️ 未配置 TG，跳过推送")
        return
    text = format_tg_detail(f"{icon} {title}", detail)
    try:
        r = requests.post(
            f"https://api.telegram.org/bot{TG_BOT_TOKEN}/sendMessage",
            json={"chat_id": TG_CHAT_ID, "text": text},
            timeout=15,
        )
        if r.status_code != 200:
            print(f"⚠️ TG 文本推送失败: {r.text[:200]}")
        else:
            print("✅ TG 文本通知已发送")
    except Exception as e:
        print(f"⚠️ TG 文本异常: {e}")


def send_tg_photo(path: str, caption: str = "") -> None:
    if not TG_BOT_TOKEN or not TG_CHAT_ID or not path or not os.path.isfile(path):
        return
    try:
        with open(path, "rb") as f:
            r = requests.post(
                f"https://api.telegram.org/bot{TG_BOT_TOKEN}/sendPhoto",
                data={
                    "chat_id": TG_CHAT_ID,
                    "caption": (caption or path)[:1024],
                },
                files={"photo": f},
                timeout=60,
            )
        if r.status_code == 200:
            print(f"📸 截图已推送到 TG: {path}")
        else:
            print(f"⚠️ TG 截图推送失败: {r.text[:200]}")
    except Exception as e:
        print(f"⚠️ TG 截图推送异常: {e}")


async def shot(page: Page, name: str, caption: str = "", push: bool = False) -> None:
    try:
        await page.screenshot(path=name, full_page=False)
        print(f"📷 截图: {name}")
        if push:
            send_tg_photo(name, caption or f"📸 {name}")
    except Exception as e:
        print(f"⚠️ 截图失败 {name}: {e}")


# ---------- 浏览器环境 ----------
def clean_profile_locks(profile_dir: str) -> None:
    """清掉上次异常退出残留的 Chromium 锁文件（CI 缓存恢复后主机名变化会误判「配置目录被占用」）。"""
    try:
        os.makedirs(profile_dir, exist_ok=True)
    except Exception:
        return
    for name in ("SingletonLock", "SingletonSocket", "SingletonCookie", "DevToolsActivePort"):
        p = os.path.join(profile_dir, name)
        try:
            if os.path.islink(p) or os.path.exists(p):
                os.remove(p)
                print(f"🧹 清理残留锁文件: {name}")
        except Exception as e:
            print(f"⚠️ 清理 {name} 失败: {e}")


def detect_exit_timezone(use_proxy: bool = True) -> str:
    """通过代理（或直连）探测出口 IP / 地理位置，返回对应 IANA 时区（失败返回空）。"""
    global _EXIT_TZ
    tz = ""
    proxies = None
    if use_proxy and PROXY_SERVER.lower().startswith(("http://", "https://")):
        proxies = {"http": PROXY_SERVER, "https": PROXY_SERVER}
    for i in range(1, 3):
        try:
            r = requests.get("https://ipinfo.io/json", proxies=proxies, timeout=12)
            d = r.json()
            print(f"📍 当前出口 IP: {d.get('ip')}  位置: {d.get('city')}/{d.get('country')}  时区: {d.get('timezone')}")
            tz = d.get("timezone") or ""
            break
        except Exception as e:
            print(f"⚠️ 出口 IP 探测失败 ({i}/2): {str(e)[:100]}")
            time.sleep(2)
    if BROWSER_TZ:
        tz = BROWSER_TZ
    _EXIT_TZ = tz
    print(f"🕒 浏览器时区目标: {tz or '（保持系统默认）'}  语言: {BROWSER_LANG}")
    return tz


def resolve_proxy() -> Optional[dict]:
    """校验本地代理是否真的能访问目标站点（只看端口会误判：sing-box 在跑但节点已挂）。"""
    if not (IS_PROXY and PROXY_SERVER):
        print("🌐 直连模式")
        return None
    try:
        u = urlparse(PROXY_SERVER if "://" in PROXY_SERVER else f"http://{PROXY_SERVER}")
        host, port = u.hostname or "127.0.0.1", int(u.port or 1081)
        with socket.create_connection((host, port), timeout=3):
            pass
    except Exception as e:
        print(f"⚠️ 本地代理端口不可用 ({e})，改用直连")
        return None

    proxies = {"http": PROXY_SERVER, "https": PROXY_SERVER}
    last_err = ""
    for i in range(1, 4):
        try:
            r = requests.get(LOGIN_URL, proxies=proxies, timeout=15, allow_redirects=False)
            print(f"🔗 代理可用: {PROXY_SERVER}（预检 {LOGIN_URL} -> HTTP {r.status_code}）")
            return {"server": PROXY_SERVER}
        except Exception as e:
            last_err = f"{type(e).__name__}: {str(e)[:100]}"
            print(f"⚠️ 代理预检失败 ({i}/3): {last_err}")
            time.sleep(2)
    print(f"❌ 代理无法访问目标站点（{last_err}），节点可能已失效/被重置，自动改用直连")
    return None


# ---------- Cookie 加载与保存 ----------
def pick_session_cookie(cookies) -> Optional[dict]:
    """从 Cookie 列表中挑出真正的会话 Cookie（排除 XSRF-TOKEN 这类 CSRF 辅助 Cookie）。"""
    dom = [c for c in cookies if "meowlix.cc" in (c.get("domain") or "").lower()]
    if not dom:
        dom = list(cookies)
    # 1) httpOnly 且名字含 session（真正的登录会话 Cookie，优先级最高）
    for c in dom:
        nm = (c.get("name") or "").lower()
        if c.get("httpOnly") and "session" in nm and c.get("value"):
            return c
    # 2) 与配置名一致
    for c in dom:
        if c.get("name") == COOKIE_NAME and c.get("value"):
            return c
    # 3) 名字含 session 且不是 xsrf/csrf
    for c in dom:
        nm = (c.get("name") or "").lower()
        if "session" in nm and "xsrf" not in nm and "csrf" not in nm and c.get("value"):
            return c
    # 4) httpOnly Cookie 里值最长的
    http_only = [c for c in dom if c.get("httpOnly") and c.get("value")]
    if http_only:
        return max(http_only, key=lambda c: len(str(c.get("value") or "")))
    # 5) 非 CSRF Cookie 里值最长的
    cand = [
        c for c in dom
        if c.get("value")
        and "xsrf" not in (c.get("name") or "").lower()
        and "csrf" not in (c.get("name") or "").lower()
    ]
    if cand:
        return max(cand, key=lambda c: len(str(c.get("value") or "")))
    return None


async def resolve_effective_cookie_name(context: BrowserContext) -> str:
    """按浏览器里实际存在的会话 Cookie 修正 COOKIE_NAME（如配置写错/旧默认值）。"""
    global COOKIE_NAME
    try:
        cookies = await context.cookies()
    except Exception:
        return COOKIE_NAME
    c = pick_session_cookie(cookies)
    if c and c.get("name") and c["name"] != COOKIE_NAME:
        print(f"ℹ️ 检测到实际会话 Cookie 名: {c['name']}（当前配置: {COOKIE_NAME}），自动切换")
        COOKIE_NAME = str(c["name"])
    return COOKIE_NAME


async def _state_cookie_value() -> str:
    """读取 state.json 里会话 Cookie 的值（没有则空字符串）。"""
    if not os.path.isfile(STATE_FILE):
        return ""
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            cookies = json.load(f).get("cookies", [])
        c = pick_session_cookie(cookies)
        if c:
            return str(c.get("value") or "")
    except Exception as e:
        print(f"⚠️ 读取 {STATE_FILE} 失败: {e}")
    return ""


async def load_state_and_cookie(context: BrowserContext) -> str:
    """恢复 state.json → 修正会话 Cookie 名 → 注入环境变量 Cookie（环境变量优先，因为它每次被 workflow 回写）。
    返回 state.json 中的会话 Cookie 值，供登录失效时回退尝试。"""
    if os.path.isfile(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            cookies = data.get("cookies", [])
            if cookies:
                await context.add_cookies(cookies)
                print(f"📂 已从 {STATE_FILE} 恢复 {len(cookies)} 个 Cookie")
        except Exception as e:
            print(f"⚠️ 读取 {STATE_FILE} 失败: {e}")

    await resolve_effective_cookie_name(context)
    state_val = await _state_cookie_value()

    if COOKIE_VALUE:
        try:
            await context.add_cookies([{
                "name": COOKIE_NAME,
                "value": COOKIE_VALUE,
                "domain": COOKIE_DOMAIN,
                "path": "/",
                "httpOnly": True,
                "secure": True,
                "sameSite": "Lax",
            }])
            print(f"✅ 已注入环境变量 Cookie: {COOKIE_NAME} (长度={len(COOKIE_VALUE)})")
        except Exception as e:
            print(f"⚠️ 注入环境变量 Cookie 失败: {e}")
    return state_val


async def save_state_and_cookie(context: BrowserContext) -> None:
    """保存完整 storage_state，并在 Cookie 有变化时写入 new_cookie.txt（名称变化时写 new_cookie_name.txt）。"""
    global COOKIE_NAME
    try:
        await context.storage_state(path=STATE_FILE)
        print(f"💾 已保存浏览器状态: {STATE_FILE}")
    except Exception as e:
        print(f"⚠️ 保存 {STATE_FILE} 失败: {e}")
        return

    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            cookies = json.load(f).get("cookies", [])
        names = sorted({c.get("name") for c in cookies if "meowlix.cc" in (c.get("domain") or "").lower()})
        if names:
            print(f"🍪 当前 meowlix.cc Cookie: {', '.join(names)}")

        target = pick_session_cookie(cookies)
        if not (target and target.get("value")):
            print("⚠️ 未能在 state.json 中找到有效的 meowlix.cc 会话 Cookie")
            return

        name = str(target.get("name") or COOKIE_NAME)
        val = str(target["value"])

        # 名称与配置不一致时，写出 new_cookie_name.txt 供 workflow 更新 COOKIE_NAME Secret
        if name != COOKIE_NAME:
            print(f"ℹ️ 会话 Cookie 名变更: {COOKIE_NAME} -> {name}")
            COOKIE_NAME = name
            with open(NEW_COOKIE_NAME_FILE, "w", encoding="utf-8") as f:
                f.write(name)
        else:
            try:
                if os.path.exists(NEW_COOKIE_NAME_FILE):
                    os.remove(NEW_COOKIE_NAME_FILE)
            except Exception:
                pass

        if val == COOKIE_VALUE:
            # 与当前 Secret 一致就不写文件，避免每次运行都白改一次 Secret
            print(f"🍪 Cookie 未变化 ({name}, 长度={len(val)})，跳过写 {NEW_COOKIE_FILE}")
            try:
                if os.path.exists(NEW_COOKIE_FILE):
                    os.remove(NEW_COOKIE_FILE)
            except Exception:
                pass
            return
        with open(NEW_COOKIE_FILE, "w", encoding="utf-8") as f:
            f.write(val)
        print(f"🍪 Cookie 已更新 ({name}), 长度={len(val)} -> {NEW_COOKIE_FILE}")
    except Exception as e:
        print(f"⚠️ 提取 Cookie 失败: {e}")


# ---------- 登录态验证 ----------
async def verify_login(context: BrowserContext, page: Page) -> bool:
    """验证 Cookie：先直接请求 /api/client（快、不受页面渲染影响），再兜底走页面访问。"""
    # 1) API 直连（复用浏览器上下文的 Cookie）
    try:
        resp = await context.request.get(CLIENT_API_URL, timeout=30000, fail_on_status_code=False)
        status = resp.status
        text = await resp.text()
        low = text.lower()
        print(f"🔎 /api/client status={status} len={len(text)}")
        if status == 200 and '"error"' not in low[:500] and any(k in low for k in ('"data"', '"object"', '"user"', '"id"', '"email"')):
            print("✅ Cookie 有效：/api/client 返回 200")
            return True
        if status in (401, 403) and "just a moment" not in low and "cf-chl" not in low:
            print(f"❌ Cookie 无效：/api/client 返回 {status}")
            return False
    except Exception as e:
        print(f"⚠️ API 直连校验异常: {str(e)[:120]}")

    # 2) 页面兜底
    try:
        await page.goto(CLIENT_API_URL, wait_until="domcontentloaded", timeout=30000)
        await asyncio.sleep(2)
        url = page.url.lower()
        if "/auth/login" in url:
            print("❌ Cookie 无效：访问 API 时被重定向到登录页")
            return False
        body = await page.evaluate("() => (document.body && document.body.innerText) || ''")
        low = body.lower()
        if '"error"' in low or "unauthorized" in low:
            print(f"❌ API 返回错误: {body[:200]}")
            return False
        if any(k in low for k in ('"data"', '"object"', '"user"', '"id"')):
            print("✅ Cookie 有效：页面访问 /api/client 成功")
            return True
        print(f"⚠️ API 响应异常: {body[:200]}")
        return False
    except Exception as e:
        print(f"⚠️ 页面校验登录态异常: {str(e)[:120]}")
        return False


# ---------- 账号密码登录（Cookie 失效时自动回退） ----------
_TS_STATE_JS = """
() => {
    const out = { token: '', rect: null, frames: 0 };
    for (const i of document.querySelectorAll('input[name="cf-turnstile-response"]')) {
        const v = (i.value || '').trim();
        if (v.length > 20) { out.token = v; break; }
    }
    if (!out.token && window.turnstile && typeof window.turnstile.getResponse === 'function') {
        try {
            const r = window.turnstile.getResponse();
            if (r && r.length > 20) out.token = r;
        } catch (e) {}
    }
    const frames = Array.from(document.querySelectorAll('iframe[src*="challenges.cloudflare.com"]'));
    out.frames = frames.length;
    for (const f of frames) {
        const r = f.getBoundingClientRect();
        if (r.width > 0 && r.height > 0) {
            out.rect = { x: r.x, y: r.y, w: r.width, h: r.height };
            break;
        }
    }
    return out;
}
"""

_LOGIN_ERR_JS = """
() => {
    const texts = [];
    const sels = [
        '[role="alert"]', '.dz-toast', '[data-sonner-toast]', '[class*="toast"]',
        '[class*="alert"]', '[class*="error"]', '.text-danger', '[class*="danger"]'
    ];
    for (const s of sels) {
        document.querySelectorAll(s).forEach(el => {
            const r = el.getBoundingClientRect();
            if (r.width > 0 && r.height > 0) {
                const t = (el.innerText || '').trim();
                if (t) texts.push(t);
            }
        });
    }
    return texts.join(' | ').slice(0, 600);
}
"""


def _mask_email(email: str) -> str:
    if "@" not in email:
        return email[:2] + "***" if len(email) > 2 else "***"
    name, domain = email.split("@", 1)
    return (name[:2] if len(name) > 2 else name[:1]) + "***@" + domain


async def _turnstile_state(page: Page) -> dict:
    try:
        return await page.evaluate(_TS_STATE_JS) or {}
    except Exception:
        return {}


async def _wait_turnstile_token(page: Page, timeout: float = 6.0) -> str:
    t0 = time.time()
    while time.time() - t0 < timeout:
        st = await _turnstile_state(page)
        tok = st.get("token") or ""
        if tok:
            return tok
        await asyncio.sleep(0.8)
    return ""


async def _fill_field(loc, value: str, what: str) -> None:
    await loc.click(timeout=6000)
    try:
        await loc.fill("")
    except Exception:
        pass
    try:
        await loc.press_sequentially(value, delay=30)
    except AttributeError:
        await loc.type(value, delay=30)
    except Exception as e:
        print(f"⚠️ {what} 逐字输入失败 ({str(e)[:60]})，改用 fill")
        await loc.fill(value)


async def _click_login_submit(page: Page) -> bool:
    candidates = [
        'form button[type="submit"]',
        'button[type="submit"]',
        'button:has-text("Login")',
        'button:has-text("Log in")',
        'button:has-text("Sign in")',
        'button:has-text("登录")',
    ]
    for sel in candidates:
        try:
            loc = page.locator(sel).first
            if await loc.count() and await loc.is_visible():
                await loc.scroll_into_view_if_needed(timeout=2000)
                await loc.click(timeout=6000)
                print(f"🖱️ 已点击登录按钮 ({sel})")
                return True
        except Exception:
            continue
    try:
        ok = await page.evaluate("""() => {
            const b = document.querySelector('form button[type="submit"], button[type="submit"]');
            if (!b) return false;
            b.click();
            return true;
        }""")
        if ok:
            print("🖱️ 已通过 JS 点击登录按钮")
            return True
    except Exception:
        pass
    return False


async def _login_error_text(page: Page) -> str:
    try:
        txt = (await page.evaluate(_LOGIN_ERR_JS) or "").strip()
    except Exception:
        txt = ""
    if not txt:
        return ""
    low = txt.lower()
    # 表单必填校验（还没填完时自动提交触发的提示）不算登录错误
    if any(k in low for k in ("required", "必填", "不能为空")):
        return ""
    keys = (
        "credential", "do not match", "invalid", "incorrect", "wrong",
        "too many", "throttle", "rate limit", "failed", "unauthor",
        "密码", "账号", "错误", "失败", "次数过多", "验证失败",
    )
    if any(k in low for k in keys):
        return txt
    return ""


async def do_password_login(context: BrowserContext, page: Page) -> bool:
    """账号密码登录：填表 → 过登录页 Turnstile → 表单自动提交 → 等跳转。成功返回 True。"""
    print(f"\n🔐 账号密码登录: {_mask_email(EMAIL)}")
    for attempt in range(1, LOGIN_RETRY + 1):
        print(f"🔐 登录尝试 {attempt}/{LOGIN_RETRY}")
        if not await _goto(page, LOGIN_URL, tries=2):
            await shot(page, f"login_nav_fail_{attempt}.png")
            continue
        await asyncio.sleep(random.uniform(2.5, 4.0))

        if "/auth/login" not in page.url.lower():
            print(f"✅ 访问登录页时已处于登录态: {page.url}")
            return True

        # SPA 渲染表单：username + password
        user_loc = page.locator(
            'input[name="username"], input[autocomplete="username"], input[type="email"], #username'
        ).first
        pass_loc = page.locator(
            'input[name="password"], input[autocomplete="current-password"], input[type="password"], #password'
        ).first
        try:
            await user_loc.wait_for(state="visible", timeout=25000)
            await pass_loc.wait_for(state="visible", timeout=10000)
        except Exception as e:
            print(f"⚠️ 未等到登录表单: {str(e)[:120]}")
            await shot(page, f"login_form_missing_{attempt}.png")
            continue

        try:
            await _fill_field(user_loc, EMAIL, "账号")
            await _fill_field(pass_loc, PASSWORD, "密码")
        except Exception as e:
            print(f"⚠️ 填写登录表单失败: {str(e)[:120]}")
            await shot(page, f"login_fill_fail_{attempt}.png")
            continue
        print("⌨️ 已填写账号与密码")
        await asyncio.sleep(random.uniform(0.6, 1.2))
        await shot(page, f"login_filled_{attempt}.png")

        # 托管模式 Turnstile 常会自动通过；先等几秒看是否已有 token
        token = await _wait_turnstile_token(page, 6)
        if token:
            print(f"✅ 登录页 Turnstile 已通过 (token_len={len(token)})")

        # 点击登录：若 token 未就绪，前端会调用 turnstile.execute()，通过后自动提交表单
        clicked = await _click_login_submit(page)
        if not clicked:
            print("⚠️ 未找到登录按钮，尝试在密码框按 Enter 提交")
            try:
                await pass_loc.press("Enter")
            except Exception:
                pass
        await asyncio.sleep(1.0)
        await shot(page, f"login_submitted_{attempt}.png")

        # 等待登录结果
        t0 = time.time()
        last_action = 0.0
        ts_clicks = 0
        submit_retry = 0
        err_text = ""
        survey_hit = False
        while time.time() - t0 < LOGIN_TIMEOUT:
            await asyncio.sleep(1.2)
            url = page.url.lower()
            if "/auth/login/checkpoint" in url:
                print("⚠️ 账号启用了两步验证（2FA），脚本暂不支持，请改用 Cookie 方式或关闭 2FA")
                await shot(
                    page, "login_2fa_required.png",
                    caption=format_tg_detail("⚠️ 需要两步验证", "账号启用了 2FA，无法自动完成登录"),
                    push=True,
                )
                return False
            if "/auth/login" not in url:
                await asyncio.sleep(2)
                print(f"✅ 账号密码登录成功，已跳转: {page.url}")
                return True

            st = await _turnstile_state(page)
            rect = st.get("rect")

            # 识别交互式问卷/选择题挑战（控件异常放大）→ 刷新换新挑战
            if rect and (rect.get("h", 0) > 130 or rect.get("w", 0) > 430):
                print(f"⚠️ 登录页出现交互式问卷挑战（{rect.get('w', 0):.0f}x{rect.get('h', 0):.0f}），刷新页面换新挑战")
                await shot(page, f"login_turnstile_survey_{attempt}.png")
                survey_hit = True
                break

            # 还没有 token：周期性点击 Turnstile 复选框（真实鼠标坐标）
            if not st.get("token") and rect and time.time() - last_action >= 7:
                cx = rect["x"] + min(30, rect["w"] / 2)
                cy = rect["y"] + rect["h"] / 2
                try:
                    await page.mouse.move(cx - random.uniform(25, 70), cy + random.uniform(-12, 12))
                    await asyncio.sleep(random.uniform(0.12, 0.35))
                    await page.mouse.click(cx, cy)
                    ts_clicks += 1
                    last_action = time.time()
                    print(f"🖱️ 点击登录页 Turnstile 复选框 @ ({cx:.0f},{cy:.0f}) 第 {ts_clicks} 次")
                except Exception as e:
                    print(f"⚠️ 点击 Turnstile 失败: {str(e)[:80]}")
            elif st.get("token") and time.time() - last_action >= 8 and submit_retry < 2:
                # 已有 token 但页面没动：可能提交未触发，重点击一次登录按钮
                print("ℹ️ 已有 Turnstile token 但仍在登录页，重新点击登录按钮")
                await _click_login_submit(page)
                submit_retry += 1
                last_action = time.time()

            err_text = await _login_error_text(page)
            if err_text:
                print(f"❌ 登录页提示错误: {err_text[:200]}")
                break

        if not err_text and not survey_hit:
            print(f"⚠️ 登录等待超时（{LOGIN_TIMEOUT}s）")
            await shot(page, f"login_timeout_{attempt}.png")

        if err_text:
            low = err_text.lower()
            if any(k in low for k in ("too many", "throttle", "rate limit", "次数过多")):
                print("⛔ 登录尝试次数过多，停止重试")
                await shot(
                    page, "login_throttled.png",
                    caption=format_tg_detail("❌ 登录被限流", err_text[:200]),
                    push=True,
                )
                return False
            await shot(page, f"login_error_{attempt}.png")

        await asyncio.sleep(random.uniform(1.5, 2.5))

    return False


async def confirm_session(context: BrowserContext, page: Page) -> bool:
    """密码登录后确认会话确实有效：先 /api/client，再兜底直接打开服务器页看是否被踢回登录页。"""
    if await verify_login(context, page):
        return True
    try:
        await page.goto(SERVER_URL, wait_until="domcontentloaded", timeout=NAV_TIMEOUT)
        await asyncio.sleep(3)
        if "/auth/login" not in page.url.lower():
            print(f"✅ 会话有效：已进入 {page.url}")
            return True
        print("❌ 打开服务器页被重定向到登录页，会话无效")
    except Exception as e:
        print(f"⚠️ 会话确认异常: {str(e)[:100]}")
    return False


# ---------- 冷却期识别 ----------
def is_cooldown_text(text: str) -> bool:
    """识别未到续期时间的倒计时文案，如 '7d 1h Renew now'、'Renew in 2 days'"""
    if not text:
        return False
    t = text.lower()
    if re.search(r"\b\d+\s*[dhms]\b", t):
        return True
    if re.search(r"\d+\s*(day|days|hour|hours|minute|minutes|second|seconds)\b", t):
        return True
    if any(k in t for k in ("available in", "renew in", "cooldown", "not yet", "too early", "冷却")):
        return True
    return False


# ---------- 续期 JS ----------
_FIND_RENEW_JS = """
(() => {
    function visible(el) {
        const r = el.getBoundingClientRect();
        return r.width > 0 && r.height > 0;
    }
    const els = Array.from(document.querySelectorAll('button, a, [role="button"]'));
    const found = [];
    for (const el of els) {
        if (!visible(el)) continue;
        const txt = (el.innerText || el.textContent || el.getAttribute('aria-label') || el.getAttribute('title') || '')
            .trim().replace(/\\s+/g, ' ');
        const low = txt.toLowerCase();
        if (low.includes('renew') || txt.includes('续期')) {
            const disabled = !!(
                el.disabled ||
                el.getAttribute('disabled') !== null ||
                el.getAttribute('aria-disabled') === 'true' ||
                el.classList.contains('disabled')
            );
            found.push({ text: txt, disabled, tag: el.tagName.toLowerCase() });
        }
    }
    return {
        count: found.length,
        enabled: found.some(x => !x.disabled),
        items: found
    };
})()
"""

# 给「第一个可用且非冷却」的 Renew 元素打标记，随后由 Playwright 做可信点击
_MARK_RENEW_JS = """
(() => {
    function visible(el) {
        const r = el.getBoundingClientRect();
        return r.width > 0 && r.height > 0;
    }
    function hasCountdown(t) {
        return /\\b\\d+\\s*[dhms]\\b/i.test(t)
            || /\\d+\\s*(day|days|hour|hours|minute|minutes|second|seconds)\\b/i.test(t);
    }
    document.querySelectorAll('[data-mw-renew]').forEach(e => e.removeAttribute('data-mw-renew'));
    const els = Array.from(document.querySelectorAll('button, a, [role="button"]'));
    for (const el of els) {
        if (!visible(el)) continue;
        const txt = (el.innerText || el.textContent || el.getAttribute('aria-label') || '')
            .trim().replace(/\\s+/g, ' ');
        const low = txt.toLowerCase();
        if (!(low.includes('renew') || txt.includes('续期'))) continue;
        const disabled = !!(
            el.disabled ||
            el.getAttribute('disabled') !== null ||
            el.getAttribute('aria-disabled') === 'true' ||
            el.classList.contains('disabled')
        );
        if (disabled || hasCountdown(txt)) continue;
        try { el.scrollIntoView({ block: 'center', inline: 'center' }); } catch(e) {}
        el.setAttribute('data-mw-renew', '1');
        return { marked: true, text: txt };
    }
    return { marked: false };
})()
"""

# 给确认弹窗按钮打标记（优先匹配精确文案，避免误点页面其它 Renew）
_MARK_CONFIRM_JS = """
(() => {
    const words = ['confirm', 'yes', 'ok', 'continue', '确认', '确定', '继续'];
    const els = Array.from(document.querySelectorAll('button, a, [role="button"]'));
    document.querySelectorAll('[data-mw-confirm]').forEach(e => e.removeAttribute('data-mw-confirm'));
    for (const el of els) {
        const r = el.getBoundingClientRect();
        if (r.width === 0 || r.height === 0) continue;
        if (el.disabled || el.getAttribute('aria-disabled') === 'true') continue;
        const t = (el.innerText || el.textContent || '').trim().toLowerCase();
        if (words.includes(t) || /^add\\s+\\d+\\s+days?$/i.test(t)) {
            el.setAttribute('data-mw-confirm', '1');
            return { marked: true, text: t };
        }
    }
    return { marked: false };
})()
"""

_CLICK_MARKED_JS = """
(s) => {
    const el = document.querySelector(s);
    if (!el) return false;
    try { el.scrollIntoView({ block: 'center', inline: 'center' }); } catch(e) {}
    el.click();
    return true;
}
"""


async def _trusted_click(page: Page, selector: str, what: str) -> bool:
    """优先 Playwright 真实鼠标点击（isTrusted=true），失败再回退 JS click。"""
    try:
        loc = page.locator(selector).first
        await loc.scroll_into_view_if_needed(timeout=3000)
        await loc.click(timeout=6000)
        print(f"  · {what}: Playwright 可信点击成功")
        return True
    except Exception as e:
        print(f"  · {what}: Playwright 点击失败 ({str(e)[:80]})，回退 JS click")
    try:
        ok = await page.evaluate(_CLICK_MARKED_JS, selector)
        print(f"  · {what}: JS click -> {ok}")
        return bool(ok)
    except Exception as e:
        print(f"  · {what}: JS click 也失败: {str(e)[:80]}")
        return False


async def _page_text(page: Page) -> str:
    try:
        return (await page.evaluate("(() => (document.body && document.body.innerText) || '')()") or "").lower()
    except Exception:
        return ""


async def _goto(page: Page, url: str, tries: int = 2) -> bool:
    for i in range(1, tries + 1):
        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=NAV_TIMEOUT)
            return True
        except Exception as e:
            print(f"⚠️ 打开页面失败 ({i}/{tries}): {str(e)[:120]}")
            await asyncio.sleep(2)
    return False


async def do_renew(page: Page) -> bool:
    print(f"\n🔄 前往服务器概览页执行续期: {SERVER_URL}")
    if not await _goto(page, SERVER_URL):
        await shot(page, "renew_nav_fail.png",
                   caption=format_tg_detail("❌ 打开概览页失败", f"服务器 {SERVER_ID}"), push=True)
        return False
    await asyncio.sleep(4)

    if "/auth/login" in page.url.lower():
        print("❌ 会话已过期，无法续期")
        await shot(
            page,
            "renew_session_expired.png",
            caption=format_tg_detail("❌ 会话已过期", "无法进入概览页，请检查 Cookie 或 EMAIL/PASSWORD 配置"),
            push=True,
        )
        return False

    await shot(page, "renew_before.png")

    # 页面可能异步渲染 Renew 按钮：最多等 15s
    info = None
    t0 = time.time()
    while time.time() - t0 < 15:
        try:
            info = await page.evaluate(_FIND_RENEW_JS)
        except Exception as e:
            print(f"⚠️ 检测 Renew 按钮失败: {str(e)[:80]}")
            info = None
        if info and info.get("count"):
            break
        await asyncio.sleep(1.5)
    print(f"🔍 Renew 按钮检测: {info}")

    if not info or not info.get("count"):
        print("ℹ️ 未找到 Renew 按钮，当前无需续期或尚未开放")
        await shot(
            page,
            "renew_no_button.png",
            caption=format_tg_detail("ℹ️ 未找到续期按钮", f"服务器 {SERVER_ID}"),
            push=NOTIFY_COOLDOWN,
        )
        return True

    items = info.get("items") or []
    cooldown_items = [x for x in items if is_cooldown_text(x.get("text", "")) or x.get("disabled")]
    actionable_items = [x for x in items if not is_cooldown_text(x.get("text", "")) and not x.get("disabled")]

    # 冷却期 / 禁用：未到续期时间，正常退出
    if cooldown_items and not actionable_items:
        txt = cooldown_items[0].get("text", "")
        print(f"⏳ 未到续期时间（冷却中）: {txt}，正常结束")
        await shot(
            page,
            "renew_cooldown.png",
            caption=format_tg_detail("⏳ 未到续期时间", f"当前按钮: {txt}"),
            push=NOTIFY_COOLDOWN,
        )
        return True

    if not actionable_items:
        print(f"⏳ 续期按钮不可用: {items}")
        await shot(
            page,
            "renew_disabled.png",
            caption=format_tg_detail("⏳ 续期按钮不可用", str(items)[:200]),
            push=NOTIFY_COOLDOWN,
        )
        return True

    print("🖱️ 点击 Renew 按钮...")
    marked = await page.evaluate(_MARK_RENEW_JS)
    print(f"  · 标记结果: {marked}")
    clicked = False
    if marked and marked.get("marked"):
        clicked = await _trusted_click(page, "[data-mw-renew='1']", "Renew")
    if not clicked:
        print("⚠️ 未能点击 Renew 按钮，可能已进入冷却或状态已变化")
        await shot(
            page,
            "renew_click_fail.png",
            caption=format_tg_detail("⚠️ 未能点击 Renew 按钮", "可能已进入冷却或状态变化"),
            push=True,
        )
        return True

    await asyncio.sleep(2.5)

    # 处理确认弹窗 / Add N days：最多等 8s 出现
    confirm_clicked = False
    for _ in range(8):
        try:
            res = await page.evaluate(_MARK_CONFIRM_JS)
        except Exception:
            res = None
        if res and res.get("marked"):
            print(f"  · 确认弹窗按钮: {res.get('text')!r}")
            confirm_clicked = await _trusted_click(page, "[data-mw-confirm='1']", "确认弹窗")
            if confirm_clicked:
                await asyncio.sleep(3)
            break
        await asyncio.sleep(1)

    # 等待成功提示（最多 12s 轮询）
    success_keywords = [
        "renewed", "extended", "续期成功", "已续期",
        "renewal successful", "successfully renewed",
    ]
    page_text = ""
    for _ in range(12):
        page_text = await _page_text(page)
        if any(kw in page_text for kw in success_keywords):
            break
        await asyncio.sleep(1)

    if any(kw in page_text for kw in success_keywords):
        print("✅ 检测到续期成功提示")
        await shot(
            page,
            "renew_after.png",
            caption=format_tg_detail("✅ 续期成功", f"服务器 {SERVER_ID} 已续期"),
            push=True,
        )
        return True

    # 二次校验：按钮是否变成冷却倒计时或重新禁用
    try:
        after_info = await page.evaluate(_FIND_RENEW_JS)
        print(f"🔍 续期后按钮状态: {after_info}")
        after_items = (after_info or {}).get("items") or []
        if after_items and any(
            is_cooldown_text(x.get("text", "")) or x.get("disabled")
            for x in after_items
        ):
            print("✅ Renew 按钮已进入冷却/禁用，续期成功")
            await shot(
                page,
                "renew_after.png",
                caption=format_tg_detail("✅ 续期成功", f"服务器 {SERVER_ID} 已进入新周期"),
                push=True,
            )
            return True
    except Exception:
        pass

    print("⚠️ 未检测到明确成功提示，但流程已执行")
    await shot(
        page,
        "renew_after.png",
        caption=format_tg_detail("⚠️ 续期结果待确认", f"服务器 {SERVER_ID} 已点击，请手动检查"),
        push=True,
    )
    return True


# ---------- 主流程 ----------
async def main() -> int:
    print("#" * 36)
    print("  Meowlix FreeGP Auto Renew (优化版 2026-12-26)")
    print("#" * 36)
    print(f"🖥️ 服务器 ID: {SERVER_ID}  会话 Cookie 名: {COOKIE_NAME}")

    has_cookie = bool(COOKIE_VALUE) or os.path.isfile(STATE_FILE)
    has_password = bool(EMAIL and PASSWORD)
    if has_password:
        print(f"🔐 账号密码登录已配置: {_mask_email(EMAIL)}（Cookie 失效时自动回退）")
    if not has_cookie and not has_password:
        msg = "请配置 EMAIL + PASSWORD（账号密码登录），或 COOKIE_VALUE / state.json（Cookie 登录）"
        print(f"❌ {msg}")
        send_tg("❌", "配置缺失", msg)
        return 1

    proxy = resolve_proxy()
    tz = detect_exit_timezone(proxy is not None)
    clean_profile_locks(USER_DATA_DIR)

    args = [
        "--disable-blink-features=AutomationControlled",
        "--no-sandbox",
        "--disable-dev-shm-usage",
        "--no-first-run",
        "--no-default-browser-check",
        "--window-size=1920,1080",
        "--window-position=0,0",
        f"--lang={BROWSER_LANG}",
    ]
    launch_kwargs = dict(
        user_data_dir=USER_DATA_DIR,
        headless=HEADLESS,
        no_viewport=True,
        locale=BROWSER_LANG,
        args=args,
        proxy=proxy,
    )
    if tz:
        launch_kwargs["timezone_id"] = tz

    async with async_playwright() as p:
        try:
            context = await p.chromium.launch_persistent_context(**launch_kwargs)
        except Exception as e:
            print(f"❌ 浏览器启动失败: {type(e).__name__}: {e}")
            traceback.print_exc()
            send_tg("❌", "浏览器启动失败", f"{type(e).__name__}: {str(e)[:300]}")
            return 1

        page = context.pages[0] if context.pages else await context.new_page()
        exit_code = 0
        try:
            # 1. 加载历史状态 + 注入环境变量 Cookie
            state_val = await load_state_and_cookie(context)

            # 2. 验证登录态（Cookie 优先；环境变量 Cookie 失效时回退尝试 state.json 里的）
            valid = False
            if COOKIE_VALUE or state_val:
                valid = await verify_login(context, page)
                if not valid and state_val and state_val != COOKIE_VALUE:
                    print("🔁 环境变量 Cookie 无效，回退尝试 state.json 中的 Cookie...")
                    try:
                        await context.add_cookies([{
                            "name": COOKIE_NAME, "value": state_val, "domain": COOKIE_DOMAIN,
                            "path": "/", "httpOnly": True, "secure": True, "sameSite": "Lax",
                        }])
                        valid = await verify_login(context, page)
                    except Exception as e:
                        print(f"⚠️ 回退注入 state Cookie 失败: {e}")
            else:
                print("ℹ️ 未配置 Cookie，跳过 Cookie 校验")

            # 2.5 Cookie 无效/未配置 → 自动改用账号密码登录
            if not valid and has_password:
                print("🔐 Cookie 无效或未配置，自动改用账号密码登录...")
                logged = await do_password_login(context, page)
                if logged:
                    valid = await confirm_session(context, page)
                    if not valid:
                        print("⚠️ 账号密码登录后会话校验未通过")
                        await shot(
                            page, "login_verify_fail.png",
                            caption=format_tg_detail("⚠️ 登录后会话校验失败", "已提交登录但无法确认会话，请查看截图"),
                            push=True,
                        )
                else:
                    print("❌ 账号密码登录失败")

            if not valid:
                print("❌ 登录失败：Cookie 与账号密码登录均不可用，终止执行")
                await shot(
                    page,
                    "login_failed.png",
                    caption=format_tg_detail(
                        "❌ 登录失败",
                        f"Cookie 无效，账号密码登录也未成功（EMAIL={_mask_email(EMAIL) if has_password else '未配置'}）",
                    ),
                    push=True,
                )
                return 1

            # 3. 执行续期（冷却期会返回 True 正常退出）
            ok = await do_renew(page)
            if not ok:
                exit_code = 1
            else:
                print("\n✅ 流程结束")

        except Exception as e:
            print(f"\n❌ 异常: {type(e).__name__}: {e}")
            traceback.print_exc()
            try:
                await shot(
                    page,
                    "error.png",
                    caption=format_tg_detail("❌ 脚本异常", f"{type(e).__name__}: {str(e)[:200]}"),
                    push=True,
                )
            except Exception:
                send_tg("❌", "脚本异常", f"{type(e).__name__}: {str(e)[:200]}")
            exit_code = 1
        finally:
            # 无论成功还是未到时间，都保存并提取最新 Cookie
            try:
                await save_state_and_cookie(context)
            except Exception as e:
                print(f"⚠️ 保存状态异常: {e}")
            try:
                await context.close()
            except Exception:
                pass
        return exit_code


if __name__ == "__main__":
    try:
        sys.exit(asyncio.run(main()))
    except KeyboardInterrupt:
        sys.exit(130)
