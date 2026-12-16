#!/usr/bin/env python3
#
# (C) Copyright 2026 Diomidis Spinellis
# (C) Copyright 2026 Ujjwal Aggarwal
#
# This file is part of CScout.
#
# CScout is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# CScout is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with CScout.  If not, see <http://www.gnu.org/licenses/>.
#

import contextlib
import json
import os
import sqlite3
import subprocess
import tempfile
import textwrap
import threading
import unittest
import urllib.request
import urllib.error
from http.server import HTTPServer

import csapi


class TestCsapi(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        db_fd, cls.db_path = tempfile.mkstemp()
        os.close(db_fd)
        has_db_path = hasattr(csapi, "_db_path")
        orig_db_path = getattr(csapi, "_db_path", None)
        csapi._db_path = cls.db_path

        def restore_db_path():
            if has_db_path:
                csapi._db_path = orig_db_path
            elif hasattr(csapi, "_db_path"):
                delattr(csapi, "_db_path")

        cls.addClassCleanup(restore_db_path)

        base_dir = os.path.dirname(os.path.abspath(__file__))
        cscout_bin = os.environ.get("CSCOUT", os.path.join(base_dir, "build", "cscout"))

        cls.c_file_path = os.path.join(base_dir, "test", "c", "test_csapi_sample.c")
        cls.extra_c_file_path = os.path.join(base_dir, "test", "c", "test_csapi_extra.c")
        cls.ws_spec_path = os.path.join(base_dir, "test_ws.ws")
        cls.project_cs_path = os.path.join(base_dir, "test_project.cs")

        def remove_file(path):
            with contextlib.suppress(FileNotFoundError):
                os.remove(path)

        for path in (
            cls.db_path,
            cls.c_file_path,
            cls.extra_c_file_path,
            cls.ws_spec_path,
            cls.project_cs_path,
        ):
            cls.addClassCleanup(remove_file, path)

        with open(cls.c_file_path, "w", encoding="utf-8") as f:
            f.write(textwrap.dedent("""\
                int sample_global_var = 1;
                void sample_global_func(void) {
                }
                #define SAMPLE_MACRO 42
                static void sample_static_func(void) {
                    sample_global_func();
                }
                extern int sample_shared_var;
                #define SAMPLE_FUN_MACRO(x) (x)
            """))

        with open(cls.extra_c_file_path, "w", encoding="utf-8") as f:
            f.write(textwrap.dedent("""\
                extern int sample_shared_var;
                int sample_shared_var = 2;
                const char *sample_str = "hello";
                #if 0
                int skipped_unprocessed_line = 0;
                #endif
            """))

        with open(cls.ws_spec_path, "w", encoding="utf-8") as f:
            f.write(textwrap.dedent("""\
                workspace TestWS {
                    ipath "../include/stdc"
                    directory test/c {
                        project TestProject {
                            file test_csapi_sample.c
                            file test_csapi_extra.c
                        }
                    }
                }
            """))

        cswc_res = subprocess.run(
            ["perl", "cswc.pl", "-d", "../example/.cscout", "test_ws.ws"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            cwd=base_dir
        )
        if cswc_res.returncode != 0:
            raise RuntimeError(f"cswc.pl failed: {cswc_res.stderr}")

        with open(cls.project_cs_path, "w", encoding="utf-8") as f:
            f.write(cswc_res.stdout)

        cscout_res = subprocess.run(
            [cscout_bin, "-s", "sqlite", "test_project.cs"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            cwd=base_dir
        )
        if cscout_res.returncode != 0:
            raise RuntimeError(f"cscout failed: {cscout_res.stderr}")

        with contextlib.closing(sqlite3.connect(cls.db_path)) as conn:
            conn.executescript(cscout_res.stdout)

            cursor = conn.cursor()
            cursor.execute("SELECT EID FROM IDS WHERE NAME = 'sample_global_var'")
            cls.eid_global_var = cursor.fetchone()[0]
            cursor.execute("SELECT FID FROM FILES WHERE NAME LIKE '%test_csapi_sample.c'")
            cls.fid_sample = cursor.fetchone()[0]
            cursor.execute("SELECT ID FROM FUNCTIONS WHERE NAME = 'sample_global_func'")
            cls.fnid_global_func = cursor.fetchone()[0]
            cursor.execute("SELECT ID FROM FUNCTIONS WHERE NAME = 'sample_static_func'")
            cls.fnid_static_func = cursor.fetchone()[0]

        cls.server = HTTPServer(("127.0.0.1", 0), csapi.Handler)
        cls.port = cls.server.server_address[1]
        cls.server_thread = threading.Thread(target=cls.server.serve_forever)
        cls.server_thread.daemon = True
        cls.server_thread.start()

        def stop_server():
            # Hit /quit first because the server checks an internal flag on that
            # endpoint; server.shutdown() alone does not trigger it.
            with contextlib.suppress(Exception):
                req = urllib.request.Request(f"http://127.0.0.1:{cls.port}/quit")
                with urllib.request.urlopen(req):
                    pass
            with contextlib.suppress(Exception):
                cls.server.shutdown()
                cls.server_thread.join(timeout=2)
            with contextlib.suppress(Exception):
                cls.server.server_close()

        cls.addClassCleanup(stop_server)

    def get_json(self, path):
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}")
        with urllib.request.urlopen(req) as response:
            self.assertEqual(response.status, 200)
            return json.loads(response.read().decode("utf-8"))

    def get_error_json(self, path, expected_status):
        with self.assertRaises(urllib.error.HTTPError) as cm:
            self.get_json(path)
        try:
            self.assertEqual(cm.exception.code, expected_status)
            data = json.loads(cm.exception.read().decode("utf-8"))
            self.assertIn("error", data)
            return data
        finally:
            cm.exception.close()

    def test_status(self):
        data = self.get_json("/status")
        self.assertEqual(data["status"], "ok")
        self.assertTrue(data["indexes_ready"])
        self.get_error_json("/nonexistent", 404)

    def test_identifiers(self):
        data = self.get_json("/identifiers")
        self.assertGreater(len(data), 0)
        self.assertEqual(
            [r["EID"] for r in data], sorted(r["EID"] for r in data))

        cases = [
            ("/identifiers?unused=1", ["sample_global_var"], ["sample_global_func"]),
            ("/identifiers?unused=TRUE", ["sample_global_var"], ["sample_global_func"]),
            ("/identifiers?readonly=1", [], ["sample_global_var"]),
            ("/identifiers?macro=1", ["SAMPLE_MACRO"], ["sample_global_var"]),
            ("/identifiers?fun=1", ["sample_global_func"], ["sample_global_var"]),
            ("/identifiers?lscope=1", ["sample_global_var"], ["sample_static_func"]),
            ("/identifiers?cscope=1", ["sample_static_func"], ["sample_global_var"]),
            ("/identifiers?macroarg=1", ["x"], ["sample_global_var"]),
            ("/identifiers?ordinary=1", ["sample_global_var"], ["SAMPLE_MACRO"]),
            ("/identifiers?file_spanning=1", ["sample_shared_var"], ["sample_global_var"]),
            ("/identifiers?not_file_spanning=1", ["sample_global_var"], ["sample_shared_var"]),
            ("/identifiers?file_spanning=1&not_file_spanning=0", ["sample_shared_var"], ["sample_global_var"]),
            ("/identifiers?file_spanning=0&not_file_spanning=1", ["sample_global_var"], ["sample_shared_var"]),
            ("/identifiers?query=unused_project", ["sample_global_var"], ["sample_static_func", "sample_global_func"]),
            ("/identifiers?query=file_spanning", ["sample_shared_var"], ["sample_global_var"]),
            ("/identifiers?query=static_funs", ["sample_global_func"], ["sample_static_func"]),
            ("/identifiers?query=should_be_static", ["sample_global_func"], ["sample_static_func"]),
            ("/identifiers?name=sample_global_&name_ne=sample_global_func", ["sample_global_var"], ["sample_global_func"]),
            ("/identifiers?name=_", ["sample_global_var"], ["x", "main"]),
        ]
        for query, expected_in, expected_out in cases:
            with self.subTest(query=query):
                names = {r["NAME"] for r in self.get_json(query)}
                for name in expected_in:
                    self.assertIn(name, names)
                for name in expected_out:
                    self.assertNotIn(name, names)

        for inactive_path in (
            "/identifiers?unused=0",
            "/identifiers?unused=False",
            "/identifiers?readonly=0",
            "/identifiers?file_spanning=0",
            "/identifiers?not_file_spanning=0",
            "/identifiers?file_spanning=0&not_file_spanning=0",
        ):
            with self.subTest(inactive_path=inactive_path):
                self.assertEqual(self.get_json(inactive_path), data)

        data_search = self.get_json("/identifiers?name=sample_global_func")
        self.assertEqual([r["NAME"] for r in data_search], ["sample_global_func"])

        self.assertEqual(self.get_json("/identifiers?name=%25"), [])
        self.assertEqual(self.get_json("/identifiers?name=%5C"), [])

        data_paged = self.get_json("/identifiers?limit=1&offset=1")
        self.assertEqual(len(data_paged), 1)
        self.assertEqual(data_paged[0]["EID"], data[1]["EID"])
        self.assertEqual(self.get_json("/identifiers?limit=0"), [])

        max_ok = "&".join(f"p{i}=1" for i in range(64))
        self.assertGreater(len(self.get_json(f"/identifiers?{max_ok}")), 0)

        too_many = "&".join(f"p{i}=1" for i in range(65))
        for bad_path in (
            "/identifiers?query=nonexistent",
            "/identifiers?query=",
            "/identifiers?unused=bogus",
            "/identifiers?unused=",
            "/identifiers?file_spanning=1&not_file_spanning=1",
            "/identifiers?limit=-1",
            "/identifiers?limit=10001",
            "/identifiers?limit=9223372036854775808",
            "/identifiers?limit=1_000",
            "/identifiers?limit=%2B10",
            "/identifiers?limit=%2010%20",
            "/identifiers?limit=abc",
            "/identifiers?limit=",
            "/identifiers?offset=-1",
            "/identifiers?offset=9223372036854775808",
            "/identifiers?offset=abc",
            "/identifiers?offset=",
            "/identifiers?limit=1&limit=-1",
            "/identifiers?unused=1&unused=0",
            f"/identifiers?{too_many}",
        ):
            with self.subTest(path=bad_path):
                self.get_error_json(bad_path, 400)

    def test_identifier(self):
        data = self.get_json(f"/identifier?eid={self.eid_global_var}")
        self.assertEqual(data["identifier"]["NAME"], "sample_global_var")
        self.assertEqual(len(data["locations"]), 1)
        self.assertEqual(data["locations"][0]["LNUM"], 1)

        self.get_error_json("/identifier?eid=9223372036854775807", 404)
        self.get_error_json("/identifier?eid=-9223372036854775808", 404)
        for bad_path in (
            "/identifier",
            "/identifier?eid=",
            "/identifier?eid=%2B1",
            "/identifier?eid=9223372036854775808",
            "/identifier?eid=-9223372036854775809",
            f"/identifier?eid={self.eid_global_var}&limit=-1",
        ):
            with self.subTest(path=bad_path):
                self.get_error_json(bad_path, 400)

    def test_files(self):
        data = self.get_json("/files")
        self.assertEqual(
            [(f["NAME"], f["FID"]) for f in data],
            sorted((f["NAME"], f["FID"]) for f in data))
        self.assertTrue(any(f["NAME"].endswith("test_csapi_sample.c") for f in data))

        cases = [
            ("/files?writable=1", ["test_csapi_sample.c"], ["test_project.cs"]),
            ("/files?ro=1", ["test_project.cs"], ["test_csapi_sample.c"]),
            ("/files?writable=1&ro=0", ["test_csapi_sample.c"], ["test_project.cs"]),
            ("/files?writable=0&ro=1", ["test_project.cs"], ["test_csapi_sample.c"]),
            ("/files?has_strings=1", ["test_csapi_extra.c"], ["test_csapi_sample.c"]),
            ("/files?has_strings=1&with_strings=1", ["test_csapi_extra.c"], ["test_csapi_sample.c"]),
            ("/files?has_strings=1&with_strings=0", ["test_csapi_extra.c"], ["test_csapi_sample.c"]),
            ("/files?unprocessed=1", ["test_csapi_extra.c"], ["test_csapi_sample.c"]),
            ("/files?has_unused=1", ["test_csapi_sample.c"], ["test_project.cs"]),
            ("/files?query=with_strings&has_strings=1&writable=1", ["test_csapi_extra.c"], ["test_csapi_sample.c"]),
            ("/files?query=with_unused_project", ["test_csapi_sample.c", "test_csapi_extra.c"], ["test_project.cs"]),
            ("/files?query=with_unused_file", ["test_csapi_sample.c"], ["test_csapi_extra.c"]),
            ("/files?fre=_", ["test_csapi_sample.c"], ["stdio.h"]),
        ]
        for query, expected_in, expected_out in cases:
            with self.subTest(query=query):
                basenames = {os.path.basename(f["NAME"]) for f in self.get_json(query)}
                for name in expected_in:
                    self.assertIn(name, basenames)
                for name in expected_out:
                    self.assertNotIn(name, basenames)

        for inactive_path in (
            "/files?writable=0",
            "/files?ro=0",
            "/files?writable=0&ro=0",
            "/files?has_strings=0",
        ):
            with self.subTest(inactive_path=inactive_path):
                self.assertEqual(self.get_json(inactive_path), data)

        data_fre = self.get_json("/files?fre=extra")
        self.assertEqual(len(data_fre), 1)
        self.assertTrue(data_fre[0]["NAME"].endswith("test_csapi_extra.c"))

        self.assertEqual(
            self.get_json("/files?with_strings=1"),
            self.get_json("/files?has_strings=1"))
        self.assertEqual(self.get_json("/files?fre=%25"), [])
        self.assertEqual(self.get_json("/files?fre=%5C"), [])
        self.assertEqual(self.get_json("/files?no_statements=1"), [])
        self.assertEqual(self.get_json("/files?h_with_includes=1"), [])

        for bad_path in (
            "/files?query=nonexistent",
            "/files?query=",
            "/files?writable=2",
            "/files?has_strings=bogus",
            "/files?writable=1&ro=1",
        ):
            with self.subTest(path=bad_path):
                self.get_error_json(bad_path, 400)

    def test_filemetrics(self):
        data = self.get_json(f"/filemetrics?fid={self.fid_sample}")
        self.assertEqual(len(data), 2)
        self.assertIn("NSTMT", data[0])

    def test_functions(self):
        data = self.get_json("/functions")
        self.assertTrue(any(f["NAME"] == "sample_global_func" for f in data))
        self.assertTrue(any(f["NAME"] == "sample_static_func" for f in data))
        self.assertEqual([f["ID"] for f in data], sorted(f["ID"] for f in data))

        data_paged = self.get_json("/functions?limit=1&offset=1")
        self.assertEqual(len(data_paged), 1)
        self.assertEqual(data_paged[0]["ID"], data[1]["ID"])

        cases = [
            ("/functions?declared=1", ["sample_global_func"], ["SAMPLE_FUN_MACRO"]),
            ("/functions?filescoped=1", ["sample_static_func"], ["sample_global_func"]),
            ("/functions?defined=1", ["sample_global_func"], ["main"]),
            ("/functions?ismacro=1", ["SAMPLE_FUN_MACRO"], ["sample_global_func"]),
            ("/functions?fanin=0", ["sample_static_func"], ["sample_global_func"]),
            ("/functions?fanin=1", ["sample_global_func"], ["sample_static_func"]),
            ("/functions?max_fanin=0", ["sample_static_func"], ["sample_global_func"]),
            ("/functions?max_fanin=1", ["sample_static_func", "sample_global_func"], []),
            ("/functions?fanin=1&max_fanin=1", ["sample_global_func"], ["sample_static_func"]),
            ("/functions?query=file_scoped", ["sample_static_func"], ["sample_global_func"]),
            ("/functions?name=_", ["sample_global_func"], ["main"]),
        ]
        for query, expected_in, expected_out in cases:
            with self.subTest(query=query):
                names = {f["NAME"] for f in self.get_json(query)}
                for name in expected_in:
                    self.assertIn(name, names)
                for name in expected_out:
                    self.assertNotIn(name, names)

        for inactive_path in (
            "/functions?declared=0",
            "/functions?filescoped=0",
            "/functions?defined=0",
        ):
            with self.subTest(inactive_path=inactive_path):
                self.assertEqual(self.get_json(inactive_path), data)

        self.assertEqual(self.get_json("/functions?name=%25"), [])
        self.assertEqual(self.get_json("/functions?name=%5C"), [])

        for bad_path in (
            "/functions?query=nonexistent",
            "/functions?query=",
            "/functions?defined=bogus",
            "/functions?fanin=abc",
            "/functions?fanin=-1",
            "/functions?fanin=%200%20",
            "/functions?fanin=9223372036854775808",
            "/functions?max_fanin=abc",
            "/functions?max_fanin=-1",
            "/functions?max_fanin=9223372036854775808",
            "/functions?fanin=2&max_fanin=1",
            "/functions?limit=-1",
            "/functions?limit=10001",
            "/functions?offset=abc",
        ):
            with self.subTest(path=bad_path):
                self.get_error_json(bad_path, 400)

    def test_funmetrics(self):
        data = self.get_json(f"/funmetrics?fnid={self.fnid_static_func}")
        self.assertEqual(len(data), 2)
        post_cpp = next(r for r in data if r["PRECPP"] == 0)
        self.assertEqual(post_cpp["FANOUT"], 1)

    def test_callers(self):
        data = self.get_json(f"/callers?fnid={self.fnid_global_func}")
        self.assertTrue(any(f["NAME"] == "sample_static_func" for f in data))

    def test_callees(self):
        data = self.get_json(f"/callees?fnid={self.fnid_static_func}")
        self.assertTrue(any(f["NAME"] == "sample_global_func" for f in data))

    def test_projects(self):
        data = self.get_json("/projects")
        self.assertTrue(any(p["NAME"] == "TestProject" for p in data))

    def test_rename_preview(self):
        data = self.get_json(f"/rename/preview?eid={self.eid_global_var}&newname=renamed_var")
        self.assertEqual(data["eid"], self.eid_global_var)
        self.assertEqual(data["old_name"], "sample_global_var")
        self.assertEqual(data["new_name"], "renamed_var")
        self.assertEqual(data["total_replacements"], 1)
        self.assertEqual(len(data["locations"]), 1)

    def test_attributes_identifiers(self):
        data = self.get_json("/attributes/identifiers")
        self.assertGreater(len(data), 0)
        self.assertTrue(any(a["id"] == "READONLY" for a in data))
        self.assertTrue(any(a["id"] == "FUN" for a in data))

    def test_attributes_files(self):
        data = self.get_json("/attributes/files")
        self.assertGreater(len(data), 0)
        self.assertTrue(any(a["id"] == "NLINE" for a in data))
        self.assertTrue(any(a["id"] == "NSTMT" for a in data))

    def test_filegraph_validation(self):
        self.get_error_json("/filegraph/include?writable=bogus", 400)
        self.get_error_json("/filegraph/data?writable=", 400)


class TestCsapiHelpers(unittest.TestCase):
    def test_rows_to_list(self):
        with contextlib.closing(sqlite3.connect(":memory:")) as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            cursor.execute("CREATE TABLE t (a INT, b TEXT)")
            cursor.execute("INSERT INTO t VALUES (1, 'hello')")
            row = cursor.execute("SELECT * FROM t").fetchone()
            res = csapi.rows_to_list([row])
            self.assertEqual(res, [{"a": 1, "b": "hello"}])

    def test_ensure_index_readonly(self):
        fd, ro_db = tempfile.mkstemp()
        os.close(fd)
        try:
            with contextlib.closing(sqlite3.connect(ro_db)) as conn:
                conn.execute("CREATE TABLE T (A INT)")
                conn.commit()
            with contextlib.closing(
                sqlite3.connect(f"file:{ro_db}?mode=ro", uri=True)
            ) as ro_conn:
                csapi.ensure_index(ro_conn, "T", ["A"])
        finally:
            os.remove(ro_db)

    def test_get_param(self):
        qs = {"a": ["first", "second"], "b": []}
        self.assertEqual(csapi.get_param(qs, "a"), "first")
        self.assertIsNone(csapi.get_param(qs, "b"))
        self.assertEqual(csapi.get_param(qs, "c", "default_val"), "default_val")

    def test_get_bool_param(self):
        for raw in ("1", "true", "TRUE", "yes", "YES"):
            self.assertTrue(csapi.get_bool_param({"x": [raw]}, "x"))
        for raw in ("0", "false", "False", "no", "No"):
            self.assertFalse(csapi.get_bool_param({"x": [raw]}, "x"))
        for bad in ("other", "", " true "):
            with self.assertRaises(csapi.MissingParameterError):
                csapi.get_bool_param({"x": [bad]}, "x")
        self.assertFalse(csapi.get_bool_param({}, "missing"))

    def test_get_required_param(self):
        qs = {"a": ["hello"], "empty": [""]}
        self.assertEqual(csapi.get_required_param(qs, "a"), "hello")
        with self.assertRaises(csapi.MissingParameterError):
            csapi.get_required_param(qs, "missing")
        with self.assertRaises(csapi.MissingParameterError):
            csapi.get_required_param(qs, "empty")

    def test_get_required_int_param(self):
        qs = {
            "a": ["42"],
            "min": ["-9223372036854775808"],
            "max": ["9223372036854775807"],
            "zeros": ["0" * 25 + "1"],
            "b": ["not_an_int"],
            "plus": ["+42"],
            "space": [" 42 "],
            "empty": [""],
            "underflow": ["-9223372036854775809"],
            "overflow": ["9223372036854775808"],
            "unicode": ["\u0661\u0662"],
            "underscore": ["1_0"],
        }
        self.assertEqual(csapi.get_required_int_param(qs, "a"), 42)
        self.assertEqual(csapi.get_required_int_param(qs, "min"), -(1 << 63))
        self.assertEqual(csapi.get_required_int_param(qs, "max"), (1 << 63) - 1)
        self.assertEqual(csapi.get_required_int_param(qs, "zeros"), 1)
        for bad_key in (
            "b", "plus", "space", "empty", "underflow",
            "overflow", "unicode", "underscore", "missing",
        ):
            with self.assertRaises(csapi.MissingParameterError):
                csapi.get_required_int_param(qs, bad_key)

    def test_get_paging_params(self):
        self.assertEqual(csapi.get_paging_params({"limit": ["10"], "offset": ["20"]}), (10, 20))
        self.assertEqual(csapi.get_paging_params({}), (1000, 0))
        self.assertEqual(csapi.get_paging_params({"limit": ["0"], "offset": ["0"]}), (0, 0))
        self.assertEqual(
            csapi.get_paging_params({"limit": ["10000"], "offset": ["9223372036854775807"]}),
            (10000, (1 << 63) - 1))

        for bad_qs in (
            {"limit": ["-1"]},
            {"limit": ["10001"]},
            {"limit": ["9223372036854775808"]},
            {"limit": ["+10"]},
            {"limit": [" 10 "]},
            {"limit": ["not_an_int"]},
            {"limit": [""]},
            {"offset": ["-5"]},
            {"offset": ["9223372036854775808"]},
            {"offset": ["not_an_int"]},
            {"offset": [""]},
        ):
            with self.assertRaises(csapi.MissingParameterError):
                csapi.get_paging_params(bad_qs)

    def test_apply_saved_query(self):
        joins = []
        conditions = []
        distinct = csapi.apply_saved_query(
            "with_unused_project", csapi.SAVED_QUERIES_FILES, joins, conditions, False)
        self.assertTrue(distinct)
        self.assertEqual(len(joins), 1)

        csapi.apply_saved_query(
            "with_unused_file", csapi.SAVED_QUERIES_FILES, joins, conditions, distinct)
        self.assertEqual(len(joins), 1)

        with self.assertRaises(csapi.MissingParameterError):
            csapi.apply_saved_query(
                "bogus", csapi.SAVED_QUERIES_FILES, joins, conditions, False)
        with self.assertRaises(csapi.MissingParameterError):
            csapi.apply_saved_query(
                "", csapi.SAVED_QUERIES_FILES, joins, conditions, False)

    def test_build_where_clause(self):
        qs = {
            "unused": ["1"],
            "ro": ["0"],
            "name": ["a_b%c\\d"],
            "fanin": ["2"],
            "missing": ["123"]
        }
        filters = [
            ("unused", "UNUSED = ?", "bool"),
            ("macro", "MACRO = ?", "bool"),
            ("ro", "RO = ?", "bool"),
            ("name", "NAME LIKE ? ESCAPE '\\'", "like"),
            ("fanin", "FANIN = ?", "int", (0, csapi.SQLITE_INT64_MAX)),
        ]
        conditions, params = csapi.build_where_clause(qs, filters)
        self.assertEqual(conditions, ["UNUSED = ?", "NAME LIKE ? ESCAPE '\\'", "FANIN = ?"])
        self.assertEqual(params, [1, "%a\\_b\\%c\\\\d%", 2])

        for bad_qs in (
            {"fanin": ["abc"]},
            {"fanin": ["-1"]},
            {"fanin": ["9223372036854775808"]},
        ):
            with self.assertRaises(csapi.MissingParameterError):
                csapi.build_where_clause(bad_qs, filters)


if __name__ == "__main__":
    unittest.main()
