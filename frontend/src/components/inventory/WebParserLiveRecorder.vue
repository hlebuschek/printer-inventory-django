<template>
  <div class="live-recorder">
    <div class="d-flex flex-wrap gap-2 align-items-center mb-2">
      <button v-if="!sid" class="btn btn-primary" :disabled="busy" @click="start">
        <span v-if="busy" class="spinner-border spinner-border-sm me-1"></span>
        <i v-else class="bi bi-record-circle me-1"></i>
        Открыть аппарат и записывать
      </button>
      <template v-else>
        <div class="btn-group btn-group-sm flex-wrap" role="group">
          <button
            v-for="m in MODES"
            :key="m.key"
            type="button"
            class="btn"
            :class="mode === m.key ? `btn-${m.color}` : `btn-outline-${m.color}`"
            :title="m.hint"
            @click="setMode(m.key)"
          >{{ m.label }}</button>
        </div>
        <input v-if="mode === 'text'" v-model="typeText" class="form-control form-control-sm" style="max-width: 180px" placeholder="что ввести">
        <button class="btn btn-sm btn-outline-secondary" title="Добавить нажатие Enter" @click="addKey('Enter')">+ Enter</button>
        <button class="btn btn-sm btn-outline-secondary" title="Прокрутить вверх" @click="nav('scroll_up')"><i class="bi bi-arrow-up"></i></button>
        <button class="btn btn-sm btn-outline-secondary" title="Прокрутить вниз" @click="nav('scroll_down')"><i class="bi bi-arrow-down"></i></button>
        <button class="btn btn-sm btn-outline-secondary" title="Стартовая страница, шаги записи с начала" @click="restart">С начала</button>
        <button class="btn btn-sm btn-outline-dark ms-auto" @click="stop">Закончить</button>
      </template>
    </div>

    <div v-if="sid" class="d-flex flex-wrap align-items-center gap-2 mb-2 small">
      <span class="text-muted">Масштаб:</span>
      <button class="btn btn-sm btn-outline-secondary py-0" @click="zoomBy(-0.25)">−</button>
      <span class="text-nowrap" style="min-width: 70px; text-align: center">{{ zoom === 0 ? 'по ширине' : Math.round(zoom * 100) + '%' }}</span>
      <button class="btn btn-sm btn-outline-secondary py-0" @click="zoomBy(0.25)">+</button>
      <button class="btn btn-sm btn-link py-0" @click="zoom = 0">по ширине</button>
      <button class="btn btn-sm btn-link py-0" @click="zoom = 1">100%</button>
      <span class="text-muted">Ctrl + колесо — масштаб; лупа над курсором, когда картинка мелкая</span>
    </div>

    <div v-if="message" class="small mb-2" :class="messageClass">{{ message }}</div>

    <div v-if="alertText" class="alert alert-warning py-1 small mb-2">
      Диалог: «{{ alertText }}»
      <button class="btn btn-sm btn-warning ms-2" @click="answerAlert(true)">Подтвердить (записать шаг)</button>
      <button class="btn btn-sm btn-outline-secondary ms-1" @click="answerAlert(false)">Отмена</button>
    </div>

    <!-- Выбранное значение → правило -->
    <div v-if="pick" class="pick-box mb-2">
      <div class="small mb-1">
        Значение: <b>{{ pick.text }}</b>
        <span v-if="pick.number !== null && pick.number !== undefined && String(pick.number) !== pick.text" class="text-muted">
          → в счётчик попадёт {{ pick.number }}
        </span>
      </div>
      <div class="small text-muted mb-1"><code>{{ pick.xpath }}</code></div>
      <div class="d-flex flex-wrap gap-2 align-items-center">
        <select v-model="pickField" class="form-select form-select-sm" style="max-width: 240px">
          <option value="">— какое это поле? —</option>
          <optgroup v-for="g in FIELD_GROUPS" :key="g.label" :label="g.label">
            <option v-for="f in g.fields" :key="f[0]" :value="f[0]">
              {{ f[1] }}{{ takenFields.includes(f[0]) ? ' (уже есть правило)' : '' }}
            </option>
          </optgroup>
        </select>
        <input v-model="pickRegex" class="form-control form-control-sm" style="max-width: 160px" placeholder="regex (необязательно)">
        <button class="btn btn-sm btn-success" :disabled="!pickField || saving" @click="saveRule">
          <span v-if="saving" class="spinner-border spinner-border-sm me-1"></span>Добавить правило
        </button>
        <button class="btn btn-sm btn-link" @click="pick = null">отмена</button>
      </div>
    </div>

    <div v-if="sid" ref="viewport" class="shot-viewport" @wheel="onWheel">
      <div class="shot-wrap" :style="wrapStyle">
        <img
          ref="shot"
          :src="screenshot ? 'data:image/png;base64,' + screenshot : ''"
          :style="imgStyle"
          alt="аппарат"
          @click="onShotClick"
          @mousemove="onMove"
          @mouseleave="lens.show = false"
          @load="onImgLoad"
        >
        <div v-if="lens.show && screenshot" class="lens" :style="lensStyle"></div>
        <div v-if="busy" class="shot-busy"><span class="spinner-border"></span></div>
      </div>
    </div>
    <div v-if="url" class="small text-muted mt-1">{{ url }}</div>

    <div v-if="sid" class="mt-2">
      <div class="small fw-semibold">Шаги до текущей страницы ({{ steps.length }}) — войдут в каждое новое правило:</div>
      <div v-if="!steps.length" class="small text-muted">нет — значения берутся прямо со стартовой страницы</div>
      <ol class="small mb-0 ps-3">
        <li v-for="(s, i) in steps" :key="i">
          {{ describe(s) }}
          <button class="btn btn-sm btn-link text-danger p-0 ms-1" title="Удалить шаг" @click="steps.splice(i, 1)">×</button>
        </li>
      </ol>
    </div>
  </div>
