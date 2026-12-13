import React, { useEffect, useState } from 'react';
import { AlertTriangle, CheckCircle2, Copy, RefreshCw, X, XCircle } from 'lucide-react';
import { api, ApiError } from '../api';
import type { ClusterStatusResponse, HealthCheckResponse, PhysicalNodeId } from '../types';

const SERVICES_BY_NODE: Record<PhysicalNodeId, string[]> = {
  ubuntu: ['mihomo', 'mosdns', 'nftables'],
  openwrt: ['openclash', 'mosdns'],
};

const LOG_SERVICES_BY_NODE: Record<PhysicalNodeId, string[]> = {
  ubuntu: ['keepalived', 'mihomo', 'mosdns', 'nftables'],
  openwrt: ['keepalived', 'openclash', 'mosdns'],
};

export const RestartModal: React.FC<{
  node: PhysicalNodeId;
  status: ClusterStatusResponse;
  writeDisabled: boolean;
  onClose: () => void;
  onStarted: (opId: string) => void;
}> = ({ node, status, writeDisabled, onClose, onStarted }) => {
  const services = SERVICES_BY_NODE[node];
  const [service, setService] = useState(services[0]);
  const [forceOverride, setForceOverride] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const target = status.nodes[node];
  const peer = status.nodes[node === 'ubuntu' ? 'openwrt' : 'ubuntu'];
  const hardBlocked =
    writeDisabled ||
    status.cluster_state === 'split_brain' ||
    status.cluster_state === 'unknown' ||
    status.reconciled_unknown ||
    Boolean(status.active_operation);
  const needsForce = Boolean(target.vip_held) && !(peer.reachable && peer.healthy === true);

  const handleConfirm = async () => {
    setSubmitting(true);
    setError(null);
    try {
      const op = await api.restartService(node, service, needsForce ? forceOverride : false);
      onStarted(op.op_id);
      onClose();
    } catch (err) {
      setError(err instanceof ApiError ? err.message : '重启请求失败');
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <div className="fixed inset-0 z-50 bg-slate-900/40 backdrop-blur-[1px] flex items-center justify-center p-4">
      <div className="w-full max-w-md bg-white border border-slate-200 rounded-2xl shadow-lg p-6 space-y-4">
        <div className="flex items-center justify-between">
          <h3 className="text-base font-semibold text-slate-900">
            重启服务 · <span className="font-mono">{node}</span>
          </h3>
          <button type="button" onClick={onClose} className="text-slate-400 hover:text-slate-700">
            <X className="w-5 h-5" />
          </button>
        </div>

        <div>
          <label className="block text-xs font-medium text-slate-600 mb-1.5">选择白名单服务</label>
          <div className="flex flex-wrap gap-2">
            {services.map((s) => (
              <button
                key={s}
                type="button"
                onClick={() => setService(s)}
                className={`px-3 py-1.5 rounded-xl text-xs font-mono border ${
                  service === s
                    ? 'bg-slate-900 text-white border-slate-900'
                    : 'bg-white text-slate-700 border-slate-200 hover:bg-slate-50'
                }`}
              >
                {s}
              </button>
            ))}
          </div>
        </div>

        {hardBlocked && (
          <div className="rounded-xl border border-rose-200 bg-rose-50 p-3 text-xs text-rose-700 flex items-start gap-2">
            <AlertTriangle className="w-4 h-4 shrink-0 mt-0.5" />
            <span>
              当前集群处于 <span className="font-mono font-semibold">{status.reconciled_unknown ? 'reconciled_unknown' : status.cluster_state}</span> 状态，禁止重启写操作（强制选项不可绕过）。
            </span>
          </div>
        )}

        {!hardBlocked && needsForce && (
          <div className="rounded-xl border border-amber-200 bg-amber-50 p-3 space-y-2 text-xs text-amber-900">
            <div className="flex items-start gap-2">
              <AlertTriangle className="w-4 h-4 shrink-0 mt-0.5 text-amber-600" />
              <span>
                节点 <span className="font-mono font-semibold">{node}</span> 当前持有 VIP，且对端 <span className="font-mono">{peer.node}</span> 未确认健康。重启将短暂影响全屋网络。
              </span>
            </div>
            <label className="flex items-center gap-2 pt-1 cursor-pointer select-none">
              <input
                type="checkbox"
                checked={forceOverride}
                onChange={(e) => setForceOverride(e.target.checked)}
                className="rounded border-amber-400"
              />
              <span className="font-medium">我已知晓风险，强制重启当前 VIP 承载节点</span>
            </label>
          </div>
        )}

        {error && (
          <div className="rounded-xl border border-rose-200 bg-rose-50 px-3 py-2 text-xs text-rose-700">
            {error}
          </div>
        )}

        <div className="flex items-center justify-end gap-2 pt-2">
          <button
            type="button"
            onClick={onClose}
            className="px-4 py-2 rounded-xl border border-slate-200 text-xs font-medium text-slate-700 hover:bg-slate-50"
          >
            取消
          </button>
          <button
            type="button"
            onClick={handleConfirm}
            disabled={submitting || hardBlocked || (needsForce && !forceOverride)}
            className="px-4 py-2 rounded-xl bg-slate-900 hover:bg-slate-800 disabled:bg-slate-300 text-white text-xs font-medium"
          >
            {submitting ? '正在提交…' : `确认重启 ${service}`}
          </button>
        </div>
      </div>
    </div>
  );
};

export const HealthCheckModal: React.FC<{
  result: HealthCheckResponse;
  onClose: () => void;
}> = ({ result, onClose }) => {
  return (
    <div className="fixed inset-0 z-50 bg-slate-900/40 backdrop-blur-[1px] flex items-center justify-center p-4">
      <div className="w-full max-w-lg bg-white border border-slate-200 rounded-2xl shadow-lg p-6 space-y-4">
        <div className="flex items-center justify-between">
          <h3 className="text-base font-semibold text-slate-900">双机逐项体检报告</h3>
          <button type="button" onClick={onClose} className="text-slate-400 hover:text-slate-700">
            <X className="w-5 h-5" />
          </button>
        </div>

        <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
          {[result.ubuntu, result.openwrt].map((item) => (
            <div key={item.node} className="rounded-xl border border-slate-200 p-3.5 space-y-2">
              <div className="flex items-center justify-between">
                <span className="text-xs font-semibold font-mono text-slate-900">{item.node}</span>
                {item.ok ? (
                  <span className="inline-flex items-center gap-1 text-xs font-medium text-emerald-700">
                    <CheckCircle2 className="w-3.5 h-3.5" /> PASS
                  </span>
                ) : (
                  <span className="inline-flex items-center gap-1 text-xs font-medium text-rose-600">
                    <XCircle className="w-3.5 h-3.5" /> FAIL
                  </span>
                )}
              </div>
              <div className="space-y-1 text-xs">
                {Object.entries(item.checks || {}).map(([k, v]) => (
                  <div key={k} className="flex items-center justify-between font-mono text-[11px]">
                    <span className="text-slate-600">{k}</span>
                    <span className={v === 'PASS' ? 'text-emerald-700' : 'text-rose-600'}>{v}</span>
                  </div>
                ))}
                {item.error && <div className="text-[11px] text-rose-600 pt-1 break-all">{item.error}</div>}
              </div>
            </div>
          ))}
        </div>

        <div className="flex justify-end">
          <button
            type="button"
            onClick={onClose}
            className="px-4 py-2 rounded-xl bg-slate-900 text-white text-xs font-medium"
          >
            关闭
          </button>
        </div>
      </div>
    </div>
  );
};

export const LogDrawer: React.FC<{
  node: PhysicalNodeId;
  onClose: () => void;
}> = ({ node, onClose }) => {
  const services = LOG_SERVICES_BY_NODE[node];
  const [service, setService] = useState(services[0]);
  const [lineCount, setLineCount] = useState(50);
  const [lines, setLines] = useState<string[]>([]);
  const [loading, setLoading] = useState(false);
  const [copied, setCopied] = useState(false);

  const load = async (svc = service, cnt = lineCount) => {
    setLoading(true);
    try {
      const resp = await api.getLogs(node, svc, cnt);
      setLines(resp.lines);
    } catch (err) {
      setLines([err instanceof Error ? err.message : '加载日志失败']);
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    load(service, lineCount);
  }, [node, service, lineCount]);

  const handleCopy = async () => {
    try {
      await navigator.clipboard.writeText(lines.join('\n'));
      setCopied(true);
      setTimeout(() => setCopied(false), 1500);
    } catch {
      // ignore clipboard restrictions
    }
  };

  return (
    <div className="fixed inset-0 z-50 bg-slate-900/40 flex justify-end">
      <div className="w-full max-w-2xl bg-white h-full shadow-xl border-l border-slate-200 flex flex-col">
        <div className="p-4 border-b border-slate-200 flex items-center justify-between gap-2">
          <div>
            <h3 className="text-sm font-semibold text-slate-900">
              只读日志 · <span className="font-mono">{node}</span>
            </h3>
            <p className="text-[11px] text-slate-500">服务端已剥离控制字符并脱敏密钥，纯文本展示</p>
          </div>
          <button type="button" onClick={onClose} className="text-slate-400 hover:text-slate-700">
            <X className="w-5 h-5" />
          </button>
        </div>

        <div className="px-4 py-3 border-b border-slate-100 flex flex-wrap items-center justify-between gap-2">
          <div className="flex flex-wrap gap-1.5">
            {services.map((s) => (
              <button
                key={s}
                type="button"
                onClick={() => setService(s)}
                className={`px-2.5 py-1 rounded-lg text-xs font-mono border ${
                  service === s
                    ? 'bg-slate-900 text-white border-slate-900'
                    : 'bg-white text-slate-700 border-slate-200 hover:bg-slate-50'
                }`}
              >
                {s}
              </button>
            ))}
          </div>

          <div className="flex items-center gap-1.5">
            {[50, 100, 200].map((n) => (
              <button
                key={n}
                type="button"
                onClick={() => setLineCount(n)}
                className={`px-2 py-1 rounded-lg text-xs font-mono border ${
                  lineCount === n
                    ? 'bg-slate-100 text-slate-900 border-slate-300 font-medium'
                    : 'bg-white text-slate-500 border-slate-200'
                }`}
              >
                {n}行
              </button>
            ))}
            <button
              type="button"
              onClick={() => load()}
              className="p-1.5 rounded-lg border border-slate-200 text-slate-600 hover:bg-slate-50"
              title="刷新"
            >
              <RefreshCw className={`w-3.5 h-3.5 ${loading ? 'animate-spin' : ''}`} />
            </button>
            <button
              type="button"
              onClick={handleCopy}
              className="inline-flex items-center gap-1 px-2.5 py-1 rounded-lg border border-slate-200 text-xs text-slate-700 hover:bg-slate-50"
            >
              <Copy className="w-3.5 h-3.5" />
              {copied ? '已复制' : '复制'}
            </button>
          </div>
        </div>

        <div className="flex-1 overflow-auto p-4 bg-slate-50">
          <pre className="text-[11px] leading-relaxed font-mono text-slate-800 whitespace-pre-wrap break-all">
            {lines.length > 0 ? lines.join('\n') : loading ? '正在加载…' : '（无日志输出）'}
          </pre>
        </div>
      </div>
    </div>
  );
};
