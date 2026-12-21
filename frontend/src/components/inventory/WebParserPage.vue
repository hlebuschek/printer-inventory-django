<template>
  <div class="web-parser-container">
    <!-- Header -->
    <div class="parser-header">
      <div>
        <h1>Настройка веб-парсинга</h1>
        <div class="printer-info">
          Принтер: {{ printerIp }} (ID: {{ printerId }})
        </div>
      </div>
      <div class="header-actions">
        <!-- Polling Method Selector -->
        <div class="polling-method-selector">
          <label class="me-2">Метод опроса:</label>
          <select
            v-model="currentPollingMethod"
            class="form-select form-select-sm"
            :disabled="isUpdatingPollingMethod"
            style="width: auto; display: inline-block;"
          >
            <option value="">Выберите метод...</option>
            <option
              v-for="method in pollingMethods"
              :key="method.value"
              :value="method.value"
            >
              {{ method.label }}
            </option>
          </select>
          <button
            v-if="currentPollingMethod && currentPollingMethod !== appConfig.initialData?.printer_polling_method"
            class="btn btn-sm btn-primary ms-2"
            :disabled="isUpdatingPollingMethod"
            @click="updatePollingMethod"
          >
            <span v-if="isUpdatingPollingMethod" class="spinner-border spinner-border-sm me-1"></span>
            <i v-else class="bi bi-check-lg me-1"></i>
            Сохранить
          </button>
          <div v-if="appConfig.initialData?.hp_cdm && ['SNMP', 'HYBRID'].includes(currentPollingMethod)"
               class="small text-body-secondary mt-1" style="max-width: 32rem">
            <strong>HP CDM через GLPI Agent.</strong>
            <template v-if="currentPollingMethod === 'SNMP'">
              Модифицированный агент 1.22 получает серийный номер и остатки тонера без веб-правил, если аппарат их отдаёт.
            </template>
            <template v-else>
              Если агент вернёт все уровни тонера, указанные в правилах, и других правил нет,
              браузер не запустится. Иначе сработает веб-парсинг.
            </template>
          </div>
          <div v-else-if="currentPollingMethod === 'HYBRID'" class="text-info small mt-1">
            <i class="bi bi-info-circle"></i>
            SNMP даст серийник/MAC/чёрный картридж, Web добавит цветные
          </div>
        </div>
        <a :href="returnUrl" class="btn btn-secondary">
          <i class="bi bi-arrow-left"></i> Назад к списку
        </a>
      </div>
    </div>

    <!-- Main Grid -->
    <div class="main-grid">
      <!-- Left Panel: Configuration & Preview -->
      <div class="panel">
        <h2>Конфигурация и предпросмотр</h2>

        <!-- URL Configuration -->
        <div class="form-row">
          <label>Протокол</label>
          <select v-model="config.protocol" class="form-select">
            <option value="http">HTTP</option>
            <option value="https">HTTPS</option>
          </select>
        </div>

        <div class="form-row">
          <label>Путь</label>
          <input
            v-model="config.urlPath"
            type="text"
            class="form-control"
            placeholder="/"
          />
        </div>

        <!-- Auth -->
        <div class="checkbox-group">
          <input
            id="requiresAuth"
            v-model="config.requiresAuth"
            type="checkbox"
          />
          <label for="requiresAuth">Требуется авторизация</label>
        </div>

        <div v-if="config.requiresAuth" class="form-row-auth">
          <input
            v-model="config.username"
            type="text"
            class="form-control"
            placeholder="Логин"
          />
          <input
            v-model="config.password"
            type="password"
            class="form-control"
            placeholder="Пароль"
          />
        </div>

        <ul class="nav nav-tabs mb-2">
          <li class="nav-item">
            <a href="#" class="nav-link" :class="{ active: previewMode === 'live' }" @click.prevent="previewMode = 'live'">
              <i class="bi bi-cursor me-1"></i>Запись кликами
            </a>
          </li>
          <li class="nav-item">
            <a href="#" class="nav-link" :class="{ active: previewMode === 'proxy' }" @click.prevent="previewMode = 'proxy'">
              Через прокси (старый способ)
            </a>
          </li>
        </ul>

        <WebParserLiveRecorder
          v-if="previewMode === 'live'"
          :printer-id="printerId"
          :protocol="config.protocol"
          :url-path="config.urlPath"
          :username="config.requiresAuth ? config.username : ''"
          :password="config.requiresAuth ? config.password : ''"
          :existing-rules="existingRules"
          @saved="loadRules"
        />

        <template v-else>
        <!-- Load Page Button -->
        <div class="button-group">
          <button
            class="btn btn-primary"
            :disabled="isLoadingPage"
            @click="loadPrinterPage"
          >
            <span v-if="isLoadingPage" class="spinner-border spinner-border-sm me-2"></span>
            <i v-else class="bi bi-download me-1"></i>
            {{ isLoadingPage ? 'Загрузка...' : 'Загрузить страницу' }}
          </button>
          <button
            v-if="currentUrl"
            class="btn btn-secondary"
            @click="openInNewTab"
          >
            <i class="bi bi-box-arrow-up-right me-1"></i>
            Открыть в новой вкладке
          </button>
          <button
            v-if="finalUrl"
            class="btn btn-outline-secondary"
            @click="copyFinalUrl"
          >
            <i class="bi bi-clipboard me-1"></i>
            Копировать URL
          </button>
        </div>

        <!-- Preview -->
        <div class="preview-container">
          <div v-if="!currentHtml" class="placeholder">
            Нажмите "Загрузить страницу" чтобы увидеть предпросмотр
          </div>
          <div v-else-if="isLoadingIframe" class="placeholder">
            <div class="spinner-border text-primary" role="status">
              <span class="visually-hidden">Загрузка...</span>
            </div>
            <p class="mt-3">Загрузка страницы...</p>
          </div>
          <iframe
            v-show="currentHtml && !isLoadingIframe"
            id="webFrame"
            ref="iframeRef"
            :src="proxyUrl"
            sandbox="allow-scripts allow-forms allow-popups"
            frameborder="0"
            @load="onIframeLoad"
          ></iframe>
        </div>

        <!-- Actions Section -->
        <div v-if="currentHtml" class="mt-3">
          <h3>Действия</h3>
          <button class="btn btn-primary mb-2" @click="openActionBuilder">
            <i class="bi bi-gear me-1"></i> Открыть конструктор действий
          </button>

          <!-- Actions Preview -->
          <div v-if="actions.length" class="actions-list">
            <div
              v-for="(action, index) in actions"
              :key="index"
              class="action-item"
            >
              <span class="action-badge" :class="'badge-' + action.type">
                {{ index + 1 }}. {{ getActionTypeLabel(action.type) }}
              </span>
              <span class="action-details">{{ getActionDescription(action) }}</span>
            </div>
          </div>
        </div>
        </template>
      </div>

      <!-- Right Panel: Rule Editor & List -->
      <div class="panel">
        <h2>Правила парсинга</h2>

        <!-- Field Selector -->
        <div class="form-row">
          <label>Поле</label>
          <select v-model="ruleEditor.fieldName" class="form-select" @change="updateFieldDescription">
            <option value="">— выберите поле —</option>
            <optgroup label="Счетчики">
              <option value="counter">Общий счетчик</option>
              <option value="counter_a4_bw">Счетчик A4 ЧБ</option>
              <option value="counter_a3_bw">Счетчик A3 ЧБ</option>
              <option value="counter_a4_color">Счетчик A4 Цвет</option>
              <option value="counter_a3_color">Счетчик A3 Цвет</option>
            </optgroup>
            <optgroup label="Информация устройства">
              <option value="serial_number">Серийный номер</option>
              <option value="mac_address">MAC-адрес</option>
            </optgroup>
            <optgroup label="Уровни тонера">
              <option value="toner_black">Тонер черный (%)</option>
              <option value="toner_cyan">Тонер голубой (%)</option>
              <option value="toner_magenta">Тонер пурпурный (%)</option>
              <option value="toner_yellow">Тонер желтый (%)</option>
            </optgroup>
            <optgroup label="Барабаны">
              <option value="drum_black">Барабан черный (%)</option>
              <option value="drum_cyan">Барабан голубой (%)</option>
              <option value="drum_magenta">Барабан пурпурный (%)</option>
              <option value="drum_yellow">Барабан желтый (%)</option>
            </optgroup>
            <optgroup label="Вспомогательные переменные (только для формул)">
              <option value="variable_1">Переменная 1</option>
              <option value="variable_2">Переменная 2</option>
              <option value="variable_3">Переменная 3</option>
              <option value="variable_4">Переменная 4</option>
              <option value="variable_5">Переменная 5</option>
            </optgroup>
          </select>
        </div>

        <div v-if="fieldDescription" class="info-box">
          {{ fieldDescription }}
        </div>

        <!-- Calculated Mode Toggle -->
        <div class="checkbox-group">
          <input
            id="isCalculated"
            v-model="ruleEditor.isCalculated"
            type="checkbox"
            @change="toggleCalculatedMode"
          />
          <label for="isCalculated">Расчётное поле (формула)</label>
        </div>

        <!-- Normal Rule Block -->
        <div v-if="!ruleEditor.isCalculated" id="normalRuleBlock">
          <div class="form-row">
            <label>XPath</label>
            <textarea
              v-model="ruleEditor.xpath"
              class="form-control"
              rows="2"
              placeholder="//div[@id='counter']/text()"
            ></textarea>
          </div>

          <div class="form-row">
            <label>Regex</label>
            <input
              v-model="ruleEditor.regex"
              type="text"
              class="form-control"
              placeholder="\d+"
            />
          </div>

          <!-- Test XPath -->
          <div class="button-group">
            <button
              class="btn btn-outline-primary"
              :disabled="!currentHtml || !ruleEditor.xpath"
              @click="testXpath"
            >
              <i class="bi bi-play me-1"></i>
              Тестировать XPath
            </button>
          </div>

          <div v-if="testResult" class="test-result mt-2">
            <strong>Результат:</strong> {{ testResult }}
          </div>
        </div>

        <!-- Calculated Rule Block -->
        <div v-else id="calculatedRuleBlock">
          <div class="info-box mb-3">
            Выберите поля для расчёта
          </div>

          <div class="rules-selector mb-3">
            <div
              v-for="rule in existingRules.filter(r => !r.is_calculated)"
              :key="rule.id"
              class="form-check"
            >
              <input
                :id="'rule-' + rule.id"
                v-model="selectedRulesForCalc"
                type="checkbox"
                :value="rule.id"
                class="form-check-input"
                @change="updateCalculationFormula"
              />
              <label :for="'rule-' + rule.id" class="form-check-label">
                {{ rule.field_name }}
              </label>
            </div>
          </div>

          <div class="form-row">
            <label>Формула</label>
            <input
              v-model="ruleEditor.calculationFormula"
              type="text"
              class="form-control"
              placeholder="rule_1 + rule_2"
            />
          </div>
        </div>

        <!-- Save Rule Button -->
        <div class="button-group mt-3">
          <button
            class="btn btn-success"
            :disabled="!canSaveRule"
            @click="saveRule"
          >
            <i class="bi bi-save me-1"></i>
            {{ ruleEditor.editId ? 'Обновить правило' : 'Сохранить правило' }}
          </button>
          <button
            v-if="ruleEditor.editId"
            class="btn btn-secondary"
            @click="cancelEdit"
          >
            Отмена
          </button>
        </div>

        <!-- Rules List -->
        <div class="rules-list mt-4">
          <h3>Сохранённые правила</h3>

          <div class="button-group mb-2">
            <button
              class="btn btn-warning"
              :disabled="!existingRules.length || isTestingAll"
              @click="testAllRules"
            >
              <span v-if="isTestingAll" class="spinner-border spinner-border-sm me-2"></span>
              <i v-else class="bi bi-play-circle me-1"></i>
              {{ isTestingAll ? 'Тестирование... (до минуты)' : 'Протестировать все правила' }}
            </button>
          </div>

          <div v-if="!existingRules.length" class="empty-rules">
            Правила ещё не созданы
          </div>

          <div
            v-for="rule in existingRules"
            :key="rule.id"
            class="rule-item"
            :class="{ calculated: rule.is_calculated }"
          >
            <div class="rule-info">
              <strong>{{ rule.field_name }}</strong>
              <span v-if="rule.is_calculated" class="rule-badge">CALC</span>
              <div v-if="rule.is_calculated">
                Формула: {{ rule.calculation_formula }}
              </div>
              <div v-else>
                <div v-if="rule.actions_chain">
                  Действий: {{ JSON.parse(rule.actions_chain || '[]').length }}
                </div>
                <div v-else>
                  XPath: {{ rule.xpath }}
                </div>
              </div>
            </div>
            <div>
              <button
                v-if="!rule.is_calculated"
                class="btn btn-sm btn-info me-1"
                @click="viewActions(rule)"
              >
                <i class="bi bi-eye"></i>
              </button>
              <button
                class="btn btn-sm btn-primary me-1"
                @click="editRule(rule)"
              >
                <i class="bi bi-pencil"></i>
              </button>
              <button
                class="btn btn-sm btn-danger"
                @click="deleteRule(rule.id)"
              >
                <i class="bi bi-trash"></i>
              </button>
            </div>
          </div>
        </div>

        <!-- Templates -->
        <div class="mt-4">
          <h3>Шаблоны</h3>

          <div class="form-row">
            <label>Шаблон</label>
            <select v-model="selectedTemplate" class="form-select">
              <option value="">— выберите шаблон —</option>
              <option
                v-for="template in templates"
                :key="template.id"
                :value="template.id"
              >
                {{ template.name }}
              </option>
            </select>
          </div>

          <div v-if="selectedTemplateDescription" class="alert alert-info mt-2">
            {{ selectedTemplateDescription }}
          </div>

          <div class="button-group mt-2">
            <button
              class="btn btn-outline-primary"
              :disabled="!selectedTemplate"
              @click="applyTemplate"
            >
              <i class="bi bi-download me-1"></i>
              Применить шаблон
            </button>
            <button
              class="btn btn-outline-success"
              :disabled="!existingRules.length"
              @click="openTemplateModal"
            >
              <i class="bi bi-save me-1"></i>
              Сохранить как шаблон
            </button>
          </div>
        </div>
      </div>
    </div>

    <!-- Action Builder Modal -->
    <div
      v-if="showActionBuilder"
      class="modal fade show"
      style="display: block"
      tabindex="-1"
      @click.self="closeActionBuilder"
    >
      <div class="modal-dialog modal-lg">
        <div class="modal-content">
          <div class="modal-header">
            <h5 class="modal-title">Конструктор действий</h5>
            <button
              type="button"
              class="btn-close"
              @click="closeActionBuilder"
            ></button>
          </div>
          <div class="modal-body">
            <div class="mb-3">
              <div class="button-group">
                <button class="btn btn-sm btn-primary" @click="addBuilderAction('click')">
                  <i class="bi bi-cursor"></i> Клик
                </button>
                <button class="btn btn-sm btn-secondary" @click="addBuilderAction('send_keys')">
                  <i class="bi bi-pencil"></i> Ввод
                </button>
                <button class="btn btn-sm btn-secondary" @click="addBuilderAction('wait')">
                  <i class="bi bi-clock"></i> Ожидание
                </button>
                <button class="btn btn-sm btn-success" @click="addBuilderAction('parse')">
                  <i class="bi bi-code"></i> Парсинг XPath
                </button>
              </div>
            </div>

            <!-- Actions List -->
            <div class="actions-builder-list">
              <div
                v-for="(action, index) in builderActions"
                :key="index"
                class="action-builder-item"
              >
                <div class="action-item-header">
                  <strong>{{ getActionTypeLabel(action.type) }} #{{ index + 1 }}</strong>
                  <button class="btn btn-sm btn-danger" @click="removeBuilderAction(index)">
                    <i class="bi bi-trash"></i>
                  </button>
                </div>

                <!-- Click Action -->
                <div v-if="action.type === 'click'">
                  <input
                    v-model="action.selector"
                    type="text"
                    class="form-control mb-2"
                    placeholder="CSS селектор (например: #tab2)"
                  />
                  <input
                    v-model.number="action.wait"
                    type="number"
                    class="form-control"
                    placeholder="Ожидание после (сек)"
                    min="0"
                    max="10"
                  />
                </div>

                <!-- Send Keys Action -->
                <div v-else-if="action.type === 'send_keys'">
                  <input
                    v-model="action.selector"
                    type="text"
                    class="form-control mb-2"
                    placeholder="CSS селектор"
                  />
                  <input
                    v-model="action.value"
                    type="text"
                    class="form-control mb-2"
                    placeholder="Текст для ввода"
                  />
                  <input
                    v-model.number="action.wait"
                    type="number"
                    class="form-control"
                    placeholder="Ожидание после (сек)"
                    min="0"
                    max="10"
                  />
                </div>

                <!-- Wait Action -->
                <div v-else-if="action.type === 'wait'">
                  <input
                    v-model.number="action.wait"
                    type="number"
                    class="form-control"
                    placeholder="Секунд"
                    min="1"
                    max="10"
                  />
                </div>

                <!-- Parse Action -->
                <div v-else-if="action.type === 'parse'">
                  <input
                    v-model="action.xpath"
                    type="text"
                    class="form-control mb-2"
                    placeholder="XPath выражение"
                  />
                  <input
                    v-model="action.regex"
                    type="text"
                    class="form-control mb-2"
                    placeholder="Regex (опционально)"
                  />
                  <input
                    v-model="action.var_name"
                    type="text"
                    class="form-control"
                    placeholder="Имя переменной"
                  />
                </div>
              </div>
            </div>

            <!-- Execution Result -->
            <div v-if="actionLog.length" class="action-log mt-3">
              <strong>Результат выполнения:</strong>
              <div v-for="(log, index) in actionLog" :key="index" v-html="log"></div>
            </div>

            <div class="button-group mt-3">
              <button class="btn btn-success" @click="executeActions">
                <i class="bi bi-play"></i> Выполнить
              </button>
              <button class="btn btn-secondary" @click="clearBuilderActions">
                <i class="bi bi-x"></i> Очистить
              </button>
            </div>
          </div>
          <div class="modal-footer">
            <button class="btn btn-secondary" @click="closeActionBuilder">
              Закрыть
            </button>
            <button class="btn btn-primary" @click="saveActionsAndClose">
              <i class="bi bi-check"></i> Сохранить действия
            </button>
          </div>
        </div>
      </div>
    </div>
    <div v-if="showActionBuilder" class="modal-backdrop fade show"></div>

    <!-- View Actions Modal -->
    <div
      v-if="showViewActions"
      class="modal fade show"
      style="display: block"
      tabindex="-1"
      @click.self="closeViewActions"
    >
      <div class="modal-dialog">
        <div class="modal-content">
          <div class="modal-header">
            <h5 class="modal-title">Порядок действий</h5>
            <button
              type="button"
              class="btn-close"
              @click="closeViewActions"
            ></button>
          </div>
          <div class="modal-body">
            <div class="actions-list">
              <div
                v-for="(action, index) in viewActionsData"
                :key="index"
                class="action-item"
              >
                <span class="action-badge" :class="'badge-' + action.type">
                  {{ index + 1 }}. {{ getActionTypeLabel(action.type) }}
                </span>
                <span class="action-details">{{ getActionDescription(action) }}</span>
              </div>
            </div>
          </div>
        </div>
      </div>
    </div>
    <div v-if="showViewActions" class="modal-backdrop fade show"></div>

    <!-- Template Save Modal -->
    <div
      v-if="showTemplateModal"
      class="modal fade show"
      style="display: block"
      tabindex="-1"
      @click.self="closeTemplateModal"
    >
      <div class="modal-dialog">
        <div class="modal-content">
          <div class="modal-header">
            <h5 class="modal-title">Сохранить как шаблон</h5>
            <button
              type="button"
              class="btn-close"
              @click="closeTemplateModal"
            ></button>
          </div>
          <div class="modal-body">
            <div class="mb-3">
              <label for="templateName" class="form-label">Название шаблона *</label>
              <input
                id="templateName"
                v-model="templateForm.name"
                type="text"
                class="form-control"
                placeholder="Например: HP LaserJet M404"
                required
              />
            </div>
            <div class="mb-3">
              <label for="templateDescription" class="form-label">Описание</label>
              <textarea
                id="templateDescription"
                v-model="templateForm.description"
                class="form-control"
                rows="3"
                placeholder="Краткое описание шаблона (необязательно)"
              ></textarea>
            </div>
          </div>
          <div class="modal-footer">
            <button
              type="button"
              class="btn btn-secondary"
              @click="closeTemplateModal"
            >
              Отмена
            </button>
            <button
              type="button"
              class="btn btn-success"
              :disabled="!templateForm.name.trim()"
              @click="saveAsTemplate"
            >
              <i class="bi bi-save me-1"></i>
              Сохранить
            </button>
          </div>
        </div>
      </div>
    </div>
    <div v-if="showTemplateModal" class="modal-backdrop fade show"></div>

    <!-- Test All Rules Modal -->
    <div
      v-if="showTestResults"
      class="modal fade show"
      style="display: block"
      tabindex="-1"
      @click.self="showTestResults = false"
    >
      <div class="modal-dialog modal-xl modal-dialog-scrollable">
        <div class="modal-content">
          <div class="modal-header">
            <h5 class="modal-title">Результат тестирования правил</h5>
            <button type="button" class="btn-close" @click="showTestResults = false"></button>
          </div>
          <div class="modal-body">
            <div v-if="testAllData.errors" class="alert alert-warning test-results-errors">
              {{ testAllData.errors }}
            </div>

            <table class="table table-sm align-middle test-results-table">
              <thead>
                <tr>
                  <th style="width: 15%">Поле</th>
                  <th style="width: 30%">Сырое значение</th>
                  <th style="width: 15%">После regex</th>
                  <th style="width: 10%">Итог</th>
                  <th style="width: 30%">Ошибка</th>
                </tr>
              </thead>
              <tbody>
                <tr
                  v-for="(entry, index) in testAllData.trace"
                  :key="index"
                  :class="{ 'table-danger': entry.error, 'table-warning': !entry.error && entry.is_calculated }"
                >
                  <td>
                    <strong>{{ entry.field_name }}</strong>
                    <span v-if="entry.is_calculated" class="badge bg-warning text-dark ms-1">CALC</span>
                    <div v-if="entry.rule_id" class="text-muted small">rule_{{ entry.rule_id }}</div>
                  </td>
                  <td>
                    <template v-if="entry.is_calculated">
                      <div class="small">Формула: <code>{{ entry.formula }}</code></div>
                      <div v-if="entry.substituted_formula" class="small">
                        Подстановка: <code>{{ entry.substituted_formula }}</code>
                      </div>
                      <div v-if="entry.context" class="small text-muted">
                        {{ Object.entries(entry.context).map(([k, v]) => `${k}=${v}`).join(', ') }}
                      </div>
                    </template>
                    <template v-else>{{ entry.raw_value ?? '—' }}</template>
                  </td>
                  <td>{{ entry.is_calculated ? '—' : (entry.processed_value ?? '—') }}</td>
                  <td><strong>{{ entry.final_value ?? '—' }}</strong></td>
                  <td class="text-danger small">{{ entry.error || '' }}</td>
                </tr>
              </tbody>
            </table>

            <h6 class="mt-3">Итоговые значения (как уйдут в опрос)</h6>
            <div v-if="Object.keys(testAllData.results || {}).length" class="d-flex flex-wrap gap-2">
              <span
                v-for="(value, field) in testAllData.results"
                :key="field"
                class="badge bg-secondary"
              >
                {{ field }}: {{ value }}
              </span>
            </div>
            <div v-else class="text-muted">Нет результатов</div>
            <div class="text-muted small mt-2">
              Поля-счётчики, отсутствующие в итоговых значениях, при реальном опросе будут записаны как 0.
            </div>
          </div>
          <div class="modal-footer">
            <button type="button" class="btn btn-secondary" @click="showTestResults = false">Закрыть</button>
          </div>
        </div>
      </div>
    </div>
    <div v-if="showTestResults" class="modal-backdrop fade show"></div>

    <!-- Toast уведомления -->
    <ToastContainer />
  </div>
