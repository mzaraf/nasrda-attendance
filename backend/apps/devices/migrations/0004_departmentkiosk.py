import django.db.models.deletion
import uuid

from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("accounts", "0005_user_mfa"),
        ("devices", "0003_registereddevice_binding_hash"),
        ("org", "0007_department_name_per_campus"),
    ]

    operations = [
        migrations.CreateModel(
            name="DepartmentKiosk",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("label", models.CharField(max_length=80)),
                ("activation_code", models.UUIDField(default=uuid.uuid4, editable=False, unique=True)),
                ("binding_hash", models.CharField(blank=True, max_length=64, null=True, unique=True)),
                ("status", models.CharField(choices=[("pending", "Awaiting activation"), ("active", "Active"), ("revoked", "Revoked")], default="pending", max_length=10)),
                ("activated_at", models.DateTimeField(blank=True, null=True)),
                ("last_seen_at", models.DateTimeField(blank=True, null=True)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("campus", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name="kiosks", to="org.campus")),
                ("created_by", models.ForeignKey(null=True, on_delete=django.db.models.deletion.SET_NULL, related_name="created_kiosks", to=settings.AUTH_USER_MODEL)),
                ("department", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name="kiosks", to="org.department")),
            ],
            options={"constraints": [models.UniqueConstraint(fields=("department", "label"), name="unique_kiosk_label_per_department")]},
        ),
    ]
