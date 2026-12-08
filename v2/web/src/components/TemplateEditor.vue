<script setup>
// Вкладка «Шаблоны форматов» (07-ui.md, 5). Слева редактор слотов, справа — сумма долей,
// пулы и диагностика. Правка слота сразу уходит на серверную валидацию: в JS повторять
// те же проверки значило бы завести вторую копию правила.
import { computed } from 'vue'
import FindingList from './FindingList.vue'
import SaveRulesBar from './SaveRulesBar.vue'
import SlotEditor from './SlotEditor.vue'
import { useRulesStore } from '../stores/rules.js'

const store = useRulesStore()

const summary = computed(() =>
  store.summaries.find((item) => item.format === store.format),
)
const optionalSlots = computed(() =>
  (store.draft?.slots ?? []).filter((slot) => slot.optional_trigger),
)
const weightlessSlots = computed(() =>
  (store.draft?.slots ?? []).filter((slot) => !['food', 'shared'].includes(slot.kind)),
)
const slotFindings = computed(() =>
  (store.validation?.findings ?? []).filter((finding) => finding.slot),
)

// Кнопка сохранения гаснет на любой ошибке, которую видит сервер, а не только на сумме:
// пустой обязательный слот сервер пропустит (пул зависит от версии каталога, и запрет
// сделал бы шаблон несохраняемым после переимпорта), но менеджеру он не нужен.
const blocked = computed(
  () => !store.shareBalanced || store.validation?.ok === false,
)
const blockedReason = computed(() =>
  store.shareBalanced
    ? 'В шаблоне есть ошибки — посмотрите список справа.'
    : 'Сумма долей веса не равна единице — сервер откажет в сохранении.',
)

let timer = null
function touched() {
  // Debounced: the manager types three digits into a share, and one round trip is enough.
  clearTimeout(timer)
  timer = setTimeout(() => store.revalidate(), 250)
}

function move(from, to) {
  store.moveSlot(from, to)
}
</script>

<template>
  <div v-if="store.draft">
    <div class="d-flex flex-wrap align-items-center gap-2 mb-3">
      <ul class="nav nav-pills">
        <li v-for="item in store.summaries" :key="item.format" class="nav-item">
          <button class="nav-link py-1" :class="{ active: item.format === store.format }"
                  @click="store.loadTemplate(item.format)">
            {{ item.title }}
            <span v-if="!item.ok" class="badge text-bg-danger ms-1">!</span>
          </button>
        </li>
      </ul>
      <div class="ms-auto d-flex align-items-center gap-2">
        <label class="small text-secondary mb-0" for="grams">Целевая граммовка, г/гость</label>
        <input id="grams" v-model="store.draft.default_grams_per_guest"
               class="form-control form-control-sm cell-number" style="width: 6rem"
               :disabled="store.yamlMode" title="В режиме YAML граммовка правится в тексте"
               @change="touched" />
        <div class="form-check form-switch mb-0">
          <input id="yaml-mode" v-model="store.yamlMode" class="form-check-input" type="checkbox" />
          <label class="form-check-label small" for="yaml-mode">YAML</label>
        </div>
      </div>
    </div>

    <div class="row g-3">
      <div class="col-12 col-xxl-8">
        <template v-if="store.yamlMode">
          <div class="card">
            <div class="card-header py-2 small text-secondary">
              Тот же шаблон целиком. Сохраняется то, что в этом поле.
            </div>
            <textarea v-model="store.yaml" class="form-control font-monospace border-0 rounded-0"
                      rows="32" spellcheck="false" @change="store.revalidate()"></textarea>
          </div>
        </template>
        <template v-else>
          <SlotEditor
            v-for="(slot, index) in store.draft.slots"
            :key="index"
            :spec="slot"
            :index="index"
            :total="store.draft.slots.length"
            :pool="store.poolBySlot[slot.key]"
            :findings="store.findingsBySlot[slot.key] ?? []"
            @change="touched"
            @move="move"
            @remove="store.removeSlot"
          />
          <button class="btn btn-sm btn-outline-secondary" @click="store.addSlot()">
            Добавить слот
          </button>
        </template>
      </div>

      <div class="col-12 col-xxl-4">
        <div class="card mb-3" :class="store.shareBalanced ? 'border-success' : 'border-danger'">
          <div class="card-body py-3">
            <div class="d-flex justify-content-between align-items-baseline">
              <span class="text-secondary small">Σ доли веса по постоянным слотам</span>
              <span class="fs-4 cell-number"
                    :class="store.shareBalanced ? 'text-success' : 'text-danger'">
                {{ store.shareTotal }}
              </span>
            </div>
            <div class="progress mt-2" style="height: 6px">
              <div class="progress-bar"
                   :class="store.shareBalanced ? 'bg-success' : 'bg-danger'"
                   :style="{ width: `${Math.min(100, Number(store.shareTotal) * 100)}%` }"></div>
            </div>
            <p v-if="!store.shareBalanced" class="small text-danger mb-0 mt-2">
              Должно быть ровно 1,0000 — не хватает
              {{ (1 - Number(store.shareTotal)).toFixed(4) }}. Шаблон не сохранится.
            </p>
            <p v-else class="small text-secondary mb-0 mt-2">
              Инвариант I8 выполнен: целевой вес полностью разложен по слотам.
            </p>
            <button class="btn btn-sm btn-outline-secondary mt-2" @click="store.distributeEvenly()">
              Разложить поровну
            </button>
          </div>
          <ul v-if="optionalSlots.length || weightlessSlots.length"
              class="list-group list-group-flush small">
            <li v-for="slot in optionalSlots" :key="slot.key" class="list-group-item py-1">
              <span class="text-secondary">по запросу</span>
              <span class="fw-semibold ms-1">{{ slot.title || slot.key }}</span>
              <span class="cell-number float-end">{{ slot.weight_share }}</span>
            </li>
            <li v-for="slot in weightlessSlots" :key="slot.key" class="list-group-item py-1">
              <span class="text-secondary">вне веса</span>
              <span class="fw-semibold ms-1">{{ slot.title || slot.key }}</span>
            </li>
          </ul>
          <div class="card-footer small text-secondary py-2">
            Опциональные слоты в сумму не входят: их доля включается в общий расчёт
            пересчётом, когда бриф их поднимает.
          </div>
        </div>

        <FindingList :findings="store.templateFindings" title="Шаблон целиком" />
        <!-- В визуальном режиме находки видны на самих карточках; в YAML карточек нет. -->
        <FindingList v-if="store.yamlMode" :findings="slotFindings" title="По слотам" />

        <div v-if="summary" class="card mb-3">
          <div class="card-body py-2 small text-secondary">
            Сохранено: {{ summary.slots }} слотов, Σ {{ summary.weight_share_total }},
            {{ summary.default_grams_per_guest }} г/гость.
            <span v-if="store.dirty" class="text-warning-emphasis d-block mt-1">
              В черновике есть несохранённые правки.
            </span>
          </div>
        </div>

        <div v-if="store.draft.note" class="card mb-3">
          <div class="card-body py-2 small text-secondary">{{ store.draft.note }}</div>
        </div>
      </div>
    </div>

    <div class="mt-3">
      <SaveRulesBar
        :dirty="store.dirty"
        :saving="store.saving"
        :blocked="blocked"
        :blocked-reason="blockedReason"
        @save="(author, note) => store.saveTemplate(author, note)"
        @reset="store.reset()"
      />
    </div>
  </div>
</template>
