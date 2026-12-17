<template>
  <!--
    Private access (trinity-enterprise#1420): the confirm, a live line per step,
    and reopen. One component, in the assistant's card and in Settings. Every
    state on it is the gateway's record as the instance last read it; the page
    keeps no copy of its own.
  -->
  <div class="space-y-3 text-[12.5px]" data-testid="private-access">
    <!-- Not read yet: space kept so the card does not jump on arrival. -->
    <div v-if="!store.loaded && !store.failed" class="h-24 rounded-md bg-gray-100 dark:bg-gray-750 animate-pulse motion-reduce:animate-none" aria-busy="true">
      <span class="sr-only">Reading where private access stands</span>
    </div>

    <InlineError
      v-else-if="!store.loaded"
      message="Couldn't read where private access stands. Check this instance can reach Trinity, then try again."
      retryable
      retry-label="Try again"
      @retry="store.load()"
    />

    <!-- Public, not asked: what changes and what stops, then the person's yes or no. -->
    <template v-else-if="offerable(record)">
      <ul class="space-y-1.5 list-disc pl-5 text-gray-900 dark:text-gray-100" data-testid="private-access-costs">
        <li v-for="line in COSTS" :key="line">{{ line }}</li>
      </ul>
      <!-- trinity-enterprise#1548: what the person needs first, in order, before any link is issued. -->
      <section v-if="prepare.length" class="space-y-2" data-testid="private-access-prepare">
        <h3 class="font-semibold text-gray-900 dark:text-gray-100">Before you start</h3>
        <ol class="space-y-2 list-decimal pl-5">
          <li v-for="p in prepare" :key="p.key" class="space-y-0.5" :data-testid="`private-access-prepare-${p.key}`">
            <p class="font-medium text-gray-900 dark:text-gray-100">{{ p.title }}</p>
            <p class="text-gray-600 dark:text-gray-300">{{ p.how }}</p>
            <a
              :href="p.link"
              target="_blank"
              rel="noopener noreferrer"
              class="inline-block font-medium underline text-action-primary-600 dark:text-action-primary-400"
            >{{ p.link_label }}</a>
          </li>
        </ol>
        <p class="text-gray-600 dark:text-gray-300" data-testid="private-access-prepare-then">{{ PREPARE_THEN }}</p>
      </section>
      <p
        v-if="warning"
        class="rounded-md border px-3 py-2 font-medium border-status-warning-200 dark:border-status-warning-500/30 bg-status-warning-50 dark:bg-status-warning-500/16 text-status-warning-700 dark:text-status-warning-300"
        role="note"
        data-testid="private-access-in-use"
      >{{ warning }}</p>
      <p v-if="failed" class="text-gray-600 dark:text-gray-300" data-testid="private-access-failed">{{ failed }}</p>
      <div class="flex flex-wrap gap-2">
        <BaseButton size="sm" :loading="store.busy === 'ask'" loading-label="Asking…" data-testid="private-access-ask" @click="ask">
          Make it private
        </BaseButton>
        <BaseButton v-if="declinable" variant="secondary" size="sm" :disabled="Boolean(store.busy)" data-testid="private-access-decline" @click="$emit('declined')">
          Not now
        </BaseButton>
      </div>
    </template>

    <!-- On the way, or closed: one line per step. -->
    <template v-else-if="shown(record)">
      <p v-if="isClosed(record)" class="flex items-center gap-2">
        <BaseBadge variant="neutral" dot data-testid="private-access-mark">{{ MARK }}</BaseBadge>
      </p>
      <ol v-else class="space-y-2" data-testid="private-access-steps">
        <li v-for="s in lines" :key="s.key" class="flex items-start gap-2" :data-testid="`private-access-step-${s.key}`" :data-status="s.status">
          <span class="mt-px flex-none w-4 h-4" :class="TONE[s.status]" aria-hidden="true">
            <svg v-if="s.status === 'done'" class="w-4 h-4" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round" viewBox="0 0 24 24"><path d="M5 13l4 4L19 7" /></svg>
            <svg v-else-if="s.status === 'waiting'" class="w-4 h-4 animate-pulse motion-reduce:animate-none" fill="currentColor" viewBox="0 0 24 24"><circle cx="12" cy="12" r="5" /></svg>
            <svg v-else class="w-4 h-4" fill="none" stroke="currentColor" stroke-width="2" viewBox="0 0 24 24"><circle cx="12" cy="12" r="7" /></svg>
          </span>
          <div class="min-w-0 flex-1 space-y-1">
            <p class="font-medium" :class="s.status === 'todo' ? 'text-gray-600 dark:text-gray-300' : 'text-gray-900 dark:text-gray-100'">
              {{ s.title }}<span class="sr-only">: {{ STATUS_WORDS[s.status] }}</span>
            </p>
            <p v-if="s.text" class="text-gray-600 dark:text-gray-300">{{ s.text }}</p>
            <!-- trinity-enterprise#1548: the setting Tailscale says is missing, as a button, never only as raw text. -->
            <BaseButton
              v-if="s.key === 'invitation' && s.status === 'current' && fixLink"
              size="sm"
              data-testid="private-access-fix"
              @click="openFix"
            >{{ HTTPS_FIX_LABEL }}</BaseButton>
            <div v-if="s.key === 'invitation' && said" class="space-y-1" data-testid="private-access-tailscale-said">
              <p class="text-gray-600 dark:text-gray-300">Tailscale said:</p>
              <pre class="whitespace-pre-wrap break-all rounded-md px-2 py-1.5 font-mono text-[11.5px] bg-gray-100 dark:bg-gray-750 text-gray-900 dark:text-gray-100">{{ said }}</pre>
            </div>

            <a
              v-if="s.key === 'install' && s.status === 'current'"
              :href="TAILSCALE_DOWNLOAD"
              target="_blank"
              rel="noopener noreferrer"
              class="inline-block font-medium underline text-action-primary-600 dark:text-action-primary-400"
            >Get Tailscale</a>

            <!-- ent#1548: while the host waits for HTTPS certificates on the person's network there is no link to ask for. -->
            <template v-if="s.key === 'invitation' && s.status === 'current' && !waitingForHttps">
              <div v-if="webLink(store.invitation)" class="space-y-1" data-testid="private-access-invitation">
                <a
                  :href="webLink(store.invitation)"
                  target="_blank"
                  rel="noopener noreferrer"
                  class="inline-block font-medium underline text-action-primary-600 dark:text-action-primary-400"
                >{{ own ? 'Open the Tailscale sign-in' : 'Open the invitation' }}</a>
                <p class="text-gray-600 dark:text-gray-300">{{ own ? 'It works for 30 minutes from now. It never leaves this instance.' : 'This link is shown only now. It is not kept anywhere.' }}</p>
              </div>
              <div v-else-if="record.invitation === 'ready'" class="space-y-1">
                <BaseButton
                  size="sm"
                  variant="secondary"
                  :loading="store.busy === 'invitation'"
                  loading-label="Opening…"
                  data-testid="private-access-show-invitation"
                  @click="store.readInvitation()"
                >{{ own ? 'Show my Tailscale sign-in link' : 'Show my invitation' }}</BaseButton>
                <p v-if="own" class="text-gray-600 dark:text-gray-300" data-testid="private-access-link-clock">The link works for 30 minutes from when it is shown.</p>
              </div>
              <p v-else-if="signingIn(record)" class="text-gray-600 dark:text-gray-300" data-testid="private-access-signin-in-progress">{{ SIGNING_IN_LOST }}</p>
              <div v-else class="space-y-1">
                <p v-if="!own" class="text-gray-600 dark:text-gray-300">The invitation was already shown. If you did not accept it, ask for a new one. The earlier link then stops working.</p>
                <BaseButton size="sm" variant="secondary" :loading="store.busy === 'ask'" loading-label="Asking…" data-testid="private-access-ask-again" @click="ask">
                  {{ own ? 'Ask for a new sign-in link' : 'Ask for a new invitation' }}
                </BaseButton>
              </div>
            </template>

            <a
              v-if="s.key === 'check' && s.status === 'current' && address"
              :href="address"
              target="_blank"
              rel="noopener noreferrer"
              class="block font-medium underline break-all text-action-primary-600 dark:text-action-primary-400"
              data-testid="private-access-tailnet-address"
            >{{ address }}</a>
            <BaseButton
              v-if="s.key === 'check' && s.status === 'current'"
              size="sm"
              variant="secondary"
              :loading="store.busy === 'check'"
              loading-label="Checking…"
              data-testid="private-access-check"
              @click="store.check()"
            >Check my connection</BaseButton>

            <BaseButton
              v-if="s.key === 'close' && ['current', 'todo'].includes(s.status) && pastAsking"
              size="sm"
              :disabled="!canClose(record)"
              :loading="store.busy === 'close'"
              loading-label="Closing…"
              :title="canClose(record) ? '' : 'Check your connection first'"
              data-testid="private-access-close"
              @click="store.close()"
            >Close the public door</BaseButton>
          </div>
        </li>
      </ol>
      <p
        v-if="keyWarning"
        class="rounded-md border px-3 py-2 font-medium border-status-warning-200 dark:border-status-warning-500/30 bg-status-warning-50 dark:bg-status-warning-500/16 text-status-warning-700 dark:text-status-warning-300"
        role="note"
        data-testid="private-access-key-expiry"
      >{{ keyWarning }}</p>
      <p v-if="failed" class="text-gray-600 dark:text-gray-300" data-testid="private-access-failed">{{ failed }}</p>
      <div v-if="canStayPublic(record)" class="space-y-1" data-testid="private-access-stay-public">
        <p class="text-gray-600 dark:text-gray-300">The public door is still open, so this instance works at its usual address. Going back stops joining your Tailscale network.</p>
        <BaseButton size="sm" variant="secondary" :loading="store.busy === 'stay-public'" loading-label="Going back…" data-testid="private-access-stay-public-button" @click="store.stayPublic()">
          Go back to the public address
        </BaseButton>
      </div>
      <p v-if="store.agentAccessOff && !isClosed(record)" class="text-gray-600 dark:text-gray-300" data-testid="private-access-agent-off">Agent access over MCP is off. Your own agent connects again once the instance is private.</p>

      <!-- trinity-enterprise#1421: the #1353 connect card, the one way to connect, offered by the closed door. -->
      <section v-if="isClosed(record)" class="space-y-1.5" data-testid="private-access-own-agent">
        <h3 class="font-semibold text-gray-900 dark:text-gray-100">{{ OWN_AGENT_TITLE }}</h3>
        <p class="text-gray-600 dark:text-gray-300">{{ OWN_AGENT_NOTE }}</p>
        <AssistantLocalMove connect-only />
      </section>

      <div v-if="isClosed(record) && reopenable" class="space-y-1">
        <p class="text-gray-600 dark:text-gray-300">Reopening lets anything on the internet reach this address again: chat connections, webhooks and public links start working. You can close it again later without a new invitation. Agent access over MCP turns off first.</p>
        <BaseButton size="sm" variant="secondary" :loading="store.busy === 'reopen'" loading-label="Reopening…" data-testid="private-access-reopen" @click="store.reopen()">
          Reopen to the internet
        </BaseButton>
      </div>
    </template>

    <!-- Read, and nothing to follow: say why and what to do, never an empty card (trinity-enterprise#1505). -->
    <p v-else class="text-gray-600 dark:text-gray-300" data-testid="private-access-unavailable">{{ unavailableWords(record) }}</p>

    <InlineError :message="store.error?.message || ''" @dismiss="store.error = null" />
  </div>
</template>

<script setup>
import { computed, onMounted } from 'vue'
import BaseBadge from '../base/BaseBadge.vue'
import BaseButton from '../base/BaseButton.vue'
import InlineError from '../InlineError.vue'
import AssistantLocalMove from '../assistant/AssistantLocalMove.vue'
import { OWN_AGENT_NOTE, OWN_AGENT_TITLE } from '../../utils/localMove'
import { usePrivateAccessStore } from '../../stores/privateAccess'
import { webLink } from '../../utils/webLink'
import { COSTS, HTTPS_FIX_LABEL, MARK, PREPARE_THEN, SIGNING_IN_LOST, TAILSCALE_DOWNLOAD, canClose, canStayPublic, failedWords, httpsFixLink, inUseWarning, isClosed, keyExpiryWarning, offerable, prepareSteps, ownTailnet, shown, signingIn, stillMoving, steps, switchState, tailnetAddress, tailscaleSaid, unavailableWords } from '../../utils/privateAccess'

const props = defineProps({
  // The assistant's card offers "Not now"; Settings offers reopen.
  declinable: { type: Boolean, default: false },
  reopenable: { type: Boolean, default: false },
})
const emit = defineEmits(['declined', 'asked'])

const store = usePrivateAccessStore()
const record = computed(() => store.record)
const lines = computed(() => steps(record.value))
const warning = computed(() => inUseWarning(store.inUse))
const failed = computed(() => failedWords(record.value))
const own = computed(() => ownTailnet(record.value))
const address = computed(() => tailnetAddress(record.value))
const said = computed(() => tailscaleSaid(record.value))
// trinity-enterprise#1548: what the person needs first (the gateway's one source), and the missing setting's link.
const prepare = computed(() => prepareSteps(record.value))
const fixLink = computed(() => httpsFixLink(record.value))
const waitingForHttps = computed(() => switchState(record.value) === 'needs_https')
function openFix() {
  window.open(fixLink.value, '_blank', 'noopener,noreferrer')
}
// trinity-enterprise#1537: ahead of the host's Tailscale key expiry, where the host reports it.
const keyWarning = computed(() => keyExpiryWarning(record.value))
const pastAsking = computed(() => !['not_asked', 'asked'].includes(record.value?.state))

const TONE = {
  done: 'text-status-success-700 dark:text-status-success-400',
  current: 'text-action-primary-600 dark:text-action-primary-400',
  waiting: 'text-action-primary-600 dark:text-action-primary-400',
  todo: 'text-gray-500 dark:text-gray-400',
}
const STATUS_WORDS = { done: 'done', current: 'your step now', waiting: 'in progress', todo: 'not yet' }

async function ask() {
  const out = await store.ask()
  if (out) emit('asked')
}

onMounted(async () => {
  if (!store.loaded) await store.load()
  if (stillMoving(store.record)) store.follow()
})
</script>
