'use strict';
const $ = id => document.getElementById(id);
const percent = value => value == null ? 'N/A' : value + '%';
function el(tag, text = '', cls = '') {
  const node = document.createElement(tag);
  node.className = cls;
  node.textContent = text;
  return node;
}
function button(label, fn, cls) {
  const b = el('button', label, cls);
  b.type = 'button';
  b.onclick = () => run(b, fn);
  return b;
}
const tag = (text, tone='') => el('span', text, 'tag ' + tone);
function bar(...nodes) {
  const div = el('div', '', 'bar');
  div.append(...nodes);
  return div;
}
function detail(title, text) {
  const d = el('details');
  d.append(el('summary', title), el('pre', text));
  return d;
}
function buttons(...children) {
  const div = el('div', '', 'actions');
  div.append(...children);
  return div;
}
function show(title, ...children) {
  $('modalTitle').textContent = title;
  $('content').replaceChildren(...children);
  if (!$('modal').open) $('modal').showModal();
}
$('close').onclick = () => $('modal').close();
let token, stream, noticeTimer, state, fetching, reconnect;
function notify(text) {
  $('notice').textContent = text;
  $('notice').hidden = false;
  clearTimeout(noticeTimer);
  noticeTimer = setTimeout(() => { $('notice').hidden = true; }, 5000);
}
function lock() {
  token = null;
  stream?.close();
  clearTimeout(reconnect);
  location.reload();
}
$('logout').onclick = lock;
async function request(action, fields = {}) {
  const r = await fetch('/api', {method:'POST', headers:{'Content-Type':'application/json', Authorization:'Bearer ' + token},
    body:JSON.stringify({action,...fields}), cache:'no-store'});
  if (r.status === 403 && state) lock();
  if (!r.ok) {
    const data = await r.json().catch(() => ({}));
    throw new Error(data.message || (data.error === 'TimeoutError' ? 'Timed out. Check status before retrying.' :
      'Request not completed. Check inputs and node status.'));
  }
  return action === 'export' ? r : r.json();
}
async function run(b, fn) {
  if (b.disabled) return;
  b.disabled = true;
  try {
    await fn();
    await refresh();
  } catch (error) {
    if ($('modal').open) $('content').append(el('p', error.message, 'error'));
    else notify(error.message);
  } finally {b.disabled = false;}
}
function formAction(form, fn) {
  form.onsubmit = e => {
    e.preventDefault();
    run(form.querySelector('button'), () => fn(Object.fromEntries(new FormData(form))));
  };
}
function promptForm(title, fields, submit, fn) {
  const form = el('form');
  for (const [name, label, options] of fields) {
    const wrapper = el('label', label);
    const input = el(options ? 'select' : 'input');
    input.name = name;
    input.required = !label.includes('optional');
    if (options) options.forEach(value => input.add(new Option(value)));
    wrapper.append(input);
    form.append(wrapper);
  }
  form.append(el('button', submit, 'primary'));
  formAction(form, async data => {
    await fn(data);
    $('modal').close();
  });
  show(title, form);
}
function on(id, fn) { $(id).onclick = () => run($(id), fn); }
function list(id, rows, empty) {
  $(id).replaceChildren(...(rows.length ? rows : [el('p', empty, 'empty')]));
}
function connection(text, live = false) {
  $('network').textContent = text;
  $('network').classList.toggle('live', live);
}
async function connect() {
  try {
    const ticket = await request('stream');
    stream = new EventSource('/events/' + ticket);
    stream.onmessage = () => refresh().catch(error => notify(error.message));
    stream.onopen = () => connection('Live', true);
    stream.onerror = retry;
  } catch { retry(); }
}
function retry() {
  stream?.close();
  connection('Reconnecting');
  clearTimeout(reconnect);
  reconnect = setTimeout(connect, 3000);
}
$('login').onsubmit = async e => {
  e.preventDefault();
  token = $('login').elements.token.value.trim();
  $('login').reset();
  try {
    await refresh();
    $('lock').hidden = true;
    $('app').hidden = false;
    $('messages').scrollTop = $('messages').scrollHeight;
    connect();
  } catch { $('loginError').textContent = 'Check the session token and owner connection.'; }
};
let tab = 'chat';
for (const b of document.querySelectorAll('nav button')) {
  b.onclick = () => {
    document.querySelector('nav [aria-current]').removeAttribute('aria-current');
    b.setAttribute('aria-current','page');
    $(tab).hidden = true;
    tab = b.dataset.tab;
    $(tab).hidden = false;
    $('title').textContent = b.textContent;
    b.scrollIntoView({block:'nearest',inline:'nearest'});
  };
}
function refresh() {
  if (!fetching) fetching = request('state').then(next => {
    const changed = (...names) => names.some(name => JSON.stringify(state?.[name]) !== JSON.stringify(next[name]));
    for (const id of ['node','epoch','ctx','hit','model']) {
      $(id).textContent = ['ctx','hit'].includes(id) ? percent(next[id]) : next[id];
    }
    $('pending').textContent = next.pending ? next.pending + ' pending' : 'Enter to send · Shift + Enter for a new line';
    if (changed('messages')) renderChat(next);
    if (changed('inbox')) list('inbox', next.inbox.map(r => detail('#' + r.event_id + ' · ' + r.source, r.body)), 'No recent notices.');
    if (changed('rows','paused','totals','budget')) renderWorkers(next);
    if (changed('questions')) renderQuestions(next.questions);
    if (changed('identity')) renderIdentity(next);
    if (changed('history','recovered','scopes','private','focus')) renderMemory(next);
    if (changed('engine','model')) renderEngines(next);
    if (changed('skills')) list('skills', Object.entries(next.skills).map(([k,v]) => detail(k,v)), 'No staged skills.');
    if (changed('vault','maintenance')) renderVault(next);
    if (changed('private','focus','vault','epoch')) {
      const overdue = Object.entries(next.vault.targets || {}).filter(([,v]) => v.overdue || v.drill_due).map(([k])=>k);
      const notes = [];
      if (next.private) notes.push('Private recall active · rotate to unlock tools.');
      else if (next.focus) notes.push('Private recall allowed for ' + next.focus + ' in epoch ' + next.epoch + '.');
      if (overdue.length) notes.push('Backup or recovery test due: ' + overdue.join(', '));
      $('warning').textContent = notes.join('  /  ');
      if (next.private) $('warning').append(button('Rotate epoch', async () => {
        if (confirm('Archive this epoch and apply pending identity edits? The global state will be preserved.')) {
          await request('rotate', {epoch:next.epoch, confirmed:true});
        }
      }));
      else if (next.focus) $('warning').append(button('Revoke access', () => request('revoke',{epoch:next.epoch})));
      $('warning').hidden = !notes.length;
    }
    state = next;
  }).finally(() => {fetching = null;});
  return fetching;
}
function renderChat(s) {
  const box = $('messages');
  const end = box.scrollHeight - box.clientHeight - box.scrollTop < 80;
  const nodes = s.messages.map(m => {
    const item = el('div', '', 'message ' + m.sender);
    const meta = el('div', '', 'meta');
    const time = new Date(m.ts).toLocaleString(undefined, {month:'short', day:'numeric', hour:'2-digit', minute:'2-digit'});
    meta.append(el('strong', m.sender === 'assistant' ? 'ROOT' : m.sender === 'user' ? 'Pilot' : 'System'),
      el('span', time), el('span', '#' + m.id));
    item.append(meta, el('div', m.content, 'body'));
    return item;
  });
  if (!nodes.length) {
    const blank = el('div','','empty');
    blank.append(el('h2','Start a conversation'), el('p','Ask ROOT a question or describe a task. Messages stay in this node’s history.'));
    nodes.push(blank);
  }
  box.replaceChildren(...nodes);
  if (end) box.scrollTop = box.scrollHeight;
}
formAction($('send'), async ({text}) => {
  if (!text.trim()) return;
  await request('message',{text});
  $('send').reset();
  $('send').elements.text.focus();
  $('messages').scrollTop = $('messages').scrollHeight;
});
$('send').elements.text.onkeydown = e => {
  if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) {e.preventDefault(); $('send').requestSubmit();}
};
function renderWorkers(s) {
  const decisions = [];
  list('workers', s.rows.map(row => {
    const pid = row.pid;
    const item = el('div','','item');
    const paused = s.paused.includes(pid);
    item.append(bar(el('h3',pid + ' · ' + row.workbench),tag(paused ? 'PAUSED' : row.state)),
      el('p',row.harness + ' · ' + row.tokens_used + ' tokens · ' + (row.cost_usd == null ? 'unknown' : '$'+row.cost_usd.toFixed(6))));
    if (row.blocked_reason) item.append(el('p',row.blocked_reason));
    const actions = [];
    const submit = (action, answer='') => request(action,{pid,answer}).then(notify);
    const note = (label, action) => button(label, () => promptForm(label + ' ' + pid,
      [['answer','Message to worker']], label, data => submit(action, data.answer)));
    if (row.state === 'BLOCKED_APPROVAL') actions.push(button('Review', async () => {
      const review = await request('review',{pid});
      show('Review ' + pid, el('pre',review), buttons(button('Approve and resume', async () => {
        await submit('approve');
        $('modal').close();
      }, 'primary')));
    }));
    if (row.state === 'BLOCKED_QUESTION') actions.push(note('Answer','resume'));
    if (row.state === 'RUNNING') {
      actions.push(note('Steer','steer'));
      if (row.harness !== 'native_lite') actions.push(button(paused ? 'Continue' : 'Pause', () => submit(paused ? 'continue':'pause')));
    }
    if (actions.length || row.state === 'VERIFYING') {
      actions.push(button('Kill', () => {if (confirm('Kill ' + pid + '?')) return submit('kill');}, 'danger'));
      item.append(buttons(...actions));
    }
    if (row.state.startsWith('BLOCKED')) {
      const d = el('div','','item');
      d.append(el('strong',pid), el('p',row.blocked_reason), buttons(button('Open process', () => {
        document.querySelector('[data-tab="processes"]').click();
        item.scrollIntoView({block:'center'});
      })));
      decisions.push(d);
    }
    return item;
  }), 'No processes recorded.');
  list('decisions', decisions,'Nothing awaiting your review.');
  const b = s.budget, money = n => n == null ? 'unset' : '$'+(n/1000000).toFixed(6);
  const daily = el('div','','item');
  daily.append(el('strong', b.day+' · confirmed '+money(b.confirmed_micros)),
    el('p','Available '+money(b.remaining_micros)+' · reserved '+money(b.held_micros)),
    el('p', ['measured','estimated','free','unknown'].map(k => k+': '+(b.by_price[k] || 0)).join(' · ')));
  if (b.outstanding.length) daily.append(el('p',b.outstanding.length+' unsettled across days — inspect entity budget'));
  list('usage', [daily,...Object.entries(s.totals).map(([k,v]) => {
    const item = el('div','','item');
    item.append(bar(el('strong',k),tag('$'+v.usd.toFixed(6)+(v.unknown ? ' + '+v.unknown+' unknown' : ''))),el('p',v.tokens + ' tokens · cached: ' + (v.cached ?? 'unknown')));
    return item;
  })], 'No reported usage.');
}
function renderQuestions(questions) {
  list('questions', questions.map(q => {
    const item = el('div','','item');
    const latest = q.messages.filter(m=>m.who === 'assistant').at(-1);
    item.append(tag(q.status), el('p',latest.text));
    const reply = (decision,text='') => request('respond',{thread:q.id,decision,text});
    item.append(buttons(button('Talk', async () => {
      await reply('talk');
      promptForm('Share your interpretation',[['text','Your view · this is not an approval']], 'Save view', d=>reply('view',d.text));
      $('content').prepend(el('p',latest.text));
    }),button('Later',()=>reply('defer'))));
    if (q.messages.length > 1) item.append(detail('Discussion',q.messages.map(m=>m.who+' · '+m.action+'\n'+m.text).join('\n')));
    return item;
  }), 'No open questions.');
}
function renderIdentity(s) {
  for (const [name, value] of Object.entries(s.identity)) {
    let editor = $('field'+name);
    if (!editor) {
      const box = el('article');
      const count = el('small');
      editor = el('textarea');
      editor.id = 'field'+name;
      editor.setAttribute('aria-label',name);
      editor.oninput = () => {
        editor.dataset.dirty = 'yes';
        count.textContent = '≈ ' + Math.ceil(editor.value.length/4) + ' tokens · ' + editor.value.split('\n').length + ' lines';
      };
      const save = async rotate => {
        const text = editor.value;
        const rev = await request('identity',{name,text,revision:editor.dataset.rev,rotate});
        if (text === editor.value) editor.dataset.dirty = '';
        editor.dataset.rev = rev;
        notify(rotate ? 'Saved and rotated.' : 'Saved for the next epoch.');
      };
      box.append(bar(el('h2',name), count),editor,buttons(
        button('Save (Next Epoch)', ()=>save(false),'primary'),
        button('Save & Hot-Rotate', ()=>save(true)),
        button('History', async ()=>show(name+' · history',el('pre',await request('history',{name}) || 'No versions yet.')))));
      $('editors').append(box);
    }
    if (!editor.dataset.dirty) {
      editor.value = value.text;
      editor.dataset.rev = value.revision;
      editor.oninput();
      editor.dataset.dirty = '';
    }
  }
}
function renderMemory(s) {
  $('memoryState').textContent = s.recovered ? 'Recovery tested' : 'Local memory · recovery not tested';
  $('focus').hidden = s.private;
  const scope = $('scope').value;
  $('scope').replaceChildren(...s.scopes.map(n=>new Option(n)));
  if (s.scopes.includes(scope)) $('scope').value = scope;
  list('history', s.history.slice().reverse().map(row => {
    const title = row.kind === 'version' ? row.layer+' · '+row.status+' · '+row.claim : row.kind+' · '+(row.case || row.text || row.action);
    return detail(title,JSON.stringify(row,null,2));
  }), 'No recorded episodes or observations.');
}
on('focus', async () => {
  const scope = $('scope').value, epoch = state.epoch;
  if (!confirm('Allow ROOT to send private results from ' + scope + ' to its provider in epoch ' + epoch + '?')) return;
  await request('focus',{scope,epoch});
  notify('Private recall allowed for this epoch.');
});
on('reflect', async ()=>notify((await request('reflect'))+' observation versions added.'));
on('addEpisode', () => {
  const scope = $('scope').value;
  promptForm('Episode · ' + scope, [
    ['events','Message IDs · comma separated'],['case','Distinct incident'],['context','Context'],['outcome','Outcome'],
    ['topic','Topic'],['layer','Layer',['Personality','Relationship']],
    ['basis','Evidence type',['experience','choice','mandatory','assignment','pilot','self','state']],
    ['alternatives','Real alternatives · comma separated (optional)'],['choice','Observed choice (optional)']
  ],'Record episode',async episode=>{
    episode.events = episode.events.split(',').map(Number);
    episode.alternatives = episode.alternatives.split(',').map(v=>v.trim()).filter(Boolean);
    await request('episode',{scope,episode});
  });
});
function renderEngines(s) {
  const form = $('engine');
  if (!form.dataset.dirty) {
    for (const k of ['provider','model','base_url']) form.elements[k].value = s.engine[k] || '';
    form.dataset.rev = s.engine.revision;
  }
  $('runningModel').textContent = s.model;
  $('planUsage').hidden = s.provider !== 'chatgpt';
  form.elements.provider.onchange = () => {
    const plan = form.elements.provider.value === 'chatgpt';
    for (const field of ['model','base_url','key']) form.elements[field].disabled = plan;
    form.querySelector('button').disabled = plan;
  };
  form.elements.provider.onchange();
  list('binaries',Object.entries(s.engine.installed).map(([name, ok]) =>
    bar(el('strong',name), tag(ok?'Installed':'Not found',ok?'ok':''))));
}
$('engine').oninput = () => {$('engine').dataset.dirty = 'yes';};
formAction($('engine'), async data => {
  const form = $('engine');
  try {
    notify(await request('engine',{...data,revision:form.dataset.rev}));
    form.dataset.dirty = '';
  } finally { form.elements.key.value = ''; }
});
on('probe',async ()=>{
  if (!confirm('Make two potentially billable calls with synthetic data to the active engine?')) return;
  const result = await request('probe',{confirmed:true});
  $('probeResult').textContent = percent(result.first)+' → '+percent(result.second)+' · '+(result.cached_tokens ?? 'N/A')+' cached tokens';
});
function receipt(value) {
  $('receipt').hidden = false;
  $('receipt').textContent = value;
}
function renderVault(s) {
  const targets = Object.entries(s.vault.targets || {});
  $('key').textContent = 'Private key · ' + (s.vault.key || 'unknown');
  $('policy').textContent = targets.length ? 'Age is measured from the latest usable copy. Disconnect removable media after verifying it.' :
    s.vault.error || 'Configure continuity.toml and enroll this node before sending any copies.';
  $('vaultActions').hidden = !targets.length;
  list('targets',targets.map(([name,t])=>{
    const item = el('div','','target');
    const age = t.age_s === null ? 'No usable copy' : Math.floor(t.age_s/3600)+'h '+Math.floor((t.age_s%3600)/60)+'m old';
    const mark = value => value == null ? 'Not tested' : value ? 'Passed' : 'Failed';
    item.append(bar(el('h3',name),tag(t.kind)), bar(el('p',age),tag(t.overdue?'Overdue':'Current',t.overdue?'warn':'ok')));
    if (t.available === false) item.append(el('p','Media absent or unrecognized','error'));
    item.append(el('p','Write · '+(t.written == null ? 'None' : t.written ? 'Complete' : 'Failed')),
      el('p','Integrity · '+mark(t.integrity)),el('p','Restore · '+mark(t.restored)+(t.drill_due?' · Due':'')),
      detail('Generations','Latest: '+(t.latest || '—')+'\nUsable: '+(t.usable || '—')+'\nTested: '+(t.drill_id || '—')));
    if (t.error) item.append(el('p',t.error,'error'));
    if (t.testable) item.append(buttons(button('Test Recovery', async () => {
      const result = await request('drill',{target:name,generation:t.testable});
      receipt(name+' · '+result.id+' · '+(result.restored?'Restored offline':'Test failed'));
    })));
    return item;
  }), '');
  list('maintenance',Object.entries(s.maintenance).map(([k,v])=>el('p',k+' · '+v)), 'No background checks reported.');
}
on('backup', async () => {
  if (!confirm('Send encrypted snapshots to all configured targets now?')) return;
  const rows = await request('backup');
  receipt(rows.map(r=>r.target+' · '+(r.integrity?'Verified':r.error)+' · '+r.sha256).join('\n'));
});
on('export', async () => {
  const r = await request('export');
  const sha = r.headers.get('X-Capsule-SHA256');
  const link = el('a');
  link.href = URL.createObjectURL(await r.blob());
  link.download = 'aos-'+sha.slice(0,12)+'.cms';
  link.click();
  setTimeout(()=>URL.revokeObjectURL(link.href),30000);
  receipt('Keep this receipt separately. SHA-256: '+sha);
});
