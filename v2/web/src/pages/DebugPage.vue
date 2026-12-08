<script setup>
// `/debug` — быстрый прогон (07-ui.md, 6). Бриф → смета, трейс, диагнозы, инварианты.
// Ничего не сохраняется. Сетка и сравнение версий — этап 4; выбор версии правил уже
// здесь, чтобы правку в `/rules` можно было сравнить с прежней на одном брифе.
import { computed, onMounted, ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import BriefForm from '../components/BriefForm.vue'
import EstimateSheet from '../components/EstimateSheet.vue'
import LineWhy from '../components/LineWhy.vue'
import SlotTable from '../components/SlotTable.vue'
import TargetIndicator from '../components/TargetIndicator.vue'
import TraceStep from '../components/TraceStep.vue'
import { INVARIANT_CLASS, SEVERITY_CLASS, diagnosticText, verdictTitle } from '../diagnostics.js'
import { toBrief, useDebugStore } from '../stores/debug.js'
import { api } from '../api.js'

const store = useDebugStore()
const route = useRoute()
const router = useRouter()
const savingEstimate = ref(false)
const saveError = ref('')
const tab = ref('why')
const traceStage = ref('')

const result = computed(() => store.result)
const specificBand = computed(() => {
  const slots = (result.value?.slots ?? []).filter((slot) => slot.band)
  if (!slots.length) return null
  // Коридор ₽/г сметы — от самого дешёвого до самого дорогого коридора слотов, с комиссией.
  const k = 1 + Number(result.value.targets.commission_percent) / 100
  const low = Math.min(...slots.map((slot) => Number(slot.band[0]))) * k
  const high = Math.max(...slots.map((slot) => Number(slot.band[1]))) * k
  return [low, high]
})
const stages = computed(() => [...new Set((result.value?.trace ?? []).map((step) => step.stage))])
const visibleTrace = computed(() =>
  (result.value?.trace ?? []).filter((step) => !traceStage.value || step.stage === traceStage.value),
)
const sortedDiagnostics = computed(() => {
  const order = { blocker: 0, warning: 1, info: 2 }
  return [...(result.value?.diagnostics ?? [])].sort((a, b) => order[a.severity] - order[b.severity])
})

async function run() {
  await router.replace({ query: store.toQuery() })
  await store.run()
}
async function reseed() {
  store.reseed()
  await run()
}
async function saveEstimate() {
  savingEstimate.value = true
  saveError.value = ''
  try {
    const saved = await api.createEstimate({
      brief: { ...toBrief(store.form), seed: store.seed },
      seed: store.seed,
      rules_version: store.rulesVersion || null,
    })
    await router.push(`/estimates/${saved.id}`)
  } catch (error) {
    saveError.value = error.message
  } finally {
    savingEstimate.value = false
  }
}

onMounted(async () => {
  store.fromQuery(route.query)
  await store.loadVersions()
  if (route.query.form) await store.run()
})
</script>

<template>
  <div>
    <div class="d-flex flex-wrap justify-content-between align-items-center mb-3 gap-2">
      <div>
        <h1 class="h4 mb-0">Отладка подбора</h1>
        <p class="text-secondary small mb-0">
          Быстрый прогон: бриф → смета, трейс и инварианты. Ничего не сохраняется,
          ссылка на страницу воспроизводит прогон целиком.
        </p>
      </div>
      <div v-if="result" class="small text-secondary text-end">
        каталог <code>{{ result.catalog_version }}</code> · правила <code>{{ result.rules_version }}</code>
        · seed <code>{{ result.seed }}</code> · отпечаток <code>{{ result.fingerprint }}</code>
      </div>
    </div>

    <div class="row g-3">
      <div class="col-12 col-xl-9">
        <div v-if="store.error" class="alert alert-danger py-2 small">{{ store.error }}</div>
        <div v-if="!result && !store.error" class="text-secondary small p-3">
          Заполните бриф и нажмите «Пересчитать». Для начала подставлен целевой кейс этапа 3:
          кофе-брейк на 50 гостей, 3 000 ₽ и 300 г на гостя.
        </div>

        <template v-if="result">
          <div v-if="saveError" class="alert alert-danger py-2 small">{{ saveError }}</div>
          <div class="d-flex justify-content-end mb-2">
            <button class="btn btn-sm btn-outline-primary" :disabled="savingEstimate" @click="saveEstimate">
              {{ savingEstimate ? 'Сохраняю…' : 'Сохранить смету и открыть конструктор' }}
            </button>
          </div>
          <EstimateSheet class="mb-3" />

          <div class="card mb-3">
            <div class="card-body py-2">
              <div class="row g-3">
                <div class="col-md-4">
                  <TargetIndicator label="Бюджет" :value="result.totals.cost" :band="result.targets.cost_band"
                                   :target="result.targets.budget_total" unit="₽" />
                </div>
                <div class="col-md-4">
                  <TargetIndicator label="Вес еды" :value="result.totals.weight" :band="result.targets.weight_band"
                                   :target="result.targets.weight_target" unit="г" />
                </div>
                <div class="col-md-4">
                  <TargetIndicator v-if="specificBand" label="₽/г еды" :value="result.totals.specific_price"
                                   :band="specificBand" :target="result.targets.target_specific" :digits="2" />
                  <div v-else class="small text-secondary">₽/г: еды нет</div>
                </div>
              </div>
              <div class="d-flex flex-wrap gap-1 align-items-center mt-2 small">
                <span class="text-secondary me-1">Достижимость:</span>
                <span class="badge" :class="result.feasibility.blocked ? 'text-bg-danger' : 'text-bg-light border'">
                  {{ verdictTitle(result.feasibility.verdict) }}
                </span>
                <span class="text-secondary ms-2">
                  цель {{ result.targets.target_specific_base }} ₽/г без комиссии, еда
                  {{ Number(result.targets.food_budget).toLocaleString('ru-RU') }} ₽
                </span>
                <span class="text-secondary ms-auto me-1">Инварианты:</span>
                <span v-for="check in result.invariants" :key="check.code" class="badge"
                      :class="`text-bg-${INVARIANT_CLASS[check.status]}`"
                      :title="`${check.title}: ${check.status}${check.code === 'I7' ? ' ' + check.details.fingerprint : ''}`">
                  {{ check.code }}
                </span>
              </div>
            </div>
          </div>

          <div v-if="sortedDiagnostics.length" class="mb-3">
            <div v-for="(d, i) in sortedDiagnostics" :key="i"
                 class="alert py-1 px-2 mb-1 small" :class="`alert-${SEVERITY_CLASS[d.severity]}`">
              <code class="me-1">{{ d.code }}</code>
              <code v-if="d.slot" class="me-1 text-secondary">{{ d.slot }}</code>
              {{ diagnosticText(d) }}
            </div>
          </div>

          <div class="card debug-side">
            <div class="card-header py-1">
              <ul class="nav nav-tabs card-header-tabs small">
                <li v-for="item in [['why', 'Почему здесь'], ['slots', 'Слоты'], ['trace', 'Трейс']]"
                    :key="item[0]" class="nav-item">
                  <button class="nav-link py-1" :class="{ active: tab === item[0] }" @click="tab = item[0]">
                    {{ item[1] }}
                  </button>
                </li>
              </ul>
            </div>
            <div class="debug-side-body">
              <LineWhy v-if="tab === 'why'" />
              <SlotTable v-else-if="tab === 'slots'" />
              <div v-else class="p-2 small">
                <select v-model="traceStage" class="form-select form-select-sm mb-2">
                  <option value="">все этапы ({{ result.trace.length }} шагов)</option>
                  <option v-for="stage in stages" :key="stage" :value="stage">{{ stage }}</option>
                </select>
                <div class="d-flex flex-column gap-1">
                  <TraceStep v-for="step in visibleTrace" :key="step.id" :step="step"
                             :names="result.item_names" />
                </div>
              </div>
            </div>
          </div>
        </template>
      </div>

      <div class="col-12 col-xl-3">
        <BriefForm @run="run" @reseed="reseed" />
      </div>
    </div>
  </div>
</template>
