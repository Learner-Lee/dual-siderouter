# dual-siderouter Web Control Plane (`web/`)

轻量、浅色洁白极简风的家庭双机旁路由 Web 控制台（FastAPI 单 Worker + React/Vite/Tailwind + 非 root 最小权限模型 + 跨进程 `flock` 协同）。

## 核心架构与安全特性
- **零证书真 HTTPS（推荐，iPhone Safari 零告警）**：默认仅绑定 `127.0.0.1:8088`，通过 `tailscale serve --bg 8088` 暴露给 Mac / iPhone Safari，自动启用 `Cookie Secure=true`、`HttpOnly`、`SameSite=Strict`。
- **最小权限隔离**：Web 进程以非 root 用户 `dsr-web` 运行，通过精确 `sudoers` 白名单调用 `/usr/local/bin/dsr-web-helper`（Mihomo 密钥不离开 root helper）；与 CLI `sync_mihomo_config.sh` 共享宿主机同一内核 `flock` 文件（`/var/lib/dual-siderouter/locks/cluster-op.lock`，固定 inode）。
- **维护模式 7+1 状态机**：基于持久化维护哨兵 `/var/lib/dual-siderouter/maintenance` + `chk_keepalived_master.sh` + Keepalived `init_fail`，支持平滑交接至 OpenWrt 维护 Ubuntu、超时保留哨兵告警、紧急接管识别及服务重启后 `reconciled_unknown` 对账保护。
- **可选主路由只读适配器**：默认 `MAIN_ROUTER_ADAPTER=none`（与 HA 集群健康完全解耦），可选启用 `asuswrt-merlin` 配合 Dropbear `command="/jffs/scripts/dsr-merlin-ro.sh"` 严格只读观测。

---

## 快速部署（Ubuntu Master）

### 1. 预览与安装
```bash
# 离线预览
./web/deploy/setup-web-ubuntu.sh --dry-run

# 使用本地构建产物安装（或省略 --local-dist 从 GitHub Release 拉取并校验 SHA-256）
./web/deploy/setup-web-ubuntu.sh --apply --local-dist ./web/frontend/dist
```

### 2. 配置密码哈希与受信任 Origin
在 Ubuntu Master 上生成 `scrypt` 哈希并写入 `/etc/dual-siderouter/web.env`（`root:dsr-web 0640`）：
```bash
python3 -c 'import secrets, hashlib, base64; s=secrets.token_bytes(16); dk=hashlib.scrypt(b"YOUR_STRONG_PWD", salt=s, n=16384, r=8, p=1, dklen=32); print(f"scrypt$16384$8$1${base64.b64encode(s).decode()}${base64.b64encode(dk).decode()}")'
```
设置 `WEB_PASSWORD_HASH` 与 `WEB_ALLOWED_ORIGINS="https://<your-node>.<tailnet>.ts.net"` 后启动：
```bash
sudo systemctl restart dsr-web
sudo tailscale serve --bg 8088
```

### 3. 绑定 OpenWrt / Merlin 强制命令 SSH 密钥
- **OpenWrt 备机**：将 `/etc/dual-siderouter/keys/backup_ed25519.pub` 写入 `/etc/dropbear/authorized_keys`，并加前缀：
  ```text
  command="/usr/local/bin/dsr-backup-agent.sh",no-port-forwarding,no-agent-forwarding,no-X11-forwarding,no-pty ssh-ed25519 AAAA...
  ```
- **Asuswrt-Merlin 主路由（可选）**：部署 `/jffs/scripts/dsr-merlin-ro.sh`，并给 `router_ed25519.pub` 绑定：
  ```text
  command="/jffs/scripts/dsr-merlin-ro.sh",no-port-forwarding,no-agent-forwarding,no-X11-forwarding,no-pty ssh-ed25519 AAAA...
  ```

### 4. 升级与一键回滚
前端版本解压至 `/opt/dual-siderouter-web/releases/<version>` 并原子切换 `current` 软链（保留 `web.env`、密钥与维护哨兵）。如需秒级回退上一版前端：
```bash
./web/deploy/setup-web-ubuntu.sh --rollback
```

---

## 本地开发与离线测试
```bash
# 后端单元测试（100% 离线，含独立进程 flock 竞争、安全层与发布包安全校验）
PYTHONPATH=web/backend .venv/bin/pytest -v web/backend/tests

# 前端类型检查与生产构建
cd web/frontend && npm install && npm run typecheck && npm run build
```
