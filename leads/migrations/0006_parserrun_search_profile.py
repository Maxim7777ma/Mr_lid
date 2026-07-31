from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("leads", "0005_parserrun_center_lat_parserrun_center_lon"),
    ]

    operations = [
        migrations.AddField(
            model_name="parserrun",
            name="search_profile",
            field=models.CharField(db_index=True, default="all", max_length=32),
        ),
    ]
