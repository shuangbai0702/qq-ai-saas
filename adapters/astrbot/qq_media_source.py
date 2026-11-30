"""Pure URL contract for media supplied by the QQ protocol."""
from urllib.parse import urlsplit


def qq_media_url(value):
    if not isinstance(value, str) or len(value) > 8192:return False
    try:
        u = urlsplit(value)
        host = (u.hostname or '').lower()
        return (u.scheme in ('http', 'https') and not u.username and not u.password
                and u.port in (None, 80, 443)
                and any(host == suffix or host.endswith('.' + suffix)
                        for suffix in ('qq.com', 'qq.com.cn', 'qpic.cn', 'gtimg.cn')))
    except ValueError:return False
