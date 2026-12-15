"""The size signal and the breaking-versus-additive reading of ``pr_blast_radius_tool``.

Pure-function tests for :mod:`code_review_graph.pr_change_kind`, a Git test for
``diff_numstat`` and the default reach depth.
"""

from __future__ import annotations

import subprocess
from types import SimpleNamespace

import pytest

from code_review_graph import pr_blast_radius as pbr
from code_review_graph import pr_change_kind as pck


def report(path="a.py", **kw):
    base = dict(path=path, added=[], removed=[], reached=0, signature_changed=[],
                removed_callers={}, same_repo_files=0, parsed=True, lines=100)
    base.update(kw)
    return SimpleNamespace(**base)


def kind(reports=(), routes=(), schema=(), config=(), callers=None):
    return pck.classify_change(
        reports=list(reports), route_rows=list(routes), schema_rows=list(schema),
        config_rows=list(config), callers_by_route=callers or {},
    )


def test_default_reach_depth_is_four():
    assert pbr.DEFAULT_DEPTH == 4


class TestChangeKind:
    def test_only_a_body_change_is_internal(self):
        assert kind([report()])["kind"] == "internal"

    def test_an_added_symbol_is_additive(self):
        got = kind([report(added=["new_fn"])])
        assert got["kind"] == "additive"
        assert got["additive"][0]["rule"] == "symbol added"

    def test_a_symbol_added_in_a_test_file_is_not_additive(self):
        got = kind([report(path="src/test/java/FooIT.java", added=["testFoo"],
                           is_test_file=True)])
        assert got["kind"] == "internal"
        assert got["additive_total"] == 0

    def test_a_production_symbol_added_beside_a_test_file_still_counts(self):
        got = kind([report(path="src/test/FooIT.java", added=["testFoo"], is_test_file=True),
                    report(path="src/main/Foo.java", added=["foo"])])
        assert got["kind"] == "additive"
        assert [r["what"] for r in got["additive"]] == ["foo"]

    def test_a_removed_route_is_breaking_and_carries_its_callers(self):
        row = {"change": "route removed", "http_method": "GET", "route": "/v1/x", "file": "r.py"}
        got = kind(routes=[row], callers={"/v1/x": 3})
        assert got["kind"] == "breaking"
        assert got["breaking"][0]["external_callers"] == 3

    def test_an_added_route_is_additive(self):
        row = {"change": "route added", "http_method": "POST", "route": "/v1/y", "file": "r.py"}
        assert kind(routes=[row])["kind"] == "additive"

    def test_a_removed_symbol_still_used_is_breaking(self):
        got = kind([report(removed_callers={"helper": 2})])
        assert got["kind"] == "breaking"
        assert got["breaking"][0]["used_by"] == 2

    def test_a_signature_change_is_breaking_only_when_production_code_reaches_it(self):
        reached = kind([report(signature_changed=["f"], reached=4)])
        assert reached["kind"] == "breaking"
        assert reached["breaking"][0]["reached_symbols"] == 4
        unreached = kind([report(signature_changed=["f"], reached=0)])
        assert unreached["kind"] == "internal"
        assert unreached["signature_changed_unreached_total"] == 1

    def test_config_keys(self):
        removed = kind(config=[{"change": "removed", "path": "a.b", "file": "c.yml"}])
        added = kind(config=[{"change": "added", "path": "a.c", "file": "c.yml"}])
        changed = kind(config=[{"change": "changed", "path": "a.d", "file": "c.yml"}])
        assert (removed["kind"], added["kind"], changed["kind"]) == (
            "breaking", "additive", "internal")

    def test_rows_a_migration_inserts_are_additive_but_update_and_delete_are_not_judged(self):
        insert = kind(schema=[{"change": "insert into", "target": "vendor", "file": "m.sql"}])
        assert insert["kind"] == "additive"
        assert insert["additive"][0]["rule"] == "migration adds data"
        others = kind(schema=[{"change": c, "target": "vendor", "file": "m.sql"}
                              for c in ("update", "delete from", "truncate table")])
        assert others["kind"] == "internal"

    def test_migrations(self):
        drop = kind(schema=[{"change": "drop column", "target": "t", "file": "m.sql"}])
        create = kind(schema=[{"change": "create table", "target": "t", "file": "m.sql"}])
        alter = kind(schema=[{"change": "alter table", "target": "t", "file": "m.sql"}])
        assert (drop["kind"], create["kind"], alter["kind"]) == ("breaking", "additive",
                                                                "internal")

    def test_breaking_wins_over_additive_and_reasons_are_capped_with_exact_totals(self):
        many = [report(path=f"f{i}.py", removed_callers={"x": 1}) for i in range(pck.MAX_REASONS + 10)]
        got = kind(many + [report(added=["n"])])
        assert got["kind"] == "breaking"
        assert len(got["breaking"]) == pck.MAX_REASONS
        assert got["breaking_total"] == pck.MAX_REASONS + 10
        assert got["additive_total"] == 1

    def test_thirty_rows_are_all_listed(self):
        many = [report(path=f"f{i}.py", removed_callers={"x": 1}) for i in range(30)]
        got = kind(many)
        assert len(got["breaking"]) == 30
        assert got["breaking_total"] == 30


