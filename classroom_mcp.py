"""MCP server for Google Classroom: courses, assignments, grades, announcements, export and submission.

Reading goes through the official Classroom and Drive APIs. Submitting files goes through a
headless browser profile, because the Classroom API only lets the Cloud project that created an
assignment change a student's work. Run `python classroom_export.py list` once in a terminal to
sign in before starting the server.
"""
import contextlib
import functools
import hashlib
import json
import os
import re
import sys
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Literal
from urllib.parse import quote

from google.auth.exceptions import GoogleAuthError
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import BaseModel, Field
from requests import RequestException

import classroom_browser as web
import classroom_export as exporter
import classroom_submit as submitter
from classroom_announcements import read_announcements


INSTRUCTIONS = """Google Classroom of the signed-in student.
Resolve a course or assignment by ID, exact title, or a unique part of the title.
Tools that change something (submit_*, unsubmit_assignment, remove_attachment, post_private_comment,
post_class_comment, answer_question, create_document, join_course) do nothing with confirm=false except
check and describe the action. Show that to the user and call again with confirm=true only after the
user explicitly agrees. Never post comments or answers the user did not write or approve word for word.
If a tool reports that sign-in is required, tell the user which command to run; never ask for passwords."""

READ = ToolAnnotations(read_only_hint=True, open_world_hint=True)
PENDING = {"NEW", "CREATED", "RECLAIMED_BY_STUDENT"}

server = MCPServer(name="google-classroom", instructions=INSTRUCTIONS)


def tool_errors(function):
    """Turn expected failures into readable tool errors instead of stack traces."""
    @functools.wraps(function)
    def wrapper(*args, **kwargs):
        try:
            return function(*args, **kwargs)
        except ToolError:
            raise
        except exporter.AuthenticationRequired as error:
            raise ToolError("Потрібен вхід до Google API. Один раз виконайте в терміналі: "
                            "python classroom_export.py list") from error
        except submitter.LoginRequired as error:
            raise ToolError(f"{error} Викличте open_browser_login, увійдіть у вікні й закрийте його.") from error
        except GoogleAuthError as error:
            raise ToolError(f"Помилка входу Google ({type(error).__name__}). "
                            "Виконайте: python classroom_export.py --login-again list") from error
        except (exporter.ExportError, submitter.SubmissionError, OSError, ValueError) as error:
            raise ToolError(str(error)) from error
        except RequestException as error:
            raise ToolError(exporter.error_summary(error)) from error
    return wrapper


@contextlib.contextmanager
def api_session():
    credentials = exporter.authorize(exporter.DEFAULT_CREDENTIALS, False, interactive=False)
    with exporter.open_session(credentials) as session:
        yield session


def resolve(items, selector, label, key="name"):
    """ID, exact title, case-insensitive title, then a unique case-insensitive substring."""
    selector = selector.strip()
    for test in (lambda item: item["id"] == selector,
                 lambda item: item.get(key) == selector,
                 lambda item: (item.get(key) or "").casefold() == selector.casefold(),
                 lambda item: selector.casefold() in (item.get(key) or "").casefold()):
        matches = [item for item in items if test(item)]
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            names = "; ".join(f"{item['id']}: {item.get(key)}" for item in matches[:10])
            raise ToolError(f"Під «{selector}» підходить кілька записів ({label}). Уточніть: {names}")
    raise ToolError(f"Не знайдено ({label}): {selector}")


def find_course(session, selector):
    return resolve(list(exporter.pages(session, exporter.CLASSROOM, "courses")), selector, "курс")


def course_url(course):
    return f"{exporter.CLASSROOM}/{quote(course['id'], safe='')}"


def due(work):
    date = work.get("dueDate")
    if not date:
        return None
    time = work.get("dueTime", {})
    return (f"{date['year']:04d}-{date['month']:02d}-{date['day']:02d}"
            f"T{time.get('hours', 0):02d}:{time.get('minutes', 0):02d}Z")


def material_summary(material):
    """Course materials wrap the file as driveFile.driveFile; submission attachments do not."""
    if "driveFile" in material:
        drive = material["driveFile"]
        drive = drive.get("driveFile", drive)
        return {"type": "driveFile", "title": drive.get("title"), "url": drive.get("alternateLink")}
    if "youTubeVideo" in material:
        material = {"youtubeVideo": material["youTubeVideo"]}
    title, url = exporter.link_details(material)
    return {"type": next(iter(material), "unknown"), "title": title, "url": url}


def topic_matches(name, selector):
    return bool(name) and (name == selector or selector.casefold() in name.casefold())


def submission_summary(submission):
    if not submission:
        return None
    attachments = submission.get("assignmentSubmission", {}).get("attachments", [])
    return {
        "state": submission.get("state"),
        "late": submission.get("late", False),
        "assignedGrade": submission.get("assignedGrade"),
        "draftGrade": submission.get("draftGrade"),
        "updated": submission.get("updateTime"),
        "attachments": [material_summary(item) for item in attachments],
    }


def my_submissions(session, course):
    rows = exporter.pages(session, f"{course_url(course)}/courseWork/-/studentSubmissions",
                          "studentSubmissions", userId="me")
    return {row["courseWorkId"]: row for row in rows}


def work_summary(work, submission, topics):
    return {
        "id": work["id"],
        "title": work["title"],
        "topic": topics.get(work.get("topicId")),
        "type": work.get("workType"),
        "due": due(work),
        "maxPoints": work.get("maxPoints"),
        "url": work.get("alternateLink"),
        "submission": submission_summary(submission),
    }


@server.tool(annotations=READ)
@tool_errors
def list_courses(include_archived: bool = False) -> list[dict]:
    """List the student's Classroom courses with their IDs."""
    with api_session() as session:
        filters = {} if include_archived else {"courseStates": "ACTIVE"}
        return [{"id": course["id"], "name": course["name"], "section": course.get("section"),
                 "state": course.get("courseState"), "url": course.get("alternateLink")}
                for course in exporter.pages(session, exporter.CLASSROOM, "courses", **filters)]


