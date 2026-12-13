"""Bounded weekly source discovery; only trusted, decoded CZ streams may publish.

Catalogue/repository licences are never treated as broadcast permissions.
Existing M3U records and personal settings remain intact; additions are atomic.
"""
import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import hashlib
import html
import http.client
import gzip
import io
import json
import os
from pathlib import Path
import re
import subprocess
import time
import urllib.request
from urllib.parse import urljoin, urlsplit, parse_qs

import filter_ru_ua as common
import main_catalogue as main
import movie_sources as providers
import personal_playlist as personal
from check_main_movies import public_url
from check_ru_ua import connection, Inconclusive
from ru_ua_categories import with_group

STATE = common.DATA/'weekly-discovery-state.json'
CONFIG = common.DATA/'weekly-discovery-config.json'
REPORT = common.DATA/'weekly-discovery-report.json'
CATEGORIES = ['Охота и рыбалка','Кино и сериалы','Документальные','Познавательные',
              'Природа и животные','Автомобили','Спорт','Путешествия','История',
              'Музыка','Кулинария','Детские','Развлекательные','Новости','Региональные','Дом и сад','Общие','Другие']
_last_search=0


def load_json(path, default):
    return json.loads(path.read_text(encoding='utf-8')) if path.exists() else default


def safe_transport(block, public_guest=False):
    url, headers = connection(block)
    p = urlsplit(url)
    if p.scheme not in ('http','https') or not p.hostname or p.username or p.password:
        return False
    if re.search(r'\.(?:mp4|mkv|webm|mov|avi|mp3|wav|flac)$',p.path,re.I):return False
    sensitive = {'username','password','token','access_token','auth','key','session','secret',
                 'wmsauthsign','signature','sign','expires'}
    # Official anonymous players can issue signed CDN URLs without a login.
    # Permit those leases only after exact official-source verification.
    if public_guest:sensitive-= {'signature','sign','expires'}
    if sensitive.intersection(k.lower() for k in parse_qs(p.query)):
        return False
    if any(k.lower() in ('authorization','cookie','proxy-authorization') for k in headers):
        return False
    # Xtream-like user/password URL paths are not anonymous broadcast sources.
    if re.search(r'/(?:live|movie|series)/[^/]+/[^/]+/\d+(?:\.|/|$)',p.path):
        return False
    return True


def transport_identity(block):
    try:
        url,headers=connection(block)
        return url,tuple(sorted((k.lower(),v) for k,v in headers.items()))
    except (ValueError,TypeError,Inconclusive):
        return main.stream_key(block),()


class PublicRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        public_url(newurl)
        return super().redirect_request(req,fp,code,msg,headers,newurl)


def fetch(url, limit=8_000_000):
    public_url(url)
    opener=urllib.request.build_opener(urllib.request.ProxyHandler({}),PublicRedirect())
    with opener.open(urllib.request.Request(url,headers={'User-Agent':'My-IPTV-Weekly/1.0'}),timeout=12) as r:
        raw=r.read(limit+1)
        if r.headers.get('Content-Encoding','').strip().lower()=='gzip':
            with gzip.GzipFile(fileobj=io.BytesIO(raw)) as stream:raw=stream.read(limit+1)
    if len(raw)>limit:raise ValueError('Public document exceeds bounded size')
    return raw.decode('utf-8-sig')


def github(endpoint):
    global _last_search
    if endpoint.startswith('search/'):
        pause=6.2-(time.monotonic()-_last_search)
        if pause>0:time.sleep(pause)
        _last_search=time.monotonic()
    # gh uses the existing local login or Actions GH_TOKEN; never print tokens.
    result=subprocess.run(['gh','api',endpoint],capture_output=True,text=True,timeout=25)
    if result.returncode:raise RuntimeError('GitHub API request failed')
    return json.loads(result.stdout)


def targeted(ident, name, config):
    normalized=main.normalize(name)
    for target in config.get('hunting_targets',[]):
        if ident in target['ids'] or normalized in {main.normalize(n) for n in [target['name'],*target['aliases']]}:
            return target
    return None


def category(ident, info, name, config):
    target=targeted(ident,name,config)
    if target:return target.get('category','Охота и рыбалка')
    kinds=set(info.get('categories',[]));n=name.casefold()
    source_group=info.get('_source_group','').casefold()
    if re.search(r'регион|regional|местные|локальные',source_group):return 'Региональные'
    if not kinds:
        source_map=[(r'кино|сериал|movies|series|cinema','Кино и сериалы'),(r'спорт|sport','Спорт'),
                    (r'музык|music','Музыка'),(r'детск|kids|children','Детские'),
                    (r'документ|documentary','Документальные'),(r'познав|education','Познавательные'),
                    (r'кулинар|cooking','Кулинария'),(r'новост|news','Новости')]
        for pattern,value in source_map:
            if re.search(pattern,source_group):return value
    if kinds & {'movies','series','comedy','classic'}:return 'Кино и сериалы'
    if 'outdoor' in kinds and re.search(r'рыбал|рыбол|охот|fish|hunt|chasse|p[eê]che',n):return 'Охота и рыбалка'
    if re.search(r'живот|природ|nature|animal|wildlife',n) or 'outdoor' in kinds:return 'Природа и животные'
    if 'auto' in kinds:return 'Автомобили'
    if 'cooking' in kinds:return 'Кулинария'
    if 'sports' in kinds:return 'Спорт'
    if 'music' in kinds:return 'Музыка'
    if kinds & {'kids','animation','family'}:return 'Детские'
    if re.search(r'истори|history|365\s*days',n):return 'История'
    if 'travel' in kinds:return 'Путешествия'
    if 'documentary' in kinds:return 'Документальные'
    if kinds & {'science','education'}:return 'Познавательные'
    if 'news' in kinds:return 'Новости'
    if 'entertainment' in kinds:return 'Развлекательные'
    if any(str(area).startswith(('s/','city/')) for area in info.get('broadcast_area',[])):return 'Региональные'
    return 'Общие' if 'general' in kinds else 'Другие'


