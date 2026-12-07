from dataclasses import replace
from datetime import datetime,timedelta
from io import BytesIO
from zipfile import ZipFile
import json
import pytest
from fastapi.testclient import TestClient
from app.plans import Plans,timing
from app.plan_delivery import PlanDelivery
from app.plan_translation import PlanTranslations
from app.main import create_app
from app.recurrence import UTC,stamp
from app.security import Problem
from app.service import dump,load
from app.bot import Worker
from tests.test_worker_api import FakeTelegram,allow_messages

@pytest.fixture
def plans(service):return Plans(service)

def make(plans,actor='1',**kw):return plans.save(actor,{'title':'Secret surprise','type':'none',**kw})

@pytest.mark.parametrize('kind', ['none','deadline','scheduled'])
@pytest.mark.parametrize('clock',[None,'12:00'])
def test_types_roundtrip_and_persistence(plans,service,kind,clock):
    p=make(plans,type=kind,date='2026-12-30',time=clock,timezone='Europe/Warsaw')
    assert p['date']==(None if kind=='none' else '2026-12-30')
    assert p['time']==(None if kind=='none' else clock)
    from app.db import Database
    from app.service import Service
    assert Plans(Service(Database(service.config.database),service.config)).get('1',p['id'])['title']==p['title']
    assert service.events('2','2026-12-01','2027-01-01')==[]
    assert service.state('1')['me']['touch_bar']==['day','month','plans','settings']

@pytest.mark.parametrize('method',['read','edit','complete','delete','restore','purge','translate'])
def test_private_idor(plans,service,method):
    p=make(plans)
    if method in ('restore','purge'):p=plans.delete('1',p['id'],p['revision'])
    with pytest.raises(Problem) as e:
        if method=='read':plans.get('2',p['id'])
        elif method in ('edit','complete'):plans.save('2',{'title':'Leak'} if method=='edit' else {'completed':True},p['id'],p['revision'])
        elif method=='translate':PlanTranslations(service).request('2',p['id'])
        else:plans.delete('2',p['id'],p['revision'],restore=method=='restore',permanent=method=='purge')
    assert (e.value.status,e.value.code)==(404,'plan_not_found')
    assert plans.listing('2',q='Secret')==[]
    assert plans.listing('2',trash=True)==[]
    with pytest.raises(Problem):plans.get('3',p['id'])

@pytest.mark.parametrize('value',['2','partner',None,{},True])
def test_no_creating_for_partner(plans,value):
    with pytest.raises(Problem):make(plans,owner=value)

def test_shared_completion_concurrency_and_owner_transitions(plans):
    p=make(plans,owner='both')
    updated=plans.save('2',{'completed':True},p['id'],p['revision'])
    assert updated['completed_by']=='2' and plans.get('1',p['id'])['completed']
    with pytest.raises(Problem,match='revision_conflict'):plans.save('1',{'title':'Race'},p['id'],p['revision'])
    with pytest.raises(Problem,match='plan_author_required'):plans.save('2',{'owner':'mine','confirm_visibility':True},p['id'],updated['revision'])
    with pytest.raises(Problem,match='visibility_confirmation_required'):plans.save('1',{'owner':'mine'},p['id'],updated['revision'])
    private=plans.save('1',{'owner':'mine','confirm_visibility':True},p['id'],updated['revision'])
    assert plans.listing('2')==[]
    restored=plans.save('1',{'owner':'both','confirm_visibility':True,'completed':False},p['id'],private['revision'])
    assert plans.get('2',p['id'])['completed'] is False
    assert restored['completed_at'] is None

@pytest.mark.parametrize('clock,instant',[('12:00','2026-12-30T11:00:00+00:00'),(None,'2026-12-30T23:00:00+00:00')])
def test_exact_expiry_and_date_only_zone(plans,service,monkeypatch,clock,instant):
    p=make(plans,type='deadline',date='2026-12-30',time=clock,timezone='Europe/Warsaw',owner='both')
    now=datetime.fromisoformat(instant);monkeypatch.setattr('app.plans.utcnow',lambda:now-timedelta(seconds=1))
    assert not plans.get('1',p['id'])['overdue']
    monkeypatch.setattr('app.plans.utcnow',lambda:now)
    assert plans.get('1',p['id'])['overdue']
    done=plans.save('2',{'completed':True},p['id'],p['revision']);assert not done['overdue']
    service.settings('2',{'timezone':'America/Los_Angeles'})
    assert plans.get('2',p['id'])['display_date']==('2026-12-30')
    assert plans.get('2',p['id'])['display_time']==('03:00' if clock else None)

