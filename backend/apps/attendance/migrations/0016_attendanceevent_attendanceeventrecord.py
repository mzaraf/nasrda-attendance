# Generated manually for the event-attendance feature.
import django.db.models.deletion
import uuid
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("attendance", "0015_attendancelocation_kiosk")]

    operations = [
        migrations.CreateModel(
            name="AttendanceEvent",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("name", models.CharField(max_length=160)), ("description", models.TextField(blank=True)),
                ("location_scope", models.CharField(choices=[("area", "Campus area"), ("building", "Building")], default="area", max_length=12)),
                ("status", models.CharField(choices=[("draft", "Draft"), ("check_in_open", "Check-in open"), ("check_in_closed", "Check-in closed"), ("check_out_open", "Check-out open"), ("completed", "Completed")], default="draft", max_length=20)),
                ("access_token", models.UUIDField(default=uuid.uuid4, editable=False, unique=True)),
                ("created_at", models.DateTimeField(auto_now_add=True)), ("updated_at", models.DateTimeField(auto_now=True)),
                ("building", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name="attendance_events", to="org.geofence")),
                ("campus", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name="attendance_events", to="org.campus")),
                ("campus_area", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name="attendance_events", to="org.campusarea")),
                ("created_by", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name="created_attendance_events", to=settings.AUTH_USER_MODEL)),
            ], options={"ordering": ["-created_at"]},
        ),
        migrations.CreateModel(
            name="AttendanceEventRecord",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("check_in_at", models.DateTimeField(blank=True, null=True)), ("check_out_at", models.DateTimeField(blank=True, null=True)),
                ("check_in_latitude", models.FloatField(blank=True, null=True)), ("check_in_longitude", models.FloatField(blank=True, null=True)), ("check_in_accuracy_m", models.FloatField(blank=True, null=True)),
                ("check_out_latitude", models.FloatField(blank=True, null=True)), ("check_out_longitude", models.FloatField(blank=True, null=True)), ("check_out_accuracy_m", models.FloatField(blank=True, null=True)),
                ("check_in_match_distance", models.FloatField(blank=True, null=True)), ("check_out_match_distance", models.FloatField(blank=True, null=True)),
                ("ip_address", models.GenericIPAddressField(null=True)), ("user_agent", models.CharField(blank=True, max_length=300)),
                ("event", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="records", to="attendance.attendanceevent")),
                ("user", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name="event_attendance", to=settings.AUTH_USER_MODEL)),
            ],
        ),
        migrations.AddConstraint(model_name="attendanceeventrecord", constraint=models.UniqueConstraint(fields=("event", "user"), name="uniq_event_attendance_per_staff")),
        migrations.AddIndex(model_name="attendanceeventrecord", index=models.Index(fields=["event", "check_in_at"], name="attendance__event_i_b32027_idx")),
    ]
