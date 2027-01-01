# Автономный торговый цикл (EDAPGui — GUI и CLI)

Универсальный fail-closed контур для замкнутой и полностью автономной торговли между орбитальными (и планетарными) станциями в разных звёздных системах (`A ↔ B` + автоматический перелёт на более выгодный маршрут через Spansh) на **любом грузовом корабле** с установленными **ADC** (улучшенный стыковочный компьютер) и **SCA** (ассистент суперкруиза). Поддерживается опциональный **Fuel Scoop** для дальних перелётов и заправки у звёзд.

## Основные точки входа и файлы

- **CLI-версия (без GUI / Tkinter)**: `Start-EDAPCli.cmd` / `edap_cli.py` (интерактивное консольное меню + прямые команды + `--json`)
- **GUI-лаунчер**: `Start-EDAPTradeLoop.cmd` / `edap_trade_loop.py`
- **Визуальный редактор сценариев**: `Start-EDAPScenarioEditor.cmd` / `trade_loop_editor.py`
- **Рабочая конфигурация маршрута**: `configs/trade_loop_route.json` (шаблон: `configs/trade_loop_route.example.json`, сохранённые сценарии: `configs/scenarios/*.json`)
- **Кэш рынков и чёрный список Spansh** (создаются автоматически): `configs/market_snapshots.json`, `configs/autonomous_route_blacklist.json`
- **Основные модули**:
  - `trade_loop_config.py`, `trade_loop_store.py`, `trade_loop_engine.py`, `trade_loop_live_adapter.py`
  - `autonomous_route_discovery.py` — поиск маршрутов Spansh и расчёт окупаемости перелёта
  - `ship_hud_runtime.py` — универсальные HUD-профили, PaddleOCR (`cyrillic_PP-OCRv5_mobile_rec`) + `rapidfuzz` Top-1 + Margin
  - `trade_loop_recorder.py` — сегментированная запись MP4 (15 мин, 20 ГБ квота, стоп < 10 ГБ, защита при ошибке)
  - `smooth_alignment_candidate.py`, `alignment_key_adapter.py`, `alignment_hold_adapter.py` — одновременное 3-осевое наведение (`Pitch + Yaw + Roll`)

---

## Реализованные возможности

1. **Динамическая мультитоварная торговля (`dynamic_trade`)**:
   - Автоматически выкупает до `max_commodities_per_leg` (по умолчанию до 6) самых выгодных легальных нередких товаров за плечо по актуальным ценам обеих станций с проверкой минимальной прибыли за круг (`min_cycle_profit`).
   - Все продажи и покупки выполняются в **одной открытой сессии рынка** с OCR-самокоррекцией строк и защитой от потерянного нажатия подтверждения.
   - Кэш рынков (`configs/market_snapshots.json`) сохраняется между перезапусками с проверкой TTL свежести (`market_cache_max_age_s`).
2. **Полностью автономный режим Spansh (`autonomous`)**:
   - После разгрузки оценивает орбитальные L-станции вокруг текущей системы через `POST https://spansh.co.uk/api/stations/search`.
   - Перелетает на новый маршрут только когда чистая выгода за горизонт циклов перекрывает упущенную прибыль на перелёт (`NetGain >= min_switch_net_gain` и рост `Cr/h >= min_switch_ratio`), либо сразу, если текущий маршрут исчерпался.
   - По прилёте проверяет реальный `Market.json`; если данные EDDN устарели и прибыль ниже порога — пара автоматически попадает в `configs/autonomous_route_blacklist.json` на cooldown.
3. **Заправка у звёзд (`fuel_scoop`)**:
   - Автоматическая дозаправка у звёзд классов `KGBFOAM`, если бак ниже `scoop_below_pct`, до целевого `scoop_target_pct`.
   - Жёсткие защиты: немедленный уход при `FlagsOverHeating`, контроле зоны исключения звезды и таймауте `max_scoop_seconds`.
4. **Планетарный взлёт, 3-осевое наведение и обход затенения**:
   - Взлёт с поверхности планеты (`FlagsLanded` → набор `>= 2.8 км` → выравнивание крена по горизонту → `Курс отхода` → SC).
   - Одновременное управление `Pitch + Yaw + Roll` с ситуативным креном, обход звёзд и затеняющих планет как в суперкруизе (5-полосный детектор баннера «Цель затенена» + пунктирный маркер), так и перед гиперпрыжком.
   - Защита от раннего газа в шлюзе при автозапуске (`Покинуть станцию / Ожидание в очереди / Автозапуск`).
