<template>
  <div class="space-y-6">
    <!-- Header with Create Button -->
    <div class="flex justify-between items-center">
      <div>
        <h3 class="text-lg font-medium text-gray-900 dark:text-white">Scheduled Tasks</h3>
        <p class="text-sm text-gray-500 dark:text-gray-400">Automate agent tasks with cron schedules</p>
      </div>
      <button
        @click="showCreateForm = true"
        class="inline-flex items-center px-4 py-2 border border-transparent text-sm font-medium rounded-md shadow-sm text-white bg-action-primary-600 hover:bg-action-primary-700 focus:outline-none focus:ring-2 focus:ring-offset-2 focus:ring-action-primary-500"
      >
        <svg class="w-4 h-4 mr-2" fill="none" stroke="currentColor" viewBox="0 0 24 24">
          <path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M12 6v6m0 0v6m0-6h6m-6 0H6" />
        </svg>
        New Schedule
      </button>
    </div>

    <!-- #1796: autonomy is the master gate for every schedule on this agent.
         With it off the scheduler fires each job on time and discards it
         without writing an execution row, so the tab would otherwise look
         completely healthy while nothing ever runs. -->
    <div
      v-if="!autonomyEnabled && enabledScheduleCount > 0"
      class="rounded-md border border-amber-300 dark:border-amber-700 bg-amber-50 dark:bg-amber-900/20 p-4"
    >
      <div class="flex items-start">
        <svg class="w-5 h-5 mr-3 mt-0.5 flex-shrink-0 text-amber-600 dark:text-amber-400" fill="none" stroke="currentColor" viewBox="0 0 24 24">
          <path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M12 9v2m0 4h.01M5.07 19H19a2 2 0 001.75-2.96l-6.93-12a2 2 0 00-3.5 0l-6.93 12A2 2 0 005.07 19z" />
        </svg>
        <div class="flex-1">
          <p class="text-sm font-medium text-amber-800 dark:text-amber-200">
            Autonomy is off — {{ enabledScheduleCount === 1 ? 'this schedule will not fire' : `these ${enabledScheduleCount} schedules will not fire` }}
          </p>
          <p class="mt-1 text-sm text-amber-700 dark:text-amber-300">
            Autonomy mode is the master switch for scheduled work on this agent. While it is off, each run is skipped silently and no execution is recorded.
          </p>
          <button
            @click="$emit('enable-autonomy')"
            class="mt-3 inline-flex items-center px-3 py-1.5 border border-transparent text-sm font-medium rounded-md text-white bg-amber-600 hover:bg-amber-700 focus:outline-none focus:ring-2 focus:ring-offset-2 focus:ring-amber-500"
          >
            Enable autonomy
          </button>
        </div>
      </div>
    </div>

    <!-- Create/Edit Form Modal -->
    <div v-if="showCreateForm || editingSchedule" class="fixed inset-0 z-50 overflow-y-auto">
      <div class="flex items-center justify-center min-h-screen px-4">
        <div class="fixed inset-0 bg-gray-500 bg-opacity-75" @click="closeForm"></div>
        <div class="bg-white dark:bg-gray-800 rounded-lg shadow-xl max-w-md w-full relative z-10 p-6">
          <h3 class="text-lg font-medium text-gray-900 dark:text-white mb-4">
            {{ editingSchedule ? 'Edit Schedule' : 'Create Schedule' }}
          </h3>

          <!-- #4281: a share holder's schedule runs with their access, not the
               owner's. Say so before they save, not after a run fails. -->
          <p
            v-if="!editingSchedule && !ownerTier"
            class="mb-4 rounded-md border border-status-warning-200 bg-status-warning-50 p-3 text-[12.5px] text-status-warning-700 dark:border-status-warning-500/30 dark:bg-status-warning-500/10 dark:text-status-warning-300"
            data-testid="schedule-create-share-notice"
          >
            This agent is shared with you, so a schedule you create runs with your access: no shell commands and no tools the owner added. The agent's owner can take it over to give its runs the owner's access.
          </p>

          <form @submit.prevent="saveSchedule" class="space-y-4">
            <div>
              <label class="block text-sm font-medium text-gray-700 dark:text-gray-300 mb-1">Name</label>
              <input
                v-model="formData.name"
                type="text"
                required
                placeholder="Daily report"
                class="w-full px-3 py-2 border border-gray-300 dark:border-gray-600 dark:bg-gray-700 dark:text-white rounded-md focus:outline-none focus:ring-2 focus:ring-action-primary-500"
              />
            </div>

            <div>
              <label class="block text-sm font-medium text-gray-700 dark:text-gray-300 mb-1">Cron Expression</label>
              <input
                v-model="formData.cron_expression"
                type="text"
                required
                placeholder="0 9 * * *"
                @blur="cronTouched = true"
                class="w-full px-3 py-2 border border-gray-300 dark:border-gray-600 dark:bg-gray-700 dark:text-white rounded-md font-mono focus:outline-none focus:ring-2 focus:ring-action-primary-500"
              />
              <!-- #925: the format hint doubles as the reserved error slot — one
                   footprint (min-h-8 ≈ the hint's own 2 wrapped lines), so the
                   modal never jumps when validation kicks in (p4/p6). -->
              <p
                class="text-xs mt-1 min-h-8"
                :class="showCronError ? 'text-status-danger-600 dark:text-status-danger-400' : 'text-gray-500 dark:text-gray-400'"
              >
                <template v-if="showCronError"><span data-testid="cron-error">{{ cronVerdict.error }}</span></template>
                <template v-else>Format: minute hour day month day_of_week (e.g., "0 9 * * *" for 9 AM daily)</template>
              </p>
              <div class="mt-1 flex flex-wrap gap-1">
                <!-- #925: presets come from the exported CRON_PRESETS so "presets
                     never warn" is tested against the shipped list. -->
                <button
                  v-for="p in CRON_PRESETS"
                  :key="p.expression"
                  type="button"
                  @click="setCronPreset(p.expression)"
                  class="text-xs px-2 py-0.5 bg-gray-100 dark:bg-gray-700 rounded hover:bg-gray-200 dark:hover:bg-gray-600 dark:text-gray-300"
                >{{ p.label }}</button>
              </div>
            </div>

            <div>
              <label class="block text-sm font-medium text-gray-700 dark:text-gray-300 mb-1">Task Message</label>
              <textarea
                v-model="formData.message"
                required
                rows="3"
                placeholder="Generate and post the daily analytics report..."
                class="w-full px-3 py-2 border border-gray-300 dark:border-gray-600 dark:bg-gray-700 dark:text-white rounded-md focus:outline-none focus:ring-2 focus:ring-action-primary-500"
              ></textarea>
              <p class="text-xs text-gray-500 dark:text-gray-400 mt-1">This message will be sent to the agent when the schedule triggers</p>
            </div>

            <div>
              <label class="block text-sm font-medium text-gray-700 dark:text-gray-300 mb-1">Description (optional)</label>
              <input
                v-model="formData.description"
                type="text"
                placeholder="Optional description"
                class="w-full px-3 py-2 border border-gray-300 dark:border-gray-600 dark:bg-gray-700 dark:text-white rounded-md focus:outline-none focus:ring-2 focus:ring-action-primary-500"
              />
            </div>

            <!-- Model Selector (#831) -->
            <div>
              <ModelSelector
                v-model="formData.model"
                label="Model"
                :platformDefault="platformDefaultModel"
              />
              <p class="text-xs text-gray-500 dark:text-gray-400 mt-1">
                Leave blank to use the platform default
                <span v-if="platformDefaultModel" class="font-mono">({{ platformDefaultModel }})</span>.
              </p>
            </div>

            <div class="grid grid-cols-2 gap-4">
              <div>
                <label class="block text-sm font-medium text-gray-700 dark:text-gray-300 mb-1">Timezone</label>
                <select
                  v-model="formData.timezone"
                  class="w-full px-3 py-2 border border-gray-300 dark:border-gray-600 dark:bg-gray-700 dark:text-white rounded-md focus:outline-none focus:ring-2 focus:ring-action-primary-500"
                >
                  <option value="UTC">UTC</option>
                  <option value="America/New_York">America/New_York (EST/EDT)</option>
                  <option value="America/Los_Angeles">America/Los_Angeles (PST/PDT)</option>
                  <option value="Europe/London">Europe/London (GMT/BST)</option>
                  <option value="Europe/Paris">Europe/Paris (CET/CEST)</option>
                  <option value="Asia/Tokyo">Asia/Tokyo (JST)</option>
                  <option value="Asia/Shanghai">Asia/Shanghai (CST)</option>
                </select>
              </div>
              <div>
                <label class="block text-sm font-medium text-gray-700 dark:text-gray-300 mb-1">Timeout</label>
                <select
                  v-model="formData.timeout_seconds"
                  class="w-full px-3 py-2 border border-gray-300 dark:border-gray-600 dark:bg-gray-700 dark:text-white rounded-md focus:outline-none focus:ring-2 focus:ring-action-primary-500"
                >
                  <option :value="300">5 minutes</option>
                  <option :value="900">15 minutes</option>
                  <option :value="1800">30 minutes</option>
                  <option :value="3600">1 hour (default)</option>
                  <option :value="7200">2 hours</option>
                </select>
              </div>
            </div>

            <!-- Retry Configuration (RETRY-001) -->
            <div class="grid grid-cols-2 gap-4">
              <div>
                <label class="block text-sm font-medium text-gray-700 dark:text-gray-300 mb-1">Max Retries</label>
                <select
                  v-model="formData.max_retries"
                  class="w-full px-3 py-2 border border-gray-300 dark:border-gray-600 dark:bg-gray-700 dark:text-white rounded-md focus:outline-none focus:ring-2 focus:ring-action-primary-500"
                >
                  <option :value="0">Disabled (default)</option>
                  <option :value="1">1 retry</option>
                  <option :value="2">2 retries</option>
                  <option :value="3">3 retries</option>
                  <option :value="5">5 retries</option>
                </select>
              </div>
              <div>
                <label class="block text-sm font-medium text-gray-700 dark:text-gray-300 mb-1">Retry Delay</label>
                <select
                  v-model="formData.retry_delay_seconds"
                  class="w-full px-3 py-2 border border-gray-300 dark:border-gray-600 dark:bg-gray-700 dark:text-white rounded-md focus:outline-none focus:ring-2 focus:ring-action-primary-500"
                >
                  <option :value="30">30 seconds</option>
                  <option :value="60">1 minute (default)</option>
                  <option :value="120">2 minutes</option>
                  <option :value="300">5 minutes</option>
                  <option :value="600">10 minutes</option>
                </select>
              </div>
            </div>
            <p class="text-xs text-gray-500 dark:text-gray-400 -mt-2">
              Auto-retry failed executions. Rate-limited (429) failures use 2x delay.
            </p>

            <!-- Allowed Tools Section -->
            <div>
              <div class="flex items-center justify-between mb-2">
                <label class="block text-sm font-medium text-gray-700 dark:text-gray-300">Allowed Tools</label>
                <button
                  type="button"
                  @click="toggleAllTools"
                  class="text-xs px-2 py-1 rounded"
                  :class="formData.allowed_tools === null ? 'bg-action-primary-100 dark:bg-action-primary-900/30 text-action-primary-700 dark:text-action-primary-300' : 'bg-gray-100 dark:bg-gray-700 text-gray-700 dark:text-gray-300 hover:bg-gray-200 dark:hover:bg-gray-600'"
                >
                  {{ formData.allowed_tools === null ? 'All Tools (Unrestricted)' : 'Enable All' }}
                </button>
              </div>
              <div v-if="formData.allowed_tools !== null" class="space-y-3">
                <div v-for="category in toolCategories" :key="category.name">
                  <p class="text-xs font-medium text-gray-500 dark:text-gray-400 mb-1">{{ category.name }}</p>
                  <div class="flex flex-wrap gap-2">
                    <label
                      v-for="tool in category.tools"
                      :key="tool.value"
                      class="inline-flex items-center px-2 py-1 rounded text-xs cursor-pointer transition-colors"
                      :class="isToolSelected(tool.value) ? 'bg-action-primary-100 dark:bg-action-primary-900/30 text-action-primary-700 dark:text-action-primary-300' : 'bg-gray-100 dark:bg-gray-700 text-gray-600 dark:text-gray-400 hover:bg-gray-200 dark:hover:bg-gray-600'"
                    >
                      <input
                        type="checkbox"
                        :value="tool.value"
                        :checked="isToolSelected(tool.value)"
                        @change="toggleTool(tool.value)"
                        class="sr-only"
                      />
                      {{ tool.label }}
                    </label>
                  </div>
                </div>
              </div>
              <p class="text-xs text-gray-500 dark:text-gray-400 mt-1">
                {{ formData.allowed_tools === null ? 'Agent can use any tool' : `${formData.allowed_tools.length} tool(s) selected` }}
              </p>
            </div>

            <div class="flex items-center">
              <input
                v-model="formData.enabled"
                type="checkbox"
                id="enabled"
                class="h-4 w-4 text-action-primary-600 focus:ring-action-primary-500 border-gray-300 rounded"
              />
              <label for="enabled" class="ml-2 text-sm text-gray-700 dark:text-gray-300">Enable schedule immediately</label>
            </div>

            <div v-if="formError" class="p-3 bg-status-danger-50 dark:bg-status-danger-900/30 text-status-danger-700 dark:text-status-danger-300 text-sm rounded-md">
              {{ formError }}
            </div>

            <div class="flex justify-end space-x-3 pt-4">
              <button
                type="button"
                @click="closeForm"
                class="px-4 py-2 text-sm font-medium text-gray-700 dark:text-gray-300 bg-white dark:bg-gray-700 border border-gray-300 dark:border-gray-600 rounded-md hover:bg-gray-50 dark:hover:bg-gray-600"
              >
                Cancel
              </button>
              <!-- #925: disabled ONLY for non-empty-AND-invalid cron — an empty
                   cron keeps the native `required` bubble path for the form. -->
              <button
                type="submit"
                :disabled="formLoading || submitBlockedByCron"
                class="px-4 py-2 text-sm font-medium text-white bg-action-primary-600 border border-transparent rounded-md hover:bg-action-primary-700 disabled:bg-gray-400"
              >
                <span v-if="formLoading" class="flex items-center">
                  <svg class="animate-spin -ml-1 mr-2 h-4 w-4" fill="none" viewBox="0 0 24 24">
                    <circle class="opacity-25" cx="12" cy="12" r="10" stroke="currentColor" stroke-width="4"></circle>
                    <path class="opacity-75" fill="currentColor" d="M4 12a8 8 0 018-8V0C5.373 0 0 5.373 0 12h4z"></path>
                  </svg>
                  Saving...
                </span>
                <span v-else>{{ editingSchedule ? 'Update' : 'Create' }}</span>
              </button>
            </div>
          </form>
        </div>
      </div>
    </div>

    <!-- Action failure (#1926) — enable/disable used to fail to console only
         (the row silently snapped back), and delete/trigger used a native
         alert(). Both now surface here and persist until dismissed. -->
    <InlineError
      v-if="actionError"
      class="mb-4"
      :message="actionError"
      :detail="actionErrorDetail"
      @dismiss="clearActionError"
    />

    <!-- Schedules List -->
    <!-- #1634: the spinner means "no data yet", never "fetch in flight"
         (design-system p4/p5/p13/p14). Gating on the in-flight flag alone
         unmounted the whole list on every refetch — the document collapsed to
         spinner height and the browser clamped window.scrollY to 0, so toggling
         a row threw the page back to the top. Matches ExecutionsPanel /
         LoopsPanel / TasksPanel / ReportsPanel / RoomsRail / CompatibilityPanel. -->
    <!-- #1921: row-shaped, in the list's own footprint. The gate is already
         "no data yet" and is unchanged. -->
    <div v-if="loading && schedules.length === 0" class="p-4" aria-busy="true">
      <SkeletonLoader variant="rows" :count="4" height="3.5rem" gap="0.5rem" />
      <span class="sr-only">Loading schedules…</span>
    </div>

    <!-- Failed list fetch (#1926) — "No schedules configured" on a failed fetch
         invites the user to create a duplicate schedule. Gated on "no data":
         once rows are on screen, letting this panel replace them would unmount
         the list mid-refetch — the #1634 scroll clamp by another door. The
         data-on-screen refetch failure renders as a dense banner above the
         list instead (below). -->
    <LoadFailed
      v-else-if="loadError && schedules.length === 0"
      title="Couldn't load schedules"
      message="The schedule list didn't load, so what you see may be incomplete. Try again."
      :detail="loadError"
      :retrying="loading"
      @retry="loadSchedules"
    />

    <div v-else-if="schedules.length === 0" class="text-center py-12 bg-gray-50 dark:bg-gray-800 rounded-lg">
      <svg class="mx-auto h-12 w-12 text-gray-500 dark:text-gray-400" fill="none" stroke="currentColor" viewBox="0 0 24 24">
        <path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M12 8v4l3 3m6-3a9 9 0 11-18 0 9 9 0 0118 0z" />
      </svg>
      <p class="mt-2 text-gray-500 dark:text-gray-400">No schedules configured</p>
      <p class="text-sm text-gray-500 dark:text-gray-400">A schedule is what makes this agent autonomous — it runs without you.</p>
      <!-- ent#238: an empty view with no way out is a dead end. The primary
           action is the same one the header carries, so the user never has to
           go hunting for it from the state that needs it most. -->
      <button
        @click="showCreateForm = true"
        data-testid="schedules-empty-create"
        class="mt-4 inline-flex items-center px-4 py-2 border border-transparent shadow-sm text-sm font-medium rounded-md text-white bg-action-primary-600 hover:bg-action-primary-700"
      >
        Create a schedule
      </button>
    </div>

    <div v-else class="space-y-4">
      <!-- Refetch failed with data on screen (#1926 × #1634): same failure,
           non-unmounting form — the stale rows stay put and keep their scroll
           position; the banner names the staleness and carries the retry. -->
      <LoadFailed
        v-if="loadError"
        dense
        title="Couldn't refresh schedules"
        message="Showing the last loaded list — it may be stale."
        :detail="loadError"
        :retrying="loading"
        @retry="loadSchedules"
      />
      <div
        v-for="schedule in schedules"
        :key="schedule.id"
        data-testid="schedule-row"
        :data-schedule-id="schedule.id"
        class="bg-white dark:bg-gray-800 border border-gray-200 dark:border-gray-700 rounded-lg p-4 hover:shadow-sm transition-shadow"
      >
        <!-- #4281: the text and the action icons share a line only while both
             fit. The text column can't shrink below its widest unbreakable
             piece (the run-tier badge never wraps), so when that and the icons
             don't fit side by side, the icons wrap onto their own line instead
             of running off the card. Decided by content width, not breakpoint. -->
        <div class="flex flex-wrap justify-between items-start gap-x-4 gap-y-2">
          <div class="flex-1">
            <!-- #4281: wraps, so the run-tier badge drops below the name on a
                 narrow row instead of pushing the action icons off screen. -->
            <div class="flex flex-wrap items-center gap-x-2 gap-y-1">
              <!-- A long name with no break opportunity breaks anywhere rather
                   than holding the column wider than the card. -->
              <h4 class="font-medium text-gray-900 dark:text-white [overflow-wrap:anywhere]">{{ schedule.name }}</h4>
              <span
                data-testid="schedule-status"
                :class="[
                  'px-2 py-0.5 text-xs font-medium rounded-full',
                  schedule.enabled ? 'bg-status-success-100 dark:bg-status-success-900/30 text-status-success-800 dark:text-status-success-300' : 'bg-gray-100 dark:bg-gray-700 text-gray-600 dark:text-gray-400'
                ]"
              >
                {{ schedule.enabled ? 'Active' : 'Disabled' }}
              </span>
              <!-- #4281: the server's rating of this schedule's runs. Nothing for
                   `owner`, and nothing for null (not computed, never "owner"). -->
              <BaseBadge
                v-if="runTierView(schedule)"
                variant="warning"
                size="sm"
                :title="runTierView(schedule).reason"
                data-testid="schedule-runs-as-badge"
              >{{ runTierView(schedule).badge }}</BaseBadge>
            </div>
            <p v-if="schedule.description" class="text-sm text-gray-500 dark:text-gray-400 mt-1">{{ schedule.description }}</p>
            <!-- #4281: why, who created it (a name only when the read carries
                 one: the read keeps it to the owner tier), and the owner's remedy.
                 Below `sm` the button goes under the text: side by side on a phone
                 the text was left a few pixels wide. -->
            <div
              v-if="runTierView(schedule)"
              class="mt-2 flex flex-col items-start gap-2 rounded-md border border-status-warning-200 bg-status-warning-50 px-3 py-2 dark:border-status-warning-500/30 dark:bg-status-warning-500/10 sm:flex-row sm:flex-wrap sm:justify-between"
            >
              <div class="min-w-0 sm:flex-1 text-[12.5px] text-status-warning-700 dark:text-status-warning-300">
                <p data-testid="schedule-runs-as-reason">{{ runTierView(schedule).reason }}</p>
                <!-- A creator's email is one unbreakable word: let it break, or it holds
                     the row wider than a phone and pushes the action icons off. -->
                <p v-if="runTierView(schedule).creatorLine" class="mt-0.5 font-medium [overflow-wrap:anywhere]" data-testid="schedule-created-by">{{ runTierView(schedule).creatorLine }}</p>
              </div>
              <BaseButton
                v-if="schedule.can_take_over === true"
                size="sm"
                variant="secondary"
                data-testid="schedule-take-over"
                @click="openTakeOver(schedule)"
              >Take over</BaseButton>
            </div>

            <div class="flex items-center flex-wrap gap-x-4 gap-y-1 mt-2 text-xs text-gray-500 dark:text-gray-400">
              <span class="flex items-center">
                <svg class="w-3.5 h-3.5 mr-1" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                  <path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M12 8v4l3 3m6-3a9 9 0 11-18 0 9 9 0 0118 0z" />
                </svg>
                <code class="font-mono bg-gray-100 dark:bg-gray-700 px-1 rounded">{{ schedule.cron_expression }}</code>
                <!-- #925: stored-invalid cron (won't register with the scheduler).
                     Inside the chip span so flex-wrap can't detach the icon from
                     its chip; `=== false` so a map miss can never false-warn. -->
                <span
                  v-if="cronValidity[schedule.id] === false"
                  class="ml-1 text-status-warning-700 dark:text-status-warning-400"
                  title="Invalid cron expression"
                  aria-label="Invalid cron expression"
                  role="img"
                  data-testid="cron-invalid-warning"
                >
                  <svg class="w-3.5 h-3.5" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                    <path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M12 9v2m0 4h.01M5.07 19H19a2 2 0 001.75-2.96l-6.93-12a2 2 0 00-3.5 0l-6.93 12A2 2 0 005.07 19z" />
                  </svg>
                </span>
              </span>
              <span class="flex items-center">
                <svg class="w-3.5 h-3.5 mr-1" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                  <path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M3.055 11H5a2 2 0 012 2v1a2 2 0 002 2 2 2 0 012 2v2.945M8 3.935V5.5A2.5 2.5 0 0010.5 8h.5a2 2 0 012 2 2 2 0 104 0 2 2 0 012-2h1.064M15 20.488V18a2 2 0 012-2h3.064" />
                </svg>
                {{ schedule.timezone }}
              </span>
              <span class="flex items-center" :title="`Timeout: ${formatTimeout(schedule.timeout_seconds)}`">
                <svg class="w-3.5 h-3.5 mr-1" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                  <path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M12 8v4l3 3m6-3a9 9 0 11-18 0 9 9 0 0118 0z" />
                </svg>
                {{ formatTimeout(schedule.timeout_seconds) }}
              </span>
              <span v-if="schedule.allowed_tools" class="flex items-center" :title="schedule.allowed_tools.join(', ')">
                <svg class="w-3.5 h-3.5 mr-1" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                  <path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M12 15v2m-6 4h12a2 2 0 002-2v-6a2 2 0 00-2-2H6a2 2 0 00-2 2v6a2 2 0 002 2zm10-10V7a4 4 0 00-8 0v4h8z" />
                </svg>
                {{ schedule.allowed_tools.length }} tools
              </span>
              <span class="flex items-center" :title="scheduleModel(schedule).title" data-testid="schedule-model">
                <svg class="w-3.5 h-3.5 mr-1" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                  <path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M9.75 17L9 20l-1 1h8l-1-1-.75-3M3 13h18M5 17h14a2 2 0 002-2V5a2 2 0 00-2-2H5a2 2 0 00-2 2v10a2 2 0 002 2z" />
                </svg>
                <span :class="!scheduleModel(schedule).own ? 'text-gray-500 dark:text-gray-400 italic' : ''">
                  {{ scheduleModel(schedule).text }}
                </span>
              </span>
              <!-- RETRY-001: Retry configuration badge -->
              <span v-if="schedule.max_retries > 0" class="flex items-center" :title="`Retry: ${schedule.max_retries}x, ${schedule.retry_delay_seconds}s delay`">
                <svg class="w-3.5 h-3.5 mr-1" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                  <path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M4 4v5h.582m15.356 2A8.001 8.001 0 004.582 9m0 0H9m11 11v-5h-.581m0 0a8.003 8.003 0 01-15.357-2m15.357 2H15" />
                </svg>
                {{ schedule.max_retries }}x retry
              </span>
              <!-- #1796: autonomy is the master gate. When it is off the
                   scheduler still fires the job and immediately discards it,
                   so a "Next: in 4 minutes" countdown here would promise a run
                   that cannot happen. Say why instead. -->
              <span v-if="!autonomyEnabled && schedule.enabled" class="flex items-center text-amber-600 dark:text-amber-400" title="Autonomy is off for this agent, so this schedule will not fire">
                <svg class="w-3.5 h-3.5 mr-1" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                  <path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M10 9v6m4-6v6m7-3a9 9 0 11-18 0 9 9 0 0118 0z" />
                </svg>
                Will not fire — autonomy off
              </span>
              <span v-else-if="schedule.next_run_at && isOverdue(schedule)" class="flex items-center text-amber-600 dark:text-amber-400" :title="`Scheduled for ${formatDateTime(schedule.next_run_at)} but hasn't fired yet`">
                <svg class="w-3.5 h-3.5 mr-1" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                  <path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M12 9v2m0 4h.01M5.07 19H19a2 2 0 001.75-2.96l-6.93-12a2 2 0 00-3.5 0l-6.93 12A2 2 0 005.07 19z" />
                </svg>
                Overdue by {{ formatOverdue(schedule.next_run_at) }}
              </span>
              <span v-else-if="schedule.next_run_at" class="flex items-center text-action-primary-600 dark:text-action-primary-400">
                <svg class="w-3.5 h-3.5 mr-1" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                  <path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M13 7l5 5m0 0l-5 5m5-5H6" />
                </svg>
                Next: {{ formatRelativeTime(schedule.next_run_at) }}
              </span>
              <span v-if="schedule.last_run_at" class="flex items-center">
                <svg class="w-3.5 h-3.5 mr-1" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                  <path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M5 13l4 4L19 7" />
                </svg>
                Last: {{ formatRelativeTime(schedule.last_run_at) }}
              </span>
              <!-- trinity-enterprise#1623: a seated creator's schedule. A fact, not a
                   warning, so it sits with the other facts and takes their colour. -->
              <span v-if="seatNote(schedule)" class="[overflow-wrap:anywhere]" data-testid="schedule-runs-as-seat">{{ seatNote(schedule) }}</span>
            </div>

            <!-- trinity-enterprise#1391: each run's result by email. Never the
                 address (the read does not carry it). "Stop emailing" is the
                 control the mail and the assistant card name. A mail that did
                 not go says why here, so it is never dropped in silence.
                 trinity-enterprise#1401: a schedule that is not emailed offers
                 to start when the server says this viewer may try
                 (`can_email_results`: owner tier, a person, an address, an
                 instance that can deliver); otherwise nothing is shown.
                 #4969: an emailed schedule on an instance that cannot deliver
                 (`email_results_undeliverable`) says no mail goes and never
                 promises one; Stop and a stored note are unchanged. -->
            <div
              v-if="schedule.email_results || schedule.email_results_error || offersEmailStart(schedule)"
              class="mt-2 flex flex-col items-start gap-1.5 text-xs sm:flex-row sm:flex-wrap sm:items-center sm:gap-x-3"
              data-testid="schedule-email-results"
            >
              <span v-if="schedule.email_results" class="flex items-center">
                <svg class="w-3.5 h-3.5 mr-1" fill="none" stroke="currentColor" viewBox="0 0 24 24" aria-hidden="true">
                  <path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M3 8l7.89 5.26a2 2 0 002.22 0L21 8M5 19h14a2 2 0 002-2V7a2 2 0 00-2-2H5a2 2 0 00-2 2v10a2 2 0 002 2z" />
                </svg>
                <template v-if="schedule.email_results_undeliverable">{{ schedule.email_results_to_me ? 'Result emails are on for you' : 'Result emails are on for the person who turned them on' }}</template>
                <template v-else>{{ schedule.email_results_to_me ? "Each run's result is emailed to you" : "Each run's result is emailed to the person who turned it on" }}</template>
              </span>
              <BaseButton
                v-if="schedule.email_results && ownerTier"
                size="sm"
                variant="secondary"
                :disabled="emailStopLoading.has(schedule.id)"
                data-testid="schedule-email-stop"
                @click="stopEmailing(schedule)"
              >Stop emailing</BaseButton>
              <BaseButton
                v-if="offersEmailStart(schedule)"
                size="sm"
                variant="secondary"
                :loading="emailStartLoading.has(schedule.id)"
                loading-label="Sending…"
                data-testid="schedule-email-start"
                @click="startEmailing(schedule)"
              >Email each result to me</BaseButton>
              <!-- Who gets it, before it is pressed, and what goes now; then
                   the server's own sentence once it is on. One muted line. -->
              <div
                v-if="offersEmailStart(schedule) || emailReceipts[schedule.id]"
                class="w-full text-gray-500 dark:text-gray-400 [overflow-wrap:anywhere]"
              >
                <p
                  v-if="offersEmailStart(schedule)"
                  data-testid="schedule-email-start-note"
                >Will be sent to {{ authStore.userEmail || 'your own email address' }}. Its latest result goes now, or a confirmation if it has not finished a run yet.</p>
                <p
                  v-if="emailReceipts[schedule.id]"
                  role="status"
                  data-testid="schedule-email-receipt"
                >{{ emailReceipts[schedule.id] }}</p>
              </div>
              <p
                v-if="schedule.email_results && schedule.email_results_undeliverable"
                class="w-full text-status-warning-700 dark:text-status-warning-400 [overflow-wrap:anywhere]"
                role="status"
                data-testid="schedule-email-undeliverable"
              >No mail goes: this instance has no way to send email yet. An admin can set up an email provider in Settings.</p>
              <p
                v-if="schedule.email_results_error"
                class="w-full text-status-warning-700 dark:text-status-warning-400 [overflow-wrap:anywhere]"
                role="status"
                data-testid="schedule-email-error"
              >Last result not emailed: {{ schedule.email_results_error }}</p>
            </div>

            <!-- #1115: inline per-schedule performance (last 7d). Compact
                 mini-stats from the shared aggregate — not a chart/modal. -->
            <div
              v-if="perfBySchedule[schedule.id]"
              class="flex items-center flex-wrap gap-x-3 gap-y-1 mt-2 text-xs"
            >
              <span class="inline-flex items-center gap-1 px-1.5 py-0.5 rounded bg-gray-100 dark:bg-gray-700/60">
                <span class="text-gray-500 dark:text-gray-400">7d success</span>
                <span :class="['font-semibold', successRateClass(perfBySchedule[schedule.id].success_rate)]">
                  {{ fmtSuccessRate(perfBySchedule[schedule.id].success_rate) }}
                </span>
              </span>
              <span class="inline-flex items-center gap-1 px-1.5 py-0.5 rounded bg-gray-100 dark:bg-gray-700/60">
                <span class="text-gray-500 dark:text-gray-400">avg</span>
                <span class="font-mono text-gray-700 dark:text-gray-200">{{ fmtPerfDuration(perfBySchedule[schedule.id].avg_duration_ms) }}</span>
              </span>
              <span class="inline-flex items-center gap-1 px-1.5 py-0.5 rounded bg-gray-100 dark:bg-gray-700/60">
                <span class="font-mono text-gray-700 dark:text-gray-200">{{ perfBySchedule[schedule.id].total_executions }}</span>
                <span class="text-gray-500 dark:text-gray-400">runs</span>
              </span>
              <span
                v-if="perfBySchedule[schedule.id].last_run_status"
                class="inline-flex items-center gap-1 px-1.5 py-0.5 rounded bg-gray-100 dark:bg-gray-700/60"
                :title="`Last run: ${perfBySchedule[schedule.id].last_run_status}`"
              >
                <span
                  class="w-1.5 h-1.5 rounded-full"
                  :class="perfBySchedule[schedule.id].last_run_status === 'success' ? 'bg-status-success-500' : (perfBySchedule[schedule.id].last_run_status === 'running' || perfBySchedule[schedule.id].last_run_status === 'queued' ? 'bg-action-primary-500' : 'bg-status-danger-500')"
                ></span>
                <span class="text-gray-500 dark:text-gray-400 capitalize">{{ perfBySchedule[schedule.id].last_run_status }}</span>
              </span>
            </div>

            <div class="mt-2 p-2 bg-gray-50 dark:bg-gray-800/50 rounded text-xs text-gray-600 dark:text-gray-400 font-mono max-h-16 overflow-hidden">
              {{ schedule.message.substring(0, 150) }}{{ schedule.message.length > 150 ? '...' : '' }}
            </div>
          </div>

          <div class="flex items-center space-x-2 ml-auto">
            <button
              @click="requestRun(schedule)"
              :disabled="triggerLoading === schedule.id || doesNotRun(schedule)"
              class="p-1.5 text-gray-400 enabled:hover:text-action-primary-600 rounded transition-colors disabled:opacity-45 disabled:cursor-not-allowed"
              :title="doesNotRun(schedule) ? DOES_NOT_RUN_TITLE : (warnsOnRunNow(schedule, ownerTier) ? 'Run now (this one run has your access)' : 'Run now')"
              data-testid="schedule-run-now"
            >
              <svg v-if="triggerLoading === schedule.id" class="animate-spin h-4 w-4" fill="none" viewBox="0 0 24 24">
                <circle class="opacity-25" cx="12" cy="12" r="10" stroke="currentColor" stroke-width="4"></circle>
                <path class="opacity-75" fill="currentColor" d="M4 12a8 8 0 018-8V0C5.373 0 0 5.373 0 12h4z"></path>
              </svg>
              <svg v-else class="w-4 h-4" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                <path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M14.752 11.168l-3.197-2.132A1 1 0 0010 9.87v4.263a1 1 0 001.555.832l3.197-2.132a1 1 0 000-1.664z" />
                <path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M21 12a9 9 0 11-18 0 9 9 0 0118 0z" />
              </svg>
            </button>
            <button
              @click="toggleSchedule(schedule)"
              data-testid="schedule-toggle"
              :disabled="toggleLoading.has(schedule.id)"
              class="p-1.5 rounded transition-colors"
              :class="schedule.enabled ? 'text-status-success-600 hover:text-gray-400' : 'text-gray-400 hover:text-status-success-600'"
              :title="schedule.enabled ? 'Disable' : 'Enable'"
            >
              <svg v-if="toggleLoading.has(schedule.id)" class="animate-spin h-4 w-4" fill="none" viewBox="0 0 24 24">
                <circle class="opacity-25" cx="12" cy="12" r="10" stroke="currentColor" stroke-width="4"></circle>
                <path class="opacity-75" fill="currentColor" d="M4 12a8 8 0 018-8V0C5.373 0 0 5.373 0 12h4z"></path>
              </svg>
              <svg v-else class="w-4 h-4" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                <path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M18.364 18.364A9 9 0 005.636 5.636m12.728 12.728A9 9 0 015.636 5.636m12.728 12.728L5.636 5.636" />
              </svg>
            </button>
            <!-- #1634: also gate Edit while THIS row's toggle refetch is in
                 flight — editSchedule() copies `enabled` into the form and
                 saveSchedule() PUTs it back (recomputing next_run_at), so an
                 Edit+Save inside the toggle window rewrites the fire time. -->
            <button
              @click="editSchedule(schedule)"
              :disabled="deleteLoading === schedule.id || toggleLoading.has(schedule.id)"
              class="p-1.5 text-gray-400 hover:text-action-primary-600 rounded transition-colors"
              title="Edit"
            >
              <svg class="w-4 h-4" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                <path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M11 5H6a2 2 0 00-2 2v11a2 2 0 002 2h11a2 2 0 002-2v-5m-1.414-9.414a2 2 0 112.828 2.828L11.828 15H9v-2.828l8.586-8.586z" />
              </svg>
            </button>
            <button
              @click="deleteSchedule(schedule)"
              :disabled="deleteLoading === schedule.id"
              class="p-1.5 text-gray-400 hover:text-status-danger-600 rounded transition-colors"
              title="Delete"
            >
              <svg v-if="deleteLoading === schedule.id" class="animate-spin h-4 w-4" fill="none" viewBox="0 0 24 24">
                <circle class="opacity-25" cx="12" cy="12" r="10" stroke="currentColor" stroke-width="4"></circle>
                <path class="opacity-75" fill="currentColor" d="M4 12a8 8 0 018-8V0C5.373 0 0 5.373 0 12h4z"></path>
              </svg>
              <svg v-else class="w-4 h-4" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                <path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M19 7l-.867 12.142A2 2 0 0116.138 21H7.862a2 2 0 01-1.995-1.858L5 7m5 4v6m4-6v6m1-10V4a1 1 0 00-1-1h-4a1 1 0 00-1 1v3M4 7h16" />
              </svg>
            </button>
          </div>
        </div>

        <!-- Expand to show executions -->
        <button
          @click="toggleExecutions(schedule.id)"
          class="mt-3 text-xs text-action-primary-600 dark:text-action-primary-400 hover:text-action-primary-800 dark:hover:text-action-primary-300 flex items-center"
        >
          <svg
            class="w-3 h-3 mr-1 transform transition-transform"
            :class="expandedSchedule === schedule.id ? 'rotate-90' : ''"
            fill="none"
            stroke="currentColor"
            viewBox="0 0 24 24"
          >
            <path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M9 5l7 7-7 7" />
          </svg>
          {{ expandedSchedule === schedule.id ? 'Hide' : 'Show' }} execution history
        </button>

        <!-- ent#77: Webhook configuration toggle. ent#875: a webhook URL is a bearer
             credential, held by the schedule's creator or the agent owner; the
             server says whether THIS viewer is one (`can_manage_webhook`) and
             refuses the routes otherwise, so the controls are not rendered. -->
        <button
          v-if="canManageWebhook(schedule)"
          @click="toggleWebhook(schedule)"
          class="mt-3 ml-4 text-xs text-action-primary-600 dark:text-action-primary-400 hover:text-action-primary-800 dark:hover:text-action-primary-300 inline-flex items-center"
        >
          <svg class="w-3 h-3 mr-1 transform transition-transform" :class="webhookOpen === schedule.id ? 'rotate-90' : ''" fill="none" stroke="currentColor" viewBox="0 0 24 24">
            <path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M9 5l7 7-7 7" />
          </svg>
          <svg class="w-3 h-3 mr-1" fill="none" stroke="currentColor" viewBox="0 0 24 24">
            <path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M13.828 10.172a4 4 0 010 5.656l-3 3a4 4 0 01-5.656-5.656l1.5-1.5m6.156-1.328a4 4 0 010-5.656l3-3a4 4 0 015.656 5.656l-1.5 1.5" />
          </svg>
          Webhook<span v-if="schedule.webhook_enabled" class="ml-1 inline-flex items-center px-1.5 py-0.5 rounded text-[10px] font-medium bg-status-success-100 text-status-success-800 dark:bg-status-success-900/40 dark:text-status-success-300">on</span>
        </button>

        <!-- ent#77: Webhook configuration panel -->
        <div v-if="webhookOpen === schedule.id && canManageWebhook(schedule)" class="mt-3 border-t border-gray-100 dark:border-gray-700 pt-3 space-y-3 text-sm">
          <div v-if="wh(schedule).loading" class="py-3 space-y-2" aria-busy="true">
            <div class="h-3 w-2/3 rounded bg-gray-100 dark:bg-gray-800/60 animate-pulse motion-reduce:animate-none"></div>
            <div class="h-3 w-1/2 rounded bg-gray-100 dark:bg-gray-800/60 animate-pulse motion-reduce:animate-none"></div>
            <span class="sr-only">Loading…</span>
          </div>

          <template v-else>
            <p class="text-xs text-gray-500 dark:text-gray-400">
              Trigger this schedule from an external system by POSTing to a secret URL. Off by default; enable to mint a URL.
            </p>

            <!-- Disabled state -->
            <div v-if="!wh(schedule).status || !wh(schedule).status.has_token">
              <button @click="enableWebhook(schedule)" :disabled="wh(schedule).busy"
                class="px-3 py-1.5 text-xs rounded bg-action-primary-600 hover:bg-action-primary-700 text-white disabled:opacity-50">
                Enable webhook
              </button>
            </div>

            <!-- Enabled state -->
            <div v-else class="space-y-3">
              <!-- URL -->
              <div>
                <!-- trinity-enterprise#1627: a disable by someone other than the creator stops
                     the webhook and enabling restores it; the note takes the label's ink. -->
                <label class="block text-xs font-medium text-gray-700 dark:text-gray-300 mb-1">Webhook URL<span
                  v-if="!wh(schedule).status.webhook_enabled" class="block mt-0.5 font-normal" data-testid="schedule-webhook-paused">Off while the schedule is disabled. It comes back on when the schedule is enabled.</span></label>
                <div class="flex items-center gap-2">
                  <input readonly :value="wh(schedule).revealed ? wh(schedule).status.webhook_url : maskUrl(wh(schedule).status.webhook_url)"
                    class="flex-1 font-mono text-xs px-2 py-1.5 rounded border border-gray-300 dark:border-gray-600 bg-gray-50 dark:bg-gray-800 text-gray-800 dark:text-gray-200" />
                  <button @click="wh(schedule).revealed = !wh(schedule).revealed" class="text-xs px-2 py-1.5 rounded border border-gray-300 dark:border-gray-600 hover:bg-gray-100 dark:hover:bg-gray-700 dark:text-gray-300">
                    {{ wh(schedule).revealed ? 'Hide' : 'Reveal' }}
                  </button>
                  <button @click="copyText(wh(schedule).status.webhook_url, schedule.id + ':url')" class="text-xs px-2 py-1.5 rounded bg-gray-100 dark:bg-gray-700 hover:bg-gray-200 dark:hover:bg-gray-600 dark:text-gray-200">
                    {{ copiedKey === schedule.id + ':url' ? 'Copied!' : 'Copy URL' }}
                  </button>
                </div>
              </div>

              <!-- Example curl -->
              <div>
                <label class="block text-xs font-medium text-gray-700 dark:text-gray-300 mb-1">Example request</label>
                <div class="relative">
                  <pre class="font-mono text-[11px] whitespace-pre-wrap break-all px-2 py-2 rounded border border-gray-200 dark:border-gray-700 bg-gray-50 dark:bg-gray-800 text-gray-700 dark:text-gray-300">{{ exampleCurl(schedule) }}</pre>
                  <button @click="copyText(exampleCurl(schedule), schedule.id + ':curl')" class="absolute top-1.5 right-1.5 text-[10px] px-1.5 py-0.5 rounded bg-gray-200 dark:bg-gray-700 hover:bg-gray-300 dark:hover:bg-gray-600 dark:text-gray-200">
                    {{ copiedKey === schedule.id + ':curl' ? 'Copied!' : 'Copy' }}
                  </button>
                </div>
              </div>

              <!-- Signature auth -->
              <div class="rounded border border-gray-200 dark:border-gray-700 p-2.5">
                <div class="flex items-center justify-between">
                  <div>
                    <span class="text-xs font-medium text-gray-700 dark:text-gray-300">Signature authentication</span>
                    <span v-if="wh(schedule).status.auth_enabled" class="ml-2 inline-flex items-center px-1.5 py-0.5 rounded text-[10px] font-medium bg-status-success-100 text-status-success-800 dark:bg-status-success-900/40 dark:text-status-success-300">required</span>
                    <span v-else class="ml-2 inline-flex items-center px-1.5 py-0.5 rounded text-[10px] font-medium bg-gray-100 text-gray-600 dark:bg-gray-700 dark:text-gray-300">off</span>
                    <p class="text-[11px] text-gray-500 dark:text-gray-400 mt-0.5">HMAC-SHA256 over the request body in <code>{{ wh(schedule).status.signature_header || 'X-Trinity-Signature' }}</code> — so a leaked URL alone can't trigger the schedule.</p>
                  </div>
                  <div class="flex items-center gap-2 flex-shrink-0">
                    <button v-if="!wh(schedule).status.auth_enabled" @click="enableSignature(schedule)" :disabled="wh(schedule).busy"
                      class="text-xs px-2 py-1 rounded bg-action-primary-600 hover:bg-action-primary-700 text-white disabled:opacity-50">Enable</button>
                    <template v-else>
                      <button @click="enableSignature(schedule)" :disabled="wh(schedule).busy" class="text-xs px-2 py-1 rounded border border-gray-300 dark:border-gray-600 hover:bg-gray-100 dark:hover:bg-gray-700 dark:text-gray-300">Rotate secret</button>
                      <button @click="disableSignature(schedule)" :disabled="wh(schedule).busy" class="text-xs px-2 py-1 rounded border border-gray-300 dark:border-gray-600 hover:bg-gray-100 dark:hover:bg-gray-700 dark:text-gray-300">Disable</button>
                    </template>
                  </div>
                </div>

                <!-- Secret shown exactly once -->
                <div v-if="wh(schedule).secretOnce" class="mt-2 rounded border border-status-warning-300 dark:border-status-warning-700 bg-status-warning-50 dark:bg-status-warning-900/20 p-2">
                  <p class="text-[11px] font-medium text-status-warning-800 dark:text-status-warning-300 mb-1">Copy this signing secret now — it is shown only once.</p>
                  <div class="flex items-center gap-2">
                    <input readonly :value="wh(schedule).secretOnce" class="flex-1 font-mono text-xs px-2 py-1 rounded border border-gray-300 dark:border-gray-600 bg-white dark:bg-gray-800 text-gray-800 dark:text-gray-200" />
                    <button @click="copyText(wh(schedule).secretOnce, schedule.id + ':secret')" class="text-xs px-2 py-1 rounded bg-gray-100 dark:bg-gray-700 hover:bg-gray-200 dark:hover:bg-gray-600 dark:text-gray-200">
                      {{ copiedKey === schedule.id + ':secret' ? 'Copied!' : 'Copy' }}
                    </button>
                    <button @click="wh(schedule).secretOnce = null" class="text-xs px-2 py-1 rounded border border-gray-300 dark:border-gray-600 hover:bg-gray-100 dark:hover:bg-gray-700 dark:text-gray-300">Done</button>
                  </div>
                </div>
              </div>

              <!-- Destructive actions -->
              <div class="flex items-center gap-2 pt-1">
                <!-- trinity-enterprise#1623: a schedule its creator switched off whose
                     webhook is on; the switch would enable it, so this stops the webhook. -->
                <BaseButton
                  v-if="canTurnOffWebhook(schedule)"
                  size="sm"
                  variant="secondary"
                  :disabled="wh(schedule).busy"
                  data-testid="schedule-webhook-turn-off"
                  @click="turnOffWebhook(schedule)"
                >Turn off</BaseButton>
                <button @click="rotateWebhook(schedule)" :disabled="wh(schedule).busy" class="text-xs px-2 py-1 rounded border border-gray-300 dark:border-gray-600 hover:bg-gray-100 dark:hover:bg-gray-700 dark:text-gray-300">Rotate URL</button>
                <button @click="revokeWebhook(schedule)" :disabled="wh(schedule).busy" class="text-xs px-2 py-1 rounded border border-status-danger-300 dark:border-status-danger-700 text-status-danger-700 dark:text-status-danger-400 hover:bg-status-danger-50 dark:hover:bg-status-danger-900/20">Revoke</button>
                <span class="text-[11px] text-gray-500 dark:text-gray-400">Rotating or revoking invalidates the old URL immediately.</span>
              </div>
            </div>

            <p v-if="wh(schedule).error" class="text-xs text-status-danger-600 dark:text-status-danger-400">{{ wh(schedule).error }}</p>
          </template>
        </div>

        <!-- Execution History. #1927: the 10s poll (armed while a run is
             `running`) used to swap the list for a spinner on every tick. The
             chain now gates on "no data yet"; a failed refresh with rows on
             screen is the SIBLING banner below (never an else-if arm, so it can
             never replace the rows it promises to keep). -->
        <div v-if="expandedSchedule === schedule.id" class="mt-3 border-t border-gray-100 dark:border-gray-700 pt-3">
          <InlineError
            v-if="execView(schedule.id).stale"
            class="mb-2"
            :message="staleBannerMessage('executions', executionsLoadedAt[schedule.id])"
            :detail="executionsError[schedule.id]"
            retryable
            :retry-label="executionsLoading[schedule.id] ? 'Retrying…' : 'Try again'"
            @retry="loadExecutions(schedule.id)"
            @dismiss="executionsError[schedule.id] = ''"
          />
          <div v-if="execView(schedule.id).state === 'loading'" class="text-center py-4" data-testid="executions-loading">
            <div class="animate-spin rounded-full h-5 w-5 border-b-2 border-action-primary-500 mx-auto"></div>
          </div>
          <!-- Failed FIRST fetch (#1926): not the empty copy — "No executions yet"
               on a failed request tells the operator the schedule never ran. -->
          <LoadFailed
            v-else-if="execView(schedule.id).state === 'failed'"
            dense
            title="Couldn't load executions"
            message="The execution history didn't load. Try again."
            :detail="executionsError[schedule.id]"
            :retrying="!!executionsLoading[schedule.id]"
            @retry="loadExecutions(schedule.id)"
          />
          <div v-else-if="execView(schedule.id).state === 'empty'" class="text-center py-4 text-xs text-gray-500 dark:text-gray-400">
            No executions yet
          </div>
          <div v-else class="space-y-2 max-h-60 overflow-y-auto" data-testid="executions-list">
            <div
              v-for="exec in executions[schedule.id]"
              :key="exec.id"
              @click="viewExecutionDetail(exec)"
              data-testid="schedule-exec-row"
              class="flex items-center justify-between text-xs p-2 bg-gray-50 dark:bg-gray-800/50 rounded hover:bg-gray-100 dark:hover:bg-gray-700 cursor-pointer transition-colors"
            >
              <div class="flex items-center space-x-2">
                <span
                  :class="[
                    'w-2 h-2 rounded-full flex-shrink-0',
                    exec.status === 'success' ? 'bg-status-success-500' : exec.status === 'failed' ? 'bg-status-danger-500' : exec.status === 'running' ? 'bg-status-warning-500 animate-pulse' : exec.status === 'skipped' ? 'bg-accent-purple-500' : 'bg-gray-400'
                  ]"
                ></span>
                <span class="text-gray-600 dark:text-gray-400">{{ formatDateTime(exec.started_at) }}</span>
                <span
                  :class="[
                    'px-1.5 py-0.5 rounded text-xs',
                    exec.triggered_by === 'manual' ? 'bg-blue-100 dark:bg-blue-900/30 text-blue-700 dark:text-blue-300' : 'bg-gray-100 dark:bg-gray-700 text-gray-600 dark:text-gray-400'
                  ]"
                >
                  {{ exec.triggered_by }}
                </span>
                <span v-if="exec.model_used" class="font-mono text-gray-500 dark:text-gray-400">{{ exec.model_used }}</span>
                <RestrictedRunMarker :turn-integrity="exec.turn_integrity" testid="schedule-run-restricted" />
              </div>
              <div class="flex items-center space-x-3">
                <!-- Context usage progress bar -->
                <div v-if="exec.context_used && exec.context_max" class="flex items-center space-x-1.5">
                  <div class="w-16 h-1.5 bg-gray-200 rounded-full overflow-hidden">
                    <div
                      class="h-full rounded-full transition-all"
                      :class="getContextBarColor(exec.context_used, exec.context_max)"
                      :style="{ width: Math.min(100, (exec.context_used / exec.context_max) * 100) + '%' }"
                    ></div>
                  </div>
                  <span class="text-gray-500 dark:text-gray-400 w-8 text-right">{{ formatContextPercent(exec.context_used, exec.context_max) }}</span>
                </div>
                <!-- Cost -->
                <span v-if="exec.cost" class="text-gray-500 dark:text-gray-400 font-mono">
                  {{ formatCost(exec.cost) }}
                </span>
                <span v-if="exec.duration_ms" class="text-gray-500 dark:text-gray-400">{{ formatDuration(exec.duration_ms) }}</span>
                <span
                  :class="[
                    'font-medium',
                    exec.status === 'success' ? 'text-status-success-600' : exec.status === 'failed' ? 'text-status-danger-600' : exec.status === 'skipped' ? 'text-accent-purple-600' : exec.status === 'pending_retry' ? 'text-status-urgent-600' : 'text-status-warning-600'
                  ]"
                >
                  {{ exec.status === 'pending_retry' ? 'retrying' : exec.status }}
                </span>
              </div>
            </div>
          </div>
          <ScheduleAnalyticsCard
            :agent-name="agentName"
            :schedule-id="schedule.id"
          />
        </div>
      </div>
    </div>

    <!-- Execution Detail Modal -->
    <div v-if="selectedExecution" class="fixed inset-0 z-50 overflow-y-auto">
      <div class="flex items-center justify-center min-h-screen px-4">
        <div class="fixed inset-0 bg-gray-500 bg-opacity-75" @click="selectedExecution = null"></div>
        <div class="bg-white dark:bg-gray-800 rounded-lg shadow-xl max-w-3xl w-full relative z-10 max-h-[80vh] overflow-hidden flex flex-col">
          <!-- Header -->
          <div class="p-4 border-b border-gray-200 dark:border-gray-700 flex justify-between items-start">
            <div>
              <h3 class="text-lg font-medium text-gray-900 dark:text-white">Execution Details</h3>
              <p class="text-sm text-gray-500 dark:text-gray-400 mt-1">{{ formatDateTime(selectedExecution.started_at) }}</p>
            </div>
            <div class="flex items-center space-x-3">
              <span
                :class="[
                  'px-2 py-1 rounded-full text-xs font-medium',
                  selectedExecution.status === 'success' ? 'bg-status-success-100 dark:bg-status-success-900/30 text-status-success-800 dark:text-status-success-300' :
                  selectedExecution.status === 'failed' ? 'bg-status-danger-100 dark:bg-status-danger-900/30 text-status-danger-800 dark:text-status-danger-300' :
                  'bg-status-warning-100 dark:bg-status-warning-900/30 text-status-warning-800 dark:text-status-warning-300'
                ]"
              >
                {{ selectedExecution.status }}
              </span>
              <button @click="selectedExecution = null" class="text-gray-400 hover:text-gray-600 dark:hover:text-gray-300">
                <svg class="w-5 h-5" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                  <path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M6 18L18 6M6 6l12 12" />
                </svg>
              </button>
            </div>
          </div>

          <!-- Stats Row -->
          <div class="p-4 bg-gray-50 dark:bg-gray-800/50 border-b border-gray-200 dark:border-gray-700 grid grid-cols-5 gap-4">
            <div>
              <p class="text-xs text-gray-500 dark:text-gray-400">Duration</p>
              <p class="text-sm font-medium dark:text-white">{{ formatDuration(selectedExecution.duration_ms) || '-' }}</p>
            </div>
            <div>
              <p class="text-xs text-gray-500 dark:text-gray-400">Cost</p>
              <p
                class="font-medium dark:text-white"
                :class="selectedExecution.cost_unreported ? 'text-xs sm:text-sm' : 'text-sm font-mono'"
              >{{ formatRunCost(selectedExecution) }}</p>
            </div>
            <div>
              <p class="text-xs text-gray-500 dark:text-gray-400">Context Used</p>
              <div class="flex items-center space-x-2">
                <p class="text-sm font-medium dark:text-white">{{ formatTokens(selectedExecution.context_used) }}</p>
                <div v-if="selectedExecution.context_max" class="w-12 h-1.5 bg-gray-200 dark:bg-gray-700 rounded-full overflow-hidden">
                  <div
                    class="h-full rounded-full"
                    :class="getContextBarColor(selectedExecution.context_used, selectedExecution.context_max)"
                    :style="{ width: Math.min(100, (selectedExecution.context_used / selectedExecution.context_max) * 100) + '%' }"
                  ></div>
                </div>
              </div>
            </div>
            <div>
              <p class="text-xs text-gray-500 dark:text-gray-400">Model</p>
              <p class="text-sm font-medium font-mono dark:text-white">
                {{ selectedExecution.model_used || unnamedModelText(selectedExecution) }}
              </p>
            </div>
            <div>
              <p class="text-xs text-gray-500 dark:text-gray-400">Triggered By</p>
              <p class="text-sm font-medium capitalize dark:text-white">{{ selectedExecution.triggered_by }}</p>
            </div>
          </div>

          <!-- Content -->
          <div class="flex-1 overflow-y-auto p-4 space-y-4">
            <RestrictedRunMarker
              :turn-integrity="selectedExecution.turn_integrity"
              variant="line"
              testid="schedule-exec-restricted-line"
            />
            <!-- Message Sent -->
            <div>
              <h4 class="text-sm font-medium text-gray-700 dark:text-gray-300 mb-2">Message Sent</h4>
              <div class="bg-gray-100 dark:bg-gray-700 rounded p-3 text-sm font-mono whitespace-pre-wrap dark:text-gray-300">{{ selectedExecution.message }}</div>
            </div>

            <!-- Error (if any) -->
            <div v-if="selectedExecution.error">
              <h4 class="text-sm font-medium text-status-danger-700 dark:text-status-danger-400 mb-2">Error</h4>
              <div class="bg-status-danger-50 dark:bg-status-danger-900/30 border border-status-danger-200 dark:border-status-danger-800 rounded p-3 text-sm text-status-danger-700 dark:text-status-danger-300 whitespace-pre-wrap">{{ selectedExecution.error }}</div>
            </div>

            <!-- Tool Calls -->
            <div v-if="parsedToolCalls.length > 0">
              <h4 class="text-sm font-medium text-gray-700 dark:text-gray-300 mb-2">Tool Calls ({{ parsedToolCalls.length }})</h4>
              <div class="space-y-1">
                <div
                  v-for="(tool, idx) in parsedToolCalls"
                  :key="idx"
                  class="flex items-center justify-between text-xs bg-gray-100 dark:bg-gray-700 rounded px-2 py-1"
                >
                  <div class="flex items-center space-x-2">
                    <span class="font-medium text-action-primary-600 dark:text-action-primary-400">{{ tool.tool }}</span>
                    <span v-if="tool.input" class="text-gray-500 dark:text-gray-400 truncate max-w-xs">
                      {{ summarizeToolInput(tool) }}
                    </span>
                  </div>
                  <div class="flex items-center space-x-2">
                    <span v-if="tool.duration_ms" class="text-gray-500 dark:text-gray-400">{{ formatDuration(tool.duration_ms) }}</span>
                    <span v-if="tool.success !== undefined" :class="tool.success ? 'text-status-success-600' : 'text-status-danger-600'">
                      {{ tool.success ? '✓' : '✗' }}
                    </span>
                  </div>
                </div>
              </div>
            </div>

            <!-- Response -->
            <div v-if="selectedExecution.response">
              <h4 class="text-sm font-medium text-gray-700 dark:text-gray-300 mb-2">Response</h4>
              <div class="bg-gray-100 dark:bg-gray-700 rounded p-3 text-sm whitespace-pre-wrap max-h-60 overflow-y-auto dark:text-gray-300">{{ selectedExecution.response }}</div>
            </div>
          </div>

          <!-- Footer -->
          <div class="p-4 border-t border-gray-200 dark:border-gray-700 flex justify-end">
            <button
              @click="selectedExecution = null"
              class="px-4 py-2 text-sm font-medium text-gray-700 dark:text-gray-300 bg-white dark:bg-gray-700 border border-gray-300 dark:border-gray-600 rounded-md hover:bg-gray-50 dark:hover:bg-gray-600"
            >
              Close
            </button>
          </div>
        </div>
      </div>
    </div>

    <!-- Confirm Dialog -->
    <ConfirmDialog
      v-model:visible="confirmDialog.visible"
      :title="confirmDialog.title"
      :message="confirmDialog.message"
      :confirm-text="confirmDialog.confirmText"
      :variant="confirmDialog.variant"
      :confirm-variant="confirmDialog.confirmVariant"
      @confirm="confirmDialog.onConfirm"
    />

    <!-- #4281: the review before an owner adopts a share holder's schedule. -->
    <ScheduleTakeOverDialog
      v-model="takeOverOpen"
      :schedule="takeOverTarget"
      :webhook="takeOverWebhook"
      :viewer-email="authStore.userEmail"
      :busy="schedulesStore.takingOver !== null"
      :error="takeOverError"
      @confirm="submitTakeOver"
      @dismiss-error="takeOverError = ''"
    />

    <!-- The review before a Run now that has the viewer's access, not the
         schedule's own (`run_now_lifts`). -->
    <ScheduleRunNowDialog
      v-model="runNowOpen"
      :schedule="runNowTarget"
      :viewer-email="authStore.userEmail"
      :busy="runNowTarget !== null && triggerLoading === runNowTarget.id"
      :error="runNowError"
      :review-again="runNowReviewAgain"
      @confirm="submitRunNow"
      @dismiss-error="acknowledgeRunNowNotice"
    />
  </div>
