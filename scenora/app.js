/* КиноЖдун · Scenora — vanilla renderer for the Telegram iOS 1:1 screen.
   Exposes window.paint(ms, title, series) driven frame by frame from capture.py.
   v2: animated camera (zoom/punch-ins), spring entrances, tap ripples. */
(function () {
  'use strict';
  var clamp = function (x) { return Math.max(0, Math.min(1, x)); };
  var ease = function (x) { return 1 - Math.pow(1 - clamp(x), 3); };
  function easeIo(p) { return p < .5 ? 4 * p * p * p : 1 - Math.pow(-2 * p + 2, 3) / 2; }
  function easeOut(p) { return 1 - Math.pow(1 - p, 3); }
  function easeBack(p, c1) { c1 = c1 == null ? 1.4 : c1; var c3 = c1 + 1; return 1 + c3 * Math.pow(p - 1, 3) + c1 * Math.pow(p - 1, 2); }
  function applyEase(name, p) { return name === 'out' ? easeOut(p) : name === 'back' ? easeBack(p, 1.2) : name === 'io' ? easeIo(p) : p; }

  /* ---------- timeline (matches the production guide.wav script) ---------- */
  var TYPE_END = 1040, PRESS = [890, 1040];
  var M1 = 1050;                       /* user sends the title */
  var TYPING_SHOW = 1150, M2 = 1660;   /* bot typing, then bot ack */
  var BTN_PRESS = [2750, 3040], TRACKED = 3070;
  var M3 = 3150;                       /* «🍿 МОЙ КИНОЖДУН» */
  var NOTICE = 3910, ARRIVAL = 4000, CTA = 5400;

  /* ---------- camera choreography ----------
     [time ms, scale, focus x, focus y, easing from previous keyframe]
     focus = page point (394x570) that lands in the viewport centre. */
  var CAM = [
    [0,    1.000, 197, 285, 'io'],
    [700,  1.080, 197, 300, 'io'],
    [1150, 1.080, 197, 300, 'io'],
    [1450, 1.200, 182, 292, 'out'],
    [1800, 1.300, 167, 288, 'back'],
    [2520, 1.300, 167, 288, 'io'],
    [2780, 1.300, 167, 296, 'out'],
    [3120, 1.300, 167, 296, 'io'],
    [3420, 1.300, 167, 298, 'io'],
    [3870, 1.300, 167, 298, 'io'],
    [4320, 1.000, 197, 285, 'io'],
    [4720, 1.000, 197, 285, 'io'],
    [5120, 1.250, 161, 300, 'out'],
    [5420, 1.250, 161, 300, 'io'],
    [5820, 1.000, 197, 285, 'io'],
    [6300, 1.000, 197, 285, 'io'],
    [7650, 1.030, 197, 285, 'io']
  ];
  function camAt(ms) {
    if (ms <= CAM[0][0]) return { s: CAM[0][1], x: CAM[0][2], y: CAM[0][3] };
    for (var i = 1; i < CAM.length; i++) {
      if (ms <= CAM[i][0]) {
        var a = CAM[i - 1], b = CAM[i];
        var e = applyEase(b[4], (ms - a[0]) / (b[0] - a[0]));
        return { s: a[1] + (b[1] - a[1]) * e, x: a[2] + (b[2] - a[2]) * e, y: a[3] + (b[3] - a[3]) * e };
      }
    }
    var L = CAM[CAM.length - 1];
    return { s: L[1], x: L[2], y: L[3] };
  }

  var CHECK_SVG = '<svg width="14" height="10" viewBox="0 0 14 10"><path d="M1.3 5.4l2.6 2.4L8.2 3.4" fill="none" stroke="#19c700" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"/><path d="M6.6 5.4l2.6 2.4 4.3-4.4" fill="none" stroke="#19c700" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"/></svg>';

  /* ---------- static DOM ---------- */
  function el(tag, cls, html) {
    var n = document.createElement(tag);
    if (cls) n.className = cls;
    if (html != null) n.innerHTML = html;
    return n;
  }
  function icon(href, size) { return '<svg width="' + size + '" height="' + size + '" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round">' + href + '</svg>'; }

  var stage = document.createElement('div');
  stage.id = 'stage';
  document.body.appendChild(stage);

  var phone = document.getElementById('phone');
  if (!phone) {
    phone = document.createElement('div');
    phone.id = 'phone';
    stage.appendChild(phone);
  }
  phone.innerHTML =
    '<div class="wallpaper"></div>' +
    '<div class="statusbar"><span class="time">9:41</span><span class="icons">' +
      '<svg width="17" height="11" viewBox="0 0 17 11" fill="#000"><rect x="0" y="7" width="3" height="4" rx="1"/><rect x="4.5" y="5" width="3" height="6" rx="1"/><rect x="9" y="3" width="3" height="8" rx="1"/><rect x="13.5" y="0.5" width="3" height="10.5" rx="1"/></svg>' +
      '<svg width="16" height="12" viewBox="0 0 16 12" fill="none" stroke="#000" stroke-width="1.9" stroke-linecap="round"><path d="M2.1 5.6a8.3 8.3 0 0 1 11.8 0"/><path d="M4.6 8.3a4.6 4.6 0 0 1 6.8 0"/><path d="M7.1 10.9a1.9 1.9 0 0 1 1.8 0"/></svg>' +
      '<svg width="24" height="12" viewBox="0 0 24 12"><rect x="0.5" y="0.5" width="19" height="11" rx="3.2" fill="none" stroke="#000" stroke-opacity=".35"/><rect x="2" y="2" width="13.5" height="8" rx="2" fill="#000"/><path d="M21.5 4v4c1.1-.2 1.8-.6 1.8-2s-.7-1.8-1.8-2z" fill="#000" fill-opacity=".35"/></svg>' +
    '</span></div>' +
    '<div class="navbar">' +
      '<div class="back"><svg width="22" height="22" viewBox="0 0 22 22" fill="none" stroke="#0088ff" stroke-width="2.6" stroke-linecap="round" stroke-linejoin="round"><path d="M14.5 2.5L6 11l8.5 8.5"/></svg></div>' +
      '<div class="avatar"><img alt="" src="avatar.jpg"></div>' +
      '<div class="titles"><div class="title">КиноЖдун</div><div class="sub" id="navsub">бот</div></div>' +
    '</div>' +
    '<div class="messages" id="messages">' +
      '<div class="row me newgroup" id="row1"><span class="bubble" id="b1"><span id="t1"></span><span class="meta"><span id="time1">14:04</span><span class="checks">' + CHECK_SVG + '</span></span><span class="tail"></span></span></div>' +
      '<div class="row in newgroup" id="row2"><span class="stack"><span class="bubble" id="b2"><span id="t2"></span><span class="meta">14:04</span></span><span class="btn" id="btn" style="display:none"><span class="ok" id="ok" style="display:none">✓&nbsp;</span><span id="btnt"></span></span></span></div>' +
      '<div class="row in samegroup" id="rowT"><span class="typing" id="typing" style="display:none"><i></i><i></i><i></i></span></div>' +
      '<div class="row in samegroup" id="row3"><span class="bubble" id="b3"><span id="t3"></span><span class="meta">14:04</span><span class="tail"></span></span></div>' +
      '<div class="row in samegroup" id="rowA"><span class="bubble" id="bA" style="display:none"><span id="tA"></span><span class="meta">14:04</span><span class="tail"></span></span></div>' +
    '</div>' +
    '<div class="inputbar">' +
      '<div class="ico">' + icon('<circle cx="8" cy="8" r="6.3"/><path d="M5.8 6.9h.02M10.2 6.9h.02" stroke-width="1.9"/><path d="M5.6 10.2c.8 1.1 4 1.1 4.8 0"/>', 17) + '</div>' +
      '<div class="field"><span id="draft"></span><span class="ph" id="ph">Сообщение</span></div>' +
      '<div class="ico">' + icon('<path d="M13 8.2l-7.2 7.2a4.6 4.6 0 0 1-6.5-6.5l7.5-7.5a3.2 3.2 0 0 1 4.5 4.5L4.1 13a1.8 1.8 0 0 1-2.5-2.5l6.7-6.8"/>', 16) + '</div>' +
      '<div class="send" id="send"><span id="sendico"><svg width="17" height="17" viewBox="0 0 20 20" fill="#fff"><path d="M2.2 9.6L17.8 2c.6-.3 1.3.4 1 1l-2.2 11.6c-.1.6-.9.9-1.4.5l-3.6-2.9-2 3.2c-.3.5-1.1.3-1.1-.3l-.7-5.4L2.2 9.6z"/></svg></span><span class="ring" id="sring"></span></div>' +
    '</div>';

  var notice = el('div', null, null);
  notice.id = 'notice';
  notice.style.display = 'none';
  notice.innerHTML =
    '<div class="card"><div class="avatar"><img alt="" src="avatar.jpg"></div>' +
    '<div class="body"><div class="head"><span class="app">Telegram</span><span class="when">сейчас</span></div>' +
    '<div class="title">КиноЖдун</div><div class="text" id="ntext"></div></div></div>' +
    '<span>Пример уведомления</span>';
  stage.appendChild(notice);

  var cta = el('div', null, 'Открой бота кнопкой под видео');
  cta.id = 'cta';
  cta.style.display = 'none';
  stage.appendChild(cta);

  var $ = function (id) { return document.getElementById(id); };
  function show(el, on) { el.style.display = on ? '' : 'none'; }

  var PLANE = '<svg width="17" height="17" viewBox="0 0 20 20" fill="#fff"><path d="M2.2 9.6L17.8 2c.6-.3 1.3.4 1 1l-2.2 11.6c-.1.6-.9.9-1.4.5l-3.6-2.9-2 3.2c-.3.5-1.1.3-1.1-.3l-.7-5.4L2.2 9.6z"/></svg>';
  var MIC = '<svg width="15" height="15" viewBox="0 0 16 16" fill="none" stroke="#fff" stroke-width="1.5" stroke-linecap="round"><rect x="6" y="1.5" width="4" height="7" rx="2"/><path d="M3 7.5a5 5 0 0 0 10 0"/><path d="M8 12.5v2"/></svg>';

  /* ---------- per-frame paint ---------- */
  window.paint = function (ms, title, series) {
    /* camera */
    var c = camAt(ms);
    stage.style.transform = 'translate3d(' + (197 - c.s * c.x).toFixed(2) + 'px,' + (285 - c.s * c.y).toFixed(2) + 'px,0) scale(' + c.s.toFixed(4) + ')';

    /* input field: typing the title, then send */
    var draft = $('draft'), ph = $('ph'), send = $('send');
    if (ms < TYPE_END) {
      var n = Math.round(ease(ms / 740) * title.length);
      draft.textContent = title.slice(0, n);
      ph.style.display = n ? 'none' : '';
      $('sendico').innerHTML = PLANE;
    } else {
      draft.textContent = '';
      ph.style.display = '';
      $('sendico').innerHTML = MIC;
    }
    var pressK = ms >= PRESS[0] && ms < PRESS[1] ? Math.sin(Math.PI * (ms - PRESS[0]) / (PRESS[1] - PRESS[0])) : 0;
    send.style.transform = 'scale(' + (1 - 0.14 * pressK).toFixed(3) + ')';
    var rp = (ms - PRESS[0]) / 420;
    if (rp >= 0 && rp < 1) {
      $('sring').style.opacity = (0.55 * (1 - rp)).toFixed(3);
      $('sring').style.transform = 'scale(' + (0.5 + 1.15 * ease(rp)).toFixed(3) + ')';
    } else $('sring').style.opacity = 0;

    /* outgoing message */
    var b1 = $('b1');
    if (ms >= M1) {
      show($('row1'), true);
      $('t1').textContent = title;
      var p1 = clamp((ms - M1) / 260), s1 = easeBack(p1, 1.15);
      b1.style.opacity = clamp(p1 * 2.5).toFixed(2);
      b1.style.transform = 'scale(' + (0.60 + 0.40 * s1).toFixed(3) + ') translateY(' + (8 * (1 - s1)).toFixed(1) + 'px)';
    } else show($('row1'), false);

    /* bot typing + nav subtitle */
    var typing = ms >= TYPING_SHOW && ms < M2;
    show($('rowT'), typing);
    show($('typing'), typing);
    if (typing) {
      var te = $('typing');
      te.style.opacity = clamp((ms - TYPING_SHOW) / 100).toFixed(2);
      for (var j = 0; j < te.children.length; j++) {
        var v = Math.sin((ms / 1000) * Math.PI * 2 - j * 0.55);
        var up = Math.max(0, v);
        te.children[j].style.transform = 'translateY(' + (-3.4 * up).toFixed(2) + 'px)';
        te.children[j].style.opacity = (0.45 + 0.55 * up).toFixed(2);
      }
    }
    $('navsub').textContent = typing ? 'печатает' : 'бот';

    /* bot ack + inline button */
    var b2 = $('b2'), btn = $('btn');
    if (ms >= M2) {
      show($('row2'), true);
      $('t2').textContent = title + '\n' + (series ? 'Сериал' : 'Фильм');
      var p2 = clamp((ms - M2) / 260), s2 = easeBack(p2, 1.15);
      b2.style.opacity = clamp(p2 * 2.5).toFixed(2);
      b2.style.transform = 'scale(' + (0.82 + 0.18 * s2).toFixed(3) + ') translateY(' + (12 * (1 - s2)).toFixed(1) + 'px)';
      show(btn, true);
      var bp = ms >= BTN_PRESS[0] && ms < BTN_PRESS[1] ? Math.sin(Math.PI * (ms - BTN_PRESS[0]) / (BTN_PRESS[1] - BTN_PRESS[0])) : 0;
      btn.style.transform = 'scale(' + (1 - 0.055 * bp).toFixed(4) + ')';
      var gp = (ms - BTN_PRESS[0]) / 520;
      btn.style.boxShadow = gp >= 0 && gp < 1 ? '0 0 0 ' + (1 + 13 * easeOut(gp)).toFixed(1) + 'px rgba(0,136,255,' + (0.26 * (1 - gp)).toFixed(3) + ')' : '';
      var tracked = ms >= TRACKED;
      btn.classList.toggle('tracked', tracked);
      $('ok').style.display = tracked ? '' : 'none';
      var tp = clamp((ms - TRACKED) / 220);
      $('ok').style.opacity = clamp(tp * 3).toFixed(2);
      $('ok').style.transform = 'scale(' + (0.3 + 0.7 * easeBack(tp, 1.6)).toFixed(3) + ')';
      $('btnt').textContent = tracked ? 'Добавлено в отслеживание' : (series ? 'Следить за продолжением' : 'Следить за премьерой');
    } else {
      show($('row2'), false);
      show(btn, false);
    }

    /* «🍿 МОЙ КИНОЖДУН» then arrival swap */
    var b3 = $('b3'), bA = $('bA');
    if (ms >= M3 && ms < ARRIVAL) {
      show($('row3'), true);
      $('t3').textContent = '🍿 МОЙ КИНОЖДУН\n1. ' + title;
      var p3 = clamp((ms - M3) / 260), s3 = easeBack(p3, 1.15);
      b3.style.opacity = clamp(p3 * 2.5).toFixed(2);
      b3.style.transform = 'scale(' + (0.82 + 0.18 * s3).toFixed(3) + ') translateY(' + (12 * (1 - s3)).toFixed(1) + 'px)';
    } else show($('row3'), false);
    if (ms >= ARRIVAL) {
      show($('rowA'), true);
      show(bA, true);
      $('tA').textContent = series ? 'Вышла новая серия!' : 'Премьера состоялась!';
      var pA = clamp((ms - ARRIVAL) / 280), sA = easeBack(pA, 1.2);
      bA.style.opacity = clamp(pA * 2.5).toFixed(2);
      bA.style.transform = 'scale(' + (0.85 + 0.15 * sA).toFixed(3) + ') translateY(' + (14 * (1 - sA)).toFixed(1) + 'px)';
    } else show($('rowA'), false);

    /* iOS notification */
    if (ms >= NOTICE) {
      notice.style.display = '';
      var pn = clamp((ms - NOTICE) / 430), bn = easeBack(pn, 1.05);
      notice.style.opacity = clamp(pn * 2.5).toFixed(2);
      notice.style.transform = 'translateY(' + (-104 * (1 - bn)).toFixed(1) + 'px) scale(' + (0.93 + 0.07 * bn).toFixed(3) + ')';
      $('ntext').textContent = '«' + title + '» — ' + (series ? 'вышла новая серия' : 'премьера состоялась');
    } else notice.style.display = 'none';

    /* CTA */
    if (ms >= CTA) {
      cta.style.display = '';
      var pc = clamp((ms - CTA) / 300), bc = easeBack(pc, 1.3);
      cta.style.opacity = clamp(pc * 2.5).toFixed(2);
      cta.style.transform = 'translateY(' + (10 * (1 - bc)).toFixed(1) + 'px) scale(' + (0.78 + 0.22 * bc).toFixed(3) + ')';
    } else cta.style.display = 'none';
  };

  /* initial blank frame */
  window.paint(0, 'Оппенгеймер', false);
})();
