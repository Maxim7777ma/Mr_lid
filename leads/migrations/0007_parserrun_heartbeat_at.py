from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("leads", "0006_parserrun_search_profile"),
    ]

    operations = [
        migrations.AddField(
            model_name="parserrun",
            name="heartbeat_at",
            field=models.DateTimeField(blank=True, db_index=True, null=True),
        ),
    ]
