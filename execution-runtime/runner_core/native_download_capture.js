/**
 * 单次原生下载追踪：绑定fetch来源、Blob和站点自己的下载文件名。
 * 原生锚点下载原样放行；只阻止有本次来源证据的弹页兜底。
 * 不读取认证、不接管文件选择器、不设置下载策略、目录或文件名。
 */
(args) => {
  const key = '__runnerNativeDownload';
  const existing = window[key];
  const snapshot = (entry) => ({
    intent_id: entry.intent,
    page_url: entry.page,
    listener_active: entry.active,
    error: entry.error,
    unmatched_activity: entry.unmatchedActivity,
    files: entry.files.map((file) => ({
      source_url: file.source_url,
      expected_bytes: file.expected_bytes,
      suggested_filename: file.suggested_filename,
      state: file.state,
      response_status: file.response_status ?? null,
      blob_bytes: file.blob_bytes ?? null,
      blob_type: file.blob_type ?? null,
      download_name: file.download_name ?? null,
    })),
    source_response: entry.binding
      ? {
          state: entry.bindingState,
          http_status: entry.bindingStatus,
          request_matched: entry.bindingMatched,
        }
      : null,
  });
  if (args.op === 'read')
    return existing?.intent === args.intent_id ? snapshot(existing) : { missing: true };
  if (args.op === 'cancel') {
    if (!existing || existing.intent !== args.intent_id) return { missing: true };
    if (args.dispatched !== false || existing.files.some((file) => file.state !== 'armed'))
      return { cancelled: false, ...snapshot(existing) };
    existing.files.forEach((file) => {
      file.state = 'not_dispatched';
    });
    existing.cleanup();
    return { cancelled: true, ...snapshot(existing) };
  }
  if (args.op === 'release_unmatched') {
    if (!existing || existing.intent !== args.intent_id || existing.page !== location.href)
      return { missing: true };
    // 点击已送达，且未观察到绑定来源开始。只释放钩子，保留事实和禁止重放的账本。
    if (
      args.dispatched !== true ||
      existing.bindingState !== 'armed' ||
      existing.files.some((file) => file.state !== 'armed')
    )
      return { released: false, ...snapshot(existing) };
    existing.cleanup();
    return { released: true, ...snapshot(existing) };
  }
  if (args.op !== 'install' || args.page_url !== location.href)
    return { armed: false, reason: 'DOWNLOAD_PAGE_MISMATCH' };
  if (existing?.intent === args.intent_id && existing.active)
    return { armed: true, ...snapshot(existing) };
  if (existing?.active) return { armed: false, reason: 'DOWNLOAD_PREVIOUS_INTENT_UNRESOLVED' };
  if (args.response_binding && new URL(args.response_binding.url).origin !== location.origin)
    return { armed: false, reason: 'DOWNLOAD_RESPONSE_ORIGIN_MISMATCH' };
  const record = {
    intent: args.intent_id,
    page: location.href,
    active: true,
    error: null,
    unmatchedActivity: { download_anchors: 0, new_tab_anchors: 0, window_opens: 0 },
    files: args.files.map((file) => ({ ...file, state: 'armed' })),
    binding: args.response_binding ?? null,
    bindingState: 'armed',
    bindingStatus: null,
    bindingMatched: false,
  };
  const originalFetch = window.fetch;
  const originalOpen = window.open;
  const originalObjectURL = URL.createObjectURL;
  const xhrPrototype =
    record.binding && typeof XMLHttpRequest !== 'undefined' ? XMLHttpRequest.prototype : null;
  const originalXhrOpen = xhrPrototype?.open,
    originalXhrSend = xhrPrototype?.send;
  const xhrRequests = new WeakMap();
  if (
    ![originalFetch, originalOpen, originalObjectURL].every((fn) => typeof fn === 'function') ||
    (record.binding &&
      (!xhrPrototype ||
        typeof originalXhrOpen !== 'function' ||
        typeof originalXhrSend !== 'function'))
  )
    return { armed: false, reason: 'DOWNLOAD_CAPTURE_UNSUPPORTED' };
  const blobs = new WeakMap();
  const objectURLs = new Map();
  const sourceFiles = (address) => record.files.filter((file) => file.source_url === address);
  const terminal = (file) =>
    ['anchor_clicked', 'fallback_blocked', 'rejected_name'].includes(file.state);
  const cleanup = () => {
    record.active = false;
    if (window.fetch === wrappedFetch) window.fetch = originalFetch;
    if (window.open === wrappedOpen) window.open = originalOpen;
    if (URL.createObjectURL === wrappedObjectURL) URL.createObjectURL = originalObjectURL;
    if (xhrPrototype?.open === wrappedXhrOpen) xhrPrototype.open = originalXhrOpen;
    if (xhrPrototype?.send === wrappedXhrSend) xhrPrototype.send = originalXhrSend;
    document.removeEventListener('click', onAnchor, true);
  };
  record.cleanup = cleanup;
  const stable = (value) =>
    JSON.stringify(value, (_, item) =>
      item && typeof item === 'object' && !Array.isArray(item)
        ? Object.fromEntries(
            Object.keys(item)
              .sort()
              .map((key) => [key, item[key]]),
          )
        : item,
    );
  const bindingMatches = (method, address) =>
    record.active &&
    record.binding &&
    String(method).toUpperCase() === record.binding.method &&
    address === record.binding.url;
  const bindRequest = (body) => {
    try {
      record.bindingMatched = stable(JSON.parse(body)) === stable(record.binding.body);
    } catch {
      record.bindingMatched = false;
    }
    record.bindingState = record.bindingMatched ? 'sent' : 'rejected_before_send';
    if (!record.bindingMatched) {
      record.error = 'DOWNLOAD_SOURCE_REQUEST_MISMATCH';
      cleanup();
      throw Error(record.error);
    }
  };
  const field = (object, path) =>
    path
      .split('.')
      .reduce(
        (value, key) => (value && Object.hasOwn(value, key) ? value[key] : undefined),
        object,
      );
  const bindResponse = (status, body) => {
    record.bindingStatus = status;
    if (
      !record.binding.statuses.includes(status) ||
      field(body, record.binding.success.path) !== record.binding.success.equals
    ) {
      record.bindingState = status === 0 ? 'unknown' : 'rejected';
      record.error = 'DOWNLOAD_SOURCE_RESPONSE_REJECTED';
      cleanup();
      return;
    }
    try {
      const source = field(body, record.binding.fields.url),
        name = field(body, record.binding.fields.name),
        bytes = field(body, record.binding.fields.bytes);
      const url = new URL(source);
      if (
        !['https:', 'http:'].includes(url.protocol) ||
        url.username ||
        url.password ||
        url.hash ||
        typeof name !== 'string' ||
        !name ||
        /[/\\\x00-\x1f\x7f]/.test(name) ||
        !Number.isInteger(bytes) ||
        bytes <= 0 ||
        bytes > 2 ** 32
      )
        throw Error('invalid response metadata');
      record.files = [
        { source_url: url.href, suggested_filename: name, expected_bytes: bytes, state: 'armed' },
      ];
      record.bindingState = 'received';
    } catch {
      record.bindingState = 'invalid';
      record.error = 'DOWNLOAD_SOURCE_RESPONSE_INVALID';
      cleanup();
    }
  };
  const finishIfSettled = () => {
    if (record.files.every(terminal)) cleanup();
  };
  const wrappedFetch = function (...params) {
    let address;
    try {
      address = new URL(params[0]?.url || params[0], location.href).href;
    } catch {
      return Reflect.apply(originalFetch, this, params);
    }
    const method = params[1]?.method || params[0]?.method || 'GET';
    if (bindingMatches(method, address)) {
      bindRequest(params[1]?.body);
      return Reflect.apply(originalFetch, this, params).then(
        async (response) => {
          let body = null;
          try {
            body = await response.clone().json();
          } catch {
            /* 不能绑定元数据就拒绝本次取证，保留原响应供站点处理。 */
          }
          bindResponse(response.status, body);
          return response;
        },
        (error) => {
          bindResponse(0, null);
          throw error;
        },
      );
    }
    const files = record.active ? sourceFiles(address).filter((file) => !terminal(file)) : [];
    if (!files.length) return Reflect.apply(originalFetch, this, params);
    files.forEach((file) => {
      file.state = 'fetching';
    });
    const endFailedTransfer = (error) => {
      files
        .filter((file) => !terminal(file))
        .forEach((file) => {
          file.state = 'fetch_failed';
        });
      throw error;
    };
    // 不克隆或重复读取响应，不接触headers；仅追踪站点随后自己的blob()调用。
    return Reflect.apply(originalFetch, this, params).then((response) => {
      files.forEach((file) => {
        file.response_status = response.status;
      });
      const originalBlob = response.blob;
      response.blob = function (...blobArgs) {
        return Reflect.apply(originalBlob, this, blobArgs).then((blob) => {
          if (record.active) {
            blobs.set(blob, { source_url: address, bytes: blob.size, type: blob.type });
            files
              .filter((file) => !terminal(file))
              .forEach((file) => {
                file.state = 'blob_ready';
              });
          }
          return blob;
        }, endFailedTransfer);
      };
      return response;
    }, endFailedTransfer);
  };
  function wrappedXhrOpen(method, address, ...rest) {
    const result = Reflect.apply(originalXhrOpen, this, [method, address, ...rest]);
    let absolute;
    try {
      absolute = new URL(address, location.href).href;
    } catch {
      absolute = null;
    }
    xhrRequests.set(this, bindingMatches(method, absolute));
    return result;
  }
  function wrappedXhrSend(body, ...rest) {
    if (!record.active || !xhrRequests.get(this)) {
      return Reflect.apply(originalXhrSend, this, [body, ...rest]);
    }
    bindRequest(body);
    // DONE先于loadend，先绑定ZIP元数据，再让站点的Axios回调触发正常下载。
    const receive = () => {
      if (this.readyState !== 4) return;
      this.removeEventListener('readystatechange', receive);
      let value = null;
      try {
        value = this.responseType === 'json' ? this.response : JSON.parse(this.responseText);
      } catch {
        /* 明确缺失元数据，不伪造响应。 */
      }
      bindResponse(this.status, value);
    };
    this.addEventListener('readystatechange', receive);
    try {
      return Reflect.apply(originalXhrSend, this, [body, ...rest]);
    } catch (error) {
      this.removeEventListener('readystatechange', receive);
      if (record.bindingState === 'sent') bindResponse(0, null);
      throw error;
    }
  }
  const wrappedObjectURL = function (blob, ...rest) {
    const address = Reflect.apply(originalObjectURL, this, [blob, ...rest]);
    const source = record.active ? blobs.get(blob) : null;
    if (source) objectURLs.set(address, source);
    return address;
  };
  const activeSourceFiles = (source) => sourceFiles(source).filter((file) => !terminal(file));
  const fallbackFiles = (address) => {
    const blob = objectURLs.get(address);
    return activeSourceFiles(blob?.source_url || address).filter(
      (file) => blob || file.state !== 'armed' || record.bindingState === 'received',
    );
  };
  const blockFallback = (files) => {
    files.forEach((file) => {
      file.state = 'fallback_blocked';
    });
    record.error = 'DOWNLOAD_FALLBACK_BLOCKED';
  };
  const wrappedOpen = function (...params) {
    if (!record.active) return Reflect.apply(originalOpen, this, params);
    let absolute;
    try {
      absolute = new URL(String(params[0] || 'about:blank'), location.href).href;
    } catch {
      absolute = null;
    }
    const files = absolute ? fallbackFiles(absolute) : [];
    if (files.length) {
      blockFallback(files);
      finishIfSettled();
      return null;
    }
    record.unmatchedActivity.window_opens++;
    return Reflect.apply(originalOpen, this, params);
  };
  const onAnchor = (event) => {
    if (!record.active) return;
    const anchor = event.target?.closest?.('a');
    if (!anchor) return;
    const source = objectURLs.get(anchor.href);
    const download = anchor.hasAttribute?.('download') ?? Boolean(anchor.download);
    const files = source ? activeSourceFiles(source.source_url) : [];
    if (anchor.target === '_blank' && !download) {
      const fallback = fallbackFiles(anchor.href);
      if (fallback.length) {
        event.preventDefault();
        blockFallback(fallback);
        queueMicrotask(finishIfSettled);
        return;
      }
    }
    if (!files.length || !download) {
      // 没有本次 Blob 来源证明时保留真实浏览器行为。只记次数，不采集其他地址。
      if (download) record.unmatchedActivity.download_anchors++;
      else if (anchor.target === '_blank') record.unmatchedActivity.new_tab_anchors++;
      return;
    }
    const matches = files.filter(
      (file) =>
        file.suggested_filename === undefined || file.suggested_filename === anchor.download,
    );
    if (matches.length !== 1) {
      event.preventDefault();
      record.error = 'DOWNLOAD_FILENAME_MISMATCH';
      files.forEach((file) => {
        file.state = 'rejected_name';
      });
    } else {
      Object.assign(matches[0], {
        state: 'anchor_clicked',
        blob_bytes: source.bytes,
        blob_type: source.type,
        download_name: anchor.download,
      });
    }
    // 本次下载原样放行，等原事件传播结束后才释放；不影响浏览器的原生重名处理。
    queueMicrotask(finishIfSettled);
  };
  try {
    window.fetch = wrappedFetch;
    window.open = wrappedOpen;
    URL.createObjectURL = wrappedObjectURL;
    if (xhrPrototype) {
      xhrPrototype.open = wrappedXhrOpen;
      xhrPrototype.send = wrappedXhrSend;
    }
    if (
      window.fetch !== wrappedFetch ||
      window.open !== wrappedOpen ||
      URL.createObjectURL !== wrappedObjectURL ||
      (xhrPrototype &&
        (xhrPrototype.open !== wrappedXhrOpen || xhrPrototype.send !== wrappedXhrSend))
    )
      throw Error('DOWNLOAD_CAPTURE_UNSUPPORTED');
    document.addEventListener('click', onAnchor, true);
    window[key] = record;
  } catch {
    cleanup();
    return { armed: false, reason: 'DOWNLOAD_CAPTURE_UNSUPPORTED' };
  }
  // 未决意图只追踪本页匹配来源；本页其余锚点和弹页沿用原浏览器行为。
  return { armed: true, ...snapshot(record) };
};
