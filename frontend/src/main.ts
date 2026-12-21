import { createApp } from "vue";
import { createPinia } from "pinia";
import { VueQueryPlugin, QueryClient } from "@tanstack/vue-query";

import App from "./App.vue";
import router from "./router";
import "./styles/globals.css";
import { trySingleChunkReload } from "./utils/chunkReload";

const queryClient = new QueryClient({
  defaultOptions: {
    queries: {
      staleTime: 5 * 60 * 1000, // 5 minutes
      gcTime: 10 * 60 * 1000, // 10 minutes
    },
  },
});

const app = createApp(App);

app.use(createPinia());
app.use(router);
app.use(VueQueryPlugin, { queryClient });

app.mount("#app");

if (typeof window !== "undefined") {
  window.addEventListener("vite:preloadError", (event) => {
    event.preventDefault();
    trySingleChunkReload();
  });
}

if (typeof window !== "undefined" && "serviceWorker" in navigator) {
  const hadController = Boolean(navigator.serviceWorker.controller);
  let updateNotified = false;
  const emitSwUpdated = () => {
    if (updateNotified) return;
    updateNotified = true;
    window.dispatchEvent(new CustomEvent("cloudautostrm:sw-updated"));
  };
  navigator.serviceWorker.addEventListener("controllerchange", () => {
    if (hadController) {
      emitSwUpdated();
    }
  });
  window.addEventListener("load", () => {
    navigator.serviceWorker
      .register("/sw.js", { scope: "/" })
      .then((reg) => {
        if (reg.waiting && hadController) {
          emitSwUpdated();
        }
      })
      .catch(() => undefined);
  });
}
