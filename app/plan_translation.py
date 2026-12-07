"""Plan text processing has no shared statistics, memory rules or cache entries."""
from datetime import timedelta
from .plans import Plans
from .service import dump,load
from .recurrence import stamp,utcnow
from .smart_events import preferences,validate_result
from .ai_client import OpenAIClient
from .translation import LibreTranslate

class PlanTranslations:
    def __init__(self,service,transport=None):self.s=service;self.plans=Plans(service);self.transport=transport

    def consent(self,c,row):
        people=[row['owner_id']] if row['owner_id'] else [r['user_id'] for r in c.execute('SELECT user_id FROM members WHERE calendar_id=?',(row['calendar_id'],))]
        prefs=[]
        for person in people:
            active=c.execute('SELECT active FROM members WHERE user_id=? AND calendar_id=?',(person,row['calendar_id'])).fetchone()
            if not active or not active['active']:return None
            p=preferences(self.s.user(c,person))
            if not p['consent'] or not p['include_internal']:return None
            prefs.append(p)
        return {'translate':all(p['translate'] for p in prefs),'titles':all(p['titles'] for p in prefs)} if prefs else None

    def request(self,actor,pid):
        with self.s.db.transaction() as c:
            row=self.plans.row(c,actor,pid)
            from .security import require
            require(self.consent(c,row),'smart_consent_required',403)
            require(bool(self.s.config.openai_api_key or self.s.config.translation_url),'translation_not_configured',503)
            self.plans.queue_text(c,pid)
        return {'queued':True}

    def process(self):
        cfg=self.s.config
        if not (cfg.openai_api_key or cfg.translation_url):return
        with self.s.db.transaction() as c:
            job=c.execute("SELECT j.*,p.calendar_id FROM plan_jobs j JOIN plans p ON p.id=j.plan_id JOIN calendars ca ON ca.id=p.calendar_id WHERE j.state='pending' AND j.next_at<=? AND p.deleted_at IS NULL AND ca.state='active' LIMIT 1",(stamp(),)).fetchone()
            if not job:return
            row=c.execute('SELECT * FROM plans WHERE id=?',(job['plan_id'],)).fetchone();settings=self.consent(c,row)
            if not settings:
                c.execute("UPDATE plan_jobs SET state='cancelled' WHERE plan_id=?",(row['id'],));return
            source=load(row['data']);generation=job['generation'];revision=row['revision'];audience=row['audience_version']
        payload={'title':source['title'],'description':source['description'],'owner':'both' if row['owner_id'] is None else 'owner_A','categories':[],'confirmed_rules':[],'related_examples':[]}
        try:
            if cfg.openai_api_key:
                result,_=(self.transport or OpenAIClient(cfg)).process(payload);result=validate_result(result,payload)
            else:
                transport=self.transport or LibreTranslate(cfg)
                result={'translations':{},'short_titles':{}}
                for lang in ('ru','en'):
                    values=transport.translate([source['title'],source['description']],lang)
                    result['translations'][lang]=dict(zip(('title','description'),values))
            with self.s.db.transaction() as c:
                fresh=c.execute('SELECT * FROM plans WHERE id=?',(row['id'],)).fetchone();current=c.execute('SELECT * FROM plan_jobs WHERE plan_id=?',(row['id'],)).fetchone()
                cal=c.execute('SELECT state FROM calendars WHERE id=?',(row['calendar_id'],)).fetchone()
                if not fresh or fresh['deleted_at'] or not current or current['generation']!=generation or fresh['revision']!=revision or fresh['audience_version']!=audience or not cal or cal['state']!='active' or self.consent(c,fresh)!=settings:return
                data=load(fresh['data'])
                if settings['translate']:
                    data['translations']={**result['translations'],**{l:v for l,v in data['translations'].items() if v.get('manual')}}
                if settings['titles']:data['short_titles']={l:v for l,v in result.get('short_titles',{}).items() if v and result.get('short_confidence',{}).get(l,0)>=.9}
                c.execute('UPDATE plans SET data=? WHERE id=?',(dump(data),row['id']))
                c.execute("UPDATE plan_jobs SET state='ready',error=NULL WHERE plan_id=? AND generation=?",(row['id'],generation))
        except Exception:
            # Never log private text, processor exceptions or change global status.
            with self.s.db.transaction() as c:
                attempts=job['attempts']+1
                c.execute('UPDATE plan_jobs SET state=?,attempts=?,error=?,next_at=? WHERE plan_id=? AND generation=?',('failed' if attempts>=4 else 'pending',attempts,'translation_failed',stamp(utcnow()+timedelta(seconds=30*2**attempts)),row['id'],generation))
