import {
  ButtonItem,
  DialogButton,
  DropdownItem,
  Focusable,
  PanelSection,
  PanelSectionRow,
  staticClasses,
  TextField,
  ToggleField
} from "@decky/ui";
import { callable, definePlugin, toaster } from "@decky/api";
import { CSSProperties, useCallback, useEffect, useRef, useState } from "react";
import { FaPlay, FaProjectDiagram, FaRedoAlt, FaStop } from "react-icons/fa";

type Role = "client" | "server";

interface Settings {
  autostart: boolean;
  keep_alive: boolean;
  role: Role;
  server: string;
  interface: string;
  port: string;
  screen_name: string;
  config: string;
  log_level: string;
}

interface Connection {
  state: "connected" | "connecting" | "listening" | "starting";
  peers: number;
}

interface Status {
  running: boolean;
  managed: boolean;
  desired: boolean;
  pids: number[];
  role: Role;
  connection: Connection | null;
  uptime: number | null;
  launcher: { available: boolean; label: string | null };
  session: { available: boolean; display: string | null; type: string | null };
  base_config: {
    path: string;
    exists: boolean;
    remote_host: string;
    port: string;
    computer_name: string;
    tls: boolean;
  };
  waiting: string | null;
  last_error: string | null;
  log_tail: string[];
  log_path: string;
}

interface ConfigFile {
  label: string;
  path: string;
}

type ActionResult = { error?: string } | undefined;

const DEFAULTS: Settings = {
  autostart: true,
  keep_alive: true,
  role: "client",
  server: "",
  interface: "",
  port: "",
  screen_name: "",
  config: "",
  log_level: "INFO"
};

const getSettings = callable<[], Settings>("get_settings");
const setSettings = callable<[Partial<Settings>], Settings>("set_settings");
const getStatus = callable<[], Status>("get_status");
const getConfigs = callable<[], ConfigFile[]>("get_configs");
const startDeskflow = callable<[], ActionResult>("start_deskflow");
const stopDeskflow = callable<[], ActionResult>("stop_deskflow");
const restartDeskflow = callable<[], ActionResult>("restart_deskflow");
const clearLog = callable<[], boolean>("clear_log");

const ROLE_OPTIONS = [
  { label: "Client", data: "client" },
  { label: "Server", data: "server" }
];

const LOG_LEVEL_OPTIONS = ["ERROR", "WARNING", "NOTE", "INFO", "DEBUG", "DEBUG1", "DEBUG2"].map(
  (level) => ({ label: level, data: level })
);

// Keys that take effect only when deskflow-core is (re)started.
const LAUNCH_KEYS: (keyof Settings)[] = [
  "role",
  "server",
  "interface",
  "port",
  "screen_name",
  "config",
  "log_level"
];

const COLORS = {
  green: "#5ba32b",
  amber: "#e0a326",
  red: "#e5464b",
  grey: "#8b929a"
};

const textSmall: CSSProperties = {
  fontSize: "12px",
  lineHeight: "16px",
  color: "var(--gpSystemLighterGrey, #b8bcbf)",
  whiteSpace: "normal",
  wordBreak: "break-word"
};

function formatUptime(seconds: number | null): string {
  if (seconds == null) return "";
  if (seconds < 60) return `${seconds}s`;
  const minutes = Math.floor(seconds / 60);
  if (minutes < 60) return `${minutes}m`;
  return `${Math.floor(minutes / 60)}h ${minutes % 60}m`;
}

function describe(status: Status | null, settings: Settings): {
  color: string;
  title: string;
  detail: string;
} {
  if (!status) return { color: COLORS.grey, title: "Checking...", detail: "" };
  const port = settings.port || status.base_config.port;
  const host = settings.server || status.base_config.remote_host;
  if (!status.launcher.available) {
    return { color: COLORS.red, title: "Deskflow not installed", detail: "" };
  }
  if (status.running && !status.managed) {
    return {
      color: COLORS.amber,
      title: "Running outside the plugin",
      detail: "Close that Deskflow to manage it from here"
    };
  }
  if (status.managed) {
    const uptime = formatUptime(status.uptime);
    const conn = status.connection;
    if (status.role === "client") {
      if (conn?.state === "connected") {
        return { color: COLORS.green, title: `Connected to ${host}`, detail: `Up ${uptime}` };
      }
      return { color: COLORS.amber, title: `Connecting to ${host}...`, detail: `Port ${port}` };
    }
    if (conn?.state === "connected") {
      const n = conn.peers;
      return {
        color: COLORS.green,
        title: `Server: ${n} client${n === 1 ? "" : "s"} connected`,
        detail: `Port ${port} · up ${uptime}`
      };
    }
    return {
      color: COLORS.amber,
      title: conn?.state === "listening" ? "Server waiting for clients" : "Server starting...",
      detail: `Port ${port}`
    };
  }
  if (status.desired && status.waiting) {
    return { color: COLORS.amber, title: status.waiting, detail: "" };
  }
  return { color: COLORS.grey, title: "Stopped", detail: "" };
}

