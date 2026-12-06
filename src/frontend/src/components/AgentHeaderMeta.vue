<template>
  <!--
    trinity-enterprise#950 — the agent header's second line: the bound GitHub
    repository with its git state at a glance, then the tags. Pull / Push /
    Refresh stay on the Git tab; the full tag editor stays in Settings ›
    General as well (this opens the same TagsEditor in a dialog).

    The line is ALWAYS rendered at a reserved height (principles 4 and 6):
    git status and tags arrive after first paint, and a line that appeared
    with them would push the tab strip down on every agent page load. Below
    `sm` the repo and the tags wrap onto two lines, so two are reserved there.
    Neither set grows the line (principle 30): one repo, at most
    MAX_CHIPS tag chips plus a counted "+N", every label truncated.
  -->
  <!-- ent#955 split the line in two homes: the header's settings row renders
       it tags-only (`show-repo=false`) and its GitHub row repo-only
       (`show-tags=false`); both halves together keep ent#950's one line. The
       reserved height belongs to the combined line (two rows below `sm`);
       a single half reserves one row. -->
  <div
    class="flex flex-wrap items-center gap-x-3 gap-y-1 min-w-0"
    :class="showRepo && showTags
      ? 'mt-2 min-h-[3.25rem] sm:min-h-[1.5rem]'
      : showTags
        ? 'min-h-[1.5rem] flex-1 min-w-[8rem]'
        : 'min-h-[1.5rem]'"
    :data-testid="showRepo ? 'agent-header-meta' : 'agent-header-meta-tags'"
  >
    <!-- Repository. Two inner groups so the counts can drop to their own
         line instead of crushing the name: at 375px the header has ~184px of
         content width and the worded badges alone need ~218px (the first CI
         run of e2e/agent-header.spec.js measured the name at zero width).
         Below `sm` the branch hides and each count shows as glyph + number;
         the words return at `sm` and always live in the tooltip. -->
    <div v-if="showRepo && repo" class="flex flex-wrap items-center gap-x-1.5 gap-y-1 min-w-0 max-w-full text-[12.5px]" data-testid="agent-header-repo">
      <div class="flex items-center gap-1.5 min-w-0 max-w-full">
        <GitHostIcon class="w-3.5 h-3.5 shrink-0 text-gray-600 dark:text-gray-400" :provider="gitProvider" />
        <a
          v-if="repo.href"
          :href="repo.href"
          target="_blank"
          rel="noopener noreferrer"
          class="truncate min-w-[4rem] max-w-[14rem] font-medium text-action-primary-700 hover:text-action-primary-800 dark:text-action-primary-300 dark:hover:text-action-primary-200 hover:underline"
          :title="`Open ${repo.label}`"
        >{{ repo.label }}</a>
        <span v-else class="truncate min-w-[4rem] max-w-[14rem] font-medium text-gray-900 dark:text-gray-100" :title="repo.label">{{ repo.label }}</span>
        <code
          v-if="gitStatus.branch"
          class="hidden sm:inline truncate max-w-[10rem] font-mono text-gray-600 dark:text-gray-400"
          :title="`Branch ${gitStatus.branch}`"
          data-testid="agent-header-branch"
        >{{ gitStatus.branch }}</code>
        <!-- The last commit, as the pre-#3798 git row showed it (ent#955) -->
        <code
          v-if="gitStatus.last_commit?.short_sha"
          class="hidden sm:inline shrink-0 font-mono text-gray-600 dark:text-gray-400"
          :title="`Commit: ${gitStatus.last_commit.message || ''}\nAuthor: ${gitStatus.last_commit.author || ''}\nDate: ${gitStatus.last_commit.date || ''}`"
          data-testid="agent-header-commit"
        >{{ gitStatus.last_commit.short_sha }}</code>
      </div>
      <div class="flex items-center gap-1 shrink-0">
        <BaseBadge
          v-if="gitChangesCount > 0"
          variant="warning"
          size="sm"
          class="tabular-nums"
          :title="`${gitChangesCount} changed file(s) not yet pushed — Push is on the Git tab`"
          :aria-label="`${gitChangesCount} changed`"
          data-testid="agent-header-git-changes"
        ><span class="sm:hidden" aria-hidden="true">±</span>{{ gitChangesCount }}<span class="hidden sm:inline"> changed</span></BaseBadge>
        <BaseBadge
          v-if="ahead > 0"
          variant="warning"
          size="sm"
          class="tabular-nums"
          :title="`${ahead} commit(s) not yet on ${hostLabel} — Push is on the Git tab`"
          :aria-label="`${ahead} ahead`"
          data-testid="agent-header-git-ahead"
        ><span class="sm:hidden" aria-hidden="true">↑</span>{{ ahead }}<span class="hidden sm:inline"> ahead</span></BaseBadge>
        <BaseBadge
          v-if="gitBehind > 0"
          variant="info"
          size="sm"
          class="tabular-nums"
          :title="`${gitBehind} commit(s) on ${hostLabel} not pulled yet — Pull is on the Git tab`"
          :aria-label="`${gitBehind} behind`"
          data-testid="agent-header-git-behind"
        ><span class="sm:hidden" aria-hidden="true">↓</span>{{ gitBehind }}<span class="hidden sm:inline"> behind</span></BaseBadge>
        <BaseBadge
          v-if="gitChangesCount === 0 && ahead === 0 && gitBehind === 0"
          variant="neutral"
          size="sm"
          title="Nothing to push or pull"
          data-testid="agent-header-git-insync"
        >in sync</BaseBadge>
      </div>
    </div>

    <!-- Tags -->
    <div v-if="showTags && (tags.length || canEdit)" class="flex items-center gap-1 min-w-0" data-testid="agent-header-tags">
      <BaseBadge
        v-for="tag in shownTags"
        :key="tag"
        variant="purple"
        size="sm"
        class="max-w-[8rem] min-w-0"
        :title="`#${tag}`"
        data-testid="agent-header-tag"
      ><!-- BaseBadge is inline-flex, so the ellipsis needs a block child. --><span class="truncate">#{{ tag }}</span></BaseBadge>
      <button
        v-if="hiddenCount > 0"
        type="button"
        class="shrink-0 rounded-full px-1.5 text-[11px] font-medium tabular-nums text-gray-600 hover:bg-gray-100 dark:text-gray-300 dark:hover:bg-gray-750 focus:outline-none focus-visible:ring-2 focus-visible:ring-action-primary-500/40"
        :title="`${hiddenCount} more tag(s): ${hiddenTags.map(t => '#' + t).join(' ')}`"
        :aria-label="`Show all ${tags.length} tags`"
        aria-haspopup="dialog"
        :aria-expanded="editorOpen ? 'true' : 'false'"
        data-testid="agent-header-tags-more"
        @click="editorOpen = true"
      >+{{ hiddenCount }}</button>
      <button
        v-if="canEdit"
        type="button"
        class="shrink-0 inline-flex items-center gap-0.5 rounded-full px-1.5 py-0.5 text-[11px] font-medium text-gray-600 hover:bg-gray-100 dark:text-gray-300 dark:hover:bg-gray-750 focus:outline-none focus-visible:ring-2 focus-visible:ring-action-primary-500/40"
        :title="tags.length ? 'Edit tags' : 'Add a tag'"
        :aria-label="tags.length ? 'Edit tags' : 'Add a tag'"
        aria-haspopup="dialog"
        :aria-expanded="editorOpen ? 'true' : 'false'"
        data-testid="agent-header-tags-edit"
        @click="editorOpen = true"
      >
        <svg class="w-3 h-3" fill="none" stroke="currentColor" viewBox="0 0 24 24" aria-hidden="true">
          <path v-if="tags.length" stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M15.232 5.232l3.536 3.536M9 13l6.232-6.232a2.5 2.5 0 113.536 3.536L12.536 16.536 9 17l.464-3.536z" />
          <path v-else stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M12 4v16m8-8H4" />
        </svg>
        <span v-if="!tags.length">Add tag</span>
      </button>
    </div>

    <BaseModal
      v-if="showTags"
      v-model="editorOpen"
      aria-label="Agent tags"
      panel-class="relative w-full max-w-sm rounded-lg bg-white p-4 shadow-xl dark:bg-gray-800"
    >
      <h2 class="text-[14px] font-semibold text-gray-900 dark:text-gray-100 mb-3">Tags</h2>
      <!-- Esc in the tag input cancels the input only; Esc anywhere else in
           the dialog closes it (BaseModal). Without this one key did both. -->
      <div @keydown.escape="stopEscInInput">
        <TagsEditor
          :model-value="tags"
          :editable="canEdit"
          :all-tags="allTags"
          @update:model-value="$emit('update-tags', $event)"
          @add="$emit('add-tag', $event)"
          @remove="$emit('remove-tag', $event)"
        />
      </div>
      <div class="mt-4 flex justify-end">
        <BaseButton variant="secondary" size="sm" @click="editorOpen = false">Done</BaseButton>
      </div>
    </BaseModal>
  </div>
