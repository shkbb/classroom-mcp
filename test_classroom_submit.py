import argparse
import contextlib
import io
import json
import os
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import Mock, patch

import classroom_export as exporter
import classroom_submit as submit


class PlanTests(unittest.TestCase):
    def setUp(self):
        self.scratch = tempfile.TemporaryDirectory()
        self.addCleanup(self.scratch.cleanup)
        self.root = Path(self.scratch.name)
        self.file = self.root / "Звіт.docx"
        self.file.write_bytes(b"local test document")
        self.item = {"courseId": "1", "courseWorkId": "2", "submissionId": "3",
            "course": "Test course", "title": "Test assignment",
            "url": "https://classroom.google.com/c/one/a/two/details",
            "files": [submit.file_record(self.file)]}
        self.plan = {"schemaVersion": 1, "account": "student@example.com", "items": [self.item]}
        self.path = self.root / "plan.json"
        submit.atomic_json(self.path, self.plan)

    def save(self):
        submit.atomic_json(self.path, self.plan)

    def test_valid_plan(self):
        self.assertEqual(submit.load_plan(self.path), self.plan)

    def test_empty_files_require_explicit_mark_as_done(self):
        self.item["files"] = []
        self.save()
        with self.assertRaises(submit.SubmissionError):
            submit.load_plan(self.path)
        self.item["markAsDone"] = True
        self.save()
        self.assertEqual(submit.load_plan(self.path), self.plan)

    def test_mark_as_done_cannot_hide_files_or_replacements(self):
        self.item["markAsDone"] = True
        self.save()
        with self.assertRaises(submit.SubmissionError):
            submit.load_plan(self.path)
        self.item["files"] = []
        self.item["replaceAttachments"] = [{"id": "old-id"}]
        self.save()
        with self.assertRaises(submit.SubmissionError):
            submit.load_plan(self.path)

    def test_mark_as_done_stops_when_attachment_exists(self):
        client = Mock()
        client.submission.return_value = {"assignmentSubmission": {"attachments": [{"driveFile": {"id": "file"}}]}}
        with self.assertRaises(submit.SubmissionError):
            submit.BrowserSubmitter(Mock(), client).validate_mark_as_done(self.item)

    def test_changed_file_rejected_before_any_browser(self):
        self.file.write_bytes(b"modified after planning")
        with self.assertRaises(submit.SubmissionError):
            submit.load_plan(self.path)

    def test_duplicate_assignment_rejected(self):
        self.plan["items"].append(self.item.copy())
        self.save()
        with self.assertRaises(submit.SubmissionError):
            submit.load_plan(self.path)

    def test_foreign_host_rejected(self):
        self.item["url"] = "https://example.com/assignment"
        self.save()
        with self.assertRaises(submit.SubmissionError):
            submit.load_plan(self.path)

    def test_browser_target_must_match_api(self):
        client = submit.ClassroomClient(Mock())
        work = {"title": self.item["title"], "workType": "ASSIGNMENT",
                "alternateLink": "https://classroom.google.com/c/different/a/task/details"}
        with patch.object(exporter, "read_json", side_effect=[work, {"state": "CREATED"}]):
            with self.assertRaises(submit.SubmissionError):
                client.validate_target(self.item)

    def test_existing_identical_file_is_not_uploaded_again(self):
        client = submit.ClassroomClient(Mock())
        client.submission = Mock(return_value={"assignmentSubmission": {"attachments": [
            {"driveFile": {"id": "drive-id", "title": self.file.name}}]}})
        metadata = {"size": str(self.file.stat().st_size), "md5Checksum": self.item["files"][0]["md5"]}
        with patch.object(exporter, "read_json", return_value=metadata):
            self.assertEqual(client.missing_files(self.item), [])

    def test_same_filename_with_different_content_stops(self):
        client = submit.ClassroomClient(Mock())
        client.submission = Mock(return_value={"assignmentSubmission": {"attachments": [
            {"driveFile": {"id": "drive-id", "title": self.file.name}}]}})
        with patch.object(exporter, "read_json", return_value={"size": "5", "md5Checksum": "different"}):
            with self.assertRaises(submit.SubmissionError):
                client.missing_files(self.item)

    def test_replacement_cannot_remove_unlisted_source_archive(self):
        self.item["replaceAttachments"] = [{"id": "old-id", "title": "Code.zip", "md5": "a"*32, "size": 10}]
        self.save()
        with self.assertRaises(submit.SubmissionError):
            submit.load_plan(self.path)

    def test_pdf_and_zip_replacements_require_matching_new_filename(self):
        for suffix in (".pdf", ".zip"):
            with self.subTest(suffix=suffix):
                target=self.root / ("Replacement"+suffix)
                target.write_bytes(b"new content")
                self.item["files"]=[submit.file_record(target)]
                self.item["replaceAttachments"]=[{"id":"old-id", "title":target.name,"md5":"a"*32,"size":10}]
                self.save()
                self.assertEqual(submit.load_plan(self.path),self.plan)

    def test_unsupported_replacement_type_rejected_even_when_named(self):
        target=self.root / "Program.exe"
        target.write_bytes(b"new content")
        self.item["files"]=[submit.file_record(target)]
        self.item["replaceAttachments"]=[{"id":"old-id", "title":target.name,"md5":"a"*32,"size":10}]
        self.save()
        with self.assertRaises(submit.SubmissionError):
            submit.load_plan(self.path)

    def test_replacement_requires_exact_old_hash(self):
        client = submit.ClassroomClient(Mock())
        old = {"id": "old-id", "title": self.file.name, "md5": "a"*32, "size": 10}
        self.item["replaceAttachments"] = [old]
        client.submission = Mock(return_value={"assignmentSubmission": {"attachments": [
            {"driveFile": {"id": old["id"], "title": old["title"]}}]}})
        with patch.object(exporter, "read_json", return_value={"size": "10", "md5Checksum": "b"*32}):
            with self.assertRaises(submit.SubmissionError):
                client.replacements(self.item)

    def test_replacement_accepts_only_unchanged_recorded_attachment(self):
        client = submit.ClassroomClient(Mock())
        old = {"id": "old-id", "title": self.file.name, "md5": "a"*32, "size": 10}
        self.item["replaceAttachments"] = [old]
        client.submission = Mock(return_value={"assignmentSubmission": {"attachments": [
            {"driveFile": {"id": old["id"], "title": old["title"]}}]}})
        with patch.object(exporter, "read_json", return_value={"size": "10", "md5Checksum": "a"*32}):
            self.assertEqual(client.replacements(self.item), [old])

    def test_replacement_dry_run_never_reclaims_or_removes(self):
        self.item["replaceAttachments"] = [{"id": "old-id", "title": self.file.name, "md5": "a"*32, "size": 10}]
        self.save()
        client = Mock()
        client.validate_target.return_value = {"state": "TURNED_IN"}
        client.replacements.return_value = self.item["replaceAttachments"]
        client.missing_files.return_value = self.item["files"]
        context = Mock()
        context.pages = [Mock()]
        args = argparse.Namespace(plan=self.path, job_id=None, check_only=True, limit=1)
        with patch.object(submit, "state_directory", return_value=self.root), \
             patch.object(submit, "hidden_browser", return_value=contextlib.nullcontext(context)), \
             patch.object(submit, "ensure_account"), patch.object(submit, "BrowserSubmitter") as worker, \
             contextlib.redirect_stdout(io.StringIO()):
            result = submit.process_plan(args, client)
        self.assertEqual(result["results"][0]["status"], "READY")
        worker.assert_not_called()

    def test_completed_replacement_is_not_reclaimed_again(self):
        self.item["replaceAttachments"] = [{"id": "old-id", "title": self.file.name, "md5": "a"*32, "size": 10}]
        self.save()
        client = Mock()
        client.validate_target.return_value = {"state": "TURNED_IN"}
        client.replacements.return_value = []
        client.missing_files.return_value = []
        context = Mock()
        page = Mock()
        context.pages = [page]
        args = argparse.Namespace(plan=self.path, job_id=None, check_only=False, limit=1)
        with patch.object(submit, "state_directory", return_value=self.root), \
             patch.object(submit, "hidden_browser", return_value=contextlib.nullcontext(context)), \
             patch.object(submit, "BrowserSubmitter") as worker, contextlib.redirect_stdout(io.StringIO()):
            result = submit.process_plan(args, client)
        self.assertEqual(result["results"][0]["status"], "ALREADY_SUBMITTED")
        page.goto.assert_not_called()
        worker.assert_not_called()

    def test_add_attachments_flag_validation(self):
        self.item["addAttachments"] = True
        self.save()
        self.assertEqual(submit.load_plan(self.path), self.plan)
        for bad in ({"addAttachments": "yes"}, {"addAttachments": True, "markAsDone": True},
                    {"addAttachments": True, "replaceAttachments": [{"id": "x"}]}):
            self.item.pop("markAsDone", None)
            self.item.pop("replaceAttachments", None)
            self.item.update(bad)
            self.save()
            with self.assertRaises(submit.SubmissionError):
                submit.load_plan(self.path)

    def _run_add(self, state, missing, check_only=False):
        self.item["addAttachments"] = True
        self.save()
        client = Mock()
        client.validate_target.return_value = {"state": state}
        client.missing_files.side_effect = [missing, missing, []] if missing else [[]] * 3
        context = Mock()
        context.pages = [Mock()]
        args = argparse.Namespace(plan=self.path, job_id=None, check_only=check_only, limit=1)
        with patch.object(submit, "state_directory", return_value=self.root), \
             patch.object(submit, "hidden_browser", return_value=contextlib.nullcontext(context)), \
             patch.object(submit, "ensure_account"), patch.object(submit, "open_assignment"), \
             patch.object(submit, "BrowserSubmitter") as worker, contextlib.redirect_stdout(io.StringIO()):
            result = submit.process_plan(args, client)
        return result, worker.return_value

    def test_add_attachments_reclaims_uploads_without_removing(self):
        result, worker = self._run_add("TURNED_IN", self.item["files"])
        self.assertEqual(result["results"][0]["status"], "TURNED_IN")
        worker.reclaim.assert_called_once()
        worker.upload.assert_called_once()
        worker.remove_attachment.assert_not_called()
        worker.turn_in.assert_called_once()

    def test_add_attachments_skips_when_file_already_attached(self):
        result, worker = self._run_add("TURNED_IN", [])
        self.assertEqual(result["results"][0]["status"], "ALREADY_SUBMITTED")
        worker.reclaim.assert_not_called()

    def test_reclaim_waits_for_async_submission_sidebar(self):
        page=Mock();client=Mock()
        client.submission.return_value={"state":"RECLAIMED_BY_STUDENT"}
        button=page.get_by_role.return_value.first
        button.is_enabled.return_value=True
        submit.BrowserSubmitter(page,client).reclaim(self.item)
        button.wait_for.assert_called_once_with(state="visible",timeout=15000)
        button.click.assert_called_once_with(timeout=3000)

    def test_reclaim_never_clicks_disabled_control(self):
        page=Mock();client=Mock()
        button=page.get_by_role.return_value.first
        button.is_enabled.return_value=False
        with self.assertRaises(submit.SubmissionError):
            submit.BrowserSubmitter(page,client).reclaim(self.item)
        button.click.assert_not_called()
        client.submission.assert_not_called()

    def test_background_worker_is_hidden_and_below_normal_priority(self):
        args = argparse.Namespace(plan=self.path, credentials=self.root / "credentials.json", check_only=True, limit=1)
        with patch.object(submit, "state_directory", return_value=self.root), patch.object(submit.subprocess, "Popen") as popen:
            submit.start_job(args)
            command = popen.call_args.args[0]
            self.assertIn("--check-only", command)
            if os.name == "nt":
                self.assertTrue(command[0].endswith("pythonw.exe"))
                flags = popen.call_args.kwargs["creationflags"]
                self.assertTrue(flags & submit.subprocess.CREATE_NO_WINDOW)
                self.assertTrue(flags & submit.subprocess.BELOW_NORMAL_PRIORITY_CLASS)

    def test_missing_oauth_never_opens_login_in_background(self):
        with patch.object(exporter, "token_path", return_value=self.root / "missing-token.json"), \
             patch.object(exporter.InstalledAppFlow, "from_client_config") as flow:
            with self.assertRaises(exporter.AuthenticationRequired):
                exporter.authorize(self.root / "missing-credentials.json", False, interactive=False)
            flow.assert_not_called()

    def test_readonly_scope_alias_reuses_existing_oauth(self):
        token = self.root / "token.json"
        token.touch()
        credentials = Mock()
        credentials.valid = True
        credentials.scopes = [exporter.COURSEWORK_SCOPE_ALIAS if value == exporter.COURSEWORK_SCOPE else value
                              for value in exporter.SCOPES]
        with patch.object(exporter, "token_path", return_value=token), \
             patch.object(exporter.Credentials, "from_authorized_user_file", return_value=credentials), \
             patch.object(exporter.InstalledAppFlow, "from_client_config") as flow:
            self.assertIs(exporter.authorize(self.root / "credentials.json", False, interactive=False), credentials)
            flow.assert_not_called()

    def test_browser_profile_lock(self):
        with submit.profile_lock(self.root):
            with self.assertRaises(submit.SubmissionError):
                with submit.profile_lock(self.root):
                    self.fail("Second lock acquired")

    def test_invalid_job_id_rejected(self):
        with self.assertRaises(submit.SubmissionError):
            submit.job_path("../other-file")

    def test_cold_google_picker_waits_for_initialized_browse_button(self):
        frame = Mock()
        frame.url = "https://drive.google.com/picker"
        frame.is_detached.return_value = False
        page = Mock()
        page.frames = [frame]
        client = Mock()
        record = self.item["files"][0]
        client.missing_files.side_effect = [[record], []]
        with patch.object(submit, "click_visible", side_effect=[True, False, False]), \
             patch.object(submit.time, "sleep"):
            submit.BrowserSubmitter(page, client).upload(self.item, record)
        frame.locator.assert_not_called()

    def test_upload_timeout_does_not_duplicate_a_confirmed_attachment(self):
        page = Mock()
        client = Mock()
        client.missing_files.return_value = []
        worker = submit.BrowserSubmitter(page, client)
        worker._upload_once = Mock(side_effect=submit.UploadUnconfirmed("timeout"))
        worker.upload(self.item, self.item["files"][0])
        worker._upload_once.assert_called_once()
        page.goto.assert_not_called()

    def test_upload_does_not_retry_unrelated_errors(self):
        worker = submit.BrowserSubmitter(Mock(), Mock())
        worker._upload_once = Mock(side_effect=submit.SubmissionError("wrong target"))
        with self.assertRaises(submit.SubmissionError):
            worker.upload(self.item, self.item["files"][0])
        worker._upload_once.assert_called_once()

    def test_navigation_abort_retries_the_same_verified_assignment(self):
        from playwright.sync_api import Error
        page = Mock()
        page.goto.side_effect = [Error("net::ERR_ABORTED"), None]
        submit.open_assignment(page, self.item)
        self.assertEqual(page.goto.call_count, 2)
        for call in page.goto.call_args_list:
            self.assertEqual(call.args[0], self.item["url"])

    def test_navigation_does_not_retry_other_errors(self):
        from playwright.sync_api import Error
        page = Mock()
        page.goto.side_effect = Error("certificate error")
        with self.assertRaises(Error):
            submit.open_assignment(page, self.item)
        page.goto.assert_called_once()

    def test_visible_login_is_detected_without_launching_another_window(self):
        submit.atomic_json(self.root / "browser-login.json", {"pid": os.getpid()})
        self.assertTrue(submit.login_running(self.root))

    def test_check_only_never_uploads_or_turns_in(self):
        client = Mock()
        client.validate_target.return_value = {"state": "CREATED"}
        client.missing_files.return_value = self.item["files"]
        context = Mock()
        context.pages = [Mock()]
        args = argparse.Namespace(plan=self.path, job_id=None, check_only=True, limit=1)
        with patch.object(submit, "state_directory", return_value=self.root), \
             patch.object(submit, "hidden_browser", return_value=contextlib.nullcontext(context)), \
             patch.object(submit, "ensure_account"), patch.object(submit, "BrowserSubmitter") as worker, \
             contextlib.redirect_stdout(io.StringIO()):
            result = submit.process_plan(args, client)
            self.assertEqual(result["results"][0]["status"], "READY")
            worker.assert_not_called()

    def test_already_submitted_work_is_not_opened_or_modified(self):
        client = Mock()
        client.validate_target.return_value = {"state": "TURNED_IN"}
        page = Mock()
        context = Mock()
        context.pages = [page]
        args = argparse.Namespace(plan=self.path, job_id=None, check_only=False, limit=1)
        with patch.object(submit, "state_directory", return_value=self.root), \
             patch.object(submit, "hidden_browser", return_value=contextlib.nullcontext(context)), \
             contextlib.redirect_stdout(io.StringIO()):
            result = submit.process_plan(args, client)
        self.assertEqual(result["results"][0]["status"], "ALREADY_SUBMITTED")
        page.goto.assert_not_called()
        client.missing_files.assert_not_called()


class FixtureHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        if self.path == "/picker":
            if self.server.picker_mode == "delayed":
                controls = '''<input id="files" type="file" hidden>
                <button onclick="files.click();setTimeout(()=>files.onchange=send,250)">Перегляд</button>'''
            elif self.server.picker_mode == "browse":
                controls = '''<input id="files" type="file" hidden onchange="send()">
                <button onclick="files.click()">Перегляд</button>'''
            else:
                controls = '<input type="file" multiple><button onclick="send()">Add</button>'
            html = controls + '''
            <script>async function send(){
            const names=Array.from(document.querySelector('input').files).map(f=>f.name);
            await fetch('/attach',{method:'POST',body:JSON.stringify(names)});
            parent.postMessage('attached','*');}</script>'''
        else:
            html = '''<button aria-label="Google Account student@example.com">Account</button>
            <h1>Test assignment</h1><button id="addWork" onclick="menu.hidden=false">Add or create</button>
            <div id="menu" role="menu" hidden><button role="menuitem" onclick="picker()">File</button>
            <button role="menuitem" onclick="menu.hidden=true;linkDialog.hidden=false">Link</button></div>
            <div id="linkDialog" role="dialog" hidden><input aria-label="Link" id="linkInput"
              oninput="addLink.disabled=!this.value"><button id="addLink" disabled onclick="sendLink()">Add link</button></div>
            <div id="holder"></div><button id="submitWork" onclick="confirmDialog.hidden=false">Turn in</button>
            <div id="confirmDialog" role="dialog" hidden><p>Submit?</p>
            <button onclick="done()">Turn in</button></div>
            <script>if(MODE==='loading') {addWork.disabled=true;setTimeout(()=>addWork.disabled=false,700);}
            function picker(){menu.hidden=true;holder.innerHTML='<iframe src="/picker"></iframe>';}
            window.onmessage=()=>{holder.innerHTML='';
              if(MODE==='sidebar') {submitWork.disabled=true;setTimeout(()=>submitWork.disabled=false,700);}};
            async function done(){await fetch('/submit',{method:'POST'});confirmDialog.hidden=true;}
            async function sendLink(){await fetch('/link',{method:'POST',body:linkInput.value});linkDialog.hidden=true;}</script>'''.replace('MODE',json.dumps(self.server.picker_mode))
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(html.encode("utf-8"))

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        if self.path == "/attach":
            self.server.attachments.update(json.loads(body))
        if self.path == "/submit":
            self.server.state = "TURNED_IN"
        if self.path == "/link":
            self.server.links.append(body.decode("utf-8"))
        self.send_response(200)
        self.end_headers()


