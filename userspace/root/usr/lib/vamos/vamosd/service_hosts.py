"""The selected Asius API host. It serves the relay, registration, navigation and TURN."""
from urllib.parse import urlsplit

from vamos.vamosd.settings import Settings

DISABLED = 'Asius API is disabled. Use Bluetooth or select an API server in the app.'


def service_host(value: str, scheme: str) -> str:
  if not isinstance(value, str):
    raise ValueError('Invalid service URL')
  text = value.strip()
  if not text:
    return ''
  scheme = scheme.lower()
  if any(ord(c) < 0x20 or ord(c) == 0x7f or c.isspace() or c in '\\?#' for c in text):
    raise ValueError('Use a secure service URL without a path or credentials')
  url = urlsplit(text)
  try:
    port = url.port
  except ValueError as error:
    raise ValueError('Use a secure service URL without a path or credentials') from error
  if (url.scheme != scheme or not url.hostname or url.username is not None or url.password is not None
      or url.path not in ('', '/') or (port is not None and not 1 <= port <= 65535)):
    raise ValueError('Use a secure service URL without a path or credentials')
  host = url.hostname.lower()
  if ':' in host:
    host = f'[{host}]'
  default_port = {'https': 443, 'http': 80}.get(scheme)
  if port is not None and port != default_port:
    return f'{scheme}://{host}:{port}'
  return f'{scheme}://{host}'


def api_origin(params=None) -> str:
  params = params if params is not None else Settings()
  origin = service_host(params.get('ApiHost', return_default=True) or '', 'https')
  if not origin:
    raise RuntimeError(DISABLED)
  return origin


def relay_url(origin: str) -> str:
  origin = service_host(origin, 'https')
  if not origin:
    raise ValueError('API URL must use https://')
  return 'wss://' + origin.removeprefix('https://')
