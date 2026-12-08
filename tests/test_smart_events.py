from copy import deepcopy
from dataclasses import replace
import json
import pytest
from app.smart_events import SmartEvents, enqueue, metadata
from app.service import load, dump
from app.security import Problem
from app.google_import import GoogleImports
from app.translation import Translations

class FakeAI:
    def __init__(self):self.calls=[];self.during=None;self.fail=None;self.category=None;self.confidence=0.99
    def process(self,payload):
        self.calls.append(deepcopy(payload))
        if self.during:action=self.during;self.during=None;action()
        if self.fail:raise Problem(503,self.fail)
        return {'languages':['pl','en'], 'translations':{l:{'title':l+': '+payload['title'],'description':l+': '+payload['description'] if payload['description'] else ''} for l in ('ru','en')},
                'short_titles':{'ru':'Уход за волосами','en':'Hair treatment'},'short_confidence':{'ru':self.confidence,'en':self.confidence},
                'category_id':self.category,'category_confidence':self.confidence,'ambiguous':False}, {'input_tokens':100,'output_tokens':100}

def configured(service):
    service.config=replace(service.config,openai_api_key='test-not-real',smart_auto_categories=True)
    for actor in ('1','2'):service.settings(actor,{'smart_events':{'consent':True,'include_internal':True}})
    fake=FakeAI();return SmartEvents(service,fake),fake

def create(service,**values):
    return service.save_event('1',{'title':'Corner Salon: Tonowanie','description':'','start':'2026-10-24T12:00','end':'2026-10-24T13:00',**values})

def force_due(service):
    with service.db.transaction() as c:c.execute("UPDATE smart_jobs SET next_at='2000-01-01T00:00:00+00:00'")

def test_no_call_without_key_or_both_internal_consents(service):
    smart,fake=configured(service)
    service.settings('2',{'smart_events':{'consent':False}})
    e=create(service);smart.process()
    assert fake.calls==[]
    with pytest.raises(Problem):smart.request('1',e['id'])

def test_full_pipeline_protects_original_and_schedule(service):
    smart,fake=configured(service);e=create(service);smart.process()
    data=service.get_event('1',e['id'])
    assert data['title']==e['title'] and data['description']==''
    assert data['translations']['en']['title'].startswith('en: Corner')
    assert data['smart']['short_titles']['ru']=='Уход за волосами'
    assert data['schedule_version']==e['schedule_version']
    assert '1' not in fake.calls[0].values() and 'owner_A'==fake.calls[0]['owner']
    before=len(fake.calls)
    service.save_event('1',{'start':'2026-10-24T14:00','end':'2026-10-24T15:00'},e['id'],data['revision'])
    smart.process();assert len(fake.calls)==before

def test_manual_field_survives_other_field_translation(service):
    smart,fake=configured(service)
    e=create(service,description='Polski opis',translations={'en':{'title':'My title','description':'','manual':True}})
    smart.process();data=service.get_event('1',e['id'])
    assert data['translations']['en']['title']=='My title'
    assert data['translations']['en']['description']=='en: Polski opis'

def test_concurrent_manual_edit_or_consent_revoke_wins(service):
    smart,fake=configured(service);e=create(service)
    fake.during=lambda:service.save_event('2',{'translations':{'en':{'title':'Concurrent'}}},e['id'],e['revision'])
    smart.process();smart.process()
    assert service.get_event('1',e['id'])['translations']['en']['title']=='Concurrent'
    smart.request('1',e['id'])
    fake.during=lambda:service.settings('1',{'smart_events':{'consent':False}})
    smart.process()
    assert service.get_event('1',e['id'])['translations']['en']['title']=='Concurrent'

