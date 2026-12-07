# Adaptive Cam Bridge для Home Assistant (Яндекс Умный Дом + Apple HKSV)

Кастомная интеграция (плагин) для **Home Assistant** и **HACS**, созданная с учётом аппаратных особенностей **Tiandy TC-C36XN 2ENB-28** (6MP 3200×1800, H.265/S+265, G.711A, Substream 704×576 H.264, ONVIF Profile S/T) и подходящая для **любых IP-камер** (RTSP, RTMP, HLS, HTTP, WebRTC, go2rtc, ONVIF).

---

## Что умеет плагин

1. **Мгновенный старт + авто-повышение качества (Adaptive Fast-Start):**
   - Измеряет задержку (TTFB), кодеки, FPS и разрешение всех потоков камеры через `ffprobe` и ONVIF.
   - Постоянно держит в RAM предбуфер (ring buffer) самого быстрого потока (`sub_stream` H.264) и WebRTC-маршруты в `go2rtc`.
   - При открытии видео начинает воспроизведение мгновенно с самого быстрого потока и через заданную задержку (по умолчанию `2 сек`) автоматически переключается на лучшее качество (или откатывается назад при лагах).
   - Поддерживает как **полностью автоматический режим (`auto`)**, так и **ручной выбор** (`fastest`, `balanced`, `highest`, `custom` — конкретный профиль камеры прямо с дашборда HA).

2. **Умный дом Яндекса (`yandex_smart_home`):**
   - Исправляет главную проблему Tiandy (`3200×1800 HEVC + G.711A`), которую Яндекс отклоняет или открывает дольше 4 секунд.
   - Предоставляет адаптивный multi-variant HLS (`master.m3u8`): **первым** вариантом идёт мгновенно предбуферизованный `H.264 + AAC` (ответ < 1 сек при лимите Яндекса 4 сек), **вторым** — `1080p H.264 + AAC` для автоматического ABR-апгрейда качества.
   - Автоматически выравнивает аудиодорожки (добавляет тихий AAC-поток на substream без микрофона, чтобы ABR-переключение Яндекса не зависало).

3. **Apple Home + HomeKit Secure Video (оба варианта работы):**
   - **Вариант A — Встроенный HKSV-сервер (`builtin_hksv`):** поднимает HAP-аксессуар камеры с сервисами `CameraRTPStreamManagement`, `CameraOperatingMode`, `CameraRecordingManagement`, `DataStreamTransportManagement` (HDS поверх ChaCha20-Poly1305) и `MotionSensor`. Поддерживает непрерывный 4-секундный предбуфер `fMP4` (`moov` + `moof`/`mdat`) и запись клипов по движению в iCloud, выдаёт готовый **QR-код и PIN** в уведомлениях Home Assistant.
   - **Вариант B — Совместимость со штатной интеграцией `homekit` в HA (`native_ha_homekit`):** отдаёт чистую сущность `camera.*` (H.264/AAC) и `binary_sensor.*_motion` (из ONVIF PullPoint или внешнего датчика), готовую для `linked_motion_sensor`.
   - Режим **`both`** включает оба механизма одновременно (рекомендуется для максимальной гибкости).

---

## Установка в Home Assistant

### Вариант 1: Через HACS (пользовательский репозиторий)
1. В HACS выберите **Интеграции** → **⋮** → **Пользовательские репозитории**.
2. Укажите URL репозитория и категорию **Integration**.
3. Установите **Adaptive Cam Bridge (Yandex + HKSV)** и перезагрузите Home Assistant.

### Вариант 2: Вручную
Скопируйте папку `custom_components/adaptive_cam_bridge` в `/config/custom_components/adaptive_cam_bridge` Вашего Home Assistant и перезапустите HA.

---

## Быстрая настройка для Tiandy TC-C36XN 2ENB-28

1. Откройте **Настройки → Устройства и службы → Добавить интеграцию → Adaptive Cam Bridge**.
2. Выберите профиль **Tiandy TC-C36XN 2ENB-28** и введите:
   - **IP-адрес**: например `192.168.1.10`
   - **Порт RTSP**: `554`, **ONVIF / HTTP порт**: `80`
   - **Логин / Пароль**: Ваши учётные данные камеры (символы вроде `@` экранируются автоматически).
3. Поля потоков можно оставить пустыми — плагин сам найдёт `/1/1`, `/1/2`, HTTP Digest Snapshot (`/onvif/getsnapshot/?channel=1`) и ONVIF PullPoint события движения (`CellMotionDetector` / `MotionAlarm`).

---

## Настройка Умного дома Яндекса (`yandex_smart_home`)

1. Убедитесь, что у Вас установлена интеграция [`yandex_smart_home`](https://github.com/dext0r/yandex_smart_home) и настроен внешний HTTPS URL в Home Assistant.
2. Добавьте созданную камеру `camera.<имя_камеры>` в фильтр `yandex_smart_home`:
   ```yaml
   yandex_smart_home:
     filter:
       include_entities:
         - camera.tiandy_tc_c36xn
   ```
3. В настройках интеграции оставьте включёнными:
   - `Yandex Smart Home HLS Bridge`
   - `Yandex Safe Mode (H.264 + AAC <=1080p)`

---

## Настройка Apple HomeKit Secure Video (HKSV)

### Встроенный HKSV-сервер:
1. После запуска интеграции откройте **Уведомления** в боковом меню Home Assistant — там появится **QR-код** и **PIN-код** вида `XXX-XX-XXX`.
2. Откройте приложение **Дом (Apple Home)** на iPhone → **+** → **Добавить аксессуар** → отсканируйте QR-код.
3. В настройках камеры в Apple Home выберите режим записи **Поток и разрешение записи** (требуется домашний хаб Apple TV / HomePod и тариф iCloud+).

### Или через штатную интеграцию HomeKit в HA:
1. Создайте HomeKit-аксессуар для `camera.<имя_камеры>`.
2. В `linked_motion_sensor` укажите `binary_sensor.<имя_камеры>_motion` (события движения берутся напрямую с камеры по ONVIF PullPoint).

---

## Адаптивная карточка для Lovelace

Подключите ресурс в **Настройки → Панели управления → Ресурсы**:
- URL: `/adaptive_cam_bridge/adaptive-cam-card.js`
- Тип: `Модуль JavaScript`

Пример YAML карточки:
```yaml
type: custom:adaptive-cam-card
entity: camera.tiandy_tc_c36xn
upgrade_delay_ms: 2000
show_telemetry: true
```

---

## Сущности и управление в Home Assistant

- `camera.<name>` — видеопоток (WebRTC через `go2rtc` + адаптивный HLS для Яндекса и HA)
- `binary_sensor.<name>_motion` — датчик движения (ONVIF PullPoint + внешний сенсор)
- `binary_sensor.<name>_stream_online` — доступность потоков
- `select.<name>_stream_mode` — режим (`auto`, `fastest`, `balanced`, `highest`, `custom`)
- `select.<name>_active_stream_profile` — ручной выбор профиля (`proname_ch0001`, `proname_ch0002`, ...)
- `switch.<name>_auto_adaptive_quality` — вкл/выкл автопереключения качества
- `switch.<name>_apple_hksv_server` — вкл/выкл встроенного HKSV-сервера
- `switch.<name>_yandex_h_264_aac_safe_transcode` — безопасный транскодинг для Яндекса
- `switch.<name>_night_vision_ir` — управление ИК-подсветкой/ночным режимом по ONVIF + синхронизация с HKSV
- `sensor.<name>_fast_start_latency`, `active_quality_tier`, `active_resolution`, `active_codec`, `hksv_status`
