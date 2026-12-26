(function () {
  const script = document.currentScript;
  const tenantKey = script?.getAttribute("data-tenant");
  if (!tenantKey) return;

  const baseUrl = new URL(script.src).origin;
  const storageKey = `chat_pro_session_${tenantKey}`;
  let state = { session_id: 0, visitor_token: "" };

  try {
    const saved = JSON.parse(localStorage.getItem(storageKey) || "{}");
    if (saved.session_id) state = saved;
  } catch (_) {}

  const host = document.createElement("div");
  document.body.appendChild(host);
  const shadow = host.attachShadow({ mode: "open" });

  // Defaults used briefly while config loads (or if config fetch fails)
  const defaultConfig = {
    assistant_name: "Chat Support",
    primary_color: "#ea580c",
    greeting_message: "Hi! How can I help you today?",
  };

  function render(cfg) {
    const color = cfg.primary_color || defaultConfig.primary_color;
    const title = cfg.assistant_name || defaultConfig.assistant_name;
    const greeting = cfg.greeting_message || defaultConfig.greeting_message;

    shadow.innerHTML = `
      <style>
        .btn {
          position: fixed; bottom: 20px; right: 20px; width: 56px; height: 56px;
          border-radius: 50%; border: none; background: ${color}; color: #fff;
          font-size: 24px; cursor: pointer; box-shadow: 0 4px 14px rgba(0,0,0,0.2); z-index: 99999;
        }
        .box {
          display: none; position: fixed; bottom: 88px; right: 20px; width: 340px; height: 440px;
          background: #fff; border: 1px solid #e5e7eb; border-radius: 12px;
          box-shadow: 0 8px 28px rgba(0,0,0,0.18); flex-direction: column; overflow: hidden;
          font-family: system-ui, -apple-system, sans-serif; z-index: 99999;
        }
        .box.open { display: flex; }
        .hdr { background: ${color}; color: #fff; padding: 12px 14px; font-weight: 600; font-size: 14px; }
        .msgs { flex: 1; padding: 12px; overflow-y: auto; display: flex; flex-direction: column; gap: 8px; background: #f9fafb; }
        .msg { max-width: 82%; padding: 8px 11px; border-radius: 10px; font-size: 13px; line-height: 1.4; }
        .user { align-self: flex-end; background: ${color}; color: #fff; }
        .bot { align-self: flex-start; background: #fff; color: #111827; border: 1px solid #e5e7eb; }
        .inp-row { display: flex; border-top: 1px solid #e5e7eb; padding: 8px; gap: 6px; background: #fff; }
        input { flex: 1; border: 1px solid #d1d5db; border-radius: 6px; padding: 7px 10px; font-size: 13px; outline: none; }
        .send { background: ${color}; color: #fff; border: none; border-radius: 6px; padding: 0 12px; cursor: pointer; font-weight: 600; }
      </style>
      <div class="box" id="box">
        <div class="hdr" id="hdr"></div>
        <div class="msgs" id="msgs">
          <div class="msg bot" id="greeting"></div>
        </div>
        <form class="inp-row" id="form">
          <input id="input" type="text" placeholder="Type a question..." autocomplete="off" />
          <button class="send" type="submit">Send</button>
        </form>
      </div>
      <button class="btn" id="toggle" aria-label="Open chat">💬</button>
    `;

    shadow.getElementById("hdr").textContent = title;
    shadow.getElementById("greeting").textContent = greeting;

    const box = shadow.getElementById("box");
    const msgs = shadow.getElementById("msgs");
    const form = shadow.getElementById("form");
    const input = shadow.getElementById("input");

    shadow.getElementById("toggle").addEventListener("click", () => {
      box.classList.toggle("open");
      if (box.classList.contains("open")) input.focus();
    });

    function addMsg(text, cls) {
      const div = document.createElement("div");
      div.className = `msg ${cls}`;
      div.textContent = text;
      msgs.appendChild(div);
      msgs.scrollTop = msgs.scrollHeight;
      return div;
    }

    form.addEventListener("submit", async (e) => {
      e.preventDefault();
      const text = input.value.trim();
      if (!text) return;
      input.value = "";
      addMsg(text, "user");
      const wait = addMsg("...", "bot");

      try {
        const res = await fetch(`${baseUrl}/api/chat`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            public_key: tenantKey,
            message: text,
            session_id: state.session_id,
            visitor_token: state.visitor_token,
          }),
        });
        const data = await res.json();
        if (!res.ok) {
          wait.textContent = data.detail || "Unable to reply right now.";
          return;
        }
        state = { session_id: data.session_id, visitor_token: data.visitor_token };
        localStorage.setItem(storageKey, JSON.stringify(state));
        wait.textContent = data.reply;
      } catch (_) {
        wait.textContent = "Connection error. Please try again.";
      }
    });
  }

  // Fetch tenant config first, then render the themed widget
  fetch(`${baseUrl}/api/config/${encodeURIComponent(tenantKey)}`)
    .then((res) => (res.ok ? res.json() : defaultConfig))
    .then((cfg) => render(cfg))
    .catch(() => render(defaultConfig));
})();