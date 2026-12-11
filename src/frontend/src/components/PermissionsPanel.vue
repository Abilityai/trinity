<template>
  <div class="p-6">
    <div class="mb-6">
      <h3 class="text-lg font-medium text-gray-900 dark:text-white mb-2">Agent Collaboration Permissions</h3>
      <p class="text-sm text-gray-500 dark:text-gray-400 mb-4">
        Control which other agents this agent can communicate with via the Trinity MCP tools.
      </p>

      <!-- Loading State -->
      <div v-if="permissionsLoading" class="text-center py-4">
        <div class="animate-spin rounded-full h-8 w-8 border-b-2 border-action-primary-500 mx-auto"></div>
        <p class="mt-2 text-sm text-gray-500 dark:text-gray-400">Loading permissions...</p>
      </div>

      <!-- Permissions List -->
      <div v-else-if="availableAgents.length > 0">
        <!-- Bulk Actions -->
        <div class="flex items-center space-x-3 mb-4">
          <button
            @click="allowAllAgents"
            :disabled="permissionsSaving"
            class="text-sm text-action-primary-600 dark:text-action-primary-400 hover:text-action-primary-800 dark:hover:text-action-primary-300 font-medium disabled:opacity-50"
          >
            Allow All
          </button>
          <span class="text-gray-300 dark:text-gray-600">|</span>
          <button
            @click="allowNoAgents"
            :disabled="permissionsSaving"
            class="text-sm text-status-danger-600 dark:text-status-danger-400 hover:text-status-danger-800 dark:hover:text-status-danger-300 font-medium disabled:opacity-50"
          >
            Allow None
          </button>
          <span v-if="permissionsDirty" class="text-state-autonomous-700 dark:text-state-autonomous-400 text-xs ml-4">
            Unsaved changes
          </span>
        </div>

        <!-- Agent Checkboxes -->
        <ul class="divide-y divide-gray-200 dark:divide-gray-700 border border-gray-200 dark:border-gray-700 rounded-lg mb-4">
          <li v-for="targetAgent in availableAgents" :key="targetAgent.name" class="px-4 py-3 flex items-center justify-between hover:bg-gray-50 dark:hover:bg-gray-700">
            <label :for="'perm-' + targetAgent.name" :class="['flex items-center space-x-3 flex-1', cannotGrant(targetAgent) ? 'cursor-not-allowed' : 'cursor-pointer']">
              <input
                :id="'perm-' + targetAgent.name"
                type="checkbox"
                v-model="targetAgent.permitted"
                @change="markDirty"
                :disabled="permissionsSaving || cannotGrant(targetAgent)"
                :aria-describedby="ownerAccessNote(targetAgent) ? 'perm-note-' + targetAgent.name : undefined"
                class="h-4 w-4 text-action-primary-600 focus:ring-action-primary-500 border-gray-300 dark:border-gray-600 rounded dark:bg-gray-700"
              />
              <div class="flex-1">
                <span
                  class="text-sm font-medium text-gray-900 dark:text-gray-100"
                  :title="agentNameTooltip(agentsStore.agentRefForSlug(targetAgent.name))"
                >{{ agentDisplayName(agentsStore.agentRefForSlug(targetAgent.name)) }}</span>
                <!-- #2104: the retired [type] suffix is replaced by the canonical
                     slug, shown when a display label hides it — agents stay
                     unambiguous without hovering for the tooltip (§1.3.1 FR-4). -->
                <span v-if="hasDistinctLabel(agentsStore.agentRefForSlug(targetAgent.name))" class="ml-2 text-xs text-gray-500 dark:text-gray-400">{{ targetAgent.name }}</span>
                <!-- trinity#4577: the agent's owner cannot open this target, so
                     the permission has no effect. Words plus the disabled box
                     carry it, not the colour. -->
                <p
                  v-if="ownerAccessNote(targetAgent)"
                  :id="'perm-note-' + targetAgent.name"
                  :data-testid="'permission-owner-access-' + targetAgent.name"
                  class="mt-1 text-[12.5px] leading-5 text-status-warning-700 dark:text-status-warning-400"
                >{{ ownerAccessNote(targetAgent) }}</p>
              </div>
              <span :class="[
                'px-2 py-0.5 text-xs font-medium rounded-full',
                targetAgent.status === 'running' ? 'bg-status-success-100 dark:bg-status-success-900/50 text-status-success-800 dark:text-status-success-300' : 'bg-gray-100 dark:bg-gray-700 text-gray-600 dark:text-gray-400'
              ]">
                {{ targetAgent.status }}
              </span>
            </label>
          </li>
        </ul>

        <!-- Save Button -->
        <div class="flex items-center space-x-3">
          <button
            @click="saveAndRefresh"
            :disabled="permissionsSaving || !permissionsDirty"
            class="inline-flex items-center px-4 py-2 border border-transparent text-sm font-medium rounded-md shadow-sm text-white bg-action-primary-600 hover:bg-action-primary-700 focus:outline-none focus:ring-2 focus:ring-offset-2 focus:ring-action-primary-500 dark:focus:ring-offset-gray-800 disabled:bg-gray-400 dark:disabled:bg-gray-600 disabled:cursor-not-allowed"
          >
            <svg v-if="permissionsSaving" class="animate-spin -ml-1 mr-2 h-4 w-4 text-white" fill="none" viewBox="0 0 24 24">
              <circle class="opacity-25" cx="12" cy="12" r="10" stroke="currentColor" stroke-width="4"></circle>
              <path class="opacity-75" fill="currentColor" d="M4 12a8 8 0 018-8V0C5.373 0 0 5.373 0 12h4zm2 5.291A7.962 7.962 0 014 12H0c0 3.042 1.135 5.824 3 7.938l3-2.647z"></path>
            </svg>
            {{ permissionsSaving ? 'Saving...' : 'Save Permissions' }}
          </button>

          <!-- Status Message -->
          <div v-if="permissionsMessage" :class="[
            'text-sm',
            permissionsMessage.type === 'success' ? 'text-status-success-700 dark:text-status-success-400' : 'text-status-danger-600 dark:text-status-danger-400'
          ]">
            {{ permissionsMessage.text }}
          </div>
        </div>

        <!-- abilityai/trinity-enterprise#662: what each edge exposes. Reads the
             SAVED edges, so it refreshes after a save. -->
        <PeerSkillGrants ref="peerSkillGrants" :agent-name="agentName" />
        <!-- abilityai/trinity-enterprise#925: INBOUND — whether peer skill
             grants hold inside THIS agent when other agents call it (the list
             above is outbound: grants enforced inside its targets). Its copy
             names the inbound callers; manager-only, nothing otherwise. -->
        <PeerSkillEnforcementLine :agent-name="agentName" :agent-status="agentStatus" />
      </div>

      <!-- No Other Agents -->
      <div v-else class="text-center py-8 text-gray-500 dark:text-gray-400">
        <svg class="mx-auto h-12 w-12 text-gray-500 dark:text-gray-400" fill="none" stroke="currentColor" viewBox="0 0 24 24">
          <path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M17 20h5v-2a3 3 0 00-5.356-1.857M17 20H7m10 0v-2c0-.656-.126-1.283-.356-1.857M7 20H2v-2a3 3 0 015.356-1.857M7 20v-2c0-.656.126-1.283.356-1.857m0 0a5.002 5.002 0 019.288 0M15 7a3 3 0 11-6 0 3 3 0 016 0zm6 3a2 2 0 11-4 0 2 2 0 014 0zM7 10a2 2 0 11-4 0 2 2 0 014 0z" />
        </svg>
        <p class="mt-2">No other agents available</p>
        <p class="text-xs">Create more agents to enable collaboration permissions.</p>
      </div>
    </div>
  </div>
