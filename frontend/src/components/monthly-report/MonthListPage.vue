<template>
  <div class="month-list-page">
    <!-- Toast Container -->
    <ToastContainer />

    <h1 class="h4 mb-3">Ежемесячные отчёты</h1>

    <div class="d-flex flex-wrap align-items-center month-toolbar mb-3">
      <div class="input-group input-group-sm" style="max-width: 340px;">
        <span class="input-group-text"><i class="bi bi-search"></i></span>
        <input
          v-model="searchQuery"
          type="text"
          class="form-control"
          placeholder="Поиск: ноябрь, 2025, Иркутск..."
        />
      </div>

      <div class="input-group input-group-sm" style="width: 220px;">
        <span class="input-group-text"><i class="bi bi-filter"></i></span>
        <select v-model="selectedYear" class="form-select">
          <option value="">Все годы</option>
          <option v-for="year in availableYears" :key="year" :value="year">
            {{ year }}
          </option>
        </select>
      </div>

      <div class="ms-auto d-flex align-items-center small text-muted">
        <span v-if="!loading">{{ visibleCount }} из {{ months.length }}</span>
      </div>

      <a
        v-if="permissions.upload_monthly_report"
        class="btn btn-success btn-sm ms-2"
        href="/monthly-report/upload/"
      >
        <i class="bi bi-file-earmark-excel"></i> Загрузка Excel
      </a>

      <button
        v-if="permissions.sync_from_inventory"
        class="btn btn-primary btn-sm ms-2"
        @click="startGlpiExport"
        :disabled="glpiExportInProgress"
      >
        <i class="bi bi-cloud-upload"></i> Выгрузка в GLPI
      </button>
    </div>

    <!-- Loading state: каркас карточек вместо спиннера. Появляется только если ответ дольше
         SKELETON_DELAY_MS - при горячем кэше данные приходят раньше и ничего не мигает. -->
    <div v-if="loading">
      <div
        v-if="showSkeleton"
        class="row row-cols-1 row-cols-sm-2 row-cols-md-3 row-cols-lg-4 g-3"
        role="status"
        aria-busy="true"
      >
        <span class="visually-hidden">Загрузка...</span>
        <div v-for="n in SKELETON_CARDS" :key="n" class="col" aria-hidden="true">
          <div class="card shadow-sm month-card month-card-skeleton h-100">
            <div class="card-body placeholder-glow">
              <div class="d-flex align-items-start justify-content-between">
                <div class="w-50">
                  <span class="placeholder placeholder-xs col-4"></span>
                  <span class="placeholder col-9 d-block mt-1"></span>
                </div>
                <span class="placeholder col-4 rounded-pill"></span>
              </div>
              <div class="mt-3 pt-2 border-top">
                <div class="d-flex justify-content-between mb-1">
                  <span class="placeholder placeholder-sm col-4"></span>
                  <span class="placeholder placeholder-sm col-2"></span>
                </div>
                <span class="placeholder d-block w-100 skeleton-progress"></span>
                <div v-for="row in 3" :key="row" class="d-flex justify-content-between mt-2">
                  <span class="placeholder placeholder-sm col-5"></span>
                  <span class="placeholder placeholder-sm col-2"></span>
                </div>
                <span class="placeholder placeholder-sm col-4 d-block mt-3"></span>
                <span class="placeholder placeholder-sm col-4 d-block mt-2"></span>
                <span class="placeholder placeholder-sm col-5 d-block mt-2"></span>
                <div class="d-flex justify-content-between align-items-center mt-3">
                  <span class="placeholder placeholder-sm col-4"></span>
                  <span class="d-flex gap-1 col-4 justify-content-end">
                    <span v-for="btn in 3" :key="btn" class="placeholder skeleton-btn"></span>
                  </span>
                </div>
              </div>
            </div>
          </div>
        </div>
      </div>
    </div>

    <!-- Months grid -->
    <div v-else class="row row-cols-1 row-cols-sm-2 row-cols-md-3 row-cols-lg-4 g-3">
      <div
        v-for="month in filteredMonths"
        :key="month.month_str"
        class="col month-item"
      >
        <a :href="`/monthly-report/${month.month_str}/`" class="text-decoration-none">
          <div class="card shadow-sm month-card h-100">
            <div class="card-body d-flex flex-column">
              <div class="d-flex align-items-start justify-content-between">
                <div>
                  <div class="text-muted small">{{ month.year }}</div>
                  <div class="fw-semibold">{{ month.month_name }}</div>
                  <!-- Бейдж "Скрыт" для неопубликованных месяцев (только админы видят) -->
                  <div v-if="!month.is_published && permissions.manage_months" class="mt-1">
                    <span class="badge bg-warning-subtle text-warning-emphasis" title="Месяц виден только администраторам">
                      <i class="bi bi-eye-slash"></i> Скрыт
                    </span>
                  </div>
                </div>

                <div class="text-end">
                  <span class="badge bg-primary-subtle text-primary-emphasis month-badge">
                    {{ month.count }} записей
                  </span>
                  <div v-if="month.is_editable" class="small mt-1">
                    <span class="badge bg-success-subtle text-success-emphasis" title="Редактирование открыто">
                      <i class="bi bi-unlock"></i> до {{ month.edit_until }}
                    </span>
                  </div>
                </div>
              </div>

              <!-- Метрики заполненности и пользователей -->
              <div class="mt-3 pt-2 border-top">
                <!-- Процент заполненности -->
                <div v-if="month.completion_percentage !== null" class="mb-2">
                  <div class="d-flex justify-content-between align-items-center mb-1">
                    <span class="small text-muted">Заполнено</span>
                    <span class="small fw-semibold" :class="getCompletionClass(month.completion_percentage)">
                      {{ month.completion_percentage }}%
                    </span>
                  </div>
                  <div class="progress" style="height: 5px;">
                    <div
                      class="progress-bar"
                      :class="getCompletionBarClass(month.completion_percentage)"
                      :style="{ width: month.completion_percentage + '%' }"
                      role="progressbar"
                      :aria-valuenow="month.completion_percentage"
                      aria-valuemin="0"
                      aria-valuemax="100"
                    ></div>
                  </div>
                </div>

                <!-- Метрики автозаполнения (только с правами) -->
                <div v-if="permissions.view_monthly_report_metrics && month.auto_fill_potential_percentage !== undefined" class="mb-2">
                  <div class="d-flex justify-content-between align-items-center mb-1">
                    <span class="small text-muted" title="Процент записей которые могут быть заполнены автоматически из inventory">
                      <i class="bi bi-robot"></i> Потенциал
                    </span>
                    <span class="small fw-semibold text-info">
                      {{ month.auto_fill_potential_percentage }}%
                    </span>
                  </div>
                  <div class="d-flex justify-content-between align-items-center">
                    <span class="small text-muted" title="Процент записей которые были заполнены автоматически и не изменены вручную">
                      <i class="bi bi-check-circle"></i> Фактически
                    </span>
                    <span class="small fw-semibold text-success">
                      {{ month.auto_fill_actual_percentage }}%
                    </span>
                  </div>
                  <div
                    v-if="month.auto_fill_plus_unchanged_percentage !== undefined && month.auto_fill_plus_unchanged_percentage !== null"
                    class="d-flex justify-content-between align-items-center"
                  >
                    <span class="small text-muted" title="Фактически + позиции, у которых конечный счётчик за месяц не изменился (склад, простой). Остаток до 100% - позиции, которые реально заполняют вручную. Точное значение - после заполнения месяца.">
                      <i class="bi bi-box-seam"></i> Факт + без изменений
                    </span>
                    <span class="small fw-semibold text-success">
                      {{ month.auto_fill_plus_unchanged_percentage }}%
                    </span>
                  </div>
                </div>

                <!-- Diff с предыдущим месяцем -->
                <div
                  v-if="permissions.view_monthly_report_metrics && (month.diff_added !== null || month.diff_removed !== null)"
                  class="small mb-1"
                >
                  <!-- Изменения состава -->
                  <div
                    class="d-flex align-items-center diff-link clickable"
                    @click.prevent.stop="showDiffModal(month, 'composition')"
                    title="Изменения состава устройств относительно предыдущего месяца"
                  >
                    <i class="bi bi-arrow-left-right me-1"></i>
                    <span class="me-1">Состав:</span>
                    <span v-if="month.diff_added > 0" class="text-success me-1">+{{ month.diff_added }}</span>
                    <span v-if="month.diff_removed > 0" class="text-danger me-1">&minus;{{ month.diff_removed }}</span>
                    <span v-if="month.diff_added === 0 && month.diff_removed === 0" class="text-muted">без изменений</span>
                    <i class="bi bi-box-arrow-up-right ms-1" style="font-size: 0.7rem;"></i>
                  </div>

                  <!-- Изменения потенциала (только с правами на метрики) -->
                  <div
                    v-if="permissions.view_monthly_report_metrics && (month.diff_ip_gained > 0 || month.diff_ip_lost > 0)"
                    class="d-flex align-items-center diff-link clickable mt-1"
                    @click.prevent.stop="showDiffModal(month, 'potential')"
                    title="Изменения потенциала автозаполнения (device_ip)"
                  >
                    <i class="bi bi-hdd-network me-1"></i>
                    <span class="me-1">Сеть:</span>
                    <span v-if="month.diff_ip_gained > 0" class="text-success me-1">+{{ month.diff_ip_gained }}</span>
                    <span v-if="month.diff_ip_lost > 0" class="text-danger me-1">&minus;{{ month.diff_ip_lost }}</span>
                    <i class="bi bi-box-arrow-up-right ms-1" style="font-size: 0.7rem;"></i>
                  </div>
                </div>

                <!-- Количество пользователей (кликабельно) -->
                <div
                  v-if="month.unique_users_count > 0"
                  class="d-flex align-items-center small users-count-link"
                  :class="{ 'clickable': permissions.view_monthly_report_metrics }"
                  @click.prevent.stop="permissions.view_monthly_report_metrics && showUsersModal(month)"
                  :title="permissions.view_monthly_report_metrics ? 'Показать список пользователей' : ''"
                >
                  <i class="bi bi-people me-1"></i>
                  <span>{{ month.unique_users_count }} {{ getUsersLabel(month.unique_users_count) }}</span>
                  <i v-if="permissions.view_monthly_report_metrics" class="bi bi-box-arrow-up-right ms-1" style="font-size: 0.7rem;"></i>
                </div>
              </div>

              <div class="mt-2 small text-muted">
                <i class="bi bi-chevron-right"></i> открыть отчёт
              </div>
            </div>

            <!-- Маленькие кнопки внизу справа -->
            <div class="card-buttons">
              <!-- Кнопка публикации (только для админов) -->
              <button
                v-if="permissions.manage_months"
                class="btn btn-sm publish-toggle-btn"
                :class="month.is_published ? 'btn-outline-warning' : 'btn-outline-success'"
                :title="month.is_published ? 'Скрыть месяц от пользователей' : 'Опубликовать месяц для всех'"
                @click.prevent.stop="togglePublished(month)"
              >
                <i :class="month.is_published ? 'bi bi-eye-slash' : 'bi bi-eye'"></i>
              </button>

              <!-- Кнопка удаления (только для пользователей с правом can_delete_month) -->
              <button
                v-if="permissions.can_delete_month"
                class="btn btn-sm btn-outline-danger delete-btn"
                title="Удалить месяц и все данные"
                @click.prevent.stop="deleteMonth(month)"
              >
                <i class="bi bi-trash"></i>
              </button>

              <!-- Кнопка экспорта -->
              <a
                :href="`/monthly-report/${month.year}/${month.month_number}/export-excel/`"
                class="btn btn-sm btn-outline-secondary export-btn"
                title="Скачать Excel"
                @click.stop
              >
                <i class="bi bi-download"></i>
              </a>
            </div>
          </div>
        </a>
      </div>

      <div v-if="filteredMonths.length === 0" class="col">
        <div class="alert alert-secondary mb-0">
          {{ months.length === 0 ? 'Нет загруженных месяцев.' : 'Нет результатов по вашему запросу.' }}
        </div>
      </div>
    </div>

    <!-- Модальное окно с пользователями -->
    <div v-if="showUsersDialog" class="modal fade show d-block" tabindex="-1" role="dialog" style="background-color: rgba(0,0,0,0.5);">
      <div class="modal-dialog modal-lg" role="document">
        <div class="modal-content">
          <div class="modal-header">
            <h5 class="modal-title">
              <i class="bi bi-people"></i>
              Пользователи редактировавшие {{ selectedMonth?.month_name }} {{ selectedMonth?.year }}
            </h5>
            <button type="button" class="btn-close" @click="closeUsersModal" aria-label="Close"></button>
          </div>
          <div class="modal-body">
            <!-- Загрузка -->
            <div v-if="usersLoading" class="text-center py-3">
              <div class="spinner-border text-primary" role="status">
                <span class="visually-hidden">Загрузка...</span>
              </div>
            </div>

            <!-- Ошибка -->
            <div v-else-if="usersError" class="alert alert-danger">
              <i class="bi bi-exclamation-triangle"></i>
              {{ usersError }}
            </div>

            <!-- Таблица пользователей -->
            <div v-else-if="usersData" class="table-responsive">
              <table class="table table-hover table-sm">
                <thead>
                  <tr>
                    <th style="width: 50px;">№</th>
                    <th class="sortable-header" @click="changeSorting('full_name')" style="cursor: pointer; white-space: nowrap;">
                      <span>ФИО</span>
                      <i class="bi" :class="getSortIcon('full_name')"></i>
                    </th>
                    <th style="width: 120px;">Логин</th>
                    <th class="text-end sortable-header" style="width: 160px; cursor: pointer; white-space: nowrap;"
                        title="Редактирование полей которые были заполнены автоматически"
                        @click="changeSorting('edited_auto_count')">
                      <span><i class="bi bi-pencil-square text-warning"></i> Отред. авто</span>
                      <i class="bi" :class="getSortIcon('edited_auto_count')"></i>
                    </th>
                    <th class="text-end sortable-header" style="width: 130px; cursor: pointer; white-space: nowrap;"
                        title="Заполнение полей которые были пустыми"
                        @click="changeSorting('filled_empty_count')">
                      <span><i class="bi bi-plus-circle text-info"></i> Заполнил</span>
                      <i class="bi" :class="getSortIcon('filled_empty_count')"></i>
                    </th>
                    <th class="text-end sortable-header" style="width: 110px; cursor: pointer; white-space: nowrap;"
                        @click="changeSorting('changes_count')">
                      <span>Всего</span>
                      <i class="bi" :class="getSortIcon('changes_count')"></i>
                    </th>
                  </tr>
                </thead>
                <tbody>
                  <tr v-for="(user, index) in sortedUsers" :key="user.username">
                    <td>{{ index + 1 }}</td>
                    <td>{{ user.full_name }}</td>
                    <td><code class="small">{{ user.username }}</code></td>
                    <td class="text-end">
                      <a
                        :href="getUserChangesLink(user.full_name, 'edited_auto')"
                        class="badge bg-warning-subtle text-warning-emphasis text-decoration-none change-badge"
                        :title="`Показать изменения автоматических счетчиков пользователя ${user.full_name}`"
                        @click.stop
                      >
                        {{ user.edited_auto_count }}
                      </a>
                    </td>
                    <td class="text-end">
                      <a
                        :href="getUserChangesLink(user.full_name, 'filled_empty')"
                        class="badge bg-info-subtle text-info-emphasis text-decoration-none change-badge"
                        :title="`Показать заполненные пустые поля пользователем ${user.full_name}`"
                        @click.stop
                      >
                        {{ user.filled_empty_count }}
                      </a>
                    </td>
                    <td class="text-end">
                      <a
                        :href="getUserChangesLink(user.full_name, 'all')"
                        class="badge bg-primary-subtle text-primary-emphasis text-decoration-none change-badge"
                        :title="`Показать все изменения пользователя ${user.full_name}`"
                        @click.stop
                      >
                        {{ user.changes_count }}
                      </a>
                    </td>
                  </tr>
                </tbody>
                <tfoot v-if="usersData.users.length > 1">
                  <tr class="fw-semibold">
                    <td colspan="3">Итого</td>
                    <td class="text-end">
                      <a
                        :href="getUserChangesLink(null, 'edited_auto')"
                        class="badge bg-warning-subtle text-warning-emphasis text-decoration-none change-badge"
                        title="Показать все изменения автоматических счетчиков"
                        @click.stop
                      >
                        {{ usersData.total_edited_auto }}
                      </a>
                    </td>
                    <td class="text-end">
                      <a
                        :href="getUserChangesLink(null, 'filled_empty')"
                        class="badge bg-info-subtle text-info-emphasis text-decoration-none change-badge"
                        title="Показать все заполненные пустые поля"
                        @click.stop
                      >
                        {{ usersData.total_filled_empty }}
                      </a>
                    </td>
                    <td class="text-end">
                      <a
                        :href="getUserChangesLink(null, 'all')"
                        class="badge bg-success-subtle text-success-emphasis text-decoration-none change-badge"
                        title="Показать все изменения"
                        @click.stop
                      >
                        {{ usersData.total_changes }}
                      </a>
                    </td>
                  </tr>
                </tfoot>
              </table>

              <div v-if="usersData.users.length === 0" class="alert alert-secondary mb-0">
                Нет данных об изменениях
              </div>
            </div>
          </div>
          <div class="modal-footer">
            <button type="button" class="btn btn-secondary" @click="closeUsersModal">Закрыть</button>
          </div>
        </div>
      </div>
    </div>

    <!-- Модальное окно diff между месяцами -->
    <div v-if="showDiffDialog" class="modal fade show d-block" tabindex="-1" role="dialog" style="background-color: rgba(0,0,0,0.5);">
      <div class="modal-dialog modal-xl" role="document">
        <div class="modal-content">
          <div class="modal-header">
            <h5 class="modal-title">
              <i class="bi bi-arrow-left-right"></i>
              Изменения состава: {{ diffMonth?.month_name }} {{ diffMonth?.year }}
              <span v-if="diffData" class="small text-muted">
                (относительно {{ diffData.prev_month }})
              </span>
            </h5>
            <button type="button" class="btn-close" @click="closeDiffModal" aria-label="Close"></button>
          </div>
          <div class="modal-body">
            <!-- Загрузка -->
            <div v-if="diffLoading" class="text-center py-3">
              <div class="spinner-border text-primary" role="status">
                <span class="visually-hidden">Загрузка...</span>
              </div>
            </div>

            <!-- Ошибка -->
            <div v-else-if="diffError" class="alert alert-danger">
              <i class="bi bi-exclamation-triangle"></i>
              {{ diffError }}
            </div>

            <!-- Результат diff -->
            <div v-else-if="diffData">
              <!-- Секция выбора: Состав или Потенциал -->
              <ul class="nav nav-pills mb-3" role="tablist">
                <li class="nav-item">
                  <button
                    class="nav-link"
                    :class="{ active: diffSection === 'composition' }"
                    @click="diffSection = 'composition'; diffTab = 'added'"
                  >
                    <i class="bi bi-arrow-left-right"></i> Состав
                    <span class="badge bg-secondary ms-1">{{ diffData.added.length + diffData.removed.length }}</span>
                  </button>
                </li>
                <li v-if="diffData.ip_gained !== undefined" class="nav-item">
                  <button
                    class="nav-link"
                    :class="{ active: diffSection === 'potential' }"
                    @click="diffSection = 'potential'; diffTab = 'ip_lost'"
                  >
                    <i class="bi bi-hdd-network"></i> Сеть / Потенциал
                    <span class="badge bg-secondary ms-1">{{ diffData.ip_gained.length + diffData.ip_lost.length }}</span>
                  </button>
                </li>
                <li v-if="diffData.autofill_gained !== undefined" class="nav-item">
                  <button
                    class="nav-link"
                    :class="{ active: diffSection === 'autofill' }"
                    @click="diffSection = 'autofill'; diffTab = 'autofill_lost'"
                  >
                    <i class="bi bi-robot"></i> Автозаполнение
                    <span class="badge bg-secondary ms-1">{{ diffData.autofill_gained.length + diffData.autofill_lost.length }}</span>
                  </button>
                </li>
              </ul>

              <!-- ===== СЕКЦИЯ: Состав ===== -->
              <div v-if="diffSection === 'composition'">
                <div class="row text-center mb-3">
                  <div class="col-6">
                    <div class="card border-success">
                      <div class="card-body py-2">
                        <h4 class="mb-0 text-success">+{{ diffData.added.length }}</h4>
                        <small class="text-muted">Добавлено</small>
                      </div>
                    </div>
                  </div>
                  <div class="col-6">
                    <div class="card border-danger">
                      <div class="card-body py-2">
                        <h4 class="mb-0 text-danger">&minus;{{ diffData.removed.length }}</h4>
                        <small class="text-muted">Удалено</small>
                      </div>
                    </div>
                  </div>
                </div>

                <ul class="nav nav-tabs mb-3" role="tablist">
                  <li class="nav-item">
                    <button class="nav-link" :class="{ active: diffTab === 'added' }" @click="diffTab = 'added'">
                      <i class="bi bi-plus-circle text-success"></i> Добавлено ({{ diffData.added.length }})
                    </button>
                  </li>
                  <li class="nav-item">
                    <button class="nav-link" :class="{ active: diffTab === 'removed' }" @click="diffTab = 'removed'">
                      <i class="bi bi-dash-circle text-danger"></i> Удалено ({{ diffData.removed.length }})
                    </button>
                  </li>
                </ul>

                <div class="input-group input-group-sm mb-2" style="max-width: 300px;">
                  <span class="input-group-text"><i class="bi bi-search"></i></span>
                  <input v-model="diffSearch" type="text" class="form-control" placeholder="Поиск по модели, инв. номеру..." />
                </div>

                <div v-if="diffTab === 'added'" class="table-responsive">
                  <table v-if="filteredDiffAdded.length > 0" class="table table-hover table-sm">
                    <thead><tr><th style="width:50px;">№</th><th>Инв. номер</th><th>Серийный номер</th><th>Модель</th><th>Организация</th><th>Адрес</th></tr></thead>
                    <tbody>
                      <tr v-for="(item, idx) in filteredDiffAdded" :key="item.inventory_number">
                        <td>{{ idx + 1 }}</td>
                        <td><code class="small">{{ item.inventory_number }}</code></td>
                        <td class="small">{{ item.serial_number }}</td>
                        <td>{{ item.equipment_model }}</td>
                        <td class="small">{{ item.organization }}</td>
                        <td class="small">{{ item.city }}, {{ item.address }}</td>
                      </tr>
                    </tbody>
                  </table>
                  <div v-else class="alert alert-secondary mb-0">{{ diffSearch ? 'Ничего не найдено' : 'Нет добавленных позиций' }}</div>
                </div>

                <div v-if="diffTab === 'removed'" class="table-responsive">
                  <table v-if="filteredDiffRemoved.length > 0" class="table table-hover table-sm">
                    <thead><tr><th style="width:50px;">№</th><th>Инв. номер</th><th>Серийный номер</th><th>Модель</th><th>Организация</th><th>Адрес</th></tr></thead>
                    <tbody>
                      <tr v-for="(item, idx) in filteredDiffRemoved" :key="item.inventory_number">
                        <td>{{ idx + 1 }}</td>
                        <td><code class="small">{{ item.inventory_number }}</code></td>
                        <td class="small">{{ item.serial_number }}</td>
                        <td>{{ item.equipment_model }}</td>
                        <td class="small">{{ item.organization }}</td>
                        <td class="small">{{ item.city }}, {{ item.address }}</td>
                      </tr>
                    </tbody>
                  </table>
                  <div v-else class="alert alert-secondary mb-0">{{ diffSearch ? 'Ничего не найдено' : 'Нет удалённых позиций' }}</div>
                </div>
              </div>

              <!-- ===== СЕКЦИЯ: Потенциал (device_ip) ===== -->
              <div v-if="diffSection === 'potential' && diffData.ip_gained !== undefined">
                <div class="row text-center mb-3">
                  <div class="col-6">
                    <div class="card border-success">
                      <div class="card-body py-2">
                        <h4 class="mb-0 text-success">+{{ diffData.ip_gained.length }}</h4>
                        <small class="text-muted">Получили IP</small>
                      </div>
                    </div>
                  </div>
                  <div class="col-6">
                    <div class="card border-danger">
                      <div class="card-body py-2">
                        <h4 class="mb-0 text-danger">&minus;{{ diffData.ip_lost.length }}</h4>
                        <small class="text-muted">Потеряли IP</small>
                      </div>
                    </div>
                  </div>
                </div>

                <p class="small text-muted mb-2">
                  <i class="bi bi-info-circle"></i>
                  Устройства которые есть в обоих месяцах, но у которых изменился статус привязки к IP-адресу (device_ip).
                  Это влияет на метрику «Потенциал».
                </p>

                <!-- Подсказка о восстановимых устройствах -->
                <div v-if="diffData.recoverable_ip_count > 0" class="alert alert-info py-2 mb-3">
                  <i class="bi bi-lightbulb"></i>
                  <strong>{{ diffData.recoverable_ip_count }}</strong> из {{ diffData.ip_lost.length }} потерявших IP
                  сейчас доступны в inventory. При повторной синхронизации они подтянутся обратно.
                </div>

                <ul class="nav nav-tabs mb-3" role="tablist">
                  <li class="nav-item">
                    <button class="nav-link" :class="{ active: diffTab === 'ip_lost' }" @click="diffTab = 'ip_lost'">
                      <i class="bi bi-dash-circle text-danger"></i> Потеряли IP ({{ diffData.ip_lost.length }})
                    </button>
                  </li>
                  <li class="nav-item">
                    <button class="nav-link" :class="{ active: diffTab === 'ip_gained' }" @click="diffTab = 'ip_gained'">
                      <i class="bi bi-plus-circle text-success"></i> Получили IP ({{ diffData.ip_gained.length }})
                    </button>
                  </li>
                </ul>

                <div class="input-group input-group-sm mb-2" style="max-width: 300px;">
                  <span class="input-group-text"><i class="bi bi-search"></i></span>
                  <input v-model="diffSearch" type="text" class="form-control" placeholder="Поиск по модели, инв. номеру..." />
                </div>

                <div v-if="diffTab === 'ip_lost'" class="table-responsive">
                  <table v-if="filteredDiffIpLost.length > 0" class="table table-hover table-sm">
                    <thead><tr><th style="width:50px;">№</th><th>Инв. номер</th><th>Серийный номер</th><th>Модель</th><th>Был IP</th><th>Сейчас</th><th>Организация</th></tr></thead>
                    <tbody>
                      <tr v-for="(item, idx) in filteredDiffIpLost" :key="item.inventory_number" :class="{ 'table-success': item.recoverable }">
                        <td>{{ idx + 1 }}</td>
                        <td><code class="small">{{ item.inventory_number }}</code></td>
                        <td class="small">{{ item.serial_number }}</td>
                        <td>{{ item.equipment_model }}</td>
                        <td class="small text-danger">{{ item.prev_device_ip }}</td>
                        <td class="small">
                          <span v-if="item.recoverable" class="text-success" :title="'Последний опрос: ' + formatDate(item.last_poll)">
                            <i class="bi bi-check-circle-fill"></i> {{ item.current_ip }}
                          </span>
                          <span v-else class="text-muted">
                            <i class="bi bi-x-circle"></i> нет
                          </span>
                        </td>
                        <td class="small">{{ item.organization }}</td>
                      </tr>
                    </tbody>
                  </table>
                  <div v-else class="alert alert-secondary mb-0">{{ diffSearch ? 'Ничего не найдено' : 'Нет устройств потерявших IP' }}</div>
                </div>

                <div v-if="diffTab === 'ip_gained'" class="table-responsive">
                  <table v-if="filteredDiffIpGained.length > 0" class="table table-hover table-sm">
                    <thead><tr><th style="width:50px;">№</th><th>Инв. номер</th><th>Серийный номер</th><th>Модель</th><th>IP-адрес</th><th>Организация</th></tr></thead>
                    <tbody>
                      <tr v-for="(item, idx) in filteredDiffIpGained" :key="item.inventory_number">
                        <td>{{ idx + 1 }}</td>
                        <td><code class="small">{{ item.inventory_number }}</code></td>
                        <td class="small">{{ item.serial_number }}</td>
                        <td>{{ item.equipment_model }}</td>
                        <td class="small text-success">{{ item.device_ip }}</td>
                        <td class="small">{{ item.organization }}</td>
                      </tr>
                    </tbody>
                  </table>
                  <div v-else class="alert alert-secondary mb-0">{{ diffSearch ? 'Ничего не найдено' : 'Нет устройств получивших IP' }}</div>
                </div>
              </div>

              <!-- ===== СЕКЦИЯ: Автозаполнение ===== -->
              <div v-if="diffSection === 'autofill' && diffData.autofill_gained !== undefined">
                <div class="row text-center mb-3">
                  <div class="col-6">
                    <div class="card border-success">
                      <div class="card-body py-2">
                        <h4 class="mb-0 text-success">+{{ diffData.autofill_gained.length }}</h4>
                        <small class="text-muted">Стали автозаполняться</small>
                      </div>
                    </div>
                  </div>
                  <div class="col-6">
                    <div class="card border-danger">
                      <div class="card-body py-2">
                        <h4 class="mb-0 text-danger">&minus;{{ diffData.autofill_lost.length }}</h4>
                        <small class="text-muted">Перестали</small>
                      </div>
                    </div>
                  </div>
                </div>

                <p class="small text-muted mb-2">
                  <i class="bi bi-info-circle"></i>
                  Устройства у которых изменился статус фактического автозаполнения (счётчики заполнены автоматически и не редактировались вручную).
                  Это влияет на метрику «Фактически».
                </p>

                <!-- Подсказка о восстановимых устройствах -->
                <div v-if="diffData.recoverable_autofill_count > 0" class="alert alert-info py-2 mb-3">
                  <i class="bi bi-lightbulb"></i>
                  <strong>{{ diffData.recoverable_autofill_count }}</strong> из {{ diffData.autofill_lost.length }} потерявших автозаполнение
                  сейчас доступны в inventory. При повторной синхронизации данные подтянутся.
                </div>

                <ul class="nav nav-tabs mb-3" role="tablist">
                  <li class="nav-item">
                    <button class="nav-link" :class="{ active: diffTab === 'autofill_lost' }" @click="diffTab = 'autofill_lost'">
                      <i class="bi bi-dash-circle text-danger"></i> Перестали ({{ diffData.autofill_lost.length }})
                    </button>
                  </li>
                  <li class="nav-item">
                    <button class="nav-link" :class="{ active: diffTab === 'autofill_gained' }" @click="diffTab = 'autofill_gained'">
                      <i class="bi bi-plus-circle text-success"></i> Стали ({{ diffData.autofill_gained.length }})
                    </button>
                  </li>
                </ul>

                <div class="input-group input-group-sm mb-2" style="max-width: 300px;">
                  <span class="input-group-text"><i class="bi bi-search"></i></span>
                  <input v-model="diffSearch" type="text" class="form-control" placeholder="Поиск по модели, инв. номеру..." />
                </div>

                <div v-if="diffTab === 'autofill_lost'" class="table-responsive">
                  <table v-if="filteredDiffAutofillLost.length > 0" class="table table-hover table-sm">
                    <thead><tr><th style="width:50px;">№</th><th>Инв. номер</th><th>Серийный номер</th><th>Модель</th><th>IP</th><th>Причина</th><th>Сейчас</th><th>Организация</th></tr></thead>
                    <tbody>
                      <tr v-for="(item, idx) in filteredDiffAutofillLost" :key="item.inventory_number" :class="{ 'table-success': item.recoverable }">
                        <td>{{ idx + 1 }}</td>
                        <td><code class="small">{{ item.inventory_number }}</code></td>
                        <td class="small">{{ item.serial_number }}</td>
                        <td>{{ item.equipment_model }}</td>
                        <td class="small">{{ item.device_ip || '—' }}</td>
                        <td class="small"><span class="badge bg-warning-subtle text-warning-emphasis text-wrap text-start">{{ item.reason }}</span></td>
                        <td class="small">
                          <span v-if="item.recoverable" class="text-success" :title="'Последний опрос: ' + formatDate(item.last_poll)">
                            <i class="bi bi-check-circle-fill"></i> {{ item.current_ip }}
                          </span>
                          <span v-else class="text-muted">
                            <i class="bi bi-x-circle"></i> нет
                          </span>
                        </td>
                        <td class="small">{{ item.organization }}</td>
                      </tr>
                    </tbody>
                  </table>
                  <div v-else class="alert alert-secondary mb-0">{{ diffSearch ? 'Ничего не найдено' : 'Нет устройств переставших автозаполняться' }}</div>
                </div>

                <div v-if="diffTab === 'autofill_gained'" class="table-responsive">
                  <table v-if="filteredDiffAutofillGained.length > 0" class="table table-hover table-sm">
                    <thead><tr><th style="width:50px;">№</th><th>Инв. номер</th><th>Серийный номер</th><th>Модель</th><th>IP</th><th>Организация</th></tr></thead>
                    <tbody>
                      <tr v-for="(item, idx) in filteredDiffAutofillGained" :key="item.inventory_number">
                        <td>{{ idx + 1 }}</td>
                        <td><code class="small">{{ item.inventory_number }}</code></td>
                        <td class="small">{{ item.serial_number }}</td>
                        <td>{{ item.equipment_model }}</td>
                        <td class="small text-success">{{ item.device_ip }}</td>
                        <td class="small">{{ item.organization }}</td>
                      </tr>
                    </tbody>
                  </table>
                  <div v-else class="alert alert-secondary mb-0">{{ diffSearch ? 'Ничего не найдено' : 'Нет устройств начавших автозаполняться' }}</div>
                </div>
              </div>
            </div>
          </div>
          <div class="modal-footer">
            <button type="button" class="btn btn-secondary" @click="closeDiffModal">Закрыть</button>
          </div>
        </div>
      </div>
    </div>

    <!-- Модальное окно выгрузки в GLPI -->
    <div v-if="showGlpiExportDialog" class="modal fade show d-block" tabindex="-1" role="dialog" style="background-color: rgba(0,0,0,0.5);">
      <div class="modal-dialog modal-lg" role="document">
        <div class="modal-content">
          <div class="modal-header">
            <h5 class="modal-title">
              <i class="bi bi-cloud-upload"></i>
              Выгрузка счетчиков в GLPI
            </h5>
            <button
              type="button"
              class="btn-close"
              @click="closeGlpiExportDialog"
              :disabled="glpiExportInProgress"
              aria-label="Close"
            ></button>
          </div>
          <div class="modal-body">
            <!-- Статус выгрузки -->
            <div v-if="glpiExportState === 'starting'" class="text-center py-3">
              <div class="spinner-border text-primary" role="status">
                <span class="visually-hidden">Запуск...</span>
              </div>
              <p class="mt-2 text-muted">Запуск задачи выгрузки...</p>
            </div>

            <!-- Прогресс выгрузки -->
            <div v-else-if="glpiExportState === 'progress' || glpiExportState === 'pending'">
              <div class="mb-3">
                <div class="d-flex justify-content-between align-items-center mb-2">
                  <span class="fw-semibold">{{ glpiExportProgress.message || 'Выполнение...' }}</span>
                  <span class="badge bg-primary">{{ glpiExportProgress.percent }}%</span>
                </div>
                <div class="progress" style="height: 25px;">
                  <div
                    class="progress-bar progress-bar-striped progress-bar-animated"
                    role="progressbar"
                    :style="{ width: glpiExportProgress.percent + '%' }"
                    :aria-valuenow="glpiExportProgress.percent"
                    aria-valuemin="0"
                    aria-valuemax="100"
                  >
                    {{ glpiExportProgress.current }} / {{ glpiExportProgress.total }}
                  </div>
                </div>
              </div>
              <p class="small text-muted mb-0">
                <i class="bi bi-info-circle"></i>
                Не закрывайте это окно до завершения выгрузки
              </p>
            </div>

            <!-- Результат выгрузки -->
            <div v-else-if="glpiExportState === 'success'">
              <div class="alert alert-success">
                <i class="bi bi-check-circle"></i>
                {{ glpiExportResult.message || 'Выгрузка завершена' }}
              </div>

              <div class="row text-center mb-3">
                <div class="col-3">
                  <div class="card border-success">
                    <div class="card-body py-2">
                      <h4 class="mb-0 text-success">{{ glpiExportResult.exported || 0 }}</h4>
                      <small class="text-muted">Выгружено</small>
                    </div>
                  </div>
                </div>
                <div class="col-3">
                  <div class="card border-secondary">
                    <div class="card-body py-2">
                      <h4 class="mb-0">{{ glpiExportResult.total || 0 }}</h4>
                      <small class="text-muted">Всего</small>
                    </div>
                  </div>
                </div>
                <div class="col-3">
                  <div class="card border-warning">
                    <div class="card-body py-2">
                      <h4 class="mb-0 text-warning">{{ glpiExportResult.skipped || 0 }}</h4>
                      <small class="text-muted">Пропущено</small>
                    </div>
                  </div>
                </div>
                <div class="col-3">
                  <div class="card" :class="glpiExportResult.errors > 0 ? 'border-danger' : 'border-secondary'">
                    <div class="card-body py-2">
                      <h4 class="mb-0" :class="glpiExportResult.errors > 0 ? 'text-danger' : ''">
                        {{ glpiExportResult.errors || 0 }}
                      </h4>
                      <small class="text-muted">Ошибок</small>
                    </div>
                  </div>
                </div>
              </div>

              <!-- Причины пропуска -->
              <div v-if="glpiExportResult.skipped > 0 && glpiExportResult.skip_reasons" class="mb-3">
                <h6 class="text-warning">
                  <i class="bi bi-info-circle"></i>
                  Причины пропуска устройств
                </h6>
                <div class="accordion" id="skipDetailsAccordion">
                  <!-- Дубликаты -->
                  <div v-if="glpiExportResult.skip_reasons.duplicates > 0" class="accordion-item">
                    <h2 class="accordion-header">
                      <button
                        class="accordion-button collapsed py-2"
                        type="button"
                        data-bs-toggle="collapse"
                        data-bs-target="#skipDuplicates"
                      >
                        <span class="text-muted small me-2">Дубликаты по серийному номеру:</span>
                        <span class="badge bg-secondary">{{ glpiExportResult.skip_reasons.duplicates }}</span>
                      </button>
                    </h2>
                    <div id="skipDuplicates" class="accordion-collapse collapse" data-bs-parent="#skipDetailsAccordion">
                      <div class="accordion-body p-2">
                        <div class="table-responsive" style="max-height: 300px; overflow-y: auto;">
                          <table class="table table-sm table-hover mb-0">
                            <thead class="table-light sticky-top">
                              <tr>
                                <th style="width: 40px;">№</th>
                                <th>Серийный номер</th>
                                <th>Инв. номера</th>
                                <th>Модель</th>
                                <th style="width: 80px;">Кол-во</th>
                              </tr>
                            </thead>
                            <tbody>
                              <tr v-for="(item, idx) in glpiExportResult.skip_details?.duplicates || []" :key="idx">
                                <td>{{ idx + 1 }}</td>
                                <td><code class="small">{{ item.serial_number }}</code></td>
                                <td class="small">{{ item.inventory_number || '-' }}</td>
                                <td class="small">{{ item.equipment_model || '-' }}</td>
                                <td><span class="badge bg-warning">{{ item.count }}</span></td>
                              </tr>
                            </tbody>
                          </table>
                        </div>
                      </div>
                    </div>
                  </div>

                  <!-- На автоопросе -->
                  <div v-if="glpiExportResult.skip_reasons.on_polling > 0" class="accordion-item">
                    <h2 class="accordion-header">
                      <button
                        class="accordion-button collapsed py-2"
                        type="button"
                        data-bs-toggle="collapse"
                        data-bs-target="#skipOnPolling"
                      >
                        <span class="text-muted small me-2">Находятся на автоопросе:</span>
                        <span class="badge bg-secondary">{{ glpiExportResult.skip_reasons.on_polling }}</span>
                      </button>
                    </h2>
                    <div id="skipOnPolling" class="accordion-collapse collapse" data-bs-parent="#skipDetailsAccordion">
                      <div class="accordion-body p-2">
                        <div class="table-responsive" style="max-height: 300px; overflow-y: auto;">
                          <table class="table table-sm table-hover mb-0">
                            <thead class="table-light sticky-top">
                              <tr>
                                <th style="width: 40px;">№</th>
                                <th>Серийный номер</th>
                                <th>Инв. номер</th>
                                <th>Модель</th>
                                <th>IP адрес</th>
                              </tr>
                            </thead>
                            <tbody>
                              <tr v-for="(item, idx) in glpiExportResult.skip_details?.on_polling || []" :key="idx">
                                <td>{{ idx + 1 }}</td>
                                <td><code class="small">{{ item.serial_number }}</code></td>
                                <td class="small">{{ item.inventory_number || '-' }}</td>
                                <td class="small">{{ item.equipment_model || '-' }}</td>
                                <td class="small"><code>{{ item.device_ip }}</code></td>
                              </tr>
                            </tbody>
                          </table>
                        </div>
                      </div>
                    </div>
                  </div>

                  <!-- Не найдены в Договорах -->
                  <div v-if="glpiExportResult.skip_reasons.not_in_contracts > 0" class="accordion-item">
                    <h2 class="accordion-header">
                      <button
                        class="accordion-button collapsed py-2"
                        type="button"
                        data-bs-toggle="collapse"
                        data-bs-target="#skipNotInContracts"
                      >
                        <span class="text-muted small me-2">Не найдены в Договорах:</span>
                        <span class="badge bg-secondary">{{ glpiExportResult.skip_reasons.not_in_contracts }}</span>
                      </button>
                    </h2>
                    <div id="skipNotInContracts" class="accordion-collapse collapse" data-bs-parent="#skipDetailsAccordion">
                      <div class="accordion-body p-2">
                        <div class="table-responsive" style="max-height: 300px; overflow-y: auto;">
                          <table class="table table-sm table-hover mb-0">
                            <thead class="table-light sticky-top">
                              <tr>
                                <th style="width: 40px;">№</th>
                                <th>Серийный номер</th>
                                <th>Инв. номер</th>
                                <th>Модель</th>
                                <th>Причина</th>
                              </tr>
                            </thead>
                            <tbody>
                              <tr v-for="(item, idx) in glpiExportResult.skip_details?.not_in_contracts || []" :key="idx">
                                <td>{{ idx + 1 }}</td>
                                <td><code class="small">{{ item.serial_number }}</code></td>
                                <td class="small">{{ item.inventory_number || '-' }}</td>
                                <td class="small">{{ item.equipment_model || '-' }}</td>
                                <td class="small">{{ item.reason }}</td>
                              </tr>
                            </tbody>
                          </table>
                        </div>
                      </div>
                    </div>
                  </div>

                  <!-- Не проверялись в GLPI -->
                  <div v-if="glpiExportResult.skip_reasons.no_glpi_sync > 0" class="accordion-item">
                    <h2 class="accordion-header">
                      <button
                        class="accordion-button collapsed py-2"
                        type="button"
                        data-bs-toggle="collapse"
                        data-bs-target="#skipNoGlpiSync"
                      >
                        <span class="text-muted small me-2">Не проверялись в GLPI:</span>
                        <span class="badge bg-secondary">{{ glpiExportResult.skip_reasons.no_glpi_sync }}</span>
                      </button>
                    </h2>
                    <div id="skipNoGlpiSync" class="accordion-collapse collapse" data-bs-parent="#skipDetailsAccordion">
                      <div class="accordion-body p-2">
                        <div class="table-responsive" style="max-height: 300px; overflow-y: auto;">
                          <table class="table table-sm table-hover mb-0">
                            <thead class="table-light sticky-top">
                              <tr>
                                <th style="width: 40px;">№</th>
                                <th>Серийный номер</th>
                                <th>Инв. номер</th>
                                <th>Модель</th>
                              </tr>
                            </thead>
                            <tbody>
                              <tr v-for="(item, idx) in glpiExportResult.skip_details?.no_glpi_sync || []" :key="idx">
                                <td>{{ idx + 1 }}</td>
                                <td><code class="small">{{ item.serial_number }}</code></td>
                                <td class="small">{{ item.inventory_number || '-' }}</td>
                                <td class="small">{{ item.equipment_model || '-' }}</td>
                              </tr>
                            </tbody>
                          </table>
                        </div>
                      </div>
                    </div>
                  </div>

                  <!-- Не найдены в GLPI -->
                  <div v-if="glpiExportResult.skip_reasons.glpi_not_found > 0" class="accordion-item">
                    <h2 class="accordion-header">
                      <button
                        class="accordion-button collapsed py-2"
                        type="button"
                        data-bs-toggle="collapse"
                        data-bs-target="#skipGlpiNotFound"
                      >
                        <span class="text-muted small me-2">Не найдены в GLPI:</span>
                        <span class="badge bg-warning">{{ glpiExportResult.skip_reasons.glpi_not_found }}</span>
                      </button>
                    </h2>
                    <div id="skipGlpiNotFound" class="accordion-collapse collapse" data-bs-parent="#skipDetailsAccordion">
                      <div class="accordion-body p-2">
                        <div class="table-responsive" style="max-height: 300px; overflow-y: auto;">
                          <table class="table table-sm table-hover mb-0">
                            <thead class="table-light sticky-top">
                              <tr>
                                <th style="width: 40px;">№</th>
                                <th>Серийный номер</th>
                                <th>Инв. номер</th>
                                <th>Модель</th>
                                <th>Проверено</th>
                              </tr>
                            </thead>
                            <tbody>
                              <tr v-for="(item, idx) in glpiExportResult.skip_details?.glpi_not_found || []" :key="idx">
                                <td>{{ idx + 1 }}</td>
                                <td><code class="small">{{ item.serial_number }}</code></td>
                                <td class="small">{{ item.inventory_number || '-' }}</td>
                                <td class="small">{{ item.equipment_model || '-' }}</td>
                                <td class="small">{{ item.checked_at || '-' }}</td>
                              </tr>
                            </tbody>
                          </table>
                        </div>
                      </div>
                    </div>
                  </div>

                  <!-- Несколько карточек в GLPI -->
                  <div v-if="glpiExportResult.skip_reasons.glpi_multiple > 0" class="accordion-item">
                    <h2 class="accordion-header">
                      <button
                        class="accordion-button collapsed py-2"
                        type="button"
                        data-bs-toggle="collapse"
                        data-bs-target="#skipGlpiMultiple"
                      >
                        <span class="text-muted small me-2">Несколько карточек в GLPI:</span>
                        <span class="badge bg-warning">{{ glpiExportResult.skip_reasons.glpi_multiple }}</span>
                      </button>
                    </h2>
                    <div id="skipGlpiMultiple" class="accordion-collapse collapse" data-bs-parent="#skipDetailsAccordion">
                      <div class="accordion-body p-2">
                        <div class="table-responsive" style="max-height: 300px; overflow-y: auto;">
                          <table class="table table-sm table-hover mb-0">
                            <thead class="table-light sticky-top">
                              <tr>
                                <th style="width: 40px;">№</th>
                                <th>Серийный номер</th>
                                <th>Инв. номер</th>
                                <th>Модель</th>
                                <th>GLPI IDs</th>
                                <th>Проверено</th>
                              </tr>
                            </thead>
                            <tbody>
                              <tr v-for="(item, idx) in glpiExportResult.skip_details?.glpi_multiple || []" :key="idx">
                                <td>{{ idx + 1 }}</td>
                                <td><code class="small">{{ item.serial_number }}</code></td>
                                <td class="small">{{ item.inventory_number || '-' }}</td>
                                <td class="small">{{ item.equipment_model || '-' }}</td>
                                <td class="small"><code>{{ item.glpi_ids || '-' }}</code></td>
                                <td class="small">{{ item.checked_at || '-' }}</td>
                              </tr>
                            </tbody>
                          </table>
                        </div>
                      </div>
                    </div>
                  </div>

                  <!-- Ошибка проверки в GLPI -->
                  <div v-if="glpiExportResult.skip_reasons.glpi_error > 0" class="accordion-item">
                    <h2 class="accordion-header">
                      <button
                        class="accordion-button collapsed py-2"
                        type="button"
                        data-bs-toggle="collapse"
                        data-bs-target="#skipGlpiError"
                      >
                        <span class="text-muted small me-2">Ошибка проверки в GLPI:</span>
                        <span class="badge bg-danger">{{ glpiExportResult.skip_reasons.glpi_error }}</span>
                      </button>
                    </h2>
                    <div id="skipGlpiError" class="accordion-collapse collapse" data-bs-parent="#skipDetailsAccordion">
                      <div class="accordion-body p-2">
                        <div class="table-responsive" style="max-height: 300px; overflow-y: auto;">
                          <table class="table table-sm table-hover mb-0">
                            <thead class="table-light sticky-top">
                              <tr>
                                <th style="width: 40px;">№</th>
                                <th>Серийный номер</th>
                                <th>Инв. номер</th>
                                <th>Модель</th>
                                <th>Ошибка</th>
                                <th>Проверено</th>
                              </tr>
                            </thead>
                            <tbody>
                              <tr v-for="(item, idx) in glpiExportResult.skip_details?.glpi_error || []" :key="idx">
                                <td>{{ idx + 1 }}</td>
                                <td><code class="small">{{ item.serial_number }}</code></td>
                                <td class="small">{{ item.inventory_number || '-' }}</td>
                                <td class="small">{{ item.equipment_model || '-' }}</td>
                                <td class="small text-danger">{{ item.error || '-' }}</td>
                                <td class="small">{{ item.checked_at || '-' }}</td>
                              </tr>
                            </tbody>
                          </table>
                        </div>
                      </div>
                    </div>
                  </div>

                  <!-- Некорректные GLPI ID -->
                  <div v-if="glpiExportResult.skip_reasons.invalid_glpi_ids > 0" class="accordion-item">
                    <h2 class="accordion-header">
                      <button
                        class="accordion-button collapsed py-2"
                        type="button"
                        data-bs-toggle="collapse"
                        data-bs-target="#skipInvalidGlpiIds"
                      >
                        <span class="text-muted small me-2">Некорректные GLPI ID:</span>
                        <span class="badge bg-danger">{{ glpiExportResult.skip_reasons.invalid_glpi_ids }}</span>
                      </button>
                    </h2>
                    <div id="skipInvalidGlpiIds" class="accordion-collapse collapse" data-bs-parent="#skipDetailsAccordion">
                      <div class="accordion-body p-2">
                        <div class="alert alert-warning small mb-2">
                          <i class="bi bi-info-circle"></i>
                          <strong>Что это значит:</strong> Устройство найдено в GLPI как единственное (FOUND_SINGLE), но в поле GLPI IDs либо пусто, либо несколько ID.
                          Это может быть результатом сбоя при проверке в GLPI. Рекомендуется запустить повторную проверку устройства в модуле Договоров.
                        </div>
                        <div class="table-responsive" style="max-height: 300px; overflow-y: auto;">
                          <table class="table table-sm table-hover mb-0">
                            <thead class="table-light sticky-top">
                              <tr>
                                <th style="width: 40px;">№</th>
                                <th>Серийный номер</th>
                                <th>Инв. номер</th>
                                <th>Модель</th>
                                <th>GLPI статус</th>
                                <th>GLPI IDs</th>
                                <th style="width: 70px;">Кол-во IDs</th>
                                <th>Проверено</th>
                              </tr>
                            </thead>
                            <tbody>
                              <tr v-for="(item, idx) in glpiExportResult.skip_details?.invalid_glpi_ids || []" :key="idx">
                                <td>{{ idx + 1 }}</td>
                                <td><code class="small">{{ item.serial_number }}</code></td>
                                <td class="small">{{ item.inventory_number || '-' }}</td>
                                <td class="small">{{ item.equipment_model || '-' }}</td>
                                <td><span class="badge bg-secondary small">{{ item.glpi_status }}</span></td>
                                <td class="small"><code>{{ item.glpi_ids || 'null' }}</code></td>
                                <td class="text-center">
                                  <span class="badge" :class="item.glpi_ids_count === 0 ? 'bg-danger' : 'bg-warning'">
                                    {{ item.glpi_ids_count }}
                                  </span>
                                </td>
                                <td class="small">{{ item.checked_at || '-' }}</td>
                              </tr>
                            </tbody>
                          </table>
                        </div>
                      </div>
                    </div>
                  </div>
                </div>
              </div>

              <!-- Таблица ошибок -->
              <div v-if="glpiExportResult.errors > 0 && glpiExportResult.error_details && glpiExportResult.error_details.length > 0" class="mt-3">
                <h6 class="text-danger">
                  <i class="bi bi-exclamation-triangle"></i>
                  Ошибки выгрузки ({{ glpiExportResult.error_details.length }})
                </h6>
                <div class="table-responsive" style="max-height: 300px; overflow-y: auto;">
                  <table class="table table-sm table-hover">
                    <thead class="table-light sticky-top">
                      <tr>
                        <th style="width: 50px;">№</th>
                        <th>Серийный номер</th>
                        <th>Инв. номер</th>
                        <th>GLPI ID</th>
                        <th>Ошибка</th>
                      </tr>
                    </thead>
                    <tbody>
                      <tr v-for="(error, index) in glpiExportResult.error_details" :key="index">
                        <td>{{ index + 1 }}</td>
                        <td><code class="small">{{ error.serial_number || '-' }}</code></td>
                        <td>{{ error.inventory_number || '-' }}</td>
                        <td>{{ error.glpi_id || '-' }}</td>
                        <td class="small text-danger">{{ error.error }}</td>
                      </tr>
                    </tbody>
                  </table>
                </div>
              </div>
            </div>

            <!-- Ошибка выгрузки -->
            <div v-else-if="glpiExportState === 'error'">
              <div class="alert alert-danger">
                <i class="bi bi-exclamation-triangle"></i>
                {{ glpiExportError || 'Произошла ошибка при выгрузке' }}
              </div>
            </div>
          </div>
          <div class="modal-footer">
            <button
              type="button"
              class="btn btn-secondary"
              @click="closeGlpiExportDialog"
              :disabled="glpiExportInProgress"
            >
              {{ glpiExportInProgress ? 'Подождите...' : 'Закрыть' }}
            </button>
          </div>
        </div>
      </div>
    </div>
  </div>
