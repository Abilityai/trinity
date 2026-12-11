import { describe, it, expect, beforeEach } from 'vitest'
import { setActivePinia, createPinia } from 'pinia'
import { useSystemViewsStore } from '@/stores/systemViews'

// The Dashboard opens on "All Agents" every time (Timeline, Grid and List
// alike). A view picked during a visit stays picked while the user switches
// modes; it is not restored on the next visit or a reload.

function memoryStorage() {
  const m = new Map()
  return {
    getItem: (k) => (m.has(k) ? m.get(k) : null),
    setItem: (k, v) => m.set(k, String(v)),
    removeItem: (k) => m.delete(k),
    clear: () => m.clear(),
  }
}

describe('system views default to All Agents', () => {
  beforeEach(() => {
    globalThis.localStorage = memoryStorage()
    setActivePinia(createPinia())
  })

  it('initialize() ignores a selection saved by an earlier session and clears it', () => {
    localStorage.setItem('trinity-active-view', 'view-1')
    const store = useSystemViewsStore()
    store.initialize()
    expect(store.activeViewId).toBe(null)
    expect(localStorage.getItem('trinity-active-view')).toBe(null)
  })

  it('selecting a view is not written to storage', () => {
    const store = useSystemViewsStore()
    store.selectView('view-2')
    expect(store.activeViewId).toBe('view-2')
    expect(localStorage.getItem('trinity-active-view')).toBe(null)
  })

  it('entering the Dashboard again resets to All Agents', () => {
    const store = useSystemViewsStore()
    store.selectView('view-2')
    store.initialize()
    expect(store.activeViewId).toBe(null)
  })
})