class TestSize:
    def totals(self, **kw):
        base = {"files": 2, "reached": 3, "endpoints": 0, "external_callers": 0}
        base.update(kw)
        return base

    def size(self, totals=None, churn=..., **kw):
        args = dict(totals=totals or self.totals(), churn={} if churn is ... else churn,
                    changed_file_lines=200, repo_lines=100_000, reached_files=1,
                    lower_bound=False)
        args.update(kw)
        return pck.size_signal(**args)

    def test_a_small_change(self):
        got = self.size(churn={"a.py": (10, 5)})
        assert got["band"] == "small"
        assert got["drivers"] == []
        assert got["lines"]["changed"] == 15

    def test_the_band_is_the_largest_dimension_and_names_its_driver(self):
        got = self.size(self.totals(external_callers=12))
        assert got["band"] == "large"
        assert got["drivers"] == ["external_callers"]

    def test_lines_change_the_band(self):
        got = self.size(churn={"a.py": (1500, 600)})
        assert got["band"] == "very_large"
        assert "lines_changed" in got["drivers"]

    def test_percentages(self):
        got = self.size(churn={"a.py": (50, 50)}, changed_file_lines=300)
        assert got["lines"]["pct_of_changed_files"] == 28.57  # 100 of 300 head lines + 50 deleted
        assert got["lines"]["pct_of_repo_code"] == 0.1

    def test_no_line_counts_leaves_lines_out_and_still_grades_the_rest(self):
        got = self.size(self.totals(endpoints=40), churn=None)
        assert got["lines"] is None
        assert got["band"] == "very_large"

    def test_a_zero_denominator_gives_no_percentage(self):
        got = self.size(churn={"a.py": (1, 1)}, changed_file_lines=0, repo_lines=0)
        assert got["lines"]["pct_of_repo_code"] is None

    def test_a_truncated_reach_is_marked_a_lower_bound(self):
        assert self.size(lower_bound=True)["lower_bound"] is True
        assert "lower_bound" not in self.size()

    def test_the_thresholds_and_basis_travel_with_the_answer(self):
        got = self.size()
        assert set(got["thresholds"]) == set(pck.SIZE_THRESHOLDS)
        assert "not the repository's history" in got["basis"]


@pytest.mark.parametrize("path, counted", [
    (".claude/learning-judge.json", False),
    (".claude/settings.local.json", False),
    ("pkg/.claude/x.yml", False),
    (".vscode/settings.json", False),
    (".idea/workspace.xml", False),
    (".github/workflows/deploy.yml", True),
    (".github/actions/setup/action.yaml", True),
    ("src/main/resources/application.yml", True),
    ("claude/settings.json", True),
    ("package-lock.json", False),
])
def test_tooling_settings_are_not_config_but_workflows_are(path, counted):
    assert pbr.is_config_file(path) is counted


@pytest.mark.parametrize("path, migration", [
    ("src/main/resources/db/migration/V1__x.sql", True),
    ("src/main/resources/db/migration/common/V1.14__triton.sql", True),
    ("db/migrations/a/b/c/V3__x.sql", True),
    ("migration/V1__x.sql", True),
    ("src/main/resources/db/migration/readme.md", False),
    ("src/main/sql/V1__x.sql", False),
    ("src/migrationfoo/V1__x.sql", False),
])
def test_migrations_are_found_in_subfolders_of_the_migration_directory(path, migration):
    assert pbr.is_migration(path) is migration


