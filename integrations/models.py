from django.conf import settings
from django.contrib.auth.models import User
from django.db import models
from django.db.models import Q
from django.utils import timezone


class GLPISync(models.Model):
    """
    Лог синхронизации с GLPI.
    Хранит результаты проверки принтеров в GLPI.
    """

    STATUS_CHOICES = [
        ("NOT_FOUND", "Не найден в GLPI"),
        ("FOUND_SINGLE", "Найден (1 карточка)"),
        ("FOUND_MULTIPLE", "Найдено несколько карточек"),
        ("ERROR", "Ошибка при проверке"),
    ]

    # Связь с устройством из contracts
    contract_device = models.ForeignKey(
        "contracts.ContractDevice", on_delete=models.CASCADE, related_name="glpi_syncs", verbose_name="Устройство"
    )

    # Результат проверки
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, verbose_name="Статус")

    # Серийный номер который искали
    searched_serial = models.CharField(max_length=255, verbose_name="Искомый серийник")

    # Найденные ID карточек в GLPI (JSON array)
    glpi_ids = models.JSONField(
        default=list, blank=True, verbose_name="ID в GLPI", help_text="Список ID найденных карточек в GLPI"
    )

    # Данные из GLPI (JSON)
    glpi_data = models.JSONField(
        default=dict, blank=True, verbose_name="Данные из GLPI", help_text="Полные данные из GLPI API"
    )

    # Состояние устройства в GLPI (states_id)
    glpi_state_id = models.IntegerField(
        null=True,
        blank=True,
        verbose_name="ID состояния в GLPI",
        help_text="ID состояния устройства (например: в работе, сломан, в ремонте)",
    )

    glpi_state_name = models.CharField(
        max_length=255,
        blank=True,
        default="",
        verbose_name="Состояние в GLPI",
        help_text="Название состояния устройства в GLPI",
    )

    # Сообщение об ошибке (если есть)
    error_message = models.TextField(blank=True, null=True, verbose_name="Сообщение об ошибке")

    # Метаданные
    checked_at = models.DateTimeField(
        default=timezone.now,  # Используем default вместо auto_now_add для возможности обновления
        verbose_name="Время проверки",
    )

    checked_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, verbose_name="Проверил")

    class Meta:
        verbose_name = "Синхронизация с GLPI"
        verbose_name_plural = "Синхронизации с GLPI"
        ordering = ["-checked_at"]
        indexes = [
            models.Index(fields=["contract_device", "-checked_at"]),
            # сортировка списка (Meta.ordering) — без него админка сортирует всю таблицу
            models.Index(fields=["-checked_at"], name="glpisync_checked_at_desc"),
            models.Index(fields=["status"]),
            models.Index(fields=["searched_serial"]),
        ]

    def __str__(self):
        return f"{self.contract_device} - {self.get_status_display()} ({self.checked_at.strftime('%Y-%m-%d %H:%M')})"

    @property
    def is_synced(self):
        """Успешно синхронизировано (найдена ровно 1 карточка)"""
        return self.status == "FOUND_SINGLE"

    @property
    def has_conflict(self):
        """Найдено несколько карточек"""
        return self.status == "FOUND_MULTIPLE"

    @property
    def glpi_count(self):
        """Количество найденных карточек"""
        return len(self.glpi_ids) if self.glpi_ids else 0


class IntegrationLog(models.Model):
    """
    Общий лог для всех интеграций.
    Полезен для отладки и мониторинга.
    """

    SYSTEM_CHOICES = [
        ("GLPI", "GLPI"),
        ("OTHER", "Другая система"),
    ]

    LEVEL_CHOICES = [
        ("DEBUG", "Отладка"),
        ("INFO", "Информация"),
        ("WARNING", "Предупреждение"),
        ("ERROR", "Ошибка"),
    ]

    system = models.CharField(max_length=50, choices=SYSTEM_CHOICES, verbose_name="Система")

    level = models.CharField(max_length=20, choices=LEVEL_CHOICES, default="INFO", verbose_name="Уровень")

    message = models.TextField(verbose_name="Сообщение")

    details = models.JSONField(
        default=dict, blank=True, verbose_name="Детали", help_text="Дополнительная информация в формате JSON"
    )

    created_at = models.DateTimeField(auto_now_add=True, verbose_name="Время")

    user = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, verbose_name="Пользователь")

    class Meta:
        verbose_name = "Лог интеграции"
        verbose_name_plural = "Логи интеграций"
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["system", "-created_at"]),
            models.Index(fields=["level"]),
        ]

    def __str__(self):
        return f"[{self.system}] {self.level}: {self.message[:50]}"


