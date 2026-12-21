"""Измерение браузерной трубки через её реальный проигрыватель и голосовой канал browser."""
from voice12_studio import rig


def browser(options):
    return rig(options,'browser')
