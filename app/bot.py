from datetime import datetime, timedelta
import json
import logging
import threading
import urllib.request
import urllib.error
from urllib.parse import urlencode, urlsplit, urlunsplit, parse_qsl
from .service import dump,load
from .recurrence import UTC,utcnow,stamp,occurrences,instance,zone

log=logging.getLogger('our_calendar.worker')
TEXT={
 'ru':{'icloud_imported':'Добавлено событий из iCloud','icloud_updated':'Событие изменено в iCloud','icloud_deleted':'Оригинал удалён в iCloud. Владелец подключения должен решить, оставить событие или удалить его из общего календаря.','icloud_conflict':'Изменения iCloud требуют сверки','google_imported':'Добавлено событий из Google','google_updated':'Событие изменено в Google','google_deleted':'Оригинал удалён в Google. Владелец подключения должен выбрать, сохранить ли общее событие.','google_conflict':'Изменения Google требуют сверки','google_resolved':'Различия с Google согласованы','created':'Новое событие','updated':'Событие изменено','deleted':'Событие удалено','restored':'Событие восстановлено',
       'joined':'Второй участник присоединился к Our Calendar','backup_restored':'Календарь восстановлен из резервной копии',
       'deletion_requested':'Запрошено полное удаление календаря. Откройте настройки, чтобы согласиться или отказаться.',
       'deletion_started':'Календарь будет удалён через 30 дней. Любой из вас может отменить удаление.',
       'deletion_cancelled':'Удаление календаря отменено', 'restore_requested':'Запрошено восстановление Our Calendar из ZIP. Откройте приложение для подтверждения.',
       'calendar_restored':'Календарь восстановлен. Включите свои напоминания в настройках, когда будете готовы.',
       'event_started':'Событие начинается','reminder':'Напоминание','open_event':'Открыть событие','open':'Открыть календарь','welcome':'Our Calendar — ваш общий календарь для двоих. Откройте приложение, чтобы начать.',
       'all_day':'Весь день','both':'Обоим'},
 'en':{'icloud_imported':'Events imported from iCloud','icloud_updated':'Event changed in iCloud','icloud_deleted':'The iCloud original was deleted. The account owner must choose whether to keep or trash the shared event.','icloud_conflict':'iCloud changes need reconciliation','google_imported':'Events imported from Google','google_updated':'Event changed in Google','google_deleted':'The original was deleted in Google. The connection owner must decide whether to keep the shared event.','google_conflict':'Google changes need reconciliation','google_resolved':'Google differences resolved','created':'New event','updated':'Event updated','deleted':'Event deleted','restored':'Event restored',
       'joined':'Your partner joined Our Calendar','backup_restored':'Calendar restored from backup',
       'deletion_requested':'Calendar deletion requested. Open settings to approve or reject.',
       'deletion_started':'Your calendar will be deleted in 30 days. Either participant can cancel.',
       'deletion_cancelled':'Calendar deletion cancelled','restore_requested':'Our Calendar ZIP restoration requested. Open the app to approve.',
       'calendar_restored':'Calendar restored. Enable your own reminders in settings when ready.',
       'event_started':'Event starting now','reminder':'Reminder','open_event':'Open event','open':'Open calendar','welcome':'Our Calendar — a shared calendar for two. Open the app to get started.',
       'all_day':'All day','both':'Both'}
}

class TelegramAPIError(Exception):
    def __init__(self,code,retry_after=0):
        self.code,self.retry_after=code,retry_after

class Telegram:
    def __init__(self,config): self.config=config
    def call(self,method,params):
        req=urllib.request.Request('https://api.telegram.org/bot'+self.config.bot_token+'/'+method,
                                  data=json.dumps(params).encode(),headers={'Content-Type':'application/json'})
        try:
            with urllib.request.urlopen(req,timeout=20) as r: data=json.load(r)
        except urllib.error.HTTPError as e:
            try: data=json.load(e)
            except (ValueError,TypeError): raise TelegramAPIError(e.code)
        except (OSError,TimeoutError): raise TelegramAPIError(503)
        if not data.get('ok'):
            raise TelegramAPIError(data.get('error_code',500),data.get('parameters',{}).get('retry_after',0))
        return data.get('result')

    def send(self,user_id,text,lang='en',url=None):
        return self.call('sendMessage',{'chat_id':int(user_id),'text':text[:4096],
                'reply_markup':{'inline_keyboard':[[{'text':TEXT[lang]['open_event' if url else 'open'],'web_app':{'url':url or self.config.public_url}}]]}})

    def setup(self):
        self.call('setWebhook',{'url':self.config.public_url+'/api/telegram/webhook','secret_token':self.config.webhook_secret,
                                'allowed_updates':['message','my_chat_member'],'drop_pending_updates':False})
        self.call('setChatMenuButton',{'menu_button':{'type':'web_app','text':'Our Calendar','web_app':{'url':self.config.public_url}}})
        self.call('setMyCommands',{'commands':[{'command':'start','description':'Open Our Calendar'},{'command':'help','description':'Help'}]})

