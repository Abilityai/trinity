import { afterEach, describe, expect, it } from 'vitest'
import { setI18nLocale } from '../../src/i18n'
import { notificationTitle } from '../../src/utils/notificationText'

describe('notification titles', () => {
  afterEach(() => setI18nLocale('en'))

  it('keeps the English monitoring title when the locale is English', () => {
    expect(notificationTitle('Agent ottmar-leitfeld heartbeat lost')).toBe('Agent ottmar-leitfeld heartbeat lost')
  })

  it('shows the known heartbeat title in German', () => {
    setI18nLocale('de')
    expect(notificationTitle('Agent ottmar-leitfeld heartbeat lost')).toBe('Heartbeat von ottmar-leitfeld verloren')
    expect(notificationTitle('Agent bob-bauleiter heartbeat recovered')).toBe('Heartbeat von bob-bauleiter wieder da')
  })

  it('leaves unknown titles untouched', () => {
    setI18nLocale('de')
    expect(notificationTitle('Custom note from the agent')).toBe('Custom note from the agent')
  })
})
