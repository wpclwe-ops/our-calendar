"""Signed archives do not grant access. Filter before exposing previews or restoring."""
from .plans import Plans
from .security import require
from .service import dump,load

class PlanArchives:
    def __init__(self,service):self.s=service;self.plans=Plans(service)

    def snapshot(self,c,actor,calendar_id):
        rows=c.execute('SELECT * FROM plans WHERE calendar_id=? AND (owner_id IS NULL OR owner_id=?)',(calendar_id,actor)).fetchall()
        return [{'id':r['id'],'creator_id':r['creator_id'],'owner_id':r['owner_id'],'data':load(r['data']),'deleted_at':r['deleted_at'],
                 'reminder':self.plans.data(c,r,actor)['reminder']} for r in rows]

    def validate(self,archive):
        plans=archive.get('plans',[]);pair=(archive['calendar']['first_id'],archive['calendar']['second_id'])
        require(isinstance(plans,list),'invalid_archive')
        seen=set()
        for p in plans:
            require(isinstance(p,dict) and set(p)=={'id','creator_id','owner_id','data','deleted_at','reminder'},'invalid_archive')
            require(isinstance(p['id'],str) and 0<len(p['id'])<=100 and p['id'] not in seen,'invalid_archive');seen.add(p['id'])
            require(p['creator_id'] in pair and (p['owner_id'] is None or p['owner_id']==p['creator_id']),'invalid_archive')
            self.plans.validate(p['data'])
            require(p['data'].get('completed_by') is None or p['data']['completed_by'] in pair,'invalid_archive')
            if p['deleted_at']:
                from datetime import datetime
                require(datetime.fromisoformat(p['deleted_at']).tzinfo is not None,'invalid_archive')

    def eligible(self,c,actor,cal,p):
        if p['owner_id'] not in (None,actor):return False
        current=c.execute('SELECT * FROM plans WHERE id=?',(p['id'],)).fetchone()
        tomb=c.execute('SELECT * FROM plan_tombstones WHERE id=?',(p['id'],)).fetchone()
        for r in (current,tomb):
            if r and (r['calendar_id']!=cal['id'] or r['owner_id'] not in (None,actor) or r['owner_id']!=p['owner_id'] or r['creator_id']!=p['creator_id']):return False
        return True

    def preview(self,c,actor,cal,archive):
        items=[]
        for p in archive.get('plans',[]):
            if not self.eligible(c,actor,cal,p):continue
            row=c.execute('SELECT * FROM plans WHERE id=?',(p['id'],)).fetchone()
            current=self.plans.data(c,row,actor) if row else None
            items.append({**p,'reminder':p['reminder'] if archive.get('plans_actor')==actor else None,'current':current,'revision':row['revision'] if row else None})
        return items

    def apply(self,c,actor,cal,archive,preview,ids):
        require(isinstance(ids,list) and all(isinstance(v,str) for v in ids) and len(ids)==len(set(ids)),'invalid_selection')
        expected={p['id']:p for p in preview.get('plans',[])};archived={p['id']:p for p in archive.get('plans',[])}
        for pid in ids:
            require(pid in expected and pid in archived,'invalid_selection')
            p=archived[pid];require(self.eligible(c,actor,cal,p),'plan_not_found',404)
            row=c.execute('SELECT * FROM plans WHERE id=?',(pid,)).fetchone()
            require((row['revision'] if row else None)==expected[pid]['revision'],'revision_conflict',409)
            self.plans.validate(p['data']);self.plans.cancel(c,pid)
            if row:c.execute('UPDATE plans SET data=?,deleted_at=?,revision=revision+1 WHERE id=?',(dump(p['data']),p['deleted_at'],pid))
            else:c.execute('INSERT INTO plans(id,calendar_id,creator_id,owner_id,data,deleted_at) VALUES(?,?,?,?,?,?)',(pid,cal['id'],p['creator_id'],p['owner_id'],dump(p['data']),p['deleted_at']))
            c.execute('DELETE FROM plan_tombstones WHERE id=?',(pid,))
            # A reminder belongs to the archive's exporting user, never its reader.
            if archive.get('plans_actor')==actor:
                c.execute('DELETE FROM plan_reminders WHERE plan_id=? AND user_id=?',(pid,actor))
                if p['reminder'] and p['data']['type']!='none':
                    from .recurrence import local_datetime,stamp,UTC
                    from .service import uid
                    r=p['reminder'];due=local_datetime(r['datetime'],r['timezone'],r.get('fold')).astimezone(UTC)
                    c.execute('INSERT INTO plan_reminders VALUES(?,?,?,?,?,?,?)',(pid,actor,stamp(due),r['timezone'],r['datetime'],r.get('fold'),uid()))
            self.plans.queue_text(c,pid)
