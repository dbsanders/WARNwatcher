const startWatch = document.getElementById("start-watch");
const sampleOptions = document.querySelector(".sample-options");
if (sampleOptions) {
  const buttons = sampleOptions.querySelectorAll("button");
  for (const button of buttons) {
    button.addEventListener("click", () => {
      for (const option of buttons) {
        option.setAttribute("aria-pressed", String(option === button));
        document.getElementById(option.getAttribute("aria-controls")).hidden = option !== button;
      }
    });
  }
  sampleOptions.hidden = false;
}

if (localStorage.getItem("warnwatcher_auth_token")) {
  const signIn = document.getElementById("sign-in");
  signIn.href = "./subscriptions.html";
  signIn.textContent = "My watches";
  startWatch.href = "./watch.html";
  startWatch.textContent = "Create watch";
}

if (isDemo && sampleOptions) {
  fetch("/api/demo/event", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({event: "landing_visit"}),
    referrerPolicy: "no-referrer",
  }).catch(() => {});
}
