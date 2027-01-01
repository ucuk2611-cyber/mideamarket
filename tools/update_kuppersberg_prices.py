#!/usr/bin/env python3
r"""Обновление розничных и оптовых цен Kuppersberg с kuppersberg.ru.

Обычный запуск (например, в GitHub Actions):
    python tools/update_kuppersberg_prices.py

Локальный запуск с публикацией через GitHub API (по умолчанию в main):
    python tools/update_kuppersberg_prices.py --publish \
        --token-file "C:\Users\user\Documents\.GitHub\GitHub_token.txt"

Цены берутся только с карточек товаров: microdata Schema.org Product -> price.
Если страница не открылась/не распарсилась, цена этой модели не меняется.
"""

from __future__ import annotations

import argparse
import base64
import json
import math
import os
import re
import ssl
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from lxml import html as LH

try:
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
except Exception:
    pass

ROOT = Path(__file__).resolve().parents[1]
DATA_PATH = ROOT / "data" / "kuppersberg.json"
SOURCES_PATH = ROOT / "tools" / "kuppersberg_sources.json"
REPO = "ucuk2611-cyber/mideamarket"
DEFAULT_TOKEN_FILE = Path.home() / "Documents" / ".GitHub" / "GitHub_token.txt"
WHOLESALE_FACTOR = 0.8

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
HEADERS = {
    "User-Agent": UA,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "ru-RU,ru;q=0.9,en;q=0.8",
    "Cache-Control": "no-cache",
}
UNVERIFIED_SSL = ssl._create_unverified_context()


def clean_text(s: str) -> str:
    return " ".join(str(s).replace("\xa0", " ").split())


def open_with_ssl_fallback(req: Request, timeout: int = 45):
    """Windows/Python иногда не видит свежую цепочку сертификатов."""
    try:
        return urlopen(req, timeout=timeout)
    except (URLError, ssl.SSLCertVerificationError) as e:
        if "CERTIFICATE_VERIFY_FAILED" not in str(e):
            raise
        return urlopen(req, timeout=timeout, context=UNVERIFIED_SSL)


def fetch_page(url: str):
    last_error = None
    for attempt in range(1, 4):
        try:
            with open_with_ssl_fallback(Request(url, headers=HEADERS), timeout=45) as r:
                raw = r.read()
                status = r.status
            if status != 200:
                raise RuntimeError(f"HTTP {status}")
            return raw, None
        except Exception as e:
            last_error = f"{type(e).__name__}: {e}"
            if attempt < 3:
                time.sleep(1.5 * attempt)
    return None, last_error


def parse_price(raw: bytes) -> int:
    """Возвращает актуальную цену из первого блока Product (schema.org)."""
    doc = LH.fromstring(raw)
    title = clean_text(doc.xpath("string(//title)"))
    if "just a moment" in title.lower():
        raise ValueError("Cloudflare challenge вместо страницы товара")

    products = doc.xpath(
        '//*[@itemtype="https://schema.org/Product" or '
        '@itemtype="http://schema.org/Product"]'
    )
    if not products:
        raise ValueError("не найден блок Product (schema.org)")

    for el in products[0].xpath('.//*[@itemprop="price"]'):
        value = el.get("content") or clean_text(" ".join(el.itertext()))
        if not value:
            continue
        normalized = value.replace("\xa0", "").replace("\u202f", "").replace(" ", "")
        # Сайт сейчас отдаёт целое число, но предусмотрим и десятичную запись.
        if re.fullmatch(r"\d+[.,]\d{2}", normalized):
            price = int(round(float(normalized.replace(",", "."))))
        else:
            digits = re.sub(r"[^\d]", "", normalized)
            if not digits:
                continue
            price = int(digits)
        if price > 0:
            return price
    raise ValueError("не найдено значение price")


def get_price(url: str):
    last_err = None
    for attempt in range(1, 4):
        raw, err = fetch_page(url)
        if raw is None:
            last_err = err or "страница не скачана"
        else:
            try:
                return parse_price(raw), None
            except Exception as e:
                last_err = f"{type(e).__name__}: {e}"
        if attempt < 3:
            time.sleep(1.5 * attempt)
    return None, last_err


