<script setup>
import { computed, onMounted, ref } from 'vue'
import { useRoute } from 'vue-router'
import EstimateSheet from '../components/EstimateSheet.vue'
import EstimateChat from '../components/EstimateChat.vue'
import { api, formatMoney } from '../api.js'
import { useDebugStore } from '../stores/debug.js'

const route = useRoute()
const store = useDebugStore()
const estimateId = Number(route.params.id)
const loading = ref(false)
const error = ref('')
const pickerQuery = ref('')
const pickerRows = ref([])
const custom = ref({ name: '', quantity: '1', output: '0', unit: 'шт', base_price: '0' })
const brief = ref(null)
const result = computed(() => store.result)

function accept(response) {
  brief.value = response.brief
  store.result = response.result
  store.selectedLine = null
}

async function load() {
  loading.value = true
  try {
    const saved = await api.estimate(estimateId)
    brief.value = saved.brief
    store.result = saved.result
  } catch (requestError) {
    error.value = requestError.message
  } finally {
    loading.value = false
  }
}

async function updateLine(lineId, edit) {
  loading.value = true
  try { accept(await api.updateEstimateLine(estimateId, lineId, edit)) }
  catch (requestError) { error.value = requestError.message }
  finally { loading.value = false }
}

async function deleteLine(lineId) {
  if (!window.confirm('Удалить строку из сметы?')) return
  loading.value = true
  try { accept(await api.deleteEstimateLine(estimateId, lineId)) }
  catch (requestError) { error.value = requestError.message }
  finally { loading.value = false }
}

async function searchCatalog() {
  if (!pickerQuery.value.trim()) return
  try {
    const response = await api.items({ q: pickerQuery.value, page: 1, per_page: 25, sort: 'specific_price' })
    pickerRows.value = response.items
  } catch (requestError) { error.value = requestError.message }
}

async function addCatalog(item) {
  loading.value = true
  try {
    accept(await api.addEstimateLine(estimateId, { item_id: item.id, quantity: '1' }))
    pickerRows.value = []
    pickerQuery.value = ''
  } catch (requestError) { error.value = requestError.message }
  finally { loading.value = false }
}

async function addCustom() {
  loading.value = true
  try {
    accept(await api.addEstimateLine(estimateId, { ...custom.value }))
    custom.value = { name: '', quantity: '1', output: '0', unit: 'шт', base_price: '0' }
  } catch (requestError) { error.value = requestError.message }
  finally { loading.value = false }
}

async function undo() {
  loading.value = true
  try { accept(await api.undoEstimate(estimateId)) }
  catch (requestError) { error.value = requestError.message }
  finally { loading.value = false }
}

onMounted(load)
</script>

<template>
  <div class="d-flex justify-content-between align-items-start mb-3 gap-3">
    <div>
      <h1 class="h4 mb-1">Смета #{{ estimateId }}</h1>
      <div v-if="brief" class="small text-secondary">
        {{ result?.guests ?? brief.guests }} гостей · {{ brief.formats.join(', ') }} · {{ result?.address || result?.brief?.city || brief.city }}
      </div>
    </div>
    <button class="btn btn-outline-secondary btn-sm" :disabled="loading" @click="undo">Отменить правку</button>
  </div>
  <div v-if="error" class="alert alert-danger py-2">{{ error }}</div>
  <div v-if="loading" class="text-secondary small mb-2">Обновление…</div>
  <div v-if="result" class="row g-3">
    <section class="col-12 col-xxl-9">
      <div class="row g-2 mb-3">
        <div class="col-md-6"><div class="card card-body py-2"><small>Стоимость на человека</small><strong>{{ formatMoney(result.totals.cost_per_guest, 2) }} ₽</strong></div></div>
        <div class="col-md-6"><div class="card card-body py-2"><small>Вес на человека</small><strong>{{ formatMoney(result.totals.grams_per_guest, 1) }} г</strong></div></div>
      </div>
      <EstimateSheet editable @update-line="updateLine" @delete-line="deleteLine" />
      <div class="card mt-3">
        <div class="card-header fw-semibold">Добавить строку из каталога</div>
        <div class="card-body">
          <form class="input-group mb-2" @submit.prevent="searchCatalog">
            <input v-model="pickerQuery" class="form-control" placeholder="Название блюда" />
            <button class="btn btn-outline-primary">Найти</button>
          </form>
          <div v-if="pickerRows.length" class="list-group mb-3">
            <button v-for="item in pickerRows" :key="item.id" class="list-group-item list-group-item-action d-flex justify-content-between"
                    :disabled="loading" @click="addCatalog(item)">
              <span><small class="text-secondary">#{{ item.id }}</small> {{ item.name }}</span>
              <span>{{ formatMoney(item.price) }} ₽ · {{ formatMoney(item.output) }} {{ item.unit }}</span>
            </button>
          </div>
          <div class="fw-semibold small mb-2">Произвольная позиция</div>
          <div class="row g-2 align-items-end">
            <div class="col-lg-4"><label class="form-label small">Название</label><input v-model="custom.name" class="form-control form-control-sm" /></div>
            <div class="col-6 col-lg-2"><label class="form-label small">Количество</label><input v-model="custom.quantity" class="form-control form-control-sm cell-number" /></div>
            <div class="col-6 col-lg-2"><label class="form-label small">Выход</label><input v-model="custom.output" class="form-control form-control-sm cell-number" /></div>
            <div class="col-6 col-lg-2"><label class="form-label small">Ед.</label><input v-model="custom.unit" class="form-control form-control-sm" /></div>
            <div class="col-6 col-lg-2"><label class="form-label small">Цена за ед., ₽</label><input v-model="custom.base_price" class="form-control form-control-sm cell-number" /></div>
            <div class="col-12"><button class="btn btn-sm btn-primary" :disabled="loading || !custom.name.trim()" @click="addCustom">Добавить</button></div>
          </div>
        </div>
      </div>
    </section>
    <aside class="col-12 col-xxl-3"><EstimateChat :estimate-id="estimateId" @applied="accept" /></aside>
  </div>
</template>