def test_category_suggestion_accept_and_manual_null_lock(service):
    smart,fake=configured(service)
    category=service.save_category('1',{'name':'Other plans','color':'#9B77D1'})
    fake.category=category['id'];e=create(service);smart.process()
    data=service.get_event('1',e['id'])
    assert data['category_id'] is None and data['smart']['category']['suggestion']==category['id']
    smart.edit('2',e['id'],data['revision'],category_action='accept',expected_suggestion=category['id'],remember=True)
    data=service.get_event('1',e['id']);assert data['category_id']==category['id']
    data=service.save_event('1',{'category_id':None},e['id'],data['revision']);smart.process()
    assert service.get_event('1',e['id'])['category_id'] is None
    assert service.get_event('1',e['id'])['smart']['category']['manual']

def test_auto_category_requires_both_modes(service):
    smart,fake=configured(service)
    category=service.save_category('1',{'name':'Beauty','color':'#9B77D1'});fake.category=category['id']
    service.settings('1',{'smart_events':{'mode':'auto'}})
    e=create(service,title='Beauty appointment');smart.process();assert service.get_event('1',e['id'])['category_id'] is None
    service.settings('2',{'smart_events':{'mode':'auto'}})
    smart.request('1',e['id']);smart.process()
    assert service.get_event('1',e['id'])['category_id']==category['id']

def test_failures_bounded_and_spending_is_informational(service):
    smart,fake=configured(service);e=create(service);fake.fail='smart_unavailable'
    for _ in range(5):force_due(service);smart.process()
    assert len(fake.calls)==3
    with service.db.transaction() as c:assert c.execute('SELECT state FROM smart_jobs').fetchone()[0]=='failed'
    service.config=replace(service.config,smart_monthly_budget=0)
    smart=SmartEvents(service,fake);smart.request('1',e['id']);smart.process()
    assert len(fake.calls)==4
    with service.db.transaction() as c:assert c.execute('SELECT state FROM smart_jobs').fetchone()[0]=='retry_wait'

def test_unknown_category_and_manual_metadata_injection_rejected(service):
    smart,fake=configured(service);fake.category='foreign-id';e=create(service);smart.process()
    data=service.get_event('1',e['id'])
    assert data['translations']['en']['title'] and data['smart']['short_titles']['en']
    assert data['category_id'] is None
    assert data['smart_status']['error']=='smart_invalid_category'
    with pytest.raises(Problem):service.save_event('1',{'smart':{'category':{'manual':False}}},e['id'],data['revision'])
    with pytest.raises(Problem):smart.edit('3',e['id'],data['revision'],short_titles={'ru':'Injected'})

def test_low_short_confidence_and_explicit_short_replacement(service):
    smart,fake=configured(service);fake.confidence=0.1;e=create(service);smart.process()
    data=service.get_event('1',e['id']);assert data['smart']['short_titles']['ru']==''
    smart.edit('1',e['id'],data['revision'],short_titles={'ru':'Моё название'})
    smart.request('1',e['id']);smart.process()
    assert service.get_event('1',e['id'])['smart']['short_titles']['ru']=='Моё название'
    fake.confidence=1;smart.request('1',e['id'],replace_fields=['ru.short_title']);smart.process()
    assert service.get_event('1',e['id'])['smart']['short_titles']['ru']=='Уход за волосами'

def test_override_provider_text_change_invalidates_translation(service):
    service.config=replace(service.config,translation_url='https://fake.example')
    class Translator:
        def translate(self,texts,lang):return [lang+': '+t for t in texts]
    e=create(service,rrule='FREQ=DAILY;COUNT=3');key='2026-10-25T12:00'
    service.occurrence_change('1',e['id'],key,{'title':'Old'},e['revision'])
    tr=Translations(service,Translator());tr.process()
    helper=GoogleImports(service)
    with service.db.transaction() as c:
        row=c.execute('SELECT * FROM events WHERE id=?',(e['id'],)).fetchone()
        value=helper.local_snapshot(c,row);value['overrides'][key]['title']='New'
        helper.store_snapshot(c,{'user_id':'1','calendar_id':row['calendar_id']},row,value)
    tr.process();data=service.get_event('1',e['id'],occurrence=key)['selected_instance']
    assert data['translations']['en']['title']=='en: New'

