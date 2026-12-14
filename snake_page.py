"""Страница мини-игры «Змейка» (отдаётся ботом по /snake)."""
SNAKE_HTML = r"""<!doctype html>
<html lang="ru">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, maximum-scale=1, user-scalable=no">
<title>Змейка</title>
<script src="https://telegram.org/js/telegram-web-app.js"></script>
<style>
  :root { --bg:#10151c; --panel:#223044; --fg:#e8eef5; --muted:#8a97a6; --accent:#4cd964; --food:#ff5a5f; }
  * { box-sizing:border-box; -webkit-tap-highlight-color:transparent; }
  html,body { margin:0; height:100%; background:var(--bg); color:var(--fg); font-family:system-ui,sans-serif;
    overflow:hidden; touch-action:none; user-select:none; }
  body { display:flex; flex-direction:column; align-items:center; justify-content:center; gap:12px; padding:16px; }
  .bar { width:min(92vw,420px); display:flex; justify-content:space-between; font-size:18px; }
  .bar span b { color:var(--accent); }
  .wrap { position:relative; width:min(92vw,420px); aspect-ratio:1/1; }
  canvas { width:100%; height:100%; background:var(--panel); border-radius:12px; display:block; }
  .over { position:absolute; inset:0; display:none; flex-direction:column; align-items:center; justify-content:center;
    gap:10px; background:rgba(16,21,28,.82); border-radius:12px; text-align:center; }
  .over.show { display:flex; }
  .over h2 { margin:0; font-size:24px; }
  button { background:var(--accent); color:#0b1a0e; border:0; border-radius:10px; padding:10px 22px; font-size:17px; font-weight:600; }
  .hint { color:var(--muted); font-size:14px; text-align:center; }
  ol.top { margin:0; padding:0 0 0 22px; text-align:left; font-size:15px; max-height:140px; overflow:hidden; }
  ol.top li { padding:1px 0; } ol.top b { color:var(--accent); }
</style>
</head>
<body>
<div class="bar"><span>Счёт: <b id="score">0</b></span><span>Рекорд: <b id="best">0</b></span></div>
<div class="wrap">
  <canvas id="c" width="420" height="420"></canvas>
  <div class="over" id="over"><h2 id="title">Змейка</h2><div id="msg" class="hint">Свайпай или жми стрелки</div>
    <ol class="top" id="top"></ol>
    <button id="go">Играть</button></div>
</div>
<div class="hint">Пока видео скачивается, можно зарубиться 🐍</div>
<script>
(function () {
  try { var tg = window.Telegram && window.Telegram.WebApp; if (tg) { tg.ready(); tg.expand(); } } catch (e) {}
  var N = 21, S = 20, cv = document.getElementById("c"), ctx = cv.getContext("2d");
  var elScore = document.getElementById("score"), elBest = document.getElementById("best");
  var over = document.getElementById("over"), title = document.getElementById("title"), msg = document.getElementById("msg");
  var best = 0, elTop = document.getElementById("top");
  function showTop(list) {
    elTop.textContent = "";
    (list || []).slice(0, 5).forEach(function (r) {
      var li = document.createElement("li"), b = document.createElement("b");
      b.textContent = r.best; li.textContent = r.name + " — "; li.appendChild(b); elTop.appendChild(li);
    });
  }
  function loadTop() {
    try { fetch("/snake/top").then(function (r) { return r.json(); }).then(function (d) { showTop(d.top); }).catch(function () {}); } catch (e) {}
  }
  function sendScore(s) {
    try {
      var tg = window.Telegram && window.Telegram.WebApp;
      if (!tg || !tg.initData || s <= 0) { return; }
      fetch("/snake/score", { method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ initData: tg.initData, score: s }) })
        .then(function (r) { return r.json(); }).then(function (d) { if (d && d.top) { showTop(d.top); } }).catch(function () {});
    } catch (e) {}
  }
  try { best = parseInt(localStorage.getItem("snake_best") || "0", 10) || 0; } catch (e) {}
  elBest.textContent = best;
  var snake, dir, next, queue = [], food, score, timer, running = false;

  function place() {
    for (;;) {
      var p = { x: Math.floor(Math.random() * N), y: Math.floor(Math.random() * N) };
      if (!snake.some(function (s) { return s.x === p.x && s.y === p.y; })) return p;
    }
  }
  function start() {
    var m = Math.floor(N / 2);
    snake = [{ x: m, y: m }, { x: m - 1, y: m }, { x: m - 2, y: m }];
    dir = { x: 1, y: 0 }; next = dir; queue = []; score = 0; elScore.textContent = 0;
    food = place(); running = true; over.classList.remove("show");
    clearInterval(timer); timer = setInterval(tick, 120); draw();
  }
  function finish() {
    running = false; clearInterval(timer);
    if (score > best) { best = score; elBest.textContent = best; try { localStorage.setItem("snake_best", String(best)); } catch (e) {} }
    title.textContent = "Конец игры"; msg.textContent = "Счёт: " + score; document.getElementById("go").textContent = "Ещё раз";
    over.classList.add("show"); sendScore(score);
  }
  function tick() {
    if (queue.length) next = queue.shift();
    dir = next;
    var h = { x: snake[0].x + dir.x, y: snake[0].y + dir.y };
    if (h.x < 0 || h.y < 0 || h.x >= N || h.y >= N) return finish();
    var ate = h.x === food.x && h.y === food.y;
    if (snake.some(function (s, i) { return s.x === h.x && s.y === h.y && (ate || i < snake.length - 1); })) return finish();
    snake.unshift(h);
    if (ate) { score++; elScore.textContent = score; food = place(); } else { snake.pop(); }
    draw();
  }
  function draw() {
    ctx.fillStyle = "#223044"; ctx.fillRect(0, 0, cv.width, cv.height);
    ctx.fillStyle = "#ff5a5f"; ctx.beginPath();
    ctx.arc(food.x * S + S / 2, food.y * S + S / 2, S / 2 - 3, 0, 7); ctx.fill();
    snake.forEach(function (s, i) {
      ctx.fillStyle = i === 0 ? "#7dff8f" : "#4cd964";
      ctx.fillRect(s.x * S + 1, s.y * S + 1, S - 2, S - 2);
    });
  }
  function turn(x, y) {
    var last = queue.length ? queue[queue.length - 1] : next;
    if ((x === last.x && y === last.y) || (x === -last.x && y === -last.y)) return;
    if (queue.length < 2) queue.push({ x: x, y: y });
  }
  document.addEventListener("keydown", function (e) {
    var k = e.key;
    if (k === "ArrowUp" || k === "w") turn(0, -1); else if (k === "ArrowDown" || k === "s") turn(0, 1);
    else if (k === "ArrowLeft" || k === "a") turn(-1, 0); else if (k === "ArrowRight" || k === "d") turn(1, 0);
    else return;
    e.preventDefault();
  });
  // Управление одним пальцем: не отрывая его, можно водить в любую сторону.
  // Каждый раз, когда палец прошёл ~16 px от опорной точки, берём направление и переносим опору.
  var sx = 0, sy = 0, STEP = 16;
  document.addEventListener("touchstart", function (e) { sx = e.touches[0].clientX; sy = e.touches[0].clientY; }, { passive: true });
  document.addEventListener("touchmove", function (e) {
    var t = e.touches[0], dx = t.clientX - sx, dy = t.clientY - sy;
    if (Math.max(Math.abs(dx), Math.abs(dy)) < STEP) return;
    if (Math.abs(dx) > Math.abs(dy)) turn(dx > 0 ? 1 : -1, 0); else turn(0, dy > 0 ? 1 : -1);
    sx = t.clientX; sy = t.clientY;
  }, { passive: true });
  document.getElementById("go").addEventListener("click", start);
  snake = [{ x: 10, y: 10 }]; dir = { x: 1, y: 0 }; food = { x: 14, y: 10 }; draw();
  over.classList.add("show"); loadTop();
})();
</script>
</body>
</html>
"""
