// The Log in button. This page is public and can't know the dashboard's private address,
// so its owner can save it in their own browser. Everyone else sees "Private dashboard".
// Nothing is sent anywhere, and the password is never typed here.
const KEY = "kesha-dashboard-address";

// The address to open, or null. Only a plain http(s) one, cut down to its origin, so a
// saved value can never be a script, carry a name and password, or point at one page.
export function dashboardAddress(value) {
  const text = String(value ?? "").trim();
  if (!/^https?:\/\/[^\s/]/i.test(text)) return null;
  try {
    const url = new URL(text);
    return !url.username && !url.password ? url.origin + "/" : null;
  } catch {
    return null;
  }
}

const storage = {
  read() {
    try {
      return dashboardAddress(localStorage.getItem(KEY));
    } catch {
      return null; // storage is off
    }
  },
  write(address) {
    try {
      if (address) localStorage.setItem(KEY, address);
      else localStorage.removeItem(KEY);
      return true;
    } catch {
      return false;
    }
  },
};

function start() {
  const at = (id) => document.getElementById(id);
  const [login, panel, mine, form, input, error, forget] =
    ["login", "panel", "mine", "address-form", "address", "address-error", "forget"].map(at);

  const show = () => {
    const address = storage.read();
    login.setAttribute("href", address || "#private");
    forget.hidden = !address;
  };
  const say = (text) => {
    error.textContent = text;
    input.toggleAttribute("aria-invalid", Boolean(text));
  };

  login.addEventListener("click", (e) => {
    if (storage.read()) return; // a plain link to the saved address
    e.preventDefault();
    say("");
    form.hidden = true;
    mine.hidden = false;
    mine.setAttribute("aria-expanded", "false");
    panel.showModal();
  });
  mine.addEventListener("click", () => {
    mine.setAttribute("aria-expanded", "true");
    mine.hidden = true;
    form.hidden = false;
    input.focus();
  });
  form.addEventListener("submit", (e) => {
    e.preventDefault();
    const address = dashboardAddress(input.value);
    if (!address) return say("Enter the full address, starting with http:// or https://.");
    if (!storage.write(address)) return say("This browser won't save it. Use a bookmark instead.");
    input.value = "";
    panel.close();
    show();
    login.focus();
  });
  at("close").addEventListener("click", () => panel.close());
  forget.addEventListener("click", () => {
    storage.write(null);
    show();
    login.focus();
  });
  show();
}

if (typeof document !== "undefined") start();