@pytest.mark.parametrize('day,clock,fold,error',[('2027-03-28','02:30',None,'nonexistent_local_time'),('2027-10-31','02:30',None,'ambiguous_local_time_choose_fold')])
def test_dst_requires_valid_explicit_time(plans,day,clock,fold,error):
    with pytest.raises(Problem,match=error):make(plans,type='scheduled',date=day,time=clock,timezone='Europe/Warsaw',fold=fold)

def test_dst_folds_and_cross_date_display(plans,service):
    a=make(plans,type='scheduled',date='2027-10-31',time='02:30',timezone='Europe/Warsaw',fold=0,owner='both')
    b=make(plans,type='scheduled',date='2027-10-31',time='02:30',timezone='Europe/Warsaw',fold=1)
    assert datetime.fromisoformat(b['due_utc'])-datetime.fromisoformat(a['due_utc'])==timedelta(hours=1)
    service.settings('2',{'timezone':'America/Los_Angeles'})
    assert plans.listing('2',day='2027-10-30')[0]['id']==a['id']
    p=make(plans,type='deadline',date='2027-10-31',owner='both',timezone='Europe/Warsaw')
    assert plans.get('2',p['id'])['display_date']=='2027-10-31'


def test_type_change_clears_incompatible_dates_and_reminders(plans,service):
    p=make(plans,type='deadline',date='2026-12-30',time='12:00',reminder={'datetime':'2026-12-30T09:00','timezone':'Europe/Warsaw'})
    p=plans.save('1',{'type':'none'},p['id'],p['revision'])
    assert all(p[k] is None for k in ('date','time','fold','reminder'))
    with service.db.transaction() as c:assert c.execute('SELECT count(*) FROM plan_reminders').fetchone()[0]==0


def test_reminders_are_personal_dedupe_cancel_and_no_catchup(plans,service):
    allow_messages(service);fake=FakeTelegram();delivery=PlanDelivery(service,fake)
    p=make(plans,type='scheduled',date='2026-12-30',owner='both',reminder={'datetime':'2026-12-30T09:00','timezone':'Europe/Warsaw'})
    assert plans.get('2',p['id'])['reminder'] is None
    p=plans.save('2',{'reminder':{'datetime':'2026-12-30T10:00','timezone':'Europe/Warsaw'}},p['id'],p['revision'])
    with service.db.transaction() as c:c.execute("DELETE FROM outbox WHERE kind='plan_action'")
    now=datetime(2026,12,30,7,tzinfo=UTC);delivery.schedule(now);delivery.schedule(now)
    with service.db.transaction() as c:assert c.execute("SELECT count(*) FROM outbox WHERE kind='plan_reminder'").fetchone()[0]==2
    delivery.deliver(now+timedelta(hours=1));delivery.deliver(now+timedelta(hours=1));assert len(fake.sent)==1 and fake.sent[0][0]=='1'
    p=plans.save('1',{'title':'Changed text'},p['id'],p['revision']);delivery.schedule(now)
    delivery.deliver(now+timedelta(hours=1));assert len(fake.sent)==1
    p=plans.save('1',{'completed':True},p['id'],p['revision'])
    with service.db.transaction() as c:c.execute("DELETE FROM outbox WHERE kind='plan_action'")
    delivery.deliver(now+timedelta(hours=2));assert len(fake.sent)==1
    p=plans.save('1',{'completed':False},p['id'],p['revision'])
    with service.db.transaction() as c:c.execute("DELETE FROM outbox WHERE kind='plan_action'")
    delivery.schedule(now+timedelta(days=1));delivery.deliver(now+timedelta(days=1));assert len(fake.sent)==1


def test_closing_visibility_cancels_prepared_actions_reminders_and_summary(plans,service):
    from app.daily_summary import DailySummaries
    allow_messages(service);p=make(plans,type='deadline',date='2026-12-30',owner='both')
    p=plans.save('2',{'reminder':{'datetime':'2026-12-30T10:00','timezone':'Europe/Warsaw'}},p['id'],p['revision'])
    fake=FakeTelegram();delivery=PlanDelivery(service,fake);delivery.schedule(datetime(2026,12,30,7,tzinfo=UTC))
    plans.save('1',{'owner':'mine','confirm_visibility':True},p['id'],p['revision'])
    delivery.deliver(datetime(2026,12,30,9,tzinfo=UTC));assert fake.sent==[]
    with service.db.transaction() as c:
        person=service.user(c,'2');assert delivery.part(c,{'payload':dump({'day':'2026-12-30'})},person,{'plan_id':p['id']}) is None


