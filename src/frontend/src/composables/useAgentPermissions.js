import { ref, computed } from 'vue'

/**
 * Composable for agent-to-agent permissions (Phase 9.10)
 * Manages which agents can communicate with this agent
 */
export function useAgentPermissions(agentRef, agentsStore) {
  const availableAgents = ref([])
  const permissionsLoading = ref(false)
  const permissionsSaving = ref(false)
  const permissionsDirty = ref(false)
  const permissionsMessage = ref(null)
  // trinity#4577: the names granted as of the last load or successful save. A
  // row the agent's owner cannot open (`owner_has_access === false`) may be
  // kept or removed but not newly granted — the backend refuses that — so
  // whether it is "granted" decides whether its checkbox can be ticked.
  const savedPermitted = ref(new Set())

  const permittedAgentsCount = computed(() =>
    availableAgents.value.filter(a => a.permitted).length
  )

  const loadPermissions = async () => {
    if (!agentRef.value) return

    permissionsLoading.value = true
    permissionsMessage.value = null

    try {
      const response = await agentsStore.getAgentPermissions(agentRef.value.name)
      availableAgents.value = response.available_agents || []
      savedPermitted.value = new Set(availableAgents.value.filter(a => a.permitted).map(a => a.name))
      permissionsDirty.value = false
    } catch (err) {
      console.error('Failed to load permissions:', err)
      permissionsMessage.value = {
        type: 'error',
        text: err.response?.data?.detail || 'Failed to load permissions'
      }
    } finally {
      permissionsLoading.value = false
    }
  }

  const savePermissions = async () => {
    if (!agentRef.value || !permissionsDirty.value) return

    permissionsSaving.value = true
    permissionsMessage.value = null

    const permittedAgentNames = availableAgents.value
      .filter(a => a.permitted)
      .map(a => a.name)

    try {
      await agentsStore.setAgentPermissions(agentRef.value.name, permittedAgentNames)
      savedPermitted.value = new Set(permittedAgentNames)
      permissionsDirty.value = false
      permissionsMessage.value = {
        type: 'success',
        text: `Permissions saved (${permittedAgentNames.length} agents allowed)`
      }
      setTimeout(() => { permissionsMessage.value = null }, 3000)
    } catch (err) {
      console.error('Failed to save permissions:', err)
      permissionsMessage.value = {
        type: 'error',
        text: err.response?.data?.detail || 'Failed to save permissions'
      }
    } finally {
      permissionsSaving.value = false
    }
  }

  /** The agent's owner cannot open this target, so the edge has no effect. */
  const ownerCannotUse = (a) => a.owner_has_access === false

  /** Not granted, and the owner cannot open it: it cannot be granted. */
  const cannotGrant = (a) => ownerCannotUse(a) && !savedPermitted.value.has(a.name)

  /** Already granted, but the owner cannot open it. */
  const grantedWithoutEffect = (a) => ownerCannotUse(a) && savedPermitted.value.has(a.name)

  const allowAllAgents = () => {
    availableAgents.value.forEach(a => { if (!cannotGrant(a)) a.permitted = true })
    permissionsDirty.value = true
  }

  const allowNoAgents = () => {
    availableAgents.value.forEach(a => { a.permitted = false })
    permissionsDirty.value = true
  }

  const markDirty = () => {
    permissionsDirty.value = true
  }

  return {
    availableAgents,
    permissionsLoading,
    permissionsSaving,
    permissionsDirty,
    permissionsMessage,
    permittedAgentsCount,
    loadPermissions,
    savePermissions,
    allowAllAgents,
    allowNoAgents,
    markDirty,
    cannotGrant,
    grantedWithoutEffect
  }
}
