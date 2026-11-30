"""MCP server for Google Classroom: courses, assignments, grades, announcements, export and submission.

Reading goes through the official Classroom and Drive APIs. Submitting files goes through a
headless browser profile, because the Classroom API only lets the Cloud project that created an
assignment change a student's work. Run `python classroom_export.py list` once in a terminal to
sign in before starting the server.
"""
import contextlib
import functools
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Literal
from urllib.parse import quote

from google.auth.exceptions import GoogleAuthError
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from requests import RequestException

import classroom_export as exporter
import classroom_submit as submitter
from classroom_announcements import read_announcements


INSTRUCTIONS = """Google Classroom of the signed-in student.
Resolve a course or assignment by ID, exact title, or a unique part of the title.
submit_assignment changes the student's work: call it with confirm=false first, show the user the
check result, and call it with confirm=true only after the user explicitly agrees.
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
    if "driveFile" in material:
        drive = material["driveFile"].get("driveFile", {})
        return {"type": "driveFile", "title": drive.get("title"), "url": drive.get("alternateLink")}
    title, url = exporter.link_details(material)
    return {"type": next(iter(material), "unknown"), "title": title, "url": url}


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
                     status: Literal["all", "pending", "turned_in", "graded"] = "all") -> dict:
    """List published assignments of a course with due dates, the student's submission state and grades.

    status: pending = not turned in yet, turned_in = waiting for the teacher, graded = returned or graded.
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
def list_course_materials(course: str) -> dict:
    """List published course materials (lectures, guides, links) with their descriptions and attachments."""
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
            for row in rows]}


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


@server.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False,
                                         idempotent_hint=True, open_world_hint=True))
@tool_errors
def submit_assignment(course: str, assignment: str, files: list[str],
                      mode: Literal["turn_in", "add_files", "mark_done"] = "turn_in",
                      confirm: bool = False, account: str | None = None) -> dict:
    """Attach local files to an assignment and turn it in, in a background headless browser.

    files: absolute paths, 1-20 files (empty for mark_done).
    mode: turn_in = attach and turn in; add_files = return an already turned-in work, add only the
    missing files and turn it in again (nothing is removed); mark_done = turn in without files.
    confirm=false only checks access and files. Use confirm=true only after the user agrees.
    Returns a job ID; poll submission_status for the result.
    """
    account = account_for(account)
    paths = [Path(item) for item in files]
    if mode == "mark_done" and paths:
        raise ToolError("Для mark_done список files має бути порожнім.")
    if mode != "mark_done" and not 1 <= len(paths) <= 20:
        raise ToolError("Потрібно від 1 до 20 файлів.")
    for path in paths:
        if not path.is_absolute():
            raise ToolError(f"Потрібен абсолютний шлях: {path}")
        if not path.is_file():
            raise ToolError(f"Файл не знайдено: {path}")
    with api_session() as session:
        selected = find_course(session, course)
        works = list(exporter.pages(session, f"{course_url(selected)}/courseWork", "courseWork",
                                    courseWorkStates="PUBLISHED"))
        work = resolve(works, assignment, "завдання", key="title")
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S-%f")
        plans = submitter.state_directory() / "plans"
        manifest = plans / f"{stamp}-manifest.json"
        mapping = {"title": work["title"], "files": [str(path.resolve()) for path in paths]}
        if mode == "mark_done":
            mapping["markAsDone"] = True
        elif mode == "add_files":
            mapping["addAttachments"] = True
        submitter.atomic_json(manifest, {"account": account,
                                         "courses": [{"course": selected["id"], "assignments": [mapping]}]})
        plan_path = plans / f"{stamp}-plan.json"
        plan = submitter.prepare_plan(manifest, plan_path, submitter.ClassroomClient(session))
    job = submitter.start_job(SimpleNamespace(plan=plan_path, credentials=exporter.DEFAULT_CREDENTIALS,
                                              check_only=not confirm, limit=None))
    item = plan["items"][0]
    return {"jobId": job["id"], "action": "SUBMIT" if confirm else "CHECK_ONLY",
            "course": item["course"], "assignment": item["title"], "stateBefore": item["stateAtPreparation"],
            "files": [record["name"] for record in item["files"]],
            "next": "Викличте submission_status з цим jobId через 10-30 секунд."}


@server.tool(annotations=READ)
@tool_errors
def submission_status(job_id: str) -> dict:
    """Status of a background submission job: STARTING, RUNNING, COMPLETE, FAILED or AUTH_REQUIRED.

    Each result is READY (check passed), TURNED_IN or ALREADY_SUBMITTED.
    """
    path = submitter.job_path(job_id)
    if not path.exists():
        raise ToolError("Такого запуску немає.")
    status = json.loads(path.read_text(encoding="utf-8"))
    if status.get("status") == "FAILED":
        log = path.with_suffix(".log")
        if log.exists():
            status["logTail"] = log.read_text(encoding="utf-8", errors="replace")[-2000:]
    return status


def main():
    server.run("stdio")


if __name__ == "__main__":
    if sys.stderr is not None:
        sys.stderr.reconfigure(encoding="utf-8")
    main()
