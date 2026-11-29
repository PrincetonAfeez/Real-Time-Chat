from django.contrib import admin

from workspaces.models import Workspace, WorkspaceMembership


class WorkspaceMembershipInline(admin.TabularInline):
    model = WorkspaceMembership
    extra = 0
    raw_id_fields = ("user",)
    fields = ("user", "role", "status")


@admin.register(Workspace)
class WorkspaceAdmin(admin.ModelAdmin):
    list_display = ("name", "slug", "status", "created_by", "created_at")
    list_filter = ("status",)
    list_select_related = ("created_by",)
    search_fields = ("name", "slug")
    raw_id_fields = ("created_by",)
    prepopulated_fields = {"slug": ("name",)}
    inlines = [WorkspaceMembershipInline]
    readonly_fields = ("created_at", "updated_at")

    def save_formset(self, request, form, formset, change):
        instances = formset.save(commit=False)
        for obj in formset.deleted_objects:
            if (
                obj.role == WorkspaceMembership.Role.OWNER
                and obj.status == WorkspaceMembership.Status.ACTIVE
                and not WorkspaceMembership.objects.filter(
                    workspace_id=obj.workspace_id,
                    role=WorkspaceMembership.Role.OWNER,
                    status=WorkspaceMembership.Status.ACTIVE,
                )
                .exclude(pk=obj.pk)
                .exists()
            ):
                from django.core.exceptions import ValidationError

                raise ValidationError("A workspace must keep at least one active owner.")
            obj.delete()
        for instance in instances:
            instance.full_clean()
            instance.save()
        formset.save_m2m()


@admin.register(WorkspaceMembership)
class WorkspaceMembershipAdmin(admin.ModelAdmin):
    list_display = ("workspace", "user", "role", "status", "created_at")
    list_filter = ("role", "status")
    list_select_related = ("workspace", "user")
    search_fields = ("workspace__name", "user__username", "user__email")
    raw_id_fields = ("workspace", "user")
    readonly_fields = ("created_at", "updated_at")

    def save_model(self, request, obj, form, change):
        obj.full_clean()
        super().save_model(request, obj, form, change)

    def delete_model(self, request, obj):
        if (
            obj.role == WorkspaceMembership.Role.OWNER
            and obj.status == WorkspaceMembership.Status.ACTIVE
            and not WorkspaceMembership.objects.filter(
                workspace_id=obj.workspace_id,
                role=WorkspaceMembership.Role.OWNER,
                status=WorkspaceMembership.Status.ACTIVE,
            )
            .exclude(pk=obj.pk)
            .exists()
        ):
            from django.core.exceptions import ValidationError

            raise ValidationError("A workspace must keep at least one active owner.")
        super().delete_model(request, obj)
