"""Tests for the overview tools, unsubmit and removal, comments and the other browser features."""
import argparse
import contextlib
import io
import json
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import Mock, patch

import classroom_browser as web
import classroom_mcp as server_module
import classroom_submit as submit
from test_classroom_mcp import call, fake_pages, fake_session, payload

YOUTUBE = {"youTubeVideo": {"id": "dQw4w9WgXcQ", "title": "01 ПР1 + ЛР1",
                            "alternateLink": "https://www.youtube.com/watch?v=dQw4w9WgXcQ"}}
DRIVE = {"driveFile": {"id": "file-1", "title": "Звіт.pdf", "alternateLink": "https://drive.google.com/file/d/file-1/view"}}
LINK = {"link": {"url": "https://example.com/page", "title": "Сторінка"}}


class AttachmentMatchingTests(unittest.TestCase):
    submission = {"assignmentSubmission": {"attachments": [YOUTUBE, DRIVE, LINK]}}

    def test_selectors_by_title_url_and_id(self):
        chosen = submit.match_attachments(self.submission, ["https://youtu.be/dQw4w9WgXcQ", "Звіт.pdf",
                                                            "https://example.com/page/"])
        self.assertEqual([(ref["kind"], ref["id"]) for ref in chosen],
                         [("youtube", "dQw4w9WgXcQ"), ("drive", "file-1"), ("link", "https://example.com/page")])

    def test_unknown_or_repeated_selector_is_an_error(self):
        with self.assertRaises(submit.SubmissionError):
            submit.match_attachments(self.submission, ["Інший файл"])
        with self.assertRaises(submit.SubmissionError):
            submit.match_attachments(self.submission, ["file-1", "Звіт.pdf"])

    def test_ambiguous_title_needs_an_id(self):
        twice = {"assignmentSubmission": {"attachments": [DRIVE, {"driveFile": {"id": "file-2", "title": "Звіт.pdf"}}]}}
        with self.assertRaises(submit.SubmissionError):
            submit.match_attachments(twice, ["Звіт.pdf"])


