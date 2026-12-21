<template>
  <!-- trinity-enterprise#1621: what this person's seat gives them on this agent.
       Only a seat renders: true (it works in full for them) or false (the
       owner's switch is off). null — anyone else, or a value the server could
       not read — renders nothing, so a fault makes no claim either way. The
       words name no seat kind: the reach is the same for every kind that has
       it, and the Role card names the kind where there is one. -->
  <section v-if="worksInFull === true || worksInFull === false" data-testid="portal-agent-reach">
    <h2 class="text-[11px] font-semibold uppercase tracking-wide text-gray-500 dark:text-gray-400 mb-2">Your access</h2>
    <p v-if="worksInFull" class="text-sm text-gray-600 dark:text-gray-300" data-testid="portal-agent-reach-full">
      You have a seat on this agent, so it works in full for you. It can run commands, use its own
      files and the tools its owner added. That includes the agent's secrets, such as its .env file,
      even though you cannot open them yourself in Files. It cannot change its own settings,
      credentials or sharing for you: ask the agent's owner for that. It can set up a schedule for
      you here; the schedule is yours and ends with your seat.
    </p>
    <p v-else class="text-sm text-gray-600 dark:text-gray-300" data-testid="portal-agent-reach-off">
      You have a seat on this agent, but its owner has turned off full work for seated people here.
      It answers you without running commands, like anyone it is shared with.
    </p>
  </section>
</template>

<script setup>
// No `type: Boolean`: Vue casts an absent Boolean prop to false, which would
// render the "turned off" words for a caller that passed nothing.
defineProps({
  worksInFull: { default: null, validator: (v) => v === null || typeof v === 'boolean' },
})
</script>
