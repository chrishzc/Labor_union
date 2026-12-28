import type { OrderDetail } from '../../api/orders/order_query_schemas';

// A recorded future start can belong to an unstarted formal schedule.
export function hasActualServiceRecord(
  detail: Pick<OrderDetail, 'actual_start_date' | 'actual_end_date' | 'order_status'> | null,
  serviceStarted: boolean,
  todayTaipeiDate: string,
): boolean {
  return serviceStarted
    || detail?.order_status === '服務中'
    || detail?.order_status === '訂單完成'
    || detail?.actual_end_date != null
    || (detail?.actual_start_date != null && detail.actual_start_date <= todayTaipeiDate);
}
