"""Plan-based Classroom submissions through an isolated, headless browser."""

import contextlib
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import classroom_export as exporter


COMMANDS = {"prepare-submit", "browser-check", "browser-login", "submit", "start-submit", "submit-status"}
SUBMITTED = {"TURNED_IN", "RETURNED"}
ADD_BUTTON = r"^(Додати або створити|Add or create|Добавить или создать)$"
FILE_ITEM = r"^(Файл|File)$"
UPLOAD_TAB = r"^(Додати|Завантажити|Завантаження|Upload|Загрузить|Загрузка)$"
BROWSE_BUTTON = r"(Browse|Select files|Choose files|Переглянути|Перегляд|Огляд|Обрати файли|Вибрати файли|Выбрать файлы)"
PICKER_CONFIRM = r"^(Додати|Вставити|Готово|Завантажити|Add|Insert|Done|Upload|Добавить|Вставить)$"
TURN_IN = r"^(Здати|Turn in|Здать|Позначити як виконане|Mark as done|Отметить как выполненное)$"
LINK_ITEM = r"^(Посилання|Link|Ссылка)$"
LINK_CONFIRM = r"^(Додати посилання|Add link|Добавить ссылку|Додати|Add|Добавить)$"
YOUTUBE_HOSTS = {"youtube.com", "youtube-nocookie.com", "music.youtube.com"}


class SubmissionError(Exception):
    pass


class UploadUnconfirmed(SubmissionError):
    pass


class LoginRequired(SubmissionError):
    pass


def state_directory():
    return exporter.data_directory()