class GLPICrossCheck(models.Model):
    """
    Результаты кросс-проверки офлайн/неопрашиваемых устройств с GLPI.
    Хранит информацию о том, какие устройства GLPI опрашивает, а наша система — нет.
    """

    CATEGORY_CHOICES = [
        ("OFFLINE", "Офлайн принтер"),
        ("UNPOLLED", "Не опрашивается"),
    ]

    STATUS_CHOICES = [
        ("GLPI_ACTIVE", "Активен в GLPI"),
        ("GLPI_STALE", "Устаревшие данные в GLPI"),
        ("NOT_FOUND", "Не найден в GLPI"),
        ("NO_SERIAL", "Нет серийного номера"),
        ("ERROR", "Ошибка проверки"),
    ]

    # Одно из двух будет заполнено, в зависимости от категории
    printer = models.ForeignKey(
        "inventory.Printer",
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="glpi_cross_checks",
        verbose_name="Принтер",
    )
    contract_device = models.ForeignKey(
        "contracts.ContractDevice",
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="glpi_cross_checks",
        verbose_name="Устройство в договоре",
    )

    category = models.CharField(max_length=10, choices=CATEGORY_CHOICES, verbose_name="Категория")
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, verbose_name="Статус")

    # Наши данные (снимок)
    serial_number = models.CharField(max_length=255, blank=True, verbose_name="Серийный номер")
    ip_address = models.GenericIPAddressField(null=True, blank=True, verbose_name="IP-адрес")
    organization_name = models.CharField(max_length=255, blank=True, verbose_name="Организация")

    # Данные из GLPI
    glpi_printer_id = models.IntegerField(null=True, blank=True, verbose_name="ID принтера в GLPI")
    glpi_name = models.CharField(max_length=255, blank=True, verbose_name="Имя в GLPI")
    glpi_last_pages_counter = models.IntegerField(null=True, blank=True, verbose_name="Счётчик страниц в GLPI")
    glpi_date_mod = models.DateTimeField(null=True, blank=True, verbose_name="Дата обновления в GLPI")
    glpi_state_name = models.CharField(max_length=255, blank=True, default="", verbose_name="Состояние в GLPI")

    # Метаданные
    checked_at = models.DateTimeField(default=timezone.now, verbose_name="Время проверки")
    batch_id = models.CharField(max_length=50, blank=True, db_index=True, verbose_name="ID пакета проверки")

    class Meta:
        verbose_name = "Кросс-проверка GLPI"
        verbose_name_plural = "Кросс-проверки GLPI"
        ordering = ["-checked_at"]
        indexes = [
            models.Index(fields=["batch_id"]),
            models.Index(fields=["category", "status"]),
        ]

    def __str__(self):
        return f"{self.serial_number} - {self.get_status_display()} ({self.get_category_display()})"


class OkdeskInstance(models.Model):
    """
    Подключение к инстансу Okdesk конкретного подрядчика.

    Каждый подрядчик использует свой сайт Okdesk (abikom.okdesk.ru,
    tonex.okdesk.ru, …) — это независимые системы: номера заявок,
    комментариев и токены в них не связаны между собой.
    """

    service_provider = models.OneToOneField(
        "contracts.ServiceProvider",
        on_delete=models.PROTECT,
        related_name="okdesk_instance",
        verbose_name="Подрядчик",
    )
    api_url = models.URLField(
        verbose_name="API URL",
        help_text="Например: https://abikom.okdesk.ru/api/v1",
    )
    encrypted_token = models.TextField(
        blank=True,
        default="",
        verbose_name="Зашифрованный системный API-токен",
        help_text="Используется фоновой синхронизацией заявок и комментариев",
    )
    encrypted_staff_token = models.TextField(
        blank=True,
        default="",
        verbose_name="Зашифрованный API-токен сотрудника",
        help_text=(
            "Токен учётки сотрудника подрядчика — только для чтения справочника "
            "оборудования (/equipments): клиентский токен туда не пускает, "
            "а сотруднический не видит заявки клиента. Пусто — используется системный."
        ),
    )
    verify_ssl = models.BooleanField(default=True, verbose_name="Проверять SSL-сертификат")
    is_active = models.BooleanField(default=True, db_index=True, verbose_name="Активен")
    issue_custom_params = models.JSONField(
        default=dict,
        blank=True,
        verbose_name="Доп. атрибуты заявки (custom_parameters)",
        help_text=(
            "JSON: код атрибута Okdesk → шаблон значения. Коды — GET /issues/parameters/list. "
            "Плейсхолдеры: {serial} {manufacturer} {model} {org} {city} {address} {room} "
            "{service_type} {cartridge} {comment} {phone} {fio}. "
            'Пример: {"serialnumber": "{serial}", "model": "{manufacturer} {model}"}'
        ),
    )

    class Meta:
        verbose_name = "Инстанс Okdesk"
        verbose_name_plural = "Инстансы Okdesk"
        ordering = ["service_provider__name"]

    def set_token(self, plaintext_token: str):
        from access.crypto import encrypt_token

        self.encrypted_token = encrypt_token(plaintext_token)

    def get_token(self) -> str:
        from access.crypto import decrypt_token

        return decrypt_token(self.encrypted_token) if self.encrypted_token else ""

    def set_staff_token(self, plaintext_token: str):
        from access.crypto import encrypt_token

        self.encrypted_staff_token = encrypt_token(plaintext_token)

    def get_staff_token(self) -> str:
        from access.crypto import decrypt_token

        return decrypt_token(self.encrypted_staff_token) if self.encrypted_staff_token else self.get_token()

    @property
    def provider_name(self) -> str:
        return self.service_provider.name

    def __str__(self):
        return f"{self.service_provider.name} ({self.api_url})"


