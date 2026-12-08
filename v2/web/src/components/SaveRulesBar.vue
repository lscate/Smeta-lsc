<script setup>
// Каждое сохранение создаёт версию с автором и комментарием (05-data-model.md, 3):
// без них история версий отвечает «что», но никогда «зачем».
import { computed, ref } from 'vue'

const props = defineProps({
  dirty: { type: Boolean, default: false },
  saving: { type: Boolean, default: false },
  blocked: { type: Boolean, default: false },
  blockedReason: { type: String, default: '' },
})
const emit = defineEmits(['save', 'reset'])

const author = ref('')
const note = ref('')

// Автор обязателен: версия без автора отвечает «что поменялось», но никогда «кто и зачем»,
// а именно это спрашивают через месяц. Комментарий остаётся на совести автора.
const blockedHere = computed(() => props.blocked || !author.value.trim())
const reason = computed(() =>
  props.blocked ? props.blockedReason : 'Укажите автора — без него история версий бесполезна.',
)

function save() {
  emit('save', author.value.trim(), note.value.trim())
  note.value = ''
}
</script>

<template>
  <div class="card">
    <div class="card-body py-2 d-flex flex-wrap align-items-center gap-2">
      <input v-model="author" class="form-control form-control-sm w-auto" placeholder="Автор"
             style="min-width: 10rem" />
      <input v-model="note" class="form-control form-control-sm flex-grow-1"
             placeholder="Что и зачем меняем — попадёт в историю версий" />
      <button class="btn btn-sm btn-outline-secondary" :disabled="!props.dirty || props.saving"
              @click="emit('reset')">
        Отменить правки
      </button>
      <button class="btn btn-sm btn-primary" :disabled="props.saving || blockedHere"
              :title="blockedHere ? reason : ''" @click="save">
        <span v-if="props.saving" class="spinner-border spinner-border-sm me-1" role="status"></span>
        Сохранить новую версию
      </button>
    </div>
    <div v-if="blockedHere" class="card-footer py-1 small text-danger">
      {{ reason }}
    </div>
  </div>
</template>