</template>

<script setup>
import { ref, reactive, computed, onMounted } from 'vue'
import { useUrlFilters } from '../../composables/useUrlFilters'
import { useToast } from '../../composables/useToast'
import ToastContainer from '../common/ToastContainer.vue'

const { showToast } = useToast()

const months = ref([])
const loading = ref(true)
// Каркас загрузки: показываем только если ответ дольше задержки, иначе он лишь мигнёт
const SKELETON_DELAY_MS = 200
const SKELETON_CARDS = 8
const showSkeleton = ref(false)
const permissions = ref({})

// Users modal
const showUsersDialog = ref(false)
const selectedMonth = ref(null)
const usersData = ref(null)
const usersLoading = ref(false)
const usersError = ref(null)

// Sorting for users table
const sortField = ref('changes_count') // По умолчанию сортировка по количеству изменений
const sortDirection = ref('desc') // desc или asc

// Diff modal
const showDiffDialog = ref(false)
const diffMonth = ref(null)
const diffData = ref(null)
const diffLoading = ref(false)
const diffError = ref(null)
const diffSection = ref('composition')
const diffTab = ref('added')
const diffSearch = ref('')

// GLPI Export
const showGlpiExportDialog = ref(false)
const glpiExportState = ref(null) // 'starting', 'pending', 'progress', 'success', 'error'
const glpiExportInProgress = ref(false)
const glpiExportTaskId = ref(null)
const glpiExportProgress = ref({ current: 0, total: 0, percent: 0, message: '' })
const glpiExportResult = ref({})
const glpiExportError = ref(null)
let glpiExportPollingInterval = null

