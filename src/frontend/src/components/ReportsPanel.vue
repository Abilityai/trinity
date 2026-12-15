<template>
  <div class="p-6">
    <div class="flex items-center justify-between mb-4">
      <div>
        <h2 class="text-lg font-semibold text-gray-900 dark:text-gray-100">Reports</h2>
        <p class="text-xs text-gray-500">Structured reports this agent has published.</p>
      </div>
      <button
        class="text-xs px-2.5 py-1 rounded border border-gray-300 dark:border-gray-600 text-gray-600 dark:text-gray-300 hover:bg-gray-50 dark:hover:bg-gray-800"
        :disabled="store.loading"
        @click="store.fetchReports()"
      >Refresh</button>
    </div>

    <!-- Filters (#1539) — same controls as the fleet view minus the agent
         picker, which this tab is already scoped by. -->
    <div class="flex flex-wrap items-center gap-2 mb-4">
      <select
        :value="store.filters.report_type"
        class="text-sm rounded border border-gray-300 dark:border-gray-600 bg-white dark:bg-gray-800 px-2 py-1"
        @change="store.setFilter('report_type', $event.target.value)"
      >
        <option value="">All types</option>
        <option v-for="t in typeOptions" :key="t" :value="t">{{ t }}</option>
      </select>
      <select
        :value="store.filters.hours"
        class="text-sm rounded border border-gray-300 dark:border-gray-600 bg-white dark:bg-gray-800 px-2 py-1"
        @change="store.setFilter('hours', Number($event.target.value))"
      >
        <option :value="24">24h</option>
        <option :value="168">7d</option>
        <option :value="720">30d</option>
        <option :value="0">All time</option>
      </select>
      <input
        :value="store.filters.search"
        type="search"
        placeholder="Search title / type"
        class="text-sm rounded border border-gray-300 dark:border-gray-600 bg-white dark:bg-gray-800 px-2 py-1 flex-1 min-w-[12rem]"
        @input="onSearch($event.target.value)"
      />
    </div>

    <p v-if="store.error" class="text-sm text-red-600 mb-3">{{ store.error }}</p>
    <!-- ?report=<id> that does not resolve: say so instead of guessing. -->
    <p
      v-if="deepLinkNote"
      data-testid="report-deeplink-note"
      role="status"
      class="text-xs text-status-warning-700 dark:text-status-warning-300 mb-3"
    >{{ deepLinkNote }}</p>

    <div v-if="store.loading && store.reports.length === 0" class="text-sm text-gray-400">Loading…</div>
    <div v-else-if="store.reports.length === 0" class="text-sm text-gray-400">
      <template v-if="hasActiveFilter">
        No reports match these filters.
      </template>
      <template v-else>
        No reports yet. Agents publish reports via the <code>report</code> MCP tool.
      </template>
    </div>

    <ul v-else class="space-y-2">
      <li
        v-for="report in store.reports"
        :key="report.id"
        :data-report-id="report.id"
        :data-deeplinked="highlightId === report.id ? 'true' : null"
        :class="[
          'border rounded-lg scroll-mt-4 focus:outline-none',
          highlightId === report.id
            ? 'border-status-info-500 ring-2 ring-status-info-500/40'
            : 'border-gray-200 dark:border-gray-700',
        ]"
      >
        <button
          class="w-full flex items-center justify-between gap-3 px-3 py-2 text-left"
          @click="store.toggleExpanded(report.id)"
        >
          <div class="min-w-0">
            <p class="text-sm font-medium text-gray-900 dark:text-gray-100 truncate">{{ report.title }}</p>
            <div class="flex items-center gap-2 mt-0.5">
              <span class="text-[10px] px-1.5 py-0.5 rounded bg-gray-100 dark:bg-gray-700 text-gray-600 dark:text-gray-300">{{ report.report_type }}</span>
              <span class="text-[11px] text-gray-400">{{ report.created_at }}</span>
            </div>
          </div>
          <span class="text-gray-400 text-xs shrink-0">{{ store.expandedId === report.id ? '▾' : '▸' }}</span>
        </button>

        <div v-if="store.expandedId === report.id" class="border-t border-gray-100 dark:border-gray-800 px-3 py-3">
          <div v-if="report.period_start || report.period_end" class="text-[11px] text-gray-400 mb-2">
            Period: {{ report.period_start || '…' }} → {{ report.period_end || '…' }}
          </div>
          <div v-if="!store.payloads[report.id]" class="text-xs text-gray-400">Loading report…</div>
          <ReportRenderer
            v-else
            :report-type="report.report_type"
            :meta="store.rowMeta[report.id]"
            :load-more="() => store.loadMoreRows(report.id)"
            :display-hint="report.display_hint"
            :payload="store.payloads[report.id].payload"
          />
          <div class="mt-3 flex items-center justify-between gap-2">
            <div class="flex items-center gap-2">
              <!-- #1536: buttons, NOT plain links. A raw navigation to the export
                   URL sends no Authorization header — Trinity's JWT lives in
                   localStorage and is attached by the api.js interceptor — so an
                   <a href> download answered 401. Goes through the store. -->
              <button
                type="button"
                class="text-xs px-2 py-1 rounded border border-gray-300 dark:border-gray-600 text-gray-600 dark:text-gray-300 hover:bg-gray-50 dark:hover:bg-gray-800 disabled:opacity-50 disabled:cursor-wait"
                :disabled="exporting === report.id + ':xlsx'"
                @click="onExport(report.id, 'xlsx')"
              >{{ exporting === report.id + ':xlsx' ? 'Exporting…' : 'Export .xlsx' }}</button>
              <button
                type="button"
                class="text-xs px-2 py-1 rounded border border-gray-300 dark:border-gray-600 text-gray-600 dark:text-gray-300 hover:bg-gray-50 dark:hover:bg-gray-800 disabled:opacity-50 disabled:cursor-wait"
                :disabled="exporting === report.id + ':pdf'"
                @click="onExport(report.id, 'pdf')"
              >{{ exporting === report.id + ':pdf' ? 'Exporting…' : 'Export PDF' }}</button>
            </div>
            <button
              v-if="canDelete"
              class="text-xs px-2 py-1 rounded border border-red-300 text-red-600 hover:bg-red-50 dark:hover:bg-red-900/20"
              @click="store.deleteReport(report.id)"
            >Delete</button>
          </div>
        </div>
      </li>
    </ul>
  </div>