def atomic_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                         suffix=".tmp", delete=False) as stream:
            temporary = Path(stream.name)
            json.dump(value, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def link_key(url):
    """Comparable identity of a link; Classroom stores YouTube links as youtubeVideo attachments."""
    parsed = urlsplit(url.strip())
    host = (parsed.hostname or "").lower()
    for prefix in ("www.", "m."):
        host = host.removeprefix(prefix)
    video = None
    if host == "youtu.be":
        video = parsed.path.strip("/").split("/")[0]
    elif host in YOUTUBE_HOSTS:
        parts = parsed.path.strip("/").split("/")
        if parsed.path == "/watch":
            video = parse_qs(parsed.query).get("v", [None])[0]
        elif len(parts) >= 2 and parts[0] in {"shorts", "embed", "live", "v"}:
            video = parts[1]
    if video and re.fullmatch(r"[\w-]{6,20}", video):
        return ("youtube", video)
    query = f"?{parsed.query}" if parsed.query else ""
    return ("url", f"{parsed.scheme.lower()}://{host}{parsed.path.rstrip('/')}{query}")


def attachment_key(attachment):
    # The API uses "youTubeVideo"; accept the lowercase spelling as well.
    for key in ("youTubeVideo", "youtubeVideo"):
        if key in attachment:
            return ("youtube", attachment[key].get("id"))
    if "link" in attachment:
        return link_key(attachment["link"].get("url", ""))
    return None


ATTACHMENT_KINDS = {"drive", "youtube", "link", "form"}
REMOVE_BUTTON = ('button[aria-label*="Вилучити"], button[aria-label*="Видалити"], '
                 'button[aria-label*="Remove"], button[aria-label*="Удалить"]')


def attachment_ref(attachment):
    """Kind, stable ID, title and URL of one submission attachment."""
    if "driveFile" in attachment:
        drive = attachment["driveFile"]
        return {"kind": "drive", "id": drive.get("id"), "title": drive.get("title"), "url": drive.get("alternateLink")}
    for key in ("youTubeVideo", "youtubeVideo"):
        if key in attachment:
            video = attachment[key]
            return {"kind": "youtube", "id": video.get("id"), "title": video.get("title"),
                    "url": video.get("alternateLink")}
    if "link" in attachment:
        link = attachment["link"]
        return {"kind": "link", "id": link.get("url"), "title": link.get("title"), "url": link.get("url")}
    if "form" in attachment:
        form = attachment["form"]
        return {"kind": "form", "id": form.get("formUrl"), "title": form.get("title"), "url": form.get("formUrl")}
    return None


def same_attachment(ref, other):
    if ref["kind"] != other["kind"]:
        return False
    if ref["kind"] == "link":
        return link_key(ref["id"]) == link_key(other["id"] or "")
    return ref["id"] == other["id"]


def match_attachments(submission, selectors):
    """Resolve each selector (ID, URL or title) to exactly one attached item."""
    refs = [ref for ref in map(attachment_ref, submission.get("assignmentSubmission", {}).get("attachments", []))
            if ref]
    chosen = []
    for selector in selectors:
        text = selector.strip()
        tests = (lambda ref: text in {ref["id"], ref["url"]},
                 lambda ref: text.startswith("http") and ref["kind"] in {"youtube", "link"}
                 and link_key(text) == link_key(ref["url"] or ""),
                 lambda ref: ref["title"] == text,
                 lambda ref: (ref["title"] or "").casefold() == text.casefold())
        for test in tests:
            found = [ref for ref in refs if test(ref)]
            if len(found) == 1:
                break
            if len(found) > 1:
                raise SubmissionError(f"Під «{text}» підходить кілька вкладень; вкажіть ID або посилання.")
        else:
            names = "; ".join(f"{ref['title'] or ref['id']}" for ref in refs) or "вкладень немає"
            raise SubmissionError(f"У роботі немає вкладення «{text}». Є: {names}")
        if any(same_attachment(found[0], ref) for ref in chosen):
            raise SubmissionError(f"Вкладення «{text}» вказано двічі.")
        chosen.append({key: found[0][key] for key in ("kind", "id", "title")})
    return chosen


def validate_links(links):
    if not isinstance(links, list) or len(links) > 20:
        raise SubmissionError("Посилання передаються списком, не більше 20 на завдання.")
    keys = set()
    for url in links:
        parsed = urlsplit(url) if isinstance(url, str) else None
        if (parsed is None or parsed.scheme != "https" or not parsed.hostname or len(url) > 2000
                or re.search(r"\s", url)):
            raise SubmissionError(f"Посилання має бути повною адресою https:// без пробілів: {url}")
        key = link_key(url)
        if key in keys:
            raise SubmissionError(f"Посилання повторюється: {url}")
        keys.add(key)
    return links


def file_record(path):
    path = Path(path).resolve(strict=True)
    if not path.is_file():
        raise SubmissionError(f"Це не файл: {path}")
    contents = path.read_bytes()
    if not contents:
        raise SubmissionError(f"Порожній файл: {path}")
    return {"path": str(path), "name": path.name, "size": len(contents),
            "sha256": hashlib.sha256(contents).hexdigest(),
            "md5": hashlib.md5(contents, usedforsecurity=False).hexdigest()}


def load_plan(path):
    plan = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    if plan.get("schemaVersion") != 1 or not plan.get("items"):
        raise SubmissionError("Потрібен непорожній план версії 1 з prepare-submit.")
    if not re.fullmatch(r"[^\s@]+@[^\s@]+", plan.get("account", "")):
        raise SubmissionError("У плані має бути адреса навчального акаунта.")
    identities = set()
    for item in plan["items"]:
        identity = (item["courseId"], item["courseWorkId"], item["submissionId"])
        if identity in identities or not all(re.fullmatch(r"[\w-]{1,100}", str(value)) for value in identity):
            raise SubmissionError("У плані повторюється завдання або є некоректний ID.")
        identities.add(identity)
        parsed = urlsplit(item["url"])
        if parsed.scheme != "https" or parsed.hostname != "classroom.google.com":
            raise SubmissionError("Посилання завдання має вести на https://classroom.google.com.")
        special = [key for key in ("reclaimOnly", "removeAttachments") if key in item]
        if special:
            if (len(special) > 1 or item.get("files") or item.get("links") or item.get("markAsDone")
                    or item.get("addAttachments") or item.get("replaceAttachments")):
                raise SubmissionError("Скасування здачі та видалення вкладень не поєднуються з іншими режимами.")
            if "reclaimOnly" in item and item["reclaimOnly"] is not True:
                raise SubmissionError("reclaimOnly має бути true.")
            if "removeAttachments" in item:
                removals = item["removeAttachments"]
                if (not isinstance(removals, list) or not 1 <= len(removals) <= 20
                        or not isinstance(item.get("turnInAfter", True), bool)):
                    raise SubmissionError("removeAttachments: від 1 до 20 вкладень, turnInAfter true або false.")
                for ref in removals:
                    if (not isinstance(ref, dict) or ref.get("kind") not in ATTACHMENT_KINDS
                            or not isinstance(ref.get("id"), str) or not 1 <= len(ref["id"]) <= 2000):
                        raise SubmissionError("Кожне вкладення для видалення має kind і id з prepare-submit.")
            continue
        if "addAttachments" in item and (item["addAttachments"] is not True or item.get("markAsDone")
                                         or item.get("replaceAttachments")):
            raise SubmissionError("addAttachments має бути true і не поєднується з заміною чи позначенням виконаним.")
        validate_links(item.get("links", []))
        if item.get("markAsDone") is True:
            if item.get("files") != [] or item.get("replaceAttachments") or item.get("links"):
                raise SubmissionError("Позначення виконаним має містити порожній список файлів без замін і посилань.")
        elif not (item.get("files") or item.get("links")) or len(item.get("files", [])) > 20:
            raise SubmissionError("Для завдання потрібно від 1 до 20 файлів або хоча б одне посилання.")
        names = set()
        for record in item["files"]:
            current = file_record(record["path"])
            if current != record:
                raise SubmissionError(f"Файл змінився після створення плану: {record['path']}")
            if record["name"] in names:
                raise SubmissionError("У межах завдання назви файлів мають бути унікальними.")
            names.add(record["name"])
        replacement_ids = set()
        for old in item.get("replaceAttachments", []):
            if (old.get("title") not in names or Path(old["title"]).suffix.lower() not in {".docx", ".pdf", ".zip", ".pptx"}
                    or not re.fullmatch(r"[\w-]{1,200}", old.get("id", ""))
                    or not re.fullmatch(r"[a-f0-9]{32}", old.get("md5", ""))
                    or not isinstance(old.get("size"), int) or old["size"] < 0
                    or old["id"] in replacement_ids):
                raise SubmissionError("План заміни має вказувати точний попередній DOCX, PDF, ZIP або PPTX, його ID, розмір і MD5.")
            replacement_ids.add(old["id"])
    return plan


class ClassroomClient:
    def __init__(self, session):
        self.session = session

    @staticmethod
    def work_url(item):
        return f"{exporter.CLASSROOM}/{item['courseId']}/courseWork/{item['courseWorkId']}"

    def submission(self, item):
        return exporter.read_json(self.session,
            f"{self.work_url(item)}/studentSubmissions/{item['submissionId']}")

    def validate_target(self, item):
        work = exporter.read_json(self.session, self.work_url(item))
        if work["title"] != item["title"] or work.get("workType") != "ASSIGNMENT":
            raise SubmissionError(f"Завдання змінилося або не підтримує файли: {item['title']}")
        submission = self.submission(item)
        allowed_urls = {work.get("alternateLink"), submission.get("alternateLink")}
        if item["url"] not in allowed_urls:
            raise SubmissionError("Посилання плану не відповідає завданню, підтвердженому через API.")
        if submission["state"] not in SUBMITTED | {"NEW", "CREATED", "RECLAIMED_BY_STUDENT"}:
            raise SubmissionError("Classroom повернув невідомий стан роботи.")
        return submission

    def replacements(self, item):
        """Only explicitly recorded, unchanged attachments may be removed."""
        attachments = self.submission(item).get("assignmentSubmission", {}).get("attachments", [])
        current = {a["driveFile"]["id"]: a["driveFile"] for a in attachments if "driveFile" in a}
        pending = []
        for old in item.get("replaceAttachments", []):
            if old["id"] not in current:
                continue
            remote = current[old["id"]]
            metadata = exporter.read_json(self.session, f"{exporter.DRIVE}/{old['id']}",
                {"fields": "id,name,md5Checksum,size,trashed"})
            if (remote.get("title") != old["title"] or metadata.get("trashed")
                    or metadata.get("md5Checksum") != old["md5"]
                    or int(metadata.get("size", -1)) != old["size"]):
                raise SubmissionError("Попереднє вкладення змінилося після планування заміни.")
            pending.append(old)
        return pending

    def missing_files(self, item, ignore_replacements=False):
        submission = self.submission(item)
        attachments = submission.get("assignmentSubmission", {}).get("attachments", [])
        drive_files = [attachment["driveFile"] for attachment in attachments if "driveFile" in attachment]
        if ignore_replacements:
            old_ids = {old["id"] for old in item.get("replaceAttachments", [])}
            drive_files = [remote for remote in drive_files if remote["id"] not in old_ids]
        missing = []
        for record in item["files"]:
            candidates = [remote for remote in drive_files if remote.get("title") == record["name"]]
            matches = False
            for remote in candidates:
                metadata = exporter.read_json(self.session, f"{exporter.DRIVE}/{remote['id']}",
                    {"fields": "id,name,md5Checksum,size,trashed"})
                if (not metadata.get("trashed") and metadata.get("md5Checksum") == record["md5"]
                        and int(metadata.get("size", -1)) == record["size"]):
                    matches = True
                    break
            if candidates and not matches:
                raise SubmissionError(f"У завданні вже є інший файл з назвою {record['name']}.")
            if not matches:
                missing.append(record)
        if len(attachments) + len(missing) > 20:
            raise SubmissionError("Разом з наявними вкладеннями буде більше 20 файлів.")
        return missing

    def present_refs(self, item, refs):
        attachments = self.submission(item).get("assignmentSubmission", {}).get("attachments", [])
        current = [ref for ref in map(attachment_ref, attachments) if ref]
        return [ref for ref in refs if any(same_attachment(ref, other) for other in current)]

    def missing_links(self, item):
        attachments = self.submission(item).get("assignmentSubmission", {}).get("attachments", [])
        present = {attachment_key(attachment) for attachment in attachments} - {None}
        missing = [url for url in item.get("links", []) if link_key(url) not in present]
        if len(attachments) + len(missing) > 20:
            raise SubmissionError("Разом з наявними вкладеннями буде більше 20 вкладень.")
        return missing


REPLACEABLE = {".docx", ".pdf", ".zip", ".pptx"}


def planned_replacements(client, submission, files):
    """Pair each new file with the attached file of the same name whose content differs.

    Only these exact Drive files (ID, size, MD5) may be removed later, and only if they are unchanged.
    """
    attached = [item["driveFile"] for item in submission.get("assignmentSubmission", {}).get("attachments", [])
                if "driveFile" in item]
    replacements = []
    for record in files:
        same_name = [remote for remote in attached if remote.get("title") == record["name"]]
        if len(same_name) > 1:
            raise SubmissionError(f"У роботі кілька файлів з назвою {record['name']}; заміну не визначено однозначно.")
        if not same_name:
            if submission["state"] in SUBMITTED:
                raise SubmissionError(f"У зданій роботі немає файла {record['name']} для заміни. "
                                      "Нові файли додаються режимом addAttachments.")
            continue
        if Path(record["name"]).suffix.lower() not in REPLACEABLE:
            raise SubmissionError(f"Замінювати можна лише DOCX, PDF, ZIP або PPTX: {record['name']}")
        metadata = exporter.read_json(client.session, f"{exporter.DRIVE}/{same_name[0]['id']}",
                                      {"fields": "id,name,md5Checksum,size,trashed"})
        if metadata.get("md5Checksum") == record["md5"] and int(metadata.get("size", -1)) == record["size"]:
            continue
        if not metadata.get("md5Checksum"):
            raise SubmissionError(f"Drive не повернув контрольну суму для {record['name']}.")
        replacements.append({"id": same_name[0]["id"], "title": same_name[0]["title"],
                             "md5": metadata["md5Checksum"], "size": int(metadata["size"])})
    return replacements


def prepare_plan(manifest_path, output, client):
    manifest_path = Path(manifest_path).resolve()
    manifest = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
    courses = list(exporter.pages(client.session, exporter.CLASSROOM, "courses"))
    plan = {"schemaVersion": 1, "account": manifest["account"],
            "createdAt": datetime.now(timezone.utc).isoformat(), "items": []}
    for batch in manifest["courses"]:
        course = exporter.get_course(courses, batch["course"])
        works = list(exporter.pages(client.session, f"{exporter.CLASSROOM}/{course['id']}/courseWork",
                                    "courseWork", courseWorkStates="PUBLISHED"))
        for mapping in batch["assignments"]:
            matches = [work for work in works if work["title"] == mapping["title"]]
            if len(matches) != 1:
                raise SubmissionError(f"Потрібне однозначне завдання з назвою {mapping['title']}.")
            work = matches[0]
            if work.get("workType") != "ASSIGNMENT":
                raise SubmissionError(f"Завдання не підтримує здачу файлів: {mapping['title']}")
            submissions = list(exporter.pages(client.session,
                f"{exporter.CLASSROOM}/{course['id']}/courseWork/{work['id']}/studentSubmissions",
                "studentSubmissions", userId="me"))
            if len(submissions) != 1:
                raise SubmissionError(f"Не вдалося визначити твою роботу для {mapping['title']}.")
            submission = submissions[0]
            modes = [key for key in ("markAsDone", "addAttachments", "replaceFiles", "reclaimOnly")
                     if mapping.get(key) is True] + (["remove"] if mapping.get("remove") else [])
            if len(modes) > 1:
                raise SubmissionError(f"Для {mapping['title']} можна вказати лише один режим: {', '.join(modes)}.")
            files = [file_record(manifest_path.parent / name) for name in mapping.get("files", [])]
            item = {"courseId": course["id"], "course": course["name"],
                "courseWorkId": work["id"], "submissionId": submission["id"],
                "title": work["title"], "url": submission.get("alternateLink") or work["alternateLink"],
                "stateAtPreparation": submission["state"], "files": files,
                **({"markAsDone": True} if mapping.get("markAsDone") is True else {}),
                **({"addAttachments": True} if mapping.get("addAttachments") is True else {}),
                **({"links": validate_links(list(mapping["links"]))} if mapping.get("links") else {})}
            if mapping.get("replaceFiles") is True:
                item["replaceAttachments"] = planned_replacements(client, submission, files)
            if mapping.get("reclaimOnly") is True:
                item["reclaimOnly"] = True
            if mapping.get("remove"):
                item["removeAttachments"] = match_attachments(submission, list(mapping["remove"]))
                item["turnInAfter"] = mapping.get("turnInAfter", True) is not False
            plan["items"].append(item)
    # Validate the complete mapping before replacing a previously usable plan.
    with tempfile.TemporaryDirectory() as scratch:
        check = Path(scratch) / "plan.json"
        atomic_json(check, plan)
        load_plan(check)
    atomic_json(output, plan)
    return plan


def browser_executable():
    if os.environ.get("CLASSROOM_BROWSER"):
        location = Path(os.environ["CLASSROOM_BROWSER"])
        if location.is_file():
            return location
        raise SubmissionError(f"CLASSROOM_BROWSER вказує на відсутній файл: {location}")
    program_files = Path(os.environ.get("PROGRAMFILES", "C:/Program Files"))
    program_files_x86 = Path(os.environ.get("PROGRAMFILES(X86)", "C:/Program Files (x86)"))
    locations = [
        program_files / "Google/Chrome/Application/chrome.exe",
        Path(os.environ.get("LOCALAPPDATA", "")) / "Google/Chrome/Application/chrome.exe",
        program_files_x86 / "Microsoft/Edge/Application/msedge.exe",
        program_files / "Microsoft/Edge/Application/msedge.exe",
        Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
        Path("/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge"),
    ]
    for location in locations:
        if location.is_file():
            return location
    for name in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser", "microsoft-edge"):
        found = shutil.which(name)
        if found:
            return Path(found)
    raise SubmissionError("Потрібен встановлений Chrome або Edge. Шлях можна задати через CLASSROOM_BROWSER.")


def process_alive(pid):
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = kernel.OpenProcess(0x00100000, False, pid)
        if not handle:
            return False
        try:
            return kernel.WaitForSingleObject(handle, 0) == 258
        finally:
            kernel.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def login_running(directory):
    marker = Path(directory) / "browser-login.json"
    if not marker.exists():
        return False
    alive = process_alive(json.loads(marker.read_text(encoding="utf-8"))["pid"])
    if not alive:
        marker.unlink(missing_ok=True)
    return alive


@contextlib.contextmanager
def profile_lock(directory):
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    stream = (directory / "browser.lock").open("a+b")
    try:
        if stream.tell() == 0:
            stream.write(b"0")
            stream.flush()
        stream.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            raise SubmissionError("Фоновий браузер уже зайнятий іншою операцією.") from error
        yield
    finally:
        stream.close()


@contextlib.contextmanager
def hidden_browser(directory=None):
    from playwright.sync_api import sync_playwright
    directory = Path(directory or state_directory())
    with profile_lock(directory), sync_playwright() as runtime:
        if login_running(directory):
            raise SubmissionError("Закрий окреме вікно одноразового входу перед фоновою перевіркою.")
        context = runtime.chromium.launch_persistent_context(
            str(directory / "browser-profile"), executable_path=str(browser_executable()),
            headless=True, args=["--disable-gpu"], viewport={"width": 1440, "height": 1000},
            accept_downloads=False)
        context.set_default_timeout(15000)
        try:
            yield context
        finally:
            context.close()


def ensure_account(page, account):
    if urlsplit(page.url).hostname == "accounts.google.com":
        raise LoginRequired("Потрібен вхід у навчальний акаунт через browser-login.")
    account_button = page.get_by_role("button", name=re.compile(re.escape(account), re.I))
    try:
        account_button.first.wait_for(state="visible", timeout=15000)
    except Exception as error:
        raise LoginRequired("У фоновому профілі немає підтвердженого навчального акаунта. Виконай browser-login.") from error


def click_visible(scope, role, pattern, **filters):
    for locator in scope.get_by_role(role, name=re.compile(pattern, re.I), **filters).all():
        if locator.is_visible() and locator.is_enabled():
            locator.click(timeout=3000)
            return True
    return False


def open_assignment(page, item, account=None):
    from playwright.sync_api import Error as BrowserError
    for attempt in range(3):
        try:
            page.goto(item["url"], wait_until="domcontentloaded")
            break
        except BrowserError as error:
            # Classroom can still be navigating after an unsubmit confirmation.
            if "net::ERR_ABORTED" not in str(error) or attempt == 2:
                raise
            page.wait_for_timeout(1000)
    if account:
        ensure_account(page, account)
    page.get_by_role("heading", name=item["title"], exact=True).wait_for(state="visible")


class BrowserSubmitter:
    def __init__(self, page, client):
        self.page = page
        self.client = client

    def validate_mark_as_done(self, item):
        if self.client.submission(item).get("assignmentSubmission", {}).get("attachments", []):
            raise SubmissionError("Позначення без файлів не відповідає наявним вкладенням.")
        button = self.page.get_by_role("button", name=re.compile(
            r"^(Позначити як виконане|Mark as done|Отметить как выполненное)$", re.I)).first
        button.wait_for(state="visible", timeout=30000)
        if not button.is_enabled():
            raise SubmissionError("Classroom не дозволяє позначити це завдання виконаним.")

    def reclaim(self, item):
        pattern = r"^(Скасувати надсилання|Unsubmit|Отменить отправку)$"
        button = self.page.get_by_role("button", name=re.compile(pattern, re.I)).first
        try:
            # Classroom renders the submission sidebar after the assignment heading.
            button.wait_for(state="visible", timeout=15000)
        except Exception as error:
            raise SubmissionError("Не знайдено кнопку повернення роботи для редагування.") from error
        if not button.is_enabled():
            raise SubmissionError("Classroom не дозволяє повернути роботу для редагування.")
        button.click(timeout=3000)
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if self.client.submission(item)["state"] == "RECLAIMED_BY_STUDENT":
                return
            for role in ("dialog", "alertdialog"):
                for dialog in self.page.get_by_role(role).all():
                    click_visible(dialog, "button", pattern)
            time.sleep(.5)
        raise SubmissionError("Classroom не підтвердив повернення роботи для редагування.")

    def remove_attachment(self, item, old):
        # The exact Drive ID ties this control to the approved previous report.
        pending = self.client.replacements(item)
        if old not in pending:
            return
        link = self.page.get_by_role("complementary").locator(f'a[href*="/d/{old["id"]}/"]')
        link.wait_for(state="visible")
        remove = link.locator('xpath=ancestor::*[.//button[contains(@aria-label,"Вилучити") or contains(@aria-label,"Видалити") or contains(@aria-label,"Remove") or contains(@aria-label,"Удалить")]][1]').get_by_role("button")
        if remove.count() != 1:
            raise SubmissionError("Не визначено однозначну кнопку вилучення попереднього звіту.")
        remove.click()
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            attached = self.client.submission(item).get("assignmentSubmission", {}).get("attachments", [])
            if not any(a.get("driveFile", {}).get("id") == old["id"] for a in attached):
                return
            time.sleep(.5)
        raise SubmissionError("Classroom не підтвердив вилучення попереднього звіту.")

    def upload(self, item, record):
        for attempt in range(3):
            try:
                return self._upload_once(item, record)
            except UploadUnconfirmed:
                if attempt == 2:
                    raise
                # A cold Drive picker may ignore the initial file selection.
                # API matching prevents another attachment if it actually succeeded.
                if record not in self.client.missing_files(item):
                    return
                print(f"Повтор завантаження після перевірки API: {record['name']}", flush=True)
                open_assignment(self.page, item)

    def _upload_once(self, item, record):
        add_button = self.page.get_by_role("button", name=re.compile(ADD_BUTTON, re.I)).first
        try:
            add_button.wait_for(state="visible", timeout=30000)
            add_button.click(timeout=30000)
        except Exception as error:
            raise SubmissionError("Classroom не завантажив кнопку додавання файлів за 30 секунд.") from error
        from playwright.sync_api import Error as BrowserError
        choosers = []

        def handle_chooser(chooser):
            # Let the picker finish its click handler before selecting the file.
            choosers.append(chooser)

        self.page.on("filechooser", handle_chooser)
        supplied = False
        started = time.monotonic()
        try:
            self.page.get_by_role("menuitem", name=re.compile(FILE_ITEM, re.I)).click()
            # Large files (video) need longer than 90 s; allow about 0.5 MB/s of upload speed.
            limit = max(90, 30 + record["size"] / 500_000)
            while time.monotonic() - started < limit:
                if record not in self.client.missing_files(item):
                    return
                if choosers and not supplied:
                    choosers[0].set_files(record["path"])
                    supplied = True
                    print(f"Вибрано файл: {record['name']}", flush=True)
                    continue
                for frame in self.page.frames:
                    try:
                        if frame.is_detached():
                            continue
                        if not supplied and not choosers:
                            click_visible(frame, "tab", UPLOAD_TAB, selected=False)
                            # The real picker initializes its upload handler when Browse is ready.
                            # Finish loading the actual Google upload pane before Browse.
                            if "/picker" in frame.url and frame.get_by_role("button", name=re.compile(BROWSE_BUTTON, re.I)).count():
                                self.page.wait_for_timeout(1500)
                            if click_visible(frame, "button", BROWSE_BUTTON):
                                break
                            parsed = urlsplit(frame.url)
                            if parsed.hostname in {"drive.google.com", "docs.google.com"} and "/picker" in parsed.path:
                                continue
                            inputs = frame.locator('input[type="file"]')
                            if inputs.count():
                                inputs.first.set_input_files(record["path"])
                                supplied = True
                                break
                        if supplied:
                            if frame != self.page.main_frame and click_visible(frame, "button", PICKER_CONFIRM):
                                break
                            for dialog in frame.get_by_role("dialog").all():
                                click_visible(dialog, "button", PICKER_CONFIRM)
                    except BrowserError:
                        # Google removes the picker iframe as soon as its upload completes.
                        if not frame.is_detached():
                            raise
                time.sleep(.5)
            raise UploadUnconfirmed(f"Не підтверджено прикріплення файла {record['name']}. Повторний запуск перевірить його через API.")
        except Exception:
            # Keep the actual picker state for diagnosing interface changes.
            for frame in self.page.frames:
                if not frame.is_detached() and "/picker" in frame.url:
                    try:
                        print(frame.locator("body").aria_snapshot()[:7000], flush=True)
                    except BrowserError:
                        pass
            try:
                self.page.screenshot(path=str(state_directory() / "jobs" / "last-upload-error.png"), full_page=True)
            except BrowserError:
                pass
            raise
        finally:
            self.page.remove_listener("filechooser", handle_chooser)

    def remove_ref(self, item, ref):
        """Remove one attachment from the reclaimed work and confirm it through the API."""
        if not self.client.present_refs(item, [ref]):
            return
        if ref["kind"] == "drive":
            selector = f'a[href*="/d/{ref["id"]}/"]'
        elif ref["kind"] == "youtube":
            selector = f'a[href*="{ref["id"]}"]'
        else:
            parsed = urlsplit(ref["id"])
            selector = f'a[href*="{parsed.netloc}{parsed.path}"]'
        try:
            scope = self.page.get_by_role("complementary")
            link = scope.locator(selector)
            if not link.count():
                link = self.page.locator(selector)
            link.first.wait_for(state="visible", timeout=30000)
            remove = link.first.locator(f'xpath=ancestor::*[.//button[contains(@aria-label,"Вилучити") or '
                                        f'contains(@aria-label,"Видалити") or contains(@aria-label,"Remove") or '
                                        f'contains(@aria-label,"Удалить")]][1]').locator(REMOVE_BUTTON)
            if remove.count() != 1:
                raise SubmissionError(f"Не визначено однозначну кнопку вилучення для «{ref.get('title') or ref['id']}».")
            remove.click()
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline:
                if not self.client.present_refs(item, [ref]):
                    return
                for role in ("dialog", "alertdialog"):
                    for dialog in self.page.get_by_role(role).all():
                        click_visible(dialog, "button", r"^(Вилучити|Видалити|Remove|Удалить)$")
                time.sleep(.5)
            raise SubmissionError(f"Classroom не підтвердив вилучення «{ref.get('title') or ref['id']}».")
        except Exception:
            try:
                self.page.screenshot(path=str(state_directory() / "jobs" / "last-remove-error.png"), full_page=True)
            except Exception:
                pass
            raise

    def add_link(self, item, url):
        """Attach one link through "Add or create" -> "Link" and confirm it through the API."""
        key = link_key(url)
        add_button = self.page.get_by_role("button", name=re.compile(ADD_BUTTON, re.I)).first
        try:
            add_button.wait_for(state="visible", timeout=30000)
            add_button.click(timeout=30000)
            self.page.get_by_role("menuitem", name=re.compile(LINK_ITEM, re.I)).first.click(timeout=15000)
            field = self.page.get_by_role("dialog").get_by_role("textbox").first
            field.wait_for(state="visible", timeout=30000)
            field.fill(url)
            deadline = time.monotonic() + 30
            while True:
                # The confirm button stays disabled until Classroom has validated the address.
                dialogs = [dialog for dialog in self.page.get_by_role("dialog").all() if dialog.is_visible()]
                if any(click_visible(dialog, "button", LINK_CONFIRM) for dialog in dialogs):
                    break
                if time.monotonic() > deadline:
                    raise SubmissionError("Classroom не дав підтвердити посилання за 30 секунд.")
                time.sleep(.5)
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline:
                attached = self.client.submission(item).get("assignmentSubmission", {}).get("attachments", [])
                if any(attachment_key(attachment) == key for attachment in attached):
                    return
                time.sleep(.5)
            raise SubmissionError(f"Classroom не підтвердив прикріплення посилання {url}.")
        except Exception:
            try:
                self.page.screenshot(path=str(state_directory() / "jobs" / "last-link-error.png"), full_page=True)
            except Exception:
                pass
            raise

    def turn_in(self, item):
        if item.get("markAsDone") is True:
            self.validate_mark_as_done(item)
        if self.client.missing_files(item):
            raise SubmissionError("Перед здачею не підтверджено всі файли.")
        if item.get("links") and self.client.missing_links(item):
            raise SubmissionError("Перед здачею не підтверджено всі посилання.")
        # Classroom reloads the submission sidebar after the upload dialog closes.
        # The assignment heading can already be visible while the button is absent.
        button = self.page.get_by_role("button", name=re.compile(TURN_IN, re.I)).first
        try:
            button.wait_for(state="visible", timeout=30000)
            button.click(timeout=30000)
        except Exception as error:
            raise SubmissionError("Classroom не завантажив кнопку здачі за 30 секунд.") from error
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if self.client.submission(item)["state"] == "TURNED_IN":
                return
            for role in ("dialog", "alertdialog"):
                for dialog in self.page.get_by_role(role).all():
                    click_visible(dialog, "button", TURN_IN)
            time.sleep(.5)
        raise SubmissionError("Classroom ще не підтвердив здачу. Наступний запуск спершу перевірить стан через API.")


def edit_submission(page, client, item, remote, result, check_only, account, report):
    """Unsubmit a work, or remove recorded attachments from it, without touching anything else."""
    state = remote["state"]
    if item.get("reclaimOnly"):
        if state != "TURNED_IN":
            result["status"] = "ALREADY_EDITABLE"
            return
        open_assignment(page, item, account)
        if check_only:
            result["status"] = "READY"
            return
        report(phase="RECLAIMING")
        BrowserSubmitter(page, client).reclaim(item)
        result["status"] = "RECLAIMED"
        return
    pending = client.present_refs(item, item["removeAttachments"])
    result["toRemove"] = [ref.get("title") or ref["id"] for ref in pending]
    if not pending:
        result["status"] = "ALREADY_REMOVED"
        return
    open_assignment(page, item, account)
    if check_only:
        result["status"] = "READY"
        return
    submitter = BrowserSubmitter(page, client)
    if state == "TURNED_IN":
        report(phase="RECLAIMING")
        submitter.reclaim(item)
    for ref in pending:
        # A fresh page shows the sidebar of the editable work.
        open_assignment(page, item, account)
        report(phase="REMOVING", file=ref.get("title") or ref["id"])
        submitter.remove_ref(item, ref)
    if item.get("turnInAfter", True) and state == "TURNED_IN":
        report(phase="TURNING_IN")
        open_assignment(page, item, account)
        submitter.turn_in(item)
        result["status"] = "TURNED_IN"
    else:
        result["status"] = "REMOVED"


def job_path(identity):
    if not re.fullmatch(r"[a-f0-9]{32}", identity):
        raise SubmissionError("Некоректний ID фонового запуску.")
    return state_directory() / "jobs" / f"{identity}.json"


def process_plan(args, client):
    plan = load_plan(args.plan)
    identity = args.job_id or uuid.uuid4().hex
    status_path = job_path(identity)
    status = {"id": identity, "status": "RUNNING", "plan": str(args.plan.resolve()),
              "checkOnly": args.check_only, "runnerPid": os.getpid(), "results": []}
    atomic_json(status_path, status)
    try:
        with hidden_browser() as context:
            page = context.pages[0] if context.pages else context.new_page()
            limit = args.limit or len(plan["items"])
            for item in plan["items"][:limit]:
                status["active"] = {"course": item["course"], "title": item["title"], "phase": "CHECKING"}
                atomic_json(status_path, status)
                remote = client.validate_target(item)
                result = {"course": item["course"], "title": item["title"], "submissionId": item["submissionId"]}
                if item.get("reclaimOnly") or item.get("removeAttachments"):
                    edit_submission(page, client, item, remote, result, args.check_only, plan["account"],
                                    lambda **changes: (status["active"].update(changes),
                                                       atomic_json(status_path, status)))
                    status["results"].append(result)
                    status.pop("active", None)
                    atomic_json(status_path, status)
                    continue
                pending = client.replacements(item) if item.get("replaceAttachments") else []
                links_missing = client.missing_links(item) if item.get("links") else []
                # addAttachments: return a turned-in work only to attach new files or links; nothing is removed.
                adding = (item.get("addAttachments") is True and remote["state"] in SUBMITTED
                          and not pending and (bool(client.missing_files(item)) or bool(links_missing)))
                if adding and remote["state"] != "TURNED_IN":
                    raise SubmissionError("Додавати файли чи посилання можна лише до зданої, ще не повернутої викладачем роботи.")
                if remote["state"] in SUBMITTED and not pending and not adding:
                    if item.get("replaceAttachments") and client.missing_files(item):
                        raise SubmissionError("Попереднього звіту вже немає, але новий у зданій роботі не підтверджено.")
                    result["status"] = "ALREADY_SUBMITTED"
                else:
                    open_assignment(page, item, plan["account"])
                    if args.check_only:
                        if item.get("markAsDone") is True:
                            BrowserSubmitter(page, client).validate_mark_as_done(item)
                        result["status"] = "READY"
                        result["missingFiles"] = len(client.missing_files(item, ignore_replacements=True)) if pending else len(client.missing_files(item))
                        if item.get("links"):
                            result["missingLinks"] = len(links_missing)
                    else:
                        submitter = BrowserSubmitter(page, client)
                        if pending:
                            if remote["state"] == "TURNED_IN":
                                status["active"].update(phase="RECLAIMING")
                                atomic_json(status_path, status)
                                submitter.reclaim(item)
                            open_assignment(page, item, plan["account"])
                            for old in pending:
                                status["active"].update(phase="REPLACING", file=old["title"])
                                atomic_json(status_path, status)
                                submitter.remove_attachment(item, old)
                        elif adding:
                            status["active"].update(phase="RECLAIMING")
                            atomic_json(status_path, status)
                            submitter.reclaim(item)
                            open_assignment(page, item, plan["account"])
                        for file_index, record in enumerate(client.missing_files(item)):
                            if file_index:
                                # Google reuses the picker after an automatic upload closes it.
                                # A full navigation gives the next file a fresh upload input.
                                open_assignment(page, item, plan["account"])
                            status["active"].update(phase="UPLOADING", file=record["name"])
                            atomic_json(status_path, status)
                            submitter.upload(item, record)
                        for url in (client.missing_links(item) if item.get("links") else []):
                            # A fresh page closes any picker left by the previous attachment.
                            open_assignment(page, item, plan["account"])
                            status["active"].update(phase="LINKING", link=url)
                            atomic_json(status_path, status)
                            submitter.add_link(item, url)
                        status["active"].update(phase="TURNING_IN")
                        atomic_json(status_path, status)
                        # Refresh the sidebar after Drive reports the final attachment.
                        open_assignment(page, item, plan["account"])
                        submitter.turn_in(item)
                        result["status"] = "TURNED_IN"
                        screenshot = status_path.with_name(f"{identity}-{len(status['results'])+1}.png")
                        page.screenshot(path=str(screenshot), full_page=True)
                        result["screenshot"] = str(screenshot)
                status["results"].append(result)
                status.pop("active", None)
                atomic_json(status_path, status)
        status["status"] = "COMPLETE"
    except Exception as error:
        status["status"] = "AUTH_REQUIRED" if isinstance(error, (LoginRequired, exporter.AuthenticationRequired)) else "FAILED"
        # Avoid writing Google sign-in URLs, tokens, or browser internals to job logs.
        detail = str(error).splitlines()[0] if str(error) else type(error).__name__
        status["error"] = re.sub(r"https?://\S+", "<url>", detail)[:500]
        raise
    finally:
        atomic_json(status_path, status)
        print(json.dumps(status, ensure_ascii=False, indent=2), flush=True)
    return status


def read_job(identity):
    """Job status; a RUNNING job whose process is gone is reported as INTERRUPTED."""
    status = json.loads(job_path(identity).read_text(encoding="utf-8"))
    pid = status.get("runnerPid")
    if status.get("status") in {"STARTING", "RUNNING"} and pid and not process_alive(pid):
        status["status"] = "INTERRUPTED"
        status["error"] = "Процес здачі завершився до кінця плану. Повторний запуск продовжить з того ж місця."
    return status


def start_job(args):
    load_plan(args.plan)
    identity = uuid.uuid4().hex
    status_path = job_path(identity)
    atomic_json(status_path, {"id": identity, "status": "STARTING", "plan": str(args.plan.resolve()), "results": []})
    executable = Path(sys.executable).with_name("pythonw.exe") if os.name == "nt" else Path(sys.executable)
    command = [str(executable), "-u", str(Path(exporter.__file__).resolve()),
               "--credentials", str(args.credentials.resolve()), "submit", str(args.plan.resolve()), "--job-id", identity]
    if args.check_only:
        command.append("--check-only")
    if args.limit:
        command.extend(["--limit", str(args.limit)])
    flags = (subprocess.CREATE_NO_WINDOW | subprocess.BELOW_NORMAL_PRIORITY_CLASS |
             subprocess.CREATE_BREAKAWAY_FROM_JOB) if os.name == "nt" else 0
    environment = dict(os.environ, PYTHONIOENCODING="utf-8")
    try:
        with status_path.with_suffix(".log").open("ab") as log:
            subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                             creationflags=flags, env=environment, close_fds=True)
    except OSError:
        atomic_json(status_path, {"id": identity, "status": "FAILED", "error": "Не вдалося запустити фоновий процес.", "results": []})
        raise
    return {"id": identity, "statusFile": str(status_path)}


