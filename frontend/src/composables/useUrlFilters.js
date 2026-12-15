import { watch, onMounted } from 'vue'

/**
 * Composable для синхронизации фильтров с URL query parameters
 *
 * @param {Object} filters - Reactive объект с фильтрами
 * @param {Function} onFiltersChanged - Callback при изменении фильтров из URL
 * @param {Object} options - Опции
 * @param {boolean} options.autoSync - Автоматически синхронизировать при изменении filters (по умолчанию false)
 * @returns {Object} - Методы для работы с URL
 */
// Адресная строка хранит фильтры, пока они короткие: ссылку длиннее ~8 КБ режет nginx.
// Не влезшие параметры (обычно колонный фильтр на сотни значений) выкидываем из URL,
// а полный набор кладём в sessionStorage; в URL остаётся метка _lf=<id>. F5 и «назад»
// восстанавливают набор в этой вкладке, а по ссылке коллега получит только короткую часть.
const LONG_FILTERS_PARAM = '_lf'
const MAX_URL_QUERY_LENGTH = 2000
const STORAGE_KEY = 'urlFilters:long'
const STORAGE_MAX_ENTRIES = 30

function readLongFilters() {
  try {
    return JSON.parse(sessionStorage.getItem(STORAGE_KEY)) || {}
  } catch (e) {
    return {}
  }
}

function rememberLongFilters(id, fullQuery) {
  try {
    const stored = readLongFilters()
    stored[id] = fullQuery
    const keys = Object.keys(stored)
    keys.slice(0, Math.max(0, keys.length - STORAGE_MAX_ENTRIES)).forEach(k => delete stored[k])
    sessionStorage.setItem(STORAGE_KEY, JSON.stringify(stored))
  } catch (e) {
    // sessionStorage недоступен или переполнен — останется короткий URL
  }
}

function shortenQuery(params) {
  const short = new URLSearchParams(params)
  while (short.toString().length > MAX_URL_QUERY_LENGTH) {
    let longestKey = null
    let longestLen = -1
    short.forEach((value, key) => {
      if (value.length > longestLen) {
        longestKey = key
        longestLen = value.length
      }
    })
    if (longestKey === null) break
    short.delete(longestKey)
    // Условие (__op) без своего списка значений не имеет смысла
    if (longestKey.endsWith('__in')) short.delete(longestKey.replace(/__in$/, '__op'))
  }
  return short.toString()
}

export function useUrlFilters(filters, onFiltersChanged, options = {}) {
  const { autoSync = false } = options

  /**
   * Читает фильтры из URL (или полный набор из sessionStorage, если URL был укорочен) и обновляет filters
   */
  function loadFiltersFromUrl() {
    const urlParams = new URLSearchParams(window.location.search)
    const longId = urlParams.get(LONG_FILTERS_PARAM)
    const longQuery = longId ? readLongFilters()[longId] : undefined
    const params = new URLSearchParams(longQuery !== undefined ? longQuery : urlParams)
    params.delete(LONG_FILTERS_PARAM)
    let hasChanges = false

    // Проходим по всем параметрам URL и обновляем filters
    // Принимаем все параметры, включая динамически добавленные (например, manufacturer, organization__in)
    params.forEach((value, key) => {
      let convertedValue = value

      // Конвертируем значение в правильный тип на основе текущего типа в filters
      const currentType = typeof filters[key]

      if (currentType === 'number' || key === 'page' || key === 'per_page') {
        // Числовые значения
        convertedValue = parseInt(value)
        if (isNaN(convertedValue)) return // Пропускаем невалидные числа
      } else if (currentType === 'boolean') {
        // Boolean значения: конвертируем строку в boolean
        convertedValue = value === 'true' || value === '1'
      }
      // Для строк оставляем как есть

      if (filters[key] !== convertedValue) {
        filters[key] = convertedValue
        hasChanges = true
      }
    })

    // Вызываем callback если были изменения
    if (hasChanges && onFiltersChanged) {
      onFiltersChanged()
    }

    return hasChanges
  }

  /**
   * Сохраняет текущие фильтры в URL
   *
   * @param {boolean} replace - Использовать replaceState вместо pushState
   */
  function saveFiltersToUrl(replace = false) {
    const params = new URLSearchParams()

    // Добавляем только непустые значения
    Object.entries(filters).forEach(([key, value]) => {
      if (value !== '' && value !== null && value !== undefined) {
        // Не добавляем дефолтные значения для экономии места в URL
        if (key === 'page' && value === 1) return
        if (key === 'per_page' && value === 100) return
        // Не добавляем false для boolean значений (дефолт)
        if (typeof value === 'boolean' && value === false) return

        params.set(key, String(value))
      }
    })

    const fullQuery = params.toString()
    let queryString = fullQuery
    if (fullQuery.length > MAX_URL_QUERY_LENGTH) {
      const id = Date.now().toString(36) + Math.random().toString(36).slice(2, 6)
      rememberLongFilters(id, fullQuery)
      const short = new URLSearchParams(shortenQuery(params))
      short.set(LONG_FILTERS_PARAM, id)
      queryString = short.toString()
    }
    const newUrl = queryString
      ? `${window.location.pathname}?${queryString}`
      : window.location.pathname

    // Обновляем URL без перезагрузки страницы
    if (replace) {
      window.history.replaceState({}, '', newUrl)
    } else {
      window.history.pushState({}, '', newUrl)
    }
  }

  /**
   * Очищает все фильтры из URL
   */
  function clearFiltersFromUrl() {
    window.history.pushState({}, '', window.location.pathname)
  }

  // Автоматическая синхронизация при изменении filters (опционально)
  if (autoSync) {
    watch(filters, () => {
      saveFiltersToUrl(true) // Используем replace для автосинхронизации
    }, { deep: true })
  }

  // Обработка кнопок назад/вперед браузера (popstate)
  onMounted(() => {
    const handlePopState = () => {
      loadFiltersFromUrl()
    }
    window.addEventListener('popstate', handlePopState)

    // Очистка при размонтировании
    return () => {
      window.removeEventListener('popstate', handlePopState)
    }
  })

  return {
    loadFiltersFromUrl,
    saveFiltersToUrl,
    clearFiltersFromUrl
  }
}
