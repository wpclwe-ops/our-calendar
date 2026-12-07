"""Plans are independent of events. Every public read and write applies the same ACL."""
from datetime import date, datetime, time, timedelta
from .security import require, Problem
from .service import dump, load, uid
from .recurrence import UTC, zone, local_datetime, stamp, utcnow

FIELDS = {'title','description','language','translations','type','date','time','timezone','fold','owner','completed','reminder','confirm_visibility'}
TYPES = ('none','deadline','scheduled')


def timing(data):
    zone(data['timezone'])
    if data['type'] == 'none':
        data.update(date=None, time=None, fold=None)
        return None
    try:
        day = date.fromisoformat(data['date'])
        require(day.isoformat() == data['date'], 'invalid_plan_date')
        if data.get('time'):
            clock = time.fromisoformat(data['time'])
            require(clock.tzinfo is None and clock.isoformat(timespec='minutes') == data['time'], 'invalid_plan_time')
            return local_datetime(day.isoformat()+'T'+data['time'], data['timezone'], data.get('fold')).astimezone(UTC)
        data.update(time=None, fold=None)
        # Date-only expiry is the start of the next valid local day. Midnight
        # gaps/repeated hours are resolved at the calendar boundary, not by 24h arithmetic.
        from .daily_summary import due_at
        boundary = day + timedelta(days=1)
        for _ in range(3):
            instant = due_at(boundary, '00:00', data['timezone'])
            if instant is not None:return instant
            boundary += timedelta(days=1)
        raise Problem(400, 'invalid_plan_date')
    except (ValueError,TypeError,OverflowError):
        raise Problem(400, 'invalid_plan_date') from None


