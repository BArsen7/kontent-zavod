import json
import logging
import math
import re
from datetime import datetime, timedelta
from typing import List, Dict, Any, Optional
from sqlalchemy.orm import Session

from models import (
    CommunityGenerationContext,
    ContentPlanPeriod,
    ChatMessage,
    HistoricalPost,
    MarketingStrategy,
    PlatformAccount,
    Post,
    PostImage,
    UserCommunity,
)
from generators.text_generator import generate_text

logger = logging.getLogger(__name__)

# Строгий структурированный вопрос (все 5 обязательных пунктов), который
# ИИ обязан задать, пока сообщество не настроено
# (CommunityGenerationContext.is_configured == False). Используется в
# generate_content_plan_from_chat как гейт перед генерацией плана; в чате
# вопросы выдаются небольшими диалоговыми блоками CONTEXT_SETUP_BLOCK_*.
CONTEXT_SETUP_QUESTION = (
    "Для настройки генерации ответьте: "
    "1) Цель, 2) Специфика, 3) ЦА, 4) Что уже работает, "
    "5) Предпочтения по картинкам (ИИ/Поиск/Загрузка)"
)

# Количество исторических постов, попадающих в блок <ANALYTICS>.
TOP_POSTS_FOR_ANALYTICS: int = 3

# Максимальная длина фрагмента текста поста в аналитическом блоке.
MAX_ANALYTICS_SNIPPET_CHARS: int = 90


def _split_context_questions(parts: List[str]) -> str:
    """Собирает вопросы анкеты небольшими диалоговыми блоками (по 2 вопроса).

    Вместо одного огромного списка из 5 вопросов пользователь получает
    короткое дружелюбное сообщение — так первый диалог выглядит как
    настоящий чат, а не как анкета.
    """
    header = (
        "Здравствуйте! Я ваш персональный контент-менеджер. "
        "Чтобы план получился точным, отвечьте, пожалуйста, на пару вопросов:"
    )
    lines = [header, ""]
    for i, part in enumerate(parts, start=1):
        lines.append(f"{i}) {part}")
    return "\n".join(lines)


# Блок A (вопросы 1-2), блок B (вопросы 3-4), блок C (вопрос 5) —
# суммарно это те же 5 обязательных пунктов CONTEXT_SETUP_QUESTIONS.
CONTEXT_SETUP_BLOCK_A = _split_context_questions(
    ["Какая цель сообщества? (продажи, вовлечение, узнаваемость)",
     "В чём специфика вашего сообщества? (тематика, форматы)"]
)
CONTEXT_SETUP_BLOCK_B = (
    "Отлично! Теперь ещё два вопроса:\n"
    "3) Кто ваша целевая аудитория? (возраст, интересы)\n"
    "4) Что у вас уже есть и что лучше всего работает?"
)
CONTEXT_SETUP_BLOCK_C = (
    "И последний вопрос:\n"
    "5) Предпочтения по картинкам в постах — ИИ / Поиск / Загрузка? "
    "(можно выбрать несколько)"
)

# === УМНЫЙ СТАРТ ДИАЛОГА (smart start) ===
# Сообщение для случая, когда анкета НЕ заполнена: вместо шаблонного списка
# из 3-5 вопросов пользователь получает одно компактное сообщение с просьбой
# заполнить форму настроек — на фронтенде она открывается автоматически
# (openContextModal()) для сообществ с is_configured == False.
# ВАЖНО (UX): в тексте явно объясняем пользователю, ЧЕМ качественнее
# заполнены поля, тем точнее результат — это повышает мотивацию подробно
# отвечать на онбординге и в форме настроек контент-менеджера.
CONTEXT_SETUP_FORM_MESSAGE = (
    "Здравствуйте! Я ваш персональный контент-менеджер. "
    "Чтобы я не задавал вам шаблонные вопросы, заполните, пожалуйста, "
    "форму настроек сообщества, которая открылась перед вами: цель, "
    "специфика, ЦА, что уже работает и предпочтения по картинкам.\n\n"
    "💡 Чем подробнее и качественнее вы заполните эти поля, тем точнее "
    "будет контент-план и тем лучше посты «попадут» в вашу аудиторию — "
    "эти данные напрямую подставляются в промпт при генерации.\n\n"
    "Не переживайте: настройки можно изменить в любой момент — кнопка "
    "«⚙️ Редактировать настройки» над чатом. Сохраните форму — и мы сразу "
    "перейдём к генерации плана."
)


# Пропорции типов постов: benefit : engagement : entertainment : sales
# ≈ 3 : 2 : 1 : 1  (≈ 43 % / 29 % / 14 % / 14 %)
_POST_TYPE_WEIGHTS = [
    ("benefit", 3),
    ("engagement", 2),
    ("entertainment", 1),
    ("sales", 1),
]


def _build_post_types(posts_per_week: int, total: int) -> List[str]:
    """Возвращает список типов постов для ``total`` публикаций.

    Распределение основано на пропорциях ``_POST_TYPE_WEIGHTS`` и
    ``posts_per_week`` (используется для подсказки LLM).  При small
    total (≤ 7) веса применяются через round-robin, при большом —
    приближённо.
    """
    total_weight = sum(w for _, w in _POST_TYPE_WEIGHTS)
    result: List[str] = []
    # Сначала считаем сколько постов каждого типа нужно
    per_type: Dict[str, int] = {}
    remaining = total
    for ptype, weight in _POST_TYPE_WEIGHTS:
        count = round(total * weight / total_weight)
        count = max(1, count)  # хотя бы 1 пост каждого типа
        per_type[ptype] = count
        remaining -= count
    # Распределяем остаток по весам
    for ptype, weight in _POST_TYPE_WEIGHTS:
        bonus = round(remaining * weight / total_weight)
        per_type[ptype] += bonus
    # Собираем итоговый список
    for ptype, count in per_type.items():
        result.extend([ptype] * count)
    # Обрезаем / дополняем до total
    result = result[:total]
    while len(result) < total:
        result.append("benefit")
    return result[:total]


def build_smart_start_message(ctx: CommunityGenerationContext) -> str:
    """Формирует «умное» приветствие при заполненной анкете сообщества.

    Резюмирует данные из CommunityGenerationContext (цель, ЦА) и предлагает
    скорректировать вводные либо сразу приступить к генерации — базовые
    вопросы при этом НЕ задаются.

    Args:
        ctx: настроенный контекст генерации (is_configured == True)

    Returns:
        str: текст приветственного сообщения от имени ИИ
    """
    goal = (ctx.goal or "").strip() or "не указана"
    audience = (ctx.target_audience or "").strip() or "не указана"
    return (
        f"Я проанализировал ваше сообщество. Вижу, что ваша цель: {goal}, "
        f"ЦА: {audience}. На основе этого я готов предложить план.\n\n"
        "💡 Чем подробнее заполнены поля настроек (цель, специфика, ЦА, что "
        "уже работает, картинки) — тем качественнее получится план. Если чего-то "
        "не хватает, дополните их кнопкой «⚙️ Редактировать настройки» над чатом "
        "(изменить можно в любой момент).\n\n"
        "Хотите скорректировать вводные или сразу приступим к генерации?"
    )


# Признаки шаблонных вопросов анкеты в ответе LLM (используется как guard:
# если модель всё-таки задала базовые вопросы, такой ответ не принимается).
_TEMPLATE_QUESTION_MARKERS = (
    "какая цель",
    "цель сообщества",
    "специфик",
    "целевая аудитория",
    "кто ваша",
    "что у вас уже есть",
    "что лучше всего работает",
    "что уже работает",
    "предпочтения по картинкам",
    "картинки в постах",
)


