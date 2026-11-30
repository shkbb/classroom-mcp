import argparse
import json
import os
import re
import sys
import tempfile
from itertools import count
from pathlib import Path
from urllib.parse import parse_qs, quote, urlsplit

from google.auth.exceptions import GoogleAuthError
from google.auth.transport.requests import AuthorizedSession, Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow, WSGITimeoutError
from oauthlib.oauth2 import OAuth2Error
from requests import RequestException
from requests.adapters import HTTPAdapter
from urllib3.util import Retry


TOOL_DIR = Path(__file__).resolve().parent
DEFAULT_OUTPUT = Path(os.environ.get("CLASSROOM_EXPORT_DIR") or Path.home() / "classroom-exports")
DEFAULT_CREDENTIALS = Path(os.environ.get("CLASSROOM_CREDENTIALS") or TOOL_DIR / "credentials.json")
CLASSROOM = "https://classroom.googleapis.com/v1/courses"
DRIVE = "https://www.googleapis.com/drive/v3/files"
GOOGLE_AUTH_ENDPOINTS = {
    "https://accounts.google.com/o/oauth2/auth",
    "https://accounts.google.com/o/oauth2/v2/auth",
}
GOOGLE_TOKEN = "https://oauth2.googleapis.com/token"
SCOPES = [
    f"https://www.googleapis.com/auth/{scope}"
    for scope in (
        "classroom.courses.readonly",
        "classroom.topics.readonly",
        "classroom.coursework.me.readonly",
        "classroom.courseworkmaterials.readonly",
        "classroom.announcements.readonly",
        "drive.readonly",
    )
]
COURSEWORK_SCOPE_ALIAS = "https://www.googleapis.com/auth/classroom.student-submissions.me.readonly"
COURSEWORK_SCOPE = "https://www.googleapis.com/auth/classroom.coursework.me.readonly"
EXPORT_FORMATS = {
    "document": (".docx", "application/vnd.openxmlformats-officedocument.wordprocessingml.document"),
    "spreadsheet": (".xlsx", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
    "presentation": (".pptx", "application/vnd.openxmlformats-officedocument.presentationml.presentation"),
    "drawing": (".pdf", "application/pdf"),
}
WORKSPACE_MIME_PREFIX = "application/vnd.google-apps."
INVALID_NAME = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
RESERVED_NAME = re.compile(r"^(CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³]|CONIN\$|CONOUT\$)$", re.I)


class ExportError(Exception):
    pass


class AuthenticationRequired(ExportError):
    pass


def data_directory():
    """Token, browser profile and job logs live outside the repository."""
    if os.environ.get("CLASSROOM_DATA_DIR"):
        return Path(os.environ["CLASSROOM_DATA_DIR"])
    data_home = os.environ.get("LOCALAPPDATA") or os.environ.get("XDG_DATA_HOME")
    base = Path(data_home) if data_home else Path.home() / ".local" / "share"
    return base / "ClassroomExporter"


def token_path():
    return data_directory() / "token.json"


def open_session(credentials):
    session = AuthorizedSession(credentials)
    retry = Retry(total=3, backoff_factor=1, status_forcelist=(429, 500, 502, 503, 504))
    session.mount("https://", HTTPAdapter(max_retries=retry))
    return session


def normalized_scopes(scopes):
    if isinstance(scopes, str):
        scopes = scopes.split()
    return {COURSEWORK_SCOPE if scope == COURSEWORK_SCOPE_ALIAS else scope for scope in scopes}


def authorize(client_file, login_again, interactive=True):
    cache = token_path()
    credentials = None
    if cache.is_file() and not login_again:
        credentials = Credentials.from_authorized_user_file(cache)
        if not set(SCOPES).issubset(normalized_scopes(credentials.scopes or ())):
            credentials = None
    if credentials and credentials.valid:
        return credentials
    if credentials and credentials.refresh_token:
        try:
            credentials.refresh(Request())
        except GoogleAuthError as error:
            if getattr(error, "retryable", False):
                raise
            credentials = None
    if not credentials or not credentials.valid:
        if not interactive:
            raise AuthenticationRequired("Потрібен повторний вхід до API. Фоновий режим не відкриває вікно входу.")
        if not client_file.is_file():
            raise ExportError(
                f"Потрібен файл OAuth-клієнта типу Desktop app: {client_file}. "
                "Його можна вказати через --credentials."
            )
        config = json.loads(client_file.read_text(encoding="utf-8-sig"))
        installed = config.get("installed", {})
        if installed.get("auth_uri") not in GOOGLE_AUTH_ENDPOINTS or installed.get("token_uri") != GOOGLE_TOKEN:
            raise ExportError("Потрібен JSON-клієнт Desktop app, завантажений із Google Cloud.")
        if not installed.get("client_id") or not installed.get("client_secret"):
            raise ExportError("У файлі Desktop app бракує даних OAuth-клієнта.")
        flow = InstalledAppFlow.from_client_config(config, SCOPES, autogenerate_code_verifier=True)
        try:
            credentials = flow.run_local_server(
                host="127.0.0.1",
                port=0,
                timeout_seconds=300,
                prompt="consent select_account",
                authorization_prompt_message="Відкрий посилання для входу в Google:\n{url}",
                success_message="Повернись до утиліти, щоб перевірити результат входу.",
            )
        except WSGITimeoutError as error:
            raise ExportError("Google не завершив вхід за 5 хвилин. Запусти команду ще раз.") from error
        except Warning as error:
            # Google can return the Classroom scope under its alternate name.
            granted = getattr(error, "new_scope", ())
            if not hasattr(error, "token") or normalized_scopes(granted) != set(SCOPES):
                missing = sorted(set(SCOPES) - normalized_scopes(granted))
                details = " Бракує: " + ", ".join(scope.rsplit("/", 1)[-1] for scope in missing) if missing else ""
                raise ExportError("Google повернув інший набір дозволів." + details) from error
            flow.oauth2session.token = error.token
            credentials = flow.credentials
    if credentials.granted_scopes is not None:
        if not set(SCOPES).issubset(normalized_scopes(credentials.granted_scopes)):
            raise ExportError("Google надав не всі дозволи для експорту. Повтори вхід із --login-again.")
    if not credentials.refresh_token:
        raise ExportError("Google не видав токен для повторних запусків. Повтори вхід із --login-again.")
    cache.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=cache.parent, delete=False) as file:
        temporary = Path(file.name)
        try:
            file.write(credentials.to_json())
            file.close()
            temporary.replace(cache)
        finally:
            temporary.unlink(missing_ok=True)
    return credentials