</template>

<script setup>
import { computed, onMounted, onUnmounted, ref, watch } from 'vue'
import { useReportsStore, downloadReportExport } from '../stores/reports'
import ReportRenderer from './reports/ReportRenderer.vue'
import { useReportDeepLink } from '../composables/useReportDeepLink'

const props = defineProps({
  agentName: { type: String, required: true },
  canDelete: { type: Boolean, default: false },
})

const store = useReportsStore()
// ?report=<id>: open, scroll to and highlight that report after the first load.
const { deepLinkNote, highlightId, applyDeepLink } = useReportDeepLink(store)

// Type options come from what this agent has actually published — there is no
// per-agent stats endpoint, and inventing one for a dropdown would be a new
// surface for a filter the list already answers. Derived from the loaded page,
// so it reflects the current window rather than all time (#1539).
const seenTypes = ref(new Set())
watch(
  () => store.reports,
  (rows) => {
    for (const r of rows || []) seenTypes.value.add(r.report_type)
    seenTypes.value = new Set(seenTypes.value)
  },
  { immediate: true, deep: false },
)
const typeOptions = computed(() => [...seenTypes.value].sort())

const hasActiveFilter = computed(
  () =>
    !!store.filters.report_type ||
    !!store.filters.search ||
    store.filters.hours !== 168,
)

// Debounced so a typed query is one request, not one per keystroke.
let _searchTimer = null
function onSearch(value) {
  if (_searchTimer) clearTimeout(_searchTimer)
  _searchTimer = setTimeout(() => store.setFilter('search', value), 300)
}
onUnmounted(() => {
  if (_searchTimer) clearTimeout(_searchTimer)
})

async function load() {
  store.setAgent(props.agentName)
  await store.fetchReports()
  await applyDeepLink()
}

onMounted(load)
watch(() => props.agentName, load)
onUnmounted(() => store.clearAgent())

// #1536: export goes through the store so the api.js auth interceptor runs.
// A plain <a href> download sent no Bearer token and got 401.
const exporting = ref(null)
async function onExport(reportId, format) {
  exporting.value = `${reportId}:${format}`
  try {
    await downloadReportExport(reportId, format)
  } catch (e) {
    // Surface it rather than failing silently — a 503 here is the #1814
    // "code upgraded without rebuilding the image" case and the detail says so.
    const detail = e?.response?.data?.detail
    window.alert(detail || 'Export failed. Please try again.')
  } finally {
    exporting.value = null
  }
}
</script>
