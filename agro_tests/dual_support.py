"""Synthetic-only settings for system tests. No production credentials."""
from agrobot.dual import TIMEOUT


def synthetic(owner, campaign, key=None, *, extra=(), purposes=None, timeout=None, required=(), shadow=()):
    ops = {}
    for op, seconds in TIMEOUT.items():
        if purposes is not None and op not in purposes:
            continue
        fields = ['description', 'role', 'style', 'language'] if op == 'profile_draft' else sorted(set([
            'goal', 'role', 'style', 'instructions', 'purpose', 'stage', 'text', 'availability', 'in_meeting',
            'offers.product', 'offers.volume', 'offers.price', 'offers.vat', 'offers.quality', 'offers.shipment',
            'offers.crop', 'offers.shipping', 'offers.grade', 'offers.unit', 'offers.currency', 'reply', *extra]))
        ops[op] = dict(enabled=True, fields=fields, limit=500, retention_hours=2, recipient='deepseek',
                       required=op in required, shadow=op in shadow, timeout=timeout or seconds)
    return dict(owner=owner, mode='CLOUD_SYNTHETIC', synthetic=True, api_key=key,
                operations=ops, campaigns={campaign: {k: v.copy() for k, v in ops.items() if k != 'profile_draft'}})
