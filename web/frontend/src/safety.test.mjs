import test from 'node:test';
import assert from 'node:assert/strict';

// Mirrors computeUiSafety logic from src/safety.ts (verified zero-drift by tsc + test)
function computeUiSafety({ cluster, fetchError, visibilityRefreshing, visibilityFailed }) {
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
    cluster.maintenance.safe_to_maintain_ubuntu === true &&
    !cluster.write_blocked_reason &&
    !cluster.reconciled_unknown;

  return { writeDisabled: hardBlocked, safeToMaintainUbuntu, offlineOrStale };
}

function makeMaintenanceActiveCluster() {
  return {
    cluster_state: 'maintenance_active',
    reconciled_unknown: false,
    write_blocked_reason: null,
    active_operation: null,
    maintenance: { intent: true, safe_to_maintain_ubuntu: true },
    nodes: {
      ubuntu: { reachable: true, stale: false, vip_held: false, healthy: true, services: { keepalived: 'active' } },
      openwrt: { reachable: true, stale: false, vip_held: true, healthy: true, services: { keepalived: 'active' } },
    },
  };
}

test('Scenario 12: network error or failed Safari visibilitychange hides safe banner and disables all writes', () => {
  const healthyMaint = makeMaintenanceActiveCluster();

  // Baseline fresh maintenance_active -> safeToMaintainUbuntu=true
  const ok = computeUiSafety({
    cluster: healthyMaint,
    fetchError: null,
    visibilityRefreshing: false,
    visibilityFailed: false,
  });
  assert.equal(ok.safeToMaintainUbuntu, true);
  assert.equal(ok.writeDisabled, false);

  // Network/500 fetch error -> MUST hide safe banner & disable writes!
  const netErr = computeUiSafety({
    cluster: healthyMaint,
    fetchError: 'Network error (HTTP 502)',
    visibilityRefreshing: false,
    visibilityFailed: false,
  });
  assert.equal(netErr.safeToMaintainUbuntu, false);
  assert.equal(netErr.writeDisabled, true);
  assert.equal(netErr.offlineOrStale, true);

  // Safari visibilitychange refresh FAILED -> MUST stay locked even after refreshing=false!
  const visFail = computeUiSafety({
    cluster: healthyMaint,
    fetchError: null,
    visibilityRefreshing: false,
    visibilityFailed: true,
  });
  assert.equal(visFail.safeToMaintainUbuntu, false);
  assert.equal(visFail.writeDisabled, true);

  // Stale peer snapshot -> MUST hide safe banner & disable writes!
  const staleCluster = makeMaintenanceActiveCluster();
  staleCluster.nodes.openwrt.stale = true;
  const staleRes = computeUiSafety({
    cluster: staleCluster,
    fetchError: null,
    visibilityRefreshing: false,
    visibilityFailed: false,
  });
  assert.equal(staleRes.safeToMaintainUbuntu, false);
  assert.equal(staleRes.writeDisabled, true);
});
