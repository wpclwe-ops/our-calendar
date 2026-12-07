"""Private plan delivery; serialize the final ACL check with visibility mutations."""
from datetime import datetime, timedelta
from urllib.parse import urlsplit, urlunsplit, parse_qsl, urlencode
from .plans import Plans
from .service import dump,load
from .recurrence import stamp,utcnow,UTC
from .security import Problem

class PlanDelivery:
    def __init__(self,service,telegram):self.s=service;self.plans=Plans(service);self.telegram=telegram

    def schedule(self,now):
        with self.s.db.transaction() as c:
            rows=c.execute("SELECT r.*,p.calendar_id,p.audience_version FROM plan_reminders r JOIN plans p ON p.id=r.plan_id JOIN calendars ca ON ca.id=p.calendar_id JOIN members m ON m.user_id=r.user_id AND m.calendar_id=p.calendar_id WHERE ca.state='active' AND m.active=1 AND p.deleted_at IS NULL AND (p.owner_id IS NULL OR p.owner_id=r.user_id) AND json_extract(p.data,'$.completed')=0 AND r.due>? AND r.due<=?",(stamp(now),stamp(now+timedelta(days=3)))).fetchall()
            for r in rows:
                person=self.s.user(c,r['user_id'])
                if not person.get('notifications_enabled',True) or not person['reminders_enabled']:continue
                self.s.enqueue(c,r['calendar_id'],r['user_id'],'plan_reminder',{'plan_id':r['plan_id'],'audience_version':r['audience_version'],'generation':r['generation'],'scheduled_due':r['due']},due=r['due'],key='plan-reminder:'+r['plan_id']+':'+r['user_id']+':'+r['generation'])

    def label(self,v,person,action='reminder'):
        ru=person['language']=='ru'
        actions={'reminder':('Напоминание о плане','Plan reminder'),'created':('Новый общий план','New shared plan'),'updated':('Изменён срок общего плана','Shared plan rescheduled'),'completed':('Общий план выполнен','Shared plan completed'),'reopened':('Общий план снова активен','Shared plan reopened'),'deleted':('Общий план удалён','Shared plan deleted'),'restored':('Общий план восстановлен','Shared plan restored')}
        from .smart_events import preferences
        manual=v['translations'].get(person['language'],{})
        title=(manual.get('title') if manual.get('manual') else '') or (v.get('short_titles',{}).get(person['language']) if preferences(person)['titles'] else '') or v['translations'].get(person['language'],{}).get('title') or v['title']
        when=(v.get('display_date') or '')+(' '+v['display_time']+' '+person['timezone'] if v.get('display_time') else '')
        return actions[action][0 if ru else 1]+'\n'+title+('\n'+when if when else '')

    def url(self,pid):
        parts=urlsplit(self.s.config.public_url);q=dict(parse_qsl(parts.query));q['plan']=pid
        return urlunsplit((parts.scheme,parts.netloc,parts.path,urlencode(q),parts.fragment))

    def part(self,c,job,person,chunk):
        lines=[];ru=person['language']=='ru'
        for pid in chunk.get('plan_ids') or [chunk['plan_id']]:
            try:v=self.plans.data(c,self.plans.row(c,person['id'],pid),person['id'])
            except Problem:continue
            if v['completed'] or not(v['overdue'] or v['display_date']==load(job['payload'])['day']):continue
            heading=('Просрочено' if ru else 'Overdue') if v['overdue'] else ('Сегодня' if ru else 'Today')
            text=self.label(v,person).split('\n',1)[1]
            lines.append('• '+heading+' · '+' · '.join(text.splitlines()))
        return (('Планы' if ru else 'Plans')+'\n'+'\n'.join(lines)) if lines else None

    def deliver(self,now=None):
        from .bot import TelegramAPIError
        now=now or utcnow()
        for _ in range(40):
            # Keep this short transaction through sendMessage: an edit cannot make
            # a plan private between the final permission check and transmission.
            with self.s.db.transaction() as c:
                job=c.execute("SELECT * FROM outbox WHERE kind IN ('plan_action','plan_reminder') AND status='pending' AND due<=? ORDER BY due LIMIT 1",(stamp(now),)).fetchone()
                if not job:return
                payload=load(job['payload']);person=self.s.user(c,job['user_id'])
                try:
                    r=self.plans.row(c,job['user_id'],payload['plan_id'],payload.get('action')=='deleted')
                    if not person.get('notifications_enabled',True) or r['audience_version']!=payload['audience_version']:raise Problem(404,'plan_not_found')
                    v=self.plans.data(c,r,job['user_id'],now)
                    if job['kind']=='plan_reminder':
                        reminder=c.execute('SELECT * FROM plan_reminders WHERE plan_id=? AND user_id=?',(r['id'],job['user_id'])).fetchone()
                        if not person['reminders_enabled'] or not reminder or reminder['generation']!=payload['generation'] or v['completed'] or (now-datetime.fromisoformat(payload['scheduled_due'])).total_seconds()>90:raise Problem(404,'plan_not_found')
                except Problem:
                    c.execute("UPDATE outbox SET status='cancelled' WHERE id=?",(job['id'],));continue
                if not person['bot_can_message']:
                    c.execute("UPDATE outbox SET status='failed',error='start_bot_required' WHERE id=?",(job['id'],));continue
                try:self.telegram.send(person['id'],self.label(v,person,payload.get('action','reminder')),person['language'],self.url(r['id']))
                except TelegramAPIError as exc:
                    attempts=job['attempts']+1;retry=exc.code not in (400,403) and attempts<8
                    c.execute('UPDATE outbox SET status=?,due=?,attempts=?,error=? WHERE id=?',('pending' if retry else 'failed',stamp(now+timedelta(seconds=max(exc.retry_after,min(3600,15*2**attempts)))),attempts,'telegram_'+str(exc.code),job['id']))
                else:c.execute("UPDATE outbox SET status='sent',error=NULL WHERE id=?",(job['id'],))
