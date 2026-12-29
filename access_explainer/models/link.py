"""Read which record an Odoo address points to. The address is only parsed as
text: it is never opened."""
import re
from urllib.parse import parse_qsl, urlsplit

NUMBER = re.compile(r'\d{1,18}')


def parse_link(text):
    """ Return ``(kind, value, record_id)``.

    ``kind`` says what ``value`` is: ``'model'`` (a technical name),
    ``'action'`` (the id or external id of an action), ``'path'`` (the short
    name of an action, like ``sales``), or ``None`` when there is nothing to go by.
    ``record_id`` is an integer, or ``False``.
    """
    nothing = (None, False, False)
    text = (text or '').strip()
    if not text:
        return nothing
    if NUMBER.fullmatch(text):
        return None, False, int(text)
    try:
        url = urlsplit(text)
    except ValueError:
        return nothing

    # /mail/view?model=..&res_id=.. (links in emails) and the older
    # /web#id=..&model=.. addresses
    for part in (url.query, url.fragment):
        values = dict(parse_qsl(part))
        record_id = values.get('res_id') or values.get('id') or ''
        record_id = int(record_id) if NUMBER.fullmatch(record_id) else False
        if values.get('model'):
            return 'model', values['model'], record_id
        if values.get('action') and record_id:
            return 'action', values['action'], record_id

    # /odoo/<app or model>/<number>/<app or model>/<number>
    parts = [part for part in url.path.split('/') if part]
    if not parts or parts[0] not in ('odoo', 'scoped_app'):
        return nothing
    parts = parts[1:]
    record_id = False
    if parts and NUMBER.fullmatch(parts[-1]):
        record_id = int(parts.pop())
    elif parts and parts[-1] == 'new':
        parts.pop()
    if not parts or NUMBER.fullmatch(parts[-1]):
        return None, False, record_id
    name = parts[-1]
    if name.startswith('action-'):
        return 'action', name[len('action-'):], record_id
    if name.startswith('m-'):
        return 'model', name[2:], record_id
    if '.' in name:
        return 'model', name, record_id
    return 'path', name, record_id
