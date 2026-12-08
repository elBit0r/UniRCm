"""Validation shared by the connection editor, vault and private Web session."""
from PyQt6.QtCore import QUrl


def web_url(value):
    if not isinstance(value, str):
        raise ValueError('Enter an HTTP or HTTPS URL without embedded credentials.')
    url = QUrl(value, QUrl.ParsingMode.StrictMode)
    if (not url.isValid() or url.scheme() not in ('http', 'https') or not url.host()
            or '@' in url.authority() or url.port(443) == 0):
        raise ValueError('Enter an HTTP or HTTPS URL without embedded credentials.')
    return url


def origin(url):
    return url.scheme(), url.host(), url.port(443 if url.scheme() == 'https' else 80)


def allows_web_autofill(target, options):
    return target.scheme() == 'https' or (target.scheme() == 'http' and options.get('allow_http_autofill') is True)


def validate_web_options(options):
    if not isinstance(options, dict) or set(options) - {'url', 'login', 'allow_http_autofill'}:
        raise ValueError('Invalid Web connection settings.')
    target = web_url(options.get('url'))
    allow_http = options.get('allow_http_autofill', False)
    if type(allow_http) is not bool or (allow_http and target.scheme() != 'http'):
        raise ValueError('Unencrypted autofill can only be enabled for an HTTP connection.')
    login = options.get('login')
    if login is None:
        return
    if not isinstance(login, dict) or set(login) != {'url', 'username', 'password', 'action'}:
        raise ValueError('Invalid Web login settings.')
    page = web_url(login['url'])
    if not allows_web_autofill(target, options) or origin(page) != origin(target):
        raise ValueError('Web autofill requires the configured origin and permission to use its protocol.')
    for field in ('username', 'password'):
        descriptor = login[field]
        if not isinstance(descriptor, (list, tuple)) or len(descriptor) != 3:
            raise ValueError('Invalid Web login field.')
        key, value, kind = descriptor
        if (key not in ('id', 'name') or not isinstance(value, str) or not 1 <= len(value) <= 256
                or kind not in (('password',) if field == 'password' else ('text', 'email', 'tel', 'number'))):
            raise ValueError('Invalid Web login field.')
    action = login['action']
    if action is not None and origin(web_url(action)) != origin(page):
        raise ValueError('The login form must submit to the configured Web origin.')