@server.tool(annotations=READ)
@tool_errors
def list_assignments(course: str,
                     status: Literal["all", "pending", "turned_in", "graded"] = "all",
                     topic: str | None = None) -> dict:
    """List published assignments of a course with due dates, the student's submission state and grades.

    status: pending = not turned in yet, turned_in = waiting for the teacher, graded = returned or graded.
    topic: optional topic name (or unique part of it) to show only that topic.
    """
    with api_session() as session:
        selected = find_course(session, course)
        base = course_url(selected)
        topics = {topic["topicId"]: topic["name"] for topic in exporter.pages(session, f"{base}/topics", "topic")}
        submissions = my_submissions(session, selected)
        works = exporter.pages(session, f"{base}/courseWork", "courseWork", courseWorkStates="PUBLISHED")
        result = []
        for work in works:
            submission = submissions.get(work["id"])
            state = (submission or {}).get("state")
            graded = state == "RETURNED" or (submission or {}).get("assignedGrade") is not None
            if (status == "pending" and state not in PENDING) or (status == "turned_in" and state != "TURNED_IN") \
                    or (status == "graded" and not graded):
                continue
            if topic and not topic_matches(topics.get(work.get("topicId")), topic):
                continue
            result.append(work_summary(work, submission, topics))
        return {"course": selected["name"], "courseId": selected["id"], "assignments": result}


@server.tool(annotations=READ)
@tool_errors
def get_assignment(course: str, assignment: str) -> dict:
    """Full text of one assignment, its attached materials and the student's current submission."""
    with api_session() as session:
        selected = find_course(session, course)
        base = course_url(selected)
        works = list(exporter.pages(session, f"{base}/courseWork", "courseWork", courseWorkStates="PUBLISHED"))
        work = resolve(works, assignment, "завдання", key="title")
        topics = {topic["topicId"]: topic["name"] for topic in exporter.pages(session, f"{base}/topics", "topic")}
        submissions = list(exporter.pages(session, f"{base}/courseWork/{quote(work['id'], safe='')}/studentSubmissions",
                                          "studentSubmissions", userId="me"))
        summary = work_summary(work, submissions[0] if submissions else None, topics)
        summary.update(description=work.get("description", ""),
                       materials=[material_summary(item) for item in work.get("materials", [])])
        return summary


@server.tool(annotations=READ)
@tool_errors
def list_course_materials(course: str, topic: str | None = None) -> dict:
    """List published course materials (lectures, guides, links) with their descriptions and attachments.

    topic: optional topic name (or unique part of it) to show only that topic.
    """
    with api_session() as session:
        selected = find_course(session, course)
        base = course_url(selected)
        topics = {topic["topicId"]: topic["name"] for topic in exporter.pages(session, f"{base}/topics", "topic")}
        rows = exporter.pages(session, f"{base}/courseWorkMaterials", "courseWorkMaterial",
                              courseWorkMaterialStates="PUBLISHED")
        return {"course": selected["name"], "materials": [
            {"id": row["id"], "title": row["title"], "topic": topics.get(row.get("topicId")),
             "description": row.get("description", ""), "url": row.get("alternateLink"),
             "attachments": [material_summary(item) for item in row.get("materials", [])]}
            for row in rows if not topic or topic_matches(topics.get(row.get("topicId")), topic)]}


@server.tool(annotations=READ)
@tool_errors
def list_announcements(course: str, limit: int = 20) -> dict:
    """Latest teacher announcements of a course, newest first.

    Uses the API; if the university blocks that permission, reads the course stream through the
    signed-in headless browser profile instead.
    """
    with api_session() as session:
        selected = find_course(session, course)
        rows, metadata = read_announcements(session, selected["id"], os.environ.get("CLASSROOM_ACCOUNT"))
    rows = sorted(rows, key=lambda row: row.get("creationTime", ""), reverse=True)
    return {"course": selected["name"], "source": metadata["source"], "announcements": [
        {"posted": row.get("creationTime") or row.get("displayTime"), "updated": row.get("updateTime"),
         "author": row.get("author"), "text": row.get("text", ""), "url": row.get("alternateLink"),
         "attachments": [material_summary(item) for item in row.get("materials", [])]}
        for row in rows[:max(1, limit)]]}


@server.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=True))
@tool_errors
def export_course(course: str, output_dir: str | None = None) -> dict:
    """Download a whole course to a local folder: topics, assignments, materials, announcements and files.

    Google Docs, Sheets, Slides and Drawings are converted to DOCX, XLSX, PPTX and PDF.
    output_dir must be an absolute path; by default CLASSROOM_EXPORT_DIR or ~/classroom-exports.
    """
    output = Path(output_dir) if output_dir else exporter.DEFAULT_OUTPUT
    if not output.is_absolute():
        raise ToolError("output_dir має бути абсолютним шляхом.")
    with api_session() as session:
        selected = find_course(session, course)
        folder, posts, warnings = exporter.export_course(session, selected, output)
    return {"folder": str(folder), "items": posts, "warnings": warnings,
            "warningsFile": str(folder / "export-warnings.txt") if warnings else None}


def account_for(account):
    account = account or os.environ.get("CLASSROOM_ACCOUNT")
    if not account:
        raise ToolError("Вкажіть account (адресу навчального акаунта) або змінну CLASSROOM_ACCOUNT.")
    return account


@server.tool(annotations=ToolAnnotations(read_only_hint=True, open_world_hint=True))
@tool_errors
def check_browser_login(account: str | None = None) -> dict:
    """Check, without opening a window, that the headless browser profile is signed in to this account."""
    try:
        submitter.check_browser_login(account_for(account))
    except submitter.LoginRequired as error:
        return {"status": "AUTH_REQUIRED", "detail": str(error),
                "next": "Викличте open_browser_login, увійдіть у вікні й закрийте його."}
    return {"status": "READY"}


