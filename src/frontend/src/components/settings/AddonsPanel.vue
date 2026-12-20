<template>
  <!-- ADDON-001/002 — Settings › Add-ons. Lists what is installed (manifests in
       TRINITY_ADDONS_DIR) with its state, health and what it may do; an admin
       approves, enables or disables it here. Refused manifests are named with
       the reason. The tab is only offered when there is something to show. -->
  <div class="space-y-6" data-testid="addons-settings">
    <BaseCard flush>
      <div class="px-6 py-5">
        <h3 class="text-lg font-medium text-gray-900 dark:text-gray-100">Add-ons</h3>
        <p class="mt-1 text-sm text-gray-500 dark:text-gray-400">
          Services installed beside Trinity that report into it. An add-on is installed by its own installer, which
          places a manifest in the add-ons directory. An add-on that asks to receive events, check actions before they
          happen, offer tools to agents, publish reports or stop the platform does nothing until you approve it here.
        </p>

        <LoadFailed
          v-if="store.loadError && !store.hasLoaded"
          class="mt-4"
          dense
          title="Couldn't load add-ons"
          message="The list of installed add-ons could not be read."
          :detail="store.loadError"
          @retry="store.fetchAddons({ force: true })"
        />

        <ul v-else class="mt-4 divide-y divide-gray-200 rounded-md border border-gray-200 dark:divide-gray-750 dark:border-gray-750">
          <li v-for="a in store.addons" :key="a.id" class="px-4 py-3" :data-testid="`addon-row-${a.id}`">
            <div class="flex flex-wrap items-center gap-3">
              <span class="flex h-9 w-9 items-center justify-center rounded-md bg-gray-100 text-gray-700 dark:bg-gray-750 dark:text-gray-300">
                <AddonIcon :name="a.icon" class="h-5 w-5" />
              </span>
              <div class="min-w-0 flex-1">
                <p class="flex flex-wrap items-center gap-2 text-sm font-medium text-gray-900 dark:text-gray-100">
                  {{ a.name }}
                  <span class="font-mono text-xs font-normal text-gray-500 dark:text-gray-400">v{{ a.version }}</span>
                  <BaseBadge :variant="addonStateBadge(a.state).variant" size="sm" :data-testid="`addon-state-${a.id}`">
                    {{ addonStateBadge(a.state).label }}
                  </BaseBadge>
                  <BaseBadge
                    v-if="addonHealthBadge(a.health)"
                    :variant="addonHealthBadge(a.health).variant"
                    size="sm"
                    dot
                    :data-testid="`addon-health-${a.id}`"
                  >{{ addonHealthBadge(a.health).label }}</BaseBadge>
                </p>
                <p v-if="a.description" class="mt-0.5 text-xs text-gray-500 dark:text-gray-400">{{ a.description }}</p>
                <p v-if="a.state_reason && a.state !== 'enabled'" class="mt-0.5 text-xs text-gray-600 dark:text-gray-300">{{ a.state_reason }}</p>
              </div>
              <div class="flex shrink-0 items-center gap-2">
                <BaseButton
                  v-if="hasDetails(a)"
                  variant="ghost"
                  size="sm"
                  :aria-expanded="expanded[a.id] ? 'true' : 'false'"
                  :data-testid="`addon-details-toggle-${a.id}`"
                  @click="expanded[a.id] = !expanded[a.id]"
                >Details</BaseButton>
                <BaseButton
                  v-if="a.has_settings && isAddonEnabled(a)"
                  :variant="selectedId === a.id ? 'primary' : 'secondary'"
                  size="sm"
                  :aria-pressed="selectedId === a.id ? 'true' : 'false'"
                  @click="selectedId = a.id"
                >Settings</BaseButton>
                <router-link
                  v-if="isAddonEnabled(a) && (a.panels.length || a.actions.length)"
                  :to="`/addons/${a.id}`"
                  class="rounded-md px-2.5 py-1 text-[12.5px] font-medium text-action-primary-600 hover:bg-gray-100 hover:text-action-primary-700 focus:outline-none focus-visible:ring-2 focus-visible:ring-action-primary-500/40 dark:text-action-primary-400 dark:hover:bg-gray-750 dark:hover:text-action-primary-300"
                >Open page</router-link>
                <BaseButton
                  v-if="a.state !== 'incompatible'"
                  :variant="isAddonEnabled(a) ? 'secondary' : 'primary'"
                  size="sm"
                  :disabled="busyId === a.id"
                  :data-testid="`addon-toggle-${a.id}`"
                  @click="onToggle(a)"
                >{{ isAddonEnabled(a) ? 'Disable' : needsApproval(a) ? 'Review and approve' : 'Enable' }}</BaseButton>
              </div>
            </div>
            <InlineError v-if="rowError[a.id]" class="mt-2" :message="rowError[a.id]" />

            <div v-if="expanded[a.id]" class="mt-3 space-y-3 border-t border-gray-200 pt-3 text-xs dark:border-gray-750" :data-testid="`addon-details-${a.id}`">
              <div v-if="capabilityLines(a).length">
                <p class="font-medium text-gray-900 dark:text-gray-100">What it may do</p>
                <ul class="mt-1 list-disc space-y-0.5 pl-5 text-gray-600 dark:text-gray-300">
                  <li v-for="line in capabilityLines(a)" :key="line">{{ line }}</li>
                </ul>
              </div>
              <div v-if="hookRows(a).length">
                <p class="font-medium text-gray-900 dark:text-gray-100">Policy hooks</p>
                <table class="mt-1 w-full text-left">
                  <thead class="text-gray-500 dark:text-gray-400">
                    <tr><th class="py-1 pr-3 font-normal">Before</th><th class="py-1 pr-3 font-normal">Mode</th><th class="py-1 pr-3 font-normal">Timeout</th><th class="py-1 pr-3 font-normal">If no answer</th><th class="py-1 font-normal">In this version</th></tr>
                  </thead>
                  <tbody class="text-gray-700 dark:text-gray-300">
                    <tr v-for="h in hookRows(a)" :key="h.site" :data-testid="`addon-hook-${a.id}-${h.site}`">
                      <td class="py-1 pr-3">{{ h.label }}</td>
                      <td class="py-1 pr-3">
                        <span class="inline-flex items-center gap-2">
                          <BaseBadge :variant="h.enforce ? 'warning' : 'neutral'" size="sm">{{ h.enforce ? 'Enforce' : 'Observe' }}</BaseBadge>
                          <BaseToggle
                            v-if="isAddonEnabled(a)"
                            :model-value="h.enforce"
                            :disabled="busyId === a.id"
                            :aria-label="`Enforce the hook before ${h.label}`"
                            :data-testid="`addon-hook-mode-${a.id}-${h.site}`"
                            @update:model-value="(on) => onModeToggle(a, h, on)"
                          />
                        </span>
                      </td>
                      <td class="py-1 pr-3 font-mono">{{ h.timeoutMs }} ms</td>
                      <td class="py-1 pr-3">
                        <BaseBadge :variant="h.risky ? 'danger' : 'neutral'" size="sm">{{ h.mode === 'fail_open' ? 'allow' : 'refuse' }}</BaseBadge>
                      </td>
                      <td class="py-1">{{ h.wired ? 'checked' : 'not wired yet' }}</td>
                    </tr>
                  </tbody>
                </table>
                <p class="mt-1 text-gray-500 dark:text-gray-400">
                  Observe records each decision in the audit log and never blocks; enforce lets the add-on refuse.
                </p>
                <template v-for="h in hookRows(a)" :key="`obs-${h.site}`">
                  <p v-if="h.observed" class="mt-0.5 text-gray-600 dark:text-gray-300" :data-testid="`addon-hook-observed-${a.id}-${h.site}`">
                    {{ h.label }}: {{ h.observed }}
                  </p>
                </template>
              </div>
              <div v-if="a.events">
                <p class="font-medium text-gray-900 dark:text-gray-100">Events</p>
                <p class="mt-1 text-gray-600 dark:text-gray-300">
                  {{ a.events.types.map((t) => t.type + (t.wired ? '' : ' (not wired yet)')).join(', ') }}
                </p>
                <p class="mt-0.5 text-gray-500 dark:text-gray-400">
                  Delivered {{ a.events.delivered }} · failed {{ a.events.failed }} · dropped {{ a.events.dropped }}
                  <span v-if="a.events.last_error"> · last error: {{ a.events.last_error }}</span>
                </p>
              </div>
              <div v-if="a.health && a.health.checks && a.health.checks.length">
                <p class="font-medium text-gray-900 dark:text-gray-100">Health checks</p>
                <ul class="mt-1 space-y-0.5 text-gray-600 dark:text-gray-300">
                  <li v-for="c in a.health.checks" :key="c.name">{{ c.name }}: {{ c.status }}<span v-if="c.message"> — {{ c.message }}</span></li>
                </ul>
              </div>
              <p v-if="a.health && a.health.compliance" class="text-gray-600 dark:text-gray-300">
                Compliance: {{ a.health.compliance.status }}<span v-if="a.health.compliance.summary"> — {{ a.health.compliance.summary }}</span>
              </p>
              <p v-if="a.trinity_version" class="text-gray-500 dark:text-gray-400">Needs Trinity {{ a.trinity_version }}</p>
            </div>
          </li>
          <li
            v-for="e in store.errors"
            :key="`err-${e.file}`"
            class="flex items-start gap-3 px-4 py-3"
            :data-testid="`addon-refused-${e.file}`"
          >
            <BaseBadge variant="warning" size="sm">Refused</BaseBadge>
            <div class="min-w-0">
              <p class="font-mono text-xs text-gray-900 dark:text-gray-100">{{ e.file }}</p>
              <p class="mt-0.5 break-words text-xs text-gray-600 dark:text-gray-300">{{ e.error }}</p>
            </div>
          </li>
        </ul>
      </div>
    </BaseCard>

    <BaseCard v-if="selected" flush>
      <div class="px-6 py-5">
        <h3 class="text-lg font-medium text-gray-900 dark:text-gray-100">{{ selected.name }} settings</h3>
        <p class="mt-1 text-sm text-gray-500 dark:text-gray-400">
          Saved changes go to the add-on, which applies them. Each change is recorded in the audit log.
        </p>
        <div class="mt-5">
          <AddonSettingsForm :key="selected.id" :addon-id="selected.id" />
        </div>
      </div>
    </BaseCard>

    <BaseModal v-model="approveOpen" aria-label="Approve add-on">
      <div v-if="approving" data-testid="addon-approve-modal">
        <h3 class="text-lg font-medium text-gray-900 dark:text-gray-100">Approve {{ approving.name }}?</h3>
        <p class="mt-1 text-sm text-gray-500 dark:text-gray-400">Approving lets it:</p>
        <ul class="mt-2 list-disc space-y-1 pl-5 text-sm text-gray-700 dark:text-gray-300">
          <li v-for="line in capabilityLines(approvingWithModes)" :key="line">{{ line }}</li>
        </ul>
        <div v-if="(approving.policy_hooks || []).length" class="mt-3 space-y-2">
          <p class="text-sm font-medium text-gray-900 dark:text-gray-100">Policy hooks start in observe mode</p>
          <p class="text-xs text-gray-500 dark:text-gray-400">Observe records each decision and never blocks. Turn on enforce only for a hook you want to refuse actions.</p>
          <BaseToggle
            v-for="h in approving.policy_hooks"
            :key="h.site"
            :model-value="approveModes[h.site] === 'enforce'"
            :label="`Enforce before ${siteLabel(h.site)}`"
            :data-testid="`addon-approve-mode-${h.site}`"
            @update:model-value="(on) => (approveModes[h.site] = on ? 'enforce' : 'observe')"
          />
        </div>
        <p class="mt-3 text-xs text-gray-500 dark:text-gray-400">
          If the add-on later asks for more, it stops until you approve again. The approval is recorded in the audit log.
        </p>
        <div class="mt-5 flex justify-end gap-2">
          <BaseButton variant="secondary" @click="approveOpen = false">Cancel</BaseButton>
          <BaseButton variant="primary" :disabled="busyId === approving.id" data-testid="addon-approve-confirm" @click="confirmApprove">Approve and enable</BaseButton>
        </div>
      </div>
    </BaseModal>

    <BaseModal v-model="modeOpen" aria-label="Enforce policy hook">
      <div v-if="modeChange" data-testid="addon-mode-modal">
        <h3 class="text-lg font-medium text-gray-900 dark:text-gray-100">Enforce {{ modeChange.addon.name }} before {{ modeChange.hook.label }}?</h3>
        <p class="mt-1 text-sm text-gray-500 dark:text-gray-400">
          The add-on will be able to refuse {{ modeChange.hook.label }}. If it does not answer within {{ modeChange.hook.timeoutMs }} ms,
          the action is {{ modeChange.hook.mode === 'fail_open' ? 'allowed' : 'refused' }}. This re-approves the add-on and is recorded in the audit log.
        </p>
        <div class="mt-5 flex justify-end gap-2">
          <BaseButton variant="secondary" @click="modeOpen = false">Cancel</BaseButton>
          <BaseButton variant="primary" :disabled="busyId === modeChange.addon.id" data-testid="addon-mode-confirm" @click="confirmMode">Enforce</BaseButton>
        </div>
      </div>
    </BaseModal>
  </div>