def reviewed_source(ident, variant, discoveries):
    """Only exact broadcaster/rights-holder records; community provenance is not enough."""
    for r in discoveries.get(ident,[]):
        if r.get('url')!=variant['block'][-1] or r.get('publication_hold'):
            continue
        if r.get('rights_independently_verified') is False:continue
        if not r.get('evidence') or not r.get('reviewed_at'):continue
        method=r.get('method','').lower()
        confirmed_guest=('is_official=true' in method and 'is_paid=false' in method and 'cz permitted' in method)
        if confirmed_guest or any(s in method for s in ('anonymous official','exact hls url in public broadcaster')):
            return {'evidence':r['evidence'],'reviewed_at':common.now(),'method':'Existing exact public broadcaster/rights-holder review'}
    return None


def official_documents(ident, info):
    url=info.get('website')
    if not url:return [],'official_website_unknown'
    try:
        text=fetch(url,2_000_000);docs=[(url,text)];host=urlsplit(url).hostname
        links=[urljoin(url,html.unescape(x)) for x in re.findall(r'href=["\x27]([^"\x27]+)',text)]
        live=[x for x in dict.fromkeys(links) if urlsplit(x).hostname==host
              and not re.search(r'\.(?:css|js|jpg|png|svg|pdf)(?:\?|$)',x,re.I)
              and re.search(r'/(?:live|livestream|online|эфир|broadcast|watch)(?:[/.?_-]|$)',x,re.I)]
        for link in live[:2]:
            try:docs.append((link,fetch(link,2_000_000)))
            except (OSError,ValueError,Inconclusive,http.client.HTTPException):pass
        return docs,'official_documents_checked'
    except (OSError,ValueError,Inconclusive,http.client.HTTPException):return [],'official_website_unavailable'


def official_rutube_streams(docs, metadata, deadline, cache):
    """Follow only publishers linked by a broadcaster; never arbitrary uploads."""
    import personal_sources
    result=[]
    for page,text in docs:
        for author in set(re.findall(r'rutube\.ru/channel/(\d+)',text)):
            if author in cache:
                result.extend(cache[author]);continue
            found=[];cache[author]=found
            if time.monotonic()>deadline:continue
            try:
                home=fetch('https://rutube.ru/channel/'+author+'/',3_000_000)
                feed=json.loads(fetch('https://rutube.ru/api/video/person/'+author+'/?page=1&per_page=20',3_000_000))
                if not isinstance(feed,dict) or not isinstance(feed.get('results',[]),list):raise ValueError('Invalid publisher feed')
                # Channel pages list recordings before their pinned live broadcast.
                # Prioritize the explicit live tab before the bounded video lookups.
                ids=re.findall(r'/live/video/([a-f0-9]{32})',home)
                ids+=re.findall(r'/(?:video|play/embed)/([a-f0-9]{32})',home)
                ids=[r['id'] for r in feed.get('results',[]) if isinstance(r,dict) and r.get('is_livestream') and r.get('id')]+ids
                host=urlsplit(page).hostname
                identities=[(ident,c) for ident,c in metadata.channels.items() if c.get('website') and urlsplit(c['website']).hostname==host]
                for video in list(dict.fromkeys(ids))[:8]:
                    if time.monotonic()>deadline:break
                    try:
                        details=json.loads(fetch('https://rutube.ru/api/video/'+video+'/?format=json'))
                        if not isinstance(details,dict) or not isinstance(details.get('author'),dict):raise ValueError('Invalid live metadata')
                        title=details.get('title','');normalized=main.normalize(title)
                        if not re.search(r'прямой эфир|телеканал|24/7|круглосуточ|\blive\b',title,re.I):continue
                        matches=[]
                        for ident,c in identities:
                            score=max([len(main.normalize(n)) for n in [c['name'],*c.get('alt_names',[])] if main.normalize(n) in normalized] or [0])
                            if score:matches.append((score,ident))
                        if not matches:continue
                        matches.sort(reverse=True)
                        if len(matches)>1 and matches[0][0]==matches[1][0]:continue
                        if details.get('author',{}).get('id')!=int(author) or details.get('is_official') is not True or details.get('is_paid') is not False or details.get('is_on_air') is not True:continue
                        if not isinstance(details.get('restrictions',{}),dict):raise ValueError('Invalid region metadata')
                        countries=details.get('restrictions',{}).get('country',{})
                        if not isinstance(countries,dict) or any(not isinstance(countries.get(k,[]),list) for k in ('allowed','restricted')):raise ValueError('Invalid region list')
                        if 'CZ' in countries.get('restricted',[]) or (countries.get('allowed') and 'CZ' not in countries['allowed']):continue
                        api='https://rutube.ru/api/play/options/'+video+'/?format=json'
                        player=json.loads(fetch(api))
                        if not isinstance(player,dict) or not isinstance(player.get('acl_access'),dict) or not isinstance(player.get('live_streams'),dict):raise ValueError('Invalid live player response')
                        url=personal_sources.public_live_url(details,player,int(author))
                        found.append((matches[0][1],url,{'evidence':api,'page':page,'reviewed_at':common.now(),
                            'method':'Anonymous official rights-holder live API; publisher linked by broadcaster website; is_paid=false and CZ allowed'}))
                    except (OSError,ValueError,Inconclusive,KeyError,http.client.HTTPException) as error:
                        cache.setdefault('_errors',[]).append({'page':page,'publisher':author,'video':video,'reason':type(error).__name__})
            except (OSError,ValueError,Inconclusive,KeyError,http.client.HTTPException) as error:
                cache.setdefault('_errors',[]).append({'page':page,'publisher':author,'reason':type(error).__name__})
            result.extend(found)
    return result


