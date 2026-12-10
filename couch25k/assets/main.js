const editor = document.querySelector('[data-editor]');
if (editor) {
  const sections = editor.querySelector('[data-sections]');
  const template = editor.querySelector('[data-section-template]');
  const submit = editor.querySelector('button[type="submit"]');
  const canPrepare = !submit.disabled;
  const draftKey = `couch25k-draft-${editor.dataset.draft}`;

  function addSection(activity, duration) {
    const row = template.content.firstElementChild.cloneNode(true);
    if (activity) row.querySelector('select').value = activity;
    if (duration !== undefined) row.querySelector('input').value = duration;
    sections.append(row);
  }

  function updateEditor() {
    const rows = [...sections.children];
    let total = 0;
    let valid = rows.length > 0;
    const draft = rows.map((row, index) => {
      row.querySelector('[data-section-title]').textContent = `Section ${index + 1}`;
      row.querySelector('[data-action="up"]').disabled = index === 0;
      row.querySelector('[data-action="down"]').disabled = index === rows.length - 1;
      const activity = row.querySelector('select').value;
      const duration = row.querySelector('input').value;
      const match = /^(\d{1,5}):([0-5]\d)$/.exec(duration);
      const seconds = match ? Number(match[1]) * 60 + Number(match[2]) : 0;
      valid = valid && seconds > 0;
      total += seconds;
      return { activity, duration };
    });
    const label = `${Math.floor(total / 60)}:${String(total % 60).padStart(2, '0')}`;
    editor.querySelector('[data-total]').textContent = valid ? `Total time · ${label}` : 'Enter a duration above zero for each section.';
    submit.disabled = !canPrepare || !valid;
    try { sessionStorage.setItem(draftKey, JSON.stringify(draft)); } catch { /* Storage is optional. */ }
  }

  try {
    const draft = JSON.parse(sessionStorage.getItem(draftKey));
    if (Array.isArray(draft)) {
      sections.replaceChildren();
      draft.forEach(({ activity, duration }) => addSection(activity, duration));
    }
  } catch { /* The server-provided sections are sufficient. */ }
  updateEditor();

  editor.addEventListener('input', updateEditor);
  editor.addEventListener('click', event => {
    const button = event.target.closest('[data-action]');
    if (!button) return;
    const row = button.closest('[data-section]');
    switch (button.dataset.action) {
      case 'add': addSection(); break;
      case 'remove': row.remove(); break;
      case 'up': row.previousElementSibling.before(row); break;
      case 'down': row.nextElementSibling.after(row); break;
    }
    updateEditor();
  });
}

const status = document.querySelector('[data-status]');
if (status) {
  const encoding = document.querySelector('[data-encoding-progress]');
  const bar = encoding.querySelector('progress');
  const percentage = encoding.querySelector('span');

  async function checkStatus() {
    try {
      const response = await fetch(status.dataset.status, { cache: 'no-store' });
      if (response.ok) {
        const run = await response.json();
        if (run.status !== 'preparing') {
          window.location.reload();
          return;
        }
        if (status.textContent !== run.message) status.textContent = run.message;
        encoding.hidden = !Number.isInteger(run.encoding_progress);
        if (!encoding.hidden) {
          bar.value = run.encoding_progress;
          percentage.textContent = `${run.encoding_progress}%`;
        }
      }
    } catch { /* Keep polling after a transient connection failure. */ }
    window.setTimeout(checkStatus, 500);
  }
  window.setTimeout(checkStatus, 500);
}