@server.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=True))
@tool_errors
def open_browser_login() -> dict:
    """Open a visible browser window with the tool's own profile so the user can sign in to Classroom once.

    Only call this when the user agrees. The user types the password; close the window afterwards.
    """
    submitter.open_login_window()
    return {"status": "WINDOW_OPENED",
            "next": "Користувач входить у вікні та закриває його, потім check_browser_login."}


Mode = Literal["turn_in", "add_files", "replace_files", "mark_done", "unsubmit", "remove_attachments"]
MODE_FLAGS = {"add_files": "addAttachments", "replace_files": "replaceFiles", "mark_done": "markAsDone"}


class SubmissionItem(BaseModel):
    """One assignment in a batch submission."""
    course: str = Field(description="Course ID, title or a unique part of the title.")
    assignment: str = Field(description="Assignment ID, title or a unique part of the title.")
    files: list[str] = Field(default_factory=list,
                             description="Absolute file paths, up to 20 (none for mark_done).")
    links: list[str] = Field(default_factory=list,
                             description="https links to attach, e.g. unlisted YouTube videos (none for mark_done).")
    mode: Mode = "turn_in"
    remove: list[str] = Field(default_factory=list,
                              description="remove_attachments: attachment titles, Drive IDs or URLs to remove.")
    turn_in_again: bool = Field(True, description="remove_attachments: turn the work in again afterwards.")


def checked_paths(files, mode, links=()):
    paths = [Path(item) for item in files]
    if mode in {"unsubmit", "remove_attachments"}:
        if paths or links:
            raise ToolError(f"Для {mode} списки files і links мають бути порожніми.")
        return []
    if mode == "mark_done" and (paths or links):
        raise ToolError("Для mark_done списки files і links мають бути порожніми.")
    if mode == "replace_files" and links:
        raise ToolError("replace_files замінює лише файли; посилання додаються режимом add_files або turn_in.")
    if mode != "mark_done" and (len(paths) > 20 or not (paths or links)):
        raise ToolError("Потрібно до 20 файлів або хоча б одне посилання на завдання.")
    try:
        submitter.validate_links(list(links))
    except submitter.SubmissionError as error:
        raise ToolError(str(error)) from error
    for path in paths:
        if not path.is_absolute():
            raise ToolError(f"Потрібен абсолютний шлях: {path}")
        if not path.is_file():
            raise ToolError(f"Файл не знайдено: {path}")
    return [str(path.resolve()) for path in paths]


def run_job(plan_path, identity, check_only):
    try:
        credentials = exporter.authorize(exporter.DEFAULT_CREDENTIALS, False, interactive=False)
        with exporter.open_session(credentials) as session:
            submitter.process_plan(SimpleNamespace(plan=plan_path, job_id=identity, check_only=check_only, limit=None),
                                   submitter.ClassroomClient(session))
    except Exception as error:
        # process_plan records its own failures; this covers errors before it starts.
        status = json.loads(submitter.job_path(identity).read_text(encoding="utf-8"))
        if status.get("status") in {"STARTING", "RUNNING"}:
            auth = isinstance(error, (exporter.AuthenticationRequired, submitter.LoginRequired))
            status.update(status="AUTH_REQUIRED" if auth else "FAILED",
                          error=str(error).splitlines()[0][:500] if str(error) else type(error).__name__)
            submitter.atomic_json(submitter.job_path(identity), status)


def start_in_thread(plan_path, check_only):
    """Run the plan inside the server process.

    MCP clients on Windows put the server in a job object that kills child processes, so a
    separate background process would not survive. The job lives as long as the client session;
    an interrupted job is reported as INTERRUPTED and can simply be started again.
    """
    identity = uuid.uuid4().hex
    submitter.atomic_json(submitter.job_path(identity), {
        "id": identity, "status": "STARTING", "plan": str(plan_path), "checkOnly": check_only,
        "runnerPid": os.getpid(), "results": []})
    threading.Thread(target=run_job, args=(plan_path, identity, check_only),
                     name=f"submission-{identity}", daemon=True).start()
    return identity


def plan_and_start(items, confirm, account):
    """Resolve every item through the API, write one plan and start one background job."""
    account = account_for(account)
    if not items:
        raise ToolError("Список завдань порожній.")
    prepared = [(item, checked_paths(item.files, item.mode, item.links)) for item in items]
    with api_session() as session:
        courses = list(exporter.pages(session, exporter.CLASSROOM, "courses"))
        batches, works_by_course, seen = {}, {}, set()
        for item, paths in prepared:
            selected = resolve(courses, item.course, "курс")
            if selected["id"] not in works_by_course:
                works_by_course[selected["id"]] = list(exporter.pages(
                    session, f"{course_url(selected)}/courseWork", "courseWork", courseWorkStates="PUBLISHED"))
            work = resolve(works_by_course[selected["id"]], item.assignment, "завдання", key="title")
            if (selected["id"], work["id"]) in seen:
                raise ToolError(f"Завдання повторюється у списку: {work['title']}")
            seen.add((selected["id"], work["id"]))
            mapping = {"title": work["title"], "files": paths, **({"links": item.links} if item.links else {})}
            if item.mode in MODE_FLAGS:
                mapping[MODE_FLAGS[item.mode]] = True
            if item.mode == "unsubmit":
                mapping["reclaimOnly"] = True
            if item.mode == "remove_attachments":
                if not item.remove:
                    raise ToolError("Для remove_attachments вкажіть хоча б одне вкладення в remove.")
                mapping.update(remove=item.remove, turnInAfter=item.turn_in_again)
            batches.setdefault(selected["id"], {"course": selected["id"], "assignments": []})["assignments"].append(mapping)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S-%f")
        plans = submitter.state_directory() / "plans"
        manifest = plans / f"{stamp}-manifest.json"
        submitter.atomic_json(manifest, {"account": account, "courses": list(batches.values())})
        plan_path = plans / f"{stamp}-plan.json"
        plan = submitter.prepare_plan(manifest, plan_path, submitter.ClassroomClient(session))
    job = start_in_thread(plan_path, check_only=not confirm)
    return {"jobId": job, "action": "SUBMIT" if confirm else "CHECK_ONLY",
            "items": [{"course": entry["course"], "assignment": entry["title"],
                       "stateBefore": entry["stateAtPreparation"],
                       "files": [record["name"] for record in entry["files"]],
                       "links": entry.get("links", []),
                       "removes": [ref.get("title") or ref["id"] for ref in entry.get("removeAttachments", [])],
                       "unsubmit": entry.get("reclaimOnly", False),
                       "replaces": [old["title"] for old in entry.get("replaceAttachments", [])]}
                      for entry in plan["items"]],
            "next": "Викличте submission_status з цим jobId через 10-30 секунд."}