</template>

<script setup>
import SkeletonLoader from './SkeletonLoader.vue'
import { ref, reactive, computed, onMounted, onUnmounted, watch } from 'vue'
import { formatCost, formatRunCost } from '../composables/useFormatters'
import axios from 'axios'
import { parseUTC } from '@/utils/timestamps'
import ConfirmDialog from './ConfirmDialog.vue'
import ModelSelector from './ModelSelector.vue'
import ScheduleAnalyticsCard from './ScheduleAnalyticsCard.vue'
import LoadFailed from './LoadFailed.vue'
import InlineError from './InlineError.vue'
import { apiErrorMessage } from '../utils/apiError'
import { viewState, staleBannerMessage } from '../utils/loadingState'
// #925: client-side mirror of the backend cron grammar (see utils/cronValidation.js
// header — parity pinned by tests/fixtures/cron-grammar-cases.json in both suites).
import {
  validateCronExpression,
  shouldShowCronError,
  computeCronValidityMap,
  CRON_PRESETS,
} from '../utils/cronValidation'
import { useAuthStore } from '../stores/auth'
import { useExecutionsStore } from '../stores/executions'
import { useSchedulesStore } from '../stores/schedules'
import BaseBadge from './base/BaseBadge.vue'
import BaseButton from './base/BaseButton.vue'
import RestrictedRunMarker from './RestrictedRunMarker.vue'
import ScheduleTakeOverDialog from './ScheduleTakeOverDialog.vue'
import ScheduleRunNowDialog from './ScheduleRunNowDialog.vue'
import { runTierView, seatNote, doesNotRun, DOES_NOT_RUN_TITLE, warnsOnRunNow, takeOverRefusalText, runNowRefusalText } from '../utils/scheduleRunTier'
import { apiErrorCode } from '../utils/apiError'
import { track } from '../utils/productAnalytics'

