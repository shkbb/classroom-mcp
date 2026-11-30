"""Published Classroom announcements from the API or the authenticated stream UI."""
import base64
import json
import re
from datetime import datetime, timezone
from urllib.parse import parse_qs, urlsplit

import classroom_export as exporter


STREAM_CARDS = "main [data-stream-item-id]"
EXTRACT_CARDS = """els => els
  .filter(e => !e.parentElement.closest('[data-stream-item-id]'))
  .filter(e => /^(Автор допису:|Posted by|Post author:|Author:)/i.test(e.querySelector('h2')?.textContent?.trim() || ''))
  .map(e => {
    const heading=e.querySelector('h2').textContent.trim();
    const body=e.querySelector('.n8F6Jd');
    const text=body?.querySelector('.pco8Kc')?.innerText;
    if (text === undefined) throw new Error('Announcement text selector changed');
    const links=Array.from(body.querySelectorAll('a[href]')).map(a=>({
      url:a.href,title:a.innerText.trim() || a.getAttribute('aria-label') || a.getAttribute('title') || a.href
    }));
    return {id:e.dataset.streamItemId, text, author:heading.replace(/^[^:]+:\\s*/,''),
      displayTime:e.querySelector('.JZk9qf .jzdBjc')?.textContent?.trim() || '', links};
  })"""


def link_material(link):
    url=link['url'];host=urlsplit(url).hostname or ''
    if host in {'drive.google.com','docs.google.com'}:
        match=re.search(r'/d/([\w-]+)',url)
        file_id=match.group(1) if match else parse_qs(urlsplit(url).query).get('id',[None])[0]
        if file_id:
            return {'driveFile':{'driveFile':{'id':file_id,'title':link['title'],'alternateLink':url}}}
    return {'link':{'title':link['title'],'url':url}}


def read_browser_announcements(course_id, account=None, max_scrolls=200):
    from classroom_submit import hidden_browser,ensure_account,LoginRequired
    encoded=base64.b64encode(str(course_id).encode()).decode().rstrip('=')
    course_url='https://classroom.google.com/c/'+encoded
    with hidden_browser() as context:
        page=context.new_page()
        page.goto(course_url,wait_until='domcontentloaded')
        if account:
            ensure_account(page,account)
        elif urlsplit(page.url).hostname=='accounts.google.com':
            raise LoginRequired('Потрібен вхід у фоновий профіль Classroom для читання оголошень.')
        page.locator('main').wait_for(state='visible',timeout=20000)
        # Load the oldest stream cards too. Repeated stable bottoms are required
        # because Classroom appends batches asynchronously.
        stable=0;previous=None
        for _ in range(max_scrolls):
            page.evaluate('window.scrollTo(0,document.body.scrollHeight)')
            page.wait_for_timeout(750)
            marker=page.locator(STREAM_CARDS).evaluate_all("els=>[...new Set(els.map(e=>e.dataset.streamItemId))].join(',')")
            metric=page.evaluate('({height:document.body.scrollHeight,bottom:window.scrollY+window.innerHeight})')
            current=(marker,metric['height'])
            stable=stable+1 if current==previous and metric['bottom']>=metric['height']-3 else 0
            previous=current
            if stable>=4:break
        else:
            raise exporter.ExportError('Стрічка не завершила завантаження; повноту оголошень не підтверджено.')
        raw=page.locator(STREAM_CARDS).evaluate_all(EXTRACT_CARDS)
        result=[]
        for item in raw:
            result.append({
                'id':item['id'],'courseId':str(course_id),'text':item['text'],
                'author':item['author'],'displayTime':item['displayTime'],
                'state':'PUBLISHED','alternateLink':course_url+'/p/'+base64.b64encode(item['id'].encode()).decode().rstrip('='),
                'materials':[link_material(link) for link in item['links']],
                'source':'browser','capturedAt':datetime.now(timezone.utc).isoformat(),
            })
        return result


def read_announcements(session,course_id,account=None):
    try:
        rows=list(exporter.pages(session,f'{exporter.CLASSROOM}/{course_id}/announcements','announcements',announcementStates='PUBLISHED'))
        return rows,{'source':'api','complete':True}
    except exporter.RequestException as error:
        if error.response is None or error.response.status_code!=403:raise
        rows=read_browser_announcements(course_id,account)
        return rows,{'source':'browser','complete':True,'apiUnavailable':'Google API 403; використано вже авторизований прихований браузер.'}


def save_announcements(session,course_id,folder,rows,metadata):
    folder.mkdir(parents=True,exist_ok=True)
    names=set();warnings=[]
    for item in rows:
        first_line=next((line.strip() for line in item.get('text','').splitlines() if line.strip()),'Оголошення')[:100]
        label=(item.get('displayTime') or item.get('creationTime') or '')+' '+first_line+' '+item['id']
        name=exporter.take_name(names,label.strip(),'Оголошення')
        target=folder/name;target.mkdir()
        (target/'readme.txt').write_text(item.get('text',''),encoding='utf8')
        (target/'metadata.json').write_text(json.dumps(item,ensure_ascii=False,indent=2),encoding='utf8')
        used={'readme.txt','metadata.json'}
        for material in item.get('materials',[]):
            warning=exporter.save_material(session,target,used,material,item.get('alternateLink'))
            if warning:warnings.append(name+' / '+warning)
    manifest={'courseId':str(course_id),'capturedAt':datetime.now(timezone.utc).isoformat(),**metadata,'announcements':rows}
    (folder/'announcements.json').write_text(json.dumps(manifest,ensure_ascii=False,indent=2),encoding='utf8')
    return warnings
