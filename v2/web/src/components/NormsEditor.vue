<script setup>
// Вкладка «Нормы и тарифы» (07-ui.md, 5). Поля, их пояснения и колонка «в v1» приходят
// с сервера из метаданных модели: второй таблицы подписей, которую надо держать в
// синхроне, здесь нет.
import FindingList from './FindingList.vue'
import SaveRulesBar from './SaveRulesBar.vue'
import { useRulesStore } from '../stores/rules.js'

const store = useRulesStore()

const FORMAT_TITLES = {
  buffet: 'Фуршет',
  banquet: 'Банкет',
  coffee_break: 'Кофе-брейк',
  delivery: 'Доставка',
}

function valueOf(group, name) {
  return store.rulesDraft?.[group]?.[name]
}

// Нормы — три формы: скаляр, словарь по форматам и словарь по форматам с городами.
function shapeOf(value) {
  if (Array.isArray(value)) return 'list'
  if (value !== null && typeof value === 'object') {
    const first = Object.values(value)[0]
    return first !== null && typeof first === 'object' ? 'matrix' : 'per-format'
  }
  if (typeof value === 'boolean') return 'flag'
  return 'scalar'
}

function setScalar(group, name, raw) {
  store.rulesDraft[group][name] = raw
}
function setList(group, name, raw) {
  store.rulesDraft[group][name] = raw
    .split('\n')
    .map((item) => item.trim())
    .filter(Boolean)
}
function setPerFormat(group, name, key, raw) {
  const text = String(raw).trim()
  store.rulesDraft[group][name][key] = text === '' ? null : text
}
</script>

<template>
  <div v-if="store.rulesDraft">
    <div class="d-flex justify-content-end mb-3">
      <div class="form-check form-switch">
        <input id="rules-yaml" v-model="store.rulesYamlMode" class="form-check-input" type="checkbox" />
        <label class="form-check-label small" for="rules-yaml">YAML</label>
      </div>
    </div>

    <FindingList :findings="store.rulesValidation?.findings ?? []" />

    <div v-if="store.rulesYamlMode" class="card mb-3">
      <div class="card-header py-2 small text-secondary">
        Все нормы целиком. Сохраняется то, что в этом поле.
      </div>
      <textarea v-model="store.rulesYaml" class="form-control font-monospace border-0 rounded-0"
                rows="34" spellcheck="false"></textarea>
    </div>

    <div v-else class="row g-3">
      <div v-for="group in store.rulesGroups" :key="group.key" class="col-12 col-xl-6">
        <div class="card h-100">
          <div class="card-header py-2 fw-semibold">{{ group.title }}</div>
          <div class="table-responsive">
            <table class="table table-sm align-middle mb-0 rules-table">
              <tbody>
                <tr v-for="item in group.fields" :key="item.name">
                  <td style="width: 45%">
                    <div class="fw-semibold small">{{ item.name }}</div>
                    <div class="text-secondary rules-hint">{{ item.description }}</div>
                    <div v-if="item.v1" class="text-secondary rules-hint">
                      в v1: <span class="fst-italic">{{ item.v1 }}</span>
                    </div>
                  </td>
                  <td>
                    <template v-if="shapeOf(valueOf(group.key, item.name)) === 'flag'">
                      <div class="form-check form-switch mb-0">
                        <input v-model="store.rulesDraft[group.key][item.name]"
                               class="form-check-input" type="checkbox" />
                      </div>
                    </template>

                    <template v-else-if="shapeOf(valueOf(group.key, item.name)) === 'list'">
                      <textarea :value="valueOf(group.key, item.name).join('\n')"
                                class="form-control form-control-sm" rows="4"
                                @change="setList(group.key, item.name, $event.target.value)">
                      </textarea>
                    </template>

                    <template v-else-if="shapeOf(valueOf(group.key, item.name)) === 'per-format'">
                      <div v-for="(value, key) in valueOf(group.key, item.name)" :key="key"
                           class="input-group input-group-sm mb-1">
                        <span class="input-group-text rules-format">
                          {{ FORMAT_TITLES[key] ?? key }}
                        </span>
                        <input :value="value ?? ''" class="form-control cell-number"
                               placeholder="не нужно"
                               @change="setPerFormat(group.key, item.name, key, $event.target.value)" />
                      </div>
                    </template>

                    <template v-else-if="shapeOf(valueOf(group.key, item.name)) === 'matrix'">
                      <div v-for="(row, key) in valueOf(group.key, item.name)" :key="key"
                           class="input-group input-group-sm mb-1">
                        <span class="input-group-text rules-format">
                          {{ FORMAT_TITLES[key] ?? key }}
                        </span>
                        <input v-model="row.moscow" class="form-control cell-number"
                               title="Москва" />
                        <input v-model="row.region" class="form-control cell-number"
                               title="Регион" />
                      </div>
                      <div class="rules-hint text-secondary">Москва · регион</div>
                    </template>

                    <template v-else>
                      <div class="input-group input-group-sm">
                        <input :value="valueOf(group.key, item.name)"
                               class="form-control cell-number"
                               @change="setScalar(group.key, item.name, $event.target.value)" />
                        <span v-if="item.unit" class="input-group-text">{{ item.unit }}</span>
                      </div>
                    </template>
                  </td>
                </tr>
              </tbody>
            </table>
          </div>
        </div>
      </div>
    </div>

    <div class="mt-3">
      <SaveRulesBar
        :dirty="store.rulesDirty"
        :saving="store.saving"
        @save="(author, note) => store.saveRules(author, note)"
        @reset="store.resetRules()"
      />
    </div>
  </div>
</template>
