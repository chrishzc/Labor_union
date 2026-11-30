import React from 'react';
interface PlanSegment {
  segmentId: number;
  sequence: number;
  staffId: number;
  assignedStartDate: string;
  assignedEndDate: string;
}

interface Props {
  caseNo: string;
  planId: number;
  planSegments: readonly PlanSegment[];
  waitingLockAcquired: boolean;
  assignmentExists: boolean;
  scheduleComplete?: boolean;
  officialServiceDates?: readonly string[];
  contractReady?: boolean;
  depositReady?: boolean;
  onOpenDates?: () => void;
  onOpenRecommendation?: () => void;
  onAssignmentCompleted: () => Promise<void>;
  staffNames?: Readonly<Record<number, string>>;
  onEditStateChange?: (state: { dirty: boolean; busy: boolean }) => void;
}

export const MatchingScheduleAndAssignmentActions: React.FC<Props> = ({assignmentExists,scheduleComplete}) => (
  <section aria-label="服務開始與排班結果">
    <p>{scheduleComplete ? '正式排班已生效。' : assignmentExists ? '已有月嫂指派，但缺少正式逐日班次。' : '訂金入帳或正式免收後，系統依原案服務條件自動建立班表。日期或人員有異動時，可從原案調整排班。'}</p>
  </section>
);