</template>

<script setup>
import { ref, reactive, computed, onMounted, inject } from 'vue'
import { useToast } from '../../composables/useToast'
import ToastContainer from '../common/ToastContainer.vue'
import WebParserLiveRecorder from './WebParserLiveRecorder.vue'

const props = defineProps({
  printerId: {
    type: [Number, String],
    required: true
  },
  printerIp: {
    type: String,
    required: true
  },
  deviceModelId: {
    type: [Number, String],
    default: null
  }
})

const appConfig = inject('appConfig', {})

// Toast notifications
const { showToast } = useToast()

// State
const config = reactive({
  protocol: 'http',
  urlPath: '/',
  requiresAuth: false,
  username: '',
  password: ''
})

const ruleEditor = reactive({
  fieldName: '',
  xpath: '',
  regex: '',
  isCalculated: false,
  calculationFormula: '',
  editId: null
})

// «Запись кликами» по скриншоту живого браузера; прокси в iframe — прежний способ
const previewMode = ref('live')
const currentHtml = ref('')
const currentUrl = ref('')
const finalUrl = ref('')
const proxyUrl = ref('')

function escapeHtml(text) {
  const div = document.createElement('div')
  div.textContent = text == null ? '' : String(text)
  return div.innerHTML
}
const isLoadingPage = ref(false)
const isLoadingIframe = ref(false)
const iframeRef = ref(null)
const testResult = ref('')
const fieldDescription = ref('')