def read_json(session, url, params=None, headers=None):
    with session.get(url, params=params, headers=headers, timeout=(10, 60)) as response:
        response.raise_for_status()
        return response.json()


def pages(session, url, key, **filters):
    params = {"pageSize": 100, **filters}
    while True:
        result = read_json(session, url, params)
        yield from result.get(key, [])
        next_page = result.get("nextPageToken")
        if not next_page:
            return
        params["pageToken"] = next_page


def get_course(courses, selector):
    for course in courses:
        if course["id"] == selector:
            return course
    matches = [course for course in courses if course["name"].casefold() == selector.casefold()]
    if len(matches) == 1:
        return matches[0]
    if matches:
        raise ExportError("Кілька курсів мають таку назву. Використай ID зі списку командою list.")
    raise ExportError("Курс не знайдено. Перевір назву або ID командою list.")


def safe_name(label, fallback):
    name = INVALID_NAME.sub("_", label).rstrip(" .") or fallback
    if RESERVED_NAME.fullmatch(name.partition(".")[0].rstrip()):
        name = "_" + name
    return name


def numbered_names(label, fallback, extension=""):
    full_name = safe_name(label + extension, fallback + extension)
    base = (full_name.removesuffix(extension) or fallback).encode("utf-16-le")
    for index in count(1):
        suffix = extension if index == 1 else f" ({index}){extension}"
        limit = 240 - len(suffix.encode("utf-16-le")) // 2
        if limit < 1:
            raise ExportError("Розширення файла надто довге.")
        trimmed = base[: limit * 2].decode("utf-16-le", errors="ignore")
        yield (trimmed + suffix).rstrip(" .")


def take_name(used, label, fallback, extension=""):
    for candidate in numbered_names(label, fallback, extension):
        key = candidate.casefold()
        if key not in used:
            used.add(key)
            return candidate


def write_link(folder, used, title, url):
    if title.lower().endswith(".txt"):
        title = title[:-4]
    name = take_name(used, title, "Посилання", ".txt")
    (folder / name).write_text(url + "\n", encoding="utf-8")


