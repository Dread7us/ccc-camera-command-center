"""Administrator-selected Library backend; no request-supplied destination.

An absent file retains the established local service. A present but invalid file
fails closed: it must never silently reactivate a different catalog coordinator.
This selects routing only, not catalog ownership or a data migration.
"""
import ipaddress
import json
import os
from pathlib import Path
import re
import stat
import urllib.parse

CONFIG = Path('/etc/camera-backend.json')
DEFAULT_ORIGIN = 'http://127.0.0.1:8098'
MAX_CONFIG_BYTES = 4096
PRIVATE_NETWORKS = tuple(ipaddress.ip_network(n) for n in (
    '10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16', 'fc00::/7'))


class ConfigurationError(OSError):
    pass


def validate(value):
    if (not isinstance(value, dict) or set(value) != {'version', 'backendId', 'origin'}
            or type(value['version']) is not int or value['version'] != 1
            or not isinstance(value['backendId'], str)
            or not re.fullmatch(r'[a-z0-9][a-z0-9_-]{0,47}', value['backendId'])):
        raise ConfigurationError('Invalid backend configuration')
    origin = value['origin']
    if (not isinstance(origin, str) or not 1 <= len(origin) <= 256
            or re.search(r'[\s\\?#]', origin)):
        raise ConfigurationError('Invalid backend origin')
    try:
        url = urllib.parse.urlsplit(origin)
        address = ipaddress.ip_address(url.hostname or '')
        port = url.port
        allowed = address.is_loopback or any(address in n for n in PRIVATE_NETWORKS if n.version == address.version)
        if (url.scheme not in ('http', 'https') or not allowed or url.username is not None
                or url.password is not None or url.path not in ('', '/') or url.query
                or url.fragment or '%' in (url.hostname or '') or port is None or not 1 <= port <= 65535):
            raise ValueError()
    except (ValueError, TypeError):
        raise ConfigurationError('Backend must be an explicit private-network HTTP(S) origin') from None
    host = '[' + address.compressed + ']' if address.version == 6 else address.compressed
    return dict(version=1, backendId=value['backendId'], origin=f'{url.scheme}://{host}:{port}')


def _object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ConfigurationError('Duplicate backend setting')
        result[key] = value
    return result


def selection():
    try:
        # O_NOFOLLOW protects the fixed administrator file from symlink swaps.
        if CONFIG.is_symlink():
            raise ConfigurationError('Backend configuration must be a regular file')
        fd = os.open(CONFIG, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) |
                     getattr(os, 'O_CLOEXEC', 0) | getattr(os, 'O_NONBLOCK', 0))
    except FileNotFoundError:
        return dict(version=1, backendId='local', origin=DEFAULT_ORIGIN)
    except OSError as error:
        raise ConfigurationError('Backend configuration is unavailable') from error
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_size > MAX_CONFIG_BYTES
                or (os.name != 'nt' and (info.st_uid != 0 or info.st_mode & 0o022))):
            raise ConfigurationError('Backend configuration has unsafe ownership, mode or size')
        with os.fdopen(fd, 'rb', closefd=False) as stream:
            raw = stream.read(MAX_CONFIG_BYTES + 1)
        if len(raw) > MAX_CONFIG_BYTES:
            raise ConfigurationError('Backend configuration is too large')
        return validate(json.loads(raw, object_pairs_hook=_object))
    except (ValueError, TypeError, UnicodeError) as error:
        raise ConfigurationError('Backend configuration is invalid') from error
    finally:
        os.close(fd)


def origin():
    return selection()['origin']
