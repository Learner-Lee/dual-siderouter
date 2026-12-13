# dual-siderouter Web Control Plane (`web/`)

轻量、浅色洁白极简风的家庭双机旁路由 Web 控制台（FastAPI 单 Worker + React/Vite/Tailwind + 非 root 最小权限模型 + 跨进程 `flock` 协同）。

## 核心架构与安全特性
- **零证书真 HTTPS（推荐，iPhone Safari 零告警）**：默认仅绑定 `127.0.0.1:8088`（`--no-proxy-headers`），通过 `tailscale serve --bg 8088` 暴露给 Mac / iPhone Safari，自动启用 `Cookie Secure=true`、`HttpOnly`、`SameSite=Strict`。
- **最小权限隔离**：Web 进程以非 root 用户 `dsr-web` 运行，通过精确 `sudoers` 白名单调用 `/usr/local/bin/dsr-web-helper`（Mihomo 密钥不离开 root helper）；维护哨兵位于独立目录 `/var/lib/dual-siderouter/sentinel/maintenance`（`root:root 0755`）；与 CLI `sync_mihomo_config.sh` 共享宿主机固定 inode 的内核 `flock` 文件（`/var/lib/dual-siderouter/locks/cluster-op.lock`，`root:dsr-web 0660`）。
- **维护模式 7+1 状态机**：基于持久化维护哨兵 + `chk_keepalived_master.sh` + Keepalived `init_fail`，支持平滑交接至 OpenWrt 维护 Ubuntu、退出维护前强验 Ubuntu 真实健康、超时保留哨兵告警及服务重启后 `reconciled_unknown` 对账保护。
- **可选主路由只读适配器**：默认 `MAIN_ROUTER_ADAPTER=none`（与 HA 集群健康完全解耦），可选启用 `asuswrt-merlin` 配合 Dropbear `command="/jffs/scripts/dsr-merlin-ro.sh"` 严格只读观测。

---

## 端到端部署指南（Ubuntu Master）

### 1. 前置检查
先确保 Ubuntu 主旁路由已通过最新版 `./scripts/setup-master-ubuntu.sh --apply` 升级（`/etc/keepalived/keepalived.conf` 需包含 `chk_keepalived_master.sh` 与 `init_fail`），且宿主机已安装 `python3-venv`、`sudo`、`logrotate`。

### 2. 预览与安装
```bash
# 离线预览
./web/deploy/setup-web-ubuntu.sh --dry-run

# 使用本地构建产物安装（或省略 --local-dist 从 GitHub Release 拉取并校验 64 位 SHA-256）
./web/deploy/setup-web-ubuntu.sh --apply --local-dist ./web/frontend/dist
```
首次安装若 `/etc/dual-siderouter/web.env` 仍含占位密码，脚本会明确输出 `WEB_SETUP_NEEDS_CONFIG` 并暂停启动服务。

### 3. 交互式生成密码哈希（无命令行明文留痕）并配置 Origin
在 Ubuntu Master 上执行交互式 `getpass` 命令生成 `scrypt` 哈希，并写入 `/etc/dual-siderouter/web.env`（`root:dsr-web 0640`）：
```bash
python3 -c 'import getpass, secrets, hashlib, base64; p = getpass.getpass("New Web Password: ").encode(); s = secrets.token_bytes(16); dk = hashlib.scrypt(p, salt=s, n=16384, r=8, p=1, dklen=32); print(f"scrypt$16384$8$1${base64.b64encode(s).decode()}${base64.b64encode(dk).decode()}")'
```
在 `/etc/dual-siderouter/web.env` 中填写 `WEB_PASSWORD_HASH` 与 `WEB_ALLOWED_ORIGINS="https://<your-node>.<tailnet>.ts.net"`，然后启动并启用 Tailscale Serve：
```bash
sudo systemctl enable --now dsr-web
sudo tailscale serve --bg 8088
```

### 4. 部署并绑定 OpenWrt / Merlin 强制命令 SSH 密钥
安装脚本已将渲染好的远端 Agent 导出至 `/opt/dual-siderouter-web/agents/`，并在 `/etc/dual-siderouter/keys/backup_ed25519` 自动生成了专用密钥：
- **OpenWrt 备机**：将 `/opt/dual-siderouter-web/agents/dsr-backup-agent.sh` 复制到 OpenWrt `/usr/local/bin/dsr-backup-agent.sh`（`chmod 755`），把 `backup_ed25519.pub` 写入 `/etc/dropbear/authorized_keys` 并加前缀：
  ```text
  command="/usr/local/bin/dsr-backup-agent.sh",no-port-forwarding,no-agent-forwarding,no-X11-forwarding,no-pty ssh-ed25519 AAAA...
  ```
- **固定主机指纹**：在 Ubuntu 上执行 `ssh-keyscan -t ed25519 <BACKUP_IP> | sudo tee -a /etc/dual-siderouter/keys/known_hosts`（`root:dsr-web 0644`）。
- **Asuswrt-Merlin 主路由（可选）**：复制 `/opt/dual-siderouter-web/agents/dsr-merlin-ro.sh` 至 `/jffs/scripts/dsr-merlin-ro.sh`，绑定专用 `router_ed25519.pub` 的 `command="/jffs/scripts/dsr-merlin-ro.sh",...`。

### 5. 原子升级与一键回滚
前端版本先解压至临时目录并完成全量安全校验后才写入 `.verified` 标记并原子切换 `/opt/dual-siderouter-web/current`。如需秒级回退上一版已验证前端：
```bash
./web/deploy/setup-web-ubuntu.sh --rollback
```

---

## 本地开发与离线测试
```bash
# 后端与部署校验单元测试（100% 离线）
PYTHONPATH=web/backend .venv/bin/pytest -v web/backend/tests

# 前端类型检查、安全逻辑单测与生产构建
cd web/frontend && npm ci && npm run typecheck && node --test src/safety.test.mjs && npm run build
```