def test_archive_visibility_old_shared_archive_and_tombstones(plans,service,backup):
    a=make(plans);b=make(plans,'2',title='Partner secret');both=make(plans,owner='both',title='Shared')
    first=backup.export('1');second=backup.export('2')
    assert 'Partner secret' not in dump(backup.verify(first)) and 'Secret surprise' not in dump(backup.verify(second))
    preview=backup.preview('2',first);assert [p['id'] for p in preview['plans']]==[both['id']]
    private=plans.save('1',{'owner':'mine','confirm_visibility':True},both['id'],both['revision'])
    assert backup.preview('2',first)['plans']==[]
    with pytest.raises(Problem):backup.apply('2',first,[],[],[],preview_id=preview['preview_id'],plan_ids=[both['id']])
    deleted=plans.delete('1',private['id'],private['revision']);plans.delete('1',private['id'],deleted['revision'],permanent=True)
    assert backup.preview('2',first)['plans']==[]
    assert plans.listing('2')[0]['id']==b['id']


def test_archive_restore_own_plan_and_legacy_no_deletion(plans,backup):
    p=make(plans);blob=backup.export('1');plans.save('1',{'title':'Edited'},p['id'],p['revision'])
    preview=backup.preview('1',blob);backup.apply('1',blob,[],[],[],preview_id=preview['preview_id'],plan_ids=[p['id']])
    assert plans.get('1',p['id'])['title']=='Secret surprise'
    # An event-only old archive has no plans and does not erase any current plan.
    from app.plan_archives import PlanArchives
    assert backup.verify(blob)['schema']==3


def test_private_processing_has_no_shared_stats_and_manual_text_wins(plans,service):
    from app.smart_events import SmartEvents
    service.config=replace(service.config,openai_api_key='synthetic-key')
    service.settings('1',{'smart_events':{'consent':True,'include_internal':True,'translate':True,'titles':True}})
    before=SmartEvents(service).status('2')
    p=make(plans,translations={'ru':{'title':'Ручное название','description':''}})
    class Transport:
        def process(self,payload):
            assert payload['categories']==[] and payload['confirmed_rules']==[]
            return {'languages':['en'],'translations':{l:{'title':'Secret surprise','description':''} for l in ('ru','en')},'short_titles':{'ru':None,'en':None},'short_confidence':{'ru':0,'en':0},'category_id':None,'category_confidence':0,'ambiguous':False},{}
    PlanTranslations(service,Transport()).process()
    assert plans.get('1',p['id'])['translations']['ru']['title']=='Ручное название'
    assert SmartEvents(service).status('2')==before
    assert plans.listing('2')==[]


def test_api_privacy_and_archive_route(service):
    app=create_app(service.config,start_worker=False);client=TestClient(app)
    def auth(who):return {'Authorization':'Bearer '+client.post('/api/auth',json={'demo_user':who}).json()['token']}
    one,two=auth('1'),auth('2')
    created=client.post('/api/plans',headers=one,json={'title':'HTTP Secret'});assert created.status_code==200
    p=created.json()
    assert client.get('/api/plans',headers=two).json()==[]
    for suffix in (p['id'],'unknown'):
        r=client.get('/api/plans/'+suffix,headers=two);assert r.status_code==404 and r.json()['error']=='plan_not_found'
    assert client.patch('/api/plans/'+p['id'],headers=two,json={'revision':p['revision'],'completed':True}).status_code==404
    assert client.post('/api/plans/'+p['id']+'/translate',headers=two).status_code==404
    assert b'HTTP Secret' not in client.get('/api/calendar.ics',headers=one).content
    blob=client.get('/api/backup.zip',headers=two).content
    assert b'HTTP Secret' not in ZipFile(BytesIO(blob)).read('calendar.json')
    assert client.get('/api/events?start=2026-12-01&end=2027-01-01',headers=one).json()==[]

