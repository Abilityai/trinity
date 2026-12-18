<template>
  <div class="space-y-6">
    <!-- ent#253: a failed refresh keeps the dashboard on screen. The refresh
         interval used to overwrite `dashboardData` with `{has_dashboard: false}`
         on any error, so one blip replaced a rendered dashboard with "no
         dashboard" — a statement about the agent produced by a failed request
         (#1926). Sibling banner, never an else-if arm. -->
    <InlineError
      v-if="view.stale"
      :message="staleMessage"
      :detail="loadError"
      retryable
      :retry-label="loading ? 'Retrying…' : 'Try again'"
      @retry="loadDashboard"
      @dismiss="loadError = ''"
    />

    <!-- ONE persistent ScanlineReveal, branching INSIDE the slot (ent#245):
         branches around it would remount and kill the reveal. Replaces this
         panel's bespoke spinner (ent#253 AC #4) and carries reduced-motion.
         Gated on "no data yet", so the poll is invisible. -->
    <ScanlineReveal :loading="awaitingFirstLoad" :reveal="view.state === 'ready'">
      <!-- First load, inside the slot (ent#253 review). ScanlineReveal clips
           its content only during the REVEAL — during the loading phase the
           slot renders normally under a 50%-opacity track. Without this arm the
           chain below falls through to the empty state while `dashboardData` is still
           null, so the panel spent the whole first load telling the operator
           this agent has no dashboard — the exact false claim this pass removes,
           merely dimmed. `LibrarySkillsSection` (the ent#245 reference adopter)
           solves the same problem by gating each terminal on `store.hasLoaded`;
           one placeholder arm is used here instead because it also RESERVES the
           height, so nothing shifts when the content arrives (p4). -->
      <div v-if="awaitingFirstLoad" class="min-h-[8rem]" aria-hidden="true"></div>

      <LoadFailed
        v-else-if="loadFailed"
        title="Couldn't load the dashboard"
        message="The agent did not return its dashboard. This is not the same as an agent without one."
        :detail="loadError"
        :retrying="loading"
        @retry="loadDashboard"
      />

    <!-- Agent Not Running State -->
    <div v-else-if="agentStatus !== 'running'" class="text-center py-8">
      <div class="mx-auto w-16 h-16 bg-gray-100 dark:bg-gray-700 rounded-full flex items-center justify-center mb-4">
        <svg class="w-8 h-8 text-gray-500 dark:text-gray-400" fill="none" stroke="currentColor" viewBox="0 0 24 24">
          <path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M4 5a1 1 0 011-1h14a1 1 0 011 1v2a1 1 0 01-1 1H5a1 1 0 01-1-1V5zM4 13a1 1 0 011-1h6a1 1 0 011 1v6a1 1 0 01-1 1H5a1 1 0 01-1-1v-6zM16 13a1 1 0 011-1h2a1 1 0 011 1v6a1 1 0 01-1 1h-2a1 1 0 01-1-1v-6z" />
        </svg>
      </div>
      <h3 class="text-lg font-medium text-gray-900 dark:text-white">Agent Not Running</h3>
      <p class="mt-2 text-sm text-gray-500 dark:text-gray-400" data-testid="not-running-copy">
        Start the agent to view its dashboard.<template v-if="hasDeclaredMetrics">
          Its recorded metrics above are read from the platform store and do not
          need the agent running.</template>
      </p>
    </div>

    <!-- Error State (only when no cached dashboard available) -->
    <div v-else-if="dashboardData?.error && !dashboardData?.has_dashboard" class="text-center py-8">
      <div class="mx-auto w-16 h-16 bg-status-danger-100 dark:bg-status-danger-900/30 rounded-full flex items-center justify-center mb-4">
        <svg class="w-8 h-8 text-status-danger-500" fill="none" stroke="currentColor" viewBox="0 0 24 24">
          <path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M12 9v2m0 4h.01m-6.938 4h13.856c1.54 0 2.502-1.667 1.732-3L13.732 4c-.77-1.333-2.694-1.333-3.464 0L3.34 16c-.77 1.333.192 3 1.732 3z" />
        </svg>
      </div>
      <h3 class="text-lg font-medium text-gray-900 dark:text-white">Dashboard Error</h3>
      <p class="mt-2 text-sm text-gray-500 dark:text-gray-400 max-w-md mx-auto">
        {{ dashboardData?.error }}
      </p>
    </div>

    <!-- No Dashboard Defined State -->
    <div v-else-if="!dashboardData?.has_dashboard" class="text-center py-8">
      <div class="mx-auto w-16 h-16 bg-gray-100 dark:bg-gray-700 rounded-full flex items-center justify-center mb-4">
        <svg class="w-8 h-8 text-gray-500 dark:text-gray-400" fill="none" stroke="currentColor" viewBox="0 0 24 24">
          <path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M4 5a1 1 0 011-1h14a1 1 0 011 1v2a1 1 0 01-1 1H5a1 1 0 01-1-1V5zM4 13a1 1 0 011-1h6a1 1 0 011 1v6a1 1 0 01-1 1H5a1 1 0 01-1-1v-6zM16 13a1 1 0 011-1h2a1 1 0 011 1v6a1 1 0 01-1 1h-2a1 1 0 01-1-1v-6z" />
        </svg>
      </div>
      <h3 class="text-lg font-medium text-gray-900 dark:text-white">No Dashboard Defined</h3>
      <p class="mt-2 text-sm text-gray-500 dark:text-gray-400 max-w-sm mx-auto" data-testid="no-dashboard-copy">
        <template v-if="hasDeclaredMetrics">
          The declared metrics above are this agent's numbers. A dashboard.yaml
          adds tables, lists and links around them.
        </template>
        <template v-else>
          This agent does not have a dashboard.yaml file.
        </template>
      </p>
      <div class="mt-4 text-xs text-gray-500 dark:text-gray-400">
        Create <code class="bg-gray-100 dark:bg-gray-700 px-1 py-0.5 rounded">~/dashboard.yaml</code> to define a custom dashboard<template v-if="hasDeclaredMetrics">, and bind a widget to a declared metric with a <span class="font-mono">metric:</span> key</template>.
      </div>
    </div>

    <!-- Dashboard Display -->
    <div v-else class="space-y-6">
      <!-- Stale Dashboard Warning Banner -->
      <div v-if="dashboardData.stale" class="rounded-md bg-status-warning-50 dark:bg-status-warning-900/20 border border-status-warning-200 dark:border-status-warning-800 p-3">
        <div class="flex items-start">
          <svg class="w-5 h-5 text-status-warning-400 mt-0.5 flex-shrink-0" fill="none" stroke="currentColor" viewBox="0 0 24 24">
            <path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M12 9v2m0 4h.01m-6.938 4h13.856c1.54 0 2.502-1.667 1.732-3L13.732 4c-.77-1.333-2.694-1.333-3.464 0L3.34 16c-.77 1.333.192 3 1.732 3z" />
          </svg>
          <div class="ml-3 flex-1">
            <p class="text-sm font-medium text-status-warning-800 dark:text-status-warning-200">
              Showing cached dashboard
            </p>
            <p class="mt-1 text-xs text-status-warning-700 dark:text-status-warning-300">
              {{ dashboardData.stale_reason }}
            </p>
          </div>
        </div>
      </div>

      <!-- Widget Validation Warnings Banner -->
      <div v-if="dashboardData.warnings?.length" class="rounded-md bg-state-autonomous-50 dark:bg-state-autonomous-900/20 border border-state-autonomous-200 dark:border-state-autonomous-800 p-3">
        <div class="flex items-start">
          <svg class="w-5 h-5 text-state-autonomous-400 mt-0.5 flex-shrink-0" fill="none" stroke="currentColor" viewBox="0 0 24 24">
            <path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M13 16h-1v-4h-1m1-4h.01M21 12a9 9 0 11-18 0 9 9 0 0118 0z" />
          </svg>
          <div class="ml-3 flex-1">
            <p class="text-sm font-medium text-state-autonomous-800 dark:text-state-autonomous-200">
              {{ dashboardData.warnings.length }} widget{{ dashboardData.warnings.length > 1 ? 's' : '' }} skipped due to validation errors
            </p>
            <ul class="mt-1 text-xs text-state-autonomous-700 dark:text-state-autonomous-300 list-disc list-inside">
              <li v-for="(warning, idx) in dashboardData.warnings" :key="idx">{{ warning }}</li>
            </ul>
          </div>
        </div>
      </div>

      <!-- Header -->
      <div class="flex items-center justify-between">
        <div>
          <h2 class="text-xl font-semibold text-gray-900 dark:text-white">
            {{ dashboardData.config.title }}
          </h2>
          <p v-if="dashboardData.config.description" class="mt-1 text-sm text-gray-500 dark:text-gray-400">
            {{ dashboardData.config.description }}
          </p>
        </div>
        <div class="flex items-center space-x-3 text-xs text-gray-500 dark:text-gray-400">
          <span v-if="dashboardData.last_modified">
            Updated {{ formatRelativeTime(dashboardData.last_modified) }}
          </span>
          <button
            v-if="hasUpdateDashboardPlaybook"
            @click="triggerUpdateDashboard"
            :disabled="updatingDashboard"
            class="inline-flex items-center px-2.5 py-1.5 text-xs font-medium rounded bg-action-primary-50 text-action-primary-700 hover:bg-action-primary-100 dark:bg-action-primary-900/50 dark:text-action-primary-300 dark:hover:bg-action-primary-900/70 disabled:opacity-50"
            title="Run the /update-dashboard skill"
          >
            <svg v-if="updatingDashboard" class="w-3.5 h-3.5 mr-1 animate-spin" fill="none" stroke="currentColor" viewBox="0 0 24 24">
              <path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M4 4v5h.582m15.356 2A8.001 8.001 0 004.582 9m0 0H9m11 11v-5h-.581m0 0a8.003 8.003 0 01-15.357-2m15.357 2H15" />
            </svg>
            <svg v-else class="w-3.5 h-3.5 mr-1" fill="none" stroke="currentColor" viewBox="0 0 24 24">
              <path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M4 4v5h.582m15.356 2A8.001 8.001 0 004.582 9m0 0H9m11 11v-5h-.581m0 0a8.003 8.003 0 01-15.357-2m15.357 2H15" />
            </svg>
            Update Dashboard
          </button>
          <button
            @click="loadDashboard"
            :disabled="loading"
            class="p-1.5 rounded hover:bg-gray-100 dark:hover:bg-gray-700"
            title="Refresh dashboard"
          >
            <svg :class="['w-4 h-4', loading ? 'animate-spin' : '']" fill="none" stroke="currentColor" viewBox="0 0 24 24">
              <path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M4 4v5h.582m15.356 2A8.001 8.001 0 004.582 9m0 0H9m11 11v-5h-.581m0 0a8.003 8.003 0 01-15.357-2m15.357 2H15" />
            </svg>
          </button>
        </div>
      </div>

      <!-- Sections -->
      <div
        v-for="(section, sectionIndex) in dashboardData.config.sections"
        :key="sectionIndex"
        class="space-y-4"
        :class="section.platform_managed ? 'mt-6 pt-6 border-t border-action-primary-200 dark:border-action-primary-800' : ''"
      >
        <!-- Section Header -->
        <div v-if="section.title" class="border-b border-gray-200 dark:border-gray-700 pb-2" :class="section.platform_managed ? 'border-action-primary-200 dark:border-action-primary-800' : ''">
          <div class="flex items-center gap-2">
            <h3 class="text-sm font-semibold uppercase tracking-wider" :class="section.platform_managed ? 'text-action-primary-600 dark:text-action-primary-400' : 'text-gray-900 dark:text-white'">
              {{ section.title }}
            </h3>
            <span v-if="section.platform_managed" class="inline-flex items-center px-2 py-0.5 rounded text-xs font-medium bg-action-primary-100 text-action-primary-700 dark:bg-action-primary-900/50 dark:text-action-primary-300">
              Auto
            </span>
          </div>
          <p v-if="section.description" class="mt-1 text-xs text-gray-500 dark:text-gray-400">
            {{ section.description }}
          </p>
        </div>

        <!-- Widgets Grid -->
        <div
          :class="[
            section.layout === 'list' ? 'space-y-4' : 'grid gap-4',
            section.layout !== 'list' && `grid-cols-1 sm:grid-cols-2 lg:grid-cols-${section.columns || 3}`
          ]"
        >
          <template v-for="(widget, widgetIndex) in section.widgets" :key="widgetIndex">
            <!-- Metric Widget -->
            <div
              v-if="widget.type === 'metric'"
              class="bg-white dark:bg-gray-800 rounded-lg border border-gray-200 dark:border-gray-700 p-4"
              :class="{ 'col-span-2': widget.colspan === 2 }"
            >
              <div class="flex items-baseline justify-between">
                <div class="text-3xl font-bold text-gray-900 dark:text-white">
                  {{ formatValue(widget.value) }}
                  <span v-if="widget.unit" class="text-lg text-gray-500 dark:text-gray-400">{{ widget.unit }}</span>
                </div>
                <div v-if="widget.trend || widget.history?.trend" class="flex items-center text-sm" :class="getTrendColor(widget.trend || widget.history?.trend, widget)" data-testid="widget-trend">
                  <svg v-if="(widget.trend || widget.history?.trend) === 'up'" class="w-4 h-4" fill="currentColor" viewBox="0 0 20 20">
                    <path fill-rule="evenodd" d="M5.293 9.707a1 1 0 010-1.414l4-4a1 1 0 011.414 0l4 4a1 1 0 01-1.414 1.414L11 7.414V15a1 1 0 11-2 0V7.414L6.707 9.707a1 1 0 01-1.414 0z" clip-rule="evenodd" />
                  </svg>
                  <svg v-else-if="(widget.trend || widget.history?.trend) === 'down'" class="w-4 h-4" fill="currentColor" viewBox="0 0 20 20">
                    <path fill-rule="evenodd" d="M14.707 10.293a1 1 0 010 1.414l-4 4a1 1 0 01-1.414 0l-4-4a1 1 0 111.414-1.414L9 12.586V5a1 1 0 012 0v7.586l2.293-2.293a1 1 0 011.414 0z" clip-rule="evenodd" />
                  </svg>
                  <span v-if="widget.trend_value || widget.history?.trend_percent" class="ml-1">
                    {{ widget.trend_value || (widget.history?.trend_percent ? `${widget.history.trend_percent > 0 ? '+' : ''}${widget.history.trend_percent}%` : '') }}
                  </span>
                </div>
              </div>
              <div class="mt-1 text-sm text-gray-500 dark:text-gray-400">{{ widget.label }}</div>
              <div v-if="widget.description" class="mt-1 text-xs text-gray-500 dark:text-gray-400">{{ widget.description }}</div>
              <!-- Sparkline -->
              <SparklineChart
                v-if="widget.history?.values?.length > 1"
                :data="widget.history.values.map(v => v.v)"
                :color="getSparklineColor(widget)"
                :y-max="widget.history.max || 100"
                :width="120"
                :height="24"
                class="mt-2"
              />
              <BoundMetricMark :widget="widget" />
            </div>

            <!-- Status Widget -->
            <div
              v-else-if="widget.type === 'status'"
              class="bg-white dark:bg-gray-800 rounded-lg border border-gray-200 dark:border-gray-700 p-4"
              :class="{ 'col-span-2': widget.colspan === 2 }"
            >
              <span
                class="inline-flex items-center px-2.5 py-1 text-sm font-medium rounded-full"
                :class="getStatusColors(widget.color)"
              >
                {{ widget.value ?? '—' }}
              </span>
              <div class="mt-2 text-sm text-gray-500 dark:text-gray-400">{{ widget.label }}</div>
              <div v-if="widget.description" class="mt-1 text-xs text-gray-500 dark:text-gray-400">{{ widget.description }}</div>
              <BoundMetricMark :widget="widget" />
            </div>

            <!-- Progress Widget -->
            <div
              v-else-if="widget.type === 'progress'"
              class="bg-white dark:bg-gray-800 rounded-lg border border-gray-200 dark:border-gray-700 p-4"
              :class="{ 'col-span-2': widget.colspan === 2 }"
            >
              <div class="flex items-baseline justify-between">
                <span class="text-2xl font-bold text-gray-900 dark:text-white">
                  <template v-if="widget.value === null || widget.value === undefined">—</template>
                  <template v-else>{{ widget.value }}%</template>
                </span>
                <div v-if="widget.history?.trend" class="flex items-center text-sm" :class="getTrendColor(widget.history.trend, widget)" data-testid="widget-trend">
                  <svg v-if="widget.history.trend === 'up'" class="w-4 h-4" fill="currentColor" viewBox="0 0 20 20">
                    <path fill-rule="evenodd" d="M5.293 9.707a1 1 0 010-1.414l4-4a1 1 0 011.414 0l4 4a1 1 0 01-1.414 1.414L11 7.414V15a1 1 0 11-2 0V7.414L6.707 9.707a1 1 0 01-1.414 0z" clip-rule="evenodd" />
                  </svg>
                  <svg v-else-if="widget.history.trend === 'down'" class="w-4 h-4" fill="currentColor" viewBox="0 0 20 20">
                    <path fill-rule="evenodd" d="M14.707 10.293a1 1 0 010 1.414l-4 4a1 1 0 01-1.414 0l-4-4a1 1 0 111.414-1.414L9 12.586V5a1 1 0 012 0v7.586l2.293-2.293a1 1 0 011.414 0z" clip-rule="evenodd" />
                  </svg>
                  <span v-if="widget.history.trend_percent" class="ml-1">{{ widget.history.trend_percent > 0 ? '+' : '' }}{{ widget.history.trend_percent }}%</span>
                </div>
              </div>
              <div class="mt-2 w-full h-2 bg-gray-200 dark:bg-gray-700 rounded-full overflow-hidden">
                <div
                  class="h-full rounded-full transition-all duration-500"
                  :class="getProgressBarColor(widget.color)"
                  :style="{ width: `${Math.min(100, widget.value || 0)}%` }"
                ></div>
              </div>
              <div class="mt-2 text-sm text-gray-500 dark:text-gray-400">{{ widget.label }}</div>
              <!-- Sparkline -->
              <SparklineChart
                v-if="widget.history?.values?.length > 1"
                :data="widget.history.values.map(v => v.v)"
                :color="getSparklineColor(widget)"
                :y-max="100"
                :width="120"
                :height="24"
                class="mt-2"
              />
              <BoundMetricMark :widget="widget" />
            </div>

            <!-- Text Widget -->
            <div
              v-else-if="widget.type === 'text'"
              class="p-2"
              :class="[
                widget.colspan === 2 ? 'col-span-2' : '',
                getTextSize(widget.size),
                getTextColor(widget.color),
                getTextAlign(widget.align)
              ]"
            >
              {{ widget.content }}
            </div>

            <!-- Markdown Widget -->
            <div
              v-else-if="widget.type === 'markdown'"
              class="bg-white dark:bg-gray-800 rounded-lg border border-gray-200 dark:border-gray-700 p-4"
              :class="{ 'col-span-2': widget.colspan === 2 }"
            >
              <div class="prose prose-sm dark:prose-invert max-w-none" v-html="renderMarkdown(widget.content)"></div>
            </div>

            <!-- Table Widget -->
            <div
              v-else-if="widget.type === 'table'"
              class="bg-white dark:bg-gray-800 rounded-lg border border-gray-200 dark:border-gray-700 overflow-hidden"
              :class="{ 'col-span-2': widget.colspan === 2 }"
            >
              <div v-if="widget.title" class="px-4 py-3 border-b border-gray-200 dark:border-gray-700">
                <h4 class="text-sm font-medium text-gray-900 dark:text-white">{{ widget.title }}</h4>
              </div>
              <!-- #1925 triage — NOT a tab strip: a bounded wide table. Horizontal scroll
                   INSIDE the container is the correct treatment for unbounded column width
                   (design-system principle 7); collapsing columns into a "More" menu would
                   hide data, not navigation. Left as-is deliberately so a later audit does
                   not re-flag it. -->
              <div class="overflow-x-auto">
                <table class="min-w-full divide-y divide-gray-200 dark:divide-gray-700">
                  <thead class="bg-gray-50 dark:bg-gray-900">
                    <tr>
                      <th
                        v-for="col in widget.columns"
                        :key="col.key"
                        class="px-4 py-2 text-left text-xs font-medium text-gray-500 dark:text-gray-400 uppercase tracking-wider"
                      >
                        {{ col.label }}
                      </th>
                    </tr>
                  </thead>
                  <tbody class="divide-y divide-gray-200 dark:divide-gray-700">
                    <tr v-for="(row, rowIndex) in getTableRows(widget)" :key="rowIndex">
                      <td
                        v-for="col in widget.columns"
                        :key="col.key"
                        class="px-4 py-2 text-sm text-gray-700 dark:text-gray-300"
                      >
                        {{ row[col.key] }}
                      </td>
                    </tr>
                  </tbody>
                </table>
              </div>
            </div>

            <!-- List Widget -->
            <div
              v-else-if="widget.type === 'list'"
              class="bg-white dark:bg-gray-800 rounded-lg border border-gray-200 dark:border-gray-700 p-4"
              :class="{ 'col-span-2': widget.colspan === 2 }"
            >
              <div v-if="widget.title" class="mb-2 text-sm font-medium text-gray-900 dark:text-white">
                {{ widget.title }}
              </div>
              <ul :class="getListStyle(widget.style)">
                <li
                  v-for="(item, itemIndex) in getListItems(widget)"
                  :key="itemIndex"
                  class="text-sm text-gray-700 dark:text-gray-300"
                >
                  {{ item }}
                </li>
              </ul>
            </div>

            <!-- Link Widget -->
            <div
              v-else-if="widget.type === 'link'"
              class="p-2"
              data-testid="dashboard-link-widget"
              :class="{ 'col-span-2': widget.colspan === 2 }"
            >
              <!-- Only a web address or a path in this app becomes a link (utils/webLink.js). -->
              <a
                v-if="linkHref(widget.url)"
                :href="linkHref(widget.url)"
                :target="widget.external ? '_blank' : '_self'"
                :class="getLinkStyle(widget)"
              >
                {{ widget.label }}
                <svg v-if="widget.external" class="inline w-3 h-3 ml-1" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                  <path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M10 6H6a2 2 0 00-2 2v10a2 2 0 002 2h10a2 2 0 002-2v-4M14 4h6m0 0v6m0-6L10 14" />
                </svg>
              </a>
              <span
                v-else
                class="text-sm"
                title="Not a web address, so it is not opened as a link"
              >{{ widget.label }}</span>
            </div>

            <!-- Divider Widget -->
            <div
              v-else-if="widget.type === 'divider'"
              class="col-span-full"
            >
              <hr class="border-gray-200 dark:border-gray-700" />
            </div>

            <!-- Spacer Widget -->
            <div
              v-else-if="widget.type === 'spacer'"
              :class="[
                'col-span-full',
                widget.size === 'sm' ? 'h-2' : widget.size === 'lg' ? 'h-8' : 'h-4'
              ]"
            ></div>

            <!-- Image Widget -->
            <div
              v-else-if="widget.type === 'image'"
              class="bg-white dark:bg-gray-800 rounded-lg border border-gray-200 dark:border-gray-700 overflow-hidden"
              :class="{ 'col-span-2': widget.colspan === 2 }"
            >
              <img
                :src="getImageUrl(widget.src)"
                :alt="widget.alt"
                class="w-full h-auto"
              />
              <div v-if="widget.caption" class="px-4 py-2 text-xs text-gray-500 dark:text-gray-400 text-center">
                {{ widget.caption }}
              </div>
            </div>
          </template>
        </div>
      </div>
    </div>
    </ScanlineReveal>
  </div>
</template>

<script setup>
import { ref, computed, onMounted, onUnmounted, watch } from 'vue'
import { renderMarkdown } from '../utils/markdown'
import { linkHref } from '../utils/webLink'
import { useAgentsStore } from '../stores/agents'
import { useAuthStore } from '../stores/auth'
import axios from 'axios'
import SparklineChart from './SparklineChart.vue'
import BoundMetricMark from './BoundMetricMark.vue'
import { trendClasses, sparklineColor } from '../utils/metricFormat'
import ScanlineReveal from './ScanlineReveal.vue'
import LoadFailed from './LoadFailed.vue'
import InlineError from './InlineError.vue'
import { viewState, staleBannerMessage } from '../utils/loadingState'
import { apiErrorMessage } from '../utils/apiError'
import { isGateRefusal, pendingApprovalMessage, PENDING_NOTICE_TOAST } from '../utils/skillGate'

const props = defineProps({
  agentName: {
    type: String,
    required: true
  },
  agentStatus: {
    type: String,
    default: 'stopped'
  },
  // ent#479: `DeclaredMetricsTiles` is mounted as this panel's SIBLING and is
  // already showing the agent's numbers. When it is, "No Dashboard Defined"
  // stops being the whole story — the copy below says what a `dashboard.yaml`
  // would ADD rather than implying the agent has nothing to show.
  hasDeclaredMetrics: {
    type: Boolean,
    default: false
  },
  // AgentDetail's toast host (`useNotification`), as A2aPanel takes it.
  notify: { type: Function, default: null }
})

const agentsStore = useAgentsStore()
const authStore = useAuthStore()
const dashboardData = ref(null)
const loading = ref(true)
const loadError = ref('')
const lastLoadedAt = ref(null)
const hasUpdateDashboardPlaybook = ref(false)
const updatingDashboard = ref(false)
let refreshInterval = null

// ent#253: `loading` stays "fetch in flight" (it drives the Retry label); the
// template gates on "no data yet" (`dashboardData === null`), so the scheduled
// refresh swaps values in place and is invisible.
const loadDashboard = async () => {
  loading.value = true
  try {
    const response = await agentsStore.getAgentDashboard(props.agentName)
    dashboardData.value = response
    lastLoadedAt.value = new Date()
    loadError.value = ''
  } catch (error) {
    // Keep what the agent last published; a failed refresh does not unpublish
    // it. The banner above says the reading is stale and offers the retry.
    // Review: a request that resolves AFTER the agent stopped must not
    // write its error. The `agentStatus` watcher clears `loadError`
    // synchronously on the transition, but this catch lands later and used to
    // write unconditionally — so stopping an agent mid-fetch reproduced the
    // blocking symptom by ordering alone, which is exactly the wedged-agent
    // case an operator is most likely to hit.
    if (props.agentStatus !== 'running') return
    loadError.value = error?.response?.data?.detail || error?.message || 'Request failed'
  } finally {
    loading.value = false
  }
}

const view = computed(() => viewState({
  loading: loading.value,
  hasLoaded: dashboardData.value !== null,
  error: loadError.value,
  // Review finding: `count` defaults to 1, so `state` was 'ready' for every
  // successful response INCLUDING an empty one — and `ScanlineReveal`'s
  // contract is `reveal: false` when loading ended without real data, so the
  // celebratory 550ms wipe played over the "No Dashboard Defined" empty state.
  count: dashboardData.value?.has_dashboard ? 1 : 0,
}))
const firstLoad = computed(() => view.value.state === 'loading')
// ent#253 review: `viewState` ignores `loading` by design, so on a STOPPED
// agent — where onMounted never fetches — `hasLoaded` is false forever and
// `firstLoad` stays true for the life of the mount. Gated only on that, the
// placeholder arm above wins permanently and the "Agent Not Running" arm
// below is unreachable: a blank, dimmed, wordless panel under a track stuck
// at :loading. The placeholder is a claim that data is COMING, which is only
// true while a fetch can happen. The primitive takes the same gate, or it
// animates behind the not-running copy.
const awaitingFirstLoad = computed(() => firstLoad.value && props.agentStatus === 'running')
const loadFailed = computed(() => view.value.state === 'failed')
const staleMessage = computed(() => staleBannerMessage('the dashboard', lastLoadedAt.value))

// Check if agent has an update-dashboard playbook
const checkUpdateDashboardPlaybook = async () => {
  try {
    const response = await axios.get(`/api/agents/${props.agentName}/playbooks`, {
      headers: authStore.authHeader
    })
    const skills = response.data?.skills || response.data || []
    hasUpdateDashboardPlaybook.value = skills.some(
      s => s.name === 'update-dashboard'
    )
  } catch {
    hasUpdateDashboardPlaybook.value = false
  }
}

// Trigger the /update-dashboard playbook via task endpoint
const triggerUpdateDashboard = async () => {
  updatingDashboard.value = true
  try {
    const response = await axios.post(`/api/agents/${props.agentName}/task`, {
      message: '/update-dashboard'
    }, {
      headers: authStore.authHeader
    })
    // trinity#3274: a gated playbook — nothing ran, so there is nothing to wait for.
    const held = pendingApprovalMessage(response)
    if (held) {
      if (props.notify) props.notify(held, 'info', PENDING_NOTICE_TOAST)
      updatingDashboard.value = false
      return
    }
    // Wait a bit then refresh the dashboard to show updated data
    setTimeout(() => {
      loadDashboard()
      updatingDashboard.value = false
    }, 5000)
  } catch (error) {
    console.error('Failed to trigger update-dashboard:', error)
    if (isGateRefusal(error) && props.notify) props.notify(apiErrorMessage(error), 'error')
    updatingDashboard.value = false
  }
}

// Format value with locale
const formatValue = (value) => {
  if (value === null || value === undefined) return '-'
  if (typeof value === 'number') {
    return value.toLocaleString('en-US', { maximumFractionDigits: 2 })
  }
  return value
}

// Format relative time
const formatRelativeTime = (isoString) => {
  if (!isoString) return ''
  const date = new Date(isoString)
  const now = new Date()
  const diffSeconds = Math.floor((now - date) / 1000)
  if (diffSeconds < 60) return 'just now'
  if (diffSeconds < 3600) return `${Math.floor(diffSeconds / 60)}m ago`
  if (diffSeconds < 86400) return `${Math.floor(diffSeconds / 3600)}h ago`
  return `${Math.floor(diffSeconds / 86400)}d ago`
}

// renderMarkdown imported from utils/markdown

// A widget bound to a declared metric (ent#730) colours its trend by the
// registry's `direction`, through the same rule as the declared-metric tiles,
// so rising `down_good` spend is red and a `neutral` metric is not judged.
// Truthy `metric` AND `bound === true`: the backend never touches a widget
// without `metric:`, so `bound` there is whatever the author typed.
const isBoundToMetric = (widget) => Boolean(widget?.metric) && widget.bound === true

// Get trend color
const getTrendColor = (trend, widget) => {
  if (isBoundToMetric(widget)) return trendClasses(trend, widget.direction)
  if (trend === 'up') return 'text-status-success-600'
  if (trend === 'down') return 'text-status-danger-600'
  return 'text-gray-500'
}

// Get sparkline color based on trend
const getSparklineColor = (widget) => {
  if (isBoundToMetric(widget)) return sparklineColor(widget.history?.trend, widget.direction)
  const trend = widget.history?.trend
  if (trend === 'up') return '#10b981'  // green-500
  if (trend === 'down') return '#ef4444'  // red-500
  return '#3b82f6'  // blue-500 (stable)
}

// Get status badge colors
const getStatusColors = (color) => {
  const colorMap = {
    green: 'bg-status-success-100 text-status-success-800 dark:bg-status-success-900/50 dark:text-status-success-300',
    red: 'bg-status-danger-100 text-status-danger-800 dark:bg-status-danger-900/50 dark:text-status-danger-300',
    yellow: 'bg-status-warning-100 text-status-warning-800 dark:bg-status-warning-900/50 dark:text-status-warning-300',
    gray: 'bg-gray-100 text-gray-600 dark:bg-gray-700 dark:text-gray-300',
    blue: 'bg-status-info-100 text-status-info-800 dark:bg-status-info-900/50 dark:text-status-info-300',
    orange: 'bg-status-urgent-100 text-status-urgent-800 dark:bg-status-urgent-900/50 dark:text-status-urgent-300',
    purple: 'bg-accent-purple-100 text-accent-purple-800 dark:bg-accent-purple-900/50 dark:text-accent-purple-300'
  }
  return colorMap[color] || colorMap.gray
}

// Get progress bar color
const getProgressBarColor = (color) => {
  const colorMap = {
    green: 'bg-status-success-500',
    red: 'bg-status-danger-500',
    yellow: 'bg-status-warning-500',
    blue: 'bg-blue-500',
    orange: 'bg-status-urgent-500',
    purple: 'bg-accent-purple-500'
  }
  return colorMap[color] || 'bg-blue-500'
}

// Text helpers
const getTextSize = (size) => {
  const sizes = { xs: 'text-xs', sm: 'text-sm', md: 'text-base', lg: 'text-lg' }
  return sizes[size] || 'text-sm'
}

const getTextColor = (color) => {
  if (color === 'gray') return 'text-gray-500 dark:text-gray-400'
  return 'text-gray-700 dark:text-gray-300'
}

const getTextAlign = (align) => {
  const aligns = { left: 'text-left', center: 'text-center', right: 'text-right' }
  return aligns[align] || 'text-left'
}

// Table helpers
const getTableRows = (widget) => {
  if (!widget.rows) return []
  const maxRows = widget.max_rows || widget.rows.length
  return widget.rows.slice(0, maxRows)
}

// List helpers
const getListStyle = (style) => {
  if (style === 'number') return 'list-decimal list-inside space-y-1'
  if (style === 'none') return 'space-y-1'
  return 'list-disc list-inside space-y-1'
}

const getListItems = (widget) => {
  if (!widget.items) return []
  const maxItems = widget.max_items || widget.items.length
  return widget.items.slice(0, maxItems)
}

// Link helpers
const getLinkStyle = (widget) => {
  if (widget.style === 'button') {
    const colorClasses = {
      blue: 'bg-blue-600 hover:bg-blue-700 text-white',
      green: 'bg-status-success-600 hover:bg-status-success-700 text-white',
      red: 'bg-status-danger-600 hover:bg-status-danger-700 text-white',
      gray: 'bg-gray-600 hover:bg-gray-700 text-white'
    }
    return `inline-flex items-center px-4 py-2 rounded-md text-sm font-medium ${colorClasses[widget.color] || colorClasses.blue}`
  }
  return 'text-blue-600 hover:text-blue-800 dark:text-blue-400 dark:hover:text-blue-300 text-sm underline'
}

// Image URL helper
const getImageUrl = (src) => {
  if (!src) return ''
  // If it starts with /files/, prepend the agent files API path
  if (src.startsWith('/files/')) {
    return `/api/agents/${props.agentName}/files/preview?path=${encodeURIComponent(src.replace('/files/', ''))}`
  }
  return src
}

// Auto-refresh
const startRefresh = () => {
  if (refreshInterval) clearInterval(refreshInterval)
  const refreshSeconds = dashboardData.value?.config?.refresh || 30
  refreshInterval = setInterval(() => {
    if (props.agentStatus === 'running') {
      loadDashboard()
    }
  }, refreshSeconds * 1000)
}

const stopRefresh = () => {
  if (refreshInterval) {
    clearInterval(refreshInterval)
    refreshInterval = null
  }
}

// Watch for agent changes
watch(() => props.agentName, (newName, oldName) => {
  if (newName && newName !== oldName) {
    dashboardData.value = null
    loadError.value = ''
    lastLoadedAt.value = null
    hasUpdateDashboardPlaybook.value = false
    stopRefresh()
    if (props.agentStatus === 'running') {
      loadDashboard()
      checkUpdateDashboardPlaybook()
      startRefresh()
    } else {
      loading.value = false
    }
  }
})

watch(() => props.agentStatus, (newStatus) => {
  if (newStatus === 'running') {
    loadDashboard()
    checkUpdateDashboardPlaybook()
    startRefresh()
  } else {
    stopRefresh()
    // Review finding: with the request-shaped arms now ahead of it in the
    // chain, a failed FIRST load outranks "Agent Not Running" — and nothing
    // cleared `loadError` on the way to stopped. So an agent that 502'd while
    // booting kept showing "Couldn't load the dashboard" with a Retry that can only
    // fail again, where the not-running copy belongs; and with data on screen,
    // the stale banner stayed pinned above it. The error described a request
    // that is no longer possible, so it goes with the run state that made it
    // impossible — mirroring what the `agentName` watcher already does.
    loadError.value = ''
  }
})

onMounted(() => {
  if (props.agentStatus === 'running') {
    loadDashboard()
    checkUpdateDashboardPlaybook()
    startRefresh()
  } else {
    loading.value = false
  }
})

onUnmounted(() => {
  stopRefresh()
})
</script>
