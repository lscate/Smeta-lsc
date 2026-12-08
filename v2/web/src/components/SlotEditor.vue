<script setup>
// One slot as a card. Every field is the one the pipeline reads, under the same name it
// carries in YAML, so the visual editor and the text mode never drift apart.
import { computed } from 'vue'
import FindingList from './FindingList.vue'
import { formatSpecific } from '../api.js'

// Свойство названо `spec`, а не `slot`: `slot` в шаблоне Vue — историческое имя
// слот-механизма, и читать `:slot="slot"` рядом с `<slot>` никому не нужно.
const props = defineProps({
  spec: { type: Object, required: true },
  index: { type: Number, required: true },
  total: { type: Number, required: true },
  pool: { type: Object, default: null },
  findings: { type: Array, default: () => [] },
})
const emit = defineEmits(['change', 'move', 'remove'])

const KINDS = [
  { value: 'food', label: 'еда' },
  { value: 'shared', label: 'в стол' },
  { value: 'drink', label: 'напиток' },
  { value: 'service', label: 'услуга' },
]
const PROTEINS = [
  { value: 'any', label: 'любой' },
  { value: 'alternate', label: 'чередовать' },
  { value: 'meat', label: 'мясо' },
  { value: 'fish', label: 'рыба' },
  { value: 'vegan', label: 'веган' },
]
const TRIGGERS = ['desserts', 'garnish', 'vegetarian', 'soup', 'shared_plates', 'drinks', 'animation']

const carriesWeight = computed(() => ['food', 'shared'].includes(props.spec.kind))
const hasError = computed(() => props.findings.some((finding) => finding.severity === 'error'))

// Lists are edited as comma-separated text: a filter is two or three catalog values and
// a tag widget would cost more than it saves.
function list(value) {
  return (value ?? []).join(', ')
}
function setList(field, value) {
  props.spec.filters[field] = value
    .split(',')
    .map((item) => item.trim())
    .filter(Boolean)
  emit('change')
}
function setGroups(value) {
  props.spec.groups = value
    .split('\n')
    .map((item) => item.trim())
    .filter(Boolean)
  emit('change')
}
function setOptional(value) {
  props.spec.optional_trigger = value || null
  emit('change')
}
</script>

