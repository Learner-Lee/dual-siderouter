import type {
  AuthMeResponse,
  ClusterStatusResponse,
  EventsResponse,
  HealthCheckResponse,
  OperationRecord,
  PhysicalNodeId,
} from './types';

export class ApiError extends Error {
  status: number;
  code?: string;
  opId?: string;

  constructor(status: number, message: string, code?: string, opId?: string) {
    super(message);
    this.status = status;
    this.code = code;
    this.opId = opId;
  }
}

let csrfToken = '';

export function setCsrfToken(token: string) {
  csrfToken = token;
}

async function request<T>(path: string, init: RequestInit = {}): Promise<T> {
  const headers = new Headers(init.headers);
  if (init.method === 'POST') {
    if (!headers.has('Content-Type') && init.body) {
      headers.set('Content-Type', 'application/json');
    }
    if (csrfToken) {
      headers.set('X-CSRF-Token', csrfToken);
    }
  }
  const resp = await fetch(path, {
    credentials: 'same-origin',
    ...init,
    headers,
  });

  if (!resp.ok) {
    let msg = `HTTP ${resp.status}`;
    let code: string | undefined;
    let opId: string | undefined;
    try {
      const data = await resp.json();
      if (typeof data?.detail === 'string') {
        msg = data.detail;
      } else if (data?.detail && typeof data.detail === 'object') {
        msg = data.detail.message || msg;
        code = data.detail.code;
        opId = data.detail.op_id;
      }
    } catch {
      // ignore non-JSON error body
    }
    throw new ApiError(resp.status, msg, code, opId);
  }
  return resp.json() as Promise<T>;
}

export const api = {
  me: () => request<AuthMeResponse>('/api/auth/me'),
  login: (password: string) =>
    request<AuthMeResponse>('/api/auth/login', {
      method: 'POST',
      body: JSON.stringify({ password }),
    }),
  logout: () => request<{ authenticated: boolean }>('/api/auth/logout', { method: 'POST' }),
  clusterStatus: () => request<ClusterStatusResponse>('/api/cluster/status'),
  clusterRefresh: () => request<ClusterStatusResponse>('/api/cluster/refresh', { method: 'POST' }),
  getOperation: (opId: string) => request<OperationRecord>(`/api/operations/${encodeURIComponent(opId)}`),
  getLogs: (node: PhysicalNodeId, service: string, lines: number) =>
    request<{ node: string; service: string; lines: string[] }>(
      `/api/logs/${node}/${encodeURIComponent(service)}?lines=${lines}`,
    ),
  getEvents: () => request<EventsResponse>('/api/events'),
  healthCheck: () => request<HealthCheckResponse>('/api/actions/health-check', { method: 'POST' }),
  maintenanceEnter: () => request<OperationRecord>('/api/actions/maintenance/enter', { method: 'POST' }),
  maintenanceExit: () => request<OperationRecord>('/api/actions/maintenance/exit', { method: 'POST' }),
  restartService: (node: PhysicalNodeId, service: string, force_when_peer_unhealthy: boolean) =>
    request<OperationRecord>('/api/actions/restart', {
      method: 'POST',
      body: JSON.stringify({ node, service, force_when_peer_unhealthy }),
    }),
};