class Plans:
    def __init__(self, service):self.s=service

    def row(self,c,actor,pid,trash=False):
        cal=self.s.calendar(c,actor)
        row=c.execute('SELECT * FROM plans WHERE id=? AND calendar_id=? AND (owner_id IS NULL OR owner_id=?)', (pid,cal['id'],actor)).fetchone()
        require(row is not None and bool(row['deleted_at'])==trash, 'plan_not_found',404)
        return row

    def data(self,c,row,actor,now=None):
        value=load(row['data']); due=timing(value); now=now or utcnow()
        person=self.s.user(c,actor);tz=zone(person['timezone'])
        display_day=value.get('date');display_time=value.get('time')
        if display_time:
            display_day=due.astimezone(tz).date().isoformat();display_time=due.astimezone(tz).strftime('%H:%M')
        today=now.astimezone(tz).date().isoformat()
        overdue=bool(not value['completed'] and due is not None and now>=due)
        group='completed' if value['completed'] else 'overdue' if overdue else 'none' if due is None else 'today' if display_day==today else 'upcoming'
        reminder=c.execute('SELECT * FROM plan_reminders WHERE plan_id=? AND user_id=?',(row['id'],actor)).fetchone()
        return {**value,'id':row['id'],'revision':row['revision'],'creator_id':row['creator_id'],
                'owner':row['owner_id'] or 'both','deleted_at':row['deleted_at'],
                'due_utc':stamp(due) if due else None,'display_date':display_day,'display_time':display_time,
                'overdue':overdue,'group':group,
                'reminder':({'datetime':reminder['local_time'],'timezone':reminder['timezone'],'fold':reminder['fold']} if reminder else None)}

    def listing(self,actor,day='',owner='',q='',trash=False,c=None):
        if c is None:
            with self.s.db.transaction() as con:return self.listing(actor,day,owner,q,trash,con)
        cal=self.s.calendar(c,actor)
        require(owner in ('','mine','both'),'invalid_owner')
        require(isinstance(q,str) and len(q)<=300,'invalid_request')
        if day:
            try:require(date.fromisoformat(day).isoformat()==day,'invalid_plan_date')
            except (TypeError,ValueError):raise Problem(400,'invalid_plan_date') from None
        result=[];now=utcnow()
        rows=c.execute('SELECT * FROM plans WHERE calendar_id=? AND (owner_id IS NULL OR owner_id=?) AND (deleted_at IS NOT NULL)=?',(cal['id'],actor,int(trash))).fetchall()
        for row in rows:
            if owner=='mine' and row['owner_id']!=actor or owner=='both' and row['owner_id'] is not None:continue
            v=self.data(c,row,actor,now)
            if day and v['display_date']!=day:continue
            texts=[v['title'],v['description'],*v.get('short_titles',{}).values()]
            for tr in v['translations'].values():texts.extend((tr.get('title',''),tr.get('description','')))
            if q.casefold() not in '\n'.join(texts).casefold():continue
            result.append(v)
        order={'overdue':0,'today':1,'upcoming':2,'none':3,'completed':4}
        return sorted(result,key=lambda v:(order[v['group']],v.get('due_utc') or '',v['id']))

    def get(self,actor,pid,trash=False):
        with self.s.db.transaction() as c:return self.data(c,self.row(c,actor,pid,trash),actor)

    def validate(self,data):
        require(set(data['translations'])<={'ru','en'},'invalid_translation')
        for tr in data['translations'].values():
            require(isinstance(tr,dict) and set(tr)<={'title','description','manual'},'invalid_translation')
            require(all(isinstance(tr.get(k,''),str) and len(tr.get(k,''))<=limit for k,limit in (('title',300),('description',20000))),'invalid_translation')
        for key,limit in (('title',300),('description',20000)):
            require(isinstance(data[key],str) and len(data[key])<=limit,'invalid_text')
        data['title']=data['title'].strip();require(bool(data['title']),'invalid_text')
        require(data['language'] in ('ru','en') and data['type'] in TYPES,'invalid_plan_type')
        require(type(data['completed']) is bool,'invalid_request')
        require(data.get('fold') is None or type(data['fold']) is int and data['fold'] in (0,1),'invalid_fold')
        timing(data)

    def cancel(self,c,pid):
        c.execute("UPDATE outbox SET status='cancelled' WHERE kind IN ('plan_action','plan_reminder') AND json_extract(payload,'$.plan_id')=? AND status IN ('pending','sending')",(pid,))

    def queue_text(self,c,pid):
        c.execute("INSERT INTO plan_jobs(plan_id,generation,state,next_at) VALUES(?,?,'pending',?) ON CONFLICT(plan_id) DO UPDATE SET generation=excluded.generation,state='pending',attempts=0,next_at=excluded.next_at,error=NULL",(pid,uid(),stamp()))

    def notice(self,c,row,actor,action):
        if row['owner_id'] is not None:return
        for m in c.execute('SELECT user_id FROM members WHERE calendar_id=? AND active=1',(row['calendar_id'],)).fetchall():
            if m['user_id']!=actor and self.s.user(c,m['user_id']).get('notifications_enabled',True):
                self.s.enqueue(c,row['calendar_id'],m['user_id'],'plan_action',{'plan_id':row['id'],'audience_version':row['audience_version'],'action':action})

    def save(self,actor,changes,pid=None,revision=None,c=None):
        if c is None:
            with self.s.db.transaction() as con:return self.save(actor,changes,pid,revision,con)
        require(isinstance(changes,dict) and set(changes)<=FIELDS,'invalid_plan_fields')
        changes=dict(changes);cal=self.s.calendar(c,actor);person=self.s.user(c,actor)
        old=None;row=None
        if pid:
            row=self.row(c,actor,pid);require(type(revision) is int and row['revision']==revision,'revision_conflict',409)
            old=load(row['data']);data={**old}
        else:
            pid=uid();data={'title':'','description':'','language':person['language'],'translations':{},'short_titles':{},'type':'none','date':None,'time':None,'timezone':person['timezone'],'fold':None,'completed':False,'completed_by':None,'completed_at':None}
        ownership=changes.pop('owner',row['owner_id'] or 'both' if row else 'mine')
        require(ownership in ('mine','both',actor),'invalid_owner')
        owner=None if ownership=='both' else actor
        if row and owner!=row['owner_id']:
            require(row['creator_id']==actor,'plan_author_required',403)
            require(changes.get('confirm_visibility') is True,'visibility_confirmation_required')
        changes.pop('confirm_visibility',None)
        reminder=changes.pop('reminder',...)
        if 'translations' in changes:
            require(isinstance(changes['translations'],dict) and set(changes['translations'])<={'ru','en'} and all(isinstance(v,dict) and set(v)<={'title','description','manual'} for v in changes['translations'].values()),'invalid_translation')
            changes['translations']={**data['translations'],**{lang:{'title':v.get('title',''),'description':v.get('description',''),'manual':True} for lang,v in changes['translations'].items() if isinstance(v,dict)}}
        data.update(changes);self.validate(data)
        text_changed=old is None or any(data[k]!=old[k] for k in ('title','description','language'))
        if text_changed:
            data['short_titles']={};data['translations']={k:v for k,v in data['translations'].items() if v.get('manual')}
        if not old or data['completed']!=old['completed']:
            data['completed_by']=actor if data['completed'] else None;data['completed_at']=stamp() if data['completed'] else None
        audience=(row['audience_version']+int(owner!=row['owner_id'])) if row else 1
        if row:
            c.execute('UPDATE plans SET data=?,owner_id=?,revision=revision+1,audience_version=? WHERE id=?',(dump(data),owner,audience,pid))
        else:
            c.execute('INSERT INTO plans(id,calendar_id,creator_id,owner_id,data) VALUES(?,?,?,?,?)',(pid,cal['id'],actor,owner,dump(data)))
        if row and owner!=row['owner_id']:
            self.cancel(c,pid)
            c.execute('DELETE FROM plan_reminders WHERE plan_id=? AND user_id!=?',(pid,actor))
        if data['type']=='none':c.execute('DELETE FROM plan_reminders WHERE plan_id=?',(pid,))
        elif reminder is not ...:
            if reminder is None:c.execute('DELETE FROM plan_reminders WHERE plan_id=? AND user_id=?',(pid,actor))
            else:
                require(isinstance(reminder,dict) and set(reminder)<={'datetime','timezone','fold'},'invalid_reminder')
                tz=reminder.get('timezone',person['timezone']);instant=local_datetime(reminder.get('datetime'),tz,reminder.get('fold')).astimezone(UTC)
                prior=c.execute('SELECT * FROM plan_reminders WHERE plan_id=? AND user_id=?',(pid,actor)).fetchone()
                if prior and prior['due']==stamp(instant):
                    c.execute('UPDATE plan_reminders SET timezone=?,local_time=?,fold=? WHERE plan_id=? AND user_id=?',(tz,reminder['datetime'],reminder.get('fold'),pid,actor))
                if not prior or prior['due']!=stamp(instant):
                    c.execute('INSERT INTO plan_reminders VALUES(?,?,?,?,?,?,?) ON CONFLICT(plan_id,user_id) DO UPDATE SET due=excluded.due,timezone=excluded.timezone,local_time=excluded.local_time,fold=excluded.fold,generation=excluded.generation',(pid,actor,stamp(instant),tz,reminder['datetime'],reminder.get('fold'),uid()))
                    c.execute("UPDATE outbox SET status='cancelled' WHERE kind='plan_reminder' AND user_id=? AND json_extract(payload,'$.plan_id')=? AND status IN ('pending','sending')",(actor,pid))
        if data['completed'] or data['type']=='none':
            c.execute("UPDATE outbox SET status='cancelled' WHERE kind='plan_reminder' AND json_extract(payload,'$.plan_id')=? AND status IN ('pending','sending')",(pid,))
        fresh=c.execute('SELECT * FROM plans WHERE id=?',(pid,)).fetchone()
        action='created' if not old or row['owner_id'] is not None and owner is None else 'completed' if data['completed'] and not old['completed'] else 'reopened' if old['completed'] and not data['completed'] else 'updated' if any(data[k]!=old[k] for k in ('type','date','time','timezone','fold')) else None
        if action:self.notice(c,fresh,actor,action)
        if text_changed or 'translations' in changes:self.queue_text(c,pid)
        return self.data(c,fresh,actor)

    def delete(self,actor,pid,revision,restore=False,permanent=False):
        with self.s.db.transaction() as c:
            row=self.row(c,actor,pid,restore or permanent)
            require(type(revision) is int and row['revision']==revision,'revision_conflict',409)
            if permanent:
                c.execute('INSERT OR REPLACE INTO plan_tombstones VALUES(?,?,?,?)',(pid,row['calendar_id'],row['creator_id'],row['owner_id']))
                self.cancel(c,pid);c.execute('DELETE FROM plans WHERE id=?',(pid,));return {'ok':True}
            self.cancel(c,pid)
            c.execute('UPDATE plans SET deleted_at=?,revision=revision+1 WHERE id=?',(None if restore else stamp(),pid))
            self.notice(c,row,actor,'restored' if restore else 'deleted')
            if restore:self.queue_text(c,pid)
            return self.data(c,c.execute('SELECT * FROM plans WHERE id=?',(pid,)).fetchone(),actor)

    def maintenance(self):
        with self.s.db.transaction() as c:
            for r in c.execute('SELECT * FROM plans WHERE deleted_at<=?',(stamp(utcnow()-timedelta(days=30)),)).fetchall():
                c.execute('INSERT OR REPLACE INTO plan_tombstones VALUES(?,?,?,?)',(r['id'],r['calendar_id'],r['creator_id'],r['owner_id']))
                self.cancel(c,r['id']);c.execute('DELETE FROM plans WHERE id=?',(r['id'],))