def repository_sources(config, state, deadline=None):
    repos=dict.fromkeys(config['seed_repositories']);errors=[]
    for query in config['github_queries']:
        if deadline and time.monotonic()>deadline:break
        try:
            from urllib.parse import quote
            data=github('search/repositories?q='+quote(query)+'&sort=updated&per_page=5')
            for r in data.get('items',[]):
                if not r.get('private') and not r.get('archived'):repos.setdefault(r['full_name'],None)
        except (RuntimeError,subprocess.TimeoutExpired):errors.append({'query':query,'reason':'github_search_unavailable'})
    # Rotate bounded repository work instead of restarting at the first results.
    seen=state.setdefault('repository_checked_at',{})
    selected=sorted(repos,key=lambda r:seen.get(r,''))[:config['max_repositories']]
    urls=[]
    for repo in selected:
        if deadline and time.monotonic()>deadline:break
        try:
            data=github('repos/'+repo);branch=data['default_branch']
            tree=github('repos/'+repo+'/git/trees/'+branch+'?recursive=1')
            if tree.get('truncated'):errors.append({'repository':repo,'reason':'repository_inventory_truncated'})
            files=[x['path'] for x in tree.get('tree',[]) if x.get('type')=='blob' and
                   re.search(r'\.m3u8?$',x['path'],re.I) and not re.search(r'(^|/)(test|tests|vod|media|mediat[eе]ka)(/|$)',x['path'],re.I)]
            offset=state.setdefault('repository_offsets',{}).get(repo,0)
            ordered=sorted(files,key=lambda p:(0 if re.search(r'rus|ukr|\bru\b|\bua\b|index|all|playlist|fish|hunt',p,re.I) else 1,p))
            chosen=(ordered[offset:]+ordered[:offset])[:config['max_repository_playlists']]
            from urllib.parse import quote
            urls.extend(('GitHub: '+repo,'https://raw.githubusercontent.com/'+repo+'/'+quote(branch,safe='')+'/'+quote(p)) for p in chosen)
            state['repository_offsets'][repo]=(offset+len(chosen))%max(1,len(files))
            seen[repo]=common.now()
        except (RuntimeError,KeyError,subprocess.TimeoutExpired):errors.append({'repository':repo,'reason':'repository_inventory_unavailable'})
    # Search names in playlist contents too, with rotating Cyrillic, Latin and
    # transliterated aliases. App tokens may lack code-search access: report that
    # explicitly and continue with repository inventories and official websites.
    terms=[s for t in config['hunting_targets'] for s in [t['name'],*t['aliases']]]
    offset=state.get('code_search_offset',0)
    for term in (terms[offset:]+terms[:offset])[:6]:
        if deadline and time.monotonic()>deadline:break
        try:
            from urllib.parse import quote
            data=github('search/code?q='+quote('"'+term+'" extension:m3u')+'&per_page=2')
            for item in data.get('items',[]):
                document=github(item['url'].removeprefix('https://api.github.com/'))
                url=document.get('download_url')
                if url and urlsplit(url).hostname=='raw.githubusercontent.com':
                    parts=urlsplit(url).path.split('/')
                    if len(parts)>3 and re.fullmatch('[a-f0-9]{40}',parts[3]):
                        parts[3]='HEAD';url='https://raw.githubusercontent.com'+'/'.join(parts)
                    urls.append(('GitHub code search',url))
        except (RuntimeError,KeyError,subprocess.TimeoutExpired):errors.append({'query':term,'reason':'github_code_search_unavailable'})
    state['code_search_offset']=(offset+6)%len(terms)
    return urls,errors


def archived_blocks(db, url):
    return [v['block'] for ch in db['channels'].values() for v in ch['variants'].values()
            if any(s.get('url')==url for s in v.get('sources',[]))]


def source_blocks(item, db):
    provider,url=item
    try:
        blocks,issues=common.parse_external(fetch(url),url)
        return blocks,{'provider':provider,'url':url,'ok':True,'records':len(blocks),'skipped':issues}
    except (OSError,ValueError,Inconclusive,http.client.HTTPException) as error:
        blocks=archived_blocks(db,url)
        return blocks,{'provider':provider,'url':url,'ok':False,'cache_fallback':bool(blocks),
                       'records':len(blocks),'reason':type(error).__name__}


def baseline_stats(blocks, metadata, config):
    counts=Counter();ids=set()
    for block in blocks:
        ident=metadata.identity(block);ids.add(ident)
        info={**metadata.channels.get(ident,{}),'_source_group':common.attrs(block[0]).get('group-title','')}
        counts[category(ident,info,main.name_of(block),config)]+=1
    return ids,dict(counts)


def archived_entries(blocks,db,metadata):
    seen=set()
    for block in blocks:
        seen.add((metadata.identity(block),main.stream_key(block)))
        yield block,'existing main playlist','repository:playlist.m3u',True
    for ident,ch in list(db['channels'].items()):
        for key,variant in list(ch['variants'].items()):
            if (ident,key) in seen:continue
            seen.add((ident,key))
            provenance=next(iter(variant.get('sources',[])),{})
            yield variant['block'],provenance.get('provider','existing reserve'),provenance.get('url','repository:data/main-catalogue.json'),False


