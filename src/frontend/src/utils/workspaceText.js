import { t, te } from '../i18n'

/** Known English UI phrases in the workspace, mapped to locale keys.
 *  Anything else (a person's chat title, a live tool line) stays as written. */
const PHRASES = Object.freeze({
  'New room': 'workspace.sidebar.newRoom',
  'Start a room with several agents, or with colleagues': 'workspace.sidebar.newRoomTitle',
  'No agents available yet': 'workspace.sidebar.newRoomEmpty',
  'Today': 'workspace.sidebar.today',
  'Yesterday': 'workspace.sidebar.yesterday',
  'Previous 7 days': 'workspace.sidebar.previous7',
  'Older': 'workspace.sidebar.older',
  'Main': 'workspace.chat.main',
  'New chat': 'workspace.chat.newChat',
  'Stop this turn (Esc)': 'workspace.chat.stopTurn',
  'Stop this turn': 'workspace.chat.stopTurnLabel',
  'Send': 'workspace.chat.send',
  'You asked': 'workspace.work.youAsked',
  'Handed on': 'workspace.work.handedOn',
  'Loop run': 'workspace.work.loopRun',
  'Scheduled': 'workspace.work.scheduled',
  'Room turn': 'workspace.work.roomTurn',
  'Background': 'workspace.work.background',
  'Working': 'workspace.work.working',
  'Waiting for a slot': 'workspace.work.waitingForSlot',
  'Done': 'workspace.work.done',
  'Failed': 'workspace.work.failed',
  'Timed out': 'workspace.work.timedOut',
  'Stopped by you': 'workspace.work.stoppedByYou',
  'Skipped': 'workspace.work.skipped',
  'No longer tracked': 'workspace.work.lost',
  'Unknown': 'workspace.work.unknown',
  'Show more': 'workspace.work.showMore',
  'Show less': 'workspace.work.showLess',
  'Stop': 'workspace.work.stop',
  'Stopping…': 'workspace.work.stopping',
  'Ask about it': 'workspace.work.askAboutIt',
  'Open in Work': 'workspace.work.openInWork',
  'another agent': 'workspace.work.anotherAgent',
  'Thinking': 'workspace.work.thinking',
  'Nothing is watching this any more — it may still finish, but it can\'t be followed from here.': 'workspace.work.lostWatching',
  'Steps could not be read right now.': 'workspace.work.stepsUnreadable',
  'held by another agent': 'workspace.work.heldByOther',
  'completed': 'workspace.band.completed',
  'first try': 'workspace.band.firstTry',
  'Succeeded without needing a retry': 'workspace.band.firstTryTitle',
})

export function workspaceText(phrase) {
  if (typeof phrase !== 'string' || phrase === '') return phrase
  const key = PHRASES[phrase]
  return key && te(key) ? t(key) : phrase
}