def add_commands(commands):
    prepare = commands.add_parser("prepare-submit", help="Створити план здачі за точними назвами завдань і файлами.")
    prepare.add_argument("manifest", type=Path)
    prepare.add_argument("--output", required=True, type=Path)
    check = commands.add_parser("browser-check", help="Перевірити навчальний вхід без відкриття вікна.")
    check.add_argument("--account", required=True)
    commands.add_parser("browser-login", help="Явно відкрити окреме вікно для одноразового входу.")
    for name in ("submit", "start-submit"):
        submit = commands.add_parser(name, help="Здати план у прихованому браузері." if name == "submit" else "Запустити здачу без вікон і консолі.")
        submit.add_argument("plan", type=Path)
        submit.add_argument("--check-only", action="store_true", help="Перевірити доступ і вкладення без завантаження та здачі.")
        submit.add_argument("--limit", type=int)
        if name == "submit":
            submit.add_argument("--job-id")
    status = commands.add_parser("submit-status", help="Показати результат фонового запуску.")
    status.add_argument("job_id")


def open_login_window():
    """Open the dedicated browser profile in a visible window for a one-time sign-in."""
    directory = state_directory()
    directory.mkdir(parents=True, exist_ok=True)
    with profile_lock(directory):
        if login_running(directory):
            raise SubmissionError("Окреме вікно входу вже відкрите.")
        process = subprocess.Popen([str(browser_executable()), f"--user-data-dir={directory / 'browser-profile'}",
                                    "--no-first-run", "--new-window", "https://classroom.google.com/"])
        atomic_json(directory / "browser-login.json", {"pid": process.pid})


