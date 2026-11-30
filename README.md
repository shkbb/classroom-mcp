# classroom-mcp

MCP-сервер і консольна утиліта для студентського акаунта Google Classroom. Підключається до Claude, Cursor або іншого MCP-клієнта, після чого асистент бачить ваші курси, завдання з дедлайнами й оцінками, оголошення викладачів, може вивантажити курс разом із файлами на диск і здати роботу.

Читання працює через офіційні Classroom API і Drive API. Здача робіт іде через прихований браузер: Classroom API дозволяє змінювати роботу студента лише тому Cloud-проєкту, який створив завдання, а завдання створює викладач.

## Що вміє сервер

| Інструмент | Що робить |
| --- | --- |
| `list_courses` | Курси акаунта з ID |
| `list_assignments` | Завдання курсу: дедлайн, стан вашої роботи, оцінка. Фільтр `pending`, `turned_in`, `graded` |
| `get_assignment` | Повний текст завдання, вкладення викладача і ваші прикріплені файли |
| `list_course_materials` | Матеріали курсу: лекції, методички, посилання |
| `list_announcements` | Останні оголошення у стрічці курсу |
| `export_course` | Вивантажує весь курс у папку. Google Docs, Sheets, Slides і Drawings зберігаються як DOCX, XLSX, PPTX і PDF |
| `check_browser_login` | Перевіряє без вікон, чи браузерний профіль увійшов у потрібний акаунт |
| `open_browser_login` | Відкриває вікно браузера для одноразового входу |
| `submit_assignment` | Прикріплює файли й здає роботу у фоні |
| `submission_status` | Результат фонової здачі |

Курс і завдання можна називати за ID, за повною назвою або за унікальним шматком назви: «java», «ПР 3».

## Перед тим як ставити

Сервер працює від імені вашого акаунта, тому кожен користувач створює власний проєкт у Google Cloud. Це безкоштовно і займає хвилин десять. Ключі з цього репозиторію ніхто не отримує, бо їх тут немає.

Деякі університети забороняють сторонні застосунки для своїх акаунтів. Тоді Google покаже `admin_policy_enforced`, і без дозволу адміністратора нічого не вийде.

Здача натискає кнопки в інтерфейсі Classroom, як це робили б ви. Кнопки шукаються за текстом українською, англійською та російською. Якщо Google змінить інтерфейс, цю частину доведеться оновлювати. Правила Google не схвалюють автоматизацію їхнього інтерфейсу, тому користуйтеся здачею на власний розсуд і лише для власних робіт. Читання й експорт через API цього не стосуються.

## Встановлення

Потрібен Python 3.10 або новіший. Chrome чи Edge знадобиться для здачі робіт і для читання оголошень там, де університет закрив до них доступ через API.

```powershell
git clone https://github.com/shkbb/classroom-mcp.git
cd classroom-mcp
py -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

На macOS і Linux замість `py` пишіть `python3`, а замість `.\.venv\Scripts\python.exe` пишіть `.venv/bin/python`.

## Проєкт у Google Cloud

1. Відкрийте [Google Cloud Console](https://console.cloud.google.com/) і створіть новий проєкт. Назва будь-яка.
2. Увімкніть у ньому [Google Classroom API](https://console.cloud.google.com/apis/library/classroom.googleapis.com) і [Google Drive API](https://console.cloud.google.com/apis/library/drive.googleapis.com).
3. Перейдіть у [Google Auth Platform](https://console.cloud.google.com/auth/overview) і натисніть Get started. Тип аудиторії оберіть External. Якщо ваш навчальний акаунт належить домену університету, можна обрати Internal, але це вдається лише тоді, коли проєкт створено в тому ж домені.
4. У розділі Audience залиште режим Testing і додайте свою навчальну адресу в Test users.
5. У розділі Data Access натисніть Add or remove scopes і додайте дозволи з таблиці нижче.
6. У розділі Clients натисніть Create client, оберіть тип Desktop app і завантажте JSON. Покладіть файл у папку репозиторію під назвою `credentials.json` або вкажіть шлях до нього у змінній `CLASSROOM_CREDENTIALS`.

| Дозвіл | Навіщо |
| --- | --- |
| `https://www.googleapis.com/auth/classroom.courses.readonly` | Список курсів |
| `https://www.googleapis.com/auth/classroom.topics.readonly` | Назви тем |
| `https://www.googleapis.com/auth/classroom.coursework.me.readonly` | Завдання, ваші роботи й оцінки |
| `https://www.googleapis.com/auth/classroom.courseworkmaterials.readonly` | Матеріали курсу |
| `https://www.googleapis.com/auth/classroom.announcements.readonly` | Оголошення |
| `https://www.googleapis.com/auth/drive.readonly` | Завантаження вкладень і перевірка вже прикріплених файлів |

Усі дозволи лише на читання. Змінити щось у Classroom через API сервер не може.

У режимі Testing Google видає токен приблизно на 7 днів. Коли він закінчиться, сервер попросить увійти знову. Щоб цього не було, проєкт треба перевести в режим In production. Для особистого користування підтверджувати застосунок у Google не обов'язково: при вході з'явиться попередження про неперевірений застосунок, і його можна пропустити, бо застосунок ваш.

## Перший вхід

Один раз виконайте в терміналі:

```powershell
.\.venv\Scripts\python.exe classroom_export.py list
```

Відкриється браузер із входом Google. Оберіть навчальний акаунт і дайте дозволи. Після цього команда покаже список курсів, а токен збережеться поза репозиторієм, у `%LOCALAPPDATA%\ClassroomExporter` на Windows або `~/.local/share/ClassroomExporter` на macOS і Linux. Сам сервер вікна входу не відкриває. Якщо токен прострочився, він повідомить, яку команду запустити.

