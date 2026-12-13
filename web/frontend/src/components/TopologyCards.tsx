import React from 'react';
import { Activity, FileText, RefreshCw, Router, Server, ShieldAlert } from 'lucide-react';
import type { MainRouterStatus, NodeStatus, PhysicalNodeId, RouterField } from '../types';

function fmt(val: number | string | null | undefined, suffix = ''): string {
  if (val === null || val === undefined || val === '') return '—';
  return `${val}${suffix}`;
}

function roleBadge(node: NodeStatus) {
  if (!node.reachable || node.stale || node.vip_held === null) {
    return <span className="px-2 py-0.5 rounded-full text-xs font-medium bg-slate-100 text-slate-600">UNKNOWN</span>;
  }
  if (node.vip_held) {
    return <span className="px-2 py-0.5 rounded-full text-xs font-medium bg-emerald-50 text-emerald-700 border border-emerald-200">MASTER · VIP</span>;
  }
  return <span className="px-2 py-0.5 rounded-full text-xs font-medium bg-slate-100 text-slate-700 border border-slate-200">BACKUP</span>;
}

function fieldPill(f: RouterField) {
  const styles: Record<RouterField['status'], string> = {
    ok: 'bg-emerald-50 text-emerald-700 border-emerald-200',
    unconfigured: 'bg-slate-100 text-slate-500 border-slate-200',
    unavailable: 'bg-amber-50 text-amber-700 border-amber-200',
    warn: 'bg-rose-50 text-rose-700 border-rose-200',
  };
  const labels: Record<RouterField['status'], string> = {
    ok: '正常',
    unconfigured: '未配置',
    unavailable: '不可用',
    warn: '告警',
  };
  return (
    <span className={`px-1.5 py-0.5 rounded text-[11px] font-medium border ${styles[f.status]}`}>
      {labels[f.status]}
    </span>
  );
}

interface TopologyProps {
  vip: string;
  mainRouter: MainRouterStatus;
  ubuntu: NodeStatus;
  openwrt: NodeStatus;
  writeDisabled: boolean;
  onOpenRestart: (node: PhysicalNodeId) => void;
  onOpenLogs: (node: PhysicalNodeId) => void;
}

