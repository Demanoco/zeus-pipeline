# Совместимость S3-хранилищ

## Симптом
Все книги проходили полный цикл (авторизация → viewer → скачивание страниц → OCR),
но финальный шаг падал 100%:

```
botocore.exceptions.ClientError: An error occurred (XAmzContentSHA256Mismatch)
when calling the PutObject operation: None
```

UI показывал: «Ошибка / Сбой загрузки в S3». PDF оставались в `downloads/`
с записью `is_local: true` в `completed_books.json`.

## Причина
botocore ≥ 1.36 (на сервере 1.40.24) по умолчанию включает
`request_checksum_calculation="when_supported"` — клиент добавляет
`x-amz-checksum-crc32` и aws-chunked фрейминг тела запроса. Beget S3
(`s3.ru1.storage.beget.cloud`) это не поддерживает и отклоняет PutObject
с `XAmzContentSHA256Mismatch`.

## Доказательство (эксперимент на сервере, до деплоя)
Тест на 25 КБ объекте, venv-скрипт `/tmp/zeus_s3_exp.py`:
- старый конфиг `BotocoreConfig(signature_version='s3v4')` → FAIL (XAmzContentSHA256Mismatch)
- новый конфиг с `when_required` → OK
- presigned GET на загруженный объект → HTTP 200, байты совпадают

## Фикс
`get_s3_client()` (единственная фабрика клиента для upload + presign):

```python
botocore_config = BotocoreConfig(
    signature_version='s3v4',
    request_checksum_calculation='when_required',
    response_checksum_validation='when_required'
)
```

Плюс startup-лог активной конфигурации («S3 config active: …»), чтобы
деплой был проверяем без SSH.

## Деплой (2026-09-04 21:00 UTC+3)
1. `systemctl stop zeus` (очередь пуста — проверено по журналу)
2. Бэкап: `zeus_factory.py.bak-20260905-000051` (ничего не удалялось)
3. Загрузка файла → `python -m py_compile` гейт → OK
4. `.env` → `root:root 600` (было world-readable с живыми ключами S3)
5. 4 застрявших PDF (38–47 МБ) загружены в S3 скриптом, импортирующим
   `get_s3_client` из задеплоенного модуля; каждый проверен `head_object`
   по Content-Length; `completed_books.json` обновлён при остановленном
   сервисе (гонки с in-memory dict нет)
6. `systemctl start zeus` → активен, конфиг-лог на месте
7. Контрольный presigned GET на реальном PDF: HTTP 200, `%PDF-1.7`, 38 МБ

## В этот коммит также входит viewer-фикс (2026-09-02/04)
- `_find_present` — цепочка presence-локаторов без падения на первом таймауте
- повторная авторизация in-place, если /viewer редиректит на /login
- фоллбэк чтения `total_pages` из Knockout-инпута `cur_page_total` через JS
  (атрибута `value=` в статическом HTML нет)

## Follow-ups (не в этом патче)
- пин `boto3==1.40.24`/`botocore==1.40.24` в requirements + ChromeDriver
- атомарная запись `completed_books.json` (temp + os.replace)
- `/healthz` c версией конфига; валидация хоста urait.ru в /add_tasks (SSRF);
  `textContent` вместо `innerHTML` для book_title в UI (XSS)