Щоб увійти в інший акаунт:

```powershell
.\.venv\Scripts\python.exe classroom_export.py --login-again list
```

## Підключення до клієнта

Claude Code (шляхи підставте свої, абсолютні):

```powershell
claude mcp add classroom --env CLASSROOM_ACCOUNT=student@university.edu -- C:\path\classroom-mcp\.venv\Scripts\python.exe C:\path\classroom-mcp\classroom_mcp.py
```

Claude Desktop, Cursor та інші клієнти з JSON-конфігурацією:

```json
{
  "mcpServers": {
    "classroom": {
      "command": "C:\\path\\classroom-mcp\\.venv\\Scripts\\python.exe",
      "args": ["C:\\path\\classroom-mcp\\classroom_mcp.py"],
      "env": { "CLASSROOM_ACCOUNT": "student@university.edu" }
    }
  }
}
```

Після перезапуску клієнта спитайте щось на кшталт «які завдання з Java я ще не здав?».

## Здача робіт

Для здачі сервер використовує окремий профіль браузера, не ваш звичайний Chrome. У нього треба один раз увійти. Попросіть асистента викликати `open_browser_login` або запустіть самі:

```powershell
.\.venv\Scripts\python.exe classroom_export.py browser-login
```

Увійдіть у навчальний акаунт у вікні, що відкрилося, і закрийте його. Пароль вводите ви, сервер його не бачить. Далі браузер працює без вікон.

`submit_assignment` має три режими:

| Режим | Що відбувається |
| --- | --- |
| `turn_in` | Прикріпити файли й здати |
| `add_files` | Повернути вже здану роботу, дочепити лише відсутні файли й здати знову. Наявні вкладення не видаляються |
| `mark_done` | Позначити виконаним без файлів |

Без `confirm=true` сервер лише перевіряє доступ до завдання і файли, нічого не змінюючи. Асистенту в інструкціях сервера сказано спершу показати вам результат перевірки і здавати тільки після вашої згоди. Файли передаються абсолютними шляхами, до 20 на завдання.

Здача виконується у фоновому процесі, а `submission_status` показує результат. Перед завантаженням утиліта рахує SHA-256 кожного файла і зупиняється, якщо файл змінився після планування. Вже прикріплені файли вона звіряє через Drive API за назвою, розміром і MD5, тож перерваний запуск можна повторити без дублікатів. Зданий файл із такою самою назвою, але іншим вмістом, зупиняє здачу з поясненням. Після успішної здачі зберігається знімок сторінки.

## Консоль без MCP

Усе те саме доступне з терміналу.

```powershell
.\.venv\Scripts\python.exe classroom_export.py list
.\.venv\Scripts\python.exe classroom_export.py export "Назва або ID курсу" --output D:\exports
.\.venv\Scripts\python.exe classroom_read.py announcements "Назва курсу"
```

Структура експорту:

```text
Назва курсу/
├── Назва теми/
│   └── Назва завдання/
│       ├── readme.txt
│       └── Лекція 1.pptx
├── Без теми/
├── Оголошення/
└── export-warnings.txt
```

Посилання, відео YouTube і Google Форми записуються як `.txt` з URL. Якщо файл заборонено завантажувати або Drive не може його конвертувати (ліміт експорту Google Docs 10 МБ), утиліта зберігає посилання і пише причину в `export-warnings.txt`.

Здача з консолі йде через план. Спершу опишіть роботи в маніфесті, шляхи файлів рахуються від папки маніфесту:

```json
{
  "account": "student@university.edu",
  "courses": [
    {
      "course": "Назва або ID курсу",
      "assignments": [
        { "title": "Практична робота 1", "files": ["ПР1.docx", "ПР1.zip"] },
        { "title": "Тест", "files": [], "markAsDone": true }
      ]
    }
  ]
}
```

```powershell
.\.venv\Scripts\python.exe classroom_export.py prepare-submit manifest.json --output plan.json
.\.venv\Scripts\python.exe classroom_export.py start-submit plan.json --check-only
.\.venv\Scripts\python.exe classroom_export.py start-submit plan.json
.\.venv\Scripts\python.exe classroom_export.py submit-status ID_ЗАПУСКУ
```

## Налаштування

| Змінна | Значення за замовчуванням | Що задає |
| --- | --- | --- |
| `CLASSROOM_CREDENTIALS` | `credentials.json` у папці репозиторію | Файл OAuth-клієнта |
| `CLASSROOM_ACCOUNT` | немає | Навчальна адреса для здачі й читання стрічки через браузер |
| `CLASSROOM_EXPORT_DIR` | `~/classroom-exports` | Куди вивантажувати курси |
| `CLASSROOM_DATA_DIR` | `%LOCALAPPDATA%\ClassroomExporter` або `~/.local/share/ClassroomExporter` | Токен, браузерний профіль, журнали здачі |
| `CLASSROOM_BROWSER` | знайдений Chrome або Edge | Шлях до браузера |

`credentials.json`, токен і браузерний профіль дають доступ до вашого акаунта. Не комітьте їх і нікому не пересилайте. `.gitignore` вже виключає `credentials.json`, а все інше лежить поза репозиторієм.

Якщо університет блокує дозвіл на оголошення і API повертає 403, `list_announcements` читає стрічку курсу через браузерний профіль. Для цього потрібен вхід через `browser-login`.

## Тести

```powershell
.\.venv\Scripts\python.exe -X utf8 -m unittest -v
```

Тести здачі запускають справжній Chrome без вікна на локальній сторінці, тому Chrome або Edge має бути встановлений.

## Ліцензія

MIT, див. [LICENSE](LICENSE).