SUBMIT = ToolAnnotations(read_only_hint=False, destructive_hint=True, idempotent_hint=True, open_world_hint=True)


@server.tool(annotations=SUBMIT)
@tool_errors
def submit_assignment(course: str, assignment: str, files: list[str] | None = None, mode: Mode = "turn_in",
                      confirm: bool = False, account: str | None = None, links: list[str] | None = None) -> dict:
    """Attach local files and/or links to an assignment and turn it in, in a background headless browser.

    files: absolute paths, up to 20 files. links: https addresses such as unlisted YouTube videos;
    Classroom shows YouTube links as video attachments. Both are empty for mark_done.
    mode: turn_in = attach and turn in; add_files = unsubmit a turned-in work, add only the missing
    files and links and turn it in again (nothing is removed); replace_files = remove the attached files that
    have the same names as the new ones but different content, attach the new versions and turn in
    again (DOCX, PDF, ZIP, PPTX only); mark_done = turn in without files.
    confirm=false only checks access and files. Use confirm=true only after the user agrees.
    Returns a job ID; poll submission_status for the result.
    """
    return plan_and_start([SubmissionItem(course=course, assignment=assignment, files=files or [],
                                          links=links or [], mode=mode)], confirm, account)


@server.tool(annotations=SUBMIT)
@tool_errors
def submit_batch(items: list[SubmissionItem], confirm: bool = False, account: str | None = None) -> dict:
    """Submit several assignments, possibly from different courses, in one background job.

    Every item has the same fields and modes as submit_assignment. All assignments and files are
    checked before anything is uploaded; already turned-in work is skipped. confirm=false only checks.
    """
    return plan_and_start(items, confirm, account)


@server.tool(annotations=READ)
@tool_errors
def submission_status(job_id: str) -> dict:
    """Status of a background submission job: STARTING, RUNNING, COMPLETE, FAILED, AUTH_REQUIRED or
    INTERRUPTED (the process stopped mid-way; starting the same submission again continues safely).

    Each result is READY (check passed), TURNED_IN or ALREADY_SUBMITTED.
    """
    path = submitter.job_path(job_id)
    if not path.exists():
        raise ToolError("Такого запуску немає.")
    status = submitter.read_job(job_id)
    if status.get("status") == "FAILED":
        log = path.with_suffix(".log")
        if log.exists():
            status["logTail"] = log.read_text(encoding="utf-8", errors="replace")[-2000:]
    return status


@server.tool(annotations=READ)
@tool_errors
def recent_submissions(limit: int = 10) -> list[dict]:
    """Latest background submission jobs, newest first, with their status and results."""
    jobs = submitter.state_directory() / "jobs"
    paths = sorted((path for path in jobs.glob("*.json") if len(path.stem) == 32),
                   key=lambda path: path.stat().st_mtime, reverse=True) if jobs.is_dir() else []
    result = []
    for path in paths[:max(1, limit)]:
        try:
            status = submitter.read_job(path.stem)
        except (OSError, ValueError, submitter.SubmissionError):
            continue
        result.append({"jobId": status.get("id", path.stem), "status": status.get("status"),
                       "checkOnly": status.get("checkOnly"), "error": status.get("error"),
                       "updated": datetime.fromtimestamp(path.stat().st_mtime, timezone.utc).isoformat(),
                       "results": [{key: entry.get(key) for key in ("course", "title", "status")}
                                   for entry in status.get("results", [])]})
    return result


@server.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=True))
@tool_errors
def save_course_snapshot(course: str, output_file: str) -> dict:
    """Save everything about a course as one JSON file, without downloading attachments.

    The file holds the course, topics, all published assignments with the student's own submission,
    course materials and announcements. Useful for audits across many assignments.
    output_file must be an absolute path to a .json file.
    """
    target = Path(output_file)
    if not target.is_absolute() or target.suffix.lower() != ".json":
        raise ToolError("output_file має бути абсолютним шляхом до файла .json.")
    with api_session() as session:
        selected = find_course(session, course)
        base = course_url(selected)
        submissions = my_submissions(session, selected)
        works = list(exporter.pages(session, f"{base}/courseWork", "courseWork", courseWorkStates="PUBLISHED"))
        for work in works:
            work["mySubmission"] = submissions.get(work["id"])
        snapshot = {
            "capturedAt": datetime.now(timezone.utc).isoformat(),
            "course": selected,
            "topics": list(exporter.pages(session, f"{base}/topics", "topic")),
            "courseWork": works,
            "courseWorkMaterials": list(exporter.pages(session, f"{base}/courseWorkMaterials", "courseWorkMaterial",
                                                       courseWorkMaterialStates="PUBLISHED")),
        }
        snapshot["announcements"], snapshot["announcementExport"] = read_announcements(
            session, selected["id"], os.environ.get("CLASSROOM_ACCOUNT"))
    submitter.atomic_json(target, snapshot)
    states = {}
    for work in works:
        state = (work["mySubmission"] or {}).get("state", "NONE")
        states[state] = states.get(state, 0) + 1
    return {"file": str(target), "course": selected["name"], "assignments": len(works),
            "submissionStates": states, "materials": len(snapshot["courseWorkMaterials"]),
            "announcements": len(snapshot["announcements"])}