// Platform default model fetched from /api/settings/feature-flags (#831)
const platformDefaultModel = ref('')

const props = defineProps({
  agentName: {
    type: String,
    required: true
  },
  initialMessage: {
    type: String,
    default: ''
  },
  // #1796: master gate. Defaults to true so a parent that doesn't pass it
  // never shows a false "will not fire" warning.
  autonomyEnabled: {
    type: Boolean,
    default: true
  },
  // #4281: the viewer is at the agent's owner tier (`agent.can_share`). Decides
  // the share-holder notice on create and the "Run now" warning; every
  // per-schedule fact (badge, creator, take-over) comes from the read itself.
  // Defaults true so a parent that doesn't pass it never shows a false notice.
  ownerTier: {
    type: Boolean,
    default: true
  }
})

defineEmits(['enable-autonomy'])

const authStore = useAuthStore()
const executionsStore = useExecutionsStore()
const schedulesStore = useSchedulesStore()

// #1115: inline per-schedule stats. Same single aggregate the Overview uses
// (cached in the executions store) — no per-row fetches. 7d window matches the
// Overview default so the cache is shared.
const PERF_WINDOW = '7d'
const perfBySchedule = ref({}) // schedule_id -> rollup row

// State
const schedules = ref([])
const loading = ref(true)

