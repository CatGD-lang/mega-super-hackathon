"""Веб-дашборд Phylax Chat Manager: статика сайта + read-only API над БД бота.

Пакет сознательно не тянет aiogram: нужен только aiosqlite и FastAPI
(см. ``web/requirements.txt``). Статика лежит в ``web/site/`` без правок.
"""
