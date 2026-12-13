# dual-siderouter

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Keepalived: Unicast VRRP](https://img.shields.io/badge/HA-Unicast%20VRRP-brightgreen.svg)](#架构总览)
[![Transparent Proxy: Mihomo + MosDNS](https://img.shields.io/badge/Stack-Mihomo%20%2B%20MosDNS%20v5-orange.svg)](#架构总览)

**家庭双机高可用旁路由自动化方案（Ubuntu 主旁路由 + OpenWrt 备旁路由）**：基于单播 Keepalived VIP、Mihomo（Clash Meta）、MosDNS v5、隔离式 `nftables` 与防脑裂先备后主滚动发布脚本，实现主旁路由宕机/维护时**秒级无感切换**，彻底告别单旁路由“一挂全家断网”。

> **English Overview**: `dual-siderouter` is a production-hardened, high-availability (HA) dual side-router stack for home networks. An **Ubuntu/Debian Master** (Mihomo + MosDNS v5 + boot-persistent scoped `nftables`) and an **OpenWrt Backup** (OpenClash + MosDNS) share a single floating VIP via **Unicast Keepalived VRRP**. Includes zero-public-IP millisecond health checks, Tailscale/macOS TUN compatibility, and a hardened **standby-first rolling config sync** script with strict `PyYAML` validation and verified automatic rollback.

---

## 核心特性与实战避坑亮点

- **单播 VRRP 防脑裂**：使用 `unicast_src_ip` / `unicast_peer`，双机均以 `state BACKUP` 启动 + 主机 `preempt_delay 30`（防冷启动抢占闪断），支持 `/24`、`/23`、`/16` 等任意 LAN 子网掩码自动派生。
- **零公网依赖的毫秒级本地探活**：角色在部署时固化进 `chk_side_router.sh`（`master` / `backup`），校验默认路由、主路由 L2 连通、本地 MosDNS `:53` 解析 `health.home.arpa -> VIP`、Mihomo `:9090` API、`ip_forward=1`，以及 Master 强校验 `nftables` 双表与 `:7892` 监听（`~60ms` 完成）。
- **TCP REDIRECT + UDP TPROXY 混合透明代理 + 开机持久化**：
  - 独立 `mihomo-nftables.service` 管理 `table ip mihomo_nat` 与 `table ip mihomo`（绝不 `flush ruleset`），重启不丢规则。
  - TCP 走 `redirect to :7892`，UDP 走 `tproxy to :7895`（内置 `socket transparent 1` 快速通道、`udp dport 53 return` 防止 mangle 截胡 LAN DNS、海外 `UDP/443` QUIC `reject`）。
  - 显式单臂 `snat to {{MASTER_IP}}` 消除不对称路由丢包。
- **Tailscale 精细放行**：可选 `ENABLE_TAILSCALE_BYPASS=true`，MosDNS v5 通过 `nftset` 将 `tailscale.com` / `tailscale.io` / `ts.net` 动态写入 24h `@tailscale_dyn_v4`（`mihomo_nat` 仅放行 `tcp/443`，`mihomo` 仅放行 `udp/3478`），并支持空 IP 列表安全渲染。
- **全流程防呆与滚动回滚**：一键部署脚本支持裸机首次初始化 `/etc/mihomo/config.yaml`（自动生成 32 位随机密钥，重跑时严格保留既有密钥）；`--apply` 自动拒绝默认占位密钥/UUID/示例域名；`sync_mihomo_config.sh` 严格先备后主、双文件同分区暂存与强验证回滚。

---

## 架构总览

```mermaid
flowchart LR
    LAN["LAN Clients<br/>(Gateway & DNS = VIP 192.168.50.2)"] --> VIP{"Keepalived Unicast VIP<br/>192.168.50.2 (VRID 52)"}

    VIP -- "Normal (Priority 150,<br/>preempt_delay 30s)" --> MASTER["Ubuntu Master (192.168.50.210)<br/>MosDNS v5 (:53)<br/>Mihomo (:7892 TCP / :7895 UDP)<br/>mihomo-nftables (mihomo_nat + mihomo)"]
    VIP -. "Failover ~6s<br/>(Priority 100)" .-> BACKUP["OpenWrt Backup (192.168.50.3)<br/>OpenClash + MosDNS<br/>Keepalived Unicast"]

    MASTER -- "Single-arm SNAT<br/>(src = .210)" --> GW["Main Router (192.168.50.1)<br/>DHCP -> VIP .2"]
    BACKUP --> GW
    GW --> WAN(("ISP / Internet"))
```

---

## 新手从零部署指南（5 步完整流程）

### 前置条件检查清单
1. **主路由（如 `192.168.50.1`）**：将 DHCP 地址池起始地址设为 `.10` 及以后（为 `.2`/`.3`/`.210` 等基础设施预留静态段）；暂先保持原网关，待单设备灰度验收后再统一切向 VIP。
2. **Ubuntu / Debian 主旁路由（如 `192.168.50.210`）**：
   - 已配置静态 IPv4，默认网关指向主路由 `192.168.50.1`。
   - 端口 `:53` 空闲（若开启了 `systemd-resolved`，脚本会在部署前检测并给出关闭 `DNSStubListener=no` 的一行命令）。
3. **OpenWrt 备旁路由（如 `192.168.50.3`）**：
   - 已手动设为独立静态 IP（如 `192.168.50.3`，**请勿与 VIP 冲突**），关闭 OpenWrt 自身 DHCP 服务。
   - 已安装并正常运行 OpenClash（`:9090` API 可访问）与 MosDNS/dnsmasq（本地 `:53` 解析 `health.home.arpa -> 192.168.50.2`）。
4. **本地控制机（macOS / Linux）**：已配置到双机的 SSH 免密登录（`ssh root@...`），并安装 `python3` 与 `PyYAML`（`pip install pyyaml`）。

### Step 1：克隆仓库并准备你的真实配置

```bash
git clone https://github.com/Learner-Lee/dual-siderouter.git
cd dual-siderouter
cp .env.example .env
cp configs/custom.example.yaml configs/custom.yaml
```

编辑 `.env` 与 `configs/custom.yaml`：
- 务必修改 `VRRP_AUTH_PASS`（不超过 8 位非空字符，不要留默认的 `dsrHA52x`）。
- 填写你自己的局域网段、双机静态 IP / 网卡名 / SSH 地址、`PROXY_DIRECT_IPS`（可留空），以及 `configs/custom.yaml` 中的真实代理节点信息。
- 若 Ubuntu 主机拉取 GitHub 资源较慢，可在 `.env` 中临时设置 `DOWNLOAD_PROXY="http://192.168.50.3:7890"`。

### Step 2：一键初始化 Ubuntu 主旁路由

```bash
./scripts/setup-master-ubuntu.sh --dry-run
./scripts/setup-master-ubuntu.sh --apply
```

脚本会自动完成：`:53` 端口冲突预检 -> 提前下载二进制与纯 IPv4 中国大陆 CIDR -> 按原路径完整备份 -> 初始化 `/etc/mihomo/config.yaml`（首次自动生成随机 API 密钥）并通过 `mihomo -t` 校验 -> `nft -c -f` 预检并启用开机持久化 `mihomo-nftables.service` -> 启动 MosDNS 与 Mihomo -> 确认 `chk_side_router.sh` 通过后再启用 Keepalived。

### Step 3：单设备灰度验收（Canary Test）

**先不要改动主路由全屋 DHCP！** 找一台手机或电脑，手动将 Wi-Fi 的 IPv4 网关与 DNS 临时指向 Ubuntu 主机（`${MASTER_IP}`，如 `192.168.50.210`）：
- 验证国内网站直连、海外网站代理、`nslookup health.home.arpa 192.168.50.210` 返回 `${VIP}`。
- 在 Ubuntu 上运行 `sudo /usr/local/bin/ha-status.sh` 确认所有服务 `active` 且健康检查 `PASS`。

### Step 4：让 OpenWrt 备旁路由加入 Keepalived HA

```bash
./scripts/setup-backup-openwrt.sh --dry-run
./scripts/setup-backup-openwrt.sh --apply
```

脚本会自动预检 OpenWrt 的接口 IP、OpenClash `:9090` 与本地 `:53`，备份原有配置，安装/配置单播 Keepalived 并确认健康检查通过后启动。

### Step 5：主路由统一切向 VIP & 后续配置滚动更新

- 在主路由将 **DHCP 默认网关** 与 **DHCP DNS** 均指向 `${VIP}`（如 `192.168.50.2`），客户端重连即可自动受 HA 保护。
- 之后每次修改 `configs/custom.yaml`（增删节点或分流规则），只需运行：
  ```bash
  ./scripts/sync_mihomo_config.sh --dry-run
  ./scripts/sync_mihomo_config.sh --apply
  ```
  脚本会自动探测当前谁持有 VIP，**先更新备机 -> 健检 -> 复核 VIP -> 再更新主机 -> 终检**，全程不断网。

---

## 本地离线自检

无需连接任何真实路由器即可验证脚本语法、模板渲染、参数校验、IPv4 CIDR 过滤、角色固化健检及 Mock-SSH 滚动/回滚逻辑：

```bash
./tests/test_offline.sh
```

---

## Web 控制台（可选模块）

项目内置轻量级、浅色极简风 Web 控制台 [`web/`](web/README.md)（FastAPI 单 Worker + React/Vite/Tailwind），支持：
- 三列实时拓扑总览（可选只读主路由 + Ubuntu 主 + OpenWrt 备）、一键双机逐项体检、脱敏只读日志抽屉与审计日志；
- **一键维护模式**（持久化维护哨兵 + Keepalived `init_fail` + 与 CLI 共享 `flock` 互斥锁），平滑将 VIP 交接给 OpenWrt 后安全维护 Ubuntu；
- 默认 `127.0.0.1:8088` + `tailscale serve` 零证书真 HTTPS，适配桌面浏览器与 iPhone Safari。详见 [web/README.md](web/README.md)。

---

## 文档索引

- [架构深度解析与数据流设计](docs/architecture.md)
- [双机同时离线应急恢复与单机回退手册](docs/emergency-recovery.md)

## License

[MIT License](LICENSE)
