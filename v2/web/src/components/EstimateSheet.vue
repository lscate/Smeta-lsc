<script setup>
// Смета как лист КП: этап → слот → строки, резерв в конце. Клик по строке открывает
// «почему она здесь» (07-ui.md, 4). Слот с диагнозом помечен цветом — видно сразу,
// какой из них перекосил смету.
import { computed, reactive, ref } from 'vue'
import { formatMoney, formatSpecific } from '../api.js'
import { useDebugStore } from '../stores/debug.js'

const store = useDebugStore()
const props = defineProps({ editable: { type: Boolean, default: false } })
const emit = defineEmits(['update-line', 'delete-line'])
const editing = ref(null)
const drafts = reactive({})

const RESERVE_TITLES = {
  '@staff': 'Персонал',
  '@service': 'Сервировка',
  '@logistics': 'Логистика',
  '@drinks': 'Напитки по запросу',
  '@animation': 'Анимация',
}
const LOCK_TITLES = { fixed_quantity: 'точное кол-во', named: 'названо клиентом', shared: 'в стол' }

const groups = computed(() => {
  const result = store.result
  if (!result) return []
  const bySlot = new Map()
  for (const line of result.lines) {
    if (!bySlot.has(line.slot_key)) bySlot.set(line.slot_key, [])
    bySlot.get(line.slot_key).push(line)
  }
  const worst = {}
  for (const d of result.diagnostics) {
    if (!d.slot) continue
    const rank = { info: 1, warning: 2, blocker: 3 }[d.severity] ?? 0
    worst[d.slot] = Math.max(worst[d.slot] ?? 0, rank)
  }
  const stageTitles = Object.fromEntries(result.formats.map((f) => [f.value, f.title]))
  const out = []
  for (const slot of result.slots) {
    out.push({
      key: slot.key,
      stage: stageTitles[slot.stage] ?? (slot.key === 'manual' ? 'Ручные позиции' : 'Резерв'),
      title: slot.title,
      slot,
      lines: bySlot.get(slot.key) ?? [],
      mark: worst[slot.key] ?? 0,
    })
  }
  for (const [key, lines] of bySlot) {
    if (!out.some((group) => group.key === key)) {
      out.push({ key, stage: key.startsWith('@') ? 'Резерв' : 'Ручные позиции',
        title: RESERVE_TITLES[key] ?? (key.startsWith('@') ? key : 'Добавлено вручную'),
        lines, mark: 0 })
    }
  }
  return out
})

function select(line) {
  store.selectedLine = store.selectedLine?.id === line.id ? null : line
}

function beginEdit(line) {
  editing.value = line.id
  drafts[line.id] = {
    quantity: line.quantity,
    output: line.output,
    base_price: line.base_price,
    unit_price: line.unit_price,
  }
}

function saveEdit(line) {
  emit('update-line', line.id, { ...drafts[line.id] })
  editing.value = null
}
</script>