// #1796: only enabled schedules are affected by the autonomy gate — a disabled
// schedule wouldn't fire either way, so warning about it would be noise.
const enabledScheduleCount = computed(
  () => schedules.value.filter(s => s.enabled).length
)
const showCreateForm = ref(false)
const editingSchedule = ref(null)
const formLoading = ref(false)
const formError = ref('')

// #925: client-side cron validation. Display gating lives in the pure, exported
// shouldShowCronError/computeCronValidityMap (node-tested); these computeds are
// thin wiring only.
const cronTouched = ref(false) // first blur of the cron input (create flow)
const cronVerdict = computed(() => validateCronExpression(formData.value.cron_expression))
const showCronError = computed(() =>
  shouldShowCronError({
    valid: cronVerdict.value.valid,
    expr: formData.value.cron_expression,
    touched: cronTouched.value,
    editing: !!editingSchedule.value,
  })
)
// Submit blocked ONLY when non-empty AND invalid — empty keeps the native
// `required` bubble (disabling on empty would kill the browser's
// constraint-validation path for every field in the form).
const submitBlockedByCron = computed(() => {
  const expr = String(formData.value.cron_expression ?? '')
  return expr.trim() !== '' && !cronVerdict.value.valid
})
// Row warning icons: id → validity, recomputed only when the list is replaced.
const cronValidity = computed(() => computeCronValidityMap(schedules.value))
const triggerLoading = ref(null)
// #1634: a Set, not one id — two rows can be in flight at once, and a single ref
// let the first completion re-enable the second row's control mid-request (AC #6).
const toggleLoading = ref(new Set())
// #1926: a failed list fetch is not an empty list; a failed verb is not a
// silent no-op. Both get their own state instead of console.error/alert().
const loadError = ref('')
const actionError = ref('')
const actionErrorDetail = ref('')
const deleteLoading = ref(null)
const expandedSchedule = ref(null)
// #1927: per-schedule, never one shared flag. `executions[id]` is assigned ONLY
// on a succeeded fetch — so `undefined` = never loaded (spinner), `[]` = loaded
// and empty (the honest empty copy), a list = ready. A single boolean lied across
// rows: collapsing A mid-flight cleared the flag while B was still loading, and
// B rendered "No executions yet" with nothing loaded (#1926 class).
const executions = ref({})
const executionsLoading = ref({})
const executionsError = ref({})
const executionsLoadedAt = ref({})
const selectedExecution = ref(null)

