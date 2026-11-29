"""Shared fixtures and factories for the whole suite."""

# Must run before Django loads settings: production defaults DEBUG=0 and
# refuses SQLite / the empty CSRF list, which would break the suite.
# Force (do not setdefault) so a host DEBUG=0 from .env cannot poison the suite.
import os

os.environ["DEBUG"] = "1"

import shutil
import tempfile

import pytest
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import override_settings

from rooms.models import Room, RoomMembership
from workspaces.models import Workspace, WorkspaceMembership

TEST_PASSWORD = "test-pass-12345"  # noqa: S105


def pytest_configure():
    """Swap in a cheap password hasher.

    PBKDF2 is deliberately slow; every `create_user` in the suite paid for it,
    which was most of the wall clock. Production hashing is unaffected - this
    only applies while pytest is driving.
    """
    import pathlib
    import tempfile

    from django.conf import settings

    settings.PASSWORD_HASHERS = ["django.contrib.auth.hashers.MD5PasswordHasher"]
    settings.DEBUG = True
    settings.ALLOW_SEED_IN_PRODUCTION = False
    settings.REQUIRE_MFA = False
    settings.REQUIRE_MFA_FOR_STAFF = False
    # WhiteNoise warns once per request when STATIC_ROOT is missing; the suite
    # does not exercise collectstatic, so give it a real (empty) directory.
    static_root = pathlib.Path(tempfile.mkdtemp(prefix="pulseroom-static-"))
    settings.STATIC_ROOT = static_root
    settings.WHITENOISE_AUTOREFRESH = True

    # Third-party libraries log at DEBUG on import; keep failure output readable.
    import logging

    for noisy in ("faker", "asyncio", "PIL"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


    # A file-backed test database rather than pytest-django's shared in-memory
    # one, so the backup/restore commands are exercised against the same shape of
    # database they will meet in production.
    if settings.DATABASES["default"]["ENGINE"].endswith("sqlite3"):
        settings.DATABASES["default"].setdefault("TEST", {})
        settings.DATABASES["default"]["TEST"]["NAME"] = str(
            pathlib.Path(tempfile.mkdtemp(prefix="pulseroom-testdb-")) / "test.sqlite3"
        )


@pytest.fixture(autouse=True)
def _clear_cache():
    """Presence and rate-limit state live in the cache; never leak across tests."""
    cache.clear()
    yield
    cache.clear()


@pytest.fixture(autouse=True)
def _safe_test_defaults(settings):
    """Keep production-safe defaults from poisoning the suite mid-run.

    Individual tests may still flip these via the ``settings`` fixture; the
    snapshot/restore cycle would otherwise leave ``DEBUG=False`` after a guard
    test and break later ``seed_demo`` callers.
    """
    settings.DEBUG = True
    settings.ALLOW_SEED_IN_PRODUCTION = False
    settings.REQUIRE_MFA = False
    settings.REQUIRE_MFA_FOR_STAFF = False
    settings.ATTACHMENT_SCAN_COMMAND = ""
    yield


@pytest.fixture(autouse=True)
def _capturable_logging():
    """Let `caplog` see the `pulseroom` loggers.

    In production that logger does not propagate to root (it owns its console
    handler). pytest captures at the root, so tests asserting on log output need
    propagation on. Set per-test rather than once, because any test that mutates
    a setting makes Django re-apply LOGGING and reset the flag.
    """
    import logging

    logging.getLogger("pulseroom").propagate = True
    yield


@pytest.fixture(autouse=True)
def _isolated_media(settings, tmp_path):
    settings.MEDIA_ROOT = tmp_path / "media"
    settings.MEDIA_ROOT.mkdir(parents=True, exist_ok=True)
    yield


def make_user(username, **kwargs):
    User = get_user_model()
    return User.objects.create_user(
        username=username,
        email=kwargs.pop("email", f"{username}@example.com"),
        password=kwargs.pop("password", TEST_PASSWORD),
        **kwargs,
    )


def make_workspace(owner, name="Acme", **kwargs):
    workspace = Workspace.objects.create(name=name, created_by=owner, **kwargs)
    WorkspaceMembership.objects.create(
        workspace=workspace, user=owner, role=WorkspaceMembership.Role.OWNER
    )
    return workspace


def add_to_workspace(workspace, user, role=WorkspaceMembership.Role.MEMBER, status=None):
    return WorkspaceMembership.objects.create(
        workspace=workspace,
        user=user,
        role=role,
        status=status or WorkspaceMembership.Status.ACTIVE,
    )


def make_room(workspace, creator, name="general", **kwargs):
    room = Room.objects.create(workspace=workspace, name=name, created_by=creator, **kwargs)
    RoomMembership.objects.create(room=room, user=creator, role=RoomMembership.Role.OWNER)
    return room


def add_to_room(room, user, role=RoomMembership.Role.PARTICIPANT, **kwargs):
    return RoomMembership.objects.create(room=room, user=user, role=role, **kwargs)


class Fixtures:
    """A small, realistic workspace used by most tests."""

    def __init__(self):
        self.owner = make_user("owner")
        self.admin = make_user("wsadmin")
        self.member = make_user("member")
        self.reader = make_user("reader")
        self.outsider = make_user("outsider")

        self.workspace = make_workspace(self.owner)
        add_to_workspace(self.workspace, self.admin, WorkspaceMembership.Role.ADMIN)
        add_to_workspace(self.workspace, self.member, WorkspaceMembership.Role.MEMBER)
        add_to_workspace(self.workspace, self.reader, WorkspaceMembership.Role.MEMBER)

        self.room = make_room(self.workspace, self.owner, name="general")
        add_to_room(self.room, self.member)
        add_to_room(self.room, self.reader, RoomMembership.Role.READ_ONLY)

        self.private = make_room(
            self.workspace, self.owner, name="secret", room_type=Room.Type.PRIVATE
        )
        add_to_room(self.private, self.member)


@pytest.fixture
def world(db):
    return Fixtures()


@pytest.fixture
def media_root():
    path = tempfile.mkdtemp()
    with override_settings(MEDIA_ROOT=path):
        yield path
    shutil.rmtree(path, ignore_errors=True)
