"""Classroom features the public API does not offer, through the tool's headless browser profile.

The Classroom API has no endpoints for comments, and it only lets the Cloud project that created
an assignment change a student's work. Comments, question answers, documents created from the work
page, the people list, course links and invitations are therefore read and written on the web page.
Every function opens its own page in the shared hidden profile and returns plain data.
"""
import base64
import re
import time

import classroom_submit as submitter

PRIVATE_HEADING = r"^(Приватні коментарі|Private comments|Личные комментарии)$"
PRIVATE_OPEN = r"(Додати коментар для викладача|Add comment to|Add private comment|Добавить комментарий для)"
PRIVATE_BOX = r"(приватний коментар|private comment|личный комментарий)"
POST_BUTTON = r"^(Опублікувати|Post|Опубликовать|Надіслати|Send)$"
CLASS_COMMENT_OPEN = r"^(Додати коментар|Add class comment|Add comment|Добавить комментарий)"
CLASS_COMMENT_BOX = r"(коментар до курсу|class comment|комментарий к курсу|Додати коментар)"
COMMENT_COUNT = r"(\d+)\s*(коментар|class comment|комментари)"
ANSWER_BOX = r"^(Ваша відповідь|Your answer|Ваш ответ)$"
CREATE_ITEMS = {"document": r"^(Документи|Docs|Документы)$", "presentation": r"^(Презентації|Slides|Презентации)$",
                "spreadsheet": r"^(Таблиці|Sheets|Таблицы)$", "drawing": r"^(Малюнки|Drawings|Рисунки)$"}
JOIN_BUTTON = r"^(Приєднатися|Join|Присоединиться)$"
# Material icon ligatures and menu labels that inner_text returns as separate lines.
ICON_TEXT = re.compile(r"^(more_vert|book|assignment|assignment_ind|attach_file|comment|people|"
                       r"Більше варіантів|More options|Другие варианты)$")
CLASS_CODE_BOX = r"(Код курсу|Class code|Код курса)"


def course_path(course_id):
    """Classroom web URLs use the base64 form of the numeric course ID."""
    return base64.b64encode(str(course_id).encode()).decode().rstrip("=")


def open_page(page, url, account, settle_ms=2500):
    page.goto(url, wait_until="domcontentloaded")
    if account:
        submitter.ensure_account(page, account)
    page.get_by_role("main").first.wait_for(state="visible", timeout=30000)
    page.wait_for_timeout(settle_ms)


def text_lines(locator):
    return [line.strip() for line in locator.inner_text(timeout=15000).splitlines() if line.strip()]


def section(lines, start, stops):
    """Lines after the first line matching start, up to the first line matching any stop pattern."""
    begin = next((index for index, line in enumerate(lines) if re.search(start, line, re.I)), None)
    if begin is None:
        return []
    result = []
    for line in lines[begin + 1:]:
        if any(re.search(stop, line, re.I) for stop in stops):
            break
        result.append(line)
    return result


# Private comments on the student's own work.

PRIVATE_STOPS = [PRIVATE_OPEN, PRIVATE_BOX, r"(можете бачити лише ви|only you and your teacher|видны только)"]


def read_private_comments(page, url, account):
    open_page(page, url, account)
    side = page.get_by_role("complementary").first
    return section(text_lines(side), PRIVATE_HEADING, PRIVATE_STOPS)


def post_private_comment(page, url, account, text):
    open_page(page, url, account)
    side = page.get_by_role("complementary").first
    before = section(text_lines(side), PRIVATE_HEADING, PRIVATE_STOPS)
    opener = side.get_by_role("button", name=re.compile(PRIVATE_OPEN, re.I)).first
    if opener.count() and opener.is_visible():
        opener.click()
    box = side.get_by_role("textbox", name=re.compile(PRIVATE_BOX, re.I)).first
    box.wait_for(state="visible", timeout=15000)
    box.fill(text)
    post = side.get_by_role("button", name=re.compile(POST_BUTTON, re.I)).first
    wait_enabled(post)
    post.click()
    return wait_for_new_text(lambda: section(text_lines(side), PRIVATE_HEADING, PRIVATE_STOPS), before, text)


def wait_enabled(button, seconds=15):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if button.is_visible() and button.is_enabled():
            return
        time.sleep(.3)
    raise submitter.SubmissionError("Кнопка публікації не стала активною.")