# ---------------------------------------------------------------- overview tools

def due_moment(work):
    date = work.get("dueDate")
    if not date:
        return None
    time_of_day = work.get("dueTime", {})
    return datetime(date["year"], date["month"], date["day"], time_of_day.get("hours", 23),
                    time_of_day.get("minutes", 59), tzinfo=timezone.utc)


def active_courses(session):
    return list(exporter.pages(session, exporter.CLASSROOM, "courses", courseStates="ACTIVE"))


@server.tool(annotations=READ)
@tool_errors
def list_deadlines(days_ahead: int | None = None, include_without_due_date: bool = False) -> dict:
    """Work that is not turned in yet across all active courses, overdue first, then by due date.

    days_ahead limits the list to work due within that many days (overdue work is always shown).
    include_without_due_date also lists open work that has no due date.
    """
    now = datetime.now(timezone.utc)
    due, undated = [], []
    with api_session() as session:
        for course in active_courses(session):
            submissions = my_submissions(session, course)
            for work in exporter.pages(session, f"{course_url(course)}/courseWork", "courseWork",
                                       courseWorkStates="PUBLISHED"):
                submission = submissions.get(work["id"]) or {}
                if submission.get("state") not in PENDING:
                    continue
                entry = {"course": course["name"], "title": work["title"], "state": submission.get("state"),
                         "maxPoints": work.get("maxPoints"), "url": work.get("alternateLink")}
                moment = due_moment(work)
                if moment is None:
                    undated.append(entry)
                    continue
                left = (moment - now).total_seconds() / 86400
                if days_ahead is not None and left > days_ahead:
                    continue
                entry.update(due=moment.isoformat(), overdue=left < 0, daysLeft=round(left, 1))
                due.append(entry)
    due.sort(key=lambda entry: entry["due"])
    result = {"checkedAt": now.isoformat(), "deadlines": due}
    if include_without_due_date:
        result["withoutDueDate"] = undated
    return result


def journal_directory():
    path = submitter.state_directory() / "journal"
    path.mkdir(parents=True, exist_ok=True)
    return path


def digest(text):
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()[:16]


def collect_state(session, include_announcements):
    state = {}
    for course in active_courses(session):
        base = course_url(course)
        submissions = my_submissions(session, course)
        works = {}
        for work in exporter.pages(session, f"{base}/courseWork", "courseWork", courseWorkStates="PUBLISHED"):
            submission = submissions.get(work["id"]) or {}
            works[work["id"]] = {"title": work["title"], "due": due(work), "description": digest(work.get("description")),
                                 "maxPoints": work.get("maxPoints"), "state": submission.get("state"),
                                 "grade": submission.get("assignedGrade"), "url": work.get("alternateLink")}
        materials = {row["id"]: {"title": row["title"], "updated": row.get("updateTime"), "url": row.get("alternateLink")}
                     for row in exporter.pages(session, f"{base}/courseWorkMaterials", "courseWorkMaterial",
                                               courseWorkMaterialStates="PUBLISHED")}
        announcements = {}
        if include_announcements:
            rows, _ = read_announcements(session, course["id"], os.environ.get("CLASSROOM_ACCOUNT"))
            for row in rows:
                key = row.get("id") or digest(row.get("text"))
                announcements[key] = {"text": (row.get("text") or "")[:400], "updated": row.get("updateTime"),
                                      "url": row.get("alternateLink")}
        state[course["id"]] = {"name": course["name"], "works": works, "materials": materials,
                               "announcements": announcements, "withAnnouncements": include_announcements}
    return state


def compare_states(old, new):
    changes, events = [], []
    for course_id, course in new.items():
        before = old.get(course_id)
        if before is None:
            changes.append({"course": course["name"], "change": "новий курс"})
            continue
        for work_id, work in course["works"].items():
            previous = before["works"].get(work_id)
            entry = {"course": course["name"], "title": work["title"], "url": work["url"]}
            if previous is None:
                changes.append({**entry, "change": "нове завдання", "due": work["due"]})
                continue
            for field, label in (("title", "назва"), ("due", "дедлайн"), ("description", "опис"),
                                 ("maxPoints", "максимум балів")):
                if work[field] != previous[field]:
                    detail = {} if field == "description" else {"from": previous[field], "to": work[field]}
                    changes.append({**entry, "change": f"змінено: {label}", **detail})
            if work["state"] != previous["state"] or work["grade"] != previous["grade"]:
                change = {**entry, "change": "стан або оцінка",
                          "from": {"state": previous["state"], "grade": previous["grade"]},
                          "to": {"state": work["state"], "grade": work["grade"]}}
                changes.append(change)
                events.append({"courseId": course_id, "courseWorkId": work_id, **change})
        for work_id, work in before["works"].items():
            if work_id not in course["works"]:
                changes.append({"course": course["name"], "title": work["title"], "change": "завдання прибрано"})
        for material_id, material in course["materials"].items():
            previous = before["materials"].get(material_id)
            if previous is None or previous["updated"] != material["updated"]:
                changes.append({"course": course["name"], "title": material["title"], "url": material["url"],
                                "change": "новий матеріал" if previous is None else "матеріал оновлено"})
        if course["withAnnouncements"] and before.get("withAnnouncements"):
            for key, announcement in course["announcements"].items():
                previous = before["announcements"].get(key)
                if previous is None or previous["updated"] != announcement["updated"]:
                    changes.append({"course": course["name"], "text": announcement["text"], "url": announcement["url"],
                                    "change": "нове оголошення" if previous is None else "оголошення змінено"})
    return changes, events


