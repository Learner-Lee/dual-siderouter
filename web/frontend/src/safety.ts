import type { ClusterStatusResponse } from './types';

export interface UiSafetyInput {
  cluster: ClusterStatusResponse | null;
  fetchError: string | null;
  visibilityRefreshing: boolean;
  visibilityFailed: boolean;
}

export interface UiSafetyResult {
  writeDisabled: boolean;
  safeToMaintainUbuntu: boolean;
  canEnterMaintenance: boolean;
  canExitMaintenance: boolean;
  offlineOrStale: boolean;
}

/**
 * Pure safety gate used by App.tsx and unit tests.
 * Any network/fetch error, failed visibilitychange refresh, stale node,
 * write_blocked_reason, reconciled_unknown, split_brain, or unknown state
 * MUST hide "safe to maintain Ubuntu" and disable ALL mutating actions.
 */
export function computeUiSafety(input: UiSafetyInput): UiSafetyResult {
  const { cluster, fetchError, visibilityRefreshing, visibilityFailed } = input;
  const offlineOrStale =
    Boolean(fetchError) ||
    visibilityRefreshing ||
    visibilityFailed ||
    !cluster ||
    cluster.nodes.ubuntu.stale ||
    cluster.nodes.openwrt.stale;

  const hardBlocked =
    !cluster ||
    offlineOrStale ||
    cluster.reconciled_unknown ||
    Boolean(cluster.write_blocked_reason) ||
    Boolean(cluster.active_operation) ||
    cluster.cluster_state === 'split_brain' ||
    cluster.cluster_state === 'unknown' ||
    cluster.cluster_state === 'recovery_unverified' ||
    cluster.cluster_state === 'maintenance_unverified';

  const safeToMaintainUbuntu =
    Boolean(cluster) &&
    !offlineOrStale &&
    cluster!.maintenance.safe_to_maintain_ubuntu === true &&
    !cluster!.active_operation &&
    !cluster!.write_blocked_reason &&
    !cluster!.reconciled_unknown;

  const canEnterMaintenance =
    !hardBlocked &&
    cluster != null &&
    !cluster.maintenance.intent &&
    cluster.nodes.ubuntu.vip_held === true &&
    cluster.nodes.openwrt.vip_held === false &&
    cluster.nodes.openwrt.reachable &&
    cluster.nodes.openwrt.healthy === true &&
    cluster.nodes.openwrt.services?.keepalived === 'active';

  const canExitMaintenance =
    cluster != null &&
    !offlineOrStale &&
    !cluster.active_operation &&
    !cluster.reconciled_unknown &&
    cluster.cluster_state !== 'split_brain' &&
    cluster.cluster_state !== 'unknown' &&
    cluster.maintenance.intent &&
    cluster.nodes.ubuntu.healthy === true;

  return {
    writeDisabled: hardBlocked,
    safeToMaintainUbuntu,
    canEnterMaintenance,
    canExitMaintenance,
    offlineOrStale,
  };
}

export function getMaintenanceHeaderLabel(
  cluster: ClusterStatusResponse | null,
  safety: UiSafetyResult,
  defaultLabel: string,
): string {
  if (cluster?.reconciled_unknown) {
    return '重启对账未确认';
  }
  if (cluster?.cluster_state === 'maintenance_active' && !safety.safeToMaintainUbuntu) {
    return '维护模式 · 状态待确认';
  }
  return defaultLabel;
}
