<template>
  <!-- ADDON-001 — /addons/:id, the page an add-on gets when its manifest declares
       `nav`. Panels first (what the add-on reports), then its actions and its
       settings. Every block is drawn by Trinity's canvas renderer. -->
  <div class="min-h-screen bg-gray-50 dark:bg-gray-900">
    <NavBar />
    <main class="mx-auto max-w-7xl px-4 py-6 sm:px-6" :data-testid="`addon-page-${addonId}`">
      <div v-if="!addon && !store.hasLoaded && !store.loadError" aria-busy="true" class="space-y-3">
        <span class="sr-only">Loading add-on…</span>
        <div class="h-7 w-56 rounded bg-gray-200 dark:bg-gray-750 animate-pulse motion-reduce:animate-none" aria-hidden="true"></div>
        <div class="h-4 w-96 max-w-full rounded bg-gray-200 dark:bg-gray-750 animate-pulse motion-reduce:animate-none" aria-hidden="true"></div>
      </div>

      <LoadFailed
        v-else-if="!addon && store.loadError"
        title="Couldn't load this add-on"
        message="The list of installed add-ons could not be read."
        :detail="store.loadError"
        @retry="store.fetchAddons({ force: true })"
      />

      <div v-else-if="!addon" class="rounded-lg border border-gray-200 bg-white p-6 dark:border-gray-750 dark:bg-gray-800" data-testid="addon-not-installed">
        <h1 class="text-lg font-semibold text-gray-900 dark:text-gray-100">No add-on called “{{ addonId }}” is installed</h1>
        <p class="mt-1 text-sm text-gray-600 dark:text-gray-300">
          It may have been removed, or its manifest was refused. Settings › Add-ons lists what is installed and why a manifest was refused.
        </p>
        <router-link
          to="/settings?tab=addons"
          class="mt-3 inline-block text-sm font-medium text-action-primary-600 hover:text-action-primary-700 dark:text-action-primary-400 dark:hover:text-action-primary-300"
        >Go to Settings › Add-ons</router-link>
      </div>

      <template v-else>
        <header class="mb-6 flex flex-wrap items-start gap-4">
          <span class="flex h-11 w-11 items-center justify-center rounded-lg border border-gray-200 bg-white text-gray-700 dark:border-gray-750 dark:bg-gray-800 dark:text-gray-300">
            <AddonIcon :name="addon.icon" class="h-6 w-6" />
          </span>
          <div class="min-w-0 flex-1">
            <h1 class="text-2xl font-bold text-gray-900 dark:text-white">{{ addon.name }}</h1>
            <p class="mt-1 text-sm text-gray-500 dark:text-gray-400">
              {{ addon.description || 'An add-on installed beside Trinity.' }}
              <span class="ml-1 font-mono text-xs">v{{ addon.version }}</span>
            </p>
          </div>
        </header>

        <div class="grid grid-cols-1 gap-6 lg:grid-cols-3">
          <section class="min-w-0 space-y-6 lg:col-span-2" aria-label="Panels">
            <AddonPanel v-for="p in addon.panels" :key="p.id" :addon-id="addon.id" :panel="p" />
            <p v-if="!addon.panels.length" class="text-sm text-gray-600 dark:text-gray-300">This add-on declares no panels.</p>
          </section>

          <aside class="min-w-0 space-y-6" aria-label="Controls">
            <BaseCard v-if="addon.actions.length" flush>
              <div class="px-4 py-4">
                <h2 class="text-sm font-semibold text-gray-900 dark:text-gray-100">Actions</h2>
                <p class="mt-0.5 mb-3 text-xs text-gray-500 dark:text-gray-400">Run by the add-on. Each run is recorded in the audit log.</p>
                <AddonActions :addon-id="addon.id" :actions="addon.actions" />
              </div>
            </BaseCard>

            <BaseCard v-if="addon.has_settings" flush>
              <div class="px-4 py-4">
                <h2 class="mb-4 text-sm font-semibold text-gray-900 dark:text-gray-100">Settings</h2>
                <AddonSettingsForm :addon-id="addon.id" />
              </div>
            </BaseCard>
          </aside>
        </div>
      </template>
    </main>
  </div>
</template>

<script setup>
import { computed, onMounted } from 'vue'
import { useRoute } from 'vue-router'
import NavBar from '../components/NavBar.vue'
import BaseCard from '../components/base/BaseCard.vue'
import LoadFailed from '../components/LoadFailed.vue'
import AddonActions from '../components/addons/AddonActions.vue'
import AddonIcon from '../components/addons/AddonIcon.vue'
import AddonPanel from '../components/addons/AddonPanel.vue'
import AddonSettingsForm from '../components/addons/AddonSettingsForm.vue'
import { useAddonsStore } from '../stores/addons'

const route = useRoute()
const store = useAddonsStore()
const addonId = computed(() => String(route.params.id || ''))
const addon = computed(() => store.byId(addonId.value))

onMounted(() => store.fetchAddons())
</script>
