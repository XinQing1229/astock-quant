import React from "react";
import type { AsyncJobRecord } from "@/api/client";
import { JobProgressBanner } from "@/components/common/JobProgressBanner";

interface ResearchJobProgressBannerProps {
  activeJob: AsyncJobRecord;
  isCancelling: boolean;
  onCancelJob?: () => void;
}

export const ResearchJobProgressBanner: React.FC<ResearchJobProgressBannerProps> = ({
  activeJob,
  isCancelling,
  onCancelJob,
}) => (
  <JobProgressBanner
    job={activeJob}
    isCancelling={isCancelling}
    onCancel={onCancelJob}
  />
);
