// Reiter "Angebote": Screenshot eines Angebots hochladen -> einheitliches Hochkant-Video.
// Das Video kommt in die gewählte(n) Playlist(s). Mit "Anzeigen bis"-Datum löscht der Server es
// nach Ablauf automatisch wieder.
const OF = { loaded: false };

function showOffers(on) {
  const page = $("[data-page=offers]");
  if (!page) return;
  page.hidden = !on;
  if (!on) return;
  if (!OF.loaded) { OF.loaded = true; renderOffers(); }
  loadOfferList().catch(() => {});
}

function ofNextSaturday() {
  const d = new Date();
  d.setDate(d.getDate() + ((6 - d.getDay() + 7) % 7 || 7)); // nächster Samstag
  return d.toISOString().slice(0, 10);
}

function ofInjectCss() {
  if (document.getElementById("ofcss")) return;
  const css = `
  .ofcard { background: var(--panel, #1b1e24); border: 1px solid var(--line, #2a2e36); border-radius: 14px; padding: 20px; }
  .ofcard h2 { margin: 0 0 6px; }
  .ofcard .oflbl { display: block; margin: 14px 0 6px; font-weight: 600; font-size: 14px; }
  .ofcard input[type=text], .ofcard input[type=date], .ofcard select, .ofcard textarea { width: 100%; max-width: 520px; }
  .ofcard select, .ofcard textarea { padding: 8px 10px; border-radius: 8px; background: var(--panel, #1b1e24); color: inherit; border: 1px solid var(--line, #2a2e36); }
  .ofcard textarea { font: inherit; resize: vertical; }
  .ofrow { display: flex; align-items: center; gap: 6px; flex-wrap: wrap; margin-top: 4px; }
  .ofpls { display: flex; flex-wrap: wrap; gap: 10px 18px; }
  .ofpl { display: inline-flex; align-items: center; gap: 6px; }
  .ofgrid { display: flex; flex-direction: column; gap: 10px; }
  .ofitem { display: flex; align-items: center; gap: 14px; padding: 10px; border: 1px solid var(--line, #2a2e36); border-radius: 12px; }
  .ofthumb { width: 54px; height: 96px; object-fit: cover; border-radius: 8px; background: #000; flex: none; }
  .ofmeta { flex: 1; min-width: 0; }
  .ofacts { display: flex; gap: 8px; flex: none; }
  .ofbadges { margin-top: 4px; }
  .ofbadge { display: inline-block; font-size: 12px; padding: 2px 8px; border-radius: 999px; }
  .ofbadge.on { background: rgba(62,207,142,.15); color: #3ecf8e; }
  .ofbadge.off { background: rgba(255,77,77,.16); color: #ff6b6b; }`;
  document.head.append(el("style", { id: "ofcss" }, css));
}

