from __future__ import annotations

import argparse
import os
import sys
from contextlib import closing
from pathlib import Path

from dotenv import load_dotenv
from psycopg2.extras import RealDictCursor

from db import connect, init_db
from web_service import make_watch_token, watch_secret

BASE_DIR = Path(__file__).resolve().parent


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="Сгенерировать и сохранить shareable-ссылки /watch?id=...")
    parser.add_argument("--company", help="точное имя компании")
    parser.add_argument("--base-url", default=None)
    parser.add_argument("--force", action="store_true", help="перегенерировать токены даже если они уже есть")
    args = parser.parse_args(argv)

    if args.company is not None:
        args.company = args.company.strip() or None

    return args


def main(argv=None) -> int:
    args = parse_args(argv)
    load_dotenv(BASE_DIR / ".env", override=False)

    try:
        watch_secret()
    except RuntimeError as error:
        print(f"{error}. Добавь VIDEO_LINK_SECRET в .env", file=sys.stderr)
        return 2

    base_url = (args.base_url or os.environ.get("VIDEO_BASE_URL") or "http://localhost:8000").rstrip("/")
    init_db()

    with closing(connect()) as conn:
        conn.autocommit = True

        sql = """
            SELECT c.id, c.company_name, c.link_token, v.video_url
            FROM companies c
            JOIN videos v ON v.company_name = c.company_name
        """
        params = []

        if args.company:
            sql += " WHERE c.company_name = %s"
            params.append(args.company)

        sql += " ORDER BY c.id"

        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(sql, params)
            rows = cur.fetchall()

        if not rows:
            print("Компании с видео не найдены", file=sys.stderr)
            return 1

        for row in rows:
            token = row["link_token"]

            if not token or args.force:
                token = make_watch_token(row["id"])
                with conn.cursor() as cur:
                    cur.execute(
                        "UPDATE companies SET link_token = %s, updated_at = NOW() WHERE id = %s",
                        (token, row["id"]),
                    )
                action = "GENERATED"
            else:
                action = "EXISTS"

            print(f"{action}\t{row['company_name']}\t{base_url}/watch?id={token}", flush=True)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
