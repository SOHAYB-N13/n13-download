/* ═══════════════════════════════════════════════════════════════════════════
   N13 Download Manager — Browser extension status
   ═══════════════════════════════════════════════════════════════════════════

   The live server exposes no "extension installed" flag.  A captured link is
   the only honest proof that the extension is installed, enabled and paired.
   This module owns that status pill and its status query; the browser page
   itself remains in BrowserPage.
   ═══════════════════════════════════════════════════════════════════════════ */

/* global Utils, I18N, API, Components */

const ExtensionStatus = {
  freshMs: 5 * 60 * 1000,

  bind(app) {
    const pill = Utils.$id("extPill");
    if (pill) pill.addEventListener("click", () => this.action(app));
  },

  /** Status pill click action: manage, retry, or start setup. */
  action(app) {
    if (app.state.serverChecking) return;
    if (app.state.serverStatusError) {
      this.refresh(app, { quiet: false });
      return;
    }
    if (app.state.extConnected) app.navigate("browser");
    else this.setup(app);
  },

  render(app) {
    const pill = Utils.$id("extPill");
    if (!pill) return;
    const running = !!app.state.serverRunning;
    const fresh = !!app.state.extLastSeen &&
      (Date.now() - app.state.extLastSeen) < this.freshMs;
    const connected = running && fresh;
    app.state.extConnected = connected;
    const checking = !!app.state.serverChecking;
    const error = !!app.state.serverStatusError && !checking;

    pill.classList.toggle("on", connected && !checking && !error);
    pill.classList.toggle("off", !connected && !checking && !error);
    pill.classList.toggle("busy", checking);
    pill.classList.toggle("error", error);
    pill.setAttribute("aria-busy", String(checking));

    const title = Utils.$id("extPillTitle");
    const sub = Utils.$id("extPillSub");
    const act = Utils.$id("extPillAction");
    if (!title || !sub || !act) return;

    if (checking) {
      title.textContent = I18N.t("browser.ext_checking", "Checking extension…");
      sub.textContent = I18N.t("browser.ext_checking_sub", "Verifying the local connection");
      act.textContent = I18N.t("browser.ext_checking_action", "Checking…");
    } else if (error) {
      title.textContent = I18N.t("browser.ext_error", "Extension status unavailable");
      sub.textContent = I18N.t("browser.ext_error_sub", "The local bridge did not respond");
      act.textContent = I18N.t("browser.ext_retry", "Retry");
    } else if (connected) {
      title.textContent = I18N.t("browser.ext_on", "Extension connected");
      sub.textContent = I18N.fmt("browser.ext_last_seen", { age: this.ageText(app) }, "Last link received {age}");
      act.textContent = I18N.t("browser.manage", "Manage");
    } else if (running) {
      title.textContent = I18N.t("browser.ext_waiting", "Waiting for extension");
      sub.textContent = I18N.t("browser.ext_waiting_sub", "Live server is ready — capture a link to confirm");
      act.textContent = I18N.t("browser.setup", "Set up");
    } else {
      title.textContent = I18N.t("browser.ext_off", "Extension not connected");
      sub.textContent = I18N.t("browser.ext_off_sub", "Click to set up");
      act.textContent = I18N.t("browser.setup", "Set up");
    }
  },

  ageText(app) {
    const ms = Date.now() - (app.state.extLastSeen || 0);
    if (ms < 60_000) return I18N.t("ext.just_now", "just now");
    return I18N.fmt("ext.minutes_ago", { n: Math.floor(ms / 60_000) }, "{n} min ago");
  },

  async setup(app) {
    app.navigate("browser");
    try {
      if (!app.state.serverRunning) {
        await API.startLiveServer();
        await this.refresh(app);
      }
      Components.toast(
        I18N.t("browser.setup_started", "Browser setup"),
        I18N.t("browser.setup_started_msg", "Press “Install Extension” on the Browser page to finish."),
        "info", 6000);
    } catch (e) {
      API.logJs("setup extension: " + String(e));
    }
  },

  async refresh(app, { quiet = true } = {}) {
    if (!quiet) {
      app.state.serverChecking = true;
      this.render(app);
    }
    try {
      const st = await API.liveServerStatus();
      if (!st) throw new Error("no status payload");
      app._lastServerStatus = st;
      app.state.serverRunning = st.running;
      app.state.serverStatusError = false;
      if (app.state.page === "browser") app._renderBrowser(st);
    } catch {
      app.state.serverStatusError = true;
    } finally {
      app.state.serverChecking = false;
      this.render(app);
    }
  },
};
