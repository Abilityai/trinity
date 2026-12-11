import { ref, shallowRef } from 'vue'
import axios from 'axios'
import { readStoredToken } from './platformSession'
import { useAgentsStore } from '../stores/agents'
import { useNetworkStore } from '../stores/network'
import { useNotificationsStore } from '../stores/notifications'
import { useOperatorQueueStore } from '../stores/operatorQueue'
import { useExecutionsStore } from '../stores/executions'
import { useLoopsStore } from '../stores/loops'
import { usePortalLoopsStore } from '../stores/portalLoops'
import { usePortalRailFeedsStore } from '../stores/portalRailFeeds'
import { usePortalWorkStore } from '../stores/portalWork'
import { useReportsStore, useFleetReportsStore } from '../stores/reports'
import { useRoomsStore } from '../stores/rooms'
import { useSkillsStore } from '../stores/skills'
import { useClientPortalStore } from '../stores/clientPortal'
import { usePortalProgressStore } from '../stores/portalProgress'
import { useWorkflowsStore } from '../stores/workflows'
import { useAuthStore } from '../stores/auth'
import { isWorkspaceOnlyRole } from './workspaceOnly'
import { socketActionFor } from './socketSession'

// shallowRef: the handlers below compare `ws.value` with their own socket, and
// a deep ref would hand back a reactive proxy that never equals it (#3445).
const ws = shallowRef(null)
const isConnected = ref(false)
// #306 Redis Streams reconnect replay: track the last Redis stream id we saw
// so a brief disconnect replays missed events rather than dropping them.
let lastEventId = null

// #3445: the socket follows the platform session (`socketActionFor`, shared
// with the Dashboard's socket). `generation` is bumped by every deliberate
// `disconnect()`, so a ticket still being minted and a close event from a
// socket already let go of both find out they belong to a session that is over;
// `disconnect()` also cancels a pending retry. `socketToken` is the platform
// token the socket was opened for, which is how a changed token is told apart;
// `connect()` records it once a ticket is on its way, never before.
let generation = 0
let minting = null
let retryTimer = null
let socketToken = null

function scheduleReconnect(connect) {
  clearTimeout(retryTimer)
  retryTimer = setTimeout(() => {
    retryTimer = null
    connect()
  }, 5000)
}

// #550: mint a fresh single-use ticket immediately before each connect.
// Tickets are 30s TTL and consumed on use, so reconnects always re-fetch.
async function fetchWsTicket() {
  const { data } = await axios.post('/api/ws/ticket')
  return data.ticket
}

/**
 * Drop the open socket so it reconnects with a fresh ticket (trinity-enterprise#837).
 * The server fixes a socket's scope (its agents, its kinds, its fields) when it
 * connects, so after a role change only a reconnect picks up the new one. Any
 * close code other than 4001 schedules that reconnect.
 */
export function reconnectWebSocket() {
  if (ws.value) ws.value.close(4000, 'scope changed')
}

