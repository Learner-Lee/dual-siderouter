export type ClusterState =
  | 'normal'
  | 'failover'
  | 'entering_maintenance'
  | 'maintenance_active'
  | 'maintenance_unverified'
  | 'maintenance_emergency_takeover'
  | 'recovering'
  | 'recovery_unverified'
  | 'split_brain'
  | 'degraded'
  | 'unknown';

export type PhysicalNodeId = 'ubuntu' | 'openwrt';

export interface MihomoGroup {
  name: string;
  type: string;
  now: string | null;
  alive: boolean;
}

export interface MihomoNode {
  name: string;
  type: string;
  alive: boolean;
  delay_ms: number | null;
}

export interface MihomoSummary {
  groups: MihomoGroup[];
  nodes: MihomoNode[];
  alidns_in_mihomo_conns?: number | null;
  tailscale_dyn_v4_count?: number | null;
}

export interface NodeStatus {
  node: PhysicalNodeId;
  reachable: boolean;
  vip_held: boolean | null;
  healthy: boolean | null;
  maintenance_sentinel: boolean | null;
  services: Record<string, string>;
  mihomo: MihomoSummary | null;
  conntrack: number | null;
  uptime?: string | null;
  health_ms?: number | null;
  cpu_pct?: number | null;
  mem_pct?: number | null;
  disk_pct?: number | null;
  nic_errors?: number | null;
  sampled_at: string | null;
  last_ok_at: string | null;
  age_seconds: number | null;
  stale: boolean;
  error: string | null;
}

export interface RouterField {
  status: 'ok' | 'unconfigured' | 'unavailable' | 'warn';
  value: unknown;
  sampled_at: string | null;
  last_ok_at: string | null;
}

export interface MainRouterStatus {
  adapter: 'none' | 'asuswrt-merlin';
  configured: boolean;
  strict_forced_cmd: boolean;
  error?: string | null;
  fields: {
    lan_dns_upstream: RouterField;
    vip_arp: RouterField;
    dhcp: RouterField;
    lan_clients: RouterField;
    wan_probe: RouterField;
  };
}

export interface OperationRecord {
  op_id: string;
  action: string;
  status: string;
  started_at?: string;
  updated_at?: string;
  detail?: string;
}

export interface ClusterStatusResponse {
  cluster_state: ClusterState;
  vip: string;
  vip_holder: 'ubuntu' | 'openwrt' | 'both' | null;
  maintenance: {
    intent: boolean;
    safe_to_maintain_ubuntu: boolean;
    manual_recovery_cmd: string;
  };
  reconciled_unknown: boolean;
  write_blocked_reason: string | null;
  active_operation: OperationRecord | null;
  last_operation: OperationRecord | null;
  nodes: {
    ubuntu: NodeStatus;
    openwrt: NodeStatus;
  };
  main_router: MainRouterStatus;
}

export interface AuthMeResponse {
  authenticated: boolean;
  csrf_token: string;
  insecure_lan_http: boolean;
}

export interface HealthCheckResponse {
  ubuntu: { node: string; ok: boolean; checks: Record<string, string>; error: string | null };
  openwrt: { node: string; ok: boolean; checks: Record<string, string>; error: string | null };
}

export interface AuditEvent {
  ts: string;
  action: string;
  result: string;
  client_ip: string;
  op_id?: string;
  detail?: string;
}

export interface EventsResponse {
  keepalived_events: string[];
  audit_events: AuditEvent[];
}
