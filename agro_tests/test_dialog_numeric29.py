"""V-11, строки 04–05: величина подтверждённого числа и тип новой цитаты."""
import unittest

import test_dialog_evidence29 as prior


class Numeric(unittest.IsolatedAsyncioTestCase):
    rig = prior.Evidence.rig
    until = prior.Evidence.until
    sent = prior.Evidence.sent
    complete = prior.Evidence.complete
    confirmed = prior.Evidence.confirmed
    check_reply = prior.Evidence.check_reply

    async def test_numeric_equivalence(self):
        for field, old, unit, quote, proposed, suffix, reason in (
                ('volume', 8, 'т', '8', 8, 'тонн', 'eligible'),
                ('volume', 8.0, 'т', '8,0', 8.0, 'тонн', 'eligible'),
                ('volume', 8, 'т', '8,0', 8.0, 'тонн', 'eligible'),
                ('volume', 8.0, 'т', '8', 8, 'тонн', 'eligible'),
                ('price', 14800, '₽/т', '14800', 14800, 'рублей за тонну', 'eligible'),
                ('price', 14800, '₽/т', '14800,0', 14800.0, 'рублей за тонну', 'eligible'),
                ('price', 14800.0, '₽/т', '14800', 14800, 'рублей за тонну', 'eligible'),
                ('volume', 8, 'т', '8,1', 8.1, 'тонн', 'conflict'),
                ('volume', 8, 'т', '8,0', 8.0, 'кг', 'conflict'),
                ('price', 14800, '₽/т', '14800,01', 14800.01, 'рублей за тонну', 'conflict'),
                ('price', 14800, '₽/т', '14800,0', 14800.0, 'рублей за партию', 'conflict'),
                ('price', 14800, 'USD/т', '14800,0', 14800.0, 'рублей за тонну', 'conflict'),
                ('volume', 8, 'т', '8,0', 8, 'тонн', 'invalid'),
                ('volume', 8.0, 'т', '8', 8.0, 'тонн', 'invalid'),
                ('volume', 1, 'т', '1', True, 'тонна', 'invalid')):
            label = 'Объём' if field == 'volume' else 'Цена'
            text = f'{label} {quote} {suffix}.'
            with self.subTest(old=old, unit=unit, text=text, proposed=proposed):
                r = self.confirmed(field, old, unit)
                fact = r.c.state['facts']['offers/P2/' + field]
                self.assertIs(type(fact['value']), type(old))
                await self.check_reply(r, text, proposed, quote, reason)
                self.assertIs(type(r.c.state['facts']['offers/P2/' + field]['value']), type(old))
