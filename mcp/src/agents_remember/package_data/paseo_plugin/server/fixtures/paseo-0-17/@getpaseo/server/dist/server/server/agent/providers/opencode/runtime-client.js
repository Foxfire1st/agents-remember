import { createProviderEnvSpec, resolveProviderLaunch, } from "../../provider-launch-config.js";
import { execCommand } from "../../../../utils/spawn.js";
import { OpenCodeAgentClient } from "../opencode-agent.js";
import { resolveExternalOpenCodeServer } from "./v2/external-server.js";
import { selectOpenCodeService } from "./v2/service-selection.js";
import { createCliInstallation } from "../cli-installation.js";
const OPENCODE_INSTALL_URL = "https://opencode.ai/docs/";
// Agents share a long-lived OpenCode server, and this client keeps the protocol it chose for the
// version it found. Neither changes until the daemon restarts.
const OPENCODE_UPDATED = "OpenCode is updated. Restart the Paseo daemon to use the new version; agents keep the running OpenCode server until then.";
// Keep the minimum aligned with the SDK and binary exercised by CI.
const MINIMUM_V2 = [0, 10];
const VERSION_PATTERN = /^(?:opencode\s+)?v?(\d+)\.(\d+)\.(\d+)(?:[-+][\w.-]+)?$/i;
export function openCodeMajorVersion(output) {
    const version = output.trim().match(VERSION_PATTERN);
    if (!version)
        return 1;
    if (version[1] === "1")
        return 1;
    if (version[1] === "2") {
        const [minimumMinor, minimumPatch] = MINIMUM_V2;
        const minor = Number(version[2]);
        const patch = Number(version[3]);
        if (minor < minimumMinor || (minor === minimumMinor && patch < minimumPatch))
            throw new Error(`OpenCode ${version[1]}.${version[2]}.${version[3]} is too old for this Paseo integration. Update OpenCode to 2.${minimumMinor}.${minimumPatch} or newer, then refresh the provider in Paseo.`);
        return 2;
    }
    throw new Error(`Unsupported OpenCode major version ${version[1]}; supported versions are 1 and 2`);
}
// Selection belongs to the configured client, which provider reload replaces.
export class OpenCodeRuntimeClient {
    constructor(logger, settings, options = {}) {
        this.logger = logger;
        this.settings = settings;
        this.options = options;
        this.provider = "opencode";
        this.selected = null;
        this.legacySelected = false;
        this.legacy = new OpenCodeAgentClient(logger, settings, options);
        this.capabilities = this.legacy.capabilities;
        this.resolveCreateConfig = this.legacy.resolveCreateConfig;
        this.isCreateConfigUnattended = this.legacy.isCreateConfigUnattended;
        // OpenCode's update source depends on its channel and install method, which only the binary
        // knows, so it has no update check here.
        this.installation = createCliInstallation({
            name: "OpenCode",
            defaultBinary: "opencode",
            runtimeSettings: settings,
            installUrl: OPENCODE_INSTALL_URL,
            versionLabel: (output) => output
                .split("\n")[0]
                ?.trim()
                .replace(/^opencode\s+/i, "") || undefined,
            update: { args: ["upgrade"], successMessage: OPENCODE_UPDATED },
        });
    }
    selectService() {
        return selectOpenCodeService({
            explicit: resolveExternalOpenCodeServer({ ...globalThis.process.env, ...this.settings?.env }),
            env: this.settings?.env,
        });
    }
    client() {
        this.selected ?? (this.selected = (async () => {
            const selection = await this.selectService();
            if (selection.kind !== "owned") {
                const { OpenCodeV2AgentClient } = await import("./v2/agent.js");
                return new OpenCodeV2AgentClient({
                    logger: this.logger,
                    settings: this.settings,
                    managedProcesses: this.options.managedProcesses,
                    bridge: this.options.bridge,
                    selection,
                });
            }
            let output;
            try {
                const launch = await resolveProviderLaunch({
                    commandConfig: this.settings?.command,
                    defaultBinary: "opencode",
                });
                const result = await execCommand(launch.command, [...launch.args, "--version"], {
                    ...createProviderEnvSpec({ runtimeSettings: this.settings }),
                    timeout: 5000,
                });
                output = result.stdout;
            }
            catch {
                // Version discovery is additive: legacy wrappers need not support --version.
                this.selected = null;
                this.legacySelected = true;
                return this.legacy;
            }
            if (!VERSION_PATTERN.test(output.trim()))
                this.selected = null;
            if (openCodeMajorVersion(output) === 1) {
                this.legacySelected = true;
                return this.legacy;
            }
            const { OpenCodeV2AgentClient } = await import("./v2/agent.js");
            return new OpenCodeV2AgentClient({
                logger: this.logger,
                settings: this.settings,
                managedProcesses: this.options.managedProcesses,
                bridge: this.options.bridge,
                selection,
            });
        })().catch((error) => {
            // A failed probe must not poison refresh after the user updates the binary.
            this.selected = null;
            throw error;
        }));
        return this.selected;
    }
    async isAvailable() {
        const selection = await this.selectService();
        if (selection.kind !== "owned")
            return true;
        return this.legacy.isAvailable();
    }
    async getDiagnostic() {
        const selection = await this.selectService();
        if (selection.kind !== "owned")
            return { diagnostic: `OpenCode server: ${selection.server.url}` };
        return this.legacy.getDiagnostic();
    }
    async createSession(config, launch, options) {
        return (await this.client()).createSession(config, launch, options);
    }
    async resumeSession(handle, config, launch, options) {
        return (await this.client()).resumeSession(handle, config, launch, options);
    }
    async fetchCatalog(options, context) {
        if (options.force)
            await this.reprobeLegacySelection();
        return (await this.client()).fetchCatalog(options, context);
    }
    // Updating the binary does not change provider config, so the client survives it. A forced
    // refresh re-probes a v1 pick so a 1.x to 2.x update takes effect without a daemon restart.
    // A v2 pick owns live sessions and stays.
    async reprobeLegacySelection() {
        const current = this.selected;
        if (!current)
            return;
        const client = await current.catch(() => null);
        if (client === this.legacy && this.selected === current)
            this.selected = null;
    }
    async listCommands(config) {
        return (await this.client()).listCommands(config);
    }
    async listControls(config) {
        return (await this.client()).listControls(config);
    }
    async listImportableSessions(options) {
        return (await this.client()).listImportableSessions(options);
    }
    async importSession(input, context) {
        return (await this.client()).importSession(input, context);
    }
    async archiveNativeSession(handle) {
        const client = await this.client();
        if (client instanceof OpenCodeAgentClient)
            await client.archiveNativeSession(handle);
    }
    async unarchiveNativeSession(handle) {
        const client = await this.client();
        if (client instanceof OpenCodeAgentClient)
            await client.unarchiveNativeSession(handle);
    }
    async shutdown() {
        const selected = await this.selected?.catch(() => null);
        if (this.legacySelected)
            await this.legacy.shutdown();
        if (selected && selected !== this.legacy)
            await selected.shutdown();
    }
}
//# sourceMappingURL=runtime-client.js.map