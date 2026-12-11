"""Извлечение ссылок: инвайты, упоминания, сообщения, URL, email, IP."""

from __future__ import annotations

from app.analysis.links import LinkKind, extract_links


def test_invite_link() -> None:
    result = extract_links("Вступайте t.me/+AbCdEfGhIj")
    invite = next(link for link in result.links if link.kind is LinkKind.INVITE)
    assert invite.invite_hash == "AbCdEfGhIj"
    assert result.obfuscated is False


def test_joinchat_and_tg_join() -> None:
    joined = extract_links("t.me/joinchat/AbCdEf и tg://join?invite=XyZ123")
    hashes = {link.invite_hash for link in joined.links if link.kind is LinkKind.INVITE}
    assert hashes == {"AbCdEf", "XyZ123"}


def test_public_channel_mention() -> None:
    result = extract_links("Наш канал t.me/somechannel")
    mention = next(link for link in result.links if link.kind is LinkKind.MENTION)
    assert mention.username == "somechannel"


def test_preview_link_and_tg_resolve() -> None:
    result = extract_links("t.me/s/durov и tg://resolve?domain=telegram")
    usernames = {link.username for link in result.links if link.kind is LinkKind.MENTION}
    assert usernames == {"durov", "telegram"}


def test_private_message_link() -> None:
    result = extract_links("t.me/c/123456789/42")
    message = next(link for link in result.links if link.kind is LinkKind.MESSAGE_LINK)
    assert message.message_id == 42


def test_public_message_link() -> None:
    result = extract_links("t.me/somechannel/77")
    message = next(link for link in result.links if link.kind is LinkKind.MESSAGE_LINK)
    assert message.username == "somechannel"
    assert message.message_id == 77


def test_shortener_is_flagged() -> None:
    result = extract_links("https://bit.ly/abc123")
    url = next(link for link in result.links if link.kind is LinkKind.URL)
    assert url.domain == "bit.ly"
    assert url.is_shortener is True


def test_regular_url_is_not_shortener() -> None:
    result = extract_links("https://example.com/page")
    url = next(link for link in result.links if link.kind is LinkKind.URL)
    assert url.is_shortener is False


def test_ip_url() -> None:
    result = extract_links("http://192.168.1.10/login")
    ip = next(link for link in result.links if link.kind is LinkKind.IP)
    assert ip.domain == "192.168.1.10"


def test_email() -> None:
    result = extract_links("пишите на job@example.com")
    email = next(link for link in result.links if link.kind is LinkKind.EMAIL)
    assert email.normalized == "job@example.com"


def test_obfuscated_invite_is_recovered() -> None:
    for text in ("t . me / +AbCdEf", "hxxps://t[.]me/+AbCdEf"):
        result = extract_links(text)
        assert result.obfuscated is True
        assert any(link.kind is LinkKind.INVITE for link in result.links)


def test_urls_from_entities_are_used() -> None:
    result = extract_links("нажми сюда", urls=("https://t.me/+AbCdEf",))
    invite = next(link for link in result.links if link.kind is LinkKind.INVITE)
    assert invite.invite_hash == "AbCdEf"


def test_links_are_deduplicated() -> None:
    result = extract_links("t.me/durov https://t.me/durov")
    mentions = [link for link in result.links if link.kind is LinkKind.MENTION]
    assert len(mentions) == 1


def test_bare_domain_is_detected() -> None:
    result = extract_links("Заходи на pornhub.com")
    url = next(link for link in result.links if link.kind is LinkKind.URL)
    assert url.domain == "pornhub.com"


def test_bare_domain_with_path_is_detected() -> None:
    result = extract_links("pornhub.com/video/1")
    url = next(link for link in result.links if link.kind is LinkKind.URL)
    assert url.normalized == "pornhub.com/video/1"
    assert url.domain == "pornhub.com"


def test_bare_domain_is_not_extracted_from_email() -> None:
    result = extract_links("пишите на job@example.com")
    assert not any(link.kind is LinkKind.URL for link in result.links)


def test_full_url_is_not_duplicated_as_bare_domain() -> None:
    result = extract_links("https://pornhub.com/watch")
    urls = [link for link in result.links if link.kind is LinkKind.URL]
    assert len(urls) == 1
    assert urls[0].normalized == "https://pornhub.com/watch"


def test_reserved_telegram_paths_are_not_mentions() -> None:
    result = extract_links("t.me/joinchat/AbCdEf")
    assert not any(
        link.kind is LinkKind.MENTION and link.username == "joinchat" for link in result.links
    )


def test_bare_domain_label_length_is_bounded() -> None:
    """Очень длинный «домен» не должен превращаться в ссылку (и в квадратичный поиск)."""
    assert extract_links("a" * 500 + ".com").links == ()

    result = extract_links("example.com")
    assert [link.domain for link in result.links if link.kind is LinkKind.URL] == ["example.com"]


def test_telegram_domain_is_not_duplicated_by_bare_domain_scan() -> None:
    result = extract_links("пиши в t.me/durov")
    assert [link.kind for link in result.links] == [LinkKind.MENTION]
