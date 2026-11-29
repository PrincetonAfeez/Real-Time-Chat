"""Coverage for the demo seed management command."""

from io import StringIO

import pytest
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import CommandError

from workspaces.models import Workspace

pytestmark = pytest.mark.django_db


class TestSeedDemo:
    def test_creates_the_demo_workspace_and_users(self, settings):
        settings.DEBUG = True
        out = StringIO()
        call_command("seed_demo", stdout=out)
        assert Workspace.objects.filter(slug="acme-ops").exists()
        owner = get_user_model().objects.get(username="owner")
        assert not owner.is_superuser
        assert "Demo ready" in out.getvalue()

    def test_superuser_flag_and_filler_messages(self, settings):
        settings.DEBUG = True
        call_command("seed_demo", "--superuser", "--messages", "2", stdout=StringIO())
        owner = get_user_model().objects.get(username="owner")
        assert owner.is_staff and owner.is_superuser
        workspace = Workspace.objects.get(slug="acme-ops")
        general = workspace.rooms.get(slug="general")
        assert general.messages.count() >= 5

    def test_rerun_is_idempotent_and_can_strip_superuser(self, settings):
        settings.DEBUG = True
        call_command("seed_demo", "--superuser", stdout=StringIO())
        call_command("seed_demo", "--no-superuser", stdout=StringIO())
        owner = get_user_model().objects.get(username="owner")
        assert not owner.is_staff and not owner.is_superuser
        assert Workspace.objects.filter(slug="acme-ops").count() == 1

    def test_refuses_to_run_when_debug_is_off(self, settings):
        settings.DEBUG = False
        settings.ALLOW_SEED_IN_PRODUCTION = False
        with pytest.raises(CommandError, match="DEBUG"):
            call_command("seed_demo", stdout=StringIO())

    def test_allow_seed_in_production_opt_in(self, settings):
        settings.DEBUG = False
        settings.ALLOW_SEED_IN_PRODUCTION = True
        call_command("seed_demo", stdout=StringIO())
        assert Workspace.objects.filter(slug="acme-ops").exists()
