'use strict';

(function () {
  const fields = (id) => document.getElementById(id);
  const nav = document.querySelector('.settings-nav');
  const dirtyForms = new Set();

  function markDirty(event) {
    const form = event.target.closest('form[data-settings-form]');
    if (form) dirtyForms.add(form);
  }
  document.addEventListener('input', markDirty);
  document.addEventListener('change', markDirty);
  document.addEventListener('submit', (event) => dirtyForms.delete(event.target));
  document.addEventListener('invalid', (event) => {
    if (!event.target.closest('form[data-settings-form]')) return;
    const disclosure = event.target.closest('details:not([open])');
    if (disclosure) disclosure.open = true;
  }, true);

  window.addEventListener('beforeunload', (event) => {
    if (dirtyForms.size) {
      event.preventDefault();
      event.returnValue = '';
    }
  });

  const formError = document.querySelector('[data-settings-error]');
  if (formError) {
    const form = formError.closest('form');
    if (form) dirtyForms.add(form);
    const section = formError.dataset.settingsError;
    history.replaceState(history.state, '', '/settings' + (section === 'page' ? '' : '#' + section));
    requestAnimationFrame(() => {
      formError.focus({preventScroll: true});
      formError.scrollIntoView({block: 'center'});
    });
  }

  function showActiveSection() {
    const target = location.hash || '#account';
    nav.querySelectorAll('a').forEach((link) => {
      if (link.hash === target) link.setAttribute('aria-current', 'location');
      else link.removeAttribute('aria-current');
    });
  }
  showActiveSection();
  window.addEventListener('hashchange', showActiveSection);

  function providerFields(target) {
    if (target === 'jev') {
      const backend = fields('jev_backend').value;
      return backend === 'adapter'
        ? {backend, llm: providerFields('llm')}
        : {backend, api_key: fields('jev_api_key').value};
    }
    return Object.fromEntries(['base_url', 'api_key', 'model', 'api_format'].map(
      (name) => [name, fields(target + '_' + name).value]
    ));
  }

  async function settingsRequest(url, values) {
    const init = {method: 'POST', headers: {Accept: 'application/json'}};
    if (values) {
      init.headers['Content-Type'] = 'application/json';
      init.body = JSON.stringify(values);
    }
    const response = await fetch(url, init);
    if (!response.ok) throw new Error();
    return response.json();
  }

  function showResult(element, message, kind = '') {
    element.textContent = message;
    element.dataset.result = kind;
  }

  async function testConnection(button, result, url, pending, inputs) {
    const submitted = inputs ? inputs() : null;
    button.disabled = true;
    showResult(result, pending);
    try {
      const response = await settingsRequest(url, submitted);
      if (inputs && JSON.stringify(submitted) !== JSON.stringify(inputs())) {
        showResult(result, '配置已修改，请重新测试。');
      } else {
        showResult(result, response.msg, response.ok ? 'success' : 'error');
      }
    } catch {
      showResult(result, '暂时无法完成测试。请确认 SecondEye 仍在运行，再试一次。', 'error');
    } finally {
      button.disabled = false;
    }
  }

  async function fetchProviderModels(button, target) {
    const result = fields('res-models-' + target);
    const picker = fields('picker-' + target);
    const select = fields('models-' + target);
    const submitted = providerFields(target);
    button.disabled = true;
    picker.hidden = true;
    showResult(result, '正在获取模型列表…');
    try {
      const response = await settingsRequest('/settings/models/' + target + '/list', submitted);
      const current = providerFields(target);
      if (['base_url', 'api_key', 'api_format'].some((field) => current[field] !== submitted[field])) {
        showResult(result, '连接配置已修改，请重新获取模型列表。');
      } else if (!response.ok) {
        showResult(result, response.msg.replace(/[。.!]+$/, '') + '。也可以手动填写模型名称。', 'error');
      } else if (!response.models.length) {
        showResult(result, '服务商未返回可选模型。请手动填写模型名称。');
      } else {
        select.replaceChildren(new Option('请选择模型', ''));
        response.models.forEach((name) => select.add(new Option(name, name)));
        if (response.models.includes(current.model)) select.value = current.model;
        picker.hidden = false;
        showResult(result, '已获取 ' + response.models.length + ' 个模型。选中后会填入模型名称，保存后生效。', 'success');
      }
    } catch {
      showResult(result, '模型列表暂时无法加载。请检查 SecondEye 是否仍在运行，再试一次。', 'error');
    } finally {
      button.disabled = false;
    }
  }

  document.querySelectorAll('[data-model-test]').forEach((button) => {
    const target = button.dataset.modelTest;
    button.addEventListener('click', () => testConnection(
      button, fields('res-test-' + target), '/settings/test-' + target, '正在测试连接…', () => providerFields(target)
    ));
  });

  document.querySelectorAll('[data-model-list]').forEach((button) => {
    button.addEventListener('click', () => fetchProviderModels(button, button.dataset.modelList));
  });

  document.querySelectorAll('[data-model-picker]').forEach((select) => {
    const input = fields(select.dataset.modelPicker + '_model');
    select.addEventListener('change', () => {
      if (!select.value) return;
      input.value = select.value;
      input.dispatchEvent(new Event('input', {bubbles: true}));
    });
  });

  document.querySelectorAll('[data-test-notification]').forEach((button) => {
    const channel = button.dataset.testNotification;
    button.addEventListener('click', () => testConnection(
      button, fields('notification-result-' + channel), '/settings/test-notification/' + channel, '正在发送测试通知…'
    ));
  });

  const targets = ['llm', 'vision'];
  for (const target of targets) {
    for (const name of ['base_url', 'api_key', 'model', 'api_format']) {
      fields(target + '_' + name).addEventListener('input', (event) => {
        showResult(fields('res-test-' + target), '');
        if (target === 'llm' && fields('jev_backend').value === 'adapter') showResult(fields('res-test-jev'), '');
        if (name === 'model') {
          const select = fields('models-' + target);
          const model = event.target.value;
          select.value = Array.from(select.options).some((option) => option.value === model) ? model : '';
        } else {
          fields('picker-' + target).hidden = true;
          showResult(fields('res-models-' + target), '');
        }
      });
    }
  }

  function presetValue(id, value) {
    const input = fields(id);
    if (input.value === value) return;
    input.value = value;
    input.dispatchEvent(new Event('input', {bubbles: true}));
  }

  document.querySelectorAll('[data-model-preset]').forEach((button) => {
    button.addEventListener('click', () => {
      const zhipu = button.dataset.modelPreset === 'zhipu';
      const zhipuUrl = 'https://open.bigmodel.cn/api/paas/v4';
      for (const target of targets) {
        if (zhipu) {
          if (fields(target + '_base_url').value !== zhipuUrl) presetValue(target + '_api_key', '');
          presetValue(target + '_base_url', zhipuUrl);
          presetValue(target + '_model', target === 'llm' ? 'glm-4.7-flash' : 'glm-4.6v-flash');
        }
        presetValue(target + '_api_format', zhipu ? 'chat_completions' : 'responses');
      }
      showResult(fields('model-preset-status'), zhipu
        ? '已填入智谱的服务地址和模型名称。填写对应 API Key 后可测试连接。'
        : '已选择 Responses 协议。请填写中转服务地址和模型名称，再测试连接。');
    });
  });

  fields('jev_backend').addEventListener('change', (event) => {
    fields('jev-key-container').hidden = event.target.value !== 'typesafe';
    showResult(fields('res-test-jev'), '');
  });
  fields('jev_api_key').addEventListener('input', () => showResult(fields('res-test-jev'), ''));

  const range = fields('jev_threshold_range');
  const threshold = fields('jev_auto_threshold');
  range.addEventListener('input', () => { threshold.value = range.value; });
  threshold.addEventListener('input', () => {
    if (threshold.value && threshold.validity.valid) range.value = threshold.value;
  });
})();