def wait_for_new_text(read, before, text, seconds=30):
    """Classroom shows a posted comment in the list; compare with the list before posting."""
    first_line = text.strip().splitlines()[0][:60]
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        current = read()
        if len(current) > len(before) and any(first_line in line for line in current):
            return current
        time.sleep(.5)
    raise submitter.SubmissionError("Classroom не показав опублікований коментар. Перевірте сторінку вручну.")


# Course stream: posts and class comments.

def stream_posts(page, course_id, account, limit=10, expand_comments=True):
    """Posts of the course stream with their visible class comments, newest first."""
    open_page(page, f"https://classroom.google.com/c/{course_path(course_id)}", account)
    main = page.get_by_role("main").first
    if expand_comments:
        for toggle in main.get_by_role("button", name=re.compile(COMMENT_COUNT, re.I)).all()[:limit]:
            try:
                toggle.click(timeout=3000)
                page.wait_for_timeout(400)
            except Exception:
                continue
    posts = []
    for heading in main.get_by_role("heading", level=2).all():
        if len(posts) >= limit:
            break
        # The post is the largest ancestor that still holds exactly one level-2 heading.
        container = heading.locator("xpath=ancestor::*[count(.//h2 | .//*[@role='heading' and @aria-level='2'])=1]"
                                    "[last()]")
        if not container.count():
            continue
        lines = [line for line in text_lines(container.first) if not ICON_TEXT.match(line)]
        title = heading.inner_text().strip()
        comments = section(lines, COMMENT_COUNT, [CLASS_COMMENT_OPEN, CLASS_COMMENT_BOX])
        posts.append({"heading": title, "text": "\n".join(lines[:25]), "comments": comments})
    return posts


def post_stream_comment(page, course_id, account, post_match, text):
    """Add a class comment under the stream post whose text contains post_match."""
    open_page(page, f"https://classroom.google.com/c/{course_path(course_id)}", account)
    main = page.get_by_role("main").first
    target = main.get_by_text(post_match, exact=False).first
    if not target.count():
        raise submitter.SubmissionError(f"У стрічці немає допису з текстом «{post_match}».")
    container = target.locator("xpath=ancestor::*[.//button[starts-with(@aria-label,'Додати коментар') or "
                               "starts-with(@aria-label,'Add class comment') or "
                               "starts-with(@aria-label,'Add comment')]][1]").first
    before = text_lines(container)
    container.get_by_role("button", name=re.compile(CLASS_COMMENT_OPEN, re.I)).first.click()
    box = container.get_by_role("textbox").first
    box.wait_for(state="visible", timeout=15000)
    box.fill(text)
    post = container.get_by_role("button", name=re.compile(POST_BUTTON, re.I)).first
    wait_enabled(post)
    post.click()
    wait_for_new_text(lambda: text_lines(container), before, text)
    return {"post": post_match, "posted": True}


# Question assignments (short answer, multiple choice).

def answer_question(page, client, item, account, answer, choice):
    """Fill the answer on a Classroom question and turn it in; the API confirms the stored answer."""
    open_page(page, item["url"], account)
    if choice:
        option = page.get_by_role("radio", name=re.compile(rf"^{re.escape(answer)}$", re.I)).first
        option.wait_for(state="visible", timeout=15000)
        option.check()
    else:
        box = page.get_by_role("textbox", name=re.compile(ANSWER_BOX, re.I)).first
        box.wait_for(state="visible", timeout=15000)
        box.fill(answer)
    button = page.get_by_role("button", name=re.compile(submitter.TURN_IN, re.I)).first
    wait_enabled(button)
    button.click()
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        submission = client.submission(item)
        if submission.get("state") == "TURNED_IN":
            stored = (submission.get("shortAnswerSubmission") or submission.get("multipleChoiceSubmission") or {})
            return {"state": "TURNED_IN", "storedAnswer": stored.get("answer")}
        for role in ("dialog", "alertdialog"):
            for dialog in page.get_by_role(role).all():
                submitter.click_visible(dialog, "button", submitter.TURN_IN)
        time.sleep(.5)
    raise submitter.SubmissionError("Classroom не підтвердив здачу відповіді.")


# Google Docs, Slides, Sheets or Drawings created from the work page.