def independently_mapped(ident,url,db):
    automatic={'official broadcaster','reviewed official broadcaster','existing reserve'}
    return any(v['block'][-1]==url and any(s.get('provider') not in automatic for s in v.get('sources',[]))
               for v in db['channels'].get(ident,{}).get('variants',{}).values())


def reconcile_shared_pages(state,db):
    pages={}
    method='Exact anonymous HLS published on official broadcaster page'
    for ident,c in state['candidates'].items():
        for key,source in c['variants'].items():
            a=source.get('attestation') or {}
            if a.get('method')==method:pages.setdefault(a['evidence'],set()).add(ident)
    for ident,c in state['candidates'].items():
        for key,source in c['variants'].items():
            a=source.get('attestation') or {};v=db['channels'].get(ident,{}).get('variants',{}).get(key)
            if a.get('method')==method and v:
                source['identity_unconfirmed']=len(pages[a['evidence']])>1 and not independently_mapped(ident,v['block'][-1],db)


def discover():
    deadline=time.monotonic()+600
    config=load_json(CONFIG,{});state=load_json(STATE,{'version':1,'candidates':{}})
    # Existing providers/API metadata are bounded and retain good snapshots.
    audit=providers.refresh();metadata=main.Metadata();db=main.load()
    blocks=common.parse(main.PLAYLIST.read_text(encoding='utf-8-sig'))
    existing,before=baseline_stats(blocks,metadata,config)
    state['run']={'at':common.now(),'before':before,'before_total':len(blocks),'existing_ids':sorted(existing)}
    for entry in state['candidates'].values():entry['deferred_variants']=[]
    try:
        published=json.loads(fetch('https://denisczua.github.io/My-IPTV/personal-report.json',2_000_000))
        state['run']['before_personal_ids']=sorted({r['id'] for r in published['channel_list']+published.get('candidates',[])})
        state['run']['before_personal_groups']=published['groups']
    except (OSError,ValueError,KeyError,Inconclusive,http.client.HTTPException):
        state['run']['personal_baseline_unavailable']=True
    discoveries=load_json(common.DATA/'personal-discoveries.json',{})
    sources=[(s['provider'],s['url']) for s in audit['sources']]
    extra,errors=repository_sources(config,state,deadline)
    permanent=state.setdefault('source_urls',{})
    for provider,url in extra:permanent.setdefault(url,{'provider':provider,'first_seen':common.now(),'checked_at':''})
    rotated=sorted(permanent,key=lambda u:permanent[u].get('checked_at',''))[:50]
    sources=list(dict.fromkeys(sources+[(permanent[u]['provider'],u) for u in rotated]))
    documents={};source_audit=[];processed=Counter();added_streams=0;publisher_cache={}

    def ingest(block,provider,url):
        nonlocal added_streams
        processed['records']+=1
        try:
            ident=metadata.identity(block)
            attestation=reviewed_source(ident,{'block':block},discoveries)
            guest=bool(attestation) or provider in ('official broadcaster','reviewed official broadcaster')
            if not safe_transport(block,public_guest=guest):processed['credential_or_transport_hold']+=1;return
        except (ValueError,TypeError,Inconclusive):processed['credential_or_transport_hold']+=1;return
        info={**metadata.channels.get(ident,{}),'_source_group':common.attrs(block[0]).get('group-title','')}
        described=metadata.describe(block,ident)
        if described['adult_specialization'] or info.get('is_nsfw'):
            processed['specialization_hold']+=1;return
        langs=set(described['catalogue_languages']);target=targeted(ident,main.name_of(block),config)
        # Language metadata prioritizes the queue, never country or writing system.
        if not (langs & {'rus','ukr'} or target or not langs or guest):
            processed['other_language_metadata_review']+=1;return
        key=main.stream_key(block);known=key in db['channels'].get(ident,{}).get('variants',{})
        entry=state['candidates'].setdefault(ident,{'variants':{},'first_seen':common.now()})
        entry.update(name=info.get('name',described['name']),category=category(ident,info,main.name_of(block),config),
                     languages=sorted(langs),last_seen=common.now(),already_in_main=ident in existing,
                     alt_names=info.get('alt_names',[]))
        priority_source=target is not None or provider in ('official broadcaster','reviewed official broadcaster')
        if not known and added_streams>=config['max_new_streams'] and not priority_source:
            if key not in entry.setdefault('deferred_variants',[]):entry['deferred_variants'].append(key)
            processed['deferred_by_run_budget']+=1;return
        ident,key=main.add(db,metadata,block,provider,url)
        added_streams+=not known;processed['duplicate_transport']+=known
        v=db['channels'][ident]['variants'][key]
        attestation=reviewed_source(ident,v,discoveries)
        old=entry['variants'].get(key,{})
        if not attestation and old.get('attestation'):attestation=old['attestation']
        entry['variants'][key]={'attestation':attestation,'source':url,'last_seen':common.now()}

    # Finish downloads before mutating db: fallback readers see a consistent archive.
    with ThreadPoolExecutor(max_workers=4) as pool:
        fetched=list(pool.map(lambda item:source_blocks(item,db),sources))
    for (provider,url),(entries,record) in zip(sources,fetched):
        source_audit.append(record)
        if url in permanent:permanent[url]['checked_at']=common.now()
        for block in entries:ingest(block,provider,url)
    # A channel can disappear from this week's external lists while its previous
    # URL is still in our original playlist or reserve. Inventory those records
    # too, without downloading them again or discarding their playback history.
    for block,provider,url,is_main in archived_entries(blocks,db,metadata):
        processed['existing_playlist_records' if is_main else 'reserve_records']+=1
        ingest(block,provider,url)
    # Existing verified broadcaster adapters are permanent sources too, including
    # official guest live streams absent from third-party catalogues this week.
    for ident,ch in list(db['channels'].items()):
        for variant in list(ch['variants'].values()):
            attestation=reviewed_source(ident,variant,discoveries)
            if attestation:ingest(variant['block'],'reviewed official broadcaster',attestation['evidence'])
    # Review all requested fishing identities first, then rotate other official sites.
    ids=list(state['candidates']);priority={i for t in config['hunting_targets'] for i in t['ids']}
    selected=sorted(set(ids)|priority,key=lambda i:(0 if i in priority else 1,state['candidates'].get(i,{}).get('official_checked_at',''),i))[:config['max_official_sites']]
    website_counts=Counter((urlsplit(c.get('website') or '').hostname,urlsplit(c.get('website') or '').path.rstrip('/')) for c in metadata.channels.values() if c.get('website'))
    for ident in selected:
        if time.monotonic()>deadline:
            processed['official_sites_deferred_by_time']+=len(selected)-len(documents);break
        info=metadata.channels.get(ident,{})
        docs,reason=official_documents(ident,info);documents[ident]=reason
        for channel,url,attestation in official_rutube_streams(docs,metadata,deadline,publisher_cache):
            block=[f'#EXTINF:-1 tvg-id="{channel}",{metadata.channels[channel]["name"]}',url]
            ingest(block,'official broadcaster',attestation['evidence'])
            key=main.stream_key(block)
            if key in state['candidates'].get(channel,{}).get('variants',{}):state['candidates'][channel]['variants'][key]['attestation']=attestation
        # An exact anonymous HLS address embedded by the broadcaster is an eligible
        # source for CZ testing. Repository licences alone never grant this status.
        for page,text in docs:
            urls=re.findall(r'https?[^\s<>"\x27\\]+\.m3u8(?:\?[^\s<>"\x27\\]*)?',html.unescape(text.replace('\\/','/')))
            for url in dict.fromkeys(urls):
                website=urlsplit(info.get('website') or '')
                if website_counts[(website.hostname,website.path.rstrip('/'))]>1 and not independently_mapped(ident,url,db):
                    processed['official_stream_identity_hold']+=1;continue
                block=[f'#EXTINF:-1 tvg-id="{ident}",{info.get("name",ident)}',url]
                ingest(block,'official broadcaster',page)
        entry=state['candidates'].get(ident)
        if entry:
            entry['official_checked_at']=common.now();entry['official_result']=reason
            for key,source in entry['variants'].items():
                v=db['channels'][ident]['variants'].get(key)
                if not v:continue
                for page,text in docs:
                    website=urlsplit(info.get('website') or '')
                    shared=website_counts[(website.hostname,website.path.rstrip('/'))]>1
                    if v['block'][-1] in html.unescape(text.replace('\\/','/')) and (not shared or independently_mapped(ident,v['block'][-1],db)):
                        source['attestation']={'evidence':page,'reviewed_at':common.now(),'method':'Exact anonymous HLS published on official broadcaster page'}
    reconcile_shared_pages(state,db)
    state['run'].update(sources=source_audit,github_errors=errors,official_sites=documents,
                        official_api_errors=publisher_cache.get('_errors',[]),processed=dict(processed),
                        new_stream_variants=added_streams)
    common.transaction({main.STATE:common.json_text(db),STATE:common.json_text(state)})
    report=publish()
    print(json.dumps({'sources':len(sources),'records_processed':processed['records'],
                      'candidate_channels':len(state['candidates']),'new_stream_variants':added_streams,
                      'main_added':report['main_added'],'personal_added':report['personal_added']},ensure_ascii=False))