// ent#77: per-schedule webhook config state (id -> { loading, busy, status, revealed, secretOnce, error })
const webhookOpen = ref(null)
const webhookState = reactive({})
const copiedKey = ref(null)
const _EMPTY_WEBHOOK = Object.freeze({}) // safe default for the always-rendered badge/toggle

// Return the reactive state for a schedule WITHOUT creating it during render
// (entries are created in toggleWebhook). Read-only callers get a frozen {}.
function wh(schedule) {
  return webhookState[schedule.id] || _EMPTY_WEBHOOK
}

function maskUrl(url) {
  if (!url) return ''
  // Mask everything after /api/webhooks/ so the token isn't shoulder-surfed.
  return url.replace(/(\/api\/webhooks\/)(.+)$/, (_, p, tok) => p + '•'.repeat(Math.min(tok.length, 20)))
}

function exampleCurl(schedule) {
  const st = webhookState[schedule.id]?.status
  if (!st?.webhook_url) return ''
  const lines = [
    `curl -X POST '${st.webhook_url}' \\`,
    `  -H 'Content-Type: application/json' \\`,
  ]
  if (st.auth_enabled) {
    const hdr = st.signature_header || 'X-Trinity-Signature'
    lines.push(`  -H '${hdr}: sha256=<HMAC-SHA256(secret, body)>' \\`)
  }
  lines.push(`  -d '{"context": "optional data appended to the prompt"}'`)
  return lines.join('\n')
}