@server.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=True))
@tool_errors
def whats_new(include_announcements: bool = True, save: bool = True) -> dict:
    """What changed in all active courses since the previous call: new or edited assignments, changed
    due dates, new grades or returned work, new or updated materials and announcements.

    The first call stores a baseline. Grade and state changes are also written to a local journal that
    submission_history shows later. save=false compares without moving the baseline.
    """
    folder = journal_directory()
    snapshot_path = folder / "snapshot.json"
    now = datetime.now(timezone.utc).isoformat()
    with api_session() as session:
        state = collect_state(session, include_announcements)
    previous = json.loads(snapshot_path.read_text(encoding="utf-8")) if snapshot_path.exists() else None
    if previous is None:
        changes, events = [], []
    else:
        changes, events = compare_states(previous["courses"], state)
    if save:
        submitter.atomic_json(snapshot_path, {"capturedAt": now, "courses": state})
        if events:
            with (folder / "events.jsonl").open("a", encoding="utf-8") as stream:
                for event in events:
                    stream.write(json.dumps({"at": now, **event}, ensure_ascii=False) + "\n")
    if previous is None:
        return {"baselineCreated": now, "courses": len(state),
                "note": "Перший знімок збережено; наступний виклик покаже зміни від цього моменту."}
    return {"since": previous["capturedAt"], "checkedAt": now, "changes": changes}


@server.tool(annotations=READ)
@tool_errors
def grades_summary(course: str | None = None) -> dict:
    """Points received per course: graded work, sum of grades against the sum of maximum points,
    and how many works are still waiting for a grade or are not turned in."""
    with api_session() as session:
        courses = [find_course(session, course)] if course else active_courses(session)
        result = []
        for selected in courses:
            submissions = my_submissions(session, selected)
            row = {"course": selected["name"], "earned": 0.0, "maxOfGraded": 0.0, "graded": [], "waiting": 0,
                   "notTurnedIn": 0}
            for work in exporter.pages(session, f"{course_url(selected)}/courseWork", "courseWork",
                                       courseWorkStates="PUBLISHED"):
                submission = submissions.get(work["id"]) or {}
                grade = submission.get("assignedGrade")
                if grade is not None:
                    row["earned"] += grade
                    row["maxOfGraded"] += work.get("maxPoints") or 0
                    row["graded"].append({"title": work["title"], "grade": grade, "maxPoints": work.get("maxPoints")})
                elif submission.get("state") == "TURNED_IN":
                    row["waiting"] += 1
                elif submission.get("state") in PENDING:
                    row["notTurnedIn"] += 1
            result.append(row)
    return {"courses": result}


@server.tool(annotations=READ)
@tool_errors
def submission_history(course: str, assignment: str) -> dict:
    """What is known about one work over time: creation, last change, lateness, grade with rubric
    grades if the teacher used a rubric, and the grade/state changes recorded by whats_new.

    The Classroom API does not give students the full submission history, so earlier changes are
    only those whats_new has seen.
    """
    with api_session() as session:
        selected = find_course(session, course)
        base = course_url(selected)
        works = list(exporter.pages(session, f"{base}/courseWork", "courseWork", courseWorkStates="PUBLISHED"))
        work = resolve(works, assignment, "завдання", key="title")
        rows = list(exporter.pages(session, f"{base}/courseWork/{quote(work['id'], safe='')}/studentSubmissions",
                                   "studentSubmissions", userId="me"))
        submission = rows[0] if rows else {}
        rubric = None
        try:
            rubric = exporter.read_json(session, f"{base}/courseWork/{quote(work['id'], safe='')}/rubrics").get("rubrics")
        except Exception:  # rubrics are optional; a missing permission must not hide the rest
            rubric = None
    journal = journal_directory() / "events.jsonl"
    recorded = []
    if journal.exists():
        for line in journal.read_text(encoding="utf-8").splitlines():
            event = json.loads(line)
            if event.get("courseWorkId") == work["id"]:
                recorded.append({key: event.get(key) for key in ("at", "from", "to")})
    return {"course": selected["name"], "title": work["title"], "maxPoints": work.get("maxPoints"), "due": due(work),
            "state": submission.get("state"), "late": submission.get("late", False),
            "assignedGrade": submission.get("assignedGrade"), "created": submission.get("creationTime"),
            "lastChange": submission.get("updateTime"),
            "rubricGrades": submission.get("assignedRubricGrades"), "rubric": rubric or None,
            "history": submission.get("submissionHistory") or None, "recordedChanges": recorded,
            "attachments": [material_summary(item)
                            for item in submission.get("assignmentSubmission", {}).get("attachments", [])]}


@server.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=True))
@tool_errors
def download_assignment_files(course: str, assignment: str, output_dir: str, include_my_work: bool = True) -> dict:
    """Download the teacher's attachments of one assignment (and, by default, the student's own
    attached files) into output_dir. Google Docs become DOCX/XLSX/PPTX, links are saved as .txt."""
    target = Path(output_dir)
    if not target.is_absolute():
        raise ToolError("output_dir має бути абсолютним шляхом.")
    with api_session() as session:
        selected = find_course(session, course)
        base = course_url(selected)
        works = list(exporter.pages(session, f"{base}/courseWork", "courseWork", courseWorkStates="PUBLISHED"))
        work = resolve(works, assignment, "завдання", key="title")
        folder = target / exporter.safe_name(work["title"], "Завдання")
        folder.mkdir(parents=True, exist_ok=True)
        used, problems = {item.name.casefold() for item in folder.iterdir()}, []
        if work.get("description"):
            (folder / exporter.take_name(used, "Опис", "Опис", ".txt")).write_text(work["description"], encoding="utf-8")
        for material in work.get("materials", []):
            problem = exporter.save_material(session, folder, used, material, work.get("alternateLink"))
            if problem:
                problems.append(problem)
        mine = 0
        if include_my_work:
            own = folder / "Моя робота"
            own.mkdir(exist_ok=True)
            own_used = {item.name.casefold() for item in own.iterdir()}
            rows = list(exporter.pages(session, f"{base}/courseWork/{quote(work['id'], safe='')}/studentSubmissions",
                                       "studentSubmissions", userId="me"))
            for attachment in (rows[0].get("assignmentSubmission", {}).get("attachments", []) if rows else []):
                material = ({"driveFile": {"driveFile": attachment["driveFile"]}} if "driveFile" in attachment
                            else {("youtubeVideo" if "youTubeVideo" in attachment else key): value
                                  for key, value in attachment.items()})
                problem = exporter.save_material(session, own, own_used, material, work.get("alternateLink"))
                mine += 1
                if problem:
                    problems.append(problem)
    files = sorted(str(path.relative_to(folder)) for path in folder.rglob("*") if path.is_file())
    return {"folder": str(folder), "files": files, "myAttachments": mine, "problems": problems}


