"use strict";
const $ = (id) => document.getElementById(id);
const statusMessage = (text) => { $("status").textContent = text; };
let polling = false;
let flowVersion = 0;
let loginOptions = {telegram: false, google: false};

function restoreLoginButtons() {
  $("telegram").disabled = !loginOptions.telegram;
  $("google").disabled = !loginOptions.google;
}

async function api(path, body) {
  const options = {credentials: "same-origin", cache: "no-store"};
  if (body !== undefined) {
    options.method = "POST";
    options.headers = {"Content-Type": "application/json"};
    options.body = JSON.stringify(body);
  }
  const response = await fetch(`/api/v1${path}`, options);
  if (!response.ok) {
    const error = new Error("Не удалось выполнить запрос. Попробуйте ещё раз.");
    error.status = response.status;
    throw error;
  }
  return response.json();
}

function rubles(kopecks) {
  const amount = BigInt(kopecks);
  const whole = new Intl.NumberFormat("ru-RU").format(amount / 100n);
  const fractional = String(amount % 100n).padStart(2, "0");
  return `${whole},${fractional} ₽`;
}

async function checkTelegram(challengeId, version) {
  if (!polling || version !== flowVersion) return;
  try {
    const result = await api("/auth/telegram/status", {challenge_id: challengeId});
    if (version !== flowVersion) return;
    if (result.status === "approved") {
      await api("/auth/telegram/finish", {challenge_id: challengeId});
      window.location.replace("/account");
      return;
    }
    if (result.status === "expired") {
      polling = false;
      restoreLoginButtons();
      statusMessage("Срок действия кода истёк. Начните вход заново.");
      return;
    }
    window.setTimeout(() => checkTelegram(challengeId, version), 2000);
  } catch (error) {
    polling = false;
    restoreLoginButtons();
    statusMessage(error.status === 409 ? "Сначала выйдите из текущего кабинета." : "Запрос входа истёк или недоступен. Начните заново.");
  }
}

$("telegram").addEventListener("click", async () => {
  $("telegram").disabled = true;
  $("google").disabled = true;
  statusMessage("");
  polling = false;
  const version = ++flowVersion;
  // Opening during the click keeps the original tab available for confirmation.
  const popup = window.open("about:blank", "_blank");
  if (popup) popup.opener = null;
  try {
    const flow = await api("/auth/telegram/start", {});
    $("login-code").textContent = flow.code;
    $("bot-link").href = flow.bot_url;
    $("telegram-flow").hidden = false;
    if (popup) popup.location.replace(flow.bot_url);
    polling = true;
    checkTelegram(flow.challenge_id, version);
  } catch (error) {
    if (popup) popup.close();
    restoreLoginButtons();
    statusMessage(error.status === 429 ? "Слишком много попыток. Подождите минуту." : error.message);
  }
});

$("google").addEventListener("click", async () => {
  $("google").disabled = true;
  $("telegram").disabled = true;
  statusMessage("");
  polling = false;
  ++flowVersion;
  try {
    const flow = await api("/auth/google/start", {});
    window.location.assign(flow.authorization_url);
  } catch (error) {
    restoreLoginButtons();
    statusMessage(error.status === 429 ? "Слишком много попыток. Подождите минуту." : error.message);
  }
});

$("logout").addEventListener("click", async () => {
  $("logout").disabled = true;
  try {
    await api("/auth/logout", {});
    window.location.replace("/login");
  } catch (error) {
    $("logout").disabled = false;
    statusMessage(error.message);
  }
});

async function initialize() {
  if (window.location.pathname === "/account") {
    try {
      const account = await api("/me");
      $("account-id").textContent = account.user_id;
      $("providers").textContent = account.providers.map((p) => p === "telegram" ? "Telegram" : "Google").join(", ");
      $("available-balance").textContent = rubles(account.wallet.available_kopecks);
      $("reserved-balance").textContent = `Зарезервировано: ${rubles(account.wallet.reserved_kopecks)}`;
      $("account").hidden = false;
    } catch (error) {
      if (error.status === 401) window.location.replace("/login");
      else statusMessage("Кабинет временно недоступен. Обновите страницу позже.");
    }
    return;
  }
  if (window.location.pathname === "/login") {
    $("login").hidden = false;
    const query = new URLSearchParams(window.location.search);
    if (query.has("error")) {
      statusMessage(query.get("error") === "account_conflict"
        ? "Сначала выйдите из текущего кабинета, чтобы войти в другой."
        : "Вход через Google не завершён. Попробуйте ещё раз.");
      window.history.replaceState(null, "", "/login");
    }
    try {
      const options = await api("/auth/options");
      loginOptions = options;
      restoreLoginButtons();
      $("availability").textContent = options.telegram || options.google
        ? "Если вы используете другой способ входа, он создаст отдельный кабинет."
        : "Вход временно недоступен. Попробуйте позже.";
    } catch (error) { statusMessage(error.message); }
    return;
  }
  $("home").hidden = false;
}
initialize();
