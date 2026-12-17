#!/usr/bin/env python3
#
# (C) Copyright 2008-2026 Diomidis Spinellis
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
#
# csapi.py -- REST API server for querying a CScout SQLite database.
#
# After running:
#   cscout -s sqlite project.cs | sqlite3 project.db
# start this server with:
#   csapi project.db
#
# The server listens on localhost:8081 by default and exposes
# CScout analysis results as JSON.
#
# No external dependencies -- uses only the Python standard library.
#

import argparse
import contextlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import threading
import traceback
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlparse

SQLITE_INT64_MIN = -(1 << 63)
SQLITE_INT64_MAX = (1 << 63) - 1
MAX_PAGE_LIMIT = 10000
MAX_QUERY_PARAMS = 64
ASCII_INT_RE = re.compile(r"-?[0-9]+")
FILE_SPANNING_EXISTS_SQL = (
    "EXISTS (SELECT 1 FROM TOKENS t1 WHERE t1.EID = i.EID "
    "AND EXISTS (SELECT 1 FROM TOKENS t2 WHERE t2.EID = i.EID AND t2.FID != t1.FID))"
)
NOT_FILE_SPANNING_EXISTS_SQL = f"NOT {FILE_SPANNING_EXISTS_SQL}"


class MissingParameterError(ValueError):
    """Exception raised when a required query parameter is missing or invalid."""
    pass

SAVED_QUERIES_FILES = {
    # Matches cscout.cpp:2020 (xfilequery.html?writable=1)
    "writable": {"where": "f.RO = 0"},
    # Matches cscout.cpp:2019 (xfilequery.html?readonly=1)
    "readonly": {"where": "f.RO = 1"},
    # Matches cscout.cpp:2021 (xiquery.html?writable=1&a<is_lscope>=1&unused=1&match=L&qf=1)
    "with_unused_project": {
        "join": "JOIN TOKENS t ON t.FID = f.FID JOIN IDS i ON i.EID = t.EID",
        "where": "f.RO = 0 AND i.UNUSED = 1 AND i.LSCOPE = 1 AND i.READONLY = 0 AND i.MACROARG = 0",
        "distinct": True
    },
    # Matches cscout.cpp:2022 (xiquery.html?writable=1&a<is_cscope>=1&unused=1&match=L&qf=1)
    "with_unused_file": {
        "join": "JOIN TOKENS t ON t.FID = f.FID JOIN IDS i ON i.EID = t.EID",
        "where": "f.RO = 0 AND i.UNUSED = 1 AND i.CSCOPE = 1 AND i.READONLY = 0 AND i.MACROARG = 0",
        "distinct": True
    },
    # Matches cscout.cpp:2023 (c[em_nstmt]=0, fre=\.[cC]$)
    "no_statements": {
        "join": "JOIN FILEMETRICS fm ON fm.FID = f.FID",
        "where": "f.RO = 0 AND f.NAME LIKE '%.c' AND fm.PRECPP = 1 AND fm.NSTMT = 0"
    },
    # Matches cscout.cpp:2024 (c[em_nuline]>0)
    "unprocessed": {
        "join": "JOIN FILEMETRICS fm ON fm.FID = f.FID",
        "where": "f.RO = 0 AND fm.PRECPP = 1 AND fm.NULINE > 0"
    },
    # Matches cscout.cpp:2025 (c[em_nstring]>0)
    "with_strings": {
        "join": "JOIN FILEMETRICS fm ON fm.FID = f.FID",
        "where": "f.RO = 0 AND fm.PRECPP = 1 AND fm.NSTRING > 0"
    },
    # Matches cscout.cpp:2026 (c[em_nincfile]>0, fre=\.[hH]$)
    "h_with_includes": {
        "join": "JOIN FILEMETRICS fm ON fm.FID = f.FID",
        "where": "f.RO = 0 AND f.NAME LIKE '%.h' AND fm.PRECPP = 1 AND fm.NINCFILE > 0"
    }
}

_FILE_STRINGS_EXISTS_SQL = (
    "f.RO = 0 AND EXISTS (SELECT 1 FROM FILEMETRICS fm "
    "WHERE fm.FID = f.FID AND fm.PRECPP = 1 AND fm.NSTRING > 0)"
)
FILE_FLAG_EXISTS = {
    "has_unused": (
        "f.RO = 0 AND EXISTS (SELECT 1 FROM TOKENS t JOIN IDS i ON i.EID = t.EID "
        "WHERE t.FID = f.FID AND i.UNUSED = 1 AND i.READONLY = 0 AND i.MACROARG = 0)"
    ),
    "no_statements": (
        "f.RO = 0 AND f.NAME LIKE '%.c' AND EXISTS ("
        "SELECT 1 FROM FILEMETRICS fm WHERE fm.FID = f.FID "
        "AND fm.PRECPP = 1 AND fm.NSTMT = 0)"
    ),
    "unprocessed": (
        "f.RO = 0 AND EXISTS (SELECT 1 FROM FILEMETRICS fm "
        "WHERE fm.FID = f.FID AND fm.PRECPP = 1 AND fm.NULINE > 0)"
    ),
    "has_strings": _FILE_STRINGS_EXISTS_SQL,
    "with_strings": _FILE_STRINGS_EXISTS_SQL,
    "h_with_includes": (
        "f.RO = 0 AND f.NAME LIKE '%.h' AND EXISTS ("
        "SELECT 1 FROM FILEMETRICS fm WHERE fm.FID = f.FID "
        "AND fm.PRECPP = 1 AND fm.NINCFILE > 0)"
    ),
}

SAVED_QUERIES_IDS = {
    # Matches cscout.cpp:2068 (xiquery.html?a<is_readonly>=1&match=Y&qi=1)
    "readonly": {"where": "i.READONLY = 1"},
    # Matches cscout.cpp:2069 (xiquery.html?writable=1&match=Y&qi=1)
    "writable": {"where": "i.READONLY = 0"},
    # Matches cscout.cpp:2071 (xiquery.html?writable=1&a1=1&unused=1&match=L&qi=1)
    "unused_project": {"where": "i.UNUSED = 1 AND i.LSCOPE = 1 AND i.READONLY = 0 AND i.MACROARG = 0"},
    # Matches cscout.cpp:2072 (xiquery.html?writable=1&a0=1&unused=1&match=L&qi=1)
    "unused_file": {"where": "i.UNUSED = 1 AND i.CSCOPE = 1 AND i.READONLY = 0 AND i.MACROARG = 0"},
    # Matches cscout.cpp:2073 (xiquery.html?writable=1&a14=1&unused=1&match=L&qi=1)
    "unused_macros": {"where": "i.UNUSED = 1 AND i.MACRO = 1 AND i.READONLY = 0"},
    # Matches cscout.cpp:2070 (xiquery.html?writable=1&xfile=1&match=L&qi=1)
    "file_spanning": {"where": f"i.READONLY = 0 AND {FILE_SPANNING_EXISTS_SQL}"},
    # Matches cscout.cpp:2075 (match=T, a2=1, a1=1) and idquery.cpp:278.
    "static_vars": {"where": "i.READONLY = 0 AND i.UNUSED = 0 AND i.ORDINARY = 1 AND i.LSCOPE = 1 AND i.FUN = 0"
        " AND i.SUETAG = 0 AND i.SUMEMBER = 0 AND i.LABEL = 0 AND i.MACRO = 0 AND i.UNDEFMACRO = 0"
        " AND i.UNDEFEDMACRO = 0 AND i.REDEFEDSAMEMACRO = 0 AND i.REDEFEDDIFFMACRO = 0 AND i.MACROARG = 0"
        " AND i.CSCOPE = 0 AND i.TYPEDEF = 0 AND i.ENUM = 0 AND i.YACC = 0"
        f" AND i.NAME != 'main' AND {NOT_FILE_SPANNING_EXISTS_SQL}"},
    # Matches cscout.cpp:2076 (match=T, a2=1, a1=1, a5=1) and idquery.cpp:278, 
    "static_funs": {"where": "i.READONLY = 0 AND i.UNUSED = 0 AND i.ORDINARY = 1 AND i.LSCOPE = 1 AND i.FUN = 1"
        " AND i.SUETAG = 0 AND i.SUMEMBER = 0 AND i.LABEL = 0 AND i.MACRO = 0 AND i.UNDEFMACRO = 0"
        " AND i.UNDEFEDMACRO = 0 AND i.REDEFEDSAMEMACRO = 0 AND i.REDEFEDDIFFMACRO = 0 AND i.MACROARG = 0"
        " AND i.CSCOPE = 0 AND i.TYPEDEF = 0 AND i.ENUM = 0 AND i.YACC = 0"
        f" AND i.NAME != 'main' AND {NOT_FILE_SPANNING_EXISTS_SQL}"},
    # Internal query mapping to Eclass::is_unused() in eclass.cpp:186
    "unused": {"where": "i.UNUSED = 1 AND i.READONLY = 0 AND i.MACROARG = 0"},
    "should_be_static": {"where": "i.READONLY = 0 AND i.UNUSED = 0 AND i.ORDINARY = 1 AND i.LSCOPE = 1"
        " AND i.SUETAG = 0 AND i.SUMEMBER = 0 AND i.LABEL = 0 AND i.MACRO = 0 AND i.UNDEFMACRO = 0"
        " AND i.UNDEFEDMACRO = 0 AND i.REDEFEDSAMEMACRO = 0 AND i.REDEFEDDIFFMACRO = 0 AND i.MACROARG = 0"
        " AND i.CSCOPE = 0 AND i.TYPEDEF = 0 AND i.ENUM = 0 AND i.YACC = 0"
        f" AND i.NAME != 'main' AND {NOT_FILE_SPANNING_EXISTS_SQL}"},
    "functions": {"where": "i.FUN = 1"}
}

