import test from 'node:test';
import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join, resolve } from 'node:path';
import { pathToFileURL } from 'node:url';

// Compile and import the REAL production src/safety.ts (zero duplicated logic!)
const outDir = mkdtempSync(join(tmpdir(), 'dsr-safety-'));
let computeUiSafety;
try {
  execFileSync(
    resolve('node_modules/.bin/tsc'),
    [
      resolve('src/safety.ts'),
      '--outDir',
      outDir,
      '--module',
      'esnext',
      '--target',
      'es2020',
      '--moduleResolution',
      'bundler',
      '--skipLibCheck',
    ],
    { stdio: 'inherit' },
  );
  const mod = await import(pathToFileURL(join(outDir, 'safety.js')).href);
  computeUiSafety = mod.computeUiSafety;
} finally {
  rmSync(outDir, { recursive: true, force: true });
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

test('Scenario 12 (real src/safety.ts): network error, failed Safari visibilitychange, or stale node hides safe banner & disables all writes', () => {
  const healthyMaint = makeMaintenanceActiveCluster();

  const ok = computeUiSafety({
    cluster: healthyMaint,
    fetchError: null,
    visibilityRefreshing: false,
    visibilityFailed: false,
  });
  assert.equal(ok.safeToMaintainUbuntu, true);
  assert.equal(ok.writeDisabled, false);

  const netErr = computeUiSafety({
    cluster: healthyMaint,
    fetchError: 'Network error (HTTP 502)',
    visibilityRefreshing: false,
    visibilityFailed: false,
  });
  assert.equal(netErr.safeToMaintainUbuntu, false);
  assert.equal(netErr.writeDisabled, true);
  assert.equal(netErr.offlineOrStale, true);

  const visFail = computeUiSafety({
    cluster: healthyMaint,
    fetchError: null,
    visibilityRefreshing: false,
    visibilityFailed: true,
  });
  assert.equal(visFail.safeToMaintainUbuntu, false);
  assert.equal(visFail.writeDisabled, true);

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
