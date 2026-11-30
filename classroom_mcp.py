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


Mode = Literal["turn_in", "add_files", "replace_files", "mark_done"]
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


def checked_paths(files, mode, links=()):
    paths = [Path(item) for item in files]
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


def main():
    server.run("stdio")


if __name__ == "__main__":
    if sys.stderr is not None:
        sys.stderr.reconfigure(encoding="utf-8")
    main()