const actions = ref([])
const existingRules = ref([])
const selectedRulesForCalc = ref([])
const templates = ref([])
const selectedTemplate = ref('')
const showTemplateModal = ref(false)
const templateForm = reactive({
  name: '',
  description: ''
})

// Polling Method
const pollingMethods = ref([])
const currentPollingMethod = ref('')
const isUpdatingPollingMethod = ref(false)

// Test All Rules
const isTestingAll = ref(false)
const showTestResults = ref(false)
const testAllData = ref({ results: {}, errors: '', trace: [] })

// Action Builder
const showActionBuilder = ref(false)
const builderActions = ref([])
const actionLog = ref([])
const showViewActions = ref(false)
const viewActionsData = ref([])

let iframeLoadTimeout = null

const returnQueryString = ref('')

const returnUrl = computed(() => {
  const baseUrl = '/inventory/'
  return returnQueryString.value ? `${baseUrl}?${returnQueryString.value}` : baseUrl
})

const canSaveRule = computed(() => {
  if (!ruleEditor.fieldName) return false
  if (ruleEditor.isCalculated) {
    return !!ruleEditor.calculationFormula
  }
  return actions.value.length > 0 && actions.value.some(a => a.type === 'parse')
})

const selectedTemplateDescription = computed(() => {
  if (!selectedTemplate.value) return ''
  const template = templates.value.find(t => t.id === selectedTemplate.value)
  return template?.description || ''
})

