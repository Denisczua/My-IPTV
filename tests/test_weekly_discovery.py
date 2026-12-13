import copy
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
import filter_ru_ua as common
import main_catalogue as main
import weekly_discovery as weekly
import personal_playlist as personal


BLOCK=['#EXTINF:-1 tvg-id="New.ua" tvg-logo="logo" group-title="Old",Новий канал',
       '#EXTVLCOPT:http-referrer=https://owner.example/', 'https://owner.example/live.m3u8']


def variant(language='ru'):
    now=datetime.now(timezone.utc)
    return {'block':BLOCK[:],'sources':[],'history':[
        {'at':(now-timedelta(seconds=seconds)).isoformat(),'result':'ok','region':'CZ',
         'egress_sha256':'a'*64,'measurement_version':3,'observation_id':str(seconds).zfill(64),
         'audio_decoded':True,'video_continuous':True,'audio_continuous':True,'hls_live':True,
         'media':{'width':1280,'height':720,'selected_audio_index':1,'default_audio_index':1,
                  'audio_language':'ukr' if language=='uk' else 'rus','video_codec':'h264','audio_codec':'aac'},
         'speech_language':{'language':language,'probability':.99,'speech_seconds':10,'characters':60}}
        for seconds in (1400,700,10)]}


SOURCE={'attestation':{'reviewed_at':common.now(),'evidence':'https://owner.example/live',
                        'method':'Exact anonymous HLS published on official broadcaster page'}}


class AdmissionTests(unittest.TestCase):
    def test_requires_three_spaced_cz_decoded_checks_and_default_spoken_language(self):
        self.assertTrue(weekly.eligible('New.ua',variant(),SOURCE)[0])
        self.assertEqual(weekly.eligible('New.ua',variant('uk'),SOURCE)[2],'ukr')
        edits=[lambda v:v['history'].pop(),
               lambda v:[h.update(region='US') for h in v['history']],
               lambda v:[h.pop('egress_sha256') for h in v['history']],
               lambda v:[h.update(measurement_version=2) for h in v['history']],
               lambda v:v['history'][-1].update(audio_continuous=False),
               lambda v:v['history'][-1]['media'].update(default_audio_index=2),
               lambda v:v['history'][-1]['media'].update(video_codec='unknown'),
               lambda v:[h['speech_language'].update(language='en') for h in v['history']],
               lambda v:[h['speech_language'].update(probability=.7) for h in v['history']]]
        for edit in edits:
            v=variant();edit(v)
            with self.subTest(edit=edit):self.assertFalse(weekly.eligible('New.ua',v,SOURCE)[0])

    def test_burst_stale_and_future_evidence_do_not_qualify(self):
        for seconds in [(2,1,0),(900000,899300,898600),(-2000,-1300,-600)]:
            v=variant()
            for h,age in zip(v['history'],seconds):h['at']=(datetime.now(timezone.utc)-timedelta(seconds=age)).isoformat()
            self.assertFalse(weekly.eligible('New.ua',v,SOURCE)[0])

    def test_no_publication_without_source_review(self):
        self.assertEqual(weekly.eligible('New.ua',variant(),{})[1],'open_distribution_unconfirmed')
        bad=copy.deepcopy(SOURCE);bad['attestation']['reviewed_at']='2020-01-01T00:00:00+00:00'
        self.assertFalse(weekly.eligible('New.ua',variant(),bad)[0])

    def test_public_catalogue_licence_is_not_broadcast_permission(self):
        v=variant();row={'url':v['block'][-1],'reviewed_at':common.now(),'evidence':'https://github.com/x/LICENSE',
                         'method':'Public source provenance','rights_independently_verified':False}
        self.assertIsNone(weekly.reviewed_source('New.ua',v,{'New.ua':[row]}))
        row.update(method='Anonymous official rights-holder live API',rights_independently_verified=True)
        self.assertIsNotNone(weekly.reviewed_source('New.ua',v,{'New.ua':[row]}))
        row['publication_hold']=True
        self.assertIsNone(weekly.reviewed_source('New.ua',v,{'New.ua':[row]}))

    def test_no_credentials_or_non_http_transport(self):
        self.assertTrue(weekly.safe_transport(BLOCK))
        for url in ['https://u:p@owner.example/live','https://owner.example/live?token=secret',
                    'https://owner.example/live/user/password/12.ts','srt://example.org:5']:
            self.assertFalse(weekly.safe_transport([BLOCK[0],url]))
        self.assertFalse(weekly.safe_transport([BLOCK[0],'#EXTHTTP:{"Cookie":"session=x"}',BLOCK[-1]]))

    def test_sd_is_allowed(self):
        v=variant()
        for h in v['history']:h['media'].update(width=720,height=576)
        self.assertTrue(weekly.eligible('New.ua',v,SOURCE)[0])

    def test_signed_official_guest_cdn_is_distinct_from_subscription_credentials(self):
        block=[BLOCK[0],'https://owner.example/live.m3u8?entity=live&id=396&sign=public-guest-lease']
        self.assertFalse(weekly.safe_transport(block))
        self.assertTrue(weekly.safe_transport(block,public_guest=True))
        for suffix in ['&password=secret','&access_token=secret','&username=user']:
            self.assertFalse(weekly.safe_transport([block[0],block[-1]+suffix],public_guest=True))

    def test_decoded_vod_is_not_a_television_channel(self):
        v=variant();v['history'][-1]['hls_live']=False
        self.assertEqual(weekly.eligible('New.ua',v,SOURCE)[1],'linear_live_stream_unconfirmed')
        self.assertFalse(weekly.safe_transport([BLOCK[0],'https://owner.example/film.mp4']))

    def test_new_ukrainian_cinema_audio_does_not_change_old_russian_rules(self):
        v=variant('uk');v['weekly_languages']=['ukr']
        self.assertIsNotNone(personal.audio_proof(v,'Кино'))
        del v['weekly_languages']
        self.assertIsNone(personal.audio_proof(v,'Кино'))


class PublicationTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name);self.data=self.root/'data';self.data.mkdir()
        self.original='#EXTM3U x-tvg-url="user-epg"\n#EXTINF:-1 tvg-id="Old.ru" group-title="Моя группа",Моё имя\n#EXTVLCOPT:http-user-agent=TV\nhttps://old.example/live\n'
        (self.root/'playlist.m3u').write_text(self.original,encoding='utf-8')
        key=main.stream_key(BLOCK);self.key=key
        self.db={'version':1,'channels':{'New.ua':{'name':'New','movie_candidate':False,'movie_confirmed':False,
            'adult_specialization':False,'variants':{key:variant('uk')}}},'selected':{}}
        self.state={'version':1,'run':{'before':{},'sources':[]},'candidates':{'New.ua':
            {'name':'Новий канал','category':'Спорт','variants':{key:copy.deepcopy(SOURCE)}}}}
        self.policy={'groups':{},'names':{},'group_names':{},'display_groups':{}}
        self.write('main-catalogue.json',self.db);self.write('weekly-discovery-state.json',self.state)
        self.write('weekly-discovery-config.json',{'hunting_targets':[]})
        self.write('personal-policy.json',self.policy);self.write('personal-names.json',{'names':{}})
        self.write('personal-discoveries.json',{});self.write('oled-channels.json',{})
        patches=[patch.object(common,'ROOT',self.root),patch.object(common,'DATA',self.data),
                 patch.object(main,'STATE',self.data/'main-catalogue.json'),patch.object(main,'PLAYLIST',self.root/'playlist.m3u'),
                 patch.object(weekly,'STATE',self.data/'weekly-discovery-state.json'),
                 patch.object(weekly,'CONFIG',self.data/'weekly-discovery-config.json'),
                 patch.object(weekly,'REPORT',self.data/'weekly-discovery-report.json')]
        for p in patches:p.start();self.addCleanup(p.stop)

    def write(self,name,data):
        (self.data/name).write_text(json.dumps(data,ensure_ascii=False),encoding='utf-8')

    def test_atomic_addition_preserves_original_records_options_and_settings(self):
        result=weekly.publish()
        text=(self.root/'playlist.m3u').read_text(encoding='utf-8')
        self.assertTrue(text.startswith(self.original));self.assertEqual(len(common.parse(text)),2)
        self.assertEqual(result['main_added'],1);self.assertEqual(result['personal_added'],1)
        self.assertEqual((self.data/'playlist-before-weekly-additions.m3u').read_text(encoding='utf-8'),self.original)
        self.assertIn('#EXTVLCOPT:http-referrer=https://owner.example/',text)
        again=weekly.publish();self.assertEqual(again['added_this_publication'],0)
        self.assertEqual(again['main_added'],1)  # Weekly cumulative count survives replay.
        self.assertEqual((self.root/'playlist.m3u').read_text(encoding='utf-8'),text)

    def test_no_duplicate_when_channel_already_exists_in_main(self):
        original=self.original+ '\n'.join(BLOCK)+'\n'
        (self.root/'playlist.m3u').write_text(original,encoding='utf-8')
        result=weekly.publish();self.assertEqual(result['main_added'],0)
        self.assertEqual((self.root/'playlist.m3u').read_text(encoding='utf-8'),original)

    def test_unknown_or_broken_never_replaces_working_playlist(self):
        self.state['candidates']['New.ua']['variants'][self.key]={}
        self.write('weekly-discovery-state.json',self.state)
        result=weekly.publish();self.assertEqual(result['main_added'],0)
        self.assertEqual((self.root/'playlist.m3u').read_text(encoding='utf-8'),self.original)

    def test_same_transport_under_another_channel_id_is_not_published_twice(self):
        alias=BLOCK[:];alias[0]=alias[0].replace('New.ua','OtherAlias.ru')
        original=self.original+'\n'.join(alias)+'\n'
        (self.root/'playlist.m3u').write_text(original,encoding='utf-8')
        result=weekly.publish()
        self.assertEqual(result['main_added'],0)
        self.assertEqual(result['channels']['New.ua']['reasons']['duplicate_existing_transport'],1)
        self.assertEqual((self.root/'playlist.m3u').read_text(encoding='utf-8'),original)

    def test_manual_hold_wins(self):
        self.write('personal-discoveries.json',{'New.ua':[{'url':BLOCK[-1],'publication_hold':True}]})
        self.assertEqual(weekly.publish()['main_added'],0)

    def test_write_failure_rolls_back(self):
        real=common.atomic
        def fail(path,text):
            if path==self.root/'playlist.m3u' and text!=self.original:raise OSError('disk error')
            return real(path,text)
        with patch.object(common,'atomic',side_effect=fail),self.assertRaises(OSError):weekly.publish()
        self.assertEqual((self.root/'playlist.m3u').read_text(encoding='utf-8'),self.original)

    def test_existing_source_only_replaced_after_two_spaced_failures(self):
        oldblock=common.parse(self.original)[0];oldkey=main.stream_key(oldblock)
        good=variant('ru');good['block']=['#EXTINF:-1 tvg-id="Old.ru",Different name',*BLOCK[1:]]
        key=main.stream_key(good['block']);bad=variant();bad['block']=oldblock
        bad['history']=bad['history'][-2:]
        for h in bad['history']:h['result']='fail'
        db={'version':1,'channels':{'Old.ru':{'name':'Old','movie_candidate':False,'movie_confirmed':False,
              'adult_specialization':False,'variants':{oldkey:bad,key:good}}},'selected':{}}
        state={'run':{},'candidates':{'Old.ru':{'name':'Old','category':'Спорт','variants':{key:SOURCE}}}}
        self.write('main-catalogue.json',db);self.write('weekly-discovery-state.json',state)
        result=weekly.publish();self.assertEqual(result['replaced_streams'],1)
        out=common.parse((self.root/'playlist.m3u').read_text(encoding='utf-8'))
        self.assertEqual(out[0][0],oldblock[0]);self.assertEqual(out[0][-1],BLOCK[-1])
        self.assertEqual(result['main_added'],0)

    def test_one_failure_never_changes_existing_source(self):
        oldblock=common.parse(self.original)[0];oldkey=main.stream_key(oldblock)
        good=variant('ru');good['block']=['#EXTINF:-1 tvg-id="Old.ru",Different name',*BLOCK[1:]]
        key=main.stream_key(good['block']);bad=variant();bad['block']=oldblock
        bad['history']=bad['history'][-1:];bad['history'][0]['result']='fail'
        db={'version':1,'channels':{'Old.ru':{'name':'Old','movie_candidate':False,'movie_confirmed':False,
              'adult_specialization':False,'variants':{oldkey:bad,key:good}}},'selected':{}}
        self.write('main-catalogue.json',db)
        self.write('weekly-discovery-state.json',{'run':{},'candidates':{'Old.ru':{'name':'Old','category':'Спорт','variants':{key:SOURCE}}}})
        result=weekly.publish();self.assertEqual(result['replaced_streams'],0)
        self.assertEqual((self.root/'playlist.m3u').read_text(encoding='utf-8'),self.original)


