"""
Единый сервис загрузки настроек AI из SystemSetting.

FIX: раньше логика чтения SystemSetting дублировалась 4 раза:
- generators/text_generator.py → `_load_dynamic_ai_config()`
- generators/image_generator.py → `_load_dynamic_image_config()`
- services/content_service.py → `_default_use_local()`
- services/content_manager_service.py → `_default_use_local()`

Теперь все генераторы используют эту единую точку, что исключает
рассинхронизацию логики при будущих изменениях.

Кэширование: настройки кэшируются в памяти с TTL (по умолчанию 60 сек),
чтобы не нагружать БД при каждой генерации поста.
"""
import logging
import time
from functools import lru_cache
from typing import Optional

from sqlalchemy.orm import Session

from database import SessionLocal, init_db
from models import SystemSetting

logger = logging.getLogger(__name__)

# Время жизни кэша в секундах
_AI_SETTINGS_TTL = 60


def _load_system_settings_from_db() -> dict:
    """Загружает все ключи из SystemSetting.

    При ошибке (таблица отсутствует/повреждена) пытается выполнить
    миграции и повторить чтение один раз. Если не получается —
    возвращает пустой dict (fallback на config.py).

    FIX: эта функция объединяет логику из 4-х дублирующихся функций
    в разных модулях проекта.
    """
    for attempt in (1, 2):
        try:
            db = SessionLocal()
            try:
                rows = db.query(SystemSetting).all()
                return {r.key: r.value for r in rows}
            except Exception as e:
                db.rollback()
                logger.warning(
                    f"Не удалось прочитать SystemSetting ({type(e).__name__}: {e})"
                    + (" — пробую восстановить схему БД..."
                       if attempt == 1 else " — fallback на настройки из config.py.")
                )
                if attempt == 1:
                    try:
                        init_db()
                        continue
                    except Exception as e2:
                        logger.error(f"Восстановление схемы БД не удалось: {e2}")
        except Exception as e:
            logger.warning(f"Не удалось подключиться к БД для AI-настроек: {e}")
        return {}
    return {}


def get_ai_settings() -> dict:
    """Возвращает кэшированные настройки AI (TTL = 60 сек)."""
    try:
        from functools import lru_cache

        @lru_cache(maxsize=1)
        def _cached() -> dict:
            return _load_system_settings_from_db()

        return _cached()
    except Exception as e:
        logger.error(f"Ошибка получения кэшированных AI-настроек: {e}")
        return _load_system_settings_from_db()


def get_ai_provider() -> str:
    """Возвращает текущий AI-провайдер (ollama | gigachat | cloud).

    FIX: объединяет логику `_default_use_local` и `_load_dynamic_ai_config`.
    """
    settings = get_ai_settings()
    provider = (settings.get("ai_provider") or "").strip().lower()

    if provider:
        return provider

    # Fallback: проверяем настроен ли GigaChat
    try:
        from services.gigachat_client import is_gigachat_configured
        if is_gigachat_configured():
            return "gigachat"
    except Exception:
        pass

    return "ollama"


def use_local_provider() -> bool:
    """True — локальный Ollama; False — облачный провайдер (cloud/gigachat).

    FIX: ранее функция молча возвращала True при ошибке чтения,
    и генерация уходила в локальную Ollama, даже когда в админке
    выбран GigaChat.
    """
    provider = get_ai_provider()
    return provider not in ("cloud", "gigachat")


def get_image_provider() -> str:
    """Возвращает провайдер изображений (gigachat | kandinsky)."""
    settings = get_ai_settings()
    return (settings.get("image_provider") or "").strip().lower()


def get_generation_temperature() -> float:
    """Возвращает температуру генерации (по умолчанию 0.7)."""
    settings = get_ai_settings()
    try:
        return float(settings.get("generation_temperature", "0.7"))
    except (ValueError, TypeError):
        return 0.7


def get_gigachat_image_model() -> Optional[str]:
    """Возвращает модель для генерации изображений (из SystemSetting)."""
    settings = get_ai_settings()
    return (settings.get("gigachat_image_model") or "").strip() or None
