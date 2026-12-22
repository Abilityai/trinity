<template>
  <div class="space-y-6">
    <!-- Loading State -->
    <div v-if="loading" class="flex items-center justify-center py-8">
      <div class="animate-spin rounded-full h-8 w-8 border-b-2 border-action-primary-500"></div>
    </div>

    <!-- Not Owner State -->
    <div v-else-if="!canShare" class="text-center py-8">
      <div class="mx-auto w-16 h-16 bg-gray-100 dark:bg-gray-800 rounded-full flex items-center justify-center mb-4">
        <svg class="w-8 h-8 text-gray-500 dark:text-gray-400" fill="none" stroke="currentColor" viewBox="0 0 24 24">
          <path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M12 15v2m-6 4h12a2 2 0 002-2v-6a2 2 0 00-2-2H6a2 2 0 00-2 2v6a2 2 0 002 2zm10-10V7a4 4 0 00-8 0v4h8z" />
        </svg>
      </div>
      <h3 class="text-lg font-medium text-gray-900 dark:text-white">Owner Access Required</h3>
      <p class="mt-2 text-sm text-gray-500 dark:text-gray-400">
        Only the agent owner can manage shared folders.
      </p>
    </div>

    <!-- Main Content -->
    <div v-else class="space-y-6">
      <!-- trinity-enterprise#888: no card-level restart banner. A mount that
           waits for a restart reports to the page's one banner in Settings. -->

      <!-- Configuration Section -->
      <div class="bg-white dark:bg-gray-800 rounded-lg border border-gray-200 dark:border-gray-700 p-6">
        <h3 class="text-lg font-medium text-gray-900 dark:text-white mb-4">Shared Folder Configuration</h3>

        <div class="space-y-6">
          <!-- Expose Toggle -->
          <div class="flex items-start justify-between">
            <div class="flex-1">
              <h4 class="text-sm font-medium text-gray-900 dark:text-white">Expose Shared Folder</h4>
              <p class="text-sm text-gray-500 dark:text-gray-400 mt-1">
                Make files in <code class="bg-gray-100 dark:bg-gray-700 px-1 py-0.5 rounded text-xs">/home/developer/shared-out</code>
                available to other permitted agents.
              </p>
            </div>
            <button
              @click="toggleExpose"
              :disabled="saving"
              :class="[
                'relative inline-flex h-6 w-11 flex-shrink-0 cursor-pointer rounded-full border-2 border-transparent transition-colors duration-200 ease-in-out focus:outline-none focus:ring-2 focus:ring-action-primary-500 focus:ring-offset-2 dark:focus:ring-offset-gray-800',
                foldersData?.expose_enabled ? 'bg-action-primary-600' : 'bg-gray-200 dark:bg-gray-600'
              ]"
            >
              <span
                :class="[
                  'pointer-events-none inline-block h-5 w-5 transform rounded-full bg-white shadow ring-0 transition duration-200 ease-in-out',
                  foldersData?.expose_enabled ? 'translate-x-5' : 'translate-x-0'
                ]"
              />
            </button>
          </div>

          <!-- Consume Toggle -->
          <div class="flex items-start justify-between">
            <div class="flex-1">
              <h4 class="text-sm font-medium text-gray-900 dark:text-white">Mount Shared Folders</h4>
              <p class="text-sm text-gray-500 dark:text-gray-400 mt-1">
                Mount shared folders from other permitted agents at
                <code class="bg-gray-100 dark:bg-gray-700 px-1 py-0.5 rounded text-xs">/home/developer/shared-in/{agent}</code>
              </p>
            </div>
            <button
              @click="toggleConsume"
              :disabled="saving"
              :class="[
                'relative inline-flex h-6 w-11 flex-shrink-0 cursor-pointer rounded-full border-2 border-transparent transition-colors duration-200 ease-in-out focus:outline-none focus:ring-2 focus:ring-action-primary-500 focus:ring-offset-2 dark:focus:ring-offset-gray-800',
                foldersData?.consume_enabled ? 'bg-action-primary-600' : 'bg-gray-200 dark:bg-gray-600'
              ]"
            >
              <span
                :class="[
                  'pointer-events-none inline-block h-5 w-5 transform rounded-full bg-white shadow ring-0 transition duration-200 ease-in-out',
                  foldersData?.consume_enabled ? 'translate-x-5' : 'translate-x-0'
                ]"
              />
            </button>
          </div>
        </div>
      </div>

      <!-- Exposed Folder Info (if exposing) -->
      <div v-if="foldersData?.expose_enabled" class="bg-white dark:bg-gray-800 rounded-lg border border-gray-200 dark:border-gray-700 p-6">
        <h3 class="text-lg font-medium text-gray-900 dark:text-white mb-4">Exposed Folder</h3>

        <div class="space-y-4">
          <div class="flex items-center space-x-2 text-sm">
            <span class="text-gray-500 dark:text-gray-400">Volume:</span>
            <code class="bg-gray-100 dark:bg-gray-700 px-2 py-1 rounded text-xs font-mono">{{ foldersData?.exposed_volume }}</code>
          </div>
          <div class="flex items-center space-x-2 text-sm">
            <span class="text-gray-500 dark:text-gray-400">Path:</span>
            <code class="bg-gray-100 dark:bg-gray-700 px-2 py-1 rounded text-xs font-mono">{{ foldersData?.exposed_path }}</code>
          </div>
          <OlderVolumeNotice :volumes="foldersData?.older_volumes || []" />

          <!-- Consumers List -->
          <div v-if="consumers.length > 0" class="mt-4">
            <h4 class="text-sm font-medium text-gray-700 dark:text-gray-300 mb-2">Consumers</h4>
            <p class="text-xs text-gray-500 dark:text-gray-400 mb-2">These agents can mount this folder:</p>
            <div class="space-y-2">
              <div
                v-for="consumer in consumers"
                :key="consumer.agent_name"
                class="flex items-center justify-between p-2 bg-gray-50 dark:bg-gray-700 rounded text-sm"
              >
                <div class="flex items-center space-x-2">
                  <span :class="[
                    'w-2 h-2 rounded-full',
                    consumer.status === 'running' ? 'bg-status-success-500' : 'bg-gray-400'
                  ]"></span>
                  <span class="font-medium dark:text-gray-200" :title="agentNameTooltip(agentsStore.agentRefForSlug(consumer.agent_name))">{{ consumer.agent_name }}</span>
                </div>
                <code class="text-xs text-gray-500 dark:text-gray-400">{{ consumer.mount_path }}</code>
              </div>
            </div>
          </div>
          <div v-else class="text-sm text-gray-500 dark:text-gray-400 italic">
            No agents are configured to consume this folder yet.
          </div>
        </div>
      </div>

      <!-- Consumed Folders (if consuming) -->
      <div v-if="foldersData?.consume_enabled" class="bg-white dark:bg-gray-800 rounded-lg border border-gray-200 dark:border-gray-700 p-6">
        <h3 class="text-lg font-medium text-gray-900 dark:text-white mb-4">Mounted Folders</h3>

        <div v-if="foldersData?.consumed_folders?.length > 0" class="space-y-3">
          <div
            v-for="folder in foldersData.consumed_folders"
            :key="folder.source_agent"
            class="flex items-center justify-between p-3 border border-gray-200 dark:border-gray-700 rounded-lg"
          >
            <div class="flex items-center space-x-3">
              <span :class="[
                'w-3 h-3 rounded-full',
                folder.currently_mounted ? 'bg-status-success-500' : 'bg-state-autonomous-500'
              ]" :title="folder.currently_mounted ? 'Mounted' : 'Pending restart'"></span>
              <div>
                <div class="font-medium text-gray-900 dark:text-white" :title="agentNameTooltip(agentsStore.agentRefForSlug(folder.source_agent))">{{ folder.source_agent }}</div>
                <code class="text-xs text-gray-500 dark:text-gray-400">{{ folder.mount_path }}</code>
              </div>
            </div>
            <span :class="[
              'px-2 py-1 text-xs rounded-full',
              folder.currently_mounted ? 'bg-status-success-100 dark:bg-status-success-900/30 text-status-success-700 dark:text-status-success-400' : 'bg-state-autonomous-100 dark:bg-state-autonomous-900/30 text-state-autonomous-700 dark:text-state-autonomous-400'
            ]">
              {{ folder.currently_mounted ? 'Mounted' : 'Pending' }}
            </span>
          </div>
        </div>

        <!-- Available Folders -->
        <div v-if="availableFolders.length > 0" class="mt-6">
          <h4 class="text-sm font-medium text-gray-700 dark:text-gray-300 mb-2">Available Folders</h4>
          <p class="text-xs text-gray-500 dark:text-gray-400 mb-3">
            Folders from agents you have permission to access. These will be mounted on restart.
          </p>
          <div class="grid grid-cols-2 gap-2">
            <div
              v-for="folder in availableFolders"
              :key="folder.source_agent"
              class="flex items-center space-x-2 p-2 bg-gray-50 dark:bg-gray-700 rounded text-sm"
            >
              <span :class="[
                'w-2 h-2 rounded-full',
                folder.source_status === 'running' ? 'bg-status-success-500' : 'bg-gray-400'
              ]"></span>
              <span class="dark:text-gray-200" :title="agentNameTooltip(agentsStore.agentRefForSlug(folder.source_agent))">{{ folder.source_agent }}</span>
            </div>
          </div>
        </div>

        <div v-else-if="foldersData?.consumed_folders?.length === 0" class="text-sm text-gray-500 dark:text-gray-400 italic">
          No shared folders available. Grant permissions to other agents that expose folders.
        </div>
      </div>

      <!-- How It Works -->
      <div class="bg-gray-50 dark:bg-gray-800 rounded-lg p-4 border border-gray-200 dark:border-gray-700">
        <h4 class="text-sm font-medium text-gray-700 dark:text-gray-300 mb-2">How Shared Folders Work</h4>
        <ul class="text-xs text-gray-600 dark:text-gray-400 space-y-1">
          <li class="flex items-start">
            <span class="text-action-primary-500 mr-2">1.</span>
            Enable "Expose" on Agent A to create a shared volume at <code class="bg-gray-200 dark:bg-gray-700 px-1 rounded">/home/developer/shared-out</code>
          </li>
          <li class="flex items-start">
            <span class="text-action-primary-500 mr-2">2.</span>
            Grant Agent B permission to access Agent A (via Permissions tab)
          </li>
          <li class="flex items-start">
            <span class="text-action-primary-500 mr-2">3.</span>
            Enable "Mount" on Agent B to mount Agent A's folder at <code class="bg-gray-200 dark:bg-gray-700 px-1 rounded">/home/developer/shared-in/agent-a</code>
          </li>
          <li class="flex items-start">
            <span class="text-action-primary-500 mr-2">4.</span>
            Restart both agents to apply the volume mounts
          </li>
        </ul>
      </div>
    </div>
  </div>
