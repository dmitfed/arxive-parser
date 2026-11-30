"use strict";

(() => {
  const byId = (id) => document.getElementById(id);
  const elements = {
    form: byId("search-form"), criteria: byId("criteria-fields"), keywords: byId("keywords"),
    fields: byId("fields"), dateType: byId("date-type"), dateFrom: byId("date-from"),
    dateTo: byId("date-to"), maxResults: byId("max-results"), output: byId("output-dir"),
    formError: byId("form-error"), searchButton: byId("search-button"),
    jobStatus: byId("job-status"), jobMessage: byId("job-message"),
    cancel: byId("cancel-job"), retryJob: byId("retry-job"), progressArea: byId("progress-area"),
    progress: byId("job-progress"), progressLabel: byId("job-progress-label"),
    empty: byId("empty-state"), content: byId("result-content"),
    subtitle: byId("results-subtitle"), count: byId("result-count"),
    warning: byId("search-warning"), staleWarning: byId("stale-warning"),
    download: byId("download-button"), downloadSummary: byId("download-summary"),
    papers: byId("papers-list"), shownCount: byId("shown-count"), more: byId("show-more"),
    history: byId("history-section"), historyList: byId("history-list"),
    refreshHistory: byId("refresh-history"),
    subjectSelection: byId("subjects-selection"), subjectSelected: byId("subjects-selected"),
    subjectReset: byId("subjects-reset"), subjectFilter: byId("subjects-filter"),
    subjectStatus: byId("subjects-status"), subjectError: byId("subjects-error"), subjectRetry: byId("subjects-retry"),
    subjectList: byId("subjects-list"),
  };

  const storageKeys = {
    active: "arxiv.activeJob", searchJob: "arxiv.lastSearchJob", searchId: "arxiv.lastSearchId",
    criteria: "arxiv.lastSearchCriteria", output: "arxiv.outputDirectory", subjects: "arxiv.selectedSubjects",
  };
  const pageSize = 25;
  let result = null;
  let resultStale = false;
  let shownPapers = 0;
  let activeJob = null;
  let startingJob = false;
  let cancelling = false;
  let selectedSubjects = new Set();
  let subjectGroups = [];
  let subjectNames = new Map();
  let groupButtons = [];
  let subjectsLoading = false;
  // Tracks user edits, even before an asynchronously restored result exists.
  let criteriaRevision = 0;
  let resultGeneration = 0;

  // Storage is optional: browsers in private modes can deny access to it.
  function readStorage(key) {
    try { return window.localStorage.getItem(key); } catch (_) { return null; }
  }
  function writeStorage(key, value) {
    try { window.localStorage.setItem(key, value); } catch (_) { /* The current session still works. */ }
  }
  function removeStorage(key) {
    try { window.localStorage.removeItem(key); } catch (_) { /* Nothing else to do. */ }
  }
  function readJsonStorage(key) {
    try { return JSON.parse(readStorage(key)); } catch (_) { return null; }
  }

  function readableError(data, status) {
    const detail = data && (data.detail || data.error || data.message);
    const fields = { keywords: "Ключевые слова", fields: "Область поиска", match: "Условие поиска", categories: "Темы arXiv", date_from: "Начальная дата", date_to: "Конечная дата", date_type: "Тип даты", max_results: "Максимум статей", output_dir: "Папка для PDF", search_id: "Результат поиска" };
    if (typeof detail === "string" && detail.trim()) {
      return detail.replace(/^([a-z_]+)(?:\.\d+)?:/, (prefix, field) => fields[field] ? `${fields[field]}:` : prefix);
    }
    if (Array.isArray(detail)) {
      const errors = { missing: "поле обязательно для заполнения", int_parsing: "укажите целое число", int_type: "укажите целое число", greater_than_equal: "значение меньше допустимого", greater_than: "значение меньше допустимого", string_too_short: "значение слишком короткое", date_from_datetime_parsing: "укажите корректную дату", date_parsing: "укажите корректную дату" };
      const messages = detail.map((item) => {
        if (typeof item === "string") return item;
        if (item && typeof item.msg === "string") {
          const field = Array.isArray(item.loc) ? item.loc.filter((part) => part !== "body").map((part) => fields[part] || part).join(" → ") : "";
          const message = errors[item.type] || item.msg;
          return field ? `${field}: ${message}` : message;
        }
        return "";
      }).filter(Boolean);
      if (messages.length) return messages.join("; ");
    }
    if (detail && typeof detail === "object" && typeof detail.message === "string") return detail.message;
    return status === 422 ? "Проверьте правильность введённых данных." : `Ошибка сервера (HTTP ${status}).`;
  }

  async function request(path, body) {
    let response;
    try {
      response = await fetch(path, body === undefined ? { method: "GET" } : {
        method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
      });
    } catch (_) {
      throw new Error("Не удалось связаться с приложением. Проверьте, что оно запущено.");
    }
    let data = null;
    try { data = await response.json(); } catch (_) { /* A proxy or server error may not be JSON. */ }
    if (!response.ok) {
      const error = new Error(readableError(data, response.status));
      error.status = response.status;
      throw error;
    }
    if (!data || typeof data !== "object") throw new Error("Сервер вернул некорректный ответ.");
    return data;
  }

  function formError(message, focusTarget) {
    elements.formError.textContent = message || "";
    elements.formError.hidden = !message;
    if (message && focusTarget) focusTarget.focus();
  }

  function subjectCodes(value) {
    if (!Array.isArray(value)) return [];
    return [...new Set(value.filter((code) => typeof code === "string" && code.trim()).map((code) => code.trim()))];
  }

  function sameSubjects(left, right) {
    const a = new Set(subjectCodes(left));
    const b = new Set(subjectCodes(right));
    return a.size === b.size && [...a].every((code) => b.has(code));
  }

  function renderSelectedSubjects() {
    const count = selectedSubjects.size;
    elements.subjectSelection.textContent = count ? `Выбрано тем: ${count}` : "Все темы";
    elements.subjectReset.disabled = count === 0;
    elements.subjectSelected.hidden = count === 0;
    elements.subjectSelected.replaceChildren();
    for (const code of selectedSubjects) {
      const name = subjectNames.get(code);
      elements.subjectSelected.append(textElement("li", "subject-chip", name ? `${code} · ${name}` : code));
    }
  }

  function syncSubjectControls() {
    for (const input of elements.subjectList.querySelectorAll("input[data-subject-code]")) {
      input.checked = selectedSubjects.has(input.dataset.subjectCode);
    }
    for (const { button, group } of groupButtons) {
      const allSelected = group.subjects.every((subject) => selectedSubjects.has(subject.code));
      button.textContent = allSelected ? "Снять всю группу" : "Выбрать всю группу";
      button.setAttribute("aria-label", `${allSelected ? "Снять все темы раздела" : "Выбрать все темы раздела"} ${group.name}`);
    }
  }

  function setSelectedSubjects(codes, persist = true) {
    selectedSubjects = new Set(subjectCodes(codes));
    if (persist) {
      criteriaRevision += 1;
      writeStorage(storageKeys.subjects, JSON.stringify([...selectedSubjects]));
    }
    renderSelectedSubjects();
    syncSubjectControls();
  }

  function changeSelectedSubjects(codes) {
    if (busy()) return;
    const previous = [...selectedSubjects];
    setSelectedSubjects(codes);
    if (!sameSubjects(previous, [...selectedSubjects])) markResultStale();
  }

  function renderSubjectGroups() {
    const query = elements.subjectFilter.value.trim().toLocaleLowerCase();
    elements.subjectList.replaceChildren();
    groupButtons = [];
    let visibleGroups = 0;
    for (const group of subjectGroups) {
      const matchesGroup = group.name.toLocaleLowerCase().includes(query);
      const visible = group.subjects.filter((subject) => matchesGroup || `${subject.code} ${subject.name}`.toLocaleLowerCase().includes(query));
      if (!visible.length) continue;
      visibleGroups += 1;
      const section = document.createElement("section");
      section.className = "subject-group";
      const heading = document.createElement("div");
      heading.className = "subject-group-heading";
      heading.append(textElement("h3", "subject-group-name", group.name));
      const toggle = textElement("button", "subject-group-action", "Выбрать всю группу");
      toggle.type = "button";
      toggle.addEventListener("click", () => {
        const next = new Set(selectedSubjects);
        const allSelected = group.subjects.every((subject) => next.has(subject.code));
        for (const subject of group.subjects) {
          if (allSelected) next.delete(subject.code);
          else next.add(subject.code);
        }
        changeSelectedSubjects([...next]);
      });
      groupButtons.push({ button: toggle, group });
      heading.append(toggle);
      section.append(heading);
      for (const subject of visible) {
        const label = document.createElement("label");
        label.className = "subject-option";
        const input = document.createElement("input");
        input.type = "checkbox";
        input.dataset.subjectCode = subject.code;
        input.checked = selectedSubjects.has(subject.code);
        input.addEventListener("change", () => {
          const next = new Set(selectedSubjects);
          if (input.checked) next.add(subject.code);
          else next.delete(subject.code);
          changeSelectedSubjects([...next]);
        });
        const description = document.createElement("span");
        description.className = "subject-option-text";
        description.append(textElement("span", "subject-option-code", subject.code));
        description.append(document.createTextNode(` · ${subject.name}`));
        label.append(input, description);
        section.append(label);
      }
      elements.subjectList.append(section);
    }
    elements.subjectStatus.hidden = visibleGroups > 0;
    if (!visibleGroups) {
      elements.subjectStatus.textContent = "Ничего не найдено. Попробуйте другой код или название.";
      elements.subjectStatus.classList.remove("is-error");
    }
    syncSubjectControls();
  }

  async function loadSubjects() {
    if (subjectsLoading) return;
    subjectsLoading = true;
    elements.subjectRetry.disabled = true;
    elements.subjectStatus.hidden = false;
    elements.subjectStatus.textContent = "Загружаем список тем…";
    elements.subjectStatus.classList.remove("is-error");
    try {
      const data = await request("/api/subjects");
      if (!Array.isArray(data.groups)) throw new Error("Некорректный список тем.");
      const groups = data.groups.filter((group) => group && typeof group.name === "string" && Array.isArray(group.subjects)).map((group) => ({
        name: group.name,
        subjects: group.subjects.filter((subject) => subject && typeof subject.code === "string" && subject.code.trim() && typeof subject.name === "string").map((subject) => ({ code: subject.code, name: subject.name })),
      })).filter((group) => group.subjects.length);
      if (!groups.length) throw new Error("Список тем пуст.");
      subjectGroups = groups;
      subjectNames = new Map();
      for (const group of groups) for (const subject of group.subjects) subjectNames.set(subject.code, subject.name);
      elements.subjectRetry.hidden = true;
      elements.subjectError.hidden = true;
      renderSelectedSubjects();
      renderSubjectGroups();
    } catch (_) {
      elements.subjectStatus.hidden = false;
      elements.subjectStatus.classList.add("is-error");
      elements.subjectStatus.textContent = "Список тем недоступен.";
      elements.subjectError.textContent = "Не удалось загрузить список тем. Ранее выбранные темы сохранены.";
      elements.subjectError.hidden = false;
      elements.subjectRetry.hidden = false;
      renderSelectedSubjects();
    } finally {
      subjectsLoading = false;
      elements.subjectRetry.disabled = false;
    }
  }

  function busy() { return startingJob || activeJob !== null; }
  function updateControls() {
    const locked = busy();
    elements.criteria.disabled = locked;
    elements.output.disabled = locked;
    elements.searchButton.disabled = locked;
    elements.download.disabled = locked || !result || resultStale || !Array.isArray(result.papers) || !result.papers.length;
    elements.cancel.hidden = !activeJob;
    elements.cancel.disabled = cancelling;
    elements.cancel.textContent = cancelling ? "Останавливаем…" : "Остановить";
    elements.refreshHistory.disabled = locked;
    for (const button of elements.historyList.querySelectorAll("button")) button.disabled = locked;
  }

  function showJob(message, state = "running") {
    elements.jobStatus.hidden = false;
    elements.jobStatus.classList.toggle("is-terminal", state !== "running");
    elements.jobStatus.classList.toggle("is-error", state === "error");
    elements.jobMessage.textContent = message;
    if (state !== "running") elements.progressArea.hidden = true;
  }

  function updateJob(job) {
    const names = { search: "Поиск", download: "Загрузка" };
    const fallback = job.status === "pending" ? `${names[job.kind] || "Задание"} в очереди…` : `${names[job.kind] || "Задание"} выполняется…`;
    showJob(job.message || fallback);
    const progress = job.progress;
    if (progress && Number.isFinite(Number(progress.done))) {
      const done = Math.max(0, Number(progress.done));
      const hasTotal = progress.total !== null && progress.total !== undefined && Number.isFinite(Number(progress.total));
      elements.progressArea.hidden = false;
      if (hasTotal) {
        const total = Math.max(0, Number(progress.total));
        elements.progress.max = Math.max(total, 1);
        elements.progress.value = Math.min(done, elements.progress.max);
        elements.progressLabel.textContent = `${done} из ${total}`;
      } else {
        elements.progress.removeAttribute("value");
        elements.progressLabel.textContent = `Обработано: ${done}`;
      }
    } else {
      elements.progressArea.hidden = true;
    }
  }

  function collectCriteria() {
    const keywords = elements.keywords.value.split(/\r?\n/).map((word) => word.trim()).filter(Boolean);
    if (!keywords.length) { formError("Введите хотя бы одно ключевое слово или фразу.", elements.keywords); return null; }
    if (keywords.length > 30) { formError("Можно указать не более 30 слов и фраз.", elements.keywords); return null; }
    if (keywords.some((word) => word.length > 200)) { formError("Каждое слово или фраза должны содержать не более 200 символов.", elements.keywords); return null; }
    if (!elements.dateFrom.value) { formError("Укажите начальную дату периода.", elements.dateFrom); return null; }
    if (!elements.dateTo.value) { formError("Укажите конечную дату периода.", elements.dateTo); return null; }
    if (elements.dateFrom.value > elements.dateTo.value) { formError("Начальная дата не может быть позже конечной.", elements.dateFrom); return null; }
    const limitText = elements.maxResults.value.trim();
    const limit = limitText ? Number(limitText) : null;
    if (limit !== null && (!Number.isSafeInteger(limit) || limit < 1 || limit > 1000000)) {
      formError("Максимальное количество статей должно быть целым числом от 1 до 1 000 000.", elements.maxResults);
      return null;
    }
    const selectedMatch = elements.form.querySelector('input[name="match"]:checked');
    return {
      keywords, fields: elements.fields.value.split(","), match: selectedMatch ? selectedMatch.value : "any",
      date_from: elements.dateFrom.value, date_to: elements.dateTo.value,
      date_type: elements.dateType.value, max_results: limit, categories: [...selectedSubjects],
    };
  }

  function validCriteria(criteria) {
    return Boolean(criteria && Array.isArray(criteria.keywords) && Array.isArray(criteria.fields));
  }

  function displayedCriteriaMatch(criteria) {
    if (!validCriteria(criteria)) return false;
    const keywords = elements.keywords.value.split(/\r?\n/).map((word) => word.trim()).filter(Boolean);
    const selectedMatch = elements.form.querySelector('input[name="match"]:checked');
    const limitText = elements.maxResults.value.trim();
    const limit = limitText ? Number(limitText) : null;
    return keywords.length === criteria.keywords.length
      && keywords.every((keyword, index) => keyword === criteria.keywords[index])
      && sameSubjects(elements.fields.value.split(","), criteria.fields)
      && (selectedMatch ? selectedMatch.value : "any") === criteria.match
      && elements.dateFrom.value === criteria.date_from
      && elements.dateTo.value === criteria.date_to
      && elements.dateType.value === criteria.date_type
      && limit === (criteria.max_results ?? null)
      && sameSubjects([...selectedSubjects], criteria.categories || []);
  }

  function restoreCriteria(criteria, persistSubjects = true) {
    if (!validCriteria(criteria)) return false;
    elements.keywords.value = criteria.keywords.join("\n");
    const fieldValue = criteria.fields.join(",");
    if (Array.from(elements.fields.options).some((option) => option.value === fieldValue)) elements.fields.value = fieldValue;
    const radioValue = criteria.match === "all" ? "all" : "any";
    const radio = elements.form.querySelector(`input[name="match"][value="${radioValue}"]`);
    if (radio) radio.checked = true;
    if (criteria.date_type === "submitted" || criteria.date_type === "updated") elements.dateType.value = criteria.date_type;
    elements.dateFrom.value = criteria.date_from || "";
    elements.dateTo.value = criteria.date_to || "";
    elements.maxResults.value = criteria.max_results === null || criteria.max_results === undefined ? "" : String(criteria.max_results);
    setSelectedSubjects(criteria.categories || [], persistSubjects);
    return true;
  }

  function clearResult() {
    result = null;
    resultStale = false;
    shownPapers = 0;
    elements.content.hidden = true;
    elements.empty.hidden = false;
    elements.count.hidden = true;
    elements.papers.replaceChildren();
    elements.warning.hidden = true;
    elements.staleWarning.hidden = true;
    elements.downloadSummary.hidden = true;
    elements.subtitle.textContent = "Ваша подборка появится здесь";
    updateControls();
  }

  function displayDate(value) {
    if (!value) return "не указана";
    const date = new Date(value);
    if (Number.isNaN(date.getTime())) return String(value);
    return new Intl.DateTimeFormat("ru-RU", { day: "2-digit", month: "2-digit", year: "numeric", timeZone: "UTC" }).format(date);
  }

  function arxivUrl(value) {
    try {
      const url = new URL(value);
      if (!["http:", "https:"].includes(url.protocol)) return null;
      if (!["arxiv.org", "export.arxiv.org"].includes(url.hostname.toLowerCase())) return null;
      url.protocol = "https:";
      return url.href;
    } catch (_) { return null; }
  }

  function textElement(tag, className, text) {
    const element = document.createElement(tag);
    if (className) element.className = className;
    element.textContent = text;
    return element;
  }

  function paperElement(paper) {
    const article = document.createElement("article");
    article.className = "paper-item";
    const url = arxivUrl(paper.abs_url);
    const title = textElement(url ? "a" : "span", "paper-title", paper.title || "Без названия");
    if (url) { title.href = url; title.target = "_blank"; title.rel = "noopener noreferrer"; }
    article.append(title);
    const authors = Array.isArray(paper.authors) && paper.authors.length ? paper.authors.join(", ") : "Авторы не указаны";
    article.append(textElement("p", "paper-authors", authors));
    const meta = document.createElement("div");
    meta.className = "paper-meta";
    meta.append(textElement("span", "paper-id", `arXiv: ${paper.arxiv_id || "—"}${paper.version || ""}`));
    meta.append(textElement("span", "", `Подана: ${displayDate(paper.published)}`));
    meta.append(textElement("span", "", `Обновлена: ${displayDate(paper.updated)}`));
    article.append(meta);
    if (paper.summary) {
      const details = document.createElement("details");
      details.className = "paper-abstract";
      details.append(textElement("summary", "", "Аннотация"));
      details.append(textElement("p", "", paper.summary));
      article.append(details);
    }
    return article;
  }

  function showMore() {
    if (!result || !Array.isArray(result.papers)) return;
    const next = Math.min(shownPapers + pageSize, result.papers.length);
    const fragment = document.createDocumentFragment();
    for (let index = shownPapers; index < next; index += 1) fragment.append(paperElement(result.papers[index]));
    elements.papers.append(fragment);
    shownPapers = next;
    elements.shownCount.textContent = `Показано ${shownPapers} из ${result.papers.length}`;
    elements.more.hidden = shownPapers >= result.papers.length;
  }

  function renderResult(searchResult, fromHistory = false) {
    if (!searchResult || !searchResult.search_id || !Array.isArray(searchResult.papers)) {
      showJob("Результат поиска не содержит списка статей.", "error");
      return false;
    }
    result = searchResult;
    resultStale = false;
    shownPapers = 0;
    elements.papers.replaceChildren();
    elements.downloadSummary.hidden = true;
    elements.empty.hidden = true;
    elements.content.hidden = false;
    elements.count.hidden = false;
    elements.count.textContent = `В подборке: ${result.papers.length}`;
    const total = Number.isFinite(Number(result.total)) ? Number(result.total) : result.papers.length;
    elements.subtitle.textContent = `Найдено: ${total} · В подборке: ${result.papers.length}`;
    elements.warning.hidden = !(result.warning || result.truncated);
    elements.warning.textContent = result.warning || (result.truncated ? "Выдача ограничена. Уточните запрос или период для получения остальных результатов." : "");
    elements.staleWarning.hidden = !fromHistory;
    elements.staleWarning.textContent = fromHistory ? "Открыта подборка из истории; текущие настройки поиска могут отличаться." : "Параметры поиска изменились. Запустите поиск снова, чтобы обновить подборку.";
    if (result.papers.length) {
      showMore();
    } else {
      elements.papers.append(textElement("p", "paper-authors", "Подходящих статей не найдено. Попробуйте изменить ключевые слова или период."));
      elements.shownCount.textContent = "Показано 0 из 0";
      elements.more.hidden = true;
    }
    updateControls();
    return true;
  }

  function renderDownloadSummary(summary, cancelled, failed = false) {
    elements.downloadSummary.replaceChildren();
    elements.downloadSummary.hidden = false;
    elements.downloadSummary.classList.remove("is-error");
    if (!summary) {
      elements.downloadSummary.append(textElement("p", "", cancelled ? "Загрузка остановлена. Её можно запустить повторно." : "Задание завершено, но отчёт не получен."));
      return;
    }
    const label = failed ? "Итоги загрузки." : cancelled ? "Загрузка остановлена." : "Загрузка завершена.";
    elements.downloadSummary.append(textElement("p", "", `${label} Скачано: ${summary.downloaded || 0}; пропущено: ${summary.skipped || 0}; ошибок: ${summary.failed || 0}.`));
    if (summary.report_path) elements.downloadSummary.append(textElement("p", "", `Отчёт: ${summary.report_path}`));
    if (Array.isArray(summary.new_versions) && summary.new_versions.length) {
      elements.downloadSummary.append(textElement("p", "", "Для пропущенных статей доступны другие версии:"));
      const list = document.createElement("ul");
      for (const item of summary.new_versions) {
        if (!item || typeof item !== "object") continue;
        const message = `${item.arxiv_id || "Статья"}: сохранена ${item.saved || "неизвестная версия"}, доступна ${item.available || "другая версия"}.`;
        list.append(textElement("li", "", message));
      }
      elements.downloadSummary.append(list);
    }
    if (Array.isArray(summary.failures) && summary.failures.length) {
      elements.downloadSummary.classList.add("is-error");
      const list = document.createElement("ul");
      for (const failure of summary.failures) {
        const message = typeof failure === "string" ? failure : `${failure.arxiv_id || "Статья"}: ${failure.error || "ошибка загрузки"}`;
        list.append(textElement("li", "", message));
      }
      elements.downloadSummary.append(list);
    }
  }

  const pause = (milliseconds) => new Promise((resolve) => window.setTimeout(resolve, milliseconds));

  async function refreshHistory() {
    try {
      const data = await request("/api/jobs");
      if (!Array.isArray(data.jobs)) return;
      elements.history.hidden = false;
      elements.historyList.replaceChildren();
      if (!data.jobs.length) {
        elements.historyList.append(textElement("p", "field-hint", "Заданий пока нет."));
        return;
      }
      const statusLabels = { pending: "в очереди", running: "выполняется", completed: "завершено", failed: "ошибка", cancelled: "остановлено" };
      for (const job of data.jobs.slice(0, 10)) {
        if (!job || !job.id) continue;
        const row = document.createElement("div");
        row.className = "history-item";
        const info = document.createElement("p");
        info.append(textElement("strong", "", job.kind === "download" ? "Загрузка" : "Поиск"));
        info.append(document.createTextNode(` · ${statusLabels[job.status] || job.status || "—"}`));
        if (job.message) { info.append(document.createElement("br")); info.append(textElement("span", "", job.message)); }
        row.append(info);
        const canOpen = job.kind === "search" && job.status === "completed";
        const canFollow = job.status === "pending" || job.status === "running";
        if (canOpen || canFollow) {
          const button = textElement("button", "button button-outline", canOpen ? "Открыть" : "Наблюдать");
          button.type = "button";
          button.disabled = busy();
          button.addEventListener("click", () => openHistoryJob(job.id));
          row.append(button);
        }
        elements.historyList.append(row);
      }
    } catch (_) {
      // History is optional; a failed request must not prevent a search.
    }
  }

  async function openHistoryJob(id) {
    if (busy()) return;
    const generation = ++resultGeneration;
    const initialRevision = criteriaRevision;
    try {
      const job = await request(`/api/jobs/${encodeURIComponent(id)}`);
      if (generation !== resultGeneration) return;
      if (job.status === "pending" || job.status === "running") {
        await monitorJob(job.id, job.kind, initialRevision);
      } else if (job.kind === "search" && job.status === "completed") {
        const sameSearch = readStorage(storageKeys.searchJob) === String(job.id);
        const criteria = job.result && job.result.criteria ? job.result.criteria : (sameSearch ? readJsonStorage(storageKeys.criteria) : null);
        const changed = criteriaRevision !== initialRevision;
        const known = validCriteria(criteria);
        if (known && !changed) restoreCriteria(criteria);
        if (renderResult(job.result, !known)) {
          writeStorage(storageKeys.searchJob, String(job.id));
          writeStorage(storageKeys.searchId, String(job.result.search_id));
          if (known) writeStorage(storageKeys.criteria, JSON.stringify(criteria));
          else removeStorage(storageKeys.criteria);
          if (changed || (known && !displayedCriteriaMatch(criteria))) markResultStale();
          showJob("Открыта сохранённая подборка.", "done");
        }
      }
    } catch (error) { if (generation === resultGeneration) showJob(error.message, "error"); }
  }

  async function monitorJob(id, kind, initialRevision = criteriaRevision) {
    activeJob = { id: String(id), kind, criteriaRevision: initialRevision };
    writeStorage(storageKeys.active, JSON.stringify({ id: String(id), kind }));
    cancelling = false;
    elements.retryJob.hidden = true;
    updateControls();
    let terminal = false;
    try {
      while (true) {
        const job = await request(`/api/jobs/${encodeURIComponent(id)}`);
        if (!["completed", "failed", "cancelled"].includes(job.status)) {
          updateJob(job);
          await pause(1400);
          continue;
        }
        terminal = true;
        if (job.status === "failed") {
          showJob(job.error || job.message || "Не удалось выполнить задание.", "error");
          if (kind === "download" && job.result) renderDownloadSummary(job.result, false, true);
        } else if (job.status === "cancelled") {
          showJob(job.message || "Задание остановлено.", "done");
          if (kind === "download") renderDownloadSummary(job.result, true);
        } else if (kind === "search") {
          const changed = criteriaRevision !== initialRevision;
          if (job.result && validCriteria(job.result.criteria)) {
            if (!changed) restoreCriteria(job.result.criteria);
            writeStorage(storageKeys.criteria, JSON.stringify(job.result.criteria));
          }
          if (renderResult(job.result)) {
            writeStorage(storageKeys.searchJob, String(job.id));
            writeStorage(storageKeys.searchId, String(job.result.search_id));
            if (changed || (validCriteria(job.result.criteria) && !displayedCriteriaMatch(job.result.criteria))) markResultStale();
            showJob(job.message || "Поиск завершён.", "done");
          }
        } else {
          renderDownloadSummary(job.result, false);
          showJob(job.message || "Загрузка завершена.", "done");
        }
        break;
      }
    } catch (error) {
      if (error.status === 404) {
        terminal = true;
        showJob("Задание больше не найдено. Начните поиск или загрузку заново.", "error");
      } else {
        showJob(`${error.message} Наблюдение можно повторить.`, "error");
        elements.retryJob.hidden = false;
      }
    } finally {
      if (terminal) {
        removeStorage(storageKeys.active);
        activeJob = null;
        elements.retryJob.hidden = true;
      }
      cancelling = false;
      updateControls();
      refreshHistory();
    }
  }

  elements.form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (busy()) return;
    formError("");
    const criteria = collectCriteria();
    if (!criteria) return;
    resultGeneration += 1;
    startingJob = true;
    clearResult();
    updateControls();
    showJob("Подготовка поиска…");
    try {
      const data = await request("/api/search", criteria);
      if (!data.job_id) throw new Error("Сервер не вернул идентификатор задания.");
      writeStorage(storageKeys.criteria, JSON.stringify(criteria));
      removeStorage(storageKeys.searchJob);
      removeStorage(storageKeys.searchId);
      startingJob = false;
      await monitorJob(data.job_id, "search");
    } catch (error) {
      showJob(error.message, "error");
    } finally {
      startingJob = false;
      updateControls();
    }
  });

  elements.download.addEventListener("click", async () => {
    if (busy() || !result || resultStale) return;
    formError("");
    const outputDir = elements.output.value.trim();
    if (!outputDir) { formError("Укажите папку для сохранения PDF.", elements.output); return; }
    writeStorage(storageKeys.output, outputDir);
    startingJob = true;
    updateControls();
    elements.downloadSummary.hidden = true;
    showJob("Подготовка загрузки…");
    try {
      const data = await request("/api/download", { search_id: result.search_id, output_dir: outputDir });
      if (!data.job_id) throw new Error("Сервер не вернул идентификатор задания.");
      startingJob = false;
      await monitorJob(data.job_id, "download");
    } catch (error) {
      showJob(error.message, "error");
    } finally {
      startingJob = false;
      updateControls();
    }
  });

  elements.cancel.addEventListener("click", async () => {
    if (!activeJob || cancelling) return;
    cancelling = true;
    updateControls();
    try { await request(`/api/jobs/${encodeURIComponent(activeJob.id)}/cancel`, {}); }
    catch (error) { cancelling = false; formError(error.message); updateControls(); }
  });

  elements.retryJob.addEventListener("click", () => {
    if (!activeJob) return;
    monitorJob(activeJob.id, activeJob.kind, activeJob.criteriaRevision);
  });

  function markResultStale() {
    if (!result || resultStale) return;
    resultStale = true;
    elements.staleWarning.textContent = "Параметры поиска изменились. Запустите поиск снова, чтобы обновить подборку.";
    elements.staleWarning.hidden = false;
    updateControls();
  }
  function criteriaChanged(event) {
    if (event.target === elements.subjectFilter) return;
    criteriaRevision += 1;
    markResultStale();
  }
  elements.criteria.addEventListener("input", criteriaChanged);
  elements.criteria.addEventListener("change", criteriaChanged);
  elements.subjectFilter.addEventListener("input", () => { if (subjectGroups.length) renderSubjectGroups(); });
  elements.subjectReset.addEventListener("click", () => changeSelectedSubjects([]));
  elements.subjectRetry.addEventListener("click", loadSubjects);
  elements.output.addEventListener("change", () => writeStorage(storageKeys.output, elements.output.value));
  elements.more.addEventListener("click", showMore);
  elements.refreshHistory.addEventListener("click", refreshHistory);

  async function restore() {
    const savedCriteria = readJsonStorage(storageKeys.criteria);
    const savedSubjects = readJsonStorage(storageKeys.subjects);
    restoreCriteria(savedCriteria, false);
    if (Array.isArray(savedSubjects)) setSelectedSubjects(savedSubjects, false);
    else renderSelectedSubjects();
    const initialCriteriaRevision = criteriaRevision;
    const initialResultGeneration = resultGeneration;
    loadSubjects();
    elements.output.value = readStorage(storageKeys.output) || "";
    const savedActive = readJsonStorage(storageKeys.active);
    const savedSearch = readStorage(storageKeys.searchJob);
    if (savedSearch && (!savedActive || savedActive.kind !== "search")) {
      try {
        const previous = await request(`/api/jobs/${encodeURIComponent(savedSearch)}`);
        if (resultGeneration !== initialResultGeneration) {
          // A user-initiated search or history action now owns the results area.
        } else if (previous.status === "completed" && previous.kind === "search") {
          const previousCriteria = previous.result && previous.result.criteria ? previous.result.criteria : savedCriteria;
          const changed = criteriaRevision !== initialCriteriaRevision;
          if (!savedCriteria && previousCriteria && !changed) {
            restoreCriteria(previousCriteria, false);
            if (Array.isArray(savedSubjects)) setSelectedSubjects(savedSubjects, false);
          }
          if (renderResult(previous.result, !previousCriteria) && (changed || (validCriteria(previousCriteria) && !displayedCriteriaMatch(previousCriteria)))) markResultStale();
        }
        else { removeStorage(storageKeys.searchJob); removeStorage(storageKeys.searchId); }
      } catch (_) { /* Keep the id so the user can retry after a temporary connection problem. */ }
    }
    refreshHistory();
    if (resultGeneration === initialResultGeneration && !busy() && savedActive && savedActive.id && ["search", "download"].includes(savedActive.kind)) {
      await monitorJob(savedActive.id, savedActive.kind);
    } else {
      updateControls();
    }
  }

  restore();
})();
