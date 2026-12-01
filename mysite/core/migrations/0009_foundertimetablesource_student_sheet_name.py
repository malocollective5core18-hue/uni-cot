from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('core', '0008_alter_foundertimetablesource_file'),
    ]

    operations = [
        migrations.AddField(
            model_name='foundertimetablesource',
            name='student_sheet_name',
            field=models.CharField(blank=True, default='', max_length=100),
        ),
    ]
