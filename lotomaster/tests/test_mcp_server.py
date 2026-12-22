import http.client
import hashlib
import io
import json
import os
import shlex
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from lotomaster import mcp_server, storage


TOKEN = "test-only-mcp-token-0123456789-abcdefghijklmnopqrstuvwxyz"


class MCPHTTPTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._env_keys = (
            "LOTOMASTER_MCP_BEARER_TOKEN",
            "LOTOMASTER_MCP_ALLOWED_HOSTS",
            "LOTOMASTER_MCP_ALLOWED_ORIGINS",
            mcp_server.HTTP_PROJECT_FILES_OPT_IN,
        )
        cls._old_environment = {key: os.environ.get(key) for key in cls._env_keys}
        cls.addClassCleanup(cls._restore_environment)
        os.environ["LOTOMASTER_MCP_BEARER_TOKEN"] = TOKEN
        os.environ["LOTOMASTER_MCP_ALLOWED_HOSTS"] = "127.0.0.1,localhost"
        os.environ["LOTOMASTER_MCP_ALLOWED_ORIGINS"] = "http://127.0.0.1,http://localhost"
        os.environ[mcp_server.HTTP_PROJECT_FILES_OPT_IN] = "0"
        cls.server = mcp_server.BoundedMCPHTTPServer(("127.0.0.1", 0), mcp_server.MCPHandler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        try:
            cls.thread.start()
        except Exception:
            cls.server.server_close()
            raise
        cls.addClassCleanup(cls._close_server)
        cls.host, cls.port = cls.server.server_address

    @classmethod
    def _restore_environment(cls):
        for key, value in cls._old_environment.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    @classmethod
    def _close_server(cls):
        if cls.thread.is_alive():
            cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=2)

    def post(self, payload, *, token=TOKEN, origin=None, accept="application/json, text/event-stream", version=None):
        connection = http.client.HTTPConnection(self.host, self.port, timeout=5)
        headers = {"Content-Type": "application/json", "Accept": accept}
        if token is not None:
            headers["Authorization"] = f"Bearer {token}"
        if origin is not None:
            headers["Origin"] = origin
        if version is not None:
            headers["MCP-Protocol-Version"] = version
        connection.request("POST", mcp_server.MCP_PATH, json.dumps(payload), headers)
        response = connection.getresponse()
        body = response.read()
        status = response.status
        response_headers = dict(response.getheaders())
        connection.close()
        return status, response_headers, body

    def get(self, *, token=TOKEN, version=None, accept="text/event-stream"):
        connection = http.client.HTTPConnection(self.host, self.port, timeout=5)
        headers = {"Accept": accept}
        if token is not None:
            headers["Authorization"] = f"Bearer {token}"
        if version is not None:
            headers["MCP-Protocol-Version"] = version
        connection.request("GET", mcp_server.MCP_PATH, headers=headers)
        response = connection.getresponse()
        body = response.read()
        status = response.status
        response_headers = dict(response.getheaders())
        connection.close()
        return status, response_headers, body

    def test_authentication_required_and_token_not_echoed(self):
        status, _, body = self.post({"jsonrpc": "2.0", "id": 1, "method": "ping"}, token=None)
        self.assertEqual(status, 401)
        self.assertNotIn(TOKEN.encode(), body)
        status, _, body = self.post({"jsonrpc": "2.0", "id": 1, "method": "ping"}, token="wrong-token")
        self.assertEqual(status, 401)
        self.assertNotIn(TOKEN.encode(), body)

    def test_origin_and_accept_validation(self):
        status, _, _ = self.post({"jsonrpc": "2.0", "id": 1, "method": "ping"}, origin="https://attacker.example")
        self.assertEqual(status, 403)
        status, _, _ = self.post({"jsonrpc": "2.0", "id": 1, "method": "ping"}, accept="application/json")
        self.assertEqual(status, 406)

    def test_protocol_version_header_rejects_unsupported_post_and_get(self):
        payload = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
        status, _, body = self.post(payload, version="2099-01-01")
        self.assertEqual(status, 400)
        self.assertNotIn(b"2099-01-01", body)

        status, _, _ = self.post(payload)
        self.assertEqual(status, 200)
        status, _, _ = self.post(payload, version=mcp_server.HTTP_PROTOCOL_VERSION)
        self.assertEqual(status, 200)
        status, _, _ = self.post(payload, version="2024-11-05")
        self.assertEqual(status, 400)

        status, _, _ = self.get(version="2099-01-01")
        self.assertEqual(status, 400)
        status, _, _ = self.get()
        self.assertEqual(status, 405)
        status, _, _ = self.get(version=mcp_server.HTTP_PROTOCOL_VERSION)
        self.assertEqual(status, 405)

    def test_initialize_tools_and_notification(self):
        status, _, body = self.post({
            "jsonrpc": "2.0", "id": 7, "method": "initialize",
            "params": {"protocolVersion": mcp_server.HTTP_PROTOCOL_VERSION, "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}},
        })
        self.assertEqual(status, 200)
        initialize = json.loads(body)["result"]
        self.assertEqual(initialize["protocolVersion"], mcp_server.HTTP_PROTOCOL_VERSION)
        self.assertIn("tools", initialize["capabilities"])
        status, _, body = self.post({
            "jsonrpc": "2.0", "id": 9, "method": "initialize",
            "params": {"protocolVersion": ["invalid"]},
        })
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["result"]["protocolVersion"], mcp_server.HTTP_PROTOCOL_VERSION)
        status, _, body = self.post({"jsonrpc": "2.0", "id": 8, "method": "tools/list"})
        self.assertEqual(status, 200)
        names = {tool["name"] for tool in json.loads(body)["result"]["tools"]}
        self.assertEqual(names, {
            "lottery_catalog", "get_lottery_rules", "read_history", "analyze_draws",
            "calculate_ticket_probability", "generate_ticket_preview", "analyze_games",
        })
        status, _, body = self.post({"jsonrpc": "2.0", "method": "notifications/initialized"})
        self.assertEqual(status, 202)
        self.assertEqual(body, b"")

    def test_http_project_file_tools_require_explicit_opt_in(self):
        with patch.dict(os.environ, {mcp_server.HTTP_PROJECT_FILES_OPT_IN: "0"}):
            status, _, body = self.post({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
            self.assertEqual(status, 200)
            names = {tool["name"] for tool in json.loads(body)["result"]["tools"]}
            self.assertFalse({"list_project_files", "read_project_file"} & names)
            with patch.object(mcp_server, "_tool_result") as tool_result:
                denied = self.post({
                    "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                    "params": {"name": "read_project_file", "arguments": {"path": "lotomaster/unpublished.txt"}},
                })
                tool_result.assert_not_called()
            self.assertTrue(json.loads(denied[2])["result"]["isError"])

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            subprocess.run(["git", "init", "--quiet", str(root)], check=True, capture_output=True, timeout=10)
            target = root / "lotomaster" / "unpublished.txt"
            target.parent.mkdir()
            marker = "fixture-only unpublished checkout note"
            target.write_text(marker, encoding="utf-8")
            git_status = subprocess.run(
                ["git", "-C", str(root), "status", "--short", "--untracked-files=all"],
                check=True, capture_output=True, text=True, timeout=10,
            )
            self.assertIn("?? lotomaster/unpublished.txt", git_status.stdout)
            with (
                patch.object(mcp_server, "REPO_ROOT", root),
                patch.dict(os.environ, {mcp_server.HTTP_PROJECT_FILES_OPT_IN: "1"}),
            ):
                status, _, body = self.post({"jsonrpc": "2.0", "id": 3, "method": "tools/list"})
                self.assertEqual(status, 200)
                names = {tool["name"] for tool in json.loads(body)["result"]["tools"]}
                self.assertTrue({"list_project_files", "read_project_file"} <= names)
                listed = self.post({
                    "jsonrpc": "2.0", "id": 4, "method": "tools/call",
                    "params": {"name": "list_project_files", "arguments": {"path_prefix": "lotomaster"}},
                })
                listed_items = json.loads(listed[2])["result"]["structuredContent"]["items"]
                self.assertIn("lotomaster/unpublished.txt", {item["path"] for item in listed_items})
                read = self.post({
                    "jsonrpc": "2.0", "id": 5, "method": "tools/call",
                    "params": {"name": "read_project_file", "arguments": {"path": "lotomaster/unpublished.txt"}},
                })
                self.assertIn(marker, json.loads(read[2])["result"]["structuredContent"]["content"])

    def test_streamable_http_initialize_then_tool_call_uses_negotiated_version(self):
        status, _, body = self.post({
            "jsonrpc": "2.0", "id": "init-1", "method": "initialize",
            "params": {"protocolVersion": mcp_server.HTTP_PROTOCOL_VERSION, "capabilities": {}, "clientInfo": {"name": "test-client", "version": "1"}},
        }, version=mcp_server.HTTP_PROTOCOL_VERSION)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["result"]["protocolVersion"], mcp_server.HTTP_PROTOCOL_VERSION)
        status, _, body = self.post({"jsonrpc": "2.0", "id": "tool-1", "method": "tools/call", "params": {"name": "lottery_catalog", "arguments": {}}}, version=mcp_server.HTTP_PROTOCOL_VERSION)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["id"], "tool-1")
        self.assertEqual(json.loads(body)["result"]["isError"], False)

    def test_http_surrogate_ids_are_rejected_and_surrogate_results_are_escaped(self):
        status, _, body = self.post({"jsonrpc": "2.0", "id": "\ud800", "method": "ping"})
        self.assertEqual(status, 200)
        invalid = json.loads(body)
        self.assertIsNone(invalid["id"])
        self.assertEqual(invalid["error"]["code"], -32600)

        with patch.object(mcp_server, "_tool_result", return_value={"value": "\ud800"}):
            status, _, body = self.post({
                "jsonrpc": "2.0", "id": "ação", "method": "tools/call",
                "params": {"name": "lottery_catalog", "arguments": {}},
            })
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["id"], "ação")
        self.assertEqual(json.loads(body)["result"]["structuredContent"]["value"], "\ud800")
        body.decode("ascii")

    def test_analysis_and_probability_tools(self):
        status, _, body = self.post({
            "jsonrpc": "2.0", "id": 3, "method": "tools/call",
            "params": {"name": "analyze_draws", "arguments": {
                "game": "lotofacil", "draws": [{"contest": 1, "numbers": list(range(1, 16))}],
            }},
        })
        self.assertEqual(status, 200)
        analysis = json.loads(body)["result"]["structuredContent"]
        self.assertFalse(analysis["persisted"])
        self.assertIn("origem não autenticada", analysis["source"])
        status, _, body = self.post({
            "jsonrpc": "2.0", "id": 4, "method": "tools/call",
            "params": {"name": "calculate_ticket_probability", "arguments": {"game": "megasena"}},
        })
        self.assertEqual(status, 200)
        result = json.loads(body)["result"]
        self.assertFalse(result["isError"])
        self.assertEqual(result["structuredContent"]["probability"]["one_in"], 50063860)

    def test_nonfinite_tool_result_is_error_with_id_and_no_structured_content(self):
        status, _, body = self.post({
            "jsonrpc": "2.0", "id": "strict-json", "method": "tools/call",
            "params": {"name": "analyze_games", "arguments": {
                "game": "lotofacil", "tickets": [{"numbers": list(range(1, 16))}],
                "draws": [{"contest": 1, "numbers": list(range(1, 16)), "draw_date": float("inf")}],
            }},
        })
        self.assertEqual(status, 200)
        response = json.loads(body)
        self.assertEqual(response["id"], "strict-json")
        self.assertTrue(response["result"]["isError"])
        self.assertNotIn("structuredContent", response["result"])
        self.assertNotIn(b"Infinity", body)

    def test_unexpected_origin_and_token_configuration_fail_closed(self):
        with patch.dict(os.environ, {"LOTOMASTER_MCP_BEARER_TOKEN": "short"}):
            status, _, body = self.post({"jsonrpc": "2.0", "id": 1, "method": "ping"}, token="short")
        self.assertEqual(status, 503)
        self.assertNotIn(b"short", body)

    def test_non_ascii_bearer_values_fail_closed(self):
        with patch.dict(os.environ, {"LOTOMASTER_MCP_BEARER_TOKEN": "é" + "a" * 40}):
            status, _, body = self.post({"jsonrpc": "2.0", "id": 1, "method": "ping"}, token="é" + "a" * 40)
        self.assertEqual(status, 503)
        self.assertNotIn("é".encode(), body)
        status, _, _ = self.post({"jsonrpc": "2.0", "id": 1, "method": "ping"}, token="é" + "a" * 40)
        self.assertEqual(status, 401)

    def test_initialize_selects_streamable_http_revision_and_preserves_stdio_revisions(self):
        for requested in ("2024-11-05", "2025-03-26", "2025-11-25"):
            response = mcp_server._dispatch({
                "jsonrpc": "2.0", "id": 19, "method": "initialize",
                "params": {"protocolVersion": requested},
            }, transport="http")
            self.assertEqual(response["result"]["protocolVersion"], mcp_server.HTTP_PROTOCOL_VERSION)
        stdio = mcp_server._dispatch({
            "jsonrpc": "2.0", "id": 20, "method": "initialize",
            "params": {"protocolVersion": "2024-11-05"},
        }, transport="stdio")
        self.assertEqual(stdio["result"]["protocolVersion"], "2024-11-05")

        stdio_default = mcp_server._dispatch({
            "jsonrpc": "2.0", "id": 21, "method": "initialize", "params": {},
        }, transport="stdio")
        self.assertEqual(stdio_default["result"]["protocolVersion"], mcp_server.MCP_PROTOCOL_VERSION)
    def test_http_rejects_invalid_request_ids_and_handles_recursion(self):
        for invalid in (None, True, 1.5, [], {}):
            with self.subTest(invalid=invalid):
                status, _, body = self.post({"jsonrpc": "2.0", "id": invalid, "method": "ping"})
                self.assertEqual(status, 200)
                response = json.loads(body)
                self.assertEqual(response["error"]["code"], -32600)
                self.assertIsNone(response["id"])
        status, _, body = self.post({"jsonrpc": "2.0", "id": "ok", "method": "ping"})
        self.assertEqual(json.loads(body)["id"], "ok")
        with patch.object(mcp_server, "_dispatch", side_effect=RecursionError):
            status, _, body = self.post({"jsonrpc": "2.0", "id": 4, "method": "ping"})
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["error"]["code"], -32603)
    def test_json_integer_digit_limit_returns_controlled_http_error(self):
        previous_limit = sys.get_int_max_str_digits()
        self.addCleanup(sys.set_int_max_str_digits, previous_limit)
        sys.set_int_max_str_digits(640)
        body = b'{"jsonrpc":"2.0","id":' + b"9" * 5000 + b',"method":"ping"}'
        connection = http.client.HTTPConnection(self.host, self.port, timeout=5)
        connection.request("POST", mcp_server.MCP_PATH, body, {
            "Content-Type": "application/json", "Accept": "application/json, text/event-stream",
            "Authorization": f"Bearer {TOKEN}",
        })
        response = connection.getresponse()
        self.assertEqual(response.status, 400)
        self.assertIn("JSON inv\\u00e1lido", response.read().decode())
        connection.close()