def drive_source(session, file_id, source_url):
    resource_key = parse_qs(urlsplit(source_url).query).get("resourcekey", [""])[0]
    visited = set()
    while file_id not in visited:
        visited.add(file_id)
        url = f"{DRIVE}/{quote(file_id, safe='')}"
        headers = {"X-Goog-Drive-Resource-Keys": f"{file_id}/{resource_key}"} if resource_key else {}
        metadata = read_json(
            session,
            url,
            {"supportsAllDrives": "true", "fields": "name,mimeType,capabilities(canDownload),shortcutDetails"},
            headers,
        )
        if metadata.get("mimeType") != f"{WORKSPACE_MIME_PREFIX}shortcut":
            return url, headers, metadata
        shortcut = metadata.get("shortcutDetails", {})
        file_id = shortcut.get("targetId")
        if not file_id:
            break
        resource_key = shortcut.get("targetResourceKey")
    raise ExportError("Не вдалося відкрити ціль ярлика Drive.")


def download_file(session, folder, used, attachment, source_url):
    if not attachment.get("id"):
        raise ExportError("Classroom не повернув ID файла.")
    url, headers, metadata = drive_source(session, attachment["id"], source_url)
    title = attachment.get("title") or metadata.get("name") or "Вкладення"
    if metadata.get("capabilities", {}).get("canDownload") is False:
        raise ExportError("Drive не дозволяє завантаження цього файла.")
    mime = metadata["mimeType"]
    if mime.startswith(WORKSPACE_MIME_PREFIX):
        google_type = mime.removeprefix(WORKSPACE_MIME_PREFIX)
        if google_type not in EXPORT_FORMATS:
            raise ExportError("Для цього типу Google Drive доступне лише посилання.")
        extension, export_mime = EXPORT_FORMATS[google_type]
        stem = title[:-len(extension)] if title.lower().endswith(extension) else title
        url += "/export"
        params = {"mimeType": export_mime}
    else:
        cleaned = safe_name(title, "Вкладення")
        stem, extension = os.path.splitext(cleaned)
        # A dot in a title is not necessarily a file extension.
        if len(extension) > 20:
            stem, extension = cleaned, ""
        params = {"alt": "media", "supportsAllDrives": "true"}
    name = take_name(used, stem, "Вкладення", extension)
    destination = folder / name
    try:
        with session.get(url, params=params, headers=headers, stream=True, timeout=(10, 90)) as response:
            response.raise_for_status()
            with destination.open("xb") as file:
                for chunk in response.iter_content(chunk_size=1024 * 1024):
                    file.write(chunk)
    except RequestException:
        destination.unlink(missing_ok=True)
        used.remove(name.casefold())
        raise


def link_details(material):
    for kind, url_key, fallback in (
        ("link", "url", "Посилання"),
        ("youtubeVideo", "alternateLink", "YouTube"),
        ("form", "formUrl", "Google Форма"),
        ("gem", "url", "Gemini"),
        ("notebook", "url", "NotebookLM"),
    ):
        if kind not in material:
            continue
        entry = material[kind]
        url = entry.get(url_key)
        if not url and kind == "youtubeVideo" and entry.get("id"):
            url = "https://www.youtube.com/watch?v=" + quote(entry["id"], safe="")
        return entry.get("title") or fallback, url
    return "Вкладення", None


def error_summary(error):
    if isinstance(error, RequestException):
        response = error.response
        if response is None:
            return "З’єднання з Google перервалося або не встановилося."
        message = ""
        try:
            message = response.json().get("error", {}).get("message", "")
        except ValueError:
            pass
        return f"Google API {response.status_code}" + (f" — {message}" if message else "")
    return str(error)


def save_material(session, folder, used, material, post_url):
    if "driveFile" in material:
        attachment = material["driveFile"].get("driveFile", {})
        title = attachment.get("title") or "Вкладення Drive"
        url = attachment.get("alternateLink") or post_url
        if not attachment.get("alternateLink") and attachment.get("id"):
            url = "https://drive.google.com/open?id=" + quote(attachment["id"], safe="")
        try:
            download_file(session, folder, used, attachment, url or "")
        except (RequestException, ExportError) as error:
            if url:
                write_link(folder, used, title, url)
            return f"{title} — {error_summary(error)}"
        return None
    title, url = link_details(material)
    if url:
        write_link(folder, used, title, url)
        return None
    if post_url:
        write_link(folder, used, title, post_url)
    return f"{title} — Classroom не повернув прямого посилання на вкладення."


def filesystem_path(path):
    if os.name != "nt" or str(path).startswith("\\\\?\\"):
        return path
    if str(path).startswith("\\\\"):
        return Path("\\\\?\\UNC\\" + str(path)[2:])
    return Path("\\\\?\\" + str(path))


