(function () {
  "use strict";

  function formatPln(cents) {
    const sign = cents < 0 ? "-" : "";
    const abs = Math.abs(Math.round(cents));
    const whole = Math.floor(abs / 100);
    const frac = String(abs % 100).padStart(2, "0");
    return `${sign}${whole},${frac} zł`;
  }

  function parsePlnToCents(raw) {
    const cleaned = String(raw || "")
      .replace(/\s+/g, "")
      .replace("zł", "")
      .replace(",", ".");
    if (!cleaned || cleaned === "-") return 0;
    const num = Number(cleaned);
    if (!Number.isFinite(num)) return 0;
    return Math.round(num * 100);
  }

  function centsToInput(cents) {
    return (Number(cents || 0) / 100).toFixed(2).replace(".", ",");
  }

  function showToast(msg) {
    let el = document.getElementById("toast");
    if (!el) {
      el = document.createElement("div");
      el.id = "toast";
      el.className = "toast";
      document.body.appendChild(el);
    }
    el.textContent = msg;
    el.classList.remove("hidden");
    window.clearTimeout(el._timer);
    el._timer = window.setTimeout(() => el.classList.add("hidden"), 2800);
  }

  function statusBadge(r) {
    const labels = {
      pending: ["Oczekuje", "badge-pending"],
      approved: ["Zatwierdzony", "badge-approved"],
      error: ["Błąd OCR", "badge-error"],
      processing: ["Analiza...", "badge-processing"],
      rejected: ["Odrzucony", "badge-rejected"],
    };
    const [label, cls] = labels[r.status] || [r.status, "badge-pending"];
    const mismatch = r.sum_mismatch && r.status === "pending"
      ? ` <span class="badge badge-mismatch">⚠️ Suma</span>`
      : "";
    return `<span class="badge ${cls}">${label}</span>${mismatch}`;
  }

  function initIndexPage(cfg) {
    const listEl = document.getElementById("receipt-list");
    const statusMsg = document.getElementById("upload-status");
    const fileInput = document.getElementById("upload-files");
    const thumbsEl = document.getElementById("upload-thumbs");
    const uploadBtn = document.getElementById("upload-submit");
    const sourceSelect = document.getElementById("upload-account");
    let currentFilter = "pending";

    async function loadList() {
      listEl.innerHTML = `<div class="muted">Ładowanie...</div>`;
      try {
        const res = await fetch(`/api/receipts?status=${encodeURIComponent(currentFilter)}`);
        const data = await res.json();
        const items = data.receipts || [];
        if (!items.length) {
          listEl.innerHTML = `<div class="lt-glass-card muted">Brak paragonów w tym filtrze.</div>`;
          return;
        }
        listEl.innerHTML = items.map((r) => `
          <a class="receipt-row" href="/receipts/${r.id}">
            <div>
              <div><strong>${escapeHtml(r.merchant || `Paragon #${r.id}`)}</strong> ${statusBadge(r)}</div>
              <div class="receipt-meta">${escapeHtml(r.purchase_date || "")} · ${r.item_count} poz. · ${escapeHtml(r.source_account)}</div>
            </div>
            <div class="receipt-amount">${formatPln(r.receipt_total_cents)}</div>
          </a>
        `).join("");
      } catch (err) {
        listEl.innerHTML = `<div class="banner banner-error">Nie udało się pobrać listy: ${escapeHtml(err.message)}</div>`;
      }
    }

    document.querySelectorAll(".tab").forEach((btn) => {
      btn.addEventListener("click", () => {
        document.querySelectorAll(".tab").forEach((b) => b.classList.remove("active"));
        btn.classList.add("active");
        currentFilter = btn.dataset.status || "pending";
        loadList();
      });
    });

    if (fileInput) {
      fileInput.addEventListener("change", () => {
        thumbsEl.innerHTML = "";
        const files = Array.from(fileInput.files || []);
        if (files.length > 4) {
          statusMsg.textContent = "Maksymalnie 4 zdjęcia na jeden paragon.";
          statusMsg.className = "banner banner-warning";
          statusMsg.classList.remove("hidden");
          uploadBtn.disabled = true;
          return;
        }
        statusMsg.classList.add("hidden");
        uploadBtn.disabled = files.length === 0;
        files.forEach((f) => {
          const img = document.createElement("img");
          img.src = URL.createObjectURL(f);
          thumbsEl.appendChild(img);
        });
      });
    }

    if (uploadBtn) {
      uploadBtn.addEventListener("click", async () => {
        const files = Array.from(fileInput.files || []);
        if (!files.length || files.length > 4) return;
        const form = new FormData();
        files.forEach((f) => form.append("files", f));
        uploadBtn.disabled = true;
        uploadBtn.textContent = "Analizuję (OCR)...";
        statusMsg.textContent = "Wysyłam zdjęcia do Gemini OCR — potrwa kilka sekund.";
        statusMsg.className = "banner banner-warning";
        statusMsg.classList.remove("hidden");
        try {
          const acc = encodeURIComponent(sourceSelect.value);
          const res = await fetch(`/ui/upload?source_account=${acc}`, {
            method: "POST",
            headers: { "X-UI-Token": cfg.uiToken },
            body: form,
          });
          const data = await res.json();
          if (!res.ok) {
            throw new Error(data.detail || `HTTP ${res.status}`);
          }
          window.location.href = `/receipts/${data.id}`;
        } catch (err) {
          statusMsg.textContent = `Błąd wysyłki: ${err.message}`;
          statusMsg.className = "banner banner-error";
          uploadBtn.disabled = false;
          uploadBtn.textContent = "Wyślij do OCR";
        }
      });
    }

    loadList();
  }

  function escapeHtml(text) {
    return String(text || "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function initReceiptPage(cfg) {
    let state = null;
    const participants = cfg.participants || [];
    const categories = cfg.categories || [];
    const root = document.getElementById("receipt-editor");
    const bannerEl = document.getElementById("status-banner");
    const itemsEl = document.getElementById("items-container");
    const summaryEl = document.getElementById("accounting-summary");
    const galleryEl = document.getElementById("gallery-container");

    const merchantInput = document.getElementById("field-merchant");
    const dateInput = document.getElementById("field-date");
    const totalInput = document.getElementById("field-total");
    const accountChips = document.getElementById("account-chips");
    const saveBtn = document.getElementById("btn-save");
    const approveBtn = document.getElementById("btn-approve");
    const rejectBtn = document.getElementById("btn-reject");
    const retryBtn = document.getElementById("btn-retry");
    const addItemBtn = document.getElementById("btn-add-item");

    function renderBanner() {
      const msgs = [];
      if (state.status === "approved") {
        msgs.push(`<div class="banner banner-success">✅ Paragon zatwierdzony i wysłany do Firefly III. <a href="${escapeHtml(cfg.fireflyUrl)}" target="_blank">Otwórz Firefly III</a></div>`);
      } else if (state.status === "rejected") {
        msgs.push(`<div class="banner banner-warning">Paragon został odrzucony.</div>`);
      } else if (state.status === "error") {
        msgs.push(`<div class="banner banner-error"><strong>Błąd OCR:</strong> ${escapeHtml(state.error_message || "Nieznany błąd")}</div>`);
      } else if (state.sum_mismatch) {
        const v = state.validation || {};
        msgs.push(`<div class="banner banner-warning">⚠️ <strong>Rozbieżność sumy!</strong> Paragon: <strong>${escapeHtml(v.receipt_total_pln)}</strong> · Suma pozycji: <strong>${escapeHtml(v.computed_total_pln)}</strong> · Różnica: <strong>${escapeHtml(v.diff_pln)}</strong></div>`);
      }
      bannerEl.innerHTML = msgs.join("");
      if (retryBtn) {
        retryBtn.classList.toggle("hidden", state.status === "approved" || state.image_count === 0);
      }
      const readonly = state.status === "approved" || state.status === "rejected";
      if (saveBtn) saveBtn.disabled = readonly;
      if (approveBtn) approveBtn.disabled = readonly;
      if (rejectBtn) rejectBtn.disabled = readonly;
    }

    function renderAccountChips() {
      accountChips.innerHTML = cfg.sourceAccounts.map((acc) => {
        const active = acc === state.source_account ? "active" : "";
        return `<button type="button" class="chip ${active}" data-account="${escapeHtml(acc)}">${escapeHtml(acc)}</button>`;
      }).join("");
      accountChips.querySelectorAll("button").forEach((btn) => {
        btn.addEventListener("click", () => {
          state.source_account = btn.dataset.account;
          renderAccountChips();
        });
      });
    }

    function renderItems() {
      itemsEl.innerHTML = state.items.map((item, idx) => {
        const selectedKeys = new Set((item.shares || []).map((s) => s.key));
        const catOptions = categories.map((c) => (
          `<option value="${escapeHtml(c)}" ${c === item.category ? "selected" : ""}>${escapeHtml(c)}</option>`
        )).join("");
        const pChips = participants.map((p) => {
          const active = selectedKeys.has(p.key) ? "active" : "";
          return `<button type="button" class="chip chip-sm ${active}" data-idx="${idx}" data-pkey="${p.key}">${escapeHtml(p.label)}</button>`;
        }).join("");
        return `
          <div class="item-card" data-idx="${idx}">
            <div class="item-top">
              <input type="text" class="item-name" data-idx="${idx}" value="${escapeHtml(item.name)}" placeholder="Nazwa produktu" />
              <input type="text" class="item-price" data-idx="${idx}" value="${centsToInput(item.effective_price_cents)}" placeholder="0,00" />
              <button type="button" class="btn btn-danger btn-sm item-del" data-idx="${idx}" title="Usuń">✕</button>
            </div>
            <div class="item-controls">
              <select class="item-cat" data-idx="${idx}">${catOptions}</select>
              <div class="chip-row">${pChips}</div>
            </div>
          </div>
        `;
      }).join("");

      itemsEl.querySelectorAll(".item-name").forEach((el) => {
        el.addEventListener("input", () => {
          state.items[Number(el.dataset.idx)].name = el.value;
        });
      });
      itemsEl.querySelectorAll(".item-price").forEach((el) => {
        el.addEventListener("change", () => {
          state.items[Number(el.dataset.idx)].effective_price_cents = parsePlnToCents(el.value);
          renderLiveSummary();
        });
      });
      itemsEl.querySelectorAll(".item-cat").forEach((el) => {
        el.addEventListener("change", () => {
          state.items[Number(el.dataset.idx)].category = el.value;
          renderLiveSummary();
        });
      });
      itemsEl.querySelectorAll(".item-del").forEach((el) => {
        el.addEventListener("click", () => {
          state.items.splice(Number(el.dataset.idx), 1);
          renderItems();
          renderLiveSummary();
        });
      });
      itemsEl.querySelectorAll("[data-pkey]").forEach((btn) => {
        btn.addEventListener("click", () => {
          const idx = Number(btn.dataset.idx);
          const pkey = btn.dataset.pkey;
          const current = new Set((state.items[idx].shares || []).map((s) => s.key));
          if (current.has(pkey)) {
            if (current.size > 1) current.delete(pkey);
          } else {
            current.add(pkey);
          }
          state.items[idx].shares = Array.from(current).map((key) => ({ key, weight: 1.0 }));
          renderItems();
          renderLiveSummary();
        });
      });
    }

    function renderLiveSummary() {
      const ownerCats = {};
      const roommateTotals = {};
      participants.forEach((p) => {
        if (!p.is_owner) roommateTotals[p.key] = 0;
      });
      let total = 0;
      state.items.forEach((item) => {
        const cents = Number(item.effective_price_cents || 0);
        total += cents;
        const keys = (item.shares || []).map((s) => s.key);
        const shareKeys = keys.length ? keys : ["owner"];
        const per = Math.floor(Math.abs(cents) / shareKeys.length);
        let rem = Math.abs(cents) - per * shareKeys.length;
        const sign = cents < 0 ? -1 : 1;
        const ordered = [...shareKeys].sort((a, b) => (a === "owner" ? -1 : b === "owner" ? 1 : a.localeCompare(b)));
        ordered.forEach((k) => {
          const add = rem > 0 ? 1 : 0;
          if (rem > 0) rem -= 1;
          const val = sign * (per + add);
          if (k === "owner") {
            const cat = item.is_deposit_return ? "Jedzenie bazowe" : item.category;
            ownerCats[cat] = (ownerCats[cat] || 0) + val;
          } else {
            roommateTotals[k] = (roommateTotals[k] || 0) + val;
          }
        });
      });
      const ownerTotal = Object.values(ownerCats).reduce((a, b) => a + b, 0);
      const roomTotal = Object.values(roommateTotals).reduce((a, b) => a + b, 0);

      const catLines = Object.entries(ownerCats)
        .filter(([, v]) => v > 0)
        .map(([c, v]) => `<div class="summary-line"><span>${escapeHtml(c)}</span><strong>${formatPln(v)}</strong></div>`)
        .join("");

      const roomLines = participants
        .filter((p) => !p.is_owner)
        .map((p) => `<div class="summary-line"><span>${escapeHtml(p.label)}</span><strong>${formatPln(roommateTotals[p.key] || 0)}</strong></div>`)
        .join("");

      const parts = [`${state.merchant || "Paragon"} (${state.purchase_date || ""}) — Suma: ${formatPln(total)}`];
      participants.forEach((p) => {
        if (!p.is_owner && (roommateTotals[p.key] || 0) > 0) {
          parts.push(`${p.label}: ${formatPln(roommateTotals[p.key])}`);
        }
      });
      const copyText = parts.join(" | ");

      summaryEl.innerHTML = `
        <div class="summary-list">
          <div class="summary-line"><span>Suma pozycji</span><strong>${formatPln(total)}</strong></div>
          <div class="summary-line"><span>Twój udział (Withdrawal)</span><strong>${formatPln(Math.max(0, ownerTotal))}</strong></div>
          ${catLines}
          <div class="summary-line"><span>Transfer → ${escapeHtml(cfg.settleUpAccount)}</span><strong>${formatPln(Math.max(0, roomTotal))}</strong></div>
          ${roomLines}
        </div>
        <div class="copy-box">
          <input type="text" id="settle-up-text" readonly value="${escapeHtml(copyText)}" />
          <button type="button" class="btn btn-sm" id="btn-copy-summary">Kopiuj do Settle Up</button>
        </div>
      `;
      const copyBtn = document.getElementById("btn-copy-summary");
      if (copyBtn) {
        copyBtn.addEventListener("click", async () => {
          try {
            await navigator.clipboard.writeText(copyText);
            showToast("Skopiowano podsumowanie do Settle Up.");
          } catch (_) {
            document.getElementById("settle-up-text").select();
            showToast("Zaznaczono tekst do skopiowania.");
          }
        });
      }
    }

    function applyBulkSelection(keys) {
      state.items.forEach((item) => {
        item.shares = keys.map((key) => ({ key, weight: 1.0 }));
      });
      renderItems();
      renderLiveSummary();
    }

    function buildPayload() {
      return {
        merchant: merchantInput.value.trim(),
        purchase_date: dateInput.value,
        receipt_total_cents: parsePlnToCents(totalInput.value),
        source_account: state.source_account,
        items: state.items.map((item) => ({
          name: item.name,
          unit_info: item.unit_info || "",
          quantity: item.quantity || 1,
          unit_price_cents: item.unit_price_cents,
          effective_price_cents: Number(item.effective_price_cents || 0),
          category: item.category,
          is_deposit_return: Boolean(item.is_deposit_return),
          shares: item.shares && item.shares.length ? item.shares : [{ key: "owner", weight: 1.0 }],
        })),
      };
    }

    async function saveChanges(silent) {
      const res = await fetch(`/api/receipts/${cfg.receiptId}`, {
        method: "PUT",
        headers: {
          "Content-Type": "application/json",
          "X-UI-Token": cfg.uiToken,
        },
        body: JSON.stringify(buildPayload()),
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || `HTTP ${res.status}`);
      state = data;
      renderAll();
      if (!silent) showToast("Zapisano zmiany.");
    }

    function renderAll() {
      merchantInput.value = state.merchant || "";
      dateInput.value = state.purchase_date || "";
      totalInput.value = centsToInput(state.receipt_total_cents);
      renderBanner();
      renderAccountChips();
      renderItems();
      renderLiveSummary();
      if (galleryEl) {
        if (state.image_count > 0) {
          galleryEl.innerHTML = Array.from({ length: state.image_count }, (_, i) => (
            `<img src="/api/receipts/${cfg.receiptId}/images/${i}" alt="Paragon strona ${i + 1}" loading="lazy" />`
          )).join("");
        } else {
          galleryEl.innerHTML = `<div class="muted">Pliki tymczasowe zostały już usunięte (lub przeniesione do Firefly III).</div>`;
        }
      }
      root.classList.remove("hidden");
    }

    document.querySelectorAll("[data-bulk]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const mode = btn.dataset.bulk;
        if (mode === "owner") applyBulkSelection(["owner"]);
        else if (mode === "all") applyBulkSelection(["owner", "p1", "p2"]);
        else if (mode === "owner_p1") applyBulkSelection(["owner", "p1"]);
        else if (mode === "owner_p2") applyBulkSelection(["owner", "p2"]);
      });
    });

    if (addItemBtn) {
      addItemBtn.addEventListener("click", () => {
        state.items.push({
          name: "Nowa pozycja",
          unit_info: "",
          quantity: 1,
          unit_price_cents: null,
          effective_price_cents: 0,
          category: "Jedzenie bazowe",
          is_deposit_return: false,
          shares: [{ key: "owner", weight: 1.0 }],
        });
        renderItems();
        renderLiveSummary();
      });
    }

    if (saveBtn) {
      saveBtn.addEventListener("click", async () => {
        try {
          await saveChanges(false);
        } catch (err) {
          showToast(`Błąd zapisu: ${err.message}`);
        }
      });
    }

    if (approveBtn) {
      approveBtn.addEventListener("click", async () => {
        approveBtn.disabled = true;
        approveBtn.textContent = "Wysyłam...";
        try {
          await saveChanges(true);
          const res = await fetch(`/api/receipts/${cfg.receiptId}/approve`, {
            method: "POST",
            headers: { "X-UI-Token": cfg.uiToken },
          });
          const data = await res.json();
          if (!res.ok) throw new Error(data.detail || `HTTP ${res.status}`);
          state = data;
          renderAll();
          showToast("Wysłano do Firefly III!");
        } catch (err) {
          showToast(`Błąd: ${err.message}`);
          approveBtn.disabled = false;
          approveBtn.textContent = "Zatwierdź i wyślij";
        }
      });
    }

    if (rejectBtn) {
      rejectBtn.addEventListener("click", async () => {
        if (!window.confirm("Odrzucić paragon i usunąć tymczasowe zdjęcia?")) return;
        try {
          const res = await fetch(`/api/receipts/${cfg.receiptId}/reject`, {
            method: "POST",
            headers: { "X-UI-Token": cfg.uiToken },
          });
          const data = await res.json();
          if (!res.ok) throw new Error(data.detail || `HTTP ${res.status}`);
          state = data;
          renderAll();
          showToast("Paragon odrzucony.");
        } catch (err) {
          showToast(`Błąd: ${err.message}`);
        }
      });
    }

    if (retryBtn) {
      retryBtn.addEventListener("click", async () => {
        retryBtn.disabled = true;
        retryBtn.textContent = "Ponawiam OCR...";
        try {
          const res = await fetch(`/api/receipts/${cfg.receiptId}/retry`, {
            method: "POST",
            headers: { "X-UI-Token": cfg.uiToken },
          });
          const data = await res.json();
          if (!res.ok) throw new Error(data.detail || `HTTP ${res.status}`);
          state = data;
          renderAll();
          showToast("Zakończono ponowną analizę OCR.");
        } catch (err) {
          showToast(`Błąd OCR: ${err.message}`);
        } finally {
          retryBtn.disabled = false;
          retryBtn.textContent = "Ponów OCR";
        }
      });
    }

    fetch(`/api/receipts/${cfg.receiptId}`)
      .then((res) => res.json())
      .then((data) => {
        state = data;
        renderAll();
      })
      .catch((err) => {
        bannerEl.innerHTML = `<div class="banner banner-error">Nie udało się wczytać paragonu: ${escapeHtml(err.message)}</div>`;
      });
  }

  window.FireflyReceipts = { initIndexPage, initReceiptPage };
})();
