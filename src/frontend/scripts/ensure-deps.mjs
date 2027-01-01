#!/usr/bin/env node
/**
 * The dev frontend container runs the packages of package-lock.json.
 *
 * docker-compose.yml keeps /app/node_modules in an anonymous volume, and Compose
 * hands that volume to the next container. So after an update the new image and
 * the new source ran on the packages of the release before. This runs before
 * `npm run dev`: when the packages in the volume were not installed from the
 * checkout's lockfile, it installs them again.
 *
 * It lives in the source and not in the update script or the image: an update is
 * carried out by the script of the version being left, and a plain restart keeps
 * the old image. Both start `npm run dev` from the new checkout.
 *
 * The marker is a copy of the lockfile the packages were installed from.
 * docker/frontend/Dockerfile writes the same copy, so a fresh volume installs
 * nothing. A copy that is missing, torn or older does not equal the lockfile.
 */
import { readFileSync, rmSync, writeFileSync } from 'node:fs'
import { spawnSync } from 'node:child_process'
import { fileURLToPath } from 'node:url'

// Set by docker-compose.yml. Outside the container node_modules is the developer's.
if (process.env.DOCKER_ENV !== 'true') process.exit(0)

const root = fileURLToPath(new URL('..', import.meta.url))
const lockfile = new URL('../package-lock.json', import.meta.url)
const marker = new URL('../node_modules/.installed-package-lock.json', import.meta.url)

const wanted = readFileSync(lockfile)
let installed = null
try {
  installed = readFileSync(marker)
} catch (err) {
  if (err.code !== 'ENOENT') throw err
}
if (installed?.equals(wanted)) process.exit(0)

console.log('[deps] node_modules was not installed from this package-lock.json; running npm ci')
// First, so an install that is interrupted is never taken for a finished one.
rmSync(marker, { force: true })
// --prefer-offline: after an update the image already holds these packages in its
// npm cache, so this needs no registry.
const { status } = spawnSync('npm', ['ci', '--prefer-offline', '--no-audit', '--no-fund'], {
  cwd: root,
  stdio: 'inherit',
})
if (status !== 0) {
  // Not a warning: npm ci empties node_modules before it installs, and starting on
  // other packages than the lockfile's is what this check is here to prevent.
  console.error('[deps] npm ci failed, so the dev server does not start. The container tries again when it restarts.')
  console.error('[deps] To take the packages from a freshly built image instead:')
  console.error('[deps]   docker compose build frontend && docker compose up -d -V --no-deps frontend')
  process.exit(1)
}
// npm reads the lockfile itself. If the checkout moved in between, the marker would
// name a lockfile these packages did not come from.
if (!readFileSync(lockfile).equals(wanted)) {
  console.error('[deps] package-lock.json changed during the install, so the dev server does not start.')
  console.error('[deps] The container tries again when it restarts.')
  process.exit(1)
}
writeFileSync(marker, wanted)