def _looks_like_template_questions(text: str) -> bool:
    """True, если текст похож на шаблонные вопросы анкеты (повтор того, что ИИ уже знает)."""
    lowered = (text or "").lower()
    hits = sum(1 for marker in _TEMPLATE_QUESTION_MARKERS if marker in lowered)
    return hits >= 2


def _configured_context_note(ctx: Optional[CommunityGenerationContext]) -> str:
    """Инструкция для system_prompt: анкета заполнена, известные данные не спрашивать."""
    if ctx is None:
        return ""
    return (
        "\n\nАНКЕТА СООБЩЕСТВА УЖЕ ЗАПОЛНЕНА (см. CONTEXT/ANALYTICS): "
        f"цель — «{(ctx.goal or '').strip() or 'не указана'}», "
        f"ЦА — «{(ctx.target_audience or '').strip() or 'не указана'}». "
        "НЕ задавай пользователю вопросы о цели, специфике, ЦА, том, что уже "
        "работает, и предпочтениях по картинкам — ты уже знаешь эти данные. "
        "Сразу предлагай план или уточняй только новые детали."
    )


def get_or_create_generation_context(
    db: Session,
    user_community_id: int
) -> CommunityGenerationContext:
    """Возвращает (или создаёт с is_configured=False) контекст генерации сообщества.

    Args:
        db: Сессия базы данных
        user_community_id: ID записи UserCommunity

    Returns:
        CommunityGenerationContext: запись настроек генерации
    """
    ctx = db.query(CommunityGenerationContext).filter(
        CommunityGenerationContext.user_community_id == user_community_id
    ).first()

    if ctx is None:
        ctx = CommunityGenerationContext(
            user_community_id=user_community_id,
            is_configured=False,
        )
        db.add(ctx)
        db.commit()
        db.refresh(ctx)

    return ctx


def _period_user_community(db: Session, period: ContentPlanPeriod) -> Optional[UserCommunity]:
    """Возвращает сообщество, к которому привязан период (для умного старта чата).

    FIX: раньше всегда возвращалось ПЕРВОЕ сообщество пользователя — при
    нескольких сообществах приветствие строилось по контексту НЕ того
    сообщества, для которого создавался план (контекст выбранного
    сообщества не подхватывался, чат выглядел «не настроенным», а в
    «Мои планы» результат был виден только после перезагрузки из-за
    рассинхронизации состояния). Теперь приоритет:
    1. community_info.period_community_id — id сообщества, явно выбранного
       пользователем в момент создания периода;
    2. единственное сообщество пользователя;
    3. первое сообщество (обратная совместимость).
    """
    import json as _json

    raw = (period.community_info or "").strip() if period is not None else ""
    if raw:
        # 1) Явная привязка периода к сообществу (JSON {"period_community_id": N})
        try:
            data = _json.loads(raw)
            if isinstance(data, dict):
                cid = data.get("period_community_id")
                if cid:
                    comm = db.query(UserCommunity).filter(
                        UserCommunity.id == int(cid),
                        UserCommunity.user_id == period.user_id,
                    ).first()
                    if comm is not None:
                        return comm
        except (ValueError, TypeError):
            pass
        # 2) Совпадение по group_id / названию внутри текстового описания
        comms = db.query(UserCommunity).filter(
            UserCommunity.user_id == period.user_id
        ).order_by(UserCommunity.id.asc()).all()
        for c in comms:
            name = (c.group_name or "").strip()
            if name and name in raw:
                return c
            if str(c.group_id) in raw:
                return c
        if len(comms) == 1:
            return comms[0]
        if comms:
            return comms[0]
    return db.query(UserCommunity).filter(
        UserCommunity.user_id == period.user_id
    ).order_by(UserCommunity.id.asc()).first()


def get_configured_generation_context(
    db: Session, user_community_id: int
) -> Optional[CommunityGenerationContext]:
    """Возвращает CommunityGenerationContext, только если он реально настроен.

    Проверяет наличие записи с is_configured == True и непустыми ключевыми
    полями (хотя бы цель или ЦА). Иначе — None.
    """
    ctx = db.query(CommunityGenerationContext).filter(
        CommunityGenerationContext.user_community_id == user_community_id
    ).first()
    if ctx is None or not ctx.is_configured:
        return None
    if not ((ctx.goal or "").strip() or (ctx.target_audience or "").strip()):
        return None
    return ctx


def _top_historical_posts(db: Session, group_id: int) -> List[HistoricalPost]:
    """Топ-N исторических постов VK-сообщества по вовлечённости (ER).

    HistoricalPost.community_id ссылается на PlatformAccount.id, а связь
    с конкретным сообществом пользователя идёт через account_id (VK group_id).
    Сначала берём посты с флагом is_top_performer, при их отсутствии —
    просто топ по engagement_rate.
    """
    account_ids = [
        aid
        for (aid,) in db.query(PlatformAccount.id).filter(
            PlatformAccount.account_id == group_id
        ).all()
    ]
    if not account_ids:
        return []

    query = db.query(HistoricalPost).filter(HistoricalPost.community_id.in_(account_ids))
    top_flagged = (
        query.filter(HistoricalPost.is_top_performer.is_(True))
        .order_by(HistoricalPost.engagement_rate.desc())
        .limit(TOP_POSTS_FOR_ANALYTICS)
        .all()
    )
    if top_flagged:
        return top_flagged
    return query.order_by(HistoricalPost.engagement_rate.desc()).limit(TOP_POSTS_FOR_ANALYTICS).all()


def _post_topic_snippet(post: HistoricalPost) -> str:
    """Короткая «тема» поста — первые строки текста для блока ANALYTICS."""
    text = (post.text or "").strip().replace("\n", " ")
    if not text:
        return f"пост #{post.vk_post_id}"
    if len(text) > MAX_ANALYTICS_SNIPPET_CHARS:
        text = text[:MAX_ANALYTICS_SNIPPET_CHARS].rstrip() + "…"
    return text


def build_analytics_block(db: Session, period: ContentPlanPeriod) -> str:
    """Формирует блок <ANALYTICS>...</ANALYTICS> из анкеты и исторической статистики.

    Содержит: лучшие посты (темы + ER) из HistoricalPost, ЦА и цель из
    CommunityGenerationContext, а также рубрики из MarketingStrategy, если
    стратегия сообщества уже генерировалась.

    Возвращает пустую строку, если и настроенной анкеты, и исторических
    данных нет — тогда контент-менеджер должен задавать вопросы.
    """
    community = _period_user_community(db, period)
    if community is None:
        return ""

    ctx = get_configured_generation_context(db, community.id)
    top_posts = _top_historical_posts(db, community.group_id)

    if ctx is None and not top_posts:
        return ""

    lines = ["<ANALYTICS>"]

    if top_posts:
        posts_desc = "; ".join(
            f"«{_post_topic_snippet(p)}» (ER={p.engagement_rate:.2f}%)" for p in top_posts
        )
        lines.append(f"Лучшие посты: {posts_desc}")
    else:
        lines.append("Лучшие посты: историческая статистика отсутствует")

    if ctx is not None:
        lines.append(f"ЦА: {ctx.target_audience or 'не указана'}")
        lines.append(f"Цель: {ctx.goal or 'не указана'}")
        if (ctx.community_specifics or "").strip():
            lines.append(f"Специфика: {ctx.community_specifics.strip()}")
        if (ctx.current_state_and_what_works or "").strip():
            lines.append(f"Что уже работает: {ctx.current_state_and_what_works.strip()}")

        strategy = (
            db.query(MarketingStrategy)
            .join(PlatformAccount, MarketingStrategy.community_id == PlatformAccount.id)
            .filter(PlatformAccount.account_id == community.group_id)
            .first()
        )
        if strategy is not None:
            rubric_names = [
                str(r.get("name")) for r in (strategy.rubrics or [])
                if isinstance(r, dict) and r.get("name")
            ]
            if rubric_names:
                lines.append(f"Рубрики стратегии: {', '.join(rubric_names[:5])}")
            if (strategy.posting_schedule or "").strip():
                lines.append(f"График публикаций: {strategy.posting_schedule.strip()}")

    lines.append("</ANALYTICS>")
    return "\n".join(lines)


