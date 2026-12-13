import React, { useCallback, useEffect, useRef, useState } from 'react';
import {
  Activity,
  AlertTriangle,
  LogOut,
  RefreshCw,
  ShieldCheck,
  Wrench,
} from 'lucide-react';
import { api, ApiError, setCsrfToken } from './api';
import { LoginView } from './components/LoginView';
import { HealthCheckModal, LogDrawer, RestartModal } from './components/ModalsAndDrawers';
import { TopologyCards } from './components/TopologyCards';
import { computeUiSafety, getMaintenanceHeaderLabel } from './safety';
import type {
  ClusterState,
  ClusterStatusResponse,
  EventsResponse,
  HealthCheckResponse,
  OperationRecord,
  PhysicalNodeId,
} from './types';

const STATE_META: Record<ClusterState, { label: string; cls: string }> = {
  normal: { label: '正常 · VIP 在 Ubuntu', cls: 'bg-emerald-50 text-emerald-700 border-emerald-200' },
  failover: { label: '备机承载 · VIP 在 OpenWrt', cls: 'bg-amber-50 text-amber-800 border-amber-200' },
  entering_maintenance: { label: '正在切入维护模式…', cls: 'bg-amber-50 text-amber-800 border-amber-200' },
  maintenance_active: { label: '维护模式 · 已安全切至 OpenWrt', cls: 'bg-amber-50 text-amber-800 border-amber-200' },
  maintenance_unverified: { label: '维护交接未确认 · 切勿下线 Ubuntu', cls: 'bg-rose-50 text-rose-700 border-rose-200' },
  maintenance_emergency_takeover: { label: '备机故障 · Ubuntu 维护期紧急接管', cls: 'bg-rose-50 text-rose-700 border-rose-200' },
  recovering: { label: '正在平滑回切 VIP 至 Ubuntu…', cls: 'bg-sky-50 text-sky-700 border-sky-200' },
  recovery_unverified: { label: '回切未确认 · 请核查 Keepalived', cls: 'bg-amber-50 text-amber-800 border-amber-200' },
  split_brain: { label: '双主脑裂 · 写操作已锁定', cls: 'bg-rose-50 text-rose-700 border-rose-200' },
  degraded: { label: '降级异常 · 请检查节点健康', cls: 'bg-rose-50 text-rose-700 border-rose-200' },
  unknown: { label: '状态未知 / 节点失联', cls: 'bg-slate-100 text-slate-700 border-slate-200' },
};

