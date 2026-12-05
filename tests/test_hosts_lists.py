"""Host-файлы из filters/: разбор и слияние с чёрным списком."""

from __future__ import annotations

from pathlib import Path

import pytest

from app.analysis.lists import FILTERS_DIR, load_hosts_domains, load_link_lists


def test_hosts_parser_reads_redirects_and_skips_localhost(tmp_path: Path) -> None:
    porn = tmp_path / "extensions" / "porn" / "demo"
    porn.mkdir(parents=True)
    (porn / "hosts").write_text(
        "\n".join(
            [
                "# комментарий",
                "0.0.0.0 a.example.org",
                "127.0.0.1 b.example.org",
                "::1 localhost",
                "255.255.255.255 broadcasthost",
                "0.0.0.0 www.c.example.org",
                "0.0.0.0 d.example.org лишний хвост",
                "",
            ]
        ),
        encoding="utf-8",
    )

    gambling = tmp_path / "extensions" / "gambling" / "demo"
    gambling.mkdir(parents=True)
    (gambling / "hosts").write_text("0.0.0.0 bet.example.org\n", encoding="utf-8")

    fakenews = tmp_path / "extensions" / "fakenews"
    fakenews.mkdir(parents=True)
    (fakenews / "hosts").write_text("0.0.0.0 news.example.org\n", encoding="utf-8")

    assert load_hosts_domains(tmp_path) == frozenset(
        {
            "a.example.org",
            "b.example.org",
            "c.example.org",
            "d.example.org",
            "bet.example.org",
            "news.example.org",
        }
    )


def test_blocked_sites_parser_accepts_urls_and_bare_hosts(tmp_path: Path) -> None:
    (tmp_path / "blocked-sites.txt").write_text(
        "\n".join(
            [
                "# комментарий",
                "http://e.example.org/video",
                "f.example.org",
                "https://www.g.example.org/watch?v=1",
                "не домен",
            ]
        ),
        encoding="utf-8",
    )

    assert load_hosts_domains(tmp_path) == frozenset(
        {"e.example.org", "f.example.org", "g.example.org"}
    )


def test_missing_filters_dir_is_not_an_error(tmp_path: Path) -> None:
    assert load_hosts_domains(tmp_path) == frozenset()


def test_local_filters_are_merged_into_deny_list() -> None:
    if not FILTERS_DIR.is_dir():
        pytest.skip("локальная папка filters/ отсутствует")

    lists = load_link_lists()

    # Домен есть только в filters/extensions/porn/tiuxo/hosts.
    assert "002.pinknotora.net" in lists.deny_domains
    # Домен есть и в blocked-sites.txt, и в links_deny.json.
    assert "spankbang.com" in lists.deny_domains
