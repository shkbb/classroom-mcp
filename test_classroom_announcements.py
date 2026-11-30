import json,tempfile,unittest
from pathlib import Path
from unittest.mock import patch
import requests
import classroom_announcements as ca

class AnnouncementTests(unittest.TestCase):
    def test_api_keeps_full_text_and_attachments(self):
        rows=[{'id':'1','text':'ПІБ\nГрупа\nВикладач','materials':[{'link':{'title':'Лекція','url':'https://example.edu'}}]}]
        with patch.object(ca.exporter,'pages',return_value=iter(rows)) as pages:
            actual,metadata=ca.read_announcements(None,'123')
        self.assertEqual(actual,rows);self.assertEqual(metadata['source'],'api')
        self.assertEqual(pages.call_args.kwargs['announcementStates'],'PUBLISHED')

    def test_403_uses_hidden_browser_without_new_login(self):
        response=requests.Response();response.status_code=403
        error=requests.HTTPError(response=response)
        with patch.object(ca.exporter,'pages',side_effect=error),patch.object(ca,'read_browser_announcements',return_value=[{'id':'2'}]) as browser:
            rows,metadata=ca.read_announcements(None,'123')
        browser.assert_called_once_with('123',None)
        self.assertEqual(rows,[{'id':'2'}]);self.assertTrue(metadata['complete'])

    def test_transport_error_is_not_reported_as_empty_stream(self):
        with patch.object(ca.exporter,'pages',side_effect=requests.ConnectionError('offline')):
            with self.assertRaises(requests.ConnectionError):ca.read_announcements(None,'123')

    def test_export_preserves_text_and_metadata(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp);text='ПІБ Студента\nГрупа\nПІБ Викладача'
            rows=[{'id':'123','text':text,'author':'Ананченко Олексій Євгенович'}]
            self.assertEqual(ca.save_announcements(None,'456',root,rows,{'source':'browser','complete':True}),[])
            self.assertEqual(next(root.glob('*/readme.txt')).read_text(encoding='utf8'),text)
            self.assertEqual(json.loads((root/'announcements.json').read_text(encoding='utf8'))['announcements'],rows)

    def test_drive_attachment_and_web_link(self):
        m=ca.link_material({'url':'https://drive.google.com/file/d/FILE_ID/view','title':'Шаблон.docx'})
        self.assertEqual(m['driveFile']['driveFile']['id'],'FILE_ID')
        self.assertEqual(ca.link_material({'url':'https://youtu.be/abc','title':'Лекція'})['link']['title'],'Лекція')

if __name__=='__main__':unittest.main()
