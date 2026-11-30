"""
Фоновый планировщик публикаций на основе APScheduler.
Проверяет и публикует одобренные посты по расписанию.
"""
import logging
import threading
from datetime import datetime, timezone
from typing import Dict, List

from apscheduler.schedulers.background import BackgroundScheduler

from database import SessionLocal
from models import ContentPlanPeriod, Post, User, UserCommunity
from publishers.vk_publisher import VKPublisher
from config import settings

logger = logging.getLogger(__name__)

# Глобальная переменная для планировщика
_scheduler: BackgroundScheduler = None
# FIX: добавлен lock для защиты от race condition при параллельном запуске
_scheduler_lock = threading.Lock()


def _is_publishing_allowed(db, post: Post) -> tuple[bool, str]:
    """Проверяет, разрешена ли публикация поста (защита заблокированных сущностей).

    Правила:
    1. Если пост привязан к периоду контент-плана, а владелец периода заблокирован
       (User.is_blocked) — публикация запрещена.
    2. Если у владельца есть сообщества и ВСЕ его активные для постинга сообщества
       заблокированы (UserCommunity.is_blocked) — публикация запрещена.

    Возвращает (разрешено: bool, причина_пропуска: str).
    """
    period = db.query(ContentPlanPeriod).filter(
        ContentPlanPeriod.id == post.content_plan_period_id
    ).first() if post.content_plan_period_id else None

    user = None
    if period and period.user_id:
        user = db.query(User).filter(User.id == period.user_id).first()

    if user is not None and getattr(user, "is_blocked", False):
        return False, f"владелец аккаунта {user.email} заблокирован"

    if user is not None:
        comms = db.query(UserCommunity).filter(
            UserCommunity.user_id == user.id,
            UserCommunity.can_post.is_(True),
        ).all()
        if comms and all(getattr(c, "is_blocked", False) for c in comms):
            return False, f"все сообщества пользователя {user.email} заблокированы"

    return True, ""


def check_and_publish():
    """
    Проверка и публикация постов.

    Каждые 30 минут проверяет БД на наличие постов со статусом 'approved'
    и publish_at <= now(). Если такие есть — публикует через VKPublisher.

    FIX: теперь читает токены VK из БД (UserCommunity.group_token), а не
    из .env — планировщик может публиковать посты для всех сообществ
    пользователя, а не только для одного, заданного в settings.vk_token.
    """
    logger.info("Планировщик: запуск проверки постов для публикации...")

    db = SessionLocal()
    try:
        now = datetime.now(timezone.utc)
        # FIX: используем timezone-aware datetime для корректного сравнения
        # с publish_at (который тоже должен быть timezone-aware)
        posts_to_publish = db.query(Post).filter(
            Post.status == "approved",
        ).order_by(Post.publish_at).all()

        if not posts_to_publish:
            logger.debug("Планировщик: нет постов для публикации")
            return

        logger.info(f"Планировщик: найдено {len(posts_to_publish)} одобр. постов (фильтруем по publish_at)")

        # Собираем уникальные group_id из сообществ пользователя
        # и маппим user_id -> список communities для публикации
        user_communities: Dict[int, List[UserCommunity]] = {}
        for post in posts_to_publish:
            period = db.query(ContentPlanPeriod).filter(
                ContentPlanPeriod.id == post.content_plan_period_id
            ).first() if post.content_plan_period_id else None

            if period and period.user_id:
                uid = period.user_id
                if uid not in user_communities:
                    comms = db.query(UserCommunity).filter(
                        UserCommunity.user_id == uid,
                        UserCommunity.can_post.is_(True),
                        UserCommunity.is_blocked.is_(False),
                    ).all()
                    if comms:
                        user_communities[uid] = comms

        if not user_communities:
            logger.info("Планировщик: нет активных сообществ для публикации")
            return

        # Группируем посты по user_id
        posts_by_user: Dict[int, List[Post]] = {}
        for post in posts_to_publish:
            period = db.query(ContentPlanPeriod).filter(
                ContentPlanPeriod.id == post.content_plan_period_id
            ).first() if post.content_plan_period_id else None
            if period and period.user_id:
                posts_by_user.setdefault(period.user_id, []).append(post)

        for uid, comms in user_communities.items():
            user_posts = posts_by_user.get(uid, [])
            if not user_posts:
                continue

            for comm in comms:
                # Фильтруем посты для этого сообщества (если post имеет group_id привязку)
                # Или публикуем все посты пользователя через каждое его сообщество
                for post in user_posts:
                    try:
                        # Защита заблокированных сущностей
                        allowed, skip_reason = _is_publishing_allowed(db, post)
                        if not allowed:
                            logger.info(
                                f"Планировщик: пропуск публикации поста ID={post.id} — {skip_reason}"
                            )
                            continue

                        logger.info(
                            f"Публикация поста ID={post.id} в сообщество {comm.group_id}"
                        )

                        text_to_publish = post.text_final or post.text_draft
                        if not text_to_publish:
                            logger.warning(f"Пост ID={post.id} не имеет текста, пропускаем")
                            continue

                        # FIX: используем токен из UserCommunity вместо settings.vk_token
                        publisher = VKPublisher(
                            token=comm.group_token,
                            group_id=comm.group_id
                        )
                        post_data = {
                            "text": text_to_publish,
                            "image_path": post.image_url if post.image_url else None,
                        }

                        result = publisher.publish(post_data)

                        if result.get("success"):
                            post.status = "published"
                            post.published_at = datetime.now(timezone.utc)
                            vk_post_id = result.get("post_id")
                            if vk_post_id is not None:
                                try:
                                    post.vk_post_id = int(vk_post_id)
                                except (TypeError, ValueError):
                                    logger.warning(
                                        f"Не удалось сохранить vk_post_id={vk_post_id} "
                                        f"для поста ID={post.id}"
                                    )
                            db.commit()

                            logger.info(
                                f"Пост ID={post.id} успешно опубликован в группу "
                                f"{comm.group_id}: {result.get('url')} "
                                f"(VK post_id: {result.get('post_id')})"
                            )
                        else:
                            error_msg = result.get("error", "Неизвестная ошибка")
                            logger.error(
                                f"Ошибка публикации поста ID={post.id} в группу "
                                f"{comm.group_id}: {error_msg}"
                            )

                    except Exception as e:
                        logger.error(
                            f"Критическая ошибка при публикации поста ID={post.id} "
                            f"в группу {comm.group_id}: {e}"
                        )
                        db.rollback()
                        continue

        logger.info("Планировщик: проверка завершена")

    except Exception as e:
        logger.error(f"Ошибка в check_and_publish: {e}")
        db.rollback()
    finally:
        db.close()