def build_context_block(db: Session, period: ContentPlanPeriod) -> str:
    """Формирует блок <CONTEXT>...</CONTEXT> из CommunityGenerationContext.

    Если для сообщества пользователя есть настроенный контекст
    (is_configured == True), его данные внедряются в системный промпт LLM.
    Иначе возвращается пустая строка.
    """
    community = _period_user_community(db, period)
    if community is None:
        return ""

    ctx = db.query(CommunityGenerationContext).filter(
        CommunityGenerationContext.user_community_id == community.id
    ).first()

    if ctx is None or not ctx.is_configured:
        return ""

    # image_source_preferences — JSON-строка; парсим безопасно для отображения
    try:
        prefs = json.loads(ctx.image_source_preferences or "[]")
        prefs_str = ", ".join(str(p) for p in prefs) if isinstance(prefs, list) else str(prefs)
    except (ValueError, TypeError):
        prefs_str = ctx.image_source_preferences or ""

    parts = [
        "<CONTEXT>",
        f"Сообщество: {community.group_name or community.group_id}",
        f"Цель: {ctx.goal or 'не указана'}",
        f"Специфика сообщества: {ctx.community_specifics or 'не указана'}",
        f"Целевая аудитория: {ctx.target_audience or 'не указана'}",
        f"Что уже есть и что работает: {ctx.current_state_and_what_works or 'не указано'}",
        f"Предпочтения по источникам картинок: {prefs_str or 'не указаны'}",
    ]

    # Дополнительно к анкете подмешиваем аналитику лучших постов, чтобы план
    # опирался на реальные ER-паттерны сообщества.
    analytics = build_analytics_block(db, period)
    if analytics:
        parts.append(analytics)

    parts.append("</CONTEXT>")
    return "\n".join(parts)


def _default_use_local(db: Session) -> bool:
    """Читает настройку ai_provider из SystemSetting.

    True — локальный Ollama; False — облачный провайдер (cloud/gigachat).
    При недоступности БД — безопасный fallback: локальная модель.
    """
    try:
        from models import SystemSetting

        row = db.query(SystemSetting).filter(SystemSetting.key == "ai_provider").first()
        provider = (row.value or "").strip().lower() if row else "ollama"
        return provider not in ("cloud", "gigachat")
    except Exception as e:  # noqa: BLE001
        # FIX: таблица system_settings может отсутствовать в старой БД
        # («no such table») — сессию нужно откачать, иначе все последующие
        # запросы в этой сессии будут падать, а генерация деградирует до Ollama.
        logger.warning(
            f"Не удалось прочитать ai_provider ({type(e).__name__}: {e}) — "
            "fallback на локальную модель. Проверьте миграции при старте приложения."
        )
        try:
            db.rollback()
        except Exception:  # noqa: BLE001
            pass
        return True


# Системный промпт для контент-менеджера
CONTENT_MANAGER_SYSTEM_PROMPT = """Ты — персональный контент-менеджер и маркетолог для ведения социальных сетей. 
Твоя задача — помочь пользователю создать эффективный контент-план для его сообщества.

Твои обязанности:
1. Узнать информацию о сообществе (тематика, целевая аудитория, цели)
2. Задать уточняющие вопросы о предпочтениях в контенте
3. На основе ответов сгенерировать персонализированный контент-план
4. Предложить посты разных типов: полезные, вовлекающие, развлекательные, продающие

Тон общения: дружеский, профессиональный, поддерживающий. Задавай вопросы по одному, не перегружай пользователя.

Форматирование ответов (ВАЖНО):
- Отвечай обычным текстом: для переносов строк используй \\n, для списков — «- » с новой строки.
- КАТЕГОРИЧЕСКИ запрещён любой HTML: не используй <br>, <b>, <i>, <ul>, <li> и другие теги.

Формат контент-плана:
- Период: неделя, 2 недели, месяц
- Количество постов: зависит от периода (7, 14, 30)
- Типы постов чередуются: польза (30-40%), вовлечение (25-30%), развлечение (15-20%), продажа (15-20%)

Когда пользователь подтверждает план, создай посты с темами и кратким описанием."""


def get_or_create_content_plan_period(
    db: Session,
    user_id: int,
    period_type: str = "week",
    community_info: Optional[str] = None,
    custom_days: Optional[int] = None
) -> ContentPlanPeriod:
    """
    Создаёт новый период контент-плана или возвращает активный.

    Args:
        db: Сессия базы данных
        user_id: ID пользователя
        period_type: Тип периода (week, two_weeks, month)
        community_info: Информация о сообществе
        custom_days: Произвольный горизонт в днях (если > 0, переопределяет period_type)

    Returns:
        ContentPlanPeriod: Период контент-плана
    """
    # Проверяем есть ли активный период
    active_period = db.query(ContentPlanPeriod).filter(
        ContentPlanPeriod.user_id == user_id,
        ContentPlanPeriod.status == "active"
    ).first()

    if active_period:
        # Проверяем не закончился ли период
        now = datetime.now()
        if active_period.end_date < now:
            # Помечаем как завершённый
            active_period.status = "completed"
            active_period.updated_at = now
            db.commit()
            logger.info(f"Период {active_period.id} завершён, создаём новый")
        else:
            logger.info(f"Возвращаем активный период {active_period.id}")
            return active_period

    # Определяем количество дней
    if custom_days and custom_days > 0:
        days = custom_days
        # Сохраняем как "custom_NN" для идентификации
        period_type = f"custom_{custom_days}"
    elif period_type == "week":
        days = 7
    elif period_type == "two_weeks":
        days = 14
    elif period_type == "month":
        days = 30
    else:
        days = 7

    now = datetime.now()
    new_period = ContentPlanPeriod(
        user_id=user_id,
        period_type=period_type,
        start_date=now,
        end_date=now + timedelta(days=days),
        status="draft",
        community_info=community_info or ""
    )

    db.add(new_period)
    db.commit()
    db.refresh(new_period)
    
    logger.info(f"Создан новый период контент-плана {new_period.id} на {days} дней")
    return new_period


def add_chat_message(
    db: Session,
    period_id: int,
    role: str,
    content: str,
    buttons: Optional[List[Dict[str, str]]] = None
) -> ChatMessage:
    """
    Добавляет сообщение в чат контент-плана.
    
    Args:
        db: Сессия базы данных
        period_id: ID периода контент-плана
        role: Роль (user, assistant, system)
        content: Текст сообщения
        buttons: Опциональный список кнопок быстрых вариантов
            [{"label": ..., "value": ...}] (structured output LLM).
            Сохраняются в chat_messages.buttons_json и возвращаются фронтенду
            вместе с историей чата — кнопки не нужно пересчитывать эвристикой.

    Returns:
        ChatMessage: Созданное сообщение
    """
    message = ChatMessage(
        content_plan_period_id=period_id,
        role=role,
        content=content,
        buttons_json=json.dumps(buttons, ensure_ascii=False) if buttons else None,
    )
    
    db.add(message)
    db.commit()
    db.refresh(message)
    
    return message


def get_chat_history(db: Session, period_id: int) -> List[ChatMessage]:
    """
    Получает историю чата для периода контент-плана.
    
    Args:
        db: Сессия базы данных
        period_id: ID периода контент-плана
        
    Returns:
        List[ChatMessage]: Список сообщений
    """
    messages = db.query(ChatMessage).filter(
        ChatMessage.content_plan_period_id == period_id
    ).order_by(ChatMessage.id.asc()).all()
    
    return messages


