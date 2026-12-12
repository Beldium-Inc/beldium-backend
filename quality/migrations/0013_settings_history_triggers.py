# Makes the settings change log and the rule versions append only in the
# database itself, the same way 0009 does for the audit log. A setting's
# history and the rule version every decision points to can then never be
# changed or removed, by code, the admin site or hand written SQL.
#
# A setting row itself may have its label or note corrected, but it can never
# be deleted. TRUNCATE is left alone, as in 0009, so a local or throwaway
# database can still be flushed; the flush command is guarded against real
# environments.

from django.db import migrations

APPEND_ONLY = {
    "quality_qualitysettingchange": "Setting changes are append only.",
    "quality_qualityruleversion": "Rule versions are append only.",
}
NO_DELETE = {
    "quality_qualitysetting": "Settings are never deleted.",
}


def _postgres_up():
    statements = [
        """
        CREATE OR REPLACE FUNCTION quality_settings_history_locked() RETURNS trigger AS $$
        BEGIN
            RAISE EXCEPTION USING MESSAGE = TG_ARGV[0];
        END;
        $$ LANGUAGE plpgsql;
        """
    ]
    for table, message in APPEND_ONLY.items():
        for event in ("UPDATE", "DELETE"):
            statements.append(
                f"CREATE TRIGGER {table}_no_{event.lower()} BEFORE {event} ON {table} "
                f"FOR EACH ROW EXECUTE FUNCTION quality_settings_history_locked('{message}');"
            )
    for table, message in NO_DELETE.items():
        statements.append(
            f"CREATE TRIGGER {table}_no_delete BEFORE DELETE ON {table} "
            f"FOR EACH ROW EXECUTE FUNCTION quality_settings_history_locked('{message}');"
        )
    return statements


def _postgres_down():
    statements = []
    for table in APPEND_ONLY:
        for event in ("update", "delete"):
            statements.append(f"DROP TRIGGER IF EXISTS {table}_no_{event} ON {table};")
    for table in NO_DELETE:
        statements.append(f"DROP TRIGGER IF EXISTS {table}_no_delete ON {table};")
    statements.append("DROP FUNCTION IF EXISTS quality_settings_history_locked();")
    return statements


def _sqlite_up():
    statements = []
    for table, message in APPEND_ONLY.items():
        for event in ("UPDATE", "DELETE"):
            statements.append(
                f"CREATE TRIGGER {table}_no_{event.lower()} BEFORE {event} ON {table} "
                f"BEGIN SELECT RAISE(ABORT, '{message}'); END;"
            )
    for table, message in NO_DELETE.items():
        statements.append(
            f"CREATE TRIGGER {table}_no_delete BEFORE DELETE ON {table} "
            f"BEGIN SELECT RAISE(ABORT, '{message}'); END;"
        )
    return statements


def _sqlite_down():
    statements = []
    for table in APPEND_ONLY:
        for event in ("update", "delete"):
            statements.append(f"DROP TRIGGER IF EXISTS {table}_no_{event};")
    for table in NO_DELETE:
        statements.append(f"DROP TRIGGER IF EXISTS {table}_no_delete;")
    return statements


def add_triggers(apps, schema_editor):
    vendor = schema_editor.connection.vendor
    statements = _postgres_up() if vendor == "postgresql" else _sqlite_up() if vendor == "sqlite" else []
    for statement in statements:
        schema_editor.execute(statement)


def drop_triggers(apps, schema_editor):
    vendor = schema_editor.connection.vendor
    statements = _postgres_down() if vendor == "postgresql" else _sqlite_down() if vendor == "sqlite" else []
    for statement in statements:
        schema_editor.execute(statement)


class Migration(migrations.Migration):

    dependencies = [
        ("quality", "0012_id_counter"),
    ]

    operations = [
        migrations.RunPython(add_triggers, drop_triggers),
    ]
