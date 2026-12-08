<script setup>
import { computed, onMounted, ref } from 'vue'
import CatalogFilters from '../components/CatalogFilters.vue'
import CatalogTable from '../components/CatalogTable.vue'
import SpecificPriceHistogram from '../components/SpecificPriceHistogram.vue'
import { formatSpecific } from '../api.js'
import { useCatalogStore } from '../stores/catalog.js'

const store = useCatalogStore()
const busy = ref(false)
const notice = ref(null)

onMounted(async () => {
  await store.loadFacets()
  await store.load()
})

const pages = computed(() => {
  const { page, pages: total } = store.meta
  const window = []
  for (let value = Math.max(1, page - 2); value <= Math.min(total, page + 2); value += 1) {
    window.push(value)
  }
  return window
})

const pools = computed(() => store.stats?.pools?.filter((pool) => pool.count) ?? [])
const percentileKeys = ['5', '25', '50', '75', '95']

async function bulk(value) {
  const matched = store.stats?.matched ?? 0
  if (!matched) return
  const action = value === false ? 'выключить из подбора' : 'вернуть в подбор'
  // The count is shown before and sent along: the server refuses if the filter moved.
  if (!window.confirm(`Действие затронет ${matched} позиций текущего фильтра — ${action}?`)) return
  const reason = value === false ? window.prompt('Причина блокировки (попадёт в тултип):') : null
  if (value === false && reason === null) return
  busy.value = true
  notice.value = null
  try {
    const affected = await store.bulkToggle(value, reason || null, matched)
    notice.value = { type: 'success', text: `Изменено позиций: ${affected}.` }
  } catch (error) {
    notice.value = { type: 'danger', text: error.message }
  } finally {
    busy.value = false
  }
}

async function reimport(force = false) {
  busy.value = true
  notice.value = null
  try {
    const diff = await store.reimport(force)
    notice.value = diff.created_version
      ? {
          type: 'success',
          text:
            `Версия ${diff.version}: всего ${diff.rows_total}, ` +
            `добавлено ${diff.added.length}, обновлено ${diff.updated.length}, ` +
            `удалено ${diff.removed.length}, без изменений ${diff.unchanged}.`,
        }
      : { type: 'info', text: `Каталог не изменился, версия прежняя: ${diff.version}.` }
  } catch (error) {
    notice.value = { type: 'danger', text: error.message }
  } finally {
    busy.value = false
  }
}
</script>

<template>
  <div>
    <div class="d-flex flex-wrap justify-content-between align-items-center mb-3 gap-2">
      <div>
        <h1 class="h4 mb-0">Каталог</h1>
        <p class="text-secondary small mb-0">
          {{ store.meta.total.toLocaleString('ru-RU') }} позиций
          <span v-if="store.stats?.catalog_version"> · версия {{ store.stats.catalog_version }}</span>
        </p>
      </div>
      <div class="d-flex gap-2">
        <button class="btn btn-sm btn-outline-secondary" :disabled="busy" @click="reimport(false)">
          Переимпортировать CSV
        </button>
        <button class="btn btn-sm btn-outline-danger" :disabled="busy || !store.isFiltered"
                @click="bulk(false)">
          Выключить фильтр из подбора
        </button>
        <button class="btn btn-sm btn-outline-success" :disabled="busy || !store.isFiltered"
                @click="bulk(null)">
          Вернуть в подбор
        </button>
      </div>
    </div>

    <div v-if="notice" :class="`alert alert-${notice.type} py-2 small`" role="alert">
      {{ notice.text }}
    </div>
    <div v-if="store.error" class="alert alert-danger py-2 small" role="alert">
      {{ store.error }}
    </div>
    <div v-if="store.lastImport?.warnings?.length" class="alert alert-warning py-2 small">
      <div class="fw-semibold mb-1">Каталог сообщает о своих же строках:</div>
      <ul class="mb-0 ps-3">
        <li v-for="warning in store.lastImport.warnings" :key="warning.item_id">
          #{{ warning.item_id }} {{ warning.name }} — {{ warning.message }}
        </li>
      </ul>
    </div>

    <CatalogFilters />

    <div class="card mb-3">
      <div class="card-body p-0">
        <CatalogTable />
      </div>
      <div class="card-footer d-flex flex-wrap justify-content-between align-items-center gap-2 py-2">
        <div class="d-flex align-items-center gap-2">
          <label class="small text-secondary mb-0" for="per-page">На странице</label>
          <select id="per-page" class="form-select form-select-sm w-auto" :value="store.perPage"
                  @change="store.setPerPage(Number($event.target.value))">
            <option :value="25">25</option>
            <option :value="50">50</option>
            <option :value="100">100</option>
          </select>
          <span v-if="store.loading" class="spinner-border spinner-border-sm text-secondary"
                role="status" aria-label="Загрузка"></span>
        </div>
        <nav v-if="store.meta.pages > 1" aria-label="Страницы каталога">
          <ul class="pagination pagination-sm mb-0">
            <li class="page-item" :class="{ disabled: store.meta.page === 1 }">
              <button class="page-link" @click="store.goToPage(store.meta.page - 1)">←</button>
            </li>
            <li v-if="pages[0] > 1" class="page-item">
              <button class="page-link" @click="store.goToPage(1)">1</button>
            </li>
            <li v-if="pages[0] > 2" class="page-item disabled"><span class="page-link">…</span></li>
            <li v-for="page in pages" :key="page" class="page-item"
                :class="{ active: page === store.meta.page }">
              <button class="page-link" @click="store.goToPage(page)">{{ page }}</button>
            </li>
            <li v-if="pages.at(-1) < store.meta.pages - 1" class="page-item disabled">
              <span class="page-link">…</span>
            </li>
            <li v-if="pages.at(-1) < store.meta.pages" class="page-item">
              <button class="page-link" @click="store.goToPage(store.meta.pages)">
                {{ store.meta.pages }}
              </button>
            </li>
            <li class="page-item" :class="{ disabled: store.meta.page === store.meta.pages }">
              <button class="page-link" @click="store.goToPage(store.meta.page + 1)">→</button>
            </li>
          </ul>
        </nav>
      </div>
    </div>

    <div class="row g-3">
      <div class="col-12 col-xl-8">
        <SpecificPriceHistogram :distribution="store.stats?.current"
                                title="Распределение ₽/г по текущему фильтру" />
      </div>
      <div class="col-12 col-xl-4">
        <div class="card h-100">
          <div class="card-header py-2 fw-semibold">Перцентили ₽/г по пулам</div>
          <div class="table-responsive">
            <table class="table table-sm mb-0">
              <thead class="table-light">
                <tr>
                  <th scope="col">Пул</th>
                  <th scope="col" class="cell-number">n</th>
                  <th v-for="key in percentileKeys" :key="key" scope="col" class="cell-number">
                    p{{ key.padStart(2, '0') }}
                  </th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="pool in pools" :key="pool.pool">
                  <td>{{ pool.pool }}</td>
                  <td class="cell-number text-secondary">{{ pool.count }}</td>
                  <td v-for="key in percentileKeys" :key="key" class="cell-number">
                    {{ formatSpecific(pool.percentiles[key]) }}
                  </td>
                </tr>
              </tbody>
            </table>
          </div>
          <div class="card-footer small text-secondary py-2">
            Только <code>kind=food</code> с реальной граммовкой. Эти же числа читает
            проверка достижимости брифа.
          </div>
        </div>
      </div>
    </div>
  </div>
</template>