function renderOffers() {
  const page = $("[data-page=offers]");
  ofInjectCss();

  const file = el("input", { type: "file", accept: "image/*", style: "display:none" });
  const pick = el("button", { class: "btn", type: "button", onclick: () => file.click() }, "Screenshot wählen");
  const preview = el("img", { style: "max-width:220px;max-height:360px;border-radius:10px;display:none;margin-top:10px;border:1px solid var(--line)" });
  const pickName = el("span", { class: "meta", style: "margin-left:10px" }, "Noch kein Bild gewählt");
  file.addEventListener("change", () => {
    const f = file.files[0];
    pickName.textContent = f ? f.name : "Noch kein Bild gewählt";
    if (f) { preview.src = URL.createObjectURL(f); preview.style.display = "block"; }
  });

  // Handy-Foto (optional) – erscheint als freigestelltes Hero-Element
  const phoneFile = el("input", { type: "file", accept: "image/*", style: "display:none" });
  const phonePick = el("button", { class: "btn", type: "button", onclick: () => phoneFile.click() }, "Handy-Foto wählen");
  const phonePrev = el("img", { style: "max-width:120px;max-height:200px;border-radius:10px;display:none;margin-top:10px;border:1px solid var(--line)" });
  const phoneName = el("span", { class: "meta", style: "margin-left:10px" }, "optional");
  const phoneClear = el("button", { class: "btn small", type: "button", style: "display:none", onclick: () => {
    phoneFile.value = ""; phoneName.textContent = "optional"; phonePrev.style.display = "none"; phoneClear.style.display = "none";
  } }, "Entfernen");
  phoneFile.addEventListener("change", () => {
    const f = phoneFile.files[0];
    phoneName.textContent = f ? f.name : "optional";
    if (f) { phonePrev.src = URL.createObjectURL(f); phonePrev.style.display = "block"; phoneClear.style.display = "inline-block"; }
    else { phonePrev.style.display = "none"; phoneClear.style.display = "none"; }
  });

  // Anbieter -> bestimmt die Hintergrundfarben des Videos
  const carrier = el("select", {},
    el("option", { value: "" }, "Standard (expert-Orange)"),
    el("option", { value: "vodafone" }, "Vodafone (Rot)"),
    el("option", { value: "telekom" }, "Telekom (Magenta)"),
    el("option", { value: "otelo" }, "otelo (Rot)"),
    el("option", { value: "o2" }, "o2 (Blau)"),
    el("option", { value: "freenet" }, "freenet (Hellblau)"),
    el("option", { value: "congstar" }, "congstar (Gelb)"));

  // Design-Stil
  const style = el("select", {},
    el("option", { value: "bold" }, "Bold / Prospekt (kräftig, mit Preis-Störer)"),
    el("option", { value: "glass" }, "Elegant / Glas (dunkel, edel)"));

  // Preis (Störer im Bold-Stil / Preis im Glas-Stil)
  const price = el("input", { type: "text", maxlength: 22, placeholder: "z. B. 1 € oder 29,99 €" });

  // Features (eine je Zeile) – füllen die Fläche als Chips
  const features = el("textarea", { rows: 5, maxlength: 300,
    placeholder: "Ein Vorteil pro Zeile, z. B.:\n256 GB Speicher\nUnbegrenztes Datenvolumen\n5G inklusive\n240 € Cashback" });

  const headline = el("input", { type: "text", maxlength: 80, placeholder: "z. B. Samsung Galaxy S25 mit Vodafone" });
  const period = el("input", { type: "text", maxlength: 90, placeholder: "z. B. Aktionszeitraum: 19.12. bis 24.12.2026" });
  const until = el("input", { type: "date", value: ofNextSaturday() });

  // Playlist-Auswahl (Mehrfach); eine "Hochkant"-Playlist wird vorausgewählt
  const pls = (state.playlists || []);
  const boxes = pls.map(p => {
    const cb = el("input", { type: "checkbox", value: p.id, style: "accent-color:var(--accent);width:16px;height:16px" });
    if (/hoch|portrait|senkrecht/i.test(p.name)) cb.checked = true;
    return el("label", { class: "ofpl" }, cb, " " + p.name);
  });
  const plBox = pls.length
    ? el("div", { class: "ofpls" }, ...boxes)
    : el("div", { class: "meta" }, "Noch keine Playlist angelegt – das Video landet in der Mediathek.");
  const selectedPls = () => boxes.filter(b => b.querySelector("input").checked).map(b => +b.querySelector("input").value);

  const status = el("div", { class: "meta", style: "margin-top:10px" });
  const btn = el("button", { class: "btn primary", type: "button" }, "Video erstellen");
  btn.onclick = async () => {
    const f = file.files[0];
    if (!f) { toast("Bitte zuerst einen Screenshot wählen"); return; }
    const fd = new FormData();
    fd.append("file", f);
    fd.append("headline", headline.value.trim());
    fd.append("period", period.value.trim());
    fd.append("valid_until", until.value || "");
    fd.append("carrier", carrier.value || "");
    fd.append("style", style.value || "bold");
    fd.append("price", price.value.trim());
    fd.append("features", features.value.trim());
    if (phoneFile.files[0]) fd.append("phone", phoneFile.files[0]);
    fd.append("playlist_ids", JSON.stringify(selectedPls()));
    btn.disabled = true; status.textContent = "Video wird erstellt – das dauert ein paar Sekunden …";
    try {
      await api("/api/admin/offers", { method: "POST", body: fd });
      toast("Angebots-Video erstellt und in die Playlist gelegt");
      file.value = ""; pickName.textContent = "Noch kein Bild gewählt"; preview.style.display = "none";
      phoneFile.value = ""; phoneName.textContent = "optional"; phonePrev.style.display = "none"; phoneClear.style.display = "none";
      headline.value = ""; period.value = ""; price.value = ""; features.value = ""; status.textContent = "";
      await loadOfferList();
      if (typeof loadAll === "function") loadAll().catch(() => {}); // Mediathek/Playlists aktualisieren
    } catch (e) { status.textContent = "Fehler: " + e.message; }
    btn.disabled = false;
  };

  page.replaceChildren(
    el("div", { class: "ofcard" },
      el("h2", {}, "Angebots-Video aus Screenshot"),
      el("p", { class: "sub" }, "Lade einen Screenshot eines Angebots hoch (z. B. aus dem Prospekt). Der Server macht daraus ein einheitliches Hochkant-Video für die Handys – der ganze Screenshot bleibt lesbar, auch das Kleingedruckte. Mit „Anzeigen bis\u201c wird das Video nach Ablauf automatisch gelöscht."),
      el("div", { class: "ofrow" }, pick, pickName),
      preview,
      el("label", { class: "oflbl" }, "Anbieter (bestimmt die Farben im Hintergrund)"), carrier,
      el("label", { class: "oflbl" }, "Design-Stil"), style,
      el("label", { class: "oflbl" }, "Handy-Foto (optional, freigestelltes PNG mit transparentem Hintergrund)"),
      el("div", { class: "ofrow" }, phonePick, phoneName, phoneClear),
      phonePrev,
      el("label", { class: "oflbl" }, "Überschrift (optional)"), headline,
      el("label", { class: "oflbl" }, "Preis (als Störer bzw. Preis-Zeile, optional) – z. B. „1 €\u201c"), price,
      el("label", { class: "oflbl" }, "Features / Vertragsvorteile (ein Punkt pro Zeile) – füllen die Fläche als Chips"), features,
      el("label", { class: "oflbl" }, "Angebotsdauer (wird unten im Video angezeigt)"), period,
      el("label", { class: "oflbl" }, "Anzeigen bis (danach automatisch löschen)"), until,
      el("label", { class: "oflbl" }, "In welche Playlist?"), plBox,
      el("div", { style: "margin-top:14px" }, btn), status),
    el("div", { class: "ofcard", style: "margin-top:16px" },
      el("h2", {}, "Erstellte Angebote"),
      el("div", { id: "ofList", class: "ofgrid" }, el("div", { class: "meta" }, "Wird geladen …"))));
}

