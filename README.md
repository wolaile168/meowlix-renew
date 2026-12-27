# Meowlix FreeGP 自动续期

GitHub Actions 自动续期 freegp.meowlix.cc 服务器：账号密码登录 → 通过 Cloudflare Turnstile → 到期自动续期 → Telegram 通知。

## 特性

- **Windows runner + SeleniumBase UC**：真实浏览器、真实鼠标点击，过 Cloudflare Turnstile；
- **只依赖账号密码**：无需手工抓 Cookie；
- **未到续期时间自动跳过**：按钮显示剩余时间（如 `8d 22h`）时不点击、不推送、退出码 0；
- **可选代理**：支持 `vless://` `vmess://` `trojan://` `hysteria2://`/`hy2://` `tuic://` `anytls://` `socks5://`/`socks://` `ss://`，预检失败自动回退直连；
- **TG 通知**：续期成功 / 失败 / 异常都会推送文字 + 截图。

## 文件结构

```
├─ app.py                        # 续期主脚本（SeleniumBase UC）
├─ setup_proxy.ps1               # Windows 下初始化 sing-box 代理（NODE_LINK 可选）
├─ scripts/build_proxy.py        # 解析 NODE_LINK 生成 sing-box 配置
├─ requirements.txt
├─ .github/workflows/renew.yml   # GitHub Actions 工作流
└─ README.md
```

## Secrets 配置

| Secret | 是否必填 | 说明 |
|---|---|---|
| `EMAIL` | ✅ 必填 | 登录邮箱 |
| `PASSWORD` | ✅ 必填 | 登录密码 |
| `SERVER_ID` | ✅ 必填 | 服务器 ID（概览页 URL `/server/<SERVER_ID>/overview` 里的那一段） |
| `NODE_LINK` | ❌ 可选 | 代理链接（见下方支持协议），多条可用换行或逗号分隔 |
| `TG_BOT_TOKEN` | ❌ 可选 | Telegram Bot Token（通知） |
| `TG_CHAT_ID` | ❌ 可选 | Telegram Chat ID（通知） |
| `BROWSER_TZ` | ❌ 可选 | 浏览器时区，如 `America/New_York`；留空或与出口不一致时自动跟随出口 IP 时区 |
| `GH_PAT` | ❌ 可选 | 仅用于清理旧运行记录；不填会自动使用内置 `github.token` |

## 触发方式

| 触发 | 说明 |
|---|---|
| `workflow_dispatch` | Actions 页 **Run workflow** 手动按钮 |
| `repository_dispatch` (`types: [active_cron]`) | 被 Cloudflare Worker 定时 POST 唤醒，秒级触发，不受 GitHub 定时延迟影响 |

Cloudflare Worker（Cron Trigger）示例，`GH_TOKEN` 用 Fine-grained PAT（对该仓库需要 `Contents: Read and write`）：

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

Worker 环境变量：`GH_OWNER`、`GH_REPO`、`GH_TOKEN`（Secret）；Cron 按需设置，例如 `15 5 * * *`（每天 05:15 UTC）。

> 也可以在 `renew.yml` 里取消 `schedule` 两行注释，恢复 GitHub 自带定时。

## 部署步骤

1. 把本包内容放到仓库根目录并提交。
2. `Settings → Secrets and variables → Actions` 配置 `EMAIL`、`PASSWORD`、`SERVER_ID`，按需添加 `NODE_LINK`、`TG_*`、`BROWSER_TZ`。
3. `Actions` 页手动 `Run workflow` 试跑一次。

## 工作原理

1. **代理（可选）**：`setup_proxy.ps1` 调 `scripts/build_proxy.py` 解析 `NODE_LINK`，下载并后台启动 sing-box，
   本地入站 `socks5://127.0.0.1:1080`（另有 `http://127.0.0.1:1081`），预检通过后写入 `IS_PROXY=true` / `PROXY_SERVER`；
   预检失败回退直连（`IS_PROXY=false`），不中断流程。
2. **登录**：打开 `/auth/login` → 填 Email / Password → 过 Turnstile → 点 Sign in → 校验已离开登录页。
3. **Turnstile**：每轮只点一次，轮换 4 种方式，以 `input[name=cf-turnstile-response]` 是否拿到 token 判定通过：
   - `driver.uc_gui_click_captcha()`（SeleniumBase 官方 UC，pyautogui 真实点击）
   - `sb.cdp.solve_captcha()`
   - OS 级坐标点击（Windows `ctypes` 鼠标事件 / Linux `xdotool`，含 DPI 校正）
   - `sb.cdp.click_captcha()`
4. **续期**：进入 `/server/{SERVER_ID}/overview` → 定位续期按钮：
   - 按钮文案带剩余时间且 > 60 秒 → 未到续期时间，静默跳过（不点击、不通知、退出码 0）；
   - 否则点击续期，若弹出确认弹窗则处理弹窗内 Turnstile 并点确认按钮，再按页面提示 / 请求状态码 / 刷新二次确认判断结果。
5. **通知**：结果推送 Telegram（文字 + 截图）。

## 关于 NODE_LINK

- Turnstile 对机房 IP 很敏感，GitHub runner 直连基本过不了，**建议使用住宅/干净节点**（家宽 vless/vmess/trojan/hysteria2，或住宅 socks5 代理）。
- ws 类节点（vless/vmess/trojan + `type=ws`）会自动：
  - 去掉 path 里的 `?ed=...` 查询串；
  - 强制 `alpn=["http/1.1"]` 并在 headers 注入 Chrome `User-Agent`；
  - 用 TLS socket 做握手探测，原始参数非 101 时尝试 Host/SNI 变体并采用能通的那个。
- 预检失败时，工作流会输出 `config.sanitized.json`（uuid/password/public_key 已打码）和 `sing-box.log` 尾部。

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

- 日志开头应有 `🛠️ 脚本版本: v1.0.0`。
- 看 `📍 当前出口 IP`：应为代理节点 IP，而不是 GitHub runner 的机房 IP。
- 看 `🔎 第 N 轮状态 ... token=`：token 从 0 变非 0 即通过。
- `⏳ 未到续期时间，静默跳过` 属于正常现象（`session_state.json` 里 `outcome: not_due`）。
- 截图（`*.png`）、`session_state.json`、`config.sanitized.json`、`sing-box.log` 都在该次运行的 artifact `screenshots-<run_id>` 中。
