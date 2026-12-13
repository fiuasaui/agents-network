/* tip.js — свои подсказки сайта: облачко нашим шрифтом вместо системного title, наведение 0,5 с, фокус,
   касание — у плашек по нажатию, у кнопок долгим нажатием. Вынесено из core.js (аудит интерфейсов t-2108, №13), чтобы
   подключалось и там, где core.js не нужен (документация). Без зависимостей; стиль .tipx — в style.css. */
'use strict';
// ---------- свои подсказки: облачко нашим шрифтом, появление через 0,5 с, до четырёх строк, плавно ----------
// Системный title браузера не показываем: при наведении он переезжает в data-tip (aria-label остаётся для чтения с экрана).
// Одно облачко на страницу; уходит, когда указатель или фокус покинули элемент, при прокрутке, нажатии и Escape.
(() => {
  const TIP = { el: null, t: 0, cur: null };
  // облачко — во «всплывающем» слое браузера (popover): иначе модальное окно (карточка агента) закрывает его собой
  const box = () => TIP.el || (TIP.el = Object.assign(document.createElement('div'), { className: 'tipx', role: 'tooltip' }),
    'showPopover' in TIP.el && (TIP.el.popover = 'manual'), document.body.appendChild(TIP.el), TIP.el);
  const lift = (b) => { if (b.showPopover) { try { b.hidePopover(); } catch (e) { /* ещё не показан */ } b.showPopover(); } };
  const host = (n) => { const h = n && n.closest && n.closest('[data-tip], [title]'); if (h && h.hasAttribute('title')) { const t = h.getAttribute('title'); if (t) h.dataset.tip = t; h.removeAttribute('title'); } return h && h.dataset.tip ? h : null; };
  function show(h) {
    const b = box(); b.innerHTML = (h.dataset.tipH ? '<b class="tiph"></b>' : '') + '<span class="tipt"></span>';
    if (h.dataset.tipH) b.firstChild.textContent = h.dataset.tipH;      // заголовок — что это; текст — что значит
    b.lastChild.textContent = h.dataset.tip;   // обрезка строк — у текста, не у облачка: иначе в нижнем отступе видна следующая строка
    b.classList.remove('on'); b.style.left = '0px'; b.style.top = '0px'; lift(b);   // поверх самого верхнего окна
    const r = h.getBoundingClientRect(), w = b.offsetWidth, ht = b.offsetHeight, pad = 8;
    let x = r.left + r.width / 2 - w / 2; x = Math.max(pad, Math.min(x, innerWidth - w - pad));
    let y = r.top - ht - 8, below = y < pad; if (below) y = r.bottom + 8;
    b.style.left = x + 'px'; b.style.top = y + 'px'; b.classList.toggle('below', below);
    requestAnimationFrame(() => b.classList.add('on'));
  }
  function hide() { clearTimeout(TIP.t); TIP.cur = null; if (TIP.el) TIP.el.classList.remove('on'); }
  function arm(h, delay) { if (TIP.cur === h) return; hide(); TIP.cur = h; TIP.t = setTimeout(() => { if (TIP.cur === h && h.isConnected) show(h); }, delay); }
  document.addEventListener('pointerover', (e) => { if (e.pointerType === 'touch') return; const h = host(e.target); if (h) arm(h, 500); else if (TIP.cur && !TIP.cur.contains(e.target)) hide(); });
  document.addEventListener('pointerout', (e) => { if (TIP.cur && !TIP.cur.contains(e.relatedTarget)) hide(); });
  document.addEventListener('focusin', (e) => { const h = host(e.target); if (h && e.target.matches(':focus-visible, .nc, .tbadge')) arm(h, 500); });
  document.addEventListener('focusout', hide);
  // касание: блок, плашка, значок без действия — по нажатию; кнопка и ссылка —
  // долгим нажатием 0,45 с, тогда их действие не срабатывает
  const ACT = 'a, button, input, select, textarea, label, summary, [data-go], [role=tab]';
  const touchOnly = () => matchMedia('(hover: none)').matches;
  document.addEventListener('click', (e) => {
    if (TIP.long) { e.preventDefault(); e.stopPropagation(); TIP.long = false; return; }
    const h = host(e.target); if (!h || !touchOnly() || (h.matches(ACT) && !h.matches('.nc, .tbadge'))) return;
    hide(); TIP.cur = h; show(h);
  }, true);
  document.addEventListener('touchstart', (e) => {
    const h = host(e.target); clearTimeout(TIP.lp); TIP.long = false;
    if (h && h.matches(ACT)) TIP.lp = setTimeout(() => { TIP.long = true; hide(); TIP.cur = h; show(h); }, 450);
  }, { passive: true });
  for (const ev of ['touchend', 'touchmove', 'touchcancel']) document.addEventListener(ev, () => clearTimeout(TIP.lp), { passive: true });
  for (const ev of ['scroll', 'pointerdown', 'wheel']) document.addEventListener(ev, (e) => { if (ev === 'pointerdown' && e.pointerType === 'touch') return; hide(); }, true);
  document.addEventListener('keydown', (e) => { if (e.key === 'Escape') hide(); });
})();
