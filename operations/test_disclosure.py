"""Security disclosure surface: security.txt."""

import pytest
from django.urls import reverse

pytestmark = pytest.mark.django_db


class TestSecurityTxt:
    def test_is_served_without_auth(self, client):
        response = client.get("/.well-known/security.txt")
        assert response.status_code == 200
        assert response["Content-Type"].startswith("text/plain")

    def test_names_a_contact(self, client, settings):
        settings.SUPPORT_EMAIL = "security@example.com"
        body = client.get(reverse("security_txt")).content.decode()
        assert "Contact: mailto:security@example.com" in body
        assert "Policy:" in body

    def test_is_not_cached(self, client):
        assert "no-cache" in client.get(reverse("security_txt"))["Cache-Control"]
