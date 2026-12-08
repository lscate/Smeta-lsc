import { defineStore } from 'pinia'
import { api } from '../api.js'

// The filter is the page's single piece of state: the table, the counters and the
// histogram are all views of the same query. The store owns it so the histogram can
// never show a different slice from the table.
const EMPTY_FILTER = {
  q: '',
  event: '',
  section: '',
  submenu: '',
  kind: '',
  protein: '',
  price_min: '',
  price_max: '',
  specific_min: '',
  specific_max: '',
  is_hit: null,
  auto_selectable: null,
  has_specific_price: null,
}

export const useCatalogStore = defineStore('catalog', {
  state: () => ({
    filter: { ...EMPTY_FILTER },
    page: 1,
    perPage: 50,
    sort: 'specific_price',
    order: 'asc',
    items: [],
    meta: { page: 1, per_page: 50, total: 0, pages: 1 },
    facets: { events: [], sections: [], submenus: [], kinds: [], proteins: [] },
    stats: null,
    loading: false,
    error: null,
    lastImport: null,
  }),
  getters: {
    // Only the keys the API understands, and only those that are actually set.
    query(state) {
      const params = {}
      for (const [key, value] of Object.entries(state.filter)) {
        if (value === '' || value === null || value === undefined) continue
        params[key] = value
      }
      return params
    },
    isFiltered(state) {
      return Object.entries(state.filter).some(
        ([key, value]) => value !== EMPTY_FILTER[key] && value !== '' && value !== null,
      )
    },
  },
  actions: {
    async load() {
      this.loading = true
      this.error = null
      try {
        const [items, stats] = await Promise.all([
          api.items({
            ...this.query,
            page: this.page,
            per_page: this.perPage,
            sort: this.sort,
            order: this.order,
          }),
          api.stats(this.query),
        ])
        this.items = items.items
        this.meta = items.meta
        this.stats = stats
      } catch (error) {
        this.error = error.message
      } finally {
        this.loading = false
      }
    },
    async loadFacets() {
      try {
        this.facets = await api.facets()
      } catch (error) {
        this.error = error.message
      }
    },
    applyFilter(patch) {
      this.filter = { ...this.filter, ...patch }
      this.page = 1
      return this.load()
    },
    resetFilter() {
      this.filter = { ...EMPTY_FILTER }
      this.page = 1
      return this.load()
    },
    setSort(field) {
      if (this.sort === field) {
        this.order = this.order === 'asc' ? 'desc' : 'asc'
      } else {
        this.sort = field
        this.order = 'asc'
      }
      this.page = 1
      return this.load()
    },
    goToPage(page) {
      this.page = Math.min(Math.max(1, page), this.meta.pages)
      return this.load()
    },
    setPerPage(value) {
      this.perPage = value
      this.page = 1
      return this.load()
    },
    async toggleItem(item, value, reason = null) {
      // Optimistic: the toggle has to feel instant across 1 100 rows. On failure the
      // server's answer wins and the row snaps back.
      const previous = { ...item }
      Object.assign(item, { auto_selectable: value ?? true })
      try {
        const updated = await api.toggle(item.id, { auto_selectable: value, reason })
        Object.assign(item, updated)
      } catch (error) {
        Object.assign(item, previous)
        this.error = error.message
        throw error
      }
    },
    async bulkToggle(value, reason, expectedCount) {
      const result = await api.bulkToggle(this.query, {
        auto_selectable: value,
        reason,
        expected_count: expectedCount,
      })
      await this.load()
      return result.affected
    },
    async reimport(force = false) {
      this.lastImport = await api.reimport({ force })
      await this.load()
      return this.lastImport
    },
  },
})
