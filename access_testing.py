"""Помощник для тестов чата: собеседник считается допущенным, чтобы проверять остальную логику, а не права доступа
(права — в test_tg_access.py). Владелец определяется тем же is_owner_chat, что подменяют сами тесты."""
from unittest.mock import patch

import jarvis


def patch_roles(case, default="full", owners=()):
    def role(chat_id):
        if chat_id in owners or (jarvis.tg_user and jarvis.tg_user.is_owner_chat(chat_id)):
            return "owner"
        return default

    p = patch.object(jarvis, "_chat_role", side_effect=role)
    p.start()
    case.addCleanup(p.stop)
