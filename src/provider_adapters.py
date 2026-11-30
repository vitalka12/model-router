"""Offline provider configuration validation; no network execution."""
import ipaddress
import re
from urllib.parse import urlsplit

VALID_PROTOCOLS = frozenset({'builtin','openai_compatible','openai_responses','anthropic_messages','google_gemini','ollama'})
class AdapterConfigurationError(ValueError): pass

def validate_endpoint(protocol, base_url, *, allow_local=False):
    if protocol not in VALID_PROTOCOLS:
        raise AdapterConfigurationError('unsupported protocol')
    if protocol == 'builtin':
        if base_url is not None: raise AdapterConfigurationError('builtin must not have endpoint')
        return None
    if not isinstance(base_url,str) or not base_url or any(ord(c)<33 or ord(c)>126 for c in base_url) or '\\' in base_url:
        raise AdapterConfigurationError('invalid endpoint')
    try:
        u=urlsplit(base_url); host=u.hostname; port=u.port
    except ValueError as e: raise AdapterConfigurationError('invalid endpoint') from e
    if not host or port == 0 or u.username is not None or u.password is not None or u.query or u.fragment or '%' in u.netloc:
        raise AdapterConfigurationError('invalid endpoint components')
    if protocol=='ollama' and allow_local is True and host in ('localhost','127.0.0.1','::1') and u.scheme in ('http','https'):
        return base_url
    if u.scheme!='https': raise AdapterConfigurationError('HTTPS required')
    try: ip=ipaddress.ip_address(host)
    except ValueError:
        if not re.fullmatch(r'(?:[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?\.)+[a-zA-Z][a-zA-Z0-9-]{1,62}',host) or host.lower().endswith(('.local','.internal','.localhost','.test','.invalid')):
            raise AdapterConfigurationError('public DNS name required')
    else:
        if not ip.is_global or ip.is_multicast or ip.is_reserved:
            raise AdapterConfigurationError('nonpublic address')
    return base_url
