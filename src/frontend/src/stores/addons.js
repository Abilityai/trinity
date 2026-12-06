/**
 * Add-ons store (ADDON-001).
 *
 * Installed add-ons come from `GET /api/addons` (admin-only); panels, settings
 * and actions go through the same router, which proxies to the add-on. Loading
 * flags live here, not in components (principle 21). A failed panel refresh
 * keeps the last good panel and marks it stale — never a synthetic empty one.
 */
import { defineStore } from 'pinia'
import api from '../api'

function detailOf(e) {
  const d = e?.response?.data?.detail
  if (typeof d === 'string') return d
  if (Array.isArray(d) && d[0]?.msg) return d[0].msg
  return e?.message || 'Request failed'
}

export const useAddonsStore = defineStore('addons', {
  state: () => ({
    addons: [],
    errors: [],
    hasLoaded: false,
    loadError: '',
    // `${addonId}/${panelId}` → { data, error, hasLoaded, stale, loading }
    panels: {},
    // addonId → { data, error, hasLoaded, saving, saveError }
    settings: {},
  }),

  getters: {
    hasAny: (s) => s.addons.length > 0 || s.errors.length > 0,
    byId: (s) => (id) => s.addons.find((a) => a.id === id) || null,
    // ADDON-002: only an enabled add-on gets pages (a v1 summary has no state).
    navAddons: (s) => s.addons.filter((a) => a.nav && (!a.state || a.state === 'enabled')),
    // ADDON-002 §c: enabled add-ons that contribute panels to an agent's page.
    agentPanelAddons: (s) => s.addons.filter((a) => (!a.state || a.state === 'enabled') && (a.agent_panels || []).length > 0),
  },

  actions: {
    async fetchAddons({ force = false } = {}) {
      if (this.hasLoaded && !force) return
      try {
        const r = await api.get('/api/addons')
        this.addons = Array.isArray(r.data?.addons) ? r.data.addons : []
        this.errors = Array.isArray(r.data?.errors) ? r.data.errors : []
        this.loadError = ''
        this.hasLoaded = true
      } catch (e) {
        this.loadError = detailOf(e)
      }
    },

    reset() {
      this.$reset()
    },

    _replace(summary) {
      const i = this.addons.findIndex((a) => a.id === summary?.id)
      if (i >= 0) this.addons.splice(i, 1, summary)
    },

    /**
     * ADDON-002: enable (approve) or disable. Resolves the new summary or throws with the detail.
     * `hookModes` ({site: 'enforce'|'observe'}) is part of the approval; a site left out is observed.
     */
    async setAddonState(addonId, enabled, hookFailureModes = null, hookModes = null) {
      try {
        const body = { enabled }
        if (hookModes) body.hook_modes = hookModes
        if (hookFailureModes) body.hook_failure_modes = hookFailureModes
        const r = await api.put(`/api/addons/${encodeURIComponent(addonId)}/state`, body)
        this._replace(r.data)
        return r.data
      } catch (e) {
        throw new Error(detailOf(e))
      }
    },

    /** ADDON-002: re-read health now; the last good value stays on failure. */
    async refreshHealth(addonId) {
      try {
        const r = await api.get(`/api/addons/${encodeURIComponent(addonId)}/health`)
        const a = this.addons.find((x) => x.id === addonId)
        if (a) this._replace({ ...a, health: r.data })
        return r.data
      } catch (e) {
        throw new Error(detailOf(e))
      }
    },

    panelState(addonId, panelId, agentName = null) {
      const key = agentName ? `${addonId}/agent:${agentName}/${panelId}` : `${addonId}/${panelId}`
      return this.panels[key] || { data: null, error: '', hasLoaded: false, stale: false, loading: false }
    },

    /** A nav-page panel, or — with `agentName` — a per-agent panel (ADDON-002 §c). */
    async fetchPanel(addonId, panelId, agentName = null) {
      const key = agentName ? `${addonId}/agent:${agentName}/${panelId}` : `${addonId}/${panelId}`
      const prev = this.panels[key] || { data: null, error: '', hasLoaded: false, stale: false }
      this.panels[key] = { ...prev, loading: true }
      try {
        const base = `/api/addons/${encodeURIComponent(addonId)}`
        const r = agentName
          ? await api.get(`${base}/agent-panels/${encodeURIComponent(panelId)}`, { params: { agent: agentName } })
          : await api.get(`${base}/panels/${encodeURIComponent(panelId)}`)
        this.panels[key] = { data: r.data, error: '', hasLoaded: true, stale: false, loading: false }
      } catch (e) {
        this.panels[key] = { ...prev, error: detailOf(e), stale: !!prev.data, loading: false }
      }
    },

    async fetchSettings(addonId) {
      const prev = this.settings[addonId] || {}
      try {
        const r = await api.get(`/api/addons/${encodeURIComponent(addonId)}/settings`)
        this.settings[addonId] = { ...prev, data: r.data, error: '', hasLoaded: true }
      } catch (e) {
        this.settings[addonId] = { ...prev, error: detailOf(e) }
      }
    },

    /** Resolves true on success; the error stays on `saveError` for an InlineError. */
    async saveSettings(addonId, values) {
      const prev = this.settings[addonId] || {}
      this.settings[addonId] = { ...prev, saving: true, saveError: '' }
      try {
        const r = await api.put(`/api/addons/${encodeURIComponent(addonId)}/settings`, { values })
        this.settings[addonId] = { ...this.settings[addonId], data: r.data, saving: false, hasLoaded: true }
        return true
      } catch (e) {
        this.settings[addonId] = { ...this.settings[addonId], saving: false, saveError: detailOf(e) }
        return false
      }
    },

    /** Resolves { ok, message } or throws an Error carrying the server's detail. */
    async runAction(addonId, actionId, confirm = null) {
      try {
        const body = confirm === null ? {} : { confirm }
        const r = await api.post(`/api/addons/${encodeURIComponent(addonId)}/actions/${encodeURIComponent(actionId)}`, body)
        return r.data
      } catch (e) {
        throw new Error(detailOf(e))
      }
    },
  },
})