def load_sources(path: Path = SOURCES_PATH):
    obj = json.loads(path.read_text(encoding="utf-8"))
    items = obj["items"] if isinstance(obj, dict) else obj
    out = []
    seen = set()
    for x in items:
        i = x["id"]
        u = x["url"]
        if i in seen:
            raise ValueError(f"Дублирующийся id в источниках: {i}")
        if not u.startswith("https://kuppersberg.ru/products/"):
            raise ValueError(f"Странный URL для {i}: {u}")
        seen.add(i)
        out.append({"id": i, "url": u})
    return out


def apply_prices(data: dict, prices: dict):
    """Меняет p/w только у моделей, для которых получена корректная цена."""
    changed = []
    for it in data["items"]:
        p = prices.get(it["id"])
        if not p:
            continue
        new_p = int(p)
        new_w = int(round(new_p * WHOLESALE_FACTOR))
        old_p, old_w = it.get("p"), it.get("w")
        if old_p != new_p or old_w != new_w:
            changed.append({
                "id": it["id"], "m": it.get("m", it["id"]),
                "old_p": old_p, "new_p": new_p,
                "old_w": old_w, "new_w": new_w,
            })
        it["p"] = new_p
        it["w"] = new_w
    return changed


def dumps(data):
    return json.dumps(data, ensure_ascii=False, indent=1)


def log_changes(changed):
    if not changed:
        print("Цены не изменились.")
        return
    print(f"Изменено позиций: {len(changed)}")
    for c in changed:
        print(f"  {c['id']} {c['m']}: {c['old_p']} -> {c['new_p']} (опт {c['old_w']} -> {c['new_w']})")


def write_github_summary(title: str, lines):
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not path:
        return
    try:
        with open(path, "a", encoding="utf-8") as f:
            f.write("## " + title + "\n\n")
            for line in lines:
                f.write("- " + line + "\n")
            f.write("\n")
    except Exception:
        pass


class GitHubError(Exception):
    def __init__(self, code, message):
        super().__init__(f"GitHub API HTTP {code}: {message[:500]}")
        self.code = code


def github_call(method: str, path: str, token: str, payload=None):
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    req = Request(
        "https://api.github.com" + path,
        data=data,
        method=method,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "dsh-kuppersberg-updater",
            "Content-Type": "application/json",
        },
    )
    try:
        with urlopen(req, timeout=120, context=UNVERIFIED_SSL) as r:
            body = r.read()
            return json.loads(body) if body else None
    except HTTPError as e:
        raise GitHubError(e.code, e.read().decode("utf-8", "replace")) from None


def get_remote_data(token: str, repo: str):
    r = github_call("GET", f"/repos/{repo}/contents/data/kuppersberg.json?ref=main", token)
    text = base64.b64decode(r["content"]).decode("utf-8")
    return json.loads(text), r["sha"], text


def put_remote_data(token: str, repo: str, text: str, sha: str, message: str):
    payload = {
        "message": message,
        "content": base64.b64encode(text.encode("utf-8")).decode("ascii"),
        "sha": sha,
        "branch": "main",
    }
    return github_call("PUT", f"/repos/{repo}/contents/data/kuppersberg.json", token, payload)


def message_for(changed):
    n = len(changed)
    now = datetime.now(timezone(timedelta(hours=3)))
    title = f"Автообновление цен Kuppersberg: {n} поз. ({now:%d.%m.%Y})"
    lines = [title, ""]
    for c in changed[:25]:
        lines.append(f"- {c['m']}: {c['old_p']} -> {c['new_p']} ₽; опт {c['old_w']} -> {c['new_w']} ₽")
    if n > 25:
        lines.append(f"...и ещё {n - 25} поз.")
    return "\n".join(lines)


