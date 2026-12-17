import { defineStore } from 'pinia'
import api from '../api'

// trinity-enterprise#1383 — the runtimes a new agent can be created on, the
// instance default, and the OpenCode provider an admin configures. One store,
// so the create dialog and both Settings panels read one answer to "what does
// each runtime need, and does this instance have it" (Invariants #6/#7).
export const useRuntimesStore = defineStore('runtimes', {
  state: () => ({
    runtimes: [],            // [{id, label, needs, available, reason, fix, is_default, …}]
    defaultRuntime: '',      // id of the instance default
    hasLoaded: false,        // latches true on the first successful read
    loadError: null,         // this attempt only

    provider: null,          // GET /api/settings/opencode-provider (admin)
    providerLoaded: false,
    providerLoading: false,
    providerError: '',
  }),

  getters: {
    byId: (state) => (id) => state.runtimes.find((r) => r.id === id) || null,
  },

  actions: {
    _take(data) {
      this.runtimes = Array.isArray(data?.runtimes) ? data.runtimes : []
      this.defaultRuntime = data?.default || data?.runtime || this.defaultRuntime
    },

    /** Any signed-in person: what each runtime needs and whether it is there. */
    async fetchRuntimes() {
      try {
        const { data } = await api.get('/api/agents/runtimes')
        this._take(data)
        this.hasLoaded = true
        this.loadError = null
      } catch (e) {
        this.loadError = e
      }
    },

    /** Admin: the runtime a create with none chosen gets. */
    async setDefaultRuntime(runtime) {
      const { data } = await api.put('/api/settings/agent-defaults/runtime', { runtime })
      this._take(data)
      this.hasLoaded = true
      return data
    },

    async fetchProvider() {
      this.providerLoading = true
      try {
        const { data } = await api.get('/api/settings/opencode-provider')
        this.provider = data
        this.providerLoaded = true
        this.providerError = ''
      } catch (e) {
        this.providerError = e?.response?.data?.detail || e?.message || 'The request failed.'
      } finally {
        this.providerLoading = false
      }
    },

    // A provider change moves what "OpenCode is ready" means everywhere.
    async _afterProviderChange() {
      await Promise.all([this.fetchProvider(), this.fetchRuntimes()])
    },

    /** Live check; resolves to `{valid, error?}`. An empty key checks the saved one. */
    async testOpenRouterKey(apiKey = '') {
      const { data } = await api.post('/api/settings/api-keys/openrouter/test', { api_key: apiKey })
      return data
    },

    async saveOpenRouterKey(apiKey) {
      await api.put('/api/settings/api-keys/openrouter', { api_key: apiKey })
      await this._afterProviderChange()
    },

    async removeOpenRouterKey() {
      await api.delete('/api/settings/api-keys/openrouter')
      await this._afterProviderChange()
    },

    /**
     * trinity-enterprise#1388 — finish setup on OpenRouter or a local model:
     * the server asks the source, and saves it only if it works.
     * `{source, model, api_key | base_url}`.
     */
    async connectModelSource(body) {
      const { data } = await api.put('/api/settings/model-source', body)
      await this._afterProviderChange()
      return data
    },

    /** Empty clears it. */
    async setOpenCodeDefaultModel(model) {
      await api.put('/api/settings/opencode-provider/default-model', { model })
      await this._afterProviderChange()
    },

    /** Empty clears it. */
    async setOpenCodeBaseUrl(baseUrl) {
      await api.put('/api/settings/opencode-provider/base-url', { base_url: baseUrl })
      await this._afterProviderChange()
    },
  },
})
