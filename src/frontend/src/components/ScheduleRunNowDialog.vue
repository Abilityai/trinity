<template>
  <!--
    The review an owner-tier person reads before a Run now that has more
    access than the schedule's own runs (`run_now_lifts`). The run has the
    viewer's access for this one run only, so the dialog shows what it runs
    (full prompt, tools, model, validation, delivery) from a copy the panel took when it
    opened, and the request names exactly this version
    (`utils/scheduleRunTier.js::runNowBody`). The panel owns the request and
    passes a refusal back as `error`. After a "changed" refusal the panel shows
    the current version with `reviewAgain`: the run button stays disabled and
    focus goes to Cancel until the person says they reviewed what is shown.

    Everything stays reachable in a short window (200% zoom, a phone). Only the
    body shrinks, and never below `min-h-28`; past that the whole review
    scrolls inside the panel, so the notice cannot push the buttons out of a
    panel that clips. The body and the prompt are focusable regions, so the
    keyboard can scroll them; focus still opens on Cancel (see `cancelButton`).
  -->
  <BaseModal
    :model-value="modelValue"
    panel-class="relative flex max-h-[85vh] w-full max-w-xl flex-col overflow-hidden rounded-lg bg-white shadow-xl dark:bg-gray-800"
    labelledby="run-now-review-title"
    :close-on-backdrop="!busy"
    @close="cancel"
  >
    <div v-if="schedule" class="flex min-h-0 flex-col overflow-y-auto" data-testid="run-now-review">
      <div class="border-b border-gray-200 px-6 pb-4 pt-5 dark:border-gray-750">
        <h3 id="run-now-review-title" class="text-[18px] font-[650] text-gray-900 dark:text-gray-100">
          Run “{{ schedule.name }}” now?
        </h3>
        <p class="mt-2 text-[14px] text-gray-600 dark:text-gray-300" data-testid="run-now-review-intro">
          {{ introText }} You are starting this one run, so it has your access instead. Review what it runs first.
        </p>
      </div>

      <div
        class="min-h-28 flex-1 space-y-4 overflow-y-auto px-6 py-4 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-action-primary-500/40 dark:focus-visible:ring-action-primary-400/40"
        tabindex="0"
        role="region"
        aria-labelledby="run-now-review-title"
      >
        <section>
          <h4 id="run-now-review-prompt-label" class="mb-1 text-[11px] font-medium uppercase tracking-wide text-gray-500 dark:text-gray-400">Prompt</h4>
          <pre
            class="max-h-48 overflow-y-auto whitespace-pre-wrap break-words rounded-md border border-gray-200 bg-gray-50 p-3 font-mono text-[12.5px] text-gray-900 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-action-primary-500/40 dark:border-gray-750 dark:bg-gray-900 dark:text-gray-100 dark:focus-visible:ring-action-primary-400/40"
            tabindex="0"
            role="region"
            aria-labelledby="run-now-review-prompt-label"
            data-testid="run-now-review-prompt"
          >{{ schedule.message }}</pre>
        </section>

        <dl class="grid grid-cols-1 gap-3 text-[14px] sm:grid-cols-2">
          <div data-testid="run-now-review-tools">
            <dt class="text-[12.5px] text-gray-500 dark:text-gray-400">Allowed tools</dt>
            <dd class="text-gray-900 dark:text-gray-100">{{ toolsText }}</dd>
          </div>
          <div data-testid="run-now-review-model">
            <dt class="text-[12.5px] text-gray-500 dark:text-gray-400">Model</dt>
            <dd class="font-mono text-gray-900 dark:text-gray-100">{{ schedule.model || 'platform default' }}</dd>
          </div>
        </dl>

        <section data-testid="run-now-review-validation">
          <h4 class="mb-1 text-[11px] font-medium uppercase tracking-wide text-gray-500 dark:text-gray-400">Validation</h4>
          <p v-if="!schedule.validation_enabled" class="text-[14px] text-gray-900 dark:text-gray-100">Off</p>
          <p v-else class="text-[14px] text-gray-900 dark:text-gray-100">On for the schedule's own runs. This run is not validated, because it has your access.</p>
        </section>

        <section data-testid="run-now-review-delivery">
          <h4 class="mb-1 text-[11px] font-medium uppercase tracking-wide text-gray-500 dark:text-gray-400">Workspace delivery</h4>
          <p class="text-[14px] text-gray-900 dark:text-gray-100">{{ deliveryText }}</p>
        </section>

        <p class="text-[12.5px] text-gray-600 dark:text-gray-300" data-testid="run-now-review-retries">
          If this run fails and the schedule retries it, each retry has the schedule's own access, not yours.
        </p>
      </div>

      <div ref="footer" class="space-y-3 border-t border-gray-200 bg-gray-50 px-6 py-3 dark:border-gray-750 dark:bg-gray-900">
        <div v-if="error" data-testid="run-now-review-error">
          <InlineError
            :message="error"
            :retryable="reviewAgain && schedule.gone !== true"
            retry-label="I've reviewed this version"
            @retry="$emit('dismiss-error')"
            @dismiss="$emit('dismiss-error')"
          />
        </div>
        <div class="flex flex-col-reverse gap-2 sm:flex-row sm:justify-end">
          <BaseButton ref="cancelButton" variant="secondary" :disabled="busy" data-testid="run-now-review-cancel" @click="cancel">Cancel</BaseButton>
          <BaseButton
            ref="runButton"
            variant="primary"
            :loading="busy"
            loading-label="Starting…"
            :disabled="!canRun"
            data-destructive
            data-testid="run-now-review-confirm"
            @click="confirm"
          >Run once with my access</BaseButton>
        </div>
      </div>
    </div>
  </BaseModal>