class OkdeskIssue(models.Model):
    """
    Заявка из Okdesk, привязанная к серийным номерам устройств.
    """

    SOURCE_IMPORT = "import"
    SOURCE_CREATED = "created"
    SOURCE_SYNC = "sync"
    SOURCE_CHOICES = [
        (SOURCE_IMPORT, "Импорт из SQLite"),
        (SOURCE_CREATED, "Создана через сайт"),
        (SOURCE_SYNC, "Синхронизация API"),
    ]

    instance = models.ForeignKey(
        OkdeskInstance,
        on_delete=models.PROTECT,
        related_name="issues",
        verbose_name="Инстанс Okdesk",
    )
    issue_id = models.IntegerField(verbose_name="ID заявки в Okdesk")
    title = models.CharField(max_length=500, verbose_name="Заголовок")

    contract_device = models.ForeignKey(
        "contracts.ContractDevice",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="okdesk_issues",
        verbose_name="Устройство в договоре",
        help_text="Конкретное устройство, к которому привязана эта строка заявки. "
        "Если у заявки несколько серийников — создаётся по строке на каждое найденное устройство.",
    )

    created_at = models.DateTimeField(null=True, blank=True, verbose_name="Дата создания")
    completed_at = models.DateTimeField(null=True, blank=True, verbose_name="Дата завершения")

    status_name = models.CharField(max_length=100, blank=True, default="", verbose_name="Статус")
    priority_name = models.CharField(max_length=100, blank=True, default="", verbose_name="Приоритет")
    author_name = models.CharField(max_length=255, blank=True, default="", verbose_name="Автор заявки")
    assignee_name = models.CharField(max_length=255, blank=True, default="", verbose_name="Исполнитель")
    company_name = models.CharField(max_length=255, blank=True, default="", verbose_name="Компания")

    serial_numbers = models.TextField(
        blank=True,
        default="",
        verbose_name="Серийные номера",
        help_text="Через запятую, как в исходной БД Okdesk",
    )

    deadline_at = models.DateTimeField(null=True, blank=True, verbose_name="Дедлайн")
    is_overdue = models.BooleanField(default=False, verbose_name="Просрочена")

    source = models.CharField(
        max_length=10,
        choices=SOURCE_CHOICES,
        default=SOURCE_IMPORT,
        verbose_name="Источник",
    )
    synced_at = models.DateTimeField(null=True, blank=True, verbose_name="Последняя синхронизация")
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        verbose_name="Создал",
    )

    class Meta:
        verbose_name = "Заявка Okdesk"
        verbose_name_plural = "Заявки Okdesk"
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["-created_at"]),
            models.Index(fields=["status_name"]),
            models.Index(fields=["source"]),
            models.Index(fields=["instance", "issue_id"]),
            models.Index(fields=["contract_device"]),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["instance", "issue_id", "contract_device"],
                name="uniq_okdeskissue_issue_device",
            ),
            models.UniqueConstraint(
                fields=["instance", "issue_id"],
                condition=Q(contract_device__isnull=True),
                name="uniq_okdeskissue_issue_orphan",
            ),
        ]
        permissions = [
            ("view_okdesk_issues", "Просмотр заявок Okdesk"),
            ("create_okdesk_issue", "Создание заявок в Okdesk"),
            ("manage_okdesk_token", "Управление токеном Okdesk"),
            ("post_okdesk_comment", "Отправка комментариев в Okdesk"),
        ]

    def __str__(self):
        return f"#{self.issue_id} — {self.title[:80]}"


