"""Persist the public RU/UA playlist; playback evidence never deletes its records."""
from collections import Counter
import hashlib
import json

import filter_ru_ua as common

FLOOR = 736
NAME = 'playlist-ottplayer.m3u'
POLICY = 'data/ottplayer-retention-policy.json'
BASE = 'backups/ottplayer-base-736.m3u'


def ident(block):
    value = common.attrs(block[0]).get('tvg-id', '').split('@', 1)[0].casefold()
    if not value:
        raise ValueError('Protected OTTPlayer record must have tvg-id')
    return value


def fingerprint(block):
    return hashlib.sha256('\n'.join(block).encode('utf-8')).hexdigest()


def validate(body, baseline, policy):
    if hashlib.sha256(baseline).hexdigest() != policy['baseline_sha256']:
        raise ValueError('Historical OTTPlayer baseline checksum changed')
    original = common.parse(baseline.decode('utf-8-sig'))
    blocks = common.parse(body.decode('utf-8-sig'))
    if b'\x00' in body or len(original) != FLOOR:
        raise ValueError('Invalid protected OTTPlayer baseline or NUL data')
    minimum = policy['minimum_channels']
    required = policy['required_records']
    if minimum < FLOOR or len(required) != minimum or len(blocks) < minimum:
        raise ValueError('OTTPlayer retention floor violated; retain previous deployment')
    by_id = {ident(b): b for b in blocks}
    if len(by_id) != len(blocks):
        raise ValueError('Duplicate protected OTTPlayer channel identity')
    replacements = policy.get('reviewed_stream_replacements', {})
    for old in original:
        channel = ident(old)
        expected = old[:]
        if channel in replacements:
            expected[-1] = replacements[channel]['to_url']
            if old[-1] != replacements[channel]['from_url']:
                raise ValueError('Historical stream replacement does not match baseline')
        if by_id.get(channel) != expected:
            raise ValueError('Historical OTTPlayer channel or its metadata was changed/missing: ' + channel)
    for channel, digest in required.items():
        if channel not in by_id or fingerprint(by_id[channel]) != digest:
            raise ValueError('Protected OTTPlayer record changed/missing: ' + channel)
    return blocks


def read(root):
    if any(not (root / name).is_file() for name in (NAME, POLICY, BASE)):
        raise ValueError('Protected OTTPlayer playlist, policy or historical baseline missing; retain deployed version')
    policy = json.loads((root / POLICY).read_text(encoding='utf-8'))
    body = (root / NAME).read_bytes()
    blocks = validate(body, (root / BASE).read_bytes(), policy)
    return body, blocks, policy


def prepare_append(root, approved_blocks):
    """Return files for the caller's existing atomic transaction; never rebuild."""
    if not (root / NAME).exists() and not (root / POLICY).exists():
        # Non-OTTPlayer library callers; production Pages always requires both.
        return {}
    body, blocks, policy = read(root)
    ids = {ident(b) for b in blocks}
    urls = {b[-1] for b in blocks}
    additions = []
    for block in approved_blocks:
        channel = ident(block)
        if channel in ids or block[-1] in urls:
            continue
        ids.add(channel); urls.add(block[-1]); additions.append(block)
    if not additions:
        return {}
    updated = body + (b'' if body.endswith(b'\n') else b'\n')
    updated += ('\n'.join('\n'.join(b) for b in additions) + '\n').encode('utf-8')
    for block in additions:
        policy['required_records'][ident(block)] = fingerprint(block)
    policy['minimum_channels'] = len(blocks) + len(additions)
    validate(updated, (root / BASE).read_bytes(), policy)
    return {root / NAME: updated.decode('utf-8'), root / POLICY: common.json_text(policy)}


def export(root):
    body, blocks, policy = read(root)
    rows = []
    db_path = root / 'data/main-catalogue.json'
    state_path = root / 'data/weekly-discovery-state.json'
    if db_path.exists() and state_path.exists():
        import weekly_discovery as weekly
        db = json.loads(db_path.read_text(encoding='utf-8'))
        state = json.loads(state_path.read_text(encoding='utf-8'))
        channels = {i.casefold(): c for i, c in db['channels'].items()}
        candidates = {i.casefold(): c for i, c in state['candidates'].items()}
        for block in blocks:
            channel = ident(block)
            for key, variant in channels.get(channel, {}).get('variants', {}).items():
                source = candidates.get(channel, {}).get('variants', {}).get(key, {})
                if weekly.transport_identity(block) != weekly.transport_identity(variant['block']):
                    continue
                ok, _, language = weekly.eligible(channel, variant, source)
                if not ok:
                    continue
                media = weekly.main.latest(variant)['media']
                rows.append({'id': common.attrs(block[0])['tvg-id'], 'name': weekly.main.name_of(block),
                             'group': common.attrs(block[0]).get('group-title', ''),
                             'status': 'STABLE_CZ', 'resolution': f"{media['width']}×{media['height']}",
                             'audio_language': language})
                break
    return body, {'channels': len(blocks), 'bytes': len(body), 'verified_channels': len(rows),
                  'retained_without_fresh_cz_proof': len(blocks) - len(rows), 'channel_list': rows,
                  'groups': dict(Counter(common.attrs(b[0]).get('group-title', '') for b in blocks)),
                  'minimum_channels': policy['minimum_channels'], 'historical_baseline_channels': FLOOR,
                  'publication_policy': 'Persist existing RU/UA records independently of CZ status; append only verified new channels; no candidate-list replacement'}
