<!--
  Settings → General → Branding (BRANDING-001).

  The instance's product name, short name, sign-in tagline, help link, footer
  line, accent and anchor colours, logos and favicon. Opens pre-filled from
  GET /api/settings/branding; saving applies to the whole app at once (the
  branding store re-applies the effective values), so the page itself is the
  preview. The server re-checks everything validated here and names the rule
  in its 422; a value inherited from the deployment's branding directory is
  named under its field.
-->
<template>
  <BaseCard>
    <h2 class="text-sm font-[550] text-gray-900 dark:text-gray-100">Branding</h2>
    <p class="mt-0.5 text-[12.5px] text-gray-600 dark:text-gray-400">
      Your organisation's name, logo, favicon and colours, shown in the top bar, the sign-in page,
      the Workspace, browser tabs and sign-in emails. Leave a field empty to use the default.
    </p>

    <div v-if="view.state === 'loading'" class="mt-4" aria-busy="true">
      <span class="sr-only">Loading branding settings…</span>
      <SkeletonLoader :count="6" height="2.25rem" gap="0.75rem" />
    </div>

    <LoadFailed
      v-else-if="view.state === 'failed'"
      class="mt-4"
      dense
      title="Couldn't load the branding settings"
      message="The settings could not be read. Check your connection and retry."
      :retrying="store.adminLoading"
      @retry="load"
    />

    <template v-else>
      <p
        v-if="store.admin?.branding_dir_configured"
        class="mt-3 rounded-md bg-status-info-100 px-3 py-2 text-[12.5px] text-status-info-700 dark:bg-status-info-500/16 dark:text-status-info-300"
      >
        This deployment also sets branding from files. A value saved here wins over the file for that field.
      </p>

      <div class="mt-4 grid gap-3 sm:grid-cols-2">
        <div v-for="f in FIELDS" :key="f.key" :data-testid="`branding-${f.key}`" :class="f.wide ? 'sm:col-span-2' : ''">
          <div class="flex items-end gap-2">
            <BaseInput
              v-model="draft[f.key]"
              class="flex-1 min-w-0"
              :label="f.label"
              :help="helpFor(f)"
              :error="errors[f.key]"
              :maxlength="limit(f.key) || undefined"
              :placeholder="f.placeholder"
              spellcheck="false"
            />
            <span
              v-if="f.key === 'accent_color'"
              class="mb-[1.6rem] h-9 w-9 flex-none rounded-md border border-gray-300 dark:border-gray-700"
              :class="accentValid ? '' : 'bg-action-primary-600'"
              :style="accentValid ? { backgroundColor: draft.accent_color.trim() } : null"
              aria-hidden="true"
              data-testid="branding-accent-swatch"
            />
            <!-- The anchor swatch is a small sample of the bar: the colour with
                 the ink that will sit on it. Empty = the stock bar. -->
            <span
              v-if="f.key === 'anchor_color'"
              class="mb-[1.6rem] flex h-9 w-9 flex-none items-center justify-center rounded-md border border-gray-300 text-[13px] font-[650] dark:border-gray-700"
              :class="anchorPreview ? '' : 'bg-white text-gray-900 dark:bg-gray-800 dark:text-gray-100'"
              :style="anchorPreview ? { backgroundColor: `rgb(${anchorPreview.bg})`, color: `rgb(${anchorPreview.ink})` } : null"
              aria-hidden="true"
              data-testid="branding-anchor-swatch"
            >Aa</span>
          </div>
        </div>
      </div>

      <p v-if="anchorPreview" class="mt-2 text-[12.5px] text-gray-600 dark:text-gray-400" data-testid="branding-anchor-preview">
        On the anchor colour, text is {{ anchorPreview.inkIsLight ? 'white text' : 'dark text' }} at
        <span class="tabular-nums">{{ anchorPreview.contrast.toFixed(1) }}:1</span>
        (AA needs 4.5:1), picked automatically for both themes.
      </p>

      <p v-if="closestStep" class="mt-2 text-[12.5px] text-gray-600 dark:text-gray-400">
        The accent is applied as a palette that keeps every text and button at the default contrast,
        so buttons may look a shade darker or lighter than the swatch (your colour sits nearest step {{ closestStep }}).
      </p>

      <div class="mt-3 flex items-center gap-3">
        <BaseButton
          variant="primary"
          :loading="saving"
          loading-label="Saving…"
          :disabled="!canSave"
          data-testid="branding-save"
          @click="save"
        >Save branding</BaseButton>
        <span class="text-[12.5px] text-gray-600 dark:text-gray-400" aria-live="polite">{{ savedNote }}</span>
      </div>
      <InlineError class="mt-2" :message="saveError" data-testid="branding-save-error" @dismiss="saveError = ''" />

      <h3 class="mt-6 text-sm font-[550] text-gray-900 dark:text-gray-100">Logos and favicon</h3>
      <p class="mt-0.5 text-[12.5px] text-gray-600 dark:text-gray-400">
        PNG, WebP, JPEG or SVG (ICO also for the favicon), at most 512 KiB and 4096 px a side. SVG files must be
        plain drawings: files with scripts, links, embedded images or styles are refused.
      </p>
      <div class="mt-3 space-y-2">
        <div
          v-for="slot in SLOTS"
          :key="slot.key"
          class="flex flex-wrap items-center gap-3 rounded-lg border border-gray-200 p-3 dark:border-gray-750"
          :data-testid="`branding-asset-${slot.key}`"
        >
          <div
            class="flex h-12 w-28 flex-none items-center justify-center rounded-md border border-gray-200 dark:border-gray-750"
            :class="slot.ground"
          >
            <img v-if="assetUrl(slot.key)" :src="assetUrl(slot.key)" :alt="`${slot.label} preview`" class="max-h-10 max-w-[6.5rem] object-contain" />
            <span v-else class="text-[12.5px] text-gray-600">Default</span>
          </div>
          <div class="min-w-0 flex-1">
            <p class="text-sm font-[550] text-gray-900 dark:text-gray-100">{{ slot.label }}</p>
            <p class="text-[12.5px] text-gray-600 dark:text-gray-400">{{ assetSource(slot.key) }}</p>
          </div>
          <input
            :ref="(el) => (inputs[slot.key] = el)"
            type="file"
            class="sr-only"
            :accept="slot.accept"
            :aria-label="`Upload ${slot.label}`"
            @change="(e) => upload(slot.key, e)"
          />
          <BaseButton
            variant="secondary"
            size="sm"
            :loading="busySlot === slot.key"
            loading-label="Uploading…"
            :disabled="Boolean(busySlot)"
            @click="inputs[slot.key]?.click()"
          >Upload…</BaseButton>
          <BaseButton
            v-if="store.admin?.assets?.[slot.key]?.source === 'setting'"
            variant="ghost"
            size="sm"
            :disabled="Boolean(busySlot)"
            data-testid="branding-remove"
            @click="remove(slot.key)"
          >Remove</BaseButton>
        </div>
      </div>
      <InlineError class="mt-2" :message="assetError" data-testid="branding-asset-error" @dismiss="assetError = ''" />
    </template>
  </BaseCard>
