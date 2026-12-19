import { afterEach, describe, expect, it } from 'vitest'
import { setI18nLocale } from '@/i18n'
import { workspaceText } from '@/utils/workspaceText'

afterEach(() => setI18nLocale('en'))

describe('workspaceText', () => {
  it('keeps the English phrases the mounted tests read', () => {
    expect(workspaceText('Working')).toBe('Working')
    expect(workspaceText('You asked')).toBe('You asked')
    expect(workspaceText('Show more')).toBe('Show more')
    expect(workspaceText('Stop')).toBe('Stop')
    expect(workspaceText('Thinking')).toBe('Thinking')
    expect(workspaceText('first try')).toBe('first try')
    expect(workspaceText('New room')).toBe('New room')
    expect(workspaceText('Main')).toBe('Main')
  })

  it('leaves a live tool line and a person\'s title alone', () => {
    expect(workspaceText('Reading .../routers/agents.py')).toBe('Reading .../routers/agents.py')
    expect(workspaceText('Client requests number sequence')).toBe('Client requests number sequence')
    expect(workspaceText('')).toBe('')
    expect(workspaceText(null)).toBe(null)
  })

  it('renders the screenshot phrases in German', () => {
    setI18nLocale('de')
    expect(workspaceText('New room')).toBe('Neuer Raum')
    expect(workspaceText('Working')).toBe('Arbeitet')
    expect(workspaceText('You asked')).toBe('Du hast gefragt')
    expect(workspaceText('Show more')).toBe('Mehr anzeigen')
    expect(workspaceText('Thinking')).toBe('Denkt nach')
    expect(workspaceText('Stop')).toBe('Stopp')
    expect(workspaceText('first try')).toBe('erster Versuch')
    expect(workspaceText('completed')).toBe('abgeschlossen')
    expect(workspaceText('Main')).toBe('Haupt')
  })
})