class EditPlanTests(unittest.TestCase):
    def setUp(self):
        self.scratch = tempfile.TemporaryDirectory()
        self.addCleanup(self.scratch.cleanup)
        self.root = Path(self.scratch.name)
        self.item = {"courseId": "1", "courseWorkId": "2", "submissionId": "3", "course": "Курс", "title": "ПР 1",
                     "url": "https://classroom.google.com/c/one/a/two/details", "files": []}
        self.plan = {"schemaVersion": 1, "account": "student@example.com", "items": [self.item]}
        self.path = self.root / "plan.json"

    def save(self):
        submit.atomic_json(self.path, self.plan)

    def test_valid_edit_plans(self):
        self.item["reclaimOnly"] = True
        self.save()
        self.assertEqual(submit.load_plan(self.path), self.plan)
        del self.item["reclaimOnly"]
        self.item["removeAttachments"] = [{"kind": "youtube", "id": "dQw4w9WgXcQ", "title": "відео"}]
        self.item["turnInAfter"] = False
        self.save()
        self.assertEqual(submit.load_plan(self.path), self.plan)

    def test_edit_modes_do_not_mix_with_uploads(self):
        for extra in ({"reclaimOnly": True, "links": ["https://youtu.be/dQw4w9WgXcQ"]},
                      {"reclaimOnly": True, "removeAttachments": [{"kind": "drive", "id": "x"}]},
                      {"reclaimOnly": "yes"},
                      {"removeAttachments": []},
                      {"removeAttachments": [{"kind": "photo", "id": "x"}]},
                      {"removeAttachments": [{"kind": "drive", "id": "x"}], "turnInAfter": "yes"}):
            for key in ("reclaimOnly", "removeAttachments", "turnInAfter", "links"):
                self.item.pop(key, None)
            self.item.update(extra)
            self.save()
            with self.assertRaises(submit.SubmissionError, msg=extra):
                submit.load_plan(self.path)

    def run_plan(self, state, present, check_only=False):
        self.save()
        client = Mock()
        client.validate_target.return_value = {"state": state}
        client.present_refs.return_value = present
        context = Mock()
        context.pages = [Mock()]
        args = argparse.Namespace(plan=self.path, job_id=None, check_only=check_only, limit=1)
        with patch.object(submit, "state_directory", return_value=self.root), \
                patch.object(submit, "hidden_browser", return_value=contextlib.nullcontext(context)), \
                patch.object(submit, "open_assignment"), \
                patch.object(submit, "BrowserSubmitter") as worker, contextlib.redirect_stdout(io.StringIO()):
            result = submit.process_plan(args, client)
        return result["results"][0], worker.return_value

    def test_unsubmit_turned_in_work(self):
        self.item["reclaimOnly"] = True
        result, worker = self.run_plan("TURNED_IN", [])
        self.assertEqual(result["status"], "RECLAIMED")
        worker.reclaim.assert_called_once()
        worker.turn_in.assert_not_called()

    def test_unsubmit_of_editable_work_does_nothing(self):
        self.item["reclaimOnly"] = True
        result, worker = self.run_plan("CREATED", [])
        self.assertEqual(result["status"], "ALREADY_EDITABLE")
        worker.reclaim.assert_not_called()

    def test_remove_reclaims_removes_and_turns_in_again(self):
        ref = {"kind": "youtube", "id": "dQw4w9WgXcQ", "title": "відео"}
        self.item["removeAttachments"] = [ref]
        result, worker = self.run_plan("TURNED_IN", [ref])
        self.assertEqual(result["status"], "TURNED_IN")
        worker.reclaim.assert_called_once()
        worker.remove_ref.assert_called_once_with(self.item, ref)
        worker.turn_in.assert_called_once()

    def test_remove_without_turning_in_again(self):
        ref = {"kind": "drive", "id": "file-1"}
        self.item.update(removeAttachments=[ref], turnInAfter=False)
        result, worker = self.run_plan("TURNED_IN", [ref])
        self.assertEqual(result["status"], "REMOVED")
        worker.turn_in.assert_not_called()

    def test_remove_already_done_or_check_only_changes_nothing(self):
        ref = {"kind": "drive", "id": "file-1"}
        self.item["removeAttachments"] = [ref]
        result, worker = self.run_plan("TURNED_IN", [])
        self.assertEqual(result["status"], "ALREADY_REMOVED")
        result, worker = self.run_plan("TURNED_IN", [ref], check_only=True)
        self.assertEqual(result["status"], "READY")
        worker.reclaim.assert_not_called()
        worker.remove_ref.assert_not_called()


# ------------------------------------------------------------------ fixture pages for browser helpers

