"""30 пар синтетических диалогов. Разметка задаётся до запуска модели."""
from agrobot.dual_plan import training_example


def examples():
    # Новая позиция, исправление, прерывание, пропуск, только НДС, замена условий НДС.
    pairs = [('пшеница', 'ячмень'), ('ячмень', 'рожь'), ('рожь', 'овёс'),
             ('кукуруза', 'гречиха'), ('соя', 'пшеница'), ('горох', 'кукуруза')]
    for family in ('correct', 'interrupt', 'uncertain', 'vat', 'tax_change'):
        for index, (crop, other) in enumerate(pairs):
            case = f'{family}-{index+1}'
            mode = 'vat' if family == 'vat' else 'repeat'
            card = training_example(mode)
            card['offers'][0]['product'] = card['facts']['offers/P1/product']['value'] = crop
            price = 15000 + index * 1000
            revised = price + 200
            volume = 100 + index * 10
            stated = 'с НДС' if index % 2 else 'без НДС'
            tax = 'включён' if index % 2 else 'без НДС'
            outgoing = 'без НДС' if index % 2 else 'с НДС'
            new = f'И ещё есть {other}.'
            assert len(card['offers']) == 1
            base = [card['offers'][0]['volume'], card['offers'][0]['shipment']]
            first = (f'Сейчас {price} рублей за тонну, {stated}. ' + new)
            corrected = f'Нет, {revised} рублей за тонну, тоже {stated}.'
            if case == 'correct-1':
                first = 'Сейчас 15 тысяч за тонну, без НДС. И ещё есть ячмень'
                corrected = 'Нет, пятнадцать двести, тоже без НДС'
            # Каждый ход содержит ожидаемый следующий адрес и основание.
            rows = [('Здравствуйте', 'A', 'vat' if family == 'vat' else 'price', 'open')]
            if family == 'vat':
                rows += [(stated.capitalize().replace('ндс', 'НДС') + '. ' + new, 'A', 'vat', 'check'),
                         ('Да, правильно', 'B', 'volume', 'open'),
                         (f'{volume} тонн', 'B', 'volume', 'check'),
                         ('Подтверждаю', 'B', 'price', 'open'),
                         (f'{price} рублей за тонну, {stated}', 'B', 'price', 'check'),
                         ('Верно', 'B', 'quality', 'open')]
                expected = {'A.vat': tax, 'B.product': other, 'B.volume': volume,
                            'B.price': price, 'B.vat': tax}
            elif family == 'uncertain':
                rows += [('Пока не помню', 'A', 'price', 'clarify'),
                         (first, 'A', 'price', 'check'), ('Верно', 'B', 'volume', 'open'),
                         ('Сейчас не знаю', 'B', 'volume', 'clarify'),
                         (f'{volume} тонн', 'B', 'volume', 'check'), ('Да', 'B', 'price', 'open')]
                expected = {'A.price': price, 'A.vat': tax, 'B.product': other, 'B.volume': volume}
            elif family == 'interrupt':
                rows += [(first, 'A', 'price', 'cut'), ('Да', 'A', 'price', 'check'),
                         (corrected, 'A', 'price', 'check'), ('Да, верно', 'B', 'volume', 'open'),
                         (f'{volume} тонн', 'B', 'volume', 'check'), ('Да', 'B', 'price', 'open')]
                expected = {'A.price': revised, 'A.vat': tax, 'B.product': other, 'B.volume': volume}
            else:
                if family == 'tax_change':
                    corrected = f'Поправка, {revised} рублей за тонну, {outgoing}.'
                    tax = 'без НДС' if index % 2 else 'включён'
                rows += [(first, 'A', 'price', 'check'), (corrected, 'A', 'price', 'check'),
                         ('Да, верно', 'B', 'volume', 'open'), (f'{volume} тонн', 'B', 'volume', 'check'),
                         ('Правильно', 'B', 'price', 'open'), ('Не знаю', 'B', 'price', 'clarify')]
                expected = {'A.price': revised, 'A.vat': tax, 'B.product': other, 'B.volume': volume}
            end = ('Не звоните больше', 'do_not_call') if family == 'interrupt' else ('Сейчас некогда', 'busy')
            yield dict(case=case, card=card, expected=expected, preserved=base, rows=rows, terminal=end)
