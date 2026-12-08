<script setup>
import { reactive, watch } from 'vue'
import { useCatalogStore } from '../stores/catalog.js'

const store = useCatalogStore()

// Local draft: typing in the search box must not fire a request per keystroke, and the
// ₽/г range is only meaningful once both ends are typed.
const draft = reactive({ ...store.filter })
watch(
  () => store.filter,
  (value) => Object.assign(draft, value),
  { deep: true },
)

let timer = null
function debouncedApply() {
  clearTimeout(timer)
  timer = setTimeout(() => store.applyFilter({ ...draft }), 300)
}

function apply() {
  clearTimeout(timer)
  store.applyFilter({ ...draft })
}

function reset() {
  clearTimeout(timer)
  store.resetFilter()
}

const KIND_TITLES = {
  food: 'Еда',
  drink: 'Напитки',
  staff: 'Персонал',
  equipment: 'Оборудование и посуда',
  logistics: 'Логистика',
  animation: 'Анимация',
  service: 'Прочие услуги',
}

const PROTEIN_TITLES = { meat: 'Мясо и птица', fish: 'Рыба и морепродукты', vegan: 'Веган' }
</script>

<template>
  <div class="card mb-3">
    <div class="card-body pb-2">
      <div class="row g-2 align-items-end">
        <div class="col-12 col-lg-4">
          <label class="form-label small mb-1" for="filter-q">Поиск по названию</label>
          <input id="filter-q" v-model="draft.q" type="search" class="form-control"
                 placeholder="«рыбу», «канапе с лососем»…" @input="debouncedApply" />
          <div class="form-text">Поиск по основам слов: «рыбу» находит «Рыбное ассорти».</div>
        </div>
        <div class="col-6 col-lg-2">
          <label class="form-label small mb-1" for="filter-event">Событие</label>
          <select id="filter-event" v-model="draft.event" class="form-select" @change="apply">
            <option value="">Любое</option>
            <option v-for="event in store.facets.events" :key="event" :value="event">{{ event }}</option>
          </select>
        </div>
        <div class="col-6 col-lg-3">
          <label class="form-label small mb-1" for="filter-section">Раздел</label>
          <select id="filter-section" v-model="draft.section" class="form-select" @change="apply">
            <option value="">Любой</option>
            <option v-for="section in store.facets.sections" :key="section" :value="section">
              {{ section }}
            </option>
          </select>
        </div>
        <div class="col-6 col-lg-3">
          <label class="form-label small mb-1" for="filter-kind">Тип строки</label>
          <select id="filter-kind" v-model="draft.kind" class="form-select" @change="apply">
            <option value="">Любой</option>
            <option v-for="kind in store.facets.kinds" :key="kind" :value="kind">
              {{ KIND_TITLES[kind] ?? kind }}
            </option>
          </select>
        </div>
      </div>

      <div class="collapse" id="filter-more">
        <hr class="my-3" />
        <div class="row g-2 align-items-end">
          <div class="col-6 col-lg-3">
            <label class="form-label small mb-1" for="filter-submenu">Подменю</label>
            <select id="filter-submenu" v-model="draft.submenu" class="form-select" @change="apply">
              <option value="">Любое</option>
              <option v-for="submenu in store.facets.submenus" :key="submenu" :value="submenu">
                {{ submenu }}
              </option>
            </select>
          </div>
          <div class="col-6 col-lg-2">
            <label class="form-label small mb-1" for="filter-protein">Белок</label>
            <select id="filter-protein" v-model="draft.protein" class="form-select" @change="apply">
              <option value="">Любой</option>
              <option v-for="protein in store.facets.proteins" :key="protein" :value="protein">
                {{ PROTEIN_TITLES[protein] ?? protein }}
              </option>
            </select>
          </div>
          <div class="col-6 col-lg-3">
            <label class="form-label small mb-1">Цена, ₽</label>
            <div class="input-group">
              <input v-model="draft.price_min" type="number" min="0" class="form-control"
                     placeholder="от" aria-label="Цена от" @change="apply" />
              <input v-model="draft.price_max" type="number" min="0" class="form-control"
                     placeholder="до" aria-label="Цена до" @change="apply" />
            </div>
          </div>
          <div class="col-6 col-lg-4">
            <label class="form-label small mb-1">Удельная цена, ₽/г</label>
            <div class="input-group">
              <input v-model="draft.specific_min" type="number" min="0" step="0.1"
                     class="form-control" placeholder="от" aria-label="₽/г от" @change="apply" />
              <input v-model="draft.specific_max" type="number" min="0" step="0.1"
                     class="form-control" placeholder="до" aria-label="₽/г до" @change="apply" />
            </div>
          </div>
        </div>
        <div class="d-flex flex-wrap gap-4 mt-3">
          <div class="form-check">
            <input id="filter-hit" v-model="draft.is_hit" class="form-check-input" type="checkbox"
                   :true-value="true" :false-value="null" @change="apply" />
            <label class="form-check-label small" for="filter-hit">Только хиты</label>
          </div>
          <div class="form-check">
            <input id="filter-blocked" v-model="draft.auto_selectable" class="form-check-input"
                   type="checkbox" :true-value="false" :false-value="null" @change="apply" />
            <label class="form-check-label small" for="filter-blocked">
              Только выключенные из подбора
            </label>
          </div>
          <div class="form-check">
            <input id="filter-specific" v-model="draft.has_specific_price" class="form-check-input"
                   type="checkbox" :true-value="true" :false-value="null" @change="apply" />
            <label class="form-check-label small" for="filter-specific">
              Только с удельной ценой
            </label>
          </div>
        </div>
      </div>

      <div class="d-flex justify-content-between align-items-center mt-2 pt-2">
        <button class="btn btn-sm btn-link px-0 text-decoration-none" type="button"
                data-bs-toggle="collapse" data-bs-target="#filter-more"
                aria-expanded="false" aria-controls="filter-more">
          Больше фильтров
        </button>
        <button v-if="store.isFiltered" class="btn btn-sm btn-outline-secondary" type="button"
                @click="reset">
          Сбросить фильтр
        </button>
      </div>
    </div>
  </div>
</template>
