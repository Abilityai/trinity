<template>
  <!-- BRANDING-001: an anchor colour fills the page in both themes and the
       text on it takes the server-picked AA inks (`page` below); the sign-in
       panel stays a surface. Without one, the stock classes render unchanged. -->
  <div :class="page.root">
    <div class="max-w-md w-full space-y-8">
      <div>
        <!-- BRANDING-001: the instance's logo above its name, and its tagline;
             none of it renders on an unbranded instance. -->
        <div v-if="branding.logoLightUrl" class="flex justify-center" data-testid="login-brand-logo">
          <img :src="logoSrc('light')" :alt="`${branding.productName} logo`" class="h-12 w-auto max-w-[16rem] object-contain dark:hidden" />
          <img :src="logoSrc('dark')" :alt="`${branding.productName} logo`" class="h-12 w-auto max-w-[16rem] object-contain hidden dark:block" />
        </div>
        <h2 class="mt-6 text-center text-3xl font-extrabold" :class="page.title" data-testid="login-brand-name">
          {{ branding.productName }}
        </h2>
        <p v-if="branding.tagline" :class="[page.help, 'mt-1 text-center']" data-testid="login-tagline">
          {{ branding.tagline }}
        </p>
        <p class="mt-2 text-center text-sm" :class="page.subtitle">
          Sign in to manage your agents
        </p>
        <!-- trinity-enterprise#1312: a used setup link lands here. -->
        <p
          v-if="setupCompleteNotice"
          class="mt-4 rounded-lg px-3 py-2 text-center text-sm bg-status-info-100 text-status-info-700 dark:bg-status-info-500/15 dark:text-status-info-300"
          data-testid="login-setup-complete"
          role="status"
        >
          This instance is already set up. Sign in to continue.
        </p>
      </div>

      <!-- Loading State (detecting mode or authenticating) -->
      <!-- #1921: shaped like the sign-in form it becomes, so the card keeps one
           footprint while the auth mode is detected. `loadingMessage` stays — it
           is what distinguishes "working out how you sign in" from
           "authenticating", which a placeholder alone cannot say. -->
      <div v-if="isLoading" class="mt-8 space-y-4" aria-busy="true">
        <div class="h-10 w-full rounded animate-pulse motion-reduce:animate-none" :class="page.skeleton"></div>
        <div class="h-10 w-full rounded animate-pulse motion-reduce:animate-none" :class="page.skeleton"></div>
        <div class="h-10 w-1/2 mx-auto rounded animate-pulse motion-reduce:animate-none" :class="page.skeletonStrong"></div>
        <p class="text-center" :class="page.subtitle">{{ loadingMessage }}</p>
      </div>

      <!-- Two-Factor step (#5) — shown after the first factor when 2FA is required -->
      <div v-else-if="authStore.mfaChallenge" class="mt-8 space-y-6 bg-white dark:bg-gray-800 rounded-lg shadow-lg dark:shadow-gray-900 p-8">
        <!-- Recovery codes shown once after forced enrollment -->
        <div v-if="mfaRecoveryCodes.length" class="space-y-4">
          <h3 class="text-lg font-medium text-gray-900 dark:text-white">Save your recovery codes</h3>
          <p class="text-sm text-gray-600 dark:text-gray-400">
            Store these somewhere safe — each works once if you lose your authenticator. They won't be shown again.
          </p>
          <div class="grid grid-cols-2 gap-1 font-mono text-sm text-gray-800 dark:text-gray-200 p-3 rounded-lg bg-amber-50 dark:bg-amber-900/20 border border-amber-200 dark:border-amber-800">
            <code v-for="c in mfaRecoveryCodes" :key="c" class="select-all">{{ c }}</code>
          </div>
          <button @click="finishMfa"
            class="w-full py-3 px-4 rounded-lg text-white bg-blue-600 hover:bg-blue-700">Continue</button>
        </div>

        <!-- Forced enrollment: scan QR + confirm -->
        <div v-else-if="mfaMode === 'enroll'" class="space-y-4">
          <h3 class="text-lg font-medium text-gray-900 dark:text-white">Set up two-factor authentication</h3>
          <p class="text-sm text-gray-600 dark:text-gray-400">
            Your account requires 2FA. Scan this QR with an authenticator app, then enter the 6-digit code.
          </p>
          <template v-if="mfaEnroll">
            <QrCode :value="mfaEnroll.otpauth_uri" />
            <div class="text-xs text-gray-500 dark:text-gray-400">
              Can't scan? Enter this key manually:
              <code class="block mt-1 select-all font-mono text-sm text-gray-800 dark:text-gray-200 break-all">{{ mfaEnroll.secret }}</code>
            </div>
          </template>
          <p v-else class="text-sm text-gray-500 dark:text-gray-400">Preparing enrollment…</p>

          <form @submit.prevent="handleMfaEnrollConfirm" class="space-y-3">
            <input v-model="mfaCode" type="text" inputmode="numeric" maxlength="6" placeholder="000000"
              autocomplete="one-time-code"
              class="block w-full px-3 py-2 border border-gray-300 dark:border-gray-600 rounded-lg bg-white dark:bg-gray-700 text-gray-900 dark:text-gray-100 text-center text-2xl tracking-widest" />
            <button type="submit" :disabled="loginLoading || mfaCode.length < 6 || !mfaEnroll"
              class="w-full py-3 px-4 rounded-lg text-white bg-blue-600 hover:bg-blue-700 disabled:opacity-50">
              {{ loginLoading ? 'Verifying…' : 'Confirm & Sign In' }}
            </button>
          </form>
        </div>

        <!-- Verify (already enrolled) -->
        <div v-else class="space-y-4">
          <h3 class="text-lg font-medium text-gray-900 dark:text-white">Two-factor authentication</h3>
          <p class="text-sm text-gray-600 dark:text-gray-400">
            Enter the 6-digit code from your authenticator app, or a recovery code.
          </p>
          <form @submit.prevent="handleMfaVerify" class="space-y-3">
            <input v-model="mfaCode" type="text" inputmode="text" autocomplete="one-time-code"
              placeholder="000000"
              class="block w-full px-3 py-2 border border-gray-300 dark:border-gray-600 rounded-lg bg-white dark:bg-gray-700 text-gray-900 dark:text-gray-100 text-center text-2xl tracking-widest" />
            <button type="submit" :disabled="loginLoading || !mfaCode"
              class="w-full py-3 px-4 rounded-lg text-white bg-blue-600 hover:bg-blue-700 disabled:opacity-50">
              {{ loginLoading ? 'Verifying…' : 'Verify & Sign In' }}
            </button>
          </form>
        </div>

        <p v-if="authError" class="text-sm text-red-600 dark:text-red-400 text-center">{{ authError }}</p>
        <button v-if="!mfaRecoveryCodes.length" @click="handleMfaCancel"
          class="w-full text-sm text-gray-600 dark:text-gray-400 hover:text-gray-900 dark:hover:text-gray-200">
          ← Cancel
        </button>
      </div>

      <!-- Error State -->
      <div v-else-if="authError" class="bg-white dark:bg-gray-800 rounded-lg shadow-lg dark:shadow-gray-900 p-8">
        <div class="text-center">
          <div class="text-status-danger-500 text-5xl mb-4">⚠️</div>
          <h3 class="text-xl font-bold text-gray-900 dark:text-white mb-4">Access Denied</h3>
          <p class="text-gray-600 dark:text-gray-400 mb-6">{{ authError }}</p>
          <button
            @click="handleRetry"
            class="px-4 py-2 bg-blue-600 text-white rounded-lg hover:bg-blue-700 transition-colors"
          >
            Try Again
          </button>
        </div>
      </div>

      <!-- Login Forms -->
      <div v-else class="mt-8 space-y-6 bg-white dark:bg-gray-800 rounded-lg shadow-lg dark:shadow-gray-900 p-8" data-testid="login-panel">

        <!-- Sign-in options: email code, SSO, and the Admin Login entry.
             ent#849: the SSO policy can hide the email-code form alone; SSO
             buttons and Admin Login never depend on it. -->
        <div v-if="!showAdminLogin && (authStore.emailCodeLoginEnabled || ssoProviders.length)">
          <!-- Email Authentication -->
          <div v-if="authStore.emailCodeLoginEnabled">
            <!-- Step 1: Enter Email -->
            <div v-if="!codeSent">
              <!-- #3922: the Workspace's code page sent a platform account here. -->
              <p v-if="workspaceHandoff" data-testid="login-workspace-handoff" :class="[HELP_CLASS, 'mb-4']">This email has a Trinity account. Sign in here to open your Workspace.</p>
              <form @submit.prevent="handleRequestCode" class="space-y-4">
                <div>
                  <label for="email" class="block text-sm font-medium text-gray-700 dark:text-gray-300">
                    Email Address
                  </label>
                  <input
                    id="email"
                    v-model="emailInput"
                    type="email"
                    required
                    autocomplete="email"
                    class="mt-1 block w-full px-3 py-2 border border-gray-300 dark:border-gray-600 rounded-lg shadow-sm focus:outline-none focus:ring-blue-500 focus:border-blue-500 bg-white dark:bg-gray-700 text-gray-900 dark:text-gray-100 placeholder-gray-400 dark:placeholder-gray-500"
                    placeholder="you@example.com"
                  />
                </div>

                <button
                  type="submit"
                  :disabled="loginLoading || !emailInput || cooldownMs > 0"
                  class="w-full flex justify-center py-3 px-4 border border-transparent text-sm font-medium rounded-lg text-white bg-blue-600 hover:bg-blue-700 focus:outline-none focus:ring-2 focus:ring-offset-2 focus:ring-blue-500 dark:focus:ring-offset-gray-800 disabled:opacity-50 transition-colors"
                >
                  {{ loginLoading ? 'Sending code...' : 'Send Verification Code' }}
                </button>
                <InlineError :message="overBudgetMessage" />
                <p v-if="cooldownMs > 0" data-testid="login-code-cooldown" :class="HELP_CLASS">{{ cooldownText }}</p>
              </form>
            </div>

            <!-- Step 2: Enter Code -->
            <div v-else>
              <div class="mb-4">
                <!-- #3655: with no email provider no code is sent. Say so, and never
                     render the code itself. The backend log holds it only on a
                     development install that asked for that (`emailCodeInLog`);
                     anywhere else the page must not send people to look there. -->
                <div
                  v-if="authStore.emailDeliveryAvailable === false"
                  class="rounded-lg px-3 py-2 text-sm bg-status-warning-100 text-status-warning-700 dark:bg-status-warning-500/15 dark:text-status-warning-300"
                  data-testid="login-no-email-provider"
                  role="status"
                >
                  <p class="font-medium">No email provider is configured on this install, so no email was sent.</p>
                  <p v-if="authStore.emailCodeInLog" class="mt-1" data-testid="login-code-in-log">
                    If {{ emailInput }} may sign in here, its code was written to the backend
                    log. Read it with <code class="font-mono">docker compose logs backend</code>.
                  </p>
                  <p v-else class="mt-1" data-testid="login-code-nowhere">
                    The code for {{ emailInput }} was not delivered and is not stored anywhere
                    you can read, so it cannot be used to sign in.
                  </p>
                  <p class="mt-1">
                    An admin can sign in with Admin Login and a password, and add an email
                    provider under Settings → Integrations.
                  </p>
                  <BaseButton size="sm" variant="secondary" class="mt-2" @click="useAdminLogin">Admin Login</BaseButton>
                </div>
                <InlineError v-else-if="overBudgetMessage" :message="overBudgetMessage" />
                <p v-else class="text-sm text-gray-600 dark:text-gray-400">
                  📧 If <strong class="text-gray-900 dark:text-white">{{ emailInput }}</strong> is registered, a 6-digit code is on its way.
                </p>
                <p v-if="countdown > 0" class="text-xs text-gray-500 dark:text-gray-400 mt-1">
                  Code expires in {{ formatTime(countdown) }}
                </p>
              </div>

              <form @submit.prevent="handleVerifyCode" class="space-y-4">
                <div>
                  <label for="code" class="block text-sm font-medium text-gray-700 dark:text-gray-300">
                    Verification Code
                  </label>
                  <input
                    id="code"
                    v-model="codeInput"
                    type="text"
                    required
                    maxlength="6"
                    pattern="[0-9]{6}"
                    autocomplete="one-time-code"
                    class="mt-1 block w-full px-3 py-2 border border-gray-300 dark:border-gray-600 rounded-lg shadow-sm focus:outline-none focus:ring-blue-500 focus:border-blue-500 bg-white dark:bg-gray-700 text-gray-900 dark:text-gray-100 text-center text-2xl tracking-widest placeholder-gray-400 dark:placeholder-gray-500"
                    placeholder="000000"
                  />
                </div>

                <button
                  type="submit"
                  :disabled="loginLoading || codeInput.length !== 6"
                  class="w-full flex justify-center py-3 px-4 border border-transparent text-sm font-medium rounded-lg text-white bg-blue-600 hover:bg-blue-700 focus:outline-none focus:ring-2 focus:ring-offset-2 focus:ring-blue-500 dark:focus:ring-offset-gray-800 disabled:opacity-50 transition-colors"
                >
                  {{ loginLoading ? 'Verifying...' : 'Verify & Sign In' }}
                </button>

                <!-- #4603: ask again from here, under the same cooldown. -->
                <div class="space-y-1">
                  <BaseButton
                    type="button"
                    size="sm"
                    variant="secondary"
                    class="w-full"
                    data-testid="login-resend-code"
                    :disabled="loginLoading || cooldownMs > 0"
                    @click="handleRequestCode"
                  >Resend code</BaseButton>
                  <p v-if="cooldownMs > 0" data-testid="login-code-cooldown" :class="[HELP_CLASS, 'text-center']">{{ cooldownText }}</p>
                </div>

                <button
                  type="button"
                  @click="handleBackToEmail"
                  class="w-full text-sm text-gray-600 dark:text-gray-400 hover:text-gray-900 dark:hover:text-gray-200 transition-colors"
                >
                  ← Back to email
                </button>
              </form>
            </div>
          </div>

          <!-- #32 — Enterprise SSO (OIDC). Buttons appear only when the `sso`
               feature is entitled and at least one provider is enabled.
               Full-page nav to the backend login endpoint → IdP → callback. -->
          <div v-if="!codeSent && ssoProviders.length" class="space-y-2" :class="{ 'mt-6 pt-6 border-t border-gray-200 dark:border-gray-700': authStore.emailCodeLoginEnabled }">
            <p class="text-xs text-center text-gray-500 dark:text-gray-400">{{ authStore.emailCodeLoginEnabled ? 'Or sign in with' : 'Sign in with' }}</p>
            <a
              v-for="p in ssoProviders"
              :key="p.id"
              :href="`/api/enterprise/sso/login/${p.id}`"
              class="w-full flex justify-center py-2 px-4 border border-gray-300 dark:border-gray-600 rounded-lg text-sm text-gray-700 dark:text-gray-300 hover:bg-gray-50 dark:hover:bg-gray-700 transition-colors"
            >
              🔑 {{ p.name }}
            </a>
          </div>

          <!-- Admin Login Option — break-glass, available whatever the SSO policy says -->
          <div v-if="!codeSent" class="mt-6 pt-6 border-t border-gray-200 dark:border-gray-700">
            <button
              @click="showAdminLogin = true"
              class="w-full text-sm py-2 px-4 border border-gray-300 dark:border-gray-600 rounded-lg text-gray-700 dark:text-gray-300 hover:bg-gray-50 dark:hover:bg-gray-700 transition-colors"
            >
              🔐 Admin Login
            </button>
          </div>
        </div>

        <!-- Admin Login: Password Only (username is fixed as 'admin') -->
        <div v-else>
          <div class="mb-4 p-3 bg-gray-50 dark:bg-gray-900/50 border border-gray-200 dark:border-gray-700 rounded-lg">
            <p class="text-sm text-gray-600 dark:text-gray-400 flex items-center">
              <span class="mr-2">🔐</span>
              Admin Login
            </p>
          </div>

          <form @submit.prevent="handleAdminLogin" class="space-y-4">
            <div>
              <label for="adminIdentifier" class="block text-sm font-medium text-gray-700 dark:text-gray-300">Username or email</label>
              <input
                id="adminIdentifier"
                v-model="adminIdentifier"
                type="text"
                required
                autocomplete="username"
                class="mt-1 block w-full px-3 py-2 border border-gray-300 dark:border-gray-600 rounded-lg shadow-sm focus:outline-none focus:ring-blue-500 focus:border-blue-500 bg-white dark:bg-gray-700 text-gray-900 dark:text-gray-100 placeholder-gray-400 dark:placeholder-gray-500"
                placeholder="admin or you@company.com"
              />
            </div>

            <div>
              <label for="password" class="block text-sm font-medium text-gray-700 dark:text-gray-300">Password</label>
              <input
                id="password"
                v-model="password"
                type="password"
                required
                autocomplete="current-password"
                class="mt-1 block w-full px-3 py-2 border border-gray-300 dark:border-gray-600 rounded-lg shadow-sm focus:outline-none focus:ring-blue-500 focus:border-blue-500 bg-white dark:bg-gray-700 text-gray-900 dark:text-gray-100 placeholder-gray-400 dark:placeholder-gray-500"
                placeholder="Enter admin password"
              />
            </div>

            <button
              type="submit"
              :disabled="loginLoading || !password"
              class="w-full flex justify-center py-3 px-4 border border-transparent text-sm font-medium rounded-lg text-white bg-blue-600 hover:bg-blue-700 focus:outline-none focus:ring-2 focus:ring-offset-2 focus:ring-blue-500 dark:focus:ring-offset-gray-800 disabled:opacity-50 transition-colors"
            >
              {{ loginLoading ? 'Signing in...' : 'Sign In as Admin' }}
            </button>
          </form>

          <button
            v-if="authStore.emailCodeLoginEnabled || ssoProviders.length"
            @click="showAdminLogin = false"
            class="w-full mt-4 text-sm text-gray-600 dark:text-gray-400 hover:text-gray-900 dark:hover:text-gray-200 transition-colors"
          >
            {{ authStore.emailCodeLoginEnabled ? '← Back to email login' : '← Back to sign-in options' }}
          </button>
        </div>

        <!-- trinity-enterprise#837: sharing an agent no longer creates a sign-in
             here. A person an agent was shared with signs in to the Workspace
             with an emailed code, so name the way there. -->
        <p :class="[HELP_CLASS, 'text-center']">
          Was an agent shared with you?
          <a
            href="/workspace"
            data-testid="login-workspace-pointer"
            class="font-medium text-action-primary-600 dark:text-action-primary-400 hover:underline"
          >Sign in to the Workspace</a>
        </p>
      </div>

      <!-- BRANDING-001: the instance's help link and footer line, below every
           sign-in state so the card keeps one footprint. Absent when unset. -->
      <div v-if="branding.supportUrl || branding.footerText" class="space-y-1 text-center">
        <p v-if="branding.supportUrl" :class="page.help">
          <a
            :href="branding.supportUrl"
            target="_blank"
            rel="noopener noreferrer"
            data-testid="login-support"
            class="font-medium hover:underline"
            :class="page.link"
          >Get help</a>
        </p>
        <p v-if="branding.footerText" :class="page.help" data-testid="login-footer">{{ branding.footerText }}</p>
      </div>
    </div>
  </div>
</template>

<script setup>
import { ref, computed, onMounted, onUnmounted, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { useAuthStore } from '../stores/auth'
import { useBrandingStore } from '../stores/branding'
import { landingAfterSignIn } from '../utils/workspaceOnly'
import { HELP_CLASS } from '../components/base/fieldClasses'
import QrCode from '../components/QrCode.vue'
import BaseButton from '../components/base/BaseButton.vue'
import InlineError from '../components/InlineError.vue'
import {
  codeRequestWaitMs, formatWait, recordCodeRequest, recordOverBudget,
} from '../utils/loginCodeCooldown'

const router = useRouter()
const route = useRoute()
const authStore = useAuthStore()
const branding = useBrandingStore()  // BRANDING-001

// BRANDING-001 — what sits on the page background. STOCK is the page as it
// was; ANCHOR applies only with an anchor colour, using the two inks the server
// picked for AA (4.5:1) on it, so it holds in both themes.
const STOCK_PAGE = {
  root: 'min-h-screen flex items-center justify-center bg-gray-50 dark:bg-gray-900',
  title: 'text-gray-900 dark:text-white',
  subtitle: 'text-gray-600 dark:text-gray-400',
  help: HELP_CLASS,
  link: 'text-action-primary-600 dark:text-action-primary-400',
  skeleton: 'bg-gray-100 dark:bg-gray-800/60',
  skeletonStrong: 'bg-gray-200 dark:bg-gray-800',
}
const ANCHOR_PAGE = {
  root: 'min-h-screen flex items-center justify-center bg-anchor',
  title: 'text-anchor-ink',
  subtitle: 'text-anchor-ink-muted',
  help: 'text-xs text-anchor-ink-muted',
  link: 'text-anchor-ink underline-offset-2',
  skeleton: 'bg-anchor-ink/10',
  skeletonStrong: 'bg-anchor-ink/15',
}
const page = computed(() => (branding.anchored ? ANCHOR_PAGE : STOCK_PAGE))
// The logo follows the ground it sits on: on an anchor with light ink, the one
// made for dark backgrounds, in both themes.
function logoSrc(theme) {
  const ground = branding.anchored ? (branding.anchorInkIsLight ? 'dark' : 'light') : theme
  return ground === 'dark' ? (branding.logoDarkUrl || branding.logoLightUrl) : branding.logoLightUrl
}

// #3406 — back to the page that sent the person here (a shared canvas's own
// "Sign in" carries `?redirect=`), or the dashboard. SSO still lands on the
// dashboard: the round trip through the identity provider drops the query.
// trinity-enterprise#837 — a Workspace-only member lands in the Workspace; the
// role comes from the profile every login path fetches before resolving.
const afterLogin = () => router.push(landingAfterSignIn(route.query.redirect, authStore.user?.role))

// Local state for admin login form. #82 Phase 1: the admin may sign in with the
// email they registered at setup (or in Settings) instead of the fixed 'admin'.
const adminIdentifier = ref('admin')
const password = ref('')
const loginLoading = ref(false)
const loadingMessage = ref('Checking authentication...')

// Email authentication state
// #3922: the Workspace's code page hands a platform account over with its
// address in `?email=`, the only producer of that query.
const setupCompleteNotice = route.query.notice === 'setup-complete'
const handoffEmail = typeof route.query.email === 'string' ? route.query.email.trim() : ''
const workspaceHandoff = !!handoffEmail
const emailInput = ref(handoffEmail)
const codeInput = ref('')
const codeSent = ref(false)
const countdown = ref(0)
const countdownInterval = ref(null)

// #4603: the page's own request clock. `now` ticks once a second so the
// remaining wait re-renders; the wait itself is derived from stored request
// times, so going back to the email step or reloading does not reset it.
const now = ref(Date.now())
const nowTimer = setInterval(() => { now.value = Date.now() }, 1000)
const overBudgetMessage = ref('')
const requestsLogged = ref(0)            // storage is not reactive: bumped on each write
const cooldownMs = computed(() => {
  void requestsLogged.value
  return codeRequestWaitMs(emailInput.value, now.value)
})
const cooldownText = computed(() =>
  'Trinity sends at most 3 codes per 10 minutes to one address, shared with ' +
  'Telegram, Slack, WhatsApp and MCP sign-in. You can ask again in ' +
  `${formatWait(cooldownMs.value)}.`
)
watch(emailInput, () => { overBudgetMessage.value = '' })

// UI state for switching between login methods
const showAdminLogin = ref(false)

// Two-factor step state (#5)
const mfaCode = ref('')
const mfaEnroll = ref(null)            // provisioning payload during forced enrollment
const mfaRecoveryCodes = ref([])
const ssoProviders = ref([])           // #32 — enabled SSO IdPs (login buttons)
// ent#849: the layout depends on the SSO buttons too, so hold the loading state
// until they are known. Otherwise an SSO-only org sees the admin form flash first.
const ssoLoaded = ref(false)
const mfaMode = computed(() =>
  authStore.mfaChallenge?.enrollmentRequired ? 'enroll' : 'verify'
)

// When a forced-enrollment challenge appears, fetch the provisioning QR.
watch(() => authStore.mfaChallenge, async (ch) => {
  mfaCode.value = ''
  mfaEnroll.value = null
  if (ch && ch.enrollmentRequired) {
    mfaEnroll.value = await authStore.startMfaEnrollment()
  }
}, { immediate: true })

// Computed
const isLoading = computed(() => {
  // Still detecting mode
  if (!authStore.modeDetected) return true
  // Auth store is loading
  if (authStore.isLoading) return true
  // SSO buttons not fetched yet (ent#849)
  if (!ssoLoaded.value) return true
  return false
})

const authError = computed(() => {
  return authStore.authError
})

// Format countdown time (MM:SS)
const formatTime = (seconds) => {
  const mins = Math.floor(seconds / 60)
  const secs = seconds % 60
  return `${mins}:${secs.toString().padStart(2, '0')}`
}

// Start countdown timer
const startCountdown = (seconds) => {
  countdown.value = seconds
  if (countdownInterval.value) {
    clearInterval(countdownInterval.value)
  }
  countdownInterval.value = setInterval(() => {
    countdown.value--
    if (countdown.value <= 0) {
      clearInterval(countdownInterval.value)
      countdownInterval.value = null
    }
  }, 1000)
}

// Cleanup countdown on unmount
onUnmounted(() => {
  clearInterval(nowTimer)
  if (countdownInterval.value) {
    clearInterval(countdownInterval.value)
  }
})

// Email authentication handlers
const handleRequestCode = async () => {
  now.value = Date.now()
  if (cooldownMs.value > 0) return       // #4603: Enter must not bypass the held button
  loginLoading.value = true
  authStore.clearError()

  const email = emailInput.value
  const result = await authStore.requestEmailCode(email)
  now.value = Date.now()
  if (result.success) {
    recordCodeRequest(email, now.value)
    requestsLogged.value++
    overBudgetMessage.value = ''
    codeSent.value = true
    codeInput.value = ''
    startCountdown(result.expiresInSeconds || 600)
  } else if (result.overBudget) {
    recordOverBudget(email, now.value)
    requestsLogged.value++
    overBudgetMessage.value = result.error
  }

  loginLoading.value = false
}

const handleVerifyCode = async () => {
  loginLoading.value = true
  authStore.clearError()

  const success = await authStore.verifyEmailCode(emailInput.value, codeInput.value)
  if (success) {
    afterLogin()
  }

  loginLoading.value = false
}

const handleBackToEmail = () => {
  codeSent.value = false
  codeInput.value = ''
  if (countdownInterval.value) {
    clearInterval(countdownInterval.value)
    countdownInterval.value = null
  }
  countdown.value = 0
}

// #3655: from the no-email-provider notice straight to the password form.
const useAdminLogin = () => {
  handleBackToEmail()
  showAdminLogin.value = true
}

// Initialize on mount
onMounted(async () => {
  // Wait for mode detection (happens in initializeAuth)
  if (!authStore.modeDetected) {
    await authStore.detectAuthMode()
  }

  // If already authenticated, go on (to the redirect, else the dashboard)
  if (authStore.isAuthenticated) {
    afterLogin()
    return
  }

  // #32 — handle an SSO (OIDC) callback redirect: the backend lands us back at
  // /login with the result in the URL fragment. Consume it, then strip it from
  // the address bar so a refresh/back can't replay it.
  if (window.location.hash.includes('sso=')) {
    const params = new URLSearchParams(window.location.hash.slice(1))
    history.replaceState(null, '', window.location.pathname + window.location.search)
    const res = await authStore.completeSsoLogin(params)
    if (res.ok && !res.mfa) {
      router.push(landingAfterSignIn(undefined, authStore.user?.role))
      return
    }
    // mfa → the existing 2FA challenge UI takes over; error → authError shows.
  }

  // #4157: the Workspace's code page already took this person's correct code
  // and handed over a one-time token in memory. Redeem it at the platform door
  // instead of asking for a second code. 2FA → the challenge step below; any
  // failure (reload, expiry) → the ordinary code form, already filled in.
  if (workspaceHandoff && authStore.workspaceHandoff) {
    loadingMessage.value = 'Signing you in...'
    if (await authStore.redeemWorkspaceHandoff(handoffEmail)) {
      afterLogin()
      return
    }
  }

  // Populate SSO login buttons (no-op / empty in OSS-only builds).
  ssoProviders.value = await authStore.fetchSsoProviders()
  ssoLoaded.value = true
})

// Handle admin login (username 'admin' OR the admin's registered email — #82 Phase 1)
const handleAdminLogin = async () => {
  loginLoading.value = true
  authStore.clearError()

  const identifier = (adminIdentifier.value || 'admin').trim()
  const success = await authStore.loginWithCredentials(identifier, password.value)
  if (success) {
    afterLogin()
  }

  loginLoading.value = false
}

// --- Two-factor handlers (#5) ---
const handleMfaVerify = async () => {
  loginLoading.value = true
  authStore.clearError()
  const ok = await authStore.verifyMfaCode(mfaCode.value.trim())
  loginLoading.value = false
  if (ok) afterLogin()
}

const handleMfaEnrollConfirm = async () => {
  loginLoading.value = true
  authStore.clearError()
  const { ok, recoveryCodes } = await authStore.confirmMfaEnrollment(mfaCode.value.trim())
  loginLoading.value = false
  if (ok) {
    // Already authenticated (token minted); show the codes, then continue.
    mfaRecoveryCodes.value = recoveryCodes || []
    if (!mfaRecoveryCodes.value.length) afterLogin()
  }
}

const finishMfa = () => {
  mfaRecoveryCodes.value = []
  afterLogin()
}

const handleMfaCancel = () => {
  authStore.cancelMfa()
  authStore.clearError()
  mfaCode.value = ''
  mfaEnroll.value = null
  mfaRecoveryCodes.value = []
  password.value = ''
  handleBackToEmail()
}

// Handle retry after error
const handleRetry = () => {
  authStore.clearError()
  codeSent.value = false
  codeInput.value = ''
  emailInput.value = ''
  password.value = ''
  showAdminLogin.value = false
  handleBackToEmail()
}
</script>
