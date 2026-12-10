// Фото модели: превью, выбор файла и вставка изображения из буфера обмена.
//
// Способы вставки:
//  - Ctrl+V при фокусе на зоне превью (десктоп);
//  - кнопка «Вставить из буфера» — Async Clipboard API (iOS Safari 13.4+,
//    Chrome). Работает только в защищённом контексте (HTTPS или localhost);
//  - зона вставки (долгое нажатие → «Вставить») — запасной вариант для
//    сенсорных устройств, когда API недоступен (сервер открыт по HTTP).
//    У обычного div iOS меню «Вставить» не показывает, поэтому нужна
//    contenteditable-зона.
//
// Вставленная картинка уменьшается до 1600 px по большей стороне и
// перекодируется в JPEG: из буфера iOS отдаёт PNG, а фото с камеры в PNG
// легко превышает серверный лимит 10 МБ. Сервер всё равно ужимает до 1600 px.
(function () {
  const MAX_SIDE = 1600; // = MAX_DIMENSION в app/utils/images.py
  const JPEG_QUALITY = 0.9;
  const MAX_UPLOAD_BYTES = 10 * 1024 * 1024; // = MAX_UPLOAD_BYTES в app/utils/images.py
  const SERVER_TYPES = ["image/jpeg", "image/png", "image/webp"]; // = ALLOWED_FORMATS

  // any-pointer: iPad с трекпадом и ноутбуки с сенсорным экраном тоже считаются сенсорными.
  const isTouch = window.matchMedia && window.matchMedia("(any-pointer: coarse)").matches;
  const canReadClipboard = !!(window.isSecureContext && navigator.clipboard && navigator.clipboard.read);

  function loadImage(blob) {
    return new Promise((resolve, reject) => {
      const url = URL.createObjectURL(blob);
      const img = new Image();
      img.onload = () => {
        URL.revokeObjectURL(url);
        resolve(img);
      };
      img.onerror = () => {
        URL.revokeObjectURL(url);
        reject(new Error("decode"));
      };
      img.src = url;
    });
  }

  // Уменьшить и перекодировать в JPEG; прозрачность — на белый фон, как на сервере.
  async function toJpeg(blob) {
    const img = await loadImage(blob);
    const w = img.naturalWidth;
    const h = img.naturalHeight;
    if (!w || !h) throw new Error("decode");
    const scale = Math.min(1, MAX_SIDE / Math.max(w, h));
    const canvas = document.createElement("canvas");
    canvas.width = Math.max(1, Math.round(w * scale));
    canvas.height = Math.max(1, Math.round(h * scale));
    const ctx = canvas.getContext("2d");
    ctx.fillStyle = "#fff";
    ctx.fillRect(0, 0, canvas.width, canvas.height);
    ctx.drawImage(img, 0, 0, canvas.width, canvas.height);
    const out = await new Promise((resolve) => canvas.toBlob(resolve, "image/jpeg", JPEG_QUALITY));
    if (!out) throw new Error("encode");
    return new File([out], "pasted-image.jpg", { type: "image/jpeg" });
  }

  function imageFromClipboardData(data) {
    if (!data) return null;
    for (const item of data.items || []) {
      if (item.kind === "file" && item.type.startsWith("image/")) {
        const file = item.getAsFile();
        if (file) return file;
      }
    }
    for (const file of data.files || []) {
      if (file.type.startsWith("image/")) return file;
    }
    return null;
  }

  function initPhotoUpload(ids) {
    const input = document.getElementById(ids.input);
    const dropzone = document.getElementById(ids.dropzone);
    const previewImg = document.getElementById(ids.previewImg);
    const previewEmpty = document.getElementById(ids.previewEmpty);
    if (!input || !dropzone || !previewImg || !previewEmpty) return;

    const pasteBtn = document.getElementById(ids.pasteBtn);
    const pasteZone = document.getElementById(ids.pasteZone);
    const status = document.getElementById(ids.status);
    const hint = document.getElementById(ids.hint);
    let pending = 0; // сколько вставок ещё обрабатывается — блокирует отправку формы
    let pasteSeq = 0; // номер последней вставки: результат более ранней не должен её затереть
    let previewUrl = null;

    function setStatus(text, kind) {
      if (!status) return;
      status.textContent = text || "";
      status.className = "form-text" + (kind === "error" ? " text-danger" : kind === "ok" ? " text-success" : "");
    }

    function showPreview(file) {
      if (previewUrl) URL.revokeObjectURL(previewUrl);
      previewUrl = URL.createObjectURL(file);
      previewImg.src = previewUrl;
      previewImg.style.display = "";
      previewEmpty.style.display = "none";
    }

    // Общий путь для всех способов вставки.
    async function acceptPastedImage(blob) {
      const seq = ++pasteSeq;
      pending++;
      setStatus("Обработка изображения…");
      try {
        let file;
        try {
          file = await toJpeg(blob);
        } catch (e) {
          // Не удалось прочитать — файл битый или формат браузеру неизвестен.
          // Не удалось сжать — отправляем исходник, но только если сервер его примет:
          // иначе модель сохранится без фото и ошибка всплывёт лишь после отправки.
          const decodeFailed = e && e.message === "decode";
          if (decodeFailed || !SERVER_TYPES.includes(blob.type) || blob.size > MAX_UPLOAD_BYTES) {
            if (seq === pasteSeq) {
              setStatus("Этот формат изображения не поддерживается. Сохраните фото как JPG или PNG и выберите файл.", "error");
            }
            return;
          }
          const ext = blob.type.split("/")[1].replace("jpeg", "jpg");
          file = new File([blob], "pasted-image." + ext, { type: blob.type });
        }
        if (seq !== pasteSeq) return; // пока обрабатывали, вставили другую картинку
        const dt = new DataTransfer();
        dt.items.add(file);
        input.files = dt.files;
        showPreview(file);
        setStatus("Изображение вставлено.", "ok");
      } catch (e) {
        if (seq === pasteSeq) setStatus("Не удалось вставить изображение. Выберите файл вручную.", "error");
      } finally {
        pending--;
      }
    }

    input.addEventListener("change", () => {
      pasteSeq++; // выбранный вручную файл важнее ещё не обработанной вставки
      if (input.files && input.files[0]) {
        showPreview(input.files[0]);
        setStatus("");
      }
    });

    dropzone.addEventListener("click", () => input.click());
    dropzone.addEventListener("keydown", (e) => {
      if (e.key === "Enter" || e.key === " ") {
        e.preventDefault();
        input.click();
      }
    });

    dropzone.addEventListener("paste", (e) => {
      const file = imageFromClipboardData(e.clipboardData || window.clipboardData);
      if (!file) return;
      e.preventDefault();
      acceptPastedImage(file);
    });

    // Кнопка: Async Clipboard API. iOS покажет системный пузырь «Вставить».
    if (pasteBtn && canReadClipboard) {
      pasteBtn.hidden = false;
      pasteBtn.addEventListener("click", async () => {
        let items;
        try {
          items = await navigator.clipboard.read();
        } catch (e) {
          setStatus("Нет доступа к буферу обмена: вставка отменена или запрещена браузером.", "error");
          return;
        }
        for (const item of items) {
          const type = item.types.find((t) => t.startsWith("image/"));
          if (type) {
            try {
              await acceptPastedImage(await item.getType(type));
            } catch (e) {
              setStatus("Не удалось прочитать изображение из буфера.", "error");
            }
            return;
          }
        }
        setStatus("В буфере обмена нет изображения. Скопируйте фото и повторите.", "error");
      });
    }

    // Зона вставки: запасной вариант для сенсорных устройств без Clipboard API.
    if (pasteZone && isTouch && !canReadClipboard) {
      pasteZone.hidden = false;

      const clearZone = () => {
        pasteZone.innerHTML = "";
      };

      pasteZone.addEventListener("paste", (e) => {
        const file = imageFromClipboardData(e.clipboardData);
        if (!file) return; // пусть браузер вставит содержимое — разберём в "input"
        e.preventDefault();
        clearZone();
        pasteZone.blur();
        acceptPastedImage(file);
      });

      // Если браузер вставил картинку элементом <img> (без файла в событии) —
      // забираем её из src; любой другой ввод (текст) очищаем.
      pasteZone.addEventListener("input", async () => {
        const img = pasteZone.querySelector("img");
        const src = img && img.getAttribute("src");
        clearZone();
        pasteZone.blur();
        if (!src) {
          setStatus("В буфере обмена нет изображения. Скопируйте фото и повторите.", "error");
          return;
        }
        // Только данные из самой вставки. Ссылку на чужой сайт (картинка, скопированная
        // со страницы) не загружаем: запрос ушёл бы на внешний сервер и упёрся в CORS.
        if (!/^(data:image\/|blob:)/i.test(src)) {
          setStatus("Вставилась ссылка, а не изображение. Скопируйте саму картинку (например, «Скопировать» в меню фото) и повторите.", "error");
          return;
        }
        try {
          const blob = await (await fetch(src)).blob();
          if (!blob.type.startsWith("image/")) throw new Error("not image");
          await acceptPastedImage(blob);
        } catch (e) {
          setStatus("Не удалось вставить изображение. Выберите файл вручную.", "error");
        }
      });
    }

    // Подсказки под устройство.
    if (isTouch) {
      previewEmpty.textContent = "Нажмите, чтобы выбрать фото или снять камерой";
      if (hint) {
        hint.textContent = canReadClipboard
          ? "Скопированное изображение можно вставить кнопкой «Вставить из буфера»."
          : "Скопированное изображение можно вставить: удерживайте палец на поле вставки и выберите «Вставить».";
      }
    } else if (hint && canReadClipboard) {
      hint.textContent = "Изображение можно вставить из буфера обмена: Ctrl+V на поле фото или кнопкой «Вставить из буфера».";
    }

    // Не отправлять форму, пока вставленная картинка обрабатывается.
    if (input.form) {
      input.form.addEventListener("submit", (e) => {
        if (pending > 0) {
          e.preventDefault();
          setStatus("Подождите, изображение ещё обрабатывается…", "error");
        }
      });
    }
  }

  initPhotoUpload({
    input: "photo",
    dropzone: "photo-dropzone",
    previewImg: "photo-preview-img",
    previewEmpty: "photo-preview-empty",
    pasteBtn: "photo-paste-btn",
    pasteZone: "photo-paste-zone",
    status: "photo-paste-status",
    hint: "photo-paste-hint",
  });
})();