class DiscoveryTests(unittest.TestCase):
    def test_completed_recent_cz_work_is_not_queued_again_but_incomplete_or_six_hour_work_is(self):
        v=variant();db={'channels':{'New.ua':{'variants':{'key':v}}}}
        row=(-3,0,'New.ua','key')
        with patch.object(weekly,'probe_rows',return_value=[row]):
            self.assertEqual(weekly.pending_probe_rows(db),[])
            self.assertEqual(weekly.pending_probe_rows(db,weekly.time.time()+21601),[row])
            v['history'].pop()
            self.assertEqual(weekly.pending_probe_rows(db),[row])

    def test_shared_homepage_does_not_assign_every_stream_to_every_station(self):
        state={'candidates':{}};db={'channels':{}}
        method='Exact anonymous HLS published on official broadcaster page'
        for ident in ['Film.ru','Kids.ru']:
            v=variant();key=main.stream_key(v['block'])
            v['sources']=[{'provider':'official broadcaster','url':'https://owner.example/'}]
            db['channels'][ident]={'variants':{key:v}}
            state['candidates'][ident]={'variants':{key:{'attestation':{'method':method,'evidence':'https://owner.example/'}}}}
        weekly.reconcile_shared_pages(state,db)
        for ident in state['candidates']:
            source=state['candidates'][ident]['variants'][key]
            self.assertEqual(weekly.eligible(ident,v,source)[1],'official_stream_identity_unconfirmed')
        db['channels']['Film.ru']['variants'][key]['sources'].append({'provider':'IPTV-org','url':'https://catalogue.example/film.m3u'})
        weekly.reconcile_shared_pages(state,db)
        self.assertFalse(state['candidates']['Film.ru']['variants'][key]['identity_unconfirmed'])
        self.assertTrue(state['candidates']['Kids.ru']['variants'][key]['identity_unconfirmed'])

    def test_channel_missing_from_fresh_sources_is_inventoried_from_main_and_reserve(self):
        old=['#EXTINF:-1 tvg-id="Trofei.ua" group-title="Outdoor",Trofei','https://old.example/trofey.m3u8']
        backup=[old[0],'https://backup.example/trofey.m3u8']
        key=main.stream_key(old);other=main.stream_key(backup)
        db={'channels':{'Trofei.ua':{'variants':{key:{'block':old,'history':[{'result':'ok'}]},
            other:{'block':backup,'sources':[{'provider':'archived broadcaster','url':'https://owner.example/'}]}}}}}
        metadata=type('M',(),{'identity':lambda self,b:'Trofei.ua'})()
        original=json.dumps(db,sort_keys=True)
        rows=list(weekly.archived_entries([old],db,metadata))
        self.assertEqual([r[0] for r in rows],[old,backup])
        self.assertEqual(rows[1][1:3],('archived broadcaster','https://owner.example/'))
        self.assertEqual(json.dumps(db,sort_keys=True),original)

    def test_owner_linked_rutube_selects_longest_identity_and_rejects_paid(self):
        video='a'*32;url='https://bl.rutube.ru/livestream/'+video+'/index.m3u8'
        metadata=type('M',(),{'channels':{'Hunt.ru':{'name':'Охотник и рыболов','alt_names':[],'website':'https://owner.example/'},
                    'Fish.ru':{'name':'Рыболов','alt_names':[],'website':'https://owner.example/'}}})()
        details={'title':'Телеканал Охотник и рыболов — Прямой эфир','author':{'id':42},'is_official':True,
                 'is_paid':False,'is_on_air':True,'is_livestream':True,'restrictions':{'country':{'allowed':['CZ']}}}
        player={'acl_access':{'allowed':True},'live_streams':{'hls':[{'is_video':True,'is_audio':True,'is_dvr':False,'url':url}]}}
        def fetch(u,*args):
            if '/channel/' in u:
                return ''.join('<a href="/video/'+str(i).zfill(32)+'/">recording</a>' for i in range(10))+'<a href="/live/video/'+('b'*32)+'/">unavailable</a><a href="/live/video/'+video+'/">live</a>'
            if '/person/' in u:return json.dumps({'results':[]})
            if '/play/options/' in u:return json.dumps(player)
            if 'b'*32 in u:raise TimeoutError('One unavailable broadcast must not hide another')
            return json.dumps(details if video in u else {'title':'Recorded episode','author':{'id':42}})
        docs=[('https://owner.example/','<a href="https://rutube.ru/channel/42/">Our channel</a>')]
        with patch.object(weekly,'fetch',side_effect=fetch):
            rows=weekly.official_rutube_streams(docs,metadata,10**20,{})
        self.assertEqual([(i,u) for i,u,a in rows],[('Hunt.ru',url)])
        details['is_paid']=True
        with patch.object(weekly,'fetch',side_effect=fetch):self.assertEqual(weekly.official_rutube_streams(docs,metadata,10**20,{}),[])

    def test_source_failure_reconstructs_last_valid_archive(self):
        db={'channels':{'x':{'variants':{'k':{'block':BLOCK,'sources':[{'url':'https://source.example/a.m3u'}]}}}}}
        with patch.object(weekly,'fetch',side_effect=OSError('offline')):
            blocks,report=weekly.source_blocks(('test','https://source.example/a.m3u'),db)
        self.assertEqual(blocks,[BLOCK]);self.assertTrue(report['cache_fallback']);self.assertFalse(report['ok'])

    def test_hunting_aliases_and_usadba_are_categorized_without_country(self):
        config={'hunting_targets':[{'name':'Рыболов','ids':['Rybolov.ru'],'aliases':['Rybolov']},
            {'name':'Усадьба','ids':['Usadba.ru'],'aliases':['Usadba'],'category':'Дом и сад'}]}
        self.assertEqual(weekly.category('Rybolov.ru',{'country':'US'},'Rybolov',config),'Охота и рыбалка')
        self.assertEqual(weekly.category('Usadba.ru',{},'Усадьба',config),'Дом и сад')
        self.assertEqual(weekly.category('Unknown.xx',{'categories':['auto']},'English name',config),'Автомобили')
        self.assertEqual(weekly.category('Unknown.xx',{'categories':['general'],'broadcast_area':['c/RU']},'Name',config),'Общие')
        self.assertEqual(weekly.category('Unknown.xx',{'categories':['general'],'broadcast_area':['s/RU-KGD']},'Name',config),'Региональные')

    def test_untrusted_sources_never_enter_cz_priority_queue(self):
        state={'candidates':{'New.ua':{'variants':{'a':{},'b':SOURCE}}}}
        db={'channels':{'New.ua':{'variants':{'a':variant(),'b':variant()}}}}
        with patch.object(weekly,'load_json',return_value=state):rows=weekly.probe_rows(db)
        self.assertEqual([r[-1] for r in rows],['b'])


if __name__=='__main__':unittest.main()
