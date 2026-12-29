'use strict';
const $ = id => document.getElementById(id);
let data = null, busy = false, shownTemp = null;
const fmt = value => Number.isFinite(value) ? value.toFixed(1) : '—';
const stamp = seconds => new Date(seconds*1000).toLocaleString('fr-CA', {timeZone:'America/Toronto'});
function render() {
  if (!data) return;
  const level = data.battery_pct;
  $('battery').textContent = Number.isFinite(level)
    ? 'Batterie de la station : ' + Math.round(level) + ' pour cent.'
    : 'Batterie de la station : niveau indisponible.';
  const c = data.current, f = data.forecast;
  $('source-status').textContent = (data.demo ? 'TEST · données simulées' : 'Station locale · BME680') + ' · Dernière mesure : ' + (c ? stamp(c.time) : 'aucune') + (data.stale ? ' · données anciennes ou indisponibles' : '') + (data.error ? ' · '+data.error : '');
  if (c && (shownTemp === null || Math.abs(c.temperature-shownTemp) > 0.5)) shownTemp = c.temperature;
  $('temperature').textContent = fmt(shownTemp);
  $('humidity').textContent = fmt(c?.humidity);
  $('pressure').textContent = fmt(c ? c.pressure/10 : null);
  $('air-quality').textContent = c?.air_quality || 'Indisponible';
  $('gas-note').textContent = c?.gas != null ? 'Résistance du gaz : '+fmt(c.gas/1000)+' kilo-ohms · évaluation du capteur' : 'Aucune mesure disponible';
  $('general-summary').textContent = f.summary;
  $('trend').textContent = f.note + ' Fiabilité décroissante avec la durée.';
  $('forecast').replaceChildren();
  for (const p of f.hourly.slice(0,12)) {
    const a = document.createElement('article'); a.className='hour';
    const h=document.createElement('h3'); h.textContent=new Date(p.time*1000).toLocaleTimeString('fr-CA',{timeZone:'America/Toronto',hour:'2-digit',minute:'2-digit'});
    const v=document.createElement('strong'); v.textContent=fmt(p.temperature)+' °C';
    const pressure=document.createElement('p'); pressure.textContent=fmt(p.pressure)+' kPa';
    a.append(h,v,pressure);
    if (Number.isFinite(p.precipitation_probability)) { const rain=document.createElement('p'); rain.textContent='Précipitations : '+p.precipitation_probability+' %'; a.append(rain); }
    $('forecast').append(a);
  }
  $('daily-forecast').replaceChildren();
  $('daily-note').textContent=f.daily.length ? (f.probability_note || 'Probabilités indicatives, non calibrées.') : (f.daily_note || 'Historique insuffisant pour une estimation sur trois jours.');
  for (const day of f.daily) {
    const a=document.createElement('article'); a.className='day';
    const h=document.createElement('h3'); h.textContent=new Date(day.date+'T12:00:00Z').toLocaleDateString('fr-CA',{timeZone:'America/Toronto',weekday:'long',day:'numeric',month:'long'});
    const p=document.createElement('p'); p.className='day-condition'; p.textContent=day.description;
    const v=document.createElement('p'); v.textContent='Minimum : '+fmt(day.min)+' degrés Celsius. Maximum : '+fmt(day.max)+' degrés Celsius.';
    const note=document.createElement('p'); note.textContent='Confiance : '+day.confidence.toLowerCase()+'.';
    const rain=document.createElement('p'); rain.textContent='Probabilité de précipitations : '+day.precipitation_probability+' %'+(day.probability_calibrated ? '.' : ' (estimation non calibrée).');
    a.append(h,p,v,rain,note); $('daily-forecast').append(a);
  }
}
async function refresh() {
  if(busy) return;
  busy=true; $('refresh').disabled=true;
  const controller=new AbortController(), timer=setTimeout(()=>controller.abort(),10000);
  try {
    const response=await fetch('/api/stats',{cache:'no-store',signal:controller.signal});
    if(!response.ok) throw new Error('HTTP '+response.status);
    data=await response.json(); render(); $('notice').textContent=''; checkClock();
  } catch {
    $('source-status').textContent = 'Station hors ligne';
    $('battery').textContent = 'Batterie de la station : niveau indisponible.';
    if (!data) $('general-summary').textContent = 'Indisponible';
  } finally {clearTimeout(timer); busy=false; $('refresh').disabled=false;}
}
// The station has no clock battery. Switched off without Internet, it is late afterwards: the phone tells it the time.
let clockTold = 0;
async function checkClock() {
  const phone = Date.now()/1000;
  if (data.demo || !Number.isFinite(data.station_time) || Math.abs(phone-data.station_time) < 90 || phone-clockTold < 600) return;
  clockTold = phone;
  try {
    const response = await fetch('/api/clock', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({time:Date.now()/1000})});
    if ((await response.json()).changed) setTimeout(refresh, 4000);      // the station takes a new reading first
  } catch { clockTold = 0; }
}
$('refresh').onclick=refresh;
$('speak').onclick=()=>{
  if(!('speechSynthesis' in window)){$('notice').textContent='Lecture vocale indisponible.';return;}
  const text=[ $('source-status').textContent, $('battery').textContent, $('notice').textContent, 'Température : '+$('temperature').textContent+' degrés Celsius.', 'Humidité : '+$('humidity').textContent+' pour cent.', 'Pression : '+$('pressure').textContent+' kilopascals.', 'Qualité de l’air : '+$('air-quality').textContent, $('general-summary').textContent, ...Array.from($('daily-forecast').children,a=>a.innerText)].join('. ');
  speechSynthesis.cancel(); const speech=new SpeechSynthesisUtterance(text); speech.lang='fr-CA'; speech.rate=1.5; // Jérôme prefers fast speech
  speech.onerror=()=>{$('notice').textContent='Lecture vocale indisponible.';}; speechSynthesis.speak(speech);
};
// ---- Station voice: website -> station speaker (same as the physical buttons) ----
let voice = null, voiceBusy = false;
const SAY_DONE = {temperature:'Station : température.', humidity:'Station : humidité.', pressure:'Station : pression.', air:'Station : qualité de l’air.', test:'Station : test de la voix.'};
function renderVoice() {
  $('volume-value').textContent = voice ? 'Volume : '+voice.volume_level+' sur 10' : 'Volume : indisponible';
  $('speed-value').textContent = voice ? 'Vitesse : '+voice.speed_level+' sur 10' : 'Vitesse : indisponible';
}
async function voiceRequest(url, body) {
  const options = body ? {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(body)} : {cache:'no-store'};
  try {
    const response = await fetch(url, options);
    const reply = await response.json();
    if (!response.ok || !reply.available) return null;
    voice = reply; renderVoice(); return reply;
  } catch { return null; }
}
// iOS VoiceOver may skip a live message identical to the last one: clear first, then write.
function say(el, text) { el.textContent = ''; setTimeout(() => { el.textContent = text; }, 150); }
const UNAVAILABLE = 'Voix de la station indisponible. Vérifiez que la station est allumée.';
async function loadVoice() { if (!await voiceRequest('/api/voice')) { voice = null; renderVoice(); } }
document.querySelectorAll('[data-say]').forEach(button => button.onclick = async () => {
  const what = button.dataset.say, notice = what === 'test' ? $('voice-notice') : $('station-notice');
  const reply = await voiceRequest('/api/voice/say', {what});
  say(notice, !reply ? UNAVAILABLE : reply.busy ? 'La station parle déjà. Réessayez dans un instant.' : SAY_DONE[what]);
});
document.querySelectorAll('[data-step]').forEach(button => button.onclick = async () => {
  if (voiceBusy) return;
  voiceBusy = true;
  try {
    if (!voice) await loadVoice();
    if (!voice) { say($('voice-notice'), UNAVAILABLE); return; }
    const key = button.dataset.step, value = Math.max(1, Math.min(10, voice[key] + Number(button.dataset.delta)));
    const name = key === 'volume_level' ? 'Volume' : 'Vitesse';
    if (value === voice[key]) { say($('voice-notice'), name+' : '+value+' sur 10, '+(value === 10 ? 'maximum.' : 'minimum.')); return; }
    const reply = await voiceRequest('/api/voice', {[key]: value});
    say($('voice-notice'), reply ? name+' : '+reply[key]+' sur 10.' : UNAVAILABLE);
  } finally { voiceBusy = false; }
});
$('voice-reset').onclick = async () => {
  const reply = await voiceRequest('/api/voice', {reset:true});
  say($('voice-notice'), reply ? 'Volume et vitesse au maximum : 10 sur 10.' : UNAVAILABLE);
};
$('refresh').addEventListener('click', loadVoice);
document.addEventListener('visibilitychange',()=>{if(document.visibilityState==='visible')loadVoice();});
loadVoice();
// ---- Internet option ----
let online = null;
async function onlineRequest(url, body) {
  try {
    const response = await fetch(url, body ? {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(body)} : {cache:'no-store'});
    const reply = await response.json();
    return response.ok ? reply : {error: reply.error || 'Demande refusée.'};
  } catch { return {error:'Station injoignable. Reconnectez votre téléphone au Wi-Fi de la station.'}; }
}
function renderOnline() {
  const on = Boolean(online?.enabled);
  let text = 'État : indisponible.';
  if (online) {
    if (!on) text = 'État : hors ligne. La station utilise seulement ses propres mesures.'+(online.network ? ' Le Wi-Fi « '+online.network+' » est enregistré.' : '')+(online.last_error ? ' '+online.last_error : '');
    else {
      text = 'État : en ligne'+(online.network ? ', avec le Wi-Fi « '+online.network+' ».' : '.');
      text += online.busy ? ' Mise à jour en cours.' : online.last_success ? ' Dernière mise à jour réussie : '+stamp(online.last_success)+'.' : ' Aucune mise à jour réussie pour le moment.';
      if (online.last_error) text += ' Dernier essai : '+online.last_error;
    }
  }
  if ($('online-status').textContent !== text) $('online-status').textContent = text;
  // A saved Wi-Fi needs no typing: only the "activate" button is left.
  $('online-setup').hidden = on || Boolean(online?.network); $('online-save').hidden = on; $('online-sync').hidden = !on; $('online-off').hidden = !on;
  $('online-forget').hidden = !online?.network;
  if (!on && online?.networks?.length) fillNetworks(online.networks);
}
let shownNetworks = '';
function fillNetworks(networks) {
  const key = JSON.stringify(networks.map(n => n.name));
  if (key === shownNetworks) return;          // do not disturb a choice in progress
  shownNetworks = key;
  const option = (text, value) => { const o = document.createElement('option'); o.textContent = text; o.value = value; return o; };
  $('online-list').replaceChildren(option('Choisir dans la liste', ''),
    ...networks.map((n, i) => option(n.name+', signal '+n.signal+(n.password ? '' : ', sans mot de passe'), String(i))),
    option('Autre Wi-Fi, écrire le nom', 'other'), option('Câble réseau, sans Wi-Fi', 'cable'));
  $('online-list').networks = networks;
  $('online-choice').hidden = false; chooseNetwork();
}
function chooseNetwork() {
  const list = $('online-list'), picked = list.networks?.[list.value];
  $('online-name').hidden = list.value !== 'other';
  $('online-secret').hidden = !(list.value === 'other' || picked?.password);
}
$('online-list').onchange = chooseNetwork;
function searchDone(reply) {
  online = reply; renderOnline();
  if (reply.networks.length) { say($('online-notice'), reply.networks.length+' Wi-Fi trouvé'+(reply.networks.length > 1 ? 's' : '')+'. Choisissez le vôtre dans la liste.'); $('online-list').focus(); }
  else say($('online-notice'), 'Aucun Wi-Fi trouvé. Écrivez le nom du Wi-Fi.');
}
$('online-scan').onclick = async () => {
  say($('online-notice'), 'Recherche en cours.');
  const reply = await onlineRequest('/api/online/scan', {});
  if (reply.error) { say($('online-notice'), reply.error); return; }
  if (!reply.needs_pause) { searchDone(reply); return; }
  $('online-scan-pause').hidden = false; $('online-scan-pause').focus();
  say($('online-notice'), 'La station doit couper son propre Wi-Fi environ une minute pour chercher. Votre téléphone sera déconnecté. Appuyez sur Chercher en coupant la station pour continuer, ou écrivez le nom du Wi-Fi.');
};
$('online-scan-pause').onclick = async () => {
  const reply = await onlineRequest('/api/online/scan', {pause:true});
  say($('online-notice'), reply.error || 'Recherche lancée. Dans environ une minute, reconnectez votre téléphone au Wi-Fi de la station, puis appuyez sur Actualiser. La liste sera ici.');
};
$('online-forget').onclick = async () => {
  const reply = await onlineRequest('/api/online/forget', {});
  if (reply.error) { say($('online-notice'), reply.error); return; }
  online = reply; renderOnline(); $('online-scan').focus();
  say($('online-notice'), 'Wi-Fi et mot de passe effacés de la station. Mode hors ligne.');
};
async function loadOnline() { const reply = await onlineRequest('/api/online'); online = reply.error ? null : reply; renderOnline(); }
$('online-show').onclick = () => {
  const field = $('online-password'), show = field.type === 'password';
  field.type = show ? 'text' : 'password';
  $('online-show').setAttribute('aria-pressed', String(show));
};
$('online-save').onclick = async () => {
  let ssid = '', password = '';
  if (!online?.network) {
    const list = $('online-list'), picked = list.networks?.[list.value];
    if (list.networks && list.value === '' ) { say($('online-notice'), 'Choisissez d’abord votre Wi-Fi dans la liste.'); list.focus(); return; }
    ssid = picked ? picked.name : list.value === 'cable' ? '' : $('online-ssid').value;
    password = picked && !picked.password ? '' : $('online-password').value;
    if (picked?.password && !password) { say($('online-notice'), 'Entrez le mot de passe de ce Wi-Fi.'); $('online-password').focus(); return; }
  }
  const reply = await onlineRequest('/api/online', {ssid, password});
  if (reply.error) { say($('online-notice'), reply.error); return; }
  $('online-password').value = ''; online = reply; renderOnline(); $('online-sync').focus();
  say($('online-notice'), 'Mode en ligne activé. La première mise à jour se fera cette nuit, ou maintenant avec le bouton Mettre à jour maintenant.');
};
$('online-sync').onclick = async () => {
  const reply = await onlineRequest('/api/online/sync', {});
  say($('online-notice'), reply.error || 'Mise à jour lancée. Sans câble réseau, le Wi-Fi de la station s’arrête pendant quelques minutes. Reconnectez ensuite votre téléphone à la station.');
};
$('online-off').onclick = async () => {
  const reply = await onlineRequest('/api/online', {enabled:false});
  if (reply.error) { say($('online-notice'), reply.error); return; }
  online = reply; renderOnline(); $('online-save').focus();
  say($('online-notice'), 'Mode hors ligne.'+(reply.network ? ' La station garde votre Wi-Fi : pour revenir en ligne, un seul bouton suffit.' : ''));
};
loadOnline();
setInterval(loadOnline, 60000);
$('refresh').addEventListener('click', loadOnline);
setInterval(refresh,60000);
document.addEventListener('visibilitychange',()=>{if(document.visibilityState==='visible')refresh();});
window.addEventListener('online',refresh);
refresh();