</template>

<script setup>
import { ref, onMounted, watch } from 'vue'
import { useAgentsStore } from '../stores/agents'
import { useAgentRestartStore } from '../stores/agentRestart'
import { agentNameTooltip } from '../utils/agentName'
import OlderVolumeNotice from './OlderVolumeNotice.vue'

const props = defineProps({
  agentName: {
    type: String,
    required: true
  },
  agentStatus: {
    type: String,
    default: 'stopped'
  },
  canShare: {
    type: Boolean,
    default: false
  }
})

const agentsStore = useAgentsStore()
const loading = ref(true)
const saving = ref(false)
const foldersData = ref(null)
const consumers = ref([])
const availableFolders = ref([])

async function loadFoldersConfig() {
  // Skeleton only while there is no config yet (#1927): a reload after a
  // toggle swaps values in place instead of collapsing the panel under the
  // pointer that flipped it.
  if (!foldersData.value) loading.value = true
  try {
    foldersData.value = await agentsStore.getAgentFolders(props.agentName)

    // Load consumers if exposing
    if (foldersData.value?.expose_enabled) {
      consumers.value = await agentsStore.getFolderConsumers(props.agentName)
    }

    // Load available folders if consuming
    if (foldersData.value?.consume_enabled) {
      availableFolders.value = await agentsStore.getAvailableFolders(props.agentName)
    }
  } catch (error) {
    console.error('Failed to load folders config:', error)
  } finally {
    loading.value = false
  }
}

