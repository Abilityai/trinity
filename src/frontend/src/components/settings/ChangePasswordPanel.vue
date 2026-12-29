<template>
  <!--
    #3825 — change the signed-in account's password. Rendered by Settings only
    for an account that has one (`/api/users/me` → has_password): email-only
    accounts sign in with a code and have nothing to change here.
    #1930: with `first`, the same panel sets a FIRST password for an account
    that has none (set up without one). There is no current password to give;
    the server asks for an email-code session at most 10 minutes old instead.
  -->
  <BaseCard data-testid="change-password-panel">
    <h2 class="text-lg font-medium text-gray-900 dark:text-white">{{ first ? 'Set a password' : 'Password' }}</h2>
    <p v-if="first" class="mt-1 text-sm text-gray-500 dark:text-gray-400" data-testid="first-password-intro">
      You sign in with a code from your email. Set a password to sign in with it too — within 10 minutes of signing in with a code.
    </p>
    <p v-else class="mt-1 text-sm text-gray-500 dark:text-gray-400">
      Change the password you sign in with. Every other signed-in session is signed out; this one stays.
    </p>

    <form class="mt-4 max-w-md space-y-3" @submit.prevent="submit">
      <BaseInput
        v-if="!first"
        v-model="current"
        type="password"
        label="Current password"
        autocomplete="current-password"
        :error="fieldErrors.current"
        :disabled="saving"
        data-testid="current-password"
      />
      <BaseInput
        v-model="next"
        type="password"
        label="New password"
        autocomplete="new-password"
        help="At least 12 characters, with an uppercase and a lowercase letter, a digit and a symbol."
        :error="fieldErrors.next"
        :disabled="saving"
        data-testid="new-password"
      />
      <BaseInput
        v-model="confirm"
        type="password"
        label="Confirm new password"
        autocomplete="new-password"
        :error="fieldErrors.confirm"
        :disabled="saving"
        data-testid="confirm-password"
      />

      <label v-if="!first" class="flex items-start gap-2 text-sm text-gray-700 dark:text-gray-300">
        <input
          v-model="revokeKeys"
          type="checkbox"
          :disabled="saving"
          class="mt-0.5 h-4 w-4 text-action-primary-600 focus:ring-action-primary-500 border-gray-300 dark:border-gray-600 rounded"
          data-testid="revoke-api-keys"
        />
        <span>
          {{ revokeLabel }}
          <span class="block text-gray-500 dark:text-gray-400">
            Keys are not signed out by a password change. Your agents' own keys are not affected.
          </span>
        </span>
      </label>

      <InlineError :message="formError" />

      <div class="flex items-center gap-3">
        <BaseButton
          type="submit"
          :disabled="!canSubmit"
          :loading="saving"
          :loading-label="first ? 'Setting…' : 'Changing…'"
          data-testid="change-password-submit"
        >
          {{ first ? 'Set password' : 'Change password' }}
        </BaseButton>
        <span v-if="done" class="text-sm text-status-success-700 dark:text-status-success-400" data-testid="change-password-done">
          {{ first ? 'Password set.' : 'Password changed.' }}
        </span>
      </div>

      <p
        v-if="done && done.api_keys_revoked"
        class="text-sm text-gray-600 dark:text-gray-300"
        data-testid="api-keys-revoked"
      >
        Revoked {{ done.api_keys_revoked }} API {{ done.api_keys_revoked === 1 ? 'key' : 'keys' }} you created.
      </p>
      <p
        v-if="done && done.api_keys_active"
        class="text-sm text-status-warning-700 dark:text-status-warning-400"
        data-testid="api-keys-active"
      >
        {{ done.api_keys_active }} API {{ done.api_keys_active === 1 ? 'key' : 'keys' }} you created still
        {{ done.api_keys_active === 1 ? 'works' : 'work' }} — a password change does not sign keys out. Review them in
        <router-link to="/settings?tab=mcp-keys" class="underline">Settings → MCP Keys</router-link>.
      </p>
      <p
        v-if="done && done.apps_disconnected"
        class="text-sm text-gray-600 dark:text-gray-300"
        data-testid="apps-disconnected"
      >
        Disconnected {{ done.apps_disconnected }} app {{ done.apps_disconnected === 1 ? 'connection' : 'connections' }}.
      </p>
      <p
        v-if="done && done.apps_disconnected === null"
        class="text-sm text-status-warning-700 dark:text-status-warning-400"
        data-testid="apps-not-disconnected"
      >
        Your app connections could not be ended. Ask your administrator to disconnect them.
      </p>
      <p
        v-if="done && done.apps_connected"
        class="text-sm text-status-warning-700 dark:text-status-warning-400"
        data-testid="apps-connected"
      >
        {{ done.apps_connected }} app {{ done.apps_connected === 1 ? 'connection still works' : 'connections still work' }}. To disconnect, remove Trinity in the app or ask your administrator.
      </p>
      <p
        v-if="done && !done.other_sessions_signed_out"
        class="text-sm text-status-warning-700 dark:text-status-warning-400"
        data-testid="sessions-not-signed-out"
      >
        Your other sessions are still signed in: the session store was unavailable, so the sign-out was not recorded. Once it is back, change the password again to sign them out.
      </p>
      <p
        v-if="done && done.admin_env_stale"
        class="text-sm text-gray-600 dark:text-gray-300"
        data-testid="env-stale"
      >
        <code class="px-1 py-0.5 bg-gray-100 dark:bg-gray-700 rounded text-xs">ADMIN_PASSWORD</code>
        in <code class="px-1 py-0.5 bg-gray-100 dark:bg-gray-700 rounded text-xs">.env</code> still holds the old
        password. A restart keeps your new one, but update the file so the MCP server's password sign-in and scripts
        that read it keep working.
      </p>
    </form>
  </BaseCard>
