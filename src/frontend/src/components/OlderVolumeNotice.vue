<!--
  OlderVolumeNotice.vue (#1669)

  Docker cannot rename a volume. An agent renamed before #1669 was given a new,
  empty folder volume, and its earlier files stayed in the old one. Nothing is
  copied for it, so the owner is told where those files are. The list comes from
  the backend and is empty for anyone who does not manage the agent.
-->
<template>
  <div
    v-if="volumes.length"
    class="rounded-md border border-status-warning-300 bg-status-warning-50 p-3 text-sm dark:border-status-warning-700 dark:bg-status-warning-900/30"
    data-testid="older-volume-notice"
  >
    <p class="font-medium text-status-warning-700 dark:text-status-warning-300">
      Files from before this agent was renamed are not in this folder
    </p>
    <p class="mt-0.5 text-xs text-gray-600 dark:text-gray-300">
      They were not lost. They are still in
      <template v-for="(volume, index) in volumes" :key="volume">
        <span v-if="index > 0">, </span>
        <code class="rounded bg-gray-100 px-1 py-0.5 font-mono dark:bg-gray-700">{{ volume }}</code>
      </template>
      on the host. An administrator of this instance can copy them back.
    </p>
  </div>
</template>

<script setup>
defineProps({
  // Docker volume names, oldest first.
  volumes: { type: Array, default: () => [] },
})
</script>
