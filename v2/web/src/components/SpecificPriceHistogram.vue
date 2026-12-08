<script setup>
import { computed } from 'vue'
import { formatSpecific } from '../api.js'

// Распределение ₽/г текущего фильтра с отметками перцентилей (07-ui.md, 1).
// Та же картинка, что читает feasibility, — менеджер видит её глазами.
const props = defineProps({
  distribution: { type: Object, default: null },
  title: { type: String, default: 'Распределение ₽/г' },
})

const WIDTH = 900
const HEIGHT = 170
const PADDING = { top: 14, right: 12, bottom: 30, left: 38 }

const plot = computed(() => ({
  width: WIDTH - PADDING.left - PADDING.right,
  height: HEIGHT - PADDING.top - PADDING.bottom,
}))

const buckets = computed(() => props.distribution?.histogram ?? [])
const peak = computed(() => Math.max(1, ...buckets.value.map((bucket) => bucket.count)))

// The bins are equal width, so index position is the honest x: it keeps the separated
// overflow bucket from stretching the axis and flattening everything else.
const bars = computed(() =>
  buckets.value.map((bucket, index) => {
    const barWidth = plot.value.width / buckets.value.length
    const height = (bucket.count / peak.value) * plot.value.height
    return {
      ...bucket,
      x: PADDING.left + index * barWidth,
      y: PADDING.top + plot.value.height - height,
      width: Math.max(1, barWidth - 1.5),
      height,
    }
  }),
)

const low = computed(() => Number(props.distribution?.min ?? 0))
const high = computed(() => {
  const last = buckets.value.at(-1)
  return last ? Number(last.to) : 1
})

function positionOf(value) {
  const numeric = Number(value)
  const index = buckets.value.findIndex(
    (bucket) => numeric >= Number(bucket.from) && numeric <= Number(bucket.to),
  )
  const barWidth = plot.value.width / Math.max(1, buckets.value.length)
  if (index < 0) {
    const span = high.value - low.value || 1
    const share = Math.min(1, Math.max(0, (numeric - low.value) / span))
    return PADDING.left + share * plot.value.width
  }
  const bucket = buckets.value[index]
  const span = Number(bucket.to) - Number(bucket.from) || 1
  return PADDING.left + (index + (numeric - Number(bucket.from)) / span) * barWidth
}

const markers = computed(() => {
  const values = props.distribution?.percentiles ?? {}
  return Object.entries(values).map(([share, value]) => ({
    share,
    value,
    x: positionOf(value),
  }))
})
</script>

<template>
  <div class="card">
    <div class="card-header d-flex justify-content-between align-items-center py-2">
      <span class="fw-semibold">{{ title }}</span>
      <span v-if="distribution" class="text-secondary small">
        {{ distribution.count }} позиций ·
        от {{ formatSpecific(distribution.min) }}
        до {{ formatSpecific(distribution.max) }} ₽/г
      </span>
    </div>
    <div class="card-body pt-2 pb-1">
      <p v-if="!distribution || !distribution.count" class="text-secondary small mb-2">
        В текущем фильтре нет позиций с удельной ценой: ₽/г считается только для блюд
        в граммах с ненулевым выходом.
      </p>
      <template v-else>
        <svg :viewBox="`0 0 ${WIDTH} ${HEIGHT}`" class="w-100" role="img"
             :aria-label="`Гистограмма распределения удельной цены, ${distribution.count} позиций`">
          <line :x1="PADDING.left" :y1="PADDING.top + plot.height"
                :x2="WIDTH - PADDING.right" :y2="PADDING.top + plot.height"
                stroke="currentColor" stroke-opacity="0.25" />
          <text :x="PADDING.left - 6" :y="PADDING.top + 8" text-anchor="end" class="histogram-label">
            {{ peak }}
          </text>
          <rect v-for="(bar, index) in bars" :key="index"
                :x="bar.x" :y="bar.y" :width="bar.width" :height="bar.height"
                :class="['histogram-bar', bar.overflow ? 'histogram-bar--overflow' : '']">
            <title>
              {{ formatSpecific(bar.from) }}–{{ formatSpecific(bar.to) }} ₽/г: {{ bar.count }}
              {{ bar.overflow ? ' (хвост выше p95)' : '' }}
            </title>
          </rect>
          <g v-for="marker in markers" :key="marker.share">
            <line :x1="marker.x" :y1="PADDING.top - 4" :x2="marker.x"
                  :y2="PADDING.top + plot.height" class="histogram-marker" />
            <text :x="marker.x" :y="HEIGHT - 16" text-anchor="middle" class="histogram-label">
              p{{ String(marker.share).padStart(2, '0') }}
            </text>
            <text :x="marker.x" :y="HEIGHT - 5" text-anchor="middle" class="histogram-label">
              {{ formatSpecific(marker.value) }}
            </text>
          </g>
        </svg>
        <p class="text-secondary small mb-1">
          Хвост выше p95 вынесен в отдельный серый столбец: одна позиция в 45 ₽/г иначе
          сплющивает всё распределение в первый интервал.
        </p>
      </template>
    </div>
  </div>
</template>
