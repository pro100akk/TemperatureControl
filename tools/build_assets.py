"""Build bilingual HA strings and a clean installable archive, using stdlib only."""

import json
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

ROOT = Path(__file__).resolve().parents[1]
COMPONENT = ROOT / "custom_components" / "apartment_comfort"

LABELS = {
    "command_confirmation_seconds": ("Command confirmation timeout (seconds)", "Ожидание подтверждения команды (секунды)"),
    "service_timeout_seconds": ("Appliance service timeout (seconds)", "Тайм-аут вызова сервиса прибора (секунды)"),
    "night_ramp_minutes": ("Lower the pre-sleep target to the night target over this many minutes (0 disables)", "Плавное снижение цели перед сном до ночной (минуты, 0 отключает)"),
    "predictive_heating": ("Stop radiator early using learned warming and residual heat", "Заранее отключать радиатор по обученному прогнозу и остаточному теплу"),
    "command_failure_threshold": ("Consecutive command failures before warning", "Число последовательных ошибок команд до предупреждения"),
    "debug_enabled": ("Enable debug recording", "Включить запись отладки"),
    "debug_max_file_mb": ("Maximum file size (MiB)", "Максимальный размер файла (МиБ)"),
    "debug_backup_count": ("Rotated files to keep", "Количество архивных файлов"),
    "weather_entity": ("Weather (optional)", "Погода (необязательно)"),
    "kitchen_control_enabled": ("Control kitchen exhaust", "Управлять кухонной вытяжкой"),
    "shower_control_enabled": ("Control shower fan", "Управлять вентилятором душа"),
    "kitchen_night_allowed": ("Allow kitchen exhaust at night", "Разрешить вытяжку перед сном, ночью и перед пробуждением"),
    "kitchen_airflow_percent": ("Kitchen airflow (%)", "Воздухообмен вытяжки (%)"),
    "kitchen_night_airflow_percent": ("Night airflow limit (%)", "Ночной предел воздухообмена (%)"),
    "kitchen_speed_curve": ("Calibration command:airflow (0:0,...,100:100)", "Калибровка команда:воздухообмен (0:0,...,100:100)"),
    "window_exchange_per_hour": ("Open window thermal exchange (1/h)", "Тепловой обмен открытого окна (1/ч)"),
    "exhaust_exchange_per_hour": ("Full exhaust thermal exchange with open window (1/h)", "Тепловой обмен полной вытяжки при открытом окне (1/ч)"),
    "controller": ("Controller (hysteresis / PI / PID)", "Регулятор (hysteresis / PI / PID)"),
    "learning_enabled": ("Learn thermal rates", "Самообучение тепловых коэффициентов"),
    "adaptive_kp": ("Allow 5% heating Kp correction after two days of underheating", "Разрешить поправку Kp нагрева на 5% после двух дней недогрева"),
    "forecast_minutes": ("Forecast horizon (minutes)", "Горизонт прогноза (минуты)"),
    "pid_kp": ("Kp (1/°C)", "Kp (1/°C)"),
    "pid_ki": ("Ki (1/(°C·minute))", "Ki (1/(°C·мин))"),
    "pid_kd": ("Kd (minute/°C; PID only)", "Kd (мин/°C; только PID)"),
    "pid_max_offset": ("PI/PID maximum setpoint offset (°C)", "Максимальное смещение уставки PI/PID (°C)"),
    "name": ("Name", "Название"),
    "temperature_entity": ("Main room temperature", "Основной датчик температуры"),
    "period_entity": ("Existing day period", "Существующая сущность периода дня"),
    "wake_time_entity": ("Next alarm for adaptive preheating (optional)", "Следующий будильник для упреждающего прогрева (необязательно)"),
    "bedtime_entity": ("Bedtime for airing guidance (optional)", "Время сна для рекомендации по проветриванию (необязательно)"),
    "window_entity": ("Window (on = open)", "Окно (on = открыто)"),
    "heating_available_entity": ("District heating available (on = available)", "Центральное отопление доступно (on = работает)"),
    "presence_entity": ("Presence (observation only)", "Присутствие (наблюдение)"),
    "outdoor_temperature_entity": ("Outdoor temperature", "Уличная температура"),
    "pipe_temperature_entity": ("Pipe temperature", "Температура трубы"),
    "radiator_temperature_entity": ("Radiator surface temperature", "Температура поверхности батареи"),
    "room_humidity_entity": ("Room humidity", "Влажность в квартире"),
    "shower_humidity_entity": ("Shower humidity", "Влажность в душе"),
    "outdoor_humidity_entity": ("Outdoor humidity (optional)", "Уличная влажность (необязательно)"),
    "co2_entity": ("CO2 (ppm)", "CO₂ (ppm)"),
    "cooking_entity": ("Cooking (on = cooking)", "Готовка (on = идёт приготовление пищи)"),
    "computer_power_entity": ("Computer power (observation only)", "Мощность компьютера (наблюдение)"),
    "shower_exhaust_entity": ("Shower exhaust", "Вентилятор душа"),
    "kitchen_exhaust_entity": ("Kitchen exhaust / dimmer", "Кухонная вытяжка / диммер"),
    "radiator_entity": ("Radiator thermostat", "Термоголовка батареи"),
    "radiator_fan_entity": ("Radiator fans or relays (fan / switch / light)", "Вентиляторы батареи или реле (fan / switch / light)"),
    "floor_entity": ("Floor thermostat", "Термостат тёплого пола"),
    "ac_entity": ("Air conditioner", "Кондиционер"),
    "control_enabled": ("Enable appliance control (off = observe)", "Управлять приборами (выключено = наблюдать)"),
    "floor_enabled": ("Allow backup floor heating", "Разрешить резервный нагрев пола"),
    "heat_with_window_open": ("Allow heating while the window is open", "Разрешить отопление при открытом окне"),
    "radiator_compensation": ("Compensate radiator sensor temperature (up to 10 °C)", "Компенсировать датчик термоголовки (до 10 °C)"),
    "radiator_standby_temperature": ("Heat-only radiator standby setpoint (°C, 0 uses device minimum)",
                                     "Уставка ожидания термоголовки без режима off (°C, 0 — минимум устройства)"),
    "fan_temperature_source": ("Radiator fan temperature source", "Режим контроля обдува батареи"),
    "deadband": ("Heating/cooling start deviation (°C)", "Отклонение для начала нагрева/охлаждения (°C)"),
    "floor_deficit": ("Minimum floor-heating deficit (°C)", "Минимальный дефицит для включения пола (°C)"),
    "floor_delay_minutes": ("Delay before backup floor (minutes)", "Задержка резервного пола (минуты)"),
    "floor_max_temperature": ("Floor temperature limit (°C)", "Предел температуры пола (°C)"),
    "floor_max_minutes": ("Maximum continuous floor request (minutes)", "Максимальное непрерывное включение пола (минуты)"),
    "ac_min_off_minutes": ("AC minimum off time (minutes)", "Минимальная пауза кондиционера (минуты)"),
    "night_fan_percent": ("Pre-sleep/night/before waking fan limit (%)", "Предел обдува перед сном, ночью и перед пробуждением (%)"),
    "max_fan_percent": ("Daytime fan limit (%)", "Предел обдува днём (%)"),
    "stale_minutes": ("Numeric sensor freshness limit (minutes)", "Срок актуальности числовых датчиков (минуты)"),
    "co2_high": ("CO2 ventilation threshold (ppm)", "CO₂: порог проветривания (ppm)"),
    "co2_clear": ("CO2 clear threshold (ppm)", "CO₂: порог завершения проветривания (ppm)"),
    "humidity_high": ("Room humidity high (%)", "Высокая влажность квартиры (%)"),
    "humidity_clear": ("Room humidity clear (%)", "Нормализация влажности квартиры (%)"),
    "shower_high": ("Shower humidity high (%)", "Высокая влажность душа (%)"),
    "shower_clear": ("Shower humidity clear (%)", "Нормализация влажности душа (%)"),
    "shower_rise": ("Shower humidity rise within 3 minutes (percentage points, 0 disables)", "Рост влажности за 3 минуты для ранней вытяжки (п. п., 0 отключает)"),
    "airing_lead_minutes": ("Advance window closing reminder (minutes, 0 disables)", "За сколько минут рекомендовать закрыть окно (0 отключает)"),
    "cooling_margin": ("Outdoor cooling recommendation margin (°C)", "Разница для рекомендации охлаждения улицей (°C)"),
    "window_min_temperature": ("Minimum room temperature while airing (°C)", "Минимальная температура квартиры при проветривании (°C)"),
    "airing_max_drop": ("Pause exhaust this far below room target (°C)", "Пауза вытяжек при отклонении ниже цели (°C)"),
    "airing_airflow_limit": ("Exhaust limit near room target while airing (%)", "Предел вытяжек вблизи цели при проветривании (%)"),
    "airing_radiator_boost": ("Extra radiator setpoint while airing (°C)", "Добавка к уставке радиатора при проветривании (°C)"),
    "airing_fan_boost": ("Extra radiator fan speed while airing (percentage points)", "Добавка к обдуву при проветривании (процентные пункты)"),
}
LABELS.update({
    "background_exchange_per_hour": ("Background thermal exchange (1/h)", "Фоновый теплообмен (1/ч)"),
    "shower_exchange_per_hour": ("Shower exhaust thermal exchange (1/h)", "Теплообмен вытяжки душа (1/ч)"),
    "closed_window_exhaust_factor": ("Exhaust effect with closed window (0–1)", "Доля влияния вытяжек при закрытом окне (0–1)"),
    "radiator_degrees_per_hour": ("Radiator heating rate (°C/h)", "Вклад радиатора (°C/ч)"),
    "radiator_fan_degrees_per_hour": ("Additional radiator fan heating (°C/h)", "Дополнительный вклад обдува радиатора (°C/ч)"),
    "floor_degrees_per_hour": ("Floor heating rate (°C/h)", "Вклад тёплого пола (°C/ч)"),
    "cooling_degrees_per_hour": ("AC cooling rate (°C/h)", "Вклад охлаждения кондиционером (°C/ч)"),
    "computer_degrees_per_kwh": ("Computer thermal gain (°C/kWh)", "Тепловой вклад компьютера (°C/кВт·ч)"),
})
LABELS.update({
    'radiator_hot_delta': ('Radiator heating: difference above room temperature (°C)', 'Радиатор греет: превышение комнатной температуры (°C)'),
    'radiator_cold_delta': ('Radiator cooled: difference above room temperature (°C)', 'Радиатор остыл: превышение комнатной температуры (°C)'),
    'notifications_enabled': ('Enable notifications', 'Включить уведомления'),
    'notification_service': ('Phone action (notify.mobile_app_...)', 'Действие телефона (notify.mobile_app_...)'),
    'notify_errors': ('Control errors and low room temperature', 'Ошибки управления и низкая температура комнаты'),
    'notify_heating_outage': ('Heating outage in cold weather', 'Отсутствие отопления в холодную погоду'),
    'notification_delay_minutes': ('Problem confirmation delay (minutes)', 'Задержка подтверждения проблемы (мин)'),
    'notification_repeat_minutes': ('Repeat interval (minutes)', 'Интервал повторных уведомлений (мин)'),
    'notification_cold_outdoor': ('Cold outdoor threshold (°C)', 'Порог холода на улице (°C)'),
    'notification_cold_room': ('Low room temperature threshold (°C)', 'Порог низкой температуры комнаты (°C)'),
})
for period, en, ru in (
    ("morning", "Morning", "Утро"), ("day", "Day", "День"),
    ("evening", "Evening", "Вечер"), ("pre_sleep", "Preparing for sleep", "Подготовка к ночи"),
    ("night", "Night", "Ночь"),
    ("pre_wake", "Before waking", "Перед пробуждением"),
):
    LABELS[f"{period}_state"] = (f"{en}: exact HA state", f"{ru}: точное состояние в HA")
    LABELS[f"{period}_temperature"] = (f"{en}: target temperature", f"{ru}: целевая температура")