async function toggleExpose() {
  saving.value = true
  try {
    const newValue = !foldersData.value?.expose_enabled
    await agentsStore.updateAgentFolders(props.agentName, { expose_enabled: newValue })
    await loadFoldersConfig()
  } catch (error) {
    console.error('Failed to toggle expose:', error)
  } finally {
    saving.value = false
  }
}

async function toggleConsume() {
  saving.value = true
  try {
    const newValue = !foldersData.value?.consume_enabled
    await agentsStore.updateAgentFolders(props.agentName, { consume_enabled: newValue })
    await loadFoldersConfig()
  } catch (error) {
    console.error('Failed to toggle consume:', error)
  } finally {
    saving.value = false
  }
}

onMounted(() => {
  if (props.canShare) {
    loadFoldersConfig()
  } else {
    loading.value = false
  }
})

watch(() => props.agentName, () => {
  foldersData.value = null
  if (props.canShare) {
    loadFoldersConfig()
  }
})

// trinity-enterprise#888: the restart a mount change needs is announced by
// the page's one banner; this reports it and re-reads after the restart.
const restartStore = useAgentRestartStore()
watch(() => [props.agentName, foldersData.value?.restart_required], ([name, pending]) => {
  restartStore.report(name, 'folders', 'Shared folders', !!pending)
})
watch(() => restartStore.epochFor(props.agentName), () => {
  if (props.canShare) loadFoldersConfig()
})
</script>
