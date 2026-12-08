<script setup>
import { computed, onMounted, ref } from 'vue'
import { api, formatMoney } from '../api.js'

// Девять типовых смет: формат × уровень бюджета. Каждая — обычная сохранённая смета,
// правится в конструкторе `/estimates/:id`; Telegram-бот открывает её копию.
const presets = ref([])
const loading = ref(false)
const error = ref('')

const levels = computed(() => {
  const seen = new Map()
  for (const preset of presets.value) seen.set(preset.level, preset.level_title)
  return [...seen].map(([key, title]) => ({ key, title }))
})
const rows = computed(() => {
  const byFormat = new Map()
  for (const preset of presets.value) {
    if (!byFormat.has(preset.format)) byFormat.set(preset.format, { title: preset.format_title, cells: {} })
    byFormat.get(preset.format).cells[preset.level] = preset
  }
  return [...byFormat.values()]
})
const missing = computed(() => presets.value.some((preset) => !preset.estimate_id))

async function run(action) {
  loading.value = true
  error.value = ''
  try { await action() } catch (requestError) { error.value = requestError.message } finally { loading.value = false }
}

const load = () => run(async () => { presets.value = (await api.presets()).presets })
const seed = () => run(async () => { presets.value = (await api.seedPresets()).presets })

function reset(preset) {
  if (!window.confirm(`Пересобрать «${preset.format_title} · ${preset.level_title}» заново? Ручные правки останутся в старой смете #${preset.estimate_id}, но типовой станет новая.`)) return
  run(async () => {
    await api.resetPreset(preset.key)
    presets.value = (await api.presets()).presets
  })
}

onMounted(load)
</script>

<template>
  <div class="d-flex justify-content-between align-items-start mb-3 gap-3">
    <div>
      <h1 class="h4 mb-1">Типовые сметы</h1>
      <div class="small text-secondary">
        50 гостей, Москва. Откройте смету, чтобы поправить строки руками: бот при выборе типовой
        создаёт её копию с этими правками.
      </div>
    </div>
    <button v-if="missing" class="btn btn-primary btn-sm" :disabled="loading" @click="seed">Создать недостающие</button>
  </div>
  <div v-if="error" class="alert alert-danger py-2">{{ error }}</div>
  <div v-if="loading" class="text-secondary small mb-2">Загрузка…</div>
  <div class="table-responsive">
    <table class="table table-bordered bg-body align-middle">
      <thead>
        <tr>
          <th class="w-auto">Формат</th>
          <th v-for="level in levels" :key="level.key" class="text-center">{{ level.title }}</th>
        </tr>
      </thead>
      <tbody>
        <tr v-for="row in rows" :key="row.title">
          <th>{{ row.title }}</th>
          <td v-for="level in levels" :key="level.key">
            <template v-if="row.cells[level.key]?.estimate_id">
              <div class="fs-5 fw-semibold">{{ formatMoney(row.cells[level.key].cost_per_guest) }} ₽<small class="text-secondary fw-normal">/гость</small></div>
              <div class="small text-secondary mb-2">
                {{ formatMoney(row.cells[level.key].grams_per_guest) }} г/гость ·
                цель {{ formatMoney(row.cells[level.key].default_budget_per_guest) }} ₽
                <span v-if="row.cells[level.key].edits"> · правок: {{ row.cells[level.key].edits }}</span>
              </div>
              <div class="d-flex gap-2">
                <RouterLink class="btn btn-sm btn-outline-primary" :to="`/estimates/${row.cells[level.key].estimate_id}`">
                  Открыть #{{ row.cells[level.key].estimate_id }}
                </RouterLink>
                <button class="btn btn-sm btn-outline-secondary" :disabled="loading" @click="reset(row.cells[level.key])">Пересобрать</button>
              </div>
            </template>
            <span v-else class="text-secondary small">Не создана · цель {{ formatMoney(row.cells[level.key]?.default_budget_per_guest) }} ₽</span>
          </td>
        </tr>
      </tbody>
    </table>
  </div>
</template>
