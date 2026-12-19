<script setup>
/**
 * "Add a step" (trinity-enterprise#1655, mockup v2 "7-new-workflow"): one
 * field where `/` and letters list the matching playbooks from the catalog —
 * kind icon, the name with the typed part marked, the agent, the description —
 * plus "A person approves". ↑↓ move over the rows that can be picked, Enter
 * adds, Esc closes. A playbook that needs a person's approval each time is
 * listed, disabled, with its sentence. The combobox anatomy of
 * BasePeopleInput, with the field classes of BaseInput.
 */
import { computed, ref, useId } from 'vue'
import { PlusIcon } from '@heroicons/vue/20/solid'
import WorkflowKindIcon from './WorkflowKindIcon.vue'
import WorkflowPerson from './WorkflowPerson.vue'
import { FIELD_CLASS, FIELD_VALID_CLASS } from '@/components/base/fieldClasses'
import { catalogEntries } from '@/views/enterprise/workflows/workflowForm'

const props = defineProps({
  catalog: { type: Object, default: null },
  approvals: { type: Boolean, default: true }, // offer "A person approves"
  placeholder: { type: String, default: 'Add a step: type / for a playbook, or “approve” for a person' },
  testid: { type: String, default: 'wf-form-add-step' },
})
const emit = defineEmits(['pick'])

const text = ref('')
const focused = ref(false)
const active = ref(-1)
const listId = `wf-form-picker-${useId()}`

