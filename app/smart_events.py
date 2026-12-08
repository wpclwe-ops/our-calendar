"""Consent-gated derived event text, shared categories and durable bounded jobs.

Event-owned metadata lives under server-owned `smart` in versioned event JSON so
normal recurrence and signed archives retain it atomically with the edited fields.
No provider client is available to this module.
"""
from copy import deepcopy
from datetime import timedelta
import logging
import math
import random
import re
import unicodedata
from difflib import SequenceMatcher
from .service import dump, load, uid
from .security import require, Problem, digest
from .recurrence import stamp, utcnow
from .ai_client import OpenAIClient, INSTRUCTIONS, PROMPT_VERSION, valid_score

log = logging.getLogger(__name__)
OPERATIONS = ('translate', 'titles', 'categorize')
TRANSIENT_ERRORS = {'smart_unavailable', 'smart_rate_limited', 'smart_incomplete', 'smart_auth_error'}

DEFAULTS = {'consent': False, 'translate': True, 'titles': True, 'categorize': True, 'mode': 'suggest',
            'remember': True, 'include_internal': False, 'display_short': True}
PRICES = {'gpt-6-luna': (0.10, 0.50), 'gpt-5.4-mini': (0.75, 4.50)}


def preferences(data):
    return {**DEFAULTS, **data.get('smart_events', {})}


def validate_preferences(value):
    require(isinstance(value, dict) and set(value) <= set(DEFAULTS), 'invalid_settings')
    for key, v in value.items():
        require(v in ('suggest', 'auto') if key == 'mode' else type(v) is bool, 'invalid_settings')


def metadata(data):
    meta = deepcopy(data.get('smart', {}))
    meta.setdefault('version', 1)
    meta.setdefault('fields', {})
    meta.setdefault('short_titles', {})
    meta.setdefault('category', {'manual': bool(data.get('category_id')), 'origin': 'legacy'})
    for lang in ('ru', 'en'):
        for field in ('title', 'description'):
            meta['fields'].setdefault(lang + '.' + field, {'manual': bool(data.get('translations', {}).get(lang, {}).get('manual')), 'stale': False})
    return meta


def validate_metadata(meta):
    require(isinstance(meta, dict) and len(dump(meta)) <= 90000, 'invalid_smart_data')
    require(set(meta) <= {'version','fields','short_titles','category','source','languages','input_hash','excluded'}, 'invalid_smart_data')
    require(meta.get('version', 1) == 1, 'invalid_smart_data')
    for lang, value in meta.get('short_titles', {}).items():
        require(lang in ('ru', 'en') and isinstance(value, str) and len(value) <= 300, 'invalid_smart_data')
    for key, value in meta.get('fields', {}).items():
        require(key in {l+'.'+f for l in ('ru','en') for f in ('title','description','short_title')} and isinstance(value, dict), 'invalid_smart_data')
        require(set(value) <= {'manual','stale'} and all(type(v) is bool for v in value.values()), 'invalid_smart_data')
    source = meta.get('source', {})
    require(isinstance(source, dict) and set(source) <= {'title','description','provider'}, 'invalid_smart_data')
    require(all(isinstance(v, str) for v in source.values()), 'invalid_smart_data')
    cat = meta.get('category', {})
    require(isinstance(cat, dict) and set(cat) <= {'manual','origin','suggestion','confidence','ambiguous','context_hash'}, 'invalid_smart_data')
    require(type(cat.get('manual', False)) is bool, 'invalid_smart_data')
    require(cat.get('suggestion') is None or isinstance(cat.get('suggestion'), str), 'invalid_smart_data')
    require(isinstance(meta.get('languages', []), list) and len(meta.get('languages', [])) <= 12 and all(isinstance(v,str) and len(v)<=32 for v in meta.get('languages', [])), 'invalid_smart_data')


def manual_edit(data, previous, changes):
    """Called only by authenticated user mutation paths, never trusting client flags."""
    old = previous or {}
    meta = metadata(old)
    text_changed = any(data.get(k, '') != old.get(k, '') for k in ('title', 'description'))
    if text_changed:
        for value in meta['fields'].values():
            value['stale'] = True
        meta['category'].pop('suggestion', None)
        meta.pop('input_hash', None)
    if 'translations' in changes:
        for lang in ('ru', 'en'):
            tr = data.get('translations', {}).get(lang, {})
            before = old.get('translations', {}).get(lang, {})
            for field in ('title', 'description'):
                if tr.get(field, '') != before.get(field, ''):
                    meta['fields'][lang+'.'+field] = {'manual': True, 'stale': False}
            if tr:
                tr['manual'] = any(meta['fields'][lang+'.'+f]['manual'] for f in ('title','description'))
    if 'category_id' in changes and (data.get('category_id') != old.get('category_id') or (not previous and data.get('category_id'))):
        meta['category'] = {'manual': True, 'origin': 'manual'}
    if not previous or (text_changed and meta.get('source',{}).get('provider')=='local'):
        meta['source']={'title':data.get('title',''),'description':data.get('description',''),'provider':'local'}
    data['smart'] = meta


