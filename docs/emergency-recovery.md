# 应急恢复与回退手册（Emergency Recovery & Rollback）

## 场景一：双旁路由同时离线（快速恢复全家直连上网）

当主旁路由（Ubuntu）与备旁路由（OpenWrt）同时断电或宕机时，VIP（如 `192.168.50.2`）无人持有。由于客户端的 **DHCP 默认网关** 与 **DHCP DNS** 均指向 `.2`，应急切回主路由（如 `192.168.50.1`）时必须**同时切换网关与 DNS**。

### 1. 单设备秒级应急
在手机或电脑的 Wi-Fi 设置中，将 IPv4 **网关** 与 **DNS** 同时临时手动改为你的主路由 IP（如 `192.168.50.1`），即可立刻恢复直连上网。

### 2. 全家 DHCP 统一切回主路由（同时改网关 + DNS）
登录主路由管理后台（或 SSH），将 DHCP 下发的默认网关与 DNS **同时**改回主路由自身 IP（以 Asuswrt-Merlin 为例）：

```sh
nvram set dhcp_gateway_x=192.168.50.1
nvram set dhcp_dns1_x=192.168.50.1
nvram commit
service restart_dnsmasq
```

- 验证：客户端重连 Wi-Fi（或等待 DHCP 续租）后，确认获取到的网关与 DNS 均为 `192.168.50.1`，且能正常解析并访问国内站点。
- **注意**：局域网内手动填写了静态 IP 的设备（NAS/服务器等）需单独修改其网关与 DNS。

### 3. 旁路由恢复后切回 VIP（先单设备验，再全屋切回网关 + DNS）
1. 待任意一台旁路由恢复运行后，先在单台测试设备上验证：
   - `ping 192.168.50.2` 连通；
   - `nslookup health.home.arpa 192.168.50.2` 返回 `192.168.50.2`；
   - 该单设备手动指向网关与 DNS = `192.168.50.2` 后国内直连与海外代理均正常。
2. 单设备验收通过后，再将主路由 DHCP **网关与 DNS 同时**恢复为 VIP：
   ```sh
   nvram set dhcp_gateway_x=192.168.50.2
   nvram set dhcp_dns1_x=192.168.50.2
   nvram commit
   service restart_dnsmasq
   ```
3. 提醒应急期间改为静态 `.1` 的设备切回 DHCP 或原静态配置。

---

## 场景二：停用双机 HA，回退到单 OpenWrt 旁路由

如需临时停用 Ubuntu 主旁路由，只保留 OpenWrt 独立作为旁路由运行：

1. **在 Ubuntu Master 停止 Keepalived**：
   ```bash
   sudo systemctl disable --now keepalived
   ```
   VIP 将在约 3 秒内自动释放并由 OpenWrt 接管。
2. **如需彻底取消 Keepalived，让 OpenWrt 静态持有原 VIP**：
   ```sh
   # 在 OpenWrt 上执行
   /etc/init.d/keepalived stop
   /etc/init.d/keepalived disable
   uci set network.lan.ipaddr='192.168.50.2'
   uci commit network
   ubus call network reload
   ```
3. **验证**：在局域网任意设备确认 `ping 192.168.50.2` 与 `nslookup health.home.arpa 192.168.50.2` 均正常。

---

## 场景三：按原路径备份的恢复位置

每次运行 `setup-*.sh --apply` 或 `sync_mihomo_config.sh --apply` 前，脚本均会自动将既有配置按原目录结构备份到权限 `0700` 的目录（不存在同名覆盖）：
- **Ubuntu Master**：`/root/router-backups/setup-<timestamp>/etc/...` 与 `/root/router-backups/sync-<timestamp>/`
- **OpenWrt Backup**：`/root/dsr-backups/setup-<timestamp>/etc/...` 与 `/root/dsr-backups/sync-<timestamp>/`