def probe_rows(db):
    state=load_json(STATE,{'candidates':{}});config=load_json(CONFIG,{'hunting_targets':[]});rows=[]
    for ident,entry in state['candidates'].items():
        for key,source in entry['variants'].items():
            if source.get('attestation') and not source.get('identity_unconfirmed') and key in db['channels'].get(ident,{}).get('variants',{}):
                rows.append((-3 if targeted(ident,entry.get('name',ident),config) else -1,0,ident,key))
    return rows


def eligible(ident,variant,source):
    if source.get('identity_unconfirmed'):return False,'official_stream_identity_unconfirmed',None
    a=source.get('attestation')
    if not a:return False,'open_distribution_unconfirmed',None
    try:age=time.time()-datetime.fromisoformat(a['reviewed_at']).timestamp()
    except (ValueError,KeyError):return False,'source_review_invalid',None
    if not 0<=age<=30*86400:return False,'source_review_stale',None
    history=[h for h in variant['history'] if h.get('measurement_version')==3 and not h.get('invalidated_reason')]
    if main.status({**variant,'history':history})!='STABLE_CZ':
        return False,main.status({**variant,'history':history}),None
    h=main.latest({**variant,'history':history});media=h.get('media',{})
    if h.get('hls_live') is not True:return False,'linear_live_stream_unconfirmed',None
    speech=h.get('speech_language',{})
    if speech.get('language') not in ('ru','uk',None) and speech.get('probability',0)>=.95 and speech.get('speech_seconds',0)>=5:
        return False,'other_spoken_language_confirmed',None
    if not all(h.get(k) for k in ('audio_decoded','video_continuous','audio_continuous')):
        return False,'decoded_continuity_unconfirmed',None
    if media.get('video_codec') not in ('h264','hevc','mpeg2video') or media.get('audio_codec') not in ('aac','mp2','mp3','ac3','eac3'):
        return False,'tizen_codec_unconfirmed',None
    if media.get('selected_audio_index')!=media.get('default_audio_index'):
        return False,'required_audio_not_default',None
    if not media.get('width') or not media.get('height') or not isinstance(media.get('default_audio_index'),int):
        return False,'media_properties_unconfirmed',None
    for check in reversed(history):
        speech=check.get('speech_language',{})
        if check.get('result')!='ok' or check.get('region')!='CZ' or not check.get('egress_sha256'):continue
        age=time.time()-datetime.fromisoformat(check['at']).timestamp()
        if (0<=age<=86400 and speech.get('language') in ('ru','uk') and speech.get('probability',0)>=.95
                and speech.get('speech_seconds',0)>=5 and speech.get('characters',0)>=30
                and check.get('media',{}).get('selected_audio_index')==media.get('default_audio_index')):
            return True,'STABLE_CZ','rus' if speech['language']=='ru' else 'ukr'
    return False,'spoken_language_unconfirmed',None