def missing_outputs(data, settings):
    meta = metadata(data)
    missing = set()
    for lang in ('ru', 'en'):
        if settings['translate']:
            translation = data.get('translations', {}).get(lang, {})
            for field in ('title', 'description'):
                key = f'{lang}.{field}'
                protection = meta['fields'][key]
                if data.get(field) and not protection['manual'] and (
                        protection.get('stale') or not translation.get(field)):
                    missing.add(key)
        if settings['titles']:
            key = f'{lang}.short_title'
            protection = meta['fields'].get(key, {})
            if not protection.get('manual') and (key not in meta['fields'] or protection.get('stale')):
                missing.add(key)
    category = meta['category']
    if settings['categorize'] and not data.get('category_id') and not category.get('manual'):
        if 'context_hash' not in category or (settings['auto'] and category.get('suggestion')
                and not category.get('ambiguous') and category.get('confidence', 0) >= .95):
            missing.add('category')
    return missing


def source_changed(data):
    meta = metadata(data)
    for value in meta['fields'].values():
        value['stale'] = True
    meta.pop('input_hash', None)
    meta['category'].pop('suggestion', None)
    data['smart'] = meta


def capture_source(data, title=None, description=None, provider=''):
    meta = metadata(data)
    meta['source'] = {'title': data['title'] if title is None else title,
                      'description': data.get('description','') if description is None else description,
                      'provider': provider}
    data['smart'] = meta


def _scope(c, event_id, occurrence=''):
    row = c.execute('SELECT * FROM events WHERE id=?', (event_id,)).fetchone()
    if not row or row['deleted_at']:
        return None
    data = load(row['data'])
    patch = None
    if occurrence:
        ov = c.execute('SELECT data FROM overrides WHERE event_id=? AND occurrence=?', (event_id, occurrence)).fetchone()
        if not ov:
            if not data.get('rrule'):return None
            from datetime import datetime
            from .recurrence import occurrences,zone
            try:
                target=datetime.fromisoformat(occurrence).replace(tzinfo=zone(data['timezone']))
                if not any(k==occurrence for k,_,_ in occurrences(data,target-timedelta(days=2),target+timedelta(days=2))):return None
            except (ValueError,TypeError,Problem):return None
        patch = load(ov['data']) if ov else {}
        if patch.get('deleted'):
            return None
        data = {**data, **patch}
        if 'smart' not in patch and any(k in patch for k in ('title','description')):
            data.pop('smart', None)
    return dict(row), data, patch


def _allowed(c, config, row, data):
    if not config.openai_api_key or metadata(data).get('excluded'):
        return None
    cal = c.execute("SELECT * FROM calendars WHERE id=? AND state='active'", (row['calendar_id'],)).fetchone()
    if not cal:
        return None
    owners = []
    for provider in ('google', 'icloud'):
        owners += [r['user_id'] for r in c.execute(f'''SELECT a.user_id FROM {provider}_links l
            JOIN {provider}_sources s ON s.id=l.source_id JOIN {provider}_accounts a ON a.id=s.account_id
            WHERE l.event_id=? AND l.state!='disconnected' ''', (row['id'],))]
    internal = not owners
    if internal:
        owners = [data.get('creator_id')]
    settings = []
    for person in set(owners):
        user = c.execute('''SELECT u.data FROM users u JOIN members m ON m.user_id=u.id
            WHERE u.id=? AND m.calendar_id=? AND m.active=1''', (person,row['calendar_id'])).fetchone()
        if not user:
            return None
        prefs = preferences(load(user['data']))
        if not prefs['consent'] or (internal and not prefs['include_internal']):
            return None
        settings.append(prefs)
    # Shared internal text requires both participants' explicit opt-in.
    if internal:
        for member in c.execute('SELECT u.data,m.active FROM users u JOIN members m ON m.user_id=u.id WHERE m.calendar_id=?', (row['calendar_id'],)):
            prefs = preferences(load(member['data']))
            if not member['active'] or not prefs['consent'] or not prefs['include_internal']:
                return None
            settings.append(prefs)
    if not settings:
        return None
    return {'translate': all(v['translate'] for v in settings), 'titles': all(v['titles'] for v in settings), 'categorize': all(v['categorize'] for v in settings),
            'auto': config.smart_auto_categories and bool(cal['second_id']) and not c.execute('SELECT 1 FROM members WHERE calendar_id=? AND active=0',(row['calendar_id'],)).fetchone() and all(preferences(load(m['data']))['consent'] and preferences(load(m['data']))['categorize'] and preferences(load(m['data']))['mode']=='auto'
                for m in c.execute('SELECT u.data FROM users u JOIN members m ON m.user_id=u.id WHERE m.calendar_id=? AND m.active=1', (row['calendar_id'],)))}


def normalized_title(text):
    # Keep digits and words: dates, service variants and flight numbers matter.
    return ' '.join(re.findall(r'\w+', unicodedata.normalize('NFKC', text).casefold()))


def category_catalog(c, calendar_id):
    return [{'id': r['id'], 'name': load(r['data'])['name'],
             'translations': load(r['data']).get('translations', {}),
             'description': load(r['data']).get('description', '')}
            for r in c.execute('SELECT * FROM categories WHERE calendar_id=? ORDER BY id', (calendar_id,))]


