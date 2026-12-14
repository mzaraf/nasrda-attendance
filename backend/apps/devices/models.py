from django.conf import settings
from django.db import models
import uuid


class RegisteredDevice(models.Model):
    class Status(models.TextChoices):
        PENDING = "pending"     # awaiting admin approval
        ACTIVE = "active"
        REVOKED = "revoked"

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="devices")
    label = models.CharField(max_length=80)                 # "My Samsung"
    user_agent = models.CharField(max_length=300, blank=True)
    # Hash of a random token generated and kept in this browser's local storage.
    # It is not a hardware identifier and does not use phone biometrics.
    binding_hash = models.CharField(max_length=64, unique=True, null=True, blank=True)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.ACTIVE)
    registered_at = models.DateTimeField(auto_now_add=True)
    last_seen_at = models.DateTimeField(null=True, blank=True)


class DepartmentKiosk(models.Model):
    """An administrator-activated shared attendance tablet.

    A kiosk is deliberately not a RegisteredDevice: it is assigned to a
    department rather than a person and may verify many staff face profiles.
    """
    class Status(models.TextChoices):
        PENDING = "pending", "Awaiting activation"
        ACTIVE = "active", "Active"
        REVOKED = "revoked", "Revoked"

    label = models.CharField(max_length=80)
    department = models.ForeignKey("org.Department", on_delete=models.PROTECT, related_name="kiosks")
    campus = models.ForeignKey("org.Campus", on_delete=models.PROTECT, related_name="kiosks")
    activation_code = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    binding_hash = models.CharField(max_length=64, unique=True, null=True, blank=True)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.PENDING)
    activated_at = models.DateTimeField(null=True, blank=True)
    last_seen_at = models.DateTimeField(null=True, blank=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL,
                                   related_name="created_kiosks")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["department", "label"], name="unique_kiosk_label_per_department")]

    def __str__(self):
        return f"{self.department}: {self.label}"


class PasskeyCredential(models.Model):
    """Public half of a device-bound key. The private key and biometric never leave the phone."""
    device = models.OneToOneField(RegisteredDevice, on_delete=models.CASCADE, related_name="credential")
    credential_id = models.BinaryField(unique=True)
    public_key = models.BinaryField()
    sign_count = models.PositiveBigIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)


class DeviceRemovalRequest(models.Model):
    class Status(models.TextChoices):
        PENDING = "pending"
        APPROVED = "approved"
        REJECTED = "rejected"

    device = models.OneToOneField(RegisteredDevice, on_delete=models.CASCADE, related_name="removal_request")
    reason = models.CharField(max_length=500, blank=True)
    requested_at = models.DateTimeField(auto_now_add=True)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.PENDING)
    decided_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True,
                                   on_delete=models.SET_NULL, related_name="device_removal_decisions")
    decided_at = models.DateTimeField(null=True, blank=True)
