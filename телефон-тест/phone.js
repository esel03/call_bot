'use strict';
const $ = s => document.querySelector(s);
const field = $('#phone-number');
const lines = new Map();
const all = () => [...lines.values()];
const connected = line => line?.state === 'connected';
const silence = new ArrayBuffer(320);
let stand = location.hash === '#stand';
let foreground = null;
let context, audio, opening, microphone, source, permission, epoch = 0;
let bell = true, lastRing = 0, ringGain;
let theme = matchMedia('(prefers-color-scheme: light)').matches ? 'light' : 'dark';
try { theme = localStorage.getItem('agrobot.theme') || theme; } catch {}

function icon(button, name, label) {
  button.querySelector('use').setAttribute('href', '#i-' + name);
  button.title = label;
  button.setAttribute('aria-label', label);
}
function setTheme() {
  const dark = theme !== 'light';
  document.documentElement.dataset.theme = dark ? 'dark' : 'light';
  $('meta[name=theme-color]').content = dark ? '#090909' : '#fafafa';
  icon($('#theme'), dark ? 'sun' : 'moon', dark ? 'Светлая тема' : 'Тёмная тема');
}
$('#theme').onclick = () => {
  theme = theme === 'light' ? 'dark' : 'light';
  try { localStorage.setItem('agrobot.theme', theme); } catch {}
  setTheme();
};
function notice(id, text = '') {
  $(id).textContent = text;
  $(id).hidden = !text;
}
function issue(text = '') {
  notice('#alert', text);
  field.setAttribute('aria-invalid', String(Boolean(text)));
}
function layout() {
  const count = lines.size;
  document.body.classList.toggle('stand', stand);
  $('#single').setAttribute('aria-pressed', String(!stand));
  $('#stand').setAttribute('aria-pressed', String(stand));
  $('#count').hidden = !count;
  $('#count').textContent = count;
  $('#signup').hidden = !stand && count > 0;
  $('#register span').textContent = stand ? 'Добавить номер' : 'Войти';
  $('#register use').setAttribute('href', stand ? '#i-plus' : '#i-phone');
  $('#page-title').textContent = stand ? 'Стенд звонков' : 'Телефон абонента';
  $('#subtitle').textContent = stand ? 'Добавьте номера из CSV по одному. Каждый номер принимает свой звонок.' :
    count ? 'Дождитесь звонка на этот номер.' : 'Введите номер телефона из CSV.';
  const active = all().filter(connected).length;
  const incoming = all().filter(line => line.state === 'ringing').length;
  const online = all().filter(line => !['registering', 'error'].includes(line.state)).length;
  $('#summary').hidden = !stand || !count;
  $('#summary').textContent = 'На связи ' + online + ' · Входящих ' + incoming + ' · Разговоров ' + active;
  $('#tip span').textContent = stand ?
    'Вы слышите только выбранный разговор. На остальных линиях микрофон и звук отключены.' :
    'Оставьте страницу открытой. Микрофон понадобится, когда вы примете звонок.';
  document.title = (incoming ? 'Входящий звонок' : $('#page-title').textContent) + ' · Agrobot';
  ring();
}
function switchMode(next) {
  if (!next && lines.size > 1) {
    issue('Для режима одной трубки оставьте подключённым только один номер.');
    return;
  }
  issue();
  stand = next;
  history.replaceState(null, '', stand ? '#stand' : '#single');
  layout();
}
$('#stand').onclick = () => switchMode(true);
$('#single').onclick = () => switchMode(false);
field.oninput = () => issue();

function wake() {
  if (!context || context.state === 'closed') {
    context = new AudioContext({ latencyHint: 'interactive' });
    context.onstatechange = () => {
      if (context.state !== 'running' && all().some(connected)) {
        notice('#audio-warning', 'Звук приостановлен. Коснитесь экрана, чтобы продолжить.');
      }
    };
  }
  return context.resume();
}
document.addEventListener('pointerdown', () => {
  if (context && context.state !== 'running') {
    wake().then(() => notice('#audio-warning')).catch(() => {});
  }
});
function ring() {
  if (!bell || !all().some(line => line.state === 'ringing' && !line.pending)) {
    ringGain?.disconnect();
    ringGain = null;
    lastRing = 0;
    return;
  }
  if (context?.state !== 'running' || performance.now() - lastRing < 2400 && lastRing) return;
  ringGain?.disconnect();
  ringGain = context.createGain();
  ringGain.gain.value = all().some(connected) ? 0.023 : 0.08;
  ringGain.connect(context.destination);
  lastRing = performance.now();
  for (const [offset, hz] of [[0, 660], [0.19, 880], [0.45, 660], [0.64, 880]]) {
    const tone = context.createOscillator(), envelope = context.createGain();
    const start = context.currentTime + offset;
    tone.frequency.value = hz;
    envelope.gain.setValueAtTime(0, start);
    envelope.gain.linearRampToValueAtTime(1, start + 0.018);
    envelope.gain.exponentialRampToValueAtTime(0.001, start + 0.25);
    tone.connect(envelope).connect(ringGain);
    tone.start(start);
    tone.stop(start + 0.26);
  }
}
$('#ringer').onclick = () => {
  bell = !bell;
  $('#ringer').setAttribute('aria-pressed', String(bell));
  icon($('#ringer'), bell ? 'bell' : 'quiet', bell ? 'Выключить звонок' : 'Включить звонок');
  if (bell) wake().then(ring).catch(() => notice('#audio-warning', 'Не удалось включить звук звонка.'));
  ring();
};

