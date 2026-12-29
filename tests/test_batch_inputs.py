"""CLI regressions: never conflate cases or silently destroy the input on a rerun."""
import contextlib
import io
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from app import cli, run
from app.out import writer


class BatchInputs(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.cases = self.root / "cases.csv"
        self.cases.write_text("id,url\na,example.org\n")
        self.out = self.root / "output.jsonl"
        self.args = ["--cases", str(self.cases), "--out", str(self.out), "--runs-dir", tmp.name]

    def rejected(self, command, args, reason):
        errors = io.StringIO()
        with contextlib.redirect_stderr(errors), self.assertRaises(SystemExit) as exit_code:
            command(args)
        self.assertEqual(exit_code.exception.code, 2)
        self.assertIn(reason, errors.getvalue())
        self.assertNotIn("Traceback", errors.getvalue())

    def test_explicit_and_generated_suffixes_are_distinct(self):
        for ids in (["a", "a", "a-2", "a"], ["a-2", "a", "a", "a"]):
            self.cases.write_text("id,url\n" + "".join(f"{i},example.org/{i}\n" for i in ids))
            rows = run.read_cases(self.cases)
            for key in ("id", "slug"):
                self.assertEqual(len({r[key] for r in rows}), len(ids))
            self.assertEqual(rows, run.read_cases(self.cases))

    def test_csv_preamble_preserves_multiline_quote(self):
        self.cases.write_text('\ufeff# header\n\nid,url,product\na,example.org,"A\n# B"\n')
        self.assertEqual(run.read_cases(self.cases)[0]["product"], "A\n# B")

    def test_numeric_zero_id_survives(self):
        self.cases.write_text('{"url":"example.org","id":0}\n')
        self.assertEqual(run.read_cases(self.cases)[0]["id"], "0")

    def test_bad_rows_do_not_start_partial_batches(self):
        for data in ('{"url":"example.org"}\n{}', 'id,url\na,example.org\nb,\n'):
            self.cases.write_text(data)
            self.rejected(run.main, self.args, "case 2")
            self.assertFalse(self.out.exists())

    def test_invalid_budget_rejected_before_io(self):
        for value in ("nan", "inf", "0", "-2"):
            self.rejected(run.main, self.args + ["--wall-cap", value], "finite and positive")
        with mock.patch.dict(os.environ, CONC="0"):
            self.rejected(cli.main, ["batch", str(self.cases)], "concurrency must be positive")
        with mock.patch.dict(os.environ, WALL_CAP="invalid"):
            self.rejected(run.main, self.args, "--wall-cap")

    def test_invalid_run_id_rejected_before_output(self):
        with mock.patch.dict(os.environ, RUN_ID="../escape"):
            self.rejected(run.main, self.args, "RUN_ID")
        self.assertFalse(self.out.exists())

    def test_refuse_to_overwrite_cases_with_export(self):
        before = self.cases.read_bytes()
        for filename in (self.cases, self.cases.with_suffix(".jsonl")):
            self.rejected(cli.main, ["batch", str(self.cases), "--out", str(filename)], "distinct")
        self.assertEqual(self.cases.read_bytes(), before)

    def test_output_must_not_alias_a_source(self):
        os.link(self.cases, self.out)
        self.rejected(run.main, self.args, "distinct")
        self.out.unlink()
        self.out.symlink_to(self.cases)
        self.rejected(run.main, self.args, "distinct")
        self.rejected(run.main, ["--cases", str(self.cases), "--from-jsonl", str(self.cases)], "distinct")

    def test_only_preserves_corrupted_file_for_manual_recovery(self):
        before = b'{"id":"other","url":"example.com"}\n{"truncated":'
        self.out.write_bytes(before)
        self.rejected(run.main, self.args + ["--only", "a"], ":2: invalid verdict")
        self.assertEqual(self.out.read_bytes(), before)

    def test_distinct_trace_names_on_case_insensitive_volumes(self):
        rows = [({"id": key}, {"url": "example.org", "overall": "Green"}) for key in ("A", "a", "a_")]
        _, traces = writer.write_submission(rows, self.root)
        self.assertEqual(len({p.casefold() for p in traces}), 3)
        for i, trace in enumerate(traces, start=2):
            self.assertIn(f"#L{i})", Path(trace).read_text())
