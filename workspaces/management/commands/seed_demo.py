"""Seed a demo workspace.

Idempotent for memberships and rooms. Passwords are set only when a demo user is
*created* — a re-run never resets an existing password. Django superuser is
opt-in via ``--superuser`` so compose/demo stacks do not mint a known admin by
default.
"""

import argparse

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from messages.services import send_message
from rooms.models import Room, RoomMembership
from workspaces.models import Workspace, WorkspaceMembership

DEMO_PASSWORD = "password"  # noqa: S105 - demo fixture, documented in the README

PEOPLE = [
    ("owner", "owner@example.com", WorkspaceMembership.Role.OWNER, RoomMembership.Role.OWNER),
    ("admin", "admin@example.com", WorkspaceMembership.Role.ADMIN, RoomMembership.Role.ADMIN),
    ("member", "member@example.com", WorkspaceMembership.Role.MEMBER, RoomMembership.Role.PARTICIPANT),
    ("reader", "reader@example.com", WorkspaceMembership.Role.MEMBER, RoomMembership.Role.READ_ONLY),
]


class Command(BaseCommand):
    help = "Create a demo workspace, users, rooms, and starter messages."

    def add_arguments(self, parser):
        parser.add_argument(
            "--messages",
            type=int,
            default=0,
            help="Extra filler messages to add to #general (for pagination).",
        )
        parser.add_argument(
            "--superuser",
            action=argparse.BooleanOptionalAction,
            default=False,
            help=(
                "Grant the demo owner Django staff/superuser. Off by default so "
                "automated migrate/seed paths do not install a known admin."
            ),
        )

    @transaction.atomic
    def handle(self, *args, **options):
        if not settings.DEBUG and not getattr(settings, "ALLOW_SEED_IN_PRODUCTION", False):
            raise CommandError(
                "seed_demo refuses to run when DEBUG is off (known demo passwords). "
                "Use a local DEBUG=1 environment, or set ALLOW_SEED_IN_PRODUCTION=1 "
                "only for a deliberate throwaway staging stack."
            )
        User = get_user_model()
        users = {}
        for username, email, _ws_role, _room_role in PEOPLE:
            user, created = User.objects.get_or_create(
                username=username, defaults={"email": email}
            )
            if created:
                user.set_password(DEMO_PASSWORD)
            if username == "owner":
                # Converge on every run: compose uses --no-superuser so a
                # previously seeded known-password admin cannot linger.
                user.is_staff = bool(options["superuser"])
                user.is_superuser = bool(options["superuser"])
            user.save()
            users[username] = user

        owner = users["owner"]
        workspace, _ = Workspace.objects.get_or_create(
            slug="acme-ops",
            defaults={"name": "Acme Ops", "created_by": owner},
        )

        for username, _email, ws_role, _room_role in PEOPLE:
            WorkspaceMembership.objects.get_or_create(
                workspace=workspace,
                user=users[username],
                defaults={"role": ws_role},
            )

        general, _ = Room.objects.get_or_create(
            workspace=workspace,
            slug="general",
            defaults={
                "name": "general",
                "topic": "Daily coordination, decisions, and handoffs.",
                "created_by": owner,
            },
        )
        private, _ = Room.objects.get_or_create(
            workspace=workspace,
            slug="ops-private",
            defaults={
                "name": "ops-private",
                "topic": "Private operations room.",
                "room_type": Room.Type.PRIVATE,
                "created_by": owner,
            },
        )
        archived, _ = Room.objects.get_or_create(
            workspace=workspace,
            slug="launch-2024",
            defaults={
                "name": "launch-2024",
                "topic": "Kept for the record.",
                "state": Room.State.ARCHIVED,
                "created_by": owner,
            },
        )

        for room in (general, private, archived):
            for username, _email, _ws_role, room_role in PEOPLE:
                # `reader` is deliberately read-only in #general so the
                # permission-gated composer has something to demonstrate.
                if room is private and username == "reader":
                    continue
                RoomMembership.objects.get_or_create(
                    room=room,
                    user=users[username],
                    defaults={"role": room_role},
                )

        if not general.messages.exists():
            root = send_message(
                room=general,
                sender=owner,
                body="Welcome to PulseRoom. This message is durable and broadcast after commit.",
                client_message_id="seed-welcome",
            ).message
            send_message(
                room=general,
                sender=users["member"],
                body="Sign in as owner/password in one browser and member/password in another.",
                client_message_id="seed-tip",
            )
            send_message(
                room=general,
                sender=users["admin"],
                body="@member replies like this one live in a thread, not the main timeline.",
                client_message_id="seed-thread-reply",
                parent_id=root.id,
            )

        filler = options["messages"]
        for index in range(filler):
            send_message(
                room=general,
                sender=users["member" if index % 2 else "owner"],
                body=f"Backfill message #{index + 1} for pagination testing.",
                client_message_id=f"seed-filler-{index}",
            )

        extras = []
        if options["superuser"]:
            extras.append("owner is a Django superuser")
        self.stdout.write(
            self.style.SUCCESS(
                "Demo ready. Users: "
                + ", ".join(f"{name}/{DEMO_PASSWORD}" for name, *_ in PEOPLE)
                + ((" (" + "; ".join(extras) + ")") if extras else "")
            )
        )