def related_rule(rule, title):
    a, b = normalized_title(rule['match']), normalized_title(title)
    words_a, words_b = set(a.split()), set(b.split())
    return (len(words_a & words_b) >= 3 and
            len(words_a & words_b) / max(len(words_a | words_b), 1) >= .6 and
            SequenceMatcher(None, a, b).ratio() >= .75)


DETAIL_PATTERN = re.compile(
    r'(?P<url>https?://[^\s<>]+)|(?P<flight>\b[A-Z]{2}[ ]?\d{2,5}\b)'
    r'|(?P<time>\b(?:[01]?\d|2[0-3]):[0-5]\d(?:\s*(?i:am|pm)\b)?)(?![:\d])'
    r'|(?P<number>(?<!\w)[+−-]?\d+(?:[.,:]\d+)*)')


def critical_details(text):
    details = set()
    for match in DETAIL_PATTERN.finditer(text):
        kind, token = match.lastgroup, match.group()
        if kind == 'time':
            hours, suffix = token.split(':', 1)
            hour, minute = int(hours), int(suffix[:2])
            period = suffix[2:].strip().lower()
            if period and 1 <= hour <= 12:
                hour = hour % 12 + (12 if period == 'pm' else 0)
            details.add((kind, hour, minute))
        elif kind == 'number':
            token = token.replace('−', '-')
            # Three digits after a separator can mean grouping or decimals.
            if re.fullmatch(r'[+-]?\d+,\d{1,2}', token):
                token = token.replace(',', '.')
            details.add((kind, token))
        elif kind == 'flight':
            details.add((kind, token.replace(' ', '')))
        else:
            details.add((kind, token))
    return details


def _payload(c, row, data, settings):
    cal = c.execute('SELECT first_id,second_id FROM calendars WHERE id=?', (row['calendar_id'],)).fetchone()
    aliases = {cal['first_id']: 'owner_A', cal['second_id']: 'owner_B', 'both': 'both'}
    categories = category_catalog(c, row['calendar_id']) if settings['categorize'] else []
    rules = [load(r['data']) for r in c.execute('SELECT data FROM smart_rules WHERE calendar_id=? ORDER BY id', (row['calendar_id'],))]
    eligible = [r for r in rules if r['enabled'] and r['owner']==data.get('owner')]
    rules = [r for r in eligible if normalized_title(r['match'])==normalized_title(data['title'])]
    related = [r for r in eligible if r not in rules and related_rule(r, data['title'])][:8]
    # Never send Telegram IDs or unrelated rules to the external processor.
    hints = [{k:r[k] for k in ('match','category_id','short_titles') if k in r} for r in rules]
    payload = {'title': data['title'], 'description': data.get('description',''),
               'owner': aliases.get(data.get('owner'), 'both'), 'categories': categories, 'confirmed_rules': hints,
               'related_examples': [{k:r[k] for k in ('match','category_id') if k in r} for r in related]}
    require(len(dump(payload).encode()) <= 150000, 'smart_input_too_large', 422)
    fingerprint = digest(dump({'input':payload,'settings':settings,'protected':metadata(data), 'prompt':PROMPT_VERSION}))
    cache_hash = digest(dump({'input':payload, 'prompt':PROMPT_VERSION,
                              'operations':{key:settings[key] for key in OPERATIONS}}))
    return payload, fingerprint, cache_hash, rules


def enqueue(c, config, event_id, force=False, replace_fields=None, only_occurrence=None,
            retry_failed=False, fill_missing=False):
    row = c.execute('SELECT * FROM events WHERE id=?', (event_id,)).fetchone()
    if not row or row['deleted_at']:
        return False
    scopes = [''] + [ov['occurrence'] for ov in c.execute('SELECT * FROM overrides WHERE event_id=?', (event_id,))
                    if any(k in load(ov['data']) for k in ('title','description','smart')) and not load(ov['data']).get('deleted')]
    if only_occurrence is not None:scopes=[only_occurrence]
    handled = False
    for occurrence in scopes:
        scoped = _scope(c,event_id,occurrence)
        if not scoped:
            continue
        current, data, _ = scoped
        settings = _allowed(c,config,current,data)
        if not settings or not any(settings[key] for key in OPERATIONS):
            continue
        payload, fingerprint, cache_hash, _ = _payload(c,current,data,settings)
        old = c.execute('SELECT * FROM smart_jobs WHERE event_id=? AND occurrence=?', (event_id,occurrence)).fetchone()
        if (not force and old and old['input_hash']==fingerprint
                and old['state'] in ('pending','running','retry_wait','ready','failed','budget_paused')
                and not (retry_failed and old['state']=='failed')):
            handled = True
            continue
        token = uid()
        c.execute('''INSERT INTO smart_jobs(event_id,occurrence,calendar_id,generation,input_hash,cache_hash,payload,state,next_at)
            VALUES(?,?,?,?,?,?,?,'pending',?) ON CONFLICT(event_id,occurrence) DO UPDATE SET
            generation=excluded.generation,input_hash=excluded.input_hash,cache_hash=excluded.cache_hash,
            payload=excluded.payload,state='pending',attempts=0,error=NULL,next_at=excluded.next_at,lease_until=NULL''',
            (event_id,occurrence,row['calendar_id'],token,fingerprint,cache_hash,
             dump({'input':payload,'settings':settings,'replace_fields':replace_fields or [],
                   'force':force,'fill_missing':fill_missing}),stamp()))
        handled = True
    if handled:
        c.execute("UPDATE translation_jobs SET state='cancelled' WHERE kind='event' AND resource_id=?", (event_id,))
    return handled


