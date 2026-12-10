import type { StaffingStatus } from "../../types";

export function staffingLabel(status: StaffingStatus | undefined): string {
  switch (status) {
    case "qualified": return "Verified against recorded requirements";
    case "verification": return "Potential — verify evidence";
    case "partial": return "Partial — mandatory gaps";
    case "unsupported": return "No suitable evidence established";
    default: return "Not yet classified";
  }
}
