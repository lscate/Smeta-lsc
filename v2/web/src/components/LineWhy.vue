<script setup>
// «Почему эта строка здесь» (07-ui.md, 4): слот, его коридор и цели, кандидаты,
// причина отсева каждого отсеянного, арифметика количества и все шаги reconcile,
// которые трогали строку. Всё берётся из трейса — отдельного объяснения нет.
import { computed } from 'vue'
import { formatMoney } from '../api.js'
import { useDebugStore } from '../stores/debug.js'
import TraceStep from './TraceStep.vue'

const store = useDebugStore()

const line = computed(() => store.selectedLine)
const slot = computed(() => store.result?.slots.find((s) => s.key === line.value?.slot_key) ?? null)

const steps = computed(() => {
  const current = line.value
  if (!current || !store.result) return []
  return store.result.trace.filter((step) => {
    if (current.item_id && step.items.includes(current.item_id)) return true
    // Шаги слота без привязки к позиции: пул, аллокация, резерв.
    return step.slot === current.slot_key && !step.items.length
  })
})
</script>

<template>
  <div v-if="!line" class="text-secondary small p-3">
    Нажмите на строку сметы — здесь появится, откуда она взялась: слот, коридор ₽/г,
    отсеянные кандидаты, арифметика количества и шаги балансировщика.
  </div>
  <div v-else class="p-2 small">
    <div class="fw-semibold mb-1">
      <span v-if="line.item_id" class="text-secondary">#{{ line.item_id }}</span> {{ line.name }}
    </div>
    <div class="text-secondary mb-2">
      слот <code>{{ line.slot_key }}</code>
      <template v-if="line.locks.length"> · замки: {{ line.locks.join(', ') }}</template>
    </div>

    <table v-if="slot && Number(slot.weight_target)" class="table table-sm mb-2">
      <tbody>
        <tr><td class="text-secondary">Доля веса</td><td class="cell-number">{{ slot.weight_share }}</td></tr>
        <tr><td class="text-secondary">Вес слота, план / факт</td>
          <td class="cell-number">{{ formatMoney(slot.weight_target) }} / {{ formatMoney(slot.weight) }} г</td></tr>
        <tr><td class="text-secondary">Деньги слота, план / факт</td>
          <td class="cell-number">{{ formatMoney(slot.budget) }} / {{ formatMoney(slot.cost) }} ₽</td></tr>
        <tr v-if="slot.band"><td class="text-secondary">Коридор ₽/г (без комиссии)</td>
          <td class="cell-number">{{ slot.band[0] }} – {{ slot.band[1] }}</td></tr>
        <tr><td class="text-secondary">Видов, план / факт</td>
          <td class="cell-number">{{ slot.count_target }} / {{ slot.count }}</td></tr>
      </tbody>
    </table>

    <div class="d-flex flex-column gap-1">
      <TraceStep v-for="step in steps" :key="step.id" :step="step" :names="store.result.item_names"
                 :highlight="line.item_id" open />
    </div>
  </div>
</template>