</template>

<script setup>
import { computed, nextTick, ref, watch } from 'vue'
import BaseModal from './base/BaseModal.vue'
import BaseButton from './base/BaseButton.vue'
import InlineError from './InlineError.vue'
import { deliveryDecision, runNowBody } from '../utils/scheduleRunTier'

const props = defineProps({
  modelValue: { type: Boolean, default: false },
  // The schedule read the person is reviewing (a copy the panel holds still).
  // `gone: true` marks one that no longer exists: nothing can be run.
  schedule: { type: Object, default: null },
  viewerEmail: { type: String, default: null },
  busy: { type: Boolean, default: false },
  error: { type: String, default: '' },
  // The copy shown replaced the version the person pressed run on: running it
  // waits until they say they reviewed it (the notice's button, or closing it).
  reviewAgain: { type: Boolean, default: false },
})

const emit = defineEmits(['update:modelValue', 'confirm', 'dismiss-error'])

const canRun = computed(() => Boolean(props.schedule?.updated_at) && props.schedule?.gone !== true && !props.reviewAgain)

// Whenever the version on screen is one the person has not confirmed, and when
// they say they have read it, focus rests on Cancel, never on the run button:
// a repeated key press must not start a version that just appeared.
const cancelButton = ref(null)
const runButton = ref(null)
const footer = ref(null)
function focusCancel () {
  cancelButton.value?.$el?.focus?.()
}
watch(() => props.reviewAgain, async () => {
  if (!props.modelValue) return
  await nextTick()
  focusCancel()
})
// The body and the prompt come before Cancel in the tab order, so the modal
// shell's first-safe-control rule would open on the body. This runs after the
// shell's own initial focus (a post-flush watcher's tick resolves after the
// shell's pre-flush one), so the review still opens on Cancel.
watch(() => props.modelValue, async (open) => {
  if (!open) return
  await nextTick()
  if (props.modelValue) focusCancel()
}, { flush: 'post' })
// A notice grows the footer. In a short window that can push the focused
// button below the edge the review scrolls at, so the footer is brought back
// into view: focus stays where the person can see it, with the notice above.
watch(() => props.error, async (error) => {
  if (!error || !props.modelValue) return
  await nextTick()
  const focused = document.activeElement
  const buttons = [cancelButton.value?.$el, runButton.value?.$el]
  if (focused && buttons.includes(focused)) footer.value?.scrollIntoView?.({ block: 'nearest' })
}, { flush: 'post' })
const introText = computed(() => {
  const s = props.schedule
  if (s?.runs_as_reason?.code === 'creator_missing') {
    return "The account that created this schedule no longer exists, so its own runs have a shared person's access: no shell commands and no tools the owner added."
  }
  const creator = s?.created_by || 'Another person'
  if (s?.runs_as === 'shared_person') {
    return `${creator} created this schedule, so its own runs have their access as a person the agent is shared with: no shell commands and no tools the owner added.`
  }
  return `${creator} created this schedule, so its own runs have their access, not yours.`
})
// An empty list limits nothing: the scheduler sends a run no list then.
const toolsText = computed(() => {
  const tools = props.schedule?.allowed_tools
  return Array.isArray(tools) && tools.length ? tools.join(', ') : 'All tools'
})
const deliveryText = computed(() => {
  const s = props.schedule
  switch (deliveryDecision(s, props.viewerEmail)) {
    case 'none': return 'None: results stay on this agent.'
    case 'own': return `Delivers to your Workspace (${s.deliver_to_workspace_email}).`
    default: return `Delivers to ${s.deliver_to_workspace_email}'s Workspace. This run delivers there with your access.`
  }
})

function cancel () {
  if (props.busy) return
  emit('update:modelValue', false)
}

function confirm () {
  if (!canRun.value) return
  emit('confirm', runNowBody(props.schedule))
}
</script>
