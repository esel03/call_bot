"""Pure second-circuit validation and address-based merge shared by both transports."""
from copy import deepcopy
from datetime import datetime
import json
from zoneinfo import ZoneInfo

from agrobot.collection import _YES
from agrobot.field_values import canonical, render_readback
from agrobot.field_values import field_spec, needs_spoken, verify_quote
from agrobot.schema import _valid_scalar, validate_card
from integration.contracts import DialogueCapture
from integration.postcall_models import ExtractionProposal


def same(left, right):
    return json.dumps(left, sort_keys=True, allow_nan=False) == json.dumps(right, sort_keys=True, allow_nan=False)


def _address_row(card, address):
    if address.table_key is None:
        return card
    return next((row for row in card.get(address.table_key, []) or [] if row['item_id'] == address.item_id), None)


def _address_value(card, address):
    row = _address_row(card, address)
    return row.get(address.field_key) if row is not None else None


def _put(card, address, value):
    row = _address_row(card, address)
    if row is None:
        row = {'item_id': address.item_id}
        if card.get(address.table_key) is None:
            card[address.table_key] = []
        card[address.table_key].append(row)
    row[address.field_key] = value


def full_card(schema, card):
    """Materialize unknown scalar cells while retaining the legacy schema validator."""
    result = validate_card(schema, card)['card']
    for spec in schema['fields']:
        if spec['type'] != 'array<object>':
            result.setdefault(spec['key'], None)
            continue
        rows = result.get(spec['key']) or []
        for row in rows:
            for field in spec['fields']:
                row.setdefault(field['key'], None)
        result[spec['key']] = rows
    return result


def verified_evidence(capture: DialogueCapture):
    """Resolve exact transcript spans and transport delivery in the closed capture."""
    refs = {e.evidence_id: e for e in capture.evidence}
    transcripts = {t.transcript_ref: t for t in capture.transcripts}
    if len(transcripts) != len(capture.transcripts):
        raise ValueError('duplicate transcript references')
    response = {(s.response_id, s.playback_epoch): s for s in capture.speech}
    deliveries = {(p.response_id, p.playback_epoch, p.evidence_ref or f'transport:{p.response_id}'): p for p in capture.playback
                  if p.status == 'delivered'}
    receipts = {r.receipt_id: r for r in capture.tool_receipts}
    valid = {}
    for key, ref in refs.items():
        if ref.kind == 'transcript_quote':
            t = transcripts.get(ref.transcript_ref)
            if (t is None or t.turn_id != ref.turn_id or ref.end_char > len(t.text)
                    or t.text[ref.start_char:ref.end_char] != ref.quote):
                continue
        elif ref.kind == 'speech_delivery':
            speech = response.get((ref.response_id, ref.playback_epoch))
            delivery = deliveries.get((ref.response_id, ref.playback_epoch, ref.evidence_ref))
            if speech is None or delivery is None or delivery.delivered_text != speech.text:
                continue
        elif ref.kind == 'tool_receipt':
            receipt = receipts.get(ref.receipt_id)
            if receipt is None or receipt.tool_call_id != ref.tool_call_id or receipt.outcome != 'succeeded':
                continue
        # All other refs are trusted only in already confirmed live observations,
        # and cannot authorize a new proposal or substitute for spoken proof.
        valid[key] = ref
    return valid


