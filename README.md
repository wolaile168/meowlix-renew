# Meowlix FreeGP Auto Renew（修复版）

GitHub Actions 自动续期 `freegp.meowlix.cc` 服务器：sing-box 代理 → patchright 无头浏览器 → 校验登录态 → 执行续期 → 回写 Cookie Secret → TG 通知。

> 本包基于 2026-12-27 05:15 UTC 那次失败运行（run 52061580412）的日志重建，并修复了导致
> 「❌ 会话已过期，无法续期」的根因。详细分析见 [`docs/诊断报告-52061580412.md`](docs/诊断报告-52061580412.md)。
>
> v2（2026-12-27）：结合 TG 通知里的实际登录页截图（Sign In / Email / Password / 紫色 Sign in 按钮），
> 对齐了登录表单选择器，并支持 SPA 原地渲染登录表单的识别。
>
> v3（2026-12-27）：登录页存在 **Cloudflare Turnstile「Verify you are human」** 复选框，未通过前 Sign in 按钮为禁用态。
> 新增 `turnstile_state()` / `click_turnstile()` / `handle_turnstile()`：先等自动通过，再穿透 iframe 或按坐标点击复选框，
> 检测到 token（`cf-turnstile-response`）后再提交；浏览器时区自动对齐出口 IP 时区（避免时区不一致导致 Turnstile 更难通过）。
>
> v4（2026-12-27）：v3 日志显示 `frame:input[type='checkbox']` 点击无效（frame 内 input 是隐藏元素，DOM click 不触发校验）。
> 改为**真实鼠标坐标点击** iframe 左侧方框（移动轨迹 + 按下/抬起），只在确认「未勾选且未在校验」时才再次点击，最多 4 次；
> 失败后刷新登录页重填表单重试一次（2/2）；工作流安装**真实 Google Chrome** 并以 `channel=chrome` 启动（失败回退 chromium），
> 去掉 `--disable-blink-features`/`--no-sandbox` 等易被指纹识别的启动参数。
>
> v5（2026-12-27）：v4 日志显示出口仍是旧的 RO 节点 `78.154.103.7`（美国住宅节点没生效），且鼠标落点固定为 `mouse(157,515)`。
> v5 把鼠标落点改为优先取 iframe 内 checkbox/label 的精确 `bounding_box`（`frame-box:...`），拿不到再用 iframe 偏移；
> 多次点击轮换 ±6px 偏移；诊断日志增加 iframe 的 `box` 坐标。
> **注意：换节点必须更新 Secret `NODE_LINK`，否则跑的仍是旧节点。**
>
> v6（2026-12-27）：v5 日志显示新 vmess 节点（`saas.sin.fan` CDN）握手 404 → 预检失败 → 自动回退直连，
> 出口变成 GitHub runner 机房 IP（135.233.180.192 San Antonio），Turnstile 仍不过。
> v6 重写 `build_proxy.py` 的 vmess 解析（ws/httpupgrade/grpc/h2/tcp-http，ws 的 ALPN 强制 `http/1.1`，Host 回退 sni/add，
> 透传 utls 指纹，并打印 `[INFO] vmess 参数: ...` 便于核对）；`app.py` 直连时强提示机房 IP 风险，浏览器改为 `no_viewport=True`。
>
> v7（2026-12-27）：v6 日志显示芬兰 vmess 节点（`cf.877774.2...`，path `/vmess-argo?ed=2560`）仍 404。
> `build_proxy.py` 新增 **WebSocket 握手探测**：生成配置后对每个 ws 节点直接发一次 TLS+WS 升级请求，打印状态行
> （`[INFO] 握手探测[...] 原始: HTTP/1.1 404 Not Found`）；原始参数不是 101 时自动尝试变体——去掉 `?ed=...` 查询、
> Host 改回服务器地址、SNI 改回服务器地址——采用第一个返回 101 的变体并写进 config.json。
> 这样即使链接里的 `?ed=2560`/Host/SNI 与 CDN 规则不匹配，也能在同一次运行里自动纠正。
>
> v8（2026-12-27）：17:47 截图显示复选框完全没反应（用户同节点手动点能过），判断是点击没落到控件上 + 环境指纹问题。
> ① `click_turnstile()` 改为三策略轮换：`label`（Playwright 直接点 iframe 内 label/role=checkbox/可见 input，浏览器自己算中心）→
> `coord`（CDP 鼠标坐标点 iframe 左侧方框，带随机抖动）→ `os`（`xdotool` 发 X11 系统级点击，绕过 CDP 合成事件）；
> ② 点击前 `human_warmup()` 随机移动鼠标 + 小幅滚动；
> ③ 注入 `STEALTH_INIT_JS` 掩盖 Xvfb 下 SwiftShader WebGL 渲染器与低 CPU/内存指标；
> ④ 诊断日志增加 iframe 内 label/input/checkbox 元素的 `dom` 坐标；工作流安装 `xdotool`。
>
> v9（2026-12-27）：账号密码登录是 Cookie 过期后的长期兜底，继续加固 Turnstile：
> ① 新增 `key` 策略（聚焦 iframe 内 checkbox 后按 Space，真实键盘事件）；
> ② 进入登录页前清除旧 `cf_clearance`/`__cf_bm`（与旧出口 IP 绑定，残留会让校验更严）；
> ③ `os` 策略点击前 `bring_to_front()`；④ 每次点击后自动截图 `turnstile_click_N.png`，artifact 里可直接看到点没点上、有没有 spinner；
> ⑤ 点击计划扩展为 label → coord → os → key → coord。