def get_user_community_info(db: Session, user_id: int) -> str:
    """
    Получает информацию о сообществах пользователя.
    
    Args:
        db: Сессия базы данных
        user_id: ID пользователя
        
    Returns:
        str: Информация о сообществах
    """
    communities = db.query(UserCommunity).filter(
        UserCommunity.user_id == user_id
    ).all()
    
    if not communities:
        return "Информация о сообществах отсутствует"
    
    info_parts = []
    for comm in communities:
        info_parts.append(f"- {comm.group_name or f'Сообщество {comm.group_id}'} (ID: {comm.group_id})")
    
    return "\n".join(info_parts)


_HTML_TAG_RE = re.compile(r"<br\s*/?>|</?(?:p|div|span|ul|ol|li|b|strong|i|em|u|s|a|h[1-6]|blockquote|pre|code)\b[^>]*>", re.IGNORECASE)


# === АДАПТИВНЫЕ КНОПКИ БЫСТРЫХ ВАРИАНТОВ ОТВЕТА ===
# Набор кнопок подбирается ПОД ТЕКСТ каждого сообщения ИИ на фронтенде
# (content_manager.html detectChatButtons -> /api/content-manager/chat-options).
# Каждое сообщение accompanied кнопками на протяжении всего диалога: если
# узкоспециализированный набор не подошёл, показывается универсальный fallback.
CHAT_OPTION_BUTTONS: Dict[str, List[Dict[str, str]]] = {
    # Стартовое приветствие: скорректировать вводные или генерировать план
    "adjust": [
        {"label": "✏️ Скорректировать вводные", "value": "Хочу скорректировать вводные: "},
        {"label": "✨ Приступить к генерации плана", "value": "Всё верно, приступим к генерации плана"},
        {"label": "📋 Показать, что ты знаешь о сообществе", "value": "Покажи, какие данные о моём сообществе ты уже учёл"},
    ],
    # Вопрос про текущий контент / что уже публикуется
    "current_state": [
        {"label": "📸 Фотографии готовых работ", "value": "Фотографии готовых работ"},
        {"label": "📝 Отзывы клиентов", "value": "Отзывы клиентов"},
        {"label": "💡 Советы и полезный контент", "value": "Советы и полезный контент"},
        {"label": "❓ Пока ничего не публикую", "value": "Пока ничего не публикую"},
    ],
    # Вопрос про картинки/изображения
    "image_preferences": [
        {"label": "🤖 Генерировать AI-картинки", "value": "Генерировать AI-картинки"},
        {"label": "🔍 Искать картинки в интернете", "value": "Искать картинки в интернете"},
        {"label": "📤 Буду загружать свои фото", "value": "Буду загружать свои фото"},
        {"label": "🎨 Комбинация AI и своих фото", "value": "Комбинация AI-картинок и своих фото"},
    ],
    # Сообщение об открытой форме настроек (анкета не заполнена)
    "setup_form": [
        {"label": "⚙️ Открыть форму настроек", "value": "__open_settings__"},
        {"label": "❓ Пропустить и начать с вопросов", "value": "Давай без формы — задай мне вопросы прямо в чате"},
    ],
    # План сгенерирован (посты созданы)
    "plan_ready": [
        {"label": "✅ Оставить как есть", "value": "План отличный, оставляем как есть"},
        {"label": "🔄 Пересобрать план", "value": "Пересобери план с учётом наших договорённостей"},
        {"label": "✏️ Внести правки", "value": "Хочу внести правки в план: "},
    ],
    # Универсальный fallback — кнопки всегда видны на протяжении диалога
    "default": [
        {"label": "✨ Сгенерировать контент-план", "value": "Приступим к генерации контент-плана"},
        {"label": "✏️ Скорректировать вводные", "value": "Хочу скорректировать вводные: "},
        {"label": "⚙️ Изменить настройки сообщества", "value": "__open_settings__"},
        {"label": "❓ Что ты умеешь?", "value": "Расскажи, чем ты можешь помочь"},
    ],
}


def detect_chat_buttons(text: str) -> List[Dict[str, str]]:
    """Эвристический fallback-подбор кнопок по ключевым словам текста ИИ.

    Используется в двух случаях:
      1. если LLM не вернула валидный structured output с кнопками
         (вариант «Structured Output» — основной механизм, см.
         generate_ai_response / parse_llm_chat_output);
      2. для endpoint'а /api/content-manager/chat-options (исторические
         сообщения, отрисованные без серверных кнопок).

    Содержание и количество кнопок адаптируются под смысл реплики:
    приветствие/вопрос о корректировке -> «правку или генерацию»,
    вопрос о текущем контенте -> варианты контента, вопрос о картинках ->
    источники изображений, упоминание формы настроек -> «открыть форму»,
    готовый план -> «принять/пересобрать». Если ни один паттерн не распознан —
    возвращается универсальный набор (кнопки не исчезают никогда).

    Args:
        text: Текст сообщения ассистента.

    Returns:
        Список кнопок [{"label": ..., "value": ...}] (всегда непустой).
    """
    t = (text or "").lower()
    # Приоритет 1: готовые посты/план (упоминание сгенерированного плана)
    if ("план" in t and any(w in t for w in ("готов", "создан", "сгенерирован", "вот ваш", "получил"))):
        return CHAT_OPTION_BUTTONS["plan_ready"]
    # Приоритет 2: просьба заполнить форму настроек
    if "форм" in t and ("настрой" in t or "заполн" in t):
        return CHAT_OPTION_BUTTONS["setup_form"]
    # Приоритет 3: стартовое приветствие / выбор «правка или генерация»
    if (("скорректиров" in t or "вводные" in t or "приступ" in t) and
            ("генераци" in t or "план" in t)) or "проанализировал" in t:
        return CHAT_OPTION_BUTTONS["adjust"]
    # Приоритет 4: вопрос про текущий контент
    if ("что вы публикуете" in t or "что уже" in t or "текущ" in t and "контент" in t or
            "работает лучше" in t or "что из контента" in t):
        return CHAT_OPTION_BUTTONS["current_state"]
    # Приоритет 5: вопрос про картинки/изображения
    img_mention = any(w in t for w in ("картинк", "изображен", "фотограф", "визуал"))
    img_ask = any(w in t for w in ("предпочит", "какие", "использовать", "нужны ли", "подходит"))
    if img_mention and img_ask:
        return CHAT_OPTION_BUTTONS["image_preferences"]
    # Fallback: универсальные кнопки — остаются видимыми весь диалог
    return CHAT_OPTION_BUTTONS["default"]


