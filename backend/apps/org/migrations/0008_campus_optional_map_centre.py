from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("org", "0007_department_name_per_campus")]

    operations = [
        migrations.AlterField(model_name="campus", name="latitude", field=models.FloatField(blank=True, null=True)),
        migrations.AlterField(model_name="campus", name="longitude", field=models.FloatField(blank=True, null=True)),
    ]
