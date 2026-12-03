from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("org", "0008_campus_optional_map_centre")]

    operations = [
        migrations.AddField(
            model_name="campusarea",
            name="position",
            field=models.PositiveIntegerField(default=0),
        ),
        migrations.AlterModelOptions(
            name="campusarea",
            options={"ordering": ["position", "name"]},
        ),
    ]
