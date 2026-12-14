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
    data=await response.json(); render(); $('notice').textContent='';
  } catch {
    $('source-status').textContent = 'Station hors ligne';
    $('battery').textContent = 'Batterie de la station : niveau indisponible.';
    if (!data) $('general-summary').textContent = 'Indisponible';
  } finally {clearTimeout(timer); busy=false; $('refresh').disabled=false;}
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
setInterval(refresh,60000);
document.addEventListener('visibilitychange',()=>{if(document.visibilityState==='visible')refresh();});
window.addEventListener('online',refresh);
refresh();
