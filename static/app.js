(() => {
  'use strict';

  const $ = (sel) => document.querySelector(sel);

  const STATUS_LABEL = {
    parsing: '后台解析中',
    parsed: '待选择模型',
    queued: '排队中',
    processing: '翻译中',
    done: '已完成',
    error: '出错',
    interrupted: '已中断',
    paused: '已暂停',
  };
  const MODEL_LABEL = {
    fast: '标准 · Hy-MT3 1.8B',
    quality: '高质量 · Hy-MT3 7B',
  };
  const LANG_SHORT = {
    zh: '简体中文', en: 'English', ja: '日本語',
    ko: '한국어', de: 'Deutsch', fr: 'Français',
  };

  const els = {};
  const state = {
    jobId: null,
    meta: null,
    jobStatus: null,
    lastSeq: 0,
    es: null,
    canResume: false,
    pages: new Map(),
    blocks: new Map(),
    pageBlocks: new Map(),
    modelModes: null,
    workers: null,
    defaultModel: 'fast',
    pickModel: null,
    retransModel: null,
    startBusy: false,
    retransBusy: false,
    langBusy: false,
    layoutMode: 'overlay',
    origMode: 'collapsed',
  };
  let toastTimer = null;
  let dragDepth = 0;
  let metaPoll = null;
  let uploadBusy = false;
  let linkedBlockId = null;
  let layoutAsked = null;
  let searchHits = [];
  let searchIdx = -1;
  let rateState = null;
  let rateEma = 0;
  // Batched / lazy view fitting: avoid hundreds of forced reflows when opening a document.
  let fitIo = null;
  const fitQueue = new Set();
  let fitRaf = 0;
  const heightQueue = new Set();
  let heightRaf = 0;
  const dirtyText = new Set();
  let textRaf = 0;
  function flushText() {
    textRaf = 0;
    for (const rec of dirtyText) {
      if (state.blocks.get(rec.id) === rec && rec.status === 'streaming') {
        rec.textEl.textContent = rec.text;
      }
    }
    dirtyText.clear();
  }

  // ------------------------------------------------------------------ init

  function init() {
    const ids = [
      'emptyView', 'readerView', 'pages', 'dropzone', 'dropTitle', 'fileInput', 'targetSelect', 'autoTranslate',
      'sidebarCollapseBtn', 'sidebarReopenBtn', 'themeToggleBtn',
      'openBtn', 'topOpenBtn', 'glossaryBtn', 'glossaryModal', 'glossaryClose', 'glossaryText',
      'glossarySave', 'jobList', 'engineDot', 'engineText', 'docTitle', 'docMeta', 'progressText',
      'progressBar', 'banner', 'dropOverlay', 'toast', 'brandLink', 'main',
      'pauseBtn', 'archiveBtn', 'deleteBtn', 'workerInfo',
      'modelSelect', 'refreshModelsBtn', 'modelChip', 'fontDown', 'fontUp', 'layoutToggleBtn', 'origToggleBtn', 'searchInput', 'searchCount',
      'searchNext', 'archiveMenuBtn', 'archiveMenu',
      'translatePanel', 'confirmKicker', 'confirmTitle', 'confirmDesc', 'confirmSummary',
      'confirmTargetSelect', 'confirmLangNote',
      'modelChoices', 'confirmHint', 'startTranslateBtn', 'retranslateBtn',
      'retranslateModal', 'retranslateClose', 'retranslateDesc', 'retranslateModels',
      'retranslateTargetSelect',
      'retranslateHint', 'retranslateCancel', 'retranslateConfirm',
    ];
    ids.forEach((id) => { els[id] = document.getElementById(id); });

    const sidebarCollapsed = localStorage.getItem('yi_sidebar') === 'collapsed';
    document.body.classList.toggle('sidebar-collapsed', sidebarCollapsed);
    if (els.sidebarCollapseBtn) els.sidebarCollapseBtn.setAttribute('aria-expanded', sidebarCollapsed ? 'false' : 'true');
    if (els.sidebarReopenBtn) els.sidebarReopenBtn.setAttribute('aria-expanded', sidebarCollapsed ? 'true' : 'false');

    els.autoTranslate.checked = localStorage.getItem('yi_auto_translate') === '1';
    els.autoTranslate.addEventListener('change', () => localStorage.setItem('yi_auto_translate', els.autoTranslate.checked ? '1' : '0'));
    const savedLang = localStorage.getItem('yi_target');
    if (savedLang && LANG_SHORT[savedLang]) els.targetSelect.value = savedLang;
    els.targetSelect.addEventListener('change', () => {
      localStorage.setItem('yi_target', els.targetSelect.value);
    });
    const savedDefaultModel = localStorage.getItem('yi_default_model');
    if (savedDefaultModel && savedDefaultModel.trim()) {
      state.defaultModel = savedDefaultModel.trim();
    }

    els.openBtn.addEventListener('click', () => els.fileInput.click());
    if (els.sidebarCollapseBtn) els.sidebarCollapseBtn.addEventListener('click', () => setSidebarCollapsed(true));
    if (els.sidebarReopenBtn) els.sidebarReopenBtn.addEventListener('click', () => setSidebarCollapsed(false));

    let currentTheme = 'forest';
    try {
      if (localStorage.getItem('yi_theme') === 'light') currentTheme = 'light';
    } catch (e) { /* ignore */ }
    const applyTheme = (mode) => {
      currentTheme = mode === 'light' ? 'light' : 'forest';
      if (currentTheme === 'light') document.documentElement.dataset.theme = 'light';
      else delete document.documentElement.dataset.theme;
      try { localStorage.setItem('yi_theme', currentTheme); } catch (e) { /* ignore */ }
      if (els.themeToggleBtn) {
        const isLight = currentTheme === 'light';
        els.themeToggleBtn.textContent = isLight ? '深色' : '浅色';
        els.themeToggleBtn.setAttribute('aria-pressed', isLight ? 'true' : 'false');
      }
    };
    applyTheme(currentTheme);
    if (els.themeToggleBtn) {
      els.themeToggleBtn.addEventListener('click', () => {
        applyTheme(currentTheme === 'light' ? 'forest' : 'light');
      });
    }
    els.pauseBtn.addEventListener('click', onPauseClick);
    els.archiveBtn.addEventListener('click', () => {
      toggleArchiveMenu(false);
      if (state.jobId) downloadArchive(state.jobId, false);
    });
    els.archiveMenuBtn.addEventListener('click', (e) => { e.stopPropagation(); toggleArchiveMenu(); });
    els.archiveMenu.addEventListener('click', (e) => {
      const b = e.target.closest('button[data-light]');
      if (!b) return;
      toggleArchiveMenu(false);
      if (state.jobId) downloadArchive(state.jobId, b.dataset.light === '1');
    });
    document.addEventListener('click', (e) => {
      toggleArchiveMenu(false);
      const t = e.target;
      if (t && t.closest && (t.closest('.t-block') || t.closest('.src-peek'))) return;
      closeAllPeeks();
    });
    // Empty-state select = preferred default for the confirm step (no server switch here;
    // the actual per-document choice happens after background parsing and may auto-switch).
    els.modelSelect.addEventListener('change', () => {
      state.defaultModel = els.modelSelect.value || 'fast';
      try { localStorage.setItem('yi_default_model', state.defaultModel); } catch (e) { /* ignore */ }
      updateModelUI();
    });
    if (els.refreshModelsBtn) {
      els.refreshModelsBtn.addEventListener('click', async () => {
        els.refreshModelsBtn.disabled = true;
        try {
          const r = await fetch('/api/models/reload', { method: 'POST' });
          if (!r.ok) throw new Error('刷新失败');
          const data = await r.json();
          await refreshMeta();
          const modes = (data.models && data.models.modes) || (state.modelModes && state.modelModes.modes) || [];
          const avail = modes.filter((m) => m.available).length;
          toast(`已刷新本地模型：当前可用 ${avail} 个`, 2400);
        } catch (err) {
          toast(err.message || '刷新模型失败', 3000);
        } finally {
          els.refreshModelsBtn.disabled = false;
        }
      });
    }
    els.startTranslateBtn.addEventListener('click', startTranslate);
    if (els.confirmTargetSelect) els.confirmTargetSelect.addEventListener('change', onConfirmLangChange);
    if (els.retranslateTargetSelect) els.retranslateTargetSelect.addEventListener('change', updateRetranslateHint);
    els.modelChoices.addEventListener('change', (e) => {
      const inp = e.target.closest && e.target.closest('input[type="radio"]');
      if (!inp) return;
      state.pickModel = inp.value;
      markModelChoice(els.modelChoices, inp.value);
      updateConfirmHint();
    });
    els.retranslateBtn.addEventListener('click', openRetranslateModal);
    els.retranslateClose.addEventListener('click', closeRetranslateModal);
    els.retranslateCancel.addEventListener('click', closeRetranslateModal);
    els.retranslateModal.addEventListener('click', (e) => {
      if (e.target === els.retranslateModal) closeRetranslateModal();
    });
    els.retranslateModels.addEventListener('change', (e) => {
      const inp = e.target.closest && e.target.closest('input[type="radio"]');
      if (!inp) return;
      state.retransModel = inp.value;
      markModelChoice(els.retranslateModels, inp.value);
      updateRetranslateHint();
    });
    els.retranslateConfirm.addEventListener('click', submitRetranslate);
    els.fontDown.addEventListener('click', () => applyFont(readFontSize() - 1));
    els.fontUp.addEventListener('click', () => applyFont(readFontSize() + 1));
    if (localStorage.getItem('yi_layout') === 'flow') state.layoutMode = 'flow';
    if (els.layoutToggleBtn) {
      els.layoutToggleBtn.addEventListener('click', () => {
        state.layoutMode = state.layoutMode === 'overlay' ? 'flow' : 'overlay';
        try { localStorage.setItem('yi_layout', state.layoutMode); } catch (e) { /* ignore */ }
        applyLayoutMode();
        toast(state.layoutMode === 'overlay'
          ? '已切换为对齐原文排版（右栏按原文位置与表格结构排布）'
          : '已切换为流式阅读（右栏按段落顺序排布）');
      });
    }
    // 原文框默认收起：点击段落只联动左侧原文；点击工具栏按钮展开后才在段落下方弹出原文框。
    state.origMode = localStorage.getItem('yi_orig') === 'expand' ? 'expand' : 'collapsed';
    if (els.origToggleBtn) {
      els.origToggleBtn.addEventListener('click', (e) => {
        e.stopPropagation();
        state.origMode = state.origMode === 'collapsed' ? 'expand' : 'collapsed';
        try { localStorage.setItem('yi_orig', state.origMode); } catch (e) { /* ignore */ }
        applyOrigMode();
        toast(state.origMode === 'expand'
          ? '原文框已展开模式：点击译文段落弹出对应原文框（最多一个，点空白或 Esc 收起）'
          : '原文框已收起：点击段落只联动左侧原文，不再弹出原文框');
      });
    }
    applyLayoutMode();
    applyOrigMode();
    applyFont(readFontSize());
    els.searchInput.addEventListener('input', () => runSearch(true));
    els.searchInput.addEventListener('keydown', (e) => {
      if (e.key === 'Enter') { e.preventDefault(); jumpSearch(e.shiftKey ? -1 : 1); }
      if (e.key === 'Escape') els.searchInput.blur();
    });
    els.searchNext.addEventListener('click', () => jumpSearch(1));
    els.deleteBtn.addEventListener('click', () => {
      if (state.jobId) deleteJob(state.jobId, state.meta && state.meta.filename);
    });
    els.topOpenBtn.addEventListener('click', () => els.fileInput.click());
    els.dropzone.addEventListener('click', () => els.fileInput.click());
    els.dropzone.addEventListener('keydown', (e) => {
      if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); els.fileInput.click(); }
    });
    els.fileInput.addEventListener('change', () => {
      const f = els.fileInput.files && els.fileInput.files[0];
      if (f) uploadFile(f);
    });

    els.brandLink.addEventListener('click', (e) => { e.preventDefault(); showEmpty(); });
    els.glossaryBtn.addEventListener('click', openGlossary);
    els.glossaryClose.addEventListener('click', closeGlossary);
    els.glossarySave.addEventListener('click', saveGlossary);
    els.glossaryModal.addEventListener('click', (e) => {
      if (e.target === els.glossaryModal) closeGlossary();
    });
    document.addEventListener('keydown', (e) => {
      if (e.key === 'Escape') {
        closeGlossary();
        closeRetranslateModal();
        els.dropOverlay.classList.add('hidden');
        toggleArchiveMenu(false);
        dragDepth = 0;
        closeAllPeeks();
        if (linkedBlockId) setLinked(null);
        return;
      }
      if (e.ctrlKey || e.metaKey || e.altKey) return;
      if (!state.jobId || els.readerView.classList.contains('hidden')) return;
      const tag = ((e.target && e.target.tagName) || '').toLowerCase();
      if (tag === 'input' || tag === 'textarea' || tag === 'select') return;
      if (e.key === 'j' || e.key === 'J') { e.preventDefault(); moveLinked(1); }
      else if (e.key === 'k' || e.key === 'K') { e.preventDefault(); moveLinked(-1); }
    });

    bindDragAndDrop();
    bindSplitter();
    applySplit(readSplitRatio());
    window.addEventListener('hashchange', onHashChange);

    refreshMeta();
    loadJobsList();
    onHashChange();
  }

  function onHashChange() {
    const m = location.hash.match(/^#doc=(.+)$/);
    if (m) {
      const id = decodeURIComponent(m[1]);
      if (id !== state.jobId) openJob(id);
    } else if (state.jobId) {
      showEmpty(true);
    }
  }

  // --------------------------------------------------------- meta / sidebar

  async function refreshMeta() {
    try {
      const r = await fetch('/api/meta');
      if (!r.ok) throw new Error('meta failed');
      const m = await r.json();
      const llm = m.llm || {};
      state.modelModes = m.model_modes || null;
      state.workers = m.workers || null;
      updateModelUI();
      renderWorkers(m.workers);
      if (state.jobId && (state.jobStatus === 'parsing' || state.jobStatus === 'parsed')) updateConfirmPanel();
      const running = !!llm.running;
      els.engineDot.className = 'status-dot ' + (running ? 'ok' : 'wait');
      if (running) {
        const label = llm.gpu ? 'GPU 加速' : (llm.preferred === 'gpu' ? 'CPU 回退' : 'CPU 推理');
        const shortName = (m.model_modes && m.model_modes.active_short) || m.model;
        els.engineText.textContent = `${label} · ${shortName}`;
        els.engineText.title = llm.gpu
          ? `CUDA：${llm.gpu_name || 'NVIDIA GPU'}`
          : (llm.gpu_available ? '检测到 GPU，但当前实例未启用' : '未检测到可用 GPU，使用 CPU');
        if (metaPoll) { clearInterval(metaPoll); metaPoll = null; }
      } else {
        els.engineText.textContent = '翻译服务启动中…';
        els.engineText.title = '';
        if (!metaPoll) metaPoll = setInterval(refreshMeta, 2000);
      }
    } catch (err) {
      els.engineDot.className = 'status-dot err';
      els.engineText.textContent = '本地服务未连接';
      els.engineText.title = '请确认终端中的 ./start.sh 仍在运行；恢复后会自动重连';
      if (!metaPoll) metaPoll = setInterval(refreshMeta, 3000);
    }
  }

  function renderWorkers(w) {
    if (!w || !els.workerInfo) return;
    const parts = [`并行 ${w.parallel}×${w.in_job || 1}路`];
    if (w.running) parts.push(`运行 ${w.running}`);
    if (w.queued) parts.push(`排队 ${w.queued}`);
    if (w.parsing) parts.push(`解析 ${w.parsing}`);
    if (w.parsed) parts.push(`待翻译 ${w.parsed}`);
    if (w.paused) parts.push(`暂停 ${w.paused}`);
    els.workerInfo.textContent = parts.join(' · ');
    els.workerInfo.title = `翻译工作线程：最多 ${w.parallel} 个文档同时翻译，每个文档并发 ${w.in_job || 1} 段；另有后台解析队列`;
  }

  function modeShort(id) {
    const info = state.modelModes;
    const m = info && (info.modes || []).find((x) => x.id === id);
    return m ? m.short : (MODEL_LABEL[id] || id || '');
  }

  function modeAvailable(id) {
    const modes = (state.modelModes && state.modelModes.modes) || [];
    return modes.some((m) => m.id === id && m.available);
  }

  function updateModelUI() {
    const info = state.modelModes;
    if (!info) return;
    const modes = info.modes || [];
    els.modelSelect.innerHTML = '';
    for (const mode of modes) {
      const opt = document.createElement('option');
      opt.value = mode.id;
      opt.textContent = mode.label + (mode.available ? '' : '（未下载）');
      opt.disabled = !mode.available;
      els.modelSelect.appendChild(opt);
    }
    // Preferred default for the confirm step; fall back to fast / loaded / first available model.
    let pref = state.defaultModel;
    if (!modeAvailable(pref)) {
      if (modeAvailable('fast')) pref = 'fast';
      else if (modeAvailable(info.active)) pref = info.active;
      else {
        const first = modes.find((m) => m.available);
        pref = first ? first.id : 'fast';
      }
    }
    state.defaultModel = pref;
    els.modelSelect.value = pref;
    const activeShort = info.active_short || modeShort(info.active);
    els.modelChip.textContent = '默认 ' + modeShort(pref);
    const availCount = modes.filter((m) => m.available).length;
    els.modelChip.title = `默认翻译模型：${modeShort(pref)}；当前引擎已加载：${activeShort}；本地可用模型 ${availCount} 个（支持在 models/ 目录热插拔 GGUF）`;
  }

  // ------------------------------------------------- confirm step (model choice)

  function pickDefaultModel() {
    const info = state.modelModes || {};
    const modes = info.modes || [];
    const avail = (id) => modes.some((m) => m.id === id && m.available);
    if (state.pickModel && avail(state.pickModel)) return state.pickModel;
    if (state.defaultModel && avail(state.defaultModel)) return state.defaultModel;
    if (state.meta && state.meta.model && avail(state.meta.model)) return state.meta.model;
    if (info.active && avail(info.active)) return info.active;
    const first = modes.find((m) => m.available);
    return first ? first.id : null;
  }

  function renderModelChoices(container, name, selected, disabled) {
    container.innerHTML = '';
    const modes = (state.modelModes && state.modelModes.modes) || [];
    for (const m of modes) {
      const label = document.createElement('label');
      label.className = 'model-opt' + (m.available ? '' : ' disabled') + (m.id === selected ? ' selected' : '');
      const input = document.createElement('input');
      input.type = 'radio';
      input.name = name;
      input.value = m.id;
      input.checked = m.id === selected;
      input.disabled = !!disabled || !m.available;
      const body = document.createElement('span');
      body.className = 'mo-body';
      const head = document.createElement('span');
      head.className = 'mo-head';
      const nm = document.createElement('span');
      nm.className = 'mo-name';
      nm.textContent = m.label;
      const tag = document.createElement('span');
      tag.className = 'mo-tag';
      if (m.id === 'fast') {
        tag.textContent = m.available ? '默认 · 快' : '未下载';
      } else if (m.id === 'quality') {
        tag.textContent = m.available ? `高质量 · ${m.size_gb}GB` : '未下载';
      } else if (m.source === 'config') {
        tag.textContent = m.available ? `自定义 · ${m.size_gb}GB` : '缺失';
      } else {
        tag.textContent = m.available ? `自动发现 · ${m.size_gb}GB` : '缺失';
      }
      head.append(nm, tag);
      const sub = document.createElement('span');
      sub.className = 'mo-sub';
      if (m.description) {
        sub.textContent = m.available ? m.description : (m.download_hint ? `尚未下载：运行 ${m.download_hint}` : m.description);
      } else if (m.id === 'fast') {
        sub.textContent = 'Hy-MT3 1.8B · 显存占用小、速度快，适合大多数文献';
      } else if (m.id === 'quality' && m.available) {
        sub.textContent = 'Hy-MT3 7B · 译文更准确，占用约 5.2GB 显存/内存，速度较慢';
      } else if (m.id === 'quality') {
        sub.textContent = `尚未下载：在项目目录运行 ${m.download_hint || './scripts/yi model install quality'}（约 5.2GB）`;
      } else {
        sub.textContent = `${m.model} · 本地 GGUF 模型`;
      }
      body.append(head, sub);
      label.append(input, body);
      container.appendChild(label);
    }
  }

  function markModelChoice(container, value) {
    for (const lab of container.querySelectorAll('.model-opt')) {
      const inp = lab.querySelector('input[type="radio"]');
      lab.classList.toggle('selected', !!inp && inp.value === value);
    }
  }

  function langLabel(code) {
    return LANG_SHORT[code] || code || '';
  }

  function jobLang() {
    return (state.meta && state.meta.target_lang) || 'zh';
  }

  function updateConfirmHint() {
    const info = state.modelModes || {};
    const sel = state.pickModel;
    const parsing = state.jobStatus === 'parsing';
    if (!sel) { els.confirmHint.textContent = ''; return; }
    const m = (info.modes || []).find((x) => x.id === sel);
    if (!m) { els.confirmHint.textContent = ''; return; }
    if (parsing) {
      els.confirmHint.textContent = '解析正在后台进行，完成后即可点击开始翻译';
      return;
    }
    if (!m.available) { els.confirmHint.textContent = m.download_hint ? `该模型尚未下载：请运行 ${m.download_hint}` : '该模型尚未就绪'; return; }
    if (info.active === sel) {
      els.confirmHint.textContent = `翻译引擎已加载 ${m.short}，点击开始即可翻译`;
      return;
    }
    const w = state.workers || {};
    const active = (w.running || 0) + (w.queued || 0);
    els.confirmHint.textContent = active
      ? `当前有 ${active} 个任务正在翻译；切到 ${m.label} 需等待其完成或先暂停`
      : `开始时会先切换到 ${m.label}（重启本地翻译引擎，约需数秒）`;
  }

  function updateConfirmPanel() {
    if (!els.translatePanel) return;
    const st = state.jobStatus;
    const show = (st === 'parsing' || st === 'parsed') && !!state.jobId;
    els.translatePanel.classList.toggle('hidden', !show);
    if (!show) return;
    const parsing = st === 'parsing';
    const pagesTotal = (state.meta && state.meta.page_count) || 0;
    let loaded = 0;
    for (const pg of state.pages.values()) if (pg.loaded) loaded += 1;
    const totalBlocks = state.blocks.size;
    els.confirmKicker.textContent = parsing ? '后台解析中' : '解析完成 · 待确认';
    els.confirmTitle.textContent = parsing ? '正在先解析文档，稍后选择模型' : '选择翻译模型，开始翻译';
    els.confirmDesc.textContent = parsing
      ? '已开始渲染页面、提取文字并识别扫描页（OCR）。解析期间可以浏览已出现的左侧原文页面；解析完成后选择模型并确认，再开始翻译。'
      : '原文解析已在后台完成，可先浏览左侧页面确认内容。选好翻译模型并点击「开始翻译」，右侧会逐段流式显示译文。';
    els.confirmSummary.innerHTML = '';
    const chips = [];
    if (pagesTotal) chips.push(`${pagesTotal} 页`);
    if (parsing) chips.push(`已解析 ${loaded}/${pagesTotal || '?'} 页`);
    else chips.push(`${totalBlocks} 段`);
    for (const text of chips) {
      const s = document.createElement('span');
      s.className = 'confirm-chip';
      s.textContent = text;
      els.confirmSummary.appendChild(s);
    }
    const curLang = jobLang();
    if (els.confirmTargetSelect) {
      const hasOpt = Array.from(els.confirmTargetSelect.options).some((o) => o.value === curLang);
      if (!state.langBusy) els.confirmTargetSelect.value = hasOpt ? curLang : 'zh';
      els.confirmTargetSelect.disabled = !!state.langBusy || !!state.startBusy;
    }
    if (els.confirmLangNote) {
      els.confirmLangNote.textContent = parsing
        ? '解析在后台进行，现在也可切换译文语言；解析结果会保留，无需重新解析'
        : `解析结果会保留，点击「开始翻译」后将按 ${langLabel(curLang)} 生成译文`;
    }
    const sel = pickDefaultModel();
    state.pickModel = sel;
    renderModelChoices(els.modelChoices, 'translateModel', sel, parsing);
    const ok = !parsing && !!sel && modeAvailable(sel) && !state.langBusy;
    els.startTranslateBtn.disabled = !ok || state.startBusy;
    els.startTranslateBtn.textContent = state.startBusy
      ? '正在准备…'
      : (parsing ? '等待解析完成…' : '开始翻译');
    updateConfirmHint();
  }

  async function onConfirmLangChange() {
    if (!state.jobId || state.langBusy) return;
    const id = state.jobId;
    const next = els.confirmTargetSelect.value;
    const prev = jobLang();
    if (!next || next === prev) return;
    state.langBusy = true;
    updateConfirmPanel();
    try {
      const r = await fetch(`/api/jobs/${encodeURIComponent(id)}/language`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ target_lang: next }),
      });
      if (!r.ok) {
        let d = '切换译文语言失败';
        try { const j = await r.json(); if (j && j.detail) d = j.detail; } catch (e) {}
        throw new Error(d);
      }
      const data = await r.json();
      if (state.jobId !== id) return;
      state.meta = state.meta || {};
      state.meta.target_lang = data.target_lang || next;
      try { localStorage.setItem('yi_target', state.meta.target_lang); } catch (e) { /* ignore */ }
      if (els.targetSelect) els.targetSelect.value = state.meta.target_lang;
      renderHeader();
      updateHeader();
      loadJobsList();
      toast(`译文语言已设为 ${langLabel(state.meta.target_lang)}`, 2400);
    } catch (err) {
      if (state.jobId === id && els.confirmTargetSelect) els.confirmTargetSelect.value = prev;
      if (state.jobId === id) toast(err.message || '切换译文语言失败', 4000);
    } finally {
      if (state.jobId === id) {
        state.langBusy = false;
        updateConfirmPanel();
      }
    }
  }

  async function startTranslate() {
    if (!state.jobId || state.startBusy) return;
    const model = state.pickModel;
    if (!model) { toast('请先选择翻译模型'); return; }
    const info = state.modelModes || {};
    const target = (info.modes || []).find((m) => m.id === model);
    if (target && !target.available) {
      toast('该模型尚未准备好，请在「模型与设置」中安装。');
      return;
    }
    state.startBusy = true;
    updateConfirmPanel();
    const targetLang = jobLang();
    const switching = info.active !== model;
    if (switching) toast(`正在加载 ${target ? target.label : model} 模型（重启本地翻译引擎，约数秒）`, 4200);
    try {
      const r = await fetch(`/api/jobs/${encodeURIComponent(state.jobId)}/translate`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ model, target_lang: targetLang }),
      });
      if (!r.ok) {
        let d = '开始翻译失败';
        try { const j = await r.json(); if (j && j.detail) d = j.detail; } catch (e) {}
        throw new Error(d);
      }
      const data = await r.json();
      state.meta = state.meta || {};
      state.meta.model = data.model || model;
      state.meta.target_lang = data.target_lang || targetLang;
      state.jobStatus = data.status || 'queued';
      rateState = null;
      rateEma = 0;
      els.translatePanel.classList.add('hidden');
      renderHeader();
      updateHeader();
      renderControls();
      if (!state.es && state.jobId) connectEvents(state.jobId, state.lastSeq);
      toast(`已开始翻译：${target ? target.label : model} → ${langLabel(state.meta.target_lang)}`, 3200);
      refreshMeta();
      loadJobsList();
    } catch (err) {
      toast(err.message || '开始翻译失败', 4500);
    } finally {
      state.startBusy = false;
      updateConfirmPanel();
    }
  }

  // ---------------------------------------------------- full retranslate modal

  function openRetranslateModal() {
    if (!state.jobId) return;
    const cur = (state.meta && state.meta.model) || 'fast';
    const modes = (state.modelModes && state.modelModes.modes) || [];
    // Prefer another available model when the document is done (typical "1.8B 不够好" case).
    const other = modes.find((m) => m.available && m.id !== cur);
    state.retransModel = other ? other.id : cur;
    const curLang = jobLang();
    if (els.retranslateTargetSelect) {
      els.retranslateTargetSelect.value = curLang;
      els.retranslateTargetSelect.disabled = false;
    }
    els.retranslateDesc.textContent = `将重新翻译全部 ${state.blocks.size} 段并覆盖当前译文（当前译文语言：${langLabel(curLang)}）；页面解析与 OCR 结果会保留，无需重新解析。`;
    renderModelChoices(els.retranslateModels, 'retransModel', state.retransModel, false);
    updateRetranslateHint();
    els.retranslateModal.classList.remove('hidden');
  }

  function closeRetranslateModal() {
    els.retranslateModal.classList.add('hidden');
  }

  function updateRetranslateHint() {
    const info = state.modelModes || {};
    const sel = state.retransModel;
    const m = (info.modes || []).find((x) => x.id === sel);
    const curLang = jobLang();
    const selLang = (els.retranslateTargetSelect && els.retranslateTargetSelect.value) || curLang;
    const langNote = selLang !== curLang
      ? `；译文语言将从 ${langLabel(curLang)} 改为 ${langLabel(selLang)}`
      : '';
    if (!m) { els.retranslateHint.textContent = ''; return; }
    const cur = (state.meta && state.meta.model) || 'fast';
    if (!m.available) {
      els.retranslateHint.textContent = (m.download_hint ? `该模型尚未下载：运行 ${m.download_hint}` : '该模型尚未就绪') + langNote;
      return;
    }
    const same = sel === cur;
    let hint = same
      ? `与当前译文使用相同模型（${m.short}），将忽略缓存重新生成`
      : `将从 ${modeShort(cur) || MODEL_LABEL[cur] || cur} 改为 ${m.label}`;
    if (!same && info.active !== sel) hint += '，开始时会重启本地翻译引擎（约数秒）';
    els.retranslateHint.textContent = hint + langNote;
  }

  async function submitRetranslate() {
    if (!state.jobId || state.retransBusy) return;
    const model = state.retransModel;
    if (!model) { toast('请选择翻译模型'); return; }
    const info = state.modelModes || {};
    const m = (info.modes || []).find((x) => x.id === model);
    if (m && !m.available) { toast('该模型尚未下载，无法重新翻译'); return; }
    const targetLang = (els.retranslateTargetSelect && els.retranslateTargetSelect.value) || jobLang();
    state.retransBusy = true;
    els.retranslateConfirm.disabled = true;
    if (els.retranslateTargetSelect) els.retranslateTargetSelect.disabled = true;
    const switching = info.active !== model;
    els.retranslateConfirm.textContent = switching ? '正在加载模型…' : '正在重新翻译…';
    if (switching) toast(`正在加载 ${m ? m.label : model} 模型（重启本地翻译引擎，约数秒）`, 4200);
    try {
      const r = await fetch(`/api/jobs/${encodeURIComponent(state.jobId)}/retranslate`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ model, force: true, target_lang: targetLang }),
      });
      if (!r.ok) {
        let d = '重新翻译失败';
        try { const j = await r.json(); if (j && j.detail) d = j.detail; } catch (e) {}
        throw new Error(d);
      }
      const data = await r.json();
      state.meta = state.meta || {};
      state.meta.model = data.model || model;
      state.meta.target_lang = data.target_lang || targetLang;
      state.jobStatus = data.status || 'queued';
      rateState = null;
      rateEma = 0;
      closeRetranslateModal();
      resetAllBlocks();
      renderHeader();
      renderControls();
      if (!state.es && state.jobId) connectEvents(state.jobId, state.lastSeq);
      toast(`已开始用 ${m ? m.label : model} 重新翻译为 ${langLabel(state.meta.target_lang)}`, 3200);
      refreshMeta();
      loadJobsList();
    } catch (err) {
      toast(err.message || '重新翻译失败', 4500);
    } finally {
      state.retransBusy = false;
      els.retranslateConfirm.disabled = false;
      els.retranslateConfirm.textContent = '确认重新翻译';
      if (els.retranslateTargetSelect) els.retranslateTargetSelect.disabled = false;
    }
  }

  async function loadJobsList() {
    try {
      const r = await fetch('/api/jobs');
      if (!r.ok) throw new Error('list failed');
      const data = await r.json();
      renderWorkers(data.workers);
      const jobs = data.jobs || [];
      els.jobList.innerHTML = '';
      if (!jobs.length) {
        const empty = document.createElement('div');
        empty.className = 'job-empty';
        empty.textContent = '还没有文档';
        els.jobList.appendChild(empty);
        return;
      }
      for (const j of jobs) {
        const item = document.createElement('div');
        item.className = 'job-item' + (j.id === state.jobId ? ' active' : '');

        const main = document.createElement('button');
        main.type = 'button';
        main.className = 'job-main';
        main.title = j.filename;
        const top = document.createElement('div');
        top.className = 'job-top';
        const dot = document.createElement('span');
        dot.className = 'j-dot ' + (j.status || '');
        const name = document.createElement('span');
        name.className = 'job-name';
        name.textContent = j.filename;
        top.append(dot, name);

        const meta = document.createElement('div');
        meta.className = 'job-meta';
        const st = STATUS_LABEL[j.status] || j.status || '';
        let metaTxt = `${st} · ${j.page_count || '—'} 页 · 译为${LANG_SHORT[j.target_lang] || j.target_lang || ''}`;
        if (j.blocks_total) metaTxt += ` · ${j.blocks_done}/${j.blocks_total} 段`;
        meta.textContent = metaTxt;
        main.append(top, meta);
        main.addEventListener('click', () => {
          if (j.id !== state.jobId) openJob(j.id);
        });
        item.appendChild(main);

        const acts = document.createElement('div');
        acts.className = 'job-actions';
        if (j.status === 'queued' || j.status === 'processing') {
          acts.appendChild(actBtn('暂停', '暂停翻译并释放工作线程', () => pauseJob(j.id)));
        } else if (j.status === 'paused' || j.can_resume) {
          acts.appendChild(actBtn('继续', '继续翻译剩余段落', () => resumeJob(j.id)));
        } else if (j.status === 'parsed') {
          acts.appendChild(actBtn('翻译', '选择翻译模型并开始翻译', () => {
            if (j.id === state.jobId) {
              els.main.scrollTo({ top: 0, behavior: 'smooth' });
              if (!els.startTranslateBtn.disabled) els.startTranslateBtn.focus();
            } else {
              openJob(j.id);
            }
          }));
        }
        acts.appendChild(actBtn('归档', '保存为 ZIP 归档，离线可读', () => downloadArchive(j.id)));
        acts.appendChild(actBtn('删除', '删除文档及其译文', () => deleteJob(j.id, j.filename), true));
        item.appendChild(acts);
        els.jobList.appendChild(item);
      }
    } catch (err) { /* sidebar is non-critical */ }
  }

  function actBtn(label, title, onClick, danger) {
    const b = document.createElement('button');
    b.type = 'button';
    b.className = 'job-act' + (danger ? ' danger' : '');
    b.textContent = label;
    b.title = title || label;
    b.addEventListener('click', (e) => { e.stopPropagation(); onClick(); });
    return b;
  }

  // ------------------------------------------------------- job management

  async function pauseJob(id) {
    try {
      const r = await fetch(`/api/jobs/${encodeURIComponent(id)}/pause`, { method: 'POST' });
      if (!r.ok) {
        let d = '暂停失败';
        try { const j = await r.json(); if (j && j.detail) d = j.detail; } catch (e) {}
        throw new Error(d);
      }
      loadJobsList();
    } catch (err) { toast(err.message || '暂停失败'); }
  }

  async function resumeJob(id) {
    try {
      const r = await fetch(`/api/jobs/${encodeURIComponent(id)}/resume`, { method: 'POST' });
      if (!r.ok) {
        let d = '继续失败';
        try { const j = await r.json(); if (j && j.detail) d = j.detail; } catch (e) {}
        throw new Error(d);
      }
      if (state.jobId === id && !state.es) connectEvents(id, state.lastSeq);
      loadJobsList();
    } catch (err) { toast(err.message || '继续失败'); }
  }

  async function deleteJob(id, name) {
    const label = name || (state.meta && state.meta.filename) || '该文档';
    if (!window.confirm(`删除「${label}」？\n将同时删除原文、页面图像和已生成的译文，无法恢复。`)) return;
    try {
      const r = await fetch(`/api/jobs/${encodeURIComponent(id)}`, { method: 'DELETE' });
      if (!r.ok) throw new Error('删除失败');
      toast('已删除');
      if (state.jobId === id) showEmpty();
      else loadJobsList();
    } catch (err) { toast(err.message || '删除失败'); }
  }

  function downloadArchive(id, light) {
    const a = document.createElement('a');
    a.href = `/api/jobs/${encodeURIComponent(id)}/archive` + (light ? '?light=1' : '');
    a.download = '';
    document.body.appendChild(a);
    a.click();
    a.remove();
    toast(light
      ? '正在打包轻量归档：双语 HTML + Markdown + 原文（不含页面图）'
      : '正在打包归档：双语 HTML + Markdown + 原文 + 页面图');
  }

  function onPauseClick() {
    if (!state.jobId) return;
    const st = state.jobStatus;
    if (st === 'paused' || st === 'interrupted' || st === 'error' || (st === 'done' && state.canResume)) resumeJob(state.jobId);
    else pauseJob(state.jobId);
  }

  function renderControls() {
    const st = state.jobStatus;
    const resumeMode = st === 'paused' || st === 'interrupted' || st === 'error'
      || (st === 'done' && state.canResume);
    const showPause = st === 'queued' || st === 'processing' || resumeMode;
    els.pauseBtn.classList.toggle('hidden', !showPause);
    els.pauseBtn.textContent = resumeMode ? '继续' : '暂停';
    els.pauseBtn.title = resumeMode ? '继续翻译' : '暂停并释放工作线程（已译段落会保留）';
    const st2 = state.jobStatus;
    const showRetranslate = ['done', 'error', 'paused', 'interrupted'].includes(st2) && state.blocks.size > 0;
    els.retranslateBtn.classList.toggle('hidden', !showRetranslate);
    els.retranslateBtn.title = '换一个模型重新翻译整篇文档（覆盖现有译文）';
  }

  function resetStreamingBlocks() {
    for (const rec of state.blocks.values()) {
      if (rec.status !== 'streaming') continue;
      resetRecForRetry(rec);
      updatePageStatus(rec.page);
    }
  }

  function resetAllBlocks() {
    for (const rec of state.blocks.values()) {
      rec.text = '';
      rec.cached = false;
      rec.kept = rec.translate === false || false;
      rec.el.classList.remove('done', 'error', 'streaming', 'search-hit', 'search-cur', 'kept');
      if (rec.translate === false) rec.el.classList.add('kept');
      resetRecForRetry(rec);
      if (rec.translate === false) rec.el.classList.add('kept');
    }
    searchHits = [];
    searchIdx = -1;
    if (els.searchCount) els.searchCount.textContent = '';
    rateState = null;
    rateEma = 0;
    updateAllPageStatus();
  }

  // ------------------------------------------------------------- uploading

  function setUploadBusy(busy) {
    uploadBusy = busy;
    els.dropzone.classList.toggle('busy', busy);
    els.dropTitle.textContent = busy ? '正在上传并解析…' : '拖入 PDF，或点击选择文件';
  }

  async function uploadFile(file) {
    if (uploadBusy) return;
    if (!file) return;
    if (!/\.pdf$/i.test(file.name) && file.type !== 'application/pdf') {
      toast('目前只支持 PDF 文件');
      return;
    }
    const fd = new FormData();
    fd.append('file', file, file.name);
    fd.append('target_lang', els.targetSelect.value);
    fd.append('auto_translate', String(els.autoTranslate.checked));
    fd.append('model', state.defaultModel);
    setUploadBusy(true);
    try {
      const res = await fetch('/api/jobs', { method: 'POST', body: fd });
      if (!res.ok) {
        let detail = '上传失败';
        try { const d = await res.json(); if (d && d.detail) detail = d.detail; } catch (e) {}
        throw new Error(detail);
      }
      const data = await res.json();
      await openJob(data.id);
      toast('已上传，正在后台解析；解析完成后选择模型开始翻译', 3600);
      loadJobsList();
    } catch (err) {
      toast(err.message || '上传失败');
    } finally {
      setUploadBusy(false);
      els.fileInput.value = '';
    }
  }

  function bindDragAndDrop() {
    const hasFiles = (e) => e.dataTransfer && Array.from(e.dataTransfer.types || []).includes('Files');
    window.addEventListener('dragenter', (e) => {
      if (!hasFiles(e)) return;
      e.preventDefault();
      dragDepth += 1;
      els.dropOverlay.classList.remove('hidden');
    });
    window.addEventListener('dragover', (e) => {
      if (hasFiles(e)) e.preventDefault();
    });
    window.addEventListener('dragleave', (e) => {
      if (!hasFiles(e)) return;
      dragDepth = Math.max(0, dragDepth - 1);
      if (dragDepth === 0) els.dropOverlay.classList.add('hidden');
    });
    window.addEventListener('drop', (e) => {
      if (!hasFiles(e)) return;
      e.preventDefault();
      dragDepth = 0;
      els.dropOverlay.classList.add('hidden');
      const f = e.dataTransfer.files && e.dataTransfer.files[0];
      if (f) uploadFile(f);
    });
  }

  // ----------------------------------------------------------- navigation

  function showEmpty(keepHash) {
    closeEvents();
    disconnectPageObservers();
    state.jobId = null;
    state.meta = null;
    state.jobStatus = null;
    state.canResume = false;
    linkedBlockId = null;
    layoutAsked = null;
    els.readerView.classList.add('hidden');
    els.emptyView.classList.remove('hidden');
    if (!keepHash && location.hash) history.replaceState(null, '', location.pathname);
    loadJobsList();
  }

  async function openJob(id) {
    let snap;
    try {
      const res = await fetch('/api/jobs/' + encodeURIComponent(id));
      if (!res.ok) throw new Error('not found');
      snap = await res.json();
    } catch (err) {
      toast('文档不存在或已被移除');
      showEmpty();
      return;
    }
    closeEvents();
    disconnectPageObservers();
    state.jobId = id;
    state.meta = snap;
    state.jobStatus = snap.status;
    state.canResume = !!snap.can_resume;
    state.lastSeq = snap.seq || 0;
    state.pages = new Map();
    state.blocks = new Map();
    state.pageBlocks = new Map();
    dirtyText.clear();
    state.pickModel = null;
    state.retransModel = null;
    state.startBusy = false;
    state.retransBusy = false;
    state.langBusy = false;
    linkedBlockId = null;
    layoutAsked = null;
    searchHits = [];
    searchIdx = -1;
    rateState = null;
    rateEma = 0;
    if (els.searchInput) { els.searchInput.value = ''; els.searchCount.textContent = ''; }

    els.emptyView.classList.add('hidden');
    els.readerView.classList.remove('hidden');
    els.pages.innerHTML = '';
    setBanner(null);
    els.docTitle.textContent = snap.filename || '—';
    if (location.hash !== '#doc=' + id) history.replaceState(null, '', '#doc=' + id);

    ensurePages(snap.page_count || 0);
    for (const p of snap.pages || []) applyPageMeta(p.no, p);
    for (const b of snap.blocks || []) addBlock(b);
    for (const b of snap.blocks || []) {
      if (b.status === 'done') finishBlock(b.id, b.dst, b.cached, true, b);
      else if (b.status === 'error') failBlock(b.id, b.error || '翻译失败', true, b);
      else if (b.status === 'streaming') { onStart(b.id); onDelta(b.id, b.dst || ''); }
    }
    finalizeSnapshotPages(snap);
    if ((snap.blocks || []).some((b) => !Array.isArray(b.bbox) || b.bbox.length !== 4)) {
      ensureLayout(id);
    }
    renderHeader();
    updateAllPageStatus();
    updateHeader();

    if (snap.status === 'parsing' || snap.status === 'parsed') {
      setBanner(null);
    } else if (snap.status === 'paused') {
      setBanner('已暂停 · 点击「继续」恢复翻译剩余段落', 'notice');
    } else if (snap.status === 'interrupted') {
      setBanner(snap.error || '任务已中断，点击「继续」可复用缓存接着翻。', 'notice');
    } else if (snap.status === 'error') {
      setBanner('翻译失败：' + (snap.error || '未知错误')
        + (snap.can_resume ? '。问题解决后可点击「继续」重试。' : ''), 'error');
    } else if (snap.status === 'queued') {
      setBanner('排队中，等待空闲工作线程…', 'notice');
    }
    renderControls();
    if (!['done', 'error'].includes(snap.status)) {
      connectEvents(id, state.lastSeq);
    }
    els.main.scrollTop = 0;
    loadJobsList();
  }

  // --------------------------------------------------------------- events

  function connectEvents(id, after) {
    closeEvents();
    const es = new EventSource(`/api/jobs/${encodeURIComponent(id)}/events?after=${after || 0}`);
    state.es = es;
    es.onopen = () => {
      if (state.jobId !== id) return;
      if (state.disconnectBanner) {
        state.disconnectBanner = false;
        if (state.jobStatus === 'paused' || state.jobStatus === 'interrupted' || state.jobStatus === 'queued') {
          // keep the status banner, only drop the disconnect warning
        } else {
          setBanner(null);
        }
      }
    };
    es.onmessage = (e) => {
      if (state.jobId !== id) return;
      let ev;
      try { ev = JSON.parse(e.data); } catch (err) { return; }
      handleEvent(ev);
    };
    es.onerror = () => {
      if (state.jobId !== id) return;
      // Re-fetch the authoritative snapshot: token deltas are not replayed.
      es.close();
      state.es = null;
      fetch('/api/meta').then((r) => {
        if (!r.ok) throw new Error('bad');
        return r.json();
      }).then(() => {
        if (state.jobId === id) setTimeout(() => { if (state.jobId === id) openJob(id); }, 500);
      }).catch(() => {
        if (state.jobId !== id) return;
        state.disconnectBanner = true;
        setBanner('服务连接已断开，正在尝试恢复…', 'error');
        setTimeout(() => { if (state.jobId === id && !state.es) connectEvents(id, state.lastSeq); }, 3000);
      });
    };
  }

  function closeEvents() {
    if (state.es) {
      state.es.close();
      state.es = null;
    }
  }

  function handleEvent(ev) {
    if (ev.type === 'resync') { closeEvents(); openJob(state.jobId); return; }
    if (typeof ev.seq === 'number') {
      if (ev.seq <= state.lastSeq) return;
      state.lastSeq = ev.seq;
    }
    switch (ev.type) {
      case 'job': {
        state.meta = state.meta || {};
        if (ev.page_count) state.meta.page_count = ev.page_count;
        if (ev.filename) state.meta.filename = ev.filename;
        if (ev.target_lang) state.meta.target_lang = ev.target_lang;
        if (ev.model) state.meta.model = ev.model;
        if (typeof ev.blocks_total === 'number') state.meta.blocks_total = ev.blocks_total;
        if (ev.status) state.jobStatus = ev.status;
        else state.jobStatus = 'processing';
        if (state.jobStatus === 'parsing' || state.jobStatus === 'parsed') {
          rateState = null;
          rateEma = 0;
        }
        if (typeof ev.can_resume === 'boolean') state.canResume = ev.can_resume;
        state.disconnectBanner = false;
        if (state.jobStatus === 'paused') {
          resetStreamingBlocks();
          setBanner('已暂停 · 点击「继续」恢复翻译剩余段落', 'notice');
        } else if (state.jobStatus === 'queued') {
          setBanner('排队中，等待空闲工作线程…', 'notice');
        } else if (state.jobStatus === 'parsing' || state.jobStatus === 'parsed') {
          setBanner(null);
        } else {
          setBanner(null);
        }
        ensurePages(ev.page_count || 0);
        renderHeader();
        updateHeader();
        renderControls();
        loadJobsList();
        break;
      }
      case 'resync': {
        closeEvents();
        openJob(state.jobId);
        break;
      }
      case 'job_reset': {
        resetAllBlocks();
        updateHeader();
        loadJobsList();
        break;
      }
      case 'page': onPage(ev); break;
      case 'start': onStart(ev.id); break;
      case 'delta': onDelta(ev.id, ev.d); break;
      case 'cell': onCell(ev); break;
      case 'done': finishBlock(ev.id, ev.text, ev.cached, false, ev); break;
      case 'fail': failBlock(ev.id, ev.error || '', false, ev); break;
      case 'page_error': onPageError(ev.no, ev.error || ''); break;
      case 'job_done': {
        state.jobStatus = 'done';
        rateState = null;
        rateEma = 0;
        if (state.meta) state.meta.stats = ev.stats || state.meta.stats;
        if (typeof ev.can_resume === 'boolean') state.canResume = ev.can_resume;
        closeEvents();
        renderHeader();
        updateHeader();
        renderControls();
        setBanner(null);
        loadJobsList();
        break;
      }
      case 'job_error': {
        state.jobStatus = 'error';
        if (state.meta) state.meta.error = ev.error;
        if (typeof ev.can_resume === 'boolean') state.canResume = ev.can_resume;
        closeEvents();
        setBanner('任务失败：' + (ev.error || '未知错误')
          + '。请确认本地翻译服务可用（日志见 data/llama-server.log），修复后'
          + (state.canResume ? '点击「继续」重试。' : '重新上传。'), 'error');
        renderHeader();
        updateHeader();
        renderControls();
        loadJobsList();
        break;
      }
      case 'job_deleted': {
        if (state.jobId === ev.id) {
          toast('文档已删除');
          showEmpty();
        } else {
          loadJobsList();
        }
        break;
      }
      default: break;
    }
  }

  // ------------------------------------------------------- reader tools

  function readFontSize() {
    const v = parseFloat(localStorage.getItem('yi_font'));
    return Number.isFinite(v) ? Math.min(22, Math.max(13, v)) : 15.5;
  }

  function applyFont(size) {
    const s = Math.min(22, Math.max(13, Number(size) || 15.5));
    document.documentElement.style.setProperty('--trans-size', s + 'px');
    // Overlay layout scales with the original page; A+/A- multiplies that base size.
    document.documentElement.style.setProperty('--trans-scale', (s / 15.5).toFixed(3));
    try { localStorage.setItem('yi_font', String(s)); } catch (e) { /* ignore */ }
    refitAllBlocks();
  }

  function toggleArchiveMenu(force) {
    const show = force === undefined ? els.archiveMenu.classList.contains('hidden') : !!force;
    els.archiveMenu.classList.toggle('hidden', !show);
    els.archiveMenuBtn.setAttribute('aria-expanded', show ? 'true' : 'false');
  }

  async function copyText(text, label) {
    text = text || '';
    if (!text) { toast('没有可复制的内容'); return; }
    try {
      if (!navigator.clipboard || !navigator.clipboard.writeText) throw new Error('no clipboard');
      await navigator.clipboard.writeText(text);
    } catch (err) {
      try {
        const ta = document.createElement('textarea');
        ta.value = text;
        ta.style.position = 'fixed';
        ta.style.opacity = '0';
        document.body.appendChild(ta);
        ta.select();
        document.execCommand('copy');
        ta.remove();
      } catch (e2) { toast('复制失败，请手动选择文本'); return; }
    }
    toast(`已复制${label || ''}（${text.length} 字）`);
  }

  function bidNum(id) {
    const m = /b(\d+)$/.exec(id || '');
    return m ? Number(m[1]) : 1e6;
  }

  function orderedBlocks() {
    return Array.from(state.blocks.values()).sort((a, b) => {
      if (a.page !== b.page) return a.page - b.page;
      return bidNum(a.id) - bidNum(b.id);
    });
  }

  function moveLinked(dir) {
    const list = orderedBlocks();
    if (!list.length) return;
    let idx = linkedBlockId ? list.findIndex((r) => r.id === linkedBlockId) : -1;
    if (idx < 0) idx = dir > 0 ? -1 : list.length;
    idx = (idx + dir + list.length) % list.length;
    const rec = list[idx];
    if (!rec) return;
    if (state.origMode === 'collapsed') {
      closeAllPeeks();
      linkToSource(rec);
    } else {
      closeAllPeeks(rec.id);
      rec.el.classList.add('open');
      linkToSource(rec);
    }
    rec.el.scrollIntoView({ behavior: 'smooth', block: 'center' });
  }

  function runSearch(reset) {
    const q = (els.searchInput.value || '').trim().toLowerCase();
    for (const el of document.querySelectorAll('.t-block.search-hit, .t-block.search-cur')) {
      el.classList.remove('search-hit', 'search-cur');
    }
    searchHits = [];
    if (q) {
      for (const rec of orderedBlocks()) {
        const raw = rec.status === 'done' ? rec.text : ((rec.el.querySelector('.t-text') || {}).textContent || '');
        if (raw && raw.toLowerCase().includes(q)) {
          rec.el.classList.add('search-hit');
          searchHits.push(rec.id);
        }
      }
    }
    if (!q) { els.searchCount.textContent = ''; searchIdx = -1; return; }
    els.searchCount.textContent = searchHits.length ? `${searchHits.length} 段` : '无匹配';
    if (reset) {
      searchIdx = -1;
      if (searchHits.length) jumpSearch(1);
    }
  }

  function jumpSearch(dir) {
    if (!searchHits.length) return;
    searchIdx = (searchIdx + dir + searchHits.length) % searchHits.length;
    const rec = state.blocks.get(searchHits[searchIdx]);
    if (!rec) return;
    for (const el of document.querySelectorAll('.t-block.search-cur')) el.classList.remove('search-cur');
    rec.el.classList.add('search-cur');
    els.searchCount.textContent = `${searchIdx + 1}/${searchHits.length}`;
    rec.el.scrollIntoView({ behavior: 'smooth', block: 'center' });
  }

  // ------------------------------------------------------- column splitter

  function readSplitRatio() {
    const v = parseFloat(localStorage.getItem('yi_split'));
    return Number.isFinite(v) ? Math.min(0.78, Math.max(0.22, v)) : 0.46;
  }

  function applySplit(ratio) {
    const r = Math.min(0.78, Math.max(0.22, Number(ratio) || 0.46));
    const root = document.documentElement;
    root.style.setProperty('--left-fr', (r * 2).toFixed(3) + 'fr');
    root.style.setProperty('--right-fr', ((1 - r) * 2).toFixed(3) + 'fr');
    try { localStorage.setItem('yi_split', r.toFixed(4)); } catch (e) { /* ignore */ }
  }

  function bindSplitter() {
    els.pages.addEventListener('pointerdown', (e) => {
      const handle = e.target && e.target.closest ? e.target.closest('.page-resizer') : null;
      if (!handle || (typeof e.button === 'number' && e.button > 0)) return;
      const page = handle.closest('.page');
      if (!page) return;
      e.preventDefault();
      const hRect = handle.getBoundingClientRect();
      const grabDx = (e.clientX - hRect.left) - hRect.width / 2;
      handle.classList.add('dragging');
      document.body.classList.add('resizing');
      const move = (ev) => {
        const rect = page.getBoundingClientRect();
        const cs = getComputedStyle(page);
        const padL = parseFloat(cs.paddingLeft) || 0;
        const padR = parseFloat(cs.paddingRight) || 0;
        const sw = handle.getBoundingClientRect().width || 32;
        const avail = rect.width - padL - padR - sw;
        if (avail < 120) return;
        const left = ev.clientX - grabDx - rect.left - padL - sw / 2;
        applySplit(left / avail);
      };
      const stop = () => {
        window.removeEventListener('pointermove', move);
        window.removeEventListener('pointerup', stop);
        window.removeEventListener('pointercancel', stop);
        handle.classList.remove('dragging');
        document.body.classList.remove('resizing');
      };
      window.addEventListener('pointermove', move);
      window.addEventListener('pointerup', stop);
      window.addEventListener('pointercancel', stop);
    });
    els.pages.addEventListener('dblclick', (e) => {
      const handle = e.target && e.target.closest ? e.target.closest('.page-resizer') : null;
      if (!handle) return;
      applySplit(0.46);
      toast('左右宽度已恢复默认，可拖动中间分隔条调整');
    });
  }

  // ------------------------------------------------------- source <-> translation mapping

  function ensureZone(pg, rec) {
    if (!pg || !pg.overlay || !Array.isArray(rec.bbox) || rec.bbox.length !== 4) return;
    const num = (v) => { const n = Number(v); return Number.isFinite(n) ? Math.min(1, Math.max(0, n)) : 0; };
    let x0 = num(rec.bbox[0]);
    let y0 = num(rec.bbox[1]);
    let x1 = Math.max(x0 + 0.004, num(rec.bbox[2]));
    let y1 = Math.max(y0 + 0.004, num(rec.bbox[3]));
    // small headings / formulas: expand to a comfortable click target
    const MIN_W = 0.028, MIN_H = 0.014;
    if (x1 - x0 < MIN_W) {
      const c = (x0 + x1) / 2;
      x0 = Math.max(0, c - MIN_W / 2);
      x1 = Math.min(1, x0 + MIN_W);
      x0 = Math.max(0, x1 - MIN_W);
    }
    if (y1 - y0 < MIN_H) {
      const c = (y0 + y1) / 2;
      y0 = Math.max(0, c - MIN_H / 2);
      y1 = Math.min(1, y0 + MIN_H);
      y0 = Math.max(0, y1 - MIN_H);
    }
    let zone = pg.zones.get(rec.id);
    if (!zone) {
      zone = document.createElement('div');
      zone.className = 'src-zone';
      zone.dataset.id = rec.id;
      zone.title = '点击定位对应译文';
      zone.addEventListener('click', (e) => {
        e.stopPropagation();
        const sel = window.getSelection ? window.getSelection().toString() : '';
        if (sel) return;
        focusBlockFromLeft(rec.id);
      });
      pg.overlay.appendChild(zone);
      pg.zones.set(rec.id, zone);
    }
    zone.style.left = (x0 * 100).toFixed(3) + '%';
    zone.style.top = (y0 * 100).toFixed(3) + '%';
    zone.style.width = ((x1 - x0) * 100).toFixed(3) + '%';
    zone.style.height = ((y1 - y0) * 100).toFixed(3) + '%';
    if (linkedBlockId === rec.id) zone.classList.add('linked');
  }

  function closeAllPeeks(exceptId) {
    let closedLinked = false;
    for (const el of document.querySelectorAll('.t-block.open')) {
      const id = el.dataset.id;
      if (exceptId && id === exceptId) continue;
      el.classList.remove('open');
      if (id === linkedBlockId) closedLinked = true;
    }
    if (closedLinked) setLinked(null);
  }

  function setLinked(id) {
    if (linkedBlockId) {
      const old = state.blocks.get(linkedBlockId);
      if (old) {
        old.el.classList.remove('linked');
        const oldPg = state.pages.get(old.page);
        const oldZone = oldPg && oldPg.zones ? oldPg.zones.get(linkedBlockId) : null;
        if (oldZone) oldZone.classList.remove('linked');
      }
    }
    linkedBlockId = null;
    if (!id) return;
    const rec = state.blocks.get(id);
    if (!rec) return;
    linkedBlockId = id;
    rec.el.classList.add('linked');
    const pg = state.pages.get(rec.page);
    const zone = pg && pg.zones ? pg.zones.get(id) : null;
    if (zone) zone.classList.add('linked');
  }

  function focusBlockFromLeft(id) {
    const rec = state.blocks.get(id);
    if (!rec) return;
    closeAllPeeks();
    setLinked(id);
    rec.el.scrollIntoView({ behavior: 'smooth', block: 'center' });
  }

  function linkToSource(rec) {
    setLinked(rec.id);
    const pg = state.pages.get(rec.page);
    const zone = pg && pg.zones ? pg.zones.get(rec.id) : null;
    if (!zone) return;
    const r = zone.getBoundingClientRect();
    const vh = window.innerHeight || 800;
    const vw = window.innerWidth || 1200;
    if (r.bottom < 70 || r.top > vh - 20 || r.right < 0 || r.left > vw) {
      zone.scrollIntoView({ behavior: 'smooth', block: 'center' });
    }
  }

  async function ensureLayout(id) {
    if (layoutAsked === id) return;
    layoutAsked = id;
    try {
      const r = await fetch(`/api/jobs/${encodeURIComponent(id)}/layout`, { method: 'POST' });
      if (!r.ok) return;
      const data = await r.json();
      if (state.jobId !== id) return;
      const map = data.blocks || {};
      const touched = new Set();
      for (const [bid, bbox] of Object.entries(map)) {
        const rec = state.blocks.get(bid);
        if (!rec || !Array.isArray(bbox) || bbox.length !== 4) continue;
        rec.bbox = bbox;
        applyBboxVars(rec);
        const pg = state.pages.get(rec.page);
        if (pg) { ensureZone(pg, rec); touched.add(pg.no); }
      }
      for (const no of touched) {
        const pg = state.pages.get(no);
        if (pg) refreshPageMode(pg);
      }
    } catch (err) { /* mapping is optional */ }
  }

  // --------------------------------------------------------------- pages

  function ensurePages(count) {
    for (let n = 1; n <= count; n++) ensurePage(n);
  }

  function ensurePage(no) {
    if (state.pages.has(no)) return state.pages.get(no);
    const sec = document.createElement('section');
    sec.className = 'page';
    sec.dataset.page = String(no);
    sec.innerHTML = `
      <div class="col col-orig">
        <div class="page-label">
          <span>原文 · 第 ${no} 页</span>
          <span class="label-right">${no === 1 ? '<span class="map-hint">点原文段落 ↔ 联动译文 · J/K 逐段</span>' : ''}<span class="tag ocr hidden">OCR</span></span>
        </div>
        <div class="page-img-wrap">
          <div class="sk-img"></div>
          <div class="page-canvas">
            <img class="page-img" alt="第 ${no} 页原文" loading="lazy" decoding="async" draggable="false">
            <div class="src-overlay"></div>
          </div>
        </div>
      </div>
      <div class="page-resizer" role="separator" aria-orientation="vertical" title="拖动调整原文/译文宽度，双击恢复默认"><span class="grip"></span></div>
      <div class="col col-trans">
        <div class="page-label"><span>译文</span><span class="p-status">等待解析</span></div>
        <div class="blocks"></div>
      </div>`;
    const next = Array.from(els.pages.children).find((c) => Number(c.dataset.page) > no);
    els.pages.insertBefore(sec, next || null);
    const pg = {
      no,
      sec,
      loaded: false,
      placeholder: true,
      width: 0,
      height: 0,
      pageH: 0,
      imgWrap: sec.querySelector('.page-img-wrap'),
      img: sec.querySelector('.page-img'),
      skImg: sec.querySelector('.sk-img'),
      overlay: sec.querySelector('.src-overlay'),
      zones: new Map(),
      figures: [],
      figEls: [],
      ocrTag: sec.querySelector('.tag.ocr'),
      blocksEl: sec.querySelector('.blocks'),
      statusEl: sec.querySelector('.p-status'),
      ro: null,
    };
    for (let i = 0; i < 3; i++) {
      const sk = document.createElement('div');
      sk.className = 'sk-line' + (i === 2 ? ' short' : '');
      pg.blocksEl.appendChild(sk);
    }
    if (window.ResizeObserver) {
      pg.ro = new ResizeObserver(() => scheduleHeightSync(pg));
      pg.ro.observe(pg.blocksEl);
    }
    state.pages.set(no, pg);
    return pg;
  }

  function disconnectPageObservers() {
    for (const pg of state.pages.values()) {
      if (pg && pg.ro) { try { pg.ro.disconnect(); } catch (e) { /* ignore */ } pg.ro = null; }
    }
    if (fitIo) { try { fitIo.disconnect(); } catch (e) { /* ignore */ } fitIo = null; }
    fitQueue.clear();
    if (fitRaf) { cancelAnimationFrame(fitRaf); fitRaf = 0; }
    heightQueue.clear();
    if (heightRaf) { cancelAnimationFrame(heightRaf); heightRaf = 0; }
  }

  function clearPlaceholder(pg) {
    if (!pg.placeholder) return;
    pg.placeholder = false;
    for (const sk of pg.blocksEl.querySelectorAll(':scope > .sk-line')) sk.remove();
  }

  function renderFigures(pg) {
    if (!pg || !pg.blocksEl) return;
    for (const el of pg.figEls || []) el.remove();
    pg.figEls = [];
    const figs = Array.isArray(pg.figures) ? pg.figures : [];
    if (!figs.length || !state.jobId) return;
    const src = `/api/jobs/${encodeURIComponent(state.jobId)}/pages/${pg.no}`;
    for (const bb of figs) {
      if (!Array.isArray(bb) || bb.length !== 4) continue;
      const x0 = Number(bb[0]), y0 = Number(bb[1]), x1 = Number(bb[2]), y1 = Number(bb[3]);
      const fw = x1 - x0, fh = y1 - y0;
      if (!(fw > 0.004) || !(fh > 0.004) || fw > 0.98 || fh > 0.98) continue;
      const el = document.createElement('div');
      el.className = 'fig-block';
      el.title = '原图 · 不翻译';
      el.style.left = (x0 * 100).toFixed(3) + '%';
      el.style.top = (y0 * 100).toFixed(3) + '%';
      el.style.width = (fw * 100).toFixed(3) + '%';
      el.style.height = (fh * 100).toFixed(3) + '%';
      el.style.setProperty('--fig-img-w', (100 / fw).toFixed(3) + '%');
      el.style.setProperty('--fig-img-left', (-x0 / fw * 100).toFixed(3) + '%');
      el.style.setProperty('--fig-img-top', (-y0 / fh * 100).toFixed(3) + '%');
      const crop = document.createElement('div');
      crop.className = 'fig-crop';
      const img = document.createElement('img');
      img.className = 'fig-img';
      img.alt = '';
      img.loading = 'lazy';
      img.decoding = 'async';
      img.draggable = false;
      img.src = src;
      crop.appendChild(img);
      el.appendChild(crop);
      pg.blocksEl.insertBefore(el, pg.blocksEl.firstChild);
      pg.figEls.push(el);
    }
    refreshPageMode(pg);
  }

  function applyPageMeta(no, p) {
    const pg = ensurePage(no);
    pg.loaded = true;
    if (p.width && p.height) { pg.width = Number(p.width) || 0; pg.height = Number(p.height) || 0; }
    pg.figures = Array.isArray(p.figures) ? p.figures : [];
    pg.ocrTag.classList.toggle('hidden', !p.ocr);
    renderFigures(pg);
    refreshPageMode(pg);
    if (!p.img) return;
    if (pg.img.dataset.src !== p.img) {
      pg.img.dataset.src = p.img;
      loadPageImage(pg, p.img, 0);
    }
  }

  // Keep the <img> in normal flow (opacity only) so lazy loading/onload never deadlocks;
  // the skeleton sits behind it and covers the page-shaped box until the image is ready.
  function loadPageImage(pg, url, attempt) {
    pg.skImg.classList.remove('hidden', 'sk-failed');
    pg.img.classList.remove('ready');
    pg.img.onload = () => {
      pg.skImg.classList.add('hidden');
      pg.img.classList.add('ready');
    };
    pg.img.onerror = () => {
      if (pg.img.dataset.src !== url) return;
      if (attempt < 2) {
        setTimeout(() => {
          if (pg.img.dataset.src === url) loadPageImage(pg, url, attempt + 1);
        }, 900 * (attempt + 1));
      } else {
        pg.skImg.classList.remove('hidden');
        pg.skImg.classList.add('sk-failed');
      }
    };
    pg.img.src = attempt === 0 ? url : `${url}?retry=${attempt}&t=${Date.now()}`;
    if (pg.img.complete && pg.img.naturalWidth > 0) {
      pg.skImg.classList.add('hidden');
      pg.img.classList.add('ready');
    }
  }

  function onPage(ev) {
    const p = ev.page || {};
    const no = p.no;
    if (!no) return;
    const pg = ensurePage(no);
    clearPlaceholder(pg);
    applyPageMeta(no, p);
    const briefs = ev.blocks || [];
    for (const b of briefs) {
      // SSE 块摘要历史上可能不带 page 字段，若缺失用当前页号补齐，避免落入 page=undefined 的幽灵页
      if (b && b.page == null) b.page = no;
      addBlock(b);
    }
    if (!briefs.length) {
      const hasFigs = Array.isArray(pg.figures) && pg.figures.length > 0;
      if (!hasFigs) {
        const div = document.createElement('div');
        div.className = 'page-empty';
        div.textContent = '本页没有可翻译的文本内容';
        pg.blocksEl.appendChild(div);
        pg.statusEl.textContent = '无文本';
        pg.statusEl.className = 'p-status';
      } else {
        pg.statusEl.textContent = '原图';
        pg.statusEl.className = 'p-status';
      }
    } else {
      updatePageStatus(no);
    }
    updateHeader();
  }

  function finalizeSnapshotPages(snap) {
    for (const p of snap.pages || []) {
      const pg = state.pages.get(p.no);
      if (!pg || !pg.placeholder) continue;
      clearPlaceholder(pg);
      const hasBlocks = Array.from(state.blocks.values()).some((r) => r.page === p.no);
      if (!hasBlocks) {
        const hasFigs = Array.isArray(pg.figures) && pg.figures.length > 0;
        if (!hasFigs) {
          const div = document.createElement('div');
          div.className = 'page-empty';
          div.textContent = '本页没有可翻译的文本内容';
          pg.blocksEl.appendChild(div);
          pg.statusEl.textContent = '无文本';
        } else {
          pg.statusEl.textContent = '原图';
          pg.statusEl.className = 'p-status';
        }
      }
    }
  }

  function onPageError(no, error) {
    const pg = ensurePage(no);
    clearPlaceholder(pg);
    pg.skImg.classList.remove('hidden');
    pg.skImg.classList.add('sk-failed');
    pg.statusEl.textContent = '解析失败';
    pg.statusEl.className = 'p-status err';
    const div = document.createElement('div');
    div.className = 'page-empty err';
    div.textContent = '本页解析失败：' + error;
    pg.blocksEl.appendChild(div);
    updateHeader();
  }

  function updatePageStatus(no) {
    const pg = state.pages.get(no);
    if (!pg || pg.placeholder) return;
    const recs = pageRecs(no);
    if (!recs.length) return;
    const done = recs.filter((r) => r.status === 'done').length;
    const failed = recs.filter((r) => r.status === 'error').length;
    if (recs.every((r) => r.status === 'pending')) {
      pg.statusEl.textContent = '待翻译';
      pg.statusEl.className = 'p-status';
      return;
    }
    if (done + failed === recs.length) {
      pg.statusEl.textContent = failed ? `完成 · ${failed} 段失败` : '已译';
      pg.statusEl.className = 'p-status ' + (failed ? 'err' : 'done');
    } else {
      pg.statusEl.textContent = `翻译中 ${done}/${recs.length}`;
      pg.statusEl.className = 'p-status active';
    }
  }

  function updateAllPageStatus() {
    for (const no of state.pages.keys()) updatePageStatus(no);
  }

  // -------------------------------------------------------------- layout / tables

  function applyBboxVars(rec) {
    if (!rec || !rec.el) return;
    const bb = rec.bbox;
    if (Array.isArray(bb) && bb.length === 4) {
      rec.el.style.setProperty('--bx', (bb[0] * 100).toFixed(3) + '%');
      rec.el.style.setProperty('--by', (bb[1] * 100).toFixed(3) + '%');
      rec.el.style.setProperty('--bw', ((bb[2] - bb[0]) * 100).toFixed(3) + '%');
      rec.el.style.setProperty('--bh', Math.max(0.002, bb[3] - bb[1]).toFixed(5));
    }
    if (rec.size) rec.el.style.setProperty('--fs-ratio', String(rec.size));
    else rec.el.style.removeProperty('--fs-ratio');
  }

  function applyTableRatio(pg, rec) {
    if (!rec || !rec.isTable || !rec.el || !Array.isArray(rec.bbox)) return;
    const bw = rec.bbox[2] - rec.bbox[0];
    const bh = rec.bbox[3] - rec.bbox[1];
    if (bw > 0 && bh > 0 && pg && pg.width && pg.height) {
      rec.el.style.setProperty('--tbl-ratio', ((bw * pg.width) / (bh * pg.height)).toFixed(4));
    }
  }

  function scheduleHeightSync(pg) {
    if (!pg || !pg.blocksEl) return;
    heightQueue.add(pg);
    if (!heightRaf) heightRaf = requestAnimationFrame(flushHeightSync);
  }

  function flushHeightSync() {
    heightRaf = 0;
    const pgs = [...heightQueue];
    heightQueue.clear();
    const reads = [];
    for (const pg of pgs) {
      if (!pg || !pg.blocksEl || !state.pages.has(pg.no)) continue;
      const overlay = state.layoutMode !== 'flow' && pg.blocksEl.classList.contains('overlay');
      if (!overlay) {
        pg.pageH = 0;
        pg.blocksEl.style.removeProperty('--page-h');
        continue;
      }
      reads.push(pg);
    }
    // Read all page heights first (one layout), then write --page-h for each page.
    const vals = reads.map((pg) => [pg, pg.blocksEl.clientHeight]);
    for (const [pg, h] of vals) {
      if (!(h > 0) || pg.pageH === h) continue;
      pg.pageH = h;
      pg.blocksEl.style.setProperty('--page-h', h + 'px');
      for (const r of state.blocks.values()) {
        if (r.page === pg.no && r.inView) scheduleFit(r);
      }
    }
  }

  function pageRecs(no) {
    return Array.from(state.pageBlocks.get(no) || []);
  }

  function refreshPageMode(pg) {
    if (!pg || !pg.blocksEl) return;
    const recs = pageRecs(pg.no);
    const recsOk = recs.every((r) => Array.isArray(r.bbox) && r.bbox.length === 4);
    const hasFigs = Array.isArray(pg.figures) && pg.figures.length > 0;
    const canOverlay = !!(pg.width && pg.height) && recsOk && (recs.length > 0 || hasFigs);
    pg.blocksEl.classList.toggle('overlay', canOverlay);
    if (canOverlay && state.layoutMode !== 'flow') {
      pg.blocksEl.style.aspectRatio = `${pg.width} / ${pg.height}`;
    } else {
      pg.blocksEl.style.aspectRatio = '';
    }
    for (const r of recs) applyTableRatio(pg, r);
    scheduleHeightSync(pg);
  }

  function applyLayoutMode() {
    if (els.pages) els.pages.classList.toggle('flow-mode', state.layoutMode === 'flow');
    if (els.layoutToggleBtn) {
      const flow = state.layoutMode === 'flow';
      els.layoutToggleBtn.textContent = flow ? '排版：流式' : '排版：对齐';
      els.layoutToggleBtn.title = flow
        ? '当前按段落顺序排列；点击切换为对齐原文排版（按原文位置与表格结构）'
        : '当前译文按原文位置与表格结构排布；点击切换为流式阅读';
      els.layoutToggleBtn.setAttribute('aria-pressed', flow ? 'false' : 'true');
    }
    for (const pg of state.pages.values()) refreshPageMode(pg);
    refitAllBlocks();
  }

  function setSidebarCollapsed(collapsed) {
    const body = document.body;
    if (body.classList.contains('sidebar-collapsed') === collapsed) return;
    body.classList.toggle('sidebar-collapsed', collapsed);
    try { localStorage.setItem('yi_sidebar', collapsed ? 'collapsed' : 'expanded'); } catch (e) { /* ignore */ }
    if (els.sidebarCollapseBtn) els.sidebarCollapseBtn.setAttribute('aria-expanded', collapsed ? 'false' : 'true');
    if (els.sidebarReopenBtn) els.sidebarReopenBtn.setAttribute('aria-expanded', collapsed ? 'true' : 'false');
    // Main column width changes: let observers re-measure page/overlay heights and refit visible blocks.
    requestAnimationFrame(() => requestAnimationFrame(() => {
      for (const pg of state.pages.values()) scheduleHeightSync(pg);
      refitAllBlocks();
    }));
    if (collapsed) toast('侧栏已收起；点击左上角 » 可随时展开', 2600);
  }

  function origBlockTitle() {
    return state.origMode === 'collapsed'
      ? '点击定位左侧对应原文（原文框已收起，可在工具栏切换为展开）'
      : '点击展开 / 收起这段的原文框';
  }

  function applyOrigMode() {
    const collapsed = state.origMode === 'collapsed';
    if (els.pages) els.pages.classList.toggle('orig-collapsed', collapsed);
    if (els.origToggleBtn) {
      els.origToggleBtn.textContent = collapsed ? '原文：收起' : '原文：展开';
      els.origToggleBtn.title = collapsed
        ? '原文框已收起：点击段落只联动左侧原文；点击切换为展开（点击段落弹出原文框）'
        : '原文框展开模式：点击译文段落弹出对应原文框（最多一个）；点击切换为收起';
      els.origToggleBtn.setAttribute('aria-pressed', collapsed ? 'false' : 'true');
    }
    if (collapsed) closeAllPeeks();
    for (const rec of state.blocks.values()) {
      if (rec.el) rec.el.title = origBlockTitle();
    }
  }

  function scheduleFit(rec) {
    if (!rec || !rec.el) return;
    fitQueue.add(rec);
    if (!fitRaf) fitRaf = requestAnimationFrame(flushFits);
  }

  function observeFitRec(rec) {
    if (!rec || !rec.el) return;
    if (!('IntersectionObserver' in window)) {
      rec.inView = true;
      scheduleFit(rec);
      return;
    }
    if (!fitIo) {
      fitIo = new IntersectionObserver((entries) => {
        for (const ent of entries) {
          const r = state.blocks.get(ent.target.dataset.id);
          if (!r) continue;
          r.inView = ent.isIntersecting;
          if (ent.isIntersecting) scheduleFit(r);
        }
      }, { root: null, rootMargin: '700px 0px' });
    }
    fitIo.observe(rec.el);
  }

  function flushFits() {
    fitRaf = 0;
    const recs = [...fitQueue];
    fitQueue.clear();
    if (!recs.length) return;
    const items = [];
    // Phase 1: reset fit overrides (style writes only, no layout reads yet).
    for (const rec of recs) {
      if (!rec || state.blocks.get(rec.id) !== rec || !rec.el) continue;
      const pg = state.pages.get(rec.page);
      const overlay = pg && pg.blocksEl.classList.contains('overlay') && state.layoutMode !== 'flow';
      if (!overlay) {
        if (rec.isTable) {
          for (const cellEl of (rec.cellEls ? rec.cellEls.values() : [])) cellEl.style.removeProperty('--cell-fit');
        } else {
          rec.el.style.removeProperty('--blk-fit');
        }
        continue;
      }
      if (rec.status !== 'done' && rec.status !== 'error') continue;
      if (rec.isTable) {
        if (!rec.cellEls || !rec.cellEls.size) continue;
        for (const cellEl of rec.cellEls.values()) cellEl.style.removeProperty('--cell-fit');
        items.push(rec);
      } else {
        if (!Array.isArray(rec.bbox) || rec.bbox.length !== 4) continue;
        rec.el.style.removeProperty('--blk-fit');
        items.push(rec);
      }
    }
    if (!items.length) return;
    // Phase 2: measure all queued blocks/cells (one layout, reads only).
    const pageHeights = new Map();
    const plans = [];
    for (const rec of items) {
      const pg = state.pages.get(rec.page);
      if (!pg) continue;
      if (rec.isTable) {
        const cells = [];
        for (const cellEl of rec.cellEls.values()) {
          const txtEl = cellEl.querySelector('.c-cell-text');
          if (!txtEl) continue;
          cells.push({ cellEl, avail: cellEl.clientHeight, h: txtEl.getBoundingClientRect().height });
        }
        plans.push({ rec, cells });
      } else {
        let pageH = pageHeights.get(pg.no);
        if (pageH === undefined) {
          pageH = pg.blocksEl.clientHeight;
          pageHeights.set(pg.no, pageH);
        }
        if (!(pageH > 0)) continue;
        const maxH = Math.max(6, (rec.bbox[3] - rec.bbox[1]) * pageH);
        const curH = rec.textEl ? rec.textEl.getBoundingClientRect().height : 0;
        plans.push({ rec, maxH, curH });
      }
    }
    // Phase 3: write shrink factors (single pass; no more measurements).
    for (const plan of plans) {
      const rec = plan.rec;
      if (rec.isTable) {
        for (const m of plan.cells) {
          if (!(m.avail > 4) || !(m.h > m.avail - 1.5)) continue;
          let f = Math.floor(((m.avail - 1.5) / m.h) * 50) / 50;
          f = Math.max(0.46, Math.min(1, f));
          if (f < 0.995) m.cellEl.style.setProperty('--cell-fit', f.toFixed(2));
        }
      } else {
        if (!(plan.curH > plan.maxH * 1.10 + 2)) continue;
        let f = Math.floor(((plan.maxH * 1.08 + 2) / plan.curH) * 50) / 50;
        f = Math.max(0.62, Math.min(1, f));
        if (f < 0.995) rec.el.style.setProperty('--blk-fit', f.toFixed(2));
      }
    }
  }

  function refitAllBlocks() {
    for (const rec of state.blocks.values()) {
      if (!rec || !rec.el || !rec.inView) continue;
      scheduleFit(rec);
    }
  }

  // -------------------------------------------------------------- table DOM

  function tableCellKey(r, c) { return `${r}:${c}`; }

  function cellDisplayText(rec, cell) {
    if (cell.dst) return cell.dst;
    if (!cell.translate) return cell.src || '';
    if (cell.kept) return cell.src || '';
    return '';
  }

  function paintTableCell(rec, cell) {
    const cellEl = rec.cellEls.get(tableCellKey(cell.r, cell.c));
    if (!cellEl) return;
    const txtEl = cellEl.querySelector('.c-cell-text');
    if (!txtEl) return;
    const text = cellDisplayText(rec, cell);
    cellEl.classList.toggle('kept', !cell.translate || !!cell.kept);
    cellEl.classList.toggle('error', cell.status === 'error' || rec.status === 'error');
    cellEl.classList.toggle('streaming', cell.status === 'streaming' || (rec.status === 'streaming' && cell.translate));
    if (text) {
      txtEl.textContent = text;
    } else {
      txtEl.innerHTML = '<span class="t-wait">···</span>';
    }
    const tip = [];
    if (cell.dst) tip.push(`译文：${cell.dst}`);
    if (cell.src) tip.push(`原文：${cell.src}`);
    cellEl.title = tip.join('\n');
  }

  function buildTableDom(rec) {
    const table = rec.table || {};
    const cells = Array.isArray(table.cells) ? table.cells : [];
    rec.cellEls = new Map();
    rec.textEl.innerHTML = '';
    const wrap = document.createElement('div');
    wrap.className = 't-table';
    wrap.setAttribute('role', 'table');
    const sorted = cells.slice().sort((a, b) => (a.r - b.r) || (a.c - b.c));
    for (const cell of sorted) {
      const cellEl = document.createElement('div');
      cellEl.className = 't-cell';
      cellEl.setAttribute('role', 'cell');
      cellEl.dataset.r = String(cell.r);
      cellEl.dataset.c = String(cell.c);
      if (cell.head) cellEl.classList.add('head');
      if (!cell.translate) cellEl.classList.add('kept');
      if (Array.isArray(cell.bbox) && cell.bbox.length === 4) {
        const rel = cell.bbox;
        cellEl.style.left = (rel[0] * 100).toFixed(3) + '%';
        cellEl.style.top = (rel[1] * 100).toFixed(3) + '%';
        cellEl.style.width = ((rel[2] - rel[0]) * 100).toFixed(3) + '%';
        cellEl.style.height = ((rel[3] - rel[1]) * 100).toFixed(3) + '%';
      }
      const txtEl = document.createElement('div');
      txtEl.className = 'c-cell-text';
      cellEl.appendChild(txtEl);
      wrap.appendChild(cellEl);
      rec.cellEls.set(tableCellKey(cell.r, cell.c), cellEl);
    }
    rec.textEl.appendChild(wrap);
    rec.tableWrap = wrap;
    for (const cell of cells) paintTableCell(rec, cell);
  }

  function refreshTableFromData(rec) {
    if (!rec.isTable) return;
    if (!rec.table || !Array.isArray(rec.table.cells)) {
      rec.table = { cells: [] };
    }
    // Rebuild if the DOM is missing or cell set changed (e.g. snapshot after reconnect).
    if (!rec.cellEls || rec.cellEls.size !== (rec.table.cells || []).length) {
      buildTableDom(rec);
      return;
    }
    for (const cell of rec.table.cells) paintTableCell(rec, cell);
  }

  function resetRecCellsPending(rec) {
    if (!rec.table || !Array.isArray(rec.table.cells)) return;
    for (const cell of rec.table.cells) {
      if (!cell.translate) { cell.dst = cell.src || ''; cell.status = 'done'; cell.kept = true; }
      else { cell.dst = ''; cell.status = 'pending'; cell.kept = false; delete cell.error; }
    }
    refreshTableFromData(rec);
  }

  // -------------------------------------------------------------- blocks

  function addBlock(b) {
    if (!b || b.id == null) return null;
    if (state.blocks.has(b.id)) return state.blocks.get(b.id);
    const pageNo = Number(b.page);
    if (!Number.isInteger(pageNo) || pageNo < 1) return null;
    const pg = ensurePage(pageNo);
    clearPlaceholder(pg);
    const isTable = b.kind === 'table' && b.table && Array.isArray(b.table.cells);
    const kept = b.translate === false;
    const el = document.createElement('div');
    el.className = 't-block pending'
      + (b.kind === 'heading' ? ' heading' : '')
      + (isTable ? ' table-block' : '')
      + (kept ? ' kept' : '');
    el.dataset.id = b.id;
    el.title = origBlockTitle();
    const textEl = document.createElement('div');
    textEl.className = 't-text' + (isTable ? ' table-text' : '');
    if (!isTable) {
      const wait = document.createElement('span');
      wait.className = 't-wait';
      wait.textContent = '···';
      textEl.appendChild(wait);
    }
    const peek = document.createElement('div');
    peek.className = 'src-peek';
    const peekText = document.createElement('span');
    peekText.className = 'peek-text';
    peekText.textContent = b.src || '';
    const peekActs = document.createElement('span');
    peekActs.className = 'peek-acts';
    const copySrcBtn = document.createElement('button');
    copySrcBtn.type = 'button';
    copySrcBtn.className = 'peek-btn';
    copySrcBtn.textContent = '复制原文';
    copySrcBtn.title = '复制这段原文';
    copySrcBtn.addEventListener('click', (e) => { e.stopPropagation(); copyText(b.src || '', '原文'); });
    const copyDstBtn = document.createElement('button');
    copyDstBtn.type = 'button';
    copyDstBtn.className = 'peek-btn';
    copyDstBtn.textContent = '复制译文';
    copyDstBtn.title = '复制这段译文（表格为各单元格译文）';
    copyDstBtn.addEventListener('click', (e) => {
      e.stopPropagation();
      const r = state.blocks.get(b.id);
      copyText(r ? r.text : '', '译文');
    });
    const collapseBtn = document.createElement('button');
    collapseBtn.type = 'button';
    collapseBtn.className = 'peek-btn peek-collapse';
    collapseBtn.textContent = '收起';
    collapseBtn.title = '收起这段原文框（也可点击段落、空白处或按 Esc）';
    collapseBtn.addEventListener('click', (e) => {
      e.stopPropagation();
      el.classList.remove('open');
      if (linkedBlockId === b.id) setLinked(null);
    });
    peekActs.append(collapseBtn, copySrcBtn, copyDstBtn);
    peek.append(peekText, peekActs);
    el.append(textEl, peek);
    el.addEventListener('click', (e) => {
      if (e.target.closest && e.target.closest('.retry-btn, .peek-acts, .table-error, .src-peek')) return;
      const sel = window.getSelection ? window.getSelection().toString() : '';
      if (sel) return;
      if (state.origMode === 'collapsed') {
        linkToSource(rec);
        return;
      }
      if (el.classList.contains('open')) {
        el.classList.remove('open');
        if (linkedBlockId === rec.id) setLinked(null);
      } else {
        closeAllPeeks(rec.id);
        el.classList.add('open');
        linkToSource(rec);
      }
    });
    pg.blocksEl.appendChild(el);
    let table = null;
    if (isTable) {
      table = {
        rows: b.table.rows || 0,
        cols: b.table.cols || 0,
        cells: b.table.cells.map((c) => ({
          r: c.r, c: c.c, rowspan: c.rowspan || 1, colspan: c.colspan || 1,
          bbox: Array.isArray(c.bbox) ? c.bbox.slice(0, 4) : null,
          src: c.src || '', dst: c.dst || '',
          translate: c.translate !== false,
          head: !!c.head, status: c.status || '', kept: !!c.kept,
        })),
      };
    }
    const rec = {
      id: b.id, page: pageNo, src: b.src || '', kind: b.kind || 'text',
      bbox: Array.isArray(b.bbox) && b.bbox.length === 4 ? b.bbox.slice(0, 4) : null,
      size: Number(b.size) || 0,
      translate: b.translate !== false,
      kept: kept,
      isTable, table, cellEls: new Map(), tableWrap: null,
      el, textEl, peek, status: 'pending', text: '', cached: false, inView: false,
    };
    applyBboxVars(rec);
    if (isTable) buildTableDom(rec);
    state.blocks.set(b.id, rec);
    if (!state.pageBlocks.has(rec.page)) state.pageBlocks.set(rec.page, new Set());
    state.pageBlocks.get(rec.page).add(rec);
    observeFitRec(rec);
    refreshPageMode(pg);
    if (rec.bbox) ensureZone(pg, rec);
    return rec;
  }

  function onStart(id) {
    const rec = state.blocks.get(id);
    if (!rec) return;
    const wasPending = rec.status === 'pending';
    rec.status = 'streaming';
    rec.text = '';
    rec.el.classList.remove('pending', 'done', 'error', 'open');
    rec.el.classList.add('streaming');
    const errBar = rec.el.querySelector('.table-error');
    if (errBar) errBar.remove();
    if (rec.isTable) {
      if (rec.table) {
        for (const cell of rec.table.cells) {
          if (cell.translate) paintTableCell(rec, cell);
        }
      }
    } else {
      rec.textEl.textContent = '';
    }
    if (wasPending) updatePageStatus(rec.page);
  }

  function onDelta(id, d) {
    const rec = state.blocks.get(id);
    if (!rec || rec.isTable) return;
    if (rec.status === 'pending' || rec.status === 'error' || rec.status === 'done') onStart(id);
    if (rec.status !== 'streaming') return;
    rec.text += d || '';
    dirtyText.add(rec);
    if (!textRaf) textRaf = requestAnimationFrame(flushText);
  }

  function onCell(ev) {
    const rec = state.blocks.get(ev.id);
    if (!rec || !rec.isTable || !rec.table) return;
    const cell = (rec.table.cells || []).find((c) => c.r === ev.r && c.c === ev.c);
    if (!cell) return;
    cell.dst = ev.text || '';
    cell.status = 'done';
    cell.kept = false;
    paintTableCell(rec, cell);
    scheduleFit(rec);
  }

  function finishBlock(id, text, cached, fromSnapshot, meta) {
    const rec = state.blocks.get(id);
    if (!rec) return;
    const info = meta || {};
    rec.status = 'done';
    rec.cached = !!cached;
    rec.kept = !!info.kept || rec.translate === false;
    rec.el.classList.remove('pending', 'streaming', 'error');
    rec.el.classList.add('done');
    rec.el.classList.toggle('kept', rec.kept);
    if (rec.isTable) {
      if (info.table && Array.isArray(info.table.cells)) {
        rec.table = {
          rows: info.table.rows || rec.table.rows,
          cols: info.table.cols || rec.table.cols,
          cells: info.table.cells.map((c) => ({
            r: c.r, c: c.c, rowspan: c.rowspan || 1, colspan: c.colspan || 1,
            bbox: Array.isArray(c.bbox) ? c.bbox.slice(0, 4) : null,
            src: c.src || '', dst: c.dst || '',
            translate: c.translate !== false,
            head: !!c.head, status: c.status || (c.translate === false ? 'done' : 'done'),
            kept: c.translate === false || !!c.kept,
          })),
        };
        refreshTableFromData(rec);
      } else if (rec.table) {
        for (const cell of rec.table.cells) {
          if (cell.src && !cell.dst) cell.dst = cell.src;
          cell.status = 'done';
        }
        refreshTableFromData(rec);
      }
      rec.text = text || '';
      if (!fromSnapshot || rec.inView) scheduleFit(rec);
      const errBar = rec.el.querySelector('.table-error');
      if (errBar) errBar.remove();
    } else {
      rec.text = text || '';
      rec.textEl.textContent = rec.text;
      if (!fromSnapshot || rec.inView) scheduleFit(rec);
    }
    updatePageStatus(rec.page);
    if (!fromSnapshot) updateHeader();
  }

  function resetRecForRetry(rec) {
    rec.status = 'pending';
    rec.kept = false;
    rec.el.classList.remove('error', 'done', 'streaming', 'open');
    rec.el.classList.add('pending');
    const errBar = rec.el.querySelector('.table-error');
    if (errBar) errBar.remove();
    if (rec.isTable) {
      resetRecCellsPending(rec);
    } else {
      rec.textEl.textContent = '';
      const wait = document.createElement('span');
      wait.className = 't-wait';
      wait.textContent = '···';
      rec.textEl.appendChild(wait);
    }
  }

  function makeRetryButton(rec) {
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'retry-btn';
    btn.textContent = '重试';
    btn.addEventListener('click', async (e) => {
      e.stopPropagation();
      if (!state.jobId) return;
      btn.disabled = true;
      btn.textContent = '重试中…';
      try {
        const r = await fetch(`/api/jobs/${encodeURIComponent(state.jobId)}/blocks/${encodeURIComponent(rec.id)}/retranslate`, { method: 'POST' });
        if (!r.ok) {
          let d = '重试请求失败';
          try { const j = await r.json(); if (j && j.detail) d = j.detail; } catch (e) {}
          throw new Error(d);
        }
        resetRecForRetry(rec);
        if (state.jobId && !state.es) connectEvents(state.jobId, state.lastSeq);
      } catch (err) {
        btn.disabled = false;
        btn.textContent = '重试';
        toast(err.message || '重试请求失败');
      }
    });
    return btn;
  }

  function failBlock(id, error, fromSnapshot, meta) {
    const rec = state.blocks.get(id);
    if (!rec) return;
    rec.status = 'error';
    rec.el.classList.remove('pending', 'streaming', 'done');
    rec.el.classList.add('error');
    const info = meta || {};
    if (rec.isTable) {
      if (info.table && Array.isArray(info.table.cells)) {
        rec.table = {
          rows: info.table.rows || rec.table.rows,
          cols: info.table.cols || rec.table.cols,
          cells: info.table.cells.map((c) => ({
            r: c.r, c: c.c, rowspan: c.rowspan || 1, colspan: c.colspan || 1,
            bbox: Array.isArray(c.bbox) ? c.bbox.slice(0, 4) : null,
            src: c.src || '', dst: c.dst || '',
            translate: c.translate !== false,
            head: !!c.head, status: c.status || '', kept: c.translate === false || !!c.kept,
            error: c.error || '',
          })),
        };
        refreshTableFromData(rec);
      }
      for (const cell of (rec.table.cells || [])) {
        if (cell.translate) paintTableCell(rec, cell);
      }
      let errBar = rec.el.querySelector('.table-error');
      if (!errBar) {
        errBar = document.createElement('div');
        errBar.className = 'table-error';
        rec.el.appendChild(errBar);
      }
      errBar.innerHTML = '';
      const msg = document.createElement('span');
      msg.textContent = '表格翻译失败：' + (error || '未知错误');
      errBar.append(msg, makeRetryButton(rec));
    } else {
      rec.textEl.textContent = '翻译失败：' + (error || '未知错误') + ' ';
      rec.textEl.appendChild(makeRetryButton(rec));
    }
    updatePageStatus(rec.page);
    if (!fromSnapshot) updateHeader();
  }

  // --------------------------------------------------------- header stats

  function renderHeader() {
    const m = state.meta || {};
    const lang = LANG_SHORT[m.target_lang] || m.target_lang || '';
    const parts = [];
    if (m.page_count) parts.push(`${m.page_count} 页`);
    if (lang) parts.push(`译为${lang}`);
    if (m.model) parts.push(`模型 ${MODEL_LABEL[m.model] || m.model}`);
    els.docTitle.textContent = m.filename || '—';
    els.docMeta.textContent = parts.join(' · ');
  }

  function updateHeader() {
    const recs = Array.from(state.blocks.values());
    let done = 0, failed = 0, cached = 0, kept = 0;
    for (const r of recs) {
      if (r.status === 'done') {
        done += 1;
        if (r.cached) cached += 1;
        if (r.kept) kept += 1;
      } else if (r.status === 'error') failed += 1;
    }
    const translated = Math.max(0, done - kept);
    const keptNote = kept ? ` · 保留 ${kept} 处` : '';
    let loadedPages = 0;
    for (const pg of state.pages.values()) if (pg.loaded) loadedPages += 1;
    const pageCount = (state.meta && state.meta.page_count) || 0;
    const status = state.jobStatus;
    const progEl = els.progressBar.parentElement;

    if (status === 'parsing') {
      const pct = pageCount ? Math.round((loadedPages / pageCount) * 100) : 0;
      els.progressText.textContent = `后台解析中 · 已解析 ${loadedPages}/${pageCount || '?'} 页`;
      progEl.classList.remove('indeterminate');
      els.progressBar.style.width = pct ? `${pct}%` : '0%';
    } else if (status === 'parsed') {
      els.progressText.textContent = `解析完成 · ${pageCount || loadedPages} 页 · ${recs.length} 个内容块（含表格）· 待选择模型开始翻译`;
      progEl.classList.remove('indeterminate');
      els.progressBar.style.width = '100%';
    } else if (status === 'done') {
      let txt = `已译 ${translated} 段${keptNote}`;
      if (cached) txt += ` · 缓存 ${cached} 段`;
      if (failed) txt += ` · 失败 ${failed} 段`;
      const secs = state.meta && state.meta.stats && state.meta.stats.seconds;
      if (secs != null) txt += ` · ${secs}s`;
      els.progressText.textContent = txt;
      progEl.classList.remove('indeterminate');
      els.progressBar.style.width = '100%';
    } else if (status === 'error') {
      els.progressText.textContent = `已译 ${translated} 段${keptNote} · 已中断`;
      progEl.classList.remove('indeterminate');
      els.progressBar.style.width = failed ? '100%' : '0%';
    } else if (status === 'interrupted') {
      els.progressText.textContent = `已译 ${translated} 段${keptNote} · 已中断`;
      progEl.classList.remove('indeterminate');
      els.progressBar.style.width = '100%';
    } else if (status === 'paused') {
      let txt = `已暂停 · 已译 ${translated} 段${keptNote}`;
      if (failed) txt += ` · 失败 ${failed} 段`;
      els.progressText.textContent = txt;
      progEl.classList.remove('indeterminate');
      const total = (state.meta && state.meta.blocks_total) || recs.length || 0;
      els.progressBar.style.width = total ? `${Math.round((done / total) * 100)}%` : '0%';
    } else if (status === 'queued' && !done) {
      els.progressText.textContent = '排队中…';
      progEl.classList.remove('indeterminate');
      els.progressBar.style.width = '0%';
    } else {
      const total = recs.length || 0;
      const now = performance.now();
      if (!rateState) rateState = { t: now, done };
      const dt = (now - rateState.t) / 1000;
      if (dt >= 3) {
        const dd = done - rateState.done;
        if (dd > 0) {
          const inst = dd / dt;
          rateEma = rateEma ? rateEma * 0.6 + inst * 0.4 : inst;
        } else if (dt > 25) {
          rateEma = rateEma * 0.85;
        }
        rateState = { t: now, done };
      }
      let txt = '正在翻译';
      if (pageCount) txt += ` · 已解析 ${loadedPages}/${pageCount} 页`;
      txt += ` · 已译 ${translated} 段${keptNote}`;
      if (cached) txt += `（缓存 ${cached}）`;
      if (failed) txt += ` · 失败 ${failed}`;
      const remaining = total - done - failed;
      if (rateEma > 0 && remaining > 0) {
        const secs = remaining / rateEma;
        if (secs >= 3600) txt += ` · 约剩 ${(secs / 3600).toFixed(1)} 小时`;
        else if (secs >= 60) txt += ` · 约剩 ${Math.round(secs / 60)} 分钟`;
        else txt += ' · 约剩不到 1 分钟';
      }
      els.progressText.textContent = txt;
      progEl.classList.add('indeterminate');
      els.progressBar.style.width = '';
    }
    updateConfirmPanel();
  }

  function setBanner(msg, kind) {
    if (!msg) {
      els.banner.classList.add('hidden');
      els.banner.textContent = '';
      return;
    }
    els.banner.textContent = msg;
    els.banner.classList.remove('hidden');
    els.banner.classList.toggle('notice', kind === 'notice');
  }

  // -------------------------------------------------------------- glossary

  async function openGlossary() {
    try {
      const r = await fetch('/api/glossary');
      const data = await r.json();
      els.glossaryText.value = (data.terms || [])
        .map((t) => `${t.source} => ${t.target}`)
        .join('\n');
    } catch (err) {
      els.glossaryText.value = '';
    }
    els.glossaryModal.classList.remove('hidden');
    setTimeout(() => els.glossaryText.focus(), 30);
  }

  function closeGlossary() {
    els.glossaryModal.classList.add('hidden');
  }

  async function saveGlossary() {
    const terms = [];
    for (const line of els.glossaryText.value.split(/\r?\n/)) {
      const s = line.trim();
      if (!s || s.startsWith('#')) continue;
      const m = s.match(/^(.+?)\s*(?:=>|->|=|\t)\s*(.+)$/);
      if (m && m[1].trim() && m[2].trim()) {
        terms.push({ source: m[1].trim(), target: m[2].trim() });
      }
    }
    try {
      const r = await fetch('/api/glossary', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ terms }),
      });
      if (!r.ok) throw new Error('save failed');
      const data = await r.json();
      closeGlossary();
      toast(`术语表已保存（${(data.terms || []).length} 条），对新上传的文档生效`);
    } catch (err) {
      toast('保存术语表失败');
    }
  }

  function toast(msg, ms) {
    els.toast.textContent = msg;
    els.toast.classList.remove('hidden');
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => els.toast.classList.add('hidden'), ms || 2800);
  }

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init);
  else init();
})();
