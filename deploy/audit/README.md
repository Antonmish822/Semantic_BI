# Ежедневный аудит

Worker запускается отдельно от loader и monitor. Требуются Python 3.13,
зависимости проекта и native CCCR из штатного окружения. Worker использует
валидаторы и проекцию loader из того же checkout. Конфигурация и бюджет
хранятся вне Git. Webhook берётся из закрытого JSON с ключом
`BITRIX24_WEBHOOK_URL`. Пути к checkpoint, архиву и mapping задаются явно.

Пример структуры закрытой конфигурации YAML

```yaml
loader_config: /private/loader.yaml
checkpoint: /state/state.sqlite3
loader_status: /state/status.json
archive: /archive/events.zip
registry: /app/mappings/bitrix24/registry.json
schemas: /app/mappings/bitrix24
webhook_config: /private/webhook.json
report_dir: /audit/reports
private_dir: /audit/private
daily_limit: 200
rate: 2
sample_size: 30
hour_utc: 4
```

Ручной запуск из корня Semantic_BI

```bash
./.venv/bin/python -m pipelines.bitrix24.audit --config /private/audit.yaml --once
```

Для systemd user создайте oneshot service с WorkingDirectory на checkout,
ExecStart на абсолютный путь к Python и приведённую команду. Timer задайте
`OnCalendar=*-*-* 04:00:00 UTC` и `Persistent=true`. Для запуска без
входа пользователя включите linger через loginctl. Настройте
`AUDIT_REPORT_DIR` у monitor и подключите только каталог отчётов read-only.
Закрытая конфигурация и SQLite бюджета доступны только worker.

Проверка и остановка расписания

```bash
systemctl --user list-timers semantic-bi-daily-audit.timer
systemctl --user status semantic-bi-daily-audit.service
systemctl --user disable --now semantic-bi-daily-audit.timer
systemctl --user stop semantic-bi-daily-audit.service
```

Для отката monitor остановите новый контейнер и запустите сохранённый
контейнер с прежним образом и mounts. Отчёты и бюджет сохраните.
GraphDB и checkpoint при откате не изменяются.

## VPS semantic_bi

На VPS worker запускается пользовательским таймером
`semantic-bi-daily-audit.timer` в 04:00 UTC. Для пользователя включён
linger. Сервис `semantic-bi-daily-audit.service` вызывает закрытый
`audit/run-audit.sh` из каталога подготовки cutover. Скрипт запускает
одноразовый контейнер из опубликованного loader-образа с командой
`python -m pipelines.bitrix24.audit --config /run/secrets/audit_config --once`.
Checkpoint и архив подключены только для чтения. Отчёты и SQLite бюджета
хранятся в отдельных закрытых каталогах.

```bash
systemctl --user list-timers semantic-bi-daily-audit.timer
systemctl --user show semantic-bi-daily-audit.service -p Result -p ExecMainStatus
journalctl --user -u semantic-bi-daily-audit.service --no-pager -n 30
```

Для остановки расписания используйте
`systemctl --user disable --now semantic-bi-daily-audit.timer`.
Monitor получает каталог отчётов через `compose.audit-monitor.yaml`
вместе с конфигурацией cutover и обновления monitor. Сохраняйте этот
override при пересоздании monitor.
