"""Read Classroom without starting an interactive sign-in window."""
import argparse
import json
from pathlib import Path
import classroom_export as exporter

def main():
    parser = argparse.ArgumentParser(description='Читання Classroom без вікон входу.')
    commands = parser.add_subparsers(dest='command', required=True)
    commands.add_parser('courses')
    course = commands.add_parser('course')
    course.add_argument('course')
    course.add_argument('--output', type=Path, required=True)
    announcements = commands.add_parser('announcements')
    announcements.add_argument('course')
    announcements.add_argument('--output', type=Path)
    export = commands.add_parser('export')
    export.add_argument('course')
    export.add_argument('--output', type=Path, default=exporter.DEFAULT_OUTPUT)
    args = parser.parse_args()
    credentials = exporter.authorize(exporter.DEFAULT_CREDENTIALS, False, interactive=False)
    with exporter.open_session(credentials) as session:
        courses = list(exporter.pages(session, exporter.CLASSROOM, 'courses'))
        if args.command == 'courses':
            for item in courses:
                print(item['id'], item['name'])
            return 0
        selected = exporter.get_course(courses, args.course)
        if args.command == 'export':
            destination, posts, warnings = exporter.export_course(session, selected, args.output)
            print(json.dumps({'folder':str(destination),'posts':posts,'warnings':warnings}, ensure_ascii=False))
            return 2 if warnings else 0
        cid = selected['id']
        if args.command == 'announcements':
            # Стрічка курсу: оголошення викладача, лише читання.
            items = list(exporter.pages(session, f'{exporter.CLASSROOM}/{cid}/announcements', 'announcements',
                                        announcementStates='PUBLISHED'))
            for item in sorted(items, key=lambda a: a.get('creationTime', '')):
                changed = f" (змінено {item['updateTime'][:16]})" if item.get('updateTime', '')[:16] != item.get('creationTime', '')[:16] else ''
                print(f"=== {item.get('creationTime', '')[:16].replace('T', ' ')} UTC{changed}")
                print(item.get('text', '').strip())
                for material in item.get('materials', []):
                    kind, value = next(iter(material.items()))
                    title = (value.get('driveFile') or value).get('title') or value.get('url') or kind
                    print(f'  [вкладення] {title}')
                print()
            if args.output:
                args.output.parent.mkdir(parents=True, exist_ok=True)
                args.output.write_text(json.dumps(items, ensure_ascii=False, indent=2), encoding='utf-8')
            return 0
        works = list(exporter.pages(session,f'{exporter.CLASSROOM}/{cid}/courseWork',
            'courseWork',courseWorkStates='PUBLISHED'))
        mine = {row['courseWorkId']:row for row in exporter.pages(session,
            f'{exporter.CLASSROOM}/{cid}/courseWork/-/studentSubmissions','studentSubmissions',userId='me')}
        for work in works:
            work['mySubmission'] = mine.get(work['id'])
        result = {
            'course':selected,
            'topics':list(exporter.pages(session,f'{exporter.CLASSROOM}/{cid}/topics','topic')),
            'courseWork':works,
            'courseWorkMaterials':list(exporter.pages(session,f'{exporter.CLASSROOM}/{cid}/courseWorkMaterials',
                'courseWorkMaterial',courseWorkMaterialStates='PUBLISHED')),
        }
        from classroom_announcements import read_announcements
        result['announcements'],result['announcementExport']=read_announcements(session,cid)
        args.output.parent.mkdir(parents=True,exist_ok=True)
        args.output.write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding='utf-8')
        print(args.output.resolve())
    return 0

if __name__ == '__main__':
    import sys
    sys.stdout.reconfigure(encoding='utf-8')
    try:
        raise SystemExit(main())
    except exporter.AuthenticationRequired as error:
        print('AUTH_REQUIRED: '+str(error),file=sys.stderr)
        raise SystemExit(3)
