"""Django admin guards for audit events and API tokens."""

import pytest
from django.contrib.admin.sites import AdminSite
from django.test import RequestFactory

from conftest import make_user
from operations.admin import ApiTokenAdmin, AuditEventAdmin
from operations.models import ApiToken, AuditEvent

pytestmark = pytest.mark.django_db


@pytest.fixture
def staff_request():
    user = make_user("staffadmin")
    user.is_staff = True
    user.is_superuser = True
    user.save()
    request = RequestFactory().get("/admin/")
    request.user = user
    return request


class TestAuditEventAdmin:
    def test_is_append_only(self, staff_request, world):
        admin = AuditEventAdmin(AuditEvent, AdminSite())
        assert admin.has_add_permission(staff_request) is False
        assert admin.has_change_permission(staff_request) is False
        assert admin.has_change_permission(staff_request, obj=AuditEvent()) is False
        assert admin.has_delete_permission(staff_request) is False
        assert admin.has_delete_permission(staff_request, obj=AuditEvent()) is False


class TestApiTokenAdmin:
    def test_cannot_add_tokens_via_admin(self, staff_request):
        admin = ApiTokenAdmin(ApiToken, AdminSite())
        assert admin.has_add_permission(staff_request) is False
