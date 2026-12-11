# Makes every T-01 batch record append only in the database itself, the same
# way 0009 and 0013 do for the audit log and the settings history. A batch
# row may change its stage (through quality.workflow only) but can never be
# deleted. TRUNCATE is left alone so a local or throwaway database can still
# be flushed; the flush command is guarded against real environments.

from django.db import migrations

APPEND_ONLY = [
    "batchstagechange", "secondapprovalrequest", "secondapprovaldecision", "fieldassignment",
    "siteinspection", "samplingrecord", "custodyheader", "custodytransfer", "custodyconfirmation",
    "batchtestrequest", "labreceipt", "assayreport", "qualitydecision", "hold", "holdrelease",
    "evidenceitem", "evidencereview", "evidencesignoff",
]
NO_DELETE = ["batch"]
MESSAGE = "Batch records are append only."


def _statements(vendor, up):
    rows = [(f"quality_{name}", event) for name in APPEND_ONLY for event in ("update", "delete")]
    rows += [(f"quality_{name}", "delete") for name in NO_DELETE]
    statements = []
    if vendor == "postgresql":
        if up:
            statements.append(
                "CREATE OR REPLACE FUNCTION quality_batch_records_locked() RETURNS trigger AS $$ "
                f"BEGIN RAISE EXCEPTION USING MESSAGE = '{MESSAGE}'; END; $$ LANGUAGE plpgsql;"
            )
        for table, event in rows:
            name = f"{table}_no_{event}"
            statements.append(
                f"CREATE TRIGGER {name} BEFORE {event.upper()} ON {table} "
                "FOR EACH ROW EXECUTE FUNCTION quality_batch_records_locked();"
                if up else f"DROP TRIGGER IF EXISTS {name} ON {table};"
            )
        if not up:
            statements.append("DROP FUNCTION IF EXISTS quality_batch_records_locked();")
    elif vendor == "sqlite":
        for table, event in rows:
            name = f"{table}_no_{event}"
            statements.append(
                f"CREATE TRIGGER {name} BEFORE {event.upper()} ON {table} "
                f"BEGIN SELECT RAISE(ABORT, '{MESSAGE}'); END;"
                if up else f"DROP TRIGGER IF EXISTS {name};"
            )
    return statements


def add_triggers(apps, schema_editor):
    for statement in _statements(schema_editor.connection.vendor, up=True):
        schema_editor.execute(statement)


def drop_triggers(apps, schema_editor):
    for statement in _statements(schema_editor.connection.vendor, up=False):
        schema_editor.execute(statement)


class Migration(migrations.Migration):

    dependencies = [
        ("quality", "0014_batch_flow"),
    ]

    operations = [
        migrations.RunPython(add_triggers, drop_triggers),
    ]
