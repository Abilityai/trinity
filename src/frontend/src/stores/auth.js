import { defineStore } from 'pinia'
import axios from 'axios'
import {
  clearStoredSession, readStoredToken, readStoredUser, TOKEN_KEY,
} from '@/utils/platformSession'

// What the SPA tells a sign-in route it is (trinity-enterprise#1107, ruling A):
// the minted session carries `interactive: true`, the claim the terms gate reads.
export const SPA_CLIENT = 'web'

// Trusted-header SSO: the login page signs a person the authenticating proxy
// already verified straight in on load. This per-tab flag stops that automatic
// attempt after a sign-out (it would sign the person straight back in); a
// successful SSO sign-in clears it again.
export const SSO_AUTO_SUPPRESS_KEY = 'trinity.sso.autoSuppressed'

export function ssoAutoSuppressed() {
  try {
    return sessionStorage.getItem(SSO_AUTO_SUPPRESS_KEY) === '1'
  } catch {
    return true  // no storage: never auto-attempt rather than risk a loop
  }
}

export function clearSsoAutoSuppression() {
  try {
    sessionStorage.removeItem(SSO_AUTO_SUPPRESS_KEY)
  } catch {
    /* no storage */
  }
}

export function suppressSsoAuto() {
  try {
    sessionStorage.setItem(SSO_AUTO_SUPPRESS_KEY, '1')
  } catch {
    /* no storage — nothing to remember */
  }
}