5. **Надёжная сегментированная запись видео (`--record-video` / галочка в GUI и CLI)**:
   - **Фрагменты по 15 минут** (`session_0001.mp4`, `session_0002.mp4`, ... ~180–200 МБ каждый при 4 FPS / 1280px) с оверлеем нажатых клавиш и `keys.log` — при аварийном завершении под угрозой максимум последние 15 минут.
   - **Автоудаление самых старых фрагментов** при превышении лимита **20 ГБ** по папке `runs/trade-loop/`.
   - **Автоостановка записи** при остатке менее **10 ГБ** свободного места на диске (автопилот продолжает работу).
   - **Сохранение последних 2 фрагментов при ошибке автопилота** (до 30 минут до сбоя фиксируются в `error_preserved_videos.json` и защищены от последующего автоудаления по квоте).
   - **Непрерывная сквозная нумерация** при возобновлении сессии и повторных запусках (`.video_recorder_state.json`).

---

## Быстрый старт через CLI (рекомендуется для длительных прогонов)

Запуск интерактивного меню (работает без Tkinter):
```powershell
.\Start-EDAPCli.cmd
```

Прямые команды из PowerShell / CMD (добавьте `--json` к любой команде для машинного вывода):
```powershell
.\Start-EDAPCli.cmd status                                  # корабль, станция, трюм, топливо, баланс
.\Start-EDAPCli.cmd preflight                               # предполётная проверка [OK]/[FAIL]
.\Start-EDAPCli.cmd validate                                # строгая проверка JSON маршрута
.\Start-EDAPCli.cmd discover                                # поиск выгодных маршрутов Spansh
.\Start-EDAPCli.cmd simulate --cycles 3                     # офлайн-симуляция без игры
.\Start-EDAPCli.cmd config show                             # показать текущие настройки маршрута и видео
.\Start-EDAPCli.cmd config set --cycles 50 --autonomous on --fuel-scoop on --scoop-below 95 --record-video on
.\Start-EDAPCli.cmd runs --limit 10                         # последние запуски, прибыль и причины остановок
.\Start-EDAPCli.cmd inspect-run --latest --extract-frames 6 # полный разбор последнего запуска + 6 кадров до остановки
.\Start-EDAPCli.cmd videos                                  # статистика видео (квота 20 ГБ, место на диске, защищённые ошибки)
.\Start-EDAPCli.cmd stop --wait 10                          # мягко остановить активный фоновый live-запуск (CLI или GUI)
.\Start-EDAPCli.cmd test                                    # прогон эталонных офлайн-тестов + validate
.\Start-EDAPCli.cmd calibrate                               # калибровка HUD корабля (только чтение)
.\Start-EDAPCli.cmd reconcile --latest                      # сверка последнего чекпоинта с журналом
.\Start-EDAPCli.cmd config set-station-current A            # записать текущую станцию игры как Станцию A (или B)
.\Start-EDAPCli.cmd discover --apply 1                      # найти маршруты Spansh и применить топ-1 к конфигу
.\Start-EDAPCli.cmd run --cycles 1 --record-video --yes     # живой запуск 1 цикла (стоп: End, Ctrl+C или stop)
.\Start-EDAPCli.cmd run --cycles 1 --ndjson --yes           # потоковый NDJSON-вывод для агентов/автоматизации
.\Start-EDAPCli.cmd run --resume-latest --yes               # продолжить последний live-запуск
```

---

## Быстрый старт через GUI

1. **Подготовьте игру и корабль**:
   - Установите **ADC** и **SCA** (и опционально **Fuel Scoop** для автономных перелётов).
   - Раскладка `EDAP-Keyboard.4.2`, русский интерфейс HUD, Borderless (референс 2560×1600).
2. **Настройте маршрут** через `Start-EDAPScenarioEditor.cmd` (или через `Start-EDAPCli.cmd config set ...`):
   - Задайте станции `A ↔ B` (можно взять прямо из текущей игры или истории журнала), включите `dynamic_trade`, при желании `autonomous` и `fuel_scoop`, выберите `cargo_capacity: "auto"`.
3. **Проверьте до вылета**:
   - `Simulate Route (Offline)` → статус `COMPLETED`, прибыль положительная, трюм на финише `0`.
   - `Calibrate HUD (Live)` (для `panthermkii` и `type9` проверенные профили уже встроены).
   - `Preflight Check` → все пункты `ok: true`.
4. **Запустите 1 контролируемый цикл**, затем автономный режим:
   - В любой момент клавиша **`End`** (в игре), кнопка **STOP (End)** (в GUI) или **`Ctrl+C`** (в CLI) немедленно отпускает все клавиши, сбрасывает тягу в 0 и корректно закрывает видеофрагмент.
   - Если остановка произошла во время незавершённой транзакции (`UNCERTAIN_NEEDS_REVIEW`), выполните `reconcile` перед повторным запуском.

---

## Офлайн-тестирование (для разработчиков)

```powershell
.\venv\Scripts\python.exe -B -m unittest -q test_smooth_alignment_candidate test_behind_progress_holdtime test_trade_loop_system test_trade_loop_editor test_edap_archive_diagnostics
```