def export_course(session, course, output):
    course_url = f"{CLASSROOM}/{quote(course['id'], safe='')}"
    topics = list(pages(session, f"{course_url}/topics", "topic"))
    posts = list(pages(session, f"{course_url}/courseWork", "courseWork", courseWorkStates="PUBLISHED"))
    posts.extend(pages(
        session, f"{course_url}/courseWorkMaterials", "courseWorkMaterial", courseWorkMaterialStates="PUBLISHED"
    ))
    from classroom_announcements import read_announcements,save_announcements
    announcements,announcement_metadata=read_announcements(session,course['id'])
    output = output.resolve()
    output_path = filesystem_path(output)
    output_path.mkdir(parents=True, exist_ok=True)
    warnings = []
    with tempfile.TemporaryDirectory(prefix=".classroom-", dir=output_path) as temporary:
        stage = Path(temporary) / "course"
        stage.mkdir()
        topic_names = {"без теми","оголошення"}
        directories = {None: "Без теми"}
        for topic in topics:
            name = take_name(topic_names, topic["name"], "Тема")
            directories[topic["topicId"]] = name
            (stage / name).mkdir()
        post_names = {}
        for index, post in enumerate(posts, start=1):
            topic_id = post.get("topicId")
            if topic_id not in directories:
                directories[topic_id] = take_name(topic_names, f"Тема {topic_id}", "Тема")
            topic_folder = directories[topic_id]
            title = post["title"]
            name = take_name(post_names.setdefault(topic_folder, set()), title, "Завдання")
            folder = stage / topic_folder / name
            folder.mkdir(parents=True)
            print(f"[{index}/{len(posts)}] {title}", flush=True)
            (folder / "readme.txt").write_text(post.get("description") or "", encoding="utf-8", newline="")
            attachment_names = {"readme.txt"}
            for material in post.get("materials", []):
                warning = save_material(session, folder, attachment_names, material, post.get("alternateLink"))
                if warning:
                    warnings.append(f"{topic_folder} / {name} / {warning}")
                    print(f"  Увага: {warning}", file=sys.stderr)
        warnings.extend(save_announcements(session,course['id'],stage/'Оголошення',announcements,announcement_metadata))
        if warnings:
            report = take_name(topic_names, "export-warnings", "export-warnings", ".txt")
            (stage / report).write_text("\n".join(warnings) + "\n", encoding="utf-8")
        for name in numbered_names(course["name"], "Курс"):
            destination = output_path / name
            if destination.exists() or destination.is_symlink():
                continue
            try:
                stage.rename(destination)
            except OSError:
                if destination.exists():
                    continue
                raise
            return output / name, len(posts)+len(announcements), len(warnings)


def main():
    import classroom_submit

    parser = argparse.ArgumentParser(description="Експорт завдань і матеріалів Google Classroom.")
    parser.add_argument("--credentials", type=Path, default=DEFAULT_CREDENTIALS, help="Файл OAuth Desktop app.")
    parser.add_argument("--login-again", action="store_true", help="Знову ввійти до Google або змінити акаунт.")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("list", help="Показати назви та ID доступних курсів.")
    export = commands.add_parser("export", help="Завантажити завдання й матеріали одного курсу.")
    export.add_argument("course", help="ID або повна назва курсу зі списку.")
    export.add_argument("--output", type=Path, default=DEFAULT_OUTPUT, help="Батьківська папка для експорту.")
    classroom_submit.add_commands(commands)
    args = parser.parse_args()
    try:
        if args.command in classroom_submit.COMMANDS:
            return classroom_submit.run(args)
        credentials = authorize(args.credentials, args.login_again)
        with open_session(credentials) as session:
            courses = list(pages(session, CLASSROOM, "courses"))
            if args.command == "list":
                for course in courses:
                    print(f"{course['id']}  {course['name']}")
                if not courses:
                    print("Google не повернув жодного курсу для цього акаунта.")
                return 0
            course = get_course(courses, args.course)
            destination, posts, warnings = export_course(session, course, args.output)
        print(f"Записів: {posts}. Попереджень: {warnings}.\n{destination}")
        return 2 if warnings else 0
    except (GoogleAuthError, OAuth2Error) as error:
        print(f"Помилка входу Google ({type(error).__name__}). Спробуй --login-again.", file=sys.stderr)
    except (ExportError, RequestException, OSError, ValueError) as error:
        print(f"Помилка: {error_summary(error)}", file=sys.stderr)
    except KeyboardInterrupt:
        print("Експорт перервано.", file=sys.stderr)
    return 1


if __name__ == "__main__":
    if sys.stdout is not None:
        sys.stdout.reconfigure(encoding="utf-8")
    if sys.stderr is not None:
        sys.stderr.reconfigure(encoding="utf-8")
    sys.exit(main())