class Worker:
    def __init__(self,service,telegram=None):
        self.service=service; self.telegram=telegram or Telegram(service.config)
        from .translation import Translations
        self.translations=Translations(service)
        from .smart_events import SmartEvents
        self.smart=SmartEvents(service)
        from .google_import import GoogleImports
        self.google=GoogleImports(service)
        from .icloud_import import ICloudImports
        self.icloud=ICloudImports(service)
        from .daily_summary import DailySummaries
        self.summaries=DailySummaries(service)
        from .plan_delivery import PlanDelivery
        from .plan_translation import PlanTranslations
        self.plan_delivery=PlanDelivery(service,self.telegram)
        self.plan_translations=PlanTranslations(service)
        self.stop_event=threading.Event(); self.thread=None
        self.setup_complete=False;self.setup_next=None
    def start(self):
        from .operator_backup import OperatorBackups
        self.backups=OperatorBackups(self.service)
        self.stop_event.clear()
        self.threads=[threading.Thread(target=target,name=name,daemon=True) for target,name in
                      ((self.run,'calendar-worker'),(self.run_translations,'calendar-translations'),(self.run_backups,'calendar-backups'),(self.run_google,'calendar-google'),(self.run_icloud,'calendar-icloud'))]
        self.thread=self.threads[0]
        for thread in self.threads:thread.start()
    def stop(self):
        self.stop_event.set()
        for thread in getattr(self,'threads',[]):thread.join(timeout=2)
    def heartbeat(self,key):
        with self.service.db.transaction() as c:
            c.execute('INSERT INTO runtime VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',(key,stamp()))
    def run(self):
        # Translation and backup network requests never block reminder delivery.
        while not self.stop_event.is_set():
            for action in (self.configure_bot,self.service.maintenance,self.schedule,
                           lambda:self.summaries.schedule(utcnow()),lambda:self.plan_delivery.schedule(utcnow()),self.deliver,
                           lambda:self.heartbeat('worker_heartbeat')):
                try:action()
                except Exception:log.error('Calendar worker operation failed')
            self.stop_event.wait(15)
    def run_translations(self):
        while not self.stop_event.is_set():
            for name, run in (('smart_events', self.smart.process),
                              ('plans', self.plan_translations.process),
                              ('translations', self.translations.process),
                              ('probe', self.translations.probe),
                              ('heartbeat', lambda: self.heartbeat('translation_heartbeat'))):
                try:
                    run()
                except Exception:
                    log.error('Translation worker operation failed stage=%s', name)
            self.stop_event.wait(5)
    def run_backups(self):
        while not self.stop_event.is_set():
            try:self.backups.run_due()
            except Exception:log.error('Operator backup cycle failed')
            self.stop_event.wait(60)

    def run_google(self):
        while not self.stop_event.is_set():
            try:self.google.run_due();self.heartbeat('google_heartbeat')
            except Exception:log.error('Google import worker cycle failed')
            self.stop_event.wait(15)

    def run_icloud(self):
        while not self.stop_event.is_set():
            try:self.icloud.run_due();self.heartbeat('icloud_heartbeat')
            except Exception:log.error('iCloud import worker cycle failed')
            self.stop_event.wait(15)

    def configure_bot(self):
        if not self.service.config.auto_setup_bot or self.service.config.demo or self.setup_complete:return
        if self.setup_next and utcnow()<self.setup_next:return
        status='ready'
        try:
            identity=self.telegram.call('getMe',{})
            if (identity or {}).get('username','').casefold()!=self.service.config.bot_username.casefold():
                status='username_mismatch'
            else:
                self.telegram.setup();self.setup_complete=True
        except TelegramAPIError as exc:status='telegram_'+str(exc.code)
        self.setup_next=utcnow()+timedelta(seconds=60)
        with self.service.db.transaction() as c:
            c.execute('INSERT INTO runtime VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',('bot_setup',status))

    def schedule(self,now=None):
        now=now or utcnow(); horizon=now+timedelta(days=3)
        with self.service.db.transaction() as c:
            rows=c.execute("SELECT e.* FROM events e JOIN calendars ca ON ca.id=e.calendar_id WHERE ca.state='active' AND e.deleted_at IS NULL").fetchall()
            for row in rows:
                data=load(row['data'])
                overrides={v['occurrence']:load(v['data']) for v in c.execute('SELECT * FROM overrides WHERE event_id=?',(row['id'],))}
                # Search narrow windows around each reminder offset. A reminder a week
                # before an event must be scheduled now, even when the event itself
                # lies beyond the three-day outbox horizon. Do not expand a year's
                # worth of recurrences merely because one offset is a year long.
                offsets={0}
                for source in [data,*overrides.values()]:
                    for values in source.get('reminders',{}).values():offsets.update(values)
                windows=[(now+timedelta(minutes=m)-timedelta(days=2),horizon+timedelta(minutes=m,days=1)) for m in offsets]
                expanded={k:instance(data,k,a,b,overrides.get(k)) for first,last in windows for k,a,b in occurrences(data,first,last)}
                for k,ov in overrides.items():
                    if k not in expanded and 'start' in ov:
                        from .recurrence import base_datetime
                        # A moved instance has its own complete timing in the override.
                        it=dict(data);it.update(ov); it['rrule']=''
                        for first,last in windows:
                            for _,a,b in occurrences(it,first,last):expanded[k]=instance(it,k,a,b)
                for key,event in expanded.items():
                    if event.get('deleted') or event['status']!='planned':continue
                    for member in c.execute('SELECT * FROM members WHERE calendar_id=? AND active=1',(row['calendar_id'],)).fetchall():
                        if not self.service.is_allowed_user(member['user_id']):continue
                        person=self.service.user(c,member['user_id'])
                        if not person['reminders_enabled'] or not person.get('notifications_enabled',True):continue
                        if event['all_day']:
                            begin=datetime.fromisoformat(event['start']).replace(tzinfo=zone(person['timezone']))
                        else:begin=datetime.fromisoformat(event['start_utc'])
                        intervals=list(event['reminders'].get(person['id'],[]))
                        if event.get('reminder_at_start',{}).get(person['id'],person['notify_at_start']):intervals.append(0)
                        for minutes in intervals:
                            due=begin.astimezone(UTC)-timedelta(minutes=minutes)
                            if not (now<due<=horizon):continue
                            unique='reminder:'+':'.join([row['id'],key,str(row['schedule_version']),person['id'],str(minutes),stamp(due)])
                            self.service.enqueue(c,row['calendar_id'],person['id'],'reminder',{'action':'event_started' if minutes==0 else 'reminder','data':event,
                                'schedule_version':row['schedule_version'],'minutes':minutes,'scheduled_due':stamp(due)},due=stamp(due),key=unique,event_id=row['id'])

    def ownership(self,data,person):
        owner=data.get('owner');ru=person['language']=='ru'
        if owner=='both':return 'ваше общее' if ru else 'both of you'
        if owner==person['id']:return 'твоё' if ru else 'yours'
        if owner:
            with self.service.db.transaction() as c:
                row=c.execute('SELECT data FROM users WHERE id=?',(owner,)).fetchone()
            name=(load(row['data']).get('name') or '') if row else ''
            return name or ('партнёра' if ru else 'your partner')
        return ''

    def event_subject(self,data,person):
        owner=self.ownership(data,person);ru=person['language']=='ru'
        if data.get('owner')=='both':return 'Ваше общее событие' if ru else 'Your shared event'
        if data.get('owner')==person['id']:return 'Твоё событие' if ru else 'Your event'
        if owner:
            return ('Событие партнёра'+(' ('+owner+')' if owner!='партнёра' else '')) if ru else owner+"’s event"
        return 'Событие' if ru else 'Event'

    @staticmethod
    def event_title(data,lang):
        return data.get('translations',{}).get(lang,{}).get('title') or data.get('title') or ''

    def text(self,job,person):
        p=load(job['payload']); data=p.get('data',{}); lang=person['language']; strings=TEXT[lang]
        title=self.event_title(data,lang) or p.get('title','')
        text=strings.get(p['action'],p['action'])+(': '+title if title else '')
        if p.get('actor') and p['action'] in ('created','updated','deleted','restored'):
            with self.service.db.transaction() as c:
                row=c.execute('SELECT data FROM users WHERE id=?',(p['actor'],)).fetchone()
            author=load(row['data']) if row else {}
            name=author.get('name','')
            if name:
                if lang=='ru':
                    verbs={'created':('создал','создала'),'updated':('изменил','изменила'),'deleted':('удалил','удалила'),'restored':('восстановил','восстановила')}
                    gender=author.get('gender','unspecified')
                    prefix=name+' '+verbs[p['action']][gender=='female']+' событие' if gender in ('male','female') else name+' — '+strings[p['action']].lower()
                else:prefix=name+' '+{'created':'created','updated':'updated','deleted':'deleted','restored':'restored'}[p['action']]+' an event'
                text=prefix+(': '+title if title else '')
        imported=p['action'] in ('google_imported','icloud_imported')
        if imported and (data.get('owner') or data.get('import_events')):
            provider='Apple Calendar (iCloud)' if p['action']=='icloud_imported' else 'Google Calendar'
            if data.get('import_events'):
                count=data['import_count']
                text=(f'Добавлено событий из {provider}: {count}' if lang=='ru' else f'Events added from {provider}: {count}')
                for event in data['import_events']:
                    label=self.event_title(event,lang)[:200]
                    text+='\n• '+label+' — '+self.ownership(event,person)
                remaining=count-len(data['import_events'])
                if remaining:text+='\n'+(f'И ещё: {remaining}' if lang=='ru' else f'And {remaining} more')
            else:
                subject=self.event_subject(data,person)
                text=subject+' «'+title+'» '+('добавлено из ' if lang=='ru' else 'was added from ')+provider
        elif p['action'] in ('event_started','reminder'):
            subject=self.event_subject(data,person)
            label=subject+' «'+title+'»'
            if p['action']=='event_started':text=label+(' начинается' if lang=='ru' else ' is starting now')
            else:text=('Напоминание: '+label[0].lower()+label[1:]) if lang=='ru' else 'Reminder: '+label
        elif data.get('owner'):
            text+='\n'+('Чьё событие: ' if lang=='ru' else 'Event for: ')+self.ownership(data,person)
        if data.get('start'):
            if data['all_day']:when=data['start']+' · '+strings['all_day']
            else:
                from .recurrence import local_datetime
                start=local_datetime(data['start'],data['timezone'],data.get('fold',0)).astimezone(zone(person['timezone']))
                end=local_datetime(data['end'],data['timezone'],data.get('end_fold',0)).astimezone(zone(person['timezone']))
                when=start.strftime('%d.%m.%Y %H:%M')+'–'+end.strftime('%H:%M')+' · '+person['timezone']
            text+='\n'+when
        if data.get('location'):text+='\n'+data['location']
        return text

    def deliver(self,now=None):
        now=now or utcnow()
        self.plan_delivery.deliver(now)
        for _ in range(40):
            with self.service.db.transaction() as c:
                c.execute("UPDATE outbox SET status='pending' WHERE status='sending' AND lease_until<?",(stamp(now),))
                job=c.execute("SELECT * FROM outbox WHERE status='pending' AND kind NOT IN ('plan_action','plan_reminder') AND due<=? ORDER BY due LIMIT 1",(stamp(now),)).fetchone()
                if not job:return
                job=dict(job)
                if job['kind']!='access_denied' and not self.service.is_allowed_user(job['user_id']):
                    c.execute("UPDATE outbox SET status='cancelled' WHERE id=?",(job['id'],));continue
                member=c.execute('SELECT m.active,ca.state FROM members m JOIN calendars ca ON ca.id=m.calendar_id WHERE m.user_id=? AND ca.id=?',(job['user_id'],job['calendar_id'])).fetchone()
                person_row=c.execute('SELECT data FROM users WHERE id=?',(job['user_id'],)).fetchone()
                denied=job['kind']=='access_denied'
                if not person_row and not denied:
                    c.execute("UPDATE outbox SET status='cancelled' WHERE id=?",(job['id'],));continue
                person={'id':job['user_id'],'language':'ru'} if denied else self.service.user(c,job['user_id'])
                if job['kind'] in ('action','reminder','daily_summary') and not person.get('notifications_enabled',True):
                    c.execute("UPDATE outbox SET status='cancelled' WHERE id=?",(job['id'],));continue
                if job['kind'] not in ('admin','access_denied') and (not member or not member['active'] or member['state']!='active'):
                    c.execute("UPDATE outbox SET status='cancelled' WHERE id=?",(job['id'],));continue
                if job['kind']=='daily_summary':
                    if not self.summaries.current(job,person,now):
                        c.execute("UPDATE outbox SET status='cancelled' WHERE id=?",(job['id'],));continue
                    payload=self.summaries.prepare(c,job,person)
                    job['payload']=dump(payload)
                    c.execute('UPDATE outbox SET payload=? WHERE id=?',(job['payload'],job['id']))
                if job['kind']=='reminder':
                    ev=c.execute('SELECT * FROM events WHERE id=?',(job['event_id'],)).fetchone()
                    payload=load(job['payload'])
                    at_start=payload.get('data',{}).get('reminder_at_start',{}).get(job['user_id'],person.get('notify_at_start',True))
                    if not ev or ev['deleted_at'] or ev['schedule_version']!=payload['schedule_version'] or not person['reminders_enabled'] or (payload.get('minutes')==0 and not at_start):
                        c.execute("UPDATE outbox SET status='cancelled' WHERE id=?",(job['id'],));continue
                    # Do not catch up historical reminders after downtime, pause, or restore.
                    if (now-datetime.fromisoformat(payload.get('scheduled_due',job['due']))).total_seconds()>90:
                        c.execute("UPDATE outbox SET status='expired' WHERE id=?",(job['id'],));continue
                if not denied and not person['bot_can_message']:
                    person['delivery_error']='start_bot_required';person.pop('id')
                    c.execute('UPDATE users SET data=? WHERE id=?',(dump(person),job['user_id']))
                    c.execute("UPDATE outbox SET status='failed',error='start_bot_required' WHERE id=?",(job['id'],));continue
                if job['kind']=='daily_summary' and isinstance(payload['chunks'][payload['next_part']],dict):
                    text=self.plan_delivery.part(c,job,person,payload['chunks'][payload['next_part']])
                    try:
                        if text:self.telegram.send(job['user_id'],text,person['language'])
                    except TelegramAPIError as exc:
                        attempts=job['attempts']+1;retry=exc.code not in (400,403) and attempts<8
                        c.execute('UPDATE outbox SET status=?,due=?,attempts=?,error=? WHERE id=?',('pending' if retry else 'failed',stamp(now+timedelta(seconds=max(exc.retry_after,min(3600,15*2**attempts)))),attempts,'telegram_'+str(exc.code),job['id']))
                        continue
                    payload['next_part']+=1
                    c.execute('UPDATE outbox SET status=?,payload=?,attempts=0,error=NULL WHERE id=?',('sent' if payload['next_part']==len(payload['chunks']) else 'pending',dump(payload),job['id']))
                    continue
                c.execute("UPDATE outbox SET status='sending',lease_until=?,attempts=attempts+1 WHERE id=?",(stamp(now+timedelta(seconds=60)),job['id']))
            try:
                if job['kind']=='reminder':
                    payload=load(job['payload']);occ=payload.get('data',{}).get('occurrence')
                    latest=self.service.get_event(job['user_id'],job['event_id'],occurrence=occ)
                    payload['data']=latest.get('selected_instance',latest)
                    job={**job,'payload':dump(payload)}
                payload=load(job['payload']);url=None
                if job.get('event_id'):
                    parts=urlsplit(self.service.config.public_url)
                    query=dict(parse_qsl(parts.query));query['event']=job['event_id']
                    occurrence=payload.get('data',{}).get('occurrence')
                    if occurrence:query['occurrence']=occurrence
                    url=urlunsplit((parts.scheme,parts.netloc,parts.path,urlencode(query),parts.fragment))
                if denied:
                    # No Mini App button, profile, or calendar membership for outsiders.
                    self.telegram.call('sendMessage',{'chat_id':int(job['user_id']),'text':'Доступ запрещён'})
                else:
                    text=payload['chunks'][payload['next_part']] if job['kind']=='daily_summary' else self.text(job,person)
                    self.telegram.send(job['user_id'],text,person['language'],url)
            except TelegramAPIError as exc:
                with self.service.db.transaction() as c:
                    if exc.code in (400,403) and not denied:
                        row=c.execute('SELECT data FROM users WHERE id=?',(job['user_id'],)).fetchone()
                        prefs=load(row['data']);prefs['bot_can_message']=False;prefs['delivery_error']='telegram_'+str(exc.code)
                        c.execute('UPDATE users SET data=? WHERE id=?',(dump(prefs),job['user_id']))
                    retry=exc.code not in (400,403) and job['attempts']<8
                    due=now+timedelta(seconds=max(exc.retry_after,min(3600,15*2**job['attempts'])))
                    c.execute('UPDATE outbox SET status=?,due=?,error=?,lease_until=NULL WHERE id=?',('pending' if retry else 'failed',stamp(due),'telegram_'+str(exc.code),job['id']))
            except Exception:
                log.exception('Outbox processing failed for job %s',job['id'])
            else:
                with self.service.db.transaction() as c:
                    if job['kind']=='daily_summary':
                        payload['next_part']+=1
                        status='sent' if payload['next_part']==len(payload['chunks']) else 'pending'
                        c.execute("UPDATE outbox SET status=?,payload=?,due=?,attempts=0,lease_until=NULL,error=NULL "
                                  "WHERE id=? AND status='sending'",(status,dump(payload),stamp(now),job['id']))
                    else:
                        c.execute("UPDATE outbox SET status='sent',lease_until=NULL,error=NULL WHERE id=? AND status='sending'",(job['id'],))
                    row=c.execute('SELECT data FROM users WHERE id=?',(job['user_id'],)).fetchone()
                    if row:
                        prefs=load(row['data']);prefs['delivery_error']=None
                        c.execute('UPDATE users SET data=? WHERE id=?',(dump(prefs),job['user_id']))

    def webhook(self,update):
        message=update.get('message',{}); actor=message.get('from')
        chat=message.get('chat',{})
        with self.service.db.transaction() as c:
            if c.execute('SELECT 1 FROM bot_updates WHERE id=?',(update['update_id'],)).fetchone():return
            c.execute('INSERT INTO bot_updates VALUES(?)',(update['update_id'],))
            if update.get('my_chat_member'):
                item=update['my_chat_member']
                if item.get('chat',{}).get('type')=='private':
                    if not self.service.is_allowed_user(item['chat']['id']):return
                    row=c.execute('SELECT data FROM users WHERE id=?',(str(item['chat']['id']),)).fetchone()
                    if row:
                        prefs=load(row['data']);prefs['bot_can_message']=item['new_chat_member']['status']!='kicked'
                        c.execute('UPDATE users SET data=? WHERE id=?',(dump(prefs),str(item['chat']['id'])))
                return
            if not actor or chat.get('type')!='private' or actor.get('is_bot'):return
            if not self.service.is_allowed_user(actor.get('id')):
                command=message.get('text','').split(' ',1)[0]
                if command in ('/start','/help'):
                    # Idempotent reply without creating a user for the outsider.
                    self.service.enqueue(c,None,str(actor['id']),'access_denied',
                                         {'action':'access_denied'},key='denied:'+str(update['update_id']))
                return
            user_id=self.service.ensure_user(c,actor);person=self.service.user(c,user_id)
            person.pop('id');person['bot_can_message']=True;person['delivery_error']=None
            c.execute('UPDATE users SET data=? WHERE id=?',(dump(person),user_id))
            command=message.get('text','').split(' ',1)[0]
            if command in ('/start','/help'):
                # Persist welcome before returning 200. A retried webhook cannot enqueue it twice.
                payload={'action':'welcome','title':'','data':{}}
                self.service.enqueue(c,None,user_id,'admin',payload,key='start:'+str(update['update_id']))


