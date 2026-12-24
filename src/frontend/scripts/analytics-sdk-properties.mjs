#!/usr/bin/env node
/**
 * The review checklist for the analytics SDK's `$` properties
 * (trinity-enterprise#1872).
 *
 * Lists every `$`-prefixed string literal in the pinned SDK build, each
 * marked kept / dropped / unclassified against `SDK_PROPERTIES` and
 * `SDK_DROPPED` in `src/utils/analyticsEvents.js`. Run it after bumping the
 * SDK pin; `tests/unit/productAnalyticsRealSdk.spec.js` is the gate, this is
 * the list a reviewer reads. Literals include event names and option keys,
 * not only properties, so "unclassified" here is a prompt, not a failure.
 *
 *   node scripts/analytics-sdk-properties.mjs [--unclassified]
 */
import { readFileSync } from 'node:fs'
import { dirname, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'

const root = resolve(dirname(fileURLToPath(import.meta.url)), '..')
const bundle = readFileSync(resolve(root, 'node_modules/posthog-js/dist/module.full.no-external.js'), 'utf8')
const version = JSON.parse(readFileSync(resolve(root, 'node_modules/posthog-js/package.json'), 'utf8')).version
const { SDK_PROPERTIES, SDK_DROPPED } = await import(resolve(root, 'src/utils/analyticsEvents.js'))

const literals = new Set()
for (const m of bundle.matchAll(/["'`](\$[A-Za-z_][A-Za-z0-9_$]*)["'`]/g)) literals.add(m[1])
const onlyOpen = process.argv.includes('--unclassified')
const rows = [...literals].sort().map((k) => [k, SDK_PROPERTIES.includes(k) ? 'kept' : SDK_DROPPED.includes(k) ? 'dropped' : 'unclassified'])
console.log(`# SDK ${version}: ${literals.size} \`$\` literals`)
for (const [k, state] of rows) if (!onlyOpen || state === 'unclassified') console.log(`${state.padEnd(13)}${k}`)
