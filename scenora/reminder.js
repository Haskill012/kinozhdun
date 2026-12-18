// Keep the vendored Scenora Telegram and iOS components intact.
const renderTelegram = window.paint;
window.paint = (ms, title, series = false) => {
  document.getElementById('arrival')?.remove();
  renderTelegram(ms < 3910 ? ms : Math.max(3909, ms - 720), title, series);
  const reply = document.querySelector('[data-mid="2"]');
  if (reply) {
    reply.hidden = false;
    reply.style.removeProperty('display');
  }
  if (!reply || ms < 4000) return;
  const arrival = reply.cloneNode(true);
  arrival.id = 'arrival';
  arrival.dataset.mid = '3';
  const walker = document.createTreeWalker(arrival, NodeFilter.SHOW_TEXT);
  const messages = [];
  while (walker.nextNode()) {
    const node = walker.currentNode;
    if (node.textContent.trim() && !node.textContent.includes('14:04')) messages.push(node);
  }
  if (!messages.length) return;
  messages[0].textContent = series ? 'Вышла новая серия!' : 'Премьера состоялась!';
  for (const node of messages.slice(1)) node.textContent = '';
  arrival.style.opacity = Math.min(1, (ms - 4000) / 180);
  arrival.style.transform = 'translateY(' + Math.max(0, (4200-ms)/14) + 'px)';
  reply.hidden = true;
  reply.style.display = 'none';
  reply.after(arrival);
  const cta = document.querySelector('#cta');
  if (cta) cta.textContent = 'Открой бота под видео';
};
