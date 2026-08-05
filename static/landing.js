/* Game Changer — landing page auth */
'use strict';

const $ = (s) => document.querySelector(s);
let mode = 'login';

const els = {
  title:   $('#auth-title'),
  sub:     $('#auth-sub'),
  form:    $('#auth-form'),
  name:    $('#name-field'),
  email:   $('#f-email'),
  pw:      $('#f-password'),
  pwHint:  $('#pw-hint'),
  submit:  $('#auth-submit'),
  error:   $('#auth-error'),
  switchT: $('#switch-text'),
  switchB: $('#switch-btn'),
};

const COPY = {
  login: {
    title: 'Welcome back',
    sub: 'Pick up where you left off.',
    button: 'Log in',
    hint: '',
    switchText: 'New here?',
    switchBtn: 'Create an account',
    autocomplete: 'current-password',
  },
  signup: {
    title: 'Create your account',
    sub: 'Free to make. Connect your leagues in the next step.',
    button: 'Create account',
    hint: 'At least 8 characters.',
    switchText: 'Already have an account?',
    switchBtn: 'Log in instead',
    autocomplete: 'new-password',
  },
};

function setMode(next) {
  mode = next;
  const c = COPY[mode];
  els.title.textContent = c.title;
  els.sub.textContent = c.sub;
  els.submit.textContent = c.button;
  els.pwHint.textContent = c.hint;
  els.pwHint.style.display = c.hint ? '' : 'none';
  els.pw.setAttribute('autocomplete', c.autocomplete);
  els.switchT.textContent = c.switchText;
  els.switchB.textContent = c.switchBtn;
  els.name.classList.toggle('hidden', mode !== 'signup');
  document.querySelectorAll('.tab-btn').forEach(b =>
    b.classList.toggle('active', b.dataset.mode === mode));
  hideError();
}

function showError(msg, ok) {
  els.error.textContent = msg;
  els.error.classList.remove('hidden');
  els.error.classList.toggle('ok', !!ok);
}
function hideError() { els.error.classList.add('hidden'); }

document.querySelectorAll('.tab-btn').forEach(b =>
  b.addEventListener('click', () => setMode(b.dataset.mode)));
els.switchB.addEventListener('click', () =>
  setMode(mode === 'login' ? 'signup' : 'login'));

els.form.addEventListener('submit', async (e) => {
  e.preventDefault();
  hideError();

  const email = els.email.value.trim();
  const password = els.pw.value;
  if (!email || !password) { showError('Fill in both fields.'); return; }
  if (mode === 'signup' && password.length < 8) {
    showError('Password must be at least 8 characters.'); return;
  }

  els.submit.disabled = true;
  els.submit.textContent = mode === 'signup' ? 'Creating…' : 'Signing in…';

  try {
    const payload = { email, password };
    if (mode === 'signup') payload.display_name = $('#f-name').value.trim();

    const res = await fetch('/api/auth/' + mode, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.error || 'Something went wrong.');

    showError('Signed in — loading your teams…', true);
    location.href = '/app';
  } catch (err) {
    showError(err.message);
    els.submit.disabled = false;
    els.submit.textContent = COPY[mode].button;
  }
});

// If no account exists yet, open on Sign up — there's nothing to log into.
(async function boot() {
  try {
    const me = await (await fetch('/api/auth/me')).json();
    if (me.authenticated) { location.href = '/app'; return; }
    if (!me.has_accounts) setMode('signup');
  } catch (e) { /* offline — leave the form as-is */ }
  els.email.focus();
})();

/* ---------------- rotating one-liners ---------------- */

const LINERS = [
  'Runs on your own machine. Your leagues never leave it.',
  'Sleeper and ESPN in one place — no more tab-hopping on Sunday morning.',
  'Every trade gets a verdict: ACCEPT or DECLINE, plus the counter to send.',
  'Searches the web live, so the injury news is hours old, not months.',
  'Start/sit calls that name one player instead of listing both.',
  'Waiver targets with actual FAAB percentages, not vague suggestions.',
  'Build mock drafts where you control all 12 rounds for every team.',
  'Knows your roster before you ask — it never says "which players do you have?"',
  'Uncertainty shows up as a confidence score, never as a shrug.',
  'Your API key, your usage, your bill. Nothing is shared between accounts.',
];

(function rotateLiners() {
  const el = document.getElementById('liner');
  const dots = document.getElementById('liner-dots');
  if (!el || !dots) return;

  dots.innerHTML = LINERS.map((_, i) => `<i class="${i === 0 ? 'on' : ''}"></i>`).join('');
  const marks = Array.from(dots.children);

  const reduce = window.matchMedia &&
                 window.matchMedia('(prefers-reduced-motion: reduce)').matches;
  let i = 0;

  setInterval(() => {
    const next = (i + 1) % LINERS.length;
    const swap = () => {
      el.textContent = LINERS[next];
      el.classList.remove('out');
      marks.forEach((m, k) => m.classList.toggle('on', k === next));
      i = next;
    };
    if (reduce) { swap(); return; }
    el.classList.add('out');
    setTimeout(swap, 340);
  }, 4200);
})();