<template>
  <div class="card mb-2" :class="{ 'border-danger': hasError }"
       draggable="true"
       @dragstart="$event.dataTransfer.setData('text/plain', String(index))"
       @dragover.prevent
       @drop.prevent="emit('move', Number($event.dataTransfer.getData('text/plain')), index)">
    <div class="card-header py-2 d-flex flex-wrap align-items-center gap-2">
      <span class="text-secondary slot-handle" title="Перетащите, чтобы изменить порядок">⠿</span>
      <input v-model="spec.title" class="form-control form-control-sm w-auto fw-semibold"
             style="min-width: 9rem" placeholder="Название" @change="emit('change')" />
      <input v-model="spec.key" class="form-control form-control-sm w-auto font-monospace"
             style="max-width: 9rem" placeholder="key" @change="emit('change')" />
      <select v-model="spec.kind" class="form-select form-select-sm w-auto"
              @change="emit('change')">
        <option v-for="kind in KINDS" :key="kind.value" :value="kind.value">{{ kind.label }}</option>
      </select>

      <span v-if="pool" class="badge rounded-pill"
            :class="pool.size ? 'text-bg-light' : 'text-bg-danger'"
            :title="pool.size ? `₽/г: от ${formatSpecific(pool.min)} до ${formatSpecific(pool.max)}` : ''">
        пул {{ pool.size }}<template v-if="pool.median"> · медиана {{ formatSpecific(pool.median) }} ₽/г</template>
      </span>

      <div class="ms-auto btn-group btn-group-sm">
        <button class="btn btn-outline-secondary" :disabled="index === 0"
                title="Выше" @click="emit('move', index, index - 1)">↑</button>
        <button class="btn btn-outline-secondary" :disabled="index === total - 1"
                title="Ниже" @click="emit('move', index, index + 1)">↓</button>
        <button class="btn btn-outline-danger" title="Удалить слот"
                @click="emit('remove', index)">×</button>
      </div>
    </div>

    <div class="card-body py-2">
      <FindingList :findings="findings" />

      <div class="row g-2">
        <div class="col-6 col-lg-2">
          <label class="form-label small text-secondary mb-0">Доля веса</label>
          <input v-model="spec.weight_share" class="form-control form-control-sm cell-number"
                 :disabled="!carriesWeight" @change="emit('change')" />
        </div>
        <div class="col-6 col-lg-2">
          <label class="form-label small text-secondary mb-0" :title="'Пусто — наследует долю веса'">
            Доля бюджета
          </label>
          <input :value="spec.cost_share ?? ''" class="form-control form-control-sm cell-number"
                 placeholder="= доля веса"
                 @change="spec.cost_share = $event.target.value.trim() || null; emit('change')" />
        </div>
        <div class="col-12 col-lg-3">
          <label class="form-label small text-secondary mb-0">Видов: мин / цель / макс</label>
          <div class="input-group input-group-sm">
            <input v-model.number="spec.count.min" type="number" min="0"
                   class="form-control cell-number" @change="emit('change')" />
            <input v-model.number="spec.count.target" type="number" min="0"
                   class="form-control cell-number fw-semibold" @change="emit('change')" />
            <input v-model.number="spec.count.max" type="number" min="0"
                   class="form-control cell-number" @change="emit('change')" />
          </div>
        </div>
        <div class="col-12 col-lg-3">
          <label class="form-label small text-secondary mb-0"
                 title="Норма на всю категорию: 1,0 — сумма порций равна числу гостей (25 + 25 на пятьдесят)">
            Порций на гостя, на всю категорию
          </label>
          <div class="input-group input-group-sm">
            <input v-model="spec.portion.per_guest.min" class="form-control cell-number"
                   @change="emit('change')" />
            <input v-model="spec.portion.per_guest.target"
                   class="form-control cell-number fw-semibold" @change="emit('change')" />
            <input v-model="spec.portion.per_guest.max" class="form-control cell-number"
                   @change="emit('change')" />
          </div>
        </div>
        <div class="col-6 col-lg-2">
          <label class="form-label small text-secondary mb-0">Округление</label>
          <select v-model="spec.portion.rounding" class="form-select form-select-sm"
                  @change="emit('change')">
            <option value="ceil">вверх</option>
            <option value="round">к ближайшему</option>
            <option value="floor">вниз</option>
          </select>
        </div>

        <div class="col-12 col-lg-4">
          <label class="form-label small text-secondary mb-0">События каталога</label>
          <input :value="list(spec.filters.events)" class="form-control form-control-sm"
                 placeholder="Фуршет, Кофе-пауза"
                 @change="setList('events', $event.target.value)" />
        </div>
        <div class="col-12 col-lg-4">
          <label class="form-label small text-secondary mb-0">Разделы (Sign)</label>
          <input :value="list(spec.filters.sections)" class="form-control form-control-sm"
                 placeholder="Холодные закуски"
                 @change="setList('sections', $event.target.value)" />
        </div>
        <div class="col-12 col-lg-4">
          <label class="form-label small text-secondary mb-0">Подменю (Submenu-1 или -2)</label>
          <input :value="list(spec.filters.submenus)" class="form-control form-control-sm"
                 placeholder="Канапе, Канапе ВИП"
                 @change="setList('submenus', $event.target.value)" />
        </div>
        <div class="col-12 col-lg-4">
          <label class="form-label small text-secondary mb-0">Поиск по названию</label>
          <input v-model="spec.filters.name_query" class="form-control form-control-sm"
                 placeholder="фрукты на шпажке" @change="emit('change')" />
        </div>
        <div class="col-6 col-lg-2">
          <label class="form-label small text-secondary mb-0">Белок</label>
          <select v-model="spec.filters.protein" class="form-select form-select-sm"
                  @change="emit('change')">
            <option v-for="item in PROTEINS" :key="item.value" :value="item.value">
              {{ item.label }}
            </option>
          </select>
        </div>
        <div class="col-6 col-lg-3">
          <label class="form-label small text-secondary mb-0">Включается по запросу</label>
          <select :value="spec.optional_trigger ?? ''" class="form-select form-select-sm"
                  @change="setOptional($event.target.value)">
            <option value="">всегда в составе</option>
            <option v-for="trigger in TRIGGERS" :key="trigger" :value="trigger">{{ trigger }}</option>
          </select>
        </div>
        <div class="col-6 col-lg-3 d-flex align-items-end">
          <div class="form-check mb-1">
            <input :id="`required-${spec.key}`" v-model="spec.required" class="form-check-input"
                   type="checkbox" @change="emit('change')" />
            <label class="form-check-label small" :for="`required-${spec.key}`">
              Обязательный — пустой даёт диагноз
            </label>
          </div>
        </div>

        <div v-if="spec.kind === 'shared'" class="col-12">
          <label class="form-label small text-secondary mb-0">Группы блюд в стол, по одной в строке</label>
          <textarea :value="spec.groups.join('\n')" class="form-control form-control-sm"
                    rows="3" @change="setGroups($event.target.value)"></textarea>
        </div>

        <div class="col-12">
          <label class="form-label small text-secondary mb-0">Комментарий</label>
          <input v-model="spec.note" class="form-control form-control-sm"
                 placeholder="Почему слот такой" @change="emit('change')" />
        </div>
      </div>
    </div>
  </div>
</template>
