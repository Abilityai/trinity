/**
 * Product analytics (trinity-enterprise#1872): when the facade starts and
 * stops, and what the Settings note reads.
 *
 * `bind()` runs once at boot. It starts the facade when a person is signed
 * in, stops it on sign-out (whichever path signed them out), and, while
 * analytics is on, reads the config again whenever the tab regains focus. An
 * off answer is not asked again until the next page load or sign-in. The
 * note reads `offered`/`on`.
 */
import { defineStore } from 'pinia'
import { watch } from 'vue'
import { useAuthStore } from './auth'
import * as analytics from '../utils/productAnalytics'

export const useProductAnalyticsStore = defineStore('productAnalytics', {
  state: () => ({
    offered: false,
    on: false,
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
      return this.on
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