def test_source_change_creates_new_job_old_generation_cannot_apply(service):
    smart,fake=configured(service);e=create(service)
    fake.during=lambda:service.save_event('1',{'title':'New source'},e['id'],e['revision'])
    smart.process()
    assert not service.get_event('1',e['id'])['translations']
    smart.process();assert service.get_event('1',e['id'])['translations']['en']['title']=='en: New source'

def test_trash_during_request_discards_result(service):
    smart,fake=configured(service);e=create(service)
    fake.during=lambda:service.delete_event('1',e['id'],e['revision'])
    smart.process()
    assert not service.get_event('1',e['id'],deleted=True)['translations']

def test_occurrence_short_titles_and_following_move_keep_identity(service):
    smart,fake=configured(service);e=create(service,rrule='FREQ=DAILY;COUNT=4');smart.process()
    data=service.get_event('1',e['id']);key='2026-10-26T12:00'
    smart.edit('1',e['id'],data['revision'],occurrence=key,short_titles={'ru':'Ручное повторение'})
    data=service.get_event('1',e['id'])
    moved=service.occurrence_change('1',e['id'],'2026-10-25T12:00',{'start':'2026-10-25T14:00','end':'2026-10-25T15:00'},data['revision'],scope='following')
    after=service.get_event('1',moved['id'],occurrence='2026-10-26T14:00')['selected_instance']
    assert after['smart']['short_titles']['ru']=='Ручное повторение'
    assert '2026-10-26T12:00' not in service.get_event('1',moved['id'])['overrides']

def test_same_revision_reprocess_is_fenced(service):
    smart,fake=configured(service);e=create(service)
    fake.during=lambda:smart.request('1',e['id'])
    smart.process()
    assert service.get_event('1',e['id'])['translations']=={}
    smart.process();assert service.get_event('1',e['id'])['translations']['en']['title'].startswith('en:')

def test_short_only_remember_rule_does_not_capture_category(service):
    smart,fake=configured(service);e=create(service)
    smart.edit('1',e['id'],e['revision'],short_titles={'ru':'Моя услуга'},remember=True)
    rule=smart.status('1')['rules'][0]
    assert 'category_id' not in rule
    other=create(service);smart.process();smart.process()
    assert service.get_event('1',other['id'])['smart']['short_titles']['ru']=='Моя услуга'

def test_archive_roundtrip_rules_and_no_api_consent(service,backup):
    smart,fake=configured(service);e=create(service);smart.process()
    data=service.get_event('1',e['id'])
    smart.edit('1',e['id'],data['revision'],short_titles={'ru':'Мой заголовок'},remember=True)
    blob=backup.export('1');archive=backup.verify(blob)
    assert archive['schema']==3 and archive['smart_rules']
    assert archive['members']['1']['smart_events']['consent'] is False
    data=service.get_event('1',e['id']);smart.edit('1',e['id'],data['revision'],short_titles={'ru':'Новое'})
    rule=smart.status('1')['rules'][0];smart.rule('1',rule['id'],enabled=False)
    preview=backup.preview('1',blob)
    data=service.get_event('1',e['id'])
    backup.apply('1',blob,[{'id':e['id'],'revision':data['revision'],'fields':['smart']}],[],[],preview_id=preview['preview_id'],smart_rule_ids=[rule['id']])
    assert service.get_event('1',e['id'])['smart']['short_titles']['ru']=='Мой заголовок'
    assert smart.status('1')['rules'][0]['enabled'] is True

def test_archive_refuses_unrestorable_expanded_payload(service,backup,monkeypatch):
    import app.backup as module
    e=create(service,description='a'*1000)
    monkeypatch.setattr(module,'MAX_EXPANDED',5000)
    with pytest.raises(Problem) as exc:backup.export('1')
    assert exc.value.code=='archive_too_large'

