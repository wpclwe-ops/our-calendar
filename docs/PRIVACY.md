# Хранение и обработка данных Our Calendar

Техническое описание версии 0.3.0, 16 октября 2026. Не заменяет оформленную оператором политику конфиденциальности для публичного запуска.

- Сервер хранит Telegram ID и имя, состав неизменяемой пары, активность участия, персональные настройки, согласие на сообщения, события, категории, переводы, исключения серий и фоновые задания.
- Все события общего календаря доступны обоим активным участникам. Признак «Мне / Партнёру / Обоим» не ограничивает видимость.
- Рабочая БД находится на постоянном диске Railway в европейском регионе. Служебные копии шифруются до отправки в отдельный приватный S3 bucket в ams, создаются ежедневно и хранятся 7 дней. Во время сбоя хранилища очистка может задержаться. Доступ к инфраструктуре оператора остаётся отдельной доверенной границей.
- Текст для перевода обрабатывает приватный LibreTranslate в этом же проекте. Telegram получает текст отправляемых ботом уведомлений и напоминаний. Google/iCloud в этой версии не подключены.
- События в корзине окончательно очищаются через 30 дней либо раньше по явной команде участника. Полное удаление календаря требует согласия обоих и 30-дневного ожидания. При отмене календарь сохраняется. После срока удаляются календарь, события, категории, связи участия и связанные фоновые данные. Профиль Telegram и настройки доставки не являются самим календарём и в текущей версии сохраняются для входа и служебных запросов восстановления; отдельного экрана удаления профиля пока нет.
- Удалённые записи могут оставаться в ранее созданных зашифрованных служебных копиях до их ротации. Окончательное удаление подтверждается отдельным зашифрованным журналом вне рабочей БД. Аварийное восстановление требует актуальный журнал и исключает ранее удалённые календари из старой служебной копии. Журнал содержит только ID календаря и время удаления и сохраняется для соблюдения удаления. Пользовательское восстановление после полного удаления допускается только по подписанному ZIP исходной пары и новому согласию обоих.
- Пользовательский ZIP не содержит паролей и токенов; файл не зашифрован. Пользователь сам отвечает за доступ к скачанному файлу. Сервер не может удалить скачанные ZIP/ICS и уже отправленные Telegram-сообщения.
- `/health`, мониторинг и журналы обслуживания не должны содержать событий, имён или секретов. Завершённые/неуспешные задания отправки очищаются через 30 дней; предпросмотры ZIP истекают через 15 минут. Технические ключи проверки подписей сохраняются для проверки старых архивов.

До публичного запуска оператор должен зафиксировать контакт ответственного лица, юридические основания обработки и процедуру запросов на удаление профиля. Эти организационные действия не подменяются техническими тестами.

## Optional Smart Events / OpenAI

Smart Events is off until the appropriate participant consents. Processing sends
an event's title/description, pseudonymous owner label and needed existing
category names/IDs to OpenAI. Provider credentials, Telegram IDs, private
unimported selections and the complete calendar are not sent. Internal shared
events require both participants' explicit opt-in. An event can be excluded.
Revoking consent stops future processing and prevents an in-flight result from
being applied; it cannot recall a request already transmitted.

Requests use store=false, which is not a zero-retention guarantee. OpenAI API data
is not used for training by default; applicable abuse-monitoring and prompt-cache
retention can still apply. See https://developers.openai.com/api/docs/guides/your-data.
Local result caches expire after 30 days and are removed with the logical calendar.
Manual corrections and source originals remain part of shared event data and
signed backups. Restoring a backup never restores permission to send data to AI.


## Plans (0.12.0)

Plans have actual access restrictions, unlike event ownership labels. Private
plans are visible only to their owner; shared plans to both active members.
Search, trash, direct links, archive previews, reminders and daily summary parts
use the same server ACL. Only the original creator can change plan visibility.
Already received shared text cannot be recalled from messages or downloaded ZIPs.

A user's ZIP includes shared plans and their own private plans, never their
partner's private plans. Infrastructure snapshots remain encrypted operator-only
backups and contain the full database. Private plan text processing requires its
owner's consent; shared text requires both participants' consent. Processing is
separate from shared event statistics/cache/memory and does not send categories.
No plans or their processing state are exported to Google, iCloud or ICS.
Details and retention/restore behavior: [PLANS.md](PLANS.md).
