<template>
  <svg
    viewBox="0 0 24 24"
    fill="currentColor"
    :role="title ? 'img' : null"
    :aria-hidden="title ? null : 'true'"
    :aria-label="title || null"
    :data-provider="resolved"
  >
    <path v-if="resolved === 'gitlab'" :d="GITLAB_PATH" />
    <path v-else :d="GITHUB_PATH" />
  </svg>
</template>

<script setup>
// The git host's mark: GitHub's octocat or GitLab's tanuki, one path each,
// `currentColor` so the caller's ink class colours it. Size and colour come
// from the caller's class exactly as on the inline SVGs this replaces (the
// <svg> is the single root, so class and attrs fall through). Decorative by
// default — the repo label beside it names the host; pass `title` when the
// mark stands alone.
import { computed } from 'vue'
import { resolveGitProvider } from '../utils/gitProvider'

const props = defineProps({
  // 'github' | 'gitlab'; anything else falls back to GitHub.
  provider: { type: String, default: null },
  // Host hint for a payload without `provider` (an older backend).
  remoteUrl: { type: String, default: null },
  title: { type: String, default: null },
})

const resolved = computed(() => resolveGitProvider({ provider: props.provider, remoteUrl: props.remoteUrl }))

const GITHUB_PATH = 'M12 0c-6.626 0-12 5.373-12 12 0 5.302 3.438 9.8 8.207 11.387.599.111.793-.261.793-.577v-2.234c-3.338.726-4.033-1.416-4.033-1.416-.546-1.387-1.333-1.756-1.333-1.756-1.089-.745.083-.729.083-.729 1.205.084 1.839 1.237 1.839 1.237 1.07 1.834 2.807 1.304 3.492.997.107-.775.418-1.305.762-1.604-2.665-.305-5.467-1.334-5.467-5.931 0-1.311.469-2.381 1.236-3.221-.124-.303-.535-1.524.117-3.176 0 0 1.008-.322 3.301 1.23.957-.266 1.983-.399 3.003-.404 1.02.005 2.047.138 3.006.404 2.291-1.552 3.297-1.23 3.297-1.23.653 1.653.242 2.874.118 3.176.77.84 1.235 1.911 1.235 3.221 0 4.609-2.807 5.624-5.479 5.921.43.372.823 1.102.823 2.222v3.293c0 .319.192.694.801.576 4.765-1.589 8.199-6.086 8.199-11.386 0-6.627-5.373-12-12-12z'
// The GitLab tanuki, single-colour form.
const GITLAB_PATH = 'm23.6004 9.5927-.0337-.0862L20.3.9814a.851.851 0 0 0-.3362-.405.8748.8748 0 0 0-.9997.0539.8748.8748 0 0 0-.29.4399l-2.2055 6.748H7.5375l-2.2057-6.748a.8573.8573 0 0 0-.29-.4412.8748.8748 0 0 0-.9997-.0537.8585.8585 0 0 0-.3362.4049L.4332 9.5015l-.0325.0862a6.0657 6.0657 0 0 0 2.0119 7.0105l.0113.0087.03.0213 4.976 3.7264 2.462 1.8633 1.4995 1.1321a1.0085 1.0085 0 0 0 1.2197 0l1.4995-1.1321 2.4619-1.8633 5.006-3.7489.0125-.01a6.0682 6.0682 0 0 0 2.0094-7.003z'
</script>
