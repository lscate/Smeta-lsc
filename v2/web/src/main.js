import { createApp } from 'vue'
import { createPinia } from 'pinia'
import { createRouter, createWebHistory } from 'vue-router'

import 'bootstrap/dist/css/bootstrap.min.css'
import 'bootstrap/dist/js/bootstrap.bundle.min.js'
import './style.css'

import App from './App.vue'
import CatalogPage from './pages/CatalogPage.vue'
import RulesPage from './pages/RulesPage.vue'
import DebugPage from './pages/DebugPage.vue'
import EstimatePage from './pages/EstimatePage.vue'
import PresetsPage from './pages/PresetsPage.vue'

// Stages 1–3: the catalog, the rules and the quick run of `/debug`. The remaining pages
// of 07-ui.md arrive with their own stages; the navigation shows them disabled.
const router = createRouter({
  history: createWebHistory(),
  routes: [
    { path: '/', redirect: '/catalog' },
    { path: '/catalog', name: 'catalog', component: CatalogPage },
    { path: '/rules', name: 'rules', component: RulesPage },
    { path: '/debug', name: 'debug', component: DebugPage },
    { path: '/presets', name: 'presets', component: PresetsPage },
    { path: '/estimates/:id', name: 'estimate', component: EstimatePage },
  ],
})

// Opened as a Telegram Mini App: full height at once.
window.Telegram?.WebApp?.ready()
window.Telegram?.WebApp?.expand()

createApp(App).use(createPinia()).use(router).mount('#app')
