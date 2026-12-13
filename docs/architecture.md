# 架构深度解析（Architecture Deep-Dive）

本文档说明 `dual-siderouter` 的核心设计取舍，以及在真实家庭网络环境下验证过的关键工程细节。

## 1. 单播 Keepalived + 双 `state BACKUP` + 自动派生掩码

- **避免组播脑裂**：家用交换机与网桥常开启 IGMP Snooping，组播 VRRP（`224.0.0.18`）容易被丢弃导致双主脑裂。采用 `unicast_src_ip` + `unicast_peer` 后，心跳以普通单播 IP 协议号 112 传输。
- **双机 `state BACKUP` + `preempt_delay`**：防止 Master 冷启动尚未就绪时立即抢占 VIP 形成黑洞；且 `lib/common.sh` 强制校验 `MASTER_PRIORITY - 60 < BACKUP_PRIORITY`，确保健康检查扣分（`weight -60`）后一定能触发切主。
- **子网掩码自动派生**：Keepalived 模板中的 `{{VIP}}/{{VIP_PREFIX}}` 由 `LAN_SUBNET` 自动派生，原生支持 `/24`、`/23`、`/16` 等任意私有网段。

## 2. 零公网依赖、角色固化的本地健康检查（`chk_side_router.sh`）

部署时将 `NODE_ROLE` 直接固化进脚本（`master` / `backup`），总耗时约 60ms，绝不因公网抖动误切 VIP：
1. `ip route show default | grep -Fq "via {{MAIN_ROUTER_IP}}"`：确保默认路由未丢失。
2. `ping -c 1 -W 1 {{MAIN_ROUTER_IP}}`：确保物理网口与主路由二三层连通。
3. 本地 `:53` 解析 `{{HEALTH_PROBE_DOMAIN}}` 返回 `{{VIP}}`：验证 MosDNS 存活。
4. `http://127.0.0.1:9090/version` 返回 `200` 或 `401`：验证 Mihomo / OpenClash 存活（默认 API 仅监听 `127.0.0.1:9090` 降低暴露面）。
5. `/proc/sys/net/ipv4/ip_forward == 1`。
6. **Master 强制项**：`nft list table ip mihomo_nat`、`nft list table ip mihomo` 与 `ss -lnt` `:7892` 监听必须全部存在，缺失即判定失败。

## 3. TCP `REDIRECT` + UDP `TPROXY` 混合透明代理与开机持久化

- **独立开机服务 `mihomo-nftables.service`**：依赖 `network-online.target` 与 `mihomo-tproxy-route.service`，启动顺序位于 `mosdns`/`mihomo`/`keepalived` 之前，开机自动加载 `/etc/nftables.d/mihomo.conf` 且绝不执行 `flush ruleset`。
- **TCP 用 `REDIRECT :7892`**：在 `table ip mihomo_nat` 的 `prerouting` 中限定 `iifname "{{MASTER_IFACE}}"`，避免误伤其他接口或破坏 macOS/Tailscale TUN。
- **UDP 用 `TPROXY :7895`**：在 `table ip mihomo` 的 `prerouting` 顶部放置 `socket transparent 1 meta mark set 0x1 accept` 与 `udp dport 53 return`（确保 LAN DNS 请求不被 mangle 截胡而正常到达 `mihomo_nat`），对海外 `UDP/443` QUIC 执行 `reject`，最终执行 `tproxy to :7895 accept`。
- **单臂显式 SNAT 与有限范围 TCPMSS 钳制**：`oifname "{{MASTER_IFACE}}" ip saddr {{LAN_SUBNET}} ip daddr != {{LAN_SUBNET}} snat to {{MASTER_IP}}`，确保出向源地址为底座 IP 而非浮动 VIP，杜绝不对称路由丢包；`table ip mihomo` 的 `forward` 链仅对单臂直通转发流（`iifname "{{MASTER_IFACE}}" oifname "{{MASTER_IFACE}}"`）执行 `tcp flags syn tcp option maxseg size set rt mtu`（注意：该规则仅覆盖直通转发流，不作用于被 Mihomo `REDIRECT` 终结或宿主机 `OUTPUT` 发起的连接，真正的 PPPoE 1492 MSS 钳制仍应在主路由 PPPoE 拨号侧完成，宿主机侧依赖 `tcp_mtu_probing=1`）。
- **低抖动连接与解析调优（含适用前提）**：
  - Mihomo 启用 `keep-alive-idle: 600` 与 `keep-alive-interval: 15`，保持上游活跃连接池，降低网页子资源等短连接尾延迟。
  - MosDNS v5 将 `local_hosts` 置于 `lazy_cache` 之前（确保本地探活域名永不被陈旧缓存），`lazy_cache_ttl: 86400`（24 小时乐观缓存），并将海外 `forward_remote` 设为 DoT（`tls://8.8.8.8` + `tls://1.1.1.1`，`enable_pipeline: false`）直走本地 `socks5: 127.0.0.1:7891`（前提：你的上游代理节点允许出向 `TCP/853`）。

## 4. Tailscale 兼容性设计

当 `ENABLE_TAILSCALE_BYPASS=true` 时：
1. 放行 `tailscale0` 接口与 Tailscale 防火墙标记 `0x80000/0xff0000`，`@reserved_v4` 包含 `100.64.0.0/10`。
2. MosDNS v5 解析 `tailscale.com` / `tailscale.io` / `ts.net` 后写入 24h 动态集合 `@tailscale_dyn_v4`。
3. 放行规则按协议端口精准收敛：`mihomo_nat` 仅对 `@tailscale_*_v4` 放行 `tcp dport 443`，`mihomo` 仅放行 `udp dport 3478`（STUN/DERP）。

## 5. 单源配置滚动同步与安全模型

- **源快照冻结**：`sync_mihomo_config.sh` 启动即复制 `SRC_YAML` 到临时快照，本地校验、SHA-256 与双端下发均读取同一份冻结字节。
- **严格校验与占位符拦截**：统一使用 `PyYAML` `UniqueKeyLoader` 拒绝重复键、`python3 -O` 下仍生效的显式校验、`{{VAR}}` 零未展开检查，以及 `--apply` 自动拦截默认占位密码/UUID/示例域名。
- **先备后主 + 原子暂存 + 强验证回滚**：严格区分 `HAS_VIP` / `NO_VIP` / `UNKNOWN`（分辨 `grep` 退出码 `1` 与 `>1`），先发备机 -> 复核 VIP -> 再发主机 -> 终检（异常报 `STATE_UNCERTAIN`），双端均同分区暂存并在失败时验证回滚重启与健检结果。
