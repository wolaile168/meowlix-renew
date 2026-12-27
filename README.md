# Meowlix FreeGP 自动续期（GitHub Actions · v11 SeleniumBase UC 版）

参考 [eooce/Auto-Renew-Bothosting](https://github.com/eooce/Auto-Renew-Bothosting) 重写：
**windows-latest runner + SeleniumBase UC 模式 + 账号密码登录（不再依赖随时过期的 Cookie）+ sing-box 代理**。

## 文件结构

```
meowlix-renew/
├─ app.py                        # 续期主脚本（SeleniumBase UC）
├─ setup_proxy.ps1               # Windows 下初始化 sing-box 代理（可选）
├─ scripts/build_proxy.py        # 解析 NODE_LINK 生成 sing-box 配置
├─ requirements.txt
├─ .github/workflows/renew.yml   # GitHub Actions 工作流
├─ docs/诊断报告-52061580412.md   # 历次失败诊断记录
└─ README.md
```

## 工作原理

1. **代理（可选）**：`setup_proxy.ps1` 调 `scripts/build_proxy.py` 解析 `NODE_LINK`，下载并后台启动 sing-box，
   本地入站 `socks5://127.0.0.1:1080`（另有 `http://127.0.0.1:1081`），预检通过后写入 `IS_PROXY=true` / `PROXY_SERVER`。
   预检失败自动回退直连（`IS_PROXY=false`），不中断流程。
2. **登录（唯一方式：账号密码）**：打开 `/auth/login` → 填 Email / Password → 过 Cloudflare Turnstile →
   点 Sign in → 校验已离开登录页（无密码框、URL 不在登录路径、无错误提示）。
3. **Turnstile 四级点击轮换**（每轮只点一次，以 `input[name=cf-turnstile-response]` 是否拿到 token 判定）：
   - 方式 1：`driver.uc_gui_click_captcha()`（SeleniumBase 官方 UC，pyautogui 真实点击）
   - 方式 2：`sb.cdp.solve_captcha()`
   - 方式 3：OS 级坐标点击（Windows `ctypes` 鼠标事件 / Linux `xdotool`，含 DPI 校正）
   - 方式 4：`sb.cdp.click_captcha()`
4. **续期**：进入 `/server/{SERVER_ID}/overview` → 找到续期按钮（JS 枚举可见可点元素并打标记后点击）→
   若弹出 Turnstile 先过验证 → 依据页面提示 / 拦截到的写请求状态码 / 刷新二次确认判断成功与否。
5. **通知**：结果推送 Telegram（文字 + 截图，可选）。

## Secrets 配置

| Secret | 是否必填 | 说明 |
|---|---|---|
| `EMAIL` | ✅ 必填 | 登录邮箱 |
| `PASSWORD` | ✅ 必填 | 登录密码 |
| `SERVER_ID` | ✅ 必填 | 服务器 ID（概览页 URL `/server/<SERVER_ID>/overview` 里的那一段） |
| `NODE_LINK` | ❌ 可选 | 代理链接，支持 `vless://` `vmess://` `trojan://` `hysteria2://`/`hy2://` `tuic://` `anytls://` `socks5://`/`socks://` `ss://`；多条可用换行/逗号分隔 |
| `TG_BOT_TOKEN` | ❌ 可选 | Telegram Bot Token（通知） |
| `TG_CHAT_ID` | ❌ 可选 | Telegram Chat ID（通知） |
| `BROWSER_TZ` | ❌ 可选 | 浏览器时区，如 `America/New_York`；留空或与出口不一致时自动跟随出口 IP 时区 |

> `COOKIE_NAME` / `COOKIE_VALUE` / `GH_PAT` 等旧变量已不再需要（v11 只用账号密码登录）。

## 触发方式（手动 + Cloudflare 外部秒级唤醒）

`renew.yml` 支持两种触发：

| 触发 | 说明 |
|---|---|
| `workflow_dispatch` | Actions 页的 **Run workflow** 手动按钮 |
| `repository_dispatch` (`types: [active_cron]`) | 被 Cloudflare Worker 定时 POST 唤醒，秒级触发，不受 GitHub 定时延迟影响 |

Cloudflare Worker（Cron Trigger）示例，Token 用 Fine-grained PAT（对该仓库只需 `Contents: Read and write`，用于 `repository_dispatch`）：

```js
export default {
  async scheduled(event, env, ctx) {
    await fetch(`https://api.github.com/repos/${env.GH_OWNER}/${env.GH_REPO}/dispatches`, {
      method: "POST",
      headers: {
        "Authorization": `Bearer ${env.GH_TOKEN}`,
        "Accept": "application/vnd.github+json",
        "User-Agent": "cf-cron-waker",
        "Content-Type": "application/json",
      },
      body: JSON.stringify({ event_type: "active_cron" }),
    });
  },
};
```

Cron 表达式按需设置（如 `15 5 * * *` 对应每天 05:15 UTC）。需要绑定环境变量 `GH_OWNER`、`GH_REPO`、`GH_TOKEN`（Secret）。

## 部署步骤

1. 把本包内容覆盖到你的仓库（`wolaile168/meowlix-renew`）根目录，提交。
2. 仓库 `Settings → Secrets and variables → Actions` 配置 `EMAIL`、`PASSWORD`、`SERVER_ID`，按需加 `NODE_LINK`、`TG_*`、`BROWSER_TZ`。
3. `Actions` 页手动 `Run workflow` 试跑；自动触发由 Cloudflare Worker 调 `repository_dispatch(active_cron)`，或在 `renew.yml` 里取消 `schedule` 注释恢复 GitHub 自带 cron。

## 关于 NODE_LINK（重要）

- Cloudflare Turnstile 对机房 IP 很敏感：GitHub runner 直连（Azure 机房）基本过不了，**建议用住宅/干净节点**（如家宽 vless/vmess/trojan/hysteria2，或直接填住宅 socks5 代理 `socks5://user:pass@host:port`）。
- ws 类节点（vless/vmess/trojan + `type=ws`）会自动：
  - 去掉 path 里的 `?ed=...` 查询串（sing-box 不支持 early data，带查询串容易被 CDN 判 404）；
  - 强制 `alpn=["http/1.1"]` 并在 headers 里注入 Chrome `User-Agent`（sing-box 默认 Go UA 可能被 CDN 返回 404）；
  - 用 TLS socket 做握手探测，原始参数非 101 时自动尝试 Host/SNI 变体并采用能通的那个。
