import {
  CatalogFeatureControl,
  featureValueText,
  type FeatureValue,
} from "../grammar/CatalogFeatureControl";
import { launcherChip } from "../grammar/viewTabLook";
import type { RoleAgentOverride, RoleDefaults, RoleFeatureChoice } from "./roleLaunchModel";

function withFeatureValue(
  override: RoleAgentOverride | undefined,
  id: string,
  value: FeatureValue | undefined,
): RoleAgentOverride | undefined {
  const values = { ...override?.featureValues };
  if (value === undefined) delete values[id];
  else values[id] = value;
  const next = { ...override, featureValues: values };
  return Object.keys(values).length || next.agentId || next.modelId || next.effortId ? next : undefined;
}

export function RoleLaunchFeatures({
  features,
  defaults,
  override,
  disabled,
  onChange,
  basePreview = false,
}: {
  features: RoleFeatureChoice[];
  defaults: RoleDefaults;
  override?: RoleAgentOverride;
  disabled: boolean;
  onChange: (override: RoleAgentOverride | undefined) => void;
  basePreview?: boolean;
}) {
  if (basePreview) {
    return features.map((feature) => (
      <span
        key={feature.id}
        className={launcherChip}
        title="Base launch preview; not applied to the stepped-up execution. Permission choices remain set in the user's settings."
      >
        Base · {feature.label}{" "}
        {featureValueText(
          feature,
          defaults.featureValues?.[feature.id] ??
            (feature.id === "service_tier" ? defaults.serviceTier : undefined),
        )}
      </span>
    ));
  }
  const featureChoices = defaults.choices?.featureValues as
    | Record<string, { value?: unknown; source?: string }>
    | undefined;
  return features.map((feature) => (
    <CatalogFeatureControl
      key={feature.id}
      feature={feature}
      defaultValue={defaults.featureValues?.[feature.id] ?? feature.value}
      value={override?.featureValues?.[feature.id]}
      source={featureChoices?.[feature.id]?.source}
      disabled={disabled}
      allowPermissionBearing={false}
      variant="launcher"
      onChange={(value) => onChange(withFeatureValue(override, feature.id, value))}
    />
  ));
}

// The user-instructions chip, present only when the defaults carry instructions.
function InstructionsChip({ defaults }: { defaults: RoleDefaults }) {
  const notes = defaults.choices?.notes;
  if (!notes?.present) return null;
  return (
    <span
      className={launcherChip}
      title={`User instructions (${notes.source ?? "user settings"}): ${notes.baselineReplaced ? "baseline replaced" : "added to baseline"}`}
    >
      Instructions
    </span>
  );
}

// What the row said in words lives on: an instruction text is one chip whose hover text
// names its source. The permission mode is a selector beside agent, model and effort.
export function RoleLaunchDefaults({
  defaults,
  selectedAgentId,
  modeLabel,
  ready,
  basePreview = false,
}: {
  defaults: RoleDefaults;
  selectedAgentId: string;
  modeLabel?: string;
  ready: boolean;
  basePreview?: boolean;
}) {
  if (!ready) return null;
  if (basePreview) {
    return (
      <>
        <span
          className={launcherChip}
          title="Base launch preview; not applied to the stepped-up execution."
        >
          Base ·{" "}
          {selectedAgentId === defaults.agent
            ? modeLabel ?? defaults.mode ?? "none stated"
            : "mode at start"}
        </span>
        {defaults.choices?.notes?.present ? (
          <span
            className={launcherChip}
            title="Base user instructions preview; not applied here as a claim about the stepped-up execution."
          >
            Base · Instructions
          </span>
        ) : null}
      </>
    );
  }
  return <InstructionsChip defaults={defaults} />;
}