def _proof(spec, observation, refs, capture, started_at, zone):
    quoted = [ref for ref in refs if ref.kind == 'transcript_quote']
    matched = []
    for ref in quoted:
        try:
            verify_quote(spec, observation.value, ref.quote, at=started_at, timezone=zone)
        except ValueError:
            if not (spec['type'] in ('enum', 'boolean') and ref.semantic_field == observation.address.path()
                    and same(ref.semantic_value, observation.value) and _valid_scalar(spec, ref.semantic_value)):
                continue
        matched.append(ref)
    if needs_spoken(spec):
        if not matched:
            return False
        indexes = {t.turn_id: i for i, t in enumerate(capture.transcripts)}
        for delivery in refs:
            if delivery.kind != 'speech_delivery':
                continue
            speech = next((s for s in capture.speech if s.response_id == delivery.response_id
                           and s.playback_epoch == delivery.playback_epoch), None)
            if speech is None or speech.question_id != observation.question_id:
                continue
            row = _address_row(capture.card, observation.address)
            try:
                expected = render_readback(spec, observation.value, row)
            except ValueError:
                continue
            if not speech.text.endswith(expected):
                continue
            for statement in matched:
                if statement.turn_id not in indexes or speech.turn_id not in indexes:
                    continue
                if any((assent.assent_for == speech.response_id or
                        (assent.assent_for is None and canonical(assent.quote).strip(' .!?') in _YES))
                       and assent.turn_id != statement.turn_id
                       and indexes.get(assent.turn_id, -1) > max(indexes[statement.turn_id], indexes[speech.turn_id])
                       for assent in quoted):
                    return True
        return False
    return bool(matched or any(r.kind in ('tool_receipt', 'knowledge_fragment', 'external_page',
                                         'imported_field', 'prior_fact') for r in refs))


def validate_proposal(proposal: ExtractionProposal, packet, schema, capture):
    """Reject malformed addresses, scope, missing proof and duplicate changes before application."""
    if (proposal.attempt_id, proposal.snapshot_id, proposal.base_card_version) != (
            packet.attempt_id, packet.snapshot_id, packet.base_card_version):
        raise ValueError('proposal identity mismatch')
    evidence = verified_evidence(capture)
    known = {o.observation_id for o in capture.observations}
    paths = set()

    def check_refs(ids):
        if len(set(ids)) != len(ids) or set(ids) - evidence.keys():
            raise ValueError('unresolved proposal evidence')

    for change in proposal.changes:
        address = change.address
        spec = field_spec(schema, address.table_key, address.field_key)
        path = address.path()
        if path in paths or (change.operation == 'set' and not _valid_scalar(spec, change.value)):
            raise ValueError('invalid extraction change')
        if address.table_key and _address_row(capture.card, address) is None:
            raise ValueError('unknown item_id')
        if change.supersedes is not None and change.supersedes not in known:
            raise ValueError('unknown observation predecessor')
        check_refs(change.evidence_refs)
        paths.add(path)
    for item in proposal.new_item_proposals:
        table = next((spec for spec in schema['fields'] if spec['key'] == item.table_key
                      and spec['type'] == 'array<object>'), None)
        if table is None or not item.fields:
            raise ValueError('unknown table')
        fields = {spec['key']: spec for spec in table['fields']}
        if set(item.fields) - fields.keys() or any(v is not None and not _valid_scalar(fields[k], v)
                                                   for k, v in item.fields.items()):
            raise ValueError('invalid new item')
        check_refs(item.evidence_refs)
    for key, value in proposal.qualification.items():
        spec = field_spec(schema, None, key)
        if value is not None and not _valid_scalar(spec, value):
            raise ValueError('invalid qualification')
    for candidate in (proposal.callback_candidate, proposal.refusal_candidate):
        if candidate is not None:
            check_refs(candidate.evidence_refs)
    if proposal.callback_candidate:
        time = datetime.fromisoformat(proposal.callback_candidate.callback_at)
        if time.utcoffset() is None:
            raise ValueError('callback missing offset')
        ZoneInfo(proposal.callback_candidate.timezone)
    for issue in proposal.issues:
        if issue.address is not None:
            field_spec(schema, issue.address.table_key, issue.address.field_key)
        check_refs(issue.evidence_refs)
    return proposal


