# 架构深度解析（Architecture Deep-Dive）

本文档说明 `dual-siderouter` 的核心设计取舍，以及我们在真实家庭网络环境下踩坑并验证过的关键工程细节。

## 1. 为什么是“单播 Keepalived + 双 `state BACKUP`”？

- **避免组播脑裂**：家用路由器内置交换芯片与 Linux 网桥常开启 IGMP Snooping，组播 VRRP（`224.0.0.18`）容易被静默丢弃，导致主备互相收不到心跳而同时抢占 VIP（双主脑裂）。改用 `unicast_src_ip` + `unicast_peer` 后，VRRP 报文以普通单播 IP 协议号 112 传输，稳定性大幅提升。
- **双机 `state BACKUP` + `preempt_delay`**：如果 Master 设为 `state MASTER`，重启开机瞬间网络/Mihomo 尚未完全就绪便会立即抢占 VIP，造成短暂黑洞。双机均设为 `state BACKUP`，Master 优先级 `150` + `preempt_delay 30`，确保 Master 必须通过本地 `chk_side_router.sh` 且稳定 30 秒后才平滑接管 VIP。

## 2. 为什么健康检查必须“零公网依赖”？

如果 `chk_side_router.sh` 去 `curl` 公网站点或 `ping 1.1.1.1`，一旦宽带抖动或上游机场短暂波动，主备两台机器会同时判定自己不健康并疯狂交替降权（`weight -60`），引发 VIP 震荡。

本项目的 `chk_side_router.sh` 仅检查 4 项本地与局域网指标（总耗时 ~60ms）：
1. `ping -c 1 -W 1 ${MAIN_ROUTER_IP}`：验证本机物理网口与主路由二三层连通。
2. `dig @127.0.0.1 health.home.arpa A` 返回 `${VIP}`：验证 MosDNS `:53` 进程与规则链正常响应。
3. `curl http://127.0.0.1:9090/version` 返回 `200` 或 `401`：验证 Mihomo 核心存活。
4. `ip_forward == 1`、`nft list table ip mihomo_nat` 存在、`:7892` 处于 `LISTEN`：验证数据面透明代理规则未丢失。

## 3. 为什么采用 TCP `REDIRECT` + UDP `TPROXY` 混合模式？

- **独立 `nftables` 表**：`configs/nftables.conf.tmpl` 仅重建 `table ip mihomo_nat` 与 `table ip mihomo`，绝不执行 `flush ruleset`，避免清空 Tailscale、Docker 或 UFW 的防火墙规则。
- **TCP 用 `REDIRECT :7892`**：纯 `TPROXY` 在部分客户端开启 Tailscale / macOS TUN 或本机访问时更容易出现策略路由环路或 socket 异常；`REDIRECT` 配合 `ct direction reply return` 与 `meta skgid "mihomo" return` 在家庭场景下极其稳定。
- **UDP 用 `TPROXY :7895` + 海外 `UDP/443` QUIC Reject**：搭配 `mihomo-tproxy-route.service`（`fwmark 0x1 -> table 100`），正常代理 UDP 流量，同时对海外 QUIC `UDP/443` 主动 `reject`，促使浏览器/App 快速回退到更易代理的 TCP/443。
- **单臂显式 SNAT**：`oifname "${MASTER_IFACE}" ip saddr ${LAN_SUBNET} ip daddr != ${LAN_SUBNET} snat to ${MASTER_IP}`，保证去往主路由的出向流量源地址固定为 Master 底座 IP（而非浮动 VIP），彻底杜绝回程包绕过旁路由产生不对称路由。

## 4. Tailscale 兼容性设计

1. `iifname "tailscale0" return` 与 `meta mark & 0xff0000 == 0x80000 return`：直接放行 Tailscale 隧道与控制面标记流量。
2. `@reserved_v4` 包含 `100.64.0.0/10`（Tailscale CGNAT 网段）。
3. **动态集合 `@tailscale_dyn_v4`（`timeout 24h`）**：MosDNS v5 解析 `tailscale.com` / `tailscale.io` / `ts.net` 后，自动将解析出的 IPv4 地址写入 `ip mihomo_nat` 与 `ip mihomo` 的 `@tailscale_dyn_v4` 集合，同时保留静态 `@tailscale_lan_v4` 作为兜底。

## 5. 单源配置滚动同步的安全模型（`scripts/sync_mihomo_config.sh`）

- **本地严格校验**：使用 `PyYAML` 自定义 `UniqueKeyLoader` 拒绝重复键，校验 4 个共享段（`proxies` / `proxy-groups` / `rule-providers` / `rules`）完整保留且所有 `rule-providers` 路径已改写为 `/etc/mihomo/rule_provider/`（全部使用显式 `if ... raise SystemExit(...)`，在 `python3 -O` 下同样生效）。
- **防并发与严格 VIP 探测**：本地通过 `/tmp/sync-mihomo-config.lock` 防止并发 `--apply`；远端探测不再用 `ip | grep` 管道吞错，而是严格检查 `rc == 0` 且输出精确为 `HAS_VIP` / `NO_VIP`，任一节点失联、接口报错、双主或无主立即中止。
- **先备后主 + 原子暂存 + 强验证回滚**：
  - 始终先部署当前未持有 VIP 的备机，通过 `chk_side_router.sh` 验收后再复核 VIP 归属；若期间发生 VIP 漂移或备机失联，直接中止，**绝不触碰当前主机**。
  - Master 上使用 `PyYAML` `UniqueKeyLoader` 提取原有 `secret` 并以 `json.dumps` 安全回填再二次解析校验；双端均在同文件系统先暂存新文件、校验 SHA-256 后再原子 `mv`，失败时自动恢复备份、重启服务并复检 `chk_side_router.sh`，显式输出 `MASTER_ROLLBACK_OK`/`FAILED` 或 `BACKUP_ROLLBACK_OK`/`FAILED`。
  - 主机发布完成后执行一次只读 VIP 终检，若结果异常或发生非预期切换则输出 `STATE_UNCERTAIN` 并以非 0 退出。