def test_google_original_html_stays_separate_from_plain_text(service):
    helper=GoogleImports(service)
    with service.db.transaction() as c:
        cal=service.calendar(c,'1')
        data=helper.new_data(c,'1',cal['id'],{'title':'Salon','description':'Plain'},original={'title':'Salon','description':'<p>Plain</p>'})
        assert data['description']=='Plain'
        assert data['smart']['source']['description']=='<p>Plain</p>'
        assert data['smart']['source']['provider']=='google'

def test_openai_transport_shape_store_false_and_refusal(service,monkeypatch):
    from app.ai_client import OpenAIClient
    import urllib.request
    captured={}
    class Response:
        def __enter__(self):return self
        def __exit__(self,*args):pass
        def read(self,*args):return json.dumps({'status':'completed','output':[{'type':'message','content':[{'type':'refusal','refusal':'No'}]}]}).encode()
    class Opener:
        def open(self,request,timeout):captured.update(body=json.loads(request.data),url=request.full_url,timeout=timeout);return Response()
    monkeypatch.setattr(urllib.request,'build_opener',lambda *a:Opener())
    with pytest.raises(Problem) as exc:OpenAIClient(replace(service.config,openai_api_key='synthetic')).process({'title':'Test'})
    assert exc.value.code=='smart_refused'
    assert captured['body']['store'] is False and 'tools' not in captured['body']
    assert captured['body']['text']['format']['strict'] is True
    assert captured['url']=='https://api.openai.com/v1/responses'

def test_api_smart_idor_and_server_owned_provenance(service):
    from app.main import create_app
    from fastapi.testclient import TestClient
    smart,fake=configured(service);e=create(service)
    with TestClient(create_app(service.config,start_worker=False)) as client:
        token=client.post('/api/auth',json={'demo_user':'1'}).json()['token'];headers={'Authorization':'Bearer '+token}
        assert client.get('/api/smart-events',headers=headers).json()['configured']
        assert client.patch('/api/events/'+e['id']+'/smart',headers=headers,json={'revision':e['revision'],'short_titles':{'en':'Manual'}}).status_code==200
        token=client.post('/api/auth',json={'demo_user':'3'}).json()['token'];headers={'Authorization':'Bearer '+token}
        assert client.post('/api/events/'+e['id']+'/smart/reprocess',headers=headers,json={}).status_code in (403,404)

def test_batch_requires_current_preview_and_does_not_process_unselected(service):
    smart,fake=configured(service);one=create(service);two=create(service,title='Other source')
    with service.db.transaction() as c:c.execute('DELETE FROM smart_jobs')
    preview=smart.preview('1')
    assert {e['id'] for e in preview['items']}=={one['id'],two['id']}
    assert fake.calls==[]
    smart.batch('1',preview['preview_id'],[one['id']]);smart.process()
    assert len(fake.calls)==1 and service.get_event('1',two['id'])['translations']=={}
    with pytest.raises(Problem):smart.batch('1',preview['preview_id'],[two['id']])

def test_batch_stale_revision_and_no_auto_gate(service):
    smart,fake=configured(service);e=create(service);preview=smart.preview('1')
    service.save_event('1',{'title':'Changed'},e['id'],e['revision'])
    with pytest.raises(Problem) as exc:smart.batch('1',preview['preview_id'],[e['id']])
    assert exc.value.code=='revision_conflict'
    service.config=replace(service.config,smart_auto_categories=False)
    category=service.save_category('1',{'name':'Beauty','color':'#9B77D1'});fake.category=category['id']
    for actor in ('1','2'):service.settings(actor,{'smart_events':{'mode':'auto'}})
    current=service.get_event('1',e['id']);smart=SmartEvents(service,fake);smart.request('1',e['id']);smart.process()
    assert service.get_event('1',e['id'])['category_id'] is None

