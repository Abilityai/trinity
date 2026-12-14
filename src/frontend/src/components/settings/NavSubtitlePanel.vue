<!--
  Settings → General → Navbar subtitle (NAV-SUBTITLE-001).

  One short line of plain text under the "Trinity" name in the top bar, e.g.
  "with Acme". Opens pre-filled with the value in force (the auth store holds
  it from the start-up /api/auth/mode read), so there is no loading state of its
  own. Saves through the one validated route; the server re-checks everything
  the input enforces here (trim, 40-character cap, a single line).
-->
<template>
  <BaseCard>
    <h2 class="text-sm font-[550] text-gray-900 dark:text-gray-100">Navbar subtitle</h2>
    <p class="mt-0.5 text-[12.5px] text-gray-500 dark:text-gray-400">
      A short line shown under the Trinity name in the top bar, for example "with Acme".
      Leave it empty to show nothing, or the server default if one is set.
    </p>

    <div class="mt-3 flex flex-wrap items-start gap-2">
      <BaseInput
        v-model="draft"
        class="flex-1 min-w-[16rem]"
        :maxlength="MAX"
        :error="tooLong ? `At most ${MAX} characters — this is ${trimmed.length}. Shorten it, for example: with Acme` : ''"
        placeholder="with Acme"
        aria-label="Navbar subtitle"
        spellcheck="false"
        data-testid="nav-subtitle-input"
        @keyup.enter="save"
      />
      <BaseButton
        variant="primary"
        :loading="saving"
        loading-label="Saving…"
        :disabled="!canSave"
        data-testid="nav-subtitle-save"
        @click="save"
      >Save</BaseButton>
    </div>

    <div class="mt-1 flex items-center justify-between gap-3 text-[12.5px]">
      <span class="text-gray-500 dark:text-gray-400" aria-live="polite">
        <template v-if="savedNote">{{ savedNote }}</template>
      </span>
      <span class="tabular-nums text-gray-500 dark:text-gray-400" data-testid="nav-subtitle-count">{{ trimmed.length }}/{{ MAX }}</span>
    </div>

    <InlineError
      class="mt-2"
      :message="saveError"
      data-testid="nav-subtitle-error"
      @dismiss="saveError = ''"
    />
  </BaseCard>
</template>

<script setup>
import { computed, ref, watch } from 'vue'
import api from '../../api'
import { useAuthStore } from '../../stores/auth'
import BaseCard from '../base/BaseCard.vue'
import BaseInput from '../base/BaseInput.vue'
import BaseButton from '../base/BaseButton.vue'
import InlineError from '../InlineError.vue'

// Mirrors services/branding_service.NAV_SUBTITLE_MAX_CHARS; the server is the
// authority and names the rule in its 422 if the two ever disagree.
const MAX = 40

const authStore = useAuthStore()
const draft = ref(authStore.navSubtitle || '')
const saving = ref(false)
const saveError = ref('')
const savedNote = ref('')

// Follow the store until the admin starts editing (a late start-up read).
watch(() => authStore.navSubtitle, (v, old) => {
  if (draft.value === (old || '')) draft.value = v || ''
})

const trimmed = computed(() => (draft.value || '').trim())
const tooLong = computed(() => trimmed.value.length > MAX)
const canSave = computed(() => !saving.value && !tooLong.value && trimmed.value !== (authStore.navSubtitle || ''))

async function save() {
  if (!canSave.value) return
  saving.value = true
  saveError.value = ''
  savedNote.value = ''
  try {
    const { data } = await api.put('/api/settings/nav-subtitle', { value: trimmed.value })
    const value = data?.nav_subtitle || ''
    authStore.setNavSubtitle(value)
    draft.value = value
    savedNote.value = data?.source === 'env'
      ? 'Saved — the server default is shown.'
      : value ? 'Saved — shown in the top bar now.' : 'Saved — nothing is shown.'
  } catch (e) {
    const d = e?.response?.data?.detail
    saveError.value = (typeof d === 'string' && d) || 'Could not save the navbar subtitle. Try again.'
  } finally {
    saving.value = false
  }
}
</script>
