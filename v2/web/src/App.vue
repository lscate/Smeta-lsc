<script setup>
// Навигация 07-ui.md. Реализованы каталог, правила и быстрый прогон отладки; остальные страницы появятся
// со своими этапами и пока помечены как недоступные, чтобы форма была видна.
const ready = [
  { to: '/catalog', title: 'Каталог' },
  { to: '/rules', title: 'Правила' },
  { to: '/debug', title: 'Отладка' },
  { to: '/presets', title: 'Типовые сметы' },
]
const planned = ['Теги', 'Сметы']
</script>

<template>
  <div class="min-vh-100 bg-body-tertiary">
    <nav class="navbar navbar-expand bg-body border-bottom">
      <div class="container-fluid px-3 px-md-4 flex-nowrap">
        <span class="navbar-brand fw-semibold d-none d-md-inline">AI&nbsp;Catering <small class="text-secondary">v2</small></span>
        <!-- On a phone (Mini App) the links scroll sideways instead of wrapping. -->
        <ul class="navbar-nav flex-nowrap overflow-auto text-nowrap">
          <li v-for="page in ready" :key="page.to" class="nav-item">
            <RouterLink class="nav-link" active-class="active fw-semibold" :to="page.to">
              {{ page.title }}
            </RouterLink>
          </li>
          <li v-for="page in planned" :key="page" class="nav-item">
            <span class="nav-link disabled" :title="`Появится на своём этапе роадмапа`">{{ page }}</span>
          </li>
        </ul>
      </div>
    </nav>
    <main class="container-fluid px-2 px-md-4 py-3">
      <RouterView />
    </main>
  </div>
</template>
