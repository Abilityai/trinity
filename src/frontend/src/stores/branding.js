/**
 * BRANDING-001 — the instance branding (name, texts, logos, favicon, accent,
 * anchor colour).
 *
 * One unauthenticated read, `GET /api/branding`, made at start-up before the
 * router resolves the first page, so the sign-in page renders branded. The
 * last answer is cached in localStorage and applied first on the next visit,
 * which keeps a returning visitor from seeing the stock name flash.
 *
 * A failed read keeps the stock branding: this is presentation, the stock UI
 * is the honest fallback, and nothing else on the page depends on it.
 */
import { defineStore } from 'pinia'
import api from '../api'
import { applyAccentScale, applyAnchor, applyFavicon, isBrandAssetUrl, validAnchor } from '../utils/brandTheme'
import { setBrandName, STOCK_BRAND_NAME } from '../utils/brandName'

export const BRANDING_CACHE_KEY = 'trinity.branding.v1'

const text = (v) => (typeof v === 'string' ? v : '')
const assetUrl = (v) => (isBrandAssetUrl(v) ? v : null)

function stock() {
  return {
    productName: STOCK_BRAND_NAME,
    shortName: STOCK_BRAND_NAME,
    tagline: '',
    supportUrl: '',
    footerText: '',
    accentColor: null,
    accentScale: null,
    // The anchor colour and the inks the server picked for it; null = stock.
    anchorColor: null,
    anchor: null,
    logoLightUrl: null,
    logoDarkUrl: null,
    faviconUrl: null,
    customized: false,
  }
}

function readCache() {
  try {
    const raw = globalThis.localStorage?.getItem(BRANDING_CACHE_KEY)
    return raw ? JSON.parse(raw) : null
  } catch {
    return null
  }
}

function writeCache(data) {
  try {
    if (data?.customized) globalThis.localStorage?.setItem(BRANDING_CACHE_KEY, JSON.stringify(data))
    else globalThis.localStorage?.removeItem(BRANDING_CACHE_KEY)
  } catch {
    // storage full or disabled: the next visit just reads the API first
  }
}

export const useBrandingStore = defineStore('branding', {
  state: () => ({
    ...stock(), loaded: false, failed: false,
    // The admin view (Settings → General → Branding); null until fetched.
    admin: null, adminHasLoaded: false, adminLoading: false, adminError: null,
  }),

  getters: {
    /** The Workspace corner's name: "<product> Workspace" ("Trinity Workspace" stock). */
    workspaceName: (s) => `${s.productName} Workspace`,
    /** An anchor colour is in force: the top bar and sign-in page take it. */
    anchored: (s) => Boolean(s.anchor),
    /** The ink on the anchor is light, so the logo made for dark backgrounds goes on it. */
    anchorInkIsLight: (s) => Boolean(s.anchor?.ink_is_light),
  },

  actions: {
    /** Apply a `GET /api/branding` payload (or the stock one) to state and the DOM. */
    apply(data) {
      const d = data && typeof data === 'object' ? data : {}
      const name = text(d.product_name).trim() || STOCK_BRAND_NAME
      const light = assetUrl(d.logo_light_url)
      this.$patch({
        productName: name,
        shortName: text(d.short_name).trim() || name,
        tagline: text(d.tagline),
        supportUrl: text(d.support_url).startsWith('https://') ? d.support_url : '',
        footerText: text(d.footer_text),
        accentColor: typeof d.accent_color === 'string' ? d.accent_color : null,
        accentScale: d.accent_scale && typeof d.accent_scale === 'object' ? d.accent_scale : null,
        anchorColor: validAnchor(d.anchor) && typeof d.anchor_color === 'string' ? d.anchor_color : null,
        anchor: validAnchor(d.anchor),
        logoLightUrl: light,
        logoDarkUrl: assetUrl(d.logo_dark_url) || light,
        faviconUrl: assetUrl(d.favicon_url),
        customized: Boolean(d.customized),
      })
      if (typeof document !== 'undefined') {
        applyAccentScale(document.documentElement, this.accentScale)
        applyAnchor(document.documentElement, this.anchor)
        applyFavicon(document, this.faviconUrl)
      }
      setBrandName(this.shortName)
    },

    hydrateFromCache() {
      const cached = readCache()
      if (cached) this.apply(cached)
    },

    /** Adopt an admin response: keep it, and apply its effective branding everywhere. */
    _adoptAdmin(data) {
      this.admin = data
      this.adminHasLoaded = true
      this.adminError = null
      if (data?.effective) {
        this.apply(data.effective)
        writeCache(data.effective)
      }
      return data
    },

    async fetchAdmin() {
      this.adminLoading = true
      try {
        const { data } = await api.get('/api/settings/branding')
        return this._adoptAdmin(data)
      } catch (e) {
        this.adminError = e
        throw e
      } finally {
        this.adminLoading = false
      }
    },

    async saveAdmin(fields) {
      const { data } = await api.put('/api/settings/branding', fields)
      return this._adoptAdmin(data)
    },

    async uploadAsset(slot, file) {
      const body = new FormData()
      body.append('file', file)
      const { data } = await api.put(`/api/settings/branding/assets/${slot}`, body)
      return this._adoptAdmin(data)
    },

    async deleteAsset(slot) {
      const { data } = await api.delete(`/api/settings/branding/assets/${slot}`)
      return this._adoptAdmin(data)
    },

    async load() {
      try {
        const { data } = await api.get('/api/branding')
        this.apply(data)
        writeCache(data)
        this.failed = false
      } catch {
        this.failed = true
      } finally {
        this.loaded = true
      }
    },
  },
})