SAVED_QUERIES_FUNCTIONS = {
    # Matches cscout.cpp:2050 (xfunquery.html?writable=1&pscope=1)
    "project_scoped": {"where": "fi.RO = 0 AND f.FILESCOPED = 0"},
    # Matches cscout.cpp:2051 (xfunquery.html?writable=1&fscope=1)
    "file_scoped": {"where": "fi.RO = 0 AND f.FILESCOPED = 1"},
    # Matches cscout.cpp:2052 (xfunquery.html?writable=1&ncallers=0)
    "not_called": {"where": "fi.RO = 0 AND f.FANIN = 0"},
    # Matches cscout.cpp:2053 (xfunquery.html?writable=1&ncallers=1)
    "called_once": {"where": "fi.RO = 0 AND f.FANIN = 1"},
}

IDENTIFIER_CLASSES = [
    ("Tag for struct/union/enum", "SUETAG"),
    ("Member of struct/union", "SUMEMBER"),
    ("Label", "LABEL"),
    ("Ordinary identifier", "ORDINARY"),
    ("Macro", "MACRO"),
    ("Undefined macro", "UNDEFMACRO"),
    ("Undefed macro", "UNDEFEDMACRO"),
    ("Macro redefined with same value", "REDEFEDSAMEMACRO"),
    ("Macro redefined with different value", "REDEFEDDIFFMACRO"),
    ("Macro argument", "MACROARG"),
    ("File scope", "CSCOPE"),
    ("Project scope", "LSCOPE"),
    ("Typedef", "TYPEDEF"),
    ("Enumeration constant", "ENUM"),
    ("Yacc identifier", "YACC"),
    ("Function", "FUN"),
]


def ensure_index(conn: sqlite3.Connection, table: str, columns: list) -> None:
    """Ensure that an index exists on the specified table and columns."""
    index_name = f"idx_{table.lower()}_{'_'.join(columns).lower()}"
    columns_str = ", ".join(columns)
    try:
        conn.execute(
            f"CREATE INDEX IF NOT EXISTS {index_name} ON {table}({columns_str})"
        )
    except sqlite3.OperationalError as e:
        # Read-only databases cannot create missing indexes; queries still run unindexed.
        if "readonly" not in str(e).lower():
            raise