<template>
  <div class="card">
    <div class="table-responsive">
      <table class="table table-bordered table-sm table-hover align-middle mb-0 estimate-table">
        <thead class="table-light small">
          <tr>
            <th>Позиция</th>
            <th class="text-end">Выход</th>
            <th class="text-end">Кол-во</th>
            <th class="text-end">Цена</th>
            <th class="text-end">Сумма</th>
            <th class="text-end">₽/г</th>
            <th v-if="props.editable" class="text-end">Правка</th>
          </tr>
        </thead>
        <tbody v-for="(group, index) in groups" :key="group.key">
          <tr class="estimate-slot" :class="{ 'estimate-slot--first': index === 0 || groups[index - 1].stage !== group.stage }">
            <td :colspan="props.editable ? 7 : 6" class="small">
              <span v-if="index === 0 || groups[index - 1].stage !== group.stage"
                    class="badge text-bg-dark me-2">{{ group.stage }}</span>
              <span class="fw-semibold">{{ group.title }}</span>
              <span v-if="group.slot" class="text-secondary ms-2">
                {{ group.slot.count }}/{{ group.slot.count_target }} видов
                <template v-if="Number(group.slot.weight_target)">
                  · {{ formatMoney(group.slot.weight) }} из {{ formatMoney(group.slot.weight_target) }} г
                </template>
              </span>
              <span v-if="group.mark === 2" class="badge text-bg-warning ms-2">диагноз</span>
              <span v-else-if="group.mark === 3" class="badge text-bg-danger ms-2">блокер</span>
              <span v-if="group.slot && !group.lines.length" class="text-secondary fst-italic ms-2">пусто</span>
            </td>
          </tr>
          <tr v-for="line in group.lines" :key="line.id" class="estimate-line"
              :class="{ 'table-primary': store.selectedLine?.id === line.id }"
              @click="select(line)">
            <td>
              <span v-if="line.item_id" class="text-secondary small me-1">#{{ line.item_id }}</span>
              {{ line.name }}
              <span v-for="lock in line.locks" :key="lock" class="badge text-bg-light border ms-1">
                {{ LOCK_TITLES[lock] ?? lock }}
              </span>
            </td>
            <td class="cell-number small">{{ Number(line.output) ? `${formatMoney(line.output)} ${line.unit}` : '' }}</td>
            <td class="cell-number">{{ formatMoney(line.quantity) }}</td>
            <td class="cell-number">{{ formatMoney(line.unit_price, 2) }}</td>
            <td class="cell-number">{{ formatMoney(line.total, 2) }}</td>
            <td class="cell-number cell-specific" :class="{ 'cell-specific--none': !line.specific_price }">
              {{ formatSpecific(line.specific_price) }}
            </td>
            <td v-if="props.editable" class="text-end text-nowrap" @click.stop>
              <template v-if="editing === line.id">
                <button class="btn btn-sm btn-primary py-0 me-1" @click="saveEdit(line)">Сохранить</button>
                <button class="btn btn-sm btn-link py-0" @click="editing = null">Отмена</button>
                <div class="d-flex gap-1 mt-1">
                  <input v-model="drafts[line.id].quantity" class="form-control form-control-sm cell-number"
                         aria-label="Количество" title="Количество" />
                  <input v-model="drafts[line.id].output" class="form-control form-control-sm cell-number"
                         aria-label="Выход" title="Выход" />
                  <input v-model="drafts[line.id].base_price" class="form-control form-control-sm cell-number"
                         aria-label="Цена без комиссии" title="Базовая цена" />
                  <input v-model="drafts[line.id].unit_price" class="form-control form-control-sm cell-number"
                         aria-label="Цена для клиента" title="Цена для клиента" />
                </div>
              </template>
              <template v-else>
                <button class="btn btn-sm btn-outline-secondary py-0 me-1" @click="beginEdit(line)">Изменить</button>
                <button class="btn btn-sm btn-outline-danger py-0" @click="emit('delete-line', line.id)">×</button>
              </template>
            </td>
          </tr>
        </tbody>
        <tfoot v-if="store.result" class="small">
          <tr>
            <td :colspan="props.editable ? 5 : 4" class="text-end text-secondary">Еда</td>
            <td class="cell-number">{{ formatMoney(store.result.totals.food_cost, 2) }}</td>
            <td></td>
          </tr>
          <tr>
            <td :colspan="props.editable ? 5 : 4" class="text-end text-secondary">Резерв: персонал, сервировка, логистика, напитки</td>
            <td class="cell-number">{{ formatMoney(store.result.totals.reserve_cost, 2) }}</td>
            <td></td>
          </tr>
          <tr class="fw-semibold">
            <td :colspan="props.editable ? 5 : 4" class="text-end">
              Итого · {{ formatMoney(store.result.totals.cost_per_guest) }} ₽/гость ·
              {{ formatMoney(store.result.totals.weight) }} г ({{ store.result.totals.grams_per_guest }} г/гость)
            </td>
            <td class="cell-number">{{ formatMoney(store.result.totals.cost, 2) }}</td>
            <td class="cell-number">{{ formatSpecific(store.result.totals.specific_price) }}</td>
          </tr>
        </tfoot>
      </table>
    </div>
  </div>
</template>
