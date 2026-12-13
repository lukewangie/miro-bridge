# Miro Bridge

两台电脑之间的**端到端加密（Fernet AES-128-CBC + HMAC-SHA256 + SHA-256 校验）**文件互传工具：
- **Mac 端**：后台守护进程 + 本地 Web UI（自动轮询 Miro 画板解密落地；发送文件时直接生成单个加密 `.md` 下载，可拖入 Milanote 等任意网盘/笔记工具）。
- **另一端（Windows / 任意浏览器）**：只需打开单文件离线网页 `webapp/index.html`（零 Python、零网络请求、零 API Token），输入同一个 4 位以上密码即可加解密。
- **4 位校验码**：两边输入密码后都会显示相同的 4 位校验码（如 `E343`），确认一致即可 100% 互通。

---

## Mac 端部署（3 步）

### 1. 准备 Miro Token 与 Board ID
在 [Miro Developers](https://miro.com/app/settings/user-profile/apps) 创建一个 App 获取 `MIRO_TOKEN`（需要 `boards:read` 和 `boards:write` 权限），并从你的 Miro 画板 URL 中复制 `MIRO_BOARD_ID`（`/app/board/<BOARD_ID>/`）。

写入 `~/.miro-bridge/bridge.env`（权限 `600`）：
```bash
mkdir -p ~/.miro-bridge && chmod 700 ~/.miro-bridge
cat <<'EOF' > ~/.miro-bridge/bridge.env
MIRO_TOKEN=你的_MIRO_TOKEN
MIRO_BOARD_ID=你的_BOARD_ID
EOF
chmod 600 ~/.miro-bridge/bridge.env
```

### 2. 一键安装并启动后台服务
```bash
git clone https://github.com/lukewangie/miro-bridge.git
cd miro-bridge
bash bin/deploy.sh
```
脚本会自动创建 `.venv`、安装 `cryptography` 并注册 macOS LaunchAgent（`com.miro-bridge.watch`）。
- 如果本机登录了 Tailscale，会自动开启 HTTPS 面板（`https://<tailscale-host>:8458/`）。
- 本地访问地址会在 `~/Library/Logs/miro-bridge/watch.log` 最后一行打印（带一次性 `#t=...` token）。

### 3. 设置加密密码
打开 Mac Web UI，在顶部 **「加密密码」** 输入任意 **4 位以上** 密码并保存，记住右侧显示的 **4 位校验码**。

---

## 另一端（远程电脑）使用

1. 把仓库里的 `webapp/index.html` 复制到另一台电脑，直接用 Chrome / Edge 双击打开（`file://` 离线运行）。
2. 在顶部输入**相同的密码**，确认右侧显示 `✅ 校验码: XXXX` 且与 Mac 端一致。
3. **发给 Mac**：在 `Send → Miro (Encode)` 拖入文件，复制生成的块粘贴到 Miro 画板（Mac 端每 15 秒自动拉取解密到 `~/.miro-bridge/inbox/`）。
4. **接收 Mac 文件**：在 Mac Web UI 拖入文件会直接下载一个加密 `.md` 文件（可上传到 Milanote 等）；在 `Receive ← Miro / .md (Decode)` 直接拖入该 `.md` 文件或粘贴 Miro 文本即可解密下载。

---

## 可选：Outlook → Apple Calendar 自动同步
1. 在 Windows 端用 `tools/export_calendar.ps1` 导出 `calendar_export_YYYYMMDD.json` 并通过本工具加密传给 Mac。
2. 部署 Mac 端时传入目标日历名称即可自动编译 Swift EventKit 助手并开启同步：
   ```bash
   CALENDAR_NAME="你的Apple日历名" bash bin/deploy.sh
   ```