// Filters для синхронизации с URL
const filters = reactive({
  q: '',
  year: ''
})

// URL filters
const { loadFiltersFromUrl, saveFiltersToUrl, clearFiltersFromUrl } = useUrlFilters(filters, () => {
  // Callback вызывается при popstate (кнопки назад/вперед)
  // Просто обновляем computed свойства через реактивность
})

// Refs для v-model (синхронизированы с filters)
const searchQuery = computed({
  get: () => filters.q,
  set: (value) => {
    filters.q = value
    saveFiltersToUrl(true) // replace для плавной работы
  }
})

const selectedYear = computed({
  get: () => filters.year,
  set: (value) => {
    filters.year = value
    saveFiltersToUrl(true) // replace для плавной работы
  }
})

// Computed properties
const availableYears = computed(() => {
  const years = [...new Set(months.value.map(m => m.year))]
  return years.sort((a, b) => b - a)
})

const filteredMonths = computed(() => {
  let result = months.value

  // Filter by year
  if (filters.year) {
    result = result.filter(m => m.year.toString() === filters.year.toString())
  }

  // Filter by search query
  if (filters.q.trim()) {
    const query = filters.q.trim().toLowerCase()
    result = result.filter(m => {
      const searchText = `${m.month_name} ${m.year}`.toLowerCase()
      return searchText.includes(query)
    })
  }

  return result
})

