<script setup>
import { onMounted, ref } from 'vue'
import NormsEditor from '../components/NormsEditor.vue'
import TemplateEditor from '../components/TemplateEditor.vue'
import { useRulesStore } from '../stores/rules.js'

const store = useRulesStore()
const tab = ref('templates')

onMounted(() => store.loadAll())
</script>

<template>
  <div>
    <div class="d-flex flex-wrap justify-content-between align-items-center mb-3 gap-2">
      <div>
        <h1 class="h4 mb-0">Правила</h1>
        <p class="text-secondary small mb-0">
          Состав форматов и нормы — данные, а не код.
          <span v-if="store.version"> Текущая версия {{ store.version }}.</span>
        </p>
      </div>
      <details v-if="store.versions.length" class="small">
        <summary class="text-secondary">История версий ({{ store.versions.length }})</summary>
        <ul class="list-unstyled mb-0 mt-1 rules-history">
          <li v-for="version in store.versions" :key="version.version">
            <code>{{ version.version }}</code>
            <span class="text-secondary ms-1">{{ version.created_at }}</span>
            <span v-if="version.author" class="ms-1">· {{ version.author }}</span>
            <span v-if="version.note" class="text-secondary ms-1">· {{ version.note }}</span>
          </li>
        </ul>
      </details>
    </div>

    <div v-if="store.notice" class="alert alert-success py-2 small" role="alert">
      {{ store.notice }}
    </div>
    <div v-if="store.error" class="alert alert-danger py-2 small" role="alert">
      {{ store.error }}
    </div>

    <ul class="nav nav-tabs mb-3">
      <li class="nav-item">
        <button class="nav-link" :class="{ active: tab === 'templates' }" @click="tab = 'templates'">
          Шаблоны форматов
        </button>
      </li>
      <li class="nav-item">
        <button class="nav-link" :class="{ active: tab === 'norms' }" @click="tab = 'norms'">
          Нормы и тарифы
        </button>
      </li>
    </ul>

    <div v-if="store.loading" class="text-secondary small">
      <span class="spinner-border spinner-border-sm me-1" role="status"></span> Загрузка…
    </div>
    <TemplateEditor v-else-if="tab === 'templates'" />
    <NormsEditor v-else />
  </div>
</template>
