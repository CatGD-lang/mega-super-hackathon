# Правила и категории

Версия: **1** (зафиксировано 2026-12-04)

Источник истины — `app/analysis/data/rules.json`: его читает код.
Этот документ — человекочитаемая спецификация того же набора. При
расхождении побеждает JSON.

## 1. Зачем фиксируем

- Категории используются одновременно в детекторах, БД, текстах и
  статистике. Один список не даёт им расползтись.
- Правило — это данные, а не код. Новый паттерн не должен требовать
  правок хендлеров.
- Пороги, severity и агрегация общие для всех детекторов, включая
  будущую модель темы №2.

## 2. Категории

| Код | Название | Что ловим | Наказываем |
|---|---|---|---|
| `RECRUITMENT` | Вербовка | Вовлечение в противоправную деятельность, приглашения в каналы вербовки, дропы | да |
| `EXTREMISM` | Экстремизм | Призыв вступить в запрещённую организацию, оправдание теракта | да |
| `VIOLENCE` | Насилие и угрозы | Призывы к насилию, прямые угрозы, травля | да |
| `ILLEGAL_GOODS` | Запрещённые товары | Наркотики, оружие, поддельные документы | да |
| `SCAM` | Мошенничество | Дропы, обнал, инвестиционные приманки | да |
| `SELF_HARM` | Самоповреждение | Сообщения о суициде и самоповреждении | **нет** |
| `PRIVACY` | Персональные данные | Адреса, телефоны, номера документов (доксинг) | да, мягко |
| `SPAM` | Спам | Рассылки, накрутка, реклама, сокращатели | да |
| `SUSPICIOUS` | Подозрительное | Обфускация, упоминания и репосты без явной вербовки | по ситуации |

`SELF_HARM` — исключение: бот не удаляет сообщение и не наказывает,
а уведомляет админов и показывает контакты помощи. Это фиксируется
через `action_hint: review_no_punish` и `sensitive: true`.

## 3. Шкала и агрегация

| Severity | Score |
|---|---|
| `INFO` | 0–9 |
| `LOW` | 10–29 |
| `MEDIUM` | 30–49 |
| `HIGH` | 50–69 |
| `CRITICAL` | 70–100 |

Агрегация:

1. База — **максимум** из score сработавших правил, а не сумма. Одно
   сообщение не должно набрать 100 только за счёт десяти слабых сигналов.
2. Бонус **+10** за каждую дополнительную категорию, но не более **+20**.
   Разные типы нарушения опаснее одного.
3. Итог ограничен 100.

Вердикт по умолчанию (настраивается на чат):

| Score | Вердикт |
|---|---|
| `< 30` | `allow` |
| `30–69` | `review` |
| `>= 70` | `block` |

`force_action: block` (чёрный список доменов/каналов) игнорирует порог
и настройки чата. `action_hint` — рекомендация правила; конкретное
наказание выбирает матрица чата (`none / kick / mute / ban`), кроме
`review_no_punish`.

## 4. Значения `action_hint`

| Значение | Смысл |
|---|---|
| `contribute` | Только добавляет score, самостоятельного действия нет |
| `review` | Отправить в ручную проверку (если включена), иначе действовать по порогу |
| `block` | Удалить и применить наказание по матрице чата |
| `review_no_punish` | Не удалять и не наказывать: уведомить админов, показать помощь |

## 5. Список правил (41)

Добавлены для роста recall на корпусе (A2), в таблицах ниже не перечислены:
`violence_incite`, `threat_attack` (VIOLENCE, block 75); `extremism_join_alt`
(EXTREMISM, block 85); `extremism_justify_alt` (review 55); `recr_stash_courier`
(RECRUITMENT, block 75); `recr_join_team` (review 40); `weapons_buy` (review 60);
`fake_docs_make` (review 55); `spam_boost` (review 35); `spam_promo` (review 30);
`invest_bait` (SCAM, review 40). Правило `self_harm` расширено фразами
«хочу умереть», «не вижу смысла жить». Остальные правила (`mention_deny`,
`repost_deny`) см. в JSON.

### RECRUITMENT — Вербовка

| id | severity | score | action_hint | MVP |
|---|---|---|---|---|
| `recr_invite_link` | CRITICAL | 80 | block | да |
| `recr_join_call` | MEDIUM | 45 | review | да |
| `recr_job_bait` | MEDIUM | 40 | review | да |
| `recr_minor_bait` | MEDIUM | 35 | review | да |
| `recr_urgency` | LOW | 20 | contribute | да |
| `link_deny` | CRITICAL | 100 | block (force) | да |
| `forward_deny` | CRITICAL | 80 | block (force) | да |

### EXTREMISM — Экстремизм

| id | severity | score | action_hint | MVP |
|---|---|---|---|---|
| `extremism_join` | CRITICAL | 85 | block | да |
| `extremism_justify` | HIGH | 55 | review | да |

### VIOLENCE — Насилие и угрозы

| id | severity | score | action_hint | MVP |
|---|---|---|---|---|
| `violence_call` | CRITICAL | 70 | block | да |
| `threat_direct` | HIGH | 60 | review | да |

### ILLEGAL_GOODS — Запрещённые товары

| id | severity | score | action_hint | MVP |
|---|---|---|---|---|
| `drugs_sale` | HIGH | 60 | review | да |
| `weapons_sale` | HIGH | 60 | review | да |
| `fake_docs` | HIGH | 50 | review | да |

### SCAM — Мошенничество

| id | severity | score | action_hint | MVP |
|---|---|---|---|---|
| `scam_money` | MEDIUM | 45 | review | да |
| `crypto_bait` | LOW | 25 | contribute | да |

### SELF_HARM — Самоповреждение