// Utility functions
function getCookie(name) {
  const match = document.cookie.match('(^|;)\\s*' + name + '\\s*=\\s*([^;]+)')
  return match ? match.pop() : ''
}

function showMessage(text, type = 'info') {
  const titles = {
    success: 'Успех',
    error: 'Ошибка',
    warning: 'Предупреждение',
    info: 'Информация'
  }
  showToast(titles[type] || titles.info, text, type)
}

function updateFieldDescription() {
  const descriptions = {
    'counter': 'Общий счётчик отпечатанных страниц',
    'counter_a4_bw': 'Счётчик чёрно-белых страниц формата A4',
    'counter_a3_bw': 'Счётчик чёрно-белых страниц формата A3',
    'counter_a4_color': 'Счётчик цветных страниц формата A4',
    'counter_a3_color': 'Счётчик цветных страниц формата A3',
    'serial_number': 'Серийный номер устройства',
    'mac_address': 'MAC-адрес устройства',
    'toner_black': 'Уровень чёрного тонера (%)',
    'toner_cyan': 'Уровень голубого тонера (%)',
    'toner_magenta': 'Уровень пурпурного тонера (%)',
    'toner_yellow': 'Уровень жёлтого тонера (%)',
    'drum_black': 'Уровень ресурса чёрного барабана (%)',
    'drum_cyan': 'Уровень ресурса голубого барабана (%)',
    'drum_magenta': 'Уровень ресурса пурпурного барабана (%)',
    'drum_yellow': 'Уровень ресурса жёлтого барабана (%)',
    'variable_1': 'Вспомогательная переменная — не сохраняется, используется только в формулах расчётных полей',
    'variable_2': 'Вспомогательная переменная — не сохраняется, используется только в формулах расчётных полей',
    'variable_3': 'Вспомогательная переменная — не сохраняется, используется только в формулах расчётных полей',
    'variable_4': 'Вспомогательная переменная — не сохраняется, используется только в формулах расчётных полей',
    'variable_5': 'Вспомогательная переменная — не сохраняется, используется только в формулах расчётных полей'
  }
  fieldDescription.value = descriptions[ruleEditor.fieldName] || ''
}