class SavedMetadata:
    """Publish/checkpoint replay must work without API caches or network access."""
    def __init__(self,db,state):
        self.channels={i:{'alt_names':c.get('alt_names',[])} for i,c in state['candidates'].items()}
        self.ids={i.casefold():i for i in db['channels']};self.names={}
        for ident,ch in db['channels'].items():
            names=[ch.get('name',ident),*self.channels.get(ident,{}).get('alt_names',[])]
            names.extend(main.name_of(v['block']) for v in ch['variants'].values())
            for name in names:self.names.setdefault(main.normalize(name),set()).add(ident)

    def identity(self,block):
        ident=common.attrs(block[0]).get('tvg-id','').split('@')[0]
        if ident:return self.ids.get(ident.casefold(),ident)
        matches=self.names.get(main.normalize(main.name_of(block)),set())
        if len(matches)==1:return next(iter(matches))
        value=common.attrs(block[0]).get('tvg-logo') or block[-1]
        return 'name:'+main.normalize(main.name_of(block))+':'+hashlib.sha256(value.encode()).hexdigest()[:16]


def repeated_failure(variant):
    spaced=[]
    for h in sorted(variant.get('history',[]),key=lambda h:h['at']):
        if h.get('measurement_version')!=3 or h.get('invalidated_reason') or h.get('region')!='CZ' or not h.get('egress_sha256'):continue
        age=time.time()-datetime.fromisoformat(h['at']).timestamp()
        if not 0<=age<=main.MAX_AGE or h['result']=='unknown':continue
        if not spaced or datetime.fromisoformat(h['at']).timestamp()-datetime.fromisoformat(spaced[-1]['at']).timestamp()>=main.MIN_INTERVAL:spaced.append(h)
    return len(spaced)>=2 and all(h['result'] in ('fail','quality_fail','geo') for h in spaced[-2:])


def replacement_block(old,new):
    """Keep user display fields; use only the replacement's verified transport options."""
    fields={'http-user-agent','http-referrer','http-referer','http-origin','http-cookie'}
    header=old[0]
    for field in fields:header=re.sub(r'\s+'+field+r'="[^"]*"','',header)
    options=''.join(' '+k+'="'+v+'"' for k,v in common.attrs(new[0]).items() if k in fields)
    oldname=main.name_of(old);header=header[:-len(oldname)]+oldname if oldname else header
    comma=len(header)-len(oldname)-1
    header=header[:comma]+options+header[comma:]
    return [header,*[l for l in old[1:-1] if l.startswith('#EXTGRP:')],
            *[l for l in new[1:-1] if not l.startswith('#EXTGRP:')],new[-1]]