</template>

<script setup>
import { computed, reactive, ref } from 'vue'
import BaseButton from '../base/BaseButton.vue'
import BaseCard from '../base/BaseCard.vue'
import BaseInput from '../base/BaseInput.vue'
import InlineError from '../InlineError.vue'
import { useAuthStore } from '../../stores/auth'
import { useEnterpriseStore } from '../../stores/enterprise'

const MIN_LENGTH = 12

const props = defineProps({
  // #1930: set a first password on an account that has none.
  first: { type: Boolean, default: false },
})

const auth = useAuthStore()
const enterprise = useEnterpriseStore()
const current = ref('')
const next = ref('')
const confirm = ref('')
const revokeKeys = ref(false)
const saving = ref(false)
const formError = ref('')
const serverErrors = reactive({ current: '', next: '' })
// The last successful change's response; null until one lands.
const done = ref(null)

// The same choice ends the person's sign-ins from apps, where there can be any
// (trinity-enterprise#1753).
const revokeLabel = computed(() => enterprise.isEntitled('mcp_sign_in')
  ? 'Also revoke the MCP API keys I created and disconnect the apps I signed in to.'
  : 'Also revoke the MCP API keys I created.')

const fieldErrors = computed(() => ({
  current: serverErrors.current,
  next: serverErrors.next
    || (next.value && next.value.length < MIN_LENGTH
      ? `Use at least ${MIN_LENGTH} characters (currently ${next.value.length}).`
      : ''),
  confirm: confirm.value && confirm.value !== next.value ? "Doesn't match the new password." : '',
}))

const canSubmit = computed(() =>
  !saving.value
  && (props.first || current.value !== '')
  && next.value.length >= MIN_LENGTH
  && confirm.value === next.value,
)

const MESSAGES = {
  invalid_current_password: 'The current password is wrong.',
  too_many_attempts: 'Too many wrong current passwords. Wait 15 minutes, then try again.',
  password_unchanged: 'The new password is the same as the current one. Choose a different one.',
  no_password: 'This account signs in with an emailed code and has no password to change.',
  password_exists: 'This account already has a password. Reload the page to change it.',
  session_not_fresh: 'Sign out, sign in again with a code from your email, then set the password within 10 minutes.',
}

async function submit() {
  if (!canSubmit.value) return
  saving.value = true
  formError.value = ''
  serverErrors.current = ''
  serverErrors.next = ''
  done.value = null
  try {
    done.value = props.first
      ? await auth.setFirstPassword(next.value)
      : await auth.changePassword(current.value, next.value, revokeKeys.value)
    current.value = ''
    next.value = ''
    confirm.value = ''
  } catch (e) {
    const detail = e?.response?.data?.detail
    const code = detail?.code
    if (code === 'invalid_current_password') {
      serverErrors.current = MESSAGES[code]
    } else if (code === 'weak_password' || code === 'password_unchanged') {
      serverErrors.next = code === 'weak_password'
        ? (detail.errors || []).join(' ')
        : MESSAGES[code]
    } else {
      formError.value = MESSAGES[code] || detail?.message || "The password couldn't be changed. Try again."
    }
  } finally {
    saving.value = false
  }
}
</script>