const visibleCount = computed(() => filteredMonths.value.length)

// Sorted users list
const sortedUsers = computed(() => {
  if (!usersData.value || !usersData.value.users) {
    return []
  }

  const users = [...usersData.value.users]

  users.sort((a, b) => {
    let aVal = a[sortField.value]
    let bVal = b[sortField.value]

    // Для строковых полей (ФИО) делаем case-insensitive сортировку
    if (typeof aVal === 'string') {
      aVal = aVal.toLowerCase()
      bVal = bVal.toLowerCase()
    }

    let comparison = 0
    if (aVal > bVal) {
      comparison = 1
    } else if (aVal < bVal) {
      comparison = -1
    }

    return sortDirection.value === 'asc' ? comparison : -comparison
  })

  return users
})

// Fetch months data
async function fetchMonths() {
  loading.value = true
  const skeletonTimer = setTimeout(() => {
    showSkeleton.value = true
  }, SKELETON_DELAY_MS)
  try {
    const response = await fetch('/monthly-report/api/months/')
    const data = await response.json()

    if (data.ok) {
      months.value = data.months
      permissions.value = data.permissions || {}
    }
  } catch (error) {
    console.error('Error loading months:', error)
  } finally {
    clearTimeout(skeletonTimer)
    showSkeleton.value = false
    loading.value = false
  }
}