function toggleCalculatedMode() {
  if (ruleEditor.isCalculated) {
    actions.value = []
  } else {
    ruleEditor.calculationFormula = ''
    selectedRulesForCalc.value = []
  }
}

function updateCalculationFormula() {
  const selectedIds = selectedRulesForCalc.value
  if (selectedIds.length > 0) {
    const formula = selectedIds.map(id => `rule_${id}`).join(' + ')
    ruleEditor.calculationFormula = formula
  }
}

// Load printer page
async function loadPrinterPage() {
  isLoadingPage.value = true

  try {
    if (!props.printerIp) {
      showMessage('Ошибка: IP адрес принтера не указан', 'error')
      isLoadingPage.value = false
      return
    }

    const url = `${config.protocol}://${props.printerIp}${config.urlPath}`

    const response = await fetch('/inventory/api/web-parser/fetch-page/', {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'X-CSRFToken': getCookie('csrftoken')
      },
      body: JSON.stringify({
        url,
        username: config.username,
        password: config.password
      })
    })

    const result = await response.json()

    if (result.success) {
      currentHtml.value = result.content
      currentUrl.value = result.url
      finalUrl.value = result.url

      isLoadingIframe.value = true

      // Credentials передаются через сессию (сохранены при fetch_page), не через GET-параметры
      proxyUrl.value = `/inventory/api/web-parser/proxy-page/?url=${encodeURIComponent(result.url)}`

      if (iframeLoadTimeout) clearTimeout(iframeLoadTimeout)
      iframeLoadTimeout = setTimeout(() => {
        isLoadingIframe.value = false
        showMessage('Страница загружена (timeout)', 'warning')
      }, 30000)

      showMessage('Страница загружена успешно', 'success')
    } else {
      showMessage(`Ошибка: ${result.error || 'Неизвестная ошибка'}`, 'error')
    }
  } catch (error) {
    console.error('Error loading page:', error)
    showMessage('Ошибка при загрузке страницы', 'error')
  } finally {
    isLoadingPage.value = false
  }
}

function openInNewTab() {
  if (currentUrl.value) {
    window.open(currentUrl.value, '_blank')
  }
}

function copyFinalUrl() {
  if (finalUrl.value) {
    navigator.clipboard.writeText(finalUrl.value)
    showMessage('URL скопирован в буфер обмена', 'success')
  }
}

// Polling Method Functions
async function updatePollingMethod() {
  if (!currentPollingMethod.value) {
    showMessage('Выберите метод опроса', 'error')
    return
  }

  if (currentPollingMethod.value === 'HYBRID' && existingRules.value.length === 0) {
    showMessage('Для режима HYBRID необходимо сначала настроить правила веб-парсинга', 'error')
    return
  }

  try {
    isUpdatingPollingMethod.value = true
    const formData = new FormData()
    formData.append('polling_method', currentPollingMethod.value)

    const response = await fetch(`/inventory/${props.printerId}/api/update-polling-method/`, {
      method: 'POST',
      headers: {
        'X-CSRFToken': getCookie('csrftoken')
      },
      body: formData
    })

    const result = await response.json()

    if (result.success) {
      showMessage(`Метод опроса изменён: ${result.old_method} → ${result.new_method}`, 'success')
    } else {
      showMessage(`Ошибка: ${result.error}`, 'error')
    }
  } catch (error) {
    console.error('Error updating polling method:', error)
    showMessage('Ошибка при обновлении метода опроса', 'error')
  } finally {
    isUpdatingPollingMethod.value = false
  }
}

const pollingMethodLabel = computed(() => {
  const method = pollingMethods.value.find(m => m.value === currentPollingMethod.value)
  return method ? method.label : currentPollingMethod.value
})

function onIframeLoad() {
  setTimeout(() => {
    isLoadingIframe.value = false
    if (iframeLoadTimeout) {
      clearTimeout(iframeLoadTimeout)
      iframeLoadTimeout = null
    }
  }, 1000)
}

// Test XPath
async function testXpath() {
  if (!currentHtml.value || !ruleEditor.xpath) {
    showMessage('Сначала загрузите страницу и введите XPath', 'error')
    return
  }

  try {
    const response = await fetch('/inventory/api/web-parser/test-xpath/', {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'X-CSRFToken': getCookie('csrftoken')
      },
      body: JSON.stringify({
        html: currentHtml.value,
        xpath: ruleEditor.xpath,
        regex_pattern: ruleEditor.regex
      })
    })

    const result = await response.json()

    if (result.success) {
      testResult.value = result.processed_result || result.raw_result || ''
      showMessage('XPath протестирован успешно', 'success')
    } else {
      testResult.value = `Ошибка: ${result.error || 'Неизвестная ошибка'}`
      showMessage('Ошибка при тестировании XPath', 'error')
    }
  } catch (error) {
    console.error('Error testing XPath:', error)
    showMessage('Ошибка при тестировании', 'error')
  }
}