async function loadOfferList() {
  const list = $("#ofList");
  if (!list) return;
  let items = [];
  try { items = await api("/api/admin/offers"); } catch (e) { list.replaceChildren(el("div", { class: "meta" }, "Konnte nicht geladen werden")); return; }
  if (!items.length) { list.replaceChildren(el("div", { class: "meta" }, "Noch keine Angebots-Videos erstellt.")); return; }
  list.replaceChildren(...items.map(o => {
    const title = o.headline || "Angebot";
    const badge = o.expired
      ? el("span", { class: "ofbadge off" }, "abgelaufen")
      : (o.valid_until ? el("span", { class: "ofbadge on" }, "bis " + o.valid_until.split("-").reverse().join(".")) : null);
    const thumb = el("img", { class: "ofthumb", src: `/api/media/${o.media_id}/thumb`, onerror: function () { this.style.display = "none"; } });
    return el("div", { class: "ofitem" },
      thumb,
      el("div", { class: "ofmeta" },
        el("b", {}, title),
        o.period ? el("div", { class: "meta" }, o.period) : null,
        el("div", { class: "ofbadges" }, badge)),
      el("div", { class: "ofacts" },
        el("a", { class: "btn small", href: `/api/media/${o.media_id}/file`, target: "_blank" }, "Ansehen"),
        el("button", { class: "btn small danger", type: "button", onclick: async () => {
          if (!await confirmDlg("Angebot löschen?", `„${title}“ wird aus der Playlist und der Mediathek entfernt.`, "Löschen")) return;
          try { await api(`/api/admin/offers/${o.id}`, { method: "DELETE" }); toast("Gelöscht"); loadOfferList(); if (typeof loadAll === "function") loadAll().catch(() => {}); }
          catch (e) { toast("Fehler: " + e.message); }
        } }, "Löschen")));
  }));
}
