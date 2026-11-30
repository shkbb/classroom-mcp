import asyncio
import contextlib
import json
import subprocess
import sys
import tempfile
import threading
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
                         "submission_status", "check_browser_login", "open_browser_login",
                         "submit_batch", "recent_submissions", "save_course_snapshot"} <= names)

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

    def test_links_are_checked_before_any_plan(self):
        for arguments, message in (({"links": ["http://youtu.be/dQw4w9WgXcQ"]}, "https://"),
                                   ({"links": ["https://youtu.be/dQw4w9WgXcQ"], "mode": "mark_done"}, "mark_done"),
                                   ({"links": ["https://youtu.be/dQw4w9WgXcQ"], "mode": "replace_files"}, "replace_files"),
                                   ({}, "посилання")):
            result = call("submit_assignment", {"course": "100", "assignment": "ПР 2",
                                                "account": "student@example.com", **arguments})
            self.assertTrue(result.is_error, arguments)
            self.assertIn(message, result.content[0].text)

    def test_submit_without_confirm_only_checks(self):
        with tempfile.TemporaryDirectory() as root:
            report = Path(root) / "report.docx"
            report.write_bytes(b"report")
            plan = {"items": [{"course": "Бази даних", "title": "ПР 2", "stateAtPreparation": "CREATED",
                               "files": [{"name": "report.docx"}]}]}
            with patch.object(server_module.submitter, "state_directory", return_value=Path(root)), \
                    patch.object(server_module.submitter, "prepare_plan", return_value=plan) as prepare, \
                    patch.object(server_module, "start_in_thread", return_value="a" * 32) as start:
                result = payload(call("submit_assignment", {"course": "100", "assignment": "ПР 2",
                                                            "files": [str(report)], "account": "student@example.com"}))
            manifest = json.loads(Path(prepare.call_args.args[0]).read_text(encoding="utf-8"))
        self.assertEqual(result["action"], "CHECK_ONLY")
        self.assertTrue(start.call_args.kwargs["check_only"])
        self.assertEqual(manifest["courses"][0]["assignments"][0]["title"], "ПР 2")
        self.assertEqual(manifest["courses"][0]["assignments"][0]["files"], [str(report.resolve())])

    def run_submit(self, tool, arguments, root, files=("report.docx",)):
        paths = []
        for name in files:
            path = Path(root) / name
            path.write_bytes(b"report " + name.encode())
            paths.append(str(path))
        plan = {"items": [{"course": "Бази даних", "title": "ПР 2", "stateAtPreparation": "TURNED_IN",
                           "files": [{"name": "report.docx"}],
                           "replaceAttachments": [{"title": "report.docx"}]}]}
        with patch.object(server_module.submitter, "state_directory", return_value=Path(root)), \
                patch.object(server_module.submitter, "prepare_plan", return_value=plan) as prepare, \
                patch.object(server_module, "start_in_thread", return_value="b" * 32) as start:
            result = call(tool, arguments(paths))
            manifest = None
            if prepare.called:
                manifest = json.loads(Path(prepare.call_args.args[0]).read_text(encoding="utf-8"))
        return result, manifest, start

    def test_batch_groups_by_course_and_keeps_modes(self):
        with tempfile.TemporaryDirectory() as root:
            result, manifest, start = self.run_submit("submit_batch", lambda paths: {
                "account": "student@example.com", "confirm": True, "items": [
                    {"course": "100", "assignment": "ПР 1", "files": [paths[0]], "mode": "replace_files"},
                    {"course": "Java", "assignment": "ПР 2", "files": [paths[1]], "mode": "add_files"},
                    {"course": "100", "assignment": "Курсова", "files": [], "mode": "mark_done"}]},
                root, files=("a.docx", "b.docx"))
        self.assertFalse(result.is_error, result.content)
        self.assertEqual(payload(result)["action"], "SUBMIT")
        self.assertEqual(payload(result)["items"][0]["replaces"], ["report.docx"])
        self.assertFalse(start.call_args.kwargs["check_only"])
        by_course = {batch["course"]: batch["assignments"] for batch in manifest["courses"]}
        self.assertEqual(set(by_course), {"100", "200"})
        self.assertTrue(by_course["100"][0]["replaceFiles"])
        self.assertTrue(by_course["100"][1]["markAsDone"])
        self.assertTrue(by_course["200"][0]["addAttachments"])

    def test_batch_rejects_the_same_assignment_twice(self):
        with tempfile.TemporaryDirectory() as root:
            result, _, start = self.run_submit("submit_batch", lambda paths: {
                "account": "student@example.com", "items": [
                    {"course": "100", "assignment": "ПР 1", "files": paths},
                    {"course": "100", "assignment": "1", "files": paths}]}, root)
        self.assertTrue(result.is_error)
        self.assertIn("повторюється", result.content[0].text)
        start.assert_not_called()

    def test_recent_submissions_reads_job_files(self):
        with tempfile.TemporaryDirectory() as root:
            jobs = Path(root) / "jobs"
            jobs.mkdir()
            (jobs / ("c" * 32 + ".json")).write_text(json.dumps({
                "id": "c" * 32, "status": "COMPLETE", "checkOnly": False,
                "results": [{"course": "Java", "title": "ПР 1", "status": "TURNED_IN", "screenshot": "x.png"}]}),
                encoding="utf-8")
            (jobs / "last-upload-error.json").write_text("{}", encoding="utf-8")
            with patch.object(server_module.submitter, "state_directory", return_value=Path(root)):
                result = payload(call("recent_submissions", {}))
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["results"], [{"course": "Java", "title": "ПР 1", "status": "TURNED_IN"}])

    def test_snapshot_includes_own_submissions(self):
        with tempfile.TemporaryDirectory() as root, \
                patch.object(server_module, "read_announcements", return_value=([{"id": "9"}], {"source": "api"})):
            target = Path(root) / "course.json"
            result = payload(call("save_course_snapshot", {"course": "100", "output_file": str(target)}))
            saved = json.loads(target.read_text(encoding="utf-8"))
        self.assertEqual(result["submissionStates"], {"TURNED_IN": 1, "CREATED": 1, "RETURNED": 1})
        self.assertEqual(saved["courseWork"][2]["mySubmission"]["assignedGrade"], 38)
        self.assertEqual(saved["announcements"], [{"id": "9"}])

    def test_dead_runner_is_reported_as_interrupted(self):
        finished = subprocess.Popen([sys.executable, "-c", "pass"])
        finished.wait()
        with tempfile.TemporaryDirectory() as root:
            (Path(root) / "jobs").mkdir()
            (Path(root) / "jobs" / ("d" * 32 + ".json")).write_text(json.dumps({
                "id": "d" * 32, "status": "RUNNING", "runnerPid": finished.pid, "results": []}), encoding="utf-8")
            with patch.object(server_module.submitter, "state_directory", return_value=Path(root)):
                result = payload(call("submission_status", {"job_id": "d" * 32}))
        self.assertEqual(result["status"], "INTERRUPTED")

    def test_job_failing_before_the_plan_is_recorded(self):
        with tempfile.TemporaryDirectory() as root, \
                patch.object(server_module.submitter, "state_directory", return_value=Path(root)), \
                patch.object(server_module.exporter, "authorize",
                             side_effect=server_module.exporter.AuthenticationRequired("no token")):
            identity = server_module.start_in_thread(Path(root) / "plan.json", check_only=True)
            for thread in threading.enumerate():
                if thread.name == f"submission-{identity}":
                    thread.join(timeout=10)
            status = server_module.submitter.read_job(identity)
        self.assertEqual(status["status"], "AUTH_REQUIRED")
        self.assertTrue(status["checkOnly"])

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
