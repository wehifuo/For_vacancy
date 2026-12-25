# Запуск

## 1. Зависимости

```bash
cd Task
python3 -m venv venv
./venv/bin/pip install -r requirements.txt
```

## 2. QWFV extension

```bash
mkdir -p extensions
curl -L -o /tmp/qwfv.zip https://download.qaddress.com/test/qwfv-integration-chrome-extension-1.0.0.zip
unzip -q /tmp/qwfv.zip -d extensions
test -f extensions/manifest.json
```

Если `manifest.json` лежит во вложенной папке — это тоже поддерживается.

## 3. Env

```bash
cp .env.example .env
```

Заполнить в `.env`:

```text
DEEPSEEK_API_KEY
DB_HOST
DB_PORT
DB_NAME
DB_USER
DB_PASSWORD
SERVER_URL
```

## 4. PostgreSQL + web-сервис

Из корня `Task/`:

```bash
docker compose -p task up -d --build
```

`-p task` нужен, чтобы использовать существующий volume с БД.

Проверка:

```bash
curl 'http://127.0.0.1:8000/get_video_url?company_name=ACME%20GmbH'
```

## 5. Запуск Task 5

Одна компания:

```bash
./venv/bin/python capture_address_video.py --company "nutrimmun GmbH"
```

Первые N компаний:

```bash
./venv/bin/python capture_address_video.py --limit 1
```

Все компании без видео, остановиться после первого успеха:

```bash
./venv/bin/python capture_address_video.py --stop-on-first
```

Все домены из списка Task 5 пакетно:

```bash
./venv/bin/python run_domains.py
```

Чистый Chrome-профиль:

```bash
./venv/bin/python capture_address_video.py --fresh-profile
```

Без загрузки видео:

```bash
./venv/bin/python capture_address_video.py --company "nutrimmun GmbH" --skip-upload
```

Нужен headed-браузер с доступным display.

## 6. Результат

```bash
cat address_results.json
ls -lh address_videos/
```

Проверка БД:

```bash
docker exec task-db-1 psql -U video_user -d videos \
  -c "select company_name,status,postcode,city,street,house_no from companies;"
```

## Task 6

Секрет для ссылок хранится в `.env`:

```dotenv
VIDEO_LINK_SECRET=<длинная случайная строка>
VIDEO_BASE_URL=http://127.0.0.1:8000
```

Пересобрать и запустить стек:

```bash
docker compose -p task up -d --build
```

Сгенерировать ссылки `/watch?id=...`:

```bash
docker compose -p task exec web python make_video_links.py
```

Или локально:

```bash
./venv/bin/python make_video_links.py
```

Проверка страницы:

```bash
curl -i 'http://127.0.0.1:8000/watch?id=<token>'
```

## Task 4

```bash
./venv/bin/python magento_cart_agent.py --urls urls.txt --channel chrome --headless --cdp-port 0 --max-steps 50 --timeout 300
```