// Action Builder Functions
function openActionBuilder() {
  if (!currentHtml.value) {
    showMessage('Сначала загрузите страницу принтера', 'error')
    return
  }
  builderActions.value = JSON.parse(JSON.stringify(actions.value))
  showActionBuilder.value = true
}

function closeActionBuilder() {
  showActionBuilder.value = false
}

function addBuilderAction(type) {
  const action = { type }

  if (type === 'click' || type === 'send_keys') {
    action.selector = ''
    action.wait = 1
  }

  if (type === 'send_keys') {
    action.value = ''
  }

  if (type === 'wait') {
    action.wait = 2
  }

  if (type === 'parse') {
    action.xpath = ''
    action.regex = ''
    action.var_name = 'parsed_value'
  }

  builderActions.value.push(action)
}

function removeBuilderAction(index) {
  builderActions.value.splice(index, 1)
}

function clearBuilderActions() {
  if (confirm('Очистить все действия?')) {
    builderActions.value = []
    actionLog.value = []
  }
}

async function executeActions() {
  const url = `${config.protocol}://${props.printerIp}${config.urlPath}`

  // Validation
  for (const action of builderActions.value) {
    if ((action.type === 'click' || action.type === 'send_keys') && !action.selector) {
      showMessage('Заполните CSS селектор', 'error')
      return
    }
    if (action.type === 'parse' && !action.xpath) {
      showMessage('Заполните XPath выражение', 'error')
      return
    }
  }

  actionLog.value = ['Выполнение...']

  try {
    const response = await fetch('/inventory/api/web-parser/execute-action/', {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'X-CSRFToken': getCookie('csrftoken')
      },
      body: JSON.stringify({
        url,
        actions: builderActions.value,
        username: config.username,
        password: config.password
      })
    })

    const result = await response.json()

    if (result.success) {
      currentHtml.value = result.html || ''
      actionLog.value = result.action_log || []
      actionLog.value.push('<strong style="color: green;">✓ Успешно!</strong>')
      showMessage('Действия выполнены успешно!', 'success')
    } else {
      actionLog.value = result.action_log || []
      // Лог выводится через v-html: текст ошибки (Selenium, alert со страницы аппарата) — экранируем
      actionLog.value.push(`<strong style="color: red;">✗ Ошибка: ${escapeHtml(result.error)}</strong>`)
      showMessage('Ошибка выполнения действий', 'error')
    }
  } catch (error) {
    console.error('Error executing actions:', error)
    actionLog.value = [`✗ Ошибка: ${escapeHtml(error.message)}`]
    showMessage('Ошибка: ' + error.message, 'error')
  }
}

function saveActionsAndClose() {
  actions.value = JSON.parse(JSON.stringify(builderActions.value))
  closeActionBuilder()
  showMessage('Действия сохранены!', 'success')
}

function getActionTypeLabel(type) {
  const labels = {
    click: 'Клик',
    send_keys: 'Ввод',
    wait: 'Ожидание',
    parse: 'Парсинг',
    open: 'Открыть',
    switch_frame: 'Фрейм',
    key: 'Клавиша',
    accept_alert: 'Подтвердить диалог'
  }
  return labels[type] || type
}

function getActionDescription(action) {
  if (action.type === 'click') {
    return `${action.selector} (ожидание ${action.wait}с)`
  }
  if (action.type === 'send_keys') {
    return `${action.selector} = "${action.value}" (ожидание ${action.wait}с)`
  }
  if (action.type === 'wait') {
    return `${action.wait}с`
  }
  if (action.type === 'parse') {
    return `${action.xpath}${action.regex ? ' (regex: ' + action.regex + ')' : ''}`
  }
  if (action.type === 'open') return action.path
  if (action.type === 'switch_frame') return action.selector || 'основная страница'
  if (action.type === 'key') return action.key
  return ''
}

// View actions modal
function viewActions(rule) {
  if (!rule.actions_chain) return

  try {
    viewActionsData.value = JSON.parse(rule.actions_chain)
    showViewActions.value = true
  } catch (e) {
    showMessage('Ошибка при чтении действий', 'error')
  }
}

function closeViewActions() {
  showViewActions.value = false
  viewActionsData.value = []
}

// Save rule
async function saveRule() {
  if (!canSaveRule.value) return

  try {
    const parseActions = actions.value.filter(a => a.type === 'parse')
    if (!ruleEditor.isCalculated && parseActions.length !== 1) {
      showMessage('Должно быть ровно одно действие парсинга в конце цепочки', 'error')
      return
    }

    const data = {
      printer_id: props.printerId,
      protocol: config.protocol,
      url_path: config.urlPath,
      field_name: ruleEditor.fieldName,
      is_calculated: ruleEditor.isCalculated
    }

    if (ruleEditor.isCalculated) {
      data.source_rules = JSON.stringify(selectedRulesForCalc.value)
      data.calculation_formula = ruleEditor.calculationFormula
      data.xpath = ''
      data.actions_chain = ''
      data.regex_pattern = ''
      data.regex_replacement = ''
    } else {
      const parseAction = parseActions[0]
      data.xpath = parseAction.xpath
      data.actions_chain = JSON.stringify(actions.value)
      data.regex_pattern = ruleEditor.regex || parseAction.regex || ''
      data.regex_replacement = ''
    }

    const response = await fetch('/inventory/api/web-parser/save-rule/', {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'X-CSRFToken': getCookie('csrftoken')
      },
      body: JSON.stringify(data)
    })

    const result = await response.json()

    if (result.success) {
      showMessage('Правило сохранено успешно!', 'success')
      await loadRules()
      cancelEdit()
    } else {
      showMessage(`Ошибка: ${result.error || 'Неизвестная ошибка'}`, 'error')
    }
  } catch (error) {
    console.error('Error saving rule:', error)
    showMessage('Ошибка при сохранении правила', 'error')
  }
}

// Test all rules (реальный прогон через Selenium, как при опросе)
async function testAllRules() {
  isTestingAll.value = true

  try {
    const response = await fetch(`/inventory/api/web-parser/test-all-rules/${props.printerId}/`, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'X-CSRFToken': getCookie('csrftoken')
      }
    })

    const result = await response.json()

    if (response.ok) {
      testAllData.value = {
        results: result.results || {},
        errors: result.errors || '',
        trace: result.trace || []
      }
      showTestResults.value = true
    } else {
      showMessage(`Ошибка: ${result.error || 'Неизвестная ошибка'}`, 'error')
    }
  } catch (error) {
    console.error('Error testing all rules:', error)
    showMessage('Ошибка при тестировании правил', 'error')
  } finally {
    isTestingAll.value = false
  }
}

