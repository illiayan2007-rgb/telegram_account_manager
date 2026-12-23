# Telegram Account Manager

Десктопное Windows-приложение для управления парком Telegram-аккаунтов:
добавление и авторизация, прокси, анкеты и 2FA, «прогрев» (возраст аккаунтов),
контактные очереди, вступление в группы, AI-диалоги, автопилот и резервные копии.
Интерфейс — на Tkinter, всё работает локально на вашем компьютере.

Версия приложения: **15.85** (см. `app_version.json`).

## Как это работает

```
START.vbs → launcher.pyw — .venv, зависимости, локальные обновления, single-instance
                │
                ▼
main.py — окно Tkinter и App: аккаунты, прокси, анкеты, 2FA, очереди, автопилот
   ├── core.py         — Telethon-клиенты, прокси-маршруты, авторизация, 2FA
   ├── config.py       — настройки, каталоги стран, генерация профилей, API-профили
   ├── integrations/   — планировщик, очереди, AI-диалоги, Google Sheets, метрики
   ├── tam/            — чистые правила (domain) и SQLite-хранилище (adapters)
   └── local_updater.py — проверка manifest и контрольных сумм, установка ZIP, откат
                │
                ├── Telegram API (Telethon, MTProto через SOCKS/HTTP-прокси)
                ├── SQLite: manager.db
                └── sessions/, config.json, logs/, backups/
```

- **Аккаунты и сессии** — добавление вручную (код из Telegram + 2FA), импорт
  `.session`-файлов, импорт TData из Telegram Desktop (опциональный `opentele`),
  папки/статусы, проверка здоровья, карантин и восстановление.
- **Прокси** — добавление и импорт списков, проверка доступности, привязка к
  аккаунтам, ротация, проверка соответствия GEO и реального IP-маршрута.
- **Анкеты и 2FA** — автоматическая установка имени, BIO, аватара и `@username`
  из `profile_packs/` и `avatars/`, безопасная установка облачного пароля 2FA.
- **Жизненный цикл («прогрев»)** — возраст аккаунта считается по реальному
  времени, этапы адаптации, суточные лимиты и паузы задаются в настройках.
- **Очереди и автопилот** — контактная очередь, вступление в группы, чтение
  групп, AI-диалоги; планировщик распределяет задачи внутри рабочего окна,
  соблюдая кулдауны и защиту от FloodWait (единое правило `outbound`).
- **AI** — OpenRouter FREE, локальная Ollama или платный fallback;
  учёт стоимости запросов (`integrations/ai_cost_router.py`).
- **Дополнительно** — синхронизация с Google Sheets, снапшоты состояния,
  аудит-лог, автобэкапы, центр обновлений, блокировка входа паролем
  (PBKDF2-SHA256; пароль по умолчанию `192837465`, меняется в настройках).

## Как запускается

Дважды нажмите **`START.vbs`** в папке программы — консоль не открывается.
Launcher сам создаст `.venv`, проверит и при необходимости установит
зависимости, затем откроет окно входа и основной интерфейс. Ярлык
`Telegram Account Manager` с иконкой `app.ico` создаётся автоматически.

> `START_DIAGNOSTIC.bat` нужен только для диагностики запуска.
> Ошибки пишутся в `logs/startup.log` и `logs/app.log`.

### Установка с нуля

Нужен Windows 10/11 и Python 3.11+.

```bat
git clone https://github.com/<вы>/telegram_account_manager.git
cd telegram_account_manager
START.vbs
```

`START.vbs` / `launcher.pyw` сами создадут `.venv` и установят зависимости из
`requirements.txt` (и `requirements-tdata.txt`, если файл есть). Вручную:

```bat
py -3.11 -m venv .venv
.venv\Scripts\pip install -r requirements.txt
```

Для импорта TData дополнительно нужен `opentele` из `requirements-tdata.txt`.

### Настройки

Постоянные правила автоматизации — в **⚙️ Настройки программы**: рабочее окно
автопилота, сроки оформления анкет и 2FA, контакты и их лимиты, проверки,
адаптация, AI, прокси, резервные копии и защита запуска. Разовые действия для
конкретных аккаунтов — в **«Управление выбранными…»**. Все изменения
сохраняются в `config.json` и `manager.db` (в git не входят).

## Структура проекта

```
telegram_account_manager/
├── START.vbs                  # точка входа (запускает launcher без консоли)
├── START_DIAGNOSTIC.bat       # запуск с диагностикой
├── launcher.pyw               # .venv, зависимости, обновления, single-instance, ярлык
├── main.py                    # окно Tkinter и сценарии приложения (App)
├── core.py                    # Telethon: авторизация, прокси, 2FA, работа с сессиями
├── config.py                  # настройки, GEO-каталог, генерация профилей, API-профили
├── local_updater.py           # локальные обновления из UPDATE/ с откатом
├── restart_helper.pyw         # перезапуск приложения после обновления
├── integrations/              # планировщик, очереди контактов/групп, AI, Sheets, метрики
├── tam/                       # domain/ (правила) и adapters/storage.py (SQLite, бэкапы)
├── profile_packs/             # готовые тексты анкет по GEO
├── avatars/                   # фото для анкет: avatars/<GEO>/male|female
├── country_catalog.json       # справочник стран и кодов
├── tests/test_golden.py       # golden-тесты правил и очередей
├── test_mechanics.py          # проверки хранилища/жизненного цикла/прокси
├── requirements.txt           # Telethon, PySocks, python-socks, Pillow, openpyxl, ...
├── requirements-tdata.txt     # опционально: opentele для импорта TData
├── README.md                  # это описание
├── README_RU.md               # подробное руководство пользователя
└── (не в git) .venv/, config.json, manager.db, sessions/, logs/, backups/
```

## Тесты

```bat
.venv\Scripts\python.exe -m unittest test_mechanics -v
.venv\Scripts\python.exe -m unittest discover -s tests -v
```

## Важно про безопасность

- `sessions/` — это **полный доступ к вашим Telegram-аккаунтам**. Папка исключена
  из git и не должна покидать компьютер.
- `config.json`, `manager.db`, `logs/`, `backups/` содержат рабочие данные
  (аккаунты, прокси, настройки) и тоже не входят в репозиторий.
- Пароль входа хранится только в виде PBKDF2-хеша с солью, открытым текстом
  нигде не сохраняется.
- Приложение не отправляет данные на сторонние серверы, кроме выбранных вами
  Telegram API, прокси, AI-провайдера и Google Sheets (если включено).

## Обновление

В корне есть папка **`UPDATE`**. ZIP-пакет обновления кладётся туда без
распаковки; при следующем запуске launcher проверит manifest и контрольные
суммы, сделает точку отката (`backups/update_rollback_last.zip`), применит
обновление и проверит импорт модулей. При ошибке файлы автоматически
восстанавливаются. Пользовательские данные (`manager.db`, `config.json`,
`sessions/`, `logs/`, `backups/`, `avatars/`, `profile_packs/`) не
перезаписываются.
