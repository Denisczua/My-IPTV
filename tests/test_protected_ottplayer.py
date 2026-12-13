import copy
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest
from datetime import datetime, timezone, timedelta

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
import protected_ottplayer as protected
from build_playlist_site import build


class ProtectedOTTPlayerTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name)
        self.blocks=[[f'#EXTINF:-1 tvg-id="Station{i}.ru@SD" tvg-logo="https://logo.example/{i}.png" group-title="OLED",Канал {i}',
                      '#EXTVLCOPT:http-referrer=https://owner.example/',f'https://stream.example/{i}.m3u8'] for i in range(736)]
        self.body=self.serialize(self.blocks)
        self.policy={'baseline_sha256':hashlib.sha256(self.body).hexdigest(),'minimum_channels':736,
                     'required_records':{protected.ident(b):protected.fingerprint(b) for b in self.blocks}}
        (self.root/'data').mkdir();(self.root/'backups').mkdir()
        (self.root/protected.BASE).write_bytes(self.body)
        (self.root/protected.NAME).write_bytes(self.body)
        self.save_policy()

    def serialize(self,blocks):
        return ('#EXTM3U\n'+'\n'.join('\n'.join(b) for b in blocks)+'\n').encode('utf-8')

    def save_policy(self):
        (self.root/protected.POLICY).write_text(json.dumps(self.policy),encoding='utf-8')

    def test_build_ignores_short_candidate_selection_and_absence_of_new_cz_evidence(self):
        source=self.root/'playlist.m3u';source.write_bytes(self.body)
        (self.root/'playlist-ottplayer-candidates.m3u').write_bytes(self.serialize(self.blocks[:17]))
        (self.root/'data/main-catalogue.json').write_text('{"channels":{}}',encoding='utf-8')
        (self.root/'data/weekly-discovery-state.json').write_text('{"candidates":{}}',encoding='utf-8')
        result=build(source,self.root/'site',require_personal=True)
        self.assertEqual((self.root/'site'/protected.NAME).read_bytes(),self.body)
        self.assertEqual(result['optimized']['verified_channels'],0)
        self.assertEqual(result['optimized']['channels'],736)

    def test_shorter_output_or_lowered_floor_is_rejected(self):
        short=self.serialize(self.blocks[:17])
        with self.assertRaises(ValueError):protected.validate(short,self.body,self.policy)
        bad=copy.deepcopy(self.policy);bad.update(minimum_channels=17,required_records={protected.ident(b):protected.fingerprint(b) for b in self.blocks[:17]})
        with self.assertRaises(ValueError):protected.validate(short,self.body,bad)

    def test_replacing_a_channel_with_another_cannot_evade_count_guard(self):
        changed=copy.deepcopy(self.blocks);changed[0][0]=changed[0][0].replace('Station0.ru','Different.ru')
        with self.assertRaises(ValueError):protected.validate(self.serialize(changed),self.body,self.policy)

    def test_logo_epg_group_and_original_directives_cannot_be_rewritten(self):
        for index,replacement in [(0,self.blocks[0][0].replace('OLED','Other')),(1,'#EXTVLCOPT:http-referrer=https://other.example/'),
                                  (0,self.blocks[0][0].replace('Station0.ru@SD','OtherEPG.ru')),
                                  (0,self.blocks[0][0].replace('logo.example','other.example'))]:
            changed=copy.deepcopy(self.blocks);changed[0][index]=replacement
            with self.subTest(replacement=replacement),self.assertRaises(ValueError):
                protected.validate(self.serialize(changed),self.body,self.policy)

    def test_missing_protected_file_cannot_overwrite_existing_site(self):
        source=self.root/'playlist.m3u';source.write_bytes(self.body)
        site=self.root/'site';site.mkdir();(site/protected.NAME).write_bytes(b'previous working publication')
        (self.root/protected.NAME).unlink()
        with self.assertRaises(ValueError):build(source,site,require_personal=True)
        self.assertEqual((site/protected.NAME).read_bytes(),b'previous working publication')

    def test_append_preserves_every_previous_byte_and_grows_future_retention_floor(self):
        new=['#EXTINF:-1 tvg-id="New.ua" group-title="Кино",Новий канал','https://new.example/live.m3u8']
        duplicate=self.blocks[0][:];duplicate[-1]='https://different.example/live.m3u8'
        files=protected.prepare_append(self.root,[duplicate,new,new])
        output=files[self.root/protected.NAME].encode('utf-8')
        policy=json.loads(files[self.root/protected.POLICY])
        self.assertTrue(output.startswith(self.body));self.assertEqual(policy['minimum_channels'],737)
        protected.validate(output,self.body,policy)
        with self.assertRaises(ValueError):protected.validate(self.body,self.body,policy)

    def test_reviewed_stream_replacement_retains_every_other_field(self):
        changed=copy.deepcopy(self.blocks);changed[0][-1]='https://verified.example/live.m3u8'
        policy=copy.deepcopy(self.policy)
        with self.assertRaises(ValueError):protected.validate(self.serialize(changed),self.body,policy)
        channel=protected.ident(changed[0]);policy['reviewed_stream_replacements']={channel:{'from_url':self.blocks[0][-1],'to_url':changed[0][-1]}}
        policy['required_records'][channel]=protected.fingerprint(changed[0])
        protected.validate(self.serialize(changed),self.body,policy)

    def test_existing_url_changes_only_after_repeated_cz_failures_without_deleting_channel(self):
        approved=self.blocks[0][:];approved[-1]='https://verified.example/new.m3u8'
        history=[{'at':(datetime.now(timezone.utc)-timedelta(seconds=n)).isoformat(),
                  'measurement_version':3,'region':'CZ','egress_sha256':'proof','result':'fail'} for n in (900,200)]
        old={'block':self.blocks[0],'history':history[:1]}
        db={'channels':{'Station0.ru':{'variants':{'old':old}}}}
        self.assertEqual(protected.prepare_append(self.root,[approved],db),{})
        old['history']=history
        files=protected.prepare_append(self.root,[approved],db)
        policy=json.loads(files[self.root/protected.POLICY]);output=files[self.root/protected.NAME].encode()
        blocks=protected.validate(output,self.body,policy)
        self.assertEqual(len(blocks),736);self.assertEqual(blocks[0][:-1],self.blocks[0][:-1])
        self.assertEqual(blocks[0][-1],approved[-1])
        self.assertEqual(files[self.root/'backups/ottplayer-before-verified-source-update.m3u'],self.body.decode())

    def test_accepted_740_snapshot_is_checksummed_and_prevents_lowering_retention(self):
        extra=[[f'#EXTINF:-1 tvg-id="Extra{i}.ru",Extra {i}',f'https://extra.example/{i}'] for i in range(4)]
        working=self.serialize(self.blocks+extra)
        snapshot='backups/accepted740.m3u';(self.root/snapshot).write_bytes(working)
        self.policy.update(working_snapshot=snapshot,working_snapshot_sha256=hashlib.sha256(working).hexdigest(),
                           minimum_channels=740,required_records={protected.ident(b):protected.fingerprint(b) for b in self.blocks+extra})
        self.save_policy();(self.root/protected.NAME).write_bytes(working)
        self.assertEqual(len(protected.read(self.root)[1]),740)
        self.policy.update(minimum_channels=736,required_records={protected.ident(b):protected.fingerprint(b) for b in self.blocks})
        self.save_policy();(self.root/protected.NAME).write_bytes(self.body)
        with self.assertRaises(ValueError):protected.read(self.root)
        (self.root/snapshot).write_bytes(b'damaged snapshot')
        with self.assertRaises(ValueError):protected.read(self.root)


if __name__=='__main__':unittest.main()