def validate_result(result, payload):
    from .ai_client import SCHEMA
    require(isinstance(result,dict) and set(result)==set(SCHEMA['properties']), 'smart_invalid_response', 502)
    require(type(result['ambiguous']) is bool, 'smart_invalid_response', 502)
    require(isinstance(result['languages'],list) and len(result['languages'])<=12 and all(isinstance(v,str) and len(v)<=32 for v in result['languages']), 'smart_invalid_response',502)
    for key in ('translations','short_titles','short_confidence'):
        require(isinstance(result[key],dict) and set(result[key])=={'ru','en'}, 'smart_invalid_response',502)
    def score(v):
        require(type(v) in (float,int) and math.isfinite(v) and 0<=v<=1, 'smart_invalid_response',502)
    for lang in ('ru','en'):
        tr = result['translations'][lang]
        require(isinstance(tr,dict) and set(tr)=={'title','description'}, 'smart_invalid_response',502)
        require(isinstance(tr['title'],str) and 0<len(tr['title'].strip())<=300 and isinstance(tr['description'],str) and len(tr['description'])<=20000, 'smart_invalid_response',502)
        require(bool(payload['description'].strip()) or not tr['description'].strip(), 'smart_invalid_response',502)
        short = result['short_titles'][lang]
        require(short is None or (isinstance(short,str) and 0<len(short.strip())<=300), 'smart_invalid_response',502)
        score(result['short_confidence'][lang])
    require(result['category_id'] is None or result['category_id'] in {c['id'] for c in payload['categories']}, 'smart_invalid_category',502)
    score(result['category_confidence'])
    for lang in ('ru', 'en'):
        for field in ('title', 'description'):
            require(critical_details(payload[field]) <= critical_details(result['translations'][lang][field]),
                    'smart_detail_loss', 502)
    return result


def event_sections(result, payload, settings, errors):
    require(isinstance(result, dict), 'smart_invalid_response', 502)
    sections = {}
    languages = result.get('languages')
    if isinstance(languages, list) and len(languages) <= 12 and all(
            isinstance(value, str) and len(value) <= 32 for value in languages):
        sections['languages'] = languages
    for lang in ('ru', 'en'):
        if settings['translate']:
            translations = result.get('translations')
            translation = translations.get(lang) if isinstance(translations, dict) else None
            for field, limit in (('title', 300), ('description', 20000)):
                stage = f'translate.{lang}.{field}'
                value = translation.get(field) if isinstance(translation, dict) else None
                if (not isinstance(value, str) or len(value) > limit
                        or bool(value.strip()) != bool(payload[field].strip())):
                    errors[stage] = 'smart_invalid_response'
                elif not critical_details(payload[field]) <= critical_details(value):
                    errors[stage] = 'smart_detail_loss'
                else:
                    sections.setdefault('translations', {}).setdefault(lang, {})[field] = value
        if settings['titles'] and 'source_title' not in errors:
            titles, scores = result.get('short_titles'), result.get('short_confidence')
            title = titles.get(lang) if isinstance(titles, dict) else None
            score = scores.get(lang) if isinstance(scores, dict) else None
            if (not isinstance(titles, dict) or lang not in titles or not valid_score(score)
                    or (title is not None and (not isinstance(title, str) or not 0 < len(title.strip()) <= 300))):
                errors[f'short_title.{lang}'] = 'smart_invalid_response'
            else:
                sections.setdefault('short_titles', {})[lang] = title if score >= .9 else None
    if settings['categorize']:
        category = result.get('category_id')
        score, ambiguous = result.get('category_confidence'), result.get('ambiguous')
        if 'category_id' not in result or (category is not None and (
                not isinstance(category, str) or category not in {v['id'] for v in payload['categories']})):
            errors['categorize'] = 'smart_invalid_category'
        elif not valid_score(score) or type(ambiguous) is not bool:
            errors['categorize'] = 'smart_invalid_response'
        else:
            evidence = result.get('category_evidence')
            evidence = evidence if isinstance(evidence, str) and len(evidence) <= 300 else ''
            sections['category'] = category, score, ambiguous, evidence
    return sections