def test_renamed_category_cannot_accept_old_suggestion(service):
    smart,fake=configured(service)
    cat=service.save_category('1',{'name':'Beauty','color':'#9B77D1'});fake.category=cat['id']
    e=create(service);smart.process();data=service.get_event('1',e['id'])
    service.save_category('1',{'name':'Different purpose','color':'#9B77D1'},cat['id'])
    with pytest.raises(Problem) as exc:smart.edit('1',e['id'],data['revision'],category_action='accept',expected_suggestion=cat['id'])
    assert exc.value.code=='smart_suggestion_stale'

def test_auth_failure_stops_other_paid_attempts_for_same_configuration(service):
    smart,fake=configured(service);create(service);create(service,title='Other')
    fake.fail='smart_auth_error'
    smart.process();smart.process();assert len(fake.calls)==1

def test_rule_edit_does_not_change_existing_events(service):
    smart,fake=configured(service);e=create(service)
    smart.edit('1',e['id'],e['revision'],short_titles={'ru':'Saved'},remember=True)
    rule=smart.status('1')['rules'][0]
    with pytest.raises(Problem):smart.rule('2',rule['id'],changes={'match':'Another title'})
    smart.rule('1',rule['id'],changes={'match':'Another title','short_titles':{'ru':'Next'}})
    assert service.get_event('1',e['id'])['smart']['short_titles']['ru']=='Saved'
    assert smart.status('1')['rules'][0]['match']=='Another title'

@pytest.mark.parametrize('occurrence',['','2026-10-25T12:00'])
def test_background_result_keeps_open_manual_editor_valid(service,occurrence):
    smart,fake=configured(service)
    e=create(service,rrule='FREQ=DAILY;COUNT=3' if occurrence else '')
    smart.request('1',e['id'],occurrence=occurrence)
    smart.process()
    assert service.get_event('1',e['id'])['revision']==e['revision']
    smart.edit('1',e['id'],e['revision'],occurrence=occurrence,short_titles={'ru':'Маникюр · Мой салон'})
    current=service.get_event('1',e['id'],occurrence=occurrence)
    shown=current['selected_instance'] if occurrence else current
    assert shown['smart']['short_titles']['ru']=='Маникюр · Мой салон'
    with pytest.raises(Problem) as exc:
        smart.edit('2',e['id'],e['revision'],occurrence=occurrence,short_titles={'ru':'Stale partner edit'})
    assert exc.value.code=='revision_conflict'

@pytest.mark.parametrize('occurrence',['','2026-10-25T12:00'])
def test_open_form_translation_patch_keeps_fresh_background_fields(service,occurrence):
    smart,fake=configured(service)
    e=create(service,description='Polski opis',rrule='FREQ=DAILY;COUNT=3' if occurrence else '')
    smart.request('1',e['id'],occurrence=occurrence);smart.process()
    changes={'location':'New location','translations':{'en':{'title':'My correction'}}}
    if occurrence:
        service.occurrence_change('1',e['id'],occurrence,changes,e['revision'])
    else:
        service.save_event('1',changes,e['id'],e['revision'])
    current=service.get_event('1',e['id'],occurrence=occurrence)
    data=current['selected_instance'] if occurrence else current
    assert data['translations']['en']['title']=='My correction'
    assert data['translations']['en']['description']=='en: Polski opis'
    assert data['translations']['ru']['title'].startswith('ru: Corner')
    assert data['smart']['fields']['en.title']['manual']
    assert not data['smart']['fields']['en.description']['manual']