const NodeCard: React.FC<{
  title: string;
  subtitle: string;
  node: NodeStatus;
  vip: string;
  writeDisabled: boolean;
  onOpenRestart: () => void;
  onOpenLogs: () => void;
}> = ({ title, subtitle, node, vip, writeDisabled, onOpenRestart, onOpenLogs }) => {
  const services = Object.entries(node.services || {});
  const groups = node.mihomo?.groups || [];
  const nodes = node.mihomo?.nodes || [];

  return (
    <div className="bg-white border border-slate-200 rounded-2xl shadow-sm p-5 flex flex-col justify-between gap-4">
      <div className="space-y-4">
        <div className="flex items-start justify-between gap-2">
          <div className="flex items-center gap-2.5">
            <div className="w-9 h-9 rounded-xl bg-slate-100 text-slate-700 flex items-center justify-center">
              <Server className="w-4 h-4" />
            </div>
            <div>
              <h2 className="text-sm font-semibold text-slate-900">{title}</h2>
              <p className="text-xs text-slate-500 font-mono tabular-nums">{subtitle}</p>
            </div>
          </div>
          {roleBadge(node)}
        </div>

        <div className="grid grid-cols-2 gap-2 text-xs">
          <div className="rounded-xl bg-slate-50 border border-slate-100 p-2.5">
            <div className="text-slate-500">VIP 归属</div>
            <div className="mt-0.5 font-mono tabular-nums font-medium text-slate-900">
              {node.vip_held === true ? vip : node.vip_held === false ? '未持有' : '—'}
            </div>
          </div>
          <div className="rounded-xl bg-slate-50 border border-slate-100 p-2.5">
            <div className="text-slate-500">真实健康</div>
            <div className="mt-0.5 font-medium">
              {node.healthy === true ? (
                <span className="text-emerald-700">PASS {node.health_ms != null ? `(${node.health_ms}ms)` : ''}</span>
              ) : node.healthy === false ? (
                <span className="text-rose-600">FAIL</span>
              ) : (
                <span className="text-slate-400">—</span>
              )}
            </div>
          </div>
          <div className="rounded-xl bg-slate-50 border border-slate-100 p-2.5">
            <div className="text-slate-500">连接数 / 网卡错误</div>
            <div className="mt-0.5 font-mono tabular-nums text-slate-900">
              {fmt(node.conntrack)} / {fmt(node.nic_errors)}
            </div>
          </div>
          <div className="rounded-xl bg-slate-50 border border-slate-100 p-2.5">
            <div className="text-slate-500">采样延迟</div>
            <div className="mt-0.5 font-mono tabular-nums text-slate-900">
              {node.age_seconds != null ? `${node.age_seconds}s 前` : '—'}
            </div>
          </div>
        </div>

        {services.length > 0 && (
          <div>
            <div className="text-[11px] font-medium text-slate-500 mb-1.5">核心服务</div>
            <div className="flex flex-wrap gap-1.5">
              {services.map(([k, v]) => (
                <span
                  key={k}
                  className={`px-2 py-0.5 rounded-lg text-[11px] font-mono border ${
                    v === 'active'
                      ? 'bg-emerald-50 text-emerald-700 border-emerald-200'
                      : 'bg-rose-50 text-rose-700 border-rose-200'
                  }`}
                >
                  {k}: {v}
                </span>
              ))}
            </div>
          </div>
        )}

        <div>
          <div className="text-[11px] font-medium text-slate-500 mb-1.5">Mihomo 动态策略与节点</div>
          {node.mihomo ? (
            <div className="space-y-1.5 text-xs">
              {groups.slice(0, 4).map((g) => (
                <div key={g.name} className="flex items-center justify-between bg-slate-50 rounded-lg px-2.5 py-1.5">
                  <span className="text-slate-600 truncate">{g.name}</span>
                  <span className="font-mono text-slate-900 font-medium truncate ml-2">{g.now || '—'}</span>
                </div>
              ))}
              {nodes.length > 0 && (
                <div className="flex flex-wrap gap-1.5 pt-1">
                  {nodes.slice(0, 6).map((n) => (
                    <span
                      key={n.name}
                      className={`px-2 py-0.5 rounded-lg text-[11px] font-mono tabular-nums border ${
                        n.alive ? 'bg-white text-slate-700 border-slate-200' : 'bg-rose-50 text-rose-700 border-rose-200'
                      }`}
                    >
                      {n.name}: {n.delay_ms != null ? `${n.delay_ms}ms` : '—'}
                    </span>
                  ))}
                </div>
              )}
              <div className="flex items-center justify-between text-[11px] text-slate-500 pt-1 font-mono tabular-nums">
                <span>AliDNS 误进代理: {fmt(node.mihomo.alidns_in_mihomo_conns)}</span>
                <span>Tailscale 动态集: {fmt(node.mihomo.tailscale_dyn_v4_count)}</span>
              </div>
            </div>
          ) : (
            <div className="text-xs text-slate-400 font-mono">—</div>
          )}
        </div>

        {node.error && (
          <div className="rounded-xl border border-rose-200 bg-rose-50 px-3 py-2 text-xs text-rose-700 break-all">
            {node.error}
          </div>
        )}
      </div>

      <div className="flex items-center gap-2 pt-2 border-t border-slate-100">
        <button
          type="button"
          onClick={onOpenRestart}
          disabled={writeDisabled}
          className="flex-1 inline-flex items-center justify-center gap-1.5 rounded-xl border border-slate-200 bg-white hover:bg-slate-50 disabled:opacity-40 px-3 py-2 text-xs font-medium text-slate-700"
        >
          <RefreshCw className="w-3.5 h-3.5" />
          重启服务
        </button>
        <button
          type="button"
          onClick={onOpenLogs}
          className="flex-1 inline-flex items-center justify-center gap-1.5 rounded-xl border border-slate-200 bg-white hover:bg-slate-50 px-3 py-2 text-xs font-medium text-slate-700"
        >
          <FileText className="w-3.5 h-3.5" />
          只读日志
        </button>
      </div>
    </div>
  );
};