class BrowserIntegrationTests(unittest.TestCase):
    def test_headless_upload_via_iframe_and_turn_in(self):
        self.run_fixture("direct")

    def test_browse_chooser_with_automatic_iframe_removal(self):
        self.run_fixture("browse")

    def test_picker_finishes_initializing_after_opening_file_chooser(self):
        self.run_fixture("delayed")

    def test_submission_waits_until_sidebar_finishes_reloading(self):
        self.run_fixture("sidebar")

    def test_upload_waits_for_initial_submission_sidebar(self):
        self.run_fixture("loading")

    def run_fixture(self, mode):
        with tempfile.TemporaryDirectory() as scratch:
            file = Path(scratch) / "Звіт.docx"
            file.write_bytes(b"local fixture only")
            record = submit.file_record(file)
            item = {"files": [record]}
            server = ThreadingHTTPServer(("127.0.0.1", 0), FixtureHandler)
            server.attachments = set()
            server.links = []
            server.state = "CREATED"
            server.picker_mode = mode
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            client = Mock()
            client.missing_files.side_effect = lambda item: [r for r in item["files"] if r["name"] not in server.attachments]
            client.submission.side_effect = lambda item: {"state": server.state}
            try:
                with submit.hidden_browser(Path(scratch) / "browser") as context:
                    page = context.pages[0]
                    page.goto(f"http://127.0.0.1:{server.server_port}/")
                    submit.ensure_account(page, "student@example.com")
                    worker = submit.BrowserSubmitter(page, client)
                    worker.upload(item, record)
                    self.assertEqual(server.attachments, {file.name})
                    worker.turn_in(item)
                    self.assertEqual(server.state, "TURNED_IN")
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=5)

    def test_link_dialog_attaches_youtube_link_and_turns_in(self):
        url = "https://youtu.be/dQw4w9WgXcQ"
        item = {"files": [], "links": [url]}
        server = ThreadingHTTPServer(("127.0.0.1", 0), FixtureHandler)
        server.attachments, server.links, server.state, server.picker_mode = set(), [], "CREATED", "direct"
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        def submission(_item):
            # Classroom turns a YouTube link into a youtubeVideo attachment.
            videos = [{"youTubeVideo": {"id": submit.link_key(link)[1]}} for link in server.links]
            return {"state": server.state, "assignmentSubmission": {"attachments": videos}}

        client = Mock()
        client.submission.side_effect = submission
        client.missing_files.return_value = []
        client.missing_links.side_effect = lambda item: [
            link for link in item["links"] if submit.link_key(link)[1] not in
            {submit.link_key(saved)[1] for saved in server.links}]
        try:
            with tempfile.TemporaryDirectory() as scratch, submit.hidden_browser(Path(scratch) / "browser") as context:
                page = context.pages[0]
                page.goto(f"http://127.0.0.1:{server.server_port}/")
                worker = submit.BrowserSubmitter(page, client)
                worker.add_link(item, url)
                self.assertEqual(server.links, [url])
                worker.turn_in(item)
                self.assertEqual(server.state, "TURNED_IN")
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)