def test_changed_background_suggestion_requires_reconfirmation(service):
    smart,fake=configured(service)
    a=service.save_category('1',{'name':'Beauty','color':'#9B77D1'})
    b=service.save_category('1',{'name':'Other plans','color':'#9B77D1'})
    fake.category=a['id'];e=create(service);smart.process()
    fake.category=b['id'];smart.request('1',e['id']);smart.process()
    with pytest.raises(Problem) as exc:
        smart.edit('1',e['id'],e['revision'],category_action='accept',expected_suggestion=a['id'])
    assert exc.value.code=='smart_suggestion_stale'
    assert service.get_event('1',e['id'])['category_id'] is None
    smart.edit('1',e['id'],e['revision'],category_action='accept',expected_suggestion=b['id'])
    assert service.get_event('1',e['id'])['category_id']==b['id']


@pytest.mark.parametrize('source,translated,ok', [
    ('Flight LO123, 12:30', 'Рейс LO123, 12:30', True),
    ('Flight LO123, 12:30', 'Рейс LO124, 12:30', False),
    ('Wizyta 250 zł', 'Приём 250 zł', True),
    ('Wizyta 250 zł', 'Приём', False),
    ('Link https://example.org/a?x=2', 'Ссылка https://example.org/a?x=2', True),
    ('Link https://example.org/a?x=2', 'Ссылка https://other.org', False),
    ('Wizyta 14:30', 'Appointment 2:30 PM', True),
    ('Wizyta 14:30', 'Appointment 2:30 AM', False),
    ('Wizyta 24,50 zł', 'Appointment 24.50 PLN', True),
])
def test_translation_preserves_critical_details(source,translated,ok):
    from app.smart_events import validate_result
    payload={'title':source,'description':'','categories':[]}
    result,_=FakeAI().process(payload)
    result['translations']['ru']['title']=translated
    if ok:validate_result(result,payload)
    else:
        with pytest.raises(Problem) as exc:validate_result(result,payload)
        assert exc.value.code=='smart_detail_loss'


def test_full_translation_independent_of_short_titles(service):
    smart,fake=configured(service)
    for actor in ('1','2'):service.settings(actor,{'smart_events':{'titles':False}})
    e=create(service);smart.process();data=service.get_event('1',e['id'])
    assert data['translations']['en']['title'].startswith('en:')
    assert not data['smart']['short_titles']


def test_category_description_preserved_and_context_fenced(service):
    smart,fake=configured(service)
    cat=service.save_category('1',{'name':'Beauty','color':'#9B77D1','description':'Manicure only; exclude medical appointments'})
    e=create(service);fake.category=cat['id'];smart.process()
    assert fake.calls[0]['categories'][0]['description'].startswith('Manicure')
    data=service.get_event('1',e['id'])
    service.save_category('2',{'name':'Beauty','color':'#9B77D1','description':'Hair only'},cat['id'])
    with pytest.raises(Problem):smart.edit('1',e['id'],data['revision'],category_action='accept',expected_suggestion=cat['id'])
    cat=service.save_category('1',{'name':'Beauty','color':'#9B77D1'},cat['id'])
    assert cat['description']=='Hair only'


def test_related_memory_is_hint_not_automatic_rule(service):
    smart,fake=configured(service)
    cat=service.save_category('1',{'name':'Beauty','color':'#9B77D1'})
    first=create(service,title='Corner Salon manicure gel polish');fake.category=cat['id'];smart.process()
    data=service.get_event('1',first['id'])
    smart.edit('1',first['id'],data['revision'],category_action='accept',expected_suggestion=cat['id'],remember=True)
    for actor in ('1','2'):service.settings(actor,{'smart_events':{'mode':'auto'}})
    second=create(service,title='Corner Salon manicure gel polish removal');smart.process()
    assert fake.calls[-1]['related_examples'] and not fake.calls[-1]['confirmed_rules']
    assert service.get_event('1',second['id'])['category_id'] is None
    other=create(service,title='Corner Salon haircut');smart.process()
    assert not fake.calls[-1]['related_examples']