// Toggle month published status
async function togglePublished(month) {
  const newStatus = !month.is_published
  const action = newStatus ? 'опубликовать' : 'скрыть'

  if (!confirm(`Вы уверены, что хотите ${action} месяц ${month.month_name} ${month.year}?`)) {
    return
  }

  try {
    const response = await fetch('/monthly-report/api/toggle-month-published/', {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'X-CSRFToken': getCookie('csrftoken')
      },
      body: JSON.stringify({
        year: month.year,
        month: month.month_number,
        is_published: newStatus
      })
    })

    const data = await response.json()

    if (data.success) {
      // Обновляем статус месяца в списке
      month.is_published = newStatus

      showToast(
        'Успешно',
        data.message || `Месяц ${newStatus ? 'опубликован' : 'скрыт'}`,
        'success'
      )
    } else {
      showToast(
        'Ошибка',
        data.error || 'Не удалось изменить статус публикации',
        'error'
      )
    }
  } catch (error) {
    console.error('Error toggling month published status:', error)
    showToast(
      'Ошибка',
      'Не удалось изменить статус публикации',
      'error'
    )
  }
}

// Delete month and all related data
async function deleteMonth(month) {
  const confirmMessage = `⚠️ ВНИМАНИЕ! Это действие необратимо!\n\n` +
    `Будут удалены:\n` +
    `• Все записи месяца (${month.count} шт.)\n` +
    `• История изменений\n` +
    `• Настройки месяца\n\n` +
    `Вы уверены, что хотите удалить ${month.month_name} ${month.year}?`

  if (!confirm(confirmMessage)) {
    return
  }

  // Двойное подтверждение для критичной операции
  const doubleConfirm = prompt(
    `Для подтверждения удаления введите название месяца и год: "${month.month_name} ${month.year}"`
  )

  if (doubleConfirm !== `${month.month_name} ${month.year}`) {
    showToast(
      'Отменено',
      'Удаление отменено. Введённый текст не совпадает.',
      'warning'
    )
    return
  }

  try {
    const response = await fetch('/monthly-report/api/delete-month/', {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'X-CSRFToken': getCookie('csrftoken')
      },
      body: JSON.stringify({
        year: month.year,
        month: month.month_number
      })
    })

    const data = await response.json()

    if (data.success) {
      // Удаляем месяц из списка
      const index = months.value.findIndex(
        m => m.year === month.year && m.month_number === month.month_number
      )
      if (index !== -1) {
        months.value.splice(index, 1)
      }

      showToast(
        'Успешно',
        `${data.message}\nУдалено записей: ${data.deleted_records}`,
        'success'
      )
    } else {
      showToast(
        'Ошибка',
        data.error || 'Не удалось удалить месяц',
        'error'
      )
    }
  } catch (error) {
    console.error('Error deleting month:', error)
    showToast(
      'Ошибка',
      'Не удалось удалить месяц',
      'error'
    )
  }
}