## 一、目录结构

```
meowlix-renew/
├─ .github/workflows/renew.yml   # 工作流（checkout → 依赖 → 缓存 → Xvfb → sing-box → 续期 → 回写 Secret → 产物 → 清理）
├─ app.py                        # 续期主程序（登录态校验 / 账密回退 / 点击续期 / 导出 Cookie）
├─ scripts/build_proxy.py        # NODE_LINK → sing-box config.json（支持 hy2/anytls/vless/trojan/ss/vmess）
├─ requirements.txt              # patchright + requests
├─ docs/诊断报告-52061580412.md   # 本次失败日志的完整诊断
└─ .gitignore
```

## 二、需要配置的 Secrets

在仓库 `Settings → Secrets and variables → Actions` 中配置：

| Secret | 必填 | 说明 |
|---|---|---|
| `SERVER_ID` | ✅ | 服务器 ID（概览页 URL `/server/{id}/overview` 里的 id） |
| `COOKIE_NAME` | ✅ | **真正的登录会话 Cookie 名**（不是 `cf_clearance`、不是 `XSRF-TOKEN`） |
| `COOKIE_VALUE` | ✅ | 对应会话 Cookie 的值 |
| `EMAIL` | 推荐 | 站点登录邮箱，Cookie 失效时回退登录 |
| `PASSWORD` | 推荐 | 站点登录密码 |
| `NODE_LINK` | 推荐 | 代理节点链接，如 `hysteria2://密码@host:port?sni=xxx&insecure=1#RO-节点`；多条用换行/逗号分隔 |
| `BROWSER_TZ` | 推荐 | 浏览器时区，如 `Europe/Bucharest`（与代理出口一致） |
| `TG_BOT_TOKEN` | 可选 | Telegram Bot Token |
| `TG_CHAT_ID` | 可选 | Telegram Chat ID |
| `GH_PAT` | 推荐 | 具备 `repo` + `workflow` 权限的 PAT，用于自动回写 `COOKIE_NAME` / `COOKIE_VALUE` 和清理旧运行记录 |

## 三、如何拿到正确的会话 Cookie

1. 用 Chrome 无痕窗口打开 `https://freegp.meowlix.cc/auth/login`，手动登录（必要时完成 Cloudflare 校验）。
2. F12 → `Application → Cookies → https://freegp.meowlix.cc`。
3. 找到那个**值较长、名字带 session/remember 之类**的 Cookie（例如 `laravel_session`、`meowlix_session` 等），
   **不要**选 `cf_clearance`、`__cf_bm`、`XSRF-TOKEN`。
4. 把它的名字写入 `COOKIE_NAME`，值写入 `COOKIE_VALUE`。

> 提示：`cf_clearance` 绑定出口 IP，换 IP 后必然失效；真正的会话 Cookie 才决定登录态。
> 若历史运行已经把 `COOKIE_NAME`/`COOKIE_VALUE` 改成了 `cf_clearance`，请按上面步骤重新设置。

## 四、本次修复点