function editRule(rule) {
  ruleEditor.editId = rule.id
  ruleEditor.fieldName = rule.field_name
  ruleEditor.isCalculated = rule.is_calculated

  if (rule.protocol) config.protocol = rule.protocol
  if (rule.url_path) config.urlPath = rule.url_path

  if (rule.is_calculated) {
    try {
      selectedRulesForCalc.value = JSON.parse(rule.source_rules || rule.selected_rules || '[]')
    } catch {
      selectedRulesForCalc.value = []
    }
    ruleEditor.calculationFormula = rule.calculation_formula || ''
  } else {
    ruleEditor.xpath = rule.xpath || ''
    ruleEditor.regex = rule.regex || rule.regex_pattern || ''

    try {
      actions.value = JSON.parse(rule.actions_chain || '[]')
    } catch {
      actions.value = []
    }

    // Старые правила без цепочки действий: восстанавливаем действие парсинга из xpath,
    // иначе saveRule заблокирует сохранение ("ровно одно действие парсинга")
    if (!actions.value.some(a => a.type === 'parse') && rule.xpath) {
      actions.value.push({ type: 'parse', xpath: rule.xpath, regex: rule.regex || '' })
    }
  }

  updateFieldDescription()
  showMessage('Правило загружено для редактирования', 'success')
}

function cancelEdit() {
  ruleEditor.editId = null
  ruleEditor.fieldName = ''
  ruleEditor.isCalculated = false
  ruleEditor.xpath = ''
  ruleEditor.regex = ''
  ruleEditor.calculationFormula = ''
  selectedRulesForCalc.value = []
  actions.value = []
  testResult.value = ''
  fieldDescription.value = ''
}

async function deleteRule(ruleId) {
  if (!confirm('Удалить это правило парсинга?')) return

  try {
    const response = await fetch('/inventory/api/web-parser/save-rule/', {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'X-CSRFToken': getCookie('csrftoken')
      },
      body: JSON.stringify({
        delete: true,
        edit_id: ruleId
      })
    })

    if (response.ok) {
      showMessage('Правило удалено', 'success')
      await loadRules()
    } else {
      const data = await response.json()
      showMessage('Ошибка удаления: ' + (data.error || 'Неизвестная ошибка'), 'error')
    }
  } catch (error) {
    console.error('Error deleting rule:', error)
    showMessage('Ошибка: ' + error.message, 'error')
  }
}

// Load rules
async function loadRules() {
  try {
    const response = await fetch(`/inventory/api/web-parser/rules/${props.printerId}/`)
    if (response.ok) {
      const data = await response.json()
      existingRules.value = data.rules || []
    }
  } catch (error) {
    console.error('Error loading rules:', error)
  }
}

// Templates
async function loadTemplates() {
  try {
    if (!props.deviceModelId) {
      templates.value = []
      return
    }

    const response = await fetch(`/inventory/api/web-parser/templates/?device_model_id=${props.deviceModelId}`)
    const data = await response.json()
    templates.value = data.templates || []

    if (templates.value.length > 0) {
      showMessage(`Найдено ${templates.value.length} шаблон(ов)`, 'info')
    }
  } catch (error) {
    console.error('Error loading templates:', error)
  }
}

async function applyTemplate() {
  if (!selectedTemplate.value) return

  try {
    const response = await fetch('/inventory/api/web-parser/apply-template/', {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'X-CSRFToken': getCookie('csrftoken')
      },
      body: JSON.stringify({
        printer_id: props.printerId,
        template_id: selectedTemplate.value
      })
    })

    const result = await response.json()

    if (result.success) {
      showMessage(result.message || 'Шаблон применён', 'success')
      setTimeout(() => {
        window.location.reload()
      }, 1500)
    } else {
      showMessage(`Ошибка: ${result.error || 'Неизвестная ошибка'}`, 'error')
    }
  } catch (error) {
    console.error('Error applying template:', error)
    showMessage('Ошибка при применении шаблона', 'error')
  }
}

function openTemplateModal() {
  templateForm.name = ''
  templateForm.description = ''
  showTemplateModal.value = true
}

function closeTemplateModal() {
  showTemplateModal.value = false
  templateForm.name = ''
  templateForm.description = ''
}

async function saveAsTemplate() {
  if (!templateForm.name.trim()) return

  try {
    const response = await fetch('/inventory/api/web-parser/save-template/', {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'X-CSRFToken': getCookie('csrftoken')
      },
      body: JSON.stringify({
        printer_id: props.printerId,
        template_name: templateForm.name.trim(),
        description: templateForm.description.trim(),
        is_public: false
      })
    })

    const result = await response.json()

    if (result.success) {
      showMessage('Шаблон сохранён', 'success')
      closeTemplateModal()
      await loadTemplates()
    } else {
      showMessage(`Ошибка: ${result.error || 'Неизвестная ошибка'}`, 'error')
    }
  } catch (error) {
    console.error('Error saving template:', error)
    showMessage('Ошибка при сохранении шаблона', 'error')
  }
}

// Lifecycle
onMounted(async () => {
  if (document.referrer) {
    try {
      const referrerUrl = new URL(document.referrer)
      if (referrerUrl.pathname.includes('/inventory/')) {
        returnQueryString.value = referrerUrl.search.substring(1)
      }
    } catch (e) {
      // Ignore
    }
  }

  if (appConfig.initialData?.rules) {
    existingRules.value = appConfig.initialData.rules
  }
  if (appConfig.initialData?.templates) {
    templates.value = appConfig.initialData.templates
  }
  if (appConfig.initialData?.printer_polling_method) {
    currentPollingMethod.value = appConfig.initialData.printer_polling_method
  }
  if (appConfig.pollingMethods) {
    pollingMethods.value = appConfig.pollingMethods
  }

  await loadRules()
  await loadTemplates()
})
</script>

<style scoped>
/* Таблица результатов: фиксированная раскладка, иначе длинные xpath/ошибки распирают модалку */
.test-results-table {
  table-layout: fixed;
  width: 100%;
}

.test-results-table td,
.test-results-table th {
  overflow-wrap: anywhere;
  word-break: break-word;
}

.test-results-table code {
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}

.test-results-errors {
  overflow-wrap: anywhere;
  max-height: 10em;
  overflow-y: auto;
}

.web-parser-container {
  max-width: 1600px;
  margin: 0 auto;
  padding: 20px;
}

