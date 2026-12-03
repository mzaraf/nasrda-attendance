from django.contrib import admin

from .models import DepartmentKiosk, DeviceRemovalRequest, PasskeyCredential, RegisteredDevice


@admin.register(DepartmentKiosk)
class DepartmentKioskAdmin(admin.ModelAdmin):
    list_display = ["label", "department", "campus", "status", "activated_at", "last_seen_at"]
    list_filter = ["status", "campus"]
    search_fields = ["label", "department__name"]
    readonly_fields = ["activation_code", "binding_hash", "activated_at", "last_seen_at", "created_at"]


@admin.register(RegisteredDevice)
class RegisteredDeviceAdmin(admin.ModelAdmin):
    list_display = ["user", "label", "status", "registered_at", "last_seen_at"]
    list_filter = ["status"]
    search_fields = ["user__ippis_number", "user__first_name", "user__last_name", "label"]
    actions = ["revoke_devices"]

    @admin.action(description="Revoke selected devices")
    def revoke_devices(self, request, queryset):
        queryset.update(status="revoked")


@admin.register(PasskeyCredential)
class PasskeyCredentialAdmin(admin.ModelAdmin):
    list_display = ["device", "sign_count", "created_at"]


@admin.register(DeviceRemovalRequest)
class DeviceRemovalRequestAdmin(admin.ModelAdmin):
    list_display = ["device", "status", "requested_at", "decided_by", "decided_at"]
    list_filter = ["status"]
    search_fields = ["device__user__ippis_number", "device__label"]
