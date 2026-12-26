"""Client address behind a reverse proxy.

X-Forwarded-For is ignored unless the connection comes from an address listed in
CTRLSPACE_TRUSTED_PROXIES. With the list empty (the default) nothing changes.
"""
import ipaddress
import logging

log = logging.getLogger(__name__)


def _address(text):
    try:
        a = ipaddress.ip_address(text.strip())
    except ValueError:
        return None
    return getattr(a, 'ipv4_mapped', None) or a


def parse_trusted(text):
    """Comma separated proxy addresses, or small ranges. Raises at startup on anything unsafe or
    unclear, so a bad value can never be half applied."""
    def bad(why):
        raise RuntimeError(f'CTRLSPACE_TRUSTED_PROXIES: {why}')

    items = [i.strip() for i in (text or '').split(',') if i.strip()]
    if not items and (text or '').strip():
        bad(f'no address in {text!r}')
    nets = []
    for item in items:
        try:
            net = ipaddress.ip_network(item)
        except ValueError:
            bad(f'not an IP address or range: {item!r}')
        if net.prefixlen < (24 if net.version == 4 else 120):
            bad(f'{item!r} is too wide; list the address of your proxy (at most /24, or /120 for IPv6)')
        first = net.network_address
        if first.is_unspecified or first.is_multicast or getattr(first, 'ipv4_mapped', None):
            bad(f'{item!r} can never be the address of a proxy')
        nets.append(net)
    return nets


class TrustedProxy:
    """Always installed. With no trusted proxy it changes nothing and only warns."""

    def __init__(self, wsgi_app, trusted):
        self.wsgi_app, self.trusted, self._warned = wsgi_app, trusted, set()

    def _is_proxy(self, a):
        return a is not None and any(a in net for net in self.trusted)

    def _warn(self, key, text, *args):
        if key not in self._warned:       # once per process: a visitor must not be able to flood the log
            self._warned.add(key)
            log.warning(text, *args)

    def __call__(self, environ, start_response):
        peer = _address(environ.get('REMOTE_ADDR', ''))
        forwarded = environ.get('HTTP_X_FORWARDED_FOR', '')
        if self._is_proxy(peer):
            # Each proxy appends the address it received from, so read from the right.
            # Everything left of the first non-proxy address was written by the client.
            for entry in reversed(forwarded.split(',')):
                a = _address(entry)
                if a is None:
                    self._warn('missing', 'A request from the trusted proxy %s had no usable X-Forwarded-For. '
                               'If visitors reach the app through it, fix the proxy now: until then they share '
                               'rate limits and may be able to fake their address.', peer)
                    break
                if not self._is_proxy(a):
                    environ['REMOTE_ADDR'] = str(a)
                    break
        elif forwarded and self.trusted:
            self._warn('unlisted', 'Ignored X-Forwarded-For from %s, which is not in CTRLSPACE_TRUSTED_PROXIES. '
                       'If that is your proxy, the setting is wrong.', peer)
        elif forwarded and peer and (peer.is_loopback or peer.is_private):
            self._warn('unset', 'Requests arrive through a proxy (%s) but CTRLSPACE_TRUSTED_PROXIES is not set, '
                       'so all visitors share one set of rate limits.', peer)
        return self.wsgi_app(environ, start_response)


def limit_key(addr):
    """Rate-limit key. One IPv6 connection usually holds a whole /64, so count it once."""
    a = _address(addr or '')
    if a is None:
        return addr or 'unknown'
    return str(ipaddress.ip_network(f'{a}/64', strict=False)) if a.version == 6 else str(a)
