<template>
  <!-- ADDON-002 §c — panels enabled add-ons contribute to one agent's page.
       Admin-only (the tab is offered to a verified admin only). Each panel is
       fetched through /api/addons/{id}/agent-panels/{panel}?agent=…; the
       backend sends the agent name to the add-on as a header. -->
  <div class="space-y-6 p-6" data-testid="agent-addon-panels">
    <section v-for="a in store.agentPanelAddons" :key="a.id" class="space-y-3">
      <h2 class="flex items-center gap-2 text-sm font-semibold text-gray-900 dark:text-gray-100">
        <AddonIcon :name="a.icon" class="h-4 w-4 text-gray-500 dark:text-gray-400" />
        {{ a.name }}
      </h2>
      <AddonPanel v-for="p in a.agent_panels" :key="`${a.id}/${p.id}`" :addon-id="a.id" :panel="p" :agent-name="agentName" />
    </section>
    <p v-if="!store.agentPanelAddons.length" class="text-sm text-gray-600 dark:text-gray-300">
      No enabled add-on contributes a panel to agent pages.
    </p>
  </div>
</template>

<script setup>
import AddonIcon from './AddonIcon.vue'
import AddonPanel from './AddonPanel.vue'
import { useAddonsStore } from '../../stores/addons'

defineProps({
  agentName: { type: String, required: true },
})

const store = useAddonsStore()
</script>