</template>

<script setup>
import { ref, reactive, computed, onBeforeUnmount } from 'vue'

const props = defineProps({
  printerId: { type: [Number, String], required: true },
  protocol: { type: String, default: 'http' },
  urlPath: { type: String, default: '/' },
  username: { type: String, default: '' },
  password: { type: String, default: '' },
  existingRules: { type: Array, default: () => [] }
})
const emit = defineEmits(['saved'])

const LIVE_URL = '/inventory/api/web-parser/live/'
const MODES = [
  { key: 'click', label: 'Клик', color: 'primary', hint: 'Нажать кнопку/ссылку и записать шаг' },
  { key: 'value', label: 'Это значение', color: 'success', hint: 'Взять число/текст под курсором в правило' },
  { key: 'login', label: 'Ввести логин', color: 'secondary', hint: 'Щёлкните по полю логина' },
  { key: 'password', label: 'Ввести пароль', color: 'secondary', hint: 'Щёлкните по полю пароля' },
  { key: 'text', label: 'Ввести текст', color: 'secondary', hint: 'Ввести указанный текст в поле' }
]
const FIELD_GROUPS = [
  { label: 'Счётчики', fields: [['counter', 'Общий счётчик'], ['counter_a4_bw', 'ЧБ A4'], ['counter_a3_bw', 'ЧБ A3'], ['counter_a4_color', 'Цвет A4'], ['counter_a3_color', 'Цвет A3']] },
  { label: 'Устройство', fields: [['serial_number', 'Серийный номер'], ['mac_address', 'MAC-адрес']] },
  { label: 'Тонер, %', fields: [['toner_black', 'Чёрный'], ['toner_cyan', 'Голубой'], ['toner_magenta', 'Пурпурный'], ['toner_yellow', 'Жёлтый']] },
  { label: 'Барабан, %', fields: [['drum_black', 'Чёрный'], ['drum_cyan', 'Голубой'], ['drum_magenta', 'Пурпурный'], ['drum_yellow', 'Жёлтый']] },
  { label: 'Переменные для формул', fields: [1, 2, 3, 4, 5].map(n => [`variable_${n}`, `Переменная ${n}`]) }
]
const TYPE_LABELS = { click: 'Клик', send_keys: 'Ввод', key: 'Клавиша', switch_frame: 'Фрейм', accept_alert: 'Подтвердить диалог', open: 'Открыть', wait: 'Пауза' }

const sid = ref(null)
// путь и протокол, с которых началась запись: шаги правила выполняются именно от этой страницы
const started = reactive({ protocol: 'http', path: '/' })
const mode = ref('click')
const typeText = ref('')
const busy = ref(false)
const screenshot = ref('')
const url = ref('')
const alertText = ref('')
const message = ref('')
const messageOk = ref(true)
const steps = ref([])
const pick = ref(null)
const pickField = ref('')
const pickRegex = ref('')
const saving = ref(false)
const zoom = ref(0) // 0 — по ширине
const natural = reactive({ w: 0, h: 0 })
const shot = ref(null)
const viewport = ref(null)
const lens = reactive({ show: false, x: 0, y: 0, nx: 0, ny: 0 })

