/**
 * The dev frontend container runs the packages of the checkout's lockfile, also
 * when it inherits `node_modules` from the release before
 * (abilityai/trinity-enterprise#1936).
 *
 * The default docker-compose.yml keeps `/app/node_modules` in an anonymous
 * volume. An update rebuilds the image and recreates the container, but Compose
 * hands the old volume to the new container, and the container started on the
 * packages in it.
 *
 * Behaviour, not text. The spec builds what the container has, in a temporary
 * folder: it runs the RUN lines of docker/frontend/Dockerfile there with the
 * scripts of the real package.json, then runs the image's CMD. Only the packages
 * are stand-ins: a `vite` that prints its version, in two releases, served by a
 * registry on 127.0.0.1. Turning that registry off is how a case shows that a
 * start needs no network.
 */
import { describe, it, expect, beforeAll, afterAll, afterEach } from 'vitest'
import http from 'node:http'
import { createHash } from 'node:crypto'
import { execFileSync, spawn } from 'node:child_process'
import {
  cpSync, existsSync, mkdirSync, mkdtempSync, readFileSync, renameSync, rmSync, writeFileSync,
} from 'node:fs'
import { tmpdir } from 'node:os'
import { dirname, join, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'

const here = dirname(fileURLToPath(import.meta.url))
const FRONTEND = resolve(here, '../..')
const DOCKERFILE = readFileSync(resolve(FRONTEND, '../../docker/frontend/Dockerfile'), 'utf8')
const REAL_SCRIPTS = JSON.parse(readFileSync(join(FRONTEND, 'package.json'), 'utf8')).scripts

const OLD = '1.0.0'
const NEW = '2.0.0'

/** The image's RUN lines and its CMD, in the order the build runs them. */
function readDockerfile(text) {
  const lines = text.split('\n').filter((l) => !l.trimStart().startsWith('#')).join('\n')
    .replace(/\\\s*\n/g, ' ').split('\n')
  const run = lines.filter((l) => /^RUN\s/.test(l)).map((l) => l.replace(/^RUN\s+/, ''))
  const cmd = lines.filter((l) => /^CMD\s/.test(l)).map((l) => JSON.parse(l.replace(/^CMD\s+/, '')))
  return { run, cmd: cmd.at(-1) }
}

function exec(command, args, { cwd, env }) {
  return new Promise((done) => {
    const child = spawn(command, args, { cwd, env })
    let out = ''
    child.stdout.on('data', (d) => { out += d })
    child.stderr.on('data', (d) => { out += d })
    child.on('close', (code) => done({ code, out }))
  })
}

let scratch
let registry
let tarballs
let registryUp = true

const image = readDockerfile(DOCKERFILE)

beforeAll(async () => {
  scratch = mkdtempSync(join(tmpdir(), 'deps-follow-lockfile-'))
  tarballs = {}
  registry = http.createServer((req, res) => {
    const hit = registryUp && Object.values(tarballs).find((t) => req.url.endsWith(t.file))
    if (!hit) { res.writeHead(503); res.end(); return }
    res.writeHead(200, { 'content-type': 'application/octet-stream' })
    res.end(hit.body)
  })
  await new Promise((ok) => registry.listen(0, '127.0.0.1', ok))
  for (const version of [OLD, NEW]) {
    const src = join(scratch, `vite-${version}`)
    mkdirSync(src)
    writeFileSync(join(src, 'package.json'), JSON.stringify({ name: 'vite', version, bin: { vite: 'cli.js' } }))
    writeFileSync(join(src, 'cli.js'), `#!/usr/bin/env node\nconsole.log('RUNNING vite ${version}')\n`, { mode: 0o755 })
    await exec('npm', ['pack', '--pack-destination', scratch], { cwd: src, env: containerEnv(scratch) })
    const file = `vite-${version}.tgz`
    const body = readFileSync(join(scratch, file))
    tarballs[version] = { file, body, integrity: `sha512-${createHash('sha512').update(body).digest('base64')}` }
  }
}, 60_000)

afterAll(async () => {
  await new Promise((ok) => registry.close(ok))
  rmSync(scratch, { recursive: true, force: true })
})

afterEach(() => { registryUp = true })

// `npm run test:unit` puts this repo's node_modules/.bin on PATH. The container has
// no second `vite` to fall back to when its own folder is empty.
const PATH = process.env.PATH.split(':').filter((dir) => !dir.endsWith('node_modules/.bin')).join(':')

/** The environment docker-compose.yml gives the service, and nothing of the host's npm. */
function containerEnv(home) {
  return {
    PATH,
    HOME: home,
    DOCKER_ENV: 'true',
    npm_config_fetch_retries: '0',
    npm_config_update_notifier: 'false',
  }
}

/** The checkout of a release: its package.json, its lockfile and the scripts the container calls. */
function checkOut(dir, version) {
  const port = registry.address().port
  const root = { name: 'frontend', version: '1.0.0', devDependencies: { vite: version } }
  writeFileSync(join(dir, 'package.json'), JSON.stringify({ ...root, scripts: REAL_SCRIPTS }, null, 2))
  writeFileSync(join(dir, 'package-lock.json'), JSON.stringify({
    name: 'frontend',
    version: '1.0.0',
    lockfileVersion: 3,
    requires: true,
    packages: {
      '': root,
      'node_modules/vite': {
        version,
        resolved: `http://127.0.0.1:${port}/${tarballs[version].file}`,
        integrity: tarballs[version].integrity,
        dev: true,
        bin: { vite: 'cli.js' },
      },
    },
  }, null, 2))
  cpSync(join(FRONTEND, 'scripts'), join(dir, 'scripts'), { recursive: true })
}

/** `docker compose build frontend`: a fresh folder and home with the RUN lines applied. */
async function build(version) {
  const root = mkdtempSync(join(scratch, 'image-'))
  const box = { app: join(root, 'app'), home: join(root, 'home') }
  mkdirSync(box.app)
  mkdirSync(box.home)
  checkOut(box.app, version)
  for (const line of image.run) {
    const { code, out } = await exec('sh', ['-c', line], { cwd: box.app, env: containerEnv(box.home) })
    if (code !== 0) throw new Error(`RUN ${line} failed:\n${out}`)
  }
  return box
}

/** Compose gives the new container the volume the old one had. */
function carryVolumeOver(from, to) {
  rmSync(join(to.app, 'node_modules'), { recursive: true, force: true })
  renameSync(join(from.app, 'node_modules'), join(to.app, 'node_modules'))
}

const start = (box, env = {}) =>
  exec(image.cmd[0], image.cmd.slice(1), { cwd: box.app, env: { ...containerEnv(box.home), ...env } })

/** A folder for PATH whose `npm ci` runs these shell lines; every other npm call is the real one. */
function npmWhere(ci) {
  const dir = mkdtempSync(join(scratch, 'bin-'))
  const npm = execFileSync('sh', ['-c', 'command -v npm'], { encoding: 'utf8', env: { PATH } }).trim()
  writeFileSync(join(dir, 'npm'), `#!/bin/sh\nNPM="${npm}"\nif [ "$1" = ci ]; then ${ci}; fi\nexec "$NPM" "$@"\n`, { mode: 0o755 })
  return dir
}

const REINSTALL = '[deps] node_modules was not installed from this package-lock.json'

describe('the dev frontend container runs the packages of its lockfile', () => {
  it('after an update from a release without the marker, with no network', async () => {
    const before = await build(OLD)
    rmSync(join(before.app, 'node_modules', '.installed-package-lock.json'), { force: true })
    const after = await build(NEW)
    carryVolumeOver(before, after)

    registryUp = false
    const { code, out } = await start(after)

    expect(out).toContain(`RUNNING vite ${NEW}`)
    expect(out).not.toContain(`RUNNING vite ${OLD}`)
    expect(code).toBe(0)
  }, 60_000)

  it('after the update that follows it, and installs only once', async () => {
    const before = await build(OLD)
    const after = await build(NEW)
    carryVolumeOver(before, after)

    const first = await start(after)
    expect(first.out).toContain(REINSTALL)
    expect(first.out).toContain(`RUNNING vite ${NEW}`)

    const second = await start(after)
    expect(second.out).not.toContain(REINSTALL)
    expect(second.out).toContain(`RUNNING vite ${NEW}`)
  }, 60_000)

  it('installs nothing on a fresh volume', async () => {
    const box = await build(NEW)
    const { code, out } = await start(box)
    expect(out).not.toContain(REINSTALL)
    expect(out).toContain(`RUNNING vite ${NEW}`)
    expect(code).toBe(0)
  }, 60_000)

  it('after a restart on the old image, where the packages come from the registry', async () => {
    const box = await build(OLD)
    checkOut(box.app, NEW)

    // The old image does not hold the new packages. With the registry out of reach
    // the dev server must not start, and the next start must try again.
    registryUp = false
    const down = await start(box)
    expect(down.code).not.toBe(0)
    expect(down.out).toContain('[deps] npm ci failed')
    expect(down.out).not.toContain('RUNNING vite')

    registryUp = true
    const up = await start(box)
    expect(up.out).toContain(`RUNNING vite ${NEW}`)
    expect(up.code).toBe(0)
  }, 60_000)

  it('or does not start, when npm refuses the install and leaves the old packages in place', async () => {
    const box = await build(OLD)
    checkOut(box.app, NEW)
    const manifest = JSON.parse(readFileSync(join(box.app, 'package.json'), 'utf8'))
    manifest.devDependencies.vite = '3.0.0' // not what the lockfile says
    writeFileSync(join(box.app, 'package.json'), JSON.stringify(manifest))

    const { code, out } = await start(box)
    expect(existsSync(join(box.app, 'node_modules', '.bin', 'vite'))).toBe(true)
    expect(out).toContain('[deps] npm ci failed')
    expect(out).not.toContain('RUNNING vite')
    expect(code).not.toBe(0)
  }, 60_000)

  it('after an install that stopped halfway, also when the checkout goes back', async () => {
    const box = await build(OLD)
    checkOut(box.app, NEW)

    // An `npm ci` that is cut off after it began to empty node_modules.
    const shim = npmWhere('rm -rf node_modules/vite; exit 1')
    const cut = await start(box, { PATH: `${shim}:${PATH}` })
    expect(cut.code).not.toBe(0)
    expect(cut.out).not.toContain('RUNNING vite')

    checkOut(box.app, OLD)
    const { out } = await start(box)
    expect(out).toContain(`RUNNING vite ${OLD}`)
  }, 60_000)

  it('after the lockfile changed during the install and changed back', async () => {
    const box = await build(OLD)
    checkOut(box.app, NEW)
    cpSync(join(box.app, 'package-lock.json'), join(box.app, 'other-lock.json'))
    cpSync(join(box.app, 'package.json'), join(box.app, 'other-package.json'))
    checkOut(box.app, OLD)
    rmSync(join(box.app, 'node_modules', '.installed-package-lock.json'), { force: true })

    // The check read the old lockfile; npm finds the new one.
    const shim = npmWhere(
      'cp other-lock.json package-lock.json; cp other-package.json package.json; "$NPM" "$@"; exit $?',
    )
    const moved = await start(box, { PATH: `${shim}:${PATH}` })
    expect(moved.code).not.toBe(0)
    expect(moved.out).not.toContain('RUNNING vite')

    checkOut(box.app, OLD)
    const { out } = await start(box)
    expect(out).toContain(`RUNNING vite ${OLD}`)
  }, 60_000)

  it("leaves a developer's own node_modules alone", async () => {
    const box = await build(OLD)
    checkOut(box.app, NEW)
    const { code, out } = await start(box, { DOCKER_ENV: '' })
    expect(out).not.toContain(REINSTALL)
    expect(out).toContain(`RUNNING vite ${OLD}`)
    expect(code).toBe(0)
  }, 60_000)
})
