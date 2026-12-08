<script setup>
import { onBeforeUnmount, ref } from 'vue'
import { api } from '../api.js'

const props = defineProps({ estimateId: { type: Number, required: true } })
const emit = defineEmits(['applied'])
const messages = ref([])
const text = ref('')
const pending = ref([])
const loading = ref(false)
const error = ref('')
const recording = ref(false)
const transcribing = ref(false)
const voiceNotice = ref('')
let audioContext = null
let microphone = null
let processor = null
let recordingTimer = null
let audioChunks = []

async function send() {
  const message = text.value.trim()
  if (!message || loading.value) return
  text.value = ''
  messages.value.push({ role: 'user', content: message })
  loading.value = true
  error.value = ''
  try {
    const response = await api.estimateChat(props.estimateId, {
      message,
      history: messages.value.slice(-12, -1),
    })
    messages.value.push({ role: 'assistant', content: response.reply })
    pending.value = response.edits
  } catch (requestError) {
    error.value = requestError.message
  } finally {
    loading.value = false
  }
}

async function apply() {
  loading.value = true
  try {
    const response = await api.applyEstimateProposal(props.estimateId, { edits: pending.value })
    pending.value = []
    emit('applied', response)
  } catch (requestError) {
    error.value = requestError.message
  } finally {
    loading.value = false
  }
}

async function startRecording() {
  error.value = ''
  voiceNotice.value = ''
  try {
    const stream = await navigator.mediaDevices.getUserMedia({ audio: true })
    microphone = stream
    audioContext = new AudioContext()
    audioChunks = []
    const source = audioContext.createMediaStreamSource(stream)
    processor = audioContext.createScriptProcessor(4096, 1, 1)
    const mute = audioContext.createGain()
    mute.gain.value = 0
    processor.onaudioprocess = (event) => audioChunks.push(new Float32Array(event.inputBuffer.getChannelData(0)))
    source.connect(processor)
    processor.connect(mute)
    mute.connect(audioContext.destination)
    recording.value = true
    voiceNotice.value = 'Идёт запись. Максимум 29 секунд.'
    recordingTimer = window.setTimeout(stopRecording, 29_000)
  } catch (requestError) {
    error.value = requestError.message || 'Нет доступа к микрофону'
    await releaseMicrophone()
  }
}

async function releaseMicrophone() {
  if (processor) {
    processor.onaudioprocess = null
    processor.disconnect()
    processor = null
  }
  microphone?.getTracks().forEach((track) => track.stop())
  microphone = null
  if (audioContext) {
    await audioContext.close().catch(() => {})
    audioContext = null
  }
}

async function stopRecording() {
  if (!recording.value) return
  recording.value = false
  window.clearTimeout(recordingTimer)
  const sourceRate = audioContext?.sampleRate ?? 48000
  await releaseMicrophone()
  const inputLength = audioChunks.reduce((length, chunk) => length + chunk.length, 0)
  if (!inputLength) {
    voiceNotice.value = ''
    return
  }
  const input = new Float32Array(inputLength)
  let offset = 0
  for (const chunk of audioChunks) {
    input.set(chunk, offset)
    offset += chunk.length
  }
  audioChunks = []
  const targetRate = 16000
  const targetLength = Math.floor(input.length * targetRate / sourceRate)
  const pcm = new ArrayBuffer(targetLength * 2)
  const view = new DataView(pcm)
  for (let index = 0; index < targetLength; index += 1) {
    const sourceIndex = index * sourceRate / targetRate
    const left = Math.floor(sourceIndex)
    const fraction = sourceIndex - left
    const sample = input[left] * (1 - fraction) + (input[left + 1] ?? input[left]) * fraction
    view.setInt16(index * 2, Math.max(-1, Math.min(1, sample)) * (sample < 0 ? 32768 : 32767), true)
  }
  transcribing.value = true
  voiceNotice.value = 'Распознаю через Yandex SpeechKit…'
  try {
    const response = await api.transcribeAudio(pcm, targetRate)
    text.value = [text.value.trim(), response.text].filter(Boolean).join(' ')
    voiceNotice.value = 'Текст распознан. Проверьте его и отправьте.'
  } catch (requestError) {
    error.value = requestError.message
    voiceNotice.value = ''
  } finally {
    transcribing.value = false
  }
}

onBeforeUnmount(() => {
  window.clearTimeout(recordingTimer)
  void releaseMicrophone()
})
</script>

<template>
  <section class="card h-100">
    <div class="card-header fw-semibold">Диалог по смете</div>
    <div class="estimate-chat-messages p-2 small">
      <div v-for="(message, index) in messages" :key="index" class="mb-2"
           :class="message.role === 'user' ? 'text-end' : ''">
        <span class="d-inline-block rounded px-2 py-1" :class="message.role === 'user' ? 'bg-primary text-white' : 'bg-body-secondary'">
          {{ message.content }}
        </span>
      </div>
      <div v-if="pending.length" class="alert alert-info py-2 mb-2">
        Предложено изменений: {{ pending.length }}
        <div class="d-flex gap-2 mt-2">
          <button class="btn btn-sm btn-primary" :disabled="loading" @click="apply">Применить</button>
          <button class="btn btn-sm btn-outline-secondary" :disabled="loading" @click="pending = []">Отклонить</button>
        </div>
      </div>
      <div v-if="error" class="text-danger mb-2">{{ error }}</div>
    </div>
    <form class="card-footer d-flex gap-2" @submit.prevent="send">
      <textarea v-model="text" class="form-control form-control-sm" rows="2"
                placeholder="Например: добавь 20 порций овощных шашлычков" />
      <div class="d-flex flex-column justify-content-end gap-1">
        <button type="button" class="btn btn-outline-secondary btn-sm" :disabled="loading || transcribing"
                @click="recording ? stopRecording() : startRecording()">
          {{ recording ? 'Остановить' : transcribing ? 'Распознаю…' : '🎙 Диктовать' }}
        </button>
        <button class="btn btn-primary btn-sm" :disabled="loading || recording || transcribing || !text.trim()">
        {{ loading ? '…' : 'Отправить' }}
        </button>
      </div>
    </form>
    <div v-if="voiceNotice" class="px-2 pb-2 small text-secondary">{{ voiceNotice }}</div>
  </section>
</template>