PAGES = {
    "/work": '''<main><h1>ПР 1</h1></main>
<aside>
  <h2>Ваша робота</h2>
  <div id="files"></div>
  <h2>Приватні коментарі</h2>
  <div id="comments"><div>Викладач</div><div>Додайте відео</div></div>
  <button id="open" onclick="box.hidden=false;post.hidden=false">Додати коментар для викладача (Викладач)</button>
  <input id="box" aria-label="Додати приватний коментар…" hidden oninput="post.disabled=!this.value">
  <button id="post" hidden disabled onclick="send()">Опублікувати</button>
  <span>Приватні коментарі можете бачити лише ви й викладачі</span>
</aside>
<button aria-label="Додати або створити" onclick="menu.hidden=false">Додати або створити</button>
<div id="menu" role="menu" hidden><button role="menuitem" onclick="create()">Документи</button></div>
<label>Ваша відповідь <input id="answer" aria-label="Ваша відповідь"></label>
<button id="turnin" onclick="turnIn()">Здати</button>
<script>
async function call(path, body){ await fetch(path,{method:'POST',body:body||''}); }
function render(list){ files.innerHTML=list.map(a=>`<div><a href="https://www.youtube.com/watch?v=${a}">відео</a>`+
  `<button aria-label="Вилучити вкладення" onclick="call('/remove','${a}').then(load)">x</button></div>`).join(''); }
async function load(){ render(await (await fetch('/state')).json()); }
async function send(){ await call('/comment', box.value);
  comments.insertAdjacentHTML('beforeend','<div>Я</div><div>'+box.value+'</div>'); box.value=''; }
async function create(){ menu.hidden=true; await call('/create'); window.open('about:blank'); }
async function turnIn(){ await call('/answer', answer.value); }
load();
</script>''',
    "/c/MjAw": '''<main>
<div class="post"><h2>Автор допису: Викладач</h2><button aria-label="Опції для оголошення 1">⋮</button>
  <p>Завтра пари не буде</p><button>1 коментар до курсу</button><div id="c1" hidden><div>Студент</div><div>Дякую</div></div>
  <button aria-label="Додати коментар" onclick="b1.hidden=false;p1.hidden=false">Додати коментар</button>
  <input id="b1" hidden aria-label="Додати коментар до курсу" oninput="p1.disabled=!this.value">
  <button id="p1" hidden disabled onclick="c1.hidden=false;c1.insertAdjacentHTML('beforeend','<div>'+b1.value+'</div>')">Опублікувати</button>
</div>
<a href="https://meet.google.com/abc-defg-hij?authuser=0">Meet</a>
<a href="https://calendar.google.com/render?cid=c_classroom@group.calendar.google.com&authuser=0">Календар</a>
<a href="https://drive.google.com/drive/folders/FOLDER?authuser=0">Папка</a>
<script>document.querySelector('.post button:not([aria-label])').onclick=()=>c1.hidden=false;</script>
</main>''',
    "/r/MjAw/sort-name": '''<main><h2>Викладачі</h2><div>Іваненко Петро</div><h2>Однокурсники</h2>
<div>Студент Один</div><div>Студент Два</div></main>''',
    "/h": '''<main><div class="card"><h2>Новий курс</h2><div>Викладач Три</div>
<button onclick="fetch('/join',{method:'POST',body:'invite'})">Приєднатися</button></div></main>''',
}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        path = self.path.split("?")[0]
        if path == "/state":
            body = json.dumps(self.server.videos).encode()
            content = "application/json"
        else:
            body = ('<!doctype html><meta charset="utf-8"><body>' + PAGES.get(path, "<main></main>")).encode()
            content = "text/html; charset=utf-8"
        self.send_response(200)
        self.send_header("Content-Type", content)
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", "0"))).decode()
        if self.path == "/remove":
            self.server.videos.remove(body)
        elif self.path == "/comment":
            self.server.comments.append(body)
        elif self.path == "/create":
            self.server.created = True
        elif self.path == "/answer":
            self.server.answer = body
        elif self.path == "/join":
            self.server.joined = body
        self.send_response(200)
        self.end_headers()


class BrowserFeatureTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        cls.base = f"http://127.0.0.1:{cls.server.server_port}"
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.scratch = tempfile.TemporaryDirectory()
        cls.browser = submit.hidden_browser(Path(cls.scratch.name) / "browser")
        cls.context = cls.browser.__enter__()
        cls.page = cls.context.pages[0]

    @classmethod
    def tearDownClass(cls):
        cls.browser.__exit__(None, None, None)
        cls.scratch.cleanup()
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        self.server.videos = ["dQw4w9WgXcQ"]
        self.server.comments, self.server.created, self.server.answer, self.server.joined = [], False, None, None
        rewrite = lambda url: url.replace("https://classroom.google.com", self.base)
        original = self.page.goto
        self.goto = patch.object(self.page, "goto", side_effect=lambda url, **kw: original(rewrite(url), **kw))
        self.goto.start()
        self.addCleanup(self.goto.stop)

    def client(self):
        client = Mock()
        server = self.server

        def submission(_item):
            attachments = [{"youTubeVideo": {"id": video}} for video in server.videos]
            if server.created:
                attachments.append({"driveFile": {"id": "new-doc", "title": "ПР 1", "alternateLink": "doc"}})
            state = "TURNED_IN" if server.answer else "CREATED"
            return {"state": state, "assignmentSubmission": {"attachments": attachments},
                    "shortAnswerSubmission": {"answer": server.answer} if server.answer else {}}
        client.submission.side_effect = submission
        client.present_refs.side_effect = lambda item, refs: [
            ref for ref in refs if ref["id"] in server.videos]
        return client

    def test_section_parsing(self):
        lines = ["Ваша робота", "Приватні коментарі", "Викладач", "Текст", "Додати коментар для викладача (В)"]
        self.assertEqual(web.section(lines, web.PRIVATE_HEADING, web.PRIVATE_STOPS), ["Викладач", "Текст"])
        self.assertEqual(web.section(lines, "^Немає$", []), [])

    def test_private_comments_read_and_post(self):
        url = "https://classroom.google.com/work"
        self.assertEqual(web.read_private_comments(self.page, url, None), ["Викладач", "Додайте відео"])
        lines = web.post_private_comment(self.page, url, None, "Додав посилання на відео")
        self.assertEqual(self.server.comments, ["Додав посилання на відео"])
        self.assertIn("Додав посилання на відео", lines)

    def test_remove_youtube_attachment_from_sidebar(self):
        client = self.client()
        self.page.goto("https://classroom.google.com/work")
        worker = submit.BrowserSubmitter(self.page, client)
        with patch.object(submit, "state_directory", return_value=Path(self.scratch.name)):
            worker.remove_ref({}, {"kind": "youtube", "id": "dQw4w9WgXcQ", "title": "відео"})
        self.assertEqual(self.server.videos, [])

    def test_stream_posts_comments_and_class_comment(self):
        posts = web.stream_posts(self.page, "200", None)
        self.assertEqual(posts[0]["comments"], ["Студент", "Дякую"])
        result = web.post_stream_comment(self.page, "200", None, "Завтра пари не буде", "Зрозумів")
        self.assertTrue(result["posted"])
        self.assertIn("Зрозумів", self.page.get_by_role("main").inner_text())

    def test_short_answer_is_typed_and_confirmed(self):
        item = {"url": "https://classroom.google.com/work"}
        result = web.answer_question(self.page, self.client(), item, None, "42", choice=False)
        self.assertEqual(result, {"state": "TURNED_IN", "storedAnswer": "42"})

    def test_create_document_attaches_a_new_file(self):
        item = {"url": "https://classroom.google.com/work"}
        files = web.create_document(self.page, self.client(), item, None, "document")
        self.assertEqual(files, [{"id": "new-doc", "title": "ПР 1", "url": "doc"}])
        self.assertEqual(len(self.context.pages), 1)

    def test_people_links_and_invitations(self):
        people = web.course_people(self.page, "200", None)
        self.assertEqual(people, {"teachers": ["Іваненко Петро"], "classmates": 2})
        links = web.course_links(self.page, "200", None)
        self.assertEqual(links["meet"], "https://meet.google.com/abc-defg-hij")
        self.assertEqual(links["driveFolder"], "https://drive.google.com/drive/folders/FOLDER")
        self.assertEqual(web.invitations(self.page, None)[0]["course"], "Новий курс")
        web.join_course(self.page, None, course_name="Новий курс")
        self.assertEqual(self.server.joined, "invite")


# ------------------------------------------------------------------ MCP tools