def check_browser_login(account):
    with hidden_browser() as context:
        page = context.pages[0] if context.pages else context.new_page()
        page.goto("https://classroom.google.com/", wait_until="domcontentloaded")
        ensure_account(page, account)


def run(args):
    try:
        if args.command == "browser-login":
            open_login_window()
            print("Увійди в навчальний акаунт в окремому вікні Chrome й закрий це вікно після входу.")
            return 0
        if args.command == "browser-check":
            check_browser_login(args.account)
            print("READY: навчальний акаунт доступний у прихованому браузері.")
            return 0
        if args.command == "submit-status":
            print(json.dumps(read_job(args.job_id), ensure_ascii=False, indent=2))
            return 0
        if args.command == "start-submit":
            if args.limit is not None and args.limit < 1:
                raise SubmissionError("--limit має бути додатним.")
            print(json.dumps(start_job(args), ensure_ascii=False, indent=2))
            return 0
        if getattr(args, "limit", None) is not None and args.limit < 1:
            raise SubmissionError("--limit має бути додатним.")
        credentials = exporter.authorize(args.credentials, args.login_again, interactive=False)
        with exporter.open_session(credentials) as session:
            client = ClassroomClient(session)
            if args.command == "prepare-submit":
                plan = prepare_plan(args.manifest, args.output, client)
                print(f"Завдань у плані: {len(plan['items'])}\n{args.output.resolve()}")
            else:
                process_plan(args, client)
        return 0
    except Exception as error:
        if getattr(args, "job_id", None):
            target = job_path(args.job_id)
            previous = json.loads(target.read_text(encoding="utf-8")) if target.exists() else {"id": args.job_id, "results": []}
            if previous.get("status") not in {"AUTH_REQUIRED", "FAILED"}:
                previous.update(status="AUTH_REQUIRED" if isinstance(error, exporter.AuthenticationRequired) else "FAILED",
                                error=str(error) if isinstance(error, exporter.ExportError) else type(error).__name__)
                atomic_json(target, previous)
        if isinstance(error, (SubmissionError, exporter.ExportError)):
            print(str(error), file=sys.stderr)
        else:
            print(f"Помилка здачі ({type(error).__name__}). Деталі — у статусі запуску.", file=sys.stderr)
        return 2 if isinstance(error, LoginRequired) else 1
