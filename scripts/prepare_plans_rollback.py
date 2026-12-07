"""Offline preparation for running a pre-Plans application against an upgraded DB.

Stop ALL application workers first. Keeps plans and original signing keys intact.
The required checkpoint must be outside the deployed repository and must not exist.
"""
import argparse
import json
from pathlib import Path
import os
import sqlite3
import uuid
from datetime import datetime,timezone


def prepare(database,checkpoint,workers_stopped=False):
    if not workers_stopped:raise ValueError('workers_must_be_stopped')
    source=Path(database);target=Path(checkpoint)
    if not source.is_file():raise ValueError('database_missing')
    fd=os.open(target,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600);os.close(fd)
    with sqlite3.connect(source) as c,sqlite3.connect(target) as copy:
        c.backup(copy)
        if copy.execute('PRAGMA integrity_check').fetchone()[0]!='ok':raise ValueError('checkpoint_invalid')
        c.execute('BEGIN IMMEDIATE')
        c.execute("UPDATE outbox SET status='cancelled',lease_until=NULL WHERE status IN ('pending','sending') AND kind IN ('plan_action','plan_reminder','daily_summary')")
        for user_id,text in c.execute('SELECT id,data FROM users').fetchall():
            prefs=json.loads(text)
            if 'touch_bar' in prefs:prefs['touch_bar']=[v for v in prefs['touch_bar'] if v!='plans']
            prefs['daily_summary_generation']=uuid.uuid4().hex
            prefs['daily_summary_since']=datetime.now(timezone.utc).isoformat(timespec='seconds')
            c.execute('UPDATE users SET data=? WHERE id=?',(json.dumps(prefs,ensure_ascii=False),user_id))
        c.execute("UPDATE plan_jobs SET state='cancelled',generation=?",(uuid.uuid4().hex,))
        c.commit()
    return {'ok':True}


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--database',required=True)
    parser.add_argument('--checkpoint',required=True)
    parser.add_argument('--workers-stopped',action='store_true')
    args=parser.parse_args()
    prepare(args.database,args.checkpoint,args.workers_stopped)
    print('Rollback preparation complete; plans preserved.')

if __name__=='__main__':main()