const query = computed(() => text.value.trim().replace(/^\//, '').toLowerCase())
const isSlash = computed(() => text.value.trim().startsWith('/'))
const open = computed(() => focused.value && text.value.trim().length > 0)

const rows = computed(() => {
  const out = []
  if (isSlash.value || query.value) {
    for (const e of catalogEntries(props.catalog)) {
      const name = e.playbook.name
      const at = name.toLowerCase().indexOf(query.value)
      if (query.value && at < 0) continue
      out.push({
        type: 'playbook',
        agent: e.agent,
        playbook: e.playbook,
        parts: query.value ? [name.slice(0, at), name.slice(at, at + query.value.length), name.slice(at + query.value.length)] : ['', '', name],
        disabled: e.playbook.selectable === false,
      })
    }
  }
  if (props.approvals && (isSlash.value || 'approve'.startsWith(query.value) || 'a person approves'.includes(query.value))) {
    out.push({ type: 'approval', disabled: false })
  }
  return out
})
// Agents whose playbooks could not be read say why, under the list.
const unread = computed(() => (props.catalog?.agents || []).filter((a) => !a.playbooks && a.message))
const pickable = computed(() => rows.value.map((r, i) => (r.disabled ? -1 : i)).filter((i) => i >= 0))

function move(step) {
  const p = pickable.value
  if (!p.length) return
  const at = p.indexOf(active.value)
  active.value = p[(at + step + p.length) % p.length] ?? p[0]
}
function onInput(e) {
  text.value = e.target.value
  active.value = -1
  if (pickable.value.length) active.value = pickable.value[0]
}
function pick(i) {
  const r = rows.value[i]
  if (!r || r.disabled) return
  emit('pick', r.type === 'approval' ? { kind: 'approval' } : { kind: 'playbook', agent: r.agent, playbook: r.playbook })
  text.value = ''
  active.value = -1
}
function onKeydown(e) {
  if (e.key === 'ArrowDown') { e.preventDefault(); move(1) }
  else if (e.key === 'ArrowUp') { e.preventDefault(); move(-1) }
  else if (e.key === 'Enter') { e.preventDefault(); if (active.value >= 0) pick(active.value) }
  else if (e.key === 'Escape') { text.value = ''; active.value = -1 }
}
</script>

<template>
  <div class="relative">
    <label :for="listId + '-input'" class="sr-only">Add a step</label>
    <div class="relative">
      <PlusIcon v-if="!text" class="pointer-events-none absolute left-3 top-1/2 h-4 w-4 -translate-y-1/2 text-gray-400 dark:text-gray-500" aria-hidden="true" />
      <input
        :id="listId + '-input'"
        :value="text"
        type="text"
        role="combobox"
        autocomplete="off"
        aria-autocomplete="list"
        :aria-expanded="open ? 'true' : 'false'"
        :aria-controls="open ? listId : undefined"
        :aria-activedescendant="open && active >= 0 ? `${listId}-${active}` : undefined"
        :placeholder="placeholder"
        :class="[FIELD_CLASS, FIELD_VALID_CLASS, text ? 'font-mono' : 'pl-9 border-dashed']"
        :data-testid="testid"
        @input="onInput"
        @keydown="onKeydown"
        @focus="focused = true"
        @blur="focused = false"
      />
    </div>
    <div
      v-if="open"
      class="absolute left-0 right-0 z-20 mt-2 overflow-hidden rounded-lg border border-gray-200 bg-white shadow-lg dark:border-gray-700 dark:bg-gray-800"
      data-testid="wf-form-picker-list"
    >
      <ul :id="listId" role="listbox" class="max-h-80 overflow-y-auto py-1" aria-label="Playbooks">
        <li v-if="rows.some((r) => r.type === 'playbook')" class="px-4 pt-2 pb-1 text-[12px] font-[650] text-gray-500 dark:text-gray-400" role="presentation">Playbooks</li>
        <template v-for="(r, i) in rows" :key="i">
          <li v-if="r.type === 'approval' && rows.some((x) => x.type === 'playbook')" class="mt-1 border-t border-gray-200 px-4 pt-2 pb-1 text-[12px] font-[650] text-gray-500 dark:border-gray-700 dark:text-gray-400" role="presentation">Or</li>
          <li
            :id="`${listId}-${i}`"
            role="option"
            :aria-selected="active === i ? 'true' : 'false'"
            :aria-disabled="r.disabled ? 'true' : undefined"
            class="mx-1 flex min-w-0 items-center gap-3 rounded-md px-3 py-2 text-[13.5px]"
            :class="[r.disabled ? 'cursor-not-allowed opacity-60' : 'cursor-pointer', active === i ? 'bg-gray-100 dark:bg-gray-750' : '']"
            :data-testid="r.type === 'approval' ? 'wf-form-picker-approval' : 'wf-form-picker-option'"
            :data-disabled="r.disabled ? 'true' : undefined"
            @mousedown.prevent="pick(i)"
            @mouseenter="!r.disabled && (active = i)"
          >
            <template v-if="r.type === 'playbook'">
              <WorkflowKindIcon :kind="r.playbook.script ? 'script' : 'ai'" />
              <span class="w-36 flex-none truncate font-mono text-gray-500 dark:text-gray-400">/<span v-if="r.parts[0]">{{ r.parts[0] }}</span><mark class="bg-transparent font-[650] text-gray-900 dark:text-gray-100">{{ r.parts[1] }}</mark><span>{{ r.parts[2] }}</span></span>
              <WorkflowPerson :name="r.agent" class="w-24 flex-none text-gray-900 dark:text-gray-100" />
              <span class="min-w-0 flex-1 truncate text-gray-600 dark:text-gray-300" :title="r.disabled ? r.playbook.message : r.playbook.description">{{ r.disabled ? r.playbook.message : r.playbook.description }}</span>
              <span v-if="active === i" class="flex-none text-[12px] text-gray-500 dark:text-gray-400" aria-hidden="true">↵ add</span>
            </template>
            <template v-else>
              <WorkflowKindIcon kind="person" />
              <span class="text-gray-900 dark:text-gray-100">A person approves</span>
              <span class="truncate text-gray-500 dark:text-gray-400">· the run waits here for a yes or a no</span>
            </template>
          </li>
        </template>
        <li v-if="!rows.length" class="px-4 py-3 text-[13px] text-gray-500 dark:text-gray-400" role="presentation" data-testid="wf-form-picker-none">No playbook matches “{{ text.trim() }}”.</li>
      </ul>
      <p v-for="a in unread" :key="a.name" class="border-t border-gray-200 px-4 py-2 text-[12.5px] text-gray-500 dark:border-gray-700 dark:text-gray-400" data-testid="wf-form-picker-unread">
        {{ a.name }}: {{ a.message }}
      </p>
    </div>
  </div>
</template>
