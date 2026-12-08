<script setup>
// Findings arrive as codes with a payload; the wording is already Russian and comes from
// the core, so the component only decides colour and grouping (04, «Предупреждения»).
defineProps({
  findings: { type: Array, default: () => [] },
  title: { type: String, default: '' },
})

const STYLE = { error: 'danger', warning: 'warning' }
</script>

<template>
  <div v-if="findings.length" class="mb-2">
    <div v-if="title" class="small fw-semibold text-secondary mb-1">{{ title }}</div>
    <div
      v-for="(finding, index) in findings"
      :key="`${finding.code}-${finding.slot}-${index}`"
      :class="`alert alert-${STYLE[finding.severity] ?? 'secondary'} py-1 px-2 small mb-1`"
      role="alert"
    >
      <span class="badge text-bg-light font-monospace me-1">{{ finding.code }}</span>
      <span v-if="finding.slot" class="fw-semibold me-1">{{ finding.slot }}:</span>
      {{ finding.message }}
    </div>
  </div>
</template>
