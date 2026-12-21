"""Opt-in real tokenizer test. PROFILE_CPU points to the pinned Qwen3 4B model."""
from copy import deepcopy
import os

from agrobot.qwen import _OUTPUT_TOKENS, _profile_tokens, _prompt, load_qwen


def run():
    model = load_qwen(os.environ['PROFILE_CPU'], gpu_layers=0)._llama
    model._ctx.set_n_threads(3, 3)
    request = dict(instruction='При отказе остановите разговор. /no_think',
                   context=dict(manager='На вы. Без давления.', plan='Один вопрос.'),
                   input='Я занят.', history=[dict(user='Вчера. ' * 510, assistant='Хорошо.'),
                                                dict(user='Сегодня.', assistant='Понял.')],
                   examples=['Учебный пример. ' * 900])
    frozen = deepcopy(request)
    for context in (2048, 4096):
        actual = _profile_tokens(model, dict(request, _profile_budget=True), context, _OUTPUT_TOKENS)
        assert len(actual) <= context - _OUTPUT_TOKENS
        short = dict(request)
        short.pop('examples')
        while True:
            expected = model.tokenize(_prompt(short), add_bos=False, special=True)
            if len(expected) <= context - _OUTPUT_TOKENS:
                break
            short['history'] = short['history'][1:]
        assert actual == expected and request == frozen
        print('Qwen3 4B', context, 'reserve', _OUTPUT_TOKENS, 'tokens', len(actual),
              'history retained', len(short['history']), 'instructions, plan, input intact', flush=True)
        bare = dict(request, input='Говорите. ' * 3000)
        try:
            _profile_tokens(model, bare, context, _OUTPUT_TOKENS)
        except ValueError as exc:
            assert str(exc) == 'context overflow'
        else:
            raise AssertionError('The current utterance must never be truncated')
    assert request == frozen


if __name__ == '__main__':
    run()
