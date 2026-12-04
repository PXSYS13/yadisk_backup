"""Тесты редактирования секретов и PII в журналах и отчётах поддержки (webapp/logs.py)."""

from __future__ import annotations

import webapp.access
import webapp.logs


def test_scrub_redacts_historical_login_and_display_name_lines():
    """_SECRET_PATTERNS и _cached_account_secrets вырезают старые строки с логином и display_name."""
    with webapp.access._token_cache_lock:
        old_token = webapp.access._token_check_cache.get("token")
        old_at = webapp.access._token_check_cache.get("at")
        old_data = webapp.access._token_check_cache.get("data")
        webapp.access._token_check_cache["token"] = "y0_dummy"
        webapp.access._token_check_cache["at"] = 9999999999.0
        webapp.access._token_check_cache["data"] = {
            "ok": True,
            "account": {
                "login": "pavel.ivanov",
                "display_name": "Павел Иванов",
                "used": 100,
                "total": 1000,
            },
        }
    try:
        raw = (
            "12:00:01  ✓ Ключ работает: hist_user@ya.ru, 12.3 ГБ занято\n"
            "12:00:02  Аккаунт hist_login (Анна Смирнова): занято 5 ГБ из 10 ГБ, безлимит 1 ГБ\n"
            "12:00:03  Аккаунт plain_user: занято 1 ГБ из 10 ГБ\n"
            "12:00:04  Владелец Павел Иванов (pavel.ivanov) завершил шаг\n"
        )
        scrubbed = webapp.logs._scrub_support_text(raw)
        for pii in ("hist_user@ya.ru", "hist_login", "Анна Смирнова", "plain_user", "pavel.ivanov", "Павел Иванов"):
            assert pii not in scrubbed, f"PII leaked: {pii!r} in {scrubbed!r}"
        assert "Ключ работает: <REDACTED>, 12.3 ГБ занято" in scrubbed
        assert "Аккаунт <REDACTED>: занято 5 ГБ" in scrubbed
        assert "Аккаунт <REDACTED>: занято 1 ГБ" in scrubbed
    finally:
        with webapp.access._token_cache_lock:
            webapp.access._token_check_cache["token"] = old_token
            webapp.access._token_check_cache["at"] = old_at
            webapp.access._token_check_cache["data"] = old_data
