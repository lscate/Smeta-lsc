import { defineStore } from 'pinia'
import { api } from '../api.js'

// «Быстрый прогон» страницы `/debug` (07-ui.md, 6): форма брифа → `POST /api/plan/preview`.
// Ничего не сохраняется. Бриф целиком живёт в URL, чтобы прогон можно было переслать
// ссылкой, а перезагрузка страницы не теряла то, что менеджер набрал.

export const FORMATS = [
  { value: 'buffet', title: 'Фуршет' },
  { value: 'banquet', title: 'Банкет' },
  { value: 'coffee_break', title: 'Кофе-брейк' },
  { value: 'delivery', title: 'Доставка' },
]

export const SHARED_GROUPS = [
  'Ассорти солений',
  'Мясное ассорти',
  'Ассорти сыров',
  'Овощное ассорти',
  'Фруктовая тарелка',
  'Хлебная корзина',
  'Рыбное ассорти',
]

// Форма хранит текст так, как его набирает человек; в бриф он превращается одной
// функцией `toBrief`, и никакой арифметики по дороге.
function blankForm() {
  return {
    formats: ['coffee_break'],
    guests: 50,
    budget_per_guest: '3000',
    budget_total: '',
    grams_per_guest: '300',
    city: 'Москва',
    exclusions: '',
    preferences: '',
    fixed: '',
    refused_plates: [],
    include_desserts: '',
    drinks: '',
    needs_service: '',
    needs_cooks: '',
    needs_tableware: '',
    commission_percent: '',
    logistics_total: '',
  }
}

function lines(text) {
  return String(text ?? '')
    .split('\n')
    .map((line) => line.trim())
    .filter(Boolean)
}

// «без свинины: свинина / бекон» — сырая фраза, двоеточие, варианты через «/».
// Без двоеточия вариантом служит сама фраза. «+» в начале пожелания — «побольше».
function constraint(line, { preference = false } = {}) {
  let raw = line
  let priority = 'normal'
  let scope = 'ingredient'
  if (preference && raw.startsWith('+')) {
    priority = 'more'
    raw = raw.slice(1).trim()
  }
  if (raw.startsWith('=')) {
    scope = 'dish'
    raw = raw.slice(1).trim()
  }
  const [head, tail] = raw.split(':')
  const variants = (tail ?? '').split('/').map((v) => v.trim()).filter(Boolean)
  return { raw: head.trim(), search_variants: variants, scope, priority }
}

function tristate(value) {
  if (value === 'yes') return true
  if (value === 'no') return false
  return null
}

export function toBrief(form) {
  const brief = {
    guests: Number(form.guests) || null,
    formats: form.formats,
    budget_per_guest: form.budget_total ? null : form.budget_per_guest || null,
    budget_total: form.budget_total || null,
    grams_per_guest: form.grams_per_guest || null,
    city: form.city,
    exclusions: lines(form.exclusions).map((line) => constraint(line)),
    preferences: lines(form.preferences).map((line) => constraint(line, { preference: true })),
    fixed_quantities: Object.fromEntries(
      lines(form.fixed)
        .map((line) => line.split(':').map((part) => part.trim()))
        .filter(([key, value]) => key && value),
    ),
    shared_plates: Object.fromEntries(form.refused_plates.map((group) => [group, false])),
    include_desserts: tristate(form.include_desserts),
    drink_requests: lines(form.drinks),
    needs_service: tristate(form.needs_service),
    needs_cooks: tristate(form.needs_cooks),
    needs_tableware: tristate(form.needs_tableware),
    commission_percent: form.commission_percent || null,
    logistics_total: form.logistics_total || null,
  }
  return brief
}

export const useDebugStore = defineStore('debug', {
  state: () => ({
    form: blankForm(),
    seed: null,
    rulesVersion: '',
    versions: [],
    result: null,
    loading: false,
    error: null,
    selectedLine: null,
  }),
  actions: {
    // URL ↔ форма. В URL лежит сама форма, а не бриф: так ссылка восстанавливает ровно
    // то, что было на экране, включая сырые формулировки запретов.
    fromQuery(query) {
      if (query.form) {
        try {
          this.form = { ...blankForm(), ...JSON.parse(query.form) }
        } catch {
          this.form = blankForm()
        }
      }
      this.seed = query.seed ? Number(query.seed) : null
      this.rulesVersion = query.rules ?? ''
    },
    toQuery() {
      const query = { form: JSON.stringify(this.form) }
      if (this.seed !== null && this.seed !== '') query.seed = String(this.seed)
      if (this.rulesVersion) query.rules = this.rulesVersion
      return query
    },
    async loadVersions() {
      try {
        this.versions = await api.ruleVersions()
      } catch {
        this.versions = []
      }
    },
    async run() {
      this.loading = true
      this.error = null
      try {
        this.result = await api.preview({
          brief: toBrief(this.form),
          seed: this.seed === null || this.seed === '' ? null : Number(this.seed),
          rules_version: this.rulesVersion || null,
          include_trace: true,
        })
        this.seed = this.result.seed
        const still = this.result.lines.find((line) => line.id === this.selectedLine?.id)
        this.selectedLine = still ?? null
      } catch (error) {
        this.error = error.code === 'BRIEF_INCOMPLETE'
          ? `Бриф неполный: не хватает ${error.details.missing.map((m) => MISSING[m] ?? m).join(', ')}`
          : error.message
        this.result = null
      } finally {
        this.loading = false
      }
    },
    reseed() {
      // «Пересобрать»: тот же бриф, новый seed. Вариативность обязательна (01, 10.1).
      this.seed = Math.floor(Math.random() * 2 ** 31)
    },
    reset() {
      this.form = blankForm()
      this.seed = null
      this.result = null
      this.selectedLine = null
    },
  },
})

const MISSING = {
  guests: 'числа гостей',
  formats: 'формата',
  budget: 'бюджета',
  city: 'города',
}
