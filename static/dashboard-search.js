'use strict';

const dashboardSearchLabels = {
  workspace: '知识库', owner: '库所属部门', department: '上传人部门', group: '业务组', person: '人员',
};

function dashboardSearchFilter(item) {
  switch (item.kind) {
    case 'workspace': return {owner: '', ws: item.id, wsName: item.label};
    case 'owner': return {owner: item.label, ws: '', wsName: ''};
    case 'department': return {dept: item.label, group: '', person: '', personLabel: ''};
    case 'group': return {dept: item.department, group: item.label, person: '', personLabel: ''};
    case 'person': return {dept: '', group: '', person: item.id, personLabel: item.label};
  }
}

function mountDashboardSearch(host, getFilters) {
  const input = host.querySelector('input');
  const panel = host.querySelector('.kg-dashboard-suggestions');
  const message = panel.querySelector('[role="status"]');
  const list = panel.querySelector('[role="listbox"]');
  let timer, serial = 0, composing = false, choices = [], active = -1;

  function show(visible) {
    panel.hidden = !visible;
    input.setAttribute('aria-expanded', String(visible));
  }
  function dismiss() {
    clearTimeout(timer);
    serial++;
    choices = [];
    active = -1;
    show(false);
    input.removeAttribute('aria-activedescendant');
  }
  function highlight(index, scroll = false) {
    active = index;
    const option = list.children[index];
    for (const element of list.children) element.setAttribute('aria-selected', String(element === option));
    if (option) {
      input.setAttribute('aria-activedescendant', option.id);
      if (scroll) option.scrollIntoView({block: 'nearest'});
    } else input.removeAttribute('aria-activedescendant');
  }
  function select(index) {
    const item = choices[index];
    if (!item) return;
    const filters = dashboardSearchFilter(item);
    if (!filters) return;
    input.value = '';
    dismiss();
    analysisRoute(getFilters(), filters);
  }

  async function find(query, version) {
    if (version !== serial || !input.isConnected || document.activeElement !== input) return;
    const filters = getFilters();
    const month = filters.month || (filters.year ? `${filters.year}-12` : '');
    const params = new URLSearchParams({query, month, scope: filters.scope || '', levels: filters.levels});
    show(true);
    list.replaceChildren();
    message.textContent = '正在搜索…';
    let error = '';
    const data = await regionFetch('dashboard-filter-options', '/api/v1/metrics/filter-options?' + params, null,
      {onError: value => { error = value; }});
    if (version !== serial || !input.isConnected || document.activeElement !== input) return;
    if (!data) {
      if (error) message.textContent = error;
      else dismiss();
      return;
    }
    choices = data.items;
    message.textContent = choices.length ? '' : '没有找到匹配项';
    list.innerHTML = choices.map((item, index) => {
      const context = [item.department, item.group].filter(Boolean).join(' · ');
      return `<li id="kg-dashboard-option-${index}" role="option" aria-selected="false" data-option="${index}">
        <span><strong>${esc(item.label)}</strong>${context ? `<small>${esc(context)}</small>` : ''}</span>
        <span class="kg-dashboard-option-kind">${esc(dashboardSearchLabels[item.kind])}</span></li>`;
    }).join('');
    highlight(choices.length ? 0 : -1);
  }
  function schedule(delay = 250) {
    dismiss();
    const query = input.value.trim(), version = serial;
    if (query) timer = setTimeout(() => find(query, version), delay);
  }

  input.addEventListener('compositionstart', () => { composing = true; dismiss(); });
  input.addEventListener('compositionend', () => { composing = false; schedule(); });
  input.addEventListener('input', event => { if (!composing && !event.isComposing) schedule(); });
  input.addEventListener('focus', () => { if (input.value && !composing) schedule(); });
  input.addEventListener('keydown', event => {
    if (composing || event.isComposing || event.keyCode === 229) return;
    if (event.key === 'Escape' && !panel.hidden) {
      event.preventDefault();
      dismiss();
    } else if ((event.key === 'ArrowDown' || event.key === 'ArrowUp') && choices.length) {
      event.preventDefault();
      const next = event.key === 'ArrowDown' ? active + 1 : active - 1;
      highlight((next + choices.length) % choices.length, true);
    } else if (event.key === 'Enter') {
      event.preventDefault();
      if (active >= 0) select(active);
      else schedule(0);
    }
  });
  list.addEventListener('pointerdown', event => { if (event.target.closest('[data-option]')) event.preventDefault(); });
  list.addEventListener('click', event => {
    const option = event.target.closest('[data-option]');
    if (option) select(Number(option.dataset.option));
  });
  return dismiss;
}
