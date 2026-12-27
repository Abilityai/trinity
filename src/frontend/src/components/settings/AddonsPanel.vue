<template>
  <!-- ADDON-001 — Settings › Add-ons. Lists what is installed (from manifests in
       TRINITY_ADDONS_DIR), names any manifest Trinity refused and why, and holds
       the selected add-on's settings form. The tab is only offered when there is
       something to show, so this never renders an empty list on its own. -->
  <div class="space-y-6" data-testid="addons-settings">
    <BaseCard flush>
      <div class="px-6 py-5">
        <h3 class="text-lg font-medium text-gray-900 dark:text-gray-100">Add-ons</h3>
        <p class="mt-1 text-sm text-gray-500 dark:text-gray-400">
          Services installed beside Trinity that report into it. An add-on is installed by its own installer, which
          places a manifest in the add-ons directory; Trinity draws what the add-on reports and forwards your changes to it.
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
          <li
            v-for="a in store.addons"
            :key="a.id"
            class="flex flex-wrap items-center gap-3 px-4 py-3"
            :data-testid="`addon-row-${a.id}`"
          >
            <span class="flex h-9 w-9 items-center justify-center rounded-md bg-gray-100 text-gray-700 dark:bg-gray-750 dark:text-gray-300">
              <AddonIcon :name="a.icon" class="h-5 w-5" />
            </span>
            <div class="min-w-0 flex-1">
              <p class="text-sm font-medium text-gray-900 dark:text-gray-100">
                {{ a.name }}
                <span class="ml-1 font-mono text-xs font-normal text-gray-500 dark:text-gray-400">v{{ a.version }}</span>
              </p>
              <p v-if="a.description" class="mt-0.5 text-xs text-gray-500 dark:text-gray-400">{{ a.description }}</p>
            </div>
            <div class="flex shrink-0 items-center gap-2">
              <BaseButton
                v-if="a.has_settings"
                :variant="selectedId === a.id ? 'primary' : 'secondary'"
                size="sm"
                :aria-pressed="selectedId === a.id ? 'true' : 'false'"
                @click="selectedId = a.id"
              >Settings</BaseButton>
              <router-link
                v-if="a.panels.length || a.actions.length"
                :to="`/addons/${a.id}`"
                class="rounded-md px-2.5 py-1 text-[12.5px] font-medium text-action-primary-600 hover:bg-gray-100 hover:text-action-primary-700 focus:outline-none focus-visible:ring-2 focus-visible:ring-action-primary-500/40 dark:text-action-primary-400 dark:hover:bg-gray-750 dark:hover:text-action-primary-300"
              >Open page</router-link>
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
  </div>
</template>

<script setup>
import { computed, onMounted, ref, watch } from 'vue'
import BaseBadge from '../base/BaseBadge.vue'
import BaseButton from '../base/BaseButton.vue'
import BaseCard from '../base/BaseCard.vue'
import LoadFailed from '../LoadFailed.vue'
import AddonIcon from '../addons/AddonIcon.vue'
import AddonSettingsForm from '../addons/AddonSettingsForm.vue'
import { useAddonsStore } from '../../stores/addons'

const store = useAddonsStore()
const selectedId = ref(null)
const selected = computed(() => store.addons.find((a) => a.id === selectedId.value && a.has_settings) || null)

// Open on the first add-on that has settings, so the form is one click away.
watch(
  () => store.addons,
  (list) => {
    if (!selected.value) selectedId.value = list.find((a) => a.has_settings)?.id || null
  },
  { immediate: true },
)

onMounted(() => store.fetchAddons({ force: true }))
</script>
