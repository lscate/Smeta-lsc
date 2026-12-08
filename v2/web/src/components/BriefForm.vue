<script setup>
// Левая колонка `/debug`: бриф как форма. Поля — ровно те, что есть в `Brief`
// (05-data-model.md, 1); текстовые поля разбираются в бриф в сторе, а не здесь.
import { FORMATS, SHARED_GROUPS, useDebugStore } from '../stores/debug.js'

const store = useDebugStore()
const emit = defineEmits(['run', 'reseed'])

const TRISTATE = [
  { value: '', title: 'по норме' },
  { value: 'yes', title: 'да' },
  { value: 'no', title: 'нет' },
]
</script>

<template>
  <form class="card" @submit.prevent="emit('run')">
    <div class="card-header py-2 fw-semibold d-flex justify-content-between align-items-center">
      Бриф
      <button type="button" class="btn btn-link btn-sm p-0 text-secondary" @click="store.reset()">
        сбросить
      </button>
    </div>
    <div class="card-body brief-form">
      <div class="mb-2">
        <div class="form-label small mb-1">Формат (этапы)</div>
        <div class="d-flex flex-wrap gap-2">
          <div v-for="format in FORMATS" :key="format.value" class="form-check form-check-inline me-0">
            <input :id="`f-${format.value}`" v-model="store.form.formats" class="form-check-input"
                   type="checkbox" :value="format.value" />
            <label class="form-check-label small" :for="`f-${format.value}`">{{ format.title }}</label>
          </div>
        </div>
      </div>

      <div class="row g-2 mb-2">
        <div class="col-6">
          <label class="form-label small mb-1" for="b-guests">Гостей</label>
          <input id="b-guests" v-model="store.form.guests" class="form-control form-control-sm cell-number"
                 type="number" min="1" />
        </div>
        <div class="col-6">
          <label class="form-label small mb-1" for="b-city">Город</label>
          <input id="b-city" v-model="store.form.city" class="form-control form-control-sm" />
        </div>
        <div class="col-6">
          <label class="form-label small mb-1" for="b-bpg">Бюджет на гостя, ₽</label>
          <input id="b-bpg" v-model="store.form.budget_per_guest" class="form-control form-control-sm cell-number"
                 :disabled="!!store.form.budget_total" />
        </div>
        <div class="col-6">
          <label class="form-label small mb-1" for="b-total">или весь бюджет, ₽</label>
          <input id="b-total" v-model="store.form.budget_total" class="form-control form-control-sm cell-number" />
        </div>
        <div class="col-6">
          <label class="form-label small mb-1" for="b-grams">Граммовка, г/гость</label>
          <input id="b-grams" v-model="store.form.grams_per_guest" class="form-control form-control-sm cell-number"
                 placeholder="по шаблону" />
        </div>
        <div class="col-6">
          <label class="form-label small mb-1" for="b-desserts">Десерты</label>
          <select id="b-desserts" v-model="store.form.include_desserts" class="form-select form-select-sm">
            <option value="">не сказано</option>
            <option value="yes">нужны</option>
            <option value="no">не нужны</option>
          </select>
        </div>
      </div>

      <div class="mb-2">
        <label class="form-label small mb-1" for="b-excl">Запреты — по одному в строке</label>
        <textarea id="b-excl" v-model="store.form.exclusions" class="form-control form-control-sm" rows="2"
                  placeholder="без свинины: свинина / бекон&#10;без горячего"></textarea>
      </div>
      <div class="mb-2">
        <label class="form-label small mb-1" for="b-pref">Пожелания</label>
        <textarea id="b-pref" v-model="store.form.preferences" class="form-control form-control-sm" rows="2"
                  placeholder="+брускетты&#10;=Цезарь с курицей&#10;гарниры"></textarea>
        <div class="rules-hint text-secondary mt-1">
          «фраза: вариант / вариант». «+» — побольше, «=» — конкретное блюдо.
        </div>
      </div>
      <div class="mb-2">
        <label class="form-label small mb-1" for="b-fixed">Точные количества</label>
        <textarea id="b-fixed" v-model="store.form.fixed" class="form-control form-control-sm" rows="1"
                  placeholder="Салаты: 25"></textarea>
      </div>

      <details class="mb-2 small">
        <summary class="text-secondary">Блюда в стол, напитки, обслуживание</summary>
        <div class="mt-2">
          <div class="form-label small mb-1">Клиент отказался от</div>
          <div v-for="group in SHARED_GROUPS" :key="group" class="form-check">
            <input :id="`p-${group}`" v-model="store.form.refused_plates" class="form-check-input"
                   type="checkbox" :value="group" />
            <label class="form-check-label small" :for="`p-${group}`">{{ group }}</label>
          </div>
        </div>
        <div class="mt-2">
          <label class="form-label small mb-1" for="b-drinks">Напитки по запросу</label>
          <textarea id="b-drinks" v-model="store.form.drinks" class="form-control form-control-sm" rows="1"
                    placeholder="лимонад"></textarea>
        </div>
        <div class="row g-2 mt-1">
          <div v-for="field in [['needs_service', 'Официанты'], ['needs_cooks', 'Повара'], ['needs_tableware', 'Сервировка']]"
               :key="field[0]" class="col-4">
            <label class="form-label small mb-1">{{ field[1] }}</label>
            <select v-model="store.form[field[0]]" class="form-select form-select-sm">
              <option v-for="option in TRISTATE" :key="option.value" :value="option.value">{{ option.title }}</option>
            </select>
          </div>
          <div class="col-6">
            <label class="form-label small mb-1" for="b-comm">Комиссия, %</label>
            <input id="b-comm" v-model="store.form.commission_percent" class="form-control form-control-sm cell-number"
                   placeholder="по норме" />
          </div>
          <div class="col-6">
            <label class="form-label small mb-1" for="b-log">Логистика, ₽</label>
            <input id="b-log" v-model="store.form.logistics_total" class="form-control form-control-sm cell-number"
                   placeholder="по тарифу" />
          </div>
        </div>
      </details>

      <div class="row g-2 mb-3">
        <div class="col-6">
          <label class="form-label small mb-1" for="b-seed">Seed</label>
          <input id="b-seed" v-model="store.seed" class="form-control form-control-sm cell-number"
                 placeholder="из брифа" />
        </div>
        <div class="col-6">
          <label class="form-label small mb-1" for="b-rules">Правила</label>
          <select id="b-rules" v-model="store.rulesVersion" class="form-select form-select-sm">
            <option value="">текущие</option>
            <option v-for="version in store.versions" :key="version.version" :value="version.version">
              {{ version.version }}{{ version.note ? ` — ${version.note}` : '' }}
            </option>
          </select>
        </div>
      </div>

      <div class="d-flex gap-2">
        <button type="submit" class="btn btn-primary btn-sm flex-grow-1" :disabled="store.loading">
          <span v-if="store.loading" class="spinner-border spinner-border-sm me-1" role="status"></span>
          Пересчитать
        </button>
        <button type="button" class="btn btn-outline-secondary btn-sm" :disabled="store.loading"
                title="Тот же бриф, новый seed" @click="emit('reseed')">
          Пересобрать
        </button>
      </div>
    </div>
  </form>
</template>
