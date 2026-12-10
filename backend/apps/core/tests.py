from types import SimpleNamespace
from unittest.mock import Mock, patch

from django.test import SimpleTestCase, override_settings

from .emailing import send_credentials_batch


class BulkCredentialEmailTests(SimpleTestCase):
    @override_settings(EMAIL_HOST="smtp.example.test", DEFAULT_FROM_EMAIL="noreply@example.test")
    @patch("apps.core.emailing.get_connection")
    def test_uses_one_connection_for_all_credential_messages(self, get_connection):
        connection = Mock()
        connection.send_messages.return_value = 2
        get_connection.return_value = connection
        users = [
            SimpleNamespace(email="ada@example.test", ippis_number="1001", get_full_name=lambda: "Ada Okafor"),
            SimpleNamespace(email="bola@example.test", ippis_number="1002", get_full_name=lambda: "Bola Musa"),
        ]

        sent = send_credentials_batch(users, "password")

        self.assertEqual(sent, 2)
        get_connection.assert_called_once()
        messages = connection.send_messages.call_args.args[0]
        self.assertEqual(len(messages), 2)
        self.assertEqual(messages[0].to, ["ada@example.test"])