def create_document(page, client, item, account, kind):
    """Add or create → Docs/Slides/Sheets/Drawings: Classroom creates a file named after the work."""
    def drive_ids():
        attachments = client.submission(item).get("assignmentSubmission", {}).get("attachments", [])
        return {a["driveFile"]["id"] for a in attachments if "driveFile" in a}

    before = drive_ids()
    open_page(page, item["url"], account)
    add = page.get_by_role("button", name=re.compile(submitter.ADD_BUTTON, re.I)).first
    add.wait_for(state="visible", timeout=30000)
    add.click()
    pages_before = len(page.context.pages)
    page.get_by_role("menuitem", name=re.compile(CREATE_ITEMS[kind], re.I)).first.click(timeout=15000)
    deadline = time.monotonic() + 45
    while time.monotonic() < deadline:
        created = drive_ids() - before
        if created:
            # Classroom opens the new file in another tab; it is not needed here.
            for extra in page.context.pages[pages_before:]:
                if extra != page:
                    extra.close()
            attachments = client.submission(item).get("assignmentSubmission", {}).get("attachments", [])
            files = [a["driveFile"] for a in attachments if "driveFile" in a and a["driveFile"]["id"] in created]
            return [{"id": f["id"], "title": f.get("title"), "url": f.get("alternateLink")} for f in files]
        time.sleep(1)
    raise submitter.SubmissionError("Classroom не підтвердив створення документа.")


# People, links and invitations.

def course_people(page, course_id, account):
    open_page(page, f"https://classroom.google.com/r/{course_path(course_id)}/sort-name", account)
    lines = text_lines(page.get_by_role("main").first)
    classmates_heading = r"^(Одногрупники|Однокурсники|Учні|Classmates|Students|Учащиеся|Одноклассники)$"
    teachers = section(lines, r"^(Викладачі|Teachers|Преподаватели)$", [classmates_heading])
    classmates = section(lines, classmates_heading, [r"^$"])
    # Drop counters such as "25 учнів" and sort controls; keep the names.
    clean = lambda names: [name for name in names
                           if not re.match(r"^\d+\s*(учн|студент|student|однокурс|classmate)", name, re.I)
                           and not re.search(r"(Сортувати|Sort by|Сортировать)", name, re.I)]
    return {"teachers": clean(teachers), "classmates": len(clean(classmates))}


def course_links(page, course_id, account):
    open_page(page, f"https://classroom.google.com/c/{course_path(course_id)}", account)
    links = {}
    for anchor in page.locator("a[href]").all():
        href = anchor.get_attribute("href") or ""
        if "meet.google.com" in href and "meet" not in links:
            links["meet"] = href.split("?")[0]
        elif "calendar.google.com" in href and "calendar" not in links:
            links["calendar"] = href.split("&authuser")[0]
        elif "drive.google.com/drive/folders" in href and "driveFolder" not in links:
            links["driveFolder"] = href.split("?")[0]
    return links


def invitations(page, account):
    """Course invitations on the Classroom home page (cards with a Join button)."""
    open_page(page, "https://classroom.google.com/h", account)
    found = []
    for button in page.get_by_role("button", name=re.compile(JOIN_BUTTON, re.I)).all():
        card = button.locator("xpath=ancestor::*[.//a or .//h2][1]")
        lines = text_lines(card.first) if card.count() else []
        found.append({"course": lines[0] if lines else "", "details": lines[1:4]})
    return found


def join_course(page, account, code=None, course_name=None):
    """Join by class code, or accept the home-page invitation for course_name."""
    open_page(page, "https://classroom.google.com/h", account)
    if course_name:
        for button in page.get_by_role("button", name=re.compile(JOIN_BUTTON, re.I)).all():
            card = button.locator("xpath=ancestor::*[.//a or .//h2][1]")
            if card.count() and course_name.casefold() in card.first.inner_text().casefold():
                button.click()
                page.wait_for_timeout(4000)
                return {"joined": course_name}
        raise submitter.SubmissionError(f"Запрошення до «{course_name}» на головній сторінці немає.")
    page.goto("https://classroom.google.com/h?joinClass=true", wait_until="domcontentloaded")
    opener = page.get_by_role("button", name=re.compile(r"(Приєднатися до курсу|Join class|Присоединиться к курсу)", re.I))
    if opener.count():
        opener.first.click()
    box = page.get_by_role("textbox", name=re.compile(CLASS_CODE_BOX, re.I)).first
    box.wait_for(state="visible", timeout=15000)
    box.fill(code)
    join = page.get_by_role("button", name=re.compile(JOIN_BUTTON, re.I)).last
    wait_enabled(join)
    join.click()
    page.wait_for_timeout(5000)
    return {"joinedWithCode": code, "url": page.url}