class OverviewToolTests(unittest.TestCase):
    def setUp(self):
        self.scratch = tempfile.TemporaryDirectory()
        self.addCleanup(self.scratch.cleanup)
        self.patches = [patch.object(server_module, "api_session", fake_session),
                        patch.object(server_module.exporter, "pages", side_effect=fake_pages),
                        patch.object(server_module.submitter, "state_directory", return_value=Path(self.scratch.name))]
        for item in self.patches:
            item.start()
            self.addCleanup(item.stop)

    def test_deadlines_list_only_open_work(self):
        result = payload(call("list_deadlines", {"include_without_due_date": True}))
        self.assertEqual(result["deadlines"], [])
        self.assertEqual({entry["title"] for entry in result["withoutDueDate"]}, {"ПР 2"})

    def test_deadline_sorting_and_overdue(self):
        soon = datetime.now(timezone.utc) + timedelta(days=2)
        late = datetime.now(timezone.utc) - timedelta(days=1)
        works = [{"id": "a", "title": "Пізніше", "dueDate": {"year": soon.year, "month": soon.month, "day": soon.day}},
                 {"id": "b", "title": "Прострочено", "dueDate": {"year": late.year, "month": late.month, "day": late.day}}]
        subs = [{"courseWorkId": "a", "state": "CREATED"}, {"courseWorkId": "b", "state": "NEW"}]

        def pages(session, url, key, **filters):
            if url.endswith("/courses"):
                return iter([{"id": "1", "name": "Курс"}])
            return iter(subs if key == "studentSubmissions" else works if key == "courseWork" else [])
        with patch.object(server_module.exporter, "pages", side_effect=pages):
            result = payload(call("list_deadlines", {}))
            limited = payload(call("list_deadlines", {"days_ahead": 1}))
        self.assertEqual([entry["title"] for entry in result["deadlines"]], ["Прострочено", "Пізніше"])
        self.assertTrue(result["deadlines"][0]["overdue"])
        self.assertEqual([entry["title"] for entry in limited["deadlines"]], ["Прострочено"])

    def test_whats_new_baseline_then_changes_and_journal(self):
        with patch.object(server_module, "read_announcements", return_value=([], {"source": "api"})):
            first = payload(call("whats_new", {}))
            self.assertIn("baselineCreated", first)
            server_module.exporter.pages.side_effect = lambda session, url, key, **f: (
                iter([dict(row, assignedGrade=5, state="RETURNED") if row["courseWorkId"] == "1" else row
                      for row in fake_pages(session, url, key, **f)]) if key == "studentSubmissions"
                else fake_pages(session, url, key, **f))
            second = payload(call("whats_new", {}))
            history = payload(call("submission_history", {"course": "100", "assignment": "ПР 1"}))
        grades = [change for change in second["changes"] if change["change"] == "стан або оцінка"]
        self.assertTrue(grades)
        self.assertEqual(grades[0]["to"], {"state": "RETURNED", "grade": 5})
        self.assertEqual(history["recordedChanges"][0]["to"]["grade"], 5)

    def test_grades_summary(self):
        result = payload(call("grades_summary", {"course": "100"}))["courses"][0]
        self.assertEqual(result["earned"], 38)
        self.assertEqual(result["waiting"], 1)
        self.assertEqual(result["notTurnedIn"], 1)

    def test_topic_filter_and_topics(self):
        def pages(session, url, key, **filters):
            if key == "topic":
                return iter([{"topicId": "t1", "name": "Тема 1"}])
            rows = fake_pages(session, url, key, **filters)
            return iter([dict(row, topicId="t1") if row.get("id") == "1" else row for row in rows]) \
                if key == "courseWork" else rows
        with patch.object(server_module.exporter, "pages", side_effect=pages):
            filtered = payload(call("list_assignments", {"course": "100", "topic": "тема"}))
            topics = payload(call("list_topics", {"course": "100"}))
        self.assertEqual([work["title"] for work in filtered["assignments"]], ["ПР 1"])
        self.assertEqual(topics["topics"][0]["assignments"], 1)

    def test_write_tools_only_describe_without_confirm(self):
        with patch.object(server_module, "browser_page") as browser:
            result = payload(call("post_private_comment", {"course": "100", "assignment": "ПР 2", "text": "Привіт",
                                                           "account": "student@example.com"}))
            joined = payload(call("join_course", {"code": "abc123", "account": "student@example.com"}))
        self.assertEqual(result["action"], "CHECK_ONLY")
        self.assertEqual(joined["action"], "CHECK_ONLY")
        browser.assert_not_called()

    def test_unsubmit_and_remove_build_edit_manifests(self):
        plan = {"items": [{"course": "Бази даних", "title": "ПР 1", "stateAtPreparation": "TURNED_IN", "files": []}]}
        with patch.object(server_module.submitter, "prepare_plan", return_value=plan) as prepare, \
                patch.object(server_module, "start_in_thread", return_value="c" * 32):
            call("unsubmit_assignment", {"course": "100", "assignment": "ПР 1", "account": "student@example.com"})
            first = json.loads(Path(prepare.call_args.args[0]).read_text(encoding="utf-8"))
            call("remove_attachment", {"course": "100", "assignment": "ПР 1", "attachments": ["Звіт.pdf"],
                                       "turn_in_again": False, "account": "student@example.com"})
            second = json.loads(Path(prepare.call_args.args[0]).read_text(encoding="utf-8"))
        self.assertTrue(first["courses"][0]["assignments"][0]["reclaimOnly"])
        removal = second["courses"][0]["assignments"][0]
        self.assertEqual(removal["remove"], ["Звіт.pdf"])
        self.assertFalse(removal["turnInAfter"])


if __name__ == "__main__":
    unittest.main()