export function useWebSocket() {
  const agentsStore = useAgentsStore()
  const networkStore = useNetworkStore()
  const notificationsStore = useNotificationsStore()
  const operatorQueueStore = useOperatorQueueStore()
  const executionsStore = useExecutionsStore()
  const roomsStore = useRoomsStore()
  const loopsStore = useLoopsStore()
  const portalLoopsStore = usePortalLoopsStore()
  const portalRailFeedsStore = usePortalRailFeedsStore()
  const portalWorkStore = usePortalWorkStore()
  const reportsStore = useReportsStore()
  const fleetReportsStore = useFleetReportsStore()
  const skillsStore = useSkillsStore()
  const clientPortalStore = useClientPortalStore()
  const portalProgressStore = usePortalProgressStore()
  const workflowsStore = useWorkflowsStore()
  const authStore = useAuthStore()

  const connect = async () => {
    // One socket, and one ticket being minted for it at a time.
    if (ws.value || minting === generation) return

    const token = readStoredToken()
    if (!token) {
      console.log('WebSocket: No auth token, skipping connection')
      return
    }

    const gen = generation
    minting = gen
    // Recorded here, where the socket actually starts — not in `followToken`,
    // where a token whose socket could not start (nothing stored yet) would
    // read as "open for this token" and its next call would do nothing.
    socketToken = token
    let ticket
    try {
      ticket = await fetchWsTicket()
    } catch (err) {
      if (minting === gen) minting = null
      if (gen !== generation) return
      console.error('WebSocket: failed to mint ticket, retrying in 5s', err)
      scheduleReconnect(connect)
      return
    }
    if (minting === gen) minting = null
    // #3445: the session this ticket was minted for ended while it was minted.
    if (gen !== generation) return

    let wsUrl = `${window.location.protocol === 'https:' ? 'wss:' : 'ws:'}//${window.location.host}/ws?ticket=${encodeURIComponent(ticket)}`
    if (lastEventId) {
      wsUrl += `&last-event-id=${encodeURIComponent(lastEventId)}`
    }
    const socket = new WebSocket(wsUrl)
    ws.value = socket

    // #3445: each handler answers for its OWN socket only. A socket let go of
    // (a sign-out, a new session) still delivers its close event later, and
    // must not null the socket that replaced it or schedule a second one.
    socket.onopen = () => {
      if (ws.value !== socket) return
      isConnected.value = true
      console.log('WebSocket connected')
    }

    socket.onmessage = (event) => {
      if (ws.value !== socket) return
      try {
        const data = JSON.parse(event.data)
        if (data._eid) {
          lastEventId = data._eid
        }
        handleMessage(data)
      } catch (error) {
        console.error('Failed to parse WebSocket message:', error)
      }
    }

    socket.onclose = (event) => {
      if (ws.value !== socket) return
      isConnected.value = false
      ws.value = null
      // Don't reconnect on auth rejection (code 4001)
      if (event.code === 4001) {
        console.log('WebSocket: Authentication rejected, not reconnecting')
        return
      }
      console.log('WebSocket disconnected')
      // Attempt to reconnect after 5 seconds (a dropped connection, or
      // `reconnectWebSocket`'s rescope)
      scheduleReconnect(connect)
    }

    socket.onerror = (error) => {
      console.error('WebSocket error:', error)
    }
  }

  // Deliberate: the session this socket belonged to is over (#3445). Nothing
  // reconnects behind it — no retry timer, no ticket in flight, no close
  // handler — and the replay cursor goes too, since it is the old session's.
  const disconnect = () => {
    generation += 1
    minting = null
    clearTimeout(retryTimer)
    retryTimer = null
    socketToken = null
    lastEventId = null
    const socket = ws.value
    ws.value = null
    isConnected.value = false
    if (socket) socket.close(1000, 'session ended')
  }

  /**
   * Keep the socket on the platform session `token` (#3445): `App.vue`
   * watches the store's token and hands each value here.
   */
  const followToken = (token) => {
    const action = socketActionFor({ socketToken, token })
    if (action === 'disconnect' || action === 'reconnect') disconnect()
    if (action === 'connect' || action === 'reconnect') connect()
    return action
  }

  const handleMessage = (data) => {
    // trinity-enterprise#837: the server sends a Workspace-only member's socket
    // only the kinds the Workspace reads (`WORKSPACE_WS_EVENT_TYPES`,
    // services/ws_identity_service.py — a Workspace consumer added below for a
    // new kind goes there too, or a `user` never receives it). This gate is the
    // second layer: the OPERATOR stores never follow that stream — every
    // refetch below would 403 `workspace_only`. The Workspace stores do.
    const operatorStores = !isWorkspaceOnlyRole(authStore.user?.role)
    // #306 reconnect replay: server signals "your last-event-id was trimmed,
    // full-refetch to rehydrate." Clear the cursor so the next reconnect
    // starts live and refetch anything event-driven.
    if (data.type === 'resync_required') {
      console.warn('[WebSocket] resync_required:', data.reason)
      lastEventId = null
      if (operatorStores) {
        try { agentsStore.fetchAgents && agentsStore.fetchAgents() } catch (_) {}
        try { notificationsStore.fetchPendingCount && notificationsStore.fetchPendingCount() } catch (_) {}
      }
      // ent#1175: a Workspace store — the progress card re-reads too.
      try { portalProgressStore.refetchAll() } catch (_) {}
      return
    }
    switch (data.event) {
      case 'agent_created':
        // Add to list (createAgent() no longer pushes to avoid race conditions)
        // Still check for duplicates in case of reconnection/replay
        if (!agentsStore.agents.find(a => a.name === data.data.name)) {
          agentsStore.agents.push(data.data)
        }
        break
      case 'agent_deleted':
        agentsStore.agents = agentsStore.agents.filter(a => a.name !== data.data.name)
        break
      case 'agent_started':
        agentsStore.updateAgentStatus(data.data.name, 'running')
        break
      case 'agent_stopped':
        agentsStore.updateAgentStatus(data.data.name, 'stopped')
        break
      case 'agent_label_changed': {
        // ent#181: reflect a label change made on another client. The slug
        // (name) never moves, so this is a pure re-render, no list mutation.
        const target = agentsStore.agents.find(a => a.name === data.data.name)
        if (target) target.display_label = data.data.display_label
        break
      }
      case 'workflow_changed':
        // A thin trigger (ids only, #918): the workflow screens re-read through their own route.
        if (operatorStores) workflowsStore.onWorkflowChanged(data.data)
        break
      case 'agent_notification':
        if (!operatorStores) break
        // Real-time notification from an agent
        // The WebSocket event contains: notification_id, agent_name, notification_type, title, priority, category, timestamp
        // We update the pending count and can add to list if we have full details
        notificationsStore.fetchPendingCount()
        // If we have enough data, we can add a partial notification
        if (data.notification_id && data.agent_name && data.title) {
          notificationsStore.addNotification({
            id: data.notification_id,
            agent_name: data.agent_name,
            notification_type: data.notification_type || 'info',
            title: data.title,
            priority: data.priority || 'normal',
            category: data.category || null,
            status: 'pending',
            created_at: data.timestamp || new Date().toISOString(),
            message: null,
            metadata: null,
          })
        }
        break
      default:
        // Handle events keyed by 'type' instead of 'event'
        if (operatorStores && (data.type === 'operator_queue_new' || data.type === 'operator_queue_responded' || data.type === 'operator_queue_cancelled' || data.type === 'operator_queue_acknowledged' || data.type === 'operator_queue_cleared' || data.type === 'operator_queue_sync')) {
          operatorQueueStore.handleWebSocketEvent(data)
        }
        // #1017: bulk dismiss by an operator — refresh badge + loaded list
        if (operatorStores && data.type === 'notifications_cleared') {
          notificationsStore.fetchPendingCount()
          notificationsStore.fetchNotifications()
        }
        if (data.type === 'agent_activity') {
          if (operatorStores) executionsStore.handleWebSocketEvent(data)
          // ent#955: the fleet store's WS-driven `workingState` (the agent
          // header's capacity bars, the dashboard tile's "working" chip) used
          // to update only through the store's OWN socket, which the Dashboard
          // opens on mount and closes on unmount — so on the agent page a
          // 10-second task never lit the bars. This app-wide socket carries
          // the same `agent_activity` events; feed them through.
          if (operatorStores) networkStore.handleActivityStatusChange(data)
          // ent#475: a TERMINAL activity on a Workspace participant means it
          // may have rewritten a canvas or shared a file — the rail's feed
          // store re-reads (debounced) through the access-controlled routes.
          // No-op unless the rail is scoped to that agent.
          portalRailFeedsStore.handleWebSocketEvent(data)
          // ent#525: the Work feed re-reads on a participant's activity —
          // started AND terminal, so *Now* cold-starts when a schedule or a
          // loop begins in an idle chat. Debounced in the store.
          portalWorkStore.handleWebSocketEvent(data)
        }
        // #1106: loop progress events (broadcast fleet-wide, keyed by type).
        // The store filters by the agent currently shown in LoopsPanel.
        if (data.type === 'loop_run_completed' || data.type === 'loop_completed') {
          if (operatorStores) loopsStore.handleWebSocketEvent(data)
          // ent#458: the Workspace panel is a second consumer of the same
          // fleet-wide broadcast, scoped to the chat's participants instead of
          // the agent on Agent Detail. Two stores, one event — the
          // reportsStore + fleetReportsStore shape above. Each is a no-op when
          // its surface is not mounted.
          portalLoopsStore.handleWebSocketEvent(data)
          // ent#475: a loop run on a participant is the other moment a canvas
          // or file may have changed — same thin trigger, third consumer.
          portalRailFeedsStore.handleWebSocketEvent(data)
          portalWorkStore.handleWebSocketEvent(data)   // ent#525: loop runs are one execution kind
        }
        // #2703: a skill was assigned / unassigned / synced on an agent — a
        // THIN trigger ({type, agent_name}, no names: the #918 rule). Two
        // consumers: the skills store ticks the agent so Agent Detail's
        // playbook lists refetch through `/playbooks`; the Workspace store
        // re-hydrates that agent's briefing (hint cards + `/` typeahead)
        // through `/briefings`. Each is a no-op when its surface is not
        // showing that agent.
        if (data.type === 'agent_skills_changed' && data.agent_name) {
          if (operatorStores) skillsStore.noteSkillsChanged(data.agent_name)
          clientPortalStore.revalidateBriefing(data.agent_name)
        }
        // #4537: a reply landed in an agent chat session (thin trigger: ids
        // only). The open ChatPanel refetches that session over REST; a no-op
        // when it shows another session or is mid-turn.
        if (data.type === 'chat_response_ready' && data.agent_name) {
          agentsStore.noteChatReply(data.agent_name, data.chat_session_id)
        }
        // #918: agent report thin trigger (broadcast fleet-wide, keyed by type).
        // The agent store filters by the agent on screen; the fleet store does a
        // guarded refresh. Each is a no-op when its panel isn't mounted.
        if (data.type === 'agent_report') {
          reportsStore.handleWebSocketEvent(data)
          fleetReportsStore.handleWebSocketEvent(data)
        }
        // ent#170: shared-session (room) events. Thin payloads (room_id + seq /
        // state / stop_reason); the store filters to the room on screen and
        // refetches over REST (#918 pattern). No-op when Sessions isn't mounted.
        if (data.type === 'room_message' || data.type === 'room_participant_state' || data.type === 'room_closed') {
          roomsStore.handleWebSocketEvent(data)
        }
        // ent#1175: member onboarding progress card — live step updates.
        if (data.type === 'member_progress_update') {
          portalProgressStore.handleWebSocketEvent(data)
        }
        break
    }
  }

  return {
    connect,
    disconnect,
    followToken,
    isConnected
  }
}
