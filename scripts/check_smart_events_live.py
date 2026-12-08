"""Smoke-test the configured OpenAI model using synthetic events and disposable SQLite."""
import json
import logging
import os
from pathlib import Path
import tempfile

from app.config import Config
from app.db import Database
from app.service import Service
from app.smart_events import SmartEvents


def check(directory):
    config = Config(
        demo=True, telegram_owner_id=1, telegram_partner_id=2,
        database=str(directory/'calendar.sqlite3'),
        openai_api_key=os.environ['OPENAI_API_KEY'],
        openai_model=os.getenv('OPENAI_MODEL', Config.openai_model),
        openai_max_output_tokens=int(os.getenv('OPENAI_MAX_OUTPUT_TOKENS', Config.openai_max_output_tokens)),
    )
    if not config.openai_api_key.strip():
        raise SystemExit('Smart Events live check requires the configured OpenAI key.')
    service = Service(Database(config.database), config)
    with service.db.transaction() as connection:
        for actor in (1, 2):
            service.ensure_user(connection, {'id': actor, 'first_name': 'Synthetic', 'language_code': 'en'})
    service.create_calendar('1')
    service.join('2', service.invite('1')['token'])
    for actor in ('1', '2'):
        service.settings(actor, {'smart_events': {'consent': True, 'include_internal': True, 'mode': 'auto'}})
    beauty = service.save_category('1', {'name': 'Beauty', 'color': '#a12345',
                                       'description': 'Manicure, gel nail polish and other salon treatments.'})
    manual = service.save_category('1', {'name': 'Travel', 'color': '#b23456',
                                        'description': 'Flights, train journeys and other transport.'})
    worker = SmartEvents(service)
    first_title = 'Potwierdzenie rezerwacji: manicure hybrydowy i zdjęcie lakieru · Studio Przykład'
    first = service.save_event('1', {
        'title': first_title, 'description': 'Wizyta w salonie o 14:30.',
        'start': '2030-01-02T10:00', 'end': '2030-01-02T11:00', 'timezone': 'Europe/Warsaw',
    })
    worker.process()
    data = service.get_event('1', first['id'])
    first_checks = {
        'ready': data['smart_status']['state'] == 'ready',
        'original': data['title'] == first_title and data['description'] == first['description'],
        'translations': all(data['translations'].get(lang, {}).get('title') for lang in ('ru', 'en'))
            and data['translations'].get('en', {}).get('title') != first_title,
        'short_titles': all(data['smart']['short_titles'].get(lang) for lang in ('ru', 'en')),
        'category': data['category_id'] == beauty['id'],
    }
    print(json.dumps({'scenario': 'synthetic_polish_event', 'checks': first_checks,
                      'state': data['smart_status']}, sort_keys=True), flush=True)
    for actor in ('1', '2'):
        service.settings(actor, {'smart_events': {'titles': False}})
    second_title = 'Potwierdzenie rezerwacji: manicure i pielęgnacja paznokci'
    second = service.save_event('1', {
        'title': second_title, 'description': 'Wizyta w salonie kosmetycznym.',
        'start': '2030-01-03T10:00', 'end': '2030-01-03T11:00', 'timezone': 'Europe/Warsaw',
        'category_id': manual['id'], 'translations': {'en': {'title': 'Manually written title'}},
    })
    worker.process()
    data = service.get_event('1', second['id'])
    second_checks = {
        'ready': data['smart_status']['state'] == 'ready',
        'original': data['title'] == second_title,
        'manual_translation': data['translations'].get('en', {}).get('title') == 'Manually written title',
        'other_translation': bool(data['translations'].get('ru', {}).get('title')),
        'manual_category': data['category_id'] == manual['id'],
        'titles_disabled': not data['smart']['short_titles'],
    }
    print(json.dumps({'scenario': 'synthetic_manual_fields', 'checks': second_checks,
                      'state': data['smart_status']}, sort_keys=True), flush=True)
    with service.db.transaction() as connection:
        verified_usage = sum(bool(json.loads(row['usage']).get('output_tokens')) for row in connection.execute(
            "SELECT usage FROM smart_usage WHERE state='completed' AND usage IS NOT NULL"))
    print(json.dumps({'model': config.openai_model, 'jobs_with_live_token_usage': verified_usage}), flush=True)
    return all(first_checks.values()) and all(second_checks.values()) and verified_usage == 2


if __name__ == '__main__':
    logging.basicConfig(level=logging.INFO)
    with tempfile.TemporaryDirectory() as tmp:
        if not check(Path(tmp)):
            raise SystemExit('Smart Events live check failed.')
    print('Smart Events live check passed.', flush=True)
