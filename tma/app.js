let telegram = window.Telegram?.WebApp || null;

function refreshTelegramWebApp() {
  telegram = window.Telegram?.WebApp || telegram || null;
  return telegram;
}

const DEFAULT_START_OFFSET_MINUTES = 5;
const HOURLY_DATE_ERROR = "Выбери сегодня или более позднюю дату.";
const THEME_STORAGE_KEY = "telegram-reminder-theme";
const DARK_THEME_MEDIA_QUERY = "(prefers-color-scheme: dark)";
const TELEGRAM_INIT_DATA_QUERY_PARAM = "tgWebAppData";
const SUPPORTED_THEMES = new Set(["dark", "light"]);
const REMINDER_KIND_TEXT = "text";
const REMINDER_KIND_WEATHER = "weather";
const YEARLY_DATE_REFERENCE_YEAR = 2000;
const LAST_DAY_OF_MONTH = 0;
const API_REQUEST_TIMEOUT_MS = 20000;
const DEFAULT_REMINDER_TEXT_MAX_LENGTH = 500;
const DEFAULT_WEATHER_REMINDER_TEXT_MAX_LENGTH = 600;
const DEFAULT_WEATHER_LOCATION_MAX_LENGTH = 100;
const DEFAULT_WEATHER_LOCATION_MAX_COUNT = 5;
const DELETE_CONFIRMATION_EXCERPT_MAX_LENGTH = 80;
const CARD_EXCERPT_MAX_LENGTH = 150;
const EDIT_CONFLICT_RECOVERED_MESSAGE =
  "Напоминание уже изменили. Твои правки пока в форме. При сохранении они заменят последние изменения.";

const YEARLY_MONTHS = [
  { value: 1, label: "Январь" },
  { value: 2, label: "Февраль" },
  { value: 3, label: "Март" },
  { value: 4, label: "Апрель" },
  { value: 5, label: "Май" },
  { value: 6, label: "Июнь" },
  { value: 7, label: "Июль" },
  { value: 8, label: "Август" },
  { value: 9, label: "Сентябрь" },
  { value: 10, label: "Октябрь" },
  { value: 11, label: "Ноябрь" },
  { value: 12, label: "Декабрь" },
];

function getTelegramLocationParams() {
  const hash = window.location.hash.startsWith("#")
    ? window.location.hash.slice(1)
    : window.location.hash;

  return {
    hashParams: new URLSearchParams(hash),
    searchParams: new URLSearchParams(window.location.search),
  };
}

function getTelegramInitData() {
  const sdkInitData = refreshTelegramWebApp()?.initData || "";
  if (sdkInitData) {
    return sdkInitData;
  }

  const { hashParams, searchParams } = getTelegramLocationParams();

  return (
    hashParams.get(TELEGRAM_INIT_DATA_QUERY_PARAM) ||
    searchParams.get(TELEGRAM_INIT_DATA_QUERY_PARAM) ||
    ""
  );
}

function buildMissingInitDataMessage() {
  const currentTelegram = refreshTelegramWebApp();
  const { hashParams, searchParams } = getTelegramLocationParams();

  return [
    "Telegram не передал данные для запуска (initData).",
    "",
    `Debug: WebApp=${currentTelegram ? "yes" : "no"}, platform=${currentTelegram?.platform || "unknown"}, version=${currentTelegram?.version || "unknown"}, hash_has_tgWebAppData=${hashParams.has(TELEGRAM_INIT_DATA_QUERY_PARAM) ? "yes" : "no"}, search_has_tgWebAppData=${searchParams.has(TELEGRAM_INIT_DATA_QUERY_PARAM) ? "yes" : "no"}`,
  ].join("\n");
}

function getDeviceTimezone() {
  try {
    return Intl.DateTimeFormat().resolvedOptions().timeZone || "";
  } catch {
    return "";
  }
}

function isSupportedTheme(theme) {
  return SUPPORTED_THEMES.has(theme);
}

function getStoredTheme() {
  try {
    const theme = localStorage.getItem(THEME_STORAGE_KEY);

    if (isSupportedTheme(theme)) {
      return theme;
    }
  } catch {
    return null;
  }

  return null;
}

function storeTheme(theme) {
  try {
    localStorage.setItem(THEME_STORAGE_KEY, theme);
  } catch {
    // Ignore storage errors inside Telegram WebView.
  }
}

function getSystemTheme() {
  if (window.matchMedia && window.matchMedia(DARK_THEME_MEDIA_QUERY).matches) {
    return "dark";
  }

  return "light";
}

function getCurrentTheme() {
  return document.documentElement.dataset.theme === "dark" ? "dark" : "light";
}

function applyTheme(theme) {
  document.documentElement.dataset.theme = theme;
  if (!elements.themeToggleButton) {
    return;
  }

  const isDark = theme === "dark";
  const nextThemeLabel = isDark
    ? "Включить светлую тему"
    : "Включить тёмную тему";
  const themeIcon = elements.themeToggleButton.querySelector("use");

  elements.themeToggleButton.setAttribute("aria-pressed", String(isDark));
  elements.themeToggleButton.setAttribute("aria-label", nextThemeLabel);
  elements.themeToggleButton.setAttribute("title", nextThemeLabel);

  if (elements.themeToggleLabel) {
    elements.themeToggleLabel.textContent = nextThemeLabel;
  }

  themeIcon?.setAttribute("href", isDark ? "#icon-sun" : "#icon-moon");
}

function initTheme() {
  applyTheme(getStoredTheme() || getSystemTheme());
}

function toggleTheme() {
  const nextTheme = getCurrentTheme() === "dark" ? "light" : "dark";
  storeTheme(nextTheme);
  applyTheme(nextTheme);
}

const state = {
  context: null,
  reminderOptions: null,
  reminders: [],
  isBusy: false,
  isBootstrapping: false,
  hasBootstrapped: false,
  currentScreen: null,
  listScrollY: 0,
  returnReminderId: null,
  returnFocusTarget: "create",
  openActionBlock: null,
  openTooltip: null,
  editingReminderRevision: null,
  startDateEdited: false,
  startTimeEdited: false,
  usingHourlyDefaults: false,
  pendingCreateRequest: null,
  hasLocalErrors: false,
  serverValidation: null,
};

function byId(id) {
  return document.querySelector(`#${id}`);
}

const elements = {
  app: byId("app"),
  loadingState: byId("loading-state"),
  listScreen: byId("list-screen"),
  formScreen: byId("form-screen"),
  settingsScreen: byId("settings-screen"),
  fatalErrorScreen: byId("fatal-error-screen"),
  expiredLinkScreen: byId("expired-link-screen"),
  expiredLinkTitle: byId("expired-link-title"),
  copyAppCommandButton: byId("copy-app-command"),
  appCommandStatus: byId("app-command-status"),
  appCommandManual: byId("app-command-manual"),
  listScreenTitle: byId("list-screen-title"),
  settingsScreenTitle: byId("settings-screen-title"),
  fatalErrorTitle: byId("fatal-error-title"),
  fatalErrorMessage: byId("fatal-error-message"),
  fatalErrorDetailsBlock: byId("fatal-error-details-block"),
  fatalErrorDetails: byId("fatal-error-details"),
  retryBootstrapButton: byId("retry-bootstrap-button"),
  chatTitle: byId("chat-title"),
  formChatTitle: byId("form-chat-title"),
  settingsChatTitle: byId("settings-chat-title"),
  timezoneSummaryText: byId("timezone-summary-text"),
  remindersCount: byId("reminders-count"),
  listStatus: byId("list-status"),
  formStatus: byId("form-status"),
  settingsStatus: byId("settings-status"),
  deviceTimezoneBlock: byId("device-timezone-block"),
  deviceTimezoneName: byId("device-timezone-name"),
  useDeviceTimezoneButton: byId("use-device-timezone-button"),
  timezoneForm: byId("timezone-form"),
  timezoneSaveButton: byId("timezone-save-button"),
  chatTimezoneName: byId("chat-timezone-name"),
  reloadButton: byId("reload-button"),
  settingsButton: byId("settings-button"),
  createReminderButton: byId("create-reminder-button"),
  formBackButton: byId("form-back-button"),
  settingsBackButton: byId("settings-back-button"),
  themeToggleButton: byId("theme-toggle-button"),
  themeToggleLabel: byId("theme-toggle-label"),
  form: byId("reminder-form"),
  formFieldset: byId("reminder-form-fields"),
  formTitle: byId("form-title"),
  reminderId: byId("reminder-id"),
  reminderKindControl: byId("reminder-kind-control"),
  reminderKindStatic: byId("reminder-kind-static"),
  reminderKindStaticValue: byId("reminder-kind-static-value"),
  reminderKind: byId("reminder-kind"),
  reminderTextLabel: byId("reminder-text-label"),
  reminderTextCounter: byId("reminder-text-counter"),
  reminderTextHint: byId("reminder-text-hint"),
  reminderText: byId("reminder-text"),
  scheduleType: byId("schedule-type"),
  scheduleTypeControl: byId("schedule-type-control"),
  scheduleTypeStatic: byId("schedule-type-static"),
  scheduleTypeStaticValue: byId("schedule-type-static-value"),
  startAt: byId("start-at"),
  startAtLabel: byId("start-at-label"),
  startDateField: byId("start-date-field"),
  startDate: byId("start-date"),
  startDateLabel: byId("start-date-label"),
  yearlyDateField: byId("yearly-date-field"),
  yearlyDateError: byId("yearly-date-error"),
  yearlyMonth: byId("yearly-month"),
  yearlyDay: byId("yearly-day"),
  startTimeField: byId("start-time-field"),
  startTime: byId("start-time"),
  startTimeLabel: byId("start-time-label"),
  startAtHint: byId("start-at-hint"),
  scheduleHint: byId("schedule-hint"),
  startAtError: byId("start-at-error"),
  nextNotificationField: byId("next-notification-field"),
  nextNotificationLabel: byId("next-notification-label"),
  nextNotificationValue: byId("next-notification-value"),
  timezoneName: byId("timezone-name"),
  hourlyFields: byId("hourly-fields"),
  hourlyLimit: byId("hourly-limit"),
  intervalHours: byId("interval-hours"),
  useHourlyWindow: byId("use-hourly-window"),
  hourlyWindowFields: byId("hourly-window-fields"),
  windowEnd: byId("window-end"),
  intervalDays: byId("interval-days"),
  intervalWeeks: byId("interval-weeks"),
  dayOfWeek: byId("day-of-week"),
  monthDayOfWeek: byId("month-day-of-week"),
  monthWeekNumber: byId("month-week-number"),
  monthDay: byId("month-day"),
  completionField: byId("completion-field"),
  completionGroupHint: byId("completion-group-hint"),
  completionEditHint: byId("completion-edit-hint"),
  requiresCompletion: byId("requires-completion"),
  completionRepeatField: byId("completion-repeat-field"),
  hourlyCompletionHint: byId("hourly-completion-hint"),
  completionRepeatInterval: byId("completion-repeat-interval"),
  autoDeleteTooltip: byId("auto-delete-tooltip"),
  deleteAfterTwoDays: byId("delete-after-two-days"),
  intervalDaysField: byId("interval-days-field"),
  weeklyFields: byId("weekly-fields"),
  monthlyWeekdayFields: byId("monthly-weekday-fields"),
  monthDayField: byId("month-day-field"),
  preview: byId("preview"),
  previewButton: byId("preview-button"),
  saveButton: byId("save-button"),
  cancelEditButton: byId("cancel-edit-button"),
  remindersList: byId("reminders-list"),
};

const SCREEN_NAMES = new Set(["list", "form", "settings", "fatal-error", "expired-link"]);

function getScreenElement(screenName) {
  return {
    list: elements.listScreen,
    form: elements.formScreen,
    settings: elements.settingsScreen,
    "fatal-error": elements.fatalErrorScreen,
    "expired-link": elements.expiredLinkScreen,
  }[screenName];
}

function getScreenTitle(screenName) {
  return {
    list: elements.listScreenTitle,
    form: elements.formTitle,
    settings: elements.settingsScreenTitle,
    "fatal-error": elements.fatalErrorTitle,
    "expired-link": elements.expiredLinkTitle,
  }[screenName];
}

function getStatusElement(screenName = state.currentScreen) {
  return {
    list: elements.listStatus,
    form: elements.formStatus,
    settings: elements.settingsStatus,
  }[screenName];
}

function showScreen(
  screenName,
  { focus = true, focusTarget = null, scrollToTop = true } = {},
) {
  if (!SCREEN_NAMES.has(screenName)) {
    throw new Error(`Unknown screen: ${screenName}`);
  }

  const previousScreen = state.currentScreen;
  closeActionBlock({ restoreFocus: false });

  if (previousScreen && previousScreen !== screenName) {
    hideStatus(previousScreen);
  }

  for (const name of SCREEN_NAMES) {
    const screen = getScreenElement(name);
    if (screen) {
      screen.hidden = name !== screenName;
    }
  }

  elements.loadingState.hidden = true;
  elements.app.setAttribute("aria-busy", "false");
  state.currentScreen = screenName;

  const resolvedFocusTarget = focusTarget || getScreenTitle(screenName);
  window.requestAnimationFrame(() => {
    if (scrollToTop !== false) {
      window.scrollTo({
        top: 0,
        behavior: "auto",
      });
    }

    if (focus !== false) {
      resolvedFocusTarget?.focus({ preventScroll: true });
    }
  });
}