# === STRUCTURED OUTPUT: КНОПКИ ГЕНЕРИРУЮТСЯ САМОЙ LLM ВМЕСТЕ С ОТВЕТОМ ===
# Вариант реализации адаптивных кнопок №1: модель возвращает JSON вида
#   {"reply": "<текст ответа>", "buttons": [{"category": "...", "label": "..."}, ...]}
# где category берётся из каталога CHAT_OPTION_BUTTONS (whitelist), а label —
# свободный текст, сгенерированный ПОД КОНКРЕТНЫЙ ответ (количество и содержание
# кнопок адаптируются под смысл сообщения). Значение кнопки (value) сервер
# подставляет из каталога по category — это защищает UI от произвольных payload
# («__open_settings__» и т.п.) и XSS. Если модель не вернула валидный JSON —
# включается эвристический fallback detect_chat_buttons().
CHAT_BUTTONS_INSTRUCTION = """

Формат ответа (СТРОГО ОБЯЗАТЕЛЬНО):
Ответь ОДНИМ валидным JSON без markdown-обёртки ```json:
{"reply": "<текст твоего ответа пользователю>", "buttons": [...]}

Поле "buttons" — список из 2-6 кнопок быстрых вариантов ответа, которые
интерфейс покажет под твоим сообщением. Подбирай их СОДЕРЖАНИЕ и КОЛИЧЕСТВО
под свой текст: задаёшь вопрос о контенте — предложи варианты контента;
предлагаешь генерацию плана — «согласовать/скорректировать»; пользователь
получил готовый план — «оставить/править/пересобрать».

Каждая кнопка: {"category": "<одна из>", "label": "<свой короткий текст кнопки до 60 символов, по ситуации>"}
Допустимые category:
- "adjust" — выбор: скорректировать вводные или приступить к генерации плана
- "current_state" — варианты того, что уже публикуется в сообществе
- "image_preferences" — варианты источников изображений для постов
- "setup_form" — предложение открыть форму настроек (анкета не заполнена)
- "plan_ready" — действия с готовым планом (оставить/пересобрать/править)
- "default" — универсальные действия (генерация плана, правка вводных, настройки, помощь)

Пример:
{"reply": "Отлично! Вижу, что вы печёте торты на заказ. Какие фото публикуются сейчас?", "buttons": [{"category": "current_state", "label": "📸 Фото готовых тортов"}, {"category": "current_state", "label": "🎥 Видео процесса выпечки"}, {"category": "current_state", "label": "❓ Пока ничего не публикую"}]}

В "reply" — только обычный текст без HTML и без JSON."""


_JSON_BLOCK_RE = re.compile(r"\{.*\}", re.DOTALL)


def _normalize_llm_buttons(raw_buttons: Any) -> List[Dict[str, str]]:
    """Валидирует кнопки из structured-output ответа LLM по whitelist-каталогу.

    Args:
        raw_buttons: значение поля "buttons" из JSON модели.

    Returns:
        Список кнопок [{"label", "value"}] (может быть пустым — вызывающий код
        тогда применит fallback).
    """
    normalized: List[Dict[str, str]] = []
    if not isinstance(raw_buttons, list):
        return normalized
    for b in raw_buttons:
        if not isinstance(b, dict):
            continue
        category = str(b.get("category") or "").strip().lower()
        catalog = CHAT_OPTION_BUTTONS.get(category)
        if not catalog:
            continue  # неизвестная категория — отбрасываем (защита от галлюцинаций)
        label = str(b.get("label") or "").strip()
        if not label or len(label) > 80:
            continue
        # value берём из каталога по категории: эталонная формулировка ответа,
        # защищённая от произвольной инъекции со стороны модели.
        template = next(
            (c for c in catalog if c["label"].split(" ", 1)[-1].lower() in label.lower()
             or label.lower() in c["label"].split(" ", 1)[-1].lower()),
            None,
        ) or catalog[0]
        entry = {"label": label, "value": template["value"]}
        if entry not in normalized:
            normalized.append(entry)
    return normalized[:6]


def parse_llm_chat_output(raw: str) -> Optional[Dict[str, Any]]:
    """Разбирает structured-output ответа контент-менеджера.

    Ожидает JSON {"reply": "...", "buttons": [{"category","label"}, ...]}.
    Допускает «зашумлённый» вывод локальных моделей: текст до/после JSON,
    markdown-обёртку ```json, лишние поля.

    Args:
        raw: Сырой ответ LLM.

    Returns:
        {"reply": <текст>, "buttons": [<валидированные кнопки>]}, либо None,
        если JSON не найден/невалиден (вызывающий код использует fallback).
        "buttons" может быть пустым списком — тогда подбор кнопок выполняется
        эвристикой detect_chat_buttons(reply).
    """
    if not raw:
        return None
    text = raw.strip()
    # Срезаем markdown-обёртку, если модель её добавила
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.IGNORECASE)
    candidates = [text]
    m = _JSON_BLOCK_RE.search(text)
    if m and m.group(0) != text:
        candidates.append(m.group(0))
    for cand in candidates:
        try:
            data = json.loads(cand)
        except (ValueError, TypeError):
            continue
        if not isinstance(data, dict):
            continue
        reply = data.get("reply")
        if not isinstance(reply, str) or not reply.strip():
            continue
        buttons = _normalize_llm_buttons(data.get("buttons"))
        return {"reply": reply.strip(), "buttons": buttons}
    return None


def _strip_html_from_response(text: str) -> str:
    """Нормализует ответ LLM в plain text для отображения в чате.

    FIX (баг с <br>): контент-менеджер рендерится во фронтенде как escaped
    plain text (переводы \n заменяются на <br> уже на клиенте). Если модель
    возвращает HTML (<br>, <b>, <ul><li> и т.п.), пользователь видит теги
    текстом. Удаляем типовые HTML-теги, приводя ответ к обычному тексту.

    Args:
        text: Сырой ответ модели.

    Returns:
        Текст без HTML-разметки (без изменений, если тегов нет).
    """
    if not text or "<" not in text:
        return text
    cleaned = _HTML_TAG_RE.sub("\n", text)
    # Схлопываем несколько подряд идущих пустых строк в одну.
    cleaned = re.sub(r"(\n\s*){2,}", "\n\n", cleaned)
    return cleaned.strip()