class MCPReadOnlyTests(unittest.TestCase):
    def test_multiline_secret_redaction_masks_every_line(self):
        secret = 'api_key = "first-line-secret\nsecond-line-secret\nthird-line-secret"'
        redacted = mcp_server._redact_sensitive_text(secret)
        for line in ("first-line-secret", "second-line-secret", "third-line-secret"):
            self.assertNotIn(line, redacted)
        self.assertIn("[REDACTED]", redacted)
    def test_syntax_check_compiles_source_in_memory(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "lotomaster").mkdir()
            (root / "lotomaster" / "valid.py").write_text("x = 1\n", encoding="utf-8")
            checks_called = []

            def pass_unrelated_check(label, *_args, **_kwargs):
                checks_called.append(label)
                return {"check": label, "passed": True}

            with (
                patch.object(mcp_server, "REPO_ROOT", root),
                patch.object(mcp_server, "_assert_branch_edit_access", return_value=mcp_server.EDITABLE_BRANCH),
                patch.object(mcp_server, "_working_tree_fingerprint", return_value="stable"),
                patch.object(mcp_server, "_project_file_index", return_value=[{"path": "lotomaster/valid.py"}]),
                patch.object(mcp_server, "_run_fixed_check", side_effect=pass_unrelated_check),
                patch.object(mcp_server.shutil, "which", return_value="/controlled/node"),
                patch.dict(os.environ, {"LOTOMASTER_MCP_ENABLE_UNITTEST_EXECUTION": "1"}),
            ):
                result = mcp_server._run_branch_checks("stdio")
            syntax = next(check for check in result["checks"] if check["check"] == "python_syntax")
            self.assertTrue(syntax["passed"])
            self.assertEqual(syntax["files_checked"], 1)
            self.assertTrue(result["all_passed"])
            self.assertTrue(checks_called)
            self.assertFalse(list(root.rglob("*.pyc")))

    def test_branch_checks_skip_unittest_without_separate_opt_in(self):
        calls = []

        def pass_check(label, *_args, **_kwargs):
            calls.append(label)
            return {"check": label, "passed": True}

        with (
            patch.object(mcp_server, "_assert_branch_edit_access", return_value=mcp_server.EDITABLE_BRANCH),
            patch.object(mcp_server, "_working_tree_fingerprint", side_effect=["stable", "stable"]),
            patch.object(mcp_server, "_project_file_index", return_value=[]),
            patch.object(mcp_server, "_run_fixed_check", side_effect=pass_check),
            patch.object(mcp_server.shutil, "which", return_value="/controlled/node"),
            patch.dict(os.environ, {"LOTOMASTER_MCP_ENABLE_UNITTEST_EXECUTION": "0"}),
        ):
            result = mcp_server._run_branch_checks("stdio")

        unittest_check = next(item for item in result["checks"] if item["check"] == "unittest_lotomaster")
        self.assertTrue(unittest_check["skipped"])
        self.assertEqual(
            unittest_check["requires_explicit_opt_in"],
            "LOTOMASTER_MCP_ENABLE_UNITTEST_EXECUTION=1",
        )
        self.assertNotIn("unittest_lotomaster", calls)
        self.assertFalse(result["all_passed"])

    def test_read_project_file_omits_digest_without_edit_authorization(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "lotomaster").mkdir()
            (root / "lotomaster" / "script.py").write_text("safe\n", encoding="utf-8")
            with patch.object(mcp_server, "REPO_ROOT", root), patch.dict(
                os.environ, {"LOTOMASTER_MCP_ENABLE_BRANCH_EDIT": "0"},
            ):
                stdio = mcp_server._tool_result(
                    "read_project_file", {"path": "lotomaster/script.py"}, transport="stdio",
                )
                http = mcp_server._tool_result(
                    "read_project_file", {"path": "lotomaster/script.py"}, transport="http",
                )
            self.assertNotIn("sha256", stdio)
            self.assertNotIn("sha256", http)

    def test_missing_history_database_is_not_created(self):
        with tempfile.TemporaryDirectory() as directory:
            missing = Path(directory) / "absent.sqlite3"
            with patch.object(storage, "DB_PATH", missing):
                with self.assertRaisesRegex(ValueError, "não cria nem busca"):
                    mcp_server._tool_result("read_history", {"game": "lotofacil"})
            self.assertFalse(missing.exists())

    def test_history_is_read_from_existing_db_only(self):
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "history.sqlite3"
            with sqlite3.connect(database) as connection:
                connection.execute("CREATE TABLE lottery_draws (game TEXT, contest INTEGER, payload TEXT)")
                connection.execute(
                    "INSERT INTO lottery_draws(game, contest, payload) VALUES(?, ?, ?)",
                    ("lotofacil", 12, json.dumps({"game": "lotofacil", "contest": 12, "numbers": list(range(1, 16))})),
                )
            with patch.object(storage, "DB_PATH", database):
                result = mcp_server._tool_result("read_history", {"game": "lotofacil", "limit": 20})
            self.assertEqual(result["count"], 1)
            self.assertFalse(result["verified_officially"])
            with sqlite3.connect(f"file:{database}?mode=ro", uri=True) as connection:
                self.assertEqual(connection.execute("SELECT COUNT(*) FROM lottery_draws").fetchone()[0], 1)

    def test_generated_preview_does_not_touch_database(self):
        with tempfile.TemporaryDirectory() as directory:
            missing = Path(directory) / "not-created.sqlite3"
            with patch.object(storage, "DB_PATH", missing):
                result = mcp_server._tool_result("generate_ticket_preview", {
                    "game": "lotofacil", "count": 3, "seed": 77,
                })
                second = mcp_server._tool_result("generate_ticket_preview", {
                    "game": "lotofacil", "count": 3, "seed": 77,
                })
            self.assertEqual(result["count"], 3)
            self.assertFalse(result["persisted"])
            self.assertEqual(len(result["items"][0]["numbers"]), 15)
            self.assertEqual(result["items"], second["items"])
            self.assertFalse(missing.exists())

    def test_project_file_listing_redacts_secrets_and_blocks_traversal(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "repo"
            root.mkdir()
            (root / "app.py").write_text(
                'api_key = "sk-abcdefghijklmnopqrstuvwxyz0123456789"\n'
                'authorization = "Bearer 0123456789abcdefghijklmnopqrstuvwxyz"\n'
                'session_token = generic-secret-value-not-a-known-token-prefix\n'
                'description = "safe text"\n',
                encoding="utf-8",
            )
            (root / ".env").write_text("password='never-list'", encoding="utf-8")
            (root / "notes.txt").write_text("safe", encoding="utf-8")
            (root / "secret_notes.txt").write_text("hidden", encoding="utf-8")
            (root / "secrets").mkdir()
            (root / "secrets" / "config.py").write_text("private = 'hidden'", encoding="utf-8")
            (root / "cache.sqlite3").write_bytes(b"SQLite format")
            (root / ".git").mkdir()
            (root / ".git" / "config").write_text("hidden", encoding="utf-8")
            outside = Path(directory) / "outside.py"
            outside.write_text("outside", encoding="utf-8")
            (root / "outside-link.py").symlink_to(outside)
            with patch.object(mcp_server, "REPO_ROOT", root):
                listing = mcp_server._tool_result("list_project_files", {"limit": 20})
                paths = {item["path"] for item in listing["items"]}
                self.assertEqual(paths, {"app.py", "notes.txt"})
                read = mcp_server._tool_result("read_project_file", {"path": "app.py"})
                text = read["content"]
                self.assertIn("[REDACTED]", text)
                self.assertIn("safe text", text)
                self.assertNotIn("sk-abcdefghijklmnopqrstuvwxyz0123456789", text)
                self.assertNotIn("0123456789abcdefghijklmnopqrstuvwxyz", text)
                self.assertNotIn("generic-secret-value-not-a-known-token-prefix", text)
                self.assertNotIn("sha256", read)
                self.assertNotIn("outside-link.py", paths)
                with self.assertRaisesRegex(ValueError, "fora do escopo"):
                    mcp_server._tool_result("read_project_file", {"path": "outside-link.py"})
                with self.assertRaisesRegex(ValueError, "não está no conjunto permitido"):
                    mcp_server._tool_result("read_project_file", {"path": ".env"})
                with self.assertRaisesRegex(ValueError, "não está no conjunto permitido"):
                    mcp_server._tool_result("read_project_file", {"path": "secrets/config.py"})
                with self.assertRaisesRegex(ValueError, "permanecer dentro"):
                    mcp_server._tool_result("read_project_file", {"path": "../outside.txt"})

    def test_project_file_prefix_filter_precedes_global_inventory_limit(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for index in range(mcp_server.MAX_PROJECT_FILES + 20):
                (root / f"global_{index:04}.py").write_text("x=1\n", encoding="utf-8")
            (root / "wanted").mkdir()
            (root / "wanted" / "match.py").write_text("x=2\n", encoding="utf-8")
            with patch.object(mcp_server, "REPO_ROOT", root):
                prefixed = mcp_server._tool_result("list_project_files", {"path_prefix": "wanted"})
                global_listing = mcp_server._tool_result("list_project_files", {"limit": 500})
        self.assertEqual([item["path"] for item in prefixed["items"]], ["wanted/match.py"])
        self.assertEqual(prefixed["count"], 1)
        self.assertEqual(global_listing["count"], mcp_server.MAX_PROJECT_FILES)

    def test_read_project_file_rejects_symlinked_parent_and_hard_links(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "repo"
            outside = Path(directory) / "outside"
            root.mkdir()
            outside.mkdir()
            secret = outside / "private.py"
            secret.write_text("outside secret contents", encoding="utf-8")
            (root / "linked").symlink_to(outside, target_is_directory=True)
            os.link(secret, root / "hardlink.py")

            with patch.object(mcp_server, "REPO_ROOT", root):
                with self.assertRaisesRegex(ValueError, "fora do escopo"):
                    mcp_server._tool_result("read_project_file", {"path": "linked/private.py"})
                with self.assertRaisesRegex(ValueError, "links adicionais"):
                    mcp_server._tool_result("read_project_file", {"path": "hardlink.py"})
                with self.assertRaisesRegex(ValueError, "links adicionais"):
                    mcp_server._read_project_file_bytes(Path("hardlink.py"))

    def test_redaction_covers_auth_headers_and_query_tokens(self):
        secret = "generic_token_value_0123456789abcdefghijklmnopqrstuvwxyz"
        source = (
            f"Authorization: Bearer {secret}\n"
            f"callback=https://example.test/path?access_token={secret}\n"
            "docs=https://modelcontextprotocol.io/specification/2025-11-25/basic/transports"
        )
        result = mcp_server._redact_sensitive_text(source)
        self.assertNotIn(secret, result)
        self.assertIn("Authorization: [REDACTED]", result)
        self.assertIn("access_token=[REDACTED]", result)
        self.assertIn("https://modelcontextprotocol.io/specification/2025-11-25/basic/transports", result)

    def test_redaction_preserves_quoted_values_and_masks_unterminated_values(self):
        valid = mcp_server._redact_sensitive_text('{"api_key": "private value"}')
        self.assertIn('"api_key": "[REDACTED]"', valid)
        self.assertNotIn("private value", valid)

        malformed = mcp_server._redact_sensitive_text('api_key = "private value without a closing quote')
        self.assertNotIn("private value", malformed)

    def test_read_project_file_redacts_adjacent_and_triple_quoted_credentials(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "repo"
            root.mkdir()
            (root / "app.py").write_text(
                'password = "first-secret""adjacent secret"""\n'
                'api_key = """triple-secret\nstill secret"""\n'
                'description = "ordinary text"\n',
                encoding="utf-8",
            )
            with patch.object(mcp_server, "REPO_ROOT", root):
                result = mcp_server._tool_result("read_project_file", {"path": "app.py"})
        content = result["content"]
        for secret in ("first-secret", "adjacent secret", "triple-secret", "still secret"):
            self.assertNotIn(secret, content)
        self.assertEqual(result["total_lines"], 4)
        self.assertIn('description = "ordinary text"', content)
        self.assertIn("[REDACTED]", content)

    def test_read_project_file_redacts_python_string_prefixes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = (
                'api_key = r"raw credential with spaces"\n'
                'password = R"""multiline raw credential\ncontinued private text"""\n'
                'description = "ordinary text"\n'
            )
            (root / "app.py").write_text(source, encoding="utf-8")
            with patch.object(mcp_server, "REPO_ROOT", root):
                result = mcp_server._tool_result("read_project_file", {"path": "app.py"})
        content = result["content"]
        self.assertNotIn("raw credential", content)
        self.assertNotIn("continued private text", content)
        self.assertEqual(result["total_lines"], len(source.splitlines()))
        self.assertIn('api_key = r"[REDACTED]"', content)
        self.assertIn('description = "ordinary text"', content)

    def test_carriage_return_inside_secret_keeps_following_source_line_number(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = 'api_key = "first-secret\rsecond-secret"\rafter_secret\r'
            (root / "app.py").write_bytes(source.encode("utf-8"))
            with patch.object(mcp_server, "REPO_ROOT", root):
                result = mcp_server._tool_result("read_project_file", {"path": "app.py"})
        self.assertNotIn("first-secret", result["content"])
        self.assertNotIn("second-secret", result["content"])
        self.assertEqual(result["total_lines"], 3)
        self.assertIn("3: after_secret", result["content"])

    def test_quoted_redaction_does_not_merge_cr_with_following_lf(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = 'api_key = "first-secret\rsecond-secret"\nafter_secret\n'
            (root / "app.py").write_bytes(source.encode("utf-8"))
            with patch.object(mcp_server, "REPO_ROOT", root):
                result = mcp_server._tool_result("read_project_file", {"path": "app.py"})
        self.assertNotIn("first-secret", result["content"])
        self.assertNotIn("second-secret", result["content"])
        self.assertEqual(result["total_lines"], len(source.splitlines()))
        self.assertEqual(result["total_lines"], 3)
        self.assertIn("3: after_secret", result["content"])

    def test_redaction_handles_repeated_private_key_markers_without_backtracking(self):
        complete = "-----BEGIN RSA PRIVATE KEY-----\nsecret material\n-----END RSA PRIVATE KEY-----"
        redacted = mcp_server._redact_sensitive_text(complete)
        self.assertEqual(len(redacted.splitlines()), len(complete.splitlines()))
        self.assertIn("[REDACTED PRIVATE KEY BLOCK]", redacted)
        self.assertNotIn("secret material", redacted)
        self.assertEqual(redacted.endswith(("\r", "\n")), complete.endswith(("\r", "\n")))

        complete_crlf = "\r\n".join(("-----BEGIN RSA PRIVATE KEY-----", "secret material", "-----END RSA PRIVATE KEY-----"))
        redacted_crlf = mcp_server._redact_sensitive_text(complete_crlf)
        self.assertEqual(len(redacted_crlf.splitlines()), len(complete_crlf.splitlines()))
        self.assertEqual(redacted_crlf.endswith(("\r", "\n")), complete_crlf.endswith(("\r", "\n")))
        self.assertEqual(redacted_crlf.count("\r\n"), complete_crlf.count("\r\n"))
        self.assertNotIn("secret material", redacted_crlf)

        incomplete = "-----BEGIN PRIVATE KEY-----\n" * 5000
        self.assertEqual(mcp_server._redact_sensitive_text(incomplete), incomplete)

    def test_private_key_redaction_preserves_pagination_line_numbers(self):
        marker = "fixture-payload-a17c"
        cases = (
            ("LF", "\n", True, ""),
            ("CRLF", "\r\n", True, ""),
            ("CRLF without final newline", "\r\n", False, ""),
            ("CRLF same-line suffix", "\r\n", True, "_suffix"),
        )
        for label, line_ending, final_newline, suffix in cases:
            with self.subTest(label=label), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                source = line_ending.join(
                    (
                        "before",
                        "-----BEGIN PRIVATE KEY-----",
                        marker,
                        "-----END PRIVATE KEY-----" + suffix,
                        "after",
                        "last",
                    )
                )
                if final_newline:
                    source += line_ending
                redacted = mcp_server._redact_private_key_blocks(source)
                self.assertEqual(len(redacted.splitlines()), len(source.splitlines()))
                self.assertEqual(redacted.endswith(("\r", "\n")), source.endswith(("\r", "\n")))
                self.assertEqual(redacted.count(line_ending), source.count(line_ending))
                if line_ending == "\r\n":
                    self.assertNotIn("\n", redacted.replace("\r\n", ""))
                    self.assertNotIn("\r", redacted.replace("\r\n", ""))
                self.assertNotIn(marker, redacted)

                (root / "keys.py").write_bytes(source.encode("utf-8"))
                with patch.object(mcp_server, "REPO_ROOT", root):
                    first = mcp_server._tool_result("read_project_file", {"path": "keys.py", "start_line": 1, "max_lines": 3})
                    second = mcp_server._tool_result("read_project_file", {"path": "keys.py", "start_line": 4, "max_lines": 3})
                self.assertEqual((first["total_lines"], first["start_line"], first["end_line"]), (6, 1, 3))
                self.assertEqual((second["total_lines"], second["start_line"], second["end_line"]), (6, 4, 6))
                self.assertNotIn(marker, first["content"] + second["content"])
                self.assertIn("4: ", second["content"])
                self.assertIn("5: after", second["content"])
                if suffix:
                    self.assertIn(f"4: {suffix}", second["content"])

    def test_private_key_redaction_preserves_separate_cr_and_lf_line_numbers(self):
        marker = "fixture-payload-a17c"
        source = (
            "-----BEGIN PRIVATE KEY-----\r"
            f"{marker}\n"
            "-----END PRIVATE KEY-----\n"
            "after\n"
        )
        self.assertEqual(len(source.splitlines()), 4)

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "keys.py").write_bytes(source.encode("utf-8"))
            with patch.object(mcp_server, "REPO_ROOT", root):
                result = mcp_server._tool_result(
                    "read_project_file",
                    {"path": "keys.py", "start_line": 1, "max_lines": 10},
                )

        self.assertEqual((result["total_lines"], result["start_line"], result["end_line"]), (4, 1, 4))
        self.assertNotIn(marker, result["content"])
        self.assertIn("4: after", result["content"])

    def test_analyze_games_is_bounded_and_non_persistent(self):
        with tempfile.TemporaryDirectory() as directory:
            missing = Path(directory) / "must-not-exist.sqlite3"
            draw = {"game": "lotofacil", "contest": 17, "numbers": list(range(1, 16))}
            ticket = {"numbers": list(range(1, 16))}
            with patch.object(storage, "DB_PATH", missing):
                result = mcp_server._tool_result("analyze_games", {
                    "game": "lotofacil", "tickets": [ticket], "draws": [draw],
                })
                self.assertFalse(missing.exists())
            self.assertFalse(result["persisted"])
            self.assertFalse(result["local_storage_accessed"])
            self.assertEqual(result["analysis"]["evaluated_tickets"], 1)
            self.assertEqual(result["analysis"]["evaluated_contests"], 1)
            with self.assertRaisesRegex(ValueError, "1 a 100 jogos"):
                mcp_server._tool_result("analyze_games", {
                    "game": "lotofacil", "tickets": [ticket] * 101, "draws": [draw],
                })

    def test_stdio_round_trip_needs_no_bearer_and_emits_only_jsonrpc(self):
        payload = (
            '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}\n'
            '{"jsonrpc":"2.0","method":"notifications/initialized"}\n'
            '{"jsonrpc":"2.0","id":2,"method":"tools/list"}\n'
        )
        output = io.StringIO()
        with patch.dict(os.environ, {}, clear=True):
            mcp_server.serve_stdio(io.StringIO(payload), output)
        responses = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual([item["id"] for item in responses], [1, 2])
        self.assertEqual(responses[0]["result"]["serverInfo"]["name"], "lotomaster-mcp")
        self.assertEqual(len(responses[1]["result"]["tools"]), 9)

    def test_stdio_invalid_utf8_frame_does_not_block_next_request(self):
        request = json.dumps({
            "jsonrpc": "2.0", "id": "ação", "method": "tools/call",
            "params": {"name": "lottery_catalog", "arguments": {}},
        }, ensure_ascii=False).encode("utf-8")
        output = io.StringIO()
        with patch.dict(os.environ, {}, clear=True), patch.object(
            mcp_server, "_tool_result", return_value={"value": "\ud800"},
        ):
            mcp_server.serve_stdio(io.BytesIO(b"\xff\n" + request + b"\n"), output)
        responses = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual(len(responses), 2)
        self.assertEqual(responses[0]["error"]["code"], -32700)
        self.assertIsNone(responses[0]["id"])
        self.assertEqual(responses[1]["id"], "ação")
        self.assertEqual(responses[1]["result"]["structuredContent"]["value"], "\ud800")
        output.getvalue().encode("ascii")

    def test_stdio_default_streams_are_configured_as_utf8(self):
        class FakeStream:
            def __init__(self, input_text=""):
                self.input_text = input_text
                self.output_text = ""
                self.configured = None
            def reconfigure(self, **kwargs):
                self.configured = kwargs
            def readline(self, _limit):
                line, separator, remaining = self.input_text.partition("\n")
                if not separator:
                    self.input_text = ""
                    return line
                self.input_text = remaining
                return line + separator
            def write(self, text):
                self.output_text += text
            def flush(self):
                return None
        source, destination = FakeStream('{"jsonrpc":"2.0","id":1,"method":"ping"}\n'), FakeStream()
        with patch.object(mcp_server.sys, "stdin", source), patch.object(mcp_server.sys, "stdout", destination):
            mcp_server.serve_stdio()
        self.assertEqual(source.configured, {"encoding": "utf-8", "errors": "strict"})
        self.assertEqual(destination.configured, {"encoding": "utf-8", "errors": "strict"})
        self.assertEqual(json.loads(destination.output_text)["id"], 1)
    def test_stdio_rejects_invalid_ids_and_recursion_does_not_stop_stream(self):
        payload = '{"jsonrpc":"2.0","id":true,"method":"ping"}\n'
        payload += '{"jsonrpc":"2.0","id":2,"method":"ping"}\n'
        output = io.StringIO()
        mcp_server.serve_stdio(io.StringIO(payload), output)
        responses = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual(responses[0]["error"]["code"], -32600)
        self.assertEqual(responses[1]["id"], 2)
        deep = '{"jsonrpc":"2.0","id":3,"method":"ping","params":' + '[' * 1200 + '0' + ']' * 1200 + '}\n'
        output = io.StringIO()
        mcp_server.serve_stdio(io.StringIO(deep + '{"jsonrpc":"2.0","id":4,"method":"ping"}\n'), output)
        responses = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual(responses[-1]["id"], 4)
    def test_stdio_json_integer_digit_limit_does_not_stop_next_line(self):
        previous_limit = sys.get_int_max_str_digits()
        self.addCleanup(sys.set_int_max_str_digits, previous_limit)
        sys.set_int_max_str_digits(640)
        payload = '{"jsonrpc":"2.0","id":' + "9" * 5000 + ',"method":"ping"}\n'
        payload += '{"jsonrpc":"2.0","id":2,"method":"ping"}\n'
        output = io.StringIO()
        mcp_server.serve_stdio(io.StringIO(payload), output)
        responses = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual(responses[0]["error"]["code"], -32700)
        self.assertEqual(responses[1], {"jsonrpc": "2.0", "id": 2, "result": {}})

    def test_stdio_subprocess_starts_without_http_token(self):
        environment = os.environ.copy()
        environment.pop("LOTOMASTER_MCP_BEARER_TOKEN", None)
        completed = subprocess.run(
            [sys.executable, "-m", "lotomaster.mcp_server", "--transport", "stdio"],
            input='{"jsonrpc":"2.0","id":9,"method":"ping"}\n',
            text=True, capture_output=True, cwd=Path(__file__).resolve().parents[2],
            env=environment, timeout=10,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(completed.stderr, "")
        self.assertEqual(json.loads(completed.stdout), {"jsonrpc": "2.0", "id": 9, "result": {}})

    def test_resource_describes_non_accessible_browser_data(self):
        response = mcp_server._dispatch({"jsonrpc": "2.0", "id": 2, "method": "resources/read", "params": {"uri": "lotomaster://overview"}})
        text = response["result"]["contents"][0]["text"]
        self.assertIn("localStorage", text)
        self.assertIn("não são visíveis", text)
        self.assertNotIn("LOTOMASTER_MCP_BEARER_TOKEN=", text)


class MCPBranchEditTests(unittest.TestCase):
    def _git(self, root, *arguments):
        environment = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        environment.update({
            "HOME": "/nonexistent", "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull, "GIT_TERMINAL_PROMPT": "0",
        })
        return subprocess.run(
            ["git", "-C", str(root), *arguments], check=True,
            capture_output=True, text=True, timeout=10, env=environment,
        )

    def _bounded_fifo_child(self, root, script):
        project_root = Path(__file__).resolve().parents[2]
        environment = {
            "PATH": os.environ.get("PATH", ""),
            "PYTHONPATH": str(project_root),
            "PYTHONNOUSERSITE": "1",
        }
        return subprocess.run(
            [sys.executable, "-c", script, str(root)], cwd=project_root,
            env=environment, capture_output=True, text=True, timeout=2,
        )

    def _repo(self, branch=mcp_server.EDITABLE_BRANCH):
        temporary = tempfile.TemporaryDirectory()
        root = Path(temporary.name)
        (root / "lotomaster").mkdir()
        target = root / "lotomaster" / "script.py"
        target.write_text("before\n", encoding="utf-8")
        self._git(root, "init", "-q")
        self._git(root, "branch", "-M", branch)
        self._git(root, "config", "user.name", "MCP Test")
        self._git(root, "config", "user.email", "mcp-test@example.invalid")
        self._git(root, "config", "commit.gpgsign", "false")
        self._git(root, "config", "tag.gpgsign", "false")
        self._git(root, "add", "lotomaster/script.py")
        self._git(root, "commit", "-q", "-m", "base")
        return temporary, root, target

    def test_authorized_digest_is_available_for_safe_file_outside_capped_listing(self):
        temporary, root, _ = self._repo()
        self.addCleanup(temporary.cleanup)
        target = root / "lotomaster" / "z" / "eligible.py"
        target.parent.mkdir()
        raw = b"safe content\n"
        target.write_bytes(raw)
        with (
            patch.object(mcp_server, "REPO_ROOT", root),
            patch.object(mcp_server, "_project_file_index", return_value=[]),
            patch.dict(os.environ, {"LOTOMASTER_MCP_ENABLE_BRANCH_EDIT": "1"}),
        ):
            authorized = mcp_server._tool_result(
                "read_project_file", {"path": "lotomaster/z/eligible.py"}, transport="stdio",
            )
            with self.assertRaisesRegex(ValueError, "conjunto permitido"):
                mcp_server._tool_result(
                    "read_project_file", {"path": "lotomaster/z/eligible.py"}, transport="http",
                )
        self.assertEqual(authorized["sha256"], hashlib.sha256(raw).hexdigest())

    def test_edit_tools_are_opt_in_and_stdio_only(self):
        with patch.dict(os.environ, {"LOTOMASTER_MCP_ENABLE_BRANCH_EDIT": "0"}):
            disabled = mcp_server._dispatch({"jsonrpc": "2.0", "id": 0, "method": "tools/list"}, transport="stdio")
            disabled_names = {item["name"] for item in disabled["result"]["tools"]}
            self.assertEqual(len(disabled_names), 9)
        temporary, root, _ = self._repo()
        self.addCleanup(temporary.cleanup)
        with patch.object(mcp_server, "REPO_ROOT", root), patch.dict(os.environ, {
            "LOTOMASTER_MCP_ENABLE_BRANCH_EDIT": "1",
            mcp_server.HTTP_PROJECT_FILES_OPT_IN: "0",
        }):
            stdio = mcp_server._dispatch({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, transport="stdio")
            stdio_init = mcp_server._dispatch({"jsonrpc": "2.0", "id": 5, "method": "initialize", "params": {}}, transport="stdio")
            http = mcp_server._dispatch({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, transport="http")
            stdio_names = {item["name"] for item in stdio["result"]["tools"]}
            http_names = {item["name"] for item in http["result"]["tools"]}
            self.assertTrue({"edit_branch_file", "review_branch_diff", "run_branch_checks"} <= stdio_names)
            self.assertIn("Modo opcional de edição local ativo", stdio_init["result"]["instructions"])
            self.assertEqual(len(http_names), 7)
            self.assertFalse({"edit_branch_file", "review_branch_diff", "run_branch_checks"} & http_names)
            self.assertFalse({"list_project_files", "read_project_file"} & http_names)
            denied = mcp_server._dispatch({
                "jsonrpc": "2.0", "id": 3, "method": "tools/call",
                "params": {"name": "edit_branch_file", "arguments": {}},
            }, transport="http")
            self.assertTrue(denied["result"]["isError"])

    def test_edit_path_validation_does_not_depend_on_capped_project_listing(self):
        temporary, root, _ = self._repo()
        self.addCleanup(temporary.cleanup)
        target = root / "lotomaster" / "z" / "target.py"
        target.parent.mkdir()
        target.write_text("eligible\n", encoding="utf-8")
        with (
            patch.object(mcp_server, "REPO_ROOT", root),
            patch.object(
                mcp_server, "_project_file_index",
                side_effect=AssertionError("editing must not use the capped listing"),
            ),
        ):
            self.assertEqual(
                mcp_server._editable_path_components("lotomaster/z/target.py"),
                ["lotomaster", "z", "target.py"],
            )

    def test_editor_rejects_fastapi_served_static_assets(self):
        temporary, root, _ = self._repo()
        self.addCleanup(temporary.cleanup)
        target = root / "lotomaster" / "static" / "app.js"
        target.parent.mkdir()
        original = "window.fixture = 'original';\n"
        target.write_text(original, encoding="utf-8")
        expected_sha256 = hashlib.sha256(target.read_bytes()).hexdigest()
        with patch.object(mcp_server, "REPO_ROOT", root), patch.dict(
            os.environ, {"LOTOMASTER_MCP_ENABLE_BRANCH_EDIT": "1"},
        ):
            response = mcp_server._dispatch({
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": "edit_branch_file", "arguments": {
                    "path": "lotomaster/static/app.js", "expected_sha256": expected_sha256,
                    "content": "window.fixture = 'changed';\n",
                }},
            }, transport="stdio")
        self.assertTrue(response["result"]["isError"])
        self.assertIn("somente leitura", response["result"]["content"][0]["text"])
        self.assertEqual(target.read_text(encoding="utf-8"), original)

    def test_edit_uses_expected_hash_and_diff_redacts_sensitive_values(self):
        temporary, root, target = self._repo()
        self.addCleanup(temporary.cleanup)
        original_hash = hashlib.sha256(target.read_bytes()).hexdigest()
        new_content = 'api_key = "sk-abcdefghijklmnopqrstuvwxyz0123456789"\n'
        with patch.object(mcp_server, "REPO_ROOT", root), patch.dict(os.environ, {"LOTOMASTER_MCP_ENABLE_BRANCH_EDIT": "1"}):
            read = mcp_server._dispatch({
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": "read_project_file", "arguments": {"path": "lotomaster/script.py"}},
            }, transport="stdio")["result"]["structuredContent"]
            result = mcp_server._dispatch({
                "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                "params": {"name": "edit_branch_file", "arguments": {
                    "path": "lotomaster/script.py", "expected_sha256": original_hash, "content": new_content,
                }},
            }, transport="stdio")["result"]["structuredContent"]
            review = mcp_server._tool_result("review_branch_diff", {}, transport="stdio")
            self.assertEqual(read["sha256"], original_hash)
        self.assertTrue(result["changed"])
        self.assertFalse(result["committed"])
        self.assertFalse(result["published"])
        self.assertEqual(result["previous_sha256"], original_hash)
        self.assertEqual(result["sha256"], hashlib.sha256(new_content.encode("utf-8")).hexdigest())
        self.assertIn("best-effort", result["concurrency_check"])
        self.assertIn("checkout exclusivo", result["concurrency_check"])
        self.assertIn("capturada no início", result["concurrency_check"])
        self.assertEqual(target.read_text(encoding="utf-8"), new_content)
        self.assertEqual(list((root / "lotomaster").glob(".lotomaster-mcp-edit-*.tmp")), [])
        self.assertEqual(review["changed_files"], ["lotomaster/script.py"])
        self.assertIn("[REDACTED]", review["diff"])
        self.assertNotIn("sk-abcdefghijklmnopqrstuvwxyz0123456789", review["diff"])

    @unittest.skipUnless(hasattr(os, "mkfifo"), "FIFO requer suporte POSIX")
    def test_edit_rejects_fifo_without_blocking(self):
        temporary, root, _ = self._repo()
        self.addCleanup(temporary.cleanup)
        fifo = root / "lotomaster" / "pipe.py"
        os.mkfifo(fifo)
        script = (
            "import os,sys\nfrom pathlib import Path\nfrom lotomaster import mcp_server\n"
            "mcp_server.REPO_ROOT=Path(sys.argv[1])\nos.environ['LOTOMASTER_MCP_ENABLE_BRANCH_EDIT']='1'\n"
            "try: mcp_server._tool_result('edit_branch_file', {'path':'lotomaster/pipe.py',"
            "'expected_sha256':'0000000000000000000000000000000000000000000000000000000000000000',"
            "'content':'safe\\n'}, transport='stdio')\n"
            "except ValueError as error: print(error)\n"
        )
        result = self._bounded_fifo_child(root, script)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Arquivo inexistente", result.stdout)

    @unittest.skipUnless(hasattr(os, "mkfifo"), "FIFO requer suporte POSIX")
    def test_edit_rejects_fifo_on_reopen_without_blocking(self):
        temporary, root, target = self._repo()
        self.addCleanup(temporary.cleanup)
        script = (
            "import os,sys; from pathlib import Path; from lotomaster import mcp_server; "
            "mcp_server.REPO_ROOT=Path(sys.argv[1]); os.environ['LOTOMASTER_MCP_ENABLE_BRANCH_EDIT']='1'; "
            "original_open=os.open; file_open_count=[0]; target=Path(sys.argv[1])/'lotomaster'/'script.py'\n"
            "def replacing_open(path, flags, *args, **kwargs):\n"
            "    if path=='script.py' and kwargs.get('dir_fd') is not None:\n"
            "        file_open_count[0]+=1\n"
            "        if file_open_count[0]==2: target.unlink(); os.mkfifo(target)\n"
            "    return original_open(path, flags, *args, **kwargs)\n"
            "os.open=replacing_open\n"
            "try: mcp_server._tool_result('edit_branch_file', {'path':'lotomaster/script.py',"
            "'expected_sha256':'" + hashlib.sha256(b"before\n").hexdigest() + "',"
            "'content':'safe\\n'}, transport='stdio')\n"
            "except ValueError as error: print(error)\n"
        )
        result = self._bounded_fifo_child(root, script)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("tipo não permitido", result.stdout)
        self.assertTrue(target.exists())

    def test_review_preserves_carriage_return_git_path_exactly(self):
        temporary, root, target = self._repo()
        self.addCleanup(temporary.cleanup)
        cr_path = root / "lotomaster" / "carriage\rreturn.py"
        cr_path.write_text("before\n", encoding="utf-8")
        self._git(root, "add", "lotomaster/carriage\rreturn.py")
        self._git(root, "commit", "-q", "-m", "add CR path")
        cr_path.write_text("after\n", encoding="utf-8")
        with (
            patch.object(mcp_server, "REPO_ROOT", root),
            patch.object(mcp_server, "_assert_branch_edit_access", return_value=mcp_server.EDITABLE_BRANCH),
        ):
            result = mcp_server._tool_result("review_branch_diff", {}, transport="stdio")
            changed, _excluded, _omitted, statuses = mcp_server._safe_changed_paths()
        expected = "lotomaster/carriage\rreturn.py"
        self.assertIn(expected, result["changed_files"])
        self.assertIn(expected, changed)
        self.assertEqual(statuses[expected], " M")
        self.assertIn("a/lotomaster/carriage\\rreturn.py", result["diff"])
        self.assertIn("b/lotomaster/carriage\\rreturn.py", result["diff"])
        self.assertTrue(result["diff_complete"])

    def test_review_preserves_listed_path_with_newline_in_git_status(self):
        temporary, root, _ = self._repo()
        self.addCleanup(temporary.cleanup)
        unusual = "lotomaster/line\nbreak.py"
        target = root / unusual
        target.write_text("before\n", encoding="utf-8")
        self._git(root, "add", "--", unusual)
        self._git(root, "commit", "-q", "-m", "add unusual safe path")
        target.write_text("after\n", encoding="utf-8")
        with patch.object(mcp_server, "REPO_ROOT", root), patch.dict(
            os.environ, {"LOTOMASTER_MCP_ENABLE_BRANCH_EDIT": "1"},
        ):
            listed = {item["path"] for item in mcp_server._project_file_index()}
            changed, excluded, _count, statuses = mcp_server._safe_changed_paths()
        self.assertIn(unusual, listed)
        self.assertIn(unusual, changed)
        self.assertIn(unusual, statuses)
        self.assertNotIn(unusual, excluded)
    def test_review_separates_staged_and_unstaged_changes_and_keeps_safe_deletions(self):
        temporary, root, target = self._repo()
        self.addCleanup(temporary.cleanup)
        deleted = root / "lotomaster" / "deleted.py"
        deleted.write_text("tracked preimage\n", encoding="utf-8")
        self._git(root, "add", "lotomaster/deleted.py")
        self._git(root, "commit", "-q", "-m", "add deletable module")
        target.write_text("staged version\n", encoding="utf-8")
        self._git(root, "add", "lotomaster/script.py")
        target.write_text("working-tree version\n", encoding="utf-8")
        deleted.unlink()
        with patch.object(mcp_server, "REPO_ROOT", root), patch.dict(os.environ, {"LOTOMASTER_MCP_ENABLE_BRANCH_EDIT": "1"}):
            review = mcp_server._tool_result("review_branch_diff", {}, transport="stdio")
        self.assertEqual(review["staged_files"], ["lotomaster/script.py"])
        self.assertEqual(review["changed_files"], ["lotomaster/deleted.py", "lotomaster/script.py"])
        self.assertIn("Staged changes:", review["diff"])
        self.assertIn("Unstaged changes:", review["diff"])
        self.assertIn("tracked preimage", review["diff"])
        self.assertIn("staged version", review["diff"])
        self.assertIn("working-tree version", review["diff"])

    def test_review_detects_owner_execute_removal_with_staged_content(self):
        temporary, root, target = self._repo()
        self.addCleanup(temporary.cleanup)
        target.chmod(0o755)
        self._git(root, "add", "lotomaster/script.py")
        self._git(root, "commit", "-q", "-m", "make module executable")
        target.write_text("staged content\n", encoding="utf-8")
        self._git(root, "add", "lotomaster/script.py")
        target.chmod(0o655)
        with patch.object(mcp_server, "REPO_ROOT", root), patch.dict(
            os.environ, {"LOTOMASTER_MCP_ENABLE_BRANCH_EDIT": "1"},
        ):
            review = mcp_server._tool_result("review_branch_diff", {}, transport="stdio")
        self.assertEqual(review["staged_files"], ["lotomaster/script.py"])
        self.assertEqual(review["changed_files"], ["lotomaster/script.py"])
        self.assertIn("staged content", review["diff"])
        self.assertIn("old mode 100755", review["diff"])
        self.assertIn("new mode 100644", review["diff"])
        self.assertTrue(review["diff_complete"])

    def test_review_keeps_staged_addition_deleted_from_working_tree(self):
        temporary, root, _ = self._repo()
        self.addCleanup(temporary.cleanup)
        added = root / "lotomaster" / "added_then_deleted.py"
        added.write_text("staged addition\n", encoding="utf-8")
        self._git(root, "add", "lotomaster/added_then_deleted.py")
        added.unlink()
        with patch.object(mcp_server, "REPO_ROOT", root), patch.dict(
            os.environ, {"LOTOMASTER_MCP_ENABLE_BRANCH_EDIT": "1"},
        ):
            review = mcp_server._tool_result("review_branch_diff", {}, transport="stdio")
        self.assertEqual(review["staged_files"], ["lotomaster/added_then_deleted.py"])
        self.assertEqual(review["changed_files"], ["lotomaster/added_then_deleted.py"])
        self.assertIn("staged addition", review["diff"])
        self.assertIn("Unstaged changes:", review["diff"])

    def test_staged_diff_uses_captured_index_not_live_index(self):
        temporary, root, target = self._repo()
        self.addCleanup(temporary.cleanup)
        target.write_text("captured staged version\n", encoding="utf-8")
        self._git(root, "add", "lotomaster/script.py")
        head = self._git(root, "rev-parse", "HEAD").stdout.strip()
        with patch.object(mcp_server, "REPO_ROOT", root):
            captured_head, sources, excluded = mcp_server._capture_diff_source_versions(["lotomaster/script.py"])
            self.assertEqual(captured_head, head)
            self.assertEqual(excluded, [])
            target.write_text("live index version\n", encoding="utf-8")
            self._git(root, "add", "lotomaster/script.py")
            diff = mcp_server._render_staged_diff_from_snapshot(
                captured_head, ["lotomaster/script.py"], sources,
            )
        self.assertIn("captured staged version", diff)
        self.assertNotIn("live index version", diff)

    def test_unstaged_diff_uses_captured_index_and_worktree_not_live_versions(self):
        temporary, root, target = self._repo()
        self.addCleanup(temporary.cleanup)
        target.write_text("captured index version\n", encoding="utf-8")
        self._git(root, "add", "lotomaster/script.py")
        target.write_text("captured worktree version\n", encoding="utf-8")
        path = "lotomaster/script.py"
        with patch.object(mcp_server, "REPO_ROOT", root):
            head, sources, excluded = mcp_server._capture_diff_source_versions([path])
            self.assertEqual(excluded, [])
            target.write_text("live index version\n", encoding="utf-8")
            self._git(root, "add", path)
            target.write_text("live worktree version\n", encoding="utf-8")
            diff = mcp_server._render_unstaged_diff_from_snapshot(head, [path], sources)
        self.assertIn("captured index version", diff)
        self.assertIn("captured worktree version", diff)
        self.assertNotIn("live index version", diff)
        self.assertNotIn("live worktree version", diff)

    def test_ignored_new_intent_to_add_is_not_staged_and_renders_as_new_file(self):
        temporary, root, _ = self._repo()
        self.addCleanup(temporary.cleanup)
        path = "lotomaster/intent_to_add.py"
        target = root / path
        target.write_text("intent-to-add contents\n", encoding="utf-8")
        exclude = root / ".git" / "info" / "exclude"
        exclude.parent.mkdir(parents=True, exist_ok=True)
        with exclude.open("a", encoding="utf-8") as patterns:
            patterns.write(f"\n{path}\n")
        self._git(root, "add", "-N", "--force", "--", path)
        with patch.object(mcp_server, "REPO_ROOT", root), patch.dict(
            os.environ, {"LOTOMASTER_MCP_ENABLE_BRANCH_EDIT": "1"},
        ):
            review = mcp_server._tool_result("review_branch_diff", {}, transport="stdio")
        self.assertEqual(review["staged_files"], [])
        self.assertEqual(review["changed_files"], [path])
        self.assertTrue(review["diff_complete"])
        self.assertIn("Unstaged changes:", review["diff"])
        self.assertNotIn("Staged changes:", review["diff"])
        self.assertIn("new file mode", review["diff"])
        self.assertIn("/dev/null", review["diff"])
        self.assertIn("intent-to-add contents", review["diff"])

    def test_empty_intent_to_add_is_distinct_from_a_staged_empty_file(self):
        temporary, root, target = self._repo()
        self.addCleanup(temporary.cleanup)
        intent = root / "lotomaster" / "empty_intent.py"
        staged = root / "lotomaster" / "empty_staged.py"
        intent.touch()
        staged.touch()
        self._git(root, "add", "-N", "lotomaster/empty_intent.py")
        self._git(root, "add", "lotomaster/empty_staged.py")
        with patch.object(mcp_server, "REPO_ROOT", root), patch.dict(
            os.environ, {"LOTOMASTER_MCP_ENABLE_BRANCH_EDIT": "1"},
        ):
            review = mcp_server._tool_result("review_branch_diff", {}, transport="stdio")
        self.assertEqual(review["staged_files"], ["lotomaster/empty_staged.py"])
        self.assertTrue(review["diff_complete"])
        staged_diff, unstaged_diff = review["diff"].split("Unstaged changes:", 1)
        self.assertIn("empty_staged.py", staged_diff)
        self.assertNotIn("empty_intent.py", staged_diff)
        self.assertIn("empty_intent.py", unstaged_diff)

    def test_staged_deletion_with_intent_to_add_preserves_both_diff_sides(self):
        temporary, root, _ = self._repo()
        self.addCleanup(temporary.cleanup)
        path = "lotomaster/empty_tracked.py"
        target = root / path
        target.touch()
        self._git(root, "add", path)
        self._git(root, "commit", "-q", "-m", "add empty tracked file")
        self._git(root, "rm", "--cached", "--force", path)
        target.write_text("replacement after staged deletion\n", encoding="utf-8")
        self._git(root, "add", "--intent-to-add", "--force", "--", path)
        self.assertTrue(self._git(root, "status", "--porcelain=v1", "--untracked-files=no").stdout.startswith("DA "))

        with patch.object(mcp_server, "REPO_ROOT", root), patch.dict(
            os.environ, {"LOTOMASTER_MCP_ENABLE_BRANCH_EDIT": "1"},
        ):
            review = mcp_server._tool_result("review_branch_diff", {}, transport="stdio")
        self.assertEqual(review["staged_files"], [path])
        self.assertTrue(review["diff_complete"])
        staged_diff, unstaged_diff = review["diff"].split("Unstaged changes:", 1)
        self.assertIn("deleted file mode", staged_diff)
        self.assertIn("new file mode", unstaged_diff)
        self.assertIn("/dev/null", unstaged_diff)
        self.assertIn("replacement after staged deletion", unstaged_diff)

    @unittest.skipUnless(os.name == "posix", "symlink de arquivo requer suporte POSIX")
    def test_staged_diff_survives_unsafe_symlink_worktree_copy(self):
        temporary, root, target = self._repo()
        self.addCleanup(temporary.cleanup)
        target.write_text("captured staged version\n", encoding="utf-8")
        self._git(root, "add", "lotomaster/script.py")
        outside = root / "outside-private.txt"
        outside.write_text("must not enter the staged diff\n", encoding="utf-8")
        target.unlink()
        target.symlink_to(outside)
        with patch.object(mcp_server, "REPO_ROOT", root), patch.dict(
            os.environ, {"LOTOMASTER_MCP_ENABLE_BRANCH_EDIT": "1"},
        ):
            review = mcp_server._tool_result("review_branch_diff", {}, transport="stdio")
        self.assertEqual(review["staged_files"], ["lotomaster/script.py"])
        self.assertEqual(review["worktree_excluded_files"], ["lotomaster/script.py"])
        self.assertFalse(review["diff_complete"])
        self.assertIn("captured staged version", review["diff"])
        self.assertNotIn("must not enter", review["diff"])

    @unittest.skipUnless(os.name == "posix", "symlink de diretório requer suporte POSIX")
    def test_fallback_rejects_symlinked_parent_and_keeps_staged_diff(self):
        temporary, root, target = self._repo()
        self.addCleanup(temporary.cleanup)
        target.write_text("captured staged version\n", encoding="utf-8")
        self._git(root, "add", "lotomaster/script.py")
        outside = root.parent / f"{root.name}-outside"
        outside.mkdir()
        outside_target = outside / "script.py"
        outside_target.write_text("outside checkout contents\n", encoding="utf-8")
        self.addCleanup(lambda: outside.rmdir() if outside.exists() else None)
        self.addCleanup(lambda: outside_target.unlink() if outside_target.exists() else None)
        target.unlink()
        target.parent.rmdir()
        target.parent.symlink_to(outside, target_is_directory=True)

        def fallback_snapshot(path):
            return mcp_server._safe_worktree_snapshot_fallback(root.joinpath(*path.split("/")))

        with (
            patch.object(mcp_server, "REPO_ROOT", root),
            patch.object(mcp_server, "_safe_worktree_snapshot", side_effect=fallback_snapshot),
            patch.dict(os.environ, {"LOTOMASTER_MCP_ENABLE_BRANCH_EDIT": "1"}),
        ):
            review = mcp_server._tool_result("review_branch_diff", {}, transport="stdio")
        self.assertEqual(review["staged_files"], ["lotomaster/script.py"])
        self.assertEqual(review["worktree_excluded_files"], ["lotomaster/script.py"])
        self.assertFalse(review["diff_complete"])
        self.assertIn("captured staged version", review["diff"])
        self.assertNotIn("outside checkout contents", review["diff"])

    def test_review_candidate_inventory_is_independent_of_capped_project_listing(self):
        temporary, root, _ = self._repo()
        self.addCleanup(temporary.cleanup)
        later = root / "lotomaster" / "z_last.py"
        later.write_text("before\n", encoding="utf-8")
        self._git(root, "add", "lotomaster/z_last.py")
        self._git(root, "commit", "-q", "-m", "add later project file")
        later.write_text("after\n", encoding="utf-8")
        with (
            patch.object(mcp_server, "REPO_ROOT", root),
            patch.object(mcp_server, "MAX_PROJECT_FILES", 1),
            patch.dict(os.environ, {"LOTOMASTER_MCP_ENABLE_BRANCH_EDIT": "1"}),
        ):
            review = mcp_server._tool_result("review_branch_diff", {}, transport="stdio")
        self.assertEqual(review["changed_files"], ["lotomaster/z_last.py"])
        self.assertEqual(review["candidate_inventory_excluded"], 0)
        self.assertTrue(review["diff_complete"])
        self.assertIn("after", review["diff"])

    def test_review_marks_candidate_inventory_limit_as_incomplete(self):
        temporary, root, _ = self._repo()
        self.addCleanup(temporary.cleanup)
        later = root / "lotomaster" / "z_last.py"
        later.write_text("before\n", encoding="utf-8")
        self._git(root, "add", "lotomaster/z_last.py")
        self._git(root, "commit", "-q", "-m", "add later project file")
        later.write_text("after\n", encoding="utf-8")
        with (
            patch.object(mcp_server, "REPO_ROOT", root),
            patch.object(mcp_server, "MAX_BRANCH_REVIEW_CANDIDATES", 1),
            patch.dict(os.environ, {"LOTOMASTER_MCP_ENABLE_BRANCH_EDIT": "1"}),
        ):
            review = mcp_server._tool_result("review_branch_diff", {}, transport="stdio")
        self.assertFalse(review["diff_complete"])
        self.assertEqual(review["candidate_inventory_excluded"], 1)

    def test_changed_paths_are_rechecked_after_snapshot_capture(self):
        temporary, root, target = self._repo()
        self.addCleanup(temporary.cleanup)
        target.write_text("staged version\n", encoding="utf-8")
        self._git(root, "add", "lotomaster/script.py")
        target.write_text("working-tree version\n", encoding="utf-8")
        original_git_output = mcp_server._git_output_bytes
        path_queries = []

        def record_path_query(arguments, *, timeout=10):
            if arguments and arguments[0] == "status" and "--porcelain=v1" in arguments:
                path_queries.append(arguments)
            return original_git_output(arguments, timeout=timeout)

        with (
            patch.object(mcp_server, "REPO_ROOT", root),
            patch.object(mcp_server, "_git_output_bytes", side_effect=record_path_query),
            patch.dict(os.environ, {"LOTOMASTER_MCP_ENABLE_BRANCH_EDIT": "1"}),
        ):
            review = mcp_server._tool_result("review_branch_diff", {}, transport="stdio")
        self.assertEqual(len(path_queries), 2)
        self.assertIn("--no-renames", path_queries[0])
        self.assertEqual(path_queries[0][0], "status")
        self.assertEqual(review["changed_files"], ["lotomaster/script.py"])
        self.assertIn("staged version", review["diff"])
        self.assertIn("working-tree version", review["diff"])

    def test_review_marks_a_newly_changed_path_unrendered_after_capture(self):
        temporary, root, target = self._repo()
        self.addCleanup(temporary.cleanup)
        stable = root / "lotomaster" / "stable.py"
        stable.write_text("stable base\n", encoding="utf-8")
        self._git(root, "add", "lotomaster/stable.py")
        self._git(root, "commit", "-q", "-m", "add stable review file")
        target.write_text("initial dirty version\n", encoding="utf-8")
        original_git_output = mcp_server._git_output_bytes
        status_queries = 0

        def change_after_initial_status(arguments, *, timeout=10):
            nonlocal status_queries
            output = original_git_output(arguments, timeout=timeout)
            if arguments and arguments[0] == "status" and "--porcelain=v1" in arguments:
                status_queries += 1
                if status_queries == 1:
                    stable.write_text("late change not captured\n", encoding="utf-8")
            return output

        with (
            patch.object(mcp_server, "REPO_ROOT", root),
            patch.object(mcp_server, "_git_output_bytes", side_effect=change_after_initial_status),
            patch.dict(os.environ, {"LOTOMASTER_MCP_ENABLE_BRANCH_EDIT": "1"}),
        ):
            review = mcp_server._tool_result("review_branch_diff", {}, transport="stdio")
        self.assertEqual(status_queries, 2)
        self.assertEqual(review["changed_files"], ["lotomaster/script.py", "lotomaster/stable.py"])
        self.assertEqual(review["unrendered_files"], ["lotomaster/stable.py"])
        self.assertFalse(review["diff_complete"])
        self.assertFalse(review["diff_withheld"])
        self.assertIn("initial dirty version", review["diff"])
        self.assertNotIn("late change not captured", review["diff"])

    def test_review_disables_rename_detection_and_keeps_both_safe_paths(self):
        temporary, root, _ = self._repo()
        self.addCleanup(temporary.cleanup)
        old_path = root / "lotomaster" / "moved_old.py"
        old_path.write_text("rename contents\n", encoding="utf-8")
        self._git(root, "add", "lotomaster/moved_old.py")
        self._git(root, "commit", "-q", "-m", "add rename fixture")
        new_path = root / "lotomaster" / "moved_new.py"
        self._git(root, "mv", "lotomaster/moved_old.py", "lotomaster/moved_new.py")
        with patch.object(mcp_server, "REPO_ROOT", root), patch.dict(
            os.environ, {"LOTOMASTER_MCP_ENABLE_BRANCH_EDIT": "1"},
        ):
            review = mcp_server._tool_result("review_branch_diff", {}, transport="stdio")
        self.assertEqual(review["changed_files"], ["lotomaster/moved_new.py", "lotomaster/moved_old.py"])
        self.assertIn("moved_new.py", review["diff"])
        self.assertIn("moved_old.py", review["diff"])
        self.assertTrue(new_path.exists())
        self.assertFalse(old_path.exists())

    def test_review_excludes_hidden_and_secret_paths_even_when_deleted(self):
        temporary, root, _ = self._repo()
        self.addCleanup(temporary.cleanup)
        hidden = root / "lotomaster" / ".private.py"
        secret = root / "lotomaster" / "secret_notes.py"
        hidden.write_text("hidden secret material\n", encoding="utf-8")
        secret.write_text("secret file material\n", encoding="utf-8")
        self._git(root, "add", "lotomaster/.private.py", "lotomaster/secret_notes.py")
        self._git(root, "commit", "-q", "-m", "add excluded path fixtures")
        hidden.unlink()
        secret.unlink()
        with patch.object(mcp_server, "REPO_ROOT", root), patch.dict(
            os.environ, {"LOTOMASTER_MCP_ENABLE_BRANCH_EDIT": "1"},
        ):
            review = mcp_server._tool_result("review_branch_diff", {}, transport="stdio")
        self.assertEqual(review["changed_files"], [])
        self.assertNotIn("hidden secret material", review["diff"])
        self.assertNotIn("secret file material", review["diff"])

    def test_review_excludes_deleted_files_under_secret_directories(self):
        temporary, root, _ = self._repo()
        self.addCleanup(temporary.cleanup)
        secret_dir = root / "lotomaster" / "secrets"
        credential_dir = root / "lotomaster" / "credentials"
        secret_dir.mkdir()
        credential_dir.mkdir()
        staged_secret = secret_dir / "staged.py"
        unstaged_secret = credential_dir / "unstaged.py"
        staged_secret.write_text("staged secret contents\n", encoding="utf-8")
        unstaged_secret.write_text("unstaged credential contents\n", encoding="utf-8")
        self._git(root, "add", "lotomaster/secrets/staged.py", "lotomaster/credentials/unstaged.py")
        self._git(root, "commit", "-q", "-m", "add secret directory fixtures")
        staged_secret.unlink()
        self._git(root, "add", "-u", "lotomaster/secrets/staged.py")
        unstaged_secret.unlink()
        with patch.object(mcp_server, "REPO_ROOT", root), patch.dict(
            os.environ, {"LOTOMASTER_MCP_ENABLE_BRANCH_EDIT": "1"},
        ):
            review = mcp_server._tool_result("review_branch_diff", {}, transport="stdio")
        self.assertNotIn("lotomaster/secrets/staged.py", review["changed_files"])
        self.assertNotIn("lotomaster/credentials/unstaged.py", review["changed_files"])
        self.assertNotIn("staged secret contents", review["diff"])
        self.assertNotIn("unstaged credential contents", review["diff"])

    def test_branch_checks_report_staged_and_unstaged_whitespace_independently(self):
        temporary, root, target = self._repo()
        self.addCleanup(temporary.cleanup)
        target.write_text("value = 1  \n", encoding="utf-8")
        self._git(root, "add", "lotomaster/script.py")
        self._git(root, "config", "core.whitespace", "blank-at-eol")
        target.write_text("value = 2  \n", encoding="utf-8")
        calls = []

        def run_check(label, command, env, timeout):
            calls.append((label, command, env, timeout))
            if label.startswith("git_diff_check_"):
                completed = subprocess.run(
                    command, cwd=root, env=env, capture_output=True, text=True, timeout=timeout,
                )
                return {
                    "check": label, "passed": completed.returncode == 0,
                    "output_excerpt": completed.stdout + completed.stderr,
                }
            return {"check": label, "passed": True}

        with (
            patch.object(mcp_server, "REPO_ROOT", root),
            patch.object(mcp_server, "_assert_branch_edit_access", return_value=mcp_server.EDITABLE_BRANCH),
            patch.object(mcp_server, "_run_fixed_check", side_effect=run_check),
            patch.object(mcp_server.shutil, "which", return_value="/usr/bin/node"),
        ):
            result = mcp_server._run_branch_checks("stdio")
        checks = {item["check"]: item for item in result["checks"]}
        labels = [item[0] for item in calls]
        self.assertIn("git_diff_check_staged", labels)
        self.assertIn("git_diff_check_unstaged", labels)
        self.assertFalse(checks["git_diff_check_staged"]["passed"])
        self.assertFalse(checks["git_diff_check_unstaged"]["passed"])
        for label, command, env, _ in calls:
            if label.startswith("git_diff_check_"):
                self.assertIn("core.whitespace=blank-at-eol", command)
                self.assertEqual(env["HOME"], os.path.dirname(env["LOTOMASTER_DB_PATH"]))

    def test_diff_redacts_a_complete_private_key_before_truncation(self):
        temporary, root, target = self._repo()
        self.addCleanup(temporary.cleanup)
        prefix = "diff --git a/lotomaster/script.py b/lotomaster/script.py\n" + ("context " * 14) + ("padding " * 4) + "\n"
        private_key = "-----BEGIN PRIVATE KEY-----\n" + ("SECRETKEYMATERIAL0123456789\n" * 30) + "-----END PRIVATE KEY-----\n"
        synthetic_diff = prefix + private_key + ("tail " * 100)
        target.write_text("staged test version\n", encoding="utf-8")
        self._git(root, "add", "lotomaster/script.py")
        path = "lotomaster/script.py"
        head_source = (f"100644 blob {'1' * 40}\t{path}", private_key.encode("utf-8"))
        index_content = (private_key + "staged update\n").encode("utf-8")
        index_source = (f"100644 {'2' * 40} 0\t{path}", index_content)
        worktree_source = ((1, 2, 0o100644, len(index_content), 3, 4), index_content)
        sources = {path: (head_source, index_source, worktree_source, {})}

        with (
            patch.object(mcp_server, "REPO_ROOT", root),
            patch.object(mcp_server, "MAX_BRANCH_DIFF_BYTES", 256),
            patch.object(mcp_server, "_capture_diff_source_versions", return_value=("a" * 40, sources, [])),
            patch.object(mcp_server, "_render_staged_diff_from_snapshot", return_value=synthetic_diff),
            patch.dict(os.environ, {"LOTOMASTER_MCP_ENABLE_BRANCH_EDIT": "1"}),
        ):
            review = mcp_server._tool_result("review_branch_diff", {}, transport="stdio")
        self.assertFalse(review["diff_complete"])
        self.assertTrue(review["secrets_redacted"])
        self.assertIn("[REDACTED PRIVATE KEY BLOCK]", review["diff"])
        self.assertNotIn("SECRETKEYMATERIAL", review["diff"])
        self.assertNotIn("-----BEGIN PRIVATE KEY-----", review["diff"])

    def test_real_staged_diff_redacts_private_key_using_complete_file_versions(self):
        temporary, root, target = self._repo()
        self.addCleanup(temporary.cleanup)
        body = [f"KEY{i:02d}abcdefghijklmnop" for i in range(12)]
        original = "prefix = True\n-----BEGIN PRIVATE KEY-----\n" + "\n".join(body) + "\n-----END PRIVATE KEY-----\n"
        target.write_text(original, encoding="utf-8")
        self._git(root, "add", "lotomaster/script.py")
        self._git(root, "commit", "-q", "-m", "store PEM fixture")
        changed = body.copy()
        changed[6] = "ALTKEY06abcdefghijklmnop"
        updated = "prefix = True\n-----BEGIN PRIVATE KEY-----\n" + "\n".join(changed) + "\n-----END PRIVATE KEY-----\n"
        target.write_text(updated, encoding="utf-8")
        self._git(root, "add", "lotomaster/script.py")
        with patch.object(mcp_server, "REPO_ROOT", root), patch.dict(
            os.environ, {"LOTOMASTER_MCP_ENABLE_BRANCH_EDIT": "1"},
        ):
            review = mcp_server._tool_result("review_branch_diff", {}, transport="stdio")
        self.assertIn("[REDACTED PRIVATE KEY BLOCK]", review["diff"])
        self.assertNotIn(body[6], review["diff"])
        self.assertNotIn(changed[6], review["diff"])
        self.assertFalse(review["diff_withheld"])

    def test_review_keeps_stable_diffs_when_one_worktree_snapshot_changes(self):
        temporary, root, target = self._repo()
        self.addCleanup(temporary.cleanup)
        stable = root / "lotomaster" / "stable.py"
        stable.write_text("stable base\n", encoding="utf-8")
        self._git(root, "add", "lotomaster/stable.py")
        self._git(root, "commit", "-q", "-m", "add stable review file")
        target.write_text("rendered version\n", encoding="utf-8")
        stable.write_text("stable working-tree version\n", encoding="utf-8")
        original_capture = mcp_server._capture_diff_source_versions
        capture_count = 0

        def mutate_after_first_capture(paths):
            nonlocal capture_count
            captured = original_capture(paths)
            capture_count += 1
            if capture_count == 1:
                target.write_text("raced version\n", encoding="utf-8")
            return captured

        with (
            patch.object(mcp_server, "REPO_ROOT", root),
            patch.object(mcp_server, "_capture_diff_source_versions", side_effect=mutate_after_first_capture),
            patch.dict(os.environ, {"LOTOMASTER_MCP_ENABLE_BRANCH_EDIT": "1"}),
        ):
            review = mcp_server._tool_result("review_branch_diff", {}, transport="stdio")
        self.assertEqual(capture_count, 2)
        self.assertFalse(review["diff_withheld"])
        self.assertFalse(review["diff_complete"])
        self.assertEqual(review["unstable_files"], ["lotomaster/script.py"])
        self.assertIn("stable working-tree version", review["diff"])
        self.assertNotIn("rendered version", review["diff"])
        self.assertNotIn("raced version", review["diff"])

    def test_review_withholds_diff_when_head_changes_during_render(self):
        temporary, root, target = self._repo()
        self.addCleanup(temporary.cleanup)
        target.write_text("unstaged change\n", encoding="utf-8")
        head = self._git(root, "rev-parse", "HEAD").stdout.strip()
        original_capture = mcp_server._capture_diff_source_versions
        capture_count = 0

        def change_reported_head(paths):
            nonlocal capture_count
            captured = original_capture(paths)
            capture_count += 1
            if capture_count == 2:
                return "0" * 40, captured[1], captured[2]
            return captured

        with (
            patch.object(mcp_server, "REPO_ROOT", root),
            patch.object(mcp_server, "_capture_diff_source_versions", side_effect=change_reported_head),
            patch.dict(os.environ, {"LOTOMASTER_MCP_ENABLE_BRANCH_EDIT": "1"}),
        ):
            review = mcp_server._tool_result("review_branch_diff", {}, transport="stdio")
        self.assertEqual(capture_count, 2)
        self.assertNotEqual(head, "0" * 40)
        self.assertTrue(review["diff_withheld"])
        self.assertFalse(review["diff_complete"])
        self.assertEqual(review["diff"], "")

    def test_fixed_check_bounds_output_redacts_retained_text_and_keeps_timeout(self):
        secret = "-----BEGIN PRIVATE KEY-----\nSECRETKEYMATERIAL0123456789\n-----END PRIVATE KEY-----"
        retained = mcp_server._run_fixed_check(
            "redaction", [sys.executable, "-c", "import sys;sys.stdout.write(sys.argv[1])", secret],
            os.environ.copy(), 5,
        )
        self.assertTrue(retained["passed"])
        self.assertNotIn("SECRETKEYMATERIAL", retained["output_excerpt"])
        self.assertIn("[REDACTED PRIVATE KEY BLOCK]", retained["output_excerpt"])
        with patch.object(mcp_server, "MAX_CHECK_CAPTURE_BYTES", 128):
            overflow = mcp_server._run_fixed_check(
                "overflow", [sys.executable, "-c", "print('S' * 10000)"], os.environ.copy(), 5,
            )
        self.assertFalse(overflow["passed"])
        self.assertTrue(overflow["output_limit_exceeded"])
        self.assertNotIn("S" * 80, overflow["output_excerpt"])
        timed_out = mcp_server._run_fixed_check(
            "timeout", [sys.executable, "-c", "import time;time.sleep(10)"], os.environ.copy(), 0.01,
        )
        self.assertTrue(timed_out["timed_out"])

    @unittest.skipUnless(os.name == "posix", "encerramento de grupo de processos requer POSIX")
    def test_fixed_check_timeout_kills_ready_descendants_holding_pipes(self):
        with tempfile.TemporaryDirectory() as directory:
            ready = Path(directory) / "descendant-ready.txt"
            marker = Path(directory) / "descendant-survived.txt"
            child_script = (
                "import pathlib,sys,time;pathlib.Path(sys.argv[1]).write_text('ready');"
                "time.sleep(4);pathlib.Path(sys.argv[2]).write_text('alive')"
            )
            parent_script = (
                "import pathlib,subprocess,sys,time\n"
                "subprocess.Popen([sys.executable,'-c',sys.argv[1],sys.argv[2],sys.argv[3]])\n"
                "deadline=time.monotonic()+2\n"
                "while not pathlib.Path(sys.argv[2]).exists() and time.monotonic()<deadline:\n"
                "    time.sleep(.01)\n"
                "if not pathlib.Path(sys.argv[2]).exists():\n"
                "    raise SystemExit(3)\n"
                "time.sleep(10)"
            )
            result = mcp_server._run_fixed_check(
                "descendant-timeout", [sys.executable, "-c", parent_script, child_script, str(ready), str(marker)],
                os.environ.copy(), 3,
            )
            self.assertTrue(result["timed_out"])
            self.assertTrue(ready.exists(), "the child must signal readiness before the timeout")
            threading.Event().wait(1.2)
            self.assertFalse(marker.exists())

    @unittest.skipUnless(os.name == "posix", "encerramento de grupo de processos requer POSIX")
    def test_fixed_check_marks_forced_cleanup_incomplete_when_leader_exits_zero(self):
        with tempfile.TemporaryDirectory() as directory:
            ready = Path(directory) / "descendant-ready.txt"
            marker = Path(directory) / "descendant-survived.txt"
            child_script = (
                "import pathlib,sys,time;pathlib.Path(sys.argv[1]).write_text('ready');"
                "time.sleep(5);pathlib.Path(sys.argv[2]).write_text('alive')"
            )
            parent_script = (
                "import pathlib,subprocess,sys,time\n"
                "subprocess.Popen([sys.executable,'-c',sys.argv[1],sys.argv[2],sys.argv[3]])\n"
                "deadline=time.monotonic()+2\n"
                "while not pathlib.Path(sys.argv[2]).exists() and time.monotonic()<deadline:\n"
                "    time.sleep(.01)\n"
                "if not pathlib.Path(sys.argv[2]).exists():\n"
                "    raise SystemExit(3)\n"
                "raise SystemExit(0)"
            )
            result = mcp_server._run_fixed_check(
                "descendant-incomplete",
                [sys.executable, "-c", parent_script, child_script, str(ready), str(marker)],
                os.environ.copy(), 5,
            )
            self.assertTrue(ready.exists(), "the child must signal readiness before the leader exits")
            self.assertFalse(result["passed"])
            self.assertFalse(result.get("timed_out", False))
            self.assertTrue(result["incomplete"])
            threading.Event().wait(5.2)
            self.assertFalse(marker.exists())

    def test_fingerprint_covers_repository_wide_and_staged_content(self):
        temporary, root, target = self._repo()
        self.addCleanup(temporary.cleanup)
        outside = root / "tracked.py"
        outside.write_text("original\n", encoding="utf-8")
        self._git(root, "add", "tracked.py")
        self._git(root, "commit", "-q", "-m", "add outside tracked file")
        with patch.object(mcp_server, "REPO_ROOT", root):
            clean = mcp_server._working_tree_fingerprint()
            outside.write_text("changed outside lotomaster\n", encoding="utf-8")
            outside_changed = mcp_server._working_tree_fingerprint()
            self.assertNotEqual(clean, outside_changed)
            outside.write_text("original\n", encoding="utf-8")

            untracked = root / "outside_untracked.py"
            untracked.write_text("first untracked content\n", encoding="utf-8")
            untracked_first = mcp_server._working_tree_fingerprint()
            untracked.write_text("second untracked content\n", encoding="utf-8")
            untracked_second = mcp_server._working_tree_fingerprint()
            self.assertNotEqual(untracked_first, untracked_second)
            untracked.unlink()

            before_head_change = mcp_server._working_tree_fingerprint()
            self._git(root, "commit", "--allow-empty", "-q", "-m", "advance HEAD without tree changes")
            after_head_change = mcp_server._working_tree_fingerprint()
            self.assertNotEqual(before_head_change, after_head_change)

            target.write_text("first staged content\n", encoding="utf-8")
            self._git(root, "add", "lotomaster/script.py")
            target.write_text("before\n", encoding="utf-8")
            staged_first = mcp_server._working_tree_fingerprint()
            target.write_text("second staged content\n", encoding="utf-8")
            self._git(root, "add", "lotomaster/script.py")
            target.write_text("before\n", encoding="utf-8")
            staged_second = mcp_server._working_tree_fingerprint()
        self.assertNotEqual(staged_first, staged_second)

    @unittest.skipUnless(os.name == "posix", "teste de grupo de processos requer POSIX")
    def test_git_fingerprint_rejects_forced_process_group_cleanup_after_zero_exit(self):
        with tempfile.TemporaryDirectory(prefix="fake git fixture ") as directory:
            root = Path(directory)
            fake_bin = root / "bin"
            fake_bin.mkdir()
            marker = root / "child-survived.txt"
            fake_git = fake_bin / "git"
            child_script = (
                "import pathlib,sys,time;time.sleep(2);"
                "pathlib.Path(sys.argv[1]).write_text('alive')"
            )
            fake_git_program = (
                "import subprocess,sys\n"
                f"subprocess.Popen([sys.executable,'-c',{child_script!r},{str(marker)!r}])\n"
                "sys.stdout.buffer.write(b'partial fingerprint')\n"
                "sys.stdout.flush()\n"
            )
            fake_git.write_text(
                "#!/bin/sh\n"
                f"exec {shlex.quote(sys.executable)} -c {shlex.quote(fake_git_program)} \"$@\"\n",
                encoding="utf-8",
            )
            fake_git.chmod(0o755)
            with (
                patch.object(mcp_server, "REPO_ROOT", root),
                patch.dict(os.environ, {"PATH": str(fake_bin) + os.pathsep + os.environ.get("PATH", "")}),
            ):
                with self.assertRaisesRegex(ValueError, "interrompida"):
                    mcp_server._git_stream_fingerprint(["diff"], max_bytes=1024, timeout=5)
            threading.Event().wait(2.2)
            self.assertFalse(marker.exists())

    def test_fallback_snapshot_reads_at_most_limit_plus_one(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            target = root / "file.py"
            target.write_bytes(b"12345678")
            with patch.object(mcp_server, "REPO_ROOT", root), patch.object(mcp_server, "MAX_PROJECT_FILE_BYTES", 8):
                _, snapshot = mcp_server._safe_worktree_snapshot_fallback(target)
            self.assertEqual(snapshot, b"12345678")

            target.write_bytes(b"12345678")
            original_read = mcp_server._read_fd_limited
            actual_os_read = os.read
            read_sizes = []

            def track_os_read(file_fd, amount):
                content = actual_os_read(file_fd, amount)
                read_sizes.append(len(content))
                return content

            def grow_then_read(file_fd, limit):
                with target.open("ab") as writer:
                    writer.write(b"x" * 100_000)
                return original_read(file_fd, limit)

            with (
                patch.object(mcp_server, "REPO_ROOT", root),
                patch.object(mcp_server, "MAX_PROJECT_FILE_BYTES", 8),
                patch.object(mcp_server.os, "read", side_effect=track_os_read),
                patch.object(mcp_server, "_read_fd_limited", side_effect=grow_then_read),
            ):
                with self.assertRaisesRegex(ValueError, "mudou durante a revisão"):
                    mcp_server._safe_worktree_snapshot_fallback(target)
            self.assertLessEqual(sum(read_sizes), 9)
            self.assertEqual(sum(read_sizes), 9)

    def test_fallback_snapshot_withholds_on_initial_stat_error_but_keeps_missing_file(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            candidate = root / "candidate.py"
            with patch.object(mcp_server, "REPO_ROOT", root), patch.object(Path, "stat", side_effect=PermissionError("blocked")):
                with self.assertRaisesRegex(ValueError, "Arquivo de trabalho inacessível"):
                    mcp_server._safe_worktree_snapshot_fallback(candidate)
            with patch.object(mcp_server, "REPO_ROOT", root):
                self.assertIsNone(mcp_server._safe_worktree_snapshot_fallback(candidate))

    def test_review_withholds_diff_for_unverified_git_worktree_encoding(self):
        temporary, root, target = self._repo()
        self.addCleanup(temporary.cleanup)
        body = [f"SECRETKEY{i:02d}abcdefghijklmnop" for i in range(12)]
        original = "-----BEGIN PRIVATE KEY-----\n" + "\n".join(body) + "\n-----END PRIVATE KEY-----\n"
        target.write_text(original, encoding="utf-8")
        self._git(root, "add", "lotomaster/script.py")
        self._git(root, "commit", "-q", "-m", "store UTF-8 PEM fixture")

        attributes_file = root / ".gitattributes"
        attributes_file.write_text("lotomaster/*.py working-tree-encoding=UTF-16LE\n", encoding="utf-8")
        self._git(root, "add", ".gitattributes")
        self._git(root, "commit", "-q", "-m", "configure working-tree encoding")
        target.unlink()
        self._git(root, "checkout", "--", "lotomaster/script.py")
        changed = body.copy()
        changed[6] = "ALTERNATEKEY06abcdefghijklmnop"
        updated = "-----BEGIN PRIVATE KEY-----\n" + "\n".join(changed) + "\n-----END PRIVATE KEY-----\n"
        target.write_bytes(updated.encode("utf-16le"))
        git_diff = self._git(root, "diff", "--", "lotomaster/script.py").stdout
        self.assertIn(changed[6], git_diff)

        with patch.object(mcp_server, "REPO_ROOT", root), patch.dict(
            os.environ, {"LOTOMASTER_MCP_ENABLE_BRANCH_EDIT": "1"},
        ):
            self.assertEqual(
                mcp_server._git_path_attributes("lotomaster/script.py")["working-tree-encoding"],
                "UTF-16LE",
            )
            review = mcp_server._tool_result("review_branch_diff", {}, transport="stdio")
        self.assertFalse(review["diff_withheld"])
        self.assertFalse(review["diff_complete"])
        self.assertEqual(review["attribute_excluded_candidates"], ["lotomaster/script.py"])
        self.assertEqual(review["diff"], "")
        self.assertNotIn(changed[6], review["diff"])

    def test_review_marks_text_attribute_mismatch_incomplete_without_losing_other_diffs(self):
        temporary, root, target = self._repo()
        self.addCleanup(temporary.cleanup)
        safe = root / "lotomaster" / "safe.py"
        safe.write_text("safe before\n", encoding="utf-8")
        attributes = root / ".gitattributes"
        attributes.write_text("lotomaster/script.py text\n", encoding="utf-8")
        self._git(root, "add", ".gitattributes", "lotomaster/script.py", "lotomaster/safe.py")
        self._git(root, "commit", "-q", "-m", "add text attribute fixture")
        attributes.write_text("lotomaster/script.py -text\n", encoding="utf-8")
        self._git(root, "add", ".gitattributes")
        target.write_bytes(b"new line with CRLF\r\n")
        safe.write_text("safe changed\n", encoding="utf-8")
        actual_diff = subprocess.run(
            ["git", "-C", str(root), "diff", "--", "lotomaster/script.py"],
            check=True, capture_output=True, timeout=10,
        ).stdout
        self.assertIn(b"+new line with CRLF\r\n", actual_diff)

        with patch.object(mcp_server, "REPO_ROOT", root), patch.dict(
            os.environ, {"LOTOMASTER_MCP_ENABLE_BRANCH_EDIT": "1"},
        ):
            review = mcp_server._tool_result("review_branch_diff", {}, transport="stdio")
        self.assertFalse(review["diff_withheld"])
        self.assertFalse(review["diff_complete"])
        self.assertEqual(review["attribute_excluded_candidates"], ["lotomaster/script.py"])
        self.assertIn("safe changed", review["diff"])
        self.assertNotIn("new line with CRLF", review["diff"])

    def test_text_attribute_mismatch_keeps_staged_diff_but_omits_unstaged_side(self):
        temporary, root, target = self._repo()
        self.addCleanup(temporary.cleanup)
        attributes = root / ".gitattributes"
        attributes.write_text("lotomaster/script.py text\n", encoding="utf-8")
        self._git(root, "add", ".gitattributes")
        self._git(root, "commit", "-q", "-m", "configure text normalization")
        target.write_text("captured staged text\n", encoding="utf-8")
        self._git(root, "add", "lotomaster/script.py")
        attributes.write_text("lotomaster/script.py -text\n", encoding="utf-8")
        self._git(root, "add", ".gitattributes")
        target.write_bytes(b"unstaged CRLF marker\r\n")

        with patch.object(mcp_server, "REPO_ROOT", root), patch.dict(
            os.environ, {"LOTOMASTER_MCP_ENABLE_BRANCH_EDIT": "1"},
        ):
            review = mcp_server._tool_result("review_branch_diff", {}, transport="stdio")
        self.assertFalse(review["diff_withheld"])
        self.assertFalse(review["diff_complete"])
        self.assertIn("lotomaster/script.py", review["staged_files"])
        self.assertIn("lotomaster/script.py", review["attribute_excluded_candidates"])
        self.assertIn("captured staged text", review["diff"])
        self.assertNotIn("unstaged CRLF marker", review["diff"])

    def test_ident_attribute_mismatch_excludes_the_changed_path(self):
        temporary, root, target = self._repo()
        self.addCleanup(temporary.cleanup)
        attributes = root / ".gitattributes"
        attributes.write_text("lotomaster/script.py ident\n", encoding="utf-8")
        self._git(root, "add", ".gitattributes")
        self._git(root, "commit", "-q", "-m", "configure ident attribute")
        attributes.write_text("lotomaster/script.py -ident\n", encoding="utf-8")
        target.write_text("changed under different ident rules\n", encoding="utf-8")

        original_run = subprocess.run
        git_calls = []

        def record_run(command, *args, **kwargs):
            git_calls.append((tuple(command), kwargs.get("env", {}).copy()))
            return original_run(command, *args, **kwargs)

        with (
            patch.object(mcp_server, "REPO_ROOT", root),
            patch.object(mcp_server.subprocess, "run", side_effect=record_run),
            patch.dict(os.environ, {"LOTOMASTER_MCP_ENABLE_BRANCH_EDIT": "1"}),
        ):
            head_attributes = mcp_server._git_paths_attributes(["lotomaster/script.py"], source="HEAD")
            current_attributes = mcp_server._git_path_attributes("lotomaster/script.py")
            review = mcp_server._tool_result("review_branch_diff", {}, transport="stdio")
        cached_queries = [call for call in git_calls if "check-attr" in call[0] and "--cached" in call[0]]
        self.assertEqual(head_attributes["lotomaster/script.py"]["ident"], "set")
        self.assertEqual(current_attributes["ident"], "unset")
        self.assertTrue(cached_queries)
        self.assertTrue(all("GIT_INDEX_FILE" in environment for _, environment in cached_queries))
        self.assertFalse(any("--source=HEAD" in command for command, _ in git_calls))
        self.assertFalse(review["diff_complete"])
        self.assertEqual(review["attribute_excluded_candidates"], ["lotomaster/script.py"])
        self.assertEqual(review["changed_files"], ["lotomaster/script.py"])
        self.assertNotIn("changed under different ident rules", review["diff"])

    def test_staged_only_ident_mismatch_keeps_the_staged_patch_complete(self):
        temporary, root, target = self._repo()
        self.addCleanup(temporary.cleanup)
        attributes = root / ".gitattributes"
        attributes.write_text("lotomaster/script.py ident\n", encoding="utf-8")
        self._git(root, "add", ".gitattributes")
        self._git(root, "commit", "-q", "-m", "configure ident attribute")
        target.write_text("staged-only ident change\n", encoding="utf-8")
        self._git(root, "add", "lotomaster/script.py")
        attributes.write_text("lotomaster/script.py -ident\n", encoding="utf-8")
        status = self._git(root, "status", "--porcelain=v1", "--untracked-files=no", "--", "lotomaster/script.py").stdout
        self.assertEqual(status[:2], "M ")

        with patch.object(mcp_server, "REPO_ROOT", root), patch.dict(
            os.environ, {"LOTOMASTER_MCP_ENABLE_BRANCH_EDIT": "1"},
        ):
            review = mcp_server._tool_result("review_branch_diff", {}, transport="stdio")
        self.assertEqual(review["staged_files"], ["lotomaster/script.py"])
        self.assertTrue(review["diff_complete"])
        self.assertNotIn("lotomaster/script.py", review["attribute_excluded_candidates"])
        self.assertIn("staged-only ident change", review["diff"])
        self.assertNotIn("Unstaged changes:\n", review["diff"])

    def test_git_fixture_ignores_git_environment_overrides(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with patch.dict(os.environ, {
                "GIT_DIR": "/definitely/not/a/git/repository", "GIT_WORK_TREE": "/tmp",
                "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "commit.gpgsign",
                "GIT_CONFIG_VALUE_0": "true",
            }):
                self._git(root, "init", "-q")
                probe = self._git(root, "rev-parse", "--show-toplevel")
            self.assertEqual(Path(probe.stdout.strip()), root)

    def test_review_skips_clean_filter_without_running_it_and_keeps_unfiltered_diff(self):
        temporary, root, target = self._repo()
        self.addCleanup(temporary.cleanup)
        safe = root / "lotomaster" / "safe.py"
        safe.write_text("safe before\n", encoding="utf-8")
        self._git(root, "add", "lotomaster/safe.py")
        self._git(root, "commit", "-q", "-m", "add unfiltered fixture")
        attributes_file = root / ".gitattributes"
        attributes_file.write_text("lotomaster/script.py filter=unset\n", encoding="utf-8")
        self._git(root, "add", ".gitattributes")
        self._git(root, "commit", "-q", "-m", "configure ambiguous clean filter")
        marker = root / "clean-filter-ran.txt"
        clean_filter = root / "clean filter.sh"
        clean_filter.write_text(
            "#!/bin/sh\n"
            f"printf 'ran\\n' >> {shlex.quote(str(marker))}\n"
            "cat\n",
            encoding="utf-8",
        )
        clean_filter.chmod(0o755)
        self._git(root, "config", "filter.unset.clean", shlex.quote(str(clean_filter)))
        target.write_text("filtered changed content\n", encoding="utf-8")
        safe.write_text("safe changed content\n", encoding="utf-8")

        with patch.object(mcp_server, "REPO_ROOT", root), patch.dict(
            os.environ, {"LOTOMASTER_MCP_ENABLE_BRANCH_EDIT": "1"},
        ):
            self.assertEqual(mcp_server._git_path_attributes("lotomaster/script.py")["filter"], "unset")
            review = mcp_server._tool_result("review_branch_diff", {}, transport="stdio")
        self.assertFalse(marker.exists(), "path discovery must not invoke the configured clean filter")
        self.assertFalse(review["diff_withheld"])
        self.assertFalse(review["diff_complete"])
        self.assertEqual(review["changed_files"], ["lotomaster/safe.py"])
        self.assertEqual(review["attribute_excluded_candidates"], ["lotomaster/script.py"])
        self.assertIn("safe changed content", review["diff"])
        self.assertNotIn("filtered changed content", review["diff"])

    def test_fingerprint_rejects_git_diff_larger_than_capture_limit(self):
        temporary, root, target = self._repo()
        self.addCleanup(temporary.cleanup)
        target.write_text("value = '" + ("x" * 500) + "'\n", encoding="utf-8")
        with (
            patch.object(mcp_server, "REPO_ROOT", root),
            patch.object(mcp_server, "MAX_FINGERPRINT_DIFF_BYTES", 128),
        ):
            with self.assertRaisesRegex(ValueError, "excede o limite do fingerprint"):
                mcp_server._working_tree_fingerprint()

    def test_untracked_fingerprint_consumes_aggregate_budget_by_actual_reads(self):
        temporary, root, _ = self._repo()
        self.addCleanup(temporary.cleanup)
        (root / "a.py").write_text("123456", encoding="utf-8")
        (root / "b.py").write_text("abcdef", encoding="utf-8")
        with (
            patch.object(mcp_server, "REPO_ROOT", root),
            patch.object(mcp_server, "MAX_UNTRACKED_FINGERPRINT_BYTES", 10),
        ):
            with self.assertRaisesRegex(ValueError, "fora dos limites de verificação segura"):
                mcp_server._working_tree_fingerprint()

    def test_check_runner_reports_tracked_changes_outside_lotomaster(self):
        temporary, root, _ = self._repo()
        self.addCleanup(temporary.cleanup)
        outside = root / "tracked.py"
        outside.write_text("before\n", encoding="utf-8")
        self._git(root, "add", "tracked.py")
        self._git(root, "commit", "-q", "-m", "add outside tracked file")
        changed = []

        def fake_check(label, command, env, timeout):
            if not changed:
                outside.write_text("modified by check\n", encoding="utf-8")
                changed.append(True)
            return {"check": label, "passed": True}

        with (
            patch.object(mcp_server, "REPO_ROOT", root),
            patch.object(mcp_server, "_assert_branch_edit_access", return_value=mcp_server.EDITABLE_BRANCH),
            patch.object(mcp_server, "_run_fixed_check", side_effect=fake_check),
            patch.object(mcp_server.shutil, "which", return_value="/usr/bin/node"),
        ):
            result = mcp_server._run_branch_checks("stdio")
        self.assertFalse(result["working_tree_unchanged"])
        self.assertFalse(result["all_passed"])

    def test_stale_hash_wrong_branch_and_unsafe_paths_do_not_write(self):
        temporary, root, target = self._repo()
        self.addCleanup(temporary.cleanup)
        with patch.object(mcp_server, "REPO_ROOT", root), patch.dict(os.environ, {"LOTOMASTER_MCP_ENABLE_BRANCH_EDIT": "1"}):
            with self.assertRaisesRegex(ValueError, "SHA-256 divergente"):
                mcp_server._tool_result("edit_branch_file", {
                    "path": "lotomaster/script.py", "expected_sha256": "0" * 64, "content": "bad\n",
                }, transport="stdio")
            with self.assertRaisesRegex(ValueError, "canônico"):
                mcp_server._tool_result("edit_branch_file", {
                    "path": "lotomaster/../outside.md", "expected_sha256": hashlib.sha256(target.read_bytes()).hexdigest(), "content": "bad\n",
                }, transport="stdio")
            with self.assertRaisesRegex(ValueError, "estudos congelados"):
                mcp_server._tool_result("edit_branch_file", {
                    "path": "lotomaster/AVALIACAO_LOTOMASTER.md", "expected_sha256": "0" * 64, "content": "bad\n",
                }, transport="stdio")
            with self.assertRaisesRegex(ValueError, "estudos congelados"):
                mcp_server._tool_result("edit_branch_file", {
                    "path": "lotomaster/studies/frozen_runner.py", "expected_sha256": "0" * 64, "content": "bad\n",
                }, transport="stdio")
            self.assertFalse(mcp_server._is_editable_branch_path("lotomaster/studies/frozen_runner.py"))
            outside = root / "outside.md"
            outside.write_text("outside\n", encoding="utf-8")
            (root / "lotomaster" / "link.py").symlink_to(outside)
            with self.assertRaisesRegex(ValueError, "Arquivo inexistente"):
                mcp_server._tool_result("edit_branch_file", {
                    "path": "lotomaster/link.py", "expected_sha256": hashlib.sha256(outside.read_bytes()).hexdigest(), "content": "bad\n",
                }, transport="stdio")
            outside_directory = root / "outside-directory"
            outside_directory.mkdir()
            outside_target = outside_directory / "target.py"
            outside_target.write_text("outside\n", encoding="utf-8")
            (root / "lotomaster" / "linked-directory").symlink_to(outside_directory, target_is_directory=True)
            with self.assertRaisesRegex(ValueError, "Arquivo inexistente"):
                mcp_server._tool_result("edit_branch_file", {
                    "path": "lotomaster/linked-directory/target.py",
                    "expected_sha256": hashlib.sha256(outside_target.read_bytes()).hexdigest(),
                    "content": "bad\n",
                }, transport="stdio")
            hardlink = root / "lotomaster" / "hardlink.py"
            os.link(target, hardlink)
            with self.assertRaisesRegex(ValueError, "hard links"):
                mcp_server._tool_result("edit_branch_file", {
                    "path": "lotomaster/hardlink.py", "expected_sha256": hashlib.sha256(target.read_bytes()).hexdigest(), "content": "bad\n",
                }, transport="stdio")
            self._git(root, "switch", "-c", "main")
            wrong_branch_tools = mcp_server._dispatch(
                {"jsonrpc": "2.0", "id": 4, "method": "tools/list"}, transport="stdio",
            )
            wrong_branch_names = {item["name"] for item in wrong_branch_tools["result"]["tools"]}
            self.assertNotIn("edit_branch_file", wrong_branch_names)
            wrong_branch_init = mcp_server._dispatch(
                {"jsonrpc": "2.0", "id": 6, "method": "initialize", "params": {}}, transport="stdio",
            )
            self.assertNotIn("Modo opcional de edição local ativo", wrong_branch_init["result"]["instructions"])
            with self.assertRaisesRegex(ValueError, "somente na branch"):
                mcp_server._tool_result("edit_branch_file", {
                    "path": "lotomaster/script.py", "expected_sha256": hashlib.sha256(target.read_bytes()).hexdigest(), "content": "bad\n",
                }, transport="stdio")
        self.assertEqual(target.read_text(encoding="utf-8"), "before\n")

    def test_fixed_check_redirects_stdin_to_devnull(self):
        real_popen = subprocess.Popen
        seen = {}
        def capture_popen(*args, **kwargs):
            seen.update(kwargs)
            return real_popen(*args, **kwargs)
        result = None
        with patch.object(mcp_server.subprocess, "Popen", side_effect=capture_popen):
            result = mcp_server._run_fixed_check(
                "stdin-check", [sys.executable, "-c", "pass"], os.environ.copy(), 5,
            )
        self.assertTrue(result["passed"])
        self.assertIs(seen["stdin"], subprocess.DEVNULL)
        self.assertIs(seen["stdout"], subprocess.PIPE)
        self.assertIs(seen["stderr"], subprocess.PIPE)

    def test_check_runner_uses_fixed_commands_and_sanitized_temporary_environment(self):
        calls = []

        def fake_check(label, command, env, timeout):
            calls.append((label, command, env, timeout))
            return {"check": label, "passed": True}

        with (
            patch.object(mcp_server, "_assert_branch_edit_access", return_value=mcp_server.EDITABLE_BRANCH),
            patch.object(mcp_server, "_working_tree_fingerprint", side_effect=["same", "same"]),
            patch.object(mcp_server, "_project_file_index", return_value=[]),
            patch.object(mcp_server, "_run_fixed_check", side_effect=fake_check),
            patch.object(mcp_server.shutil, "which", return_value="/usr/bin/node"),
            patch.dict(os.environ, {
                "OPENAI_API_KEY": "do-not-pass",
                "LOTOMASTER_MCP_ENABLE_UNITTEST_EXECUTION": "1",
            }),
        ):
            result = mcp_server._run_branch_checks("stdio")
        self.assertTrue(result["all_passed"])
        labels = [item[0] for item in calls]
        self.assertEqual(labels, [
            "unittest_lotomaster", "node_check:lotomaster/static/app.js",
            "node_check:lotomaster/static/caixa-fallback.js",
            "git_diff_check_staged", "git_diff_check_unstaged",
        ])
        for _, command, env, _ in calls:
            self.assertNotIn("do-not-pass", env.values())
            self.assertNotIn("OPENAI_API_KEY", env)
        self.assertIn("lotomaster/tests", calls[0][1])
        self.assertEqual(calls[1][1][1:3], ["--check", "lotomaster/static/app.js"])
        self.assertIn("--cached", calls[-2][1])
        self.assertNotIn("--cached", calls[-1][1])
        for _, command, _, _ in calls[-2:]:
            self.assertIn("core.whitespace=blank-at-eol", command)


if __name__ == "__main__":
    unittest.main()
