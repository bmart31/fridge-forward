from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("pantry", "0011_ingredient_is_curated"),
    ]

    operations = [
        migrations.AddField(
            model_name="pantryitem",
            name="use_by",
            field=models.DateField(blank=True, null=True),
        ),
    ]
