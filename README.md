# 🚀 Meowlix FreeGP 自动续期脚本 (GitHub Actions)

自动登录并完成 [Meowlix FreeGP](https://freegp.meowlix.cc) 面板的服务器续期任务。针对 GitHub Actions 数据中心 IP 难以通过 Cloudflare Turnstile 的问题，本项目采用 **Cookie 会话注入 + Patchright 持久化上下文 + 自动刷新 Secret + Telegram 图文通知** 的方案。

---

## ✨ 功能特性

- **🍪 Cookie 优先**：优先注入会话 Cookie（`pterodactyl_session`）直接进入面板；`COOKIE_VALUE` 与 `state.json` 互为兜底（环境变量失效时自动回退尝试 state 里的 Cookie）。
- **🔐 账号密码登录（Cookie 失效自动回退）**：配置 `EMAIL` + `PASSWORD` 后，Cookie 无效/过期/未配置时自动打开登录页填表 → 过 Cloudflare Turnstile（真实鼠标点击复选框）→ 表单自动提交 → 登录成功后自动刷新 Cookie 并回写 Secret；下次仍优先用 Cookie。
- **🔄 Cookie 自动刷新回写**：每次运行后保存 `state.json`，**仅当 Cookie 有变化时**才写 `new_cookie.txt`，通过 `GH_PAT` 回写 Secret `COOKIE_VALUE`，避免无意义的 Secret 写入。
- **⏳ 冷却期精准识别**：自动识别 `7d 1h Renew now` 等倒计时文案，视为未到续期窗口，正常退出（exit 0），不报错、不误点。
- **🎯 续期双重校验**：先等页面异步渲染出 Renew 按钮，再用 Playwright **可信鼠标点击**（失败回退 JS click）；确认弹窗（Confirm / Add N days）同样可信点击；最后用成功文案 + 按钮重新进入冷却双重校验。
- **📸 Telegram 图文通知**：冷却中、续期成功、Cookie 失效、脚本异常、**浏览器启动失败**等节点都会推送；`NOTIFY_COOLDOWN=false` 可关闭冷却期的每日推送。
- **🌐 代理多协议 / 多节点**：`NODE_LINK` 由 `scripts/build_proxy.py` 解析，支持多条链接与多种协议，多节点自动 urltest 选优；节点不可用时自动回退直连。
- **🕒 环境伪装**：时区跟随代理出口 IP（如 `Europe/Rome`），语言 `en-US`，1920×1080 有头 Chromium 跑在 Xvfb 上。
- **🧹 自动清理旧记录**：每次执行后删除历史运行，仅保留最近 **5 次**（含截图与 state）。

---

## 📂 项目结构

```text
.
├── app.py                        # 自动续期主脚本
├── scripts/
│   └── build_proxy.py            # NODE_LINK → sing-box config.json（多协议/多节点）
├── requirements.txt              # Python 依赖（patchright、requests）
├── LICENSE                       # MIT + 附加说明（转载须注明来源）
├── README.md
└── .github/
    └── workflows/
        └── renew.yml             # GitHub Actions 工作流
```

---

## 🔑 配置 Secrets

进入 GitHub 仓库的 Settings → Secrets and variables → Actions，添加以下 Secrets：

| Secret 名称 | 是否必填 | 说明 |
| --- | --- | --- |
| `SERVER_ID` | ✅ | 服务器 ID，例如 `1161ba23`（对应 `https://freegp.meowlix.cc/server/<SERVER_ID>/overview`） |
| `EMAIL` | ⭐ 推荐 | 面板登录账号（邮箱或用户名）；与 `PASSWORD` 一起配置后，Cookie 失效会自动账号密码登录 |
| `PASSWORD` | ⭐ 推荐 | 面板登录密码（仅存于 GitHub Secrets，脚本不会打印） |
| `COOKIE_NAME` | 可选 | 面板会话 Cookie 名称，默认 `pterodactyl_session`（脚本会自动探测并回写纠正，一般不用填） |
| `COOKIE_VALUE` | 可选 | 面板会话 Cookie 值；有 `EMAIL`+`PASSWORD` 时可不填，首次密码登录后会自动写入 |
| `GH_PAT` | ⭐ 推荐 | GitHub Personal Access Token，用于自动回写 `COOKIE_VALUE`（需 Secrets: Read and write 权限） |
| `TG_BOT_TOKEN` | ⭐ 可选 | Telegram Bot Token（图文通知） |
| `TG_CHAT_ID` | ⭐ 可选 | Telegram Chat ID（用户或群组 ID） |
| `NODE_LINK` | ⭐ 可选 | 代理节点链接，**支持多协议、多条链接**；未配置或启动失败自动直连 |
| `BROWSER_TZ` | 可选 | 手动指定浏览器时区（如 `Asia/Shanghai`）；不填则按代理出口 IP 自动识别 |

可选变量（Settings → Variables）：`NOTIFY_COOLDOWN=false` 可关闭冷却期的每日 TG 推送。

---

## 🛠️ 首次使用指南

### 1. 配置登录凭据（二选一，推荐同时配置）

**方式 A：账号密码登录（推荐，免手动抓 Cookie）**

1. 在 Secrets 里填 `EMAIL`（登录邮箱或用户名）与 `PASSWORD`。
2. 首次运行若没有有效 Cookie，脚本会自动打开登录页填表、通过 Turnstile 并登录。
3. 登录成功后自动保存 Cookie 并回写 `COOKIE_VALUE`（需 `GH_PAT`），之后运行仍优先复用 Cookie，失效才再次自动登录。

**方式 B：手动 Cookie（兼容旧用法）**

1. 在自己电脑的 Chrome/Edge 打开 `https://freegp.meowlix.cc/auth/login` 并手动登录。
2. 按 F12 → Application（应用）→ Cookies → `https://freegp.meowlix.cc`。
3. 找到 `pterodactyl_session`（httpOnly 的会话 Cookie），复制 Value。
4. 将 Value 填入 `COOKIE_VALUE`；`COOKIE_NAME` 可留空（默认即 `pterodactyl_session`）。

> 登录流程：`GET /sanctum/csrf-cookie` → `POST /auth/login`（`user` / `password` / `g-recaptcha-response`=Turnstile token）；若账号开启了两步验证（跳转 `/auth/login/checkpoint`），脚本会推送 TG 提示并退出，此时请关闭 2FA 或改用 Cookie 方式。

### 2. 配置自动刷新权限（GH_PAT）

- Fine-grained token：仅授权目标仓库，权限勾选 **Secrets: Read and write** 与 **Contents: Read**。
- 或 Classic token：勾选 `repo`。
- 将 Token 存入仓库 Secret `GH_PAT`。

### 3. 配置 Telegram 通知（可选）

1. 通过 [@BotFather](https://t.me/BotFather) 创建 Bot，获取 `TG_BOT_TOKEN`。
2. 向 Bot 发送任意消息后访问 `https://api.telegram.org/bot<TOKEN>/getUpdates` 获取 `chat.id`，填入 `TG_CHAT_ID`。

### 4. 运行

- 默认每天 UTC 10:00（北京时间 18:00）自动运行。
- 也可在 Actions → **Meowlix FreeGP Renew** → Run workflow 手动触发。

---

## 🌐 NODE_LINK 多协议 / 多节点说明

`NODE_LINK` 可以只填一条，也可以填多条（换行、逗号、分号、空格、`|` 分隔均可），由 `scripts/build_proxy.py` 解析成 sing-box 配置（本地 HTTP 代理 `127.0.0.1:1081`）：

| 协议 | 链接格式示例 |
| --- | --- |
| `vless` | `vless://uuid@host:443?security=reality&sni=www.microsoft.com&fp=chrome&pbk=xxx&sid=ab12&type=tcp&flow=xtls-rprx-vision#节点1` |
| `vless` (ws/tls) | `vless://uuid@host:443?security=tls&sni=a.com&type=ws&path=%2Fws&host=a.com#节点2` |
| `vmess` | `vmess://BASE64(JSON)`（标准 v2rayN 格式，支持 tcp/ws/grpc/h2/httpupgrade） |
| `trojan` | `trojan://password@host:443?sni=t.com&type=ws&path=/t#节点3` |
| `hysteria2` | `hysteria2://password@host:443?sni=hy.com&obfs=salamander&obfs-password=xx#节点4` |
| `hysteria` | `hysteria://host:443?auth=xx&peer=hy.com&upmbps=20&downmbps=100#节点5` |
| `tuic` | `tuic://uuid:password@host:443?congestion_control=bbr&alpn=h3&sni=tu.com#节点6` |
| `anytls` | `anytls://password@host:443?sni=any.com#节点7` |
| `socks5` | `socks5://user:pass@host:1080#节点8` |
| `ss` | `ss://BASE64(method:password)@host:8388#节点9` |
| `http(s)` | `http://user:pass@host:8080#节点10` |

- 多节点时自动加 `urltest` 出站（每 3 分钟测速 `gstatic.com/generate_204`，走延迟最低的节点，挂了自动切）。
- 某条链接解析失败只打印 `[WARN]` 跳过；全部失败会报错并在日志列出支持的协议。
- 工作流自动下载最新稳定版 sing-box（anytls 需要 ≥ 1.12），下载失败回退 v1.14.11。

---

## ⚙️ 工作流执行流程

1. **安装依赖**：清理失效的微软 APT 源；安装 Xvfb / 字体 / jq；`pip install -r requirements.txt`；`patchright install chromium`。
2. **缓存**：缓存 `~/.cache/ms-playwright` 与 `patchright_profile`（保留 Cookie / CF 信任状态），并清理残留的 `Singleton*` 锁文件。
3. **虚拟显示**：后台启动 `Xvfb :99`（1920×1080），写入 `DISPLAY=:99`。
4. **代理**：配置了 `NODE_LINK` 时启动 sing-box（多协议/多节点），并预检代理访问目标站点的状态码；失败自动回退直连。
5. **运行 `app.py`**：
   - 恢复 `state.json` 并注入 `COOKIE_VALUE`；探测出口 IP / 时区；自动探测实际会话 Cookie 名；
   - 校验登录态（先直接请求 `/api/client`，再兜底走页面）；
   - **Cookie 无效/未配置时自动账号密码登录**：填表 → 等/点 Turnstile → 自动提交 → 跳转成功后再用 `/api/client` 与服务器页确认会话；
   - 进入概览页等待 Renew 按钮渲染 → 冷却期正常退出 / 可用则可信点击续期并校验；
   - `finally` 保存 `state.json`，Cookie 有变化才写 `new_cookie.txt`。
6. **回写 Secret**：Cookie 有变化且配置了 `GH_PAT` 时 `gh secret set COOKIE_VALUE`；Cookie 名称变化时同步更新 `COOKIE_NAME`。
7. **上传产物**：`*.png`、`state.json`、`sing-box.log`（保留 7 天）。
8. **清理**：删除第 6 次及更早的历史运行记录。

---

## 🆕 2026-12-26 优化记录

- **代理预检失败自动回退直连**：节点返回 `Connection reset by peer` 时（预检 HTTP 000），workflow 重试 3 次后关闭 sing-box 并置 `IS_PROXY=false`；`app.py` 的 `resolve_proxy()` 也会真实请求登录页校验代理，失败则改直连，不再出现「代理已启动但浏览器全部 `ERR_CONNECTION_RESET`」。
- **Cookie 注入域名与站点一致**：改为 host-only 的 `freegp.meowlix.cc`（与服务器 `Set-Cookie` 一致），密码登录后服务端新会话可直接覆盖旧 Cookie；挑会话 Cookie 时优先 httpOnly + 含 session 的项。
- **新增账号密码登录（Cookie 失效自动回退）**：`EMAIL` + `PASSWORD` 登录页自动填表；用真实鼠标坐标点击登录页 Turnstile 复选框，识别到交互式问卷挑战则刷新换新挑战；Turnstile 通过后表单自动提交（或重点击登录按钮）；成功后校验会话再续期。账号密码不落盘、不打印。
- **会话 Cookie 名修正**：本站实际会话 Cookie 为 `pterodactyl_session`（httpOnly），旧默认 `SGSESSION` 有误；现在自动探测实际名称，挑 Cookie 时排除 `XSRF-TOKEN`，名称变化时通过 `new_cookie_name.txt` 自动回写 `COOKIE_NAME`。
- **登录态校验更可靠**：改用 `context.request.get(/api/client)` 直接判断 HTTP 状态与 JSON（不再只靠页面文字匹配），页面访问仅作兜底；同时支持 `/auth/login` 重定向判断。
- **Cookie 兜底**：`COOKIE_VALUE` 失效时自动回退尝试 `state.json` 中的 Cookie；Cookie 未变化不再写 `new_cookie.txt`，工作流也不重复 `gh secret set`。
- **续期点击改用可信点击**：先用 JS 给目标按钮打 `data-mw-renew` / `data-mw-confirm` 标记，再由 Playwright `locator.click()` 真实点击，失败回退 JS click；Renew 按钮等待渲染最多 15s，确认弹窗轮询 8s，成功文案轮询 12s。
- **代理升级为多协议多节点**：不再依赖外部 `setup_proxy.sh`，改用自带 `scripts/build_proxy.py` + sing-box 最新版，支持 11 种协议与多节点 urltest，并做预检与启动失败回退直连。
- **环境与稳定性**：时区跟随出口 IP、窗口固定 1920×1080、`--lang=en-US`；`patchright_profile` 与 Chromium 缓存跨运行复用（带锁文件清理）；浏览器启动失败也会推 Telegram 并返回非零退出码。
- **通知降噪**：新增 `NOTIFY_COOLDOWN` 变量（默认 `true`），设为 `false` 可关闭冷却期每日推送。
- **依赖修正**：`requirements.txt` 改为 `patchright` + `requests`（原为 seleniumbase 残留）。
- **新增 `LICENSE`**（MIT + 附加说明：转载须注明来源、免责声明）。

---

## 📌 面板续期规则与状态说明

- **续期窗口**：FreeGP 免费服务器生命周期通常为 7 天，到期前约 3 天开放 Renew 按钮。未开放时按钮显示倒计时（如 `7d 1h Renew now`），脚本判定为未到时间并正常结束。
- **结果判定**：
  - 成功：页面出现 `renewed / extended / 续期成功` 等提示，或按钮重新变为冷却倒计时/禁用状态。
  - 待确认：点击后未检测到明确文案变化，会推送截图提醒手动核查。

---

## 🩺 常见问题排查

| 现象 | 可能原因 | 解决方法 |
| --- | --- | --- |
| 日志提示 Cookie 无效：被重定向到登录页 | Cookie 过期或名称错误 | 已配置 `EMAIL`/`PASSWORD` 时会自动改账号密码登录；未配置请补上，或手动更新 `COOKIE_NAME` / `COOKIE_VALUE` |
| 账号密码登录失败，日志出现 `交互式问卷挑战` | 登录页 Turnstile 弹了问卷（节点 IP 风险高） | 换更干净的 `NODE_LINK` 节点（住宅 IP 优先）后重试 |
| 账号密码登录跳转 `/auth/login/checkpoint` | 账号启用了两步验证 2FA | 关闭 2FA，或继续使用 Cookie 方式登录 |
| 日志提示 `登录被限流` | 密码错误/尝试过多被临时限制 | 核对 `EMAIL`/`PASSWORD`，等待一段时间再运行 |
| 自动更新 Cookie Secret 提示未配置 GH_PAT | 未设置 PAT 或权限不足 | 按上文配置具有 Secrets 写权限的 `GH_PAT` |
| `apt-get update` 报 403 Forbidden | 微软源失效 | 工作流已内置自动删除含 `packages.microsoft.com` 的源文件 |
| 日志出现 `[WARN] sing-box 启动失败` | 节点链接格式不支持或全部解析失败 | 查看 `scripts/build_proxy.py` 输出的 `[WARN]/[ERROR]` 与 `sing-box.log` |
| `代理预检` 非 200/302 | 节点被目标站点或 CF 拦截 | 换更干净的节点（住宅 IP 优先），或多填几个节点让 urltest 选优 |
| 浏览器启动失败 | 配置目录锁残留 / Chromium 未安装 | 工作流已自动清理锁文件并缓存 Chromium；仍失败看日志与 TG 通知 |
| TG 未收到截图 | 未配置 `TG_BOT_TOKEN` / `TG_CHAT_ID` 或 Bot 未启动会话 | 确认 Token/Chat ID 正确，且先向 Bot 发送过 `/start` |
| 续期点击后无反应 | 尚未进入窗口或接口冷却中 | 查看 TG 截图与冷却倒计时，等待进入窗口后再执行 |

---

## 🔒 安全说明

`COOKIE_VALUE` 与 `GH_PAT` 等同于账户与仓库写权限凭证，务必仅保存在 GitHub Secrets 中，切勿硬编码或提交至代码仓库。日志只输出 Cookie 长度，不打印完整值。

---

## 📄 许可证

[MIT License](./LICENSE)

- 完整条款见根目录 `LICENSE`（含「附加说明 / NOTICE」）。
- **转载 / 再分发须保留 `LICENSE` 与版权声明，并注明原始来源**。
- 本程序仅供学习交流，使用者须遵守所在地法律法规及平台服务条款；因使用本程序造成的任何问题，作者与贡献者不承担任何责任。
