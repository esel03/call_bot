"""Populate a NEW isolated SQLite with local acceptance records only. No executor, no outbound calls."""
import ctypes as ct
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys
import wave
from zoneinfo import ZoneInfo
root = Path(__file__).resolve().parents[2]
sys.path.insert(0,str(root))
from agrobot.api_reports import Reports
from agrobot.evidence import bind_result, store_evidence
from agrobot.publication import current_view
# Render an actual local Russian prompt for the second track, plus both refusal samples.
tts=ct.CDLL('libespeak-ng.so.1')
rate=tts.espeak_Initialize(2, 0, None, 0)  # synchronous, no sound device
assert rate > 0 and tts.espeak_SetVoiceByName(b'ru') == 0
frames=bytearray()
@ct.CFUNCTYPE(ct.c_int, ct.c_void_p, ct.c_int, ct.c_void_p)
def receive(pcm,n,events):
    if pcm and n: frames.extend(ct.string_at(pcm, n*2))
    return 0
tts.espeak_SetSynthCallback(receive)
def speech(text,direction,start):
    frames.clear()
    encoded=text.encode()
    assert tts.espeak_Synth(encoded,ct.c_size_t(len(encoded)+1),0,1,0,1,None,None)==0
    return dict(track_id=direction,direction=direction,data=bytes(frames),media_type='audio/pcm',sample_rate=rate,start_ms=start),start+len(frames)*500//rate
