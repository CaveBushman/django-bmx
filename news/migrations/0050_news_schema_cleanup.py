"""Srovnání produkční tabulky news_news s modelem.

Historicky ručně přidané sloupce (0047) a starší pokusy o vícejazyčné audio
nechaly v produkční DB:

- NULL v textových sloupcích, které model vede jako NOT NULL (title_pl,
  perex_pl, content_pl). Každá migrace, která na SQLite přestaví tabulku
  (AddField NOT NULL s defaultem, AlterField…), pak spadla na IntegrityError
  při kopírování dat — viz 0049.
- Zbytkové sloupce audio_hash_<jazyk> a published_audio_<jazyk>, které model
  ani kód nepoužívají.

Obě operace jsou idempotentní; na čisté DB (testy, nové instalace) nic nedělají.
"""

from django.db import migrations, models

LEGACY_COLUMNS = [
    f"{prefix}_{lang}"
    for prefix in ("audio_hash", "published_audio")
    for lang in ("en", "de", "es", "sk", "it", "fr", "pl", "hu")
]


def _existing_columns(schema_editor, table):
    connection = schema_editor.connection
    with connection.cursor() as cursor:
        return {c.name for c in connection.introspection.get_table_description(cursor, table)}


def fill_null_text_columns(apps, schema_editor):
    News = apps.get_model("news", "News")
    table = News._meta.db_table
    existing = _existing_columns(schema_editor, table)
    qn = schema_editor.quote_name
    for field in News._meta.concrete_fields:
        if field.null or not isinstance(field, (models.CharField, models.TextField)):
            continue
        if field.column not in existing:
            continue
        schema_editor.execute(
            f"UPDATE {qn(table)} SET {qn(field.column)} = %s WHERE {qn(field.column)} IS NULL",
            [""],
        )


def drop_legacy_columns(apps, schema_editor):
    News = apps.get_model("news", "News")
    table = News._meta.db_table
    model_columns = {f.column for f in News._meta.concrete_fields}
    existing = _existing_columns(schema_editor, table)
    qn = schema_editor.quote_name
    for column in LEGACY_COLUMNS:
        if column in existing and column not in model_columns:
            schema_editor.execute(f"ALTER TABLE {qn(table)} DROP COLUMN {qn(column)}")


class Migration(migrations.Migration):

    dependencies = [
        ("news", "0049_news_publish_at"),
    ]

    operations = [
        migrations.RunPython(fill_null_text_columns, migrations.RunPython.noop),
        migrations.RunPython(drop_legacy_columns, migrations.RunPython.noop),
    ]
