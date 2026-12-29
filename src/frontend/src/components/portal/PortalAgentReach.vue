<template>
  <!-- trinity-enterprise#1621: what this person's seat gives them on this agent.
       Only a seat renders: true (it works in full for them) or false (the
       owner's switch is off). null — anyone else, or a value the server could
       not read — renders nothing, so a fault makes no claim either way. The
       words name no seat kind: the reach is the same for every kind that has
       it, and the Role card names the kind where there is one. With the switch
       off, turnRuns picks the second sentence: a runtime that cannot limit a
       turn refuses this person's messages, so "it works for you" would be false
       there; null says only what is known.
       trinity-enterprise#1636: ownerKeeps says the owner keeps some files and
       tools for themselves. That is true for a shared person too, so the block
       shows for them; it never says which files or tools. -->
  <section v-if="worksInFull === true || worksInFull === false || ownerKeeps === true" data-testid="portal-agent-reach">
    <h2 class="text-[11px] font-semibold uppercase tracking-wide text-gray-500 dark:text-gray-400 mb-2">Your access</h2>
    <p v-if="ownerKeeps === true && turnRuns === false" class="text-sm text-gray-600 dark:text-gray-300" data-testid="portal-agent-reach-refused">
      Its owner has kept some files and tools for themselves, and this agent cannot keep them out of a
      conversation with you. Until its owner changes that, it does not take your messages.
    </p>
    <p v-else-if="worksInFull" class="text-sm text-gray-600 dark:text-gray-300" data-testid="portal-agent-reach-full">
      You have a seat on this agent, so it works in full for you: it does for you what it does
      for its owner.<template v-if="ownerKeeps !== true"> That includes the agent's secrets, such as its .env file, even though you
      cannot open them yourself in Files.</template> Through Trinity, it cannot change its own settings,
      credentials or sharing for you: ask the agent's owner for that. It can set up a schedule for
      you here; the schedule is yours and ends with your seat.
    </p>
    <p v-else-if="worksInFull === false" class="text-sm text-gray-600 dark:text-gray-300" data-testid="portal-agent-reach-off">{{ offText }}</p>
    <p
      v-if="ownerKeeps === true && turnRuns !== false"
      class="text-sm text-gray-600 dark:text-gray-300"
      :class="worksInFull === null ? '' : 'mt-2'"
      data-testid="portal-agent-reach-kept"
    >Its owner has kept some files and tools for themselves. If you ask for one, the agent tells you.</p>
  </section>
</template>

<script setup>
import { computed } from 'vue'

// No `type: Boolean`: Vue casts an absent Boolean prop to false, which would
// render the "turned off" words for a caller that passed nothing.
const props = defineProps({
  worksInFull: { default: null, validator: (v) => v === null || typeof v === 'boolean' },
  turnRuns: { default: null, validator: (v) => v === null || typeof v === 'boolean' },
  ownerKeeps: { default: null, validator: (v) => v === null || typeof v === 'boolean' },
})

const OFF = 'You have a seat on this agent, but its owner has turned off full work for seated people here.'
const offText = computed(() => {
  if (props.turnRuns === true) {
    return `${OFF} It works for you as for anyone it is shared with: it runs only the commands its owner allows for everyone.`
  }
  if (props.turnRuns === false) {
    return `${OFF} Until the owner turns it back on, this agent does not take your messages.`
  }
  return OFF
})
</script>
