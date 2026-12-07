(function () {
  'use strict';

  var toastTimer, busy = 0, navigationEpoch = 0;
  var dialog = document.getElementById('lightbox');
  var enlargedImage = document.getElementById('lightbox-img');
  var motionPreference = window.matchMedia('(prefers-reduced-motion: reduce)');
  var swapStates = new WeakMap();
  var connectionError = '连接中断，请检查本机应用是否正在运行，然后刷新页面';

  if (!('onpagereveal' in window) && document.referrer.startsWith(location.origin + '/')) {
    document.body.classList.add('animate-page-entry');
    document.getElementById('main-content').addEventListener('animationend', function finish(event) {
      if (event.target.id !== 'main-content' || event.animationName !== 'ui-enter') return;
      document.body.classList.remove('animate-page-entry');
      event.currentTarget.removeEventListener('animationend', finish);
    });
  }

  function notify(message, kind) {
    var toast = document.getElementById('toast');
    if (!toast || (toast.textContent === message && toast.dataset.kind === kind)) return;
    clearTimeout(toastTimer);
    toast.textContent = message;
    toast.dataset.kind = kind || 'success';
    toastTimer = setTimeout(function () { toast.textContent = ''; }, kind === 'error' ? 7000 : 3500);
  }
  window.secondEyeNotify = notify;

  function loading(change) {
    busy = Math.max(0, busy + change);
    document.body.classList.toggle('is-loading', busy > 0);
  }

  function animateEntry(element) {
    if (motionPreference.matches || element.classList.contains('ui-enter')) return;
    element.classList.add('ui-enter');
    function finish(event) {
      if (event.target !== element || event.animationName !== 'ui-enter') return;
      element.classList.remove('ui-enter');
      element.removeEventListener('animationend', finish);
      element.removeEventListener('animationcancel', finish);
    }
    element.addEventListener('animationend', finish);
    element.addEventListener('animationcancel', finish);
  }

  function requestErrorMessage(status) {
    switch (status) {
      case 401: return '登录状态已失效，请在设置中重新登录后重试';
      case 403: return '请求被拒绝，请检查登录状态，刷新页面后重试';
      case 404: return '请求的内容已不存在，请刷新页面后重试';
      case 409: return '任务条件已变化，请刷新后重试';
      case 400:
      case 422: return '有些输入不符合要求，请检查填入的内容后重试';
      case 429: return '请求较多，请稍候再试';
      default: return '应用暂时无法完成操作，请稍后刷新页面重试';
    }
  }

  function selectedListings() {
    return document.querySelectorAll('#listings-grid .row-check:checked');
  }

  function selection() {
    var button = document.getElementById('bulk-delete');
    if (!button) return;
    var rows = document.querySelectorAll('#listings-grid .row-check');
    var count = selectedListings().length;
    var all = document.getElementById('listings-select-all');
    var label = document.getElementById('selection-count');
    all.closest('.list-selection').hidden = rows.length === 0;
    label.textContent = count ? '已选 ' + count + ' 件' : '选择商品后可批量操作';
    label.classList.toggle('has-selection', count > 0);
    button.disabled = count === 0 || Boolean(button.form.dataset.busy);
    all.checked = rows.length > 0 && count === rows.length;
    all.indeterminate = count > 0 && count < rows.length;
    document.getElementById('visible-count').textContent = '当前显示 ' + rows.length + ' 件';
  }

  function autosize(input) {
    input.style.height = 'auto';
    input.style.height = input.scrollHeight + 'px';
  }

  function hideBrokenImage(image) {
    image.hidden = true;
    var preview = image.closest('[data-lightbox]');
    if (preview) {
      preview.removeAttribute('href');
      preview.removeAttribute('aria-label');
      preview.dataset.unavailable = '';
    }
  }

  function handleBrokenImages() {
    document.querySelectorAll('img[data-image-fallback]').forEach(function (image) {
      if (image.complete && !image.naturalWidth) hideBrokenImage(image);
    });
  }

  function responseMessage(status, contentType, body) {
    var detail;
    if (status >= 400 && status < 500 && /\bapplication\/json\b/i.test(contentType || '')) {
      try { detail = JSON.parse(body).detail; } catch (_) {}
    }
    return typeof detail === 'string' && detail.trim() && detail.length <= 300 ? detail : requestErrorMessage(status);
  }

  async function postAction(url, data) {
    var response = await fetch(url, {method: 'POST', body: data});
    if (!response.ok) throw new Error(responseMessage(response.status, response.headers.get('content-type'), await response.text()));
    return response;
  }

  function reportActionError(error) {
    notify(error instanceof TypeError ? connectionError : error.message, 'error');
  }

  document.addEventListener('input', function (event) {
    if (event.target.matches('[data-autosize]')) autosize(event.target);
  });
  document.addEventListener('change', function (event) {
    if (event.target.id === 'listings-select-all') {
      document.querySelectorAll('#listings-grid .row-check').forEach(function (input) { input.checked = event.target.checked; });
    }
    if (event.target.matches('#listings-select-all, .row-check')) selection();
  });
  document.addEventListener('error', function (event) {
    if (event.target instanceof HTMLImageElement && event.target.hasAttribute('data-image-fallback')) hideBrokenImage(event.target);
  }, true);

  document.addEventListener('click', function (event) {
    var link = event.target.closest('a[href]');
    var modified = event.ctrlKey || event.metaKey || event.shiftKey || event.altKey;
    if (link && !modified && !event.defaultPrevented && event.button === 0) {
      if (dialog && typeof dialog.showModal === 'function' && link.hasAttribute('data-lightbox')) {
        event.preventDefault();
        enlargedImage.alt = link.querySelector('img').alt;
        enlargedImage.src = link.href;
        dialog.showModal();
      } else if (!link.target && !link.hasAttribute('hx-get')) navigationEpoch += 1;
    }
  });

  document.addEventListener('toggle', function (event) {
    if (event.target.open) event.target.querySelectorAll('[data-autosize]').forEach(autosize);
  }, true);

  if (dialog) {
    dialog.addEventListener('click', function (event) {
      if (event.target !== dialog) return;
      var rect = dialog.getBoundingClientRect();
      if (event.clientX < rect.left || event.clientX > rect.right || event.clientY < rect.top || event.clientY > rect.bottom) dialog.close();
    });
    dialog.addEventListener('close', function () { enlargedImage.removeAttribute('src'); });
  }

  document.addEventListener('htmx:beforeSend', function (event) {
    var source = event.detail.requestConfig.elt;
    if (source && /^\s*every\b/.test(source.getAttribute('hx-trigger') || '')) return;
    loading(1);
    event.detail.xhr.addEventListener('loadend', function () { loading(-1); }, {once: true});
  });
  document.addEventListener('htmx:beforeSwap', function (event) {
    if (motionPreference.matches || !event.detail.shouldSwap) return;
    var detail = event.detail;
    if (detail.target.hasAttribute('data-ui-state')) {
      swapStates.set(detail.xhr, {phase: detail.target.dataset.uiState});
    } else if (detail.target.id === 'listings-grid' && detail.requestConfig.elt.id === 'load-more') {
      swapStates.set(detail.xhr, {listings: detail.target.childElementCount});
    }
  });
  document.addEventListener('htmx:afterSettle', function (event) {
    selection();
    handleBrokenImages();
    var previous = swapStates.get(event.detail.xhr);
    if (!previous) return;
    var element = event.target;
    if (element.hasAttribute('data-ui-state') && previous.phase !== element.dataset.uiState) {
      animateEntry(element);
    } else if (element.id === 'listings-grid' && previous.listings !== undefined) {
      Array.from(element.children).slice(previous.listings, previous.listings + 4).forEach(animateEntry);
    }
  });
  document.addEventListener('htmx:responseError', function (event) {
    var xhr = event.detail.xhr;
    notify(responseMessage(xhr.status, xhr.getResponseHeader('Content-Type'), xhr.responseText), 'error');
  });
  document.addEventListener('htmx:sendError', function () { notify(connectionError, 'error'); });
  document.addEventListener('htmx:timeout', function () { notify('请求超时，请刷新页面后重试', 'error'); });

  document.addEventListener('submit', async function (event) {
    var form = event.target;
    if (event.defaultPrevented || !form.matches('[data-action-form]')) return;
    event.preventDefault();
    if (form.dataset.busy) return;
    var button = event.submitter || form.querySelector('button[type="submit"], button:not([type])');
    var text = button && button.textContent;
    var restoreFocus = document.activeElement === button;
    var data = new FormData(form, event.submitter || undefined);
    form.dataset.busy = '1';
    form.setAttribute('aria-busy', 'true');
    var epoch = navigationEpoch;
    if (button) {
      button.disabled = true;
      button.textContent = '处理中…';
    }
    loading(1);
    try {
      var response = await postAction(form.action, data);
      if (epoch !== navigationEpoch) return;
      if (response.redirected) location.assign(response.url);
      else location.reload();
    } catch (error) {
      reportActionError(error);
      if (button && restoreFocus && document.activeElement === document.body) {
        button.disabled = false;
        button.focus({preventScroll: true});
      }
    } finally {
      delete form.dataset.busy;
      form.removeAttribute('aria-busy');
      if (button) {
        button.disabled = false;
        button.textContent = text;
      }
      selection();
      loading(-1);
    }
  });

  document.querySelectorAll('[data-autosize]').forEach(autosize);
  handleBrokenImages();
  selection();

  var toastMessage = new URLSearchParams(location.search).get('toast');
  if (toastMessage) {
    var url = new URL(location.href);
    notify(toastMessage, url.searchParams.get('toast_kind') === 'error' ? 'error' : 'success');
    url.searchParams.delete('toast');
    url.searchParams.delete('toast_kind');
    history.replaceState(history.state, '', url);
  }
})();
