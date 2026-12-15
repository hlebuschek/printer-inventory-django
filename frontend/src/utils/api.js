/**
 * API client для работы с Django backend
 */

// Получение CSRF токена
function getCsrfToken() {
  const meta = document.querySelector('meta[name="csrf-token"]')
  if (meta) return meta.content

  // Fallback: из cookie
  const match = document.cookie.match(/csrftoken=([^;]+)/)
  return match ? match[1] : ''
}

// Базовая функция для fetch с обработкой ошибок
async function fetchApi(url, options = {}) {
  const defaultHeaders = {
    'X-CSRFToken': getCsrfToken(),
    'X-Requested-With': 'XMLHttpRequest',
  }

  // Если body - объект, конвертируем в JSON
  if (options.body && typeof options.body === 'object' && !(options.body instanceof FormData)) {
    defaultHeaders['Content-Type'] = 'application/json'
    options.body = JSON.stringify(options.body)
  }

  const config = {
    ...options,
    headers: {
      ...defaultHeaders,
      ...options.headers,
    },
  }

  try {
    const response = await fetch(url, config)

    if (!response.ok) {
      const error = new Error(`HTTP ${response.status}`)
      error.response = response
      error.status = response.status
      throw error
    }

    const contentType = response.headers.get('content-type')
    if (contentType && contentType.includes('application/json')) {
      return await response.json()
    }

    return await response.text()
  } catch (error) {
    console.error('API Error:', error)
    throw error
  }
}

// API методы для принтеров
export const printersApi = {
  // Получить список всех принтеров
  getAll: (params = {}) => {
    const queryString = new URLSearchParams(params).toString()
    return fetchApi(`/inventory/api/printers/${queryString ? '?' + queryString : ''}`)
  },

  // Получить один принтер
  getOne: (id) => fetchApi(`/inventory/api/printer/${id}/`),

  // Запустить опрос принтера
  runInventory: (id) => fetchApi(`/inventory/api/run-poll/${id}/`, { method: 'POST' }),

  // Запустить опрос всех принтеров
  runInventoryAll: () => fetchApi('/inventory/api/run-poll/', {
    method: 'POST',
    body: { all: true }
  }),

  // Обновить принтер
  update: (id, data) => fetchApi(`/inventory/edit/${id}/`, {
    method: 'POST',
    body: data
  }),

  // Удалить принтер
  delete: (id) => fetchApi(`/inventory/delete/${id}/`, { method: 'POST' }),

  // Получить историю принтера
  getHistory: (id) => fetchApi(`/inventory/history/${id}/`),

  // Получить все модели принтеров
  getAllModels: () => fetchApi('/inventory/api/all-printer-models/'),

  // Получить модели по производителю
  getModelsByManufacturer: (manufacturerId) =>
    fetchApi(`/inventory/api/models-by-manufacturer/?manufacturer_id=${manufacturerId}`)
}

// API методы для контрактов
export const contractsApi = {
  lookupBySerial: (serial) =>
    fetchApi(`/contracts/api/lookup-by-serial/?serial=${encodeURIComponent(serial)}`)
}

// API методы для дашборда
export const dashboardApi = {
  printerStatus: (params = {}) => {
    const q = new URLSearchParams(params).toString()
    return fetchApi(`/dashboard/api/printer-status/${q ? '?' + q : ''}`)
  },
  pollStats: (params = {}) => {
    const q = new URLSearchParams(params).toString()
    return fetchApi(`/dashboard/api/poll-stats/${q ? '?' + q : ''}`)
  },
  lowConsumables: (params = {}) => {
    const q = new URLSearchParams(params).toString()
    return fetchApi(`/dashboard/api/low-consumables/${q ? '?' + q : ''}`)
  },
  problemPrinters: (params = {}) => {
    const q = new URLSearchParams(params).toString()
    return fetchApi(`/dashboard/api/problem-printers/${q ? '?' + q : ''}`)
  },
  printTrend: (params = {}) => {
    const q = new URLSearchParams(params).toString()
    return fetchApi(`/dashboard/api/print-trend/${q ? '?' + q : ''}`)
  },
  orgSummary: () => fetchApi('/dashboard/api/org-summary/'),
  recentActivity: (params = {}) => {
    const q = new URLSearchParams(params).toString()
    return fetchApi(`/dashboard/api/recent-activity/${q ? '?' + q : ''}`)
  },
  organizations: () => fetchApi('/dashboard/api/organizations/'),
}

// Экспорт fetchApi для прямого использования в компонентах
export { fetchApi }

// Списки с колонными фильтрами: обычно GET (запрос читается в логах), но набор из сотен
// значений шлём POST-телом — строку запроса длиннее ~8 КБ режет nginx, ~16 КБ daphne.
// Бэкенд берёт параметры через printer_inventory/filter_params.py.
const MAX_GET_URL_LENGTH = 2000

export function fetchWithParams(url, params) {
  const query = params.toString()
  const fullUrl = query ? `${url}?${query}` : url
  if (fullUrl.length <= MAX_GET_URL_LENGTH) {
    return fetch(fullUrl)
  }
  return fetch(url, {
    method: 'POST',
    headers: {
      'X-CSRFToken': getCsrfToken(),
      'X-Requested-With': 'XMLHttpRequest',
      'Content-Type': 'application/x-www-form-urlencoded;charset=UTF-8'
    },
    body: query
  })
}

export default {
  printersApi,
  contractsApi,
  dashboardApi,
  getCsrfToken
}