async function copyText(text, key) {
  try {
    await navigator.clipboard.writeText(text || '')
    copiedKey.value = key
    setTimeout(() => { if (copiedKey.value === key) copiedKey.value = null }, 1500)
  } catch (e) {
    // Clipboard unavailable (insecure context) — leave the field for manual copy.
  }
}

// ent#875: undefined (an older backend that does not send the field) keeps the
// controls, since the server gate is the real boundary and refuses either way.
const canManageWebhook = (schedule) => schedule?.can_manage_webhook !== false

async function toggleWebhook(schedule) {
  if (!canManageWebhook(schedule)) return
  if (webhookOpen.value === schedule.id) { webhookOpen.value = null; return }
  webhookOpen.value = schedule.id
  if (!webhookState[schedule.id]) {
    webhookState[schedule.id] = { loading: false, busy: false, status: null, revealed: false, secretOnce: null, error: '' }
  }
  await loadWebhook(schedule)
}

async function loadWebhook(schedule) {
  const s = webhookState[schedule.id]
  s.loading = true; s.error = ''
  try {
    const { data } = await axios.get(
      `/api/agents/${props.agentName}/schedules/${schedule.id}/webhook`,
      { headers: authStore.authHeader }
    )
    s.status = data
  } catch (e) {
    s.error = e.response?.data?.detail || 'Failed to load webhook config'
  } finally {
    s.loading = false
  }
}

async function enableWebhook(schedule) {
  const s = webhookState[schedule.id]
  s.busy = true; s.error = ''
  try {
    const { data } = await axios.post(
      `/api/agents/${props.agentName}/schedules/${schedule.id}/webhook`, {},
      { headers: authStore.authHeader }
    )
    s.status = data; s.revealed = true
    schedule.webhook_enabled = true
  } catch (e) {
    s.error = e.response?.data?.detail || 'Failed to enable webhook'
  } finally {
    s.busy = false
  }
}

async function rotateWebhook(schedule) {
  if (!confirm('Rotate the webhook URL? The current URL stops working immediately, and any signature secret is cleared.')) return
  const s = webhookState[schedule.id]
  s.busy = true; s.error = ''; s.secretOnce = null
  try {
    const { data } = await axios.post(
      `/api/agents/${props.agentName}/schedules/${schedule.id}/webhook`, {},
      { headers: authStore.authHeader }
    )
    s.status = data; s.revealed = true
  } catch (e) {
    s.error = e.response?.data?.detail || 'Failed to rotate webhook'
  } finally {
    s.busy = false
  }
}

async function revokeWebhook(schedule) {
  if (!confirm('Revoke this webhook? The URL is invalidated immediately and external callers will get 404.')) return
  const s = webhookState[schedule.id]
  s.busy = true; s.error = ''
  try {
    await axios.delete(
      `/api/agents/${props.agentName}/schedules/${schedule.id}/webhook`,
      { headers: authStore.authHeader }
    )
    s.status = { has_token: false, webhook_enabled: false, webhook_url: null, auth_enabled: false, has_secret: false }
    s.secretOnce = null; s.revealed = false
    schedule.webhook_enabled = false
  } catch (e) {
    s.error = e.response?.data?.detail || 'Failed to revoke webhook'
  } finally {
    s.busy = false
  }
}

// trinity-enterprise#1623: the owner stops the webhook of a schedule its creator
// already switched off. The disable route does it (the URL is kept, the creator
// is told), so the owner has a stop short of revoking the URL or deleting it.
function canTurnOffWebhook(schedule) {
  return createdBySomeoneElse(schedule) && !schedule.enabled && wh(schedule).status?.webhook_enabled === true
}

function turnOffWebhook(schedule) {
  confirmDialog.title = 'Turn off this webhook?'
  confirmDialog.message = creatorLostAccess(schedule)
    ? `“${schedule.name}” was created by ${creatorWords(schedule)}, who no longer has access to this agent. Its webhook stops and the URL is kept.`
    : `“${schedule.name}” was created by ${creatorWords(schedule)}. Its webhook stops and the URL is kept. They will be told. Enabling the schedule turns the webhook back on and also starts its timed runs.`
  confirmDialog.confirmText = 'Turn off'
  confirmDialog.variant = 'warning'
  confirmDialog.confirmVariant = 'primary'
  confirmDialog.onConfirm = () => stopWebhook(schedule)
  confirmDialog.visible = true
}

async function stopWebhook(schedule) {
  const s = webhookState[schedule.id]
  s.busy = true; s.error = ''
  try {
    await axios.post(`/api/agents/${props.agentName}/schedules/${schedule.id}/disable`, {}, {
      headers: authStore.authHeader
    })
    s.status = { ...s.status, webhook_enabled: false }
    schedule.webhook_enabled = false
    await loadSchedules()
  } catch (e) {
    s.error = apiErrorMessage(e, 'Failed to turn off the webhook')
  } finally {
    s.busy = false
  }
}

async function enableSignature(schedule) {
  const s = webhookState[schedule.id]
  if (s.status?.auth_enabled && !confirm('Rotate the signing secret? The current secret stops working immediately.')) return
  s.busy = true; s.error = ''
  try {
    const { data } = await axios.post(
      `/api/agents/${props.agentName}/schedules/${schedule.id}/webhook/secret`, {},
      { headers: authStore.authHeader }
    )
    s.secretOnce = data.signing_secret   // shown exactly once
    // Merge auth state without discarding the URL.
    s.status = { ...s.status, auth_enabled: true, has_secret: true, signature_header: data.signature_header }
  } catch (e) {
    s.error = e.response?.data?.detail || 'Failed to enable signature auth'
  } finally {
    s.busy = false
  }
}

async function disableSignature(schedule) {
  if (!confirm('Disable signature auth? The webhook URL stays live but becomes unauthenticated again.')) return
  const s = webhookState[schedule.id]
  s.busy = true; s.error = ''
  try {
    const { data } = await axios.delete(
      `/api/agents/${props.agentName}/schedules/${schedule.id}/webhook/secret`,
      { headers: authStore.authHeader }
    )
    s.status = data; s.secretOnce = null
  } catch (e) {
    s.error = e.response?.data?.detail || 'Failed to disable signature auth'
  } finally {
    s.busy = false
  }
}
let executionPollTimer = null

// Confirm dialog state
const confirmDialog = reactive({
  visible: false,
  title: '',
  message: '',
  confirmText: 'Delete',
  variant: 'danger',
  confirmVariant: 'danger',
  onConfirm: () => {}
})

// Computed: Parse tool calls from selected execution
const parsedToolCalls = computed(() => {
  if (!selectedExecution.value?.tool_calls) return []
  try {
    const calls = JSON.parse(selectedExecution.value.tool_calls)
    // Filter to only tool_use entries (not tool_result)
    return calls.filter(c => c.type === 'tool_use')
  } catch {
    return []
  }
})

const formData = ref({
  name: '',
  cron_expression: '',
  message: '',
  description: '',
  timezone: 'UTC',
  enabled: true,
  timeout_seconds: 3600,  // 60 min default (#665)
  allowed_tools: null,  // null = all tools allowed
  model: '',  // '' = use platform default (#831); non-empty = explicit override
  // RETRY-001: Retry configuration. 0 = disabled (default, #476); 1-5 opt-in.
  max_retries: 0,
  retry_delay_seconds: 60  // Seconds between retries (30-600 range)
})

// Tool categories for allowed tools selection
const toolCategories = [
  {
    name: 'Files',
    tools: [
      { value: 'Read', label: 'Read' },
      { value: 'Write', label: 'Write' },
      { value: 'Edit', label: 'Edit' },
      { value: 'NotebookEdit', label: 'NotebookEdit' }
    ]
  },
  {
    name: 'Search',
    tools: [
      { value: 'Glob', label: 'Glob' },
      { value: 'Grep', label: 'Grep' }
    ]
  },
  {
    name: 'System',
    tools: [
      { value: 'Bash', label: 'Bash' }
    ]
  },
  {
    name: 'Web',
    tools: [
      { value: 'WebFetch', label: 'WebFetch' },
      { value: 'WebSearch', label: 'WebSearch' }
    ]
  },
  {
    name: 'Advanced',
    tools: [
      { value: 'Task', label: 'Task (Agents)' }
    ]
  }
]

// Tool selection helpers
function isToolSelected(tool) {
  return formData.value.allowed_tools !== null && formData.value.allowed_tools.includes(tool)
}

function toggleTool(tool) {
  if (formData.value.allowed_tools === null) {
    formData.value.allowed_tools = [tool]
  } else if (formData.value.allowed_tools.includes(tool)) {
    formData.value.allowed_tools = formData.value.allowed_tools.filter(t => t !== tool)
  } else {
    formData.value.allowed_tools = [...formData.value.allowed_tools, tool]
  }
}

function toggleAllTools() {
  if (formData.value.allowed_tools === null) {
    // Switch to restricted mode (empty list)
    formData.value.allowed_tools = []
  } else {
    // Switch to unrestricted mode
    formData.value.allowed_tools = null
  }
}

// #1634: a superseded load must not paint over a newer one. Clearing the list in
// the agent-name watcher cannot stop a LATE response: switching A→B while A's GET
// is in flight lands A's rows under B's header (and clears the spinner early)
// whenever A resolves last. Also covers two same-agent refreshes racing (AC #3).
// Per-instance: `let` inside <script setup>.
let loadSeq = 0

// Load schedules
async function loadSchedules() {
  const seq = ++loadSeq
  loading.value = true
  loadError.value = ''
  try {
    const response = await axios.get(`/api/agents/${props.agentName}/schedules`, {
      headers: authStore.authHeader
    })
    if (seq !== loadSeq) return
    schedules.value = response.data
    // #5431: a result mail that did not go is newer than the row's "on its way".
    for (const row of response.data) if (row.email_results_error) clearEmailReceipt(row.id)
    loadError.value = ''
  } catch (error) {
    if (seq !== loadSeq) return
    console.error('Failed to load schedules:', error)
    loadError.value = apiErrorMessage(error, 'Request failed')
  } finally {
    if (seq === loadSeq) loading.value = false
  }
  loadPerf()
}

// #1115: fetch the per-schedule rollups (one call, store-cached) and index
// by schedule_id for inline row stats. Best-effort — failure leaves rows
// without stats, never blocks the list.
async function loadPerf() {
  const seq = loadSeq          // #1634: the load that owns this refresh
  try {
    const summary = await executionsStore.fetchSchedulesSummary(props.agentName, PERF_WINDOW)
    if (seq !== loadSeq) return
    const map = {}
    for (const row of summary?.schedules || []) map[row.schedule_id] = row
    perfBySchedule.value = map
  } catch (e) {
    console.error('Failed to load schedule performance:', e)
  }
}

function fmtSuccessRate(rate) {
  return rate == null ? '—' : `${Math.round(rate * 100)}%`
}
function successRateClass(rate) {
  if (rate == null) return 'text-gray-500 dark:text-gray-400'
  if (rate >= 0.9) return 'text-status-success-700 dark:text-status-success-400'
  if (rate >= 0.5) return 'text-status-warning-700 dark:text-status-warning-400'
  return 'text-status-danger-600 dark:text-status-danger-400'
}
function fmtPerfDuration(ms) {
  if (ms == null) return '—'
  if (ms < 1000) return `${ms}ms`
  if (ms < 60000) return `${(ms / 1000).toFixed(1)}s`
  return `${Math.round(ms / 60000)}m`
}

// Save schedule (create or update)
async function saveSchedule() {
  formLoading.value = true
  formError.value = ''

  try {
    // Normalize '' → null so DB stores NULL, not empty string (#831)
    const payload = { ...formData.value, model: formData.value.model || null }
    // trinity-enterprise#1627: an edit sends `enabled` only when the person
    // changed it, so saving a form opened before the owner disabled the
    // schedule does not switch it back on.
    if (editingSchedule.value && payload.enabled === editingSchedule.value.enabled) {
      delete payload.enabled
    }
    if (editingSchedule.value) {
      // Update
      await axios.put(
        `/api/agents/${props.agentName}/schedules/${editingSchedule.value.id}`,
        payload,
        { headers: authStore.authHeader }
      )
    } else {
      // Create
      await axios.post(
        `/api/agents/${props.agentName}/schedules`,
        payload,
        { headers: authStore.authHeader }
      )
      track('schedule_created', { schedule_count: schedules.value.length + 1 })  // trinity-enterprise#1872
    }
    // #1634: refresh BEFORE closing. With the list no longer unmounting during a
    // refetch, closing first leaves the stale row interactive — a click on its
    // Edit button opens the modal pre-filled from pre-save data, and saving that
    // silently reverts the edit just made. Keeping the modal up — it already
    // shows the sanctioned in-button spinner (`formLoading`) — removes the
    // interactive-stale window entirely and gives the create path the progress
    // signal it otherwise loses.
    await loadSchedules()
    closeForm()
  } catch (error) {
    // #4281: the runtime 409 is a named refusal `{code, message}`; read its message
    // rather than render the object.
    formError.value = apiErrorMessage(error, 'Failed to save schedule')
  } finally {
    formLoading.value = false
  }
}

