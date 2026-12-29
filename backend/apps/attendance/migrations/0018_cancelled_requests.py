from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("attendance", "0017_attendanceeventrecord_department")]
    operations = [
        migrations.AlterField(
            model_name=name, name="status",
            field=models.CharField(max_length=10, default="pending", choices=[
                ("pending", "Pending"), ("approved", "Approved"), ("rejected", "Rejected"),
                ("recalled", "Recalled"), ("cancelled", "Cancelled"),
            ]),
        ) for name in ("leaverecord", "officialduty", "recurringleaveschedule")
    ] + [migrations.AlterField(model_name="recurringleaveschedule", name="director_status",
        field=models.CharField(max_length=10, default="pending", choices=[
            ("pending", "Pending"), ("approved", "Approved"), ("rejected", "Rejected"), ("recalled", "Recalled")
        ]))]
