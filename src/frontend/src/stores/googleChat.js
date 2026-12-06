import { defineStore } from 'pinia'
import api from '../api'

/**
 * Google Chat channel binding for one agent (GCHAT-001).
 *
 * One binding per agent: a Chat app's Pub/Sub subscription, the space
 * allow-list, optional sender allow-list and the proactive-post consent. The
 * service-account key is write-only — the API never returns it, and this store
 * never keeps it after the request that sends it.
 *
 * Two error channels, kept apart on purpose (design-system principle 15/18):
 * `loadError` is a failed read (the panel renders LoadFailed); `actionError`
 * is a failed verb (an InlineError beside the control). A failed refresh keeps
 * the binding on screen rather than replacing it with "not configured".
 */
export function errorText(e, fallback) {
  const detail = e?.response?.data?.detail
  if (typeof detail === 'string' && detail) return detail
  if (detail && typeof detail === 'object') {
    if (typeof detail.message === 'string') return detail.message
    if (Array.isArray(detail) && detail[0]?.msg) return detail[0].msg
  }
  return fallback
}

/** Split a textarea's contents into trimmed, non-empty, de-duplicated lines. */
export function linesOf(text) {
  const seen = new Set()
  for (const raw of String(text || '').split(/[\n,]/)) {
    const v = raw.trim()
    if (v) seen.add(v)
  }
  return [...seen]
}

const EMPTY = { configured: false }

export const useGoogleChatStore = defineStore('googleChat', {
  state: () => ({
    agentName: '',
    binding: { ...EMPTY },
    loaded: false,
    loading: false,
    loadError: '',
    loadStatus: null,
    saving: false,
    checking: false,
    removing: false,
    actionError: '',
    notice: '',
  }),

  getters: {
    accessDenied: (s) => s.loadStatus === 403 || s.loadStatus === 404,
  },

  actions: {
    _reset(agentName) {
      this.agentName = agentName
      this.binding = { ...EMPTY }
      this.loaded = false
      this.loadError = ''
      this.loadStatus = null
      this.actionError = ''
      this.notice = ''
    },

    async load(agentName) {
      if (agentName !== this.agentName) this._reset(agentName)
      this.loading = true
      try {
        const r = await api.get(`/api/agents/${encodeURIComponent(agentName)}/google-chat`)
        if (agentName !== this.agentName) return
        this.binding = r.data || { ...EMPTY }
        this.loadError = ''
        this.loadStatus = null
        this.loaded = true
      } catch (e) {
        if (agentName !== this.agentName) return
        this.loadStatus = e?.response?.status ?? null
        this.loadError = errorText(e, 'Could not load the Google Chat binding.')
      } finally {
        this.loading = false
      }
    },

    async connect(form) {
      this.saving = true
      this.actionError = ''
      this.notice = ''
      try {
        const r = await api.put(`/api/agents/${encodeURIComponent(this.agentName)}/google-chat`, {
          service_account_key: form.serviceAccountKey,
          project_id: form.projectId.trim(),
          subscription: form.subscription.trim(),
          allowed_spaces: linesOf(form.allowedSpaces),
          allowed_emails: linesOf(form.allowedEmails),
          allow_direct_messages: !!form.allowDirectMessages,
          allow_proactive: !!form.allowProactive,
        })
        this.binding = r.data
        this.loaded = true
        this.notice = 'Connected. Trinity now pulls this subscription and answers in the thread.'
        return true
      } catch (e) {
        this.actionError = errorText(e, 'Could not connect the Chat app.')
        return false
      } finally {
        this.saving = false
      }
    },

    async saveSettings(changes) {
      this.saving = true
      this.actionError = ''
      this.notice = ''
      try {
        const body = { ...changes }
        if ('allowedSpaces' in body) { body.allowed_spaces = linesOf(body.allowedSpaces); delete body.allowedSpaces }
        if ('allowedEmails' in body) { body.allowed_emails = linesOf(body.allowedEmails); delete body.allowedEmails }
        const r = await api.put(`/api/agents/${encodeURIComponent(this.agentName)}/google-chat/settings`, body)
        this.binding = r.data
        this.notice = 'Settings saved.'
        return true
      } catch (e) {
        this.actionError = errorText(e, 'Could not save the settings.')
        return false
      } finally {
        this.saving = false
      }
    },

    async check(space) {
      this.checking = true
      this.actionError = ''
      this.notice = ''
      try {
        const body = space ? { space: space.trim() } : {}
        const r = await api.post(`/api/agents/${encodeURIComponent(this.agentName)}/google-chat/test`, body)
        this.notice = r.data?.message || 'Connection works.'
        return true
      } catch (e) {
        this.actionError = errorText(e, 'The connection check failed.')
        return false
      } finally {
        this.checking = false
      }
    },

    async disconnect() {
      this.removing = true
      this.actionError = ''
      this.notice = ''
      try {
        await api.delete(`/api/agents/${encodeURIComponent(this.agentName)}/google-chat`)
        this.binding = { ...EMPTY }
        this.notice = 'Disconnected. The key was deleted from Trinity.'
        return true
      } catch (e) {
        this.actionError = errorText(e, 'Could not disconnect.')
        return false
      } finally {
        this.removing = false
      }
    },
  },
})
