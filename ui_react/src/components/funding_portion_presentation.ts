import { financeMoney } from '../shared/finance_presentation';

type FundingPortionAmounts = {
  settled_ntd: number | null;
  remaining_ntd: number | null;
};

export function fundingPortionPresentation(portion: FundingPortionAmounts) {
  const inconsistent = portion.settled_ntd === null || portion.remaining_ntd === null;
  return {
    settledAmount: financeMoney(inconsistent ? null : portion.settled_ntd),
    remainingAmount: financeMoney(inconsistent ? null : portion.remaining_ntd),
    reviewStatus: inconsistent ? '分段與總額不一致・待核對' : null,
  };
}