// Определяет класс цвета для текста процента заполненности
function getCompletionClass(percentage) {
  if (percentage >= 90) return 'text-success'
  if (percentage >= 70) return 'text-warning'
  return 'text-danger'
}

// Определяет класс цвета для прогресс-бара
function getCompletionBarClass(percentage) {
  if (percentage >= 90) return 'bg-success'
  if (percentage >= 70) return 'bg-warning'
  return 'bg-danger'
}

// Склонение слова "пользователь"
function getUsersLabel(count) {
  const lastDigit = count % 10
  const lastTwoDigits = count % 100

  if (lastTwoDigits >= 11 && lastTwoDigits <= 19) {
    return 'пользователей'
  }

  if (lastDigit === 1) {
    return 'пользователь'
  }

  if (lastDigit >= 2 && lastDigit <= 4) {
    return 'пользователя'
  }

  return 'пользователей'
}

// Форматирование даты ISO в читаемый вид
function formatDate(isoString) {
  if (!isoString) return '—'
  const d = new Date(isoString)
  return d.toLocaleDateString('ru-RU', { day: '2-digit', month: '2-digit', year: 'numeric', hour: '2-digit', minute: '2-digit' })
}

// Get CSRF token from cookie
function getCookie(name) {
  const value = `; ${document.cookie}`
  const parts = value.split(`; ${name}=`)
  if (parts.length === 2) return parts.pop().split(';').shift()
  return ''
}

