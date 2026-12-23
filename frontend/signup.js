const signupForm = document.getElementById("signup-form");
const loginForm = document.getElementById("login-form");
const statusEl = document.getElementById("status");
const loginTab = document.getElementById("login-tab");
const signupTab = document.getElementById("signup-tab");
const loginPanel = document.getElementById("login-panel");
const signupPanel = document.getElementById("signup-panel");
const resendVerificationBtn = document.getElementById("resend-verification");

const existingToken = localStorage.getItem("warnwatcher_auth_token");
if (existingToken) {
  window.location.href = "./watch.html";
}

function selectAuthPanel(panelName) {
  const showLogin = panelName === "login";
  loginTab.setAttribute("aria-selected", String(showLogin));
  signupTab.setAttribute("aria-selected", String(!showLogin));
  loginTab.tabIndex = showLogin ? 0 : -1;
  signupTab.tabIndex = showLogin ? -1 : 0;
  loginPanel.hidden = !showLogin;
  signupPanel.hidden = showLogin;
  statusEl.textContent = "";
}

loginTab.addEventListener("click", () => selectAuthPanel("login"));
signupTab.addEventListener("click", () => selectAuthPanel("signup"));

selectAuthPanel(location.hash === "#signup" ? "signup" : "login");
document.querySelector(".auth-tabs").addEventListener("keydown", (event) => {
  if (!["ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key)) return;
  event.preventDefault();
  const next = event.key === "Home" || (event.key !== "End" && event.target === signupTab) ? loginTab : signupTab;
  next.click();
  next.focus();
});

async function parseJson(res) {
  try {
    return await res.json();
  } catch (_err) {
    return {};
  }
}

signupForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  statusEl.textContent = "Creating account...";

  const formData = new FormData(signupForm);
  const payload = {
    email: String(formData.get("email") || "").trim().toLowerCase(),
    password: String(formData.get("password") || ""),
  };

  try {
    const res = await fetch(`${apiBase}/signup`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    const body = await parseJson(res);
    if (!res.ok) {
      statusEl.textContent = `Signup failed: ${body.message || "request failed"}`;
      return;
    }
    selectAuthPanel("login");
    statusEl.textContent = body.email_sent === false
      ? "Account created, but email delivery failed. Use resend verification email."
      : "Account created. Check your email for a verification link.";
    loginForm.elements.email.value = payload.email;
    loginForm.elements.password.focus();
    displayDemoLink(statusEl, body.demo_link);
  } catch (_err) {
    statusEl.textContent = "Network error. Try again.";
  }
});

resendVerificationBtn.addEventListener("click", async () => {
  const email = String(loginForm.elements.email.value || "").trim().toLowerCase();
  if (!email) {
    statusEl.textContent = "Enter your email address first.";
    loginForm.elements.email.focus();
    return;
  }

  statusEl.textContent = "Requesting a new verification link...";
  try {
    const res = await fetch(`${apiBase}/resend-verification`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ email }),
    });
    const body = await parseJson(res);
    statusEl.textContent = res.ok
      ? "If this account needs verification, a new link is on its way."
      : `Could not resend: ${body.message || "request failed"}`;
    if (res.ok) displayDemoLink(statusEl, body.demo_link);
  } catch (_err) {
    statusEl.textContent = "Network error. Try again.";
  }
});

loginForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  statusEl.textContent = "Signing in...";

  const formData = new FormData(loginForm);
  const payload = {
    email: String(formData.get("email") || "").trim().toLowerCase(),
    password: String(formData.get("password") || ""),
  };

  try {
    const res = await fetch(`${apiBase}/login`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    const body = await parseJson(res);
    if (!res.ok) {
      statusEl.textContent = `Sign in failed: ${body.message || "request failed"}`;
      return;
    }

    localStorage.setItem("warnwatcher_auth_token", String(body.access_token || ""));
    localStorage.setItem("warnwatcher_auth_email", String(body.email || payload.email));
    window.location.href = "./watch.html";
  } catch (_err) {
    statusEl.textContent = "Network error. Try again.";
  }
});