def publish():
    config=load_json(CONFIG,{});state=load_json(STATE,{'candidates':{},'run':{}});db=main.load()
    reconcile_shared_pages(state,db)
    policy_path=common.DATA/'personal-policy.json';names_path=common.DATA/'personal-names.json';discoveries_path=common.DATA/'personal-discoveries.json'
    policy=load_json(policy_path,{});names=load_json(names_path,{'names':{}})['names'];discoveries=load_json(discoveries_path,{})
    oled=load_json(common.DATA/'oled-channels.json',{})
    try:_,prior=personal.export(db,policy,names,discoveries,oled);old_personal={x['id'] for x in prior['channel_list']}
    except ValueError:old_personal=set()
    original=main.PLAYLIST.read_text(encoding='utf-8-sig');blocks=common.parse(original);metadata=SavedMetadata(db,state)
    existing,before=baseline_stats(blocks,metadata,config);extra=[];details={};reasons=Counter();main_added=[];approved=[];approved_blocks=[]
    existing_transports={transport_identity(b) for b in blocks}
    expected=[b[:] for b in blocks];rewritten=original;replaced=[]
    assigned={i for g in policy.get('groups',{}).values() for i in g['ids']}
    for ident,entry in state['candidates'].items():
        choices=[];why=Counter()
        for key,source in entry['variants'].items():
            v=db['channels'].get(ident,{}).get('variants',{}).get(key)
            if not v:continue
            ok,reason,lang=eligible(ident,v,source)
            if ok and ident not in existing and transport_identity(v['block']) in existing_transports:
                why['duplicate_existing_transport']+=1
            elif ok:choices.append((main.quality(v),key,v,source,lang))
            else:why[reason]+=1
        if entry.get('deferred_variants'):why['deferred_by_run_budget']+=len(entry['deferred_variants'])
        details[ident]={'name':entry['name'],'category':entry['category'],'variants':len(entry['variants']),
                        'reasons':dict(why),'already_in_main':ident in existing}
        if not choices:reasons.update(why);continue
        _,key,v,source,lang=max(choices,key=lambda x:x[0]);ch=db['channels'][ident]
        if ch.get('adult_specialization'):continue
        # Existing manual holds always win, even if a public page changed.
        if any(r.get('publication_hold') for r in discoveries.get(ident,[]) if r.get('url')==v['block'][-1]):
            details[ident]['reasons']['manual_publication_hold']=1;continue
        name=names.get(ident) or policy.get('names',{}).get(ident)
        if not name:
            info=metadata.channels.get(ident,{})
            name=next((x for x in info.get('alt_names',[]) if re.search('[А-Яа-яІіЇїЄєҐґ]',x)),entry['name'])
        name=re.sub(r'\s*(?:\((?:\d{3,4}p|not 24/7)\)|\b(?:HD|SD|FHD|4K)\b)\s*$', '',name,flags=re.I).strip()
        block=v['block'][:];old=main.name_of(block);block[0]=block[0][:-len(old)]+name
        block=with_group(block,entry['category'])
        if ident not in existing:
            extra.append(block);existing.add(ident);main_added.append(ident)
            existing_transports.add(transport_identity(block))
        else:
            for index,oldblock in enumerate(blocks):
                if metadata.identity(oldblock)!=ident or main.stream_key(oldblock)==key:continue
                oldvariant=ch['variants'].get(main.stream_key(oldblock),{})
                if not repeated_failure(oldvariant):continue
                oldtext='\n'.join(oldblock)
                if oldtext not in rewritten:continue
                newblock=replacement_block(oldblock,v['block'])
                rewritten=rewritten.replace(oldtext,'\n'.join(newblock),1)
                expected[index]=newblock;replaced.append(ident)
                break
        if ident not in assigned:
            if 'display_group_order' not in policy:
                policy['display_group_order']=list(dict.fromkeys(['Кино','Рыбалка и охота','Путешествия и природа',
                    'Новости Украины','Новости России','OLED',*policy.get('group_names',{}).values(),
                    *policy.get('display_groups',{}).values()]))
            group='Рыбалка и охота' if entry['category']=='Охота и рыбалка' and 'Рыбалка и охота' in policy.get('groups',{}) else entry['category']
            rules=policy.setdefault('groups',{}).setdefault(group,{'limit':10000,'ids':[]})
            rules['ids'].append(ident);assigned.add(ident)
            policy.setdefault('display_groups',{})[ident]=policy.get('group_names',{}).get(group,entry['category'])
            display=policy['display_groups'][ident]
            if display not in policy.setdefault('display_group_order',[]):policy['display_group_order'].append(display)
            policy.setdefault('names',{}).setdefault(ident,name)
        a=source['attestation'];v['rights_evidence']=a['evidence'];v['weekly_languages']=[lang]
        record={'url':v['block'][-1],'evidence':a['evidence'],'reviewed_at':a['reviewed_at'],
                'method':a['method'],'language':lang,'weekly_discovery':True}
        if not any(r['url']==record['url'] for r in discoveries.setdefault(ident,[])):discoveries[ident].append(record)
        approved_blocks.append(block)
        approved.append(ident);details[ident].update(status='STABLE_CZ',selected_variant=key,language=lang,
                                                    resolution=str(main.latest(v)['media'].get('width'))+'×'+str(main.latest(v)['media'].get('height')))
    updated=rewritten+('' if rewritten.endswith('\n') else '\n')+'\n'.join(line for b in extra for line in b)+('\n' if extra else '')
    parsed=common.parse(updated)
    if len(parsed)!=len(blocks)+len(extra) or parsed[:len(blocks)]!=expected or len(replaced)>max(1,len(blocks)*.05):
        raise ValueError('Additive publication invariant failed; retain previous playlist')
    if not parsed:raise ValueError('Empty publication forbidden')
    try:_,after_personal=personal.export(db,policy,names,discoveries,oled);new_personal={x['id'] for x in after_personal['channel_list']}
    except ValueError:new_personal=old_personal
    run=state.setdefault('run',{})
    run['main_added_ids']=sorted(set(run.get('main_added_ids',[]))|set(main_added))
    run['main_replaced_ids']=sorted(set(run.get('main_replaced_ids',[]))|set(replaced))
    personal_baseline=set(run.get('before_personal_ids',old_personal))
    run['personal_added_ids']=sorted(set(run.get('personal_added_ids',[]))|(new_personal-personal_baseline))
    per_category={c:{'before':run.get('before',before).get(c,0),'found':0,'added':0,'replaced':0,'personal_added':0,'reasons':{}} for c in CATEGORIES}
    for ident,row in details.items():
        stat=per_category.setdefault(row['category'],{'before':0,'found':0,'added':0,'personal_added':0,'reasons':{}})
        stat['found']+=1;stat['added']+=ident in run['main_added_ids'];stat['replaced']+=ident in run['main_replaced_ids'];stat['personal_added']+=ident in run['personal_added_ids']
        for reason,n in row['reasons'].items():stat['reasons'][reason]=stat['reasons'].get(reason,0)+n
    report={'at':common.now(),'run_started_at':run.get('at'),'before':run.get('before_total',len(blocks)),'after':len(parsed),
            'main_added':len(run['main_added_ids']),'added_this_publication':len(main_added),
            'replaced_streams':len(run['main_replaced_ids']),'personal_added':len(run['personal_added_ids']),'approved_cz_channels':len(approved),
            'sources':state.get('run',{}).get('sources',[]),'github_errors':state.get('run',{}).get('github_errors',[]),
            'official_api_errors':state.get('run',{}).get('official_api_errors',[]),
            'processed':state.get('run',{}).get('processed',{}),'categories':per_category,'channels':details,
            'hunting_targets':{t['name']:{'channels':{i:details[i] for i in t['ids'] if i in details},
                'official_sites':{i:state.get('run',{}).get('official_sites',{}).get(i,'not_checked_this_run') for i in t['ids']},
                'reason':'see channel proof/rights reasons' if any(i in details for i in t['ids']) else 'no matching public stream in checked sources'}
                for t in config['hunting_targets']},
            'note':'Found is not playable or legally cleared. Only reviewed open broadcaster sources with repeated decoded CZ proof are added. Existing main records never deleted or renamed.'}
    files={main.STATE:common.json_text(db),STATE:common.json_text(state),REPORT:common.json_text(report),
           policy_path:common.json_text(policy),discoveries_path:common.json_text(discoveries)}
    if extra or replaced:files[common.DATA/'playlist-before-weekly-additions.m3u']=original;files[main.PLAYLIST]=updated
    files[common.ROOT/'docs/WEEKLY-DISCOVERY-REPORT.md']=write_markdown(report)
    from protected_ottplayer import prepare_append
    files.update(prepare_append(common.ROOT,approved_blocks,db))
    common.transaction(files)
    return report