</template>

<script setup>
import { computed, onMounted, reactive, ref, watch } from 'vue'
import BaseBadge from '../base/BaseBadge.vue'
import BaseButton from '../base/BaseButton.vue'
import BaseCard from '../base/BaseCard.vue'
import BaseModal from '../base/BaseModal.vue'
import BaseToggle from '../base/BaseToggle.vue'
import InlineError from '../InlineError.vue'
import LoadFailed from '../LoadFailed.vue'
import AddonIcon from '../addons/AddonIcon.vue'
import AddonSettingsForm from '../addons/AddonSettingsForm.vue'
import { useAddonsStore } from '../../stores/addons'
import {
  addonHealthBadge,
  addonStateBadge,
  capabilityLines,
  failureModeOverrides,
  hookModesFor,
  hookRows,
  isAddonEnabled,
  needsApproval,
  siteLabel,
} from '../../utils/addons'

const store = useAddonsStore()
const selectedId = ref(null)
const selected = computed(() => store.addons.find((a) => a.id === selectedId.value && a.has_settings && isAddonEnabled(a)) || null)
const expanded = reactive({})
const rowError = reactive({})
const busyId = ref(null)
const approveOpen = ref(false)
const approving = ref(null)
// The modes chosen in the approval dialog: every hook starts in observe.
const approveModes = reactive({})
const approvingWithModes = computed(() => approving.value && {
  ...approving.value,
  policy_hooks: (approving.value.policy_hooks || []).map((h) => ({ ...h, mode: approveModes[h.site] || 'observe' })),
})
const modeOpen = ref(false)
const modeChange = ref(null)