// The worklet clocks every line at 20 ms, even if permission was denied.
// A generation number prevents old mic packets reaching the newly selected call.
function transmit({ data }) {
  if (data.empty) {
    if (connected(foreground) && data.epoch === epoch && Number.isInteger(data.resetId) &&
        foreground.socket.readyState === WebSocket.OPEN)
      foreground.socket.send(JSON.stringify({op:'player_empty',call_id:foreground.id,reset_id:data.resetId}));
    return;
  }
  if (data.marker) {
    if (connected(foreground) && data.epoch === epoch && foreground.socket.readyState === WebSocket.OPEN) {
      foreground.socket.send(JSON.stringify({ op: 'played', call_id: foreground.id, marker: data.marker }));
    }
    return;
  }
  for (const line of lines.values()) {
    if (!connected(line) || line.socket.readyState !== WebSocket.OPEN) continue;
    const talk = line === foreground && data.epoch === epoch && !line.muted && microphone;
    line.outgoing.value = talk ? data.level : 0;
    if (line.socket.bufferedAmount < 320 * 10) line.socket.send(talk ? data.pcm : silence);
  }
}
function receive(line, pcm) {
  if (!connected(line) || pcm.byteLength !== 320) return;
  const view = new DataView(pcm);
  let squares = 0;
  for (let i = 0; i < 320; i += 2) squares += (view.getInt16(i, true) / 32768) ** 2;
  line.incoming.value = Math.min(100, Math.round(Math.sqrt(squares / 160) * 400));
  line.lastPacket = performance.now();
  if (line === foreground) audio.port.postMessage({ epoch, pcm }, [pcm]);
}
function flush(keepPlayback = false) {
  audio?.port.postMessage({ reset: true, keepPlayback, epoch: ++epoch });
}
async function prepare() {
  if (!window.isSecureContext || !window.AudioWorkletNode) throw new Error('insecure');
  await wake();
  if (audio) return;
  if (!opening) {
    opening = context.audioWorklet.addModule('/phone-test/audio.js').then(() => {
      audio = new AudioWorkletNode(context, 'handset-audio', {
        outputChannelCount: [1], channelCount: 1, channelCountMode: 'explicit'
      });
      audio.port.onmessage = transmit;
      audio.connect(context.destination);
      flush();
    }).finally(() => { opening = null; });
  }
  await opening;
}
function stopMic() {
  source?.disconnect();
  source = null;
  microphone?.getTracks().forEach(track => track.stop());
  microphone = null;
}
async function openMic(line) {
  if (line !== foreground || line.muted || microphone || !connected(line)) return;
  const call = line.id;
  const authorized = () => line === foreground && line.id === call && connected(line) && !line.muted;
  try {
    if (!navigator.mediaDevices?.getUserMedia) throw new Error('microphone');
    line.message = 'Разрешите браузеру доступ к микрофону. Пока вы только слушаете.';
    render(line);
    permission ??= navigator.mediaDevices.getUserMedia({
      audio: { channelCount: 1, echoCancellation: true, noiseSuppression: true, autoGainControl: true }
    }).finally(() => { permission = null; });
    const stream = await permission;
    if (!authorized()) {
      // A newer foreground call may be waiting on the same permission prompt.
      if (!foreground || foreground.muted) stream.getTracks().forEach(track => track.stop());
      return;
    }
    if (microphone) return;
    microphone = stream;
    source = context.createMediaStreamSource(stream);
    source.connect(audio);
    stream.getAudioTracks()[0].onended = () => {
      if (microphone !== stream) return;
      stopMic();
      if (foreground) {
        foreground.muted = true;
        foreground.message = 'Микрофон отключён. Подключите устройство и нажмите «Включить микрофон».';
        flush(true);
        render(foreground);
      }
    };
    line.message = '';
    flush(true);
  } catch {
    if (!authorized()) return;
    stopMic();
    line.muted = true;
    line.message = 'Вы только слушаете. Проверьте микрофон и разрешение в браузере, затем включите его снова.';
  }
  if (authorized() || foreground === line) render(line);
}
function select(line) {
  const old = foreground;
  foreground = line;
  stopMic();
  flush();
  if (old && old !== line) {
    old.outgoing.value = 0;
    if (connected(old)) old.message = '';
    render(old);
  }
  if (!line) return;
  render(line);
  if (!line.muted) openMic(line);
}
function release(line) {
  if (foreground === line) select(null);
  line.outgoing.value = line.incoming.value = 0;
  if (!all().some(connected) && !all().some(other => other.pending === 'answer')) {
    if (audio) {
      audio.port.postMessage({ stop: true });
      audio.disconnect();
      audio.port.onmessage = null;
      audio.port.close();
      audio = null;
    }
    stopMic();
    notice('#audio-warning');
  }
}

