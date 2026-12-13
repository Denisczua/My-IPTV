import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import URLError

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import filter_ru_ua as f
import movie_sources as providers
import ru_ua_content as content


A = ['#EXTINF:-1 tvg-id="A" tvg-logo="logo" group-title="Кино",Название',
     '#EXTVLCOPT:http-referrer=https://example.org/',
     'https://example.org/a.m3u8|User-Agent=OTTPlayer']
B = ['#EXTINF:-1 tvg-id="B",Другой канал', 'https://example.org/b']


def playlist(*blocks):
    return '#EXTM3U\n'+'\n'.join(line for block in blocks for line in block)+'\n'


class ExternalParsingTests(unittest.TestCase):
    def test_srt_regression_keeps_neighbours_and_options_verbatim(self):
        text = playlist(A, ['#EXTINF:-1,Unsupported', 'srt://example.org:5001'], B)
        with self.assertLogs(level='WARNING') as logs:
            blocks, skipped = f.parse_external(text, 'https://upstream/ukr.m3u')
        self.assertEqual(blocks, [A, B])
        self.assertEqual(skipped[0]['line'], 6)
        self.assertIn('https://upstream/ukr.m3u:6', logs.output[0])
        with self.assertRaises(ValueError):
            f.parse(text)  # Local/output validation is still strict.

    def test_orphan_does_not_discard_preceding_valid_record(self):
        text = playlist(A)+ 'https://example.org/orphan\n'+'\n'.join(B)+'\n'
        blocks, issues = f.parse_external(text, 'source')
        self.assertEqual(blocks, [A, B])
        self.assertEqual(issues, [{'line': 5, 'reason': 'Orphan stream URL'}])

    def test_bad_record_never_donates_headers_or_url(self):
        for bad in [ ['#EXTINF:wrong,Bad', '#EXTVLCOPT:http-referrer=https://wrong/', 'https://wrong/'],
                     ['#EXTINF:-1,', 'https://wrong/'],
                     ['#EXTINF:-1 tvg-id="unclosed,Bad', 'https://wrong/'],
                     ['#EXTINF:-1,Bad', 'mms://wrong/'],
                     ['#EXTINF:-1,Bad', '[NO PUBLIC STREAM]'],
                     ['#EXTINF:-1,Bad'] ]:
            with self.subTest(bad=bad):
                blocks, issues = f.parse_external(playlist(A, bad, B), 'source')
                self.assertEqual(blocks, [A, B])
                self.assertTrue(issues)

    def test_empty_html_hls_and_mostly_broken_are_not_snapshots(self):
        bad = ['#EXTINF:bad,X', 'https://example.org/bad']
        for text in ['<html>500 error</html>', '#EXTM3U\n', playlist(bad),
                     '#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=100\nchild.m3u8\n',
                     playlist(A, *[bad]*5)]:
            with self.subTest(text=text), self.assertRaises(ValueError):
                f.parse_external(text, 'source')

    def test_bom_crlf_and_trailing_truncated_entry(self):
        blocks, issues = f.parse_external('\ufeff'+playlist(A).replace('\n','\r\n')+'#EXTINF:-1,Bad\r\n', 'source')
        self.assertEqual(blocks, [A])
        self.assertEqual(issues[0]['reason'], 'Truncated channel')


class SnapshotTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.data = Path(self.temp.name)
        self.patch = patch.object(f, 'DATA', self.data)
        self.patch.start()
        self.addCleanup(self.patch.stop)
        self.urls = {'rus':'https://source/rus', 'ukr':'https://source/ukr'}
        self.patch_urls = patch.object(f, 'LANG_URLS', self.urls)
        self.patch_urls.start()
        self.addCleanup(self.patch_urls.stop)
        for lang in self.urls:
            (self.data/f'iptv-org-{lang}.m3u').write_text(playlist(A,B),encoding='utf-8')

    def test_single_bad_record_is_logged_and_clean_snapshot_saved(self):
        dirty = playlist(A, ['#EXTINF:-1,Bad','srt://example.org:5001'], B)
        with patch.object(f.urllib.request, 'urlopen', side_effect=lambda *a,**k:io.BytesIO(dirty.encode())):
            index, urls = f.language_index(True)
        self.assertEqual(index['A'], {'rus','ukr'})
        self.assertEqual(f.parse((self.data/'iptv-org-ukr.m3u').read_text(encoding='utf-8')), [A,B])
        audit = json.loads((self.data/'metadata-refresh-report.json').read_text())
        self.assertEqual(audit['sources'][self.urls['ukr']]['skipped_records'][0]['line'],6)

    def test_network_html_empty_and_severe_drop_use_unchanged_snapshot(self):
        before = {p:p.read_bytes() for p in self.data.glob('*.m3u')}
        for payload in [None, b'<html>500</html>', b'#EXTM3U\n']:
            with self.subTest(payload=payload):
                def download(*a, **k):
                    if payload is None:raise URLError('offline')
                    return io.BytesIO(payload)
                with patch.object(f.urllib.request, 'urlopen',side_effect=download):
                    self.assertEqual(f.language_index(True)[0]['A'],{'rus','ukr'})
                self.assertEqual(before,{p:p.read_bytes() for p in before})
        for lang in self.urls:
            p=self.data/f'iptv-org-{lang}.m3u'
            p.write_text(playlist(*[[f'#EXTINF:-1 tvg-id="X{i}",X{i}',f'https://x/{i}'] for i in range(10)]),encoding='utf-8')
        with patch.object(f.urllib.request,'urlopen',side_effect=lambda *a,**k:io.BytesIO(playlist(A).encode())):
            self.assertEqual(len(f.language_index(True)[0]),10)

    def test_no_valid_cache_fails_and_keeps_working_outputs(self):
        for p in self.data.glob('*.m3u'):p.write_text('<html>bad cache</html>',encoding='utf-8')
        working=self.data/'playlist-ottplayer.m3u';working.write_bytes(playlist(A).encode())
        before=working.read_bytes()
        with patch.object(f.urllib.request,'urlopen',side_effect=URLError('offline')),self.assertRaises(ValueError):
            f.language_index(True)
        self.assertEqual(working.read_bytes(),before)

    def test_programming_errors_are_not_hidden_by_cache(self):
        with patch.object(f.urllib.request,'urlopen',side_effect=TypeError('bug')),self.assertRaises(TypeError):
            f.language_index(True)

    def test_disk_failure_is_not_reported_as_success(self):
        with patch.object(f.urllib.request,'urlopen',side_effect=lambda *a,**k:io.BytesIO(playlist(A,B).encode())), \
             patch.object(f,'atomic',side_effect=OSError('disk full')),self.assertRaises(OSError):
            f.language_index(True)

    def test_both_json_sources_fall_back_on_network_and_schema_errors(self):
        feeds={'feeds':{f'C{i}@HD':['rus'] for i in range(1000)}}
        flagged={'total_channels':1000,'flagged_channels':{'Adult':{'categories':['xxx'],'is_nsfw':True}}}
        fp=self.data/'iptv-org-feed-languages.json';cp=self.data/'iptv-org-content.json'
        fp.write_text(json.dumps(feeds),encoding='utf-8');cp.write_text(json.dumps(flagged),encoding='utf-8')
        before=(fp.read_bytes(),cp.read_bytes())
        for payload in [None,b'{}',b'[]',b'not-json',json.dumps([{'channel':'X'}]*1000).encode()]:
            def download(*a,**k):
                if payload is None:raise URLError('offline')
                return io.BytesIO(payload)
            with patch.object(f.urllib.request,'urlopen',side_effect=download):
                self.assertEqual(len(f.feed_languages(True)),1000)
                self.assertEqual(content.metadata(self.data,f.save_json,f.now,True),flagged['flagged_channels'])
            self.assertEqual((fp.read_bytes(),cp.read_bytes()),before)

    def test_valid_json_refresh_and_invalid_cache_recovery(self):
        feeds=[{'channel':f'C{i}','id':'HD','languages':['rus']} for i in range(1000)]
        with patch.object(f.urllib.request,'urlopen',return_value=io.BytesIO(json.dumps(feeds).encode())):
            self.assertEqual(len(f.feed_languages(True)),1000)
        channels=[{'id':f'C{i}','categories':[],'is_nsfw':False} for i in range(1000)]
        (self.data/'iptv-org-content.json').write_text('broken',encoding='utf-8')
        with patch.object(f.urllib.request,'urlopen',return_value=io.BytesIO(json.dumps(channels).encode())):
            self.assertEqual(content.metadata(self.data,f.save_json,f.now,True),{})

    def test_provider_cache_survives_bad_download_and_is_consumed(self):
        source='https://provider/index.m3u'
        with patch.object(providers,'CACHE',self.data):
            path=providers.cache_path(source);path.write_text(playlist(A,B),encoding='utf-8');before=path.read_bytes()
            for value in [b'<html>error</html>',b'#EXTM3U\n']:
                with patch.object(providers,'download',return_value=(value,source,None)):
                    row=providers.fetch_one(('Test',source))
                self.assertFalse(row['ok']);self.assertTrue(row['cache_fallback'])
                self.assertEqual(path.read_bytes(),before)
                self.assertEqual([x[-1] for x in providers.entries({'sources':[row]})],[A,B])


if __name__ == '__main__':
    unittest.main()