function setBootstrapLoading(isLoading) {
  state.isBootstrapping = isLoading;
  elements.app.setAttribute("aria-busy", String(isLoading));
  const shouldShowInitialLoading = isLoading && !state.hasBootstrapped;
  elements.loadingState.hidden = !shouldShowInitialLoading;

  if (shouldShowInitialLoading) {
    for (const name of SCREEN_NAMES) {
      const screen = getScreenElement(name);
      if (screen) {
        screen.hidden = true;
      }
    }
    state.currentScreen = null;
  }
}

async function copyAppCommand() {
  const field = elements.appCommandManual;
  try {
    await navigator.clipboard.writeText(field.value);
    field.hidden = true;
    elements.appCommandStatus.textContent = "Команда скопирована.";
  } catch {
    elements.appCommandStatus.textContent = "Скопируй команду вручную из поля ниже.";
    field.hidden = false;
    field.focus();
    field.select();
  }
}

function showFatalError(error) {
  if (isExpiredLaunchTokenError(error)) {
    showScreen("expired-link");
    return;
  }
  const shouldShowTechnicalDetails = !isTelegramLaunchContextError(error);
  const technicalMessage = shouldShowTechnicalDetails
    ? error?.message || "Неизвестная ошибка"
    : "";
  let message = getUserFacingErrorMessage(error);

  if (isMissingChatContextError(error)) {
    message = buildMissingChatContextMessage();
  } else if (isTelegramSessionError(error)) {
    message = buildExpiredSessionMessage();
  } else if (isTelegramLaunchContextError(error)) {
    message = buildLaunchContextMismatchMessage();
  }

  elements.fatalErrorMessage.textContent = message;
  elements.fatalErrorDetails.textContent = technicalMessage;
  elements.fatalErrorDetailsBlock.hidden = !technicalMessage;
  showScreen("fatal-error");
}

function rememberListPosition({ reminderId = null, focusTarget = "create" } = {}) {
  state.listScrollY = window.scrollY;
  state.returnReminderId = reminderId;
  state.returnFocusTarget = focusTarget;
}

function getReminderContentButton(reminderId) {
  if (reminderId === null || reminderId === undefined) {
    return null;
  }

  return elements.remindersList.querySelector(
    `[data-reminder-content-id="${String(reminderId)}"]`,
  );
}

function getReminderMenuButton(reminderId) {
  if (reminderId === null || reminderId === undefined) {
    return null;
  }

  return elements.remindersList.querySelector(
    `[data-reminder-menu-id="${String(reminderId)}"]`,
  );
}

function getSavedReturnFocusTarget() {
  if (state.returnFocusTarget === "settings") {
    return elements.settingsButton;
  }
  if (state.returnFocusTarget === "menu") {
    return getReminderMenuButton(state.returnReminderId);
  }
  if (state.returnFocusTarget === "card") {
    return getReminderContentButton(state.returnReminderId);
  }

  return elements.createReminderButton;
}

function isElementInViewport(element) {
  if (!element) {
    return false;
  }

  const rect = element.getBoundingClientRect();
  return rect.top >= 0 && rect.bottom <= window.innerHeight;
}

function getMaximumScrollY() {
  return Math.max(0, document.documentElement.scrollHeight - window.innerHeight);
}

function restoreListPositionAndFocus({
  reminderId = null,
  mode = "restore",
  fallbackTarget = null,
} = {}) {
  window.requestAnimationFrame(() => {
    if (mode !== "create") {
      window.scrollTo({
        top: Math.min(state.listScrollY, getMaximumScrollY()),
        behavior: "auto",
      });
    }

    const target =
      getReminderContentButton(reminderId) ||
      fallbackTarget ||
      getSavedReturnFocusTarget() ||
      elements.createReminderButton;

    if (
      (mode === "create" || mode === "edit" || mode === "delete") &&
      !isElementInViewport(target)
    ) {
      target?.scrollIntoView({ block: "center", behavior: "auto" });
    }

    revealStatus(elements.listStatus);
    window.requestAnimationFrame(() => target?.focus({ preventScroll: true }));
  });
}

function showListAndRestoreFocus(options = {}) {
  showScreen("list", { focus: false, scrollToTop: false });
  restoreListPositionAndFocus(options);
}

function getStartAtFieldElements() {
  return [
    elements.startDate,
    elements.startTime,
    elements.yearlyMonth,
    elements.yearlyDay,
  ].filter(Boolean);
}

function isEditMode() {
  return Boolean(elements.reminderId.value);
}

function isRepeatingReminder() {
  return elements.scheduleType.value !== "once";
}

function isRepeatingEdit() {
  return isEditMode() && isRepeatingReminder();
}

function isYearlyDateReminder() {
  return elements.scheduleType.value === "yearly_date";
}

function setFieldLabelVisibility(label, isVisible) {
  label?.classList.toggle("sr-only", !isVisible);
}

function usesStartDateAsLowerBound() {
  return ["every_week", "monthly_weekday", "monthly_day"].includes(elements.scheduleType.value);
}

function isHourlyReminder() {
  return elements.scheduleType.value === "every_hours";
}

function usesHourlyWindow() {
  return isHourlyReminder() && elements.useHourlyWindow.checked;
}

function updateStartAtFields() {
  const isRecurringEdit = isRepeatingEdit();
  const isHourly = isHourlyReminder();
  const shouldShowYearlyDate =
    isRecurringEdit && isYearlyDateReminder();

  if (elements.startAtLabel) {
    elements.startAtLabel.hidden = isRecurringEdit || isHourly;
    elements.startAtLabel.textContent = usesStartDateAsLowerBound() ? "Дата начала и время напоминания"
      : isRepeatingReminder() ? "Дата и время первого напоминания" : "Когда напомнить";
  }

  if (elements.startDateField) {
    elements.startDateField.hidden = isRecurringEdit && !isHourly;
  }

  if (elements.startDate) {
    elements.startDate.disabled = isRecurringEdit && !isHourly;
  }

  if (elements.yearlyDateField) {
    elements.yearlyDateField.hidden = !shouldShowYearlyDate;
  }

  if (elements.yearlyMonth) {
    elements.yearlyMonth.disabled = !shouldShowYearlyDate;
  }

  if (elements.yearlyDay) {
    elements.yearlyDay.disabled = !shouldShowYearlyDate;
  }

  if (elements.startTimeField) {
    elements.startTimeField.hidden = false;
  }

  if (elements.startTime) {
    elements.startTime.disabled = false;
  }

  if (elements.startDateLabel) {
    elements.startDateLabel.textContent = isHourly ? "С какого дня"
      : usesStartDateAsLowerBound() ? "Дата начала" : "Дата напоминания";
  }

  if (elements.startTimeLabel) {
    elements.startTimeLabel.textContent = isHourly
      ? "Во сколько начинать"
      : "Время напоминания";
  }

  setFieldLabelVisibility(elements.startDateLabel, isHourly);
  setFieldLabelVisibility(elements.startTimeLabel, isRecurringEdit || isHourly);

  if (shouldShowYearlyDate) {
    syncYearlyDateControlsFromStartDate();
  }
}

function updateFormEditability() {
  const isEdit = isEditMode();
  elements.form.classList.toggle("is-editing", isEdit);

  if (elements.reminderKind) {
    elements.reminderKind.disabled = isEdit;
  }

  if (elements.reminderKindControl) {
    elements.reminderKindControl.hidden = isEdit;
  }
  if (elements.reminderKindStatic) {
    elements.reminderKindStatic.hidden = !isEdit;
  }
  if (elements.reminderKindStaticValue) {
    elements.reminderKindStaticValue.textContent =
      elements.reminderKind?.selectedOptions[0]?.textContent || "";
  }

  elements.scheduleType.disabled = isEdit;

  if (elements.scheduleTypeControl) {
    elements.scheduleTypeControl.hidden = isEdit;
  }
  if (elements.scheduleTypeStatic) {
    elements.scheduleTypeStatic.hidden = !isEdit;
  }
  if (elements.scheduleTypeStaticValue) {
    elements.scheduleTypeStaticValue.textContent =
      elements.scheduleType.selectedOptions[0]?.textContent || "";
  }

  updateStartAtFields();
}

function revealStatus(status) {
  if (status.hidden) {
    return;
  }
  // Inserting a message above the last card can push it below the viewport.
  if (status.parentElement === elements.remindersList) {
    status.nextElementSibling?.scrollIntoView({ block: "nearest" });
  }
  if (!isElementInViewport(status)) {
    status.scrollIntoView({ block: "nearest" });
  }
}

function showStatus(
  message,
  type = "success",
  screenName = state.currentScreen,
  { reveal = true } = {},
) {
  const status = getStatusElement(screenName);
  if (!status) {
    return;
  }

  if (status.textContent !== message || !status.classList.contains(type)) {
    const lead = type === "error" && message.match(/^[^.!?\n]+[.!?](?=\s|$)/);
    if (lead) {
      status.replaceChildren(createTextElement("strong", "", lead[0]), message.slice(lead[0].length));
    } else {
      status.textContent = message;
    }
  }
  status.className = `status ${type}`;
  status.hidden = false;
  if (reveal) {
    revealStatus(status);
  }
}

function showReminderStatus(reminderId, message, type = "success") {
  const card = getReminderContentButton(reminderId)?.closest(".reminder-card");
  (card || elements.createReminderButton).before(elements.listStatus);
  // The final result is brought into view together with the restored card.
  showStatus(message, type, "list", { reveal: false });
}

function hideStatus(screenName = state.currentScreen) {
  const status = getStatusElement(screenName);
  if (!status) {
    return;
  }

  status.hidden = true;
  status.textContent = "";
  status.className = "status";
  if (screenName === "list" && status.parentElement === elements.remindersList) {
    elements.createReminderButton.before(status);
  }
  if (screenName === "settings") {
    setFieldError(elements.chatTimezoneName, "");
  }
}

function setStartAtError(message, fields = []) {
  const onlyYearlyDate = fields.length && fields.every(
    (field) => field === elements.yearlyMonth || field === elements.yearlyDay,
  );
  const error = onlyYearlyDate ? elements.yearlyDateError : elements.startAtError;
  for (const target of [elements.yearlyDateError, elements.startAtError]) {
    target.textContent = target === error ? message : "";
    target.hidden = !target.textContent;
  }

  for (const field of getStartAtFieldElements()) {
    const descriptions = [];
    if (field === elements.startDate || field === elements.startTime) {
      descriptions.push(elements.startAtHint.id);
    }
    // Errors about the combined date and time apply to all active parts.
    if (message && !field.disabled && (!fields.length || fields.includes(field))) {
      field.setAttribute("aria-invalid", "true");
      descriptions.push(error.id);
    } else {
      field.removeAttribute("aria-invalid");
    }
    if (descriptions.length) {
      field.setAttribute("aria-describedby", descriptions.join(" "));
    } else {
      field.removeAttribute("aria-describedby");
    }
  }
}

function clearStartAtError() {
  setStartAtError("");
}

function setFieldError(field, message) {
  const error = byId(`${field.id}-error`);
  error.textContent = message;
  error.hidden = !message;
  if (message) {
    field.setAttribute("aria-invalid", "true");
  } else {
    field.removeAttribute("aria-invalid");
  }
}

function clearReminderErrors() {
  clearStartAtError();
  for (const field of elements.form.querySelectorAll('[aria-invalid="true"]')) {
    setFieldError(field, "");
  }
}

function clearFieldErrors() {
  state.hasLocalErrors = false;
  state.serverValidation = null;
  clearReminderErrors();
}

function setStartAtValue(value) {
  const normalizedValue = value || "";
  elements.startAt.value = normalizedValue;

  const [datePart, timePart = ""] = normalizedValue.split("T");

  if (elements.startDate) {
    elements.startDate.value = datePart || "";
  }

  if (elements.startTime) {
    elements.startTime.value = timePart.slice(0, 5) || "";
  }

  syncYearlyDateControlsFromStartDate();
}

function getYearlyMonthDays(month) {
  return new Date(
    Date.UTC(YEARLY_DATE_REFERENCE_YEAR, month, 0),
  ).getUTCDate();
}

function fillYearlyDayOptions(selectedDay = "") {
  if (!elements.yearlyDay) {
    return;
  }

  const month = Number(elements.yearlyMonth?.value);
  const maximumDay = month ? getYearlyMonthDays(month) : 31;

  fillNumberSelect(
    elements.yearlyDay,
    Array.from({ length: maximumDay }, (_, index) => index + 1),
    "День",
  );

  if (selectedDay) {
    const day = Math.min(Number(selectedDay), maximumDay);
    elements.yearlyDay.value = String(day);
  }
}

function fillYearlyDateOptions() {
  if (!elements.yearlyMonth || !elements.yearlyDay) {
    return;
  }

  fillSelect(elements.yearlyMonth, YEARLY_MONTHS, "Месяц");
  fillYearlyDayOptions();
}

function syncYearlyDateControlsFromStartDate() {
  if (
    !elements.startDate?.value ||
    !elements.yearlyMonth ||
    !elements.yearlyDay
  ) {
    return;
  }

  const [, monthPart, dayPart] = elements.startDate.value.split("-");

  if (!monthPart || !dayPart) {
    return;
  }

  elements.yearlyMonth.value = String(Number(monthPart));
  fillYearlyDayOptions(String(Number(dayPart)));
}