@server.tool(annotations=READ)
@tool_errors
def list_topics(course: str) -> dict:
    """Topics of a course with how many assignments and materials each holds."""
    with api_session() as session:
        selected = find_course(session, course)
        base = course_url(selected)
        topics = list(exporter.pages(session, f"{base}/topics", "topic"))
        counts = {}
        for kind, url, key, state_key in (("assignments", "courseWork", "courseWork", "courseWorkStates"),
                                          ("materials", "courseWorkMaterials", "courseWorkMaterial",
                                           "courseWorkMaterialStates")):
            for row in exporter.pages(session, f"{base}/{url}", key, **{state_key: "PUBLISHED"}):
                counts.setdefault(row.get("topicId"), {"assignments": 0, "materials": 0})[kind] += 1
    return {"course": selected["name"], "topics": [
        {"id": topic["topicId"], "name": topic["name"], **counts.get(topic["topicId"], {"assignments": 0, "materials": 0})}
        for topic in topics], "withoutTopic": counts.get(None, {"assignments": 0, "materials": 0})}


# ---------------------------------------------------------------- browser tools

@contextlib.contextmanager
def browser_page():
    with submitter.hidden_browser() as context:
        page = context.pages[0] if context.pages else context.new_page()
        yield page


def work_item(session, course, assignment):
    """Course, assignment and the student's submission in the form the browser helpers expect."""
    selected = find_course(session, course)
    base = course_url(selected)
    works = list(exporter.pages(session, f"{base}/courseWork", "courseWork", courseWorkStates="PUBLISHED"))
    work = resolve(works, assignment, "завдання", key="title")
    rows = list(exporter.pages(session, f"{base}/courseWork/{quote(work['id'], safe='')}/studentSubmissions",
                               "studentSubmissions", userId="me"))
    if len(rows) != 1:
        raise ToolError(f"Не вдалося визначити вашу роботу для {work['title']}.")
    return {"courseId": selected["id"], "course": selected["name"], "courseWorkId": work["id"],
            "submissionId": rows[0].get("id"), "title": work["title"], "workType": work.get("workType"),
            "choices": work.get("multipleChoiceQuestion", {}).get("choices"),
            "url": rows[0].get("alternateLink") or work.get("alternateLink"), "state": rows[0].get("state")}


def need_confirm(confirm, action):
    if not confirm:
        return {"action": "CHECK_ONLY", "wouldDo": action,
                "next": "Покажіть це користувачу; викличте з confirm=true лише після його згоди."}
    return None


@server.tool(annotations=READ)
@tool_errors
def read_private_comments(course: str, assignment: str, account: str | None = None) -> dict:
    """Private comments between the student and the teacher on the student's own work.

    The Classroom API has no comments, so the hidden browser reads them from the assignment page.
    """
    account = account_for(account)
    with api_session() as session:
        item = work_item(session, course, assignment)
    with browser_page() as page:
        lines = web.read_private_comments(page, item["url"], account)
    return {"course": item["course"], "title": item["title"], "comments": lines,
            "note": None if lines else "Приватних коментарів немає."}


@server.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=True))
@tool_errors
def post_private_comment(course: str, assignment: str, text: str, confirm: bool = False,
                         account: str | None = None) -> dict:
    """Send a private comment to the teacher on the student's work. The text must come from the user.
    confirm=false only shows what would be sent."""
    if not text.strip():
        raise ToolError("Текст коментаря порожній.")
    account = account_for(account)
    with api_session() as session:
        item = work_item(session, course, assignment)
    preview = need_confirm(confirm, {"course": item["course"], "assignment": item["title"], "privateComment": text})
    if preview:
        return preview
    with browser_page() as page:
        lines = web.post_private_comment(page, item["url"], account, text)
    return {"status": "POSTED", "course": item["course"], "title": item["title"], "comments": lines}


@server.tool(annotations=READ)
@tool_errors
def read_stream(course: str, limit: int = 10, account: str | None = None) -> dict:
    """Latest posts of the course stream with their class comments, read from the web page."""
    account = account_for(account)
    with api_session() as session:
        selected = find_course(session, course)
    with browser_page() as page:
        posts = web.stream_posts(page, selected["id"], account, max(1, min(limit, 30)))
    return {"course": selected["name"], "posts": posts}


@server.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=True))
@tool_errors
def post_class_comment(course: str, post_text: str, text: str, confirm: bool = False,
                       account: str | None = None) -> dict:
    """Add a class comment (visible to the whole class) under the stream post that contains post_text.
    The comment text must come from the user. confirm=false only shows what would be posted."""
    if not text.strip() or not post_text.strip():
        raise ToolError("Потрібні текст коментаря і фрагмент тексту допису.")
    account = account_for(account)
    with api_session() as session:
        selected = find_course(session, course)
    preview = need_confirm(confirm, {"course": selected["name"], "underPostContaining": post_text,
                                     "classComment": text, "visibleTo": "увесь курс"})
    if preview:
        return preview
    with browser_page() as page:
        result = web.post_stream_comment(page, selected["id"], account, post_text, text)
    return {"status": "POSTED", "course": selected["name"], **result}


