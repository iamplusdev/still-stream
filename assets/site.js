/* 零依赖、可在 file:// 下直接打开（本地双击 index.html 就能看，不需要起服务器）。 */
(function () {
  'use strict';

  /* ---------- 主题：默认跟随系统，手动切换记在 localStorage ---------- */
  var KEY = 'stillstream-site-theme';
  var saved = null;
  try { saved = localStorage.getItem(KEY); } catch (e) { /* 隐私模式读不到就算了 */ }

  function apply(theme) {
    document.documentElement.setAttribute('data-theme', theme);
    var b = document.getElementById('themeBtn');
    if (b) {
      b.textContent = theme === 'dark' ? '☀ 浅色' : '☾ 深色';
      b.setAttribute('aria-label', theme === 'dark' ? '切换到浅色' : '切换到深色');
    }
  }
  function systemTheme() {
    return window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light';
  }
  apply(saved || systemTheme());
  if (window.matchMedia) {
    window.matchMedia('(prefers-color-scheme: dark)').addEventListener('change', function (e) {
      var cur = null;
      try { cur = localStorage.getItem(KEY); } catch (err) { /* ignore */ }
      if (!cur) apply(e.matches ? 'dark' : 'light');
    });
  }
  document.addEventListener('click', function (e) {
    if (e.target && e.target.id === 'themeBtn') {
      var next = document.documentElement.getAttribute('data-theme') === 'dark' ? 'light' : 'dark';
      apply(next);
      try { localStorage.setItem(KEY, next); } catch (err) { /* ignore */ }
    }
  });

  /* ---------- 移动端菜单 / 文档页侧栏 ---------- */
  document.addEventListener('click', function (e) {
    if (e.target.closest && e.target.closest('#navBtn')) {
      document.body.classList.toggle('nav-open');
    }
    if (e.target.classList && e.target.classList.contains('scrim')) {
      document.body.classList.remove('nav-open');
    }
    // 点侧栏里的锚点之后收起抽屉，否则手指离开屏幕时还挡着一半正文
    if (e.target.closest && e.target.closest('nav.side a') && window.matchMedia('(max-width: 900px)').matches) {
      document.body.classList.remove('nav-open');
    }
  });

  /* ---------- 代码高亮 ----------
     一张规则表 + 一个组合正则，不引第三方库。
     约束：只把 textContent 拆成若干 <span>，拼回去必须还是原样的字符串——
     所以「复制」按钮拿到的是干净命令，不是带标签的 HTML。
     顺序即优先级：注释 > 字符串 > 参数 > 变量 > 关键字 > 数字。 */
  var SHELL_KW = 'if|then|else|elif|fi|for|in|do|done|while|case|esac|function|return|export|source|set|'
    + 'cd|echo|printf|cp|mv|rm|mkdir|chmod|chown|ls|cat|tail|head|grep|sed|awk|sort|wc|tar|xz|unzip|'
    + 'git|curl|wget|pip|python|python3|docker|compose|bash|sh|systemctl|sudo|apt|brew|'
    + 'xmd|stillstream|pytest|playwright';
  var QUOTED = "'(?:[^'\\\\]|\\\\.)*'|\"(?:[^\"\\\\]|\\\\.)*\"";
  /* 命令行参数要连着点号和取值一起吃掉：--per-hour=300 是一条，不是四段 */
  var FLAG = /(?:^|\s)-{1,2}[A-Za-z][\w.-]*(?:=\S*)?/;
  var RULES = {
    bash: { f: 'g', r: [
      ['c', /#[^\n]*/],
      ['s', new RegExp(QUOTED)],
      ['f', FLAG],
      ['n', /\$\{?[A-Za-z_][A-Za-z0-9_]*\}?|\b[A-Z][A-Z0-9_]{2,}\b/],
      ['k', new RegExp('\\b(?:' + SHELL_KW + ')\\b')],
      ['n', /\b\d+(?:\.\d+)*\b/]
    ] },
    json: { f: 'g', r: [
      ['n', /"(?:[^"\\]|\\.)*"(?=\s*:)/],
      ['s', /"(?:[^"\\]|\\.)*"/],
      ['k', /\b(?:true|false|null)\b/],
      ['n', /-?\b\d+(?:\.\d+)?\b/]
    ] },
    text: { f: 'g', r: [
      ['c', /^\s*#.*$/m]
    ] }
  };
  RULES.powershell = RULES.bash;

  function paint(pre) {
    var rules = RULES[pre.getAttribute('data-code')];
    var src = pre.querySelector('code');
    if (!rules || !src) return;
    var text = src.textContent;
    var re = new RegExp(rules.r.map(function (r) { return '(' + r[1].source + ')'; }).join('|'), rules.f);
    var frag = document.createDocumentFragment(), last = 0, m, i;
    while ((m = re.exec(text)) !== null) {
      if (m.index > last) frag.appendChild(document.createTextNode(text.slice(last, m.index)));
      for (i = 1; i < m.length; i++) {
        if (m[i] === undefined) continue;
        var span = document.createElement('span');
        span.className = rules.r[i - 1][0];
        span.textContent = m[i];
        frag.appendChild(span);
        break;
      }
      last = re.lastIndex;
      if (re.lastIndex === m.index) re.lastIndex++;   /* 零宽匹配会把 while 卡死 */
    }
    frag.appendChild(document.createTextNode(text.slice(last)));
    src.textContent = '';
    src.appendChild(frag);
  }

  function legacyCopy(text, done) {
    var ta = document.createElement('textarea');
    ta.value = text;
    ta.style.position = 'fixed';
    ta.style.opacity = '0';
    document.body.appendChild(ta);
    ta.select();
    try { document.execCommand('copy'); done(); } catch (e) { /* 复制失败不该挡阅读 */ }
    document.body.removeChild(ta);
  }

  document.querySelectorAll('pre[data-code]').forEach(function (pre) {
    paint(pre);
    var src = pre.querySelector('code');
    if (!src) return;
    var btn = document.createElement('button');
    btn.type = 'button';
    btn.textContent = '复制';
    btn.addEventListener('click', function () {
      var done = function () { btn.textContent = '已复制'; setTimeout(function () { btn.textContent = '复制'; }, 1400); };
      var text = src.textContent;
      if (navigator.clipboard && window.isSecureContext) {
        navigator.clipboard.writeText(text).then(done, function () { legacyCopy(text, done); });
      } else {
        legacyCopy(text, done);
      }
    });
    pre.appendChild(btn);
  });

  /* ---------- 文档页侧栏：目录筛选 + 当前章节高亮 ----------
     侧栏本身是手写的静态目录；check-docs.py 负责校验它与正文 h2[id] 对齐。
     这里只加行为，不复制 DOM，也不在页面上造第二份目录。 */
  var side = document.querySelector('nav.side');
  if (side) {
    var box = document.createElement('label');
    box.className = 'side-search';
    var input = document.createElement('input');
    input.type = 'search';
    input.placeholder = '筛选本节目录';
    input.setAttribute('aria-label', '筛选本节目录');
    box.appendChild(input);
    side.insertBefore(box, side.firstChild);

    var items = Array.prototype.slice.call(side.querySelectorAll('li'));
    input.addEventListener('input', function () {
      var q = input.value.trim().toLowerCase();
      items.forEach(function (li) {
        li.hidden = !!q && li.textContent.toLowerCase().indexOf(q) < 0;
      });
    });

    var links = Array.prototype.slice.call(side.querySelectorAll('a[href^="#"]'));
    var queued = false;
    function mark() {
      queued = false;
      var current = '';
      links.forEach(function (a) {
        var target = document.getElementById(a.getAttribute('href').slice(1));
        if (target && target.getBoundingClientRect().top <= 150) current = a;
      });
      links.forEach(function (a) { a.classList.toggle('is-active', a === current); });
    }
    window.addEventListener('scroll', function () {
      if (!queued) { queued = true; window.requestAnimationFrame(mark); }
    }, { passive: true });
    window.addEventListener('resize', mark);
    mark();
  }
})();