function duration(line) {
  const secs = Math.floor((performance.now() - line.started) / 1000);
  line.el.querySelector('.timer').textContent =
    String(Math.floor(secs / 60)).padStart(2, '0') + ':' + String(secs % 60).padStart(2, '0');
}
function render(line) {
  const { el, state, pending } = line;
  const live = connected(line), active = live && line === foreground;
  const incoming = state === 'ringing';
  el.dataset.state = state;
  el.dataset.focus = String(active);
  el.querySelector('.number').textContent = line.number;
  el.querySelector('.manager').textContent = incoming || live ? line.manager : '';
  el.querySelector('.campaign').textContent = incoming || live ? line.campaign : '';
  el.querySelector('.status span').textContent = {
    registering: 'Подключение…', ready: 'Ожидание звонка', ringing: 'Входящий звонок',
    connected: active ? 'Разговор' : 'В фоне', ended: 'Звонок завершён', error: 'Нет связи'
  }[state];
  el.querySelector('.timer').hidden = !live;
  if (live) duration(line);
  el.querySelector('.levels').hidden = !live;
  el.querySelector('.message').textContent = pending ?
    { reject: 'Отклоняем звонок…', answer: 'Соединяем…', hangup: 'Завершаем звонок…' }[pending] :
    live && !active ? 'Звук и микрофон отключены' :
    line.message || (active && line.muted ? 'Вы только слушаете' : '');
  const show = {
    answer: incoming, listen: incoming, reject: incoming,
    hangup: live, mute: active, focus: live && !active,
    remove: !incoming && !live, retry: state === 'error'
  };
  for (const button of el.querySelectorAll('[data-act]')) {
    button.hidden = !show[button.dataset.act];
    button.disabled = Boolean(pending);
  }
  const mute = el.querySelector('[data-act=mute]');
  mute.querySelector('span').textContent = line.muted ? 'Включить микрофон' : 'Выключить микрофон';
  mute.setAttribute('aria-pressed', String(Boolean(line.muted)));
  mute.querySelector('use').setAttribute('href', line.muted ? '#i-off' : '#i-mic');
}
function remove(line) {
  lines.delete(line.number);
  line.socket?.close();
  line.el.remove();
  release(line);
  issue();
  layout();
  if (!lines.size) field.focus();
}
function fail(line, reason) {
  if (line.state === 'error') return;
  if (line.state === 'registering') {
    remove(line);
    if (!field.value) field.value = line.number;
    issue(reason);
    return;
  }
  line.state = 'error';
  line.pending = null;
  line.message = reason;
  release(line);
  line.socket?.close();
  render(line);
  issue(line.number + ' · ' + reason);
  layout();
}
function update(line, data) {
  if (data.state === 'reset_audio') {
    if (connected(line) && line.id === data.call_id && line === foreground)
      audio.port.postMessage({reset:true, epoch:++epoch, resetId:data.reset_id});
    return;
  }
  if (data.state === 'playback') {
    if (connected(line) && line.id === data.call_id && line === foreground) {
      audio.port.postMessage({ epoch, marker: data.marker });
    }
    return;
  }
  if (data.state === 'error') return fail(line, data.reason || 'Не удалось подключить номер.');
  if (data.number && data.number !== line.number) return;
  if (data.state === 'ringing') {
    if (!data.call_id || connected(line)) return;
    line.id = data.call_id;
    line.manager = data.manager || 'Менеджер';
    line.campaign = data.campaign || '';
    line.message = '';
    line.pending = null;
    line.state = 'ringing';
  } else if (data.state === 'connected') {
    if (line.id !== data.call_id || line.state !== 'ringing') return;
    line.pending = null;
    line.started = performance.now();
    line.state = 'connected';
    select(line);
  } else if (data.state === 'ended' || data.state === 'ready') {
    if (data.call_id && line.id && data.call_id !== line.id) return;
    const was = line.state;
    line.state = data.state;
    line.id = line.pending = null;
    if (data.state === 'ended') line.message = data.reason || 'Звонок завершён';
    else if (was !== 'ended') line.message = data.reason || '';
    release(line);
  } else return;
  render(line);
  layout();
}
function register(line) {
  issue();
  line.state = 'registering';
  line.message = '';
  render(line);
  layout();
  const url = new URL('/phone-test/ws', location.origin);
  url.protocol = location.protocol === 'https:' ? 'wss:' : 'ws:';
  const socket = line.socket = new WebSocket(url);
  socket.binaryType = 'arraybuffer';
  const current = () => lines.get(line.number) === line && socket === line.socket;
  socket.onopen = () => {
    if (current()) socket.send(JSON.stringify({ op:'register', number:line.number }));
  };
  socket.onmessage = ({ data }) => {
    if (!current() || line.state === 'error') return;
    if (typeof data !== 'string') return receive(line, data);
    let status;
    try { status = JSON.parse(data); }
    catch { return fail(line, 'Сервер прислал неверный ответ. Подключитесь снова.'); }
    update(line, status);
  };
  socket.onclose = () => {
    if (current()) fail(line, 'Соединение прервано. Проверьте сеть и подключитесь снова.');
  };
}
async function act(line, action) {
  if (line.pending) return;
  if (action === 'remove' && !connected(line) && line.state !== 'ringing') return remove(line);
  if (action === 'retry' && line.state === 'error') return register(line);
  if (action === 'mute' && connected(line) && foreground === line) {
    line.muted = !line.muted;
    line.message = '';
    if (line.muted) { stopMic(); flush(true); }
    else openMic(line);
    return render(line);
  }
  if (action === 'focus' && connected(line)) return select(line);
  const call = line.id;
  if (!call) return;
  const op = action === 'listen' ? 'answer' : action;
  if (!['answer','reject','hangup'].includes(op)) return;
  if (op === 'hangup' ? !connected(line) : line.state !== 'ringing') return;
  line.pending = op;
  render(line);
  ring();
  if (op === 'answer') {
    line.muted = action === 'listen';
    try {
      await prepare();
      notice('#audio-warning');
    } catch {
      if (line.id !== call) return;
      line.pending = null;
      line.message = 'Не удалось включить звук. Откройте телефон по HTTPS в актуальном браузере.';
      render(line);
      ring();
      return;
    }
  }
  if (line.id !== call || line.pending !== op || line.socket.readyState !== WebSocket.OPEN) return;
  line.socket.send(JSON.stringify({ op, call_id:call }));
}
$('#signup-form').onsubmit = event => {
  event.preventDefault();
  if (!stand && lines.size) return;
  const number = field.value.replace(/[ ()-]/g, '');
  if (!/^\+[1-9]\d{1,14}$/.test(number)) {
    issue('Введите номер со знаком «+» и кодом страны, как в CSV.');
    return;
  }
  if (lines.has(number)) return issue('Этот номер уже есть на стенде.');
  if (!window.isSecureContext || !window.AudioWorkletNode) {
    issue('Для звонков откройте страницу по HTTPS в браузере с поддержкой Web Audio.');
    return;
  }
  wake().catch(() => notice('#audio-warning', 'Звук заблокирован. Разрешите воспроизведение звука в браузере.'));
  const el = $('#handset').content.firstElementChild.cloneNode(true);
  el.dataset.number = number;
  el.setAttribute('aria-label', number);
  const line = {
    number, el, incoming: el.querySelector('.incoming-level'), outgoing: el.querySelector('.outgoing-level'),
    muted:true, pending:null, id:null, message:''
  };
  lines.set(number, line);
  el.onclick = e => {
    const button = e.target.closest('button[data-act]');
    if (button && !button.hidden && !button.disabled) act(line, button.dataset.act);
  };
  $('#lines').append(el);
  field.value = '';
  register(line);
  if (stand) field.focus();
};
setInterval(() => {
  for (const line of lines.values()) {
    if (!connected(line)) continue;
    duration(line);
    if (performance.now() - line.lastPacket > 250) line.incoming.value = 0;
  }
  ring();
}, 250);
window.addEventListener('pagehide', () => {
  for (const line of all()) remove(line);
  context?.close();
});
setTheme();
layout();