// Close form and reset
function closeForm() {
  showCreateForm.value = false
  editingSchedule.value = null
  formError.value = ''
  cronTouched.value = false // #925: next create starts un-flashed

  formData.value = {
    name: '',
    cron_expression: '',
    message: '',
    description: '',
    timezone: 'UTC',
    enabled: true,
    timeout_seconds: 3600,  // 60 min default (#665)
    allowed_tools: null,
    model: '',  // '' = use platform default (#831)
    // RETRY-001
    max_retries: 0,
    retry_delay_seconds: 60
  }
}

// Edit schedule
function editSchedule(schedule) {
  editingSchedule.value = schedule
  formData.value = {
    name: schedule.name,
    cron_expression: schedule.cron_expression,
    message: schedule.message,
    description: schedule.description || '',
    timezone: schedule.timezone,
    enabled: schedule.enabled,
    timeout_seconds: schedule.timeout_seconds || 3600,  // #665
    allowed_tools: schedule.allowed_tools || null,
    model: schedule.model || '',  // '' = use platform default (#831)
    // RETRY-001
    max_retries: schedule.max_retries ?? 0,
    retry_delay_seconds: schedule.retry_delay_seconds ?? 60
  }
}

// trinity-enterprise#1627: the agent's owner tier stopping a schedule another
// person created. The server says who created it; a read that names nobody
// says "another person".
function createdBySomeoneElse(schedule) {
  return props.ownerTier && schedule.created_by_you === false
}
function creatorWords(schedule) {
  return schedule.created_by || 'another person'
}
// trinity-enterprise#1623: a creator who can no longer open the agent is told
// nothing, and the schedule does not run; only the server's explicit false.
function creatorLostAccess(schedule) {
  return schedule.created_by_has_access === false
}

// Delete schedule
function deleteSchedule(schedule) {
  if (createdBySomeoneElse(schedule)) {
    confirmDialog.title = 'Delete this schedule?'
    confirmDialog.message = creatorLostAccess(schedule)
      ? `“${schedule.name}” was created by ${creatorWords(schedule)}, who no longer has access to this agent. It leaves this list. A run already in progress will finish.`
      : `“${schedule.name}” was created by ${creatorWords(schedule)}. It stops running and leaves this list, and they will be told. A run already in progress will finish.`
  } else {
    confirmDialog.title = 'Delete Schedule'
    confirmDialog.message = `Are you sure you want to delete the schedule "${schedule.name}"?`
  }
  confirmDialog.confirmText = 'Delete'
  confirmDialog.variant = 'danger'
  confirmDialog.confirmVariant = 'danger'
  confirmDialog.onConfirm = async () => {
    deleteLoading.value = schedule.id
    clearActionError()
    try {
      await axios.delete(`/api/agents/${props.agentName}/schedules/${schedule.id}`, {
        headers: authStore.authHeader
      })
      await loadSchedules()
    } catch (error) {
      // alert() blocks the page and dies on OK, leaving no record of what
      // failed; an inline error persists next to the row (#1926).
      reportActionFailure(error, `delete the schedule "${schedule.name}"`)
    } finally {
      deleteLoading.value = null
    }
  }
  confirmDialog.visible = true
}

function clearActionError() {
  actionError.value = ''
  actionErrorDetail.value = ''
}

// #1926 — one place that turns a failed verb into a persistent, named error.
function reportActionFailure(error, what) {
  console.error(`Failed to ${what}:`, error)
  // #4281: a named refusal ({code, message}) is the server saying no on
  // purpose, so trying again cannot succeed. Its message is the reason.
  if (apiErrorCode(error)) {
    actionError.value = `Couldn't ${what}. ${apiErrorMessage(error, 'Request failed')}`
    actionErrorDetail.value = ''
    return
  }
  actionError.value = `Couldn't ${what}. Nothing was changed — try again.`
  actionErrorDetail.value = apiErrorMessage(error, 'Request failed')
}

// Toggle schedule enabled/disabled. trinity-enterprise#1627: disabling a
// schedule another person created asks first; enabling never does.
function toggleSchedule(schedule) {
  if (schedule.enabled && createdBySomeoneElse(schedule)) {
    confirmDialog.title = 'Disable this schedule?'
    confirmDialog.message = creatorLostAccess(schedule)
      ? `“${schedule.name}” was created by ${creatorWords(schedule)}, who no longer has access to this agent, so it does not run. To remove it, delete it.`
      : `“${schedule.name}” was created by ${creatorWords(schedule)}. It stops running, and so does its webhook. They will be told, and they can enable it again. To stop it for good, delete it.`
    confirmDialog.confirmText = 'Disable'
    confirmDialog.variant = 'warning'
    confirmDialog.confirmVariant = 'primary'
    confirmDialog.onConfirm = () => switchSchedule(schedule)
    confirmDialog.visible = true
    return
  }
  return switchSchedule(schedule)
}

async function switchSchedule(schedule) {
  toggleLoading.value.add(schedule.id)
  clearActionError()
  const wanted = schedule.enabled ? 'disable' : 'enable'
  try {
    if (props.ownerTier) {
      await axios.post(`/api/agents/${props.agentName}/schedules/${schedule.id}/${wanted}`, {}, {
        headers: authStore.authHeader
      })
    } else {
      // The enable/disable routes are the owner's; the creator switches their
      // own schedule through the update route (trinity-enterprise#1627).
      await axios.put(`/api/agents/${props.agentName}/schedules/${schedule.id}`, { enabled: !schedule.enabled }, {
        headers: authStore.authHeader
      })
    }
    await loadSchedules()
  } catch (error) {
    // The row reverts to its server state on reload, so without this the user
    // sees the toggle snap back with no explanation (#1926).
    reportActionFailure(error, `${wanted} the schedule "${schedule.name}"`)
  } finally {
    toggleLoading.value.delete(schedule.id)
  }
}

// trinity-enterprise#1391: stop mailing this schedule's results. The control
// the result mail and the assistant card name ("Stop emailing").
const emailStopLoading = ref(new Set())
async function stopEmailing(schedule) {
  emailStopLoading.value.add(schedule.id)
  clearEmailReceipt(schedule.id)
  clearActionError()
  try {
    await axios.post(`/api/agents/${props.agentName}/schedules/${schedule.id}/email-me`, { enabled: false }, {
      headers: authStore.authHeader
    })
    await loadSchedules()
  } catch (error) {
    reportActionFailure(error, `stop emailing the results of "${schedule.name}"`)
  } finally {
    emailStopLoading.value.delete(schedule.id)
  }
}

// trinity-enterprise#1401: start mailing this schedule's results to the
// viewer. The server's verdict is the only gate (`can_email_results`), and
// only for a schedule that is not emailed, so it never takes the mail away
// from the person who turned it on. The row's state comes only from the list
// read again afterwards; the server's own sentence shows under the row.
const emailStartLoading = ref(new Set())
// #5431: that sentence is a one-time confirmation. It goes after
// EMAIL_RECEIPT_MS, or sooner when a list read shows a result mail that did
// not go. The time is needed because nothing polls this list, and it is long
// because the start can take 30 s, so the person may be looking elsewhere.
// Any error in a read applied after the start is a later one: the server
// clears the old note before it answers, and `loadSeq` drops earlier reads.
const EMAIL_RECEIPT_MS = 30_000
const emailReceipts = ref({})
const emailReceiptTimers = new Map()
// Per agent: a start still sending when the agent changes writes nothing
// into the next agent's rows (bumped by the agentName watcher).
let emailAgentSeq = 0
function offersEmailStart(schedule) {
  return !schedule.email_results && schedule.can_email_results === true
}
function showEmailReceipt(scheduleId, message) {
  clearEmailReceipt(scheduleId)
  emailReceipts.value = { ...emailReceipts.value, [scheduleId]: message }
  emailReceiptTimers.set(scheduleId, setTimeout(() => clearEmailReceipt(scheduleId), EMAIL_RECEIPT_MS))
}
function clearAllEmailReceipts() {
  for (const timer of emailReceiptTimers.values()) clearTimeout(timer)
  emailReceiptTimers.clear()
  emailReceipts.value = {}
}
function clearEmailReceipt(scheduleId) {
  if (!(scheduleId in emailReceipts.value)) return
  clearTimeout(emailReceiptTimers.get(scheduleId))
  emailReceiptTimers.delete(scheduleId)
  const rest = { ...emailReceipts.value }
  delete rest[scheduleId]
  emailReceipts.value = rest
}
async function startEmailing(schedule) {
  if (emailStartLoading.value.has(schedule.id)) return
  const seq = emailAgentSeq
  emailStartLoading.value.add(schedule.id)
  clearEmailReceipt(schedule.id)
  clearActionError()
  try {
    // It can take up to 30 s: the server sends the first mail before it answers.
    const response = await axios.post(`/api/agents/${props.agentName}/schedules/${schedule.id}/email-me`, { enabled: true }, {
      headers: authStore.authHeader
    })
    if (seq !== emailAgentSeq) return
    const message = response?.data?.message
    if (typeof message === 'string' && message.trim()) {
      showEmailReceipt(schedule.id, message)
    }
    await loadSchedules()
  } catch (error) {
    if (seq !== emailAgentSeq) return
    reportActionFailure(error, `start emailing the results of "${schedule.name}"`)
  } finally {
    if (seq === emailAgentSeq) emailStartLoading.value.delete(schedule.id)
  }
}

// #4281: an owner-tier person's Run now on a schedule whose runs have another
// person's access runs once with THEIR access, not the access its scheduled
// runs get, and only from the version they reviewed. The review shows a COPY
// of the read taken when it opens, and the request names that copy's version,
// so a list refresh while it is open cannot change what is sent. Every other
// Run now goes straight through and names no version.
const runNowOpen = ref(false)
const runNowTarget = ref(null)
const runNowError = ref('')
// Set from a "changed" refusal until the person says they read the version now
// shown: the review's run button is disabled meanwhile, so input meant for the
// version they confirmed cannot start the one that replaced it.
const runNowReviewAgain = ref(false)
// Which opening of the review is on screen. An answer that arrives for an
// earlier opening (the review was opened again, on this or another schedule,
// while it was on its way) changes nothing; the review that asked is gone.
let runNowOpening = 0

function requestRun(schedule) {
  if (doesNotRun(schedule)) return  // trinity-enterprise#1623: refused at dispatch whoever starts it
  if (!warnsOnRunNow(schedule, props.ownerTier)) {
    triggerSchedule(schedule)
    return
  }
  runNowOpening += 1
  runNowTarget.value = snapshotOf(schedule)
  runNowError.value = ''
  runNowReviewAgain.value = false
  runNowOpen.value = true
}

function acknowledgeRunNowNotice() {
  runNowError.value = ''
  runNowReviewAgain.value = false
}

async function submitRunNow(body) {
  const target = runNowTarget.value
  const opening = runNowOpening
  const stillThisReview = () => opening === runNowOpening
  runNowError.value = ''
  const error = await postTrigger(target, body)
  if (!stillThisReview()) return
  if (!error) {
    runNowOpen.value = false
    return
  }
  const code = apiErrorCode(error)
  if (code === 'schedule_changed_since_review') {
    runNowReviewAgain.value = true
    // Show the version that now exists, so the next confirm runs what the
    // person can see, once they say they have read it.
    await loadSchedules()
    if (!stillThisReview()) return
    const fresh = loadError.value ? null : schedules.value.find((s) => s.id === target.id)
    if (fresh) {
      runNowTarget.value = snapshotOf(fresh)
      runNowError.value = runNowRefusalText(code, apiErrorMessage(error, 'This schedule changed, so nothing was run.'))
    } else {
      runNowError.value = loadError.value
        ? "Nothing was run, and Trinity couldn't load the current version of this schedule. Close this review and open it again once the list has loaded."
        : 'This schedule no longer exists, so nothing was run.'
      runNowTarget.value = { ...target, gone: true }
    }
    return
  }
  runNowError.value = triggerFailureText(target, error)
}

// #4281 take-over. The dialog shows a COPY of the read the person
// opened it on, so a list refresh while it is open cannot change what is sent.
const takeOverOpen = ref(false)
const takeOverTarget = ref(null)
const takeOverWebhook = ref({ state: 'loading' })
const takeOverError = ref('')
let takeOverSeq = 0

const snapshotOf = (schedule) => JSON.parse(JSON.stringify(schedule))

// The refusals after which the version on screen is no longer the one that
// exists: the review is reloaded. The delivery refusal is one of them, since
// the server decides the delivery before it compares the version (a delivery
// added after the open arrives as this code, not as `changed_since_review`).
const TAKE_OVER_REVIEW_AGAIN = new Set([
  'schedule_changed_since_review',
  'schedule_not_restricted',
  'schedule_delivers_to_another_person',
  'schedule_not_found',
])

async function loadTakeOverWebhook(schedule) {
  const seq = ++takeOverSeq
  takeOverWebhook.value = { state: 'loading' }
  try {
    const status = await schedulesStore.fetchWebhookStatus(props.agentName, schedule.id)
    if (seq !== takeOverSeq) return
    takeOverWebhook.value = { state: status?.has_token ? 'live' : 'none' }
  } catch (error) {
    if (seq !== takeOverSeq) return
    console.error('Failed to read the webhook state for a take-over review:', error)
    takeOverWebhook.value = { state: 'failed' }
  }
}

