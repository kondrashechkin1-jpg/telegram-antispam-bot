# Telegram Antispam Bot

A minimal Telegram group antispam bot with safe dry-run mode.

## Railway configuration

Deploy this GitHub repository as a Railway service. Set:

- `BOT_TOKEN`: Telegram token from BotFather (keep secret).
- `DRY_RUN`: `true` initially. Set to `false` only after verifying logs.
- `ALLOWED_CHAT_ID`: ID of the test group. Initially set `0` to discover the ID in logs; with `0` the bot never moderates anything.

Start command: `python bot.py`

Send a message to the test group and check Railway logs for `Incoming chat ID`. Set `ALLOWED_CHAT_ID` to that number and redeploy. The bot skips administrators; test with a non-admin account. Give the bot permission to delete messages before disabling dry-run.

The starter filter matches a few obvious Russian spam phrases. It does not identify every spam message and may occasionally flag legitimate text. Inspect logs before enabling deletion.

## Подготовка смены модели OpenAI

Боту требуется PostgreSQL через `DATABASE_URL`. При запуске он добавляет в
`ai_request_budget` поля `model`, `reserved_micro` и `estimated_micro`.
Ниже описана конфигурация для будущего запуска. Пока оба режима ИИ выключены,
запросов к OpenAI нет. Даже при `DRY_RUN=true` включение `AI_SHADOW_ENABLED`
или `AI_MODERATION_ENABLED` с ключом может вызвать платные запросы.

| Переменная | Назначение |
|---|---|
| OPENAI_MODEL | По умолчанию gpt-5-nano. Второй вариант gpt-6-luna пока экспериментальный. |
| OPENAI_API_KEY | Ключ проекта с доступом к Models и Responses |
| OPENAI_OWNER_CHAT_ID | Положительный ID личного чата владельца, который уже начал диалог с ботом |
| OPENAI_LUNA_INPUT_USD_PER_MILLION | Подтверждённая стоимость миллиона входных токенов в USD |
| OPENAI_LUNA_OUTPUT_USD_PER_MILLION | Подтверждённая стоимость миллиона выходных токенов в USD |
| OPENAI_NANO_INPUT_USD_PER_MILLION | Изменяемая оценка для nano, по умолчанию 0.05 |
| OPENAI_NANO_OUTPUT_USD_PER_MILLION | Изменяемая оценка для nano, по умолчанию 0.40 |

**Статус проверки.** Доступ к официальному справочнику и тарифам из среды
разработки был заблокирован. Перед переключением проверьте [модели](https://developers.openai.com/api/docs/models)
и [тарифы](https://openai.com/api/pricing/). Для Luna нет встроенных цен.
Без двух положительных тарифов генерация Luna заблокирована. Цены из тестов
синтетические. Смена модели не переносит тарифы между моделями.

При включённом ИИ бот запрашивает GET /v1/models/{id} при старте и повторно
при обработке после истечения кеша (час при успехе, пять минут при ошибке).
Для этого нужны права на чтение метаданных. Совпадение ID проверяет видимость
модели. Поддержка POST /v1/responses, max_output_tokens=1200 и строгого
text.format типа json_schema требует отдельного подтверждения. Для Luna
параметр reasoning.effort=minimal исключён. Ответ должен содержать output_text
с тремя булевыми метками, confidence от 0 до 1 и строкой reason.
Проверки с имитациями не подтверждают работоспособность реальной модели.

При ошибке действует локальный фильтр. В личный чат уходит не более одного
уведомления за 15 минут на процесс, без текста сообщений и ключей. Без ID
владельца остаётся журнал. После HTTP 400/401/403/404/429 новые попытки
генерации приостанавливаются на пять минут.

Сохраняются общие лимиты по UTC в 100 запросов в сутки, 900 в месяц и
4.50 USD месячного резерва на обе модели вместе. Для каждого запроса
резервируем минимум 0.005 USD (также для прежних записей). Оценка входа
берёт размер JSON в байтах UTF-8 плюс 512 на служебные данные, выхода —
полный лимит 1200. При наличии usage записываем оценку по выданным счётчикам
в миллионных долях USD с округлением вверх, без скидки на кеш. Резерв может
увеличиться, но не освобождается при ошибках или более дешёвом ответе.
Это внутренний контроль, фактический счёт зависит от тарифов провайдера.

### Сравнение качества без запуска бота

В [evaluation/messages.jsonl](evaluation/messages.jsonl) находятся 100
синтетических примеров, по 20 на категорию. Для последующего сравнения
передавайте только message и visible_quote через одинаковый контекст обеим
моделям. Оставляйте id, category и expected вне запроса. Сравнивайте три
булевых поля отдельно, а также ложные обвинения и пропуски по категориям.
Для цитат различайте удаление без нарушения и намеренное продвижение.
Неоднозначные примеры требуют проверки владельцем до итоговой оценки.
Ошибки API считайте отдельно от качества классификации. Полное сравнение
двух моделей потребует 200 генераций без повторов, что превышает суточный лимит.

Автономный запуск проверок в виртуальном окружении

```sh
python -m pip install -r requirements-test.txt
python -m pytest -q -W error
```