ERRORS = {
    "invalid_notification_service": ("Enter an action such as notify.mobile_app_phone.", "Укажите действие вида notify.mobile_app_phone."),
    "invalid_speed_curve": ("Use strictly increasing command:airflow pairs from 0:0 to 100:100.", "Укажите возрастающие пары команда:воздухообмен от 0:0 до 100:100."),
    "invalid_fan_source": ("Select surface or pipe.", "Выберите поверхность батареи или трубу."),
    "invalid_controller": ("Select hysteresis, pi or pid.", "Выберите hysteresis, pi или pid."),
    "unique_periods": ("Provide six distinct nonempty period states.", "Укажите шесть различных непустых состояний периодов."),
    "duplicate_devices": ("An appliance cannot occupy multiple roles.", "Один прибор нельзя назначить нескольким ролям."),
    "self_reference": ("Do not use this zone’s sensors as inputs or Apartment Comfort thermostats as appliances.", "Нельзя выбрать собственный датчик зоны как источник данных или виртуальный термостат Apartment Comfort как прибор."),
    "device_in_use": ("An appliance is already assigned to another zone.", "Прибор уже назначен другой зоне этой интеграции."),
    "invalid_thresholds": ("Clear thresholds must be below high thresholds.", "Пороги нормализации должны быть ниже порогов включения."),
}
RECOMMENDATIONS = {
    "close_window_soon": ("Close the window soon", "Скоро пора закрыть окно"),
    "close_soon_air_quality_unresolved": ("Room cooling quickly, check air quality before closing", "Комната остывает, перед закрытием окна проверьте качество воздуха"),
    "open_before_sleep": ("Consider airing before bedtime", "Рекомендуется проветрить перед сном"),
    "none": ("No recommendation", "Нет рекомендаций"),
    "check_window_sensor": ("Check window sensor", "Проверьте датчик окна"),
    "check_room_temperature": ("Check the room temperature sensor", "Проверьте датчик температуры комнаты"),
    "close_window_cold": ("Close the window to retain heat", "Закройте окно, чтобы сохранить тепло"),
    "close_window": ("Window may be closed", "Окно можно закрыть"),
    "close_window_cold_air_quality_unresolved": ("Close window: room is cold; air quality still needs attention", "Закройте окно: прохладно; качество воздуха ещё требует внимания"),
    "keep_window_open": ("Continue airing", "Продолжайте проветривание"),
    "check_air_quality_before_closing": ("Check air quality before closing", "Проверьте качество воздуха перед закрытием"),
    "open_window_briefly": ("Consider brief airing: room is already cold", "Проветрите кратковременно: в помещении уже прохладно"),
    "open_window": ("Open window for airing", "Откройте окно для проветривания"),
    "check_ventilation": ("Check ventilation recommendations", "Проверьте рекомендации по вентиляции"),
}
STATUSES = {
    "observation": ("Observation only", "Наблюдение"), "manual_hold": ("Paused after manual control", "Пауза после ручного управления"),
    "idle": ("Maintaining temperature", "Поддержание температуры"), "off": ("Off", "Выключено"),
    "blocked": ("Required data unavailable", "Нет необходимых данных"), "ventilating": ("Window open", "Проветривание"),
    "heating": ("Radiator requested", "Запрошен нагрев батареей"), "backup_heating": ("Backup floor requested", "Запрошен резервный пол"),
    "cooling": ("Cooling requested", "Запрошено охлаждение"),
}