def merge_capture(snapshot, packet, capture, base, current, previous_provenance=None, proposal=None):
    """The card supplied by the controller is context. Only verified observations are folded."""
    schema = snapshot.blocks['schema']
    card = full_card(schema, current)
    base = full_card(schema, base)
    provenance = deepcopy(previous_provenance or {})
    issues, conflicts = [], []
    if capture is None:
        return dict(card=card, provenance=provenance, issues=issues, conflicts=conflicts)
    issues.extend(capture.issues)
    verified = verified_evidence(capture)
    observations = {}
    for ob in capture.observations:
        path = ob.address.path()
        if ob.base_card_version != packet.base_card_version or set(ob.evidence_refs) - verified.keys():
            issues.append('invalid_observation:' + path)
            continue
        spec = field_spec(schema, ob.address.table_key, ob.address.field_key)
        if ob.address.table_key and _address_row(capture.card, ob.address) is None:
            issues.append('unbound_item:' + path)
            continue
        refs = [verified[ref] for ref in ob.evidence_refs]
        if ob.status == 'confirmed':
            if (not _valid_scalar(spec, ob.value) or not _proof(spec, ob, refs, capture, packet.started_at,
                    snapshot.blocks['delivery'].get('timezone'))):
                issues.append('unverified_observation:' + path)
                continue
            observations[path] = ob
        elif ob.status == 'revoked':
            prior = observations.get(path)
            if (prior is None or prior.observation_id != ob.supersedes or ob.value is not None
                    or not any(r.kind == 'transcript_quote' for r in refs)):
                issues.append('unverified_revocation:' + path)
                continue
            observations[path] = ob
        elif ob.status in ('candidate', 'disputed'):
            # Keep candidate issues only if a later confirmed/revoked observation
            # did not resolve the same address.
            if path not in observations:
                issues.append('unconfirmed:' + path)
    for path, ob in observations.items():
        address = ob.address
        if not same(_address_value(base, address), _address_value(current, address)):
            conflicts.append(dict(address=address.model_dump(mode='json'), base=_address_value(base, address),
                                  current=_address_value(current, address), proposed=ob.value))
            continue
        if (address.table_key and _address_row(base, address) is None and _address_row(current, address) is not None):
            conflicts.append(dict(address=address.model_dump(mode='json'), reason='item_id_collision'))
            continue
        if address.table_key and _address_row(base, address) is not None and _address_row(current, address) is None:
            conflicts.append(dict(address=address.model_dump(mode='json'), reason='item_deleted'))
            continue
        _put(card, address, ob.value)
        previous = provenance.get(path)
        entry = ob.model_dump(mode='json')
        entry['evidence'] = [verified[r].model_dump(mode='json') for r in ob.evidence_refs]
        entry['history'] = [*previous.get('history', []), {k: v for k, v in previous.items() if k != 'history'}] if previous else []
        provenance[path] = entry
    # Model proposals cannot create trusted question/position bindings. A proposal
    # that merely reconstructs an authenticated live fact is safe; extra or
    # ambiguous new fields are retained for review, never written speculatively.
    if proposal is not None:
        for change in proposal.changes:
            path = change.address.path()
            ob = observations.get(path)
            if (ob is None or not same(ob.value, change.value) or
                    (ob.status == 'revoked') != (change.operation == 'revoke') or
                    not set(change.evidence_refs) <= set(ob.evidence_refs)):
                issues.append('extraction_unconfirmed:' + path)
        if proposal.new_item_proposals:
            issues.append('extraction_unbound_items')
        for field, value in proposal.qualification.items():
            if not same(card.get(field), value):
                issues.append('extraction_unconfirmed_qualification:' + field)
        if proposal.callback_candidate and proposal.callback_candidate.callback_at != capture.callback_at:
            issues.append('extraction_unconfirmed_callback')
        if proposal.refusal_candidate and proposal.refusal_candidate.reason != capture.refusal_reason:
            issues.append('extraction_unconfirmed_refusal')
        issues.extend(issue.code for issue in proposal.issues)
    # Clear candidate warnings which the sealed capture later resolved.
    issues = [i for i in issues if not (i.startswith('unconfirmed:') and i[12:] in observations)]
    return dict(card=full_card(schema, card), provenance=provenance,
                issues=list(dict.fromkeys(issues)), conflicts=conflicts)