// Показать модальное окно с пользователями
async function showUsersModal(month) {
  selectedMonth.value = month
  showUsersDialog.value = true
  usersLoading.value = true
  usersError.value = null
  usersData.value = null

  try {
    const response = await fetch(
      `/monthly-report/api/month-users-stats/${month.year}/${month.month_number}/`
    )
    const data = await response.json()

    if (data.ok) {
      usersData.value = data
    } else {
      usersError.value = data.error || 'Не удалось загрузить данные пользователей'
    }
  } catch (error) {
    console.error('Error loading users stats:', error)
    usersError.value = 'Ошибка загрузки данных пользователей'
  } finally {
    usersLoading.value = false
  }
}

// Закрыть модальное окно
function closeUsersModal() {
  showUsersDialog.value = false
  selectedMonth.value = null
  usersData.value = null
  usersError.value = null
  // Сброс сортировки
  sortField.value = 'changes_count'
  sortDirection.value = 'desc'
}

// Изменить сортировку
function changeSorting(field) {
  if (sortField.value === field) {
    // Если кликнули по той же колонке, меняем направление
    sortDirection.value = sortDirection.value === 'asc' ? 'desc' : 'asc'
  } else {
    // Если новая колонка, устанавливаем desc по умолчанию для числовых, asc для ФИО
    sortField.value = field
    sortDirection.value = field === 'full_name' ? 'asc' : 'desc'
  }
}

// Получить иконку для заголовка таблицы
function getSortIcon(field) {
  if (sortField.value !== field) {
    return 'bi-arrow-down-up' // Нейтральная иконка
  }
  return sortDirection.value === 'asc' ? 'bi-arrow-up' : 'bi-arrow-down'
}

// Получить ссылку для перехода к изменениям пользователя
function getUserChangesLink(fullName, changeType) {
  if (!selectedMonth.value) return '#'

  const baseUrl = `/monthly-report/month-changes/${selectedMonth.value.year}/${selectedMonth.value.month_number}/`
  const params = new URLSearchParams()

  if (fullName) {
    params.append('filter_user', fullName)
  }

  if (changeType !== 'all') {
    params.append('filter_change_type', changeType)
  }

  return `${baseUrl}?${params.toString()}`
}

// Filtered diff lists
const filteredDiffAdded = computed(() => filterDiffList(diffData.value?.added))
const filteredDiffRemoved = computed(() => filterDiffList(diffData.value?.removed))

function filterDiffList(list) {
  if (!list) return []
  if (!diffSearch.value.trim()) return list
  const q = diffSearch.value.trim().toLowerCase()
  return list.filter(item =>
    `${item.inventory_number} ${item.serial_number} ${item.equipment_model} ${item.organization} ${item.city || ''} ${item.address || ''} ${item.device_ip || ''} ${item.prev_device_ip || ''} ${item.reason || ''}`.toLowerCase().includes(q)
  )
}

const filteredDiffIpGained = computed(() => filterDiffList(diffData.value?.ip_gained))
const filteredDiffIpLost = computed(() => filterDiffList(diffData.value?.ip_lost))
const filteredDiffAutofillGained = computed(() => filterDiffList(diffData.value?.autofill_gained))
const filteredDiffAutofillLost = computed(() => filterDiffList(diffData.value?.autofill_lost))

// Показать модальное окно с diff
async function showDiffModal(month, section = 'composition') {
  diffMonth.value = month
  showDiffDialog.value = true
  diffLoading.value = true
  diffError.value = null
  diffData.value = null
  diffSection.value = section
  diffSearch.value = ''

  // Устанавливаем вкладку по умолчанию в зависимости от секции
  if (section === 'composition') diffTab.value = 'added'
  else if (section === 'potential') diffTab.value = 'ip_lost'
  else if (section === 'autofill') diffTab.value = 'autofill_lost'

  try {
    const response = await fetch(
      `/monthly-report/api/month-diff/${month.year}/${month.month_number}/`
    )
    const data = await response.json()

    if (data.ok) {
      diffData.value = data
      // Если запрошена секция метрик, но данных нет (нет прав) — fallback на состав
      if ((section === 'potential' && data.ip_gained === undefined) ||
          (section === 'autofill' && data.autofill_gained === undefined)) {
        diffSection.value = 'composition'
        diffTab.value = 'added'
      }
      // Автоматически выбираем вкладку с данными
      if (diffSection.value === 'composition' && data.added.length === 0 && data.removed.length > 0) {
        diffTab.value = 'removed'
      } else if (diffSection.value === 'potential' && data.ip_lost?.length === 0 && data.ip_gained?.length > 0) {
        diffTab.value = 'ip_gained'
      } else if (diffSection.value === 'autofill' && data.autofill_lost?.length === 0 && data.autofill_gained?.length > 0) {
        diffTab.value = 'autofill_gained'
      }
    } else {
      diffError.value = data.error || 'Не удалось загрузить данные'
    }
  } catch (error) {
    console.error('Error loading month diff:', error)
    diffError.value = 'Ошибка загрузки данных'
  } finally {
    diffLoading.value = false
  }
}