function syncStartDateFromYearlyDateControls() {
  if (
    !elements.startDate ||
    !elements.yearlyMonth ||
    !elements.yearlyDay
  ) {
    return;
  }

  const month = Number(elements.yearlyMonth.value);
  const day = Number(elements.yearlyDay.value);

  if (!month || !day || day > getYearlyMonthDays(month)) {
    elements.startDate.value = "";
    return;
  }

  elements.startDate.value =
    `${YEARLY_DATE_REFERENCE_YEAR}-${String(month).padStart(2, "0")}` +
    `-${String(day).padStart(2, "0")}`;
}

function syncStartAtFromParts() {
  if (isRepeatingEdit() && isYearlyDateReminder()) {
    syncStartDateFromYearlyDateControls();
  }

  if (!elements.startDate || !elements.startTime) {
    return;
  }

  const datePart = elements.startDate.value;
  const timePart = elements.startTime.value;

  elements.startAt.value = datePart && timePart
    ? `${datePart}T${timePart}`
    : "";
}

function getStartAtFocusTarget() {
  if (isRepeatingEdit() && isYearlyDateReminder()) {
    return elements.yearlyMonth || elements.startTime || elements.startAt;
  }

  if (isRepeatingEdit() && !isHourlyReminder()) {
    return elements.startTime || elements.startAt;
  }

  return elements.startDate || elements.startAt;
}

function focusStartAtField() {
  const target = getStartAtFocusTarget();

  target.scrollIntoView({
    behavior: "smooth",
    block: "center",
  });

  target.focus();
}

function isMissingChatContextError(error) {
  return error?.message === "Telegram init data start_param is required.";
}

function isExpiredLaunchTokenError(error) {
  return error?.message === "TMA launch token is expired.";
}

function isTelegramSessionError(error) {
  return (
    error?.status === 401 ||
    isExpiredLaunchTokenError(error) ||
    error?.message === "init_data is expired."
  );
}

function isTelegramLaunchContextError(error) {
  // Launch links are chat-bound and intentionally shared between Telegram users.
  return error?.status === 403;
}

function buildReopenMessage(reason) {
  const steps = state.currentScreen === "form"
    ? "Скопируй текст из формы. "
    : "";
  return `${reason} ${steps}Отправь /app в нужном чате Telegram и нажми «Открыть Незабудку» в ответе бота.`;
}

function buildExpiredSessionMessage() {
  return buildReopenMessage("Время сеанса истекло.");
}

function buildLaunchContextMismatchMessage() {
  return buildReopenMessage("Эта ссылка для другого чата.");
}

function buildMissingChatContextMessage() {
  return buildReopenMessage("Не удалось определить чат.");
}

function buildStartAtPastMessage() {
  const timezoneName = elements.timezoneName.value || state.context?.timezone_name;
  const timezoneLabel = getActiveTimezoneLabel(timezoneName);

  return `В ${timezoneLabel} (${timezoneName}) это время уже прошло.\nВыбери более позднее время или другую дату.`;
}

function isStartAtPastError(error) {
  return error?.message === "start_at must be in the future.";
}

function isInvalidTimezoneError(error) {
  return error?.message === "Invalid timezone name.";
}

function buildInvalidTimezoneMessage() {
  return "Не удалось распознать часовой пояс.";
}

const VALIDATION_FIELD_LABELS = {
  reminder_text: "Текст напоминания",
  reminder_kind: "Тип напоминания",
  schedule_type: "Как часто напоминать",
  start_at: "Дата и время напоминания",
  timezone_name: "Часовой пояс",
  interval_hours: "Раз в сколько часов",
  window_end: "До скольки напоминать",
  interval_days: "Раз в сколько дней",
  interval_weeks: "Раз в сколько недель",
  day_of_week: "День недели",
  month_week_number: "Какой по счёту в месяце",
  month_day: "Число месяца",
  repeat_interval_minutes: "Интервал повтора",
};

function getValidationFieldName(issue) {
  const location = Array.isArray(issue?.loc) ? issue.loc : [];
  return [...location]
    .reverse()
    .find((part) => typeof part === "string" && part !== "body");
}

function getValidationIssueMessage(issue) {
  const message = String(issue?.msg || "").toLocaleLowerCase("ru-RU");

  if (message.includes("field required")) {
    return "обязательное поле";
  }
  if (message.includes("valid integer")) {
    return "нужно указать целое число";
  }
  if (issue?.type === "string_too_long" && Number.isInteger(issue.ctx?.max_length)) {
    return `не больше ${issue.ctx.max_length} символов`;
  }
  if (issue?.type === "less_than_equal" && Number.isInteger(issue.ctx?.le)) {
    return `введи число не больше ${issue.ctx.le}`;
  }
  if (message.includes("valid datetime") || message.includes("valid date")) {
    return "укажи корректные дату и время";
  }

  return "некорректное значение";
}

function buildValidationErrorMessage(detail) {
  if (!Array.isArray(detail) || !detail.length) {
    return "Проверь данные формы.";
  }

  const issues = detail.map((issue) => {
    const label = VALIDATION_FIELD_LABELS[getValidationFieldName(issue)] || "Поле формы";
    return `• ${label}: ${getValidationIssueMessage(issue)}`;
  });

  return issues.join("\n");
}

function showServerValidation(issues, { reveal = true } = {}) {
  clearReminderErrors();
  const errors = new Map();
  const unassigned = [];
  for (const issue of issues) {
    const name = getValidationFieldName(issue);
    const field = name === "day_of_week" && elements.scheduleType.value === "monthly_weekday"
      ? elements.monthDayOfWeek
      : elements.form.elements.namedItem(name);
    if (field !== elements.startAt && (!field?.id || field.disabled || !byId(`${field.id}-error`))) {
      unassigned.push(issue);
      continue;
    }
    const message = getValidationIssueMessage(issue);
    addFieldIssue(errors, field, message[0].toUpperCase() + message.slice(1) + ".");
  }
  showReminderErrors(errors, { reveal, unassigned });
}

function isPotentiallyStateChangingRequest(error) {
  return Boolean(
    error?.method &&
      !["GET", "HEAD", "OPTIONS"].includes(error.method) &&
      error.path !== "/api/tma/reminder-preview",
  );
}

function isReminderCreateRequest(error) {
  return (
    error?.method === "POST" && error?.path === "/api/tma/reminders"
  );
}

function buildRetryMessage(message, error, hint = "Попробуй позже.") {
  if (!isPotentiallyStateChangingRequest(error)) {
    return `${message} ${hint}`;
  }

  if (isReminderCreateRequest(error)) {
    return `${message} Снова нажми «Создать» без правок — дубликата не будет.`;
  }

  if (error.method === "DELETE") {
    return `${message} Обнови список, чтобы проверить удаление.`;
  }

  if (error.path === "/api/tma/timezone") {
    return `${message} Часовой пояс мог измениться. Обнови список и проверь настройки.`;
  }

  return `${message} Изменения могли сохраниться. Скопируй текст и обнови список перед повтором.`;
}

function getUserFacingErrorMessage(error) {
  if (error?.code === "missing_init_data") {
    return buildReopenMessage("Не удалось подтвердить запуск через Telegram.");
  }
  if (error?.code === "request_timeout") {
    return buildRetryMessage("Сервер отвечает слишком долго.", error, "Проверь подключение.");
  }
  if (error?.code === "network_error") {
    return buildRetryMessage("Не удалось связаться с сервером.", error, "Проверь подключение.");
  }
  if (error?.code === "invalid_response") {
    return buildRetryMessage("Не удалось получить данные.", error);
  }
  if (isTelegramSessionError(error)) {
    return buildExpiredSessionMessage();
  }
  if (isTelegramLaunchContextError(error)) {
    return buildLaunchContextMismatchMessage();
  }
  if (error?.status === 404) {
    return "Напоминание уже удалено или недоступно. Обнови список.";
  }
  if (error?.status === 409) {
    if (isReminderCreateRequest(error)) {
      state.pendingCreateRequest = null;
      return "Не удалось создать напоминание. Перед повтором проверь список.";
    }
    return "Напоминание уже изменили. Обнови список и повтори действие.";
  }
  if (error?.status === 413) {
    return "Слишком много текста. Сократи его.";
  }
  if (error?.status === 425 && isReminderCreateRequest(error)) {
    return "Ещё создаю напоминание. Через несколько секунд снова нажми «Создать» без правок.";
  }
  if (error?.status === 422) {
    return buildValidationErrorMessage(error.detail);
  }
  if (error?.status === 503) {
    if (error.detail === "Reminder was updated, but rescheduling failed.") {
      return "Расписание не обновилось. Правки сохранены, но напоминание может не прийти. Обнови список и проверь время.";
    }
    if (error.detail === "Reminder was not created because scheduling failed.") {
      return "Напоминание не создано. Попробуй позже.";
    }
    return buildRetryMessage("Сервис временно недоступен.", error);
  }
  if (error?.status >= 500) {
    return buildRetryMessage("Ошибка сервера.", error);
  }
  if (
    error?.status === 400 &&
    !/[А-Яа-яЁё]/.test(String(error?.message || ""))
  ) {
    return "Проверь данные и попробуй снова.";
  }

  return error?.message || "Неизвестная ошибка. Попробуй ещё раз.";
}

function handleError(error) {
  if (isMissingChatContextError(error)) {
    showStatus(buildMissingChatContextMessage(), "info");
    return;
  }
  if (isTelegramSessionError(error)) {
    showStatus(buildExpiredSessionMessage(), "info");
    return;
  }
  if (isStartAtPastError(error)) {
    hideStatus();
    if (isHourlyReminder()) {
      setStartAtError(HOURLY_DATE_ERROR, [elements.startDate]);
    } else {
      setStartAtError(buildStartAtPastMessage());
    }
    focusStartAtField();
    return;
  }
  if (isInvalidTimezoneError(error)) {
    if (state.currentScreen === "settings") {
      showTimezoneError(buildInvalidTimezoneMessage());
    } else {
      showStatus("Проверь часовой пояс в настройках чата.", "error");
    }
    return;
  }
  if (error?.status === 422 && Array.isArray(error.detail) && error.detail.length) {
    if (state.currentScreen === "form") {
      state.serverValidation = { issues: error.detail, payload: buildRequestPayload() };
      showServerValidation(error.detail);
      return;
    }
    if (state.currentScreen === "settings" && error.detail.every(
      (issue) => getValidationFieldName(issue) === "timezone_name",
    )) {
      showTimezoneError(buildInvalidTimezoneMessage());
      return;
    }
  }
  showStatus(getUserFacingErrorMessage(error), "error");
}

function setBusy(isBusy) {
  state.isBusy = isBusy;

  for (const button of document.querySelectorAll("button")) {
    if (button.hasAttribute("data-modal-button")) {
      continue;
    }

    button.disabled = isBusy;
  }
}

async function withReminderFormPending(button, pendingText, action) {
  const idleText = button.textContent;

  elements.form.setAttribute("aria-busy", "true");
  elements.formFieldset.disabled = true;
  button.textContent = pendingText;

  try {
    return await action();
  } catch (error) {
    // A rejected save can invalidate a previously calculated delivery.
    hidePreview();
    throw error;
  } finally {
    elements.formFieldset.disabled = false;
    elements.form.setAttribute("aria-busy", "false");
    button.textContent =
      button === elements.saveButton
        ? isEditMode()
          ? "Сохранить изменения"
          : "Создать"
        : idleText;
  }
}

function getCompletionLabel(reminder) {
  const interval = (state.reminderOptions?.completion_repeat_intervals || []).find(
    (option) => Number(option.value) === Number(reminder.repeat_interval_minutes),
  );
  const label = interval?.label || `${reminder.repeat_interval_minutes} мин.`;
  const frequency = Number(reminder.repeat_interval_minutes) === 60
    ? "Каждый час"
    : `Каждые ${label}`;
  return `${frequency} до выполнения`;
}

function getNotificationLabel(first) {
  const scheduled = isHourlyReminder() && elements.requiresCompletion.checked;
  if (first) return scheduled ? "Первое по расписанию" : "Первое напоминание";
  return scheduled ? "Следующее по расписанию" : "Следующее напоминание";
}

function showPreview(preview) {
  const timezoneName =
    preview.timezone_name ||
    elements.timezoneName.value ||
    state.context?.timezone_name;
  const isRecurringEdit = isRepeatingEdit();
  const label = createTextElement(
    "div",
    "preview-label",
    getNotificationLabel(!isRecurringEdit),
  );
  label.prepend(createIcon("eye"));

  const next = document.createElement("div");
  next.className = "preview-next reminder-next-run";
  const delivery = isRecurringEdit || isHourlyReminder()
    ? preview.next_run_at
    : preview.next_run_at || preview.start_at;
  if (delivery) {
    appendCardDelivery(next, delivery, timezoneName);
  } else {
    next.textContent = "не запланировано";
  }

  elements.preview.replaceChildren(
    label,
    createTextElement("div", "preview-title", preview.reminder_text),
    next,
  );
  const kind = preview.reminder_kind || getReminderKind();
  appendReminderSchedule(elements.preview, preview, kind);
  if (kind === REMINDER_KIND_WEATHER) {
    elements.preview.append(
      createTextElement("div", "field-hint", "Бот проверит названия при подготовке прогноза."),
    );
  }
  elements.preview.hidden = false;
  return next;
}