def test_high_model_score_alone_does_not_assign_category(service):
    smart,fake=configured(service)
    cat=service.save_category('1',{'name':'Travel','color':'#9B77D1'});fake.category=cat['id']
    for actor in ('1','2'):service.settings(actor,{'smart_events':{'mode':'auto'}})
    e=create(service);smart.process()
    assert service.get_event('1',e['id'])['category_id'] is None
    assert service.get_event('1',e['id'])['smart']['category']['suggestion']==cat['id']


def test_detail_loss_keeps_other_results_and_failed_batch_can_retry(service):
    smart,fake=configured(service)
    cat=service.save_category('1',{'name':'Flights','color':'#9B77D1'})
    fake.category=cat['id']
    original=fake.process
    def lose_details(payload):
        result,usage=original(payload)
        result['translations']['en']['title']='Flight'
        return result,usage
    fake.process=lose_details
    e=create(service,title='Flight LO123 at 12:30');smart.process()
    data=service.get_event('1',e['id'])
    assert not data['translations']['en']['title']
    assert data['translations']['ru']['title']
    assert data['smart']['short_titles']['en']
    assert data['smart']['category']['suggestion']==cat['id']
    assert data['smart_status']=={'state':'failed','error':'smart_detail_loss'}
    fake.process=original
    preview=smart.preview('1')
    assert smart.batch('1',preview['preview_id'],[e['id']])=={'queued':1}
    smart.process()
    assert service.get_event('1',e['id'])['smart_status']=={'state':'ready','error':None}


def test_semantic_category_can_use_quoted_source_evidence(service):
    smart,fake=configured(service)
    for actor in ('1','2'):
        service.settings(actor,{'smart_events':{'mode':'auto'}})
    cat=service.save_category('1',{'name':'Beauty','description':'Manicure and hair care','color':'#9B77D1'})
    fake.category=cat['id']
    original=fake.process
    def with_evidence(payload):
        result,usage=original(payload)
        result['category_evidence']='manicure hybrydowy'
        return result,usage
    fake.process=with_evidence
    e=create(service,title='Rezerwacja: manicure hybrydowy')
    smart.process()
    assert service.get_event('1',e['id'])['category_id']==cat['id']


@pytest.mark.parametrize('shortening', [True, False])
def test_event_translation_and_category_survive_failed_or_disabled_shortening(service,monkeypatch,shortening):
    from app.ai_client import OpenAIClient
    smart,fake=configured(service)
    for actor in ('1','2'):
        service.settings(actor,{'smart_events':{'titles':shortening}})
    smart=SmartEvents(service)
    cat=service.save_category('1',{'name':'Beauty','color':'#9B77D1'})
    fake.category=cat['id']
    calls=[]
    def request(self,payload,instructions,schema,name):
        calls.append(name)
        if name=='source_title':
            raise Problem(503,'smart_request_error')
        assert 'short_titles' not in schema['properties']
        return fake.process(payload)
    monkeypatch.setattr(OpenAIClient,'_request',request)
    first=create(service)
    smart.process()
    second=create(service,title='Second title')
    smart.process()
    assert calls == (['source_title','smart_event'] if shortening else ['smart_event'])*2
    for event in (first,second):
        data=service.get_event('1',event['id'])
        assert data['translations']['en']['title']
        assert data['smart']['category']['suggestion']==cat['id']
        assert not data['smart']['short_titles']


def test_legacy_request_lock_does_not_stop_processing(service):
    from app.security import digest
    smart,fake=configured(service)
    with service.db.transaction() as c:
        c.execute('INSERT INTO runtime VALUES (?,?)', ('smart_blocked_config',
                  digest(service.config.openai_api_key+service.config.openai_model)))
    e=create(service)
    smart.process()
    assert service.get_event('1',e['id'])['smart_status']['state']=='ready'