def test_sql_changes_reads_inserted_rows_once_and_ignores_clauses_and_comments():
    sql = (
        "-- insert into commented_out (id) values (1);\n"
        "/* delete from also_commented */\n"
        "CREATE TABLE vendor (id int, owner int REFERENCES o(id) ON DELETE CASCADE);\n"
        "INSERT INTO vendor (id) VALUES (1);\n"
        "INSERT INTO vendor (id) VALUES (2);\n"
        "INSERT INTO public.flag (id) VALUES (1)\n"
        "  ON CONFLICT (id) DO\n  UPDATE SET id = 1;\n"
        "UPDATE vendor SET id = 3; DELETE FROM old_vendor;\n"
        "  update_time_is_not_a_statement int;\n"
    )
    rows = [(r["change"], r["target"]) for r in pbr.sql_changes("V2__x.sql", sql)]
    assert rows == [
        ("create table", "vendor"), ("insert into", "vendor"), ("insert into", "public.flag"),
        ("update", "vendor"), ("delete from", "old_vendor"),
    ]


def test_many_inserts_into_one_table_do_not_crowd_out_the_ddl():
    sql = "".join(f"INSERT INTO t (id) VALUES ({i});\n" for i in range(200))
    sql += "ALTER TABLE t ADD COLUMN x int;\n"
    rows = pbr.sql_changes("V3__x.sql", sql, limit=5)
    assert [(r["change"], r["target"]) for r in rows] == [
        ("insert into", "t"), ("alter table", "t")]


def test_sql_comments_are_removed_and_an_unterminated_one_runs_to_the_end():
    sql = ("/* a\n insert into hidden */ INSERT INTO shown (id) VALUES (1); -- delete from gone\n"
           "ALTER TABLE t ADD COLUMN x int; /* never closed\n DROP TABLE hidden_too;")
    rows = [(r["change"], r["target"]) for r in pbr.sql_changes("V4__x.sql", sql)]
    assert rows == [("insert into", "shown"), ("alter table", "t")]


def test_a_file_of_unterminated_comment_openers_is_read_in_one_pass():
    import time

    started = time.monotonic()
    assert pbr.sql_changes("V5__x.sql", "/* " * 330_000) == []
    assert time.monotonic() - started < 2.0


def git(cwd, *args):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True,
                   env={"GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_SYSTEM": "/dev/null",
                        "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
                        "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t",
                        "PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin"})


def test_diff_numstat_counts_lines_per_file_including_renames_and_binaries(tmp_path):
    repo = str(tmp_path)
    git(repo, "init", "-q", "-b", "main")
    (tmp_path / "keep.py").write_text("".join(f"l{i}\n" for i in range(10)))
    (tmp_path / "old_name.py").write_text("".join(f"r{i}\n" for i in range(20)))
    (tmp_path / "gone.py").write_text("x\ny\nz\n")
    (tmp_path / "img.bin").write_bytes(b"\x00\x01\x02")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "base")
    (tmp_path / "keep.py").write_text("".join(f"l{i}\n" for i in range(10)) + "extra\n" * 4)
    git(repo, "mv", "old_name.py", "new_name.py")
    (tmp_path / "gone.py").unlink()
    (tmp_path / "img.bin").write_bytes(b"\x00\x09\x09\x09")
    (tmp_path / "added.py").write_text("a\nb\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "change")
    rows = pbr.diff_numstat(repo, "HEAD~1", "HEAD", True)
    assert rows["keep.py"] == (4, 0)
    assert rows["gone.py"] == (0, 3)
    assert rows["added.py"] == (2, 0)
    assert rows["new_name.py"] == (0, 0)
    assert rows["img.bin"] == (0, 0)


@pytest.mark.parametrize("params_a, params_b, changed", [
    ("(a, b)", "(a, b)", False),
    ("(a,  b)", "(a, b)", False),
    ("(a, b)", "(a, b, c)", True),
])
def test_signature_comparison_folds_whitespace(params_a, params_b, changed):
    a = SimpleNamespace(params=params_a, return_type="int")
    b = SimpleNamespace(params=params_b, return_type="int")
    assert (pbr._signature(a) != pbr._signature(b)) is changed
