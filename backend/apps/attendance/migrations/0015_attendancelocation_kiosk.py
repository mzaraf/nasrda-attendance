from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("attendance", "0014_request_approval_comments"),
        ("devices", "0004_departmentkiosk"),
    ]

    operations = [
        migrations.AddField(
            model_name="attendancelocation",
            name="kiosk",
            field=models.ForeignKey(blank=True, null=True, on_delete=models.deletion.SET_NULL, to="devices.departmentkiosk"),
        ),
    ]