def generate_ai_response(
    db: Session,
    period_id: int,
    user_message: str,
    user_id: int
) -> Any:
    """
    Генерирует ответ ИИ-контент-менеджера на сообщение пользователя.
    
    Args:
        db: Сессия базы данных
        period_id: ID периода контент-плана
        user_message: Сообщение пользователя
        user_id: ID пользователя
        
    Returns:
        dict: {"text": <ответ>, "buttons": [<кнопки>]} — кнопки всегда
        непустые (structured output LLM или эвристический fallback).
        FIX (адаптивные кнопки, вариант №1): модель возвращает JSON
        {"reply","buttons"} — текст и кнопки одним вызовом LLM; при отсутствии
        валидного JSON — plain text + эвристика detect_chat_buttons().
    """
    # Получаем период
    period = db.query(ContentPlanPeriod).filter(
        ContentPlanPeriod.id == period_id
    ).first()
    
    if not period:
        return "Ошибка: период контент-плана не найден"
    
    # Получаем историю чата
    chat_history = get_chat_history(db, period_id)
    
    # Формируем контекст для ИИ
    context = f"""Текущий статус:
- Период планирования: {period.period_type}
- Даты: {period.start_date.strftime('%d.%m.%Y')} - {period.end_date.strftime('%d.%m.%Y')}
- Статус: {period.status}
- Информация о сообществе: {period.community_info or 'Не указана'}

История диалога:"""

    for msg in chat_history[-10:]:  # Последние 10 сообщений
        role_ru = "Пользователь" if msg.role == "user" else "Ассистент"
        context += f"\n{role_ru}: {msg.content}"

    context += f"\n\nПользователь: {user_message}\n\nАссистент:"

    # FIX (игнорирование анкеты и аналитики + умный старт): если сообщество
    # настроено (CommunityGenerationContext.is_configured == True) — данные
    # внедряются в системный промпт как блоки <CONTEXT>/<ANALYTICS>, и ИИ НЕ
    # задаёт вопросы о том, что уже знает. Проверка контекста выполняется при
    # каждом ответе, включая первый.
    system_prompt = CONTENT_MANAGER_SYSTEM_PROMPT
    community = _period_user_community(db, period)
    ctx = (
        get_configured_generation_context(db, community.id)
        if community is not None
        else None
    )
    top_posts = _top_historical_posts(db, community.group_id) if community is not None else []
    analytics_block = build_analytics_block(db, period) if (ctx is not None or top_posts) else ""
    if ctx is not None:
        # Контекст ЕСТЬ: добавляем аналитику (если есть) и явный запрет
        # переспрашивать известные данные.
        if analytics_block:
            system_prompt = f"{system_prompt}\n\n{analytics_block}"
        system_prompt += _configured_context_note(ctx)
    elif analytics_block:
        # Только история постов без заполненной анкеты — используем её,
        # но диалог настройки не отменяем.
        system_prompt = (
            f"{system_prompt}\n\n{analytics_block}\n\n"
            "У тебя есть история постов сообщества (см. ANALYTICS), но анкета "
            "ещё не заполнена — уточняй недостающие вводные."
        )
    elif community is not None:
        # Анкеты нет — вместо шаблонных вопросов просим заполнить форму
        # настроек (на фронтенде она открывается автоматически).
        system_prompt = (
            f"{system_prompt}\n\nАнкета сообщества ещё не заполнена. "
            "НЕ рассылай шаблонные вопросы по пунктам анкеты — попроси "
            "пользователя заполнить форму настроек сообщества (она открыта "
            "в интерфейсе) и сохранить её. После сохранения все данные "
            "поступят тебе автоматически."
        )

    # Structured output: просим модель вернуть ответ + адаптивные кнопки одним
    # JSON (см. CHAT_BUTTONS_INSTRUCTION / parse_llm_chat_output).
    system_prompt += CHAT_BUTTONS_INSTRUCTION

    # Генерируем ответ через ИИ
    try:
        # FIX: провайдер выбирается по системной настройке ai_provider
        # (ollama | cloud | gigachat), а не жёстко Ollama.
        response = generate_text(
            prompt=context,
            system_prompt=system_prompt,
            use_local=_default_use_local(db),
        )

        # FIX (structured output): пробуем разобрать JSON {"reply","buttons"}
        # до нормализации HTML — кнопки сгенерированы моделью под её ответ.
        parsed = parse_llm_chat_output(response)
        if parsed is not None:
            response = parsed["reply"]
            llm_buttons = parsed["buttons"] or None
        else:
            # Модель ответила обычным текстом — кнопки подберёт эвристика.
            llm_buttons = None

        # FIX (баг с <br> в чате): модель иногда возвращает HTML-разметку
        # (<br>, <b>, списки <ul><li>) вместо обычного текста. Фронтенд экранирует
        # '<' при выводе, поэтому теги видны пользователю как текст. Нормализуем
        # ответ в plain text.
        response = _strip_html_from_response(response)

        # Кнопки: приоритет у structured output LLM (их содержание и количество
        # адаптированы под смысл ответа); fallback — эвристика detect_chat_buttons
        # (кнопки не исчезают на протяжении всего диалога).
        buttons = llm_buttons or detect_chat_buttons(response)

        # Сохраняем сообщение пользователя и ответ ИИ (кнопки — в buttons_json)
        add_chat_message(db, period_id, "user", user_message)
        add_chat_message(db, period_id, "assistant", response, buttons=buttons)

        return {"text": response, "buttons": buttons}
    except Exception as e:
        logger.error(f"Ошибка генерации ответа ИИ: {e}")
        error_msg = "Извините, произошла ошибка при генерации ответа. Попробуйте ещё раз."
        add_chat_message(db, period_id, "user", user_message)
        add_chat_message(db, period_id, "assistant", error_msg)
        return {"text": error_msg, "buttons": detect_chat_buttons(error_msg)}


def initialize_chat_with_questions(
    db: Session,
    period_id: int
) -> Optional[str]:
    """
    Инициализирует чат ПЕРВОГО СОЗДАНИЯ периодом — ровно одним сообщением
    от ИИ-контент-менеджера.

    FIX (дублирование приветствий): раньше это функция вызывалась КАЖДЫЙ раз
    при нажатии кнопок «Неделя / 2 недели / Месяц», даже когда период уже
    существовал (get_or_create_content_plan_period возвращает активный
    период). Каждое такое нажатие добавляло в чат НОВОЕ приветствие (часто
    перефразированное LLM), из-за чего в чате копилось несколько похожих
    сообщений подряд. Теперь:
      - если в чате периода УЖЕ есть сообщения — функция ничего не делает
        и возвращает None (фронтенд при этом подтягивает существующую
        историю);
      - приветствие пишется в чат строго один раз на период.

    Логика «умного старта»:
    1. Период берётся из БД по period_id, сообщество пользователя — через
       _period_user_community(db, period).
    2. Проверяется CommunityGenerationContext сообщества с is_configured == True.
    3. Если контекст ЕСТЬ — формируется детерминированное приветствие,
       резюмирующее данные анкеты. Базовые вопросы из пунктов анкеты
       НЕ задаются. Если есть историческая аналитика постов, к резюме
       добавляется строка о лучших темах.
    4. Если контекста НЕТ — выдаётся ОДНО компактное сообщение с просьбой
       заполнить форму настроек (на фронтенде модалка формы открывается
       автоматически для незаполненных сообществ).

    Args:
        db: Сессия базы данных
        period_id: ID периода контент-плана

    Returns:
        Optional[str]: созданное приветственное сообщение либо None, если
            чат уже инициализирован (сообщения в нём есть)
    """
    # Шаг 0: идемпотентность — если в чате уже есть сообщения, повторное
    # приветствие НЕ создаём (защита от дублей при повторных кликах по
    # кнопкам периода и при возврате существующего активного периода).
    existing = get_chat_history(db, period_id)
    if existing:
        logger.info(
            f"[initialize_chat] Чат периода {period_id} уже инициализирован "
            f"(сообщений: {len(existing)}) — приветствие не дублируем"
        )
        return None

    # Шаг 1: период из БД.
    period = db.query(ContentPlanPeriod).filter(
        ContentPlanPeriod.id == period_id
    ).first()

    # Шаг 2: сообщество пользователя.
    community = _period_user_community(db, period) if period is not None else None

    # Шаг 3: настроенный контекст генерации (is_configured == True).
    ctx = (
        get_configured_generation_context(db, community.id)
        if community is not None
        else None
    )

    # === ВЕТКА 1: контекст ЕСТЬ — умный старт без базовых вопросов ===
    if ctx is not None:
        # Только детерминированная резюма анкеты (без обращения к LLM):
        # фиксированный текст гарантирует отсутствие вариативных дублей
        # приветствий и мгновенный отклик без задержек на генерацию.
        welcome_message = build_smart_start_message(ctx)

        # Опционально: дополняем резюму реальной аналитикой постов.
        top_posts = _top_historical_posts(db, community.group_id)
        if top_posts:
            best_topic = _post_topic_snippet(top_posts[0])
            welcome_message += (
                f"\nПо истории постов лучше всего заходят: «{best_topic}»."
            )

        add_chat_message(db, period_id, "assistant", welcome_message)
        return welcome_message

    # === ВЕТКА 2: контекста НЕТ — одно компактное сообщение о форме настроек ===
    # Шаблонные вопросы из пунктов анкеты больше не рассылаются: на фронтенде
    # для незаполненного сообщества автоматически открывается модальная форма
    # настроек (openContextModal()), и просим пользователя заполнить именно её.
    add_chat_message(db, period_id, "assistant", CONTEXT_SETUP_FORM_MESSAGE)
    return CONTEXT_SETUP_FORM_MESSAGE


