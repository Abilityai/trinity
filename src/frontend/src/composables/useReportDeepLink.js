import { computed, nextTick, ref, watch } from 'vue'
import { useRoute } from 'vue-router'
import { reportDeepLinkId } from '../utils/reportDeepLink'

// `?report=<id>` on a Reports list (the agent tab and the Operations fleet
// tab): open that report, scroll it into view, focus and highlight it. An id
// that does not resolve gets a one-line note instead of a guess. The panel
// calls `applyDeepLink()` after its first load; a later change of `?report=`
// on the open tab is applied by the watcher here.
export function useReportDeepLink(store) {
  const route = useRoute()
  const deepLinkId = computed(() => reportDeepLinkId(route?.query))
  const deepLinkNote = ref('')
  const highlightId = ref(null)
  let ready = false

  async function reveal(id) {
    await nextTick()
    const safe = globalThis.CSS?.escape ? globalThis.CSS.escape(id) : String(id).replace(/["\\]/g, '\\$&')
    const el = document.querySelector(`[data-report-id="${safe}"]`)
    if (!el) return
    el.scrollIntoView?.({ block: 'center' })
    if (!el.hasAttribute('tabindex')) el.setAttribute('tabindex', '-1')
    el.focus?.({ preventScroll: true })
  }

  async function applyDeepLink() {
    ready = true
    const id = deepLinkId.value
    deepLinkNote.value = ''
    highlightId.value = null
    if (!id) {
      store.pinReport?.(null)
      return
    }
    const where = await store.focusReport(id)
    if (where === 'stale' || id !== deepLinkId.value) return // a newer link arrived while this one loaded
    if (where === 'missing') {
      deepLinkNote.value = 'Report not found. It may have been deleted, or you may not have access to it.'
      return
    }
    highlightId.value = id
    await reveal(id)
  }

  watch(deepLinkId, (next, prev) => {
    if (ready && next !== prev) applyDeepLink()
  })

  return { deepLinkNote, highlightId, applyDeepLink }
}
