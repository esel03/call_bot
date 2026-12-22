"""Редактируемые правила «Агро-закупок» для agrobot.funnel.preview."""


def build_agro_funnel() -> dict:
    """Вернуть независимый JSON-блок. Отказ и допуск слота приходят из контекста.

    stock — подтверждённая квалификация, не количество зарезервированных
    строк. null не означает «нет». Дата уборки не участвует в планировании.
    """
    return {
        'stages': ['Б1', 'Б2', 'Б3', 'Б4', 'Б5'],
        'positions_field': 'offers',
        'busy_rule_id': 'busy_before_goods',
        'rules': [
            # У подтверждённого товара занятость меняет действие, но не этап.
            dict(rule_id='goods', stage='Б5',
                 when=dict(field='stock', op='eq', value='есть')),
            dict(rule_id='busy_before_goods', stage='Б4',
                 when=dict(field='busy_reported', op='eq', value=True)),
            dict(rule_id='future_sale', stage='Б3',
                 when=dict(field='stock', op='eq', value='позже')),
            dict(rule_id='no_goods', stage='Б2',
                 when=dict(field='stock', op='eq', value='нет')),
        ],
        # Это запросы на перезвон, а не разрешения набора. Общий интерпретатор
        # выбирает действие по местным датам последнего допущенного согласия.
        'triggers': [
            dict(rule_id='agree_evening', next_action='callback_evening',
                 when=dict(field='busy_reported', op='eq', value=True)),
            dict(rule_id='agree_contact', next_action='schedule_date',
                 when=dict(field='stock', op='eq', value='позже')),
        ],
        'refusal_routes': {
            'non_target': dict(rule_id='not_agricultural', scope='campaign', stage='Б1'),
            'do_not_call': dict(rule_id='stop_calls', scope='owner', stage=None),
        },
    }
