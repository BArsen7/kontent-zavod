#!/usr/bin/env python3
"""Тест новой логики генерации постов (два этапа)."""
import requests

BASE_URL = "http://localhost:8000"

# 1. Авторизуемся
print("=== 1. Авторизация ===")
login_resp = requests.post(
    f"{BASE_URL}/auth/login",
    data={"email": "test@test.com", "password": "test123"}
)
if login_resp.status_code == 200:
    print(f"✓ Логин успешен (редирект на /onboarding)")
else:
    print(f"✗ Логин провален: {login_resp.status_code}")
    exit(1)

# 2. Создаём период (используем сессию с cookie)
print("\n=== 2. Создаём период ===")
period_resp = requests.post(
    f"{BASE_URL}/api/content-manager/period/create",
    json={"period_type": "week", "community_id": 1}
)
print(f"Статус: {period_resp.status_code}")
period_data = period_resp.json()
print(f"Период ID: {period_data.get('period', {}).get('id', 'Ошибка')}")

period_id = period_data["period"]["id"]

# 3. Генерируем план из чата (2 этапа)
print("\n=== 3. Генерируем план из чата (Этап 1: темы + Этап 2: посты) ===")
gen_resp = requests.post(
    f"{BASE_URL}/api/content-manager/period/{period_id}/generate-plan"
)
print(f"Статус: {gen_resp.status_code}")

if gen_resp.status_code != 200:
    print(f"✗ Ошибка генерации: {gen_resp.text[:500]}")
    exit(1)

gen_data = gen_resp.json()
print(f"✓ Сообщение: {gen_data.get('message')}")
print(f"✓ Постов создано: {len(gen_data.get('posts', []))}")

# Показываем первые 2 поста
posts = gen_data.get("posts", [])[:3]
print(f"\n=== Примеры постов ===")
for i, post in enumerate(posts, 1):
    print(f"\nПост {i}:")
    print(f"  ID: {post.get('id')}")
    print(f"  Тема: {post.get('topic')}")
    print(f"  Тип: {post.get('type')}")
    print(f"  Статус: {post.get('status')}")
    print(f"  Есть картинка: {post.get('has_image', False)}")

print("\n=== Готово ===")
print("Теперь проверь на фронтенде:")
print("1. Зайди в контент-менеджер")
print("2. Открой этот период")
print("3. Посмотри посты — они должны быть про конкретную тематику пекарни, а не общие!")