function hidePreview() {
  elements.preview.hidden = true;
  elements.preview.textContent = "";
}

function getReminderKind() {
  return elements.reminderKind?.value || REMINDER_KIND_TEXT;
}

function getReminderTextLabel(reminderKind = getReminderKind()) {
  return reminderKind === REMINDER_KIND_WEATHER
    ? "Населённые пункты"
    : "Текст напоминания";
}

function getReminderTextPlaceholder(reminderKind = getReminderKind()) {
  return reminderKind === REMINDER_KIND_WEATHER
    ? "Например: Екатеринбург; Москва"
    : "Например: заказать воду";
}

function getReminderTextRequiredMessage() {
  return getReminderKind() === REMINDER_KIND_WEATHER
    ? "Укажи хотя бы один населённый пункт."
    : "Укажи текст напоминания.";
}

function getPositiveIntegerOption(optionName, fallback) {
  const value = Number(state.reminderOptions?.[optionName]);

  return Number.isInteger(value) && value > 0 ? value : fallback;
}

function getReminderTextMaxLength() {
  if (getReminderKind() === REMINDER_KIND_WEATHER) {
    return getPositiveIntegerOption(
      "weather_reminder_text_max_length",
      DEFAULT_WEATHER_REMINDER_TEXT_MAX_LENGTH,
    );
  }

  const generalMaxLength = getPositiveIntegerOption(
    "reminder_text_max_length",
    DEFAULT_REMINDER_TEXT_MAX_LENGTH,
  );
  if (!elements.requiresCompletion?.checked) {
    return generalMaxLength;
  }

  const completionMaxLength = getPositiveIntegerOption(
    "completion_reminder_text_max_length",
    DEFAULT_REMINDER_TEXT_MAX_LENGTH,
  );

  return Math.min(generalMaxLength, completionMaxLength);
}

function getWeatherLocationMaxLength() {
  return getPositiveIntegerOption(
    "weather_location_max_length",
    DEFAULT_WEATHER_LOCATION_MAX_LENGTH,
  );
}

function getWeatherLocationMaxCount() {
  return getPositiveIntegerOption(
    "weather_location_max_count",
    DEFAULT_WEATHER_LOCATION_MAX_COUNT,
  );
}

function parseUniqueWeatherLocations(value) {
  const uniqueLocations = [];
  const seenLocations = new Set();

  for (const rawLocation of String(value).split(/[;\n]+/)) {
    const location = rawLocation.trim();
    const normalizedLocation = location.toLocaleLowerCase("ru-RU");

    if (!location || seenLocations.has(normalizedLocation)) {
      continue;
    }

    seenLocations.add(normalizedLocation);
    uniqueLocations.push(location);
  }

  return uniqueLocations;
}

function buildTextExcerpt(value, maximumLength) {
  const text = String(value).replace(/\s+/g, " ").trim();
  const characters = Array.from(text);

  if (characters.length <= maximumLength) {
    return text;
  }

  return `${characters.slice(0, maximumLength - 1).join("").trimEnd()}…`;
}

function updateReminderTextCounter() {
  const counter = elements.reminderTextCounter;
  const limit = getReminderTextMaxLength();
  const length = Array.from(elements.reminderText.value.trim()).length;
  counter.hidden = getReminderKind() === REMINDER_KIND_WEATHER || length < limit * 0.8;
  counter.textContent = counter.hidden ? "" : `${length} / ${limit}`;
  counter.classList.toggle("field-error", length > limit);
}

function updateReminderKindFields() {
  const reminderKind = getReminderKind();
  const label = getReminderTextLabel(reminderKind);

  if (elements.reminderTextLabel) {
    elements.reminderTextLabel.textContent = label;
  }

  if (elements.reminderText) {
    elements.reminderText.placeholder = getReminderTextPlaceholder(reminderKind);
    elements.reminderText.setAttribute("aria-label", label);
  }

  if (elements.reminderTextHint) {
    const isWeather = reminderKind === REMINDER_KIND_WEATHER;
    elements.reminderTextHint.hidden = !isWeather;
    elements.reminderTextHint.textContent = isWeather
      ? `Укажи до ${getWeatherLocationMaxCount()} населённых пунктов. Разделяй названия точкой с запятой или новой строкой. До ${getWeatherLocationMaxLength()} символов на название и до ${getReminderTextMaxLength()} на весь список.`
      : "";
  }

  updateCompletionFields();
}

function updateCompletionFields() {
  const isWeather = getReminderKind() === REMINDER_KIND_WEATHER;
  if (isWeather && elements.requiresCompletion) {
    elements.requiresCompletion.checked = false;
  }
  if (elements.completionField) {
    elements.completionField.hidden = isWeather;
  }
  if (elements.requiresCompletion) {
    elements.requiresCompletion.disabled = isWeather;
  }

  const isEnabled = Boolean(elements.requiresCompletion?.checked) && !isWeather;
  elements.hourlyCompletionHint.hidden = !isHourlyReminder() || !isEnabled;
  elements.nextNotificationLabel.textContent = getNotificationLabel(false);
  if (elements.autoDeleteTooltip) {
    elements.autoDeleteTooltip.textContent = isEnabled
      ? "Напоминание останется в чате до выполнения. Бот удалит сообщение «Выполнено» примерно через 2 дня после его отправки."
      : "Бот удалит сообщение из чата примерно через 2 дня после отправки. Расписание сохранится.";
  }
  if (elements.completionRepeatField) {
    elements.completionRepeatField.hidden = !isEnabled;
  }
  if (elements.completionRepeatInterval) {
    elements.completionRepeatInterval.disabled = !isEnabled;
    if (isEnabled && !elements.completionRepeatInterval.value) {
      elements.completionRepeatInterval.value = "60";
    }
  }
  // Native maxlength counts UTF-16 units and silently truncates pasted text.
  // For ordinary reminders count Unicode code points, as the API does.
  if (isWeather) {
    elements.reminderText.maxLength = getReminderTextMaxLength();
  } else {
    elements.reminderText.removeAttribute("maxlength");
  }
  updateReminderTextCounter();
}

class ApiRequestError extends Error {
  constructor(
    message,
    { code = "api_error", status = null, detail = null, path = "", method = "GET" } = {},
  ) {
    super(message);
    this.name = "ApiRequestError";
    this.code = code;
    this.status = status;
    this.detail = detail;
    this.path = path;
    this.method = method;
  }
}

function getApiDetailMessage(detail, status) {
  if (typeof detail === "string" && detail.trim()) {
    return detail;
  }

  if (Array.isArray(detail)) {
    const messages = detail
      .map((issue) => issue?.msg)
      .filter((message) => typeof message === "string" && message.trim());

    if (messages.length) {
      return messages.join("; ");
    }
  }

  return `HTTP ${status}`;
}

async function apiRequest(path, options = {}) {
  const initData = getTelegramInitData();
  const method = String(options.method || "GET").toUpperCase();

  if (!initData) {
    throw new ApiRequestError(buildMissingInitDataMessage(), {
      code: "missing_init_data",
      path,
      method,
    });
  }

  const controller = new AbortController();
  const timeoutId = window.setTimeout(
    () => controller.abort(),
    API_REQUEST_TIMEOUT_MS,
  );

  try {
    const response = await fetch(path, {
      ...options,
      cache: "no-store",
      signal: controller.signal,
      headers: {
        "Content-Type": "application/json",
        "X-Telegram-Init-Data": initData,
        ...(options.headers || {}),
      },
    });

    const contentType = response.headers.get("content-type") || "";
    const body = contentType.includes("application/json")
      ? await response.json()
      : await response.text();

    if (!response.ok) {
      const detail =
        body && typeof body === "object" && "detail" in body
          ? body.detail
          : body;
      throw new ApiRequestError(getApiDetailMessage(detail, response.status), {
        status: response.status,
        detail,
        path,
        method,
      });
    }

    if (
      !contentType.includes("application/json") ||
      body === null ||
      typeof body !== "object"
    ) {
      throw new ApiRequestError("Invalid server response.", {
        code: "invalid_response",
        path,
        method,
      });
    }

    return body;
  } catch (error) {
    if (error instanceof ApiRequestError) {
      throw error;
    }

    if (controller.signal.aborted) {
      throw new ApiRequestError("Request timed out.", {
        code: "request_timeout",
        path,
        method,
      });
    }

    if (error instanceof TypeError) {
      throw new ApiRequestError("Network request failed.", {
        code: "network_error",
        path,
        method,
      });
    }

    throw new ApiRequestError("Invalid server response.", {
      code: "invalid_response",
      path,
      method,
    });
  } finally {
    window.clearTimeout(timeoutId);
  }
}

function applyBootstrap(bootstrap) {
  state.context = bootstrap.context;
  state.reminderOptions = bootstrap.reminder_options;
  state.reminders = sortReminders(bootstrap.active_reminders);

  renderContext();
  renderDeviceTimezoneSuggestion();
  renderOptions();
  renderReminders();
  setDefaultStartAtIfEmpty();
}

async function bootstrapApp() {
  if (state.isBootstrapping) {
    return;
  }

  const isInitialBootstrap = !state.hasBootstrapped;
  if (isInitialBootstrap) {
    elements.chatTitle.textContent = "Загрузка чата...";
    hidePreview();
    clearFieldErrors();
  } else {
    state.listScrollY = window.scrollY;
    hideStatus("list");
    showStatus("Обновляем список…", "info", "list");
  }

  setBootstrapLoading(true);
  setBusy(true);

  try {
    const bootstrap = await apiRequest("/api/tma/bootstrap");

    applyBootstrap(bootstrap);
    state.hasBootstrapped = true;
    setBootstrapLoading(false);

    if (isInitialBootstrap) {
      showScreen("list");
    } else {
      showScreen("list", { focus: false, scrollToTop: false });
      restoreListPositionAndFocus({ fallbackTarget: elements.reloadButton });
      showStatus("Список обновлён.", "success", "list");
    }
  } catch (error) {
    setBootstrapLoading(false);
    if (isInitialBootstrap) {
      showFatalError(error);
    } else {
      showScreen("list", { focus: false, scrollToTop: false });
      let message = getUserFacingErrorMessage(error);
      if (isMissingChatContextError(error)) {
        message = buildMissingChatContextMessage();
      }
      showStatus(message, "error", "list");
      window.requestAnimationFrame(() =>
        elements.reloadButton.focus({ preventScroll: true }),
      );
    }
  } finally {
    setBusy(false);
  }
}

function getChatDisplayTitle() {
  const chat = state.context?.chat;
  if (chat?.title) return chat.title;
  if (chat?.type === "private") return "Личный чат";
  return isGroupChat() ? "Группа" : "Чат Telegram";
}

function isGroupChat() {
  return ["group", "supergroup"].includes(state.context?.chat?.type);
}

function renderContext() {
  const title = getChatDisplayTitle();
  elements.completionGroupHint.hidden = !isGroupChat();
  const timezoneName = state.context.timezone_name;

  const deviceTimezone = getDeviceTimezone();
  elements.chatTitle.textContent =
    deviceTimezone && timezoneName && deviceTimezone !== timezoneName
      ? `${title} · ${timezoneName}`
      : title;
  elements.formChatTitle.textContent = title;
  elements.formChatTitle.title = title;
  elements.settingsChatTitle.textContent = title;
  elements.settingsChatTitle.title = title;

  if (elements.timezoneSummaryText) {
    elements.timezoneSummaryText.textContent = timezoneName;
  }

  elements.chatTimezoneName.value = timezoneName;
  elements.timezoneName.value = timezoneName;
  renderStartAtHint();
  updateRemindersCount();
}

function renderStartAtHint() {
  const timezoneName =
    elements.timezoneName.value || state.context?.timezone_name;

  const label = shouldShowTimezoneSuffix(timezoneName)
    ? "Часовой пояс напоминания"
    : "Часовой пояс чата";
  elements.startAtHint.textContent = `${label} · ${timezoneName}`;
  renderScheduleHint();
}

function getHourlyScheduleHint() {
  if (!usesHourlyWindow()) {
    return "Бот будет напоминать круглосуточно.";
  }

  const interval = elements.intervalHours.valueAsNumber;
  const start = elements.startTime.value;
  const end = elements.windowEnd.value;
  if (!elements.intervalHours.validity.valid || !interval || !start || !end || start >= end) {
    return "";
  }

  const times = [];
  for (let hour = Number(start.slice(0, 2)); hour < 24; hour += interval) {
    const time = String(hour).padStart(2, "0") + start.slice(2);
    if (time > end) break;
    times.push(time);
  }
  return `Ежедневно в ${new Intl.ListFormat("ru-RU").format(times)}.`;
}

function renderScheduleHint() {
  const hints = [];
  if (elements.scheduleType.value === "every_hours") {
    const hint = getHourlyScheduleHint();
    if (hint) hints.push(hint);
  }
  if (!isEditMode() && usesStartDateAsLowerBound()) {
    hints.push("Напомню в первый подходящий день, начиная с этой даты.");
  }
  if (elements.scheduleType.value === "monthly_day" && Number(elements.monthDay.value) >= 29) {
    hints.push(`Месяцы без ${elements.monthDay.value}-го пропускаются. Для повтора без пропусков выбери «Последний день».`);
  }
  if (elements.scheduleType.value === "monthly_weekday" && elements.monthWeekNumber.value === "5") {
    hints.push("Если такой день недели встречается меньше 5 раз, месяц пропускается.");
  }
  if (isYearlyDateReminder() && elements.startDate.value.endsWith("-02-29")) {
    hints.push("29 февраля бывает только в високосные годы.");
  }
  elements.scheduleHint.textContent = hints.join(" ");
  elements.scheduleHint.hidden = !hints.length;
}