class OkdeskComment(models.Model):
    """
    Комментарий к заявке Okdesk. Привязан по issue_id (а не FK на OkdeskIssue),
    потому что одна заявка в Okdesk может быть представлена несколькими строками
    OkdeskIssue (по одной на ContractDevice).
    """

    instance = models.ForeignKey(
        OkdeskInstance,
        on_delete=models.PROTECT,
        related_name="comments",
        verbose_name="Инстанс Okdesk",
    )
    comment_id = models.IntegerField(
        db_index=True,
        verbose_name="ID комментария в Okdesk",
    )
    issue_id = models.IntegerField(
        db_index=True,
        verbose_name="ID заявки в Okdesk",
        help_text="Совпадает с OkdeskIssue.issue_id (без FK — одна заявка может иметь несколько строк)",
    )
    author_name = models.CharField(
        max_length=255,
        blank=True,
        default="",
        verbose_name="Автор",
    )
    content = models.TextField(blank=True, default="", verbose_name="Содержимое")
    is_public = models.BooleanField(default=True, verbose_name="Публичный")
    created_at = models.DateTimeField(null=True, blank=True, verbose_name="Дата создания")
    synced_at = models.DateTimeField(null=True, blank=True, verbose_name="Последняя синхронизация")

    class Meta:
        verbose_name = "Комментарий Okdesk"
        verbose_name_plural = "Комментарии Okdesk"
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["instance", "issue_id", "-created_at"]),
            models.Index(fields=["-created_at"]),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["instance", "comment_id"],
                name="uniq_okdeskcomment_instance_comment",
            ),
        ]

    def __str__(self):
        preview = (self.content or "").strip().replace("\n", " ")
        return f"#{self.comment_id} к заявке #{self.issue_id}: {preview[:60]}"


class OkdeskEquipment(models.Model):
    """
    Локальная копия справочника оборудования Okdesk (GET /equipments/list).

    Обновляется ежедневной задачей sync_okdesk_equipment. Используется для
    привязки создаваемых заявок к позиции справочника подрядчика
    (issue.equipment_ids) по серийному номеру.
    """

    instance = models.ForeignKey(
        OkdeskInstance,
        on_delete=models.CASCADE,
        related_name="equipments",
        verbose_name="Инстанс Okdesk",
    )
    equipment_id = models.IntegerField(verbose_name="ID оборудования в Okdesk")
    serial_number = models.CharField(
        max_length=255,
        blank=True,
        default="",
        db_index=True,
        verbose_name="Серийный номер",
    )
    inventory_number = models.CharField(max_length=255, blank=True, default="", verbose_name="Инвентарный номер")
    company_name = models.CharField(max_length=255, blank=True, default="", verbose_name="Компания")
    maintenance_entity_name = models.CharField(max_length=255, blank=True, default="", verbose_name="Площадка")
    kind_name = models.CharField(max_length=255, blank=True, default="", verbose_name="Тип оборудования")
    manufacturer_name = models.CharField(max_length=255, blank=True, default="", verbose_name="Производитель")
    model_name = models.CharField(max_length=255, blank=True, default="", verbose_name="Модель")
    address = models.CharField(max_length=500, blank=True, default="", verbose_name="Адрес")
    raw_data = models.JSONField(default=dict, blank=True, verbose_name="Сырой ответ API")
    synced_at = models.DateTimeField(verbose_name="Последняя синхронизация")

    class Meta:
        verbose_name = "Оборудование Okdesk"
        verbose_name_plural = "Оборудование Okdesk"
        ordering = ["company_name", "model_name"]
        constraints = [
            models.UniqueConstraint(
                fields=["instance", "equipment_id"],
                name="uniq_okdeskequipment_instance_equipment",
            ),
        ]
        indexes = [
            models.Index(fields=["instance", "serial_number"]),
        ]

    def __str__(self):
        return f"{self.model_name or 'оборудование'} s/n {self.serial_number} ({self.instance.provider_name})"


class OkdeskContactLink(models.Model):
    """
    Контакт пользователя в Okdesk подрядчика.

    Подставляется контактным лицом (contact_id) в заявки, которые создаёт ключ
    сотрудника. Находится автоматически по email/ФИО при первой заявке;
    при несовпадении можно вписать вручную в админке.
    """

    instance = models.ForeignKey(
        OkdeskInstance,
        on_delete=models.CASCADE,
        related_name="contact_links",
        verbose_name="Инстанс Okdesk",
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="okdesk_contact_links",
        verbose_name="Пользователь",
    )
    contact_id = models.PositiveIntegerField(verbose_name="ID контакта в Okdesk")
    updated_at = models.DateTimeField(auto_now=True, verbose_name="Обновлено")

    class Meta:
        verbose_name = "Контакт Okdesk пользователя"
        verbose_name_plural = "Контакты Okdesk пользователей"
        constraints = [
            models.UniqueConstraint(fields=["instance", "user"], name="uniq_okdeskcontactlink_instance_user"),
        ]

    def __str__(self):
        return f"{self.user} -> контакт {self.contact_id} ({self.instance.provider_name})"