| id | severity | score | action_hint | MVP |
|---|---|---|---|---|
| `self_harm` | HIGH | 50 | review_no_punish | да |

### PRIVACY — Персональные данные

| id | severity | score | action_hint | MVP |
|---|---|---|---|---|
| `doxxing` | HIGH | 50 | review | да |

### SPAM — Спам

| id | severity | score | action_hint | MVP |
|---|---|---|---|---|
| `spam_bulk` | LOW | 25 | contribute | да |
| `link_shortener` | LOW | 15 | contribute | да |
| `link_ip` | LOW | 20 | contribute | да |
| `link_email` | LOW | 10 | contribute | да |

### SUSPICIOUS — Подозрительное

| id | severity | score | action_hint | MVP |
|---|---|---|---|---|
| `link_mention` | MEDIUM | 35 | review | да |
| `link_message` | LOW | 25 | contribute | да |
| `link_repost` | MEDIUM | 45 | review | да |
| `link_obfuscated` | LOW | 25 | contribute | да |
| `profile_cjk_rtl` | LOW | 15 | contribute | нет |
| `profile_long_name` | LOW | 10 | contribute | нет |

## 6. Формат правила

| Поле | Обязательно | Смысл |
|---|---|---|
| `id` | да | Стабильный идентификатор, только `snake_case` |
| `title` | да | Короткое название для журнала и `/check` |
| `category` | да | Код из раздела 2 |
| `detector` | да | `keywords`, `links`, `forwarded`, `mentions`, `profile` |
| `severity` | да | `INFO…CRITICAL` |
| `score` | да | 0–100, попадает в агрегатор |
| `action_hint` | да | Значение из раздела 4 |
| `force_action` | нет | `block` — игнорировать порог и настройки чата |
| `sensitive` | нет | Не удалять и не наказывать |
| `mvp` | да | Входит ли в первую версию |
| `enabled` | да | Включено ли по умолчанию |
| `explain` | да | Объяснение для админа и `/check` |
| `match` | да | Условие срабатывания |
| `examples` | да | Минимум 1 позитив и 1 негатив для тестов |

Поддерживаемые `match.kind`:

- `regex` — `target: raw|normalized`, `patterns`, `flags`; паттерны
  применяются к уже нормализованному тексту;
- `invite`, `mention`, `message_link`, `repost`, `shortener`,
  `obfuscated`, `ip`, `email` — подтипы ссылок и пересылок;
- `deny_list` — домен/канал/инвайт из `links_deny.json`, а для доменов
  ещё из локальных `filters/extensions/{porn,gambling,fakenews}/*/hosts`
  и `filters/blocked-sites.txt` (если папка есть);
- `deny_source` — источник пересылки из `links_deny.json`;
- `unicode_ratio` — доля CJK/RTL в имени;
- `length` — длина имени.

## 7. Правила изменения

- `id` не переиспользуется и не переименовывается. Устаревшее правило
  помечается `enabled: false` и остаётся для истории событий.
- Новый паттерн добавляется вместе с позитивным и негативным примером.
  На этапе 6 из `examples` собираются табличные тесты.
- Одиночное слово не может быть `CRITICAL`: нужен контекст (действие,
  товар, призыв, ссылка).
- `score`/`severity` меняются только после прогона корпуса (этап 6),
  а не «на глаз».
- Несовместимое изменение схемы повышает `version` в JSON.

## 8. Ограничения

- Правила не пытаются быть полным списком запрещённых организаций и
  веществ. Ловим **призыв, продажу, вербовку**, а конкретные названия
  пополняются в `links_deny.json` и стоп-листах по мере надобности.
- `EXTREMISM` намеренно узкая: призыв и оправдание, а не обсуждение
  новостей или юридическая дискуссия.
- Обфускация (`t . me`, `[.]`, zero-width, leet) снимается
  `normalize.py` до применения регэкспов.
- Регэкспы — базовый слой. Модель темы №2 возвращает такие же
  `Finding`, поэтому список правил остаётся валидным источником
  объяснений.
- Ложные срабатывания на цитатах и новостях допустимы для `review`,
  недопустимы для `force_action: block`.

## 9. Куда что подключается

| Компонент | Что берёт из rules.json |
|---|---|
| `analysis/detectors/keywords.py` | правила с `detector: keywords` |
| `analysis/detectors/links_detector.py` | `detector: links`, все `match.kind` ссылок и `repost` |
| `analysis/detectors/forwarded.py` | `deny_source` |
| `analysis/detectors/mentions.py` | `mention` |
| `analysis/detectors/profile.py` | `unicode_ratio`, `length` (после MVP) |
| `analysis/registry.py` | `enabled`, `detector`, `score` |
| `services/moderation.py` | `Verdict`, пороги чата, режим и политики |
| `services/actions.py` | вердикт -> план действий без Telegram |
| `services/strikes.py` | `action_hint`, `force_action`, `sensitive` |
| `services/review.py` | очередь ручной проверки с TTL |
| `services/dedup.py` | хеш повторов сообщений |
| `services/cooldown.py` | троттлинг уведомлений |
| `services/telegram_executor.py` | план действий -> вызовы Bot API |
| `filters/chat.py` | только включённые группы и супергруппы |
| `handlers/moderation.py` | сообщение -> `ModerationRequest` без решений |
| `handlers/commands.py` `/check` | `title`, `category`, `explain` |
| `handlers/commands.py` `/mode` `/stats` | пороги чата и журнал событий |
| `handlers/commands.py` `/wl` | белый список пользователей в БД |
| `texts/ru.py` | названия категорий и severity |

Правило без реализации в детекторе считается ошибкой конфигурации:
`registry.py` должен падать на старте, а не молча игнорировать его.
