"""Resolved settings for the isolated LAN stand, not an outbound route."""

import re
from ipaddress import IPv4Address, IPv4Network


_FIXED = dict(extension='1001', ari_bind='127.0.0.1', media_url='ws://127.0.0.1:9001/media',
              app='agrobot', connection='agrobot-media', format='slin16', external_route=False)
_LAN = tuple(map(IPv4Network, ('10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16')))


def validate_stand(config: dict) -> None:
    if type(config) is not dict or config.keys() != _FIXED.keys() | {'sip_bind', 'rtp_bind'}:
        raise ValueError('Incomplete or unexpected stand settings')
    for key, expected in _FIXED.items():
        if type(config[key]) is not type(expected) or config[key] != expected:
            raise ValueError(f'Invalid stand setting: {key}')
    for key in ('sip_bind', 'rtp_bind'):
        if type(config[key]) is not str:
            raise ValueError(key)
        address = IPv4Address(config[key])
        if not any(net.network_address < address < net.broadcast_address for net in _LAN):
            raise ValueError(f'Not a private LAN address: {key}')


def external_media_params(config: dict, session_id: str) -> dict:
    validate_stand(config)
    if type(session_id) is not str or not re.fullmatch(r'[A-Za-z0-9_-]{1,96}', session_id):
        raise ValueError('Invalid media session ID')
    return dict(app=config['app'], external_host=config['connection'], transport='websocket',
                encapsulation='none', direction='both', format=config['format'],
                channelId='media-' + session_id)