def test_recovery_queues_only_dated_missing_fields_and_is_repeatable(service):
    from app.smart_recovery import recover_smart_events
    smart,fake=configured(service)
    cat=service.save_category('1',{'name':'Beauty','color':'#9B77D1'})
    event=create(service,title='Dated event',translations={'en':{'title':'Manual title'}},
                 category_id=cat['id'])
    unknown=create(service,title='Unknown date')
    with service.db.transaction() as c:
        c.execute("UPDATE smart_jobs SET state='failed',next_at='2026-11-23T12:00:00+00:00' WHERE event_id=?",
                  (event['id'],))
        c.execute('DELETE FROM smart_jobs WHERE event_id=?',(unknown['id'],))
        c.execute("UPDATE outbox SET created_at='2026-11-20T12:00:00+00:00' WHERE event_id=?",
                  (unknown['id'],))
    preview=recover_smart_events(service)
    assert preview['eligible']==1 and preview['unverified_date']==1 and preview['queued']==0
    assert recover_smart_events(service,apply=True)['queued']==1
    assert recover_smart_events(service,apply=True)=={'already_queued':True}
    force_due(service)
    smart.process()
    data=service.get_event('1',event['id'])
    assert data['translations']['en']['title']=='Manual title'
    assert data['translations']['ru']['title']
    assert data['category_id']==cat['id']
    assert not service.get_event('1',unknown['id'])['translations']


def test_quality_report_includes_missing_wrong_and_invalid_answers():
    from scripts.evaluate_smart_events import evaluate
    payload={'title':'Flight LO123','description':'','categories':[]}
    good,_=FakeAI().process(payload)
    bad=deepcopy(good);bad['translations']['en']['title']='Flight'
    cases=[{'id':str(i),'input':payload,'expected_category':None} for i in range(3)]
    report=evaluate(cases,{'0':good,'1':bad})
    assert report['cases']==3 and report['answered']==2
    assert report['category_correct']==2 and report['critical_details_preserved']==1
    assert {v['reason'] for v in report['failures']}=={'missing','smart_detail_loss'}

@pytest.mark.parametrize('short,confidence', [('Manicure żelowy · Salon',.98),(None,.2)])
def test_source_shortening_precedes_translation(service,monkeypatch,short,confidence):
    from app.ai_client import OpenAIClient
    import urllib.request
    calls=[]
    payload={'title':'Hybryda/Żel (swoja płytka) · Salon','description':'','categories':[]}
    translated,_=FakeAI().process(payload)
    responses=[{'short_title':short,'confidence':confidence},translated]
    class Response:
        def __init__(self,data):self.data=data
        def __enter__(self):return self
        def __exit__(self,*args):pass
        def read(self,*args):
            return json.dumps({'status':'completed','output':[{'type':'message','content':[{'type':'output_text','text':json.dumps(self.data)}]}], 'usage':{'input_tokens':10,'output_tokens':20,'total_tokens':30}}).encode()
    class Opener:
        def open(self,request,timeout):
            calls.append(json.loads(request.data))
            return Response(responses.pop(0))
    monkeypatch.setattr(urllib.request,'build_opener',lambda *a:Opener())
    result,usage=OpenAIClient(service.config).process(payload)
    assert len(calls)==2
    assert calls[0]['text']['format']['name']=='source_title'
    assert json.loads(calls[1]['input'])['canonical_short_title']==short
    assert json.loads(calls[1]['input'])['title']==payload['title']
    assert all(c['store'] is False and 'tools' not in c for c in calls)
    assert usage=={'input_tokens':20,'output_tokens':40,'total_tokens':60}
    assert result['short_confidence']['ru']<=confidence
    if short is None:assert result['short_titles']=={'ru':None,'en':None}


def test_failed_source_stage_never_translates(service,monkeypatch):
    from app.ai_client import OpenAIClient
    client=OpenAIClient(service.config);calls=[]
    def invalid(*args):calls.append(args);return {'short_title':'Invented','confidence':float('nan')},{}
    monkeypatch.setattr(client,'_request',invalid)
    with pytest.raises(Problem):client.process({'title':'Original'})
    assert len(calls)==1