export const App: React.FC = () => {
  const [authChecked, setAuthChecked] = useState(false);
  const [authenticated, setAuthenticated] = useState(false);
  const [insecureHttp, setInsecureHttp] = useState(false);

  const [cluster, setCluster] = useState<ClusterStatusResponse | null>(null);
  const [events, setEvents] = useState<EventsResponse | null>(null);
  const [activeTab, setActiveTab] = useState<'keepalived' | 'audit'>('keepalived');
  const [eventsLoaded, setEventsLoaded] = useState(false);

  const [refreshing, setRefreshing] = useState(false);
  const [foregroundSyncing, setForegroundSyncing] = useState(false);
  const [visibilityFailed, setVisibilityFailed] = useState(false);
  const [fetchError, setFetchError] = useState<string | null>(null);
  const [lastObservedAt, setLastObservedAt] = useState<string | null>(null);
  const [trackedOp, setTrackedOp] = useState<OperationRecord | null>(null);
  const [actionErr, setActionErr] = useState<string | null>(null);

  const [healthResult, setHealthResult] = useState<HealthCheckResponse | null>(null);
  const [healthLoading, setHealthLoading] = useState(false);
  const [restartNode, setRestartNode] = useState<PhysicalNodeId | null>(null);
  const [logNode, setLogNode] = useState<PhysicalNodeId | null>(null);

  const opPollRef = useRef<number | null>(null);

  const fetchEventsOnly = useCallback(async () => {
    try {
      const ev = await api.getEvents();
      setEvents(ev);
      setEventsLoaded(true);
    } catch (err) {
      if (err instanceof ApiError && err.status === 401) {
        setAuthenticated(false);
      } else {
        setActionErr(err instanceof Error ? `事件加载失败：${err.message}` : '事件加载失败');
      }
    }
  }, []);

  const fetchStatusOnly = useCallback(async (forcePostRefresh = false): Promise<boolean> => {
    try {
      const st = forcePostRefresh ? await api.clusterRefresh() : await api.clusterStatus();
      setCluster(st);
      setFetchError(null);
      setVisibilityFailed(false);
      setLastObservedAt(new Date().toLocaleTimeString());
      if (st.active_operation) {
        setTrackedOp(st.active_operation);
      }
      return true;
    } catch (err) {
      if (err instanceof ApiError && err.status === 401) {
        setAuthenticated(false);
        return false;
      }
      setFetchError(err instanceof Error ? err.message : '无法连接控制面后端');
      return false;
    }
  }, []);

  const fetchStatusAndEvents = useCallback(
    async (forcePostRefresh = false) => {
      const ok = await fetchStatusOnly(forcePostRefresh);
      if (ok && forcePostRefresh) {
        await fetchEventsOnly();
      }
      return ok;
    },
    [fetchStatusOnly, fetchEventsOnly],
  );

  // Initial session check
  useEffect(() => {
    (async () => {
      try {
        const me = await api.me();
        setCsrfToken(me.csrf_token);
        setInsecureHttp(me.insecure_lan_http);
        setAuthenticated(true);
      } catch {
        setAuthenticated(false);
      } finally {
        setAuthChecked(true);
      }
    })();
  }, []);

  // Periodic polling (status ONLY — never polls sudo journalctl /api/events every 5s!) + Safari visibilitychange guard
  useEffect(() => {
    if (!authenticated) return;
    fetchStatusOnly(false);
    const id = window.setInterval(() => {
      if (!document.hidden) {
        fetchStatusOnly(false);
      }
    }, 5000);

    const onVisibility = async () => {
      if (!document.hidden) {
        setForegroundSyncing(true);
        const ok = await fetchStatusOnly(false);
        setForegroundSyncing(false);
        if (!ok) {
          // Keep write guard active until a subsequent fresh fetch succeeds!
          setVisibilityFailed(true);
        }
      }
    };
    document.addEventListener('visibilitychange', onVisibility);
    return () => {
      window.clearInterval(id);
      document.removeEventListener('visibilitychange', onVisibility);
    };
  }, [authenticated, fetchStatusOnly]);

  // Load events ONLY when user switches to/opens the events panel initially
  useEffect(() => {
    if (authenticated && !eventsLoaded) {
      fetchEventsOnly();
    }
  }, [authenticated, activeTab, eventsLoaded, fetchEventsOnly]);

  // Poll active operation via GET /api/operations/{op_id}
  useEffect(() => {
    if (!authenticated || !trackedOp || trackedOp.status !== 'running') {
      if (opPollRef.current) {
        window.clearInterval(opPollRef.current);
        opPollRef.current = null;
      }
      return;
    }
    const opId = trackedOp.op_id;
    opPollRef.current = window.setInterval(async () => {
      try {
        const latest = await api.getOperation(opId);
        setTrackedOp(latest);
        if (latest.status !== 'running') {
          await fetchStatusAndEvents(false);
        }
      } catch {
        // retry on next tick
      }
    }, 1500);
    return () => {
      if (opPollRef.current) {
        window.clearInterval(opPollRef.current);
        opPollRef.current = null;
      }
    };
  }, [authenticated, trackedOp, fetchStatusAndEvents]);

  const handleLogin = async (password: string) => {
    const res = await api.login(password);
    setCsrfToken(res.csrf_token);
    setInsecureHttp(res.insecure_lan_http);
    setAuthenticated(true);
  };

  const handleLogout = async () => {
    try {
      await api.logout();
    } finally {
      setCsrfToken('');
      setAuthenticated(false);
      setCluster(null);
    }
  };

  const handleManualRefresh = async () => {
    setRefreshing(true);
    setActionErr(null);
    try {
      await fetchStatusAndEvents(true);
    } finally {
      setRefreshing(false);
    }
  };

  const handleHealthCheck = async () => {
    setHealthLoading(true);
    setActionErr(null);
    try {
      const res = await api.healthCheck();
      setHealthResult(res);
    } catch (err) {
      setActionErr(err instanceof ApiError ? err.message : '双机体检失败');
    } finally {
      setHealthLoading(false);
    }
  };

  const handleMaintenanceEnter = async () => {
    setActionErr(null);
    try {
      const op = await api.maintenanceEnter();
      setTrackedOp(op);
      await fetchStatusAndEvents(false);
    } catch (err) {
      if (err instanceof ApiError && err.opId) {
        setTrackedOp({ op_id: err.opId, action: 'maintenance_enter', status: 'running' });
      }
      setActionErr(err instanceof ApiError ? err.message : '进入维护模式失败');
    }
  };

  const handleMaintenanceExit = async () => {
    setActionErr(null);
    try {
      const op = await api.maintenanceExit();
      setTrackedOp(op);
      await fetchStatusAndEvents(false);
    } catch (err) {
      if (err instanceof ApiError && err.opId) {
        setTrackedOp({ op_id: err.opId, action: 'maintenance_exit', status: 'running' });
      }
      setActionErr(err instanceof ApiError ? err.message : '退出维护模式失败');
    }
  };

  if (!authChecked) {
    return (
      <div className="min-h-screen flex items-center justify-center text-sm text-slate-500">
        正在检查会话…
      </div>
    );
  }

  if (!authenticated) {
    return <LoginView onLogin={handleLogin} insecureHttpHint={window.location.protocol === 'http:'} />;
  }

  const stateMeta = cluster ? STATE_META[cluster.cluster_state] : STATE_META.unknown;
  const safety = computeUiSafety({
    cluster,
    fetchError,
    visibilityRefreshing: foregroundSyncing,
    visibilityFailed,
  });
  const { writeDisabled, safeToMaintainUbuntu, canEnterMaintenance, canExitMaintenance, offlineOrStale } = safety;

  const freshestAge = cluster?.nodes.ubuntu.age_seconds;

  return (
    <div className="min-h-screen bg-[#F8FAFC] text-[#0F172A]">
      {/* Top Header */}
      <header className="bg-white border-b border-slate-200 sticky top-0 z-30">
        <div className="max-w-7xl mx-auto px-4 sm:px-6 h-14 flex items-center justify-between gap-3">
          <div className="flex items-center gap-3 min-w-0">
            <span className="font-semibold text-sm sm:text-base tracking-tight text-slate-900 truncate">
              dual-siderouter
            </span>
            <span className={`px-2.5 py-0.5 rounded-full text-xs font-medium border truncate ${stateMeta.cls}`}>
              {getMaintenanceHeaderLabel(cluster, safety, stateMeta.label)}
            </span>
          </div>

          <div className="flex items-center gap-2 shrink-0">
            <span className="hidden sm:inline text-xs font-mono tabular-nums text-slate-400">
              {freshestAge != null ? `${freshestAge}s 前` : '—'}
            </span>
            <button
              type="button"
              onClick={handleManualRefresh}
              disabled={refreshing}
              className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-xl border border-slate-200 bg-white hover:bg-slate-50 text-xs font-medium text-slate-700"
            >
              <RefreshCw className={`w-3.5 h-3.5 ${refreshing || foregroundSyncing ? 'animate-spin' : ''}`} />
              <span className="hidden sm:inline">刷新</span>
            </button>
            <button
              type="button"
              onClick={handleLogout}
              className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-xl border border-slate-200 bg-white hover:bg-slate-50 text-xs font-medium text-slate-700"
            >
              <LogOut className="w-3.5 h-3.5" />
              <span className="hidden sm:inline">退出</span>
            </button>
          </div>
        </div>
      </header>

      <main className="max-w-7xl mx-auto px-4 sm:px-6 py-5 space-y-5">
        {insecureHttp && (
          <div className="rounded-2xl border border-amber-200 bg-amber-50 px-4 py-3 text-xs text-amber-800">
            当前正在通过局域网明文 HTTP 访问。建议改用 <span className="font-mono">tailscale serve --bg 8088</span> 获得受信任 HTTPS。
          </div>
        )}

        {offlineOrStale && (
          <div className="rounded-2xl border border-rose-200 bg-rose-50 px-4 py-3 text-xs text-rose-800 flex items-start gap-2">
            <AlertTriangle className="w-4 h-4 shrink-0 mt-0.5" />
            <span>
              状态连接异常或数据已过期（{fetchError || (visibilityFailed ? '回到前台刷新失败' : '节点数据过期')}
              {lastObservedAt ? ` · 上次成功观测：${lastObservedAt}` : ''}）。已隐藏“可安全维护”提示并锁定全部写操作，请刷新确认后再操作。
            </span>
          </div>
        )}

        {/* Maintenance / Transition / Error Banner */}
        {cluster &&
          (cluster.maintenance.intent ||
            cluster.reconciled_unknown ||
            cluster.cluster_state === 'entering_maintenance' ||
            cluster.cluster_state === 'recovering' ||
            cluster.cluster_state === 'recovery_unverified' ||
            cluster.cluster_state === 'split_brain') && (
            <div
              className={`rounded-2xl border p-4 text-xs flex flex-col sm:flex-row sm:items-center justify-between gap-3 ${
                cluster.cluster_state === 'maintenance_unverified' ||
                cluster.cluster_state === 'maintenance_emergency_takeover' ||
                cluster.cluster_state === 'split_brain' ||
                cluster.reconciled_unknown
                  ? 'bg-rose-50 border-rose-200 text-rose-800'
                  : cluster.cluster_state === 'recovering'
                    ? 'bg-sky-50 border-sky-200 text-sky-900'
                    : 'bg-amber-50 border-amber-200 text-amber-900'
              }`}
            >
              <div className="space-y-1">
                <div className="font-semibold flex items-center gap-2">
                  <AlertTriangle className="w-4 h-4 shrink-0" />
                  <span>
                    {cluster.reconciled_unknown
                      ? '上次写操作在服务重启前未确认完成，已锁定冲突写操作，请点击「刷新」核验双机实测状态。'
                      : safeToMaintainUbuntu
                        ? '维护模式生效中：VIP 已安全交接至 OpenWrt 备机，现在可放心维护或重启 Ubuntu。'
                        : cluster.cluster_state === 'maintenance_active'
                          ? '维护模式（当前状态未新鲜确认，请刷新后再操作 Ubuntu）。'
                        : cluster.cluster_state === 'maintenance_unverified'
                          ? '维护交接未确认：切勿下线或重启 Ubuntu！请检查 OpenWrt 健康或通过 SSH 手动恢复。'
                          : cluster.cluster_state === 'maintenance_emergency_takeover'
                            ? '备机异常：维护模式下 Ubuntu 已以低优先级紧急接管 VIP，请优先检查双机健康。'
                            : cluster.cluster_state === 'entering_maintenance'
                              ? '正在将 VIP 平滑交接至 OpenWrt 备机（预计 ~6s，最长观察 15s）…'
                              : cluster.cluster_state === 'recovering'
                                ? '已清除维护哨兵，等待 Ubuntu 平滑抢回 VIP（预计 ~38s，最长观察 60s）…'
                                : cluster.cluster_state === 'recovery_unverified'
                                  ? '维护哨兵已移除，但 60s 内未观测到 Ubuntu 抢回 VIP，请核查 Keepalived 日志。'
                                  : '检测到双主脑裂：所有写操作已强制锁定，请立即排查单播 VRRP。'}
                  </span>
                </div>
                {(cluster.cluster_state === 'maintenance_unverified' ||
                  cluster.cluster_state === 'maintenance_emergency_takeover') && (
                  <div className="font-mono text-[11px] opacity-90">
                    手动退出维护命令：{cluster.maintenance.manual_recovery_cmd}
                  </div>
                )}
                {trackedOp && (
                  <div className="font-mono text-[11px] opacity-80">
                    op={trackedOp.op_id} · status={trackedOp.status}
                    {trackedOp.detail ? ` · ${trackedOp.detail}` : ''}
                  </div>
                )}
              </div>
            </div>
          )}

        {actionErr && (
          <div className="rounded-2xl border border-rose-200 bg-rose-50 px-4 py-3 text-xs text-rose-700 flex items-center justify-between">
            <span>{actionErr}</span>
            <button type="button" onClick={() => setActionErr(null)} className="text-rose-500 font-medium">
              关闭
            </button>
          </div>
        )}

        {/* Operations Bar */}
        <section className="bg-white border border-slate-200 rounded-2xl shadow-sm p-4 flex flex-wrap items-center justify-between gap-3">
          <div className="flex items-center gap-2 text-xs text-slate-600">
            <ShieldCheck className="w-4 h-4 text-slate-700" />
            <span>
              浮动 VIP：<span className="font-mono font-semibold text-slate-900">{cluster?.vip || '—'}</span>
              {' · '}当前承载：<span className="font-mono font-semibold text-slate-900">{cluster?.vip_holder || '—'}</span>
            </span>
          </div>

          <div className="flex flex-wrap items-center gap-2">
            <button
              type="button"
              onClick={handleHealthCheck}
              disabled={healthLoading || foregroundSyncing}
              className="inline-flex items-center gap-1.5 px-3.5 py-2 rounded-xl border border-slate-200 bg-white hover:bg-slate-50 disabled:opacity-40 text-xs font-medium text-slate-800"
            >
              <Activity className="w-3.5 h-3.5" />
              {healthLoading ? '体检中…' : '一键双机体检'}
            </button>

            {!cluster?.maintenance.intent ? (
              <button
                type="button"
                onClick={handleMaintenanceEnter}
                disabled={!canEnterMaintenance}
                title={canEnterMaintenance ? '平滑将 VIP 切至 OpenWrt 备机' : '需 OpenWrt 在线健康且无冲突状态'}
                className="inline-flex items-center gap-1.5 px-3.5 py-2 rounded-xl bg-slate-900 hover:bg-slate-800 disabled:bg-slate-300 text-white text-xs font-medium"
              >
                <Wrench className="w-3.5 h-3.5" />
                进入维护模式
              </button>
            ) : (
              <button
                type="button"
                onClick={handleMaintenanceExit}
                disabled={!canExitMaintenance}
                className="inline-flex items-center gap-1.5 px-3.5 py-2 rounded-xl bg-emerald-600 hover:bg-emerald-700 disabled:bg-slate-300 text-white text-xs font-medium"
              >
                <Wrench className="w-3.5 h-3.5" />
                退出维护并恢复主机
              </button>
            )}
          </div>
        </section>

        {/* Three-Column Topology Cards */}
        {cluster && (
          <TopologyCards
            vip={cluster.vip}
            mainRouter={cluster.main_router}
            ubuntu={cluster.nodes.ubuntu}
            openwrt={cluster.nodes.openwrt}
            writeDisabled={writeDisabled}
            onOpenRestart={(n) => setRestartNode(n)}
            onOpenLogs={(n) => setLogNode(n)}
          />
        )}

        {/* Bottom Tabs: Keepalived Events & Audit Log */}
        <section className="bg-white border border-slate-200 rounded-2xl shadow-sm overflow-hidden">
          <div className="px-4 pt-3 border-b border-slate-200 flex items-center gap-4">
            <button
              type="button"
              onClick={() => setActiveTab('keepalived')}
              className={`pb-2.5 text-xs font-medium border-b-2 transition-colors ${
                activeTab === 'keepalived'
                  ? 'border-slate-900 text-slate-900'
                  : 'border-transparent text-slate-500 hover:text-slate-700'
              }`}
            >
              Keepalived 切换事件
            </button>
            <button
              type="button"
              onClick={() => setActiveTab('audit')}
              className={`pb-2.5 text-xs font-medium border-b-2 transition-colors ${
                activeTab === 'audit'
                  ? 'border-slate-900 text-slate-900'
                  : 'border-transparent text-slate-500 hover:text-slate-700'
              }`}
            >
              操作审计日志
            </button>
          </div>

          <div className="p-4">
            {activeTab === 'keepalived' ? (
              <pre className="text-[11px] leading-relaxed font-mono text-slate-700 whitespace-pre-wrap break-all max-h-64 overflow-auto">
                {events?.keepalived_events?.length
                  ? events.keepalived_events.join('\n')
                  : '（暂无近期 Keepalived 事件）'}
              </pre>
            ) : (
              <div className="space-y-1.5 max-h-64 overflow-auto">
                {events?.audit_events?.length ? (
                  events.audit_events.map((ev, idx) => (
                    <div
                      key={`${ev.ts}-${idx}`}
                      className="flex flex-wrap items-center justify-between gap-2 text-xs bg-slate-50 rounded-lg px-3 py-2 font-mono"
                    >
                      <div className="flex items-center gap-2 min-w-0">
                        <span className="text-slate-400">{ev.ts}</span>
                        <span className="font-semibold text-slate-800">{ev.action}</span>
                        <span
                          className={`px-1.5 py-0.5 rounded text-[10px] ${
                            ev.result === 'ok' || ev.result === 'completed'
                              ? 'bg-emerald-100 text-emerald-700'
                              : 'bg-amber-100 text-amber-800'
                          }`}
                        >
                          {ev.result}
                        </span>
                      </div>
                      <span className="text-slate-500 text-[11px]">{ev.client_ip}</span>
                    </div>
                  ))
                ) : (
                  <div className="text-xs text-slate-400">（暂无操作审计记录）</div>
                )}
              </div>
            )}
          </div>
        </section>
      </main>

      {restartNode && cluster && (
        <RestartModal
          node={restartNode}
          status={cluster}
          writeDisabled={writeDisabled}
          onClose={() => setRestartNode(null)}
          onStarted={(opId) => {
            setTrackedOp({ op_id: opId, action: `restart:${restartNode}`, status: 'running' });
            fetchStatusAndEvents(false);
          }}
        />
      )}

      {healthResult && <HealthCheckModal result={healthResult} onClose={() => setHealthResult(null)} />}
      {logNode && <LogDrawer node={logNode} onClose={() => setLogNode(null)} />}
    </div>
  );
};