function hideNextNotification() {
  if (elements.nextNotificationField) {
    elements.nextNotificationField.hidden = true;
  }

  if (elements.nextNotificationValue) {
    elements.nextNotificationValue.textContent = "";
  }
}

function renderNextNotification(value, timezoneName, notice) {
  if (
    !isEditMode() ||
    (!isRepeatingReminder() && !notice) ||
    !value ||
    !elements.nextNotificationField ||
    !elements.nextNotificationValue
  ) {
    hideNextNotification();
    return;
  }

  renderDeliveryTime(elements.nextNotificationValue, value, timezoneName);
  if (notice) {
    elements.nextNotificationValue.append(
      createTextElement("span", "schedule-notice", notice),
    );
  }
  elements.nextNotificationField.hidden = false;
}

function markNextNotificationForPreview() {
  if (!isRepeatingEdit()) {
    hideNextNotification();
    return;
  }
  if (!elements.nextNotificationField || !elements.nextNotificationValue) {
    return;
  }

  elements.nextNotificationValue.textContent =
    "Расписание изменилось. Нажми «Предпросмотр», чтобы узнать время следующего напоминания.";
  elements.nextNotificationField.hidden = false;
}

function getActiveTimezoneLabel(timezoneName) {
  if (
    timezoneName &&
    state.context?.timezone_name &&
    timezoneName !== state.context.timezone_name
  ) {
    return "часовом поясе напоминания";
  }

  return "часовом поясе чата";
}

function renderDeviceTimezoneSuggestion() {
  const deviceTimezone = getDeviceTimezone();

  if (!deviceTimezone) {
    elements.deviceTimezoneBlock.hidden = true;
    elements.deviceTimezoneName.textContent = "";
    return;
  }

  elements.deviceTimezoneName.textContent = deviceTimezone;
  elements.deviceTimezoneBlock.hidden = false;

  const isCurrentTimezone = deviceTimezone === state.context?.timezone_name;
  // Keep a matching zone inactive when setBusy re-enables individual buttons.
  elements.deviceTimezoneBlock.disabled = isCurrentTimezone;
  elements.useDeviceTimezoneButton.textContent = isCurrentTimezone
    ? "Часовые пояса совпадают"
    : "Использовать для чата";
}

function renderOptions() {
  fillSelect(elements.dayOfWeek, state.reminderOptions.weekdays, "Выбери день");
  fillSelect(
    elements.monthDayOfWeek,
    state.reminderOptions.weekdays,
    "Выбери день",
  );
  fillNumberSelect(
    elements.monthWeekNumber,
    state.reminderOptions.month_week_numbers,
    "Выбери номер",
  );
  fillMonthDaySelect(
    elements.monthDay,
    state.reminderOptions.month_days,
    "Выбери число",
  );
  fillYearlyDateOptions();
  fillSelect(
    elements.completionRepeatInterval,
    state.reminderOptions.completion_repeat_intervals || [],
    "Выбери интервал",
  );

  updateConditionalFields();
  updateCompletionFields();
}

function fillNumberSelect(select, values, emptyLabel) {
  fillSelect(
    select,
    values.map((value) => ({ value, label: `${value}` })),
    emptyLabel,
  );
}

function fillMonthDaySelect(select, values, emptyLabel) {
  fillSelect(
    select,
    values.map((value) => ({
      value,
      label:
        value === LAST_DAY_OF_MONTH ? "Последний день" : `${value}`,
    })),
    emptyLabel,
  );
}

function fillSelect(select, options, emptyLabel) {
  select.replaceChildren();

  const emptyOption = document.createElement("option");
  emptyOption.value = "";
  emptyOption.textContent = emptyLabel;
  select.append(emptyOption);

  for (const option of options) {
    const element = document.createElement("option");
    element.value = option.value;
    element.textContent = option.label;
    select.append(element);
  }
}

function updateRemindersCount() {
  if (!elements.remindersCount) {
    return;
  }

  elements.remindersCount.textContent = String(state.reminders.length);
}

function createTextElement(tagName, className, textContent) {
  const element = document.createElement(tagName);

  if (className) {
    element.className = className;
  }

  element.textContent = textContent;
  return element;
}

function createIcon(name, className = "icon") {
  const svgNS = "http://www.w3.org/2000/svg";
  const icon = document.createElementNS(svgNS, "svg");
  icon.setAttribute("class", className);
  icon.setAttribute("aria-hidden", "true");
  const use = document.createElementNS(svgNS, "use");
  use.setAttribute("href", `#icon-${name}`);
  icon.append(use);
  return icon;
}

function createButton(className, content, onClick) {
  const button = document.createElement("button");
  button.className = className;
  button.type = "button";
  button.append(content);
  button.addEventListener("click", onClick);
  return button;
}

function closeActionBlock({ restoreFocus = false } = {}) {
  const openBlock = state.openActionBlock;
  if (!openBlock) {
    return;
  }

  openBlock.block.hidden = true;
  openBlock.button.setAttribute("aria-expanded", "false");
  state.openActionBlock = null;

  if (restoreFocus && openBlock.button.isConnected) {
    openBlock.button.focus({ preventScroll: true });
  }
}

function toggleActionBlock({ button, block, wrapper, firstAction }) {
  if (state.openActionBlock?.button === button) {
    closeActionBlock({ restoreFocus: true });
    return;
  }

  closeActionBlock({ restoreFocus: false });
  block.hidden = false;
  button.setAttribute("aria-expanded", "true");
  state.openActionBlock = { button, block, wrapper };
  const { top, bottom } = wrapper.getBoundingClientRect();
  const spaceBelow = window.innerHeight - bottom;
  block.classList.toggle(
    "opens-above",
    spaceBelow < block.offsetHeight + 4 && top > spaceBelow,
  );
  if (!isElementInViewport(block)) {
    block.scrollIntoView({ block: "nearest" });
  }
  firstAction.focus({ preventScroll: true });
}

function renderReminders() {
  closeActionBlock({ restoreFocus: false });
  hideStatus("list");
  elements.remindersList.replaceChildren();
  updateRemindersCount();

  if (!state.reminders.length) {
    const empty = document.createElement("article");
    empty.className = "empty-state";
    empty.append(
      createIcon("flower", "empty-state-icon"),
      createTextElement("h3", "", "Пока нет активных напоминаний"),
      createTextElement(
        "p",
        "",
        "Создай первое — например, про воду, уборку, фильтры или день рождения.",
      ),
    );

    elements.remindersList.append(empty);
    return;
  }

  for (const reminder of state.reminders) {
    elements.remindersList.append(createReminderCard(reminder));
  }
}

function createReminderRow(className, icon, label) {
  const row = createTextElement("span", `reminder-parameter ${className}`, label);
  if (icon) {
    row.prepend(createIcon(icon));
  }
  return row;
}

function appendCardDelivery(container, value, timezoneName, scheduled = false) {
  const time = createCardTime(value, timezoneName);
  container.append(createIcon("clock"));
  if (scheduled) {
    const label = createTextElement("span", "scheduled-time", "По расписанию ");
    label.append(time);
    container.append(label);
  } else {
    container.append(time);
  }
  if (shouldShowTimezoneSuffix(timezoneName)) {
    container.append(
      " ",
      createTextElement("span", "delivery-timezone", timezoneName),
    );
  }
}

function appendReminderSchedule(container, reminder, kind = reminder.reminder_kind) {
  if (reminder.next_run_notice) {
    container.append(
      createTextElement("span", "schedule-notice", reminder.next_run_notice),
    );
  }
  const isRecurring = reminder.schedule_type !== "once";
  if (isRecurring || !reminder.requires_completion) {
    const period = reminder.period || "один раз";
    container.append(
      createReminderRow(
        "reminder-period",
        isRecurring ? "repeat" : null,
        period[0].toUpperCase() + period.slice(1),
      ),
    );
  }

  if (kind === REMINDER_KIND_WEATHER) {
    container.append(createReminderRow("reminder-chip", "weather", "Прогноз погоды"));
  }
  if (reminder.requires_completion) {
    container.append(
      createReminderRow("reminder-chip", "check-square", getCompletionLabel(reminder)),
    );
  }
  if (reminder.delete_after_two_days) {
    container.append(
      createReminderRow(
        "reminder-auto-delete",
        "trash",
        reminder.requires_completion
          ? "Автоудаление через 2 дня после отметки"
          : "Автоудаление через 2 дня",
      ),
    );
  }
}

function createReminderCard(reminder) {
  const card = document.createElement("article");
  card.className = "reminder-card";
  card.dataset.reminderId = String(reminder.id);

  const contentButton = document.createElement("button");
  contentButton.className = "reminder-content-button";
  contentButton.type = "button";
  contentButton.dataset.reminderContentId = String(reminder.id);
  contentButton.addEventListener("click", () =>
    openReminderEditor(reminder, "card"),
  );

  const excerpt = buildTextExcerpt(reminder.reminder_text, CARD_EXCERPT_MAX_LENGTH);
  const title = createTextElement("span", "reminder-title", excerpt);

  const nextRun = document.createElement("span");
  nextRun.className = "reminder-next-run";
  const timezoneName = reminder.timezone_name || state.context?.timezone_name;
  let nextRunLabel = "";
  if (reminder.schedule_type === "once" && reminder.awaiting_completion) {
    nextRun.append(createIcon("wait"), "Ожидает выполнения");
  } else if (reminder.next_run_at) {
    const scheduled = reminder.schedule_type === "every_hours" && reminder.requires_completion;
    appendCardDelivery(nextRun, reminder.next_run_at, timezoneName, scheduled);
    nextRunLabel = scheduled ? "" : "Напомню в ";
  } else {
    nextRun.textContent = "Следующее напоминание не запланировано";
  }

  contentButton.setAttribute(
    "aria-label",
    `Изменить напоминание: ${excerpt}. ${nextRunLabel}${nextRun.textContent}`,
  );
  contentButton.append(title, nextRun);
  appendReminderSchedule(contentButton, reminder);

  if (reminder.last_sent_at) {
    const lastSent = createTextElement(
      "span",
      "reminder-last-sent",
      "Отправлено в ",
    );
    lastSent.append(createCardTime(reminder.last_sent_at, timezoneName));
    if (shouldShowTimezoneSuffix(timezoneName)) {
      lastSent.append(` · ${timezoneName}`);
    }
    lastSent.id = `reminder-last-sent-${reminder.id}`;
    contentButton.setAttribute("aria-describedby", lastSent.id);
    contentButton.append(lastSent);
  }

  const actions = document.createElement("div");
  actions.className = "reminder-actions-wrapper";

  const menuButton = createButton(
    "secondary-button reminder-menu-button",
    createIcon("menu"),
    () => toggleActionBlock({
      button: menuButton,
      block: actionBlock,
      wrapper: actions,
      firstAction: editButton,
    }),
  );
  const actionBlockId = `reminder-actions-${reminder.id}`;
  menuButton.dataset.reminderMenuId = String(reminder.id);
  menuButton.setAttribute(
    "aria-label",
    `Действия с напоминанием: ${excerpt}`,
  );
  menuButton.setAttribute("aria-expanded", "false");
  menuButton.setAttribute("aria-controls", actionBlockId);

  const actionBlock = document.createElement("div");
  actionBlock.id = actionBlockId;
  actionBlock.className = "reminder-action-block";
  actionBlock.setAttribute("role", "group");
  actionBlock.setAttribute(
    "aria-label",
    `Действия с напоминанием: ${excerpt}`,
  );
  actionBlock.hidden = true;

  const editButton = createButton(
    "reminder-action-button",
    "Изменить",
    () => {
      closeActionBlock({ restoreFocus: false });
      openReminderEditor(reminder, "menu");
    },
  );
  const deleteButton = createButton(
    "reminder-action-button danger-action",
    "Удалить",
    () => {
      closeActionBlock({ restoreFocus: false });
      deleteReminder(reminder, menuButton);
    },
  );

  actionBlock.append(editButton, deleteButton);
  actions.append(menuButton, actionBlock);
  card.append(contentButton, actions);

  return card;
}

function sortReminders(reminders) {
  return [...reminders].sort((left, right) => {
    const leftTime = getReminderSortTime(left);
    const rightTime = getReminderSortTime(right);

    if (leftTime !== rightTime) {
      return leftTime - rightTime;
    }

    return Number(left.id) - Number(right.id);
  });
}

function getReminderSortTime(reminder) {
  const value = reminder.next_run_at;

  if (!value) {
    return Number.POSITIVE_INFINITY;
  }

  const time = new Date(value).getTime();

  if (Number.isNaN(time)) {
    return Number.POSITIVE_INFINITY;
  }

  return time;
}