.parser-header {
  background: var(--pi-bg-primary, #ffffff);
  padding: 20px 30px;
  border-radius: 8px;
  box-shadow: 0 2px 4px var(--pi-shadow-light, rgba(0,0,0,0.1));
  margin-bottom: 20px;
  display: flex;
  justify-content: space-between;
  align-items: center;
}

.parser-header h1 {
  color: var(--pi-text-primary, #333);
  font-size: 24px;
  margin: 0;
}

.printer-info {
  color: var(--pi-text-secondary, #6c757d);
  font-size: 14px;
  margin-top: 5px;
}

.header-actions {
  display: flex;
  flex-direction: column;
  align-items: flex-end;
  gap: 10px;
}

.polling-method-selector {
  display: flex;
  flex-direction: column;
  align-items: flex-end;
  gap: 5px;
}

.polling-method-selector label {
  font-weight: 500;
  color: var(--pi-text-primary, #333);
}

.main-grid {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 20px;
}

.panel {
  background: var(--pi-bg-primary, #ffffff);
  padding: 25px;
  border-radius: 8px;
  box-shadow: 0 2px 4px var(--pi-shadow-light, rgba(0,0,0,0.1));
}

.panel h2 {
  color: var(--pi-text-primary, #333);
  font-size: 20px;
  margin: 0 0 20px 0;
  border-bottom: 2px solid #007bff;
  padding-bottom: 10px;
}

.panel h3 {
  color: var(--pi-text-primary, #333);
  font-size: 16px;
  margin: 20px 0 10px 0;
}

.form-row {
  display: grid;
  grid-template-columns: 100px 1fr;
  gap: 10px;
  margin-bottom: 15px;
  align-items: start;
}

.form-row label {
  font-weight: 500;
  color: var(--pi-text-secondary, #495057);
  padding-top: 8px;
}

.form-row-auth {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 10px;
  margin-bottom: 15px;
}

.button-group {
  display: flex;
  gap: 10px;
  margin-bottom: 15px;
  flex-wrap: wrap;
}

.checkbox-group {
  display: flex;
  align-items: center;
  margin-bottom: 15px;
}

.checkbox-group input[type="checkbox"] {
  width: auto;
  margin-right: 10px;
}

.checkbox-group label {
  margin: 0;
  cursor: pointer;
}

.preview-container {
  width: 100%;
  height: 500px;
  border: 1px solid var(--pi-border-color, #dee2e6);
  border-radius: 4px;
  margin-bottom: 15px;
  overflow: hidden;
}

.placeholder {
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  height: 100%;
  color: var(--pi-text-secondary, #6c757d);
  font-size: 14px;
}

#webFrame {
  width: 100%;
  height: 100%;
}

.info-box {
  background: var(--pi-bg-secondary, #f8f9fa);
  border-left: 3px solid #007bff;
  padding: 10px 15px;
  margin-bottom: 15px;
  border-radius: 4px;
  font-size: 14px;
  color: var(--pi-text-primary, inherit);
}

.test-result {
  background: var(--pi-bg-secondary, #f8f9fa);
  padding: 10px;
  border-radius: 4px;
  border-left: 3px solid #28a745;
  color: var(--pi-text-primary, inherit);
}

.rules-list {
  margin-top: 20px;
}

.rule-item {
  background: var(--pi-bg-secondary, #f8f9fa);
  padding: 15px;
  border-radius: 4px;
  margin-bottom: 10px;
  display: flex;
  justify-content: space-between;
  align-items: center;
}

.rule-item.calculated {
  border-left: 4px solid #ffc107;
}

.rule-info {
  flex: 1;
}

.rule-info strong {
  color: #3b82f6;
  display: block;
  margin-bottom: 5px;
}

.rule-badge {
  background: #ffc107;
  color: #000;
  padding: 2px 8px;
  border-radius: 3px;
  font-size: 11px;
  font-weight: bold;
  margin-left: 8px;
}

.empty-rules {
  text-align: center;
  padding: 40px 20px;
  color: var(--pi-text-secondary, #6c757d);
}

.actions-list {
  border: 1px solid var(--pi-border-color, #dee2e6);
  border-radius: 4px;
  padding: 10px;
  background: var(--pi-bg-secondary, #f8f9fa);
}

.action-item {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 8px;
  background: var(--pi-bg-primary, #ffffff);
  border-radius: 4px;
  margin-bottom: 5px;
}

.action-badge {
  padding: 4px 8px;
  border-radius: 3px;
  font-size: 12px;
  font-weight: bold;
  color: white;
  white-space: nowrap;
}

.action-badge.badge-click {
  background: #007bff;
}

.action-badge.badge-send_keys {
  background: #6c757d;
}

.action-badge.badge-wait {
  background: #ffc107;
  color: #000;
}

.action-badge.badge-parse {
  background: #28a745;
}

.action-details {
  flex: 1;
  font-size: 14px;
  color: var(--pi-text-secondary, #495057);
}

.rules-selector {
  max-height: 200px;
  overflow-y: auto;
  border: 1px solid var(--pi-border-color, #dee2e6);
  border-radius: 4px;
  padding: 10px;
  background: var(--pi-bg-secondary, #f8f9fa);
  color: var(--pi-text-primary, inherit);
}

.rules-selector .form-check-label {
  color: var(--pi-text-primary, inherit);
}

.actions-builder-list {
  max-height: 400px;
  overflow-y: auto;
}

.action-builder-item {
  background: var(--pi-bg-secondary, #f8f9fa);
  padding: 15px;
  border-radius: 4px;
  margin-bottom: 10px;
  border-left: 3px solid #007bff;
}

.action-item-header {
  display: flex;
  justify-content: space-between;
  align-items: center;
  margin-bottom: 10px;
}

.action-log {
  background: var(--pi-bg-secondary, #f8f9fa);
  padding: 10px;
  border-radius: 4px;
  min-height: 50px;
  max-height: 200px;
  overflow-y: auto;
  font-family: monospace;
  font-size: 12px;
  color: var(--pi-text-primary, inherit);
}

/* Modal Styles */
.modal {
  z-index: 1050;
}

.modal-backdrop {
  position: fixed;
  top: 0;
  left: 0;
  z-index: 1040;
  width: 100vw;
  height: 100vh;
  background-color: rgba(0, 0, 0, 0.5);
}

.modal-dialog {
  position: relative;
  width: auto;
  margin: 1.75rem auto;
  max-width: 500px;
}

.modal-dialog.modal-lg {
  max-width: 800px;
}

.modal-content {
  position: relative;
  display: flex;
  flex-direction: column;
  width: 100%;
  pointer-events: auto;
  background-color: var(--pi-bg-primary, #ffffff);
  background-clip: padding-box;
  border: 1px solid var(--pi-border-color, rgba(0, 0, 0, 0.2));
  border-radius: 0.3rem;
  outline: 0;
  color: var(--pi-text-primary, inherit);
}

.modal-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 1rem;
  border-bottom: 1px solid var(--pi-border-color, #dee2e6);
}

.modal-title {
  margin: 0;
  line-height: 1.5;
  font-size: 1.25rem;
}

.modal-body {
  position: relative;
  flex: 1 1 auto;
  padding: 1rem;
}

.modal-footer {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: flex-end;
  padding: 0.75rem;
  border-top: 1px solid var(--pi-border-color, #dee2e6);
  gap: 0.5rem;
}

@media (max-width: 1200px) {
  .main-grid {
    grid-template-columns: 1fr;
  }
}
</style>
