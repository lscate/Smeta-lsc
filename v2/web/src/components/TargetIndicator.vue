<script setup>
// Один из трёх индикаторов цели (07-ui.md, 4): значение, коридор и цель на одной шкале.
// Зелёный — в коридоре, жёлтый — на последних 2% коридора, красный — вне его.
import { computed } from 'vue'
import { formatMoney } from '../api.js'

const props = defineProps({
  label: { type: String, required: true },
  value: { type: [String, Number], required: true },
  band: { type: Array, required: true },
  target: { type: [String, Number], default: null },
  unit: { type: String, default: '' },
  digits: { type: Number, default: 0 },
})

const numbers = computed(() => {
  const value = Number(props.value)
  const [low, high] = props.band.map(Number)
  const target = props.target === null ? (low + high) / 2 : Number(props.target)
  const span = high - low || Math.max(1, Math.abs(value))
  const from = Math.min(low, value) - span * 0.4
  const to = Math.max(high, value) + span * 0.4
  const at = (x) => ((x - from) / (to - from)) * 100
  const edge = span * 0.02
  let state = 'success'
  if (value < low || value > high) state = 'danger'
  else if (value - low < edge || high - value < edge) state = 'warning'
  return {
    value, low, high, target, state,
    bandLeft: at(low), bandWidth: at(high) - at(low), dot: at(value), mark: at(target),
    delta: target ? ((value - target) / target) * 100 : 0,
  }
})
</script>

<template>
  <div class="target-indicator">
    <div class="d-flex justify-content-between align-items-baseline small">
      <span class="text-secondary">{{ label }}</span>
      <span class="cell-number fw-semibold" :class="`text-${numbers.state}`">
        {{ formatMoney(value, digits) }} {{ unit }}
      </span>
    </div>
    <div class="target-track">
      <div class="target-band" :style="{ left: `${numbers.bandLeft}%`, width: `${numbers.bandWidth}%` }"></div>
      <div class="target-mark" :style="{ left: `${numbers.mark}%` }"></div>
      <div class="target-dot" :class="`bg-${numbers.state}`" :style="{ left: `${numbers.dot}%` }"></div>
    </div>
    <div class="d-flex justify-content-between rules-hint text-secondary">
      <span>{{ formatMoney(numbers.low, digits) }}</span>
      <span>цель {{ formatMoney(numbers.target, digits) }} {{ unit }}
        ({{ numbers.delta >= 0 ? '+' : '' }}{{ numbers.delta.toFixed(1) }}%)</span>
      <span>{{ formatMoney(numbers.high, digits) }}</span>
    </div>
  </div>
</template>
