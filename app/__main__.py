import os
import json
import logging
import uvicorn
from .config import Config
from .main import create_app
from .setup import create_setup_app,missing_configuration

# Provider diagnostics use fixed labels/counts, never account or event data.
app_logger=logging.getLogger('app')
app_logger.setLevel(logging.INFO)
handler=logging.StreamHandler()
handler.setFormatter(logging.Formatter('%(levelname)s %(name)s %(message)s'))
app_logger.addHandler(handler)
app_logger.propagate=False

setup_allowed=os.getenv('SETUP_MODE','false').lower()=='true'
is_demo=os.getenv('DEMO_MODE','false').lower()=='true'
if setup_allowed and not is_demo and missing_configuration():
    application=create_setup_app()
else:
    config=Config.env()
    if os.getenv('RELEASE_CHECKPOINT_REQUIRED','false').lower()=='true':
        from .release import release_checkpoint
        try:release_checkpoint(config)
        except Exception as exc:
            from .operator_backup import SnapshotError
            codes={'release_database_missing','release_signing_keys_missing'} | {
                'release_checkpoint_'+stage+'_failed' for stage in (
                    'local_snapshot','pair_validation','deletion_ledger','snapshot_upload',
                    'snapshot_restore','status_record','local_retention')}
            code=str(exc) if isinstance(exc,SnapshotError) and str(exc) in codes else 'release_checkpoint_failed'
            raise SystemExit('Release checkpoint could not be verified; application startup stopped. Code: '+code) from None
        print('Release checkpoint verified before application startup.',flush=True)
    application=create_app(config)
    recovery_mode=os.getenv('SMART_EVENTS_RECOVERY')
    if recovery_mode in ('preview','apply'):
        if recovery_mode == 'apply' and os.getenv('RELEASE_CHECKPOINT_REQUIRED','false').lower() != 'true':
            raise SystemExit('Smart Events recovery requires a verified release checkpoint.')
        from .smart_recovery import recover_smart_events
        summary=recover_smart_events(application.state.service,apply=recovery_mode=='apply')
        print(f'Smart Events recovery {recovery_mode}: {json.dumps(summary, sort_keys=True)}',flush=True)
uvicorn.run(application,host=os.getenv('HOST','0.0.0.0'),port=int(os.getenv('PORT','8000')),log_level='info',access_log=False)