def generate_content_plan_from_chat(
    db: Session,
    period_id: int,
    user_id: int,
    posts_per_week: Optional[int] = None,
) -> List[Dict[str, Any]]:
    """
    Генерирует контент-план на основе истории чата (двухэтапный подход).

    Этап 1 — извлечение тем: LLM создаёт JSON-массив тем из диалога.
    Этап 2 — для каждой темы генерируется полноценный текст и изображение,
    посты сохраняются в БД как Post + PostImage.

    Args:
        db: Сессия базы данных
        period_id: ID периода контент-плана
        user_id: ID пользователя
        posts_per_week: желаемое количество постов в неделю (из мастера).
            Если None — используется хардкод по period.period_type.

    Returns:
        List[Dict]: Список созданных постов (id, type, topic, text, image_url).
    """
    period = db.query(ContentPlanPeriod).filter(
        ContentPlanPeriod.id == period_id
    ).first()

    if not period:
        raise ValueError("Период контент-плана не найден")

    # Получаем сообщество и контекст генерации
    community = _period_user_community(db, period)
    logger.info(
        f"[content_plan_gen] period_id={period_id}, community={community.id if community else None}, "
        f"community_info='{(period.community_info or '')[:80]}...'"
    )
    gen_ctx: Optional[CommunityGenerationContext] = None
    if community is not None:
        gen_ctx = db.query(CommunityGenerationContext).filter(
            CommunityGenerationContext.user_community_id == community.id
        ).first()
        logger.info(
            f"[content_plan_gen] gen_ctx found={gen_ctx is not None}, "
            f"is_configured={gen_ctx.is_configured if gen_ctx else None}, "
            f"goal={((gen_ctx.goal or '')[:50] + '...') if gen_ctx and gen_ctx.goal else 'None'}"
        )

    # Если сообщество ещё не настроено — возвращаем вопрос настройки
    if gen_ctx is not None and not gen_ctx.is_configured:
        add_chat_message(db, period_id, "assistant", CONTEXT_SETUP_QUESTION)
        logger.info(
            f"Период {period_id}: контекст сообщества {community.id} не настроен — "
            "возвращён структурированный вопрос настройки"
        )
        return [{"setup_required": True, "question": CONTEXT_SETUP_QUESTION}]

    # Получаем историю чата для контекста
    chat_history = get_chat_history(db, period_id)
    chat_context = "\n".join([f"{msg.role}: {msg.content}" for msg in chat_history])

    # --- Определяем количество постов ---
    if posts_per_week is not None and posts_per_week > 0:
        days = (period.end_date - period.start_date).days + 1
        weeks = max(1, math.ceil(days / 7))
        num_posts = posts_per_week * weeks
        post_types = _build_post_types(posts_per_week, num_posts)
    elif period.period_type.startswith("custom_"):
        try:
            custom_days = int(period.period_type.split("_")[1])
        except (IndexError, ValueError):
            custom_days = 7
        weeks = max(1, math.ceil(custom_days / 7))
        num_posts = posts_per_week * weeks if posts_per_week else custom_days
        post_types = _build_post_types(posts_per_week, num_posts) if posts_per_week else ["benefit"] * num_posts
    elif period.period_type == "week":
        num_posts = 7
        post_types = ["benefit"] * 3 + ["engagement"] * 2 + ["entertainment"] * 1 + ["sales"] * 1
    elif period.period_type == "two_weeks":
        num_posts = 14
        post_types = ["benefit"] * 5 + ["engagement"] * 4 + ["entertainment"] * 3 + ["sales"] * 2
    elif period.period_type == "month":
        num_posts = 30
        post_types = ["benefit"] * 10 + ["engagement"] * 8 + ["entertainment"] * 7 + ["sales"] * 5
    else:
        num_posts = 7
        post_types = ["benefit"] * 3 + ["engagement"] * 2 + ["entertainment"] * 1 + ["sales"] * 1

    # --- Формируем блок данных о сообществе ---
    # (аналогично build_context_block, но без HTML-разметки)
    community_data = ""
    if gen_ctx is not None and gen_ctx.is_configured and community is not None:
        group_name = community.group_name or "сообщество"
        community_data = (
            f"<COMMUNITY_DATA>\n"
            f"Сообщество: {group_name}\n"
            f"Цель: {gen_ctx.goal or 'не указана'}\n"
            f"Специфика: {gen_ctx.community_specifics or 'не указана'}\n"
            f"Целевая аудитория: {gen_ctx.target_audience or 'не указана'}\n"
            f"Что уже работает: {gen_ctx.current_state_and_what_works or 'не указано'}\n"
            f"</COMMUNITY_DATA>"
        )

    # =============================================
    # ЭТАП 1: Извлекаем темы из чата (один JSON-список)
    # =============================================
    logger.info(f"[content_plan_gen] Этап 1: извлечение {num_posts} тем из чата (period_id={period_id})")

    topics_prompt = f"""{community_data}

На основе диалога создай список из {num_posts} тем для постов.

Типы постов и их пропорции:
• Польза (benefit): практические советы, лайфхаки, инструкции
• Вовлечение (engagement): вопросы к аудитории, опросы, обсуждение
• Развлечение (entertainment): забавные истории, мемы, юмор
• Продажа (sales): мягкие предложения товара/услуги

Каждая тема должна быть КОНКРЕТНОЙ и привязана к сообществу:
• type — тип поста: "benefit", "engagement", "entertainment" или "sales"
• topic — конкретная тема поста (без общих фраз)
• description — краткое описание, о чём должен быть пост

Верни ТОЛЬКО JSON массив без дополнительного текста:
[
    {{"type": "benefit", "topic": "5 способов использовать формочки для печенья", "description": "Полезный пост с практическими советами"}},
    ...
]"""

    if chat_context.strip():
        topics_prompt += f"\n\nДиалог с пользователем:\n{chat_context}"

    plan_system_prompt = (
        "Ты эксперт по контент-маркетингу. Верни ТОЛЬКО JSON без дополнительного текста."
    )
    if community_data:
        plan_system_prompt += f"\n\n{community_data}"

    post_topics: List[Dict[str, str]] = []
    try:
        import json as _json
        ai_response = generate_text(
            prompt=topics_prompt,
            system_prompt=plan_system_prompt,
            use_local=_default_use_local(db),
        )

        # Очищаем ответ от markdown-обёрток
        clean = ai_response.strip()
        if clean.startswith("```json"):
            clean = clean[7:]
        if clean.endswith("```"):
            clean = clean[:-3]
        clean = clean.strip()

        parsed = _json.loads(clean)

        # Нормализация: LLM может вернуть один объект вместо списка
        if parsed is None:
            parsed = []
        if isinstance(parsed, dict):
            parsed = [parsed] if parsed else []

        if isinstance(parsed, list):
            for item in parsed:
                if isinstance(item, dict) and "type" in item and "topic" in item:
                    post_topics.append(item)

    except Exception as e:
        logger.error(f"Ошибка на этапе извлечения тем: {e}")

    # Заполняем недостающие темы дефолтными значениями
    while len(post_topics) < num_posts:
        idx = len(post_topics)
        ptype = post_types[idx % len(post_types)]
        post_topics.append({
            "type": ptype,
            "topic": f"Тема {idx+1} ({ptype})",
            "description": f"Описание для поста типа {ptype} (сгенерировано по умолчанию)"
        })
    post_topics = post_topics[:num_posts]

    logger.info(f"[content_plan_gen] Извлечено {len(post_topics)} тем. Этап 2: генерация постов.")

    # =============================================
    # ЭТАП 2: Для каждой темы генерируем ПОЛНОЦЕННЫЙ ПОСТ
    # =============================================
    # Определяем тариф для генерации картинок
    tariff_plan = None
    try:
        from models import User
        from services.tariff_service import get_user_tariff

        plan_user = db.query(User).filter(User.id == period.user_id).first()
        if plan_user is not None:
            tariff_plan = get_user_tariff(db, plan_user)
    except Exception as e:  # noqa: BLE001
        logger.warning("Не удалось определить тариф пользователя: %s", e)

    img_generation_enabled = False
    img_max = 0
    if tariff_plan is not None and getattr(tariff_plan, "allows_images", False):
        img_max = int(tariff_plan.max_images_per_post or 0)
        img_generation_enabled = img_max > 0

    # Запрос для поиска картинок
    search_query = ""
    if community is not None:
        search_query = (community.group_name or "").strip()
    if not search_query:
        search_query = (period.community_info or "").strip() or "контент для сообщества"

    created_posts: List[Dict[str, Any]] = []
    now = datetime.now()

    for i, topic_data in enumerate(post_topics):
        ptype = topic_data.get("type", "benefit")
        topic = topic_data.get("topic", "Без темы")[:255]
        description = topic_data.get("description", "")

        # --- Генерация текста поста ---
        text_prompt = f"""Напиши полноценный пост для ВКонтакте.

ТИП ПОСТА: {ptype}
ТЕМА: {topic}
ОПИСАНИЕ: {description}

{community_data}

ТРЕБОВАНИЯ К ПОСТУ:
- Пиши от имени сообщества (от первого лица "мы", "наш")
- Пост должен быть ЕСТЕСТВЕННЫМ, живым, без канцеляризмов
- Используй абзацы для разделения текста
- Добавь 3-5 уместных хештегов в конце
- Не используй HTML-теги
- Для engagement-постов обязательно задай вопрос аудитории
- Для benefit-постов дай конкретные, применимые советы
- Для sales-постов — мягкое предложение, без агрессивных продаж

Верни ТОЛЬКО текст поста без дополнительных комментариев."""

        text_system_prompt = (
            "Ты — опытный SMM-специалист и копирайтер для ВКонтакте. "
            "Ты пишешь живые, вовлекающие посты, которые набирают лайки и репосты. "
            "Верни ТОЛЬКО текст поста, без заголовков и комментариев."
        )
        if community_data:
            text_system_prompt += f"\n\n{community_data}"

        post_text = None
        try:
            ai_text = generate_text(
                prompt=text_prompt,
                system_prompt=text_system_prompt,
                use_local=_default_use_local(db),
            )

            # Очищаем от markdown-обёрток
            cleaned = ai_text.strip()
            if cleaned.startswith("```"):
                # Убираем ```text ... ```
                first_newline = cleaned.find("\n")
                if first_newline != -1:
                    cleaned = cleaned[first_newline + 1:]
                cleaned = cleaned.rstrip("`").strip()
            post_text = cleaned.strip()

        except Exception as e:
            logger.warning(f"Не удалось сгенерировать текст поста {i+1}: {e}")
            post_text = f"# Пост на тему: {topic}\n\n{description}\n\n(Требуется ручная доработка)"

        # --- Генерация картинки ---
        image_url: Optional[str] = None
        image_source: Optional[str] = None

        if img_generation_enabled and search_query:
            img_prompt = (
                f"Фотография для поста ВКонтакте: {topic}. "
                "Яркая, реалистичная, без текста на изображении."
            )
            try:
                from generators.image_generator import generate_image
                from pathlib import Path as _Path

                img_path = generate_image(prompt=img_prompt, save_dir="data/media")
                # Конвертируем путь (например data/media/uuid.jpg) в URL (/media/uuid.jpg)
                rel = _Path(img_path).relative_to(_Path.cwd())
                parts = list(rel.parts)
                if len(parts) >= 2 and parts[0] == "data":
                    image_url = "/media/" + "/".join(parts[1:])
                else:
                    image_url = f"/media/{rel.name}"
                image_source = "ai"

            except Exception as e:  # noqa: BLE001
                logger.warning(
                    "Пост %s (%s): генерация картинки не удалась: %s",
                    i + 1, topic, e,
                )

        # --- Сохранение поста в БД ---
        post = Post(
            content_plan_id=1,
            content_plan_period_id=period_id,
            post_type=ptype,
            topic=topic,
            text_draft=f"# Черновик поста\n\n{description}\n\n(Требуется доработка)",
            text_final=post_text,
            image_url=image_url,
            image_source=image_source,
            status="draft",
            publish_at=now + timedelta(hours=i * 3),
        )

        db.add(post)
        db.flush()  # получаем post.id до commit

        # Создаём PostImage если есть картинка
        if image_url:
            post.images.append(
                PostImage(
                    image_url=image_url,
                    image_source=image_source,
                    order_index=0,
                )
            )

        created_posts.append({
            "id": post.id,
            "type": post.post_type,
            "topic": post.topic,
            "text": (post.text_final or "")[:200],
            "image_url": post.image_url,
        })

        logger.info(
            f"[content_plan_gen] Пост {i+1}/{len(post_topics)}: type={ptype}, "
            f"topic='{topic[:50]}...', text_len={len(post_text or '')}, "
            f"image={'✅' if image_url else '❌'}"
        )

    # Коммитим все посты
    period.status = "active"
    period.updated_at = now
    db.commit()

    logger.info(f"[content_plan_gen] Создано {len(created_posts)} постов для периода {period_id}")

    return created_posts


