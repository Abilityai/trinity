import { defineStore } from 'pinia'
import api from '../api'

// GCHAT-WEBHOOK — an agent's Google Chat incoming-webhook bindings
// (`/api/agents/{name}/google-chat-webhooks`). The URL is a credential: the
// server returns only the space and a masked URL, and nothing here keeps the
// URL a person typed once it has been sent. One store, keyed by agent
// (Invariants #6/#7).
export const useGoogleChatWebhooksStore = defineStore('googleChatWebhooks', {
  state: () => ({
    byAgent: {},     // agent -> [{ name, space, masked_url, message_prefix, enabled, notify_min_priority, last_error, last_posted_at }]
    hasLoaded: {},   // agent -> true after the first successful read
    loadError: {},   // agent -> this attempt's error, or null
  }),

  actions: {
    _base(agent) {
      return `/api/agents/${encodeURIComponent(agent)}/google-chat-webhooks`
    },

    _apply(agent, data) {
      this.byAgent[agent] = data?.webhooks || []
      this.hasLoaded[agent] = true
      this.loadError[agent] = null
    },

    async fetch(agent) {
      try {
        const { data } = await api.get(this._base(agent))
        this._apply(agent, data)
      } catch (e) {
        this.loadError[agent] = e
      }
    },

    /** Create (needs webhook_url), replace the URL, or change settings. */
    async save(agent, name, body) {
      const { data } = await api.put(`${this._base(agent)}/${encodeURIComponent(name)}`, body)
      this._apply(agent, data)
      return data
    },

    async remove(agent, name) {
      const { data } = await api.delete(`${this._base(agent)}/${encodeURIComponent(name)}`)
      this._apply(agent, data)
      return data
    },

    /** Posts a message that says it is a test; refreshes last_error / last_posted_at. */
    async test(agent, name) {
      try {
        const { data } = await api.post(`${this._base(agent)}/${encodeURIComponent(name)}/test`)
        return data
      } finally {
        await this.fetch(agent)
      }
    },
  },
})
