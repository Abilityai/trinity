/**
 * What Trinity noticed about this instance, and the health report behind it
 * (trinity-enterprise#1428).
 *
 * Findings are read from the instance, which reads them from Trinity. Nothing
 * here is kept beyond the page. A proposed change is checked against the fleet
 * the panel sees and made only through the same card route the assistant's own
 * cards use, on the person's confirm; the instance is then told how it went.
 */
import { defineStore } from 'pinia'
import api from '../api'
import { runCard, validCard } from '../utils/assistantCards'

const BASE = '/api/enterprise/assistant/watch'
const SEVERITIES = ['info', 'warning', 'urgent']
const text = (v, max) => String(v ?? '').slice(0, max)

function clean(raw) {
  if (!raw || typeof raw !== 'object' || typeof raw.id !== 'string' || !raw.id) return null
  return {
    id: raw.id,
    severity: SEVERITIES.includes(raw.severity) ? raw.severity : 'info',
    title: text(raw.title, 120),
    body: text(raw.body, 600),
    proposal: raw.proposal && typeof raw.proposal === 'object' ? raw.proposal : null,
  }
}

export const useAssistantWatchStore = defineStore('assistantWatch', {
  state: () => ({
    offered: false,     // the instance offers findings to this person
    available: false,   // they could be read just now
    findings: [],
    busy: '',           // the finding id a move is in flight for
    results: {},        // finding id → 'done' | 'refused' | 'unsure', after a confirm
    error: '',          // the last refused move, in plain words
    report: null,       // { offered: true, sending: true|false|'unknown', report, receiver } when offered; else null
  }),

  actions: {
    async load() {
      try {
        const { data } = await api.get(`${BASE}/findings`)
        this.offered = data?.offered === true
        this.available = this.offered && data?.available === true
        this.findings = this.available && Array.isArray(data.findings) ? data.findings.map(clean).filter(Boolean) : []
      } catch (e) {
        const code = e?.response?.status
        if (code === 404 || code === 403) {
          this.offered = false
          this.findings = []
        } else if (this.offered) {
          this.available = false   // said as unavailable, never as nothing to report
        }
      }
    },

    /** The proposal as a card this page would make, or null. */
    cardFor(finding, fleet) {
      return finding?.proposal ? validCard(finding.proposal, fleet) : null
    },

    async dismiss(id) {
      this.busy = id
      this.error = ''
      try {
        await api.post(`${BASE}/findings/${encodeURIComponent(id)}/dismiss`)
        this.findings = this.findings.filter((f) => f.id !== id)
      } catch {
        this.error = "That couldn't be dismissed right now."
      } finally {
        this.busy = ''
      }
    },

    /** The person confirmed the proposal: make it the way a card is made, then say how it went. */
    async confirm(finding, fleet) {
      const card = this.cardFor(finding, fleet)
      if (!card || this.busy) return
      this.busy = finding.id
      this.error = ''
      try {
        const result = await runCard(api, card, fleet)
        this.results = { ...this.results, [finding.id]: result.kind }
        await api.post(`${BASE}/findings/${encodeURIComponent(finding.id)}/outcome`, {
          outcome: result.kind === 'done' ? 'confirmed' : 'failed',
        }).catch(() => {})
      } finally {
        this.busy = ''
      }
    },

    /** What the health report holds, for Settings. Any failure: null, nothing shown. */
    async loadReport() {
      try {
        const { data } = await api.get(`${BASE}/report`)
        this.report = data?.offered === true ? data : null
      } catch {
        this.report = null
      }
      return this.report
    },
  },
})