def get_db() -> sqlite3.Connection:
    """Open and return a new database connection."""
    conn = sqlite3.connect(_db_path, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def rows_to_list(rows) -> list:
    """Convert SQLite Row objects into standard Python dictionaries."""
    return [dict(r) for r in rows]


def get_param(qs, name, default=None):
    """Get a single string query parameter value by name."""
    vals = qs.get(name)
    return vals[0] if vals else default


def get_bool_param(qs, name):
    """Get a query parameter value and convert it to a boolean, defaulting to False."""
    v = get_param(qs, name)
    if v is None:
        return False
    low = v.lower()
    if low in ("1", "true", "yes"):
        return True
    if low in ("0", "false", "no"):
        return False
    raise MissingParameterError(f"{name} parameter must be a boolean")


def parse_strict_int(v: str, name: str,
                     min_value: int = SQLITE_INT64_MIN,
                     max_value: int = SQLITE_INT64_MAX) -> int:
    """Parse an ASCII base-10 integer (optional '-' only) within bounds."""
    if not ASCII_INT_RE.fullmatch(v):
        raise MissingParameterError(f"{name} parameter must be an integer")
    try:
        val = int(v)
    except ValueError:
        raise MissingParameterError(
            f"{name} parameter must be between {min_value} and {max_value}")
    if val < min_value or val > max_value:
        raise MissingParameterError(
            f"{name} parameter must be between {min_value} and {max_value}")
    return val


def get_optional_int_param(qs, name: str, default=None,
                           min_value: int = SQLITE_INT64_MIN,
                           max_value: int = SQLITE_INT64_MAX):
    """Get an optional integer parameter, raising MissingParameterError if invalid."""
    v = get_param(qs, name)
    if v is None:
        return default
    return parse_strict_int(v, name, min_value=min_value, max_value=max_value)


def get_required_param(qs, name: str) -> str:
    """Get a single non-empty string parameter or raise MissingParameterError."""
    v = get_param(qs, name)
    if not v:
        raise MissingParameterError(f"{name} parameter required")
    return v


def get_required_int_param(qs, name: str) -> int:
    """Get a required integer parameter within SQLite 64-bit bounds."""
    return parse_strict_int(get_required_param(qs, name), name)


def get_paging_params(qs) -> tuple:
    """Get limit and offset parameters for pagination."""
    return (
        get_optional_int_param(
            qs, "limit", default=1000, min_value=0, max_value=MAX_PAGE_LIMIT),
        get_optional_int_param(
            qs, "offset", default=0, min_value=0, max_value=SQLITE_INT64_MAX),
    )


def escape_like(val: str) -> str:
    """Escape SQL LIKE wildcard characters using backslash."""
    return val.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def merge_query_spec(sq, joins, conditions, distinct):
    """Merge a query spec dict's JOIN, WHERE, and DISTINCT clauses.

    Appends sq["join"] to joins and sq["where"] to conditions when present
    and not already included, and sets distinct to True if sq.get("distinct")
    is truthy.

    Example:
        >>> joins, conditions = [], []
        >>> merge_query_spec(
        ...     {
        ...         "join": "JOIN FILEMETRICS fm ON fm.FID = f.FID",
        ...         "where": "f.RO = 0 AND fm.NSTRING > 0",
        ...         "distinct": True,
        ...     },
        ...     joins,
        ...     conditions,
        ...     False,
        ... )
        True
        >>> joins
        ['JOIN FILEMETRICS fm ON fm.FID = f.FID']
        >>> conditions
        ['f.RO = 0 AND fm.NSTRING > 0']
    """
    if "join" in sq and sq["join"] not in joins:
        joins.append(sq["join"])
    if "where" in sq and sq["where"] not in conditions:
        conditions.append(sq["where"])
    if sq.get("distinct"):
        distinct = True
    return distinct


def apply_saved_query(query_name, saved_queries, joins, conditions, distinct):
    """Validate and merge a named query from saved_queries into SQL clauses."""
    if query_name is None:
        return distinct
    if query_name not in saved_queries:
        raise MissingParameterError("Invalid query parameter")
    return merge_query_spec(
        saved_queries[query_name], joins, conditions, distinct)


def build_where_clause(qs, filters) -> tuple:
    """Build dynamic WHERE conditions and parameters from filter definitions.

    filters is a sequence of (param_name, sql_cond, filter_type[, bounds])
    where filter_type is 'bool', 'str', 'like' (expects ESCAPE '\\'), or
    'int' with optional (min_value, max_value) bounds.
    """
    conditions = []
    params = []
    for item in filters:
        param_name, sql_cond, param_type, *bounds = item
        if param_type == "bool":
            if get_bool_param(qs, param_name):
                conditions.append(sql_cond)
                params.append(1)
        elif param_type == "str":
            val = get_param(qs, param_name)
            if val:
                conditions.append(sql_cond)
                params.append(val)
        elif param_type == "like":
            val = get_param(qs, param_name)
            if val:
                conditions.append(sql_cond)
                params.append(f"%{escape_like(val)}%")
        elif param_type == "int":
            min_v, max_v = bounds[0] if bounds else (SQLITE_INT64_MIN, SQLITE_INT64_MAX)
            val = get_optional_int_param(
                qs, param_name, min_value=min_v, max_value=max_v)
            if val is not None:
                conditions.append(sql_cond)
                params.append(val)
    return conditions, params


class Handler(BaseHTTPRequestHandler):
    """Custom HTTP request handler for the CScout REST API endpoints."""

    def log_message(self, fmt, *args):
        """Suppress per-request access log output."""
        pass

    def send_json(self, data, status=200):
        """Send a JSON response with CORS headers."""
        body = json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(body)

    def send_error_json(self, status, message):
        """Send a JSON formatted error response with the specified status code."""
        self.send_json({"error": message}, status)

    def do_GET(self):
        """Parse query string parameters and route GET requests to the endpoints."""
        parsed = urlparse(self.path)
        path = parsed.path

        conn = None
        try:
            try:
                qs = parse_qs(
                    parsed.query,
                    keep_blank_values=True,
                    max_num_fields=MAX_QUERY_PARAMS)
            except ValueError:
                raise MissingParameterError("Too many query parameters")

            for param_name, vals in qs.items():
                if len(vals) > 1:
                    raise MissingParameterError(
                        f"Duplicate {param_name} parameter")

            conn = get_db()
            if path == "/status":
                self.handle_status(conn, qs)
            elif path == "/quit":
                self.handle_quit()
            elif path == "/identifiers":
                self.handle_identifiers(conn, qs)
            elif path == "/identifier":
                self.handle_identifier(conn, qs)
            elif path == "/attributes/identifiers":
                self.handle_attributes_identifiers(conn, qs)
            elif path == "/attributes/files":
                self.handle_attributes_files(conn, qs)
            elif path == "/files":
                self.handle_files(conn, qs)
            elif path == "/filegraph/include":
                self.handle_filegraph_include(conn, qs)
            elif path == "/filegraph/compile":
                self.handle_filegraph_compile(conn, qs)
            elif path == "/filegraph/control":
                self.handle_filegraph_control(conn, qs)
            elif path == "/filegraph/data":
                self.handle_filegraph_data(conn, qs)
            elif path == "/filemetrics":
                self.handle_filemetrics(conn, qs)
            elif path == "/file/detail":
                self.handle_file_detail(conn, qs)
            elif path == "/functions":
                self.handle_functions(conn, qs)
            elif path == "/funmetrics":
                self.handle_funmetrics(conn, qs)
            elif path == "/callers":
                self.handle_callers(conn, qs)
            elif path == "/callees":
                self.handle_callees(conn, qs)
            elif path == "/projects":
                self.handle_projects(conn, qs)
            elif path == "/rename/preview":
                self.handle_rename_preview(conn, qs)
            elif path == "/rename/apply":
                self.handle_rename_apply(conn, qs)
            elif path == "/identifier/resolve":
                self.handle_identifier_resolve(conn, qs)
            elif path == "/identifier/detail":
                self.handle_identifier_detail(conn, qs)
            elif path == "/filemetrics/aggregate":
                self.handle_filemetrics_aggregate(conn, qs)
            elif path == "/funmetrics/aggregate":
                self.handle_funmetrics_aggregate(conn, qs)
            elif path == "/project/files":
                self.handle_project_files(conn, qs)
            elif path == "/callgraph":
                self.handle_callgraph(conn, qs)
            elif path == "/identifiers/counts":
                self.handle_identifiers_counts(conn, qs)
            elif path == "/identifiers/stats":
                self.handle_identifiers_stats(conn, qs)
            elif path == "/functions/counts":
                self.handle_functions_counts(conn, qs)
            elif path == "/functions/byname":
                self.handle_functions_byname(conn, qs)
            elif path == "/files/counts":
                self.handle_files_counts(conn, qs)
            else:
                self.send_error_json(404, "Unknown endpoint")
        except ConnectionError:
            pass
        except MissingParameterError as e:
            with contextlib.suppress(ConnectionError):
                self.send_error_json(400, str(e))
        except Exception:
            traceback.print_exc(file=sys.stderr)
            with contextlib.suppress(ConnectionError):
                self.send_error_json(500, "Internal server error")
        finally:
            if conn is not None:
                conn.close()

    def handle_status(self, conn, qs):
        """Handle /status requests."""
        self.send_json({
            "status": "ok",
            "indexes_ready": True,
        })

    def handle_quit(self):
        """Handle /quit requests to shut down the server gracefully."""
        self.send_json({"status": "quit"})
        # Shut down the server in a separate thread to avoid deadlock.
        threading.Thread(target=self.server.shutdown).start()

    def handle_identifiers(self, conn, qs):
        """Handle /identifiers requests."""
        ensure_index(conn, "IDS", ["NAME"])
        query = get_param(qs, "query")

        filters = [
            ("unused", "i.UNUSED = ?", "bool"),
            ("macro", "i.MACRO = ?", "bool"),
            ("fun", "i.FUN = ?", "bool"),
            ("readonly", "i.READONLY = ?", "bool"),
            ("lscope", "i.LSCOPE = ?", "bool"),
            ("cscope", "i.CSCOPE = ?", "bool"),
            ("macroarg", "i.MACROARG = ?", "bool"),
            ("ordinary", "i.ORDINARY = ?", "bool"),
            ("name", "i.NAME LIKE ? ESCAPE '\\'", "like"),
            ("name_ne", "i.NAME != ?", "str"),
        ]
        conditions, params = build_where_clause(qs, filters)

        file_spanning = get_bool_param(qs, "file_spanning")
        not_file_spanning = get_bool_param(qs, "not_file_spanning")
        if file_spanning and not_file_spanning:
            raise MissingParameterError(
                "Conflicting file_spanning and not_file_spanning parameters")
        if file_spanning:
            conditions.append(FILE_SPANNING_EXISTS_SQL)
        elif not_file_spanning:
            conditions.append(NOT_FILE_SPANNING_EXISTS_SQL)

        joins = []
        distinct = apply_saved_query(
            query, SAVED_QUERIES_IDS, joins, conditions, False)
        if any("TOKENS" in s for s in (*conditions, *joins)):
            ensure_index(conn, "TOKENS", ["EID", "FID"])

        limit, offset = get_paging_params(qs)

        join_str = " ".join(joins)
        where = ("WHERE " + " AND ".join(conditions)) if conditions else ""
        params += [limit, offset]

        distinct_str = "DISTINCT " if distinct else ""

        rows = conn.execute(
            f"SELECT {distinct_str}i.* FROM IDS i {join_str} {where} "
            f"ORDER BY i.EID LIMIT ? OFFSET ?",
            params).fetchall()
        self.send_json(rows_to_list(rows))

    def handle_identifiers_counts(self, conn, qs):
        """Handle /identifiers/counts, returns COUNT(*) per category in one query.

        This avoids downloading thousands of rows just to show folder counts in
        the Identifiers sidebar panel.
        """
        ensure_index(conn, "TOKENS", ["EID"])
        # Main counts from IDS (single pass)
        row = conn.execute("""
            SELECT
              COUNT(*) AS all_ids,
              SUM(CASE WHEN READONLY=1 THEN 1 ELSE 0 END) AS readonly,
              SUM(CASE WHEN READONLY=0 THEN 1 ELSE 0 END) AS writable,
              SUM(CASE WHEN UNUSED=1 AND LSCOPE=1 AND READONLY=0 AND MACROARG=0 THEN 1 ELSE 0 END) AS unused_project,
              SUM(CASE WHEN UNUSED=1 AND CSCOPE=1 AND READONLY=0 AND MACROARG=0 THEN 1 ELSE 0 END) AS unused_file,
              SUM(CASE WHEN UNUSED=1 AND MACRO=1 AND READONLY=0 THEN 1 ELSE 0 END) AS unused_macros
            FROM IDS
        """).fetchone()
        # File-spanning count (needs TOKENS join)
        file_spanning = conn.execute("""
            SELECT COUNT(*) FROM IDS
            WHERE READONLY=0
            AND EID IN (SELECT EID FROM TOKENS GROUP BY EID HAVING COUNT(DISTINCT FID) > 1)
        """).fetchone()[0]
        # Should-be-static: vars vs funs
        static_row = conn.execute("""
            SELECT
              SUM(CASE WHEN ORDINARY=1 AND FUN=0 THEN 1 ELSE 0 END) AS static_vars,
              SUM(CASE WHEN FUN=1 THEN 1 ELSE 0 END) AS static_funs
            FROM IDS
            WHERE READONLY=0 AND ORDINARY=1 AND LSCOPE=1 AND UNUSED=0 AND NAME != 'main'
            AND SUETAG=0 AND SUMEMBER=0 AND LABEL=0 AND MACRO=0 AND UNDEFMACRO=0
            AND UNDEFEDMACRO=0 AND REDEFEDSAMEMACRO=0 AND REDEFEDDIFFMACRO=0 AND MACROARG=0
            AND CSCOPE=0 AND TYPEDEF=0 AND ENUM=0 AND YACC=0
            AND EID NOT IN (SELECT EID FROM TOKENS GROUP BY EID HAVING COUNT(DISTINCT FID) > 1)
        """).fetchone()
        self.send_json({
            "all": row["all_ids"],
            "readonly": row["readonly"],
            "writable": row["writable"],
            "file_spanning": file_spanning,
            "unused_project": row["unused_project"],
            "unused_file": row["unused_file"],
            "unused_macros": row["unused_macros"],
            "static_vars": static_row["static_vars"] or 0,
            "static_funs": static_row["static_funs"] or 0,
        })

    def handle_identifiers_stats(self, conn, qs):
        """Handle /identifiers/stats, returns counts and name-length stats per identifier class.

        TODO: I'm not filling in "post-cpp total ids" here.
        CScout only works that number out in memory while walking the
        expanded stream (see process_queued_identifiers and
        IdMetricsSummary::add_post_cpp_id in metrics.cpp), it never
        gets written to the sqlite export. To do this:
          1. In CScout core, export a table of post-cpp identifier
             occurrences the same way TOKENS already exports pre-cpp
             ones, most likely from inside process_queued_identifiers
             since that's the only place the expanded stream is walked.
          2. Regenerate the .cs / .db files for any project tested
             against.
          3. Join that table in here and add the column.
        """
        ensure_index(conn, "TOKENS", ["EID"])

        # Distinct count and name-length stats, straight from IDS, one
        # row per READONLY value, one CASE WHEN per identifier class.
        select_parts = ["READONLY", "COUNT(*) AS all_distinct",
                         "AVG(LENGTH(NAME)) AS all_avglen",
                         "MIN(LENGTH(NAME)) AS all_minlen",
                         "MAX(LENGTH(NAME)) AS all_maxlen"]
        for _, col in IDENTIFIER_CLASSES:
            length_expr = f"CASE WHEN {col}=1 THEN LENGTH(NAME) END"
            select_parts.append(f"SUM(CASE WHEN {col}=1 THEN 1 ELSE 0 END) AS {col}_distinct")
            select_parts.append(f"AVG({length_expr}) AS {col}_avglen")
            select_parts.append(f"MIN({length_expr}) AS {col}_minlen")
            select_parts.append(f"MAX({length_expr}) AS {col}_maxlen")
        ids_rows = {
            r["READONLY"]: r for r in conn.execute(
                f"SELECT {', '.join(select_parts)} FROM IDS GROUP BY READONLY"
            ).fetchall()
        }

        # Pre-cpp occurrence totals, one row per occurrence in TOKENS.
        precpp_parts = ["i.READONLY AS READONLY", "COUNT(*) AS all_precpp"]
        for _, col in IDENTIFIER_CLASSES:
            precpp_parts.append(f"SUM(CASE WHEN i.{col}=1 THEN 1 ELSE 0 END) AS {col}_precpp")
        precpp_rows = {
            r["READONLY"]: r for r in conn.execute(
                f"SELECT {', '.join(precpp_parts)} FROM TOKENS t "
                f"JOIN IDS i ON i.EID = t.EID GROUP BY i.READONLY"
            ).fetchall()
        }

        def build_group(ro):
            idr, pcr = ids_rows.get(ro), precpp_rows.get(ro)

            def stat_row(label, col):
                prefix = col or "all"
                return {
                    "class": label,
                    "pre_cpp_total": (pcr[f"{prefix}_precpp"] if pcr else 0) or 0,
                    "distinct": (idr[f"{prefix}_distinct"] if idr else 0) or 0,
                    "avg_len": idr[f"{prefix}_avglen"] if idr else None,
                    "min_len": idr[f"{prefix}_minlen"] if idr else None,
                    "max_len": idr[f"{prefix}_maxlen"] if idr else None,
                }

            rows = [stat_row("All identifiers", None)]
            rows += [stat_row(label, col) for label, col in IDENTIFIER_CLASSES]
            return rows

        self.send_json({
            "writable": build_group(0),
            "readonly": build_group(1),
        })

    def handle_identifier(self, conn, qs):
        """Handle /identifier requests."""
        ensure_index(conn, "TOKENS", ["EID"])
        ensure_index(conn, "LINEPOS", ["FID", "FOFFSET"])
        eid = get_required_int_param(qs, "eid")
        row = conn.execute(
            "SELECT * FROM IDS WHERE EID = ?",
            (eid,)).fetchone()
        if row is None:
            self.send_error_json(404, "Identifier not found")
            return

        limit, offset = get_paging_params(qs)
        tokens = conn.execute(
            """
            SELECT t.FID, f.NAME AS FILE, t.FOFFSET, l.LNUM, f.RO AS RO
            FROM TOKENS t
            JOIN FILES f ON t.FID = f.FID
            LEFT JOIN LINEPOS l
                   ON l.FID = t.FID AND l.FOFFSET = (
                       SELECT MAX(FOFFSET) FROM LINEPOS
                       WHERE FID = t.FID AND FOFFSET <= t.FOFFSET)
            WHERE t.EID = ?
            ORDER BY t.FID, t.FOFFSET
            LIMIT ? OFFSET ?
            """,
            (eid, limit, offset)).fetchall()
        self.send_json({
            "identifier": dict(row),
            "locations": rows_to_list(tokens),
        })

    def handle_identifier_resolve(self, conn, qs):
        """Handle /identifier/resolve requests.
        
        Returns the exact identifier (EID) based on name, file, and line number.
        """
        name = get_required_param(qs, "name")
        file_path = get_required_param(qs, "file")
        line = get_required_int_param(qs, "line")

        query = """
            SELECT i.* FROM IDS i
            JOIN TOKENS t ON i.EID = t.EID
            JOIN FILES f ON t.FID = f.FID
            LEFT JOIN LINEPOS l ON l.FID = t.FID AND l.FOFFSET = (
                SELECT MAX(FOFFSET) FROM LINEPOS WHERE FID = t.FID AND FOFFSET <= t.FOFFSET
            )
            WHERE i.NAME = ? AND (f.NAME = ? OR f.NAME LIKE ?) AND l.LNUM = ?
            LIMIT 1
        """
        # File paths might be absolute in VS Code but relative in CScout, or vice versa,
        # so we allow an exact match or an ends-with match.
        like_file_path = "%/" + file_path.replace("\\", "/").split("/")[-1]
        
        row = conn.execute(query, (name, file_path, like_file_path, line)).fetchone()
        
        if row is None:
            self.send_error_json(404, "Identifier not found at that location")
            return
            
        self.send_json(dict(row))

    def handle_files(self, conn, qs):
        """Handle /files requests with optional filters.

        Filter parameters mirror the CScout web file query (xfilequery.html):
        writable=1          writable files only (RO=0)
        ro=1                read-only files only (RO=1)
        fre=<substring>     filter filenames matching substring
        has_unused=1        writable files with unused writable identifiers
        no_statements=1     writable .c files with no statements (NSTMT=0)
        unprocessed=1       writable files with unprocessed lines (NULINE>0)
        has_strings=1       writable files containing string literals (NSTRING>0)
        with_strings=1      alias for has_strings
        h_with_includes=1   writable .h files with #include directives
        query=<name>        saved file query preset (SAVED_QUERIES_FILES)
        """
        query = get_param(qs, "query")

        conditions, params = build_where_clause(
            qs, [("fre", "f.NAME LIKE ? ESCAPE '\\'", "like")])
        joins = []
        distinct = False

        writable = get_bool_param(qs, "writable")
        ro = get_bool_param(qs, "ro")
        if writable and ro:
            raise MissingParameterError("Conflicting writable and ro parameters")
        if writable:
            conditions.append("f.RO = 0")
        elif ro:
            conditions.append("f.RO = 1")

        for flag_name, exists_expr in FILE_FLAG_EXISTS.items():
            if get_bool_param(qs, flag_name):
                cond = f"({exists_expr})"
                if cond not in conditions:
                    conditions.append(cond)

        distinct = apply_saved_query(
            query, SAVED_QUERIES_FILES, joins, conditions, distinct)

        join_str = " ".join(joins)
        where = ("WHERE " + " AND ".join(conditions)) if conditions else ""

        distinct_str = "DISTINCT " if distinct else ""

        rows = conn.execute(
            f"SELECT {distinct_str}f.FID, f.NAME, f.RO "
            f"FROM FILES f {join_str} {where} ORDER BY f.NAME, f.FID",
            params).fetchall()
        self.send_json(rows_to_list(rows))

    def handle_filemetrics(self, conn, qs):
        """Handle /filemetrics requests."""
        ensure_index(conn, "FILEMETRICS", ["FID"])
        fid = get_required_int_param(qs, "fid")
        rows = conn.execute(
            "SELECT * FROM FILEMETRICS WHERE FID = ?",
            (fid,)).fetchall()
        if not rows:
            self.send_error_json(404, "File not found")
            return
        self.send_json(rows_to_list(rows))

    def handle_file_detail(self, conn, qs):
        """Handle /file/detail requests.
        Returns file attributes, metrics, functions defined in it,
        files it includes, and files that include it.
        """
        fid = get_required_int_param(qs, "fid")
        file_row = conn.execute(
            "SELECT * FROM FILES WHERE FID = ?",
            (fid,)).fetchone()
        if file_row is None:
            self.send_error_json(404, "File not found")
            return
        metrics = conn.execute(
            "SELECT * FROM FILEMETRICS WHERE FID = ? AND PRECPP = 0",
            (fid,)).fetchone()
        functions = conn.execute(
            """SELECT f.ID, f.NAME, f.FANIN, fm.FANOUT, fm.CCYCL1,
                      lp.LNUM
               FROM FUNCTIONS f
               LEFT JOIN FUNCTIONMETRICS fm
                      ON fm.FUNCTIONID = f.ID AND fm.PRECPP = 0
               LEFT JOIN LINEPOS lp
                      ON lp.FID = f.FID AND lp.FOFFSET = (
                          SELECT MAX(FOFFSET) FROM LINEPOS
                          WHERE FID = f.FID AND FOFFSET <= f.FOFFSET)
               WHERE f.FID = ? AND f.DEFINED = 1
               ORDER BY lp.LNUM""",
            (fid,)).fetchall()
        includes = conn.execute(
            """SELECT DISTINCT f.FID, f.NAME, f.RO
               FROM INCLUDERS i
               JOIN FILES f ON i.BASEFILEID = f.FID
               WHERE i.INCLUDERID = ?
               ORDER BY f.NAME""",
            (fid,)).fetchall()
        included_by = conn.execute(
            """SELECT DISTINCT f.FID, f.NAME, f.RO
               FROM INCLUDERS i
               JOIN FILES f ON i.INCLUDERID = f.FID
               WHERE i.BASEFILEID = ?
               ORDER BY f.NAME""",
            (fid,)).fetchall()
        self.send_json({
            "file": dict(file_row),
            "metrics": dict(metrics) if metrics else {},
            "functions": rows_to_list(functions),
            "includes": rows_to_list(includes),
            "included_by": rows_to_list(included_by),
        })

    def handle_functions(self, conn, qs):
        """Handle /functions requests."""
        query = get_param(qs, "query")

        filters = [
            ("name", "f.NAME LIKE ? ESCAPE '\\'", "like"),
            ("defined", "f.DEFINED = ?", "bool"),
            ("declared", "f.DECLARED = ?", "bool"),
            ("filescoped", "f.FILESCOPED = ?", "bool"),
            ("ismacro", "f.ISMACRO = ?", "bool"),
        ]
        conditions, params = build_where_clause(qs, filters)

        fanin_vals = {}
        for name, sql_cond in (("fanin", "f.FANIN = ?"), ("max_fanin", "f.FANIN <= ?")):
            val = get_optional_int_param(qs, name, min_value=0)
            if val is not None:
                conditions.append(sql_cond)
                params.append(val)
                fanin_vals[name] = val
        if ("fanin" in fanin_vals and "max_fanin" in fanin_vals
                and fanin_vals["fanin"] > fanin_vals["max_fanin"]):
            raise MissingParameterError("fanin cannot exceed max_fanin")

        joins = []
        distinct = apply_saved_query(
            query, SAVED_QUERIES_FUNCTIONS, joins, conditions, False)

        limit, offset = get_paging_params(qs)

        join_str = " ".join(joins)
        where = ("WHERE " + " AND ".join(conditions)) if conditions else ""
        params += [limit, offset]

        distinct_str = "DISTINCT " if distinct else ""

        rows = conn.execute(
            f"""SELECT {distinct_str}f.ID, f.NAME, f.ISMACRO, f.DEFINED, f.DECLARED,
                      f.FILESCOPED, f.FID, f.FOFFSET, f.FANIN,
                      fm.FANOUT, fm.CCYCL1, fmr.CCYCL1 AS CCYCL1_PRE, fi.NAME AS FILE, l.LNUM
               FROM FUNCTIONS f
               LEFT JOIN FUNCTIONMETRICS fm
                      ON fm.FUNCTIONID = f.ID AND fm.PRECPP = 0
               LEFT JOIN FUNCTIONMETRICS fmr
                      ON fmr.FUNCTIONID = f.ID AND fmr.PRECPP = 1
               LEFT JOIN FILES fi ON fi.FID = f.FID
               LEFT JOIN LINEPOS l
                      ON l.FID = f.FID AND l.FOFFSET = (
                          SELECT MAX(FOFFSET) FROM LINEPOS
                          WHERE FID = f.FID AND FOFFSET <= f.FOFFSET)
               {join_str} {where} ORDER BY f.ID LIMIT ? OFFSET ?""",
            params).fetchall()
        self.send_json(rows_to_list(rows))

    def handle_functions_counts(self, conn, qs):
        """Handle /functions/counts, returns COUNT(*) per sidebar category.

        Single SQL query using CASE WHEN to avoid multiple round-trips.
        Counts every row in FUNCTIONS, declared-only as well as defined.
        """
        row = conn.execute("""
            SELECT
              COUNT(*) AS all_fns,
              SUM(CASE WHEN fi.RO=0 AND fn.FILESCOPED=0 THEN 1 ELSE 0 END) AS project_scoped,
              SUM(CASE WHEN fi.RO=0 AND fn.FILESCOPED=1 THEN 1 ELSE 0 END) AS file_scoped,
              SUM(CASE WHEN fi.RO=0 AND fn.FANIN=0 THEN 1 ELSE 0 END) AS not_called,
              SUM(CASE WHEN fi.RO=0 AND fn.FANIN=1 THEN 1 ELSE 0 END) AS called_once
            FROM FUNCTIONS fn
            LEFT JOIN FILES fi ON fi.FID = fn.FID
        """).fetchone()
        self.send_json({
            "all": row["all_fns"],
            "project_scoped": row["project_scoped"],
            "file_scoped": row["file_scoped"],
            "not_called": row["not_called"],
            "called_once": row["called_once"],
        })

    def handle_functions_byname(self, conn, qs):
        """Handle /functions/byname, return a single function row by name.

        Looks up one function directly, instead of downloading the
        whole function list just to find one entry.
        """
        ensure_index(conn, "LINEPOS", ["FID", "FOFFSET"])
        name = get_required_param(qs, "name")
        row = conn.execute(
            """SELECT f.ID, f.NAME, f.ISMACRO, f.DEFINED, f.DECLARED, f.FILESCOPED,
                      f.FID, f.FOFFSET, f.FANIN, fm.FANOUT, fm.CCYCL1, fmr.CCYCL1 AS CCYCL1_PRE,
                      fi.NAME AS FILE, l.LNUM
               FROM FUNCTIONS f
               LEFT JOIN FUNCTIONMETRICS fm ON fm.FUNCTIONID = f.ID AND fm.PRECPP = 0
               LEFT JOIN FUNCTIONMETRICS fmr ON fmr.FUNCTIONID = f.ID AND fmr.PRECPP = 1
               LEFT JOIN FILES fi ON fi.FID = f.FID
               LEFT JOIN LINEPOS l ON l.FID = f.FID AND l.FOFFSET = (
                   SELECT MAX(FOFFSET) FROM LINEPOS WHERE FID = f.FID AND FOFFSET <= f.FOFFSET)
               WHERE f.NAME = ? AND f.DEFINED = 1
               LIMIT 1""",
            (name,)).fetchone()
        if row is None:
            self.send_json(None)
        else:
            self.send_json(dict(row))

    def handle_files_counts(self, conn, qs):
        """Handle /files/counts, returns COUNT(*) per file sidebar category."""
        rows = conn.execute("""
            SELECT 'all' AS name, COUNT(*) AS value FROM FILES
            UNION
            SELECT 'readonly', COUNT(*) FROM FILES WHERE RO=1
            UNION
            SELECT 'writable', COUNT(*) FROM FILES WHERE RO=0
            UNION
            SELECT 'with_unused_project', COUNT(DISTINCT f.FID) FROM FILES f
                JOIN TOKENS t ON t.FID = f.FID
                JOIN IDS i ON i.EID = t.EID
                WHERE f.RO=0 AND i.UNUSED=1 AND i.LSCOPE=1 AND i.READONLY=0 AND i.MACROARG=0
            UNION
            SELECT 'with_unused_file', COUNT(DISTINCT f.FID) FROM FILES f
                JOIN TOKENS t ON t.FID = f.FID
                JOIN IDS i ON i.EID = t.EID
                WHERE f.RO=0 AND i.UNUSED=1 AND i.CSCOPE=1 AND i.READONLY=0 AND i.MACROARG=0
            UNION
            SELECT 'no_statements', COUNT(*) FROM FILES f
                JOIN FILEMETRICS fm ON fm.FID = f.FID
                WHERE f.RO=0 AND f.NAME LIKE '%.c' AND fm.PRECPP=1 AND fm.NSTMT=0
            UNION
            SELECT 'unprocessed', COUNT(*) FROM FILES f
                JOIN FILEMETRICS fm ON fm.FID = f.FID
                WHERE f.RO=0 AND fm.PRECPP=1 AND fm.NULINE > 0
            UNION
            SELECT 'with_strings', COUNT(*) FROM FILES f
                JOIN FILEMETRICS fm ON fm.FID = f.FID
                WHERE f.RO=0 AND fm.PRECPP=1 AND fm.NSTRING > 0
            UNION
            SELECT 'h_with_includes', COUNT(DISTINCT f.FID) FROM FILES f
                JOIN FILEMETRICS fm ON fm.FID = f.FID
                WHERE f.RO=0 AND f.NAME LIKE '%.h'
                AND fm.PRECPP=1 AND fm.NINCFILE > 0
        """).fetchall()
        self.send_json({row["name"]: row["value"] for row in rows})

    def handle_funmetrics(self, conn, qs):
        """Handle /funmetrics requests."""
        ensure_index(conn, "FUNCTIONMETRICS", ["FUNCTIONID"])
        fnid = get_required_int_param(qs, "fnid")
        rows = conn.execute(
            "SELECT * FROM FUNCTIONMETRICS WHERE FUNCTIONID = ?",
            (fnid,)).fetchall()
        if not rows:
            self.send_error_json(404, "Function not found")
            return
        self.send_json(rows_to_list(rows))

    def handle_callers(self, conn, qs):
        """Handle /callers requests."""
        ensure_index(conn, "FCALLS", ["DESTID"])
        fnid = get_required_int_param(qs, "fnid")
        rows = conn.execute(
            """
            SELECT f.ID, f.NAME, f.FID, f.FOFFSET,
                   fi.NAME AS FILE
            FROM FCALLS fc
            JOIN FUNCTIONS f ON fc.SOURCEID = f.ID
            JOIN FILES fi ON f.FID = fi.FID
            WHERE fc.DESTID = ?
            ORDER BY f.NAME
            """,
            (fnid,)).fetchall()
        self.send_json(rows_to_list(rows))

    def handle_callees(self, conn, qs):
        """Handle /callees requests."""
        ensure_index(conn, "FCALLS", ["SOURCEID"])
        fnid = get_required_int_param(qs, "fnid")
        rows = conn.execute(
            """
            SELECT f.ID, f.NAME, f.FID, f.FOFFSET,
                   fi.NAME AS FILE
            FROM FCALLS fc
            JOIN FUNCTIONS f ON fc.DESTID = f.ID
            JOIN FILES fi ON f.FID = fi.FID
            WHERE fc.SOURCEID = ?
            ORDER BY f.NAME
            """,
            (fnid,)).fetchall()
        self.send_json(rows_to_list(rows))

    def handle_projects(self, conn, qs):
        """Handle /projects requests."""
        rows = conn.execute(
            "SELECT * FROM PROJECTS").fetchall()
        self.send_json(rows_to_list(rows))

    def handle_rename_preview(self, conn, qs):
        """Handle /rename/preview requests."""
        ensure_index(conn, "TOKENS", ["EID"])
        ensure_index(conn, "LINEPOS", ["FID", "FOFFSET"])
        eid = get_required_int_param(qs, "eid")
        newname = get_required_param(qs, "newname")
        id_row = conn.execute(
            "SELECT NAME FROM IDS WHERE EID = ?",
            (eid,)).fetchone()
        if id_row is None:
            self.send_error_json(404, "Identifier not found")
            return
        tokens = conn.execute(
            """
            SELECT t.FID, f.NAME AS FILE, t.FOFFSET, l.LNUM, l.FOFFSET AS LINE_START_OFFSET, f.RO AS RO
            FROM TOKENS t
            JOIN FILES f ON t.FID = f.FID
            LEFT JOIN LINEPOS l
                   ON l.FID = t.FID AND l.FOFFSET = (
                       SELECT MAX(FOFFSET) FROM LINEPOS
                       WHERE FID = t.FID AND FOFFSET <= t.FOFFSET)
            WHERE t.EID = ? AND f.RO = 0
            ORDER BY t.FID, t.FOFFSET
            """,
            (eid,)).fetchall()
        self.send_json({
            "eid": eid,
            "old_name": id_row["NAME"],
            "new_name": newname,
            "total_replacements": len(tokens),
            "locations": rows_to_list(tokens),
        })

    def handle_identifier_detail(self, conn, qs):
        """Handle /identifier/detail requests.

        Returns full identifier attributes, occurrence count, projects,
        dependent files, associated functions, and function detail.
        """
        eid = get_required_int_param(qs, "eid")
        id_row = conn.execute(
            "SELECT * FROM IDS WHERE EID = ?",
            (eid,)).fetchone()
        if id_row is None:
            self.send_error_json(404, "Identifier not found")
            return

        projects = conn.execute(
            """SELECT p.PID, p.NAME FROM IDPROJ ip
               JOIN PROJECTS p ON ip.PID = p.PID
               WHERE ip.EID = ?""",
            (eid,)).fetchall()

        occ = conn.execute(
            "SELECT COUNT(*) AS CNT FROM TOKENS WHERE EID = ?",
            (eid,)).fetchone()

        dep_files = conn.execute(
            """SELECT DISTINCT f.FID, f.NAME, f.RO
               FROM TOKENS t JOIN FILES f ON t.FID = f.FID
               WHERE t.EID = ?
               ORDER BY f.NAME""",
            (eid,)).fetchall()

        # Functions whose name contains this identifier.
        assoc_fns = conn.execute(
            """SELECT DISTINCT fn.ID, fn.NAME,
                      fi_f.NAME AS FILE, fn.FOFFSET
               FROM FUNCTIONID fi
               JOIN FUNCTIONS fn ON fi.FUNCTIONID = fn.ID
               JOIN FILES fi_f ON fn.FID = fi_f.FID
               WHERE fi.FID IN (
                   SELECT FID FROM TOKENS WHERE EID = ?)
               ORDER BY fn.NAME""",
            (eid,)).fetchall()

        fn_detail = None
        if id_row["FUN"]:
            fn_row = conn.execute(
                "SELECT * FROM FUNCTIONS WHERE NAME = ?",
                (id_row["NAME"],)).fetchone()
            if fn_row:
                fn_id = fn_row["ID"]
                callers_count = conn.execute(
                    "SELECT COUNT(*) AS CNT FROM FCALLS WHERE DESTID = ?",
                    (fn_id,)).fetchone()["CNT"]
                callees_count = conn.execute(
                    "SELECT COUNT(*) AS CNT FROM FCALLS WHERE SOURCEID = ?",
                    (fn_id,)).fetchone()["CNT"]
                fn_def = conn.execute(
                    """SELECT fd.*, f.NAME AS FILE
                       FROM FUNCTIONDEFS fd
                       JOIN FILES f ON fd.FIDBEGIN = f.FID
                       WHERE fd.FUNCTIONID = ?""",
                    (fn_id,)).fetchone()
                fn_metrics = conn.execute(
                    "SELECT * FROM FUNCTIONMETRICS WHERE FUNCTIONID = ?",
                    (fn_id,)).fetchall()
                fn_detail = {
                    "function": dict(fn_row),
                    "callers_count": callers_count,
                    "callees_count": callees_count,
                    "definition": dict(fn_def) if fn_def else None,
                    "metrics": rows_to_list(fn_metrics),
                }

        locations = conn.execute(
            """SELECT t.FOFFSET, t.EID, f.FID, f.NAME AS FILE, f.RO,
                      (SELECT lp.LNUM FROM LINEPOS lp
                       WHERE lp.FID = t.FID AND lp.FOFFSET <= t.FOFFSET
                       ORDER BY lp.FOFFSET DESC LIMIT 1) AS LNUM
               FROM TOKENS t
               JOIN FILES f ON t.FID = f.FID
               WHERE t.EID = ?
               ORDER BY f.NAME, LNUM""",
            (eid,)).fetchall()
        self.send_json({
            "identifier": dict(id_row),
            "occurrences": occ["CNT"] if occ else 0,
            "locations": rows_to_list(locations),
            "projects": rows_to_list(projects),
            "dependent_files": rows_to_list(dep_files),
            "associated_functions": rows_to_list(assoc_fns),
            "function_detail": fn_detail,
        })

    def handle_attributes_identifiers(self, conn, qs):
        """Return identifier attribute names and DB column ids from METADATA."""
        row = conn.execute(
            "SELECT VALUE FROM METADATA WHERE KEY = 'IdentifierAttributes'"
        ).fetchone()
        if row is None:
            self.send_error_json(404, "IdentifierAttributes not found in METADATA")
            return
        names = row["VALUE"].split(',')
        ids = ["READONLY", "SUETAG", "SUMEMBER", "LABEL", "ORDINARY",
               "MACRO", "UNDEFMACRO", "UNDEFEDMACRO", "REDEFEDSAMEMACRO",
               "REDEFEDDIFFMACRO", "MACROARG", "CSCOPE", "LSCOPE",
               "TYPEDEF", "ENUM", "YACC", "FUN"]
        self.send_json([{"id": ids[i], "name": names[i]}
                        for i in range(min(len(ids), len(names)))])

    def handle_attributes_files(self, conn, qs):
        """Return file metric names and DB column ids from METADATA."""
        row = conn.execute(
            "SELECT VALUE FROM METADATA WHERE KEY = 'FileMetricFields'"
        ).fetchone()
        if row is None:
            self.send_error_json(404, "FileMetricFields not found in METADATA")
            return
        names = row["VALUE"].split(',')
        ids = ["NCHAR","NCCOMMENT","NSPACE","NLCOMMENT","NBCOMMENT",
               "NLINE","MAXLINELEN","MAXSTMTLEN","MAXSTMTNEST",
               "MAXBRACENEST","MAXBRACKNEST","BRACENEST","BRACKNEST",
               "NULINE","NPPDIRECTIVE","NPPCOND","NPPFMACRO","NPPOMACRO",
               "NTOKEN","NSTMT","NOP","NUOP","NNCONST","NCLIT","NSTRING",
               "NPPCONCATOP","NPPSTRINGOP","NIF","NELSE","NSWITCH","NCASE",
               "NDEFAULT","NBREAK","NFOR","NWHILE","NDO","NCONTINUE",
               "NGOTO","NRETURN","NASM","NTYPEOF","NPID","NFID","NMID",
               "NID","NUPID","NUFID","NUMID","NUID","NLABEL",
               "NMACROEXPANDTOKEN"]
        self.send_json([{"id": ids[i], "name": names[i]}
                        for i in range(min(len(ids), len(names)))])

    def handle_filemetrics_aggregate(self, conn, qs):
        """Handle /filemetrics/aggregate requests.

        Returns all file metrics rows for aggregate analysis.
        """
        rows = conn.execute("SELECT * FROM FILEMETRICS").fetchall()
        self.send_json(rows_to_list(rows))

    def handle_funmetrics_aggregate(self, conn, qs):
        """Handle /funmetrics/aggregate requests.

        Returns all function metrics rows for aggregate analysis.
        """
        rows = conn.execute("SELECT * FROM FUNCTIONMETRICS").fetchall()
        self.send_json(rows_to_list(rows))

    def handle_project_files(self, conn, qs):
        """Handle /project/files requests.

        Returns all files belonging to a specific project.
        """
        pid = get_required_int_param(qs, "pid")
        rows = conn.execute(
            """SELECT f.FID, f.NAME, f.RO
               FROM FILEPROJ fp
               JOIN FILES f ON fp.FID = f.FID
               WHERE fp.PID = ?
               ORDER BY f.NAME""",
            (pid,)).fetchall()
        self.send_json(rows_to_list(rows))

    def handle_callgraph(self, conn, qs):
        """Handle /callgraph requests.

        Generates a call graph SVG for a function using graphviz dot.
        Returns the SVG as text/html for display in a webview.
        """

        fnid = get_required_int_param(qs, "fnid")
        fn_row = conn.execute(
            "SELECT NAME FROM FUNCTIONS WHERE ID = ?",
            (fnid,)).fetchone()
        if fn_row is None:
            self.send_error_json(404, "Function not found")
            return

        fn_name = fn_row["NAME"]

        show_all = qs.get("all", ["0"])[0] == "1"
        scope_filter = "" if show_all else " AND f.FILESCOPED = 0"

        callers = conn.execute(
            f"""SELECT f.ID, f.NAME FROM FCALLS fc
            JOIN FUNCTIONS f ON fc.SOURCEID = f.ID
            WHERE fc.DESTID = ?{scope_filter}""",
            (fnid,)).fetchall()
        callees = conn.execute(
            f"""SELECT f.ID, f.NAME FROM FCALLS fc
            JOIN FUNCTIONS f ON fc.DESTID = f.ID
            WHERE fc.SOURCEID = ?{scope_filter}""",
            (fnid,)).fetchall()

        dot_lines = [
            "digraph callgraph {",
            '\trankdir=LR;',
            '\tgraph [bgcolor=transparent];',
            '\tnode [shape=box, fontname="Helvetica", fontsize=10, style=filled, fillcolor="#4a4080", fontcolor="#ffffff"];',
            '\tedge [fontsize=9, color="#aaaaaa", arrowsize=0.8];',
            f'\t"{fn_name}" [fillcolor="#4a9eda", fontcolor=white, penwidth=2];',
        ]

        for c in callers:
            dot_lines.append(f'\t"{c["NAME"]}" [fillcolor="#4a4080", fontcolor=white];')
            dot_lines.append(f'\t"{c["NAME"]}" -> "{fn_name}";')
        for c in callees:
            dot_lines.append(f'\t"{c["NAME"]}" [fillcolor="#2d6b5e", fontcolor=white];')
            dot_lines.append(f'\t"{fn_name}" -> "{c["NAME"]}";')

        dot_lines.append("}")
        dot_source = "\n".join(dot_lines)

        try:
            result = subprocess.run(
                ["dot", "-Tsvg"],
                input=dot_source.encode("utf-8"),
                capture_output=True,
                timeout=10
            )
            if result.returncode != 0:
                self.send_error_json(500,
                    f"graphviz error: {result.stderr.decode()}")
                return
            svg = result.stdout.decode("utf-8")
        except FileNotFoundError:
            self.send_error_json(500,
                "graphviz not found. Install with: apt install graphviz")
            return
        except subprocess.TimeoutExpired:
            self.send_error_json(500, "graphviz timed out")
            return

        html = f"""<!doctype html>
    <html><head><meta charset="utf-8">
    <style>
    body {{ margin: 0; background: #1e1e1e; display: flex;
        align-items: center; justify-content: center; min-height: 100vh; }}
    svg {{ max-width: 100%; height: auto; }}
    </style>
    </head><body>{svg}</body></html>"""

        body = html.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(body)

    def handle_rename_apply(self, conn, qs):
        """Handle /rename/apply requests.

        Performs byte-precise rename using token offsets from the DB.
        Modifies source files on disk. Only modifies writable files.
        Applies replacements from end to start within each file so
        earlier offsets are not shifted by the replacement.
        """
        eid = get_required_int_param(qs, "eid")
        newname = get_required_param(qs, "newname")
        id_row = conn.execute(
            "SELECT NAME FROM IDS WHERE EID = ?",
            (eid,)).fetchone()
        if id_row is None:
            self.send_error_json(404, "Identifier not found")
            return

        old_name = id_row["NAME"]
        old_len = len(old_name.encode("utf-8"))
        new_bytes = newname.encode("utf-8")

        tokens = conn.execute(
            """SELECT t.FID, f.NAME AS FILE, t.FOFFSET
               FROM TOKENS t
               JOIN FILES f ON t.FID = f.FID
               WHERE t.EID = ? AND f.RO = 0
               ORDER BY t.FID, t.FOFFSET DESC""",
            (eid,)).fetchall()

        by_file = {}
        for tok in tokens:
            fid = tok["FID"]
            if fid not in by_file:
                by_file[fid] = {"path": tok["FILE"], "offsets": []}
            by_file[fid]["offsets"].append(tok["FOFFSET"])

        modified_files = []
        for fid, info in by_file.items():
            fpath = info["path"]
            try:
                with open(fpath, "rb") as fh:
                    data = bytearray(fh.read())
                for offset in sorted(info["offsets"], reverse=True):
                    data[offset:offset + old_len] = new_bytes
                with open(fpath, "wb") as fh:
                    fh.write(data)
                modified_files.append(fpath)
            except OSError as e:
                self.send_error_json(
                    500, f"Failed to modify {fpath}: {e}")
                return

        self.send_json({
            "old_name": old_name,
            "new_name": newname,
            "modified_files": modified_files,
            "total_replacements": len(tokens),
        })

    def handle_filegraph_include(self, conn, qs):
        """File include graph via graphviz."""
        writable_only = get_bool_param(qs, "writable")
        if writable_only:
            rows = conn.execute("""
                SELECT DISTINCT f1.NAME AS SRC, f2.NAME AS DST
                FROM INCLUDERS i
                JOIN FILES f1 ON i.BASEFILEID = f1.FID
                JOIN FILES f2 ON i.INCLUDERID = f2.FID
                WHERE f1.RO = 0 AND f2.RO = 0
                AND f2.NAME NOT LIKE '%.cs'
            """).fetchall()
        else:
            rows = conn.execute("""
                SELECT DISTINCT f1.NAME AS SRC, f2.NAME AS DST
                FROM INCLUDERS i
                JOIN FILES f1 ON i.BASEFILEID = f1.FID
                JOIN FILES f2 ON i.INCLUDERID = f2.FID
                WHERE f2.NAME NOT LIKE '%.cs'
            """).fetchall()
        self._send_file_graph_svg(rows, "File include graph")

    def handle_filegraph_compile(self, conn, qs):
        """Compile-time dependency graph via graphviz.

        DEFINERS.BASEFILEID is the file requiring a definition (the
        dependent), DEFINERID is the file providing it (the dependency).
        SRC is always the dependency, DST the dependent, matching the
        convention used by the include graph, so _send_file_graph_svg's
        arrow (drawn pointing at SRC) points at the right end.
        """
        writable_only = get_bool_param(qs, "writable")
        if writable_only:
            rows = conn.execute("""
                SELECT DISTINCT f2.NAME AS SRC, f1.NAME AS DST
                FROM DEFINERS d
                JOIN FILES f1 ON d.BASEFILEID = f1.FID
                JOIN FILES f2 ON d.DEFINERID = f2.FID
                WHERE f1.RO = 0 AND f2.RO = 0
            """).fetchall()
        else:
            rows = conn.execute("""
                SELECT DISTINCT f2.NAME AS SRC, f1.NAME AS DST
                FROM DEFINERS d
                JOIN FILES f1 ON d.BASEFILEID = f1.FID
                JOIN FILES f2 ON d.DEFINERID = f2.FID
            """).fetchall()
        self._send_file_graph_svg(rows, "Compile-time dependency graph")

    def handle_filegraph_control(self, conn, qs):
        """Control dependency graph (through function calls) via graphviz.

        fn1/f1 is the caller (the dependent), fn2/f2 is the callee (the
        dependency). SRC is always the dependency, DST the dependent,
        matching the convention used by the include graph, so
        _send_file_graph_svg's arrow (drawn pointing at SRC) points at
        the right end.
        """
        writable_only = get_bool_param(qs, "writable")
        if writable_only:
            rows = conn.execute("""
                SELECT DISTINCT f2.NAME AS SRC, f1.NAME AS DST
                FROM FCALLS fc
                JOIN FUNCTIONS fn1 ON fc.SOURCEID = fn1.ID
                JOIN FUNCTIONS fn2 ON fc.DESTID = fn2.ID
                JOIN FILES f1 ON fn1.FID = f1.FID
                JOIN FILES f2 ON fn2.FID = f2.FID
                WHERE f1.FID != f2.FID AND f1.RO = 0 AND f2.RO = 0
            """).fetchall()
        else:
            rows = conn.execute("""
                SELECT DISTINCT f2.NAME AS SRC, f1.NAME AS DST
                FROM FCALLS fc
                JOIN FUNCTIONS fn1 ON fc.SOURCEID = fn1.ID
                JOIN FUNCTIONS fn2 ON fc.DESTID = fn2.ID
                JOIN FILES f1 ON fn1.FID = f1.FID
                JOIN FILES f2 ON fn2.FID = f2.FID
                WHERE f1.FID != f2.FID
            """).fetchall()
        self._send_file_graph_svg(rows, "Control dependency graph")

    def handle_filegraph_data(self, conn, qs):
        """Data dependency graph (through global variables) via graphviz.

        TODO: this can't tell which file actually defines a global
        variable and which file just uses it. All it knows is that two
        files mention the same variable name, so it draws the
        connection both ways every time, there is no real direction
        here yet.

        CScout itself does know the difference, but only while it is
        running, in memory (see the mark_runtime_use function in
        cscout/src/globobj.cpp). It never saves that information to the
        database.

        To fix this properly:
          1. In CScout's C++ code, add a new database table that saves
             this define-versus-use information, the same way file
             includes already get saved in the DEFINERS and INCLUDERS
             tables.
          2. Regenerate the database for any project being tested
             against, old databases won't have the new table.
          3. Rewrite this query to read that new table directly,
             instead of guessing from which files happen to mention the
             same variable name.
        """
        writable_only = get_bool_param(qs, "writable")
        if writable_only:
            rows = conn.execute("""
                SELECT DISTINCT f1.NAME AS SRC, f2.NAME AS DST
                FROM TOKENS t1
                JOIN TOKENS t2 ON t1.EID = t2.EID AND t1.FID != t2.FID
                JOIN IDS i ON i.EID = t1.EID
                JOIN FILES f1 ON t1.FID = f1.FID
                JOIN FILES f2 ON t2.FID = f2.FID
                WHERE i.ORDINARY = 1 AND i.FUN = 0 AND i.READONLY = 0
                AND f1.RO = 0 AND f2.RO = 0
            """).fetchall()
        else:
            rows = conn.execute("""
                SELECT DISTINCT f1.NAME AS SRC, f2.NAME AS DST
                FROM TOKENS t1
                JOIN TOKENS t2 ON t1.EID = t2.EID AND t1.FID != t2.FID
                JOIN IDS i ON i.EID = t1.EID
                JOIN FILES f1 ON t1.FID = f1.FID
                JOIN FILES f2 ON t2.FID = f2.FID
                WHERE i.ORDINARY = 1 AND i.FUN = 0 AND i.READONLY = 0
            """).fetchall()
        self._send_file_graph_svg(rows, "Data dependency graph")

    def _send_file_graph_svg(self, rows, title):
        """Generate and send a graphviz SVG for file dependency edges.

        TODO: some nodes or edges the real CScout web UI shows are
        missing from graphs rendered here, for at least some of
        include/compile/control/data. Not root caused yet, comparing
        the join logic against CScout's own source didn't turn up a
        clear cause on its own. Need to actually generate the same
        graph (same project, same graph type, same writable/all toggle)
        in both the real CScout web UI and here, and diff the node and
        edge lists directly, before there's anything concrete to fix.
        """
        if not rows:
            html = f"""<!doctype html><html><body style="font-family:sans-serif;padding:2em">
                <p>No dependencies found.</p></body></html>"""
            body = html.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        dot_lines = [
            "digraph filedeps {",
            '\trankdir=LR;',
            '\tgraph [bgcolor=transparent];',
            '\tnode [shape=box, fontname="Helvetica", fontsize=9];',
            '\tedge [fontsize=8, color="#aaaaaa", arrowsize=0.8];',
        ]
        seen = set()
        for row in rows:
            src = os.path.basename(row["SRC"])
            dst = os.path.basename(row["DST"])
            if src not in seen:
                seen.add(src)
                if src.endswith('.h'):
                    dot_lines.append(f'\t"{src}" [fillcolor="#3a6fa8", style=filled, fontcolor=white];')
                else:
                    dot_lines.append(f'\t"{src}" [fillcolor="#2d6b40", style=filled, fontcolor=white];')
            if dst not in seen:
                seen.add(dst)
                if dst.endswith('.h'):
                    dot_lines.append(f'\t"{dst}" [fillcolor="#3a6fa8", style=filled, fontcolor=white];')
                else:
                    dot_lines.append(f'\t"{dst}" [fillcolor="#2d6b40", style=filled, fontcolor=white];')
            dot_lines.append(f'\t"{src}" -> "{dst}" [dir=back];')
        dot_lines.append("}")
        dot_source = "\n".join(dot_lines)

        try:
            result = subprocess.run(
                ["dot", "-Tsvg"],
                input=dot_source.encode("utf-8"),
                capture_output=True,
                timeout=15
            )
            if result.returncode != 0:
                self.send_error_json(500, f"graphviz error: {result.stderr.decode()}")
                return
            svg = result.stdout.decode("utf-8")
        except FileNotFoundError:
            self.send_error_json(500, "graphviz not found")
            return
        except subprocess.TimeoutExpired:
            self.send_error_json(500, "graphviz timed out")
            return

        html = f"""<!doctype html>
    <html><head><meta charset="utf-8">
    <style>
    body {{ margin: 0; background: #1e1e1e; display: flex; flex-direction: column;
        align-items: center; padding: 1em; }}
    h2 {{ color: #ccc; font-family: Helvetica; font-size: 14px; margin-bottom: 1em; }}
    svg {{ max-width: 100%; height: auto; }}
    </style>
    </head><body>
    <h2>{title}</h2>
    {svg}
    </body></html>"""

        body = html.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(body)


def main():
    global _db_path

    parser = argparse.ArgumentParser(
        description="REST API server for querying a CScout SQLite database.")
    parser.add_argument("db",
                        help="Path to the CScout SQLite database file")
    parser.add_argument("-p", "--port", type=int, default=8081,
                        help="Port to listen on (default: 8081)")
    parser.add_argument("--monitor-stdin", action="store_true",
                        help="Monitor stdin and exit when it is closed (EOF)")
    parser.add_argument("--pid-file", type=str, default=None,
                        help="Path to write the server's PID file")
    args = parser.parse_args()

    _db_path = args.db

    try:
        conn = sqlite3.connect(_db_path)
        conn.execute("SELECT COUNT(*) FROM IDS")
        conn.close()
    except Exception as e:
        print(f"Error: cannot open database {_db_path}: {e}",
              file=sys.stderr)
        sys.exit(1)

    if args.monitor_stdin:
        def monitor_parent():
            try:
                sys.stdin.read()
            except Exception:
                pass
            os._exit(0)
        threading.Thread(target=monitor_parent, daemon=True).start()

    if args.pid_file:
        try:
            with open(args.pid_file, "w") as f:
                json.dump({"pid": os.getpid(), "port": args.port}, f)
        except Exception as e:
            print(f"Warning: could not write pid file: {e}", file=sys.stderr)

    server = HTTPServer(("127.0.0.1", args.port), Handler)
    print(f"CScout API ready at http://127.0.0.1:{args.port}",
          file=sys.stderr)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        if args.pid_file:
            try:
                os.remove(args.pid_file)
            except Exception:
                pass


if __name__ == "__main__":
    main()
