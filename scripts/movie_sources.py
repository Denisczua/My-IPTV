"""Fetch complete provider indexes, audit every URL, retain validated snapshots."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
from pathlib import Path
import re
import urllib.request
from urllib.parse import urlsplit
from filter_ru_ua import ROOT, DATA, atomic, now, parse_external, save_json, cached_metadata

CACHE = ROOT / '.tools' / 'movie-sources'
AUDIT = DATA / 'movie-source-audit.json'


def download(url):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    request = urllib.request.Request(url, headers={'User-Agent': 'My-IPTV-Movies/2.0'})
    with opener.open(request, timeout=35) as response:
        return response.read(32_000_001), response.geturl(), response.headers.get('Last-Modified')


def cache_path(url):
    return CACHE / (hashlib.sha256(url.encode()).hexdigest() + '.m3u')


def parse_source(text):
    return parse_external(text, 'provider M3U')


def fetch_one(item):
    provider, url = item
    record = {'provider': provider, 'url': url, 'checked_at': now()}
    try:
        raw, resolved, modified = download(url)
        if len(raw) > 32_000_000:
            raise ValueError('Source exceeds 32 MB limit')
        text = raw.decode('utf-8-sig')
        entries, omitted = parse_external(text, url)
        atomic(cache_path(url), text)
        record.update(ok=True, effective_url=resolved, entries=len(entries),
                      sha256=hashlib.sha256(raw).hexdigest(), last_modified=modified)
        record['omitted_records'] = omitted
    except Exception as error:
        record.update(ok=False, error_type=type(error).__name__,
                      http_status=getattr(error, 'code', None))
        # A bad download never overwrites the last validated provider snapshot.
        if cache_path(url).exists():
            try:
                entries, omitted = parse_source(cache_path(url).read_text(encoding='utf-8-sig'))
            except (OSError, ValueError, UnicodeError):
                pass
            else:
                record.update(cache_fallback=True, entries=len(entries), omitted_records=omitted)
    return record


def refresh():
    config = json.loads((DATA/'movie-providers.json').read_text(encoding='utf-8'))
    docs, discovered = [], []
    for provider in config['providers']:
        record = {'provider': provider['name'], 'repository': provider['repository'], 'checked_at': now()}
        try:
            raw, _, _ = download(f"https://raw.githubusercontent.com/{provider['repository']}/HEAD/README.md")
            text = raw.decode('utf-8-sig')
            atomic(CACHE / (provider['repository'].replace('/', '-') + '-README.md'), text)
            record['ok'] = True
            # Only documented public playlist URLs belonging to this provider.
            host = provider['repository'].split('/')[0].lower()+'.github.io'
            for url in re.findall(r'https://[^\s<>\)\]"\x60]+', text):
                if urlsplit(url).hostname == host and '/radio/' not in url and '/media/' not in url and re.search(r'/(all|index|full|complete|playlist)\.m3u8?$', url, re.I):
                    if url not in provider['urls']:
                        discovered.append((provider['name'], url))
        except Exception as error:
            record.update(ok=False, error_type=type(error).__name__)
        docs.append(record)
    requested = [(p['name'], u) for p in config['providers'] for u in p['urls']]
    for source in json.loads((ROOT/'channels.json').read_text(encoding='utf-8')).get('sources',[]):
        if source.get('enabled') and not any(u==source['url'] for _,u in requested):
            requested.append(('Primary: '+source['name'],source['url']))
    with ThreadPoolExecutor(max_workers=4) as pool:
        records = list(pool.map(fetch_one, requested+discovered))
    # Complete metadata for identity, genre and language; never truncate silently.
    for name in ('channels', 'feeds'):
        def validate(text):
            values=json.loads(text)
            required=('id','name') if name=='channels' else ('channel','id','languages')
            if not isinstance(values,list) or len(values)<1000 or any(not isinstance(v,dict) or any(k not in v for k in required) for v in values):
                raise ValueError('Incomplete IPTV-org metadata')
            return values,json.dumps(values,ensure_ascii=False),[],len(values)
        cached_metadata(CACHE/f'{name}.json',f'https://iptv-org.github.io/api/{name}.json',validate,True)
    audit = {'at': now(), 'documentation': docs, 'sources': records,
             'providers_available': len({r['provider'] for r in records if r['ok']} & {p['name'] for p in config['providers']}),
             'entries_downloaded': sum(r.get('entries', 0) for r in records if r['ok'])}
    save_json(AUDIT, audit)
    return audit


def entries(audit):
    for source in audit['sources']:
        path = cache_path(source['url'])
        if (source['ok'] or source.get('cache_fallback')) and path.exists():
            text = path.read_text(encoding='utf-8-sig')
            header = text.splitlines()[0]
            for block in parse_source(text)[0]:
                yield source['provider'], source['url'], header, block


if __name__ == '__main__':
    result = refresh()
    print(json.dumps(result, ensure_ascii=True, indent=2))
