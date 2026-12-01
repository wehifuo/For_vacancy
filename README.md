# Magento Cart Agent

AI browser agent: Playwright запускает Chrome, Browser-Use подключается по CDP, DeepSeek управляет браузером.

## Установка

```bash
cd Task
./venv/bin/pip install -r requirements.txt
```

Для Chrome:

```text
--channel chrome
```

## Env

Создать `.env`:

```dotenv
DEEPSEEK_API_KEY=...
MAGENTO_CHANNEL=chrome
MAGENTO_MODEL=deepseek-flash
```

## URL

`urls.txt` — один URL на строку, `#` — комментарий.

```text
https://www.example-magento-shop.de/
```

## Запуск

Проверка Chrome/CDP:

```bash
./venv/bin/python magento_cart_agent.py --urls urls.txt --channel chrome --headless --cdp-port 0 --probe-only
```

Проверка detection и корзины без LLM:

```bash
./venv/bin/python magento_cart_agent.py --urls urls.txt --channel chrome --headless --cdp-port 0 --cart-check
```

Все URL из `urls.txt`:

```bash
./venv/bin/python magento_cart_agent.py --urls urls.txt --channel chrome --headless --cdp-port 0 --max-steps 50 --timeout 300
```

Остановиться после первого успешного checkout:

```bash
./venv/bin/python magento_cart_agent.py --urls urls.txt --channel chrome --headless --cdp-port 0 --stop-on-success --max-steps 50 --timeout 300
```

Один URL для отладки:

```bash
./venv/bin/python magento_cart_agent.py --urls urls.txt --channel chrome --headless --cdp-port 0 --smoke-test --max-steps 50 --timeout 300
```

## Результаты

По умолчанию пишется `results.json`:

```json
{
  "url": "...",
  "final_url": "...",
  "platform": "Magento",
  "cloudflare": false,
  "status": "success",
  "agent_success": true,
  "cart": {
    "found": true,
    "in_cart": true,
    "summary_count": 1
  },
  "screenshot": "checkout_screenshots/01_shop.de.png"
}
```

Статусы:

```text
success
blocked
non_magento
cart_not_verified
checkout_not_reached
failed
```

Скриншоты checkout сохраняются в `checkout_screenshots/`.

## Файлы

| Файл | Роль |
|---|---|
| `magento_cart_agent.py` | агент, CDP, tool, CLI |
| `js_snippets.py` | JS-скрипты |
| `agent_prompt.txt` | prompt агента |
| `urls.txt` | входные URL |
| `results.json` | результаты запуска |
| `checkout_screenshots/` | скриншоты checkout |
| `previous_tasks/` | предыдущие задания |