FORECAST_STATUSES = {
    "estimated": ("Preliminary estimate (limited evidence)", "Предварительный прогноз (недостаточно наблюдений)"),
    "disabled": ("Learning disabled", "Обучение выключено"),
    "room_temperature_unavailable": ("Room temperature unavailable", "Нет актуальной комнатной температуры"),
    "outdoor_temperature_unavailable": ("Outdoor temperature unavailable", "Нет актуальной уличной температуры"),
    "operating_state_unknown": ("Appliance operation unconfirmed", "Работа приборов не подтверждена"),
    "manual_hold": ("Paused after manual control", "Пауза после ручного управления"),
    "window_open_or_unknown": ("Window open or unknown", "Окно открыто или состояние неизвестно"),
    "disturbance_active_or_unknown": ("Cooking/exhaust active or unknown", "Готовка или вытяжка активна либо неизвестна"),
    "learning": ("Collecting stable observations", "Накопление стабильных наблюдений"),
    "model_error_high": ("Model error too high", "Слишком большая ошибка модели"),
    "outdoor_conditions_changed": ("Outdoor conditions changed", "Изменились уличные условия"),
    "ready": ("Forecast ready", "Прогноз готов"),
}
FAN_STATUSES = {
    "not_configured": ("Fan not configured", "Вентилятор не выбран"),
    "observation": ("Observation only", "Наблюдение"),
    "manual_hold": ("Paused after manual control", "Пауза после ручного управления"),
    "no_heat_demand": ("No radiator demand", "Нет запроса нагрева батареи"),
    "surface_temperature_unavailable": ("Surface temperature unavailable", "Нет актуальной температуры поверхности батареи"),
    "pipe_temperature_unavailable": ("Pipe temperature unavailable", "Нет актуальной температуры трубы"),
    "radiator_not_heating": ("Radiator heating unconfirmed", "Нагрев термоголовки не подтверждён"),
    "radiator_not_hot": ("Radiator not hot enough", "Батарея недостаточно горячая"),
    "speed_limit_zero": ("Fan limit is zero", "Предел скорости равен нулю"),
    "waiting_or_blocked": ("Waiting for fan or control blocked", "Ожидание вентилятора или блокировка управления"),
    "on": ("Fan on", "Вентилятор включён"),
    "requested": ("Fan requested", "Запрошен обдув"),
}