@server.tool(annotations=SUBMIT)
@tool_errors
def answer_question(course: str, assignment: str, answer: str, confirm: bool = False,
                    account: str | None = None) -> dict:
    """Answer a Classroom question assignment (short answer or multiple choice) and turn it in.

    The answer must come from the user. For multiple choice, answer is the exact option text.
    The stored answer is confirmed through the API. confirm=false only checks the question.
    """
    account = account_for(account)
    with api_session() as session:
        item = work_item(session, course, assignment)
        if item["workType"] not in {"SHORT_ANSWER_QUESTION", "MULTIPLE_CHOICE_QUESTION"}:
            raise ToolError("Це не завдання-питання Classroom; для файлів є submit_assignment.")
        choice = item["workType"] == "MULTIPLE_CHOICE_QUESTION"
        if choice and answer not in (item["choices"] or []):
            raise ToolError(f"Такого варіанта немає. Варіанти: {item['choices']}")
        if item["state"] in submitter.SUBMITTED:
            return {"status": "ALREADY_SUBMITTED", "title": item["title"]}
        preview = need_confirm(confirm, {"course": item["course"], "question": item["title"], "answer": answer})
        if preview:
            return preview
        client = submitter.ClassroomClient(session)
        with browser_page() as page:
            result = web.answer_question(page, client, item, account, answer, choice)
    return {"status": "TURNED_IN", "title": item["title"], **result}


@server.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=True))
@tool_errors
def create_document(course: str, assignment: str,
                    kind: Literal["document", "presentation", "spreadsheet", "drawing"] = "document",
                    confirm: bool = False, account: str | None = None) -> dict:
    """Add or create → Docs/Slides/Sheets/Drawings on the student's work. Classroom creates the file
    in the student's Drive, named after the assignment, and attaches it. The work must not be turned in
    (use unsubmit_assignment first). confirm=false only checks."""
    account = account_for(account)
    with api_session() as session:
        item = work_item(session, course, assignment)
        if item["state"] == "TURNED_IN":
            raise ToolError("Робота здана. Спершу unsubmit_assignment, потім create_document.")
        preview = need_confirm(confirm, {"course": item["course"], "assignment": item["title"], "create": kind})
        if preview:
            return preview
        client = submitter.ClassroomClient(session)
        with browser_page() as page:
            files = web.create_document(page, client, item, account, kind)
    return {"status": "CREATED", "title": item["title"], "files": files}


@server.tool(annotations=SUBMIT)
@tool_errors
def unsubmit_assignment(course: str, assignment: str, confirm: bool = False, account: str | None = None) -> dict:
    """Unsubmit a turned-in work so it can be edited; attachments stay. Runs as a background job;
    poll submission_status. confirm=false only checks."""
    return plan_and_start([SubmissionItem(course=course, assignment=assignment, mode="unsubmit")], confirm, account)


@server.tool(annotations=SUBMIT)
@tool_errors
def remove_attachment(course: str, assignment: str, attachments: list[str], turn_in_again: bool = True,
                      confirm: bool = False, account: str | None = None) -> dict:
    """Remove attachments from the student's work: each one by title, Drive ID or URL (YouTube links
    in any form). A turned-in work is unsubmitted first and, by default, turned in again. Only the named
    attachments are removed. Runs as a background job; poll submission_status. confirm=false only checks."""
    return plan_and_start([SubmissionItem(course=course, assignment=assignment, mode="remove_attachments",
                                          remove=attachments, turn_in_again=turn_in_again)], confirm, account)


@server.tool(annotations=READ)
@tool_errors
def course_info(course: str, include_people: bool = True, include_links: bool = True,
                account: str | None = None) -> dict:
    """Course details: section, room, description, group email, calendar ID from the API; teachers,
    number of classmates, Meet, Calendar and Drive folder links from the course page."""
    with api_session() as session:
        selected = find_course(session, course)
    result = {key: selected.get(key) for key in ("id", "name", "section", "room", "descriptionHeading",
                                                 "description", "courseGroupEmail", "calendarId",
                                                 "alternateLink", "courseState")}
    if include_people or include_links:
        account = account_for(account)
        with browser_page() as page:
            if include_people:
                result["people"] = web.course_people(page, selected["id"], account)
            if include_links:
                result["links"] = web.course_links(page, selected["id"], account)
    return result


@server.tool(annotations=READ)
@tool_errors
def list_invitations(account: str | None = None) -> dict:
    """Pending course invitations shown on the Classroom home page."""
    account = account_for(account)
    with browser_page() as page:
        found = web.invitations(page, account)
    return {"invitations": found}


@server.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=True))
@tool_errors
def join_course(code: str | None = None, invitation: str | None = None, confirm: bool = False,
                account: str | None = None) -> dict:
    """Join a course by class code, or accept the pending invitation whose course name contains
    `invitation`. confirm=false only shows what would happen."""
    if bool(code) == bool(invitation):
        raise ToolError("Вкажіть або code, або invitation.")
    if code and not re.fullmatch(r"[A-Za-z0-9]{5,8}", code.strip()):
        raise ToolError("Код курсу має 5–8 латинських літер або цифр.")
    account = account_for(account)
    preview = need_confirm(confirm, {"joinByCode": code} if code else {"acceptInvitation": invitation})
    if preview:
        return preview
    with browser_page() as page:
        return web.join_course(page, account, code=code.strip() if code else None, course_name=invitation)


def main():
    server.run("stdio")


if __name__ == "__main__":
    if sys.stderr is not None:
        sys.stderr.reconfigure(encoding="utf-8")
    main()