function closeDiffModal() {
  showDiffDialog.value = false
  diffMonth.value = null
  diffData.value = null
  diffError.value = null
  diffSearch.value = ''
  diffSection.value = 'composition'
}

// GLPI Export Functions
async function startGlpiExport() {
  showGlpiExportDialog.value = true
  glpiExportState.value = 'starting'
  glpiExportInProgress.value = true
  glpiExportError.value = null
  glpiExportResult.value = {}

  try {
    const response = await fetch('/monthly-report/api/glpi-export/start/', {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'X-CSRFToken': getCookie('csrftoken')
      }
    })

    const data = await response.json()

    if (data.ok) {
      glpiExportTaskId.value = data.task_id
      glpiExportState.value = 'pending'

      // Начинаем опрашивать статус задачи
      pollGlpiExportStatus()
    } else {
      glpiExportState.value = 'error'
      glpiExportError.value = data.error || 'Не удалось запустить выгрузку'
      glpiExportInProgress.value = false
    }
  } catch (error) {
    console.error('Error starting GLPI export:', error)
    glpiExportState.value = 'error'
    glpiExportError.value = 'Ошибка запуска выгрузки'
    glpiExportInProgress.value = false
  }
}

async function pollGlpiExportStatus() {
  // Очищаем предыдущий интервал если был
  if (glpiExportPollingInterval) {
    clearInterval(glpiExportPollingInterval)
    glpiExportPollingInterval = null
  }

  // Рекурсивная функция для опроса статуса
  const checkStatus = async () => {
    try {
      const response = await fetch(
        `/monthly-report/api/glpi-export/status/${glpiExportTaskId.value}/`
      )
      const data = await response.json()

      if (data.state === 'PENDING') {
        glpiExportState.value = 'pending'
        glpiExportProgress.value = {
          current: data.current || 0,
          total: data.total || 1,
          percent: data.percent || 0,
          message: data.message || 'Ожидание...'
        }
        // Запланировать следующий запрос через 2 секунды
        glpiExportPollingInterval = setTimeout(checkStatus, 2000)
      } else if (data.state === 'PROGRESS') {
        glpiExportState.value = 'progress'
        glpiExportProgress.value = {
          current: data.current || 0,
          total: data.total || 1,
          percent: data.percent || 0,
          message: data.message || 'Выполнение...'
        }
        // Запланировать следующий запрос через 1 секунду (быстрее для отзывчивости)
        glpiExportPollingInterval = setTimeout(checkStatus, 1000)
      } else if (data.state === 'SUCCESS') {
        glpiExportState.value = 'success'
        glpiExportResult.value = data.result || {}
        glpiExportInProgress.value = false
        glpiExportPollingInterval = null

        // Показываем toast уведомление
        if (glpiExportResult.value.errors === 0) {
          showToast(
            'Успешно',
            `Выгружено ${glpiExportResult.value.exported} устройств в GLPI`,
            'success'
          )
        } else {
          showToast(
            'Выполнено с ошибками',
            `Выгружено ${glpiExportResult.value.exported} из ${glpiExportResult.value.total}. Ошибок: ${glpiExportResult.value.errors}`,
            'warning'
          )
        }
      } else if (data.state === 'FAILURE') {
        glpiExportState.value = 'error'
        glpiExportError.value = data.error || 'Ошибка выполнения задачи'
        glpiExportInProgress.value = false
        glpiExportPollingInterval = null

        showToast(
          'Ошибка',
          glpiExportError.value,
          'error'
        )
      }
    } catch (error) {
      console.error('Error polling GLPI export status:', error)
      glpiExportState.value = 'error'
      glpiExportError.value = 'Ошибка получения статуса выгрузки'
      glpiExportInProgress.value = false
      glpiExportPollingInterval = null
    }
  }

  // Запустить первую проверку
  await checkStatus()
}

function closeGlpiExportDialog() {
  if (glpiExportInProgress.value) {
    const confirmClose = confirm(
      'Выгрузка еще не завершена. Вы уверены, что хотите закрыть окно?\n\nЗадача продолжит выполняться в фоне.'
    )
    if (!confirmClose) {
      return
    }
  }

  showGlpiExportDialog.value = false

  // Очищаем интервал/таймаут опроса
  if (glpiExportPollingInterval) {
    clearTimeout(glpiExportPollingInterval)
    glpiExportPollingInterval = null
  }

  // Сброс состояния
  setTimeout(() => {
    glpiExportState.value = null
    glpiExportInProgress.value = false
    glpiExportTaskId.value = null
    glpiExportProgress.value = { current: 0, total: 0, percent: 0, message: '' }
    glpiExportResult.value = {}
    glpiExportError.value = null
  }, 300)
}

onMounted(() => {
  // Загружаем фильтры из URL
  loadFiltersFromUrl()
  fetchMonths()
})
</script>

<style scoped>
.month-toolbar {
  gap: 0.5rem;
}

.month-card {
  transition: transform 0.12s ease, box-shadow 0.12s ease;
  border-radius: 1rem;
  position: relative;
}

.month-card:hover {
  transform: translateY(-2px);
  box-shadow: 0 0.25rem 1rem rgba(0, 0, 0, 0.08);
}

.month-card .bi {
  opacity: 0.7;
}

.month-badge {
  font-weight: 600;
}

/* Каркас загрузки: без «подпрыгивания» при наведении, полоса - как progress в карточке */
.month-card-skeleton:hover {
  transform: none;
  box-shadow: 0 0.125rem 0.25rem rgba(0, 0, 0, 0.075);
}

.month-card-skeleton .skeleton-progress {
  height: 5px;
  min-height: 5px;
  border-radius: 0.25rem;
}

.month-card-skeleton .skeleton-btn {
  width: 32px;
  height: 30px;
  border-radius: 0.375rem;
}

/* Название месяца черное */
.month-card .fw-semibold {
  color: #212529;
}

/* Контейнер для маленьких кнопок внизу справа */
.card-buttons {
  position: absolute;
  bottom: 0.75rem;
  right: 0.75rem;
  z-index: 10;
  display: flex;
  gap: 0.25rem;
}

.card-buttons .btn {
  padding: 0.25rem 0.5rem;
  font-size: 0.875rem;
  background-color: white;
  transition: all 0.15s ease;
}

.card-buttons .btn:hover {
  transform: scale(1.1);
}

/* Кнопка публикации */
.publish-toggle-btn.btn-outline-success {
  border-color: #198754;
  color: #198754;
}

.publish-toggle-btn.btn-outline-success:hover {
  background-color: #198754;
  border-color: #198754;
  color: white;
}

.publish-toggle-btn.btn-outline-warning {
  border-color: #ffc107;
  color: #ffc107;
}

.publish-toggle-btn.btn-outline-warning:hover {
  background-color: #ffc107;
  border-color: #ffc107;
  color: #000;
}

/* Кнопка удаления */
.delete-btn {
  border-color: #dc3545;
  color: #dc3545;
}

.delete-btn:hover {
  background-color: #dc3545;
  border-color: #dc3545;
  color: white;
}

/* Кнопка экспорта */
.export-btn {
  border-color: #6c757d;
  color: #6c757d;
}

.export-btn:hover {
  background-color: #6c757d;
  border-color: #6c757d;
  color: white;
}

/* Кликабельный элемент для количества пользователей */
.users-count-link.clickable {
  cursor: pointer;
  color: #0d6efd;
  transition: color 0.15s ease;
}

.users-count-link.clickable:hover {
  color: #0a58ca;
  text-decoration: underline;
}

.users-count-link:not(.clickable) {
  color: #6c757d;
}

/* Сортируемые заголовки таблицы */
.sortable-header {
  user-select: none;
  transition: background-color 0.15s ease;
}

.sortable-header:hover {
  background-color: rgba(0, 0, 0, 0.05);
}

.sortable-header span {
  display: inline-block;
}

.sortable-header i.bi {
  display: inline-block;
  font-size: 0.85rem;
  opacity: 0.6;
  margin-left: 0.35rem;
  vertical-align: middle;
}

.sortable-header:hover i.bi {
  opacity: 1;
}

/* Кликабельные бейджи с числами изменений */
.change-badge {
  cursor: pointer;
  transition: all 0.15s ease;
  display: inline-block;
}

.change-badge:hover {
  transform: scale(1.1);
  filter: brightness(0.95);
  box-shadow: 0 2px 4px rgba(0, 0, 0, 0.1);
}

/* Diff link */
.diff-link.clickable {
  cursor: pointer;
  color: #6c757d;
  transition: color 0.15s ease;
}

.diff-link.clickable:hover {
  color: #0d6efd;
}


</style>

<style>
/* Тёмная тема: улучшение читаемости таблиц при hover */
[data-bs-theme="dark"] .table-hover tbody tr:hover,
[data-bs-theme="dark"] .table-hover tbody tr.table-success:hover {
  color: #f0f0f0;
  --bs-table-hover-bg: rgba(255, 255, 255, 0.12);
}

[data-bs-theme="dark"] .table-hover tbody tr.table-success {
  --bs-table-bg: rgba(25, 135, 84, 0.25);
  color: #c8e6c9;
}
</style>