def write_markdown(report):
    labels={'open_distribution_unconfirmed':'открытый разрешённый источник не подтверждён',
            'UNKNOWN_CZ':'недостаточно проверок из Чехии','UNSTABLE_CZ':'нестабильное воспроизведение',
            'GEO_BLOCKED_CZ':'подтверждена геоблокировка','OFFLINE':'повторные отказы',
            'spoken_language_unconfirmed':'язык звуковой дорожки не подтверждён',
            'other_spoken_language_confirmed':'подтверждён другой язык',
            'linear_live_stream_unconfirmed':'линейный эфир не подтверждён',
            'required_audio_not_default':'нужная дорожка не выбрана по умолчанию',
            'duplicate_existing_transport':'тот же поток уже есть под другим идентификатором',
            'official_stream_identity_unconfirmed':'не подтверждено соответствие URL конкретному телеканалу'}
    lines=['# Еженедельный поиск IPTV', '', 'Дата отчёта (UTC): '+report['at'], '',
           f"Основной плейлист: {report['before']} → {report['after']} записей. Новых каналов: {report['main_added']}; замен после повторных сбоев: {report.get('replaced_streams',0)}.",
           f"Дополнительно допущено в персональный OTTPlayer: {report['personal_added']}. Найденный адрес не считается рабочим каналом.", '',
           '| Категория | Было в полном плейлисте | Найдено кандидатов | Добавлено | Заменено потоков | Добавлено в OTTPlayer |',
           '|---|---:|---:|---:|---:|---:|']
    for name,row in report['categories'].items():
        lines.append(f"| {name} | {row['before']} | {row['found']} | {row['added']} | {row.get('replaced',0)} | {row['personal_added']} |")
    lines+=['','## Причины по категориям','']
    for name,row in report['categories'].items():
        reasons='; '.join(labels.get(k,k)+': '+str(v) for k,v in row['reasons'].items())
        lines.append('- '+name+': '+(reasons or 'нет отклонённых вариантов'))
    lines+=['','## Охота и рыбалка: запрошенные каналы','']
    for name,target in report['hunting_targets'].items():
        statuses=[]
        for ident,row in target['channels'].items():
            statuses.append(ident+': '+(row.get('status') or ', '.join(labels.get(k,k) for k in row['reasons'])))
        lines.append('- '+name+': '+('; '.join(statuses) or target['reason']))
    lines+=['','## Подтверждённые каналы','']
    for ident,row in report['channels'].items():
        if row.get('status')=='STABLE_CZ':lines.append(f"- {row['name']} — {row['category']}; {row['resolution']}; {row['language']}; STABLE_CZ.")
    lines+=['','Полный машинный отчёт: `data/weekly-discovery-report.json`. Причины относятся к вариантам потоков; у одного канала возможны несколько причин.',
            '«Было» означает записи полного исходного плейлиста всех языков, а не количество подтверждённых работающих русскоязычных каналов.',
            'GitHub-hosted проверки не являются подтверждением доступности из Чехии. Непроверенные источники не публикуются.']
    return '\n'.join(lines)+'\n'


def pending_probe_rows(db, clock=None):
    clock=time.time() if clock is None else clock
    pending=[]
    for row in probe_rows(db):
        variant=db['channels'][row[-2]]['variants'][row[-1]]
        history=[]
        for h in sorted(variant['history'],key=lambda x:x['at']):
            age=clock-datetime.fromisoformat(h['at']).timestamp()
            if h.get('measurement_version')!=3 or h.get('invalidated_reason') or h.get('region')!='CZ' or not h.get('egress_sha256') or not 0<=age<=main.MAX_AGE:continue
            if not history or datetime.fromisoformat(h['at']).timestamp()-datetime.fromisoformat(history[-1]['at']).timestamp()>=main.MIN_INTERVAL:history.append(h)
        if len(history)>=3 and clock-datetime.fromisoformat(history[-1]['at']).timestamp()<21600:continue
        pending.append(row)
    return pending


def queue_checks():
    if not pending_probe_rows(main.load()):
        print('No CZ work due: recent completed checks retained; unresolved sources remain in the report');return
    active=github('repos/'+os.environ.get('GITHUB_REPOSITORY','Denisczua/My-IPTV')+'/actions/workflows/cz.yml/runs?per_page=30')
    if any(r['status']!='completed' for r in active.get('workflow_runs',[])):
        print('CZ checks already queued/running; saved discovery progress will resume there');return
    subprocess.run(['gh','workflow','run','cz.yml','--ref','main','-f','weekly_only=true','-f','max_streams=120','-f','budget_seconds=1500'],check=True,timeout=30)


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('command',choices=['discover','publish','queue'])
    args=parser.parse_args()
    if args.command=='queue':queue_checks()
    else:
        with common.lock():
            if args.command=='discover':discover()
            else:print(json.dumps(publish(),ensure_ascii=False))