export const TopologyCards: React.FC<TopologyProps> = ({
  vip,
  mainRouter,
  ubuntu,
  openwrt,
  writeDisabled,
  onOpenRestart,
  onOpenLogs,
}) => {
  const f = mainRouter.fields;
  const dhcpVal = f.dhcp.value as { gateway?: string | null; dns?: string | null } | null;

  return (
    <div className="grid grid-cols-1 lg:grid-cols-3 gap-4">
      {/* Main Router Card */}
      <div className="bg-white border border-slate-200 rounded-2xl shadow-sm p-5 flex flex-col justify-between gap-4">
        <div className="space-y-4">
          <div className="flex items-start justify-between gap-2">
            <div className="flex items-center gap-2.5">
              <div className="w-9 h-9 rounded-xl bg-slate-100 text-slate-700 flex items-center justify-center">
                <Router className="w-4 h-4" />
              </div>
              <div>
                <h2 className="text-sm font-semibold text-slate-900">主路由（只读观测）</h2>
                <p className="text-xs text-slate-500 font-mono">
                  adapter: {mainRouter.adapter}
                </p>
              </div>
            </div>
            <span className="px-2 py-0.5 rounded-full text-xs font-medium bg-slate-100 text-slate-600">
              {mainRouter.configured ? '已启用' : '未启用'}
            </span>
          </div>

          {!mainRouter.configured ? (
            <div className="rounded-xl bg-slate-50 border border-slate-100 p-3.5 text-xs text-slate-500 leading-relaxed">
              当前主路由适配器为 <span className="font-mono text-slate-700">none</span>。主路由观测与 HA 集群健康完全解耦，可在 <span className="font-mono">web.env</span> 中按需开启 <span className="font-mono">asuswrt-merlin</span> 只读适配器。
            </div>
          ) : (
            <div className="space-y-2 text-xs">
              {!mainRouter.strict_forced_cmd && (
                <div className="rounded-xl border border-amber-200 bg-amber-50 p-2.5 text-amber-800 flex items-start gap-2">
                  <ShieldAlert className="w-4 h-4 shrink-0 mt-0.5" />
                  <span>未启用远端 Dropbear 强制只读命令（当前仅由后端只读约束）。</span>
                </div>
              )}

              <div className="flex items-center justify-between rounded-xl bg-slate-50 p-2.5">
                <span className="text-slate-500">LAN DNS 上游</span>
                <div className="flex items-center gap-2 font-mono tabular-nums">
                  <span className="text-slate-900">{fmt(f.lan_dns_upstream.value as string | null)}</span>
                  {fieldPill(f.lan_dns_upstream)}
                </div>
              </div>

              <div className="flex items-center justify-between rounded-xl bg-slate-50 p-2.5">
                <span className="text-slate-500">VIP ARP 交叉核验</span>
                <div className="flex items-center gap-2 font-mono tabular-nums">
                  <span className="text-slate-900">{fmt(f.vip_arp.value as string | null)}</span>
                  {fieldPill(f.vip_arp)}
                </div>
              </div>

              <div className="flex items-center justify-between rounded-xl bg-slate-50 p-2.5">
                <span className="text-slate-500">DHCP 网关 / DNS</span>
                <div className="flex items-center gap-2 font-mono tabular-nums">
                  <span className="text-slate-900">
                    {dhcpVal ? `${fmt(dhcpVal.gateway)} / ${fmt(dhcpVal.dns)}` : '—'}
                  </span>
                  {fieldPill(f.dhcp)}
                </div>
              </div>

              <div className="flex items-center justify-between rounded-xl bg-slate-50 p-2.5">
                <span className="text-slate-500">在线设备（租约统计）</span>
                <div className="flex items-center gap-2 font-mono tabular-nums">
                  <span className="text-slate-900">{fmt(f.lan_clients.value as number | null)}</span>
                  {fieldPill(f.lan_clients)}
                </div>
              </div>

              <div className="flex items-center justify-between rounded-xl bg-slate-50 p-2.5">
                <div className="flex items-center gap-1 text-slate-500">
                  <Activity className="w-3.5 h-3.5" />
                  <span>WAN 延迟</span>
                  <span className="text-[10px] text-slate-400">（仅展示·不参与选举）</span>
                </div>
                <div className="flex items-center gap-2 font-mono tabular-nums">
                  <span className="text-slate-900">{fmt(f.wan_probe.value as string | null)}</span>
                  {fieldPill(f.wan_probe)}
                </div>
              </div>
            </div>
          )}
        </div>

        <div className="text-[11px] text-slate-400 pt-2 border-t border-slate-100">
          主路由信息仅供观测，故障不影响 VIP 选举与维护切换。
        </div>
      </div>

      {/* Ubuntu Node Card */}
      <NodeCard
        title="Ubuntu 物理节点"
        subtitle="node: ubuntu"
        node={ubuntu}
        vip={vip}
        writeDisabled={writeDisabled}
        onOpenRestart={() => onOpenRestart('ubuntu')}
        onOpenLogs={() => onOpenLogs('ubuntu')}
      />

      {/* OpenWrt Node Card */}
      <NodeCard
        title="OpenWrt 物理节点"
        subtitle="node: openwrt"
        node={openwrt}
        vip={vip}
        writeDisabled={writeDisabled}
        onOpenRestart={() => onOpenRestart('openwrt')}
        onOpenLogs={() => onOpenLogs('openwrt')}
      />
    </div>
  );
};
