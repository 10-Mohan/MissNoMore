import { DEMO_TRAINS, demoCheckJourney } from "./demoData";
import type { JourneyRequest } from "./types";

export const isDemoMode = import.meta.env.VITE_DEMO_MODE === "true";

function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function showBanner(): void {
  if (document.getElementById("demo-banner")) return;
  const bar = document.createElement("div");
  bar.id = "demo-banner";
  bar.textContent = "Demo mode — fictional trains and made-up data. Not real train information.";
  bar.style.cssText =
    "position:fixed;top:0;left:0;right:0;z-index:9999;padding:8px 16px;text-align:center;" +
    "font:600 13px system-ui,sans-serif;background:#fef3c7;color:#78350f;border-bottom:1px solid #f59e0b";
  document.body.appendChild(bar);
  document.body.style.paddingTop = "36px";
}

export function installDemoMode(): void {
  if (!isDemoMode) {
    // Real API path: show the banner only if the API itself says it serves demo data
    // (for example the AWS SAM / Lambda demo API).
    fetch("/api/health")
      .then((r) => (r.ok ? r.json() : null))
      .then((j) => {
        if (j && j.mode === "demo") showBanner();
      })
      .catch(() => {});
    return;
  }

  const realFetch = window.fetch.bind(window);
  window.fetch = async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = typeof input === "string" ? input : input instanceof URL ? input.pathname : input.url;
    if (url.includes("/api/tracked-trains")) return json(DEMO_TRAINS);
    if (url.includes("/api/check-journey")) {
      try {
        const req = JSON.parse(String(init?.body ?? "{}")) as JourneyRequest;
        return json(demoCheckJourney(req));
      } catch (e) {
        return json({ detail: e instanceof Error ? e.message : "Demo error" }, 422);
      }
    }
    if (url.includes("/api/health")) return json({ status: "demo" });
    return realFetch(input, init);
  };

  showBanner();
}