prompt='Уточните, пожалуйста, цену ячменя за тонну.'
outgoing,end_out=speech(prompt,'out',6000)
assert end_out < 11000
question=dict(utterance_id='prompt',track_id='out',speaker='manager',turn_id='question',start_ms=6000,end_ms=end_out,text=prompt)
dbpath=Path(sys.argv[1]).resolve()
if dbpath.exists():raise SystemExit('Pass a new file, existing DB refused')
m=Reports(dbpath)
mid=m.create_manager('Илья', 'agro')['id']
cid=m.create_campaign(mid,'Закупка зерна', 'agro')['id']
m.save_knowledge(cid, 1, [dict(id='prices', format='csv', commercial=True,content='Культура,Цена за тонну\nЯчмень,13000\nПшеница,15200'),dict(id='terms',format='markdown',commercial=False,content='Уточняйте объём, срок отгрузки и условия доставки для каждой партии отдельно.')])
m.publish(cid,m.preview(cid,1,1)['token'],'publish-agro')
rental=m.create_manager('Анна','rental')['id']
second=m.create_campaign(rental,'Прокат оборудования','rental')['id']
m.publish(second,m.preview(second,1,1)['token'],'publish-rental')
blank=m.create_campaign(mid,'Новая кампания','blank')['id']
names=['Луговое','Хутор Северный','Восход','КФХ Полевое','Лесная долина','КФХ Заречье','Агроснаб','Вишнёвое','Южный край','Мельница','Ясная поляна','Солнечный','Донской колос','Наш урожай','Тихий Дон','Мир зерна']
csv='Телефон,Предприятие\n'+'\n'.join(f'+120255501{n+10:02d},{name}' for n,name in enumerate(names))
preview=m.preview_import(cid,'csv',csv,dict(phone='Телефон',enterprise='Предприятие'))
ids=m.commit_import(cid,preview['import_id'])['contact_ids']
assert len(ids)==len(names)
today=datetime.now(ZoneInfo('Europe/Moscow')).replace(hour=10,minute=0,second=0,microsecond=0)
actor=m.actor(cid)
audio=root/'tests/correction_16000.wav'
with wave.open(str(audio)) as track: audio_ms=track.getnframes()*1000//track.getframerate()
def cell(value,unit=None,source=None):return dict(value=value,unit=unit,status='confirmed',source=source)
with m.db(True) as db:
    snap=dict(current_view(db,m.owner,cid),snapshot_id='historical-view')
    db.execute('INSERT INTO config_snapshots VALUES (?,?,?)',('historical-view',m.owner,json.dumps(snap)))
    run=db.execute("INSERT INTO attempt_runs(owner_id,campaign_id,run_id,settings,state) VALUES (?,?,?,?,?)",
                   (m.owner,cid,'history',json.dumps(dict(manager_id=mid,snapshot_id='historical-view',delivery=snap['delivery'])),'finished')).lastrowid
    for i,person in enumerate(ids[:12]):
        db.execute("INSERT INTO attempt_cards(run,contact_id,card) VALUES(?,?,'{}')",(run,person))
    for n in range(60,0,-1):
        for j in range((n*7+n//4)%4+1):
            idx=((n-1)*3+j)%12
            aid=f'at-{n:02d}-{j}'
            latest=n==1 and j==3
            person=ids[idx]
            start=(today-timedelta(days=n)+timedelta(minutes=21*j)).astimezone(timezone.utc)
            answered=latest or (n+j)%4!=0
            status='answered' if answered else ('busy' if n%2 else 'no_answer')
            stop=start+timedelta(seconds=30+(n*11+j*17)%137 if answered else 12)
            stamp=start.isoformat()
            db.execute("""INSERT INTO attempt_jobs(run,job_id,contact_id,basis,due_at,plan_version,state,attempt_id)
                          VALUES(?,?,?,'initial',?,1,'finished',?)""",(run,aid,person,stamp,aid))
            db.execute("""INSERT INTO attempts(attempt_id,run,job_id,contact_id,previous_line,status,started_at,ended_at)
                          VALUES(?,?,?,?,'queued',?,?,?)""",(aid,run,aid,person,status,stamp,stop.isoformat()))
            if answered:
                db.execute('INSERT INTO attempt_calls VALUES(?,?,?,?,?)',('call-'+aid,run,aid,person,(start+timedelta(seconds=6)).isoformat()))
            refused=answered and (n,j) in ((2,1),(3,0))
            if refused:
                reason,quote=('non_target','У нас нет производства.') if n==2 else ('do_not_call','Больше не звоните, пожалуйста.')
                db.execute('INSERT INTO refusals(refusal_id,attempt_id,reason,quote,occurred_at) VALUES (?,?,?,?,?)',('ref-'+aid,aid,reason,quote,stop.isoformat()))
                incoming,end_in=speech(quote,'in',11000)
                store_evidence(db,actor,aid,tracks=[outgoing,incoming],utterances=[question,
                    dict(utterance_id='refusal',track_id='in',speaker='customer',turn_id='reply',start_ms=11000,end_ms=end_in,text=quote)])
            if latest:
                text='Нет, уточняю. Цена ячменя тринадцать тысяч рублей за тонну.'
                store_evidence(db,actor,aid,
                    tracks=[outgoing,dict(track_id='in',direction='in',data=audio.read_bytes(),start_ms=11000)],
                    utterances=[question,dict(utterance_id='word',track_id='in',speaker='customer',turn_id='turn',
                                     start_ms=11000,end_ms=11000+audio_ms,text=text)],
                    tools=[dict(tool_call_id='query',tool_id='catalog',at_ms=1000,status='pending')],
                    sources=[dict(source_id='unit-price',kind='quote',utterance_id='word',start_char=text.index('тринадцать'),
                                  end_char=text.index(' рублей'),field='price',table_key='offers',item_id='lot-1')])
            stage='Б5' if latest else 'Б1' if refused else 'Б'+str(idx%5+1)
            action='manager_review' if idx%2 or latest or refused else 'complete'
            offers=[]
            if answered and not refused:
                offers.append(dict(item_id='lot-1',fields={'product':cell('Ячмень' if latest else ('Пшеница','Кукуруза','Соя')[idx%3]),'volume':cell(40+idx*15,'т'),'price':cell(13000 if latest else 14500+idx*120,'₽/т',dict(source_id='unit-price') if latest else None)}))
                if latest:offers.append(dict(item_id='lot-2',fields={'product':cell('Пшеница'),'volume':cell(35,'т'),'price':cell(15200,'₽/т')}))
            bind_result(db,actor,aid,dict(enterprise=names[idx],snapshot_id='historical-view',stage=stage,
                  axes=dict(next_action=action,business_outcome='refused' if refused else 'pending',refusal_status='refused_'+reason if refused else 'active',stage=stage),
                  urgent=latest,incomplete=not answered,tables={'offers':offers},fields={'enterprise':cell(names[idx])}))
# Prepare a local future run for queue UI. This SQLite has no executor or available phone.
m.command(cid,dict(kind='start',contact_ids=ids[12:15],version=0,command_id='training-queue',starts_at=(today+timedelta(days=5)).isoformat()))
assert m.detail(cid,'at-01-3')['recording_state']=='ready'
assert len(m.refusals(cid)['rows'])==2
assert all(x['complete'] for x in m.refusals(cid)['rows'])
assert m.source(cid,'at-01-3','unit-price')['track_id']=='in'
for track in ('in','out'):
    status,headers,body,mime=m.audio(cid,'at-01-3',track,'bytes=0-43')
    assert status==206 and body.startswith(b'RIFF')
print(json.dumps(dict(manager=mid,campaign=cid,rental=second,blank=blank,jobs=len(m.queue(cid)['jobs']),rows=m.results(cid,[])['total'],attempts=len(m.history(cid)['rows']),aid='at-01-3')))