function updateConditionalFields() {
  const scheduleType = elements.scheduleType.value;
  const fieldScheduleTypes = [
    [elements.hourlyFields, "every_hours"],
    [elements.hourlyLimit, "every_hours"],
    [elements.intervalDaysField, "every_days"],
    [elements.weeklyFields, "every_week"],
    [elements.monthlyWeekdayFields, "monthly_weekday"],
    [elements.monthDayField, "monthly_day"],
  ];

  for (const [field, fieldScheduleType] of fieldScheduleTypes) {
    field.hidden = scheduleType !== fieldScheduleType;
    for (const control of field.querySelectorAll("input, select")) {
      control.disabled = field.hidden;
    }
  }
  elements.hourlyWindowFields.hidden = !usesHourlyWindow();
  elements.windowEnd.disabled = elements.hourlyWindowFields.hidden;
}

function buildRequestPayload() {
  syncStartAtFromParts();

  const scheduleType = elements.scheduleType.value;

  const payload = {
    reminder_kind: getReminderKind(),
    reminder_text: elements.reminderText.value.trim(),
    schedule_type: scheduleType,
    start_at: elements.startAt.value,
    timezone_name: elements.timezoneName.value.trim(),
    delete_after_two_days: Boolean(elements.deleteAfterTwoDays?.checked),
    requires_completion: Boolean(elements.requiresCompletion?.checked),
    repeat_interval_minutes: elements.requiresCompletion?.checked
      ? numberOrNull(elements.completionRepeatInterval?.value)
      : null,
    interval_days: null,
    interval_weeks: null,
    day_of_week: null,
    month_week_number: null,
    month_day: null,
  };

  applySchedulePayload(payload, scheduleType);

  const reminderId = Number(elements.reminderId.value);
  if (
    Number.isInteger(reminderId) &&
    reminderId > 0 &&
    Number.isInteger(state.editingReminderRevision) &&
    state.editingReminderRevision > 0
  ) {
    payload.expected_revision = state.editingReminderRevision;
  }

  return payload;
}

function buildPreviewPayload() {
  const payload = buildRequestPayload();
  const reminderId = Number(elements.reminderId.value);

  if (Number.isInteger(reminderId) && reminderId > 0) {
    payload.reminder_id = reminderId;
  }

  return payload;
}

function applySchedulePayload(payload, scheduleType) {
  if (scheduleType === "every_hours") {
    payload.interval_hours = numberOrNull(elements.intervalHours.value);
    payload.window_end = usesHourlyWindow() ? elements.windowEnd.value : null;
  }

  if (scheduleType === "every_days") {
    payload.interval_days = numberOrNull(elements.intervalDays.value);
  }

  if (scheduleType === "every_week") {
    payload.interval_weeks = numberOrNull(elements.intervalWeeks.value);
    payload.day_of_week = elements.dayOfWeek.value || null;
  }

  if (scheduleType === "monthly_weekday") {
    payload.month_week_number = numberOrNull(elements.monthWeekNumber.value);
    payload.day_of_week = elements.monthDayOfWeek.value || null;
  }

  if (scheduleType === "monthly_day") {
    payload.month_day = numberOrNull(elements.monthDay.value);
  }
}

function numberOrNull(value) {
  if (value === "") {
    return null;
  }

  return Number(value);
}

function isPositiveIntegerValue(value) {
  if (value === "") {
    return false;
  }

  const number = Number(value);
  return Number.isInteger(number) && number >= 1;
}

function hasValidStartAtValue() {
  syncStartAtFromParts();

  if (!elements.startAt.value) {
    return false;
  }

  const date = new Date(elements.startAt.value);

  return !Number.isNaN(date.getTime());
}

function getStartAtValidationMessage(missing) {
  if (missing.length === 1) {
    const [field] = missing;
    if (field === elements.startTime) {
      return "Укажи время напоминания.";
    }
    if (field === elements.startDate) {
      return "Выбери дату напоминания.";
    }
    if (field === elements.yearlyMonth) {
      return "Укажи месяц ежегодного напоминания.";
    }
    if (field === elements.yearlyDay) {
      return "Укажи день ежегодного напоминания.";
    }
  }

  if (!isRepeatingEdit() || isHourlyReminder()) {
    return "Выбери дату и время напоминания.";
  }

  if (isYearlyDateReminder()) {
    return "Выбери дату и время ежегодного напоминания.";
  }

  return "Укажи время напоминания.";
}

function showTimezoneError(message) {
  hideStatus("settings");
  setFieldError(elements.chatTimezoneName, message);
  elements.chatTimezoneName.focus();
  byId("chat-timezone-name-error").scrollIntoView({ block: "nearest" });
}

function validateTimezoneForm() {
  if (!elements.chatTimezoneName.value.trim()) {
    showTimezoneError("Укажи часовой пояс чата.");
    return false;
  }

  return true;
}

function validateReminderForm({ reveal = true } = {}) {
  clearFieldErrors();
  const errors = getReminderFormErrors();
  state.hasLocalErrors = errors.size > 0;
  showReminderErrors(errors, { reveal });
  return !state.hasLocalErrors;
}

function addFieldIssue(errors, field, message) {
  const previous = errors.get(field);
  errors.set(field, previous ? `${previous}\n${message}` : message);
}

function showReminderErrors(errors, { reveal, unassigned = [] }) {
  for (const [field, message] of errors) {
    if (field === elements.startAt) {
      setStartAtError(message, getMissingStartAtFields());
    } else if (field === elements.startDate) {
      setStartAtError(message, [field]);
    } else if (field !== elements.timezoneName) {
      setFieldError(field, message);
    }
  }

  // A hidden or read-only field cannot point the user to an inline correction.
  const general = errors.get(elements.timezoneName) ||
    (unassigned.length ? buildValidationErrorMessage(unassigned) : "");
  if (general || errors.size > 1) {
    showStatus(general || "Проверь выделенные поля.", "error", "form", { reveal });
  } else {
    hideStatus("form");
  }
  if (reveal && errors.size) {
    const firstInvalid = elements.form.querySelector(
      '[aria-invalid="true"]:not(:disabled):not([type="hidden"])',
    );
    firstInvalid?.focus();
    firstInvalid?.scrollIntoView({ block: "nearest" });
  }
}

function getMissingStartAtFields() {
  return getStartAtFieldElements().filter((field) => !field.disabled && !field.value);
}

function getReminderFormErrors() {
  const errors = new Map();
  const scheduleType = elements.scheduleType.value;
  const reminderText = elements.reminderText.value.trim();
  const isWeather = getReminderKind() === REMINDER_KIND_WEATHER;
  const weatherLocations = isWeather
    ? parseUniqueWeatherLocations(reminderText)
    : [];
  const reminderTextMaxLength = getReminderTextMaxLength();

  if (!reminderText || (isWeather && !weatherLocations.length)) {
    addFieldIssue(errors, elements.reminderText, getReminderTextRequiredMessage());
  }

  if (Array.from(reminderText).length > reminderTextMaxLength) {
    const subject = isWeather ? "список" : "текст";
    addFieldIssue(errors, elements.reminderText, `Сократи ${subject} до ${reminderTextMaxLength} символов.`);
  }

  const weatherLocationMaxCount = getWeatherLocationMaxCount();
  if (isWeather && weatherLocations.length > weatherLocationMaxCount) {
    addFieldIssue(
      errors, elements.reminderText,
      `Оставь до ${weatherLocationMaxCount} населённых пунктов.`,
    );
  }

  const weatherLocationMaxLength = getWeatherLocationMaxLength();
  const overlongWeatherLocation = weatherLocations.find(
    (location) => location.length > weatherLocationMaxLength,
  );
  if (overlongWeatherLocation) {
    addFieldIssue(
      errors, elements.reminderText,
      `Сократи «${buildTextExcerpt(overlongWeatherLocation, 24)}» до ${weatherLocationMaxLength} символов.`,
    );
  }

  if (
    elements.requiresCompletion?.checked &&
    !elements.completionRepeatInterval?.value
  ) {
    errors.set(elements.completionRepeatInterval, "Выбери интервал повтора.");
  }

  if (!hasValidStartAtValue()) {
    errors.set(elements.startAt, getStartAtValidationMessage(getMissingStartAtFields()));
  }

  if (!elements.timezoneName.value.trim()) {
    errors.set(elements.timezoneName, "Укажи часовой пояс чата в настройках.");
  }

  addScheduleValidationErrors(errors, scheduleType);

  return errors;
}

function addScheduleValidationErrors(errors, scheduleType) {
  if (scheduleType === "every_hours") {
    // The server can confirm a successful create even if a retry crosses midnight.
    const retry = state.pendingCreateRequest &&
      state.pendingCreateRequest.fingerprint === JSON.stringify(buildRequestPayload());
    if (
      !retry && elements.startAt.value && elements.startDate.value < todayInReminderTimezone() &&
      !hourlyScheduleUnchanged()
    ) {
      errors.set(elements.startDate, HOURLY_DATE_ERROR);
    }
    if (!isPositiveIntegerValue(elements.intervalHours.value)) {
      errors.set(elements.intervalHours, "Введи целое число от 1.");
    } else if (elements.intervalHours.validity.rangeOverflow) {
      errors.set(elements.intervalHours, `Введи число не больше ${elements.intervalHours.max}.`);
    }
    if (usesHourlyWindow()) {
      const start = elements.startTime.value;
      const end = elements.windowEnd.value;
      if (!end) {
        errors.set(elements.windowEnd, "Укажи время окончания.");
      } else if (start >= end) {
        errors.set(elements.windowEnd, "Выбери время позже начала в тот же день.");
      }
    }
  }

  if (
    scheduleType === "every_days" &&
    !isPositiveIntegerValue(elements.intervalDays.value)
  ) {
    errors.set(elements.intervalDays, "Введи целое число от 1.");
  }

  if (scheduleType === "every_week") {
    if (!isPositiveIntegerValue(elements.intervalWeeks.value)) {
      errors.set(elements.intervalWeeks, "Введи целое число от 1.");
    }

    if (!elements.dayOfWeek.value) {
      errors.set(elements.dayOfWeek, "Выбери день недели.");
    }
  }

  if (scheduleType === "monthly_weekday") {
    if (!elements.monthWeekNumber.value) {
      errors.set(elements.monthWeekNumber, "Выбери номер.");
    }

    if (!elements.monthDayOfWeek.value) {
      errors.set(elements.monthDayOfWeek, "Выбери день недели.");
    }
  }

  if (scheduleType === "monthly_day" && !elements.monthDay.value) {
    errors.set(elements.monthDay, "Выбери число месяца.");
  }
}

function setDefaultStartAtIfEmpty() {
  if (!elements.startAt.value) {
    setDefaultStartAt();
  }
}

function todayInReminderTimezone() {
  const timezoneName = elements.timezoneName.value || state.context?.timezone_name;
  return toDateTimeLocalValue(new Date(), timezoneName).slice(0, 10);
}

function defaultStartAt() {
  if (isHourlyReminder()) {
    return `${todayInReminderTimezone()}T08:00`;
  }
  const date = new Date();
  date.setMinutes(date.getMinutes() + DEFAULT_START_OFFSET_MINUTES);
  date.setSeconds(0, 0);

  const timezoneName = elements.timezoneName.value || state.context?.timezone_name;
  return toDateTimeLocalValue(date, timezoneName);
}

function setDefaultStartAt() {
  state.startDateEdited = false;
  state.startTimeEdited = false;
  state.usingHourlyDefaults = isHourlyReminder();
  setStartAtValue(defaultStartAt());
}

function updateStartDefaultsForSchedule() {
  if (isEditMode() || state.usingHourlyDefaults === isHourlyReminder()) return;
  state.usingHourlyDefaults = isHourlyReminder();
  const [date, time] = defaultStartAt().split("T");
  if (!state.startDateEdited) elements.startDate.value = date;
  if (!state.startTimeEdited) elements.startTime.value = time;
  syncStartAtFromParts();
}

function getEditedHourlyReminder() {
  if (!isEditMode() || !isHourlyReminder()) return null;
  return state.reminders.find((item) => String(item.id) === elements.reminderId.value);
}

function hourlyTimingChanged(original) {
  return elements.startTime.value !== original.start_at.slice(11, 16) ||
    elements.intervalHours.valueAsNumber !== original.interval_hours ||
    (usesHourlyWindow() ? elements.windowEnd.value : null) !== (original.window_end || null);
}

function hourlyScheduleUnchanged() {
  const original = getEditedHourlyReminder();
  return original && elements.startDate.value === original.start_at.slice(0, 10) &&
    !hourlyTimingChanged(original);
}

function updateHourlyStartDate() {
  const original = getEditedHourlyReminder();
  if (!original || state.startDateEdited) return;
  const date = original.start_at.slice(0, 10);
  const today = todayInReminderTimezone();
  if (date < today) {
    // Reverting the timing also restores the saved anchor for a text-only edit.
    elements.startDate.value = hourlyTimingChanged(original) ? today : date;
    syncStartAtFromParts();
  }
}

function openCreateForm() {
  rememberListPosition({ focusTarget: "create" });
  resetForm();
  showScreen("form");
}

function openReminderEditor(reminder, focusTarget = "card") {
  rememberListPosition({
    reminderId: reminder.id,
    focusTarget,
  });
  startEdit(reminder);
  showScreen("form");
}

function cancelForm() {
  resetForm();
  showListAndRestoreFocus();
}

function openSettings() {
  rememberListPosition({ focusTarget: "settings" });
  elements.chatTimezoneName.value = state.context?.timezone_name || "";
  renderDeviceTimezoneSuggestion();
  showScreen("settings");
}

function closeSettings() {
  elements.chatTimezoneName.value = state.context?.timezone_name || "";
  hideStatus("settings");
  showListAndRestoreFocus();
}

