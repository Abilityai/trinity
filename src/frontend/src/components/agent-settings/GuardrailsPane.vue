<template>
  <!--
    Settings › Guardrails — "What it may do" (trinity-enterprise#890).

    Everything that bounds the agent, read in one place: its tool access
    (trinity-enterprise#341 — the profile that sets read-only mode and the tools
    it can't use together), the guardrail rules
    and the self-change grants (ent#756) that used to head the flat Settings
    list, a count of the approval gates set on the Skills tab (ent#754) so the
    bound is visible where bounds are read, the autonomy switch, cross-model
    validation (entitled only) and the dispatch circuit breaker.

    Unprompted work is READ-ONLY until the autonomy dial (ent#641,
    abilityai/trinity#2984) merges: this pane renders what that PR ships and
    defines none of its semantics, so before it lands it shows the current
    switch and points at the header chip, which stays the control.
  -->
  <div class="space-y-6">
    <!-- trinity-enterprise#341: which tools it may use — read-only mode is one profile. -->
    <ToolAccessSection
      :agent-name="agentName"
      :is-system="isSystem"
      :notify="notify"
      :current-profile="toolAccessProfile"
      @saved="onToolAccessSaved"
    />

    <SettingsSection title="Bounds">
      <SettingRow
        label="Guardrail rules"
        hint="Hard limits the runtime enforces on every run, whatever the instructions say. Blank means the platform default."
        testid="guardrails-rules"
      >
        <template #value>
          <span v-if="rules.state === 'loading'" class="block h-3 w-40 rounded bg-gray-200 dark:bg-gray-750 animate-pulse motion-reduce:animate-none" aria-busy="true"><span class="sr-only">Loading rules…</span></span>
          <span v-else-if="rules.state === 'failed'" class="text-[12.5px] text-gray-600 dark:text-gray-400">Couldn't load the rules.</span>
          <span v-else class="text-[12.5px] tabular-nums text-gray-700 dark:text-gray-300">{{ rulesSummary }}</span>
        </template>
        <!-- trinity-enterprise#1512: Gemini CLI and Codex have no turn cap; the
             read names the runtime so the summary never reads as enforced. -->
        <template v-if="turnLimitNote" #hint>
          <p class="mt-1 text-[12.5px] text-gray-600 dark:text-gray-400" data-testid="guardrails-turn-limit-note">{{ turnLimitNote }}</p>
        </template>
        <template #action>
          <BaseButton variant="secondary" size="sm" :aria-expanded="String(rulesOpen)" @click="rulesOpen = !rulesOpen">
            {{ rulesOpen ? 'Close' : 'Manage rules' }}
          </BaseButton>
        </template>
        <template v-if="rulesOpen" #editor>
          <GuardrailsPanel :key="rulesKey" :agent-name="agentName" :runtime="runtime" :notify="notify" embedded @saved="onRulesSaved" />
        </template>
      </SettingRow>

      <div v-if="!grantsStore.hidden" class="px-4 py-3" data-testid="guardrails-self-change">
        <p class="text-sm font-medium text-gray-900 dark:text-gray-100">Permissions to change itself</p>
        <p class="mt-0.5 mb-3 text-[12.5px] text-gray-600 dark:text-gray-400">
          What this agent may change about itself and other agents on its own. Each one is off until an
          instance admin turns it on.
        </p>
        <SelfChangePermissionsPanel :agent-name="agentName" embedded />
      </div>

      <SettingRow
        label="Skills that need approval"
        hint="Set per skill on the Skills tab. A gated skill waits for a person before it runs."
        testid="guardrails-gated-skills"
      >
        <template #value>
          <span v-if="gates.state === 'loading'" class="block h-3 w-16 rounded bg-gray-200 dark:bg-gray-750 animate-pulse motion-reduce:animate-none" aria-busy="true"><span class="sr-only">Loading approval gates…</span></span>
          <span v-else-if="gates.state === 'failed'" class="text-[12.5px] text-gray-600 dark:text-gray-400">Couldn't load the gates.</span>
          <span v-else class="text-sm tabular-nums text-gray-900 dark:text-gray-100" data-testid="guardrails-gated-count">
            {{ gatedCount === 0 ? 'None gated' : `${gatedCount} gated` }}
          </span>
        </template>
        <template #action>
          <BaseButton variant="secondary" size="sm" @click="$emit('navigate-tab', 'skills')">Open Skills</BaseButton>
        </template>
      </SettingRow>
    </SettingsSection>

    <!-- trinity-enterprise#1637: commands that run in every conversation. Where
         the owner can allow commands; absent elsewhere. -->
    <AllowedCommandsSection
      v-if="allowedCommandsEntitled && !isSystem"
      :agent-name="agentName"
      :runtime="runtime"
      :notify="notify"
    />

    <!-- trinity-enterprise#1636: what the owner keeps for themselves. A stored
         list always binds, so without the setting it is still shown, to remove. -->
    <DeniedAccessSection
      v-if="!isSystem"
      :agent-name="agentName"
      :offered="deniedAccessEntitled"
      :notify="notify"
    />

    <SettingsSection
      v-if="!isSystem"
      title="Unprompted work"
      description="Whether the agent acts on its own — runs its schedules and follows up without being asked."
    >
      <SettingRow
        label="Autonomy"
        hint="Flip it with the Autonomy chip in the page header; it is an operating mode, switched like Start and Stop."
        testid="guardrails-autonomy"
      >
        <template #badge>
          <BaseBadge variant="neutral" size="sm">read-only here</BaseBadge>
        </template>
        <template #value>
          <BaseBadge :variant="autonomyEnabled ? 'autonomous' : 'neutral'" size="sm" dot>
            {{ autonomyEnabled ? 'On' : 'Off' }}
          </BaseBadge>
        </template>
      </SettingRow>
      <p class="px-4 py-3 text-[12.5px] text-gray-600 dark:text-gray-400">
        The autonomy dial — an instance level, and each kind of ask graduated, on request or held — lands here
        when it ships. Until then this row shows the switch as it is.
      </p>
    </SettingsSection>

    <SettingsSection v-if="crossModelEntitled" title="Checks">
      <CrossModelValidationPanel :agent-name="agentName" embedded />
    </SettingsSection>

    <SettingsSection title="Reliability" description="What happens when runs keep failing.">
      <div class="px-4 py-3">
        <p class="text-sm font-medium text-gray-900 dark:text-gray-100">Dispatch circuit breaker</p>
        <p class="mt-0.5 mb-3 text-[12.5px] text-gray-600 dark:text-gray-400">
          Fast-fails new tasks while the agent keeps failing on auth or billing, instead of burning retries, until it recovers.
        </p>
        <ReliabilityPanel :agent-name="agentName" :notify="notify" embedded />
      </div>
    </SettingsSection>

    <!-- trinity-enterprise#1022: keep this one agent out of retrieval memory. -->
    <SettingsSection title="Memory" description="What this agent carries from one run to the next.">
      <RetrievalMemoryToggle :agent-name="agentName" :notify="notify" />
      <!-- trinity-enterprise#1028: the owner's search over the same store the agent recalls from. -->
      <div class="px-4 py-3">
        <RetrievalMemorySearch :agent-name="agentName" :notify="notify" />
      </div>
      <!-- trinity-enterprise#962: what the agent remembers about each person, with Undo. -->
      <div class="px-4 py-3">
        <PersonMemorySection :agent-name="agentName" :notify="notify" />
      </div>
    </SettingsSection>

    <!-- trinity-enterprise#165 S4: what the guardrails refused or hid, last 24 h.
         Last in the pane, so its bounded list never moves the sections above. -->
    <GuardrailEventsSection :agent-name="agentName" :runtime="runtime" :is-system="isSystem" />
  </div>
</template>

<script setup>
import { ref, reactive, computed, watch, onMounted } from 'vue'
import { useAgentsStore } from '../../stores/agents'
import { useCapabilityGrantsStore } from '../../stores/capabilityGrants'
import { useSkillGatesStore } from '../../stores/skillGates'
import { useEnterpriseStore } from '../../stores/enterprise'
import { useAgentRestartStore } from '../../stores/agentRestart'
import SettingsSection from './SettingsSection.vue'
import SettingRow from './SettingRow.vue'
import RetrievalMemoryToggle from './RetrievalMemoryToggle.vue'
import RetrievalMemorySearch from './RetrievalMemorySearch.vue'
import PersonMemorySection from './PersonMemorySection.vue'
import BaseButton from '../base/BaseButton.vue'
import BaseBadge from '../base/BaseBadge.vue'
import GuardrailsPanel from '../GuardrailsPanel.vue'
import ToolAccessSection from './ToolAccessSection.vue'
import AllowedCommandsSection from './AllowedCommandsSection.vue'
import DeniedAccessSection from './DeniedAccessSection.vue'
import SelfChangePermissionsPanel from '../settings/SelfChangePermissionsPanel.vue'
import CrossModelValidationPanel from '../CrossModelValidationPanel.vue'
import ReliabilityPanel from '../ReliabilityPanel.vue'
import GuardrailEventsSection from './GuardrailEventsSection.vue'

const props = defineProps({
  agentName: { type: String, required: true },
  autonomyEnabled: { type: Boolean, default: false },
  isSystem: { type: Boolean, default: false },
  notify: { type: Function, default: null },
  // trinity-enterprise#341: the page's copy of the profile (the header toggle).
  toolAccessProfile: { type: String, default: '' },
  // trinity-enterprise#165 S4: the agent's runtime, for the "no hooks" notice.
  runtime: { type: String, default: '' },
})
const emit = defineEmits(['navigate-tab', 'tool-access-saved'])

const agentsStore = useAgentsStore()
const grantsStore = useCapabilityGrantsStore()
const gatesStore = useSkillGatesStore()
const enterprise = useEnterpriseStore()
const restartStore = useAgentRestartStore()

const crossModelEntitled = computed(() => enterprise.isEntitled('cross_model_validation'))
const allowedCommandsEntitled = computed(() => enterprise.isEntitled('allowed_commands'))
const deniedAccessEntitled = computed(() => enterprise.isEntitled('denied_access'))

// ---- guardrail rules summary ------------------------------------------------
const rulesOpen = ref(false)
const rules = reactive({ state: 'loading', data: null })
// GET /guardrails `run_limits` (trinity-enterprise#1512): null on an enforcing runtime.
const runLimits = ref(null)
const turnLimitNote = computed(() =>
  runLimits.value && runLimits.value.turn_limit_enforced === false ? runLimits.value.note || null : null)
const rulesSummary = computed(() => {
  const g = rules.data || {}
  const chat = g.max_turns_chat ?? 'default'
  const task = g.max_turns_task ?? 'default'
  return `Max turns: chat ${chat} · task ${task}`
})
async function loadRules() {
  if (!rules.data) rules.state = 'loading'
  try {
    const r = await agentsStore.getGuardrails(props.agentName)
    rules.data = r?.guardrails || {}
    runLimits.value = r?.run_limits || null
    rules.state = 'loaded'
  } catch {
    if (!rules.data) rules.state = 'failed'
  }
}
function onRulesSaved(payload) {
  rules.data = payload
  rules.state = 'loaded'
  // The runtime reads guardrails at start, so the save waits for a restart —
  // which the page's one banner now says, instead of a line in this card.
  restartStore.report(props.agentName, 'guardrails', 'Guardrail rules', true)
}

// ---- tool access (trinity-enterprise#341) ------------------------------------
// The rules editor holds a copy of the stored guardrails from when it opened;
// a tool-access save rewrites that row, so the editor re-reads it.
const rulesKey = ref(0)
function onToolAccessSaved(view) {
  rulesKey.value += 1
  loadRules()
  // The page header's Read-only toggle reads the profile off the agent.
  emit('tool-access-saved', view)
}

// ---- gated skills (ent#754) ------------------------------------------------
const gates = reactive({ state: 'loading' })
const gatedCount = computed(() => gatesStore.gates.length)
async function loadGates() {
  gates.state = 'loading'
  await gatesStore.load(props.agentName)
  gates.state = gatesStore.hasLoaded ? 'loaded' : 'failed'
}

function loadAll() {
  rules.data = null
  loadRules()
  loadGates()
}
onMounted(loadAll)
watch(() => props.agentName, loadAll)
</script>
