(() => {
  const poller = document.getElementById('task-poller');
  if (!poller) return;
  let previousResponse;

  document.addEventListener('htmx:beforeSwap', (event) => {
    const update = event.detail;
    if (!update.shouldSwap || update.requestConfig.elt !== poller) return;
    if (previousResponse === update.serverResponse) {
      update.shouldSwap = false;
    } else {
      previousResponse = update.serverResponse;
    }
  });

  document.addEventListener('htmx:oobBeforeSwap', (event) => {
    const {target, fragment} = event.detail;
    if (!target.hasAttribute('data-task-live')) return;
    const updated = fragment.firstElementChild;
    if (updated) {
      updated.removeAttribute('hx-swap-oob');
      if (target.isEqualNode(updated)) event.detail.shouldSwap = false;
    }
  });
})();