| # | 原问题 | 修复 |
|---|---|---|
| 1 | 把 `cf_clearance` 当成登录会话 Cookie 自动切换并注入 | 严格使用配置的 `COOKIE_NAME`；`cf_clearance`/`XSRF-TOKEN` 等列入黑名单，永不参与会话识别 |
| 2 | 用 `/api/client` 的 HTTP 200 判定「Cookie 有效」（SPA 外壳也是 200） | 改为「`/api/client` 返回登录态 JSON」+「概览页未被重定向到登录页」双重校验 |
| 3 | 会话过期直接 `exit 1`，账密回退不触发 | 检测到登录页重定向即自动走邮箱密码登录，登录成功后再进概览页续期 |
| 4 | 失败后仍回写 Cookie，覆盖有效 Secret | `app.py` 写 `session_state.json`，工作流仅在「续期成功」或「会话确认有效」时回写 |
| 5 | 续期按钮/提示语单一选择器，页面改版即失败 | 多文案（续期/Renew/Extend…）+ 多选择器 + XHR 状态 + toast 检测 + 二次确认，失败时输出页面诊断并截图 |
| 6 | Cloudflare 挑战未等待 | 统一 `wait_cloudflare()`，超时截 `cf_blocked.png` 并通知 |
| 7 | 登录页为 SPA 表单（Email / Password / Sign in），原地渲染不换 URL 时旧逻辑识别不到 | `page_looks_like_login()` 同时看 URL、可见密码框、Sign in 文案；按真实截图对齐选择器（`placeholder='Email'` / `'Password'` / `Sign in` 按钮），逐字键入兼容受控输入框，轮询等待离开登录页 |
| 8 | 登录页有 Cloudflare Turnstile（Verify you are human），未验证时 Sign in 按钮禁用，点击无效 | `handle_turnstile()` 等待自动通过 → 点击 iframe 内复选框/坐标点击 → 轮询 `cf-turnstile-response` token → 等按钮可用再提交；失败单独截图 `login_turnstile_failed.png` |
| 9 | `BROWSER_TZ` 与代理出口时区不一致（如配置为 Asia/Shanghai、出口在 RO） | 启动前经代理探测出口时区，不一致时自动改用出口时区并在日志告警；仍建议把 `BROWSER_TZ` 直接设为 `Europe/Bucharest` |
| 10 | v3 用 `frame.locator("input[type=checkbox]").click()` 点 Turnstile，5 次全部无效 | 改为真实鼠标坐标点击 iframe 左侧方框（先移动到目标、停顿、按下/抬起）；校验中不重复点击；失败刷新页面重试一次 |
| 11 | bundled chromium 易被 Turnstile 判为高风险环境 | 工作流安装真实 Google Chrome，`detect_chrome_channel()` 自动以 `channel=chrome` 启动（失败回退 chromium），移除多余自动化参数 |

## 五、本地自测

```bash
# 1) 代理配置生成（不依赖网络）
NODE_LINK='hysteria2://pass@1.2.3.4:16837?sni=example.com&insecure=1#RO-Test' \
  python scripts/build_proxy.py && cat config.json

# 2) 语法检查
python -m py_compile app.py scripts/build_proxy.py
```

## 六、部署

1. 用本包内容覆盖仓库 `wolaile168/meowlix-renew` 的对应文件并提交。
2. 按「二、需要配置的 Secrets」检查/重置 Secret（尤其 `COOKIE_NAME`、`COOKIE_VALUE`）。
3. 在 Actions 页面手动 `Run workflow` 跑一次：
   - 成功：日志出现 `✅ 续期成功`，artifact 里有 `renew_success.png`；
   - 失败：查看 artifact 里的 `*.png`、`session_state.json`、`sing-box.log`，日志会打印页面诊断（标题/URL/按钮列表）。

## 七、注意

- 定时表达式 `cron: "15 5 * * *"`（UTC 05:15 = 北京 13:15）为默认值，按实际到期时间调整。
- 浏览器 profile 缓存键为 `meowlix-pw-<run_id>` + 前缀恢复；若连续失败，可到 Actions → Caches 删除旧缓存后重跑。
- **节点 IP 决定 Turnstile 通过率**：优先选住宅/原生 IP、低欺诈值的节点（如 US Verizon 家宽 `141.149.51.82`，欺诈值 17%），
  避免被标记的机房 IP（如 `78.154.103.7`）。换节点后 `BROWSER_TZ` 可设为对应时区（美国东部 `America/New_York`），
  留空或不一致时脚本会自动跟随出口 IP 时区。
- 请只在自有账号上使用；站点改版后若按钮文案变化，在 `app.py` 的 `RENEW_TEXTS` 中补充即可。
