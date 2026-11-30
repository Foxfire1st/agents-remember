export const COLD_START_TEXT =
  "The host was not installed or not running, so this launcher view installed and started it. " +
  "Choose the harness, model, effort and mode the host offers.";

export function ColdStartNotice({ className }: { className: string }) {
  return (
    <div className={className} role="status" data-testid="role-launcher-cold-start">
      {COLD_START_TEXT}
    </div>
  );
}