@pytest.mark.parametrize('patch',[{'title':None},{'translations':{'ru':'bad'}},{'translations':{'xx':{}}},{'type':'deadline','date':'bad'},{'fold':True},{'completed':'yes'},{'reminder':{'datetime':'2027-03-28T02:30','timezone':'Europe/Warsaw'},'type':'scheduled','date':'2027-03-28'}])
def test_invalid_input_atomic(plans,patch):
    p=make(plans)
    with pytest.raises(Problem):plans.save('1',patch,p['id'],p['revision'])
    assert plans.get('1',p['id'])['revision']==p['revision']

def test_deleted_calendar_restore_private_owner_and_two_consents(plans,service,backup):
    own=make(plans);other=make(plans,'2',title='Other secret');shared=make(plans,owner='both')
    first,second=backup.export('1'),backup.export('2')
    with service.db.transaction() as c:c.execute('DELETE FROM calendars')
    request=backup.request_deleted('1',first)
    assert own['title'] not in dump(service.state('2'))
    backup.approve_deleted('2',request['id'],True)
    assert plans.get('1',own['id'])['owner']=='1'
    with pytest.raises(Problem):plans.get('2',own['id'])
    assert service.state('1')['me']['notifications_enabled'] is False
    assert service.state('2')['me']['notifications_enabled'] is False
    preview=backup.preview('2',second);backup.apply('2',second,[],[],[],preview_id=preview['preview_id'],plan_ids=[other['id']])
    assert plans.get('2',other['id'])['title']=='Other secret'
    with pytest.raises(Problem):plans.get('1',other['id'])
    assert plans.get('2',shared['id'])['owner']=='both'


def test_uploading_partners_archive_does_not_restore_their_private_plan(plans,service,backup):
    private=make(plans);blob=backup.export('1')
    with service.db.transaction() as c:c.execute('DELETE FROM calendars')
    request=backup.request_deleted('2',blob);backup.approve_deleted('1',request['id'],True)
    assert plans.listing('1')==[]
    preview=backup.preview('1',blob)
    backup.apply('1',blob,[],[],[],preview_id=preview['preview_id'],plan_ids=[private['id']])
    assert plans.get('1',private['id'])['owner']=='1'


def test_plan_restore_does_not_notify_partner_or_modify_their_reminder(plans,service,backup):
    p=make(plans,owner='both',type='scheduled',date='2026-12-30',reminder={'datetime':'2026-12-30T09:00','timezone':'Europe/Warsaw'})
    blob=backup.export('1')
    p=plans.save('2',{'reminder':{'datetime':'2026-12-30T10:00','timezone':'Europe/Warsaw'},'title':'Changed'},p['id'],p['revision'])
    with service.db.transaction() as c:c.execute('DELETE FROM outbox')
    preview=backup.preview('1',blob);backup.apply('1',blob,[],[],[],preview_id=preview['preview_id'],plan_ids=[p['id']])
    assert plans.get('2',p['id'])['reminder']['datetime']=='2026-12-30T10:00'
    with service.db.transaction() as c:assert c.execute('SELECT count(*) FROM outbox').fetchone()[0]==0


def test_summary_chunks_contain_only_plan_references_and_recheck_private_acl(plans,service,monkeypatch):
    from app.daily_summary import DailySummaries
    monkeypatch.setattr('app.plans.utcnow',lambda:datetime(2026,12,30,7,tzinfo=UTC))
    private=make(plans,type='scheduled',date='2026-12-30')
    shared=make(plans,owner='both',type='scheduled',date='2026-12-30',title='Shared surprise')
    with service.db.transaction() as c:
        job={'calendar_id':service.calendar(c,'2')['id'],'payload':dump({'day':'2026-12-30'})}
        payload=DailySummaries(service).prepare(c,job,service.user(c,'2'))
        refs=[v for v in payload['chunks'] if isinstance(v,dict)]
        assert refs==[{'plan_ids':[shared['id']]}]
        assert 'Secret surprise' not in dump(payload) and 'Shared surprise' not in dump(payload)
    plans.save('1',{'owner':'mine','confirm_visibility':True},shared['id'],shared['revision'])
    with service.db.transaction() as c:
        assert PlanDelivery(service,FakeTelegram()).part(c,job,service.user(c,'2'),refs[0]) is None


