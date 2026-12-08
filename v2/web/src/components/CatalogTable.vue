<script setup>
import { formatMoney, formatSpecific } from '../api.js'
import { useCatalogStore } from '../stores/catalog.js'

const store = useCatalogStore()

const COLUMNS = [
  { key: 'id', title: 'ID', sortable: true, className: 'cell-number' },
  { key: 'name', title: 'Название', sortable: true },
  { key: 'taxonomy', title: 'Событие · Раздел · Подменю', sortable: false },
  { key: 'price', title: 'Цена, ₽', sortable: true, className: 'cell-number' },
  { key: 'output', title: 'Выход', sortable: true, className: 'cell-number' },
  { key: 'specific_price', title: '₽/г', sortable: true, className: 'cell-number' },
  { key: 'auto', title: 'В подборе', sortable: false },
]

const GROUP_TITLES = {
  garnish: 'Гарнир: ставит только менеджер',
  vegetarian: 'Вегетарианское: только по явной просьбе',
}

function arrow(key) {
  if (store.sort !== key) return ''
  return store.order === 'asc' ? '↑' : '↓'
}

function toggle(item) {
  // A blocked row is handed back to the stop list rather than force-enabled: the
  // manager's «yes» would otherwise stick and hide a data rule for good.
  const next = item.auto_selectable ? false : item.manual_auto_selectable === false ? null : true
  store.toggleItem(item, next).catch(() => {})
}

function toggleTitle(item) {
  if (item.auto_block_reason) return item.auto_block_reason
  if (item.on_request_groups.length) {
    return item.on_request_groups.map((code) => GROUP_TITLES[code] ?? code).join('; ')
  }
  return 'Позиция участвует в автоподборе'
}
</script>

<template>
  <div class="table-responsive">
    <table class="table table-sm table-hover align-middle catalog-table mb-0">
      <thead class="table-light">
        <tr>
          <th v-for="column in COLUMNS" :key="column.key" scope="col"
              :class="[column.className, column.sortable ? 'sortable' : '']"
              :aria-sort="store.sort === column.key
                ? (store.order === 'asc' ? 'ascending' : 'descending')
                : 'none'"
              @click="column.sortable && store.setSort(column.key)">
            {{ column.title }} <span class="text-secondary">{{ arrow(column.key) }}</span>
          </th>
        </tr>
      </thead>
      <tbody>
        <tr v-for="item in store.items" :key="item.id" :class="{ 'row-blocked': !item.auto_selectable }">
          <td class="cell-number text-secondary">{{ item.id }}</td>
          <td>
            <span>{{ item.name }}</span>
            <span v-if="item.is_hit" class="badge text-bg-warning ms-1 align-middle">Хит</span>
            <span v-if="item.name.toLowerCase().includes('(veg)')"
                  class="badge text-bg-success ms-1 align-middle">veg</span>
          </td>
          <td class="taxonomy">
            <div>{{ item.events.join(', ') || '—' }}</div>
            <div>{{ item.section }}</div>
            <div>{{ [item.submenu1, item.submenu2].filter(Boolean).join(' · ') }}</div>
          </td>
          <td class="cell-number">{{ formatMoney(item.price) }}</td>
          <td class="cell-number">
            {{ formatMoney(item.output) }}<span class="text-secondary"> {{ item.unit || '—' }}</span>
          </td>
          <td class="cell-number cell-specific"
              :class="{ 'cell-specific--none': item.specific_price === null }">
            <template v-if="item.specific_price !== null">{{ formatSpecific(item.specific_price) }}</template>
            <template v-else>
              <span :title="item.unit === 'мл'
                ? 'Позиция в миллилитрах: удельная цена в ₽/г не определена'
                : 'Нулевой выход: удельная цена не определена'">—</span>
            </template>
          </td>
          <td>
            <div class="form-check form-switch mb-0 d-flex align-items-center gap-2">
              <input class="form-check-input mt-0" type="checkbox" role="switch"
                     :id="`auto-${item.id}`" :checked="item.auto_selectable"
                     :aria-label="`В подборе: ${item.name}`" @change="toggle(item)" />
              <label class="form-check-label small text-secondary" :for="`auto-${item.id}`"
                     :title="toggleTitle(item)">
                <span v-if="item.auto_block_code" class="badge text-bg-secondary">
                  {{ item.auto_block_code === 'manual' ? 'вручную' : item.auto_block_code }}
                </span>
                <span v-else-if="item.on_request_groups.length" class="badge text-bg-light border">
                  по запросу
                </span>
              </label>
            </div>
          </td>
        </tr>
        <tr v-if="!store.items.length && !store.loading">
          <td :colspan="COLUMNS.length" class="text-center text-secondary py-4">
            Под фильтр не попала ни одна позиция.
          </td>
        </tr>
      </tbody>
    </table>
  </div>
</template>
