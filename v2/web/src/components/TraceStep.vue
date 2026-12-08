<script setup>
// Один шаг трейса: этап, действие, арифметика, входы и выходы, отсеянные кандидаты.
import { computed } from 'vue'

const props = defineProps({
  step: { type: Object, required: true },
  names: { type: Object, default: () => ({}) },
  highlight: { type: Number, default: null },
  open: { type: Boolean, default: false },
})

const STAGES = {
  normalize: 'бриф',
  skeleton: 'скелет',
  reserve: 'резерв',
  target: 'цели',
  feasibility: 'достижимость',
  allocate: 'аллокация',
  fill: 'заполнение',
  reconcile: 'reconcile',
  invariants: 'инварианты',
}

const details = computed(() => {
  const { inputs, outputs } = props.step
  const pick = (object) => Object.entries(object ?? {}).filter(([, value]) => value !== null && value !== '')
  return { inputs: pick(inputs), outputs: pick(outputs) }
})

function show(value) {
  if (Array.isArray(value)) return value.join(' · ')
  if (value && typeof value === 'object') return JSON.stringify(value)
  return String(value)
}
</script>

<template>
  <details class="trace-step" :open="open">
    <summary>
      <span class="badge text-bg-light border me-1">{{ STAGES[step.stage] ?? step.stage }}</span>
      <span class="fw-semibold">{{ step.action }}</span>
      <code v-if="step.slot" class="ms-1">{{ step.slot }}</code>
      <span v-if="step.math" class="text-secondary ms-1">— {{ step.math }}</span>
    </summary>
    <div class="ps-3 pt-1">
      <div v-for="[key, value] in details.inputs" :key="`i-${key}`" class="rules-hint">
        <span class="text-secondary">{{ key }}:</span> {{ show(value) }}
      </div>
      <div v-for="[key, value] in details.outputs" :key="`o-${key}`" class="rules-hint">
        <span class="text-secondary">→ {{ key }}:</span> {{ show(value) }}
        <span v-if="key === 'item_id' && names[value]" class="text-secondary">({{ names[value] }})</span>
      </div>
      <details v-if="step.rejected.length" class="rules-hint mt-1">
        <summary class="text-secondary">
          отсеяно {{ step.inputs.rejected_total ?? step.rejected.length }}
        </summary>
        <div v-for="item in step.rejected" :key="item.item_id"
             :class="{ 'fw-semibold': item.item_id === highlight }">
          #{{ item.item_id }} {{ names[item.item_id] ?? '' }} — {{ item.reason }}
        </div>
      </details>
    </div>
  </details>
</template>