</template>

<script setup>
import { computed, onMounted, reactive, ref } from 'vue'
import { useBrandingStore } from '../../stores/branding'
import { anchorPreview as previewAnchor } from '../../utils/brandTheme'
import { viewState } from '../../utils/loadingState'
import BaseCard from '../base/BaseCard.vue'
import BaseInput from '../base/BaseInput.vue'
import BaseButton from '../base/BaseButton.vue'
import InlineError from '../InlineError.vue'
import LoadFailed from '../LoadFailed.vue'
import SkeletonLoader from '../SkeletonLoader.vue'

const FIELDS = [
  { key: 'product_name', label: 'Product name', placeholder: 'Trinity', help: 'Replaces "Trinity" in the top bar, sign-in page, Workspace and emails.' },
  { key: 'short_name', label: 'Short name', placeholder: 'Same as the product name', help: 'Used in browser tab titles.' },
  { key: 'tagline', label: 'Sign-in tagline', placeholder: 'None', help: 'A line under the name on the sign-in page.', wide: true },
  { key: 'support_url', label: 'Help link', placeholder: 'https://help.example.com', help: 'A "Get help" link on the sign-in page. Must start with https://.' },
  { key: 'footer_text', label: 'Sign-in footer', placeholder: 'None', help: 'A short line at the foot of the sign-in page.' },
  { key: 'accent_color', label: 'Accent colour', placeholder: '#rrggbb', help: 'Buttons, links and focus rings, in both themes. Six hex digits after "#".' },
  { key: 'anchor_color', label: 'Anchor colour', placeholder: '#rrggbb', help: "The top bar, the sign-in page background and the Dashboard's department headers, in both themes. Text on it is picked for contrast." },
]
const SLOTS = [
  { key: 'logo_light', label: 'Logo for light backgrounds', accept: 'image/png,image/webp,image/jpeg,image/svg+xml', ground: 'bg-white' },
  { key: 'logo_dark', label: 'Logo for dark backgrounds', accept: 'image/png,image/webp,image/jpeg,image/svg+xml', ground: 'bg-gray-900' },
  { key: 'favicon', label: 'Favicon', accept: 'image/png,image/webp,image/jpeg,image/svg+xml,image/x-icon,.ico', ground: 'bg-gray-100 dark:bg-gray-800' },
]
const HEX = /^#[0-9a-fA-F]{6}$/
const HTTPS = /^https:\/\/[^\s/@?#]+(?:[/?#]\S*)?$/
const DEFAULT_ASSET_BYTES = 512 * 1024

const store = useBrandingStore()
const draft = reactive(Object.fromEntries(FIELDS.map((f) => [f.key, ''])))
const saving = ref(false)
const saveError = ref('')
const savedNote = ref('')
const assetError = ref('')
const busySlot = ref('')
const inputs = reactive({})

const view = computed(() => viewState({ hasLoaded: store.adminHasLoaded, error: store.adminError }))
const limit = (key) => store.admin?.limits?.[key] || 0
const trimmed = (key) => (draft[key] || '').trim()

function fill() {
  const values = store.admin?.values || {}
  for (const f of FIELDS) draft[f.key] = values[f.key] || ''
}

async function load() {
  try {
    await store.fetchAdmin()
    fill()
  } catch {
    // LoadFailed renders from store.adminError
  }
}
onMounted(load)

const accentValid = computed(() => HEX.test(trimmed('accent_color')))
const anchorValid = computed(() => HEX.test(trimmed('anchor_color')))
const anchorPreview = computed(() => (anchorValid.value ? previewAnchor(trimmed('anchor_color')) : null))
const closestStep = computed(() => store.admin?.effective?.accent_closest_step || '')

const errors = computed(() => {
  const out = {}
  for (const f of FIELDS) {
    const v = trimmed(f.key)
    const cap = limit(f.key)
    if (cap && v.length > cap) out[f.key] = `At most ${cap} characters; this is ${v.length}. Shorten it.`
  }
  const url = trimmed('support_url')
  if (url && !HTTPS.test(url)) out.support_url = 'Use an absolute https:// address, for example https://help.example.com'
  const accent = trimmed('accent_color')
  if (accent && !accentValid.value) out.accent_color = 'Use six hex digits after "#" (the #rrggbb form), or leave it empty for the default.'
  const anchor = trimmed('anchor_color')
  if (anchor && !anchorValid.value) out.anchor_color = 'Use six hex digits after "#" (the #rrggbb form), for example #002449, or leave it empty for the default bar.'
  return out
})

const dirty = computed(() => FIELDS.some((f) => trimmed(f.key) !== (store.admin?.values?.[f.key] || '')))
const canSave = computed(() => !saving.value && dirty.value && Object.keys(errors.value).length === 0)

function helpFor(f) {
  const source = store.admin?.sources?.[f.key]
  const inherited = store.admin?.effective?.[f.key]
  if (!trimmed(f.key) && source === 'file' && inherited) {
    return `${f.help} Not set here: using "${inherited}" from the deployment's branding files.`
  }
  return f.help
}

function assetUrl(slot) {
  return store.admin?.assets?.[slot]?.url || null
}

function assetSource(slot) {
  const src = store.admin?.assets?.[slot]?.source
  if (src === 'setting') return 'Uploaded here.'
  if (src === 'file') return "From the deployment's branding files."
  if (slot === 'logo_dark' && assetUrl('logo_light')) return 'Not set: the light-background logo is used.'
  return slot === 'favicon' ? 'Not set: the default icon is used.' : 'Not set: the default mark is used.'
}

const detailOf = (e, fallback) => {
  const d = e?.response?.data?.detail
  return (typeof d === 'string' && d) || fallback
}

async function save() {
  if (!canSave.value) return
  saving.value = true
  saveError.value = ''
  savedNote.value = ''
  try {
    await store.saveAdmin(Object.fromEntries(FIELDS.map((f) => [f.key, trimmed(f.key)])))
    fill()
    savedNote.value = 'Saved. Applied across the app now.'
  } catch (e) {
    saveError.value = detailOf(e, 'Could not save the branding. Try again.')
  } finally {
    saving.value = false
  }
}

async function upload(slot, event) {
  const file = event?.target?.files?.[0]
  if (event?.target && 'value' in event.target) {
    try { event.target.value = '' } catch { /* jsdom: read-only files */ }
  }
  if (!file) return
  assetError.value = ''
  const cap = store.admin?.limits?.asset_bytes || DEFAULT_ASSET_BYTES
  if (file.size > cap) {
    assetError.value = `Images are limited to 512 KiB; this file is ${Math.ceil(file.size / 1024)} KiB. Export a smaller file.`
    return
  }
  busySlot.value = slot
  try {
    await store.uploadAsset(slot, file)
  } catch (e) {
    assetError.value = detailOf(e, 'Could not upload the image. Try again.')
  } finally {
    busySlot.value = ''
  }
}

async function remove(slot) {
  assetError.value = ''
  busySlot.value = slot
  try {
    await store.deleteAsset(slot)
  } catch (e) {
    assetError.value = detailOf(e, 'Could not remove the image. Try again.')
  } finally {
    busySlot.value = ''
  }
}
</script>