const takenFields = computed(() => props.existingRules.map(r => r.field_name))
const messageClass = computed(() => (messageOk.value ? 'text-success' : 'text-danger'))
const imgStyle = computed(() => (zoom.value === 0
  ? { width: '100%', cursor: 'crosshair' }
  : { width: `${natural.w * zoom.value}px`, maxWidth: 'none', cursor: 'crosshair' }))
const wrapStyle = computed(() => ({ position: 'relative', display: zoom.value === 0 ? 'block' : 'inline-block' }))
const LENS = 160
const LENS_ZOOM = 2.5
const lensStyle = computed(() => {
  const img = shot.value
  if (!img) return {}
  const scale = img.getBoundingClientRect().width / (natural.w || 1)
  const bgW = natural.w * scale * LENS_ZOOM
  const bgH = natural.h * scale * LENS_ZOOM
  return {
    left: `${lens.x - LENS / 2}px`,
    // над курсором; у верхнего края — под ним, чтобы лупу не обрезало окно прокрутки
    top: `${lens.y > LENS + 16 ? lens.y - LENS - 12 : lens.y + 16}px`,
    width: `${LENS}px`,
    height: `${LENS}px`,
    backgroundImage: `url(data:image/png;base64,${screenshot.value})`,
    backgroundSize: `${bgW}px ${bgH}px`,
    backgroundPosition: `${-(lens.x * LENS_ZOOM - LENS / 2)}px ${-(lens.y * LENS_ZOOM - LENS / 2)}px`
  }
})

function getCookie(name) {
  const match = document.cookie.match('(^|;)\\s*' + name + '\\s*=\\s*([^;]+)')
  return match ? match.pop() : ''
}

async function call(body) {
  const resp = await fetch(LIVE_URL, {
    method: 'POST',
    credentials: 'same-origin',
    headers: { 'Content-Type': 'application/json', 'X-CSRFToken': getCookie('csrftoken') },
    body: JSON.stringify({ sid: sid.value, ...body })
  })
  return resp.json()
}

function say(text, ok = true) {
  message.value = text || ''
  messageOk.value = ok
}

function apply(r) {
  if (r.error) {
    say(r.error, false)
    if (r.error.includes('сессия записи закрыта')) sid.value = null
    return
  }
  if (r.steps && r.steps.length) steps.value.push(...r.steps)
  if (r.message) say(r.message, r.ok !== false)
  alertText.value = r.alert || ''
  if (r.screenshot) screenshot.value = r.screenshot
  if (r.url !== undefined) url.value = r.url
  if (r.pick) {
    pick.value = r.pick
    pickField.value = ''
    pickRegex.value = ''
  }
}

async function run(body) {
  busy.value = true
  try {
    let r = await call(body)
    // «Сброс»/«Reset» может быть вкладкой меню — нажимаем только после подтверждения
    if (r.confirm && window.confirm(r.message + '\n\nНажать?')) r = await call({ ...body, force: true })
    apply(r)
  } catch (e) {
    say('Ошибка: ' + e, false)
  } finally {
    busy.value = false
  }
}

async function start() {
  busy.value = true
  say('Открываю веб-интерфейс аппарата…')
  try {
    const r = await call({
      op: 'start',
      printer_id: props.printerId,
      protocol: props.protocol,
      url_path: props.urlPath || '/',
      username: props.username,
      password: props.password
    })
    if (r.error) { say(r.error, false); return }
    sid.value = r.sid
    started.protocol = props.protocol
    started.path = props.urlPath || '/'
    steps.value = []
    pick.value = null
    apply(r)
    say('Выберите действие и щёлкните по скриншоту. «Это значение» — взять число в правило.' +
      (r.username ? ` Учётка: ${r.username}` : ''))
  } finally {
    busy.value = false
  }
}

function stop() {
  if (sid.value) call({ op: 'stop' })
  sid.value = null
  screenshot.value = ''
  pick.value = null
  say('')
}

function restart() {
  if (steps.value.length && !window.confirm('Вернуться на стартовую страницу? Записанные шаги будут очищены.')) return
  steps.value = []
  pick.value = null
  run({ op: 'nav', action: 'restart', url_path: started.path })
}

function nav(action) {
  run({ op: 'nav', action, url_path: started.path })
}

function answerAlert(accept) {
  run({ op: 'alert', accept })
}

function setMode(m) {
  mode.value = m
  pick.value = null
}

