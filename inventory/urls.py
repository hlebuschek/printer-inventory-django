# inventory/urls.py
from django.urls import path

from . import views
from . import api_views_drf

app_name = "inventory"

urlpatterns = [
    # ═══════════════════════════════════════════════════════════════
    # VUE.JS PAGES
    # ═══════════════════════════════════════════════════════════════
    path("vue-test/", views.vue_test_view, name="vue_test"),
    # Main inventory page - now using Vue.js!
    path("", views.printer_list_vue, name="printer_list"),
    # ═══════════════════════════════════════════════════════════════
    # CRUD ОПЕРАЦИИ С ПРИНТЕРАМИ
    # ═══════════════════════════════════════════════════════════════
    # Form pages (GET - show Vue.js form, POST - process Django form)
    path("add/", views.printer_form_vue_add, name="add_printer"),
    path("<int:pk>/edit-form/", views.printer_form_vue_edit, name="edit_printer_form"),
    # API endpoints for form submission (POST only)
    path("<int:pk>/edit/", views.edit_printer, name="edit_printer"),
    path("add-submit/", views.add_printer, name="add_printer_submit"),
    path("<int:pk>/delete/", views.delete_printer, name="delete_printer"),
    path("<int:pk>/history/", views.history_view, name="history"),
    path("<int:pk>/change-history/", views.printer_change_history, name="change_history"),
    # ═══════════════════════════════════════════════════════════════
    # ОПРОС ПРИНТЕРОВ
    # ═══════════════════════════════════════════════════════════════
    path("<int:pk>/run/", views.run_inventory, name="run_inventory"),
    path("run_all/", views.run_inventory_all, name="run_inventory_all"),
    path("<int:printer_id>/poll/", views.poll_printer, name="poll_printer"),
    # ═══════════════════════════════════════════════════════════════
    # API ENDPOINTS (Legacy Django views)
    # ═══════════════════════════════════════════════════════════════
    path("api/printers/", views.api_printers, name="api_printers"),
    path("api/printer/<int:pk>/", views.api_printer, name="api_printer"),
    path("api/probe-serial/", views.api_probe_serial, name="api_probe_serial"),
    path("api/models-by-manufacturer/", views.api_models_by_manufacturer, name="api_models_by_manufacturer"),
    path("api/all-printer-models/", views.api_all_printer_models, name="api_all_printer_models"),
    path("api/system-status/", views.api_system_status, name="api_system_status"),
    path("api/status-statistics/", views.api_status_statistics, name="api_status_statistics"),
    path(
        "api/printer/<int:pk>/replacement-history/",
        views.api_printer_replacement_history,
        name="api_printer_replacement_history",
    ),
    # ═══════════════════════════════════════════════════════════════
    # DRF API ENDPOINTS (для OpenAPI документации)
    # ═══════════════════════════════════════════════════════════════
    path("api/v2/printers/", api_views_drf.api_printers_drf, name="api_v2_printers"),
    path("api/v2/printer/<int:pk>/", api_views_drf.api_printer_detail_drf, name="api_v2_printer_detail"),
    path("api/v2/probe-serial/", api_views_drf.ProbeSerialAPIView.as_view(), name="api_v2_probe_serial"),
    path("api/v2/system-status/", api_views_drf.api_system_status_drf, name="api_v2_system_status"),
    path("api/v2/status-statistics/", api_views_drf.api_status_statistics_drf, name="api_v2_status_statistics"),
    path(
        "api/v2/models-by-manufacturer/",
        api_views_drf.api_models_by_manufacturer_drf,
        name="api_v2_models_by_manufacturer",
    ),
    path("api/v2/all-printer-models/", api_views_drf.api_all_printer_models_drf, name="api_v2_all_printer_models"),
    path(
        "api/v2/printer/<int:pk>/replacement-history/",
        api_views_drf.api_printer_replacement_history_drf,
        name="api_v2_replacement_history",
    ),
    # ═══════════════════════════════════════════════════════════════
    # ЭКСПОРТ ДАННЫХ
    # ═══════════════════════════════════════════════════════════════
    path("export/", views.export_excel, name="export_excel"),
    # AMB export - Vue.js page (GET) + old handler (POST)
    path("export-amb/", views.amb_export_vue, name="export_amb"),
    path("<int:pk>/email/", views.generate_email_from_inventory, name="generate_email"),
    # ═══════════════════════════════════════════════════════════════
    # ВЕБ-ПАРСИНГ
    # ═══════════════════════════════════════════════════════════════
    # Основная страница настройки веб-парсинга - now using Vue.js!
    path("<int:printer_id>/web-parser/", views.web_parser_setup_vue, name="web_parser_setup"),
    # API для работы с правилами веб-парсинга
    path("api/web-parser/save-rule/", views.save_web_parsing_rule, name="save_web_parsing_rule"),
    path("<int:printer_id>/api/update-polling-method/", views.update_polling_method, name="update_polling_method"),
    path("api/web-parser/rules/<int:printer_id>/", views.get_rules, name="get_rules"),
    path("api/web-parser/test-xpath/", views.test_xpath, name="test_xpath"),
    path("api/web-parser/test-all-rules/<int:printer_id>/", views.test_all_rules, name="test_all_rules"),
    path("api/web-parser/fetch-page/", views.fetch_page, name="fetch_page"),
    path("api/web-parser/proxy-page/", views.proxy_page, name="proxy_page"),
    path("api/web-parser/execute-action/", views.execute_action, name="execute_action"),
    path("api/web-parser/live/", views.web_parser_live, name="web_parser_live"),
    # Экспорт XML из веб-парсинга
    path("<int:printer_id>/web-parser/export-xml/", views.export_printer_xml, name="export_printer_xml"),
    path("api/web-parser/templates/", views.get_templates, name="get_templates"),
    path("api/web-parser/templates/all/", views.get_all_templates, name="get_all_templates"),
    path("api/web-parser/save-template/", views.save_template, name="save_template"),
    path("api/web-parser/apply-template/", views.apply_template, name="apply_template"),
    path("api/web-parser/delete-template/<int:template_id>/", views.delete_template, name="delete_template"),
    # ═══════════════════════════════════════════════════════════════
    # СКАНИРОВАНИЕ СЕТЕЙ
    # ═══════════════════════════════════════════════════════════════
    path("netscan/", views.ScanNetworkListView.as_view(), name="netscan_list"),
    path("netscan/add/", views.ScanNetworkCreateView.as_view(), name="netscan_add"),
    path("netscan/scan-all/", views.netscan_scan_all, name="netscan_scan_all"),
    path("netscan/glpi-check-all/", views.netscan_glpi_check_all, name="netscan_glpi_check_all"),
    path("netscan/status/", views.netscan_all_status, name="netscan_all_status"),
    path("netscan/export/", views.netscan_export, name="netscan_export"),
    path("netscan/<int:pk>/", views.ScanNetworkDetailView.as_view(), name="netscan_detail"),
    path("netscan/<int:pk>/edit/", views.ScanNetworkUpdateView.as_view(), name="netscan_edit"),
    path("netscan/<int:pk>/delete/", views.ScanNetworkDeleteView.as_view(), name="netscan_delete"),
    path("netscan/<int:pk>/run/", views.netscan_run_now, name="netscan_run"),
    path("netscan/<int:pk>/status/", views.netscan_run_status, name="netscan_run_status"),
    path("netscan/<int:pk>/glpi-check/", views.netscan_glpi_check, name="netscan_glpi_check"),
    path("netscan/<int:pk>/glpi-status/", views.netscan_glpi_status, name="netscan_glpi_status"),
    path("netscan/<int:pk>/glpi-push-all/", views.netscan_glpi_push_all, name="netscan_glpi_push_all"),
    path("netscan/<int:pk>/glpi-push-status/", views.netscan_glpi_push_status, name="netscan_glpi_push_status"),
    path("netscan/device/<int:pk>/move-ip/", views.netscan_device_move_ip, name="netscan_device_move_ip"),
    path("netscan/device/<int:pk>/glpi-push/", views.netscan_device_glpi_push, name="netscan_device_glpi_push"),
    path("netscan/device/<int:pk>/ignore/", views.netscan_device_toggle_ignore, name="netscan_device_ignore"),
    # ═══════════════════════════════════════════════════════════════
    # ЗАВИСШИЙ SNMP: ПЕРЕЗАГРУЗКА ЧЕРЕЗ ВЕБ
    # ═══════════════════════════════════════════════════════════════
    path("reboot/", views.hung_list, name="reboot_hung_list"),
    path("reboot/status/", views.hung_status, name="reboot_hung_status"),
    path("reboot/detect/", views.hung_detect_now, name="reboot_detect_now"),
    path("reboot/schedule-all/", views.hung_schedule_all, name="reboot_schedule_all"),
    path("reboot/export/", views.hung_export, name="reboot_export"),
    path("reboot/<int:pk>/schedule/", views.hung_schedule, name="reboot_schedule"),
    path("reboot/<int:pk>/cancel/", views.hung_cancel, name="reboot_cancel"),
    path("reboot/printer/<int:printer_id>/now/", views.printer_reboot_now, name="reboot_printer_now"),
    path("reboot/printer/<int:printer_id>/progress/", views.printer_reboot_progress, name="reboot_printer_progress"),
    path("reboot/printer/<int:printer_id>/credential/", views.printer_credential, name="reboot_printer_credential"),
    path("reboot/scenarios/", views.scenario_list, name="reboot_scenario_list"),
    path("reboot/scenarios/add/", views.scenario_edit, name="reboot_scenario_add"),
    path("reboot/scenarios/<int:pk>/", views.scenario_edit, name="reboot_scenario_edit"),
    path("reboot/scenarios/<int:pk>/delete/", views.scenario_delete, name="reboot_scenario_delete"),
    path("reboot/scenarios/printers/", views.scenario_printers, name="reboot_scenario_printers"),
    path("reboot/scenarios/preview/", views.scenario_preview, name="reboot_scenario_preview"),
    path("reboot/scenarios/import/", views.scenario_import, name="reboot_scenario_import"),
    path("reboot/scenarios/live/", views.scenario_live, name="reboot_scenario_live"),
]
