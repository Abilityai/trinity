import { defineStore } from 'pinia'
import api from '../api'

const ADDRESS = '/api/enterprise/mcp-sign-in/address'

// trinity-enterprise#1753: the optional second MCP address, for an instance
// claude.ai reaches another way. `null` is "none set".
export const useMcpSignInStore = defineStore('mcpSignIn', {
  state: () => ({
    address: null,
    hasLoaded: false,
    loadError: null,
  }),

  actions: {
    async fetchAddress() {
      this.loadError = null
      try {
        const { data } = await api.get(ADDRESS)
        this.address = data.address
        this.hasLoaded = true
      } catch (e) {
        this.loadError = e
      }
    },

    async saveAddress(address) {
      const { data } = await api.put(ADDRESS, { address })
      this.address = data.address
    },

    async clearAddress() {
      await api.delete(ADDRESS)
      this.address = null
    },
  },
})
