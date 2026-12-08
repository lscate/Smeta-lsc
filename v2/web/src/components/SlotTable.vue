<script setup>
// Вкладка «Слоты» (07-ui.md, 4): доля, вес и деньги каждого слота — план против факта.
// Отклонение больше коридора веса подсвечено: сразу видно, какой слот перекосил смету.
import { formatMoney } from '../api.js'
import { useDebugStore } from '../stores/debug.js'

const store = useDebugStore()

function deviation(fact, plan) {
  const planned = Number(plan)
  if (!planned) return null
  return ((Number(fact) - planned) / planned) * 100
}
function tone(value) {
  if (value === null) return ''
  const abs = Math.abs(value)
  if (abs > 25) return 'text-danger'
  if (abs > 10) return 'text-warning-emphasis'
  return 'text-success'
}
</script>

<template>
  <div class="table-responsive">
    <table class="table table-sm align-middle mb-0 small">
      <thead class="table-light">
        <tr>
          <th>Слот</th>
          <th class="text-end">Доля</th>
          <th class="text-end">Вес план / факт</th>
          <th class="text-end">₽ план / факт</th>
          <th class="text-end">Видов</th>
        </tr>
      </thead>
      <tbody>
        <tr v-for="slot in store.result?.slots ?? []" :key="slot.key">
          <td>
            <div>{{ slot.title }}</div>
            <code class="rules-hint">{{ slot.key }}</code>
            <div v-if="slot.band" class="rules-hint text-secondary">₽/г {{ slot.band[0] }}–{{ slot.band[1] }}</div>
          </td>
          <td class="cell-number">{{ slot.weight_share }}</td>
          <td class="cell-number">
            {{ formatMoney(slot.weight_target) }} / {{ formatMoney(slot.weight) }}
            <div v-if="deviation(slot.weight, slot.weight_target) !== null" class="rules-hint"
                 :class="tone(deviation(slot.weight, slot.weight_target))">
              {{ deviation(slot.weight, slot.weight_target).toFixed(0) }}%
            </div>
          </td>
          <td class="cell-number">
            {{ formatMoney(slot.budget) }} / {{ formatMoney(slot.cost) }}
            <div v-if="deviation(slot.cost, slot.budget) !== null" class="rules-hint"
                 :class="tone(deviation(slot.cost, slot.budget))">
              {{ deviation(slot.cost, slot.budget).toFixed(0) }}%
            </div>
          </td>
          <td class="cell-number">{{ slot.count }}/{{ slot.count_target }}</td>
        </tr>
      </tbody>
    </table>
  </div>
</template>
