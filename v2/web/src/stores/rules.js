import { defineStore } from 'pinia'
import { api, sumShares } from '../api.js'

// The page holds a **draft**: the manager edits a copy, sees what the server thinks of
// it, and only then saves. Nothing on this page writes to the database on a keystroke —
// every save creates a version, and a version per keystroke is not a history.
const FORMATS = ['buffet', 'banquet', 'coffee_break', 'delivery']

//: Слот, который добавляет кнопка «Добавить слот». Доля нулевая: менеджер обязан
//: сам решить, у кого он забирает вес, иначе Σ молча перестала бы сходиться.
const BLANK_SLOT = {
  key: '',
  title: '',
  kind: 'food',
  filters: { events: [], sections: [], submenus: [], name_query: '', protein: 'any' },
  count: { target: 1, min: 1, max: 2 },
  weight_share: '0',
  cost_share: null,
  // Норма на всю категорию: сумма порций равна числу гостей (ответ заказчика 1.12).
  portion: { per_guest: { target: '1', min: '1', max: '1' }, rounding: 'ceil', mode: 'per_slot' },
  required: true,
  optional_trigger: null,
  groups: [],
  note: '',
}

export const useRulesStore = defineStore('rules', {
  state: () => ({
    format: 'buffet',
    formats: FORMATS,
    summaries: [],
    // Шаблон: серверное состояние и черновик рядом, чтобы «Отменить правки» был дешёвым.
    server: null,
    draft: null,
    yaml: '',
    yamlMode: false,
    validation: null,
    pools: [],
    // Нормы: то же самое, отдельной парой.
    rules: null,
    rulesDraft: null,
    rulesYaml: '',
    rulesYamlMode: false,
    rulesGroups: [],
    rulesValidation: null,
    versions: [],
    version: null,
    loading: false,
    saving: false,
    error: null,
    notice: null,
  }),
  getters: {
    //: Слоты, по которым считается Σ: несущие вес и не опциональные (инвариант I8).
    baseSlots(state) {
      return (state.draft?.slots ?? []).filter(
        (slot) => ['food', 'shared'].includes(slot.kind) && !slot.optional_trigger,
      )
    },
    shareTotal() {
      return sumShares(this.baseSlots.map((slot) => slot.weight_share))
    },
    shareBalanced() {
      return this.shareTotal === '1.0000'
    },
    poolBySlot(state) {
      return Object.fromEntries(state.pools.map((pool) => [pool.slot, pool]))
    },
    dirty(state) {
      if (!state.draft || !state.server) return false
      return JSON.stringify(state.draft) !== JSON.stringify(state.server)
    },
    rulesDirty(state) {
      if (!state.rulesDraft || !state.rules) return false
      return JSON.stringify(state.rulesDraft) !== JSON.stringify(state.rules)
    },
    findingsBySlot(state) {
      const grouped = {}
      for (const finding of state.validation?.findings ?? []) {
        if (!finding.slot) continue
        ;(grouped[finding.slot] ??= []).push(finding)
      }
      return grouped
    },
    templateFindings(state) {
      return (state.validation?.findings ?? []).filter((finding) => !finding.slot)
    },
  },
  actions: {
    async loadAll() {
      this.loading = true
      this.error = null
      try {
        const [summaries, versions] = await Promise.all([api.templates(), api.ruleVersions()])
        this.summaries = summaries.templates
        this.version = summaries.version
        this.versions = versions
        await Promise.all([this.loadTemplate(this.format), this.loadRules()])
      } catch (error) {
        this.error = error.message
      } finally {
        this.loading = false
      }
    },

    async loadTemplate(format) {
      this.format = format
      const body = await api.template(format)
      this.apply(body)
    },

    apply(body) {
      this.server = body.template
      this.draft = structuredClone(body.template)
      this.yaml = body.yaml
      this.validation = body.validation
      this.pools = body.pools
      this.version = body.version
    },

    async loadRules() {
      const body = await api.rules()
      this.rules = body.rules
      this.rulesDraft = structuredClone(body.rules)
      this.rulesYaml = body.yaml
      this.rulesGroups = body.groups
      this.rulesValidation = body.validation
      this.version = body.version
    },

    // The server owns the verdict: the same validation the save will run, only without
    // writing. The Σ badge updates instantly from `shareTotal`; everything else — pool
    // sizes, ranges, unknown triggers — needs the catalog and comes from here.
    async revalidate() {
      if (!this.draft) return
      try {
        const body = await api.validateTemplate(this.format, this.payload())
        this.validation = body.validation
        this.pools = body.pools
        this.yaml = body.yaml
        this.error = null
      } catch (error) {
        this.error = error.message
      }
    },

    payload() {
      return this.yamlMode ? { yaml: this.yaml } : { template: this.draft }
    },

    async saveTemplate(author, note) {
      this.saving = true
      this.error = null
      this.notice = null
      try {
        const saved = await api.saveTemplate(this.format, { ...this.payload(), author, note })
        this.notice = saved.created
          ? `Сохранено, версия правил ${saved.version}.`
          : `Ничего не изменилось, версия прежняя: ${saved.version}.`
        await this.loadTemplate(this.format)
        this.summaries = (await api.templates()).templates
        this.versions = await api.ruleVersions()
      } catch (error) {
        this.error = error.message
        if (error.details?.findings) {
          this.validation = { ok: false, weight_share_total: this.shareTotal, findings: error.details.findings }
        }
      } finally {
        this.saving = false
      }
    },

    async saveRules(author, note) {
      this.saving = true
      this.error = null
      this.notice = null
      try {
        const payload = this.rulesYamlMode ? { yaml: this.rulesYaml } : { rules: this.rulesDraft }
        const saved = await api.saveRules({ ...payload, author, note })
        this.notice = saved.created
          ? `Сохранено, версия правил ${saved.version}: ${saved.changed.join(', ')}.`
          : `Ничего не изменилось, версия прежняя: ${saved.version}.`
        await this.loadRules()
        this.versions = await api.ruleVersions()
      } catch (error) {
        this.error = error.message
        if (error.details?.findings) {
          this.rulesValidation = { ok: false, weight_share_total: '0', findings: error.details.findings }
        }
      } finally {
        this.saving = false
      }
    },

    reset() {
      this.draft = structuredClone(this.server)
      this.notice = null
      this.error = null
      this.revalidate()
    },

    resetRules() {
      this.rulesDraft = structuredClone(this.rules)
      this.notice = null
      this.error = null
    },

    addSlot() {
      this.draft.slots.push(structuredClone(BLANK_SLOT))
    },

    removeSlot(index) {
      this.draft.slots.splice(index, 1)
      this.revalidate()
    },

    moveSlot(from, to) {
      if (to < 0 || to >= this.draft.slots.length) return
      const [slot] = this.draft.slots.splice(from, 1)
      this.draft.slots.splice(to, 0, slot)
    },

    // «Разложить поровну» — не магия балансировщика, а ровно то же правило, что в
    // `validation.redistribute`: остаток от округления забирает крупнейший слот, чтобы
    // сумма была 1, а не 0,9999.
    distributeEvenly() {
      const slots = this.baseSlots
      if (!slots.length) return
      const each = Math.floor(10000 / slots.length)
      const shares = slots.map(() => each)
      shares[0] += 10000 - each * slots.length
      slots.forEach((slot, index) => {
        slot.weight_share = (shares[index] / 10000).toFixed(4)
      })
      this.revalidate()
    },
  },
})
