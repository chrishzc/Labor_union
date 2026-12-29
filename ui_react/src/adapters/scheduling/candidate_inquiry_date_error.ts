import { ApiHttpError } from '../../api/shared/typed_errors';

/** Both candidate enquiry entry points present the same period validation guidance. */
export function candidateInquiryDateErrorMessage(error: unknown): string | undefined {
  if (!(error instanceof ApiHttpError)) return undefined;
  switch (error.code) {
    case 'candidate_inquiry_dates_missing':
      return '預計服務日期尚未完整，請先保存案件日期後再重新查詢。';
    case 'candidate_inquiry_dates_invalid':
      return '預計服務日期不合法，請確認並保存正確的案件日期後再重新查詢。';
    case 'candidate_inquiry_dates_too_long':
      return '預計服務期間超過本案可選範圍。請確認服務天數並保存正確日期後再查詢。';
    default:
      return undefined;
  }
}
