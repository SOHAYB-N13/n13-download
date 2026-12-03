/* ═══════════════════════════════════════════════════════════════════════════
   N13 Download Manager — Browser integration page
   ═══════════════════════════════════════════════════════════════════════════

   Renders the live-server card and wires the server, extension creation,
   install, repair and protocol controls.  Status detection itself lives in
   extension-status.js.
   ═══════════════════════════════════════════════════════════════════════════ */

/* global Utils, I18N, API, Components */

const BrowserPage = {
  render(app, st) {
    const orb = Utils.$id("serverOrb");
    const status = Utils.$id("serverStatusText");
    const addr = Utils.$id("serverAddr");
    const token = Utils.$id("serverToken");
    const btn = Utils.$id("btnServerToggle");
    orb.className = "server-orb " + (st.running ? "on" : "off");
    status.textContent = st.running ? I18N.t("browser.server_running", "Live server is running") : I18N.t("browser.server_stopped", "Live server is stopped");
    addr.textContent = st.running ? `http://${st.host}:${st.port}` : "—";
    token.textContent = st.running ? st.token : "—";
    btn.innerHTML = st.running
      ? `${Utils.icon("stop", 15)} ${I18N.t("browser.stop_server", "Stop server")}`
      : `${Utils.icon("power", 15)} ${I18N.t("browser.start_server", "Start server")}`;
    btn.classList.toggle("btn-danger", st.running);
    btn.classList.toggle("btn-primary", !st.running);
  },

  bind(app) {
    Utils.$id("btnServerToggle").addEventListener("click", async () => {
      const btn = Utils.$id("btnServerToggle");
      btn.disabled = true;
      if (app.state.serverRunning) {
        await API.stopLiveServer();
        Components.toast(I18N.t("toast.server_stopped", "Server stopped"), "", "info");
      } else {
        const ok = await API.startLiveServer();
        Components.toast(ok ? I18N.t("toast.server_started", "Server started") : I18N.t("toast.server_start_failed", "Start failed"),
          ok ? I18N.t("toast.server_started_msg", "The extension can now connect") : I18N.t("toast.server_start_failed_msg", "The port may already be in use"), ok ? "success" : "error");
      }
      btn.disabled = false;
      await app._refreshServerStatus();
    });

    Utils.$id("btnCopyAddr").addEventListener("click", async () => {
      const text = Utils.$id("serverAddr").textContent;
      if (text && text !== "—") {
        try { await navigator.clipboard.writeText(text); Components.toast(I18N.t("toast.copied", "Copied"), text, "info", 2000); } catch {}
      }
    });

    Utils.$id("btnCreateExt").addEventListener("click", async () => {
      const path = await API.createExtension();
      if (path) Components.toast(I18N.t("toast.extension_created", "Extension created"), path, "success", 6500);
    });

    Utils.$id("btnInstallExt").addEventListener("click", async () => {
      const btn = Utils.$id("btnInstallExt");
      btn.disabled = true;
      const res = await API.installExtension();
      if (res && res.status === "busy") {
        Components.toast(I18N.t("ext_install.busy", "Already installing…"), "", "info", 2000);
        btn.disabled = false;
        return;
      }
      Components.toast(I18N.t("ext_install.title", "Installing extension…"), I18N.t("ext_install.stage.locating", "Locating the N13 extension…"), "info", 2600);
      app.state.extInstalling = true;
      // Safety valve: if no ext_install_done event arrived, stop claiming an
      // install is in flight and re-enable the button. The old inverted check
      // only fired when the install had *already* finished, so a hung install
      // left the button disabled for the rest of the session.
      setTimeout(() => {
        if (app.state.extInstalling) {
          app.state.extInstalling = false;
          btn.disabled = false;
        }
      }, 30000);
    });

    Utils.$id("btnRepairExt").addEventListener("click", async () => {
      const btn = Utils.$id("btnRepairExt");
      btn.disabled = true;
      Components.toast(
        I18N.t("ext_repair.title", "Repairing extension…"),
        I18N.t("ext_repair.msg", "Rebuilding the extension folder from the bundled template."),
        "info", 2400);
      try {
        const res = await API.repairExtension();
        if (res && res.ok) {
          Components.toast(I18N.t("toast.ext_repaired", "Extension repaired"), res.path || "", "success", 6500);
        } else {
          Components.toast(
            I18N.t("toast.ext_repair_failed", "Repair failed"),
            (res && res.reason) || I18N.t("toast.ext_repair_failed_msg", "The extension folder could not be rebuilt."),
            "error", 6500);
        }
      } catch (e) {
        // Keep the exception in the log where it is useful; a toast is not the
        // place for a stack-trace-shaped string like "TypeError: ...".
        API.logJs("repair extension: " + String(e));
        Components.toast(
          I18N.t("toast.ext_repair_failed", "Repair failed"),
          I18N.t("toast.ext_repair_failed_msg", "The extension folder could not be rebuilt."),
          "error", 6500);
      } finally {
        btn.disabled = false;
      }
    });

    Utils.$id("btnRegProtocol").addEventListener("click", async () => {
      const ok = await API.registerProtocol();
      Components.toast(ok ? I18N.t("toast.protocol_registered", "Protocol registered") : I18N.t("toast.protocol_failed", "Registration failed"),
        ok ? I18N.t("toast.protocol_registered_msg", "dldm:// links now open in N13") : I18N.t("toast.protocol_failed_msg", "Try running as administrator"), ok ? "success" : "error");
    });
  },
};
