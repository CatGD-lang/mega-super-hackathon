"""Headless-прогон браузерного harness'а tests/browser/site_shell.html.

Запуск (из корня репозитория, рядом должен работать статический сервер):

    python -m http.server 8000            # в отдельном терминале
    python tests/browser/run_site_shell.py

Скрипт открывает harness в headless Chrome, дожидается, пока страница сама
запишет отчёт в <pre id="result">, и печатает этот отчёт. Код возврата:
0 — PASS, 1 — FAIL (или страницу не удалось прочитать).

Путь к каталогу сайта можно переопределить: ?site=/путь/от/корня/репозитория/
(это же делает параметр --site у скрипта).
"""

from __future__ import annotations

import argparse
import html as html_lib
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile

CHROME_CANDIDATES = (
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    "/usr/bin/google-chrome",
    "/usr/bin/chromium",
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
)

REPO = pathlib.Path(__file__).resolve().parents[2]


def find_browser() -> str:
    for path in CHROME_CANDIDATES:
        if pathlib.Path(path).exists():
            return path
    for name in ("chrome", "google-chrome", "chromium", "msedge"):
        found = shutil.which(name)
        if found:
            return found
    raise SystemExit("не найден Chrome/Chromium/Edge; откройте harness в браузере вручную")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", default="http://localhost:8000",
                        help="адрес статического сервера (по умолчанию http://localhost:8000)")
    parser.add_argument("--site", default=None,
                        help="каталог сайта от корня репозитория, например /web/site/")
    parser.add_argument("--harness", default="site_shell.html",
                        help="имя HTML-проверки из tests/browser")
    parser.add_argument("--budget", default="60000",
                        help="бюджет виртуального времени Chrome в мс")
    parser.add_argument("--window-size", default="1280,900",
                        help="размер окна Chrome: ширина,высота")
    parser.add_argument("--keep-dom", action="store_true",
                        help="сохранить дамп DOM для разбора")
    args = parser.parse_args()

    url = args.base.rstrip("/") + "/tests/browser/" + args.harness
    if args.site:
        url += "?site=" + args.site

    profile = pathlib.Path(tempfile.mkdtemp(prefix="site-shell-profile-"))
    cmd = [
        find_browser(),
        "--headless=new",
        "--disable-gpu",
        "--no-first-run",
        "--window-size=" + args.window_size,
        "--user-data-dir=" + str(profile),
        "--virtual-time-budget=" + args.budget,
        "--dump-dom",
        url,
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                              errors="replace", timeout=600)
    finally:
        shutil.rmtree(profile, ignore_errors=True)

    if args.keep_dom:
        dump = pathlib.Path(tempfile.gettempdir()) / "site_shell_dom.html"
        dump.write_text(proc.stdout, encoding="utf-8")
        print("DOM:", dump, file=sys.stderr)

    match = re.search(r'<pre id="result">(.*?)</pre>', proc.stdout, re.S)
    if not match:
        print("не удалось прочитать отчёт из <pre id=\"result\">; "
              "проверьте, что сервер запущен из корня репозитория: " + url, file=sys.stderr)
        if proc.stderr:
            print(proc.stderr[:1000], file=sys.stderr)
        return 1

    report = html_lib.unescape(match.group(1))
    print(report)
    return 0 if report.startswith("PASS") else 1


if __name__ == "__main__":
    sys.exit(main())