</template>

<script setup>
import { computed, onMounted, ref, watch } from 'vue'
import PeerSkillEnforcementLine from './PeerSkillEnforcementLine.vue'
import PeerSkillGrants from './PeerSkillGrants.vue'
import { useAgentsStore } from '../stores/agents'
import { agentDisplayName, agentNameTooltip, hasDistinctLabel } from '../utils/agentName'
import { useAgentPermissions } from '../composables/useAgentPermissions'

const props = defineProps({
  agentName: {
    type: String,
    required: true
  },
  agentStatus: {
    type: String,
    default: 'stopped'
  }
})

const agentsStore = useAgentsStore()

// Create agent ref for composable
const agent = computed(() => ({
  name: props.agentName,
  status: props.agentStatus
}))

const {
  availableAgents,
  permissionsLoading,
  permissionsSaving,
  permissionsDirty,
  permissionsMessage,
  loadPermissions,
  savePermissions,
  allowAllAgents,
  allowNoAgents,
  markDirty,
  cannotGrant,
  grantedWithoutEffect
} = useAgentPermissions(agent, agentsStore)

// trinity#4577: why a row has no effect, or null when it works.
const ownerAccessNote = (targetAgent) => {
  const name = agentDisplayName(agentsStore.agentRefForSlug(targetAgent.name))
  if (cannotGrant(targetAgent)) {
    return `No effect: this agent's owner can't open ${name}. Share ${name} with them first.`
  }
  if (grantedWithoutEffect(targetAgent)) {
    return `Granted, but has no effect: this agent's owner can't open ${name}. Share it with them, or remove this permission. A shared folder already mounted from ${name} stays until this agent restarts.`
  }
  return null
}

// ent#662: the grants list reads the saved edges, so refresh it after a save.
const peerSkillGrants = ref(null)
const saveAndRefresh = async () => {
  await savePermissions()
  peerSkillGrants.value?.reload()
}

// Load permissions on mount
onMounted(() => {
  loadPermissions()
})

// Reload when agent changes
watch(() => props.agentName, () => {
  loadPermissions()
})
</script>