function startEdit(reminder) {
  elements.completionEditHint.hidden = !reminder.awaiting_completion;
  state.startDateEdited = false;
  state.pendingCreateRequest = null;
  state.editingReminderRevision = Number(reminder.revision);
  elements.reminderId.value = reminder.id;
  elements.formTitle.textContent = "Редактировать напоминание";
  if (elements.reminderKind) {
    elements.reminderKind.value = reminder.reminder_kind || REMINDER_KIND_TEXT;
  }

  elements.reminderText.value = reminder.reminder_text;

  updateReminderKindFields();

  elements.scheduleType.value = reminder.schedule_type;
  setStartAtValue(
    // start_at keeps the chosen local schedule, including a skipped DST time.
    reminder.start_at.slice(0, 16),
  );
  elements.timezoneName.value = reminder.timezone_name;
  elements.intervalHours.value = reminder.interval_hours || "";
  elements.useHourlyWindow.checked = Boolean(reminder.window_end);
  elements.windowEnd.value = reminder.window_end || elements.windowEnd.defaultValue;
  elements.intervalDays.value = reminder.interval_days || "";
  elements.intervalWeeks.value = reminder.interval_weeks || "";
  elements.dayOfWeek.value = reminder.day_of_week || "";
  elements.monthDayOfWeek.value = reminder.day_of_week || "";
  elements.monthWeekNumber.value = reminder.month_week_number || "";
  elements.monthDay.value = reminder.month_day ?? "";
  if (elements.deleteAfterTwoDays) {
    elements.deleteAfterTwoDays.checked = Boolean(
      reminder.delete_after_two_days,
    );
  }
  if (elements.requiresCompletion) {
    elements.requiresCompletion.checked = Boolean(reminder.requires_completion);
  }
  if (elements.completionRepeatInterval) {
    elements.completionRepeatInterval.value = reminder.repeat_interval_minutes
      ? String(reminder.repeat_interval_minutes)
      : "";
  }
  updateCompletionFields();
  elements.saveButton.textContent = "Сохранить изменения";
  elements.cancelEditButton.hidden = false;

  hidePreview();
  clearFieldErrors();
  updateConditionalFields();
  updateFormEditability();
  renderStartAtHint();
  renderNextNotification(
    reminder.next_run_at,
    reminder.timezone_name || state.context?.timezone_name,
    reminder.next_run_notice,
  );
}

function resetForm() {
  elements.completionEditHint.hidden = true;
  state.editingReminderRevision = null;
  state.pendingCreateRequest = null;
  elements.form.reset();
  elements.reminderId.value = "";
  elements.formTitle.textContent = "Создать напоминание";
  updateReminderKindFields();
  if (elements.deleteAfterTwoDays) {
    elements.deleteAfterTwoDays.checked = false;
  }
  if (elements.requiresCompletion) {
    elements.requiresCompletion.checked = false;
  }
  if (elements.completionRepeatInterval) {
    elements.completionRepeatInterval.value = "";
  }
  elements.timezoneName.value = state.context?.timezone_name || "";
  setDefaultStartAt();
  elements.saveButton.textContent = "Создать";
  elements.cancelEditButton.hidden = true;

  hideStatus("form");
  hidePreview();
  hideNextNotification();
  clearFieldErrors();
  updateConditionalFields();
  updateCompletionFields();
  updateFormEditability();
  renderStartAtHint();
}

function isEditRevisionConflict(error, reminderId) {
  if (!reminderId || error?.status !== 409) {
    return false;
  }

  return (
    (error.method === "PUT" &&
      error.path === `/api/tma/reminders/${reminderId}`) ||
    (error.method === "POST" &&
      error.path === "/api/tma/reminder-preview")
  );
}

async function refreshEditingReminderAfterConflict(reminderId) {
  await refreshReminderList();

  const freshReminder = state.reminders.find(
    (reminder) => Number(reminder.id) === Number(reminderId),
  );
  if (!freshReminder) {
    throw new ApiRequestError("Reminder not found.", {
      status: 404,
      path: `/api/tma/reminders/${reminderId}`,
      method: "GET",
    });
  }

  const freshRevision = Number(freshReminder.revision);
  if (!Number.isInteger(freshRevision) || freshRevision < 1) {
    throw new ApiRequestError("Invalid reminder revision.", {
      code: "invalid_response",
      path: "/api/tma/reminders",
      method: "GET",
    });
  }

  state.editingReminderRevision = freshRevision;
  hidePreview();
  markNextNotificationForPreview();
  showStatus(EDIT_CONFLICT_RECOVERED_MESSAGE, "info", "form");
}

async function refreshReminderList() {
  const reminders = await apiRequest("/api/tma/reminders");
  state.reminders = sortReminders(reminders);
  renderReminders();
}

async function requestWithEditConflictRefresh(reminderId, action) {
  try {
    return await action();
  } catch (error) {
    if (!isEditRevisionConflict(error, reminderId)) {
      throw error;
    }

    await refreshEditingReminderAfterConflict(reminderId);
    return null;
  }
}

async function previewReminder() {
  hideStatus();
  clearFieldErrors();

  if (!validateReminderForm()) {
    return;
  }

  const reminderId = elements.reminderId.value;

  return withReminderFormPending(
    elements.previewButton,
    "Рассчитываем…",
    async () => {
      const preview = await requestWithEditConflictRefresh(reminderId, () =>
        apiRequest("/api/tma/reminder-preview", {
          method: "POST",
          body: JSON.stringify(buildPreviewPayload()),
        }),
      );

      if (!preview) {
        return;
      }

      const delivery = showPreview(preview);
      renderNextNotification(
        preview.next_run_at,
        preview.timezone_name ||
          elements.timezoneName.value ||
          state.context?.timezone_name,
        preview.next_run_notice,
      );
      // The full text may span several screens. Prioritize the time if space runs out.
      elements.saveButton.scrollIntoView({ block: "nearest" });
      delivery.scrollIntoView({ block: "nearest" });
    },
  );
}

async function saveTimezone(
  statusMessage = "Часовой пояс чата обновлён",
  button = elements.timezoneSaveButton,
) {
  hideStatus("settings");
  clearFieldErrors();

  if (!validateTimezoneForm()) {
    return;
  }

  const timezoneName = elements.chatTimezoneName.value.trim();
  const idleText = button.textContent;
  button.textContent = "Сохраняем…";
  elements.timezoneForm.setAttribute("aria-busy", "true");
  elements.chatTimezoneName.disabled = true;
  try {
    const timezone = await apiRequest("/api/tma/timezone", {
      method: "PUT",
      body: JSON.stringify({
        timezone_name: timezoneName,
      }),
    });

    state.context.timezone_name = timezone.timezone_name;
    elements.timezoneName.value = timezone.timezone_name;
    elements.chatTimezoneName.value = timezone.timezone_name;

    renderContext();
    renderReminders();
    showStatus(
      `${statusMessage} (${timezone.timezone_name}). Изменение касается только новых напоминаний.`,
      "success",
      "settings",
    );
  } finally {
    button.textContent = idleText;
    renderDeviceTimezoneSuggestion();
    elements.chatTimezoneName.disabled = false;
    elements.timezoneForm.setAttribute("aria-busy", "false");
  }
}

async function useDeviceTimezone() {
  const deviceTimezone = getDeviceTimezone();

  if (!deviceTimezone) {
    showStatus("Не удалось определить часовой пояс устройства. Укажи его вручную.", "error");
    return;
  }

  elements.chatTimezoneName.value = deviceTimezone;
  await saveTimezone(
    "Для чата выбран часовой пояс устройства",
    elements.useDeviceTimezoneButton,
  );
  if (elements.deviceTimezoneBlock.disabled) {
    elements.settingsScreenTitle.focus({ preventScroll: true });
  }
}

async function saveReminder() {
  hideStatus("form");
  clearFieldErrors();

  if (!validateReminderForm()) {
    return;
  }

  const reminderId = elements.reminderId.value;
  const isEdit = Boolean(reminderId);
  const path = isEdit
    ? `/api/tma/reminders/${reminderId}`
    : "/api/tma/reminders";
  const method = isEdit ? "PUT" : "POST";
  const payload = buildRequestPayload();
  const requestHeaders = isEdit
    ? {}
    : { "Idempotency-Key": getCreateIdempotencyKey(payload) };

  return withReminderFormPending(
    elements.saveButton,
    isEdit ? "Сохраняем…" : "Создаём…",
    async () => {
      const savedReminder = await requestWithEditConflictRefresh(
        reminderId,
        () =>
          apiRequest(path, {
            method,
            headers: requestHeaders,
            body: JSON.stringify(payload),
          }),
      );

      if (!savedReminder) {
        return;
      }

      if (
        !Number.isInteger(savedReminder.id) ||
        savedReminder.id < 1 ||
        !Number.isInteger(savedReminder.revision) ||
        savedReminder.revision < 1 ||
        typeof savedReminder.reminder_text !== "string" ||
        typeof savedReminder.schedule_type !== "string" ||
        typeof savedReminder.start_at !== "string" ||
        typeof savedReminder.timezone_name !== "string"
      ) {
        throw new ApiRequestError("Invalid reminder response.", {
          code: "invalid_response",
          path,
          method,
        });
      }

      state.reminders = sortReminders([
        ...state.reminders.filter(
          (reminder) => Number(reminder.id) !== Number(savedReminder.id),
        ),
        savedReminder,
      ]);
      renderReminders();
      resetForm();
      showListAndRestoreFocus({
        reminderId: savedReminder.id,
        mode: isEdit ? "edit" : "create",
      });
      showReminderStatus(
        savedReminder.id,
        isEdit ? "Напоминание обновлено." : "Напоминание создано.",
      );
    },
  );
}

function createClientRequestId() {
  if (typeof window.crypto?.randomUUID === "function") {
    return window.crypto.randomUUID();
  }

  if (typeof window.crypto?.getRandomValues === "function") {
    const randomBytes = new Uint8Array(16);
    window.crypto.getRandomValues(randomBytes);
    const randomPart = Array.from(randomBytes, (value) =>
      value.toString(16).padStart(2, "0"),
    ).join("");
    return `tma-${randomPart}`;
  }

  throw new Error(
    "Не удалось создать напоминание. Скопируй текст и открой Незабудку заново.",
  );
}

function getCreateIdempotencyKey(payload) {
  const fingerprint = JSON.stringify(payload);

  if (state.pendingCreateRequest?.fingerprint !== fingerprint) {
    state.pendingCreateRequest = {
      fingerprint,
      key: createClientRequestId(),
    };
  }

  return state.pendingCreateRequest.key;
}

function showDeleteConfirmation(reminder, invoker) {
  return new Promise((resolve) => {
    const overlay = document.createElement("div");
    overlay.className = "modal-backdrop";

    const dialog = document.createElement("section");
    dialog.className = "modal-card";
    dialog.setAttribute("role", "dialog");
    dialog.setAttribute("aria-modal", "true");
    dialog.setAttribute("aria-labelledby", "delete-confirmation-title");
    dialog.setAttribute("aria-describedby", "delete-confirmation-description");

    const title = createTextElement("h2", "", "Удалить напоминание?");
    title.id = "delete-confirmation-title";

    const consequences = [];
    if (isGroupChat()) consequences.push("Напоминание удалится у всех в чате.");
    if (reminder.schedule_type !== "once" || reminder.requires_completion) {
      consequences.push("Все повторы прекратятся.");
    }
    consequences.push("Отменить удаление нельзя.");
    const text = createTextElement("p", "modal-text", consequences.join(" "));
    text.id = "delete-confirmation-description";
    text.append(
      createTextElement(
        "span",
        "modal-excerpt",
        buildTextExcerpt(reminder.reminder_text, DELETE_CONFIRMATION_EXCERPT_MAX_LENGTH),
      ),
    );

    const actions = document.createElement("div");
    actions.className = "modal-actions";

    const cancelButton = createButton("secondary-button", "Отмена", () =>
      close(false),
    );
    const confirmButton = createButton("danger-button", "Удалить", () =>
      close(true),
    );
    cancelButton.setAttribute("data-modal-button", "");
    confirmButton.setAttribute("data-modal-button", "");

    let isClosed = false;

    function close(result) {
      if (isClosed) {
        return;
      }
      isClosed = true;
      document.removeEventListener("keydown", handleKeyDown);
      overlay.remove();
      elements.app.removeAttribute("inert");
      document.body.classList.remove("modal-open");

      if (!result && invoker?.isConnected) {
        invoker.focus({ preventScroll: true });
      }
      resolve(result);
    }

    function handleKeyDown(event) {
      if (event.key === "Escape") {
        event.preventDefault();
        close(false);
        return;
      }

      if (event.key !== "Tab") {
        return;
      }

      if (event.shiftKey && document.activeElement === cancelButton) {
        event.preventDefault();
        confirmButton.focus();
      } else if (!event.shiftKey && document.activeElement === confirmButton) {
        event.preventDefault();
        cancelButton.focus();
      }
    }

    overlay.addEventListener("click", (event) => {
      if (event.target === overlay) {
        close(false);
      }
    });
    document.addEventListener("keydown", handleKeyDown);

    actions.append(cancelButton, confirmButton);
    dialog.append(title, text, actions);
    overlay.append(dialog);
    elements.app.setAttribute("inert", "");
    document.body.classList.add("modal-open");
    document.body.append(overlay);
    cancelButton.focus();
  });
}

