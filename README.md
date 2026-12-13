# dual-siderouter

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Keepalived: Unicast VRRP](https://img.shields.io/badge/HA-Unicast%20VRRP-brightgreen.svg)](#架构总览)
[![Transparent Proxy: Mihomo + MosDNS](https://img.shields.io/badge/Stack-Mihomo%20%2B%20MosDNS%20v5-orange.svg)](#架构总览)

**家庭双机高可用旁路由自动化方案（Ubuntu 主旁路由 + OpenWrt 备旁路由）**：基于单播 Keepalived VIP、Mihomo（Clash Meta）、MosDNS v5、隔离式 `nftables` 与防脑裂先备后主滚动发布脚本，实现主旁路由宕机/维护时**秒级无感切换**，彻底告别单旁路由“一挂全家断网”。

> **English Overview**: `dual-siderouter` is a production-hardened, high-availability (HA) dual side-router stack for home networks. An **Ubuntu/Debian Master** (Mihomo + MosDNS v5 + scoped `nftables`) and an **OpenWrt Backup** (OpenClash + MosDNS) share a single floating VIP via **Unicast Keepalived VRRP**. Includes zero-public-IP millisecond health checks, Tailscale/macOS TUN compatibility, and a hardened **BACKUP-first rolling config sync** script with strict `PyYAML` validation and verified automatic rollback.

---

## 核心特性与实战避坑亮点

- **单播 VRRP 防脑裂**：放弃易受家用交换机/网桥 IGMP Snooping 干扰的组播 VRRP，采用 `unicast_src_ip` / `unicast_peer`，且双机均以 `state BACKUP` 启动 + 主机 `preempt_delay 30`（防冷启动抢占闪断）。
- **零公网依赖的毫秒级本地探活**：`chk_side_router.sh` 仅探测主路由 L2/L3 网关、本地 MosDNS `:53` 解析 `health.home.arpa -> VIP`、本地 Mihomo `:9090` API 与数据面转发状态（`~60ms` 完成），杜绝因公网抖动误触发 VIP 漂移。
- **TCP REDIRECT + UDP TPROXY 混合透明代理**：
  - 独立管理 `table ip mihomo_nat` 与 `table ip mihomo`（绝不 `flush ruleset`，与 Tailscale / Docker / UFW 和平共处）。
  - TCP 走 `redirect to :7892`（避免 TPROXY 导致 macOS/Tailscale TUN 异常），UDP 走 `tproxy to :7895`（并对海外 `UDP/443` QUIC 做 `reject` 促使浏览器回退 TCP/443）。
  - 显式单臂 `snat to ${MASTER_IP}`（强制使用底座 IP 而非 VIP），消除单臂旁路由不对称路由丢包。
- **Tailscale 动态直连集合**：MosDNS v5 通过 `nftset` 自动将 `tailscale.com` / `tailscale.io` / `ts.net` 解析结果写入 24 小时动态集合 `@tailscale_dyn_v4`（静态 `@tailscale_lan_v4` 兜底），叠加 `meta mark & 0xff0000 == 0x80000` 放行，确保组网与 DERP 零干扰。
- **单源配置 + 防脑裂滚动发布**：`scripts/sync_mihomo_config.sh` 从同一份 `configs/custom.yaml` 自动生成双端配置，`--apply` 时先严格探测双机实时 VIP 归属，**先发当前 BACKUP -> 健检 -> 复核 VIP -> 再发当前 MASTER -> 终检**，任意环节异常自动回滚并显式回报 `ROLLBACK_OK` / `ROLLBACK_FAILED`。

---

## 架构总览

```mermaid
flowchart LR
    LAN["LAN Clients<br/>(Gateway & DNS = VIP 192.168.50.2)"] --> VIP{"Keepalived Unicast VIP<br/>192.168.50.2 (VRID 52)"}

    VIP -- "Normal (Priority 150,<br/>preempt_delay 30s)" --> MASTER["Ubuntu Master (192.168.50.210)<br/>MosDNS v5 (:53)<br/>Mihomo (:7892 TCP / :7895 UDP)<br/>nftables (mihomo_nat + mihomo)"]
    VIP -. "Failover ~6s<br/>(Priority 100)" .-> BACKUP["OpenWrt Backup (192.168.50.3)<br/>OpenClash + MosDNS<br/>Keepalived Unicast"]

    MASTER -- "Single-arm SNAT<br/>(src = .210)" --> GW["Main Router (192.168.50.1)<br/>DHCP -> VIP .2<br/>IPv6 Disabled"]
    BACKUP --> GW
    GW --> WAN(("ISP / Internet"))
```

---

## 4 步快速上手（Quick Start）

> 前置条件：局域网已有一台主路由（如 Asuswrt-Merlin / OpenWrt / 爱快，IP 例如 `192.168.50.1`），以及一台 Ubuntu/Debian 宿主机（主旁路由）和一台 OpenWrt 设备（备旁路由），本地控制机已配置到双机的 SSH 免密登录并安装 `python3` 与 `PyYAML`（`pip install pyyaml`）。

```bash
# 1. 克隆仓库并准备本地配置（.env 与 configs/custom.yaml 已被 .gitignore 忽略）
git clone https://github.com/Learner-Lee/dual-siderouter.git
cd dual-siderouter
cp .env.example .env && cp configs/custom.example.yaml configs/custom.yaml
# 按你的局域网网段、SSH 地址与代理节点信息编辑 .env 和 configs/custom.yaml

# 2. 部署 Ubuntu 主旁路由（默认 --dry-run 预览，确认无误后加 --apply）
./scripts/setup-master-ubuntu.sh --dry-run
./scripts/setup-master-ubuntu.sh --apply

# 3. 部署 OpenWrt 备旁路由（默认 --dry-run 预览，确认无误后加 --apply）
./scripts/setup-backup-openwrt.sh --dry-run
./scripts/setup-backup-openwrt.sh --apply

# 4. 单源滚动下发 Mihomo 配置（自动探测 VIP：先发 BACKUP，验收后再发 MASTER）
./scripts/sync_mihomo_config.sh --dry-run
./scripts/sync_mihomo_config.sh --apply
```

完成后，将主路由的 DHCP 默认网关与 DNS 指向 `${VIP}`（如 `192.168.50.2`），并建议将 DHCP 地址池起始地址设为 `.10` 及以后以预留静态基础设施段。

---

## 本地离线自检

无需连接任何真实路由器即可验证所有脚本语法、模板渲染、`PyYAML` 严格解析与 Mock-SSH 滚动编排逻辑：

```bash
./tests/test_offline.sh
```

---

## 文档索引

- [架构深度解析与数据流设计](docs/architecture.md)
- [双机同时离线应急恢复与单机回退手册](docs/emergency-recovery.md)

## License

[MIT License](LICENSE)
