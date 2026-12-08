# TelegramParser

Скрипт на Telethon: собирает сообщения выбранного пользователя из чата Telegram в текстовые файлы (`database/<user_id>.txt`), а `analyze.py` прогоняет их через Groq API.

## Установка

```bash
pip install -r requirements.txt
```

## Настройка

Ключи не хранятся в коде — задай переменные окружения.

```bash
# Telegram: https://my.telegram.org -> API development tools
export TG_API_ID=12345
export TG_API_HASH="your_api_hash"

# Только для analyze.py: https://console.groq.com
export GROQ_API_KEY="gsk_..."
```

## Запуск

```bash
python parser.py     # вход в аккаунт (номер или QR), сбор сообщений
python analyze.py    # анализ собранного
```

## Важно

- Сессия Telegram (`~/.telegram_parser/`) даёт полный доступ к аккаунту — никогда не публикуй её.
- Папка `database/` и логи исключены через `.gitignore`.
- Используй только для чатов, где у тебя есть право собирать такие данные, и соблюдай правила Telegram.
- Парсер собирает сообщения конкретного человека, то есть персональные данные. Проект задуман для модерации своих чатов; не публикуй собранное и не выкладывай примеры с реальными людьми.
- `analyze.py` отправляет тексты сообщений во внешний сервис Groq. Не запускай его на данных, которые нельзя передавать третьим лицам.
- QR для входа временно сохраняется в `TG_QR_PATH` (по умолчанию `/storage/emulated/0/Download/tg_qr.png`) и удаляется после входа.
