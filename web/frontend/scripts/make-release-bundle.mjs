import { execSync } from 'node:child_process';
import { readFileSync, writeFileSync } from 'node:fs';
import { resolve } from 'node:path';

const pkg = JSON.parse(readFileSync(resolve('package.json'), 'utf8'));
const version = process.env.FRONTEND_VERSION || `v${pkg.version}`;
let gitSha = process.env.GITHUB_SHA || 'dev';
if (gitSha === 'dev') {
  try {
    gitSha = execSync('git rev-parse --short HEAD', { encoding: 'utf8' }).trim();
  } catch {
    gitSha = 'unknown';
  }
}

const manifest = {
  frontend_version: version,
  api_version: 'v1',
  git_sha: gitSha,
  built_at: new Date().toISOString(),
};

writeFileSync(resolve('dist/manifest.json'), JSON.stringify(manifest, null, 2) + '\n', 'utf8');
console.log('[make-release-bundle] wrote dist/manifest.json:', manifest);