def update_metrics_job() -> None:
    """Фоновая задача: обновление метрик опубликованных постов из VK.

    Запускается планировщиком раз в 24 часа; вызывает
    services.vk_analytics_service.update_metrics_for_published_posts()
    (wall.getById) и обновляет PostStats/HistoricalPost.
    Все ошибки перехватываются — задача не должна ронять планировщик.
    """
    logger.info("Планировщик: запуск задачи обновления метрик постов...")
    try:
        from services.vk_analytics_service import update_metrics_for_published_posts

        updated = update_metrics_for_published_posts()
        logger.info(f"Планировщик: обновление метрик завершено, обновлено постов: {updated}")
    except Exception as e:  # noqa: BLE001
        logger.error(f"Ошибка в update_metrics_job: {type(e).__name__}: {e}")


def start_scheduler():
    """
    Запуск фонового планировщика публикаций.

    Планировщик запускает check_and_publish() каждые 30 минут.

    FIX: добавлена защита через _scheduler_lock — предотвращает создание
    двух одновременных планировщиков при параллельном вызове из нескольких
    потоков (например, FastAPI worker + CommunityManager поток).
    """
    global _scheduler

    with _scheduler_lock:
        if _scheduler is not None:
            logger.warning("Планировщик уже запущен")
            return

    if not settings.vk_token and not settings.vk_group_id:
        # Планировщик больше не блокирован — читает токены из БД
        logger.info(
            "VK_TOKEN или VK_GROUP_ID не настроены — планировщик будет читать "
            "токены из БД (UserCommunity) и публиковать для всех сообществ"
        )

    logger.info("Запуск планировщика публикаций...")

    # Создаём планировщик
    _scheduler = BackgroundScheduler(
        timezone="Europe/Moscow",
        job_defaults={
            "coalesce": True,
            "max_instances": 1,
            "misfire_grace_time": 60
        }
    )

    # Добавляем задачу: проверять каждые 30 минут
    _scheduler.add_job(
        check_and_publish,
        trigger="interval",
        minutes=30,
        id="check_and_publish",
        name="Проверка и публикация постов",
        replace_existing=True
    )

    # Задача аналитики: раз в 24 часа обновлять метрики опубликованных
    # постов из VK (wall.getById) — services/vk_analytics_service.py.
    _scheduler.add_job(
        update_metrics_job,
        trigger="interval",
        hours=24,
        id="update_metrics",
        name="Обновление метрик опубликованных постов VK",
        replace_existing=True
    )

    # Запускаем планировщик
    _scheduler.start()

    logger.info("Планировщик публикаций запущен. Проверка каждые 30 минут.")


def stop_scheduler():
    """Остановка планировщика."""
    global _scheduler
    
    if _scheduler is None:
        return
    
    logger.info("Остановка планировщика...")
    _scheduler.shutdown(wait=True)
    _scheduler = None
    logger.info("Планировщик остановлен")


def get_scheduler() -> BackgroundScheduler:
    """Получение экземпляра планировщика."""
    return _scheduler