function openTakeOver(schedule) {
  takeOverTarget.value = snapshotOf(schedule)
  takeOverError.value = ''
  takeOverOpen.value = true
  loadTakeOverWebhook(schedule)
}

async function submitTakeOver(body) {
  const target = takeOverTarget.value
  takeOverError.value = ''
  try {
    await schedulesStore.takeOver(props.agentName, target.id, body)
    takeOverOpen.value = false
    await loadSchedules()
  } catch (error) {
    const code = apiErrorCode(error)
    takeOverError.value = takeOverRefusalText(code, apiErrorMessage(error, "Couldn't take the schedule over. Nothing was changed — try again."))
    if (TAKE_OVER_REVIEW_AGAIN.has(code) || error?.response?.status === 404) {
      // Show the version that now exists, so the next confirm adopts what
      // the person can see (or offers nothing when there is nothing to adopt).
      await loadSchedules()
      if (loadError.value) {
        // The list read failed: what is on screen is the refused version.
        takeOverError.value = "Nothing was changed, and Trinity couldn't load the current version of this schedule. Close this review and open it again once the list has loaded."
        takeOverTarget.value = { ...target, can_take_over: false }
        return
      }
      const fresh = schedules.value.find((s) => s.id === target.id)
      if (fresh) {
        takeOverTarget.value = snapshotOf(fresh)
        loadTakeOverWebhook(fresh)
      } else {
        takeOverTarget.value = { ...target, can_take_over: false }
      }
    }
  }
}

// trinity-enterprise#1623: a Run now the list was too old to switch off. The
// creator lost access; the refusal's message is the whole reason.
const CREATOR_LOST_ACCESS = 'schedule_creator_lost_access'

// Start a run of `schedule`; the error when it failed, else null.
async function postTrigger(schedule, body = {}) {
  triggerLoading.value = schedule.id
  try {
    await axios.post(`/api/agents/${props.agentName}/schedules/${schedule.id}/trigger`, body, {
      headers: authStore.authHeader
    })
    // Reload executions if expanded
    if (expandedSchedule.value === schedule.id) {
      await loadExecutions(schedule.id)
    }
    return null
  } catch (error) {
    // #1968: an uncoded 409 is the lock: a run is in flight. Reload so the
    // user can see the run in question.
    if (error?.response?.status === 409 && !apiErrorCode(error) && expandedSchedule.value === schedule.id) {
      await loadExecutions(schedule.id)
    }
    // trinity-enterprise#1623: the list was older than the creator's access.
    // Reload it, so the row says the schedule does not run.
    if (apiErrorCode(error) === CREATOR_LOST_ACCESS) {
      await loadSchedules()
    }
    return error
  } finally {
    triggerLoading.value = null
  }
}

// Trigger schedule manually
async function triggerSchedule(schedule) {
  clearActionError()
  const error = await postTrigger(schedule)
  if (!error) return
  // #1968: an uncoded 409 means the schedule is already running, which is not
  // the "nothing was changed — try again" case: a run IS in flight, and
  // retrying only hits the same lock. A coded 409 is a refusal and says its
  // own reason (reportActionFailure); a creator's lost access says only its own.
  if (apiErrorCode(error) === CREATOR_LOST_ACCESS) {
    actionError.value = apiErrorMessage(error, 'Request failed')
    actionErrorDetail.value = ''
  } else if (error?.response?.status === 409 && !apiErrorCode(error)) {
    actionError.value = `"${schedule.name}" is already running — no new run was started.`
    actionErrorDetail.value = ''
  } else {
    reportActionFailure(error, `run the schedule "${schedule.name}" now`)
  }
}

// The same answers, said inside the Run now review.
function triggerFailureText(schedule, error) {
  const what = `run the schedule "${schedule.name}" now`
  if (apiErrorCode(error) === CREATOR_LOST_ACCESS) return apiErrorMessage(error, 'Request failed')
  if (error?.response?.status === 409 && !apiErrorCode(error)) {
    return `"${schedule.name}" is already running — no new run was started.`
  }
  if (apiErrorCode(error)) return `Couldn't ${what}. ${apiErrorMessage(error, 'Request failed')}`
  return `Couldn't ${what}. Nothing was changed — try again.`
}

// Toggle execution history
async function toggleExecutions(scheduleId) {
  if (expandedSchedule.value === scheduleId) {
    expandedSchedule.value = null
    stopExecutionPolling()
  } else {
    expandedSchedule.value = scheduleId
    await loadExecutions(scheduleId)
    startExecutionPolling(scheduleId)
  }
}

// Auto-refresh execution list when there are running executions
function startExecutionPolling(scheduleId) {
  stopExecutionPolling()
  executionPollTimer = setInterval(async () => {
    const execs = executions.value[scheduleId]
    const hasRunning = execs && execs.some(e => e.status === 'running')
    if (hasRunning && expandedSchedule.value === scheduleId) {
      await loadExecutions(scheduleId)
    } else if (!hasRunning) {
      stopExecutionPolling()
    }
  }, 10000) // Poll every 10 seconds
}

function stopExecutionPolling() {
  if (executionPollTimer) {
    clearInterval(executionPollTimer)
    executionPollTimer = null
  }
}

// #1927: loading / failed / empty / ready (+ stale) for one schedule's history,
// from the one rule in utils/loadingState.js. "Loaded" means a fetch succeeded
// for THIS schedule (the row is a list), so the empty copy can only follow a
// succeeded-and-returned-zero fetch.
function execView(scheduleId) {
  const list = executions.value[scheduleId]
  const hasLoaded = Array.isArray(list)
  return viewState({
    loading: !!executionsLoading.value[scheduleId],
    hasLoaded,
    error: executionsError.value[scheduleId],
    count: hasLoaded ? list.length : 0,
  })
}

// Load executions for a schedule. Keyed by schedule id throughout, so a late
// response for a collapsed row lands on that row and never on the one now open.
async function loadExecutions(scheduleId) {
  executionsLoading.value[scheduleId] = true
  try {
    const response = await axios.get(
      `/api/agents/${props.agentName}/schedules/${scheduleId}/executions?limit=20`,
      { headers: authStore.authHeader }
    )
    executions.value[scheduleId] = Array.isArray(response.data) ? response.data : []
    executionsError.value[scheduleId] = ''
    executionsLoadedAt.value[scheduleId] = Date.now()
  } catch (error) {
    console.error('Failed to load executions:', error)
    // Keep whatever rows are on screen; the chain renders failed (no data) or
    // the stale banner (data) from this field.
    executionsError.value[scheduleId] = apiErrorMessage(error, 'Request failed')
  } finally {
    executionsLoading.value[scheduleId] = false
  }
}

// Set cron preset
function setCronPreset(preset) {
  formData.value.cron_expression = preset
}

// Format helpers
function formatRelativeTime(dateStr) {
  if (!dateStr) return ''
  const date = parseUTC(dateStr)
  const now = new Date()
  const diff = (date - now) / 1000

  if (diff > 0) {
    // Future
    if (diff < 60) return `in ${Math.round(diff)}s`
    if (diff < 3600) return `in ${Math.round(diff / 60)}m`
    if (diff < 86400) return `in ${Math.round(diff / 3600)}h`
    return `in ${Math.round(diff / 86400)}d`
  } else {
    // Past
    const absDiff = Math.abs(diff)
    if (absDiff < 60) return `${Math.round(absDiff)}s ago`
    if (absDiff < 3600) return `${Math.round(absDiff / 60)}m ago`
    if (absDiff < 86400) return `${Math.round(absDiff / 3600)}h ago`
    return `${Math.round(absDiff / 86400)}d ago`
  }
}

// #1472: an ENABLED schedule whose next_run_at is in the past is "overdue" —
// the scheduler hasn't advanced its projection. Renders an explicit warning
// instead of the nonsensical "Next: Nd ago". A 60s grace avoids flashing
// "Overdue" during the brief fire→advance window.
function isOverdue(schedule) {
  if (!schedule.enabled || !schedule.next_run_at) return false
  return parseUTC(schedule.next_run_at).getTime() < Date.now() - 60_000
}

function formatOverdue(dateStr) {
  const diff = Math.max(0, (Date.now() - parseUTC(dateStr).getTime()) / 1000)
  if (diff < 60) return `${Math.round(diff)}s`
  if (diff < 3600) return `${Math.round(diff / 60)}m`
  if (diff < 86400) return `${Math.round(diff / 3600)}h`
  return `${Math.round(diff / 86400)}d`
}

function formatDateTime(dateStr) {
  if (!dateStr) return ''
  return parseUTC(dateStr).toLocaleString()
}

function formatDuration(ms) {
  if (!ms) return ''
  if (ms < 1000) return `${ms}ms`
  if (ms < 60000) return `${(ms / 1000).toFixed(1)}s`
  return `${(ms / 60000).toFixed(1)}m`
}

function formatTimeout(seconds) {
  if (!seconds) return '15m'
  if (seconds < 60) return `${seconds}s`
  if (seconds < 3600) return `${Math.round(seconds / 60)}m`
  return `${Math.round(seconds / 3600)}h`
}

function formatTokens(tokens) {
  if (!tokens) return '-'
  if (tokens >= 1000) return `${(tokens / 1000).toFixed(1)}K`
  return tokens.toString()
}

const platformDefaultText = computed(() =>
  `platform default${platformDefaultModel.value ? ` (${platformDefaultModel.value})` : ''}`)

// The model a schedule's runs use. On an OpenCode agent the server answers it
// (`run_model_source`, #5389): the platform default is a Claude model OpenCode
// never runs, and a saved model may not be the one the runs get.
function scheduleModel(schedule) {
  const source = schedule.run_model_source
  if (!source) {
    return {
      text: schedule.model || platformDefaultText.value,
      title: `Model: ${schedule.model || 'platform default'}`,
      own: !!schedule.model
    }
  }
  const text = schedule.run_model || 'agent default'
  const unused = source === 'agent' && schedule.model && schedule.model !== schedule.run_model
  return {
    text,
    title: unused
      ? `Model: ${text}. This schedule was saved with ${schedule.model}, which this agent does not run.`
      : `Model: ${text}`,
    own: source === 'schedule'
  }
}

// A run whose row names no model.
function unnamedModelText(exec) {
  const schedule = schedules.value.find(s => s.id === exec.schedule_id)
  return schedule?.run_model_source ? 'Not recorded' : platformDefaultText.value
}

function formatContextPercent(used, max) {
  if (!used || !max) return ''
  return `${Math.round((used / max) * 100)}%`
}

function getContextBarColor(used, max) {
  if (!used || !max) return 'bg-gray-400'
  const percent = (used / max) * 100
  if (percent < 50) return 'bg-status-success-500'
  if (percent < 75) return 'bg-status-warning-500'
  if (percent < 90) return 'bg-status-urgent-500'
  return 'bg-status-danger-500'
}

function viewExecutionDetail(exec) {
  selectedExecution.value = exec
}

function summarizeToolInput(tool) {
  if (!tool.input) return ''
  const input = tool.input

  // Common patterns for different tools
  if (input.file_path) {
    const parts = input.file_path.split('/')
    return parts.slice(-2).join('/')
  }
  if (input.pattern) return input.pattern
  if (input.command) return input.command.substring(0, 40) + (input.command.length > 40 ? '...' : '')
  if (input.query) return input.query.substring(0, 40)
  if (input.url) return input.url.substring(0, 40)

  // Fallback: first string value
  for (const [key, value] of Object.entries(input)) {
    if (typeof value === 'string' && value.length < 50) {
      return `${key}: ${value}`
    }
  }
  return ''
}

// Watch for agent name changes
watch(() => props.agentName, () => {
  // #1634: this state belongs to the PREVIOUS agent. With the spinner now gated
  // on "no data yet", leaving it would (a) suppress the panel-wide spinner the
  // new agent's first load needs and (b) render the old agent's rows under the
  // new agent's header. ORDERING: loadSchedules() sets loading=true
  // synchronously (no await precedes it) and this watcher is flush:'pre', so
  // both writes land in one flush — no empty-state frame. Keep that line first.
  schedules.value = []
  perfBySchedule.value = {}
  // #1926 state is per-agent too: a failed verb on agent A must not show as an
  // error banner under agent B. (loadError clears inside loadSchedules().)
  clearActionError()
  // trinity-enterprise#1401: a start in flight and its sentence are per-agent.
  emailAgentSeq++
  emailStartLoading.value = new Set()
  clearAllEmailReceipts()
  // #1927: execution-history state is per-agent too — and its 10s poll must not
  // keep hitting the previous agent's schedule id under the new agent's header.
  stopExecutionPolling()
  expandedSchedule.value = null
  executions.value = {}
  executionsLoading.value = {}
  executionsError.value = {}
  executionsLoadedAt.value = {}
  loadSchedules()
})

// Watch for initial message to pre-fill create form
watch(() => props.initialMessage, (newMessage) => {
  if (newMessage) {
    // Pre-fill the form and open create modal
    formData.value.message = newMessage
    formData.value.name = ''
    formData.value.cron_expression = ''
    formData.value.description = ''
    formData.value.timezone = 'UTC'
    formData.value.enabled = true
    formData.value.timeout_seconds = 3600  // #665
    formData.value.allowed_tools = null
    cronTouched.value = false // #925: this path opens the form without closeForm()
    showCreateForm.value = true
  }
}, { immediate: true })

onMounted(async () => {
  loadSchedules()
  // Fetch platform default model for display and ModelSelector placeholder (#831)
  try {
    const r = await axios.get('/api/settings/feature-flags', { headers: authStore.authHeader })
    platformDefaultModel.value = r.data.platform_default_model || ''
  } catch {
    // non-critical; falls back to generic placeholder
  }
})

onUnmounted(() => {
  stopExecutionPolling()
  clearAllEmailReceipts()
})
</script>