def update_existing_plan(
    db: Session,
    period_id: int,
    modifications: Dict[str, Any]
) -> ContentPlanPeriod:
    """
    Обновляет существующий контент-план (кроме опубликованных постов).
    
    Args:
        db: Сессия базы данных
        period_id: ID периода контент-плана
        modifications: Изменения для применения
        
    Returns:
        ContentPlanPeriod: Обновлённый период
    """
    period = db.query(ContentPlanPeriod).filter(
        ContentPlanPeriod.id == period_id
    ).first()
    
    if not period:
        raise ValueError("Период контент-плана не найден")
    
    # Обновляем информацию о периоде
    if "period_type" in modifications:
        period.period_type = modifications["period_type"]
    
    if "community_info" in modifications:
        period.community_info = modifications["community_info"]
    
    # Обновляем только черновики и одобренные посты (не опубликованные)
    editable_posts = db.query(Post).filter(
        Post.content_plan_period_id == period_id,
        Post.status.in_(["draft", "approved"])
    ).all()
    
    if "post_topics" in modifications:
        for i, post in enumerate(editable_posts):
            if i < len(modifications["post_topics"]):
                topic_data = modifications["post_topics"][i]
                post.topic = topic_data.get("topic", post.topic)
                post.post_type = topic_data.get("type", post.post_type)
    
    period.updated_at = datetime.now()
    db.commit()
    db.refresh(period)
    
    return period


def check_and_regenerate_expiring_plan(
    db: Session,
    user_id: int
) -> Optional[ContentPlanPeriod]:
    """
    Проверяет, не подходит ли к концу текущий план, и создаёт новый если нужно.
    
    Args:
        db: Сессия базы данных
        user_id: ID пользователя
        
    Returns:
        Optional[ContentPlanPeriod]: Новый период если создан, иначе None
    """
    now = datetime.now()
    
    # Ищем активный период
    active_period = db.query(ContentPlanPeriod).filter(
        ContentPlanPeriod.user_id == user_id,
        ContentPlanPeriod.status == "active"
    ).first()
    
    if not active_period:
        return None
    
    # Если до конца периода осталось меньше 3 дней
    days_left = (active_period.end_date - now).days
    
    if days_left <= 3:
        logger.info(f"Период {active_period.id} заканчивается через {days_left} дней, создаём новый")
        
        # Помечаем текущий как завершённый
        active_period.status = "completed"
        active_period.updated_at = now
        db.commit()
        
        # Создаём новый период с теми же параметрами
        new_period = get_or_create_content_plan_period(
            db=db,
            user_id=user_id,
            period_type=active_period.period_type,
            community_info=active_period.community_info
        )
        
        return new_period
    
    return None