export const useAuthStore = defineStore('auth', {
  state: () => ({
    token: null,
    user: null,
    // #2198 — true only after a SUCCESSFUL GET /api/users/me in this browsing
    // session. Deliberately NOT persisted, and deliberately distinct from
    // `user?.role` being present: `initializeAuth()` restores `user` (role
    // included) synchronously from localStorage, which is user-editable, so a
    // role gate reading it alone would fail OPEN on a forged value. Role-gated
    // UI must require this flag, so the nav reflects a server answer rather
    // than a stored one.
    profileVerified: false,
    isAuthenticated: false,
    isLoading: true,
    authError: null,
    // Runtime mode detection (from backend)
    emailAuthEnabled: null,  // Email-based authentication
    emailCodeLoginEnabled: null,  // ent#849: email-code form allowed (SSO policy can turn it off)
    // #3655: can this install deliver email? false = no provider, so no code is sent.
    // null (not read yet, or an older backend) reads as "yes", the old behaviour.
    emailDeliveryAvailable: null,
    // An undelivered code is readable in the backend log: a development install only
    // (`console` provider with EMAIL_CONSOLE_LOG_BODY). False on an older backend too.
    emailCodeInLog: false,
    // Trusted-header SSO (POST /api/auth/sso) is on and configured on this install.
    trustedHeaderSsoEnabled: false,
    modeDetected: false,
    // Enterprise 2FA (#5): set when a login returns an MFA challenge instead
    // of a token. { token, enrolled, enrollmentRequired }. The Login view
    // switches to the second-factor step while this is non-null.
    mfaChallenge: null,
    // #4157: the one-time hand-off the Workspace's code page got for a
    // platform account ({ email, token }). Memory only: never the URL, never
    // storage. `/login` redeems it once instead of asking for a second code;
    // a reload drops it and the second-code form is the fallback.
    workspaceHandoff: null,
    // Promise that resolves when initializeAuth() completes (PERF-269)
    _initResolve: null,
    _initPromise: null
  }),

  getters: {
    authHeader() {
      return this.token ? { Authorization: `Bearer ${this.token}` } : {}
    },

    userEmail() {
      return this.user?.email || null
    },

    userName() {
      return this.user?.name || this.user?.email || 'User'
    },

    userInitials() {
      const name = this.userName
      if (!name) return '?'
      return name.split(' ').map(n => n[0]).join('').toUpperCase().slice(0, 2)
    },

    userPicture() {
      return this.user?.picture || null
    },

    // trinity-enterprise#413: the identity that is available SYNCHRONOUSLY
    // from the stored token on every login path. The JWT `sub` IS the
    // username (routers/auth.py mints `{"sub": user["username"]}` for admin,
    // email and post-2FA logins, and dependencies.get_current_user resolves
    // the principal from it). `user.username` is NOT safe for this: the admin
    // seed has no `username` until `/api/users/me` lands, SSO/MFA seeds `null`,
    // and that fetch is swallowed on failure. Used to namespace per-user
    // browser caches so two users of one browser never read each other's.
    principalId() {
      if (!this.token) return null
      try {
        return this.parseJwtPayload(this.token)?.sub || null
      } catch {
        return null
      }
    },

    // ROLE-001: 4-tier hierarchy user < operator < creator < admin.
    // Returns 'user' as the conservative fallback for callers that read
    // role before the /api/users/me response has landed.
    role() {
      return this.user?.role || 'user'
    }
  },

  actions: {
    // Detect authentication mode from backend (called before login)
    async detectAuthMode() {
      try {
        const response = await axios.get('/api/auth/mode')
        this.emailAuthEnabled = response.data.email_auth_enabled !== false
        // ent#849: an older backend has no field; it follows email_auth_enabled there.
        this.emailCodeLoginEnabled = this.emailAuthEnabled &&
          response.data.email_code_login_enabled !== false
        this.emailDeliveryAvailable = response.data.email_delivery_available !== false
        this.emailCodeInLog = response.data.email_code_in_log === true
        // Only an explicit true: an older backend has no field and no endpoint.
        this.trustedHeaderSsoEnabled = response.data.trusted_header_sso_enabled === true
        this.modeDetected = true

        console.log(`🔐 Auth mode: EMAIL=${this.emailAuthEnabled}`)
        return true
      } catch (error) {
        console.error('Failed to detect auth mode:', error)
        // Default to email auth if detection fails
        this.emailAuthEnabled = true
        this.emailCodeLoginEnabled = true
        this.trustedHeaderSsoEnabled = false
        this.modeDetected = true
        return true
      }
    },

    // Returns a promise that resolves when auth initialization is complete (PERF-269)
    waitForInit() {
      if (!this.isLoading) return Promise.resolve()
      if (!this._initPromise) {
        this._initPromise = new Promise(resolve => {
          this._initResolve = resolve
        })
      }
      return this._initPromise
    },

    // Initialize auth - called on app startup
    async initializeAuth() {
      this.isLoading = true
      this.authError = null

      // First detect auth mode from backend
      await this.detectAuthMode()

      const storedToken = readStoredToken()
      const storedUser = localStorage.getItem('auth0_user')

      if (storedToken && storedUser) {
        try {
          const user = JSON.parse(storedUser)

          // Check token validity
          // Parse JWT to get mode claim (without verification - just for client-side check)
          const tokenPayload = this.parseJwtPayload(storedToken)
          const tokenMode = tokenPayload?.mode

          // Valid token modes: admin, email, prod (Auth0)
          // All modes are accepted - no cross-mode restrictions needed
          if (tokenMode) {
            // Restore the session from localStorage
            this.token = storedToken
            this.user = user
            this.isAuthenticated = true
            this.setupAxiosAuth()
            console.log('✅ Session restored for:', user.email || user.name)
            // Refresh role/profile asynchronously — don't block init (#302).
            this.fetchUserProfile()
          }
        } catch (e) {
          console.warn('Failed to parse stored user, clearing credentials')
          clearStoredSession()   // #2791 — one implementation
        }
      }

      this.isLoading = false
      // Resolve the init promise so router guards can proceed (PERF-269)
      if (this._initResolve) {
        this._initResolve()
        this._initResolve = null
        this._initPromise = null
      }
    },

    // Parse JWT payload without verification (client-side mode check only)
    parseJwtPayload(token) {
      try {
        const base64Url = token.split('.')[1]
        const base64 = base64Url.replace(/-/g, '+').replace(/_/g, '/')
        const jsonPayload = decodeURIComponent(
          atob(base64).split('').map(c =>
            '%' + ('00' + c.charCodeAt(0).toString(16)).slice(-2)
          ).join('')
        )
        return JSON.parse(jsonPayload)
      } catch (e) {
        return null
      }
    },

    // Setup axios Authorization header for API calls.
    //
    // Issue #188 (UnderDefense pentest 3.3.5): the token used to be
    // mirrored into a `token` cookie here so an nginx `auth_request`
    // could validate it. That nginx directive was never actually
    // configured in any deployment (`grep -r auth_request *.conf` is
    // empty), so the cookie was a pure attack-surface gift — readable
    // via document.cookie (no HttpOnly flag — JS-set cookies cannot
    // be HttpOnly), sent over HTTP without the Secure flag, and
    // automatically attached to every request as a CSRF vector.
    //
    // Removed entirely. API auth uses the Authorization: Bearer header
    // exclusively. The clear-on-logout below stays so users carrying a
    // cookie from a pre-fix version get cleaned up on next logout (the
    // cookie's max-age=1800 also expires it within 30 minutes).
    // #2791: this used to copy the token into
    // `axios.defaults.headers.common['Authorization']`, which is the SECOND
    // credential source the issue is about. A tab then had an in-memory copy
    // that no other tab could correct, so after a re-login elsewhere it was half
    // on the old session (bare-axios callers) and half on the new one
    // (`api.js`, which re-reads localStorage per request).
    //
    // The copy is gone. `main.js` installs a global axios REQUEST interceptor
    // that rebuilds the header from `readStoredToken()` on every request, so all
    // ~368 bare-axios call sites get the current credential without being
    // rewritten — and there is exactly one place a credential can come from.
    //
    // Kept as a named no-op rather than deleted at its three call sites: the
    // sequencing those sites express ("the session is now established") is worth
    // reading, and a future transport that genuinely needs a hook has somewhere
    // to live.
    setupAxiosAuth() {
      /* no-op — see the note above (#2791) */
    },

    // #2791 — adopt whatever platform session localStorage currently holds.
    //
    // Two callers, one rule: the `storage` listener (another tab logged in) and
    // the `stale` arm of `sessionLostVerdict` (our in-memory token was
    // superseded while a request was in flight). Both mean "the browser's
    // session is not the one we were holding" and both want to CONVERGE on it
    // rather than destroy it.
    //
    // Returns whether a session is now held, so a caller can branch without
    // re-reading storage.
    adoptStoredSession() {
      // Belt for the one-source rule: nothing writes the axios defaults copy
      // any more (a tree-wide guard says so), but if one ever reappears it would
      // win over storage on every request — so converging on the browser's
      // session drops any such copy first, and a tab can never be left riding
      // a credential storage no longer holds (review W2).
      delete axios.defaults.headers.common['Authorization']
      const token = readStoredToken()
      if (!token) {
        this.applySessionEndedElsewhere()
        return false
      }
      const stored = readStoredUser()
      if (this.token === token) {
        // Same session. A sibling login writes `token` first and `auth0_user` a
        // tick later, so the user may have landed since we adopted (review W6).
        if (stored) this.user = { ...this.user, ...stored }
        return true
      }
      this.token = token
      if (stored) this.user = stored
      this.isAuthenticated = true
      this.authError = null
      // The profile belongs to whoever this token is; until /api/users/me
      // answers, role-gated UI must stay closed (#2198's rule).
      this.profileVerified = false
      this.fetchUserProfile()
      return true
    },

    // #2791 — another tab ended the session. Forget it HERE, locally.
    //
    // Deliberately not `logout()`: that would fire a second server revoke for a
    // token already revoked, and — the reason this issue exists — it writes to
    // localStorage, so N background tabs reacting to one `storage` event would
    // each clear storage again. This only drops the in-memory mirror.
    //
    // It also does not navigate. A background tab pushing `/login` is the noise
    // the issue reports; the router guard and the next 401 handle the visible
    // tab, and both read the state this sets.
    applySessionEndedElsewhere() {
      // Same belt as `adoptStoredSession`: a sibling tab's logout must not leave
      // this tab transmitting an in-memory copy of the revoked JWT.
      delete axios.defaults.headers.common['Authorization']
      this.token = null
      this.user = null
      this.isAuthenticated = false
      this.profileVerified = false
      this.mfaChallenge = null
    },

    // Fetch the current user's profile from the backend and merge role/email
    // metadata into `this.user`. Called after admin login and after session
    // restore so role-gated UI (#302) works without a page refresh.
    // Failures are swallowed — the user can still use the app at their
    // pre-fetch role (default 'user').
    async fetchUserProfile() {
      try {
        const response = await axios.get('/api/users/me')
        this.user = { ...this.user, ...response.data }
        // #2198: only a real server response verifies the profile. Set AFTER
        // the assignment so a consumer waking on this flag always sees the
        // merged user, and never in the catch — a failed fetch must leave
        // role-gated UI closed.
        this.profileVerified = true
        localStorage.setItem('auth0_user', JSON.stringify(this.user))
      } catch (e) {
        console.warn('Failed to fetch /api/users/me:', e?.message || e)
      }
    },

    // #3825: change the signed-in account's own password. The server signs every
    // OTHER session of the account out and returns a fresh token for this one,
    // which replaces ours — the old token is now refused. Errors propagate: the
    // panel names them next to the form.
    // `revokeApiKeys` also revokes the MCP API keys this person created (never
    // their agents' keys); the session cutoff does not reach keys otherwise.
    async changePassword(currentPassword, newPassword, revokeApiKeys = false) {
      const { data } = await axios.put('/api/users/me/password', {
        current_password: currentPassword,
        new_password: newPassword,
        revoke_api_keys: revokeApiKeys,
      })
      this.token = data.access_token
      localStorage.setItem(TOKEN_KEY, data.access_token)
      this.setupAxiosAuth()
      return data
    },

    // #3164: whether the signed-in user has a personal GitHub token saved in
    // Settings — PRESENCE only, the value never leaves the backend. Fork-to-own
    // and repo binding use it in place of a typed token. A failed read answers
    // false, so the form keeps asking (the safe direction).
    async fetchGithubPatStatus() {
      try {
        const { data } = await axios.get('/api/users/me/github-pat')
        // `usable` (present AND decryptable) when the backend sends it.
        return !!(data?.usable ?? data?.configured)
      } catch (e) {
        console.warn('Failed to read GitHub token status:', e?.message || e)
        return false
      }
    },

    // Bind a sign-in email to the current account (#82 / #2381), then re-read
    // the profile so `userEmail` — and every predicate reading it — updates in
    // place. Throws on failure; the caller owns the InlineError (ent#581).
    //
    // trinity-enterprise#720: a bind needs proof of the mailbox. Without a
    // `code` this tries the bind once — which succeeds only for the audited
    // admin transition on an install that cannot deliver mail — and when the
    // server answers `code_required` it has the code sent and returns
    // `{ needsCode: true }`; the caller then asks for it and calls again WITH
    // the code. `{ bound: true }` once the email is on the account.
    async bindOwnEmail(email, code = null) {
      try {
        await axios.put('/api/users/me/email', code ? { email, code } : { email }, { headers: this.authHeader })
      } catch (e) {
        const detail = e?.response?.data?.detail
        if (!code && e?.response?.status === 400 && detail?.code === 'code_required') {
          await axios.post('/api/users/me/email/code', { email }, { headers: this.authHeader })
          return { needsCode: true }
        }
        throw e
      }
      await this.fetchUserProfile()
      return { bound: true }
    },

    // Re-send the bind code for `email` (ent#720).
    async resendEmailBindCode(email) {
      await axios.post('/api/users/me/email/code', { email }, { headers: this.authHeader })
    },

    // Login with username/password (for admin login)
    async loginWithCredentials(username, password) {
      try {
        const formData = new FormData()
        formData.append('username', username)
        formData.append('password', password)
        // trinity-enterprise#1107: the SPA declares its session interactive;
        // the token then carries the claim the terms gate asks. The CLI sends
        // nothing and is never asked.
        formData.append('client', SPA_CLIENT)

        const response = await axios.post('/api/token', formData)

        // Create a dev user profile
        const devUser = {
          sub: `local|${username}`,
          email: `${username}@localhost`,
          name: username,
          email_verified: true
        }

        await this._finalizeLogin(response.data.access_token, devUser)
        console.log('🔐 Admin login: authenticated as', username)
        return true
      } catch (error) {
        // Enterprise 2FA (#5): a second factor is required — defer the token.
        // #2322 moved this from a 200 body to a 403: a password grant that
        // issued no session is an error for the grant, so the challenge now
        // arrives on the error path. Branch on the boolean, never on `detail`.
        // 403 (not 401) is deliberate — the global axios 401 interceptor in
        // main.js logs out and redirects, which is wrong for a login that is
        // still in flight.
        if (error.response?.status === 403 && error.response?.data?.mfa_required) {
          this._setMfaChallenge(error.response.data)
          return false
        }
        console.error('Admin login failed:', error)
        const detail = error.response?.data?.detail || 'Invalid username or password'
        this.authError = detail
        return false
      }
    },

    // =========================================================================
    // Email-Based Authentication (Phase 12.4)
    // =========================================================================

    // Request a verification code via email
    async requestEmailCode(email) {
      if (!this.emailCodeLoginEnabled) {
        this.authError = 'Email-code sign-in is disabled'
        return { success: false, error: 'Email-code sign-in is disabled' }
      }

      try {
        const response = await axios.post('/api/auth/email/request', { email })
        return {
          success: true,
          message: response.data.message,
          expiresInSeconds: response.data.expires_in_seconds
        }
      } catch (error) {
        // #4603: over the shared per-address budget. Not an access failure:
        // the page shows the sentence beside the form, not the "Access Denied" card.
        if (error.response?.status === 429) {
          const detail = typeof error.response.data?.detail === 'string'
            ? error.response.data.detail
            : 'Too many sign-in code requests. Try again in 10 minutes.'
          return { success: false, overBudget: true, error: detail }
        }
        console.error('Request email code failed:', error)
        let detail = error.response?.data?.detail || 'Failed to send verification code'
        if (detail === 'email_code_disabled') detail = await this._emailCodeTurnedOff()
        this.authError = detail
        return { success: false, error: detail }
      }
    },

    // Verify email code and login
    async verifyEmailCode(email, code) {
      if (!this.emailCodeLoginEnabled) {
        this.authError = 'Email-code sign-in is disabled'
        return false
      }

      try {
        const response = await axios.post('/api/auth/email/verify', { email, code, client: SPA_CLIENT })

        // Enterprise 2FA (#5): a second factor is required — defer the token.
        if (response.data?.mfa_required) {
          this._setMfaChallenge(response.data)
          return false
        }

        await this._finalizeLogin(response.data.access_token, response.data.user)
        console.log('📧 Email auth: authenticated as', this.user?.email)
        return true
      } catch (error) {
        console.error('Verify email code failed:', error)
        let detail = error.response?.data?.detail || 'Invalid or expired verification code'
        if (detail === 'email_code_disabled') detail = await this._emailCodeTurnedOff()
        this.authError = detail
        return false
      }
    },

    // #4157: held by the Workspace's code page after a correct code for a
    // platform account, redeemed by `/login`.
    setWorkspaceHandoff(email, token) {
      this.workspaceHandoff = email && token ? { email: email.trim().toLowerCase(), token } : null
    },

    // #4157: redeem the hand-off for `email` at the platform door, in place of
    // a second code. Returns true when signed in, false otherwise (including a
    // 2FA challenge, which the Login view then shows). The token is dropped
    // before the request, so it is never sent twice. A failure leaves no error
    // on screen: the ordinary code form is the fallback.
    async redeemWorkspaceHandoff(email) {
      const held = this.workspaceHandoff
      this.workspaceHandoff = null
      const addr = (email || '').trim().toLowerCase()
      if (!held || !addr || held.email !== addr || !this.emailCodeLoginEnabled) return false
      try {
        const response = await axios.post('/api/auth/email/handoff', { email: addr, token: held.token, client: SPA_CLIENT })
        if (response.data?.mfa_required) {
          this._setMfaChallenge(response.data)
          return false
        }
        await this._finalizeLogin(response.data.access_token, response.data.user)
        return true
      } catch {
        return false
      }
    },

    // Trusted-header SSO: the authenticating proxy in front of Trinity already
    // verified this person, and the backend turns the identity header it set
    // into the same session an email-code sign-in mints (token + user, or a 2FA
    // challenge). A person who is not on the allow-list always gets the clear
    // "permission denied" message; `silent` (the automatic attempt on page load)
    // keeps every OTHER failure off the screen, so the page falls back to the
    // SSO button and the other sign-in methods. Returns true when signed in.
    async loginWithTrustedHeader({ silent = false } = {}) {
      if (!this.trustedHeaderSsoEnabled) return false
      try {
        const response = await axios.post('/api/auth/sso', { client: SPA_CLIENT })
        if (response.data?.mfa_required) {
          this._setMfaChallenge(response.data)
          return false
        }
        await this._finalizeLogin(response.data.access_token, response.data.user)
        clearSsoAutoSuppression()
        return true
      } catch (error) {
        if (error.response?.status === 403 && error.response?.data?.detail === 'permission denied') {
          this.authError = 'Permission denied. Your email is not on the list of people allowed to use this Trinity instance. Ask an administrator to add it.'
        } else if (!silent) {
          this.authError = 'Single sign-on failed. Try again, or use another sign-in method.'
        }
        return false
      }
    },

    // ent#849: the policy was switched off after this page loaded. Re-read the
    // mode so the form disappears, and say what to do instead.
    async _emailCodeTurnedOff() {
      await this.detectAuthMode()
      return 'Email-code sign-in is turned off. Sign in with SSO.'
    },

    // =========================================================================
    // Enterprise Two-Factor Authentication (#5)
    // =========================================================================

    // Shared finalize step: persist the real access token, hydrate the user,
    // and pull the canonical role. Used by every login path (admin, email,
    // post-2FA). `seedUser` is an optimistic profile overwritten by
    // fetchUserProfile().
    async _finalizeLogin(token, seedUser = null) {
      // #3922: a platform login supersedes a Workspace client sign-in left in
      // this browser. The Workspace sends a held portal token before the
      // platform JWT, so leaving it would keep this account in the client view.
      // Imported here, not at the top: the Workspace store imports this one.
      const { useClientPortalStore } = await import('./clientPortal')
      useClientPortalStore().signOut()
      this.token = token
      if (seedUser) this.user = seedUser
      this.isAuthenticated = true
      this.mfaChallenge = null
      localStorage.setItem('token', token)
      if (seedUser) localStorage.setItem('auth0_user', JSON.stringify(seedUser))
      this.setupAxiosAuth()
      // Pull the canonical profile/role from the backend (#302).
      await this.fetchUserProfile()
    },

    _setMfaChallenge(data) {
      this.mfaChallenge = {
        token: data.challenge_token,
        enrolled: !!data.mfa_enrolled,
        enrollmentRequired: !!data.enrollment_required,
      }
    },

    cancelMfa() {
      this.mfaChallenge = null
    },

    // #32 — enabled SSO providers for the login page (id + name only). Returns
    // [] in OSS builds (endpoint 404s when the `sso` module isn't entitled).
    async fetchSsoProviders() {
      try {
        const r = await axios.get('/api/enterprise/sso/public-providers')
        return r.data?.providers || []
      } catch (e) {
        return []
      }
    },

    // Complete an SSO (OIDC) login from the callback URL fragment the backend
    // redirects to: `/login#sso=ok&access_token=…`, `…sso=mfa&challenge_token=…`,
    // or `…sso=error&reason=…` (#32). Reuses the same finalize / 2FA-challenge
    // paths as password/email login. Returns {ok, mfa?}.
    async completeSsoLogin(params) {
      const status = params.get('sso')
      if (status === 'ok') {
        await this._finalizeLogin(params.get('access_token'))
        return { ok: true }
      }
      if (status === 'mfa') {
        this._setMfaChallenge({
          challenge_token: params.get('challenge_token'),
          enrollment_required: params.get('enroll') === '1',
        })
        return { ok: true, mfa: true }
      }
      this.authError = params.get('reason') || 'SSO login failed'
      return { ok: false }
    },

    // Complete login by verifying a TOTP or recovery code against the
    // outstanding challenge. Returns true on success.
    async verifyMfaCode(code) {
      if (!this.mfaChallenge) return false
      try {
        const r = await axios.post('/api/enterprise/2fa/login/verify', {
          challenge_token: this.mfaChallenge.token,
          code,
        })
        await this._finalizeLogin(r.data.access_token)
        return true
      } catch (error) {
        const detail = error.response?.data?.detail || 'Invalid verification code'
        this.authError = detail
        return false
      }
    },

    // Forced enrollment during login (policy requires 2FA, user not enrolled).
    // Returns the provisioning payload { secret, otpauth_uri, ... } or null.
    async startMfaEnrollment() {
      if (!this.mfaChallenge) return null
      try {
        const r = await axios.post('/api/enterprise/2fa/login/enroll/start', {
          challenge_token: this.mfaChallenge.token,
        })
        return r.data
      } catch (error) {
        this.authError = error.response?.data?.detail || 'Failed to start enrollment'
        return null
      }
    },

    // Confirm forced enrollment with the first code → finalize login.
    // Returns { ok, recoveryCodes } so the UI can show the backup codes once.
    async confirmMfaEnrollment(code) {
      if (!this.mfaChallenge) return { ok: false }
      try {
        const r = await axios.post('/api/enterprise/2fa/login/enroll/confirm', {
          challenge_token: this.mfaChallenge.token,
          code,
        })
        const recoveryCodes = r.data.recovery_codes || []
        await this._finalizeLogin(r.data.access_token)
        return { ok: true, recoveryCodes }
      } catch (error) {
        this.authError = error.response?.data?.detail || 'Invalid verification code'
        return { ok: false }
      }
    },

    // Logout
    async logout() {
      // #2258: the LOCAL record of the session is cleared BEFORE the network
      // revoke, in the same synchronous tick the caller entered. Two readers
      // depend on that ordering:
      //   * the global 401 interceptors (main.js / api.js) decide whether to
      //     bounce to /login from `localStorage['token']`. If the revoke below
      //     answers 401 — an already-expired token — an interceptor that still
      //     saw the token would call THIS method again and push /login, which
      //     for a client on the Workspace is the operator login (the #138
      //     bounce by a new route);
      //   * `router/index.js` redirects /login → / while `isAuthenticated`, so
      //     a caller that pushes /login right after calling this (NavBar has
      //     done so, un-awaited, since #187) used to lose the race to the
      //     dashboard.
      // The revoke itself still carries the token: it rides the axios DEFAULT
      // header, which is deleted only after the call.
      // #2791 — captured BEFORE the clear below, because it is what the
      // server-side revoke is about (see the note beside the call).
      const revoking = this.token
      this.token = null
      this.user = null
      this.isAuthenticated = false
      // #2198: the verification belonged to the session that just ended. A
      // stale `true` here would let the next principal's role-gated UI render
      // from whatever `user` happens to be restored before its own
      // /api/users/me lands.
      this.profileVerified = false
      this.authError = null
      this.mfaChallenge = null
      // #2791: ONE implementation of "forget the session locally", shared with
      // the 401 path in `api.js`, which used to remove `token` and leave
      // `auth0_user` behind.
      clearStoredSession()
      // Trusted-header SSO: do not let the login page sign this tab straight
      // back in through the proxy session that is still alive.
      suppressSsoAuto()

      // #187: revoke the token server-side so an exfiltrated copy stops
      // working immediately. Best-effort — never block local logout if the
      // call fails.
      //
      // #2791: the token is passed EXPLICITLY here, and that is now
      // load-bearing rather than tidy. The revoke used to ride
      // `axios.defaults.headers.common['Authorization']`, which this method
      // deleted afterwards; with the defaults copy gone (see `setupAxiosAuth`)
      // the global request interceptor builds the header from storage — and
      // storage was cleared three lines ago, by #2258's ordering, which must not
      // change. So the revoke would have gone out unauthenticated and silently
      // stopped revoking anything. Captured before the clear, sent after it:
      // the interceptor leaves an explicit header alone.
      if (revoking) {
        try {
          await axios.post('/api/auth/logout', null, {
            headers: { Authorization: `Bearer ${revoking}` },
          })
        } catch (e) {
          // ignore — local state is already cleared
        }
      }

      // #2791: nothing writes this any more (see `setupAxiosAuth`), but a tab
      // that loaded the PREVIOUS build still carries the copy in memory, and a
      // deploy does not reload open tabs. Cleared on the way out for exactly the
      // reason the legacy cookie below is — leftovers from a pre-fix version get
      // cleaned up on the next logout rather than outliving the session.
      delete axios.defaults.headers.common['Authorization']

      // Clear the token cookie
      document.cookie = 'token=; path=/; max-age=0'
    },

    // Clear auth error
    clearError() {
      this.authError = null
    }
  }
})