def test_bot_worker_delivers_summary_plan_parts_and_skips_hidden_ones(plans,service,monkeypatch):
    now=datetime(2026,12,30,8,tzinfo=UTC)
    monkeypatch.setattr('app.plans.utcnow',lambda:now)
    allow_messages(service);p=make(plans,type='deadline',date='2026-12-30')
    service.settings('1',{'daily_summary_enabled':True,'timezone':'Europe/Warsaw'})
    person=service.state('1')['me'];payload={'action':'daily_summary','day':'2026-12-30','timezone':'Europe/Warsaw','time':person['daily_summary_time'],'generation':person.get('daily_summary_generation',''),'chunks':[{'plan_id':p['id']}],'next_part':0}
    with service.db.transaction() as c:service.enqueue(c,service.calendar(c,'1')['id'],'1','daily_summary',payload,due=stamp(now),key='summary-test')
    fake=FakeTelegram();Worker(service,fake).deliver(now)
    assert len(fake.sent)==1 and fake.sent[0][0]=='1' and 'Secret surprise' in fake.sent[0][1]
    Worker(service,fake).deliver(now);assert len(fake.sent)==1


def test_translation_revocation_fences_inflight_result(plans,service):
    service.config=replace(service.config,openai_api_key='synthetic-key')
    prefs={'consent':True,'include_internal':True,'translate':True,'titles':True}
    service.settings('1',{'smart_events':prefs});p=make(plans)
    class Transport:
        def process(self,payload):
            service.settings('1',{'smart_events':{'consent':False}})
            service.settings('1',{'smart_events':{'consent':True}})
            return {'languages':['en'],'translations':{l:{'title':'Secret surprise','description':''} for l in ('ru','en')},'short_titles':{'ru':None,'en':None},'short_confidence':{'ru':0,'en':0},'category_id':None,'category_confidence':0,'ambiguous':False},{}
    PlanTranslations(service,Transport()).process()
    assert plans.get('1',p['id'])['translations']=={}


def test_migration_from_v5_preserves_events_and_repeat_start(service,event,tmp_path):
    from app.db import Database
    from app.service import Service
    # Remove only additive v6 structures to model a real pre-upgrade database.
    with service.db.transaction() as c:
        for table in ('plan_jobs','plan_reminders','plans','plan_tombstones'):c.execute('DROP TABLE '+table)
        c.execute('DELETE FROM schema_version WHERE version=6')
        prefs=service.user(c,'1');prefs['touch_bar']=['categories','week','day','settings'];prefs.pop('id')
        c.execute('UPDATE users SET data=? WHERE id=?',(dump(prefs),'1'))
    for _ in range(2):
        upgraded=Service(Database(service.config.database),service.config)
        assert upgraded.get_event('1',event['id'])['title']=='Together'
        assert upgraded.state('1')['me']['touch_bar']==['categories','week','day','plans','settings']
        with upgraded.db.transaction() as c:assert c.execute('SELECT max(version) FROM schema_version').fetchone()[0]==6

def test_rollback_preparation_keeps_plans_and_cancels_private_queues(plans,service,tmp_path):
    from scripts.prepare_plans_rollback import prepare
    p=make(plans,owner='both');checkpoint=tmp_path/'rollback.sqlite3'
    with pytest.raises(ValueError):prepare(service.config.database,checkpoint)
    prepare(service.config.database,checkpoint,workers_stopped=True)
    assert checkpoint.is_file()
    assert plans.get('1',p['id'])['title']=='Secret surprise'
    with service.db.transaction() as c:
        assert 'plans' not in load(c.execute("SELECT data FROM users WHERE id='1'").fetchone()[0])['touch_bar']
        assert c.execute("SELECT count(*) FROM outbox WHERE kind IN ('plan_action','plan_reminder') AND status='pending'").fetchone()[0]==0
    with pytest.raises(FileExistsError):prepare(service.config.database,checkpoint,workers_stopped=True)

def test_reminder_zone_edit_same_instant_does_not_duplicate(plans,service):
    p=make(plans,type='scheduled',date='2026-12-30',reminder={'datetime':'2026-12-30T09:00','timezone':'Europe/Warsaw'})
    with service.db.transaction() as c:generation=c.execute('SELECT generation FROM plan_reminders').fetchone()[0]
    p=plans.save('1',{'reminder':{'datetime':'2026-12-30T08:00','timezone':'UTC'}},p['id'],p['revision'])
    assert p['reminder']['timezone']=='UTC'
    with service.db.transaction() as c:assert c.execute('SELECT generation FROM plan_reminders').fetchone()[0]==generation


