import React, { useState } from 'react';
import { Lock, ShieldAlert } from 'lucide-react';
import { ApiError } from '../api';

interface Props {
  onLogin: (password: string) => Promise<void>;
  insecureHttpHint?: boolean;
}

export const LoginView: React.FC<Props> = ({ onLogin, insecureHttpHint }) => {
  const [password, setPassword] = useState('');
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!password.trim()) return;
    setLoading(true);
    setError(null);
    try {
      await onLogin(password);
    } catch (err) {
      if (err instanceof ApiError) {
        if (err.status === 429) {
          setError('登录失败次数过多，已触发限流保护，请 60 秒后再试。');
        } else if (err.status === 401) {
          setError('管理密码错误。');
        } else {
          setError(err.message);
        }
      } else {
        setError('无法连接到控制面后端。');
      }
    } finally {
      setLoading(false);
    }
  };

  return (
    <div className="min-h-screen bg-[#F8FAFC] flex items-center justify-center p-4">
      <div className="w-full max-w-sm bg-white border border-slate-200 rounded-2xl shadow-sm p-6 sm:p-8">
        <div className="flex items-center gap-3 mb-6">
          <div className="w-10 h-10 rounded-xl bg-slate-900 text-white flex items-center justify-center">
            <Lock className="w-5 h-5" />
          </div>
          <div>
            <h1 className="text-lg font-semibold text-slate-900 tracking-tight">dual-siderouter</h1>
            <p className="text-xs text-slate-500">双机高可用旁路由控制面板</p>
          </div>
        </div>

        {insecureHttpHint && (
          <div className="mb-4 rounded-xl border border-amber-200 bg-amber-50 p-3 text-xs text-amber-800 flex items-start gap-2">
            <ShieldAlert className="w-4 h-4 shrink-0 mt-0.5" />
            <span>当前为局域网明文 HTTP 模式，建议通过 Tailscale Serve 或 HTTPS 反代访问。</span>
          </div>
        )}

        <form onSubmit={handleSubmit} className="space-y-4">
          <div>
            <label htmlFor="dsr-pwd" className="block text-xs font-medium text-slate-600 mb-1.5">
              管理员密码
            </label>
            <input
              id="dsr-pwd"
              type="password"
              autoComplete="current-password"
              value={password}
              onChange={(e) => setPassword(e.target.value)}
              placeholder="输入控制面板密码"
              className="w-full rounded-xl border border-slate-200 bg-white px-3.5 py-2.5 text-sm text-slate-900 focus:border-slate-900 focus:outline-none"
              disabled={loading}
            />
          </div>

          {error && (
            <div className="rounded-xl border border-rose-200 bg-rose-50 px-3 py-2 text-xs text-rose-700">
              {error}
            </div>
          )}

          <button
            type="submit"
            disabled={loading || !password.trim()}
            className="w-full rounded-xl bg-slate-900 hover:bg-slate-800 disabled:bg-slate-300 text-white text-sm font-medium py-2.5 transition-colors"
          >
            {loading ? '正在验证…' : '登录控制台'}
          </button>
        </form>
      </div>
    </div>
  );
};