- 代理预检失败时，工作流会打印 `config.sanitized.json`（uuid/password/public_key 已打码）和 `sing-box.log` 尾部，方便核对参数。

## 本地运行（Windows，可选）

```powershell
pip install -r requirements.txt
seleniumbase install chromedriver
$env:EMAIL="you@example.com"; $env:PASSWORD="***"; $env:SERVER_ID="123"
$env:NODE_LINK="vless://..."; $env:BASE_URL="https://freegp.meowlix.cc"
pwsh -NoProfile -ExecutionPolicy Bypass -File .\setup_proxy.ps1
python app.py
```

## 排查要点

- 日志开头应有 `🛠️ 脚本版本: v11.2-2026-12-27-sb`，否则说明仓库里还是旧版 `app.py`。
- 看 `📍 当前出口 IP`：必须是你的代理节点 IP，不能是 GitHub runner 的机房 IP。
- 看 `🔎 第 N 轮状态 ... token=`：token 从 0 变非 0 即通过；一直 0 说明点击未生效或 IP 被 Turnstile 拒。
- 续期按钮显示 `8d 22h` 之类剩余时间时属于**未到续期时间**，脚本会静默跳过（`outcome: not_due`，退出码 0，无 TG 通知），这是正常现象。
- 失败截图（`*.png`，含 `renew_after_click.png`）、`session_state.json`、`config.sanitized.json`、`sing-box.log` 都在该次运行的 artifact `screenshots-<run_id>` 里。

## 版本记录

- **v11.2（2026-12-27，当前）**：
  - 去掉日志里残留的「会话失效，尝试账号密码登录」，改为 `🔐 使用账号密码登录: wo***@gmail.com`。
- **v11.1（2026-12-27）**：
  - **未到续期时间静默跳过**：续期按钮文案里带剩余时间（如 `8d 22h / Renew now`、`Renew in 12:34:56`、`8天22小时`）且剩余 > 60 秒时，
    直接记录 `⏳ 未到续期时间…静默跳过`，写 `outcome: not_due`，**不点击、不推送 TG、退出码 0**；
  - 续期点击后新增弹窗多步处理：轮询识别 `role=dialog/modal/dialog` 类弹窗，自动过弹窗内 Turnstile、
    点 `Continue with the free plan` / 确认 / 续期 类主按钮（最多 4 次），再判断 toast / 写请求状态码 / 刷新二次确认；
  - 失败时诊断更详细：打印全部可见按钮、iframe、弹窗文案、最近 10 条网络记录，并多存一张 `renew_after_click.png`。
- **v11（2026-12-27）**：参考 eooce/Auto-Renew-Bothosting 重写。runner 换 `windows-latest`；浏览器层从 patchright 换成 SeleniumBase UC；
  Turnstile 换成 4 级点击（uc_gui_click_captcha / cdp.solve_captcha / OS ctypes 点击 / cdp.click_captcha）+ token 判定；
  登录只保留账号密码；代理脚本支持 tuic、socks5，ws 路径去查询串并注入 Chrome UA/ALPN，输出脱敏配置。
- v10 及之前（Linux + patchright + Xvfb）：历次诊断见 `docs/诊断报告-52061580412.md`。
