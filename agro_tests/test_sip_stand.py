"""21a–b. Synthetic, resolved private settings and shipped Asterisk templates."""
import ipaddress
import re
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit


ROOT = Path(__file__).resolve().parents[1] / 'config' / 'asterisk'
# First test host of the standard RFC 1918 range. No deployment address.
LAN_EXAMPLE = str(next(ipaddress.IPv4Network('10.0.0.0/8').hosts()))
PRIVATE = dict(extension='1001', sip_bind=LAN_EXAMPLE, rtp_bind=LAN_EXAMPLE,
               ari_bind='127.0.0.1', media_url='ws://127.0.0.1:9001/media',
               app='agrobot', connection='agrobot-media', format='slin16',
               external_route=False)


def active(name):
    lines = (ROOT / (name + '.conf')).read_text(encoding='utf-8').splitlines()
    return '\n'.join(part for line in lines if (part := line.split(';', 1)[0].strip()))


class StandTests(unittest.TestCase):
    def test_templates(self):
        sip, dial, http, ari, rtp, ws = map(active, (
            'pjsip', 'extensions', 'http', 'ari', 'rtp', 'websocket_client'))
        self.assertRegex(sip, r'(?m)^\[1001\]')
        for kind in ('endpoint', 'transport', 'auth', 'aor'):
            self.assertRegex(sip, rf'(?mi)^type\s*=\s*{kind}$')
        self.assertRegex(sip, r'(?mi)^bind\s*=')
        self.assertRegex(http, r'(?mi)^bindaddr\s*=')
        for component in (ari, http):
            self.assertRegex(component, r'(?mi)^enabled\s*=\s*(yes|true|1)$')
        for component in (ari, sip):
            for secret in re.findall(r'(?mi)^(?:password|md5_cred|secret)\s*=\s*(.+)$', component):
                self.assertRegex(secret, r'^(?:\$\{|@|<|\{\{|__)')
        start, end = [int(re.search(rf'(?mi)^rtp{key}\s*=\s*(\d+)$', rtp)[1])
                      for key in ('start', 'end')]
        self.assertTrue(0 < start < end <= 65535)
        self.assertNotRegex(sip + '\n' + dial, r'(?i)\bregistration\b|\btrunk\b|\bDial\s*\(|=>\s*[_+]')
        routes = re.findall(r'(?mi)^exten\s*=>\s*(\d+)\s*,(.*?)(?=^exten\s*=>|\Z)',
                            dial, re.S)
        echo = {number for number, body in routes if re.search(r'(?i)\bEcho\s*\(', body)}
        robot = {number for number, body in routes if re.search(r'(?i)\bStasis\s*\(\s*agrobot\s*[,)]', body)}
        self.assertTrue(echo and robot and echo.isdisjoint(robot), routes)
        self.assertIn('[agrobot-media]', ws)
        self.assertRegex(ws, r'(?mi)^protocols\s*=\s*media$')
        uri = urlsplit(re.search(r'(?mi)^uri\s*=\s*(\S+)', ws)[1])
        self.assertIn(uri.scheme, ('ws', 'wss'))
        self.assertIsNone(uri.username)
        self.assertNotIn('/ari/events', uri.path)
        for host in [uri.hostname] + re.findall(
                r'(?mi)^(?:bind|bindaddr|media_address|rtpbindaddr)\s*=\s*([^:\s]+)',
                '\n'.join((sip, http, rtp))):
            with self.subTest(host=host):
                ip = ipaddress.ip_address(host)
                self.assertTrue(ip.is_private and not ip.is_unspecified and not ip.is_multicast)

    def test_external_media(self):
        from agrobot.sip_stand import external_media_params, validate_stand
        config = PRIVATE.copy()
        self.assertIsNone(validate_stand(config))
        channels = set()
        for session in ('qa-A', 'qa-B'):
            params = external_media_params(config, session)
            for key, expected in dict(app=config['app'], external_host=config['connection'],
                                      transport='websocket', encapsulation='none',
                                      direction='both', format='slin16').items():
                self.assertEqual(params[key], expected)
            self.assertIn(session, str(params))
            self.assertNotIn('+1001', str(params))
            self.assertTrue(params['channelId'])
            channels.add(params['channelId'])
        self.assertEqual(len(channels), 2)
        self.assertEqual(config, PRIVATE)

    def test_reject_unsafe_settings(self):
        from agrobot.sip_stand import external_media_params, validate_stand
        hosts = ('8.8.8.8', '0.0.0.0', '::', '::ffff:8.8.8.8')
        cases = dict(sip_bind=hosts, rtp_bind=hosts, ari_bind=hosts,
                     media_url=('ws://8.8.8.8/media', 'ws://0.0.0.0/media',
                                'ws://127.0.0.1@8.8.8.8/media', 'ws://[::]/media'),
                     extension=('+79990000001',), external_route=(True,), format=('ulaw', 'L16'))
        with patch('socket.socket.connect', side_effect=AssertionError('unexpected I/O')) as connect:
            for field, variants in cases.items():
                for value in variants:
                    for fn, args in ((validate_stand, ()), (external_media_params, ('qa-A',))):
                        with self.subTest(field=field, value=value, function=fn.__name__):
                            config = {**PRIVATE, field: value}
                            with self.assertRaises(ValueError):
                                fn(config, *args)
                            fn(PRIVATE.copy(), *args)
            connect.assert_not_called()