function hasDetails(a) {
  return capabilityLines(a).length > 0 || !!a.events || (a.health?.checks?.length ?? 0) > 0 || !!a.trinity_version
}

async function setState(a, enabled, hookFailureModes = null, hookModes = null) {
  busyId.value = a.id
  rowError[a.id] = ''
  try {
    await store.setAddonState(a.id, enabled, hookFailureModes, hookModes)
    return true
  } catch (e) {
    rowError[a.id] = e.message
    return false
  } finally {
    busyId.value = null
  }
}

function onToggle(a) {
  if (isAddonEnabled(a)) return setState(a, false)
  if (capabilityLines(a).length) {
    for (const k of Object.keys(approveModes)) delete approveModes[k]
    for (const h of a.policy_hooks || []) approveModes[h.site] = 'observe'
    approving.value = a
    approveOpen.value = true
    return
  }
  return setState(a, true)
}

async function confirmApprove() {
  const a = approving.value
  if (!a) return
  const modes = (a.policy_hooks || []).length ? { ...approveModes } : null
  if (await setState(a, true, null, modes)) approveOpen.value = false
}

// A mode change re-approves with the other hooks' modes and the admin's
// failure-mode overrides unchanged. Enforcing asks first; observing does not.
function onModeToggle(a, hook, on) {
  if (on) {
    modeChange.value = { addon: a, hook }
    modeOpen.value = true
    return
  }
  return setState(a, true, failureModeOverrides(a), hookModesFor(a, { [hook.site]: 'observe' }))
}

async function confirmMode() {
  const c = modeChange.value
  if (!c) return
  if (await setState(c.addon, true, failureModeOverrides(c.addon), hookModesFor(c.addon, { [c.hook.site]: 'enforce' }))) {
    modeOpen.value = false
  }
}

// Open on the first enabled add-on that has settings, so the form is one click away.
watch(
  () => store.addons,
  (list) => {
    if (!selected.value) selectedId.value = list.find((a) => a.has_settings && isAddonEnabled(a))?.id || null
  },
  { immediate: true },
)

onMounted(() => store.fetchAddons({ force: true }))
</script>