</template>

<script setup>
import { computed, ref } from 'vue'
import BaseBadge from './base/BaseBadge.vue'
import BaseButton from './base/BaseButton.vue'
import BaseModal from './base/BaseModal.vue'
import TagsEditor from './TagsEditor.vue'
import GitHostIcon from './GitHostIcon.vue'
import { repoFromRemote } from '../utils/gitRemote'
import { gitProviderLabel, resolveGitProvider } from '../utils/gitProvider'

const MAX_CHIPS = 2

const props = defineProps({
  canEdit: { type: Boolean, default: false },
  // The live `GET /api/agents/{name}/git/status` payload AgentDetail already
  // polls (useGitSync). `hasGitSync` is hard-coded true there, so the bound-
  // repo signal is the payload itself: git enabled AND an origin to name.
  gitStatus: { type: Object, default: null },
  gitChangesCount: { type: Number, default: 0 },
  gitBehind: { type: Number, default: 0 },
  tags: { type: Array, default: () => [] },
  allTags: { type: Array, default: () => [] },
  // ent#955: which half of the line to render (both by default).
  showRepo: { type: Boolean, default: true },
  showTags: { type: Boolean, default: true },
})

defineEmits(['update-tags', 'add-tag', 'remove-tag'])

const editorOpen = ref(false)

const repo = computed(() => {
  if (!props.gitStatus?.git_enabled) return null
  return repoFromRemote(props.gitStatus.remote_url)
})

// GitHub or GitLab: the mark beside the repo and the host named in the tooltips.
const gitProvider = computed(() => resolveGitProvider({
  provider: props.gitStatus?.provider,
  remoteUrl: props.gitStatus?.remote_url,
}))
const hostLabel = computed(() => gitProviderLabel(gitProvider.value))

// What a push would send is two different units — changed files and commits
// not yet on GitHub (the pair `useGitSync.gitHasChanges` lights Push for) — so
// they are two badges: one summed number would count neither.
const ahead = computed(() => props.gitStatus?.ahead || 0)

const shownTags = computed(() => props.tags.slice(0, MAX_CHIPS))
const hiddenTags = computed(() => props.tags.slice(MAX_CHIPS))
const hiddenCount = computed(() => hiddenTags.value.length)

function stopEscInInput(event) {
  if (event.target?.tagName === 'INPUT') event.stopPropagation()
}
</script>
