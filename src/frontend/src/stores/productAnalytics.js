/**
 * Product analytics (trinity-enterprise#1872): when the facade starts and
 * stops, and what the Settings note reads.
 *
 * `bind()` runs once at boot. It starts the facade when a person is signed
 * in, stops it on sign-out (whichever path signed them out), and, while
 * analytics is on, reads the config again whenever the tab regains focus. An
 * off answer is not asked again until the next page load or sign-in. The
 * Settings switch and note read `consent` (the served texts) and call
 * `decide()`.
 */
import { defineStore } from 'pinia'
import { watch } from 'vue'
import { useAuthStore } from './auth'
import * as analytics from '../utils/productAnalytics'

export const useProductAnalyticsStore = defineStore('productAnalytics', {
  state: () => ({
    offered: false,
    on: false,
    consent: null,   // the served consent: required, state, version, sha256, text
    notice: null,    // the served first sign-in notice, or null
    bound: false,
  }),

  actions: {
    async refresh() {
      const auth = useAuthStore()
      if (!auth.isAuthenticated) {
        analytics.stop()
      } else {
        await analytics.start()
      }
      const seen = analytics.view()
      this.offered = auth.isAuthenticated && seen.offered
      this.on = auth.isAuthenticated && seen.on
      this.consent = auth.isAuthenticated ? seen.consent || null : null
      this.notice = auth.isAuthenticated ? seen.notice || null : null
      return this.on
    },

    /** The Settings switch: record this person's own choice, then follow it. */
    async decide(agreed) {
      const result = await analytics.decide(agreed, { version: this.consent?.version, sha256: this.consent?.sha256 })
      const seen = analytics.view()
      this.offered = seen.offered
      this.on = seen.on
      this.consent = seen.consent || null
      this.notice = seen.notice || null
      return result
    },

    /** The terms screen's first sign-in notice: null unless served. */
    readNotice() {
      return analytics.readNotice()
    },

    /** The terms were accepted with this notice shown. Never throws. */
    sendNotice(notice) {
      return analytics.sendNotice(notice)
    },

    bind(win = typeof window !== 'undefined' ? window : null) {
      if (this.bound) return
      this.bound = true
      const auth = useAuthStore()
      // A withdrawal made in another tab of this browser stops this one too.
      analytics.listen()
      watch(() => auth.isAuthenticated, () => { this.refresh() }, { immediate: true })
      win?.addEventListener?.('focus', () => { if (auth.isAuthenticated && analytics.renews()) this.refresh() })
    },
  },
})