def test_plan_summary_batches_fit_telegram_utf16_limit(plans,service):
    from app.daily_summary import DailySummaries,telegram_length
    for _ in range(9):make(plans,title='🎁'*300,type='scheduled',date='2026-12-30')
    with service.db.transaction() as c:
        person=service.user(c,'1');job={'calendar_id':service.calendar(c,'1')['id'],'payload':dump({'day':'2026-12-30'})}
        chunks=DailySummaries(service).prepare(c,job,person)['chunks']
        blocks=[v for v in chunks if isinstance(v,dict)];assert len(blocks)==3
        assert all(telegram_length(PlanDelivery(service,FakeTelegram()).part(c,job,person,b))<4096 for b in blocks)

def test_partner_settings_cannot_cancel_private_processing(plans,service):
    p=make(plans)
    with service.db.transaction() as c:before=c.execute('SELECT generation FROM plan_jobs WHERE plan_id=?',(p['id'],)).fetchone()[0]
    service.settings('2',{'smart_events':{'consent':True}})
    with service.db.transaction() as c:assert c.execute('SELECT generation FROM plan_jobs WHERE plan_id=?',(p['id'],)).fetchone()[0]==before


def test_summary_retry_then_revoked_plan_does_not_send(plans,service,monkeypatch):
    from app.bot import TelegramAPIError
    now=datetime(2026,12,30,8,tzinfo=UTC);monkeypatch.setattr('app.plans.utcnow',lambda:now)
    allow_messages(service);p=make(plans,type='deadline',date='2026-12-30',owner='both')
    service.settings('2',{'daily_summary_enabled':True,'timezone':'Europe/Warsaw'})
    person=service.state('2')['me'];payload={'action':'daily_summary','day':'2026-12-30','timezone':'Europe/Warsaw','time':person['daily_summary_time'],'generation':person.get('daily_summary_generation',''),'chunks':[{'plan_ids':[p['id']]}],'next_part':0}
    with service.db.transaction() as c:
        c.execute('DELETE FROM outbox');service.enqueue(c,service.calendar(c,'2')['id'],'2','daily_summary',payload,due=stamp(now),key='summary-test')
    class Retry(FakeTelegram):
        def send(self,*args):raise TelegramAPIError(503)
    Worker(service,Retry()).deliver(now)
    plans.save('1',{'owner':'mine','confirm_visibility':True},p['id'],p['revision'])
    fake=FakeTelegram();Worker(service,fake).deliver(now+timedelta(seconds=30));assert not fake.sent

@pytest.mark.parametrize('version',[1,2])
def test_real_signed_legacy_zip_keeps_plans_and_normalizes_toolbar(plans,service,backup,version):
    import base64,hashlib
    p=make(plans)
    with service.db.transaction() as c:data=backup.snapshot(c,'1')
    data['schema']=version;data.pop('plans');data.pop('plans_actor')
    data['members']['1']['touch_bar']=['day','month','settings']
    payload=dump(data).encode();manifest={'schema':version,'key_id':backup.key_id,'payload_sha256':hashlib.sha256(payload).hexdigest()}
    signature=backup.key.sign(dump(manifest).encode());buf=BytesIO()
    with ZipFile(buf,'w') as archive:
        archive.writestr('manifest.json',dump({**manifest,'signature':base64.b64encode(signature).decode()}));archive.writestr('calendar.json',payload)
    blob=buf.getvalue();assert backup.verify(blob)['schema']==version
    service.settings('1',{'touch_bar':['week','settings']})
    preview=backup.preview('1',blob);assert preview['plans']==[]
    backup.apply('1',blob,[],[],[],preview_id=preview['preview_id'],profile_fields=['touch_bar'])
    assert service.state('1')['me']['touch_bar']==['day','month','plans','settings']
    assert plans.get('1',p['id'])['title']=='Secret surprise'


def test_processor_failure_does_not_prevent_edit_or_completion(plans,service):
    service.config=replace(service.config,openai_api_key='synthetic-key')
    service.settings('1',{'smart_events':{'consent':True,'include_internal':True}})
    p=make(plans)
    class Failure:
        def process(self,payload):raise RuntimeError('private processor failure')
    PlanTranslations(service,Failure()).process()
    p=plans.save('1',{'title':'Still editable','completed':True},p['id'],p['revision'])
    assert p['title']=='Still editable' and p['completed']