class SmartEvents:
    def __init__(self, service, transport=None):
        self.s = service
        self.config = service.config
        self.transport = transport
        self.client = OpenAIClient(self.config)

    def status(self, actor):
        with self.s.db.transaction() as c:
            cal = self.s.calendar(c,actor)
            jobs = {r['state']:r['n'] for r in c.execute('SELECT state,count(*) n FROM smart_jobs WHERE calendar_id=? GROUP BY state', (cal['id'],))}
            spent = c.execute("SELECT coalesce(sum(reserved),0) FROM smart_usage WHERE month=? AND calendar_id=?", (stamp()[:7],cal['id'])).fetchone()[0]
            last=c.execute("SELECT value FROM runtime WHERE key='smart_last_result'").fetchone()
            return {'last_result':load(last['value']) if last else None,'configured':bool(self.config.openai_api_key), 'automatic_available':self.config.smart_auto_categories, 'preferences':preferences(self.s.user(c,actor)),
                    'jobs':jobs,'processed':jobs.get('ready',0),'selected':sum(jobs.values()), 'month_reserved_usd':round(spent,5), 'monthly_limit_usd':None,
                    'rules':[{'id':r['id'],**load(r['data'])} for r in c.execute('SELECT * FROM smart_rules WHERE calendar_id=?', (cal['id'],)) if load(r['data']).get('author')==actor]}

    def preview(self,actor,offset=0):
        require(type(offset) is int and 0<=offset<=100000,'invalid_request')
        require(bool(self.config.openai_api_key),'smart_not_configured',503)
        with self.s.db.transaction() as c:
            cal=self.s.calendar(c,actor)
            rows=c.execute("SELECT * FROM events WHERE calendar_id=? AND deleted_at IS NULL ORDER BY json_extract(data,'$.start') DESC,id LIMIT 51 OFFSET ?",(cal['id'],offset)).fetchall()
            items=[]
            for row in rows[:50]:
                data=load(row['data'])
                if _allowed(c,self.config,row,data):items.append({'id':row['id'],'revision':row['revision'],'title':data['title'],'start':data['start']})
            token=uid()
            c.execute('DELETE FROM smart_previews WHERE expires_at<=?',(stamp(),))
            c.execute('INSERT INTO smart_previews VALUES(?,?,?,?,?)',(token,actor,cal['id'],dump(items),stamp(utcnow()+timedelta(minutes=10))))
            return {'preview_id':token,'items':items,'offset':offset,'has_more':len(rows)>50}

    def batch(self,actor,preview_id,ids):
        require(isinstance(ids,list) and 0<len(ids)<=50 and all(isinstance(v,str) for v in ids) and len(set(ids))==len(ids),'invalid_selection')
        with self.s.db.transaction() as c:
            cal=self.s.calendar(c,actor)
            preview=c.execute('SELECT * FROM smart_previews WHERE id=? AND user_id=? AND calendar_id=? AND expires_at>?',(preview_id,actor,cal['id'],stamp())).fetchone()
            require(preview is not None,'preview_required',409)
            known={v['id']:v for v in load(preview['data'])}
            for event_id in ids:
                require(event_id in known,'invalid_selection')
                row=self.s.event_row(c,actor,event_id)
                require(row['revision']==known[event_id]['revision'],'revision_conflict',409)
                require(_allowed(c,self.config,row,load(row['data'])),'smart_consent_required',403)
            queued = sum(enqueue(c,self.config,event_id,retry_failed=True) for event_id in ids)
            c.execute('DELETE FROM smart_previews WHERE id=?',(preview_id,))
        return {'queued':queued}

    def request(self, actor, event_id, occurrence='', replace_fields=None):
        allowed = {l+'.'+f for l in ('ru','en') for f in ('title','description','short_title')}
        replace_fields = replace_fields or []
        require(isinstance(replace_fields,list) and set(replace_fields)<=allowed, 'invalid_smart_fields')
        with self.s.db.transaction() as c:
            self.s.event_row(c,actor,event_id)
            scoped = _scope(c,event_id,occurrence)
            require(scoped is not None, 'event_not_found',404)
            require(bool(self.config.openai_api_key), 'smart_not_configured',503)
            require(_allowed(c,self.config,scoped[0],scoped[1]), 'smart_consent_required',403)
            enqueue(c,self.config,event_id,force=True,replace_fields=replace_fields,only_occurrence=occurrence)
        return {'queued':True}

    def edit(self, actor, event_id, revision, occurrence='', short_titles=None, category_action=None, remember=False, excluded=None, expected_suggestion=None):
        require(type(remember) is bool, 'invalid_request')
        with self.s.db.transaction() as c:
            row = self.s.event_row(c,actor,event_id)
            require(row['revision']==revision,'revision_conflict',409)
            scoped = _scope(c,event_id,occurrence)
            require(scoped is not None, 'event_not_found',404)
            row,data,patch = scoped
            meta = metadata(data)
            if excluded is not None:
                require(type(excluded) is bool,'invalid_request')
                meta['excluded'] = excluded
            if short_titles is not None:
                require(isinstance(short_titles,dict) and set(short_titles)<={'ru','en'},'invalid_smart_fields')
                for lang,value in short_titles.items():
                    require(isinstance(value,str) and len(value)<=300,'invalid_text')
                    meta['short_titles'][lang]=value.strip()
                    meta['fields'][lang+'.short_title']={'manual':True,'stale':False}
            if category_action is not None:
                require(category_action in ('accept','reject','unlock'),'invalid_request')
                suggestion = meta['category'].get('suggestion')
                if category_action=='accept':
                    require(suggestion and suggestion==expected_suggestion,'smart_suggestion_stale',409)
                    require(suggestion and c.execute('SELECT 1 FROM categories WHERE id=? AND calendar_id=?',(suggestion,row['calendar_id'])).fetchone(),'invalid_category')
                    catalog=category_catalog(c, row['calendar_id'])
                    require(meta['category'].get('context_hash')==digest(dump(catalog)),'smart_suggestion_stale',409)
                    data['category_id']=suggestion
                    meta['category']={'manual':True,'origin':'confirmed'}
                elif category_action=='reject':
                    meta['category']={'manual':True,'origin':'manual'}
                else:
                    meta['category']={'manual':False,'origin':'unset'}
            data['smart']=meta
            self.s.validate_event(c,self.s.calendar(c,actor),data)
            self._store(c,row,occurrence,data,patch)
            if remember:
                require(preferences(self.s.user(c,actor))['remember'],'smart_remember_disabled')
                require(short_titles is not None or category_action=='accept','invalid_request')
                rule={'match':data['title'].strip(),'owner':data['owner'],'enabled':True,'author':actor}
                if short_titles is not None:rule['short_titles']=meta['short_titles']
                if category_action=='accept':rule['category_id']=data.get('category_id')
                existing=c.execute('SELECT * FROM smart_rules WHERE calendar_id=?',(row['calendar_id'],)).fetchall()
                # Conflicting confirmed rules remain explicit; never silently replace a partner's rule.
                if not any(load(r['data'])==rule for r in existing):
                    c.execute('INSERT INTO smart_rules VALUES(?,?,?)',(uid(),row['calendar_id'],dump(rule)))
            c.execute("UPDATE smart_jobs SET state='cancelled',generation=? WHERE event_id=? AND occurrence=?",(uid(),event_id,occurrence))
        return {'ok':True}

    def rule(self,actor,rule_id,enabled=None,delete=False,changes=None):
        with self.s.db.transaction() as c:
            cal=self.s.calendar(c,actor)
            row=c.execute('SELECT * FROM smart_rules WHERE id=? AND calendar_id=?',(rule_id,cal['id'])).fetchone()
            require(row is not None,'resource_not_found',404)
            require(load(row['data']).get('author')==actor,'resource_not_found',404)
            if delete:c.execute('DELETE FROM smart_rules WHERE id=?',(rule_id,))
            else:
                changes=changes or {}
                require(isinstance(changes,dict) and set(changes)<={'enabled','match','short_titles','category_id'},'invalid_request')
                if enabled is not None:changes={**changes,'enabled':enabled}
                data=load(row['data'])
                if 'enabled' in changes:require(type(changes['enabled']) is bool,'invalid_request')
                if 'match' in changes:require(isinstance(changes['match'],str) and 0<len(changes['match'].strip())<=300,'invalid_text')
                if 'category_id' in changes:
                    require(changes['category_id'] is None or isinstance(changes['category_id'],str),'invalid_category')
                    require(changes['category_id'] is None or c.execute('SELECT 1 FROM categories WHERE id=? AND calendar_id=?',(changes['category_id'],cal['id'])).fetchone(),'invalid_category')
                if 'short_titles' in changes:
                    require(isinstance(changes['short_titles'],dict) and set(changes['short_titles'])<={'ru','en'} and all(isinstance(v,str) and len(v)<=300 for v in changes['short_titles'].values()),'invalid_text')
                data.update(changes)
                c.execute('UPDATE smart_rules SET data=? WHERE id=?',(dump(data),rule_id))
        return {'ok':True}

    def clear_rules(self,actor):
        with self.s.db.transaction() as c:
            cal=self.s.calendar(c,actor)
            ids=[r['id'] for r in c.execute('SELECT * FROM smart_rules WHERE calendar_id=?',(cal['id'],)) if load(r['data']).get('author')==actor]
            for rid in ids:c.execute('DELETE FROM smart_rules WHERE id=?',(rid,))
        # No event mutations or reprocessing: only future decisions lose these hints.
        return {'deleted':len(ids)}

    def _store(self,c,row,occurrence,data,patch,background=False):
        # Derived text is not a user edit. It must not invalidate an open form.
        # Manual mutations still increment revision and fence concurrent editors.
        revision_step = 0 if background else 1
        if occurrence:
            patch={**patch,'smart':data['smart'],'translations':data.get('translations',{}),'category_id':data.get('category_id')}
            c.execute('INSERT INTO overrides VALUES(?,?,?) ON CONFLICT(event_id,occurrence) DO UPDATE SET data=excluded.data',(row['id'],occurrence,dump(patch)))
            c.execute('UPDATE events SET revision=revision+? WHERE id=?',(revision_step,row['id']))
        else:
            c.execute('UPDATE events SET data=?,revision=revision+? WHERE id=?',(dump(data),revision_step,row['id']))
        for notice in c.execute("SELECT * FROM outbox WHERE event_id=? AND status='pending'",(row['id'],)).fetchall():
            payload=load(notice['payload']);notice_data=payload.get('data',{})
            if (notice_data.get('occurrence') or '')==occurrence:
                notice_data['translations']=data.get('translations',{})
                payload['data']=notice_data
                c.execute('UPDATE outbox SET payload=? WHERE id=?',(dump(payload),notice['id']))

    def _apply_sections(self, data, sections, payload, settings, rules, options):
        meta = metadata(data)
        replace = options.get('replace_fields', [])
        missing = missing_outputs(data, settings) if options.get('fill_missing') else None
        translations = deepcopy(data.get('translations', {}))
        for lang, values in sections.get('translations', {}).items():
            for field, value in values.items():
                key = f'{lang}.{field}'
                if missing is not None and key not in missing:
                    continue
                if not meta['fields'][key]['manual'] or key in replace:
                    translations.setdefault(lang, {'title': '', 'description': ''})[field] = value
                    meta['fields'][key] = {'manual': False, 'stale': False}
        for lang, translation in translations.items():
            fields = [meta['fields'][f'{lang}.{key}'] for key in ('title', 'description')]
            translation['manual'] = any(field['manual'] for field in fields)
            translation['stale'] = any(field.get('stale') for field in fields)
        data['translations'] = translations

        for lang, title in sections.get('short_titles', {}).items():
            key = f'{lang}.short_title'
            if (missing is None or key in missing) and (not meta['fields'].get(key, {}).get('manual') or key in replace):
                remembered = {r['short_titles'][lang] for r in rules if r.get('short_titles', {}).get(lang)}
                meta['short_titles'][lang] = next(iter(remembered)) if len(remembered) == 1 else '' if remembered else title or ''
                meta['fields'][key] = {'manual': False, 'stale': False}

        if 'category' in sections and not meta['category'].get('manual') and (missing is None or 'category' in missing):
            cat, confidence, ambiguous, evidence = sections['category']
            choices = {r['category_id'] for r in rules if 'category_id' in r}
            candidates = payload['categories']
            if len(choices) > 1:
                cat, ambiguous = None, True
            elif len(choices) == 1:
                choice = next(iter(choices))
                if choice is None or choice in {v['id'] for v in candidates}:
                    cat, confidence, ambiguous = choice, 1, False
            meta['category'] = {'manual': False, 'origin': 'ai', 'suggestion': cat, 'confidence': confidence,
                                'ambiguous': ambiguous, 'context_hash': digest(dump(candidates))}
            original = [f" {normalized_title(payload[key])} " for key in ('title', 'description')]
            names = [v['id'] for v in candidates if any(
                len(term := normalized_title(name)) >= 4 and any(f' {term} ' in text for text in original)
                for name in (v['name'], *v['translations'].values()))]
            quote = normalized_title(evidence)
            grounded = (len(choices) == 1 or names == [cat]
                        or not names and len(quote) >= 4 and any(f' {quote} ' in text for text in original))
            if cat and settings['auto'] and confidence >= .95 and not ambiguous and grounded:
                data['category_id'] = cat
                meta['category']['origin'] = 'ai_auto'
        if 'languages' in sections:
            meta['languages'] = sections['languages']
        data['smart'] = meta

    def _finish(self, c, job, errors, fingerprint):
        for stage, code in errors.items():
            log.warning('Smart Events stage=%s code=%s', stage, code)
        code = next(iter(errors.values()), None)
        now = utcnow()
        retry = bool(TRANSIENT_ERRORS.intersection(errors.values())) and job['attempts'] + 1 < 3
        delay = 30 * 2 ** job['attempts'] + random.randint(0, 10)
        if 'smart_auth_error' in errors.values():
            delay = 300
            c.execute("""INSERT INTO runtime VALUES('smart_auth_retry',?)
                ON CONFLICT(key) DO UPDATE SET value=excluded.value""",
                      (dump({'until': stamp(now + timedelta(seconds=delay)),
                             'config': digest(self.config.openai_api_key + self.config.openai_model)}),))
        c.execute("""INSERT INTO runtime VALUES('smart_last_result',?)
            ON CONFLICT(key) DO UPDATE SET value=excluded.value""",
                  (dump({'state': code or 'ready', 'checked_at': stamp(now)}),))
        c.execute("""UPDATE smart_jobs SET state=?,error=?,lease_until=NULL,next_at=?,input_hash=?
            WHERE event_id=? AND occurrence=? AND generation=?""",
                  ('retry_wait' if retry else 'failed' if errors else 'ready', code,
                   stamp(now + timedelta(seconds=delay)) if errors else stamp(now), fingerprint,
                   job['event_id'], job['occurrence'], job['generation']))

    def process(self):
        if not self.config.openai_api_key:
            return
        with self.s.db.transaction() as c:
            pause = c.execute("SELECT value FROM runtime WHERE key='smart_auth_retry'").fetchone()
            if pause:
                pause = load(pause['value'])
                if pause['until'] > stamp() and pause['config'] == digest(self.config.openai_api_key + self.config.openai_model):
                    return
            c.execute("UPDATE smart_jobs SET state='pending',next_at=? WHERE state='budget_paused'",(stamp(),))
            c.execute("DELETE FROM smart_cache WHERE expires_at<?",(stamp(),))
            c.execute("UPDATE smart_jobs SET state=CASE WHEN attempts>=3 THEN 'failed' ELSE 'retry_wait' END,lease_until=NULL WHERE state='running' AND lease_until<=?",(stamp(),))
            job = c.execute("""SELECT j.* FROM smart_jobs j JOIN calendars ca ON ca.id=j.calendar_id
                WHERE ca.state='active' AND j.state IN ('pending','retry_wait') AND j.next_at<=? ORDER BY j.next_at LIMIT 1""",(stamp(),)).fetchone()
            if not job:
                return
            job = dict(job)
            scope = job['event_id'], job['occurrence']
            options = load(job['payload'])
            scoped = _scope(c, *scope)
            if not scoped or not (settings := _allowed(c, self.config, scoped[0], scoped[1])) or not any(settings[k] for k in OPERATIONS):
                c.execute("UPDATE smart_jobs SET state='cancelled' WHERE event_id=? AND occurrence=?", scope)
                return
            row, data, _ = scoped
            try:
                payload, fingerprint, cache_hash, _ = _payload(c, row, data, settings)
            except Problem as exc:
                self._finish(c, job, {'payload': exc.code}, job['input_hash'])
                return
            if fingerprint != job['input_hash']:
                enqueue(c, self.config, row['id'], only_occurrence=job['occurrence'],
                        replace_fields=options.get('replace_fields'), fill_missing=options.get('fill_missing', False))
                return
            enabled = settings
            if options.get('fill_missing'):
                missing = missing_outputs(data, settings)
                enabled = {**settings, 'translate': any(not key.endswith('.short_title') and key != 'category' for key in missing),
                           'titles': any(key.endswith('.short_title') for key in missing), 'categorize': 'category' in missing}
                if not any(enabled[k] for k in OPERATIONS):
                    self._finish(c, job, {}, fingerprint)
                    return
                if not enabled['categorize']:
                    payload = {**payload, 'categories': [], 'confirmed_rules': [], 'related_examples': []}
            cached = None
            if not (options.get('force') or options.get('fill_missing')):
                cached = c.execute('SELECT result FROM smart_cache WHERE calendar_id=? AND hash=? AND model=? AND expires_at>?',
                                   (row['calendar_id'], cache_hash, self.config.openai_model, stamp())).fetchone()
            reservation = None
            if not cached:
                rate_in, rate_out = PRICES[self.config.openai_model]
                reserved = (1 + enabled['titles']) * ((len(dump(payload).encode()) + len(INSTRUCTIONS.encode()) + 6000)
                    * rate_in * 1.25 + self.config.openai_max_output_tokens * rate_out) / 1000000
                reservation = uid()
                c.execute('INSERT INTO smart_usage(id,month,reserved,model,state,calendar_id) VALUES(?,?,?,?,?,?)',
                          (reservation, stamp()[:7], reserved, self.config.openai_model, 'reserved', row['calendar_id']))
            c.execute("UPDATE smart_jobs SET state='running',attempts=attempts+1,lease_until=? WHERE event_id=? AND occurrence=?",
                      (stamp(utcnow()+timedelta(minutes=2)), *scope))
        errors = {}
        try:
            if cached:
                result, usage = load(cached['result']), {}
            elif self.transport:
                result, usage = self.transport.process(payload)
            else:
                result, usage, errors = self.client.process_event(payload, enabled)
            sections = event_sections(result, payload, enabled, errors)
            with self.s.db.transaction() as c:
                if reservation:
                    c.execute("UPDATE smart_usage SET state='completed',usage=? WHERE id=?",
                              (dump({k:v for k,v in usage.items() if k in ('input_tokens','output_tokens','total_tokens') and type(v) is int}), reservation))
                fresh = c.execute('SELECT * FROM smart_jobs WHERE event_id=? AND occurrence=?', scope).fetchone()
                scoped = _scope(c, *scope)
                if not fresh or fresh['generation'] != job['generation'] or fresh['state'] != 'running' or not scoped:
                    return
                row, data, patch = scoped
                settings = _allowed(c, self.config, row, data)
                if not settings or not any(settings[k] for k in OPERATIONS):
                    c.execute("UPDATE smart_jobs SET state='cancelled' WHERE event_id=? AND occurrence=?", scope)
                    return
                _, new_hash, _, rules = _payload(c, row, data, settings)
                if new_hash != job['input_hash']:
                    enqueue(c, self.config, row['id'], only_occurrence=job['occurrence'],
                            replace_fields=options.get('replace_fields'), fill_missing=options.get('fill_missing', False))
                    return
                self._apply_sections(data, sections, payload, settings, rules, options)
                if not errors:
                    data['smart']['input_hash'] = cache_hash
                    if not options.get('fill_missing'):
                        c.execute("""INSERT INTO smart_cache VALUES(?,?,?,?,?) ON CONFLICT(calendar_id,hash,model)
                            DO UPDATE SET result=excluded.result,expires_at=excluded.expires_at""",
                                  (row['calendar_id'], cache_hash, self.config.openai_model,
                                   dump(result), stamp(utcnow()+timedelta(days=30))))
                self.s.validate_event(c, dict(c.execute('SELECT * FROM calendars WHERE id=?',(row['calendar_id'],)).fetchone()), data)
                self._store(c, row, job['occurrence'], data, patch, background=True)
                _, final_hash, _, _ = _payload(c, row, data, settings)
                self._finish(c, job, errors, final_hash)
        except (Problem, ValueError, KeyError, TypeError) as exc:
            code = exc.code if isinstance(exc, Problem) else 'smart_invalid_response'
            with self.s.db.transaction() as c:
                if reservation:
                    c.execute("UPDATE smart_usage SET state='uncertain' WHERE id=?", (reservation,))
                running = c.execute("""SELECT 1 FROM smart_jobs WHERE event_id=? AND occurrence=?
                    AND generation=? AND state='running'""", (*scope, job['generation'])).fetchone()
                if running:
                    self._finish(c, job, {getattr(exc, 'stage', 'response'): code}, job['input_hash'])