function StatusCard({ status, settings }: { status: Status | null; settings: Settings }) {
  const { color, title, detail } = describe(status, settings);
  return (
    <div style={{ display: "flex", alignItems: "center", gap: "10px", padding: "4px 0" }}>
      <div
        style={{
          width: "10px",
          height: "10px",
          borderRadius: "50%",
          flexShrink: 0,
          background: color,
          boxShadow: `0 0 6px ${color}`
        }}
      />
      <div style={{ minWidth: 0 }}>
        <div style={{ fontSize: "15px", fontWeight: 500, lineHeight: "20px" }}>{title}</div>
        {detail && <div style={textSmall}>{detail}</div>}
      </div>
    </div>
  );
}

const rowButton: CSSProperties = {
  flex: 1,
  minWidth: 0,
  padding: "8px 0",
  display: "flex",
  alignItems: "center",
  justifyContent: "center",
  gap: "6px"
};

function Content() {
  const [settings, setLocal] = useState<Settings>(DEFAULTS);
  const [status, setStatus] = useState<Status | null>(null);
  const [configs, setConfigs] = useState<ConfigFile[]>([]);
  const [busy, setBusy] = useState(false);
  const [showLog, setShowLog] = useState(false);
  const [needsRestart, setNeedsRestart] = useState(false);
  const mounted = useRef(true);
  // Always the latest settings, so callbacks never save a stale copy.
  const settingsRef = useRef<Settings>(DEFAULTS);
  const statusRef = useRef<Status | null>(null);
  const saveTimer = useRef<ReturnType<typeof setTimeout> | null>(null);

  const apply = useCallback((next: Settings) => {
    settingsRef.current = next;
    if (mounted.current) setLocal(next);
  }, []);

  const refresh = useCallback(async () => {
    try {
      const [nextStatus, nextConfigs] = await Promise.all([getStatus(), getConfigs()]);
      if (!mounted.current) return;
      statusRef.current = nextStatus;
      setStatus(nextStatus);
      setConfigs(nextConfigs);
    } catch (err) {
      console.error("Deskflow: status refresh failed", err);
    }
  }, []);

  const flush = useCallback(async () => {
    if (saveTimer.current) {
      clearTimeout(saveTimer.current);
      saveTimer.current = null;
    }
    try {
      const saved = await setSettings(settingsRef.current);
      if (mounted.current) apply({ ...DEFAULTS, ...saved, ...pendingText(settingsRef.current, saved) });
    } catch (err) {
      toaster.toast({ title: "Deskflow", body: `Could not save settings: ${err}` });
    }
  }, [apply]);

  useEffect(() => {
    mounted.current = true;
    getSettings()
      .then((loaded) => mounted.current && apply({ ...DEFAULTS, ...loaded }))
      .catch((err) => console.error("Deskflow: settings load failed", err));
    refresh();
    const timer = setInterval(refresh, 2500);
    return () => {
      mounted.current = false;
      clearInterval(timer);
      if (saveTimer.current) {
        // Closing the panel mid-edit must not lose the edit.
        clearTimeout(saveTimer.current);
        setSettings(settingsRef.current).catch(() => undefined);
      }
    };
  }, [refresh, apply]);

  const markChanged = (patch: Partial<Settings>) => {
    if (statusRef.current?.managed && LAUNCH_KEYS.some((key) => key in patch)) {
      setNeedsRestart(true);
    }
  };

  // Toggles and dropdowns save immediately.
  const save = (patch: Partial<Settings>) => {
    apply({ ...settingsRef.current, ...patch });
    markChanged(patch);
    flush();
  };

  // Text fields save shortly after typing stops, and again on blur: with the
  // on-screen keyboard a blur is not guaranteed to fire.
  const edit = (patch: Partial<Settings>) => {
    apply({ ...settingsRef.current, ...patch });
    markChanged(patch);
    if (saveTimer.current) clearTimeout(saveTimer.current);
    saveTimer.current = setTimeout(flush, 700);
  };

  const run = async (action: () => Promise<ActionResult>, launches: boolean) => {
    setBusy(true);
    try {
      await flush();
      const result = await action();
      if (result?.error) toaster.toast({ title: "Deskflow", body: result.error });
      if (launches) setNeedsRestart(false);
    } catch (err) {
      toaster.toast({ title: "Deskflow", body: String(err) });
    } finally {
      await refresh();
      if (mounted.current) setBusy(false);
    }
  };

  const managed = status?.managed ?? false;
  const foreign = (status?.running ?? false) && !managed;
  const pending = !managed && (status?.desired ?? false) && !!status?.waiting;
  const base = status?.base_config;
  const isClient = settings.role === "client";

  const layoutOptions = [
    { label: "From Deskflow app", data: "" },
    ...configs.map((cfg) => ({ label: cfg.label, data: cfg.path }))
  ];
  if (settings.config && !configs.some((cfg) => cfg.path === settings.config)) {
    layoutOptions.push({ label: `${settings.config} (missing)`, data: settings.config });
  }

  return (
    <>
      <PanelSection>
        <PanelSectionRow>
          <StatusCard status={status} settings={settings} />
        </PanelSectionRow>

        {managed || pending ? (
          <PanelSectionRow>
            <Focusable style={{ display: "flex", gap: "8px", marginBottom: "8px" }} flow-children="horizontal">
              <DialogButton
                style={rowButton}
                disabled={busy}
                onClick={() => run(stopDeskflow, false)}
              >
                <FaStop size={12} /> Stop
              </DialogButton>
              <DialogButton
                style={rowButton}
                disabled={busy}
                onClick={() => run(restartDeskflow, true)}
              >
                <FaRedoAlt size={12} /> Restart
              </DialogButton>
            </Focusable>
          </PanelSectionRow>
        ) : (
          <PanelSectionRow>
            <ButtonItem
              layout="below"
              disabled={busy || foreign || !status?.launcher.available}
              onClick={() => run(startDeskflow, true)}
            >
              <span style={{ display: "inline-flex", alignItems: "center", gap: "8px" }}>
                <FaPlay size={12} /> Start Deskflow
              </span>
            </ButtonItem>
          </PanelSectionRow>
        )}

        {needsRestart && managed && (
          <PanelSectionRow>
            <div style={{ ...textSmall, color: COLORS.amber }}>Restart to apply the changed settings.</div>
          </PanelSectionRow>
        )}

        {status?.last_error && !managed && (
          <PanelSectionRow>
            <div style={{ ...textSmall, color: COLORS.red }}>{status.last_error}</div>
          </PanelSectionRow>
        )}

        {status && !status.launcher.available && (
          <PanelSectionRow>
            <div style={textSmall}>
              Install Deskflow first: the <code>deskflow</code> package, or the org.deskflow.deskflow
              Flatpak.
            </div>
          </PanelSectionRow>
        )}

        <PanelSectionRow>
          <ToggleField
            label="Start automatically"
            description="Launch when Steam starts"
            checked={settings.autostart}
            onChange={(autostart) => save({ autostart })}
          />
        </PanelSectionRow>
        <PanelSectionRow>
          <ToggleField
            label="Keep running"
            description="Relaunch after Steam restarts or a mode switch"
            checked={settings.keep_alive}
            onChange={(keep_alive) => save({ keep_alive })}
          />
        </PanelSectionRow>
      </PanelSection>

      <PanelSection title="Connection">
        <PanelSectionRow>
          <DropdownItem
            label="Mode"
            description={isClient ? "This Deck is controlled by another PC" : "This Deck shares its mouse and keyboard"}
            rgOptions={ROLE_OPTIONS}
            selectedOption={settings.role}
            onChange={(item) => save({ role: item.data as Role })}
          />
        </PanelSectionRow>

        {isClient ? (
          <PanelSectionRow>
            <TextField
              label="Server address"
              description={
                base?.remote_host
                  ? `Leave empty to use ${base.remote_host} from the Deskflow app`
                  : "Hostname or IP of the PC running the Deskflow server"
              }
              value={settings.server}
              onChange={(e) => edit({ server: e.target.value })}
              onBlur={flush}
            />
          </PanelSectionRow>
        ) : (
          <>
            <PanelSectionRow>
              <DropdownItem
                label="Screen layout"
                description="Set up the layout in the Deskflow app in Desktop Mode, or pick a .conf file"
                rgOptions={layoutOptions}
                selectedOption={settings.config}
                onChange={(item) => save({ config: String(item.data) })}
              />
            </PanelSectionRow>
            <PanelSectionRow>
              <TextField
                label="Listen address"
                description="Leave empty to listen on all interfaces"
                value={settings.interface}
                onChange={(e) => edit({ interface: e.target.value })}
                onBlur={flush}
              />
            </PanelSectionRow>
          </>
        )}

        <PanelSectionRow>
          <TextField
            label="Port"
            description={`Leave empty for ${base?.port ?? "24800"}`}
            mustBeNumeric
            rangeMin={1}
            rangeMax={65535}
            value={settings.port}
            onChange={(e) => edit({ port: e.target.value.replace(/[^0-9]/g, "") })}
            onBlur={flush}
          />
        </PanelSectionRow>
        <PanelSectionRow>
          <TextField
            label="Screen name"
            description={`Must match the name in the server layout. Leave empty for ${
              base?.computer_name || "the hostname"
            }`}
            value={settings.screen_name}
            onChange={(e) => edit({ screen_name: e.target.value })}
            onBlur={flush}
          />
        </PanelSectionRow>
      </PanelSection>

      <PanelSection title="Troubleshooting">
        <PanelSectionRow>
          <DropdownItem
            label="Log level"
            rgOptions={LOG_LEVEL_OPTIONS}
            selectedOption={settings.log_level}
            onChange={(item) => save({ log_level: String(item.data) })}
          />
        </PanelSectionRow>
        <PanelSectionRow>
          <ToggleField label="Show log" checked={showLog} onChange={setShowLog} />
        </PanelSectionRow>
        {showLog && (
          <>
            <PanelSectionRow>
              <div
                style={{
                  fontFamily: "monospace",
                  fontSize: "10px",
                  lineHeight: "13px",
                  background: "rgba(0,0,0,0.35)",
                  borderRadius: "4px",
                  padding: "6px",
                  whiteSpace: "pre-wrap",
                  wordBreak: "break-all",
                  maxHeight: "220px",
                  overflowY: "auto"
                }}
              >
                {status?.log_tail.length
                  ? status.log_tail.map((line) => line.replace(/^\[\d{4}-\d\d-\d\dT/, "[")).join("\n")
                  : "No output yet."}
              </div>
            </PanelSectionRow>
            <PanelSectionRow>
              <ButtonItem
                layout="below"
                onClick={async () => {
                  await clearLog();
                  await refresh();
                }}
              >
                Clear log
              </ButtonItem>
            </PanelSectionRow>
          </>
        )}
        <PanelSectionRow>
          <div style={{ ...textSmall, paddingBottom: "8px" }}>
            {status?.launcher.label && <div>Deskflow: {status.launcher.label}</div>}
            {status && (
              <div>
                Display:{" "}
                {status.session.available
                  ? `${status.session.display} (${status.session.type ?? "unknown"})`
                  : "not found"}
              </div>
            )}
            {base && (
              <div>
                App settings: {base.exists ? base.path : "not found, using defaults"}
                {base.tls ? " · TLS on" : ""}
              </div>
            )}
          </div>
        </PanelSectionRow>
      </PanelSection>
    </>
  );
}

// The server echoes saved settings back after a debounce. Text typed while that
// round trip was in flight must survive it, so text fields keep the local value.
function pendingText(local: Settings, saved: Settings): Partial<Settings> {
  const keep: Partial<Settings> = {};
  for (const key of ["server", "interface", "screen_name"] as const) {
    if (local[key].trim() !== saved[key]) keep[key] = local[key];
  }
  return keep;
}

export default definePlugin(() => ({
  name: "Deskflow Autostart",
  titleView: <div className={staticClasses.Title}>Deskflow</div>,
  content: <Content />,
  icon: <FaProjectDiagram />,
  onDismount() {
    console.log("Deskflow Autostart unloaded");
  }
}));
