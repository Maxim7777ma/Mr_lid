from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("leads", "0007_parserrun_heartbeat_at"),
    ]

    operations = [
        migrations.AddField(
            model_name="lead",
            name="website_audit_status",
            field=models.CharField(
                choices=[
                    ("unknown", "Аудит не робили"),
                    ("ok", "Сайт нормальний"),
                    ("weak", "Сайт слабкий"),
                    ("down", "Сайт не відкрився"),
                    ("no_site", "Сайту немає"),
                ],
                db_index=True,
                default="unknown",
                max_length=16,
            ),
        ),
        migrations.AddField(
            model_name="lead",
            name="website_audit_score",
            field=models.PositiveSmallIntegerField(db_index=True, default=0),
        ),
        migrations.AddField(
            model_name="lead",
            name="website_audit_summary",
            field=models.TextField(blank=True),
        ),
        migrations.AddField(
            model_name="lead",
            name="website_checked_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
    ]
