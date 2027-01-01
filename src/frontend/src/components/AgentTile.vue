<template>
  <div class="gtile" :class="{ system: isSystemAgent, runner: isSkillRunner }">
    <!-- Org overlay: department ribbon (dept-* tag / bootstrap fallback).
         Color comes from the themed --gv-dept-N slot vars in FleetGrid.vue;
         the tooltip names the department so identity never rides on hue. -->
    <span
      v-if="dept"
      class="dept-ribbon"
      :style="{ background: `var(--gv-dept-${dept.slot})` }"
      :title="'Department: ' + dept.name"
    ></span>
    <!-- Avatar half-out on the left edge -->
    <div class="gtile-avatar">
      <div
        class="rounded-full border-2 shadow-md overflow-hidden"
        :class="avatarRingClass"
      >
        <AgentAvatar :name="agent.name" :avatar-url="agent.avatar_url" size="lg" />
      </div>
    </div>

    <!-- Zone 1: identity -->
    <div class="t-idrow">
      <div class="t-id">
        <div class="t-nameline">
          <span
            class="t-name nodrag"
            :title="agentNameTooltip(agent)"
            @click="viewDetails"
          >{{ agentNameParts(agent).primary }}</span>
          <RuntimeBadge :runtime="agent.runtime || 'claude-code'" :show-label="false" class="flex-none" />
          <!-- ent#527 rider (ruling 2026-09-24): the owner's readiness stamp on a
               role companion, same words and variants as the role card. Only a
               stamp renders — no stamp, no badge (see utils/readinessBadge.js). -->
          <BaseBadge
            v-if="readiness"
            :variant="readiness.variant"
            dot
            class="flex-none"
            :title="readiness.title"
            data-testid="readiness-badge"
          >{{ readiness.label }}</BaseBadge>
          <span
            v-if="isSystemAgent"
            class="sys-badge"
            title="System Agent - Platform Orchestrator"
          >SYSTEM</span>
          <!-- ent#139: agent-class variant. The runner is not a persona, it is
               an execution surface, so it gets its own identity chip. -->
          <span
            v-else-if="isSkillRunner"
            class="runner-badge"
            :title="runnerTooltip"
          >SKILL RUNNER</span>
        </div>
        <!-- #2358: when a display label hides the slug, the identity leads
             this ALREADY always-rendered meta line. Not a third line: the tile
             is a fixed 384x216 cell laid out with `space-between`, so a line
             that only labelled tiles carry would compress their zone rhythm and
             squeeze the charts on those tiles alone. The slug does NOT navigate
             — it is a copy affordance (`nodrag`, so a click selects instead of
             starting a tile drag); navigation stays on `.t-name` and Details. -->
        <div class="t-repo" :class="{ local: !githubRepoShort }">
          <template v-if="agentNameParts(agent).secondary">
            <code
              class="t-slug nodrag"
              data-testid="agent-slug-tile"
            >{{ agentNameParts(agent).secondary }}</code>
            <!-- Unconditional inside this branch: the trailing segment always
                 renders text (`githubRepoShort || 'Local agent'`), so the
                 separator can never dangle. -->
            <span class="t-sep">·</span>
          </template>
          <svg v-if="githubRepoShort" viewBox="0 0 24 24"><path fill-rule="evenodd" d="M12 2C6.477 2 2 6.477 2 12c0 4.42 2.865 8.17 6.839 9.49.5.092.682-.217.682-.482 0-.237-.008-.866-.013-1.7-2.782.604-3.369-1.34-3.369-1.34-.454-1.156-1.11-1.464-1.11-1.464-.908-.62.069-.608.069-.608 1.003.07 1.531 1.03 1.531 1.03.892 1.529 2.341 1.087 2.91.831.092-.646.35-1.086.636-1.336-2.22-.253-4.555-1.11-4.555-4.943 0-1.091.39-1.984 1.029-2.683-.103-.253-.446-1.27.098-2.647 0 0 .84-.269 2.75 1.025A9.578 9.578 0 0112 6.836c.85.004 1.705.115 2.504.337 1.909-1.294 2.747-1.025 2.747-1.025.546 1.377.203 2.394.1 2.647.64.699 1.028 1.592 1.028 2.683 0 3.842-2.339 4.687-4.566 4.935.359.309.678.919.678 1.852 0 1.336-.012 2.415-.012 2.743 0 .267.18.578.688.48C19.138 20.167 22 16.418 22 12c0-5.523-4.477-10-10-10z" clip-rule="evenodd" /></svg>
          <span :title="githubRepoShort || 'Local agent'">{{ githubRepoShort || 'Local agent' }}</span>
        </div>
      </div>
      <div class="t-staterow">
        <span class="t-state" :class="{ off: stateWord === 'Offline' }">{{ stateWord }}</span>
        <span class="t-dot" :class="dotClass"></span>
      </div>
    </div>

    <!-- Zone 2: adaptive chip strip — problems escalate to the front -->
    <div class="t-chips">
      <span
        v-for="(chip, i) in chips"
        :key="i"
        class="chip"
        :class="chip.kind"
        :title="chip.title"
      ><span v-if="chip.iconClass" class="chip-icon" :class="chip.iconClass" aria-hidden="true">{{ chip.icon }}</span><template v-else>{{ chip.icon ? chip.icon + ' ' : '' }}</template>{{ chip.text }}<span v-if="chip.timer" class="tmr">&nbsp;{{ chip.timer }}</span></span>
    </div>

    <!-- Zone 3: twin trend charts -->
    <div class="t-charts">
      <!-- Activity · 14d — stacked daily bars by trigger bucket -->
      <div class="mini" title="Executions per day by trigger type, last 14 days">
        <div class="mlbl">
          <span>Activity · 14d</span>
          <b v-if="analytics" :class="activityTotal > 0 ? 'info' : 'na'">{{ activityTotal }}</b>
          <b v-else class="na">&mdash;</b>
        </div>
        <!-- ent#245: scanline loading + wipe reveal, keyed off the store's
             loading→done flip. Zero-run days still reveal (stub baselines are
             an answer); only a data-less terminal (error) snaps. -->
        <ScanlineReveal :loading="chartsLoading" :reveal="!!analytics" class="chartbox">
          <template v-if="!chartsLoading">
            <!-- Empty days keep a faint baseline stub so sparse data reads as a
                 14-day rhythm instead of a lone bar floating in a void. -->
            <!-- Nothing has run: the outline of the chart to come, plainly not data. -->
            <div v-if="quiet" class="stack ghost" data-testid="tile-ghost-activity" aria-hidden="true">
              <span v-for="(h, i) in GHOST_BARS" :key="i" class="col"><i class="gb" :style="{ height: h + 'px' }"></i></span>
            </div>
            <div v-else-if="activityDays.length" class="stack">
              <span v-for="(d, i) in activityDays" :key="i" class="col" :title="d.date + ' — ' + d.total + ' runs'">
                <template v-if="d.total > 0">
                  <i v-if="d.sched" class="bs" :style="{ height: d.schedPx + 'px' }"></i>
                  <i v-if="d.man" class="bm" :style="{ height: d.manPx + 'px' }"></i>
                  <i v-if="d.ext" class="be" :style="{ height: d.extPx + 'px' }"></i>
                </template>
                <i v-else class="stub"></i>
              </span>
            </div>
            <div v-else class="stack flat"><span class="flatline"></span></div>
          </template>
        </ScanlineReveal>
      </div>

      <!-- Context · 7d — miniature trend line, colored by current level -->
      <div class="mini" :title="contextTooltip">
        <div class="mlbl">
          <span>Context · 7d</span>
          <b :class="contextHeadline == null ? 'na' : contextLevelClass">{{ contextHeadline == null ? '—' : contextHeadline + '%' }}</b>
        </div>
        <ScanlineReveal :loading="chartsLoading" :reveal="!!analytics" class="chartbox">
          <template v-if="!chartsLoading">
            <!-- Inner .chartbox: the svg/flatline need a definite 32px box
                 (percentage heights don't resolve inside the primitive's
                 auto-height content wrapper — see ScanlineReveal's CSS note). -->
            <div class="chartbox">
              <svg v-if="contextPoints" class="ctxsvg" viewBox="0 0 160 32" preserveAspectRatio="none">
                <path class="ctxarea" :class="contextLevelClass" :d="contextPoints.area"></path>
                <polyline class="ctxline" :class="contextLevelClass" :points="contextPoints.line"></polyline>
                <circle class="ctxdot" :class="contextLevelClass" :cx="contextPoints.lastX" :cy="contextPoints.lastY" r="2.6"></circle>
              </svg>
              <svg v-else-if="quiet" class="ctxsvg" viewBox="0 0 160 32" preserveAspectRatio="none" data-testid="tile-ghost-context" aria-hidden="true">
                <path class="ctxghost" d="M0 26 C 22 24, 34 15, 54 17 S 92 25, 112 13 S 146 7, 160 9"></path>
              </svg>
              <div v-else class="ctxflat"></div>
            </div>
          </template>
        </ScanlineReveal>
      </div>
    </div>

    <!-- Zone 4: success micro-meter + stats -->
    <div class="t-statrow">
      <span class="sucmini">
        <span class="slbl">Success</span>
        <template v-if="hasTasks && successRate !== null">
          <span class="sbar"><i :class="successClass" :style="{ width: successRate + '%' }"></i></span>
          <b :class="successClass">{{ successRate }}%</b>
        </template>
        <b v-else class="na">&mdash;</b>
      </span>
      <span v-if="hasTasks" class="t-stats">
        <b>{{ stats.taskCount }}</b> tasks <span class="dim">·</span>
        <span v-if="costNotReported" :title="costTotalNote(0, stats.costUnreported)" data-testid="tile-cost-unreported">cost n/a</span>
        <b v-else :title="costIsApproximate ? 'API-price equivalent of subscription usage — not a bill' : costTotalNote(stats.totalCost, stats.costUnreported)">{{ costIsApproximate ? '≈' : '' }}{{ formatCostCompact(stats.totalCost || 0) }}</b> <span class="dim">·</span>
        {{ lastExecutionDisplay }}
      </span>
      <span v-else-if="quiet" class="t-stats empty" data-testid="tile-quiet">{{ quietWords }}</span>
      <span v-else class="t-stats empty">No tasks (24h)</span>
    </div>

    <!-- Zone 5: actions -->
    <div class="t-actions">
      <template v-if="!isSystemAgent">
        <span class="tgl-group">
          <label>Run
            <RunningStateToggle
              :model-value="isRunning"
              :loading="runningLoading"
              :show-label="false"
              size="sm"
              class="nodrag"
              @toggle="handleRunningToggle"
            />
          </label>
          <label>Auto
            <AutonomyToggle
              :model-value="agent.autonomy_enabled === true"
              :loading="autonomyLoading"
              :show-label="false"
              size="sm"
              class="nodrag"
              @toggle="handleAutonomyToggle"
            />
          </label>
        </span>
        <button type="button" class="t-btn nodrag" @click="viewDetails">Details</button>
      </template>
      <template v-else>
        <span class="t-sysnote">Platform orchestrator · autonomous</span>
        <router-link to="/system-agent" class="t-btn sys nodrag">System Dashboard</router-link>
      </template>
    </div>
  </div>
</template>

<script setup>
import { computed, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import { formatCostCompact, costTotalNote } from '../composables/useFormatters'
import AgentAvatar from './AgentAvatar.vue'
import RuntimeBadge from './RuntimeBadge.vue'
import BaseBadge from './base/BaseBadge.vue'
import { readinessBadge } from '../utils/readinessBadge'
import { agentNameParts, agentNameTooltip } from '../utils/agentName'
import { pressureBadge, isSubscriptionFunded } from '../utils/subscriptionPressure'
import { syncChip } from '../utils/syncSummary'
import RunningStateToggle from './RunningStateToggle.vue'
import AutonomyToggle from './AutonomyToggle.vue'
import ScanlineReveal from './ScanlineReveal.vue'
import { useNetworkStore } from '@/stores/network'
import { useFleetGridStore } from '@/stores/fleetGrid'
import { ratePercent } from '@/utils/successRate'

/**
 * AgentTile (trinity-enterprise#47) — 384×216 landscape tile for the
 * Dashboard Grid view. Five zones per the approved design of record:
 * identity / adaptive chips / twin trend charts / success+stats / actions.
 * Composes the existing AgentAvatar, RuntimeBadge, RunningStateToggle and
 * AutonomyToggle — only the card layout is new. No Vue Flow dependency.
 *
 * Data comes reactively from stores the Dashboard already keeps warm
 * (context/execution/slot stats) plus the fleetGrid store's lazily hydrated
 * per-agent analytics — the tile itself never fetches; it only asks the
 * store to hydrate when its parent marks it visible.
 */
const props = defineProps({
  agent: { type: Object, required: true },
  // Shared 1s tick from FleetGrid (single interval for all tiles) driving
  // the live "working" elapsed timer.
  now: { type: Number, default: 0 },
  // PROTOTYPE org overlay: { name, color } of the agent's department, or null.
  dept: { type: Object, default: null },
})

const router = useRouter()
const networkStore = useNetworkStore()
const gridStore = useFleetGridStore()

const name = computed(() => props.agent.name)
const isSystemAgent = computed(() => props.agent.is_system === true)
const readiness = computed(() => readinessBadge(props.agent.readiness, props.agent.brief_held))

// ent#139/#2104 — agent-class variant. Keyed off the runner's FIXED NAME
// (`trinity-skill-runner` is a fixed-name singleton, RUNNER_AGENT_NAME in the
// enterprise provisioner), so the tile needs no per-agent field and degrades to
// the standard tile when the feature is absent: with the module unmounted
// `runnerStatus` stays null and only the styling remains.
const isSkillRunner = computed(() => props.agent.name === 'trinity-skill-runner')
const runnerStatus = computed(() => (isSkillRunner.value ? gridStore.skillRunnerStatus : null))
const avatarRingClass = computed(() => {
  if (isSystemAgent.value) return 'border-accent-purple-400 dark:border-accent-purple-500'
  // Runner ring rides the tile's own CSS-var palette (like .sys-badge) rather
  // than a Tailwind color token — there is no teal token in tailwind.config.js,
  // and an invented class name silently renders no border at all.
  if (isSkillRunner.value) return 'ring-runner'
  return 'border-action-primary-400 dark:border-action-primary-500'
})
const runnerTooltip = computed(() => {
  const s = runnerStatus.value
  if (!s) return 'Skill runner — executes library skills for permitted agents'
  if (!s.enabled) return 'Skill runner — skill execution is currently disabled'
  return `Skill runner — ${s.exposed_skill_count} skill(s) exposed to ${s.grant_count} grant(s)`
})
const isRunning = computed(() => props.agent.status === 'running')

// --- Zone 1: identity ---
const githubRepoShort = computed(() => {
  const repo = props.agent.github_repo
  if (!repo) return null
  if (repo.startsWith('github:')) return repo.substring(7)
  // URL form: extract owner/repo via a real hostname check, not a substring
  // match (CodeQL js/incomplete-url-substring-sanitization).
  try {
    const url = new URL(repo)
    if (url.hostname === 'github.com' || url.hostname === 'www.github.com') {
      return url.pathname.replace(/^\//, '').replace(/\.git$/, '')
    }
  } catch {
    // not a URL — plain "owner/repo" falls through
  }
  return repo
})

const ctxStats = computed(() => networkStore.contextStats[name.value] || null)

// Working = a WS-observed in-flight execution (fast path), falling back to
// the polled context-stats activity state (15s granularity).
const workingInfo = computed(() => {
  const ws = networkStore.workingState[name.value]
  if (ws) return ws
  if (isRunning.value && ctxStats.value?.activityState === 'active') {
    return { since: ctxStats.value.lastActivityTime || null }
  }
  return null
})

const stateWord = computed(() => {
  if (!isRunning.value) return 'Offline'
  return workingInfo.value ? 'Active' : 'Idle'
})

const dotClass = computed(() => {
  if (!isRunning.value) return ''
  return workingInfo.value ? 'active' : 'green'
})

// --- Zone 2: adaptive chips ---
function ageLabel(iso) {
  if (!iso) return ''
  const diffMs = props.now - new Date(iso).getTime()
  const mins = Math.floor(diffMs / 60000)
  if (mins < 1) return 'now'
  if (mins < 60) return `${mins}m`
  const hours = Math.floor(mins / 60)
  if (hours < 24) return `${hours}h`
  return `${Math.floor(hours / 24)}d`
}

function fmtTimer(iso) {
  const diffS = Math.max(0, Math.floor((props.now - new Date(iso).getTime()) / 1000))
  return `${Math.floor(diffS / 60)}m ${String(diffS % 60).padStart(2, '0')}s`
}

const stats = computed(() => networkStore.executionStats[name.value] || null)

// #471 Tier 0: subscription-funded agents show cost as ≈API-equivalent.
const costIsApproximate = computed(() =>
  isSubscriptionFunded(gridStore.subscriptionPressure[name.value])
)

// #5389: a zero that only means "these runs reported no cost" is not a price.
// "n/a" because longer words push the last-run time off the tile; the title says it in full.
const costNotReported = computed(() => stats.value?.costUnreported > 0 && !(stats.value.totalCost > 0))

const chips = computed(() => {
  const out = []
  const circuit = networkStore.circuitBreakers[name.value]
  if (circuit?.state === 'open') {
    out.push({ kind: 'crit', icon: '⚡', text: 'circuit open', title: 'Dispatch circuit breaker OPEN — new tasks fast-fail until it recovers' })
  }
  const oq = gridStore.opQueuePending[name.value]
  if (oq?.count) {
    const label = oq.hasApproval ? 'approval pending' : 'needs response'
    out.push({ kind: 'warn', icon: '⚠', text: `${label} · ${ageLabel(oq.oldestCreatedAt)}`, title: `${oq.count} pending operator-queue item${oq.count > 1 ? 's' : ''}` })
  }
  if (workingInfo.value) {
    out.push({
      kind: 'work',
      icon: '▶',
      text: 'working',
      timer: workingInfo.value.since ? fmtTimer(workingInfo.value.since) : null,
      title: 'Executing now',
    })
  }
  // trinity-enterprise#707: ONE sync chip — the backend's state as the kind,
  // the numbers as the text, reason + recommendation on hover (never the raw
  // git error). It replaces `sync failing ×N` and `git ✓`, so the strip does
  // not grow. A problem (red/yellow) sits here with the other problems; a calm
  // green fact goes last, where `git ✓` was.
  const sync = syncChip(gridStore.syncHealth[name.value], props.now || Date.now())
  if (sync && sync.kind !== 'calm') out.push(sync)
  // #471: subscription-pressure chip (one shared predicate — utils/subscriptionPressure.js)
  const sp = pressureBadge(gridStore.subscriptionPressure[name.value])
  if (sp) {
    out.push({ kind: sp.level, icon: '◔', text: sp.text, title: sp.title })
  }
  // ent#139: the runner's defining fact is how much it exposes. Reported by the
  // status the store already holds — no per-tile request.
  if (isSkillRunner.value && runnerStatus.value) {
    out.push({
      kind: runnerStatus.value.enabled ? 'calm' : 'warn',
      text: runnerStatus.value.enabled
        ? `${runnerStatus.value.exposed_skill_count} skill${runnerStatus.value.exposed_skill_count === 1 ? '' : 's'} exposed`
        : 'skill running disabled',
      title: runnerStatus.value.enabled
        ? `${runnerStatus.value.grant_count} grant(s) across ${runnerStatus.value.exposed_skill_count} skill(s)`
        : 'The skill runner exists but skill execution is turned off',
    })
  }
  // Calm facts after problems. The system agent gets these too — an empty
  // chip row leaves a visual void on the tile.
  const total = stats.value?.schedulesTotal || 0
  const enabled = stats.value?.schedulesEnabled || 0
  if (total > 0) {
    if (props.agent.autonomy_enabled || isSystemAgent.value) {
      out.push({ kind: 'calm', text: `${enabled}/${total} schedules` })
    } else {
      out.push({ kind: 'calm', text: 'schedules paused' })
    }
  } else {
    out.push({ kind: 'calm', text: 'no schedules' })
  }
  if (sync && sync.kind === 'calm') out.push(sync)
  return out
})

// --- Zone 3: charts ---
// Collapse the backend's #1107 trigger buckets to the tile's three groups.
const BUCKET_GROUPS = {
  Scheduled: 'sched',
  'Chat/Tasks': 'man',
  MCP: 'man',
  Loops: 'man',
  'Agent-to-agent': 'man',
  Other: 'man',
  Channels: 'ext',
  Public: 'ext',
  Voice: 'ext',
}

const analytics = computed(() => gridStore.analyticsFor(name.value))
const analyticsPending = computed(() => {
  const s = gridStore.analyticsState[name.value]
  return !s || s === 'loading'
})
// ent#245: one loading flag drives both chart zones' ScanlineReveal — the
// store only enters 'loading' when there is no cache, so background
// refreshes never re-enter the loading state (§6: refresh is invisible).
const chartsLoading = computed(() => !analytics.value && analyticsPending.value)

const activityDays = computed(() => {
  const timeline = analytics.value?.timeline || []
  const days = timeline.slice(-14).map((d) => {
    let sched = 0
    let man = 0
    let ext = 0
    for (const [bucket, n] of Object.entries(d.by_type || {})) {
      const g = BUCKET_GROUPS[bucket] || 'man'
      if (g === 'sched') sched += n
      else if (g === 'ext') ext += n
      else man += n
    }
    return { date: d.date, total: sched + man + ext, sched, man, ext }
  })
  const maxDay = Math.max(1, ...days.map((d) => d.total))
  const scale = 30 / maxDay
  for (const d of days) {
    d.schedPx = d.sched ? Math.max(2, Math.round(d.sched * scale)) : 0
    d.manPx = d.man ? Math.max(2, Math.round(d.man * scale)) : 0
    d.extPx = d.ext ? Math.max(2, Math.round(d.ext * scale)) : 0
  }
  return days
})

const activityTotal = computed(() => analytics.value?.total_executions ?? 0)

// The shape an activity chart takes once there is something to chart.
const GHOST_BARS = [7, 11, 9, 14, 11, 17, 13, 19, 15, 22, 17, 24, 20, 26]

const contextMax = computed(() => ctxStats.value?.contextMax || 200000)

// Live context level drives the color + headline; per-day analytics draw the line.
const contextHeadline = computed(() => {
  if (!isRunning.value) return null
  const pct = ctxStats.value?.contextPercent
  if (pct == null) return null
  const rounded = Math.round(pct)
  // 0% with no daily history means "nothing tracked yet" — show the empty
  // dash rather than a numeric zero over a bare baseline.
  if (rounded === 0 && contextSeries.value.length === 0) return null
  return rounded
})

const contextLevelClass = computed(() => {
  const p = contextHeadline.value ?? contextSeries.value.at(-1)?.pct ?? 0
  return p >= 85 ? 'hot' : p >= 60 ? 'mid' : 'info'
})

const contextSeries = computed(() => {
  const timeline = analytics.value?.timeline || []
  return timeline
    .slice(-7)
    .filter((d) => d.context_avg != null)
    .map((d) => ({ pct: Math.min(100, Math.round((d.context_avg / contextMax.value) * 100)) }))
})

const contextPoints = computed(() => {
  const series = contextSeries.value
  if (!isRunning.value || series.length < 2) return null
  const W = 160
  const H = 32
  const n = series.length
  const pts = series.map((s, i) => [
    Math.round((i / (n - 1)) * W * 10) / 10,
    Math.round((H - 3 - (s.pct / 100) * (H - 8)) * 10) / 10,
  ])
  return {
    line: pts.map((p) => `${p[0]},${p[1]}`).join(' '),
    area: `M0,${H} L` + pts.map((p) => `${p[0]},${p[1]}`).join(' L') + ` L${W},${H} Z`,
    lastX: pts[n - 1][0],
    lastY: pts[n - 1][1],
  }
})

const contextTooltip = computed(() => {
  const used = ctxStats.value?.contextUsed
  if (used == null) return 'Avg context per day, last 7 days'
  return `Avg context per day, last 7 days — now ${Math.round(used / 1000)}k / ${Math.round(contextMax.value / 1000)}k tokens`
})

// --- Zone 4: success + stats (24h window) ---
const hasTasks = computed(() => (stats.value?.taskCount || 0) > 0)

// Loaded, and nothing to show: no run in the chart's window and no context
// history. The charts then draw their own outline instead of a flat line.
const quiet = computed(() => !!analytics.value && activityTotal.value === 0 && !contextPoints.value && !hasTasks.value)
const quietWords = computed(() => {
  const made = Date.parse(props.agent?.created || props.agent?.created_at || '')
  const recent = Number.isFinite(made) && (props.now || Date.now()) - made < 14 * 86400000
  return recent ? 'Waiting for its first run' : 'No runs in 14 days'
})
// #5127: null while no run in the window has finished; the row then reads "—".
const successRate = computed(() => ratePercent(stats.value?.successRate))
const successClass = computed(() =>
  successRate.value >= 90 ? 'ok' : successRate.value >= 50 ? 'mid' : 'bad'
)

const lastExecutionDisplay = computed(() => {
  const at = stats.value?.lastExecutionAt
  if (!at) return ''
  const diffMs = props.now - new Date(at).getTime()
  const mins = Math.floor(diffMs / 60000)
  if (mins < 1) return 'just now'
  if (mins < 60) return `${mins}m ago`
  const hours = Math.floor(mins / 60)
  if (hours < 24) return `${hours}h ago`
  return `${Math.floor(hours / 24)}d ago`
})

// --- Zone 5: actions ---
const autonomyLoading = ref(false)
const runningLoading = computed(() => networkStore.isTogglingRunning(name.value))

function viewDetails() {
  if (isSystemAgent.value) router.push('/system-agent')
  else router.push(`/agents/${name.value}`)
}

async function handleRunningToggle() {
  if (runningLoading.value || isSystemAgent.value) return
  await networkStore.toggleAgentRunning(name.value)
}

async function handleAutonomyToggle() {
  if (autonomyLoading.value || isSystemAgent.value) return
  autonomyLoading.value = true
  try {
    await networkStore.toggleAutonomy(name.value)
  } finally {
    autonomyLoading.value = false
  }
}

// Ask the grid store for analytics whenever the tile is (re)shown — the
// store dedupes and serves cache instantly, so this is cheap.
watch(
  name,
  (n) => {
    if (n) gridStore.hydrate(n)
  },
  { immediate: true }
)
</script>

<style scoped>
/*
 * Tile visual spec from the trinity-enterprise#47 design of record.
 * Color tokens (--gv-*) are defined once on the FleetGrid root (light +
 * dark) and inherited here via CSS custom-property cascade.
 */
.gtile {
  height: 100%;
  padding: 13px 15px 12px 40px; /* left pad clears the half-inset avatar */
  display: flex;
  flex-direction: column;
  justify-content: space-between;
  user-select: none;
  -webkit-user-select: none;
}

/* PROTOTYPE org overlay: colored department ribbon on the tile's left edge */
.dept-ribbon {
  position: absolute;
  left: 0;
  top: 12px;
  bottom: 12px;
  width: 3px;
  border-radius: 0 3px 3px 0;
  pointer-events: none;
}

.gtile-avatar {
  position: absolute;
  left: 0;
  top: 12px;
  transform: translateX(-50%);
  z-index: 3;
}

/* Zone 1 */
.t-idrow {
  display: flex;
  align-items: center;
  gap: 10px;
  min-width: 0;
}
.t-id {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 1px;
}
.t-nameline {
  display: flex;
  align-items: center;
  gap: 7px;
  min-width: 0;
}
.t-name {
  font-size: 14.5px;
  font-weight: 700;
  color: var(--gv-text);
  letter-spacing: -0.005em;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
  cursor: pointer;
}
.t-name:hover {
  color: var(--gv-blue);
  text-decoration: underline;
}
.sys-badge {
  flex: none;
  font-size: 9px;
  font-weight: 600;
  border-radius: 4px;
  padding: 1px 5px;
  background: var(--gv-badge-sys-bg);
  color: var(--gv-badge-sys-tx);
}
/* ent#139 — skill-runner agent class. Same shape as .sys-badge so the two
   variants read as one family; own palette vars (defined per theme in
   FleetGrid.vue) so it is distinguishable in light AND dark. */
.runner-badge {
  flex: none;
  font-size: 9px;
  font-weight: 600;
  border-radius: 4px;
  padding: 1px 5px;
  letter-spacing: 0.02em;
  background: var(--gv-badge-runner-bg);
  color: var(--gv-badge-runner-tx);
}
.ring-runner {
  border-color: var(--gv-ring-runner);
}
.t-repo {
  display: flex;
  align-items: center;
  gap: 4px;
  font-size: 10.5px;
  color: var(--gv-muted);
  min-width: 0;
}
.t-repo svg {
  width: 11px;
  height: 11px;
  fill: currentColor;
  flex: none;
}
.t-repo.local {
  color: var(--gv-ghost);
}
.t-repo span {
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
/* #2358 — the slug on the identity meta line.
   Its own ellipsis rule: `.t-repo span` targets `span` only, so a `code` would
   otherwise overrun. `flex: none` + a max-width so a long slug cannot paint
   over the repo text, which keeps at least ~45% of the line.
   Its own `color` (not inherited): `.t-repo.local` ghosts the whole line for an
   agent with no repo, and the identity is not decoration.
   `user-select: all` against `.gtile`'s `user-select: none` — the slug must be
   copyable in ONE click (§1.3.1 FR-4), and `text` would take a single
   hyphenated segment on a double-click. */
.t-slug {
  flex: none;
  max-width: 55%;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
  font-family: ui-monospace, 'SF Mono', Menlo, Consolas, monospace;
  color: var(--gv-muted);
  user-select: all;
  -webkit-user-select: all;
  cursor: text;
}
.t-sep {
  flex: none;
  color: var(--gv-ghost);
}
.t-staterow {
  flex: none;
  display: flex;
  align-items: center;
  gap: 6px;
  align-self: flex-start;
  padding-top: 2px;
}
.t-state {
  font-size: 10.5px;
  font-weight: 500;
  color: var(--gv-green-text);
}
.t-state.off {
  color: var(--gv-faint);
}
.t-dot {
  width: 10px;
  height: 10px;
  border-radius: 50%;
  flex: none;
  background: var(--gv-faint);
}
.t-dot.green {
  background: var(--gv-dot-active);
}
.t-dot.active {
  background: var(--gv-dot-active);
  animation: gtile-active-pulse 0.8s ease-in-out infinite;
  box-shadow: 0 0 8px 2px rgba(16, 185, 129, 0.6);
}
@keyframes gtile-active-pulse {
  0%, 100% { transform: scale(1); opacity: 1; box-shadow: 0 0 8px 2px rgba(16, 185, 129, 0.6); }
  50% { transform: scale(1.3); opacity: 0.8; box-shadow: 0 0 16px 4px rgba(16, 185, 129, 0.9); }
}

/* Zone 2: chips */
.t-chips {
  display: flex;
  align-items: center;
  gap: 5px;
  min-width: 0;
  overflow: hidden;
}
.chip {
  flex: none;
  display: inline-flex;
  align-items: center;
  gap: 4px;
  font-size: 9.5px;
  font-weight: 600;
  border-radius: 5px;
  padding: 2px 7px;
  white-space: nowrap;
  border: 1px solid transparent;
}
.chip.calm {
  background: var(--gv-seg-bg);
  color: var(--gv-muted);
  border-color: var(--gv-border);
  font-weight: 500;
}
.chip.work {
  background: color-mix(in srgb, var(--gv-green) 12%, transparent);
  color: var(--gv-green-text);
}
.chip.warn {
  background: var(--gv-badge-warn-bg);
  color: var(--gv-badge-warn-tx);
}
.chip.crit {
  background: color-mix(in srgb, var(--gv-red) 12%, transparent);
  color: var(--gv-red-text);
}
/* A scaled glyph must not grow the chip: it keeps the strip's height fixed. */
.chip-icon {
  display: inline-flex;
  align-items: center;
  height: 11px;
  line-height: 1;
}
.chip-icon-x15 { font-size: 1.5em; }
.chip-icon-x2 {
  font-size: 2em;
  /* The fallback font draws ⟳'s ink below its box centre; measured 1.5px low at 2x, 0 after this. */
  position: relative;
  top: -0.09em;
}
.chip .tmr {
  font-variant-numeric: tabular-nums;
}

/* Zone 3: charts */
.t-charts {
  display: flex;
  gap: 14px;
}
.mini {
  flex: 1;
  min-width: 0;
}
.mini .mlbl {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  font-size: 9px;
  font-weight: 600;
  letter-spacing: 0.07em;
  text-transform: uppercase;
  color: var(--gv-faint);
  margin-bottom: 3px;
}
.mini .mlbl b {
  font-size: 10.5px;
  font-weight: 600;
  letter-spacing: 0;
}
.mini .mlbl b.info { color: var(--gv-blue); }
.mini .mlbl b.mid { color: var(--gv-yellow-text); }
.mini .mlbl b.hot { color: var(--gv-red-text); }
.mini .mlbl b.na { color: var(--gv-faint); }
.chartbox {
  height: 32px;
  position: relative;
}
/* ent#245: the chart zones' ScanlineReveal rides the grid's own palette
   (already theme-aware via FleetGrid's --gv-* definitions) instead of the
   primitive's Tailwind-token defaults. Three-class specificity so this beats
   the component's own `.dark .scanline` override regardless of stylesheet
   injection order. */
.t-charts .mini .scanline {
  --scan-core: var(--gv-blue);
  --scan-track: var(--gv-bar-track);
}

.stack {
  display: flex;
  align-items: flex-end;
  gap: 2px;
  height: 32px;
}
.stack .col {
  flex: 1;
  display: flex;
  flex-direction: column-reverse;
  gap: 1px;
  min-width: 3px;
}
.stack .col:not(:last-child) {
  opacity: 0.82;
}
.stack .col i {
  display: block;
  border-radius: 1px;
}
.stack .col i.bs { background: var(--gv-bk-sched); }
.stack .col i.bm { background: var(--gv-bk-man); }
.stack .col i.be { background: var(--gv-bk-ext); }
/* faint baseline stub for a day with zero executions */
.stack .col i.stub {
  height: 2px;
  background: var(--gv-bar-track);
  opacity: 0.7;
}
/* the chart to come: dashed outlines, never filled, so it cannot read as data */
.stack.ghost .col {
  opacity: 1;
}
.stack.ghost .col i.gb {
  border: 1px dashed var(--gv-bar-track);
  border-bottom-style: solid;
  border-radius: 2px;
  background: transparent;
}
.ctxghost {
  fill: none;
  stroke: var(--gv-bar-track);
  stroke-width: 1.6;
  stroke-dasharray: 3 4;
  stroke-linecap: round;
  vector-effect: non-scaling-stroke;
}
.stack.flat {
  align-items: center;
}
.stack.flat .flatline {
  height: 2px;
  width: 100%;
  background: var(--gv-bar-track);
  border-radius: 2px;
}

.ctxsvg {
  width: 100%;
  height: 100%;
  display: block;
  overflow: visible;
}
.ctxline {
  fill: none;
  stroke-width: 1.8;
  vector-effect: non-scaling-stroke;
}
.ctxline.info { stroke: var(--gv-blue); }
.ctxline.mid { stroke: var(--gv-yellow); }
.ctxline.hot { stroke: var(--gv-red); }
.ctxarea.info { fill: var(--gv-blue); opacity: 0.13; }
.ctxarea.mid { fill: var(--gv-yellow); opacity: 0.15; }
.ctxarea.hot { fill: var(--gv-red); opacity: 0.13; }
.ctxdot.info { fill: var(--gv-blue); }
.ctxdot.mid { fill: var(--gv-yellow); }
.ctxdot.hot { fill: var(--gv-red); }
/* empty context state: baseline at the bottom (mid-height read as a divider) */
.ctxflat {
  height: 2px;
  width: 100%;
  background: var(--gv-bar-track);
  border-radius: 2px;
  position: absolute;
  bottom: 3px;
  opacity: 0.7;
}

/* Zone 4: success + stats */
.t-statrow {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
}
.sucmini {
  display: flex;
  align-items: center;
  gap: 6px;
  flex: none;
}
.sucmini .slbl {
  font-size: 9px;
  font-weight: 600;
  letter-spacing: 0.07em;
  text-transform: uppercase;
  color: var(--gv-faint);
}
.sucmini .sbar {
  width: 52px;
  height: 5px;
  border-radius: 999px;
  background: var(--gv-bar-track);
  overflow: hidden;
}
.sucmini .sbar i {
  display: block;
  height: 100%;
  border-radius: 999px;
}
.sucmini .sbar i.ok { background: var(--gv-green); }
.sucmini .sbar i.mid { background: var(--gv-yellow); }
.sucmini .sbar i.bad { background: var(--gv-red); }
.sucmini b {
  font-size: 10.5px;
  font-weight: 600;
}
.sucmini b.ok { color: var(--gv-green-text); }
.sucmini b.mid { color: var(--gv-yellow-text); }
.sucmini b.bad { color: var(--gv-red-text); }
.sucmini b.na {
  color: var(--gv-faint);
  font-weight: 500;
}
.t-stats {
  font-size: 10.5px;
  color: var(--gv-muted);
  text-align: right;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
  font-variant-numeric: tabular-nums;
}
.t-stats b {
  color: var(--gv-text);
  font-weight: 600;
}
.t-stats .dim {
  color: var(--gv-ghost);
}
.t-stats.empty {
  color: var(--gv-faint);
}

/* Zone 5: actions */
.t-actions {
  display: flex;
  align-items: center;
  justify-content: space-between;
}
.tgl-group {
  display: flex;
  align-items: center;
  gap: 10px;
  font-size: 10px;
  color: var(--gv-faint);
}
.tgl-group label {
  display: flex;
  align-items: center;
  gap: 5px;
}
.t-sysnote {
  font-size: 10.5px;
  color: var(--gv-badge-sys-tx);
  font-weight: 500;
}
.t-btn {
  padding: 5px 14px;
  border-radius: 8px;
  background: var(--gv-btn-bg);
  color: var(--gv-btn-text);
  border: 1px solid var(--gv-btn-border);
  font-size: 11px;
  font-weight: 600;
  cursor: pointer;
  transition: background 0.15s ease;
  text-decoration: none;
}
.t-btn:hover {
  background: var(--gv-btn-bg-hover);
}
.t-btn:focus-visible {
  outline: 2px solid var(--gv-blue);
  outline-offset: 2px;
}
.t-btn.sys {
  background: var(--gv-sys-btn-bg);
  color: var(--gv-sys-btn-tx);
  border-color: var(--gv-sys-btn-bd);
}

@media (prefers-reduced-motion: reduce) {
  .t-dot.active {
    animation: none;
  }
}
</style>
