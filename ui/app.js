/* 看图反推提示词 · 界面逻辑 */
(function () {
  "use strict";

  var S = {
    token: "",
    cfg: null,
    fields: [],
    file: null,
    result: null,
    edited: false,
    busy: false,
    importId: "",
    runStarted: 0,
    lastRun: null,
  };

  var $ = function (id) { return document.getElementById(id); };

  /* 后端 token 由 preload 向主进程取回，不再放在页面 URL 里；
     即使取不到也照常启动，请求会带上空的 X-Token 头。 */
  var tokenReady = (function () {
    try {
      if (window.desktop && typeof window.desktop.getToken === "function") {
        return Promise.resolve(window.desktop.getToken()).then(function (t) {
          S.token = typeof t === "string" ? t : "";
          return S.token;
        }).catch(function () {
          S.token = "";
          return "";
        });
      }
    } catch (e) {
      S.token = "";
    }
    S.token = "";
    return Promise.resolve("");
  })();

  /* ---------------- 与后端通信 ---------------- */
  function api(path, body) {
    var opt = { headers: { "X-Token": S.token } };
    if (body !== undefined) {
      opt.method = "POST";
      opt.headers["Content-Type"] = "application/json";
      opt.body = JSON.stringify(body);
    }
    return fetch(path, opt).then(function (r) { return r.json(); });
  }

  function ping() {
    fetch("/api/ping", { method: "POST", headers: { "X-Token": S.token } }).catch(function () { });
  }

  /* ---------------- 小工具 ---------------- */
  function toast(msg) {
    var t = $("toast");
    t.textContent = msg;
    t.hidden = false;
    clearTimeout(t._timer);
    t._timer = setTimeout(function () { t.hidden = true; }, 1800);
  }

  function humanSize(n) {
    if (n < 1024) return n + " B";
    if (n < 1024 * 1024) return (n / 1024).toFixed(0) + " KB";
    return (n / 1024 / 1024).toFixed(1) + " MB";
  }

  function copyText(text, okMsg) {
    if (!text) { toast("没有可复制的内容"); return; }
    navigator.clipboard.writeText(text).then(function () {
      toast(okMsg || "已复制");
    }).catch(function () {
      // 退路：老办法
      var ta = document.createElement("textarea");
      ta.value = text;
      document.body.appendChild(ta);
      ta.select();
      try { document.execCommand("copy"); toast(okMsg || "已复制"); }
      catch (e) { toast("复制失败，请手动全选"); }
      document.body.removeChild(ta);
    });
  }

  /* ---------------- 状态显示 ---------------- */
  function activeView() {
    var view = "";
    ["emptyRight", "loading", "errorBox", "result"].forEach(function (id) {
      if (!$(id).hidden) view = id;
    });
    return view;
  }

  function showOnly(which) {
    ["emptyRight", "loading", "errorBox", "result"].forEach(function (id) {
      $(id).hidden = (id !== which);
    });
    var right = document.querySelector(".right");
    if (right) right.scrollTop = 0;
    updateActionEmphasis();
    updateRuntime();
  }

  function updateActionEmphasis() {
    var view = activeView();
    var hasFile = !!S.file;
    // Until an image is chosen, choosing one is the primary action. Once there is
    // a file, starting/retrying is primary until a successful result exists; from
    // then on copying the result is the single inverse primary action.
    $("btnPick").classList.toggle("primary", !hasFile);
    $("btnRedo").classList.toggle("primary", hasFile && view !== "result" && view !== "loading");
  }

  function setBusy(on, text, hint) {
    S.busy = on;
    lockQuickControls();
    $("dzLoading").hidden = !on;
    $("btnRedo").disabled = on || !S.file;
    if (on) {
      $("loadingText").textContent = text || "正在分析图片…";
      $("loadingHint").textContent = hint || (S.cfg && S.cfg.provider === "local" ? "首次使用时，本机模型需要一些时间加载。" : "正在等待云端模型返回提示词。");
      $("btnRedo").textContent = "正在反推…";
      showOnly("loading");
      $("a11yStatus").textContent = "正在分析图片，请稍候。";
      $("loading").focus({preventScroll: true});
    } else {
      $("btnRedo").textContent = "重新反推";
    }
  }

  function showError(title, msg) {
    $("errTitle").textContent = title || "出错了";
    $("errMsg").textContent = msg || "";
    showOnly("errorBox");
    $("a11yStatus").textContent = "反推失败。";
    $("errorBox").focus({preventScroll: true});
  }

  function updateChip(ok) {
    var cfg = S.cfg || {};
    var slot = cfg.provider === "cloud" ? cfg.cloud : cfg.local;
    var name = (slot && slot.model) || "";
    var label = cfg.provider === "cloud" ? "云端" : "本机";
    $("chipText").textContent = name ? label + " · " + name : "未配置模型";
    var chip = $("modelChip");
    chip.classList.remove("ok", "err");
    // 只有真跑成功了才亮绿点；光配了个名字不代表连得上
    if (ok === true) chip.classList.add("ok");
    else if (ok === false) chip.classList.add("err");
    var statusText = ok === true ? "已连接" : ok === false ? "连接失败" : "已配置";
    chip.setAttribute("aria-label", name ? label + "模型 " + name + "，" + statusText + "。点击打开模型设置" : "未配置模型。点击打开模型设置");
    updateRuntime();
  }

  function updateRuntime() {
    var bar = $("runtimeBar");
    if (!bar) return;
    var view = activeView();
    var state = "等待参考图", tone = "waiting";
    if (quickPending) { state = "正在切换模型…"; tone = "busy"; }
    else if (saving) { state = "正在保存模型设置…"; tone = "busy"; }
    else if (S.busy) { state = "正在分析图片…"; tone = "busy"; }
    else if (view === "errorBox") { state = "最近一次反推失败"; tone = "err"; }
    else if (view === "result") { state = "最近一次反推完成"; tone = "ok"; }
    else if (S.file) { state = "模型就绪"; tone = "ok"; }
    bar.dataset.state = tone;
    $("runtimeState").textContent = state;
    var cfg = S.cfg || {};
    var slot = cfg.provider === "cloud" ? cfg.cloud : cfg.local;
    var name = slot && slot.model ? (cfg.provider === "cloud" ? "云端" : "本机") + " · " + slot.model : "未配置模型";
    $("runtimeModel").textContent = name;

    var elapsed = "—", speed = "—", fields = "—";
    if (S.busy && S.runStarted) {
      elapsed = ((Date.now() - S.runStarted) / 1000).toFixed(1) + " s";
    } else if (S.lastRun) {
      elapsed = (Number(S.lastRun.elapsed) || 0).toFixed(1) + " s";
      if (S.lastRun.ok) {
        if (S.lastRun.elapsed > 0 && S.lastRun.chars > 0) {
          speed = Math.max(1, Math.round(S.lastRun.chars / S.lastRun.elapsed)) + " 字/秒";
        }
        fields = S.lastRun.filled + "/" + S.lastRun.total;
      }
    }
    $("runtimeElapsed").textContent = elapsed;
    $("runtimeSpeed").textContent = speed;
    $("runtimeFields").textContent = fields;
  }

  /* ---------------- 主界面的模型快捷设置 ---------------- */
  var quickLocals = [];
  var quickChoices = new Map();
  var quickProfile = null;
  var quickPending = false;
  var quickScanRevision = 0;
  var quickProfileRevision = 0;
  var thinkingLabels = {off: "关闭", on: "开启", none: "无", minimal: "最低", low: "低", medium: "中", high: "高", xhigh: "极高", max: "最高"};

  function quickId(provider, slot) {
    return JSON.stringify([provider, slot.base_url || "", slot.model || ""]);
  }

  // 云端下拉只展示真正配置过的连接：有 Key，或自定义服务已填地址/模型。
  // 其余预设只保留在「模型设置」里，避免主界面下拉被所有服务商占满。
  function cloudConfigured(slot) {
    return !!(slot && slot.model && slot.base_url && (slot.has_key || slot.preset === "custom"));
  }

  function lockQuickControls() {
    var locked = quickPending || S.busy || saving || !S.cfg;
    $("quickModel").disabled = locked;
    $("btnSettings").disabled = $("modelChip").disabled = !!(quickPending || saving);
    $("btnPick").disabled = locked;
    $("dropZone").disabled = locked;
    $("btnRedo").disabled = locked || !S.file;
    updateQuickParamLocks();
    updateRuntime();
  }

  function updateQuickParamLocks() {
    var locked = quickPending || S.busy || saving || !S.cfg;
    var caps = (quickProfile && quickProfile.capabilities) || {};
    var hasThinking = !!(caps.thinking && caps.thinking.length);
    var thinkingOn = $("quickThinking").value && $("quickThinking").value !== "off";
    var tempBlockedByThinking = !!caps.temperature_requires_off && thinkingOn;
    $("quickThinking").disabled = locked || !hasThinking;
    $("quickTemperature").disabled = locked || caps.temperature !== true || tempBlockedByThinking;
    $("quickTemperature").placeholder = tempBlockedByThinking ? "思考锁定" : "默认";
    $("quickTemperature").title = tempBlockedByThinking ? "开启思考模式时不能调整温度" : "";
    $("quickMaxTokens").disabled = locked || caps.max_tokens !== true;
  }

  function drawQuickModels() {
    var select = $("quickModel");
    select.replaceChildren();
    quickChoices.clear();
    function add(group, provider, slot, label) {
      var id = quickId(provider, slot);
      if (quickChoices.has(id)) return;
      quickChoices.set(id, {provider: provider, base_url: slot.base_url, model: slot.model, preset: slot.preset});
      group.appendChild(new Option(label, id));
    }
    ["local", "cloud"].forEach(function (provider) {
      var group = el("optgroup");
      group.label = provider === "local" ? "本机模型" : "云端 API";
      var saved = S.cfg[provider];
      if (provider === "local") {
        if (saved && saved.model && saved.base_url) add(group, provider, saved, saved.model);
        quickLocals.forEach(function (m) { add(group, provider, m, m.model + " · " + (m.description || m.base_url)); });
      } else if (cloudConfigured(saved)) {
        add(group, provider, saved, saved.model);
      } else {
        // 还没配置云端时保留一个入口，点击后打开模型设置。
        add(group, provider, {preset: "custom", base_url: "", model: ""}, "配置云端 API…");
      }
      select.appendChild(group);
    });
    var current = quickId(S.cfg.provider, S.cfg[S.cfg.provider] || {});
    if (S.cfg.provider === "cloud" && !cloudConfigured(S.cfg.cloud)) {
      current = quickId("cloud", {base_url: "", model: ""});
    }
    select.value = current;
  }

  async function loadQuickProfile() {
    var request = ++quickProfileRevision;
    var provider = S.cfg.provider;
    var slot = S.cfg[provider] || {};
    quickProfile = null;
    $("quickThinking").replaceChildren(new Option("读取中…", ""));
    $("quickTemperature").value = "";
    $("quickMaxTokens").value = "";
    lockQuickControls();
    if (!slot.base_url || !slot.model) return;
    try {
      var res = await api("/api/model-options", {provider: provider, base_url: slot.base_url, model: slot.model});
      if (request !== quickProfileRevision) return;
      if (!res.ok || !res.options || !res.capabilities) throw new Error(res.error || "参数读取失败");
      quickProfile = res;
      var caps = res.capabilities;
      var options = res.options || {};
      var modes = Array.isArray(caps.thinking) ? caps.thinking : [];
      var select = $("quickThinking");
      if (modes.length) {
        select.replaceChildren(new Option("默认", ""));
        modes.forEach(function (v) { select.add(new Option(thinkingLabels[v] || v, v)); });
        select.value = options.thinking || "";
      } else {
        select.replaceChildren(new Option("不支持", ""));
        select.value = "";
      }
      $("quickThinkingField").title = modes.length ? "" : "当前模型未提供思考档位";
      $("quickTemperature").value = options.temperature == null ? "" : options.temperature;
      $("quickTemperature").max = String(caps.temperature_max || 2);
      $("quickTemperatureField").title = caps.temperature === true ? "未设置时使用模型默认温度" : "当前模型不支持调整温度";
      $("quickMaxTokens").value = options.max_tokens == null ? "" : options.max_tokens;
      $("quickMaxTokens").max = String(caps.max_tokens_max || 32768);
      lockQuickControls();
    } catch (e) {
      if (request === quickProfileRevision) {
        quickProfile = null;
        $("quickThinking").replaceChildren(new Option("读取失败", ""));
        $("quickStatus").textContent = "无法读取模型参数，可在模型设置中重试。";
        lockQuickControls();
      }
    }
  }

  function refreshQuickControls(models) {
    $("quickStatus").textContent = "";
    var request = ++quickScanRevision;
    if (Array.isArray(models)) quickLocals = models;
    else api("/api/scan_local", {}).then(function (res) {
      if (request !== quickScanRevision || !res.ok) return;
      quickLocals = res.models || [];
      drawQuickModels();
    }).catch(function () { /* Saved models and presets remain selectable. */ });
    drawQuickModels();
    loadQuickProfile();
  }

  function showModelLoading(model) {
    $("modelLoadingName").textContent = model || "本机模型";
    $("modelLoading").hidden = false;
    $("modelLoading").focus({preventScroll: true});
  }

  function hideModelLoading() { $("modelLoading").hidden = true; }

  async function persistQuick(path, body, status) {
    var returnFocus = document.activeElement;
    quickPending = true;
    lockQuickControls();
    $("quickStatus").textContent = status;
    var loadingLocal = path === "/api/activate-model" && body.provider === "local";
    if (loadingLocal) {
      showModelLoading(body.local && body.local.model);
      setWorkspaceBackgroundInert(true);
    }
    try {
      var res = await api(path, body);
      if (!res.ok || !res.config) throw new Error(res.error || "请重试。");
      S.cfg = res.config;
      S.lastRun = null;
      S.runStarted = 0;
      if (path === "/api/activate-model") updateChip(null);
      $("quickStatus").textContent = "";
      drawQuickModels();
      await loadQuickProfile();
      if (loadingLocal) toast("本机模型已启动 · " + body.local.model);
    } catch (e) {
      $("quickStatus").textContent = "未能保存更改。" + e.message;
      drawQuickModels();
      if (quickProfile) {
        var previous = quickProfile.options || {};
        $("quickThinking").value = previous.thinking || "";
        $("quickTemperature").value = previous.temperature == null ? "" : previous.temperature;
        $("quickMaxTokens").value = previous.max_tokens == null ? "" : previous.max_tokens;
      }
    } finally {
      if (loadingLocal) {
        hideModelLoading();
        setWorkspaceBackgroundInert(false);
      }
      quickPending = false;
      lockQuickControls();
      var target = returnFocus;
      if (!target || target === document.body || !document.contains(target) || target.disabled || !target.getClientRects().length) {
        target = $("quickModel");
      }
      if (target && !target.disabled && target.getClientRects().length) target.focus({preventScroll: true});
    }
  }

  function changeQuickModel() {
    if (quickPending || S.busy || saving) return;
    var choice = quickChoices.get($("quickModel").value);
    if (!choice) return;
    var provider = choice.provider;
    var saved = S.cfg[provider] || {};
    var reuseKey = saved.has_key && saved.base_url === choice.base_url;
    var savedCustom = choice.preset === "custom" && choice.base_url === saved.base_url && choice.model === saved.model;
    if (provider === "cloud" && ((!reuseKey && !savedCustom) || !choice.model || !choice.base_url)) {
      drawQuickModels();
      openSettings("cloud");
      $("cloudPreset").value = choice.preset || "custom";
      fillAddress("cloud", choice.base_url || "");
      $("cloudModel").value = choice.model || "";
      $("cloudKey").placeholder = "粘贴此服务的 API 密钥";
      updatePresetHint();
      refreshOptions();
      $(choice.base_url ? "cloudKey" : "cloudBase").focus();
      return;
    }
    var body = {provider: provider};
    body[provider] = {base_url: choice.base_url, model: choice.model, api_key: reuseKey ? null : ""};
    if (provider === "cloud") body.cloud.preset = choice.preset || "custom";
    return persistQuick("/api/activate-model", body, "正在准备「" + choice.model + "」…");
  }

  function changeQuickThinking() {
    if (!quickProfile || quickPending || S.busy || saving) return;
    var value = $("quickThinking").value;
    var options = Object.assign({}, quickProfile.options);
    if (value) options.thinking = value;
    else delete options.thinking;
    if (quickProfile.capabilities.temperature_requires_off && value && value !== "off" && options.temperature != null) {
      if (!window.confirm("此模型开启思考后不能指定温度。要清除已设置的温度并切换思考强度吗？")) {
        $("quickThinking").value = quickProfile.options.thinking || "";
        return;
      }
      delete options.temperature;
    }
    return persistQuick("/api/config", {model_options: options}, "正在保存思考强度…");
  }

  function changeQuickParam(name) {
    if (!quickProfile || quickPending || S.busy || saving) return;
    var input = name === "temperature" ? $("quickTemperature") : $("quickMaxTokens");
    var options = Object.assign({}, quickProfile.options);
    var raw = input.value.trim();
    if (!raw) {
      delete options[name];
    } else {
      var value = Number(raw);
      if (name === "temperature") {
        var maxTemp = Number(quickProfile.capabilities.temperature_max) || 2;
        if (!isFinite(value) || value < 0 || value > maxTemp) {
          $("quickStatus").textContent = "温度需在 0 到 " + maxTemp + " 之间。";
          input.value = options.temperature == null ? "" : options.temperature;
          return;
        }
        options.temperature = Math.round(value * 1000) / 1000;
      } else {
        var maxTokens = Number(quickProfile.capabilities.max_tokens_max) || 32768;
        if (!Number.isInteger(value) || value < 1 || value > maxTokens) {
          $("quickStatus").textContent = "最大输出需在 1 到 " + maxTokens + " 之间。";
          input.value = options.max_tokens == null ? "" : options.max_tokens;
          return;
        }
        options.max_tokens = value;
      }
    }
    return persistQuick("/api/config", {model_options: options}, name === "temperature" ? "正在保存温度…" : "正在保存最大输出…");
  }

  /* ---------------- 图片处理 ---------------- */
  function acceptFile(file) {
    if (!file) return;
    if (quickPending || saving) { toast("请等模型设置保存完成后再换图。"); return; }
    if (S.busy) { toast("请等当前图片反推完成后再换图。"); return; }
    if (!/^image\//.test(file.type) && !/\.(png|jpe?g|webp|bmp|gif)$/i.test(file.name)) {
      toast("请选择图片文件。");
      return;
    }
    if (file.size > 40 * 1024 * 1024) {
      toast("图片超过 40 MB，请选择较小的图片。");
      return;
    }
    S.file = file;
    S.edited = false;

    var reader = new FileReader();
    reader.onload = function () {
      if (S.file !== file) return;
      $("preview").src = reader.result;
      $("preview").hidden = false;
      $("dzEmpty").hidden = true;
      $("dropZone").classList.add("has-image");
      $("fileName").textContent = file.name || "剪贴板图片";
      $("fileSize").textContent = humanSize(file.size);
      $("fileInfo").hidden = false;
      S.result = null;
      S.lastRun = null;
      S.runStarted = 0;
      renderMeta(null);
      $("btnRedo").disabled = false;
      $("btnRedo").textContent = "开始反推";
      if (S.cfg && S.cfg.auto_analyze) {
        analyze(file, reader.result);
      } else {
        $("emptyRight").querySelector(".ph-title").textContent = "图片已就绪";
        $("emptyRight").querySelector(".ph-sub").textContent = "点击「开始反推」生成这张图片的提示词。";
        showOnly("emptyRight");
      }
    };
    reader.readAsDataURL(file);
  }

  function analyze(file, dataUrl) {
    if (S.busy || quickPending || saving || !file) return;
    var started = Date.now();
    S.runStarted = started;
    S.lastRun = null;
    setBusy(true);
    var timer = setInterval(function () {
      var s = Math.round((Date.now() - started) / 1000);
      $("loadingText").textContent = "正在分析图片… " + s + " 秒";
      updateRuntime();
    }, 1000);

    api("/api/analyze", { name: file.name, data: dataUrl || null })
      .then(function (res) {
        clearInterval(timer);
        S.runStarted = 0;
        S.result = res;
        var elapsed = Number(res.elapsed);
        if (!isFinite(elapsed) || elapsed < 0) elapsed = (Date.now() - started) / 1000;
        var rawText = typeof res.raw === "string" ? res.raw.trim() : "";
        var rawChars = Number(res.raw_chars);
        if (!isFinite(rawChars) || rawChars < 0) rawChars = 0;
        if (res.ok) {
          var filled = 0;
          S.fields.forEach(function (f) {
            if (String((res.ir || {})[f.key] || "").trim()) filled += 1;
          });
          var chars = rawChars || rawText.length || [res.prompt, res.tags, res.negative].filter(Boolean).join("\n").length;
          S.lastRun = {ok: true, elapsed: elapsed, chars: chars, filled: filled, total: S.fields.length};
        } else {
          S.lastRun = {ok: false, elapsed: elapsed, chars: 0, filled: 0, total: S.fields.length};
        }
        setBusy(false, "", "");
        if (!res.ok) {
          updateChip(false);
          if (res.meta) renderMeta(res.meta);
          var msg = res.error || "模型未返回结果，请重新反推。";
          if (/连不上|还没填模型/.test(msg)) {
            msg += "\n\n打开「模型设置」，核对服务地址和模型名称，再点击「获取模型列表」检查连接。";
          }
          showError("反推失败", msg);
          return;
        }
        updateChip(true);
        render(res);
      })
      .catch(function (err) {
        clearInterval(timer);
        S.runStarted = 0;
        S.lastRun = {ok: false, elapsed: (Date.now() - started) / 1000, chars: 0, filled: 0, total: S.fields.length};
        setBusy(false);
        updateChip(false);
        showError("无法获取反推结果", "请重新反推。如果仍无法连接，请重新打开应用。\n" + err.message);
      });
  }

  function reAnalyze() {
    if (!S.file || S.busy) return;
    var r = new FileReader();
    r.onload = function () { analyze(S.file, r.result); };
    r.readAsDataURL(S.file);
  }

  /* ---------------- 渲染结果 ---------------- */
  function renderMeta(meta) {
    $("metaBox").hidden = !(meta && (meta.found || (meta.warnings && meta.warnings.length)));
    if (!meta || (!meta.found && !(meta.warnings && meta.warnings.length))) return;
    $("metaSource").textContent = meta.source || "";
    var warnings = meta.warnings || [];
    $("metaWarning").hidden = !warnings.length;
    $("metaWarning").textContent = warnings.join(" ");
    $("metaPos").textContent = meta.positive || (warnings.length ? "（无法确定）" : "（空）");
    $("metaNeg").textContent = meta.negative || (warnings.length ? "（未解析或为空）" : "（空）");
    $("copyMetaPos").hidden = !meta.positive;
    $("copyMetaNeg").hidden = !meta.negative;
    $("copyMetaPos").onclick = function () { copyText(meta.positive, "已复制原始正向提示词"); };
    $("copyMetaNeg").onclick = function () { copyText(meta.negative, "已复制原始负向提示词"); };
    var box = $("metaParams");
    box.innerHTML = "";
    Object.keys(meta.params || {}).forEach(function (k) {
      var s = document.createElement("span");
      s.textContent = k + "：" + meta.params[k];
      box.appendChild(s);
    });
  }

  function render(res) {
    renderMeta(res.meta);
    S.edited = false;

    $("summary").textContent = res.summary || "模型未返回画面概述";

    var box = $("fields");
    box.innerHTML = "";
    S.fields.forEach(function (f) {
      var wrap = document.createElement("div");
      wrap.className = "field";
      var lab = document.createElement("label");
      lab.textContent = f.label;
      var ta = document.createElement("textarea");
      ta.id = "field-" + f.key;
      lab.htmlFor = ta.id;
      ta.rows = 2;
      ta.placeholder = f.hint || "";
      ta.value = (res.ir && res.ir[f.key]) || "";
      ta.dataset.key = f.key;
      ta.addEventListener("input", function () {
        if (S.result && S.result.ir) S.result.ir[f.key] = ta.value;
        if (!S.edited) reassemble();
      });
      wrap.appendChild(lab);
      wrap.appendChild(ta);
      box.appendChild(wrap);
    });

    $("finalPrompt").value = res.prompt || "";
    $("tags").value = res.tags || "";
    $("negative").value = res.negative || "";
    $("assembleHint").textContent = "随字段自动更新";
    $("assembleHint").onclick = null;
    $("assembleHint").disabled = true;
    $("fieldsHint").textContent = "修改字段，最终提示词会随之更新";

    var bits = [];
    if (res.pixels) bits.push("原图 " + res.pixels);
    if (res.aspect) bits.push("比例 " + res.aspect);
    if (res.size) bits.push("建议出图 " + res.size);
    $("sizeHint").textContent = bits.join("  ·  ");

    showOnly("result");
    $("a11yStatus").textContent = "分析完成，已生成提示词。";
    $("result").focus({preventScroll: true});
  }

  function reassemble() {
    if (!S.result || !S.result.ir) return;
    var parts = [];
    S.fields.forEach(function (f) {
      var v = (S.result.ir[f.key] || "").trim().replace(/^[，,。\s]+|[，,。\s]+$/g, "");
      if (v) parts.push(v);
    });
    var text = parts.join("，");
    $("finalPrompt").value = text ? text + "。" : "";
  }

  function markEdited() {
    S.edited = true;
    var h = $("assembleHint");
    h.disabled = false;
    h.textContent = "已手动编辑 · 恢复按字段生成";
    $("fieldsHint").textContent = "已暂停自动同步";
    h.onclick = function () {
      S.edited = false;
      reassemble();
      h.textContent = "随字段自动更新";
      $("fieldsHint").textContent = "修改字段，最终提示词会随之更新";
      h.onclick = null;
      h.disabled = true;
      $("finalPrompt").focus({preventScroll: true});
      };
  }

  /* ---------------- 设置 ---------------- */
  function fillSettings() {
    var c = S.cfg || {};
    $("localBase").value = (c.local && c.local.base_url) || "";
    $("localModel").value = (c.local && c.local.model) || "";
    $("localKey").value = (c.local && c.local.has_key) ? c.local.api_key : "";
    $("localKey").placeholder = (c.local && c.local.has_key) ? "已保存，留空则不修改" : "服务要求验证时填写";

    var presets = c.presets || {};
    var sel = $("cloudPreset");
    sel.innerHTML = "";
    Object.keys(presets).forEach(function (k) {
      var o = document.createElement("option");
      o.value = k;
      o.textContent = presets[k].name;
      sel.appendChild(o);
    });
    sel.value = (c.cloud && c.cloud.preset) || "dashscope";
    $("cloudBase").value = (c.cloud && c.cloud.base_url) || "";
    $("cloudModel").value = (c.cloud && c.cloud.model) || "";
    $("cloudKey").value = (c.cloud && c.cloud.has_key) ? c.cloud.api_key : "";
    $("cloudKey").placeholder = (c.cloud && c.cloud.has_key) ? "已保存，留空则不修改" : "粘贴服务商提供的密钥";
    updatePresetHint();

    $("autoAnalyze").checked = !!c.auto_analyze;
    $("startupModeSettings").value = c.startup_mode || "ask";
    $("detectResult").hidden = true;
    $("scanPanel").hidden = true;
    $("scanPanel").innerHTML = "";
  }

  function updatePresetHint() {
    var presets = (S.cfg && S.cfg.presets) || {};
    var p = presets[$("cloudPreset").value];
    if (!p) return;
    $("presetHint").textContent = p.hint || "";
    var s = $("signupHint");
    s.innerHTML = "";
    if (p.signup) {
      var b = document.createElement("button");
      b.className = "link";
      b.type = "button";
      b.textContent = "申请 API 密钥";
      b.onclick = function () { api("/api/open_url", { url: p.signup }); };
      s.appendChild(b);
    }
  }

  // 切换页面、重新扫描或编辑表单都会使先前请求的回复失效。
  var revision = 0;
  var localEdited = false;
  var importing = false;
  var saving = false;
  var needsChoice = false;
  var adapterReady = false;
  var lastSettingsFocus = null;

  // Keep loaded controls (including unsaved input) by exact model identity for this dialog.
  var optionPanels = new Map();
  var optionKey = null;
  var optionRevision = 0;
  var optionTimer;

  function selectedModel() {
    var provider = $("providerTabs").querySelector(".seg.active").dataset.provider;
    return {provider: provider, base_url: $(provider + "Base").value.trim(), model: $(provider + "Model").value.trim()};
  }

  function buildOptionPanel(res) {
    var caps = res.capabilities;
    if (!res.ok || !caps || !Array.isArray(caps.thinking) || !res.options) throw new Error();
    var panel = {fields: [], controls: [], touched: false};
    var tempMax = caps.temperature_max || 2;
    var labels = {thinking: "思考模式", temperature: "温度（0–" + tempMax + "）", max_tokens: "最大输出 Token"};
    Object.keys(labels).forEach(function (name) {
      var isThinking = name === "thinking";
      if (isThinking ? !caps.thinking.length : caps[name] !== true) return;
      var row = el("div", "form-row");
      var label = el("label", "", labels[name]);
      var input = el(isThinking ? "select" : "input");
      input.id = label.htmlFor = "option-" + name;
      input.name = name;
      if (isThinking) {
        var modes = {off: "关闭", on: "开启", low: "低", medium: "中", high: "高", max: "最高"};
        input.add(new Option("默认", ""));
        caps.thinking.forEach(function (v) { input.add(new Option(Object.hasOwn(modes, v) ? modes[v] : v, v)); });
      } else {
        input.type = "number";
        input.placeholder = "默认";
        input.min = name === "temperature" ? "0" : "1";
        input.max = name === "temperature" ? String(tempMax) : String(caps.max_tokens_max || 32768);
        input.step = name === "temperature" ? "any" : "1";
      }
      input.value = res.options[name] == null ? "" : res.options[name];
      input.oninput = input.onchange = function () { panel.touched = true; };
      row.append(label, input);
      panel.fields.push(row);
      panel.controls.push(input);
    });
    var thinking = panel.controls.find(function (input) { return input.name === "thinking"; });
    var temperature = panel.controls.find(function (input) { return input.name === "temperature"; });
    if (caps.temperature_requires_off && thinking && temperature) {
      panel.updateTemperature = function () {
        temperature.disabled = !!thinking.value && thinking.value !== "off";
        temperature.title = temperature.disabled ? "关闭思考模式后可调节温度" : "";
        temperature.placeholder = temperature.disabled ? "思考模式下不可用" : "默认";
      };
      thinking.addEventListener("change", panel.updateTemperature);
      panel.updateTemperature();
    }
    return panel;
  }

  function showOptionPanel(panel, model) {
    $("optionFields").replaceChildren(...panel.fields);
    $("optionsStatus").textContent = model + (panel.fields.length ? " · 留空使用默认值" : " · 没有可调参数");
    var action = $("optionsAction");
    action.hidden = !panel.fields.length;
    action.textContent = "恢复默认";
    action.onclick = function () {
      panel.controls.forEach(function (input) { input.value = ""; });
      if (panel.updateTemperature) panel.updateTemperature();
      panel.touched = true;
    };
  }

  function refreshOptions(delay) {
    var body = selectedModel();
    var available = !$("settings").hidden && body.base_url && body.model && !(body.provider === "local" && needsChoice);
    var key = available ? JSON.stringify(body) : "";
    if (key === optionKey) return;
    optionKey = key;
    var request = ++optionRevision;
    clearTimeout(optionTimer);
    $("modelOptions").hidden = !key;
    $("optionFields").replaceChildren();
    $("optionsAction").hidden = true;
    if (!key) return;
    if (optionPanels.has(key)) { showOptionPanel(optionPanels.get(key), body.model); return; }
    $("optionsStatus").textContent = "正在读取「" + body.model + "」的参数…";
    optionTimer = setTimeout(async function () {
      try {
        var res = await api("/api/model-options", body);
        if (request !== optionRevision || $("settings").hidden) return;
        var panel = buildOptionPanel(res);
        optionPanels.set(key, panel);
        showOptionPanel(panel, body.model);
      } catch (e) {
        if (request !== optionRevision || $("settings").hidden) return;
        $("optionsStatus").textContent = "参数读取失败，仍可保存连接设置。";
        var action = $("optionsAction");
        action.hidden = false;
        action.textContent = "重试";
        action.onclick = function () { optionKey = null; refreshOptions(); };
      }
    }, delay || 0);
  }

  function setWorkspaceBackgroundInert(inert) {
    var areas = document.querySelectorAll(".left, .right");
    for (var i = 0; i < areas.length; i++) areas[i].inert = inert;
  }

  function restoreSettingsFocus() {
    var target = lastSettingsFocus;
    lastSettingsFocus = null;
    if (target && target !== document.body && target !== document.documentElement && document.contains(target) && !target.disabled && target.getClientRects().length) {
      target.focus({preventScroll: true});
    } else if (!$("workspace").hidden) {
      $("btnSettings").focus({preventScroll: true});
    }
  }

  function closeSettingsLayer() {
    $("settings").hidden = true;
    setWorkspaceBackgroundInert(false);
    restoreSettingsFocus();
  }

  function openSettings(provider) {
    if (!S.cfg || saving || quickPending) return;
    if ($("settings").hidden) lastSettingsFocus = document.activeElement;
    optionPanels.clear();
    optionKey = null;
    fillSettings();
    localEdited = false;
    needsChoice = false;
    $("localAdvanced").open = false;
    setWorkspaceBackgroundInert(true);
    $("settings").hidden = false;
    setTab(provider === "cloud" ? "cloud" : S.cfg.provider || "local");
    var activeTab = $("providerTabs").querySelector(".seg.active");
    if (activeTab) activeTab.focus({preventScroll: true});
  }

  function closeSettings() {
    if (saving) return;
    ++revision;
    closeSettingsLayer();
    refreshOptions();
  }

  function trapSettingsTab(e) {
    if (e.key !== "Tab" || $("settings").hidden) return false;
    var dialog = $("settings").querySelector(".dialog");
    var nodes = Array.prototype.filter.call(
      dialog.querySelectorAll('button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), summary, [tabindex]:not([tabindex="-1"])'),
      function (n) { return n.getClientRects().length > 0; }
    );
    if (!nodes.length) return false;
    var first = nodes[0], last = nodes[nodes.length - 1], active = document.activeElement;
    if (e.shiftKey && (active === first || !dialog.contains(active))) {
      e.preventDefault();
      last.focus();
      return true;
    }
    if (!e.shiftKey && (active === last || !dialog.contains(active))) {
      e.preventDefault();
      first.focus();
      return true;
    }
    return false;
  }

  function saveSettings(automatic) {
    var selection = selectedModel();
    var provider = selection.provider;
    if (provider === "local" && needsChoice) {
      toast("请先选择一个模型，或展开高级手动设置。");
      return;
    }
    var body = {provider: provider, auto_analyze: $("autoAnalyze").checked, startup_mode: $("startupModeSettings").value};
    body[provider] = {
      base_url: selection.base_url,
      model: selection.model,
      api_key: keyValue(provider + "Key", provider),
    };
    if (provider === "cloud") body.cloud.preset = $("cloudPreset").value;
    if (!body[provider].base_url || !body[provider].model) {
      toast("请填写服务地址和模型名称。");
      return;
    }
    if (provider === "cloud" && body.cloud.preset !== "custom" && body.cloud.api_key === "") {
      toast("请先填写此云端服务的 API 密钥。");
      $("cloudKey").focus();
      return;
    }
    var panel = optionKey === JSON.stringify(selection) && optionPanels.get(optionKey);
    if (automatic !== true && panel && panel.touched) {
      body.model_options = {};
      for (var input of panel.controls) {
        if (input.disabled) continue;
        if (!input.reportValidity()) return;
        if (input.value !== "") body.model_options[input.name] = input.type === "number" ? input.valueAsNumber : input.value;
      }
    }
    // 从配置文件导入的密钥只在服务端，保存云端设置时用 import_id 让服务端合并。
    if (S.importId && provider === "cloud") body.import_id = S.importId;
    return saveConfiguration(body, "设置已保存");
  }

  function keyValue(inputId, slot) {
    var v = $(inputId).value.trim();
    var saved = S.cfg && S.cfg[slot];
    var sameAddress = saved && saved.base_url === $(slot + "Base").value.trim();
    if (!v || (saved && saved.has_key && v === saved.api_key)) {
      return sameAddress && saved.has_key ? null : "";
    }
    return v;
  }

  function fillAddress(slot, address) {
    if ($(slot + "Base").value !== address) {
      $(slot + "Key").value = "";
      // 地址一变，之前从配置文件导入的一次性句柄就失效了。
      if (slot === "cloud") S.importId = "";
    }
    $(slot + "Base").value = address;
  }

  function detect(slot) {
    var request = ++revision;
    var isLocal = slot === "local";
    var saved = (S.cfg && S.cfg[slot]) || {};
    var base = isLocal ? $("localBase").value.trim() : $("cloudBase").value.trim();
    var typed = (isLocal ? $("localKey").value : $("cloudKey").value).trim();
    // 只有服务地址没变、已保存过密钥、且输入框为空或仍是打码值时，才复用服务端保存的密钥。
    var useSaved = !!(saved.has_key && saved.base_url === base && (typed === "" || typed === saved.api_key));
    var body = {
      slot: slot,
      base_url: base,
      api_key: useSaved ? "" : typed,
      use_saved_key: useSaved,
    };
    var box = $("detectResult");
    box.hidden = false;
    box.className = "detect-result";
    box.textContent = "正在获取模型列表…";
    api("/api/detect", body).then(function (res) {
      if (request !== revision) return;
      if (!res.ok) {
        box.className = "detect-result err";
        box.textContent = res.error || "连接失败";
        return;
      }
      box.className = "detect-result ok";
      var list = isLocal ? $("localModelList") : $("cloudModelList");
      list.innerHTML = "";
      res.models.forEach(function (m) {
        var o = document.createElement("option");
        o.value = m;
        list.appendChild(o);
      });
      box.textContent = "已连接，服务返回 " + res.models.length + " 个模型。\n" +
        res.models.slice(0, 6).join("、");
      // 当前模型名不在列表里就顺手填一个能看图的
      var input = isLocal ? $("localModel") : $("cloudModel");
      if (!input.value.trim() || res.models.indexOf(input.value.trim()) < 0) {
        var vision = res.models.filter(function (m) { return /vl|vision|llava|minicpm|qwen2\.5-vl|glm-4v/i.test(m); });
        if (vision.length) {
          input.value = vision[0];
          if (isLocal) { localEdited = true; needsChoice = false; updateLocalControls(); }
          refreshOptions();
        }
      }
    }).catch(function (e) {
      if (request !== revision) return;
      box.className = "detect-result err";
      box.textContent = "获取模型列表失败。" + e.message;
    });
  }

  /* ---------------- 模型导入 / 自动配置 ---------------- */
  function el(tag, cls, text) {
    var n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text !== undefined) n.textContent = text;
    return n;
  }

  function icon(kind) {
    var svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    svg.setAttribute("viewBox", "0 0 24 24");
    svg.setAttribute("class", "scan-ico" + (kind === "warn" ? " warn" : kind === "bad" ? " bad" : ""));
    var p = document.createElementNS("http://www.w3.org/2000/svg", "path");
    if (kind === "bad") p.setAttribute("d", "M12 7.5v6M12 16.5v.5M12 3.5a8.5 8.5 0 1 0 0 17 8.5 8.5 0 0 0 0-17z");
    else if (kind === "warn") p.setAttribute("d", "M12 8v5M12 16.5v.5M10.3 4.3 2.6 18a2 2 0 0 0 1.7 3h15.4a2 2 0 0 0 1.7-3L13.7 4.3a2 2 0 0 0-3.4 0z");
    else if (kind === "model") p.setAttribute("d", "M5 4.5h14a2 2 0 0 1 2 2v9a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-9a2 2 0 0 1 2-2zM8 20.5h8M12 17.5v3");
    else p.setAttribute("d", "M4 12.5l5 5L20 6.5");
    svg.appendChild(p);
    return svg;
  }

  function scanRow(kind, title, meta, btnText, onBtn) {
    var row = el("div", "scan-item");
    row.appendChild(icon(kind));
    var main = el("div", "scan-main");
    main.appendChild(el("div", "scan-title", title));
    if (meta) main.appendChild(el("div", "scan-meta", meta));
    row.appendChild(main);
    if (btnText) {
      var b = el("button", "btn small", btnText);
      b.type = "button";
      b.onclick = onBtn;
      row.appendChild(b);
    }
    return row;
  }

  function setTab(provider) {
    ++revision;
    $("scanPanel").hidden = true;
    $("detectResult").hidden = true;
    $("providerTabs").querySelectorAll(".seg").forEach(function (x) {
      var active = x.dataset.provider === provider;
      x.classList.toggle("active", active);
      x.setAttribute("aria-pressed", active ? "true" : "false");
    });
    document.querySelectorAll(".pane").forEach(function (p) {
      p.hidden = p.dataset.pane !== provider;
    });
    if (provider === "local") scanLocal();
    else updateLocalControls();
    refreshOptions();
  }

  function hasSavedLocal() {
    var cfg = S.cfg || {};
    if (typeof cfg.local_configured === "boolean") return cfg.local_configured;
    var local = cfg.local || {};
    return !!(local.model && local.base_url && (local.has_key || local.model !== "qwen2.5vl:3b" || !sameService(local.base_url, "http://127.0.0.1:11434")));
  }

  function updateLocalControls() {
    var localPage = !document.querySelector('[data-pane="local"]').hidden;
    var busy = importing || saving;
    $("btnSaveSettings").disabled = localPage && (busy || needsChoice);
    $("btnImportModel").disabled = busy;
    $("rescanLocal").disabled = busy;
    $("localList").querySelectorAll(".scan-item button").forEach(function (b) {
      b.disabled = busy || b.closest(".scan-item").classList.contains("selected");
    });
    $("adapterPick").disabled = busy || !adapterReady;
    $("btnAddAdapterModel").disabled = busy || !adapterReady;
  }

  function scanLocal() {
    if (importing || saving) return;
    var request = ++revision;
    needsChoice = !localEdited && !hasSavedLocal();
    refreshOptions();
    resetAdapterPanel();
    updateLocalControls();
    var list = $("localList");
    list.replaceChildren();
    list.hidden = true;
    $("btnImportModel").hidden = true;
    $("localStatus").textContent = "正在查找可用的视觉模型和本机模型文件…";
    api("/api/scan_local", {}).then(function (res) {
      if (request !== revision) return;
      if (!res.ok) throw new Error(res.error || "请重新扫描。");
      var models = res.models || [];
      var files = res.files || [];
      renderAdapters(res.adapters);
      var current = models.find(function (item) {
        return (hasSavedLocal() || localEdited) && item.model === $("localModel").value && sameService(item.base_url, $("localBase").value);
      });
      if (!current && !localEdited && !hasSavedLocal() && !$("localAdvanced").open) {
        current = models.find(function (item) { return item.workspace_default; }) || (models.length === 1 ? models[0] : null);
      }
      needsChoice = !current && !localEdited && (models.length > 1 || !hasSavedLocal());
      function select(item, explicit) {
        if (explicit || !sameService(item.base_url, $("localBase").value)) fillAddress("local", item.base_url);
        $("localModel").value = item.model;
        needsChoice = false;
        refreshOptions();
        updateLocalControls();
        $("localStatus").textContent = "已选「" + item.model + "」，保存设置后启用。";
        Array.from(list.children).forEach(function (row, i) {
          var active = models[i] === item;
          row.classList.toggle("selected", active);
          var oldIcon = row.querySelector(".scan-ico");
          if (oldIcon) oldIcon.replaceWith(icon(active ? "ok" : "model"));
          var button = row.querySelector("button");
          button.textContent = active ? "已选择" : "选择模型";
          button.disabled = active;
        });
      }
      models.forEach(function (item) {
        list.appendChild(scanRow("model", item.model, localModelMeta(item), "选择模型", function () {
          ++revision;
          localEdited = true;
          select(item, true);
        }));
      });
      if (models.length) {
        $("localStatus").textContent = "请选择要用于反推的模型，再保存设置。";
        if (current) select(current, false);
      } else {
        var savedNote = hasSavedLocal() && !localEdited ? "已保留「" + $("localModel").value + "」的连接设置。" : "";
        $("localStatus").textContent = "未发现运行中的视觉模型。" + savedNote + "如需导入，请先启动 Ollama，再选择支持图像输入的 GGUF 模型文件；也可在下方「外挂模型适配器」中添加模型目录。导入成功后会自动启用。";
      }
      if (!models.length) files.forEach(function (file) {
        var row = scanRow("model", file.name, file.path, "导入并启用", function () { setupLocalFile(file.path); });
        row.classList.add("file-choice");
        list.appendChild(row);
      });
      updateLocalControls();
      refreshOptions();
      list.hidden = !list.children.length;
      $("btnImportModel").hidden = !!models.length;
    }).catch(function (e) {
      if (request !== revision) return;
      $("localStatus").textContent = "扫描失败。" + e.message;
      $("btnImportModel").hidden = false;
      showAdaptersError(e.message);
    });
  }

  function sameService(a, b) {
    var normalize = function (v) { return (v || "").trim().replace(/\/+$/, "").replace(/\/v1$/, ""); };
    return normalize(a) === normalize(b);
  }

  /* ---------------- 外挂模型适配器 ---------------- */
  function localModelMeta(item) {
    var meta = item.description || item.base_url || "";
    var isAdapter = !!item.adapter || /^adapter:\/\//.test(item.base_url || "");
    if (isAdapter && meta.indexOf("外挂") < 0 && meta.indexOf("适配器") < 0) meta = "外挂适配器 · " + meta;
    return meta;
  }

  function setAdapterStatus(text, tone) {
    var node = $("adapterStatus");
    node.textContent = text || "";
    node.classList.toggle("err", tone === "err");
    node.hidden = !text;
  }

  function resetAdapterPanel() {
    adapterReady = false;
    $("adapterSummary").replaceChildren(el("div", "adapter-empty", "正在读取已安装的外挂适配器…"));
    $("adapterPick").replaceChildren(new Option("正在读取…", ""));
    $("adapterPick").disabled = true;
    setAdapterStatus("");
  }

  function showAdaptersError(message) {
    adapterReady = false;
    $("adapterSummary").replaceChildren(el("div", "adapter-empty", "无法读取外挂适配器：" + (message || "请重新扫描。")));
    $("adapterPick").replaceChildren(new Option("无法读取适配器", ""));
    updateLocalControls();
  }

  function renderAdapters(adapters) {
    var list = Array.isArray(adapters) ? adapters : [];
    var summary = $("adapterSummary");
    var pick = $("adapterPick");
    var previous = pick.value;
    var choices = [];
    var errors = 0;
    var modelTotal = 0;
    list.forEach(function (a) {
      if (!a || typeof a !== "object" || !a.id) return;
      var count = Number(a.models_count) || 0;
      modelTotal += count;
      if (a.error) errors += 1;
      if (a.can_register && !a.error) {
        choices.push({id: String(a.id), name: String(a.name || a.id), version: a.version ? String(a.version) : "", models: count});
      }
    });
    adapterReady = choices.length > 0;
    summary.replaceChildren();
    if (!list.length) {
      var empty = el("div", "adapter-empty", "尚未安装外挂适配器。将适配器文件夹放入工作区的 ");
      empty.appendChild(el("code", "", "adapters/"));
      empty.appendChild(document.createTextNode(" 目录，然后点击「重新扫描」。"));
      summary.appendChild(empty);
    } else {
      var head = "已安装 " + list.length + " 个适配器 · " + choices.length + " 个支持添加目录";
      if (modelTotal) head += " · 共 " + modelTotal + " 个模型";
      if (errors) head += " · " + errors + " 个异常";
      summary.appendChild(el("div", "adapter-summary-head", head));
      var ul = el("ul", "adapter-list");
      list.forEach(function (a) {
        if (!a || typeof a !== "object") return;
        var error = a.error ? String(a.error) : "";
        var item = el("li", "adapter-item" + (error ? " is-error" : ""));
        if (error) item.appendChild(icon("warn"));
        var name = el("span", "adapter-item-name", String(a.name || a.id || "未命名适配器"));
        if (a.description) name.title = String(a.description);
        item.appendChild(name);
        if (a.version) item.appendChild(el("span", "adapter-item-ver", "v" + String(a.version)));
        var meta = error ? "错误：" + error : (Number(a.models_count) || 0) + " 个模型" + (a.can_register ? "" : " · 不支持添加目录");
        item.appendChild(el("span", "adapter-item-meta", "· " + meta));
        ul.appendChild(item);
      });
      summary.appendChild(ul);
    }
    pick.replaceChildren();
    if (choices.length) {
      choices.forEach(function (c) {
        pick.appendChild(new Option(c.name + (c.version ? " v" + c.version : "") + " · " + c.models + " 个模型", c.id));
      });
      pick.disabled = false;
      if (choices.some(function (c) { return c.id === previous; })) pick.value = previous;
    } else {
      pick.appendChild(new Option(list.length ? "没有可添加模型的适配器" : "未安装适配器", ""));
      pick.disabled = true;
    }
    updateLocalControls();
  }

  async function setupAdapterModel() {
    if (importing || saving) return;
    if (!adapterReady || !$("adapterPick").value) {
      toast("没有可添加模型的外挂适配器。");
      return;
    }
    if (!window.desktop || typeof window.desktop.pickModelDirectory !== "function") {
      toast("请在桌面应用中选择模型目录。");
      return;
    }
    var adapterId = $("adapterPick").value;
    var request = ++revision;
    var previousStatus = $("localStatus").textContent;
    importing = true;
    updateLocalControls();
    try {
      setAdapterStatus("请选择模型目录…");
      var dir = await window.desktop.pickModelDirectory();
      if (revision !== request) return;
      if (!dir) {
        $("localStatus").textContent = previousStatus;
        setAdapterStatus("未选择模型目录。");
        return;
      }
      $("localStatus").textContent = "正在登记外挂模型目录…";
      setAdapterStatus("正在登记模型目录…");
      var res = await api("/api/adapters/register", {adapter_id: adapterId, path: dir});
      if (revision !== request) return;
      if (!res || !res.ok || !res.model || !res.model.base_url || !res.model.model) {
        throw new Error((res && res.error) || "未获得可用的外挂模型。");
      }
      var model = res.model;
      fillAddress("local", model.base_url);
      $("localModel").value = model.model;
      localEdited = true;
      needsChoice = false;
      $("localStatus").textContent = "已登记外挂模型「" + model.model + "」，正在保存设置并启用…";
      setAdapterStatus("已添加外挂模型「" + model.model + "」，正在自动保存并启用…");
      refreshOptions();
      updateLocalControls();
      var saved = await saveSettings(true);
      if (saved === true) {
        setAdapterStatus("已添加并启用外挂模型「" + model.model + "」。");
        $("localStatus").textContent = "已启用外挂模型「" + model.model + "」。";
      } else {
        $("localStatus").textContent = "自动启用失败，原设置未改动。";
        setAdapterStatus("模型目录已登记，但自动启用失败；请查看错误提示后重试。", "err");
      }
    } catch (e) {
      if (revision === request) {
        var message = (e && e.message) || String(e || "未知错误");
        $("localStatus").textContent = "添加外挂模型失败，原设置未改动。";
        setAdapterStatus("无法添加外挂模型。" + message, "err");
        var box = $("detectResult");
        box.hidden = false;
        box.className = "detect-result err";
        box.textContent = "添加外挂模型失败。" + message;
      }
    } finally {
      importing = false;
      updateLocalControls();
    }
  }

  async function setupLocalFile(path) {
    if (importing || saving) return;
    var request = ++revision;
    importing = true;
    updateLocalControls();
    try {
      if (!path) {
        if (!window.desktop || !window.desktop.pickModelFile) throw new Error("请在桌面应用中选择文件。");
        path = await window.desktop.pickModelFile();
      }
      if (!path || revision !== request) return;
      $("localStatus").textContent = "正在准备模型文件，完成后将自动启用…";
      var res = await api("/api/setup_local_file", {path: path});
      if (revision !== request) return;
      if (!res.ok || !res.model || !res.base_url) throw new Error(res.error || "未获得可用的模型连接。");
      fillAddress("local", res.base_url);
      $("localModel").value = res.model;
      needsChoice = false;
      localEdited = true;
      $("localStatus").textContent = "已准备「" + res.model + "」，正在保存设置…";
      refreshOptions();
      await saveSettings(true);
    } catch (e) {
      if (revision === request) $("localStatus").textContent = "无法启用模型。" + e.message;
    } finally {
      importing = false;
      updateLocalControls();
    }
  }

  function scan() {
    var request = ++revision;
    var panel = $("scanPanel");
    panel.hidden = false;
    panel.replaceChildren(el("div", "scan-empty", "正在查找环境变量中的云端配置…"));
    api("/api/scan", {}).then(function (res) {
      if (request !== revision) return;
      if (!res.ok) throw new Error(res.error || "请重新扫描。");
      panel.replaceChildren();
      var envs = (res.found || {}).env || [];
      if (!envs.length) panel.appendChild(el("div", "scan-empty", "未发现云端密钥，可导入连接配置或手动填写。"));
      envs.forEach(function (e) {
        panel.appendChild(scanRow("ok", e.provider, e.var + " · " + e.model, "启用此配置", function () {
          // 环境变量里的密钥由后端按变量名读取，前端不再接触明文 key。
          saveConfiguration({provider: "cloud", cloud: {preset: presetOf(e.provider), base_url: e.base_url, model: e.model, from_env: e.var}}, "已启用云端模型 · " + e.model);
        }));
      });
    }).catch(function (e) {
      if (request === revision) panel.replaceChildren(el("div", "scan-empty", "扫描失败。" + e.message));
    });
  }

  var PRESET_BY_NAME = {
    "通义千问": "dashscope", "智谱 GLM": "zhipu", "硅基流动": "siliconflow",
    "DeepSeek": "deepseek", "月之暗面": "moonshot", "火山方舟": "ark",
    "OpenAI": "openai", "Anthropic": "anthropic", "OpenRouter": "custom",
  };

  function presetOf(name) { return PRESET_BY_NAME[name] || "custom"; }

  async function saveConfiguration(body, message) {
    if (saving) return;
    ++revision;
    saving = true;
    $("settings").inert = true;
    lockQuickControls();
    var loadingLocal = body.provider === "local";
    var saved = false;
    if (loadingLocal) showModelLoading(body.local && body.local.model);
    try {
      $("detectResult").hidden = false;
      $("detectResult").className = "detect-result";
      $("detectResult").textContent = "正在准备模型并保存设置…";
      var res = await api("/api/activate-model", body);
      if (!res.ok) throw new Error(res.error || "请重新保存。");
      S.cfg = res.config;
      S.importId = "";
      updateChip(null);
      setStartupModeValue(S.cfg.startup_mode || "ask");
      saved = true;
      refreshQuickControls();
      toast(message);
      if (S.file && S.cfg.auto_analyze) reAnalyze();
    } catch (err) {
      var box = $("detectResult");
      box.hidden = false;
      box.className = "detect-result err";
      box.textContent = "设置保存失败。" + err.message;
    } finally {
      if (loadingLocal) hideModelLoading();
      saving = false;
      $("settings").inert = false;
      lockQuickControls();
      if (saved) {
        closeSettingsLayer();
      } else if (!$("settings").hidden) {
        var fallback = !$("btnSaveSettings").disabled ? $("btnSaveSettings") : $("providerTabs").querySelector(".seg.active");
        if (fallback) fallback.focus({preventScroll: true});
      }
    }
    return saved;
  }

  function importConfigFile() {
    if (!window.desktop || !window.desktop.pickConfigFile) {
      toast("请在桌面应用中选择文件。");
      return;
    }
    var request = ++revision;
    window.desktop.pickConfigFile().then(function (p) {
      if (request !== revision || !p) return;
      var panel = $("scanPanel");
      panel.hidden = false;
      panel.innerHTML = '<div class="scan-empty">正在读取配置…</div>';
      api("/api/import_config", { path: p }).then(function (res) {
        if (request !== revision) return;
        panel.innerHTML = "";
        if (!res.ok) {
          panel.appendChild(scanRow("bad", "无法读取配置文件", res.error || ""));
          return;
        }
        $("cloudPreset").value = "custom";
        fillAddress("cloud", res.base_url);
        $("cloudModel").value = res.model || "";
        // 导入只回传 import_id：密钥留在服务端，保存时再合并，绝不写进输入框。
        S.importId = res.import_id || "";
        $("cloudKey").value = "";
        if (res.has_key) $("cloudKey").placeholder = "已从配置文件读取密钥，保存后生效";
        updatePresetHint();
        refreshOptions();
        panel.appendChild(scanRow("ok", "配置已读取",
          "地址：" + (res.base_url || "待填写") + "\n模型：" + (res.model || "待填写") +
          (res.has_key ? "\n密钥已从配置文件读取，保存后生效。" : "\n未从配置文件读到密钥，请在下方填写。") +
          "\n\n请核对下方表单，然后保存设置。",
          "保存设置",
          saveSettings));
      }).catch(function (e) {
        if (request !== revision) return;
        panel.replaceChildren(el("div", "scan-empty", "读取配置失败。" + e.message));
      });
    });
  }

  /* ---------------- 启动方式 / 自定义窗口栏 / 导出 ---------------- */
  function validStartupMode(mode) {
    return mode === "local" || mode === "cloud" ? mode : "ask";
  }

  function setStartupModeValue(mode) {
    var value = validStartupMode(mode);
    if ($("startupMode")) $("startupMode").value = value;
    if ($("startupModeSettings")) $("startupModeSettings").value = value;
  }

  function setStartupStatusMessage(text, isError) {
    var el = $("startupStatus");
    el.classList.toggle("error", !!isError);
    el.textContent = text || "";
  }

  /* 启动页的本机模型候选：启动时由 /api/scan_local 发现；点击本机卡片时随激活请求提交。 */
  var startupLocalModels = [];
  var startupLocalChoice = null;
  var startupLocalTouched = false;
  var startupLocalScanned = false;

  function startupLocalIsAdapter(item) {
    return !!(item && (item.adapter || /^adapter:\/\//.test(item.base_url || "")));
  }

  function startupLocalValue(item) {
    return JSON.stringify([(item && item.base_url) || "", (item && item.model) || ""]);
  }

  function startupLocalOptionLabel(item) {
    return item.model + (startupLocalIsAdapter(item) ? " · 外挂适配器" : " · 本机服务");
  }

  function pickStartupLocalDefault(models) {
    if (!models || !models.length) return null;
    var saved = (S.cfg && S.cfg.local) || {};
    var savedMatch = models.find(function (item) {
      return !!saved.model && !!saved.base_url && item.model === saved.model && sameService(item.base_url, saved.base_url);
    });
    if (savedMatch) return savedMatch;
    var workspaceDefault = models.find(function (item) { return item.workspace_default; });
    if (workspaceDefault) return workspaceDefault;
    // 没有已保存匹配与 workspace_default 时，唯一模型与列表第一项相同。
    return models[0];
  }

  function renderStartupLocalCard(item) {
    var tag = $("launchLocalTag");
    var desc = $("launchLocalDesc");
    if (!tag || !desc) return;
    if (!item) {
      tag.textContent = "待配置";
      desc.textContent = "尚未发现可用的本机模型，可先选择云端 API 进入，或在模型设置中配置外挂适配器 / 本机服务。";
    } else if (startupLocalIsAdapter(item)) {
      tag.textContent = "外挂适配";
      desc.replaceChildren("通过外挂适配器加载", el("span", "nowrap", "「" + item.model + "」"), "，图片不上传到云端。");
    } else {
      tag.textContent = "本机服务";
      desc.replaceChildren("连接本机模型服务", el("span", "nowrap", "「" + item.model + "」"), "，图片不上传到云端。");
    }
  }

  function setStartupLocalChoice(item) {
    startupLocalChoice = item || null;
    var sel = $("startupLocalModel");
    if (sel) sel.value = startupLocalChoice ? startupLocalValue(startupLocalChoice) : "";
    renderStartupLocalCard(startupLocalChoice);
  }

  // 用缓存候选重建下拉并保持当前/默认选择；只更新选择与卡片，不触发激活、不改启动状态。
  function renderStartupLocalOptions() {
    var sel = $("startupLocalModel");
    if (!sel) return;
    sel.replaceChildren();
    if (!startupLocalModels.length) {
      sel.appendChild(new Option("未发现本机模型", ""));
      sel.disabled = true;
      setStartupLocalChoice(null);
      return;
    }
    startupLocalModels.forEach(function (item) {
      sel.appendChild(new Option(startupLocalOptionLabel(item), startupLocalValue(item)));
    });
    sel.disabled = false;
    var keep = startupLocalChoice && startupLocalModels.find(function (item) {
      return startupLocalValue(item) === startupLocalValue(startupLocalChoice);
    });
    if (!keep) keep = startupLocalTouched ? null : pickStartupLocalDefault(startupLocalModels);
    if (!keep) keep = pickStartupLocalDefault(startupLocalModels);
    setStartupLocalChoice(keep);
  }

  var startupSaveRevision = 0;
  var startupAttempted = false;

  function saveStartupMode(mode) {
    var rev = ++startupSaveRevision;
    var next = validStartupMode(mode);
    var prev = (S.cfg && S.cfg.startup_mode) || "ask";
    setStartupModeValue(next);
    setStartupStatusMessage("正在保存启动方式…", false);
    return api("/api/config", {startup_mode: next}).then(function (res) {
      if (rev !== startupSaveRevision) return;
      if (!res.ok || !res.config) throw new Error(res.error || "请重试。");
      if (startupAttempted || $("startup").hidden) {
        if (S.cfg) S.cfg.startup_mode = res.config.startup_mode;
        setStartupModeValue(res.config.startup_mode || next);
        return;
      }
      S.cfg = res.config;
      setStartupModeValue(S.cfg.startup_mode || "ask");
      var msg = next === "local" ? "已保存：下次启动将自动使用本机模型。"
        : next === "cloud" ? "已保存：下次启动将自动使用云端 API。"
          : "已保存：每次启动时选择运行方式。";
      setStartupStatusMessage(msg, false);
    }).catch(function (e) {
      if (rev !== startupSaveRevision) return;
      if (startupAttempted) {
        if (!$("startup").hidden) setStartupModeValue(prev);
        return;
      }
      setStartupModeValue(prev);
      setStartupStatusMessage("未能保存启动方式：" + e.message, true);
    });
  }

  function windowDesktop() {
    try { return window.desktop || null; } catch (e) { return null; }
  }

  function setWindowMaximized(maximized) {
    var btn = $("btnWinMax");
    if (!btn) return;
    btn.classList.toggle("is-maximized", !!maximized);
    btn.setAttribute("aria-label", maximized ? "还原窗口" : "最大化");
    btn.title = maximized ? "还原窗口" : "最大化";
  }

  function initWindowBar() {
    function control(action) {
      var desktop = windowDesktop();
      if (!desktop || typeof desktop.windowControl !== "function") return;
      try {
        Promise.resolve(desktop.windowControl(action)).then(function (res) {
          if (res && typeof res.maximized === "boolean") setWindowMaximized(res.maximized);
        }).catch(function () {});
      } catch (e) { /* ignore */ }
    }
    $("btnWinMin").onclick = function () { control("minimize"); };
    $("btnWinMax").onclick = function () { control("toggle-maximize"); };
    $("btnWinClose").onclick = function () { control("close"); };
    $("windowBar").addEventListener("dblclick", function (e) {
      if (e.target.closest("button, .window-controls")) return;
      control("toggle-maximize");
    });
    var desktop = windowDesktop();
    if (desktop && typeof desktop.onWindowState === "function") {
      try {
        desktop.onWindowState(function (state) { setWindowMaximized(!!state); });
      } catch (e) { /* ignore */ }
    }
  }

  function exportFileName() {
    var name = (S.file && S.file.name) || "img2prompt";
    name = name.replace(/\.[^.\/\\]+$/, "").replace(/[\\/:*?"<>|\u0000-\u001f]/g, "_").replace(/^\.+|\.+$/g, "").trim();
    if (!name) name = "img2prompt";
    return name.slice(0, 80) + "-prompt.txt";
  }

  function buildPromptExport() {
    var lines = ["看图反推提示词", ""];
    var prompt = $("finalPrompt").value.trim();
    var tags = $("tags").value.trim();
    var negative = $("negative").value.trim();
    var summary = $("summary").textContent.trim();
    lines.push("【最终提示词】", prompt, "");
    if (tags) lines.push("【英文标签】", tags, "");
    if (negative) lines.push("【负向提示词】", negative, "");
    if (summary) lines.push("【画面概述】", summary, "");
    lines.push("---");
    if ($("fileName").textContent.trim()) lines.push("参考图：" + $("fileName").textContent.trim());
    if ($("sizeHint").textContent.trim()) lines.push("图像信息：" + $("sizeHint").textContent.trim());
    if ($("chipText").textContent.trim()) lines.push("模型：" + $("chipText").textContent.trim());
    lines.push("导出时间：" + new Date().toLocaleString("zh-CN"));
    return lines.join("\n") + "\n";
  }

  function exportPrompt() {
    if (activeView() !== "result" || !$("finalPrompt").value.trim()) {
      toast("还没有可导出的提示词");
      return;
    }
    var filename = exportFileName();
    var content = buildPromptExport();
    var desktop = windowDesktop();
    if (desktop && typeof desktop.exportText === "function") {
      Promise.resolve(desktop.exportText({suggestedName: filename, content: content})).then(function (res) {
        if (res && res.canceled) return;
        if (res && res.ok) { toast("提示词已导出"); return; }
        toast("导出失败" + (res && res.error ? "：" + res.error : "，请重试。"));
      }).catch(function () { toast("导出失败，请重试。"); });
      return;
    }
    try {
      var blob = new Blob([content], {type: "text/plain;charset=utf-8"});
      var url = URL.createObjectURL(blob);
      var a = document.createElement("a");
      a.className = "sr-only";
      a.href = url;
      a.download = filename;
      document.body.appendChild(a);
      a.click();
      document.body.removeChild(a);
      setTimeout(function () { URL.revokeObjectURL(url); }, 1000);
      toast("提示词已导出");
    } catch (e) {
      toast("导出失败，请重试。");
    }
  }

  /* ---------------- 事件绑定 ---------------- */
  function bind() {
    $("btnPick").onclick = function () { $("filePicker").click(); };
    $("dropZone").onclick = function () { $("filePicker").click(); };
    $("filePicker").onchange = function (e) {
      if (e.target.files && e.target.files[0]) acceptFile(e.target.files[0]);
      e.target.value = "";
    };

    $("btnRedo").onclick = reAnalyze;

    ["dragenter", "dragover"].forEach(function (ev) {
      $("dropZone").addEventListener(ev, function (e) {
        e.preventDefault();
        e.stopPropagation();
        $("dropZone").classList.add("dragover");
      });
    });
    ["dragleave", "dragend"].forEach(function (ev) {
      $("dropZone").addEventListener(ev, function (e) {
        e.preventDefault();
        $("dropZone").classList.remove("dragover");
      });
    });
    ["drop"].forEach(function (ev) {
      $("dropZone").addEventListener(ev, function (e) {
        e.preventDefault();
        e.stopPropagation();
        $("dropZone").classList.remove("dragover");
        var f = e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files[0];
        if (f) acceptFile(f);
      });
    });
    // 整个窗口都能接住拖进来的文件
    window.addEventListener("dragover", function (e) { e.preventDefault(); });
    window.addEventListener("drop", function (e) {
      e.preventDefault();
      var f = e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files[0];
      if (f) acceptFile(f);
    });

    document.addEventListener("paste", function (e) {
      var items = (e.clipboardData || {}).items || [];
      for (var i = 0; i < items.length; i++) {
        if (items[i].type && items[i].type.indexOf("image/") === 0) {
          var f = items[i].getAsFile();
          if (f) { acceptFile(f); e.preventDefault(); return; }
        }
      }
    });

    $("finalPrompt").addEventListener("input", markEdited);
    $("btnCopy").onclick = function () { copyText($("finalPrompt").value, "提示词已复制"); };
    $("btnCopyTags").onclick = function () { copyText($("tags").value, "标签已复制"); };
    $("btnExport").onclick = exportPrompt;

    $("quickModel").onchange = changeQuickModel;
    $("quickThinking").onchange = changeQuickThinking;
    $("quickTemperature").onchange = function () { return changeQuickParam("temperature"); };
    $("quickMaxTokens").onchange = function () { return changeQuickParam("max_tokens"); };
    $("modelChip").onclick = openSettings;
    $("btnSettings").onclick = openSettings;
    $("settings").addEventListener("click", function (e) {
      if (e.target.closest("[data-close]")) closeSettings();
    });
    $("providerTabs").addEventListener("click", function (e) {
      var b = e.target.closest(".seg");
      if (!b || b.classList.contains("active")) return;
      setTab(b.dataset.provider);
      $("detectResult").hidden = true;
    });
    $("cloudPreset").onchange = function () {
      ++revision;
      var presets = (S.cfg && S.cfg.presets) || {};
      var p = presets[$("cloudPreset").value];
      if (p) {
        if (p.base_url) fillAddress("cloud", p.base_url);
        if (p.model) $("cloudModel").value = p.model;
      }
      updatePresetHint();
      refreshOptions();
      $("detectResult").hidden = true;
    };
    $("btnDetectLocal").onclick = function () { detect("local"); };
    $("btnDetectCloud").onclick = function () { detect("cloud"); };
    $("btnSaveSettings").onclick = saveSettings;

    $("btnScan").onclick = scan;
    $("btnImportModel").onclick = function () { setupLocalFile(); };
    $("rescanLocal").onclick = scanLocal;
    $("btnAddAdapterModel").onclick = setupAdapterModel;
    $("localAdvanced").ontoggle = function () {
      if (!this.open) return;
      ++revision;
      localEdited = true;
      needsChoice = false;
      updateLocalControls();
      refreshOptions();
      $("localList").hidden = true;
      $("localStatus").textContent = "在下方填写服务地址和模型名称，完成后保存。";
    };
    $("settings").addEventListener("input", function (e) {
      if (!e.target.closest(".pane")) return;
      if (e.target.closest("#adapterPanel")) return;
      ++revision;
      $("detectResult").hidden = true;
      if (e.target.closest('[data-pane="local"]')) {
        localEdited = true;
        needsChoice = false;
        updateLocalControls();
        $("localList").hidden = true;
        $("localStatus").textContent = "正在手动设置模型，保存后启用。";
      } else {
        $("scanPanel").hidden = true;
      }
      if (e.target.id === "localBase") $("localKey").value = "";
      if (e.target.id === "cloudBase") {
        $("cloudKey").value = "";
        S.importId = "";
      }
      refreshOptions(250);
    });
    $("btnImportCfg").onclick = importConfigFile;

    document.addEventListener("keydown", function (e) {
      if (!$("modelLoading").hidden) {
        if (e.key === "Tab") {
          e.preventDefault();
          $("modelLoading").focus({preventScroll: true});
        }
        return;
      }
      if (trapSettingsTab(e)) return;
      if (e.key === "Escape" && !$("settings").hidden) closeSettings();
      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "o") {
        e.preventDefault();
        if (!quickPending && !saving && !S.busy) $("filePicker").click();
      }
    });

    document.querySelectorAll("[data-url]").forEach(function (b) {
      b.onclick = function () { api("/api/open_url", { url: b.dataset.url }); };
    });
  }

  /* ---------------- 启动 ---------------- */
  function boot() {
    var local = $("launchLocal"), cloud = $("launchCloud");
    var status = $("startupStatus");
    var startupModeTouched = false;
    initWindowBar();
    // Suppress browser file navigation until the main image handlers take over.
    var gate = new AbortController();
    ["drop", "dragover", "paste", "keydown"].forEach(function (event) {
      window.addEventListener(event, function (e) {
        if (event === "keydown" && !((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "o")) return;
        e.preventDefault();
        e.stopImmediatePropagation();
      }, {capture: true, signal: gate.signal});
    });

    function loadStartupLocalModels() {
      api("/api/scan_local", {}).then(function (res) {
        if (!res || !res.ok) throw new Error((res && res.error) || "读取本机模型失败。");
        return Array.isArray(res.models) ? res.models : [];
      }).then(function (models) {
        startupLocalModels = models.filter(function (item) { return item && item.model && item.base_url; });
        startupLocalScanned = true;
        // 已进入工作区或正在激活：只缓存候选，不改写启动页当前状态，也不触发激活。
        if ($("startup").hidden || (startupAttempted && local.disabled)) return;
        renderStartupLocalOptions();
      }).catch(function () {
        startupLocalModels = [];
        startupLocalScanned = true;
        if ($("startup").hidden || (startupAttempted && local.disabled)) return;
        renderStartupLocalOptions();
      });
    }

    async function activate(provider) {
      if (local.disabled || $("startup").hidden) return;
      startupAttempted = true;
      local.disabled = cloud.disabled = true;
      $("startupMode").disabled = true;
      $("startupLocalModel").disabled = true;
      $("startupSpinner").hidden = false;
      status.classList.remove("error");
      status.textContent = provider === "local" ? "正在加载本机模型，准备就绪后将进入工作区。首次加载可能需要几分钟。" : "正在启用云端 API…";
      try {
        var state = await api("/api/state");
        if (!state.ok) throw new Error(state.error || "无法读取应用状态。");
        var activateBody = {provider: provider};
        if (provider === "local" && startupLocalChoice && startupLocalChoice.base_url && startupLocalChoice.model) {
          activateBody.local = {base_url: startupLocalChoice.base_url, model: startupLocalChoice.model};
        }
        var res = await api("/api/activate-model", activateBody);
        if (!res.ok || !res.config) throw new Error(res.error || "模型未能启用。");
        S.cfg = res.config;
        S.fields = state.fields || [];
      } catch (e) {
        status.classList.add("error");
        status.textContent = "启动失败：" + e.message + "\n请再次选择以重试，或切换到另一种模型。";
        $("startupSpinner").hidden = true;
        local.disabled = cloud.disabled = false;
        $("startupMode").disabled = false;
        if (startupLocalScanned) renderStartupLocalOptions();
        else $("startupLocalModel").disabled = true;
        (provider === "local" ? local : cloud).focus();
        return;
      }

      bind();
      updateChip(null);
      refreshQuickControls();
      gate.abort();
      $("startup").hidden = true;
      $("workspace").inert = false;
      $("workspace").hidden = false;
        document.body.dataset.ready = "1";
      var debugOpen = new URLSearchParams(location.search).get("open");
      var slot = S.cfg.cloud || {};
      if (debugOpen || (provider === "cloud" && (!slot.base_url || !slot.model || (!slot.has_key && slot.preset !== "custom")))) {
        openSettings();
        $("settings").querySelector(".seg.active").focus();
        if (debugOpen && debugOpen.includes("scan") && provider === "cloud") scan();
      } else {
        $("btnPick").focus();
      }
    }
    // 先同步绑定点击：token 还没取回来时点击也会排队，等 tokenReady 后再激活。
    local.onclick = function () { tokenReady.then(function () { activate("local"); }); };
    cloud.onclick = function () { tokenReady.then(function () { activate("cloud"); }); };
    $("startupLocalModel").onchange = function () {
      var value = this.value;
      var item = startupLocalModels.find(function (model) { return startupLocalValue(model) === value; });
      if (!item) return;
      startupLocalTouched = true;
      setStartupLocalChoice(item);
    };
    $("startupMode").onchange = function () {
      startupModeTouched = true;
      if (local.disabled) {
        setStartupModeValue((S.cfg && S.cfg.startup_mode) || "ask");
        return;
      }
      var mode = $("startupMode").value;
      tokenReady.then(function () { saveStartupMode(mode); });
    };
    tokenReady.then(function () {
      ping();
      setInterval(ping, 3000);
      api("/api/state").then(function (state) {
        if (!state || !state.ok || !state.config) return;
        if (startupModeTouched || startupAttempted || $("startup").hidden) return;
        S.cfg = state.config;
        S.fields = state.fields || [];
        setStartupModeValue(S.cfg.startup_mode || "ask");
        if (startupLocalScanned && !startupLocalTouched && startupLocalModels.length) {
          setStartupLocalChoice(pickStartupLocalDefault(startupLocalModels));
        }
        var mode = S.cfg.startup_mode;
        if ((mode === "local" || mode === "cloud") && !$("startup").hidden && !local.disabled) {
          activate(mode);
        }
      }).catch(function () {});
      loadStartupLocalModels();
    });
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", boot);
  } else {
    boot();
  }
})();
