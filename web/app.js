/* Чат-фронтенд (готовое): SSE-поток хода оркестратора + карточка действия.
 *
 * Оркестратор присылает события:
 *   {type:"plan", agents:[...]}            — план: какие доменные агенты пошли
 *   {type:"card", pending_id, card}        — карточка действия, ждём подтверждение
 *   {type:"reply", text, sources?}         — финальный ответ
 *   {type:"error", detail}                 — сбой хода
 *   {type:"done"}                          — ход завершён
 *
 * Подтверждение: POST /api/cards/{pending_id}/decision {"answer":"yes"|"no"}.
 */
// BACKEND задаёт /config.js стенда из BACKEND_PORT в .env.

const $ = id => document.getElementById(id);
const esc = s => String(s ?? '').replace(/[<>&"]/g, c => ({'<':'&lt;','>':'&gt;','&':'&amp;','"':'&quot;'}[c]));
const log = $('log');
let sessionId = null;
let visibleId = null;
let busy = false;

function addMsg(cls, text, extra) {
  const div = document.createElement('div');
  div.className = `msg ${cls}`;
  div.textContent = text;
  if (extra) {
    const src = document.createElement('span');
    src.className = 'src';
    src.textContent = extra;
    div.appendChild(src);
  }
  log.appendChild(div);
  log.scrollTop = log.scrollHeight;
  return div;
}

function retireCard(id) {
  if (visibleId === id) visibleId = null;
  for (const div of log.querySelectorAll('.card')) {
    if (div.dataset.pendingId !== id) continue;
    div.classList.add('done');
    div.querySelectorAll('button').forEach(button => button.disabled = true);
  }
}

function addCard(pendingId, card) {
  if (!pendingId || pendingId === visibleId) return;
  if (visibleId) retireCard(visibleId);
  const div = document.createElement('div');
  div.className = 'card';
  div.dataset.pendingId = pendingId;
  const rows = Object.entries(card.rows || card)
    .filter(([k, v]) => typeof v !== 'object')
    .map(([k, v]) => `<tr><td>${esc(k)}</td><td><b>${esc(v)}</b></td></tr>`).join('');
  div.innerHTML = `
    <h4>Требуется подтверждение</h4>
    <table>${rows}</table>
    <div class="ttl">истекает через ${esc(card.ttl_sec || 120)} с · действие: ${esc(card.action || '')}</div>
    <div class="btns">
      <button class="yes">Подтверждаю</button>
      <button>Отменить</button>
    </div>`;
  const [yes, no] = div.querySelectorAll('button');
  const decide = async answer => {
    if (busy || visibleId !== pendingId) return;
    busy = true;
    $('send').disabled = true;
    retireCard(pendingId);
    try {
      const r = await fetch(`${BACKEND}/api/cards/${pendingId}/decision`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ session_id: sessionId, answer }),
      });
      const data = await r.json();
      addMsg('bot', data.text || data.detail || 'Проверьте состояние операции.');
    } catch {
      addMsg('sys', 'Ответ не получен. Проверьте состояние операции.');
    } finally {
      busy = false;
      $('send').disabled = false;
    }
  };
  yes.disabled = no.disabled = busy;
  yes.onclick = () => decide('yes');
  no.onclick = () => decide('no');
  log.appendChild(div);
  visibleId = pendingId;
  log.scrollTop = log.scrollHeight;
}

async function openSession() {
  const user = $('user').value;
  const r = await fetch(`${BACKEND}/api/session`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ user }),
  });
  const data = await r.json();
  if (data.error) { addMsg('sys', `не удалось открыть сессию: ${data.error}`); return; }
  if (visibleId) retireCard(visibleId);
  sessionId = data.session_id;
  $('session-state').textContent = `сессия ${sessionId}`;
  $('session-sub').textContent = `${data.name} · ${data.role}`;
  $('text').disabled = false;
  $('send').disabled = false;
  $('tools').innerHTML = `<b>Видимые инструменты (${(data.visible_tools || []).length})</b>` +
    (data.visible_tools || []).map(t => `<div class="t">${esc(t)}</div>`).join('');
  addMsg('sys', `сессия открыта для ${data.name} (${data.role})`);
}

async function send(text, previous = null) {
  if (busy || (previous && previous.session_id !== sessionId)) return;
  if (!previous) addMsg('user', text);
  const payload = previous || { session_id: sessionId, message: text, message_id: crypto.randomUUID() };
  if (!previous && visibleId) payload.pending_id = visibleId;
  let completed = false;
  log.querySelectorAll('.card button').forEach(b => b.disabled = true);
  busy = true; $('send').disabled = true;
  try {
    const r = await fetch(`${BACKEND}/api/chat`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    });
    const reader = r.body.getReader();
    const dec = new TextDecoder();
    let buf = '';
    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      buf += dec.decode(value, { stream: true });
      let idx;
      while ((idx = buf.indexOf('\n\n')) >= 0) {
        const chunk = buf.slice(0, idx); buf = buf.slice(idx + 2);
        const line = chunk.split('\n').find(l => l.startsWith('data: '));
        if (!line) continue;
        const event = JSON.parse(line.slice(6));
        if (event.type === "done") completed = true;
        handleEvent(event);
      }
    }
    if (!completed) throw new Error('Поток прерван');
  } catch (e) {
    const row = addMsg('sys', 'Связь прервалась. ');
    const retry = document.createElement('button');
    retry.textContent = 'Повторить отправку';
    retry.onclick = () => {
      if (busy || sessionId !== payload.session_id) return;
      retry.disabled = true;
      send(text, payload);
    };
    row.appendChild(retry);
  } finally {
    busy = false; $('send').disabled = false;
    log.querySelectorAll('.card:not(.done) button').forEach(b => b.disabled = false);
  }
}

function handleEvent(ev) {
  if (ev.type === 'reply' && ev.resolved_pending_id) {
    retireCard(ev.resolved_pending_id);
  }
  if (ev.type === 'plan') addMsg('sys', `план: ${ev.agents.join(' → ')}`);
  else if (ev.type === 'card') addCard(ev.pending_id, ev.card);
  else if (ev.type === 'reply') addMsg('bot', ev.text, ev.sources?.length ? `источники: ${ev.sources.join(', ')}` : null);
  else if (ev.type === 'error') addMsg('sys', `ошибка хода: ${ev.detail}`);
}

$('form').onsubmit = e => {
  e.preventDefault();
  if (busy || !sessionId) return;
  const text = $('text').value.trim();
  if (!text) return;
  $('text').value = '';
  send(text);
};
const user = $('user');
const selected = new URL(location.href).searchParams.get('user');
if ([...user.options].some(option => option.value === selected)) user.value = selected;
user.onchange = () => {
  const url = new URL(location.href);
  url.searchParams.set('user', user.value);
  location.assign(url);
};
openSession();