def build_translations():
    sensors = [k for k in LABELS if k.endswith("_entity") and k not in (
        "radiator_entity", "radiator_fan_entity", "floor_entity", "ac_entity")]
    devices = ["radiator_entity", "radiator_fan_entity", "floor_entity", "ac_entity"]
    periods = [key for state in LABELS if state.endswith("_state")
               for key in (state, state.removesuffix("_state") + "_temperature")]
    notifications = [k for k in LABELS if k.startswith(("notification", "notify_"))]
    debug = [k for k in LABELS if k.startswith("debug_")]
    policy = [k for k in LABELS if k not in sensors + devices + periods + notifications + debug + ["name"]]
    titles = [("Sensors and existing day periods", "Датчики и существующие периоды дня"),
              ("Appliances", "Приборы"), ("Period mapping and temperatures", "Периоды и температуры"),
              ("Control and ventilation limits", "Управление и пороги проветривания"),
              ("Phone notifications", "Уведомления на телефон"), ("Debug recording", "Запись отладки")]
    descriptions = [
        ("Select existing HA entities. All fields except name, main temperature and period are optional. For cooking use a binary sensor/helper; numeric stove power needs a template binary sensor.",
         "Выберите существующие сущности HA. Обязательны только название, основная температура и период дня. Для готовки нужен бинарный датчик/помощник; числовую мощность плиты предварительно преобразуйте в шаблонный бинарный датчик."),
        ('Radiators support heat/off or heat only with min_temp; floor thermostats require heat/off and AC cool/off. A selected radiator surface sensor determines heat output instead of hvac_action. Fan relays support on/off only.', 'Радиатор поддерживает heat/off или только heat с min_temp; пол — heat/off, кондиционер — cool/off. Выбранный датчик поверхности батареи определяет её теплоотдачу вместо hvac_action. Реле обдува поддерживают только включение и выключение.'),
        ("Copy the exact states from Developer Tools → States, not translated display labels. Existing alarm and day-period automations remain authoritative.",
         "Скопируйте точные состояния из Инструменты разработчика → Состояния, а не отображаемые переводы. Переходами по будильнику и времени управляют ваши существующие автоматизации."),
        ("Control is disabled by default. Before enabling, switch selected appliances off and disable conflicting climate automations. Thresholds are adjustable starting values, not air-quality guarantees.",
         "Управление по умолчанию отключено. Перед включением выключите выбранные приборы и отключите конфликтующие климатические автоматизации. Пороги — настраиваемые начальные значения, а не гарантия качества воздуха."),
        ('Disabled by default. Copy the HA mobile app action from Developer Tools → Actions. Problems must persist for the full delay. Confirmed heating outages require an availability sensor; suspected outages require pipe and surface sensors. Fan state does not prove physical rotation.', 'По умолчанию выключены. Укажите действие мобильного приложения HA из Инструменты разработчика → Действия. Проблема должна сохраняться всю заданную задержку. Подтверждённое отключение отопления требует датчика доступности; предположение — датчиков трубы и поверхности. Уведомления не проверяют физическое вращение вентилятора.'),
    ]
    descriptions.append((
        "Disabled by default. Local JSONL files in apartment_comfort_debug inside the HA configuration directory. Includes entity IDs and household activity. Files rotate by size; disabling keeps existing files.",
        "По умолчанию выключена. Файлы JSONL в apartment_comfort_debug внутри каталога конфигурации HA. Содержат идентификаторы сущностей и активность дома. Ротация по размеру; выключение сохраняет существующие файлы."))
    for language, index in (("en", 0), ("ru", 1)):
        steps = {}
        for n, (step, keys) in enumerate((("user", ["name"] + sensors), ("devices", devices), ("periods", periods), ("policy", policy), ("notifications", notifications), ("debug", debug))):
            steps[step] = {"title": titles[n][index], "description": descriptions[n][index],
                           "data": {k: LABELS[k][index] for k in keys}}
        section = {"step": steps, "error": {k: v[index] for k, v in ERRORS.items()}}
        options_section = {"step": dict(steps), "error": section["error"]}
        options_section["step"]["init"] = {
            "title": ("Settings", "Настройки")[index],
            "description": ("Choose a section. Saving applies that section and preserves the other settings.",
                            "Выберите раздел. Сохранение применяет изменения этого раздела; остальные настройки сохраняются.")[index],
            "menu_options": {
                "user": ("Sensors and period entity", "Датчики и сущность периода")[index],
                "devices": ("Appliances and relays", "Приборы и реле")[index],
                "periods": ("Periods and target temperatures", "Периоды и целевые температуры")[index],
                "policy": ("Control and ventilation thresholds", "Управление и пороги проветривания")[index],
                "notifications": ("Phone notifications", "Уведомления на телефон")[index],
                "debug": ("Debug recording", "Запись отладки")[index],
                "export": ("Export history", "Экспорт истории")[index],
            },
        }
        options_section["step"]["export"] = {
            "title": ("Export history", "Экспорт истории")[index],
            "description": (
                "Select a period in the HA time zone ({timezone}). The ZIP contains saved events, errors and current diagnostics. Recording must have been enabled beforehand. Anonymization removes free-text errors; turn it off only for a private investigation.",
                "Выберите период в часовом поясе HA ({timezone}). ZIP содержит сохранённые события, ошибки и текущую диагностику. Запись отладки должна быть включена заранее. Анонимизация удаляет свободный текст ошибок; выключайте её только для приватного разбора.")[index],
            "data": {"start": ("Start", "Начало периода")[index],
                     "end": ("End", "Конец периода")[index],
                     "anonymize": ("Anonymize data", "Анонимизировать данные")[index]},
        }
        options_section["step"]["export_ready"] = {
            "title": ("Download history", "Скачать историю")[index],
            "description": (
                '{download_open}Download ZIP{download_close} — this private link expires in 10 minutes. The download opens separately from the HA interface. The archive is built when clicked. All valid saved events in the selected period are included, without record or size limits. Check manifest.json: exported=0 means no saved events; invalid_lines counts damaged records. Events already removed by log rotation cannot be recovered. Closing this form does not change settings.',
                '{download_open}Скачать ZIP{download_close} — приватная ссылка действует 10 минут. Скачивание открывается отдельно от интерфейса HA. Архив формируется при нажатии. Включены все корректные сохранённые события выбранного периода без ограничения количества и объёма. В manifest.json exported=0 означает отсутствие сохранённых событий, invalid_lines — число повреждённых строк. Удалённые ротацией события восстановить нельзя. Закрытие формы не меняет настройки.')[index],
        }
        options_section["error"] = dict(options_section["error"], **{
            "invalid_export_range": ("Check the dates: start must not be after end.", "Проверьте даты: начало не должно быть позже конца.")[index],
            "export_not_loaded": ("Load the integration before exporting.", "Для экспорта интеграция должна быть загружена.")[index],
        })
        options_section["abort"] = {"export_closed": ("Export dialog closed. Settings unchanged.", "Окно экспорта закрыто. Настройки не изменены.")[index]}
        data = {
            "title": "Apartment Comfort", "config": section, "options": options_section,
            "selector": {"fan_temperature_source": {"options": {
                "surface": ("Radiator surface sensor", "По датчику поверхности батареи")[index],
                "pipe": ("Pipe sensor and confirmed radiator heating", "По трубе и нагреву термоголовки")[index],
            }}},
            "entity": {
                "climate": {"thermostat": {"name": ("Thermostat", "Термостат")[index]}},
                "sensor": {
                    "daily_comfort": {"name": ("Time in comfort range today", "Время в пределах цели за сегодня")[index]},
                    "device_health": {"name": ("Device communication", "Связь с приборами")[index],
                                      "state": {"normal": ("Normal", "В норме")[index],
                                                "unstable": ("Unstable", "Нестабильная связь")[index],
                                                "lost": ("Unavailable or unconfirmed", "Нет связи или подтверждений")[index],
                                                "recovering": ("Recovering", "Восстановление связи")[index]}},
                    "status": {"name": ("Controller status", "Состояние контроллера")[index],
                               "state": {k: v[index] for k, v in STATUSES.items()}},
                    "recommendation": {"name": ("Ventilation recommendation", "Рекомендация по проветриванию")[index],
                                       "state": {k: v[index] for k, v in RECOMMENDATIONS.items()}},
                    "target": {"name": ("Effective target temperature", "Действующая целевая температура")[index]},
                    "predicted_temperature": {"name": ("Temperature forecast", "Прогноз температуры")[index]},
                    "demand_percent": {"name": ("Requested output", "Запрошенная мощность")[index]},
                    "forecast_status": {"name": ("Forecast status", "Состояние прогноза")[index],
                                        "state": {k: v[index] for k, v in FORECAST_STATUSES.items()}},
                    "fan_status": {"name": ("Radiator fan status", "Состояние обдува батареи")[index],
                                   "state": {k: v[index] for k, v in FAN_STATUSES.items()}},
                },
            },
        }
        destination = COMPONENT / "translations" / f"{language}.json"
        destination.parent.mkdir(parents=True, exist_ok=True)
        rendered = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
        destination.write_text(rendered, encoding="utf-8", newline="\n")
        if language == "en":
            (COMPONENT / "strings.json").write_text(rendered, encoding="utf-8", newline="\n")


def build_archive():
    version = json.loads((COMPONENT / "manifest.json").read_text(encoding="utf-8"))["version"]
    output = ROOT / "dist" / f"apartment_comfort-{version}.zip"
    output.parent.mkdir(exist_ok=True)
    with ZipFile(output, "w", ZIP_DEFLATED) as archive:
        for path in sorted(COMPONENT.rglob("*")):
            if path.is_file() and path.suffix in (".py", ".json") and "__pycache__" not in path.parts:
                archive.write(path, path.relative_to(ROOT).as_posix())
        # Local incident reviews can include private household history.
        docs = [path for path in sorted((ROOT / "docs").glob("*.md"))
                if not path.name.startswith("LOG_REVIEW_")]
        for path in [ROOT / "README.md", ROOT / "LICENSE", *docs]:
            if path.exists():
                archive.write(path, path.relative_to(ROOT).as_posix())
        archive.write(ROOT / "tools/history.py", "tools/history.py")
    print(output)


if __name__ == "__main__":
    build_translations()
    build_archive()
