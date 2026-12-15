(() => {
  const consultation = new URLSearchParams(location.search).get("service") === "consultation";
  const token = location.hash.slice(1);
  const form = document.getElementById("payment-form");
  const email = document.getElementById("email");
  const button = form.querySelector("button");
  let offer = document.getElementById("payment-offer");
  if (!offer) {
    // A previous replica or a cached page may still serve the older form.
    offer = document.createElement("a");
    offer.id = "payment-offer";
    offer.target = "_blank";
    offer.rel = "noopener";
    offer.hidden = true;
    offer.textContent = "Договор публичной оферты";
    button.before(offer);
  }
  const payment = document.getElementById("payment-link");
  const status = document.getElementById("status");
  const error = document.getElementById("error");
  const retry = document.createElement("button");
  retry.type = "button";
  retry.textContent = "Проверить оплату ещё раз";
  retry.hidden = true;
  retry.addEventListener("click", () => load("status"));
  error.after(retry);
  const externalBrowser = document.getElementById("external-browser");
  const orderLink = document.getElementById("order-link");
  const copyStatus = document.getElementById("copy-status");
  let poll;
  let offerVersion;
  if (consultation) document.querySelector("h1").textContent = "Консультация по запуску UGC · 5 000 ₽";

  const text = {
    available: "",
    creating: "Подготавливаем счёт…",
    pending: "Счёт готов. Завершите оплату в ЮKassa.",
    review: "Проверяем результат оплаты. Обновим статус после сверки.",
    paid: consultation ? "Консультация оплачена." : "Заказ уже оплачен.",
    canceled: "Предыдущий счёт закрыт. Можно начать оплату заново.",
    failed: "Счёт пока недоступен. Попробуйте ещё раз.",
    telegram_pending: "Проверяем предыдущую попытку оплаты. Пожалуйста, подождите.",
    unavailable: "Ссылка недоступна. Свяжитесь с тем, кто её отправил.",
  };

  function render(data) {
    status.textContent = data.state === "pending" && !data.url
      ? "Проверяем статус счёта в ЮKassa."
      : (Object.prototype.hasOwnProperty.call(text, data.state) ? text[data.state] : text.unavailable);
    status.hidden = !status.textContent;
    form.hidden = !["available", "failed", "canceled"].includes(data.state);
    offerVersion = data.offer_version_required;
    offer.hidden = !offerVersion;
    if (offerVersion) offer.href = data.offer_url;
    button.textContent = offerVersion ? "Принять оферту и перейти к оплате" : "Перейти к оплате";
    payment.hidden = !data.url;
    if (data.url) payment.href = data.url;
    else payment.removeAttribute("href");
    if (externalBrowser) externalBrowser.hidden = form.hidden && payment.hidden;
    if (["creating", "pending", "review", "telegram_pending"].includes(data.state)) {
      poll = setTimeout(() => load("status"), 5000);
    }
  }

  async function load(action, details = {}) {
    clearTimeout(poll);
    button.disabled = true;
    retry.hidden = true;
    error.hidden = true;
    try {
      const response = await fetch("./api/browser-payment/" + action, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ token, ...(consultation ? {service: "consultation"} : {}), ...details }),
        cache: "no-store",
      });
      const data = await response.json();
      if (!response.ok) throw new Error(data.error || "Не удалось проверить оплату. Попробуйте ещё раз.");
      render(data);
      if (action === "start" && data.url) location.assign(data.url);
    } catch (err) {
      if (action === "status") {
        status.hidden = true;
        retry.hidden = false;
      }
      error.textContent = err instanceof Error && action === "start"
        ? err.message : "Не удалось проверить заказ. Проверьте соединение и повторите проверку.";
      error.hidden = false;
    } finally {
      button.disabled = false;
    }
  }

  const copyLink = document.getElementById("copy-order-link");
  if (copyLink) copyLink.addEventListener("click", async () => {
    const orderUrl = new URL(location.pathname, location.origin);
    if (consultation) orderUrl.searchParams.set("service", "consultation");
    orderUrl.hash = token;
    try {
      await navigator.clipboard.writeText(orderUrl.href);
      copyStatus.textContent = "Ссылка скопирована";
    } catch {
      orderLink.value = orderUrl.href;
      orderLink.hidden = false;
      orderLink.focus();
      orderLink.select();
      copyStatus.textContent = "Скопируйте выделенную ссылку";
    }
  });

  document.getElementById("payment-help").addEventListener("click", () => {
    if (!/^[a-f0-9-]{36}$/i.test(token)) return;
    fetch("./api/browser-payment/help", {
      method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({token, ...(consultation ? {service: "consultation"} : {})}),
      keepalive: true
    }).catch(() => {});
  });

  form.addEventListener("submit", (event) => {
    event.preventDefault();
    if (!button.disabled) load("start", {
      email: email.value,
      ...(offerVersion ? { offer_version: offerVersion } : {}),
    });
  });
  if (/^[a-f0-9-]{36}$/i.test(token)) load("status");
  else render({ state: "unavailable" });
})();
