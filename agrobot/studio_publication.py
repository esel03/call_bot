"""Проверка закреплённой публикации. Не зависит от загрузки речевых моделей."""
from . import publication
from .api_campaigns import Conflict, version


def _publish_state(service, cid, expected):
    with service.db() as db:
        return _published_view(service, cid, expected, db)


def _published_view(service, cid, expected, db):
    """Сверка внутри уже открытого снимка, без повторного запуска миграций."""
    draft = service.campaign(cid, db)
    version(draft['published_version'], expected)
    if not expected:
        raise Conflict('config_version: сначала опубликуйте кампанию')
    view = publication.current_view(db, service.owner, cid)
    versions = publication.kb_pair(db, service.owner, view['manager_id'], cid)
    if publication.check_publication(db, service.owner, view, versions, service.live(db, draft, published=True)):
        raise Conflict('config_version: изменились права или справочники. Повторите публикацию')
    # A description edited in another tab cannot switch a running call's channel rules.
    if db.execute('''SELECT 1 FROM dual_profile_pins WHERE owner=? AND manager=? AND revision=?''',
                  (service.owner, view['manager_id'], view['manager_version'])).fetchone():
        view['profile_assisted'] = True
    return dict(view, template=draft['template'], kb_versions=versions)
