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
                    <tr><th class="py-1 pr-3 font-normal">Before</th><th class="py-1 pr-3 font-normal">Timeout</th><th class="py-1 pr-3 font-normal">If no answer</th><th class="py-1 font-normal">In this version</th></tr>
                  </thead>
                  <tbody class="text-gray-700 dark:text-gray-300">
                    <tr v-for="h in hookRows(a)" :key="h.site" :data-testid="`addon-hook-${a.id}-${h.site}`">
                      <td class="py-1 pr-3">{{ h.label }}</td>
                      <td class="py-1 pr-3 font-mono">{{ h.timeoutMs }} ms</td>
                      <td class="py-1 pr-3">
                        <BaseBadge :variant="h.risky ? 'danger' : 'neutral'" size="sm">{{ h.mode === 'fail_open' ? 'allow' : 'refuse' }}</BaseBadge>
                      </td>
                      <td class="py-1">{{ h.wired ? 'checked' : 'not wired yet' }}</td>
                    </tr>
                  </tbody>
                </table>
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
          <li v-for="line in capabilityLines(approving)" :key="line">{{ line }}</li>
        </ul>
        <p class="mt-3 text-xs text-gray-500 dark:text-gray-400">
          If the add-on later asks for more, it stops until you approve again. The approval is recorded in the audit log.
        </p>
        <div class="mt-5 flex justify-end gap-2">
          <BaseButton variant="secondary" @click="approveOpen = false">Cancel</BaseButton>
          <BaseButton variant="primary" :disabled="busyId === approving.id" data-testid="addon-approve-confirm" @click="confirmApprove">Approve and enable</BaseButton>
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
import InlineError from '../InlineError.vue'
import LoadFailed from '../LoadFailed.vue'
import AddonIcon from '../addons/AddonIcon.vue'
import AddonSettingsForm from '../addons/AddonSettingsForm.vue'
import { useAddonsStore } from '../../stores/addons'
import {
  addonHealthBadge,
  addonStateBadge,
  capabilityLines,
  hookRows,
  isAddonEnabled,
  needsApproval,
} from '../../utils/addons'

const store = useAddonsStore()
const selectedId = ref(null)
const selected = computed(() => store.addons.find((a) => a.id === selectedId.value && a.has_settings && isAddonEnabled(a)) || null)
const expanded = reactive({})
const rowError = reactive({})
const busyId = ref(null)
const approveOpen = ref(false)
const approving = ref(null)

function hasDetails(a) {
  return capabilityLines(a).length > 0 || !!a.events || (a.health?.checks?.length ?? 0) > 0 || !!a.trinity_version
}

async function setState(a, enabled) {
  busyId.value = a.id
  rowError[a.id] = ''
  try {
    await store.setAddonState(a.id, enabled)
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
    approving.value = a
    approveOpen.value = true
    return
  }
  return setState(a, true)
}

async function confirmApprove() {
  const a = approving.value
  if (!a) return
  if (await setState(a, true)) approveOpen.value = false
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
