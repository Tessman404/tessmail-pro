// Tesswork : notifications et pastille de l'icône (iPhone : appli ajoutée à l'écran d'accueil)
self.addEventListener('install', e => self.skipWaiting());
self.addEventListener('activate', e => e.waitUntil(self.clients.claim()));
self.addEventListener('push', e => {
  let d = {};
  try { d = e.data ? e.data.json() : {}; } catch (x) { d = {body: e.data ? e.data.text() : ''}; }
  const jobs = [];
  if (typeof d.badge === 'number' && self.navigator.setAppBadge) jobs.push(d.badge > 0 ? self.navigator.setAppBadge(d.badge) : self.navigator.clearAppBadge());
  jobs.push(self.registration.showNotification(d.title || 'MyStore', {body: d.body || '', icon: '/icon-192.png', badge: '/icon-192.png', tag: d.tag || 'tesswork', data: {sec: d.sec || ''}}));
  e.waitUntil(Promise.all(jobs));
});
self.addEventListener('notificationclick', e => {
  e.notification.close();
  const sec = (e.notification.data || {}).sec || '';
  e.waitUntil(self.clients.matchAll({type: 'window', includeUncontrolled: true}).then(L => {
    for (const c of L) { c.focus(); if (sec) c.postMessage({show: sec}); return; }
    return self.clients.openWindow('/' + (sec ? '#' + sec : ''));
  }));
});
