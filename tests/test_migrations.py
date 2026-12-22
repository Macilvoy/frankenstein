from core.orchestrator.migrations import _split_sql_statements


def test_migration_split_ignores_semicolons_in_full_line_comments() -> None:
    sql = """-- A migration comment; with punctuation.
CREATE TABLE example (id INTEGER);
-- Another comment; still not SQL.
CREATE INDEX example_id_idx ON example (id);
"""
    assert _split_sql_statements(sql) == [
        "CREATE TABLE example (id INTEGER)",
        "CREATE INDEX example_id_idx ON example (id)",
    ]


def test_migration_split_ignores_comment_only_tail() -> None:
    assert _split_sql_statements(
        "CREATE TABLE example (id INTEGER);\n-- trailing note; not a statement\n"
    ) == ["CREATE TABLE example (id INTEGER)"]