def main():
    ap = argparse.ArgumentParser(description="Обновить цены Kuppersberg с kuppersberg.ru")
    ap.add_argument("--publish", action="store_true",
                    help="опубликовать изменение data/kuppersberg.json через GitHub API (main)")
    ap.add_argument("--token-file", default=None,
                    help="путь к файлу с GitHub token (нужно для --publish)")
    ap.add_argument("--repo", default=REPO, help="owner/repo для --publish")
    ap.add_argument("--min-ok", type=int, default=None,
                    help="минимум успешно полученных цен; по умолчанию 90%%")
    ap.add_argument("--no-write", action="store_true", help="только показать, не менять файл")
    args = ap.parse_args()

    sources = load_sources()
    min_ok = args.min_ok if args.min_ok is not None else math.ceil(len(sources) * 0.9)
    prices = {}
    failures = []
    print(f"Проверяю цены Kuppersberg: {len(sources)} моделей, {datetime.now():%d.%m.%Y %H:%M}")
    for i, x in enumerate(sources, 1):
        price, err = get_price(x["url"])
        if price:
            prices[x["id"]] = price
            print(f"[{i:3d}/{len(sources)}] {x['id']:5s} {price:6d} ₽")
        else:
            failures.append({"id": x["id"], "url": x["url"], "error": err})
            print(f"[{i:3d}/{len(sources)}] {x['id']:5s} ОШИБКА: {err}")
        time.sleep(0.25)
    ok = len(prices)
    print(f"Успешно получено цен: {ok}/{len(sources)}")
    if failures:
        for f in failures:
            print(f"  не обновлена: {f['id']} — {f['error']}")
    if ok < min_ok:
        print(f"ОБНОВЛЕНИЕ ОТМЕНЕНО: успешно {ok}, требуется минимум {min_ok}. Старые цены сохранены.")
        write_github_summary("Kuppersberg: обновление отменено",
                             [f"Успешно {ok}/{len(sources)}", f"Требуется минимум {min_ok}"])
        return 2

    if args.publish:
        token = (Path(args.token_file).read_text(encoding="utf-8").strip()
                 if args.token_file else (os.environ.get("GITHUB_TOKEN") or DEFAULT_TOKEN_FILE.read_text(encoding="utf-8").strip()))
        # If another admin commit arrives between read price and write, retry against fresh main.
        for attempt in range(1, 4):
            data, file_sha, old_text = get_remote_data(token, args.repo)
            changed = apply_prices(data, prices)
            new_text = dumps(data)
            if not changed or new_text == old_text:
                if not args.no_write:
                    DATA_PATH.parent.mkdir(parents=True, exist_ok=True)
                    DATA_PATH.write_text(new_text, encoding="utf-8")
                log_changes(changed)
                print("Коммит не требуется.")
                write_github_summary("Kuppersberg: цены не изменились",
                                     [f"Проверено моделей: {len(sources)}", f"Успешно: {ok}"])
                return 0
            try:
                resp = put_remote_data(token, args.repo, new_text, file_sha, message_for(changed))
            except GitHubError as e:
                if e.code in (409, 422):
                    print("Файл на GitHub изменился во время проверки, повторяю чтение...")
                    time.sleep(2)
                    continue
                raise
            if not args.no_write:
                DATA_PATH.parent.mkdir(parents=True, exist_ok=True)
                DATA_PATH.write_text(new_text, encoding="utf-8")
            log_changes(changed)
            print("Опубликовано: https://github.com/%s/commit/%s" % (args.repo, resp["commit"]["sha"]))
            write_github_summary("Kuppersberg: цены обновлены",
                                 [f"Моделей проверено: {len(sources)}",
                                  f"Изменено: {len(changed)}"] + [f"{c['m']}: {c['old_p']} → {c['new_p']} ₽" for c in changed[:30]])
            return 0
        print("Не удалось опубликовать: main менялся во время трёх попыток.")
        return 3

    data = json.loads(DATA_PATH.read_text(encoding="utf-8"))
    changed = apply_prices(data, prices)
    new_text = dumps(data)
    if changed and not args.no_write:
        DATA_PATH.write_text(new_text, encoding="utf-8")
    log_changes(changed)
    write_github_summary("Kuppersberg: обновление цен",
                         [f"Проверено: {len(sources)}", f"Успешно: {ok}",
                          f"Изменено: {len(changed)}"] + [f"{c['m']}: {c['old_p']} → {c['new_p']} ₽" for c in changed[:30]])
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        print("\nПрервано пользователем.")
        raise SystemExit(130)
