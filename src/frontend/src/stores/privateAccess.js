/**
 * Private access (trinity-enterprise#1420): the record as the instance last
 * read it from Trinity's gateway, and the person's moves on it.
 *
 * Nothing here is kept beyond the page: no localStorage, no copy that could
 * disagree with the gateway. The invitation link lives only in `invitation`,
 * in memory, after the one read the gateway allows; it is never put into the
 * assistant's conversation or anything it keeps.
 */
import { defineStore } from 'pinia'
import api from '../api'
import { track } from '../utils/productAnalytics'
import { hostFailure, stillMoving, switchState } from '../utils/privateAccess'

const BASE = '/api/enterprise/assistant/private-access'
export const FOLLOW_MS = 5000
const FOLLOW_LIMIT = 60          // five minutes, for the pool's work
const LINK_LIMIT = 372           // 31 minutes: a Tailscale sign-in link waits 30 (trinity-enterprise#1456)

const wait = (ms) => new Promise((resolve) => setTimeout(resolve, ms))

function refusal(e, fallback) {
  const d = e?.response?.data?.detail
  if (d && typeof d === 'object') return { code: String(d.code || ''), message: String(d.message || fallback) }
  return { code: '', message: typeof d === 'string' ? d : fallback }
}

export const usePrivateAccessStore = defineStore('privateAccess', {
  state: () => ({
    record: null,        // the gateway's record, as the last read answered it
    inUse: [],           // what here would stop answering, as counted on the last read
    loaded: false,       // a read has succeeded at least once
    failed: false,       // the last read failed
    busy: '',            // the move in flight: ask | invitation | check | close | reopen | stay-public
    error: null,         // { code, message } of the last refused move, until the next one
    invitation: '',      // the link, after its one read; memory only
    following: false,
    agentAccessOff: false, // the last reopen turned agent access over MCP off first (ent#1421)
  }),

  actions: {
    async load() {
      try {
        const { data } = await api.get(BASE)
        this.record = data && typeof data === 'object' ? data : null
        this.inUse = Array.isArray(data?.in_use) ? data.in_use : []
        // trinity-enterprise#1505: the host's join failed, so the link read earlier is dead. Forget it, or the
        // panel keeps showing it where "Ask for a new sign-in link" belongs (validation FBfb8ZVj765B).
        if (hostFailure(this.record)) this.invitation = ''
        this.loaded = true
        this.failed = false
      } catch {
        this.failed = true
      }
      return this.record
    },

    async _move(step, path) {
      this.busy = step
      this.error = null
      try {
        const { data } = await api.post(`${BASE}${path}`)
        if (data && typeof data === 'object' && 'state' in data) this.record = data
        return data
      } catch (e) {
        this.error = refusal(e, 'That did not go through. Try again.')
        return null
      } finally {
        this.busy = ''
      }
    },

    async ask() {
      const out = await this._move('ask', '/ask')
      if (out) track('private_access_asked')  // trinity-enterprise#1872
      // Asking again ends the earlier link (the gateway revokes that invite): never show it again.
      if (out) this.invitation = ''
      if (out) this.follow()
      return out
    },

    /** The invitation, which the gateway gives once. Kept in memory for this page only. */
    async readInvitation() {
      const out = await this._move('invitation', '/invitation')
      if (out?.invitation_url) {
        this.invitation = out.invitation_url
        await this.load()        // the record now says "read"
      }
      return this.invitation
    },

    async check() {
      return this._move('check', '/check')
    },

    /** trinity-enterprise#1505: back to the public address before the door closes; the host leaves the person's tailnet. */
    async stayPublic() {
      const out = await this._move('stay-public', '/stay-public')
      if (out) this.invitation = ''
      return out
    },

    async close() {
      const out = await this._move('close', '/close')
      if (out) this.follow()
      return out
    },

    async reopen() {
      const out = await this._move('reopen', '/reopen')
      this.agentAccessOff = out?.agent_access_turned_off === true
      if (out) this.follow()
      return out
    },

    /** Read the record again while the pool works on it, or a sign-in link waits to be used
     *  (trinity-enterprise#1456), then stop. */
    async follow() {
      if (this.following) return
      this.following = true
      try {
        for (let i = 0; stillMoving(this.record) && i < (switchState(this.record) === 'waiting' ? LINK_LIMIT : FOLLOW_LIMIT); i++) {
          await wait(FOLLOW_MS)
          await this.load()
        }
      } finally {
        this.following = false
      }
    },
  },
})
