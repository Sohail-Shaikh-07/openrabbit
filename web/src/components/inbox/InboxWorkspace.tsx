import { useState } from "react";
import type { InboxPullRequestItem } from "../../types/inbox";
import { PrReviewInspectorView } from "./PrReviewInspectorView";
import { UnifiedPrInboxView } from "./UnifiedPrInboxView";

/** Inbox route: the Unified PR Inbox queue, swapping to the Deep PR Review Inspector on Inspect. */
export function InboxWorkspace() {
  const [inspected, setInspected] = useState<InboxPullRequestItem | null>(null);

  if (inspected) {
    return (
      <PrReviewInspectorView
        key={`${inspected.repository}#${inspected.pr_number}`}
        item={inspected}
        onBack={() => setInspected(null)}
      />
    );
  }
  return <UnifiedPrInboxView onOpenPrInspector={setInspected} />;
}
