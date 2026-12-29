<template>
  <div>
    <template v-if="!embedded">
      <h3 class="text-lg font-medium text-gray-900 dark:text-white mb-2">File Sharing</h3>
      <p class="text-sm text-gray-500 dark:text-gray-400 mb-4">
        Let the agent publish files from its
        <code class="font-mono text-xs bg-gray-100 dark:bg-gray-800 px-1 py-0.5 rounded">/home/developer/public/</code>
        directory via time-limited download URLs. Agents call the
        <code class="font-mono text-xs bg-gray-100 dark:bg-gray-800 px-1 py-0.5 rounded">share_file</code>
        MCP tool once this toggle is on.
      </p>
    </template>

    <!-- Toggle -->
    <div class="flex items-start gap-3 mb-4">
      <label class="relative inline-flex items-center cursor-pointer mt-1">
        <input
          type="checkbox"
          class="sr-only peer"
          :checked="status.enabled"
          :disabled="toggleLoading || statusLoading"
          @change="onToggle($event.target.checked)"
        />
        <div class="w-11 h-6 bg-gray-200 dark:bg-gray-700 peer-focus:outline-none peer-focus:ring-2 peer-focus:ring-action-primary-500 rounded-full peer peer-checked:after:translate-x-full peer-checked:after:border-white after:content-[''] after:absolute after:top-0.5 after:left-0.5 after:bg-white after:border after:border-gray-300 after:rounded-full after:h-5 after:w-5 after:transition-all peer-checked:bg-action-primary-600"></div>
      </label>
      <div class="flex-1">
        <div class="text-sm font-medium text-gray-900 dark:text-gray-100">
          {{ status.enabled ? 'Enabled' : 'Disabled' }}
        </div>
        <div class="text-xs text-gray-500 dark:text-gray-400">
          Flipping this toggle requires restarting the agent before it takes effect.
        </div>
      </div>
    </div>

    <!-- trinity-enterprise#888: no card-level restart banner. A toggle whose
         volume is not mounted yet reports to the page's one banner (Settings),
         which names it and carries the Restart button. -->

    <OlderVolumeNotice v-if="status.enabled" class="mb-4" :volumes="status.older_volumes || []" />

    <!-- Quota + file count -->
    <div v-if="status.enabled" class="mb-4 text-sm text-gray-600 dark:text-gray-400">
      <span class="font-medium text-gray-900 dark:text-gray-100">{{ files.length }}</span>
      active file{{ files.length === 1 ? '' : 's' }} ·
      <span class="font-medium text-gray-900 dark:text-gray-100">{{ formatBytes(totalBytes) }}</span>
      of <span>{{ formatBytes(quotaBytes) }}</span>
      used
    </div>

    <!-- Files table -->
    <!-- #1925 triage — NOT a tab strip: a bounded wide table. Horizontal scroll
         INSIDE the container is the correct treatment for unbounded column width
         (design-system principle 7); collapsing columns into a "More" menu would
         hide data, not navigation. Left as-is deliberately so a later audit does
         not re-flag it. -->
    <div
      v-if="status.enabled && files.length > 0"
      class="overflow-x-auto rounded-lg border border-gray-200 dark:border-gray-700"
    >
      <table class="min-w-full divide-y divide-gray-200 dark:divide-gray-700">
        <thead class="bg-gray-50 dark:bg-gray-800">
          <tr>
            <th
              v-for="col in COLUMNS"
              :key="col.label"
              :class="[HEAD_CELL, col.right ? 'text-right' : 'text-left']"
            >{{ col.label }}</th>
          </tr>
        </thead>
        <tbody class="bg-white dark:bg-gray-900 divide-y divide-gray-200 dark:divide-gray-800">
          <tr v-for="{ file, audience } in rows" :key="file.file_id">
            <td class="px-4 py-2 text-sm text-gray-900 dark:text-gray-100 truncate max-w-[20ch]" :title="file.filename">
              {{ file.filename }}
            </td>
            <!-- Who the file is for (ent#549). "Owner only" because the turn had
                 no person and "Owner only" because the platform could not tell
                 are different claims — the second line says which. -->
            <td :class="MUTED_CELL" class="max-w-[30ch]">
              <div class="truncate" :title="audience.label">{{ audience.label }}</div>
              <div
                v-if="audience.detail"
                class="truncate text-xs"
                :title="audience.detail"
              >{{ audience.detail }}</div>
            </td>
            <td :class="MUTED_CELL">{{ formatBytes(file.size_bytes) }}</td>
            <td :class="MUTED_CELL" :title="file.expires_at">
              {{ relativeTime(file.expires_at) }}
            </td>
            <td :class="MUTED_CELL">{{ file.download_count }}</td>
            <td class="px-4 py-2 text-right whitespace-nowrap">
              <button
                @click="copyUrl(file)"
                class="px-2 py-1 text-xs font-medium rounded-md text-action-primary-700 dark:text-action-primary-300 bg-action-primary-50 dark:bg-action-primary-900/40 hover:bg-action-primary-100 dark:hover:bg-action-primary-900/70 mr-2"
                :title="file.url"
              >
                {{ copiedId === file.file_id ? 'Copied!' : 'Copy URL' }}
              </button>
              <button
                @click="revoke(file)"
                :disabled="revokingId === file.file_id"
                class="px-2 py-1 text-xs font-medium rounded-md text-status-danger-700 dark:text-status-danger-300 bg-status-danger-50 dark:bg-status-danger-900/40 hover:bg-status-danger-100 dark:hover:bg-status-danger-900/70 disabled:opacity-50"
              >
                {{ revokingId === file.file_id ? 'Revoking…' : 'Revoke' }}
              </button>
            </td>
          </tr>
        </tbody>
      </table>
    </div>

    <!-- Empty state -->
    <div
      v-else-if="status.enabled"
      class="text-sm text-gray-500 dark:text-gray-400 italic"
    >
      No active shares yet. The agent will publish files via the
      <code class="font-mono text-xs">share_file</code> MCP tool.
    </div>
  </div>
</template>

<script setup>
import { ref, computed, onMounted, watch } from 'vue'
import { useAgentsStore } from '../stores/agents'
import { useNotification } from '../composables'
import { useAgentRestartStore } from '../stores/agentRestart'
import { describeSharedFileAudience } from '../utils/sharedFileAudience'
import OlderVolumeNotice from './OlderVolumeNotice.vue'

const props = defineProps({
  agentName: { type: String, required: true },
  // trinity-enterprise#888: inside Settings › Storage the section supplies
  // the title, and the restart it needs goes to the page's one banner.
  embedded: { type: Boolean, default: false },
})

const agentsStore = useAgentsStore()
const { showNotification } = useNotification()

// One class string per cell KIND, bound rather than repeated per cell: adding the
// "For" column (ent#549) would otherwise have grown this file's raw-gray count,
// which the design-system ratchet only lets shrink.
const HEAD_CELL = 'px-4 py-2 text-xs font-medium uppercase tracking-wide text-gray-500 dark:text-gray-400'
const MUTED_CELL = 'px-4 py-2 text-sm text-gray-600 dark:text-gray-400'
const COLUMNS = [
  { label: 'Filename' },
  { label: 'For' },
  { label: 'Size' },
  { label: 'Expires' },
  { label: 'Downloads' },
  { label: 'Actions', right: true },
]

const status = ref({ enabled: false, restart_required: false, volume_attached: false })
const files = ref([])
// One derivation per row (#2955): the five "For" bindings read a precomputed
// `{ label, detail }`. `utils/sharedFileAudience.js` stays the single rule.
const rows = computed(() => files.value.map((file) => ({ file, audience: describeSharedFileAudience(file) })))
const totalBytes = ref(0)
const quotaBytes = ref(500 * 1024 * 1024)

const statusLoading = ref(false)
const toggleLoading = ref(false)
const revokingId = ref(null)
const copiedId = ref(null)

async function loadStatus() {
  statusLoading.value = true
  try {
    status.value = await agentsStore.getFileSharingStatus(props.agentName)
    if (status.value.enabled) await loadFiles()
  } catch (e) {
    showNotification({ type: 'error', message: `Failed to load file-sharing status: ${e.message}` })
  } finally {
    statusLoading.value = false
  }
}

async function loadFiles() {
  try {
    const resp = await agentsStore.listSharedFiles(props.agentName)
    files.value = resp.files || []
    totalBytes.value = resp.total_bytes || 0
    quotaBytes.value = resp.quota_bytes || 500 * 1024 * 1024
  } catch (e) {
    showNotification({ type: 'error', message: `Failed to list shared files: ${e.message}` })
  }
}

async function onToggle(enabled) {
  toggleLoading.value = true
  try {
    const resp = await agentsStore.setFileSharingStatus(props.agentName, enabled)
    status.value = {
      ...status.value,
      enabled: resp.enabled,
      restart_required: resp.restart_required,
    }
    if (enabled) await loadFiles()
    else files.value = []
    showNotification({ type: 'success', message: resp.message })
  } catch (e) {
    showNotification({
      type: 'error',
      message: e.response?.data?.detail || `Failed to toggle file sharing: ${e.message}`,
    })
    // Reload status to reflect actual state
    await loadStatus()
  } finally {
    toggleLoading.value = false
  }
}

async function revoke(file) {
  if (!confirm(`Revoke the download link for "${file.filename}"? Existing URLs will stop working.`)) return
  revokingId.value = file.file_id
  try {
    await agentsStore.revokeSharedFile(props.agentName, file.file_id)
    await loadFiles()
    showNotification({ type: 'success', message: `Revoked ${file.filename}` })
  } catch (e) {
    showNotification({
      type: 'error',
      message: e.response?.data?.detail || `Revoke failed: ${e.message}`,
    })
  } finally {
    revokingId.value = null
  }
}

async function copyUrl(file) {
  try {
    await navigator.clipboard.writeText(file.url)
    copiedId.value = file.file_id
    setTimeout(() => {
      if (copiedId.value === file.file_id) copiedId.value = null
    }, 1500)
  } catch {
    showNotification({ type: 'error', message: 'Clipboard copy failed — use the title tooltip to copy manually.' })
  }
}

function formatBytes(n) {
  if (n == null) return '—'
  if (n < 1024) return `${n} B`
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`
  if (n < 1024 * 1024 * 1024) return `${(n / 1024 / 1024).toFixed(1)} MB`
  return `${(n / 1024 / 1024 / 1024).toFixed(2)} GB`
}

function relativeTime(iso) {
  if (!iso) return '—'
  const then = new Date(iso).getTime()
  const now = Date.now()
  const diff = then - now
  if (diff <= 0) return 'expired'
  const days = diff / (1000 * 60 * 60 * 24)
  if (days >= 1) return `in ${Math.round(days)}d`
  const hours = diff / (1000 * 60 * 60)
  if (hours >= 1) return `in ${Math.round(hours)}h`
  const mins = Math.round(diff / (1000 * 60))
  return `in ${mins}m`
}

onMounted(loadStatus)
// The page is kept alive across agents: an in-place switch must drop the
// previous agent's status BEFORE the report below runs for the new name, or
// the first agent's "restart required" is announced for the second.
watch(() => props.agentName, () => {
  status.value = { enabled: false, restart_required: false, volume_attached: false }
  files.value = []
  loadStatus()
})

const restartStore = useAgentRestartStore()

// The backend says when the toggle and the mounted volume disagree; that is a
// change waiting for a restart, and the one banner is where it is announced.
watch(() => [props.agentName, status.value.restart_required], ([name, pending]) => {
  restartStore.report(name, 'file-sharing', 'File sharing', !!pending)
})
// After the banner's restart, re-read: only the backend knows if it applied.
watch(() => restartStore.epochFor(props.agentName), () => loadStatus())
</script>
