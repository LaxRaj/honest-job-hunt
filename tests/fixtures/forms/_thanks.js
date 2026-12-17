// shared: on submit, replace the page with a confirmation (or a captcha challenge if ?captcha)
function wireSubmit(btn, requiredSel) {
  btn.addEventListener('click', (e) => {
    e.preventDefault();
    const missing = [...document.querySelectorAll(requiredSel)].filter(el => !el.value);
    if (missing.length) { missing.forEach(m => m.setAttribute('aria-invalid', 'true')); return; }
    if (location.search.includes('captcha')) {
      const f = document.createElement('iframe');
      f.src = 'data:text/html,<p>hcaptcha challenge</p>#hcaptcha&frame=challenge';  // offline stand-in
      f.style.width = '400px'; f.style.height = '500px'; document.body.appendChild(f); return;
    }
    window.__submitted = Object.fromEntries([...document.querySelectorAll('input, textarea, select')]
      .filter(el => el.type !== 'file' && el.type !== 'button').map(el => [el.name || el.id, (el.type === 'checkbox' || el.type === 'radio') ? (el.checked ? el.value || 'on' : '') : el.value]));
    document.body.innerHTML = '<h1>Thank you for applying!</h1><pre id=dump>' + JSON.stringify(window.__submitted) + '</pre>';
  });
}
