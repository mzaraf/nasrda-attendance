import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("attendance", "0016_attendanceevent_attendanceeventrecord")]

    operations = [
        migrations.AddField(
            model_name="attendanceeventrecord",
            name="department",
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT,
                                    related_name="event_attendance_records", to="org.department"),
        ),
    ]