function addKey(key) {
  steps.value.push({ type: 'key', key, wait: 1 })
  say(`Шаг «${key}» добавлен (на аппарате не нажат)`)
}

function imagePoint(e) {
  const img = shot.value
  const rect = img.getBoundingClientRect()
  return {
    x: ((e.clientX - rect.left) * img.naturalWidth) / rect.width,
    y: ((e.clientY - rect.top) * img.naturalHeight) / rect.height
  }
}

function onShotClick(e) {
  if (!sid.value || !shot.value?.naturalWidth || busy.value) return
  if (alertText.value) { say('Сначала ответьте на диалог', false); return }
  const { x, y } = imagePoint(e)
  run({ op: 'act', mode: mode.value, x, y, text: typeText.value })
}

function onMove(e) {
  const rect = shot.value.getBoundingClientRect()
  lens.x = e.clientX - rect.left
  lens.y = e.clientY - rect.top
  // лупа нужна, только когда картинка мельче оригинала
  lens.show = rect.width < natural.w * 1.5
}

function onImgLoad() {
  natural.w = shot.value.naturalWidth
  natural.h = shot.value.naturalHeight
}

function zoomBy(d) {
  const current = zoom.value === 0 ? (shot.value ? shot.value.getBoundingClientRect().width / (natural.w || 1) : 1) : zoom.value
  zoom.value = Math.min(4, Math.max(0.25, Math.round((current + d) * 4) / 4))
}

function onWheel(e) {
  if (!e.ctrlKey) return
  e.preventDefault()
  zoomBy(e.deltaY < 0 ? 0.25 : -0.25)
}

function describe(s) {
  const label = TYPE_LABELS[s.type] || s.type
  if (s.type === 'send_keys') return `${label}: ${s.value === '{password}' ? 'пароль' : s.value === '{username}' ? 'логин' : s.value}`
  if (s.type === 'key') return `${label} ${s.key}`
  if (s.type === 'open') return `${label} ${s.path}`
  return `${label}${s.selector ? ': ' + s.selector : ''}`
}

async function saveRule() {
  if (!pick.value || !pickField.value) return
  saving.value = true
  try {
    const actions = [...steps.value, { type: 'parse', xpath: pick.value.xpath, regex: pickRegex.value }]
    const resp = await fetch('/inventory/api/web-parser/save-rule/', {
      method: 'POST',
      credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json', 'X-CSRFToken': getCookie('csrftoken') },
      body: JSON.stringify({
        printer_id: props.printerId,
        protocol: started.protocol,
        url_path: started.path,
        field_name: pickField.value,
        xpath: pick.value.xpath,
        regex_pattern: pickRegex.value,
        is_calculated: false,
        actions_chain: steps.value.length ? JSON.stringify(actions) : ''
      })
    })
    const r = await resp.json()
    if (!r.success) { say(r.error || 'не удалось сохранить правило', false); return }
    say(`Правило «${pickField.value}» добавлено`)
    pick.value = null
    emit('saved')
  } catch (e) {
    say('Ошибка: ' + e, false)
  } finally {
    saving.value = false
  }
}

onBeforeUnmount(() => { if (sid.value) call({ op: 'stop' }) })
window.addEventListener('beforeunload', () => {
  if (!sid.value) return
  fetch(LIVE_URL, {
    method: 'POST',
    keepalive: true,
    credentials: 'same-origin',
    headers: { 'Content-Type': 'application/json', 'X-CSRFToken': getCookie('csrftoken') },
    body: JSON.stringify({ op: 'stop', sid: sid.value })
  })
})
</script>

<style scoped>
.shot-viewport {
  max-height: 75vh;
  overflow: auto;
  border: 1px solid var(--bs-border-color, #dee2e6);
  border-radius: 0.375rem;
  background: var(--bs-tertiary-bg, #f8f9fa);
}
.shot-wrap img {
  display: block;
  user-select: none;
}
.shot-busy {
  position: absolute;
  inset: 0;
  display: flex;
  align-items: center;
  justify-content: center;
  background: rgba(255, 255, 255, 0.45);
}
.lens {
  position: absolute;
  pointer-events: none;
  border: 2px solid var(--bs-primary, #0d6efd);
  border-radius: 50%;
  background-repeat: no-repeat;
  box-shadow: 0 2px 10px rgba(0, 0, 0, 0.3);
  background-color: #fff;
}
.pick-box {
  border: 1px solid var(--bs-success, #198754);
  border-radius: 0.375rem;
  padding: 0.5rem;
  background: var(--bs-success-bg-subtle, #d1e7dd);
}
</style>
