"""Консервативная граница короткого ответа. Не управляет воспроизведением."""
from hashlib import sha256
from threading import RLock
import re

# Ambiguous fragments stay on the ordinary VAD path, including spoken quantities.
_UNSAFE = re.compile(
    r'\b(?:не|нет|ни|без|но|только|хотя|или|и|а|либо|кроме|но|точнее|поправ\w*|'
    r'погод\w*|подожд\w*|ошиб\w*|сначала|вместо|ещ[её]|наверное|может|вроде|'
    r'н[дт]с|парт\w*|налог\w*|руб\w*|тонн\w*|кил\w*|за|по|о|на|для|с|в|до|от|к|'
    r'нул\w*|один\w*|одн\w*|дв\w*|тр[иеё]\w*|четыр\w*|пят\w*|шест\w*|сем\w*|'
    r'вос\w*|дев\w*|десят\w*|сорок\w*|сто|сот\w*|тысяч\w*|милли\w*|пол\w*|'
    r'\w*(?:надцать|дцать|сот|ста|сти|десят))\b',re.I)
_COMPLETE = re.compile(
    r'(?:да|верно|соглас(?:ен|на|ны)|точно|ладно|хорошо|правильно|конечно|именно|'
    r'понятно|спасибо|здравствуйте|подтверждаю|готов[аы]?|законч(?:ил|ила|или)|'
    r'[а-яё]{3,}(?:аю|яю|ую|юсь|емся|ете|или|ите|али|алась|илось|имся|аете|ите|ет))\b',re.I)


def short_complete(text):
    if not isinstance(text,str) or not re.fullmatch(r'[а-яё]+(?: [а-яё]+){0,4}[.!]?',text,re.I):
        return False
    return (not _UNSAFE.search(text) and bool(_COMPLETE.fullmatch(text.rstrip('.!').split()[-1])))


class Endpoint:
    def __init__(self):
        self.lock=RLock()
        self.reset()

    def reset(self):
        with self.lock:
            self.frame=-1
            self.previous=None
            self.stable=False

    def update(self,text,confidence,frame_ms):
        with self.lock:
            if type(frame_ms) not in (int,float) or not 0<=frame_ms<=60000 or frame_ms<=self.frame:
                return False
            ok=confidence is True or (type(confidence) in (float,int) and .65<=confidence<=1)
            key=sha256(text.encode()).digest() if ok and short_complete(text) else None
            self.stable=key is not None and key==self.previous and 60<=frame_ms-self.frame<=700
            self.previous=key
            self.frame=frame_ms
            return self.stable

    def ready(self,voiced_end_ms,quiet_ms,pending):
        with self.lock:
            # Never close on a prefix that missed later voice, even after long silence.
            return bool(not pending and self.stable and 0<voiced_end_ms<=self.frame
                        and 0<=self.frame-voiced_end_ms<=quiet_ms and quiet_ms>=256)
