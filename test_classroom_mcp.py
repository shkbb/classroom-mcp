import asyncio
import contextlib
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from mcp import Client, StdioServerParameters

import classroom_mcp as server_module


COURSES = [{"id": "100", "name": "Бази даних", "courseState": "ACTIVE"},
           {"id": "200", "name": "Java", "courseState": "ACTIVE"}]
WORKS = [{"id": "1", "title": "ПР 1", "workType": "ASSIGNMENT", "dueDate": {"year": 2026, "month": 12, "day": 7},
          "dueTime": {"hours": 21, "minutes": 59}, "alternateLink": "https://classroom.google.com/c/x/a/1"},
         {"id": "2", "title": "ПР 2", "workType": "ASSIGNMENT"},
         {"id": "3", "title": "Курсова робота", "workType": "ASSIGNMENT"}]
SUBMISSIONS = [{"courseWorkId": "1", "state": "TURNED_IN"},
               {"courseWorkId": "2", "state": "CREATED"},
               {"courseWorkId": "3", "state": "RETURNED", "assignedGrade": 38}]


def fake_pages(session, url, key, **filters):
    if url.endswith("/courses"):
        return iter(COURSES)
    if key == "topic":
        return iter([])
    if key == "studentSubmissions":
        return iter(SUBMISSIONS if "/courseWork/-/" in url else SUBMISSIONS[:1])
    if key == "courseWork":
        return iter(WORKS)
    return iter([])


@contextlib.contextmanager
def fake_session():
    yield object()


def call(name, arguments):
    async def run():
        async with Client(server_module.server) as client:
            return await client.call_tool(name, arguments)
    return asyncio.run(run())


def payload(result):
    if result.structured_content is not None:
        content = result.structured_content
        return content.get("result", content)
    return json.loads(result.content[0].text)


class ToolTests(unittest.TestCase):
    def setUp(self):
        self.patches = [patch.object(server_module, "api_session", fake_session),
                        patch.object(server_module.exporter, "pages", side_effect=fake_pages)]
        for item in self.patches:
            item.start()

    def tearDown(self):
        for item in self.patches:
            item.stop()

    def test_tools_are_listed(self):
        async def run():
            async with Client(server_module.server) as client:
                return await client.list_tools()
        names = {tool.name for tool in asyncio.run(run()).tools}
        self.assertTrue({"list_courses", "list_assignments", "get_assignment", "list_announcements",
                         "list_course_materials", "export_course", "submit_assignment",
                         "submission_status", "check_browser_login", "open_browser_login"} <= names)

    def test_pending_filter_and_due_date(self):
        result = payload(call("list_assignments", {"course": "бази", "status": "pending"}))
        self.assertEqual([item["title"] for item in result["assignments"]], ["ПР 2"])
        everything = payload(call("list_assignments", {"course": "100"}))["assignments"]
        self.assertEqual(everything[0]["due"], "2026-12-07T21:59Z")
        graded = payload(call("list_assignments", {"course": "100", "status": "graded"}))["assignments"]
        self.assertEqual(graded[0]["submission"]["assignedGrade"], 38)

    def test_ambiguous_title_is_an_error(self):
        result = call("get_assignment", {"course": "100", "assignment": "ПР"})
        self.assertTrue(result.is_error)
        self.assertIn("кілька", result.content[0].text)

    def test_submit_requires_absolute_existing_files(self):
        result = call("submit_assignment", {"course": "100", "assignment": "ПР 2", "files": ["report.docx"],
                                            "account": "student@example.com"})
        self.assertTrue(result.is_error)
        self.assertIn("абсолютний", result.content[0].text)

    def test_submit_without_confirm_only_checks(self):
        with tempfile.TemporaryDirectory() as root:
            report = Path(root) / "report.docx"
            report.write_bytes(b"report")
            plan = {"items": [{"course": "Бази даних", "title": "ПР 2", "stateAtPreparation": "CREATED",
                               "files": [{"name": "report.docx"}]}]}
            with patch.object(server_module.submitter, "state_directory", return_value=Path(root)), \
                    patch.object(server_module.submitter, "prepare_plan", return_value=plan) as prepare, \
                    patch.object(server_module.submitter, "start_job", return_value={"id": "a" * 32}) as start:
                result = payload(call("submit_assignment", {"course": "100", "assignment": "ПР 2",
                                                            "files": [str(report)], "account": "student@example.com"}))
            manifest = json.loads(Path(prepare.call_args.args[0]).read_text(encoding="utf-8"))
        self.assertEqual(result["action"], "CHECK_ONLY")
        self.assertTrue(start.call_args.args[0].check_only)
        self.assertEqual(manifest["courses"][0]["assignments"][0]["title"], "ПР 2")
        self.assertEqual(manifest["courses"][0]["assignments"][0]["files"], [str(report.resolve())])

    def test_missing_sign_in_explains_the_command(self):
        @contextlib.contextmanager
        def signed_out():
            raise server_module.exporter.AuthenticationRequired("no token")
            yield
        with patch.object(server_module, "api_session", signed_out):
            result = call("list_courses", {})
        self.assertTrue(result.is_error)
        self.assertIn("classroom_export.py list", result.content[0].text)


class StdioTests(unittest.TestCase):
    def test_server_starts_over_stdio(self):
        async def run():
            parameters = StdioServerParameters(command=sys.executable, args=[str(Path(server_module.__file__))])
            async with Client(parameters) as client:
                return await client.list_tools()
        self.assertGreaterEqual(len(asyncio.run(run()).tools), 10)


if __name__ == "__main__":
    unittest.main(verbosity=2)