async function deleteReminder(reminder, invoker) {
  if (state.isBusy) {
    return;
  }

  hideStatus("list");
  state.listScrollY = window.scrollY;

  const oldIndex = state.reminders.findIndex(
    (item) => Number(item.id) === Number(reminder.id),
  );

  const confirmed = await showDeleteConfirmation(reminder, invoker);

  if (!confirmed) {
    return;
  }

  let shouldRestoreInvokerFocus = false;
  const card = invoker.closest(".reminder-card");
  card.setAttribute("aria-busy", "true");
  setBusy(true);
  showReminderStatus(reminder.id, "Удаляем…", "info");
  revealStatus(elements.listStatus);
  try {
    const deleteQuery = new URLSearchParams({
      expected_revision: String(reminder.revision),
    });
    await apiRequest(`/api/tma/reminders/${reminder.id}?${deleteQuery}`, {
      method: "DELETE",
    });

    state.reminders = state.reminders.filter(
      (item) => Number(item.id) !== Number(reminder.id),
    );
    const nextReminder =
      state.reminders[oldIndex] ||
      state.reminders[Math.max(0, oldIndex - 1)] ||
      null;
    renderReminders();
    showReminderStatus(nextReminder?.id, "Напоминание удалено.");
    restoreListPositionAndFocus({
      reminderId: nextReminder?.id,
      mode: "delete",
      fallbackTarget: elements.createReminderButton,
    });
  } catch (error) {
    if (error?.status === 409) {
      try {
        await refreshReminderList();
        showReminderStatus(
          reminder.id,
          "Напоминание уже изменили. Список обновлён. Проверь напоминание и, если нужно, повтори удаление.",
          "info",
        );
        restoreListPositionAndFocus({
          reminderId: reminder.id,
          fallbackTarget: elements.createReminderButton,
        });
      } catch (refreshError) {
        handleError(refreshError);
        shouldRestoreInvokerFocus = true;
      }
    } else {
      handleError(error);
      shouldRestoreInvokerFocus = true;
    }
  } finally {
    card.removeAttribute("aria-busy");
    setBusy(false);
    if (shouldRestoreInvokerFocus && invoker?.isConnected) {
      window.requestAnimationFrame(() =>
        invoker.focus({ preventScroll: true }),
      );
    }
  }
}

function renderDeliveryTime(element, value, timezoneName) {
  const date = new Date(value);
  if (!value || Number.isNaN(date.getTime())) {
    element.textContent = formatDateTime(value, timezoneName);
    return;
  }

  const timeZone = timezoneName || undefined;
  const time = date.toLocaleTimeString("ru-RU", { timeZone, timeStyle: "short" });
  const day = date.toLocaleDateString("ru-RU", { timeZone, dateStyle: "medium" });
  const delivery = document.createElement("time");
  delivery.dateTime = value;
  delivery.append(
    createTextElement("strong", "delivery-time", time),
    ` · ${day}`,
  );
  element.replaceChildren(delivery);
  if (shouldShowTimezoneSuffix(timezoneName)) {
    element.append(" ", createTextElement("span", "delivery-timezone", timezoneName));
  }
}

function createCardTime(value, timezoneName) {
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) {
    return document.createTextNode("некорректная дата");
  }

  const parts = new Intl.DateTimeFormat("ru-RU", {
    timeZone: timezoneName || undefined,
    hourCycle: "h23",
    hour: "2-digit",
    minute: "2-digit",
    day: "numeric",
    month: "long",
    year: "numeric",
  }).formatToParts(date);
  const { hour, minute, day, month, year } = Object.fromEntries(
    parts.map(({ type, value }) => [type, value]),
  );
  const time = createTextElement(
    "time",
    "delivery-time",
    `${hour}:${minute} · ${day} ${month} ${year}`,
  );
  time.dateTime = value;
  return time;
}

function shouldShowTimezoneSuffix(timezoneName) {
  const currentTimezoneName = state.context?.timezone_name;

  return Boolean(
    timezoneName && currentTimezoneName && timezoneName !== currentTimezoneName,
  );
}

function formatDateTime(value, timezoneName) {
  if (!value) {
    return "не запланировано";
  }

  const date = new Date(value);

  if (Number.isNaN(date.getTime())) {
    return "некорректная дата";
  }

  const options = {
    dateStyle: "medium",
    timeStyle: "short",
  };

  if (timezoneName) {
    options.timeZone = timezoneName;
  }

  return new Intl.DateTimeFormat("ru-RU", options).format(date);
}

function toDateTimeLocalValue(value, timezoneName) {
  const date = new Date(value);

  if (Number.isNaN(date.getTime())) {
    return "";
  }

  if (!timezoneName) {
    const offsetMs = date.getTimezoneOffset() * 60 * 1000;
    return new Date(date.getTime() - offsetMs).toISOString().slice(0, 16);
  }

  try {
    const parts = new Intl.DateTimeFormat("en-CA", {
      timeZone: timezoneName,
      year: "numeric",
      month: "2-digit",
      day: "2-digit",
      hour: "2-digit",
      minute: "2-digit",
      hourCycle: "h23",
    }).formatToParts(date);

    const values = Object.fromEntries(
      parts
        .filter((part) => part.type !== "literal")
        .map((part) => [part.type, part.value]),
    );

    return `${values.year}-${values.month}-${values.day}T${values.hour}:${values.minute}`;
  } catch {
    const offsetMs = date.getTimezoneOffset() * 60 * 1000;
    return new Date(date.getTime() - offsetMs).toISOString().slice(0, 16);
  }
}

async function handleAsync(action) {
  if (state.isBusy) {
    return;
  }

  const previousScreen = state.currentScreen;
  const previousFocus = document.activeElement;
  setBusy(true);

  try {
    await action();
  } catch (error) {
    handleError(error);
  } finally {
    setBusy(false);
    if (
      state.currentScreen === previousScreen &&
      document.activeElement === document.body &&
      previousFocus?.isConnected
    ) {
      previousFocus.focus({ preventScroll: true });
    }
  }
}

function on(element, eventName, handler) {
  element?.addEventListener(eventName, handler);
}

function positionTooltip() {
  const help = state.openTooltip;
  if (!help) return;

  const tooltip = help.querySelector('[role="tooltip"]');
  const { top, bottom } = help.closest(".auto-delete-field").getBoundingClientRect();
  const spaceBelow = window.innerHeight - bottom;
  tooltip.classList.toggle("opens-below", top < tooltip.offsetHeight && spaceBelow > top);
}

function closeTooltip() {
  if (!state.openTooltip) return;
  delete state.openTooltip.dataset.open;
  state.openTooltip = null;
}

function showTooltip(help, source) {
  closeTooltip();
  state.openTooltip = help;
  help.dataset.open = source;
  positionTooltip();
}

for (const help of document.querySelectorAll(".auto-delete-help")) {
  const button = help.querySelector("button");
  on(button, "focus", () => {
    if (help.dataset.open !== "click") showTooltip(help, "focus");
  });
  on(help, "focusout", (event) => {
    if (state.openTooltip === help && !help.contains(event.relatedTarget)) closeTooltip();
  });
  on(button, "click", () => {
    button.focus({ preventScroll: true });
    if (help.dataset.open === "click") closeTooltip();
    else showTooltip(help, "click");
  });
}

on(window, "scroll", positionTooltip);
on(window, "resize", positionTooltip);
on(document, "click", (event) => {
  if (state.openTooltip && !state.openTooltip.contains(event.target)) closeTooltip();
});
on(document, "keydown", (event) => {
  const help = state.openTooltip;
  if (event.key !== "Escape" || !help) return;
  if (help.contains(document.activeElement)) {
    help.querySelector("button").focus({ preventScroll: true });
  }
  closeTooltip();
});

function onSubmit(form, action) {
  on(form, "submit", (event) => {
    event.preventDefault();
    handleAsync(action);
  });
}

function clearStartAtErrorAndSync() {
  clearStartAtError();
  syncStartAtFromParts();
}

function isReminderScheduleField(element) {
  return [
    elements.startDate,
    elements.startTime,
    elements.yearlyMonth,
    elements.yearlyDay,
    elements.intervalHours,
    elements.useHourlyWindow,
    elements.windowEnd,
    elements.intervalDays,
    elements.intervalWeeks,
    elements.dayOfWeek,
    elements.monthDayOfWeek,
    elements.monthWeekNumber,
    elements.monthDay,
  ].includes(element);
}

function handleReminderFormChange(event) {
  hidePreview();

  if (event.target === elements.startDate) state.startDateEdited = true;
  if (event.target === elements.startTime) state.startTimeEdited = true;
  const scheduleChanged = isReminderScheduleField(event.target);
  if (scheduleChanged) updateHourlyStartDate();

  if (state.hasLocalErrors) {
    validateReminderForm({ reveal: false });
  } else if (state.serverValidation) {
    const { issues, payload } = state.serverValidation;
    const current = buildRequestPayload();
    const remaining = issues.filter((issue) => {
      const field = getValidationFieldName(issue);
      return current[field] === payload[field];
    });
    if (!remaining.length) {
      state.serverValidation = null;
      clearReminderErrors();
      hideStatus("form");
    } else if (remaining.length !== issues.length) {
      state.serverValidation.issues = remaining;
      showServerValidation(remaining, { reveal: false });
    }
  }

  if (!elements.reminderId.value && state.pendingCreateRequest) {
    const currentFingerprint = JSON.stringify(buildRequestPayload());
    if (currentFingerprint !== state.pendingCreateRequest.fingerprint) {
      state.pendingCreateRequest = null;
    }
  }

  if (scheduleChanged) {
    renderScheduleHint();
    markNextNotificationForPreview();
  }
}

function handleActionBlockPointerDown(event) {
  const openBlock = state.openActionBlock;
  if (openBlock && !openBlock.wrapper.contains(event.target)) {
    closeActionBlock({ restoreFocus: false });
  }
}

function handleActionBlockFocus(event) {
  const openBlock = state.openActionBlock;
  if (openBlock && !openBlock.wrapper.contains(event.target)) {
    closeActionBlock({ restoreFocus: false });
  }
}

function handleActionBlockKeyDown(event) {
  if (event.key === "Escape" && state.openActionBlock) {
    event.preventDefault();
    closeActionBlock({ restoreFocus: true });
  }
}

on(elements.reloadButton, "click", bootstrapApp);
on(elements.retryBootstrapButton, "click", bootstrapApp);
on(elements.copyAppCommandButton, "click", copyAppCommand);
on(elements.createReminderButton, "click", openCreateForm);
on(elements.settingsButton, "click", openSettings);
on(elements.formBackButton, "click", cancelForm);
on(elements.settingsBackButton, "click", closeSettings);
on(elements.chatTimezoneName, "input", () => {
  if (elements.chatTimezoneName.hasAttribute("aria-invalid")) {
    hideStatus("settings");
  }
});
on(elements.themeToggleButton, "click", toggleTheme);
on(elements.reminderText, "input", updateReminderTextCounter);
// Native validation can stop submission before the form handler runs.
on(elements.chatTimezoneName, "invalid", (event) => {
  event.preventDefault();
  validateTimezoneForm();
});
for (const field of [
  elements.reminderText, elements.startDate, elements.startTime,
  elements.intervalHours, elements.windowEnd,
  elements.intervalDays, elements.intervalWeeks,
]) {
  on(field, "invalid", (event) => {
    event.preventDefault();
    if (field === elements.form.querySelector("input:invalid, select:invalid, textarea:invalid")) {
      validateReminderForm();
    }
  });
}
on(elements.startAt, "input", clearStartAtError);
on(elements.startDate, "input", clearStartAtErrorAndSync);
on(elements.startTime, "input", clearStartAtErrorAndSync);
on(elements.yearlyMonth, "change", () => {
  fillYearlyDayOptions(elements.yearlyDay.value);
  clearStartAtErrorAndSync();
});
on(elements.yearlyDay, "change", clearStartAtErrorAndSync);
on(elements.scheduleType, "change", () => {
  updateStartDefaultsForSchedule();
  updateConditionalFields();
  updateCompletionFields();
  updateFormEditability();
  renderStartAtHint();
  hidePreview();
});
on(elements.useHourlyWindow, "change", () => {
  updateConditionalFields();
});
on(elements.reminderKind, "change", () => {
  updateReminderKindFields();
  hidePreview();
});
on(elements.requiresCompletion, "change", () => {
  updateCompletionFields();
  hidePreview();
});
on(elements.deleteAfterTwoDays, "change", () => {
  updateCompletionFields();
  hidePreview();
});
on(elements.form, "input", handleReminderFormChange);
on(elements.form, "change", handleReminderFormChange);
on(elements.previewButton, "click", () => handleAsync(previewReminder));
on(elements.useDeviceTimezoneButton, "click", () =>
  handleAsync(useDeviceTimezone),
);
on(elements.cancelEditButton, "click", cancelForm);
onSubmit(elements.form, saveReminder);
onSubmit(elements.timezoneForm, saveTimezone);
document.addEventListener("pointerdown", handleActionBlockPointerDown);
document.addEventListener("focusin", handleActionBlockFocus);
document.addEventListener("keydown", handleActionBlockKeyDown);

initTheme();
updateReminderKindFields();
updateFormEditability();
window.setTimeout(bootstrapApp, 0);