class LinkTests(unittest.TestCase):
    def setUp(self):
        self.scratch = tempfile.TemporaryDirectory()
        self.addCleanup(self.scratch.cleanup)
        self.root = Path(self.scratch.name)
        self.url = "https://youtu.be/dQw4w9WgXcQ"
        self.item = {"courseId": "1", "courseWorkId": "2", "submissionId": "3",
                     "course": "Test course", "title": "Test assignment",
                     "url": "https://classroom.google.com/c/one/a/two/details",
                     "files": [], "links": [self.url]}
        self.plan = {"schemaVersion": 1, "account": "student@example.com", "items": [self.item]}
        self.path = self.root / "plan.json"

    def save(self):
        submit.atomic_json(self.path, self.plan)

    def test_youtube_forms_share_one_identity(self):
        forms = ["https://youtu.be/dQw4w9WgXcQ", "https://www.youtube.com/watch?v=dQw4w9WgXcQ&t=42",
                 "https://m.youtube.com/watch?v=dQw4w9WgXcQ", "https://youtube.com/shorts/dQw4w9WgXcQ"]
        self.assertEqual({submit.link_key(form) for form in forms}, {("youtube", "dQw4w9WgXcQ")})
        self.assertEqual(submit.attachment_key({"youtubeVideo": {"id": "dQw4w9WgXcQ"}}), ("youtube", "dQw4w9WgXcQ"))
        self.assertEqual(submit.link_key("https://Example.com/page/"), submit.link_key("https://example.com/page"))

    def test_links_only_plan_is_valid(self):
        self.save()
        self.assertEqual(submit.load_plan(self.path), self.plan)

    def test_unsafe_or_duplicate_links_rejected(self):
        for links in (["http://youtu.be/dQw4w9WgXcQ"], ["youtu.be/dQw4w9WgXcQ"], ["https://a.b/x y"],
                      [self.url, "https://www.youtube.com/watch?v=dQw4w9WgXcQ"], "https://youtu.be/x"):
            self.item["links"] = links
            self.save()
            with self.assertRaises(submit.SubmissionError):
                submit.load_plan(self.path)

    def test_mark_as_done_cannot_carry_links(self):
        self.item["markAsDone"] = True
        self.save()
        with self.assertRaises(submit.SubmissionError):
            submit.load_plan(self.path)

    def test_missing_links_matches_youtube_attachment(self):
        client = submit.ClassroomClient(Mock())
        other = "https://example.com/report"
        self.item["links"] = ["https://www.youtube.com/watch?v=dQw4w9WgXcQ", other]
        attached = {"assignmentSubmission": {"attachments": [{"youTubeVideo": {"id": "dQw4w9WgXcQ"}},
                                                             {"driveFile": {"id": "f"}}]}}
        with patch.object(client, "submission", return_value=attached):
            self.assertEqual(client.missing_links(self.item), [other])

    def _run(self, state, missing_links):
        self.item["addAttachments"] = True
        self.save()
        client = Mock()
        client.validate_target.return_value = {"state": state}
        client.missing_files.return_value = []
        client.missing_links.side_effect = [missing_links, missing_links, []]
        context = Mock()
        context.pages = [Mock()]
        args = argparse.Namespace(plan=self.path, job_id=None, check_only=False, limit=1)
        with patch.object(submit, "state_directory", return_value=self.root), \
             patch.object(submit, "hidden_browser", return_value=contextlib.nullcontext(context)), \
             patch.object(submit, "ensure_account"), patch.object(submit, "open_assignment"), \
             patch.object(submit, "BrowserSubmitter") as worker, contextlib.redirect_stdout(io.StringIO()):
            result = submit.process_plan(args, client)
        return result, worker.return_value

    def test_adding_link_reclaims_links_and_turns_in_without_uploading(self):
        result, worker = self._run("TURNED_IN", [self.url])
        self.assertEqual(result["results"][0]["status"], "TURNED_IN")
        worker.reclaim.assert_called_once()
        worker.add_link.assert_called_once_with(self.item | {"addAttachments": True}, self.url)
        worker.upload.assert_not_called()
        worker.remove_attachment.assert_not_called()
        worker.turn_in.assert_called_once()

    def test_link_already_attached_leaves_work_alone(self):
        result, worker = self._run("TURNED_IN", [])
        self.assertEqual(result["results"][0]["status"], "ALREADY_SUBMITTED")
        worker.reclaim.assert_not_called()
        worker.add_link.assert_not_called()

    def test_graded_work_is_not_reclaimed_for_a_link(self):
        with self.assertRaises(submit.SubmissionError):
            self._run("RETURNED", [self.url])


class ReplacementPlanTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name)

    def tearDown(self):
        self.directory.cleanup()

    def record(self, name, contents=b"new report"):
        path = self.root / name
        path.write_bytes(contents)
        return submit.file_record(path)

    @staticmethod
    def submission(state, *titles):
        return {"state": state, "assignmentSubmission": {"attachments": [
            {"driveFile": {"id": f"id{index}", "title": title}} for index, title in enumerate(titles)]}}

    def replacements(self, submission, files, remote_md5="0" * 32):
        metadata = {"md5Checksum": remote_md5, "size": 10}
        with patch.object(submit.exporter, "read_json", return_value=metadata):
            return submit.planned_replacements(Mock(session=object()), submission, files)

    def test_changed_report_with_same_name_is_replaced(self):
        result = self.replacements(self.submission("TURNED_IN", "report.docx", "code.zip"), [self.record("report.docx")])
        self.assertEqual(result, [{"id": "id0", "title": "report.docx", "md5": "0" * 32, "size": 10}])

    def test_identical_file_is_left_alone(self):
        record = self.record("report.docx")
        metadata = {"md5Checksum": record["md5"], "size": record["size"]}
        with patch.object(submit.exporter, "read_json", return_value=metadata):
            result = submit.planned_replacements(Mock(session=object()), self.submission("TURNED_IN", "report.docx"), [record])
        self.assertEqual(result, [])

    def test_new_name_in_turned_in_work_needs_add_mode(self):
        with self.assertRaisesRegex(submit.SubmissionError, "addAttachments"):
            self.replacements(self.submission("TURNED_IN", "old.docx"), [self.record("report.docx")])

    def test_new_name_in_draft_is_simply_uploaded(self):
        self.assertEqual(self.replacements(self.submission("CREATED"), [self.record("report.docx")]), [])

    def test_only_document_and_archive_types_are_replaced(self):
        with self.assertRaisesRegex(submit.SubmissionError, "DOCX"):
            self.replacements(self.submission("TURNED_IN", "notes.txt"), [self.record("notes.txt")])

    def test_plan_with_replacements_passes_validation(self):
        record = self.record("report.docx")
        work = {"id": "w1", "title": "ПР 1", "workType": "ASSIGNMENT", "alternateLink": "https://classroom.google.com/c/a/1"}
        mine = dict(self.submission("TURNED_IN", "report.docx"), id="s1",
                    alternateLink="https://classroom.google.com/c/a/1/s")

        def pages(session, url, key, **filters):
            return iter({"courses": [{"id": "c1", "name": "Курс"}], "courseWork": [work],
                         "studentSubmissions": [mine]}[key])

        manifest = self.root / "manifest.json"
        manifest.write_text(json.dumps({"account": "student@example.com", "courses": [{"course": "c1", "assignments": [
            {"title": "ПР 1", "files": ["report.docx"], "replaceFiles": True}]}]}), encoding="utf-8")
        with patch.object(submit.exporter, "pages", side_effect=pages), \
                patch.object(submit.exporter, "read_json", return_value={"md5Checksum": "f" * 32, "size": 3}):
            plan = submit.prepare_plan(manifest, self.root / "plan.json", Mock(session=object()))
        self.assertEqual(plan["items"][0]["replaceAttachments"][0]["id"], "id0")
        self.assertNotIn("replaceFiles", plan["items"][0])
        self.assertEqual(plan["items"][0]["files"], [record])

    def test_two_modes_for_one_assignment_are_rejected(self):
        self.record("report.docx")
        manifest = self.root / "manifest.json"
        manifest.write_text(json.dumps({"account": "student@example.com", "courses": [{"course": "c1", "assignments": [
            {"title": "ПР 1", "files": ["report.docx"], "replaceFiles": True, "addAttachments": True}]}]}),
            encoding="utf-8")
        work = {"id": "w1", "title": "ПР 1", "workType": "ASSIGNMENT", "alternateLink": "https://classroom.google.com/c/a/1"}

        def pages(session, url, key, **filters):
            return iter({"courses": [{"id": "c1", "name": "Курс"}], "courseWork": [work],
                         "studentSubmissions": [{"id": "s1", "state": "TURNED_IN"}]}[key])

        with patch.object(submit.exporter, "pages", side_effect=pages), \
                self.assertRaisesRegex(submit.SubmissionError, "один режим"):
            submit.prepare_plan(manifest, self.root / "plan.json", Mock(session=object()))


if __name__ == "__main__":
    unittest.main(verbosity=2)
